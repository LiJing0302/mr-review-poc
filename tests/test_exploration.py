import pathlib,sys,unittest,tempfile,json,hashlib
sys.path.insert(0,str(pathlib.Path(__file__).resolve().parents[1]))
import exploration
import review

class ExplorationTest(unittest.TestCase):
 def test_record_calls_without_inventing_coverage(self):
  events=[{'type':'tool_execution_start','toolCallId':'a','toolName':'grep','args':{'pattern':'key'}},
          {'type':'tool_execution_end','toolCallId':'a','isError':False},
          {'type':'tool_execution_start','toolCallId':'b','toolName':'read','args':{'path':'x.ts'}}]
  result=exploration.summarize(events,[{'status':'M','base_path':'x.ts','head_path':'x.ts'}])
  self.assertEqual([x['outcome'] for x in result['tool_calls']],['success','not_observed'])
  self.assertEqual(result['coverage_status'],'not_established')
 def test_failed_call_not_recorded_as_success(self):
  result=exploration.summarize([{'type':'tool_execution_start','toolCallId':'a','toolName':'grep'}, {'type':'tool_execution_end','toolCallId':'a','isError':True}],[])
  self.assertEqual(result['tool_calls'][0]['outcome'],'error')
 def test_graph_status_distinguishes_availability_and_outcomes(self):
  self.assertEqual(exploration.codegraph_status(False,[],index_error='offline')['state'],'unavailable')
  self.assertEqual(exploration.codegraph_status(True,[])['tool_availability'],'unverified')
  call={'tool':'codegraph_explore','outcome':'error'}
  status=exploration.codegraph_status(True,[call],True)
  self.assertEqual(status['state'],'failed');self.assertEqual(status['policy'],'required');self.assertEqual(status['tool_availability'],'confirmed')
  call['outcome']='not_observed';self.assertEqual(exploration.codegraph_status(True,[call])['state'],'no_result')
  call['outcome']='success';self.assertEqual(exploration.codegraph_status(True,[call])['state'],'succeeded')
 def test_graph_limit_is_reported_and_archive_integrity_is_checked(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=pathlib.Path(tmp); folder=root/'tool-results'/'phase'; folder.mkdir(parents=True)
   archive=folder/'graph.txt'; data='图数据'.encode(); archive.write_bytes(data)
   info={'scope_limited':True,'previewed':True,'archive':str(archive),'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest(),'max_files':3,'query':'Foo'}
   event={'type':'tool_execution_end','toolCallId':'g1','toolName':'codegraph_explore','isError':False,'result':{'details':{'mr_review_graph':info}}}
   events=root/'events.jsonl';events.write_text(json.dumps(event)+'\n')
   phase={'events':'events.jsonl','events_digest':hashlib.sha256(events.read_bytes()).hexdigest()}
   self.assertEqual(review.verify_phase_artifacts(root,phase)[0]['call_id'],'g1')
   archive.write_text('changed')
   with self.assertRaisesRegex(ValueError,'graph archive changed'):review.verify_phase_artifacts(root,phase)
   archive.unlink()
   with self.assertRaisesRegex(ValueError,'graph archive missing'):review.verify_phase_artifacts(root,phase)
   events.write_text('')
   with self.assertRaisesRegex(ValueError,'event log missing or changed'):review.verify_phase_artifacts(root,phase)
 def test_graph_limit_is_visible_in_evidence(self):
  info={'scope_limited':True,'max_files':3,'previewed':False}
  events=[{'type':'tool_execution_start','toolCallId':'g','toolName':'codegraph_explore','args':{'query':'Foo'}}, {'type':'tool_execution_end','toolCallId':'g','isError':False,'result':{'details':{'mr_review_graph':info}}}]
  self.assertEqual(exploration.summarize(events,[])['tool_calls'][0]['graph_limit'],info)
if __name__=='__main__':unittest.main()
