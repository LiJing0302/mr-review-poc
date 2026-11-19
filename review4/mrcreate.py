"""Resolve base/head SHAs for a dashboard-created MR review.

Two creation modes (see review4.serve ``POST /api/runs``):

* merge mode: the user pastes a merge commit SHA (or the whole
  "merge xxx into xxxx ..." line — the first 40-hex string is
  extracted). head = ``<merge>^2``, base = ``merge-base <merge>^1
  <merge>^2`` — the agreed derivation for an already-merged MR.
* base_head mode: the user supplies base and head SHAs directly.

All git calls go through argv (never shell=True). SHAs are validated
(40 hex chars) before any git call, and every failure raises an
error whose message is already in Chinese, so the dashboard can show
it verbatim. No network, no model calls, no secrets here.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

_SHA_RE = re.compile(r"\b[0-9a-fA-F]{40}\b")
_FULL_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

GIT_TIMEOUT = 60


class NotMergeCommitError(ValueError):
    """The given commit has no second parent (not a merge commit)."""


def extract_sha(text: str | None) -> str | None:
    """First 40-hex string in the pasted text, lowercased, or None."""
    if not isinstance(text, str):
        return None
    match = _SHA_RE.search(text)
    return match.group(0).lower() if match else None


def validate_sha(value, name: str = "SHA") -> str:
    """A 40-hex commit SHA (lowercased), or ValueError with a Chinese message."""
    text = value.strip() if isinstance(value, str) else ""
    if not _FULL_SHA_RE.match(text):
        shown = text[:60] + ("…" if len(text) > 60 else "")
        raise ValueError(f"{name}不是 40 位十六进制提交 SHA：{shown!r}")
    return text.lower()


def run_git(repo, args: list[str], timeout: int = GIT_TIMEOUT) -> str:
    """Run ``git -C <repo> <args>`` (argv only). Returns stripped stdout.

    Raises RuntimeError with a Chinese message on missing git, timeout,
    or a non-zero exit (stderr snippet included).
    """
    try:
        proc = subprocess.run(["git", "-C", str(repo), *args],
                              capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RuntimeError("找不到 git 命令，请先安装 git")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"git {' '.join(args)} 超时（{timeout} 秒）")
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()[:300]
        raise RuntimeError(f"git {' '.join(args)} 失败：{detail or '未知错误'}")
    return proc.stdout.strip()


def ensure_git_repo(repo) -> Path:
    """The repo path exists and is a git repo; returns it as a Path."""
    path = Path(repo).expanduser() if isinstance(repo, (str, Path)) else Path("")
    if not path.is_dir():
        raise RuntimeError(f"仓库路径不存在：{path}")
    try:
        run_git(path, ["rev-parse", "--git-dir"])
    except RuntimeError as exc:
        raise RuntimeError(f"{path} 不是 git 仓库（{exc})")
    return path


def ensure_commit(repo, sha: str) -> None:
    """The SHA names a commit in the repo, or ValueError."""
    try:
        run_git(repo, ["cat-file", "-e", f"{sha}^{{commit}}"])
    except RuntimeError:
        raise ValueError(f"提交 {sha} 在仓库里不存在")


def resolve_merge(repo, merge_sha: str) -> tuple[str, str]:
    """(base, head) for a merged MR's merge commit.

    head = ``<merge>^2`` (the merged branch tip), base =
    ``merge-base <merge>^1 <merge>^2`` (the fork point). Raises
    NotMergeCommitError when the commit has no second parent.
    """
    sha = validate_sha(merge_sha, "merge SHA")
    path = ensure_git_repo(repo)
    ensure_commit(path, sha)
    try:
        head = run_git(path, ["rev-parse", f"{sha}^2"])
    except RuntimeError:
        raise NotMergeCommitError(
            "该提交不是合并提交（没有第二父提交），请用 base+head 模式创建")
    base = run_git(path, ["merge-base", f"{sha}^1", f"{sha}^2"])
    return validate_sha(base, "base SHA"), validate_sha(head, "head SHA")


def resolve_base_head(repo, base: str, head: str) -> tuple[str, str]:
    """(base, head) from two user-supplied SHAs, validated to exist."""
    base_sha = validate_sha(base, "base SHA")
    head_sha = validate_sha(head, "head SHA")
    path = ensure_git_repo(repo)
    ensure_commit(path, base_sha)
    ensure_commit(path, head_sha)
    return base_sha, head_sha


def parse_gitlab_mr(url):
    """Parse a GitLab MR URL without accepting credentials or URL parameters."""
    from urllib.parse import urlsplit, unquote
    if not isinstance(url, str):
        raise ValueError('请输入完整的 GitLab MR 链接')
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        raise ValueError('GitLab MR 链接无效') from None
    match = re.fullmatch(r'/(.+)/-/merge_requests/([1-9][0-9]*)/?', parts.path)
    if (parts.scheme not in ('http', 'https') or not parts.hostname or
            parts.username or parts.password or parts.query or parts.fragment or not match):
        raise ValueError('请输入不含账号、查询参数或片段的 GitLab MR 链接')
    project = unquote(match.group(1))
    if any(part in ('', '.', '..') for part in project.split('/')) or any(c in project for c in ('\\', '\n', '\r')):
        raise ValueError('MR 项目路径无效')
    return parts, project, match.group(2)


def validate_gitlab_origin(repo, url):
    """Validate that the configured GitLab project matches the repository origin."""
    import urllib.parse
    parts, project, _ = parse_gitlab_mr(url)
    if parts.scheme != 'https':
        raise ValueError('GitLab MR 链接必须使用 HTTPS，以保护 Access Token')
    repo = ensure_git_repo(repo)
    remote = run_git(repo, ['remote', 'get-url', 'origin'])
    parsed = urllib.parse.urlsplit(remote)
    if parsed.scheme in ('http', 'https', 'ssh') and parsed.hostname:
        host, path = parsed.hostname, parsed.path.lstrip('/')
        remote_port = parsed.port
    else:
        match = re.fullmatch(r'(?:[^@/]+@)?([^:/]+):(.+)', remote)
        if not match:
            raise ValueError('无法识别本地仓库 origin 的 GitLab 地址')
        host, path, remote_port = match.group(1), match.group(2), None
    if host.lower() != parts.hostname.lower() or path.removesuffix('.git').rstrip('/') != project.rstrip('/'):
        raise ValueError('MR 链接与本地仓库 origin 不匹配')
    if parsed.scheme in ('http', 'https') and (parsed.scheme != parts.scheme or remote_port != parts.port):
        raise ValueError('MR 链接与 origin 的协议或端口不匹配')

    return repo, remote, parsed


def load_gitlab_mr(repo, url, token):
    """Resolve immutable GitLab diff refs, matching the target repository origin.

    Fetch absent objects from origin without changing local branches. The API
    token is never included in a URL, git argv, error, or persisted config.
    """
    import base64
    import json
    import os
    import urllib.error
    import urllib.parse
    import urllib.request

    parts, project, iid = parse_gitlab_mr(url)
    if parts.scheme != 'https':
        raise ValueError('GitLab MR 链接必须使用 HTTPS，以保护 Access Token')
    if not isinstance(token, str) or not token.strip() or any(c in token for c in '\r\n'):
        raise ValueError('请填写有效的 GitLab Access Token')
    token = token.strip()
    repo, remote, parsed = validate_gitlab_origin(repo, url)

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    endpoint = urllib.parse.urlunsplit((parts.scheme, parts.netloc,
        '/api/v4/projects/' + urllib.parse.quote(project, safe='') + '/merge_requests/' + iid, '', ''))
    request = urllib.request.Request(endpoint, headers={'Accept': 'application/json', 'PRIVATE-TOKEN': token})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=20) as response:
            data = json.load(response)
    except urllib.error.HTTPError as exc:
        raise ValueError(f'GitLab 返回 HTTP {exc.code}；请检查 MR 链接及访问权限') from None
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        raise ValueError('无法读取 GitLab MR；请检查网络、链接和访问权限') from None
    if not isinstance(data, dict) or not isinstance(data.get('diff_refs'), dict):
        raise ValueError('GitLab 尚未提供完整 diff 快照，请稍后重试')
    refs = data['diff_refs']
    base = validate_sha(refs.get('base_sha'), 'GitLab diff base SHA')
    head = validate_sha(refs.get('head_sha'), 'GitLab diff head SHA')

    def exists(sha):
        return subprocess.run(['git', '-C', str(repo), 'cat-file', '-e', sha + '^{commit}'],
                              capture_output=True, timeout=30).returncode == 0

    if not exists(base) or not exists(head):
        env = os.environ.copy()
        env['GIT_TERMINAL_PROMPT'] = '0'
        # HTTPS authentication is scoped to the matching origin. SSH uses
        # the user's normal SSH credentials; the token remains API-only.
        if parsed.scheme in ('http', 'https'):
            header = base64.b64encode(('oauth2:' + token).encode()).decode()
            env['GIT_CONFIG_COUNT'] = '2'
            env['GIT_CONFIG_KEY_0'] = 'http.' + urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', '')) + '.extraheader'
            env['GIT_CONFIG_VALUE_0'] = 'Authorization: Basic ' + header
            env['GIT_CONFIG_KEY_1'] = 'http.followRedirects'
            env['GIT_CONFIG_VALUE_1'] = 'false'
        def fetch(ref):
            try:
                return subprocess.run(['git', '-C', str(repo), '-c', 'core.hooksPath=/dev/null',
                    'fetch', '--no-tags', '--no-write-fetch-head', 'origin', ref],
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=180, env=env).returncode == 0
            except (subprocess.TimeoutExpired, OSError):
                return False
        if not exists(head):
            fetch('refs/merge-requests/' + iid + '/head')
        for sha in (base, head):
            if not exists(sha):
                fetch(sha)
        if not exists(base) or not exists(head):
            raise ValueError('无法获取 GitLab 固定提交；请检查仓库访问权限或先获取对应 Git 对象')
    # The runner uses git diff base...head. Verify it resolves to GitLab's
    # exact diff base, rather than silently reviewing a different range.
    actual_base = run_git(repo, ['merge-base', base, head])
    if actual_base != base:
        raise ValueError('GitLab diff base 不是 head 的祖先，无法按固定快照生成评审 diff')
    return {'url': url.strip().rstrip('/'), 'base_sha': base, 'head_sha': head,
            'title': str(data.get('title') or '')[:1000],
            'description': str(data.get('description') or '')[:100000]}
