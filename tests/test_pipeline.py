import json, os, pathlib, re, subprocess, sys, tempfile, threading, unittest
import verify_review as v
import review
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT=pathlib.Path(__file__).resolve().parents[1]
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args):pass
 def do_POST(self):
  data=json.loads(self.rfile.read(int(self.headers['Content-Length']))); self.server.payloads.append(data); messages=data['messages']
  prompt=json.dumps(messages,ensure_ascii=False)
  latest=json.dumps(next((m.get('content') for m in reversed(messages) if m.get('role')=='user'),''),ensure_ascii=False)
  self.server.prompts.append(prompt)
  if data.get('response_format',{}).get('json_schema',{}).get('name')=='mr_review_exploration':
   content=next(x['content'] for x in messages if x.get('role')=='user')
   text=content if isinstance(content,str) else ''.join(part.get('text','') for part in content if isinstance(part,dict))
   original=text.split('<exploration_source>\n',1)[1].rsplit('\n</exploration_source>',1)[0]
   self.server.format_calls+=1
   if self.server.exploration_format=='narrative': original=original.removeprefix('说明：')
   text='invalid' if self.server.format_fail_once and self.server.format_calls==1 else json.dumps(review.lossless_duplicate_object(original),ensure_ascii=False)
   delta={'content':text};finish='stop'
  elif data.get('response_format',{}).get('json_schema',{}).get('name')=='mr_review_verdicts':
   content=next(x['content'] for x in messages if x.get('role')=='user')
   text=content if isinstance(content,str) else ''.join(part.get('text','') for part in content if isinstance(part,dict))
   original=text.split('<verification_source>\n',1)[1].rsplit('\n</verification_source>',1)[0]
   delta={'content':original.removeprefix('前文：')};finish='stop'
  elif '你是 MR 评审核验员' in prompt and getattr(self.server,'structured',False) and not any(x.get('role')=='tool' for x in messages):
   path=re.search(r'候选证据文件：([^。]+)',prompt).group(1)
   delta={'tool_calls':[{'id':'review-read','type':'function','function':{'name':'read','arguments':json.dumps({'path':path})}}]};finish='tool_calls'
  elif '你是 MR 评审核验员' in prompt:
   path=re.search(r'候选证据文件：([^。]+)',prompt).group(1)
   manifest=json.loads(pathlib.Path(path).read_text());reply={'verdicts':[]}
   for item in manifest['candidates']:
    c=item['candidate'];version=c.get('version','head');ref=v.snapshot_refs(manifest['metadata'])[version]
    quote=v.blob(pathlib.Path(manifest['metadata']['worktree']),ref,c['file'])[c['line']-1]
    if getattr(self.server,'verification_format',False): quote=quote.split(chr(34))[0]
    verdict={'id':item['id'],'classification':'needs_validation','corrected_title':'检查调用方','trigger':'调用时','change_origin':'introduced','reasoning':'代码有变更','counterevidence':'尚需验证调用方','candidate_consistent':True,'recommended_validation':'运行测试','citations':[{'version':version,'file':c['file'],'line':c['line'],'quote':quote}], 'claim_schema':'1','validation_scope':'unknown'}
    verdict['claims']=[{'role':role,'statement':role,'status':'unresolved','reason':'needs further evidence','evidence':[]} for role in ('change','trigger','relationship','impact','origin')]
    reply['verdicts'].append(verdict)
   content=json.dumps(reply,ensure_ascii=False)
   if getattr(self.server,'verification_format',False): content='前文：'+content
   delta={'content':content}; finish='stop'
  elif self.server.graph_mode=='cbm' and not any(x.get('role')=='tool' for x in messages):
   project=re.search(r'Codebase Memory 索引 project：([a-zA-Z0-9_]+)',prompt).group(1)
   delta={'tool_calls':[{'id':'cbm-test','type':'function','function':{'name':'mcp__mr_cbm__search_graph','arguments':json.dumps({'project':project,'name_pattern':'greet','limit':3})}}]};finish='tool_calls'
  elif self.server.graph_mode=='call' and not any(x.get('role')=='tool' for x in messages):
   delta={'tool_calls':[{'id':'graph-test','type':'function','function':{'name':'codegraph_explore','arguments':json.dumps({'query':'greet'})}}]};finish='tool_calls'
  elif getattr(self.server,'read_mode',False) and not any(x.get('role')=='tool' for x in messages):
   delta={'tool_calls':[{'id':'read-source','type':'function','function':{'name':'read','arguments':json.dumps({'path':'consumer.ts' if '当前文件版本：merge' in prompt else 'sample.ts'})}}]};finish='tool_calls'
  else:
   candidate={'file':'sample.ts','line':1,'severity':'medium','title':'检查调用方','what_changed':'返回值变化','what_is_affected':'调用方','evidence':'代码变化','expansion_trace':'查询 greet'}
   audit='阶段：scope-audit' in latest
   if audit:
    self.server.audit_calls+=1
    self.server.audit_has_head=any(m.get('role')=='assistant' and '候选' in json.dumps(m.get('content'),ensure_ascii=False) for m in messages)
   findings=[candidate]
   if self.server.diverged:
    findings=[]
    if audit:
     cwd=pathlib.Path(re.search(r'当前 worktree: ([^；]+)',latest).group(1))
     self.server.merge_consumer_observed=(cwd/'consumer.ts').exists()
     candidate=dict(candidate,file='consumer.ts',version='merge');findings=[candidate]
   reply={'summary':'候选','findings':findings,'expansion_trace':['sample.ts'],'unconfirmed_risks':[],
          'questions':[] if audit or self.server.no_followups else [{'id':'Q1','question':'调用方是否受到影响？','files':['sample.ts'],'status':'open','evidence':'检查调用方'}]}
   if audit:
    manifest_path=re.search(r'输入文件：([^；]+)',latest).group(1)
    followups=json.loads(pathlib.Path(manifest_path).read_text())['followups']
    reply['audit_checks']=[{'id':item['id'],'status':'closed' if self.server.close_followup or item['id']=='M0001' else 'open','evidence':'merge consumer.ts:1：已核实' if item['id']=='M0001' else 'head sample.ts:1：已核实' if self.server.close_followup else '调用方需要进一步验证'} for item in followups]
   if not audit and getattr(self.server,'exploration_format',False):
    for item in reply['findings']: item['version']='head'
   text=json.dumps(reply,ensure_ascii=False)
   if not audit and self.server.exploration_format=='narrative': text='说明：'+text
   elif not audit and getattr(self.server,'exploration_format',False): text=text[:-1]+', \"questions\": []}'
   if audit and self.server.fail_once and self.server.audit_calls==1:text='example '+text
   delta={'content':text};finish='stop'
  response=('data: '+json.dumps({'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':delta,'finish_reason':finish}]})+'\n\ndata: [DONE]\n\n').encode()
  self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response)

class PipelineTest(unittest.TestCase):
 def test_structured_verification_sends_schema(self):
  self.run_pipeline('none',False,True,structured=True)
 def test_verification_formatter_carries_thinking_settings(self):
  self.run_pipeline('none',False,True,structured=True,verification_format=True)
 def test_structured_exploration_keeps_tools_and_audit_context(self):
  self.run_pipeline('call',False,True,exploration_structured=True,exploration_format=True)
 def test_narrative_formatter_marks_unverified_limit(self):
  self.run_pipeline('call',False,True,exploration_structured=True,exploration_format='narrative')
 def test_formatter_failure_resumes_without_repeating_exploration(self):
  self.run_pipeline('call',False,True,exploration_structured=True,exploration_format=True,format_fail_once=True)
 def test_nonempty_candidate_end_to_end(self):
  self.run_pipeline('call',False,True)
 def test_codebase_memory_real_index_and_mcp(self):
  self.run_pipeline('cbm',False,True,diverged=True)
 def test_optional_graph_not_called_continues(self):
  self.run_pipeline('none',False,True)
 def test_required_graph_not_called_fails(self):
  self.run_pipeline('none',True,False)
 def test_unavailable_graph_falls_back(self):
  self.run_pipeline('unavailable',False,True)
 def test_merge_audit_discovers_a_target_only_consumer(self):
  self.run_pipeline('none',False,True,diverged=True)
 def test_merge_audit_runs_even_without_open_questions(self):
  self.run_pipeline('none',False,True,diverged=True,no_followups=True)
 def test_failed_audit_resumes_without_repeating_successful_exploration(self):
  self.run_pipeline('none',False,True,fail_once=True)
 def test_same_snapshot_can_repeat_and_successful_run_can_resume(self):
  self.run_pipeline('none',False,True,repeat=True)
 def test_no_open_questions_skips_followup_model_call(self):
  self.run_pipeline('none',False,True,no_followups=True)
 def test_followup_resolution_updates_question_and_keeps_evidence(self):
  self.run_pipeline('none',False,True,close_followup=True)
 def run_pipeline(self,graph_mode,required,success,diverged=False,fail_once=False,repeat=False,structured=False,no_followups=False,close_followup=False,exploration_structured=False,exploration_format=False,format_fail_once=False,verification_format=False):
  with tempfile.TemporaryDirectory() as t:
   root=pathlib.Path(t);repo=root/'repo';repo.mkdir()
   def git(*args):return subprocess.run(['git','-C',str(repo),*args],capture_output=True,text=True,check=True).stdout.strip()
   git('init','-q');git('config','user.name','test');git('config','user.email','test@example.com')
   (repo/'sample.ts').write_text('export function greet() { return "hi"; }\n');git('add','.');git('commit','-qm','base');base=git('rev-parse','HEAD')
   (repo/'sample.ts').write_text('export function greet() { return "hello"; }\n');git('commit','-qam','head');head=git('rev-parse','HEAD')
   target=base
   if diverged:
    git('checkout','-qb','target',base);(repo/'consumer.ts').write_text('import { greet } from \"./sample\"; greet().toUpperCase();\n');git('add','.');git('commit','-qm','consumer');target=git('rev-parse','HEAD');git('checkout','--detach',head)
   server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.graph_mode=graph_mode;server.structured=structured;server.exploration_format=exploration_format;server.format_fail_once=format_fail_once;server.verification_format=verification_format;server.format_calls=0;server.prompts=[];server.payloads=[];server.diverged=diverged;server.fail_once=fail_once;server.no_followups=no_followups;server.close_followup=close_followup;server.audit_calls=0;server.audit_has_head=False;server.merge_consumer_observed=False;threading.Thread(target=server.serve_forever,daemon=True).start()
   try:
    cfg=root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'mock':{'baseUrl':f'http://127.0.0.1:{server.server_port}/v1','api':'openai-completions','apiKey':'fake','verificationStructuredOutput':structured,'explorationStructuredOutput':exploration_structured,'models':[{'id':'fake','contextWindow':100000,'maxTokens':8192,'samplingParams':{'chat_template_kwargs':{'enable_thinking':True,'reasoning_effort':'high'}}}]}}}))
    mr=root/'mr.json';mr.write_text(json.dumps({'url':'https://example.test/group/repo/-/merge_requests/1','source_branch':'src','target_branch':'main','base_sha':target,'head_sha':head,'title':'test','description':'test'}))
    out=root/'result';cmd=[sys.executable,str(ROOT/'review.py'),'--repo',str(repo),'--input',str(mr),'--provider','mock','--model','fake','--agent-dir',str(cfg),'--output-dir',str(out)]
    if graph_mode=='unavailable':cmd=[sys.executable,'-c','import pathlib,review; review.EXT=pathlib.Path("/nonexistent-codegraph-extension"); review.main()']+cmd[2:]
    if required:cmd.append('--require-codegraph')
    if graph_mode=='cbm':cmd.extend(['--graph-backend','codebase_memory'])
    p=subprocess.run(cmd,capture_output=True,text=True,timeout=90,cwd=ROOT)
    if format_fail_once:
     self.assertNotEqual(p.returncode,0,p.stdout);self.assertEqual(server.format_calls,1)
     p=subprocess.run(cmd+['--resume'],capture_output=True,text=True,timeout=90,cwd=ROOT)
     self.assertEqual(len(list((out/'pi-sessions').glob('head-exploration.attempt-*/*.jsonl'))),1)
     self.assertEqual(server.format_calls,2)
    if fail_once:
     self.assertNotEqual(p.returncode,0,p.stdout);self.assertEqual(json.loads((out/'state.json').read_text())['stages']['scope-audit']['status'],'failed')
     self.assertTrue((out/'head-exploration.phase.json').exists());p=subprocess.run(cmd+['--resume'],capture_output=True,text=True,timeout=90,cwd=ROOT)
     self.assertEqual(len(list((out/'pi-sessions/head-exploration.attempt-001').glob('*.jsonl'))),1)
     self.assertEqual(server.audit_calls,2);self.assertTrue((out/'scope-audit.attempt-001.events.jsonl').exists())
     parents=[]
     for session in sorted((out/'pi-sessions').glob('scope-audit.attempt-*/*.jsonl')):
      parents.append(json.loads(session.read_text().splitlines()[0])['parentSession'])
     self.assertEqual(len(parents),2);self.assertEqual(parents[0],parents[1])
    state=json.loads((out/'run.json').read_text());self.assertEqual(state['codegraph']['state'],{'call':'succeeded','cbm':'succeeded','none':'not_called','unavailable':'unavailable'}[graph_mode])
    if graph_mode=='unavailable':self.assertTrue(any('CodeGraph 索引或扩展不可用' in x for x in server.prompts))
    if not success:
     self.assertNotEqual(p.returncode,0);self.assertIn('requires at least one successful graph call',p.stderr);self.assertTrue((out/'review.json').exists());return
    self.assertEqual(p.returncode,0,p.stdout+'\n'+p.stderr)
    if no_followups and not diverged:
     self.assertEqual(server.audit_calls,0);self.assertTrue(json.loads((out/'scope-audit.phase.json').read_text())['skipped_no_followups'])
    else:self.assertTrue(server.audit_has_head)
    self.assertTrue(server.payloads)
    self.assertTrue(all(x.get('chat_template_kwargs')=={'enable_thinking':True,'reasoning_effort':'high'} for x in server.payloads))
    if exploration_structured:
     sent=[x for x in server.payloads if x.get('response_format',{}).get('json_schema',{}).get('name')=='mr_review_exploration']
     self.assertEqual(len(sent),2 if format_fail_once else 1);self.assertTrue(all(not x.get('tools') for x in sent))
     explore=[x for x in server.payloads if '阶段：head-exploration' in json.dumps(x.get('messages',[]),ensure_ascii=False)]
     self.assertTrue(explore);self.assertTrue(all('response_format' not in x for x in explore))
     phase=json.loads((out/'head-exploration.phase.json').read_text())
     self.assertEqual(phase['structured_output'],'separate_json_schema');self.assertEqual(len(phase['report']['questions']),1)
     if exploration_format=='narrative':
      self.assertEqual(phase['formatting']['preservation'],'unverified')
      self.assertTrue(json.loads((out/'review.json').read_text())['limitations'])
      self.assertEqual(json.loads((out/'state.json').read_text())['status'],'completed_with_limits')
      self.assertIn('格式转换可能遗漏', (out/'verification/复核报告.md').read_text())
     else:self.assertEqual(phase['formatting']['preservation'],'verified_equal')
     self.assertTrue((out/'head-exploration.attempt-001.format.response.txt').exists())
    else:
     self.assertFalse(any(x.get('response_format',{}).get('json_schema',{}).get('name')=='mr_review_exploration' for x in server.payloads))
    if close_followup:
     exploration=json.loads((out/'review.json').read_text());self.assertEqual(exploration['questions'][0]['status'],'closed');self.assertIn('sample.ts:1',exploration['followup_checks'][0]['evidence']);self.assertEqual(exploration['unconfirmed_risks'],[])
    final_report=json.loads((out/'review.json').read_text())
    if graph_mode=='cbm':
     self.assertTrue(any('Codebase Memory' in x for x in final_report['limitations']))
     idx=json.loads((out/'index.json').read_text()); self.assertEqual(set(idx['indexes']),{'head','merge'})
     self.assertNotEqual(idx['indexes']['head']['project'],idx['indexes']['merge']['project'])
     events=json.loads((out/'exploration-evidence.json').read_text())['tool_calls']
     self.assertTrue(any(x['tool']=='mcp__mr_cbm__search_graph' and x['outcome']=='success' and x['arguments']['project']==idx['indexes']['head']['project'] for x in events))
    if graph_mode=='call':
     self.assertTrue(any('CodeGraph' in x for x in final_report['limitations']))
     self.assertEqual(json.loads((out/'state.json').read_text())['status'],'completed_with_limits')
    if diverged:
     self.assertTrue(any(x['id']=='M0001' and x['status']=='open' for x in final_report['followup_checks']))
     self.assertTrue(any('合入影响' in x['question'] for x in final_report['unconfirmed_risks']))
    result=json.loads((out/'verification/verified-review.json').read_text());self.assertEqual(result['limitations'],final_report['limitations']);self.assertTrue(result['structurally_complete']);self.assertEqual(result['findings'][0]['classification'],'needs_validation');self.assertTrue(result['findings'][0]['automatic_checks']['passed'])
    if structured:
     sent=[payload for payload in server.payloads if '你是 MR 评审核验员' in json.dumps(payload.get('messages',[]),ensure_ascii=False)]
     formatted=[payload for payload in server.payloads if payload.get('response_format')]
     self.assertTrue(sent);self.assertTrue(all('response_format' not in x for x in sent))
     self.assertTrue(any(any(m.get('role')=='tool' for m in x['messages']) for x in sent))
     if verification_format:
      self.assertTrue(any(x.get('response_format',{}).get('json_schema',{}).get('name')=='mr_review_verdicts' for x in formatted))
     else:self.assertFalse(formatted)
     self.assertEqual(json.loads((out/'verification/verification-identity.json').read_text())['structured_output']['mode'],'separate_json_schema')
     batch=result['batches'][0];self.assertTrue(batch['tool_calls']);self.assertEqual(batch['formatting'] is None,not verification_format)
     self.assertTrue((out/'verification/batch-001.review.response.txt').exists());self.assertEqual((out/'verification/batch-001.format.response.txt').exists(),verification_format)
    self.assertEqual(result['exploration_status']['codegraph']['state'],state['codegraph']['state'])
    self.assertIn(('Codebase Memory' if graph_mode=='cbm' else 'CodeGraph')+' 状态：'+state['codegraph']['state'],(out/'verification/复核报告.md').read_text())
    template=json.loads((out/'verification/human-adjudication.template.json').read_text());self.assertEqual(template['status'],'pending');self.assertEqual(template['ground_truth_status'],'not_provided')
    if diverged:
     self.assertTrue(server.merge_consumer_observed);self.assertEqual(result['findings'][0]['candidate']['version'],'merge');self.assertEqual(state['scope']['merge_impact'],'targeted_followup')
    form=(out/'verification/人工裁决.html').read_text();self.assertIn(template['review_fingerprint'],form);self.assertIn('人工结论',form);self.assertIn('导入同一评审的草稿',form)
    if repeat:
     count=len(server.prompts);resumed=subprocess.run(cmd+['--resume'],capture_output=True,text=True,timeout=90,cwd=ROOT);self.assertEqual(resumed.returncode,0,resumed.stdout+resumed.stderr);self.assertEqual(len(server.prompts),count)
     other=root/'result-2';repeat_cmd=cmd.copy();repeat_cmd[repeat_cmd.index(str(out))]=str(other)
     repeated=subprocess.run(repeat_cmd,capture_output=True,text=True,timeout=90,cwd=ROOT);self.assertEqual(repeated.returncode,0,repeated.stdout+repeated.stderr)
     self.assertNotEqual(json.loads((out/'metadata.json').read_text())['worktree'],json.loads((other/'metadata.json').read_text())['worktree'])
     cleaned=subprocess.run([sys.executable,str(ROOT/'review.py'),'--cleanup-run',str(other)],capture_output=True,text=True,timeout=90,cwd=ROOT);self.assertEqual(cleaned.returncode,0,cleaned.stdout+cleaned.stderr)
     self.assertTrue((other/'review.json').exists())
   finally:
    server.shutdown();server.server_close()
    if graph_mode=='cbm' and (root/'result/metadata.json').is_file():
     import codebase_memory
     meta=json.loads((root/'result/metadata.json').read_text())
     for version in ('head','merge'):
      project=codebase_memory.project_name(meta,version)
      local=codebase_memory.environment(os.environ,root,project)
      subprocess.run([str(codebase_memory.BINARY),'cli','delete_project','--project',project],env=local,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30)
if __name__=='__main__':unittest.main()
