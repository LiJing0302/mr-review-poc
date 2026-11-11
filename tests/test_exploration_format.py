import json
import unittest
from unittest import mock
import pathlib
import tempfile
import types
import review


class ExplorationFormatTest(unittest.TestCase):
    def test_duplicate_questions_preserve_both_arrays(self):
        source='{"questions":[{"id":"Q1"}],"questions":[]}'
        with self.assertRaisesRegex(ValueError, 'duplicate JSON field'):
            review.parse_exploration(source)
        self.assertEqual(review.lossless_duplicate_object(source)['questions'], [{'id':'Q1'}])

    def test_reject_ambiguous_nested_or_scalar_duplicate(self):
        for source in ('{"summary":"one","summary":"two"}', '{"questions":[{"id":"one","id":"two"}]}'):
            with self.subTest(source=source), self.assertRaises(ValueError):
                review.lossless_duplicate_object(source)

    def test_generic_nested_repeated_arrays(self):
        self.assertEqual(review.lossless_duplicate_object('{\"future\":{\"items\":[1],\"items\":[2],\"same\":true,\"same\":true}}'), {'future':{'items':[1,2],'same':True}})

    def test_comparison_accepts_reordering_and_tracks_added_content(self):
        source={'items':[{'text':'a'},{'text':'b'}]}
        self.assertEqual(review.compare_preserved(source,{'items':[{'text':'b'},{'text':'a'}],'extra':[]}), (True,False))
        self.assertEqual(review.compare_preserved(source,{'items':[{'text':'a'},{'text':'b'}],'extra':'claim'}), (True,True))
        self.assertEqual(review.compare_preserved(source,{'items':[{'text':'a'}]}), (False,False))

    def test_schema_checks_types_and_unknown_fields(self):
        schema={'type':'object','properties':{'items':{'type':'array','items':{'type':'integer'}}},'required':['items'],'additionalProperties':False}
        self.assertTrue(review.schema_errors({'items':[True],'extra':1},schema))
        self.assertFalse(review.schema_errors({'items':[1]},schema))

    def test_complete_fence_only(self):
        self.assertEqual(review.parse_exploration('```json\n{"summary":"ok"}\n```'), {'summary':'ok'})
        self.assertEqual(review.parse_exploration('text {"summary":"ok"}'),{'summary':'ok'})

    def test_extracts_unique_json_from_prose_and_fences(self):
        source='任务已派发。\n\n```json\n{"summary":"ok","tasks":["T1","T2"]}\n```\n审查结束。'
        expected={'summary':'ok','tasks':['T1','T2']}
        self.assertEqual(review.parse_exploration(source),expected)
        self.assertEqual(review.lossless_duplicate_object(source),expected)
        self.assertEqual(review.verify_review.parse_review_source('结果：\n```JSON\n{"verdicts":[]}\n```'),{'verdicts':[]})

    def test_multiple_or_competing_json_results_are_not_silently_selected(self):
        for source in (
            '```json\n{"tasks":[]}\n```\n```json\n{"tasks":["T1"]}\n```',
            '{"tasks":[]}\n```json\n{"tasks":["T1"]}\n```',
            '```json\n{"tasks":[]}\n```\n{"tasks":["T1"]}',
            '{"tasks":[],"nested":{"summary":"child"}',
            '[{"tasks":[]}]'):
            with self.subTest(source=source),self.assertRaises(ValueError):
                review.parse_exploration(source)

    def test_extraction_handles_escaped_strings_and_incomplete_markdown(self):
        expected={'summary':'嵌套 {braces} [arrays] 和 "引号" \\ escape','items':[{'value':'}'}]}
        source=json.dumps(expected,ensure_ascii=False)
        for text in (source, '说明：'+source+'\n结束', '```json\n'+source+'\n', '\ufeff'+source):
            self.assertEqual(review.parse_exploration(text),expected)
        for text in ('{"items":[{"value":"ok"}]', '{"items":[}', '{"a":"unterminated}', '没有JSON'):
            with self.subTest(text=text),self.assertRaises(ValueError):review.parse_exploration(text)

    def test_wrapping_does_not_bypass_duplicate_field_checks(self):
        source='```json\n{"questions":[{"id":"Q1"}],"questions":[]}\n```'
        with self.assertRaisesRegex(ValueError,'duplicate JSON field'):
            review.parse_exploration(source)
        self.assertEqual(review.lossless_duplicate_object(source)['questions'],[{'id':'Q1'}])

    def test_code_fences_inside_evidence_strings_are_ordinary_data(self):
        expected={'evidence':'包含 ```json 示例和 ``` 代码'}
        source=json.dumps(expected)
        self.assertEqual(review.parse_exploration(source),expected)
        self.assertEqual(review.parse_exploration('```json\n'+source+'\n```'),expected)

    def test_planner_formatter_cannot_invent_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=pathlib.Path(tmp);(out/'models.json').write_text(json.dumps({'providers':{'test':{'api':'openai-completions'}}}))
            source={'summary':'ok','findings':[],'expansion_trace':[],'unconfirmed_risks':[],'questions':[],'tasks':[]}
            target=dict(source,tasks=[{'id':'T1','direction_id':'call_chain','change_file':'a.ts','question':'q','evidence':'e','stop_condition':'stop'}])
            event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':json.dumps(target)}]}}
            def run(*args,**kwargs):
                kwargs['stdout'].write(json.dumps(event)+'\n'); return types.SimpleNamespace(returncode=0)
            args=types.SimpleNamespace(agent_dir=tmp,provider='test',model='test',exploration_timeout=1)
            with mock.patch.object(review,'run_process',side_effect=run):
                _,details=review.format_exploration(json.dumps(source),out,'test',out,args,{},planner=True)
            self.assertIn('formatter changed or invented exploration tasks',details['errors'])

    def test_formatter_cannot_drop_questions(self):
        with tempfile.TemporaryDirectory() as tmp:
            out=pathlib.Path(tmp);(out/'models.json').write_text(json.dumps({'providers':{'test':{'api':'openai-completions'}}}))
            source='{"summary":"ok","findings":[],"expansion_trace":[],"unconfirmed_risks":[],"questions":[{"id":"Q1","question":"why","files":[],"status":"open","evidence":"test"}],"questions":[]}'
            response='{"summary":"ok","findings":[],"expansion_trace":[],"unconfirmed_risks":[],"questions":[]}'
            event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':response}]}}
            def run(*args,**kwargs):
                kwargs['stdout'].write(json.dumps(event)+'\n'); return types.SimpleNamespace(returncode=0)
            args=types.SimpleNamespace(agent_dir=tmp,provider='test',model='test',exploration_timeout=1)
            with mock.patch.object(review,'run_process',side_effect=run):
                _,details=review.format_exploration(source,out,'test',out,args,{})
            self.assertIn('formatter changed or omitted exploration content',details['errors'])

    def test_planner_formatter_preserves_extensions_and_uses_strict_no_tools(self):
        from exploration_protocol import planner_schema
        source={'findings':[],'expansion_trace':[],'unconfirmed_risks':[],'questions':[],
                'tasks':['T1'],'domain_note':{'details':['保留领域证据']}}
        response=dict(source,summary='原文没有总结，未新增评审事实')
        with tempfile.TemporaryDirectory() as tmp:
            out=pathlib.Path(tmp);(out/'models.json').write_text(json.dumps({'providers':{'test':{'api':'openai-completions'}}}))
            def run(cmd,**kwargs):
                self.assertIn('--no-tools',cmd)
                schema=json.loads(pathlib.Path(kwargs['env']['MR_EXPLORATION_SCHEMA']).read_text())
                self.assertFalse(schema['additionalProperties'])
                self.assertIn('domain_note',schema['required'])
                self.assertIn('details',schema['properties']['domain_note']['required'])
                event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':json.dumps(response)}]}}
                kwargs['stdout'].write(json.dumps(event)+'\n');return types.SimpleNamespace(returncode=0)
            args=types.SimpleNamespace(agent_dir=tmp,provider='test',model='test',exploration_timeout=1)
            with mock.patch.object(review,'run_process',side_effect=run):
                result,details=review.format_exploration(json.dumps(source),out,'test',out,args,{},
                    planner=True,task_refs=True,output_schema=planner_schema(),dispatched_tasks=['T1'])
            self.assertFalse(details['errors']);self.assertEqual(result['domain_note'],source['domain_note'])
            self.assertEqual(details['preservation'],'unverified')

    def test_formatter_cannot_choose_between_multiple_results(self):
        from exploration_protocol import planner_schema
        response={'summary':'ok','findings':[],'expansion_trace':[],'unconfirmed_risks':[],'questions':[],'tasks':[]}
        source=json.dumps(response)+'\n'+json.dumps(dict(response,summary='conflict'))
        with tempfile.TemporaryDirectory() as tmp:
            out=pathlib.Path(tmp);(out/'models.json').write_text(json.dumps({'providers':{'test':{'api':'openai-completions'}}}))
            def run(*args,**kwargs):
                event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':json.dumps(response)}]}}
                kwargs['stdout'].write(json.dumps(event)+'\n');return types.SimpleNamespace(returncode=0)
            args=types.SimpleNamespace(agent_dir=tmp,provider='test',model='test',exploration_timeout=1)
            with mock.patch.object(review,'run_process',side_effect=run):
                _,details=review.format_exploration(source,out,'test',out,args,{},planner=True,
                    task_refs=True,output_schema=planner_schema(),dispatched_tasks=[])
            self.assertTrue(any('multiple JSON' in e for e in details['errors']))
