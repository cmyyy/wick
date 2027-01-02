"""`/prs` page."""
from __future__ import annotations

import html
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .data import _pr_inventory, _pr_state_data, connect_ro
from .fmt import _HTTP_URL
from .widgets import _subpage_html

_SCOPE_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(.*)$")


def _split_scope(title: str) -> tuple[str, str]:
    """Leading `[board]` / `[agent]` becomes a chip; brackets are dropped."""
    match = _SCOPE_RE.match(title)
    if not match:
        return "", title.strip()
    return match.group(1).strip(), match.group(2).strip()


def _prs_page_html(conn: sqlite3.Connection | None) -> str:
    pr_states, _fetched_at = _pr_state_data(conn)
    repo, known, decided_at = _pr_inventory(conn)

    def _url_for(number: int, info: dict) -> str | None:
        url = info.get("url")
        if not url and repo:
            url = f"https://github.com/{repo}/pull/{number}"
        return str(url) if url and _HTTP_URL.match(str(url)) else None

    def _scope_html(scope: str) -> str:
        return (f'<span class="pr-scope">{html.escape(scope)}</span>'
                if scope else '<span class="pr-scope"></span>')

    def _row(number: int, info: dict, scope: str, title: str,
             badge_html: str) -> str:
        url = _url_for(number, info)
        safe_title = html.escape(title or "（无标题）", quote=True)
        title_html = html.escape(title or "（无标题）")
        if url:
            safe_url = html.escape(url, quote=True)
            num_html = (
                f'<a class="pr-num" href="{safe_url}" target="_blank" '
                f'rel="noopener">PR #{number}</a>')
            title_link = (
                f'<a class="pr-title" href="{safe_url}" target="_blank" '
                f'rel="noopener" title="{safe_title}">{title_html}</a>')
        else:
            num_html = f'<span class="pr-num">PR #{number}</span>'
            title_link = (
                f'<span class="pr-title" title="{safe_title}">'
                f'{title_html}</span>')
        event_id = info.get("event_id")
        event_html = (
            f'<a class="pr" href="/event?id={event_id}">事件</a>'
            if event_id is not None else "")
        return (
            f'<div class="pr-row">{num_html}{_scope_html(scope)}'
            f'<span class="pr-main">{title_link}{event_html}</span>'
            f'{badge_html}</div>'
        )

    open_nums = sorted(
        (int(n) for n, s in pr_states.items() if s == "open" and n.isdigit()),
        reverse=True,
    )
    if open_nums:
        rows = []
        for number in open_nums:
            info = known.get(number, {})
            issue_number = info.get("number")
            scope, title = _split_scope(info.get("title") or "")
            title = title or "（无标题）"
            if issue_number is not None:
                title = f"issue #{issue_number} {title}"
            rows.append(_row(number, info, scope, title,
                             '<span class="badge wait">待你合</span>'))
        open_body = "\n".join(rows)
    else:
        open_body = '<p class="empty">无待合 PR</p>'

    recent_nums = [int(n) for n, s in pr_states.items()
                   if s in ("merged", "closed") and n.isdigit()]
    recent_nums.sort(
        key=lambda n: (decided_at.get(n) or datetime.min.replace(tzinfo=timezone.utc), n),
        reverse=True,
    )
    recent_nums = recent_nums[:20]
    if recent_nums:
        rows = []
        for number in recent_nums:
            info = known.get(number, {})
            state = pr_states.get(str(number))
            raw_title = info.get("title") or "（无标题）"
            scope, title = _split_scope(raw_title)
            if state == "merged":
                badge_html = '<span class="badge merged">已合并</span>'
            else:
                badge_html = '<span class="badge closed">已关闭</span>'
            rows.append(_row(number, info, scope, title or "（无标题）",
                             badge_html))
        recent_body = "\n".join(rows) + '<p class="pr-note">显示最近 20 条</p>'
    else:
        recent_body = '<p class="empty">无记录</p>'

    body = (
        '<section class="card span-12" id="prs-open">'
        '<div class="card-head"><h2>待你合</h2></div>'
        f'<div class="body">{open_body}</div>'
        '</section>'
        '<section class="card span-12" id="prs-recent">'
        '<div class="card-head"><h2>最近合并 / 关闭</h2></div>'
        f'<div class="body">{recent_body}</div>'
        '</section>'
    )
    return _subpage_html("PR", body, active="prs", conn=conn)


def render_prs_page(db_path: Path | str) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _prs_page_html(conn)
    finally:
        if conn is not None:
            conn.close()
