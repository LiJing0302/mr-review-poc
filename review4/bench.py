"""Benchmark (Qodo cal.com) management for the review-4 dashboard.

Data lives under <repo>/benchmark/qodo: ts_subset.json (the 29 PRs,
cal.com #1-16 + Ghost #1-13) and, per model, a runs directory plus a
totals file:

- suoxie / gpt-6.1-terra (the model every pre-existing run used) keeps
  the historical layout: runs/cal-<N>/ (per-PR meta.json / report.json
  / review.json / judge.json / gt.json / pr.json / pr.diff) and
  pilot_results.json. It is the legacy model; its layout is never
  moved, so the old results stay exactly where they are.
- Every other model gets its own directory: runs/<model-key>/cal-<N>/
  and pilot_results_<model-key>.json, plus runs/<model-key>/model.json
  recording the provider/model the key stands for. A new model's runs
  therefore cannot overwrite another model's data, and the dashboard
  can list and switch between the models that have results.

model_key(provider, model) is "slug(provider)__slug(model)" (lowercase,
non-alphanumerics become "-"). The shared bare repo (shared/cal.com.git)
stays model-independent: all models build their PR repos from it.

This module only reads those files and launches the existing drivers
(run_one_pr.py, judge_pilot.py) as subprocesses — it never changes
review, judge or fact-engine logic. Only cal.com #1-16 are listed here;
Ghost is out of scope for this round.

Status precedence (live state wins, then files): running > judged >
reviewed > failed > not_started. A judged PR is one with judge.json
AND a pilot_results entry; reviewed means review.json exists;
failed means meta.json stage == "failed" or meta carries an "error"
(a stale error from an earlier failed attempt is ignored once the PR
is judged or reviewed).

Running phase comes from the bench child: while run_one_pr.py runs,
bench.log's stage lines say where it is — "仓库准备" until the repo
is built, then "事实引擎 / AI 评审" (run_review prints nothing
between the engine and the reviewer, and report.json is only written
at the very end, so the two stages share one phase). The judge step
is a separate child and shows as "判分".

At most one bench job (single PR or a batch) runs at a time: the
drivers share benchmark/qodo/tools and judge_pilot.py rewrites
pilot_results.json, so concurrent runs would race. A second start is
rejected with a clear message.
"""
from __future__ import annotations

import datetime
import json
import re
import subprocess
import sys
import threading
from pathlib import Path

# runtime.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import runtime  # noqa: E402
from . import custom_models as custom_mod  # noqa: E402

#: The cal.com PRs managed here (ts_subset.json has these + Ghost #1-13).
CAL_PRS = list(range(1, 17))

#: Status ids (the UI maps them to Chinese labels).
STATUS_RUNNING = "running"
STATUS_JUDGED = "judged"
STATUS_REVIEWED = "reviewed"
STATUS_FAILED = "failed"
STATUS_NOT_STARTED = "not_started"

#: Running-phase labels shown while a PR is being worked on.
PHASE_PREP = "仓库准备"
PHASE_REVIEW = "事实引擎 / AI 评审"
PHASE_JUDGE = "判分"

_BENCH_LOG = "bench.log"
_MODELS_FILE = "models.json"

#: The model every pre-existing benchmark run used. Its data keeps the
#: historical layout (runs/cal-<N>/, pilot_results.json); see the
#: module docstring. New models are keyed directories under runs/.
LEGACY_PROVIDER = "suoxie"
LEGACY_MODEL = "gpt-6.1-terra"


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or "model"


def model_key(provider: str, model: str) -> str:
    """Filesystem-safe key for one (provider, model) pair.

    ``suoxie / gpt-6.1-terra`` -> ``suoxie__gpt-6-1-terra``. The key is
    only an identity: display names always come from model.json (or the
    legacy constants), never from de-slugging the key.
    """
    return f"{_slug(provider)}__{_slug(model)}"


LEGACY_KEY = model_key(LEGACY_PROVIDER, LEGACY_MODEL)


def resolve_model(provider=None, model=None) -> tuple[str, str, str]:
    """(key, provider, model) for a bench view/run.

    Empty provider/model fall back to the legacy model, so callers that
    do not name a model keep reading the historical results.
    """
    provider = (provider or "").strip() or LEGACY_PROVIDER
    model = (model or "").strip() or LEGACY_MODEL
    return model_key(provider, model), provider, model


def runs_dir_for(qodo, key: str) -> Path:
    """The runs directory holding cal-<N>/ for one model key."""
    qodo = Path(qodo)
    if key == LEGACY_KEY:
        return qodo / "runs"
    return qodo / "runs" / key


def pilot_results_path(qodo, key: str) -> Path:
    """The judged-totals file for one model key."""
    qodo = Path(qodo)
    if key == LEGACY_KEY:
        return qodo / "pilot_results.json"
    return qodo / f"pilot_results_{key}.json"


def model_file_for(qodo, key: str) -> Path:
    """runs/<key>/model.json: the provider/model a non-legacy key stands for."""
    return runs_dir_for(qodo, key) / "model.json"


def write_model_file(qodo, key: str, provider: str, model: str) -> None:
    """Record the identity of a non-legacy model key (no-op for legacy)."""
    if key == LEGACY_KEY:
        return
    path = model_file_for(qodo, key)
    path.parent.mkdir(parents=True, exist_ok=True)
    runtime.write_json(path, {"provider": provider, "model": model})


def list_models(qodo) -> list[dict]:
    """Models that have benchmark data, legacy first, then by key.

    Each entry: {key, provider, model, judged_count}. The legacy model
    is listed when its pilot file or any runs/cal-<N>/ exists; a
    non-legacy model is listed when runs/<key>/model.json exists.
    judged_count comes from the model's totals file (prs_scored), or
    from counting judge.json files when there is no totals file yet.
    """
    qodo = Path(qodo)
    out = []
    legacy_pilot = _read_json(pilot_results_path(qodo, LEGACY_KEY))
    legacy_runs = (qodo / "runs").glob("cal-*/meta.json")
    if legacy_pilot is not None or any(True for _ in legacy_runs):
        total = (legacy_pilot or {}).get("total") or {}
        judged = total.get("prs_scored")
        if judged is None:
            judged = len(list((qodo / "runs").glob("cal-*/judge.json")))
        out.append({"key": LEGACY_KEY, "provider": LEGACY_PROVIDER,
                    "model": LEGACY_MODEL, "judged_count": judged})
    runs_root = qodo / "runs"
    if runs_root.is_dir():
        for sub in sorted(p for p in runs_root.iterdir() if p.is_dir()):
            if sub.name == LEGACY_KEY:
                continue
            info = _read_json(sub / "model.json")
            if info is None:
                continue
            key = sub.name
            pilot = _read_json(pilot_results_path(qodo, key))
            total = (pilot or {}).get("total") or {}
            judged = total.get("prs_scored")
            if judged is None:
                judged = len(list(sub.glob("cal-*/judge.json")))
            out.append({"key": key,
                        "provider": info.get("provider") or key,
                        "model": info.get("model") or "",
                        "judged_count": judged})
    return out


class BenchBusyError(ValueError):
    """Raised when a bench job is already running."""


def qodo_dir(impl_root=None) -> Path:
    """<repo>/benchmark/qodo."""
    root = Path(impl_root) if impl_root else _REPO_ROOT
    return root / "benchmark" / "qodo"


def _read_json(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read_json_list(path: Path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, list) else None


def load_pr_list(qodo) -> list[dict]:
    """cal.com PRs from ts_subset.json: [{pr, gt_count, pr_url}].

    Raises ValueError with a Chinese message when the subset file is
    missing or broken — the dashboard cannot list PRs without it.
    """
    subs = _read_json_list(Path(qodo) / "ts_subset.json")
    if subs is None:
        raise ValueError("benchmark 数据缺失：benchmark/qodo/ts_subset.json "
                         "不存在或损坏")
    out = []
    for entry in subs:
        if not isinstance(entry, dict) or entry.get("repo") != "cal.com":
            continue
        url = str(entry.get("pr_url_to_review") or "")
        try:
            n = int(url.rstrip("/").rsplit("/pull/", 1)[-1])
        except (ValueError, IndexError):
            continue
        if n not in CAL_PRS:
            continue
        out.append({"pr": n,
                    "gt_count": entry.get("num_of_issues"),
                    "pr_url": url})
    out.sort(key=lambda e: e["pr"])
    return out


def load_pilot_results(qodo, key: str = LEGACY_KEY) -> dict:
    """The model's totals file, or {"prs": {}, "total": None} when absent."""
    data = _read_json(pilot_results_path(qodo, key))
    if data is None:
        return {"prs": {}, "total": None}
    prs = data.get("prs") if isinstance(data.get("prs"), dict) else {}
    total = data.get("total") if isinstance(data.get("total"), dict) else None
    return {"prs": prs, "total": total}


def read_pr_state(qodo, n: int, key: str = LEGACY_KEY) -> dict:
    """On-disk artifacts of runs/<model>/cal-<N>/ (all reads defensive)."""
    work = runs_dir_for(qodo, key) / f"cal-{n}"
    meta = _read_json(work / "meta.json")
    judge = _read_json(work / "judge.json")
    return {
        "work": work,
        "meta": meta,
        "judge": judge,
        "has_report": (work / "report.json").is_file(),
        "has_review": (work / "review.json").is_file(),
        "has_judge": judge is not None,
    }


def is_judged(state: dict, pilot_prs: dict, n: int) -> bool:
    """judge.json exists AND pilot_results has an entry for this PR."""
    return bool(state["has_judge"]) and f"cal-{n}" in pilot_prs


def aggregate_status(state: dict, n: int, pilot_prs: dict,
                     running: bool) -> str:
    """Status id for one PR (see the module docstring for precedence)."""
    if running:
        return STATUS_RUNNING
    if is_judged(state, pilot_prs, n):
        return STATUS_JUDGED
    if state["has_review"]:
        return STATUS_REVIEWED
    meta = state["meta"] or {}
    if meta.get("stage") == "failed" or meta.get("error"):
        return STATUS_FAILED
    return STATUS_NOT_STARTED


def infer_phase(step: str, log_text: str) -> str:
    """Current phase of a running PR from the bench child's step and log.

    step is "review" (run_one_pr.py) or "judge" (judge_pilot.py).
    run_one_pr.py logs "[HH:MM:SS] repo built ..." once the temp repo
    is ready and "[HH:MM:SS] REVIEW DONE ..." when the review step
    ends; between them run_review prints nothing, so engine and
    reviewer share one phase.
    """
    if step == "judge":
        return PHASE_JUDGE
    if "repo built" in log_text or "repo already built" in log_text:
        return PHASE_REVIEW
    return PHASE_PREP


def _tail_text(path: Path, max_bytes: int = 65536) -> str:
    try:
        data = path.read_bytes()
    except OSError:
        return ""
    if len(data) > max_bytes:
        data = data[-max_bytes:]
    return data.decode("utf-8", errors="replace")


def _elapsed_s(started_at: str | None) -> float | None:
    if not started_at:
        return None
    try:
        start = datetime.datetime.fromisoformat(started_at)
    except ValueError:
        return None
    if start.tzinfo is None:
        start = start.replace(tzinfo=datetime.timezone.utc)
    delta = datetime.datetime.now(datetime.timezone.utc) - start
    return max(0.0, delta.total_seconds())


class BenchRunner:
    """One bench job at a time (single PR or a 1..16 batch).

    The runner owns the worker thread and the in-memory job record;
    per-PR truth always comes from the files under runs/cal-<N>/, so
    a serve restart only loses the live "running" state, never the
    results. Children are spawned through ``spawn_child`` (defaults
    to runtime.spawn_logged); tests replace it with a fake.
    """

    def __init__(self, qodo, store, spawn_child=None):
        self.qodo = Path(qodo)
        self.store = store
        self.spawn_child = spawn_child or runtime.spawn_logged
        self._lock = threading.Lock()
        self._job: dict | None = None

    # -- job state ------------------------------------------------------

    def current_job(self) -> dict | None:
        """A copy of the running job record, or None."""
        with self._lock:
            return json.loads(json.dumps(self._job, ensure_ascii=False)) \
                if self._job is not None else None

    def _set_job(self, patch: dict) -> None:
        with self._lock:
            if self._job is not None:
                self._job.update(patch)

    def _record_failure(self, n: int, error: str) -> None:
        with self._lock:
            if self._job is not None:
                failed = dict(self._job.get("failed") or {})
                failed[n] = error
                self._job["failed"] = failed

    def _clear_job(self) -> None:
        with self._lock:
            self._job = None

    # -- read API ---------------------------------------------------------

    def detail(self, n: int, provider=None, model=None) -> dict:
        """Read one case and its current model's artifacts without changing them."""
        listing = self.list_prs(provider, model)
        row = next((item for item in listing["prs"] if item["pr"] == n), None)
        if row is None:
            raise ValueError("基准案例不存在")
        key, provider, model = resolve_model(provider, model)
        work = runs_dir_for(self.qodo, key) / f"cal-{n}"
        review = _read_json(work / "review.json") or {}
        issues = _read_json_list(work / "gt.json")
        if issues is None:
            entries = _read_json_list(self.qodo / "ts_subset.json") or []
            entry = next((x for x in entries if isinstance(x, dict) and x.get("pr_url_to_review") == row["pr_url"]), {})
            issues = entry.get("issues") if isinstance(entry.get("issues"), list) else []
        return {"case": row, "model": {"provider": provider, "model": model},
                "meta": _read_json(work / "meta.json") or {},
                "issues": issues, "review": review,
                "judge": _read_json(work / "judge.json")}


    def list_prs(self, provider=None, model=None) -> dict:
        """The GET /api/bench payload for one model: per-PR rows +
        summary + running job + the viewed model and all models that
        have data. No provider/model means the legacy model
        (suoxie / gpt-6.1-terra, the historical layout)."""
        key, provider, model = resolve_model(provider, model)
        prs_meta = load_pr_list(self.qodo)
        pilot = load_pilot_results(self.qodo, key)
        job = self.current_job()
        running_pr = job["current_pr"] if job else None
        rows = []
        judged_count = 0
        for entry in prs_meta:
            n = entry["pr"]
            state = read_pr_state(self.qodo, n, key)
            running = running_pr == n and job is not None \
                and job.get("model_key") in (None, key)
            status = aggregate_status(state, n, pilot["prs"], running)
            if status == STATUS_JUDGED:
                judged_count += 1
            meta = state["meta"] or {}
            judge = state["judge"] or {}
            row = {
                "pr": n,
                "pr_url": entry["pr_url"],
                "gt_count": entry["gt_count"],
                "status": status,
                "review_s": meta.get("review_s"),
                "model_requests": meta.get("model_requests"),
                "risk": meta.get("risk_verdicts"),
                "verdicts": meta.get("verdicts"),
                "judged": {
                    "tp": judge.get("tp"), "fp": judge.get("fp"),
                    "fn": judge.get("fn"),
                    "precision": judge.get("precision"),
                    "recall": judge.get("recall"),
                    "f1": judge.get("f1"),
                } if state["has_judge"] else None,
                "provider": meta.get("provider"),
                "model": meta.get("model"),
                "stage": None,
                "elapsed_s": None,
                # Only show the error when the PR is actually failed:
                # a judged/reviewed PR can carry a stale error from an
                # earlier failed attempt (cal-2's meta still has one).
                "error": str(meta.get("error"))[:300]
                         if status == STATUS_FAILED and meta.get("error")
                         else None,
            }
            if running and job is not None:
                row["stage"] = infer_phase(
                    job.get("step") or "review",
                    _tail_text(state["work"] / _BENCH_LOG))
                row["elapsed_s"] = _elapsed_s(job.get("pr_started_at"))
            rows.append(row)
        total = pilot["total"] or {}
        return {
            "prs": rows,
            "summary": {
                "judged_count": judged_count,
                "total_prs": len(rows),
                "tp": total.get("tp"), "fp": total.get("fp"),
                "fn": total.get("fn"),
                "precision": total.get("precision"),
                "recall": total.get("recall"),
                "f1": total.get("f1"),
                "prs_scored": total.get("prs_scored"),
            },
            "job": job,
            "model": {"key": key, "provider": provider, "model": model},
            "models": list_models(self.qodo),
        }

    def log_lines(self, n: int, provider=None, model=None,
                  lines: int = 200) -> dict:
        """Last lines of runs/<model>/cal-<N>/bench.log (like
        /api/runs/<id>/log). No provider/model means the legacy model."""
        key, _, _ = resolve_model(provider, model)
        if n not in CAL_PRS:
            raise ValueError(f"不在 cal.com 评估范围内的 PR：{n}")
        path = runs_dir_for(self.qodo, key) / f"cal-{n}" / _BENCH_LOG
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            raise FileNotFoundError(f"PR #{n} 暂无 bench.log")
        all_lines = text.splitlines()
        wanted = max(1, min(lines, 1000))
        return {"pr": n, "lines": all_lines[-wanted:],
                "truncated": len(all_lines) > wanted,
                "total_lines": len(all_lines),
                "model": {"key": key, "provider": provider, "model": model}}

    # -- starting jobs ----------------------------------------------------

    def _begin_job(self, kind: str, prs: list[int], provider: str,
                   model: str, key=None, key_env_var=None,
                   skip_judged: bool = False):
        """Validate + resolve the model, then claim the single job slot.

        The key check happens before the job is created, so a missing
        key fails fast and leaves no stray running job. Raises
        ValueError (bad PR / bad model / missing key) or BenchBusyError.
        """
        for n in prs:
            if n not in CAL_PRS:
                raise ValueError(f"不在 cal.com 评估范围内的 PR：{n}")
        provider = provider.strip() if isinstance(provider, str) else ""
        model = model.strip() if isinstance(model, str) else ""
        if not provider or not model:
            raise ValueError("模型 provider 和 model 不能为空")
        merged, env_extra = custom_mod.prepare_spawn(
            self.store, provider, model, key=key, key_env_var=key_env_var)
        # The model gets its own runs directory from the first job on,
        # so its results can never overwrite another model's data.
        # (The legacy model keeps the historical layout; write_model_file
        # is a no-op for it.)
        key = model_key(provider, model)
        write_model_file(self.qodo, key, provider, model)
        with self._lock:
            if self._job is not None:
                raise BenchBusyError(
                    "已有 benchmark 在运行（"
                    f"#{self._job.get('current_pr') or '?'}），"
                    "请等它结束后再开始")
            job = {"kind": kind, "prs": list(prs), "current_pr": None,
                   "provider": provider, "model": model,
                   "model_key": key,
                   "started_at": runtime.now(), "pr_started_at": None,
                   "step": "review", "done": [], "failed": {},
                   "skip_judged": skip_judged}
            self._job = job
        return job, merged, env_extra

    def start_single(self, n: int, provider: str, model: str,
                     key=None, key_env_var=None, retry: bool = False) -> dict:
        """Run one PR (review, then judge) in a background thread."""
        job, merged, env_extra = self._begin_job(
            "single", [n], provider, model, key, key_env_var)
        thread = threading.Thread(
            target=self._worker, args=(job, merged, env_extra, retry, False),
            daemon=True)
        thread.start()
        return self.current_job()

    def start_all(self, provider: str, model: str,
                  key=None, key_env_var=None, skip_judged: bool = True) -> dict:
        """Run cal.com #1..16 in order, in a background thread."""
        job, merged, env_extra = self._begin_job(
            "batch", list(CAL_PRS), provider, model, key, key_env_var,
            skip_judged=skip_judged)
        thread = threading.Thread(
            target=self._worker, args=(job, merged, env_extra, False, skip_judged),
            daemon=True)
        thread.start()
        return self.current_job()

    # -- worker -----------------------------------------------------------

    def _spawn(self, argv, work: Path, env_extra, mode: str):
        """Spawn one driver child, logging to the PR's bench.log."""
        return self.spawn_child(argv, _REPO_ROOT, work / _BENCH_LOG,
                                env_extra=env_extra, mode=mode)

    def _models_arg(self, work: Path, merged) -> list[str]:
        """Write the merged config into the PR work dir (if any) and
        return the --models-config argv fragment (empty otherwise)."""
        if merged is None:
            return []
        runtime.write_json(work / _MODELS_FILE, merged)
        return ["--models-config", str(work / _MODELS_FILE)]

    def _run_one_pr(self, job: dict, n: int, merged, env_extra,
                    retry: bool) -> bool:
        """Review + judge a single PR, inside this job's model directory
        (so one model's runs never touch another model's data).
        Returns True when the review step succeeded (the judge may still
        have failed — recorded in the job, the review itself stands)."""
        key = job.get("model_key") or model_key(job["provider"], job["model"])
        runs_dir = runs_dir_for(self.qodo, key)
        work = runs_dir / f"cal-{n}"
        work.mkdir(parents=True, exist_ok=True)
        # Archive the previous run's results before this run overwrites
        # them (bench.log is truncated on spawn, meta.json on every run).
        runtime.archive_previous_run(work)
        self._set_job({"current_pr": n, "pr_started_at": runtime.now(),
                       "step": "review"})
        models_arg = self._models_arg(work, merged)
        argv = [sys.executable, "benchmark/qodo/run_one_pr.py", str(n),
                "--provider", job["provider"], "--model", job["model"],
                "--runs-dir", str(runs_dir),
                "--no-archive"] \
            + models_arg
        if retry and (work / "report.json").is_file():
            argv.append("--retry-reviewer")
        try:
            proc, log_fh = self._spawn(argv, work, env_extra, "wb")
            try:
                rc = proc.wait()
            finally:
                log_fh.close()
        except Exception as exc:  # noqa: BLE001 - spawn failure is a PR failure
            self._record_failure(n, f"启动评审进程失败：{exc}")
            return False
        if rc != 0:
            meta = _read_json(work / "meta.json") or {}
            err = meta.get("error") or f"评审进程退出码 {rc}"
            if meta.get("stage") != "failed" and not meta.get("error"):
                # The driver normally writes stage/error into meta.json
                # itself; when it dies without doing so (crash, kill),
                # persist the failure here so the PR shows 失败 instead
                # of silently reverting to 未跑. A previous success is
                # not lost: judge/review status still wins over failed.
                meta["stage"] = "failed"
                meta["error"] = str(err)[:2000]
                runtime.write_json(work / "meta.json", meta)
            self._record_failure(n, str(err)[:300])
            return False
        self._set_job({"step": "judge"})
        argv = [sys.executable, "benchmark/qodo/judge_pilot.py",
                "--pr", str(n),
                "--provider", job["provider"], "--model", job["model"],
                "--runs-dir", str(runs_dir),
                "--pilot-results",
                str(pilot_results_path(self.qodo, key))] \
            + models_arg
        try:
            proc, log_fh = self._spawn(argv, work, env_extra, "ab")
            try:
                rc = proc.wait()
            finally:
                log_fh.close()
        except Exception as exc:  # noqa: BLE001 - judge spawn failure
            self._record_failure(n, f"启动判分进程失败：{exc}")
            return True
        if rc != 0:
            self._record_failure(n, f"判分失败（退出码 {rc}），评审结果已保留")
        return True

    def _worker(self, job: dict, merged, env_extra, retry: bool,
                skip_judged: bool) -> None:
        """Sequentially work through job["prs"]; a failed PR is
        recorded and the batch moves on to the next one."""
        try:
            for n in job["prs"]:
                if skip_judged:
                    key = job.get("model_key") or model_key(
                        job["provider"], job["model"])
                    state = read_pr_state(self.qodo, n, key)
                    pilot = load_pilot_results(self.qodo, key)
                    if is_judged(state, pilot["prs"], n):
                        with self._lock:
                            if self._job is job:
                                self._job["done"].append(n)
                        continue
                ok = self._run_one_pr(job, n, merged, env_extra, retry)
                with self._lock:
                    if self._job is job:
                        self._job["done"].append(n)
                        if not ok and n not in self._job.get("failed", {}):
                            self._job["failed"][n] = "评审失败"
        finally:
            with self._lock:
                if self._job is job:
                    self._job = None
