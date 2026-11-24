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


def _hunk_index(diff):
    """Map (file, hunk) -> diff hunk dict, or {} when diff is unusable."""
    index = {}
    if not isinstance(diff, dict):
        return index
    for entry in diff.get('files') or []:
        if not isinstance(entry, dict):
            continue
        for hunk in entry.get('hunks') or []:
            if isinstance(hunk, dict) and hunk.get('hunk') is not None:
                index[(entry.get('file'), hunk['hunk'])] = hunk
    return index


def _diff_file_index(diff):
    """Map file path -> diff file entry, or {} when diff is unusable."""
    index = {}
    if not isinstance(diff, dict):
        return index
    for entry in diff.get('files') or []:
        if isinstance(entry, dict) and entry.get('file'):
            index[entry['file']] = entry
    return index


def _verdict_key(verdict):
    """Stable per-verdict key for inline-comment bookkeeping."""
    vid = verdict.get('id')
    if isinstance(vid, str) and vid:
        return vid
    ref = verdict.get('hunk_ref') or {}
    raw = f"{ref.get('file')}#{ref.get('hunk')}#{verdict.get('issue') or ''}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _inline_anchor(verdict, diff, hunks, files):
    """First changed line of the verdict's hunk, for a GitLab position.

    Returns (anchor, None) or (None, skip_reason). Added lines anchor on
    the new file; deletion-only hunks anchor on the old file.
    """
    ref = verdict.get('hunk_ref') or {}
    if diff is None:
        return None, '无 diff 数据'
    hunk = hunks.get((ref.get('file'), ref.get('hunk')))
    if hunk is None:
        return None, 'diff 中未找到该变更块'
    entry = files.get(ref.get('file')) or {}
    old_path = entry.get('base_path') or ref.get('file')
    new_path = entry.get('head_path') or ref.get('file')
    raw = [ln for ln in hunk.get('lines') or [] if isinstance(ln, dict)]
    for ln in raw:
        if ln.get('kind') == 'add' and isinstance(ln.get('new_no'), int):
            return {'file': ref.get('file'), 'line': ln['new_no'], 'line_kind': 'new',
                    'old_path': old_path, 'new_path': new_path}, None
    for ln in raw:
        if ln.get('kind') == 'del' and isinstance(ln.get('old_no'), int):
            return {'file': ref.get('file'), 'line': ln['old_no'], 'line_kind': 'old',
                    'old_path': old_path, 'new_path': new_path}, None
    return None, '变更块无新增或删除行'


def render_inline_body(verdict):
    """Inline discussion body: title + description + suggestion, escaped."""
    lines = [f"**{_text(verdict.get('issue') or '风险详情')}**", '',
             f"**问题描述：** {_text(verdict.get('reason') or '未提供说明')}"]
    suggestion = verdict.get('suggestion')
    if isinstance(suggestion, str) and suggestion.strip():
        lines += ['', f'**建议：** {_text(suggestion)}']
    return '\n'.join(lines)


def inline_items(review, diff):
    """One inline-discussion candidate per risk verdict (no DB state)."""
    hunks = _hunk_index(diff)
    files = _diff_file_index(diff)
    items = []
    for verdict in review.get('verdicts', []):
        if verdict.get('verdict') != 'risk':
            continue
        anchor, skip_reason = _inline_anchor(verdict, diff, hunks, files)
        item = {'verdict_key': _verdict_key(verdict),
                'verdict_id': verdict.get('id'),
                'file': (verdict.get('hunk_ref') or {}).get('file'),
                'title': verdict.get('issue') or '风险详情',
                'body': render_inline_body(verdict),
                'anchorable': anchor is not None}
        if anchor:
            item.update({'line': anchor['line'], 'line_kind': anchor['line_kind'],
                         'old_path': anchor['old_path'], 'new_path': anchor['new_path']})
        else:
            item.update({'line': None, 'line_kind': None, 'skip_reason': skip_reason})
        items.append(item)
    return items


def _comment_digest(body, items):
    """Digest over summary body + inline content (not publication state)."""
    content = [{'verdict_key': i['verdict_key'], 'file': i['file'], 'line': i['line'],
                'line_kind': i['line_kind'], 'title': i['title'], 'body': i['body'],
                'anchorable': i['anchorable']} for i in items]
    raw = body + '\n' + json.dumps(content, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _line_range(hunk):
    """New-file line range covered by a diff hunk, or None."""
    numbers = [ln['new_no'] for ln in hunk.get('lines') or []
               if isinstance(ln, dict) and isinstance(ln.get('new_no'), int)]
    if not numbers:
        return None
    return min(numbers), max(numbers)


def _snippet_lines(hunk, context=2, limit=30):
    """Changed lines of a hunk with a little context, diff-prefixed.

    Returns (rendered_lines, total_selected). Long snippets are cut at
    `limit` lines; the caller notes the truncation.
    """
    raw = [ln for ln in hunk.get('lines') or [] if isinstance(ln, dict)]
    keep = set()
    for i, ln in enumerate(raw):
        if ln.get('kind') in ('add', 'del'):
            keep.update(range(max(0, i - context), min(len(raw), i + context + 1)))
    selected = [raw[i] for i in sorted(keep)]
    rendered = []
    for ln in selected:
        prefix = {'add': '+', 'del': '-'}.get(ln.get('kind'), ' ')
        rendered.append(prefix + str(ln.get('text') or ''))
    return rendered[:limit], len(rendered)


def _fence(text):
    """A backtick fence longer than any backtick run inside the text."""
    longest = max((len(m.group()) for m in re.finditer(r'`+', text)), default=0)
    return '`' * max(3, longest + 1)


def _summary_verdicts(review, items):
    """Return risks that need a top-level MR note.

    When a risk can be anchored to a changed line, its inline discussion is
    the complete comment for that risk. Risks without a valid anchor stay in
    the summary note so they are still visible to the reviewer. A review with
    no risks keeps the normal empty-result note.
    """
    risks = [v for v in review.get('verdicts', []) if v.get('verdict') == 'risk']
    if not risks:
        return []
    if not any(item.get('anchorable') for item in items):
        return risks
    inline_keys = {item.get('verdict_key') for item in items if item.get('anchorable')}
    return [v for v in risks if _verdict_key(v) not in inline_keys]


def _review_with_verdicts(review, verdicts):
    copy = dict(review)
    copy['verdicts'] = list(verdicts)
    return copy


def render_comment(run_id, head_sha, review, diff=None):
    risks = [v for v in review.get('verdicts', []) if v.get('verdict') == 'risk']
    hunks = _hunk_index(diff)
    lines = ['## 🤖 AI 代码评审', '', f'发现 **{len(risks)} 项风险**' if risks else '本次未产生风险结论']
    for index, verdict in enumerate(risks, 1):
        ref = verdict.get('hunk_ref') or {}
        title = _text(verdict.get('issue') or '风险详情')
        location = _text(ref.get('file') or '位置未知')
        hunk = hunks.get((ref.get('file'), ref.get('hunk')))
        span = _line_range(hunk) if hunk else None
        if span:
            location += f' · 第 {span[0]}–{span[1]} 行（新文件）'
        elif ref.get('hunk') is not None:
            location += f' · 第 {int(ref["hunk"])} 个变更块'
        lines += ['', f'### {index}. {title}', '', f'**代码位置：** {location}', '',
                  f'**问题描述：** {_text(verdict.get("reason") or "未提供说明")}']
        if hunk:
            snippet, total = _snippet_lines(hunk)
            if snippet:
                body = '\n'.join(snippet)
                fence = _fence(body)
                lines += ['', '**代码片段：**', '', f'{fence}diff', body, fence]
                if total > len(snippet):
                    lines += ['', f'（片段已截断，共 {total} 行）']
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
        auto_record = db.execute('SELECT state,error,updated_at FROM gitlab_comment_attempts WHERE run_id=?', (run_id,)).fetchone()
        inline_records = {r['verdict_key']: dict(r) for r in db.execute(
            'SELECT verdict_key,state,discussion_id,updated_at FROM gitlab_inline_comments WHERE run_id=?', (run_id,))}
        cleanup_records = [dict(r) for r in db.execute(
            'SELECT prev_run_id,verdict_key,action,state,updated_at FROM gitlab_discussion_cleanup WHERE run_id=?',
            (run_id,))]
    if not row or row['head_sha'] != status.get('head_sha') or row['base_sha'] != status.get('base_sha'):
        return {'available': False}
    try:
        with (registry.run_dir(run_id) / 'review.json').open(encoding='utf-8') as f:
            review = json.load(f)
        if not isinstance(review, dict) or not isinstance(review.get('verdicts'), list):
            return {'available': False}
        diff = None
        try:
            with (registry.run_dir(run_id) / 'diff.json').open(encoding='utf-8') as f:
                loaded = json.load(f)
            if isinstance(loaded, dict) and isinstance(loaded.get('files'), list):
                diff = loaded
        except (OSError, ValueError):
            diff = None
        items = inline_items(review, diff)
        summary_verdicts = _summary_verdicts(review, items)
        risk_count = sum(1 for v in review.get('verdicts', []) if v.get('verdict') == 'risk')
        summary_required = risk_count == 0 or bool(summary_verdicts)
        body = render_comment(run_id, row['head_sha'],
                              _review_with_verdicts(review, summary_verdicts), diff) \
            if summary_required else ''
    except (OSError, ValueError, TypeError, KeyError):
        return {'available': False}
    for item in items:
        rec = inline_records.get(item['verdict_key'])
        item['publication'] = ({'state': rec['state'], 'discussion_id': rec['discussion_id'],
                                'updated_at': rec['updated_at']} if rec else None)
    url = row['project_url'].rstrip('/') + '/-/merge_requests/' + str(row['iid'])
    return {'available': True, 'mr_url': url, 'head_sha': row['head_sha'],
            'stale': bool(row['latest_head'] != row['head_sha'] or row['latest_base'] != row['base_sha']),
            'summary_required': summary_required, 'body': body,
            'digest': _comment_digest(body, items), 'inline': items,
            'carryover': (review.get('stats') or {}).get('carryover') or [],
            'cleanup': cleanup_records,
            'publication': dict(record) if record else None,
            'auto_publication': dict(auto_record) if auto_record else None}


class PublishError(Exception):
    pass


CLEANUP_REPLY_FIXED = "检测到已解决，评论标记已处理"
CLEANUP_REPLY_FALSE_POSITIVE = "复核后判定为误报，评论标记已处理"
SUPERSEDED_BANNER = "⚠️ 已被新版本评审取代"


def _norm_issue(text):
    return " ".join(str(text or "").split()).lower()


def _load_run_review(registry, run_id):
    try:
        with (registry.run_dir(run_id) / "review.json").open(encoding="utf-8") as f:
            review = json.load(f)
        return review if isinstance(review, dict) else None
    except (OSError, ValueError):
        return None


def _cleanup_previous(store, registry, client, run_id, iid):
    """Resolve+reply old inline discussions this round closed.

    For the latest previous run of the same MR, each sent inline
    discussion whose issue the current review rechecked as fixed or
    false_positive gets a reply first, then resolve. Previous summary
    notes get a superseded banner prepended. Best-effort: failures
    are recorded, never raised, so cleanup cannot block publishing.
    Returns counts.
    """
    counts = {"resolved": 0, "failed": 0, "superseded": 0, "skipped": 0}
    try:
        review = _load_run_review(registry, run_id)
        outcomes = {}
        for entry in ((review or {}).get("stats") or {}).get("carryover") or []:
            if isinstance(entry, dict):
                outcomes[((entry.get("file") or ""), _norm_issue(entry.get("issue")))] = \
                    entry.get("outcome")
        if not outcomes:
            return counts
        with store.connect() as db:
            job = db.execute(
                "SELECT id, project_id FROM jobs WHERE run_id=? "
                "ORDER BY id DESC LIMIT 1", (run_id,)).fetchone()
            if not job:
                return counts
            prev_runs = db.execute(
                """SELECT run_id FROM jobs WHERE project_id=? AND iid=?
                   AND run_id IS NOT NULL AND id < ? ORDER BY id DESC LIMIT 5""",
                (job["project_id"], iid, job["id"])).fetchall()
            prev_run_ids = [r["run_id"] for r in prev_runs]
            done = {r["verdict_key"] for r in db.execute(
                "SELECT verdict_key FROM gitlab_discussion_cleanup "
                "WHERE run_id=? AND state='done'", (run_id,))}
            if not prev_run_ids:
                return counts
            placeholders = ",".join("?" * len(prev_run_ids))
            sent = db.execute(
                f"""SELECT run_id, verdict_key, discussion_id FROM gitlab_inline_comments
                    WHERE run_id IN ({placeholders}) AND state='sent'
                    AND discussion_id IS NOT NULL""",
                tuple(prev_run_ids)).fetchall()
            prev_notes = db.execute(
                f"""SELECT run_id, note_id FROM gitlab_comments
                    WHERE run_id IN ({placeholders}) AND state='sent'
                    AND note_id IS NOT NULL""",
                tuple(prev_run_ids)).fetchall()
        for row in sent:
            if row["verdict_key"] in done:
                counts["skipped"] += 1
                continue
            prev_review = _load_run_review(registry, row["run_id"])
            verdict = next(
                (v for v in (prev_review or {}).get("verdicts") or []
                 if v.get("id") == row["verdict_key"]), None)
            if verdict is None:
                counts["skipped"] += 1
                continue
            ref = verdict.get("hunk_ref") or {}
            outcome = outcomes.get(
                ((ref.get("file") or ""), _norm_issue(verdict.get("issue"))))
            if outcome not in ("fixed", "false_positive"):
                counts["skipped"] += 1
                continue
            reply = (CLEANUP_REPLY_FIXED if outcome == "fixed"
                     else CLEANUP_REPLY_FALSE_POSITIVE)
            base = f"/merge_requests/{int(iid)}/discussions/{row['discussion_id']}"
            try:
                client.post(base + "/notes", {"body": reply})
                client.put(base, {"resolved": True})
            except automation.GitLabError:
                counts["failed"] += 1
                with store.connect() as db:
                    db.execute(
                        """INSERT INTO gitlab_discussion_cleanup(run_id,prev_run_id,verdict_key,
                             discussion_id,action,state,updated_at) VALUES(?,?,?,?,?,'failed',?)
                           ON CONFLICT(run_id,verdict_key) DO UPDATE SET state='failed',
                             updated_at=excluded.updated_at""",
                        (run_id, row["run_id"], row["verdict_key"],
                         row["discussion_id"], "resolve_discussion", time.time()))
                continue
            counts["resolved"] += 1
            with store.connect() as db:
                db.execute(
                    """INSERT INTO gitlab_discussion_cleanup(run_id,prev_run_id,verdict_key,
                         discussion_id,action,state,updated_at) VALUES(?,?,?,?,?,'done',?)
                       ON CONFLICT(run_id,verdict_key) DO UPDATE SET state='done',
                         updated_at=excluded.updated_at""",
                    (run_id, row["run_id"], row["verdict_key"],
                     row["discussion_id"], "resolve_discussion", time.time()))
        head_short = str(((review or {}).get("header") or {}).get("snapshot_sha") or "")[:8]
        for note in prev_notes:
            key = f"__summary__:{note['run_id']}"
            if key in done:
                counts["skipped"] += 1
                continue
            try:
                current, _headers = client.get(
                    f"/merge_requests/{int(iid)}/notes/{int(note['note_id'])}")
                body = (current or {}).get("body") or ""
                if body.startswith(SUPERSEDED_BANNER):
                    counts["skipped"] += 1
                    continue
                banner = (f"{SUPERSEDED_BANNER}（新评审快照 `{head_short}`，"
                          f"运行编号 `{run_id}`）。\n\n")
                client.put(f"/merge_requests/{int(iid)}/notes/{int(note['note_id'])}",
                           {"body": banner + body})
            except automation.GitLabError:
                counts["failed"] += 1
                continue
            counts["superseded"] += 1
            with store.connect() as db:
                db.execute(
                    """INSERT INTO gitlab_discussion_cleanup(run_id,prev_run_id,verdict_key,
                         discussion_id,action,state,updated_at) VALUES(?,?,?,?,?,'done',?)
                       ON CONFLICT(run_id,verdict_key) DO UPDATE SET state='done',
                         updated_at=excluded.updated_at""",
                    (run_id, note["run_id"], key, None,
                     "supersede_summary", time.time()))
    except Exception:  # noqa: BLE001 - cleanup must never block publishing
        counts["failed"] += 1
    return counts


def _publish_inline(store, client, run_id, iid, refs, items):
    """Send pending inline discussions one by one; never rolls back.

    Items already sent/sending/unknown are left alone (unknown is not
    auto-retried, same discipline as the summary note). Returns counts.
    """
    counts = {'sent': 0, 'failed': 0, 'unknown': 0, 'already_sent': 0,
              'skipped': sum(1 for i in items if not i['anchorable'])}
    for item in items:
        if not item['anchorable']:
            continue
        state = (item.get('publication') or {}).get('state')
        if state == 'sent':
            counts['already_sent'] += 1
            continue
        if state in ('sending', 'unknown'):
            counts['unknown'] += 1
            continue
        with store.connect() as db:
            db.execute('''INSERT INTO gitlab_inline_comments(run_id,verdict_key,file,line,line_kind,state,updated_at)
                          VALUES(?,?,?,?,?,'sending',?)
                          ON CONFLICT(run_id,verdict_key) DO UPDATE SET file=excluded.file,line=excluded.line,
                            line_kind=excluded.line_kind,state='sending',updated_at=excluded.updated_at''',
                       (run_id, item['verdict_key'], item['file'], item['line'], item['line_kind'], time.time()))
        position = {'base_sha': refs.get('base_sha'), 'start_sha': refs.get('start_sha'),
                    'head_sha': refs.get('head_sha'), 'position_type': 'text',
                    'old_path': item['old_path'], 'new_path': item['new_path']}
        position['new_line' if item['line_kind'] == 'new' else 'old_line'] = item['line']
        try:
            data = client.post('/merge_requests/' + str(int(iid)) + '/discussions',
                               {'body': item['body'], 'position': position})
            discussion_id = data.get('id') if isinstance(data, dict) else None
            if not isinstance(discussion_id, str) or not discussion_id:
                raise automation.GitLabError('GitLab 行内讨论响应无效')
        except automation.GitLabError as exc:
            new_state = 'failed' if exc.permanent else 'unknown'
            counts[new_state] += 1
            with store.connect() as db:
                db.execute('UPDATE gitlab_inline_comments SET state=?,updated_at=? WHERE run_id=? AND verdict_key=?',
                           (new_state, time.time(), run_id, item['verdict_key']))
            continue
        counts['sent'] += 1
        with store.connect() as db:
            db.execute("UPDATE gitlab_inline_comments SET state='sent',discussion_id=?,updated_at=? WHERE run_id=? AND verdict_key=?",
                       (discussion_id, time.time(), run_id, item['verdict_key']))
    return counts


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
    items = result.get('inline') or []
    summary_required = bool(result.get('summary_required', True))
    pending = [i for i in items if i['anchorable']
               and (i.get('publication') or {}).get('state') not in ('sent', 'sending', 'unknown')]
    refs = None
    if pending:
        # Inline anchors are only valid against the reviewed snapshot;
        # refuse everything up front if the MR has moved on.
        try:
            refs = client.detail(row['iid']).get('diff_refs') or {}
        except automation.GitLabError as exc:
            raise PublishError(str(exc)) from None
        if refs.get('head_sha') != result['head_sha'] or not refs.get('base_sha') or not refs.get('start_sha'):
            raise PublishError('MR 最新版本与评审快照不一致，拒绝发送行内评论')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT state,note_id,url FROM gitlab_comments WHERE run_id=?', (run_id,)).fetchone()
        if old and old['state'] in ('sending', 'unknown'):
            raise PublishError('该运行已发送或发送状态未确认，请先检查 GitLab 评论')
        summary_sent = bool(old and old['state'] == 'sent')
        if summary_required and summary_sent and not pending:
            raise PublishError('该运行已发送或发送状态未确认，请先检查 GitLab 评论')
        if not summary_required and not pending and not summary_sent:
            raise PublishError('该运行已发送或发送状态未确认，请先检查 GitLab 评论')
        if summary_required and not summary_sent:
            db.execute('''INSERT INTO gitlab_comments(run_id,state,updated_at) VALUES(?, 'sending', ?)
                          ON CONFLICT(run_id) DO UPDATE SET state='sending',updated_at=excluded.updated_at''', (run_id, time.time()))
    if summary_sent:
        note_id, comment_url = old['note_id'], old['url']
    elif not summary_required:
        note_id, comment_url = None, result['mr_url']
    else:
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
    inline_counts = _publish_inline(store, client, run_id, row['iid'], refs, items) if refs else {
        'sent': 0, 'failed': 0, 'unknown': 0,
        'already_sent': sum(1 for i in items if (i.get('publication') or {}).get('state') == 'sent'),
        'skipped': sum(1 for i in items if not i['anchorable'])}
    cleanup_counts = _cleanup_previous(store, registry, client, run_id, row['iid'])
    return {'state': 'sent', 'note_id': note_id, 'url': comment_url,
            'inline': inline_counts, 'cleanup': cleanup_counts}
