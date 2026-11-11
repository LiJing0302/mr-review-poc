import copy
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT=pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
import adjudicate
import claim_review
import review
import runtime
import score
import verify_review as v
import test_verification as fixtures


class ProtocolTests(unittest.TestCase):
    def test_response_has_one_object_and_no_duplicate_or_nonfinite_fields(self):
        self.assertEqual(runtime.decode_object('  {"verdicts":[]}\n'),{'verdicts':[]})
        for text in ('example {"verdicts":[]}', '{"verdicts":[]} {"verdicts":[]}',
                     '```json\n{"verdicts":[]}\n```', '{"verdicts":[],"verdicts":[]}',
                     '{"verdicts":[],"n":NaN}', '[]'):
            with self.subTest(text=text),self.assertRaises(ValueError):runtime.decode_object(text)
        self.assertIsNone(v.parse_response('{"verdicts":[{"id":"C0001"},null]}'))

    def test_no_tool_quota_is_required_by_report_schema(self):
        report={'summary':'no findings','findings':[],'expansion_trace':[], 'unconfirmed_risks':[], 'questions':[]}
        self.assertEqual(review.validate_report(report),[])
        report['findings']=[{'severity':[]}]
        self.assertTrue(review.validate_report(report))

    def test_followup_checklist_requires_every_open_item_once(self):
        head={'unconfirmed_risks':[{'file':'a.ts','question':'risk','what_would_close_it':'test'}],
              'questions':[{'id':'Q1','status':'open'},{'id':'Q2','status':'closed'}]}
        items=review.followup_items(head)
        self.assertEqual([x['id'] for x in items],['R0001','Q0001'])
        checks=[{'id':'R0001','status':'open','evidence':'pending'},{'id':'Q0001','status':'closed','evidence':'head a.ts:1'}]
        self.assertEqual(review.validate_followups({'audit_checks':checks},items),[])
        self.assertTrue(review.validate_followups({'audit_checks':checks[:1]},items))
        self.assertTrue(review.validate_followups({'audit_checks':checks+[checks[0]]},items))
        self.assertTrue(review.validate_followups({'audit_checks':[dict(checks[0],evidence=''),checks[1]]},items))

    def test_nonfinite_timeouts_are_rejected(self):
        for timeout in (float('nan'),float('inf'),0,-1):
            with self.assertRaises(ValueError):runtime.run_process(['true'],timeout=timeout)

    def test_structured_exploration_configuration_changes_model_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=pathlib.Path(temp); path=folder/'models.json'
            cfg={'providers':{'fake':{'baseUrl':'http://localhost','api':'openai-completions','models':[{'id':'fake'}]}}}
            path.write_text(json.dumps(cfg)); first=runtime.model_signature(folder,'fake','fake')
            cfg['providers']['fake']['explorationStructuredOutput']=True;path.write_text(json.dumps(cfg))
            self.assertNotEqual(first,runtime.model_signature(folder,'fake','fake'))

    def test_sampling_parameters_change_model_identity(self):
        with tempfile.TemporaryDirectory() as temp:
            folder=pathlib.Path(temp); path=folder/'models.json'
            model={'id':'fake','samplingParams':{'chat_template_kwargs':{'enable_thinking':True,'reasoning_effort':'high'}}}
            cfg={'providers':{'fake':{'baseUrl':'http://localhost','api':'openai-completions','models':[model]}}}
            path.write_text(json.dumps(cfg)); first=runtime.model_signature(folder,'fake','fake')
            model['samplingParams']['chat_template_kwargs']['reasoning_effort']='low';path.write_text(json.dumps(cfg))
            self.assertNotEqual(first,runtime.model_signature(folder,'fake','fake'))

    def test_timeout_kills_owned_child_process(self):
        with tempfile.TemporaryDirectory() as temp:
            path=pathlib.Path(temp)/'child.pid'
            script='import subprocess,pathlib,time; p=subprocess.Popen(["sleep","30"]); pathlib.Path('+repr(str(path))+').write_text(str(p.pid)); time.sleep(30)'
            with self.assertRaises(subprocess.TimeoutExpired):
                runtime.run_process([sys.executable,'-c',script],timeout=.5,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            pid=path.read_text()
            proc=subprocess.run(['ps','-o','stat=','-p',pid],capture_output=True,text=True)
            self.assertTrue(not proc.stdout.strip() or proc.stdout.strip().startswith('Z'),proc.stdout)


class VerificationRegressionTests(unittest.TestCase):
    def setUp(self):
        self.case=fixtures.VerificationTest();self.case.setUp()
        self.cfg=self.case.root/'cfg';self.cfg.mkdir()
        (self.cfg/'models.json').write_text(json.dumps({'providers':{'fake':{'baseUrl':'http://localhost','models':[{'id':'fake','maxTokens':100}]}}}))
    def tearDown(self):self.case.tearDown()
    def manifest(self,candidates):
        return {'metadata':self.case.meta,'source_run':str(self.case.root/'run'),'candidates':candidates,'candidate_report':{'summary':'','unconfirmed_risks':[]}}
    def fake_model(self,payload):
        real=v.run_process
        def run(cmd,**kwargs):
            if cmd[0]=='git':return real(cmd,**kwargs)
            event={'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':payload}]}}
            kwargs['stdout'].write(json.dumps(event)+'\n');kwargs['stdout'].flush()
            return types.SimpleNamespace(returncode=0)
        return run
    def test_empty_candidate_set_is_not_reported_as_verified(self):
        out=self.case.root/'empty';out.mkdir();manifest=self.manifest([])
        manifest['candidate_report']['unconfirmed_risks']=[{'file':'old.ts','question':'open','what_would_close_it':'test'}]
        with mock.patch.object(v,'run_process',side_effect=AssertionError('must not call model')):
            report=v.run_verification(manifest,out,self.cfg,'fake','fake')
        self.assertNotIn('fully_verified',report)
        self.assertEqual(report['completion']['candidate_verification'],'not_applicable')
        self.assertEqual(report['completion']['unconfirmed_risks'],'pending')
        self.assertEqual(report['completion']['exploration_coverage'],'not_established')
        self.assertEqual(report['batches'],[])
    def test_nonobject_verdict_is_saved_as_retryable_batch_failure(self):
        out=self.case.root/'invalid';out.mkdir()
        with mock.patch.object(v,'run_process',side_effect=self.fake_model('{"verdicts":[{"id":"C0001"},null]}')):
            report=v.run_verification(self.manifest([self.case.item]),out,self.cfg,'fake','fake')
        self.assertFalse(report['structurally_complete'])
        self.assertTrue((out/'verification-progress.json').exists())
        self.assertIn('missing verdict JSON',report['batches'][0]['errors'])
    def test_nonstring_classification_is_an_error_not_an_exception(self):
        verdict=dict(self.case.verdict,classification=[])
        result=v.automatic_checks(verdict,self.case.item,self.case.repo,self.case.meta)
        self.assertFalse(result['passed']);self.assertIn('invalid classification',result['errors'])
    def test_configuration_changes_cannot_silently_resume_old_verdicts(self):
        out=self.case.root/'identity';out.mkdir();manifest=self.manifest([])
        v.run_verification(manifest,out,self.cfg,'fake','fake')
        path=self.cfg/'models.json';config=json.loads(path.read_text());config['providers']['fake']['models'][0]['maxTokens']=200;path.write_text(json.dumps(config))
        with self.assertRaisesRegex(ValueError,'configuration'):
            v.run_verification(manifest,out,self.cfg,'fake','fake',resume=True)
    def test_same_configuration_groups_across_different_mr_snapshots(self):
        out=self.case.root/'identity-a';out.mkdir()
        first=v.run_verification(self.manifest([]),out,self.cfg,'fake','fake')
        out2=self.case.root/'identity-b';out2.mkdir();other=self.manifest([])
        other['metadata']=dict(other['metadata'],head_sha='a'*40)
        second=v.run_verification(other,out2,self.cfg,'fake','fake')
        self.assertEqual(first['configuration'],second['configuration'])

    def test_absence_citations_are_checked_against_git_objects(self):
        absent={'kind':'absence','version':'head','file':'missing.ts'}
        self.assertEqual(v.verify_citations(self.case.repo,self.case.meta,[absent]),[])
        absent['file']='new.ts'
        self.assertIn('absence citation refers to an existing path',v.verify_citations(self.case.repo,self.case.meta,[absent]))
    def test_line_shift_and_changed_lines_are_not_falsely_aligned(self):
        c=self.case;source=c.head
        old=(c.repo/'new.ts').read_text();(c.repo/'new.ts').write_text(''.join('// padding '+str(i)+'\n' for i in range(40))+old)
        c.git('commit','-qam','shift');shift=c.git('rev-parse','HEAD')
        loc=v.mapped_location(c.repo,source,shift,'new.ts',3)
        self.assertEqual(loc['line'],43)
        (c.repo/'new.ts').write_text((c.repo/'new.ts').read_text().replace('export const current = 2;','export const current = 99;'))
        c.git('commit','-qam','change');changed=c.git('rev-parse','HEAD')
        self.assertIsNone(v.mapped_location(c.repo,source,changed,'new.ts',3)['line'])
    def test_merge_only_candidate_is_preserved_and_positioned(self):
        c=self.case;c.git('checkout','-qb','target',c.base)
        (c.repo/'consumer.ts').write_text('import { size } from "./old";\n')
        c.git('add','.');c.git('commit','-qm','target consumer');target=c.git('rev-parse','HEAD')
        tree=c.git('merge-tree','--write-tree',target,c.head).splitlines()[0];c.git('checkout','--detach',c.head)
        meta=dict(c.meta,base_sha=target,baselines={'diff_base_sha':c.base,'merge_tree_sha':tree,'merge_status':'clean'})
        folder=c.root/'run';folder.mkdir()
        for name,value in [('metadata.json',meta),('run.json',{'exit_code':0,'stop_reasons':['stop']}),('review.json',{'findings':[dict(c.f,file='consumer.ts',line=1,version='merge')],'unconfirmed_risks':[]})]:
            (folder/name).write_text(json.dumps(value))
        manifest=v.prepare(folder,c.root/'merged-evidence');e=manifest['candidates'][0]['evidence']
        self.assertEqual(e['errors'],[]);self.assertIsNone(e['head_excerpt']);self.assertIn('import',e['merge_excerpt']['text'])
        self.assertEqual(e['locations']['target']['line'],1)


class MetricsRegressionTests(unittest.TestCase):
    def test_pending_findings_are_separate_from_decided_precision(self):
        report={'mr':'https://example.test/mr/1','findings':[{'id':f'C{i}'} for i in range(3)],'unconfirmed_risks':[]}
        human=v.human_template(report,{'url':report['mr']})
        human.update(status='complete',adjudicator='expert',reviewed_at='2026-11-06',ground_truth_status='complete',ground_truth_provenance='retrospective')
        for item,verdict in zip(human['findings'],('supported','false_positive','unconfirmed')):
            item.update(human_verdict=verdict,human_category='confirmed' if verdict=='supported' else None,evidence='manual evidence')
        result=adjudicate.assess(report,human)
        self.assertTrue(result['complete'],result['errors'])
        self.assertEqual(result['metrics']['supported_precision'],.5)
        self.assertEqual(result['metrics']['supported_rate'],.3333)
        total=score.aggregate([result]);self.assertEqual(total['supported_precision'],.5)
        second=copy.deepcopy(result);second['aggregate_input']['configuration']={'model':'another'}
        grouped=score.aggregate([result,second]);self.assertTrue(grouped['mixed_configurations']);self.assertEqual(len(grouped['by_configuration']),2)
        self.assertEqual(total['introduced_findings'],1);self.assertEqual(total['preexisting_findings'],0)
    def test_free_text_trace_cannot_inflate_recall(self):
        report={'mr':'test','findings':[],'unconfirmed_risks':[]}
        human=v.human_template(report,{'url':'test'});human.update(status='complete',adjudicator='x',reviewed_at='2026-11-06',ground_truth_status='complete',ground_truth_provenance='retrospective',ground_truth=[{'file':'f.ts','relationship':'used','evidence':'source','found_by':[],'found_in_trace':'made up tool call'}])
        self.assertFalse(adjudicate.assess(report,human)['complete'])
        human['ground_truth'][0]['found_in_trace']={'call_id':'invented','relationship_evidence':'found'}
        self.assertFalse(adjudicate.assess(report,human)['complete'])

if __name__=='__main__':unittest.main()
