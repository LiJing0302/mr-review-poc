"""Exercise cancellation across real process groups and Git worktrees."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from review4 import automation, process_group
from review4.serve import create_server


def wait_for(predicate, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.05)
    raise AssertionError('timed out waiting for expected state')


@unittest.skipUnless(sys.platform in ('darwin', 'linux'), 'requires POSIX process groups')
class SupersedeIntegrationTest(unittest.TestCase):
    def test_real_launch_switches_running_model_review(self):
        from review4.launch import launch_review
        from review4 import custom_models
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'repo'; repo.mkdir()
            def git(*args):
                return subprocess.run(['git', '-C', str(repo), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git('init','-q'); git('config','user.name','Test'); git('config','user.email','test@example.com')
            git('remote','add','origin','https://git.example/group/repo.git')
            (repo/'file.txt').write_text('base\n'); git('add','.'); git('commit','-qm','base')
            base=git('rev-parse','HEAD')
            (repo/'file.txt').write_text('first\n'); git('commit','-qam','first'); head1=git('rev-parse','HEAD')
            (repo/'file.txt').write_text('second\n'); git('commit','-qam','second'); head2=git('rev-parse','HEAD')
            first_request = threading.Event()
            release = threading.Event()
            class ModelHandler(BaseHTTPRequestHandler):
                def log_message(self, *args): pass
                def do_POST(self):
                    self.rfile.read(int(self.headers.get('Content-Length','0')))
                    if not first_request.is_set():
                        first_request.set()
                        release.wait(30)
                    body=json.dumps({'choices':[{'message':{'role':'assistant','content':'{"verdicts":[]}'}}],
                                     'usage':{'prompt_tokens':1,'completion_tokens':1}}).encode()
                    try:
                        self.send_response(200); self.send_header('Content-Type','application/json')
                        self.send_header('Content-Length',str(len(body))); self.end_headers(); self.wfile.write(body)
                    except (BrokenPipeError, ConnectionResetError): pass
            model_server=ThreadingHTTPServer(('127.0.0.1',0),ModelHandler)
            threading.Thread(target=model_server.serve_forever,daemon=True).start()
            config={'providers':{'mock':{'baseUrl':f'http://127.0.0.1:{model_server.server_port}/v1',
                     'api':'openai-completions','apiKey':'$TEST_MODEL_KEY',
                     'models':[{'id':'test','contextWindow':128000,'maxTokens':1024}]}}}
            store=automation.Store(root/'runs')
            store.save_project({'url':'https://git.example/group/repo','repo':str(repo),
                'token_env':'TOKEN','provider':'mock','model':'test','debounce_sec':0})
            server=create_server(0,runs_dir=store.path.parent)
            mr={'iid':1,'state':'opened','title':'MR','description':'','target_branch':'master',
                'diff_refs':{'base_sha':base,'head_sha':head1,'start_sha':base}}
            class Client:
                token='test-token'
                def list(self,cursor=None,state='all'): return [{'iid':1}]
                def detail(self,iid): return dict(mr)
            client=Client()
            def info(*args):
                return {'url':'https://git.example/group/repo/-/merge_requests/1','title':'MR','description':'',
                        'base_sha':base,'head_sha':mr['diff_refs']['head_sha']}
            try:
                with mock.patch.object(automation.mrcreate,'load_gitlab_mr',side_effect=info), \
                     mock.patch.object(custom_models,'prepare_spawn',return_value=(config,{'TEST_MODEL_KEY':'fake'})):
                    automation.scan(store,store.projects()[0],client)
                    automation.dispatch(store,server,launch_review,lambda _:client)
                    old=store.jobs()[0]
                    self.assertTrue(first_request.wait(30), (server.registry.read_status(old['run_id']),
                                    (server.registry.run_dir(old['run_id'])/'runner.log').read_text()))
                    tree=automation.worktree_parent(store,old['project_id'],old['iid'])/'worktree'
                    inode=tree.stat().st_ino
                    mr['diff_refs']={'base_sha':base,'head_sha':head2,'start_sha':base}
                    automation.scan(store,store.projects()[0],client)
                    def stopped():
                        automation.cancel_superseded(store,server)
                        return next(j for j in store.jobs() if j['id']==old['id'])['status']=='superseded'
                    wait_for(stopped)
                    release.set()
                    automation.dispatch(store,server,launch_review,lambda _:client)
                    current=store.jobs()[0]
                    self.assertEqual(current['head_sha'],head2)
                    def completed():
                        automation.reconcile(store,server.registry)
                        job=next(j for j in store.jobs() if j['id']==current['id'])
                        if job['status']=='failed':
                            self.fail((server.registry.run_dir(job['run_id'])/'runner.log').read_text())
                        return job['status']=='completed'
                    wait_for(completed,timeout=40)
                    self.assertEqual(tree.stat().st_ino,inode)
                    self.assertEqual((tree/'file.txt').read_text(),'second\n')
                    self.assertEqual(git('status','--porcelain'),'')
                    self.assertEqual(server.registry.read_status(old['run_id'])['status'],'superseded')
            finally:
                release.set()
                for runid,(proc,_) in list(server._children.items()):
                    if process_group.identifies_worker(proc.pid,runid): process_group.kill_and_wait(proc.pid)
                server.server_close(); model_server.shutdown(); model_server.server_close()

    def test_second_worker_waits_for_same_worktree_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "shared ' workspace"
            parent.mkdir()
            runs = root / 'runs'
            from review4.registry import RunRegistry
            registry = RunRegistry(runs)
            script = root / 'lease_worker.py'
            script.write_text('from pathlib import Path\nimport sys,time\nPath(sys.argv[1]).write_text("started")\ntime.sleep(float(sys.argv[2]))\n')
            env = dict(os.environ, REVIEW4_AUTOMATION_WORKTREE_PARENT=str(parent))
            processes = []
            try:
                for number, delay in ((1, 60), (2, 0)):
                    runid = f'lease{number}'
                    registry.create_run(runid, status='running')
                    proc = subprocess.Popen([sys.executable, '-m', 'review4.worker', '--run-id', runid,
                                             '--runs-dir', str(runs), '--', sys.executable, str(script),
                                             str(root / runid), str(delay)], env=env, start_new_session=True,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    processes.append(proc)
                    if number == 1:
                        wait_for((root / runid).exists)
                time.sleep(.4)
                self.assertFalse((root / 'lease2').exists())
                self.assertTrue(process_group.identifies_worker(processes[0].pid, 'lease1'))
                self.assertTrue(process_group.kill_and_wait(processes[0].pid))
                processes[0].wait(timeout=5)
                wait_for((root / 'lease2').exists)
                processes[1].wait(timeout=5)
            finally:
                for proc in processes:
                    if proc.poll() is None:
                        process_group.kill_and_wait(proc.pid)
                        proc.wait(timeout=5)

    def test_new_push_stops_npm_tree_and_reuses_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / 'repo'
            repo.mkdir()
            def git(*args):
                return subprocess.run(['git', '-C', str(repo), *args], check=True,
                                      capture_output=True, text=True).stdout.strip()
            git('init', '-q')
            git('config', 'user.name', 'Test')
            git('config', 'user.email', 'test@example.com')
            git('remote', 'add', 'origin', 'https://git.example/group/repo.git')
            (repo / 'file.txt').write_text('base')
            git('add', 'file.txt')
            git('commit', '-qm', 'base')
            base = git('rev-parse', 'HEAD')
            started, orphan = root / 'started', root / 'orphan'
            delayed = "setTimeout(()=>require('fs').writeFileSync(%s,'bad'),4000)" % json.dumps(str(orphan))
            script = ("const cp=require('child_process');" +
                      "cp.spawn(process.execPath,['-e',%s],{stdio:'ignore'});" % json.dumps(delayed) +
                      "require('fs').writeFileSync(%s,'yes');" % json.dumps(str(started)) +
                      "setTimeout(()=>{},60000)")
            (repo / 'install.js').write_text(script)
            (repo / 'package.json').write_text(json.dumps({'name':'review4-test','version':'1.0.0',
                                                           'scripts':{'postinstall':'node install.js'}}))
            (repo / 'package-lock.json').write_text(json.dumps({'name':'review4-test','version':'1.0.0',
                'lockfileVersion':3,'requires':True,'packages':{'':{'name':'review4-test','version':'1.0.0'}}}))
            git('add', '.'); git('commit', '-qm', 'first')
            head1 = git('rev-parse', 'HEAD')
            (repo / 'file.txt').write_text('new head')
            (repo / 'package.json').write_text(json.dumps({'name':'review4-test','version':'1.0.0'}))
            git('add', '.'); git('commit', '-qm', 'second')
            head2 = git('rev-parse', 'HEAD')
            before = git('status', '--porcelain')
            store = automation.Store(root / 'runs')
            project_id = store.save_project({'url':'https://git.example/group/repo','repo':str(repo),
                'token_env':'TOKEN','provider':'test','model':'test','debounce_sec':0})
            mr = {'iid':1,'state':'opened','title':'MR','description':'', 'target_branch':'master',
                  'diff_refs':{'base_sha':base,'head_sha':head1,'start_sha':base}}
            class Client:
                token = 'test-token'
                def list(self, cursor=None, state='all'): return [{'iid':1}]
                def detail(self, iid): return dict(mr)
            client = Client()
            server = create_server(0, runs_dir=store.path.parent)
            worker = root / 'worker.py'
            worker.write_text('''import os, sys\nfrom pathlib import Path\nfrom review4.snapshot import create_snapshot, install_npm_dependencies\nfrom review4.registry import RunRegistry\nrepo, base, head, parent, runs, runid = sys.argv[4:]\ns = create_snapshot(repo, base_sha=base, head_sha=head, worktree_parent=parent, reuse=True)\ninstall_npm_dependencies(s, Path(runs)/runid)\nRunRegistry(runs).set_status(runid, "completed")\n''')
            launches = []
            def launch(server, **kw):
                runid = 'worker' + str(len(launches) + 1)
                server.registry.create_run(runid, status='running')
                log = open(server.registry.run_dir(runid) / 'runner.log', 'wb')
                env = dict(os.environ, REVIEW4_AUTOMATION_WORKTREE_PARENT=str(kw['worktree_parent']),
                           PYTHONPATH=str(Path(__file__).resolve().parent.parent), npm_config_offline='true',
                           npm_config_audit='false', npm_config_fund='false')
                argv = [sys.executable, '-m', 'review4.worker', '--run-id', runid,
                        '--runs-dir', str(store.path.parent), '--', sys.executable,
                        str(worker), 'review4.run', '--run-id', runid, str(repo),
                        kw['base'], kw['head'], str(kw['worktree_parent']), str(store.path.parent), runid]
                proc = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
                server._children[runid] = (proc, log)
                threading.Thread(target=server._watch_child, args=(runid, proc, log, proc.pid), daemon=True).start()
                launches.append((runid, proc, Path(kw['worktree_parent']) / 'worktree'))
                return {'run_id':runid, 'process_group':proc.pid}
            def info(*args):
                return {'url':'https://git.example/group/repo/-/merge_requests/1','title':'MR','description':'',
                        'base_sha':base,'head_sha':mr['diff_refs']['head_sha']}
            try:
                automation.scan(store, store.projects()[0], client)
                with mock.patch.object(automation.mrcreate, 'load_gitlab_mr', side_effect=info):
                    automation.dispatch(store, server, launch, lambda _: client)
                    wait_for(started.exists)
                    runid, proc, tree = launches[0]
                    self.assertTrue(process_group.identifies_worker(proc.pid, runid))
                    inode = tree.stat().st_ino
                    self.assertEqual(len(server.registry.list_runs()), 1)
                    self.assertEqual(git('status', '--porcelain'), before)
                    mr['diff_refs'] = {'base_sha':base,'head_sha':head2,'start_sha':base}
                    automation.scan(store, store.projects()[0], client)
                    def cancel():
                        automation.cancel_superseded(store, server)
                        return any(j['run_id'] == runid and j['status'] == 'superseded' for j in store.jobs())
                    wait_for(cancel)
                    self.assertEqual(process_group.members(proc.pid), [])
                    self.assertEqual(server.registry.read_status(runid)['status'], 'superseded')
                    automation.dispatch(store, server, launch, lambda _: client)
                    self.assertEqual(len(launches), 2)
                    run2, _, tree2 = launches[1]
                    wait_for(lambda: (server.registry.read_status(run2) or {}).get('status') == 'completed')
                    wait_for(lambda: run2 not in server._children)
                    automation.reconcile(store, server.registry)
                    self.assertEqual(next(j for j in store.jobs() if j['run_id'] == run2)['status'], 'completed')
                    self.assertEqual(tree, tree2)
                    self.assertEqual(tree2.stat().st_ino, inode)
                    self.assertEqual((tree2 / 'file.txt').read_text(), 'new head')
                    self.assertEqual(subprocess.check_output(['git','-C',str(tree2),'rev-parse','HEAD'], text=True).strip(), head2)
                    self.assertEqual(git('status', '--porcelain'), before)
                    time.sleep(4.2)
                    self.assertFalse(orphan.exists(), 'old npm child survived worktree switch')
            finally:
                for runid, proc, tree in launches:
                    if process_group.identifies_worker(proc.pid, runid):
                        process_group.kill_and_wait(proc.pid)
                server.server_close()
