#!/usr/bin/env python3
"""Capture exploration activity without treating tool calls as proof of coverage."""
import json


def codegraph_status(index_ready, calls, required=False, index_error=None, extension_present=None):
    graph_calls=[x for x in calls if x['tool']=='codegraph_explore']
    succeeded=any(x['outcome']=='success' for x in graph_calls)
    state=('unavailable' if not index_ready else 'succeeded' if succeeded else 'not_called' if not graph_calls else 'failed' if any(x['outcome']=='error' for x in graph_calls) else 'no_result')
    tool_availability='unavailable' if not index_ready else ('confirmed' if any(x['outcome'] in ('success','error') for x in graph_calls) else 'unverified')
    return {'index_ready':index_ready,'extension_present':extension_present,'tool_availability':tool_availability,
            'state':state,'policy':'required' if required else 'optional','index_error':index_error}


def summarize(events, changes):
    calls=[];by_id={}
    for event in events:
        kind=event.get('type');call_id=event.get('toolCallId')
        if kind=='tool_execution_start':
            record={'sequence':len(calls)+1,'id':call_id,'tool':event.get('toolName'),
                    'arguments':event.get('args',{}),'outcome':'not_observed', 'phase':event.get('phase'),
                    'snapshot':event.get('snapshot')}
            calls.append(record)
            if call_id is not None: by_id[call_id]=record
        elif kind=='tool_execution_end' and call_id in by_id:
            by_id[call_id]['outcome']='error' if event.get('isError') else 'success'
            if by_id[call_id]['tool']=='codegraph_explore' and not event.get('isError'):
                details=(event.get('result') or {}).get('details') or {}
                by_id[call_id]['graph_limit']=details.get('mr_review_graph') or {'scope_limited':True,'metadata_missing':True}
    return {'schema_version':1,'changed_files':changes,'tool_calls':calls,
            'coverage_status':'not_established',
            'notice':'工具调用及变更文件只说明活动和范围，不证明内容被阅读、依赖被穷尽或影响被核实。'}


def from_events_file(path,changes):
    events=[]
    with open(path) as source:
        for line in source:
            try: event=json.loads(line)
            except json.JSONDecodeError: continue
            if isinstance(event,dict):events.append(event)
    return summarize(events,changes)
