"""Trigger: CLI for review-4 (Phase 4).

    review4 run --repo <path> --base <sha> --head <sha> [--diff <file>]
                [--mr-description <file>] --provider <p> --model <m>
                [--models-config <path>] [--rules-dir <path>]
                --output-dir <dir>

--diff given: use it directly, do not run git diff. Otherwise the diff is
`git diff base...head` in --repo (three-dot: the MR diff).

When engine/reviewer/assembler are not injected, run_review() builds the
real components (FactEngine, ModelAdapter + Reviewer, Assembler, real
worktree snapshot) from --models-config (default: examples/models.json
next to this package). No model API is called from this module itself.

jihulab API fetching of an MR (base/head SHAs and description) is a later
item: it needs jihulab credentials, which are not available here.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from .assembler import Assembler
from .fact_engine import FactEngine
from .model_adapter import ModelAdapter
from .reviewer import Reviewer
from .runner import Runner, real_snapshot_fn

DEFAULT_MODELS_CONFIG = Path(__file__).resolve().parent.parent / "examples" / "models.json"


def build_components(provider, model, models_config=None, rules_dir=None):
    """Build the real pipeline components for a provider/model.

    Returns (engine, reviewer, assembler, snapshot_fn). Raises a clear
    RuntimeError when the models config file is missing, and ValueError
    (from resolve_model) for an unknown provider/model or missing key.
    No network call happens here.
    """
    config_path = Path(models_config) if models_config else DEFAULT_MODELS_CONFIG
    if not config_path.is_file():
        raise RuntimeError(
            f"models config not found: {config_path} "
            "(pass --models-config <path to models.json>)")
    engine = FactEngine(config={"rules_dir": rules_dir} if rules_dir else {})
    adapter = ModelAdapter.from_config(str(config_path), provider, model)
    reviewer = Reviewer(adapter)
    return engine, reviewer, Assembler(), real_snapshot_fn


def build_parser():
    parser = argparse.ArgumentParser(
        prog="review4", description="review-4 MR review pipeline.")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run one MR review")
    run.add_argument("--repo", required=True, help="path to the git repo")
    run.add_argument("--base", required=True, help="base commit SHA")
    run.add_argument("--head", required=True, help="head commit SHA")
    run.add_argument("--diff", default=None,
                     help="diff file to use directly (no git diff)")
    run.add_argument("--mr-description", default=None,
                     help="file with the MR description text")
    run.add_argument("--carryover", default=None,
                     help="JSON file with previous-round conclusions to "
                          "recheck (list of file/issue/reason items)")
    run.add_argument("--provider", required=True, help="model provider id")
    run.add_argument("--model", required=True, help="model id")
    run.add_argument("--models-config", default=None,
                     help="path to models.json "
                          "(default: examples/models.json next to review4/)")
    run.add_argument("--rules-dir", default=None,
                     help="project rules dir for the rules engine "
                          "(default: builtin rules only, plus "
                          "<repo>/.review/rules when present)")
    run.add_argument("--output-dir", required=True,
                     help="directory for report.json, review.json, run.json")
    run.add_argument("--require-approval", action="store_true",
                     help="pause before the reviewer stage: write the prompt "
                          "bundle to the run registry and wait for a human "
                          "approve/reject in the dashboard "
                          "(see review4.serve)")
    run.add_argument("--runs-dir", default=None,
                     help="run registry root (default: ~/.cache/review4/runs)")
    run.add_argument("--run-id", default=None,
                     help="reuse an existing registry run id (the dashboard "
                          "pre-creates it as 'starting'); default: random")
    return parser


def resolve_diff(*, repo, base, head, diff_file=None):
    """Return the diff text. A --diff file is used verbatim; otherwise run
    `git diff base...head` in the repo."""
    if diff_file:
        return Path(diff_file).read_text(encoding="utf-8")
    proc = subprocess.run(["git", "-C", str(repo), "diff", f"{base}...{head}"],
                          capture_output=True, text=True, timeout=300)
    if proc.returncode != 0:
        raise RuntimeError(
            f"git diff {base}...{head} failed in {repo}: {proc.stderr.strip()}")
    return proc.stdout


def load_mr_description(path):
    if path is None:
        return None
    return Path(path).read_text(encoding="utf-8")


def load_carryover(path):
    """Load previous-round conclusions from a JSON file, or None."""
    if path is None:
        return None
    import json
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return data if isinstance(data, list) else None


def run_review(*, repo, base, head, diff=None, mr_description=None,
               provider, model, output_dir,
               engine=None, reviewer=None, assembler=None, snapshot_fn=None,
               models_config=None, rules_dir=None,
               require_approval=False, runs_dir=None, run_id=None,
               carryover=None):
    """Run one review. Returns (review_dict, run_record_dict).

    engine/reviewer/assembler are the pipeline components (interfaces in
    IMPLEMENTATION.md section 2). When any of them is missing, the real
    components are built from --models-config (see build_components);
    tests may still inject fakes for all three, in which case no model
    config is needed and the runner's default snapshot is used unless
    snapshot_fn is given.

    When require_approval is on, the runner pauses before the reviewer
    stage for a human approve/reject; a rejection returns
    (None, run_record_dict) with the registry status "rejected".
    """
    model_info = {"provider": provider, "model": model}
    if engine is None or reviewer is None or assembler is None:
        real_engine, real_reviewer, real_assembler, real_snapshot = \
            build_components(provider, model, models_config, rules_dir)
        engine = engine if engine is not None else real_engine
        reviewer = reviewer if reviewer is not None else real_reviewer
        assembler = assembler if assembler is not None else real_assembler
        if snapshot_fn is None:
            snapshot_fn = real_snapshot
        # Gate bundle shows where the model lives (provider/model/base_url);
        # never the key (the adapter holds it, model_info does not).
        adapter = getattr(real_reviewer, "model_adapter", None)
        config = getattr(adapter, "config", None)
        base_url = getattr(config, "base_url", None)
        if base_url:
            model_info["base_url"] = base_url
    if not provider or not model:
        raise ValueError("provider and model must be non-empty strings")
    diff_text = resolve_diff(repo=repo, base=base, head=head, diff_file=diff)
    description = load_mr_description(mr_description)
    if isinstance(carryover, str):
        carryover = load_carryover(carryover)
    runner = Runner(engine, reviewer, assembler, snapshot_fn=snapshot_fn,
                    runs_dir=runs_dir, require_approval=require_approval,
                    install_dependencies=True)
    return runner.run(repo=repo, base=base, head=head, diff_text=diff_text,
                      mr_description=description, output_dir=output_dir,
                      model_info=model_info,
                      run_id=run_id, carryover=carryover)


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == "run":
        review, _record = run_review(
            repo=args.repo, base=args.base, head=args.head,
            diff=args.diff, mr_description=args.mr_description,
            provider=args.provider, model=args.model,
            models_config=args.models_config, rules_dir=args.rules_dir,
            output_dir=args.output_dir,
            require_approval=args.require_approval, runs_dir=args.runs_dir,
            run_id=args.run_id, carryover=args.carryover)
        if review is None:
            print("本次评审在人工审批关卡被拒绝，未调用模型。")
        return 0
    raise AssertionError(f"unknown command {args.command!r}")  # unreachable


if __name__ == "__main__":
    sys.exit(main())
