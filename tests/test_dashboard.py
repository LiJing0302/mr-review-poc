import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
spec=importlib.util.spec_from_file_location('dashboard_server',ROOT/'dashboard/server.py')
s=importlib.util.module_from_spec(spec);spec.loader.exec_module(s)

class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=pathlib.Path(self.tmp.name)
        self.repo=self.root/'repo';self.repo.mkdir()
        self.git('init','-q');self.git('config','user.name','Test');self.git('config','user.email','test@example.com')
        (self.repo/'a.txt').write_text('one\n');self.git('add','.');self.git('commit','-qm','base');self.sha=self.git('rev-parse','HEAD')
        self.git('remote','add','origin','ssh://git@example.test:2222/g/p.git')
        self.app=self.root/'app';self.app.mkdir();(self.app/'config').mkdir()
        (self.app/'config/models.json').write_text(json.dumps({'providers':{'mock':{'baseUrl':'http://localhost','models':[{'id':'fake'}]}}}))
        (self.app/'review.py').write_text('''import argparse,json,pathlib,time,os\nprint('suoxie key available:',bool(os.getenv('SUOXIE_API_KEY')),flush=True)\np=argparse.ArgumentParser()\nfor n in ("repo","input","provider","model","agent-dir","output-dir","agent-catalog-file","exploration-concurrency","exploration-timeout","aggregate-exploration-timeout","exploration-warning-ratio"):p.add_argument("--"+n)\np.add_argument("--thinking-mode",default="off");p.add_argument("--resume",action="store_true");p.add_argument("--require-codegraph",action="store_true");p.add_argument("--skip-verification",action="store_true");p.add_argument("--graph-backend",default="codegraph");a=p.parse_args()\no=pathlib.Path(a.output_dir);o.mkdir(parents=True,exist_ok=True)\n(o/"metadata.json").write_text(json.dumps(json.loads(pathlib.Path(a.input).read_text())))\n(o/"state.json").write_text(json.dumps({"status":"running","stages":{"snapshots":{"status":"running"}}}))\nprint("fake runner started",flush=True);time.sleep(.5)\n(o/"state.json").write_text(json.dumps({"status":"completed","stages":{"snapshots":{"status":"completed"}}}))\n''')
        self.catalog_patch=mock.patch.object(s.agent_catalog,'CATALOG',self.root/'agents.json');self.catalog_patch.start()
        self.old=(s.ROOT,s.RUNS,s.DASH_HOME,s.JOBS,s.MANAGED)
        s.ROOT=self.app;s.RUNS=self.app/'runs';s.DASH_HOME=s.RUNS/'dashboard';s.JOBS=s.DASH_HOME/'jobs';s.MANAGED=s.DASH_HOME/'runs'
        s.JOBS.mkdir(parents=True);s.MANAGED.mkdir(parents=True)
        self.data={'url':'https://example.test/g/p/-/merge_requests/12','repo':str(self.repo),
                   'title':'MR test','description':'','source_branch':'feature','target_branch':'master',
                   'base_sha':self.sha,'head_sha':self.sha,'provider':'mock','model':'fake','model_key':'secret-should-not-be-saved'}
    def tearDown(self):
        for _ in range(100):
            with s.LOCK: running=bool(s.ACTIVE)
            if not running:break
            time.sleep(.05)
        s.ROOT,s.RUNS,s.DASH_HOME,s.JOBS,s.MANAGED=self.old;self.catalog_patch.stop();self.tmp.cleanup()
    def git(self,*args):return subprocess.run(['git','-C',str(self.repo),*args],check=True,capture_output=True,text=True).stdout.strip()
    def test_launch_and_progress_without_persisting_key(self):
        ident=s.start_job(self.data)
        for _ in range(100):
            d=s.details('d-'+ident)
            if d['job'].get('status')=='completed':break
            time.sleep(.05)
        self.assertEqual(d['job']['status'],'completed')
        self.assertEqual(d['stages']['snapshots']['state']['status'],'completed')
        self.assertIn('fake runner started',d['console'])
        self.assertNotIn(self.data['model_key'],json.dumps(d))
        self.assertNotIn(self.data['model_key'],(s.JOBS/ident/'request.json').read_text())
    def test_selected_provider_key_is_used_and_not_saved(self):
        path=self.app/'config/models.json';data=json.loads(path.read_text())
        data['providers']['mock']['apiKey']='$SUOXIE_API_KEY';path.write_text(json.dumps(data))
        with mock.patch.dict(s.os.environ,{'SUOXIE_API_KEY':''}):
            with self.assertRaisesRegex(ValueError,'SUOXIE_API_KEY'):s.valid_input(dict(self.data,model_key=''))
            ident=s.start_job(self.data)
            for _ in range(100):
                d=s.details('d-'+ident)
                if d['job'].get('status')=='completed':break
                time.sleep(.05)
        self.assertEqual(d['job']['status'],'completed')
        self.assertIn('suoxie key available: True',d['console'])
        self.assertNotIn(self.data['model_key'],json.dumps(d))
        self.assertNotIn(self.data['model_key'],(s.JOBS/ident/'request.json').read_text())

    def test_select_codebase_memory_backend(self):
        ident=s.start_job(dict(self.data,graph_backend='codebase_memory'))
        self.assertEqual(json.loads((s.JOBS/ident/'request.json').read_text())['graph_backend'],'codebase_memory')
        for _ in range(100):
            d=s.details('d-'+ident)
            if d['job'].get('status') in ('completed','failed'):break
            time.sleep(.05)
        self.assertEqual(d['job']['status'],'completed')
        with self.assertRaisesRegex(ValueError,'不能与要求'):
            s.start_job(dict(self.data,graph_backend='codebase_memory',require_codegraph=True))
        with self.assertRaisesRegex(ValueError,'有效的代码分析方案'):
            s.start_job(dict(self.data,graph_backend='invalid'))
    def test_role_supplements_are_isolated_and_snapshotted(self):
        custom={'id':'domain','name':'领域','responsibility':'检查领域','enabled':True}
        s.agent_catalog.save_repo(str(self.repo),[custom],{'planner':'先看领域入口','domain':'领域契约','verification':'关注反例'})
        before=s.agent_catalog.snapshot(str(self.repo))
        self.assertEqual(before['role_instructions']['planner']['supplement'],'先看领域入口')
        self.assertEqual(before['role_instructions']['domain']['supplement'],'领域契约')
        s.agent_catalog.save_repo(str(self.repo),[custom],{'planner':'已修改'})
        after=s.agent_catalog.snapshot(str(self.repo))
        self.assertEqual(before['role_instructions']['planner']['supplement'],'先看领域入口')
        self.assertNotEqual(before['role_instructions']['planner']['digest'],after['role_instructions']['planner']['digest'])
        other=self.root/'other';other.mkdir();subprocess.run(['git','init','-q',str(other)],check=True)
        self.assertEqual(s.agent_catalog.snapshot(str(other))['role_instructions']['planner']['supplement'],'')

    def test_agent_flow_details_and_historical_compatibility(self):
        ident='0123456789abcdef';run=s.MANAGED/ident;run.mkdir();(s.JOBS/ident).mkdir()
        (run/'metadata.json').write_text(json.dumps({'protocol_version':'review-3-multi-agent'}))
        (run/'exploration-progress.json').write_text(json.dumps({'planner':{'status':'running'},'tasks':[{'id':'T1','direction_id':'call_chain','status':'running'}],'concurrency':4}))
        (run/'agent-1.prompt.txt').write_text('planner prompt')
        (run/'agent-1.events.jsonl').write_text(json.dumps({'type':'tool_execution_start','toolName':'dispatch_exploration'})+'\n')
        (run/'agent-task-0001.prompt.txt').write_text('worker prompt')
        (run/'agent-task-0001.phase.json').write_text(json.dumps({'report':{'summary':'完成'},'elapsed_seconds':2,
            'resolution':{'status':'limited','conclusion':'无法渲染','evidence_ids':['E1'],'unmet_conditions':['依赖缺失']},
            'timing':{'model_requests':2}}))
        entry=s.details('d-'+ident)['stages']['head-exploration']
        self.assertEqual(entry['agents']['planner']['recent_tools'],['dispatch_exploration'])
        self.assertEqual(entry['agents']['planner']['prompt'],'planner prompt')
        self.assertEqual(entry['agents']['tasks'][0]['report']['summary'],'完成')
        self.assertEqual(entry['agents']['tasks'][0]['resolution']['status'],'limited')
        self.assertEqual(entry['agents']['tasks'][0]['timing']['model_requests'],2)
        (run/'exploration-progress.json').unlink()
        self.assertNotIn('agents',s.details('d-'+ident)['stages']['head-exploration'])

    def test_new_review_disables_verification(self):
        ident=s.start_job(self.data)
        request=json.loads((s.JOBS/ident/'request.json').read_text())
        self.assertTrue(request['skip_verification'])

    def test_single_agent_shows_actual_prompt_not_catalog(self):
        ident='0123456789abcdef';run=s.MANAGED/ident;run.mkdir();(s.JOBS/ident).mkdir()
        (run/'metadata.json').write_text(json.dumps({'review_mode':'single_agent','agent_catalog':{'role_instructions':{'planner':{'default':'unused planner'}},'directions':[]}}))
        (run/'single-review.prompt.txt').write_text('actual prompt and diff')
        entry=s.details('d-'+ident)['stages']['head-exploration']
        self.assertNotIn('agent-instructions.json',entry['artifacts'])
        self.assertNotIn('agent_catalog',entry)
        self.assertEqual(entry['artifacts']['single-agent-prompt.json']['user_prompt'],'actual prompt and diff')
        self.assertIsNone(entry['artifacts']['single-agent-prompt.json']['system_prompt'])
        (run/'single-review.system.txt').write_text('actual system prompt')
        self.assertEqual(s.details('d-'+ident)['stages']['head-exploration']['artifacts']['single-agent-prompt.json']['system_prompt'],'actual system prompt')

    def test_single_agent_trace_preserves_all_calls_and_pairs_out_of_order(self):
        ident='0123456789abcdef';run=s.MANAGED/ident;run.mkdir();(s.JOBS/ident).mkdir()
        (run/'metadata.json').write_text(json.dumps({'review_mode':'single_agent'}))
        events=[{'type':'turn_start'},
                {'type':'tool_execution_start','toolCallId':'1','toolName':'read','args':{'path':'a.ts'}},
                {'type':'tool_execution_start','toolCallId':'2','toolName':'codegraph_explore','args':{'query':'f'}},
                {'type':'tool_execution_end','toolCallId':'2','isError':True,'result':{'content':[{'text':'failed'}]}},
                {'type':'tool_execution_end','toolCallId':'1','isError':False,'result':{'content':[{'text':'source'}]}},
                {'type':'turn_start'}, {'type':'tool_execution_start','toolCallId':'3','toolName':'grep','args':{'pattern':'x'}}]
        (run/'single-review.events.jsonl').write_text(''.join(json.dumps(e)+'\n' for e in events)+'{"type":')
        trace=s.details('d-'+ident)['stages']['head-exploration']['artifacts']['single-agent-tool-trace.json']
        self.assertEqual(trace['count'],3);self.assertEqual(trace['model_turns_observed'],2);self.assertEqual(trace['unparsed_lines'],1)
        self.assertEqual([x['status'] for x in trace['calls']],['成功','失败','未观察到结束事件'])
        self.assertEqual(trace['calls'][0]['result']['content'][0]['text'],'source')
        self.assertEqual(trace['calls'][1]['arguments'],{'query':'f'})
        self.assertEqual(trace['calls'][2]['turn'],2)

    def test_dashscope_thinking_model_support(self):
        self.assertTrue(s.supports_thinking_switch('dashscope', 'qwen3.7-plus'))
        self.assertTrue(s.supports_thinking_switch('dashscope', 'qwen3.8-flash'))
        self.assertTrue(s.supports_thinking_switch('dashscope', 'qwen3.6-plus'))
        self.assertFalse(s.supports_thinking_switch('other', 'qwen3.7-plus'))

    def test_thinking_defaults_off_and_validates_support(self):
        ident=s.start_job(self.data)
        request=json.loads((s.JOBS/ident/'request.json').read_text())
        self.assertFalse(request['thinking_enabled'])
        with self.assertRaisesRegex(ValueError,'不支持'):
            s.start_job(dict(self.data,thinking_enabled=True))
        with self.assertRaisesRegex(ValueError,'格式无效'):
            s.start_job(dict(self.data,thinking_enabled='false'))

    def test_thinking_enabled_is_saved_and_passed_to_runner(self):
        with mock.patch.object(s,'supports_thinking_switch',return_value=True):
            ident=s.start_job(dict(self.data,thinking_enabled=True))
            request=json.loads((s.JOBS/ident/'request.json').read_text())
            self.assertTrue(request['thinking_enabled'])
            for _ in range(100):
                with s.LOCK: active=ident in s.ACTIVE
                if not active: break
                time.sleep(.05)
            self.assertEqual(json.loads((s.JOBS/ident/'job.json').read_text())['status'],'completed')

    def test_concurrency_defaults_to_three_and_rejects_more(self):
        with self.assertRaisesRegex(ValueError,'1 到 3'):
            s.start_job(dict(self.data,exploration_concurrency=4))
        ident=s.start_job(self.data)
        self.assertEqual(json.loads((s.JOBS/ident/'request.json').read_text())['exploration_concurrency'],3)
        entry=s.details('d-'+ident)['stages']['head-exploration']
        self.assertEqual([d['id'] for d in entry['agent_catalog']['directions']],
                         [d['id'] for d in s.agent_catalog.BUILTINS])

    def test_catalog_snapshot_and_stop(self):
        custom={'id':'domain','name':'领域','responsibility':'检查领域','signals':'信号','focus':'src','methods':'读取','stop_conditions':'完成','enabled':True}
        s.agent_catalog.save_repo(str(self.repo),[custom])
        ident=s.start_job(dict(self.data,exploration_concurrency=2))
        for _ in range(100):
            with s.LOCK: proc=s.ACTIVE.get(ident)
            if proc is not None: break
            time.sleep(.01)
        snapshot=json.loads((s.JOBS/ident/'agent-catalog.json').read_text())
        self.assertEqual(snapshot['directions'][-1]['id'],'domain')
        custom['enabled']=False;s.agent_catalog.save_repo(str(self.repo),[custom])
        self.assertEqual(json.loads((s.JOBS/ident/'agent-catalog.json').read_text()),snapshot)
        self.assertEqual(json.loads((s.JOBS/ident/'request.json').read_text())['exploration_concurrency'],2)
        s.stop_job(ident)
        for _ in range(100):
            if s.details('d-'+ident)['job'].get('status')=='interrupted':break
            time.sleep(.03)
        self.assertEqual(s.details('d-'+ident)['job']['status'],'interrupted')

    def test_project_mismatch_and_missing_commit_fail(self):
        bad=dict(self.data,url='https://example.test/g/other/-/merge_requests/12')
        with self.assertRaisesRegex(ValueError,'不匹配'):s.valid_input(bad)
        bad=dict(self.data,head_sha='a'*40)
        ident=s.start_job(bad)
        for _ in range(100):
            d=s.details('d-'+ident)
            if d['job'].get('status')=='failed':break
            time.sleep(.05)
        self.assertIn('缺少固定提交',d['job']['error'])
    def test_gitlab_api_uses_diff_snapshot(self):
        class Response:
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def read(self):return json.dumps({'title':'test','source_branch':'feature','target_branch':'master','diff_refs':{'base_sha':'b'*40,'start_sha':'c'*40,'head_sha':'d'*40}}).encode()
        with mock.patch.object(s.urllib.request,'build_opener') as opener:
            opener.return_value.open.return_value=Response()
            result=s.load_mr(str(self.repo),self.data['url'],'token')
        self.assertEqual(result['base_sha'],'c'*40);self.assertEqual(result['diff_base_sha'],'b'*40)
    def test_http_requires_token_and_rejects_other_origin(self):
        http=s.ThreadingHTTPServer(('127.0.0.1',0),s.Handler)
        thread=threading.Thread(target=http.serve_forever,daemon=True);thread.start()
        url='http://127.0.0.1:'+str(http.server_port)+'/api/runs'
        try:
            with self.assertRaises(urllib.error.HTTPError) as err:urllib.request.urlopen(url)
            self.assertEqual(err.exception.code,403)
            req=urllib.request.Request(url,headers={'X-Dashboard-Token':s.TOKEN})
            self.assertEqual(json.load(urllib.request.urlopen(req))['runs'],[])
            req=urllib.request.Request(url,headers={'X-Dashboard-Token':s.TOKEN,'Origin':'https://attacker.test'})
            with self.assertRaises(urllib.error.HTTPError) as err:urllib.request.urlopen(req)
            self.assertEqual(err.exception.code,403)
        finally:http.shutdown();http.server_close()

if __name__=='__main__':unittest.main()
