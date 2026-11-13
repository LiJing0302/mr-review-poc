"""Collect graph query evidence for a fixed commit in an isolated temporary clone.

The files are raw observations, never automatic correctness labels. Pagination
and semantic relationships still require inspection and human adjudication.
"""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from runtime import write_json

ROOT=Path(__file__).resolve().parent
CODEGRAPH=ROOT/'node_modules/.bin/codegraph'
CBM=ROOT/'.tools/codebase-memory-mcp-0.12.1/codebase-memory-mcp'

@contextmanager
def temporary_workspace(results):
    # CBM can finish a small asynchronous cache write just after its CLI exits.
    # Retry deletion of this collector-owned directory without losing results.
    path=Path(tempfile.mkdtemp(prefix='mr-graph-benchmark-'))
    try:
        yield path
    finally:
        error=None
        for _ in range(5):
            try:
                if path.exists():shutil.rmtree(path)
                error=None;break
            except OSError as exc:
                error=exc;time.sleep(0.2)
        if error is not None:
            results['cleanup_warning']='临时目录未能清理：'+str(path)


def run(command, cwd, env, timeout, output):
    started=time.monotonic()
    try:
        proc=subprocess.run([str(x) for x in command],cwd=cwd,env=env,capture_output=True,
                            text=True,timeout=timeout)
        result={'exit_code':proc.returncode,'timed_out':False,'stdout':proc.stdout,'stderr':proc.stderr}
    except subprocess.TimeoutExpired as error:
        def text(value):return value.decode(errors='replace') if isinstance(value,bytes) else value or ''
        result={'exit_code':None,'timed_out':True,'stdout':text(error.stdout),'stderr':text(error.stderr)}
    result['elapsed_seconds']=round(time.monotonic()-started,3)
    write_json(output,result)
    return result


def query_symbol(backend, symbol, clone, local, timeout, folder):
    artifacts=[];seen_cursors=set();cursor=None;rows=0;page_state='unknown'
    limits=(5,20,100,500) if backend=='codegraph' else (5,)*20
    for page,limit in enumerate(limits,1):
        command=([CODEGRAPH,'callers',symbol,'--path',clone,'--limit',str(limit),'--json'] if backend=='codegraph'
                 else [CBM,'cli','trace_path','--project','benchmark','--function-name',symbol,
                       '--direction','inbound','--depth','1','--limit',str(limit),'--format','json'])
        if cursor: command+=['--cursor',cursor]
        filename=symbol+'.json' if page==1 else f'{symbol}.page-{page:03d}.json'
        item=run(command,clone,local,timeout,folder/filename)
        artifacts.append(filename)
        if item['exit_code']!=0:page_state='query_failed';break
        try: data=json.loads(item['stdout'])
        except ValueError:break
        if not isinstance(data,dict):break
        if backend=='codegraph':
            if type(data.get('truncated')) is not bool:break
            if not data['truncated'] and not any(x.get('truncated') for x in data.get('definitions',[]) if isinstance(x,dict)):
                page_state='complete';break
            page_state='truncated'
        else:
            callers=data.get('callers')
            if not isinstance(callers,dict) or not isinstance(callers.get('groups'),list):break
            rows+=sum(len(g.get('rows',[])) for g in callers['groups'] if isinstance(g,dict) and isinstance(g.get('rows'),list))
            next_cursor=data.get('next_cursor')
            if data.get('has_more') is True:
                if not isinstance(next_cursor,str) or not next_cursor or next_cursor in seen_cursors:
                    page_state='invalid_cursor';break
                seen_cursors.add(next_cursor);cursor=next_cursor;page_state='truncated';continue
            total=data.get('callers_total')
            if (not data.get('truncated') and data.get('callers_total_relation')=='eq' and
                    type(total) is int and total==rows):page_state='complete'
            else:page_state='unknown'
            break
    return {'symbol':symbol,'artifacts':artifacts,'pagination':page_state}


def collect(repo, reference, output, timeout=180):
    symbols=reference.get('symbols')
    if not isinstance(symbols,list) or not symbols or any(not isinstance(x,str) or not x.strip() or '/' in x or '\\' in x or x in ('.','..') for x in symbols) or len(set(symbols))!=len(symbols):
        raise ValueError('reference requires unique query symbols')
    output=Path(output)
    output.mkdir(parents=True,exist_ok=False)
    sha=reference['head']; repo=Path(repo).resolve();env=dict(os.environ)
    results={'head':sha,'raw_only':True,'backends':{},
             'notice':'原始查询供人工标注；单页、同名命中或图缺失均不能单独证明关系正确或不存在。'}
    with temporary_workspace(results) as base:
        clone=base/'repo';cache=base/'cbm-cache';cache.mkdir()
        cloning=run(['git','clone','--quiet','--shared','--no-checkout',repo,clone],base,env,timeout,output/'clone.json')
        if cloning['exit_code']!=0:raise RuntimeError('isolated clone failed; see clone.json')
        checkout=run(['git','checkout','--quiet','--detach',sha],clone,env,timeout,output/'checkout.json')
        if checkout['exit_code']!=0:raise RuntimeError('fixed checkout failed; see checkout.json')
        current=subprocess.run(['git','rev-parse','HEAD'],cwd=clone,capture_output=True,text=True,check=True).stdout.strip()
        if current!=sha:raise ValueError('checkout does not match reference')
        for backend in ('codegraph','codebase_memory'):
            folder=output/backend;folder.mkdir();local=dict(env)
            if backend=='codegraph':
                index=[CODEGRAPH,'init','--yes',clone]
                status=[CODEGRAPH,'status','--json',clone]
            else:
                local.update(CBM_CACHE_DIR=str(cache),CBM_ALLOWED_ROOT=str(clone))
                index=[CBM,'cli','index_repository','--repo-path',clone,'--name','benchmark','--mode','fast']
                status=[CBM,'cli','index_status','--project','benchmark','--format','json']
            try:
                build=run(index,clone,local,timeout,folder/'index.json')
                info=run(status,clone,local,timeout,folder/'status.json') if build['exit_code']==0 else None
                verified=False
                if info and info['exit_code']==0:
                    try:
                        state=json.loads(info['stdout'])
                        if backend=='codegraph':
                            graph_state=state.get('index') or {}
                            verified=(state.get('initialized') is True and graph_state.get('state')=='complete'
                                      and graph_state.get('pendingRefs')==0 and not state.get('worktreeMismatch')
                                      and Path(state.get('projectPath','')).resolve()==clone.resolve())
                        else:
                            verified=(state.get('status')=='ready' and state.get('project')=='benchmark'
                                      and Path(state.get('root_path','')).resolve()==clone.resolve())
                    except (ValueError,TypeError,AttributeError):pass
                observations=[]
                if build['exit_code']==0 and verified:
                    for symbol in symbols:
                        observations.append(query_symbol(backend,symbol,clone,local,timeout,folder))
                results['backends'][backend]={'index_exit_code':build['exit_code'],
                    'status_exit_code':info['exit_code'] if info else None,'index_verified':verified,'queries':observations}
            except OSError as error:
                results['backends'][backend]={'error':str(error),'queries':[]}
        after=subprocess.run(['git','rev-parse','HEAD'],cwd=clone,capture_output=True,text=True,check=True).stdout.strip()
        dirty=subprocess.run(['git','diff','--quiet','HEAD','--'],cwd=clone).returncode!=0
        results['snapshot_verified_after']=after==sha and not dirty
    write_json(output/'collection.json',results)
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',required=True);parser.add_argument('--reference',required=True)
    parser.add_argument('--output',required=True);parser.add_argument('--timeout',type=int,default=180)
    args=parser.parse_args()
    if args.timeout<1:parser.error('timeout must be positive')
    result=collect(args.repo,json.loads(Path(args.reference).read_text()),args.output,args.timeout)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    if not result.get('snapshot_verified_after') or any(not x.get('index_verified') for x in result['backends'].values()):
        raise SystemExit(2)


if __name__=='__main__':main()
