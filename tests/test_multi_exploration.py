import json, os, pathlib, signal, subprocess, sys, tempfile, threading, time, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import agent_catalog
import multi_exploration
import verify_review
import re

ROOT=pathlib.Path(__file__).resolve().parents[1]

class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args): pass
 def do_POST(self):
  data=json.loads(self.rfile.read(int(self.headers['Content-Length']))); messages=data['messages']
  text=json.dumps(messages,ensure_ascii=False); server=self.server
  if '<exploration_source>' in text:
   with server.lock:server.format_requests.append(data)
   content=next(m['content'] for m in messages if m['role']=='user')
   if not isinstance(content,str):content=''.join(part.get('text','') for part in content)
   source=content.split('<exploration_source>\n',1)[1].split('\n</exploration_source>',1)[0]
   import review
   try:report=review.lossless_duplicate_object(source)
   except (ValueError,TypeError):report=server.original_report if server.planner_violation=='syntax' else {}
   if server.planner_violation=='duplicate' and server.task_count:
    report['tasks']=[f'T{i}' for i in range(server.task_count)]
   if server.missing_tasks:report['tasks']=json.loads(content.split('<actual_dispatched_task_ids>\n')[1].split('\n</actual_dispatched_task_ids>')[0])
   if server.planner_violation=='missing_field':report['summary']='已检查'
   if server.planner_violation=='formatter_loss':report['summary']='改写的结论';report['findings']=[]
   for field in ('findings','questions'):
    for item in report.get(field,[]):item.setdefault('clue_ids',[])
   if server.planner_violation=='formatter_fail':
    response=json.dumps({'error':{'message':'formatter rejected','type':'invalid_request_error'}}).encode();self.send_response(400);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
   chunk={'id':'format','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':{'content':json.dumps(report,ensure_ascii=False)},'finish_reason':'stop'}]}
   response=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode();self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
  is_verification='你是 MR 评审核验员' in text
  is_task='你是探索 Agent' in text
  is_planner='你是 Agent 1' in text and not is_verification and not is_task
  if is_planner:
   with server.lock:server.planner_requests.append(data)
   if server.planner_violation=='unsupported':
    response=json.dumps({'error':{'message':'unsupported response_format json_schema','type':'invalid_request_error','code':'unsupported_parameter'}}).encode()
    self.send_response(400);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
   if server.planner_violation=='permission403':
    response=json.dumps({'message':'Access to model denied','type':'AccessDenied.Unpurchased','code':'AccessDenied.Unpurchased'}).encode()
    self.send_response(403);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
  called_tools={call.get('function',{}).get('name') for m in messages for call in m.get('tool_calls',[])}
  had_dispatch='dispatch_exploration' in called_tools
  page_match=re.search(r'固定 diff 共 (\d+) 页',text)
  page_count=int(page_match.group(1)) if page_match else 1
  if is_planner and page_count>1 and 'read_review_diff' not in called_tools and not server.skip_pages:
   calls=[{'index':i-2,'id':f'page_{i}','type':'function','function':{'name':'read_review_diff','arguments':json.dumps({'page':i})}} for i in range(2,page_count+1)]
   chunk={'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':{'tool_calls':calls},'finish_reason':'tool_calls'}]}
   response=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode();self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
  correcting='派发协议校验失败' in text
  if is_planner and server.task_count:
   tasks=[{'id':f'T{i}','direction_id':'call_chain','change_file':'sample.ts','change_location':'sample.ts:1','change_fact':'返回值变化','potential_impact':'调用者可能不兼容','question':f'检查调用者 {i}','evidence':'返回值变化','scope':'直接调用方','stop_condition':'确认或记录限制','clues':[{'id':f'C{i}','known_fact':'返回值变化','hypothesis':'调用方可能不兼容','question':'调用方是否兼容','potential_impact':'结果错误','stop_condition':'确认或记录限制'}],'diff_refs':[{'file':'sample.ts','page':1}]} for i in range(server.task_count)]
   if server.planner_violation=='empty_parent': tasks[0]['parent_task_id']=''
   if server.planner_violation=='rejected_dispatch': tasks[0]['direction_id']='unknown_direction'
   sent={json.loads(call['function']['arguments'])['id'] for m in messages for call in m.get('tool_calls',[]) if call.get('function',{}).get('name')=='dispatch_exploration'}
   forced=isinstance(data.get('tool_choice'),dict) and data['tool_choice'].get('function',{}).get('name')=='dispatch_exploration'
   if server.skip_dispatch in (True,'drop') or (server.skip_dispatch=='recover' and not correcting) or (server.skip_dispatch=='enforced' and not (forced or had_dispatch)):todo=[]
   elif server.skip_dispatch=='partial' and not correcting:todo=tasks[:1] if not had_dispatch else []
   elif correcting and server.skip_dispatch in ('recover','partial','enforced'):todo=[t for t in tasks if t['id'] not in sent]
   else:todo=tasks if not had_dispatch else []
   calls=[{'index':i,'id':f'call_{task["id"]}','type':'function','function':{'name':'dispatch_exploration','arguments':json.dumps(task,ensure_ascii=False)}} for i,task in enumerate(todo)]
  else:calls=[]
  if calls:
   chunk={'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':{'tool_calls':calls},'finish_reason':'tool_calls'}]}
   response=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode();self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
  if is_planner and had_dispatch:
   deadline=time.monotonic()+4
   while time.monotonic()<deadline:
    with server.lock:server.planner_saw_worker=server.active>0 or server.maximum>0
    if server.planner_saw_worker:break
    time.sleep(.05)
  if is_task:
   with server.lock:server.worker_requests.append(data);server.active+=1;server.maximum=max(server.maximum,server.active)
   time.sleep(server.worker_delay)
  try:
   candidate={'file':'sample.ts','line':1,'version':'head','severity':'medium','origin':'dependency_impact' if is_task else 'diff_direct','title':'调用关系','what_changed':'返回值变化','what_is_affected':'调用者','evidence':'sample.ts:1','expansion_trace':['read sample.ts'],'trigger':'消费者使用新返回值时','adverse_impact':'结果与消费者要求不一致','change_origin':'introduced'}
   report={'summary':'已检查','findings':[candidate],'expansion_trace':['sample.ts'],'unconfirmed_risks':[],'questions':[]}
   if is_task:
    initial=next(m['content'] for m in messages if m['role']=='user')
    initial=initial if isinstance(initial,str) else ''.join(c.get('text','') for c in initial)
    prepared=json.loads(initial.split('任务资料：')[-1])
    refs=[e['id'] for e in prepared['evidence']]
    candidate['evidence_ids']=refs
    candidate['clue_ids']=[prepared['task']['clues'][0]['id']]
    report['clue_results']=[{'clue_id':candidate['clue_ids'][0],'status':'found_candidate','conclusion':'发现问题','evidence_ids':refs,'unmet_conditions':[]}]
    report['resolution']={'status':'confirmed','conclusion':'已发现具体变更影响','evidence_ids':refs,'unmet_conditions':[]}
    if server.risk_fixture:
     tid=prepared['task']['id']
     def mk(rid,relation,scope):return {'id':rid,'task_ids':[tid],'file':'sample.ts','question':rid,'what_would_close_it':'核查证据','change_relation':relation,'scope':scope,'change_basis':'本次变更与消费方的关联'}
     report['unconfirmed_risks']=[mk('旧空值','preexisting_unaffected','technical'),mk('视觉','unknown','out_of_scope'),mk('间接影响','introduced_or_exacerbated','technical'),mk('关联待确认','unknown','technical'),{'question':'缺失归属'}]
     report['resolution']['resolved_risk_ids']=[]

    if server.graph_probe=='record_strings':
     if 'record_clue_result' not in called_tools:
      item={'clue_id':candidate['clue_ids'][0],'status':'needs_validation','conclusion':'外部契约不可用','evidence_ids':refs,'unmet_conditions':['外部契约']}
      name='record_clue_result';arguments={'key':item['clue_id'],'item':json.dumps(item,ensure_ascii=False)}
     elif 'finish_recorded_exploration' not in called_tools:
      name='finish_recorded_exploration';arguments={'summary':'已保存未完成范围','resolution':json.dumps({'status':'limited','conclusion':'外部契约不可用','evidence_ids':refs,'unmet_conditions':['外部契约']},ensure_ascii=False)}
     else:
      raise AssertionError('recorded finish did not terminate')
     chunk={'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':{'tool_calls':[{'index':0,'id':'record_'+name,'type':'function','function':{'name':name,'arguments':json.dumps(arguments,ensure_ascii=False)}}]},'finish_reason':'tool_calls'}]}
     response=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode();self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
    if server.graph_probe=='bash' and 'bash' not in called_tools:
     chunk={'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':{'tool_calls':[{'index':0,'id':'bash_direct','type':'function','function':{'name':'bash','arguments':json.dumps({'command':'cat sample.ts'})}}]},'finish_reason':'tool_calls'}]}
     response=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode();self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
    if server.graph_probe=='direct' and 'mcp__mr_cbm__search_graph' not in called_tools:
     project=re.search(r'Codebase Memory project=([^，]+)',initial).group(1)
     call={'project':project,'query':'sample','limit':5}
     chunk={'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':{'tool_calls':[{'index':0,'id':'graph_direct','type':'function','function':{'name':'mcp__mr_cbm__search_graph','arguments':json.dumps(call)}}]},'finish_reason':'tool_calls'}]}
     response=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode();self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
    if server.graph_probe in ('direct','bash'):
     for m in messages:
      if m['role']=='tool':
       try:
        ev=json.loads(m['content']); eid=ev.get('id')
        if eid: candidate['evidence_ids']=[eid];report['resolution']['evidence_ids']=[eid]
       except (ValueError,TypeError,AttributeError):pass
    if server.graph_probe is True and 'review_graph' not in called_tools:
     call={'operation':'symbol','query':'sample','evidence_id':refs[0],'reason':'核查已观察到的sample模块符号'}
     chunk={'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':[{'index':0,'delta':{'tool_calls':[{'index':0,'id':'graph_1','type':'function','function':{'name':'review_graph','arguments':json.dumps(call)}}]},'finish_reason':'tool_calls'}]}
     response=('data: '+json.dumps(chunk)+'\n\ndata: [DONE]\n\n').encode();self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers();self.wfile.write(response);return
   if is_verification:
    manifest_path=re.search(r'候选证据文件：([^。]+)',text).group(1)
    manifest=json.loads(pathlib.Path(manifest_path).read_text())
    report={'verdicts':[{'id':item['id'],'classification':'needs_validation','corrected_title':'检查调用方','trigger':'调用时','change_origin':'unknown','reasoning':'需要确认','counterevidence':'尚未确认','candidate_consistent':True,'recommended_validation':'进一步检查','citations':[{'version':'head','file':'sample.ts','line':1,'quote':'export const x = 2;'}], 'claim_schema':'1','validation_scope':'unknown','claims':[{'role':role,'statement':role,'status':'unresolved','reason':'needs evidence','evidence':[]} for role in ('change','trigger','relationship','impact','origin')]} for item in manifest['candidates']]}
   elif not is_task and not getattr(server,'missing_tasks',False):
    report['tasks']=[f'T{i}' for i in range(server.task_count)]
    if is_planner:
     report['change_responsibilities']=[{'subject':'状态生命周期','observed':'sample.ts 中状态创建',
        'unknown':'消费方与销毁边界','diff_refs':[{'file':'sample.ts','page':1}],
        'task_ids':[]}]
    if is_planner and server.planner_violation=='rejected_dispatch': report['tasks']=[]
    if is_planner and server.skip_dispatch=='drop' and correcting:report['tasks']=[]
    if is_planner and server.skip_dispatch=='omit' and not correcting:report['tasks']=[]
   if is_planner and server.skip_dispatch in ('recover','partial','enforced') and not correcting:
    report['unconfirmed_risks']=[{'file':'sample.ts','question':'保留首次审查的风险','what_would_close_it':'核查调用方','task_ids':['T0']}]
   if is_task and (getattr(server,'fail_all',False) or (server.fail_one and 'agent-task-0002.input.json' in text)):
    content='invalid'
   else:content=json.dumps(report,ensure_ascii=False)
   if is_planner and server.wrapped_planner:
    content='任务已经派发，以下是结果。\n\n```json\n'+content+'\n```\n审查结束。'
   if is_planner and server.planner_violation:
    server.original_report=json.loads(json.dumps(report))
    if server.planner_violation=='extra':report['unexpected']='不在输出协议中'
    elif server.planner_violation=='task_ids':report['questions']=[{'id':'Q1','question':'待确认','files':['sample.ts'],'status':'open','evidence':'diff','task_ids':['invented']}]
    elif server.planner_violation=='empty_task_ids':report['questions']=[{'id':'Q1','question':'需求待确认','files':['sample.ts'],'status':'open','evidence':'未提供需求','task_ids':[]}]
    content=json.dumps(report,ensure_ascii=False)
    if server.planner_violation=='duplicate':content=content[:-1]+',"tasks":[]}'
    if server.planner_violation in ('missing_field','formatter_loss','formatter_fail'):
     del report['summary'];content=json.dumps(report,ensure_ascii=False)
    if server.planner_violation=='syntax':content=content[:-1]+',}'
   if is_task and content!='invalid':
    choices=[{'index':0,'delta':{'tool_calls':[{'index':0,'id':'finish_1','type':'function','function':{'name':'finish_exploration','arguments':content}}]},'finish_reason':'tool_calls'}]
   else:choices=[{'index':0,'delta':{'content':content},'finish_reason':'stop'}]
   response=('data: '+json.dumps({'id':'test','object':'chat.completion.chunk','created':1,'model':'fake','choices':choices})+'\n\ndata: [DONE]\n\n').encode()
   self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(response)));self.end_headers()
   try:self.wfile.write(response)
   except (BrokenPipeError,ConnectionResetError):pass  # Parent cancelled an owned worker.
  finally:
   if is_task:
    with server.lock:server.active-=1

class MultiTest(unittest.TestCase):
 def test_validation_duplicate_and_catalog_isolation(self):
  t={'id':'T1','direction_id':'call_chain','change_file':'a.ts','change_location':'a.ts:1','change_fact':'返回值变化','potential_impact':'影响调用方','question':'q','evidence':'e','scope':'直接调用方','stop_condition':'done','clues':[{'id':'C1','known_fact':'变化','hypothesis':'假设','question':'问题','potential_impact':'影响','stop_condition':'停止'}],'diff_refs':[{'file':'a.ts','page':1}]}
  self.assertFalse(multi_exploration.task_errors([t],agent_catalog.BUILTINS))
  self.assertTrue(multi_exploration.task_errors([t,dict(t,id='T2')],agent_catalog.BUILTINS))
  # Matching task summaries alone do not establish that the clues are the same.
  other=dict(t,id='T2',clues=[dict(t['clues'][0],id='C2',known_fact='different observed fact')])
  self.assertFalse(multi_exploration.task_errors([t,other],agent_catalog.BUILTINS))
  with tempfile.TemporaryDirectory() as tmp:
   a=pathlib.Path(tmp)/'a';b=pathlib.Path(tmp)/'b';a.mkdir();b.mkdir()
   for p in (a,b):subprocess.run(['git','init','-q',str(p)],check=True)
   old=agent_catalog.CATALOG;agent_catalog.CATALOG=pathlib.Path(tmp)/'agents.json'
   try:
    custom={'id':'hybrid','name':'混合路由','responsibility':'检查路由','signals':'','focus':'','methods':'','stop_conditions':'','enabled':True}
    agent_catalog.save_repo(str(a),[custom]);self.assertEqual(len(agent_catalog.snapshot(str(a))['directions']),6);self.assertEqual(len(agent_catalog.snapshot(str(b))['directions']),5)
    custom['enabled']=False;agent_catalog.save_repo(str(a),[custom]);self.assertEqual(len(agent_catalog.snapshot(str(a))['directions']),5)
    with self.assertRaises(ValueError):agent_catalog.save_repo(str(a),[dict(custom,id='data_flow')])
   finally:agent_catalog.CATALOG=old
 def test_risk_attribution_with_codegraph(self):
  self.run_case(1,False,risk_fixture=True)
 def test_risk_attribution_with_codebase_memory(self):
  self.run_case(1,False,backend='codebase_memory',risk_fixture=True)
 def test_real_pi_parallel_partial_and_no_audit(self):
  self.run_case(5,True)
 def test_cancel_running_and_queued_tasks_preserves_incomplete_snapshot(self):
  self.run_case(5,False,concurrency=1,cancel=True)
 def test_multiple_tasks_same_direction_with_three_workers(self):
  self.run_case(5,False,concurrency=3)
 def test_thinking_disabled_reaches_planner_worker_and_formatter(self):
  self.run_case(1,False,planner_violation='missing_field',thinking='off')
 def test_thinking_enabled_reaches_planner_worker_and_formatter(self):
  self.run_case(1,False,planner_violation='missing_field',thinking='on')
 def test_empty_parent_dispatches(self):
  self.run_case(1,False,planner_violation='empty_parent')
 def test_rejected_dispatch_is_visible_as_incomplete(self):
  self.run_case(1,False,planner_violation='rejected_dispatch')
 def test_no_exploration_tasks(self):
  self.run_case(0,False)
 def test_prose_and_json_fence_are_extracted_without_formatter(self):
  self.run_case(3,False,wrapped_planner=True)
 def test_unknown_fields_are_preserved_without_formatter(self):
  self.run_case(0,False,planner_violation='extra')
 def test_schema_does_not_replace_task_reference_validation(self):
  self.run_case(1,False,planner_violation='task_ids')
 def test_duplicate_arrays_use_one_formatter(self):
  self.run_case(0,False,planner_violation='duplicate')
 def test_missing_required_field_uses_one_formatter(self):
  self.run_case(1,False,planner_violation='missing_field')
 def test_invalid_json_uses_one_formatter_without_repeating_dispatch(self):
  self.run_case(1,False,planner_violation='syntax')
 def test_formatter_cannot_discard_original_content(self):
  self.run_case(1,False,planner_violation='formatter_loss')
 def test_formatter_failure_does_not_retry_exploration(self):
  self.run_case(0,False,planner_violation='formatter_fail')
 def test_unassigned_question_has_explicit_empty_task_ids(self):
  self.run_case(0,False,planner_violation='empty_task_ids')
 def test_api_error_does_not_trigger_formatter_or_repeat_exploration(self):
  self.run_case(0,False,planner_violation='unsupported')
 def test_model_access_denied_is_visible_in_run_state(self):
  self.run_case(0,False,planner_violation='permission403')
 def test_provider_error_summary_does_not_copy_arbitrary_response_bodies(self):
  self.assertIn('HTTP 401',multi_exploration.model_error_summary(['401: {"message":"secret-example"}']))
  self.assertNotIn('secret-example',multi_exploration.model_error_summary(['401: {"message":"secret-example"}']))
  self.assertIn('HTTP 429',multi_exploration.model_error_summary(['429: {}']))
  self.assertEqual(multi_exploration.model_error_summary(['provider connection error']),'response failed or incomplete')
 def test_cannot_invent_final_tasks(self):
  self.run_case(1,False,skip_dispatch=True)
 def test_missing_dispatch_is_corrected_in_same_session(self):
  self.run_case(2,False,skip_dispatch='recover')
 def test_partial_dispatch_correction_does_not_repeat_submitted_tasks(self):
  self.run_case(2,False,skip_dispatch='partial')
 def test_forced_tool_fallback_after_model_ignores_correction(self):
  self.run_case(2,False,skip_dispatch='enforced')
 def test_correction_cannot_silently_drop_declared_tasks(self):
  self.run_case(1,False,skip_dispatch='drop')
 def test_report_omitting_real_task_is_corrected_without_duplicate_dispatch(self):
  self.run_case(1,False,skip_dispatch='omit')
 def test_large_diff_pages_then_live_dispatch(self):
  self.run_case(1,False,large_diff=True)
 def test_unread_diff_pages_cannot_be_reported_complete(self):
  self.run_case(0,False,large_diff=True,skip_pages=True)
 def test_codegraph_role_prompts(self):
  self.run_case(1,False,real_codegraph=True)
 def test_codegraph_nested_query(self):
  self.run_case(1,False,real_codegraph=True,graph_probe=True)
 def test_all_exploration_tasks_failed(self):
  self.run_case(2,False,True)
 def test_missing_planner_tasks_uses_empty_actual_dispatch_records(self):
  self.run_case(0,False,missing_tasks=True)
 def test_missing_planner_tasks_uses_actual_dispatch_records(self):
  self.run_case(1,False,missing_tasks=True)
 @unittest.skipUnless((ROOT/'.tools/codebase-memory-mcp-0.12.1/codebase-memory-mcp').exists(),'Codebase Memory binary unavailable')
 def test_codebase_memory_role_prompts(self):
  self.run_case(1,False,backend='codebase_memory')
 @unittest.skipUnless((ROOT/'.tools/codebase-memory-mcp-0.12.1/codebase-memory-mcp').exists(),'Codebase Memory binary unavailable')
 def test_codebase_memory_nested_query(self):
  self.run_case(1,False,backend='codebase_memory',graph_probe=True)
 @unittest.skipUnless((ROOT/'.tools/codebase-memory-mcp-0.12.1/codebase-memory-mcp').exists(),'Codebase Memory binary unavailable')
 def test_codebase_memory_direct_query(self):
  self.run_case(1,False,backend='codebase_memory',graph_probe='direct')
 def test_bash_direct_query(self):
  self.run_case(1,False,graph_probe='bash')
 def test_json_string_record_submission_via_real_pi(self):
  self.run_case(1,False,graph_probe='record_strings')
 def run_case(self,task_count,fail_one,fail_all=False,missing_tasks=False,backend='codegraph',real_codegraph=False,skip_dispatch=False,large_diff=False,skip_pages=False,graph_probe=False,wrapped_planner=False,planner_violation=None,concurrency=2,thinking=None,risk_fixture=False,cancel=False):
  with tempfile.TemporaryDirectory() as tmp:
   root=pathlib.Path(tmp);repo=root/'repo';repo.mkdir()
   def git(*args):return subprocess.run(['git','-C',str(repo),*args],check=True,capture_output=True,text=True).stdout.strip()
   git('init','-q');(repo/'AGENTS.md').write_text('UNWANTED_BUSINESS_CONTEXT: review every related page');git('config','user.name','Test');git('config','user.email','t@example.test');(repo/'sample.ts').write_text('export const x = 1;\n');git('add','.');git('commit','-qm','base');base=git('rev-parse','HEAD');(repo/'sample.ts').write_text('export const x = 2;\n'+(''.join(f'// change {i}\n' for i in range(2200)) if large_diff else ''));git('commit','-qam','head');head=git('rev-parse','HEAD')
   server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.risk_fixture=risk_fixture;server.format_requests=[];server.planner_violation=planner_violation;server.wrapped_planner=wrapped_planner;server.graph_probe=graph_probe;server.task_count=task_count;server.fail_one=fail_one;server.fail_all=fail_all;server.missing_tasks=missing_tasks;server.skip_dispatch=skip_dispatch;server.skip_pages=skip_pages;server.active=0;server.maximum=0;server.worker_delay=1 if concurrency==3 else .35;server.planner_saw_worker=False;server.planner_requests=[];server.worker_requests=[];server.lock=threading.Lock();thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
   if cancel:server.worker_delay=5
   try:
    cfg=root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'mock':{'baseUrl':f'http://127.0.0.1:{server.server_port}/v1','api':'openai-completions','apiKey':'fake','models':[{'id':'fake','contextWindow':100000,'maxTokens':8192}]}}}))
    mr=root/'mr.json';mr.write_text(json.dumps({'url':'https://example.test/p/-/merge_requests/1','title':'test','description':'','source_branch':'a','target_branch':'b','base_sha':base,'head_sha':head}))
    catalog=agent_catalog.snapshot(str(repo));catalog['role_instructions']['planner']['supplement']='测试领域补充';catalog['role_instructions']['planner']['digest']=agent_catalog.digest({k:v for k,v in catalog['role_instructions']['planner'].items() if k!='digest'});catalog['role_instructions']['verification']['supplement']='复核领域反例';catalog['role_instructions']['verification']['digest']=agent_catalog.digest({k:v for k,v in catalog['role_instructions']['verification'].items() if k!='digest'});catalog_path=root/'catalog.json';catalog_path.write_text(json.dumps(catalog,ensure_ascii=False))
    out=root/'out';entry='import review; review.main()' if real_codegraph else 'import pathlib,review; review.EXT=pathlib.Path("/nonexistent-extension"); review.main()';entry=entry.replace('review.main()', 'review.supports_thinking_switch=lambda provider,model,agent_dir=None: True; review.main()') if thinking else entry;cmd=[sys.executable,'-c',entry,'--repo',str(repo),'--input',str(mr),'--provider','mock','--model','fake','--agent-dir',str(cfg),'--output-dir',str(out),'--agent-catalog-file',str(catalog_path),'--exploration-concurrency',str(concurrency),'--exploration-timeout','30','--graph-backend',backend]
    if thinking=='on':cmd.extend(['--thinking-mode','on'])
    if cancel:
     process=subprocess.Popen(cmd,cwd=ROOT,text=True,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
     try:
      deadline=time.monotonic()+40
      while time.monotonic()<deadline:
       try: progress=json.loads((out/'exploration-progress.json').read_text())
       except (FileNotFoundError,ValueError):progress={}
       tasks=progress.get('tasks',[])
       if len(tasks)==task_count and any(t['status']=='running' for t in tasks) and any(t['status']=='queued' for t in tasks):break
       if process.poll() is not None:self.fail('review exited before cancellation')
       time.sleep(.05)
      else:self.fail('running and queued tasks did not appear before timeout')
      process.send_signal(signal.SIGTERM);stdout,stderr=process.communicate(timeout=20)
      self.assertNotEqual(process.returncode,0)
      incomplete=json.loads((out/'exploration-incomplete.json').read_text())
      self.assertEqual(incomplete['status'],'incomplete')
      self.assertTrue(any(t['status']=='not_started_interrupted' for t in incomplete['tasks']))
      self.assertTrue(any(t['status']=='interrupted' for t in incomplete['tasks']))
      self.assertFalse(any(t['status'] in ('running','queued') for t in incomplete['tasks']))
      self.assertEqual(len(incomplete['accepted_records']),task_count)
      persisted=json.loads((out/'shared-evidence.json').read_text())['tasks']
      for task in incomplete['tasks']:
       self.assertEqual(persisted[task['id']]['status'],task['status'])
      self.assertFalse((out/'run.json').exists())
      return
     finally:
      if process.poll() is None:process.kill();process.communicate()
    result=subprocess.run(cmd,cwd=ROOT,text=True,capture_output=True,timeout=90)
    if skip_dispatch:
     self.assertEqual(result.returncode,0,result.stdout+result.stderr)
     phase=json.loads((out/'agent-1.phase.json').read_text())
     recon=phase['dispatch_reconciliation']
     actual=[t['id'] for t in json.loads((out/'exploration-progress.json').read_text())['tasks']]
     self.assertEqual(recon['accepted'],actual)
     self.assertEqual(phase['report']['tasks'],actual)
     self.assertEqual(phase['report']['declared_tasks'],recon['declared'])
     self.assertFalse(any(x.get('tool_choice') for x in server.planner_requests))
     self.assertFalse(any('派发协议校验失败' in json.dumps(x,ensure_ascii=False) for x in server.planner_requests))
     report=json.loads((out/'review.json').read_text())
     if recon['unsubmitted']:
      self.assertTrue(any('探索派发未成功' in x for x in report['limitations']))
     if skip_dispatch=='omit':self.assertTrue(recon['omitted_from_report'])
     else:self.assertTrue(recon['unsubmitted'])
     return
    if skip_pages:
     self.assertNotEqual(result.returncode,0);self.assertIn('未读取全部固定 diff 页面',result.stdout+result.stderr);return
    if planner_violation=='unsupported':
     self.assertNotEqual(result.returncode,0);self.assertEqual(len(server.planner_requests),1)
     phase=json.loads((out/'agent-1.phase.json').read_text())
     self.assertIn('unsupported response_format',json.dumps(phase));self.assertFalse((out/'agent-1.format.events.jsonl').exists());return
    if planner_violation=='permission403':
     self.assertNotEqual(result.returncode,0);self.assertEqual(len(server.planner_requests),1)
     state=json.loads((out/'state.json').read_text());error=state['stages']['head-exploration']['error']
     self.assertIn('HTTP 403',error);self.assertIn('AccessDenied.Unpurchased',error)
     self.assertIn('开通',error);self.assertFalse(server.format_requests);return
    if planner_violation=='task_ids':
     self.assertEqual(result.returncode,0,result.stdout+result.stderr)
     phase=json.loads((out/'agent-1.phase.json').read_text())
     self.assertTrue(phase['reference_warnings'])
     report=json.loads((out/'review.json').read_text())
     self.assertTrue(any('引用未知任务' in x for x in report['limitations']))
     self.assertFalse(server.format_requests);return
    if planner_violation in ('formatter_loss','formatter_fail'):
     self.assertNotEqual(result.returncode,0);self.assertEqual(len(server.format_requests),1)
     budget=json.loads((out/'budget-observation.json').read_text())
     self.assertEqual(budget['agents']['agent-1']['format_requests'],1)
     if planner_violation=='formatter_loss':self.assertIn('changed or omitted',result.stdout+result.stderr)
     else:self.assertIn('formatter rejected',json.dumps(json.loads((out/'agent-1.phase.json').read_text())))
     return
    if planner_violation=='rejected_dispatch':
     self.assertEqual(result.returncode,0,result.stdout+result.stderr)
     progress=json.loads((out/'exploration-progress.json').read_text())
     self.assertEqual(progress['dispatch_attempts'][0]['status'],'rejected')
     self.assertIn('unknown direction',progress['dispatch_attempts'][0]['error'])
     report=json.loads((out/'review.json').read_text())
     self.assertTrue(any('探索派发未成功' in x for x in report['limitations']))
     self.assertEqual(json.loads((out/'run.json').read_text())['scope']['head_exploration'],'completed_with_limits')
     return
    if fail_all:
     self.assertNotEqual(result.returncode,0);self.assertIn('所有探索任务失败',result.stdout+result.stderr);self.assertFalse((out/'run.json').exists())
     incomplete=json.loads((out/'exploration-incomplete.json').read_text())
     self.assertEqual(incomplete['status'],'incomplete');self.assertIn('所有探索任务失败',incomplete['reason'])
     self.assertTrue(incomplete['tasks']);self.assertTrue(incomplete['accepted_records'])
     self.assertIn('diff_coverage',incomplete);return
    self.assertEqual(result.returncode,0,result.stdout+'\n'+result.stderr)
    if thinking:
     self.assertEqual(json.loads((out/'metadata.json').read_text())['thinking_mode'],thinking)
     self.assertTrue(server.planner_requests and server.worker_requests and server.format_requests)
     for request in server.planner_requests+server.worker_requests+server.format_requests:self.assertIs(request.get('enable_thinking'),thinking=='on')
    else:
     self.assertEqual(json.loads((out/'metadata.json').read_text())['thinking_mode'],'provider_default')
     for request in server.planner_requests+server.worker_requests+server.format_requests:self.assertNotIn('enable_thinking',request)
    expected_rounds=(3 if skip_dispatch in ('recover','omit') else 4 if skip_dispatch in ('partial','enforced') else (2 if task_count else 1))+int(large_diff)
    self.assertEqual(len(server.planner_requests),expected_rounds)
    budget=json.loads((out/'budget-observation.json').read_text())
    self.assertEqual(budget['mode'],'shadow')
    self.assertEqual(budget['agents']['agent-1']['model_requests'],expected_rounds+len(server.format_requests))
    self.assertEqual(budget['agents']['agent-1'].get('format_requests',0),len(server.format_requests))
    if task_count:
     self.assertTrue(all(budget['agents']['T'+str(i)]['model_requests']>=1 for i in range(task_count)))
    schema=json.loads((out/'agent-1.output.schema.json').read_text())
    for request in server.planner_requests:
     self.assertEqual({t['function']['name'] for t in request.get('tools',[])},{'read_review_diff','record_diff_assessment','dispatch_exploration','append_exploration_clues'})
     self.assertNotIn('response_format',request)
     self.assertTrue(request['stream'])
    planner_phase=json.loads((out/'agent-1.phase.json').read_text())
    timing=[json.loads(line) for line in (out/'agent-1.timing.jsonl').read_text().splitlines()]
    self.assertTrue(all('tools' in x and not x['hasResponseFormat'] for x in timing if x['type']=='request_start'))
    if task_count:self.assertTrue(any(x.get('providerStream',{}).get('toolDeltas',0)>0 for x in timing if x['type']=='turn_end'))
    if skip_dispatch in ('recover','partial','enforced'):
     self.assertTrue(planner_phase['dispatch_correction']['attempted'])
     self.assertTrue(any(x['question']=='保留首次审查的风险' for x in planner_phase['report']['unconfirmed_risks']))
     self.assertEqual(planner_phase['dispatch_correction']['initial_submitted'],['T0'] if skip_dispatch=='partial' else [])
     self.assertIn('派发协议校验失败',json.dumps(server.planner_requests[-1]['messages'],ensure_ascii=False))
     self.assertEqual(len(planner_phase['dispatch_correction']['attempts']),3 if skip_dispatch=='enforced' else 2)
     if skip_dispatch=='enforced':self.assertEqual(sum(bool(x.get('forcedDispatch')) for x in timing if x['type']=='request_start'),1)
    if skip_dispatch=='omit':
     self.assertEqual(planner_phase['dispatch_correction']['initial_submitted'],['T0'])
     self.assertFalse(any(x.get('forcedDispatch') for x in timing))
    self.assertEqual(planner_phase['structured_output']['schema_digest'],multi_exploration.digest(schema))
    self.assertIn('export const x = 2;',json.dumps(server.planner_requests[0]['messages']))
    formatted=missing_tasks or planner_violation in ('duplicate','missing_field','syntax')
    self.assertEqual(len(server.format_requests),int(formatted))
    self.assertEqual((out/'agent-1.format.events.jsonl').exists(),formatted)
    self.assertEqual(planner_phase['output_validation']['status'],'formatted' if formatted else 'extracted')
    if planner_violation=='extra':self.assertEqual(planner_phase['report']['unexpected'],'不在输出协议中')
    for request in server.format_requests:
     self.assertNotIn('tools',request);self.assertTrue(request['response_format']['json_schema']['strict'])
    planner_prompt=(out/'agent-1.prompt.txt').read_text();self.assertIn('不需寻找反例或重复证明',planner_prompt);self.assertIn('测试领域补充',planner_prompt);self.assertNotIn('不要只看 diff 做评审',planner_prompt);self.assertIn('不自行跨文件追查',planner_prompt)
    if task_count:
     for request in server.worker_requests:
      self.assertNotIn('response_format',request)
      names={t['function']['name'] for t in request.get('tools',[])}
      self.assertTrue({'read_review_source','read_task_diff','search_review_references','shared_review_evidence','review_graph','finish_exploration','read','bash','grep','find','ls'}.issubset(names))
      if backend=='codebase_memory': self.assertIn('mcp__mr_cbm__search_graph', names)
      self.assertNotIn('UNWANTED_BUSINESS_CONTEXT',json.dumps(request['messages']))
      self.assertIn('export const x = 2;',json.dumps(request['messages']))
     self.assertEqual(len(server.worker_requests),task_count*(2 if graph_probe else 1))
     if graph_probe is True:
      stats=json.loads((out/'shared-evidence.json').read_text())
      self.assertEqual(stats['metrics']['graph_executions'],1)
      graph_entries=[json.loads(f.read_text()) for f in (out/'shared-evidence').glob('E*.json') if json.loads(f.read_text()).get('kind')=='graph']
      self.assertEqual(len(graph_entries),1);self.assertFalse(graph_entries[0]['is_error'],graph_entries)
      self.assertTrue(graph_entries[0]['text'].strip(),graph_entries)
      delivered=[]
      for message in server.worker_requests[-1]['messages']:
       if message['role']!='tool':continue
       content=message.get('content','')
       texts=[content] if isinstance(content,str) else [b.get('text','') for b in content]
       for text in texts:
        try:delivered.append(json.loads(text).get('text'))
        except (ValueError,AttributeError):pass
      self.assertIn(graph_entries[0]['text'],delivered)
     if graph_probe in ('direct','bash'):
      stats=json.loads((out/'shared-evidence.json').read_text())
      self.assertEqual(stats['metrics']['direct_tool_results'],1)
      direct=[json.loads(f.read_text()) for f in (out/'shared-evidence').glob('E*.json') if json.loads(f.read_text()).get('kind')=='direct']
      self.assertEqual(len(direct),1);self.assertFalse(direct[0]['is_error'])
      self.assertIn(direct[0]['id'],json.loads((out/'agent-task-0001.response.txt').read_text())['resolution']['evidence_ids'])
     self.assertFalse((out/'agent-task-0001.format.events.jsonl').exists())
     self.assertTrue(server.planner_saw_worker, 'worker must start before planner finishes')
     worker_prompt=(out/'agent-task-0001.prompt.txt').read_text();self.assertIn('无需寻找反例或反复证明',worker_prompt);self.assertIn(agent_catalog.ROLE_DEFAULTS['call_chain'],worker_prompt)
     saved=json.loads((out/'metadata.json').read_text())['agent_catalog']['agent_documents']['call_chain']
     planner_prompt=(out/'agent-1.prompt.txt').read_text()
     self.assertIn(saved['dispatch']['dispatch_when'],planner_prompt)
     self.assertIn(saved['dispatch']['do_not_dispatch'],planner_prompt)
     self.assertIn(saved['markdown'],worker_prompt)
     self.assertNotIn(saved['markdown'],planner_prompt)
     if backend=='codebase_memory':
      self.assertIn('Codebase Memory project=',worker_prompt)
      self.assertIn('query 与 semantic_query 互斥',worker_prompt)
      self.assertIn('即使值是空字符串或空数组也不得同时传入',worker_prompt)
    progress=json.loads((out/'exploration-progress.json').read_text());self.assertEqual(len(progress['tasks']),task_count);self.assertEqual(sum(x['status']=='failed' for x in progress['tasks']),int(fail_one));self.assertLessEqual(server.maximum,min(concurrency,task_count))
    if task_count:self.assertGreaterEqual(server.maximum,1)
    if concurrency==3 and task_count>=3:self.assertEqual(server.maximum,3)
    state=json.loads((out/'state.json').read_text());self.assertEqual(state['stages']['scope-audit']['status'],'skipped');self.assertEqual(state['status'],'completed_with_limits');self.assertEqual(state['verification'],'disabled');self.assertNotIn('verification',state['stages']);self.assertFalse((out/'verification').exists())
    report=json.loads((out/'review.json').read_text());self.assertEqual(any('未完成' in x for x in report['limitations']),fail_one);self.assertTrue(any(x['origin']=='diff_direct' for x in report['findings']));self.assertEqual(any(source['origin']=='dependency_impact' for x in report['findings'] for source in x['sources']),task_count>0 and graph_probe!='record_strings')
    if risk_fixture:
     self.assertFalse(report['unconfirmed_risks'])
     self.assertEqual(len(report['risk_review_required']),5)
     self.assertEqual(report['risk_review_required'][-1]['raw'],{'question':'缺失归属'})
    stats=json.loads((out/'run.json').read_text());
    if real_codegraph:self.assertTrue(stats['codegraph']['index_ready'])
    self.assertEqual(stats['scope']['followup_audit'],'not_run');self.assertEqual(stats['exit_code'],0);self.assertEqual(len(stats['failed_tasks']),int(fail_one))
    with self.assertRaisesRegex(ValueError,'已停用候选复核'):
     verify_review.execute(out,root/'verified',cfg,'mock','fake')

   finally:server.shutdown();server.server_close()
if __name__=='__main__':unittest.main()
