import unittest
import copy
import json
from pathlib import Path
import risk_aggregation as agg


def risk(ident, relation='introduced_or_exacerbated', scope='technical', task='T1'):
    return {'id':ident, 'task_ids':[task], 'file':'consumer.ts', 'question':'可能运行错误',
            'what_would_close_it':'确认输入', 'change_relation':relation, 'scope':scope,
            'change_basis':'变更调用参数可能影响未修改的消费者'}


def report(risks, questions=None):
    return {'unconfirmed_risks':risks, 'questions':questions or []}


class RiskAggregationTest(unittest.TestCase):
    def run_aggregate(self, entries, resolutions=None):
        return agg.aggregate(entries, [{'id':'T1'}, {'id':'T2'}], resolutions or {})

    def test_existing_and_visual_preserved_only_in_exploration_details(self):
        existing=risk('old','preexisting_unaffected'); visual=risk('visual','unknown','out_of_scope')
        result, excluded, manual=self.run_aggregate([('worker',{'id':'T1'},report([existing,visual]))])
        self.assertEqual(result, []);self.assertEqual(len(excluded),2);self.assertEqual(manual,[])
        self.assertEqual(excluded[0]['change_basis'],existing['change_basis'])

    def test_5262_historical_output_with_simulated_attribution(self):
        run=Path(__file__).resolve().parents[1]/'runs/dashboard/runs/9a10ee38ffcc47df'
        if not (run/'mr.diff').exists() or not (run/'agent-task-0001.response.txt').exists():
            self.skipTest('fixed MR !5262 snapshot not available')
        self.assertIn('numberOfLines', (run/'mr.diff').read_text())
        raw=json.loads((run/'agent-task-0001.response.txt').read_text())['unconfirmed_risks']
        # Historical reports remain untouched; only simulate explicit new model output.
        annotated=[{**raw[0], 'id':'old','task_ids':['T1'],'change_relation':'preexisting_unaffected',
                    'scope':'technical','change_basis':'旧访问逻辑未改变'},
                   {**raw[1], 'id':'visual','task_ids':['T1'],'change_relation':'unknown',
                    'scope':'out_of_scope','change_basis':'姓名显示样式变化'}]
        visible,excluded,manual=self.run_aggregate([('worker',{'id':'T1'},report(annotated))])
        self.assertFalse(visible or manual);self.assertEqual(len(excluded),2)
        self.assertEqual(json.loads((run/'agent-task-0001.response.txt').read_text())['unconfirmed_risks'],raw)

    def test_indirect_and_unknown_attribution_visible(self):
        a=risk('indirect');b=risk('unknown','unknown')
        result, excluded, manual=self.run_aggregate([('worker',{'id':'T1'},report([a,b]))])
        self.assertEqual([x['id'] for x in result],['indirect','unknown'])
        self.assertFalse(excluded or manual)

    def test_invalid_and_contradictory_preserve_raw(self):
        invalid=risk('bad'); del invalid['change_basis']
        unknown=risk('unknown-id',task='missing')
        contradiction=risk('contradiction')
        weird=['bad raw value', {'id':[], 'scope':[], 'change_relation':[]}]
        raw=[invalid,unknown,contradiction,*weird]; original=copy.deepcopy(raw)
        resolution={'T1':{'status':'ruled_out','resolved_risk_ids':['contradiction','missing-risk']}}
        visible, excluded, manual=self.run_aggregate([('worker',{'id':'T1'},report(raw))],resolution)
        self.assertFalse(visible or excluded); self.assertEqual(len(manual),6)
        self.assertEqual([x['raw'] for x in manual[:5]],original)
        self.assertIn('矛盾',manual[2]['reason']);self.assertIn('未知',manual[-1]['reason'])

    def test_task_conclusion_never_deletes_another_risk(self):
        old=risk('old','preexisting_unaffected');other=risk('other','unknown')
        resolution={'T1':{'status':'ruled_out','resolved_risk_ids':['old']}}
        visible,excluded,manual=self.run_aggregate([('worker',{'id':'T1'},report([old,other]))],resolution)
        self.assertEqual([x['id'] for x in visible],['other']);self.assertEqual([x['id'] for x in excluded],['old']);self.assertFalse(manual)

    def test_explicitly_ruled_out_risk_is_retained_in_details(self):
        item=risk('r','unknown')
        visible,excluded,manual=self.run_aggregate([('worker',{'id':'T1'},report([item]))],{'T1':{'status':'ruled_out','resolved_risk_ids':['r'],'conclusion':'已排除'}})
        self.assertFalse(visible or manual);self.assertEqual(excluded[0]['id'],'r')

    def test_shared_task_risk_id_is_ambiguous_across_agents(self):
        entries=[('agent-1',None,report([risk('same','unknown')])),('worker',{'id':'T1'},report([risk('same','unknown')]))]
        visible,excluded,manual=self.run_aggregate(entries,{'T1':{'status':'ruled_out','resolved_risk_ids':['same']}})
        self.assertFalse(visible or excluded);self.assertEqual(len(manual),2)

    def test_open_question_not_guessed_and_unmet_task_remains(self):
        q={'id':'Q','status':'open','question':'未完成','files':['a.ts'],'evidence':'缺少证据'}
        visible,excluded,manual=self.run_aggregate([('worker',{'id':'T1'},report([risk('r','unknown')],[q]))],{'T1':{'status':'limited','resolved_risk_ids':[]}})
        self.assertEqual(len(visible),1);self.assertEqual(manual[0]['raw'],q)

    def test_duplicate_risk_id_and_ownership_require_review(self):
        a=risk('same');b=risk('same');c=risk('foreign',task='T2')
        _,_,manual=self.run_aggregate([('worker',{'id':'T1'},report([a,b,c]))])
        self.assertEqual(len(manual),3)

if __name__ == '__main__': unittest.main()
