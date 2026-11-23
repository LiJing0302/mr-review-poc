import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from review4 import automation, gitlab_comments as comments
from review4.registry import RunRegistry

BASE, HEAD = 'a' * 40, 'b' * 40


class Response:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, *args): return b'{"id":42}'


class GitLabCommentsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.store = automation.Store(root)
        self.registry = RunRegistry(root)
        self.pid = self.store.save_project({'url': 'https://git.example/g/repo', 'token_env': 'TEST_GITLAB_TOKEN', 'provider': 'p', 'model': 'm'})
        self.registry.create_run('run1', {'base_sha': BASE, 'head_sha': HEAD}, status='completed')
        self.review = {'verdicts': [{'verdict': 'risk', 'issue': '标题 @all', 'reason': '<script>风险</script>', 'hunk_ref': {'file': 'src/test.ts', 'hunk': 1}}]}
        (self.registry.run_dir('run1') / 'review.json').write_text(json.dumps(self.review))
        with self.store.connect() as db:
            db.execute("INSERT INTO jobs(project_id,iid,base_sha,head_sha,status,ready_at,created_at,updated_at,run_id) VALUES (?,1,?,?,'completed',0,0,0,'run1')", (self.pid, BASE, HEAD))
            db.execute("INSERT INTO observations(project_id,iid,url,title,description,state,base_sha,head_sha) VALUES (?,1,'https://git.example/g/repo/-/merge_requests/1','title','','opened',?,?)", (self.pid,BASE,HEAD))
        self.env = mock.patch.dict(os.environ, {'TEST_GITLAB_TOKEN': 'top-secret'})
        self.env.start(); self.addCleanup(self.env.stop)

    def test_preview_is_read_only_and_sanitized(self):
        with mock.patch('urllib.request.OpenerDirector.open') as call:
            p = comments.preview(self.store, self.registry, 'run1')
        call.assert_not_called()
        self.assertTrue(p['available']); self.assertFalse(p['stale'])
        self.assertIn('发现 **1 项风险**', p['body'])
        self.assertIn('&lt;script&gt;', p['body']); self.assertIn('&#64;all', p['body'])
        self.assertNotIn('top-secret', json.dumps(p))
        self.assertIn('本次未产生风险结论', comments.render_comment('run1', HEAD, {'verdicts': []}))

    def test_render_includes_line_range_and_snippet(self):
        diff = {'files': [{'file': 'src/test.ts', 'hunks': [{'hunk': 1, 'lines': [
            {'kind': 'ctx', 'new_no': 10, 'text': 'const a = 1;'},
            {'kind': 'del', 'new_no': None, 'text': 'oldCall();'},
            {'kind': 'add', 'new_no': 11, 'text': 'newCall(); // ``` tricky'},
            {'kind': 'ctx', 'new_no': 12, 'text': 'return a;'},
        ]}]}]}
        body = comments.render_comment('run1', HEAD, self.review, diff)
        self.assertIn('**代码位置：**', body)
        self.assertIn('第 10–12 行（新文件）', body)
        self.assertIn('**问题描述：**', body)
        self.assertIn('**代码片段：**', body)
        self.assertIn('-oldCall();', body)
        self.assertIn('+newCall(); // ``` tricky', body)
        # fence must be longer than the triple backtick inside the code
        self.assertIn('````diff', body)

    def test_render_without_diff_falls_back(self):
        body = comments.render_comment('run1', HEAD, self.review)
        self.assertIn('第 1 个变更块', body)
        self.assertNotIn('代码片段', body)

    def test_success_persists_and_duplicate_blocked(self):
        p = comments.preview(self.store, self.registry, 'run1')
        with mock.patch('urllib.request.OpenerDirector.open', return_value=Response()) as request:
            sent = comments.publish(self.store, self.registry, 'run1', p['digest'])
            self.assertEqual(sent['url'], p['mr_url'] + '#note_42')
            with self.assertRaises(comments.PublishError): comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(comments.preview(self.store, self.registry, 'run1')['publication']['state'], 'sent')

    def test_http_permission_retry_and_timeout_unknown(self):
        p = comments.preview(self.store, self.registry, 'run1')
        http_error = urllib.error.HTTPError('https://git.example', 403, 'forbidden', {}, io.BytesIO())
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=http_error):
            with self.assertRaisesRegex(comments.PublishError, '403'): comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertEqual(comments.preview(self.store, self.registry, 'run1')['publication']['state'], 'failed')
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=TimeoutError()):
            with self.assertRaisesRegex(comments.PublishError, '无法确认'): comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertEqual(comments.preview(self.store, self.registry, 'run1')['publication']['state'], 'unknown')
        with self.assertRaisesRegex(comments.PublishError, '未确认'): comments.publish(self.store, self.registry, 'run1', p['digest'])

    def test_preview_digest_guards_changes_and_missing_token(self):
        p = comments.preview(self.store, self.registry, 'run1')
        with self.assertRaisesRegex(comments.PublishError, '重新预览'): comments.publish(self.store, self.registry, 'run1', 'bad')
        with mock.patch.dict(os.environ, {'TEST_GITLAB_TOKEN': ''}):
            with self.assertRaisesRegex(comments.PublishError, '未设置'): comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertIsNone(comments.preview(self.store, self.registry, 'run1')['publication'])
        with self.store.connect() as db: db.execute('UPDATE observations SET head_sha=?', ('c'*40,))
        self.assertTrue(comments.preview(self.store, self.registry, 'run1')['stale'])

    def test_http_preview_confirmation_and_persistent_status(self):
        import http.client
        import threading
        from review4.serve import create_server
        server = create_server(0, runs_dir=self.store.path.parent)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def request(method, path, body=None):
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port)
            conn.request(method, path, json.dumps(body) if body is not None else None, {'Content-Type': 'application/json'})
            response = conn.getresponse(); result = json.loads(response.read()); status = response.status
            conn.close(); return status, result
        path = '/api/runs/run1/gitlab-comment'
        with mock.patch('urllib.request.OpenerDirector.open', return_value=Response()) as outbound:
            status, preview = request('GET', path)
            self.assertEqual(status, 200); outbound.assert_not_called()
            self.assertEqual(request('POST', path, {'digest': 'bad'})[0], 400)
            self.assertEqual(request('POST', path, {'digest': preview['digest']})[0], 200)
            self.assertEqual(request('POST', path, {'digest': preview['digest']})[0], 400)
            self.assertEqual(outbound.call_count, 1)
            self.assertEqual(request('GET', path)[1]['publication']['state'], 'sent')
