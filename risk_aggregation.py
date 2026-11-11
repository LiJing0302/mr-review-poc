"""Conservative, per-item attribution for multi-agent exploration results."""
import copy
from collections import Counter

RELATIONS = {'introduced_or_exacerbated', 'preexisting_unaffected', 'unknown'}
SCOPES = {'technical', 'out_of_scope', 'unknown'}


def aggregate(reports, tasks, resolutions):
    """Preserve uncertain and invalid model output; never infer association from prose."""
    task_ids = {task['id'] for task in tasks}
    risks, archived, manual = [], [], []
    entries = []
    for agent, task, report in reports:
        for raw in report.get('unconfirmed_risks', []):
            entries.append((agent, task, raw))
        for q in report.get('questions', []):
            if isinstance(q, dict) and q.get('status') == 'open':
                manual.append({'source_agent': agent, 'task_id': task['id'] if task else None,
                               'reason': '开放问题未提供逐条风险归属，请人工核对', 'raw': copy.deepcopy(q)})
    counts = Counter((agent, raw.get('id')) for agent, _, raw in entries
                     if isinstance(raw, dict) and isinstance(raw.get('id'), str) and raw.get('id'))
    pair_counts = Counter((tid, raw['id']) for _, _, raw in entries
                          if isinstance(raw, dict) and isinstance(raw.get('id'), str)
                          and isinstance(raw.get('task_ids'), list)
                          for tid in raw['task_ids'] if isinstance(tid, str))
    covered = set()
    for agent, task, raw in entries:
        issues = []
        if not isinstance(raw, dict):
            manual.append({'source_agent': agent, 'task_id': task['id'] if task else None,
                           'reason': '风险条目不是对象', 'raw': copy.deepcopy(raw)})
            continue
        risk = copy.deepcopy(raw)
        for key in ('id', 'file', 'question', 'what_would_close_it', 'change_basis'):
            if not isinstance(raw.get(key), str) or not raw[key].strip(): issues.append('缺少或无效的 '+key)
        if isinstance(raw.get('id'), str) and counts.get((agent, raw['id']), 0) > 1: issues.append('来源内风险 ID 重复')
        relation, scope = raw.get('change_relation'), raw.get('scope')
        if not isinstance(relation, str) or relation not in RELATIONS: issues.append('变更关联状态缺失或无效')
        if not isinstance(scope, str) or scope not in SCOPES: issues.append('范围分类缺失或无效')
        links = raw.get('task_ids')
        if not isinstance(links, list) or any(not isinstance(x, str) or x not in task_ids for x in links):
            issues.append('任务 ID 缺失、无效或未知'); links = []
        elif len(links) != len(set(links)): issues.append('任务 ID 重复')
        if task and task['id'] not in links: issues.append('子 Agent 风险未关联所属任务')
        if task and any(x != task['id'] for x in links): issues.append('子 Agent 风险引用其他任务')
        risk['source_agent'] = agent
        risk['source_task_id'] = task['id'] if task else None
        # A task conclusion applies only to an explicit (task, risk ID) pair.
        matches = [(tid, resolutions[tid]) for tid in links if tid in resolutions and
                   isinstance(resolutions[tid].get('resolved_risk_ids', []), list) and raw.get('id') in resolutions[tid].get('resolved_risk_ids', [])]
        for tid, resolution in matches:
            if isinstance(raw.get('id'), str):
                covered.add((tid, raw['id']))
                if pair_counts[(tid, raw['id'])] > 1: issues.append('同一任务的风险 ID 不唯一，无法确定结论覆盖对象')
        if matches and any(res.get('status') == 'ruled_out' for _, res in matches) and relation == 'introduced_or_exacerbated' and scope == 'technical':
            issues.append('风险归属与任务排除结论矛盾')
        if issues:
            manual.append({'source_agent': agent, 'task_id': task['id'] if task else None,
                           'reason': '；'.join(issues), 'raw': copy.deepcopy(raw)})
        elif relation == 'preexisting_unaffected' or scope == 'out_of_scope':
            risk['exclusion_reason'] = '已有且未扩大' if relation == 'preexisting_unaffected' else '超出评审范围'
            archived.append(risk)
        elif matches and all(res.get('status') == 'ruled_out' for _, res in matches) and len(matches) == len(links):
            risk['exclusion_reason'] = '关联任务明确排除此风险'
            risk['resolution'] = [{'task_id': tid, **res} for tid, res in matches]
            archived.append(risk)
        else:
            risks.append(risk)
    for tid, resolution in resolutions.items():
        ids = resolution.get('resolved_risk_ids', [])
        if not isinstance(ids, list) or any(not isinstance(x, str) or not x for x in ids):
            manual.append({'source_agent': None, 'task_id': tid, 'reason': '结论覆盖的风险 ID 无效', 'raw': copy.deepcopy(resolution)})
            continue
        for rid in ids:
            if (tid, rid) not in covered:
                manual.append({'source_agent': None, 'task_id': tid, 'reason': '结论引用未知或未关联的风险 ID：'+rid, 'raw': copy.deepcopy(resolution)})
    return risks, archived, manual
