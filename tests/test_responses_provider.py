import json, os, pathlib, subprocess, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import exploration_protocol
from runtime import decode_object

ROOT=pathlib.Path(__file__).resolve().parents[1]
class Handler(BaseHTTPRequestHandler):
 def log_message(self,*args): pass
 def do_POST(self):
  data=json.loads(self.rfile.read(int(self.headers['Content-Length'])));self.server.requests.append((self.path,data,self.headers.get('Authorization')))
  wants_tool=bool(data.get('tools')) and not any(x.get('type')=='function_call_output' for x in data['input'] if isinstance(x,dict))
  if wants_tool:
   item={'id':'fc_test','type':'function_call','call_id':'call_test','name':'read','arguments':json.dumps({'path':self.server.target}),'status':'completed'}
   events=[{'type':'response.output_item.added','output_index':0,'item':{**item,'arguments':''}},{'type':'response.output_item.done','output_index':0,'item':item}]
  else:
   text='{"summary":"ok","findings":[],"expansion_trace":[],"unconfirmed_risks":[],"questions":[]}' if data.get('text') else 'ok'
   if data.get('text',{}).get('format',{}).get('name')=='mr_review_planner':
    text=json.dumps({**json.loads(text),'tasks':[]})
   item={'id':'msg_test','type':'message','role':'assistant','status':'completed','content':[{'type':'output_text','text':text,'annotations':[]}]}
   events=[{'type':'response.output_item.added','output_index':0,'item':{**item,'content':[]}},{'type':'response.output_text.delta','output_index':0,'content_index':0,'delta':text},{'type':'response.output_item.done','output_index':0,'item':item}]
  events.append({'type':'response.completed','response':{'id':'resp_test','status':'completed','output':[item],'usage':{'input_tokens':10,'output_tokens':10,'total_tokens':20}}})
  payload=''.join('data: '+json.dumps(x)+'\n\n' for x in events)+'data: [DONE]\n\n'
  raw=payload.encode();self.send_response(200);self.send_header('Content-Type','text/event-stream');self.send_header('Content-Length',str(len(raw)));self.end_headers();self.wfile.write(raw)

class ResponsesTest(unittest.TestCase):
 def test_pi_responses_tool_loop_and_separate_schema(self):
  with tempfile.TemporaryDirectory() as tmp:
   folder=pathlib.Path(tmp);(folder/'target.txt').write_text('tool evidence')
   server=ThreadingHTTPServer(('127.0.0.1',0),Handler);server.requests=[];server.target=str(folder/'target.txt');threading.Thread(target=server.serve_forever,daemon=True).start()
   try:
    cfg={'providers':{'suoxie':{'baseUrl':f'http://127.0.0.1:{server.server_port}/v1','api':'openai-responses','apiKey':'$SUOXIE_API_KEY','models':[{'id':'gpt-6.1-terra','contextWindow':128000,'maxTokens':8192}]}}}
    (folder/'models.json').write_text(json.dumps(cfg));env=os.environ.copy();env.update(PI_CODING_AGENT_DIR=tmp,SUOXIE_API_KEY='local-test-key')
    cmd=[str(ROOT/'node_modules/.bin/node'),str(ROOT/'node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js'),'--offline','--no-session','--no-extensions','--no-skills','--provider','suoxie','--model','gpt-6.1-terra']
    p=subprocess.run(cmd+['--tools','read','--mode','json','-p','Read the file'],cwd=folder,env=env,capture_output=True,text=True,timeout=30)
    self.assertEqual(p.returncode,0,p.stderr+p.stdout[-2000:]);events=[json.loads(x) for x in p.stdout.splitlines() if x.startswith('{')];self.assertTrue(any(x.get('type')=='tool_execution_end' and not x.get('isError') for x in events))
    self.assertEqual(len(server.requests),2);self.assertTrue(any(x.get('type')=='function_call_output' for x in server.requests[-1][1]['input']))
    p=subprocess.run(cmd+['--extension',str(ROOT/'extensions/exploration-structured.js'),'--no-tools','--mode','json','-p','Convert'],cwd=folder,env=env,capture_output=True,text=True,timeout=30)
    self.assertEqual(p.returncode,0,p.stderr+p.stdout[-2000:]);payload=server.requests[-1][1];self.assertEqual(payload['text']['format']['type'],'json_schema');self.assertEqual(payload['text']['format']['name'],'mr_review_exploration');self.assertFalse(payload.get('tools'))
    schema=exploration_protocol.planner_schema();schema_path=folder/'planner.schema.json';schema_path.write_text(json.dumps(schema))
    env.update(MR_EXPLORATION_SCHEMA=str(schema_path),MR_EXPLORATION_SCHEMA_NAME='mr_review_planner')
    before=len(server.requests)
    p=subprocess.run(cmd+['--extension',str(ROOT/'extensions/exploration-structured.js'),'--tools','read','--mode','json','-p','Read the file then produce the report'],cwd=folder,env=env,capture_output=True,text=True,timeout=30)
    self.assertEqual(p.returncode,0,p.stderr+p.stdout[-2000:]);self.assertEqual(len(server.requests)-before,2)
    for _,request,_ in server.requests[before:]:
     self.assertEqual(request['text']['format'],{'type':'json_schema','name':'mr_review_planner','strict':True,'schema':schema})
     self.assertEqual([tool['name'] for tool in request['tools']],['read'])
    events=[json.loads(x) for x in p.stdout.splitlines() if x.startswith('{')]
    self.assertTrue(any(x.get('type')=='tool_execution_end' and not x.get('isError') for x in events))
    final=next(x['message'] for x in reversed(events) if x.get('type')=='message_end' and x['message'].get('role')=='assistant')
    self.assertEqual(decode_object(''.join(x.get('text','') for x in final['content'] if x.get('type')=='text'))['tasks'],[])
    p=subprocess.run(cmd+['--extension',str(ROOT/'extensions/verification-structured.js'),'--no-tools','--mode','json','-p','Convert'],cwd=folder,env=env,capture_output=True,text=True,timeout=30)
    self.assertEqual(p.returncode,0,p.stderr+p.stdout[-2000:]);self.assertEqual(server.requests[-1][1]['text']['format']['name'],'mr_review_verdicts')
    for path,payload,auth in server.requests:
     self.assertEqual(path,'/v1/responses');self.assertEqual(payload['model'],'gpt-6.1-terra');self.assertIs(payload['store'],False);self.assertIs(payload['stream'],True);self.assertEqual(auth,'Bearer local-test-key')
   finally:server.shutdown();server.server_close()
if __name__=='__main__':unittest.main()
