"""Join explicitly linked exploration items without inferring semantic identity."""
import copy
from collections import defaultdict
import risk_aggregation


def aggregate(reports, tasks, results, delivered=None):
    delivered=delivered or {}
    manual=[]; clues={}; outcome_groups=defaultdict(list); linked=defaultdict(list)
    for task in tasks:
        for clue in task.get('clues',[]):
            cid=clue['id']
            clues[cid]={**copy.deepcopy(clue),'task_id':task['id'],'direction_id':task['direction_id'],
                        'change_file':task['change_file'],'change_location':task['change_location'],
                        'change_fact':task['change_fact'],'diff_refs':copy.deepcopy(task['diff_refs']),
                        'status':'uncompleted','sources':[],'outcomes':[]}
    by_task={task['id']: task for task in tasks}
    report_by_task={task['id']:report for _,task,report in reports if task}
    resolutions={task['id']:report['resolution'] for _,task,report in reports if task}
    for tid, report in report_by_task.items():
        outcomes=report.get('clue_results',[])
        if not isinstance(outcomes,list):
            manual.append({'task_id':tid,'reason':'线索结论不是数组','raw':copy.deepcopy(outcomes)});continue
        for outcome in outcomes:
            if not isinstance(outcome,dict) or not isinstance(outcome.get('clue_id'),str) or outcome['clue_id'] not in clues or clues[outcome['clue_id']]['task_id']!=tid:
                manual.append({'task_id':tid,'reason':'线索结论引用未知或不属于任务的 ID','raw':copy.deepcopy(outcome)});continue
            outcome_groups[outcome['clue_id']].append(outcome)
    # The old path remains responsible for unlinked entries and legacy semantics.
    unlinked=[]
    for agent,task,report in reports:
        clean={**report,'unconfirmed_risks':[],'questions':[]}
        for field in ('unconfirmed_risks','questions','findings'):
            for raw in report.get(field,[]):
                ids=raw.get('clue_ids') if isinstance(raw,dict) else None
                if ids is None or ids == []:
                    linked_tasks = raw.get('task_ids', []) if isinstance(raw,dict) else []
                    if (task or (isinstance(linked_tasks,list) and any(t in by_task for t in linked_tasks))) and field in ('unconfirmed_risks','questions','findings'):
                        manual.append({'source_agent':agent,'task_id':task['id'] if task else None,
                                       'reason':'任务相关条目缺少明确线索 ID','raw':copy.deepcopy(raw)})
                    elif field!='findings':clean[field].append(raw)
                    continue
                valid=isinstance(ids,list) and bool(ids) and all(isinstance(cid,str) and cid in clues for cid in ids) and len(set(ids))==len(ids)
                if valid and task:valid=all(clues[cid]['task_id']==task['id'] for cid in ids)
                if not valid:
                    manual.append({'source_agent':agent,'task_id':task['id'] if task else None,
                                   'reason':'条目引用的线索 ID 无效、未知或不属于任务','raw':copy.deepcopy(raw)})
                    continue
                for cid in ids: linked[cid].append({'agent':agent,'field':field,'raw':copy.deepcopy(raw)})
        unlinked.append((agent,task,clean))
    linked_risk_ids=defaultdict(set)
    for cid, sources in linked.items():
        for source in sources:
            raw=source['raw']
            if source['field']=='unconfirmed_risks' and isinstance(raw.get('id'),str):
                linked_risk_ids[clues[cid]['task_id']].add(raw['id'])
    legacy_resolutions={}
    for tid,resolution in resolutions.items():
        ids=resolution.get('resolved_risk_ids',[])
        legacy_resolutions[tid]={**resolution,'resolved_risk_ids':
            [ident for ident in ids if not isinstance(ident,str) or ident not in linked_risk_ids[tid]] if isinstance(ids,list) else ids}
    risks, excluded, fallback_manual=risk_aggregation.aggregate(unlinked,tasks,legacy_resolutions)
    manual.extend(fallback_manual)
    for cid,clue in clues.items():
        tid=clue['task_id']; report=report_by_task.get(tid); outcomes=outcome_groups[cid]
        clue['sources']=linked[cid]; clue['outcomes']=copy.deepcopy(outcomes)
        if report is None:
            clue['status']='uncompleted'; clue['reason']='任务失败、超时或未完成'
        elif len(outcomes)!=1:
            clue['status']='uncompleted';clue['reason']='线索结论缺失或重复，请人工核对'
            manual.append({'task_id':tid,'reason':clue['reason'],'raw':copy.deepcopy(outcomes)})
        else:
            result=outcomes[0];status=result.get('status');refs=result.get('evidence_ids')
            errors=[]
            if report.get('recorded_protocol_warnings'):
                errors.append('任务整体结论存在矛盾，线索状态需人工核对')
            if status not in ('ruled_out','needs_validation','found_candidate'): errors.append('线索状态无效')
            if not isinstance(result.get('conclusion'),str) or not result['conclusion'].strip():errors.append('缺少线索结论')
            if not isinstance(refs,list) or not refs or any(not isinstance(x,str) for x in refs): errors.append('缺少证据 ID')
            elif tid in delivered and set(refs)-set(delivered[tid]):errors.append('引用了未交付或未知证据')
            if not isinstance(result.get('unmet_conditions'),list) or any(not isinstance(x,str) for x in result['unmet_conditions']):errors.append('未完成范围无效')
            if status=='needs_validation' and not result.get('unmet_conditions'):errors.append('待确认线索缺少未完成范围')
            if status=='ruled_out' and result.get('unmet_conditions'):errors.append('排除结论与未完成范围矛盾')
            worker_findings=[x for x in linked[cid] if x['field']=='findings' and x['agent']!='agent-1']
            if status=='found_candidate' and not worker_findings:errors.append('发现候选但没有明确关联该线索的候选')
            if status=='ruled_out' and worker_findings:errors.append('排除结论与同线索候选矛盾')
            if status=='needs_validation' and worker_findings:errors.append('待确认线索与同线索候选需要人工核对')
            if errors:
                clue['status']='uncompleted';clue['reason']='；'.join(errors)
                manual.append({'task_id':tid,'reason':clue['reason'],'raw':copy.deepcopy(result)})
            else:
                clue['status']=status;clue['conclusion']=result['conclusion'];clue['evidence_ids']=refs
                clue['unmet_conditions']=result['unmet_conditions']
        # Preserve every linked item, but reject malformed attribution for human review.
        risk_sources=[x for x in linked[cid] if x['field']=='unconfirmed_risks']
        valid_risks=[]
        for source in risk_sources:
            raw=source['raw']; issues=[]
            for key in ('id','file','question','what_would_close_it','change_basis'):
                if not isinstance(raw.get(key),str) or not raw[key].strip():issues.append('缺少或无效的 '+key)
            if not isinstance(raw.get('change_relation'),str) or raw['change_relation'] not in risk_aggregation.RELATIONS:issues.append('变更关联状态无效')
            if not isinstance(raw.get('scope'),str) or raw['scope'] not in risk_aggregation.SCOPES:issues.append('范围分类无效')
            if raw.get('task_ids') != [tid]:issues.append('风险任务 ID 与线索不匹配')
            if issues:
                manual.append({'task_id':tid,'source_agent':source['agent'],'reason':'；'.join(issues),'raw':copy.deepcopy(raw)})
            else:valid_risks.append(source)
        worker_risks=[x for x in valid_risks if x['agent']!='agent-1']
        by_risk_id=defaultdict(list)
        for source in valid_risks:by_risk_id[source['raw']['id']].append(source)
        for ident,entries in by_risk_id.items():
            if len(entries)>1 and any(entry['raw']!=entries[0]['raw'] for entry in entries[1:]):
                clue['status']='uncompleted';clue['reason']='相同风险 ID 的来源内容不一致，需人工核对'
                manual.append({'task_id':tid,'reason':clue['reason'],'risk_id':ident,'raw':copy.deepcopy(entries)})
        active_worker_risks=[x for x in worker_risks if x['raw']['scope']!='out_of_scope' and x['raw']['change_relation']!='preexisting_unaffected']
        if clue['status'] in ('ruled_out','found_candidate') and active_worker_risks:
            clue['status']='uncompleted';clue['reason']='线索结论与子 Agent 未完成风险需要逐条人工核对'
            manual.append({'task_id':tid,'reason':clue['reason'],'raw':copy.deepcopy(worker_risks)})
        if clue['status']=='ruled_out':
            excluded.append({'id':cid,'question':clue['question'],'file':clue['change_file'],
                             'exclusion_reason':'线索已按明确 ID 排除','clue_ids':[cid],
                             'source_task_id':tid,'resolution':copy.deepcopy(clue['outcomes'])})
        elif clue['status'] in ('needs_validation','uncompleted'):
            # A single clue may carry several independent risks. Process each
            # explicitly attributed risk; never select the first and lose the
            # rest. Only byte-for-byte identical data for the same risk ID is
            # collapsed, with all reporting agents retained.
            unique=[]
            for source in valid_risks:
                duplicate=next((x for x in unique if x['raw']==source['raw']),None)
                if duplicate:duplicate['agents'].append(source['agent'])
                else:unique.append({'raw':copy.deepcopy(source['raw']),'agent':source['agent'],'agents':[source['agent']]})
            for source in unique:
                base=source['raw']
                base.update(clue_ids=[cid],clue_status=clue['status'],source_task_id=tid,
                            source_agent=source['agent'],sources=copy.deepcopy(linked[cid]),reporting_agents=source['agents'])
                if base['scope']=='out_of_scope' or base['change_relation']=='preexisting_unaffected':
                    excluded.append({**base,'exclusion_reason':'已有或超出范围'})
                else:risks.append(base)
            if not unique:
                risks.append({'id':cid,'file':clue['change_file'],'question':clue['question'],
                    'what_would_close_it':clue['stop_condition'],'change_relation':'unknown','scope':'technical',
                    'change_basis':clue['change_fact'],'task_ids':[tid],'clue_ids':[cid],
                    'clue_status':clue['status'],'source_task_id':tid,'source_agent':'agent-1',
                    'sources':copy.deepcopy(linked[cid])})
    return risks,excluded,manual,list(clues.values())


def reconcile_findings(findings, clues, manual):
    """Never silently promote an unlinked or contradictory worker finding."""
    statuses = {c['id']: c['status'] for c in clues}
    merged, exact = [], {}
    for original in findings:
        item = copy.deepcopy(original)
        ids = item.get('clue_ids') or []
        if item.get('task_id') != 'agent-1':
            invalid = not ids or any(statuses.get(cid) != 'found_candidate' for cid in ids)
            if invalid:
                item['evidence_status'] = 'needs_human_review'
                item['evidence_status_reason'] = '线索缺失、无效或未达到发现候选状态'
                manual.append({'task_id':item.get('task_id'), 'reason':item['evidence_status_reason'], 'raw':copy.deepcopy(original)})
        if (item.get('unmet_conditions') or item.get('requirement_status') == 'unknown') and item.get('evidence_status') != 'needs_human_review':
            item['evidence_status'] = 'needs_validation'
        # Identity requires the same explicit clue, code fact, trigger and impact;
        # text similarity, filename alone and task identity are never enough.
        fields = ('what_changed','trigger','adverse_impact')
        key = (tuple(sorted(ids)), *(item.get(f) for f in fields))
        if ids and all(isinstance(item.get(f), str) and item[f].strip() for f in fields) and key in exact:
            target = exact[key]
            target['sources'].extend(item.get('sources', []))
            target.setdefault('merged_originals', []).append(copy.deepcopy(original))
            if item.get('evidence_status') == 'needs_human_review' or (item.get('evidence_status') == 'needs_validation' and target.get('evidence_status') != 'needs_human_review'):
                target['evidence_status'] = item['evidence_status']
                if item.get('evidence_status_reason'): target['evidence_status_reason'] = item['evidence_status_reason']
        else:
            merged.append(item)
            if ids and all(isinstance(item.get(f), str) and item[f].strip() for f in fields): exact[key] = item
    return merged
