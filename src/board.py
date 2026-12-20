"""wick board: a small, read-only HTML view of wick.db (#202).

Three blocks, refreshed by a plain `<meta refresh>` every 30 seconds:

- 进度: the last 20 events by updated_at, each with its source_id, status,
  conclusion (PR link when an approval recorded one, else its pr_title) and time.
- 待批准: approvals still in `waiting`, with the CLI command to decide them.
- 概览: worker heartbeat age, poll last ok, event counts, spend / budget and
  the 30-day human-decision count -- read through cli.py's own helpers so the
  numbers cannot drift from `cli.py status`.

The connection is opened with SQLite's `mode=ro` URI and `query_only=ON`: the
board never creates or writes the database, and there is no approval button in
the page -- approving stays a CLI action.

Usage:
    python src/board.py [--db PATH] [--port 8765]
    python src/board.py --selftest
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sqlite3
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402

config.load()

DEFAULT_DB = Path(os.environ.get("WICK_DB") or (Path.home() / ".wick" / "wick.db"))
DEFAULT_PORT = 8765
BIND_HOST = "127.0.0.1"
REFRESH_SECONDS = 30

# Only a real http(s) PR URL becomes a link. The approval detail stores the
# URL the worker got back from `gh pr create` in `url`.
_PR_URL = re.compile(r"^https?://[^\s]+/pull/\d+(?:[/?#][^\s]*)?$")


def _detail(raw) -> dict:
    """An approval/event payload as a dict; malformed JSON reads as empty."""
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _pr_url(detail: dict) -> str | None:
    url = str(detail.get("url") or detail.get("pr_url") or "").strip()
    if url and _PR_URL.match(url):
        return url
    return None


def connect_ro(db_path: Path | str) -> sqlite3.Connection | None:
    """Open the database read-only; None when it is missing or unopenable.

    Never use db.connect() here: it creates the parent directory, runs the
    schema/migrations and writes WAL state. A `mode=ro` URI plus query_only
    makes a write fail at SQLite itself instead of relying on this module's
    discipline.
    """
    path = Path(db_path)
    if not path.is_file():
        return None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn
    except sqlite3.Error:
        return None


def _query(conn: sqlite3.Connection | None, sql: str, params=()) -> list:
    if conn is None:
        return []
    try:
        return conn.execute(sql, tuple(params)).fetchall()
    except sqlite3.Error:
        return []


def _conclusion_html(details: list[dict]) -> str:
    """PR link first (from an executed approval), else that approval's pr_title."""
    for detail in details:
        url = _pr_url(detail)
        if url:
            safe = html.escape(url, quote=True)
            return f'<a href="{safe}" rel="noopener">{html.escape(url)}</a>'
    for detail in details:
        title = detail.get("pr_title")
        if title:
            return html.escape(str(title))
    return "—"


def _progress_html(conn: sqlite3.Connection | None) -> str:
    rows = _query(
        conn,
        "SELECT id, source_id, status, updated_at FROM events "
        "ORDER BY updated_at DESC, id DESC LIMIT 20",
    )
    if not rows:
        return '<p class="empty">（还没有事件）</p>'
    ids = [row["id"] for row in rows]
    marks = ",".join("?" * len(ids))
    approvals = _query(
        conn,
        f"SELECT id, event_id, detail FROM approvals WHERE event_id IN ({marks}) "
        "ORDER BY id DESC",
        ids,
    )
    by_event: dict[int, list[dict]] = {}
    for row in approvals:
        by_event.setdefault(row["event_id"], []).append(_detail(row["detail"]))

    lines = []
    for row in rows:
        status = str(row["status"])
        conclusion = _conclusion_html(by_event.get(row["id"], []))
        lines.append(
            '<div class="row progress-row">'
            f'<span class="sid">{html.escape(str(row["source_id"]))}</span> · '
            f'<span class="status">{html.escape(status)}</span> · '
            f'<span class="conclusion">{conclusion}</span> · '
            f'<time>{html.escape(str(row["updated_at"]))}</time>'
            "</div>"
        )
    return "\n".join(lines)


def _pending_html(conn: sqlite3.Connection | None) -> str:
    rows = _query(
        conn,
        "SELECT id, action, detail FROM approvals WHERE status='waiting' ORDER BY id",
    )
    hint = ('<p class="hint">批准：<code>python src/cli.py approve &lt;id&gt;</code>'
            '　拒绝：<code>python src/cli.py reject &lt;id&gt;</code></p>')
    if not rows:
        return '<p class="empty">（没有待批准项）</p>\n' + hint
    lines = []
    for row in rows:
        detail = _detail(row["detail"])
        title = detail.get("title") or detail.get("pr_title") or "（无标题）"
        aid = row["id"]
        lines.append(
            '<div class="row approval-row">'
            f'<span>#{html.escape(str(aid))} · '
            f'{html.escape(str(row["action"]))} · '
            f'{html.escape(str(title))}</span> · '
            f'<code>python src/cli.py approve {html.escape(str(aid))}</code>'
            "</div>"
        )
    return "\n".join(lines) + "\n" + hint


def _overview_lines(conn: sqlite3.Connection | None, db_path: Path) -> list[str]:
    if conn is None:
        return [f"(数据库不存在或无法只读打开：{db_path})"]

    from cli import (_budget_line, _decisions_line, _source_lines,
                     _spend_line, _worker_line)  # reuse status's exact wording

    lines: list[str] = []

    def add(producer) -> None:
        try:
            out = producer()
        except Exception as exc:  # noqa: BLE001 - one bad line must not blank the page
            lines.append(f"(读取失败：{exc})")
            return
        if isinstance(out, (list, tuple)):
            lines.extend(str(line) for line in out)
        elif out:
            lines.append(str(out))

    add(lambda: _worker_line(conn))
    add(lambda: _source_lines(conn))

    try:
        counts = conn.execute(
            "SELECT status, COUNT(*) c FROM events GROUP BY status ORDER BY status"
        ).fetchall()
        if counts:
            parts = ", ".join(f"{row['status']}={row['c']}" for row in counts)
            lines.append(f"{'events':<12} {parts}")
        else:
            lines.append(f"{'events':<12} (空)")
    except sqlite3.Error as exc:
        lines.append(f"{'events':<12} (读取失败：{exc})")

    add(lambda: _spend_line(conn))
    add(lambda: _decisions_line(conn))
    add(lambda: _budget_line(conn))
    return lines


def _overview_html(conn: sqlite3.Connection | None, db_path: Path) -> str:
    lines = _overview_lines(conn, db_path)
    body = "\n".join(html.escape(line) for line in lines)
    return f'<pre class="overview">{body}</pre>'


def render_page(db_path: Path | str) -> str:
    path = Path(db_path)
    conn = connect_ro(path)
    try:
        progress = _progress_html(conn)
        pending = _pending_html(conn)
        overview = _overview_html(conn, path)
    finally:
        if conn is not None:
            conn.close()
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta http-equiv="refresh" content="{REFRESH_SECONDS}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick board</title>
<style>
body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin: 1.5rem; max-width: 1100px; }}
h1 {{ font-size: 1.4rem; }}
h2 {{ font-size: 1.1rem; margin-top: 1.5rem; border-bottom: 1px solid #ddd; padding-bottom: .25rem; }}
.row {{ padding: .25rem 0; border-bottom: 1px dashed #eee; }}
.sid {{ font-family: ui-monospace, Consolas, monospace; }}
.status {{ font-weight: 600; }}
.conclusion a {{ word-break: break-all; }}
.empty {{ color: #777; }}
.hint {{ color: #555; font-size: .9rem; }}
pre.overview {{ background: #f7f7f7; padding: .75rem; overflow-x: auto; font-size: .9rem; }}
</style>
</head>
<body>
<h1>wick 只读看板</h1>
<section id="progress">
<h2>进度</h2>
{progress}
</section>
<section id="approvals">
<h2>待批准</h2>
{pending}
</section>
<section id="overview">
<h2>概览</h2>
{overview}
</section>
<p class="empty">只读看板：每 {REFRESH_SECONDS} 秒自动刷新，不带审批按钮；批准仍走 CLI。</p>
</body>
</html>
"""


class BoardHandler(BaseHTTPRequestHandler):
    server_version = "wick-board/1"

    def do_GET(self) -> None:
        if urlsplit(self.path).path not in ("/", ""):
            self.send_error(404, "not found")
            return
        body = render_page(getattr(self.server, "db_path", DEFAULT_DB)).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class BoardServer(ThreadingHTTPServer):
    """Loopback-only HTTP server; sqlite reads happen per request."""

    def __init__(self, db_path: Path | str, port: int):
        self.db_path = Path(db_path)
        super().__init__((BIND_HOST, int(port)), BoardHandler)


# ---------------------------------------------------------------- selftest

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
    os.environ["WICK_DAILY_BUDGET"] = "5"
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
            root = Path(td)

            # A missing DB renders the page without creating a file.
            missing = root / "missing.db"
            missing_html = render_page(missing)
            assert not missing.exists(), "看板不该创建数据库文件"
            for marker in ("进度", "待批准", "概览", "python src/cli.py approve"):
                assert marker in missing_html, (marker, missing_html)

            # Empty DB (schema present, no rows) renders without writing.
            empty = root / "empty.db"
            dbmod.connect(empty).close()
            empty_before = digest(empty)
            empty_html = render_page(empty)
            assert digest(empty) == empty_before, "空库渲染改动了数据库文件"
            for marker in ("进度", "待批准", "概览", "没有待批准项"):
                assert marker in empty_html, (marker, empty_html)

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

            e_pr, _ = dbmod.enqueue(conn, "github_issue", "cmyyy/wick#10",
                                    {"title": "有 PR 那条"})
            ev = dbmod.claim_next(conn, "board-selftest")
            assert ev is not None and ev["id"] == e_pr
            assert dbmod.record_usage(conn, e_pr, "board-selftest", ev["attempts"],
                                      cost_usd=0.12, api_calls=2, total_tokens=1234)
            aid_pr = dbmod.request_approval(
                conn, e_pr, "提 PR",
                {"repo": "cmyyy/wick", "number": 10, "title": "有 PR 那条",
                 "pr_title": "补上只读看板"},
                worker_id="board-selftest", attempts=ev["attempts"])
            assert aid_pr is not None
            assert dbmod.finish_event(conn, e_pr, "done", "board-selftest", ev["attempts"])
            dbmod.decide_approval(conn, aid_pr, True)
            dbmod.mark_executed(conn, aid_pr,
                                extra={"url": "https://github.com/cmyyy/wick/pull/4242",
                                       "commit": "abc123"})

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
                                      ev3["attempts"], "boom")

            e_run, _ = dbmod.enqueue(conn, "manual", "正在跑", {"title": "正在跑"})
            ev4 = dbmod.claim_next(conn, "board-selftest-2")
            assert ev4 is not None and ev4["id"] == e_run and ev4["status"] == "running"

            dbmod.enqueue(conn, "manual", "排队的活", {"title": "排队的活"})

            # Second human decision: a rejected standalone approval.
            aid_rej = dbmod.request_approval(conn, None, "提 PR", {"title": "被驳回"})
            assert aid_rej is not None
            dbmod.decide_approval(conn, aid_rej, False)

            # 25 older events exercise the LIMIT 20 progress list.
            for i in range(25):
                dbmod.enqueue(conn, "manual", f"bulk-{i:02d}", {"title": f"批量 {i}"})
            conn.execute(
                "UPDATE events SET updated_at='2020-01-01T00:00:00+00:00' "
                "WHERE source_id LIKE 'bulk-%'"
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
                "<meta http-equiv=\"refresh\" content=\"30\">",
                "<h2>进度</h2>", "<h2>待批准</h2>", "<h2>概览</h2>",
                "cmyyy/wick#10", "cmyyy/wick#11",
                "失败的活", "正在跑", "排队的活",
                ">done<", ">failed<", ">running<", ">pending<",
                'href="https://github.com/cmyyy/wick/pull/4242"',
                "https://github.com/cmyyy/wick/pull/4242",
                "等待批准的 PR 标题",
                f"#{aid_wait} · 提 PR · 等待批准的标题",
                f"python src/cli.py approve {aid_wait}",
                "python src/cli.py approve &lt;id&gt;",
                "alive", "poll", "last ok", "events",
                "spend", "$0.12", "budget", "未超",
                "近 30 天人工决定 2 次",
            ):
                assert marker in data_html, (marker, data_html)
            assert data_html.count("progress-row") == 20, \
                data_html.count("progress-row")
            assert "bulk-10" in data_html and "bulk-09" not in data_html
            low = data_html.lower()
            assert "<script" not in low and "<form" not in low and "<button" not in low, \
                "看板不该有脚本或审批按钮"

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
                assert "进度" in body and "待批准" in body and "概览" in body
                assert "https://github.com/cmyyy/wick/pull/4242" in body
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

            # Heartbeat staleness also renders (STALE) without writing.
            conn = dbmod.connect(data)
            old_stamp = (datetime.now(timezone.utc)
                         - timedelta(seconds=worker_mod.HEARTBEAT_STALE + 5)
                         ).isoformat(timespec="seconds")
            dbmod.set_meta(conn, worker_mod.HEARTBEAT_KEY,
                           f"board-selftest#1|fix|{old_stamp}")
            conn.close()
            stale_html = render_page(data)
            assert "STALE" in stale_html and "alive" not in stale_html, stale_html
    finally:
        if original_daily is None:
            os.environ.pop("WICK_DAILY_BUDGET", None)
        else:
            os.environ["WICK_DAILY_BUDGET"] = original_daily

    print("board.py selftest OK: 空库与有数据渲染 / 三块内容与 PR 链接、pr_title 回退 / "
          "只绑 127.0.0.1 / 只读不写库")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="wick 只读看板")
    ap.add_argument("--db", default=None, help="数据库路径（默认 WICK_DB 或 ~/.wick/wick.db）")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help=f"监听端口（默认 {DEFAULT_PORT}，只绑 {BIND_HOST}）")
    ap.add_argument("--selftest", action="store_true", help="自检")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()

    db_path = Path(args.db).expanduser() if args.db else DEFAULT_DB
    server = BoardServer(db_path, args.port)
    port = server.server_address[1]
    print(f"wick board: http://{BIND_HOST}:{port}/  (db: {db_path})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
