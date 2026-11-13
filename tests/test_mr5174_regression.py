"""Human-labelled fixed-snapshot cases; no model wording is treated as truth."""
import hashlib
import json
from pathlib import Path
import unittest
import tempfile

import planner_input
import review_eval

ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / 'tests/fixtures/mr_5174_review_cases.json'


class MR5174Regression(unittest.TestCase):
    def test_custom_fixed_snapshot_cases_are_not_tied_to_5174(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);run=root/'run';run.mkdir()
            diff=b'other repository diff'; (run/'mr.diff').write_bytes(diff)
            fixture={'head':'1'*40,'base':'2'*40,'diff_sha256':hashlib.sha256(diff).hexdigest(),
                     'cases':[{'id':'custom_case','expected':'manual check'}]}
            reference=root/'cases.json';reference.write_text(json.dumps(fixture))
            for name,data in {'metadata.json':{'head_sha':fixture['head'],'base_sha':fixture['base']},
                              'review.json':{},'exploration-progress.json':{},'state.json':{}}.items():
                (run/name).write_text(json.dumps(data))
            result=review_eval.summarize(run,{'custom_case':{'status':'pass','note':'checked'}},reference)
            self.assertEqual(result['cases'][0]['human_assessment']['status'],'pass')
            with self.assertRaisesRegex(ValueError,'selected fixed snapshot'):
                review_eval.summarize(run,reference=CASES)

    def test_labels_and_fixed_snapshot(self):
        fixture = json.loads(CASES.read_text())
        self.assertEqual({c['id'] for c in fixture['cases']}, {
            'conversation_lifecycle', 'message_test', 'mock_delivery', 'chat_api', 'metro_hash'})
        for run_id in fixture['historical_baselines'].values():
            run = ROOT / 'runs/dashboard/runs' / run_id
            if not (run / 'mr.diff').exists():
                continue
            meta = json.loads((run / 'metadata.json').read_text())
            self.assertEqual(meta['head_sha'], fixture['head'])
            self.assertEqual(meta['base_sha'], fixture['base'])
            text = (run / 'mr.diff').read_text()
            self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), fixture['diff_sha256'])
            index = planner_input.prepare(text)['file_index']
            paths = {item['head_path'] for item in index}
            self.assertIn('src/screens/ai/hooks/useChatController.ts', paths)
            self.assertIn('src/screens/ai/components/ConversationList.tsx', paths)
            self.assertIn('src/screens/ai/AIChatPage.tsx', paths)
            summary=review_eval.summarize(run, {'message_test':{'status':'unclear','note':'未运行测试'}})
            self.assertEqual(summary['cases'][1]['human_assessment']['status'],'unclear')
            self.assertEqual(summary['cases'][0]['human_assessment']['status'],'unassessed')
            with self.assertRaises(ValueError): review_eval.summarize(run, {'unknown':{'status':'pass','note':'x'}})


if __name__ == '__main__': unittest.main()
