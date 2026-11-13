import json
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
import single_review

DIFF='diff --git a/a.ts b/a.ts\n--- a/a.ts\n+++ b/a.ts\n@@ -1 +1 @@\n-return 1\n+return 0\n'

class SingleReviewTests(unittest.TestCase):
    def execute(self, response, diff=DIFF):
        with tempfile.TemporaryDirectory() as tmp:
            p=pathlib.Path(tmp);(p/'mr.diff').write_text(diff)
            meta={'worktree':tmp,'head_sha':'a'*40,'title':'test','description':'','baselines':{'diff_base_sha':'b'*40,'target_sha':'b'*40,'merge_status':'clean'}}
            args=SimpleNamespace(output_dir=tmp,provider='mock',model='mock',exploration_timeout=30)
            root=SimpleNamespace(BIN=pathlib.Path('/bin'),PI=pathlib.Path('/tmp/pi'),ROOT=pathlib.Path('/tmp'))
            def fake(cmd,**kw):
                self.assertEqual(cmd[cmd.index('--tools')+1],'read,grep,find,ls');self.assertIn('--no-context-files',cmd);self.assertEqual(kw['env']['MR_REVIEW_HEAD_WORKTREE'],tmp)
                self.assertTrue(kw['stdin'].read().endswith(diff));self.assertEqual(cmd[-1],'-p')
                kw['stdout'].write(json.dumps({'type':'tool_execution_start','toolCallId':'c1','toolName':'read','args':{'path':'a.ts'}})+'\n')
                kw['stdout'].write(json.dumps({'type':'message_end','message':{'role':'assistant','stopReason':'stop','usage':{'input':3},'content':[{'type':'text','text':response}]}})+'\n')
                return SimpleNamespace(returncode=0)
            with patch('single_review.run_process',side_effect=fake),patch('single_review.verify_review.snapshot_errors',return_value=[]):
                try: result=single_review.run(meta,args,{},root);error=None
                except RuntimeError as exc: result=None;error=str(exc)
            return result,error,json.loads((p/'review.json').read_text()),json.loads((p/'run.json').read_text()),(p/'single-review.response.txt').read_text()

    def test_single_model_result(self):
        result,error,report,stats,raw=self.execute(json.dumps({'summary':'ok','findings':[{'file':'a.ts','line':1,'title':'bad'}],'unconfirmed_risks':[]}))
        self.assertIsNone(error);self.assertEqual(len(result['findings']),1);self.assertFalse(stats['graph_tool_called']);self.assertEqual(stats['tool_counts'],{'read':1})

    def test_large_diff_is_passed_in_full_through_stdin(self):
        diff=DIFF+('新增变更\n'*30000)+'+END-OF-DIFF\n'
        result,error,report,stats,raw=self.execute(json.dumps({'summary':'ok','findings':[],'unconfirmed_risks':[]}),diff)
        self.assertIsNone(error)
        self.assertFalse(any('60000' in x for x in report['limitations']))

    def test_invalid_output_preserves_raw_and_fails(self):
        result,error,report,stats,raw=self.execute('not json')
        self.assertIn('无法解析',error);self.assertEqual(raw.strip(),'not json');self.assertTrue(stats['validation_errors'])

    def test_graph_backends_and_outcomes(self):
        for backend, available, outcome in [('codegraph',True,'success'),('codegraph',True,'error'),('codegraph',True,'not_observed'),('codebase_memory',True,'success'),('codebase_memory',True,'not_called'),('codegraph',False,'not_called')]:
            with self.subTest(backend=backend,available=available,outcome=outcome), tempfile.TemporaryDirectory() as tmp:
                p=pathlib.Path(tmp); (p/'mr.diff').write_text(DIFF)
                meta={'run_id':'test','worktree':tmp,'head_sha':'a'*40,'title':'test','description':'','graph_backend':backend,'baselines':{'diff_base_sha':'b'*40,'target_sha':'b'*40,'merge_status':'clean'}}
                args=SimpleNamespace(output_dir=tmp,provider='mock',model='mock',exploration_timeout=30)
                root=SimpleNamespace(BIN=pathlib.Path('/bin'),PI=pathlib.Path('/tmp/pi'),ROOT=pathlib.Path('/tmp'),EXT=pathlib.Path('/tmp/codegraph.js'))
                name='codegraph_explore' if backend=='codegraph' else 'mcp__mr_cbm__search_graph'
                def fake(cmd,**kw):
                    tools=cmd[cmd.index('--tools')+1]
                    self.assertEqual(name in tools if backend=='codegraph' else 'mcp__mr_cbm__*' in tools,available)
                    self.assertEqual('--no-mcp' in cmd,not available)
                    if available:
                        self.assertIn('builtin:mcp',cmd)
                        self.assertIn(single_review.codebase_memory.EXT if backend=='codebase_memory' else root.EXT,cmd)
                        if backend=='codebase_memory': self.assertEqual(kw['env']['MR_CBM_PROJECT'],'mr_test_head')
                    if available and outcome!='not_called':
                        kw['stdout'].write(json.dumps({'type':'tool_execution_start','toolCallId':'g1','toolName':name,'args':{}})+'\n')
                        if outcome!='not_observed': kw['stdout'].write(json.dumps({'type':'tool_execution_end','toolCallId':'g1','toolName':name,'isError':outcome=='error'})+'\n')
                    response=json.dumps({'summary':'ok','findings':[],'unconfirmed_risks':[]})
                    kw['stdout'].write(json.dumps({'type':'message_end','message':{'role':'assistant','stopReason':'stop','content':[{'type':'text','text':response}]}})+'\n')
                    return SimpleNamespace(returncode=0)
                with patch('single_review.run_process',side_effect=fake),patch('single_review.verify_review.snapshot_errors',return_value=[]):
                    single_review.run(meta,args,{},root,available)
                stats=json.loads((p/'run.json').read_text())
                expected='unavailable' if not available else {'success':'succeeded','error':'failed','not_observed':'no_result','not_called':'not_called'}[outcome]
                self.assertEqual(stats['codegraph']['state'],expected)
                self.assertEqual(stats['graph_tool_succeeded'],available and outcome=='success')

if __name__=='__main__':unittest.main()
