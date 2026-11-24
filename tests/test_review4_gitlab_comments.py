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


class JsonResponse:
    headers = {}
    def __init__(self, payload): self._body = json.dumps(payload).encode()
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def read(self, *args): return self._body


DIFF = {'files': [
    {'file': 'src/test.ts', 'hunks': [{'hunk': 1, 'lines': [
        {'kind': 'ctx', 'old_no': 10, 'new_no': 10, 'text': 'const a = 1;'},
        {'kind': 'del', 'old_no': 11, 'new_no': None, 'text': 'oldCall();'},
        {'kind': 'add', 'old_no': None, 'new_no': 11, 'text': 'newCall();'},
    ]}]},
    {'file': 'src/gone.ts', 'hunks': [{'hunk': 1, 'lines': [
        {'kind': 'del', 'old_no': 5, 'new_no': None, 'text': 'removed();'},
    ]}]},
]}


def two_risk_review():
    return {'verdicts': [
        {'verdict': 'risk', 'issue': '问题一', 'reason': '原因一', 'hunk_ref': {'file': 'src/test.ts', 'hunk': 1}},
        {'verdict': 'risk', 'issue': '问题二', 'reason': '原因二', 'suggestion': '改掉它', 'hunk_ref': {'file': 'src/gone.ts', 'hunk': 1}},
    ]}


def fake_gitlab(detail_refs=None, fail_discussions=0):
    """Opener side effect dispatching by URL; records POST payloads."""
    calls = {'posts': []}
    state = {'discussions': 0}
    def open_(req, timeout=None):
        url = req.full_url
        if req.get_method() == 'GET':
            return JsonResponse({'diff_refs': detail_refs or {'base_sha': BASE, 'start_sha': 'c' * 40, 'head_sha': HEAD}})
        calls['posts'].append((url, json.loads(req.data)))
        if url.endswith('/notes'):
            return JsonResponse({'id': 42})
        state['discussions'] += 1
        if state['discussions'] <= fail_discussions:
            raise urllib.error.HTTPError(url, 400, 'bad position', {}, io.BytesIO())
        return JsonResponse({'id': f'disc{state["discussions"]}'})
    return open_, calls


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
        self.env_file = root / '.env'
        self.env_file.write_text('GITLAB_TOKEN=top-secret\n')
        self.env = mock.patch.object(automation, 'GITLAB_ENV_FILE', self.env_file)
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
        self.env_file.write_text('')
        with self.assertRaisesRegex(comments.PublishError, 'GITLAB_TOKEN'): comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertIsNone(comments.preview(self.store, self.registry, 'run1')['publication'])
        with self.store.connect() as db: db.execute('UPDATE observations SET head_sha=?', ('c'*40,))
        self.assertTrue(comments.preview(self.store, self.registry, 'run1')['stale'])

    def _write_diff_and_review(self, review):
        run_dir = self.registry.run_dir('run1')
        (run_dir / 'review.json').write_text(json.dumps(review))
        (run_dir / 'diff.json').write_text(json.dumps(DIFF))

    def test_inline_anchor_rules(self):
        items = comments.inline_items(two_risk_review(), DIFF)
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0]['anchorable'])
        self.assertEqual((items[0]['line'], items[0]['line_kind']), (11, 'new'))
        self.assertTrue(items[1]['anchorable'])
        self.assertEqual((items[1]['line'], items[1]['line_kind']), (5, 'old'))
        self.assertIn('改掉它', items[1]['body'])
        missing = comments.inline_items({'verdicts': [
            {'verdict': 'risk', 'issue': 'x', 'reason': 'y', 'hunk_ref': {'file': 'nope.ts', 'hunk': 9}}]}, DIFF)
        self.assertFalse(missing[0]['anchorable']); self.assertIn('未找到', missing[0]['skip_reason'])
        no_diff = comments.inline_items(two_risk_review(), None)
        self.assertFalse(no_diff[0]['anchorable']); self.assertIn('无 diff', no_diff[0]['skip_reason'])

    def test_preview_includes_inline_and_digest_covers_it(self):
        self._write_diff_and_review(two_risk_review())
        p = comments.preview(self.store, self.registry, 'run1')
        self.assertEqual(len(p['inline']), 2)
        self.assertTrue(all(i['publication'] is None for i in p['inline']))
        import hashlib
        self.assertNotEqual(p['digest'], hashlib.sha256(p['body'].encode()).hexdigest())
        changed = json.loads(json.dumps(DIFF)); changed['files'][0]['hunks'][0]['lines'][2]['new_no'] = 12
        (self.registry.run_dir('run1') / 'diff.json').write_text(json.dumps(changed))
        p2 = comments.preview(self.store, self.registry, 'run1')
        self.assertNotEqual(p['digest'], p2['digest'])

    def test_inline_only_does_not_send_summary_note(self):
        self._write_diff_and_review(two_risk_review())
        p = comments.preview(self.store, self.registry, 'run1')
        self.assertFalse(p['summary_required'])
        self.assertEqual(p['body'], '')
        opener, calls = fake_gitlab()
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener):
            sent = comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertIsNone(sent['note_id'])
        self.assertEqual([u for u, _ in calls['posts'] if u.endswith('/notes')], [])
        self.assertEqual(len([u for u, _ in calls['posts'] if u.endswith('/discussions')]), 2)

    def test_mixed_inline_and_summary_sends_only_unanchored_risks_in_note(self):
        review = {'verdicts': [
            {'verdict': 'risk', 'issue': '可定位风险', 'reason': '行内', 'hunk_ref': {'file': 'src/test.ts', 'hunk': 1}},
            {'verdict': 'risk', 'issue': '无法定位风险', 'reason': '普通评论', 'hunk_ref': {'file': 'missing.ts', 'hunk': 9}},
        ]}
        self._write_diff_and_review(review)
        p = comments.preview(self.store, self.registry, 'run1')
        self.assertTrue(p['summary_required'])
        self.assertIn('无法定位风险', p['body'])
        self.assertNotIn('可定位风险', p['body'])
        opener, calls = fake_gitlab()
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener):
            comments.publish(self.store, self.registry, 'run1', p['digest'])
        notes = [payload for url, payload in calls['posts'] if url.endswith('/notes')]
        self.assertEqual(len(notes), 1)
        self.assertIn('无法定位风险', notes[0]['body'])
        self.assertNotIn('可定位风险', notes[0]['body'])
        self.assertEqual(len([u for u, _ in calls['posts'] if u.endswith('/discussions')]), 1)

    def test_publish_inline_success_and_position(self):
        self._write_diff_and_review(two_risk_review())
        p = comments.preview(self.store, self.registry, 'run1')
        opener, calls = fake_gitlab()
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener):
            sent = comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertEqual(sent['inline'], {'sent': 2, 'failed': 0, 'unknown': 0, 'already_sent': 0, 'skipped': 0})
        discussions = [payload for url, payload in calls['posts'] if url.endswith('/discussions')]
        self.assertEqual(len(discussions), 2)
        pos = discussions[0]['position']
        self.assertEqual(pos['new_line'], 11); self.assertNotIn('old_line', pos)
        self.assertEqual(pos['head_sha'], HEAD); self.assertEqual(pos['base_sha'], BASE)
        self.assertEqual(pos['new_path'], 'src/test.ts'); self.assertEqual(pos['position_type'], 'text')
        pos2 = discussions[1]['position']
        self.assertEqual(pos2['old_line'], 5); self.assertNotIn('new_line', pos2)
        after = comments.preview(self.store, self.registry, 'run1')
        self.assertEqual([i['publication']['state'] for i in after['inline']], ['sent', 'sent'])
        self.assertEqual(after['inline'][0]['publication']['discussion_id'], 'disc1')

    def test_publish_head_mismatch_refuses_everything(self):
        self._write_diff_and_review(two_risk_review())
        p = comments.preview(self.store, self.registry, 'run1')
        opener, calls = fake_gitlab(detail_refs={'base_sha': BASE, 'start_sha': 'c' * 40, 'head_sha': 'd' * 40})
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener):
            with self.assertRaisesRegex(comments.PublishError, '不一致'):
                comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertEqual(calls['posts'], [])
        self.assertIsNone(comments.preview(self.store, self.registry, 'run1')['publication'])

    def test_publish_inline_partial_failure_and_retry(self):
        self._write_diff_and_review(two_risk_review())
        p = comments.preview(self.store, self.registry, 'run1')
        opener, calls = fake_gitlab(fail_discussions=1)
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener):
            sent = comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertEqual(sent['inline']['sent'], 1); self.assertEqual(sent['inline']['failed'], 1)
        mid = comments.preview(self.store, self.registry, 'run1')
        self.assertEqual([i['publication']['state'] for i in mid['inline']], ['failed', 'sent'])
        opener2, calls2 = fake_gitlab()
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener2):
            retried = comments.publish(self.store, self.registry, 'run1', mid['digest'])
        self.assertEqual(retried['inline']['sent'], 1); self.assertEqual(retried['inline']['already_sent'], 1)
        # retry must not repost the summary note, only the failed discussion
        self.assertEqual([u for u, _ in calls2['posts'] if u.endswith('/notes')], [])
        self.assertEqual(len([u for u, _ in calls2['posts'] if u.endswith('/discussions')]), 1)
        final = comments.preview(self.store, self.registry, 'run1')
        self.assertEqual([i['publication']['state'] for i in final['inline']], ['sent', 'sent'])

    def test_publish_inline_sent_not_resent(self):
        self._write_diff_and_review(two_risk_review())
        p = comments.preview(self.store, self.registry, 'run1')
        opener, _ = fake_gitlab()
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener):
            comments.publish(self.store, self.registry, 'run1', p['digest'])
        opener2, calls2 = fake_gitlab()
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener2):
            with self.assertRaisesRegex(comments.PublishError, '已发送'):
                comments.publish(self.store, self.registry, 'run1', p['digest'])
        self.assertEqual(calls2['posts'], [])

    def test_publish_resolves_fixed_previous_discussion(self):
        # Previous run: one sent inline discussion + one sent summary.
        prev_review = {'verdicts': [{'id': 'V-001', 'verdict': 'risk',
                                      'issue': '问题一', 'reason': '原因一',
                                      'hunk_ref': {'file': 'src/test.ts', 'hunk': 1}}]}
        (self.registry.run_dir('run1') / 'review.json').write_text(
            json.dumps(prev_review))
        with self.store.connect() as db:
            db.execute("INSERT INTO gitlab_inline_comments(run_id,verdict_key,file,line,line_kind,state,discussion_id,updated_at) VALUES ('run1','V-001','src/test.ts',11,'new','sent','disc1',0)")
            db.execute("INSERT INTO gitlab_comments(run_id,state,note_id,url,updated_at) VALUES ('run1','sent',7,'https://git.example/g/repo/-/merge_requests/1#note_7',0)")
        # Current run: no risks, but carryover says the old issue is fixed.
        self.registry.create_run('run2', {'base_sha': BASE, 'head_sha': HEAD}, status='completed')
        cur_review = {'verdicts': [], 'stats': {'carryover': [
            {'file': 'src/test.ts', 'issue': '问题一', 'prev_verdict': 'risk',
             'prev_head_sha': HEAD, 'outcome': 'fixed', 'note': '已修'}]}}
        (self.registry.run_dir('run2') / 'review.json').write_text(json.dumps(cur_review))
        with self.store.connect() as db:
            db.execute("INSERT INTO jobs(project_id,iid,base_sha,head_sha,status,ready_at,created_at,updated_at,run_id) VALUES (?,1,?,?,'completed',0,0,0,'run2')", (self.pid, BASE, HEAD))
        p = comments.preview(self.store, self.registry, 'run2')
        self.assertTrue(p['available'])
        self.assertEqual(p['carryover'][0]['outcome'], 'fixed')
        opener, calls = fake_gitlab()
        with mock.patch('urllib.request.OpenerDirector.open', side_effect=opener):
            sent = comments.publish(self.store, self.registry, 'run2', p['digest'])
        self.assertEqual(sent['cleanup']['resolved'], 1)
        self.assertEqual(sent['cleanup']['superseded'], 1)
        replies = [(u, b) for u, b in calls['posts']
                   if u.endswith('/discussions/disc1/notes')]
        self.assertEqual(len(replies), 1)
        self.assertEqual(replies[0][1]['body'], comments.CLEANUP_REPLY_FIXED)
        resolves = [(u, b) for u, b in calls['posts']
                    if u.endswith('/discussions/disc1')]
        self.assertEqual(resolves[0][1], {'resolved': True})
        with self.store.connect() as db:
            row = db.execute("SELECT state FROM gitlab_discussion_cleanup WHERE run_id='run2' AND verdict_key='V-001'").fetchone()
        self.assertEqual(row['state'], 'done')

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
