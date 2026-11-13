import json
from pathlib import Path
import subprocess
import tempfile
import unittest
import threading
import time

import exploration_protocol
import review
from task_evidence import EvidenceStore


class TaskEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)/'repo'; self.root.mkdir()
        self.out = Path(self.tmp.name)/'out'; self.out.mkdir()
        def git(*args):
            return subprocess.run(['git','-C',str(self.root),*args],check=True,capture_output=True,text=True).stdout.strip()
        self.git = git
        git('init','-q');git('config','user.name','Test');git('config','user.email','test@example.test')
        (self.root/'a.ts').write_text("import { consumer } from './b';\nexport function change(){ return consumer(1); }\n")
        (self.root/'b.ts').write_text('export function consumer(value){ return value; }\n')
        (self.root/'unrelated.ts').write_text('export const unused=1;\n')
        git('add','.');git('commit','-qm','base');base=git('rev-parse','HEAD')
        (self.root/'a.ts').write_text("import { consumer } from './b';\nexport function change(){ return consumer(2); }\n")
        git('commit','-qam','head');head=git('rev-parse','HEAD')
        self.store=EvidenceStore(self.root,head,git('diff',base,head),self.out)
        for i in ('T1','T2'):
            self.store.register({'id':i,'change_file':'a.ts','question':'consumer return impact',
                                 'stop_condition':'confirm consumer','direction_id':'call_chain','evidence':'a.ts:2'})
        self.packet=self.store.packet('T1')
        self.anchor=next(e['id'] for e in self.packet['evidence'] if e['kind']=='source')

    def report(self,status='ruled_out'):
        return {'summary':'已排除风险','findings':[],'expansion_trace':['检查调用和消费者'],
                'questions':[],'unconfirmed_risks':[],
                'resolution':{'status':status,'conclusion':'消费者兼容变更','evidence_ids':[self.anchor],'unmet_conditions':[]}}

    def test_item_records_are_idempotent_durable_and_finish_without_rewriting_items(self):
        self.store.tasks['T1']['task']['clues']=[{'id':'C1'}]
        outcome={'clue_id':'C1','status':'ruled_out','conclusion':'已检查消费者',
                 'evidence_ids':[self.anchor],'unmet_conditions':[]}
        req={'action':'record','kind':'clue_result','key':'C1','item':outcome}
        first=self.store.action('T1',req,review)
        self.assertTrue(first['accepted']);self.assertFalse(first['replayed'])
        self.assertTrue(self.store.action('T1',req,review)['replayed'])
        conflict=self.store.action('T1',{**req,'item':{**outcome,'conclusion':'不同结果'}},review)
        self.assertFalse(conflict['accepted'])
        saved=json.loads((self.out/'shared-evidence.json').read_text())['tasks']['T1']
        self.assertEqual(saved['records']['clue_result:C1']['item'],outcome)
        self.assertEqual(len(saved['record_attempts']),3)
        result=self.store.action('T1',{'action':'finish_records','summary':'已检查',
            'resolution':self.report()['resolution']},review)
        self.assertTrue(result['accepted'],result)
        self.assertEqual(self.store.tasks['T1']['report']['clue_results'],[outcome])

    def test_json_object_string_is_normalized_without_losing_raw_or_idempotency(self):
        self.store.tasks['T1']['task']['clues']=[{'id':'C1'}]
        outcome={'clue_id':'C1','status':'ruled_out','conclusion':'已检查消费者',
                 'evidence_ids':[self.anchor],'unmet_conditions':[]}
        raw=json.dumps(outcome,ensure_ascii=False)
        req={'action':'record','kind':'clue_result','key':'C1','item':raw}
        result=self.store.action('T1',req,review)
        self.assertTrue(result['accepted'],result)
        self.assertTrue(self.store.action('T1',{**req,'item':outcome},review)['replayed'])
        saved=self.store.tasks['T1']['record_attempts'][0]
        self.assertEqual(saved['item'],raw)
        self.assertEqual(saved['normalized_item'],outcome)
        finish=self.store.action('T1',{'action':'finish_records','summary':'已检查',
                                      'resolution':json.dumps(self.report()['resolution'])},review)
        self.assertTrue(finish['accepted'],finish)

    def test_ambiguous_json_string_is_rejected_and_preserved(self):
        raw='{"text":"first","text":"second"}'
        result=self.store.action('T1',{'action':'record','kind':'limitation','key':'L1','item':raw},review)
        self.assertFalse(result['accepted'])
        self.assertEqual(self.store.tasks['T1']['record_attempts'][-1]['item'],raw)
        self.assertEqual(self.store.tasks['T1']['records'],{})

    def test_item_validation_preserves_failed_raw_content(self):
        item={'clue_id':'missing','status':'found_candidate','conclusion':'?',
              'evidence_ids':['made-up'],'unmet_conditions':[],'extension':{'original':1}}
        result=self.store.action('T1',{'action':'record','kind':'clue_result','key':'bad','item':item},review)
        self.assertFalse(result['accepted'])
        saved=json.loads((self.out/'shared-evidence.json').read_text())['tasks']['T1']
        self.assertEqual(saved['record_attempts'][-1]['item'],item)
        self.assertEqual(saved['records'],{})

    def test_finding_requires_explicit_clue_or_separate_issue_reason(self):
        self.store.tasks['T1']['task']['clues']=[{'id':'C1'}, {'id':'C2'}]
        finding={'file':'a.ts','line':2,'version':'head','severity':'low','title':'结果不一致',
                 'what_changed':'参数变化','what_is_affected':'消费者','evidence':'a.ts:2',
                 'expansion_trace':['读取源码'],'trigger':'调用消费者时','adverse_impact':'结果错误',
                 'change_origin':'introduced','evidence_ids':[self.anchor]}
        req={'action':'record','kind':'finding','key':'F1','item':finding}
        missing=self.store.action('T1',req,review)
        self.assertFalse(missing['accepted'])
        self.assertIn('finding requires task clue_ids or new_issue_reason for a separate new issue',missing['errors'])
        self.assertEqual(self.store.tasks['T1']['record_attempts'][-1]['item'],finding)
        invalid=self.store.action('T1',{**req,'item':{**finding,'clue_ids':['unknown']}},review)
        self.assertFalse(invalid['accepted'])
        valid=self.store.action('T1',{**req,'item':{**finding,'clue_ids':['C2']}},review)
        self.assertTrue(valid['accepted'],valid)
        separate=self.store.action('T1',{**req,'key':'F2','item':{**finding,'clue_ids':[],
                                   'new_issue_reason':'独立的变更影响'}},review)
        self.assertTrue(separate['accepted'],separate)

    def test_recorded_limitation_can_close_limited_task(self):
        saved=self.store.action('T1',{'action':'record','kind':'limitation','key':'L1',
                                    'item':{'text':'运行环境不可用，未能验证消费者'}},review)
        self.assertTrue(saved['accepted'])
        resolution={'status':'limited','conclusion':'无法验证消费者','evidence_ids':[self.anchor],
                    'unmet_conditions':['运行环境不可用'],'resolved_risk_ids':[]}
        result=self.store.action('T1',{'action':'finish_records','summary':'已保存限制',
                                       'resolution':resolution},review)
        self.assertTrue(result['accepted'],result)
        report=self.store.tasks['T1']['report']
        self.assertEqual(report['recorded_limitations'][0]['text'],'运行环境不可用，未能验证消费者')
        self.assertEqual(exploration_protocol.worker_errors(report,self.store.tasks['T1']['delivered'],review,allow_extensions=True),[])

    def test_contradictory_recorded_resolution_is_preserved_for_human_review(self):
        self.store.tasks['T1']['task']['clues']=[{'id':'C1'}]
        result=self.store.action('T1',{'action':'record','kind':'clue_result','key':'C1',
            'item':{'clue_id':'C1','status':'needs_validation','conclusion':'仍需运行验证',
                    'evidence_ids':[self.anchor],'unmet_conditions':['未运行']}},review)
        self.assertTrue(result['accepted'])
        resolution={'status':'ruled_out','conclusion':'已排除','evidence_ids':[self.anchor],
                    'unmet_conditions':['未运行'],'resolved_risk_ids':[]}
        finished=self.store.action('T1',{'action':'finish_records','summary':'需核对',
                                        'resolution':resolution},review)
        self.assertTrue(finished['accepted'],finished)
        report=self.store.tasks['T1']['report']
        self.assertEqual(report['resolution'],resolution)
        self.assertTrue(report['recorded_protocol_warnings'])
        self.assertEqual(exploration_protocol.worker_errors(report,self.store.tasks['T1']['delivered'],review,allow_extensions=True),[])

    def test_failure_and_finish_are_atomic_and_terminal_result_is_persisted(self):
        report=self.report()
        self.assertTrue(self.store.action('T1',{'action':'finish','report':report},review)['accepted'])
        self.assertFalse(self.store.mark_failed('T1'))
        saved=json.loads((self.out/'shared-evidence.json').read_text())['tasks']['T1']
        self.assertEqual(saved['status'],'ruled_out')
        self.assertEqual(saved['report'],report)
        self.assertTrue(self.store.mark_failed('T2'))
        with self.assertRaisesRegex(ValueError,'already closed'):
            self.store.action('T2',{'action':'finish','report':report},review)
        self.assertEqual(json.loads((self.out/'shared-evidence.json').read_text())['tasks']['T2']['status'],'failed')

    def test_record_revision_requires_current_digest_and_retains_history(self):
        req={'action':'record','kind':'limitation','key':'L1','item':{'text':'原始限制'}}
        first=self.store.action('T1',req,review)
        second=self.store.action('T1',{**req,'item':{'text':'更新后的限制'},'previous_digest':first['digest']},review)
        self.assertTrue(second['revised'])
        self.assertFalse(self.store.action('T1',{**req,'item':{'text':'过期修改'},'previous_digest':first['digest']},review)['accepted'])
        task=json.loads((self.out/'shared-evidence.json').read_text())['tasks']['T1']
        self.assertEqual(task['records']['limitation:L1']['revision'],2)
        self.assertEqual(task['record_attempts'][0]['item']['text'],'原始限制')

    def test_dispatch_rejects_unread_or_wrong_page_refs(self):
        import agent_catalog, multi_exploration, planner_input
        packet=planner_input.prepare(self.store.diff_text, page_chars=40)
        task={'id':'T3','direction_id':'call_chain','change_file':'a.ts','change_location':'a.ts:2',
              'change_fact':'changed','potential_impact':'consumer fails','question':'impact','evidence':'diff','scope':'直接调用方',
              'stop_condition':'done','clues':[{'id':'C1','known_fact':'changed','hypothesis':'consumer fails',
              'question':'impact','potential_impact':'failure','stop_condition':'done'}],
              'diff_refs':[{'file':'a.ts','page':1}]}
        self.assertTrue(multi_exploration.task_errors([task],agent_catalog.BUILTINS,{'a.ts'},packet,set(),self.store))
        self.assertFalse(multi_exploration.task_errors([task],agent_catalog.BUILTINS,{'a.ts'},packet,{1},self.store))
        task['diff_refs']=[{'file':'a.ts','page':packet['page_count']+1}]
        self.assertTrue(multi_exploration.task_errors([task],agent_catalog.BUILTINS,{'a.ts'},packet,{packet['page_count']+1},self.store))

    def test_related_changed_diff_is_readable_and_non_changes_rejected(self):
        base=self.git('rev-parse','HEAD')
        (self.root/'a.ts').write_text('export const changed = 2;\n')
        (self.root/'b.ts').write_text('export const related = 3;\n'+''.join(f'// related {i}\n' for i in range(1600)))
        self.git('commit','-qam','two changes');head=self.git('rev-parse','HEAD')
        diff=self.git('diff',base,head)
        store=EvidenceStore(self.root,head,diff,self.out)
        store.register({'id':'T3','change_file':'a.ts','direction_id':'call_chain','question':'impact',
                        'diff_refs':[{'file':'a.ts','page':1},{'file':'b.ts','page':1}]})
        packet=store.packet('T3')
        self.assertTrue(any(x.get('kind')=='planner_diff_reference' and x.get('file')=='b.ts' for x in packet['evidence']))
        self.assertTrue(any(x.get('truncated') for x in packet['evidence'] if x.get('file')=='b.ts'))
        first=store.action('T3',{'action':'diff','file':'b.ts','page':1})
        second=store.action('T3',{'action':'diff','file':'b.ts','page':2})
        self.assertGreater(first['page_count'],1);self.assertEqual(second['page'],2)
        with self.assertRaises(ValueError):store.action('T3',{'action':'diff','file':'unrelated.ts','page':1})

    def test_inline_packet_and_shared_cache_keep_provenance(self):
        self.assertIn('consumer(2)',str(self.packet))
        reads=self.store.metrics['source_reads']; packet2=self.store.packet('T2')
        self.assertEqual(self.store.metrics['source_reads'],reads)
        self.assertTrue(all(e['shared_cache_hit'] for e in packet2['evidence']))
        self.assertEqual(packet2['other_tasks'][0]['id'],'T1')
        repeated=self.store.action('T1',{'action':'read','file':'a.ts','start_line':1,'line_count':15})
        again=self.store.action('T1',{'action':'read','file':'a.ts','start_line':1,'line_count':15})
        self.assertEqual(repeated['id'],again['id']);self.assertTrue(again['already_delivered']);self.assertNotIn('text',again)

    def test_direct_results_are_saved_and_can_be_cited(self):
        result=self.store.action('T1',{'action':'direct_store','tool':'bash',
            'args':{'command':'rg consumer b.ts'},'result':{'content':[{'type':'text','text':'b.ts:1 consumer'}]}})
        self.assertIn(result['id'],self.store.tasks['T1']['delivered'])
        self.assertTrue((self.out/result['artifact']).exists())
        report=self.report();report['resolution']['evidence_ids']=[result['id']]
        self.assertTrue(self.store.action('T1',{'action':'finish','report':report},review)['accepted'])

    def test_append_validates_and_retains_new_clue(self):
        import agent_catalog, multi_exploration, planner_input
        clue={'id':'C1','known_fact':'changed','hypothesis':'fails','question':'impact',
              'potential_impact':'failure','stop_condition':'done'}
        task={'id':'T3','direction_id':'impact_chain','change_file':'a.ts','change_location':'a.ts:2',
              'change_fact':'changed','potential_impact':'consumer fails','question':'impact',
              'evidence':'diff','scope':'直接调用方','stop_condition':'done','clues':[clue],
              'diff_refs':[{'file':'a.ts','page':1}]}
        self.store.register(task)
        progress={'tasks':[{'id':'T3'}]};packet=planner_input.prepare(self.store.diff_text)
        request={'task_id':'T3','clues':[dict(clue,id='C2')],'diff_refs':[{'file':'a.ts','page':1}]}
        with self.store.lock:
            self.assertEqual(multi_exploration.append_clues(request,[task],self.store,progress,
                agent_catalog.BUILTINS,{'a.ts'},packet,{1}),'T3')
            with self.assertRaisesRegex(ValueError,'duplicate clue'):
                multi_exploration.append_clues(request,[task],self.store,progress,
                    agent_catalog.BUILTINS,{'a.ts'},packet,{1})
        self.assertEqual([c['id'] for c in task['clues']],['C1','C2'])
        self.assertEqual(self.store.action('T3',{'action':'updates'})['clues'][0]['id'],'C2')
        self.store.tasks['T3']['status']='ruled_out'
        with self.assertRaisesRegex(ValueError,'已关闭'):
            multi_exploration.append_clues(request,[task],self.store,progress,
                agent_catalog.BUILTINS,{'a.ts'},packet,{1})

    def test_appended_clue_must_be_received_and_have_own_result(self):
        record=self.store.tasks['T1']
        clue={'id':'C-new','question':'new condition'}
        record['pending_clues'].append(clue);record['appended_ids'].append('C-new')
        rejected=self.store.action('T1',{'action':'finish','report':self.report()},review)
        self.assertFalse(rejected['accepted']);self.assertEqual(rejected['pending_clues'],1)
        self.assertEqual(self.store.action('T1',{'action':'updates'})['clues'],[clue])
        rejected=self.store.action('T1',{'action':'finish','report':self.report()},review)
        self.assertFalse(rejected['accepted'])
        self.assertEqual(record['status'],'active')

    def test_imported_source_allowed_unrelated_and_parent_paths_rejected(self):
        result=self.store.action('T1',{'action':'read','file':'b.ts'})
        self.assertIn('consumer',result['text'])
        for file in ('../outside','unrelated.ts','/etc/passwd','node_modules/missing.ts'):
            with self.assertRaises(ValueError):self.store.action('T1',{'action':'read','file':file})

    def test_search_requires_observed_evidence_and_is_cached(self):
        req={'action':'search','symbol':'consumer','scope':'repository','evidence_id':self.anchor,'reason':'确认已观察到的调用者'}
        result=self.store.action('T1',req); self.assertEqual(self.store.metrics['search_executions'],1)
        self.store.packet('T2');again=self.store.action('T2',req)
        self.assertEqual(result['id'],again['id']);self.assertTrue(again['shared_cache_hit'])
        self.assertEqual(self.store.metrics['search_executions'],1)
        for patch in ({'evidence_id':'fake'},{'symbol':'unrelated'},{'symbol':'.*'},{'reason':''}):
            with self.assertRaises(ValueError):self.store.action('T1',{**req,**patch})

    def test_graph_results_and_errors_reused_without_losing_full_output(self):
        req={'action':'graph_lookup','tool':'codegraph_explore','args':{'query':'consumer','maxFiles':5},
             'evidence_id':self.anchor,'reason':'核查调用关系'}
        self.assertFalse(self.store.action('T1',req)['cached'])
        saved=self.store.action('T1',{**req,'action':'graph_store','result':{
            'content':[{'type':'text','text':'b.ts\n'+'x'*8000}],'isError':True}})
        self.assertTrue(saved['truncated']);self.assertLessEqual(len(saved['text']),6000)
        self.assertTrue((self.out/saved['artifact']).exists())
        cached=self.store.action('T1',req)
        self.assertTrue(cached['cached']);self.assertTrue(cached['evidence']['is_error'])
        self.assertTrue(cached['evidence']['already_delivered'])
        self.assertEqual(self.store.metrics['graph_executions'],1)

    def test_concurrent_graph_lookup_waits_for_shared_result(self):
        req={'action':'graph_lookup','tool':'codegraph_explore','args':{'query':'consumer'},
             'evidence_id':self.anchor,'reason':'核查具体调用'}
        self.store.packet('T2')
        self.assertFalse(self.store.action('T1',req)['cached'])
        found=[];started=threading.Event()
        def lookup():
            started.set();found.append(self.store.action('T2',req))
        thread=threading.Thread(target=lookup);thread.start();started.wait(1)
        self.assertFalse(found)
        self.store.action('T1',{**req,'action':'graph_store','result':{'content':[{'type':'text','text':'b.ts:1 consumer'}]}})
        thread.join(2);self.assertFalse(thread.is_alive());self.assertTrue(found[0]['cached'])
        self.assertEqual(self.store.metrics['graph_executions'],1)

    def test_nested_pi_graph_outcome_delivers_text_and_scoped_paths(self):
        req={'action':'graph_lookup','tool':'codegraph_explore','args':{'query':'consumer'},
             'evidence_id':self.anchor,'reason':'定位导入的函数实现'}
        self.store.action('T1',req)
        outcome={'toolCall':{'name':'codegraph_explore'},'result':{
            'content':[{'type':'text','text':'consumer b.ts 1-1'}]},'isError':False,'durationMs':2}
        saved=self.store.action('T1',{**req,'action':'graph_store','result':outcome})
        self.assertEqual(saved['text'],'consumer b.ts 1-1');self.assertIn('b.ts',saved['files'])
        self.assertEqual(json.loads((self.out/saved['artifact']).read_text()),outcome)
        shared=self.store.action('T1',{'action':'shared','evidence_ids':[saved['id']]})
        self.assertTrue(shared['evidence'][0]['already_delivered'])
        empty=self.store.action('T1',{**req,'action':'graph_store','result':{'result':{'content':[]}}})
        self.assertTrue(empty['is_error']);self.assertIn('不能据此',empty['text'])

    def test_search_imports_grant_observed_source_and_own_results_are_shareable(self):
        req={'action':'search','symbol':'consumer','evidence_id':self.anchor,'reason':'核对导入来源'}
        result=self.store.action('T1',req)
        # A search may be the first delivery of an import outside initial hunks.
        self.store.tasks['T1']['allowed'].discard('b.ts')
        self.store._deliver('T1',self.store.entries[result['id']])
        self.assertIn('b.ts',self.store.tasks['T1']['allowed'])
        shared=self.store.action('T1',{'action':'shared','evidence_ids':[result['id']]})
        self.assertTrue(shared['evidence'][0]['already_delivered'])

    def test_finish_stops_future_queries_and_preserves_resolution(self):
        result=self.store.action('T1',{'action':'finish','report':self.report()},review)
        self.assertTrue(result['accepted'])
        with self.assertRaisesRegex(ValueError,'closed'):self.store.action('T1',{'action':'read','file':'a.ts'})
        manifest=json.loads((self.out/'shared-evidence.json').read_text())
        self.assertEqual(manifest['tasks']['T1']['status'],'ruled_out')

    def test_missing_proof_and_unknown_evidence_cannot_close(self):
        report=self.report('limited')
        self.assertFalse(self.store.action('T1',{'action':'finish','report':report},review)['accepted'])
        report['resolution'].update(unmet_conditions=['无法渲染'],evidence_ids=['fake'])
        report['questions']=[{'id':'Q1','question':'渲染是否正确','files':['a.ts'],'status':'open','evidence':'依赖不可用'}]
        self.assertFalse(self.store.action('T1',{'action':'finish','report':report},review)['accepted'])
        report['resolution']['evidence_ids']=[self.anchor]
        self.assertTrue(self.store.action('T1',{'action':'finish','report':report},review)['accepted'])

    def test_preexisting_candidates_and_empty_impact_not_defects(self):
        r=self.report('confirmed')
        candidate={'file':'a.ts','line':2,'version':'head','severity':'low','title':'既有空值问题',
            'what_changed':'读取参数','what_is_affected':'消费者','evidence':'a.ts:2',
            'expansion_trace':['读源代码'],'trigger':'参数为空','adverse_impact':'抛错',
            'change_origin':'pre_existing','evidence_ids':[self.anchor]}
        r['findings']=[candidate]
        self.assertFalse(self.store.action('T1',{'action':'finish','report':r},review)['accepted'])
        candidate.update(change_origin='introduced',adverse_impact='')
        self.assertFalse(self.store.action('T1',{'action':'finish','report':r},review)['accepted'])
        candidate['adverse_impact']='消费者丢失结果'
        self.assertTrue(self.store.action('T1',{'action':'finish','report':r},review)['accepted'])

    def test_historical_trace_arrays_validate_without_ai_conversion(self):
        root=Path(__file__).resolve().parents[1]
        source=root/'runs/dashboard/runs/2b9dcc6dff9c4331/agent-task-0001.response.txt'
        if not source.exists():self.skipTest('historical fixture not available')
        r=review.lossless_duplicate_object(source.read_text())
        self.assertFalse(review.validate_report(r))
        expanded=exploration_protocol.preserve_extensions(exploration_protocol.schema(),r)
        self.assertFalse(review.schema_errors(r,expanded))
        # Format correctness does not promote the old positive/pre-existing findings to new defects.
        self.assertTrue(exploration_protocol.worker_errors(r,[],review))

    def test_formatter_schema_preserves_unknown_nested_fields(self):
        base=exploration_protocol.schema()
        r=self.report();r['unconfirmed_risks']=[{'file':'a.ts','question':'need product',
            'what_would_close_it':'ask owner','line':2,'origin':'requirement_unknown','future':{'values':[1,2]}}]
        schema=exploration_protocol.preserve_extensions(base,r)
        self.assertFalse(review.schema_errors(r,schema));self.assertFalse(review.compare_preserved(r,{**r,'unconfirmed_risks':[]})[0])

    def test_git_quoted_paths_rename_and_delete_keep_real_diff(self):
        chinese='含空格 中文.ts'
        (self.root/chinese).write_text('export const before=1;\n')
        self.git('add','.');self.git('commit','-qm','add unicode');base=self.git('rev-parse','HEAD')
        (self.root/chinese).write_text('export const before=2;\n')
        self.git('commit','-qam','change unicode');head=self.git('rev-parse','HEAD')
        out=Path(self.tmp.name)/'unicode';out.mkdir()
        store=EvidenceStore(self.root,head,self.git('diff',base,head),out)
        task={**self.packet['task'],'change_file':chinese};store.register(task)
        packet=store.packet('T1')
        self.assertIn('before=2',str(packet));self.assertEqual(packet['head_path'],chinese)
        old=head;self.git('mv',chinese,'renamed.ts');self.git('commit','-qm','rename');head=self.git('rev-parse','HEAD')
        out=Path(self.tmp.name)/'renamed';out.mkdir()
        store=EvidenceStore(self.root,head,self.git('diff',old,head),out);store.register(task)
        self.assertEqual(store.packet('T1')['head_path'],'renamed.ts')
        old=head;self.git('rm','renamed.ts');self.git('commit','-qm','delete');head=self.git('rev-parse','HEAD')
        out=Path(self.tmp.name)/'deleted';out.mkdir()
        store=EvidenceStore(self.root,head,self.git('diff',old,head),out)
        store.register({**task,'change_file':'renamed.ts'});packet=store.packet('T1')
        self.assertIsNone(packet['head_path']);self.assertIn('-export const before=2;',packet['evidence'][0]['text'])

    def test_missing_diff_is_not_silently_an_empty_change(self):
        store=EvidenceStore(self.root,self.store.head,'',self.out)
        store.register(self.packet['task'])
        with self.assertRaisesRegex(ValueError,'unavailable'):store.packet('T1')

    def test_graph_cannot_bypass_field_search_scope(self):
        source=self.store._entry({'kind':'source','file':'a.ts','start_line':2,'end_line':2,
                                  'text':'2: return orderMember.consignee;'})
        self.store._deliver('T1',source)
        with self.assertRaisesRegex(ValueError,'declaration'):
            self.store.action('T1',{'action':'graph_lookup','tool':'codegraph_explore',
                'args':{'query':'consignee'},'evidence_id':source['id'],'reason':'search other pages'})

    def test_imported_member_allows_targeted_search_and_graph_with_delivered_evidence(self):
        source=self.store._entry({'kind':'source','file':'a.ts','start_line':1,'end_line':2,
            'text':"1: import { RouterConstant } from './routes';\n2: navigate(RouterConstant.ProductDetail);"})
        self.store._deliver('T1',source)
        req={'action':'search','symbol':'RouterConstant.ProductDetail','scope':'repository',
             'evidence_id':source['id'],'reason':'定位该路由的注册和消费方'}
        result=self.store.action('T1',req)
        self.assertEqual(result['query'],'RouterConstant.ProductDetail')
        graph={'action':'graph_lookup','tool':'codegraph_explore','args':{'query':'ProductDetail'},
               'evidence_id':source['id'],'reason':'定位已观察到的路由成员'}
        self.assertFalse(self.store.action('T1',graph)['cached'])
        enum=self.store._entry({'kind':'source','file':'b.ts','start_line':10,'end_line':10,
            'text':"10: ProductDetail = 'ProductDetail',"})
        self.store._deliver('T1',enum)
        result=self.store.action('T1',{'action':'search','symbol':'ProductDetail','scope':'repository',
            'evidence_id':enum['id'],'reason':'定位已观察到的枚举成员'})
        self.assertEqual(result['query'],'ProductDetail')
        # A different task cannot use evidence that was never delivered to it.
        self.store._deliver('T2',enum)
        with self.assertRaisesRegex(ValueError,'field-name'):
            self.store.action('T2',{'action':'search','symbol':'ProductDetail','scope':'repository',
                'evidence_id':enum['id'],'reason':'缺少导入引用'})
        with self.assertRaisesRegex(ValueError,'exact symbol'):
            self.store.action('T1',{**req,'evidence_id':enum['id']})

    def test_unimported_members_remain_scoped(self):
        source=self.store._entry({'kind':'source','file':'a.ts','start_line':1,'end_line':2,
            'text':"1: import { RouterConstant } from './routes';\n2: orderMember.consignee;"})
        self.store._deliver('T1',source)
        for query in ('orderMember.consignee','consignee'):
            with self.assertRaisesRegex(ValueError,'field-name'):
                self.store.action('T1',{'action':'search','symbol':query,'scope':'repository',
                    'evidence_id':source['id'],'reason':'没有导入关联'})


if __name__=='__main__':unittest.main()
