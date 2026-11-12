import copy
import unittest

import exploration_protocol
import planner_input
import review


class PlannerSchemaTest(unittest.TestCase):
    def test_all_object_properties_are_required_and_closed(self):
        def check(node):
            if node.get('type') == 'object':
                optional={'clue_ids','change_responsibilities','unmet_conditions','requirement_status'}
                self.assertEqual(set(node['required']), set(node['properties'])-optional)
                self.assertIs(node['additionalProperties'], False)
                for child in node['properties'].values(): check(child)
            if 'items' in node: check(node['items'])
            for child in node.get('anyOf', []): check(child)
        schema = exploration_protocol.planner_schema()
        check(schema)
        self.assertEqual(schema['properties']['tasks'], {'type': 'array', 'items': {'type': 'string'}})
        self.assertNotIn('resolution', schema['properties'])
        self.assertNotIn('evidence_ids', schema['properties']['findings']['items']['properties'])

    def test_simple_report_and_unassigned_question(self):
        schema = exploration_protocol.planner_schema()
        report = {'summary': '固定diff没有需要外扩的具体疑问', 'findings': [],
                  'expansion_trace': [], 'unconfirmed_risks': [], 'questions': [], 'tasks': []}
        self.assertFalse(review.schema_errors(report, schema))
        report['questions'] = [{'id': 'Q1', 'question': '需求是否改变', 'files': ['a.ts'],
                                'status': 'open', 'evidence': '缺少需求依据', 'task_ids': []}]
        self.assertFalse(review.schema_errors(report, schema))
        self.assertFalse(planner_input.reference_errors([], report))
        del report['questions'][0]['task_ids']
        self.assertTrue(review.schema_errors(report, schema))
        del report['tasks']
        self.assertTrue(review.schema_errors(report, schema))

    def test_role_contracts_are_independent_and_do_not_mutate_shared_schema(self):
        original = copy.deepcopy(exploration_protocol.schema(True))
        exploration_protocol.planner_schema()
        self.assertEqual(exploration_protocol.schema(True), original)
        self.assertIn('"tasks": []', exploration_protocol.prompt_contract(planner=True))
        self.assertNotIn('"tasks": []', exploration_protocol.prompt_contract(True))


if __name__ == '__main__': unittest.main()
