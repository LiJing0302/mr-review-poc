import json
import os
import pathlib
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]

class Handler(BaseHTTPRequestHandler):
 def log_message(self, *args): pass
 def do_POST(self):
  body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
  self.server.payloads.append(body)
  if any(m.get('role')=='tool' for m in body['messages']):
   delta={'content':'ok'}; reason='stop'
  else:
   delta={'tool_calls':[{'index':0,'id':'large-graph','type':'function','function':{'name':'codegraph_explore','arguments':'{}'}}]}; reason='tool_calls'
  self.send_response(200); self.send_header('Content-Type','text/event-stream'); self.end_headers()
  for chunk in ({'id':'x','object':'chat.completion.chunk','created':1,'model':'mock','choices':[{'index':0,'delta':delta,'finish_reason':None}]}, {'id':'x','object':'chat.completion.chunk','created':1,'model':'mock','choices':[{'index':0,'delta':{},'finish_reason':reason}]}):
   self.wfile.write(('data: '+json.dumps(chunk)+'\n\n').encode()); self.wfile.flush()
  self.wfile.write(b'data: [DONE]\n\n'); self.wfile.flush()

class GraphOutputIntegrationTest(unittest.TestCase):
 def test_real_pi_sends_preview_and_archives_original(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=pathlib.Path(tmp); cfg=root/'config'; cfg.mkdir(); archive=root/'archive'
   server=ThreadingHTTPServer(('127.0.0.1',0),Handler); server.payloads=[]
   threading.Thread(target=server.serve_forever,daemon=True).start()
   try:
    (cfg/'models.json').write_text(json.dumps({'providers':{'mock':{'baseUrl':f'http://127.0.0.1:{server.server_port}/v1','api':'openai-completions','apiKey':'fake','models':[{'id':'mock','contextWindow':100000,'maxTokens':1000}]}}}))
    tool=root/'graph.js'; tool.write_text('export default function(pi) { pi.registerTool({name:"codegraph_explore",label:"graph",description:"test graph",parameters:{type:"object",properties:{}},execute:async()=>({content:[{type:"text",text:"row\\n".repeat(3000)}]})}); }')
    env={**os.environ,'PI_CODING_AGENT_DIR':str(cfg),'MR_REVIEW_TOOL_ARCHIVE':str(archive)}
    cmd=[str(ROOT/'node_modules/.bin/node'),str(ROOT/'node_modules/@earendil-works/pi-coding-agent/dist/cli.js'),'--offline','--no-extensions','--no-skills','--extension',str(tool),'--extension',str(ROOT/'extensions/exploration-tool-output.js'),'--provider','mock','--model','mock','--tools','codegraph_explore','--mode','json','-p','Check graph']
    p=subprocess.run(cmd,cwd=root,env=env,text=True,capture_output=True,timeout=30)
    self.assertEqual(p.returncode,0,p.stderr)
    messages=server.payloads[-1]['messages']; output=next(m['content'] for m in messages if m.get('role')=='tool')
    self.assertIn('未完整展示',json.dumps(output,ensure_ascii=False)); self.assertEqual(next(archive.glob('*.txt')).read_text(),'row\n'*3000)
    ends=[json.loads(line) for line in p.stdout.splitlines() if json.loads(line).get('type')=='tool_execution_end']
    self.assertIn('mr_review_graph',ends[0]['result']['details'])
   finally: server.shutdown();server.server_close()

if __name__=='__main__': unittest.main()
