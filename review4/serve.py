"""Dashboard service for review-4 (stdlib http.server only).

Usage: python3 -m review4.serve [--port 8766] [--runs-dir ...]
Then open http://127.0.0.1:8766

The UI polls the run registry (status.json per run, written live by
the runner) and renders the pipeline; the only writes are the gate
decisions (dashboard approve/reject -> gate/<unit>/decision.json).
Binds 127.0.0.1 only: this is a local dashboard, not a public service.

JSON API:
  GET  /api/runs                        run list (newest first)
  GET  /api/runs/<id>                  run detail (stages, hunks, units, gates)
  GET  /api/runs/<id>/gate[?unit=...]  prompt bundle of the waiting unit
  POST /api/runs/<id>/gate/approve     {"note": "..."} -> decision.json
  POST /api/runs/<id>/gate/reject      {"note": "..."} -> decision.json
"""
from __future__ import annotations

import argparse
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# runtime.py lives at the repo root (reused infrastructure).
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from . import gate as gate_mod  # noqa: E402
from .registry import RunRegistry, default_runs_root, validate_run_id  # noqa: E402

DEFAULT_PORT = 8766
_UI_DIR = Path(__file__).resolve().parent / "dashboard_ui"


class DashboardServer(ThreadingHTTPServer):
    """Threading HTTP server carrying the registry (daemon threads)."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, runs_root=None):
        self.runs_root = Path(runs_root).expanduser() if runs_root \
            else default_runs_root()
        self.registry = RunRegistry(self.runs_root)
        super().__init__(address, _Handler)


def create_server(port: int = DEFAULT_PORT, runs_dir=None) -> DashboardServer:
    return DashboardServer(("127.0.0.1", port), runs_dir)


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
            return self._send_json(200, {"runs": self._registry.list_runs()})
        parts = [p for p in path.split("/") if p]
        if len(parts) == 3 and parts[0] == "api" and parts[1] == "runs":
            return self._serve_run_detail(parts[2])
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "runs" \
                and parts[3] == "gate":
            unit = parse_qs(parsed.query).get("unit", [None])[0]
            return self._serve_gate(parts[2], unit)
        return self._send_json(404, {"error": f"unknown route {path}"})

    def do_POST(self):
        parsed = urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) == 5 and parts[0] == "api" and parts[1] == "runs" \
                and parts[3] == "gate" and parts[4] in ("approve", "reject"):
            return self._serve_decide(parts[2], parts[4])
        return self._send_json(404, {"error": f"unknown route {parsed.path}"})

    # -- handlers ---------------------------------------------------------

    def _serve_index(self):
        index = _UI_DIR / "index.html"
        try:
            body = index.read_bytes()
        except OSError as e:
            return self._send_json(500, {"error": f"dashboard UI missing: {e}"})
        return self._send_html(200, body)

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
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"port to listen on (default {DEFAULT_PORT})")
    parser.add_argument("--runs-dir", default=None,
                        help="run registry root (default: ~/.cache/review4/runs)")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    server = create_server(args.port, args.runs_dir)
    print(f"review-4 dashboard: http://127.0.0.1:{server.server_address[1]} "
          f"(runs: {server.runs_root})", flush=True)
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
