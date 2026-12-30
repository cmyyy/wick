"""`/outbox` page: recent deliveries with status filters."""
from __future__ import annotations

import html
import sqlite3
from pathlib import Path

from .data import _query, connect_ro
from .fmt import _local_time, _parse_ts, _relative_time
from .widgets import _OUTBOX_BADGES, _subpage_html

OUTBOX_FILTERS = (
    ("all", "全部"),
    ("sent", "投递成功"),
    ("failed", "投递失败"),
    ("queued", "queued"),
)
OUTBOX_FILTER_KEYS = {key for key, _ in OUTBOX_FILTERS}


def _outbox_page_html(conn: sqlite3.Connection | None, st: str = "all") -> str:
    if st not in OUTBOX_FILTER_KEYS:
        st = "all"
    sql = (
        "SELECT id, event_id, body, status, attempts, created_at, sent_at "
        "FROM deliveries "
    )
    params: tuple = ()
    if st != "all":
        sql += "WHERE status = ? "
        params = (st,)
    sql += "ORDER BY id DESC LIMIT 50"
    rows = _query(conn, sql, params)

    chips = "\n".join(
        '<a' + (' class="on"' if key == st else '')
        + f' href="/outbox?st={key}">{label}</a>'
        for key, label in OUTBOX_FILTERS
    )
    if not rows:
        list_html = '<p class="empty">没有符合条件的投递</p>'
    else:
        items = []
        for row in rows:
            status = str(row["status"] or "")
            badge_cls, badge_text = _OUTBOX_BADGES.get(
                status, ("queued", status or "queued"))
            attempts = int(row["attempts"] or 0)
            attempts_html = (f'<span class="ob-attempts">×{attempts}</span>'
                             if attempts > 1 else '<span></span>')
            created = _parse_ts(row["created_at"])
            if created is not None:
                safe_raw = html.escape(str(row["created_at"]), quote=True)
                when = (
                    f'<time class="ob-time" datetime="{safe_raw}" data-rel '
                    f'title="{html.escape(_local_time(row["created_at"]) or str(row["created_at"]), quote=True)}">'
                    f'{html.escape(_relative_time(created))}</time>'
                )
            else:
                when = '<span class="ob-time">—</span>'
            raw_body = str(row["body"] or "")
            if row["event_id"] is not None:
                event_html = (
                    f'<a class="ob-event" href="/event?id={row["event_id"]}">'
                    f'#{row["event_id"]}</a>')
            else:
                event_html = '<span class="ob-event"></span>'
            inner = (
                f'<span class="badge {badge_cls}">{html.escape(badge_text)}</span>'
                f'{when}'
                f'{attempts_html}'
                f'<span class="ob-body" title="{html.escape(raw_body, quote=True)}">'
                f'{html.escape(raw_body)}</span>'
                f'{event_html}'
            )
            items.append(f'<div class="outbox-row">{inner}</div>')
        list_html = "\n".join(items)

    body = (
        '<div class="stack">'
        f'<div class="chips">{chips}</div>'
        '<section class="panel"><div class="body">'
        f'{list_html}'
        '</div></section>'
        '</div>'
    )
    return _subpage_html("发件箱", body, active="", conn=conn)


def render_outbox_page(db_path: Path | str, st: str = "all") -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _outbox_page_html(conn, st)
    finally:
        if conn is not None:
            conn.close()
