"""`/spend` page."""
from __future__ import annotations

import html
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .data import _detail, _query, connect_ro
from .detail import _tokens_text
from .fmt import _clip, _cny, _parse_ts, _usd_cny_rate
from .widgets import _subpage_html

def _spend_page_html(conn: sqlite3.Connection | None, days: int = 30) -> str:
    if days not in (7, 30, 90):
        days = 30
    import db
    rate = _usd_cny_rate()
    now = datetime.now(timezone.utc)

    def window(cutoff: str):
        if conn is None:
            return {"cost": 0.0, "calls": 0, "tokens": 0, "runs": 0}
        try:
            return db.spend_since(conn, cutoff)
        except sqlite3.Error:
            return {"cost": 0.0, "calls": 0, "tokens": 0, "runs": 0}

    today = window(db.day_cutoff())
    week = window((now - timedelta(days=7)).isoformat(timespec="seconds"))
    month = window((now - timedelta(days=30)).isoformat(timespec="seconds"))

    budget_note = ""
    if conn is not None:
        try:
            import worker
            bstate = worker.budget_state(conn)
            if bstate["override"]:
                budget_note = ('<p class="spend-note">今日已人工放行'
                               '（明天零点恢复限制）</p>')
            elif bstate["halted"]:
                budget_note = ('<p class="spend-note">预算已用完：已暂停领活，'
                               'python src/cli.py budget --continue 可放行今天</p>')
        except Exception:  # noqa: BLE001 - a hint must never break the page
            budget_note = ""

    def tile_html(label: str, row) -> str:
        usd = float(row["cost"] or 0)
        return (
            f'<section class="card span-3 t-spend" title="{_cny(usd, rate)}">'
            f'<div class="k">{html.escape(label)}</div>'
            f'<div class="v">{_cny(usd, rate)}</div>'
            '</section>')

    daily_avg = float(month["cost"] or 0) / 30
    total = window("2000-01-01T00:00:00+00:00")
    summary_body = "".join((
        tile_html("今日", today),
        tile_html("近 7 天", week),
        tile_html("近 30 天", month),
        tile_html("累计总花费", total),
    ))

    today_local = now.astimezone().date()
    day_list = [today_local - timedelta(days=i) for i in range(days - 1, -1, -1)]
    start_local = datetime.combine(day_list[0], datetime.min.time()).astimezone()
    daily_cutoff = start_local.astimezone(timezone.utc).isoformat(timespec="seconds")
    by_day: dict[str, dict] = {}
    if conn is not None:
        rows = _query(
            conn,
            "SELECT id, updated_at, cost_usd, api_calls, total_tokens FROM events "
            "WHERE status IN ('done','failed') AND updated_at >= ? "
            "ORDER BY updated_at DESC, id DESC",
            (daily_cutoff,),
        )
        for row in rows:
            ts = _parse_ts(row["updated_at"])
            if ts is None:
                continue
            day = ts.astimezone().date().isoformat()
            bucket = by_day.setdefault(day, {"cost": 0.0, "calls": 0, "tokens": 0})
            bucket["cost"] += float(row["cost_usd"] or 0)
            bucket["calls"] += int(row["api_calls"] or 0)
            bucket["tokens"] += int(row["total_tokens"] or 0)

    day_costs = [float(by_day.get(day.isoformat(), {}).get("cost", 0.0))
                 for day in day_list]
    max_cost = max(day_costs) if day_costs else 0.0
    nonzero = [i for i, cost in enumerate(day_costs) if cost > 0]
    nonzero.sort(key=lambda i: day_costs[i], reverse=True)
    peak_idx = nonzero[0] if nonzero else -1
    second_idx = nonzero[1] if len(nonzero) > 1 else -1
    bars = []
    ticks = []
    tick_step = max(1, days // 6)
    for idx, day in enumerate(day_list):
        bucket = by_day.get(day.isoformat(), {"cost": 0.0, "calls": 0, "tokens": 0})
        cost = float(bucket.get("cost", 0.0))
        calls = int(bucket.get("calls", 0))
        today_cls = " today" if day == today_local else ""
        if cost > 0 and max_cost > 0:
            height = max(4.0, cost * 100.0 / max_cost)
            cls = f"spend-bar{today_cls}"
            style = f"height:{height:.1f}%"
        else:
            height = 0.0
            cls = f"spend-bar zero{today_cls}"
            style = "height:2px"
        tip = f"{day:%m-%d} · {_cny(cost, rate)} · {calls} 次调用"
        peak_html = ""
        if idx == peak_idx and max_cost > 0:
            peak_html = (f'<span class="spend-peak">'
                         f'{html.escape(_cny(max_cost, rate))}</span>')
        elif idx == second_idx and cost > 0:
            peak_html = (
                f'<span class="spend-peak second" '
                f'style="bottom:calc({height:.1f}% + 6px)">'
                f'{html.escape(_cny(cost, rate))}</span>')
        bars.append(
            f'<div class="spend-day" title="{html.escape(tip, quote=True)}">'
            f'{peak_html}'
            f'<span class="{cls}" style="{style}"></span></div>')
        tick = (f"{day:%m-%d}"
                if idx % tick_step == 0 or idx == len(day_list) - 1 else "")
        ticks.append(f'<span class="spend-tick">{tick}</span>')
    mid2 = _cny(max_cost * 2 / 3, rate)
    mid1 = _cny(max_cost / 3, rate)
    chart_html = (
        '<div class="spend-chart">'
        '<div class="spend-plot">'
        '<div class="spend-yaxis">'
        f'<span class="spend-ymax">{html.escape(_cny(max_cost, rate))}</span>'
        f'<span class="spend-ymid">{html.escape(mid2)}</span>'
        f'<span class="spend-ymid">{html.escape(mid1)}</span>'
        '<span class="spend-yunit">元</span></div>'
        '<div class="spend-bars-wrap">'
        '<div class="spend-bars">'
        '<div class="spend-grid" aria-hidden="true">'
        '<span class="spend-gridline" style="bottom:66.7%"></span>'
        '<span class="spend-gridline" style="bottom:33.3%"></span>'
        '</div>'
        f'{"".join(bars)}'
        '</div>'
        f'<div class="spend-axis">{"".join(ticks)}</div>'
        '</div>'
        '</div>'
        '</div>')

    daily_rows = []
    for day in sorted(by_day, reverse=True):
        bucket = by_day[day]
        if bucket["cost"] <= 0:
            continue
        daily_rows.append(
            '<tr>'
            f'<td>{day[5:]}</td>'
            f'<td class="num">{_cny(bucket["cost"], rate)}</td>'
            f'<td class="num">{bucket["calls"]:,}</td>'
            f'<td class="num" title="{bucket["tokens"]:,}">'
            f'{html.escape(_tokens_text(bucket["tokens"]))}</td>'
            '</tr>')
    if daily_rows:
        daily_body = (
            '<table class="spend-table">'
            '<thead><tr><th>日期</th><th class="num">花费</th>'
            '<th class="num">调用</th><th class="num">Tokens</th></tr></thead>'
            f'<tbody>{"".join(daily_rows)}</tbody>'
            '</table>'
            f'<p class="spend-note">仅显示有花费的 {len(daily_rows)} 天</p>')
    else:
        daily_body = '<p class="empty">无记录</p>'

    top_rows = _query(
        conn,
        "SELECT id, source_id, payload, cost_usd FROM events "
        "WHERE status IN ('done','failed') AND cost_usd IS NOT NULL AND cost_usd > 0 "
        "ORDER BY cost_usd DESC, id DESC LIMIT 10",
    )
    top_html = []
    for rank, row in enumerate(top_rows, 1):
        usd = float(row["cost_usd"] or 0)
        payload = _detail(row["payload"])
        number = payload.get("number")
        label = f"#{number}" if number is not None else (
            f"#{row['id']}" if row["id"] is not None else "—")
        title = str(payload.get("title") or row["source_id"] or "（无标题）").strip()
        title = _clip(title, 40)
        cells = (
            f'<span class="spend-rank">{rank}</span>'
            f'<span class="spend-top-cost">{_cny(usd, rate)}</span>'
            f'<span class="spend-top-issue">{html.escape(label)}</span>'
            f'<span class="spend-top-title" title="{html.escape(title, quote=True)}">'
            f'{html.escape(title)}</span>')
        if row["id"] is not None:
            top_html.append(
                f'<a class="spend-top-row" href="/event?id={row["id"]}">{cells}</a>')
        else:
            top_html.append(f'<div class="spend-top-row">{cells}</div>')
    top_body = "\n".join(top_html) if top_html else \
        '<p class="empty">无记录</p>'

    chips = "".join(
        '<a' + (' class="on"' if d == days else '')
        + f' href="/spend?days={d}">{d} 天</a>'
        for d in (7, 30, 90))
    range_text = f"{day_list[0]:%m-%d} ~ {day_list[-1]:%m-%d}"
    budget_card = (f'<section class="card span-12">{budget_note}</section>'
                   if budget_note else "")
    body = (
        f'{budget_card}'
        f'{summary_body}'
        '<section class="card span-12" id="spend-daily">'
        '<div class="card-head">'
        f'<h2>每日花费 · 近 {days} 天</h2>'
        f'<div class="card-chips"><div class="chips spend-chips">{chips}</div>'
        f'<span class="spend-range">{range_text} · '
        f'日均 {_cny(daily_avg, rate)}</span></div>'
        '</div>'
        f'<div class="body">{chart_html}{daily_body}</div></section>'
        '<section class="card span-12" id="spend-top">'
        '<div class="card-head"><h2>最贵 10 个事件 · 全部时间</h2></div>'
        f'<div class="body">{top_body}</div></section>'
    )
    return _subpage_html("花费", body, active="spend", conn=conn)


def render_spend_page(db_path: Path | str, days: int = 30) -> str:
    if days not in (7, 30, 90):
        days = 30
    conn = connect_ro(Path(db_path))
    try:
        return _spend_page_html(conn, days)
    finally:
        if conn is not None:
            conn.close()
