"""D8 panel: wick's own local page — the database's facts, in a browser.

    python src/server.py --port 9119      # 然后开 http://127.0.0.1:9119
    python src/server.py --selftest

stdlib only (`http.server` + `sqlite3` + `json`); no framework, no build step.
Why not a Hermes plugin: issue #5 — both plugin routes died on Hermes-internal
discovery/auth/version differences, none of which wick controls.

Six GETs (the page itself + five data blocks) and two POSTs (approve/reject).
A POST is accepted only from the panel page itself: it must carry
``X-Wick-Panel: 1`` (a non-simple header, so a cross-site page owes a preflight
this server never answers), say ``Sec-Fetch-Site: same-origin|none``, and
arrive with the Host we bound — see ``Handler._post_refusal``. Reads use a
``mode=ro`` connection, so opening the panel never creates a database, and a
missing table degrades to ``null`` ("cannot read") instead of an error page.
Approving only writes ``approvals.status``/``decided_at`` via
``db.decide_approval``, except for a "发现可做" proposal: that one is turned
into a queued ``discovered`` event (the decision IS the work order). The one
path that acts on a PR approval is ``worker.process_approvals`` (DECISIONS #7).
This module never imports actions.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).parent))
import cli  # noqa: E402
import db  # noqa: E402
import discover  # noqa: E402
import worker  # noqa: E402

PANEL = Path(__file__).with_name("panel.html")
DEFAULT_PORT = 9119
LIMIT_DEFAULT = 20
LIMIT_MAX = 200
BODY_SUMMARY_CHARS = 120
STALE_KEY = "stats:stale_requeued"
EVENT_STATUSES = ("pending", "running", "done", "failed")
DELIVERY_STATUSES = ("queued", "sent", "throttled", "failed")
# 「库里实际存在的来源类型」是动态的，但空表时也要认出本仓库自己的写法。
KNOWN_SOURCES = ("manual", "github_issue", "followup", "feishu", "github")
KNOWN_CHANNELS = ("feishu",)


def _ro(db_path) -> sqlite3.Connection:
    """Read-only connection. Refuses a missing file instead of creating one."""
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(db_path, sql, params: tuple = ()) -> list[dict]:
    conn = _ro(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _param(query: dict, name: str):
    values = query.get(name)
    return values[0] if values else None


def _limit(query: dict) -> int:
    raw = _param(query, "limit")
    if raw is None:
        return LIMIT_DEFAULT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return LIMIT_DEFAULT
    return max(1, min(value, LIMIT_MAX))


def _offset(query: dict) -> int:
    raw = _param(query, "offset")
    if raw is None:
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return max(0, value)


def _choice(query: dict, name: str, allowed: tuple[str, ...]):
    """A whitelisted query value; anything else is treated as not supplied."""
    raw = _param(query, name)
    return raw if raw in allowed else None


def _page(items: list[dict], total: int, limit: int, offset: int) -> dict:
    return {"items": items, "total": int(total), "limit": limit, "offset": offset}


# ------------------------------------------------------------------- 读四块
# Each reader folds its own failure into None ("cannot read"), so the page can
# tell "the queue is empty" ([]) apart from "the database is unreachable"
# (null). health() folds the same way, into {}.

def list_events(db_path, limit: int = LIMIT_DEFAULT, offset: int = 0,
                status: str | None = None, source: str | None = None) -> dict | None:
    """One page of events plus the filtered total.

    ``total`` counts rows after the same status/source filters as the page, so
    the pager never promises rows that the filter excluded. Unknown status and
    source values are dropped before they reach SQL: a bad query string reads
    as 「no such filter」, not as an empty table.
    """
    try:
        conn = _ro(db_path)
        try:
            known = {r[0] for r in conn.execute("SELECT DISTINCT source_type FROM events")}
            where, params = [], []
            if status in EVENT_STATUSES:
                where.append("status=?")
                params.append(status)
            if source and source in (known | set(KNOWN_SOURCES)):
                where.append("source_type=?")
                params.append(source)
            clause = (" WHERE " + " AND ".join(where)) if where else ""
            total = conn.execute("SELECT COUNT(*) FROM events" + clause,
                                 tuple(params)).fetchone()[0]
            rows = [dict(r) for r in conn.execute(
                "SELECT id, source_type, source_id, payload, status, attempts, due_at, "
                "created_at, updated_at, error, cost_usd FROM events" + clause +
                " ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()]
        finally:
            conn.close()
    except Exception:
        return None
    for row in rows:
        # #93：时间字段统一在这里换成带本地偏移的 ISO，页面不再拿到裸 UTC。
        row["created_at"] = _local(row.get("created_at"))
        row["updated_at"] = _local(row.get("updated_at"))
        try:
            row["payload"] = json.loads(row["payload"] or "{}")
        except (TypeError, ValueError):
            row["payload"] = {}
        row["created_label"] = _rel_label(row.get("created_at"))
        # 「最近一次任务 6 分钟前完成」用的是完成时间，不是入队时间；相对时间
        # 照旧在服务端算（#92），页面不拿自己的时钟算第二遍。
        row["updated_label"] = _rel_label(row.get("updated_at"))
        # 耗时 = 这次任务实际占用队列的墙钟时间；attempts 只说明重试了几次，
        # 39 条事件里 38 条都是 1，没有区分度（#103）。
        row["duration_label"] = _dur_label(row.get("created_at"), row.get("updated_at"))
        row["cost_label"] = _cost_label(row.get("cost_usd"))
    return _page(rows, total, limit, offset)


def list_approvals(db_path) -> list[dict] | None:
    try:
        rows = _rows(
            db_path,
            "SELECT id, event_id, action, detail, status, created_at FROM approvals "
            "WHERE status='waiting' AND executed_at IS NULL ORDER BY id DESC",
        )
    except Exception:
        return None
    for row in rows:
        row["created_at"] = _local(row.get("created_at"))
        try:
            row["detail"] = json.loads(row["detail"] or "{}")
        except (TypeError, ValueError):
            row["detail"] = {}
        row["created_label"] = _rel_label(row.get("created_at"))
    return rows


def list_deliveries(db_path, limit: int = LIMIT_DEFAULT, offset: int = 0,
                    status: str | None = None,
                    channel: str | None = None) -> dict | None:
    """One page of deliveries plus the filtered total (same contract as events)."""
    try:
        conn = _ro(db_path)
        try:
            known = {r[0] for r in conn.execute("SELECT DISTINCT channel FROM deliveries")}
            where, params = [], []
            if status in DELIVERY_STATUSES:
                where.append("status=?")
                params.append(status)
            if channel and channel in (known | set(KNOWN_CHANNELS)):
                where.append("channel=?")
                params.append(channel)
            clause = (" WHERE " + " AND ".join(where)) if where else ""
            total = conn.execute("SELECT COUNT(*) FROM deliveries" + clause,
                                 tuple(params)).fetchone()[0]
            rows = [dict(r) for r in conn.execute(
                "SELECT id, event_id, channel, status, attempts, body, created_at, sent_at "
                "FROM deliveries" + clause + " ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, limit, offset),
            ).fetchall()]
        finally:
            conn.close()
    except Exception:
        return None
    for row in rows:
        row["created_at"] = _local(row.get("created_at"))
        row["sent_at"] = _local(row.get("sent_at"))
    grouped = group_deliveries(rows)
    for row in grouped:
        row["created_label"] = _rel_label(row.get("created_at"))
    return _page(grouped, total, limit, offset)


def _local(ts: str | None) -> str | None:
    """Stored UTC stamp -> local ISO with offset, converted once here (#93).

    The API used to hand the browser the raw UTC text, so every absolute time
    was eight hours off in Beijing. Conversion belongs on the server, where the
    panel's own process already knows the operator's timezone. None (a NULL
    column) passes through; unparseable input is returned unchanged so one bad
    row cannot blank or crash the whole page.
    """
    if ts is None:
        return None
    try:
        return (datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                .astimezone().isoformat(timespec="seconds"))
    except (TypeError, ValueError):
        return ts


def _rel_label(value: str | None, now: datetime | None = None) -> str:
    """Human age for a stored UTC stamp, computed once on the server (#92).

    The page must not do this arithmetic itself: its clock/timezone is a second
    opinion that drifts from the one this process already applies. Under a
    minute is 「刚刚」, under a day is minutes/hours, beyond that an absolute
    local date (through _local, #93 — the fallback used to leak UTC).
    """
    if not value:
        return "—"
    text = str(value)
    try:
        ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text.replace("T", " ")[:19]
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    delta = (now - ts).total_seconds()
    if 0 <= delta < 60:
        return "刚刚"
    if 60 <= delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    if 3600 <= delta < 86400:
        return f"{int(delta // 3600)} 小时前"
    local = _local(text) or text
    return local.replace("T", " ")[:16]


def _dur_label(created: str | None, updated: str | None) -> str:
    """Wall-clock seconds between enqueue and last update, in 「10 分 24 秒」 form.

    Both stamps are stored in db.now()'s layout, so no clock is involved: the
    page shows how long the event actually took, not how long ago it was.
    """
    try:
        start = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(updated).replace("Z", "+00:00"))
        secs = int((end - start).total_seconds())
    except (TypeError, ValueError):
        return "—"
    if secs < 0:
        return "—"
    if secs < 60:
        return f"{secs} 秒"
    mins, secs = divmod(secs, 60)
    if mins < 60:
        return f"{mins} 分 {secs} 秒" if secs else f"{mins} 分"
    hours, mins = divmod(mins, 60)
    return f"{hours} 小时 {mins} 分" if mins else f"{hours} 小时"


def _cost_label(value) -> str:
    """Per-event spend, or 「—」 when the run was never priced (#51).

    NULL is 「没有定价」, not 「花了 0」: rendering it as $0.00 would invent a
    number the ledger does not have.
    """
    if value is None:
        return "—"
    try:
        return f"${float(value):.2f}"
    except (TypeError, ValueError):
        return "—"


def group_deliveries(rows: list[dict]) -> list[dict]:
    """Collapse repeated (event_id, status) deliveries into one row (#92).

    The table is one page, and one throttled event can occupy a dozen of its
    rows with the same sentence. Grouping is deliberately dumb -- the key is
    exactly (event_id, status), no body similarity -- and rows without an
    event_id are never merged because there is nothing honest to group them by.
    The newest row of a group (rows arrive id DESC) is kept whole, body
    included, so the page can expand it.
    """
    groups: dict[tuple, dict] = {}
    out: list[dict] = []
    for row in rows:
        event_id = row.get("event_id")
        key = (event_id, row.get("status")) if event_id is not None else None
        item = groups.get(key) if key is not None else None
        if item is not None:
            item["count"] += 1
            item["ids"].append(row.get("id"))
            continue
        item = dict(row)
        item["count"] = 1
        item["merged"] = False
        item["event_ids"] = [event_id] if event_id is not None else []
        item["ids"] = [row.get("id")]
        if key is not None:
            groups[key] = item
        out.append(item)
    for item in out:
        if item["count"] > 1:
            item["merged"] = True
            item["note"] = (f"事件 #{item['event_id']} · {item['count']} 条"
                            f"（最近一条 #{item['ids'][0]}）")
        else:
            item["body"] = (item.get("body") or "")[:BODY_SUMMARY_CHARS]
    return out


def facets(db_path) -> dict | None:
    """Real value counts for the filter dropdowns (#101).

    Every key is ``value -> row count`` from the same tables the lists read, so
    the page never invents a filter value the database has no rows for. An
    unreadable database folds to None like the other readers.
    """
    try:
        conn = _ro(db_path)
        try:
            def counts(table: str, column: str) -> dict[str, int]:
                return {str(row[0]): int(row[1]) for row in conn.execute(
                    f"SELECT {column}, COUNT(*) FROM {table} "
                    f"WHERE {column} IS NOT NULL GROUP BY {column} ORDER BY {column}"
                )}
            return {
                "event_status": counts("events", "status"),
                "event_source": counts("events", "source_type"),
                "delivery_status": counts("deliveries", "status"),
                "delivery_channel": counts("deliveries", "channel"),
            }
        finally:
            conn.close()
    except Exception:
        return None


def _phase(conn) -> dict | None:
    """The running event's current phase, or None when there is nothing to say (#82).

    read_phase() covers "never written" and "unreadable". Its meta row is not
    cleared when a run ends, so the events lookup is what makes an idle worker
    silent instead of showing yesterday's phase forever. Thresholds come from
    worker.phase_timeout(), never a local copy.
    """
    phase = worker.read_phase(conn)
    if phase is None:
        return None
    row = conn.execute("SELECT status FROM events WHERE id=?",
                       (phase["event_id"],)).fetchone()
    if row is None or row["status"] != "running":
        return None
    age = max(0.0, (datetime.now(timezone.utc) - phase["since"]).total_seconds())
    limit = worker.phase_timeout(phase["phase"])
    return {
        "event_id": phase["event_id"],
        "phase": phase["phase"],
        "age_seconds": round(age, 1),
        "age": cli._fmt_beat_age(age),
        "limit_seconds": limit,
        "stalled": age > limit,
    }


def _spend(conn) -> dict:
    """Today and the last seven days, four states included (#82).

    The amount text comes from cli._fmt_spend(), the one place that knows
    "never ran" (0), "ran unpriced" ($?), "fully priced" ($x.xx) and "partly
    priced" ($x.xx+) apart. server.py formats none of that itself.

    limit/limit_label/over_label (#99) feed the hero's spend bar. worker.
    budget_state() stays the only place that does the spend-vs-cap arithmetic;
    the cap text is cli._fmt_cap's, and the overrun amount goes back through
    cli._fmt_spend so the page never builds a "$x.xx" itself. A cap that cannot
    be parsed leaves limit None -- the bar is hidden rather than drawn wrong.
    """
    today = db.spend_since(conn, db.day_cutoff())
    week_cutoff = ((datetime.now(timezone.utc) - timedelta(days=7))
                   .isoformat(timespec="seconds"))
    week = db.spend_since(conn, week_cutoff)
    try:
        cap = worker.budget_state(conn)
    except worker.BudgetConfigError:
        cap = None
    over_label = None
    if cap and cap["budget"] and cap["spent"] > cap["budget"]:
        over_label = cli._fmt_spend({"runs": 1, "priced": 1,
                                     "cost": cap["spent"] - cap["budget"]})
    return {
        "today": cli._fmt_spend(today),
        "week": cli._fmt_spend(week),
        "cost": round(float(today["cost"] or 0), 6),
        "calls": int(today["calls"] or 0),
        "tokens": int(today["tokens"] or 0),
        "tokens_text": cli._fmt_tokens(today["tokens"]),
        "limit": round(cap["budget"], 2) if cap else None,
        "limit_label": (cli._fmt_cap(cap["amount"], cap["currency"])
                        if cap else None),
        "over_label": over_label,
    }


def _budget(conn) -> dict | None:
    """The daily cap only once it is actually halted (#82).

    An always-green budget row is noise, so the panel gets nothing until the
    cap is reached (or the configured currency cannot be parsed). The cap keeps
    the operator's original currency (cli._fmt_cap), with the dollar
    translation only as an aside.
    """
    try:
        state = worker.budget_state(conn)
    except worker.BudgetConfigError as exc:
        return {"halted": False, "error": str(exc)}
    if not state["halted"]:
        return None
    return {
        "halted": True,
        "currency": state["currency"],
        "amount": state["amount"],
        "cap": cli._fmt_cap(state["amount"], state["currency"]),
        "approx_usd": (cli._fmt_approx_usd(state["budget"])
                       if state["currency"] != "USD" else None),
        "spent": round(state["spent"], 2),
        "over": round(state["spent"] - state["budget"], 2),
    }


def health(db_path) -> dict:
    """Health numbers, computed from the tables (no cached counters).

    duplicate_rate = events with >1 status='sent' delivery ÷ events that were
    notified at all. attempts > 1 is crash-recovery retry — the normal case —
    and is deliberately not the numerator. stale_requeued is None when
    meta['stats:stale_requeued'] has no writer yet (issue #20), so the page can
    say 「未接入」 instead of showing a fake 0.

    phase/spend/budget (#82) are the three observability readouts that used to
    live only in `cli.py status`. phase and budget are None when there is
    nothing worth showing (idle worker / cap not reached); spend is always a
    four-state amount, and since #99 also carries limit/limit_label/over_label
    so the hero can draw the spend bar without recomputing the cap.
    """
    try:
        conn = _ro(db_path)
    except Exception:
        return {}
    try:
        # 「今日」是本地零点起的今天（db.day_cutoff 的既有口径），不是 UTC 日期。
        today_cutoff = db.day_cutoff()
        row = conn.execute(
            "SELECT "
            "(SELECT COUNT(*) FROM events) AS events_total, "
            "(SELECT COUNT(*) FROM events WHERE status='failed') AS events_failed, "
            "(SELECT updated_at FROM events WHERE status='done' "
            " ORDER BY updated_at DESC, id DESC LIMIT 1) AS last_done_at, "
            "(SELECT COUNT(*) FROM (SELECT event_id FROM deliveries "
            "  WHERE status='sent' AND event_id IS NOT NULL "
            "  GROUP BY event_id HAVING COUNT(*) > 1)) AS duplicate_events, "
            "(SELECT COUNT(DISTINCT event_id) FROM deliveries "
            "  WHERE status='sent' AND event_id IS NOT NULL) AS events_with_sent_delivery, "
            "(SELECT COUNT(*) FROM deliveries WHERE created_at >= ?) AS deliveries_today",
            (today_cutoff,),
        ).fetchone()
        stale_raw = db.get_meta(conn, STALE_KEY)
        phase = _phase(conn)
        spend = _spend(conn)
        budget = _budget(conn)
    except Exception:
        return {}
    finally:
        conn.close()
    sent = int(row["events_with_sent_delivery"] or 0)
    dup = int(row["duplicate_events"] or 0)
    try:
        stale = int(stale_raw) if stale_raw is not None else None
    except (TypeError, ValueError):
        stale = None
    return {
        "events_total": int(row["events_total"] or 0),
        "events_failed": int(row["events_failed"] or 0),
        # Hero's 「最近一次任务 … 完成」 must not be limited to the current page.
        "last_done_label": _rel_label(row["last_done_at"]) if row["last_done_at"] else None,
        "duplicate_events": dup,
        "events_with_sent_delivery": sent,
        "duplicate_rate": round(dup / sent, 4) if sent else 0,
        "stale_requeued": stale,
        "deliveries_today": int(row["deliveries_today"] or 0),
        "phase": phase,
        "spend": spend,
        "budget": budget,
    }


# ---------------------------------------------------------------- 两个 POST

def decide(db_path, approval_id: int, approved: bool) -> dict:
    """Flip one waiting approval.

    A PR approval only records the decision; worker.process_approvals acts on
    it. A "发现可做" proposal is the exception: approving it turns the detail
    into a queued ``discovered`` event here, because that event is what the
    worker claims. Enqueue failure does not undo the decision -- process_approvals
    retries the same conversion and the dedupe key keeps it to one event.

    Own connection instead of db.connect(): that one mkdirs, runs the schema
    script and flips journal_mode=WAL, so approving against an empty file would
    fabricate four tables. This touches exactly one row and nothing else.
    """
    path = Path(db_path)
    if not path.exists():
        return {"updated": 0, "id": approval_id}
    conn = sqlite3.connect(str(path), timeout=30)
    # db.enqueue (the 发现可做 conversion below) reads its duplicate row by
    # column name; sqlite3's default factory would hand it a tuple.
    conn.row_factory = sqlite3.Row
    try:
        try:
            row = conn.execute("SELECT action, detail FROM approvals WHERE id=?",
                               (approval_id,)).fetchone()
            db.decide_approval(conn, approval_id, approved)  # raises when not waiting
        except Exception:
            return {"updated": 0, "id": approval_id}
        result: dict[str, Any] = {"updated": 1, "id": approval_id}
        if approved and row is not None and row["action"] == discover.ACTION:
            try:
                event_id, created = discover.enqueue_approved(
                    conn, json.loads(row["detail"] or "{}"))
            except Exception as exc:
                event_id, created = None, False
                result["event_error"] = str(exc)
            if event_id is not None:
                result["event_id"] = event_id
                result["event_created"] = created
        return result
    finally:
        conn.close()


# ------------------------------------------------------------------- HTTP

class PanelServer(ThreadingHTTPServer):
    """ThreadingHTTPServer plus the two facts a handler reads per request."""

    daemon_threads = True
    db_path: Path
    quiet: bool = False


class Handler(BaseHTTPRequestHandler):
    server_version = "wick-panel"
    protocol_version = "HTTP/1.1"

    def _panel(self) -> PanelServer:
        return cast(PanelServer, self.server)

    def log_message(self, format, *args):  # noqa: A002 — the base class's parameter name
        if not self._panel().quiet:
            sys.stderr.write("  " + (format % args) + "\n")

    def _send(self, body: bytes, content_type: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(body, "application/json; charset=utf-8", status)

    def _drain_body(self) -> None:
        """Read and discard the body: HTTP/1.1 keep-alive desyncs on leftover bytes."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length > 0:
            self.rfile.read(length)

    def _host_ok(self) -> bool:
        """Host must be exactly what we bound — a rebinding name cannot read or write."""
        host, port = self._panel().server_address[:2]
        return self.headers.get("Host") == f"{host}:{port}"

    def _post_refusal(self) -> str | None:
        """Why this POST is not from the panel page itself, or None when it is.

        Three independent layers, because the approval POST is the system's only
        human gate (worker commits/pushes the next tick) and browsers differ:
        - X-Wick-Panel is not a CORS-simple header, so a cross-site page must
          send a preflight first, and this server never answers OPTIONS;
        - Sec-Fetch-Site is the browser's own answer to "where did this come
          from" — absent means it is not a browser we trust (curl, an old
          browser), so it is refused too;
        - Host stops DNS rebinding: a name that resolves to 127.0.0.1 still
          carries its own Host.
        """
        if not self._host_ok():
            return "bad Host"
        if self.headers.get("X-Wick-Panel") != "1":
            return "missing X-Wick-Panel"
        if self.headers.get("Sec-Fetch-Site") not in ("same-origin", "none"):
            return "cross-site POST refused"
        return None

    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler's spelling
        if not self._host_ok():
            self._send_json({"error": "bad Host"}, 403)
            return
        url = urlparse(self.path)
        if url.path in ("/", "/index.html", "/panel.html"):
            try:
                self._send(PANEL.read_bytes(), "text/html; charset=utf-8")
            except OSError:
                self._send(b"panel.html missing", "text/plain; charset=utf-8", 500)
            return
        db_path = self._panel().db_path
        query = parse_qs(url.query)
        limit = _limit(query)
        offset = _offset(query)
        route = {
            "/events": lambda: list_events(
                db_path, limit, offset,
                _choice(query, "status", EVENT_STATUSES),
                _param(query, "source")),
            "/approvals": lambda: list_approvals(db_path),
            "/deliveries": lambda: list_deliveries(
                db_path, limit, offset,
                _choice(query, "status", DELIVERY_STATUSES),
                _param(query, "channel")),
            "/stats": lambda: health(db_path),
            "/facets": lambda: facets(db_path),
        }.get(url.path)
        if route is None:
            self._send_json({"error": "not found"}, 404)
            return
        self._send_json(route())

    def do_POST(self):  # noqa: N802
        self._drain_body()  # before any early return, or the next request on this socket misparses
        refusal = self._post_refusal()
        if refusal is not None:
            self._send_json({"error": refusal, "updated": 0}, 403)
            return
        parts = urlparse(self.path).path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "approvals" and parts[2] in ("approve", "reject"):
            try:
                approval_id = int(parts[1])
            except ValueError:
                self._send_json({"updated": 0, "error": "bad id"}, 400)
                return
            self._send_json(decide(self._panel().db_path, approval_id, parts[2] == "approve"))
            return
        self._send_json({"error": "not found"}, 404)


def make_server(port: int, db_path=None, quiet: bool = False) -> PanelServer:
    """Bind the panel on 127.0.0.1. port=0 lets the OS pick one (selftest)."""
    server = PanelServer(("127.0.0.1", port), Handler)
    server.db_path = Path(db_path or db.DEFAULT_DB)
    server.quiet = quiet
    return server


def serve(port: int = DEFAULT_PORT, db_path=None) -> int:
    server = make_server(port, db_path)
    host, bound = server.server_address[:2]
    print(f"wick 面板: http://{host}:{bound}   库: {server.db_path}", flush=True)
    print("Ctrl+C 退出", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# ---------------------------------------------------------------- selftest

def _selftest() -> int:
    """Start the server on a temp db and port 0, hit it for real, shut it down."""
    import http.client
    import tempfile
    import threading
    import urllib.error
    import urllib.request

    # budget_state reads the environment on every call; pin it so a developer's
    # real cap cannot make the panel's "no budget line" assertion flaky.
    original_budget_env = os.environ.get("WICK_DAILY_BUDGET")
    os.environ["WICK_DAILY_BUDGET"] = "1000"

    def get(base: str, path: str) -> Any:
        with urllib.request.urlopen(base + path, timeout=10) as resp:
            assert resp.status == 200, (path, resp.status)
            ctype = resp.headers["Content-Type"]
            raw = resp.read().decode("utf-8")
        return raw if "text/html" in ctype else json.loads(raw)

    # The panel page's own request shape: the non-simple header plus the browser's
    # same-origin marker. Anything less is refused (see Handler._post_refusal).
    PANEL_HEADERS = {"X-Wick-Panel": "1", "Sec-Fetch-Site": "same-origin"}

    def raw(port: int, path: str, method: str = "POST", headers=None, body: bytes = b""):
        """One request with full header control; returns (status, json|None)."""
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            text = resp.read().decode("utf-8")
            return resp.status, (json.loads(text) if text else None)
        finally:
            conn.close()

    def post(base: str, path: str):
        status, payload = raw(int(base.rsplit(":", 1)[1]), path, headers=PANEL_HEADERS)
        assert status == 200, (path, status, payload)
        return payload

    def approval_state(db_file: Path, approval_id: int) -> tuple:
        conn = sqlite3.connect(str(db_file))
        try:
            row = conn.execute("SELECT status, executed_at FROM approvals WHERE id=?",
                               (approval_id,)).fetchone()
        finally:
            conn.close()
        return row

    # ignore_cleanup_errors: Windows may still hold the sqlite WAL/SHM briefly.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        path = Path(td) / "wick.db"
        conn = db.connect(path)
        ev_ok, _ = db.enqueue(conn, "github_issue", "cmyyy/wick#5", {"title": "面板"})
        ev_dup, _ = db.enqueue(conn, "github_issue", "cmyyy/wick#6", {"title": "重复通知"})
        assert ev_ok is not None and ev_dup is not None
        db.add_delivery(conn, ev_ok, "一件事，通知一次")
        conn.execute("UPDATE deliveries SET status='sent', sent_at=? WHERE event_id=?",
                     ("2026-12-02T16:17:16+00:00", ev_ok))
        db.add_delivery(conn, ev_dup, "第一次")
        db.add_delivery(conn, ev_dup, "第二次")
        conn.execute("UPDATE deliveries SET status='sent' WHERE event_id=?", (ev_dup,))
        conn.commit()
        # request_approval fences on a running event, so claim it first (as cli.py does).
        claimed = db.claim_next(conn, "panel-selftest")
        assert claimed is not None and claimed["id"] == ev_ok
        aid = db.request_approval(
            conn, ev_ok, "pr_open",
            {"repo": "cmyyy/wick", "branch": "feat/5-panel", "title": "面板"},
            worker_id="panel-selftest", attempts=claimed["attempts"],
        )
        assert aid is not None
        fu_id, fu_created = db.schedule_followup(conn, "2099-01-01T09:00:00+00:00", "复查面板")
        assert fu_id is not None and fu_created, (fu_id, fu_created)
        conn.close()

        server = make_server(0, path, quiet=True)
        port = server.server_address[1]
        assert port != 0, "端口 0 应该由 OS 分配出真端口"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # 六个 GET
            html = get(base, "/")
            # #99：hero 回答「现在正常吗 / 有没有事要我批」，流水和投递默认折叠。
            for marker in ('class="hero"', 'id="dot"', 'id="badge"', 'id="verdict"',
                           'id="sub"', 'id="stats"', "最近事件", "待批准", "投递记录"):
                assert marker in html, f"页面缺「{marker}」"
            # 空态判字段、假死回收说「未接入」——两次踩过的坑就守在这两行文本上。
            assert "events_total == null" in html, "空态要判字段，不能判 {} 真假"
            assert "未接入" in html, "假死回收没有写者，要显示「未接入」"
            # 批准按钮必须带那个非简单头，否则会被自己的 403 挡掉
            assert '"X-Wick-Panel": "1"' in html, "页面的批准请求要带 X-Wick-Panel"

            # ---- #101 筛选与分页：控件、文案、/facets 都在这页里 ----
            assert 'id="events-tools"' in html and 'id="deliveries-tools"' in html, \
                "两张表上方都要有筛选区"
            assert 'id="events-pager"' in html and 'id="deliveries-pager"' in html, \
                "两张表底部都要有分页区"
            assert "全部状态" in html and "全部来源" in html and "全部渠道" in html, \
                "下拉要有「全部」选项"
            assert "清除筛选" in html, "要有清除筛选的文字按钮"
            assert "上一页" in html and "下一页" in html, "分页要有上一页/下一页"
            assert '第 " + page + " / " + pages + " 页"' in html, "分页文案要是「第 X / Y 页」"
            assert '"/facets"' in html, "筛选选项必须来自 /facets"
            assert "?limit=" in html and "&offset=" in html, "列表请求要带 limit/offset"
            assert "listUrl(\"events\")" in html and "listUrl(\"deliveries\")" in html, \
                "两张表都要走带筛选的分页 URL"

            # ---- #103 醒目的应是任务本身：任务列显示 payload.title，尝试列删掉 ----
            assert "payload.title" in html, \
                "事件表必须从 payload.title 取任务名，退回 source_id 这行会红"
            assert '"任务"' in html and '"耗时"' in html and '"花费"' in html, \
                "事件表列要是 # / 任务 / 状态 / 耗时 / 花费 / 时间"
            assert 'headers: ["#", { label: "任务", cls: "col-fill" }, "状态", "耗时", "花费", "时间"]' in html, \
                "事件表不该再有尝试列"
            assert "重试×" in html, "attempts > 1 时要在状态旁标「重试×N」"
            assert '"渠道",' not in html, "投递表不该再有恒为单值的渠道列"
            assert 'label: "内容", cls: "col-fill"' in html, "内容列要占最大宽度"
            for word in ("需要你", "建议", "可以", "一切正常", "租约", "合并", "去重"):
                assert word not in html, f"面板文案里还留着「{word}」"

            # ---- #114 「发现可做」卡片：signal 翻成中文，why 原样显示 ----
            # 两种 signal 是 #146 之后剩下的全部（issue / todo 已砍掉）。
            for label in ("CI 红了", "依赖过期"):
                assert label in html, f"面板缺信号文案「{label}」"
            assert "SIGNAL_LABEL" in html and "function approvalWhy(a)" in html, \
                "「发现可做」卡片要按 signal 出中文并显示 why"
            assert 'a.action !== "发现可做"' in html, "signal/why 只该加在「发现可做」上"
            assert "var why = approvalWhy(a)" in html, "渲染路径必须真的用到 approvalWhy"

            # ---- #92 页面高度预算：每页 8 + 5 行，展开默认值会让页面重新变 4 屏 ----
            import re
            ev_default = re.search(r"var DEFAULT_EVENTS = (\d+);", html)
            dl_default = re.search(r"var DEFAULT_DELIVERIES = (\d+);", html)
            assert ev_default and dl_default, "面板缺每页行数常量"
            ev_default, dl_default = int(ev_default.group(1)), int(dl_default.group(1))
            # 真实高度要浏览器排版；这里按「固定块 + 行数 × 单行高」做上界。
            # 默认两份详情都收起，实测 body.scrollHeight 约 756px（39 条事件 + 1 件待批，1280×900）。
            PANEL_FIXED_PX, PANEL_ROW_PX = 820, 26
            height_budget = PANEL_FIXED_PX + PANEL_ROW_PX * (ev_default + dl_default)
            assert height_budget < 1200, f"默认页面高度预算 {height_budget}px 超过 1200px"
            assert (ev_default, dl_default) == (8, 5), (ev_default, dl_default)

            # ---- #99 结论句：verdict(health, approvals) 是纯函数，三档都要真判定 ----
            vm = re.search(r"function verdict\(health, approvals\) \{(.+?)\n  \}", html, re.S)
            assert vm, "面板缺 verdict(health, approvals) 纯函数"
            vbody = vm.group(1)
            assert "approvals" in vbody and "events_failed" in vbody, \
                "verdict 必须同时看 waiting 审批和失败事件"
            assert "条待批准" in vbody, vbody
            assert "次失败，没有待批" in vbody, vbody
            assert "无待批，无失败" in vbody, vbody
            assert '"warn"' in vbody and '"bad"' in vbody and '"ok"' in vbody, vbody
            # 结构也钉住：四个出口、三个 if——写死一句话（少掉 waiting 分支）会红。
            assert vbody.count("return") == 4, "verdict 只该有四个出口：读不到/待批/失败/正常"
            assert vbody.count("if (") == 3, "verdict 只该有三个判定：读不到/待批/失败"
            # 顺序不能反：先看等待审批，再看失败，最后才是「都正常」。
            assert vbody.index("if (waiting > 0)") < vbody.index("if (failed > 0)"), \
                "待批必须先于失败判定"

            # ---- #99 花费条：宽度只由 spent/limit 决定，80/100 两条闸 ----
            assert "spend.cost / spend.limit" in html, "进度条宽度要按 spent/limit 算"
            assert "pct > 80" in html and "pct >= 100" in html, "80% 黄、100% 红的阈值"
            assert "已超支 " in html and "over_label" in html, "超支要显示「已超支」"
            assert "spend.calls" in html and "spend.tokens_text" in html, \
                "调用次数和 tokens 只能进 title"
            assert 'role="progressbar"' in html and "aria-valuenow" in html, \
                "进度条要可访问"

            # ---- #99 无障碍：th scope / table caption / 每个按钮 aria-label ----
            assert html.count('el("table")') == 1, "所有表格只应经过一个工厂"
            assert html.count('el("th"') == 1, "所有 th 只应经过一个工厂"
            assert 'setAttribute("scope", "col")' in html, "每个 th 都要 scope=col"
            assert 'el("caption"' in html and "sr-only" in html, "每个 table 都要 caption"
            assert html.count('el("button"') == 1, "按钮只应经过带 aria-label 的工厂"
            assert 'setAttribute("aria-label", label)' in html, "按钮工厂必须写 aria-label"
            assert "aria-expanded" in html, "展开按钮要同步 aria-expanded"
            assert "没有待批准的请求" not in html, "无待批时不要占位文案"
            assert "<details" in html, "事件流/投递要用原生 details"
            assert re.search(r"<details[^>]*\bopen\b", html) is None, \
                "事件流和投递默认必须收起"
            assert "4000" in html and "操作失败：" in html, \
                "成功消息 4 秒淡出、失败消息保留"

            # ---- 相对时间：服务端算，超过 24 小时回绝对日期 ----
            fixed_now = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
            assert _rel_label((fixed_now - timedelta(seconds=20)).isoformat(), fixed_now) == "刚刚"
            assert _rel_label((fixed_now - timedelta(minutes=3)).isoformat(), fixed_now) == "3 分钟前"
            assert _rel_label((fixed_now - timedelta(hours=1)).isoformat(), fixed_now) == "1 小时前"
            old_label = _rel_label((fixed_now - timedelta(hours=25)).isoformat(), fixed_now)
            assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", old_label), old_label
            # #93：超过 24 小时的回落必须是本地墙上时间，不是 UTC。
            assert old_label == (fixed_now - timedelta(hours=25)).astimezone().strftime(
                "%Y-%m-%d %H:%M"), old_label
            assert _rel_label(None, fixed_now) == "—"

            # ---- #93 _local：UTC 串 → 带本机偏移的本地串；None 透传；垃圾原样 ----
            utc_stamp = "2026-12-02T16:17:16+00:00"
            local_stamp = _local(utc_stamp)
            assert local_stamp is not None
            # 换算回去等于原值
            assert datetime.fromisoformat(local_stamp).astimezone(timezone.utc) == \
                datetime.fromisoformat(utc_stamp), local_stamp
            # 而且确实带上了本机偏移 —— 把 _local 改成直接返回输入，这条会红
            assert datetime.fromisoformat(local_stamp).utcoffset() == \
                datetime.now().astimezone().utcoffset(), local_stamp
            assert _local(None) is None
            assert _local("不是时间") == "不是时间"
            # 前端绝对时间走 Date 解析；解析失败退回原样，不允许出现 Invalid Date。
            assert "new Date(text)" in html and "Invalid Date" not in html, \
                "页面时间要按 Date 解析，解析失败原样回退"

            events_resp = get(base, "/events")
            assert events_resp["total"] == 3 and events_resp["limit"] == LIMIT_DEFAULT, events_resp
            assert events_resp["offset"] == 0, events_resp
            events = events_resp["items"]
            # #93：/events 的时间字段必须是带本机偏移的本地串（不是裸 UTC）。
            local_offset = datetime.now().astimezone().utcoffset()

            def assert_local(stamp):
                assert stamp is not None, stamp
                assert datetime.fromisoformat(stamp).utcoffset() == local_offset, stamp

            for event in events:
                assert_local(event["created_at"])
                assert_local(event["updated_at"])
            assert [e["source_type"] for e in events] == ["followup", "github_issue", "github_issue"], events
            fu = events[0]
            assert fu["payload"]["title"] == "复查面板", fu          # 定时器事件要有自己的标题
            assert fu["due_at"] == "2099-01-01T09:00:00+00:00", fu    # 到期时间要能渲染
            assert events[1]["source_id"] == "cmyyy/wick#6", events[1]
            assert events[1]["status"] == "pending" and events[1]["attempts"] == 0, events[1]
            one = get(base, "/events?limit=1")
            assert len(one["items"]) == 1 and one["total"] == 3 and one["limit"] == 1, \
                "limit 参数没生效"

            approvals = get(base, "/approvals")
            assert len(approvals) == 1 and approvals[0]["id"] == aid, approvals
            assert approvals[0]["detail"]["repo"] == "cmyyy/wick", approvals[0]
            assert_local(approvals[0]["created_at"])          # #93

            deliveries_resp = get(base, "/deliveries")
            deliveries = deliveries_resp["items"]
            # total 是筛选后的原始行数（3），页面按 (event_id, status) 归并后是 2 行。
            assert deliveries_resp["total"] == 3 and deliveries_resp["limit"] == LIMIT_DEFAULT, \
                deliveries_resp
            # ev_dup 的两条 sent 同事件同状态现在并成一行，保留最新一条（「第二次」）
            assert len(deliveries) == 2, deliveries
            assert deliveries[0]["body"] == "第二次", deliveries[0]
            assert deliveries[0]["count"] == 2 and deliveries[0]["merged"] is True, deliveries[0]
            assert deliveries[0]["event_id"] == ev_dup, deliveries[0]
            assert deliveries[0]["event_ids"] == [ev_dup], deliveries[0]
            assert deliveries[0]["ids"] == [3, 2], deliveries[0]
            assert deliveries[1]["event_id"] == ev_ok and deliveries[1]["count"] == 1, deliveries[1]
            assert deliveries[1]["merged"] is False, deliveries[1]
            assert_local(deliveries[1]["created_at"])          # #93
            assert_local(deliveries[1]["sent_at"])             # #93（这条投递真发过）
            assert {d["status"] for d in deliveries} == {"sent"}, deliveries
            assert all(d.get("created_label") for d in deliveries), deliveries
            assert isinstance(events[0].get("created_label"), str) and events[0]["created_label"], events[0]
            assert isinstance(events[0].get("updated_label"), str) and events[0]["updated_label"], events[0]

            # ---- 分组：只按 (event_id, status)，无 event_id 的行不合并 ----
            many = []
            for i in range(18):
                many.append({"id": 100 + (18 - i), "event_id": 7, "channel": "feishu",
                             "status": "throttled", "attempts": 3,
                             "body": f"第 {18 - i} 次", "created_at": "2026-12-03T01:00:00+00:00"})
            many.append({"id": 99, "event_id": 7, "channel": "feishu", "status": "sent",
                         "attempts": 1, "body": "成功", "created_at": "2026-12-03T00:00:00+00:00"})
            many.append({"id": 98, "event_id": 8, "channel": "feishu", "status": "throttled",
                         "attempts": 1, "body": "单条", "created_at": "2026-12-02T23:00:00+00:00"})
            grouped = group_deliveries(many)
            assert [g["count"] for g in grouped] == [18, 1, 1], [g["count"] for g in grouped]
            assert grouped[0]["merged"] is True and grouped[0]["status"] == "throttled", grouped[0]
            assert grouped[0]["body"] == "第 18 次", grouped[0]        # 最新一条（id 最大）的 body
            assert len(grouped[0]["ids"]) == 18 and grouped[0]["ids"][0] == 118, grouped[0]
            assert grouped[0]["note"] == "事件 #7 · 18 条（最近一条 #118）", grouped[0]
            assert grouped[1]["merged"] is False, grouped[1]           # 同事件不同状态不合并
            assert grouped[2]["count"] == 1 and grouped[2]["event_id"] == 8, grouped[2]
            # 同状态但 event_id 为空：不合并（没有可依赖的事件身份）
            orphans = group_deliveries([
                {"id": 2, "event_id": None, "channel": "feishu", "status": "failed",
                 "attempts": 1, "body": "a", "created_at": "2026-12-03T01:00:00+00:00"},
                {"id": 1, "event_id": None, "channel": "feishu", "status": "failed",
                 "attempts": 1, "body": "b", "created_at": "2026-12-03T00:00:00+00:00"},
            ])
            assert [g["count"] for g in orphans] == [1, 1], orphans
            assert all(g["merged"] is False for g in orphans), orphans

            stats = get(base, "/stats")
            assert stats["events_total"] == 3 and stats["events_failed"] == 0, stats
            assert stats["duplicate_events"] == 1, stats            # 只有 ev_dup
            assert stats["events_with_sent_delivery"] == 2, stats
            assert stats["duplicate_rate"] == 0.5, stats            # 1/2，不是 NaN
            assert stats["deliveries_today"] == 3, stats
            assert stats["stale_requeued"] is None, stats           # 没写者 = 未接入，不是 0
            # 空库/空闲：没有 phase 就不编一行，spend 的金额是四态里的 "0"。
            assert stats["phase"] is None, stats
            assert stats["spend"]["today"] == "0", stats
            assert stats["spend"]["cost"] == 0 and stats["spend"]["calls"] == 0, stats
            assert stats["spend"]["tokens"] == 0 and stats["spend"]["week"] == "0", stats
            # #99 花费条：limit 来自 worker.budget_state，文案来自 cli（这里 env 钉在 1000）
            assert stats["spend"]["limit"] == 1000.0, stats
            assert stats["spend"]["limit_label"] == "$1000.00", stats
            assert stats["spend"]["over_label"] is None, stats
            assert stats["budget"] is None, stats                   # 未超 = 不出现

            # 写者上线后（issue #20）就显示真数字
            conn = db.connect(path)
            db.set_meta(conn, STALE_KEY, "3")
            conn.close()
            assert get(base, "/stats")["stale_requeued"] == 3, "meta 有值时应显示数字"

            # ---- phase：运行中的事件才显示，年龄从 since 现算，超阈值标 STALLED ----
            conn = db.connect(path)
            worker.set_phase(conn, ev_ok, "checks")
            conn.close()
            ph = get(base, "/stats")["phase"]
            assert ph is not None and ph["event_id"] == ev_ok, ph
            assert ph["phase"] == "checks" and ph["limit_seconds"] == 300, ph
            assert 0 <= ph["age_seconds"] < 60 and ph["stalled"] is False, ph
            # 同一事件放一个超龄的 claim 阶段（阈值 60s）→ STALLED
            conn = db.connect(path)
            old = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(timespec="seconds")
            db.set_meta(conn, worker.PHASE_KEY, json.dumps(
                {"event_id": ev_ok, "phase": "claim", "since": old}))
            conn.close()
            ph = get(base, "/stats")["phase"]
            assert ph["phase"] == "claim" and ph["age_seconds"] >= 100, ph
            assert ph["stalled"] is True and ph["limit_seconds"] == 60, ph
            # 事件不在跑（pending）或根本不存在：静默，不是显示上一个阶段
            conn = db.connect(path)
            worker.set_phase(conn, ev_dup, "prompt")
            conn.close()
            assert get(base, "/stats")["phase"] is None, "pending 事件不该显示 phase"
            conn = db.connect(path)
            worker.set_phase(conn, 999999, "prompt")
            conn.close()
            assert get(base, "/stats")["phase"] is None, "不存在的事件不该显示 phase"

            # ---- 批准闸门：跨站来源必须被拒，且库里那行不能动 ----
            # reviewer 的原样复现：带恶意 Origin + cross-site 的 POST
            hostile = {"Origin": "http://evil.example",
                       "Sec-Fetch-Site": "cross-site",
                       "X-Wick-Panel": "1"}
            status, payload = raw(port, f"/approvals/{aid}/approve", headers=hostile, body=b"")
            assert status == 403, (status, payload)
            assert approval_state(path, aid)[0] == "waiting", "跨站 POST 把审批改了"
            # 每一层单独缺失都要被拒
            for label, headers in (
                ("没有 X-Wick-Panel（简单请求）", {"Sec-Fetch-Site": "same-origin"}),
                ("没有 Sec-Fetch-Site（curl 会缺）", {"X-Wick-Panel": "1"}),
                ("Sec-Fetch-Site: same-site", {"X-Wick-Panel": "1", "Sec-Fetch-Site": "same-site"}),
                ("Host 是 rebinding 域名", dict(PANEL_HEADERS, Host="wick.evil.example")),
            ):
                status, payload = raw(port, f"/approvals/{aid}/approve", headers=headers, body=b"")
                assert status == 403, (label, status, payload)
                assert approval_state(path, aid)[0] == "waiting", label
            # 读也挡 rebinding：GET 带陌生 Host 直接 403
            status, payload = raw(port, "/events", method="GET", headers={"Host": "wick.evil.example"})
            assert status == 403, (status, payload)
            # 带 body 的 POST 之后，同一条 keep-alive 连接上的下一个请求要能正常解析
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            try:
                conn.request("POST", f"/approvals/{aid}/approve", body=b'{"pad":"' + b"x" * 200 + b'"}',
                             headers=dict(PANEL_HEADERS, **{"Content-Type": "application/json"}))
                first = conn.getresponse()
                first.read()
                conn.request("GET", "/stats")
                second = conn.getresponse()
                kept = json.loads(second.read().decode("utf-8"))
            finally:
                conn.close()
            assert first.status == 200 and second.status == 200, (first.status, second.status)
            assert kept["events_total"] == 3, kept
            # 上一步已经把 aid 批准了（面板自己的合法请求）
            assert approval_state(path, aid)[0] == "approved"
            assert approval_state(path, aid)[1] is None, "面板不该执行任何动作"

            # 拒绝
            conn = db.connect(path)
            new_id = db.request_approval(conn, None, "push", {"repo": "cmyyy/wick"})
            conn.close()
            assert new_id is not None
            assert post(base, f"/approvals/{new_id}/reject")["updated"] == 1
            conn = sqlite3.connect(path)
            status_rej = conn.execute("SELECT status FROM approvals WHERE id=?", (new_id,)).fetchone()[0]
            conn.close()
            assert status_rej == "rejected", status_rej
            assert post(base, "/approvals/999/reject")["updated"] == 0, "不存在的 id 不该更新"

            # ---- #114 批准「发现可做」：detail 变成一条 discovered 事件 ----
            # Two approvals carry the same detail key, which is what a proposal
            # seen and approved twice looks like. The second must reuse the
            # first event (db.enqueue dedupes on (discovered, key)), not add one.
            conn = db.connect(path)
            proposal = {"signal": "ci-failure", "key": "ci-failure:cmyyy/wick:11",
                        "title": "checks #3 失败", "why": "main 上的 CI 跑挂了",
                        "repo": "cmyyy/wick", "ref": "https://x/11"}
            da1 = db.request_approval(conn, None, discover.ACTION, proposal)
            da2 = db.request_approval(conn, None, discover.ACTION, dict(proposal))
            da3 = db.request_approval(conn, None, discover.ACTION, {
                "signal": "dep", "key": "dep:requests:2.0.0-2.31.0",
                "title": "升级 requests", "why": "requirements.txt 钉在 2.0.0",
                "repo": "cmyyy/wick", "ref": "requirements.txt"})
            conn.close()
            assert da1 is not None and da2 is not None and da3 is not None
            first = post(base, f"/approvals/{da1}/approve")
            assert first["updated"] == 1 and first["event_created"] is True, first
            assert first.get("event_id") is not None, first
            second = post(base, f"/approvals/{da2}/approve")
            assert second["updated"] == 1 and second["event_created"] is False, second
            assert second["event_id"] == first["event_id"], (first, second)
            conn = sqlite3.connect(path)
            discovered = conn.execute(
                "SELECT source_id, payload FROM events WHERE source_type=?",
                (discover.DISCOVERED_SOURCE,)).fetchall()
            conn.close()
            assert len(discovered) == 1 and discovered[0][0] == proposal["key"], discovered
            assert json.loads(discovered[0][1])["title"] == proposal["title"], discovered
            # The waiting card carries signal + why, which is what the page renders.
            card = next(a for a in get(base, "/approvals") if a["id"] == da3)
            assert card["action"] == discover.ACTION, card
            assert card["detail"]["signal"] == "dep" and card["detail"]["why"], card

            # 没有重复处理时：0，不是 NaN，也不是抛异常
            conn = db.connect(path)
            conn.execute("DELETE FROM deliveries WHERE event_id=?", (ev_dup,))
            conn.commit()
            conn.close()
            clean = get(base, "/stats")
            assert clean["duplicate_rate"] == 0 and clean["events_with_sent_delivery"] == 1, clean
            assert "NaN" not in json.dumps(clean), "NaN 不是合法 JSON，浏览器会拒"
            # 一条 sent 投递都没有的分母为 0：还是 0，不是 NaN
            conn = db.connect(path)
            conn.execute("DELETE FROM deliveries")
            conn.commit()
            conn.close()
            none_sent = get(base, "/stats")
            assert none_sent["events_with_sent_delivery"] == 0, none_sent
            assert none_sent["duplicate_rate"] == 0, none_sent
            assert "NaN" not in json.dumps(none_sent), none_sent

            # ---- spend：四态全部由 cli._fmt_spend 产出，server 不自己拼金额 ----
            spend_path = Path(td) / "spend.db"
            db.connect(spend_path).close()
            server.db_path = spend_path
            states = set()
            plain = get(base, "/stats")
            states.add(plain["spend"]["today"])
            assert plain["spend"]["today"] == "0", plain            # 没跑过
            assert plain["spend"]["cost"] == 0, plain
            assert plain["phase"] is None and plain["budget"] is None, plain

            conn = db.connect(spend_path)
            e_unpriced, _ = db.enqueue(conn, "manual", "spend-unpriced", {"title": "未定价"})
            assert e_unpriced is not None
            conn.execute("UPDATE events SET status='done', updated_at=?, api_calls=1, "
                         "total_tokens=100 WHERE id=?", (db.now(), e_unpriced))
            conn.commit()
            conn.close()
            unpriced = get(base, "/stats")["spend"]
            states.add(unpriced["today"])
            assert unpriced["today"] == "$?", unpriced             # 跑过但没定价
            assert unpriced["calls"] == 1 and unpriced["tokens"] == 100, unpriced
            assert unpriced["tokens_text"] == "100", unpriced

            conn = db.connect(spend_path)
            conn.execute("UPDATE events SET cost_usd=0.05 WHERE id=?", (e_unpriced,))
            conn.commit()
            conn.close()
            priced = get(base, "/stats")["spend"]
            states.add(priced["today"])
            assert priced["today"] == "$0.05", priced              # 全定价

            conn = db.connect(spend_path)
            e_extra, _ = db.enqueue(conn, "manual", "spend-extra", {"title": "部分定价"})
            assert e_extra is not None
            conn.execute("UPDATE events SET status='done', updated_at=?, api_calls=2, "
                         "total_tokens=500 WHERE id=?", (db.now(), e_extra))
            conn.commit()
            conn.close()
            partial = get(base, "/stats")["spend"]
            states.add(partial["today"])
            assert partial["today"] == "$0.05+", partial           # 部分定价
            assert partial["week"] == "$0.05+", partial
            assert partial["calls"] == 3 and partial["tokens"] == 600, partial
            assert partial["tokens_text"] == "600", partial
            assert states == {"0", "$?", "$0.05", "$0.05+"}, states

            # ---- budget：未 halted 不出现；halted 时保留用户写的币种 ----
            assert get(base, "/stats")["budget"] is None, "未超时不该有预算行"
            conn = db.connect(spend_path)
            conn.execute("UPDATE events SET cost_usd=3.00 WHERE id=?", (e_unpriced,))
            conn.commit()
            conn.close()
            prev_budget = os.environ.get("WICK_DAILY_BUDGET")
            os.environ["WICK_DAILY_BUDGET"] = "¥15"
            try:
                full_stats = get(base, "/stats")
            finally:
                if prev_budget is None:
                    os.environ.pop("WICK_DAILY_BUDGET", None)
                else:
                    os.environ["WICK_DAILY_BUDGET"] = prev_budget
            halted = full_stats["budget"]
            assert halted is not None and halted["halted"] is True, halted
            assert halted["cap"] == "¥15", halted                  # 用户原文，不是换算值
            assert halted["approx_usd"] == "$2.11", halted         # 15 / 7.1 ≈ 2.11
            assert halted["spent"] == 3.0 and halted["over"] > 0, halted
            # 花费条也读同一份 budget_state：limit 是美元口径，超支金额过 _fmt_spend
            assert full_stats["spend"]["limit"] == 2.11, full_stats
            assert full_stats["spend"]["limit_label"] == "¥15", full_stats
            assert full_stats["spend"]["over_label"] == "$0.89", full_stats

            # ---- #101 服务端分页 / 筛选 / facets：用真库真 HTTP 打 ----
            page_path = Path(td) / "page.db"
            conn = db.connect(page_path)
            for i in range(1, 13):
                source = "manual" if i % 2 else "github_issue"
                eid, created = db.enqueue(conn, source, f"page-{i}", {"title": f"第 {i} 条"})
                assert eid is not None and created, (eid, created)
                state = "done" if i <= 5 else ("failed" if i <= 7 else "pending")
                conn.execute("UPDATE events SET status=? WHERE id=?", (state, eid))
            for i in range(1, 13):
                db.add_delivery(conn, None, f"投递 {i}", channel="feishu" if i <= 6 else "slack")
                state = "sent" if i <= 6 else ("throttled" if i <= 9 else "failed")
                conn.execute("UPDATE deliveries SET status=? WHERE body=?", (state, f"投递 {i}"))
            conn.commit()
            conn.close()
            server.db_path = page_path

            # 第 6-10 条 = id 7..3；total 仍是全库 12。
            # ---- #103 耗时/花费由服务端算好，页面不再拿时间戳做算术 ----
            conn = db.connect(page_path)
            end = datetime.now(timezone.utc).replace(microsecond=0)
            conn.execute("UPDATE events SET cost_usd=0.09, created_at=?, updated_at=? WHERE id=1",
                         ((end - timedelta(seconds=624)).isoformat(), end.isoformat()))
            conn.commit()
            conn.close()
            detail_rows = get(base, "/events?limit=200")["items"]
            ev1 = next(e for e in detail_rows if e["id"] == 1)
            assert ev1["duration_label"] == "10 分 24 秒", ev1
            assert ev1["cost_label"] == "$0.09" and ev1["cost_usd"] == 0.09, ev1
            # 没定价的 run（cost_usd NULL）是「—」，不是编一个 $0.00 出来
            ev2 = next(e for e in detail_rows if e["id"] == 2)
            assert ev2["cost_label"] == "—", ev2

            page6 = get(base, "/events?limit=5&offset=5")
            assert [e["id"] for e in page6["items"]] == [7, 6, 5, 4, 3], page6
            assert page6["total"] == 12 and page6["limit"] == 5 and page6["offset"] == 5, page6
            # total 必须是筛选后的 5，不是全表的 12 —— 把它改成全表行数这里会红。
            done = get(base, "/events?status=done&limit=2&offset=0")
            assert done["total"] == 5 and len(done["items"]) == 2, done
            assert [e["id"] for e in done["items"]] == [5, 4], done
            assert {e["status"] for e in done["items"]} == {"done"}, done
            done2 = get(base, "/events?status=done&limit=2&offset=2")
            assert [e["id"] for e in done2["items"]] == [3, 2] and done2["total"] == 5, done2
            # 非法 status 当没传：回到 12；上限夹到 200。
            assert get(base, "/events?status=zzz")["total"] == 12, "非法 status 不该过滤"
            clamped = get(base, "/events?limit=9999")
            assert clamped["limit"] == LIMIT_MAX and clamped["total"] == 12, clamped
            # source 只认库里真有的值
            manual = get(base, "/events?source=manual&limit=200")
            assert manual["total"] == 6 and all(e["source_type"] == "manual" for e in manual["items"]), manual
            assert get(base, "/events?source=zzz")["total"] == 12, "非法 source 不该过滤"

            dl_page6 = get(base, "/deliveries?limit=5&offset=5")
            assert [d["id"] for d in dl_page6["items"]] == [7, 6, 5, 4, 3], dl_page6
            assert dl_page6["total"] == 12 and dl_page6["offset"] == 5, dl_page6
            sent = get(base, "/deliveries?status=sent")
            assert sent["total"] == 6 and all(d["status"] == "sent" for d in sent["items"]), sent
            mix = get(base, "/deliveries?channel=slack&status=throttled")
            assert mix["total"] == 3, mix
            assert get(base, "/deliveries?status=zzz")["total"] == 12, "非法投递 status 不该过滤"
            assert get(base, "/deliveries?channel=zzz")["total"] == 12, "非法 channel 不该过滤"

            fx = get(base, "/facets")
            assert fx["event_status"] == {"done": 5, "failed": 2, "pending": 5}, fx
            assert fx["event_source"] == {"github_issue": 6, "manual": 6}, fx
            assert fx["delivery_status"] == {"failed": 3, "sent": 6, "throttled": 3}, fx
            assert fx["delivery_channel"] == {"feishu": 6, "slack": 6}, fx

            # ---- #93 解析失败的时间原样返回：一行垃圾不该让整页 500 ----
            conn = db.connect(page_path)
            conn.execute("UPDATE events SET created_at='不是时间', updated_at='不是时间' WHERE id=12")
            conn.commit()
            conn.close()
            junk = next(e for e in get(base, "/events?limit=200")["items"] if e["id"] == 12)
            assert junk["created_at"] == "不是时间" and junk["updated_at"] == "不是时间", junk
            assert junk["created_label"] == "不是时间" and junk["duration_label"] == "—", junk

            # 库不存在 / 表缺失：三块列表是 null（读不到），不是 []（队列确实是空的）
            server.db_path = Path(td) / "absent.db"
            assert get(base, "/events") is None, "缺库应是 null，不是 []"
            assert get(base, "/approvals") is None and get(base, "/deliveries") is None, "缺库应是 null"
            assert get(base, "/facets") is None, "缺库时 facets 也该是 null"
            assert get(base, "/stats") == {}, "缺库应返回空对象"
            assert not server.db_path.exists(), "读接口不该创建数据库"

            bare = Path(td) / "bare.db"
            sqlite3.connect(str(bare)).close()
            server.db_path = bare
            assert get(base, "/events") is None and get(base, "/deliveries") is None, "缺表应是 null"
            assert get(base, "/stats") == {}, "缺表应返回空结构"
            # 空文件上批准：只跑那一条 UPDATE，不许建表、不许开 WAL
            assert post(base, "/approvals/1/approve")["updated"] == 0, "缺表时批准不该崩"
            conn = sqlite3.connect(str(bare))
            tables = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
            journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
            conn.close()
            assert tables == 0, f"批准不该给空文件建表（现在 {tables} 张）"
            assert journal != "wal", f"批准不该把空文件切成 WAL（现在 {journal}）"
            assert not (bare.parent / (bare.name + "-wal")).exists(), "批准不该留下 -wal 文件"

            # 反过来：库读得到但没有行 → 空 items 对象，不是 null
            empty = Path(td) / "empty.db"
            db.connect(empty).close()
            server.db_path = empty
            empty_events = get(base, "/events")
            empty_deliveries = get(base, "/deliveries")
            assert empty_events["items"] == [] and empty_events["total"] == 0, empty_events
            assert empty_deliveries["items"] == [] and empty_deliveries["total"] == 0, empty_deliveries
            assert get(base, "/approvals") == [], "没有待批准应是 [] 不是 null"
            empty_fx = get(base, "/facets")
            assert all(v == {} for v in empty_fx.values()), empty_fx
            empty_stats = get(base, "/stats")
            assert empty_stats["phase"] is None, empty_stats
            assert empty_stats["spend"]["today"] == "0", empty_stats
            assert empty_stats["spend"]["cost"] == 0, empty_stats
            assert empty_stats["budget"] is None, empty_stats

            # 未知路径
            try:
                get(base, "/nope")
                raise AssertionError("未知路径应该 404")
            except urllib.error.HTTPError as exc:
                assert exc.code == 404, exc.code
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=10)
            assert not thread.is_alive(), "服务没关掉"

    if original_budget_env is None:
        os.environ.pop("WICK_DAILY_BUDGET", None)
    else:
        os.environ["WICK_DAILY_BUDGET"] = original_budget_env

    print("server.py selftest OK: 六个 GET 真库读数 / 跨站 POST 403 且库不变 / 批准只改 status 且 "
          "executed_at 仍 NULL / 空文件批准不建表不开 WAL / 带 body 的 POST 不打乱 keep-alive / "
          "重复处理率 0 不是 NaN / 假死回收未接入 / 缺库缺表返 null、空库空 items / 定时器事件带标题与 due_at / "
          "phase 只在运行中显示且超阈值标 STALLED / spend 四态 0 $? $0.05 $0.05+ 且带 limit/超支文案 / "
          "budget 只在 halted 时出现且保留 ¥15 原文 / 默认 8+5 行且高度预算 < 1200px / "
          "分页 limit/offset/非法筛选/夹到 200 且 total 是筛选后总数 / facets 真实计数 / "
          "hero 结论句 verdict 三档 / 花费条按 spent÷limit 且 80/100 两道阈值 / "
          "每个 th 有 scope、每个 table 有 caption、每个按钮有 aria-label / "
          "同 event_id 同状态投递并保留最新 body / 相对时间超过 24 小时回绝对日期 / 关得掉")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="wick 本地面板")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT,
                    help=f"监听端口（默认 {DEFAULT_PORT}；0 = 让 OS 分配）")
    ap.add_argument("--db", default=None, help="数据库路径（默认 WICK_DB 或 ~/.wick/wick.db）")
    ap.add_argument("--selftest", action="store_true", help="自检")
    args = ap.parse_args(argv)
    if args.selftest:
        return _selftest()
    return serve(args.port, args.db)


if __name__ == "__main__":
    raise SystemExit(main())
