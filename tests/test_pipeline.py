"""Pipeline tests for review.py (multi-agent flow).

The old two-phase flow (head-exploration + scope-audit via run_phase, with
verification inside review.py) was replaced by the multi-agent flow:
Agent 1 (planner, diff-only tools) dispatches exploration tasks to workers
(which hold the graph tools), scope-audit is skipped by design, --resume is
rejected, and verification lives in verify_review.py as a separate CLI.
These tests exercise the current flow end to end with a mock model server.
"""
import json, pathlib, re, subprocess, sys, tempfile, threading, unittest
import review
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT=pathlib.Path(__file__).resolve().parents[1]

CANDIDATE={'file':'sample.ts','line':1,'version':'head','severity':'medium','title':'检查调用方','what_changed':'返回值变化','what_is_affected':'调用方','evidence':'代码变化','expansion_trace':'查询 greet','trigger':'调用时','adverse_impact':'调用方行为可能变化','change_origin':'introduced'}

def _user_text(messages):
 text=''
 for m in messages:
  if m.get('role')!='user': continue
  content=m.get('content')
  if isinstance(content,str): text=content
  elif isinstance(content,list): text=''.join(p.get('text','') for p in content if isinstance(p,dict))
 return text

def _direction_id(prompt):
 m=re.search(r'可派发方向：(\[.*?\])。',prompt,re.S)
 if m:
  try:
   dirs=json.loads(m.group(1))
   if dirs: return dirs[0]['id']
  except (ValueError,TypeError,KeyError): pass
 return 'call_chain'

def _evidence_id(user_text):
 m=re.search(r'任务资料：(\{.*)',user_text,re.S)
 if m:
  try:
   prepared=json.loads(m.group(1))
   ev=prepared.get('evidence') or []
   if ev and isinstance(ev[0],dict) and ev[0].get('id'): return ev[0]['id']
  except (ValueError,TypeError): pass
 return None

def _cbm_project(prompt):
 m=re.search(r'Codebase Memory 索引 project：([A-Za-z0-9_]+)',prompt) or re.search(r'Codebase Memory project=([A-Za-z0-9_]+)',prompt)
 return m.group(1) if m else None

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def do_POST(self):
  data=json.loads(self.rfile.read(int(self.headers['Content-Length']))); self.server.payloads.append(data); messages=data['messages']
  prompt=json.dumps(messages,ensure_ascii=False)
  user_text=_user_text(messages)
  self.server.prompts.append(prompt)
  tool_msgs=[m for m in messages if m.get('role')=='tool']
  schema_name=data.get('response_format',{}).get('json_schema',{}).get('name')
  if schema_name=='mr_review_exploration':
   # Planner format step: convert the saved source losslessly; fill a
   # missing tasks field from the runner's actual dispatch records.
   original=user_text.split('<exploration_source>\n',1)[1].rsplit('\n</exploration_source>',1)[0]
   self.server.format_calls+=1
   if self.server.format_fail_once and self.server.format_calls==1:
    text='invalid'
   else:
    obj=review.lossless_duplicate_object(original)
    if 'tasks' not in obj:
     m=re.search(r'<actual_dispatched_task_ids>\n(.*?)\n</actual_dispatched_task_ids>',user_text,re.S)
     obj['tasks']=json.loads(m.group(1)) if m else []
    text=json.dumps(obj,ensure_ascii=False)
   delta={'content':text};finish='stop'
  elif '你是 Agent 1' in prompt:
   if not tool_msgs:
    task={'id':'T1','direction_id':_direction_id(prompt),'change_file':'sample.ts','change_location':'sample.ts:1 greet','change_fact':'返回值变化','potential_impact':'调用方行为可能变化','question':'调用方是否受到影响？','evidence':'diff 中 greet 返回值由 hi 改为 hello','scope':'sample.ts 的调用方','stop_condition':'确认调用方是否受影响','clues':[{'id':'C1','known_fact':'greet 返回值变化','hypothesis':'调用方可能受影响','question':'调用方是否受到影响？','potential_impact':'调用方行为可能变化','stop_condition':'确认调用方'}],'diff_refs':[{'file':'sample.ts','page':1}]}
    delta={'tool_calls':[{'id':'dispatch-1','type':'function','function':{'name':'dispatch_exploration','arguments':json.dumps(task,ensure_ascii=False)}}]};finish='tool_calls'
   else:
    reply={'summary':'候选','findings':[],'expansion_trace':['sample.ts'],'unconfirmed_risks':[],
           'questions':[] if self.server.no_followups else [{'id':'Q1','question':'调用方是否受到影响？','files':['sample.ts'],'status':'open','evidence':'检查调用方','task_ids':['T1']}],
           'tasks':['T1']}
    if self.server.exploration_format=='narrative':
     reply.pop('tasks')  # missing required field: formatter must fill it from dispatch records
    text=json.dumps(reply,ensure_ascii=False)
    if self.server.exploration_format is True:
     text=text[:-1]+', "questions": []}'  # duplicate key: strict parse fails, lossless format merges
    delta={'content':text};finish='stop'
  elif '你是探索 Agent' in prompt:
   n=len(tool_msgs)
   if self.server.graph_mode in ('call','cbm') and n==0:
    ev=_evidence_id(user_text)
    delta={'tool_calls':[{'id':'graph-test','type':'function','function':{'name':'review_graph','arguments':json.dumps({'operation':'symbol','query':'greet','evidence_id':ev,'reason':'核查 greet 的调用方'},ensure_ascii=False)}}]};finish='tool_calls'
   else:
    ev=_evidence_id(user_text)
    finding=dict(CANDIDATE,origin='dependency_impact',evidence_ids=[ev] if ev else [],clue_ids=['C1'])
    report={'summary':'候选','findings':[finding],'expansion_trace':['查询 greet'],'unconfirmed_risks':[],'questions':[],
            'clue_results':[{'clue_id':'C1','status':'found_candidate','conclusion':'调用方可能受影响','evidence_ids':[ev] if ev else [],'unmet_conditions':[]}],
            'resolution':{'status':'confirmed','conclusion':'已确认候选','evidence_ids':[ev] if ev else [],'unmet_conditions':[]}}
    delta={'tool_calls':[{'id':'finish-1','type':'function','function':{'name':'finish_exploration','arguments':json.dumps(report,ensure_ascii=False)}}]};finish='tool_calls'
  else:
   delta={'content':json.dumps({'summary':'候选','findings':[],'expansion_trace':[],'unconfirmed_risks':[],'questions':[],'tasks':[]},ensure_ascii=False)};finish='stop'
  response=('data: '+json.dumps({'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':delta,'finish_reason':finish}]})+'\n\ndata: [DONE]\n\n').encode()
  self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response)

class PipelineTest(unittest.TestCase):
 def test_nonempty_candidate_end_to_end(self):
  self.run_pipeline('call',False,True)
 def test_optional_graph_not_called_continues(self):
  self.run_pipeline('none',False,True)
 def test_required_graph_not_called_fails(self):
  self.run_pipeline('none',True,False)
 def test_unavailable_graph_falls_back(self):
  self.run_pipeline('unavailable',False,True)
 def test_codebase_memory_real_index_and_mcp(self):
  import codebase_memory
  if not codebase_memory.BINARY.is_file():
   self.skipTest('Codebase Memory binary is not installed in this environment')
  self.run_pipeline('cbm',False,True,diverged=True)
 def test_diverged_target_merge_impact_not_assessed(self):
  self.run_pipeline('none',False,True,diverged=True)
 def test_diverged_without_open_questions_still_completes(self):
  self.run_pipeline('none',False,True,diverged=True,no_followups=True)
 def test_no_open_questions_skips_followup_audit(self):
  self.run_pipeline('none',False,True,no_followups=True)
 def test_question_keeps_task_linkage(self):
  self.run_pipeline('none',False,True)
 def test_resume_rejected_in_multi_agent_mode(self):
  self.run_pipeline('none',False,True,resume_check=True)
 def test_same_snapshot_can_repeat_and_cleanup(self):
  self.run_pipeline('none',False,True,repeat=True)
 def test_planner_format_uses_structured_schema(self):
  self.run_pipeline('call',False,True,exploration_format=True,check_format_payloads=True)
 def test_structured_exploration_keeps_tools(self):
  self.run_pipeline('call',False,True,exploration_format=True)
 def test_narrative_formatter_marks_unverified_limit(self):
  self.run_pipeline('call',False,True,exploration_format='narrative')
 def test_formatter_failure_fails_run(self):
  self.run_pipeline('call',False,True,exploration_format=True,format_fail_once=True)
 def test_thinking_settings_carried_to_all_calls(self):
  self.run_pipeline('call',False,True,exploration_format=True)
 def run_pipeline(self,graph_mode,required,success,diverged=False,no_followups=False,exploration_format=False,format_fail_once=False,repeat=False,resume_check=False,check_format_payloads=False):
  with tempfile.TemporaryDirectory() as t:
   root=pathlib.Path(t);repo=root/'repo';repo.mkdir()
   def git(*args):return subprocess.run(['git','-C',str(repo),*args],capture_output=True,text=True,check=True).stdout.strip()
   git('init','-q');git('config','user.name','test');git('config','user.email','test@example.com')
   (repo/'sample.ts').write_text('export function greet() { return "hi"; }\n');git('add','.');git('commit','-qm','base');base=git('rev-parse','HEAD')
   (repo/'sample.ts').write_text('export function greet() { return "hello"; }\n');git('commit','-qam','head');head=git('rev-parse','HEAD')
   target=base
   if diverged:
    git('checkout','-qb','target',base);(repo/'consumer.ts').write_text('import { greet } from "./sample"; greet().toUpperCase();\n');git('add','.');git('commit','-qm','consumer');target=git('rev-parse','HEAD');git('checkout','--detach',head)
   server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.graph_mode=graph_mode;server.exploration_format=exploration_format;server.format_fail_once=format_fail_once;server.format_calls=0;server.prompts=[];server.payloads=[];server.no_followups=no_followups;threading.Thread(target=server.serve_forever,daemon=True).start()
   try:
    cfg=root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'mock':{'baseUrl':f'http://127.0.0.1:{server.server_port}/v1','api':'openai-completions','apiKey':'fake','models':[{'id':'fake','contextWindow':100000,'maxTokens':8192,'samplingParams':{'chat_template_kwargs':{'enable_thinking':True,'reasoning_effort':'high'}}}]}}}))
    mr=root/'mr.json';mr.write_text(json.dumps({'url':'https://example.test/group/repo/-/merge_requests/1','source_branch':'src','target_branch':'main','base_sha':target,'head_sha':head,'title':'test','description':'test'}))
    out=root/'result';cmd=[sys.executable,str(ROOT/'review.py'),'--repo',str(repo),'--input',str(mr),'--provider','mock','--model','fake','--agent-dir',str(cfg),'--output-dir',str(out)]
    if graph_mode=='unavailable':cmd=[sys.executable,'-c','import pathlib,review; review.EXT=pathlib.Path("/nonexistent-codegraph-extension"); review.main()']+cmd[2:]
    if required:cmd.append('--require-codegraph')
    if graph_mode=='cbm':cmd.extend(['--graph-backend','codebase_memory'])
    p=subprocess.run(cmd,capture_output=True,text=True,timeout=180,cwd=ROOT)
    if format_fail_once:
     self.assertNotEqual(p.returncode,0,p.stdout);self.assertEqual(server.format_calls,1);return
    state=json.loads((out/'run.json').read_text());self.assertEqual(state['codegraph']['state'],{'call':'succeeded','cbm':'succeeded','none':'not_called','unavailable':'unavailable'}[graph_mode])
    if not success:
     self.assertNotEqual(p.returncode,0);self.assertIn('requires at least one successful graph call',p.stderr);self.assertTrue((out/'review.json').exists());return
    self.assertEqual(p.returncode,0,p.stdout+'\n'+p.stderr)
    self.assertTrue(server.payloads)
    self.assertTrue(all(x.get('chat_template_kwargs')=={'enable_thinking':True,'reasoning_effort':'high'} for x in server.payloads))
    final_report=json.loads((out/'review.json').read_text())
    self.assertEqual(len(final_report['findings']),1)
    self.assertEqual(final_report['findings'][0]['file'],'sample.ts')
    self.assertEqual(final_report['findings'][0]['task_id'],'T1')
    self.assertEqual(final_report['findings'][0]['version'],'head')
    self.assertEqual(json.loads((out/'state.json').read_text())['status'],'completed_with_limits')
    self.assertEqual(state['scope']['followup_audit'],'not_run')
    self.assertEqual(json.loads((out/'state.json').read_text())['stages']['scope-audit']['status'],'skipped')
    if graph_mode=='call':
     self.assertTrue(any('CodeGraph' in x for x in final_report['limitations']))
     events=json.loads((out/'exploration-evidence.json').read_text())['tool_calls']
     self.assertTrue(any(x['tool']=='codegraph_explore' and x['outcome']=='success' for x in events))
    if graph_mode=='cbm':
     self.assertTrue(any('Codebase Memory' in x for x in final_report['limitations']))
     idx=json.loads((out/'index.json').read_text()); self.assertEqual(set(idx['indexes']),{'head','merge'})
     self.assertNotEqual(idx['indexes']['head']['project'],idx['indexes']['merge']['project'])
     events=json.loads((out/'exploration-evidence.json').read_text())['tool_calls']
     self.assertTrue(any(x['tool']=='mcp__mr_cbm__search_graph' and x['outcome']=='success' and x['arguments']['project']==idx['indexes']['head']['project'] for x in events))
    if graph_mode=='unavailable':
     self.assertTrue(json.loads((out/'index.json').read_text())['error'])
    if diverged:
     self.assertEqual(state['scope']['merge_impact'],'not_assessed')
     self.assertTrue(any('目标分支已偏离' in x for x in final_report['limitations']))
    else:
     self.assertEqual(state['scope']['merge_impact'],'same_as_head')
    if no_followups:
     self.assertEqual(final_report['questions'],[])
    else:
     self.assertEqual(final_report['questions'][0]['id'],'agent-1:Q1')
     self.assertEqual(final_report['questions'][0]['task_ids'],['T1'])
     self.assertEqual(final_report['questions'][0]['status'],'open')
    if exploration_format:
     phase=json.loads((out/'agent-1.phase.json').read_text())
     self.assertEqual(phase['structured_output']['type'],'prompt_then_extract_then_format')
     self.assertTrue((out/'agent-1.format.response.txt').exists())
     if exploration_format=='narrative':
      self.assertEqual(phase['formatting']['preservation'],'unverified')
      self.assertTrue(any('格式转换无法自动验证' in x for x in final_report['limitations']))
     else:
      self.assertEqual(phase['formatting']['preservation'],'verified_equal')
     if check_format_payloads:
      sent=[x for x in server.payloads if x.get('response_format',{}).get('json_schema',{}).get('name')=='mr_review_exploration']
      self.assertEqual(len(sent),1);self.assertTrue(all(not x.get('tools') for x in sent))
      explore=[x for x in server.payloads if '你是 Agent 1' in json.dumps(x.get('messages',[]),ensure_ascii=False)]
      self.assertTrue(explore);self.assertTrue(all('response_format' not in x for x in explore))
    else:
     self.assertFalse(any(x.get('response_format',{}).get('json_schema',{}).get('name')=='mr_review_exploration' for x in server.payloads))
    if resume_check:
     resumed=subprocess.run(cmd+['--resume'],capture_output=True,text=True,timeout=60,cwd=ROOT)
     self.assertNotEqual(resumed.returncode,0);self.assertIn('不支持失败恢复',resumed.stderr)
    if repeat:
     other=root/'result-2';repeat_cmd=cmd.copy();repeat_cmd[repeat_cmd.index(str(out))]=str(other)
     repeated=subprocess.run(repeat_cmd,capture_output=True,text=True,timeout=180,cwd=ROOT);self.assertEqual(repeated.returncode,0,repeated.stdout+repeated.stderr)
     self.assertNotEqual(json.loads((out/'metadata.json').read_text())['worktree'],json.loads((other/'metadata.json').read_text())['worktree'])
     cleaned=subprocess.run([sys.executable,str(ROOT/'review.py'),'--cleanup-run',str(other)],capture_output=True,text=True,timeout=60,cwd=ROOT);self.assertEqual(cleaned.returncode,0,cleaned.stdout+cleaned.stderr)
     self.assertTrue((other/'review.json').exists())
   finally:
    server.shutdown();server.server_close()
    if graph_mode=='cbm' and (root/'result/metadata.json').is_file():
     import codebase_memory
     meta=json.loads((root/'result/metadata.json').read_text())
     for version in ('head','merge'):
      project=codebase_memory.project_name(meta,version)
      local=codebase_memory.environment({'PATH':'/usr/bin:/bin'},root,project)
      subprocess.run([str(codebase_memory.BINARY),'cli','delete_project','--project',project],env=local,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30)
if __name__=='__main__':unittest.main()
