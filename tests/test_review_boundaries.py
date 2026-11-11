import copy
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import adjudicate
import recheck_report
import score
import verify_review as v


class BoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git('init', '-q')
        self.git('config', 'user.name', 'Tester')
        self.git('config', 'user.email', 'test@example.test')
        (self.repo / 'old.txt').write_text('a file to rename\n')
        (self.repo / 'image.bin').write_bytes(b'\x00before')
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        self.base = self.git('rev-parse', 'HEAD')
        self.git('mv', 'old.txt', 'new.txt')
        (self.repo / 'image.bin').write_bytes(b'\x00after')
        self.git('add', '.')
        self.git('commit', '-qm', 'head')
        self.head = self.git('rev-parse', 'HEAD')
        self.worktree = self.root / 'review-tree'
        self.git('worktree', 'add', '--detach', str(self.worktree), self.head)
        self.run_dir = self.root / 'run'
        self.run_dir.mkdir()
        self.meta = {'url': 'https://example.test/g/p/-/merge_requests/1', 'repo': str(self.repo),
                     'worktree': str(self.worktree), 'head_sha': self.head, 'base_sha': self.base,
                     'provider': 'test', 'model': 'test',
                     'baselines': {'diff_base_sha': self.base, 'merge_status': 'clean',
                                   'merge_tree_sha': self.git('rev-parse', 'HEAD^{tree}')}}
        self.candidate = {'file': 'new.txt', 'line': 1, 'severity': 'medium', 'title': 'candidate',
                          'what_changed': 'change', 'what_is_affected': 'consumer',
                          'evidence': 'source', 'expansion_trace': 'search'}
        self.source = {'findings': [self.candidate], 'unconfirmed_risks': []}
        self.write('metadata.json', self.meta)
        self.write('run.json', {'exit_code': 0, 'stop_reasons': ['stop']})
        self.write('review.json', self.source)
        (self.run_dir / 'events.jsonl').write_text('')
        (self.run_dir / 'mr.diff').write_text(self.git('diff', self.base, self.head))

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(['git', '-C', str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def write(self, name, obj):
        (self.run_dir / name).write_text(json.dumps(obj))

    def test_recheck_after_worktree_cleanup_uses_fixed_objects(self):
        manifest = v.prepare(self.run_dir, self.root / 'evidence')
        saved = {'mr': self.meta['url'], 'snapshot': {'head_sha': self.head,
                 'target_sha': self.base, 'diff_base_sha': self.base},
                 'findings': [{'id': 'C0001', 'candidate': self.candidate,
                               'model_verdict': None, 'automatic_checks': {'passed': False}}]}
        self.git('worktree', 'remove', str(self.worktree))
        # A dirty original checkout is irrelevant: evidence comes from Git objects.
        (self.repo / 'new.txt').write_text('uncommitted edit\n')
        rebuilt = v.prepare(self.run_dir, self.root / 'rebuilt')
        self.assertEqual(rebuilt['candidates'][0]['evidence'], manifest['candidates'][0]['evidence'])
        result = recheck_report.recheck(rebuilt, saved)
        self.assertEqual(result['findings'][0]['classification'], 'needs_validation')

    def test_visualization_detects_renames_and_binary_and_rejects_wrong_review(self):
        output = self.root / 'view.html'
        cmd = [sys.executable, str(ROOT / 'visualize_run.py'), str(self.run_dir), '--output', str(output)]
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        page = output.read_text()
        self.assertIn('"path":"new.txt","changed":true', page)
        self.assertIn('"path":"old.txt","changed":true', page)
        self.assertIn('"path":"image.bin","changed":true', page)
        self.assertIn('"changedFileCount":2', page)
        folder = self.run_dir / 'verification'
        folder.mkdir()
        report = {'mr': self.meta['url'], 'snapshot': {'head_sha': self.head, 'target_sha': self.base,
                  'diff_base_sha': self.base, 'merge_tree_sha': self.meta['baselines']['merge_tree_sha']},
                  'findings': [{'id': 'C0001', 'candidate': self.candidate}], 'unconfirmed_risks': []}
        (folder / 'verified-review.json').write_text(json.dumps(report))
        subprocess.run(cmd, check=True, capture_output=True, text=True)
        report['findings'][0]['candidate'] = dict(self.candidate, title='another candidate')
        (folder / 'verified-review.json').write_text(json.dumps(report))
        failed = subprocess.run(cmd, capture_output=True, text=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn('verification does not match', failed.stderr)

    def test_same_snapshot_and_configuration_cannot_be_counted_twice(self):
        report = {'mr': self.meta['url'], 'snapshot': {'head_sha': self.head,
                  'target_sha': self.base, 'diff_base_sha': self.base}, 'findings': [],
                  'unconfirmed_risks': [], 'configuration': {'model': 'example'}}
        human = v.human_template(report, {'url': report['mr']})
        human.update(status='complete', adjudicator='expert', reviewed_at='2026-11-09',
                     ground_truth_status='complete', ground_truth_provenance='retrospective')
        first = adjudicate.assess(report, human)
        second = copy.deepcopy(first)
        second['aggregate_input']['review_fingerprint'] = 'different candidate output'
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            score.aggregate([first, second])
        second['aggregate_input']['snapshot']['head_sha'] = 'a' * 40
        self.assertEqual(score.aggregate([first, second])['cases'], 2)
        del second['aggregate_input']['snapshot']
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            score.aggregate([first, second])


if __name__ == '__main__':
    unittest.main()
