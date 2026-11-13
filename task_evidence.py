"""Run-local, snapshot-bound source evidence shared by exploration tasks.

This is a tool boundary, not an operating-system sandbox. It never runs model
supplied commands. Cached evidence is activity, not proof of review coverage.
"""
import collections
import copy
import json
import pathlib
import re
import threading
import subprocess
import time
import ast
import shlex

from runtime import decode_object, digest, run_process, write_json


class EvidenceStore:
    def __init__(self, root, head, diff, out, registry=None):
        self.root, self.head, self.out = pathlib.Path(root).resolve(), head, pathlib.Path(out)
        self.diff_text = diff
        self.registry = registry
        self.lock = threading.RLock()
        self.graph_ready = threading.Condition(self.lock)
        self.graph_pending = {}
        result = run_process(['git', 'ls-tree', '-r', '-z', '--name-only', head], cwd=self.root,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20, registry=registry)
        if result.returncode: raise ValueError('cannot enumerate fixed snapshot sources')
        self.tracked = set(result.stdout.rstrip('\0').split('\0'))
        self.diffs, self.head_paths = {}, {}
        def git_path(raw, prefix=False):
            # Git uses C-style octal escapes for non-ASCII filenames by default.
            if prefix:raw=raw.split('\t',1)[0]  # optional unified-diff timestamp delimiter
            if raw.startswith('"'):
                raw=ast.literal_eval(raw)
                try: raw=raw.encode('latin1').decode('utf-8')
                except (UnicodeError,ValueError): pass
            if prefix and raw.startswith(('a/','b/')):raw=raw[2:]
            return raw
        for section in re.split(r'(?=^diff --git )', diff, flags=re.M):
            old=re.search(r'^--- (.+)$',section,re.M)
            new=re.search(r'^\+\+\+ (.+)$',section,re.M)
            renamed_old=re.search(r'^rename from (.+)$',section,re.M)
            renamed_new=re.search(r'^rename to (.+)$',section,re.M)
            old=git_path(old[1],True) if old else git_path(renamed_old[1]) if renamed_old else None
            new=git_path(new[1],True) if new else git_path(renamed_new[1]) if renamed_new else None
            if old is None and new is None and section.startswith('diff --git '):
                header=section.splitlines()[0];fields=shlex.split(header[len('diff --git '):])
                matches=[name for name in self.tracked if header=='diff --git a/'+name+' b/'+name]
                if len(fields)==2:
                    old,new=(git_path(x,True) for x in fields)
                elif len(matches)==1:old=new=matches[0]
            for name in (old,new):
                if name and name!='/dev/null':
                    self.diffs[name]=section
                    self.head_paths[name]=new if new and new!='/dev/null' else None
        self.tasks, self.entries, self.cache, self.graph_cache = {}, {}, {}, {}
        self.metrics = collections.Counter()
        (self.out/'shared-evidence').mkdir(exist_ok=True)

    def _persist(self):
        write_json(self.out/'shared-evidence.json', {
            'snapshot': self.head, 'metrics': dict(self.metrics),
            'tasks': {k: {x: v[x] for x in ('task', 'status', 'resolution', 'report', 'delivered', 'pending_clues', 'appended_ids', 'records', 'record_attempts')}
                      for k, v in self.tasks.items()},
            'evidence': [{k: v.get(k) for k in ('id', 'kind', 'file', 'start_line', 'end_line', 'query')}
                         for v in self.entries.values()]})

    def register(self, task):
        with self.lock:
            self.tasks[task['id']] = {'task': task, 'status': 'active', 'resolution': None,
                'allowed': {task['change_file']}, 'delivered': [], 'report': None, 'pending_clues': [], 'appended_ids': [], 'records': {}, 'record_attempts': []}
            self._persist()

    def mark_failed(self, task_id):
        """Close only active tasks; a late failure cannot overwrite a finish."""
        with self.lock:
            task = self.tasks[task_id]
            if task['status'] != 'active': return False
            task['status'] = 'failed'
            self._persist()
            return True

    def _path(self, name):
        if not isinstance(name, str) or name not in self.tracked:
            raise ValueError('source must be an exact tracked path in the fixed snapshot')
        path = (self.root/name).resolve()
        if not path.is_relative_to(self.root) or not path.is_file():
            raise ValueError('source is unavailable inside the fixed worktree; record a limitation')
        return path

    def _entry(self, data):
        ident = 'E'+digest({'head': self.head, **data})[:20]
        if ident not in self.entries:
            data = {'id': ident, **data}; self.entries[ident] = data
            write_json(self.out/'shared-evidence'/(ident+'.json'), data)
        return self.entries[ident]

    def _deliver(self, task_id, entry):
        task = self.tasks[task_id]
        if entry.get('kind') == 'source': self._imports(task_id,entry)
        if entry.get('kind') == 'search':
            for match in entry.get('matches', []):
                self._imports(task_id, match)
        if entry.get('kind') == 'graph': task['allowed'].update(entry.get('files',[]))
        repeated = entry['id'] in task['delivered']
        shared = any(entry['id'] in t['delivered'] for k, t in self.tasks.items() if k != task_id)
        if not repeated: task['delivered'].append(entry['id'])
        self.metrics['repeat_reads' if repeated else 'shared_hits' if shared else 'new_deliveries'] += 1
        self._persist()
        if repeated:
            return {'id': entry['id'], 'already_delivered': True,
                    **({'is_error': True} if entry.get('is_error') else {}),
                    'notice': '原文已在上下文中，不重复返回；请使用该证据完成尚未闭合的条件。'}
        return {**entry, 'shared_cache_hit': shared}

    def _source(self, file, start=1, count=60):
        if type(start) is not int or start < 1 or type(count) is not int or not 1 <= count <= 100:
            raise ValueError('read requires start_line >= 1 and line_count between 1 and 100')
        key = (file, start, count)
        if key in self.cache: return self.entries[self.cache[key]]
        path = self._path(file)
        lines, chars, end, more = [], 0, start-1, False
        with path.open(errors='replace') as stream:
            for i, line in enumerate(stream, 1):
                if i < start: continue
                if i >= start+count or chars+len(line) > 6000:
                    more = True; break
                lines.append(f'{i}: {line.rstrip()}'); chars += len(line); end = i
        # A huge single line must not masquerade as EOF.
        entry = self._entry({'kind': 'source', 'file': file, 'start_line': start,
            'end_line': end, 'text': '\n'.join(lines), 'truncated': more,
            'next_line': end+1 if more and end>=start else None,
            'limitation': '单行超过预览限制，未读取该行；记录限制或用图工具定位符号。' if more and end<start else ''})
        self.cache[key] = entry['id']; self.metrics['source_reads'] += 1
        return entry

    def _imports(self, task_id, entry):
        # Only grant observed imports/exports; equal field names are not dependencies.
        text, file = entry.get('text', ''), entry.get('file', '')
        for spec in re.findall(r'(?:from\s*|require\s*\(|import\s*\()\s*[\'\"]([^\'\"]+)', text):
            if spec.startswith('.'):
                stem = str(pathlib.PurePosixPath(file).parent/spec)
                import posixpath
                stem = posixpath.normpath(stem)
                candidates = [stem+ext for ext in ('', '.ts', '.tsx', '.js', '.jsx', '.json', '/index.ts', '/index.tsx', '/index.js')]
            elif '/' in spec and spec.startswith(('@', '~')):
                suffix = spec.split('/', 1)[1]
                candidates = [p for p in self.tracked if any(p.endswith('/'+suffix+ext)
                              for ext in ('', '.ts', '.tsx', '.js', '.jsx', '/index.ts', '/index.tsx'))]
                if len(candidates)>1: candidates=[]  # ambiguous alias: use exact-symbol search instead
            else: candidates=[]
            self.tasks[task_id]['allowed'].update(p for p in candidates if p in self.tracked)

    def _observed_imported_member(self, task, query):
        """Recognize an exact member access rooted in an imported binding.

        This grants a bounded lookup, not proof that a matching result is related.
        Evidence must already have been delivered to this task.
        """
        identifier=r'[A-Za-z_$][\w$]*'
        if not re.fullmatch(identifier+r'(?:\.'+identifier+r')*',query): return False
        for ident in task['delivered']:
            text=self.entries[ident].get('text','')
            for access in re.finditer(r'(?<![\w$.])('+identifier+r')\.('+identifier+r'(?:\.'+identifier+r')*)(?![\w$])',text):
                root, member=access.groups()
                if query not in (root+'.'+member, member): continue
                # Named imports, namespace imports, and default imports. A
                # random object property alone never grants repository scope.
                imports=re.findall(r'\bimport\s+([^;\n]+?)\s+from\s*[\'"][^\'"]+[\'"]',text)
                for clause in imports:
                    bindings=[]
                    named=re.search(r'\{([^}]*)\}',clause)
                    if named:
                        bindings.extend(part.strip().split()[-1] for part in named[1].split(',') if part.strip())
                    namespace=re.search(r'\*\s+as\s+('+identifier+r')',clause)
                    if namespace: bindings.append(namespace[1])
                    default=re.match(r'(?:type\s+)?('+identifier+r')\s*(?:,|$)',clause.strip())
                    if default: bindings.append(default[1])
                    if root in bindings: return True
        return False

    def packet(self, task_id):
        with self.lock:
            task = self.tasks[task_id]['task']; file = task['change_file']
            if file not in self.diffs:raise ValueError('fixed diff for assigned task is unavailable; cannot infer an empty change')
            diff=self.diffs[file];head_file=self.head_paths.get(file)
            if head_file:self.tasks[task_id]['allowed'].add(head_file)
            pages = [diff[i:i+12000] for i in range(0, len(diff), 12000)] or ['']
            de = self._entry({'kind': 'diff', 'file': file, 'page': 1, 'page_count': len(pages), 'text': pages[0]})
            excerpts = [self._deliver(task_id, de)]
            # Only include related sections from global diff pages the planner cited
            # and the dispatcher verified were read. Keep a bounded preview.
            from planner_input import prepare
            global_pages = prepare(self.diff_text)['pages']
            cited=[]
            for ref in task.get('diff_refs', []):
                section=self.diffs.get(ref.get('file')); page=ref.get('page')
                if not section or type(page) is not int or not 1<=page<=len(global_pages): continue
                start=self.diff_text.find(section); pg=global_pages[page-1]
                lo=max(start,pg['start_char']); hi=min(start+len(section),pg['end_char'])
                if lo>=hi: continue
                body=self.diff_text[lo:hi]; shown=body[:6000]
                entry=self._entry({'kind':'planner_diff_reference','file':ref['file'],'global_page':page,
                    'text':shown,'truncated':len(body)>len(shown),
                    'notice':'该固定 diff 页与文件的交集；截断时可用 read_task_diff 按文件分页。' if len(body)>len(shown) else '该固定 diff 页与文件的交集。'})
                if len(cited)<3:cited.append(self._deliver(task_id,entry))
            excerpts.extend(cited)
            ranges = []
            for m in re.finditer(r'^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@', diff, re.M):
                start = max(1, int(m[1])-12); end = int(m[1])+min(int(m[2] or 1), 50)+12
                if ranges and start <= ranges[-1][1]+1: ranges[-1] = (ranges[-1][0], max(end, ranges[-1][1]))
                else: ranges.append((start, end))
            for start, end in ranges[:3]:
                if head_file not in self.tracked: break  # deleted path
                entry = self._source(head_file, start, min(80, end-start+1)); self._imports(task_id, entry)
                excerpts.append(self._deliver(task_id, entry))
            return {'task': task, 'snapshot': self.head, 'snapshot_verified_by_runner': True,
                'evidence': excerpts, 'remaining_changed_ranges': [list(r) for r in ranges[3:]],
                'cited_diff_total':len(task.get('diff_refs',[])), 'cited_diff_delivered':len(cited),
                'head_path':head_file,'source_notice':'文件在head已删除，以删除diff及消费者证据核查。' if head_file is None else '',
                'other_tasks': self.assignments(task_id),
                'notice': '只处理分配线索。其他任务已负责的问题不重复评审；确需共享祖先证据可查询共享包。'}

    def assignments(self, task_id):
        return [{'id': k, 'change_file': v['task']['change_file'], 'question': v['task']['question'],
                 'status': v['status'], 'resolution': v['resolution']}
                for k, v in self.tasks.items() if k != task_id]

    def active(self, task_id):
        if task_id not in self.tasks: raise ValueError('unknown exploration task')
        if self.tasks[task_id]['status'] != 'active':
            raise ValueError('task is already closed; further exploration is forbidden')

    def action(self, task_id, request, validator=None):
        with self.lock:
            self.active(task_id); task = self.tasks[task_id]; action = request.get('action')
            if action == 'updates':
                pending=list(task['pending_clues']);task['pending_clues'].clear()
                self._persist()
                return {'clues':pending,'notice':'新增线索必须逐条给出 clue_results；不重置任务预算。'}
            if action == 'read':
                file = request.get('file')
                if file not in task['allowed']:
                    raise ValueError('path has no observed relationship to this task; cite a real import/reference first')
                e = self._source(file, request.get('start_line', 1), request.get('line_count', 60))
                self._imports(task_id, e)
                return self._deliver(task_id, e)
            if action == 'diff':
                file = request.get('file') or task['task']['change_file']; page = request.get('page')
                if not isinstance(file,str) or file not in self.diffs: raise ValueError('file must be in the fixed MR diff')
                diff = self.diffs[file]
                pages = [diff[i:i+12000] for i in range(0,len(diff),12000)] or ['']
                if type(page) is not int or not 1 <= page <= len(pages): raise ValueError('invalid task diff page')
                return self._deliver(task_id, self._entry({'kind':'diff','file':file,
                    'page':page,'page_count':len(pages),'text':pages[page-1]}))
            if action == 'shared':
                ids = request.get('evidence_ids', [])
                if not isinstance(ids, list) or len(ids)>6: raise ValueError('request at most six evidence IDs')
                # Discovery metadata is bounded; text must be fetched by ID and belong to a known path.
                entries = [e for e in self.entries.values() if e['id'] in task['delivered']
                           or e.get('file') in task['allowed']
                           or set(e.get('files',[])) & task['allowed']
                           or any(m['file'] in task['allowed'] for m in e.get('matches',[]))]
                allowed = {e['id']: e for e in entries}
                if any(i not in allowed for i in ids): raise ValueError('shared evidence is outside observed task scope')
                return {'other_tasks': self.assignments(task_id), 'available': [
                    {k:e.get(k) for k in ('id','kind','file','start_line','end_line')} for e in entries[-20:]],
                    'evidence': [self._deliver(task_id, allowed[i]) for i in ids]}
            if action == 'direct_store':
                tool, args, result = request.get('tool'), request.get('args'), request.get('result')
                allowed = {'read', 'bash', 'grep', 'find', 'ls'} | {
                    'mcp__mr_cbm__'+name for name in ('search_graph','trace_path','query_graph',
                    'get_graph_schema','get_code_snippet','get_file_outline','search_code',
                    'check_index_coverage','index_status','get_architecture','detect_changes')}
                if tool not in allowed or not isinstance(args,dict) or not isinstance(result,dict):
                    raise ValueError('invalid direct tool result')
                content = result.get('content', [])
                if not isinstance(content,list): raise ValueError('invalid tool result content')
                text = '\n'.join(part.get('text','') for part in content if isinstance(part,dict) and part.get('type') == 'text')
                key = digest({'head':self.head,'tool':tool,'args':args,'result':result})
                artifact = self.out/'shared-evidence'/('direct-'+key+'.json')
                write_json(artifact, {'tool':tool,'args':args,'result':result})
                files = [f for f in self.tracked if f in text]
                e = self._entry({'kind':'direct','tool':tool,'args':args,'text':text[:6000],
                    'truncated':len(text)>6000,'files':files[:30],
                    'artifact':str(artifact.relative_to(self.out)),'is_error':bool(result.get('isError')),
                    'notice':'结果可能被工具或本预览截断；不能将局部结果或错误视为完整覆盖。'})
                task['allowed'].update(files[:30])
                self.metrics['direct_tool_results'] += 1
                return self._deliver(task_id,e)
            if action == 'record':
                from exploration_protocol import schema
                kind, key, raw_item = request.get('kind'), request.get('key'), request.get('item')
                item = raw_item
                errors = []
                if isinstance(raw_item, str):
                    try: item = decode_object(raw_item)
                    except (ValueError, TypeError) as exc: errors.append('item must be a valid JSON object: ' + str(exc))
                fields = {'finding': 'findings', 'clue_result': 'clue_results',
                          'risk': 'unconfirmed_risks', 'question': 'questions'}
                if kind not in (*fields, 'limitation') or not isinstance(key, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', key):
                    raise ValueError('invalid record kind or idempotency key')
                if not isinstance(item, dict): errors.append('item must be an object')
                elif kind == 'limitation':
                    if not isinstance(item.get('text'), str) or not item['text'].strip(): errors.append('limitation requires text')
                elif kind in ('finding', 'question'):
                    spec = copy.deepcopy(schema(True)['properties'][fields[kind]]['items'])
                    spec['additionalProperties'] = True
                    errors.extend(validator.schema_errors(item, spec))
                elif kind == 'clue_result':
                    if not isinstance(item.get('clue_id'), str) or item['clue_id'] not in {c.get('id') for c in task['task'].get('clues', [])}:
                        errors.append('unknown clue_id')
                    if item.get('status') not in ('ruled_out', 'needs_validation', 'found_candidate') or not isinstance(item.get('conclusion'), str) or not item['conclusion'].strip():
                        errors.append('invalid clue status or conclusion')
                    if not isinstance(item.get('unmet_conditions'), list): errors.append('missing unmet_conditions')
                else:
                    if any(not isinstance(item.get(k), str) or not item[k].strip() for k in ('id','file','question','what_would_close_it','change_relation','change_basis','scope')):
                        errors.append('risk requires attribution and scope')
                if isinstance(item, dict):
                    refs = item.get('evidence_ids', [])
                    if not isinstance(refs, list) or any(not isinstance(x, str) or x not in task['delivered'] for x in refs): errors.append('unknown or undelivered evidence IDs')
                    clues = item.get('clue_ids', [])
                    known = {c.get('id') for c in task['task'].get('clues', [])}
                    if not isinstance(clues, list) or any(x not in known for x in clues): errors.append('unknown clue IDs')
                    if kind == 'finding' and clues == [] and not (isinstance(item.get('new_issue_reason'), str) and item['new_issue_reason'].strip()):
                        errors.append('finding requires task clue_ids or new_issue_reason for a separate new issue')
                ident = kind + ':' + key
                old = task['records'].get(ident)
                expected=request.get('previous_digest')
                revising=bool(old and old['item'] != item and isinstance(expected,str) and expected==digest(old['item']))
                if old and old['item'] != item and not revising: errors.append('idempotency key already used with different content; provide previous_digest to revise')
                task['record_attempts'].append({'kind': kind, 'key': key, 'item': copy.deepcopy(raw_item), 'normalized_item': copy.deepcopy(item) if item is not raw_item else None, 'errors': errors,
                                                'previous_digest':expected})
                if not errors and (not old or revising):
                    task['records'][ident] = {'id': ident, 'kind': kind, 'item': copy.deepcopy(item),
                        'task_id': task_id, 'snapshot': self.head, 'at': time.time(), 'digest':digest(item),
                        'revision':old.get('revision',1)+1 if revising else 1}
                self._persist()
                return {'accepted': not errors, 'id': ident, 'errors': errors,
                        'digest':task['records'][ident]['digest'] if not errors else None,
                        'replayed': bool(old and not errors and not revising), 'revised':revising and not errors}
            if action == 'finish_records':
                from exploration_protocol import worker_errors, RECORD_CONSISTENCY_WARNINGS
                raw_resolution = request.get('resolution')
                resolution = raw_resolution
                if isinstance(raw_resolution, str):
                    try: resolution = decode_object(raw_resolution)
                    except (ValueError, TypeError): pass  # validator reports the invalid object
                task['record_attempts'].append({'kind':'finish_records', 'resolution':copy.deepcopy(raw_resolution)})
                self._persist()
                report = {'summary': request.get('summary'), 'findings': [], 'expansion_trace': [],
                          'unconfirmed_risks': [], 'questions': [], 'clue_results': [], 'resolution': resolution}
                fields = {'finding':'findings', 'risk':'unconfirmed_risks', 'question':'questions', 'clue_result':'clue_results'}
                for record in task['records'].values():
                    if record['kind'] in fields: report[fields[record['kind']]].append(copy.deepcopy(record['item']))
                report['recorded_limitations'] = [copy.deepcopy(record['item']) for record in task['records'].values()
                                                  if record['kind'] == 'limitation']
                provisional=worker_errors(report,task['delivered'],validator,allow_extensions=True)
                report['recorded_protocol_warnings']=[error for error in provisional if error in RECORD_CONSISTENCY_WARNINGS]
                # Use the same locked finish path, including pending clue checks.
                return self.action(task_id, {'action':'finish', 'report':report, 'recorded':True}, validator)
            if action == 'finish':
                from exploration_protocol import worker_errors
                report = request.get('report'); errors = worker_errors(report, task['delivered'], validator, allow_extensions=bool(request.get('recorded')))
                if task['pending_clues']:
                    return {'accepted':False,'errors':['存在尚未领取的新线索，请先调用 check_task_updates'], 'pending_clues':len(task['pending_clues'])}
                outcomes=report.get('clue_results',[]) if isinstance(report,dict) else []
                ids=[x.get('clue_id') for x in outcomes if isinstance(x,dict)] if isinstance(outcomes,list) else []
                if any(ids.count(cid)!=1 for cid in task['appended_ids']): errors.append('追加的每条线索必须恰好有一条独立 clue_results')
                if errors: return {'accepted': False, 'errors': errors}
                task.update(status=report['resolution']['status'], resolution=report['resolution'], report=report, recorded_finish=bool(request.get('recorded')))
                self._persist(); return {'accepted': True, 'resolution': task['resolution']}
            anchor = request.get('evidence_id')
            if anchor not in task['delivered']: raise ValueError('a delivered evidence_id is required')
            source = self.entries[anchor]
            reason = request.get('reason')
            if not isinstance(reason, str) or not reason.strip(): raise ValueError('state the unclosed condition and observed relationship')
            if action == 'search':
                query = request.get('symbol')
                if not isinstance(query, str) or not 3 <= len(query) <= 120 or '\n' in query or query not in source.get('text',''):
                    raise ValueError('search must use an exact symbol/import observed in cited evidence (3-120 characters)')
                scope=request.get('scope','known_paths')
                if scope not in ('known_paths','repository'):raise ValueError('invalid search scope')
                if scope=='repository':
                    q=re.escape(query);text=source.get('text','')
                    declaration=re.search(r'(?:\b(?:function|class|interface|type|enum)\s+|<)'+q+r'\b',text)
                    imported=any(query in line and re.search(r'\b(?:import|export)\b',line) for line in text.splitlines())
                    defined=re.search(r'\b(?:const|let|var)\s+'+q+r'\s*(?:[:=(])',text)
                    if not (declaration or imported or defined or self._observed_imported_member(task,query)):
                        raise ValueError('repository search needs an observed declaration/import/JSX reference or member access on an imported binding; field-name matches must stay in known paths')
                paths=sorted(task['allowed']) if scope=='known_paths' else []
                key = ('search', query, tuple(paths))
                if key in self.cache: e = self.entries[self.cache[key]]
                else:
                    result = run_process(['git','-c','core.quotepath=false','grep','-n','-I','-F','--no-color','-e',query,self.head,'--',*paths],
                        cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15, registry=self.registry)
                    if result.returncode not in (0,1): raise ValueError('fixed snapshot search failed; record limitation')
                    rows = result.stdout.splitlines(); matches=[]
                    for row in rows[:20]:
                        m = re.match(r'[^:]+:(.+?):(\d+):(.*)', row)
                        if m and m[1] in self.tracked: matches.append({'file':m[1],'line':int(m[2]),'text':m[3][:350]})
                    e = self._entry({'kind':'search','query':query,'text':json.dumps(matches,ensure_ascii=False),
                        'matches':matches,'truncated':len(rows)>20,'notice':'文本同名结果未证明关系；只读实际调用、导入或数据链，不读相似页面。'})
                    self.cache[key]=e['id'];self.metrics['search_executions']+=1
                task['allowed'].update(m['file'] for m in e['matches'])
                return self._deliver(task_id,e)
            if action in ('graph_lookup','graph_store'):
                tool, args = request.get('tool'), request.get('args')
                if tool not in ('codegraph_explore','mcp__mr_cbm__search_graph','mcp__mr_cbm__trace_path',
                    'mcp__mr_cbm__search_code','mcp__mr_cbm__get_code_snippet','mcp__mr_cbm__get_file_outline',
                    'mcp__mr_cbm__check_index_coverage') or not isinstance(args,dict):
                    raise ValueError('only task-related read-only graph lookups are available')
                query = next((args[k] for k in ('query','function_name','qualified_name','pattern','file_path') if k in args), None)
                if not isinstance(query,str) or len(query)<3 or query not in source.get('text',''):
                    raise ValueError('graph lookup must use a concrete symbol/import observed in cited evidence')
                # A graph symbol lookup is also repository-wide. It must not be a
                # back door for the field-name searches rejected by text search.
                q=re.escape(query);text=source.get('text','')
                declared=re.search(r'(?:\b(?:function|class|interface|type|enum)\s+|<)'+q+r'\b',text)
                imported=any(query in line and re.search(r'\b(?:import|export)\b',line) for line in text.splitlines())
                defined=re.search(r'\b(?:const|let|var)\s+'+q+r'\s*(?:[:=(])',text)
                module=bool(source.get('file')) and query==pathlib.PurePosixPath(source['file']).stem
                if source['kind'] not in ('graph','search') and not (declared or imported or defined or module or self._observed_imported_member(task,query)):
                    raise ValueError('graph lookup requires an observed declaration/import/module/JSX reference or member access on an imported binding; inspect fields within known source paths')
                key = digest({'head':self.head,'tool':tool,'args':args})
                if action == 'graph_lookup':
                    deadline=time.monotonic()+30
                    while key in self.graph_pending and key not in self.graph_cache:
                        remaining=deadline-time.monotonic()
                        if remaining<=0:
                            raise ValueError('same graph query is still in flight; use existing source evidence or record a limitation')
                        self.graph_ready.wait(min(remaining,1))
                    if key in self.graph_cache: return {'cached':True,'evidence':self._deliver(task_id,self.entries[self.graph_cache[key]])}
                    self.graph_pending[key]=task_id
                    return {'cached':False}
                result = request.get('result',{})
                # Pi executeTool returns AgentToolCallOutcome {toolCall,result,
                # isError,durationMs}; direct MCP results have content at the root.
                if not isinstance(result,dict):raise ValueError('invalid graph tool outcome')
                payload=result.get('result',result)
                if not isinstance(payload,dict):raise ValueError('invalid graph tool result')
                content=payload.get('content')
                structured=payload.get('structuredContent')
                if not isinstance(content,list) and isinstance(structured,dict):content=structured.get('content')
                text='\n'.join(b.get('text','') for b in (content or []) if isinstance(b,dict) and b.get('type')=='text')
                is_error=bool(result.get('isError') or payload.get('isError')
                              or isinstance(structured,dict) and structured.get('isError'))
                if not text:
                    text='图工具未返回可读正文；不能据此判定无调用或无匹配。使用源码证据，无法确认时记录限制。'
                    is_error=True
                # Keep the full tool result on disk; the model receives a bounded, explicitly partial preview.
                full = self.out/'shared-evidence'/('graph-'+key+'.json');write_json(full,result)
                files=[f for f in self.tracked if f in text]
                task['allowed'].update(files)
                e=self._entry({'kind':'graph','tool':tool,'args':args,'text':text[:6000],
                    'truncated':len(text)>6000,'files':files[:30],'artifact':str(full.relative_to(self.out)),
                    'is_error':is_error})
                self.graph_cache[key]=e['id']
                self.graph_pending.pop(key,None);self.graph_ready.notify_all()
                self.metrics['graph_executions']+=1
                return self._deliver(task_id,e)
            raise ValueError('unknown task evidence action')
