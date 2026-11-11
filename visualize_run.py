#!/usr/bin/env python3
"""Create an offline, evidence-labeled visualization of a recorded MR review."""
import argparse, collections, html, json, pathlib, re, subprocess
from runtime import run_process
import verify_review

p = argparse.ArgumentParser(description=__doc__)
p.add_argument('run_dir', type=pathlib.Path)
p.add_argument('--output', type=pathlib.Path, required=True)
p.add_argument('--verification', type=pathlib.Path, help='Directory containing verified-review.json; defaults to run_dir/verification')
a = p.parse_args(); run = a.run_dir.resolve()
meta = json.loads((run/'metadata.json').read_text()); stats = json.loads((run/'run.json').read_text())
repo = pathlib.Path(meta.get('repo') or meta['worktree'])
files=set();tracked_available=False
for ref in (meta['head_sha'],meta['base_sha'],meta['baselines']['diff_base_sha'],meta['baselines'].get('merge_tree_sha')):
    if not ref:continue
    try:
        listing=run_process(['git','-C',str(repo),'ls-tree','-rz','--name-only',ref],stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=60)
        if listing.returncode==0: files.update(x for x in listing.stdout.split('\0') if x);tracked_available=True
    except (OSError,subprocess.TimeoutExpired):pass
changes=verify_review.changed_paths(repo,meta['baselines']['diff_base_sha'],meta['head_sha'])
changed={path for entry in changes.values() for path in (entry['base_path'],entry['head_path'])}
files |= changed
# Match exact tracked paths as substrings, with path boundaries to avoid confusing suffixes.
path_pattern = re.compile(r'(?<![\w./-])(?:'+'|'.join(re.escape(x) for x in sorted(files,key=len,reverse=True))+r')(?![\w./-])') if files else None
records = {}; order=[]
for line in (run/'events.jsonl').open():
    try: e=json.loads(line)
    except json.JSONDecodeError: continue
    if not isinstance(e,dict):continue
    kind=e.get('type'); ident=e.get('toolCallId')
    if kind == 'tool_execution_start':
        obj={'id':ident,'tool':e.get('toolName',''),'args':e.get('args',{}),'phase':e.get('phase'),'snapshot':e.get('snapshot'),'paths':set(),'read':set(),'error':None,'search':[]}
        records[ident]=obj; order.append(obj)
    elif kind == 'tool_execution_end' and ident in records:
        obj=records[ident]; obj['error']=bool(e.get('isError'))
        obj['result_text']='\n'.join(c.get('text','') for c in e.get('result',{}).get('content',[]) if isinstance(c,dict) and c.get('type')=='text')[:200000]
filemap = collections.defaultdict(lambda: {'calls':[], 'read':False})
for n,obj in enumerate(order,1):
    args=obj['args']; argtext=json.dumps(args,ensure_ascii=False); result=obj.pop('result_text','')
    # Ignore the skill source: it contains example paths rather than repository search results.
    if obj['tool']=='read' and str(args.get('path','')).endswith('/SKILL.md'): result=''
    if path_pattern:
        obj['paths'].update(path_pattern.findall(argtext)); obj['paths'].update(path_pattern.findall(result))
    if obj['tool']=='read' and obj['error'] is False:
        raw=args.get('path',''); root=meta.get('merge_worktree') if obj.get('snapshot')=='merge' else meta['worktree']
        relative=str(raw).removeprefix(str(root)+'/')
        if relative in files: obj['read'].add(relative); obj['paths'].add(relative)
    cmd=str(args.get('command',''))
    obj['search']=[name for name,pat in [('rg',r'\brg\b'),('grep',r'\bgrep\b'),('git diff',r'\bgit\s+diff\b'),('ast-grep',r'\b(?:ast-grep|sg)\b'),('tsc',r'\btsc\b'),('CodeGraph CLI',r'\bcodegraph\b')] if re.search(pat,cmd)]
    if obj['tool'] in ('grep','codegraph_explore','find'): obj['search'].append(obj['tool'])
    for path in obj['paths']:
        filemap[path]['calls'].append(n)
        if path in obj['read']: filemap[path]['read']=True
    obj['paths']=sorted(obj['paths']); obj['read']=sorted(obj['read']); obj['number']=n
for path in changed: filemap[path]
findings=[]; partial=False
for filename in ('review.json','partial-findings.json'):
    if (run/filename).exists():
        report=json.loads((run/filename).read_text()); findings=report.get('findings',[]); partial=filename.startswith('partial'); break
for f in findings:
    if isinstance(f,dict) and f.get('file'): filemap[f['file']]
summary=[]
for name,item in sorted(filemap.items()):
    summary.append({'path':name,'changed':name in changed,'read':item['read'],'calls':item['calls'],'findings':sum(1 for f in findings if isinstance(f,dict) and f.get('file')==name)})
verification_dir=a.verification or run/'verification'
verified=json.loads((verification_dir/'verified-review.json').read_text()) if (verification_dir/'verified-review.json').exists() else None
if verified is not None:
    if partial or not (run/'review.json').exists():
        raise ValueError('verification cannot be attached without the complete candidate report')
    source=json.loads((run/'review.json').read_text())
    expected={'mr':meta['url'],
              'snapshot':{'head_sha':meta['head_sha'],'diff_base_sha':meta['baselines']['diff_base_sha'],
                          'target_sha':meta['base_sha'],'merge_tree_sha':meta['baselines'].get('merge_tree_sha')},
              'findings':[{'id':f'C{i:04d}','candidate':candidate} for i,candidate in enumerate(source['findings'],1)],
              'unconfirmed_risks':source['unconfirmed_risks']}
    if verify_review.review_fingerprint(verified)!=verify_review.review_fingerprint(expected):
        raise ValueError('verification does not match this MR, snapshot, candidates and risks')
data={'meta':meta,'stats':{'elapsed_seconds':stats.get('elapsed_seconds'),'tool_counts':stats.get('tool_counts',{}),'graph_tool_succeeded':stats.get('graph_tool_succeeded'),'stop_reasons':stats.get('stop_reasons',[]),'validation_errors':stats.get('validation_errors',[])},'files':summary,'changedFileCount':len(changes),'calls':order,'findings':findings,'partial':partial,'trackedAvailable':tracked_available,'verification':verified,'stages':json.loads((run/'state.json').read_text()).get('stages',{}) if (run/'state.json').exists() else {},'scope':stats.get('scope',{})}
template = '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>MR 评审过程</title><style>
:root{color-scheme:light;--ink:#18283a;--muted:#5f7183;--line:#dce5eb;--accent:#127965}*{box-sizing:border-box}body{margin:0;background:#f3f7f7;color:var(--ink);font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}main{max-width:1320px;margin:auto;padding:32px 24px 70px}h1{margin:0;font-size:30px}h2{font-size:19px;margin:0 0 12px}.sub{color:var(--muted);margin:6px 0 18px}.alert{padding:14px 17px;background:#fff5db;border:1px solid #efd894;border-radius:10px;margin-bottom:18px}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:18px 0}.card,section{background:white;border:1px solid var(--line);border-radius:12px;padding:18px}.number{font-size:25px;font-weight:700;color:var(--accent)}.label,.muted{color:var(--muted);font-size:13px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}.wide{grid-column:1/-1}input,select{border:1px solid #cbd9df;border-radius:7px;padding:9px;font:inherit}input{width:min(100%,400px)}select{margin-left:6px}.scroll{max-height:550px;overflow:auto;margin-top:12px}table{border-collapse:collapse;width:100%;font-size:13px}td,th{text-align:left;padding:8px;border-bottom:1px solid #edf1f3;vertical-align:top}th{position:sticky;top:0;background:white}.path{overflow-wrap:anywhere;font-family:ui-monospace,monospace}.badge{display:inline-block;background:#e8f4f0;color:#116854;padding:2px 7px;border-radius:5px;margin-right:4px;font-size:12px}.grey{background:#eef1f4;color:#536678}.item{border-bottom:1px solid #edf1f3;padding:10px 0}.item summary{cursor:pointer;overflow-wrap:anywhere}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#f3f6f7;padding:10px;border-radius:6px;font-size:12px;max-height:220px;overflow:auto}.muted{margin:7px 0}@media(max-width:750px){.grid{grid-template-columns:1fr}.wide{grid-column:auto}main{padding:20px 14px}}
</style></head><body><main><h1>MR 评审过程</h1><div class="sub" id="subtitle"></div><div class="alert" id="alert"></div><div class="cards" id="cards"></div><div class="grid"><section class="wide"><h2>文件范围与扩展线索</h2><div class="muted">“日志提及”包括工具参数或返回结果中出现的文件，不代表模型已阅读或完成审查。“read 工具读取”仅统计成功的 read 调用；shell 读取另见工具轨迹，不据此推算覆盖率。</div><input id="search" placeholder="按文件路径搜索"><select id="filter"><option value="all">全部文件</option><option value="changed">MR 变更文件</option><option value="outside">diff 外提及 / 发现</option><option value="read">read 工具读取</option><option value="finding">有候选发现</option></select><div class="scroll"><table><thead><tr><th>文件</th><th>范围</th><th>read 工具读取</th><th>关联调用编号</th><th>发现</th></tr></thead><tbody id="files"></tbody></table></div></section><section><h2>工具调用时间线</h2><div class="muted">按工具开始顺序排列；调用可能并行。shell 内的 rg、git diff 等根据命令识别。</div><div id="timeline" class="scroll"></div></section><section><h2>评审发现</h2><div class="muted" id="finding-note"></div><div id="findings" class="scroll"></div></section></div></main><script>
const DATA=__DATA__;const $=id=>document.getElementById(id);function el(tag,text,cls){let x=document.createElement(tag);if(text!==undefined)x.textContent=text;if(cls)x.className=cls;return x}function badge(text,cls){return el('span',text,'badge '+(cls||''))}
$('subtitle').textContent=(DATA.meta.url||'MR')+' · '+(DATA.meta.model||'')+' · head '+(DATA.meta.head_sha||'').slice(0,12);const stops=DATA.stats.stop_reasons||[];$('alert').textContent=DATA.partial||stops.at(-1)==='length'?'评审未完成：最终输出被截断。下方发现只是未经人工验证的候选项，文件范围也不能视为完整覆盖。':'文件和工具轨迹来自运行日志；请结合原始证据核查，出现文件不代表已完成审查。';if(!DATA.trackedAvailable)$('alert').append(' 未找到固定快照的仓库文件清单，diff 外文件识别可能不完整。');
const mentioned=DATA.files.filter(f=>f.calls.length).length, outside=DATA.files.filter(f=>!f.changed&&f.calls.length).length;for(const [v,l] of [[DATA.changedFileCount,'MR 变更文件'],[mentioned,'日志提及文件'],[outside,'diff 外提及文件'],[DATA.calls.length,'工具调用'],[DATA.findings.length,DATA.partial?'候选发现（不完整）':'报告发现'],[DATA.stats.elapsed_seconds+' 秒','评审耗时']]){let c=el('div',undefined,'card');c.append(el('div',String(v),'number'),el('div',l,'label'));$('cards').append(c)}
function files(){let body=$('files');body.replaceChildren();let q=$('search').value.toLowerCase(),filter=$('filter').value;for(const f of DATA.files){if(!f.path.toLowerCase().includes(q)||filter==='changed'&&!f.changed||filter==='outside'&&(f.changed||(!f.calls.length&&!f.findings))||filter==='read'&&!f.read||filter==='finding'&&!f.findings)continue;let tr=el('tr');for(const v of [f.path,f.changed?'MR 变更':'diff 外',f.read?'是':'未确认',f.calls.length?f.calls.join('、'):'—',f.findings||'—'])tr.append(el('td',String(v)));tr.firstChild.className='path';body.append(tr)}}$('search').oninput=files;$('filter').onchange=files;files();
for(const c of DATA.calls){let d=el('details',undefined,'item'),s=el('summary');s.append(badge('#'+c.number),document.createTextNode((c.phase||'历史阶段')+' / '+(c.snapshot||'未知版本')+' / '+c.tool+' '));for(const k of c.search)s.append(badge(k,'grey'));if(c.error)s.append(badge('工具报错'));d.append(s,el('pre',JSON.stringify(c.args,null,2)),el('div',c.paths.length?'日志中出现：'+c.paths.join('、'):'未识别仓库文件','muted'));$('timeline').append(d)}
$('finding-note').textContent=DATA.partial?'以下为截断响应中提取的候选发现，尚未人工核实。':DATA.verification?'包含独立模型复核；所有分类仍须人工确认。':'以下为模型候选发现，需人工核实。';for(const [i,f] of DATA.findings.entries()){let v=DATA.verification?.findings?.find(x=>x.id==='C'+String(i+1).padStart(4,'0'));let d=el('details',undefined,'item'),s=el('summary');s.append(badge(f.severity||'未评级'));if(v)s.append(badge(({confirmed:'模型认为成立',needs_validation:'待验证',preexisting:'已有问题',rejected:'不支持'})[v.classification]||v.classification,'grey'));s.append(document.createTextNode((v?.model_verdict?.corrected_title||f.title||'未命名发现')+' · '+(f.file||'')+':'+(f.line||'')));d.append(s);if(v){d.append(el('strong','独立复核（未经人工确认）'),el('pre',JSON.stringify({verdict:v.model_verdict,automatic_checks:v.automatic_checks},null,2)))}for(const [key,label] of [['what_changed','变更'],['what_is_affected','影响'],['expansion_trace','扩展轨迹'],['evidence','证据']])if(f[key]){d.append(el('strong',label),el('pre',typeof f[key]==='string'?f[key]:JSON.stringify(f[key],null,2)))}$('findings').append(d)}
let stages=el('section',undefined,'wide');stages.append(el('h2','阶段状态与耗时'),el('pre',JSON.stringify({stages:DATA.stages,scope:DATA.scope,completion:DATA.verification?.completion},null,2)),el('div','流程结束、结构有效、风险闭合和人工确认分别记录；工具次数不证明探索完整。','muted'));document.querySelector('.grid').prepend(stages);if(DATA.verification){let section=el('section',undefined,'wide');section.append(el('h2','独立复核过程'),el('div','复核调用来自新的 Pi 会话；自动检查不等于人工确认。','muted'));for(const b of DATA.verification.batches||[]){let detail=el('details',undefined,'item');detail.append(el('summary',b.batch+' · '+b.candidate_ids.join('、')+' · '+b.elapsed_seconds+' 秒 · '+(b.errors.length?'批次未完成':'已完成')));for(const c of b.tool_calls||[])detail.append(el('pre',c.tool+' '+JSON.stringify(c.args,null,2)));section.append(detail)}document.querySelector('.grid').append(section);let risks=el('section',undefined,'wide');risks.append(el('h2','原始未确认风险'));for(const r of DATA.verification.unconfirmed_risks||[]){let d=el('details',undefined,'item');d.append(el('summary',r.file||'未命名风险'),el('pre',JSON.stringify(r,null,2)));risks.append(d)}document.querySelector('.grid').append(risks)}
</script></body></html>'''
safe=json.dumps(data,ensure_ascii=False,separators=(',',':')).replace('<','\\u003c').replace('>','\\u003e').replace('&','\\u0026')
a.output.parent.mkdir(parents=True,exist_ok=True); a.output.write_text(template.replace('__DATA__',safe)); a.output.chmod(0o600); print(f'Created {a.output}: {len(summary)} files, {len(order)} calls, {len(findings)} findings')
