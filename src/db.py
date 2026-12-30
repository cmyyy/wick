"""wick data layer: events, deliveries, approvals, meta, leases, timers.

Design notes (see DECISIONS.md #6):
- Each table owns its own state machine instead of one wide table; a single
  table would end up full of mutually exclusive nullable columns.
- Dedupe relies on a UNIQUE index, not an application-level check; a check in
  the app races under concurrency and misses.
- Events are claimed with a single UPDATE ... RETURNING so two workers can
  never grab the same row, and the claim records who holds it (worker_id) and a
  lease (heartbeat_at). A claim only dies of old age: requeue_stale() reclaims
  rows whose worker stopped beating, never rows a live worker is still on.
- Every write that a claim owns (heartbeat, finish_event, request_approval) is
  fenced on (worker_id, attempts). A reclaimed worker runs on after its lease is
  gone; fencing is what makes its late verdict a no-op instead of a second
  delivery and a status overwrite.

ponytail: one worker per inbox on purpose (upstream advice, and two concurrent
runs would edit the same files). The lease exists so that starting a second
worker by hand is harmless instead of double-processing; real parallelism means
sharding by source_type, not more workers on one inbox.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import socket
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# One connection is shared by the worker's main thread, every handler thread and
# each attempt's heartbeat thread (#26). pysqlite's transaction state belongs to
# the CONNECTION, not to the thread: two threads committing at once can commit
# each other's half-finished `execute(); commit()` pair, and the loser raises
# `OperationalError: cannot commit - no transaction is active` (or `not an
# error`) after its write has already been swallowed. Measured: two threads doing
# 300 add_delivery()/set_meta() calls through this module on one connection raised
# once and lost nothing only by luck -- the same loop one level down, two threads
# inserting 200 rows each, landed 47 of 400. So every operation below runs under
# this lock: it serializes the DB layer, not the work (each call is a statement or
# two).
#
# Ceiling: one connection and one process-wide lock, held across conn.execute()
# itself. Another process holding the write lock (cli.py, the worker) parks every
# thread here on sqlite's 30s busy timeout, and no in-process concurrency buys
# throughput back. Higher concurrency needs a connection per thread, or WAL plus
# retry-on-busy, not a smaller lock.
LOCK = threading.RLock()


def locked(fn):
    """Serialise one DB operation on the shared connection. See LOCK."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with LOCK:
            return fn(*args, **kwargs)
    return wrapper


DEFAULT_DB = Path(os.environ.get("WICK_DB") or Path.home() / ".wick" / "wick.db")

# Lease length. A running event stays owned while its worker keeps beating
# heartbeat_at; a claim whose beat is older than this is presumed dead and gets
# requeued. Shorter = a killed worker's event retries sooner, but a stalled
# worker (machine suspended, heartbeat thread starved) is more likely to be
# presumed dead. Keep the beat well under it: worker.HEARTBEAT_INTERVAL.
LEASE_SECONDS = 90

# Lifetime count of reclaimed stale leases; the panel reads it (issue #20).
STALE_METRIC = "stats:stale_requeued"

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key  TEXT NOT NULL UNIQUE,
    source_type TEXT NOT NULL,
    source_id   TEXT NOT NULL,
    payload     TEXT NOT NULL DEFAULT '{}',
    -- When this event becomes claimable. NULL = due immediately. Stored in
    -- exactly now()'s layout (UTC, second precision, +00:00 offset), so the
    -- TEXT comparison in claim_next is also a chronological comparison; a
    -- second layout with another offset would silently reorder the queue.
    due_at      TEXT,
    status      TEXT NOT NULL DEFAULT 'pending',
    worker_id   TEXT,
    heartbeat_at TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    error       TEXT,
    -- Cost accounting (#51). NULL in cost_usd means "this run had no pricing
    -- entry", not "it was free": a model without a price must never sum to $0.00.
    cost_usd     REAL,
    api_calls    INTEGER,
    total_tokens INTEGER,
    CHECK (status IN ('pending','running','done','failed'))
);
CREATE INDEX IF NOT EXISTS idx_events_status ON events(status);

CREATE TABLE IF NOT EXISTS deliveries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id        INTEGER REFERENCES events(id),
    channel         TEXT NOT NULL DEFAULT 'feishu',
    body            TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'queued',
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    created_at      TEXT NOT NULL,
    sent_at         TEXT,
    CHECK (status IN ('queued','sent','throttled','failed'))
);
CREATE INDEX IF NOT EXISTS idx_deliveries_status ON deliveries(status);

CREATE TABLE IF NOT EXISTS approvals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id    INTEGER REFERENCES events(id),
    action      TEXT NOT NULL,
    detail      TEXT NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'waiting',
    created_at  TEXT NOT NULL,
    decided_at  TEXT,
    executed_at TEXT,
    CHECK (status IN ('waiting','approved','rejected','expired'))
);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status);

-- Key/value metadata for event sources (e.g. github:cmyyy/wick:last_poll watermark).
CREATE TABLE IF NOT EXISTS meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Single-row mutex for "one active worker per inbox". A UNIQUE/PK violation is
-- what makes starting a second worker harmless: the loser reads this row and
-- exits. beat_at, not a file lock, is what survives `taskkill /F` -- a dead
-- worker stops beating, and its lease ages out. No foreign keys, no history:
-- the row describes only the process holding the slot right now.
CREATE TABLE IF NOT EXISTS worker_leases (
    id        INTEGER PRIMARY KEY CHECK (id = 1),
    worker_id TEXT NOT NULL,
    pid       INTEGER NOT NULL,
    beat_at   TEXT NOT NULL
);

-- Periodic timers (issue #290). due_at uses exactly now()'s layout so the
-- tick's TEXT comparison is chronological. Every tick that fires advances the
-- row to the next FUTURE due_at; missed slots are skipped, not replayed.
CREATE TABLE IF NOT EXISTS timers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    every_s       INTEGER NOT NULL CHECK(every_s > 0),
    due_at        TEXT NOT NULL,
    payload       TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL,
    last_fired_at TEXT
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def dedupe_key(source_type: str, source_id: str) -> str:
    """Stable key for one item from one source; identical however often it arrives."""
    return hashlib.sha256(f"{source_type}:{source_id}".encode()).hexdigest()


def connect(db_path: Path | str = DEFAULT_DB) -> sqlite3.Connection:
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False: the worker's heartbeat thread renews the lease on
    # its in-flight event while the main thread is blocked inside handle().
    # SQLite is built serialized (its default), so the connection stays safe.
    conn = sqlite3.connect(str(path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")  # single writer, many readers: WAL keeps reads unblocked
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns that postdate the first deployment; CREATE TABLE IF NOT EXISTS will not."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(approvals)")}
    if "executed_at" not in cols:
        conn.execute("ALTER TABLE approvals ADD COLUMN executed_at TEXT")

    # Lease columns (issue #1). Rows claimed before this upgrade have no
    # heartbeat_at and are treated as stale on the next requeue_stale().
    # due_at (issue #14): a NULL means "due now", so rows queued before the
    # upgrade keep their old behaviour exactly. ALTER TABLE, never a rebuild:
    # the table holds real events.
    ecols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
    for col in ("worker_id", "heartbeat_at", "due_at"):
        if col not in ecols:
            conn.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT")
    # Cost accounting (#51). NULL stays NULL on old rows: an event that ran
    # before this upgrade was not priced here, and 0 would claim it was free.
    for col, kind in (("cost_usd", "REAL"), ("api_calls", "INTEGER"),
                      ("total_tokens", "INTEGER")):
        if col not in ecols:
            conn.execute(f"ALTER TABLE events ADD COLUMN {col} {kind}")

    conn.commit()


# --------------------------------------------------------- worker lease

def _pid_alive(pid: int) -> bool:
    """True while `pid` is a live process on this host.

    Used only as an extra staleness signal for a same-host lease: a worker killed
    with `taskkill /F` leaves a fresh beat behind, so beat_at alone would make the
    next worker wait out the whole stale window. On Windows `os.kill(pid, 0)` is
    not a probe (CPython routes it to TerminateProcess), hence OpenProcess.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@locked
def acquire_worker_lease(conn: sqlite3.Connection, worker_id: str, pid: int,
                         stale_after: float) -> sqlite3.Row | None:
    """Take the single worker slot. Returns the live lease that blocked us, or None.

    A second worker is harmless instead of double-processing: the INSERT hits the
    `id = 1` constraint, so only one process can ever hold the slot. The holder is
    considered alive while its beat is younger than `stale_after` and (on this
    host) its pid still exists; otherwise the row is overwritten. The pid check
    is what makes a force-killed worker's slot usable immediately instead of
    after the beat window -- the beat it left behind is still fresh.
    """
    ts = now()
    try:
        conn.execute(
            "INSERT INTO worker_leases (id, worker_id, pid, beat_at) VALUES (1,?,?,?)",
            (worker_id, pid, ts),
        )
        conn.commit()
        return None
    except sqlite3.IntegrityError:
        # Another worker holds the row; a failed INSERT leaves a transaction
        # open, so roll it back before reading/updating in a clean one.
        conn.rollback()

    row = conn.execute(
        "SELECT worker_id, pid, beat_at FROM worker_leases WHERE id=1").fetchone()
    if row is not None:
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(seconds=stale_after)).isoformat(timespec="seconds")
        same_host = row["worker_id"].split("#", 1)[0] == socket.gethostname()
        alive = row["beat_at"] >= cutoff and (not same_host or _pid_alive(row["pid"]))
        if alive:
            return row
    conn.execute(
        "INSERT OR REPLACE INTO worker_leases (id, worker_id, pid, beat_at) VALUES (1,?,?,?)",
        (worker_id, pid, ts),
    )
    conn.commit()
    return None


@locked
def heartbeat_worker_lease(conn: sqlite3.Connection, worker_id: str) -> bool:
    """Renew the worker slot. False when another worker has taken it over."""
    cur = conn.execute(
        "UPDATE worker_leases SET beat_at=? WHERE id=1 AND worker_id=?",
        (now(), worker_id),
    )
    conn.commit()
    return cur.rowcount == 1


@locked
def worker_lease_holder(conn: sqlite3.Connection) -> str | None:
    """worker_id of the process holding the slot, or None when nobody does."""
    row = conn.execute("SELECT worker_id FROM worker_leases WHERE id=1").fetchone()
    return row["worker_id"] if row else None


@locked
def release_worker_lease(conn: sqlite3.Connection, worker_id: str) -> bool:
    """Give up the slot on a clean exit. Only the holder may release it."""
    cur = conn.execute(
        "DELETE FROM worker_leases WHERE id=1 AND worker_id=?", (worker_id,))
    conn.commit()
    return cur.rowcount == 1


# ------------------------------------------------------------------ events

@locked
def enqueue(conn: sqlite3.Connection, source_type: str, source_id: str,
            payload: dict[str, Any] | None = None, *,
            due_at: str | None = None,
            dedupe_as: tuple[str, str] | None = None) -> tuple[int | None, bool]:
    """Enqueue one event. Returns (event_id, created).

    due_at is when the event becomes claimable (NULL = immediately, the old
    behaviour). Callers with a time in hand should go through
    schedule_followup(), which normalizes and validates it.

    Duplicates return (existing_id, False) instead of raising: the caller is a
    poller and should not need retry logic just because it saw an item twice.

    dedupe_as (#165) is the (source_type, source_id) of the task this event IS,
    for the callers whose own identity is a dispatch detail. A hand-queued
    "实现 #N" is the same work poll enqueues as `github_issue` `repo#N`; without
    a shared key the two paths each queue it and the worker runs it twice. Only
    the key is shared: the row stays `manual`, so claim_batch still claims it
    alone and `pause` still parks it.
    """
    key = dedupe_key(*(dedupe_as or (source_type, source_id)))
    ts = now()
    cur = conn.execute(
        "INSERT OR IGNORE INTO events "
        "(dedupe_key, source_type, source_id, payload, due_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?)",
        (key, source_type, source_id, json.dumps(payload or {}, ensure_ascii=False),
         due_at, ts, ts),
    )
    conn.commit()
    if cur.rowcount == 1:
        return cur.lastrowid, True
    row = conn.execute("SELECT id FROM events WHERE dedupe_key=?", (key,)).fetchone()
    return (row["id"] if row else None), False


def parse_due_at(when: str) -> str:
    """Normalize an ISO time to now()'s exact layout. ValueError when unparseable.

    claim_next compares due_at to now() as TEXT, so both sides must share one
    fixed layout: with a constant width and offset, lexicographic order is
    chronological order. A naive input is read as local time (the ticket asks
    for no timezone handling beyond that) and converted to UTC here; a time
    carrying an offset is converted too, so "+08:00" and "Z" spellings of the
    same instant dedupe to one row instead of two.
    """
    dt = datetime.fromisoformat(when.strip())
    if dt.tzinfo is None:
        dt = dt.astimezone()  # naive = local wall clock
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def followup_source_id(due_at: str, note: str) -> str:
    """`<due_at>:<sha256(note)[:16]>` — one event per (time, task) pair."""
    return f"{due_at}:{hashlib.sha256(note.encode()).hexdigest()[:16]}"


def schedule_followup(conn: sqlite3.Connection, when: str,
                      note: str) -> tuple[int | None, bool]:
    """Queue a followup event due at an absolute time. Returns (id, created).

    Raises ValueError on a malformed or already-past time: an always-on agent
    that schedules work in the past would either spin or silently drop it, so
    the caller is told instead. Retries dedupe: the same slot parsed twice
    yields the same source_id and INSERT OR IGNORE drops the second copy.
    """
    ts = parse_due_at(when)
    if ts <= now():
        raise ValueError(f"到期时间已经过去：{when}")
    note = " ".join(note.split()) or "(未说明)"
    return enqueue(conn, "followup", followup_source_id(ts, note),
                   {"title": note, "text": note, "due_at": ts}, due_at=ts)


def timer_source_type(payload: dict) -> str:
    """Which event source a timer produces.

    A timer whose title is `dreaming` (or payload carries dreaming=true) emits
    a dedicated `dreaming` event; every other timer emits an ordinary `timer`
    event. The title is the only knob the CLI exposes, so the name decides.
    """
    if payload.get("dreaming") is True:
        return "dreaming"
    if str(payload.get("title") or "").strip().lower() == "dreaming":
        return "dreaming"
    return "timer"


def _norm_stamp(value: str | datetime | None) -> str:
    """Normalize a time to now()'s exact UTC layout for TEXT comparison."""
    if value is None:
        return now()
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.astimezone()
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    return parse_due_at(str(value))


@locked
def tick_timers(conn: sqlite3.Connection, now_ts: str | datetime | None = None
                ) -> list[dict]:
    """Fire due timers: one inbox event per timer, then advance to the future.

    One transaction writes the events (source_type='timer' / 'dreaming',
    deterministic source_id `timer:{id}:{due}` so a re-run hits dedupe) and
    moves due_at to `due + every_s * (floor((now-due)/every_s) + 1)`. A machine
    that was off for three days therefore fires once and lands at the next
    future slot instead of replaying three missed runs.
    """
    ts = _norm_stamp(now_ts)
    now_dt = datetime.fromisoformat(ts)
    rows = conn.execute(
        "SELECT * FROM timers WHERE due_at <= ? ORDER BY id", (ts,)).fetchall()
    fired: list[dict] = []
    try:
        for row in rows:
            every_s = int(row["every_s"])
            due = row["due_at"]
            try:
                payload = json.loads(row["payload"] or "{}")
                if not isinstance(payload, dict):
                    payload = {}
            except ValueError:
                payload = {}
            source_type = timer_source_type(payload)
            source_id = f"timer:{row['id']}:{due}"
            key = dedupe_key(source_type, source_id)
            cur = conn.execute(
                "INSERT OR IGNORE INTO events "
                "(dedupe_key, source_type, source_id, payload, due_at, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (key, source_type, source_id,
                 json.dumps(payload, ensure_ascii=False), None, ts, ts),
            )
            created = cur.rowcount == 1
            event_id = cur.lastrowid if created else None
            if not created:
                existing = conn.execute(
                    "SELECT id FROM events WHERE dedupe_key=?", (key,)).fetchone()
                event_id = existing["id"] if existing else None
            due_dt = datetime.fromisoformat(due)
            if due_dt.tzinfo is None:
                due_dt = due_dt.astimezone()
            elapsed = (now_dt - due_dt).total_seconds()
            steps = int(elapsed // every_s) + 1
            next_dt = due_dt + timedelta(seconds=every_s * steps)
            next_ts = next_dt.astimezone(timezone.utc).isoformat(timespec="seconds")
            conn.execute(
                "UPDATE timers SET due_at=?, last_fired_at=? WHERE id=?",
                (next_ts, ts, row["id"]),
            )
            fired.append({
                "timer_id": row["id"], "event_id": event_id,
                "source_type": source_type, "source_id": source_id,
                "due_at": due, "next_due_at": next_ts, "created": created,
            })
        if fired:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    return fired


@locked
def claim_next(conn: sqlite3.Connection, worker_id: str, *,
               exclude_sources: tuple[str, ...] | None = None) -> sqlite3.Row | None:
    """Atomically claim one pending event that is due now.

    Stamps worker_id and the starting heartbeat, which is the lease: other
    workers may only take it back once this one stops beating. None if nothing
    is due. due_at IS NULL is the pre-#14 row (due immediately); COALESCE keeps
    the old id order for those and puts them ahead of scheduled ones.

    exclude_sources keeps listed source types out of the claim, which is how
    `cli.py pause` parks manual work without deleting it (#30).
    """
    ts = now()
    where = "status='pending' AND (due_at IS NULL OR due_at <= ?)"
    # Param order follows the statement, not the code: SET wants worker_id then two
    # timestamps, and the WHERE clause wants due_at before the NOT IN list.
    params: list[Any] = [worker_id, ts, ts, ts]
    if exclude_sources:
        where += f" AND source_type NOT IN ({','.join('?' * len(exclude_sources))})"
        params.extend(exclude_sources)
    row = conn.execute(
        "UPDATE events SET status='running', worker_id=?, heartbeat_at=?, "
        "attempts=attempts+1, updated_at=? "
        "WHERE id = (SELECT id FROM events "
        f"            WHERE {where} "
        "            ORDER BY COALESCE(due_at, ''), id LIMIT 1) "
        "RETURNING *",
        params,
    ).fetchone()
    conn.commit()
    return row


@locked
def claim_batch(conn: sqlite3.Connection, worker_id: str, limit: int, *,
                exclude_sources: tuple[str, ...] | None = None,
                only_sources: tuple[str, ...] | None = None) -> list[sqlite3.Row]:
    """Atomically claim up to `limit` due pending events of one task identity.

    The first due row decides the group, so a batch is "whatever the queue would
    have served next, plus its siblings that are the same task" -- no
    cross-identity regrouping. The identity is `source_id` (the same half of
    dedupe_key that names a task), not `source_type`: every github_issue event
    shares that type, so grouping by it merged two different issues into one run
    (#162) -- and that run ANDed allow_code down to false for all of them and
    could carry only the first event's approval. `manual` and `self_alarm` are
    always claimed alone: a hand-queued task is one intention, an alarm is one
    fact whose text is the message, and merging either would run the wrong
    prompt or deliver one joined sentence N times.

    `only_sources` narrows the queue to an allowlist before the head is chosen.
    A halted budget uses it to keep claiming self_alarm (#161) without opening
    the gate for anything that would spend money.

    Still one UPDATE ... RETURNING: the rows are selected and marked running in
    the same statement, so two claimers can never split a batch. A second worker
    (or a retry) only ever sees `status='pending'`, which is the condition this
    claim relies on.
    """
    if limit <= 0:
        return []
    ts = now()
    where = "status='pending' AND (due_at IS NULL OR due_at <= ?)"
    params: list[Any] = [ts]
    if exclude_sources:
        where += f" AND source_type NOT IN ({','.join('?' * len(exclude_sources))})"
        params.extend(exclude_sources)
    if only_sources:
        where += f" AND source_type IN ({','.join('?' * len(only_sources))})"
        params.extend(only_sources)

    head = conn.execute(
        f"SELECT id, source_type, source_id FROM events WHERE {where} "
        "ORDER BY COALESCE(due_at, ''), id LIMIT 1",
        params,
    ).fetchone()
    if head is None:
        return []
    group = head["source_id"]
    alone = head["source_type"] in ("manual", "self_alarm")
    n = 1 if alone else max(1, limit)
    rows = conn.execute(
        "UPDATE events SET status='running', worker_id=?, heartbeat_at=?, "
        "attempts=attempts+1, updated_at=? "
        "WHERE id IN (SELECT id FROM events "
        f"             WHERE {where} AND source_id=? "
        # A hand-queued row may share source_id with an issue (db allows it),
        # but it must never ride along in another task's batch.
        "             AND (source_type NOT IN ('manual','self_alarm') OR id=?) "
        "             ORDER BY COALESCE(due_at, ''), id LIMIT ?) "
        "RETURNING *",
        [worker_id, ts, ts, *params, group, head["id"], n],
    ).fetchall()
    conn.commit()
    return list(rows)


@locked
def heartbeat(conn: sqlite3.Connection, event_id: int, worker_id: str) -> bool:
    """Renew the lease on one in-flight event. False when it is no longer ours.

    Renewing is deliberately ownership-checked: if this row was reclaimed and
    re-claimed elsewhere, the old worker must not resurrect its claim.
    """
    cur = conn.execute(
        "UPDATE events SET heartbeat_at=? WHERE id=? AND worker_id=? AND status='running'",
        (now(), event_id, worker_id),
    )
    conn.commit()
    return cur.rowcount == 1


@locked
def finish_event(conn: sqlite3.Connection, event_id: int, status: str,
                 worker_id: str, attempts: int, error: str | None = None) -> bool:
    """Complete one in-flight event. False when the claim is no longer ours.

    Fenced like heartbeat(): if the lease expired and another worker re-claimed
    the row, this attempt's verdict describes work that was already superseded.
    Applying it would overwrite the live attempt's status and error while its own
    delivery is still on the way -- so the caller must drop the result instead.
    """
    if status not in ("done", "failed"):
        raise ValueError(f"finish_event 只接受 done/failed，收到 {status}")
    cur = conn.execute(
        "UPDATE events SET status=?, error=?, updated_at=? "
        "WHERE id=? AND worker_id=? AND attempts=? AND status='running'",
        (status, error, now(), event_id, worker_id, attempts),
    )
    conn.commit()
    return cur.rowcount == 1


@locked
def record_usage(conn: sqlite3.Connection, event_id: int, worker_id: str,
                 attempts: int, *, cost_usd: float | None = None,
                 api_calls: int | None = None,
                 total_tokens: int | None = None) -> bool:
    """Persist what one attempt spent. Fenced on the claim like every other write.

    `cost_usd=None` means "not priced" (#51): the column stays NULL so that
    `status` can tell an unpriced run from a genuinely free one. api_calls and
    total_tokens are known either way and are written independently.
    """
    cur = conn.execute(
        "UPDATE events SET cost_usd=?, api_calls=?, total_tokens=? "
        "WHERE id=? AND worker_id=? AND attempts=? AND status='running'",
        (cost_usd, api_calls, total_tokens, event_id, worker_id, attempts),
    )
    conn.commit()
    return cur.rowcount == 1


@locked
def add_usage(conn: sqlite3.Connection, event_id: int, *,
              cost_usd: float | None = None,
              api_calls: int | None = None,
              total_tokens: int | None = None) -> bool:
    """Add another run's spend onto an already-finished event (#185).

    A resumed session runs after the event is done, so the claim fence in
    record_usage would refuse it. Its cost still belongs to the same event:
    sum whatever the ledger knows, leaving fields the new run did not price
    untouched. No status or timestamp changes -- only the cost columns.
    """
    cur = conn.execute(
        "UPDATE events SET "
        "cost_usd = CASE WHEN ? IS NULL THEN cost_usd ELSE COALESCE(cost_usd, 0) + ? END, "
        "api_calls = CASE WHEN ? IS NULL THEN api_calls ELSE COALESCE(api_calls, 0) + ? END, "
        "total_tokens = CASE WHEN ? IS NULL THEN total_tokens ELSE COALESCE(total_tokens, 0) + ? END "
        "WHERE id=?",
        (cost_usd, cost_usd, api_calls, api_calls, total_tokens, total_tokens, event_id),
    )
    conn.commit()
    return cur.rowcount == 1


def day_cutoff() -> str:
    """Start of the local calendar day, as a UTC stamp comparable to updated_at.

    "Today" means the human's local midnight, but every stored time is UTC, so
    the boundary has to be converted once. `cli.py status` and the worker's
    daily budget gate both call this: two copies of the conversion would be two
    chances to disagree about which day a run belongs to (#51).
    """
    local = datetime.now().astimezone()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight.astimezone(timezone.utc).isoformat(timespec="seconds")


def spend_since(conn: sqlite3.Connection, cutoff: str) -> sqlite3.Row:
    """runs/priced/cost/calls/tokens for events finished at or after `cutoff` (#51, #73).

    Only done/failed rows count: a running attempt's spend is not in the ledger
    yet, and the budget gate must never call an in-flight run "already spent".

    `runs` counts every finished row, `priced` only those with a non-NULL
    cost_usd. The pair is what lets `status` tell "never ran" (runs=0) from
    "ran but nothing was priced" (runs>0, priced=0) -- both used to read "0".
    """
    sql = ("SELECT COUNT(*) runs, COUNT(cost_usd) priced, "
           "COALESCE(SUM(cost_usd), 0) cost, "
           "COALESCE(SUM(api_calls), 0) calls, COALESCE(SUM(total_tokens), 0) tokens "
           "FROM events WHERE status IN ('done','failed') AND updated_at >= ?")
    return conn.execute(sql, (cutoff,)).fetchone()


@locked
def requeue_stale(conn: sqlite3.Connection) -> int:
    """Reclaim events whose worker stopped beating (kill -9, crash, power loss).

    Only a stale lease is reclaimed, never "everything still running": a live
    worker renews heartbeat_at every few seconds, so starting a second worker by
    hand cannot steal the event the first one is in the middle of processing.
    Recovery latency after a crash is at most LEASE_SECONDS.
    """
    cutoff = (datetime.now(timezone.utc)
              - timedelta(seconds=LEASE_SECONDS)).isoformat(timespec="seconds")
    cur = conn.execute(
        "UPDATE events SET status='pending', worker_id=NULL, heartbeat_at=NULL, updated_at=? "
        "WHERE status='running' AND (heartbeat_at IS NULL OR heartbeat_at < ?)",
        (now(), cutoff),
    )
    conn.commit()
    reclaimed = cur.rowcount
    if reclaimed:
        # Cumulative, not "last run": this is the lifetime count of reclaims, and
        # the panel shows it. Only write when something was actually reclaimed --
        # a 0 row would be indistinguishable from a stale counter nobody updates.
        total = int(get_meta(conn, STALE_METRIC) or 0)
        set_meta(conn, STALE_METRIC, str(total + reclaimed))
    return reclaimed


# -------------------------------------------------------------- deliveries

# #147: a delivery is either "needs you" (send now) or "progress" (accumulate
# into one daily digest). The kind is not a column: deliveries has no detail
# column, so it is the caller's argument and, for progress, a field on the
# entry parked in meta below.
DELIVERY_KINDS = ("needs_you", "progress")
DIGEST_PENDING = "outbox:digest_pending"


def _digest_entries(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """The parked progress notices; unreadable/foreign values read as empty.

    A hand-edited or half-written value must not wedge the outbox: progress
    that cannot be parsed is dropped rather than resent forever.
    """
    raw = get_meta(conn, DIGEST_PENDING)
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError:
        return []
    return [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []


@locked
def add_progress(conn: sqlite3.Connection, event_id: int | None, body: str,
                 channel: str = "feishu") -> int:
    """Park one progress notice in meta instead of queueing a delivery.

    Returns how many notices are waiting. No deliveries row exists until the
    digest is flushed, which is the point: a row would be sent by drain.
    """
    entries = _digest_entries(conn)
    entries.append({"kind": "progress", "event_id": event_id, "channel": channel,
                    "body": body, "at": now()})
    set_meta(conn, DIGEST_PENDING, json.dumps(entries, ensure_ascii=False))
    return len(entries)


def _entry_day(entry: dict[str, Any]) -> str | None:
    """The local calendar day a parked notice was created on, if readable."""
    try:
        at = datetime.fromisoformat(str(entry.get("at")))
    except (TypeError, ValueError):
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone().date().isoformat()


@locked
def take_progress(conn: sqlite3.Connection, before_date: str | None = None
                  ) -> list[dict[str, Any]]:
    """Remove parked notices and return them; restartable, so a crash loses none.

    `before_date` (a local YYYY-MM-DD) keeps only notices created on an earlier
    day, which is what the automatic daily flush asks for: today's progress is
    still accumulating. None means "everything" (the manual `cli.py digest`).
    An entry with no readable timestamp is taken: it cannot be dated, and
    leaving it parked forever would be a silent leak.
    """
    entries = _digest_entries(conn)
    if not entries:
        return []
    if before_date is None:
        taken, rest = entries, []
    else:
        taken, rest = [], []
        for entry in entries:
            day = _entry_day(entry)
            (taken if day is None or day < before_date else rest).append(entry)
    if not taken:
        return []
    raw = get_meta(conn, DIGEST_PENDING)
    # Compare-and-set on the exact value we read: a second drain (the resident
    # worker plus a manual `cli.py digest`) can only win this UPDATE once, so
    # the same pile never goes out twice. The loser returns [] and sends nothing.
    cur = conn.execute(
        "UPDATE meta SET value=?, updated_at=? WHERE key=? AND value=?",
        (json.dumps(rest, ensure_ascii=False), now(), DIGEST_PENDING, raw),
    )
    conn.commit()
    return taken if cur.rowcount == 1 else []


@locked
def add_delivery(conn: sqlite3.Connection, event_id: int | None, body: str,
                 channel: str = "feishu", kind: str = "needs_you") -> int | None:
    """Queue one delivery, or park it as progress (#147).

    `kind` defaults to needs_you on purpose: an uncategorised result is
    something the human has to see, and under-reporting a failure is worse than
    one extra message. progress returns None -- no row, no send.
    """
    if kind not in DELIVERY_KINDS:
        raise ValueError(f"未知投递类型 {kind!r}，只认 {DELIVERY_KINDS}")
    if kind == "progress":
        add_progress(conn, event_id, body, channel)
        return None
    cur = conn.execute(
        "INSERT INTO deliveries (event_id, channel, body, created_at) VALUES (?,?,?,?)",
        (event_id, channel, body, now()),
    )
    conn.commit()
    return int(cur.lastrowid)


# --------------------------------------------------------------- approvals

@locked
def request_approval(conn: sqlite3.Connection, event_id: int | None, action: str,
                     detail: dict[str, Any] | None = None, *,
                     worker_id: str | None = None,
                     attempts: int | None = None) -> int | None:
    """Queue one approval. Returns its id, or None when the claim was superseded.

    With worker_id/attempts the insert is fenced like finish_event(): a worker
    whose lease was reclaimed must not queue irreversible work for an event it no
    longer owns. Without them the insert is unowned (CLI, tests) and only deduped.

    Dedupe: a newer approval expires the older `waiting` ones on the same event.
    Attempt N's branch is not attempt N-1's, and a superseded approval would open
    a second PR for the same fix -- an unattended, irreversible duplicate.
    """
    ts = now()
    detail_json = json.dumps(detail or {}, ensure_ascii=False)
    if worker_id is None:
        cur = conn.execute(
            "INSERT INTO approvals (event_id, action, detail, created_at) VALUES (?,?,?,?)",
            (event_id, action, detail_json, ts),
        )
    else:
        cur = conn.execute(
            "INSERT INTO approvals (event_id, action, detail, created_at) "
            "SELECT ?,?,?,? WHERE EXISTS ("
            "SELECT 1 FROM events WHERE id=? AND worker_id=? AND attempts=? AND status='running')",
            (event_id, action, detail_json, ts, event_id, worker_id, attempts),
        )
    if cur.rowcount != 1:
        conn.commit()
        return None
    aid = int(cur.lastrowid)
    conn.execute(
        "UPDATE approvals SET status='expired', decided_at=? "
        "WHERE event_id=? AND status='waiting' AND id<>?",
        (ts, event_id, aid),
    )
    conn.commit()
    return aid


@locked
def decide_approval(conn: sqlite3.Connection, approval_id: int, approved: bool,
                    note: str | None = None) -> None:
    status = "approved" if approved else "rejected"
    if note:
        row = conn.execute("SELECT detail FROM approvals WHERE id=? AND status='waiting'",
                           (approval_id,)).fetchone()
        if row is None:
            raise ValueError(f"审批 {approval_id} 不在 waiting 状态，无法决策")
        detail = json.loads(row["detail"] or "{}")
        detail["decision_note"] = note
        cur = conn.execute(
            "UPDATE approvals SET status=?, decided_at=?, detail=? WHERE id=? AND status='waiting'",
            (status, now(), json.dumps(detail, ensure_ascii=False), approval_id),
        )
    else:
        cur = conn.execute(
            "UPDATE approvals SET status=?, decided_at=? WHERE id=? AND status='waiting'",
            (status, now(), approval_id),
        )
    conn.commit()
    if cur.rowcount == 0:
        raise ValueError(f"审批 {approval_id} 不在 waiting 状态，无法决策")


@locked
def approved_undone(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Approvals the user said yes to that have not been carried out yet."""
    return conn.execute(
        "SELECT * FROM approvals WHERE status='approved' AND executed_at IS NULL ORDER BY id"
    ).fetchall()


@locked
def rejected_undone(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Rejected decisions the worker has not yet answered back to the session (#185)."""
    return conn.execute(
        "SELECT * FROM approvals WHERE status='rejected' AND executed_at IS NULL ORDER BY id"
    ).fetchall()


@locked
def mark_executed(conn: sqlite3.Connection, approval_id: int, error: str | None = None,
                  extra: dict | None = None) -> None:
    """Record that an approved action ran, or failed trying. Either way it is not retried blindly.

    ``error`` lands in ``detail["execution_error"]`` and ``extra`` is merged into
    ``detail`` as-is (e.g. the PR url a successful run produced). When both are
    empty we keep the old behaviour: touch ``executed_at`` only, never rewrite detail.
    """
    if error or extra:
        row = conn.execute("SELECT detail FROM approvals WHERE id=?", (approval_id,)).fetchone()
        detail = json.loads(row["detail"] or "{}")
        if error:
            detail["execution_error"] = error
        if extra:
            detail.update(extra)
        conn.execute("UPDATE approvals SET executed_at=?, detail=? WHERE id=?",
                     (now(), json.dumps(detail, ensure_ascii=False), approval_id))
    else:
        conn.execute("UPDATE approvals SET executed_at=? WHERE id=?", (now(), approval_id))
    conn.commit()


@locked
def mark_auto_approved(conn: sqlite3.Connection, approval_id: int, reason: str) -> None:
    """Grant an approval without a human, because risk() judged it reversible.

    Only flips a row that is still `waiting`: if a human already decided (or a
    newer attempt expired it), this does nothing rather than overwrite a
    decision. `approved_undone` then picks it up like any other approved row, so
    the fence in `process_approvals` still applies -- an auto approval cannot
    open a PR from a worktree its attempt no longer owns.

    `reason` goes into detail for audit: the approval row has no column for it,
    and the question "why was nobody asked" must be answerable months later.
    """
    row = conn.execute("SELECT detail FROM approvals WHERE id=? AND status='waiting'",
                       (approval_id,)).fetchone()
    if row is None:
        return
    detail = json.loads(row["detail"] or "{}")
    detail["auto_approved_because"] = reason
    conn.execute("UPDATE approvals SET status='approved', decided_at=?, detail=? WHERE id=?",
                 (now(), json.dumps(detail, ensure_ascii=False), approval_id))
    conn.commit()


# ----------------------------------------------------- meta (watermarks)

@locked
def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


@locked
def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value, updated_at) VALUES (?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now()),
    )
    conn.commit()


# ---------------------------------------------------------------- selftest

def _selftest() -> int:
    """Self-check: dedupe, atomic claim, state transitions, delivery persistence."""
    conn = connect(":memory:")

    # Dedupe: same item twice yields one row.
    eid1, created1 = enqueue(conn, "github_issue", "cmyyy/wick#1", {"title": "断点续跑失败"})
    eid2, created2 = enqueue(conn, "github_issue", "cmyyy/wick#1", {"title": "断点续跑失败"})
    assert created1 is True and created2 is False, (created1, created2)
    assert eid1 == eid2, (eid1, eid2)
    assert conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 1

    # Same id from a different source is not a duplicate.
    eid3, created3 = enqueue(conn, "manual", "cmyyy/wick#1")
    assert created3 is True and eid3 != eid1

    # Atomic claim records the owner and starts a lease.
    ev = claim_next(conn, "w1")
    assert ev is not None and ev["status"] == "running" and ev["attempts"] == 1
    assert ev["worker_id"] == "w1" and ev["heartbeat_at"], dict(ev)
    ev2 = claim_next(conn, "w2")  # the manual row is still pending
    assert ev2 is not None and ev2["id"] != ev["id"] and ev2["worker_id"] == "w2"
    assert claim_next(conn, "w3") is None  # everything claimed

    # State transition plus delivery.
    assert finish_event(conn, ev["id"], "done", "w1", 1) is True
    add_delivery(conn, ev["id"], "已处理：断点续跑失败")
    row = conn.execute("SELECT status FROM events WHERE id=?", (ev["id"],)).fetchone()
    assert row["status"] == "done"
    assert conn.execute("SELECT COUNT(*) c FROM deliveries").fetchone()["c"] == 1

    # #147: progress is parked in meta, and take_progress only returns the days
    # asked for. A row here would be sent by drain, which is the whole bug.
    assert add_delivery(conn, ev["id"], "进展", kind="progress") is None
    assert conn.execute("SELECT COUNT(*) c FROM deliveries").fetchone()["c"] == 1
    set_meta(conn, DIGEST_PENDING, json.dumps([
        {"kind": "progress", "event_id": ev["id"], "body": "昨天",
         "at": "2026-11-01T10:00:00+00:00"},
        {"kind": "progress", "event_id": ev["id"], "body": "今天",
         "at": "2026-12-01T10:00:00+00:00"}]))
    # Stored UTC, compared as the local calendar day: a boundary of 11-15 takes
    # the older entry only, for any timezone -- today's pile keeps accumulating.
    taken = take_progress(conn, before_date="2026-11-15")
    assert [e["body"] for e in taken] == ["昨天"], taken
    left = json.loads(get_meta(conn, DIGEST_PENDING) or "[]")
    assert [e["body"] for e in left] == ["今天"], left
    assert take_progress(conn) == [e for e in left], "手动摘要该取走全部"
    assert json.loads(get_meta(conn, DIGEST_PENDING) or "[]") == []

    # Issue #1: a claim whose heartbeat is fresh is NOT stale. A second worker
    # starting up must leave it running rather than process it a second time.
    assert requeue_stale(conn) == 0, "心跳新鲜的 running 事件被当成残留回收了"
    assert conn.execute("SELECT status FROM events WHERE id=?", (ev2["id"],)).fetchone()["status"] == "running"

    # #51: usage columns, written through the same claim fence as every other
    # attempt-owned write. A foreign owner must not stamp this row's spend.
    assert record_usage(conn, ev2["id"], "w2", ev2["attempts"],
                        cost_usd=0.41, api_calls=2, total_tokens=500) is True
    row = conn.execute("SELECT cost_usd, api_calls, total_tokens FROM events WHERE id=?",
                       (ev2["id"],)).fetchone()
    assert (row["cost_usd"], row["api_calls"], row["total_tokens"]) == (0.41, 2, 500), dict(row)
    assert record_usage(conn, ev2["id"], "someone-else", ev2["attempts"],
                        cost_usd=9.9) is False, "非租约持有者不该写进用量"
    row = conn.execute("SELECT cost_usd FROM events WHERE id=?", (ev2["id"],)).fetchone()
    assert row["cost_usd"] == 0.41, dict(row)
    # Unpriced is NULL, not 0.0: the caller passes None for cost and still records
    # the counters it does know.
    assert record_usage(conn, ev2["id"], "w2", ev2["attempts"],
                        cost_usd=None, api_calls=3, total_tokens=600) is True
    row = conn.execute("SELECT cost_usd, api_calls, total_tokens FROM events WHERE id=?",
                       (ev2["id"],)).fetchone()
    assert row["cost_usd"] is None and row["api_calls"] == 3, dict(row)

    # #185: a resumed session runs after the event is done, so add_usage has no
    # claim fence and sums onto the same event's cost columns without touching
    # status / updated_at. None fields leave the existing ledger alone.
    before_finish = conn.execute(
        "SELECT status, updated_at FROM events WHERE id=?", (ev["id"],)).fetchone()
    assert add_usage(conn, ev["id"], cost_usd=0.10, api_calls=1, total_tokens=100) is True
    assert add_usage(conn, ev["id"], cost_usd=0.05, api_calls=2, total_tokens=50) is True
    row = conn.execute(
        "SELECT cost_usd, api_calls, total_tokens, status, updated_at FROM events WHERE id=?",
        (ev["id"],)).fetchone()
    assert abs(row["cost_usd"] - 0.15) < 1e-9, dict(row)
    assert (row["api_calls"], row["total_tokens"]) == (3, 150), dict(row)
    assert (row["status"], row["updated_at"]) == (before_finish["status"],
                                                   before_finish["updated_at"]), dict(row)
    assert add_usage(conn, ev["id"], cost_usd=None, api_calls=1, total_tokens=None) is True
    row = conn.execute(
        "SELECT cost_usd, api_calls, total_tokens FROM events WHERE id=?",
        (ev["id"],)).fetchone()
    assert abs(row["cost_usd"] - 0.15) < 1e-9, dict(row)
    assert (row["api_calls"], row["total_tokens"]) == (4, 150), dict(row)
    assert add_usage(conn, 999999, cost_usd=1.0) is False

    # A live worker renews its lease, so a long run never ages into "stale".
    stale = (datetime.now(timezone.utc)
             - timedelta(seconds=LEASE_SECONDS + 60)).isoformat(timespec="seconds")
    conn.execute("UPDATE events SET heartbeat_at=? WHERE id=?", (stale, ev2["id"]))
    conn.commit()
    assert heartbeat(conn, ev2["id"], "w2") is True, "心跳应该续上自己的租约"
    assert requeue_stale(conn) == 0

    # Crash recovery: rows left running by a worker that stopped beating go back to pending.
    conn.execute("UPDATE events SET heartbeat_at=? WHERE id=?", (stale, ev2["id"]))
    conn.commit()
    assert get_meta(conn, STALE_METRIC) is None, "还没回收过就不该有这个计数"
    n = requeue_stale(conn)
    assert n == 1, n  # only ev2 is still running
    # Issue #20: the panel reads this as a lifetime counter.
    assert get_meta(conn, STALE_METRIC) == "1", get_meta(conn, STALE_METRIC)
    row = conn.execute("SELECT status, worker_id FROM events WHERE id=?", (ev2["id"],)).fetchone()
    assert row["status"] == "pending" and row["worker_id"] is None, dict(row)

    # A beat on a finished or already-reclaimed event is refused, not applied.
    assert heartbeat(conn, ev["id"], "w1") is False  # ev is done
    assert heartbeat(conn, ev2["id"], "w2") is False  # ev2 is pending again

    assert claim_next(conn, "w2")["id"] == ev2["id"]

    # Issue #1 缺陷1：租约被回收并转交后，旧 worker 的每条写路径都必须被拒。
    # 不然它会覆盖新 worker 的状态、多投一条 delivery、再入一条审批。
    eid4, _ = enqueue(conn, "manual", "fence-1")
    a = claim_next(conn, "worker-A")
    assert a["id"] == eid4 and a["attempts"] == 1, dict(a)
    conn.execute("UPDATE events SET heartbeat_at=? WHERE id=?", (stale, eid4))
    conn.commit()
    assert requeue_stale(conn) == 1
    # Issue #20：累加，不是"最后一次回收几条"。
    assert get_meta(conn, STALE_METRIC) == "2", get_meta(conn, STALE_METRIC)
    # 回收 0 条时不写：不留一个和"没人更新"分不清的 0。
    before = get_meta(conn, STALE_METRIC)
    assert requeue_stale(conn) == 0
    assert get_meta(conn, STALE_METRIC) == before, "回收 0 条时不该改动计数"
    # 回收后还没被接手（pending）：旧 worker 说什么都不算数。
    assert finish_event(conn, eid4, "done", "worker-A", 1) is False
    b = claim_next(conn, "worker-B")
    assert b["worker_id"] == "worker-B" and b["attempts"] == 2, dict(b)
    assert heartbeat(conn, eid4, "worker-A") is False
    assert finish_event(conn, eid4, "failed", "worker-A", 1, "A 的错") is False
    assert request_approval(conn, eid4, "提 PR", {"repo": "a/b"},
                            worker_id="worker-A", attempts=1) is None
    row = conn.execute("SELECT * FROM events WHERE id=?", (eid4,)).fetchone()
    assert row["status"] == "running" and row["error"] is None, dict(row)  # 新 worker 的状态没被覆盖
    assert row["worker_id"] == "worker-B" and row["attempts"] == 2, dict(row)
    assert conn.execute("SELECT COUNT(*) c FROM approvals WHERE event_id=?",
                        (eid4,)).fetchone()["c"] == 0
    # 真正的主人照常写得进去。
    assert finish_event(conn, eid4, "done", "worker-B", 2) is True

    # 事件已经结束之后，即使携带正确的 owner/attempt，也不能再开审批。
    # 没有这条，把 EXISTS 里的 status='running' 放宽成 IN ('running','done')
    # 也不会有任何断言变红——审批会在事件早已投递完之后凭空多出来一条。
    assert request_approval(conn, eid4, "提 PR", {"late": True},
                            worker_id="worker-B", attempts=2) is None

    # Issue #1 缺陷4：同一事件来了新审批，旧的 waiting 审批作废——否则两次批准
    # 会各开一个 PR（attempt 已进分支名，git/gh 层面不再天然拦重复）。
    aid_old = request_approval(conn, eid4, "提 PR", {"branch": "old"})
    aid_new = request_approval(conn, eid4, "提 PR", {"branch": "new"})
    assert aid_old and aid_new and aid_old != aid_new, (aid_old, aid_new)
    st = {r["id"]: r["status"] for r in conn.execute(
        "SELECT id, status FROM approvals WHERE event_id=? AND id IN (?,?)",
        (eid4, aid_old, aid_new))}
    assert st == {aid_old: "expired", aid_new: "waiting"}, st
    try:
        decide_approval(conn, aid_old, True)
    except ValueError:
        pass
    else:
        raise AssertionError("被作废的旧审批不该还能批准")

    # Approval state machine.
    aid = request_approval(conn, ev["id"], "提 PR", {"repo": "cmyyy/wick"})
    decide_approval(conn, aid, True)
    assert conn.execute("SELECT status FROM approvals WHERE id=?", (aid,)).fetchone()["status"] == "approved"

    # mark_auto_approved grants without a human, but must not overwrite a
    # decision that already exists -- an agent's risk() verdict is not a licence
    # to reverse a human "no".
    auto_id = request_approval(conn, ev["id"], "提 PR", {"repo": "cmyyy/wick"})
    mark_auto_approved(conn, auto_id, "3 个文件 +44/-1，自检全绿，PR 未合可弃")
    arow = conn.execute("SELECT status, detail FROM approvals WHERE id=?", (auto_id,)).fetchone()
    assert arow["status"] == "approved", arow["status"]
    assert "自动" not in (arow["detail"] or ""), "reason 应落盘"
    assert json.loads(arow["detail"])["auto_approved_because"].startswith("3 个文件"), arow["detail"]
    # Already decided: a second call is a no-op, not a re-decision.
    mark_auto_approved(conn, aid, "不该覆盖人的决定")
    assert json.loads(conn.execute("SELECT detail FROM approvals WHERE id=?", (aid,)).fetchone()["detail"]).get(
        "auto_approved_because") is None, "已决定的审批不该被自动批准改写"
    try:
        decide_approval(conn, aid, True)
    except ValueError:
        pass
    else:
        raise AssertionError("重复决策应该报错")

    # Issue #60: a successful approval run must leave what it produced (the PR
    # url and commit) in detail. Otherwise the link only lives in the delivery
    # text and the DB -- which the panel and a human read back -- has no record
    # that a PR was ever opened.
    xc = connect(":memory:")
    x_eid, _ = enqueue(xc, "manual", "executed-extra-1")
    x_aid = request_approval(xc, x_eid, "提 PR", {"repo": "a/b", "keep": 1})
    decide_approval(xc, x_aid, True)
    mark_executed(xc, x_aid, extra={"url": "https://example.invalid/pr/1", "commit": "abc123"})
    xrow = xc.execute("SELECT detail, executed_at FROM approvals WHERE id=?", (x_aid,)).fetchone()
    x_detail = json.loads(xrow["detail"])
    assert x_detail["url"] == "https://example.invalid/pr/1", x_detail
    assert x_detail["commit"] == "abc123", x_detail
    assert x_detail["repo"] == "a/b" and x_detail["keep"] == 1, x_detail  # 原有字段没被覆盖
    assert xrow["executed_at"], "写了 extra 也必须标记 executed_at"

    # 只传 error 时行为和以前完全一致：写 execution_error，其余字段保留。
    x_aid2 = request_approval(xc, x_eid, "提 PR", {"repo": "a/b"})
    decide_approval(xc, x_aid2, True)
    mark_executed(xc, x_aid2, error="boom")
    x_detail2 = json.loads(xc.execute(
        "SELECT detail FROM approvals WHERE id=?", (x_aid2,)).fetchone()["detail"])
    assert x_detail2 == {"repo": "a/b", "execution_error": "boom"}, x_detail2

    # #185: a human decision note lands in detail without changing the status
    # transition or the existing fields; rejected_undone lists only rejected
    # rows not handled yet, and handling them removes them from the list.
    r_aid = request_approval(xc, x_eid, "提 PR",
                             {"repo": "a/b", "session_id": "local-sess-1"})
    decide_approval(xc, r_aid, False, note="先别提，换个做法")
    rrow = xc.execute("SELECT detail, status FROM approvals WHERE id=?", (r_aid,)).fetchone()
    rdetail = json.loads(rrow["detail"])
    assert rrow["status"] == "rejected", rrow["status"]
    assert rdetail["decision_note"] == "先别提，换个做法", rdetail
    assert rdetail["session_id"] == "local-sess-1", rdetail
    assert [r["id"] for r in rejected_undone(xc)] == [r_aid]
    mark_executed(xc, r_aid)
    assert rejected_undone(xc) == []

    # error 和 extra 都不传：detail 一个字节都不变（老路径不许重写 JSON）。
    x_aid3 = request_approval(xc, x_eid, "提 PR", {"repo": "a/b"})
    decide_approval(xc, x_aid3, True)
    before3 = xc.execute("SELECT detail FROM approvals WHERE id=?", (x_aid3,)).fetchone()["detail"]
    mark_executed(xc, x_aid3)
    after3 = xc.execute("SELECT detail FROM approvals WHERE id=?", (x_aid3,)).fetchone()["detail"]
    assert after3 == before3, (before3, after3)
    assert xc.execute("SELECT executed_at FROM approvals WHERE id=?",
                      (x_aid3,)).fetchone()["executed_at"], "不传 error/extra 也要写 executed_at"
    xc.close()

    # ------------------------------------------------ timer / due_at (#14)
    # A followup is just an event with a due time; nothing else in the state
    # machine changes, which is what keeps the old rows' behaviour identical.
    t = connect(":memory:")
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(timespec="seconds")
    past = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="seconds")

    # due_at=None == due now (the pre-#14 path).
    eid_null, _ = enqueue(t, "manual", "immediate-1")
    assert t.execute("SELECT due_at FROM events WHERE id=?", (eid_null,)).fetchone()["due_at"] is None
    got = claim_next(t, "timer-w")
    assert got is not None and got["id"] == eid_null, dict(got or {})

    # Not yet due: not claimable. Due: claimable. This is the whole feature.
    eid_future, _ = enqueue(t, "manual", "later-1", due_at=future)
    assert eid_future is not None
    assert claim_next(t, "timer-w") is None, "未到 due_at 的事件被提前领走了"
    t.execute("UPDATE events SET due_at=? WHERE id=?", (past, eid_future))
    t.commit()
    got = claim_next(t, "timer-w")
    assert got is not None and got["id"] == eid_future, dict(got or {})
    assert finish_event(t, eid_future, "done", "timer-w", got["attempts"]) is True

    # schedule_followup: lands as a followup event carrying its due time...
    fid1, created1 = schedule_followup(t, future, "复查 outbox 节流")
    assert created1 is True and fid1 is not None, (fid1, created1)
    row = t.execute("SELECT * FROM events WHERE id=?", (fid1,)).fetchone()
    assert (row["source_type"], row["due_at"], row["status"]) == ("followup", future, "pending"), dict(row)
    # The dedupe key is the ticket's formula and nothing else: no call time, no
    # counter -- otherwise a retry a minute later would queue the same task again.
    digest = hashlib.sha256("复查 outbox 节流".encode()).hexdigest()[:16]
    assert row["source_id"] == f"{future}:{digest}", dict(row)
    assert claim_next(t, "timer-w") is None, "刚排的 followup 不该现在就能领"

    # ...and dedupes on (time, note): a retried run re-parses the same slot.
    fid2, created2 = schedule_followup(t, future, "复查 outbox 节流")
    assert created2 is False and fid2 == fid1, (fid2, created2)
    assert t.execute("SELECT COUNT(*) c FROM events WHERE source_type='followup'").fetchone()["c"] == 1

    # Same instant spelled with another offset is the same slot, not a second one.
    tz8 = datetime.fromisoformat(future).astimezone(timezone(timedelta(hours=8)))
    fid3, created3 = schedule_followup(t, tz8.isoformat(timespec="seconds"), "复查 outbox 节流")
    assert created3 is False and fid3 == fid1, (created3, fid3, tz8.isoformat())

    # A different task at the same time is a different event.
    fid4, created4 = schedule_followup(t, future, "另一件事")
    assert created4 is True and fid4 != fid1

    # Malformed or already-past times raise and enqueue nothing: an agent that
    # schedules into the past would spin, so the caller is told instead.
    before = t.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    for bad in ("明天下午三点", "2026-13-45T99:00:00", past,
                (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")):
        try:
            schedule_followup(t, bad, "不该入队")
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法/过期时间 {bad!r} 应该报错而不是入队")
    assert t.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == before, "非法时间产生了事件"
    assert t.execute("SELECT COUNT(*) c FROM events WHERE source_type='followup'").fetchone()["c"] == 2
    t.close()

    # ------------------------------------------------ periodic timers (#290)
    # tick_timers is a pure-ish function of (due_at, now): one transaction turns
    # due rows into inbox events and advances them to the next FUTURE slot.
    tm = connect(":memory:")
    base = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)
    base_iso = base.isoformat(timespec="seconds")
    due1 = (base - timedelta(hours=1)).isoformat(timespec="seconds")
    cur = tm.execute(
        "INSERT INTO timers (every_s, due_at, payload, created_at) VALUES (?,?,?,?)",
        (3600, due1, json.dumps({"title": "每小时巡检"}, ensure_ascii=False), base_iso))
    tm.commit()
    tid = cur.lastrowid
    fired = tick_timers(tm, base)
    assert len(fired) == 1 and fired[0]["created"] is True, fired
    assert fired[0]["source_type"] == "timer", fired
    assert fired[0]["source_id"] == f"timer:{tid}:{due1}", fired
    erow = tm.execute("SELECT * FROM events WHERE source_id=?",
                      (fired[0]["source_id"],)).fetchone()
    assert erow is not None and erow["source_type"] == "timer", dict(erow or {})
    assert erow["status"] == "pending" and erow["due_at"] is None, dict(erow)
    assert json.loads(erow["payload"])["title"] == "每小时巡检", erow["payload"]
    # The same clock twice must not write a second event or re-fire.
    assert tick_timers(tm, base) == [], "重复 tick 又触发了"
    assert tm.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 1
    trow = tm.execute("SELECT * FROM timers WHERE id=?", (tid,)).fetchone()
    assert trow["last_fired_at"] == base_iso, dict(trow)
    assert trow["due_at"] == (base + timedelta(hours=1)).isoformat(timespec="seconds"), dict(trow)

    # Three missed daily slots: fire ONCE and jump to the next future slot.
    daily_due = (base - timedelta(days=3)).isoformat(timespec="seconds")
    cur = tm.execute(
        "INSERT INTO timers (every_s, due_at, payload, created_at) VALUES (?,?,?,?)",
        (86400, daily_due, json.dumps({"title": "每日巡检"}, ensure_ascii=False), base_iso))
    tm.commit()
    did = cur.lastrowid
    fired = tick_timers(tm, base)
    assert len(fired) == 1 and fired[0]["timer_id"] == did, fired
    assert fired[0]["next_due_at"] == (base + timedelta(days=1)).isoformat(timespec="seconds"), fired
    assert tick_timers(tm, base) == [], "错过多个周期后补跑了"

    # Deterministic source_id/dedupe: rolling the timer back to the same due
    # re-uses the existing event instead of queueing a duplicate.
    event_count = tm.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
    tm.execute("UPDATE timers SET due_at=? WHERE id=?", (daily_due, did))
    tm.commit()
    fired = tick_timers(tm, base)
    assert len(fired) == 1 and fired[0]["created"] is False, fired
    assert tm.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == event_count, \
        "同一 due 重放产生了重复事件"

    # The dreaming timer emits source_type='dreaming' (its dedicated handler).
    cur = tm.execute(
        "INSERT INTO timers (every_s, due_at, payload, created_at) VALUES (?,?,?,?)",
        (86400, (base - timedelta(seconds=1)).isoformat(timespec="seconds"),
         json.dumps({"title": "dreaming"}, ensure_ascii=False), base_iso))
    tm.commit()
    fired = tick_timers(tm, base)
    assert len(fired) == 1 and fired[0]["source_type"] == "dreaming", fired
    drow = tm.execute("SELECT * FROM events WHERE source_type='dreaming'").fetchone()
    assert drow is not None and drow["source_id"].startswith("timer:"), dict(drow or {})
    tm.close()

    # ------------------------------------------------ worker lease + batch
    # The single-worker lock is a DB row, so this block can prove the two
    # failure modes without spawning processes: a live holder blocks the second
    # acquire, and a force-killed one (fresh beat, dead pid) does not.
    import subprocess
    import sys

    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    dead_pid = dead.pid
    host = socket.gethostname()

    lc = connect(":memory:")
    me = f"{host}#{os.getpid()}"
    assert acquire_worker_lease(lc, me, os.getpid(), 90) is None
    blocked = acquire_worker_lease(lc, f"{host}#{dead_pid}", dead_pid, 90)
    assert blocked is not None and blocked["worker_id"] == me, dict(blocked or {})
    # only the holder may beat or release the slot
    assert heartbeat_worker_lease(lc, "someone-else") is False
    assert heartbeat_worker_lease(lc, me) is True
    assert release_worker_lease(lc, "someone-else") is False
    assert release_worker_lease(lc, me) is True
    assert lc.execute("SELECT COUNT(*) c FROM worker_leases").fetchone()["c"] == 0

    # A holder that stopped beating is stale, even if its pid is still around.
    assert acquire_worker_lease(lc, me, os.getpid(), 90) is None
    old_beat = (datetime.now(timezone.utc)
                - timedelta(seconds=91)).isoformat(timespec="seconds")
    lc.execute("UPDATE worker_leases SET beat_at=?", (old_beat,))
    lc.commit()
    assert acquire_worker_lease(lc, "other-host#1", 1, 90) is None
    assert lc.execute("SELECT worker_id FROM worker_leases").fetchone()["worker_id"] == "other-host#1"

    # taskkill /F leaves a fresh beat but the pid is gone: take over immediately.
    lc.execute("UPDATE worker_leases SET worker_id=?, pid=?, beat_at=?",
               (f"{host}#{dead_pid}", dead_pid, now()))
    lc.commit()
    assert acquire_worker_lease(lc, f"{host}#{os.getpid() + 1}", os.getpid(), 90) is None, \
        "同机强杀后新鲜的 beat 仍挡住了新 worker（pid 存活判定没生效）"
    assert not heartbeat_worker_lease(lc, me), "被接管的旧 worker 不该还能续租"
    lc.close()

    # #162: the batch group is the task identity (source_id), not the source
    # type. Four github_issue rows are four different issues, so each claim
    # takes exactly one -- merging them used to drop allow_code for all of them
    # and let only the first event carry the approval.
    bc = connect(":memory:")
    for n in range(1, 5):
        enqueue(bc, "github_issue", f"cmyyy/wick#{n}", {"title": f"issue {n}"})
    batch = claim_batch(bc, "batch-w", 3)
    assert [r["source_id"] for r in batch] == ["cmyyy/wick#1"], \
        [r["source_id"] for r in batch]
    assert all(r["status"] == "running" and r["attempts"] == 1 and r["worker_id"] == "batch-w"
               for r in batch), [dict(r) for r in batch]
    # Only pending rows are claimable: the running one must not come back.
    rest = claim_batch(bc, "batch-w", 3)
    assert [r["source_id"] for r in rest] == ["cmyyy/wick#2"], [r["source_id"] for r in rest]
    # A finished row is not re-claimable either.
    assert finish_event(bc, batch[0]["id"], "done", "batch-w", 1) is True
    third = claim_batch(bc, "batch-w", 3)
    assert [r["source_id"] for r in third] == ["cmyyy/wick#3"], \
        [r["source_id"] for r in third]
    last = claim_batch(bc, "batch-w", 3)
    assert [r["source_id"] for r in last] == ["cmyyy/wick#4"], \
        [r["source_id"] for r in last]
    assert claim_batch(bc, "batch-w", 3) == [], \
        "claim_batch 把 running/done 的事件又领了一次"

    # One identity shared by two source types is still one task, so those rows
    # do merge: source_id decides, not source_type.
    sc = connect(":memory:")
    enqueue(sc, "github_issue", "cmyyy/wick#7", {"title": "同一件事"})
    enqueue(sc, "discovered", "cmyyy/wick#7", {"title": "同一件事"})
    same = claim_batch(sc, "same-w", 3)
    assert sorted(r["source_type"] for r in same) == ["discovered", "github_issue"], \
        [dict(r) for r in same]
    sc.close()

    # A manual row can share source_id with an issue, but it is one intention:
    # the issue's claim must not drag it into the batch.
    xc = connect(":memory:")
    enqueue(xc, "github_issue", "cmyyy/wick#8", {"title": "issue"})
    enqueue(xc, "manual", "cmyyy/wick#8", {"title": "手派"})
    only = claim_batch(xc, "mixed-w", 3)
    assert [r["source_type"] for r in only] == ["github_issue"], [dict(r) for r in only]
    alone = claim_batch(xc, "mixed-w", 3)
    assert [r["source_type"] for r in alone] == ["manual"], [dict(r) for r in alone]
    xc.close()

    # manual is always alone, even when three of them are queued together.
    mc = connect(":memory:")
    for n in range(3):
        enqueue(mc, "manual", f"manual-{n}", {"title": f"手派 {n}"})
    seen = []
    for _ in range(3):
        rows = claim_batch(mc, "manual-w", 3)
        assert len(rows) == 1 and rows[0]["source_type"] == "manual", rows
        seen.append(rows[0]["id"])
    assert len(set(seen)) == 3 and claim_batch(mc, "manual-w", 3) == []

    # exclude_sources keeps the paused source out of the batch, and the group
    # follows the first *eligible* row rather than the queue head.
    ec = connect(":memory:")
    enqueue(ec, "manual", "paused-1", {"title": "暂停中"})
    enqueue(ec, "github_issue", "cmyyy/wick#9", {"title": "可以领"})
    rows = claim_batch(ec, "ex-w", 3, exclude_sources=("manual",))
    assert [r["source_type"] for r in rows] == ["github_issue"], [dict(r) for r in rows]
    mc.close()
    bc.close()
    ec.close()

    # Migration: an old database (events without due_at) upgrades in place,
    # keeps its rows claimable, and _migrate stays idempotent across connects.
    import tempfile
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        old_path = Path(td) / "old.db"
        raw = sqlite3.connect(str(old_path))
        raw.executescript("""
            CREATE TABLE events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                dedupe_key  TEXT NOT NULL UNIQUE,
                source_type TEXT NOT NULL,
                source_id   TEXT NOT NULL,
                payload     TEXT NOT NULL DEFAULT '{}',
                status      TEXT NOT NULL DEFAULT 'pending',
                worker_id   TEXT,
                heartbeat_at TEXT,
                attempts    INTEGER NOT NULL DEFAULT 0,
                created_at  TEXT NOT NULL,
                updated_at  TEXT NOT NULL,
                error       TEXT
            );
        """)
        raw.execute("INSERT INTO events (dedupe_key, source_type, source_id, created_at, updated_at) "
                    "VALUES ('legacy','manual','legacy-1',"
                    "'2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')")
        raw.commit()
        raw.close()
        for _ in range(2):  # the second connect runs _migrate again
            c = connect(old_path)
            cols_now = {r["name"] for r in c.execute("PRAGMA table_info(events)")}
            assert "due_at" in cols_now, cols_now
            assert {"cost_usd", "api_calls", "total_tokens"} <= cols_now, cols_now
            legacy = c.execute("SELECT * FROM events WHERE source_id='legacy-1'").fetchone()
            assert legacy is not None, "迁移后旧事件丢了"
            assert legacy["due_at"] is None and legacy["status"] == "pending", dict(legacy)
            # An event from before the upgrade was not priced here; NULL, not 0.
            assert legacy["cost_usd"] is None and legacy["api_calls"] is None, dict(legacy)
            c.close()
        c = connect(old_path)
        claimed = claim_next(c, "legacy-w")
        assert claimed is not None and claimed["source_id"] == "legacy-1", \
            "老库升级后旧事件领不到了"
        c.close()

    # #26 review S4: LOCK is load-bearing, so the self-check has to notice its
    # absence. Nothing else here writes from two threads at once (the heartbeat
    # thread is deliberately kept off the main thread's write windows), so
    # deleting every @locked used to leave --checks all green -- a lock asserted
    # only in a comment. Small on purpose: it must red, not reproduce the
    # reviewer's 3x9x300.
    cc = connect(":memory:")
    THREADS, ROUNDS = 3, 60
    faults: list[BaseException] = []
    ids: list[int] = []

    def hammer(tag: str) -> None:
        try:
            for i in range(ROUNDS):
                did = add_delivery(cc, None, f"{tag}-{i}")
                assert did is not None
                ids.append(did)
                set_meta(cc, f"k:{tag}:{i}", str(i))
        except BaseException as exc:  # noqa: BLE001 - the point is to record it
            faults.append(exc)

    crew = [threading.Thread(target=hammer, args=(f"w{n}",)) for n in range(THREADS)]
    for th in crew:
        th.start()
    for th in crew:
        th.join()
    assert not faults, f"并发写抛异常（{len(faults)} 次，首个）: {faults[0]!r}"
    want = THREADS * ROUNDS
    got = cc.execute("SELECT COUNT(*) c FROM deliveries").fetchone()["c"]
    assert got == want, f"并发写丢了投递：{got} 行，应为 {want}"
    got_meta = cc.execute("SELECT COUNT(*) c FROM meta").fetchone()["c"]
    assert got_meta == want, f"并发写丢了 meta：{got_meta} 行，应为 {want}"
    # lastrowid is read off the connection too: without the lock one insert can
    # report another thread's id, which would make callers target the wrong row.
    assert len(set(ids)) == want, f"并发写拿到重复 id：{len(set(ids))}/{want}"
    cc.close()

    conn.close()
    print("db.py selftest OK: 去重 / 原子领取 / 租约心跳 / 单个 worker 租约（独占、强杀接管、过期接管、释放 fence）/ "
          "claim_batch（按任务身份分组、manual/self_alarm 单跑、只领 pending）/ 状态流转 / 崩溃恢复 / 写路径 fence / "
          "审批去重 / 定时器 due_at / 周期 timer tick（去重、不补跑、dreaming 标记）/ 迁移幂等 / 并发写零丢行零异常（LOCK 在位）")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
