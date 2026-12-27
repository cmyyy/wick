"""wick board: a small, read-only HTML view of wick.db (#202, #204, #206).

Two-pane monitor, refreshed by the page when a `/events` SSE stream reports
that another connection changed the database:

- header: worker heartbeat, poll last ok, today's spend / cap, render time.
- 待批准条: green when nothing waits, yellow listing waiting approvals with
  the CLI command that decides them (the page has no buttons).
- 每日 PR: single-month GitHub-style calendar of executed PR approvals by local day.
- 最近活动 · 最近 5 条: last 5 business events (self_alarm excluded) by
  updated_at, each with a status badge, title, source_id, PR anchor and
  local + relative time; a link opens /events for all events.
- sidebar: 30-day decision stacked bar, failed-event count + newest failure,
  newest self_alarm (marked 已恢复 when historical).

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
import math
import os
import re
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402

config.load()

DEFAULT_DB = Path(os.environ.get("WICK_DB") or (Path.home() / ".wick" / "wick.db"))
DEFAULT_PORT = 8765
BIND_HOST = "127.0.0.1"
SSE_POLL_SECONDS = 1
SSE_HEARTBEAT_SECONDS = 15
PROGRESS_LIMIT = 5
EVENTS_PAGE_SIZE = 25
EVENT_DAILY_DAYS = 30
DECISION_DAYS = 30
AUTO_APPROVE_SINCE = "2026-12-16"
PR_STATES_KEY = "github:pr_states"
# The worker refreshes PR states every 10 minutes; a stamp older than this is
# shown as stale on the board.
PR_STATES_STALE = timedelta(minutes=15)

# Only a real http(s) PR URL becomes a link. The approval detail stores the
# URL the worker got back from `gh pr create` in `url`.
_PR_URL = re.compile(r"^https?://[^\s]+/pull/\d+(?:[/?#][^\s]*)?$")
_PR_NUMBER = re.compile(r"/pull/(\d+)")
_MONTH_PARAM = re.compile(r"^(\d{4})-(\d{2})$")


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


def _pr_state_data(conn: sqlite3.Connection | None) -> tuple[dict[str, str], datetime | None]:
    """Read meta `github:pr_states`. Malformed/missing reads as empty."""
    rows = _query(conn, "SELECT value FROM meta WHERE key=?", (PR_STATES_KEY,))
    if not rows:
        return {}, None
    data = _detail(rows[0]["value"])
    raw = data.get("prs")
    states: dict[str, str] = {}
    if isinstance(raw, dict):
        for number, state in raw.items():
            if state in ("open", "merged", "closed"):
                states[str(number)] = str(state)
    return states, _parse_ts(data.get("fetched_at"))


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


def _worker_alive(conn: sqlite3.Connection | None) -> bool:
    if conn is None:
        return False
    import worker
    try:
        beat = worker.read_heartbeat(conn)
    except Exception:  # noqa: BLE001 - a bad row must not break the stream
        return False
    if beat is None:
        return False
    age = max(0.0, (datetime.now(timezone.utc) - beat["at"]).total_seconds())
    return age <= worker.HEARTBEAT_STALE


def _phase_state(conn: sqlite3.Connection | None) -> tuple:
    """(event_id, phase) for the fingerprint; `since` stays out so a phase's
    elapsed-time readout does not push SSE by itself."""
    if conn is None:
        return (None, None)
    import worker
    try:
        phase = worker.read_phase(conn)
    except Exception:  # noqa: BLE001 - a bad row must not break the stream
        phase = None
    if phase is None:
        return (None, None)
    return (phase["event_id"], phase["phase"])


def _state_fingerprint(conn: sqlite3.Connection | None) -> tuple:
    """Only the state the page renders -- heartbeat/lease writes stay out.

    `PRAGMA data_version` changes on any commit, so the worker's 5s heartbeat
    made the board reload every 5s. Hashing the visible blocks means only a
    change to events/approvals/spend/alive actually pushes `data: reload`.
    """
    if conn is None:
        return ("missing",)
    import db

    def event_state(where: str) -> tuple:
        rows = _query(
            conn,
            "SELECT COUNT(*) c, MAX(updated_at) m, "
            "COALESCE(SUM(status='pending'), 0) sp, "
            "COALESCE(SUM(status='running'), 0) sr, "
            "COALESCE(SUM(status='done'), 0) sd, "
            "COALESCE(SUM(status='failed'), 0) sf "
            f"FROM events WHERE {where}",
        )
        if not rows:
            return (None,) * 6
        r = rows[0]
        return (int(r["c"]), r["m"], int(r["sp"]), int(r["sr"]),
                int(r["sd"]), int(r["sf"]))

    business = event_state("source_type != 'self_alarm'")
    alarm = event_state("source_type = 'self_alarm'")
    approvals = _query(
        conn,
        "SELECT COUNT(*) c, MAX(decided_at) d, MAX(executed_at) e FROM approvals",
    )
    if approvals:
        ap = (int(approvals[0]["c"]), approvals[0]["d"], approvals[0]["e"])
    else:
        ap = (None, None, None)
    try:
        spend = float(db.spend_since(conn, db.day_cutoff())["cost"] or 0)
    except sqlite3.Error:
        spend = None
    pr_rows = _query(conn, "SELECT value FROM meta WHERE key=?", (PR_STATES_KEY,))
    pr_states = pr_rows[0]["value"] if pr_rows else None
    return (business, alarm, ap, spend, _worker_alive(conn), _phase_state(conn),
            pr_states)


def _parse_ts(raw) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _short_local(dt: datetime) -> str:
    return dt.astimezone().strftime("%m-%d %H:%M")


def _relative_time(dt: datetime) -> str:
    seconds = (datetime.now(timezone.utc) - dt).total_seconds()
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


def _clip(text: str, limit: int) -> str:
    """One-line text clipped with an ellipsis; never multi-line."""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


DEFAULT_USD_CNY = 7.2


def _usd_cny_rate() -> float:
    """USD→CNY display rate from WICK_USD_CNY; invalid values fall back to 7.2."""
    raw = os.environ.get("WICK_USD_CNY")
    if raw is None or not str(raw).strip():
        return DEFAULT_USD_CNY
    try:
        rate = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_USD_CNY
    if not math.isfinite(rate) or rate <= 0:
        return DEFAULT_USD_CNY
    return rate


def _cny(usd: float, rate: float | None = None) -> str:
    if rate is None:
        rate = _usd_cny_rate()
    return f"¥{float(usd or 0) * rate:.2f}"


def _split_label(line: str) -> tuple[str, str]:
    parts = line.split(None, 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return (parts[0], "") if parts else ("", "")


# ------------------------------------------------------------------ header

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


# ---------------------------------------------------------------- now strip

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


# ------------------------------------------------------------ pending strip

def _approval_counts(conn: sqlite3.Connection | None) -> tuple[int, int]:
    rows = _query(
        conn,
        "SELECT status, COUNT(*) c FROM approvals "
        "WHERE status IN ('approved','rejected') GROUP BY status",
    )
    counts = {str(row["status"]): int(row["c"]) for row in rows}
    return counts.get("approved", 0), counts.get("rejected", 0)


def _human_decisions(conn: sqlite3.Connection | None) -> int:
    if conn is None:
        return 0
    try:
        from cli import _decisions_line
        _, value = _split_label(str(_decisions_line(conn)))
        match = re.search(r"(\d+)\s*次", value)
        return int(match.group(1)) if match else 0
    except Exception:  # noqa: BLE001
        return 0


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


# ----------------------------------------------------------------- progress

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


def _events_with_approvals(conn: sqlite3.Connection | None):
    """All business events, newest first, with their approvals grouped."""
    rows = _query(
        conn,
        "SELECT id, source_type, source_id, status, payload, created_at, updated_at "
        "FROM events WHERE source_type != 'self_alarm' "
        "ORDER BY updated_at DESC, id DESC",
    )
    ap_rows = _query(
        conn,
        "SELECT id, event_id, detail, status FROM approvals "
        "WHERE event_id IS NOT NULL ORDER BY id DESC",
    )
    by_event: dict[int, list[tuple[str, dict]]] = {}
    for row in ap_rows:
        by_event.setdefault(row["event_id"], []).append(
            (str(row["status"]), _detail(row["detail"]))
        )
    return rows, by_event


# ------------------------------------------------------------------ heatmap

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


# -------------------------------------------------------------------- events

EVENT_FILTERS = (
    ("all", "全部"),
    ("open", "PR 开着"),
    ("merged", "已合并"),
    ("closed", "已关闭"),
    ("failed", "失败"),
    ("waiting", "等审批"),
)
EVENT_FILTER_KEYS = {key for key, _ in EVENT_FILTERS}
_FILTER_TO_BADGE = {
    "open": "PR 开着",
    "merged": "已合并",
    "closed": "已关闭",
    "failed": "失败",
    "waiting": "待批准",
}
# Stacked distribution groups, in legend order. The CSS classes share the
# badge palette (merged/closed/other grey, open/wait amber, fail red).
EVENT_STATUS_GROUPS = (
    ("merged", "已合并"),
    ("open", "PR 开着"),
    ("closed", "已关闭"),
    ("fail", "失败"),
    ("waiting", "待批准"),
    ("other", "其他"),
)
_BADGE_TO_GROUP = {
    "已合并": "merged",
    "PR 开着": "open",
    "已关闭": "closed",
    "失败": "fail",
    "待批准": "waiting",
}
_FILTER_TO_GROUP = {
    "open": "open",
    "merged": "merged",
    "closed": "closed",
    "failed": "fail",
    "waiting": "waiting",
}


def _event_status_counts(rows, by_event, pr_states) -> dict[str, int]:
    counts = {key: 0 for key, _ in EVENT_STATUS_GROUPS}
    for row in rows:
        badge_text, _ = _event_badge(
            str(row["status"]), by_event.get(row["id"], []), pr_states)
        counts[_BADGE_TO_GROUP.get(badge_text, "other")] += 1
    return counts


def _event_status_bar_html(counts: dict[str, int]) -> str:
    total = sum(counts.values())
    segments = []
    if total > 0:
        for key, _label in EVENT_STATUS_GROUPS:
            count = counts.get(key, 0)
            if count <= 0:
                continue
            pct = count * 100.0 / total
            segments.append(
                f'<span class="ev-status-seg {key}" style="width:{pct:.1f}%"></span>'
            )
    legend = " · ".join(
        f"{label} {counts.get(key, 0)}" for key, label in EVENT_STATUS_GROUPS
    )
    return (
        '<div class="ev-status">'
        f'<div class="ev-status-bar" role="img" aria-label="事件状态分布">'
        f'{"".join(segments)}</div>'
        f'<div class="ev-status-legend">{legend}</div>'
        '</div>'
    )


def _event_daily_html(rows, today: date | None = None) -> str:
    """Last 30 local days of event creation, one bar per day."""
    today_local = today or datetime.now().astimezone().date()
    days = [
        today_local - timedelta(days=EVENT_DAILY_DAYS - 1 - offset)
        for offset in range(EVENT_DAILY_DAYS)
    ]
    counts: dict[date, int] = {day: 0 for day in days}
    for row in rows:
        ts = _parse_ts(row["created_at"])
        if ts is None:
            continue
        day = ts.astimezone().date()
        if day in counts:
            counts[day] += 1
    max_count = max(counts.values()) if counts else 0
    bars = []
    for day in days:
        count = counts[day]
        if count > 0 and max_count > 0:
            height = max(6.0, count * 100.0 / max_count)
            cls = "ev-day-bar"
            style = f"height:{height:.1f}%"
        else:
            cls = "ev-day-bar zero"
            style = "height:2px"
        tip = f"{day.strftime('%m-%d')} · {count} 件"
        bars.append(
            f'<div class="ev-day" title="{html.escape(tip, quote=True)}">'
            f'<span class="{cls}" style="{style}"></span></div>'
        )
    return (
        '<div class="ev-daily-wrap">'
        f'<div class="ev-daily-label">近 {EVENT_DAILY_DAYS} 天活动</div>'
        f'<div class="ev-daily">{"".join(bars)}</div>'
        '</div>'
    )


def _events_page_html(conn: sqlite3.Connection | None, st: str = "all",
                      page: int = 1) -> str:
    if st not in EVENT_FILTER_KEYS:
        st = "all"
    if page < 1:
        page = 1
    rows, by_event = _events_with_approvals(conn)
    pr_states, _fetched_at = _pr_state_data(conn)
    counts = _event_status_counts(rows, by_event, pr_states)
    if st == "all":
        filtered = rows
    else:
        want = _FILTER_TO_BADGE[st]
        filtered = []
        for row in rows:
            badge_text, _ = _event_badge(
                str(row["status"]), by_event.get(row["id"], []), pr_states)
            if badge_text == want:
                filtered.append(row)
    total = len(filtered)
    pages = max(1, (total + EVENTS_PAGE_SIZE - 1) // EVENTS_PAGE_SIZE)
    if page > pages:
        page = pages
    start = (page - 1) * EVENTS_PAGE_SIZE
    page_rows = filtered[start:start + EVENTS_PAGE_SIZE]
    if page_rows:
        list_html = "\n".join(
            _progress_row_html(row, by_event.get(row["id"], []), pr_states)
            for row in page_rows
        )
    else:
        list_html = '<p class="empty">没有符合条件的记录</p>'

    filter_counts = {"all": len(rows)}
    for key, group in _FILTER_TO_GROUP.items():
        filter_counts[key] = counts.get(group, 0)
    chips = "\n".join(
        '<a' + (' class="on"' if key == st else '')
        + f' href="/events?st={key}">{label} {filter_counts.get(key, 0)}</a>'
        for key, label in EVENT_FILTERS
    )
    prev_html = (
        f'<a href="/events?st={st}&page={page - 1}">← 上一页</a>'
        if page > 1 else '<span class="disabled">← 上一页</span>'
    )
    next_html = (
        f'<a href="/events?st={st}&page={page + 1}">下一页 →</a>'
        if page < pages else '<span class="disabled">下一页 →</span>'
    )
    overview = (
        '<section class="panel" id="events-overview">'
        f'<div class="body ev-overview">'
        f'{_event_status_bar_html(counts)}'
        f'{_event_daily_html(rows)}'
        '</div></section>'
    )
    body = (
        '<div class="stack">'
        f'{overview}'
        '<section class="panel" id="events-list">'
        f'<div class="chips">{chips}</div>'
        '<div class="events-bar">'
        f'<span class="events-meta">共 {total} 条 · 第 {page} / {pages} 页</span>'
        f'<span class="pager">{prev_html}{next_html}</span>'
        '</div>'
        f'<div class="body">{list_html}</div>'
        f'<div class="pager pager-bottom">{prev_html}{next_html}</div>'
        '</section>'
        '</div>'
    )
    return _subpage_html("活动", body)


def render_events_page(db_path: Path | str, st: str = "all",
                       page: int = 1) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _events_page_html(conn, st, page)
    finally:
        if conn is not None:
            conn.close()


def _pr_inventory(conn: sqlite3.Connection | None):
    """PR number -> url / issue number / title from approvals (newest wins)."""
    known: dict[int, dict] = {}
    decided_at: dict[int, datetime] = {}
    rows = _query(
        conn,
        "SELECT a.detail AS adetail, a.decided_at AS decided_at, "
        "a.executed_at AS executed_at, e.payload AS epayload, "
        "e.source_id AS source_id "
        "FROM approvals a LEFT JOIN events e ON e.id = a.event_id "
        "ORDER BY a.id DESC",
    )
    repo = None
    for row in rows:
        detail = _detail(row["adetail"])
        payload = _detail(row["epayload"])
        source_id = str(row["source_id"] or "")
        if repo is None:
            if detail.get("repo"):
                repo = str(detail.get("repo"))
            elif "#" in source_id:
                repo = source_id.split("#", 1)[0]
        url = _pr_url(detail)
        if not url:
            continue
        match = _PR_NUMBER.search(url)
        if not match:
            continue
        number = int(match.group(1))
        ts = _parse_ts(row["decided_at"] or row["executed_at"])
        if ts is not None and number not in decided_at:
            decided_at[number] = ts
        if number in known:
            continue
        issue_number = detail.get("number")
        if issue_number is None and "#" in source_id:
            issue_number = source_id.rsplit("#", 1)[-1]
        title = str(payload.get("title") or detail.get("title")
                    or detail.get("pr_title") or "").strip()
        known[number] = {"url": url, "number": issue_number, "title": title}
    return repo, known, decided_at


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


# ----------------------------------------------------------------- sidebar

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


def _latest_alarm(conn: sqlite3.Connection | None):
    rows = _query(
        conn,
        "SELECT id, source_id, payload, updated_at FROM events "
        "WHERE source_type='self_alarm' "
        "ORDER BY updated_at DESC, id DESC LIMIT 1",
    )
    return rows[0] if rows else None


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


# -------------------------------------------------------------------- page

_HTTP_URL = re.compile(r"^https?://[^\s]+$")


def _http_url(value) -> str | None:
    url = str(value or "").strip()
    if url and _HTTP_URL.match(url):
        return url
    return None


def _local_time(raw) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    ts = _parse_ts(text)
    if ts is None:
        return text
    return ts.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _kv_html(label: str, value_html: str) -> str:
    if not value_html:
        return ""
    return (f'<div class="kv"><span class="k">{html.escape(label)}</span>'
            f'<span class="v">{value_html}</span></div>')


def _kv(label: str, value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    return _kv_html(label, html.escape(text))


_SOURCE_TYPE_LABELS = {
    "github_issue": "GitHub issue",
    "manual": "手动",
    "self_alarm": "自检告警",
    "followup": "跟进",
}
_EVENT_STATUS_LABELS = {
    "done": "已完成",
    "failed": "失败",
    "running": "进行中",
    "pending": "待处理",
}
_APPROVAL_STATUS_LABELS = {
    "approved": "已批准",
    "rejected": "已驳回",
    "waiting": "等你批",
}


def _label(mapping: dict, value) -> str:
    raw = str(value or "").strip()
    return mapping.get(raw, raw)


def _detail_section(title: str, body: str) -> str:
    if not body:
        return ""
    return (f'<section class="panel"><h2>{html.escape(title)}</h2>'
            f'<div class="body">{body}</div></section>')


def _event_detail_html(conn: sqlite3.Connection | None, event_id: int) -> str | None:
    rows = _query(conn, "SELECT * FROM events WHERE id = ?", (event_id,))
    if not rows:
        return None
    row = rows[0]
    payload = _detail(row["payload"])
    approvals = _query(
        conn,
        "SELECT id, action, status, detail, decided_at, executed_at "
        "FROM approvals WHERE event_id = ? ORDER BY id DESC",
        (event_id,),
    )
    appr_pairs = [(str(a["status"]), _detail(a["detail"])) for a in approvals]
    pr_states, _fetched_at = _pr_state_data(conn)
    badge_text, badge_cls = _event_badge(str(row["status"]), appr_pairs, pr_states)
    latest = approvals[0] if approvals else None
    adetail = _detail(latest["detail"]) if latest is not None else {}

    pr_url = None
    for a in approvals:
        pr_url = _pr_url(_detail(a["detail"]))
        if pr_url:
            break

    number = payload.get("number")
    title = str(payload.get("title") or "").strip() or str(row["source_id"])
    heading = f"#{number} {title}" if number is not None else title
    pr_link = ""
    if pr_url:
        match = _PR_NUMBER.search(pr_url)
        label = f"PR #{match.group(1)}" if match else "PR"
        safe = html.escape(pr_url, quote=True)
        pr_link = (f'<a class="pr" href="{safe}" title="{safe}" '
                   f'rel="noopener">{html.escape(label)}</a>')
    head = (
        '<div class="ev-head">'
        f'<h1>{html.escape(heading)}</h1>'
        f'<span class="badge {badge_cls}">{html.escape(badge_text)}</span>'
        f'{pr_link}</div>'
    )

    basic = [
        _kv("事件", f"#{row['id']}"),
        _kv("来源类型", _label(_SOURCE_TYPE_LABELS, row["source_type"])),
        _kv("来源", row["source_id"]),
        _kv("状态", _label(_EVENT_STATUS_LABELS, row["status"])),
        _kv("尝试次数", row["attempts"]),
        _kv("创建", _local_time(row["created_at"])),
        _kv("更新", _local_time(row["updated_at"])),
    ]
    cost_bits = []
    if row["cost_usd"] is not None:
        usd = float(row["cost_usd"])
        cost_bits.append(f"{_cny(usd)}（≈ ${usd:.2f}）")
    if row["api_calls"] is not None:
        cost_bits.append(f"{int(row['api_calls'])} 次调用")
    if row["total_tokens"] is not None:
        cost_bits.append(f"{int(row['total_tokens'])} tokens")
    if cost_bits:
        basic.append(_kv_html("花费 / 用量", html.escape(" · ".join(cost_bits))))
    basic_section = _detail_section("基本", "\n".join(x for x in basic if x))

    approval_body = ""
    if latest is not None:
        a_items = [
            _kv("审批", f"#{latest['id']}"),
            _kv("动作", latest["action"]),
            _kv("状态", _label(_APPROVAL_STATUS_LABELS, latest["status"])),
        ]
        risk = str(adetail.get("risk") or "").strip()
        risk_reason = str(adetail.get("risk_reason") or "").strip()
        risk_text = " · ".join(x for x in (risk, risk_reason) if x)
        if risk_text:
            a_items.append(_kv("判定", risk_text))
        reviewer = adetail.get("reviewer")
        if isinstance(reviewer, dict):
            review_text = " · ".join(
                str(x).strip() for x in
                (reviewer.get("decision"), reviewer.get("reason"))
                if x is not None and str(x).strip()
            )
            if review_text:
                a_items.append(_kv("复核", review_text))
        elif reviewer:
            a_items.append(_kv("复核", reviewer))
        a_items.append(_kv("自检", adetail.get("checks")))
        a_items.append(_kv("决定于", _local_time(latest["decided_at"])))
        a_items.append(_kv("执行于", _local_time(latest["executed_at"])))
        approval_body = _detail_section(
            "判定与审批", "\n".join(x for x in a_items if x))

    change_items = []
    files = adetail.get("files")
    if isinstance(files, (list, tuple)) and files:
        lis = "".join(f"<li>{html.escape(str(f))}</li>" for f in files)
        change_items.append(_kv_html("文件", f'<ul class="files">{lis}</ul>'))
    elif files:
        change_items.append(_kv("文件", files))
    for key, label in (("diff", "改动"), ("commit", "提交"),
                       ("pr_title", "PR 标题"), ("branch", "分支")):
        change_items.append(_kv(label, adetail.get(key)))
    url = adetail.get("url")
    if url:
        http = _http_url(url)
        if http:
            safe = html.escape(http, quote=True)
            change_items.append(_kv_html(
                "链接", f'<a href="{safe}" rel="noopener">{html.escape(http)}</a>'))
        else:
            change_items.append(_kv("链接", url))
    change_section = _detail_section(
        "改动", "\n".join(x for x in change_items if x))

    summary = adetail.get("summary")
    summary_text = str(summary or "").strip()
    summary_section = _detail_section(
        "摘要",
        f'<pre class="dump">{html.escape(str(summary or ""))}</pre>'
        if summary_text else "")

    deliveries = _query(
        conn,
        "SELECT body, status, created_at, sent_at FROM deliveries "
        "WHERE event_id = ? ORDER BY id DESC LIMIT 5",
        (event_id,),
    )
    delivery_rows = []
    for d in deliveries:
        body = str(d["body"] or "")
        if len(body) > 200:
            body = body[:200] + "…"
        when = _local_time(d["sent_at"] or d["created_at"])
        meta = str(d["status"])
        if when:
            meta = f"{meta} · {when}"
        delivery_rows.append(
            '<div class="delivery">'
            f'<div class="dmeta">{html.escape(meta)}</div>'
            f'<div class="dbody">{html.escape(body)}</div>'
            "</div>"
        )
    delivery_section = _detail_section("投递", "\n".join(delivery_rows))

    issue_url = _http_url(payload.get("url"))
    source_section = ""
    if issue_url:
        safe = html.escape(issue_url, quote=True)
        source_section = _detail_section(
            "原文",
            f'<div class="kv"><span class="v">'
            f'<a href="{safe}" rel="noopener">{html.escape(issue_url)}</a>'
            f'</span></div>')

    error = str(row["error"] or "").strip()
    error_section = _detail_section(
        "错误",
        f'<pre class="dump">{html.escape(str(row["error"]))}</pre>'
        if error else "")

    sections = "\n".join(x for x in (
        basic_section, approval_body, change_section, summary_section,
        delivery_section, source_section, error_section,
    ) if x)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · 事件 #{row['id']}</title>
<style>{_CSS}</style>
</head>
<body>
<main>
<p class="back"><a href="/">← 看板</a></p>
{head}
<div class="stack">
{sections}
</div>
</main>
</body>
</html>
"""


def render_event_page(db_path: Path | str, event_id: int) -> str | None:
    path = Path(db_path)
    conn = connect_ro(path)
    try:
        return _event_detail_html(conn, event_id)
    finally:
        if conn is not None:
            conn.close()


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


def _approvals_page_html(conn: sqlite3.Connection | None) -> str:
    waiting = _query(
        conn,
        "SELECT id, action, detail FROM approvals WHERE status='waiting' ORDER BY id",
    )
    if waiting:
        rows = []
        for row in waiting:
            detail = _detail(row["detail"])
            title = str(detail.get("title") or detail.get("pr_title") or "（无标题）")
            aid = row["id"]
            rows.append(
                '<div class="list-row">'
                f'<div class="row-main">#{html.escape(str(aid))} · '
                f'{html.escape(str(row["action"]))} · {html.escape(title)}</div>'
                '<div class="need-hint">批准：'
                f'<code>python src/cli.py approve {html.escape(str(aid))}</code>'
                '</div></div>'
            )
        waiting_body = "\n".join(rows)
    else:
        waiting_body = '<p class="empty">没有等待中的审批</p>'

    recent = _query(
        conn,
        "SELECT id, event_id, status, detail, decided_at FROM approvals "
        "WHERE status IN ('approved','rejected') AND decided_at IS NOT NULL "
        "ORDER BY decided_at DESC, id DESC LIMIT 30",
    )
    if recent:
        rows = []
        for row in recent:
            detail = _detail(row["detail"])
            if detail.get("auto_approved_because"):
                label = "自动"
            elif str(row["status"]) == "approved":
                label = "已批"
            else:
                label = "已拒"
            title = str(detail.get("title") or detail.get("pr_title") or "（无标题）")
            ts = _parse_ts(row["decided_at"])
            when = _short_local(ts) if ts is not None else str(row["decided_at"] or "")
            text = (f"#{row['id']} · {label} · {title} · {when}")
            inner = f'<span class="row-main">{html.escape(text)}</span>'
            if row["event_id"] is not None:
                rows.append(
                    f'<a class="list-row" href="/event?id={row["event_id"]}">{inner}</a>')
            else:
                rows.append(f'<div class="list-row">{inner}</div>')
        recent_body = "\n".join(rows)
    else:
        recent_body = '<p class="empty">（暂无决定）</p>'

    body = (
        '<div class="stack">'
        '<section class="panel" id="approval-share">'
        '<h2>近 30 天决定占比</h2>'
        f'<div class="body">{_decision_bar_html(conn)}</div></section>'
        '<section class="panel"><h2>等待中的</h2>'
        f'<div class="body">{waiting_body}</div></section>'
        '<section class="panel"><h2>最近的</h2>'
        f'<div class="body">{recent_body}</div></section>'
        '</div>'
    )
    return _subpage_html("审批", body)


def render_approvals_page(db_path: Path | str) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _approvals_page_html(conn)
    finally:
        if conn is not None:
            conn.close()


def _prs_page_html(conn: sqlite3.Connection | None) -> str:
    pr_states, fetched_at = _pr_state_data(conn)
    repo, known, decided_at = _pr_inventory(conn)

    if fetched_at is not None:
        age = _relative_time(fetched_at)
        stale = (datetime.now(timezone.utc) - fetched_at).total_seconds() > \
            PR_STATES_STALE.total_seconds()
        if stale:
            age += " · 可能已旧"
        head_right = f"PR 状态更新于 {html.escape(age)}"
    else:
        head_right = "PR 状态更新于 未知"

    def _url_for(number: int, info: dict) -> str | None:
        url = info.get("url")
        if not url and repo:
            url = f"https://github.com/{repo}/pull/{number}"
        return str(url) if url and _HTTP_URL.match(str(url)) else None

    open_nums = sorted(
        (int(n) for n, s in pr_states.items() if s == "open" and n.isdigit()),
        reverse=True,
    )
    if open_nums:
        rows = []
        for number in open_nums:
            info = known.get(number, {})
            issue_number = info.get("number")
            title = info.get("title") or ""
            what = f"#{issue_number} {title}".strip() if issue_number is not None else title
            what = what or "（无标题）"
            text = f"PR #{number} · {what} · 待你合"
            inner = f'<span class="row-main">{html.escape(text)}</span>'
            url = _url_for(number, info)
            if url:
                rows.append(
                    f'<a class="list-row" href="{html.escape(url, quote=True)}" '
                    f'target="_blank" rel="noopener">{inner}</a>')
            else:
                rows.append(f'<div class="list-row">{inner}</div>')
        open_body = "\n".join(rows)
    elif pr_states:
        open_body = '<p class="empty">没有 —— PR 都合了</p>'
    else:
        open_body = '<p class="empty">还没有 PR 状态（等下次 poll）</p>'

    recent_nums = [int(n) for n, s in pr_states.items()
                   if s in ("merged", "closed") and n.isdigit()]
    recent_nums.sort(
        key=lambda n: (decided_at.get(n) or datetime.min.replace(tzinfo=timezone.utc), n),
        reverse=True,
    )
    recent_nums = recent_nums[:20]
    if recent_nums:
        rows = []
        for number in recent_nums:
            info = known.get(number, {})
            label = "已合并" if pr_states.get(str(number)) == "merged" else "已关闭"
            title = info.get("title") or "（无标题）"
            text = f"PR #{number} · {label} · {title}"
            inner = f'<span class="row-main">{html.escape(text)}</span>'
            url = _url_for(number, info)
            if url:
                rows.append(
                    f'<a class="list-row" href="{html.escape(url, quote=True)}" '
                    f'target="_blank" rel="noopener">{inner}</a>')
            else:
                rows.append(f'<div class="list-row">{inner}</div>')
        recent_body = "\n".join(rows)
    else:
        recent_body = '<p class="empty">（暂无合并 / 关闭）</p>'

    body = (
        '<div class="stack">'
        '<section class="panel"><h2>开着的（待你合）</h2>'
        f'<div class="body">{open_body}</div></section>'
        '<section class="panel"><h2>最近合并 / 关闭</h2>'
        f'<div class="body">{recent_body}</div></section>'
        '</div>'
    )
    return _subpage_html("PR", body, head_right)


def render_prs_page(db_path: Path | str) -> str:
    conn = connect_ro(Path(db_path))
    try:
        return _prs_page_html(conn)
    finally:
        if conn is not None:
            conn.close()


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
    total = window("")

    def tile_html(label: str, row) -> str:
        usd = float(row["cost"] or 0)
        return (
            '<div class="tile t-spend">'
            f'<div class="k">{html.escape(label)}</div>'
            f'<div class="v">{_cny(usd, rate)}</div>'
            f'<div class="s muted">≈ ${usd:.2f}</div>'
            '</div>')

    summary_body = "".join((
        tile_html("今日", today),
        tile_html("近 7 天", week),
        tile_html("近 30 天", month),
        tile_html("累计", total),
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
            f'<td class="num">{bucket["tokens"]:,}</td>'
            '</tr>')
    if daily_rows:
        daily_body = (
            '<table class="spend-table">'
            '<thead><tr><th>日期</th><th class="num">花费</th>'
            '<th class="num">调用</th><th class="num">tokens</th></tr></thead>'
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
    return _subpage_html("花费", body, f"窗口 {days} 天")


def render_spend_page(db_path: Path | str, days: int = 30) -> str:
    if days not in (7, 30, 90):
        days = 30
    conn = connect_ro(Path(db_path))
    try:
        return _spend_page_html(conn, days)
    finally:
        if conn is not None:
            conn.close()


_CSS = """
:root{
  --bg:#090d12; --panel:#101722; --panel2:#0d131c; --line:#1d2836; --line2:#253344;
  --ink:#e6edf3; --muted:#95a6b9; --dim:#73859a;
  --cyan:#4fd1c5; --blue:#58a6ff; --green:#3fb950; --amber:#e3b341; --red:#f85149;
  --accent:#4fd1c5; --ok:#3fb950; --warn:#e3b341; --bad:#f85149;
  --mono:"Cascadia Mono",Consolas,monospace;
}
*{box-sizing:border-box}
html{color-scheme:dark}
html,body{margin:0}
body{
  background:
    radial-gradient(1000px 560px at 6% -12%, rgba(79,209,197,.13), transparent 62%),
    radial-gradient(900px 520px at 98% -6%, rgba(88,166,255,.12), transparent 58%),
    radial-gradient(700px 480px at 60% 110%, rgba(124,92,255,.08), transparent 60%),
    var(--bg);
  color:var(--ink); font:14px/1.5 "Segoe UI","Microsoft YaHei",sans-serif;
  font-variant-numeric:tabular-nums; min-height:100vh;
}
body::before{
  content:"";position:fixed;inset:0;pointer-events:none;z-index:0;
  background-image:radial-gradient(rgba(255,255,255,.055) 1px, transparent 1px);
  background-size:26px 26px;
  -webkit-mask-image:linear-gradient(180deg, rgba(0,0,0,.9), transparent 72%);
  mask-image:linear-gradient(180deg, rgba(0,0,0,.9), transparent 72%);
}
a{color:var(--cyan);text-decoration:none}
a:hover{text-decoration:underline}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#22303f;border-radius:6px;border:2px solid var(--bg)}
::-webkit-scrollbar-thumb:hover{background:#2d3f52}

header{position:relative;z-index:1;display:flex;align-items:center;gap:18px;
  background:rgba(16,23,34,.82);backdrop-filter:blur(8px);
  padding:14px 28px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.brand{font-weight:700;letter-spacing:.22em;font-size:14px;color:#fff}
.pill{display:inline-flex;align-items:center;gap:8px;font-size:13px;color:#a9b8c9}
.dot{width:8px;height:8px;border-radius:50%;background:var(--green);
  box-shadow:0 0 10px rgba(63,185,80,.9);animation:pulse 2.4s ease-out infinite}
.dot.bad{background:var(--red);box-shadow:0 0 10px rgba(248,81,73,.85);
  animation:none}
@keyframes pulse{
  0%{box-shadow:0 0 0 0 rgba(63,185,80,.55),0 0 10px rgba(63,185,80,.9)}
  70%{box-shadow:0 0 0 9px rgba(63,185,80,0),0 0 10px rgba(63,185,80,.9)}
  100%{box-shadow:0 0 0 0 rgba(63,185,80,0),0 0 10px rgba(63,185,80,.9)}
}
header .right{margin-left:auto;font-size:12.5px;color:var(--dim)}
.sep{color:var(--line2)}

main{position:relative;z-index:1;max-width:1360px;margin:0 auto;padding:20px 24px 40px}

.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin-bottom:18px}
.tile{position:relative;background:linear-gradient(180deg,#121b27,#0e151f);
  border:1px solid var(--line);border-radius:12px;padding:14px 16px 13px;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.04), 0 0 0 rgba(0,0,0,0);
  transition:box-shadow .25s ease, border-color .25s ease}
.tile:hover{border-color:rgba(79,209,197,.35);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.05), 0 0 26px rgba(79,209,197,.14)}
.tile-link{position:absolute;inset:0;border-radius:12px;z-index:1}
.tile-link:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.tile .more{text-align:right;color:var(--dim);margin-top:6px}
.tile .merge-row{position:relative;z-index:2}
.tile .k{font-size:12px;letter-spacing:.1em;font-weight:600;color:var(--muted)}
.tile .v{font-size:31px;font-weight:700;line-height:1.15;letter-spacing:-.01em;
  margin-top:3px;font-family:var(--mono)}
.tile .u{font-size:13px;font-weight:500;color:var(--muted);letter-spacing:0;
  font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.tile .s{font-size:12.5px;color:#c4d0dd;margin-top:3px}
.tile .s.muted{color:var(--dim)}
.tile .s.ok{color:var(--green)}
.tile .progress{height:7px;border-radius:4px;background:#1a2431;
  margin:9px 0 7px;overflow:hidden}
.tile .progress>i{display:block;height:100%;border-radius:4px;
  background:linear-gradient(90deg,#2f6f9f,#58a6ff);
  box-shadow:0 0 12px rgba(88,166,255,.55)}
.t-target{box-shadow:inset 0 2px 0 rgba(227,179,65,.7), 0 0 24px rgba(227,179,65,.05)}
.t-target .v{color:var(--amber)}
.t-spend{box-shadow:inset 0 2px 0 rgba(88,166,255,.7), 0 0 24px rgba(88,166,255,.05)}
.t-spend .v{color:var(--blue)}
.t-approve{box-shadow:inset 0 2px 0 rgba(63,185,80,.7), 0 0 24px rgba(63,185,80,.05)}
.t-approve .v{color:var(--green)}
.t-approve .v.waiting{color:var(--amber)}
.t-merge{box-shadow:inset 0 2px 0 rgba(79,209,197,.7), 0 0 24px rgba(79,209,197,.05)}
.t-merge .v{color:var(--cyan)}
.tiles-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}
.ring{flex:none;margin-top:2px}
.ring text{font-family:var(--mono);font-size:12px;fill:#e3b341}
.spark{display:block;width:100%;height:40px;margin-top:8px}

.grid{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:20px;
  align-items:start}
.panel{background:rgba(16,23,34,.86);border:1px solid var(--line);
  border-radius:12px;box-shadow:0 8px 30px rgba(0,0,0,.25)}
.panel h2{margin:0;padding:12px 16px 10px;font-size:12px;letter-spacing:.12em;
  font-weight:600;color:var(--muted);border-bottom:1px solid var(--line)}
.panel .body{padding:4px 16px 10px}
.panel-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;padding:12px 16px 10px;border-bottom:1px solid var(--line)}
.panel-head h2{padding:0;border-bottom:0}
.panel-more{font-size:12.5px;color:var(--cyan);white-space:nowrap}
#heatmap{margin-bottom:18px}
.heat-head{align-items:center}
.heat-nav{font-size:16px;line-height:1;color:var(--cyan);text-decoration:none;
  padding:2px 7px;border-radius:6px}
.heat-nav:hover{background:rgba(79,209,197,.12);text-decoration:none}
.heat-nav.disabled{color:var(--dim);opacity:.4;pointer-events:none}
.panel .body.heat-body{display:flex;align-items:flex-end;justify-content:space-between;
  gap:16px;padding:12px 16px;flex-wrap:wrap}
.heat-wrap{display:flex;flex-direction:column;gap:5px;flex:1;min-width:0}
.heat-cal{display:flex;gap:4px;align-items:flex-start}
.heat-days{display:grid;grid-template-rows:repeat(7,14px);gap:4px;font-size:11px;
  line-height:14px;color:var(--dim)}
.heat-day{display:block;width:12px;text-align:right}
.heat-grid{display:grid;grid-auto-flow:column;grid-template-rows:repeat(7,14px);
  grid-auto-columns:14px;gap:4px}
.heat-cell{display:block;width:14px;height:14px;border-radius:3px;background:#1b2532}
.heat-grid .heat-cell{width:auto}
.heat-cell.lv0{background:#1b2532}
.heat-cell.lv1{background:#0e4a52}
.heat-cell.lv2{background:#166f75}
.heat-cell.lv3{background:#2e9a96}
.heat-cell.lv4{background:#4fd1c5}
.heat-cell.blank{background:transparent}
.heat-cell.future{background:transparent;border:1px dashed #263241;box-sizing:border-box}
.heat-cell[title]:not([title=""]):hover{box-shadow:0 0 0 1px rgba(79,209,197,.65)}
.heat-side{display:flex;flex-direction:column;align-items:flex-end;gap:8px}
.heat-summary{font-size:12px;color:var(--muted);white-space:nowrap}
.heat-legend{display:flex;align-items:center;gap:4px;font-size:12px;
  color:var(--dim);white-space:nowrap}
.heat-legend .heat-cell{display:inline-block}
.ev-overview{padding:12px 16px 14px;display:flex;flex-direction:column;gap:12px}
.ev-status{display:flex;flex-direction:column;gap:6px}
.ev-status-bar{display:flex;height:16px;border-radius:4px;overflow:hidden;
  background:#1a2431}
.ev-status-seg{display:block;height:100%}
.ev-status-seg.merged{background:#8fa3b8}
.ev-status-seg.open{background:var(--amber)}
.ev-status-seg.closed{background:var(--muted)}
.ev-status-seg.fail{background:var(--red)}
.ev-status-seg.waiting{background:#f0a92e}
.ev-status-seg.other{background:#4a5a6b}
.ev-status-legend{font-size:12px;color:var(--dim)}
.ev-daily-wrap{display:flex;flex-direction:column;gap:4px}
.ev-daily-label{font-size:12px;color:var(--dim)}
.ev-daily{display:flex;align-items:flex-end;gap:3px;height:56px}
.ev-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end}
.ev-day-bar{display:block;width:100%;border-radius:2px 2px 0 0;
  background:var(--cyan);min-height:1px}
.ev-day-bar.zero{background:#1b2532}
.chips{display:flex;flex-wrap:wrap;gap:8px;padding:12px 16px 8px}
.chips a{font-size:12.5px;padding:3px 10px;border-radius:999px;
  border:1px solid var(--line2);color:var(--muted);text-decoration:none}
.chips a:hover{border-color:rgba(79,209,197,.45);color:#dce6f0;text-decoration:none}
.chips a.on{color:#061418;background:var(--cyan);border-color:var(--cyan);font-weight:600}
.spend-chips{padding:0}
.spend-tiles{margin-bottom:0;padding-top:8px}
.spend-chart{display:flex;flex-direction:column;gap:4px;padding:8px 0 4px}
.spend-bars{display:flex;align-items:flex-end;gap:2px;height:110px}
.spend-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end}
.spend-bar{display:block;width:100%;border-radius:2px 2px 0 0;background:#2f6f9f;min-height:1px}
.spend-bar.zero{background:#1b2532}
.spend-bar.today{background:var(--cyan);box-shadow:0 0 8px rgba(79,209,197,.5)}
.spend-axis{display:flex;gap:2px;height:14px;font-size:11px;color:var(--dim)}
.spend-tick{flex:1;min-width:0;white-space:nowrap;overflow:visible}
.spend-table{width:100%;border-collapse:collapse;font-size:13px;margin:6px 0}
.spend-table th{text-align:left;font-size:12px;font-weight:600;color:var(--muted);
  padding:6px 0;border-bottom:1px solid var(--line)}
.spend-table td{padding:7px 0;border-top:1px solid var(--line);color:#dce6f0}
.spend-table tr:first-child td{border-top:0}
.spend-table .num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums}
.spend-table th.num{font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.events-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:2px 16px 8px;font-size:12.5px;color:var(--dim);flex-wrap:wrap}
.events-meta{color:var(--dim)}
.pager{display:flex;gap:10px}
.pager a{color:var(--cyan)}
.pager .disabled{color:var(--dim)}
.pager-bottom{padding:4px 16px 12px;justify-content:flex-end}
aside{display:flex;flex-direction:column;gap:16px}

.row{display:grid;grid-template-columns:64px minmax(0,1fr) 56px minmax(0,1fr) 76px;
  gap:8px;align-items:baseline;padding:9px 0;border-top:1px solid var(--line);
  color:inherit;text-decoration:none}
.row:first-child{border-top:0}
.row:hover{background:rgba(255,255,255,.03)}
.badge{display:inline-block;padding:1px 7px;border-radius:3px;font-size:12px;
  font-weight:600;white-space:nowrap;text-align:center}
.badge.pr{color:var(--amber);background:rgba(227,179,65,.12);
  border:1px solid rgba(227,179,65,.35)}
.badge.wait{color:var(--amber);background:rgba(227,179,65,.14);
  border:1px solid rgba(227,179,65,.42)}
.badge.merged{color:#8fa3b8;background:rgba(143,163,184,.12);
  border:1px solid rgba(143,163,184,.25)}
.badge.closed{color:var(--muted);background:rgba(149,166,185,.10);
  border:1px solid rgba(149,166,185,.22)}
.badge.done{color:#a9b8c9;background:rgba(149,166,185,.12);
  border:1px solid rgba(149,166,185,.22)}
.badge.fail{color:var(--red);background:rgba(248,81,73,.12);
  border:1px solid rgba(248,81,73,.35)}
.badge.run{color:var(--blue);background:rgba(88,166,255,.12);
  border:1px solid rgba(88,166,255,.35)}
.title{font-size:13.5px;color:#dce6f0;display:-webkit-box;-webkit-box-orient:vertical;
  -webkit-line-clamp:2;overflow:hidden;white-space:normal;line-height:1.35}
.sub{font-size:12px;color:var(--dim);font-family:var(--mono);margin-top:1px}
.pr{font-size:12.5px;font-weight:600;color:var(--cyan);white-space:nowrap}
.when{font-size:12px;color:var(--dim);text-align:right;white-space:nowrap}

.dec-bar{display:flex;height:14px;border-radius:4px;overflow:hidden;
  background:#1a2431;margin:7px 0 8px}
.dec-seg{display:block;height:100%}
.dec-seg.auto{background:var(--muted)}
.dec-seg.human{background:var(--green)}
.dec-seg.reject{background:var(--red)}
.dec-legend{font-size:12px;color:var(--dim)}
.dec-more,.fail-more{display:block;text-align:right;margin-top:8px}
.fail-stat .v{font-size:31px;font-weight:700;line-height:1.15;color:var(--red);
  font-family:var(--mono);margin-top:3px}
.fail-recent{font-size:12.5px;color:var(--muted);margin-top:3px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.alarm{font-size:12.5px;padding:4px 0}
.alarm .t{color:var(--dim);font-size:12px}
.alarm.open .alarm-title{color:#ff9b94;font-weight:600}
.alarm.recovered .alarm-title{color:var(--muted)}
.alarm-state{color:var(--dim);font-size:12px;font-weight:400;margin-left:6px}
a.row{color:inherit;text-decoration:none}
a.row:hover{text-decoration:none}
.pr-age{font-size:12px;color:var(--dim);padding:2px 0 6px}
.pr-age.stale{color:var(--amber)}
.merge-row{display:flex;flex-wrap:wrap;gap:4px;align-items:baseline;
  padding:7px 0;border-top:1px solid var(--line);font-size:12.5px;
  color:inherit;text-decoration:none;overflow-wrap:anywhere}
.merge-row .what{color:var(--muted)}
.merge-row .wait{white-space:nowrap;font-weight:600;color:var(--amber)}
.empty{color:var(--muted);font-size:12.5px}
.empty-line{font-size:12px;line-height:1.4;margin:0;padding:0}
.empty-line.stale{color:var(--amber)}
.alarm-banner{padding:11px 16px;margin-bottom:20px;
  border:1px solid rgba(248,81,73,.45);border-radius:10px;
  background:rgba(248,81,73,.10);color:#ff9b94;font-size:13.5px;font-weight:600}
.foot{margin-top:18px;font-size:12px;color:var(--dim)}

.now{display:flex;align-items:center;gap:12px;padding:11px 16px;
  margin-bottom:16px;border:1px solid var(--line);border-radius:10px;
  background:rgba(16,23,34,.86);font-size:13.5px}
.need-line{font-size:12px;overflow-wrap:anywhere;margin-top:4px}
.need-hint{font-size:12px;color:var(--dim);margin-top:4px}
.need-line code,.need-hint code,.foot code{font-family:var(--mono);
  font-size:12px;color:var(--cyan)}

.back{margin:0 0 14px;font-size:13px}
.page-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;flex-wrap:wrap;margin:0 0 16px}
.page-head h1{margin:0;font-size:20px;font-weight:650}
.page-head .s{font-size:12.5px;color:var(--dim)}
.list-row{padding:9px 0;border-top:1px solid var(--line);font-size:13px;
  color:#dce6f0}
.list-row:first-child{border-top:0}
a.list-row{display:block;color:inherit;text-decoration:none}
a.list-row:hover{background:rgba(255,255,255,.03);text-decoration:none}
.list-row .row-main{overflow-wrap:anywhere}
.ev-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 16px}
.ev-head h1{margin:0;font-size:18px;font-weight:650}
.stack{display:flex;flex-direction:column;gap:16px}
.kv{display:grid;grid-template-columns:96px minmax(0,1fr);gap:10px;
  padding:5px 0;font-size:13px;align-items:baseline}
.kv .k{color:var(--muted)}
.kv .v{overflow-wrap:anywhere;min-width:0}
.dump{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;
  font:12.5px/1.55 "Segoe UI","Microsoft YaHei",sans-serif}
.files{margin:0;padding-left:18px;font-family:var(--mono);font-size:12px;
  overflow-wrap:anywhere}
.delivery{padding:8px 0;border-top:1px solid var(--line);font-size:12.5px}
.delivery:first-child{border-top:0}
.delivery .dmeta{color:var(--muted);font-size:12px;margin-bottom:2px}
.delivery .dbody{white-space:pre-wrap;overflow-wrap:anywhere}

@keyframes update-flash{
  0%{background-color:rgba(79,209,197,.08)}
  100%{background-color:transparent}
}
#main.flash{animation:update-flash .18s ease-out}
@media (prefers-reduced-motion: reduce){
  *{animation:none !important;transition:none !important}
}
"""

_SCRIPT = """<script>
(function () {
  function secs(iso) {
    var t = Date.parse(iso);
    if (isNaN(t)) return null;
    return Math.max(0, (Date.now() - t) / 1000);
  }
  function relText(s) {
    if (s < 60) return "刚刚";
    if (s < 3600) return Math.floor(s / 60) + " 分钟前";
    if (s < 86400) return Math.floor(s / 3600) + " 小时前";
    return Math.floor(s / 86400) + " 天前";
  }
  function tick() {
    var rels = document.querySelectorAll("[data-rel]");
    for (var i = 0; i < rels.length; i++) {
      var s = secs(rels[i].getAttribute("datetime"));
      if (s === null) continue;
      var el = rels[i].querySelector(".rel") || rels[i];
      el.textContent = relText(s);
    }
    var beats = document.querySelectorAll("[data-beat]");
    for (var j = 0; j < beats.length; j++) {
      var bs = secs(beats[j].getAttribute("data-beat"));
      if (bs === null) continue;
      beats[j].textContent = bs < 60 ? Math.round(bs) + " 秒"
        : bs < 3600 ? (bs / 60).toFixed(1) + " 分钟"
        : (bs / 3600).toFixed(1) + " 小时";
    }
    var oks = document.querySelectorAll("[data-ok-age]");
    for (var k = 0; k < oks.length; k++) {
      var os = secs(oks[k].getAttribute("data-ok-age"));
      if (os === null) continue;
      oks[k].textContent = os < 90 ? os.toFixed(0) + " 秒前"
        : os < 5400 ? (os / 60).toFixed(0) + " 分钟前"
        : (os / 3600).toFixed(1) + " 小时前";
    }
    var sines = document.querySelectorAll("[data-since]");
    for (var m = 0; m < sines.length; m++) {
      var ss = secs(sines[m].getAttribute("data-since"));
      if (ss === null) continue;
      sines[m].textContent = ss < 60 ? "已 " + Math.floor(ss) + " 秒"
        : ss < 3600 ? "已 " + Math.floor(ss / 60) + " 分钟"
        : "已 " + Math.floor(ss / 3600) + " 小时";
    }
    var fets = document.querySelectorAll("[data-fetched]");
    for (var p = 0; p < fets.length; p++) {
      var fs = secs(fets[p].getAttribute("data-fetched"));
      if (fs === null) continue;
      var el = fets[p].querySelector(".pr-age-text");
      if (el) el.textContent = relText(fs) + (fs > 900 ? " · 可能已旧" : "");
      fets[p].classList.toggle("stale", fs > 900);
    }
  }
  tick();
  setInterval(tick, 1000);
  if (!window.EventSource) return;
  var es = new EventSource("/events");
  es.onmessage = function () {
    fetch("/", { cache: "no-store" }).then(function (r) { return r.text(); }).then(function (t) {
      var doc = new DOMParser().parseFromString(t, "text/html");
      ["hdr", "main"].forEach(function (id) {
        var fresh = doc.getElementById(id);
        var cur = document.getElementById(id);
        if (fresh && cur) cur.innerHTML = fresh.innerHTML;
      });
      var mainEl = document.getElementById("main");
      if (mainEl) {
        mainEl.classList.remove("flash");
        void mainEl.offsetWidth;
        mainEl.classList.add("flash");
        setTimeout(function () { mainEl.classList.remove("flash"); }, 200);
      }
      tick();
    }).catch(function () {});
  };
})();
</script>"""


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


class BoardHandler(BaseHTTPRequestHandler):
    server_version = "wick-board/1"

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        path = parts.path
        if path == "/events":
            params = parse_qs(parts.query)
            accept = self.headers.get("Accept", "")
            # /events is both the SSE stream and the events page. A query
            # string or a browser navigation (Accept: text/html) asks for the
            # page; EventSource and the SSE selftest send neither.
            if params or "text/html" in accept:
                raw_st = (params.get("st") or ["all"])[0]
                st = raw_st if raw_st in EVENT_FILTER_KEYS else "all"
                raw_page = (params.get("page") or ["1"])[0]
                try:
                    page_no = int(raw_page)
                except (TypeError, ValueError):
                    page_no = 1
                if page_no < 1:
                    page_no = 1
                page = render_events_page(
                    getattr(self.server, "db_path", DEFAULT_DB), st, page_no)
                self._send_html(page)
            else:
                self._serve_events()
            return
        if path == "/event":
            params = parse_qs(parts.query)
            raw_id = (params.get("id") or [""])[0]
            try:
                event_id = int(raw_id)
            except (TypeError, ValueError):
                self.send_error(404, "not found")
                return
            page = render_event_page(
                getattr(self.server, "db_path", DEFAULT_DB), event_id)
            if page is None:
                self.send_error(404, "not found")
                return
            self._send_html(page)
            return
        if path == "/approvals":
            page = render_approvals_page(
                getattr(self.server, "db_path", DEFAULT_DB))
            self._send_html(page)
            return
        if path == "/prs":
            page = render_prs_page(getattr(self.server, "db_path", DEFAULT_DB))
            self._send_html(page)
            return
        if path == "/spend":
            params = parse_qs(parts.query)
            raw_days = (params.get("days") or ["30"])[0]
            try:
                days = int(raw_days)
            except (TypeError, ValueError):
                days = 30
            if days not in (7, 30, 90):
                days = 30
            page = render_spend_page(
                getattr(self.server, "db_path", DEFAULT_DB), days)
            self._send_html(page)
            return
        if path not in ("/", ""):
            self.send_error(404, "not found")
            return
        params = parse_qs(parts.query)
        raw_month = (params.get("m") or [None])[0]
        page = render_page(getattr(self.server, "db_path", DEFAULT_DB),
                           raw_month)
        self._send_html(page)

    def _send_html(self, page: str) -> None:
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_events(self) -> None:
        """SSE stream: `data: reload` only when the visible state changes.

        Heartbeat and lease writes touch meta/worker_leases, which are not in
        the fingerprint, so an idle worker no longer reloads the page every 5s.
        """
        db_path = getattr(self.server, "db_path", DEFAULT_DB)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.close_connection = True
        conn = None
        last_fp = None
        last_ping = time.monotonic()
        try:
            # Snapshot before saying "connected" so a write the client makes
            # after reading that line cannot be folded into the baseline.
            conn = connect_ro(db_path)
            last_fp = _state_fingerprint(conn) if conn is not None else None
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                if conn is None:
                    conn = connect_ro(db_path)
                    if conn is not None:
                        last_fp = _state_fingerprint(conn)
                else:
                    fp = _state_fingerprint(conn)
                    if fp != last_fp:
                        last_fp = fp
                        self.wfile.write(b"data: reload\n\n")
                        self.wfile.flush()
                if time.monotonic() - last_ping >= SSE_HEARTBEAT_SECONDS:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()
                time.sleep(SSE_POLL_SECONDS)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            if conn is not None:
                conn.close()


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
                           "告警", "python src/cli.py approve",
                           "待你合 PR", "还没有 PR 状态", "验收目标"):
                assert marker in missing_html, (marker, missing_html)
            assert "无需批准" not in missing_html

            # Empty DB (schema present, no rows) renders without writing.
            empty = root / "empty.db"
            dbmod.connect(empty).close()
            empty_before = digest(empty)
            empty_html = render_page(empty)
            assert digest(empty) == empty_before, "空库渲染改动了数据库文件"
            for marker in ("最近活动 · 最近 5 条", "没有等待中的审批",
                           "已批 0 · 已拒 0",
                           "（暂无决定）", "（暂无失败）", '<p class="empty">无</p>',
                           "待你合 PR", "验收目标", "30 天目标 ≤ 10 次",
                           "滚动 30 天 0 次为上线前旧账",
                           "次人工决定", "没有等待中的审批"):
                assert marker in empty_html, (marker, empty_html)
            assert "无需批准" not in empty_html
            assert 'class="now' not in empty_html, "空闲时不渲染 now 行"
            assert 'class="alarm-banner"' not in empty_html, "无告警时不该有 banner"
            assert "最近告警" not in empty_html
            assert "近 30 天人工决定" not in empty_html

            # #222/#230: acceptance KPI tile with a fixed "now" pins D and wording.
            empty_ro = connect_ro(empty)
            assert empty_ro is not None
            try:
                fixed_acc = _acceptance_tile_html(empty_ro, today=date(2026, 12, 26))
            finally:
                empty_ro.close()
            for marker in ("30 天目标 ≤ 10 次",
                           "滚动 30 天 0 次为上线前旧账",
                           "第 10 / 30 天 · 距窗口满还有 20 天",
                           "10/30", "次人工决定", "stroke-dasharray="):
                assert marker in fixed_acc, (marker, fixed_acc)
            assert "已达标" not in fixed_acc
            met_acc = _acceptance_tile_html(None, today=date(2027, 1, 15))
            assert ("第 30 / 30 天" in met_acc and "30/30" in met_acc
                    and "已达标" in met_acc), met_acc
            assert "距 30 天窗口满还有" not in met_acc

            # M counts human decisions since 12-16 (local midnight), excluding
            # auto-approved grants and older rows; rolling N matches M here.
            acc_db = root / "acceptance.db"
            aconn = dbmod.connect(acc_db)
            for stamp, status, detail in (
                ("2026-12-20T04:00:00+00:00", "approved", "{}"),
                ("2026-12-25T04:00:00+00:00", "rejected", "{}"),
                ("2026-12-24T04:00:00+00:00", "approved",
                 json.dumps({"auto_approved_because": "改动小而可逆"})),
                ("2025-01-01T00:00:00+00:00", "approved", "{}"),
            ):
                aconn.execute(
                    "INSERT INTO approvals (event_id, action, detail, status, "
                    "created_at, decided_at) VALUES (NULL, '提 PR', ?, ?, ?, ?)",
                    (detail, status, stamp, stamp),
                )
            aconn.commit()
            aconn.close()
            aro = connect_ro(acc_db)
            assert aro is not None
            try:
                acc_fixed = _acceptance_tile_html(aro, today=date(2026, 12, 26))
                acc_day30 = _acceptance_tile_html(aro, today=date(2027, 1, 15))
            finally:
                aro.close()
            assert ('<div class="v">2 <span class="u">次人工决定</span></div>'
                    in acc_fixed), acc_fixed
            assert ("滚动 30 天 2 次（上线前旧账 0 次）"
                    in acc_fixed), acc_fixed
            assert ("第 10 / 30 天 · 距窗口满还有 20 天"
                    in acc_fixed), acc_fixed
            assert "已达标" in acc_day30 and "未达标" not in acc_day30, acc_day30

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
                "实时更新 · 更新于",
                '<span class="brand">wick</span>',
                "最近活动 · 最近 5 条", "今日花费", "最近决定 · 近 30 天",
                "最近失败", "告警",
                "验收目标", "30 天目标 ≤ 10 次",
                "滚动 30 天 2 次（上线前旧账 0 次）",
                "第 11 / 30 天 · 距窗口满还有 19 天",
                'new EventSource("/events")',
                "worker alive", "心跳", "poll ok ·", "秒前",
                "cmyyy/wick#10", "cmyyy/wick#11",
                "有 PR 那条", "等待批准的活",
                "失败的活", "正在跑", "排队的活",
                ">待批准<", ">已提 PR<", ">失败<", ">进行中<", ">排队<",
                'title="https://github.com/cmyyy/wick/pull/4242"',
                ">PR #4242<",
                "GitHub 轮询:down:SSL", "· 最近一条",
                'class="alarm recovered"', "已恢复",
                "待你合 PR", "还没有 PR 状态",
                'class="alarm-banner"',
                "告警：GitHub 轮询:down:SSL · ",
                '<div class="tile t-approve" id="approve">',
                '<div class="v waiting">1</div>',
                f"#{aid_wait} · 提 PR · 等待批准的标题",
                f"python src/cli.py approve {aid_wait}",
                "python src/cli.py approve &lt;id&gt;",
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
                # Acceptance ring SVG.
                '<svg class="ring"',
                'stroke-dasharray="',
                ">11/30</text>",
                # Decisions: 30-day stacked bar + counts, no text list.
                'class="dec-bar"', 'class="dec-seg auto"',
                'class="dec-seg human"', 'class="dec-seg reject"',
                "自动 1 · 人批 1 · 驳回 1",
                # Failures: count + newest failure + link, no error list.
                'class="fail-stat"', '<div class="v">4</div>',
                "最近：", "失败的活",
                'href="/events?st=failed"',
                # Footer
                "只读 · 数据变化即刷新 · 批准走",
                # #232: 两卡整卡入口 + 「查看全部 →」.
                'href="/approvals"', 'href="/prs"', "查看全部 →",
            ):
                assert marker in data_html, (marker, data_html)

            assert data_html.count('href="/approvals"') == 2, data_html
            assert data_html.count('href="/prs"') == 1
            assert data_html.count('href="/spend"') == 1
            assert data_html.count('href="/events?st=failed"') == 1
            assert 'class="tile-link" href="/spend"' in data_html
            assert data_html.count("查看全部 →") == 4
            assert "查看历史 →" in data_html
            assert ".t-spend{box-shadow:inset 0 2px 0 rgba(88,166,255,.7)" in _CSS
            assert '.tile-link{' in _CSS
            assert data_html.count('<div class="tile t-target"') == 1
            assert data_html.count('<div class="tile t-spend"') == 1
            assert data_html.count('<div class="tile t-approve"') == 1
            assert data_html.count('<div class="tile t-merge"') == 1
            assert data_html.count('<svg') >= 2, "环形图与面积图都该在"
            assert "--bg:#090d12" in _CSS
            assert "max-width:1360px" in _CSS
            assert "@keyframes pulse" in _CSS
            assert "@keyframes update-flash" in _CSS
            assert "prefers-reduced-motion: reduce" in _CSS
            assert "radial-gradient" in _CSS and "linear-gradient" in _CSS
            assert "26px 26px" in _CSS, "点阵网格"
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
            # 最近失败: count + newest line + link, no error list.
            failures_block = data_html.split('<section class="panel" id="failures">', 1)[1] \
                .split("</section>", 1)[0]
            assert '<div class="v">4</div>' in failures_block, failures_block
            assert "第一行错误" not in failures_block, failures_block
            assert "失败" in failures_block and "最近：" in failures_block
            assert 'href="/events?st=failed"' in failures_block, failures_block
            assert "white-space:nowrap" in _CSS and "text-overflow:ellipsis" in _CSS
            assert "-webkit-line-clamp:2" in _CSS
            assert "font-size:11.5px" not in _CSS and "font-size:10px" not in _CSS
            assert 'class="panel key"' not in data_html, "旧侧栏浅底卡片已挪进 KPI"
            assert not re.search(r"<time[^>]*>\s*<b>", data_html), \
                "进度行不该再拼绝对时间"
            assert not re.search(r"<b>\d{2}-\d{2} \d{2}:\d{2}</b>", data_html)
            assert re.search(r'<time class="when"[^>]*data-rel[^>]*>[^<]+</time>',
                             data_html), "进度行时间应只显示相对时间"
            # 徽章按深色底重新配色：.pr（琥珀）与 .merged（灰蓝）不共用一套。
            assert ".badge.pr{color:var(--amber)" in _CSS
            assert "background:rgba(227,179,65,.12)" in _CSS
            assert ".badge.merged{color:#8fa3b8" in _CSS
            assert "background:rgba(143,163,184,.12)" in _CSS
            assert re.search(r'data-beat="[^"]+">[^<]*秒<', data_html), data_html
            assert re.search(r'data-ok-age="[^"]+">[^<]*秒前<', data_html), data_html
            for js_unit in ('" 秒"', '" 分钟"', '" 小时"', '" 秒前"',
                            '" 分钟前"', '" 小时前"'):
                assert js_unit in data_html, (js_unit, data_html)

            progress_block = data_html.split('<section class="panel" id="progress">', 1)[1] \
                .split("</section>", 1)[0]
            assert data_html.count('class="row progress-row"') == 5, \
                data_html.count('class="row progress-row"')
            assert progress_block.count('<a class="row progress-row" href="/event?id=') == 5, \
                progress_block
            # Standalone approvals have no event_id, so no /event links in
            # the decision panel; the progress rows carry the event links.

            # #236: progress header links to all events.
            assert 'class="panel-more" href="/events"' in progress_block, progress_block
            assert "查看全部 34 条 →" in progress_block, progress_block

            # #244: heatmap is a single-month calendar (7 rows x month weeks).
            heat_today = date(2026, 12, 27)
            heat_page = render_page(data, today=heat_today)
            heat_block = heat_page.split('<section class="panel" id="heatmap">', 1)[1] \
                .split("</section>", 1)[0]
            assert "<h2>每日 PR · 2026-12</h2>" in heat_block, heat_block
            heat_grid = heat_block.split('<div class="heat-grid">', 1)[1] \
                .split("</div>", 1)[0]
            # Dec 2026: 1st is Tue, 31st is Thu -> 5 week columns = 35 cells.
            assert heat_grid.count('class="heat-cell ') == 35, \
                heat_grid.count('class="heat-cell ')
            assert heat_block.count('class="heat-cell ') > 28
            assert heat_grid.count("title=") == 35, "每格都该有 title"
            assert heat_grid.count('title="2026-12-') == 31, heat_grid
            assert heat_grid.count('class="heat-cell blank"') == 4, heat_grid
            assert heat_grid.count('class="heat-cell lv0 future"') == 4, heat_grid
            assert "少" in heat_block and "多" in heat_block
            assert "本月 " in heat_block and "最高 1 天" in heat_block
            assert 'href="/?m=2026-11"' in heat_block, heat_block
            assert 'class="heat-nav disabled"' in heat_block, heat_block
            assert 'href="/?m=2027-01"' not in heat_block, heat_block
            assert ".heat-cell.lv0{background:#1b2532}" in _CSS
            assert ".heat-cell.lv4{background:#4fd1c5}" in _CSS
            assert "grid-template-rows:repeat(7,14px)" in _CSS
            assert "grid-auto-columns:14px" in _CSS
            assert "gap:4px" in _CSS
            assert "border-radius:3px" in _CSS
            assert ".heat-cell.future{background:transparent;border:1px dashed" in _CSS
            assert ".heat-cell[title]:not([title=\"\"]):hover" in _CSS
            assert ".heat-nav.disabled{" in _CSS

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
                nov_html = _pr_heatmap_html(hro, month=date(2026, 11, 1),
                                            today=date(2026, 12, 27))
            finally:
                hro.close()
            assert ('<span class="heat-cell lv4" '
                    'title="2026-12-27 · 5 个 PR"></span>') in heat_html, heat_html
            assert ('<span class="heat-cell lv3" '
                    'title="2026-12-25 · 3 个 PR"></span>') in heat_html, heat_html
            assert ('<span class="heat-cell lv1" '
                    'title="2026-12-23 · 1 个 PR"></span>') in heat_html, heat_html
            assert ('<span class="heat-cell lv0" '
                    'title="2026-12-22 · 0 个 PR"></span>') in heat_html, heat_html
            assert ('class="heat-cell lv0 future" '
                    'title="2026-12-28 · 0 个 PR"') in heat_html, heat_html
            assert "2026-12-" in heat_html and "2026-11-" not in heat_html
            assert "本月 9 个 PR · 最高 1 天 5 个" in heat_html, heat_html
            assert "本月 0 个 PR · 最高 1 天 0 个" in nov_html, nov_html
            assert "2026-11-01" in nov_html and "2026-12-" not in nov_html

            # #244: ?m=YYYY-MM picks the month; bad/future falls back to now.
            nov_page = render_page(heat_db, "2026-11", today=date(2026, 12, 27))
            nov_block = nov_page.split('<section class="panel" id="heatmap">', 1)[1] \
                .split("</section>", 1)[0]
            assert "<h2>每日 PR · 2026-11</h2>" in nov_block, nov_block
            nov_grid = nov_block.split('<div class="heat-grid">', 1)[1] \
                .split("</div>", 1)[0]
            # Nov 2026: 1st is Sun, 30th is Mon -> 6 week columns = 42 cells.
            assert nov_grid.count('class="heat-cell ') == 42, \
                nov_grid.count('class="heat-cell ')
            assert nov_grid.count('title="2026-11-') == 30, nov_grid
            assert "2026-12-" not in nov_grid
            assert 'href="/?m=2026-10"' in nov_block, nov_block
            assert 'href="/?m=2026-12"' in nov_block, "past month keeps › active"
            assert 'class="heat-nav disabled"' not in nov_block
            for bad in ("2026-13", "abcd", "2027-01", "2026-00", ""):
                fb = render_page(heat_db, bad, today=date(2026, 12, 27))
                assert "<h2>每日 PR · 2026-12</h2>" in fb, (bad, fb)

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

            detail_html = render_event_page(data, e_pr)
            assert detail_html is not None
            for marker in (
                "← 看板", 'href="/"',
                "#10 有 PR 那条", ">已提 PR<",
                'href="https://github.com/cmyyy/wick/pull/4242"',
                ">PR #4242</a>",
                "基本", "判定与审批", "改动", "摘要", "投递", "原文",
                f"#{e_pr}", "来源类型", "GitHub issue", "来源", "cmyyy/wick#10",
                "状态", "已完成", "尝试次数", "创建", "更新",
                "0.12", "2 次调用", "1234 tokens",
                f"#{aid_pr}", "动作", "提 PR", "已批准",
                "判定", "auto · 改动小而可逆",
                "复核", "只读了看板代码",
                "自检", "12/12", "决定于", "执行于",
                "文件", "src/board.py", "README.md", "改动", "+12/-3",
                "提交", "abc123", "PR 标题", "补上只读看板",
                "分支", "wick/issue-10", "链接",
                "第一行摘要", "第二行摘要",
                'class="dump"',
                "已提 PR #4242", "sent",
                "https://github.com/cmyyy/wick/issues/10",
            ):
                assert marker in detail_html, (marker, detail_html)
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
                           "#10 有 PR 那条", "等你合", ">PR 开着<",
                           'href="/prs"', "查看全部 →"):
                assert marker in pr_open_html, (marker, pr_open_html)

            # #236: GET /events filters by badge category and paginates 25/page.
            events_failed = render_events_page(data, "failed", 1)
            assert "<h1>活动</h1>" in events_failed and 'href="/"' in events_failed
            assert events_failed.count('class="row progress-row"') == 4, \
                events_failed.count('class="row progress-row"')
            assert "失败的活" in events_failed
            assert "等待批准的活" not in events_failed
            assert '<a class="on" href="/events?st=failed">失败 4</a>' in events_failed
            assert "等审批" in events_failed and "共 4 条 · 第 1 / 1 页" in events_failed

            events_waiting = render_events_page(data, "waiting", 1)
            assert "等待批准的活" in events_waiting
            assert "失败的活" not in events_waiting
            assert '<a class="on" href="/events?st=waiting">等审批 1</a>' in events_waiting

            events_open = render_events_page(data, "open", 1)
            assert "有 PR 那条" in events_open
            assert '<a class="on" href="/events?st=open">PR 开着 1</a>' in events_open

            events_merged = render_events_page(data, "merged", 1)
            assert "没有符合条件的记录" in events_merged, events_merged
            assert "共 0 条 · 第 1 / 1 页" in events_merged

            events_p1 = render_events_page(data, "all", 1)
            events_p2 = render_events_page(data, "all", 2)
            assert "共 34 条 · 第 1 / 2 页" in events_p1, events_p1
            assert "共 34 条 · 第 2 / 2 页" in events_p2, events_p2
            assert events_p1.count('class="row progress-row"') == 25
            assert events_p2.count('class="row progress-row"') == 9
            assert "bulk-24" in events_p1 and "bulk-24" not in events_p2
            assert "bulk-07" in events_p2 and "bulk-07" not in events_p1
            assert '<a class="on" href="/events?st=all">全部 34</a>' in events_p1
            assert 'href="/events?st=all&page=2"' in events_p1
            assert 'href="/events?st=all&page=1"' in events_p2
            assert 'href="/event?id=' in events_p1
            events_bad = render_events_page(data, "bogus", 0)
            assert "共 34 条 · 第 1 / 2 页" in events_bad, events_bad
            assert "没有符合条件的记录" not in events_p1

            # #240: /events 顶部状态分布条、近 30 天柱图、chips 计数、底部分页。
            for marker in ("状态分布", 'class="ev-status-bar"',
                           'class="ev-status-seg open"',
                           'class="ev-status-seg fail"',
                           'class="ev-status-seg waiting"',
                           'class="ev-status-seg other"',
                           "已合并 0 · PR 开着 1 · 已关闭 0 · 失败 4 · "
                           "待批准 1 · 其他 28",
                           "近 30 天活动", 'class="ev-day"',
                           'class="pager pager-bottom"'):
                assert marker in events_p1, (marker, events_p1)
            assert events_p1.count('class="ev-day"') == 30
            today_local = datetime.now().astimezone().date()
            assert f'title="{today_local:%m-%d} · 30 件"' in events_p1, events_p1
            assert events_p1.count('href="/events?st=all&page=2"') == 2, \
                "顶部分页与底部分页都应保留 st"
            assert events_p2.count('href="/events?st=all&page=1"') == 2
            assert ".ev-status-seg.fail{background:var(--red)}" in _CSS
            assert ".ev-daily{" in _CSS and "height:56px" in _CSS

            # #232: GET /approvals 列出等待中（带 approve 命令）与最近已决.
            approvals_html = render_approvals_page(data)
            for marker in ("<h1>审批</h1>", 'href="/"', "← 看板",
                           "等待中的", "最近的",
                           "近 30 天决定占比", 'class="dec-bar"',
                           'class="dec-seg auto"', 'class="dec-seg human"',
                           'class="dec-seg reject"',
                           "自动 1 · 人批 1 · 驳回 1",
                           f"#{aid_wait} · 提 PR · 等待批准的标题",
                           f"python src/cli.py approve {aid_wait}",
                           "已批", "已拒", "自动",
                           f'href="/event?id={e_pr}"'):
                assert marker in approvals_html, (marker, approvals_html)
            assert "没有等待中的审批" not in approvals_html

            # #232: GET /prs 列出开着（锚 PR url）与最近合并/关闭.
            prs_html = render_prs_page(data)
            for marker in ("<h1>PR</h1>", 'href="/"', "← 看板",
                           "PR 状态更新于", "开着的（待你合）",
                           "最近合并 / 关闭",
                           "PR #4242 · #10 有 PR 那条 · 待你合",
                           'href="https://github.com/cmyyy/wick/pull/4242"',
                           "PR #205 · 已合并", "PR #214 · 已关闭"):
                assert marker in prs_html, (marker, prs_html)
            assert "没有 —— PR 都合了" not in prs_html
            # #234 / #242: GET /spend 4 个数字 tile、每日柱图、窗口 chips、
            # 逐日表格；人民币换算可调。
            spend_html = render_spend_page(data)
            today_spend = datetime.now().astimezone().date()
            for marker in ("<h1>花费</h1>", 'href="/"', "← 看板",
                           "窗口 30 天", "汇总", "今日", "近 7 天",
                           "近 30 天", "累计", "逐日 · 最近 30 天",
                           "每日花费 · 最近 30 天", 'class="spend-chart"',
                           'class="spend-bars"', 'class="spend-axis"',
                           'class="spend-tick"', 'class="spend-table"',
                           "<th>日期</th>", '<th class="num">花费</th>',
                           '<th class="num">调用</th>',
                           '<th class="num">tokens</th>',
                           '<a class="on" href="/spend?days=30">30 天</a>',
                           'href="/spend?days=7"', 'href="/spend?days=90"',
                           f'title="{today_spend:%m-%d} · ¥0.86 · 2 次调用"',
                           'class="spend-bar today"', '1,234',
                           "最贵 10 个事件", "¥0.86", "≈ $0.12",
                           "¥4.46",
                           f'href="/event?id={e_pr}"', "#10 · 有 PR 那条"):
                assert marker in spend_html, (marker, spend_html)
            assert spend_html.count('class="tile t-spend"') == 4, spend_html
            assert spend_html.count('class="spend-day"') == 30, spend_html
            assert "窗口：" not in spend_html, spend_html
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
            assert "窗口 7 天" in spend7 and "逐日 · 最近 7 天" in spend7, spend7
            assert "每日花费 · 最近 7 天" in spend7, spend7
            assert spend7.count('class="spend-day"') == 7, spend7
            assert spend30.count('class="spend-day"') == 30, spend30
            assert spend7.count("<tr><td>") == 1, spend7
            assert spend30.count("<tr><td>") == 2, spend30
            assert '<a class="on" href="/spend?days=7">7 天</a>' in spend7, spend7
            assert '<a class="on" href="/spend?days=30">30 天</a>' in spend30, spend30
            assert day10 not in spend7, spend7
            assert day10 in spend30, spend30
            spend_bad = render_spend_page(spend_days_db, 2)
            assert "窗口 30 天" in spend_bad, spend_bad
            assert "窗口 90 天" in render_spend_page(spend_days_db, 90)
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
            assert "没有 —— PR 都合了" in merged_prs_html, merged_prs_html
            assert "PR #4242 · 已合并" in merged_prs_html, merged_prs_html
            assert "待你合" not in merged_prs_html.split(
                "开着的（待你合）", 1)[1].split("</section>", 1)[0]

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
            assert "· 最近一条" in recovered_html, recovered_html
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
            assert 'data-beat="' in data_html and 'data-ok-age="' in data_html, \
                "心跳/poll 时间缺少可重算的绝对时间属性"
            low = data_html.lower()
            assert "http-equiv=\"refresh\"" not in low, "页面不该再有 meta refresh"
            assert "30 秒" not in data_html, "文案里不该残留「30 秒」"
            assert low.count("<script") == 1 and "</script>" in low, "页面应只有一个内联 SSE script"
            assert "<form" not in low and "<button" not in low, \
                "看板不该有审批按钮"
            assert "radial-gradient" in low and "linear-gradient" in low, \
                "深色主题应有光斑/渐变"

            # In-place SSE update: no full page reload, stable swap roots.
            assert 'id="hdr"' in data_html and 'id="main"' in data_html, data_html
            assert "location.reload" not in data_html, "页面仍会整页 reload"
            assert 'fetch("/"' in data_html, "SSE 收到消息后应 fetch 首页"
            assert "DOMParser" in data_html, "应解析新页面后局部替换"
            assert "空闲" not in data_html and 'class="now' not in data_html, \
                "没有 phase 时不渲染 now 行"
            assert "正在处理：" not in data_html, data_html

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
            assert "模型处理中" in render_page(data)
            worker_mod.set_phase(pconn, e_run, "done")
            done_html = render_page(data)
            assert 'class="now' not in done_html and "正在处理：" not in done_html, \
                done_html
            pconn.execute("DELETE FROM meta WHERE key=?", (worker_mod.PHASE_KEY,))
            pconn.commit()
            pconn.close()
            no_phase_html = render_page(data)
            assert 'class="now' not in no_phase_html and "正在处理：" not in no_phase_html, \
                no_phase_html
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
                # #244: ?m=YYYY-MM switches the heatmap month over HTTP;
                # bad values fall back to the current month.
                _today = date.today()
                _this_label = f"{_today.year:04d}-{_today.month:02d}"
                _prev = _month_shift(date(_today.year, _today.month, 1), -1)
                _prev_label = f"{_prev.year:04d}-{_prev.month:02d}"
                assert f"<h2>每日 PR · {_this_label}</h2>" in body, body
                hc.request("GET", f"/?m={_prev_label}")
                mon_resp = hc.getresponse()
                mon_body = mon_resp.read().decode("utf-8")
                assert mon_resp.status == 200, mon_resp.status
                assert f"<h2>每日 PR · {_prev_label}</h2>" in mon_body, mon_body
                hc.request("GET", "/?m=abc")
                bad_m_resp = hc.getresponse()
                bad_m_body = bad_m_resp.read().decode("utf-8")
                assert bad_m_resp.status == 200, bad_m_resp.status
                assert f"<h2>每日 PR · {_this_label}</h2>" in bad_m_body, bad_m_body
                hc.request("GET", f"/event?id={e_pr}")
                detail_resp = hc.getresponse()
                detail_body = detail_resp.read().decode("utf-8")
                assert detail_resp.status == 200, detail_resp.status
                assert detail_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("#10 有 PR 那条", "判定与审批", "只读了看板代码",
                               "12/12", 'href="https://github.com/cmyyy/wick/pull/4242"',
                               "PR #4242", "第一行摘要", "← 看板"):
                    assert marker in detail_body, (marker, detail_body)
                hc.request("GET", "/approvals")
                approvals_resp = hc.getresponse()
                approvals_body = approvals_resp.read().decode("utf-8")
                assert approvals_resp.status == 200, approvals_resp.status
                assert approvals_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("审批", "等待中的", "最近的", "← 看板",
                               f"#{aid_wait} · 提 PR · 等待批准的标题",
                               f"python src/cli.py approve {aid_wait}"):
                    assert marker in approvals_body, (marker, approvals_body)
                hc.request("GET", "/prs")
                prs_resp = hc.getresponse()
                prs_body = prs_resp.read().decode("utf-8")
                assert prs_resp.status == 200, prs_resp.status
                assert prs_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("PR", "开着的（待你合）", "最近合并 / 关闭",
                               "← 看板"):
                    assert marker in prs_body, (marker, prs_body)
                hc.request("GET", "/spend")
                spend_resp = hc.getresponse()
                spend_body = spend_resp.read().decode("utf-8")
                assert spend_resp.status == 200, spend_resp.status
                assert spend_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("花费", "汇总", "逐日", "最贵 10 个事件",
                               "¥", "← 看板", 'class="spend-chart"',
                               'class="spend-table"'):
                    assert marker in spend_body, (marker, spend_body)
                assert spend_body.count('class="spend-day"') == 30, spend_body
                hc.request("GET", "/spend?days=7")
                days_resp = hc.getresponse()
                days_body = days_resp.read().decode("utf-8")
                assert days_resp.status == 200 and "窗口 7 天" in days_body, days_body
                assert days_body.count('class="spend-day"') == 7, days_body
                hc.request("GET", "/spend?days=2")
                bad_days_resp = hc.getresponse()
                bad_days_body = bad_days_resp.read().decode("utf-8")
                assert bad_days_resp.status == 200 and "窗口 30 天" in bad_days_body, \
                    bad_days_body
                hc.request("GET", "/spend?days=abc")
                bad_days_resp2 = hc.getresponse()
                bad_days_body2 = bad_days_resp2.read().decode("utf-8")
                assert bad_days_resp2.status == 200 and "窗口 30 天" in bad_days_body2, \
                    bad_days_body2
                hc.request("GET", "/events?st=failed")
                ev_resp = hc.getresponse()
                ev_body = ev_resp.read().decode("utf-8")
                assert ev_resp.status == 200, ev_resp.status
                assert ev_resp.getheader("Content-Type", "").startswith("text/html")
                for marker in ("<h1>活动</h1>", "← 看板", "失败的活",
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

            # Settling the last waiting approval turns the KPI tile green again.
            conn = dbmod.connect(data)
            dbmod.decide_approval(conn, aid_wait, True)
            conn.close()
            settled_html = render_page(data)
            approve_block = settled_html.split('id="approve"', 1)[1].split(
                "</div>\n</section>", 1)[0]
            assert '<div class="tile t-approve" id="approve">' in settled_html, settled_html
            assert 'class="v waiting"' not in settled_html
            assert '<div class="v">0</div>' in approve_block, approve_block
            assert "没有等待中的审批" in approve_block, approve_block
            assert "最近放行：" in approve_block, approve_block
            # Auto-approved grants count as 已批 in the raw tally but not as a
            # human decision, which lives in the 验收目标 KPI tile.
            assert "已批 7 · 已拒 1" in settled_html, settled_html
            assert "30 天目标 ≤ 10 次" in settled_html, settled_html
            events_empty = render_events_page(data, "waiting", 1)
            assert "没有符合条件的记录" in events_empty, events_empty
            assert "共 0 条 · 第 1 / 1 页" in events_empty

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

    print("board.py selftest OK: 深色 KPI 四宫格（验收目标+环形图、花费+面积图、"
          "待批准、待合 PR）/ 每日 PR 单月热力图（7 行 × 周列、‹ › 切月）/ 最近活动 5 条与 self_alarm 过滤 / "
          "/events 筛选分页、状态分布条、近 30 天柱图、chips 计数、底部分页 / "
          "侧栏决定堆叠条、失败计数+入口、告警已恢复 / /approvals 决定占比条 / "
          "/spend 人民币汇总、逐日、最贵事件 / "
          "只绑 127.0.0.1 / 只读不写库 / SSE 改库推送 data: reload + 更新闪烁 / "
          "prefers-reduced-motion")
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
