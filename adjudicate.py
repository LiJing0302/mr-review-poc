#!/usr/bin/env python3
"""Human-only adjudication and scoring. Never sends annotations to a model."""
import argparse, collections, json, pathlib, sys
from verify_review import review_fingerprint


def load(path): return json.loads(pathlib.Path(path).read_text())


def evidence_link_audit(review, human, events=None):
    """Locate links for human inspection; matching a path does not prove impact."""
    candidates={x.get('id'):x for x in review.get('findings',[]) if isinstance(x,dict)}
    calls={x.get('id'):x for x in (review.get('exploration_evidence') or {}).get('tool_calls',[]) if isinstance(x,dict)}
    outputs={}
    for event in events or []:
        if isinstance(event,dict) and event.get('type')=='tool_execution_end' and event.get('toolCallId'):
            outputs[event['toolCallId']]=event.get('result')
    rows=[]
    for item in human.get('ground_truth',[]):
        if not isinstance(item,dict): continue
        path=item.get('file','');matches=[]
        for ident in item.get('found_by',[]) if isinstance(item.get('found_by'),list) else []:
            finding=candidates.get(ident,{})
            candidate=finding.get('candidate',finding) if isinstance(finding,dict) else {}
            matches.append({'candidate_id':ident,'candidate_file':candidate.get('file'),
                            'same_file':bool(path and candidate.get('file')==path),
                            'semantic_confirmation':'human_required'})
        trace=item.get('found_in_trace');trace_result=None
        if isinstance(trace,dict):
            ident=trace.get('call_id');call=calls.get(ident,{});output=outputs.get(ident)
            content=json.dumps({'arguments':call.get('arguments'),'result':output},ensure_ascii=False)
            trace_result={'call_id':ident,'outcome':call.get('outcome'),
                          'output_available':output is not None,'path_mentioned':bool(path and path in content),
                          'semantic_confirmation':'human_required'}
        rows.append({'file':path,'candidate_links':matches,'trace_link':trace_result})
    return {'items':rows,'notice':'路径命中仅供定位；是否发现真实影响关系仍需人工核对原始证据。'}


def assess(review, human):
    errors=[]
    trace_calls={x.get('id'):x for x in (review.get('exploration_evidence') or {}).get('tool_calls',[]) if isinstance(x,dict) and isinstance(x.get('id'),str)}
    if human.get('mr') != review.get('mr') or not review.get('mr'): errors.append('adjudication MR does not match review')
    if human.get('review_fingerprint') != review_fingerprint(review): errors.append('adjudication does not match reviewed candidates and snapshot')
    findings=review.get('findings',[]); ids=[x.get('id') for x in findings]
    records=human.get('findings',[])
    if not isinstance(records,list): return {'complete':False,'errors':['findings must be an array'],'metrics':None}
    record_ids=[r.get('id') for r in records if isinstance(r,dict)]
    if len(record_ids)!=len(ids) or set(record_ids)!=set(ids) or len(set(record_ids))!=len(ids): errors.append('finding IDs must match the reviewed run exactly')
    if human.get('status')!='complete': errors.append('human adjudication is not marked complete')
    if not isinstance(human.get('adjudicator'),str) or not human['adjudicator'].strip(): errors.append('missing adjudicator')
    if not isinstance(human.get('reviewed_at'),str) or not human['reviewed_at'].strip(): errors.append('missing reviewed_at')
    if human.get('ground_truth_status')!='complete': errors.append('ground truth is not marked complete')
    if human.get('ground_truth_provenance') not in ('sealed_before_review','retrospective'):
        errors.append('ground truth provenance must state whether it was sealed before review')
    if human.get('sample_category') is not None and (not isinstance(human['sample_category'],str) or not human['sample_category'].strip()):
        errors.append('sample_category must be a non-empty string when present')
    for r in records:
        if not isinstance(r,dict): errors.append('invalid human finding'); continue
        if r.get('human_verdict') not in ('supported','false_positive','unconfirmed'): errors.append('finding verdict must be supported, false_positive or unconfirmed')
        if r.get('human_verdict')=='supported' and r.get('human_category') not in ('confirmed','preexisting'): errors.append('supported finding needs human_category confirmed or preexisting')
        if r.get('human_verdict') in ('false_positive','unconfirmed') and r.get('human_category') not in (None,''): errors.append('unsupported finding cannot have a confirmed or preexisting category')
        if r.get('human_verdict') in ('supported','false_positive') and (not isinstance(r.get('evidence'),str) or not r['evidence'].strip()): errors.append('decided finding must have human evidence')
    truth=human.get('ground_truth',[])
    if not isinstance(truth,list): errors.append('ground_truth must be an array'); truth=[]
    files=[]; found=set(); found_by_candidate=set(); found_by_trace=set()
    for item in truth:
        if not isinstance(item,dict) or not all(isinstance(item.get(k),str) and item[k].strip() for k in ('file','relationship','evidence')):
            errors.append('ground truth entry needs file, relationship and evidence'); continue
        files.append(item['file']); matched=item.get('found_by',[])
        if not isinstance(matched,list) or any(x not in ids for x in matched): errors.append('ground truth found_by must reference known finding IDs');continue
        trace=item.get('found_in_trace')
        trace_valid=False
        if trace:
            if not isinstance(trace,dict) or not isinstance(trace.get('call_id'),str) or not isinstance(trace.get('relationship_evidence'),str) or not trace['relationship_evidence'].strip():
                errors.append('found_in_trace requires call_id and relationship_evidence');continue
            call=trace_calls.get(trace['call_id'])
            if not call or call.get('outcome')!='success': errors.append('trace call must exist and have succeeded')
            else: trace_valid=True
        # A matched issue must itself be supported by an adjudicator, not merely have a matching path.
        supported={r['id'] for r in records if isinstance(r,dict) and r.get('human_verdict')=='supported'}
        if any(x not in supported for x in matched): errors.append('ground truth matches must reference supported findings')
        if matched: found_by_candidate.add(item['file']); found.add(item['file'])
        if trace_valid: found_by_trace.add(item['file']); found.add(item['file'])
    if len(files)!=len(set(files)): errors.append('duplicate ground truth files')
    risks=human.get('unconfirmed_risks',[])
    expected_risks=len(review.get('unconfirmed_risks',[]))
    if not isinstance(risks,list) or len(risks)!=expected_risks or {r.get('index') for r in risks if isinstance(r,dict)}!=set(range(1,expected_risks+1)):
        errors.append('risk indices must cover all original risks')
    else:
        for r in risks:
            if r.get('human_verdict') not in ('confirmed_true','confirmed_false','unconfirmed'): errors.append('risk verdict is invalid')
            if r.get('human_verdict') in ('confirmed_true','confirmed_false') and (not isinstance(r.get('evidence'),str) or not r['evidence'].strip()): errors.append('decided risk must have human evidence')
    counts=collections.Counter(r.get('human_verdict') for r in records if isinstance(r,dict)); rc=collections.Counter(r.get('human_verdict') for r in risks if isinstance(r,dict))
    ratio=lambda n,d:round(n/d,4) if d else None
    metrics=None if errors else {'ground_truth_files':len(files),'found_ground_truth_files':len(found),'missed_ground_truth_files':sorted(set(files)-found),'file_recall':ratio(len(found),len(files)),
        'found_by_supported_finding_files':sorted(found_by_candidate),'found_in_trace_files':sorted(found_by_trace),
        'trace_only_files':sorted(found_by_trace-found_by_candidate),
        'supported_findings':counts['supported'],'false_positives':counts['false_positive'],'unconfirmed_findings':counts['unconfirmed'],
        'metric_schema':2,'supported_precision':ratio(counts['supported'],counts['supported']+counts['false_positive']),
        'precision_among_decided':ratio(counts['supported'],counts['supported']+counts['false_positive']),
        'supported_rate':ratio(counts['supported'],len(records)),'unconfirmed_rate':ratio(counts['unconfirmed'],len(records)),
        'false_positive_rate':ratio(counts['false_positive'],len(records)),
        'introduced_findings':sum(r.get('human_verdict')=='supported' and r.get('human_category')=='confirmed' for r in records),
        'preexisting_findings':sum(r.get('human_verdict')=='supported' and r.get('human_category')=='preexisting' for r in records),
        'risk_true_rate_among_closed':ratio(rc['confirmed_true'],rc['confirmed_true']+rc['confirmed_false']),
        'ground_truth_provenance':human.get('ground_truth_provenance')}
    classified=None
    if not errors:
        by_id={f['id']:f for f in findings}
        classified={'confirmed':[],'needs_validation':[],'preexisting':[],'false_positive':[]}
        for record in records:
            verdict=record['human_verdict']
            category=record['human_category'] if verdict=='supported' else ('needs_validation' if verdict=='unconfirmed' else 'false_positive')
            classified[category].append({'id':record['id'],'candidate':by_id[record['id']].get('candidate'),
                                         'human_evidence':record.get('evidence',''),'notes':record.get('notes','')})
    aggregate=None if errors else {'schema_version':2,'review_fingerprint':review_fingerprint(review),
        'mr':review['mr'],'snapshot':review.get('snapshot'),'category':human.get('sample_category') or 'uncategorized',
        'ground_truth_provenance':human['ground_truth_provenance'],
        'found_files':len(found),'ground_truth_files':len(files),'supported':counts['supported'],
        'false_positive':counts['false_positive'],'unconfirmed':counts['unconfirmed'],
        'risk_true':rc['confirmed_true'],'risk_closed':rc['confirmed_true']+rc['confirmed_false'],
        'introduced':metrics['introduced_findings'],'preexisting':metrics['preexisting_findings'],
        'configuration':review.get('configuration') or review.get('verification_identity'), 'report_fingerprint':review.get('report_fingerprint')}
    return {'complete':not errors,'errors':errors,'warnings':(['model report changed since adjudication; candidate annotations were reused'] if human.get('report_fingerprint') and human.get('report_fingerprint')!=review.get('report_fingerprint') else []),'metrics':metrics,'human_classified_findings':classified,'aggregate_input':aggregate,'evidence_link_audit':evidence_link_audit(review,human)}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--review',required=True);p.add_argument('--human',required=True);p.add_argument('--output');p.add_argument('--events',help='原始 events.jsonl，供人工核对轨迹输出');a=p.parse_args()
    review,human=load(a.review),load(a.human);result=assess(review,human)
    if a.events:
        with pathlib.Path(a.events).open() as stream:
            events=[json.loads(line) for line in stream if line.strip()]
        result['evidence_link_audit']=evidence_link_audit(review,human,events)
    text=json.dumps(result,ensure_ascii=False,indent=2)+'\n'
    if a.output: pathlib.Path(a.output).write_text(text)
    print(text,end='')
    if not result['complete']: sys.exit(2)
if __name__=='__main__':main()
