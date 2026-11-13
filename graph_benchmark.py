"""Verify a fixed-source graph reference and collect human graph adjudications."""
import argparse
import collections
import json
from pathlib import Path
import subprocess


def verify_reference(repo, reference):
    """Read immutable Git objects; never infer source identity from a directory name."""
    sha=reference.get('head'); errors=[]; sources={}
    if not isinstance(sha,str) or len(sha)!=40 or any(c not in '0123456789abcdef' for c in sha):
        return ['invalid head SHA']
    for case in reference.get('cases',[]):
        for entry in case.get('evidence',[]):
            path=entry.get('file'); line=entry.get('line'); expected=entry.get('contains')
            if (not isinstance(path,str) or path.startswith('/') or '..' in Path(path).parts or
                    type(line) is not int or line<1 or not isinstance(expected,str) or not expected):
                errors.append(f"{case.get('id')}: invalid source evidence");continue
            if path not in sources:
                proc=subprocess.run(['git','-C',str(repo),'show',f'{sha}:{path}'],
                                    capture_output=True,text=True,timeout=20)
                sources[path]=proc.stdout.splitlines() if proc.returncode==0 else None
            lines=sources[path]
            if lines is None or line>len(lines) or expected not in lines[line-1]:
                errors.append(f"{case.get('id')}: source evidence mismatch: {path}:{line}")
    return errors


def assess(reference, observations):
    """Keep unassessed relations explicit; labels are human judgments, not model facts."""
    cases=reference.get('cases',[]); ids={c.get('id') for c in cases}; errors=[]; output={}
    if len(ids)!=len(cases) or None in ids: raise ValueError('invalid reference IDs')
    if not isinstance(observations,dict): raise ValueError('observations must be an object')
    if observations.get('head')!=reference.get('head'): errors.append('observation head differs from reference')
    backends=observations.get('backends',{})
    if not isinstance(backends,dict): raise ValueError('backends must be an object')
    for name in ('codegraph','codebase_memory'):
        backend=backends.get(name,{})
        if not isinstance(backend,dict): errors.append(name+': invalid backend');continue
        rows=backend.get('relations',[])
        if not isinstance(rows,list): errors.append(name+': invalid relations');continue
        seen=set(); encountered=set(); counts=collections.Counter(); valid=[]
        for row in rows:
            if not isinstance(row,dict):errors.append(name+': invalid relation');continue
            ident=row.get('id');status=row.get('status')
            if ident not in ids or ident in encountered:
                errors.append(name+': unknown or duplicate relation ID '+str(ident));continue
            encountered.add(ident)
            if status not in ('correct','omitted','incorrect','undetermined'):
                errors.append(name+': invalid status for '+ident);continue
            if not isinstance(row.get('basis'),str) or not row['basis'].strip():
                errors.append(name+': missing human basis for '+ident);continue
            if any(not isinstance(row.get(k),str) or not row[k].strip() for k in ('query','raw_artifact','reviewer')):
                errors.append(name+': missing query, raw artifact or reviewer for '+ident);continue
            seen.add(ident);counts[status]+=1;valid.append(row)
        unassessed=sorted(ids-seen)
        if backend.get('index_head')!=reference.get('head'):
            errors.append(name+': fixed snapshot index not verified')
        pages=backend.get('pages_complete')
        if pages is not None and type(pages) is not bool: errors.append(name+': invalid pagination state')
        output[name]={'counts':dict(counts),'unassessed':unassessed,'pages_complete':pages,
                      'index_head':backend.get('index_head'),'relations':valid}
    return {'complete':not errors and all(not x['unassessed'] and x['pages_complete'] is True for x in output.values()) and len(output)==2,
            'errors':errors,'backends':output,
            'notice':'状态是人工标注；完整分页也不能证明动态图、调用条件或代码缺陷。'}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',required=True);parser.add_argument('--reference',required=True)
    parser.add_argument('--observations');parser.add_argument('--output')
    args=parser.parse_args();reference=json.loads(Path(args.reference).read_text())
    errors=verify_reference(args.repo,reference)
    result={'reference_errors':errors,'head':reference.get('head')}
    if args.observations:result['assessment']=assess(reference,json.loads(Path(args.observations).read_text()))
    text=json.dumps(result,ensure_ascii=False,indent=2)+'\n'
    if args.output:Path(args.output).write_text(text)
    print(text,end='')
    if errors or (args.observations and not result['assessment']['complete']):raise SystemExit(2)


if __name__=='__main__':main()
