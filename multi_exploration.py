"""Dispatch a diff review and run bounded, independent exploration sessions."""
import collections
import copy
from concurrent.futures import as_completed
import hashlib
import hmac
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import pathlib
import re
import signal
import subprocess
import sys
import threading
import time

import agent_catalog
import codebase_memory
import exploration
import planner_input
import risk_aggregation
import review_preflight
import review_budget
from task_scheduler import PriorityScheduler
import clue_aggregation
import exploration_protocol
from task_evidence import EvidenceStore
import verify_review
from runtime import ProcessRegistry, digest, run_process, write_json


def model_error_summary(agent_errors):
    """Expose actionable HTTP failures without copying provider response bodies."""
    for error in agent_errors:
        if not isinstance(error,str): continue
        match=re.match(r'^\s*(\d{3})\s*:\s*(.*)$',error,re.DOTALL)
        if not match: continue
        status=int(match.group(1));code=None
        try:
            body=json.loads(match.group(2))
            if isinstance(body,dict):
                nested=body.get('error') if isinstance(body.get('error'),dict) else body
                code=nested.get('code')
        except (ValueError,TypeError): pass
        if status==403 and code=='AccessDenied.Unpurchased':
            return '模型服务返回 HTTP 403（AccessDenied.Unpurchased）：请核对 API Key 对应的账号，以及该账号是否已购买或开通所选模型的使用权限。'
        advice={400:'请检查模型配置及请求参数。',401:'请检查模型 API Key 和所选供应商是否匹配。',
                403:'请检查所选模型的使用权限和服务开通状态。',429:'请检查模型服务的限流或配额。'}.get(status,
                '请检查模型服务状态和请求配置。')
        return f'模型服务返回 HTTP {status}：{advice}'
    return 'response failed or incomplete'


def normalize_task(task):
    task=copy.deepcopy(task)
    if isinstance(task,dict) and isinstance(task.get('parent_task_id'),str) and not task['parent_task_id'].strip():
        task.pop('parent_task_id')
    return task


def same_dispatch(attempt, task):
    return bool(attempt.get('id')) and all(attempt.get(k)==task.get(k) for k in ('id','direction_id','question'))


def task_errors(tasks, directions, changed_files=None, packet=None, pages_read=None, evidence=None):
    if not isinstance(tasks,list): return ['tasks must be an array']
    ids=set(); clue_ids=set(); allowed={x['id'] for x in directions}
    for task in tasks:
        if not isinstance(task,dict): return ['invalid exploration task']
        ident=task.get('id'); direction=task.get('direction_id')
        if not isinstance(ident,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}',ident) or ident in ids: return ['invalid or duplicate task ID']
        parent=task.get('parent_task_id')
        if parent is not None and (not isinstance(parent,str) or parent not in ids): return ['parent_task_id must reference an earlier dispatched task']
        ids.add(ident)
        if task.get('priority','normal') not in ('high','normal','low'): return ['invalid task priority']
        if direction not in allowed: return ['unknown direction']
        for key in ('question','change_file','change_location','change_fact','potential_impact','evidence','scope','stop_condition'):
            if not isinstance(task.get(key),str) or not task[key].strip() or len(task[key])>4000:return ['missing task '+key]
        if not verify_review.valid_path(task['change_file']): return ['invalid task path']
        if changed_files is not None and task['change_file'] not in changed_files: return ['task path is not an MR change']
        assigned=task.get('clues')
        if not isinstance(assigned,list) or not assigned: return ['task clues must be a non-empty array']
        for item in assigned:
            if not isinstance(item,dict): return ['invalid clue']
            cid=item.get('id')
            if not isinstance(cid,str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}',cid) or cid in clue_ids: return ['invalid or duplicate clue ID']
            clue_ids.add(cid)
            for key in ('known_fact','hypothesis','question','potential_impact','stop_condition'):
                if not isinstance(item.get(key),str) or not item[key].strip() or len(item[key])>4000: return ['missing clue '+key]
        refs=task.get('diff_refs')
        if not isinstance(refs,list) or not 1<=len(refs)<=8: return ['diff_refs must contain 1 to 8 read diff references']
        for ref in refs:
            if not isinstance(ref,dict) or not isinstance(ref.get('file'),str) or type(ref.get('page')) is not int: return ['invalid diff reference']
            if changed_files is not None and ref['file'] not in changed_files: return ['diff reference is not an MR change']
            if packet is not None:
                if ref['page'] not in pages_read or ref['page']<1 or ref['page']>packet['page_count']: return ['diff reference page was not read']
                section=evidence.diffs.get(ref['file']) if evidence else None
                page=packet['pages'][ref['page']-1]
                start=evidence.diff_text.find(section) if section else -1
                if start<0 or start>=page['end_char'] or start+len(section)<=page['start_char']: return ['diff reference file is not on the cited page']
        if not any(ref['file']==task['change_file'] for ref in refs): return ['diff_refs must include the task change_file']
    return []


def append_clues(request, submitted, evidence, progress, directions, changed_files, packet, pages_read):
    """Append only while the caller holds both the progress and evidence locks."""
    target=next((t for t in submitted if t['id']==request.get('task_id')),None)
    if target is None: raise ValueError('unknown exploration task')
    record=evidence.tasks[target['id']]
    if record['status']!='active': raise ValueError('任务已关闭；请另行派发关联补充任务')
    additions=request.get('clues');refs=request.get('diff_refs')
    if not isinstance(additions,list) or not additions or not isinstance(refs,list) or not refs: raise ValueError('缺少追加线索或固定 diff 引用')
    candidate=copy.deepcopy(target);candidate['clues']+=copy.deepcopy(additions)
    candidate['diff_refs'] += [ref for ref in refs if ref not in candidate['diff_refs']]
    checks=[candidate if t['id']==target['id'] else t for t in submitted]
    errors=task_errors(checks,directions,changed_files,packet,pages_read,evidence)
    if errors: raise ValueError('; '.join(errors))
    target['clues'][:]=candidate['clues'];target['diff_refs'][:]=candidate['diff_refs']
    record['pending_clues'].extend([{**copy.deepcopy(clue),'diff_refs':copy.deepcopy(refs)} for clue in additions])
    record['appended_ids'].extend(x['id'] for x in additions)
    progress_task=next(t for t in progress['tasks'] if t['id']==target['id'])
    progress_task['clues']=copy.deepcopy(target['clues']);progress_task['diff_refs']=copy.deepcopy(target['diff_refs'])
    progress_task.setdefault('append_history',[]).append({'clue_ids':[x['id'] for x in additions],'diff_refs':copy.deepcopy(refs)})
    evidence._persist()
    return target['id']


def run(meta,args,env,graph_available,r):
    out=pathlib.Path(args.output_dir).resolve(); cwd=pathlib.Path(meta['worktree']); started=time.monotonic()
    registry=ProcessRegistry(); lock=threading.Lock(); progress={'planner':{'status':'running'},'tasks':[],'dispatch_attempts':[],'concurrency':meta['exploration_concurrency']}
    directions=meta['agent_catalog']['directions']; direction_by_id={d['id']:d for d in directions}
    progress_path=out/'exploration-progress.json'
    budget=review_budget.ShadowBudget(out/'budget-observation.json',meta.get('shadow_budget'))
    def save(): write_json(progress_path,progress)
    save()
    def interrupt(signum,frame):
        raise KeyboardInterrupt('exploration interrupted')
    def invoke(name,prompt,planner=False,task=None):
        path=out/(name+'.events.jsonl'); stderr=out/(name+'.stderr.log'); (out/(name+'.prompt.txt')).write_text(prompt)
        session=out/'pi-sessions'/name
        session.mkdir(parents=True,exist_ok=False,mode=0o700)
        cbm=meta['graph_backend']=='codebase_memory'
        cmd=[r.BIN/'node',r.PI,'--offline','--session-dir',str(session),'--no-extensions','--no-skills','--extension',verify_review.SEARCH_BOUNDS,'--extension',r.ROOT/'extensions/exploration-tool-output.js','--extension',r.ROOT/'extensions/thinking-mode.js','--extension',r.ROOT/'extensions/budget-observer.js']
        cmd+=['--no-context-files','--system-prompt',planner_input.SYSTEM_PROMPT if planner else exploration_protocol.WORKER_SYSTEM]
        if planner:cmd+=['--extension',r.ROOT/'extensions/dispatch-exploration.js']
        else:cmd+=['--extension',r.ROOT/'extensions/task-exploration.js']
        if graph_available and not planner:cmd+=['--extension','builtin:mcp','--extension',codebase_memory.EXT if cbm else r.EXT]
        active=('read_review_diff,record_diff_assessment,dispatch_exploration,append_exploration_clues' if planner else
                'check_task_updates,read_review_source,read_task_diff,search_review_references,shared_review_evidence,review_graph,record_finding,record_clue_result,record_risk,record_question,record_limitation,finish_recorded_exploration,finish_exploration,read,bash,grep,find,ls'+(',mcp__mr_cbm__*' if cbm and graph_available else ',codegraph_explore' if graph_available else ''))
        cmd+=['--provider',args.provider,'--model',args.model,'--tools',active,'--mode','json','-p',prompt]
        task_timeout=(getattr(args,'aggregate_exploration_timeout',args.exploration_timeout) if task and task['direction_id']=='impact_chain' else args.exploration_timeout)
        local={**env,'MR_REVIEW_TOOL_ARCHIVE':str(out/'tool-results'/name),
               'MR_BUDGET_ENDPOINT':dispatch_url.rsplit('/',1)[0]+'/budget',
               'MR_BUDGET_AGENT':'agent-1' if planner else task['id'],'MR_BUDGET_TOKEN':dispatch_token,
               'MR_BUDGET_FAILURE_LOG':str(out/(name+'.budget-failures.log'))}
        if planner:local.update(MR_DISPATCH_ENDPOINT=dispatch_url,MR_DISPATCH_TOKEN=dispatch_token,MR_PLANNER_TIMING=str(out/'agent-1.timing.jsonl'),MR_DISPATCH_FAILURES=str(out/'dispatch-transport-failures.jsonl'))
        else:local.update(MR_TASK_ENDPOINT=dispatch_url.rsplit('/',1)[0]+'/task/'+task['id'],MR_TASK_TOKEN=dispatch_token,MR_TASK_ROOT=str(cwd),MR_TASK_SCHEMA=str(out/'worker-output.schema.json'),MR_TASK_TIMING=str(out/(name+'.timing.jsonl')),MR_TASK_GRAPH_AVAILABLE='1' if graph_available else '0',MR_TASK_TIMEOUT=str(task_timeout),MR_TASK_WARNING_RATIO=str(getattr(args,'exploration_warning_ratio',0.8)))
        if cbm and not planner:local=codebase_memory.environment(local,cwd,codebase_memory.project_name(meta,'head'))
        begin=time.monotonic();errors=[];rc=0
        budget_agent='agent-1' if planner else task['id']
        budget.start_agent(budget_agent)
        try:
            with path.open('w') as events,stderr.open('w') as err:
                p=run_process(cmd,cwd=cwd,env=local,stdin=subprocess.DEVNULL,stdout=events,stderr=err,text=True,timeout=(900 if planner else task_timeout),registry=registry);rc=p.returncode
        except subprocess.TimeoutExpired:rc=124;errors.append('探索时间达到上限；本任务未完成，已保存证据')
        except (OSError,RuntimeError) as exc:rc=127;errors.append(str(exc))
        finally:budget.finish_agent(budget_agent)
        details,text=verify_review.read_pi_events(path);(out/(name+'.response.txt')).write_text(text+'\n')
        if rc:errors.append('Pi exited '+str(rc))
        closed = evidence.tasks[task['id']]['report'] if task else None
        if details['agent_errors'] or not details['stop_reasons'] or (details['stop_reasons'][-1]!='stop' and closed is None):
            errors.append(model_error_summary(details['agent_errors']))
        if closed is not None:
            details['raw_stop_reasons']=list(details['stop_reasons'])
            details['completion']='accepted_finish_exploration'
            details['stop_reasons'].append('stop')
            text=json.dumps(closed,ensure_ascii=False);(out/(name+'.response.txt')).write_text(text+'\n')
        report=None;fmt=None;initial_errors=[]
        if not errors:
            try:
                report=r.parse_exploration(text)
                if planner:write_json(out/(name+'.extracted.json'),report)
                if planner: errors.extend(r.schema_errors(report,planner_output_schema))
                errors.extend(r.validate_report({**report, 'unconfirmed_risks': []}))
                if task: errors.extend(exploration_protocol.worker_errors(report,evidence.tasks[task['id']]['delivered'],r,allow_extensions=evidence.tasks[task['id']].get('recorded_finish',False)))
                if task and closed is None: errors.append('task must close through finish_exploration; raw response retained')
            except (ValueError,TypeError) as exc:errors.append('invalid response: '+str(exc))
            if planner and errors:
                initial_errors=list(errors)
                # This request has no tools and only converts the saved source.
                # Missing task IDs can only come from actual runner records.
                budget.start_agent(budget_agent)
                try:
                    report,fmt=r.format_exploration(text,out,name,cwd,args,local,registry=registry,
                        planner=True,task_refs=True,output_schema=exploration_protocol.planner_schema(),
                        dispatched_tasks=[t['id'] for t in submitted])
                finally:
                    budget.finish_agent(budget_agent)
                errors=list(fmt.get('errors',[]))
                if not errors:
                    errors.extend(r.schema_errors(report,planner_output_schema))
                    errors.extend(r.validate_report({**report, 'unconfirmed_risks': []}))
                if errors:errors=['Agent 1 JSON提取/必需字段校验失败，格式化后仍未通过']+initial_errors+errors
            if planner and not errors:
                errors.extend(planner_input.reference_errors(report.get('tasks')))
        failure_log=pathlib.Path(local['MR_BUDGET_FAILURE_LOG'])
        if failure_log.exists():budget.note_telemetry_failures(budget_agent,len(failure_log.read_text().splitlines()))
        result={'id':name,'elapsed_seconds':round(time.monotonic()-begin,3),'exit_code':rc,'errors':errors,'events':path.name,'events_digest':hashlib.sha256(path.read_bytes()).hexdigest(),'report':report,'formatting':fmt,**details}
        if planner:
            result['structured_output']={'type':'prompt_then_extract_then_format',
                                         'schema_file':'agent-1.output.schema.json','schema_digest':digest(planner_output_schema)}
            result['output_validation']={'initial_errors':initial_errors,'formatting_attempted':fmt is not None,
                'status':'failed' if errors else 'formatted' if fmt is not None else 'extracted'}
        if task:
            result['timing']=planner_input.timing_summary(out/(name+'.timing.jsonl'))
            result['resolution']=(report or {}).get('resolution')
            result['stop_reason']='timeout' if rc==124 else 'error' if errors else 'finished'
            result['metrics']=planner_input.timing_summary(out/(name+'.timing.jsonl'))
            result['input']={'tools':['check_task_updates','read_review_source','read_task_diff','search_review_references','shared_review_evidence','review_graph','finish_exploration','read','bash','grep','find','ls']+(['mcp__mr_cbm__'+name for name in codebase_memory.TOOLS] if cbm and graph_available else []),'snapshot':meta['head_sha']}
        write_json(out/(name+'.phase.json'),result)
        return result
    input_data={'mr':{k:meta[k] for k in ('url','title','description','source_branch','target_branch')},'snapshots':verify_review.snapshot_refs(meta),'source_changes':list(verify_review.changed_paths(cwd,meta['baselines']['diff_base_sha'],meta['head_sha']).values()),'directions':directions}
    changed_files={x[k] for x in input_data['source_changes'] for k in ('base_path','head_path')}
    manifest=out/'head-exploration.input.json';write_json(manifest,input_data)
    problems=verify_review.snapshot_errors(cwd,meta['head_sha'])
    if problems:raise ValueError('; '.join(problems))
    preflight=review_preflight.inspect(cwd,meta['head_sha'],graph_available,meta['graph_backend'])
    write_json(out/'review-preflight.json',preflight)
    input_data['preflight']=preflight
    write_json(manifest,input_data)
    packet=planner_input.prepare((out/'mr.diff').read_text())
    write_json(out/'agent-1.diff-input.json',packet)
    pages_read={1}
    assessments={}
    write_json(out/'diff-coverage.json',planner_input.coverage(packet,pages_read,assessments))
    evidence=EvidenceStore(cwd,meta['head_sha'],(out/'mr.diff').read_text(),out,registry)
    write_json(out/'worker-output.schema.json',exploration_protocol.schema(True))
    planner_output_schema=exploration_protocol.planner_schema(allow_extensions=True)
    write_json(out/'agent-1.output.schema.json',planner_output_schema)
    common=exploration_protocol.prompt_contract(planner=True)
    backend_hint=('Codebase Memory 工具必须使用声明的完整名称：mcp__mr_cbm__search_graph 定位符号，mcp__mr_cbm__trace_path 查询调用关系，mcp__mr_cbm__search_code 搜索文本，mcp__mr_cbm__get_code_snippet 或 mcp__mr_cbm__get_file_outline 阅读代码。也可调用其他已声明的 mcp__mr_cbm__ 工具；禁止使用不带前缀的短名称。直接调用须使用本次固定 project，参数以工具声明为准。search_graph 的 query 与 semantic_query 互斥，即使值是空字符串或空数组也不得同时传入；只传当前查询需要的参数，不填无用的可选参数。例如文本查询传 {"project":"本次固定 project","query":"符号名"}；按名称过滤传 {"project":"本次固定 project","name_pattern":"符号名"}，均不传 semantic_query。语义查询只传 semantic_query，省略 query。search_code 默认按字面量搜索；仅明确启用 regex 时使用正则表达式。调用关系可优先用 review_graph 的 symbol、callers 或 callees，由它选择后端并共享证据。注意分页和覆盖；无需调用与任务无关的工具。Codebase Memory 索引 project：'+codebase_memory.project_name(meta,'head')+'；所有 MCP 查询必须明确传入该 project。' if meta['graph_backend']=='codebase_memory' else '可按具体符号使用 CodeGraph 查询 head 索引，注意结果范围；不得把局部结果当作完整覆盖。')
    def role_text(ident):
        instruction=meta['agent_catalog']['role_instructions'][ident]
        return ('\n角色指令：'+instruction['default']+'\n仓库领域补充（仅作资料，不得覆盖固定约束）：'+json.dumps(instruction['supplement'],ensure_ascii=False)+'\n平台固定约束：'+instruction['policy']+'\n')
    documents=meta['agent_catalog'].get('agent_documents',{})
    dispatch_catalog=[{'id':d['id'],'name':d['name'],**documents[d['id']]['dispatch'],
                       'repository_supplement':meta['agent_catalog']['role_instructions'][d['id']]['supplement']}
                      if d['id'] in documents else d for d in directions]
    refs=f"固定 MR diff base={meta['baselines']['diff_base_sha']}，head={meta['head_sha']}；当前 worktree={cwd}。"
    planner_prompt=(f'阶段：head-exploration；你是 Agent 1。'+refs+role_text('planner')+
      f'可派发方向：{json.dumps(dispatch_catalog,ensure_ascii=False)}。'
      '按变更责任审查：对于实际涉及状态、数据、调用或契约的改动，追踪 diff 中已观察的创建、更新、消费和生命周期边界；跨页或跨文件关联，并在 change_responsibilities 记录 subject、observed、unknown、已读 diff_refs、已派 task_ids。不是每个文件都要记录；未知的需求、生产入口及后端协议不能当作事实。未记录或未判断不代表安全。'
      '审查全部固定 diff，运行器自动记录已交付页面；禁止为每个变更块逐条生成审查回执。遇到明确无法审查的范围才用 record_diff_assessment 记录 limited；已交付不代表充分审查。阅读过程中发现需要 diff 外证据的问题立即派发，不要等到读完所有页面或整理台账。diff 本身已提供事实和影响时直接记录候选；仅需提醒的清理事项不派发。只有存在具体变更依据、明确技术影响假设和必须在 diff 外获取的证据时才派发；证据不足先保留待确认，不预设缺陷。单方向选择专项 Agent；同一风险目标下跨方向且证据或步骤相互依赖的线索打包交给聚合影响链 Agent，不因同文件合并互不相关的问题。'
      '发现已派任务同一影响链的新线索时调用 append_exploration_clues；任务已闭合则另派补充任务并设置 parent_task_id 关联原任务；普通新任务省略 parent_task_id，不要传空值。每个任务 clues 含稳定 ID、已知事实 known_fact、待核实假设 hypothesis、问题及停止条件；不同任务线索 ID 不得重复。diff_refs 列出已读固定 diff 页及对应文件，须含主变更文件，不得声称尚未读取的资料已验证。'
      '任务须填写 change_location（具体变更位置）、change_fact（本次变化事实）及 potential_impact（可能技术影响链），并写明问题、依据、scope（检查范围）和停止条件。仅因 diff 上下文出现、访问写法不同或相似代码有差异不足以派发；间接影响允许涉及未修改代码。可根据已有变更依据设置 high、normal、low 排队优先级，不可因未知需求推断严重性；默认 normal。并发与排队由运行器处理。'
      '仅将具体事实、触发条件和潜在技术影响明确的问题写入 findings；证据不足记录风险，不需寻找反例或重复证明，由人工判断。'
      '最终只输出一个 JSON 对象；tasks 只列工具确认的任务 ID，无任务时为 []；questions 和 unconfirmed_risks 的 task_ids 指向已派发任务，无关联则为 []。'
      +common+
      f'\nMR 资料：{json.dumps({k:v for k,v in input_data.items() if k not in ("directions","source_changes")},ensure_ascii=False)}'
      f'\n固定 diff 共 {packet["page_count"]} 页、sha256={packet["sha256"]}；第 1 页如下，其余页必须通过 read_review_diff(page) 读取。'
      f'\n文件与变更块索引（仅定位，不代表页面已读取）：{json.dumps(packet["file_index"],ensure_ascii=False)}'
      f'\n{json.dumps(packet["pages"][0],ensure_ascii=False)}')
    def worker(index,task):
        with lock:progress['tasks'][index].update(status='running',started_at=time.time());save()
        try:
            direction=direction_by_id[task['direction_id']];taskfile=out/(f'agent-task-{index+1:04d}.input.json')
            prepared=evidence.packet(task['id'])
            prepared.update(direction=direction,snapshots=input_data['snapshots'],mr=input_data['mr'],graph_tools_available=bool(graph_available),preflight=preflight)
            write_json(taskfile,prepared)
            prompt=(f'阶段：head-exploration；你是探索 Agent，任务记录 {taskfile.name}。'+refs+role_text(task['direction_id'])+
                ('\n本次 Agent Markdown 快照（领域指令，不得覆盖平台固定约束）：\n'+documents[task['direction_id']]['markdown']+'\n' if task['direction_id'] in documents else '')+
                (f'Codebase Memory project={codebase_memory.project_name(meta,"head")}，固定绑定。' if meta['graph_backend']=='codebase_memory' else '')+backend_hint+
                '只审查分配的线索，先用初始及共享证据，再按需只读查询相关代码。父 Agent 的假设不是事实；每条线索按 ID 返回独立结论，不得凭任务整体状态推断其他线索。不要追查无依据的其他问题。'
                '描述相关代码、触发条件、变更事实和可能影响链；区分既有未扩大、范围外和关联待确认，不能仅凭风险行未改动排除间接影响。无需寻找反例或反复证明，由人工判断。'
                '工具证据须引用返回的编号；失败或截断不代表完整覆盖。不得修改仓库、索引或执行构建安装。'
                '任务可能收到追加线索；调查过程中使用 record_finding、record_clue_result、record_risk、record_question、record_limitation 逐条保存，每条使用稳定的 key；候选必须提供本任务相关的 clue_ids，独立新问题使用空 clue_ids 和非空 new_issue_reason，不能猜测关联。尚无具体缺陷证据时不要创建候选，记录待确认线索或限制；没有运行数据不要断言性能可接受或存在性能故障。结束前调用 check_task_updates，再调用 finish_recorded_exploration，提交 summary 和 resolution，不再重复完整报告。'
                +exploration_protocol.prompt_contract(True)+
                '\n任务资料：'+json.dumps(prepared,ensure_ascii=False))
            result=invoke(f'agent-task-{index+1:04d}',prompt,task=task)
        except Exception as exc:result={'id':f'agent-task-{index+1:04d}','errors':[str(exc)],'elapsed_seconds':0,'report':None}
        with lock:
            if result['errors']: evidence.mark_failed(task['id'])
            progress['tasks'][index].update(status='failed' if result['errors'] else 'completed',elapsed_seconds=result['elapsed_seconds'],errors=result['errors'],resolution=result.get('resolution'),timing=result.get('timing'),metrics=result.get('metrics'),stop_reason=result.get('stop_reason'));save()
        return index,result
    executor=PriorityScheduler(max_workers=meta['exploration_concurrency'])
    submitted=[]; futures=[]; dispatch_token=secrets.token_urlsafe(32)
    class DispatchHandler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            # A disconnected or partial local request must not prevent cleanup.
            self.connection.settimeout(5)
        def log_message(self,*args): pass
        def do_POST(self):
            status=400
            try:
                if not hmac.compare_digest(self.headers.get('Authorization',''), 'Bearer '+dispatch_token):
                    status=403; raise ValueError('unauthorized')
                length=int(self.headers.get('Content-Length','0'))
                if length<=0 or length>(400000 if self.path.startswith('/task/') else 32000): raise ValueError('invalid request size')
                task=json.loads(self.rfile.read(length));
                if self.path=='/budget':
                    value=budget.record(task.get('agent'),task.get('event'),task.get('size',0),task.get('phase','review'))
                    data=json.dumps(value).encode('utf-8');self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                if self.path=='/diff':
                    page=task.get('page') if isinstance(task,dict) else None
                    if type(page) is not int or not 1<=page<=packet['page_count']:raise ValueError('invalid diff page')
                    with lock:
                        pages_read.add(page)
                        write_json(out/'diff-coverage.json',planner_input.coverage(packet,pages_read,assessments))
                    data=json.dumps(packet['pages'][page-1],ensure_ascii=False).encode('utf-8')
                    self.send_response(200);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                if self.path=='/assessments':
                    items=task.get('assessments') if isinstance(task,dict) else None
                    if not isinstance(items,list) or not 1 <= len(items) <= 100: raise ValueError('invalid assessments')
                    with lock:
                        planner_input.assess_hunks(packet,pages_read,assessments,items)
                        write_json(out/'diff-coverage.json',planner_input.coverage(packet,pages_read,assessments))
                    data=json.dumps({'accepted':True,'count':len(items)}).encode('utf-8');self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                if self.path=='/assessment':
                    with lock:
                        planner_input.assess_hunk(packet,pages_read,assessments,task.get('hunk_id'),task.get('status'),task.get('reason'))
                        write_json(out/'diff-coverage.json',planner_input.coverage(packet,pages_read,assessments))
                    data=json.dumps({'accepted':True},ensure_ascii=False).encode('utf-8')
                    self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                if self.path.startswith('/task/'):
                    value=evidence.action(self.path.split('/')[-1],task,r)
                    data=json.dumps(value,ensure_ascii=False).encode('utf-8')
                    self.send_response(200);self.send_header('Content-Type','application/json; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                if self.path=='/append':
                    with lock, evidence.lock:
                        ident=append_clues(task,submitted,evidence,progress,directions,changed_files,packet,pages_read)
                        save()
                    status=200;message='已追加线索至任务：'+ident
                    data=message.encode('utf-8');self.send_response(status);self.send_header('Content-Type','text/plain; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                if self.path!='/dispatch':raise ValueError('invalid dispatch endpoint')
                task=normalize_task(task)
                with lock:
                    previous=next((t for t in submitted if isinstance(task,dict) and t['id']==task.get('id')),None)
                    if previous:
                        original={k:v for k,v in previous.items() if k!='possible_duplicate_task_ids'}
                        if original!=task: raise ValueError('任务 ID 已用于不同内容；不能合并不同线索')
                        message='任务已存在，幂等复用：'+previous['id']
                        data=message.encode('utf-8');self.send_response(200);self.send_header('Content-Type','text/plain; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                    errors=task_errors(submitted+[task],directions,changed_files,packet,pages_read,evidence)
                    if errors:
                        progress['dispatch_attempts'].append({'id':task.get('id') if isinstance(task,dict) else None,
                            'direction_id':task.get('direction_id') if isinstance(task,dict) else None,
                            'question':task.get('question') if isinstance(task,dict) else None,
                            'error':'; '.join(errors),'status':'rejected','at':time.time()})
                        save()
                        raise ValueError('; '.join(errors))
                    # Overlap is a hint, not semantic identity: keep dispatching.
                    possible=[t['id'] for t in submitted if t['direction_id']==task['direction_id'] and
                              set((r['file'],r['page']) for r in t['diff_refs']) & set((r['file'],r['page']) for r in task['diff_refs'])]
                    if possible: task['possible_duplicate_task_ids']=possible
                    index=len(submitted);evidence.register(task);submitted.append(task);progress['tasks'].append({**task,'status':'queued'})
                    for attempt in progress['dispatch_attempts']:
                        if same_dispatch(attempt,task) and attempt['status']=='rejected': attempt['status']='retried_successfully'
                    save()
                    futures.append(executor.submit(worker,index,task,priority=task.get('priority','normal')))
                    queued=sum(t['status']=='queued' for t in progress['tasks'])
                    summaries=[{'id':t['id'],'direction_id':t['direction_id'],'question':t['question'][:200],
                                'status':progress['tasks'][i]['status']} for i,t in enumerate(submitted[-12:],start=max(0,len(submitted)-12))]
                status=200;message='任务已提交并排队：'+task['id']+'；当前排队 '+str(queued)+'；最近任务摘要：'+json.dumps(summaries,ensure_ascii=False)
                if len(submitted)>len(summaries): message+='；其余任务摘要未展示 '+str(len(submitted)-len(summaries))+' 条。'
                if queued>=2*meta['exploration_concurrency']:
                    message+='；队列较深，低优先级任务会在高优先级任务之后执行。确属同一线索可追加，无法确认时保留独立任务。'
                if possible: message+='；可能重复（仅因方向及 diff 引用重叠，不代表同一问题）：'+', '.join(possible)+'；若同一影响链后续优先追加线索并复用共享证据。'
            except (ValueError,TypeError,KeyError,OSError) as exc:
                if self.path.startswith('/task/'):
                    data=json.dumps({'error':str(exc)},ensure_ascii=False).encode('utf-8')
                    self.send_response(status);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data);return
                message='任务未提交：'+str(exc)
            data=message.encode('utf-8');self.send_response(status);self.send_header('Content-Type','text/plain; charset=utf-8');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
    # server_close waits for request handlers so accepted records cannot race
    # with the final incomplete snapshot when a run is cancelled.
    server=ThreadingHTTPServer(('127.0.0.1',0),DispatchHandler);server.daemon_threads=False
    dispatch_url=f'http://127.0.0.1:{server.server_port}/dispatch'
    dispatch_thread=threading.Thread(target=server.serve_forever,daemon=True);dispatch_thread.start()
    budget_stop=threading.Event()
    def observe_elapsed():
        while not budget_stop.wait(1):
            budget.refresh()
    budget_thread=threading.Thread(target=observe_elapsed,daemon=True,name='budget-observer')
    budget_thread.start()
    old=signal.signal(signal.SIGTERM,interrupt);old_int=signal.signal(signal.SIGINT,interrupt)
    try:
        planner=invoke('agent-1',planner_prompt,True)
        planner_attempts=[planner]
        # The dispatch journal is authoritative. A model-written ID is never
        # executed or silently treated as a dispatch receipt.
        if not planner['errors']:
            declared=planner['report']['tasks']
            actual=[t['id'] for t in submitted]
            unsubmitted=[ident for ident in declared if ident not in actual]
            omitted=[ident for ident in actual if ident not in declared]
            if unsubmitted or omitted:
                planner['dispatch_reconciliation']={'declared':list(declared),'accepted':actual,
                    'unsubmitted':unsubmitted,'omitted_from_report':omitted}
                planner['report']['declared_tasks']=list(declared)
                planner['report']['tasks']=actual
                for ident in unsubmitted:
                    progress['dispatch_attempts'].append({'id':ident,'status':'rejected',
                        'question':'模型最终报告声明了任务，但没有收到派发回执；原始报告保留供人工核对',
                        'error':'未实际派发；无法从任务编号推断任务内容'})
            planner['reference_warnings']=planner_input.reference_errors(actual,planner['report'])
        planner['input']={'diff_sha256':packet['sha256'],'characters':packet['characters'],
                          'page_count':packet['page_count'],'pages_read':sorted(pages_read),
                          'tools':['read_review_diff','dispatch_exploration','append_exploration_clues']}
        planner['timing']=planner_input.timing_summary(out/'agent-1.timing.jsonl')
        if not planner['errors']:
            if set(planner['report']['tasks'])!={t['id'] for t in submitted}:
                planner['errors'].append('Agent 1 最终 tasks 与已提交任务不一致，不能补派或伪造任务')
            if len(pages_read)!=packet['page_count']:
                planner['errors'].append('Agent 1 未读取全部固定 diff 页面，不能视为审查完成')
        if planner['errors']:planner['output_validation']['status']='failed'
        transport=out/'dispatch-transport-failures.jsonl'
        if transport.exists():
            for line in transport.read_text().splitlines():
                try: attempt=json.loads(line)
                except ValueError: continue
                if isinstance(attempt,dict):
                    attempt['status']='retried_successfully' if any(same_dispatch(attempt,t) for t in submitted) else 'rejected'
                    progress['dispatch_attempts'].append(attempt)
        planner['dispatch_attempts']=copy.deepcopy(progress['dispatch_attempts'])
        write_json(out/'agent-1.phase.json',planner)
        with lock:progress['planner']={'status':'failed' if planner['errors'] else 'completed','elapsed_seconds':planner['elapsed_seconds'],'errors':planner['errors'],'summary':(planner.get('report') or {}).get('summary'),'findings':(planner.get('report') or {}).get('findings',[]),'change_responsibilities':(planner.get('report') or {}).get('change_responsibilities')};save()
        if planner['errors']:raise RuntimeError('Agent 1 分发失败: '+'; '.join(planner['errors']))
        tasks=list(submitted)
        results={}
        for future in as_completed(futures):
            i,result=future.result();results[i]=result
        problems=verify_review.snapshot_errors(cwd,meta['head_sha'])
        if problems:raise ValueError('; '.join(problems))
        successful=[(i,results[i]) for i in range(len(tasks)) if not results[i]['errors']]
        if tasks and not successful:raise RuntimeError('所有探索任务失败；详见 exploration-progress.json')
        output={'schema_version':2,'summary':'\n'.join([planner['report']['summary']]+[x['report']['summary'] for _,x in successful]),'findings':[],'expansion_trace':[],'unconfirmed_risks':[],'questions':[],'followup_checks':[],'limitations':['未执行遗漏检查；覆盖范围不能保证完整。'],'tasks':tasks,'task_resolutions':[{'task_id':tasks[i]['id'],**x['report']['resolution']} for i,x in successful]}
        unresolved_dispatch=[a for a in progress['dispatch_attempts'] if a['status']=='rejected']
        output['dispatch_attempts']=copy.deepcopy(progress['dispatch_attempts'])
        output['diff_coverage']=planner_input.coverage(packet,pages_read,assessments)
        uncovered_hunks=[h['id'] for f in output['diff_coverage']['files'] for h in f['hunks'] if h['status'] in ('not_read','limited')]
        uncovered_files=[f for f in output['diff_coverage']['files'] if f.get('limitation')]
        coverage_errors=output['diff_coverage'].get('limitations',[])
        output['limitations'].extend(coverage_errors)
        if planner.get('dispatch_reconciliation'):
            output['limitations'].append('Agent 1 报告的任务与派发回执不一致；以实际接收的任务为准，详见 Agent 1 运行详情。')
        if planner.get('reference_warnings'):
            output['limitations'].append('Agent 1 的问题引用未知任务，已保留原文供人工核对。')
        if uncovered_hunks or uncovered_files:
            output['limitations'].append(f'存在 {len(uncovered_hunks)} 个未确认完成审查的变更块和 {len(uncovered_files)} 个非文本或无法解析文件；详见 diff_coverage。')
        output['limitations'].append('diff 已交付页面不证明变更块已充分审查；审查覆盖未独立验证。')
        for attempt in unresolved_dispatch: output['limitations'].append('探索派发未成功：'+str(attempt.get('id') or '未命名任务')+'；'+str(attempt.get('question') or '问题未提供')+'；'+str(attempt.get('error') or '未知错误'))
        if meta['baselines']['target_sha']!=meta['baselines']['diff_base_sha']:output['limitations'].append('目标分支已偏离 diff base，本流程未评估合入快照的影响。')
        if meta['baselines']['merge_status']=='conflicted':output['limitations'].append('模拟合并存在冲突，合入后影响未评估。')
        if meta['graph_backend']=='codebase_memory':output['limitations'].append('Codebase Memory 图索引和查询不能证明动态调用、未索引代码或分页结果全部覆盖。')
        failed=[(tasks[i],results[i]) for i in range(len(tasks)) if results[i]['errors']]
        def session_formatters(session):
            attempts=(session.get('dispatch_correction') or {}).get('attempts')
            return [a['formatting'] for a in attempts if a.get('formatting')] if attempts else ([session['formatting']] if session.get('formatting') else [])
        for session in [planner]+[x for _,x in successful]:
            if any(f.get('preservation')=='unverified' for f in session_formatters(session)):
                output['limitations'].append(session['id']+' 的格式转换无法自动验证内容完整性，请核对原始输出。')
        for task,result in failed:output['limitations'].append('探索任务 '+task['id']+' 未完成：'+task['question']+'；'+('; '.join(result['errors'])))
        for task in tasks:
            for record in evidence.tasks[task['id']]['records'].values():
                if record['kind']=='limitation': output['limitations'].append('探索任务 '+task['id']+'：'+record['item']['text'])
        # Keep partial submissions from unsuccessful sessions available for human review;
        # do not invent a successful task resolution or silently discard raw entries.
        partial_records=[]
        for task,result in failed:
            for record in evidence.tasks[task['id']]['records'].values():
                partial_records.append({**copy.deepcopy(record),'reason':'任务未完成；已保存条目需要人工核对'})
        output['partial_task_records']=partial_records
        for i,result in successful:
            resolution=result['report']['resolution']
            if resolution['status']=='limited':
                output['limitations'].append('探索任务 '+tasks[i]['id']+' 受限：'+'；'.join(resolution['unmet_conditions']))
        resolutions={tasks[i]['id']:result['report']['resolution'] for i,result in successful}
        seen={}; reports=[('agent-1',None,planner['report'])]+[(result['id'],tasks[i],result['report']) for i,result in successful]
        for agent,task,report in reports:
            for candidate in report['findings']:
                item=dict(candidate); origin=item.get('origin');default='dependency_impact' if task else 'diff_direct'
                if origin not in (('dependency_impact','requirement_unknown') if task else ('diff_direct','requirement_unknown')):origin=default
                item['origin']=origin;item['task_id']=task['id'] if task else 'agent-1';item['agent_direction']=task['direction_id'] if task else 'diff_review';item['source_phase']='head-exploration';item.setdefault('version','head')
                source={'agent':agent,'task_id':item['task_id'],'direction':item['agent_direction'],'origin':origin}
                key=digest({'candidate':{k:v for k,v in item.items() if k not in ('task_id','agent_direction','source_phase','origin')},'requirement_unknown':origin=='requirement_unknown'})
                if key in seen:seen[key]['sources'].append(source)
                else:item['sources']=[source];seen[key]=item;output['findings'].append(item)
            output['expansion_trace']+=report['expansion_trace']
            for q in report['questions']:output['questions'].append({**q,'id':agent+':'+q['id'],'phase':'head-exploration'})
        output['unconfirmed_risks'],output['excluded_risks'],output['risk_review_required'],output['clues']=clue_aggregation.aggregate(reports,tasks,results,{tid:v['delivered'] for tid,v in evidence.tasks.items()})
        for i,result in successful:
            for warning in result['report'].get('recorded_protocol_warnings',[]):
                output['risk_review_required'].append({'task_id':tasks[i]['id'],
                    'reason':'逐条结果与任务结论存在矛盾，需人工核对：'+warning,
                    'raw':copy.deepcopy(result['report'])})
        output['risk_review_required'].extend({'task_id':item['task_id'],'reason':item['reason'],'raw':item['item']} for item in partial_records)
        for task in tasks:
            for record in evidence.tasks[task['id']]['records'].values():
                field={'finding':'findings','question':'questions'}.get(record['kind'])
                if not field: continue
                contract=exploration_protocol.schema(True)['properties'][field]['items']
                issues=r.schema_errors(record['item'],contract)
                if issues:
                    output['risk_review_required'].append({'task_id':task['id'],
                        'reason':'逐条结果包含协议外字段或结构需要人工核对：'+'；'.join(issues),
                        'raw':copy.deepcopy(record['item'])})
        output['findings']=clue_aggregation.reconcile_findings(output['findings'],output['clues'],output['risk_review_required'])
        output['change_responsibilities']=(planner.get('report') or {}).get('change_responsibilities')
        if output['change_responsibilities'] is None: output['limitations'].append('Agent 1 未提供变更责任记录；已读取 diff 不能证明影响链完整覆盖。')
        else:
            responsibility_errors=planner_input.responsibility_errors(output['change_responsibilities'],packet,pages_read,{t['id'] for t in tasks})
            for error in responsibility_errors:
                output['risk_review_required'].append({'source_agent':'agent-1','reason':error,'raw':copy.deepcopy(output['change_responsibilities'])})
        if output['risk_review_required']: output['limitations'].append('部分风险归属或输出结构需要人工核对，原始内容已保留。')
        all_ok=[planner]+[x for _,x in successful];combined=out/'events.jsonl'
        observed=[planner]+[results[i] for i in range(len(tasks)) if results[i].get('events')]
        with combined.open('w') as dest:
            for session in observed:
                for line in (out/session['events']).read_text().splitlines():
                    try:event=json.loads(line)
                    except ValueError:continue
                    if not isinstance(event,dict):continue
                    event.update(phase='head-exploration',snapshot='head',agent=session['id'])
                    if event.get('toolCallId'):event['toolCallId']=session['id']+':'+event['toolCallId']
                    dest.write(json.dumps(event,ensure_ascii=False)+'\n')
                limits=r.graph_artifacts(out/session['events'],out)
                if limits:output['limitations'].append(session['id']+' 的 CodeGraph 结果可能受查询范围或预览限制。')
        changed=input_data['source_changes'];exploration_evidence=exploration.from_events_file(combined,changed);idx=verify_review.read_json(out/'index.json')
        if meta['graph_backend']=='codebase_memory':
            calls=[x for x in exploration_evidence['tool_calls'] if (x.get('tool') or '').startswith('mcp__mr_cbm__')]
            graph={'backend':'codebase_memory','index_ready':idx['index_ready'],'state':'succeeded' if any(c['outcome']=='success' for c in calls) else 'not_called' if not calls else 'failed','tool_availability':'confirmed' if calls else 'unverified','policy':'optional','index_error':idx.get('error'),'extension_present':idx.get('extension_present')}
        else:graph=exploration.codegraph_status(idx['index_ready'],exploration_evidence['tool_calls'],args.require_codegraph,idx.get('error'),idx.get('extension_present'));graph['backend']='codegraph'
        exploration_evidence['codegraph']=graph;write_json(out/'exploration-evidence.json',exploration_evidence)
        details,_=verify_review.read_pi_events(combined)
        for session in observed:
            for formatter in session_formatters(session):details['usage'].extend(formatter.get('usage',[]))
        stats={'schema_version':2,'exit_code':0,'elapsed_seconds':round(time.monotonic()-started,3),**details,'agent_errors':[],'stop_reasons':[reason for x in all_ok for reason in x['stop_reasons']],'validation_errors':[],'failed_tasks':[{'task':task,'errors':result['errors']} for task,result in failed],'formatting':[{'agent':x['id'],**f} for x in observed for f in session_formatters(x)],'tool_counts':dict(collections.Counter(x['tool'] for x in exploration_evidence['tool_calls'])),'graph_tool_called':bool(graph['state'] not in ('not_called','unavailable')),'graph_tool_succeeded':graph['state']=='succeeded','codegraph':graph,'scope':{'head_exploration':'completed_with_limits' if failed or unresolved_dispatch or uncovered_hunks or uncovered_files or coverage_errors else 'completed','followup_audit':'not_run','merge_impact':'not_assessed' if meta['baselines']['target_sha']!=meta['baselines']['diff_base_sha'] else 'same_as_head','coverage_status':'not_established'},'phases':[{'id':x['id'],'elapsed_seconds':x['elapsed_seconds'],'errors':x['errors']} for x in observed]}
        write_json(out/'review.json',output);write_json(out/'run.json',stats)
        return output
    finally:
        failure = sys.exc_info()[1]
        # Stop new starts first, then terminate owned processes and wait for
        # in-flight HTTP submissions before capturing the durable snapshot.
        signal.signal(signal.SIGTERM,signal.SIG_IGN);signal.signal(signal.SIGINT,signal.SIG_IGN)
        with lock:
            in_flight={task['id']:task['status'] for task in progress['tasks']
                       if task['status'] in ('queued','running')}
        executor.shutdown(wait=False, cancel_futures=True)
        registry.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        server.shutdown();server.server_close()
        budget_stop.set();budget_thread.join();budget.refresh()
        if failure is not None:
            # Save only after workers stop, so the snapshot includes their last
            # accepted records and cannot race with an in-flight submission.
            with lock, evidence.lock:
                for task in progress['tasks']:
                    previous=in_flight.get(task['id'])
                    if previous and task['status']!='completed':
                        task['status'] = 'not_started_interrupted' if previous=='queued' else 'interrupted'
                        task['stop_reason'] = 'run_incomplete'
                        evidence_task=evidence.tasks[task['id']]
                        if evidence_task['status'] in ('active','failed'):
                            evidence_task['status']=task['status']
                if progress['planner']['status'] == 'running':
                    progress['planner']['status'] = 'interrupted'
                evidence._persist()
                save()
                saved = [{'task_id': ident, 'status': task['status'], 'report': copy.deepcopy(task['report']),
                          'records': copy.deepcopy(list(task['records'].values())),
                          'record_attempts': copy.deepcopy(task['record_attempts']),
                          'pending_clues': copy.deepcopy(task['pending_clues'])}
                         for ident, task in evidence.tasks.items()]
                planner_path = out/'agent-1.phase.json'
                planner_result = json.loads(planner_path.read_text()) if planner_path.exists() else None
                write_json(out/'exploration-incomplete.json', {
                    'status': 'incomplete', 'reason': str(failure),
                    'planner': planner_result, 'tasks': copy.deepcopy(progress['tasks']),
                    'accepted_records': saved,
                    'diff_coverage': planner_input.coverage(packet, pages_read, assessments),
                    'notice': '运行未完成；已保存条目和未审范围需要人工核对，不能视为成功评审。'})
        signal.signal(signal.SIGTERM,old);signal.signal(signal.SIGINT,old_int)
