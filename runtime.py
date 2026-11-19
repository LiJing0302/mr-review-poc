"""Bounded processes, atomic artifacts, strict JSON and reproducible run identities."""
import datetime
import hashlib
import json
import math
import os
import pathlib
import signal
import subprocess
import tempfile
import threading


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def model_capabilities(provider, model, agent_dir=None):
    """Read explicit per-model capabilities; local configuration can override defaults."""
    path = pathlib.Path(__file__).resolve().parent / 'model_capabilities.json'
    data = json.loads(path.read_text()) if path.exists() else {}
    local = pathlib.Path(agent_dir) / 'model-capabilities.json' if agent_dir else pathlib.Path(__file__).resolve().parent / 'config/model-capabilities.json'
    if local.exists():
        overrides = json.loads(local.read_text())
        if not isinstance(overrides, dict): raise ValueError('model capabilities must be an object')
        for name, models in overrides.items():
            if not isinstance(models, dict): raise ValueError('provider capabilities must be an object')
            data.setdefault(name, {}).update(models)
    value = data.get(provider, {}).get(model, {})
    if not isinstance(value, dict): raise ValueError('model capabilities must be an object')
    return value


def supports_thinking_switch(provider, model, agent_dir=None):
    return model_capabilities(provider, model, agent_dir).get('thinking_control') == 'chat_completions_enable_thinking'


def model_signature(agent_dir, provider, model):
    config=json.loads((pathlib.Path(agent_dir)/'models.json').read_text())
    settings=config.get('providers',{}).get(provider,{})
    selected=next((x for x in settings.get('models',[]) if x.get('id')==model),None)
    if not settings.get('baseUrl') or selected is None:
        raise ValueError('model/provider not configured')
    # Credentials are deliberately excluded from run identity and artifacts.
    fields=('id','name','api','reasoning','input','contextWindow','maxTokens','cost','compat','samplingParams','samplingParamsByThinkingLevel')
    return digest({'provider':provider,'baseUrl':settings['baseUrl'],
                   'api':settings.get('api'),
                   'explorationStructuredOutput':settings.get('explorationStructuredOutput'),
                   'verificationStructuredOutput':settings.get('verificationStructuredOutput'),
                   'capabilities':model_capabilities(provider,model,agent_dir),
                   'model':{k:selected[k] for k in fields if k in selected}})


def write_json(path, value):
    path = pathlib.Path(path)
    fd, temporary = tempfile.mkstemp(prefix=path.name+'.', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as output:
            json.dump(value, output, ensure_ascii=False, indent=2, allow_nan=False)
            output.write('\n')
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


_ARCHIVE_NAMES = ("meta.json", "report.json", "review.json", "run.json",
                  "judge.json", "bench.log")


def archive_previous_run(work):
    """Copy a previous run's result files into history/<timestamp>/.

    Called before a re-run overwrites them: bench.log is truncated on
    spawn, meta.json is rewritten on every run (even failed ones), and
    report/review/judge.json are replaced when the new run reaches those
    stages. Without this, re-running a PR destroys the previous run's
    results. Returns the archive dir, or None when there was nothing to
    archive. The originals stay in place (the dashboard keeps showing
    the latest); the repo + tarball cache and the run inputs (pr.json,
    gt.json, pr.diff, models.json) are never archived.
    """
    import shutil
    work = pathlib.Path(work)
    existing = [name for name in _ARCHIVE_NAMES if (work / name).exists()]
    if not existing:
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = work / "history" / stamp
    suffix = 2
    while dest.exists():
        dest = work / "history" / f"{stamp}-{suffix}"
        suffix += 1
    dest.mkdir(parents=True)
    for name in existing:
        shutil.copy2(work / name, dest / name)
    return dest


class AmbiguousJSONSource(ValueError):
    pass


def json_object_source(text):
    """Find one complete outer JSON object without repairing or guessing data.

    Scan container boundaries with JSON string/escape handling. Never salvage
    a nested object out of a truncated parent or select among several results.
    Decoding and duplicate-key checks are deliberately left to the caller.
    """
    if not isinstance(text, str): raise TypeError('response must be text')
    spans=[]; stack=[]; quoted=False; escaped=False; start=None
    for index,char in enumerate(text):
        if not stack:
            if char in '{[':
                start=index; stack.append(char); quoted=False; escaped=False
            continue
        if quoted:
            if escaped: escaped=False
            elif char=='\\': escaped=True
            elif char=='"': quoted=False
            continue
        if char=='"': quoted=True
        elif char in '{[': stack.append(char)
        elif char in '}]':
            if stack[-1] != ('{' if char=='}' else '['):
                raise ValueError('mismatched JSON container boundaries')
            stack.pop()
            if not stack: spans.append((start,index+1))
    if stack: raise ValueError('incomplete JSON container; nested results cannot be extracted')
    if not spans: raise ValueError('no complete JSON object found')
    if len(spans)!=1: raise AmbiguousJSONSource('multiple JSON containers; cannot select a result')
    begin,end=spans[0]
    if text[begin]!='{': raise ValueError('response must contain a JSON object, not an array')
    return text[begin:end]


def decode_object(text):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate JSON field: '+key)
            result[key] = value
        return result

    def invalid(value):
        raise ValueError('non-finite JSON number: '+value)

    value = json.loads(text, object_pairs_hook=pairs, parse_constant=invalid)
    if not isinstance(value, dict):
        raise ValueError('response must be exactly one JSON object')
    return value


class ProcessRegistry:
    """Track owned subprocess groups so a concurrent operation can cancel them."""
    def __init__(self):
        self.lock = threading.Lock()
        self.processes = set()
        self.cancelled = False

    def start(self, cmd, kwargs):
        with self.lock:
            if self.cancelled:
                raise RuntimeError('operation cancelled')
            process = subprocess.Popen([str(x) for x in cmd], start_new_session=True, **kwargs)
            self.processes.add(process)
            return process

    def discard(self, process):
        with self.lock:
            self.processes.discard(process)

    def cancel(self):
        with self.lock:
            self.cancelled = True
            for process in self.processes:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def run_process(cmd, *, timeout=60, registry=None, **kwargs):
    """Kill the entire owned process group on timeout or interruption (including shell tools)."""
    if not isinstance(timeout,(int,float)) or not math.isfinite(timeout) or timeout<=0:
        raise ValueError('timeout must be finite and positive')
    process = registry.start(cmd, kwargs) if registry else subprocess.Popen([str(x) for x in cmd], start_new_session=True, **kwargs)
    try:
      with process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
    finally:
        if registry: registry.discard(process)


def spawn_logged(argv, cwd, log_path, env_extra=None, mode="wb", start_new_session=False):
    """Start a long-lived child whose stdout+stderr go to log_path.

    Used by the dashboard to launch review children (and benchmark
    drivers). ``env_extra`` is merged into the child environment only
    — it is how a model's key reaches the child; the key never
    appears in argv. ``mode`` is "wb" (truncate, new run) or "ab"
    (append, e.g. the judge step after the review step in one
    bench.log). Returns (proc, log_fh); the caller owns the watcher
    and must close the file handle after the child exits.
    """
    log_fh = open(log_path, mode)
    env = dict(os.environ)
    if env_extra:
        env.update(env_extra)
    try:
        proc = subprocess.Popen([str(x) for x in argv], cwd=str(cwd),
                                stdout=log_fh, stderr=subprocess.STDOUT,
                                env=env, close_fds=True,
                                start_new_session=start_new_session)
    except Exception:
        log_fh.close()
        raise
    return proc, log_fh


class RunState:
    def __init__(self, folder, run_id, resume=False):
        self.path = pathlib.Path(folder)/'state.json'
        self.data = (json.loads(self.path.read_text()) if resume else
                     {'schema_version': 2, 'run_id': run_id, 'created_at': now(), 'stages': {}})
        self.data['status'] = 'running'
        self.save()

    def save(self):
        self.data['updated_at'] = now()
        write_json(self.path, self.data)

    def stage(self, name, operation):
        import time
        started = time.monotonic()
        previous = self.data['stages'].get(name, {})
        history=previous.get('history',[])
        if previous: history=history+[{k:v for k,v in previous.items() if k!='history'}]
        record = {'status': 'running', 'attempt': previous.get('attempt', 0)+1, 'started_at': now(), 'history':history}
        self.data['stages'][name] = record
        self.save()
        try:
            result = operation()
        except BaseException as exc:
            record.update(status='failed', error=f'{type(exc).__name__}: {exc}')
            self.data['status'] = 'failed'
            raise
        else:
            record['status'] = 'completed'
            return result
        finally:
            record.update(finished_at=now(), elapsed_seconds=round(time.monotonic()-started, 3))
            self.save()
