#!/usr/bin/env python3
"""Aggregate completed adjudicate.py outputs; preserve ground-truth provenance."""
import argparse, collections, json, pathlib, sys
from runtime import digest


def aggregate(documents):
    groups=collections.defaultdict(lambda:[0,0]); provenance=collections.Counter();seen=set()
    totals=collections.Counter();configurations={};sources=collections.defaultdict(collections.Counter)
    keys=('found_files','ground_truth_files','supported','false_positive','unconfirmed','risk_true','risk_closed')
    for doc in documents:
        if not isinstance(doc,dict) or doc.get('complete') is not True or doc.get('errors') or not isinstance(doc.get('aggregate_input'),dict):
            raise ValueError('each input must be a completed adjudicate.py result')
        x=doc['aggregate_input']; fingerprint=x.get('review_fingerprint')
        config=digest(x.get('configuration'))
        mr=x.get('mr'); snapshot=x.get('snapshot')
        if not isinstance(mr,str) or not mr.strip(): raise ValueError('missing MR identity')
        if snapshot is not None and not isinstance(snapshot,dict): raise ValueError('invalid snapshot identity')
        # Older scores did not persist snapshot identity: treat same-MR entries
        # conservatively as duplicates and regenerate them to distinguish snapshots.
        snapshot_key=digest({k:snapshot.get(k) for k in ('head_sha','diff_base_sha','target_sha')}) if snapshot else None
        identity=(mr,snapshot_key,config)
        duplicate=any(old_mr==mr and old_config==config and
                      (old_snapshot is None or snapshot_key is None or old_snapshot==snapshot_key)
                      for old_mr,old_snapshot,old_config in seen)
        if x.get('schema_version') not in (1,2) or not isinstance(fingerprint,str) or not fingerprint or duplicate:
            raise ValueError('missing, unsupported or duplicate MR snapshot and configuration')
        seen.add(identity)
        if any(isinstance(x.get(k),bool) or not isinstance(x.get(k),int) or x[k]<0 for k in keys): raise ValueError('invalid counts')
        if x['found_files']>x['ground_truth_files'] or x['risk_true']>x['risk_closed']: raise ValueError('inconsistent counts')
        category=x.get('category'); source=x.get('ground_truth_provenance')
        if not isinstance(category,str) or not category.strip() or source not in ('sealed_before_review','retrospective'): raise ValueError('missing category or provenance')
        groups[category][0]+=x['found_files'];groups[category][1]+=x['ground_truth_files'];provenance[source]+=1
        for k in keys:totals[k]+=x[k]
        stratum=configurations.setdefault(config,{'configuration':x.get('configuration'),'cases':0,'counts':collections.Counter()})
        stratum['cases']+=1
        for k in keys:
            stratum['counts'][k]+=x[k];sources[source][k]+=x[k]
    ratio=lambda n,d:round(n/d,4) if d else None
    def metrics(counts):
        total=counts['supported']+counts['false_positive']+counts['unconfirmed']
        return {'file_recall':ratio(counts['found_files'],counts['ground_truth_files']),
                'precision_among_decided':ratio(counts['supported'],counts['supported']+counts['false_positive']),
                'supported_rate':ratio(counts['supported'],total),'unconfirmed_rate':ratio(counts['unconfirmed'],total)}
    return {'cases':len(documents),'provenance_counts':dict(provenance),
        'file_recall':ratio(totals['found_files'],totals['ground_truth_files']),
        'found_files':totals['found_files'],'ground_truth_files':totals['ground_truth_files'],
        'recall_by_category':{k:{'found':a,'total':b,'recall':ratio(a,b)} for k,(a,b) in groups.items()},
        'by_configuration':{key:{'configuration':x['configuration'],'cases':x['cases'],**metrics(x['counts'])} for key,x in configurations.items()},
        'by_provenance':{key:metrics(x) for key,x in sources.items()},
        'mixed_configurations':len(configurations)>1,
        'metric_schema':2,
        'supported_precision':ratio(totals['supported'],totals['supported']+totals['false_positive']),
        'precision_among_decided':ratio(totals['supported'],totals['supported']+totals['false_positive']),
        'supported_rate':ratio(totals['supported'],totals['supported']+totals['false_positive']+totals['unconfirmed']),
        'unconfirmed_rate':ratio(totals['unconfirmed'],totals['supported']+totals['false_positive']+totals['unconfirmed']),
        'introduced_findings':sum(d['aggregate_input'].get('introduced',0) for d in documents),
        'preexisting_findings':sum(d['aggregate_input'].get('preexisting',0) for d in documents),
        'category_split_complete':all(d['aggregate_input']['schema_version']==2 for d in documents),
        'false_positives':totals['false_positive'],'unconfirmed_findings':totals['unconfirmed'],
        'confirmed_risks_true_rate':ratio(totals['risk_true'],totals['risk_closed']),
        'note':'来源为人工声明；事后整理样本不是盲测，混合统计不能称为盲测结果。'}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('adjudications',nargs='+');a=p.parse_args()
    docs=[json.loads(pathlib.Path(path).read_text()) for path in a.adjudications]
    print(json.dumps(aggregate(docs),ensure_ascii=False,indent=2))

if __name__=='__main__':
    try:main()
    except (ValueError,KeyError,OSError,json.JSONDecodeError) as exc:print('ERROR:',exc,file=sys.stderr);sys.exit(1)
