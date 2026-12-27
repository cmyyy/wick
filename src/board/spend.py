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

    def tile_html(label: str, row) -> str:
        usd = float(row["cost"] or 0)
        return (
            '<div class="tile t-spend">'
            f'<div class="k">{html.escape(label)}</div>'
            f'<div class="v">{_cny(usd, rate)}</div>'
            f'<div class="s muted">≈ ${usd:.2f}</div>'
            '</div>')

    daily_avg = {"cost": float(month["cost"] or 0) / 30}
    summary_body = "".join((
        tile_html("今日", today),
        tile_html("近 7 天", week),
        tile_html("近 30 天", month),
        tile_html("日均", daily_avg),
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
            cls = f"spend-bar zero{today_cls}"
            style = "height:2px"
        tip = f"{day:%m-%d} · {_cny(cost, rate)} · {calls} 次调用"
        bars.append(
            f'<div class="spend-day" title="{html.escape(tip, quote=True)}">'
            f'<span class="{cls}" style="{style}"></span></div>')
        tick = f"{day:%m-%d}" if idx % tick_step == 0 else ""
        ticks.append(f'<span class="spend-tick">{tick}</span>')
    chart_html = (
        '<div class="spend-chart">'
        f'<div class="spend-bars">{"".join(bars)}</div>'
        f'<div class="spend-axis">{"".join(ticks)}</div>'
        '</div>')

    daily_rows = []
    for day in sorted(by_day, reverse=True):
        bucket = by_day[day]
        if bucket["cost"] <= 0:
            continue
        daily_rows.append(
            '<tr>'
            f'<td>{day}</td>'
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
            '</table>')
    else:
        daily_body = '<p class="empty">（最近窗口内暂无花费）</p>'

    top_rows = _query(
        conn,
        "SELECT id, source_id, payload, cost_usd FROM events "
        "WHERE status IN ('done','failed') AND cost_usd IS NOT NULL AND cost_usd > 0 "
        "ORDER BY cost_usd DESC, id DESC LIMIT 10",
    )
    top_html = []
    for row in top_rows:
        usd = float(row["cost_usd"] or 0)
        payload = _detail(row["payload"])
        number = payload.get("number")
        label = f"#{number}" if number is not None else f"#{row['id']}"
        title = str(payload.get("title") or row["source_id"] or "（无标题）").strip()
        title = _clip(title, 40)
        inner = (
            f'<span class="row-main">{_cny(usd, rate)} '
            f'<span class="u">≈ ${usd:.2f}</span> · '
            f'{html.escape(label)} · {html.escape(title)}</span>')
        top_html.append(
            f'<a class="list-row" href="/event?id={row["id"]}">{inner}</a>')
    top_body = "\n".join(top_html) if top_html else \
        '<p class="empty">（暂无花费记录）</p>'

    chips = "".join(
        '<a' + (' class="on"' if d == days else '')
        + f' href="/spend?days={d}">{d} 天</a>'
        for d in (7, 30, 90))
    body = (
        '<div class="stack">'
        f'<div class="chips spend-chips">{chips}</div>'
        '<section class="panel" id="spend-summary"><h2>汇总</h2>'
        f'<div class="body"><div class="tiles spend-tiles">{summary_body}</div></div></section>'
        f'<section class="panel"><h2>每日花费 · 最近 {days} 天</h2>'
        f'<div class="body">{chart_html}</div></section>'
        f'<section class="panel"><h2>逐日 · 最近 {days} 天</h2>'
        f'<div class="body">{daily_body}</div></section>'
        '<section class="panel"><h2>最贵 10 个事件</h2>'
        f'<div class="body">{top_body}</div></section>'
        '</div>'
    )
    return _subpage_html(
        "花费", body, f"{day_list[0]:%m-%d} ~ {day_list[-1]:%m-%d}")


def render_spend_page(db_path: Path | str, days: int = 30) -> str:
    if days not in (7, 30, 90):
        days = 30
    conn = connect_ro(Path(db_path))
    try:
        return _spend_page_html(conn, days)
    finally:
        if conn is not None:
            conn.close()
