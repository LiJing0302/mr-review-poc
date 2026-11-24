import os
import http.client
import json
import threading
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from review4 import automation as a
from review4.registry import RunRegistry

BASE='a'*40
HEAD='b'*40
HEAD2='c'*40

class Client:
    token='token-secret'
    def __init__(self, data): self.data=data
    def list(self, cursor=None, state='all'): return [{'iid':i} for i, mr in self.data.items() if state == 'all' or mr.get('state') == state]
    def detail(self, iid): return self.data[iid].copy()

class AutomationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        env_file=Path(self.tmp.name)/'.env'; env_file.write_text('GITLAB_TOKEN=secret\n')
        env_patch=mock.patch.object(a, 'GITLAB_ENV_FILE', env_file); env_patch.start(); self.addCleanup(env_patch.stop)
        self.repo=Path(self.tmp.name)/'repo'; self.repo.mkdir()
        subprocess.run(['git','init','-q',str(self.repo)],check=True)
        subprocess.run(['git','-C',str(self.repo),'remote','add','origin','https://git.example/g/repo.git'],check=True)
        self.store=a.Store(Path(self.tmp.name)/'runs')
        self.pid=self.store.save_project({'url':'https://git.example/g/repo','repo':str(self.repo),'token_env':'GITLAB_TOKEN','provider':'p','model':'m','debounce_sec':0})
        self.mr={'iid':1,'state':'opened','title':'test','description':'d','target_branch':'main','diff_refs':{'base_sha':BASE,'head_sha':HEAD,'start_sha':BASE}}
        self.client=Client({1:self.mr})
    def project(self): return self.store.projects()[0]
    def scan(self): a.scan(self.store,self.project(),self.client)
    def test_new_project_defaults_to_no_debounce(self):
        pid = self.store.save_project({'url':'https://git.example/g/another',
                                       'token_env':'GITLAB_TOKEN','provider':'p','model':'m'})
        project = next(p for p in self.store.projects() if p['id'] == pid)
        self.assertEqual(project['debounce_sec'], 0)
    def test_deduplicate_and_supersede(self):
        self.scan(); self.scan(); self.assertEqual(len(self.store.jobs()),1)
        self.mr['title']='new title'; self.scan(); self.assertEqual(len(self.store.jobs()),1)
        self.mr['diff_refs']={**self.mr['diff_refs'],'head_sha':HEAD2}; self.scan()
        jobs=self.store.jobs(); self.assertEqual([j['status'] for j in jobs],['debouncing','superseded'])
        self.mr['state']='closed'; self.scan(); self.assertEqual(self.store.jobs()[0]['status'],'cancelled')
    def test_incomplete_refs_revisited(self):
        self.mr['diff_refs']=None; self.scan(); self.assertEqual(self.store.jobs()[0]['status'],'waiting_snapshot')
        self.mr['diff_refs']={'base_sha':BASE,'head_sha':HEAD,'start_sha':BASE}
        self.scan(); self.assertEqual(self.store.jobs()[0]['status'],'debouncing')
    def test_new_push_stops_old_run_while_diff_refs_are_stale(self):
        self.scan()
        reg=RunRegistry(Path(self.tmp.name)/'runs')
        reg.create_run('old', status='running')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET status='running',run_id='old',process_group=123")
        self.mr['sha']=HEAD2
        self.scan()
        self.assertEqual(self.store.jobs()[0]['status'], 'waiting_snapshot')
        class Server:
            registry=reg
            _children={}
        with mock.patch.object(a.process_group, 'members', return_value=[123]), \
             mock.patch.object(a.process_group, 'identifies_worker', return_value=True), \
             mock.patch.object(a.process_group, 'kill_and_wait', return_value=True):
            a.cancel_superseded(self.store, Server())
        self.assertEqual(next(j for j in self.store.jobs() if j['run_id']=='old')['status'], 'superseded')
        self.assertEqual(reg.read_status('old')['status'], 'superseded')
        self.mr['diff_refs']={**self.mr['diff_refs'],'head_sha':HEAD2}
        self.scan()
        self.assertEqual(self.store.jobs()[0]['head_sha'], HEAD2)
        self.assertEqual(self.store.jobs()[0]['status'], 'debouncing')
    def test_full_scan_fetches_only_open_mrs_and_reconciles_closed(self):
        self.scan()
        self.mr['state']='closed'
        self.client.data[2]={**self.mr,'iid':2,'state':'closed'}
        with self.store.connect() as db:
            db.execute('UPDATE projects SET last_full=NULL WHERE id=?',(self.pid,))
        with mock.patch.object(self.client,'detail',wraps=self.client.detail) as detail:
            self.scan()
            self.assertEqual([c.args[0] for c in detail.call_args_list],[1])
        self.assertEqual(self.store.jobs()[0]['status'],'cancelled')

    def test_cursor_not_advanced_on_error(self):
        class Bad(Client):
            def detail(self,iid): raise a.GitLabError('temporary')
        with self.assertRaises(a.GitLabError): a.scan(self.store,self.project(),Bad({1:self.mr}))
        self.assertIsNone(self.project()['cursor'])
    def test_automatic_comment_is_claimed_and_published_once(self):
        reg = RunRegistry(Path(self.tmp.name) / 'runs')
        reg.create_run('auto-comment', status='completed')
        preview = {'available': True, 'digest': 'digest-1'}
        with mock.patch('review4.gitlab_comments.preview', return_value=preview) as preview_mock, \
             mock.patch('review4.gitlab_comments.publish', return_value={'state': 'sent'}) as publish_mock:
            self.assertEqual(a.publish_automatic_comment(self.store, reg, 'auto-comment'), {'state': 'sent'})
            self.assertIsNone(a.publish_automatic_comment(self.store, reg, 'auto-comment'))
        preview_mock.assert_called_once_with(self.store, reg, 'auto-comment')
        publish_mock.assert_called_once_with(self.store, reg, 'auto-comment', 'digest-1')
        with self.store.connect() as db:
            row = db.execute('SELECT state FROM gitlab_comment_attempts WHERE run_id=?', ('auto-comment',)).fetchone()
        self.assertEqual(row['state'], 'sent')

    def test_dispatch_pins_and_reconciles(self):
        self.scan(); reg=RunRegistry(Path(self.tmp.name)/'runs')
        class Server: registry=reg
        info={'url':'https://git.example/g/repo/-/merge_requests/1','base_sha':BASE,'head_sha':HEAD,'description':'d','title':'test'}
        def launch(server,**kw):
            self.assertEqual((kw['base'],kw['head']),(BASE,HEAD)); self.assertFalse(kw['require_approval'])
            reg.create_run('r1'); return {'run_id':'r1'}
        with mock.patch.object(a.mrcreate,'load_gitlab_mr',return_value=info):
            a.dispatch(self.store,Server(),launch,lambda p:self.client)
        self.assertEqual(self.store.jobs()[0]['status'],'running')
        reg.set_status('r1','completed'); a.reconcile(self.store,reg)
        self.assertEqual(self.store.jobs()[0]['status'],'completed')
    def test_manual_rerun_of_merged_mr_survives_scan_and_dispatches(self):
        self.scan()
        self.mr['state']='merged'
        self.scan()
        old=self.store.jobs()[0]
        self.assertEqual(old['status'], 'cancelled')
        self.store.action('jobs', old['id'], 'rerun')
        self.scan()
        job=self.store.jobs()[0]
        self.assertEqual((job['status'], job['manual'], job['base_sha'], job['head_sha']),
                         ('queued', 1, BASE, HEAD))
        reg=RunRegistry(Path(self.tmp.name)/'runs')
        class Server: registry=reg
        info={'url':job['url'], 'base_sha':BASE, 'head_sha':HEAD, 'title':'test', 'description':'d'}
        def launch(server, **kw):
            self.assertEqual((kw['base'], kw['head']), (BASE, HEAD))
            reg.create_run('merged-run')
            return {'run_id':'merged-run'}
        with mock.patch.object(a.mrcreate, 'load_gitlab_mr', return_value=info):
            a.dispatch(self.store, Server(), launch, lambda p:self.client)
        self.assertEqual(self.store.jobs()[0]['status'], 'running')

    def test_merged_rerun_rejects_changed_snapshot(self):
        self.scan()
        self.mr['state']='merged'
        self.scan()
        self.store.action('jobs', self.store.jobs()[0]['id'], 'rerun')
        self.mr['diff_refs']={**self.mr['diff_refs'], 'head_sha':HEAD2}
        launch=mock.Mock()
        a.dispatch(self.store, object(), launch, lambda p:self.client)
        launch.assert_not_called()
        self.assertEqual(self.store.jobs()[0]['status'], 'superseded')

    def test_rerun_of_closed_mr_is_rejected(self):
        self.scan()
        self.mr['state']='closed'
        self.scan()
        with self.assertRaisesRegex(ValueError, 'MR 未打开、未合并或快照未就绪'):
            self.store.action('jobs', self.store.jobs()[0]['id'], 'rerun')

    def test_pool_slots_parallel_reviews_and_same_mr_exclusion(self):
        for iid in (1, 2, 3):
            self.client.data[iid] = {**self.mr, 'iid': iid}
        self.scan()
        reg = RunRegistry(Path(self.tmp.name) / 'runs')
        class Server: registry = reg
        launched = []
        def launch(server, **kw):
            run_id = 'parallel' + str(len(launched) + 1)
            launched.append((run_id, kw['worktree_parent'], kw['slot_kind']))
            reg.create_run(run_id, status='running')
            return {'run_id': run_id}
        info = {'base_sha': BASE, 'head_sha': HEAD}
        with mock.patch.object(a.mrcreate, 'load_gitlab_mr', return_value=info):
            # Evidence stage cap is the pool size (10), so all three
            # launch at once, each in its own resident slot.
            for _ in range(4):
                a.dispatch(self.store, Server(), launch, lambda _: self.client)
            self.assertEqual(len(launched), 3)
            parents = [x[1] for x in launched]
            self.assertEqual(len(set(parents)), 3)
            self.assertEqual([x[2] for x in launched], ['resident'] * 3)
            self.assertEqual([p.name for p in parents],
                             ['resident-0', 'resident-1', 'resident-2'])
            # Slots are recorded on the job rows.
            slots = {j['slot'] for j in self.store.jobs() if j['slot']}
            self.assertEqual(slots, {str(p) for p in parents})
            reg.set_status(launched[0][0], 'completed')
            a.reconcile(self.store, reg)
            a.dispatch(self.store, Server(), launch, lambda _: self.client)
            self.assertEqual(len(launched), 3)

    def test_pool_exhaustion_queues_until_slot_frees(self):
        for iid in (1, 2, 3):
            self.client.data[iid] = {**self.mr, 'iid': iid}
        self.scan()
        reg = RunRegistry(Path(self.tmp.name) / 'runs')
        class Server: registry = reg
        launched = []
        def launch(server, **kw):
            run_id = 'pool' + str(len(launched) + 1)
            launched.append((run_id, kw['worktree_parent'].name, kw['slot_kind']))
            reg.create_run(run_id, status='running')
            return {'run_id': run_id}
        info = {'base_sha': BASE, 'head_sha': HEAD}
        env = {'REVIEW4_POOL_RESIDENT': '1', 'REVIEW4_POOL_TEMP': '1'}
        with mock.patch.dict(os.environ, env), \
             mock.patch.object(a.mrcreate, 'load_gitlab_mr', return_value=info):
            for _ in range(3):
                a.dispatch(self.store, Server(), launch, lambda _: self.client)
            # One resident + one temp slot: the third MR waits.
            self.assertEqual([(x[1], x[2]) for x in launched],
                             [('resident-0', 'resident'), ('temp-0', 'temp')])
            reg.set_status(launched[0][0], 'completed')
            a.reconcile(self.store, reg)
            a.dispatch(self.store, Server(), launch, lambda _: self.client)
            self.assertEqual(len(launched), 3)
            self.assertEqual(launched[2][1], 'resident-0')

    def test_same_mr_and_unknown_occupy_slots_without_blocking_other_mrs(self):
        self.client.data[2] = {**self.mr, 'iid': 2}
        self.scan()
        with self.store.connect() as db:
            first = db.execute('SELECT * FROM jobs WHERE iid=1').fetchone()
            db.execute("UPDATE jobs SET status='unknown',run_id='old' WHERE id=?", (first['id'],))
            db.execute("INSERT INTO jobs(project_id,iid,base_sha,head_sha,status,ready_at,created_at,updated_at) VALUES (?,1,?,?,'queued',0,0,0)", (self.pid, BASE, HEAD))
        launches = []
        def launch(server, **kw):
            launches.append(kw['worktree_parent'])
            return {'run_id': 'new'}
        class Server: pass
        with mock.patch.object(a.mrcreate, 'load_gitlab_mr', return_value={'base_sha':BASE, 'head_sha':HEAD}):
            a.dispatch(self.store, Server(), launch, lambda _: self.client)
            a.dispatch(self.store, Server(), launch, lambda _: self.client)
        self.assertEqual(len(launches), 1)
        self.assertEqual(launches[0].name, 'resident-0')
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE iid=1 AND status='queued'").fetchone()[0], 1)

    def test_build_carryover_from_previous_run(self):
        reg = RunRegistry(Path(self.tmp.name) / 'runs')
        reg.create_run('prev1', {'base_sha': BASE, 'head_sha': HEAD}, status='completed')
        review = {'verdicts': [
            {'verdict': 'risk', 'issue': '问题一', 'reason': '原因一',
             'hunk_ref': {'file': 'a.ts', 'hunk': 1}},
            {'verdict': 'undetermined', 'undetermined_kind': 'model',
             'issue': '问题二', 'reason': '原因二', 'missing': '缺',
             'hunk_ref': {'file': 'b.ts', 'hunk': 2}},
            {'verdict': 'undetermined', 'undetermined_kind': 'not_executed',
             'issue': '问题三', 'reason': '原因三',
             'hunk_ref': {'file': 'c.ts', 'hunk': 3}},
        ]}
        (reg.run_dir('prev1') / 'review.json').write_text(json.dumps(review))
        with self.store.connect() as db:
            db.execute("INSERT INTO jobs(project_id,iid,base_sha,head_sha,status,ready_at,created_at,updated_at,run_id) VALUES (?,1,?,?,'completed',0,0,0,'prev1')", (self.pid, BASE, HEAD))
            db.execute("INSERT INTO jobs(project_id,iid,base_sha,head_sha,status,ready_at,created_at,updated_at) VALUES (?,1,?,?,'queued',0,0,0)", (self.pid, BASE, HEAD))
            job2 = db.execute("SELECT id FROM jobs ORDER BY id DESC LIMIT 1").fetchone()
        items = a.build_carryover(self.store, reg, self.pid, 1, exclude_job_id=job2['id'])
        self.assertEqual([i['issue'] for i in items], ['问题一', '问题二'])
        self.assertEqual(items[0]['prev_verdict'], 'risk')
        self.assertEqual(items[1]['prev_verdict'], 'undetermined')

    def test_changed_snapshot_not_launched(self):
        self.scan(); self.mr['diff_refs']={**self.mr['diff_refs'],'head_sha':HEAD2}
        launch=mock.Mock(); a.dispatch(self.store,object(),launch,lambda p:self.client)
        launch.assert_not_called(); self.assertEqual(self.store.jobs()[0]['head_sha'],HEAD2)
    def test_recovery_is_unknown_not_automatically_retried(self):
        self.scan()
        with self.store.connect() as db: db.execute("UPDATE jobs SET status='preparing'")
        a.recover(self.store,RunRegistry(Path(self.tmp.name)/'runs'))
        self.assertEqual(self.store.jobs()[0]['status'],'unknown')
        launch=mock.Mock(); a.dispatch(self.store,object(),launch,lambda p:self.client); launch.assert_not_called()

    def test_recovered_worker_is_stopped_when_new_push_arrives(self):
        self.scan()
        reg=RunRegistry(Path(self.tmp.name)/'runs')
        reg.create_run('recovered', status='running')
        ready=Path(self.tmp.name)/'ready'
        script=Path(self.tmp.name)/'waiting.py'
        script.write_text('from pathlib import Path\nimport sys,time\nPath(sys.argv[1]).write_text("ready")\ntime.sleep(60)\n')
        proc=subprocess.Popen([sys.executable, '-m', 'review4.worker', '--run-id', 'recovered',
                               '--runs-dir', str(self.store.path.parent), '--',
                               sys.executable, str(script), str(ready)],
                              start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline=time.monotonic()+10
            while not ready.exists() and time.monotonic()<deadline: time.sleep(.05)
            self.assertTrue(ready.exists())
            with self.store.connect() as db:
                db.execute("UPDATE jobs SET status='running',run_id='recovered',process_group=?",(proc.pid,))
            a.recover(self.store,reg)
            self.assertEqual(self.store.jobs()[0]['status'], 'running')
            self.mr['diff_refs']={**self.mr['diff_refs'], 'head_sha':HEAD2}
            self.scan()
            class RecoveredServer:
                registry=reg
                _children={}
            a.cancel_superseded(self.store,RecoveredServer())
            self.assertEqual(next(j for j in self.store.jobs() if j['run_id']=='recovered')['status'], 'superseded')
            self.assertEqual(a.process_group.members(proc.pid), [])
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                a.process_group.kill_and_wait(proc.pid)
                proc.wait(timeout=5)

    def test_interrupted_cancellation_finishes_even_after_mr_closed(self):
        self.scan()
        reg=RunRegistry(Path(self.tmp.name)/'runs')
        reg.create_run('old',status='running')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET status='cancelling',run_id='old',process_group=123")
            db.execute("UPDATE observations SET state='closed'")
        class Server:
            registry=reg
            _children={}
        with mock.patch.object(a.process_group,'members',return_value=[]):
            a.recover(self.store,reg)
            a.cancel_superseded(self.store,Server())
        self.assertEqual(self.store.jobs()[0]['status'],'superseded')
        self.assertEqual(reg.read_status('old')['status'],'superseded')

    def test_unknown_worker_cannot_be_retried_while_group_is_alive(self):
        self.scan()
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET status='unknown',run_id='old',process_group=123")
        with mock.patch.object(a.process_group,'members',return_value=[123]):
            with self.assertRaisesRegex(ValueError,'进程组仍在运行'):
                self.store.action('jobs',self.store.jobs()[0]['id'],'retry')

    def test_gitlab_token_uses_env_file_only(self):
        a.GITLAB_ENV_FILE.write_text('GITLAB_TOKEN=file-secret\n')
        with mock.patch.dict(os.environ, {'GITLAB_TOKEN':'process-secret'}):
            self.assertEqual(a.GitLab(self.project()).token, 'file-secret')
            a.GITLAB_ENV_FILE.write_text('')
            with self.assertRaisesRegex(a.GitLabError, 'GITLAB_TOKEN'):
                a.GitLab(self.project())

    def test_gitlab_pagination(self):
        with mock.patch.dict(os.environ, {'GITLAB_TOKEN':'secret'}): client=a.GitLab(self.project())
        with mock.patch.object(client, 'get', side_effect=[([{'iid':1}], {'X-Next-Page':'2'}), ([{'iid':2}], {'X-Next-Page':''})]) as get:
            self.assertEqual([x['iid'] for x in client.list()], [1,2])
            self.assertEqual(get.call_count, 2)

    def test_retry_backoff_and_project_errors(self):
        self.scan()
        with mock.patch.dict(os.environ, {'GITLAB_TOKEN':'secret'}):
            class Bad(Client):
                def detail(self, iid): raise a.GitLabError('temporary')
            a.dispatch(self.store, object(), mock.Mock(), lambda p:Bad({1:self.mr}))
        job=self.store.jobs()[0]
        self.assertEqual(job['status'],'queued')
        self.assertGreater(job['ready_at'],a.now())
        self.assertEqual(job['attempts'],1)

    def test_legacy_target_branch_does_not_filter_mrs(self):
        with self.store.connect() as db:
            db.execute('UPDATE projects SET target_branch=? WHERE id=?', ('other', self.pid))
        self.scan()
        self.assertEqual(self.store.jobs()[0]['status'], 'debouncing')

    def test_workspace_snapshot_matches_fixed_head(self):
        from review4.snapshot import create_snapshot, remove_snapshot
        subprocess.run(['git','-C',str(self.repo),'config','user.email','test@example.com'],check=True)
        subprocess.run(['git','-C',str(self.repo),'config','user.name','test'],check=True)
        (self.repo/'file').write_text('base')
        subprocess.run(['git','-C',str(self.repo),'add','file'],check=True)
        subprocess.run(['git','-C',str(self.repo),'commit','-qm','base'],check=True)
        base=subprocess.check_output(['git','-C',str(self.repo),'rev-parse','HEAD'],text=True).strip()
        (self.repo/'file').write_text('head')
        subprocess.run(['git','-C',str(self.repo),'commit','-qam','head'],check=True)
        head=subprocess.check_output(['git','-C',str(self.repo),'rev-parse','HEAD'],text=True).strip()
        self.mr['diff_refs']={'base_sha':base,'head_sha':head,'start_sha':base}; self.scan()
        info={'url':'https://git.example/g/repo/-/merge_requests/1','base_sha':base,'head_sha':head,'description':'d','title':'test'}
        class Server: pass
        def launch(server, **kw):
            snap=create_snapshot(str(self.repo),base_sha=kw['base'],head_sha=kw['head'],worktree_parent=str(Path(self.tmp.name)/'snapshot'))
            try:
                self.assertEqual(Path(snap.worktree_path,'file').read_text(),'head')
            finally: remove_snapshot(snap)
            return {'run_id':'test'}
        with mock.patch.object(a.mrcreate,'load_gitlab_mr',return_value=info): a.dispatch(self.store,Server(),launch,lambda p:self.client)
        self.assertEqual((self.repo/'file').read_text(),'head')
        self.assertEqual(self.store.jobs()[0]['run_id'],'test')

    def test_jobs_page_groups_all_reviews_by_mr(self):
        self.scan()
        with self.store.connect() as db:
            db.executemany('''INSERT INTO jobs(project_id,iid,base_sha,head_sha,status,ready_at,created_at,updated_at)
                              VALUES (?,1,?,?,'completed',0,0,0)''', [(self.pid, BASE, HEAD)] * 205)
            project = self.project()
            for iid in range(2, 12):
                a.observe(db, project, dict(self.mr, iid=iid), a.now())
        first = self.store.jobs_page(1)
        second = self.store.jobs_page(2)
        self.assertEqual(first['total'], 11)
        self.assertEqual(len(first['groups']), 10)
        self.assertEqual(second['groups'][0]['iid'], 1)
        self.assertEqual(len(second['groups'][0]['jobs']), 206)
        self.assertEqual(self.store.jobs_page(99)['page'], 2)

    def test_jobs_page_sorts_mrs_and_reviews_by_creation_time(self):
        self.scan()
        with self.store.connect() as db:
            db.execute('UPDATE jobs SET created_at=300 WHERE project_id=? AND iid=1', (self.pid,))
            a.observe(db, self.project(), dict(self.mr, iid=2), 200)
            db.execute('''INSERT INTO jobs(project_id,iid,base_sha,head_sha,status,ready_at,created_at,updated_at)
                          VALUES (?,1,?,?,'completed',0,100,0)''', (self.pid, BASE, HEAD))
        groups = self.store.jobs_page(1)['groups']
        self.assertEqual([group['iid'] for group in groups], [1, 2])
        self.assertEqual([job['created_at'] for job in groups[0]['jobs']], [300, 100])

    def test_user_cancel_running_and_queued_reviews(self):
        self.scan()
        reg=RunRegistry(self.store.path.parent)
        reg.create_run('run-cancel', status='running')
        with self.store.connect() as db:
            db.execute("UPDATE jobs SET status='running',run_id='run-cancel',process_group=123")
            db.execute("""INSERT INTO jobs(project_id,iid,base_sha,head_sha,status,ready_at,created_at,updated_at)
                          VALUES (?,1,?,?,'queued',0,0,0)""", (self.pid, BASE, HEAD))
        jobs = self.store.jobs()
        self.store.action('jobs', jobs[0]['id'], 'cancel')
        states = {j['status'] for j in self.store.jobs()}
        self.assertEqual(states, {'cancelling', 'cancelled'})
        class Server: registry=reg; _children={}
        with mock.patch.object(a.process_group, 'members', return_value=[123]), \
             mock.patch.object(a.process_group, 'identifies_worker', return_value=True), \
             mock.patch.object(a.process_group, 'kill_and_wait', return_value=True) as stop:
            a.cancel_superseded(self.store, Server())
        stop.assert_called_once_with(123)
        self.assertTrue(all(j['status']=='cancelled' for j in self.store.jobs()))
        self.assertEqual(reg.read_status('run-cancel')['status'], 'cancelled')
        self.store.action('jobs', jobs[0]['id'], 'rerun')
        self.assertEqual(self.store.jobs()[0]['status'], 'queued')
        with self.assertRaisesRegex(ValueError, '进行中的评审'):
            self.store.action('jobs', jobs[0]['id'], 'rerun')

    def test_user_cancel_stops_real_worker_process_group(self):
        self.scan()
        reg = RunRegistry(self.store.path.parent)
        reg.create_run('manual-stop', status='running')
        ready = Path(self.tmp.name)/'cancel-ready'
        script = Path(self.tmp.name)/'cancel-wait.py'
        script.write_text('from pathlib import Path\nimport sys,time\nPath(sys.argv[1]).write_text("ready")\ntime.sleep(60)\n')
        proc = subprocess.Popen([sys.executable, '-m', 'review4.worker', '--run-id', 'manual-stop',
                                 '--runs-dir', str(self.store.path.parent), '--', sys.executable, str(script), str(ready)],
                                start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline=time.monotonic()+10
            while not ready.exists() and time.monotonic()<deadline: time.sleep(.05)
            self.assertTrue(ready.exists())
            with self.store.connect() as db:
                db.execute("UPDATE jobs SET status='running',run_id='manual-stop',process_group=?", (proc.pid,))
            self.store.action('jobs', self.store.jobs()[0]['id'], 'cancel')
            class Server: registry=reg; _children={}
            a.cancel_superseded(self.store, Server())
            self.assertEqual(self.store.jobs()[0]['status'], 'cancelled')
            self.assertEqual(reg.read_status('manual-stop')['status'], 'cancelled')
            self.assertEqual(a.process_group.members(proc.pid), [])
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                a.process_group.kill_and_wait(proc.pid)
                proc.wait(timeout=5)

    def test_cancel_during_preparation_does_not_start_review(self):
        self.scan()
        job_id = self.store.jobs()[0]['id']
        class CancelDuringLookup(Client):
            def detail(inner, iid):
                self.store.action('jobs', job_id, 'cancel')
                return super(CancelDuringLookup, inner).detail(iid)
        info={'url':'https://git.example/g/repo/-/merge_requests/1','base_sha':BASE,'head_sha':HEAD,'description':'d','title':'test'}
        launcher=mock.Mock()
        class Server: pass
        with mock.patch.object(a.mrcreate,'load_gitlab_mr',return_value=info):
            a.dispatch(self.store,Server(),launcher,lambda p:CancelDuringLookup({1:self.mr}))
        launcher.assert_not_called()
        self.assertEqual(self.store.jobs()[0]['status'], 'cancelled')

    def test_cancel_during_launch_preserves_stop_request(self):
        self.scan()
        job_id = self.store.jobs()[0]['id']
        info={'url':'https://git.example/g/repo/-/merge_requests/1','base_sha':BASE,'head_sha':HEAD,'description':'d','title':'test'}
        def launch(server, **kw):
            self.store.action('jobs', job_id, 'cancel')
            return {'run_id':'run-cancel', 'process_group':123}
        class Server: pass
        with mock.patch.object(a.mrcreate,'load_gitlab_mr',return_value=info):
            a.dispatch(self.store,Server(),launch,lambda p:self.client)
        job = self.store.jobs()[0]
        self.assertEqual(job['status'], 'cancelling')
        self.assertEqual(job['error'], a.USER_CANCEL_REQUEST)
        self.assertEqual(job['run_id'], 'run-cancel')

    def test_dashboard_api_create_pause_and_scan(self):
        from review4.serve import create_server
        self.scan()
        reg=RunRegistry(self.store.path.parent)
        reg.create_run('reviewed')
        (reg.run_dir('reviewed')/'review.json').write_text(json.dumps({'verdicts': [
            {'verdict':'risk'}, {'verdict':'not_risk'}, {'verdict':'undetermined'}]}))
        server=create_server(0, runs_dir=self.store.path.parent)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            def request(method,path,data=None):
                con=http.client.HTTPConnection('127.0.0.1',server.server_address[1],timeout=5)
                con.request(method,path,body=json.dumps(data) if data is not None else None,headers={'Content-Type':'application/json'})
                r=con.getresponse(); value=json.loads(r.read()); status=r.status; con.close(); return status,value
            status,value=request('GET','/api/automation'); self.assertEqual(status,200)
            status, page = request('GET','/api/automation/jobs?page=1')
            self.assertEqual(status, 200)
            self.assertEqual(page['total'], 1)
            self.assertEqual(page['groups'][0]['jobs'][0]['iid'], 1)
            self.assertEqual(request('GET','/api/automation/jobs?page=0')[0], 400)
            status, mr = request('GET','/api/automation/mrs/1')
            self.assertEqual(status, 200)
            self.assertEqual(mr['iid'], 1)
            self.assertEqual(len(mr['jobs']), 1)
            self.assertEqual(request('GET','/api/automation/mrs/9999')[0], 404)
            self.assertEqual(value['projects'][0]['id'],self.pid)
            created = {'url':'https://git.example/g/managed', 'repo':'/tmp/ignored',
                       'target_branch':'ignored', 'token_env':'OTHER_TOKEN', 'provider':'p', 'model':'m'}
            status, result = request('POST','/api/automation/projects',created)
            self.assertEqual(status, 400)
            self.assertIn('仅支持一个项目', result['error'])
            existing = self.project()
            status, _ = request('PUT',f'/api/automation/projects/{self.pid}',dict(existing, repo='/tmp/ignored', target_branch='ignored', token_env='OTHER_TOKEN'))
            self.assertEqual(status, 200)
            self.assertEqual(self.project()['repo'], str(self.repo))
            self.assertEqual(self.project()['target_branch'], '')
            self.assertEqual(self.project()['token_env'], 'GITLAB_TOKEN')
            self.assertEqual(value['jobs'][0]['url'], 'https://git.example/g/repo/-/merge_requests/1')
            self.assertIsNone(value['jobs'][0]['review_counts'])
            with self.store.connect() as db:
                db.execute("UPDATE jobs SET run_id='reviewed'")
            _,value=request('GET','/api/automation')
            self.assertEqual(value['project_run_ids'][str(self.pid)], ['reviewed'])
            self.assertEqual(value['jobs'][0]['review_counts'],
                             {'risk':1, 'not_risk':1, 'undetermined':1, 'total':3})
            self.assertFalse(value['health']['online'])
            self.assertEqual(request('POST',f'/api/automation/projects/{self.pid}/pause',{})[0],200)
            self.assertFalse(self.project()['enabled'])
            self.assertEqual(request('POST',f'/api/automation/projects/{self.pid}/resume',{})[0],200)
            self.assertTrue(self.project()['enabled'])
            self.assertEqual(request('POST',f'/api/automation/projects/{self.pid}/scan',{})[0],200)
        finally:
            server.shutdown(); server.server_close(); thread.join(5)

    def test_env_file_loads_quoted_values_and_preserves_process_environment(self):
        env_file=Path(self.tmp.name)/'secrets.env'
        env_file.write_text("# comment\nexport GITLAB_TOKEN='secret # value'\nHAIER_MODEL_API_KEY=from-file\nEMPTY=\n")
        with mock.patch.dict(os.environ, {'HAIER_MODEL_API_KEY':'from-process'}, clear=True):
            a.load_env_file(env_file)
            self.assertEqual(os.environ['GITLAB_TOKEN'], 'secret # value')
            self.assertEqual(os.environ['HAIER_MODEL_API_KEY'], 'from-process')
            self.assertEqual(os.environ['EMPTY'], '')

    def test_env_file_does_not_execute_shell_and_fails_atomically(self):
        env_file=Path(self.tmp.name)/'secrets.env'
        env_file.write_text("GITLAB_TOKEN='$(touch /tmp/review4-should-not-exist)'\nBROKEN='missing\n")
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, '第 2 行'):
                a.load_env_file(env_file)
            self.assertNotIn('GITLAB_TOKEN', os.environ)
            env_file.write_text("GITLAB_TOKEN='$(touch /tmp/review4-should-not-exist)'\n")
            a.load_env_file(env_file)
            self.assertEqual(os.environ['GITLAB_TOKEN'], '$(touch /tmp/review4-should-not-exist)')

    def test_missing_explicit_env_file_fails(self):
        with self.assertRaisesRegex(ValueError, '不存在'):
            a.load_env_file(Path(self.tmp.name)/'missing.env', required=True)
        a.load_env_file(Path(self.tmp.name)/'missing.env')

    def test_dashboard_loads_env_file_and_reports_model_key(self):
        from review4 import serve
        env_file=Path(self.tmp.name)/'dashboard.env'
        env_file.write_text("HAIER_MODEL_API_KEY='test-key-value'\n")
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(serve.DashboardServer, 'serve_forever', side_effect=KeyboardInterrupt):
            self.assertEqual(serve.main(['--port','0','--runs-dir',str(self.store.path.parent), '--env-file',str(env_file)]),0)
            store=serve.custom_mod.CustomModelStore(self.store.path.parent)
            info=store.public_provider_info('haier-internal', serve.custom_mod.load_base_config())
            self.assertTrue(info['key_configured'])
            self.assertNotIn('test-key-value', json.dumps(info))

    def test_create_managed_project_without_local_repo(self):
        pid=self.store.save_project({'url':'https://git.example/g/new','token_env':'GITLAB_TOKEN','provider':'p','model':'m'})
        project=next(x for x in self.store.projects() if x['id']==pid)
        self.assertTrue(project['managed'])
        self.assertIn('/config/gitlab-repositories/',project['repo'])
        self.assertFalse(Path(project['repo']).exists())
        self.store.save_project(project,pid)

    def test_clone_managed_repo_uses_credentials_only_in_environment(self):
        project={'managed':1,'repo':str(Path(self.tmp.name)/'managed'/'repo'),'url':'https://git.example/g/new'}
        real_run=subprocess.run
        def fake_run(args, **kwargs):
            self.assertNotIn('secret-token', str(args))
            self.assertIn('--branch', args)
            self.assertEqual(args[args.index('--branch') + 1], 'master')
            self.assertNotIn('--no-checkout', args)
            self.assertEqual(args[-2], project['url'] + '.git')
            self.assertEqual(kwargs['env']['GIT_CONFIG_KEY_0'], 'http.' + args[-2] + '.extraheader')
            self.assertIn('GIT_CONFIG_VALUE_0', kwargs['env'])
            target=Path(args[-1]); target.mkdir()
            real_run(['git','init','-q',str(target)],check=True)
            real_run(['git','-C',str(target),'remote','add','origin',project['url']],check=True)
            return subprocess.CompletedProcess(args,0)
        with mock.patch.object(a.subprocess,'run',side_effect=fake_run):
            # Validation itself uses subprocess; substitute only the clone call.
            with mock.patch.object(a.mrcreate,'validate_gitlab_origin'):
                a.ensure_managed_repository(project,'secret-token')
        self.assertTrue(Path(project['repo']).is_dir())
        config=Path(project['repo'],'.git','config').read_text()
        self.assertNotIn('secret-token',config)

    def test_migrate_empty_no_checkout_repository(self):
        source=Path(self.tmp.name)/'source'; source.mkdir()
        def git(*args): return subprocess.run(['git',*map(str,args)],check=True,capture_output=True,text=True)
        git('init','-b','master',source)
        git('-C',source,'config','user.name','Test'); git('-C',source,'config','user.email','test@example.com')
        (source/'tracked.txt').write_text('master content')
        git('-C',source,'add','tracked.txt'); git('-C',source,'commit','-m','initial')
        dest=Path(self.tmp.name)/'managed-old'
        git('clone','--no-checkout',source,dest)
        git('-C',dest,'remote','set-url','origin','https://git.example/g/old.git')
        project={'managed':1,'repo':str(dest),'url':'https://git.example/g/old'}
        a.ensure_managed_repository(project,'secret')
        self.assertEqual((dest/'tracked.txt').read_text(),'master content')
        self.assertEqual(git('-C',dest,'status','--porcelain').stdout,'')
        (dest/'tracked.txt').write_text('local changes')
        a.ensure_managed_repository(project,'secret')
        self.assertEqual((dest/'tracked.txt').read_text(),'local changes')

    def test_non_master_managed_repository_is_not_switched(self):
        project={'managed':1,'repo':str(self.repo),'url':'https://git.example/g/repo'}
        subprocess.run(['git','-C',str(self.repo),'symbolic-ref','HEAD','refs/heads/other'],check=True)
        with self.assertRaisesRegex(a.GitLabError, 'master'):
            a.ensure_managed_repository(project,'secret')

    def test_failed_clone_does_not_leave_repository(self):
        project={'managed':1,'repo':str(Path(self.tmp.name)/'managed'/'repo'),'url':'https://git.example/g/new'}
        with mock.patch.object(a.subprocess,'run',return_value=subprocess.CompletedProcess([],1)):
            with self.assertRaises(a.GitLabError): a.ensure_managed_repository(project,'secret')
        self.assertFalse(Path(project['repo']).exists())
        self.assertEqual(list(Path(project['repo']).parent.iterdir()),[])

    def test_no_token_in_database(self):
        with mock.patch.dict(os.environ,{'GITLAB_TOKEN':'super-secret-value'}): a.GitLab(self.project())
        self.assertNotIn(b'super-secret-value', self.store.path.read_bytes())
    def test_invalid_credentials_pause(self):
        a.record_scan_error(self.store,self.project(),a.GitLabError('GitLab HTTP 401',True),a.now())
        self.assertFalse(self.project()['enabled'])

if __name__=='__main__': unittest.main()
