"""`/` home page."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from .data import DECISION_DAYS, PROGRESS_LIMIT, connect_ro
from .theme import _CSS, _SCRIPT
from .widgets import (
    _acceptance_tile_html,
    _alarm_banner_html,
    _alarm_html,
    _approve_tile_html,
    _decisions_html,
    _failures_html,
    _heartbeat_pill_html,
    _merge_tile_html,
    _month_shift,
    _now_html,
    _poll_pill_html,
    _pr_heatmap_html,
    _progress_html,
    _progress_total,
    _resolve_month,
    _spend_tile_html,
)

def render_page(db_path: Path | str, month: str | None = None,
                today: date | None = None) -> str:
    path = Path(db_path)
    today_local = today or datetime.now().astimezone().date()
    current_month = date(today_local.year, today_local.month, 1)
    heat_month = _resolve_month(month, today_local)
    heat_title = f"{heat_month.year:04d}-{heat_month.month:02d}"
    prev_month = _month_shift(heat_month, -1)
    next_month = _month_shift(heat_month, 1)
    prev_link = (
        f'<a class="heat-nav" href="/?m={prev_month.year:04d}-'
        f'{prev_month.month:02d}" title="上个月">‹</a>'
    )
    if heat_month < current_month:
        next_link = (
            f'<a class="heat-nav" href="/?m={next_month.year:04d}-'
            f'{next_month.month:02d}" title="下个月">›</a>'
        )
    else:
        next_link = '<span class="heat-nav disabled" title="已是当月">›</span>'
    conn = connect_ro(path)
    try:
        heartbeat = _heartbeat_pill_html(conn)
        poll = _poll_pill_html(conn)
        now = _now_html(conn)
        alarm_banner = _alarm_banner_html(conn)
        acceptance = _acceptance_tile_html(conn)
        spend = _spend_tile_html(conn)
        approve = _approve_tile_html(conn)
        merge = _merge_tile_html(conn)
        progress = _progress_html(conn)
        progress_total = _progress_total(conn)
        heatmap = _pr_heatmap_html(conn, month=heat_month, today=today_local)
        decisions = _decisions_html(conn)
        failures = _failures_html(conn)
        alarm = _alarm_html(conn)
    finally:
        if conn is not None:
            conn.close()
    rendered_at = datetime.now().strftime("%H:%M:%S")
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · monitor</title>
<style>{_CSS}</style>
</head>
<body>
<header id="hdr">
<span class="brand">wick</span>
{heartbeat}
<span class="sep">/</span>
{poll}
<span class="right">实时更新 · 更新于 {rendered_at}</span>
</header>
<main id="main">
{alarm_banner}
{now}
<section class="tiles">
{acceptance}
{spend}
{approve}
{merge}
</section>
<section class="panel" id="heatmap">
<div class="panel-head heat-head">
{prev_link}
<h2>每日 PR · {heat_title}</h2>
{next_link}
</div>
<div class="body heat-body">
{heatmap}
</div>
</section>
<div class="grid">
<section class="panel" id="progress">
<div class="panel-head">
<h2>最近活动 · 最近 {PROGRESS_LIMIT} 条</h2>
<a class="panel-more" href="/events">查看全部 {progress_total} 条 →</a>
</div>
<div class="body">
{progress}
</div>
</section>
<aside>
<section class="panel" id="decisions">
<h2>最近决定 · 近 {DECISION_DAYS} 天</h2>
<div class="body">
{decisions}
</div>
</section>
<section class="panel" id="failures">
<h2>最近失败</h2>
<div class="body">
{failures}
</div>
</section>
<section class="panel" id="alarm">
<h2>告警</h2>
<div class="body">
{alarm}
</div>
</section>
</aside>
</div>
<p class="foot">只读 · 数据变化即刷新 · 批准走 <code>python src/cli.py approve &lt;id&gt;</code></p>
</main>
{_SCRIPT}
</body>
</html>
"""
