import copy
import json
from pathlib import Path
import unittest
import clue_aggregation


def task(i):
    return {'id':f'T{i}','direction_id':'data_flow','change_file':'a.ts','change_location':'a.ts:1',
            'change_fact':'changed return value','diff_refs':[{'file':'a.ts','page':1}],
            'clues':[{'id':f'C{i}','known_fact':'return changed','hypothesis':'caller may fail',
                      'question':'does caller fail','potential_impact':'exception','stop_condition':'inspect caller'}]}


def risk(i,agent=True):
    return {'id':f'R{i}', 'task_ids':[f'T{i}'],'clue_ids':[f'C{i}'],'file':'a.ts','question':'is caller safe',
            'what_would_close_it':'inspect caller','change_relation':'unknown','scope':'technical','change_basis':'return value changed'}


def report(risks=(),questions=(),outcomes=(),findings=(),status='limited'):
    return {'findings':list(findings),'unconfirmed_risks':list(risks),'questions':list(questions),
            'resolution':{'status':status,'resolved_risk_ids':[]},'clue_results':list(outcomes)}


def outcome(i,status='needs_validation'):
    return {'clue_id':f'C{i}','status':status,'conclusion':'investigation result','evidence_ids':['E1'],
            'unmet_conditions':['need runtime'] if status=='needs_validation' else []}


class ClueAggregationTest(unittest.TestCase):
    def test_multiple_risks_for_same_clue_are_not_discarded(self):
        t=task(1);first=risk(1);second={**risk(1),'id':'R-other','question':'independent impact'}
        old={**risk(1),'id':'R-old','change_relation':'preexisting_unaffected'}
        worker=report([first,second,old],outcomes=[outcome(1)])
        risks,excluded,manual,clues=clue_aggregation.aggregate([('worker',t,worker)],[t],{}, {'T1':['E1']})
        self.assertEqual({r['id'] for r in risks},{'R1','R-other'})
        self.assertEqual([r['id'] for r in excluded],['R-old'])
        self.assertEqual(clues[0]['status'],'needs_validation');self.assertFalse(manual)

    def test_same_risk_id_with_different_claims_requires_human_review(self):
        t=task(1);one=risk(1);two={**risk(1),'question':'different condition'}
        worker=report([one,two],outcomes=[outcome(1)])
        risks,excluded,manual,clues=clue_aggregation.aggregate([('worker',t,worker)],[t],{}, {'T1':['E1']})
        self.assertEqual(len(risks),2);self.assertFalse(excluded)
        self.assertTrue(any(x.get('risk_id')=='R1' for x in manual))
        self.assertEqual(clues[0]['status'],'uncompleted')

    def test_recorded_conflict_does_not_promote_or_close_clue(self):
        t=task(1); worker=report(outcomes=[outcome(1,'ruled_out')],status='ruled_out')
        worker['recorded_protocol_warnings']=['unmet stop conditions must be recorded as limited']
        risks,excluded,manual,clues=clue_aggregation.aggregate([('worker',t,worker)],[t],{}, {'T1':['E1']})
        self.assertEqual(clues[0]['status'],'uncompleted')
        self.assertTrue(risks);self.assertFalse(excluded)
        self.assertTrue(any('矛盾' in item['reason'] for item in manual))

    def test_needs_validation_candidate_conflict_is_not_promoted_or_lost(self):
        t=task(1); finding={'clue_ids':['C1'],'title':'bug','what_changed':'code',
                            'trigger':'condition','adverse_impact':'effect','task_id':'T1','sources':[]}
        reports=[('worker',t,report(outcomes=[outcome(1)],findings=[finding]))]
        risks,_,manual,clues=clue_aggregation.aggregate(reports,[t],{}, {'T1':['E1']})
        self.assertEqual(clues[0]['status'],'uncompleted')
        out=clue_aggregation.reconcile_findings([finding],clues,manual)
        self.assertEqual(out[0]['evidence_status'],'needs_human_review')
        self.assertTrue(any(x.get('raw')==finding for x in manual))
        self.assertEqual(len(risks),1)

    def test_dedup_requires_same_clue_and_exact_observed_impact(self):
        one={'clue_ids':['C1'],'what_changed':'code','trigger':'condition','adverse_impact':'effect',
             'task_id':'T1','sources':[{'agent':'one'}]}
        same={**copy.deepcopy(one),'sources':[{'agent':'two'}]}
        distinct={**copy.deepcopy(one),'adverse_impact':'different effect'}
        manual=[];out=clue_aggregation.reconcile_findings([one,same,distinct],[{'id':'C1','status':'found_candidate'}],manual)
        self.assertEqual(len(out),2);self.assertEqual(len(out[0]['sources']),2)
        self.assertFalse(manual)

    def test_5251_linked_excluded_and_two_limited_are_not_duplicated(self):
        tasks=[task(1),task(2),task(3)]
        planner={'findings':[],'questions':[],'unconfirmed_risks':[risk(1),risk(2),risk(3)]}
        reports=[('agent-1',None,planner)]
        for t in tasks:
            i=int(t['id'][1:]);st='ruled_out' if i==1 else 'needs_validation'
            reports.append((f'worker{i}',t,report([] if i==1 else [risk(i)],outcomes=[outcome(i,st)])))
        risks,excluded,manual,clues=clue_aggregation.aggregate(reports,tasks,{}, {t['id']:['E1'] for t in tasks})
        self.assertEqual([c['status'] for c in clues],['ruled_out','needs_validation','needs_validation'])
        self.assertEqual([x['clue_ids'] for x in risks],[['C2'],['C3']]);self.assertEqual(excluded[0]['id'],'C1');self.assertFalse(manual)
        self.assertEqual(len(clues[1]['sources']),2)

    def test_real_5251_snapshot_simulated_clue_handoff(self):
        root=Path(__file__).resolve().parents[1]/'runs/dashboard/runs/4886773fef7e4684'
        if not (root/'mr.diff').exists():self.skipTest('MR !5251 fixed snapshot unavailable')
        self.assertIn('ScreenFoldProvider', (root/'mr.diff').read_text())
        original=json.loads((root/'exploration-progress.json').read_text())
        planner=copy.deepcopy(json.loads((root/'agent-1.phase.json').read_text())['report'])
        tasks=copy.deepcopy(original['tasks']);reports=[];delivered={}
        for i,t in enumerate(tasks,1):
            t['clues']=[{'id':f'C{i}','known_fact':t['change_fact'],'hypothesis':'需核实',
                         'question':t['question'],'potential_impact':t['potential_impact'],'stop_condition':t['stop_condition']}]
            t['diff_refs']=[{'file':t['change_file'],'page':1}]
        for field in ('unconfirmed_risks','questions'):
            for item in planner[field]:
                tid=item['task_ids'][0];item['clue_ids']=['C'+tid[1:]]
        reports.append(('agent-1',None,planner))
        for i,t in enumerate(tasks,1):
            worker=copy.deepcopy(json.loads((root/f'agent-task-{i:04d}.phase.json').read_text())['report'])
            for field in ('unconfirmed_risks','questions','findings'):
                for item in worker[field]:item['clue_ids']=[f'C{i}']
            res=worker['resolution'];worker['clue_results']=[{'clue_id':f'C{i}',
                'status':'ruled_out' if i==1 else 'needs_validation','conclusion':res['conclusion'],
                'evidence_ids':res['evidence_ids'],'unmet_conditions':res['unmet_conditions']}]
            delivered[t['id']]=res['evidence_ids'];reports.append((f'worker{i}',t,worker))
        risks,excluded,manual,clues=clue_aggregation.aggregate(reports,tasks,{},delivered)
        self.assertEqual([c['status'] for c in clues],['ruled_out','needs_validation','needs_validation'])
        # Planner and worker used different risk IDs; preserve both rather
        # than silently dropping one based on a shared clue.
        self.assertEqual([r['clue_ids'] for r in risks],[['C2'],['C2'],['C3'],['C3']]);self.assertEqual(excluded[0]['id'],'C1');self.assertFalse(manual)
        self.assertEqual(json.loads((root/'exploration-progress.json').read_text()),original)

    def test_two_clues_per_task_independent_and_no_implicit_closure(self):
        t=task(1);other=copy.deepcopy(t['clues'][0]);other['id']='C2';t['clues'].append(other)
        reports=[('worker',t,report(outcomes=[outcome(1,'ruled_out')]))]
        risks,excluded,manual,clues=clue_aggregation.aggregate(reports,[t],{}, {'T1':['E1']})
        self.assertEqual([c['status'] for c in clues],['ruled_out','uncompleted']);self.assertEqual(risks[0]['clue_ids'],['C2']);self.assertTrue(manual)

    def test_failed_unknown_duplicate_and_undelivered_preserve_raw(self):
        t1,t2=task(1),task(2);bad=outcome(1,'ruled_out');bad['evidence_ids']=['unknown']
        unknown=outcome(8); badrisk=risk(1);badrisk['clue_ids']=['C999']
        reports=[('worker',t1,report([badrisk],outcomes=[bad,unknown]))]
        risks,_,manual,clues=clue_aggregation.aggregate(reports,[t1,t2],{}, {'T1':['E1']})
        self.assertEqual([x['status'] for x in clues],['uncompleted','uncompleted']);self.assertEqual(len(risks),2)
        self.assertTrue(any(x['raw']==unknown for x in manual));self.assertTrue(any(x['raw']==badrisk for x in manual));self.assertTrue(any('未交付' in x['reason'] for x in manual))

    def test_contradictory_or_unlinked_issues_are_preserved(self):
        t=task(1);finding={'clue_ids':['C1'],'title':'bug'};unlinked=risk(1);unlinked.pop('clue_ids')
        reports=[('worker',t,report([unlinked],outcomes=[outcome(1,'ruled_out')],findings=[finding]))]
        risks,_,manual,clues=clue_aggregation.aggregate(reports,[t],{}, {'T1':['E1']})
        self.assertEqual(clues[0]['status'],'uncompleted');self.assertTrue(risks);self.assertTrue(any(x['raw']==unlinked for x in manual));self.assertTrue(any('矛盾' in x['reason'] for x in manual))

    def test_out_of_scope_preserved_in_detail(self):
        t=task(1);r=risk(1);r['scope']='out_of_scope'
        risks,excluded,manual,clues=clue_aggregation.aggregate([('worker',t,report([r],outcomes=[outcome(1)]))],[t],{}, {'T1':['E1']})
        self.assertFalse(risks or manual);self.assertEqual(excluded[0]['id'],'R1');self.assertEqual(clues[0]['sources'][0]['raw'],r)

if __name__=='__main__':unittest.main()
