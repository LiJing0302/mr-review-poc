#!/usr/bin/env python3
"""Local MR review dashboard. Start with python3 dashboard/server.py."""
import argparse
import datetime
import json
import os
import pathlib
import re
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from runtime import write_json, supports_thinking_switch
import agent_catalog
import planner_input
import review_budget

RUNS = ROOT / 'runs'
DASH_HOME = RUNS / 'dashboard'
JOBS = DASH_HOME / 'jobs'
MANAGED = DASH_HOME / 'runs'
HTML = pathlib.Path(__file__).with_name('index.html')
DEFAULT_REPO = '/Users/lijing/haier/MallApp'
TOKEN = secrets.token_urlsafe(32)
ACTIVE = {}
CANCELLED = set()
LOCK = threading.Lock()
STAGES = ['snapshots', 'codegraph', 'head-exploration', 'scope-audit', 'verification']


def read(path, default=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def parse_mr(url):
    parts = urllib.parse.urlsplit(url.strip())
    match = re.fullmatch(r'/(.+)/-/merge_requests/(\d+)/?', parts.path)
    if parts.scheme not in ('http', 'https') or not parts.hostname or parts.username or parts.password or not match:
        raise ValueError('请输入完整的 GitLab MR 链接')
    if parts.query or parts.fragment or any(p in ('', '.', '..') for p in match.group(1).split('/')):
        raise ValueError('MR 链接不能包含查询参数或无效路径')
    return parts, match.group(1), match.group(2)


def git(repo, *args, timeout=20):
    p = subprocess.run(['git', '-C', str(repo), *args], capture_output=True, text=True, timeout=timeout)
    if p.returncode:
        raise ValueError('Git 操作失败：' + p.stderr.strip()[-700:])
    return p.stdout.strip()


def validate_project(repo, url):
    parts, project, iid = parse_mr(url)
    repo = pathlib.Path(repo).expanduser().resolve()
    if not repo.is_dir(): raise ValueError('本地仓库路径不存在')
    root = pathlib.Path(git(repo, 'rev-parse', '--show-toplevel')).resolve()
    remote = git(root, 'remote', 'get-url', 'origin')
    parsed = urllib.parse.urlsplit(remote)
    if parsed.hostname:
        host, path = parsed.hostname, parsed.path.lstrip('/')
    else:
        m = re.fullmatch(r'(?:[^@/]+@)?([^:/]+):(.+)', remote)
        if not m: raise ValueError('无法识别 origin 的 GitLab 地址')
        host, path = m.group(1), m.group(2)
    if host.lower() != parts.hostname.lower() or path.removesuffix('.git').rstrip('/') != project.rstrip('/'):
        raise ValueError('MR 链接与本地仓库 origin 不匹配')
    return root, parts, project, iid


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_mr(repo, url, token):
    root, parts, project, iid = validate_project(repo, url)
    base = urllib.parse.urlunsplit((parts.scheme, parts.netloc, '', '', ''))
    endpoint = base + '/api/v4/projects/' + urllib.parse.quote(project, safe='') + '/merge_requests/' + iid
    headers = {'Accept': 'application/json'}
    if token: headers['PRIVATE-TOKEN'] = token
    request = urllib.request.Request(endpoint, headers=headers)
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        raise ValueError(f'GitLab 返回 HTTP {exc.code}；请检查访问权限或手动填写快照') from None
    except (urllib.error.URLError, TimeoutError, ValueError):
        raise ValueError('无法读取 GitLab MR；请检查网络或手动填写快照') from None
    refs = data.get('diff_refs') or {}
    if not refs.get('head_sha') or not refs.get('start_sha'):
        raise ValueError('GitLab 尚未提供完整 diff 快照，请稍后重试或手动填写')
    return {'url':url.strip().rstrip('/'), 'title':data.get('title') or '', 'description':data.get('description') or '',
            'source_branch':data.get('source_branch') or '', 'target_branch':data.get('target_branch') or '',
            'base_sha':refs['start_sha'], 'head_sha':refs['head_sha'], 'diff_base_sha':refs.get('base_sha') or ''}


def provider_key_env(settings):
    """Resolve only explicit environment-variable references, never expose values."""
    value=settings.get('apiKey','')
    match=re.fullmatch(r'\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})',value) if isinstance(value,str) else None
    return (match.group(1) or match.group(2)) if match else None


def require_provider_key(settings,key):
    name=provider_key_env(settings)
    if name and not (key or os.environ.get(name)):
        raise ValueError('请填写模型 API Key，或先在启动服务的环境中配置 '+name)


def valid_input(data):
    if not isinstance(data, dict): raise ValueError('请求格式无效')
    mr = {k: data.get(k, '') for k in ('url','title','description','source_branch','target_branch','base_sha','head_sha','diff_base_sha')}
    for key, value in mr.items():
        if not isinstance(value, str) or len(value) > 30000: raise ValueError('MR 字段格式无效')
    for key in ('url','title','source_branch','target_branch','base_sha','head_sha'):
        if not mr[key].strip(): raise ValueError('请填写完整 MR 信息：' + key)
    for key in ('base_sha','head_sha','diff_base_sha'):
        if mr[key] and not re.fullmatch(r'(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})', mr[key]): raise ValueError(key + ' 必须为完整提交 SHA')
    if not mr['diff_base_sha']: del mr['diff_base_sha']
    root, _, _, iid = validate_project(data.get('repo',''), mr['url'])
    for branch in (mr['target_branch'], mr['source_branch']):
        if subprocess.run(['git', 'check-ref-format', 'refs/heads/' + branch],capture_output=True).returncode:
            raise ValueError('分支名无效')
    config = read(ROOT / 'config/models.json', {})
    provider, model = data.get('provider'), data.get('model')
    settings = config.get('providers', {}).get(provider, {}) if isinstance(provider,str) else {}
    if not any(x.get('id') == model for x in settings.get('models', [])): raise ValueError('请选择有效模型')
    require_provider_key(settings,data.get('model_key'))
    return mr, str(root), iid, provider, model


def job_dir(ident):
    if not re.fullmatch(r'[0-9a-f]{16}', ident): raise ValueError('任务 ID 无效')
    directory = JOBS / ident
    if not directory.is_dir(): raise ValueError('任务不存在')
    return directory


def run_worker(ident, key, resume=False, restart_verification=False):
    folder = JOBS / ident
    request = read(folder/'request.json')
    status = {'status':'preparing','updated_at':now()}
    write_json(folder/'job.json', status)
    out = MANAGED / ident
    env = os.environ.copy()
    settings=read(ROOT/'config/models.json',{}).get('providers',{}).get(request.get('provider'),{})
    key_env=provider_key_env(settings)
    if key and key_env: env[key_env] = key
    try:
        missing = []
        for sha in (request['mr']['base_sha'], request['mr']['head_sha'], request['mr'].get('diff_base_sha')):
            if sha and subprocess.run(['git','-C',request['repo'],'cat-file','-e',sha+'^{commit}'],capture_output=True).returncode:
                missing.append(sha)
        if missing and request['fetch_missing']:
            status.update(status='fetching',updated_at=now());write_json(folder/'job.json',status)
            cmd=['git','-C',request['repo'],'-c','core.hooksPath=/dev/null','fetch','--no-write-fetch-head','origin',
                 'refs/heads/'+request['mr']['target_branch'], 'refs/merge-requests/'+request['iid']+'/head']
            with (folder/'console.log').open('a') as log:
                p=subprocess.run(cmd,stdin=subprocess.DEVNULL,stdout=log,stderr=log,timeout=180,env={**env,'GIT_TERMINAL_PROMPT':'0'})
            if p.returncode: raise ValueError('获取 Git 提交失败，请检查仓库权限和任务日志')
        for sha in missing:
            if subprocess.run(['git','-C',request['repo'],'cat-file','-e',sha+'^{commit}'],capture_output=True).returncode:
                raise ValueError('本地缺少固定提交 ' + sha[:12] + '；请先获取对应 Git 对象')
        cmd=[sys.executable,str(ROOT/'review.py'),'--repo',request['repo'],'--input',str(folder/'input.json'),
             '--provider',request['provider'],'--model',request['model'],'--agent-dir',str(ROOT/'config'),'--output-dir',str(out)]
        if request.get('review_mode')=='single_agent':cmd.extend(['--review-mode','single_agent'])
        if request.get('graph_backend','codegraph')!='codegraph':cmd.extend(['--graph-backend',request['graph_backend']])
        if (folder/'agent-catalog.json').exists():cmd.extend(['--agent-catalog-file',str(folder/'agent-catalog.json'),'--exploration-concurrency',str(request.get('exploration_concurrency',3))])
        cmd.extend(['--exploration-timeout',str(request.get('exploration_timeout',900)),'--aggregate-exploration-timeout',str(request.get('aggregate_exploration_timeout',900)),'--exploration-warning-ratio',str(request.get('exploration_warning_ratio',0.8))])
        if request.get('shadow_budget'):cmd.extend(['--shadow-budget',json.dumps(request['shadow_budget'],ensure_ascii=False)])
        if request.get('thinking_enabled'):cmd.extend(['--thinking-mode','on'])
        if request['require_codegraph']:cmd.append('--require-codegraph')
        if request['skip_verification']:cmd.append('--skip-verification')
        if resume:cmd.append('--resume')
        if restart_verification:
            cmd=[sys.executable,str(ROOT/'restart_verification.py'),'--run',str(out),'--agent-dir',str(ROOT/'config'),'--provider',request['provider'],'--model',request['model']]
        with (folder/'console.log').open('a') as log:
            proc=subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=log,stderr=log,env=env,start_new_session=True)
            with LOCK: ACTIVE[ident]=proc
            status.update(status='running',updated_at=now());write_json(folder/'job.json',status)
            rc=proc.wait()
        with LOCK: cancelled=ident in CANCELLED
        status.update(status='interrupted' if cancelled else 'completed' if rc==0 else 'failed',exit_code=rc,updated_at=now())
    except (OSError,ValueError,subprocess.TimeoutExpired) as exc:
        status.update(status='failed',error=str(exc),updated_at=now())
    finally:
        write_json(folder/'job.json',status)
        with LOCK:
            ACTIVE.pop(ident,None); CANCELLED.discard(ident)



def stop_job(ident):
    job_dir(ident)
    with LOCK:
        proc=ACTIVE.get(ident)
        if proc is None or proc.poll() is not None: raise ValueError('任务尚未开始执行或已经结束')
        CANCELLED.add(ident)
        proc.terminate()


def start_job(data, resume_id=None, restart_verification=False):
    key=data.get('model_key','')
    if not isinstance(key,str) or len(key)>4096:raise ValueError('模型密钥格式无效')
    if resume_id:
        folder=job_dir(resume_id);ident=resume_id
        with LOCK:
            if ident in ACTIVE:raise ValueError('任务正在运行')
        request=read(folder/'request.json',{})
        meta=read(MANAGED/ident/'metadata.json',{})
        if not restart_verification and meta.get('protocol_version')=='review-3-multi-agent':raise ValueError('新多 Agent 流程不支持恢复，请新建评审')
        settings=read(ROOT/'config/models.json',{}).get('providers',{}).get(request.get('provider'),{})
        require_provider_key(settings,key)
        if not (MANAGED/ident/'metadata.json').exists() or not (MANAGED/ident/'state.json').exists():
            raise ValueError('该任务尚无可恢复的运行状态，请新建任务')
    else:
        mr,repo,iid,provider,model=valid_input(data)
        thinking_enabled=data.get('thinking_enabled',False)
        if not isinstance(thinking_enabled,bool):raise ValueError('思考模式开关格式无效')
        if thinking_enabled and not supports_thinking_switch(provider,model):raise ValueError('当前模型不支持已验证的思考模式开关')
        review_mode=data.get('review_mode','multi_agent')
        if review_mode not in ('single_agent','multi_agent'):raise ValueError('请选择有效的评审模式')
        graph_backend=data.get('graph_backend','codegraph')
        if graph_backend not in ('codegraph','codebase_memory'):raise ValueError('请选择有效的代码分析方案')
        if graph_backend=='codebase_memory' and data.get('require_codegraph'):raise ValueError('Codebase Memory 不能与要求 CodeGraph 同时使用')
        concurrency=data.get('exploration_concurrency',3)
        if isinstance(concurrency,bool) or not isinstance(concurrency,int) or not 1<=concurrency<=3:raise ValueError('探索并发数必须为 1 到 3')
        timeout=data.get('exploration_timeout',900)
        if isinstance(timeout,bool) or not isinstance(timeout,(int,float)) or not 60<=timeout<=7200:raise ValueError('探索任务时间上限须为 60 到 7200 秒')
        aggregate_timeout=data.get('aggregate_exploration_timeout',900)
        if isinstance(aggregate_timeout,bool) or not isinstance(aggregate_timeout,(int,float)) or not 60<=aggregate_timeout<=7200:raise ValueError('聚合探索任务时间上限须为 60 到 7200 秒')
        warning=data.get('exploration_warning_ratio',0.8)
        if isinstance(warning,bool) or not isinstance(warning,(int,float)) or not 0.1<=warning<1:raise ValueError('提醒比例必须在 10% 至 99% 之间')
        shadow_budget=review_budget.validate_config(data.get('shadow_budget',{}))
        catalog=agent_catalog.snapshot(repo)
        ident=uuid.uuid4().hex[:16];folder=JOBS/ident;folder.mkdir(mode=0o700,parents=True)
        request={'mr':mr,'repo':repo,'iid':iid,'provider':provider,'model':model,'protocol_version':'review-4-single-agent' if review_mode=='single_agent' else 'review-3-multi-agent','review_mode':review_mode,
                 'graph_backend':graph_backend,'fetch_missing':bool(data.get('fetch_missing')),'require_codegraph':bool(data.get('require_codegraph')),
                 'skip_verification':True,'thinking_enabled':thinking_enabled,'exploration_concurrency':concurrency,'exploration_timeout':timeout,'aggregate_exploration_timeout':aggregate_timeout,'exploration_warning_ratio':warning,'shadow_budget':shadow_budget,'created_at':now()}
        write_json(folder/'request.json',request);write_json(folder/'input.json',mr);write_json(folder/'agent-catalog.json',catalog)
    with LOCK:
        if ident in ACTIVE: raise ValueError('任务正在运行')
        ACTIVE[ident] = None
    write_json(folder/'job.json',{'status':'starting','updated_at':now()})
    threading.Thread(target=run_worker,args=(ident,key,bool(resume_id),restart_verification),daemon=True).start()
    return ident


def list_runs():
    result=[]
    for folder in sorted(JOBS.glob('*')):
        if not folder.is_dir():continue
        request=read(folder/'request.json',{});status=read(folder/'job.json',{})
        with LOCK:active=folder.name in ACTIVE
        jobstate=status.get('status','unknown')
        if jobstate in ('starting','preparing','fetching','running') and not active:jobstate='interrupted'
        state=read(MANAGED/folder.name/'state.json',{})
        if jobstate=='completed' and state.get('status')=='completed_with_limits':jobstate='completed_with_limits'
        result.append({'id':'d-'+folder.name,'managed':True,'status':jobstate,'state_status':state.get('status'),
                       'title':request.get('mr',{}).get('title'),'url':request.get('mr',{}).get('url'),
                       'model':request.get('model'),'created_at':request.get('created_at'),'updated_at':status.get('updated_at')})
    for folder in RUNS.iterdir():
        if not folder.is_dir() or folder.name=='dashboard':continue
        meta=read(folder/'metadata.json')
        if not isinstance(meta,dict):continue
        state=read(folder/'state.json',{});stats=read(folder/'run.json',{})
        failed=(stats.get('exit_code') not in (None,0) or stats.get('validation_errors') or
                stats.get('agent_errors') or (stats.get('stop_reasons') and stats['stop_reasons'][-1]!='stop'))
        result.append({'id':'h-'+folder.name,'managed':False,'status':state.get('status') or ('failed' if failed else 'historical'),
                       'title':meta.get('title'),'url':meta.get('url'),'model':meta.get('model'),
                       'created_at':meta.get('created_at'),'updated_at':state.get('updated_at')})
    return sorted(result,key=lambda x:x.get('updated_at') or x.get('created_at') or '',reverse=True)


def tail(path, limit=18000):
    try:
        with path.open('rb') as f:
            f.seek(0,2);size=f.tell();f.seek(max(0,size-limit));return ('…\n' if size>limit else '')+f.read().decode('utf-8','replace')
    except OSError:return ''


def agent_detail(run, name):
    """Return bounded, read-only details for a known Agent artifact prefix."""
    phase=read(run/(name+'.phase.json'),{})
    if not isinstance(phase,dict):phase={}
    recent=[]
    for line in tail(run/(name+'.events.jsonl'),64000).splitlines():
        try:event=json.loads(line)
        except ValueError:continue
        if isinstance(event,dict) and event.get('type')=='tool_execution_start':
            recent.append(str(event.get('toolName') or '工具调用'))
    usage=phase.get('usage')
    totals={}
    if isinstance(usage,list):
        for key in ('input','output','reasoning','cacheRead','cacheWrite','totalTokens'):
            values=[x[key] for x in usage if isinstance(x,dict) and isinstance(x.get(key),(int,float)) and not isinstance(x.get(key),bool)]
            if values: totals[key]=sum(values)
    tool_calls=0;tool_output_bytes=0
    try:
        with (run/(name+'.events.jsonl')).open() as events:
            for line in events:
                try: event=json.loads(line)
                except ValueError: continue
                if isinstance(event,dict) and event.get('type')=='tool_execution_start': tool_calls+=1
                if isinstance(event,dict) and event.get('type')=='tool_execution_end':
                    result=event.get('result')
                    if isinstance(result,dict):
                        for content in result.get('content',[]):
                            if isinstance(content,dict) and isinstance(content.get('text'),str):
                                tool_output_bytes+=len(content['text'].encode('utf-8'))
    except OSError: tool_calls=None;tool_output_bytes=None
    return {'prompt':tail(run/(name+'.prompt.txt'),16000),
            'response':tail(run/(name+'.response.txt'),16000),
            'report':phase.get('report'), 'errors':phase.get('errors',[]),
            'elapsed_seconds':phase.get('elapsed_seconds'), 'recent_tools':recent[-8:],
            'resolution':phase.get('resolution'), 'timing':phase.get('timing') or planner_input.timing_summary(run/(name+'.timing.jsonl')),
            'input':phase.get('input'), 'usage':totals or None, 'observed_tool_calls':tool_calls,
            'observed_tool_output_bytes':tool_output_bytes}


def single_agent_trace(path):
    """Read every recorded tool call in event order; incomplete lines may be in flight."""
    if not path.is_file():return None
    calls=[]; pending={};turn=0;invalid=0
    with path.open() as events:
        for line in events:
            try:event=json.loads(line)
            except ValueError:
                invalid+=1
                continue
            if not isinstance(event,dict):continue
            kind=event.get('type')
            if kind=='turn_start':turn+=1
            elif kind=='tool_execution_start':
                item={'sequence':len(calls)+1,'turn':turn or None,'id':event.get('toolCallId'),'tool':event.get('toolName'),'arguments':event.get('args'),'status':'未观察到结束事件','result':None}
                if event.get('timestamp') is not None:item['started_at']=event['timestamp']
                calls.append(item)
                if item['id'] is not None:pending[item['id']]=item
            elif kind=='tool_execution_end':
                item=pending.pop(event.get('toolCallId'),None)
                if item is None:
                    item={'sequence':len(calls)+1,'turn':turn or None,'id':event.get('toolCallId'),'tool':event.get('toolName'),'arguments':None,'start_missing':True}
                    calls.append(item)
                item['status']='失败' if event.get('isError') else '成功'
                item['result']=event.get('result')
                if event.get('timestamp') is not None:item['ended_at']=event['timestamp']
    return {'calls':calls,'count':len(calls),'model_turns_observed':turn,'unparsed_lines':invalid,'notice':'按事件记录展示完整调用顺序和模型实际收到的结果；未记录时间戳时无法计算单次耗时。未完成或截断的事件无法证明调用结果。'}


def details(ident):
    if ident.startswith('d-'):
        folder=job_dir(ident[2:]);run=MANAGED/ident[2:];job=read(folder/'job.json',{});request=read(folder/'request.json',{})
        with LOCK:active=ident[2:] in ACTIVE
        if job.get('status') in ('starting','preparing','fetching','running') and not active:job['status']='interrupted'
        console=tail(folder/'console.log')
    elif ident.startswith('h-') and re.fullmatch(r'[\w.-]+',ident[2:]):
        run=RUNS/ident[2:];folder=None;job={};request={};console=''
        if not run.is_dir() or run.parent!=RUNS:raise ValueError('运行记录不存在')
    else:raise ValueError('运行 ID 无效')
    meta=read(run/'metadata.json',{});state=read(run/'state.json',{});stats=read(run/'run.json',{});report=read(run/'review.json',{})
    single=(meta.get('review_mode')=='single_agent' or meta.get('protocol_version')=='review-4-single-agent' or request.get('review_mode')=='single_agent' or request.get('protocol_version')=='review-4-single-agent')
    verified=read(run/'verification/verified-review.json',{})
    stage_data={}
    for name in STAGES:
        entry={'state':state.get('stages',{}).get(name,{}),'artifacts':{}}
        for file in ({'snapshots':['metadata.json'],'codegraph':['index.json'],
                      'head-exploration':['head-exploration.phase.json','exploration-progress.json','exploration-incomplete.json','diff-coverage.json','review-preflight.json','budget-observation.json'], 'scope-audit':['scope-audit.phase.json'],
                      'verification':['verification/verification-progress.json','verification/verified-review.json']}.get(name,[])):
            value=read(run/file)
            if value is not None:entry['artifacts'][file]=value
        if name=='head-exploration' and not single and meta.get('agent_catalog',{}).get('role_instructions'):
            entry['artifacts']['agent-instructions.json']=meta['agent_catalog']['role_instructions']
        if name=='head-exploration' and single:
            prompt=run/'single-review.prompt.txt'; system=run/'single-review.system.txt'
            if prompt.is_file():
                entry['artifacts']['single-agent-prompt.json']={'system_prompt':system.read_text() if system.is_file() else None,'user_prompt':prompt.read_text(),'notice':'展示本次保存的实际输入；system_prompt 为空表示该历史运行未单独保存系统指令。'}
            trace=single_agent_trace(run/'single-review.events.jsonl')
            if trace is not None:entry['artifacts']['single-agent-tool-trace.json']=trace
        if name=='head-exploration':
            catalog=meta.get('agent_catalog') or (read(folder/'agent-catalog.json',{}) if folder else {})
            if not single and isinstance(catalog,dict) and isinstance(catalog.get('directions'),list):entry['agent_catalog']=catalog
            shared=read(run/'shared-evidence.json')
            if isinstance(shared,dict):entry['artifacts']['shared-evidence.json']=shared
            progress=entry['artifacts'].get('exploration-progress.json')
            if isinstance(progress,dict):
                tasks=progress.get('tasks',[])
                if not isinstance(tasks,list):tasks=[]
                # Transport failures can occur before the dispatcher can write progress.
                # Surface the local journal even while Agent 1 is still running.
                if not read(run/'agent-1.phase.json'):
                    attempts=list(progress.get('dispatch_attempts',[]))
                    for line in tail(run/'dispatch-transport-failures.jsonl',64000).splitlines():
                        try: attempt=json.loads(line)
                        except ValueError: continue
                        if isinstance(attempt,dict):
                            attempt['status']='retried_successfully' if any(attempt.get('id') and all(t.get(k)==attempt.get(k) for k in ('id','direction_id','question')) for t in tasks) else 'rejected'
                            attempts.append(attempt)
                    progress['dispatch_attempts']=attempts
                entry['agents']={'planner':agent_detail(run,'agent-1'),
                                 'tasks':[agent_detail(run,f'agent-task-{i+1:04d}') for i in range(len(tasks))]}
        if name in ('head-exploration','scope-audit','verification'):
            candidates=(sorted((run/'verification').glob('*.events.jsonl'), key=lambda x:x.stat().st_mtime)
                        if name=='verification' else sorted([*run.glob(name+'.attempt-*.events.jsonl'),*(run.glob('single-review.events.jsonl') if name=='head-exploration' else [])]))
            if candidates:entry['events_tail']=tail(candidates[-1],24000)
        stage_data[name]=entry
    return {'id':ident,'job':job,'request':request,'metadata':meta,'state':state,'summary':stats,
            'report':report,'verification':verified,'stages':stage_data,'console':console}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args): pass
    def send(self, code, payload, kind='application/json; charset=utf-8'):
        raw=payload if isinstance(payload,bytes) else json.dumps(payload,ensure_ascii=False).encode()
        self.send_response(code);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(raw)))
        self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Content-Security-Policy',"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers();self.wfile.write(raw)
    def authorized(self):
        host=self.headers.get('Host','')
        origin=self.headers.get('Origin')
        return (host in (f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}')
                and (not origin or origin in (f'http://127.0.0.1:{self.server.server_port}',f'http://localhost:{self.server.server_port}'))
                and secrets.compare_digest(self.headers.get('X-Dashboard-Token',''),TOKEN))
    def do_GET(self):
        path=urllib.parse.urlsplit(self.path).path
        if path=='/favicon.ico':self.send(204,b'','image/x-icon');return
        if path=='/' and self.headers.get('Host','') in (f'127.0.0.1:{self.server.server_port}',f'localhost:{self.server.server_port}'):
            self.send(200,HTML.read_text().replace('__DASHBOARD_TOKEN__',TOKEN).encode(),'text/html; charset=utf-8');return
        if not self.authorized():self.send(403,{'error':'请求未授权'});return
        try:
            if path=='/api/config':
                config=read(ROOT/'config/models.json',{});models=[{'provider':p,'model':m['id'],'thinking_supported':supports_thinking_switch(p,m['id']),'model_key_available':bool(os.environ.get(provider_key_env(x) or '') if provider_key_env(x) else x.get('apiKey'))} for p,x in config.get('providers',{}).items() for m in x.get('models',[]) if m.get('id')]
                examples=[read(x) for x in (ROOT/'examples').glob('mr-*.json')]
                self.send(200,{'repo':DEFAULT_REPO,'models':models,'model_key_available':bool(os.environ.get('HAIER_MODEL_API_KEY')),'examples':[x for x in examples if isinstance(x,dict)]});return
            if path=='/api/runs':self.send(200,{'runs':list_runs()});return
            if path=='/api/repository-agents':
                repo=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get('repo',[''])[0]
                root,agents,supplements=agent_catalog.read_settings(repo);self.send(200,{'repo':root,'agents':agents,'builtins':agent_catalog.BUILTINS,'supplements':supplements,'role_defaults':agent_catalog.ROLE_DEFAULTS,'policy':agent_catalog.COMMON_POLICY,'document_defaults':agent_catalog.default_documents(agents),'documents':agent_catalog.read_document_settings(root,agents),'disabled_builtins':agent_catalog.read_disabled_builtins(root)});return
            if path.startswith('/api/runs/'):
                self.send(200,details(urllib.parse.unquote(path[len('/api/runs/'):])));return
            self.send(404,{'error':'不存在'})
        except (ValueError,OSError) as exc:self.send(400,{'error':str(exc)})
    def do_POST(self):
        if not self.authorized():self.send(403,{'error':'请求未授权'});return
        try:
            size=int(self.headers.get('Content-Length','0'))
            if size<=0 or size>100000:raise ValueError('请求大小无效')
            data=json.loads(self.rfile.read(size))
            path=urllib.parse.urlsplit(self.path).path
            if path=='/api/mr':self.send(200,load_mr(data.get('repo',''),data.get('url',''),data.get('gitlab_token','')));return
            if path=='/api/repository-agents':
                root,agents=agent_catalog.save_repo(data.get('repo',''),data.get('agents'),data.get('supplements'),data.get('documents'),data.get('disabled_builtins'));_,_,supplements=agent_catalog.read_settings(root);self.send(200,{'repo':root,'agents':agents,'builtins':agent_catalog.BUILTINS,'supplements':supplements,'role_defaults':agent_catalog.ROLE_DEFAULTS,'policy':agent_catalog.COMMON_POLICY,'document_defaults':agent_catalog.default_documents(agents),'documents':agent_catalog.read_document_settings(root,agents),'disabled_builtins':agent_catalog.read_disabled_builtins(root)});return
            if path=='/api/runs':self.send(202,{'id':'d-'+start_job(data)});return
            m=re.fullmatch(r'/api/runs/d-([0-9a-f]{16})/stop',path)
            if m:stop_job(m.group(1));self.send(202,{'status':'stopping'});return
            m=re.fullmatch(r'/api/runs/d-([0-9a-f]{16})/restart-verification',path)
            if m:raise ValueError('候选复核已停用，历史结果仍可查看')
            m=re.fullmatch(r'/api/runs/d-([0-9a-f]{16})/resume',path)
            if m:self.send(202,{'id':'d-'+start_job(data,m.group(1))});return
            self.send(404,{'error':'不存在'})
        except (ValueError,TypeError,KeyError,OSError,subprocess.TimeoutExpired,json.JSONDecodeError) as exc:self.send(400,{'error':str(exc)})


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--port',type=int,default=8765);args=parser.parse_args()
    JOBS.mkdir(mode=0o700,parents=True,exist_ok=True);MANAGED.mkdir(mode=0o700,parents=True,exist_ok=True)
    server=ThreadingHTTPServer(('127.0.0.1',args.port),Handler)
    print(f'MR Review 控制台：http://127.0.0.1:{server.server_port}',flush=True)
    server.serve_forever()

if __name__=='__main__':main()
