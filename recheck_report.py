#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reapply current checks to saved model verdicts without rerunning the model."""
import argparse, collections, copy, json, pathlib, subprocess, sys
import verify_review as v
from runtime import digest, run_process


def recheck(manifest, report):
    expected=[(x['id'],x['candidate']) for x in manifest['candidates']]
    actual=[(x.get('id'),x.get('candidate')) for x in report.get('findings',[]) if isinstance(x,dict)]
    meta=manifest['metadata']
    if actual!=expected or report.get('mr')!=meta['url']:
        raise ValueError('saved review does not match candidate report')
    snap=report.get('snapshot',{})
    if (snap.get('head_sha'),snap.get('diff_base_sha'),snap.get('target_sha'))!=(meta['head_sha'],meta['baselines']['diff_base_sha'],meta['base_sha']):
        raise ValueError('saved review does not match fixed snapshots')
    result=copy.deepcopy(report); repo=v.evidence_repo(meta)
    for candidate,item in zip(manifest['candidates'],result['findings']):
        verdict=item.get('model_verdict'); checks=v.automatic_checks(verdict,candidate,repo,meta)
        item['automatic_checks']=checks
        item['classification']=checks['derived_classification'] if checks['passed'] else 'needs_validation'
    counts=collections.Counter(x['classification'] for x in result['findings'])
    v.update_completion(result)
    result['evidence_schema']=2
    result['claim_policy']=v.claim_review.POLICY_VERSION
    result['exploration_status']=manifest.get('exploration_status',{})
    source=pathlib.Path(manifest.get('source_run',''))
    if (source/'exploration-evidence.json').exists():result['exploration_evidence']=v.read_json(source/'exploration-evidence.json')
    result['notice']='离线重新运行当前自动检查，未重新调用模型；原模型结论保留，所有分类仍待人工核实。'
    result['summary']=(f"共 {len(result['findings'])} 条候选；模型认为成立 {counts['confirmed']}、待验证 {counts['needs_validation']}、"
                       f"已有问题 {counts['preexisting']}、不支持 {counts['rejected']}。所有分类均待人工复核。")
    result['recheck_note']='依据保存的模型输出与固定快照重新检查；历史批次未重新执行。'
    result.pop('report_fingerprint',None)
    result['report_fingerprint']=digest(result)
    return result


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--run',required=True,type=pathlib.Path);p.add_argument('--verification',required=True,type=pathlib.Path);p.add_argument('--output',required=True,type=pathlib.Path)
    a=p.parse_args();meta=v.read_json(a.run/'metadata.json')
    manifest=v.resume_manifest(a.run,a.verification,meta['provider'],meta['model'])
    result=recheck(manifest,v.read_json(a.verification/'verified-review.json'))
    a.output.mkdir(mode=0o700,parents=True,exist_ok=False)
    v.write_json(a.output/'verified-review.json',result)
    (a.output/'复核报告.md').write_text(v.render_report(result))
    form=run_process([sys.executable,str(v.ROOT/'human_review.py'),'--review',str(a.output/'verified-review.json'),'--output',str(a.output/'人工裁决.html')],stdin=subprocess.DEVNULL,timeout=60)
    if form.returncode: raise RuntimeError('rechecked report saved but form generation failed')
    print('Offline recheck saved:',a.output)

if __name__=='__main__':
    try: main()
    except (ValueError,RuntimeError,OSError,json.JSONDecodeError) as exc:
        print('ERROR:',exc,file=sys.stderr);sys.exit(1)
