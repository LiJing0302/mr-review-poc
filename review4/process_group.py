"""Process-group ownership and cleanup for automated review workers.

Only groups launched as private sessions by the automation launcher may be
signalled. A recovered worker is identified by its run ID in the leader's
command line as well as its session/group ID; an uncertain identity is never
signalled.
"""
import os
import re
import signal
import subprocess
import time


def members(group):
    """Return live members, or None if the process table cannot be read."""
    try:
        with subprocess.Popen(['ps', '-axo', 'pid=,pgid=,stat='],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as proc:
            try:
                output, _ = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                return None
            if proc.returncode:
                return None
        found = []
        for line in output.splitlines():
            fields = line.split(None, 2)
            if len(fields) != 3:
                continue
            pid, pgid = int(fields[0]), int(fields[1])
            if pid != proc.pid and pgid == group and not fields[2].startswith('Z'):
                found.append(pid)
        return found
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def identifies_worker(group, run_id):
    if not isinstance(group, int) or group <= 1 or not run_id:
        return False
    try:
        if os.getpgid(group) != group or os.getsid(group) != group:
            return False
        result = subprocess.run(['ps', '-ww', '-p', str(group), '-o', 'command='],
                                capture_output=True, text=True, timeout=5, check=True)
        # ps renders arguments without reliably quoting paths with spaces (or
        # quotes); match only our fixed leading module arguments and run ID.
        pattern = r'(?:^|\s)-m\s+review4\.worker\s+--run-id\s+' + re.escape(run_id) + r'(?:\s|$)'
        return bool(re.search(pattern, result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return False


def kill_and_wait(group, timeout=5):
    """Kill an already verified owned group and confirm no live members remain."""
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except OSError:
        return False
    until = time.monotonic() + timeout
    while True:
        remaining = members(group)
        if remaining == []:
            return True
        if remaining is None or time.monotonic() >= until:
            return False
        time.sleep(.05)
