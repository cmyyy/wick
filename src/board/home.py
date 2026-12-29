"""`/` home page."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from .data import DECISION_DAYS, PROGRESS_LIMIT, connect_ro
from .theme import _CSS, _SCRIPT
from .widgets import (
    _alarm_banner_html,
    _alarm_html,
    _decisions_html,
    _failures_html,
    _flow_html,
    _inbox_panel_html,
    _merge_tile_html,
    _outbox_panel_html,
    _now_html,
    _pr_heatmap_html,
    _progress_html,
    _progress_total,
    _spend_tile_html,
    _topbar_html,
)

def render_page(db_path: Path | str, month: str | None = None,
                today: date | None = None) -> str:
    path = Path(db_path)
    today_local = today or datetime.now().astimezone().date()
    conn = connect_ro(path)
    try:
        rendered_at = datetime.now().strftime("%H:%M")
        topbar = _topbar_html("home", conn, rendered_at)
        now = _now_html(conn)
        alarm_banner = _alarm_banner_html(conn)
        spend = _spend_tile_html(conn)
        merge = _merge_tile_html(conn)
        flow = _flow_html(conn)
        progress = _progress_html(conn)
        progress_total = _progress_total(conn)
        heatmap = _pr_heatmap_html(conn, today=today_local)
        inbox_panel = _inbox_panel_html(conn)
        outbox_panel = _outbox_panel_html(conn)
        decisions = _decisions_html(conn)
        failures = _failures_html(conn)
        alarm = _alarm_html(conn)
    finally:
        if conn is not None:
            conn.close()
    decisions_panel = (
        '<section class="panel" id="decisions">\n'
        f'<h2>最近决定 · 近 {DECISION_DAYS} 天</h2>\n'
        f'<div class="body">\n{decisions}\n</div>\n'
        '</section>'
    )
    failures_panel = (
        '<section class="panel" id="failures">\n'
        f'<h2>最近失败 · 近 {DECISION_DAYS} 天</h2>\n'
        f'<div class="body">\n{failures}\n</div>\n'
        '</section>'
    )
    alarm_panel = (
        '<section class="panel" id="alarm">\n'
        '<h2>告警</h2>\n'
        f'<div class="body">\n{alarm}\n</div>\n'
        '</section>'
    )
    if 'class="alarm open"' in alarm:
        aside_html = "\n".join((alarm_panel, decisions_panel, failures_panel))
    else:
        aside_html = "\n".join((decisions_panel, failures_panel, alarm_panel))
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · monitor</title>
<style>{_CSS}</style>
</head>
<body>
{topbar}
<main id="main">
{alarm_banner}
{now}
<section class="tiles">
{spend}
{merge}
</section>
{flow}
<section class="panel" id="heatmap">
<div class="panel-head heat-head">
<h2>每日 PR · 近一年</h2>
</div>
<div class="body heat-body">
{heatmap}
</div>
</section>
<section class="io-pair">
{inbox_panel}
{outbox_panel}
</section>
<div class="grid">
<section class="panel" id="progress">
<div class="panel-head">
<h2>最近活动 · 最近 {PROGRESS_LIMIT} 条</h2>
<a class="panel-more" href="/events">查看全部 {progress_total} 条</a>
</div>
<div class="body">
{progress}
</div>
</section>
<aside>
{aside_html}
</aside>
</div>
</main>
<div id="tip"></div>
{_SCRIPT}
</body>
</html>
"""
