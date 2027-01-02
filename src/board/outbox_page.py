"""`/outbox` page: recent deliveries with status filters and pagination."""
from __future__ import annotations

import html
import sqlite3
from pathlib import Path

from .data import _query, connect_ro
from .fmt import _local_time, _parse_ts, _relative_time
from .widgets import (
    _OUTBOX_BADGES,
    _ghost_button_html,
    _short_urls,
    _subpage_html,
)

OUTBOX_PAGE_SIZE = 20
OUTBOX_FILTERS = (
    ("all", "全部"),
    ("sent", "投递成功"),
    ("failed", "投递失败"),
    ("queued", "排队中"),
)
OUTBOX_FILTER_KEYS = {key for key, _ in OUTBOX_FILTERS}


def _outbox_page_html(conn: sqlite3.Connection | None, st: str = "all",
                      page: int = 1) -> str:
    if st not in OUTBOX_FILTER_KEYS:
        st = "all"
    if page < 1:
        page = 1
    where = ""
    params: tuple = ()
    if st != "all":
        where = "WHERE status = ? "
        params = (st,)
    count_rows = _query(
        conn, f"SELECT COUNT(*) AS c FROM deliveries {where}", params)
    total = int(count_rows[0]["c"]) if count_rows else 0
    pages = max(1, (total + OUTBOX_PAGE_SIZE - 1) // OUTBOX_PAGE_SIZE)
    if page > pages:
        page = pages
    offset = (page - 1) * OUTBOX_PAGE_SIZE
    rows = _query(
        conn,
        "SELECT id, event_id, body, status, attempts, created_at, sent_at "
        f"FROM deliveries {where}ORDER BY id DESC LIMIT ? OFFSET ?",
        params + (OUTBOX_PAGE_SIZE, offset),
    )

    chips = "\n".join(
        '<a' + (' class="on"' if key == st else '')
        + f' href="/outbox?st={key}">{label}</a>'
        for key, label in OUTBOX_FILTERS
    )
    prev_html = _ghost_button_html(
        "上一页",
        f"/outbox?st={st}&page={page - 1}" if page > 1 else None,
    )
    next_html = _ghost_button_html(
        "下一页",
        f"/outbox?st={st}&page={page + 1}" if page < pages else None,
    )
    pager_html = (
        f'<span class="events-meta">共 {total} 条 · 第 {page} / {pages} 页</span>'
        f'<span class="pager">{prev_html}{next_html}</span>'
    )

    if not rows:
        list_html = '<p class="empty">无投递</p>'
    else:
        items = []
        for row in rows:
            status = str(row["status"] or "")
            badge_cls, badge_text = _OUTBOX_BADGES.get(
                status, ("queued", status or "queued"))
            attempts = int(row["attempts"] or 0)
            attempts_html = (f'<span class="ob-attempts">×{attempts}</span>'
                             if attempts > 1 else "")
            created = _parse_ts(row["created_at"])
            if created is not None:
                safe_raw = html.escape(str(row["created_at"]), quote=True)
                when = (
                    f'<time class="ob-time" datetime="{safe_raw}" data-rel '
                    f'title="{html.escape(_local_time(row["created_at"]) or str(row["created_at"]), quote=True)}">'
                    f'{html.escape(_relative_time(created))}</time>'
                )
            else:
                when = '<span class="ob-time"></span>'
            raw_body = str(row["body"] or "")
            if row["event_id"] is not None:
                event_html = (
                    f'<a class="ob-event" href="/event?id={row["event_id"]}">'
                    f'#{row["event_id"]}</a>')
            else:
                event_html = '<span class="ob-event"></span>'
            inner = (
                '<span class="ob-badge-wrap">'
                f'<span class="badge {badge_cls}">{html.escape(badge_text)}</span>'
                f'{attempts_html}</span>'
                f'<span class="ob-body" title="{html.escape(raw_body, quote=True)}">'
                f'{html.escape(_short_urls(raw_body))}</span>'
                f'{event_html}'
                f'{when}'
            )
            items.append(f'<div class="outbox-row">{inner}</div>')
        list_html = "\n".join(items)

    body = (
        '<section class="card span-12" id="outbox-list">'
        '<div class="card-head">'
        '<h2>发件箱</h2>'
        f'<div class="card-chips chips">{chips}</div>'
        f'<div class="events-bar">{pager_html}</div>'
        '</div>'
        f'<div class="body">{list_html}</div>'
        '</section>'
    )
    return _subpage_html("发件箱", body, active="", conn=conn)


def render_outbox_page(db_path: Path | str, st: str = "all",
                       page: int = 1) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _outbox_page_html(conn, st, page)
    finally:
        if conn is not None:
            conn.close()
