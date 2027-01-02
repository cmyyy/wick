"""`/` home page."""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from .data import PROGRESS_LIMIT, connect_ro
from .theme import _CSS, _SCRIPT
from .widgets import (
    _alarm_bar_html,
    _alarm_banner_html,
    _journey_html,
    _merge_card_html,
    _outbox_card_html,
    _pr_heatmap_html,
    _progress_html,
    _progress_total,
    _recent30_card_html,
    _sidebar_html,
    _spend_card_html,
)


def render_page(db_path: Path | str, month: str | None = None,
                today: date | None = None) -> str:
    path = Path(db_path)
    today_local = today or datetime.now().astimezone().date()
    conn = connect_ro(path)
    try:
        rendered_at = datetime.now().strftime("%H:%M")
        sidebar = _sidebar_html("home", conn, rendered_at)
        alarm_banner = _alarm_banner_html(conn)
        spend = _spend_card_html(conn)
        merge = _merge_card_html(conn)
        recent30 = _recent30_card_html(conn)
        journey = _journey_html(conn)
        heatmap = _pr_heatmap_html(conn, today=today_local)
        outbox = _outbox_card_html(conn)
        progress = _progress_html(conn)
        progress_total = _progress_total(conn)
        alarm = _alarm_bar_html(conn)
    finally:
        if conn is not None:
            conn.close()
    progress_card = (
        '<section class="card span-12" id="progress">\n'
        '<div class="card-head">\n'
        f'<h2>最近活动</h2>\n'
        f'<a class="chip-link" href="/events">全部 {progress_total}</a>\n'
        '</div>\n'
        f'<div class="body">\n{progress}\n</div>\n'
        '</section>'
    )
    heatmap_card = (
        '<section class="card span-12" id="heatmap">\n'
        '<div class="card-head"><h2>每日 PR</h2>'
        '<div class="card-chips">'
        '<button class="seg-btn" data-view="heat" aria-pressed="true">热力图</button>'
        '<button class="seg-btn" data-view="line" aria-pressed="false">曲线</button>'
        '</div></div>\n'
        f'<div class="body heat-body">\n{heatmap}\n</div>\n'
        '</section>'
    )
    alarm_card = (
        '<section class="card span-12" id="alarm">\n'
        '<h2 class="alarm-h">告警</h2>\n'
        f'{alarm}\n'
        '</section>'
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · monitor</title>
<style>{_CSS}</style>
</head>
<body>
<div class="shell">
{sidebar}
<main id="main">
{alarm_banner}
<div class="bento">
{spend}
{merge}
{recent30}
{heatmap_card}
{journey}
{outbox}
{progress_card}
{alarm_card}
</div>
</main>
</div>
<div id="tip"></div>
{_SCRIPT}
</body>
</html>
"""
