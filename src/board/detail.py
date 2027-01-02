"""`/event?id=` detail page."""
from __future__ import annotations

import html
import re
from pathlib import Path

from .data import _PR_NUMBER, _detail, _pr_state_data, _pr_url, _query, connect_ro
from .events import EVENT_FILTERS
from .fmt import _cny, _http_url, _parse_ts, _relative_time
from .theme import _CSS
from .widgets import (
    _event_badge,
    _event_lnode_stepper_html,
    _sidebar_html,
)


_SOURCE_TYPE_LABELS = {
    "github_issue": "GitHub issue",
    "manual": "手动",
    "self_alarm": "自检告警",
    "followup": "跟进",
}
_FROM_LABELS = dict(EVENT_FILTERS)
_GITHUB_ISSUE_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)$")
_RISK_LABELS = {"auto": "自动", "ask": "需确认"}
_REVIEW_LABELS = {"auto": "自动", "ask": "需人工"}
_APPROVAL_STATUS = {
    "approved": ("已批准", "done"),
    "rejected": ("已驳回", "fail"),
    "pending": ("待批准", "wait"),
    "waiting": ("待批准", "wait"),
}


def _label(mapping: dict, value) -> str:
    raw = str(value or "").strip()
    return mapping.get(raw, raw)


def _detail_section(title: str, body: str) -> str:
    if not body:
        return ""
    return (f'<section class="ev-sec"><h2>{html.escape(title)}</h2>'
            f'<div class="ev-sec-body">{body}</div></section>')


def _short_clock(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    ts = _parse_ts(text)
    if ts is None:
        return text
    return ts.astimezone().strftime("%m-%d %H:%M")


def _time_range_text(start_raw, end_raw) -> str:
    """Compact `12-27 23:55 → 23:59`; falls back to whichever side exists."""
    start, end = _parse_ts(start_raw), _parse_ts(end_raw)
    if start is None and end is None:
        return ""
    if start is None:
        return end.astimezone().strftime("%m-%d %H:%M")
    local_start = start.astimezone()
    if end is None:
        return local_start.strftime("%m-%d %H:%M")
    local_end = end.astimezone()
    if local_start.date() == local_end.date():
        return f"{local_start:%m-%d %H:%M} → {local_end:%H:%M}"
    return f"{local_start:%m-%d %H:%M} → {local_end:%m-%d %H:%M}"


def _files_html(files) -> str:
    """Group changed files by directory prefix, one prefix then its files."""
    groups: dict[str, list[str]] = {}
    order: list[str] = []
    for item in files:
        text = str(item).strip()
        if not text:
            continue
        dirpart, sep, name = text.rpartition("/")
        prefix = f"{dirpart}/" if sep else "./"
        filename = name if sep else text
        if prefix not in groups:
            groups[prefix] = []
            order.append(prefix)
        groups[prefix].append(filename)
    parts = []
    for prefix in order:
        names = "".join(
            f'<div class="file-name">{html.escape(name)}</div>'
            for name in groups[prefix]
        )
        parts.append(
            '<div class="file-group">'
            f'<div class="file-dir">{html.escape(prefix)}</div>'
            f'{names}</div>'
        )
    return f'<div class="file-groups">{"".join(parts)}</div>'


def _delivery_time(raw) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    ts = _parse_ts(text)
    if ts is None:
        return text
    return ts.astimezone().strftime("%m-%d %H:%M")


def _duration_text(start_raw, end_raw) -> str:
    start = _parse_ts(start_raw)
    end = _parse_ts(end_raw)
    if start is None or end is None:
        return ""
    seconds = max(0.0, (end - start).total_seconds())
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    if seconds < 3600:
        return f"{seconds / 60:.1f} 分钟"
    return f"{seconds / 3600:.1f} 小时"


def _tokens_text(raw) -> str:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return str(raw or "").strip()
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return str(n)


_DIFF_PLUS = re.compile(r"\+\s*(\d[\d,]*)")
_DIFF_MINUS = re.compile(r"-\s*(\d[\d,]*)")


def _diff_counts(raw) -> tuple[int, int] | None:
    text = str(raw or "").strip()
    if not text:
        return None
    plus = _DIFF_PLUS.search(text)
    minus = _DIFF_MINUS.search(text)
    if not plus and not minus:
        return None
    added = int(plus.group(1).replace(",", "")) if plus else 0
    removed = int(minus.group(1).replace(",", "")) if minus else 0
    return added, removed


def _diff_bar_html(raw) -> str:
    counts = _diff_counts(raw)
    if counts is None:
        return html.escape(str(raw))
    added, removed = counts
    total = added + removed
    segments = []
    if total > 0 and added > 0:
        segments.append(
            f'<span class="diff-seg add" '
            f'style="width:{added * 100.0 / total:.2f}%"></span>')
    if total > 0 and removed > 0:
        segments.append(
            f'<span class="diff-seg del" '
            f'style="width:{removed * 100.0 / total:.2f}%"></span>')
    label = f"+{added}/-{removed}"
    return (
        '<div class="diff-wrap">'
        f'<div class="diff-bar" role="img" aria-label="改动 {label}">'
        f'{"".join(segments)}</div>'
        '<span class="diff-counts">'
        f'<span class="diff-add">+{added}</span>'
        f'<span class="diff-del">-{removed}</span></span>'
        '</div>'
    )


def _details_html(summary: str, body_html: str, inline: bool = False) -> str:
    cls = "fold fold-inline" if inline else "fold"
    return (
        f'<details class="{cls}">'
        f'<summary>{html.escape(summary)}</summary>'
        f'<div class="fold-body">{body_html}</div>'
        '</details>'
    )


def _delivery_line_html(row) -> str:
    body = str(row["body"] or "")
    flat = " ".join(body.split())
    if len(flat) > 200:
        flat = flat[:200] + "…"
    when = _delivery_time(row["sent_at"] or row["created_at"])
    status = str(row["status"] or "").strip()
    return (
        '<div class="delivery-line">'
        f'<span class="dtime">{html.escape(when)}</span>'
        f'<span class="dstatus">{html.escape(status)}</span>'
        f'<span class="dtext" title="{html.escape(flat, quote=True)}">'
        f'{html.escape(flat)}</span></div>'
    )


def _event_detail_html(conn, event_id: int,
                       from_st: str | None = None) -> str | None:
    rows = _query(conn, "SELECT * FROM events WHERE id = ?", (event_id,))
    if not rows:
        return None
    row = rows[0]
    payload = _detail(row["payload"])
    approvals = _query(
        conn,
        "SELECT id, action, status, detail, decided_at, executed_at "
        "FROM approvals WHERE event_id = ? ORDER BY id DESC",
        (event_id,),
    )
    appr_pairs = [(str(a["status"]), _detail(a["detail"])) for a in approvals]
    pr_states, _fetched_at = _pr_state_data(conn)
    badge_text, badge_cls = _event_badge(str(row["status"]), appr_pairs, pr_states)
    latest = approvals[0] if approvals else None
    adetail = _detail(latest["detail"]) if latest is not None else {}

    pr_url = None
    for a in approvals:
        pr_url = _pr_url(_detail(a["detail"]))
        if pr_url:
            break

    number = payload.get("number")
    title = str(payload.get("title") or "").strip() or str(row["source_id"])
    heading = f"#{number} {title}" if number is not None else title
    pr_link = ""
    if pr_url:
        match = _PR_NUMBER.search(pr_url)
        label = f"PR #{match.group(1)}" if match else "PR"
        safe = html.escape(pr_url, quote=True)
        pr_link = (f'<a class="ev-pr" href="{safe}" title="{safe}" '
                   f'rel="noopener">{html.escape(label)}</a>')
    updated_ts = _parse_ts(row["updated_at"])
    if updated_ts is not None:
        safe_raw = html.escape(str(row["updated_at"]), quote=True)
        rel_html = (
            f'<time class="when" datetime="{safe_raw}" data-rel '
            f'title="{html.escape(_short_clock(row["updated_at"]), quote=True)}">'
            f'{html.escape(_relative_time(updated_ts))}</time>')
    else:
        rel_html = ""
    if from_st not in _FROM_LABELS:
        from_st = None
    if from_st is not None:
        crumb_link = (
            f'<a href="/events?st={html.escape(from_st, quote=True)}">'
            f'活动 · {html.escape(_FROM_LABELS[from_st])}</a>')
    else:
        crumb_link = '<a href="/events">活动</a>'
    crumb_html = (
        f'<nav class="crumb">{crumb_link} / #{int(event_id)}</nav>')
    head_meta = (
        f'<span class="badge ev-badge {badge_cls}">{html.escape(badge_text)}</span>'
        f'{pr_link}'
        '<a class="chip-link" href="/prs">PR 列表</a>'
        f'{rel_html}'
    )
    head_card = (
        '<section class="card span-12" id="ev-head">'
        '<div class="card-head ev-head-row">'
        f'<h2 class="ev-title">{html.escape(heading)}</h2>'
        f'<div class="ev-meta">{head_meta}</div>'
        '</div>'
        '</section>'
    )

    phase_key = None
    if conn is not None:
        import worker
        try:
            phases = worker.read_phases(conn)
        except Exception:  # noqa: BLE001 - a bad phase row must not blank detail
            phases = []
        for phase in phases:
            if int(phase["event_id"]) == int(event_id):
                phase_key = str(phase["phase"])
                break
    status = str(row["status"])
    all_done = False
    if phase_key == "done" or (phase_key is None and status == "done"):
        all_done = True
        current_key = None
    elif phase_key is not None:
        current_key = phase_key
    elif status == "failed":
        current_key = "done"
    elif status == "running":
        current_key = "claim"
    else:
        current_key = None
    stepper = _event_lnode_stepper_html(current_key, all_done=all_done)
    journey_card = (
        '<section class="card span-12" id="ev-journey">'
        '<div class="card-head"><h2>旅程</h2></div>'
        f'<div class="journey-track" role="group" aria-label="事件 #{event_id} 历程">'
        f'{stepper}</div>'
        '</section>'
    )

    stats = []
    if row["cost_usd"] is not None:
        usd = float(row["cost_usd"])
        stats.append(
            '<div class="ev-stat"><div class="k">花费</div>'
            f'<div class="v">{html.escape(_cny(usd))}</div></div>'
        )
    if row["api_calls"] is not None:
        stats.append(
            '<div class="ev-stat"><div class="k">调用</div>'
            f'<div class="v">{int(row["api_calls"])}</div></div>'
        )
    if row["total_tokens"] is not None:
        stats.append(
            '<div class="ev-stat"><div class="k">Tokens</div>'
            f'<div class="v">{html.escape(_tokens_text(row["total_tokens"]))}'
            '</div></div>'
        )
    duration = _duration_text(row["created_at"], row["updated_at"])
    if duration:
        stats.append(
            '<div class="ev-stat"><div class="k">耗时</div>'
            f'<div class="v">{html.escape(duration)}</div></div>'
        )
    stats_html = f'<div class="ev-stats">{"".join(stats)}</div>' if stats else ""

    source_type = str(row["source_type"] or "").strip()
    source_id = str(row["source_id"] or "").strip()
    issue_match = (_GITHUB_ISSUE_RE.match(source_id)
                   if source_type == "github_issue" else None)
    if issue_match:
        owner_repo, issue_no = issue_match.groups()
        issue_href = f"https://github.com/{owner_repo}/issues/{issue_no}"
        source_html = (
            '<span class="code-chip">github_issue</span> '
            f'<a class="pr" href="{html.escape(issue_href, quote=True)}" '
            f'target="_blank" rel="noopener">{html.escape(source_id)}</a>')
    else:
        source_text = " ".join(part for part in (source_type, source_id) if part)
        source_html = html.escape(source_text)
    worker_text = str(row["worker_id"] or "").strip() or "无"
    created_text = _short_clock(row["created_at"])
    updated_text = _short_clock(row["updated_at"])
    meta_rows = [
        ('事件', f'<span class="ev-id">#{row["id"]}</span>'),
        ('来源', source_html),
        ('worker', html.escape(worker_text)),
        ('尝试次数', str(int(row["attempts"] or 0))),
        ('创建', html.escape(created_text)),
        ('更新', html.escape(updated_text)),
    ]
    meta_rows_html = "".join(
        f'<div class="ev-kv-row"><span class="k">{html.escape(k)}</span>'
        f'<span class="v">{v}</span></div>'
        for k, v in meta_rows
    )
    meta_card = (
        '<section class="card span-5" id="ev-meta">'
        '<div class="card-head"><h2>元数据</h2></div>'
        f'<div class="ev-kv-rows">{meta_rows_html}</div>'
        f'{stats_html}'
        '</section>'
    )

    judge_bits = []
    if latest is not None:
        risk = str(adetail.get("risk") or "").strip()
        risk_reason = str(adetail.get("risk_reason") or "").strip()
        if risk or risk_reason:
            risk_text = _RISK_LABELS.get(risk, risk)
            label = f"风险 {risk_text}".strip()
            title_attr = (f' title="{html.escape(risk_reason, quote=True)}"'
                          if risk_reason else "")
            judge_bits.append(
                f'<span class="ev-kv"{title_attr}>{html.escape(label)}</span>')
        reviewer = adetail.get("reviewer")
        review_decision = ""
        review_reason = ""
        if isinstance(reviewer, dict):
            review_decision = str(reviewer.get("decision") or "").strip()
            review_reason = str(reviewer.get("reason") or "").strip()
        elif reviewer is not None:
            review_decision = str(reviewer).strip()
        if review_decision or review_reason:
            review_text = _REVIEW_LABELS.get(review_decision, review_decision)
            label = f"复核 {review_text}".strip()
            title_attr = (f' title="{html.escape(review_reason, quote=True)}"'
                          if review_reason else "")
            review_html = (
                f'<span class="ev-kv"{title_attr}>{html.escape(label)}</span>')
            if review_reason:
                review_html += _details_html(
                    "查看理由",
                    f"<p>{html.escape(review_reason)}</p>",
                    inline=True,
                )
            judge_bits.append(review_html)
        checks = adetail.get("checks")
        checks_text = str(checks).strip() if checks is not None else ""
        if checks_text:
            judge_bits.append(
                f'<span class="ev-kv">自检 {html.escape(checks_text)}</span>')
    conclusion_html = ""
    if judge_bits:
        conclusion_html = (
            '<div class="ev-judge">'
            + '<span class="ev-sep">·</span>'.join(judge_bits)
            + '</div>')

    summary = adetail.get("summary")
    summary_text = str(summary or "").strip()
    summary_html = ""
    if summary_text:
        first_line = next(
            (line.strip() for line in summary_text.splitlines() if line.strip()),
            summary_text,
        )
        summary_html = _details_html(
            first_line,
            f'<pre class="dump">{html.escape(str(summary))}</pre>',
        )

    change_parts = []
    diff_raw = adetail.get("diff")
    if str(diff_raw or "").strip():
        change_parts.append(_diff_bar_html(diff_raw))
    files = adetail.get("files")
    if isinstance(files, (list, tuple)) and files:
        change_parts.append(_files_html(files))
    elif files:
        change_parts.append(
            f'<div class="file-line">{html.escape(str(files))}</div>')
    change_meta_rows = []
    commit = adetail.get("commit")
    if commit:
        change_meta_rows.append(
            '<dt>提交</dt>'
            f'<dd><code class="change-code">{html.escape(str(commit))}</code></dd>')
    branch = adetail.get("branch")
    if branch:
        safe_branch = html.escape(str(branch), quote=True)
        change_meta_rows.append(
            '<dt>分支</dt>'
            f'<dd class="change-branch" title="{safe_branch}">'
            f'{html.escape(str(branch))}</dd>')
    if change_meta_rows:
        change_parts.append(
            f'<dl class="change-dl">{"".join(change_meta_rows)}</dl>')
    change_html = "".join(change_parts)

    error = str(row["error"] or "").strip()
    error_html = (f'<pre class="dump">{html.escape(str(row["error"]))}</pre>'
                  if error else "")

    result_parts = []
    if conclusion_html:
        result_parts.append(
            '<div class="ev-block"><h3>结论</h3>'
            f'{conclusion_html}</div>')
    if summary_html:
        result_parts.append(
            '<div class="ev-block"><h3>摘要</h3>'
            f'{summary_html}</div>')
    if change_html:
        result_parts.append(
            '<div class="ev-block"><h3>改动</h3>'
            f'{change_html}</div>')
    if error_html:
        result_parts.append(
            '<div class="ev-block"><h3>错误</h3>'
            f'{error_html}</div>')
    result_body = "".join(result_parts) or '<p class="empty">无记录</p>'
    result_card = (
        '<section class="card span-7" id="ev-result">'
        '<div class="card-head"><h2>结论 / 摘要 / 改动</h2></div>'
        f'<div class="body">{result_body}</div>'
        '</section>'
    )

    approvals_html = ""
    if approvals:
        approval_rows = []
        for a in approvals:
            when = _short_clock(a["decided_at"] or a["executed_at"])
            raw_status = str(a["status"] or "").strip()
            status_text, status_cls = _APPROVAL_STATUS.get(
                raw_status, (raw_status, "run"))
            approval_rows.append(
                '<div class="ev-approval-row">'
                f'<span class="ev-id">#{html.escape(str(a["id"]))}</span>'
                f'<span>{html.escape(str(a["action"] or ""))}</span>'
                f'<span class="badge {status_cls}">'
                f'{html.escape(status_text)}</span>'
                f'<span class="when">{html.escape(when)}</span>'
                '</div>')
        approvals_html = "".join(approval_rows)
    else:
        approvals_html = '<p class="empty">无</p>'

    deliveries = _query(
        conn,
        "SELECT body, status, created_at, sent_at FROM deliveries "
        "WHERE event_id = ? ORDER BY id DESC LIMIT 5",
        (event_id,),
    )
    delivery_lines = [_delivery_line_html(d) for d in deliveries]
    if delivery_lines:
        delivery_body = "".join(delivery_lines[:3])
        if len(delivery_lines) > 3:
            rest = "".join(delivery_lines[3:])
            delivery_body += _details_html(
                f"其余 {len(delivery_lines) - 3} 条投递", rest)
        delivery_html = delivery_body
    else:
        delivery_html = '<p class="empty">未投递</p>'
    flow_card = (
        '<section class="card span-12" id="ev-flow">'
        '<div class="card-head">'
        '<h2>审批 / 投递</h2>'
        '<div class="card-chips">'
        '<a class="chip-link" href="/approvals">全部审批</a>'
        '<a class="chip-link" href="/outbox?st=all">发件箱</a>'
        '</div></div>'
        '<div class="body">'
        '<div class="ev-block"><h3>审批</h3>'
        f'{approvals_html}</div>'
        '<div class="ev-block"><h3>投递</h3>'
        f'{delivery_html}</div>'
        '</div></section>'
    )

    raw_payload = str(row["payload"] or "")
    payload_pre = f'<pre class="dump">{html.escape(raw_payload)}</pre>'
    payload_card = (
        '<section class="card span-12" id="ev-payload">'
        '<div class="card-head"><h2>原始数据</h2></div>'
        f'{_details_html("原始 payload", payload_pre)}'
        '</section>'
    )

    sidebar = _sidebar_html("events", conn)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · 事件 #{row['id']}</title>
<style>{_CSS}</style>
</head>
<body>
<div class="shell">
{sidebar}
<main class="bento">
{crumb_html}
{head_card}
{journey_card}
{result_card}
{meta_card}
{flow_card}
{payload_card}
</main>
</div>
</body>
</html>
"""


def render_event_page(db_path: Path | str, event_id: int,
                      from_st: str | None = None) -> str | None:
    path = Path(db_path)
    conn = connect_ro(path)
    try:
        return _event_detail_html(conn, event_id, from_st)
    finally:
        if conn is not None:
            conn.close()
