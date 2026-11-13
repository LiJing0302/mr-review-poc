import tempfile
import unittest
from pathlib import Path

import review_preflight


class ReviewPreflightTest(unittest.TestCase):
    def test_unknown_tests_are_not_reported_as_absent(self):
        with tempfile.TemporaryDirectory() as tmp:
            result=review_preflight.inspect(tmp,'fixed-head',False,'codegraph')
            self.assertEqual(result['snapshot'],'fixed-head')
            self.assertEqual(result['graph']['status'],'unavailable')
            self.assertEqual(result['test_configuration']['status'],'unknown')
            self.assertFalse(result['tests_executed'])
            (Path(tmp)/'package.json').write_text('{}')
            result=review_preflight.inspect(tmp,'fixed-head',True,'codebase_memory')
            self.assertEqual(result['graph']['status'],'available')
            self.assertEqual(result['test_configuration']['observed_files'],['package.json'])
            self.assertFalse(result['tests_executed'])
