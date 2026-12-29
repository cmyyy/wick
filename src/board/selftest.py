"""Combined `--selftest`: renders every page, hits HTTP + SSE on loopback."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from .approvals import render_approvals_page
from .data import BIND_HOST, PR_STATES_KEY, _state_fingerprint, connect_ro
from .detail import render_event_page
from .events import render_events_page
from .home import render_page
from .io import render_io_page
from .prs import render_prs_page
from .server import BoardServer
from .spend import render_spend_page
from .theme import _CSS
from .widgets import (
    _alarm_html,
    _event_badge,
    _pr_heatmap_html,
)

def _selftest() -> int:
    import hashlib
    import http.client
    import tempfile
    import threading
    from datetime import datetime, timedelta, timezone

    import db as dbmod
    import worker as worker_mod

    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    original_daily = os.environ.get("WICK_DAILY_BUDGET")
    original_usd_cny = os.environ.get("WICK_USD_CNY")
    os.environ["WICK_DAILY_BUDGET"] = "5"
    os.environ.pop("WICK_USD_CNY", None)
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)

            # A missing DB renders the page without creating a file.
            missing = root / "missing.db"
            missing_html = render_page(missing)
            assert not missing.exists(), "看板不该创建数据库文件"
            for marker in ("最近活动 · 最近 5 条", "今日花费", "最近决定", "最近失败",
                           "告警",
                           "待你合 PR", "还没有 PR 状态"):
                assert marker in missing_html, (marker, missing_html)
            assert "验收目标" not in missing_html
            assert "无需批准" not in missing_html

            # /io renders empty states without creating a database.
            missing_io = render_io_page(missing)
            assert not missing.exists(), "看板不该创建数据库文件"
            for marker in ("Inbox", "Outbox", "待领 ", "队列空了",
                           "还没有投递",
                           'class="tab" aria-current="page" href="/io">收发</a>'):
                assert marker in missing_io, (marker, missing_io)
            assert missing_io.count('class="tab"') == 6, missing_io

            # Empty DB (schema present, no rows) renders without writing.
            empty = root / "empty.db"
            dbmod.connect(empty).close()
            empty_before = digest(empty)
            empty_html = render_page(empty)
            assert digest(empty) == empty_before, "空库渲染改动了数据库文件"
            for marker in ("最近活动 · 最近 5 条",
                           "（暂无决定）", "（暂无失败）", '<p class="empty">无</p>',
                           "待你合 PR"):
                assert marker in empty_html, (marker, empty_html)
            assert "等待你批准" not in empty_html
            assert "验收目标" not in empty_html
            assert "无需批准" not in empty_html
            assert 'class="now' not in empty_html, "空闲时不渲染 now 行"
            assert 'class="alarm-banner"' not in empty_html, "无告警时不该有 banner"
            assert "最近告警" not in empty_html
            assert "近 30 天人工决定" not in empty_html

            # The read-only connection itself refuses writes.
            ro = connect_ro(empty)
            assert ro is not None
            try:
                try:
                    ro.execute(
                        "INSERT INTO meta (key, value, updated_at) VALUES ('x', 'y', 'z')"
                    )
                except sqlite3.OperationalError:
                    pass
                else:
                    raise AssertionError("只读连接竟然能写入")
            finally:
                ro.close()

            # Seeded DB: every block has something real to show.
            data = root / "data.db"
            conn = dbmod.connect(data)

            e_pr, _ = dbmod.enqueue(
                conn, "github_issue", "cmyyy/wick#10",
                {"title": "有 PR 那条", "number": 10,
                 "url": "https://github.com/cmyyy/wick/issues/10"})
            ev = dbmod.claim_next(conn, "board-selftest")
            assert ev is not None and ev["id"] == e_pr
            assert dbmod.record_usage(conn, e_pr, "board-selftest", ev["attempts"],
                                      cost_usd=0.12, api_calls=2, total_tokens=1234)
            aid_pr = dbmod.request_approval(
                conn, e_pr, "提 PR",
                {"repo": "cmyyy/wick", "number": 10, "title": "有 PR 那条",
                 "pr_title": "补上只读看板", "branch": "wick/issue-10",
                 "files": ["src/board.py", "README.md"], "diff": "+12/-3",
                 "risk": "auto", "risk_reason": "改动小而可逆",
                 "reviewer": {"decision": "auto", "reason": "只读了看板代码"},
                 "checks": "12/12",
                 "summary": "第一行摘要\n第二行摘要"},
                worker_id="board-selftest", attempts=ev["attempts"])
            assert aid_pr is not None
            assert dbmod.finish_event(conn, e_pr, "done", "board-selftest", ev["attempts"])
            dbmod.decide_approval(conn, aid_pr, True)
            dbmod.mark_executed(conn, aid_pr,
                                extra={"url": "https://github.com/cmyyy/wick/pull/4242",
                                       "commit": "abc123"})
            did_sent = dbmod.add_delivery(conn, e_pr, "已提 PR #4242\n第二行投递")
            assert did_sent is not None
            conn.execute("UPDATE deliveries SET status='sent', sent_at=? WHERE id=?",
                         (dbmod.now(), did_sent))
            dbmod.add_delivery(conn, e_pr, "长" * 250)
            dbmod.add_delivery(conn, e_pr, "额外投递一")
            dbmod.add_delivery(conn, e_pr, "额外投递二")
            conn.commit()

            e_wait, _ = dbmod.enqueue(conn, "github_issue", "cmyyy/wick#11",
                                      {"title": "等待批准的活"})
            ev2 = dbmod.claim_next(conn, "board-selftest")
            assert ev2 is not None and ev2["id"] == e_wait
            aid_wait = dbmod.request_approval(
                conn, e_wait, "提 PR",
                {"repo": "cmyyy/wick", "number": 11,
                 "title": "等待批准的标题", "pr_title": "等待批准的 PR 标题"},
                worker_id="board-selftest", attempts=ev2["attempts"])
            assert aid_wait is not None
            assert dbmod.finish_event(conn, e_wait, "done", "board-selftest", ev2["attempts"])

            e_fail, _ = dbmod.enqueue(conn, "manual", "失败的活", {"title": "失败的活"})
            ev3 = dbmod.claim_next(conn, "board-selftest")
            assert ev3 is not None and ev3["id"] == e_fail
            assert dbmod.finish_event(conn, e_fail, "failed", "board-selftest",
                                      ev3["attempts"],
                                      "第一行错误" + "长" * 100 + "\n第二行不该出现")

            e_run, _ = dbmod.enqueue(conn, "manual", "正在跑", {"title": "正在跑"})
            ev4 = dbmod.claim_next(conn, "board-selftest-2")
            assert ev4 is not None and ev4["id"] == e_run and ev4["status"] == "running"

            dbmod.enqueue(conn, "manual", "排队的活", {"title": "排队的活"})

            # Second human decision: a rejected standalone approval.
            aid_rej = dbmod.request_approval(conn, None, "提 PR", {"title": "被驳回"})
            assert aid_rej is not None
            dbmod.decide_approval(conn, aid_rej, False)

            # Auto-approved grant: no human decided, so it renders as 自动
            # instead of 已批 and stays out of the human-decision count.
            aid_auto = dbmod.request_approval(
                conn, None, "提 PR", {"title": "自动放行的那条"})
            assert aid_auto is not None
            dbmod.mark_auto_approved(conn, aid_auto, "改动小而可逆")

            # Four old decided approvals: older than the 30-day decision window.
            for i in range(1, 5):
                conn.execute(
                    "INSERT INTO approvals (event_id, action, detail, status, created_at, decided_at) "
                    "VALUES (NULL, '提 PR', ?, 'approved', ?, ?)",
                    (json.dumps({"number": 100 + i, "title": f"旧决定-{i}"},
                                ensure_ascii=False),
                     f"2021-01-0{i}T00:00:00+00:00",
                     f"2021-01-0{i}T00:00:00+00:00"),
                )

            # A yesterday event contributes to the 7-day chart but not today.
            yesterday_local = (datetime.now().astimezone() - timedelta(days=1))
            yesterday_noon = yesterday_local.replace(hour=12, minute=0, second=0,
                                                    microsecond=0)
            conn.execute(
                "INSERT INTO events (dedupe_key, source_type, source_id, payload, status, "
                "created_at, updated_at, cost_usd) VALUES (?, 'manual', '昨日花费', '{}', "
                "'done', ?, ?, ?)",
                ("selftest-yesterday-cost", yesterday_noon.astimezone(timezone.utc).isoformat(),
                 yesterday_noon.astimezone(timezone.utc).isoformat(), 0.50),
            )

            # Three older failures: total 4 failed events in the sidebar count.
            for i in range(1, 4):
                stamp = f"2020-01-0{i}T00:00:00+00:00"
                conn.execute(
                    "INSERT INTO events (dedupe_key, source_type, source_id, payload, status, "
                    "created_at, updated_at, error) VALUES (?, 'manual', ?, '{}', 'failed', ?, ?, ?)",
                    (f"selftest-fail-{i}", f"old-fail-{i}", stamp, stamp, f"旧失败 {i}"),
                )

            # 25 older events exercise the LIMIT 5 progress list and /events
            for i in range(25):
                dbmod.enqueue(conn, "manual", f"bulk-{i:02d}", {"title": f"批量 {i}"})
            conn.execute(
                "UPDATE events SET updated_at='2020-01-01T00:00:00+00:00' "
                "WHERE source_id LIKE 'bulk-%'"
            )

            # Alarms stay out of the progress list; only the newest one shows
            # in the sidebar alarm panel.
            e_alarm_old, _ = dbmod.enqueue(
                conn, "self_alarm", "poll:recovered",
                {"title": "GitHub 轮询:recovered"})
            e_alarm_new, _ = dbmod.enqueue(
                conn, "self_alarm", "GitHub 轮询:down:SSL",
                {"title": "GitHub 轮询:down:SSL"})
            conn.execute(
                "UPDATE events SET updated_at='2020-01-02T00:00:00+00:00' WHERE id=?",
                (e_alarm_old,),
            )
            conn.commit()

            dbmod.set_meta(conn, worker_mod.HEARTBEAT_KEY,
                           f"board-selftest#1|fix|{dbmod.now()}")
            dbmod.set_meta(conn, worker_mod.POLL_OK_KEY, dbmod.now())
            conn.close()

            data_before = digest(data)
            data_html = render_page(data)
            assert digest(data) == data_before, "有数据渲染改动了数据库文件"

            for marker in (
                'class="updated">更新于 ',
                'class="brand"><span class="brand-dot"></span>wick</span>',
                "最近活动 · 最近 5 条", "今日花费", "最近决定 · 近 30 天",
                "最近失败 · 近 30 天", "告警",
                'new EventSource("/events")',
                "worker alive", "心跳",
                "issue #10", "issue #11",
                "补上只读看板", "等待批准的 PR 标题",
                "失败的活", "正在跑", "排队的活",
                ">待批准<", ">已提 PR<", ">失败<", ">进行中<", ">排队<",
                'title="https://github.com/cmyyy/wick/pull/4242"',
                ">PR #4242<",
                "GitHub 轮询:down:SSL", "无未恢复告警",
                "上次告警：GitHub 轮询:down:SSL",
                'class="alarm recovered"',
                "待你合 PR", "还没有 PR 状态",
                'class="alarm-banner"',
                "告警：GitHub 轮询:down:SSL · ",
                # Spend tile: bar, calls/tokens/week, 7-day SVG area chart.
                '<div class="v">¥0.86 <span class="u">≈ $0.12</span> '
                '<span class="u">/ ¥36.00 上限</span></div>',
                "/ ¥36.00 上限",
                "2 次调用 · 1.2k tokens · 近 7 天 ¥4.46",
                'style="width:2.4%"',
                '<svg class="spark"',
                '<linearGradient id="sg"',
                'fill="url(#sg)"',
                "L260,40 L0,40 Z",
                # Decisions: 30-day stacked bar + counts with swatches, no text list.
                'class="dec-bar"', 'class="dec-seg auto"',
                'class="dec-seg human"', 'class="dec-seg reject"',
                'class="dec-swatch auto"', 'class="dec-swatch human"',
                'class="dec-swatch reject"',
                "自动 1", "人批 1", "驳回 1",
                # Failures: 30-day count + newest failure + link, no error list.
                'class="fail-stat"', '<div class="v">1</div>',
                "最近：", "失败的活",
                'href="/events?st=failed"',
                # #232: 两卡整卡入口 + 「查看全部」.
                'href="/approvals"', 'href="/prs"', "查看全部",
            ):
                assert marker in data_html, (marker, data_html)
            assert "只读 · 数据变化即刷新" not in data_html
            assert 'class="foot"' not in data_html
            # #276: recovered 告警文案只出现一次「已恢复」，sparkline 不重复窗口标签.
            assert "（已恢复）" not in data_html, data_html
            assert "已恢复" not in data_html, data_html
            assert data_html.count("近 7 天") == 1, data_html

            # 顶部 tab + 面板入口各一份。
            assert data_html.count('href="/approvals"') == 2, data_html
            assert data_html.count('href="/prs"') == 2
            assert data_html.count('href="/spend"') == 2
            assert data_html.count('href="/events?st=failed"') == 1
            assert 'class="tile-link" href="/spend"' in data_html
            assert data_html.count(">查看全部<") == 3
            assert "查看明细" in data_html
            assert "--blue:#2563eb" in _CSS
            assert ".t-spend{background:var(--panel)}" in _CSS
            assert ".t-merge{background:var(--panel)}" in _CSS
            assert ".t-merge .v{color:var(--blue)}" in _CSS
            assert ".t-spend .v{color:var(--accent)}" in _CSS
            assert "border-left:3px solid" not in _CSS
            assert '.tile-link{' in _CSS
            assert "验收目标" not in data_html
            assert data_html.count('<div class="tile t-target"') == 0
            assert data_html.count('<div class="tile ') == 2
            assert data_html.count('<div class="tile t-spend"') == 1
            assert data_html.count('<div class="tile t-merge') == 1
            assert "等待你批准" not in data_html
            assert 'id="approve"' not in data_html
            assert data_html.count('<svg') == 1, "面积图应在"
            assert "html{color-scheme:light}" in _CSS
            assert "--bg:#f6f7f9" in _CSS
            assert "--panel:#ffffff" in _CSS
            assert "--accent-soft:#e3faf6" in _CSS
            for gone in ("#08090a", "#0f1011", "#191a1b", "#28282c",
                         "rgba(255,255,255,", "color-scheme:dark"):
                assert gone not in _CSS, gone
            assert "minmax(0,1.45fr) minmax(0,1fr)" in _CSS
            assert "--accent:#0d9488" in _CSS
            assert "--accent-hover:#0f766e" in _CSS
            assert "max-width:1360px" in _CSS
            assert "@keyframes pulse" not in _CSS
            assert "@keyframes update-flash" in _CSS
            assert "prefers-reduced-motion: reduce" in _CSS
            assert "radial-gradient" not in _CSS and "linear-gradient" not in _CSS
            assert "26px 26px" not in _CSS, "去装饰后不该有点阵网格"
            assert "body::before" not in _CSS
            assert "radial-gradient(1000px" not in data_html
            assert "inset 3px 0 0" not in _CSS
            assert "box-shadow:0 0 8px" not in _CSS
            assert ".grid{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:20px;\n  align-items:stretch}" in _CSS
            assert "aside{display:flex;flex-direction:column;gap:16px;height:100%}" in _CSS
            assert "aside .panel{flex:1 1 auto}" in _CSS
            assert ".spend-tiles{display:flex;align-items:baseline;gap:0" in _CSS
            assert ".page-head h1{margin:0;font-size:22px;font-weight:650" in _CSS
            assert ".ev-head h1{margin:0;font-size:22px;font-weight:650" in _CSS
            assert ".panel h2{margin:0;padding:14px 18px;font-size:13px;font-weight:600;" in _CSS
            assert ".tile .v{font-size:24px" in _CSS
            assert ".tile .k{font-size:12px;letter-spacing:.06em" in _CSS
            board_dir = Path(__file__).resolve().parent
            old_purple = ("#" + "5b5bd6", "#" + "4f4fc9")
            for src in board_dir.glob("*.py"):
                src_text = src.read_text(encoding="utf-8")
                for gone in old_purple:
                    assert gone not in src_text, (src.name, gone)
            for gone in old_purple:
                assert gone not in data_html, gone
            assert 'classList.add("flash")' in data_html, "SSE 换完 DOM 应闪一下"
            assert "今日 $0.12 / $5.00" not in data_html
            assert "近 30 天人工决定" not in data_html
            # 最近决定: stacked bar only, no 5-row text list.
            decisions_block = data_html.split('<section class="panel" id="decisions">', 1)[1] \
                .split("</section>", 1)[0]
            for gone in ("自动放行的那条", "被驳回", "旧决定-4", 'class="verdict'):
                assert gone not in decisions_block, (gone, decisions_block)
            assert ('class="dec-seg auto" style="width:33.3%"' in decisions_block
                    and 'class="dec-seg human" style="width:33.3%"' in decisions_block
                    and 'class="dec-seg reject" style="width:33.3%"' in decisions_block
                    ), decisions_block
            assert 'href="/approvals"' in decisions_block
            assert ('class="dec-key auto"' in decisions_block
                    and 'class="dec-key human"' in decisions_block
                    and 'class="dec-key reject"' in decisions_block), decisions_block
            assert ".dec-swatch.auto{background:var(--muted)}" in _CSS
            assert ".dec-swatch.human{background:var(--ok)}" in _CSS
            assert ".dec-swatch.reject{background:var(--bad)}" in _CSS
            assert ".row{display:grid;grid-template-columns:64px minmax(0,1fr) 96px 88px;" in _CSS
            assert ".row .pr{width:96px;overflow:hidden;text-overflow:ellipsis}" in _CSS
            # 最近失败: 30-day count + newest line + link, no error list.
            failures_block = data_html.split('<section class="panel" id="failures">', 1)[1] \
                .split("</section>", 1)[0]
            assert "<h2>最近失败 · 近 30 天</h2>" in failures_block, failures_block
            assert '<div class="v">1</div>' in failures_block, failures_block
            assert "第一行错误" not in failures_block, failures_block
            assert "失败" in failures_block and "最近：" in failures_block
            assert 'href="/events?st=failed"' in failures_block, failures_block
            assert "white-space:nowrap" in _CSS and "text-overflow:ellipsis" in _CSS
            assert "-webkit-line-clamp:2" in _CSS
            assert "font-size:10px" not in _CSS
            assert _CSS.count("font-size:11.5px") == 1 \
                and ".flow-label{font-size:11.5px" in _CSS
            assert 'class="panel key"' not in data_html, "旧侧栏浅底卡片已挪进 KPI"
            assert not re.search(r"<time[^>]*>\s*<b>", data_html), \
                "进度行不该再拼绝对时间"
            assert not re.search(r"<b>\d{2}-\d{2} \d{2}:\d{2}</b>", data_html)
            assert re.search(r'<time class="when"[^>]*data-rel[^>]*>[^<]+</time>',
                             data_html), "进度行时间应只显示相对时间"
            # 徽章浅色底配色：pr/wait 琥珀、merged 灰、fail 红、run 紫。
            assert ".badge.pr{color:#92400e;background:#fef3c7" in _CSS
            assert ".badge.wait{color:#92400e;background:#fef3c7" in _CSS
            assert ".badge.merged{color:#475569;background:#f1f5f9" in _CSS
            assert ".badge.fail{color:#b91c1c;background:#fee2e2" in _CSS
            assert ".badge.run{color:var(--accent);background:var(--accent-soft)" in _CSS
            assert "height:20px" in _CSS and "min-width:64px" in _CSS
            assert ".row .badge{width:100%}" in _CSS
            assert re.search(r'data-beat="[^"]+">[^<]*秒<', data_html), data_html
            for js_unit in ('" 秒"', '" 分钟"', '" 小时"', '" 秒前"',
                            '" 分钟前"', '" 小时前"'):
                assert js_unit in data_html, (js_unit, data_html)

            progress_block = data_html.split('<section class="panel" id="progress">', 1)[1] \
                .split("</section>", 1)[0]
            assert data_html.count('class="row progress-row') == 5, \
                data_html.count('class="row progress-row')
            assert progress_block.count('<a class="row progress-row') == 5, \
                progress_block
            assert 'class="row progress-row failed"' in progress_block, \
                progress_block
            assert 'class="pr none">—</span>' in progress_block, progress_block
            # Standalone approvals have no event_id, so no /event links in
            # the decision panel; the progress rows carry the event links.

            # #236: progress header links to all events.
            assert 'class="panel-more" href="/events"' in progress_block, progress_block
            assert "查看全部 34 条" in progress_block, progress_block
            # #258: activity titles prefer approval pr_title, fall back to payload.
            assert "补上只读看板" in progress_block, progress_block
            assert "等待批准的 PR 标题" in progress_block, progress_block
            assert "有 PR 那条" not in progress_block, progress_block
            assert "等待批准的活" not in progress_block, progress_block
            assert "失败的活" in progress_block, progress_block
            assert "正在跑" in progress_block, progress_block
            assert "issue #10" in progress_block and "issue #11" in progress_block, \
                progress_block
            assert "cmyyy/wick#" not in progress_block, progress_block

            # #258: heatmap is a last-12-month GitHub calendar (53 week columns).
            heat_today = date(2026, 12, 27)
            heat_page = render_page(data, today=heat_today)
            heat_block = heat_page.split('<section class="panel" id="heatmap">', 1)[1] \
                .split("</section>", 1)[0]
            assert "<h2>每日 PR · 近一年</h2>" in heat_block, heat_block
            heat_grid = heat_block.split('<div class="heat-grid">', 1)[1] \
                .split("</div>", 1)[0]
            # 53 week columns x 7 weekday rows = 371 cells.
            assert heat_grid.count('class="heat-cell ') == 371, \
                heat_grid.count('class="heat-cell ')
            assert "--weeks:53" in heat_block, heat_block
            assert heat_grid.count("title=") == 371, "每格都该有 title"
            assert heat_grid.count('title="2025-12-') == 10, heat_grid
            assert heat_grid.count('title="2026-12-') == 27, heat_grid
            assert heat_grid.count('class="heat-cell lv0 future"') == 0, heat_grid
            assert "少" in heat_block and "多" in heat_block
            assert "近一年 " not in heat_block and "最高 1 天" not in heat_block
            assert "数据自 " not in heat_block and "heat-since" not in heat_block, \
                heat_block
            assert ".heat-since" not in _CSS and ".heat-summary" not in _CSS
            assert 'id="flow"' in heat_page and ">流程<" in heat_page, heat_page
            assert ".flow-track{display:flex;align-items:flex-start;" \
                   "justify-content:space-between}" in _CSS
            assert ".flow-tracks{display:flex;flex-direction:column;gap:6px}" in _CSS
            assert ".flow-dot{width:14px;height:14px" in _CSS
            assert ".flow-label{font-size:11.5px" in _CSS
            assert "box-shadow:0 0 0 4px rgba(13,148,136,.18)" in _CSS
            assert "@keyframes flow-pulse" in _CSS
            assert "上一月" not in heat_block and "下一月" not in heat_block
            assert 'href="/?m=' not in heat_block, heat_block
            assert 'class="heat-month"' in heat_block, heat_block
            assert ">1月<" in heat_block and ">12月<" in heat_block, heat_block
            assert 'class="heat-weekdays"' in heat_block, heat_block
            assert '<span style="grid-row:1">一</span>' in heat_block, heat_block
            assert '<span style="grid-row:3">三</span>' in heat_block, heat_block
            assert '<span style="grid-row:5">五</span>' in heat_block, heat_block
            assert ".heat-cell.lv0{background:#ebedf0}" in _CSS
            assert ".heat-cell.lv1{background:#9be9a8}" in _CSS
            assert ".heat-cell.lv2{background:#40c463}" in _CSS
            assert ".heat-cell.lv3{background:#30a14e}" in _CSS
            assert ".heat-cell.lv4{background:#216e39}" in _CSS
            assert "grid-auto-flow:column" in _CSS
            assert "grid-template-rows:repeat(7,minmax(0,1fr))" in _CSS
            assert "grid-auto-columns:minmax(0,1fr)" in _CSS
            assert "aspect-ratio:1" in _CSS
            assert "min-height:52px" not in _CSS
            assert "gap:6px" in _CSS
            assert "border-radius:3px" in _CSS
            assert ".heat-cell.future{background:transparent;border:1px dashed" in _CSS
            assert '.heat-cell[title]:not([title=""]):hover' in _CSS
            assert ".btn.disabled{" in _CSS

            # #236: heatmap counts executed PR approvals by local day, 5 levels.
            heat_db = root / "heat.db"
            hconn = dbmod.connect(heat_db)

            def local_stamp(year: int, month: int, day: int) -> str:
                local = datetime(year, month, day, 12, 0, 0).astimezone()
                return local.astimezone(timezone.utc).isoformat(timespec="seconds")

            heat_fixtures = [(27, 5, 100), (25, 3, 200), (23, 1, 300)]
            for day, count, base in heat_fixtures:
                stamp = local_stamp(2026, 12, day)
                for i in range(count):
                    hconn.execute(
                        "INSERT INTO approvals (event_id, action, detail, status, "
                        "created_at, executed_at) VALUES (NULL, '提 PR', ?, "
                        "'approved', ?, ?)",
                        (json.dumps({"url":
                                     f"https://github.com/cmyyy/wick/pull/{base + i}"}),
                         stamp, stamp),
                    )
            # Neither unexecuted rows nor executed rows without a PR URL count.
            hconn.execute(
                "INSERT INTO approvals (event_id, action, detail, status, created_at) "
                "VALUES (NULL, '提 PR', ?, 'approved', ?)",
                (json.dumps({"url": "https://github.com/cmyyy/wick/pull/900"}),
                 local_stamp(2026, 12, 27)),
            )
            hconn.execute(
                "INSERT INTO approvals (event_id, action, detail, status, "
                "created_at, executed_at) VALUES (NULL, '提 PR', '{}', 'approved', ?, ?)",
                (local_stamp(2026, 12, 27), local_stamp(2026, 12, 27)),
            )
            hconn.commit()
            hconn.close()
            hro = connect_ro(heat_db)
            assert hro is not None
            try:
                heat_html = _pr_heatmap_html(hro, today=date(2026, 12, 27))
                future_html = _pr_heatmap_html(hro, today=date(2026, 12, 26))
            finally:
                hro.close()
            assert ('<span class="heat-cell lv4" '
                    'title="2026-12-27 · 5 个 PR" '
                    'data-tip="2026-12-27 · 5 个 PR"></span>') in heat_html, heat_html
            assert ('<span class="heat-cell lv3" '
                    'title="2026-12-25 · 3 个 PR" '
                    'data-tip="2026-12-25 · 3 个 PR"></span>') in heat_html, heat_html
            assert ('<span class="heat-cell lv1" '
                    'title="2026-12-23 · 1 个 PR" '
                    'data-tip="2026-12-23 · 1 个 PR"></span>') in heat_html, heat_html
            assert ('<span class="heat-cell lv0" '
                    'title="2026-12-22 · 0 个 PR" '
                    'data-tip="2026-12-22 · 0 个 PR"></span>') in heat_html, heat_html
            assert ('<span class="heat-cell lv0 future" '
                    'title="2026-12-27 · 0 个 PR" '
                    'data-tip="2026-12-27 · 0 个 PR"></span>') in future_html, future_html
            assert 'data-tip=' in heat_html, heat_html
            assert 'id="tip"' in heat_page, heat_page
            assert "2025-12-22" in heat_html and "2026-12-27" in heat_html
            assert "近一年 " not in heat_html and "最高 1 天" not in heat_html
            assert "数据自 " not in heat_html and "heat-since" not in heat_html
            assert heat_html.count('class="heat-cell ') == 371 + 5, heat_html
            assert future_html.count('class="heat-cell lv0 future"') == 1, future_html

            # #268: heatmap counts PR creation days from github:pr_states;
            # legacy plain-string states without created_at fall back to the
            # approval's executed_at, and a PR with a creation date is not
            # double-counted via its approval row.
            heat_pr_db = root / "heat-pr.db"
            hp = dbmod.connect(heat_pr_db)
            dbmod.set_meta(hp, PR_STATES_KEY, json.dumps({
                "fetched_at": local_stamp(2026, 12, 27),
                "prs": {
                    "1": {"state": "merged",
                          "created_at": local_stamp(2026, 11, 20)},
                    "2": "open",
                },
            }))
            hp.execute(
                "INSERT INTO approvals (event_id, action, detail, status, "
                "created_at, executed_at) VALUES (NULL, '提 PR', ?, "
                "'approved', ?, ?)",
                (json.dumps({"url": "https://github.com/cmyyy/wick/pull/1"}),
                 local_stamp(2026, 12, 25), local_stamp(2026, 12, 25)),
            )
            hp.execute(
                "INSERT INTO approvals (event_id, action, detail, status, "
                "created_at, executed_at) VALUES (NULL, '提 PR', ?, "
                "'approved', ?, ?)",
                (json.dumps({"url": "https://github.com/cmyyy/wick/pull/2"}),
                 local_stamp(2026, 12, 23), local_stamp(2026, 12, 23)),
            )
            hp.commit()
            hp.close()
            hpro = connect_ro(heat_pr_db)
            assert hpro is not None
            try:
                created_html = _pr_heatmap_html(hpro, today=date(2026, 12, 27))
            finally:
                hpro.close()
            assert 'title="2026-11-20 · 1 个 PR"' in created_html, created_html
            assert 'title="2026-12-23 · 1 个 PR"' in created_html, created_html
            assert 'title="2026-12-25 · 0 个 PR"' in created_html, created_html
            counted_days = re.findall(
                r'class="heat-cell lv[1-4][^"]*" title="(\d{4}-\d{2}-\d{2})',
                created_html)
            assert counted_days and min(counted_days) == "2026-11-20", counted_days

            # #258: ?m is accepted but the page no longer switches months.
            nov_page = render_page(heat_db, "2026-11", today=date(2026, 12, 27))
            nov_block = nov_page.split('<section class="panel" id="heatmap">', 1)[1] \
                .split("</section>", 1)[0]
            assert "<h2>每日 PR · 近一年</h2>" in nov_block, nov_block
            assert "上一月" not in nov_block and "下一月" not in nov_block, nov_block
            assert "--weeks:53" in nov_block, nov_block
            for bad in ("2026-13", "abcd", "2027-01", "2026-00", ""):
                fb = render_page(heat_db, bad, today=date(2026, 12, 27))
                assert "<h2>每日 PR · 近一年</h2>" in fb, (bad, fb)
                assert "上一月" not in fb, (bad, fb)

            # Unresolved alarm (no heartbeat, no recovery) stays open, not 已恢复.
            alarm_db = root / "alarm-open.db"
            aconn = dbmod.connect(alarm_db)
            aconn.execute(
                "INSERT INTO events (dedupe_key, source_type, source_id, payload, "
                "status, created_at, updated_at) VALUES ('alarm-open', 'self_alarm', "
                "'GitHub 轮询:down:x', ?, 'done', ?, ?)",
                (json.dumps({"title": "GitHub 轮询:down:x"}),
                 "2026-12-27T00:00:00+00:00", "2026-12-27T00:00:00+00:00"),
            )
            aconn.commit()
            aconn.close()
            aro = connect_ro(alarm_db)
            assert aro is not None
            try:
                open_alarm = _alarm_html(aro)
            finally:
                aro.close()
            assert 'class="alarm open"' in open_alarm, open_alarm
            assert "已恢复" not in open_alarm, open_alarm
            assert "无未恢复告警" not in open_alarm, open_alarm
            open_page = render_page(alarm_db)
            open_aside = open_page.split("<aside>", 1)[1]
            assert open_aside.index('id="alarm"') < open_aside.index('id="decisions"'), \
                "未恢复告警应排在右栏第一"
            assert ".alarm.open{background:var(--bad-soft)" in _CSS

            detail_html = render_event_page(data, e_pr)
            assert detail_html is not None
            for marker in (
                'class="tab" aria-current="page" href="/events">活动</a>',
                'href="/"',
                "#10 有 PR 那条", ">已提 PR<",
                'class="badge ev-badge pr"',
                'class="ev-meta"', f"#{e_pr}", "尝试 1",
                f'<span class="ev-id"><span class="ev-run">run</span> #{e_pr}</span>',
                'href="https://github.com/cmyyy/wick/pull/4242"',
                ">PR #4242</a>",
                # #253/#270: 4 等分数字条 + 页头一行，不再有来源/时间 chip 行。
                'class="ev-stats"', "花费", "¥0.86", "≈ $0.12",
                "调用", ">2<", "Tokens", "1.2k", "耗时",
                # 结论 inline 键值 + 紧挨复核理由折叠。
                'class="ev-judge"', 'class="ev-kv"',
                "判定 auto", 'title="改动小而可逆"',
                "复核 auto", 'title="只读了看板代码"', "自检 12/12",
                '<details class="fold fold-inline">', "<summary>复核理由</summary>",
                "<p>只读了看板代码</p>",
                # 淡 diff bar + 分组文件 + 两行定义列表。
                'class="diff-bar"', 'class="diff-seg add"',
                'class="diff-seg del"', ">+12<", ">-3<",
                'aria-label="改动 +12/-3"',
                'class="file-dir">src/</div>',
                'class="file-name">board.py</div>',
                'class="file-dir">./</div>',
                'class="file-name">README.md</div>',
                '<dl class="change-dl">', "<dt>提交</dt>", "abc123",
                "<dt>分支</dt>", 'title="wick/issue-10"', "wick/issue-10",
                # 摘要默认折叠，summary 显示首行。
                "<summary>第一行摘要</summary>", "第二行摘要",
                'class="dump"',
                # 投递：最多 3 条 + 其余进 details。
                "已提 PR #4242", "sent",
                "<summary>其余 1 条投递</summary>",
                "<h2>结论</h2>", 'class="ev-main"', "max-width:980px",
            ):
                assert marker in detail_html, (marker, detail_html)
            assert "来源 GitHub issue" not in detail_html, detail_html
            assert 'class="chips ev-chips"' not in detail_html, detail_html
            assert "创建 " not in detail_html and "更新 " not in detail_html, detail_html
            assert re.search(
                r"\d{2}-\d{2} \d{2}:\d{2} → \d{2}:\d{2}", detail_html), detail_html
            assert "grid-template-columns:repeat(4,1fr)" in _CSS
            assert ".ev-meta .ev-badge{border:0" in _CSS
            assert ".ev-badge.merged,.ev-badge.done{background:var(--ok-soft)" in _CSS
            assert "height:5px;border-radius:3px" in _CSS
            assert ".fold summary:hover{background:#f1f5f9}" in _CSS
            assert "<h2>判定</h2>" not in detail_html, detail_html
            assert "原文" not in detail_html, detail_html
            assert "基本" not in detail_html, "详情页不该再有「基本」kv 块"
            assert 'class="kv"' not in detail_html
            assert '<section class="panel"' not in detail_html, "详情页不该满屏卡片"
            assert "<details open" not in detail_html, "details 默认收起"
            assert "长" * 201 not in detail_html, "投递 body 应截到 200 字"
            assert "长" * 200 in detail_html
            for raw in (">source_type<", ">source_id<", ">status<", ">attempts<",
                        ">created_at<", ">updated_at<", ">action<", ">risk<",
                        ">reviewer<", ">checks<", ">decided_at<", ">executed_at<",
                        ">files<", ">diff<", ">commit<", ">pr_title<", ">branch<",
                        ">url<", ">auto_approved_because<", ">approved<", ">done<",
                        "github_issue"):
                assert raw not in detail_html, (raw, detail_html)
            assert "None" not in detail_html, "缺失数据不该渲染成 None"
            assert "<script" not in detail_html.lower(), "详情页不需要 JS"
            assert "<form" not in detail_html.lower() and "<button" not in detail_html.lower()

            # #218: PR state badges (open/merged/closed) + fallback, and the
            # 「待你合 PR」 block (open list and empty state).
            conn = dbmod.connect(data)
            fp_before = _state_fingerprint(conn)
            now_pr = dbmod.now()
            dbmod.set_meta(conn, PR_STATES_KEY, json.dumps({
                "fetched_at": now_pr,
                "prs": {"4242": "open", "205": "merged", "214": "closed"},
            }))
            fp_after = _state_fingerprint(conn)
            conn.close()
            assert fp_before != fp_after, "PR 状态变化应改变 SSE 指纹"
            pr_open_html = render_page(data)
            for marker in ("待你合 PR", "PR 状态更新于", "PR #4242",
                           'href="https://github.com/cmyyy/wick/pull/4242"',
                           "issue #10 有 PR 那条", "等你合", ">PR 开着<",
                           'href="/prs"', "查看全部"):
                assert marker in pr_open_html, (marker, pr_open_html)
            assert " · </span>" not in pr_open_html, "待你合 PR 列表项尾部不该有 ·"

            # #236: GET /events filters by badge category and paginates 25/page.
            events_failed = render_events_page(data, "failed", 1)
            assert "<h1>活动</h1>" in events_failed and 'href="/"' in events_failed
            assert events_failed.count('<a class="row progress-row failed"') == 4, \
                events_failed.count('<a class="row progress-row failed"')
            assert events_failed.count('class="pr none">—</span>') == 4
            assert "失败的活" in events_failed
            assert "等待批准的活" not in events_failed
            assert '<a class="on" href="/events?st=failed">失败 4</a>' in events_failed
            assert "待批准" in events_failed and "等审批" not in events_failed
            assert events_failed.count("共 4 条 · 第 1 / 1 页") == 2

            events_waiting = render_events_page(data, "waiting", 1)
            assert "等待批准的 PR 标题" in events_waiting
            assert "失败的活" not in events_waiting
            assert '<a class="on" href="/events?st=waiting">待批准 1</a>' in events_waiting

            events_open = render_events_page(data, "open", 1)
            assert "补上只读看板" in events_open
            assert '<a class="on" href="/events?st=open">PR 开着 1</a>' in events_open

            events_merged = render_events_page(data, "merged", 1)
            assert "没有符合条件的记录" in events_merged, events_merged
            assert "共 0 条 · 第 1 / 1 页" in events_merged

            # #276: 其他 chip 与图例同一套分类；?st=other 筛出图例「其他」条数.
            events_other = render_events_page(data, "other", 1)
            assert "其他 28" in events_other, events_other
            assert "共 28 条 · 第 1 / 2 页" in events_other, events_other
            assert events_other.count('class="row progress-row') == 25, \
                events_other.count('class="row progress-row')
            assert "正在跑" in events_other and "失败的活" not in events_other, \
                events_other

            events_p1 = render_events_page(data, "all", 1)
            events_p2 = render_events_page(data, "all", 2)
            assert "共 34 条 · 第 1 / 2 页" in events_p1, events_p1
            assert "共 34 条 · 第 2 / 2 页" in events_p2, events_p2
            assert events_p1.count('class="row progress-row') == 25
            assert events_p2.count('class="row progress-row') == 9
            assert "bulk-24" in events_p1 and "bulk-24" not in events_p2
            assert "bulk-07" in events_p2 and "bulk-07" not in events_p1
            assert '<a class="on" href="/events?st=all">全部 34</a>' in events_p1
            assert 'href="/events?st=all&amp;page=2"' in events_p1
            assert 'href="/events?st=all&amp;page=1"' in events_p2
            assert '<span class="btn disabled">上一页</span>' in events_p1
            assert '<span class="btn disabled">下一页</span>' in events_p2
            assert 'class="btn" href="/events?st=all&amp;page=2">下一页</a>' in events_p1
            assert 'class="btn" href="/events?st=all&amp;page=1">上一页</a>' in events_p2
            assert '<span class="btn disabled">下一页</span>' in events_p2
            assert 'href="/event?id=' in events_p1
            events_bad = render_events_page(data, "bogus", 0)
            assert "共 34 条 · 第 1 / 2 页" in events_bad, events_bad
            assert "没有符合条件的记录" not in events_p1

            # #240/#272: /events 顶部状态分布条 + 图例、近 30 天柱图、chips 计数、上下同一分页。
            for marker in ("状态分布", 'class="ev-status-bar"',
                           'class="ev-status-seg open"',
                           'class="ev-status-seg fail"',
                           'class="ev-status-seg waiting"',
                           'class="ev-status-seg other"',
                           'class="ev-status-swatch merged"',
                           'class="ev-status-swatch open"',
                           'class="ev-status-swatch closed"',
                           'class="ev-status-swatch fail"',
                           'class="ev-status-swatch waiting"',
                           'class="ev-status-swatch other"',
                           'class="ev-status-key"',
                           "已合并 0", "PR 开着 1", "已关闭 0", "失败 4",
                           "待批准 1", "其他 28",
                           "近 30 天活动", 'class="ev-day"',
                           'class="ev-daily-axis"', "30 天前", "今天",
                           'class="pager pager-bottom"'):
                assert marker in events_p1, (marker, events_p1)
            assert "· PR 开着" not in events_p1, "旧统计文字应删除，改为图例"
            assert "等审批" not in events_p1, "全站统一用 待批准"
            assert "issue #" in events_p1
            assert events_p1.count("共 34 条 · 第 1 / 2 页") == 2, \
                "上下分页都应渲染总条数与页数"
            assert events_p1.count('class="ev-day"') == 30
            today_local = datetime.now().astimezone().date()
            assert f'title="{today_local:%m-%d} · 30 条"' in events_p1, events_p1
            assert 'class="ev-peak">30</span>' in events_p1, events_p1
            assert events_p1.count('href="/events?st=all&amp;page=2"') == 2, \
                "顶部分页与底部分页都应保留 st"
            assert events_p2.count('href="/events?st=all&amp;page=1"') == 2
            assert ".ev-status-seg.fail,.ev-status-swatch.fail{background:var(--bad)}" in _CSS
            assert ".ev-daily{" in _CSS and "height:64px" in _CSS
            assert 'main class="ev-list-main"' in events_p1, events_p1
            assert "main.ev-list-main{max-width:1140px}" in _CSS
            assert ".row{display:grid;grid-template-columns:64px minmax(0,1fr) 96px 88px;" in _CSS
            assert ".row.progress-row.failed{" not in _CSS
            assert "class=\"topbar-inner\"" in events_p1
            assert ".topbar-inner{max-width:1360px" in _CSS

            # #232: GET /approvals 列出等待中（带 approve 命令）与最近已决.
            approvals_html = render_approvals_page(data)
            for marker in ("<h1>审批</h1>", 'href="/"',
                           'class="tab" aria-current="page" href="/approvals">审批</a>',
                           "等待中的", "最近的",
                           "近 30 天决定占比", 'class="dec-bar"',
                           'class="dec-seg auto"', 'class="dec-seg human"',
                           'class="dec-seg reject"',
                           'class="dec-swatch auto"', 'class="dec-swatch human"',
                           'class="dec-swatch reject"',
                           "自动 1", "人批 1", "驳回 1",
                           f"#{aid_wait} · 提 PR · 等待批准的标题",
                           f"python src/cli.py approve {aid_wait}",
                           "已批", "已拒", "自动",
                           f'href="/event?id={e_pr}"'):
                assert marker in approvals_html, (marker, approvals_html)
            assert "没有等待中的审批" not in approvals_html
            # #274: 最近决定四列 grid + 状态 chip。
            for marker in ('class="appr-row"', 'class="appr-id"',
                           'class="appr-state approved">已批</span>',
                           'class="appr-state rejected">已拒</span>',
                           'class="appr-state auto">自动</span>',
                           'class="appr-title"', 'class="appr-when"'):
                assert marker in approvals_html, (marker, approvals_html)
            assert (".appr-row{display:grid;grid-template-columns:56px 44px "
                    "minmax(0,1fr) 92px;" in _CSS)

            # #232: GET /prs 列出开着（锚 PR url）与最近合并/关闭.
            prs_html = render_prs_page(data)
            for marker in ("<h1>PR</h1>",
                           'class="tab" aria-current="page" href="/prs">PR</a>',
                           "PR 状态更新于", "开着的（待你合）",
                           "最近合并 / 关闭",
                           "PR #4242 · issue #10 有 PR 那条 · 待你合",
                           'href="https://github.com/cmyyy/wick/pull/4242"',
                           ">PR #205<", ">PR #214<",
                           '<span class="badge closed">已关闭</span>',
                           '<span class="badge merged">已合并</span>',
                           '<span class="pr-date">—</span>',
                           "显示最近 20 条"):
                assert marker in prs_html, (marker, prs_html)
            assert "没有 —— PR 都合了" not in prs_html
            assert 'main class="prs-main"' in prs_html, prs_html
            assert "main.prs-main{max-width:1080px}" in _CSS
            prs_recent = prs_html.split("最近合并 / 关闭", 1)[1]
            assert '<span class="badge merged">已合并</span>' in prs_recent, prs_recent
            # #274: pr-row grid + 无 scope 行也要有空占位保持列对齐。
            assert '<span class="pr-scope"></span>' in prs_recent, prs_recent
            assert ("grid-template-columns:64px 88px minmax(0,1fr) auto auto;"
                    in _CSS)
            assert ".pr-row .badge.merged{" in _CSS
            # #274: 恢复告警行最多两行，整行 title 放全文。
            assert 'class="alarm-line" title="' in data_html, data_html
            assert "-webkit-line-clamp:2" in _CSS
            assert ".alarm.recovered .alarm-line{white-space:nowrap" not in _CSS
            # #234 / #242: GET /spend 4 个数字 tile、每日柱图、窗口 chips、
            # 逐日表格；人民币换算可调。
            spend_html = render_spend_page(data)
            today_spend = datetime.now().astimezone().date()
            for marker in ("<h1>花费</h1>",
                           'class="tab" aria-current="page" href="/spend">花费</a>',
                           f"{(today_spend - timedelta(days=29)):%m-%d} ~ "
                           f"{today_spend:%m-%d}",
                           'class="spend-range"',
                           "今日", "近 7 天",
                           "近 30 天", "日均",
                           "每日花费 · 近 30 天", 'class="spend-chart"',
                           'class="spend-bars"', 'class="spend-axis"',
                           'class="spend-tick"', 'class="spend-table"',
                           "<th>日期</th>", '<th class="num">花费</th>',
                           '<th class="num">调用</th>',
                           '<th class="num">Tokens</th>',
                           '<a class="on" href="/spend?days=30">30 天</a>',
                           'href="/spend?days=7"', 'href="/spend?days=90"',
                           f'title="{today_spend:%m-%d} · ¥0.86 · 2 次调用"',
                           'class="spend-bar today"', 'title="1,234"',
                           "最贵 10 个事件", "¥0.86", "≈ $0.12",
                           "¥4.46",
                           f'href="/event?id={e_pr}"',
                           'class="spend-top-row"',
                           '<span class="spend-top-issue">#10</span>',
                           ">有 PR 那条</span>"):
                assert marker in spend_html, (marker, spend_html)
            assert spend_html.count('class="tile t-spend"') == 4, spend_html
            for gone in old_purple:
                assert gone not in spend_html, gone
            assert spend_html.count('class="spend-day"') == 30, spend_html
            assert "窗口" not in spend_html, spend_html
            spent_block = spend_html.split("最贵 10 个事件", 1)[1]
            assert "≈ $" not in spent_block, spent_block
            assert "<td>{}</td>".format(today_spend.strftime("%m-%d")) in spend_html
            assert "2026-" not in spend_html.split("<main", 1)[1], spend_html
            assert "汇总" not in spend_html, spend_html
            assert "id=\"spend-summary\"" not in spend_html, spend_html
            assert '<div class="spend-yaxis">' in spend_html, spend_html
            assert '<span class="spend-ymax">¥3.60</span>' in spend_html, spend_html
            assert '<span class="spend-peak">¥3.60</span>' in spend_html, spend_html
            assert (f'<span class="spend-tick">{today_spend:%m-%d}</span>'
                    in spend_html), spend_html
            assert "仅显示有花费的 2 天" in spend_html, spend_html
            assert "grid-template-columns:repeat(4,minmax(0,1fr))" not in _CSS
            assert "grid-template-columns:repeat(4,minmax(0,1fr))" not in spend_html
            assert ".spend-tiles{display:flex;align-items:baseline;gap:0" in _CSS
            assert 'class="tiles spend-tiles"' in spend_html
            assert "<form" not in spend_html.lower()
            assert "<button" not in spend_html.lower()

            # WICK_USD_CNY changes both the spend page and the tile; invalid
            # values fall back to 7.2.
            os.environ["WICK_USD_CNY"] = "10"
            spend_rate = render_spend_page(data)
            assert "¥1.20" in spend_rate and "≈ $0.12" in spend_rate, spend_rate
            rate_tile = render_page(data)
            assert "¥1.20" in rate_tile and "/ ¥50.00 上限" in rate_tile, rate_tile
            os.environ["WICK_USD_CNY"] = "not-a-number"
            spend_fallback = render_spend_page(data)
            assert "¥0.86" in spend_fallback, spend_fallback
            os.environ.pop("WICK_USD_CNY", None)

            # ?days=7 drops the 10-day-old row; unsupported values fall back
            # to the 30-day window (7 / 30 / 90 are the allowed values).
            spend_days_db = root / "spend-days.db"
            sconn = dbmod.connect(spend_days_db)
            ten_days_ago = datetime.now(timezone.utc) - timedelta(days=10)
            stamp10 = ten_days_ago.isoformat(timespec="seconds")
            sconn.execute(
                "INSERT INTO events (dedupe_key, source_type, source_id, payload, "
                "status, created_at, updated_at, cost_usd, api_calls, total_tokens) "
                "VALUES ('spend-10d', 'manual', '十天前', '{}', 'done', ?, ?, 1.0, 3, 100)",
                (stamp10, stamp10),
            )
            today_stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            sconn.execute(
                "INSERT INTO events (dedupe_key, source_type, source_id, payload, "
                "status, created_at, updated_at, cost_usd, api_calls, total_tokens) "
                "VALUES ('spend-today', 'manual', '今天', '{}', 'done', ?, ?, 0.12, 1, 50)",
                (today_stamp, today_stamp),
            )
            sconn.commit()
            sconn.close()
            day10 = ten_days_ago.astimezone().date().isoformat()
            spend7 = render_spend_page(spend_days_db, 7)
            spend30 = render_spend_page(spend_days_db, 30)
            range7 = (f"{(today_spend - timedelta(days=6)):%m-%d} ~ "
                      f"{today_spend:%m-%d}")
            range30 = (f"{(today_spend - timedelta(days=29)):%m-%d} ~ "
                       f"{today_spend:%m-%d}")
            assert range7 in spend7 and "每日花费 · 近 7 天" in spend7, spend7
            assert "每日花费 · 近 30 天" in spend30, spend30
            assert spend7.count('class="spend-day"') == 7, spend7
            assert spend30.count('class="spend-day"') == 30, spend30
            assert spend7.count("<tr><td>") == 1, spend7
            assert spend30.count("<tr><td>") == 2, spend30
            assert '<a class="on" href="/spend?days=7">7 天</a>' in spend7, spend7
            assert '<a class="on" href="/spend?days=30">30 天</a>' in spend30, spend30
            assert f"<td>{day10[5:]}</td>" not in spend7, spend7
            assert f"<td>{day10[5:]}</td>" in spend30, spend30
            assert "仅显示有花费的 2 天" in spend30, spend30
            spend_bad = render_spend_page(spend_days_db, 2)
            assert range30 in spend_bad and "窗口" not in spend_bad, spend_bad
            spend90 = render_spend_page(spend_days_db, 90)
            assert (f"{(today_spend - timedelta(days=89)):%m-%d} ~ "
                    f"{today_spend:%m-%d}") in spend90, spend90
            assert "窗口" not in spend90, spend90

            # #282: /io Inbox pending rows + Outbox counts/rows.
            io_db = root / "io.db"
            iconn = dbmod.connect(io_db)
            io_e1, _ = dbmod.enqueue(
                iconn, "github_issue", "cmyyy/wick#282",
                {"title": "收发页任务", "number": 282})
            io_e2, _ = dbmod.enqueue(
                iconn, "manual", "手动任务", {"title": "手动任务"})
            future_due = (datetime.now(timezone.utc) + timedelta(hours=2))
            iconn.execute("UPDATE events SET due_at=? WHERE id=?",
                          (future_due.isoformat(timespec="seconds"), io_e2))
            io_d1 = dbmod.add_delivery(iconn, io_e1, "第一条投递")
            assert io_d1 is not None
            iconn.execute(
                "UPDATE deliveries SET status='sent', sent_at=? WHERE id=?",
                (dbmod.now(), io_d1))
            io_d2 = dbmod.add_delivery(iconn, io_e2, "第二条投递\n第二行")
            assert io_d2 is not None
            iconn.execute("UPDATE deliveries SET attempts=2 WHERE id=?", (io_d2,))
            iconn.commit()
            iconn.close()
            io_html = render_io_page(io_db)
            for marker in (
                "<h1>收发</h1>", "Inbox", "Outbox", "待领 2",
                "github_issue 1", "manual 1", "self_alarm 0",
                f"#{io_e1}", "issue #282", "收发页任务",
                "入队 ", "⏰ ", "—",
                "sent 1 · queued 1 · failed 0",
                "×2", "第一条投递", "第二条投递",
                f'href="/event?id={io_e1}"', f'href="/event?id={io_e2}"',
                'class="badge sent">sent</span>',
                'class="badge queued">queued</span>',
                'class="tab" aria-current="page" href="/io">收发</a>',
            ):
                assert marker in io_html, (marker, io_html)
            assert io_html.count('class="tab"') == 6, io_html
            assert "<form" not in io_html.lower() and "<button" not in io_html.lower()

            open_detail = render_event_page(data, e_pr)
            assert open_detail is not None and ">PR 开着<" in open_detail
            assert _event_badge("done", [("approved", {
                "url": "https://github.com/cmyyy/wick/pull/205"})],
                {"205": "merged"}) == ("已合并", "merged")
            assert _event_badge("done", [("approved", {
                "url": "https://github.com/cmyyy/wick/pull/214"})],
                {"214": "closed"}) == ("已关闭", "closed")
            assert _event_badge("done", [("approved", {
                "url": "https://github.com/cmyyy/wick/pull/999"})],
                {"205": "merged"}) == ("已提 PR", "pr")
            assert _event_badge("done", [("approved", {
                "url": "https://github.com/cmyyy/wick/pull/4242"})],
                {"4242": "open"}) == ("PR 开着", "pr")
            assert _event_badge("done", [("approved", {
                "url": "https://github.com/cmyyy/wick/pull/205"})],
                {"205": "merged"})[1] != "pr", ".merged 与 .pr 不该同一 class"

            conn = dbmod.connect(data)
            dbmod.set_meta(conn, PR_STATES_KEY, json.dumps({
                "fetched_at": now_pr, "prs": {"4242": "merged"}}))
            conn.close()
            merged_html = render_page(data)
            assert ">已合并<" in merged_html and ">PR 开着<" not in merged_html, merged_html
            assert "PR 都合了" in merged_html, merged_html
            assert "PR 状态更新于" in merged_html, merged_html
            assert "最近合并：PR #4242 · " in merged_html, merged_html
            merge_block = merged_html.split('id="merge"', 1)[1].split(
                "</section>", 1)[0]
            assert 'class="merge-row"' not in merge_block, merge_block
            merged_prs_html = render_prs_page(data)
            assert "✓ 没有待合的 PR" in merged_prs_html, merged_prs_html
            assert "没有 —— PR 都合了" not in merged_prs_html, merged_prs_html
            assert ">PR #4242<" in merged_prs_html, merged_prs_html
            assert "开着的（待你合）" not in merged_prs_html, merged_prs_html
            merged_recent = merged_prs_html.split("最近合并 / 关闭", 1)[1]
            assert '<span class="badge merged">已合并</span>' in merged_recent, \
                merged_recent

            conn = dbmod.connect(data)
            dbmod.set_meta(conn, PR_STATES_KEY, json.dumps({
                "fetched_at": now_pr, "prs": {"4242": "closed"}}))
            conn.close()
            closed_html = render_page(data)
            assert ">已关闭<" in closed_html and ">已提 PR<" not in closed_html.split(
                'id="progress"', 1)[1].split("</section>", 1)[0], closed_html

            old_fetched = (datetime.now(timezone.utc)
                           - timedelta(minutes=30)).isoformat(timespec="seconds")
            conn = dbmod.connect(data)
            dbmod.set_meta(conn, PR_STATES_KEY, json.dumps({
                "fetched_at": old_fetched, "prs": {"4242": "open"}}))
            conn.close()
            stale_pr_html = render_page(data)
            assert "可能已旧" in stale_pr_html, stale_pr_html

            # Fallback: no meta -> the old 已提 PR badge and no PR list.
            conn = dbmod.connect(data)
            conn.execute("DELETE FROM meta WHERE key=?", (PR_STATES_KEY,))
            conn.commit()
            conn.close()
            restored_html = render_page(data)
            assert ">已提 PR<" in restored_html, restored_html
            assert "还没有 PR 状态" in restored_html, restored_html

            fail_detail = render_event_page(data, e_fail)
            assert fail_detail is not None
            assert "第一行错误" in fail_detail and "第二行不该出现" in fail_detail
            assert ">失败<" in fail_detail
            assert "判定与审批" not in fail_detail, "无审批的事件不该有空审批块"
            assert "摘要" not in fail_detail and "投递" not in fail_detail
            assert "None" not in fail_detail

            assert render_event_page(data, 999999) is None
            assert render_event_page(data, -1) is None
            assert "bulk-24" not in data_html
            assert "GitHub 轮询" not in progress_block, progress_block
            assert "self_alarm" not in progress_block, progress_block
            assert "GitHub 轮询:recovered" not in data_html
            assert "第二行不该出现" not in data_html
            assert "old-fail-1" not in data_html
            assert 'class="fail"' not in data_html, "最近失败不再列多行报错"
            assert 'class="dec"' not in data_html, "最近决定不再列 5 行文字"
            assert data_html.count('class="fail-recent"') == 1
            assert data_html.count('class="dec-bar"') == 1
            assert "旧决定-1" not in data_html
            assert data_html.count('class="spark"') == 1, data_html.count('class="spark"')
            assert "近 30 天人工决定" not in data_html
            # A newer recovered alarm clears the top banner; sidebar keeps
            # showing the latest alarm.
            conn = dbmod.connect(data)
            e_rec, _ = dbmod.enqueue(
                conn, "self_alarm", "GitHub 轮询:recovered:ok",
                {"title": "GitHub 轮询:recovered:ok"})
            conn.commit()
            conn.close()
            recovered_html = render_page(data)
            assert 'class="alarm-banner"' not in recovered_html, recovered_html
            assert "GitHub 轮询:recovered:ok" in recovered_html, recovered_html
            assert "无未恢复告警 · 上次告警：GitHub 轮询:recovered:ok" in recovered_html, \
                recovered_html
            assert "（已恢复）" not in recovered_html, recovered_html
            assert "· 最近一条" not in recovered_html, recovered_html
            conn = dbmod.connect(data)
            conn.execute("DELETE FROM events WHERE id=?", (e_rec,))
            conn.commit()
            conn.close()
            assert re.search(r'<time[^>]*title="\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"',
                             data_html), "时间缺少完整本地时间 title"
            assert re.search(r"\d{2}-\d{2} \d{2}:\d{2}", data_html), "时间缺少本地短格式"
            assert "刚刚" in data_html and "天前" in data_html, "缺少相对时间"
            assert re.search(r'<time[^>]*\bdata-rel\b[^>]*>', data_html), \
                "相对时间元素缺少 data-rel 属性"
            assert 'data-beat="' in data_html, \
                "心跳时间缺少可重算的绝对时间属性"
            low = data_html.lower()
            assert "http-equiv=\"refresh\"" not in low, "页面不该再有 meta refresh"
            assert "30 秒" not in data_html, "文案里不该残留「30 秒」"
            assert low.count("<script") == 1 and "</script>" in low, "页面应只有一个内联 SSE script"
            assert "<form" not in low and "<button" not in low, \
                "看板不该有审批按钮"
            assert "radial-gradient" not in low and "linear-gradient" not in low, \
                "去装饰后不该再有光斑/渐变"

            # In-place SSE update: no full page reload, stable swap roots.
            assert 'id="hdr"' in data_html and 'id="main"' in data_html, data_html
            assert "location.reload" not in data_html, "页面仍会整页 reload"
            assert 'fetch("/"' in data_html, "SSE 收到消息后应 fetch 首页"
            assert "DOMParser" in data_html, "应解析新页面后局部替换"
            assert 'class="now' not in data_html, \
                "没有 phase 时不渲染 now 行"
            assert "正在处理：" not in data_html, data_html
            flow_idle = data_html.split(
                '<section class="panel" id="flow">', 1)[1].split("</section>", 1)[0]
            assert "<h2>流程</h2>" in flow_idle, flow_idle
            assert "空闲" in flow_idle, flow_idle
            assert 'class="flow-attempt"' not in flow_idle, flow_idle
            assert 'class="flow-step"' not in flow_idle, flow_idle
            assert 'class="flow-idle"' in flow_idle, flow_idle
            assert flow_idle.count('class="flow-idle-dot"') == 5, flow_idle
            assert flow_idle.count('class="flow-idle-line"') == 4, flow_idle
            for idle_label in ("领取", "修改", "自检", "提 PR", "完成"):
                assert f'>{idle_label}</span>' in flow_idle, (idle_label, flow_idle)
            assert ".flow-idle-dot{width:8px;height:8px" in _CSS
            assert ".flow-idle{display:flex" in _CSS and "opacity:.6}" in _CSS
            assert 'class="flow-step current"' not in flow_idle, flow_idle

            # 正在处理 line follows meta worker:phase; the Chinese phase
            # labels render, and phase flips change the SSE fingerprint.
            pconn = dbmod.connect(data)
            worker_mod.set_phase(pconn, e_run, "checks")
            fp_checks = _state_fingerprint(pconn)
            checks_html = render_page(data)
            assert "正在处理：" in checks_html and "跑自检中" in checks_html, checks_html
            assert 'class="now"' in checks_html, checks_html
            assert "正在跑" in checks_html, checks_html
            assert 'data-since="' in checks_html, checks_html
            worker_mod.set_phase(pconn, e_run, "prompt")
            fp_prompt = _state_fingerprint(pconn)
            assert fp_checks != fp_prompt, "指纹未随 phase 变化"
            prompt_html = render_page(data)
            assert "模型处理中" in prompt_html

            # #268/#270: each attempt gets its own stepper track: event link,
            # elapsed time, 5 compact steps, current highlighted.
            flow_cases = (
                ("claim", "领取", 0),
                ("prompt", "修改", 1),
                ("checks", "自检", 2),
                ("approval", "提 PR", 3),
            )
            for phase_key, label, done_count in flow_cases:
                worker_mod.set_phase(pconn, e_run, phase_key)
                phase_html = render_page(data)
                flow_block = phase_html.split(
                    '<section class="panel" id="flow">', 1
                )[1].split("</section>", 1)[0]
                assert f"事件 #{e_run}" in flow_block, (phase_key, flow_block)
                assert f'href="/event?id={e_run}"' in flow_block, flow_block
                assert 'class="flow-attempt"' in flow_block, flow_block
                assert 'role="list"' in flow_block, flow_block
                assert 'aria-label="流程进度：' in flow_block, flow_block
                assert flow_block.count('class="flow-dot"') == 5, \
                    (phase_key, flow_block)
                assert flow_block.count('class="flow-step done"') == done_count, \
                    (phase_key, flow_block)
                assert flow_block.count('class="flow-step current"') == 1, \
                    (phase_key, flow_block)
                assert (f'class="flow-step current" aria-current="step">'
                        f'<span class="flow-dot"></span>'
                        f'<span class="flow-label">{label}</span></div>'
                        ) in flow_block, (phase_key, flow_block)
                assert flow_block.count('class="flow-line done"') == done_count, \
                    (phase_key, flow_block)
                assert "已 " in flow_block, flow_block

            # Two live attempts render as two independent tracks.
            worker_mod.set_phase(pconn, e_run, "prompt")
            worker_mod.set_phase(pconn, e_wait, "checks")
            two_html = render_page(data)
            two_block = two_html.split(
                '<section class="panel" id="flow">', 1
            )[1].split("</section>", 1)[0]
            assert two_block.count('class="flow-attempt"') == 2, two_block
            assert f"事件 #{e_run}" in two_block and f"事件 #{e_wait}" in two_block, \
                two_block
            assert two_block.count('class="flow-dot"') == 10, two_block
            assert two_block.count('class="flow-step current"') == 2, two_block
            assert two_block.count('class="flow-step done"') == 3, two_block
            assert f'href="/event?id={e_wait}"' in two_block, two_block

            # Ending one attempt removes its track; ending the last goes idle.
            worker_mod.set_phase(pconn, e_wait, "done")
            one_html = render_page(data)
            one_block = one_html.split(
                '<section class="panel" id="flow">', 1
            )[1].split("</section>", 1)[0]
            assert one_block.count('class="flow-attempt"') == 1, one_block
            assert f"事件 #{e_run}" in one_block and f"事件 #{e_wait}" not in one_block
            worker_mod.set_phase(pconn, e_run, "done")
            done_html = render_page(data)
            done_block = done_html.split(
                '<section class="panel" id="flow">', 1
            )[1].split("</section>", 1)[0]
            assert "空闲" in done_block and 'class="flow-attempt"' not in done_block
            assert 'class="now' not in done_html and "正在处理：" not in done_html, \
                done_html

            # Old single-dict meta still renders as one track.
            legacy_stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
            pconn.execute(
                "UPDATE meta SET value=? WHERE key=?",
                (json.dumps({"event_id": e_run, "phase": "prompt",
                             "since": legacy_stamp}), worker_mod.PHASE_KEY),
            )
            pconn.commit()
            legacy_html = render_page(data)
            legacy_block = legacy_html.split(
                '<section class="panel" id="flow">', 1
            )[1].split("</section>", 1)[0]
            assert legacy_block.count('class="flow-attempt"') == 1, legacy_block
            assert f"事件 #{e_run}" in legacy_block, legacy_block
            assert legacy_block.count('class="flow-step current"') == 1, legacy_block

            # #268: a phase older than phase_timeout renders as idle.
            expired_since = (datetime.now(timezone.utc)
                             - timedelta(seconds=120)).isoformat(timespec="seconds")
            pconn.execute(
                "UPDATE meta SET value=? WHERE key=?",
                (json.dumps({"event_id": e_run, "phase": "claim",
                             "since": expired_since}), worker_mod.PHASE_KEY),
            )
            pconn.commit()
            expired_html = render_page(data)
            flow_expired = expired_html.split(
                '<section class="panel" id="flow">', 1
            )[1].split("</section>", 1)[0]
            assert "空闲" in flow_expired, flow_expired
            assert 'class="flow-step current"' not in flow_expired, flow_expired
            assert 'class="flow-attempt"' not in flow_expired, flow_expired

            pconn.execute("DELETE FROM meta WHERE key=?", (worker_mod.PHASE_KEY,))
            pconn.commit()
            pconn.close()
            no_phase_html = render_page(data)
            assert 'class="now' not in no_phase_html and "正在处理：" not in no_phase_html, \
                no_phase_html
            flow_no_phase = no_phase_html.split(
                '<section class="panel" id="flow">', 1
            )[1].split("</section>", 1)[0]
            assert "空闲" in flow_no_phase, flow_no_phase
            # The phase fixtures above wrote meta rows themselves; rebaseline
            # before checking the HTTP GET below stays read-only.
            data_before = digest(data)

            # Real HTTP GET on loopback, and only loopback.
            server = BoardServer(data, 0)
            host = str(server.server_address[0])
            port = int(server.server_address[1])
            assert host == BIND_HOST, f"只该绑 {BIND_HOST}，实际绑了 {host}"
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                hc = http.client.HTTPConnection(host, port, timeout=10)
                hc.request("GET", "/")
                resp = hc.getresponse()
                body = resp.read().decode("utf-8")
                assert resp.status == 200, resp.status
                assert resp.getheader("Content-Type", "").startswith("text/html"), \
                    resp.getheader("Content-Type")
                for marker in ("最近活动 · 最近 5 条", "今日花费", "最近决定",
                               "最近失败", "告警", "每日 PR",
                               'href="/approvals"', 'href="/prs"', 'href="/events"'):
                    assert marker in body, marker
                assert "https://github.com/cmyyy/wick/pull/4242" in body
                assert 'href="/event?id=' in body
                # #258: ?m is accepted but the home page always shows 近一年.
                assert "<h2>每日 PR · 近一年</h2>" in body, body
                hc.request("GET", "/?m=2026-11")
                mon_resp = hc.getresponse()
                mon_body = mon_resp.read().decode("utf-8")
                assert mon_resp.status == 200, mon_resp.status
                assert "<h2>每日 PR · 近一年</h2>" in mon_body, mon_body
                assert "上一月" not in mon_body, mon_body
                hc.request("GET", "/?m=abc")
                bad_m_resp = hc.getresponse()
                bad_m_body = bad_m_resp.read().decode("utf-8")
                assert bad_m_resp.status == 200, bad_m_resp.status
                assert "<h2>每日 PR · 近一年</h2>" in bad_m_body, bad_m_body
                hc.request("GET", f"/event?id={e_pr}")
                detail_resp = hc.getresponse()
                detail_body = detail_resp.read().decode("utf-8")
                assert detail_resp.status == 200, detail_resp.status
                assert detail_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("#10 有 PR 那条", "判定 auto", "只读了看板代码",
                               "12/12", 'href="https://github.com/cmyyy/wick/pull/4242"',
                               "PR #4242", "第一行摘要", 'class="diff-bar"',
                               'class="tab" aria-current="page" href="/events">活动</a>'):
                    assert marker in detail_body, (marker, detail_body)
                hc.request("GET", "/approvals")
                approvals_resp = hc.getresponse()
                approvals_body = approvals_resp.read().decode("utf-8")
                assert approvals_resp.status == 200, approvals_resp.status
                assert approvals_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("审批", "等待中的", "最近的",
                               'class="tab" aria-current="page" href="/approvals">审批</a>',
                               f"#{aid_wait} · 提 PR · 等待批准的标题",
                               f"python src/cli.py approve {aid_wait}"):
                    assert marker in approvals_body, (marker, approvals_body)
                hc.request("GET", "/prs")
                prs_resp = hc.getresponse()
                prs_body = prs_resp.read().decode("utf-8")
                assert prs_resp.status == 200, prs_resp.status
                assert prs_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("PR", "没有待合的 PR", "最近合并 / 关闭",
                               'class="tab" aria-current="page" href="/prs">PR</a>'):
                    assert marker in prs_body, (marker, prs_body)
                hc.request("GET", "/spend")
                spend_resp = hc.getresponse()
                spend_body = spend_resp.read().decode("utf-8")
                assert spend_resp.status == 200, spend_resp.status
                assert spend_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("花费", "每日花费 · 近 30 天", "最贵 10 个事件",
                               "¥", 'class="tab" aria-current="page" href="/spend">花费</a>',
                               'class="spend-chart"', 'class="spend-yaxis"',
                               'class="spend-table"'):
                    assert marker in spend_body, (marker, spend_body)
                assert "汇总" not in spend_body, spend_body
                assert spend_body.count('class="spend-day"') == 30, spend_body
                hc.request("GET", "/io")
                io_resp = hc.getresponse()
                io_body = io_resp.read().decode("utf-8")
                assert io_resp.status == 200, io_resp.status
                assert io_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("Inbox", "Outbox", "待领 ",
                               'class="tab" aria-current="page" href="/io">收发</a>'):
                    assert marker in io_body, (marker, io_body)
                hc.request("GET", "/spend?days=7")
                days_resp = hc.getresponse()
                days_body = days_resp.read().decode("utf-8")
                _today = date.today()
                range7 = (f"{(_today - timedelta(days=6)):%m-%d} ~ "
                          f"{_today:%m-%d}")
                range30 = (f"{(_today - timedelta(days=29)):%m-%d} ~ "
                           f"{_today:%m-%d}")
                assert days_resp.status == 200 and range7 in days_body, days_body
                assert "窗口" not in days_body, days_body
                assert days_body.count('class="spend-day"') == 7, days_body
                hc.request("GET", "/spend?days=2")
                bad_days_resp = hc.getresponse()
                bad_days_body = bad_days_resp.read().decode("utf-8")
                assert (bad_days_resp.status == 200 and range30 in bad_days_body
                        and "窗口" not in bad_days_body), bad_days_body
                hc.request("GET", "/spend?days=abc")
                bad_days_resp2 = hc.getresponse()
                bad_days_body2 = bad_days_resp2.read().decode("utf-8")
                assert (bad_days_resp2.status == 200 and range30 in bad_days_body2
                        and "窗口" not in bad_days_body2), bad_days_body2
                hc.request("GET", "/events?st=failed")
                ev_resp = hc.getresponse()
                ev_body = ev_resp.read().decode("utf-8")
                assert ev_resp.status == 200, ev_resp.status
                assert ev_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("<h1>活动</h1>",
                               'class="tab" aria-current="page" href="/events">活动</a>',
                               "失败的活",
                               '<a class="on" href="/events?st=failed">失败 4</a>',
                               "共 4 条 · 第 1 / 1 页"):
                    assert marker in ev_body, (marker, ev_body)
                assert "等待批准的活" not in ev_body
                hc.request("GET", "/events?page=2")
                ev2_resp = hc.getresponse()
                ev2_body = ev2_resp.read().decode("utf-8")
                assert ev2_resp.status == 200, ev2_resp.status
                assert ev2_resp.getheader("Content-Type", "").startswith("text/html")
                assert "共 34 条 · 第 2 / 2 页" in ev2_body, ev2_body
                assert "bulk-07" in ev2_body and "bulk-24" not in ev2_body
                for bad in ("/event?id=999999", "/event?id=abc", "/event", "/event?id="):
                    hc.request("GET", bad)
                    bad_resp = hc.getresponse()
                    bad_resp.read()
                    assert bad_resp.status == 404, (bad, bad_resp.status)
                hc.request("GET", "/nope")
                missing_resp = hc.getresponse()
                missing_resp.read()
                assert missing_resp.status == 404, missing_resp.status
                hc.close()
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=10)
            assert digest(data) == data_before, "HTTP GET 改动了数据库文件"

            # Real SSE stream: headers, `: connected`, and `data: reload`
            # once another connection writes to the database.
            sse_db = root / "sse.db"
            conn = dbmod.connect(sse_db)
            dbmod.enqueue(conn, "manual", "sse-0", {"title": "SSE 测试"})
            conn.commit()
            conn.close()
            sse_server = BoardServer(sse_db, 0)
            sse_host = str(sse_server.server_address[0])
            sse_port = int(sse_server.server_address[1])
            sse_thread = threading.Thread(target=sse_server.serve_forever, daemon=True)
            sse_thread.start()
            try:
                ec = http.client.HTTPConnection(sse_host, sse_port, timeout=5)
                ec.request("GET", "/events")
                eresp = ec.getresponse()
                assert eresp.status == 200, eresp.status
                assert eresp.getheader("Content-Type", "").startswith("text/event-stream"), \
                    eresp.getheader("Content-Type")
                assert eresp.getheader("Cache-Control") == "no-store", \
                    eresp.getheader("Cache-Control")
                first = eresp.readline()
                assert first.strip() == b": connected", first
                assert eresp.readline().strip() == b"", "connected 注释后应有空行"

                wconn = sqlite3.connect(str(sse_db))
                try:
                    wconn.execute("UPDATE events SET status='done' WHERE source_id='sse-0'")
                    wconn.commit()
                finally:
                    wconn.close()

                import socket
                saw_reload = False
                try:
                    while True:
                        line = eresp.readline()
                        if not line:
                            break
                        if line.strip() == b"data: reload":
                            saw_reload = True
                            break
                except (socket.timeout, TimeoutError) as exc:
                    raise AssertionError(f"5 秒内没读到 SSE data: reload: {exc!r}") from exc
                assert saw_reload, "SSE 没推送 data: reload"
                ec.close()

                # Heartbeat/lease writes alone must not reload; alive -> stale
                # flipping the fingerprint must push one reload.
                hconn = dbmod.connect(sse_db)
                dbmod.set_meta(hconn, worker_mod.HEARTBEAT_KEY,
                               f"board-selftest#1|fix|{dbmod.now()}")
                hconn.execute(
                    "INSERT OR REPLACE INTO worker_leases "
                    "(id, worker_id, pid, beat_at) VALUES (1, 'board-selftest#1', 1, ?)",
                    (dbmod.now(),))
                hconn.commit()
                hconn.close()

                ec2 = http.client.HTTPConnection(sse_host, sse_port, timeout=5)
                ec2.request("GET", "/events")
                eresp2 = ec2.getresponse()
                assert eresp2.status == 200, eresp2.status
                assert eresp2.readline().strip() == b": connected"
                assert eresp2.readline().strip() == b""

                wconn = sqlite3.connect(str(sse_db))
                try:
                    stamp = dbmod.now()
                    wconn.execute(
                        "UPDATE meta SET value=?, updated_at=? WHERE key=?",
                        (f"board-selftest#1|fix|{stamp}", stamp,
                         worker_mod.HEARTBEAT_KEY))
                    wconn.execute(
                        "UPDATE worker_leases SET beat_at=? WHERE id=1", (stamp,))
                    wconn.commit()
                finally:
                    wconn.close()

                ec2_sock = eresp2.fp.raw._sock
                import select
                readable, _, _ = select.select([ec2_sock], [], [], 3)
                if readable:
                    raise AssertionError(
                        f"只写心跳就收到 SSE: {eresp2.readline()!r}")

                stale_stamp = (datetime.now(timezone.utc)
                               - timedelta(seconds=worker_mod.HEARTBEAT_STALE + 5)
                               ).isoformat(timespec="seconds")
                wconn = sqlite3.connect(str(sse_db))
                try:
                    wconn.execute(
                        "UPDATE meta SET value=?, updated_at=? WHERE key=?",
                        (f"board-selftest#1|fix|{stale_stamp}", dbmod.now(),
                         worker_mod.HEARTBEAT_KEY))
                    wconn.commit()
                finally:
                    wconn.close()
                saw_stale_reload = False
                try:
                    while True:
                        line = eresp2.readline()
                        if not line:
                            break
                        if line.strip() == b"data: reload":
                            saw_stale_reload = True
                            break
                except (socket.timeout, TimeoutError) as exc:
                    raise AssertionError(
                        f"alive→stale 没读到 SSE data: reload: {exc!r}") from exc
                assert saw_stale_reload, "alive→stale 没推送 data: reload"
                ec2.close()
            finally:
                sse_server.shutdown()
                sse_server.server_close()
                sse_thread.join(timeout=10)

            # Settling the last waiting approval keeps the home page free of
            # the removed 「等待你批准」 KPI tile.
            conn = dbmod.connect(data)
            dbmod.decide_approval(conn, aid_wait, True)
            conn.close()
            settled_html = render_page(data)
            assert "等待你批准" not in settled_html, settled_html
            assert 'id="approve"' not in settled_html, settled_html
            assert "验收目标" not in settled_html, settled_html
            events_empty = render_events_page(data, "waiting", 1)
            assert "没有符合条件的记录" in events_empty, events_empty
            assert "共 0 条 · 第 1 / 1 页" in events_empty

            # #266: six pages share the topbar; each highlights its own tab
            # with aria-current="page", and the old back/crumb chrome is gone.
            for name, page, href, label in (
                ("home", data_html, "/", "总览"),
                ("events", events_p1, "/events", "活动"),
                ("event", detail_html, "/events", "活动"),
                ("spend", spend_html, "/spend", "花费"),
                ("prs", prs_html, "/prs", "PR"),
                ("approvals", approvals_html, "/approvals", "审批"),
                ("io", io_html, "/io", "收发"),
            ):
                assert f'aria-current="page" href="{href}">{label}</a>' in page, name
                assert page.count('class="tab"') == 6, name
                assert 'class="crumbs"' not in page, name
                assert 'class="btn" href="/">看板</a>' not in page, name

            # No arrow glyphs anywhere in rendered HTML; navigation uses buttons.
            for name, page in (("missing", missing_html), ("empty", empty_html),
                               ("home", data_html), ("detail", detail_html),
                               ("events1", events_p1), ("events2", events_p2),
                               ("approvals", approvals_html), ("prs", prs_html),
                               ("spend", spend_html), ("io", io_html),
                               ("heat", heat_page), ("nov", nov_page)):
                for arrow in ("←", "→", "‹", "›"):
                    if arrow == "→" and name == "detail":
                        # #270: the header time range uses exactly one arrow.
                        assert page.count("→") == 1 and re.search(
                            r"\d{2}-\d{2} \d{2}:\d{2} → \d{2}:\d{2}", page), page
                        continue
                    assert arrow not in page, (name, arrow)

            # Heartbeat staleness also renders (STALE) with a bad dot.
            conn = dbmod.connect(data)
            old_stamp = (datetime.now(timezone.utc)
                         - timedelta(seconds=worker_mod.HEARTBEAT_STALE + 5)
                         ).isoformat(timespec="seconds")
            dbmod.set_meta(conn, worker_mod.HEARTBEAT_KEY,
                           f"board-selftest#1|fix|{old_stamp}")
            conn.close()
            stale_html = render_page(data)
            assert "worker STALE" in stale_html and "worker alive" not in stale_html, \
                stale_html
            assert '<span class="dot bad"></span>' in stale_html, stale_html
    finally:
        if original_daily is None:
            os.environ.pop("WICK_DAILY_BUDGET", None)
        else:
            os.environ["WICK_DAILY_BUDGET"] = original_daily
        if original_usd_cny is None:
            os.environ.pop("WICK_USD_CNY", None)
        else:
            os.environ["WICK_USD_CNY"] = original_usd_cny

    print("board.py selftest OK: Linear 单主色、KPI 双卡分色（紫花费 / 蓝合 PR）/ "
          "每日 PR 近一年年历热力图（53 周列 × 7 天行、GitHub 五档绿、月份与 M/W/F 刻度）/ "
          "最近活动 5 条（标题优先 PR 标题）与 self_alarm 过滤 / "
          "/events 筛选分页、状态分布条、近 30 天柱图、chips 计数、底部分页 / "
          "侧栏决定堆叠条、失败计数+入口、告警已恢复 / /approvals 决定占比条 / "
          "/spend 人民币汇总、逐日、最贵事件 / "
          "只绑 127.0.0.1 / 只读不写库 / SSE 改库推送 data: reload + 更新闪烁 / "
          "prefers-reduced-motion")
    return 0
