#!/usr/bin/env python3
"""Start a fresh verification attempt against an existing completed exploration."""
import argparse, fcntl, pathlib, sys, uuid
import verify_review
from runtime import RunState


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--run',required=True); parser.add_argument('--agent-dir',required=True)
    parser.add_argument('--provider',required=True); parser.add_argument('--model',required=True)
    parser.add_argument('--timeout',type=float,default=1800)
    args=parser.parse_args(); run=pathlib.Path(args.run).resolve()
    meta=verify_review.read_json(run/'metadata.json')
    if meta.get('provider')!=args.provider or meta.get('model')!=args.model:
        raise ValueError('model differs from the exploration configuration')
    with (run/'.run.lock').open('a') as lock:
        try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise ValueError('this run is already active')
        state_data=verify_review.read_json(run/'state.json')
        required=('snapshots','head-exploration') if meta.get('protocol_version')=='review-3-multi-agent' else ('snapshots','head-exploration','scope-audit')
        if any(state_data.get('stages',{}).get(x,{}).get('status')!='completed' for x in required):
            raise ValueError('exploration is not complete')
        problems=verify_review.snapshot_errors(pathlib.Path(meta['worktree']),meta['head_sha'])
        if problems: raise ValueError('; '.join(problems))
        out=run/'verification'
        if out.exists():
            archive=run/('verification-archive-'+uuid.uuid4().hex[:12])
            out.rename(archive)
            print('Previous verification archived:',archive.name,flush=True)
        state=RunState(run,meta['run_id'],True)
        state.stage('verification',lambda:verify_review.execute(run,out,args.agent_dir,args.provider,args.model,timeout=args.timeout))
        report=verify_review.read_json(run/'review.json')
        state.data['status']='completed_with_limits' if report.get('unconfirmed_risks') or report.get('limitations') or meta['baselines']['merge_status']=='conflicted' else 'completed'
        state.data['verification']='structurally_complete';state.save()

if __name__=='__main__':
    try: main()
    except (ValueError,RuntimeError,OSError) as exc:
        print('ERROR:',exc,file=sys.stderr);sys.exit(1)
