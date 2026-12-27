"""`/prs` page."""
from __future__ import annotations

import html
from datetime import datetime, timezone
from pathlib import Path

from .data import PR_STATES_STALE, _pr_inventory, _pr_state_data, connect_ro
from .fmt import _HTTP_URL, _relative_time
from .widgets import _subpage_html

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
            title = info.get("title") or ""
            what = f"#{issue_number} {title}".strip() if issue_number is not None else title
            what = what or "（无标题）"
            text = f"PR #{number} · {what} · 待你合"
            inner = f'<span class="row-main">{html.escape(text)}</span>'
            url = _url_for(number, info)
            if url:
                rows.append(
                    f'<a class="list-row" href="{html.escape(url, quote=True)}" '
                    f'target="_blank" rel="noopener">{inner}</a>')
            else:
                rows.append(f'<div class="list-row">{inner}</div>')
        open_body = "\n".join(rows)
    elif pr_states:
        open_body = '<p class="empty">没有 —— PR 都合了</p>'
    else:
        open_body = '<p class="empty">还没有 PR 状态（等下次 poll）</p>'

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
            label = "已合并" if pr_states.get(str(number)) == "merged" else "已关闭"
            title = info.get("title") or "（无标题）"
            text = f"PR #{number} · {label} · {title}"
            inner = f'<span class="row-main">{html.escape(text)}</span>'
            url = _url_for(number, info)
            if url:
                rows.append(
                    f'<a class="list-row" href="{html.escape(url, quote=True)}" '
                    f'target="_blank" rel="noopener">{inner}</a>')
            else:
                rows.append(f'<div class="list-row">{inner}</div>')
        recent_body = "\n".join(rows)
    else:
        recent_body = '<p class="empty">（暂无合并 / 关闭）</p>'

    body = (
        '<div class="stack">'
        '<section class="panel"><h2>开着的（待你合）</h2>'
        f'<div class="body">{open_body}</div></section>'
        '<section class="panel"><h2>最近合并 / 关闭</h2>'
        f'<div class="body">{recent_body}</div></section>'
        '</div>'
    )
    return _subpage_html("PR", body, head_right)


def render_prs_page(db_path: Path | str) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _prs_page_html(conn)
    finally:
        if conn is not None:
            conn.close()
