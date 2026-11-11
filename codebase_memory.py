"""Snapshot-scoped Codebase Memory index preparation for MR review."""
import hashlib
import os
import pathlib
import subprocess
from runtime import decode_object, run_process
import verify_review

ROOT=pathlib.Path(__file__).resolve().parent
BINARY=ROOT/'.tools/codebase-memory-mcp-0.12.1/codebase-memory-mcp'
CACHE=ROOT/'.tools/codebase-memory-cache'
VERSION='0.12.1'
EXT=ROOT/'extensions/codebase-memory.js'
TOOLS=('search_graph','trace_path','query_graph','get_graph_schema','get_architecture','get_code_snippet','get_file_outline','search_code','check_index_coverage','index_status','detect_changes')

def binary_signature():
    if not BINARY.is_file(): raise ValueError('Codebase Memory binary is not installed')
    return hashlib.sha256(BINARY.read_bytes()).hexdigest()

def project_name(meta, version):
    return 'mr_'+meta['run_id']+'_'+version

def environment(env, root, project):
    return {**env, 'CBM_CACHE_DIR':str(CACHE), 'CBM_ALLOWED_ROOT':str(root),
            'MR_CBM_BINARY':str(BINARY), 'MR_CBM_PROJECT':project,
            'MR_CBM_ROOT':str(root), 'MR_CBM_CACHE':str(CACHE)}

def command(args, env, timeout):
    p=run_process([str(BINARY),*args],env=env,timeout=timeout,text=True,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
    if p.returncode: raise RuntimeError('Codebase Memory failed: '+p.stderr[-2000:])
    return decode_object(p.stdout)

def build(meta, args, env):
    if not BINARY.is_file() or not EXT.is_file(): raise ValueError('Codebase Memory executable or extension is unavailable')
    roots=[('head',pathlib.Path(meta['worktree']),meta['head_sha'])]
    if meta.get('merge_worktree'): roots.append(('merge',pathlib.Path(meta['merge_worktree']),meta['merge_commit_sha']))
    results={}
    for name,root,sha in roots:
        errors=verify_review.snapshot_errors(root,sha)
        if errors: raise ValueError('; '.join(errors))
        project=project_name(meta,name); local=environment(env,root,project)
        indexed=command(['cli','index_repository','--repo-path',str(root),'--name',project,'--mode','fast'],local,args.index_timeout)
        status=command(['cli','index_status','--project',project,'--format','json'],local,args.index_timeout)
        if indexed.get('status')!='indexed' or indexed.get('project')!=project or status.get('status')!='ready' or status.get('root_path')!=str(root):
            raise ValueError('Codebase Memory index incomplete or belongs to another snapshot')
        errors=verify_review.snapshot_errors(root,sha)
        if errors: raise ValueError('; '.join(errors))
        results[name]={'project':project,'snapshot_sha':sha,'root':str(root),'index':indexed,'status':status}
    return results
