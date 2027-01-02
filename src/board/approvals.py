"""`/approvals` page."""
from __future__ import annotations

import html
import sqlite3
from pathlib import Path

from .data import _detail, _query, connect_ro
from .fmt import _parse_ts, _short_local
from .widgets import _decision_bar_html, _subpage_html

def _approvals_page_html(conn: sqlite3.Connection | None) -> str:
    waiting = _query(
        conn,
        "SELECT id, action, detail FROM approvals WHERE status='waiting' ORDER BY id",
    )
    if waiting:
        rows = []
        for row in waiting:
            detail = _detail(row["detail"])
            title = str(detail.get("title") or detail.get("pr_title") or "（无标题）")
            aid = row["id"]
            rows.append(
                '<div class="list-row">'
                f'<div class="row-main">#{html.escape(str(aid))} · '
                f'{html.escape(str(row["action"]))} · {html.escape(title)}</div>'
                '<div class="need-hint">批准：'
                f'<code>python src/cli.py approve {html.escape(str(aid))}</code>'
                '</div></div>'
            )
        waiting_body = "\n".join(rows)
        waiting_section = (
            '<section class="card span-12" id="approval-waiting">'
            '<div class="card-head"><h2>待批准</h2></div>'
            f'<div class="body">{waiting_body}</div></section>'
        )
    else:
        waiting_section = (
            '<section class="card span-12" id="approval-waiting">'
            '<div class="card-head"><h2>待批准</h2>'
            '<span class="card-meta">暂无待批准</span></div></section>'
        )

    recent = _query(
        conn,
        "SELECT id, event_id, status, detail, decided_at FROM approvals "
        "WHERE status IN ('approved','rejected') AND decided_at IS NOT NULL "
        "ORDER BY decided_at DESC, id DESC LIMIT 30",
    )
    if recent:
        rows = []
        for row in recent:
            detail = _detail(row["detail"])
            if detail.get("auto_approved_because"):
                label, state_cls = "自动", "auto"
            elif str(row["status"]) == "approved":
                label, state_cls = "已批", "approved"
            else:
                label, state_cls = "已拒", "rejected"
            title = str(detail.get("title") or detail.get("pr_title") or "（无标题）")
            ts = _parse_ts(row["decided_at"])
            when = _short_local(ts) if ts is not None else str(row["decided_at"] or "")
            inner = (
                f'<span class="appr-id">#{html.escape(str(row["id"]))}</span>'
                f'<span class="appr-state {state_cls}">{label}</span>'
                f'<span class="appr-title" title="{html.escape(title, quote=True)}">'
                f'{html.escape(title)}</span>'
                f'<span class="appr-when">{html.escape(when)}</span>'
            )
            if row["event_id"] is not None:
                rows.append(
                    f'<a class="appr-row" href="/event?id={row["event_id"]}">{inner}</a>')
            else:
                rows.append(f'<div class="appr-row">{inner}</div>')
        recent_body = "\n".join(rows)
    else:
        recent_body = '<p class="empty">无记录</p>'

    body = (
        '<section class="card span-12" id="approval-share">'
        '<div class="card-head"><h2>近 30 天决定占比</h2></div>'
        f'<div class="body">{_decision_bar_html(conn)}</div></section>'
        f'{waiting_section}'
        '<section class="card span-12" id="approval-recent">'
        '<div class="card-head"><h2>最近决定</h2></div>'
        f'<div class="body">{recent_body}</div></section>'
    )
    return _subpage_html("审批", body, active="approvals", conn=conn)


def render_approvals_page(db_path: Path | str) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _approvals_page_html(conn)
    finally:
        if conn is not None:
            conn.close()
