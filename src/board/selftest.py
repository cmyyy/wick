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
from .outbox_page import render_outbox_page
from .prs import render_prs_page
from .server import BoardServer
from .spend import render_spend_page
from .theme import _CSS
from .widgets import _NAV_TABS, _event_badge, _pr_heatmap_html, _progress_row_html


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

    def assert_sidebar(page: str, active: str | None = None) -> None:
        assert 'class="side"' in page, page[:400]
        assert 'class="tabs"' not in page and 'class="topbar' not in page
        assert page.count('class="side-nav"') == 1
        for key, label, href in _NAV_TABS:
            assert f'href="{href}">{label}</a>' in page, (key, label)
        if active is not None:
            label = next(lbl for key, lbl, _ in _NAV_TABS if key == active)
            href = next(h for key, _, h in _NAV_TABS if key == active)
            assert f'aria-current="page" href="{href}">{label}</a>' in page, active
        assert "心跳" not in page and "data-beat" not in page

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
            assert_sidebar(missing_html, "home")
            for marker in ("今日花费", "待合 PR", "近 30 天",
                           "每日 PR", "发件箱", "最近活动",
                           "告警", "无未恢复告警", "还没有 PR 状态",
                           "在途任务 空闲"):
                assert marker in missing_html, (marker, missing_html[:600])
            assert 'id="journey"' not in missing_html
            for banned in ("PR 都合了", "队列空了", "≈ $", "等待新 issue",
                           "状态更新于 刚刚", "查看全部", "修改"):
                assert banned not in missing_html, banned
            assert "验收目标" not in missing_html
            assert "无需批准" not in missing_html

            # Empty DB (schema present, no rows) renders without writing.
            empty = root / "empty.db"
            dbmod.connect(empty).close()
            empty_before = digest(empty)
            empty_html = render_page(empty)
            assert digest(empty) == empty_before, "空库渲染改动了数据库文件"
            assert_sidebar(empty_html, "home")
            for marker in ("在途任务 空闲",
                           "（暂无决定）",
                           '<a class="fail-num" href="/events?st=failed">0</a>',
                           "还没有投递", "全部 0", "无未恢复告警",
                           'class="alarm-bar"'):
                assert marker in empty_html, (marker, empty_html[:600])
            assert 'id="journey"' not in empty_html
            assert "最近告警" not in empty_html
            assert "近 30 天人工决定" not in empty_html
            assert 'class="now' not in empty_html
            assert 'class="alarm-banner"' not in empty_html
            for banned in ("PR 都合了", "队列空了", "≈ $", "修改"):
                assert banned not in empty_html, banned

            # Global v6 CSS contract.
            for css in (
                "--bg:#f4f5f7", "--accent:#0d9488", "--accent2:#0f766e",
                ".bento{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:14px}",
                "main{flex:1;padding:22px 26px 40px}",
                ".side{width:176px;flex:0 0 176px;position:sticky;top:0",
                ".card{position:relative;background:var(--panel);border-radius:16px;",
                "padding:16px 18px",
                ".card.hl:hover{box-shadow:0 8px 24px rgba(15,23,42,.09);transform:translateY(-1px)}",
                ".chip-link{", "height:22px;padding:0 10px;border-radius:999px;border:1px solid var(--line);",
                ":focus-visible{outline:2px solid var(--accent);outline-offset:2px}",
                "@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}",
                ".heat-cell.lv0{background:#e9edf1}",
                ".heat-cell.lv1{background:#cdeee6}",
                ".heat-cell.lv2{background:#8ddcc9}",
                ".heat-cell.lv3{background:#3bb69c}",
                ".heat-cell.lv4{background:#0d9488}",
                ".journey-lane+.journey-lane{border-top:1px solid var(--line2);",
                "grid-template-columns:88px minmax(0,1fr) auto 78px",
            ):
                assert css in _CSS, css
            assert ".dec-seg.human{background:var(--accent)}" in _CSS
            assert ".dec-seg.reject{background:var(--bad)}" in _CSS
            assert "@keyframes update-flash" in _CSS
            assert "radial-gradient" not in _CSS and "linear-gradient" not in _CSS
            # #296: one font scale, one sans variable, no 土黄 left.
            sizes = {float(s) for s in re.findall(r"font-size:([\d.]+)px", _CSS)}
            assert sizes <= {12, 13, 14, 18, 24, 28}, sizes
            assert 'font-family:"Segoe UI"' not in _CSS
            for gone_color in ("b45309", "fef3c7", "92400e", "fff4e0",
                               "180, 83, 9", "180,83,9", "--warn"):
                assert gone_color not in _CSS, gone_color
            row_css = [line for line in _CSS.splitlines() if line.startswith(".row{")]
            assert row_css and "88px minmax(0,1fr) 88px" in row_css[0], row_css
            assert ".row .sub.issue{" not in _CSS
            for rule in (
                ".badge.done{color:var(--p-ok-ink);background:var(--p-ok-bg)}",
                ".badge.fail{color:var(--p-bad-ink);background:var(--p-bad-bg)}",
                ".badge.pr{color:var(--p-info-ink);background:var(--p-info-bg)}",
                ".badge.wait{color:var(--p-warn-ink);background:var(--p-warn-bg)}",
                ".badge.merged{color:var(--p-ok-ink);background:var(--p-ok-bg)}",
                ".badge.closed{color:var(--p-idle-ink);background:var(--p-idle-bg)}",
            ):
                assert rule in _CSS, rule
            for line in _CSS.splitlines():
                if re.search(r"\.badge(?=[.{ :,])", line):
                    assert "border:1px" not in line, line
            board_dir = Path(__file__).resolve().parent
            old_purple = ("#" + "5b5bd6", "#" + "4f4fc9")
            for src in board_dir.glob("*.py"):
                src_text = src.read_text(encoding="utf-8")
                for gone in old_purple:
                    assert gone not in src_text, (src.name, gone)

            # The read-only connection itself refuses writes.
            ro = connect_ro(empty)
            assert ro is not None
            try:
                try:
                    ro.execute(
                        "INSERT INTO meta (key, value, updated_at) VALUES ('x', 'y', 'z')")
                except sqlite3.OperationalError:
                    pass
                else:
                    raise AssertionError("只读连接竟然能写入")
            finally:
                ro.close()

            # ---------------------------------------------------------- main data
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
            did_failed = dbmod.add_delivery(conn, e_pr, "失败投递内容")
            assert did_failed is not None
            conn.execute(
                "UPDATE deliveries SET status='failed', attempts=2 WHERE id=?",
                (did_failed,))
            dbmod.add_delivery(conn, e_pr, "排队投递内容")
            dbmod.add_delivery(conn, e_pr, "长" * 250)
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

            aid_rej = dbmod.request_approval(conn, None, "提 PR", {"title": "被驳回"})
            assert aid_rej is not None
            dbmod.decide_approval(conn, aid_rej, False)
            aid_auto = dbmod.request_approval(
                conn, None, "提 PR", {"title": "自动放行的那条"})
            assert aid_auto is not None
            dbmod.mark_auto_approved(conn, aid_auto, "改动小而可逆")

            for i in range(1, 5):
                conn.execute(
                    "INSERT INTO approvals (event_id, action, detail, status, created_at, decided_at) "
                    "VALUES (NULL, '提 PR', ?, 'approved', ?, ?)",
                    (json.dumps({"number": 100 + i, "title": f"旧决定-{i}"},
                                ensure_ascii=False),
                     f"2021-01-0{i}T00:00:00+00:00",
                     f"2021-01-0{i}T00:00:00+00:00"),
                )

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

            for i in range(1, 4):
                stamp = f"2020-01-0{i}T00:00:00+00:00"
                conn.execute(
                    "INSERT INTO events (dedupe_key, source_type, source_id, payload, status, "
                    "created_at, updated_at, error) VALUES (?, 'manual', ?, '{}', 'failed', ?, ?, ?)",
                    (f"selftest-fail-{i}", f"old-fail-{i}", stamp, stamp, f"旧失败 {i}"),
                )

            for i in range(25):
                dbmod.enqueue(conn, "manual", f"bulk-{i:02d}", {"title": f"批量 {i}"})
            conn.execute(
                "UPDATE events SET updated_at='2020-01-01T00:00:00+00:00' "
                "WHERE source_id LIKE 'bulk-%'"
            )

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
            assert_sidebar(data_html, "home")
            for marker in (
                "更新于 ",
                '<span class="brand-dot"></span>wick</div>',
                "后台运行中",
                'id="spend"', "今日花费", "¥0.86",
                "¥36.00 上限", "2 次调用 · 1.2k tokens · 近 7 天 ¥4.46",
                'class="spend-progress"><i style="width:2.4%"></i>',
                'class="spend7"', 'class="spend7-col',
                'class="spend7-cap"', 'class="spend7-val"',
                'class="spark-axis"', "7 天前", "今天",
                'id="merge"', "待合 PR", "还没有 PR 状态",
                'id="decisions"', "近 30 天", 'id="failures"',
                "自动 1", "人批 1", "驳回 1",
                '<a class="fail-num" href="/events?st=failed">1</a>',
                "执行失败 · 最近 ",
                'id="journey"', "在途任务", "0 在跑 · 28 待领",
                'id="heatmap"', "每日 PR", 'class="heat-months"',
                ">1月</span>", ">12月</span>",
                'id="outbox"', "发件箱", "投递成功 1", "投递失败 1",
                'href="/outbox"',
                'id="progress"', "最近活动", "全部 34",
                'id="alarm"', "告警", "无未恢复告警 · 上次：",
                "GitHub 轮询:down:SSL",
                'class="alarm-banner"', "告警：GitHub 轮询:down:SSL · ",
                'new EventSource("/events")',
                "失败的活", "正在跑", "排队的活",
                ">待批准<", ">已提 PR<", ">执行失败<", ">进行中<", ">排队<",
                'title="https://github.com/cmyyy/wick/pull/4242"',
                ">PR #4242<",
                'class="dec-bar"', 'class="dec-seg auto"',
                'class="dec-seg human"', 'class="dec-seg reject"',
                "补上只读看板", "等待批准的 PR 标题",
            ):
                assert marker in data_html, (marker, data_html[:800])
            for banned in ("PR 都合了", "队列空了", "≈ $", "等待新 issue",
                           "状态更新于 刚刚", "查看全部", "修改",
                           "最近活动 · 最近 5 条", "Inbox · 待领", "<h2>Outbox</h2>"):
                assert banned not in data_html, banned
            assert 'id="alarm"' in data_html
            assert "在途任务 空闲" not in data_html
            assert "第一行错误" not in data_html
            assert "第二行不该出现" not in data_html
            assert "old-fail-1" not in data_html
            assert 'id="approve"' not in data_html
            assert "等待你批准" not in data_html
            assert data_html.count('class="spark-axis"') == 1
            assert data_html.count('class="row progress-row') == 6, \
                data_html.count('class="row progress-row')
            assert data_html.count('class="card hl span-8 row-2"') == 1
            assert data_html.count('class="card hl span-4"') == 2
            assert data_html.count('class="card span-12"') == 5
            assert 'href="/approvals"' in data_html and 'href="/prs"' in data_html
            assert 'href="/spend"' in data_html and 'href="/events"' in data_html
            assert 'class="chip-link" href="/spend">明细</a>' in data_html
            assert 'class="chip-link" href="/prs">全部</a>' in data_html
            assert 'class="chip-link" href="/approvals">审批</a>' in data_html
            assert 'class="chip-link" href="/events">全部 34</a>' in data_html
            assert 'class="chip-link" href="/outbox">全部</a>' in data_html
            assert "查看明细" not in data_html
            assert data_html.count('<svg') == 1
            assert '<svg class="spark"' not in data_html
            assert 'stroke-dasharray="3 3"' not in data_html
            assert 'data-view="line"' in data_html
            assert 'id="pr-curve"' in data_html
            assert 'id="pr-heat"' in data_html
            spend7_block = data_html.split('<div class="spend7">', 1)[1].split(
                '<div class="spark-axis">', 1)[0]
            assert "上限" not in spend7_block, spend7_block
            assert spend7_block.count('class="spend7-col') == 7, spend7_block
            assert "今天" in data_html.split('class="spark-axis"', 1)[1][:400]
            manual_row = _progress_row_html({
                "id": 0, "source_id": "2026-12-31T14:34:23+00:00-0378ea",
                "payload": "{}", "status": "done",
                "updated_at": "2026-12-31T14:34:23+00:00",
            }, [], {})
            assert "12-31 14:34 · 0378ea" not in manual_row, manual_row
            assert 'class="sub issue"' not in manual_row
            assert 'class="alarm-bar"' in data_html
            assert 'class="alarm-bar open"' not in data_html
            assert 'class="journey-badge pending">待领</span>' in data_html

            # Outbox home card and /outbox page.
            assert "投递成功 1" in data_html and "投递失败 1" in data_html
            assert "<h2>发件箱</h2>" in data_html
            assert 'class="badge sent">投递成功</span>' in data_html
            assert 'class="badge failed">投递失败</span>' in data_html
            outbox_html = render_outbox_page(data)
            assert_sidebar(outbox_html)
            # Shortened URLs in body, original kept in title.
            url_db = root / "outbox-url.db"
            uconn = dbmod.connect(url_db)
            e_u, _ = dbmod.enqueue(uconn, "manual", "url", {"title": "url"})
            url_body = ("进展 · 已提 PR: https://github.com/cmyyy/wick/pull/304"
                        " · issue https://github.com/cmyyy/wick/issues/305")
            assert dbmod.add_delivery(uconn, e_u, url_body) is not None
            uconn.commit()
            uconn.close()
            url_home = render_page(url_db)
            assert "PR #304" in url_home and ">#305<" not in url_home
            assert f'title="{url_body}"' in url_home
            assert "进展 · 已提 PR: PR #304 · issue #305" in url_home
            url_page = render_outbox_page(url_db)
            assert "进展 · 已提 PR: PR #304 · issue #305" in url_page
            assert f'title="{url_body}"' in url_page
            for marker in (
                "<h2>发件箱</h2>",
                'href="/outbox?st=all"', 'href="/outbox?st=sent"',
                'href="/outbox?st=failed"', 'href="/outbox?st=queued"',
                ">全部</a>", ">投递成功</a>", ">投递失败</a>", ">排队中</a>",
                'class="outbox-row"', "已提 PR #4242",
                'class="badge sent">投递成功</span>',
                'class="badge failed">投递失败</span>',
                'class="ob-attempts">×2</span>',
                f'href="/event?id={e_pr}"',
                "共 5 条 · 第 1 / 1 页",
                'class="bento"',
            ):
                assert marker in outbox_html, (marker, outbox_html[:800])
            assert 'class="panel"' not in outbox_html
            assert "grid-template-columns:88px minmax(0,1fr) auto 78px" in _CSS
            assert "grid-template-columns:auto minmax(0,1fr) 92px 88px" in _CSS
            outbox_p2 = render_outbox_page(data, "all", 2)
            assert "共 5 条 · 第 1 / 1 页" in outbox_p2
            sent_outbox = render_outbox_page(data, "sent")
            assert '<a class="on" href="/outbox?st=sent">投递成功</a>' in sent_outbox
            assert "已提 PR #4242" in sent_outbox
            assert "失败投递内容" not in sent_outbox
            failed_outbox = render_outbox_page(data, "failed")
            assert '<a class="on" href="/outbox?st=failed">投递失败</a>' in failed_outbox
            assert "失败投递内容" in failed_outbox and "×2" in failed_outbox
            assert "已提 PR #4242" not in failed_outbox
            queued_outbox = render_outbox_page(data, "queued")
            assert '<a class="on" href="/outbox?st=queued">排队中</a>' in queued_outbox
            assert "排队投递内容" in queued_outbox
            assert "失败投递内容" not in queued_outbox
            bad_outbox = render_outbox_page(data, "bogus")
            assert '<a class="on" href="/outbox?st=all">全部</a>' in bad_outbox

            # Heatmap: default 90 days = 13 weeks * 7 rows; ?heat=all = 52 weeks.
            heat_today = date(2026, 12, 27)
            heat_page = render_page(data, today=heat_today)
            heat_block = heat_page.split('<section class="card span-12" id="heatmap">', 1)[1] \
                .split("</section>", 1)[0]
            assert "<h2>每日 PR</h2>" in heat_block, heat_block
            heat_grid = heat_block.split('<div class="heat-grid">', 1)[1] \
                .split("</div>", 1)[0]
            assert heat_grid.count('class="heat-cell ') == 13 * 7, \
                heat_grid.count('class="heat-cell ')
            assert "--weeks:13" in heat_block
            assert '<a class="on" href="/?heat=90">近 90 天</a>' in heat_block
            assert '<a href="/?heat=all">全年</a>' in heat_block
            assert heat_grid.count("title=") == 13 * 7
            assert heat_block.count('class="heat-month"') == 4
            for month in (9, 10, 11, 12):
                assert f">{month}月</span>" in heat_block, month
            assert "少" in heat_block and "多" in heat_block
            assert 'class="heat-weekdays"' in heat_block

            heat_all_page = render_page(data, today=heat_today, heat="all")
            heat_all_block = heat_all_page.split(
                '<section class="card span-12" id="heatmap">', 1)[1] \
                .split("</section>", 1)[0]
            heat_all_grid = heat_all_block.split('<div class="heat-grid">', 1)[1] \
                .split("</div>", 1)[0]
            assert heat_all_grid.count('class="heat-cell ') == 52 * 7, \
                heat_all_grid.count('class="heat-cell ')
            assert "--weeks:52" in heat_all_block
            assert '<a href="/?heat=90">近 90 天</a>' in heat_all_block
            assert '<a class="on" href="/?heat=all">全年</a>' in heat_all_block
            assert heat_all_block.count('class="heat-month"') == 13
            assert heat_all_block.count('class="heat-cell ') != \
                heat_block.count('class="heat-cell ')

            # #268: heatmap counts PR creation days from github:pr_states.
            heat_pr_db = root / "heat-pr.db"
            hp = dbmod.connect(heat_pr_db)

            def local_stamp(year: int, month: int, day: int) -> str:
                local = datetime(year, month, day, 12, 0, 0).astimezone()
                return local.astimezone(timezone.utc).isoformat(timespec="seconds")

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
            hp.commit()
            hp.close()
            hpro = connect_ro(heat_pr_db)
            assert hpro is not None
            try:
                created_html = _pr_heatmap_html(hpro, today=date(2026, 12, 27))
            finally:
                hpro.close()
            assert 'title="2026-11-20 · 1 个 PR"' in created_html, created_html[:500]
            assert 'title="2026-12-25 · 0 个 PR"' in created_html, created_html[:500]
            counted_days = re.findall(
                r'class="heat-cell lv[1-4][^"]*" title="(\d{4}-\d{2}-\d{2})',
                created_html)
            assert counted_days and min(counted_days) == "2026-11-20", counted_days

            # ---------------------------------------------------------- journey
            jdb = root / "journey.db"
            jconn = dbmod.connect(jdb)
            e_j1, _ = dbmod.enqueue(jconn, "manual", "j1", {"title": "旅程一号"})
            e_j2, _ = dbmod.enqueue(jconn, "manual", "j2", {"title": "旅程二号"})
            assert dbmod.claim_next(jconn, "j-w1") is not None
            assert dbmod.claim_next(jconn, "j-w2") is not None
            due_local = datetime.now().astimezone().replace(
                hour=14, minute=5, second=0, microsecond=0)
            e_p1, _ = dbmod.enqueue(
                jconn, "github_issue", "cmyyy/wick#99", {"title": "待领的活"},
                due_at=due_local.astimezone(timezone.utc).isoformat(timespec="seconds"))
            worker_mod.set_phase(jconn, e_j1, "prompt")
            worker_mod.set_phase(jconn, e_j2, "checks")
            jconn.close()
            journey_html = render_page(jdb)
            journey_block = journey_html.split('<section class="card span-12" id="journey">', 1)[1] \
                .split("</section>", 1)[0]
            assert "2 在跑 · 1 待领" in journey_block, journey_block
            assert journey_block.count('class="journey-lane"') == 3, journey_block
            assert journey_block.count('class="journey-badge run"') == 2, journey_block
            assert journey_block.count('class="journey-badge pending"') == 1, journey_block
            assert ">执行中<" in journey_block and ">待领<" in journey_block
            assert "旅程一号" in journey_block and "旅程二号" in journey_block
            assert "待领的活" in journey_block
            assert f"#{e_j1}" in journey_block and f"#{e_p1}" in journey_block
            assert 'data-since="' in journey_block
            assert "⏰ 14:05" in journey_block
            assert ">领取</span>" in journey_block
            assert ">执行</span>" in journey_block
            assert ">自检</span>" in journey_block
            assert ">提 PR</span>" in journey_block
            assert ">完成</span>" in journey_block
            assert ">修改</span>" not in journey_block
            assert "修改" not in journey_block
            assert 'class="jstep current" aria-current="step"><span class="jdot"></span>' \
                   '<span class="jlabel">执行</span></div>' in journey_block
            assert 'class="jstep current" aria-current="step"><span class="jdot"></span>' \
                   '<span class="jlabel">自检</span></div>' in journey_block
            # Empty journey: card hidden, idle meta sits on the alarm header.
            ej_h = render_page(empty)
            assert 'id="journey"' not in ej_h
            assert "在途任务 空闲" in ej_h
            assert 'class="journey-lane' not in ej_h

            # ---------------------------------------------------------- detail
            detail_html = render_event_page(data, e_pr)
            assert detail_html is not None
            assert_sidebar(detail_html, "events")
            for marker in (
                "#10 有 PR 那条", ">已提 PR<",
                'class="badge ev-badge pr"',
                'class="ev-meta"', f"#{e_pr}", "尝试 1",
                f'<span class="ev-id"><span class="ev-run">run</span> #{e_pr}</span>',
                'href="https://github.com/cmyyy/wick/pull/4242"',
                ">PR #4242</a>",
                'class="ev-stats"', "花费", "¥0.86",
                "调用", ">2<", "Tokens", "1.2k", "耗时",
                'class="ev-judge"', 'class="ev-kv"',
                "判定 auto", 'title="改动小而可逆"',
                "复核 auto", 'title="只读了看板代码"', "自检 12/12",
                '<details class="fold fold-inline">', "<summary>复核理由</summary>",
                "<p>只读了看板代码</p>",
                'class="diff-bar"', 'class="diff-seg add"',
                'class="diff-seg del"', ">+12<", ">-3<",
                'aria-label="改动 +12/-3"',
                'class="file-dir">src/</div>',
                'class="file-name">board.py</div>',
                'class="file-dir">./</div>',
                'class="file-name">README.md</div>',
                '<dl class="change-dl">', "<dt>提交</dt>", "abc123",
                "<dt>分支</dt>", 'title="wick/issue-10"', "wick/issue-10",
                "<summary>第一行摘要</summary>", "第二行摘要",
                'class="dump"',
                "已提 PR #4242",
                "<h3>结论</h3>",
                'class="bento"', "github_issue cmyyy/wick#10",
                "创建", "更新",
            ):
                assert marker in detail_html, (marker, detail_html[:800])
            assert detail_html.count('class="lnode') == 5, detail_html
            assert detail_html.count('class="lnode done"') == 5, detail_html
            assert ('<span class="jlabel">执行</span>'
                    in detail_html.split('class="lnode')[2]), detail_html
            assert 'class="panel"' not in detail_html
            assert "≈ $" not in detail_html
            assert "来源 GitHub issue" not in detail_html, detail_html
            assert 'class="chips ev-chips"' not in detail_html
            assert "grid-template-columns:repeat(4,1fr)" in _CSS
            assert ".ev-meta .ev-badge{border:0" in _CSS
            assert "height:5px;border-radius:3px" in _CSS
            assert "<h2>判定</h2>" not in detail_html
            assert 'class="kv"' not in detail_html
            assert '<section class="panel"' not in detail_html
            assert "长" * 201 not in detail_html and "长" * 200 in detail_html
            assert "None" not in detail_html
            assert "<script" not in detail_html.lower()
            assert "<form" not in detail_html.lower() and "<button" not in detail_html.lower()

            # ---------------------------------------------------------- events
            conn = dbmod.connect(data)
            dbmod.set_meta(conn, PR_STATES_KEY, json.dumps({
                "fetched_at": dbmod.now(),
                "prs": {"4242": "open", "205": "merged", "214": "closed"},
            }))
            conn.commit()
            conn.close()
            events_failed = render_events_page(data, "failed", 1)
            assert_sidebar(events_failed, "events")
            assert events_failed.count('<div class="row progress-row failed"') == 4, \
                events_failed.count('<div class="row progress-row failed"')
            assert ">—<" not in events_failed
            assert "失败的活" in events_failed and "等待批准的活" not in events_failed
            assert '<a class="on" href="/events?st=failed">执行失败 4</a>' in events_failed
            assert "待批准" in events_failed and "等审批" not in events_failed
            assert events_failed.count("共 4 条 · 第 1 / 1 页") == 1
            assert 'class="bento"' in events_failed
            assert 'class="panel"' not in events_failed

            events_waiting = render_events_page(data, "waiting", 1)
            assert "等待批准的 PR 标题" in events_waiting
            assert "失败的活" not in events_waiting
            assert '<a class="on" href="/events?st=waiting">待批准 1</a>' in events_waiting

            events_open = render_events_page(data, "open", 1)
            assert "补上只读看板" in events_open
            assert '<a class="on" href="/events?st=open">PR 待合 1</a>' in events_open

            events_merged = render_events_page(data, "merged", 1)
            assert "无记录" in events_merged
            assert "共 0 条 · 第 1 / 1 页" in events_merged

            events_done = render_events_page(data, "done", 1)
            assert "昨日花费" in events_done
            assert '<a class="on" href="/events?st=done">完成 1</a>' in events_done
            assert "共 1 条 · 第 1 / 1 页" in events_done

            events_other = render_events_page(data, "other", 1)
            assert "其他 <b>27</b>" in events_other
            assert "共 27 条 · 第 1 / 2 页" in events_other
            assert events_other.count('class="row progress-row') == 25
            assert events_other.count('<div class="row progress-row') == 25
            assert "正在跑" in events_other and "失败的活" not in events_other

            events_p1 = render_events_page(data, "all", 1)
            events_p2 = render_events_page(data, "all", 2)
            assert "共 34 条 · 第 1 / 2 页" in events_p1
            assert "共 34 条 · 第 2 / 2 页" in events_p2
            assert events_p1.count('class="row progress-row') == 25
            assert events_p2.count('class="row progress-row') == 9
            assert "批量 24" in events_p1 and "批量 24" not in events_p2
            assert "批量 7" in events_p2 and "批量 7" not in events_p1
            assert '<a class="on" href="/events?st=all">全部 34</a>' in events_p1
            assert 'href="/events?st=all&amp;page=2"' in events_p1
            assert 'href="/events?st=all&amp;page=1"' in events_p2
            assert '<span class="btn disabled">上一页</span>' in events_p1
            assert '<span class="btn disabled">下一页</span>' in events_p2
            assert 'class="btn" href="/events?st=all&amp;page=2">下一页</a>' in events_p1
            assert 'class="btn" href="/events?st=all&amp;page=1">上一页</a>' in events_p2
            assert 'href="/event?id=' in events_p1
            events_bad = render_events_page(data, "bogus", 0)
            assert "共 34 条 · 第 1 / 2 页" in events_bad
            for marker in ('class="ev-status-bar"',
                           'class="ev-status-seg done"',
                           'class="ev-status-seg open"',
                           'class="ev-status-seg fail"',
                           'class="ev-status-seg waiting"',
                           'class="ev-status-seg other"',
                           'class="ev-status-swatch merged"',
                           'class="ev-status-swatch done"',
                           'class="ev-status-swatch open"',
                           'class="ev-status-swatch closed"',
                           'class="ev-status-swatch fail"',
                           'class="ev-status-swatch waiting"',
                           'class="ev-status-swatch other"',
                           'class="ev-status-key"',
                           "已合并 <b>0</b>", "完成 <b>1</b>", "PR 待合 <b>1</b>",
                           "已关闭 <b>0</b>",
                           "执行失败 <b>4</b>", "待批准 <b>1</b>", "其他 <b>27</b>",
                           "近 30 天活动", 'class="ev-day"',
                           'class="ev-daily-axis"', "30 天前", "今天",
                           'class="ev-daily-gridline"',
                           '<h2>状态分布</h2>'):
                assert marker in events_p1, (marker, events_p1[:800])
            assert "ev-daily-label" not in events_p1
            ev_axis = events_p1.split('<div class="ev-daily-axis">', 1)[1] \
                .split("</div>", 1)[0]
            assert ev_axis.count("<span>") == 7, ev_axis
            assert 'class="pager pager-bottom"' not in events_p1
            assert "等审批" not in events_p1
            assert events_p1.count("共 34 条 · 第 1 / 2 页") == 1
            assert events_p1.count('class="ev-day"') == 30
            today_local = datetime.now().astimezone().date()
            assert f'title="{today_local:%m-%d} · 30 条"' in events_p1
            assert 'class="ev-peak">30</span>' in events_p1
            assert events_p1.count('href="/events?st=all&amp;page=2"') == 1
            assert events_p2.count('href="/events?st=all&amp;page=1"') == 1
            assert 'class="bento"' in events_p1
            assert 'class="panel"' not in events_p1

            # ---------------------------------------------------------- approvals
            approvals_html = render_approvals_page(data)
            assert_sidebar(approvals_html, "approvals")
            for marker in (
                "<h2>待批准</h2>", "最近决定",
                "近 30 天决定占比", 'class="dec-bar"',
                'class="dec-seg auto"', 'class="dec-seg human"',
                'class="dec-seg reject"',
                "自动 1", "人批 1", "驳回 1",
                f"#{aid_wait} · 提 PR · 等待批准的标题",
                f"python src/cli.py approve {aid_wait}",
                "已批", "已拒", "自动",
                f'href="/event?id={e_pr}"',
                'class="appr-row"', 'class="appr-id"',
                'class="appr-state approved">已批</span>',
                'class="appr-state rejected">已拒</span>',
                'class="appr-state auto">自动</span>',
                'class="appr-title"', 'class="appr-when"',
                'class="bento"',
            ):
                assert marker in approvals_html, (marker, approvals_html[:800])
            assert 'class="panel"' not in approvals_html

            # ---------------------------------------------------------- prs
            prs_html = render_prs_page(data)
            assert_sidebar(prs_html, "prs")
            for marker in ("待你合", "最近合并 / 关闭",
                           "PR #4242", "issue #10 有 PR 那条", "待你合",
                           'href="https://github.com/cmyyy/wick/pull/4242"',
                           "显示最近 20 条", 'class="pr-row"', 'class="bento"'):
                assert marker in prs_html, (marker, prs_html[:800])
            assert "没有 —— PR 都合了" not in prs_html
            assert "PR 状态" not in prs_html
            assert 'class="panel"' not in prs_html
            assert ">—<" not in prs_html
            assert "grid-template-columns:88px 88px minmax(0,1fr) 72px" in _CSS

            # ---------------------------------------------------------- spend
            spend_html = render_spend_page(data)
            assert_sidebar(spend_html, "spend")
            today_spend = datetime.now().astimezone().date()
            for marker in (
                f"{(today_spend - timedelta(days=29)):%m-%d} ~ "
                f"{today_spend:%m-%d}",
                'class="spend-range"', "今日", "近 7 天", "近 30 天", "累计总花费", "日均",
                "每日花费 · 近 30 天", 'class="spend-chart"',
                'class="spend-bars"', 'class="spend-axis"',
                'class="spend-tick"', 'class="spend-table"',
                "最贵 10 个事件 · 全部时间",
                "<th>日期</th>", '<th class="num">花费</th>',
                '<th class="num">调用</th>', '<th class="num">Tokens</th>',
                '<a class="on" href="/spend?days=30">30 天</a>',
                'href="/spend?days=7"', 'href="/spend?days=90"',
                f'title="{today_spend:%m-%d} · ¥0.86 · 2 次调用"',
                'class="spend-bar today"', 'title="1,234"',
                "¥0.86", "¥4.46",
                f'href="/event?id={e_pr}"', 'class="spend-top-row"',
                '<span class="spend-top-issue">#10</span>',
                ">有 PR 那条</span>", 'class="bento"',
            ):
                assert marker in spend_html, (marker, spend_html[:800])
            assert "≈ $" not in spend_html
            assert spend_html.count('class="card span-3 t-spend"') == 4
            assert spend_html.count('class="spend-day"') == 30
            assert "窗口" not in spend_html
            spent_block = spend_html.split("最贵 10 个事件", 1)[1]
            assert "≈ $" not in spent_block
            assert "<td>{}</td>".format(today_spend.strftime("%m-%d")) in spend_html
            assert "2026-" not in spend_html.split("<main", 1)[1]
            assert "汇总" not in spend_html
            assert '<div class="spend-yaxis">' in spend_html
            assert '<span class="spend-ymax">¥3.60</span>' in spend_html
            assert '<span class="spend-ymid">' in spend_html
            assert spend_html.count('class="spend-ymid"') == 2
            assert 'class="spend-gridline"' in spend_html
            assert '<span class="spend-peak">¥3.60</span>' in spend_html
            assert '<span class="spend-peak second"' in spend_html
            assert f'<span class="spend-tick">{today_spend:%m-%d}</span>' in spend_html
            assert "仅显示有花费的 2 天" in spend_html
            assert 'class="tiles spend-tiles"' not in spend_html
            assert 'class="panel"' not in spend_html
            assert "<form" not in spend_html.lower()
            assert "<button" not in spend_html.lower()

            os.environ["WICK_USD_CNY"] = "10"
            spend_rate = render_spend_page(data)
            assert "¥1.20" in spend_rate, spend_rate[:500]
            rate_tile = render_page(data)
            assert "¥1.20" in rate_tile and "¥50.00 上限" in rate_tile
            os.environ["WICK_USD_CNY"] = "not-a-number"
            spend_fallback = render_spend_page(data)
            assert "¥0.86" in spend_fallback
            os.environ.pop("WICK_USD_CNY", None)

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
            assert range7 in spend7 and "每日花费 · 近 7 天" in spend7
            assert "每日花费 · 近 30 天" in spend30
            assert spend7.count('class="spend-day"') == 7
            assert spend30.count('class="spend-day"') == 30
            assert spend7.count("<tr><td>") == 1
            assert spend30.count("<tr><td>") == 2
            assert '<a class="on" href="/spend?days=7">7 天</a>' in spend7
            assert '<a class="on" href="/spend?days=30">30 天</a>' in spend30
            assert f"<td>{day10[5:]}</td>" not in spend7
            assert f"<td>{day10[5:]}</td>" in spend30
            assert "仅显示有花费的 2 天" in spend30
            spend_bad = render_spend_page(spend_days_db, 2)
            assert range30 in spend_bad and "窗口" not in spend_bad
            spend90 = render_spend_page(spend_days_db, 90)
            assert (f"{(today_spend - timedelta(days=89)):%m-%d} ~ "
                    f"{today_spend:%m-%d}") in spend90
            assert "窗口" not in spend90

            # ---------------------------------------------------------- PR states
            conn = dbmod.connect(data)
            conn.execute("DELETE FROM meta WHERE key=?", (PR_STATES_KEY,))
            conn.commit()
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
            for marker in ("待合 PR", "PR #4242",
                           'href="https://github.com/cmyyy/wick/pull/4242"',
                           "issue #10 有 PR 那条", "等你合", ">PR 待合<",
                           'href="/prs"', "最近合并 PR #205"):
                assert marker in pr_open_html, (marker, pr_open_html[:800])
            assert " · </span>" not in pr_open_html

            conn = dbmod.connect(data)
            dbmod.set_meta(conn, PR_STATES_KEY, json.dumps({
                "fetched_at": now_pr, "prs": {"4242": "merged"}}))
            conn.close()
            merged_html = render_page(data)
            assert ">已合并<" in merged_html and ">PR 待合<" not in merged_html
            assert "PR 都合了" not in merged_html
            assert "最近合并 PR #4242" in merged_html
            assert "PR 状态 ·" not in render_prs_page(data)
            merged_prs_html = render_prs_page(data)
            assert "无待合 PR" in merged_prs_html
            assert '<span class="card-meta">无待合 PR</span>' in merged_prs_html
            assert '<p class="empty">无待合 PR</p>' not in merged_prs_html
            assert "✓" not in merged_prs_html
            assert "没有 —— PR 都合了" not in merged_prs_html
            assert ">PR #4242<" in merged_prs_html
            assert "待你合" in merged_prs_html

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
            assert "可能已旧" not in render_prs_page(data)

            conn = dbmod.connect(data)
            conn.execute("DELETE FROM meta WHERE key=?", (PR_STATES_KEY,))
            conn.commit()
            conn.close()
            restored_html = render_page(data)
            assert ">已提 PR<" in restored_html
            assert "还没有 PR 状态" in restored_html

            # ---------------------------------------------------------- fail detail
            fail_detail = render_event_page(data, e_fail)
            assert fail_detail is not None
            assert "第一行错误" in fail_detail and "第二行不该出现" in fail_detail
            assert ">执行失败<" in fail_detail
            assert "判定与审批" not in fail_detail
            assert "<h3>错误</h3>" in fail_detail
            assert "<h3>审批</h3>" in fail_detail and "<h3>投递</h3>" in fail_detail
            assert "None" not in fail_detail

            assert render_event_page(data, 999999) is None
            assert render_event_page(data, -1) is None
            assert "bulk-24" not in data_html
            assert "GitHub 轮询:down:SSL" in data_html
            assert "GitHub 轮询:recovered" not in data_html
            assert "第二行不该出现" not in data_html
            assert "old-fail-1" not in data_html
            assert data_html.count('class="dec-bar"') == 1
            assert "旧决定-1" not in data_html

            # Newer recovered alarm clears the banner; alarm strip keeps latest.
            conn = dbmod.connect(data)
            e_rec, _ = dbmod.enqueue(
                conn, "self_alarm", "GitHub 轮询:recovered:ok",
                {"title": "GitHub 轮询:recovered:ok"})
            conn.commit()
            conn.close()
            recovered_html = render_page(data)
            assert 'class="alarm-banner"' not in recovered_html
            assert "GitHub 轮询:recovered:ok" in recovered_html
            assert "无未恢复告警 · 上次：" in recovered_html
            assert "（已恢复）" not in recovered_html
            assert "· 最近一条" not in recovered_html
            conn = dbmod.connect(data)
            conn.execute("DELETE FROM events WHERE id=?", (e_rec,))
            conn.commit()
            conn.close()

            assert re.search(
                r'<time[^>]*title="\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"',
                data_html), "时间缺少完整本地时间 title"
            assert "刚刚" in data_html and "天前" in data_html
            assert re.search(r'<time[^>]*\bdata-rel\b[^>]*>', data_html)
            low = data_html.lower()
            assert "http-equiv=\"refresh\"" not in low
            assert "30 秒" not in data_html
            assert low.count("<script") == 1 and "</script>" in low
            # #296: the only buttons allowed are the read-only view toggles.
            btnless = re.sub(r'<button class="seg-btn"[^>]*>', "", low)
            assert "<form" not in low and "<button" not in btnless
            assert "radial-gradient" not in low
            assert 'classList.add("flash")' in data_html
            assert 'id="hdr"' in data_html and 'id="main"' in data_html
            assert "location.reload" not in data_html
            assert 'fetch("/"' in data_html
            assert "DOMParser" in data_html

            # ---------------------------------------------------------- alarm open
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
            open_page = render_page(alarm_db)
            assert 'class="alarm-bar open"' in open_page, open_page[:800]
            assert "无未恢复告警" not in open_page
            assert "GitHub 轮询:down:x" in open_page

            # ---------------------------------------------------------- HTTP + SSE
            data_before = digest(data)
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
                assert resp.getheader("Content-Type", "").startswith("text/html")
                assert 'class="side"' in body and 'class="tabs"' not in body
                assert 'id="journey"' in body and 'class="bento"' in body
                hc.request("GET", "/outbox")
                ob_resp = hc.getresponse()
                ob_body = ob_resp.read().decode("utf-8")
                assert ob_resp.status == 200, ob_resp.status
                assert "<h2>发件箱</h2>" in ob_body
                assert "共 " in ob_body
                assert 'class="side"' in ob_body
                assert 'href="/outbox?st=failed"' in ob_body
                hc.request("GET", "/outbox?page=2")
                obp_resp = hc.getresponse()
                obp_body = obp_resp.read().decode("utf-8")
                assert obp_resp.status == 200, obp_resp.status
                assert "共 " in obp_body
                hc.request("GET", "/outbox?st=failed")
                obf_resp = hc.getresponse()
                obf_body = obf_resp.read().decode("utf-8")
                assert obf_resp.status == 200
                assert '<a class="on" href="/outbox?st=failed">投递失败</a>' in obf_body
                hc.request("GET", f"/event?id={e_pr}")
                detail_resp = hc.getresponse()
                detail_body = detail_resp.read().decode("utf-8")
                assert detail_resp.status == 200
                assert 'aria-current="page" href="/events">活动</a>' in detail_body
                hc.request("GET", "/approvals")
                approvals_resp = hc.getresponse()
                approvals_body = approvals_resp.read().decode("utf-8")
                assert approvals_resp.status == 200
                assert 'aria-current="page" href="/approvals">审批</a>' in approvals_body
                hc.request("GET", "/prs")
                prs_resp = hc.getresponse()
                prs_body = prs_resp.read().decode("utf-8")
                assert prs_resp.status == 200
                assert 'aria-current="page" href="/prs">PR</a>' in prs_body
                hc.request("GET", "/spend")
                spend_resp = hc.getresponse()
                spend_body = spend_resp.read().decode("utf-8")
                assert spend_resp.status == 200
                assert 'aria-current="page" href="/spend">花费</a>' in spend_body
                assert "≈ $" not in spend_body
                hc.request("GET", "/events?st=failed")
                ev_resp = hc.getresponse()
                ev_body = ev_resp.read().decode("utf-8")
                assert ev_resp.status == 200
                assert '<a class="on" href="/events?st=failed">执行失败 4</a>' in ev_body
                for bad in ("/event?id=999999", "/event?id=abc", "/event", "/event?id="):
                    hc.request("GET", bad)
                    bad_resp = hc.getresponse()
                    bad_resp.read()
                    assert bad_resp.status == 404, (bad, bad_resp.status)
                hc.request("GET", "/io")
                io_resp = hc.getresponse()
                io_resp.read()
                assert io_resp.status == 404, io_resp.status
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

            # Real SSE stream.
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
                assert eresp.status == 200
                assert eresp.getheader("Content-Type", "").startswith("text/event-stream")
                assert eresp.getheader("Cache-Control") == "no-store"
                assert eresp.readline().strip() == b": connected"
                assert eresp.readline().strip() == b""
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
            finally:
                sse_server.shutdown()
                sse_server.server_close()
                sse_thread.join(timeout=10)

            # All main pages share the sidebar and highlight their own nav link.
            for name, page, active in (
                ("home", data_html, "home"),
                ("events", events_p1, "events"),
                ("event", detail_html, "events"),
                ("spend", spend_html, "spend"),
                ("prs", prs_html, "prs"),
                ("approvals", approvals_html, "approvals"),
                ("outbox", outbox_html, None),
            ):
                assert_sidebar(page, active)
                assert 'class="crumbs"' not in page, name
                assert 'class="btn" href="/">看板</a>' not in page, name
                assert 'class="bento"' in page, name
                assert 'class="panel"' not in page, name

            # No arrow glyphs anywhere.
            for name, page in (("missing", missing_html), ("empty", empty_html),
                               ("home", data_html), ("detail", detail_html),
                               ("events1", events_p1), ("events2", events_p2),
                               ("approvals", approvals_html), ("prs", prs_html),
                               ("spend", spend_html), ("outbox", outbox_html),
                               ("heat", heat_page)):
                for arrow in ("←", "→", "‹", "›"):
                    assert arrow not in page, (name, arrow)

            # Heartbeat staleness renders STALE with a bad dot; no heartbeat age.
            conn = dbmod.connect(data)
            old_stamp = (datetime.now(timezone.utc)
                         - timedelta(seconds=worker_mod.HEARTBEAT_STALE + 5)
                         ).isoformat(timespec="seconds")
            dbmod.set_meta(conn, worker_mod.HEARTBEAT_KEY,
                           f"board-selftest#1|fix|{old_stamp}")
            conn.close()
            stale_html = render_page(data)
            assert "后台已停" in stale_html and "后台运行中" not in stale_html
            assert '<span class="dot bad"></span>后台已停' in stale_html
            assert "心跳" not in stale_html and "data-beat" not in stale_html

            # Settling the last waiting approval removes it from /events.
            conn = dbmod.connect(data)
            dbmod.decide_approval(conn, aid_wait, True)
            conn.close()
            settled_html = render_page(data)
            assert "等待你批准" not in settled_html
            assert 'id="approve"' not in settled_html
            events_empty = render_events_page(data, "waiting", 1)
            assert "无记录" in events_empty
            assert "共 0 条 · 第 1 / 1 页" in events_empty
            approvals_settled = render_approvals_page(data)
            assert '<span class="card-meta">暂无待批准</span>' in approvals_settled
            assert "暂无待批准</p>" not in approvals_settled

            # _event_badge semantics survive the copy change.
            assert _event_badge("done", [("approved", {
                "url": "https://github.com/cmyyy/wick/pull/205"})],
                {"205": "merged"}) == ("已合并", "merged")
            assert _event_badge("done", [("approved", {
                "url": "https://github.com/cmyyy/wick/pull/214"})],
                {"214": "closed"}) == ("已关闭", "closed")
            assert _event_badge("done", [("approved", {
                "url": "https://github.com/cmyyy/wick/pull/999"})],
                {"205": "merged"}) == ("已提 PR", "pr")
            assert _event_badge("failed", []) == ("执行失败", "fail")
    finally:
        if original_daily is None:
            os.environ.pop("WICK_DAILY_BUDGET", None)
        else:
            os.environ["WICK_DAILY_BUDGET"] = original_daily
        if original_usd_cny is None:
            os.environ.pop("WICK_USD_CNY", None)
        else:
            os.environ["WICK_USD_CNY"] = original_usd_cny

    print("board.py selftest OK: v6 侧边栏 + bento 12 列 / 今日花费+待合PR+近30天 / "
          "在途任务多 lane（执行步骤）/ 每日 PR 90 天与全年日历 / 发件箱与 /outbox 筛选 / "
          "最近活动 6 条 / 告警条 / 无美元文案 / 只读不写库 / SSE 刷新 / "
          "prefers-reduced-motion")
    return 0