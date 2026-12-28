"""`/event?id=` detail page."""
from __future__ import annotations

import html
import re
from pathlib import Path

from .data import _PR_NUMBER, _detail, _pr_state_data, _pr_url, _query, connect_ro
from .fmt import _cny, _http_url, _parse_ts
from .theme import _CSS
from .widgets import _event_badge, _topbar_html


_SOURCE_TYPE_LABELS = {
    "github_issue": "GitHub issue",
    "manual": "手动",
    "self_alarm": "自检告警",
    "followup": "跟进",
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


def _event_detail_html(conn: sqlite3.Connection | None, event_id: int) -> str | None:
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
    time_range = _time_range_text(row["created_at"], row["updated_at"])
    meta_items = [
        f'<span class="badge ev-badge {badge_cls}">{html.escape(badge_text)}</span>',
        pr_link,
        f'<span class="ev-id"><span class="ev-run">run</span> #{row["id"]}</span>',
        (f'<span class="ev-range">{html.escape(time_range)}</span>'
         if time_range else ""),
        f'<span class="ev-attempts">尝试 {int(row["attempts"] or 0)}</span>',
    ]
    head = (
        '<div class="ev-head">'
        f'<h1>{html.escape(heading)}</h1>'
        f'<div class="ev-meta">{"".join(meta_items)}</div>'
        '</div>'
    )

    stats = []
    if row["cost_usd"] is not None:
        usd = float(row["cost_usd"])
        stats.append(
            '<div class="ev-stat"><div class="k">花费</div>'
            f'<div class="v">{html.escape(_cny(usd))}</div>'
            f'<div class="u">≈ ${usd:.2f}</div></div>'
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

    judge_bits = []
    if latest is not None:
        risk = str(adetail.get("risk") or "").strip()
        risk_reason = str(adetail.get("risk_reason") or "").strip()
        if risk or risk_reason:
            label = f"判定 {risk}".strip()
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
            label = f"复核 {review_decision}".strip()
            title_attr = (f' title="{html.escape(review_reason, quote=True)}"'
                          if review_reason else "")
            review_html = (
                f'<span class="ev-kv"{title_attr}>{html.escape(label)}</span>')
            if review_reason:
                review_html += _details_html(
                    "复核理由",
                    f"<p>{html.escape(review_reason)}</p>",
                    inline=True,
                )
            judge_bits.append(review_html)
        checks = adetail.get("checks")
        checks_text = str(checks).strip() if checks is not None else ""
        if checks_text:
            judge_bits.append(
                f'<span class="ev-kv">自检 {html.escape(checks_text)}</span>')
    approval_body = ""
    if judge_bits:
        approval_parts = (
            '<div class="ev-judge">'
            + '<span class="ev-sep">·</span>'.join(judge_bits)
            + '</div>')
        approval_body = _detail_section("结论", approval_parts)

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
    meta_rows = []
    commit = adetail.get("commit")
    if commit:
        meta_rows.append(
            '<dt>提交</dt>'
            f'<dd><code class="change-code">{html.escape(str(commit))}</code></dd>')
    branch = adetail.get("branch")
    if branch:
        safe_branch = html.escape(str(branch), quote=True)
        meta_rows.append(
            '<dt>分支</dt>'
            f'<dd class="change-branch" title="{safe_branch}">'
            f'{html.escape(str(branch))}</dd>')
    if meta_rows:
        change_parts.append(
            f'<dl class="change-dl">{"".join(meta_rows)}</dl>')
    change_section = _detail_section("改动", "".join(change_parts))

    summary = adetail.get("summary")
    summary_text = str(summary or "").strip()
    summary_section = ""
    if summary_text:
        first_line = next(
            (line.strip() for line in summary_text.splitlines() if line.strip()),
            summary_text,
        )
        summary_section = _detail_section(
            "摘要",
            _details_html(
                first_line,
                f'<pre class="dump">{html.escape(str(summary))}</pre>',
            ),
        )

    deliveries = _query(
        conn,
        "SELECT body, status, created_at, sent_at FROM deliveries "
        "WHERE event_id = ? ORDER BY id DESC LIMIT 5",
        (event_id,),
    )
    delivery_lines = [_delivery_line_html(d) for d in deliveries]
    delivery_section = ""
    if delivery_lines:
        delivery_body = "".join(delivery_lines[:3])
        if len(delivery_lines) > 3:
            rest = "".join(delivery_lines[3:])
            delivery_body += _details_html(
                f"其余 {len(delivery_lines) - 3} 条投递", rest)
        delivery_section = _detail_section("投递", delivery_body)

    error = str(row["error"] or "").strip()
    error_section = _detail_section(
        "错误",
        f'<pre class="dump">{html.escape(str(row["error"]))}</pre>'
        if error else "",
    )

    sections = "\n".join(x for x in (
        approval_body, change_section, summary_section, delivery_section,
        error_section,
    ) if x)

    topbar = _topbar_html("events", conn)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · 事件 #{row['id']}</title>
<style>{_CSS}</style>
</head>
<body>
{topbar}
<main class="ev-main">
{head}
{stats_html}
<div class="ev-sections">
{sections}
</div>
</main>
</body>
</html>
"""


def render_event_page(db_path: Path | str, event_id: int) -> str | None:
    path = Path(db_path)
    conn = connect_ro(path)
    try:
        return _event_detail_html(conn, event_id)
    finally:
        if conn is not None:
            conn.close()
