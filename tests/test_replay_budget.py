import json
from pathlib import Path
import tempfile
import unittest
from replay_budget import replay


class ReplayBudgetTests(unittest.TestCase):
    def test_counts_observed_events_and_keeps_missing_usage_unknown(self):
        events = [{'type': 'turn_start'}, {'type': 'tool_execution_start'},
                  {'type': 'tool_execution_end'},
                  {'type': 'message_end', 'message': {'role': 'assistant', 'usage': {'input': 5}}},
                  {'type': 'message_end', 'message': {'role': 'assistant', 'usage': {'input': 7}}}]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'events.jsonl'
            path.write_text('\n'.join(map(json.dumps, events))+'\ninvalid\n')
            data = replay(path)
        self.assertEqual((data['turn_starts'], data['tool_calls'], data['tool_results']), (1, 1, 1))
        self.assertEqual(data['usage']['input'], 12)
        self.assertIsNone(data['usage']['output'])
        self.assertEqual(data['invalid_lines'], 1)
