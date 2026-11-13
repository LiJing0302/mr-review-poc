#!/usr/bin/env python3
"""Summarize a fixed-snapshot run alongside human-annotated review cases.

Optional annotations are {case_id: {status: pass|fail|unclear, note: str}}.
No finding is graded by string matching and no run artifact is modified.
"""
import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CASES = ROOT / 'tests/fixtures/mr_5174_review_cases.json'


def summarize(run, annotations=None, reference=CASES):
    fixture=json.loads(Path(reference).read_text())
    run=Path(run)
    meta=json.loads((run/'metadata.json').read_text())
    diff=(run/'mr.diff').read_bytes()
    if meta.get('head_sha') != fixture['head'] or meta.get('base_sha') != fixture['base'] or hashlib.sha256(diff).hexdigest() != fixture['diff_sha256']:
        raise ValueError('run does not match the selected fixed snapshot and diff')
    report=json.loads((run/'review.json').read_text())
    progress=json.loads((run/'exploration-progress.json').read_text())
    state=json.loads((run/'state.json').read_text())
    annotations=annotations or {}
    valid={item['id'] for item in fixture['cases']}
    if set(annotations)-valid: raise ValueError('unknown annotation case ID')
    for value in annotations.values():
        if not isinstance(value,dict) or value.get('status') not in ('pass','fail','unclear') or not isinstance(value.get('note'),str):
            raise ValueError('annotations require status and explanatory note')
    usage={}; requests=0
    for path in run.glob('agent-*.phase.json'):
        phase=json.loads(path.read_text())
        requests+=(phase.get('timing') or {}).get('model_requests',0) or 0
        for item in phase.get('usage',[]):
            if not isinstance(item,dict): continue
            for key in ('input','output','reasoning','cacheRead','cacheWrite','totalTokens'):
                value=item.get(key)
                if isinstance(value,(int,float)) and not isinstance(value,bool): usage[key]=usage.get(key,0)+value
    return {'run':run.name,'model':meta.get('model'),'provider':meta.get('provider'),
            'thinking_mode':meta.get('thinking_mode'),'implementation_fingerprint':meta.get('implementation_fingerprint'),
            'diff_sha256':fixture['diff_sha256'],'status':state.get('status'),
            'exploration_seconds':state.get('stages',{}).get('head-exploration',{}).get('elapsed_seconds'),
            'agent_model_requests':requests,'agent_usage_provider_reported':usage,
            'usage_note':'供应商口径不同；缓存或思考 token 可能已经包含在其他统计中。',
            'task_count':len(progress.get('tasks',[])),
            'findings':report.get('findings',[]),'clues':report.get('clues',[]),
            'limitations':report.get('limitations',[]),'manual_review':report.get('risk_review_required',[]),
            'cases':[{**case,'human_assessment':annotations.get(case['id'],{'status':'unassessed','note':'尚未人工评估'})} for case in fixture['cases']]}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run',type=Path)
    parser.add_argument('--annotations',type=Path)
    parser.add_argument('--reference',type=Path,default=CASES,help='fixed-snapshot case fixture')
    args=parser.parse_args()
    annotations=json.loads(args.annotations.read_text()) if args.annotations else None
    print(json.dumps(summarize(args.run,annotations,args.reference),ensure_ascii=False,indent=2))


if __name__=='__main__':main()
