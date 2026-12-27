"""Reusable HTML widgets: pills, tiles, badges, charts, stacked bars."""
from __future__ import annotations

import html
import math
from datetime import date, datetime, timedelta, timezone

from .data import (
    AUTO_APPROVE_SINCE,
    DECISION_DAYS,
    PROGRESS_LIMIT,
    PR_STATES_STALE,
    _MONTH_PARAM,
    _PR_NUMBER,
    _approval_counts,
    _detail,
    _human_decisions,
    _latest_alarm,
    _pr_inventory,
    _pr_state_data,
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


def _latest_release_html(conn: sqlite3.Connection | None) -> str:
    """「最近放行」: newest approved approval (auto or human) for the KPI tile."""
    rows = _query(
        conn,
        "SELECT detail, decided_at FROM approvals "
        "WHERE status='approved' AND decided_at IS NOT NULL "
        "ORDER BY decided_at DESC, id DESC LIMIT 1",
    )
    if not rows:
        return ""
    detail = _detail(rows[0]["detail"])
    label = "自动" if detail.get("auto_approved_because") else "已批"
    number = detail.get("number")
    if number is not None:
        what = f"#{number}"
    else:
        title = str(detail.get("title") or detail.get("pr_title") or "").strip()
        what = _clip(title, 18) or "（无标题）"
    ts = _parse_ts(rows[0]["decided_at"])
    if ts is not None:
        local = ts.astimezone()
        today_local = datetime.now().astimezone().date()
        when = (local.strftime("%H:%M") if local.date() == today_local
                else local.strftime("%m-%d"))
        tail = f" · {when}"
    else:
        tail = f" · {html.escape(str(rows[0]['decided_at'] or ''))}"
    return (f'<div class="s muted">最近放行：{label} '
            f'{html.escape(what)}{tail}</div>')


def _approve_tile_html(conn: sqlite3.Connection | None) -> str:
    waiting = _query(
        conn,
        "SELECT id, action, detail FROM approvals WHERE status='waiting' ORDER BY id",
    )
    approved, rejected = _approval_counts(conn)
    count = len(waiting)
    cls = "v waiting" if waiting else "v"
    out = [
        '<div class="tile t-approve" id="approve">',
        '<a class="tile-link" href="/approvals" aria-label="查看全部审批"></a>',
        '<div class="k">等待你批准</div>',
        f'<div class="{cls}">{count}</div>',
    ]
    if not waiting:
        out.append('<div class="s">没有等待中的审批</div>')
        out.append(f'<div class="s muted">已批 {approved} · 已拒 {rejected}</div>')
        release = _latest_release_html(conn)
        if release:
            out.append(release)
    else:
        out.append(f'<div class="s muted">已批 {approved} · 已拒 {rejected}</div>')
        for row in waiting:
            detail = _detail(row["detail"])
            title = detail.get("title") or detail.get("pr_title") or "（无标题）"
            aid = row["id"]
            out.append(
                '<div class="need-line">'
                f'#{html.escape(str(aid))} · {html.escape(str(row["action"]))} · '
                f'{html.escape(str(title))}　'
                f'<code>python src/cli.py approve {html.escape(str(aid))}</code>'
                '</div>'
            )
        out.append(
            '<div class="need-hint">批准：'
            '<code>python src/cli.py approve &lt;id&gt;</code>　拒绝：'
            '<code>python src/cli.py reject &lt;id&gt;</code></div>'
        )
    out.append('<div class="s muted more">查看全部 →</div>')
    out.append('</div>')
    return "\n".join(out)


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
    title = str(payload.get("title") or "").strip() or source_id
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
        pr_html = ""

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

    return (
        f'<a class="row progress-row" href="/event?id={row["id"]}">'
        f'<span><span class="badge {badge_cls}">{html.escape(badge_text)}</span></span>'
        f'<span><div class="title" title="{html.escape(title, quote=True)}">'
        f'{html.escape(title)}</div>'
        f'<div class="sub">{html.escape(source_id)}</div></span>'
        f'<span class="pr">{pr_html}</span>'
        '<span class="spacer"></span>'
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


def _resolve_month(raw: str | None, today: date) -> date:
    """First day of the requested YYYY-MM month; bad or future -> this month."""
    current = date(today.year, today.month, 1)
    if raw:
        match = _MONTH_PARAM.match(raw)
        if match:
            try:
                wanted = date(int(match.group(1)), int(match.group(2)), 1)
            except ValueError:
                return current
            if wanted <= current:
                return wanted
    return current


def _month_shift(first: date, delta: int) -> date:
    index = first.year * 12 + (first.month - 1) + delta
    return date(index // 12, index % 12 + 1, 1)


# Rows are Monday..Sunday; only 一/三/五 get a label.
_WEEKDAY_LABELS = ("一", "", "三", "", "五", "", "")


def _pr_heatmap_html(conn: sqlite3.Connection | None,
                     month: date | None = None,
                     today: date | None = None) -> str:
    """Single-month PR calendar: 7 weekday rows x the month's week columns."""
    today_local = today or datetime.now().astimezone().date()
    first = month or date(today_local.year, today_local.month, 1)
    next_first = _month_shift(first, 1)
    last = next_first - timedelta(days=1)
    grid_start = first - timedelta(days=first.weekday())
    grid_end = last + timedelta(days=6 - last.weekday())
    weeks = ((grid_end - grid_start).days + 1) // 7

    counts: dict[date, int] = {}
    seen: set[tuple[date, str]] = set()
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
        if day.year != first.year or day.month != first.month:
            continue
        match = _PR_NUMBER.search(url)
        key = (day, match.group(1) if match else url)
        if key in seen:
            continue
        seen.add(key)
        counts[day] = counts.get(day, 0) + 1

    cells = []
    for week in range(weeks):
        for weekday in range(7):
            day = grid_start + timedelta(days=week * 7 + weekday)
            if day < first or day > last:
                cells.append(
                    '<span class="heat-cell blank" title="" '
                    'aria-hidden="true"></span>'
                )
                continue
            count = counts.get(day, 0)
            level = _heat_level(count)
            tip = f"{day.isoformat()} · {count} 个 PR"
            extra = " future" if day > today_local else ""
            cells.append(
                f'<span class="heat-cell lv{level}{extra}" '
                f'title="{html.escape(tip, quote=True)}"></span>'
            )
    day_labels = "".join(
        f'<span class="heat-day">{label}</span>' for label in _WEEKDAY_LABELS
    )
    total = sum(counts.values())
    peak = max(counts.values()) if counts else 0
    summary = f"本月 {total} 个 PR · 最高 1 天 {peak} 个"
    legend_cells = "".join(
        f'<span class="heat-cell lv{i}"></span>' for i in range(5)
    )
    return (
        '<div class="heat-wrap">'
        '<div class="heat-cal">'
        f'<div class="heat-days">{day_labels}</div>'
        f'<div class="heat-grid">{"".join(cells)}</div>'
        '</div>'
        '</div>'
        '<div class="heat-side">'
        f'<div class="heat-summary">{summary}</div>'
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
                '<div class="s muted more">查看全部 →</div></div>')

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
        what = f"#{issue_number} {title}".strip() if issue_number is not None else title
        inner = (
            f'<span class="pr">PR #{number}</span>'
            + (f'<span class="what"> · {html.escape(what)} · </span>'
               if what else '<span class="what"> · </span>')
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
            '<div class="tile t-merge" id="merge">\n'
            '<a class="tile-link" href="/prs" aria-label="查看全部 PR"></a>\n'
            '<div class="k">待你合 PR</div>\n'
            f'<div class="v">{len(open_nums)}</div>\n'
            f'{age_html}\n'
            + "\n".join(lines) + "\n" + latest_merged +
            '\n<div class="s muted more">查看全部 →</div>\n</div>'
        )
    return (
        '<div class="tile t-merge" id="merge">\n'
        '<a class="tile-link" href="/prs" aria-label="查看全部 PR"></a>\n'
        '<div class="k">待你合 PR</div>\n'
        '<div class="v">0</div>\n'
        '<div class="s">PR 都合了</div>\n'
        f'{age_html}\n'
        f'{latest_merged}\n'
        '<div class="s muted more">查看全部 →</div>\n'
        '</div>'
    )


def _acceptance_tile_html(conn: sqlite3.Connection | None,
                          today: date | None = None) -> str:
    """「验收目标」KPI tile: 30-day human-decision budget (#222, #230)."""
    if today is None:
        today = datetime.now().astimezone().date()
    start = datetime.strptime(AUTO_APPROVE_SINCE, "%Y-%m-%d").date()
    days = max(0, (today - start).days)
    rolling = _human_decisions(conn)
    since_decisions = 0
    if conn is not None:
        try:
            import cli
            start_local = datetime(start.year, start.month, start.day).astimezone()
            since_iso = start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
            since_decisions = cli._human_decision_count(conn, since_iso)
        except Exception:  # noqa: BLE001
            since_decisions = 0
    pre_launch = max(0, rolling - since_decisions)
    met = since_decisions <= 10 and days >= 30
    radius = 22
    circumference = 2 * math.pi * radius
    frac = max(0.0, min(1.0, days / 30.0))
    offset = circumference * (1.0 - frac)
    ring_label = f"{min(days, 30)}/30"
    if days < 30:
        span = f"第 {days} / 30 天 · 距窗口满还有 {30 - days} 天"
    else:
        span = f"第 {min(days, 30)} / 30 天"
    if pre_launch == rolling:
        debt = f"滚动 30 天 {rolling} 次为上线前旧账"
    else:
        debt = f"滚动 30 天 {rolling} 次（上线前旧账 {pre_launch} 次）"
    if met:
        status = '<div class="s ok">已达标</div>'
    elif days >= 30:
        status = '<div class="s muted">未达标</div>'
    else:
        status = ""
    return (
        '<div class="tile t-target" id="acceptance">\n'
        '<div class="tiles-head">\n'
        '<div>\n'
        '<div class="k">验收目标</div>\n'
        f'<div class="v">{since_decisions} '
        '<span class="u">次人工决定</span></div>\n'
        '</div>\n'
        '<svg class="ring" width="56" height="56" viewBox="0 0 56 56">'
        f'<circle cx="28" cy="28" r="{radius}" fill="none" '
        'stroke="#1d2836" stroke-width="5"/>'
        f'<circle cx="28" cy="28" r="{radius}" fill="none" '
        'stroke="#e3b341" stroke-width="5" stroke-linecap="round" '
        f'stroke-dasharray="{circumference:.1f}" '
        f'stroke-dashoffset="{offset:.1f}" transform="rotate(-90 28 28)"/>'
        f'<text x="28" y="32" text-anchor="middle">{ring_label}</text>'
        '</svg>\n'
        '</div>\n'
        '<div class="s">30 天目标 ≤ 10 次</div>\n'
        f'<div class="s muted">{html.escape(span)} · {html.escape(debt)}</div>\n'
        f'{status}\n'
        '</div>'
    )


def _spend_tile_html(conn: sqlite3.Connection | None) -> str:
    if conn is None:
        return ('<div class="tile t-spend" id="spend">'
                '<a class="tile-link" href="/spend" aria-label="查看花费历史"></a>'
                '<div class="k">今日花费</div>'
                '<p class="empty">（数据库不存在或无法只读打开）</p>'
                '<div class="s muted more">查看历史 →</div></div>')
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
        '<stop offset="0" stop-color="#58a6ff" stop-opacity=".38"/>'
        '<stop offset="1" stop-color="#58a6ff" stop-opacity="0"/>'
        '</linearGradient></defs>'
        f'<path d="{area_d}" fill="url(#sg)"/>'
        f'<path d="{line_d}" fill="none" stroke="#58a6ff" stroke-width="1.6"/>'
        f'<circle cx="260" cy="{last_y:.1f}" r="3" fill="#58a6ff"/>'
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
        '<div class="s muted more">查看历史 →</div>\n'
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
        f'<div class="dec-legend">自动 {auto} · 人批 {human} · 驳回 {rejected}</div>'
    )


def _decisions_html(conn: sqlite3.Connection | None) -> str:
    """30-day decision stacked bar: auto / human-approved / rejected counts."""
    bar = _decision_bar_html(conn)
    if bar.startswith("<p "):
        return bar
    return bar + '<a class="panel-more dec-more" href="/approvals">查看全部 →</a>'


def _failures_html(conn: sqlite3.Connection | None) -> str:
    """Failed-event count plus the newest failure, with a /events?st=failed link."""
    rows = _query(
        conn,
        "SELECT COUNT(*) AS c FROM events WHERE status='failed'",
    )
    total = int(rows[0]["c"]) if rows else 0
    if total == 0:
        return '<p class="empty">（暂无失败）</p>'
    latest_rows = _query(
        conn,
        "SELECT id, source_id, error, updated_at FROM events "
        "WHERE status='failed' ORDER BY updated_at DESC, id DESC LIMIT 1",
    )
    recent = ""
    if latest_rows:
        row = latest_rows[0]
        source = str(row["source_id"] or "").strip()
        if not source:
            error = str(row["error"] or "").strip()
            source = error.splitlines()[0] if error else "（无错误信息）"
        source = _clip(source, 24)
        raw_ts = str(row["updated_at"])
        ts = _parse_ts(raw_ts)
        when = ts.astimezone().strftime("%m-%d") if ts is not None else raw_ts
        recent = (
            f'<div class="fail-recent" title="{html.escape(source, quote=True)}">'
            f'最近：{html.escape(when)} {html.escape(source)}</div>'
        )
    return (
        '<div class="fail-stat">'
        f'<div class="v">{total}</div>'
        f'{recent}'
        '<a class="panel-more fail-more" href="/events?st=failed">查看全部 →</a>'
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
    cls = "alarm recovered" if recovered else "alarm open"
    state = '<span class="alarm-state">已恢复</span>' if recovered else ""
    return (
        f'<div class="{cls}">'
        f'<div class="alarm-title">{html.escape(title)}{state}</div>'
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


def _subpage_html(title: str, body: str, head_right: str = "") -> str:
    right = f'<span class="s">{head_right}</span>' if head_right else ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · {html.escape(title)}</title>
<style>{_CSS}</style>
</head>
<body>
<main>
<p class="back"><a href="/">← 看板</a></p>
<div class="page-head"><h1>{html.escape(title)}</h1>{right}</div>
{body}
</main>
</body>
</html>
"""
