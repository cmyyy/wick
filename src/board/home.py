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
                today: date | None = None, heat: str | None = None) -> str:
    path = Path(db_path)
    today_local = today or datetime.now().astimezone().date()
    heat_key = "all" if heat == "all" else "90"
    heat_weeks = 52 if heat_key == "all" else 13
    conn = connect_ro(path)
    try:
        rendered_at = datetime.now().strftime("%H:%M")
        sidebar = _sidebar_html("home", conn, rendered_at)
        alarm_banner = _alarm_banner_html(conn)
        spend = _spend_card_html(conn)
        merge = _merge_card_html(conn)
        recent30 = _recent30_card_html(conn)
        journey = _journey_html(conn)
        heatmap = _pr_heatmap_html(conn, today=today_local, weeks=heat_weeks)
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
    heat_90_cls = ' class="on"' if heat_key == "90" else ""
    heat_all_cls = ' class="on"' if heat_key == "all" else ""
    heat_chips = (
        '<div class="chips heat-chips">'
        f'<a{heat_90_cls} href="/?heat=90">近 90 天</a>'
        f'<a{heat_all_cls} href="/?heat=all">全年</a>'
        '</div>'
    )
    heatmap_card = (
        '<section class="card span-12" id="heatmap">\n'
        '<div class="card-head"><h2>每日 PR</h2>'
        '<div class="card-chips">'
        f'{heat_chips}'
        '<button class="seg-btn" data-view="heat" aria-pressed="true">热力图</button>'
        '<button class="seg-btn" data-view="line" aria-pressed="false">曲线</button>'
        '</div></div>\n'
        f'<div class="body heat-body">\n{heatmap}\n</div>\n'
        '</section>'
    )
    if journey:
        alarm_head = '<h2 class="alarm-h">告警</h2>'
    else:
        alarm_head = (
            '<div class="card-head alarm-head">'
            '<h2 class="alarm-h">告警</h2>'
            '<span class="card-meta">在途任务 空闲</span>'
            '</div>'
        )
    alarm_card = (
        '<section class="card span-12" id="alarm">\n'
        f'{alarm_head}\n'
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
