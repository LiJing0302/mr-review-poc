"""GitLab MR resolution and dashboard creation, without external services."""
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from review4 import mrcreate
from review4.snapshot import create_snapshot, remove_snapshot
from test_review4_create import TestCreateEndpoint, _git, _git_out


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self
    def __exit__(self, *args):
        self.close()


class GitLabResolutionTests(unittest.TestCase):
    def test_url_validation(self):
        for url in ('https://user:token@git.example/g/p/-/merge_requests/1',
                    'https://git.example/g/p/-/merge_requests/1?x=1',
                    'https://git.example/g/../p/-/merge_requests/1',
                    'https://git.example/g/p/-/merge_requests/0'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                mrcreate.parse_gitlab_mr(url)
        self.assertEqual(mrcreate.parse_gitlab_mr(
            'https://git.example/g/sub/p/-/merge_requests/23')[1:], ('g/sub/p', '23'))

    def test_fixed_snapshot_and_secret_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / 'repo'
            repo.mkdir()
            _git(repo, 'init', '-b', 'main')
            _git(repo, 'config', 'user.email', 'a@b')
            _git(repo, 'config', 'user.name', 'test')
            (repo / 'file').write_text('base')
            _git(repo, 'add', 'file')
            _git(repo, 'commit', '-m', 'base')
            base = _git_out(repo, 'rev-parse', 'HEAD')
            (repo / 'file').write_text('head')
            _git(repo, 'commit', '-am', 'head')
            head = _git_out(repo, 'rev-parse', 'HEAD')
            _git(repo, 'remote', 'add', 'origin', 'https://git.example/g/p.git')
            data = {'diff_refs': {'base_sha': base, 'head_sha': head},
                    'title': 'Test MR', 'description': 'MR context'}
            opener = mock.Mock()
            opener.open.return_value = FakeResponse(json.dumps(data).encode())
            with mock.patch('urllib.request.build_opener', return_value=opener):
                result = mrcreate.load_gitlab_mr(repo, 'https://git.example/g/p/-/merge_requests/1', 'secret-token')
            req = opener.open.call_args.args[0]
            self.assertEqual(req.get_header('Private-token'), 'secret-token')
            self.assertNotIn('secret-token', req.full_url)
            self.assertEqual((result['base_sha'], result['head_sha']), (base, head))
            self.assertNotIn('secret-token', json.dumps(result))
            self.assertEqual(result['description'], 'MR context')
            with tempfile.TemporaryDirectory() as snapdir:
                snap = create_snapshot(str(repo), head_sha=head, base_sha=base, worktree_parent=snapdir)
                try:
                    self.assertEqual(_git_out(snap.worktree_path, 'rev-parse', 'HEAD'), head)
                    self.assertEqual((Path(snap.worktree_path) / 'file').read_text(), 'head')
                finally:
                    remove_snapshot(snap)
            with self.assertRaisesRegex(ValueError, 'origin 不匹配'):
                mrcreate.load_gitlab_mr(repo, 'https://git.example/other/p/-/merge_requests/1', 'secret-token')

    def test_fetch_missing_fixed_head_without_exposing_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source'
            source.mkdir()
            _git(source, 'init', '-b', 'main')
            _git(source, 'config', 'user.email', 'a@b')
            _git(source, 'config', 'user.name', 'test')
            (source / 'file').write_text('base')
            _git(source, 'add', 'file')
            _git(source, 'commit', '-m', 'base')
            base = _git_out(source, 'rev-parse', 'HEAD')
            local = root / 'local'
            subprocess.run(['git', 'clone', str(source), str(local)], check=True, capture_output=True)
            _git(local, 'remote', 'set-url', 'origin', 'https://git.example/g/p.git')
            (source / 'file').write_text('head')
            _git(source, 'commit', '-am', 'head')
            head = _git_out(source, 'rev-parse', 'HEAD')
            _git(source, 'update-ref', 'refs/merge-requests/1/head', head)
            opener = mock.Mock()
            opener.open.return_value = FakeResponse(json.dumps(
                {'diff_refs': {'base_sha': base, 'head_sha': head}}).encode())
            real_run = subprocess.run
            fetches = []
            def run(args, **kwargs):
                if 'fetch' in args:
                    fetches.append((list(args), dict(kwargs['env'])))
                    args = list(args)
                    args[args.index('origin')] = str(source)
                    kwargs['env'] = {k: v for k, v in kwargs['env'].items() if not k.startswith('GIT_CONFIG_')}
                return real_run(args, **kwargs)
            with mock.patch('urllib.request.build_opener', return_value=opener), \
                 mock.patch('review4.mrcreate.subprocess.run', side_effect=run):
                result = mrcreate.load_gitlab_mr(local, 'https://git.example/g/p/-/merge_requests/1', 'secret-token')
            self.assertEqual(result['head_sha'], head)
            self.assertEqual(_git_out(local, 'cat-file', '-t', head), 'commit')
            self.assertEqual(_git_out(local, 'rev-parse', 'HEAD'), base)
            self.assertTrue(fetches)
            self.assertNotIn('secret-token', str(fetches[0][0]))
            self.assertEqual(fetches[0][1]['GIT_TERMINAL_PROMPT'], '0')
            self.assertTrue(fetches[0][1]['GIT_CONFIG_VALUE_0'].startswith('Authorization: Basic '))

    def test_missing_gitlab_refs_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _git(repo, 'init')
            _git(repo, 'remote', 'add', 'origin', 'git@git.example:g/p.git')
            opener = mock.Mock()
            opener.open.return_value = FakeResponse(b'{"diff_refs": {}}')
            with mock.patch('urllib.request.build_opener', return_value=opener):
                with self.assertRaises(ValueError):
                    mrcreate.load_gitlab_mr(repo, 'https://git.example/g/p/-/merge_requests/1', 'secret')


class GitLabCreateEndpointTests(TestCreateEndpoint):
    def test_gitlab_creates_pinned_run_without_token(self):
        result = {'base_sha': self.base, 'head_sha': self.head,
                  'url': 'https://git.example/g/p/-/merge_requests/1',
                  'title': 'Test MR', 'description': 'MR context'}
        with mock.patch('review4.serve.mrcreate.load_gitlab_mr', return_value=result) as load:
            status, data = self._request('POST', '/api/runs', {
                'mode': 'gitlab', 'mr_url': result['url'],
                'gitlab_token': 'gitlab-secret', 'require_approval': False})
        self.assertEqual(status, 201, data)
        self.assertEqual((data['base_sha'], data['head_sha']), (self.base, self.head))
        load.assert_called_once_with(str(self.repo), result['url'], 'gitlab-secret')
        argv = self.calls[-1]['argv']
        self.assertEqual(argv[argv.index('--head')+1], self.head)
        description = Path(argv[argv.index('--mr-description')+1])
        self.assertEqual(description.read_text(), 'MR context')
        record = json.loads((self.runs_root / data['run_id'] / 'status.json').read_text())
        self.assertEqual(record['mr_url'], result['url'])
        self.assertNotIn('gitlab-secret', json.dumps(record))
        self.assertNotIn('gitlab-secret', json.dumps(argv))
        self.assertNotIn('gitlab-secret', json.dumps(self.calls[-1]['env_extra']))
