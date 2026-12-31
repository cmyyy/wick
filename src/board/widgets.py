"""Reusable HTML widgets: sidebar, cards, badges, charts, stacked bars."""
from __future__ import annotations

import html
import re
from datetime import date, datetime, timedelta, timezone

from .data import (
    DECISION_DAYS,
    PROGRESS_LIMIT,
    PR_STATES_STALE,
    _PR_NUMBER,
    _detail,
    _latest_alarm,
    _pr_inventory,
    _pr_state_data,
    _pr_state_entries,
    _pr_url,
    _query,
    _worker_alive,
)
from .fmt import (
    _HTTP_URL,
    _clip,
    _cny,
    _local_time,
    _parse_ts,
    _relative_time,
    _short_local,
    _usd_cny_rate,
)
from .theme import _CSS


def _ghost_button_html(label: str, href: str | None = None, title: str = "") -> str:
    """Shared ghost pill button: an anchor when enabled, a grey span when not."""
    safe_label = html.escape(label)
    safe_title = f' title="{html.escape(title, quote=True)}"' if title else ""
    if href is None:
        return f'<span class="btn disabled"{safe_title}>{safe_label}</span>'
    return (f'<a class="btn" href="{html.escape(href, quote=True)}"'
            f'{safe_title}>{safe_label}</a>')


_NAV_TABS = (
    ("home", "总览", "/"),
    ("events", "活动", "/events"),
    ("spend", "花费", "/spend"),
    ("prs", "PR", "/prs"),
    ("approvals", "审批", "/approvals"),
)


def _sidebar_html(active: str, conn=None,
                  rendered_at: str | None = None) -> str:
    """Fixed left sidebar: wordmark, vertical nav, worker status + updated time."""
    links = []
    for key, label, href in _NAV_TABS:
        current = ' aria-current="page"' if key == active else ""
        links.append(f'<a{current} href="{href}">{label}</a>')
    updated = rendered_at or datetime.now().strftime("%H:%M")
    if conn is None:
        worker = '<span class="dot bad"></span>worker 未知'
    elif _worker_alive(conn):
        worker = '<span class="dot"></span>worker alive'
    else:
        worker = '<span class="dot bad"></span>worker STALE'
    return (
        '<aside id="hdr" class="side">'
        '<div class="side-brand"><span class="brand-dot"></span>wick</div>'
        f'<nav class="side-nav" aria-label="主导航">{"".join(links)}</nav>'
        '<div class="side-foot">'
        f'<div class="side-worker">{worker}</div>'
        f'<div class="side-updated">更新于 {html.escape(updated)}</div>'
        '</div>'
        '</aside>'
    )


def _topbar_html(active: str, conn=None,
                 rendered_at: str | None = None) -> str:
    """Backwards-compatible alias; the old tab bar is gone."""
    return _sidebar_html(active, conn, rendered_at)


def _ok_age_text(age: float) -> str:
    """Compact Chinese age for the header poll pill and the tick() JS."""
    if age < 90:
        return f"{age:.0f} 秒前"
    if age < 5400:
        return f"{age / 60:.0f} 分钟前"
    return f"{age / 3600:.1f} 小时前"


def _poll_pill_html(conn: sqlite3.Connection | None) -> str:
    if conn is None:
        return '<span class="pill">poll 未知</span>'
    import worker
    try:
        last = worker.read_last_ok(conn, worker.POLL_OK_KEY)
    except Exception:  # noqa: BLE001
        last = None
    if last is None:
        return '<span class="pill">poll 未知 · 没有成功记录</span>'
    age = max(0.0, (datetime.now(timezone.utc) - last).total_seconds())
    safe_last = html.escape(last.isoformat(), quote=True)
    return (f'<span class="pill">poll ok · '
            f'<span data-ok-age="{safe_last}">'
            f'{html.escape(_ok_age_text(age))}</span></span>')


# ----------------------------------------------------------------- journey

_JOURNEY_STEPS = (
    ("claim", "领取"),
    ("prompt", "执行"),
    ("checks", "自检"),
    ("approval", "提 PR"),
    ("done", "完成"),
)
_JOURNEY_KEYS = [key for key, _ in _JOURNEY_STEPS]


def _journey_elapsed_text(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"已 {int(seconds)} 秒"
    if seconds < 3600:
        return f"已 {int(seconds // 60)} 分钟"
    return f"已 {int(seconds // 3600)} 小时"


def _journey_stepper_html(current_key: str | None) -> str:
    """Five-step journey track; `current_key` is None for unstarted lanes."""
    all_done = False
    if current_key == "done":
        current_index = len(_JOURNEY_STEPS) - 1
    elif current_key in _JOURNEY_KEYS:
        current_index = _JOURNEY_KEYS.index(current_key)
    else:
        current_index = None
    parts = []
    for index, (_key, label) in enumerate(_JOURNEY_STEPS):
        if all_done or (current_index is not None and index < current_index):
            cls = "jstep done"
        elif current_index is not None and index == current_index:
            cls = "jstep current"
        else:
            cls = "jstep"
        current_attr = ' aria-current="step"' if cls == "jstep current" else ""
        parts.append(
            f'<div class="{cls}"{current_attr}>'
            '<span class="jdot"></span>'
            f'<span class="jlabel">{html.escape(label)}</span></div>'
        )
        if index < len(_JOURNEY_STEPS) - 1:
            line_cls = ("jline done"
                        if all_done or (current_index is not None and index < current_index)
                        else "jline")
            parts.append(f'<span class="{line_cls}" aria-hidden="true"></span>')
    return "".join(parts)


def _event_title(conn, event_id: int) -> tuple[str, str, str]:
    rows = _query(
        conn,
        "SELECT source_type, source_id, payload FROM events WHERE id = ?",
        (event_id,),
    )
    if not rows:
        return f"事件 #{event_id}", "", ""
    row = rows[0]
    payload = _detail(row["payload"])
    source_type = str(row["source_type"] or "")
    source_id = str(row["source_id"] or "")
    title = str(payload.get("title") or "").strip()
    if not title:
        title = f"{source_type} {source_id}".strip()
    return title, source_type, source_id


def _journey_lane_running_html(conn, phase: dict, age: float) -> str:
    event_id = int(phase["event_id"])
    title, _st, _sid = _event_title(conn, event_id)
    name = str(phase["phase"])
    since = phase["since"]
    safe_since = html.escape(since.isoformat(), quote=True)
    elapsed = _journey_elapsed_text(age)
    return (
        '<div class="journey-lane">'
        '<div class="journey-head">'
        '<span class="journey-badge run">执行中</span>'
        f'<span class="journey-title" title="{html.escape(title, quote=True)}">'
        f'{html.escape(title)}</span>'
        f'<a class="journey-id" href="/event?id={event_id}">#{event_id}</a>'
        f'<span class="journey-time" data-since="{safe_since}" '
        f'title="{safe_since}">{html.escape(elapsed)}</span>'
        '</div>'
        '<div class="journey-track" role="group" '
        f'aria-label="事件 #{event_id} 历程">'
        f'{_journey_stepper_html(name)}'
        '</div>'
        '</div>'
    )


def _journey_lane_pending_html(conn, row) -> str:
    event_id = int(row["id"])
    payload = _detail(row["payload"])
    source_type = str(row["source_type"] or "")
    source_id = str(row["source_id"] or "")
    title = str(payload.get("title") or "").strip() or \
        f"{source_type} {source_id}".strip()
    due_raw = str(row["due_at"] or "").strip()
    due = _parse_ts(due_raw)
    if due_raw and due is not None:
        due_html = (f'<span class="journey-time">⏰ '
                    f'{due.astimezone().strftime("%H:%M")}</span>')
    elif due_raw:
        due_html = f'<span class="journey-time">⏰ {html.escape(due_raw)}</span>'
    else:
        due_html = '<span class="journey-time"></span>'
    return (
        '<div class="journey-lane">'
        '<div class="journey-head">'
        '<span class="journey-badge pending">待领</span>'
        f'<span class="journey-title" title="{html.escape(title, quote=True)}">'
        f'{html.escape(title)}</span>'
        f'<a class="journey-id" href="/event?id={event_id}">#{event_id}</a>'
        f'{due_html}'
        '</div>'
        '<div class="journey-track" role="group" '
        f'aria-label="事件 #{event_id} 历程">'
        f'{_journey_stepper_html(None)}'
        '</div>'
        '</div>'
    )


def _journey_html(conn: sqlite3.Connection | None) -> str:
    """「事件旅程」card: one lane per running attempt and pending event."""
    running: list[tuple[dict, float]] = []
    if conn is not None:
        import worker
        try:
            phases = worker.read_phases(conn)
        except Exception:  # noqa: BLE001 - a bad row must not blank the card
            phases = []
        for phase in sorted(phases, key=lambda p: p["event_id"]):
            name = str(phase["phase"])
            if name not in _JOURNEY_KEYS:
                continue
            since = phase["since"]
            age = max(0.0, (datetime.now(timezone.utc) - since).total_seconds())
            try:
                expired = age > worker.phase_timeout(name)
            except Exception:  # noqa: BLE001
                expired = False
            if not expired:
                running.append((phase, age))
            if len(running) >= 3:
                break

    pending_rows = _query(
        conn,
        "SELECT id, source_type, source_id, payload, due_at FROM events "
        "WHERE status='pending' ORDER BY COALESCE(due_at,''), id LIMIT 5",
    )
    count_rows = _query(
        conn,
        "SELECT COUNT(*) AS c FROM events WHERE status='pending'",
    )
    pending_total = int(count_rows[0]["c"]) if count_rows else len(pending_rows)

    lanes = []
    for phase, age in running:
        lanes.append(_journey_lane_running_html(conn, phase, age))
    for row in pending_rows:
        lanes.append(_journey_lane_pending_html(conn, row))

    if running or pending_rows:
        meta = f"{len(running)} 在跑 · {pending_total} 待领"
    else:
        meta = "空闲"
    if lanes:
        body = f'<div class="journey-lanes">{"".join(lanes)}</div>'
    else:
        body = '<p class="empty">无在途事件</p>'
    return (
        '<section class="card span-12" id="journey">'
        '<div class="card-head">'
        '<h2>事件旅程</h2>'
        f'<span class="journey-meta">{html.escape(meta)}</span>'
        '</div>'
        f'{body}'
        '</section>'
    )


# ----------------------------------------------------------------- badges

def _event_badge(status: str, approvals: list[tuple[str, dict]],
                 pr_states: dict[str, str] | None = None) -> tuple[str, str]:
    """Status badge text and CSS class, checked in the order the issue fixes."""
    if any(a_status == "waiting" for a_status, _ in approvals):
        return "待批准", "wait"
    pr_url = next((u for _, d in approvals if (u := _pr_url(d))), None)
    if pr_url:
        state = None
        if pr_states:
            match = _PR_NUMBER.search(pr_url)
            if match:
                state = pr_states.get(match.group(1))
        if state == "open":
            return "PR 开着", "pr"
        if state == "merged":
            return "已合并", "merged"
        if state == "closed":
            return "已关闭", "closed"
        return "已提 PR", "pr"
    if status == "failed":
        return "执行失败", "fail"
    if status == "running":
        return "进行中", "run"
    if status == "pending":
        return "排队", "done"
    return "完成", "done"


def _progress_row_html(row, approvals: list[tuple[str, dict]],
                       pr_states: dict[str, str] | None = None) -> str:
    source_id = str(row["source_id"])
    payload = _detail(row["payload"])
    pr_title = ""
    for _, detail in approvals:
        pr_title = str(detail.get("pr_title") or "").strip()
        if pr_title:
            break
    title = pr_title or str(payload.get("title") or "").strip() or source_id
    badge_text, badge_cls = _event_badge(str(row["status"]), approvals, pr_states)

    url = None
    for _, detail in approvals:
        url = _pr_url(detail)
        if url:
            break
    pr_html = ""
    if url:
        match = _PR_NUMBER.search(url)
        anchor = f"PR #{match.group(1)}" if match else "PR"
        safe_url = html.escape(url, quote=True)
        pr_html = (f'<a class="pr" href="{safe_url}" title="{safe_url}" '
                   f'target="_blank" rel="noopener">{html.escape(anchor)}</a>')

    sub = source_id
    if "#" in source_id:
        sub = f"issue #{source_id.rsplit('#', 1)[-1]}"
    else:
        match = re.match(
            r"^\d{4}-(\d{2}-\d{2})T(\d{2}:\d{2})(?::\d{2})?"
            r"(?:[+-]\d{2}:\d{2}|Z)?-(.{6})$",
            source_id,
        )
        if match:
            sub = f"{match.group(1)} {match.group(2)} · {match.group(3)}"

    raw_ts = str(row["updated_at"])
    safe_raw = html.escape(raw_ts, quote=True)
    ts = _parse_ts(raw_ts)
    if ts is not None:
        time_html = (
            f'<time class="when" datetime="{safe_raw}" data-rel '
            f'title="{html.escape(_local_time(raw_ts) or raw_ts, quote=True)}">'
            f'{html.escape(_relative_time(ts))}</time>'
        )
    else:
        time_html = f'<time class="when" title="{safe_raw}">{html.escape(raw_ts)}</time>'

    row_cls = "row progress-row"
    if str(row["status"]) == "failed":
        row_cls += " failed"
    return (
        f'<div class="{row_cls}">'
        f'<span><span class="badge {badge_cls}">{html.escape(badge_text)}</span></span>'
        f'<span class="sub issue">{html.escape(sub)}</span>'
        f'<span class="row-mid">'
        f'<a class="row-title" href="/event?id={row["id"]}" '
        f'title="{html.escape(title, quote=True)}">'
        f'<span class="title">{html.escape(title)}</span></a>'
        f'{pr_html}</span>'
        f"{time_html}"
        "</div>"
    )


def _progress_html(conn: sqlite3.Connection | None) -> str:
    rows = _query(
        conn,
        "SELECT id, source_type, source_id, status, payload, updated_at "
        "FROM events WHERE source_type != 'self_alarm' "
        "ORDER BY updated_at DESC, id DESC LIMIT ?",
        (PROGRESS_LIMIT,),
    )
    if not rows:
        return '<p class="empty">（还没有事件）</p>'
    ids = [row["id"] for row in rows]
    marks = ",".join("?" * len(ids))
    approvals = _query(
        conn,
        f"SELECT id, event_id, detail, status FROM approvals "
        f"WHERE event_id IN ({marks}) ORDER BY id DESC",
        ids,
    )
    by_event: dict[int, list[tuple[str, dict]]] = {}
    for row in approvals:
        by_event.setdefault(row["event_id"], []).append(
            (str(row["status"]), _detail(row["detail"]))
        )
    pr_states, _fetched_at = _pr_state_data(conn)
    return "\n".join(
        _progress_row_html(row, by_event.get(row["id"], []), pr_states) for row in rows
    )


def _progress_total(conn: sqlite3.Connection | None) -> int:
    rows = _query(
        conn,
        "SELECT COUNT(*) AS c FROM events WHERE source_type != 'self_alarm'",
    )
    return int(rows[0]["c"]) if rows else 0


def _heat_level(count: int) -> int:
    if count <= 0:
        return 0
    if count == 1:
        return 1
    if count == 2:
        return 2
    if count <= 4:
        return 3
    return 4


def _pr_heatmap_html(conn: sqlite3.Connection | None,
                     today: date | None = None) -> str:
    """Last-12-month PR calendar: 52 week columns x 7 weekday rows."""
    today_local = today or datetime.now().astimezone().date()
    weeks = 52
    grid_end = today_local + timedelta(days=6 - today_local.weekday())
    grid_start = grid_end - timedelta(days=weeks * 7 - 1)

    counts: dict[date, int] = {}
    seen: set[str] = set()
    _states, created, _fetched = _pr_state_entries(conn)
    for number, ts in created.items():
        seen.add(number)
        day = ts.astimezone().date()
        if day < grid_start or day > today_local:
            continue
        counts[day] = counts.get(day, 0) + 1
    rows = _query(
        conn,
        "SELECT detail, executed_at FROM approvals "
        "WHERE executed_at IS NOT NULL AND executed_at != '' ORDER BY id DESC",
    )
    for row in rows:
        url = _pr_url(_detail(row["detail"]))
        if not url:
            continue
        ts = _parse_ts(row["executed_at"])
        if ts is None:
            continue
        day = ts.astimezone().date()
        if day < grid_start or day > today_local:
            continue
        match = _PR_NUMBER.search(url)
        key = match.group(1) if match else url
        if key in seen:
            continue
        seen.add(key)
        counts[day] = counts.get(day, 0) + 1

    cells = []
    for week in range(weeks):
        for weekday in range(7):
            day = grid_start + timedelta(days=week * 7 + weekday)
            count = counts.get(day, 0) if day <= today_local else 0
            level = _heat_level(count)
            tip = f"{day.isoformat()} · {count} 个 PR"
            extra = " future" if day > today_local else ""
            cells.append(
                f'<span class="heat-cell lv{level}{extra}" '
                f'title="{html.escape(tip, quote=True)}" '
                f'data-tip="{html.escape(tip, quote=True)}"></span>'
            )

    month_labels = "".join(
        f'<span class="heat-month">{m}月</span>' for m in range(1, 13)
    )
    weekday_labels = "".join(
        f'<span style="grid-row:{index + 1}">{label}</span>'
        for index, label in ((0, "一"), (2, "三"), (4, "五"))
    )
    legend_cells = "".join(
        f'<span class="heat-cell lv{i}"></span>' for i in range(5)
    )
    # Curve view: the same daily counts over the last 365 days.
    curve_days = [today_local - timedelta(days=i) for i in range(364, -1, -1)]
    curve_vals = [counts.get(day, 0) for day in curve_days]
    cmax = max(curve_vals) if curve_vals else 0
    if cmax <= 0:
        cmax = 1
    cw, ctop, cbase = 520.0, 4.0, 76.0
    pts = []
    for i, val in enumerate(curve_vals):
        x = i * cw / (len(curve_vals) - 1)
        y = cbase - (cbase - ctop) * (val / cmax)
        pts.append(f"{x:.1f},{y:.1f}")
    line_points = " ".join(pts)
    area_points = line_points + f" {cw:.1f},{cbase:.1f} 0,{cbase:.1f}"
    curve_axis = "".join(f"<span>{m}月</span>" for m in range(1, 13))
    curve = (
        '<div class="pr-curve" id="pr-curve" hidden>'
        '<svg class="pr-curve-svg" viewBox="0 0 520 80" '
        'preserveAspectRatio="none" role="img" aria-label="每日 PR 曲线">'
        '<defs><linearGradient id="pr-curve-g" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" stop-color="#0d9488" stop-opacity=".22"/>'
        '<stop offset="1" stop-color="#0d9488" stop-opacity="0"/>'
        '</linearGradient></defs>'
        f'<polygon points="{area_points}" fill="url(#pr-curve-g)"/>'
        f'<polyline points="{line_points}" '
        'style="stroke:var(--accent);stroke-width:2;fill:none" '
        'vector-effect="non-scaling-stroke"/>'
        '</svg>'
        f'<div class="pr-curve-axis" aria-hidden="true">{curve_axis}</div>'
        '</div>'
    )
    return (
        '<div class="pr-view" id="pr-heat">'
        '<div class="heat-wrap">'
        f'<div class="heat-cal" style="--weeks:{weeks}">'
        f'<div class="heat-months" aria-hidden="true">{month_labels}</div>'
        '<div class="heat-body-row">'
        f'<div class="heat-weekdays" aria-hidden="true">{weekday_labels}</div>'
        f'<div class="heat-grid">{"".join(cells)}</div>'
        '</div>'
        '</div>'
        '</div>'
        '<div class="heat-side">'
        f'<div class="heat-legend">少 {legend_cells} 多</div>'
        '</div>'
        '</div>'
        f'{curve}'
    )


# ----------------------------------------------------------------- home cards

def _spend_card_html(conn: sqlite3.Connection | None) -> str:
    if conn is None:
        return (
            '<section class="card hl span-8 row-2" id="spend">'
            '<div class="card-head"><h2>今日花费</h2>'
            '<a class="chip-link" href="/spend">明细</a></div>'
            '<div class="spend-big">¥0.00'
            '<span class="spend-cap">¥? 上限</span></div>'
            '<p class="empty">（数据库不存在或无法只读打开）</p>'
            '</section>'
        )
    import cli
    import db
    import worker

    rate = _usd_cny_rate()
    today = db.spend_since(conn, db.day_cutoff())
    week_cutoff = ((datetime.now(timezone.utc) - timedelta(days=7))
                   .isoformat(timespec="seconds"))
    week = db.spend_since(conn, week_cutoff)
    try:
        state = worker.budget_state(conn)
    except Exception:  # noqa: BLE001
        state = None
    if state is not None:
        spent = float(state["spent"])
        cap = float(state["budget"])
        cap_text = f"¥{cap * rate:.2f}"
    else:
        spent = float(today["cost"] or 0)
        cap = 0.0
        cap_text = "?"
    pct = 0.0 if cap <= 0 else max(0.0, min(100.0, spent / cap * 100.0))
    calls = int(today["calls"] or 0)
    tokens = cli._fmt_tokens(today["tokens"])
    week_cost = float(week["cost"] or 0)

    # 7 local calendar days ending today, zero days included.
    today_local = datetime.now().astimezone().date()
    days = [today_local - timedelta(days=i) for i in range(6, -1, -1)]
    day_set = set(days)
    by_day: dict = {d: 0.0 for d in days}
    start_local = datetime(days[0].year, days[0].month, days[0].day).astimezone()
    start_utc = start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    for row in _query(
        conn,
        "SELECT updated_at, cost_usd FROM events "
        "WHERE status IN ('done','failed') AND updated_at >= ?",
        (start_utc,),
    ):
        ts = _parse_ts(row["updated_at"])
        if ts is None:
            continue
        day = ts.astimezone().date()
        if day in day_set:
            by_day[day] += float(row["cost_usd"] or 0)
    peak = max(by_day.values()) if by_day else 0.0
    ymax = max(cap, peak)
    if ymax <= 0:
        ymax = 1.0
    # 7 rounded bars across the card width (620x96 viewBox).
    width, pad_x, base, plot = 620.0, 10.0, 92.0, 88.0
    slot = (width - 2 * pad_x) / len(days)
    bar_w = min(44.0, slot * 0.5)
    peak_day = max(days, key=lambda d: by_day[d]) if peak > 0 else None
    bars_html = []
    for i, day in enumerate(days):
        value = by_day[day]
        ghost = value <= 0
        h = 6.0 if ghost else max(3.0, plot * value / ymax)
        x = pad_x + i * slot + (slot - bar_w) / 2
        center = x + bar_w / 2
        if ghost:
            fill = "#e6eaee"
        elif day == today_local:
            fill = "var(--accent)"
        else:
            fill = "#63cdb8"
        tip = f"{day.strftime('%m-%d')} ¥{value * rate:.2f}"
        bars_html.append(
            f'<rect x="{x:.1f}" y="{base - h:.1f}" width="{bar_w:.1f}" '
            f'height="{h:.1f}" rx="3" style="fill:{fill}" '
            f'title="{html.escape(tip, quote=True)}"/>'
        )
        if day == peak_day:
            label_y = max(12.0, base - h - 4.0)
            bars_html.append(
                f'<text x="{center:.1f}" y="{label_y:.1f}" '
                'text-anchor="middle" font-size="12" '
                f'style="fill:var(--muted)">¥{peak * rate:.2f}</text>'
            )
    cap_y = base - plot * (cap / ymax) if cap > 0 else base
    axis_ticks = []
    for i, day in enumerate(days):
        if i == 0:
            label = "7 天前"
        elif i == len(days) - 1:
            label = "今天"
        else:
            label = day.strftime("%m-%d")
        axis_ticks.append(f"<span>{html.escape(label)}</span>")
    svg = (
        '<svg class="spark" viewBox="0 0 620 96" role="img" '
        'aria-label="近 7 天花费">'
        f'<line x1="{pad_x:.0f}" y1="{cap_y:.1f}" '
        f'x2="{width - pad_x:.0f}" y2="{cap_y:.1f}" '
        'stroke="var(--line)" stroke-width="1" stroke-dasharray="3 3"/>'
        f'{"".join(bars_html)}'
        '</svg>'
        f'<div class="spark-axis">{"".join(axis_ticks)}</div>'
    )
    return (
        '<section class="card hl span-8 row-2" id="spend">'
        '<div class="card-head"><h2>今日花费</h2>'
        '<a class="chip-link" href="/spend">明细</a></div>'
        f'<div class="spend-big">¥{spent * rate:.2f}'
        f'<span class="spend-cap">{html.escape(cap_text)} 上限</span></div>'
        f'<div class="spend-progress"><i style="width:{pct:.1f}%"></i></div>'
        f'<div class="spend-meta">{calls} 次调用 · {html.escape(tokens)} tokens · '
        f'近 7 天 ¥{week_cost * rate:.2f}</div>'
        f'{svg}'
        '</section>'
    )


def _merge_card_html(conn: sqlite3.Connection | None) -> str:
    pr_states, fetched_at = _pr_state_data(conn)
    if fetched_at is None and not pr_states:
        return (
            '<section class="card hl span-4" id="merge">'
            '<div class="card-head"><h2>待合 PR</h2>'
            '<a class="chip-link" href="/prs">全部</a></div>'
            '<div class="kpi-num">0</div>'
            '<div class="kpi-sub">还没有 PR 状态</div>'
            '</section>'
        )

    open_nums = sorted(
        (int(n) for n, s in pr_states.items() if s == "open" and n.isdigit()),
        reverse=True,
    )
    merged_nums = sorted(
        (int(n) for n, s in pr_states.items() if s == "merged" and n.isdigit()),
        reverse=True,
    )
    repo, known, merged_at = _pr_inventory(conn)

    lines = []
    for number in open_nums:
        info = known.get(number, {})
        url = info.get("url")
        if not url and repo:
            url = f"https://github.com/{repo}/pull/{number}"
        issue_number = info.get("number")
        title = info.get("title") or ""
        issue_label = f"issue #{issue_number}" if issue_number is not None else ""
        what = " ".join(part for part in (issue_label, title) if part).strip()
        inner = (
            f'<span class="pr">PR #{number}</span>'
            + (f'<span class="what"> · {html.escape(what)}</span>' if what else "")
            + '<span class="wait">等你合</span>'
        )
        if url and _HTTP_URL.match(str(url)):
            lines.append(
                f'<a class="merge-row" href="{html.escape(str(url), quote=True)}" '
                f'target="_blank" rel="noopener">{inner}</a>')
        else:
            lines.append(f'<div class="merge-row">{inner}</div>')

    latest_merged = ""
    if merged_nums:
        timed = [(merged_at[n], n) for n in merged_nums if n in merged_at]
        if timed:
            _ts, number = max(timed)
            latest_merged = f'<div class="kpi-sub">最近合并 PR #{number}</div>'
        else:
            latest_merged = (
                f'<div class="kpi-sub">最近合并 PR #{merged_nums[0]}</div>')
    if not latest_merged:
        latest_merged = '<div class="kpi-sub">暂无合并记录</div>'

    if open_nums:
        body = "\n".join(lines) + latest_merged
    else:
        body = '<div class="kpi-sub">暂无待合 PR</div>' + latest_merged
    return (
        '<section class="card hl span-4" id="merge">'
        '<div class="card-head"><h2>待合 PR</h2>'
        '<a class="chip-link" href="/prs">全部</a></div>'
        f'<div class="kpi-num">{len(open_nums)}</div>'
        f'{body}'
        '</section>'
    )


def _decision_bar_html(conn: sqlite3.Connection | None) -> str:
    """30-day decision stacked bar + counts: auto / human / rejected."""
    rows = _query(
        conn,
        "SELECT status, detail, decided_at FROM approvals "
        "WHERE status IN ('approved','rejected') AND decided_at IS NOT NULL",
    )
    cutoff = datetime.now(timezone.utc) - timedelta(days=DECISION_DAYS)
    auto = human = rejected = 0
    for row in rows:
        ts = _parse_ts(row["decided_at"])
        if ts is None or ts < cutoff:
            continue
        if str(row["status"]) == "rejected":
            rejected += 1
        elif _detail(row["detail"]).get("auto_approved_because"):
            # mark_auto_approved grants without a human; never label it 人批.
            auto += 1
        else:
            human += 1
    total = auto + human + rejected
    if total == 0:
        return '<p class="empty">（暂无决定）</p>'
    segments = []
    for count, cls in ((auto, "auto"), (human, "human"), (rejected, "reject")):
        if count <= 0:
            continue
        pct = count * 100.0 / total
        segments.append(
            f'<span class="dec-seg {cls}" style="width:{pct:.1f}%"></span>')
    return (
        f'<div class="dec-bar" role="img" aria-label="近 {DECISION_DAYS} 天决定构成">'
        f'{"".join(segments)}</div>'
        '<div class="dec-legend">'
        f'<span class="dec-key auto"><i class="dec-swatch auto"></i>自动 {auto}</span>'
        ' · '
        f'<span class="dec-key human"><i class="dec-swatch human"></i>人批 {human}</span>'
        ' · '
        f'<span class="dec-key reject"><i class="dec-swatch reject"></i>驳回 {rejected}</span>'
        '</div>'
    )


def _recent30_card_html(conn: sqlite3.Connection | None) -> str:
    """「近 30 天」card: decision bar + failed-event count / latest failure."""
    bar = _decision_bar_html(conn)
    rows = _query(
        conn,
        "SELECT id, source_id, error, updated_at FROM events "
        "WHERE status='failed' ORDER BY updated_at DESC, id DESC",
    )
    cutoff = datetime.now(timezone.utc) - timedelta(days=DECISION_DAYS)
    recent_rows = []
    for row in rows:
        ts = _parse_ts(row["updated_at"])
        if ts is not None and ts >= cutoff:
            recent_rows.append((row, ts))
    total = len(recent_rows)
    fail_html = f'<span class="fail-num">{total}</span>'
    if total:
        row, ts = recent_rows[0]
        source = str(row["source_id"] or "").strip()
        if not source:
            error = str(row["error"] or "").strip()
            source = error.splitlines()[0] if error else "（无错误信息）"
        if "#" in source:
            source = "#" + source.rsplit("#", 1)[-1]
        else:
            source = _clip(source, 24)
        when = ts.astimezone().strftime("%m-%d")
        fail_html += (f'<span class="fail-recent">执行失败 · 最近 '
                     f'{html.escape(when)} {html.escape(source)}</span>')
    else:
        fail_html += '<span class="fail-recent">执行失败</span>'
    return (
        '<section class="card hl span-4" id="decisions">'
        '<div class="card-head"><h2>近 30 天</h2>'
        '<a class="chip-link" href="/approvals">审批</a></div>'
        f'{bar}'
        f'<div class="fail-stat" id="failures">{fail_html}</div>'
        '</section>'
    )


_OUTBOX_BADGES = {
    "sent": ("sent", "投递成功"),
    "queued": ("queued", "排队中"),
    "failed": ("failed", "投递失败"),
    "throttled": ("throttled", "限流"),
}


def _outbox_card_html(conn: sqlite3.Connection | None) -> str:
    """「发件箱」card: sent/failed chips and newest deliveries."""
    count_rows = _query(
        conn,
        "SELECT status, COUNT(*) AS c FROM deliveries GROUP BY status",
    )
    counts = {str(r["status"]): int(r["c"]) for r in count_rows}
    sent_count = counts.get("sent", 0)
    failed_count = counts.get("failed", 0)
    rows = _query(
        conn,
        "SELECT id, event_id, body, status, attempts, created_at "
        "FROM deliveries ORDER BY id DESC LIMIT 5",
    )
    if not rows:
        body = '<p class="empty">还没有投递</p>'
    else:
        items = []
        for row in rows:
            status = str(row["status"] or "")
            badge_cls, badge_text = _OUTBOX_BADGES.get(
                status, ("queued", status or "queued"))
            raw_body = str(row["body"] or "")
            created = _parse_ts(row["created_at"])
            if created is not None:
                safe_raw = html.escape(str(row["created_at"]), quote=True)
                when = (
                    f'<time class="ob-when" datetime="{safe_raw}" data-rel '
                    f'title="{html.escape(_local_time(row["created_at"]) or str(row["created_at"]), quote=True)}">'
                    f'{html.escape(_relative_time(created))}</time>'
                )
            else:
                when = '<span class="ob-when">—</span>'
            if row["event_id"] is not None:
                event_html = (
                    f'<a class="ob-event" href="/event?id={row["event_id"]}">'
                    f'#{row["event_id"]}</a>')
            else:
                event_html = '<span class="ob-event"></span>'
            items.append(
                '<div class="ob-row">'
                f'<span class="badge {badge_cls}">{html.escape(badge_text)}</span>'
                f'<span class="ob-body" title="{html.escape(raw_body, quote=True)}">'
                f'{html.escape(_clip(raw_body, 120))}</span>'
                f'{event_html}'
                f'{when}'
                '</div>'
            )
        body = "\n".join(items)
    return (
        '<section class="card span-12" id="outbox">'
        '<div class="card-head">'
        '<h2>发件箱</h2>'
        '<div class="card-chips">'
        f'<span class="chip-link ok">投递成功 {sent_count}</span>'
        f'<span class="chip-link bad">投递失败 {failed_count}</span>'
        '<a class="chip-link" href="/outbox">全部</a>'
        '</div>'
        '</div>'
        f'<div class="outbox-list">{body}</div>'
        '</section>'
    )


def _alarm_recovered(conn: sqlite3.Connection | None, row) -> bool:
    """True when the newest alarm is historical: recovered notice, newer
    recovery in the same source family, or the worker is alive again."""
    source = str(row["source_id"] or "")
    if ":recovered:" in source or source.endswith(":recovered"):
        return True
    if _worker_alive(conn):
        return True
    family = source.split(":", 1)[0]
    rows = _query(
        conn,
        "SELECT id, source_id, updated_at FROM events "
        "WHERE source_type='self_alarm' "
        "ORDER BY updated_at DESC, id DESC",
    )
    for other in rows:
        other_source = str(other["source_id"] or "")
        if not (other_source == f"{family}:recovered"
                or other_source.startswith(f"{family}:recovered:")):
            continue
        if (str(other["updated_at"]) > str(row["updated_at"])
                or (str(other["updated_at"]) == str(row["updated_at"])
                    and int(other["id"]) > int(row["id"]))):
            return True
    return False


def _alarm_bar_html(conn: sqlite3.Connection | None) -> str:
    row = _latest_alarm(conn)
    if row is None:
        return ('<div class="alarm-bar"><span class="dot"></span>'
                '<span class="alarm-line">无未恢复告警</span></div>')
    payload = _detail(row["payload"])
    title = str(payload.get("title") or "").strip() or str(row["source_id"])
    raw_ts = str(row["updated_at"])
    ts = _parse_ts(raw_ts)
    when = _short_local(ts) if ts is not None else raw_ts
    recovered = _alarm_recovered(conn, row)
    if recovered:
        day = ts.astimezone().strftime("%m-%d") if ts is not None else raw_ts
        pretty = title.replace("：", "，", 1)
        line = f"无未恢复告警 · 上次：{pretty}（{day}）"
        return (
            '<div class="alarm-bar">'
            '<span class="dot"></span>'
            f'<span class="alarm-line" title="{html.escape(line, quote=True)}">'
            f'{html.escape(line)}</span></div>'
        )
    line = f"{title} · {when}"
    return (
        '<div class="alarm-bar open">'
        '<span class="dot bad"></span>'
        f'<span class="alarm-line" title="{html.escape(line, quote=True)}">'
        f'{html.escape(line)}</span></div>'
    )


def _alarm_html(conn: sqlite3.Connection | None) -> str:
    """Backwards-compatible alias for the alarm strip content."""
    return _alarm_bar_html(conn)


def _alarm_banner_html(conn: sqlite3.Connection | None) -> str:
    """Unresolved GitHub-poll outage banner under the header.

    Only the newest self_alarm counts: if it is a `GitHub 轮询:down:*` event
    with no newer `GitHub 轮询:recovered:*`, the outage is still open.
    """
    row = _latest_alarm(conn)
    if row is None:
        return ""
    if not str(row["source_id"]).startswith("GitHub 轮询:down:"):
        return ""
    payload = _detail(row["payload"])
    title = str(payload.get("title") or "").strip() or str(row["source_id"])
    raw_ts = str(row["updated_at"])
    ts = _parse_ts(raw_ts)
    when = _short_local(ts) if ts is not None else raw_ts
    return (
        '<div class="alarm-banner">'
        f'告警：{html.escape(title)} · {html.escape(when)}'
        "</div>"
    )


def _event_lnode_stepper_html(current_key: str | None,
                             all_done: bool = False) -> str:
    """Five-step event journey stepper for the /event detail page."""
    if current_key in _JOURNEY_KEYS:
        current_index = _JOURNEY_KEYS.index(current_key)
    else:
        current_index = None
    parts = []
    for index, (_key, label) in enumerate(_JOURNEY_STEPS):
        if all_done or (current_index is not None and index < current_index):
            cls = "lnode done"
        elif current_index is not None and index == current_index:
            cls = "lnode current"
        else:
            cls = "lnode"
        current_attr = ' aria-current="step"' if cls == "lnode current" else ""
        parts.append(
            f'<div class="{cls}"{current_attr}>'
            '<span class="jdot"></span>'
            f'<span class="jlabel">{html.escape(label)}</span></div>'
        )
        if index < len(_JOURNEY_STEPS) - 1:
            line_cls = ("jline done"
                        if all_done or (current_index is not None and index < current_index)
                        else "jline")
            parts.append(f'<span class="{line_cls}" aria-hidden="true"></span>')
    return "".join(parts)


def _subpage_html(title: str, body: str, head_right: str = "",
                  crumb: bool = False, main_class: str = "",
                  active: str = "", conn=None) -> str:
    if not active:
        active = {"活动": "events", "花费": "spend",
                  "PR": "prs", "审批": "approvals"}.get(title, "")
    side = _sidebar_html(active, conn)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · {html.escape(title)}</title>
<style>{_CSS}</style>
</head>
<body>
<div class="shell">
{side}
<main class="bento">
{body}
</main>
</div>
</body>
</html>
"""
