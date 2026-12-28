"""`/prs` page."""
from __future__ import annotations

import html
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .data import PR_STATES_STALE, _pr_inventory, _pr_state_data, connect_ro
from .fmt import _HTTP_URL, _relative_time
from .widgets import _subpage_html

_SCOPE_RE = re.compile(r"^\s*\[([^\]]+)\]\s*(.*)$")


def _split_scope(title: str) -> tuple[str, str]:
    """Leading `[board]` / `[agent]` becomes a chip; brackets are dropped."""
    match = _SCOPE_RE.match(title)
    if not match:
        return "", title.strip()
    return match.group(1).strip(), match.group(2).strip()


def _prs_page_html(conn: sqlite3.Connection | None) -> str:
    pr_states, fetched_at = _pr_state_data(conn)
    repo, known, decided_at = _pr_inventory(conn)

    if fetched_at is not None:
        age = _relative_time(fetched_at)
        stale = (datetime.now(timezone.utc) - fetched_at).total_seconds() > \
            PR_STATES_STALE.total_seconds()
        if stale:
            age += " · 可能已旧"
        head_right = f"PR 状态更新于 {html.escape(age)}"
    else:
        head_right = "PR 状态更新于 未知"

    def _url_for(number: int, info: dict) -> str | None:
        url = info.get("url")
        if not url and repo:
            url = f"https://github.com/{repo}/pull/{number}"
        return str(url) if url and _HTTP_URL.match(str(url)) else None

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
            head = f"PR #{number} · issue #{issue_number}" \
                if issue_number is not None else f"PR #{number}"
            parts = [html.escape(head)]
            if scope:
                parts.append(f'<span class="pr-scope">{html.escape(scope)}</span>')
            parts.append(html.escape(title))
            text = " ".join(parts) + " · 待你合"
            inner = f'<span class="row-main">{text}</span>'
            url = _url_for(number, info)
            if url:
                rows.append(
                    f'<a class="list-row" href="{html.escape(url, quote=True)}" '
                    f'target="_blank" rel="noopener">{inner}</a>')
            else:
                rows.append(f'<div class="list-row">{inner}</div>')
        open_body = (
            '<section class="panel"><h2>开着的（待你合）</h2>'
            f'<div class="body">{"".join(rows)}</div></section>'
        )
    else:
        open_body = '<p class="prs-empty">✓ 没有待合的 PR</p>'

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
            parts = [
                f'<span class="pr-num">PR #{number}</span>',
                f'<span class="pr-scope">{html.escape(scope)}</span>' if scope
                else '<span class="pr-scope"></span>',
            ]
            parts.append(
                f'<span class="pr-title" title="{html.escape(title, quote=True)}">'
                f'{html.escape(title or "（无标题）")}</span>')
            if state == "merged":
                parts.append('<span class="badge merged">已合并</span>')
            elif state == "closed":
                parts.append('<span class="badge closed">已关闭</span>')
            when = info.get("when")
            date_text = f"{when.astimezone():%m-%d}" if when is not None else "—"
            parts.append(f'<span class="pr-date">{date_text}</span>')
            inner = "".join(parts)
            url = _url_for(number, info)
            if url:
                rows.append(
                    f'<a class="pr-row" href="{html.escape(url, quote=True)}" '
                    f'target="_blank" rel="noopener">{inner}</a>')
            else:
                rows.append(f'<div class="pr-row">{inner}</div>')
        recent_body = "\n".join(rows) + '<p class="pr-note">显示最近 20 条</p>'
    else:
        recent_body = '<p class="empty">（暂无合并 / 关闭）</p>'

    body = (
        '<div class="stack">'
        f'{open_body}'
        '<section class="panel"><h2>最近合并 / 关闭</h2>'
        f'<div class="body">{recent_body}</div></section>'
        '</div>'
    )
    return _subpage_html("PR", body, head_right, active="prs", conn=conn,
                         main_class="prs-main")


def render_prs_page(db_path: Path | str) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _prs_page_html(conn)
    finally:
        if conn is not None:
            conn.close()
