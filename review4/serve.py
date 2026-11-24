"""Dashboard service for review-4 (stdlib http.server only).

Usage: python3 -m review4.serve [--port 8766] [--runs-dir ...]
Then open http://127.0.0.1:8766

The UI polls the run registry (status.json per run, written live by
the runner) and renders the pipeline; the only writes are the gate
decisions (dashboard approve/reject -> gate/<unit>/decision.json).
Binds 127.0.0.1 only: this is a local dashboard, not a public service.

JSON API:
  GET  /api/runs                        run list (newest first)
  GET  /api/config                      dashboard defaults (repo/provider/model)
  POST /api/runs                        create a review (merge SHA or base+head);
                                        resolves base/head, pre-registers the
                                        run as "starting", spawns the runner
                                        in the background, returns run_id
  GET  /api/runs/<id>                  run detail (stages, hunks, units, gates)
  GET  /api/runs/<id>/log              last lines of runner.log
  GET  /api/runs/<id>/review           final AI review conclusion
                                        (verdict counts + full verdict list;
                                        200 with available=false when the run
                                        has no review.json yet)
  GET  /api/runs/<id>/progress          live review progress
                                        (review_progress.json: per-hunk
                                        evidence, model-request / spot-check
                                        events, final verdicts; 200 with
                                        available=false when the run has no
                                        progress file yet)
  GET  /api/runs/<id>/gate[?unit=...]  prompt bundle of the waiting unit
  POST /api/runs/<id>/gate/approve     {"note": "..."} -> decision.json
  POST /api/runs/<id>/gate/reject      {"note": "..."} -> decision.json
  GET  /api/models                      model providers (built-in from
                                        models.json + custom ones; no keys).
                                        Built-ins report effective values
                                        (builtin + override), which fields
                                        are overridden, and the built-in
                                        defaults.
  POST /api/models                      add a custom model (base_url,
                                        model, api, key and/or key env var)
  PUT  /api/models/<provider>          edit a provider: a custom model's
                                        own record, or a built-in's
                                        override (base_url, models, api,
                                        key, key env var; key is memory-only)
  POST /api/models/<provider>/reset    drop a built-in's override and its
                                        memory key ("恢复默认")
  DELETE /api/models/<provider>        delete a custom model (built-in
                                        providers cannot be deleted)
  GET  /api/bench                      cal.com benchmark list for one
                                        model (?provider=&model=; default
                                        server model): 16 PRs with status,
                                        review time, risk counts, judge
                                        scores + summary + job + the viewed
                                        model and every model with data
  POST /api/bench/<n>/run              run one PR (review, then judge)
                                        in the background
  POST /api/bench/run-all              run cal.com #1..16 in order
  GET  /api/bench/<n>/log              last lines of
                                        runs/<model>/cal-<N>/bench.log
                                        (?provider=&model=)
"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# runtime.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from . import bench as bench_mod  # noqa: E402
from . import custom_models as custom_mod  # noqa: E402
from . import gate as gate_mod  # noqa: E402
from . import mrcreate  # noqa: E402
from .launch import launch_review  # noqa: E402
from . import automation  # noqa: E402
from . import gitlab_comments  # noqa: E402
from . import review_progress as progress_mod  # noqa: E402
from .registry import RunRegistry, default_runs_root, validate_run_id  # noqa: E402

import runtime  # noqa: E402  (root helper: atomic write_json)

DEFAULT_PORT = 8766
DEFAULT_REPO = "/Users/lijing/haier/MallApp"
DEFAULT_PROVIDER = "suoxie"
DEFAULT_MODEL = "gpt-6.1-terra"
_UI_DIR = Path(__file__).resolve().parent / "dashboard_ui"


def _default_spawn_review(argv, cwd, log_path, env_extra=None, mode="wb"):
    """Launch the reviewer subprocess, logging stdout+stderr to log_path.

    Separated as a module function so tests can replace it on the
    server instance (``server.spawn_review = fake``) without spawning
    a real review. Returns (proc, log_fh); the caller owns the watcher.
    ``env_extra`` (a dict of extra env vars, or None) is merged into
    the child environment only — it is how a custom model's key
    reaches the child; the key never appears in argv. ``mode`` is
    "wb" (truncate) or "ab" (append, used by the benchmark judge step
    to share one bench.log with the review step).
    """
    return runtime.spawn_logged(argv, cwd, log_path,
                                env_extra=env_extra, mode=mode,
                                start_new_session=bool(
                                    (env_extra or {}).get('REVIEW4_AUTOMATION_WORKTREE_PARENT')))


class DashboardServer(ThreadingHTTPServer):
    """Threading HTTP server carrying the registry (daemon threads)."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, runs_root=None, repo=None,
                 default_provider=None, default_model=None, qodo_dir=None):
        self.runs_root = Path(runs_root).expanduser() if runs_root \
            else default_runs_root()
        self.registry = RunRegistry(self.runs_root)
        self.automation = automation.Store(self.runs_root)
        self.repo = Path(repo).expanduser() if repo else Path(DEFAULT_REPO)
        self.default_provider = default_provider or DEFAULT_PROVIDER
        self.default_model = default_model or DEFAULT_MODEL
        # Custom models: file-backed config + memory-only keys.
        self.custom_models = custom_mod.CustomModelStore(self.runs_root)
        # Benchmark (Qodo cal.com) management: one job at a time.
        # qodo_dir is the benchmark/qodo directory itself (tests pass a
        # temp copy); when omitted it defaults to this repo's copy.
        self.bench = bench_mod.BenchRunner(
            Path(qodo_dir).expanduser() if qodo_dir
            else bench_mod.qodo_dir(),
            self.custom_models)
        # Spawned review children: run_id -> (proc, log_fh). Overridable
        # for tests (server.spawn_review = fake); see _default_spawn_review.
        self.spawn_review = _default_spawn_review
        self._children = {}
        super().__init__(address, _Handler)

    def _watch_child(self, run_id, proc, log_fh, process_group=None):
        """Reap a spawned review; if it died before the runner ever
        flipped the run out of 'starting', mark it failed (the
        traceback is in runner.log)."""
        try:
            proc.wait()
        finally:
            try:
                log_fh.close()
            except Exception:
                pass
        status = self.registry.read_status(run_id)
        if status is not None and status.get("status") in ("starting", "running", "waiting_approval"):
            self.registry.set_status(
                run_id, "failed",
                error="评审进程已退出但没有最终结果（详见 runner.log）")
        self._children.pop(run_id, None)


def create_server(port: int = DEFAULT_PORT, runs_dir=None, repo=None,
                  default_provider=None, default_model=None,
                  qodo_dir=None) -> DashboardServer:
    return DashboardServer(("127.0.0.1", port), runs_dir, repo=repo,
                           default_provider=default_provider,
                           default_model=default_model, qodo_dir=qodo_dir)


# -- review conclusion --------------------------------------------------

_VERDICT_KINDS = ("risk", "not_risk", "undetermined")


def load_review_doc(registry: RunRegistry, run_id: str) -> dict | None:
    """Parsed review.json for a run, or None when there is none to show.

    Dashboard-created runs write review.json into their registry
    directory (output_dir == run dir). CLI runs that registered
    (--run-id/--runs-dir) keep it in their --output-dir, recorded in
    status.json. Either location is accepted. Unreadable or malformed
    files are treated as 'no review yet' — never an error.
    """
    status = registry.read_status(run_id)
    if status is None:
        return None
    run_dir = registry.run_dir(run_id)
    candidates = [run_dir / "review.json"]
    output_dir = status.get("output_dir")
    if isinstance(output_dir, str) and output_dir:
        alt = Path(output_dir).expanduser() / "review.json"
        if alt != candidates[0]:
            candidates.append(alt)
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        return data if isinstance(data, dict) else None
    return None


def summarize_review(doc: dict) -> dict:
    """Counts, limitations, stats and the verdict list of a review doc.

    Unknown verdict values are counted as undetermined so the total
    always matches the number of verdicts. Per-verdict fields are
    read defensively; a malformed verdict still shows up with empty
    text rather than breaking the endpoint.
    """
    verdicts = doc.get("verdicts") if isinstance(doc, dict) else None
    if not isinstance(verdicts, list):
        verdicts = []
    counts = {"risk": 0, "not_risk": 0, "undetermined": 0, "total": 0}
    items = []
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        verdict = v.get("verdict")
        if verdict not in _VERDICT_KINDS:
            verdict = "undetermined"
        counts[verdict] += 1
        counts["total"] += 1
        ref = v.get("hunk_ref") or {}
        if not isinstance(ref, dict):
            ref = {}
        items.append({
            "id": v.get("id"),
            "file": ref.get("file"),
            "hunk": ref.get("hunk"),
            "header": ref.get("header"),
            "page": ref.get("page"),
            "verdict": verdict,
            "scope": v.get("scope"),
            "reason": v.get("reason") or "",
            "issue": v.get("issue") or "",
            "missing": v.get("missing"),
            "report_item_refs": list(v.get("report_item_refs") or []),
        })
    stats = doc.get("stats") if isinstance(doc.get("stats"), dict) else {}
    limitations = doc.get("limitations")
    if not isinstance(limitations, list):
        limitations = []
    header = doc.get("header") if isinstance(doc.get("header"), dict) else {}
    return {"counts": counts,
            "limitations": [str(x) for x in limitations],
            "stats": stats,
            "partial": bool(header.get("partial")),
            "verdicts": items}


def review_counts_for_run(registry: RunRegistry, run_id: str) -> dict | None:
    """Verdict counts for the run list, or None when no review.json."""
    doc = load_review_doc(registry, run_id)
    if doc is None:
        return None
    return summarize_review(doc)["counts"]


def load_progress_doc(registry: RunRegistry, run_id: str) -> dict | None:
    """Parsed review_progress.json for a run, or None when there is none.

    Same two locations as load_review_doc (registry dir, then the
    output_dir recorded in status.json). Unreadable or malformed files
    are 'no progress yet' — never an error.
    """
    status = registry.read_status(run_id)
    if status is None:
        return None
    run_dir = registry.run_dir(run_id)
    candidates = [run_dir]
    output_dir = status.get("output_dir")
    if isinstance(output_dir, str) and output_dir:
        alt = Path(output_dir).expanduser()
        if alt != run_dir:
            candidates.append(alt)
    for directory in candidates:
        doc = progress_mod.load_progress(directory)
        if doc is not None:
            return doc
    return None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    # -- plumbing -------------------------------------------------------

    def log_message(self, *args):  # silence per-request stderr spam
        pass

    def _send_json(self, status: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        try:
            data = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            return {}
        return data if isinstance(data, dict) else {}

    @property
    def _registry(self) -> RunRegistry:
        return self.server.registry

    # -- routing --------------------------------------------------------

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/":
            return self._serve_index()
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/api/runs":
            runs = self._registry.list_runs()
            for r in runs:
                r["review_counts"] = review_counts_for_run(
                    self._registry, r["run_id"])
            return self._send_json(200, {"runs": runs})
        if path == "/api/config":
            return self._send_json(200, {
                "repo": str(self.server.repo),
                "provider": self.server.default_provider,
                "model": self.server.default_model,
                "runs_root": str(self.server.runs_root)})
        if path == "/api/automation":
            jobs = self.server.automation.jobs()
            for job in jobs:
                job["review_counts"] = (review_counts_for_run(self._registry, job["run_id"])
                                        if job.get("run_id") else None)
            return self._send_json(200, {"projects": self.server.automation.projects(), "jobs": jobs, "project_run_ids": self.server.automation.project_run_ids(), "health": self.server.automation.health()})
        if path == "/api/automation/jobs":
            try:
                params = parse_qs(parsed.query)
                page = int(params.get('page', ['1'])[0])
                if page < 1:
                    raise ValueError()
            except (ValueError, IndexError):
                return self._send_json(400, {"error": "页码无效"})
            result = self.server.automation.jobs_page(page)
            for group in result['groups']:
                for job in group['jobs']:
                    job['review_counts'] = (review_counts_for_run(self._registry, job['run_id'])
                                            if job.get('run_id') else None)
            return self._send_json(200, result)
        mr_parts = [part for part in path.split('/') if part]
        if len(mr_parts) == 4 and mr_parts[:3] == ['api', 'automation', 'mrs']:
            try:
                iid = int(mr_parts[3])
                if iid < 1:
                    raise ValueError()
            except ValueError:
                return self._send_json(400, {'error': 'MR 编号无效'})
            jobs = self.server.automation.mr_jobs(iid)
            if not jobs:
                return self._send_json(404, {'error': 'MR 评审记录不存在'})
            for job in jobs:
                job['review_counts'] = (review_counts_for_run(self._registry, job['run_id'])
                                        if job.get('run_id') else None)
            return self._send_json(200, {'iid': iid, 'jobs': jobs})
        if path == "/api/models":
            return self._serve_models()
        if path == "/api/bench":
            return self._serve_bench_list(parse_qs(parsed.query))
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[:2] == ["api", "bench"]:
            try:
                n = int(parts[2])
                provider, model = self._bench_view_fields(parse_qs(parsed.query))
                return self._send_json(200, self.server.bench.detail(n, provider, model))
            except ValueError:
                return self._send_json(404, {"error": "基准案例不存在"})
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "runs":
            return self._serve_run_detail(parts[2])
        if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "gitlab-comment":
            try:
                return self._send_json(200, gitlab_comments.preview(self.server.automation, self._registry, parts[2]))
            except ValueError:
                return self._send_json(400, {"error": "无效的运行编号"})
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" \
                and parts[3] == "log":
            return self._serve_run_log(parts[2], parse_qs(parsed.query))
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" \
                and parts[3] == "review":
            return self._serve_run_review(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" \
                and parts[3] == "progress":
            return self._serve_run_progress(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" \
                and parts[3] == "gate":
            unit = parse_qs(parsed.query).get("unit", [None])[0]
            return self._serve_gate(parts[2], unit)
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "bench" \
                and parts[3] == "log":
            return self._serve_bench_log(parts[2], parse_qs(parsed.query))
        return self._send_json(404, {"error": f"unknown route {path}"})

    def do_POST(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if parts[:2] == ["api", "automation"]:
            try:
                if parts == ["api", "automation", "projects"]:
                    data = self._read_json_body()
                    data.update(repo="", target_branch="", token_env="GITLAB_TOKEN")
                    ident = self.server.automation.save_project(data, single_project=True)
                    return self._send_json(201, {"id": ident})
                if len(parts) == 5 and parts[2] in ("projects", "jobs"):
                    self.server.automation.action(parts[2], int(parts[3]), parts[4])
                    return self._send_json(200, {"ok": True})
            except (ValueError, RuntimeError) as exc:
                return self._send_json(400, {"error": str(exc)})
        if len(parts) == 4 and parts[:2] == ["api", "runs"] and parts[3] == "gitlab-comment":
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
                return self._send_json(415, {"error": "请求必须使用 application/json"})
            origin = self.headers.get("Origin")
            if origin and origin != "http://" + self.headers.get("Host", ""):
                return self._send_json(403, {"error": "请求来源不匹配"})
            try:
                result = gitlab_comments.publish(self.server.automation, self._registry, parts[2], self._read_json_body().get("digest"))
                return self._send_json(200, result)
            except (ValueError, gitlab_comments.PublishError) as exc:
                return self._send_json(400, {"error": str(exc)})
        if len(parts) == 2 and parts[0] == "api" and parts[1] == "runs":
            return self._serve_create_run()
        if len(parts) == 2 and parts[0] == "api" and parts[1] == "models":
            return self._serve_add_model()
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "bench" \
                and parts[2] == "run-all":
            return self._serve_bench_run_all()
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "bench" \
                and parts[3] == "run":
            return self._serve_bench_run(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "models" \
                and parts[3] == "reset":
            return self._serve_reset_model(parts[2])
        if len(parts) == 5 and parts[0] == "api" and parts[1] == "runs" \
                and parts[3] == "gate" and parts[4] in ("approve", "reject"):
            return self._serve_decide(parts[2], parts[4])
        return self._send_json(404, {"error": f"unknown route {parsed.path}"})

    def do_PUT(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 4 and parts[:3] == ["api", "automation", "projects"]:
            try:
                project_id = int(parts[3])
                project = next((p for p in self.server.automation.projects() if p["id"] == project_id), None)
                if project is None:
                    raise ValueError("项目不存在")
                data = self._read_json_body()
                data.update(repo=project["repo"], target_branch="", token_env="GITLAB_TOKEN")
                ident = self.server.automation.save_project(data, project_id)
                return self._send_json(200, {"id": ident})
            except (ValueError, RuntimeError) as exc:
                return self._send_json(400, {"error": str(exc)})
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "models":
            return self._serve_edit_model(parts[2])
        return self._send_json(404, {"error": f"unknown route {parsed.path}"})

    def do_DELETE(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "models":
            return self._serve_delete_model(parts[2])
        return self._send_json(404, {"error": f"unknown route {parsed.path}"})

    # -- handlers ---------------------------------------------------------

    def _serve_index(self):
        index = _UI_DIR / "index.html"
        try:
            body = index.read_bytes()
        except OSError as e:
            return self._send_json(500, {"error": f"dashboard UI missing: {e}"})
        return self._send_html(200, body)

    # -- models ---------------------------------------------------------

    def _serve_models(self):
        """GET /api/models: built-in + custom providers (no keys ever).

        Built-ins report effective values (builtin + override), which
        fields are overridden, and the built-in defaults; customs
        report their own record. Each entry: provider, base_url, api,
        models, custom, key_configured, key_source
        ("memory"|"env"|"none"), key_env_var, overridden,
        overridden_fields, defaults, thinking (the provider-level
        thinking switch in force, or null when no model declares
        samplingParams.enable_thinking), thinking_models (the model
        ids the switch applies to). A broken base models.json
        degrades to builtins=[] with a warning instead of failing
        the endpoint.
        """
        store = self.server.custom_models
        try:
            base = custom_mod.load_base_config()
            warning = None
        except RuntimeError as exc:
            base = {}
            warning = str(exc)
        providers = []
        for pid in sorted(custom_mod.builtin_providers(base)):
            info = store.public_provider_info(pid, base)
            if info is not None:
                providers.append(info)
        for rec in store.list_records():
            info = store.public_info(rec["provider_id"])
            if info is not None:
                providers.append(info)
        body = {"providers": providers,
                "defaults": {"provider": self.server.default_provider,
                             "model": self.server.default_model}}
        if warning:
            body["warning"] = warning
        return self._send_json(200, body)

    def _serve_edit_model(self, provider_id: str):
        """PUT /api/models/<provider>: edit a provider.

        Body: {"base_url": "...", "models": ["..."] | "a, b",
               "api": "openai-completions" | "openai-responses",
               "key": "..." (optional, empty = keep),
               "key_env_var": "..." (optional, empty = back to default),
               "thinking": true | false (built-ins only: the
               provider-level thinking switch; providers whose models
               do not declare samplingParams.enable_thinking reject
               it with 400)}.
        Only fields present in the body are changed. Custom providers
        edit their own record; built-ins get an override record (the
        base models.json is never written). The key is kept in serve
        memory only; the response never contains it.
        """
        body = self._read_json_body()
        store = self.server.custom_models
        try:
            base = custom_mod.load_base_config()
        except RuntimeError as exc:
            return self._send_json(400, {"error": str(exc)})
        models = body.get("models")
        if models is None and body.get("model") is not None:
            models = body.get("model")
        kwargs = {"base_url": body.get("base_url"), "api": body.get("api"),
                  "models": models, "key_env_var": body.get("key_env_var"),
                  "key": body.get("key")}
        kwargs = {k: v for k, v in kwargs.items() if v is not None}
        try:
            if store.get(provider_id) is not None:
                info = store.update_custom(provider_id, **kwargs)
            elif provider_id in custom_mod.builtin_providers(base):
                info = store.set_override(provider_id, base,
                                          thinking=body.get("thinking"),
                                          **kwargs)
            else:
                return self._send_json(
                    404, {"error": f"未知的 provider：{provider_id}"})
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        return self._send_json(200, {"provider": info})

    def _serve_reset_model(self, provider_id: str):
        """POST /api/models/<provider>/reset: restore a built-in's
        defaults (drop its override record and its memory key)."""
        store = self.server.custom_models
        try:
            base = custom_mod.load_base_config()
        except RuntimeError as exc:
            return self._send_json(400, {"error": str(exc)})
        if store.get(provider_id) is not None:
            return self._send_json(
                400, {"error": f"自定义模型没有“恢复默认”，请用删除：{provider_id}"})
        if provider_id not in custom_mod.builtin_providers(base):
            return self._send_json(
                404, {"error": f"未知的 provider：{provider_id}"})
        try:
            store.clear_override(provider_id)
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        info = store.public_provider_info(provider_id, base)
        return self._send_json(200, {"ok": True, "provider": info})

    def _serve_add_model(self):
        """POST /api/models: register a custom provider.

        Body: {"base_url": "...", "model": "...",
               "api": "openai-completions" | "openai-responses",
               "key": "..." (optional), "key_env_var": "..." (optional)}.
        At least one key source is required. The key is kept in serve
        memory only; the response never contains it.
        """
        body = self._read_json_body()
        try:
            record = self.server.custom_models.add(
                base_url=body.get("base_url"),
                model_id=body.get("model"),
                api=body.get("api") or "openai-completions",
                key=body.get("key"),
                key_env_var=body.get("key_env_var"))
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        info = self.server.custom_models.public_info(record["provider_id"])
        return self._send_json(201, {"provider": info})

    def _serve_delete_model(self, provider_id: str):
        """DELETE /api/models/<provider>: remove a custom provider.

        Built-in providers (from models.json) cannot be deleted. The
        memory key (if any) is cleared together with the config.
        """
        store = self.server.custom_models
        if provider_id in custom_mod.builtin_providers():
            return self._send_json(
                400, {"error": f"内置 provider 不能删除：{provider_id}"})
        try:
            store.delete(provider_id)
        except ValueError as exc:
            return self._send_json(404, {"error": str(exc)})
        return self._send_json(200, {"ok": True, "provider": provider_id})

    # -- create a review --------------------------------------------------

    def _serve_create_run(self):
        """POST /api/runs: resolve base/head, pre-register the run as
        "starting", spawn the runner in the background, return run_id.

        Body: {"mode": "merge" | "base_head",
               "merge_sha": "<merge SHA or pasted merge line>",
               "base_sha": "...", "head_sha": "...",
               "repo": "...", "provider": "...", "model": "...",
               "require_approval": true,
               "key": "<inline key for this run>", "key_env_var": "..."}
        (approval defaults to on).
        The runner writes report.json / review.json / run.json into the
        run's own registry directory (no output-dir sharing). Errors
        are 400 with a Chinese message the form can show verbatim.

        Unknown providers pass through to the runner, as before. When
        provider is a registered custom model, "key"/"key_env_var"
        (inline, per-run) refresh the stored key source first; the key
        is then resolved, a merged models config is written into the
        run dir, and the spawn command gets --models-config plus the
        key in the child env only. Built-in providers get the same
        treatment: "key"/"key_env_var" refresh the memory key or the
        override, the key is resolved (missing key = 400 here, not a
        runner failure), and an overridden built-in also gets a merged
        config (a built-in with a memory key also does: the merge
        redirects apiKey to the memory-key env var, without it the
        child would read the built-in $VAR and fail). No key ever appears in the response, the config file,
        or the command line.
        """
        body = self._read_json_body()
        mode = body.get("mode") or "merge"
        if mode not in ("merge", "base_head", "gitlab"):
            return self._send_json(400, {"error": f"未知的创建方式：{mode}"})
        repo_raw = body.get("repo") or str(self.server.repo)
        provider = body.get("provider") or self.server.default_provider
        model = body.get("model") or self.server.default_model
        provider = provider.strip() if isinstance(provider, str) else ""
        model = model.strip() if isinstance(model, str) else ""
        if not provider or not model:
            return self._send_json(400, {"error": "模型 provider 和 model 不能为空"})
        require_approval = body.get("require_approval", True)
        if not isinstance(require_approval, bool):
            require_approval = str(require_approval).lower() in (
                "1", "true", "yes", "on")
        mr_info = None
        try:
            if mode == "gitlab":
                mr_info = mrcreate.load_gitlab_mr(repo_raw, body.get("mr_url"), body.get("gitlab_token"))
                base, head = mr_info["base_sha"], mr_info["head_sha"]
                merge_sha = None
            elif mode == "merge":
                text = body.get("merge_sha")
                if not isinstance(text, str):
                    text = body.get("merge_text") or ""
                sha = mrcreate.extract_sha(text)
                if sha is None:
                    return self._send_json(400, {"error":
                        "没有找到 40 位提交 SHA：请粘贴 merge 提交的 SHA，"
                        "或把 merge 信息整句粘进来"})
                base, head = mrcreate.resolve_merge(repo_raw, sha)
                merge_sha = sha
            else:
                base, head = mrcreate.resolve_base_head(
                    repo_raw, body.get("base_sha"), body.get("head_sha"))
                merge_sha = None
        except (ValueError, RuntimeError) as exc:
            return self._send_json(400, {"error": str(exc)})

        try:
            result = launch_review(self.server, repo_raw=repo_raw, base=base, head=head,
                                   provider=provider, model=model, require_approval=require_approval,
                                   mr_info=mr_info, merge_sha=merge_sha, body=body)
        except (ValueError, RuntimeError) as exc:
            return self._send_json(400, {"error": str(exc)})
        return self._send_json(201, result)

    def _serve_run_review(self, run_id: str):
        """GET /api/runs/<id>/review: the run's final AI review conclusion.

        Always 200 for a known run. When the run has no review.json yet
        (still running, rejected at the gate, or a CLI run whose
        --output-dir the dashboard cannot see), available=false with
        zero counts — the UI shows '暂无结论' instead of an error.
        """
        try:
            validate_run_id(run_id)
        except ValueError:
            return self._send_json(400, {"error": f"invalid run_id {run_id!r}"})
        if self._registry.read_status(run_id) is None:
            return self._send_json(404, {"error": f"unknown run {run_id}"})
        doc = load_review_doc(self._registry, run_id)
        if doc is None:
            return self._send_json(200, {
                "run_id": run_id, "available": False,
                "counts": {"risk": 0, "not_risk": 0, "undetermined": 0,
                           "total": 0},
                "limitations": [], "stats": {}, "partial": False,
                "verdicts": []})
        return self._send_json(200, {"run_id": run_id, "available": True,
                                     **summarize_review(doc)})

    def _serve_run_progress(self, run_id: str):
        """GET /api/runs/<id>/progress: live + final review progress.

        Always 200 for a known run. When the run has no
        review_progress.json yet (still in an early stage, or started
        before visualization landed), available=false — the UI shows
        '暂无进展记录' instead of an error. "hunks" merges the run's
        hunk list (status.json) with the progress doc: one row per
        hunk with its honest status (pending / probed / judged), its
        evidence items and its verdict (once the run finishes).
        The per-hunk evidence lives only in "hunks" (not duplicated
        under progress.evidence) to keep the polled payload small.
        """
        try:
            validate_run_id(run_id)
        except ValueError:
            return self._send_json(400, {"error": f"invalid run_id {run_id!r}"})
        status = self._registry.read_status(run_id)
        if status is None:
            return self._send_json(404, {"error": f"unknown run {run_id}"})
        doc = load_progress_doc(self._registry, run_id)
        if doc is None:
            return self._send_json(200, {
                "run_id": run_id, "available": False,
                "progress": None, "hunks": []})
        evidence = doc.get("evidence") or {}
        payload = {k: v for k, v in doc.items() if k != "evidence"}
        payload["evidence"] = {
            "global_items": evidence.get("global_items") or [],
            "unknown": evidence.get("unknown") or [],
            "stats": evidence.get("stats") or {},
        }
        rows = progress_mod.hunk_states(status.get("hunks") or [], doc)
        return self._send_json(200, {
            "run_id": run_id, "available": True,
            "progress": payload, "hunks": rows})

    def _serve_run_log(self, run_id: str, query: dict):
        try:
            validate_run_id(run_id)
        except ValueError:
            return self._send_json(400, {"error": f"invalid run_id {run_id!r}"})
        if self._registry.read_status(run_id) is None:
            return self._send_json(404, {"error": f"unknown run {run_id}"})
        try:
            wanted = int((query.get("lines") or ["200"])[0])
        except ValueError:
            wanted = 200
        wanted = max(1, min(wanted, 1000))
        kind = (query.get("kind") or ["runner"])[0]
        if kind not in ("runner", "npm"):
            return self._send_json(400, {"error": "未知日志类型"})
        filename = "npm-ci.log" if kind == "npm" else "runner.log"
        try:
            text = (self._registry.run_dir(run_id) / filename).read_text(
                encoding="utf-8", errors="replace")
        except OSError:
            return self._send_json(404, {"error": f"暂无 {filename}"})
        lines = text.splitlines()
        return self._send_json(200, {"run_id": run_id,
                                     "lines": lines[-wanted:],
                                     "truncated": len(lines) > wanted,
                                     "total_lines": len(lines)})

    # -- benchmark (Qodo cal.com) ----------------------------------------

    def _serve_bench_list(self, query=None):
        """GET /api/bench: cal.com PR rows + summary + running job for
        one model (?provider=…&model=…, defaulting to the server
        defaults). The payload also carries "model" (the viewed model)
        and "models" (every model that has benchmark data, for the
        dashboard's view filter).

        200 with the payload from BenchRunner.list_prs; 500 when the
        benchmark data itself is missing or broken (ts_subset.json).
        """
        try:
            provider, model = self._bench_view_fields(query or {})
            return self._send_json(
                200, self.server.bench.list_prs(provider, model))
        except ValueError as exc:
            return self._send_json(500, {"error": str(exc)})

    def _bench_view_fields(self, query: dict) -> tuple[str, str]:
        """provider/model for a bench view (GET query), defaulting to
        the server defaults (suoxie / gpt-6.1-terra)."""
        provider = (query.get("provider") or [None])[0] \
            or self.server.default_provider
        model = (query.get("model") or [None])[0] \
            or self.server.default_model
        provider = provider.strip() if isinstance(provider, str) else ""
        model = model.strip() if isinstance(model, str) else ""
        return (provider or self.server.default_provider,
                model or self.server.default_model)

    def _bench_model_fields(self, body: dict) -> tuple[str, str]:
        """provider/model for a bench start, defaulting to the server
        defaults (suoxie / gpt-6.1-terra)."""
        provider = body.get("provider") or self.server.default_provider
        model = body.get("model") or self.server.default_model
        provider = provider.strip() if isinstance(provider, str) else ""
        model = model.strip() if isinstance(model, str) else ""
        return provider, model

    def _serve_bench_run(self, pr_raw: str):
        """POST /api/bench/<n>/run: review + judge one PR in the
        background. Body: {"provider", "model", "key", "key_env_var",
        "retry"}. 202 with the job record; 400 when the PR is out of
        range, the model/key is bad, or a bench job is already running
        (409: the message says a job is running and to wait).
        A retry with an existing report.json only re-runs the reviewer
        (--retry-reviewer); without one it is a full run.
        """
        try:
            n = int(pr_raw)
        except ValueError:
            return self._send_json(400, {"error": f"不是有效的 PR 号：{pr_raw}"})
        body = self._read_json_body()
        provider, model = self._bench_model_fields(body)
        try:
            job = self.server.bench.start_single(
                n, provider, model, key=body.get("key"),
                key_env_var=body.get("key_env_var"),
                retry=bool(body.get("retry")))
        except bench_mod.BenchBusyError as exc:
            return self._send_json(409, {"error": str(exc)})
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        return self._send_json(202, {"job": job})

    def _serve_bench_run_all(self):
        """POST /api/bench/run-all: run cal.com #1..16 in order in the
        background. Body: {"provider", "model", "key", "key_env_var",
        "skip_judged" (default true)}. 202 with the job record; 400
        for a bad model/key, 409 when a bench job is already running.
        """
        body = self._read_json_body()
        provider, model = self._bench_model_fields(body)
        skip_judged = body.get("skip_judged", True)
        if not isinstance(skip_judged, bool):
            skip_judged = str(skip_judged).lower() in ("1", "true", "yes", "on")
        try:
            job = self.server.bench.start_all(
                provider, model, key=body.get("key"),
                key_env_var=body.get("key_env_var"),
                skip_judged=skip_judged)
        except bench_mod.BenchBusyError as exc:
            return self._send_json(409, {"error": str(exc)})
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        return self._send_json(202, {"job": job})

    def _serve_bench_log(self, pr_raw: str, query=None):
        """GET /api/bench/<n>/log: last lines of
        runs/<model>/cal-<n>/bench.log (?provider=…&model=… selects
        the model, defaulting to the server defaults; same shape as
        /api/runs/<id>/log). 404 when the PR has no bench.log yet."""
        try:
            n = int(pr_raw)
        except ValueError:
            return self._send_json(400, {"error": f"不是有效的 PR 号：{pr_raw}"})
        try:
            provider, model = self._bench_view_fields(query or {})
            return self._send_json(
                200, self.server.bench.log_lines(n, provider, model))
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        except FileNotFoundError as exc:
            return self._send_json(404, {"error": str(exc)})

    def _serve_run_detail(self, run_id: str):
        try:
            validate_run_id(run_id)
        except ValueError:
            return self._send_json(400, {"error": f"invalid run_id {run_id!r}"})
        status = self._registry.read_status(run_id)
        if status is None:
            return self._send_json(404, {"error": f"unknown run {run_id}"})
        run_dir = self._registry.run_dir(run_id)
        gates = {}
        for unit in status.get("units") or []:
            uid = unit.get("unit_id")
            if not uid:
                continue
            gates[uid] = {
                "status": (gate_mod.read_gate_status(run_dir, uid) or {}).get("status"),
                "decision": gate_mod.read_decision(
                    gate_mod.gate_dir_for(run_dir, uid)),
            }
        detail = dict(status)
        detail["gates"] = gates
        return self._send_json(200, detail)

    def _pick_gate_unit(self, run_id: str, unit: str | None):
        """Resolve the gate unit: explicit ?unit=, else the waiting one,
        else the first unit that has a bundle. Returns (unit_id, run_dir)
        or (None, run_dir) when the run has no gate at all."""
        run_dir = self._registry.run_dir(run_id)
        if unit:
            return unit, run_dir
        waiting = gate_mod.waiting_units(run_dir)
        if waiting:
            return waiting[0], run_dir
        gate_root = run_dir / "gate"
        if gate_root.is_dir():
            for entry in sorted(gate_root.iterdir()):
                if entry.is_dir() and (entry / "prompt_bundle.json").is_file():
                    return entry.name, run_dir
        return None, run_dir

    def _serve_gate(self, run_id: str, unit: str | None):
        try:
            validate_run_id(run_id)
        except ValueError:
            return self._send_json(400, {"error": f"invalid run_id {run_id!r}"})
        if self._registry.read_status(run_id) is None:
            return self._send_json(404, {"error": f"unknown run {run_id}"})
        unit_id, run_dir = self._pick_gate_unit(run_id, unit)
        if unit_id is None:
            return self._send_json(404, {"error": "no approval gate for this run"})
        bundle = gate_mod.read_prompt_bundle(run_dir, unit_id)
        if bundle is None:
            return self._send_json(404, {"error": "prompt bundle not found"})
        gate_dir = gate_mod.gate_dir_for(run_dir, unit_id)
        return self._send_json(200, {
            "unit_id": unit_id,
            "status": (gate_mod.read_gate_status(run_dir, unit_id) or {}).get("status"),
            "decision": gate_mod.read_decision(gate_dir),
            "bundle": bundle,
        })

    def _serve_decide(self, run_id: str, action: str):
        try:
            validate_run_id(run_id)
        except ValueError:
            return self._send_json(400, {"error": f"invalid run_id {run_id!r}"})
        if self._registry.read_status(run_id) is None:
            return self._send_json(404, {"error": f"unknown run {run_id}"})
        body = self._read_json_body()
        run_dir = self._registry.run_dir(run_id)
        waiting = gate_mod.waiting_units(run_dir)
        if not waiting:
            return self._send_json(409, {"error": "no pending approval for this run"})
        unit_id = waiting[0]
        gate_dir = gate_mod.gate_dir_for(run_dir, unit_id)
        decision = "approved" if action == "approve" else "rejected"
        record = gate_mod.decide(gate_dir, decision,
                                 note=body.get("note") if isinstance(body.get("note"), str) else None)
        return self._send_json(200, {"ok": True, "unit_id": unit_id,
                                     "decision": record})


def build_parser():
    parser = argparse.ArgumentParser(
        prog="review4.serve",
        description="review-4 MR review dashboard (local, http://127.0.0.1:PORT).")
    parser.add_argument("--env-file", default=None,
                        help="环境变量文件（默认读取项目根目录的 .env）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"port to listen on (default {DEFAULT_PORT})")
    parser.add_argument("--runs-dir", default=None,
                        help="run registry root (default: ~/.cache/review4/runs)")
    parser.add_argument("--repo", default=None,
                        help="default repo for dashboard-created reviews "
                             f"(default: {DEFAULT_REPO})")
    parser.add_argument("--default-provider", default=None,
                        help=f"default model provider (default: {DEFAULT_PROVIDER})")
    parser.add_argument("--default-model", default=None,
                        help=f"default model id (default: {DEFAULT_MODEL})")
    parser.add_argument("--qodo-dir", default=None,
                        help="benchmark/qodo directory for the Benchmark "
                             "section (default: <repo>/benchmark/qodo)")
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    automation.GITLAB_ENV_FILE = Path(args.env_file).expanduser() if args.env_file else _REPO_ROOT / ".env"
    try:
        automation.load_env_file(automation.GITLAB_ENV_FILE,
                                 required=bool(args.env_file))
    except ValueError as exc:
        parser.error(str(exc))
    server = create_server(args.port, args.runs_dir, repo=args.repo,
                           default_provider=args.default_provider,
                           default_model=args.default_model,
                           qodo_dir=args.qodo_dir)
    print(f"review-4 dashboard: http://127.0.0.1:{server.server_address[1]} "
          f"(runs: {server.runs_root}, repo: {server.repo})", flush=True)
    print("按 Ctrl-C 停止。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
