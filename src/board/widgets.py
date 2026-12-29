"""Reusable HTML widgets: pills, tiles, badges, charts, stacked bars."""
from __future__ import annotations

import html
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


def _topbar_html(active: str, conn=None,
                 rendered_at: str | None = None) -> str:
    """Shared sticky topbar: wordmark, page tabs, heartbeat and update time."""
    tabs = []
    for key, label, href in _NAV_TABS:
        current = ' aria-current="page"' if key == active else ""
        tabs.append(f'<a class="tab"{current} href="{href}">{label}</a>')
    updated = rendered_at or datetime.now().strftime("%H:%M")
    beat = _heartbeat_pill_html(conn)
    return (
        '<header id="hdr" class="topbar">'
        '<div class="topbar-inner">'
        '<span class="brand"><span class="brand-dot"></span>wick</span>'
        f'<nav class="tabs" aria-label="主导航">{"".join(tabs)}</nav>'
        '<span class="right">'
        f'{beat}<span class="updated">更新于 {html.escape(updated)}</span>'
        '</span>'
        '</div>'
        '</header>'
    )


def _heartbeat_pill_html(conn: sqlite3.Connection | None) -> str:
    if conn is None:
        return '<span class="pill"><span class="dot bad"></span>worker 未知 · 心跳 未知</span>'
    import worker
    try:
        beat = worker.read_heartbeat(conn)
    except Exception:  # noqa: BLE001 - the header must still render
        beat = None
    if beat is None:
        return '<span class="pill"><span class="dot bad"></span>worker 未知 · 心跳 未知</span>'
    age = max(0.0, (datetime.now(timezone.utc) - beat["at"]).total_seconds())
    alive = age <= worker.HEARTBEAT_STALE
    dot = "dot" if alive else "dot bad"
    state = "alive" if alive else "STALE"
    if age < 60:
        age_text = f"{age:.0f} 秒"
    elif age < 3600:
        age_text = f"{age / 60:.1f} 分钟"
    else:
        age_text = f"{age / 3600:.1f} 小时"
    safe_beat = html.escape(beat["at"].isoformat(), quote=True)
    return (f'<span class="pill"><span class="{dot}"></span>'
            f'worker {state} · 心跳 '
            f'<span data-beat="{safe_beat}">{age_text}</span></span>')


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


_PHASE_LABELS = {
    "claim": "领取中",
    "prompt": "模型处理中",
    "checks": "跑自检中",
    "approval": "写审批中",
}


def _elapsed_text(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"已 {int(seconds)} 秒"
    if seconds < 3600:
        return f"已 {int(seconds // 60)} 分钟"
    return f"已 {int(seconds // 3600)} 小时"


def _now_html(conn: sqlite3.Connection | None) -> str:
    """Top-of-main line: what the worker is doing right now, in Chinese.

    Reads meta `worker:phase`; an unknown/missing value, a finished phase, or
    a stale worker renders nothing (no empty placeholder line). The elapsed
    time uses `data-since` so tick() can recount it every second without a
    page reload.
    """
    idle = ""
    if not _worker_alive(conn):
        return idle
    import worker
    try:
        phase = worker.read_phase(conn)
    except Exception:  # noqa: BLE001 - a bad row must not blank the page
        phase = None
    if phase is None:
        return idle
    label = _PHASE_LABELS.get(str(phase["phase"]))
    if label is None:
        return idle

    event_id = phase["event_id"]
    rows = _query(conn, "SELECT source_id, payload FROM events WHERE id = ?",
                  (event_id,))
    if rows:
        source_id = str(rows[0]["source_id"])
        payload = _detail(rows[0]["payload"])
        title = str(payload.get("title") or "").strip() or source_id
    else:
        source_id = f"事件 #{event_id}"
        title = source_id
    title = _clip(title, 30)

    since = phase["since"]
    elapsed = max(0.0, (datetime.now(timezone.utc) - since).total_seconds())
    safe_since = html.escape(since.isoformat(), quote=True)
    return (
        '<div class="now">正在处理：'
        f'{html.escape(source_id)}「{html.escape(title)}」· '
        f'{html.escape(label)} · '
        f'<span data-since="{safe_since}" title="{safe_since}">'
        f'{html.escape(_elapsed_text(elapsed))}</span></div>'
    )


_FLOW_STEPS = (
    ("claim", "领取"),
    ("prompt", "修改"),
    ("checks", "自检"),
    ("approval", "提 PR"),
    ("done", "完成"),
)


def _flow_elapsed_text(seconds: float) -> str:
    seconds = max(0.0, seconds)
    if seconds < 60:
        return f"已 {int(seconds)} 秒"
    if seconds < 3600:
        return f"已 {seconds / 60:.1f} 分钟"
    return f"已 {seconds / 3600:.1f} 小时"


def _flow_track_html(event_id: int, phase_name: str, since: datetime,
                     elapsed_text: str) -> str:
    """One attempt's compact 5-step stepper, with its own header row."""
    all_done = phase_name == "done"
    keys = [key for key, _ in _FLOW_STEPS]
    current_index = keys.index(phase_name) if phase_name in keys else None
    parts = []
    for index, (_key, label) in enumerate(_FLOW_STEPS):
        if all_done or (current_index is not None and index < current_index):
            cls = "flow-step done"
        elif current_index is not None and index == current_index:
            cls = "flow-step current"
        else:
            cls = "flow-step"
        current_attr = ' aria-current="step"' if cls == "flow-step current" else ""
        parts.append(
            f'<div class="{cls}"{current_attr}>'
            '<span class="flow-dot"></span>'
            f'<span class="flow-label">{html.escape(label)}</span></div>'
        )
        if index < len(_FLOW_STEPS) - 1:
            if all_done or (current_index is not None and index < current_index):
                line_cls = "flow-line done"
            else:
                line_cls = "flow-line"
            parts.append(f'<span class="{line_cls}" aria-hidden="true"></span>')

    safe_since = html.escape(since.isoformat(), quote=True)
    eid = int(event_id)
    return (
        '<div class="flow-attempt" role="listitem">'
        '<div class="flow-attempt-head">'
        f'<a class="flow-event" href="/event?id={eid}">事件 #{eid}</a>'
        f'<span class="flow-elapsed" data-since="{safe_since}" '
        f'title="{safe_since}">{html.escape(elapsed_text)}</span>'
        '</div>'
        f'<div class="flow-track" role="group" aria-label="事件 #{eid} 流程">'
        + "".join(parts) +
        '</div></div>'
    )


def _flow_html(conn: sqlite3.Connection | None) -> str:
    """「流程」card: one live stepper per concurrent attempt (max 3).

    Reads meta `worker:phase` as a list (old single-dict values still parse as
    one). Attempts missing, done-expired, or older than `worker.phase_timeout`
    are skipped; when none remain the card keeps the one-line 空闲 state.
    """
    valid: list[tuple[dict, float]] = []
    if _worker_alive(conn):
        import worker
        try:
            phases = worker.read_phases(conn)
        except Exception:  # noqa: BLE001 - a bad row must not blank the card
            phases = []
        for phase in sorted(phases, key=lambda p: p["event_id"]):
            name = str(phase["phase"])
            if name not in dict(_FLOW_STEPS):
                continue
            since = phase["since"]
            age = max(0.0, (datetime.now(timezone.utc) - since).total_seconds())
            try:
                expired = age > worker.phase_timeout(name)
            except Exception:  # noqa: BLE001
                expired = False
            if not expired:
                valid.append((phase, age))
            if len(valid) >= 3:
                break

    if not valid:
        idle_parts = []
        for index, (_key, label) in enumerate(_FLOW_STEPS):
            idle_parts.append(
                '<div class="flow-idle-step">'
                '<span class="flow-idle-dot"></span>'
                f'<span class="flow-label">{html.escape(label)}</span></div>'
            )
            if index < len(_FLOW_STEPS) - 1:
                idle_parts.append(
                    '<span class="flow-idle-line" aria-hidden="true"></span>')
        return (
            '<section class="panel" id="flow">\n'
            '<div class="panel-head flow-head">\n'
            '<h2>流程</h2>\n'
            '<span class="flow-meta">空闲</span>\n'
            '</div>\n'
            '<div class="body flow-body">\n'
            '<div class="flow-idle" role="group" '
            'aria-label="流程空闲：领取 · 修改 · 自检 · 提 PR · 完成">'
            + "".join(idle_parts) +
            '</div>\n'
            '</div>\n'
            '</section>'
        )

    tracks = []
    for phase, age in valid:
        tracks.append(_flow_track_html(
            phase["event_id"], str(phase["phase"]), phase["since"],
            _flow_elapsed_text(age)))
    if len(valid) == 1:
        phase, age = valid[0]
        name = str(phase["phase"])
        elapsed = _flow_elapsed_text(age)
        if name == "done":
            meta = f"事件 #{phase['event_id']} · 完成"
            track_label = "流程进度：全部完成"
        else:
            meta = f"事件 #{phase['event_id']} · {elapsed}"
            track_label = f"流程进度：当前 {dict(_FLOW_STEPS)[name]}"
    else:
        meta = f"{len(valid)} 个尝试进行中"
        track_label = f"流程进度：{len(valid)} 个尝试进行中"
    return (
        '<section class="panel" id="flow">\n'
        '<div class="panel-head flow-head">\n'
        '<h2>流程</h2>\n'
        f'<span class="flow-meta">{html.escape(meta)}</span>\n'
        '</div>\n'
        '<div class="body flow-body">\n'
        '<div class="flow-tracks" role="list" '
        f'aria-label="{html.escape(track_label, quote=True)}">'
        + "".join(tracks) +
        '</div>\n'
        '</div>\n'
        '</section>'
    )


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
        return "失败", "fail"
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
    if url:
        match = _PR_NUMBER.search(url)
        anchor = f"PR #{match.group(1)}" if match else "PR"
        safe_url = html.escape(url, quote=True)
        pr_html = f'<span class="pr" title="{safe_url}">{html.escape(anchor)}</span>'
    else:
        pr_html = '<span class="pr none">—</span>'

    sub = source_id
    if "#" in source_id:
        sub = f"issue #{source_id.rsplit('#', 1)[-1]}"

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
        f'<a class="{row_cls}" href="/event?id={row["id"]}">'
        f'<span><span class="badge {badge_cls}">{html.escape(badge_text)}</span></span>'
        f'<span><div class="title" title="{html.escape(title, quote=True)}">'
        f'{html.escape(title)}</div>'
        f'<div class="sub">{html.escape(sub)}</div></span>'
        f'{pr_html}'
        f"{time_html}"
        "</a>"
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
    """Last-12-month PR calendar: 53 week columns x 7 weekday rows."""
    today_local = today or datetime.now().astimezone().date()
    weeks = 53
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

    month_labels = []
    y, m = grid_start.year, grid_start.month
    last_col = 0
    while (y, m) <= (today_local.year, today_local.month):
        first = date(y, m, 1)
        if first >= grid_start:
            col = (first - grid_start).days // 7 + 1
            if col > last_col:
                month_labels.append(
                    f'<span class="heat-month" '
                    f'style="grid-column:{col} / span 1">{m}月</span>'
                )
                last_col = col
        m += 1
        if m > 12:
            y, m = y + 1, 1

    weekday_labels = "".join(
        f'<span style="grid-row:{index + 1}">{label}</span>'
        for index, label in ((0, "一"), (2, "三"), (4, "五"))
    )
    legend_cells = "".join(
        f'<span class="heat-cell lv{i}"></span>' for i in range(5)
    )
    return (
        '<div class="heat-wrap">'
        f'<div class="heat-cal" style="--weeks:{weeks}">'
        f'<div class="heat-months" aria-hidden="true">{"".join(month_labels)}</div>'
        '<div class="heat-body-row">'
        f'<div class="heat-weekdays" aria-hidden="true">{weekday_labels}</div>'
        f'<div class="heat-grid">{"".join(cells)}</div>'
        '</div>'
        '</div>'
        '</div>'
        '<div class="heat-side">'
        f'<div class="heat-legend">少 {legend_cells} 多</div>'
        '</div>'
    )


def _merge_tile_html(conn: sqlite3.Connection | None) -> str:
    """「待你合 PR」KPI tile: PRs still open per meta `github:pr_states`."""
    pr_states, fetched_at = _pr_state_data(conn)
    if fetched_at is None and not pr_states:
        return ('<div class="tile t-merge" id="merge">'
                '<a class="tile-link" href="/prs" aria-label="查看全部 PR"></a>'
                '<div class="k">待你合 PR</div>'
                '<div class="v">0</div>'
                '<p class="empty">还没有 PR 状态（等下次 poll）</p>'
                '<div class="s muted more">查看全部</div></div>')

    age_html = ""
    age_text = ""
    stale = False
    safe_fetched = ""
    if fetched_at is not None:
        age = max(0.0, (datetime.now(timezone.utc) - fetched_at).total_seconds())
        stale = age > PR_STATES_STALE.total_seconds()
        age_text = _relative_time(fetched_at) + (" · 可能已旧" if stale else "")
        cls = "pr-age stale" if stale else "pr-age"
        safe_fetched = html.escape(fetched_at.isoformat(), quote=True)
        age_html = (f'<div class="s muted {cls}" data-fetched="{safe_fetched}">'
                    f'PR 状态更新于 <span class="pr-age-text">'
                    f'{html.escape(age_text)}</span></div>')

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
            ts, number = max(timed)
            local = ts.astimezone()
            today_local = datetime.now().astimezone().date()
            when = (local.strftime("%H:%M") if local.date() == today_local
                    else local.strftime("%m-%d"))
            latest_merged = (f'<div class="s muted">最近合并：PR #{number} · '
                             f'{when}</div>')
        else:
            latest_merged = (f'<div class="s muted">最近合并：PR #{merged_nums[0]}'
                             '</div>')

    if open_nums:
        return (
            '<div class="tile t-merge waiting" id="merge">\n'
            '<a class="tile-link" href="/prs" aria-label="查看全部 PR"></a>\n'
            '<div class="k">待你合 PR</div>\n'
            f'<div class="v">{len(open_nums)}</div>\n'
            f'{age_html}\n'
            + "\n".join(lines) + "\n" + latest_merged +
            '\n<div class="s muted more">查看全部</div>\n</div>'
        )
    return (
        '<div class="tile t-merge" id="merge">\n'
        '<a class="tile-link" href="/prs" aria-label="查看全部 PR"></a>\n'
        '<div class="k">待你合 PR</div>\n'
        '<div class="v">0</div>\n'
        '<div class="s">PR 都合了</div>\n'
        f'{age_html}\n'
        f'{latest_merged}\n'
        '<div class="s muted more">查看全部</div>\n'
        '</div>'
    )


def _spend_tile_html(conn: sqlite3.Connection | None) -> str:
    if conn is None:
        return ('<div class="tile t-spend" id="spend">'
                '<a class="tile-link" href="/spend" aria-label="查看花费历史"></a>'
                '<div class="k">今日花费</div>'
                '<p class="empty">（数据库不存在或无法只读打开）</p>'
                '<div class="s muted more">查看明细</div></div>')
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
    points = []
    count = len(days)
    for i, day in enumerate(days):
        x = 0.0 if count <= 1 else i * 260.0 / (count - 1)
        if peak > 0:
            y = 36.0 - 32.0 * (by_day[day] / peak)
        else:
            y = 36.0
        points.append((x, y))
    line_d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in points)
    area_d = line_d + " L260,40 L0,40 Z"
    last_y = points[-1][1]
    svg = (
        '<svg class="spark" viewBox="0 0 260 40" preserveAspectRatio="none">'
        '<defs><linearGradient id="sg" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0" style="stop-color:var(--accent)" stop-opacity=".15"/>'
        '<stop offset="1" style="stop-color:var(--accent)" stop-opacity="0"/>'
        '</linearGradient></defs>'
        f'<path d="{area_d}" fill="url(#sg)"/>'
        f'<path d="{line_d}" fill="none" style="stroke:var(--accent)" stroke-width="1.6"/>'
        f'<circle cx="260" cy="{last_y:.1f}" r="3" style="fill:var(--accent)"/>'
        '</svg>'
    )
    return (
        '<div class="tile t-spend" id="spend">\n'
        '<a class="tile-link" href="/spend" aria-label="查看花费历史"></a>\n'
        '<div class="k">今日花费</div>\n'
        f'<div class="v">¥{spent * rate:.2f} '
        f'<span class="u">≈ ${spent:.2f}</span> '
        f'<span class="u">/ {html.escape(cap_text)} 上限</span></div>\n'
        f'<div class="progress"><i style="width:{pct:.1f}%"></i></div>\n'
        f'<div class="s">{calls} 次调用 · {html.escape(tokens)} tokens · '
        f'近 7 天 ¥{week_cost * rate:.2f}</div>\n'
        f'{svg}\n'
        '<div class="s muted more">查看明细</div>\n'
        '</div>'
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


def _decisions_html(conn: sqlite3.Connection | None) -> str:
    """30-day decision stacked bar: auto / human-approved / rejected counts."""
    bar = _decision_bar_html(conn)
    if bar.startswith("<p "):
        return bar
    return bar + '<a class="panel-more dec-more" href="/approvals">查看全部</a>'


def _failures_html(conn: sqlite3.Connection | None) -> str:
    """30-day failed-event count plus the newest failure, with a /events link."""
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
    if total == 0:
        return '<p class="empty">（暂无失败）</p>'
    row, ts = recent_rows[0]
    source = str(row["source_id"] or "").strip()
    if not source:
        error = str(row["error"] or "").strip()
        source = error.splitlines()[0] if error else "（无错误信息）"
    source = _clip(source, 24)
    when = ts.astimezone().strftime("%m-%d")
    recent = (
        f'<div class="fail-recent" title="{html.escape(source, quote=True)}">'
        f'最近：{html.escape(when)} {html.escape(source)}</div>'
    )
    return (
        '<div class="fail-stat">'
        f'<div class="v">{total}</div>'
        f'{recent}'
        '<a class="panel-more fail-more" href="/events?st=failed">查看全部</a>'
        '</div>'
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


def _alarm_html(conn: sqlite3.Connection | None) -> str:
    row = _latest_alarm(conn)
    if row is None:
        return '<p class="empty">无</p>'
    payload = _detail(row["payload"])
    title = str(payload.get("title") or "").strip() or str(row["source_id"])
    raw_ts = str(row["updated_at"])
    ts = _parse_ts(raw_ts)
    when = _short_local(ts) if ts is not None else raw_ts
    recovered = _alarm_recovered(conn, row)
    if recovered:
        day = ts.astimezone().strftime("%m-%d") if ts is not None else raw_ts
        line = f"无未恢复告警 · 上次告警：{title} · {day}"
        return (
            '<div class="alarm recovered">'
            f'<div class="alarm-line" title="{html.escape(line, quote=True)}">'
            f'无未恢复告警 · 上次告警：{html.escape(title)} · '
            f'{html.escape(day)}</div>'
            '</div>'
        )
    return (
        '<div class="alarm open">'
        f'<div class="alarm-title">{html.escape(title)}</div>'
        f'<div class="t">{html.escape(when)} · 最近一条</div>'
        "</div>"
    )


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


_INBOX_SOURCES = ("github_issue", "manual", "self_alarm")


def _inbox_panel_html(conn: sqlite3.Connection | None) -> str:
    """Pending-queue panel: newest 5 due-first events plus per-source counts."""
    count_rows = _query(
        conn,
        "SELECT source_type, COUNT(*) AS c FROM events "
        "WHERE status='pending' GROUP BY source_type",
    )
    counts = {str(r["source_type"]): int(r["c"]) for r in count_rows}
    order = list(_INBOX_SOURCES) + sorted(
        k for k in counts if k not in _INBOX_SOURCES
    )
    counts_text = " · ".join(
        f"{html.escape(src)} {counts.get(src, 0)}" for src in order
    )
    rows = _query(
        conn,
        "SELECT id, source_type, source_id, payload, due_at, created_at "
        "FROM events WHERE status='pending' "
        "ORDER BY COALESCE(due_at,''), id LIMIT 5",
    )
    if not rows:
        body = '<p class="empty">队列空了</p>'
    else:
        items = []
        now = datetime.now(timezone.utc)
        for row in rows:
            source = str(row["source_type"] or "")
            payload = _detail(row["payload"])
            title = str(payload.get("title") or "").strip() or str(row["source_id"] or "")
            sub = ""
            if source == "github_issue":
                raw_source = str(row["source_id"] or "")
                number = payload.get("number")
                if number is None and "#" in raw_source:
                    number = raw_source.rsplit("#", 1)[-1]
                if number is not None:
                    sub = f'<span class="io-sub">issue #{html.escape(str(number))}</span>'
            created = _parse_ts(row["created_at"])
            if created is not None:
                safe_raw = html.escape(str(row["created_at"]), quote=True)
                enq = (
                    f'入队 <time datetime="{safe_raw}" data-rel '
                    f'title="{html.escape(_local_time(row["created_at"]) or str(row["created_at"]), quote=True)}">'
                    f'{html.escape(_relative_time(created))}</time>'
                )
            else:
                enq = "入队 —"
            due = _parse_ts(row["due_at"])
            if due is not None and due > now:
                due_html = f'<span class="io-due">⏰ {due.astimezone().strftime("%H:%M")}</span>'
            else:
                due_html = '<span class="io-due none">—</span>'
            items.append(
                f'<a class="io-row" href="/event?id={row["id"]}">'
                f'<span class="io-id">#{row["id"]}</span>'
                f'<span class="io-main"><span class="io-title" '
                f'title="{html.escape(title, quote=True)}">{html.escape(_clip(title, 60))}</span>'
                f'{sub}</span>'
                f'<span class="io-when">{enq}</span>'
                f'{due_html}'
                '</a>'
            )
        body = "\n".join(items)
    return (
        '<section class="panel" id="inbox">\n'
        '<div class="panel-head">\n'
        '<h2>Inbox · 待领</h2>\n'
        f'<span class="io-counts">{html.escape(counts_text)}</span>\n'
        '</div>\n'
        f'<div class="body">\n{body}\n</div>\n'
        '</section>'
    )


_OUTBOX_BADGES = {
    "sent": ("sent", "已发"),
    "queued": ("queued", "排队"),
    "failed": ("failed", "失败"),
    "throttled": ("throttled", "限流"),
}


def _outbox_panel_html(conn: sqlite3.Connection | None) -> str:
    """Delivery panel: unsent first, newest 5, with status counts."""
    count_rows = _query(
        conn,
        "SELECT status, COUNT(*) AS c FROM deliveries GROUP BY status",
    )
    counts = {str(r["status"]): int(r["c"]) for r in count_rows}
    counts_text = " · ".join(
        f"{st} {counts.get(st, 0)}" for st in ("sent", "queued", "failed")
    )
    if counts.get("throttled"):
        counts_text += f" · throttled {counts['throttled']}"
    rows = _query(
        conn,
        "SELECT id, event_id, body, status, attempts, created_at "
        "FROM deliveries ORDER BY (status='sent'), id DESC LIMIT 5",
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
                    f'<time class="io-when" datetime="{safe_raw}" data-rel '
                    f'title="{html.escape(_local_time(row["created_at"]) or str(row["created_at"]), quote=True)}">'
                    f'{html.escape(_relative_time(created))}</time>'
                )
            else:
                when = '<span class="io-when">—</span>'
            event_html = ""
            if row["event_id"] is not None:
                event_html = (
                    f'<a class="io-event" href="/event?id={row["event_id"]}">'
                    f'#{row["event_id"]}</a>'
                )
            items.append(
                '<div class="io-row outbox-row">'
                f'<span class="badge {badge_cls}">{html.escape(badge_text)}</span>'
                f'{when}'
                f'<span class="io-body" title="{html.escape(raw_body, quote=True)}">'
                f'{html.escape(_clip(raw_body, 80))}</span>'
                f'{event_html}'
                '</div>'
            )
        body = "\n".join(items)
    return (
        '<section class="panel" id="outbox">\n'
        '<div class="panel-head">\n'
        '<h2>Outbox</h2>\n'
        f'<span class="io-counts">{html.escape(counts_text)}</span>\n'
        '</div>\n'
        f'<div class="body">\n{body}\n</div>\n'
        '</section>'
    )


def _subpage_html(title: str, body: str, head_right: str = "",
                  crumb: bool = False, main_class: str = "",
                  active: str = "", conn=None) -> str:
    right = f'<span class="s">{head_right}</span>' if head_right else ""
    main_attr = f' class="{main_class}"' if main_class else ""
    if not active:
        active = {"活动": "events", "花费": "spend",
                  "PR": "prs", "审批": "approvals"}.get(title, "")
    topbar = _topbar_html(active, conn)
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · {html.escape(title)}</title>
<style>{_CSS}</style>
</head>
<body>
{topbar}
<main{main_attr}>
<div class="page-head"><h1>{html.escape(title)}</h1>{right}</div>
{body}
</main>
</body>
</html>
"""
