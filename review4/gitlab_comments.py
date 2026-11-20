"""Explicit, at-most-once publication of review summaries to GitLab."""
from __future__ import annotations

import hashlib
import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import automation
from .registry import validate_run_id


def _text(value):
    # Plain text cannot inject links, HTML, mentions, headings, or list syntax.
    value = html.escape(str(value or ''), quote=False)
    value = re.sub(r'([\\`*_{}\[\]()#+.!|~>\-])', r'\\\1', value)
    return value.replace('@', '&#64;').replace('\r', '').replace('\n', '  \n')


def render_comment(run_id, head_sha, review):
    risks = [v for v in review.get('verdicts', []) if v.get('verdict') == 'risk']
    lines = ['## 🤖 AI 代码评审', '', f'发现 **{len(risks)} 项风险**' if risks else '本次未产生风险结论']
    for index, verdict in enumerate(risks, 1):
        ref = verdict.get('hunk_ref') or {}
        title = _text(verdict.get('issue') or '风险详情')
        location = _text(ref.get('file') or '位置未知')
        if ref.get('hunk') is not None:
            location += f' · 第 {int(ref["hunk"])} 个变更块'
        lines += ['', f'### {index}. {title}', '', f'**位置：** {location}', '',
                  f'**问题：** {_text(verdict.get("reason") or "未提供说明")}']
        suggestion = verdict.get('suggestion')
        if isinstance(suggestion, str) and suggestion.strip():
            lines += ['', f'**建议：** {_text(suggestion)}']
        for extra in verdict.get('additional_hunk_refs') or []:
            if isinstance(extra, dict) and extra.get('file'):
                lines += ['', f'**相关位置：** {_text(extra["file"])}']
    lines += ['', '---', '', f'评审快照：`{head_sha[:8]}` · 运行编号：`{run_id}`']
    return '\n'.join(lines)


def preview(store, registry, run_id):
    validate_run_id(run_id)
    status = registry.read_status(run_id)
    if not status or status.get('status') != 'completed':
        return {'available': False}
    with store.connect() as db:
        row = db.execute('''SELECT p.url AS project_url,p.token_env,j.iid,j.head_sha,j.base_sha,
              o.head_sha AS latest_head,o.base_sha AS latest_base
            FROM jobs j JOIN projects p ON p.id=j.project_id
            LEFT JOIN observations o ON o.project_id=j.project_id AND o.iid=j.iid
            WHERE j.run_id=? OR EXISTS (SELECT 1 FROM attempts a WHERE a.job_id=j.id AND a.run_id=?)
            ORDER BY j.id DESC LIMIT 1''', (run_id, run_id)).fetchone()
        record = db.execute('SELECT state,note_id,url,updated_at FROM gitlab_comments WHERE run_id=?', (run_id,)).fetchone()
    if not row or row['head_sha'] != status.get('head_sha') or row['base_sha'] != status.get('base_sha'):
        return {'available': False}
    try:
        with (registry.run_dir(run_id) / 'review.json').open(encoding='utf-8') as f:
            review = json.load(f)
        if not isinstance(review, dict) or not isinstance(review.get('verdicts'), list):
            return {'available': False}
        body = render_comment(run_id, row['head_sha'], review)
    except (OSError, ValueError, TypeError, KeyError):
        return {'available': False}
    url = row['project_url'].rstrip('/') + '/-/merge_requests/' + str(row['iid'])
    return {'available': True, 'mr_url': url, 'head_sha': row['head_sha'],
            'stale': bool(row['latest_head'] != row['head_sha'] or row['latest_base'] != row['base_sha']),
            'body': body, 'digest': hashlib.sha256(body.encode()).hexdigest(),
            'publication': dict(record) if record else None}


class PublishError(Exception):
    pass


def publish(store, registry, run_id, digest):
    result = preview(store, registry, run_id)
    if not result.get('available'):
        raise PublishError('该运行没有可发布的自动评审结果')
    if not isinstance(digest, str) or digest != result['digest']:
        raise PublishError('评审内容已变化，请重新预览')
    with store.connect() as db:
        row = db.execute('''SELECT p.url,p.token_env,j.iid FROM jobs j JOIN projects p ON p.id=j.project_id
           WHERE j.run_id=? OR EXISTS (SELECT 1 FROM attempts a WHERE a.job_id=j.id AND a.run_id=?)
           ORDER BY j.id DESC LIMIT 1''', (run_id, run_id)).fetchone()
    try:
        client = automation.GitLab(dict(row))
    except automation.GitLabError as exc:
        raise PublishError(str(exc)) from None
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT state FROM gitlab_comments WHERE run_id=?', (run_id,)).fetchone()
        if old and old['state'] in ('sending', 'unknown', 'sent'):
            raise PublishError('该运行已发送或发送状态未确认，请先检查 GitLab 评论')
        db.execute('''INSERT INTO gitlab_comments(run_id,state,updated_at) VALUES(?, 'sending', ?)
                      ON CONFLICT(run_id) DO UPDATE SET state='sending',updated_at=excluded.updated_at''', (run_id, time.time()))
    url = client.origin + '/api/v4/projects/' + client.path + '/merge_requests/' + str(int(row['iid'])) + '/notes'
    req = urllib.request.Request(url, data=json.dumps({'body': result['body']}).encode(),
        headers={'PRIVATE-TOKEN': client.token, 'Content-Type': 'application/json', 'Accept': 'application/json'}, method='POST')
    try:
        with client.opener.open(req, timeout=20) as res:
            data = json.load(res)
        note_id = data.get('id')
        if isinstance(note_id, bool) or not isinstance(note_id, int) or note_id <= 0:
            raise ValueError('missing note id')
    except urllib.error.HTTPError as exc:
        definite = 400 <= exc.code < 500 and exc.code not in (408, 409)
        state = 'failed' if definite else 'unknown'
        with store.connect() as db:
            db.execute('UPDATE gitlab_comments SET state=?,updated_at=? WHERE run_id=?', (state, time.time(), run_id))
        if definite:
            raise PublishError(f'GitLab 返回 HTTP {exc.code}，请检查 Token 权限和 MR 状态') from None
        raise PublishError('发送结果无法确认，请先检查 GitLab 评论，避免重复发送') from None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError, AttributeError):
        with store.connect() as db:
            db.execute("UPDATE gitlab_comments SET state='unknown',updated_at=? WHERE run_id=?", (time.time(), run_id))
        raise PublishError('发送结果无法确认，请先检查 GitLab 评论，避免重复发送') from None
    comment_url = result['mr_url'] + '#note_' + str(note_id)
    with store.connect() as db:
        db.execute("UPDATE gitlab_comments SET state='sent',note_id=?,url=?,updated_at=? WHERE run_id=?", (note_id, comment_url, time.time(), run_id))
    return {'state': 'sent', 'note_id': note_id, 'url': comment_url}
