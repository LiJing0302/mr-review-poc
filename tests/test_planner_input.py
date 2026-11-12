import hashlib
import json
from pathlib import Path
import tempfile
import unittest

import planner_input
import agent_catalog
import exploration_protocol


class PlannerInputTests(unittest.TestCase):
    def test_logic_review_scope_is_shared_by_agents(self):
        policy = agent_catalog.COMMON_POLICY
        for phrase in ('代码逻辑和技术风险', '不为布局效果', '不能因为文件属于 UI 而跳过逻辑'):
            self.assertIn(phrase, policy)
        self.assertIn('视觉、布局效果与业务或需求正确性不在本次评审范围', planner_input.SYSTEM_PROMPT)
        self.assertIn('不要验证视觉效果或业务需求', exploration_protocol.WORKER_SYSTEM)
        self.assertIn('不要仅因需求、业务规则或视觉验收未知', exploration_protocol.prompt_contract(planner=True))

    def test_small_diff_is_complete_in_one_page(self):
        text = 'diff --git a/a.ts b/a.ts\n@@ -1 +1 @@\n-old\n+new\n'
        packet = planner_input.prepare(text)
        self.assertEqual(packet['page_count'], 1)
        self.assertEqual(packet['pages'][0]['diff'], text)
        self.assertEqual(packet['sha256'], hashlib.sha256(text.encode()).hexdigest())

    def test_large_diff_and_long_lines_are_lossless_and_bounded(self):
        text = ('+你好\n' * 7000) + ('+' * 50000) + '\n+tail\n'
        packet = planner_input.prepare(text)
        self.assertGreater(packet['page_count'], 1)
        self.assertEqual(''.join(p['diff'] for p in packet['pages']), text)
        for page in packet['pages']:
            self.assertLessEqual(len(page['diff']), planner_input.PAGE_CHARS)
            self.assertEqual(text[page['start_char']:page['end_char']], page['diff'])

    def test_empty_diff_is_explicit(self):
        self.assertEqual(planner_input.prepare('')['pages'][0]['diff'], '')

    def test_index_cross_page_and_responsibility_refs(self):
        text = ('diff --git a/state.ts b/state.ts\nnew file mode 100644\n'
                '--- /dev/null\n+++ b/state.ts\n@@ -0,0 +1,2 @@\n+create\n+update\n'
                'diff --git a/view.ts b/view.ts\n--- a/view.ts\n+++ b/view.ts\n'
                '@@ -1 +1 @@\n-old\n+consume\n')
        packet=planner_input.prepare(text, 70)
        self.assertEqual([f['change_type'] for f in packet['file_index']], ['added','modified'])
        state=packet['file_index'][0];view=packet['file_index'][1]
        self.assertGreater(len(state['pages']),1)
        record={'subject':'state','observed':'created and consumed','unknown':'lifecycle',
                'diff_refs':[{'file':'state.ts','page':state['pages'][0]},{'file':'view.ts','page':view['pages'][0]}], 'task_ids':['T1']}
        self.assertFalse(planner_input.responsibility_errors([record],packet,set(state['pages']+view['pages']),{'T1'}))
        self.assertTrue(planner_input.responsibility_errors([record],packet,{state['pages'][0]},{'T1'}))
        record['task_ids']=['unknown']
        self.assertTrue(planner_input.responsibility_errors([record],packet,set(range(1,packet['page_count']+1)),{'T1'}))

    def test_task_references_cannot_invent_bodies_or_duplicate_ids(self):
        self.assertEqual(planner_input.reference_errors(['T1', 'T2']), [])
        self.assertEqual(planner_input.reference_errors([]), [])
        for invalid in (None, ['T1', 'T1'], [{'id': 'T1'}], ['../task']):
            self.assertTrue(planner_input.reference_errors(invalid))

    def test_timing_reports_dispatch_and_each_model_turn(self):
        events = [
            {'type': 'request_start', 'at': 1000},
            {'type': 'response_headers', 'at': 1200},
            {'type': 'dispatch_accepted', 'at': 2500},
            {'type': 'dispatch_accepted', 'at': 2501},
            {'type': 'turn_end', 'at': 2600},
            {'type': 'request_start', 'at': 2700},
            {'type': 'turn_end', 'at': 3700},
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'timing.jsonl'
            path.write_text('\n'.join(json.dumps(e) for e in events))
            self.assertEqual(planner_input.timing_summary(path), {
                'model_requests': 2, 'tool_calls': 0, 'tool_output_bytes': 0, 'first_dispatch_seconds': 1.5,
                'request_start_to_turn_end_seconds': [1.6, 1.0]})

    def test_timing_handles_missing_and_interrupted_logs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'timing.jsonl'
            empty = {'model_requests': 0, 'tool_calls': 0, 'tool_output_bytes': 0, 'first_dispatch_seconds': None,
                     'request_start_to_turn_end_seconds': []}
            self.assertEqual(planner_input.timing_summary(path), empty)
            path.write_text('broken\nnull\n{"type":"request_start","at":"bad"}\n'
                            '{"type":"turn_end","at":500}\n'
                            '{"type":"request_start","at":1000}\n{"type":')
            self.assertEqual(planner_input.timing_summary(path), {
                **empty, 'model_requests': 1})


if __name__ == '__main__':
    unittest.main()
