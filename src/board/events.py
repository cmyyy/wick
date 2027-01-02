"""`/events` page: status distribution, 30-day chart, filter chips, pagination."""
from __future__ import annotations

import html
from datetime import date, datetime, timedelta
from pathlib import Path

from .data import (
    EVENT_DAILY_DAYS,
    EVENTS_PAGE_SIZE,
    _events_with_approvals,
    _pr_state_data,
    connect_ro,
)
from .fmt import _parse_ts
from .widgets import _event_badge, _ghost_button_html, _progress_row_html, _subpage_html

EVENT_FILTERS = (
    ("all", "全部"),
    ("done", "完成"),
    ("open", "PR 待合"),
    ("merged", "已合并"),
    ("closed", "已关闭"),
    ("failed", "执行失败"),
    ("waiting", "待批准"),
    ("other", "其他"),
)
EVENT_FILTER_KEYS = {key for key, _ in EVENT_FILTERS}
# Stacked distribution groups, in legend order. The CSS classes share the
# badge palette (merged/closed/other grey, open/wait amber, fail red).
EVENT_STATUS_GROUPS = (
    ("merged", "已合并"),
    ("done", "完成"),
    ("open", "PR 待合"),
    ("closed", "已关闭"),
    ("fail", "执行失败"),
    ("waiting", "待批准"),
    ("other", "其他"),
)
_BADGE_TO_GROUP = {
    "已合并": "merged",
    "完成": "done",
    "PR 待合": "open",
    "已关闭": "closed",
    "执行失败": "fail",
    "失败": "fail",
    "待批准": "waiting",
}
_FILTER_TO_GROUP = {
    "done": "done",
    "open": "open",
    "merged": "merged",
    "closed": "closed",
    "failed": "fail",
    "waiting": "waiting",
    "other": "other",
}


def _event_status_group(row, by_event, pr_states) -> str:
    """Legend/filter group for one event row (single classification source)."""
    badge_text, _ = _event_badge(
        str(row["status"]), by_event.get(row["id"], []), pr_states)
    return _BADGE_TO_GROUP.get(badge_text, "other")


def _event_status_counts(rows, by_event, pr_states) -> dict[str, int]:
    counts = {key: 0 for key, _ in EVENT_STATUS_GROUPS}
    for row in rows:
        counts[_event_status_group(row, by_event, pr_states)] += 1
    return counts


def _event_status_bar_html(counts: dict[str, int]) -> str:
    total = sum(counts.values())
    segments = []
    if total > 0:
        for key, _label in EVENT_STATUS_GROUPS:
            count = counts.get(key, 0)
            if count <= 0:
                continue
            pct = count * 100.0 / total
            segments.append(
                f'<span class="ev-status-seg {key}" style="width:{pct:.1f}%"></span>'
            )
    legend = "".join(
        f'<span class="ev-status-key">'
        f'<i class="ev-status-swatch {key}"></i>{label} '
        f'<b>{counts.get(key, 0)}</b></span>'
        for key, label in EVENT_STATUS_GROUPS
    )
    return (
        '<div class="ev-status">'
        f'<div class="ev-status-bar" role="img" aria-label="事件状态分布">'
        f'{"".join(segments)}</div>'
        f'<div class="ev-status-legend">{legend}</div>'
        '</div>'
    )


def _event_daily_html(rows, today: date | None = None) -> str:
    """Last 30 local days of event creation, one bar per day."""
    today_local = today or datetime.now().astimezone().date()
    days = [
        today_local - timedelta(days=EVENT_DAILY_DAYS - 1 - offset)
        for offset in range(EVENT_DAILY_DAYS)
    ]
    counts: dict[date, int] = {day: 0 for day in days}
    for row in rows:
        ts = _parse_ts(row["created_at"])
        if ts is None:
            continue
        day = ts.astimezone().date()
        if day in counts:
            counts[day] += 1
    max_count = max(counts.values()) if counts else 0
    bars = []
    for day in days:
        count = counts[day]
        if count > 0 and max_count > 0:
            height = max(6.0, count * 100.0 / max_count)
            cls = "ev-day-bar"
            style = f"height:{height:.1f}%"
        else:
            cls = "ev-day-bar zero"
            style = "height:2px"
        peak = (f'<span class="ev-peak">{count}</span>'
                if count > 0 and count == max_count else "")
        tip = f"{day.strftime('%m-%d')} · {count} 条"
        bars.append(
            f'<div class="ev-day" title="{html.escape(tip, quote=True)}">'
            f'{peak}<span class="{cls}" style="{style}"></span></div>'
        )
    axis_positions = [0] + list(range(5, len(days) - 1, 5)) + [len(days) - 1]
    axis_labels = []
    for pos in axis_positions:
        if pos == 0:
            label = f"{EVENT_DAILY_DAYS} 天前"
        elif pos == len(days) - 1:
            label = "今天"
        else:
            label = days[pos].strftime("%m-%d")
        axis_labels.append(f'<span>{html.escape(label)}</span>')
    return (
        '<div class="ev-daily-wrap">'
        '<div class="ev-daily">'
        '<span class="ev-daily-gridline" style="bottom:50%"></span>'
        '<span class="ev-daily-gridline" style="bottom:100%"></span>'
        f'{"".join(bars)}'
        '</div>'
        f'<div class="ev-daily-axis">{"".join(axis_labels)}</div>'
        '</div>'
    )


def _pager_html(st: str, page: int, pages: int, total: int) -> str:
    prev_html = _ghost_button_html(
        "上一页",
        f"/events?st={st}&page={page - 1}" if page > 1 else None,
    )
    next_html = _ghost_button_html(
        "下一页",
        f"/events?st={st}&page={page + 1}" if page < pages else None,
    )
    return (
        f'<span class="events-meta">共 {total} 条 · 第 {page} / {pages} 页</span>'
        f'<span class="pager">{prev_html}{next_html}</span>'
    )

def _events_page_html(conn: sqlite3.Connection | None, st: str = "all",
                      page: int = 1) -> str:
    if st not in EVENT_FILTER_KEYS:
        st = "all"
    if page < 1:
        page = 1
    rows, by_event = _events_with_approvals(conn)
    pr_states, _fetched_at = _pr_state_data(conn)
    counts = _event_status_counts(rows, by_event, pr_states)
    if st == "all":
        filtered = rows
    else:
        want = _FILTER_TO_GROUP[st]
        filtered = [
            row for row in rows
            if _event_status_group(row, by_event, pr_states) == want
        ]
    total = len(filtered)
    pages = max(1, (total + EVENTS_PAGE_SIZE - 1) // EVENTS_PAGE_SIZE)
    if page > pages:
        page = pages
    start = (page - 1) * EVENTS_PAGE_SIZE
    page_rows = filtered[start:start + EVENTS_PAGE_SIZE]
    if page_rows:
        list_html = "\n".join(
            _progress_row_html(row, by_event.get(row["id"], []), pr_states)
            for row in page_rows
        )
    else:
        list_html = '<p class="empty">无记录</p>'

    filter_counts = {"all": len(rows)}
    for key, group in _FILTER_TO_GROUP.items():
        filter_counts[key] = counts.get(group, 0)
    chips = "\n".join(
        '<a' + (' class="on"' if key == st else '')
        + f' href="/events?st={key}">{label} {filter_counts.get(key, 0)}</a>'
        for key, label in EVENT_FILTERS
    )
    pager_html = _pager_html(st, page, pages, total)
    body = (
        '<section class="card span-12" id="events-status">'
        '<div class="card-head"><h2>状态分布</h2></div>'
        f'<div class="ev-overview">{_event_status_bar_html(counts)}</div>'
        '</section>'
        '<section class="card span-12" id="events-daily">'
        '<div class="card-head"><h2>近 30 天活动</h2></div>'
        f'{_event_daily_html(rows)}'
        '</section>'
        '<section class="card span-12" id="events-list">'
        '<div class="card-head">'
        f'<div class="card-chips chips">{chips}</div>'
        f'<div class="events-bar">{pager_html}</div>'
        '</div>'
        f'<div class="body">{list_html}</div>'
        '</section>'
    )
    return _subpage_html("活动", body, active="events", conn=conn)


def render_events_page(db_path: Path | str, st: str = "all",
                       page: int = 1) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _events_page_html(conn, st, page)
    finally:
        if conn is not None:
            conn.close()
