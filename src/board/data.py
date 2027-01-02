"""Read-only database access and shared constants."""
from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .fmt import _parse_ts

DEFAULT_DB = Path(os.environ.get("WICK_DB") or (Path.home() / ".wick" / "wick.db"))
DEFAULT_PORT = 8765
BIND_HOST = "127.0.0.1"
SSE_POLL_SECONDS = 1
SSE_HEARTBEAT_SECONDS = 15
PROGRESS_LIMIT = 6
EVENTS_PAGE_SIZE = 25
EVENT_DAILY_DAYS = 30
DECISION_DAYS = 30
PR_STATES_KEY = "github:pr_states"
# The worker refreshes PR states every minute; a stamp older than this is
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


def _pr_state_entries(
    conn: sqlite3.Connection | None,
) -> tuple[dict[str, str], dict[str, datetime], datetime | None]:
    """Read meta `github:pr_states`: (states, created_at per PR, fetched_at).

    Current values are {"state": ..., "created_at": ...}; legacy plain strings
    still count as the state (with no creation date). Malformed/missing reads
    as empty.
    """
    rows = _query(conn, "SELECT value FROM meta WHERE key=?", (PR_STATES_KEY,))
    if not rows:
        return {}, {}, None
    data = _detail(rows[0]["value"])
    raw = data.get("prs")
    states: dict[str, str] = {}
    created: dict[str, datetime] = {}
    if isinstance(raw, dict):
        for number, entry in raw.items():
            if isinstance(entry, str):
                state, stamp = entry, None
            elif isinstance(entry, dict):
                state = entry.get("state")
                stamp = _parse_ts(entry.get("created_at"))
            else:
                continue
            if state not in ("open", "merged", "closed"):
                continue
            key = str(number)
            states[key] = str(state)
            if stamp is not None:
                created[key] = stamp
    return states, created, _parse_ts(data.get("fetched_at"))


def _pr_state_data(conn: sqlite3.Connection | None) -> tuple[dict[str, str], datetime | None]:
    """Read meta `github:pr_states`. Malformed/missing reads as empty."""
    states, _created, fetched_at = _pr_state_entries(conn)
    return states, fetched_at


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
    """((event_id, phase), ...) for the fingerprint; `since` stays out so a
    phase's elapsed-time readout does not push SSE by itself. Every attempt is
    listed, so adding/removing/re-phasing any one of them changes the tuple."""
    if conn is None:
        return ()
    import worker
    try:
        phases = worker.read_phases(conn)
    except Exception:  # noqa: BLE001 - a bad row must not break the stream
        phases = []
    return tuple((phase["event_id"], phase["phase"]) for phase in phases)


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


def _pr_inventory(conn: sqlite3.Connection | None):
    """PR number -> url / issue number / title from approvals (newest wins)."""
    known: dict[int, dict] = {}
    decided_at: dict[int, datetime] = {}
    rows = _query(
        conn,
        "SELECT a.detail AS adetail, a.decided_at AS decided_at, "
        "a.executed_at AS executed_at, e.id AS event_id, "
        "e.payload AS epayload, e.source_id AS source_id "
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
        entry = {"url": url, "number": issue_number, "title": title,
                 "event_id": row["event_id"]}
        for key in ("merged_at", "closed_at", "mergedAt", "closedAt"):
            ts_when = _parse_ts(detail.get(key))
            if ts_when is not None:
                entry["when"] = ts_when
                break
        known[number] = entry
    return repo, known, decided_at


def _latest_alarm(conn: sqlite3.Connection | None):
    rows = _query(
        conn,
        "SELECT id, source_id, payload, updated_at FROM events "
        "WHERE source_type='self_alarm' "
        "ORDER BY updated_at DESC, id DESC LIMIT 1",
    )
    return rows[0] if rows else None
