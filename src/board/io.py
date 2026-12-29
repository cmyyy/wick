"""`/io` page: pending inbox and outbox deliveries (read-only)."""
from __future__ import annotations

import html
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .data import _detail, _query, connect_ro
from .fmt import _local_time, _parse_ts, _relative_time
from .widgets import _subpage_html

_INBOX_SOURCES = ("github_issue", "manual", "self_alarm")
_OUTBOX_BADGE = {
    "sent": "sent",
    "queued": "queued",
    "failed": "failed",
    "throttled": "throttled",
}


def _inbox_html(conn: sqlite3.Connection | None) -> str:
    total_rows = _query(
        conn, "SELECT COUNT(*) AS c FROM events WHERE status='pending'")
    total = int(total_rows[0]["c"]) if total_rows else 0
    count_rows = _query(
        conn,
        "SELECT source_type, COUNT(*) AS c FROM events "
        "WHERE status='pending' GROUP BY source_type",
    )
    counts = {str(row["source_type"]): int(row["c"]) for row in count_rows}
    sources = list(_INBOX_SOURCES) + sorted(
        source for source in counts if source not in _INBOX_SOURCES)
    chips = " · ".join(
        f'<span class="chip">{html.escape(source)} {counts.get(source, 0)}</span>'
        for source in sources
    )

    rows = _query(
        conn,
        "SELECT id, source_type, source_id, payload, due_at, created_at "
        "FROM events WHERE status='pending' "
        "ORDER BY COALESCE(due_at,''), id LIMIT 20",
    )
    if rows:
        now = datetime.now(timezone.utc)
        items = []
        for row in rows:
            payload = _detail(row["payload"])
            source_type = str(row["source_type"] or "")
            source_id = str(row["source_id"] or "")
            title = str(payload.get("title") or "").strip() or source_id or "（无标题）"
            sub = ""
            if source_type == "github_issue":
                number = payload.get("number")
                if number is None and "#" in source_id:
                    number = source_id.rsplit("#", 1)[-1]
                if number is not None:
                    sub = f'<div class="io-sub">issue #{html.escape(str(number))}</div>'
            created_ts = _parse_ts(row["created_at"])
            if created_ts is not None:
                raw_created = html.escape(str(row["created_at"]), quote=True)
                local = html.escape(
                    _local_time(row["created_at"]) or str(row["created_at"]),
                    quote=True,
                )
                when = (
                    '<span class="io-when">入队 '
                    f'<time datetime="{raw_created}" data-rel title="{local}">'
                    f'{html.escape(_relative_time(created_ts))}</time></span>'
                )
            else:
                raw_created = html.escape(str(row["created_at"] or "—"))
                when = f'<span class="io-when">入队 {raw_created}</span>'
            due_ts = _parse_ts(row["due_at"])
            if due_ts is not None and due_ts > now:
                due = f'<span class="io-due">⏰ {due_ts.astimezone():%H:%M}</span>'
            else:
                due = '<span class="io-due">—</span>'
            items.append(
                '<div class="io-row">'
                f'<span class="io-id">#{html.escape(str(row["id"]))}</span>'
                '<div class="io-src">'
                f'<div class="io-title" title="{html.escape(title, quote=True)}">'
                f'{html.escape(title)}</div>{sub}</div>'
                f'{when}{due}</div>'
            )
        list_html = "\n".join(items)
    else:
        list_html = '<p class="empty">队列空了</p>'

    return (
        '<section class="panel" id="io-inbox">'
        '<div class="panel-head"><h2>Inbox</h2>'
        f'<span class="flow-meta">待领 {total}</span></div>'
        f'<div class="body"><div class="io-chips">{chips}</div>'
        f'{list_html}</div></section>'
    )


def _outbox_html(conn: sqlite3.Connection | None) -> str:
    count_rows = _query(
        conn,
        "SELECT status, COUNT(*) AS c FROM deliveries GROUP BY status",
    )
    counts = {str(row["status"]): int(row["c"]) for row in count_rows}
    summary = (
        f"sent {counts.get('sent', 0)} · queued {counts.get('queued', 0)} "
        f"· failed {counts.get('failed', 0)}"
    )
    if counts.get("throttled", 0):
        summary += f" · throttled {counts['throttled']}"

    rows = _query(
        conn,
        "SELECT id, event_id, channel, body, status, attempts, next_attempt_at, "
        "created_at, sent_at FROM deliveries "
        "ORDER BY (status='sent'), id DESC LIMIT 20",
    )
    if rows:
        items = []
        for row in rows:
            created_ts = _parse_ts(row["created_at"])
            if created_ts is not None:
                raw_created = html.escape(str(row["created_at"]), quote=True)
                local = html.escape(
                    _local_time(row["created_at"]) or str(row["created_at"]),
                    quote=True,
                )
                when = (
                    f'<time datetime="{raw_created}" data-rel title="{local}">'
                    f'{html.escape(_relative_time(created_ts))}</time>'
                )
            else:
                when = html.escape(str(row["created_at"] or "—"))
            status = str(row["status"] or "")
            badge_cls = _OUTBOX_BADGE.get(status, "queued")
            attempts = int(row["attempts"] or 0)
            attempts_html = f"×{attempts}" if attempts > 1 else ""
            body = str(row["body"] or "")
            event_id = row["event_id"]
            if event_id is not None:
                safe_id = html.escape(str(event_id), quote=True)
                event_html = (
                    f'<a class="ob-event" href="/event?id={safe_id}">'
                    f'#{html.escape(str(event_id))}</a>'
                )
            else:
                event_html = '<span class="ob-event"></span>'
            items.append(
                '<div class="ob-row">'
                f'<span class="ob-when">{when}</span>'
                f'<span><span class="badge {badge_cls}">'
                f'{html.escape(status)}</span></span>'
                f'<span class="ob-attempts">{html.escape(attempts_html)}</span>'
                f'<div class="ob-text" title="{html.escape(body, quote=True)}">'
                f'{html.escape(body)}</div>'
                f'{event_html}</div>'
            )
        list_html = "\n".join(items)
    else:
        list_html = '<p class="empty">还没有投递</p>'

    return (
        '<section class="panel" id="io-outbox">'
        '<div class="panel-head"><h2>Outbox</h2>'
        f'<span class="flow-meta">{html.escape(summary)}</span></div>'
        f'<div class="body">{list_html}</div></section>'
    )


def _io_page_html(conn: sqlite3.Connection | None) -> str:
    body = (
        '<div class="stack">'
        f'{_inbox_html(conn)}{_outbox_html(conn)}'
        '</div>'
    )
    return _subpage_html("收发", body, active="io", conn=conn)


def render_io_page(db_path: Path | str) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _io_page_html(conn)
    finally:
        if conn is not None:
            conn.close()
