"""Session leader for one automated review, independent of its orchestrator."""
import argparse
import fcntl
import os
import signal
import subprocess
import time
from pathlib import Path

from . import process_group
from .registry import RunRegistry


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--runs-dir', required=True)
    parser.add_argument('command', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command
    if command and command[0] == '--':
        command = command[1:]
    if not command or os.getpgrp() != os.getpid():
        parser.error('自动评审需要独立进程组和评审命令')
    registry = RunRegistry(args.runs_dir)
    lease = None
    try:
        parent = os.environ.get('REVIEW4_AUTOMATION_WORKTREE_PARENT')
        if parent:
            lock_path = Path(parent) / '.review4-worktree.lock'
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            lease = os.fdopen(fd, 'a+')
            # The review process inherits this lease as well. A restart or an
            # uncertain prior attempt cannot silently switch its worktree.
            fcntl.flock(lease, fcntl.LOCK_EX)
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL,
                                 pass_fds=(lease.fileno(),) if lease else ())
        returncode = child.wait()
    except OSError as exc:
        registry.set_status(args.run_id, 'failed', error=f'无法启动评审：{exc}')
        return 1

    # Keep the group leader alive, and therefore its identity stable, until
    # every leftover tool is gone. This also works if the orchestrator exits.
    group = os.getpgrp()
    while True:
        live = process_group.members(group)
        if live is not None:
            others = [pid for pid in live if pid != os.getpid()]
            if not others:
                break
            for pid in others:
                try:
                    if os.getpgid(pid) == group:
                        os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        time.sleep(.1)
    status = registry.read_status(args.run_id)
    if status and status.get('status') in ('starting', 'running', 'waiting_approval'):
        registry.set_status(args.run_id, 'failed', error='评审进程已退出但没有最终结果（详见 runner.log）')
    # Overflow (temp) pool slots do not keep their worktree: drop it
    # while the lease is still held so no new review can start inside
    # a half-removed tree. Resident slots keep node_modules for reuse.
    parent = os.environ.get('REVIEW4_AUTOMATION_WORKTREE_PARENT')
    repo = os.environ.get('REVIEW4_AUTOMATION_REPO')
    if parent and repo and os.environ.get('REVIEW4_SLOT_KIND') == 'temp':
        try:
            from . import pool
            pool.cleanup_temp_slot(repo, parent)
        except Exception:
            pass
    if lease:
        lease.close()
    return returncode or 0


if __name__ == '__main__':
    raise SystemExit(main())
