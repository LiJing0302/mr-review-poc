"""Shared creation and launch of pinned review runs."""
import secrets
import sys
import threading
from pathlib import Path
import runtime
from . import custom_models as custom_mod

_REPO_ROOT = Path(__file__).resolve().parent.parent

def launch_review(server, *, repo_raw, base, head, provider, model, require_approval=False,
                  mr_info=None, merge_sha=None, body=None, created_via="dashboard",
                  worktree_parent=None, pool_root=None, slot_kind=None,
                  carryover=None):
    body = body or {}
    # Model key check + merged config. This happens before the run
    # is registered, so a key error fails fast with 400 and leaves
    # no stray "starting" run. Shared with benchmark runs via
    # custom_models.prepare_spawn: custom providers and built-ins
    # with an override or a memory key get a merged config in the
    # run dir (apiKey as $VAR only, key in the child env only);
    # an untouched built-in whose key comes from a shell env var
    # uses the base models.json as before. Unknown providers pass
    # through unchanged, exactly as before (the runner fails later
    # with a clear error).
    try:
        merged_config, models_env_extra = custom_mod.prepare_spawn(
            server.custom_models, provider, model,
            key=body.get("key"),
            key_env_var=body.get("key_env_var"))
    except (ValueError, RuntimeError) as exc:
        raise ValueError(str(exc)) from exc
    if worktree_parent is not None:
        models_env_extra = dict(models_env_extra or {})
        models_env_extra['REVIEW4_AUTOMATION_WORKTREE_PARENT'] = str(worktree_parent)
        models_env_extra['REVIEW4_AUTOMATION_REPO'] = str(Path(str(repo_raw)).expanduser())
        if pool_root is not None:
            models_env_extra['REVIEW4_POOL_ROOT'] = str(pool_root)
        if slot_kind is not None:
            models_env_extra['REVIEW4_SLOT_KIND'] = str(slot_kind)

    repo = Path(str(repo_raw)).expanduser()
    run_id = secrets.token_hex(8)
    run_dir = server.registry.run_dir(run_id)
    server.registry.create_run(
        run_id,
        meta={"repo": str(repo), "base_sha": base, "head_sha": head,
              "provider": provider, "model": model,
              "output_dir": str(run_dir)},
        status="starting",
        extra={"require_approval": require_approval,
               "created_via": created_via, "merge_sha": merge_sha,
               "mr_url": mr_info["url"] if mr_info else None,
               "mr_title": mr_info["title"] if mr_info else None})
    argv = [sys.executable, "-m", "review4.run", "run",
            "--repo", str(repo), "--base", base, "--head", head,
            "--provider", provider, "--model", model,
            "--output-dir", str(run_dir),
            "--runs-dir", str(server.registry.runs_root),
            "--run-id", run_id]
    if merged_config is not None:
        # Custom model: the merged config lives in the run dir
        # (temporary, never in the repo); apiKey is a $VAR ref only.
        models_path = run_dir / "models.json"
        runtime.write_json(models_path, merged_config)
        argv += ["--models-config", str(models_path)]
    if mr_info:
        description_path = run_dir / "mr-description.txt"
        description_path.write_text(mr_info["description"], encoding="utf-8")
        description_path.chmod(0o600)
        argv += ["--mr-description", str(description_path)]
    if carryover:
        carryover_path = run_dir / "carryover.json"
        runtime.write_json(carryover_path, list(carryover))
        carryover_path.chmod(0o600)
        argv += ["--carryover", str(carryover_path)]
    if require_approval:
        argv.append("--require-approval")
    if worktree_parent is not None:
        argv = [sys.executable, '-m', 'review4.worker', '--run-id', run_id,
                '--runs-dir', str(server.registry.runs_root), '--', *argv]
    try:
        proc, log_fh = server.spawn_review(
            argv, _REPO_ROOT, run_dir / "runner.log",
            env_extra=models_env_extra)
    except Exception as exc:  # noqa: BLE001 - spawn failure must surface
        server.registry.set_status(run_id, "failed",
                                  error=f"启动评审进程失败：{exc}")
        raise RuntimeError(f"启动评审进程失败：{exc}") from exc
    server._children[run_id] = (proc, log_fh)
    threading.Thread(target=server._watch_child,
                     args=(run_id, proc, log_fh, proc.pid if worktree_parent is not None else None),
                     daemon=True).start()
    return {"run_id": run_id, "process_group": proc.pid if worktree_parent is not None else None, "base_sha": base,
                                 "head_sha": head, "merge_sha": merge_sha,
                                 "require_approval": require_approval,
                                 "output_dir": str(run_dir)}
