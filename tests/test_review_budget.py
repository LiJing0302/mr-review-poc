import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from review_budget import ShadowBudget


class ShadowBudgetTests(unittest.TestCase):
    def test_live_elapsed_alert_does_not_wait_for_agent_to_finish(self):
        with tempfile.TemporaryDirectory() as directory, patch('review_budget.time.monotonic') as clock:
            clock.return_value=0;path=Path(directory)/'budget.json'
            budget=ShadowBudget(path,{'worker':{'elapsed_seconds':2},'global':{'elapsed_seconds':3}})
            budget.start_agent('T1');clock.return_value=4;budget.refresh()
            data=json.loads(path.read_text())
            self.assertEqual(data['agents']['T1']['elapsed_seconds_observed'],4)
            self.assertEqual({x['scope'] for x in data['alerts']},{'worker','global'})
            self.assertNotIn('elapsed_seconds',data['agents']['T1'])
            clock.return_value=5;budget.finish_agent('T1')
            self.assertEqual(json.loads(path.read_text())['agents']['T1']['elapsed_seconds'],5)

    def test_elapsed_timing_is_accumulated_across_planner_sessions(self):
        with tempfile.TemporaryDirectory() as directory, patch('review_budget.time.monotonic') as clock:
            clock.return_value=0
            path=Path(directory)/'budget.json'
            budget=ShadowBudget(path,{'planner':{'elapsed_seconds':3},'global':{'elapsed_seconds':5}})
            budget.start_agent('agent-1'); clock.return_value=2; budget.finish_agent('agent-1')
            budget.start_agent('agent-1'); clock.return_value=6; budget.finish_agent('agent-1')
            result=json.loads(path.read_text())
            self.assertEqual(result['agents']['agent-1']['elapsed_seconds'],6)
            self.assertEqual({a['scope'] for a in result['alerts']},{'planner','global'})
            self.assertEqual(result['mode'],'shadow')

    def test_parallel_agents_are_counted_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'budget.json'; budget=ShadowBudget(path)
            def worker(agent):
                for _ in range(20): budget.record(agent,'tool_call')
                budget.record(agent,'model_request');budget.record(agent,'tool_output',42)
            threads=[threading.Thread(target=worker,args=(f'T{i}',)) for i in range(4)]
            for t in threads:t.start()
            for t in threads:t.join()
            result=json.loads(path.read_text())
            self.assertEqual(result['totals'],{'model_requests':4,'tool_calls':80,'tool_output_bytes':168})
            self.assertEqual(result['mode'],'shadow');self.assertEqual(result['enforcement'],'not_enabled')
            self.assertEqual(result['agents']['T1']['tool_calls'],20)
            with self.assertRaises(ValueError):budget.record('T1','tool_output',-1)

    def test_configured_thresholds_are_observed_without_blocking(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'budget.json'
            budget=ShadowBudget(path,{'planner':{'model_requests':1},'global':{'model_requests':2}})
            self.assertTrue(budget.record('agent-1','model_request')['accepted'])
            self.assertTrue(budget.record('T1','model_request')['accepted'])
            result=json.loads(path.read_text())
            self.assertEqual({a['scope'] for a in result['alerts']},{'planner','global'})
            self.assertEqual(result['totals']['model_requests'],2)

    def test_formatter_and_failed_telemetry_are_visible(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'budget.json'; budget=ShadowBudget(path)
            budget.record('agent-1','model_request',phase='format')
            budget.note_telemetry_failures('agent-1',2)
            data=json.loads(path.read_text())
            self.assertEqual(data['totals']['model_requests'],1)
            self.assertEqual(data['agents']['agent-1']['format_requests'],1)
            self.assertEqual(data['agents']['agent-1']['telemetry_failures'],2)
            with self.assertRaises(ValueError): budget.record('agent-1','model_request',phase='unknown')
