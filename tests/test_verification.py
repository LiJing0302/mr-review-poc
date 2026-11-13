import json, pathlib, subprocess, sys, tempfile, types, unittest
from unittest import mock
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
import verify_review as v
import adjudicate as a
import recheck_report as rr
import score

class VerificationTest(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.root=pathlib.Path(self.tmp.name);self.repo=self.root/'repo';self.repo.mkdir()
  self.git('init','-q');self.git('config','user.name','Tester');self.git('config','user.email','test@example.com')
  (self.repo/'old.ts').write_text('const prior = 1;\nexport const size = prior;\n')
  self.git('add','.');self.git('commit','-qm','base');self.base=self.git('rev-parse','HEAD')
  self.git('mv','old.ts','new.ts');(self.repo/'new.ts').write_text('const prior = 1;\nexport const size = prior;\nexport const current = 2;\n')
  self.git('add','.');self.git('commit','-qm','head');self.head=self.git('rev-parse','HEAD')
  self.meta={'url':'https://example.test/g/p/-/merge_requests/1','worktree':str(self.repo),'head_sha':self.head,'base_sha':self.base,'baselines':{'diff_base_sha':self.base}}
  self.f={'file':'new.ts','line':3,'severity':'medium','title':'candidate','what_changed':'change','what_is_affected':'consumer','evidence':'source','expansion_trace':'search'}
  self.item={'id':'C0001','candidate':self.f,'evidence':{'errors':[]}}
  self.verdict={'id':'C0001','classification':'confirmed','corrected_title':'corrected','trigger':'when changed', 'change_origin':'introduced','reasoning':'evidence','counterevidence':'none after searching', 'recommended_validation':'check runtime','candidate_consistent':True, 'citations':[{'version':'head','file':'new.ts','line':3,'quote':'export const current'}]}
 def tearDown(self):self.tmp.cleanup()
 def git(self,*args):return subprocess.run(['git','-C',str(self.repo),*args],capture_output=True,text=True,check=True).stdout.strip()
 def test_prepare_maps_renamed_base_and_checks_location(self):
  run=self.root/'run';run.mkdir();(run/'metadata.json').write_text(json.dumps(self.meta));(run/'run.json').write_text(json.dumps({'exit_code':0,'agent_errors':[],'validation_errors':[],'stop_reasons':['stop']}));(run/'review.json').write_text(json.dumps({'findings':[self.f,dict(self.f,line=50)],'unconfirmed_risks':[]}))
  m=v.prepare(run,self.root/'verification'); x=m['candidates'][0]['evidence']
  self.assertEqual(x['base_path'],'old.ts');self.assertEqual(x['file_change'][:1],'R');self.assertIn('export const current',x['head_excerpt']['text'])
  self.assertIn('head line outside file',m['candidates'][1]['evidence']['errors'])
 def test_resume_rebuilds_legacy_evidence_and_preserves_original(self):
  run=self.root/'run';run.mkdir();meta=dict(self.meta,provider='fake',model='fake')
  (run/'metadata.json').write_text(json.dumps(meta));(run/'run.json').write_text(json.dumps({'exit_code':0,'agent_errors':[],'validation_errors':[],'stop_reasons':['stop']}));(run/'review.json').write_text(json.dumps({'findings':[self.f],'unconfirmed_risks':[]}))
  out=self.root/'verification';saved=v.prepare(run,out)
  del saved['candidates'][0]['evidence']['target_excerpt'];del saved['candidates'][0]['evidence']['merge_excerpt']
  path=out/'candidate-evidence.json';path.write_text(json.dumps(saved));original=path.read_bytes()
  fresh=v.resume_manifest(run,out,'fake','fake')
  self.assertIn('target_excerpt',fresh['candidates'][0]['evidence']);self.assertIn('merge_excerpt',fresh['candidates'][0]['evidence']);self.assertEqual(path.read_bytes(),original)
  saved=json.loads(path.read_text());saved['candidates'][0]['candidate']['title']='tampered';path.write_text(json.dumps(saved))
  with self.assertRaisesRegex(ValueError,'candidate list differs'):v.resume_manifest(run,out,'fake','fake')
 def test_deleted_file_candidate_can_reference_base(self):
  self.git('rm','new.ts');self.git('commit','-qm','delete');head=self.git('rev-parse','HEAD')
  run=self.root/'run';run.mkdir();meta=dict(self.meta,head_sha=head,baselines={'diff_base_sha':self.head})
  candidate=dict(self.f,file='new.ts',line=3,version='base')
  (run/'metadata.json').write_text(json.dumps(meta));(run/'run.json').write_text(json.dumps({'exit_code':0,'stop_reasons':['stop']}));(run/'review.json').write_text(json.dumps({'findings':[candidate],'unconfirmed_risks':[]}))
  ev=v.prepare(run,self.root/'verification')['candidates'][0]['evidence']
  self.assertEqual(ev['errors'],[]);self.assertEqual(ev['candidate_version'],'base');self.assertEqual(ev['file_change'],'D');self.assertIsNone(ev['head_excerpt'])
 def test_reject_bad_or_missing_citations_and_inconsistent_confirmation(self):
  self.assertEqual(v.check_verdict(self.verdict,self.item,self.repo,self.meta),[])
  bad=dict(self.verdict,citations=[{'version':'head','file':'new.ts','line':1,'quote':'export const current'}])
  self.assertTrue(v.check_verdict(bad,self.item,self.repo,self.meta))
  bad=dict(self.verdict,candidate_consistent=False)
  self.assertTrue(v.check_verdict(bad,self.item,self.repo,self.meta))
  bad=dict(self.verdict,citations=[{'version':'head','file':'../new.ts','line':3,'quote':'export const current'}])
  self.assertTrue(v.check_verdict(bad,self.item,self.repo,self.meta))
  wrong=dict(self.verdict,citations=[{'version':'base','file':'old.ts','line':1,'quote':'const prior'}])
  self.assertTrue(v.check_verdict(wrong,self.item,self.repo,self.meta))
  attributed={'id':'C0001','candidate':self.f,'evidence':{'errors':[],'base_path':'old.ts','head_path':'new.ts','base_excerpt':{},'head_excerpt':{}}}
  self.assertTrue(v.check_verdict(self.verdict,attributed,self.repo,self.meta))
  two=dict(self.verdict,citations=self.verdict['citations']+[{'version':'base','file':'old.ts','line':1,'quote':'const prior'}])
  self.assertEqual(v.check_verdict(two,attributed,self.repo,self.meta),[])
 def test_incomplete_candidate_cannot_be_promoted(self):
  invalid={'id':'C0001','candidate':self.f,'evidence':{'errors':['head line outside file']}}
  self.assertIn('head line outside file',v.check_verdict(self.verdict,invalid,self.repo,self.meta))
 def test_contradictory_origin_and_malformed_citation_fail_closed(self):
  prior=dict(self.verdict,classification='preexisting',change_origin='introduced')
  self.assertIn('preexisting classification requires preexisting change origin',v.check_verdict(prior,self.item,self.repo,self.meta))
  malformed=dict(self.verdict,citations=[{'version':['head'],'file':{'path':'new.ts'},'line':3,'quote':'export'}])
  self.assertIn('invalid citation',v.check_verdict(malformed,self.item,self.repo,self.meta))
 def test_offline_recheck_downgrades_without_mutating_saved_verdict(self):
  meta=self.meta;manifest={'metadata':meta,'candidates':[self.item]}
  report={'mr':meta['url'],'snapshot':{'head_sha':self.head,'diff_base_sha':self.base,'target_sha':self.base},'findings':[{'id':'C0001','candidate':self.f,'classification':'rejected','model_verdict':dict(self.verdict,classification='rejected',corrected_title='当前无证据',trigger='未证实'),'automatic_checks':{'passed':True}}]}
  result=rr.recheck(manifest,report)
  self.assertEqual(result['findings'][0]['classification'],'needs_validation');self.assertFalse(result['structurally_complete'])
  self.assertEqual(report['findings'][0]['classification'],'rejected');self.assertEqual(result['findings'][0]['model_verdict']['classification'],'rejected')
  report['snapshot']['head_sha']='changed'
  with self.assertRaisesRegex(ValueError,'snapshots'):rr.recheck(manifest,report)
 def test_diverged_target_requires_verified_target_and_merge_citations(self):
  self.git('checkout','-qb','target',self.base)
  (self.repo/'target.ts').write_text('export const target = true;\n');self.git('add','.');self.git('commit','-qm','target advances')
  target=self.git('rev-parse','HEAD');tree=self.git('merge-tree','--write-tree',target,self.head).splitlines()[0]
  meta=dict(self.meta,base_sha=target,baselines={'diff_base_sha':self.base,'merge_status':'clean','merge_tree_sha':tree})
  item={'id':'C0001','candidate':self.f,'evidence':{'errors':[],'base_path':'old.ts','head_path':'new.ts','base_excerpt':{},'head_excerpt':{}}}
  refs=[{'version':'base','file':'old.ts','line':1,'quote':'const prior'},self.verdict['citations'][0]]
  verdict=dict(self.verdict,citations=refs)
  self.assertIn('diverged target attribution requires target and merge citations',v.check_verdict(verdict,item,self.repo,meta))
  unrelated=dict(verdict,citations=refs+[{'version':'target','file':'target.ts','line':1,'quote':'export const target'}, {'version':'merge','file':'target.ts','line':1,'quote':'export const target'}])
  errors=v.check_verdict(unrelated,item,self.repo,meta)
  self.assertIn('target citations do not reference the candidate file',errors);self.assertIn('merge citations do not reference the candidate file',errors)
  refs.extend([{'version':'target','file':'old.ts','line':1,'quote':'const prior'}, {'version':'merge','file':'new.ts','line':3,'quote':'export const current'}])
  self.assertEqual(v.check_verdict(verdict,item,self.repo,meta),[])
  conflict=dict(meta,baselines={'diff_base_sha':self.base,'merge_status':'conflicted','merge_tree_sha':None})
  self.assertIn('change attribution cannot be confirmed with a conflicted merge',v.check_verdict(verdict,item,self.repo,conflict))
  self.assertIn('citation snapshot unavailable: merge',v.check_verdict(verdict,item,self.repo,conflict))
 def test_incomplete_exploration_rejected(self):
  run=self.root/'run';run.mkdir();(run/'metadata.json').write_text(json.dumps(self.meta));(run/'run.json').write_text(json.dumps({'exit_code':0,'stop_reasons':['length']}));(run/'review.json').write_text(json.dumps({'findings':[self.f],'unconfirmed_risks':[]}))
  with self.assertRaisesRegex(ValueError,'incomplete'):v.prepare(run,self.root/'verification')
 def test_dirty_worktree_cannot_be_verified_as_fixed_head(self):
  self.assertEqual(v.snapshot_errors(self.repo,self.head),[])
  (self.repo/'new.ts').write_text('uncommitted change\n')
  self.assertTrue(v.snapshot_errors(self.repo,self.head))
  self.assertTrue(v.snapshot_errors(self.repo,self.base))
 def test_malformed_verifier_response_fails_closed_and_records_reason(self):
  cfg=self.root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','models':[{'id':'fake'}]}}}))
  out=self.root/'verification';out.mkdir()
  manifest={'metadata':self.meta,'source_run':'test','candidates':[self.item], 'candidate_report':{'summary':'','unconfirmed_risks':[]}}
  real_run=v.run_process
  def fake_run(cmd,**kwargs):
   if cmd[0]=='git': return real_run(cmd,**kwargs)
   event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':'{"verdicts": [malformed'}]}}
   kwargs['stdout'].write(json.dumps(event)+'\n');kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  with mock.patch.object(v,'run_process',side_effect=fake_run):
   report=v.run_verification(manifest,out,cfg,'fake','fake')
  self.assertFalse(report['structurally_complete']);self.assertEqual(report['findings'][0]['classification'],'needs_validation')
  self.assertIn('missing verdict JSON',report['batches'][0]['errors']);self.assertEqual(report['batches'][0]['agent_errors'],[])
 def test_human_pending_does_not_produce_metrics(self):
  report={'mr':self.meta['url'],'findings':[{'id':'C0001'}],'unconfirmed_risks':[]};human=v.human_template(report,self.meta)
  result=a.assess(report,human);self.assertFalse(result['complete']);self.assertIsNone(result['metrics'])
 def test_human_scoring_requires_supported_matches_and_provenance(self):
  report={'mr':self.meta['url'],'snapshot':{'head_sha':self.head},'findings':[{'id':'C0001'},{'id':'C0002'}],'unconfirmed_risks':[]}
  human={'mr':self.meta['url'],'review_fingerprint':v.review_fingerprint(report),'status':'complete','adjudicator':'expert','reviewed_at':'2026-11-06','ground_truth_status':'complete','ground_truth_provenance':'retrospective',
   'ground_truth':[{'file':'new.ts','relationship':'consumer impacted','evidence':'source and test','found_by':['C0001']},{'file':'missed.ts','relationship':'consumer','evidence':'reproduction','found_by':[]}],
   'findings':[{'id':'C0001','human_verdict':'supported','human_category':'confirmed','evidence':'source'},{'id':'C0002','human_verdict':'false_positive','evidence':'base code'}], 'unconfirmed_risks':[]}
  result=a.assess(report,human);self.assertTrue(result['complete'],result['errors']);self.assertEqual(result['metrics']['file_recall'],.5);self.assertEqual(result['metrics']['supported_precision'],.5)
  aggregate=score.aggregate([result]);self.assertEqual(aggregate['file_recall'],.5);self.assertEqual(aggregate['provenance_counts'],{'retrospective':1})
  with self.assertRaisesRegex(ValueError,'duplicate'):score.aggregate([result,result])
  self.assertEqual(result['metrics']['false_positive_rate'],.5);self.assertEqual(result['metrics']['missed_ground_truth_files'],['missed.ts'])
  self.assertEqual(result['human_classified_findings']['confirmed'][0]['id'],'C0001')
  human['findings'][0]['human_category']='preexisting'; self.assertEqual(a.assess(report,human)['human_classified_findings']['preexisting'][0]['id'],'C0001')
  human['findings'][0]['human_category']=None; self.assertFalse(a.assess(report,human)['complete']); human['findings'][0]['human_category']='confirmed'
  human['ground_truth'][0]['found_by']=['C0002'];self.assertFalse(a.assess(report,human)['complete'])
  human['ground_truth'][0]['found_by']=['C0001'];report['snapshot']['head_sha']='different';self.assertFalse(a.assess(report,human)['complete'])
 def test_human_can_credit_trace_only_discovery_with_evidence(self):
  report={'mr':self.meta['url'],'findings':[],'unconfirmed_risks':[], 'exploration_evidence':{'tool_calls':[{'id':'call-3','tool':'read','outcome':'success'}]}}
  human={'mr':report['mr'],'review_fingerprint':v.review_fingerprint(report),'status':'complete','adjudicator':'expert','reviewed_at':'2026-11-06','ground_truth_status':'complete','ground_truth_provenance':'retrospective','findings':[],'unconfirmed_risks':[],
   'ground_truth':[{'file':'found.ts','relationship':'affected consumer','evidence':'manual review','found_by':[],'found_in_trace':{'call_id':'call-3','relationship_evidence':'identified affected consumer'}}, {'file':'missed.ts','relationship':'affected consumer','evidence':'manual review','found_by':[],'found_in_trace':None}]}
  result=a.assess(report,human);self.assertTrue(result['complete'],result['errors']);self.assertEqual(result['metrics']['file_recall'],.5)
  audit=a.evidence_link_audit(report,human,[{'type':'tool_execution_end','toolCallId':'call-3','result':{'content':[{'text':'found.ts observed'}]}}])
  self.assertTrue(audit['items'][0]['trace_link']['path_mentioned'])
  self.assertEqual(audit['items'][0]['trace_link']['semantic_confirmation'],'human_required')
  self.assertFalse(a.evidence_link_audit(report,human)['items'][0]['trace_link']['output_available'])
  self.assertEqual(result['metrics']['trace_only_files'],['found.ts']);self.assertEqual(result['metrics']['missed_ground_truth_files'],['missed.ts'])
  human['ground_truth'][0]['found_in_trace']=True;self.assertFalse(a.assess(report,human)['complete'])
  del human['ground_truth'][0]['found_in_trace'];self.assertEqual(a.assess(report,human)['metrics']['file_recall'],0)
 def test_all_candidates_are_reviewed_in_one_checklist_session(self):
  cfg=self.root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','models':[{'id':'fake'}]}}}))
  out=self.root/'verification';out.mkdir()
  items=[dict(self.item,id=f'C{i:04d}') for i in range(1,8)]
  manifest={'metadata':self.meta,'source_run':'test','candidates':items,'candidate_report':{'summary':''}}
  calls=[];real_run=v.run_process
  def fake_run(cmd,**kwargs):
   if cmd[0]=='git':return real_run(cmd,**kwargs)
   calls.append(cmd);self.assertTrue(all('- [ ] '+item['id'] in cmd[-1] for item in items));self.assertIn(items[0]['candidate']['title'],cmd[-1])
   payload=json.dumps({'verdicts':[{'id':item['id']} for item in items]})
   event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':payload}]}}
   kwargs['stdout'].write(json.dumps(event)+'\n');kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  checks={'passed':True,'derived_classification':'needs_validation'}
  with mock.patch.object(v,'run_process',side_effect=fake_run),mock.patch.object(v,'automatic_checks',return_value=checks):
   report=v.run_verification(manifest,out,cfg,'fake','fake')
  self.assertEqual(len(calls),1)
  self.assertEqual([x['model_verdict']['id'] for x in report['findings']],[x['id'] for x in items])
  self.assertEqual(len(report['batches']),1)
  self.assertEqual(len(json.loads((out/'batch-001.input.json').read_text())['candidates']),7)
 def test_missing_checklist_item_fails_closed(self):
  cfg=self.root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','models':[{'id':'fake'}]}}}))
  out=self.root/'verification';out.mkdir();items=[dict(self.item,id='C0001'),dict(self.item,id='C0002')]
  manifest={'metadata':self.meta,'source_run':'test','candidates':items,'candidate_report':{'summary':''}};real=v.run_process
  def fake_run(cmd,**kwargs):
   if cmd[0]=='git':return real(cmd,**kwargs)
   event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':json.dumps({'verdicts':[{'id':'C0001'}]})}]}}
   kwargs['stdout'].write(json.dumps(event)+'\n');kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  with mock.patch.object(v,'run_process',side_effect=fake_run):report=v.run_verification(manifest,out,cfg,'fake','fake')
  self.assertFalse(report['structurally_complete']);self.assertIn('missing, duplicate or unknown candidate IDs',report['batches'][0]['errors'])
  self.assertTrue(all(x['classification']=='needs_validation' for x in report['findings']))
 def test_structured_review_without_tools_is_not_formatted(self):
  cfg=self.root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','api':'openai-completions','verificationStructuredOutput':True,'models':[{'id':'fake'}]}}}))
  out=self.root/'verification';out.mkdir()
  manifest={'metadata':self.meta,'source_run':'test','candidates':[self.item], 'candidate_report':{'summary':''}}
  real_run=v.run_process;calls=[]
  def fake_run(cmd,**kwargs):
   if cmd[0]=='git':return real_run(cmd,**kwargs)
   calls.append(cmd)
   event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':'{"verdicts":[]}' }]}}
   kwargs['stdout'].write(json.dumps(event)+'\n');kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  with mock.patch.object(v,'run_process',side_effect=fake_run):
   report=v.run_verification(manifest,out,cfg,'fake','fake')
  self.assertEqual(len(calls),1);self.assertFalse(report['structurally_complete'])
  self.assertIn('verification did not use any tools to inspect evidence',report['batches'][0]['errors'])
  self.assertTrue((out/'batch-001.review.response.txt').exists())
  self.assertFalse((out/'batch-001.format.events.jsonl').exists())
 def test_formatter_rejects_semantic_changes(self):
  out=self.root/'format';out.mkdir()
  source=json.dumps({'verdicts':[{'id':'C0001','classification':'needs_validation'}]})
  def fake_run(cmd,**kwargs):
   changed=json.dumps({'verdicts':[{'id':'C0001','classification':'confirmed'}]})
   event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':changed}]}}
   kwargs['stdout'].write(json.dumps(event)+'\n');kwargs['stdout'].flush()
   return types.SimpleNamespace(returncode=0)
  with mock.patch.object(v,'run_process',side_effect=fake_run):
   result,details=v.format_verification(source,['C0001'],out,'batch-001',['node','pi','--offline','--no-session','--no-extensions','--no-skills'],self.repo,{},10,None)
  self.assertIn('formatter changed review content',details['errors'])
  self.assertEqual(result['verdicts'][0]['classification'],'confirmed')
  self.assertTrue((out/'batch-001.format.response.txt').exists())
 def test_valid_review_skips_formatter_and_keeps_raw_text(self):
  cfg=self.root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','api':'openai-completions','verificationStructuredOutput':True,'models':[{'id':'fake'}]}}}))
  out=self.root/'verification';out.mkdir();manifest={'metadata':self.meta,'source_run':'test','candidates':[self.item],'candidate_report':{'summary':''}}
  real=v.run_process;calls=[];raw='```json\n'+json.dumps({'verdicts':[{'id':'C0001'}]})+'\n```'
  def run(cmd,**kwargs):
   if cmd[0]=='git':return real(cmd,**kwargs)
   calls.append(cmd);events=[{'type':'tool_execution_start','toolName':'read','args':{}},{'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':raw}]}}]
   for event in events:kwargs['stdout'].write(json.dumps(event)+'\n')
   kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  with mock.patch.object(v,'run_process',side_effect=run),mock.patch.object(v,'format_verification') as formatter,mock.patch.object(v,'automatic_checks',return_value={'passed':True,'derived_classification':'needs_validation'}):
   report=v.run_verification(manifest,out,cfg,'fake','fake')
  self.assertEqual(len(calls),1);formatter.assert_not_called();self.assertEqual((out/'batch-001.review.response.txt').read_text().strip(),raw);self.assertEqual(report['batches'][0]['errors'],[])
 def test_format_failure_retries_only_formatting_and_can_resume(self):
  cfg=self.root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','api':'openai-completions','verificationStructuredOutput':True,'models':[{'id':'fake'}]}}}))
  out=self.root/'verification';out.mkdir();manifest={'metadata':self.meta,'source_run':'test','candidates':[self.item],'candidate_report':{'summary':''}}
  real=v.run_process;calls=[]
  def run(cmd,**kwargs):
   if cmd[0]=='git':return real(cmd,**kwargs)
   calls.append(cmd);events=[{'type':'tool_execution_start','toolName':'read','args':{}},{'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':'review narrative C0001 needs_validation'}]}}]
   for event in events:kwargs['stdout'].write(json.dumps(event)+'\n')
   kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  def failure(*args):return None,{'errors':['formatter timed out']}
  value={'verdicts':[{'id':'C0001'}]}
  def success(source,ids,out,name,*args):
   (out/(name+'.format.response.txt')).write_text(json.dumps(value));return value,{'errors':[]}
  checks={'passed':True,'derived_classification':'needs_validation'}
  with mock.patch.object(v,'run_process',side_effect=run),mock.patch.object(v,'format_verification',side_effect=failure) as formatter,mock.patch.object(v,'automatic_checks',return_value=checks):
   first=v.run_verification(manifest,out,cfg,'fake','fake')
   self.assertEqual(formatter.call_count,2);self.assertEqual(len(calls),1);self.assertEqual(first['batches'][0]['failure_stage'],'formatting')
  with mock.patch.object(v,'run_process',side_effect=run),mock.patch.object(v,'format_verification',side_effect=success) as formatter,mock.patch.object(v,'automatic_checks',return_value=checks):
   resumed=v.run_verification(manifest,out,cfg,'fake','fake',resume=True)
   self.assertEqual(len(calls),1);self.assertEqual(formatter.call_count,1);self.assertTrue(resumed['batches'][-1]['reused_review']);self.assertEqual(resumed['batches'][-1]['errors'],[])
  self.assertIn('review narrative', (out/'batch-001.review.response.txt').read_text())
 def test_interrupted_formatting_recovers_saved_review_checkpoint(self):
  cfg=self.root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','api':'openai-completions','verificationStructuredOutput':True,'models':[{'id':'fake'}]}}}))
  out=self.root/'verification';out.mkdir();manifest={'metadata':self.meta,'source_run':'test','candidates':[self.item],'candidate_report':{'summary':''}}
  real=v.run_process;reviews=[]
  def run(cmd,**kwargs):
   if cmd[0]=='git':return real(cmd,**kwargs)
   reviews.append(cmd);events=[{'type':'tool_execution_start','toolName':'read','args':{}},{'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':'narrative C0001'}]}}]
   for event in events:kwargs['stdout'].write(json.dumps(event)+'\n')
   kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  def interrupted(*args):raise KeyboardInterrupt('simulated interruption')
  checks={'passed':True,'derived_classification':'needs_validation'}
  with mock.patch.object(v,'run_process',side_effect=run),mock.patch.object(v,'format_verification',side_effect=interrupted),mock.patch.object(v,'automatic_checks',return_value=checks):
   with self.assertRaises(KeyboardInterrupt):v.run_verification(manifest,out,cfg,'fake','fake')
  self.assertTrue((out/'batch-001.review-checkpoint.json').exists());self.assertFalse((out/'verification-progress.json').exists())
  value={'verdicts':[{'id':'C0001'}]}
  def fmt(source,ids,out,name,*args):
   (out/(name+'.format.response.txt')).write_text(json.dumps(value));return value,{'errors':[]}
  with mock.patch.object(v,'run_process',side_effect=run),mock.patch.object(v,'format_verification',side_effect=fmt),mock.patch.object(v,'automatic_checks',return_value=checks):
   report=v.run_verification(manifest,out,cfg,'fake','fake',resume=True)
  self.assertEqual(len(reviews),1);self.assertTrue(report['batches'][0]['reused_review']);self.assertEqual(report['batches'][0]['errors'],[])
 def test_multiple_candidate_checklist_reuses_review_after_format_failure(self):
  cfg=self.root/'cfg';cfg.mkdir();(cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','api':'openai-completions','verificationStructuredOutput':True,'models':[{'id':'fake'}]}}}))
  out=self.root/'verification';out.mkdir();items=[dict(self.item,id='C0001'),dict(self.item,id='C0002')]
  manifest={'metadata':self.meta,'source_run':'test','candidates':items,'candidate_report':{'summary':''}};real=v.run_process;calls=[]
  def run(cmd,**kwargs):
   if cmd[0]=='git':return real(cmd,**kwargs)
   calls.append(cmd)
   for event in [{'type':'tool_execution_start','toolName':'read','args':{}},{'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':'C0001 C0002 narrative'}]}}]:kwargs['stdout'].write(json.dumps(event)+'\n')
   kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  def fail(*args):return None,{'errors':['format failed']}
  value={'verdicts':[{'id':'C0001'},{'id':'C0002'}]}
  def fmt(source,ids,out,name,*args):
   (out/(name+'.format.response.txt')).write_text(json.dumps(value));return value,{'errors':[]}
  checks={'passed':True,'derived_classification':'needs_validation'}
  with mock.patch.object(v,'run_process',side_effect=run),mock.patch.object(v,'format_verification',side_effect=fail),mock.patch.object(v,'automatic_checks',return_value=checks):
   first=v.run_verification(manifest,out,cfg,'fake','fake')
  self.assertEqual(first['batches'][0]['failure_stage'],'formatting')
  with mock.patch.object(v,'run_process',side_effect=run),mock.patch.object(v,'format_verification',side_effect=fmt),mock.patch.object(v,'automatic_checks',return_value=checks):
   resumed=v.run_verification(manifest,out,cfg,'fake','fake',resume=True)
  self.assertEqual(len(calls),1);self.assertTrue(resumed['batches'][-1]['reused_review']);self.assertTrue(resumed['structurally_complete'])
 def test_formatter_accepts_fenced_json_without_changing_its_content(self):
  out=self.root/'format';out.mkdir()
  value={'verdicts':[{'id':'C0001','reasoning':'路径含有 \\\ 转义','classification':'needs_validation'}]}
  source='```json\n'+json.dumps(value,ensure_ascii=False)+'\n```'
  def fake_run(cmd,**kwargs):
   event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':json.dumps(value,ensure_ascii=False)}]}}
   kwargs['stdout'].write(json.dumps(event)+'\n');kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  with mock.patch.object(v,'run_process',side_effect=fake_run):
   result,details=v.format_verification(source,['C0001'],out,'batch-001',['node','pi','--offline','--no-session','--no-extensions','--no-skills'],self.repo,{},10,None)
  self.assertEqual(result,value);self.assertEqual(details['errors'],[])
  self.assertEqual(v.parse_review_source('before '+source),value)
  self.assertEqual(v.parse_review_source(source+' after'),value)
  self.assertIsNone(v.parse_review_source(source+'\n'+json.dumps(value)))
 def test_formatter_cannot_invent_content_from_unstructured_review(self):
  out=self.root/'format';out.mkdir()
  def fake_run(cmd,**kwargs):
   payload={'verdicts':[{'id':'C0001','classification':'confirmed','reasoning':'invented'}]}
   event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':json.dumps(payload)}]}}
   kwargs['stdout'].write(json.dumps(event)+'\n');kwargs['stdout'].flush();return types.SimpleNamespace(returncode=0)
  with mock.patch.object(v,'run_process',side_effect=fake_run):
   _,details=v.format_verification('C0001: needs_validation, investigate',['C0001'],out,'batch-001',['node','pi','--offline','--no-session','--no-extensions','--no-skills'],self.repo,{},10,None)
  self.assertIn('formatter introduced classification',details['errors'])
  self.assertIn('formatter introduced reasoning',details['errors'])
 def test_formatter_failure_does_not_hide_original_review(self):
  out=self.root/'format';out.mkdir()
  with mock.patch.object(v,'run_process',side_effect=subprocess.TimeoutExpired('pi',1)):
   result,details=v.format_verification('original review',['C0001'],out,'batch-001',['node','pi','--offline','--no-session','--no-extensions','--no-skills'],self.repo,{},1,None)
  self.assertIsNone(result);self.assertTrue(any('timed out' in x for x in details['errors']))
if __name__=='__main__': unittest.main()
