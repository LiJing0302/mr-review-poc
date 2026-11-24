"""Persistent, single-host GitLab MR polling and review orchestration."""
from __future__ import annotations

import argparse
import base64
import hashlib
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shlex
import random
import sqlite3
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import mrcreate
from .registry import default_runs_root
from . import pool, process_group

ACTIVE = ('debouncing', 'waiting_snapshot', 'queued', 'preparing', 'running')
# Workers launched at once = worktree pool size (evidence stage cap).
# The model stage has its own, smaller semaphore inside the runner
# (review4.pool.acquire_model_slot), so this is no longer a whole-job
# concurrency limit.
MAX_CONCURRENT_WORKERS = pool.total_slots()
USER_CANCEL_REQUEST = '用户请求中断评审'


def now():
    return time.time()


def database_path(runs_root=None):
    return Path(runs_root or default_runs_root()) / 'automation.sqlite3'


class Store:
    def __init__(self, runs_root=None):
        self.path = database_path(runs_root)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS gitlab_comments (run_id TEXT PRIMARY KEY, state TEXT NOT NULL, note_id INTEGER, url TEXT, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS gitlab_inline_comments (run_id TEXT NOT NULL, verdict_key TEXT NOT NULL, file TEXT, line INTEGER, line_kind TEXT, state TEXT NOT NULL, discussion_id TEXT, updated_at REAL NOT NULL, PRIMARY KEY(run_id, verdict_key));
            CREATE TABLE IF NOT EXISTS gitlab_comment_attempts (run_id TEXT PRIMARY KEY, state TEXT NOT NULL, error TEXT, updated_at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS gitlab_discussion_cleanup (run_id TEXT NOT NULL, prev_run_id TEXT NOT NULL, verdict_key TEXT NOT NULL, discussion_id TEXT, action TEXT NOT NULL, state TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY(run_id, verdict_key));
            CREATE TABLE IF NOT EXISTS projects (
              id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE, repo TEXT NOT NULL,
              token_env TEXT NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
              interval_sec INTEGER NOT NULL DEFAULT 60, debounce_sec INTEGER NOT NULL DEFAULT 0,
              enabled INTEGER NOT NULL DEFAULT 1, target_branch TEXT NOT NULL DEFAULT '',
              include_draft INTEGER NOT NULL DEFAULT 0, cursor TEXT, last_success REAL,
              last_full REAL, next_poll REAL NOT NULL DEFAULT 0, error TEXT, failures INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS observations (
              project_id INTEGER NOT NULL, iid INTEGER NOT NULL, url TEXT NOT NULL,
              title TEXT NOT NULL, description TEXT NOT NULL, state TEXT NOT NULL,
              base_sha TEXT, head_sha TEXT, start_sha TEXT, updated_at TEXT,
              PRIMARY KEY(project_id, iid)
            );
            CREATE TABLE IF NOT EXISTS jobs (
              id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, iid INTEGER NOT NULL,
              base_sha TEXT, head_sha TEXT, start_sha TEXT, status TEXT NOT NULL,
              ready_at REAL NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
              run_id TEXT, error TEXT, attempts INTEGER NOT NULL DEFAULT 0,
              manual INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS jobs_mr ON jobs(project_id, iid, status);
            CREATE TABLE IF NOT EXISTS observed_pushes (
              project_id INTEGER NOT NULL, iid INTEGER NOT NULL, sha TEXT,
              PRIMARY KEY(project_id, iid)
            );
            CREATE TABLE IF NOT EXISTS attempts (
              id INTEGER PRIMARY KEY, job_id INTEGER NOT NULL, started_at REAL NOT NULL,
              ended_at REAL, run_id TEXT, status TEXT NOT NULL, error TEXT
            );
            ''')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if 'managed' not in {r['name'] for r in db.execute('PRAGMA table_info(projects)')}:
                db.execute('ALTER TABLE projects ADD COLUMN managed INTEGER NOT NULL DEFAULT 0')
            if 'process_group' not in {r['name'] for r in db.execute('PRAGMA table_info(jobs)')}:
                db.execute('ALTER TABLE jobs ADD COLUMN process_group INTEGER')
            if 'slot' not in {r['name'] for r in db.execute('PRAGMA table_info(jobs)')}:
                db.execute('ALTER TABLE jobs ADD COLUMN slot TEXT')
        try: os.chmod(self.path, 0o600)
        except OSError: pass

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA busy_timeout=15000')
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def heartbeat(self):
        with self.connect() as db:
            db.execute("INSERT INTO meta(key,value) VALUES('heartbeat',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(now()),))

    def health(self):
        with self.connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key='heartbeat'").fetchone()
            heartbeat = float(row[0]) if row else None
            return {"heartbeat": heartbeat, "online": bool(heartbeat and now()-heartbeat < 180)}

    def projects(self):
        with self.connect() as db:
            projects = [dict(x) for x in db.execute('SELECT * FROM projects ORDER BY id')]
            for project in projects:
                project['repo_ready'] = Path(project['repo']).is_dir()
            return projects

    def save_project(self, data, project_id=None, *, single_project=False):
        fields = ('url', 'repo', 'token_env', 'provider', 'model', 'interval_sec',
                  'debounce_sec', 'target_branch', 'include_draft', 'enabled')
        defaults = dict(interval_sec=60, debounce_sec=0, target_branch='', include_draft=False, enabled=True)
        values = {k: data.get(k, defaults.get(k, '' if k == 'repo' else None)) for k in fields}
        for k in ('url', 'repo', 'token_env', 'provider', 'model', 'target_branch'):
            if not isinstance(values[k], str): raise ValueError(f'{k} 必须是文本')
            values[k] = values[k].strip()
        parts = urllib.parse.urlsplit(values['url'])
        if parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
            raise ValueError('项目地址必须是无凭据和参数的 HTTPS GitLab 项目地址')
        values['url'] = values['url'].rstrip('/')
        mrcreate.parse_gitlab_mr(values['url'] + '/-/merge_requests/1')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', values['token_env']): raise ValueError('Token 环境变量名无效')
        if not values['provider'] or not values['model']: raise ValueError('模型不能为空')
        managed = not values['repo']
        if managed:
            digest = hashlib.sha256(values['url'].encode('utf-8')).hexdigest()[:20]
            values['repo'] = str(Path(__file__).resolve().parent.parent / 'config' / 'gitlab-repositories' / digest)
        elif not project_id or Path(values['repo']).exists():
            mrcreate.validate_gitlab_origin(values['repo'], values['url'] + '/-/merge_requests/1')
        for k, lo in (('interval_sec', 10), ('debounce_sec', 0)):
            try: values[k] = int(values[k])
            except (ValueError, TypeError): raise ValueError(f'{k} 必须是数字') from None
            if not lo <= values[k] <= 86400: raise ValueError(f'{k} 超出允许范围')
        for k in ('enabled', 'include_draft'):
            if not isinstance(values[k], (bool, int)) or values[k] not in (0, 1): raise ValueError(f'{k} 必须是布尔值')
            values[k] = int(values[k])
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            try:
                if single_project and not project_id and db.execute('SELECT 1 FROM projects LIMIT 1').fetchone():
                    raise ValueError('已配置项目，此工作台仅支持一个项目')
                if project_id:
                    old = db.execute('SELECT url,repo,managed FROM projects WHERE id=?', (project_id,)).fetchone()
                    if not old: raise ValueError('项目不存在')
                    if old['url'] != values['url'] or old['repo'] != values['repo'] or (not Path(values['repo']).exists() and not old['managed']):
                        raise ValueError('不能修改已有项目的地址或仓库，请新建项目')
                    db.execute('UPDATE projects SET '+','.join(k+'=?' for k in fields)+',next_poll=0,error=NULL,failures=0 WHERE id=?', (*values.values(), project_id))
                else:
                    cur = db.execute('INSERT INTO projects ('+','.join(fields)+',managed) VALUES ('+','.join('?' for _ in fields)+',?)', (*values.values(), int(managed)))
                    project_id = cur.lastrowid
            except sqlite3.IntegrityError: raise ValueError('该项目已存在') from None
        return project_id

    def jobs(self):
        with self.connect() as db:
            rows = db.execute('''SELECT j.*, o.title,o.url,o.state AS mr_state,o.head_sha AS latest_head,
                    o.base_sha AS latest_base,p.url AS project_url FROM jobs j
                    JOIN observations o ON o.project_id=j.project_id AND o.iid=j.iid
                    JOIN projects p ON p.id=j.project_id WHERE j.id IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY project_id ORDER BY id DESC) AS n FROM jobs) WHERE n<=200) OR j.status IN ('preparing','running','cancelling') ORDER BY j.id DESC''')
            return [dict(x) for x in rows]

    def jobs_page(self, page, page_size=10):
        with self.connect() as db:
            project = db.execute('SELECT id FROM projects ORDER BY id LIMIT 1').fetchone()
            if project is None:
                return {'groups': [], 'total': 0, 'page': 1, 'page_size': page_size}
            project_id = project['id']
            total = db.execute('''SELECT COUNT(DISTINCT j.iid) FROM jobs j JOIN observations o
                                  ON o.project_id=j.project_id AND o.iid=j.iid
                                  WHERE j.project_id=?''', (project_id,)).fetchone()[0]
            page = min(page, max(1, (total + page_size - 1) // page_size))
            selected = db.execute('''SELECT j.iid, MAX(j.created_at) AS latest_time, MAX(j.id) AS latest_id FROM jobs j
                JOIN observations o ON o.project_id=j.project_id AND o.iid=j.iid
                WHERE j.project_id=? GROUP BY j.iid ORDER BY latest_time DESC, latest_id DESC LIMIT ? OFFSET ?''',
                (project_id, page_size, (page-1)*page_size)).fetchall()
            groups = []
            for item in selected:
                rows = db.execute('''SELECT j.*, o.title,o.url,o.state AS mr_state,o.head_sha AS latest_head,
                    o.base_sha AS latest_base,p.url AS project_url FROM jobs j
                    JOIN observations o ON o.project_id=j.project_id AND o.iid=j.iid
                    JOIN projects p ON p.id=j.project_id WHERE j.project_id=? AND j.iid=?
                    ORDER BY j.created_at DESC, j.id DESC''', (project_id, item['iid']))
                groups.append({'iid': item['iid'], 'jobs': [dict(row) for row in rows]})
            return {'groups': groups, 'total': total, 'page': page, 'page_size': page_size}

    def mr_jobs(self, iid):
        with self.connect() as db:
            rows = db.execute('''SELECT j.*, o.title,o.url,o.state AS mr_state,o.head_sha AS latest_head,
                    o.base_sha AS latest_base,p.url AS project_url FROM jobs j
                    JOIN observations o ON o.project_id=j.project_id AND o.iid=j.iid
                    JOIN projects p ON p.id=j.project_id
                    WHERE j.project_id=(SELECT MIN(id) FROM projects) AND j.iid=?
                    ORDER BY j.created_at DESC,j.id DESC''', (iid,))
            return [dict(row) for row in rows]

    def project_run_ids(self):
        with self.connect() as db:
            rows = db.execute('SELECT project_id, run_id FROM jobs WHERE run_id IS NOT NULL')
            result = {}
            for row in rows:
                result.setdefault(row['project_id'], []).append(row['run_id'])
            return result

    def action(self, kind, ident, action):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if kind == 'projects':
                if action not in ('pause', 'resume', 'scan'): raise ValueError('未知操作')
                if action == 'scan': cur = db.execute('UPDATE projects SET next_poll=0 WHERE id=?', (ident,))
                else: cur = db.execute('UPDATE projects SET enabled=?,next_poll=0,error=NULL,failures=0 WHERE id=?', (action == 'resume', ident))
            elif kind == 'jobs' and action == 'cancel':
                job = db.execute('SELECT project_id,iid FROM jobs WHERE id=?', (ident,)).fetchone()
                if not job: raise ValueError('任务不存在')
                active = db.execute("""SELECT status FROM jobs WHERE project_id=? AND iid=? AND status IN
                    ('waiting_snapshot','debouncing','queued','preparing','running','cancelling','unknown')""", (job['project_id'],job['iid'])).fetchall()
                if any(row['status'] == 'unknown' for row in active):
                    raise ValueError('存在状态未知的评审，请先确认进程状态')
                if not active: raise ValueError('当前没有进行中的评审')
                ts = now()
                db.execute("""UPDATE jobs SET status=CASE WHEN status IN ('waiting_snapshot','debouncing','queued')
                    THEN 'cancelled' ELSE 'cancelling' END, error=?,updated_at=?
                    WHERE project_id=? AND iid=? AND status IN
                    ('waiting_snapshot','debouncing','queued','preparing','running','cancelling')""", (USER_CANCEL_REQUEST,ts,job['project_id'],job['iid']))
                return
            elif kind == 'jobs' and action in ('retry', 'rerun'):
                old = db.execute('SELECT * FROM jobs WHERE id=?', (ident,)).fetchone()
                if not old: raise ValueError('任务不存在')
                obs = db.execute('SELECT * FROM observations WHERE project_id=? AND iid=?', (old['project_id'], old['iid'])).fetchone()
                if not obs or obs['state'] not in ('opened', 'merged') or not obs['base_sha'] or not obs['head_sha']: raise ValueError('MR 未打开、未合并或快照未就绪')
                if action == 'retry' and old['status'] not in ('failed', 'unknown'): raise ValueError('只能重试失败或状态未知的任务')
                other_active = db.execute("""SELECT 1 FROM jobs WHERE project_id=? AND iid=? AND id!=? AND status IN
                    ('waiting_snapshot','debouncing','queued','preparing','running','cancelling','unknown') LIMIT 1""", (old['project_id'],old['iid'],ident)).fetchone()
                if other_active or old['status'] in ('waiting_snapshot','debouncing','queued','preparing','running','cancelling'):
                    raise ValueError('该 MR 已有进行中的评审')
                if old['status'] == 'unknown':
                    if old['process_group'] and process_group.members(old['process_group']) != []:
                        raise ValueError('旧评审进程组仍在运行或无法确认，请先处理旧进程')
                    db.execute("UPDATE jobs SET status='superseded',updated_at=? WHERE id=?", (now(), ident))
                ts = now()
                db.execute('INSERT INTO jobs(project_id,iid,base_sha,head_sha,start_sha,status,ready_at,created_at,updated_at,manual) VALUES(?,?,?,?,?,\'queued\',?,?,?,1)', (old['project_id'],old['iid'],obs['base_sha'],obs['head_sha'],obs['start_sha'],ts,ts,ts))
                return
            else: raise ValueError('未知操作')
            if not cur.rowcount: raise ValueError('项目不存在')


class GitLabError(Exception):
    def __init__(self, message, permanent=False, retry_after=None):
        super().__init__(message); self.permanent = permanent; self.retry_after = retry_after


class GitLab:
    def __init__(self, project):
        self.project = project
        self.token = gitlab_token()
        if not self.token or '\n' in self.token or '\r' in self.token: raise GitLabError('请在 .env 中设置 GITLAB_TOKEN', True)
        parts = urllib.parse.urlsplit(project['url'])
        self.origin = urllib.parse.urlunsplit((parts.scheme, parts.netloc, '', '', ''))
        self.path = urllib.parse.quote(urllib.parse.unquote(parts.path.lstrip('/')), safe='')
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl): return None
        self.opener = urllib.request.build_opener(NoRedirect)

    def get(self, path, params=None):
        url = self.origin + '/api/v4/projects/' + self.path + path
        if params: url += '?' + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={'PRIVATE-TOKEN': self.token, 'Accept': 'application/json'})
        try:
            with self.opener.open(req, timeout=20) as res:
                return json.load(res), res.headers
        except urllib.error.HTTPError as e:
            try: retry = int(e.headers.get('Retry-After', '0'))
            except ValueError: retry = 0
            raise GitLabError(f'GitLab HTTP {e.code}', e.code in (401, 403, 404), retry) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise GitLabError('GitLab 网络错误或响应无效') from None

    def list(self, cursor=None, state='all'):
        page, out = 1, []
        while page:
            params = {'scope':'all', 'state':state, 'per_page':100, 'page':page, 'order_by':'updated_at', 'sort':'asc'}
            if cursor: params['updated_after'] = cursor
            data, headers = self.get('/merge_requests', params)
            if not isinstance(data, list): raise GitLabError('GitLab MR 列表格式无效')
            out.extend(data)
            nxt = headers.get('X-Next-Page', '')
            if nxt and (not nxt.isdigit() or int(nxt) <= page): raise GitLabError('GitLab 分页信息无效')
            page = int(nxt) if nxt else (page + 1 if len(data) == 100 and 'X-Next-Page' not in headers else 0)
        return out

    def detail(self, iid):
        data, _ = self.get('/merge_requests/' + str(int(iid)))
        if not isinstance(data, dict): raise GitLabError('GitLab MR 详情格式无效')
        return data

    def post(self, path, payload):
        url = self.origin + '/api/v4/projects/' + self.path + path
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
            headers={'PRIVATE-TOKEN': self.token, 'Content-Type': 'application/json', 'Accept': 'application/json'}, method='POST')
        try:
            with self.opener.open(req, timeout=20) as res:
                return json.load(res)
        except urllib.error.HTTPError as e:
            # 4xx (except timeout/conflict) definitely did not create anything.
            definite = 400 <= e.code < 500 and e.code not in (408, 409)
            raise GitLabError(f'GitLab HTTP {e.code}', definite) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise GitLabError('GitLab 网络错误或响应无效') from None

    def put(self, path, payload):
        url = self.origin + '/api/v4/projects/' + self.path + path
        req = urllib.request.Request(url, data=json.dumps(payload).encode(),
            headers={'PRIVATE-TOKEN': self.token, 'Content-Type': 'application/json', 'Accept': 'application/json'}, method='PUT')
        try:
            with self.opener.open(req, timeout=20) as res:
                return json.load(res)
        except urllib.error.HTTPError as e:
            definite = 400 <= e.code < 500 and e.code not in (408, 409)
            raise GitLabError(f'GitLab HTTP {e.code}', definite) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise GitLabError('GitLab 网络错误或响应无效') from None


def _sha(value):
    return value.lower() if isinstance(value, str) and re.fullmatch('[0-9a-fA-F]{40}', value) else None


def observe(db, project, mr, ts):
    iid = int(mr['iid']); refs = mr.get('diff_refs') or {}
    if not isinstance(refs, dict): refs = {}
    base, head, start = (_sha(refs.get(x)) for x in ('base_sha', 'head_sha', 'start_sha'))
    push_sha = _sha(mr.get('sha')) or head
    if push_sha and head and push_sha != head:
        # GitLab can report a new push before diff_refs catches up. Stop the
        # older worker now, but never launch a mismatched snapshot.
        base = head = start = None
    state = mr.get('state', 'closed')
    if not project['include_draft'] and (mr.get('draft') or mr.get('work_in_progress')): state = 'excluded'
    url = project['url'] + '/-/merge_requests/' + str(iid)
    old = db.execute('SELECT * FROM observations WHERE project_id=? AND iid=?', (project['id'],iid)).fetchone()
    db.execute('''INSERT INTO observations(project_id,iid,url,title,description,state,base_sha,head_sha,start_sha,updated_at)
      VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(project_id,iid) DO UPDATE SET
      url=excluded.url,title=excluded.title,description=excluded.description,state=excluded.state,
      base_sha=excluded.base_sha,head_sha=excluded.head_sha,start_sha=excluded.start_sha,updated_at=excluded.updated_at''',
      (project['id'],iid,url,str(mr.get('title') or '')[:1000],str(mr.get('description') or '')[:100000],state,base,head,start,mr.get('updated_at')))
    db.execute('''INSERT INTO observed_pushes(project_id,iid,sha) VALUES(?,?,?)
        ON CONFLICT(project_id,iid) DO UPDATE SET sha=COALESCE(excluded.sha, observed_pushes.sha)''', (project['id'], iid, push_sha))
    if state != 'opened':
        db.execute("UPDATE jobs SET status='cancelled',updated_at=? WHERE project_id=? AND iid=? AND status IN ('waiting_snapshot','debouncing','queued') AND NOT (manual=1 AND ?='merged')", (ts,project['id'],iid,state)); return
    if not base or not head:
        # A not-yet-materialized diff must remain visible and be rechecked even
        # when GitLab does not advance updated_at after calculating diff_refs.
        db.execute("UPDATE jobs SET status='superseded',updated_at=? WHERE project_id=? AND iid=? AND status IN ('debouncing','queued')", (ts,project['id'],iid))
        exists = db.execute("SELECT 1 FROM jobs WHERE project_id=? AND iid=? AND status='waiting_snapshot'", (project['id'],iid)).fetchone()
        if not exists:
            db.execute("INSERT INTO jobs(project_id,iid,base_sha,head_sha,start_sha,status,ready_at,created_at,updated_at) VALUES(?,?,?,?,?,'waiting_snapshot',?,?,?)", (project['id'],iid,base,head,start,ts,ts,ts))
        return
    if old and old['state'] == 'opened' and old['base_sha'] == base and old['head_sha'] == head: return
    db.execute("UPDATE jobs SET status='superseded',updated_at=? WHERE project_id=? AND iid=? AND status IN ('debouncing','queued','waiting_snapshot')",(ts,project['id'],iid))
    ts_ready = ts + project['debounce_sec']
    db.execute("INSERT INTO jobs(project_id,iid,base_sha,head_sha,start_sha,status,ready_at,created_at,updated_at) VALUES(?,?,?,?,?,'debouncing',?,?,?)",(project['id'],iid,base,head,start,ts_ready,ts,ts))


def ensure_managed_repository(project, token):
    """Clone once into a private, ignored directory; never persist credentials."""
    if not project.get('managed'):
        return
    repo = Path(project['repo'])
    if repo.exists():
        try:
            mrcreate.validate_gitlab_origin(repo, project['url'] + '/-/merge_requests/1')
        except (ValueError, RuntimeError):
            raise GitLabError('托管仓库无效或 origin 与项目不匹配，请检查本地目录', True) from None
        # Older managed clones used --no-checkout. Restore only an entirely
        # empty worktree and index; never overwrite an existing user's files.
        try:
            branch = mrcreate.run_git(repo, ['symbolic-ref', '--quiet', '--short', 'HEAD'])
            if branch != 'master':
                raise GitLabError('托管仓库当前不在 master 分支，请检查本地仓库', True)
            if {p.name for p in repo.iterdir()} == {'.git'} and not mrcreate.run_git(repo, ['ls-files']):
                mrcreate.run_git(repo, ['-c', 'core.hooksPath=/dev/null', 'read-tree', '-m', '-u', 'HEAD'], timeout=300)
        except (OSError, RuntimeError) as exc:
            raise GitLabError('无法检出托管仓库 master，请检查本地仓库和文件权限', True) from exc
        return
    if not token or any(c in token for c in '\r\n'):
        raise GitLabError('请在 .env 中设置 GITLAB_TOKEN', True)
    repo.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # Use a temporary sibling so interrupted clones are never considered ready.
    with tempfile.TemporaryDirectory(prefix='.clone-', dir=repo.parent) as temp:
        target = Path(temp) / 'repository'
        env = os.environ.copy()
        env['GIT_TERMINAL_PROMPT'] = '0'
        env['GIT_CONFIG_COUNT'] = '3'
        clone_url = project['url'].rstrip('/')
        if not clone_url.endswith('.git'):
            clone_url += '.git'
        env['GIT_CONFIG_KEY_0'] = 'http.' + clone_url + '.extraheader'
        env['GIT_CONFIG_VALUE_0'] = 'Authorization: Basic ' + base64.b64encode(('oauth2:' + token).encode()).decode()
        env['GIT_CONFIG_KEY_1'] = 'http.followRedirects'
        env['GIT_CONFIG_VALUE_1'] = 'false'
        env['GIT_CONFIG_KEY_2'] = 'credential.helper'
        env['GIT_CONFIG_VALUE_2'] = ''
        try:
            proc = subprocess.run(['git', '-c', 'core.hooksPath=/dev/null', 'clone', '--branch', 'master', '--',
                                   clone_url, str(target)], stdin=subprocess.DEVNULL,
                                  capture_output=True, env=env, timeout=600)
        except (OSError, subprocess.TimeoutExpired):
            raise GitLabError('克隆 GitLab 仓库失败或超时，请检查网络和访问权限') from None
        if proc.returncode:
            raise GitLabError('克隆 GitLab 仓库或检出 master 失败，请检查分支、Token 的仓库读取权限和网络')
        try:
            mrcreate.validate_gitlab_origin(target, project['url'] + '/-/merge_requests/1')
            target.rename(repo)
        except (OSError, ValueError, RuntimeError):
            raise GitLabError('无法保存或验证托管 GitLab 仓库，请检查本地目录') from None


def scan(store, project, client=None, ts=None):
    ts = now() if ts is None else ts
    client = client or GitLab(project)
    ensure_managed_repository(project, client.token)
    full = not project['last_full'] or ts - project['last_full'] >= 3600
    cursor = None
    if not full and project['cursor']:
        try:
            cursor = (dt.datetime.fromisoformat(project['cursor'].replace('Z','+00:00')) - dt.timedelta(minutes=5)).isoformat()
        except ValueError: cursor = None
    # Move cursor only after every page and every detail succeeded.
    started = dt.datetime.fromtimestamp(ts, dt.timezone.utc).isoformat()
    entries = client.list(cursor, state='opened' if full else 'all')
    with store.connect() as db:
        pending = [r['iid'] for r in db.execute("SELECT iid FROM observations WHERE project_id=? AND state='opened' AND (base_sha IS NULL OR head_sha IS NULL)", (project['id'],))]
        # A full open-MR scan must also reconcile MRs previously observed as
        # open but now absent, so closure or merge cancels queued work.
        previously_open = [r['iid'] for r in db.execute("SELECT iid FROM observations WHERE project_id=? AND state='opened'", (project['id'],))] if full else []
    ids = {int(m['iid']) for m in entries if 'iid' in m} | set(pending) | set(previously_open)
    details = [client.detail(i) for i in sorted(ids)]
    with store.connect() as db:
        for mr in details: observe(db, project, mr, ts)
        db.execute('UPDATE projects SET cursor=?,last_success=?,last_full=CASE WHEN ? THEN ? ELSE last_full END,next_poll=?,error=NULL,failures=0 WHERE id=?', (started,ts,full,ts,ts+project['interval_sec'],project['id']))


def record_scan_error(store, project, exc, ts):
    permanent = isinstance(exc, GitLabError) and exc.permanent
    failures = project['failures'] + 1
    delay = max(getattr(exc, 'retry_after', None) or 0, min(3600, 30 * 2 ** min(failures-1, 7)) * random.uniform(0.8, 1.2))
    permanent = permanent or failures >= 8
    message = str(exc)[:300]
    try: token = gitlab_token()
    except GitLabError: token = ''
    if token: message = message.replace(token, '[REDACTED]')
    with store.connect() as db:
        db.execute('UPDATE projects SET error=?,failures=?,enabled=CASE WHEN ? THEN 0 ELSE enabled END,next_poll=? WHERE id=?', (message,failures,permanent,ts+delay,project['id']))


CARRYOVER_MAX_ITEMS = 20


def build_carryover(store, registry, project_id, iid, exclude_job_id=None):
    """Previous round's risk/undetermined conclusions for one MR.

    Returns [{file, issue, reason, prev_verdict, head_sha}] (risk
    first, capped at CARRYOVER_MAX_ITEMS), or []. The previous run
    is the latest job for the same MR with a review.json on disk;
    system-filled undetermined verdicts (never judged by the model)
    are not carried — only model-declared ones. Best-effort: any
    failure returns [] instead of blocking the new review.
    """
    if registry is None:
        return []
    try:
        with store.connect() as db:
            if exclude_job_id is not None:
                row = db.execute(
                    """SELECT run_id, head_sha FROM jobs
                       WHERE project_id=? AND iid=? AND run_id IS NOT NULL
                       AND id < ? ORDER BY id DESC LIMIT 1""",
                    (project_id, iid, exclude_job_id)).fetchone()
            else:
                row = db.execute(
                    """SELECT run_id, head_sha FROM jobs
                       WHERE project_id=? AND iid=? AND run_id IS NOT NULL
                       ORDER BY id DESC LIMIT 1""",
                    (project_id, iid)).fetchone()
        if not row or not row["run_id"]:
            return []
        review_path = Path(registry.run_dir(row["run_id"])) / "review.json"
        if not review_path.is_file():
            return []
        review = json.loads(review_path.read_text(encoding="utf-8"))
        items = []
        for v in review.get("verdicts") or []:
            if v.get("verdict") == "risk":
                items.append((0, v))
            elif v.get("verdict") == "undetermined" and \
                    (v.get("undetermined_kind") or "") in ("model", ""):
                items.append((1, v))
        items.sort(key=lambda pair: pair[0])
        out = []
        for _, v in items[:CARRYOVER_MAX_ITEMS]:
            ref = v.get("hunk_ref") or {}
            out.append({
                "file": ref.get("file") or "",
                "issue": (v.get("issue") or "")[:80],
                "reason": (v.get("reason") or "")[:500],
                "prev_verdict": v.get("verdict") or "",
                "head_sha": row["head_sha"] or "",
            })
        return out
    except Exception:  # noqa: BLE001 - carryover must never block a review
        return []


def _claim_automatic_comment(store, run_id):
    """Claim one automatic comment publication for a completed run."""
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state FROM gitlab_comment_attempts WHERE run_id=?', (run_id,)).fetchone()
        if row:
            return False
        db.execute("INSERT INTO gitlab_comment_attempts(run_id,state,updated_at) VALUES(?, 'sending', ?)",
                   (run_id, now()))
    return True


def publish_automatic_comment(store, registry, run_id):
    """Publish a completed automatic review without a dashboard confirmation.

    The claim table makes the handoff at-most-once from the orchestrator's
    perspective. GitLab publication itself remains idempotent and records
    unknown outcomes so a restart never silently sends a duplicate comment.
    """
    if not _claim_automatic_comment(store, run_id):
        return None
    from . import gitlab_comments
    try:
        preview = gitlab_comments.preview(store, registry, run_id)
        if not preview.get('available'):
            raise gitlab_comments.PublishError('评审结果尚不可发布')
        result = gitlab_comments.publish(store, registry, run_id, preview['digest'])
        state, error = 'sent', None
    except Exception as exc:  # publication must not stop MR polling
        state, error = 'failed', str(exc)[:300]
        result = None
    with store.connect() as db:
        db.execute('UPDATE gitlab_comment_attempts SET state=?,error=?,updated_at=? WHERE run_id=?',
                   (state, error, now(), run_id))
    return result


def reconcile(store, registry):
    completed_auto_runs = []
    with store.connect() as db:
        for job in db.execute("SELECT * FROM jobs WHERE status IN ('preparing','running','unknown')").fetchall():
            status = registry.read_status(job['run_id']) if job['run_id'] else None
            if status and status.get('status') in ('completed','failed','rejected'):
                if job['process_group']:
                    live = process_group.members(job['process_group'])
                    if live != []:
                        # A lost leader can leave tools behind. Their identity
                        # cannot safely be inferred from a recycled group ID.
                        if live and not process_group.identifies_worker(job['process_group'], job['run_id']):
                            db.execute("UPDATE jobs SET status='unknown',error=?,updated_at=? WHERE id=?",
                                       ('评审进程已退出但仍有未确认的子进程，请检查后重试', now(), job['id']))
                        continue
                result = 'completed' if status['status'] == 'completed' else 'failed'
                db.execute('UPDATE jobs SET status=?,error=?,updated_at=? WHERE id=?', (result,status.get('error'),now(),job['id']))
                db.execute('UPDATE attempts SET status=?,ended_at=?,error=? WHERE job_id=? AND ended_at IS NULL',(result,now(),status.get('error'),job['id']))
                if result == 'completed' and not job['manual'] and job['run_id']:
                    completed_auto_runs.append(job['run_id'])
            # Running children may outlive the orchestrator. Unknown is deliberate:
            # never automatically start a second model call after a crash.
    for run_id in completed_auto_runs:
        publish_automatic_comment(store, registry, run_id)
    cleanup_finished_temp_slots(store)


def recover(store, registry):
    reconcile(store, registry)
    with store.connect() as db:
        for job in db.execute("SELECT * FROM jobs WHERE status IN ('preparing','running','cancelling')").fetchall():
            if (job['status'] == 'cancelling' and job['process_group'] and
                    process_group.members(job['process_group']) == []):
                # Cancellation was already signalled before the restart; the
                # next pass can finalize it even if the MR has since closed.
                continue
            if job['process_group'] and process_group.identifies_worker(job['process_group'], job['run_id']):
                # The old child can outlive the orchestrator. Its private
                # session is identifiable and can still be superseded.
                continue
            db.execute("UPDATE attempts SET status='unknown',ended_at=? WHERE job_id=? AND ended_at IS NULL", (now(), job['id']))
            db.execute("UPDATE jobs SET status='unknown',error='编排器中断，无法确认运行状态；请检查运行记录后手动重试',updated_at=? WHERE id=?", (now(), job['id']))


def pick_slot(db, store, project_id):
    """First free pool slot for a project: residents before temps.

    A slot is busy when an active job records it or a worker still
    holds its lease flock (orphan from a previous orchestrator).
    Returns (kind, slot_path, pool_root) or None when the pool is full.
    """
    root = pool.pool_root(store.path.parent, project_id)
    busy = {r[0] for r in db.execute(
        "SELECT slot FROM jobs WHERE slot IS NOT NULL AND status IN "
        "('preparing','running','cancelling','unknown')")}
    for kind, slot in pool.slot_dirs(root):
        if str(slot) in busy:
            continue
        if slot.is_symlink():
            raise ValueError('自动评审 worktree 目录不能是符号链接')
        slot.mkdir(mode=0o700, exist_ok=True)
        if not slot.is_dir():
            raise ValueError('自动评审 worktree 目录无效')
        if pool.slot_is_free(slot):
            return kind, slot, root
    return None


def cleanup_finished_temp_slots(store):
    """Drop temp-slot worktrees whose jobs ended without worker cleanup.

    The worker cleans its own temp slot on exit; this covers workers
    killed outright (supersede SIGKILL) whose slot would otherwise
    keep a full node_modules until reuse.
    """
    with store.connect() as db:
        rows = db.execute(
            "SELECT j.slot, p.repo FROM jobs j JOIN projects p "
            "ON p.id=j.project_id WHERE j.slot IS NOT NULL AND "
            "j.status IN ('completed','failed','superseded','cancelled')"
        ).fetchall()
    for slot, repo in rows:
        slot = Path(slot)
        if not slot.name.startswith('temp-'):
            continue
        if not (slot / 'worktree').exists():
            continue
        if pool.slot_is_free(slot):
            pool.cleanup_temp_slot(repo, slot)


def cancel_superseded(store, server):
    """Stop stale running workers before a newer snapshot may use their tree."""
    with store.connect() as db:
        rows = db.execute('''SELECT j.*,o.base_sha AS latest_base,o.head_sha AS latest_head
            FROM jobs j JOIN observations o ON o.project_id=j.project_id AND o.iid=j.iid
            LEFT JOIN observed_pushes p ON p.project_id=j.project_id AND p.iid=j.iid
            WHERE j.status='cancelling' OR
              (j.status IN ('running','unknown') AND o.state='opened'
               AND ((p.sha IS NOT NULL AND j.head_sha != p.sha)
                 OR (o.base_sha IS NOT NULL AND o.head_sha IS NOT NULL
                     AND (j.base_sha != o.base_sha OR j.head_sha != o.head_sha))))''').fetchall()
    for job in rows:
        manual = job['error'] == USER_CANCEL_REQUEST
        group = job['process_group']
        if not group:
            with store.connect() as db:
                db.execute("UPDATE jobs SET status='unknown',error=?,updated_at=? WHERE id=?",
                           ('旧评审缺少可验证的进程组，无法安全停止；请检查原进程', now(), job['id']))
            continue
        alive = process_group.members(group)
        if alive is None:
            continue
        if alive:
            if not process_group.identifies_worker(group, job['run_id']):
                # The leader may already have exited while its watcher is
                # collecting children; retry without signalling unknown PIDs.
                continue
            with store.connect() as db:
                db.execute("UPDATE jobs SET status='cancelling',error=CASE WHEN error=? THEN error ELSE ? END,updated_at=? WHERE id=?",
                           (USER_CANCEL_REQUEST, '发现新快照，正在停止旧评审', now(), job['id']))
            if not process_group.kill_and_wait(group):
                continue
        else:
            with store.connect() as db:
                db.execute("UPDATE jobs SET status='cancelling',error=CASE WHEN error=? THEN error ELSE ? END,updated_at=? WHERE id=?",
                           (USER_CANCEL_REQUEST, '发现新快照，正在确认旧评审退出', now(), job['id']))
        # Wait for our child watcher to finish its last status write.
        if job['run_id'] in getattr(server, '_children', {}):
            continue
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT error FROM jobs WHERE id=?', (job['id'],)).fetchone()
            manual = bool(current and current['error'] == USER_CANCEL_REQUEST)
            status = 'cancelled' if manual else 'superseded'
            message = '用户已中断评审' if manual else '发现新快照，旧评审已停止'
            server.registry.set_status(job['run_id'], status, error=message)
            db.execute('UPDATE jobs SET status=?,error=?,updated_at=? WHERE id=?',
                       (status, message, now(), job['id']))
            db.execute('UPDATE attempts SET status=?,error=?,ended_at=? WHERE job_id=? AND ended_at IS NULL',
                       (status, message, now(), job['id']))


def finish_unstarted_cancellation(store, job_id, *, launch_uncertain=False):
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        job = db.execute('SELECT status,error,run_id FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not job or job['status'] != 'cancelling' or job['error'] != USER_CANCEL_REQUEST or job['run_id']:
            return False
        status = 'unknown' if launch_uncertain else 'cancelled'
        message = '启动时中断，无法确认评审进程状态，请检查后重试' if launch_uncertain else '用户已中断评审'
        db.execute('UPDATE jobs SET status=?,error=?,updated_at=? WHERE id=?', (status,message,now(),job_id))
        db.execute('UPDATE attempts SET status=?,error=?,ended_at=? WHERE job_id=? AND ended_at IS NULL',
                   (status,message,now(),job_id))
        return True


def dispatch(store, server, launcher, client_factory=GitLab):
    """Launch at most one queued job; True when a worker was started."""
    ts = now()
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        occupied = db.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('preparing','running','cancelling','unknown')").fetchone()[0]
        if occupied >= pool.total_slots(): return False
        job = db.execute('''SELECT j.*,p.url AS project_url,p.repo,p.token_env,p.provider,p.model,p.interval_sec,p.debounce_sec,p.enabled,
          p.target_branch,p.include_draft,o.url AS mr_url FROM jobs j JOIN projects p ON p.id=j.project_id
          JOIN observations o ON o.project_id=j.project_id AND o.iid=j.iid
          WHERE p.enabled=1 AND p.id=(SELECT MIN(id) FROM projects) AND j.status IN ('debouncing','queued') AND j.ready_at<=?
          AND NOT EXISTS (SELECT 1 FROM jobs active WHERE active.project_id=j.project_id AND active.iid=j.iid
                          AND active.status IN ('preparing','running','cancelling','unknown'))
          ORDER BY j.created_at,j.id LIMIT 1''',(ts,)).fetchone()
        if not job: return False
        job = dict(job)
        picked = pick_slot(db, store, job['project_id'])
        if picked is None: return False
        slot_kind, slot_path, slot_root = picked
        db.execute("UPDATE jobs SET status='preparing',attempts=attempts+1,slot=?,updated_at=? WHERE id=?",(str(slot_path),ts,job['id']))
        db.execute("INSERT INTO attempts(job_id,started_at,status) VALUES (?,?,'preparing')",(job['id'],ts))
    launch_started = False
    launch_returned = False
    try:
        project = dict(job, url=job['project_url'])
        client = client_factory(project)
        latest = client.detail(job['iid']); refs = latest.get('diff_refs') or {}
        if not isinstance(refs, dict): refs = {}
        eligible = (latest.get('state') in (('opened', 'merged') if job['manual'] else ('opened',)) and
                    (job['include_draft'] or not (latest.get('draft') or latest.get('work_in_progress'))))
        if (not eligible or _sha(refs.get('base_sha')) != job['base_sha'] or
                _sha(refs.get('head_sha')) != job['head_sha'] or
                (_sha(latest.get('sha')) and _sha(latest.get('sha')) != job['head_sha'])):
            with store.connect() as db:
                observe(db, dict(project, id=job['project_id']), latest, now())
                db.execute("UPDATE jobs SET status='superseded',updated_at=? WHERE id=? AND status='preparing'",(now(),job['id']))
                db.execute("UPDATE attempts SET status='superseded',ended_at=? WHERE job_id=? AND ended_at IS NULL AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND status='superseded')",(now(),job['id'],job['id']))
            return False
        info = mrcreate.load_gitlab_mr(job['repo'], job['mr_url'], client.token)
        # Fetching objects can take minutes; recheck the MR before model launch.
        current = client.detail(job['iid'])
        current_refs = current.get('diff_refs') or {}
        if not isinstance(current_refs, dict): current_refs = {}
        current_eligible = (current.get('state') in (('opened', 'merged') if job['manual'] else ('opened',)) and
                            (job['include_draft'] or not (current.get('draft') or current.get('work_in_progress'))))
        current_matches = (_sha(current_refs.get('base_sha')) == job['base_sha'] and
                           _sha(current_refs.get('head_sha')) == job['head_sha'] and
                           (not _sha(current.get('sha')) or _sha(current.get('sha')) == job['head_sha']))
        if current_eligible and current_matches and (info['base_sha'] != job['base_sha'] or info['head_sha'] != job['head_sha']):
            raise GitLabError('MR 快照在获取 Git 对象时发生变化，请重试')
        if not current_eligible or not current_matches:
            with store.connect() as db:
                observe(db, dict(project, id=job['project_id']), current, now())
                db.execute("UPDATE jobs SET status='superseded',updated_at=? WHERE id=? AND status='preparing'", (now(),job['id']))
                db.execute("UPDATE attempts SET status='superseded',ended_at=? WHERE job_id=? AND ended_at IS NULL AND EXISTS (SELECT 1 FROM jobs WHERE id=? AND status='superseded')", (now(),job['id'],job['id']))
            return False
        # The dashboard can update model configuration while this process runs.
        from .custom_models import CustomModelStore
        server.custom_models = CustomModelStore(server.runs_root) if hasattr(server, 'runs_root') else getattr(server, 'custom_models', None)
        if finish_unstarted_cancellation(store, job['id']):
            return False
        try:
            launch_started = True
            carryover = build_carryover(store, getattr(server, 'registry', None),
                                        job['project_id'], job['iid'],
                                        exclude_job_id=job['id'])
            result = launcher(server, repo_raw=job['repo'], base=job['base_sha'], head=job['head_sha'],
                              provider=job['provider'], model=job['model'], mr_info=info,
                              require_approval=False, created_via='automation',
                              worktree_parent=slot_path, pool_root=slot_root,
                              slot_kind=slot_kind, carryover=carryover)
        except ValueError as exc:
            raise GitLabError('模型配置不可用：' + str(exc), permanent=True) from exc
        launch_returned = True
        with store.connect() as db:
            db.execute("UPDATE jobs SET status=CASE WHEN status='cancelling' THEN 'cancelling' ELSE 'running' END,run_id=?,process_group=?,updated_at=? WHERE id=?",(result['run_id'],result.get('process_group'),now(),job['id']))
            db.execute("UPDATE attempts SET status='running',run_id=? WHERE job_id=? AND ended_at IS NULL",(result['run_id'],job['id']))
        return True
    except Exception as exc:
        # load_gitlab_mr and launcher deliberately suppress credential-bearing details.
        message = str(exc)[:300]
        try: token = gitlab_token()
        except GitLabError: token = ''
        if token: message = message.replace(token, '[REDACTED]')
        retryable = isinstance(exc, GitLabError) and not exc.permanent
        retryable = retryable or (isinstance(exc, ValueError) and ('无法获取 GitLab 固定提交' in message or '无法读取 GitLab MR' in message))
        retry = retryable and job['attempts'] + 1 < 3
        state = 'queued' if retry else 'failed'
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT status FROM jobs WHERE id=?', (job['id'],)).fetchone()
            if current and current['status'] == 'cancelling':
                return False
            if isinstance(exc, GitLabError) and exc.permanent:
                db.execute('UPDATE projects SET enabled=0,error=? WHERE id=?', (message,job['project_id']))
            db.execute("UPDATE jobs SET status=?,error=?,ready_at=?,updated_at=? WHERE id=?",(state,message,now()+30 * 2**job['attempts'],now(),job['id']))
            db.execute("UPDATE attempts SET status='failed',error=?,ended_at=? WHERE job_id=? AND ended_at IS NULL",(message,now(),job['id']))
    finally:
        if not launch_returned:
            finish_unstarted_cancellation(store, job['id'], launch_uncertain=launch_started)


def read_env_file(path, *, required=False):
    """Read simple KEY=value entries without executing shell code or expanding values.

    Parse the entire file before returning entries so malformed input cannot
    partially load it.
    """
    path = Path(path).expanduser()
    try:
        text = path.read_text(encoding='utf-8')
    except FileNotFoundError:
        if not required:
            return {}
        raise ValueError('指定的环境变量文件不存在') from None
    except (OSError, UnicodeError):
        raise ValueError('无法读取环境变量文件') from None
    entries = {}
    for line_number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[7:].lstrip()
        key, sep, value = line.partition('=')
        key = key.strip()
        if not sep or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key):
            raise ValueError(f'环境变量文件第 {line_number} 行格式无效')
        try:
            lexer = shlex.shlex(value, posix=True)
            lexer.whitespace_split = True
            lexer.commenters = '#'
            words = list(lexer)
        except ValueError:
            raise ValueError(f'环境变量文件第 {line_number} 行引号不匹配') from None
        if len(words) > 1:
            raise ValueError(f'环境变量文件第 {line_number} 行包含未加引号的空格')
        entries[key] = words[0] if words else ''
    return entries


def load_env_file(path, *, required=False):
    for key, value in read_env_file(path, required=required).items():
        os.environ.setdefault(key, value)


GITLAB_ENV_FILE = Path(__file__).resolve().parent.parent / '.env'


def gitlab_token():
    try:
        return read_env_file(GITLAB_ENV_FILE).get('GITLAB_TOKEN', '')
    except ValueError:
        raise GitLabError('无法读取 .env 中的 GITLAB_TOKEN', True) from None


def main(argv=None):
    parser = argparse.ArgumentParser(description='GitLab MR 自动评审编排器')
    parser.add_argument('--runs-dir')
    parser.add_argument('--env-file', default=None, help='环境变量文件（默认读取项目根目录的 .env）')
    args = parser.parse_args(argv)
    global GITLAB_ENV_FILE
    GITLAB_ENV_FILE = Path(args.env_file).expanduser() if args.env_file else Path(__file__).resolve().parent.parent / '.env'
    try:
        load_env_file(GITLAB_ENV_FILE, required=bool(args.env_file))
    except ValueError as exc:
        parser.error(str(exc))
    from .serve import create_server
    from .launch import launch_review
    store = Store(args.runs_dir)
    # File lock spans the lifetime of the orchestrator and is released on crash.
    with open(str(store.path)+'.lock', 'a') as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: parser.error('该目录已有编排器运行')
        server = create_server(0, runs_dir=store.path.parent)
        try:
            recover(store, server.registry)
            while True:
                ts = now()
                store.heartbeat()
                for project in store.projects()[:1]:
                    if project['enabled'] and project['next_poll'] <= ts:
                        try: scan(store, project, ts=ts)
                        except Exception as exc: record_scan_error(store, project, exc, ts)
                reconcile(store, server.registry)
                cancel_superseded(store, server)
                # Fill every free pool slot; each dispatch launches at
                # most one worker and reports whether it did.
                for _ in range(pool.total_slots()):
                    if not dispatch(store, server, launch_review):
                        break
                time.sleep(2)
        except KeyboardInterrupt: pass
        finally:
            with store.connect() as db:
                db.execute("DELETE FROM meta WHERE key='heartbeat'")
            server.server_close()
    return 0

if __name__ == '__main__':
    raise SystemExit(main())
