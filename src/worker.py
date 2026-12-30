"""wick worker: single-process consumer of the events table.

One active worker per inbox (upstream advice). Handlers run on their own threads
(#26) so a hung subprocess cannot freeze the queue behind it, but a drain is
capped at MAX_HANDLERS: this is not a parallel executor, it is "one stuck event
must not block the next one". Two runs cannot touch the same files because every
attempt gets its own worktree (sandbox.create). Real parallelism still means
sharding by source_type, not more threads here.

The main thread keeps the two things only it can do: claim the next event, and
give up on an attempt that outlived the slowest run that could still be
legitimate. It does NOT kill that attempt's child: adapter.run owns its
Popen inside subprocess.run, so the worker never has a pid to hand taskkill.
What it can do is stop renewing the lease and put the event back -- the child
still ends on agent's own DEFAULT_TIMEOUT/FIX_TIMEOUT.

Usage:
    python worker.py --once                        # drain the queue, then exit
    python worker.py --repo cmyyy/wick             # resident: poll GitHub + consume
    python worker.py --selftest                    # self-check
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402

# #163: the file `wick init` writes has to land before the imports below, which
# read WICK_MODE / WICK_BATCH_LIMIT from the environment at module level.
config.load()

import db  # noqa: E402
import outbox  # noqa: E402

log = logging.getLogger("wick.worker")

POLL_INTERVAL = 5        # seconds between queue checks
GITHUB_INTERVAL = 60     # seconds between GitHub polls
HEARTBEAT_INTERVAL = 30  # seconds between lease renewals; must stay well under db.LEASE_SECONDS
FIX_MODE = os.environ.get("WICK_MODE", "fix")  # "fix" edits code, "analyze" only reports

# #26 step 1: an attempt runs on its own thread. These numbers are the leash on
# that -- see the module docstring for why the cap is not a pool.
MAX_HANDLERS = 3         # slots: one attempt = a worktree + a host process + up to 12 checks
MAX_ATTEMPTS = 2         # a timeout is retried once, then it becomes terminal
HANDLER_SETTLE = 0.5     # longest the drain waits for a handler before the next claim
WATCHDOG_SLACK = 60      # grace on top of the slowest run that could still be legitimate
HANDLER_BUDGET: float | None = None  # None: derived from agent's constants, see _handler_budget

# #145: one claim may serve several events of the same task identity and settle
# them with one run. The cap is per drain, not a wait-for-more window: claim_batch
# takes what is queued now. A bad value falls back to the default rather than
# stopping work.
try:
    BATCH_LIMIT = max(1, int(os.environ.get("WICK_BATCH_LIMIT", "3")))
except ValueError:
    BATCH_LIMIT = 3

# How long a lease beat stays fresh. Three missed beats is the ticket's rule;
# db.acquire_worker_lease also checks the holder's pid on this host, so a
# force-killed worker does not make the next one wait out this whole window.
WORKER_LEASE_STALE = HEARTBEAT_INTERVAL * 3

# Who holds a claimed event. Recorded in events.worker_id so a second worker can
# tell a live claim from an abandoned one (issue #1).
WORKER_ID = f"{socket.gethostname()}#{os.getpid()}"

# #49: the serve loop leaves one pulse in the existing meta table so `cli.py
# status` can tell a live worker from a dead one. One key, overwritten every
# pass -- no history and no new table. Value: '<worker_id>|<mode>|<iso time>'.
HEARTBEAT_KEY = "worker:heartbeat"
# Seconds a pulse may age before the CLI calls the worker dead. There is no
# process check behind this number: a suspended machine and a killed process
# look the same from here, so the display says "可能已死" rather than "已死".
HEARTBEAT_STALE = 60

# #144: a failure that only reaches the log is invisible -- nobody reads the log
# at 7am. GitHub polling and the worker's own absence each get one
# visible event instead, with the same weight in the queue as real work.
SELF_ALARM = "self_alarm"
# Three consecutive failures, not one: a single hiccup is a hiccup, the third is
# an outage. Counted in memory only -- a restart starts over, because a fresh
# process has no evidence of what the last one saw.
FAIL_ALARM_THRESHOLD = 3
# How old the previous beat must be before the next start calls that worker dead.
# The pulse is every HEARTBEAT_INTERVAL (30s), so an hour is 120 missed beats: a
# normal restart takes seconds and must stay quiet, a taskkill or a power cut is
# measured in hours.
DEAD_ALARM_GAP = 3600
# Last time each external source came back with an answer. Written on success so
# `status` can say how stale the readout is, and the recovery alarm can say what
# the outage covered.
POLL_OK_KEY = "poll:last_ok"

# #52/#270: which phase the running attempts are in. The heartbeat only proves
# the process is alive; the phase list proves it is moving. One meta key holding
# {"attempts": [{event_id, phase, since}, ...]}, upserted per event_id -- no
# events column, because a phase describes only the attempts running right now
# and a column would leave N stale values behind. Same table as HEARTBEAT_KEY.
PHASE_KEY = "worker:phase"
PHASES = ("claim", "prompt", "checks", "approval", "done")
TERMINAL_PHASES = ("done", "failed")
# One global number cannot serve a whole run: 60s flags every prompt (minutes
# long) and 750s never flags a hung check subprocess. prompt's threshold is half
# of agent.FIX_TIMEOUT (750s) -- one real fix run took 1500s, so half is where
# "slow" is worth a look. checks is 300s: the twelve self-checks take ~14s, 300
# is 20x that and still catches a dead child. claim and approval are a few SQL
# statements each. done is the gap between the last write and the event's
# terminal state; anything over a minute there is already the watchdog's case.
PHASE_TIMEOUT = {"claim": 60, "checks": 300, "approval": 60, "done": 60}

# #51 step 2 / #75: today's spend cap. The ledger is always USD because Hermes'
# --usage-file only reports estimated_cost_usd, so a budget written in another
# currency is translated once, here, with a static table. Never fetch rates at
# startup: the budget gate has to keep working when the network does not, and a
# dead network is exactly when an agent tends to loop.
DEFAULT_DAILY_BUDGET = 2.0

# Units of each currency per 1 USD. These drift: a few percent is fine for a cap
# whose job is to stop runaway spend, but not for accounting. Override with
# WICK_FX (CNY:7.25,JPY:150); only reach for a live rate if the budget really
# needs to be precise to the cent.
DEFAULT_FX = {
    "USD": 1.0,
    "CNY": 7.1,
    "EUR": 0.92,
    "JPY": 155.0,
    "HKD": 7.8,
    "GBP": 0.79,
}

# ¥/￥ is shared by CNY and JPY; a bare symbol means CNY here (this project's
# operator), so write "200 JPY" when yen is meant.
SYMBOL_CURRENCY = {"$": "USD", "€": "EUR", "£": "GBP", "¥": "CNY", "￥": "CNY"}

_BUDGET_RE = re.compile(r"^\s*(?P<symbol>[$€£¥￥])?\s*(?P<amount>\d+(?:\.\d+)?)\s*"
                        r"(?P<code>[A-Za-z]{3})?\s*$")


class BudgetConfigError(ValueError):
    """WICK_DAILY_BUDGET / WICK_FX cannot be used; the worker must not start."""


# One warning per (day, cap), not one per pass: a halted worker ticks every few
# seconds, and the same line forever is noise, not a signal.
_budget_announced: tuple[str, float] | None = None


def fx_rates() -> dict[str, float]:
    """DEFAULT_FX plus WICK_FX overrides, in units per 1 USD.

    WICK_FX may also introduce a code DEFAULT_FX does not know; that is the only
    way "15 KRW" becomes valid. Unknown *and* unconfigured is an error, never a
    silent dollar amount.
    """
    rates = dict(DEFAULT_FX)
    raw = os.environ.get("WICK_FX")
    if not raw:
        return rates
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        code, sep, value = entry.partition(":")
        code = code.strip().upper()
        if not sep or not re.fullmatch(r"[A-Z]{3}", code):
            raise BudgetConfigError(f"WICK_FX 条目 {entry!r} 不是 币种:汇率 的形式")
        try:
            rate = float(value)
        except ValueError:
            raise BudgetConfigError(
                f"WICK_FX 里 {code} 的汇率 {value.strip()!r} 不是数字") from None
        if rate <= 0:
            raise BudgetConfigError(f"WICK_FX 里 {code} 的汇率必须大于 0，实际 {rate:g}")
        rates[code] = rate
    return rates


def parse_budget(raw: str, rates: dict[str, float] | None = None) -> dict:
    """Parse WICK_DAILY_BUDGET into {'amount', 'currency', 'rate', 'usd'}.

    Accepted shapes: "2", "2.5 USD", "$3", "¥15", "15 CNY", "200 JPY",
    "100 HKD", "€20 EUR". A bare number keeps its old meaning: dollars.
    A currency that is neither in DEFAULT_FX nor configured through WICK_FX
    raises instead of being read as USD -- treating 15 KRW as $15 would squeeze
    the day's cap to roughly a thousandth of what was meant.
    """
    text = (raw or "").strip()
    m = _BUDGET_RE.match(text)
    if m is None:
        raise BudgetConfigError(
            f"WICK_DAILY_BUDGET={raw!r} 认不出；写法如 2、2.5 USD、$3、¥15、15 CNY")
    amount = float(m.group("amount"))
    code = (m.group("code") or "").upper()
    symbol = m.group("symbol")
    symbol_code = SYMBOL_CURRENCY.get(symbol) if symbol else None
    if symbol_code and code and symbol_code != code:
        raise BudgetConfigError(
            f"WICK_DAILY_BUDGET={raw!r} 的符号和币种不一致："
            f"{symbol} 是 {symbol_code}，却写了 {code}")
    currency = code or symbol_code or "USD"
    rates = DEFAULT_FX if rates is None else rates
    if currency not in rates:
        raise BudgetConfigError(
            f"WICK_DAILY_BUDGET={raw!r} 用了不认识的币种 {currency}；"
            f"支持 {'/'.join(sorted(rates))}，或在 WICK_FX 里配置 {currency} 的汇率")
    rate = rates[currency]
    return {"amount": amount, "currency": currency, "rate": rate, "usd": amount / rate}


def budget_spec() -> dict:
    """WICK_DAILY_BUDGET as a parsed spec; the default is 2 USD."""
    raw = os.environ.get("WICK_DAILY_BUDGET")
    if raw is None or not raw.strip():
        return {"amount": DEFAULT_DAILY_BUDGET, "currency": "USD",
                "rate": 1.0, "usd": DEFAULT_DAILY_BUDGET}
    return parse_budget(raw, fx_rates())


def daily_budget() -> float:
    """The cap from WICK_DAILY_BUDGET, in USD; 2.0 when unset.

    Raises BudgetConfigError when the value names an unknown currency: being
    off by a factor of 1000 is worse than refusing to start.
    """
    return budget_spec()["usd"]


# #283: human approval to keep working today after the cap is hit. The value is
# the date part of db.day_cutoff() for the day that was approved; a stale date
# (yesterday's) simply stops matching and the halt comes back at midnight.
BUDGET_OVERRIDE_KEY = "budget:override"


def budget_state(conn) -> dict:
    """Today's spend against the cap (#51 step 2, #283).

    Both the claim gate and `cli.py status` read this one shape, so the number
    that stops the worker and the number the human sees cannot be computed two
    different ways. Day boundary and ledger query live in db.py because
    `_spend_line` uses the same two. `budget` stays in USD (the ledger's only
    unit); amount/currency are the operator's original words for display.
    `override` means a human approved continuing TODAY (`cli.py budget
    --continue`), which lifts `halted` until the day cutoff changes; the stored
    date is compared with today's cutoff, so yesterday's approval expires on its
    own with no cleanup job.
    """
    cutoff = db.day_cutoff()
    spec = budget_spec()
    spent = float(db.spend_since(conn, cutoff)["cost"] or 0)
    override = db.get_meta(conn, BUDGET_OVERRIDE_KEY) == cutoff[:10]
    return {"cutoff": cutoff, "budget": spec["usd"], "spent": spent,
            "amount": spec["amount"], "currency": spec["currency"],
            "rate": spec["rate"], "halted": (spent >= spec["usd"]) and not override,
            "override": override}


def _announce_budget_halt(conn, state: dict) -> None:
    """Log the halt once per day/cap change, and deliver it as needs_you (#147).

    Repeated ticks stay quiet: the budget is a "stop and look at this" message,
    not a per-pass receipt, so it must reach the chat exactly once per day/cap.
    A DB error costs the message, never the loop -- same rule as the heartbeat.
    """
    global _budget_announced
    key = (state["cutoff"], state["budget"])
    if _budget_announced == key:
        return
    _budget_announced = key
    cap = f"${state['budget']:.2f}"
    if state["currency"] != "USD":
        # Show the operator's words first; the dollar figure alone can round a
        # small foreign cap to $0.00.
        approx = (f"${state['budget']:.2f}" if state["budget"] >= 0.01
                  else f"${state['budget']:.4f}")
        cap = f"{state['currency']} {state['amount']:g}（≈{approx}）"
    log.warning("今日已用 $%.2f 达到上限 %s（超支 $%.2f），暂停领活；明天零点自动恢复",
                state["spent"], cap, state["spent"] - state["budget"])
    try:
        db.add_delivery(conn, None,
                        f"[wick] 预算用完：今日已花 ${state['spent']:.2f}，"
                        f"上限 {cap}。已暂停领活 —— 今天要继续："
                        f"python src/cli.py budget --continue（只管今天）；"
                        f"不操作则明天零点自动恢复。",
                        kind="needs_you")
    except sqlite3.Error as exc:
        log.warning("预算报警没写进投递（下一轮重试）：%s", exc)


def write_heartbeat(conn) -> None:
    """Stamp this serve loop as alive (#49).

    Called once per resident pass. The timestamp is db.now() (UTC, same layout as
    every other stored time) so the reader only has to subtract, and the mode is
    carried here so `status` needs one read rather than a second lookup.
    """
    db.set_meta(conn, HEARTBEAT_KEY, f"{WORKER_ID}|{FIX_MODE}|{db.now()}")


def read_heartbeat(conn) -> dict | None:
    """Last serve-loop pulse as {'worker_id','mode','at'}, or None.

    None covers "never beat" and "unreadable value" alike: this is a health
    readout, so a row written by another build must show up as unknown rather
    than crash `status`. `at` is tz-aware (naive input is read as UTC) because
    the age calculation in cli.py subtracts it from an aware now.
    """
    raw = db.get_meta(conn, HEARTBEAT_KEY)
    if not raw:
        return None
    parts = raw.split("|", 2)
    if len(parts) != 3:
        return None
    worker_id, mode, stamp = parts
    try:
        at = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return {"worker_id": worker_id, "mode": mode, "at": at}


def _parse_phase_entry(value) -> dict | None:
    """One stored attempt entry -> {'event_id','phase','since'}, or None."""
    if not isinstance(value, dict):
        return None
    event_id, phase, stamp = value.get("event_id"), value.get("phase"), value.get("since")
    if isinstance(event_id, bool) or not isinstance(event_id, int):
        return None
    if phase not in PHASES:
        return None
    if not isinstance(stamp, str):
        return None
    try:
        since = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return {"event_id": event_id, "phase": phase, "since": since}


def read_phases(conn) -> list[dict]:
    """Every current attempt phase, oldest stored order.

    New format is {"attempts": [entry, ...]}; the pre-#270 single-dict value is
    accepted as a list of one so an old meta row still renders. Anything
    malformed (not JSON, unknown phase, bad timestamp) is skipped, same degrade
    contract as read_heartbeat(). `since` is tz-aware (naive input is UTC).
    """
    raw = db.get_meta(conn, PHASE_KEY)
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(value, dict):
        return []
    if isinstance(value.get("attempts"), list):
        entries = value["attempts"]
    elif "event_id" in value or "phase" in value or "since" in value:
        entries = [value]
    else:
        return []
    out: list[dict] = []
    seen: set[int] = set()
    for item in entries:
        entry = _parse_phase_entry(item)
        if entry is None or entry["event_id"] in seen:
            continue
        seen.add(entry["event_id"])
        out.append(entry)
    return out


def set_phase(conn, event_id: int, phase: str) -> None:
    """Record which phase one running attempt is in (#52/#270).

    Updates only this event's entry in the list, keeping concurrent attempts
    intact. Terminal phases (done/failed) remove the entry: an ended attempt
    must leave no stale row behind. Rejecting unknown phases here keeps typos
    out of the meta row instead of letting them render as unreadable values.
    """
    if phase not in PHASES and phase not in TERMINAL_PHASES:
        raise ValueError(f"未知阶段：{phase}")
    eid = int(event_id)
    with db.LOCK:
        attempts = read_phases(conn)
        if phase in TERMINAL_PHASES:
            attempts = [a for a in attempts if a["event_id"] != eid]
        else:
            stamp = db.now()
            replaced = False
            updated = []
            for entry in attempts:
                if entry["event_id"] == eid:
                    if not replaced:
                        updated.append({"event_id": eid, "phase": phase, "since": stamp})
                        replaced = True
                else:
                    updated.append(entry)
            if not replaced:
                updated.append({"event_id": eid, "phase": phase, "since": stamp})
            attempts = updated
        payload = {
            "attempts": [
                {"event_id": a["event_id"], "phase": a["phase"],
                 "since": a["since"] if isinstance(a["since"], str)
                 else a["since"].isoformat()}
                for a in attempts
            ]
        }
        db.set_meta(conn, PHASE_KEY, json.dumps(payload, ensure_ascii=False))


def read_phase(conn) -> dict | None:
    """First current attempt as {'event_id','phase','since'}, or None.

    Kept for display readers that showed one phase before #270; None covers
    "never written" and "value not readable" alike.
    """
    phases = read_phases(conn)
    return phases[0] if phases else None


# #52: one warning per (event, phase), not one per pass. A stalled run keeps the
# same phase for minutes; the same line every two seconds is noise, not signal.
# The set is process-lifetime on purpose: the phase names the event, and a new
# attempt/phase gets its own entry, so a real second stall is still reported.
_stall_announced: set[tuple[int, str]] = set()


def warn_if_stalled(conn) -> bool:
    """Log a stalled phase once per (event, phase), for every live attempt.

    A stall is a suspicion, not a verdict: #25 spent 22 minutes on one run and
    was still editing cli.py at minute 21, so a half-automatic judgement would
    kill real work. The only real termination stays with _handler_budget() and
    MAX_ATTEMPTS. Returns True only when this call emitted a warning.
    """
    warned = False
    for phase in read_phases(conn):
        row = conn.execute("SELECT status FROM events WHERE id=?",
                           (phase["event_id"],)).fetchone()
        if row is None or row["status"] != "running":
            continue
        age = max(0.0, (datetime.now(timezone.utc) - phase["since"]).total_seconds())
        limit = phase_timeout(phase["phase"])
        if age <= limit:
            continue
        key = (phase["event_id"], phase["phase"])
        if key in _stall_announced:
            continue
        _stall_announced.add(key)
        log.warning("事件 #%s 的 %s 阶段已经 %ss（超过 %gs 阈值），疑似卡住；只看不杀，"
                    "真正的终止仍交给运行预算与 MAX_ATTEMPTS",
                    phase["event_id"], phase["phase"], int(age), limit)
        warned = True
    return warned


def phase_timeout(phase: str) -> float:
    """Seconds this phase may age before `status` calls it STALLED (#52).

    prompt is derived from agent.FIX_TIMEOUT rather than copied, so changing the
    run timeout moves the "slow" mark with it. Unknown phases never reach here
    (read_phase rejects them); the fallback is claim's threshold.
    """
    if phase == "prompt":
        import agent  # local: worker's selftest must stay free of model deps
        return float(agent.FIX_TIMEOUT) / 2
    return float(PHASE_TIMEOUT.get(phase, PHASE_TIMEOUT["claim"]))



SUPPORTED_SOURCES = ("github_issue", "manual", "followup", "timer")


def handle(conn, event) -> str:
    """Process one event and return the text to deliver.

    A github_issue becomes a real Hermes run. WICK_MODE picks between the two
    modes: "fix" (D4/D5) edits inside a worktree, verifies, then asks for
    approval; "analyze" (D3) only reports a plan. manual and followup carry the
    same prompt fields, so they take the same path. Anything else raises: a
    returned placeholder string used to be read as success and delivered (#76).
    """
    if event["source_type"] == SELF_ALARM:
        # The alarm IS the message (#144): no model run, no worktree, no spend.
        # Routing it through SUPPORTED_SOURCES would hand a health notice to the
        # agent as if it were a task -- the opposite of a visible alarm.
        payload = json.loads(event["payload"] or "{}")
        return payload.get("text") or payload.get("title") or SELF_ALARM

    if event["source_type"] == "dreaming":
        # #290: the maintenance run owns its prompt template and never gets a
        # worktree -- it may only write wick's own memory/progress dirs.
        import agent
        return agent.handle_dreaming(conn, event)

    if event["source_type"] in SUPPORTED_SOURCES:
        # manual is a task I queued by hand (cli.py enqueue, #30); followup is
        # just an event with a due time (#14), its payload title being the task.
        # timer is a due periodic timer turned into an ordinary inbox event
        # (#290). All carry the same prompt fields as an issue, so they take the
        # same path -- otherwise the whole point of queueing them is lost.
        import agent  # local import: keeps --selftest free of model deps
        if FIX_MODE == "analyze":
            return agent.handle_event(conn, event)
        return agent.handle_issue_fix(conn, event)

    raise RuntimeError(
        f"未实现的 source_type：{event['source_type']}"
        f"（source_id={event['source_id']}）"
    )


def handle_batch(conn, events) -> str:
    """One run for one event, or for the batch of one task identity claim_batch
    returned.

    A single event goes through handle() unchanged, so every existing path keeps
    its one-event semantics. A real batch (always >1, always one source_id: the
    same task) is merged into one prompt and one run by agent: the events are
    dispatches of the same work, and re-running the model once per copy is
    exactly the waste #145 is about. Different tasks never share a batch: the
    group is the identity, not the source_type (#162). manual never reaches here
    as a batch -- claim_batch claims it alone.
    """
    if len(events) == 1:
        return handle(conn, events[0])
    if events[0]["source_type"] == "dreaming":
        # Dreaming is a single maintenance run, never a batch prompt.
        return handle(conn, events[0])
    if events[0]["source_type"] not in SUPPORTED_SOURCES:
        # A batch of an unknown source must fail just like a single one: the
        # merged prompt would otherwise run a bogus event as a real task.
        raise RuntimeError(
            f"未实现的 source_type：{events[0]['source_type']}"
            f"（source_id={events[0]['source_id']}）"
        )
    import agent
    if FIX_MODE == "analyze":
        return agent.handle_event_batch(conn, events)
    return agent.handle_issue_fix_batch(conn, events)


def _beat_worker_lease(conn) -> None:
    """Renew the single-worker slot once per resident tick. Never fatal.

    serve() can also be driven directly (tests, embedding), where main() never
    took the slot; no row means "this loop was not asked to hold the lock", so
    there is nothing to renew. A row owned by someone else means this worker was
    presumed dead and taken over: loud line, no crash -- in-flight attempts are
    fenced, so their late writes are already no-ops anyway.
    """
    try:
        holder = db.worker_lease_holder(conn)
        if holder is None:
            return
        if holder != WORKER_ID:
            log.warning("worker 租约已被 %s 接管，本进程不再续约", holder)
            return
        db.heartbeat_worker_lease(conn, WORKER_ID)
    except sqlite3.Error as exc:
        log.warning("worker 租约续约失败（下一轮重试）：%s", exc)


def _refusal_reason(conn, row, detail: dict) -> str | None:
    """Why this approved action must not run, or None when it should.

    Three windows matter, and each has bitten a real flow:

    1. The event must have finished. An approval queued by an attempt that then
       lost its lease arrives while the new attempt is still running; executing
       it would open a PR from the stale worktree.
    2. The approval must belong to the attempt that finished the event.
    3. One event runs at most one approval, otherwise two attempts mean two PRs.
    """
    ev = conn.execute("SELECT status, attempts FROM events WHERE id=?",
                      (row["event_id"],)).fetchone()
    if ev is None:
        return "事件不存在"
    if ev["status"] not in ("done", "failed"):
        return f"事件当前状态是 {ev['status']}，不是已结束——审批来自一个已被回收的尝试"

    want = detail.get("attempts")
    if want is not None and ev["attempts"] != want:
        return f"审批属于 attempt {want}，而事件现在是 attempt {ev['attempts']}"

    earlier = conn.execute(
        "SELECT id FROM approvals WHERE event_id=? AND executed_at IS NOT NULL AND id<?",
        (row["event_id"], row["id"])).fetchone()
    if earlier is not None:
        return f"同一事件已有更早的审批 #{earlier['id']} 执行过（避免重复 PR）"
    return None


def _resume_prompt(row, detail: dict, approved: bool, result: dict | None) -> str:
    """The human answer handed back to the original session (#185)."""
    note = str(detail.get("decision_note") or detail.get("note") or "").strip()
    action = detail.get("action") or row["action"] or "提 PR"
    if approved:
        msg = f"审批 #{row['id']} 已批准：{action} 已执行"
        if result:
            parts = []
            if result.get("url"):
                parts.append(str(result["url"]))
            if result.get("commit"):
                parts.append(f"commit {result['commit']}")
            if parts:
                msg += "（" + "，".join(parts) + "）"
        if note:
            msg += f"\n人给的说明：{note}"
        msg += "\n请接着这个结果收尾。"
    else:
        msg = f"审批 #{row['id']} 被驳回"
        msg += f"（说明：{note}）" if note else "（人没有给说明）"
    return msg


def _resume_job(row, detail: dict, approved: bool,
                result: dict | None = None) -> dict | None:
    """One resume task; None when the approval predates session_id (#183)."""
    sid = detail.get("session_id")
    if not isinstance(sid, str) or not sid.strip():
        return None
    worktree = detail.get("worktree") or None
    return {
        "approval_id": row["id"],
        "event_id": row["event_id"],
        "approved": approved,
        "session_id": sid.strip(),
        "prompt": _resume_prompt(row, detail, approved, result),
        "cwd": worktree,
    }


def _record_resume_usage(conn, job: dict, usage: dict) -> None:
    """Add the resumed run's spend to the same event's cost columns (#51/#185)."""
    if not usage:
        return
    try:
        import agent
        db.add_usage(conn, job["event_id"], **agent._usage_columns(usage))
    except Exception as exc:  # noqa: BLE001 - accounting must not fail the resume
        log.warning("审批 %s 的 resume 用量没记上：%s", job["approval_id"], exc)


def _execute_resume(conn, job: dict) -> bool:
    """Run one resumed session and feed its output back through the normal path.

    Failures become one warning plus one delivery and are never retried; the
    already-executed approval action (or a rejection) is untouched.
    """
    import adapter
    import agent

    log.info("审批 %s resume 会话 %s（cwd=%s）：%s", job["approval_id"],
             job["session_id"], job.get("cwd"), job["prompt"].replace("\n", " "))
    usage: dict = {}
    try:
        text = adapter.resume(job["prompt"], job["session_id"], cwd=job.get("cwd"),
                              timeout=agent.FIX_TIMEOUT, usage=usage)
    except Exception as exc:
        _record_resume_usage(conn, job, usage)
        log.warning("审批 %s 的会话恢复失败（session=%s）：%s",
                    job["approval_id"], job["session_id"], exc)
        if job.get("approved"):
            body = (f"审批 #{job['approval_id']} 的会话恢复失败：{exc}\n"
                    f"审批动作已执行成功，不受影响。")
        else:
            body = f"审批 #{job['approval_id']} 驳回后的会话恢复失败：{exc}"
        try:
            db.add_delivery(conn, job["event_id"], body)
        except Exception as db_exc:  # noqa: BLE001
            log.warning("审批 %s 的恢复失败投递没写进去：%s", job["approval_id"], db_exc)
        return False

    _record_resume_usage(conn, job, usage)
    log.info("审批 %s 会话恢复成功（session=%s）", job["approval_id"], job["session_id"])
    try:
        agent._queue_followup(conn, text)
        ev = conn.execute("SELECT * FROM events WHERE id=?", (job["event_id"],)).fetchone()
        kind = _result_kind(conn, ev) if ev is not None else "needs_you"
        db.add_delivery(conn, job["event_id"], text, kind=kind)
    except Exception as exc:  # noqa: BLE001 - the resume itself already succeeded
        log.warning("审批 %s 的恢复输出后处理失败：%s", job["approval_id"], exc)
        try:
            db.add_delivery(conn, job["event_id"],
                            f"审批 #{job['approval_id']} 的会话已恢复，但输出处理失败：{exc}")
        except Exception:  # noqa: BLE001
            pass
    return True


def _dispatch_resume(conn, job: dict, on_resume) -> None:
    if on_resume is None:
        _execute_resume(conn, job)   # direct callers / selftests: deterministic
    else:
        on_resume(job)               # worker loop: queued into its concurrency slots


def process_approvals(conn, *, on_resume=None) -> int:
    """Carry out approvals the user has granted. Returns how many ran.

    This is the only path that performs irreversible work, and it only ever
    looks at rows a human marked approved. It also refuses approvals that no
    longer describe reality: an attempt that queued an approval and then lost
    its lease must not open a PR from a worktree the next attempt has taken over.

    Human decisions also send the answer back to the original session (#185):
    after a successful action (or for a rejection) a row with `session_id` is
    resumed through the worker's concurrency slots; a failed action and an old
    approval without `session_id` skip resume.
    """
    import actions

    ran = 0
    for row in db.approved_undone(conn):
        detail = json.loads(row["detail"] or "{}")
        detail.setdefault("action", row["action"])

        refusal = _refusal_reason(conn, row, detail)
        if refusal:
            # Recorded as executed-once with the reason, so it is not retried
            # forever and a human can see why nothing happened.
            db.mark_executed(conn, row["id"], error=refusal)
            db.add_delivery(conn, row["event_id"],
                            f"审批 #{row['id']} 未执行：{refusal}")
            log.warning("审批 %s 被拒执行：%s", row["id"], refusal)
            continue

        worktree = Path(detail.get("worktree") or "")
        try:
            result = actions.execute_approval(detail, worktree)
        except Exception as exc:
            db.mark_executed(conn, row["id"], error=str(exc))
            db.add_delivery(conn, row["event_id"],
                            f"批准的动作执行失败（审批 #{row['id']}）：{exc}")
            log.exception("审批 %s 执行失败", row["id"])
            continue
        db.mark_executed(conn, row["id"],
                         extra={"url": result["url"], "commit": result["commit"]})
        # #147: the human already said yes; "PR is open" is progress, not a
        # question. It rides the daily digest instead of pinging on every merge.
        db.add_delivery(conn, row["event_id"],
                        f"已{dict(row)['action']}：{result['url']}\n"
                        f"commit {result['commit']}（审批 #{row['id']} 已执行）",
                        kind="progress")
        log.info("审批 %s 已执行: %s", row["id"], result["url"])
        job = _resume_job(row, detail, True, result)
        if job is not None:
            _dispatch_resume(conn, job, on_resume)
        ran += 1

    for row in db.rejected_undone(conn):
        detail = json.loads(row["detail"] or "{}")
        detail.setdefault("action", row["action"])
        ev = conn.execute("SELECT status, attempts FROM events WHERE id=?",
                          (row["event_id"],)).fetchone()
        if ev is None:
            db.mark_executed(conn, row["id"])
            continue
        if ev["status"] not in ("done", "failed"):
            # Same rule as an approved action: wait until the original attempt
            # has settled, otherwise the resumed session races the running one.
            continue
        want = detail.get("attempts")
        if want is not None and ev["attempts"] != want:
            db.mark_executed(conn, row["id"])
            log.warning("审批 %s 属于 attempt %s，事件已是 %s，跳过驳回后的 resume",
                        row["id"], want, ev["attempts"])
            continue
        # Mark first: a failed resume must not be retried, and the row must not
        # be dispatched twice while the thread is still in flight.
        db.mark_executed(conn, row["id"])
        job = _resume_job(row, detail, False)
        if job is not None:
            _dispatch_resume(conn, job, on_resume)
    return ran


def _renew_lease(conn, event_ids: list[int], stop: threading.Event) -> None:
    """Keep every claim in this attempt alive while handle() runs.

    A batch holds N rows, so each beat renews all of them. A failed beat is not
    fatal: the row just ages, and the run's own finish_event still lands. So the
    try is INSIDE the loop -- one `database is locked` (30s busy timeout, some
    other writer holding the DB) must cost one beat, not the rest of a 25-minute
    run, which would otherwise age into a needless reclaim. Losing ownership
    entirely is only possible if the lease expired and another worker reclaimed
    it -- then the beat is refused and that row is dropped from the beat set.
    """
    ours = list(event_ids)
    while not stop.wait(HEARTBEAT_INTERVAL):
        if not ours:
            return
        for event_id in list(ours):
            try:
                if not db.heartbeat(conn, event_id, WORKER_ID):
                    log.warning("事件 %s 的租约已不属于本 worker，停止心跳", event_id)
                    ours.remove(event_id)
            except sqlite3.Error as exc:  # transient: db busy/closed mid-run, keep trying
                log.warning("事件 %s 心跳失败（下一拍重试）：%s", event_id, exc)


def pause_exclusions(conn) -> tuple[str, ...] | None:
    """Source types to keep out of the claim while paused. The only reader.

    serve() and --once both go through run_once, so the switch is read in exactly
    one place (#38 S2). run_once asks again before every claim, so pressing pause
    mid-drain stops the NEXT manual event without cutting the one already running
    (#38 F2).
    """
    return ("manual",) if db.get_meta(conn, "manual_paused") == "1" else None


def _handler_budget() -> float:
    """How long an attempt may hold a handler slot before the watchdog steps in.

    There is no phase signal yet (#26 step 2), so the only honest bound is the
    slowest a legitimate run can possibly be: one fix run (agent.FIX_TIMEOUT)
    plus the project's self-check suite, where each command may burn a full
    agent.CHECK_TIMEOUT. Anything still running after that is not slow, it is
    stuck -- nothing about a real run can explain it.

    Derived from agent's own constants rather than a copy of the number, so the
    two cannot drift. Imported here, not at module scope, and overridable: the
    self-check sets HANDLER_BUDGET to a few hundred milliseconds to exercise the
    watchdog without waiting out a real budget.
    """
    global HANDLER_BUDGET
    if HANDLER_BUDGET is None:
        import agent  # local import: --selftest overrides the budget and never pays for this
        HANDLER_BUDGET = float(agent.FIX_TIMEOUT + len(agent.CHECKS) * agent.CHECK_TIMEOUT
                               + WATCHDOG_SLACK)
    return float(HANDLER_BUDGET)


def _is_timeout(exc: BaseException) -> bool:
    """True when a failure is a run that outlived its subprocess budget.

    A timeout is an environment problem (network, a slow model), not a verdict on
    the event, so it must not fail the event on the first try. adapter.run
    raises `RuntimeError(...) from subprocess.TimeoutExpired`; handle_event
    re-raises that as-is and handle_issue_fix wraps its report around it with
    `from run_error`, so the original is still on the cause chain. Walking the
    chain, rather than matching the Chinese message, survives someone rewording
    it -- and the self-check pins both shapes.
    """
    seen: set[int] = set()
    node: BaseException | None = exc
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        if isinstance(node, (TimeoutError, subprocess.TimeoutExpired)):
            return True
        node = node.__cause__ or node.__context__
    return False


def _requeue_attempt(conn, ev, note: str) -> bool:
    """Put a timed-out attempt back to pending, fenced on its claim.

    finish_event() only accepts done/failed, and a timeout is neither: the event
    needs another go, not a verdict. Same fence as finish_event (worker_id +
    attempts + still running), so an attempt whose claim already moved on writes
    nothing. The error is recorded rather than cleared: the next attempt needs
    to know why the row came back.
    """
    with db.LOCK:   # one shared connection: an execute/commit pair must not be split
        cur = conn.execute(
            "UPDATE events SET status='pending', worker_id=NULL, heartbeat_at=NULL, "
            "updated_at=?, error=? "
            "WHERE id=? AND worker_id=? AND attempts=? AND status='running'",
            (db.now(), note, ev["id"], WORKER_ID, ev["attempts"]),
        )
        conn.commit()
    return cur.rowcount == 1


def _settle_timeout(conn, ev, note: str) -> None:
    """Where a timed-out attempt lands: retried once, then given up.

    attempts is the counter claim_next already bumps, so "have we tried this
    before" needs no new column. The first timeout is retried because it is far
    more often the environment than the event; the second one stays failed,
    because requeueing forever would turn one bad event into a loop. Nothing is
    delivered on the retry -- a requeue is not news, the eventual verdict is.
    """
    if ev["attempts"] >= MAX_ATTEMPTS:
        if db.finish_event(conn, ev["id"], "failed", WORKER_ID, ev["attempts"], note):
            db.add_delivery(conn, ev["id"],
                            f"处理失败（超时，已试 {ev['attempts']} 次）："
                            f"{ev['source_type']}:{ev['source_id']}\n\n{note}")
            log.warning("事件 %s 第 %s 次处理超时，放弃", ev["id"], ev["attempts"])
        else:
            log.warning("事件 %s 已被回收并转交，丢弃本次超时结果", ev["id"])
        return
    if _requeue_attempt(conn, ev, note):
        log.warning("事件 %s 第 %s 次处理超时，已放回 pending（下一轮重试）",
                    ev["id"], ev["attempts"])
    else:
        log.warning("事件 %s 已被回收并转交，丢弃本次超时结果", ev["id"])


def _start_handler(conn, events, inflight: dict[object, dict]) -> None:
    """Run one attempt (one event or one same-task batch) on its own thread.

    The thread calls handle_batch() and nothing else: it stores its outcome in
    the entry and every write that changes the events' state happens on the main
    thread (_collect). One writer, one place that decides an outcome -- a thread
    that died with an exception can then never look like success.

    The heartbeat moves with the attempt (issue #1, #26): every row in the batch
    has its lease renewed for exactly as long as this thread is alive, or a long
    run would be reclaimed by its own worker looking abandoned.
    """
    primary = events[0]
    stop = threading.Event()
    beat = threading.Thread(target=_renew_lease,
                            args=(conn, [e["id"] for e in events], stop), daemon=True)
    beat.start()
    entry = {
        "ev": primary, "events": events, "stop": stop, "beat": beat,
        "done": threading.Event(), "text": None, "error": None,
        "deadline": time.monotonic() + _handler_budget(),
    }

    def run():
        try:
            entry["text"] = handle_batch(conn, events)
        # BaseException, not Exception: a stub raising SystemExit would otherwise
        # leave text=None and error=None, which _collect can only read as success.
        except BaseException as exc:  # noqa: BLE001 - one bad event must not take the worker down
            log.exception("事件 %s 处理失败", primary["id"])
            entry["error"] = exc
        finally:
            entry["done"].set()

    inflight[primary["id"]] = entry
    threading.Thread(target=run, daemon=True, name=f"handler-{primary['id']}").start()


def _start_resume_handler(conn, job: dict, inflight: dict[object, dict]) -> None:
    """Run one approval resume on its own thread, counting against MAX_HANDLERS.

    Same thread path as an event handler, but it owns no claim and never
    touches the events state machine: the event is already done (#185). The
    job is only removed from the pending list when this starts, so a full set
    of slots leaves it waiting for the next free one.
    """
    entry = {
        "kind": "resume", "job": job, "events": [],
        "done": threading.Event(), "error": None,
        "deadline": time.monotonic() + _handler_budget(),
    }

    def run():
        try:
            _execute_resume(conn, job)
        except BaseException as exc:  # noqa: BLE001 - one bad resume must not take the worker down
            log.exception("审批 %s 的 resume 线程失败", job["approval_id"])
            entry["error"] = exc
        finally:
            entry["done"].set()

    inflight[("resume", job["approval_id"])] = entry
    threading.Thread(target=run, daemon=True, name=f"resume-{job['approval_id']}").start()


def _result_kind(conn, ev) -> str:
    """needs_you vs progress for one settled event (#147).

    Two things need the human *now*: a health alarm (its whole purpose is to be
    seen) and a finished run that queued an approval -- that message is the
    question "open the PR?", and a daily digest would make it a day late.
    Everything else (completion receipts, no-change runs, reports) is progress.
    Coding the rule from what the run produced, not from wording, keeps a
    rewritten notice from silently landing in the digest.
    """
    if ev["source_type"] == SELF_ALARM:
        return "needs_you"
    waiting = conn.execute(
        "SELECT 1 FROM approvals WHERE event_id=? AND status='waiting' "
        "AND executed_at IS NULL LIMIT 1", (ev["id"],)).fetchone()
    return "needs_you" if waiting is not None else "progress"


def _collect(conn, inflight: dict[object, dict]) -> int:
    """Settle every finished handler. Returns how many ended `done`.

    Counting keeps run_once's old contract: a failure is not "processed", and
    only a done event produces a delivery.
    """
    processed = 0
    for eid, entry in list(inflight.items()):
        if not entry["done"].is_set():
            continue
        del inflight[eid]      # free the slot before any write: this tick may claim again
        if entry.get("kind") == "resume":
            job = entry["job"]
            if entry.get("error") is not None:
                log.warning("审批 %s 的 resume 线程异常结束：%s",
                            job["approval_id"], entry["error"])
                try:
                    db.add_delivery(conn, job["event_id"],
                                    f"审批 #{job['approval_id']} 的会话恢复失败："
                                    f"{entry['error']}")
                except Exception:  # noqa: BLE001
                    pass
            continue
        entry["stop"].set()    # the lease thread exits at its next wait
        entry["beat"].join()
        events, error = entry["events"], entry["error"]
        if error is None:
            # One run settled N rows: the same result is each event's result.
            for ev in events:
                if not db.finish_event(conn, ev["id"], "done", WORKER_ID, ev["attempts"]):
                    log.warning("事件 %s 已被回收并转交（attempts=%s），丢弃本次结果",
                                ev["id"], ev["attempts"])
                    continue
                db.add_delivery(conn, ev["id"], entry["text"],
                                kind=_result_kind(conn, ev))
                processed += 1
                log.info("done #%s %s:%s", ev["id"], ev["source_type"], ev["source_id"])
            continue
        if _is_timeout(error):
            for ev in events:
                _settle_timeout(conn, ev, str(error))
            continue
        for ev in events:
            if not db.finish_event(conn, ev["id"], "failed", WORKER_ID, ev["attempts"],
                                   repr(error)):
                log.warning("事件 %s 已被回收并转交，丢弃本次失败结果", ev["id"])
                continue
            # str(exc), not repr: a failed D4 run carries the whole review report.
            db.add_delivery(conn, ev["id"],
                            f"处理失败：{ev['source_type']}:{ev['source_id']}\n\n{error}")
    return processed


def _watchdog(conn, inflight: dict[object, dict]) -> None:
    """Give up on an attempt that outlived every legitimate run.

    This is not the kill the ticket pictured, and the difference is deliberate:
    a tree kill needs the child's pid, and the worker never has one --
    adapter.run calls subprocess.run, which owns its Popen and only hands
    back a TimeoutExpired. Getting a pid in would mean rewriting run onto
    Popen, which is both outside #26 and would break the adapter's own self-check
    (it stubs subprocess.run). So the watchdog gives up on the WAIT instead:
    stop the lease, settle the event per attempts, and let the thread go. Its
    late writes are fenced; the child still ends on agent's own timeouts.

    "The worker never has one" means no reusable pid kill exists in this repo:
    eval/reliability.py:179-186 does run `taskkill /F /T`, but only because its
    own start_worker() got a Popen and kept proc.pid. actions.py:73 and :101 use
    subprocess.run the same way adapter.run does, so they have no pid to
    hand on either. A tree kill here would start from a new Popen, not a shorter
    path through an existing one.

    Freeing the slot is the point. MAX_HANDLERS slots consumed by zombie attempts
    is head-of-line blocking one level up: the queue would stall again after
    three hangs, just later.
    """
    now = time.monotonic()
    for eid, entry in list(inflight.items()):
        if entry["done"].is_set() or now < entry["deadline"]:
            continue
        if entry.get("kind") == "resume":
            job = entry["job"]
            log.error("审批 %s 的 resume 超过 %gs 预算，放弃等待",
                      job["approval_id"], _handler_budget())
            try:
                db.add_delivery(conn, job["event_id"],
                                f"审批 #{job['approval_id']} 的会话恢复超时"
                                f"（超过 {_handler_budget():g}s 预算）")
            except Exception:  # noqa: BLE001
                pass
            del inflight[eid]
            continue
        note = f"单次运行超过 {_handler_budget():g}s 预算，worker 放弃等待"
        log.error("事件 %s %s（子进程仍会按 agent 自己的超时结束）", eid, note)
        for ev in entry["events"]:
            _settle_timeout(conn, ev, note)
        entry["stop"].set()    # no more lease renewal
        del inflight[eid]      # abandon the wait; the thread stays a daemon


def _wait_any(inflight: dict[object, dict], timeout: float) -> None:
    """Block until any in-flight handler finishes, or `timeout` passes.

    Waiting on the handlers rather than sleeping is what keeps a fast attempt
    from paying the tick, and it still gives a running attempt the whole window
    to have its say on the pause switch (#38 F2).
    """
    deadline = time.monotonic() + timeout
    for entry in list(inflight.values()):
        left = deadline - time.monotonic()
        if left <= 0:
            return
        if entry["done"].wait(left):
            return  # something finished: collect it now instead of idling


def run_once(conn, on_tick=None, resumes: list | None = None) -> int:
    """Drain the queue, returning how many events were processed.

    Handlers run on their own threads (#26), so one hung subprocess costs a slot
    rather than the whole queue: this loop keeps claiming, keeps reclaiming stale
    claims, and keeps watching the attempts that outlived their budget.
    MAX_HANDLERS is the leash -- a queue flood must not become a flood of host
    processes, each of which owns a worktree and a model run.

    The drain still ends when nothing is claimable and nothing is in flight, so
    --once and the resident loop both see a settled table instead of threads
    writing after the connection closed.

    on_tick is what serve() passes so the outbox keeps moving while a slow
    handler is still running. It fires on EVERY pass, not only when one settles:
    a hung handler settles nothing, so gating it on `settled` would make the
    drain wait for exactly the hang it is meant to outlive -- and serve() cannot
    do the work itself either, because run_once does not return until the hang
    ends. Every queued delivery (an approval decided elsewhere, a retry coming
    due) would sit for the whole hang: the same head-of-line block, one layer up.
    HANDLER_SETTLE bounds how often this fires, and outbox.drain claims under a
    lease, so an empty pass costs a SELECT.

    Every write after handle() is fenced on the claim. If the lease was reclaimed
    and handed to another worker meanwhile, this attempt's result is superseded:
    drop it -- no delivery, no status change, no approval. Otherwise one recovery
    would deliver the same event twice (issue #1).

    #51 step 2: the daily cap is read immediately before claim_next(), never
    during a run. A run that already started has already spent its money;
    killing it would waste both the spend and the work, and tomorrow's budget
    would not bring the work back. So the event finishes and books its cost
    normally -- today's total may therefore exceed the cap, because the ledger
    records what was spent, not what was allowed. In-flight handlers keep being
    collected; only new claims stop.
    """
    processed = 0
    inflight: dict[object, dict] = {}
    while True:
        # #290: every resident pass turns due timers into ordinary inbox events
        # before claiming, so a timer fires even when the queue was idle.
        db.tick_timers(conn, db.now())
        if resumes:
            while resumes and len(inflight) < MAX_HANDLERS:
                _start_resume_handler(conn, resumes.pop(0), inflight)
        settled = _collect(conn, inflight)
        processed += settled
        _watchdog(conn, inflight)
        if on_tick is not None:
            on_tick()
        if inflight:
            # A crashed worker's claim becomes visible while we are busy, not
            # only when the queue goes quiet: recovery needs no restart.
            db.requeue_stale(conn)
            _wait_any(inflight, HANDLER_SETTLE)
        state = budget_state(conn)
        if state["halted"]:
            _announce_budget_halt(conn, state)
            room = MAX_HANDLERS - len(inflight)
            # #161: a halt stops spending, not the alarms. self_alarm is the
            # "tell the human something broke" source and costs no model run;
            # every other source stays blocked, including one already due.
            alarms = (db.claim_batch(conn, WORKER_ID, min(BATCH_LIMIT, room),
                                     only_sources=(SELF_ALARM,))
                      if room > 0 else [])
            if alarms:
                _start_handler(conn, alarms, inflight)
                continue
            if not inflight:
                return processed
            continue
        room = MAX_HANDLERS - len(inflight)
        evs = (db.claim_batch(conn, WORKER_ID, min(BATCH_LIMIT, room),
                              exclude_sources=pause_exclusions(conn))
               if room > 0 else [])
        if not evs:
            if not inflight:
                return processed
            continue
        _start_handler(conn, evs, inflight)


def _parse_stamp(raw: str | None) -> datetime | None:
    """A stored meta timestamp as a tz-aware datetime; None when unreadable."""
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def read_last_ok(conn, key: str) -> datetime | None:
    """When one external source last succeeded (#144), or None if never."""
    return _parse_stamp(db.get_meta(conn, key))


def _alarm(conn, source_id: str, title: str) -> int | None:
    """Queue one visible self_alarm event; None when that alarm already exists.

    It rides the ordinary queue instead of a direct delivery on purpose: the
    outbox, its retries and its "gave up" state are what already make a message
    arrive. The alarm is a normal event whose payload is its own text; `_result_kind`
    classifies self_alarm as `needs_you` (#147/#158), so no per-event kind is needed.
    """
    event_id, created = db.enqueue(conn, SELF_ALARM, source_id,
                                   {"title": title, "text": title})
    if created:
        log.warning("self_alarm 入队：%s", title)
    return event_id if created else None


class SourceHealth:
    """Consecutive failures of one external source, and the alarm that shows them.

    #144: poll_github and run_scan used to fail into log.exception, which nobody
    reads in the morning. Three failures in a row queue a self_alarm event; the
    first success after that queues the recovery, because "how much did I miss"
    is the other half of an outage.

    The counter lives in memory. A restart starts over, and that is the honest
    reading: a new process has no evidence of what the last one saw.
    """

    def __init__(self, conn, name: str, ok_key: str):
        self.conn = conn
        self.name = name
        self.ok_key = ok_key
        self.fails = 0
        self.alarmed = False
        self.since: str | None = None   # stamp of the first failure in this run

    def record(self, exc: BaseException | None) -> None:
        """Feed one pass: an exception means it failed, None means it answered.

        A DB error inside this bookkeeping costs the alarm, never the worker --
        the same rule write_heartbeat follows, because a locked DB must not turn
        a health readout into a crash loop.
        """
        try:
            if exc is None:
                self._succeeded()
            else:
                self._failed(exc)
        except sqlite3.Error as db_exc:
            log.warning("%s 的健康状态没写进去（下一轮重试）：%s", self.name, db_exc)

    def _succeeded(self) -> None:
        previous = read_last_ok(self.conn, self.ok_key)
        db.set_meta(self.conn, self.ok_key, db.now())
        if self.alarmed:
            base = previous or _parse_stamp(self.since)
            missed = 0.0 if base is None else (
                datetime.now(timezone.utc) - base).total_seconds()
            _alarm(self.conn, f"{self.name}:recovered:{db.now()}",
                   f"{self.name} 恢复了：断线期间漏了 {missed / 3600:.1f} 小时")
        self.fails = 0
        self.alarmed = False
        self.since = None

    def _failed(self, exc: BaseException) -> None:
        self.fails += 1
        if self.since is None:
            self.since = db.now()
        if self.alarmed or self.fails < FAIL_ALARM_THRESHOLD:
            return
        self.alarmed = True
        summary = " ".join(str(exc).split())[:200] or exc.__class__.__name__
        _alarm(self.conn, f"{self.name}:down:{self.since}",
               f"{self.name} 连续失败 {self.fails} 次：{summary}")


def _check_previous_worker(conn) -> int | None:
    """Report the previous worker's death, if it died (#144).

    Nothing can run inside a process that gets taskkilled or loses power, so the
    only code that can notice its death is the next start: this runs once, before
    the loop's first beat overwrites the evidence. Returns the alarm's event id,
    or None when the last beat is recent enough to be a normal restart.
    """
    beat = read_heartbeat(conn)
    if beat is None:
        return None
    gap = (datetime.now(timezone.utc) - beat["at"]).total_seconds()
    if gap <= DEAD_ALARM_GAP:
        return None
    waiting = conn.execute(
        "SELECT COUNT(*) c FROM events WHERE status='pending'").fetchone()["c"]
    title = (f"worker 断了 {gap / 3600:.1f} 小时（上次心跳 "
             f"{beat['at'].strftime('%Y-%m-%d %H:%M:%S')} UTC），"
             f"期间队列里 {waiting} 条没人接")
    return _alarm(conn, f"dead:{beat['at'].isoformat()}", title)


def poll_github(conn, repo: str) -> dict:
    """One GitHub poll, isolated so a network failure cannot kill the worker."""
    from sources import github
    stats = github.poll(conn, repo)
    log.info("poll %s: %s", repo, stats)
    return stats


def serve(conn, interval: int = POLL_INTERVAL, repo: str | None = None,
          github_interval: int = GITHUB_INTERVAL) -> None:
    """Resident loop. Exits cleanly on SIGTERM/SIGINT."""
    stopping = {"flag": False}

    def _stop(signum, _frame):
        log.info("收到信号 %s，准备退出", signum)
        stopping["flag"] = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    n = db.requeue_stale(conn)  # a crashed worker's claim has to age out before it comes back
    if n:
        log.warning("回收了 %s 条心跳超时的事件", n)

    # #144: the previous worker's silence is the one thing only the next start
    # can see. Deliberately before the loop's first beat, which erases it.
    try:
        _check_previous_worker(conn)
    except sqlite3.Error as exc:
        log.warning("检查上次 worker 心跳失败：%s", exc)

    log.info("worker 启动 worker=%s，轮询间隔 %ss，库=%s，仓库=%s",
             WORKER_ID, interval, db.DEFAULT_DB, repo or "(不轮询)")

    # #144: one counter per external source, memory only, so an outage becomes
    # one visible event instead of a log line nobody reads.
    poll_health = SourceHealth(conn, "GitHub 轮询", POLL_OK_KEY)

    def _deliver() -> None:
        """One outbox drain: producing a delivery is not sending it, and a lost
        claim race or a bad row must cost a tick, not the worker."""
        try:
            stats = outbox.drain(conn)
            if any(stats.values()):
                log.info("投递: %s", stats)
        except Exception:
            log.exception("投递出错，下一轮重试")

    # #83: the resident loop's own beat below is only reached between passes.
    # run_once does not return while a handler is in flight (a model run takes
    # minutes), so a long attempt would stop the pulse for its whole duration
    # and `status` would call a healthy worker STALE. _tick rides on_tick, which
    # fires on every drain pass, and rewrites the pulse at most once per half
    # interval so a fast pass costs a clock read rather than a DB write.
    last_beat = {"at": time.monotonic()}

    def _tick() -> None:
        if time.monotonic() - last_beat["at"] >= HEARTBEAT_INTERVAL / 2:
            try:
                write_heartbeat(conn)
                _beat_worker_lease(conn)
                last_beat["at"] = time.monotonic()
            except sqlite3.Error as exc:
                log.warning("写心跳失败（下一轮重试）：%s", exc)
        _deliver()

    next_poll = 0.0
    pending_resumes: list[dict] = []
    while not stopping["flag"]:
        # #49: one beat per resident pass, before the work, so a busy worker is
        # still visibly alive. A failed beat is logged and costs freshness only:
        # never let a locked DB turn the health readout into a crash loop.
        try:
            write_heartbeat(conn)
            _beat_worker_lease(conn)
            last_beat["at"] = time.monotonic()
        except sqlite3.Error as exc:
            log.warning("写心跳失败（下一轮重试）：%s", exc)

        # #52: say it once if a phase outlived its threshold. Display only --
        # no kill, no downgrade; the loop keeps working exactly as before.
        try:
            warn_if_stalled(conn)
        except sqlite3.Error as exc:
            log.warning("检查阶段是否卡住失败（下一轮重试）：%s", exc)

        if repo and time.time() >= next_poll:
            try:
                poll_github(conn, repo)
            except Exception as exc:  # a flaky network must not stop event consumption
                log.exception("GitHub 轮询失败，%ss 后重试", github_interval)
                poll_health.record(exc)
            else:
                poll_health.record(None)
            next_poll = time.time() + github_interval

        ran_actions = process_approvals(conn, on_resume=pending_resumes.append)
        n = run_once(conn, on_tick=_tick, resumes=pending_resumes)
        _deliver()
        if ran_actions:
            continue  # an approved action just produced deliveries; loop straight back
        if n == 0:
            # Idle is when a dead worker's claim becomes visible: reclaim it and
            # loop again instead of sleeping on it. Recovery needs no restart.
            if db.requeue_stale(conn):
                continue
            time.sleep(interval)
    log.info("worker 退出")


# ---------------------------------------------------------------- selftest

def _selftest() -> int:
    """Self-check: full in -> process -> out path, plus dedupe and failure isolation.

    handle() is stubbed for the whole test: the real one would call Hermes.
    """
    global handle, HEARTBEAT_INTERVAL, HEARTBEAT_STALE, HANDLER_BUDGET, HANDLER_SETTLE
    global write_heartbeat, _budget_announced, BATCH_LIMIT, handle_batch
    original = handle
    original_beat = HEARTBEAT_INTERVAL
    original_stale = HEARTBEAT_STALE
    original_heartbeat = write_heartbeat
    original_budget = HANDLER_BUDGET
    original_settle = HANDLER_SETTLE
    original_batch = BATCH_LIMIT
    original_batch_handler = handle_batch
    # The legacy blocks below assert one-event-at-a-time behaviour (pause must
    # bite on the next claim, a failure must not touch its neighbours). They get
    # BATCH_LIMIT=1 so they keep testing exactly that; the batch block near the
    # end turns batching back on and drives claim_batch itself.
    BATCH_LIMIT = 1
    original_daily = os.environ.get("WICK_DAILY_BUDGET")
    original_announced = _budget_announced
    # #89: every stub handler below returns "[test] ...", and run_once/serve both
    # turn that into a delivery row. outbox.send is the last step of the selftest's
    # own path too, so on a dev box with FEISHU_HOME_CHANNEL set every --checks run
    # posted those test strings to a real Feishu chat. One no-op send command at
    # this outermost level covers all eight sites that produce deliveries; removing
    # the platform target as well is a second belt for any path that reads it
    # directly instead of going through WICK_SEND_CMD.
    saved_send_cmd = os.environ.get("WICK_SEND_CMD")
    saved_home_channel = os.environ.get("FEISHU_HOME_CHANNEL")
    os.environ["WICK_SEND_CMD"] = f'"{sys.executable}" -c "pass"'
    os.environ.pop("FEISHU_HOME_CHANNEL", None)
    os.environ["WICK_DAILY_BUDGET"] = "1000"   # budget cases below set their own cap
    _budget_announced = None
    handle = lambda conn, ev: f"[test] 处理了 {ev['source_id']}"
    try:
        conn = db.connect(":memory:")

        # Two real events plus one duplicate.
        db.enqueue(conn, "github_issue", "cmyyy/wick#1", {"title": "断点续跑失败"})
        db.enqueue(conn, "github_issue", "cmyyy/wick#2", {"title": "outbox 节流算错"})
        db.enqueue(conn, "github_issue", "cmyyy/wick#1", {"title": "断点续跑失败"})  # duplicate

        n = run_once(conn)
        assert n == 2, n  # the duplicate never reaches handle()

        rows = conn.execute("SELECT status, COUNT(*) c FROM events GROUP BY status").fetchall()
        assert {r["status"]: r["c"] for r in rows} == {"done": 2}, rows

        deliveries = conn.execute("SELECT body FROM deliveries ORDER BY id").fetchall()
        # #147: a plain completion is progress, so it is parked in meta instead
        # of queued one message per event; drain would otherwise send both.
        assert deliveries == [], deliveries
        assert conn.execute(
            "SELECT COUNT(*) c FROM deliveries WHERE status='queued'"
        ).fetchone()["c"] == 0
        raw_pending = db.get_meta(conn, db.DIGEST_PENDING)
        assert raw_pending is not None, "完成回执没进摘要队列"
        pending = json.loads(raw_pending)
        assert len(pending) == 2, pending
        assert "cmyyy/wick#1" in outbox.digest_message(conn, pending), \
            outbox.digest_message(conn, pending)

        # An empty queue does nothing.
        assert run_once(conn) == 0

        # F2 (#38): pause must bite on the NEXT claim, not on the next outer loop.
        # Reading the switch once per loop let run_once drain the rest of the queue
        # after pause was pressed. Two manual events: the first one presses pause
        # while it runs, the second must stay pending.
        def pause_midway(conn, event):
            db.set_meta(conn, "manual_paused", "1")
            return f"[test] 处理了 {event['source_id']}"

        handle = pause_midway
        db.enqueue(conn, "manual", "pause-1", {"title": "跑到一半被暂停"})
        db.enqueue(conn, "manual", "pause-2", {"title": "下一条该被挡住"})
        assert run_once(conn) == 1
        rows = {r["source_id"]: r for r in conn.execute(
            "SELECT source_id, status, attempts FROM events WHERE source_id LIKE 'pause-%'")}
        assert rows["pause-1"]["status"] == "done", dict(rows["pause-1"])
        assert (rows["pause-2"]["status"], rows["pause-2"]["attempts"]) == ("pending", 0), \
            f"pause 之后的下一条 manual 仍被领走: {dict(rows['pause-2'])}"
        # The parked row is the point of the test, not part of the queue the rest
        # of the selftest drains; delete it and restore the switch.
        conn.execute("DELETE FROM events WHERE source_id='pause-2'")
        db.set_meta(conn, "manual_paused", "0")  # restore for the rest of the selftest
        handle = lambda conn, event: f"[test] 处理了 {event['source_id']}"  # noqa: E731

        # #75: WICK_DAILY_BUDGET may name a currency, but the ledger stays USD.
        # If an unknown code silently falls back to dollars, the KRW case goes
        # red; if the local number is compared as dollars, ¥15 becomes a $15 cap
        # instead of $2.11 and both this block and the gate test below go red.
        saved_fx = os.environ.get("WICK_FX")
        os.environ.pop("WICK_FX", None)
        try:
            for raw, want_usd, want_cur in (
                ("2", 2.0, "USD"),
                ("2.5 USD", 2.5, "USD"),
                ("$3", 3.0, "USD"),
                ("¥15", 15 / 7.1, "CNY"),
                ("15 CNY", 15 / 7.1, "CNY"),
                ("200 JPY", 200 / 155.0, "JPY"),
                ("100 HKD", 100 / 7.8, "HKD"),
                ("€20 EUR", 20 / 0.92, "EUR"),
            ):
                spec = parse_budget(raw, fx_rates())
                assert spec["currency"] == want_cur, (raw, spec)
                assert abs(spec["usd"] - want_usd) < 1e-9, (raw, spec)

            # Default rate: ¥15 is 15/7.1 USD; WICK_FX overrides it per currency.
            os.environ["WICK_DAILY_BUDGET"] = "¥15"
            assert abs(daily_budget() - 15 / 7.1) < 1e-9, daily_budget()
            os.environ["WICK_FX"] = "CNY:10"
            assert abs(daily_budget() - 15 / 10) < 1e-9, daily_budget()
            os.environ["WICK_FX"] = "CNY:10,JPY:150"
            assert abs(parse_budget("200 JPY", fx_rates())["usd"] - 200 / 150) < 1e-9
            os.environ.pop("WICK_FX", None)

            # Unknown + unconfigured currency is an error that names the code.
            try:
                parse_budget("15 KRW", fx_rates())
            except BudgetConfigError as exc:
                assert "KRW" in str(exc), exc
            else:
                raise AssertionError("未知币种 KRW 被静默当成美元了")
            # Configuring the rate is what makes an otherwise unknown code usable.
            os.environ["WICK_FX"] = "KRW:1350"
            assert abs(parse_budget("15 KRW", fx_rates())["usd"] - 15 / 1350) < 1e-9
        finally:
            if saved_fx is None:
                os.environ.pop("WICK_FX", None)
            else:
                os.environ["WICK_FX"] = saved_fx
            os.environ["WICK_DAILY_BUDGET"] = "1000"

        # A ¥15 cap is $2.11, not $15: $2.50 of spend must already halt.
        os.environ["WICK_DAILY_BUDGET"] = "¥15"
        cconn = db.connect(":memory:")
        try:
            with db.LOCK:
                cconn.execute(
                    "INSERT INTO events (dedupe_key, source_type, source_id, payload, "
                    "status, attempts, created_at, updated_at, cost_usd) "
                    "VALUES ('budget-cny-key','followup','budget-cny','{}','done',1,?,?,2.5)",
                    (db.now(), db.now()))
                cconn.commit()
            cstate = budget_state(cconn)
            assert (cstate["currency"], cstate["amount"]) == ("CNY", 15.0), cstate
            assert abs(cstate["budget"] - 15 / 7.1) < 1e-9 and cstate["halted"], cstate
        finally:
            cconn.close()
            os.environ["WICK_DAILY_BUDGET"] = "1000"

        # #51 step 2: daily budget gate. The cap is read immediately before the
        # claim, so a queue below the cap drains, a queue at/over it does not
        # move, and a run that already started is never touched. Move the check
        # after claim_next() and "budget-blocked" flips to done; make the gate
        # settle running events and "budget-run" loses its cost.
        os.environ["WICK_DAILY_BUDGET"] = "0.50"
        handle = lambda conn, event: f"[test] 处理了 {event['source_id']}"  # noqa: E731
        db.enqueue(conn, "followup", "budget-under", {"title": "还没到预算"})
        assert run_once(conn) == 1, "花费低于预算时应该照常领活"

        # Seed today's ledger through the real accounting path: a finished,
        # priced event is what the gate reads.
        seed_id, _ = db.enqueue(conn, "followup", "budget-seed", {"title": "先花掉 0.60"})
        seed = db.claim_next(conn, "budget-seed")
        assert seed is not None and seed["id"] == seed_id, dict(seed or {})
        assert db.record_usage(conn, seed["id"], "budget-seed", seed["attempts"], cost_usd=0.60)
        assert db.finish_event(conn, seed["id"], "done", "budget-seed", seed["attempts"])

        db.enqueue(conn, "followup", "budget-blocked", {"title": "超预算不该被领"})
        import logging
        caught: list[logging.LogRecord] = []

        class _Grab(logging.Handler):
            def emit(self, record):
                caught.append(record)

        grab = _Grab()
        log.addHandler(grab)
        try:
            for _ in range(3):
                assert run_once(conn) == 0, "达到预算后不该再领活"
        finally:
            log.removeHandler(grab)
        row = conn.execute("SELECT status, attempts, worker_id FROM events "
                           "WHERE source_id='budget-blocked'").fetchone()
        assert (row["status"], row["attempts"], row["worker_id"]) == ("pending", 0, None), \
            f"被预算挡下的事件必须仍是 pending 且没被领取: {dict(row)}"
        halts = [r for r in caught if "暂停领活" in r.getMessage()]
        assert len(halts) == 1, f"预算日志该只打一次，实际打了 {len(halts)} 次"
        # #147: a halt is needs_you, so it becomes a delivery row at once --
        # once per day/cap, not once per tick.
        budget_rows = conn.execute(
            "SELECT body FROM deliveries WHERE body LIKE '%预算用完%'").fetchall()
        assert len(budget_rows) == 1, [dict(r) for r in budget_rows]
        assert "暂停领活" in budget_rows[0]["body"], budget_rows[0]["body"]
        assert "python src/cli.py budget --continue" in budget_rows[0]["body"], \
            budget_rows[0]["body"]
        # #283: over the cap is halted; today's approval lifts it and yesterday's
        # expires on its own. The gate itself must honour the approval too --
        # budget_state alone going False would leave the queued event stuck.
        assert budget_state(conn)["halted"] is True
        assert budget_state(conn)["override"] is False
        db.set_meta(conn, BUDGET_OVERRIDE_KEY, db.day_cutoff()[:10])
        ostate = budget_state(conn)
        assert ostate["halted"] is False and ostate["override"] is True, ostate
        assert run_once(conn) == 1, "override 当天应恢复领活"
        db.set_meta(conn, BUDGET_OVERRIDE_KEY, "2000-01-01")
        ystate = budget_state(conn)
        assert ystate["halted"] is True and ystate["override"] is False, ystate
        # It is the parked row the test is about; leaving it pending would let
        # the rest of the selftest drain it once the cap is raised again.
        conn.execute("DELETE FROM events WHERE source_id='budget-blocked'")

        # #161: a halted budget must still claim self_alarm -- that event is how
        # the worker says "something broke", and the message matters most after
        # the spend that broke it. Every other source stays blocked.
        db.enqueue(conn, "github_issue", "budget-halted-issue", {"title": "仍该被挡"})
        db.enqueue(conn, SELF_ALARM, "budget-halted-alarm", {"title": "预算烧完也要报警"})
        assert run_once(conn) == 1, "预算 halted 时 self_alarm 应该被领取"
        halted_rows = {
            r["source_id"]: (r["status"], r["attempts"])
            for r in conn.execute(
                "SELECT source_id, status, attempts FROM events "
                "WHERE source_id IN ('budget-halted-issue','budget-halted-alarm')")
        }
        assert halted_rows["budget-halted-alarm"] == ("done", 1), halted_rows
        assert halted_rows["budget-halted-issue"] == ("pending", 0), halted_rows
        # needs_you is the only kind that writes a deliveries row (#147): its
        # presence proves the alarm skipped the daily digest.
        alarm_delivery = conn.execute(
            "SELECT body FROM deliveries WHERE body LIKE '%处理了 budget-halted-alarm%'"
        ).fetchone()
        assert alarm_delivery is not None, "self_alarm 的投递没进 needs_you 队列"
        conn.execute("DELETE FROM deliveries WHERE body LIKE '%处理了 budget-halted-alarm%'")
        conn.execute("DELETE FROM events WHERE source_id IN "
                     "('budget-halted-issue','budget-halted-alarm')")

        # A run that was already in flight when the cap was crossed finishes and
        # books its cost; only the next claim is refused.
        os.environ["WICK_DAILY_BUDGET"] = "10"
        rconn = db.connect(":memory:")
        try:
            started = threading.Event()
            release = threading.Event()

            def long_run(conn, event):
                if event["source_id"] == "budget-run":
                    started.set()
                    assert release.wait(10), "测试自己等超时了"
                    assert db.record_usage(conn, event["id"], event["worker_id"],
                                           event["attempts"], cost_usd=0.25)
                    return "[test] 预算触发时已经在跑的那条跑完了"
                return f"[test] 处理了 {event['source_id']}"

            def spend_mid_run():
                assert started.wait(10), "那条 run 没开始"
                # Another finished run pushes today's total over the cap while
                # this one is still running. Direct INSERT: enqueue+claim would
                # race the worker for the next pending row.
                with db.LOCK:
                    rconn.execute(
                        "INSERT INTO events (dedupe_key, source_type, source_id, payload, "
                        "status, attempts, created_at, updated_at, cost_usd) "
                        "VALUES ('budget-over-key','followup','budget-over','{}','done',1,?,?,15.0)",
                        (db.now(), db.now()))
                    rconn.commit()
                release.set()

            db.enqueue(rconn, "followup", "budget-run", {"title": "已经在跑"})
            db.enqueue(rconn, "followup", "budget-later", {"title": "触发后不该领"})
            threading.Thread(target=spend_mid_run, daemon=True).start()
            handle = long_run
            assert run_once(rconn) == 1, "已经开始的 run 不该被预算打断"
            run_row = rconn.execute("SELECT status, cost_usd FROM events "
                                    "WHERE source_id='budget-run'").fetchone()
            assert (run_row["status"], run_row["cost_usd"]) == ("done", 0.25), dict(run_row)
            later = rconn.execute("SELECT status, attempts FROM events "
                                  "WHERE source_id='budget-later'").fetchone()
            assert (later["status"], later["attempts"]) == ("pending", 0), dict(later)
            state = budget_state(rconn)
            assert state["halted"] and state["spent"] == 15.25, state
        finally:
            rconn.close()

        # A cap of 0 is the hard stop: even an empty ledger claims nothing.
        os.environ["WICK_DAILY_BUDGET"] = "0"
        zconn = db.connect(":memory:")
        try:
            db.enqueue(zconn, "followup", "budget-zero", {"title": "预算 0 硬停"})
            handle = lambda conn, event: f"[test] 处理了 {event['source_id']}"  # noqa: E731
            assert run_once(zconn) == 0, "预算 0 也必须一条都不领"
            zrow = zconn.execute("SELECT status, attempts FROM events "
                                 "WHERE source_id='budget-zero'").fetchone()
            assert (zrow["status"], zrow["attempts"]) == ("pending", 0), dict(zrow)
        finally:
            zconn.close()
        os.environ["WICK_DAILY_BUDGET"] = "1000"   # open again for the rest of the selftest
        handle = lambda conn, event: f"[test] 处理了 {event['source_id']}"  # noqa: E731

        # Lease (issue #1): while handle() is busy, the heartbeat thread renews the
        # claim, so a second worker starting up mid-run reclaims nothing.
        seen = {}

        def slow(inner_conn, ev):
            seen["before"] = inner_conn.execute(
                "SELECT heartbeat_at FROM events WHERE id=?", (ev["id"],)).fetchone()["heartbeat_at"]
            seen["owner"] = ev["worker_id"]
            time.sleep(1.2)  # long enough to cross a whole-second timestamp boundary
            seen["during"] = inner_conn.execute(
                "SELECT heartbeat_at FROM events WHERE id=?", (ev["id"],)).fetchone()["heartbeat_at"]
            seen["requeued"] = db.requeue_stale(inner_conn)  # a second worker's startup call
            seen["status"] = inner_conn.execute(
                "SELECT status FROM events WHERE id=?", (ev["id"],)).fetchone()["status"]
            return f"[test] 处理了 {ev['source_id']}"

        HEARTBEAT_INTERVAL = 0.05
        handle = slow
        db.enqueue(conn, "manual", "long-1", {"title": "跑得比较久的那条"})
        assert run_once(conn) == 1
        assert seen["owner"] == WORKER_ID, seen
        assert seen["during"] > seen["before"], seen  # beating, not just the claim timestamp
        assert seen["requeued"] == 0 and seen["status"] == "running", seen  # not stolen mid-run
        assert conn.execute(
            "SELECT status FROM events WHERE source_id='long-1'").fetchone()["status"] == "done"

        # End-to-end through the resident loop: serve() -> run_once -> outbox.drain
        # -> a real subprocess that writes the body to a file. The assertions
        # above only prove a delivery is *produced*; delete the drain call from
        # serve() and this block is what goes red.
        # Restore the plain stub: the lease test above replaced handle() with one
        # that sleeps, and this block patches time.sleep to raise to stop the loop.
        # `original` is the real handler (it would call Hermes), so rebuild the stub.
        handle = lambda conn, event: f"[test] 处理了 {event['source_id']}"  # noqa: E731
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            (tmp / "rec.py").write_text(
                "import sys, pathlib\n"
                "pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')\n",
                encoding="utf-8",
            )
            got = (tmp / "got.txt").resolve()
            e2e = db.connect(tmp / "e2e.db")
            try:
                # #147: a completion is progress and stays parked, so the one
                # delivery this test must see sent has to be a needs_you event.
                # A health alarm is exactly that: it is meant to interrupt.
                db.enqueue(e2e, SELF_ALARM, "e2e-1",
                           {"title": "端到端", "text": "[test] 处理了 e2e-1"})
                saved_cmd = os.environ.get("WICK_SEND_CMD")
                saved_sleep = time.sleep
                os.environ["WICK_SEND_CMD"] = (
                    f'"{sys.executable}" "{(tmp / "rec.py").resolve()}" "{got}"')

                class _OneTick(Exception):
                    pass

                def _stop_after_tick(_seconds):  # one tick of the resident loop is enough
                    raise _OneTick

                time.sleep = _stop_after_tick
                try:
                    try:
                        serve(e2e, interval=0)
                    except _OneTick:
                        pass
                finally:
                    time.sleep = saved_sleep
                    if saved_cmd is None:
                        os.environ.pop("WICK_SEND_CMD", None)
                    else:
                        os.environ["WICK_SEND_CMD"] = saved_cmd

                assert got.exists(), "serve() 没把投递发出去（outbox.drain 还在 serve 里吗？）"
                assert got.read_text(encoding="utf-8") == "[test] 处理了 e2e-1", \
                    got.read_text(encoding="utf-8")
                row = e2e.execute(
                    "SELECT status, attempts FROM deliveries ORDER BY id DESC LIMIT 1").fetchone()
                assert (row["status"], row["attempts"]) == ("sent", 1), dict(row)

                # #49: the resident loop must leave a pulse, and it must be the
                # documented '<worker_id>|<mode>|<iso time>' shape. Delete the
                # write_heartbeat() call from serve() -- or the set_meta inside it
                # -- and this block is what goes red; nothing else notices.
                raw = db.get_meta(e2e, HEARTBEAT_KEY)
                assert raw is not None, "serve() 跑过一轮却没写心跳（meta 里没有 heartbeat key）"
                assert raw.count("|") == 2, f"心跳格式不是 id|mode|时间: {raw!r}"
                beat = read_heartbeat(e2e)
                assert beat is not None, f"心跳写了但读不回来: {raw!r}"
                assert beat["worker_id"] == WORKER_ID and beat["mode"] == FIX_MODE, beat
                age = (datetime.now(timezone.utc) - beat["at"]).total_seconds()
                assert 0 <= age < HEARTBEAT_STALE, f"刚写下的心跳就不新鲜（{age:g}s）: {raw!r}"
            finally:
                e2e.close()

        # A failing drain must not take the resident loop down either: this is
        # how a lost claim race used to kill the worker. The next tick still runs.
        stats_calls = {"n": 0}
        real_drain = outbox.drain

        def broken_drain(_conn, **_kw):
            stats_calls["n"] += 1
            raise ValueError("模拟投递异常：sent → sent")

        outbox.drain = broken_drain
        time.sleep = _stop_after_tick
        try:
            try:
                serve(conn, interval=0)  # ValueError must be swallowed inside serve()
            except _OneTick:
                pass
        finally:
            outbox.drain = real_drain
            time.sleep = saved_sleep
        assert stats_calls["n"] >= 1, "serve() 没有调用 outbox.drain"

        # #83: 长任务跑着的时候心跳不能停。run_once 在 handler 结束前不返回，
        # serve() 循环体开头那一拍撑不过一次长跑（一次模型运行要几分钟），
        # 所以 _tick 挂在 on_tick 上，趁 drain 的每一轮补拍。两个心跳常量压到
        # 毫秒级、替身 handler 睡 0.15s（约 3 个周期），这个用例只花 0.15s，
        # 不真睡一分钟。on_tick 每轮 drain 才触发一次，而 HANDLER_SETTLE 默认
        # 0.5s：不压小它，0.15s 的 handler 跑着时一轮都轮不到，补拍无从谈起。
        beat_before = HANDLER_SETTLE
        HEARTBEAT_INTERVAL, HEARTBEAT_STALE = 0.05, 0.15
        HANDLER_SETTLE = 0.01
        real_sleep = time.sleep
        beat_times: list[float] = []
        drain_times: list[float] = []
        window: list[tuple[float, float | None]] = []
        drain_orig = outbox.drain

        def counting_drain(inner_conn, **kw):
            drain_times.append(time.monotonic())
            return drain_orig(inner_conn, **kw)

        def counting_beat(conn):
            original_heartbeat(conn)
            beat_times.append(time.monotonic())

        def napping(conn, event):
            window.append((time.monotonic(), None))
            real_sleep(0.15)
            window[-1] = (window[-1][0], time.monotonic())
            return f"[test] 处理了 {event['source_id']}"

        class _Idle(Exception):
            pass

        def _stop_on_idle(_seconds):
            raise _Idle  # only the resident loop falls through to time.sleep()

        hb = db.connect(":memory:")
        write_heartbeat = counting_beat
        outbox.drain = counting_drain
        handle = napping
        time.sleep = _stop_on_idle
        try:
            db.enqueue(hb, "manual", "beat-1", {"title": "长跑期间心跳"})
            try:
                serve(hb, interval=0)
            except _Idle:
                pass
        finally:
            time.sleep = real_sleep
            write_heartbeat = original_heartbeat
            outbox.drain = drain_orig
            HANDLER_SETTLE = beat_before
            HEARTBEAT_STALE = original_stale

        assert len(beat_times) >= 2, f"心跳只写了 {len(beat_times)} 次（至少要有 2 次）: {beat_times}"
        beat_row = read_heartbeat(hb)
        assert beat_row is not None and beat_row["worker_id"] == WORKER_ID, beat_row
        assert window, "替身 handler 没跑起来"
        start, end = window[0]
        stop = end if end is not None else start
        during = [t for t in beat_times if start < t < stop]
        passes = [t for t in drain_times if start < t < stop]
        assert len(during) >= 2, (
            f"handler 跑着的时候没补拍：整段心跳 {len(beat_times)} 次，长跑窗口内 {len(during)} 次")
        assert len(passes) >= 3, f"长跑窗口内 drain 只跑了 {len(passes)} 轮，测不出节流"
        assert len(during) <= len(passes) - 2, (
            f"节流失效：{len(passes)} 轮 drain 写了 {len(during)} 次心跳，等于每轮都写")
        gaps = [b - a for a, b in zip(during, during[1:])]
        assert min(gaps) >= HEARTBEAT_INTERVAL / 2 * 0.8, (
            f"节流没生效：窗口内心跳最小间隔 {min(gaps):.3f}s，应不小于半周期 "
            f"{HEARTBEAT_INTERVAL / 2:.3f}s")
        hb.close()


        # Failure isolation: a raising handle() marks the event failed, still emits a
        # delivery, and leaves the worker running.
        def boom(_conn, _event):
            raise RuntimeError("模拟处理失败")

        handle = boom
        db.enqueue(conn, "manual", "fail-1", {"title": "会失败的那条"})
        assert run_once(conn) == 0  # failures do not count as processed

        failed = conn.execute("SELECT status, error FROM events WHERE source_id='fail-1'").fetchone()
        assert failed["status"] == "failed" and "模拟处理失败" in failed["error"], dict(failed)
        assert conn.execute(
            "SELECT COUNT(*) c FROM deliveries WHERE body LIKE '处理失败%'"
        ).fetchone()["c"] == 1

        # #76: an unimplemented source_type used to return a "[占位]" string.
        # _collect reads any returned string as success, so the event ended
        # `done` and the placeholder itself was delivered. It must raise instead;
        # the failure path then names the type in both the row and the delivery.
        handle = original
        fake_bogus = {"id": 9999, "source_type": "bogus", "source_id": "bogus-direct",
                      "payload": "{}", "attempts": 1, "worker_id": "w"}
        try:
            original(conn, fake_bogus)
        except RuntimeError as exc:
            assert "bogus" in str(exc) and "bogus-direct" in str(exc), exc
        else:
            raise AssertionError("未实现的 source_type 没有抛异常")

        db.enqueue(conn, "bogus", "bogus-1", {"title": "没人实现的任务"})
        assert run_once(conn) == 0, "未实现的 source_type 不该算处理成功"
        row = conn.execute("SELECT status, error FROM events "
                           "WHERE source_id='bogus-1'").fetchone()
        assert row["status"] == "failed" and "bogus" in (row["error"] or ""), dict(row)
        fail_body = conn.execute(
            "SELECT body FROM deliveries WHERE event_id="
            "(SELECT id FROM events WHERE source_id='bogus-1')").fetchone()
        assert fail_body is not None and "bogus" in fail_body["body"], fail_body

        # followup is "an event with a due time" (#14), its payload title being
        # the task itself, so it takes the same agent path as a manual event.
        # The agent entry points are replaced: dispatch is what is under test.
        import agent as agentmod
        real_agent_event, real_agent_fix = agentmod.handle_event, agentmod.handle_issue_fix
        seen_run: list[str] = []

        def fake_analyze(_conn, ev):
            seen_run.append(f"analyze:{ev['source_id']}")
            return "[替身] 分析完成"

        def fake_fix(_conn, ev):
            seen_run.append(f"fix:{ev['source_id']}")
            return "[替身] 修改完成"

        agentmod.handle_event, agentmod.handle_issue_fix = fake_analyze, fake_fix
        try:
            db.enqueue(conn, "followup", "fu-1",
                       {"title": "复查 D9 可靠性验收的三条硬指标"})
            assert run_once(conn) == 1, "followup 应该走 agent 路径并算处理成功"
        finally:
            agentmod.handle_event, agentmod.handle_issue_fix = real_agent_event, real_agent_fix
        row = conn.execute("SELECT status FROM events WHERE source_id='fu-1'").fetchone()
        assert row["status"] == "done", dict(row)
        # #147: a completion is progress now, so the text is parked, not queued.
        parked = json.loads(db.get_meta(conn, db.DIGEST_PENDING) or "[]")
        fu_entry = [e for e in parked if e.get("body", "").startswith("[替身]")]
        assert fu_entry, parked
        want_path = f"{'analyze' if FIX_MODE == 'analyze' else 'fix'}:fu-1"
        assert seen_run == [want_path], f"followup 没走到 agent 的 {want_path} 路径: {seen_run}"

        # Neither branch may leave a placeholder in the outbox: that is the
        # artifact that made a never-implemented task look delivered.
        assert conn.execute("SELECT COUNT(*) c FROM deliveries "
                            "WHERE body LIKE '[占位]%'").fetchone()["c"] == 0, \
            "占位文本被当成投递内容了"
        handle = lambda conn, event: f"[test] 处理了 {event['source_id']}"  # noqa: E731

        # #290: the worker loop ticks due timers before claiming, so a due
        # periodic timer becomes an ordinary inbox event and is processed in the
        # same pass. Missing this call leaves the timer stuck forever.
        saved_now = db.now
        fixed_now = "2099-01-01T12:00:00+00:00"
        db.now = lambda: fixed_now
        try:
            tcur = conn.execute(
                "INSERT INTO timers (every_s, due_at, payload, created_at) VALUES (?,?,?,?)",
                (3600, "2099-01-01T11:00:00+00:00",
                 json.dumps({"title": "每小时巡检"}, ensure_ascii=False), fixed_now))
            conn.commit()
            timer_id = tcur.lastrowid
            assert run_once(conn) == 1, "到期的 timer 没被 worker tick 变成事件并处理"
        finally:
            db.now = saved_now
        trow = conn.execute("SELECT * FROM timers WHERE id=?", (timer_id,)).fetchone()
        assert trow["due_at"] == "2099-01-01T13:00:00+00:00", dict(trow)
        timer_ev = conn.execute(
            "SELECT * FROM events WHERE source_type='timer'").fetchone()
        assert timer_ev is not None and timer_ev["status"] == "done", dict(timer_ev or {})

        # timer / dreaming dispatch: timer takes the generic agent path; dreaming
        # goes to its dedicated handler (never the worktree fix path).
        dream_seen: list[str] = []

        def fake_dream(_conn, ev):
            dream_seen.append(ev["source_id"])
            return "[替身] dreaming 完成"

        real_dream = agentmod.handle_dreaming
        saved_handle_dispatch = handle
        handle = original
        agentmod.handle_event, agentmod.handle_issue_fix = fake_analyze, fake_fix
        agentmod.handle_dreaming = fake_dream
        try:
            db.enqueue(conn, "timer", "timer-dispatch-1", {"title": "定时巡检"})
            seen_run.clear()
            assert run_once(conn) == 1, "timer 事件没被处理"
            want_timer = f"{'analyze' if FIX_MODE == 'analyze' else 'fix'}:timer-dispatch-1"
            assert seen_run == [want_timer], f"timer 没走通用 agent 路径: {seen_run}"
            db.enqueue(conn, "dreaming", "dream-1", {"title": "dreaming"})
            assert run_once(conn) == 1, "dreaming 事件没被处理"
            assert dream_seen == ["dream-1"], f"dreaming 没走专属 handler: {dream_seen}"
        finally:
            handle = saved_handle_dispatch
            agentmod.handle_event, agentmod.handle_issue_fix = real_agent_event, real_agent_fix
            agentmod.handle_dreaming = real_dream

        # Issue #1 缺陷1（worker 端）：交付前租约被回收并转交，本次结果必须整体丢弃。
        # 心跳间隔调大，下面的人为回收才不会被心跳线程抢回去。
        HEARTBEAT_INTERVAL = 3600
        stale_ts = (datetime.now(timezone.utc)
                    - timedelta(seconds=db.LEASE_SECONDS + 60)).isoformat(timespec="seconds")

        def steal(inner_conn, ev):
            """模拟另一台 worker 接手：本 worker 停拍 -> 租约超时 -> 被别人领走。"""
            # Hand-written SQL needs the connection lock too: the main thread and
            # every heartbeat thread commit on this same connection.
            with db.LOCK:
                inner_conn.execute("UPDATE events SET heartbeat_at=? WHERE id=?",
                                   (stale_ts, ev["id"]))
                inner_conn.commit()
            db.requeue_stale(inner_conn)
            thief = db.claim_next(inner_conn, "worker-B")
            assert thief is not None and thief["id"] == ev["id"], dict(thief or {})
            return "[test] A 的迟到结果"

        def deliveries(inner_conn) -> int:
            return inner_conn.execute("SELECT COUNT(*) c FROM deliveries").fetchone()["c"]

        handle = steal
        db.enqueue(conn, "manual", "stolen-1", {"title": "被抢走的那条"})
        before = deliveries(conn)
        assert run_once(conn) == 0, "被转交的事件不该算本 worker 处理成功"
        row = conn.execute("SELECT status, worker_id, attempts, error FROM events "
                           "WHERE source_id='stolen-1'").fetchone()
        assert (row["status"], row["worker_id"], row["attempts"]) == ("running", "worker-B", 2), dict(row)
        assert row["error"] is None, dict(row)
        assert deliveries(conn) == before, "迟到的成功结果被投递了"

        # 迟到的是失败结果也一样：不覆盖新 worker 的状态、不投递。
        def steal_then_fail(inner_conn, ev):
            steal(inner_conn, ev)
            raise RuntimeError("A 迟到的失败")

        handle = steal_then_fail
        db.enqueue(conn, "manual", "stolen-2", {"title": "被抢走后失败的那条"})
        before = deliveries(conn)
        assert run_once(conn) == 0
        row = conn.execute("SELECT status, worker_id, error FROM events "
                           "WHERE source_id='stolen-2'").fetchone()
        assert row["status"] == "running" and row["worker_id"] == "worker-B", dict(row)
        assert row["error"] is None, dict(row)
        assert deliveries(conn) == before, "迟到的失败结果被投递了"

        # Issue #1 缺陷2：一次心跳抛错不能把心跳线程打死（一次 DB 抖动 = 全程不心跳）。
        HEARTBEAT_INTERVAL = 0.05
        beats = {"n": 0}
        real_beat = db.heartbeat

        def flaky_beat(inner_conn, event_id, worker_id):
            beats["n"] += 1
            if beats["n"] == 1:
                raise sqlite3.OperationalError("database is locked")
            return real_beat(inner_conn, event_id, worker_id)

        def slow_after_blip(inner_conn, ev):
            time.sleep(1.2)  # 第一拍炸掉之后，线程还得继续拍
            return "[test] 心跳抖动后仍在拍"

        db.heartbeat = flaky_beat
        try:
            handle = slow_after_blip
            db.enqueue(conn, "manual", "flaky-1", {"title": "心跳抖了一下"})
            assert run_once(conn) == 1
        finally:
            db.heartbeat = real_beat
        assert beats["n"] >= 3, f"心跳线程在第一次报错后就退出了: {beats}"
        assert conn.execute("SELECT status FROM events WHERE source_id='flaky-1'"
                            ).fetchone()["status"] == "done"

        # #26: one hung handler must not hold the queue. Five events, the first one
        # blocks; the assertion reads a snapshot taken WHILE it is still running, not
        # an after-the-fact inference. Put the serial loop back and this cannot pass:
        # run_once would sit in the latch wait until it expired.
        HEARTBEAT_INTERVAL = 3600   # this measures the queue, not the lease: no beats, no reclaim
        HANDLER_SETTLE = 0.05
        HANDLER_BUDGET = 30         # budget wide open: the watchdog is the next block's job
        latch = threading.Event()
        live = {"now": 0, "peak": 0}
        tally = threading.Lock()

        def hol(inner_conn, ev):
            with tally:
                live["now"] += 1
                live["peak"] = max(live["peak"], live["now"])
            try:
                if ev["source_id"] == "hol-1":
                    latch.wait(60)
                else:
                    time.sleep(0.5)
                return f"[test] 处理了 {ev['source_id']}"
            finally:
                with tally:
                    live["now"] -= 1

        for i in range(1, 6):
            db.enqueue(conn, "followup", f"hol-{i}", {"title": f"队头阻塞 {i}"})
        snapshot: dict[str, str] = {}

        def probe(inner_conn):
            time.sleep(1.0)  # the two 0.5s handlers are long done, hol-1 still blocks
            with db.LOCK:
                snapshot.update({r["source_id"]: r["status"] for r in inner_conn.execute(
                    "SELECT source_id, status FROM events WHERE source_id LIKE 'hol-%'")})
            latch.set()

        threading.Thread(target=probe, args=(conn,), daemon=True).start()
        handle = hol
        assert run_once(conn) == 5, "卡死的那条结束后，其余四条也该完成"
        assert live["peak"] == MAX_HANDLERS, f"并发峰值 {live['peak']}，上限 {MAX_HANDLERS}"
        assert snapshot.get("hol-1") == "running", f"卡死那条当时不该结束: {snapshot}"
        assert snapshot.get("hol-2") == "done" and snapshot.get("hol-3") == "done", \
            f"卡死那条还在跑时，后两条没完成: {snapshot}"

        # #26 review S1: the drain has to move DURING the hang, not when it ends.
        # A delivery that becomes due while a handler is hung -- an approval decided
        # in the panel, a retry coming due -- used to wait for the whole hang: with
        # `if settled and on_tick`, a hang settles nothing, so on_tick never fired
        # (path A); and serve() cannot reach its own _deliver() either, because
        # run_once does not return until the hang ends (path B). Restore the old
        # condition and this block goes red instead of the worker stalling outbox.
        s1_hang = threading.Event()
        s1_drained: list[tuple[str, str]] = []

        def s1_target(conn, event):
            if event["source_id"] == "s1-hang":
                s1_hang.wait(60)
            return f"[test] 处理了 {event['source_id']}"

        hang_id, _ = db.enqueue(conn, "followup", "s1-hang", {"title": "卡死在跑的那条"})

        def s1_add_mid_hang() -> None:
            give_up = time.monotonic() + 5.0
            while time.monotonic() < give_up:  # only once the hang is really running
                with db.LOCK:
                    now_status = conn.execute("SELECT status FROM events WHERE id=?",
                                              (hang_id,)).fetchone()["status"]
                if now_status == "running":
                    break
                time.sleep(0.01)
            db.add_delivery(conn, hang_id, "[test] 卡死期间排队的投递")
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not any("卡死期间排队" in b for b, _ in s1_drained):
                time.sleep(0.02)  # give the drain its tick
            s1_hang.set()         # release only after the drain had its chance

        def s1_send(body: str, channel: str = "feishu") -> None:
            with db.LOCK:  # status at the instant of the send, not afterwards
                status = conn.execute("SELECT status FROM events WHERE id=?",
                                      (hang_id,)).fetchone()["status"]
            s1_drained.append((body, status))

        threading.Thread(target=s1_add_mid_hang, daemon=True).start()
        handle = s1_target
        assert run_once(conn, on_tick=lambda: outbox.drain(conn, send_fn=s1_send)) == 1
        assert any("卡死期间排队" in b for b, _ in s1_drained), \
            "卡死期间排队的投递一直没被 drain：on_tick 又被 settled 挡住了"
        sent_status = [st for b, st in s1_drained if "卡死期间排队" in b][0]
        assert sent_status == "running", \
            f"投递等到卡死那条结束才发出去（发送时事件状态 {sent_status}）"

        # #26 task 2: a subprocess timeout is not a verdict on the event. First timeout
        # retries (pending), second one fails -- otherwise one network/model hiccup
        # pins the event as failed and a human has to run `cli.py retry`.
        HANDLER_SETTLE = 0.02
        HANDLER_BUDGET = 0.3        # squeeze "over budget" into 300ms so this check runs fast
        second_attempt = {}

        def timeout_once(inner_conn, ev):
            if ev["attempts"] == 1:
                raise subprocess.TimeoutExpired("host", 900)
            second_attempt.update(dict(inner_conn.execute(
                "SELECT status, attempts, error FROM events WHERE id=?", (ev["id"],)).fetchone()))
            return "[test] 第二次尝试成功"

        handle = timeout_once
        db.enqueue(conn, "followup", "timeout-1", {"title": "超时后重试成功"})
        assert run_once(conn) == 1
        row = conn.execute("SELECT status, attempts FROM events "
                           "WHERE source_id='timeout-1'").fetchone()
        assert (row["status"], row["attempts"]) == ("done", 2), dict(row)
        # The requeue left a note: the next attempt and the panel need to know why.
        assert second_attempt.get("status") == "running" and second_attempt.get("error"), \
            f"回 pending 时没留下原因: {second_attempt}"
        assert "timed out" in second_attempt["error"] or "超时" in second_attempt["error"], \
            second_attempt

        def always_timeout(_inner_conn, _ev):
            raise subprocess.TimeoutExpired("host", 900)

        handle = always_timeout
        db.enqueue(conn, "followup", "timeout-2", {"title": "两次超时后放弃"})
        sent_before = conn.execute("SELECT COUNT(*) c FROM deliveries").fetchone()["c"]
        assert run_once(conn) == 0  # 放弃不是「处理成功」
        row = conn.execute("SELECT status, attempts FROM events "
                           "WHERE source_id='timeout-2'").fetchone()
        assert (row["status"], row["attempts"]) == ("failed", 2), dict(row)
        # Exactly one delivery: a requeue is not news, the terminal verdict is.
        delivered = conn.execute("SELECT COUNT(*) c FROM deliveries").fetchone()["c"]
        assert delivered == sent_before + 1, f"两次超时后放弃该有 1 条失败投递，实际 {delivered - sent_before}"

        # Watchdog: neither returns nor raises (a grandchild holding the pipes blocks
        # even subprocess.run's own timeout). It has to give the slot back, or three
        # zombies reproduce the same stall one level up.
        never = threading.Event()
        stuck_seen = {}

        def stuck(inner_conn, ev):
            if ev["attempts"] == 2:
                stuck_seen.update(dict(inner_conn.execute(
                    "SELECT status, error FROM events WHERE id=?", (ev["id"],)).fetchone()))
            never.wait(30)   # never returns
            return "[test] 不该走到这里"

        handle = stuck
        db.enqueue(conn, "followup", "stuck-1", {"title": "永远不返回的那条"})
        assert run_once(conn) == 0
        row = conn.execute("SELECT status, attempts, error FROM events "
                           "WHERE source_id='stuck-1'").fetchone()
        assert (row["status"], row["attempts"]) == ("failed", 2), dict(row)
        assert "预算" in (row["error"] or ""), dict(row)
        assert "预算" in (stuck_seen.get("error") or ""), f"第一次超预算时没回 pending: {stuck_seen}"
        never.set()   # release both abandoned threads; the connection closes below
        time.sleep(0.05)

        # Both wrappings agent.py produces must be recognised: handle_event re-raises
        # as-is, handle_issue_fix wraps its report around it (`from run_error`). Miss
        # the second and the fix path goes back to failing on the first timeout.
        cause = subprocess.TimeoutExpired("host", 900)
        direct = RuntimeError("宿主运行超时（900s）")
        direct.__cause__ = cause
        wrapped = RuntimeError("报告……")
        wrapped.__cause__ = direct
        assert _is_timeout(direct) and _is_timeout(wrapped), "超时原因链走不到"
        assert not _is_timeout(RuntimeError("宿主退出码 1: boom"))
        assert not _is_timeout(ValueError("随便一个别的错"))

        # Issue #1 缺陷5：--once 也要做崩溃恢复（演示和调试都走这个入口）。
        with tempfile.TemporaryDirectory() as td:
            once_db = Path(td) / "once.db"
            c2 = db.connect(once_db)
            # followup now takes the real agent path (#76), so a plain --once
            # subprocess would call a model. Run the child in analyze mode against
            # a stub host and a temp progress dir: this case is about --once
            # recovering a stale claim, and it must not reach a real model.
            db.enqueue(c2, "followup", "stale-once", {"title": "崩溃遗留的那条"})
            c2.execute("UPDATE events SET status='running', worker_id='dead-worker', "
                       "heartbeat_at=?, attempts=1 WHERE source_id='stale-once'", (stale_ts,))
            c2.commit()
            c2.close()  # the crashed worker's connection is gone; only the row remains
            stub = Path(td) / ("fake-host.cmd" if os.name == "nt" else "fake-host")
            if os.name == "nt":
                with stub.open("w", encoding="ascii", newline="") as fh:
                    fh.write("@echo off" + os.linesep)
                    fh.write("echo fake host ok" + os.linesep)
            else:
                with stub.open("w", encoding="utf-8", newline="") as fh:
                    fh.write("#!/bin/sh" + os.linesep)
                    fh.write("echo 'fake host ok'" + os.linesep)
                stub.chmod(0o755)
            child_env = {**os.environ, "WICK_MODE": "analyze",
                         agentmod.adapter.ADAPTER.BIN_ENV: str(stub),
                         "WICK_PROGRESS_DIR": str(Path(td) / "progress"),
                         # A no-op send: this case is about the claim, and the
                         # selftest must not put a message on a real channel.
                         "WICK_SEND_CMD": f'"{sys.executable}" -c "pass"'}
            p = subprocess.run(
                [sys.executable, str(Path(__file__).parent / "worker.py"),
                 "--once", "--db", str(once_db)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
                env=child_env,
            )
            assert p.returncode == 0, (p.stdout, p.stderr)
            assert "处理了 1 条事件" in p.stdout, p.stdout + p.stderr

        # pause 是逃逸阀，--once 也得认它，否则调试时一个手滑就把挡住的活放出来了。
        with tempfile.TemporaryDirectory() as td:
            pdb = Path(td) / "paused.db"
            c3 = db.connect(pdb)
            db.enqueue(c3, "manual", "paused-1", {"title": "暂停期间不该被领"})
            db.set_meta(c3, "manual_paused", "1")
            c3.commit()
            c3.close()
            p = subprocess.run(
                [sys.executable, str(Path(__file__).parent / "worker.py"),
                 "--once", "--db", str(pdb)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
            )
            assert p.returncode == 0, (p.stdout, p.stderr)
            # S1 (#38): "处理了 0 条事件" is also what a run that FAILED prints
            # (processed only counts done events), so it cannot tell "pause blocked
            # it" from "it ran and broke". Ask the DB instead: the row is still
            # pending, never claimed (attempts=0), and no approval or delivery was
            # produced.
            chk = db.connect(pdb)
            try:
                row = chk.execute("SELECT status, attempts, worker_id FROM events "
                                  "WHERE source_id='paused-1'").fetchone()
                assert (row["status"], row["attempts"], row["worker_id"]) == \
                    ("pending", 0, None), dict(row)
                assert chk.execute("SELECT COUNT(*) c FROM approvals").fetchone()["c"] == 0, \
                    "暂停期间不该写审批"
                assert chk.execute("SELECT COUNT(*) c FROM deliveries").fetchone()["c"] == 0, \
                    "暂停期间不该投递（失败也不该投递）"
            finally:
                chk.close()

        conn.close()
    finally:
        handle = original
        handle_batch = original_batch_handler
        BATCH_LIMIT = original_batch
        HEARTBEAT_INTERVAL = original_beat
        HEARTBEAT_STALE = original_stale
        write_heartbeat = original_heartbeat
        HANDLER_BUDGET = original_budget
        HANDLER_SETTLE = original_settle
        if original_daily is None:
            os.environ.pop("WICK_DAILY_BUDGET", None)
        else:
            os.environ["WICK_DAILY_BUDGET"] = original_daily
        if saved_send_cmd is None:
            os.environ.pop("WICK_SEND_CMD", None)
        else:
            os.environ["WICK_SEND_CMD"] = saved_send_cmd
        if saved_home_channel is None:
            os.environ.pop("FEISHU_HOME_CHANNEL", None)
        else:
            os.environ["FEISHU_HOME_CHANNEL"] = saved_home_channel
        _budget_announced = original_announced


    # process_approvals 的三道门。缺任何一道，一个失去租约的尝试都能留下一份
    # 能被批准、并且真的会去开 PR 的审批。
    gate = db.connect(":memory:")
    geid, _ = db.enqueue(gate, "manual", "gate-1", {"title": "门测试"})
    gev = db.claim_next(gate, "w-gate")
    gaid = db.request_approval(gate, geid, "提 PR", {"repo": "a/b", "attempts": gev["attempts"]},
                               worker_id="w-gate", attempts=gev["attempts"])
    assert gaid is not None, "主人在跑时应该能插审批"
    db.decide_approval(gate, gaid, True)
    grow = gate.execute("SELECT * FROM approvals WHERE id=?", (gaid,)).fetchone()
    gdet = json.loads(grow["detail"])

    # 门 1：事件还在 running —— 拒绝
    assert _refusal_reason(gate, grow, gdet) is not None, "事件未结束时不该执行审批"

    # 事件正常结束 + attempt 匹配 —— 放行
    db.finish_event(gate, geid, "done", "w-gate", gev["attempts"])
    assert _refusal_reason(gate, grow, gdet) is None, "事件已结束且 attempt 一致，应该放行"

    # 门 2：attempt 不匹配 —— 拒绝
    assert _refusal_reason(gate, grow, {**gdet, "attempts": gev["attempts"] + 7}) is not None, \
        "审批属于旧 attempt 时必须拒绝"

    # 门 3：同一事件已有更早的审批执行过 —— 拒绝第二条
    gaid2 = db.request_approval(gate, geid, "提 PR", {"repo": "a/b", "attempts": gev["attempts"]})
    assert gaid2 is not None
    db.decide_approval(gate, gaid2, True)
    db.mark_executed(gate, gaid)  # 假装第一条已经跑过
    grow2 = gate.execute("SELECT * FROM approvals WHERE id=?", (gaid2,)).fetchone()
    assert _refusal_reason(gate, grow2, json.loads(grow2["detail"])) is not None, \
        "同一事件第二条审批必须拒绝，否则会开第二个 PR"
    gate.close()

    # Issue #60: 审批执行成功后，PR 地址和 commit 必须回流到 detail。
    # 之前 process_approvals 只把 url 拼进投递文案，detail 里没有它 —— DB 里
    # 看不出这条审批开过哪个 PR。替身换掉 execute_approval，验的是 worker 的
    # 调用点；mark_executed 自己的合并/保持逻辑由 db.py selftest 覆盖。
    import actions
    sx = db.connect(":memory:")
    seid, _ = db.enqueue(sx, "manual", "executed-url-1", {"title": "回流"})
    assert seid is not None
    sev = db.claim_next(sx, "w-exec")
    assert sev is not None
    db.finish_event(sx, seid, "done", "w-exec", sev["attempts"])
    said = db.request_approval(sx, seid, "提 PR",
                               {"repo": "a/b", "attempts": sev["attempts"]})
    assert said is not None
    db.decide_approval(sx, said, True)
    real_exec = actions.execute_approval
    actions.execute_approval = lambda _detail, _worktree: {
        "commit": "deadbeef", "url": "https://example.invalid/pr/42"}
    try:
        assert process_approvals(sx) == 1, "已批准的审批没被执行"
    finally:
        actions.execute_approval = real_exec
    sdetail = json.loads(sx.execute(
        "SELECT detail FROM approvals WHERE id=?", (said,)).fetchone()["detail"])
    assert sdetail.get("url") == "https://example.invalid/pr/42", sdetail
    assert sdetail.get("commit") == "deadbeef", sdetail
    assert "execution_error" not in sdetail, sdetail
    sx.close()

    # ---- #185: a human decision resumes the original session ----
    import adapter as adapter_mod
    real_resume = adapter_mod.resume
    real_exec_185 = actions.execute_approval
    resume_calls: list[dict] = []
    resume_mode = {"fail": False, "text": "已接着收尾"}

    def fake_resume(prompt, session_id, cwd=None, **kw):
        resume_calls.append({"prompt": prompt, "session_id": session_id, "cwd": cwd})
        usage = kw.get("usage")
        if usage is not None:
            usage.update({
                "estimated_cost_usd": 0.20, "cost_status": "estimated",
                "api_calls": 2, "total_tokens": 300,
                "total_including_auxiliary": {
                    "estimated_cost_usd": 0.20, "api_calls": 2, "total_tokens": 300},
            })
        if resume_mode["fail"]:
            raise RuntimeError("session gone")
        return resume_mode["text"]

    def _done_event_with_approval(conn, source_id, *, sid, approved,
                                  note=None, worktree="/tmp/wt-185", cost=None):
        eid, _ = db.enqueue(conn, "manual", source_id, {"title": source_id})
        ev = db.claim_next(conn, "w-185")
        assert ev is not None and ev["id"] == eid
        if cost is not None:
            assert db.record_usage(conn, eid, "w-185", ev["attempts"], **cost)
        detail = {"repo": "a/b", "attempts": ev["attempts"], "worktree": worktree}
        if sid is not None:
            detail["session_id"] = sid
        aid = db.request_approval(conn, eid, "提 PR", detail,
                                  worker_id="w-185", attempts=ev["attempts"])
        assert aid is not None
        db.decide_approval(conn, aid, approved, note=note)
        assert db.finish_event(conn, eid, "done", "w-185", ev["attempts"])
        return eid, aid, ev

    adapter_mod.resume = fake_resume
    try:
        # Approved: action runs, then resume gets the answer + PR link + cwd,
        # its spend is added to the same event, and output follows the normal
        # followup path; no second approval appears.
        rc1 = db.connect(":memory:")
        eid1, aid1, ev1 = _done_event_with_approval(
            rc1, "resume-approve", sid="local-sess-approve", approved=True,
            note="同意，开 PR", worktree="/tmp/wt-185-approve",
            cost={"cost_usd": 0.10, "api_calls": 1, "total_tokens": 100})
        resume_calls.clear()
        resume_mode.update({"fail": False, "text":
                            "已收尾\n下次跟进：2099-01-02T03:04:05+00:00 复查结果"})
        actions.execute_approval = lambda _d, _w: {
            "url": "https://example.invalid/pr/185", "commit": "cafe123"}
        assert process_approvals(rc1) == 1, "已批准的审批没被执行"
        assert len(resume_calls) == 1, f"批准后应恰好 resume 一次：{resume_calls}"
        c1 = resume_calls[0]
        assert c1["session_id"] == "local-sess-approve", c1
        assert c1["cwd"] == "/tmp/wt-185-approve", c1
        assert "https://example.invalid/pr/185" in c1["prompt"] and "cafe123" in c1["prompt"], c1
        assert "同意，开 PR" in c1["prompt"], c1
        row1 = rc1.execute(
            "SELECT cost_usd, api_calls, total_tokens, status FROM events WHERE id=?",
            (eid1,)).fetchone()
        assert abs(row1["cost_usd"] - 0.30) < 1e-9, dict(row1)
        assert (row1["api_calls"], row1["total_tokens"], row1["status"]) == (3, 400, "done"), dict(row1)
        fu = rc1.execute("SELECT payload FROM events WHERE source_type='followup'").fetchall()
        assert len(fu) == 1 and "复查结果" in fu[0]["payload"], [dict(r) for r in fu]
        assert "已收尾" in (db.get_meta(rc1, db.DIGEST_PENDING) or ""), "resume 输出没走正常投递"
        assert rc1.execute("SELECT COUNT(*) c FROM approvals").fetchone()["c"] == 1, \
            "resume 不该产生二次审批"
        assert process_approvals(rc1) == 0 and len(resume_calls) == 1, "resume 不能被重复触发"
        rc1.close()

        # Rejected: action is NOT run, but the same session gets the rejection
        # and the human's note; handling is once-and-only-once.
        rc2 = db.connect(":memory:")
        eid2, aid2, _ev2 = _done_event_with_approval(
            rc2, "resume-reject", sid="local-sess-reject", approved=False,
            note="先别动，换个做法")
        resume_calls.clear()
        resume_mode.update({"fail": False, "text": "收到，换个做法"})
        actions.execute_approval = lambda _d, _w: (_ for _ in ()).throw(
            AssertionError("驳回不该执行动作"))
        assert process_approvals(rc2) == 0
        assert len(resume_calls) == 1, f"驳回后应恰好 resume 一次：{resume_calls}"
        assert resume_calls[0]["session_id"] == "local-sess-reject", resume_calls[0]
        assert "驳回" in resume_calls[0]["prompt"] and "先别动，换个做法" in resume_calls[0]["prompt"], \
            resume_calls[0]
        assert rc2.execute("SELECT executed_at FROM approvals WHERE id=?",
                           (aid2,)).fetchone()["executed_at"], "驳回处理过就该标记"
        assert process_approvals(rc2) == 0 and len(resume_calls) == 1, "驳回的 resume 不该重复"
        rc2.close()

        # Old approvals without session_id: skip resume quietly, keep the action
        # and still mark the rejection as handled.
        rc3 = db.connect(":memory:")
        eid3a, aid3a, _ = _done_event_with_approval(
            rc3, "no-session-approve", sid=None, approved=True)
        eid3r, aid3r, _ = _done_event_with_approval(
            rc3, "no-session-reject", sid=None, approved=False, note="不需要了")
        resume_calls.clear()
        actions.execute_approval = lambda _d, _w: {
            "url": "https://example.invalid/pr/3", "commit": "abc"}
        assert process_approvals(rc3) == 1
        assert resume_calls == [], f"没有 session_id 时不该 resume：{resume_calls}"
        detail3 = json.loads(rc3.execute(
            "SELECT detail FROM approvals WHERE id=?", (aid3a,)).fetchone()["detail"])
        assert detail3["url"] == "https://example.invalid/pr/3", detail3
        assert rc3.execute("SELECT executed_at FROM approvals WHERE id=?",
                           (aid3r,)).fetchone()["executed_at"]
        rc3.close()

        # Resume failure: warning + one delivery, action stays executed, no retry.
        rc4 = db.connect(":memory:")
        eid4, aid4, _ev4 = _done_event_with_approval(
            rc4, "resume-fail", sid="local-sess-fail", approved=True)
        resume_calls.clear()
        resume_mode["fail"] = True
        actions.execute_approval = lambda _d, _w: {
            "url": "https://example.invalid/pr/fail", "commit": "bad"}
        caught.clear()
        grab185 = _Grab()
        log.addHandler(grab185)
        try:
            assert process_approvals(rc4) == 1
        finally:
            log.removeHandler(grab185)
        assert len(resume_calls) == 1, resume_calls
        assert any("会话恢复失败" in r.getMessage() for r in caught), \
            [r.getMessage() for r in caught]
        detail4 = json.loads(rc4.execute(
            "SELECT detail FROM approvals WHERE id=?", (aid4,)).fetchone()["detail"])
        assert detail4["url"] == "https://example.invalid/pr/fail" and detail4["commit"] == "bad", detail4
        fail_rows = rc4.execute(
            "SELECT body FROM deliveries WHERE body LIKE '%会话恢复失败%'").fetchall()
        assert len(fail_rows) == 1 and "session gone" in fail_rows[0]["body"] \
            and "不受影响" in fail_rows[0]["body"], [dict(r) for r in fail_rows]
        resume_mode["fail"] = False
        assert process_approvals(rc4) == 0 and len(resume_calls) == 1, "resume 失败不该重试"
        assert rc4.execute(
            "SELECT COUNT(*) c FROM deliveries WHERE body LIKE '%会话恢复失败%'"
        ).fetchone()["c"] == 1, "失败说明应只有一条"
        rc4.close()

        # Resume is a model run on a worker slot: while it blocks, another
        # event is still claimed and finished; run_once waits for it to settle.
        rc5 = db.connect(":memory:")
        eid5, aid5, _ev5 = _done_event_with_approval(
            rc5, "resume-slow", sid="local-sess-slow", approved=True)
        actions.execute_approval = lambda _d, _w: {
            "url": "https://example.invalid/pr/slow", "commit": "slow"}
        pending5: list = []
        resume_calls.clear()
        assert process_approvals(rc5, on_resume=pending5.append) == 1
        assert len(pending5) == 1 and resume_calls == [], \
            "on_resume 应把 resume 排进槽位而不是同步执行"
        started5, release5 = threading.Event(), threading.Event()

        def slow_resume(prompt, session_id, cwd=None, **kw):
            resume_calls.append({"prompt": prompt, "session_id": session_id, "cwd": cwd})
            started5.set()
            assert release5.wait(10), "测试自己等超时了"
            return "resume done"

        adapter_mod.resume = slow_resume
        db.enqueue(rc5, "manual", "during-resume", {"title": "resume 期间另一条"})
        saved_handle185 = handle
        handle = lambda conn, ev: f"[test] 处理了 {ev['source_id']}"
        results5: dict = {}

        def _drive185():
            results5["n"] = run_once(rc5, resumes=pending5)

        t5 = threading.Thread(target=_drive185, daemon=True)
        t5.start()
        row5 = None
        try:
            assert started5.wait(5), "resume 没开始"
            deadline5 = time.monotonic() + 5
            while time.monotonic() < deadline5:
                row5 = rc5.execute(
                    "SELECT status FROM events WHERE source_id='during-resume'").fetchone()
                if row5 and row5["status"] == "done":
                    break
                time.sleep(0.02)
            assert row5 is not None and row5["status"] == "done", \
                "resume 期间 worker 没领取别的事件（堵队列了）"
        finally:
            release5.set()
            t5.join(10)
            handle = saved_handle185
        assert not t5.is_alive(), "resume 完成后 run_once 没退出"
        assert results5.get("n") == 1, results5
        assert len(resume_calls) == 1 and resume_calls[0]["session_id"] == "local-sess-slow", resume_calls
        assert rc5.execute("SELECT status FROM events WHERE id=?",
                           (eid5,)).fetchone()["status"] == "done"
        rc5.close()
    finally:
        adapter_mod.resume = real_resume
        actions.execute_approval = real_exec_185

    # #52: phase heartbeat. Missing and unreadable values both read as None --
    # same contract as read_heartbeat -- so `status` can say nothing instead of
    # crashing or showing half a dict. Thresholds must differ per phase: one
    # global number cannot be right for both a 25-minute prompt and a 14-second
    # check suite, and the assertions below pin each named value.
    pc = db.connect(":memory:")
    assert read_phase(pc) is None, "从没写过阶段时应该读回 None"
    assert read_phases(pc) == [], "从没写过阶段时应该读回空列表"
    stamp = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat(timespec="seconds")
    for garbage in (
            "not json",
            "[]",
            '{"event_id": "7", "phase": "prompt", "since": "%s"}' % stamp,
            '{"event_id": 7, "phase": "sleeping", "since": "%s"}' % stamp,
            '{"event_id": 7, "phase": "prompt", "since": "不是时间"}',
            '{"event_id": 7, "phase": "prompt"}',
            '{"attempts": "not a list"}',
            '{"attempts": [{"event_id": 7, "phase": "sleeping", "since": "%s"}]}' % stamp,
    ):
        db.set_meta(pc, PHASE_KEY, garbage)
        assert read_phase(pc) is None, f"垃圾值 {garbage!r} 应该读回 None"
        assert read_phases(pc) == [], f"垃圾值 {garbage!r} 应该读回空列表"

    # Pre-#270 single-dict value still reads as one attempt.
    db.set_meta(pc, PHASE_KEY, json.dumps(
        {"event_id": 7, "phase": "prompt", "since": stamp}))
    legacy = read_phases(pc)
    assert len(legacy) == 1 and legacy[0]["event_id"] == 7 \
        and legacy[0]["phase"] == "prompt", legacy
    db.set_meta(pc, PHASE_KEY, json.dumps({"attempts": []}))

    set_phase(pc, 25, "checks")
    raw = db.get_meta(pc, PHASE_KEY)
    assert raw is not None, "set_phase 没有写 meta"
    stored = json.loads(raw)
    assert isinstance(stored, dict) and isinstance(stored.get("attempts"), list), stored
    first = next(a for a in stored["attempts"] if a["event_id"] == 25)
    assert first["event_id"] == 25 and first["phase"] == "checks", stored
    assert first["since"], "阶段值里必须带 since"
    got = read_phase(pc)
    assert got is not None and got["event_id"] == 25 and got["phase"] == "checks", got
    age = (datetime.now(timezone.utc) - got["since"]).total_seconds()
    assert 0 <= age < 5, f"刚写下的阶段就不新鲜（{age:g}s）：{stored!r}"

    # Two concurrent attempts, independent phases, dedupe upsert by event_id.
    set_phase(pc, 26, "prompt")
    phases = read_phases(pc)
    assert [p["event_id"] for p in phases] == [25, 26], phases
    assert {p["event_id"]: p["phase"] for p in phases} == {25: "checks", 26: "prompt"}
    set_phase(pc, 25, "approval")
    phases = read_phases(pc)
    assert len(phases) == 2, phases
    assert {p["event_id"]: p["phase"] for p in phases} == {25: "approval", 26: "prompt"}
    set_phase(pc, 25, "done")
    assert [p["event_id"] for p in read_phases(pc)] == [26], \
        "结束的 attempt 必须从列表移除，不能留下残留"
    set_phase(pc, 26, "failed")
    assert read_phases(pc) == [], "最后一个 attempt 结束后列表应为空"
    assert read_phase(pc) is None

    try:
        set_phase(pc, 25, "sleeping")
    except ValueError as exc:
        assert "sleeping" in str(exc), exc
    else:
        raise AssertionError("未知阶段应该被 set_phase 拒绝，不能写进 meta")

    limits = {phase: phase_timeout(phase) for phase in PHASES}
    assert limits["prompt"] == 750, limits       # half of agent.FIX_TIMEOUT
    assert limits["checks"] == 300, limits
    assert limits["claim"] == 60 and limits["approval"] == 60, limits
    assert len(set(limits.values())) > 1, f"所有阶段共用了一个阈值：{limits}"
    pc.close()

    # Stall warning: one line per (event, phase), and it is display-only. The
    # event must still be `running` afterwards -- a warning that reclaims or
    # kills would be the "half-automatic judgement" the issue forbids.
    _stall_announced.clear()
    wc = db.connect(":memory:")
    weid, _ = db.enqueue(wc, "manual", "stall-1", {"title": "卡住警告"})
    weid2, _ = db.enqueue(wc, "manual", "stall-2", {"title": "卡住警告 2"})
    assert weid is not None and weid2 is not None
    wev = db.claim_next(wc, "w-stall")
    wev2 = db.claim_next(wc, "w-stall")
    assert wev is not None and wev2 is not None
    old = (datetime.now(timezone.utc) - timedelta(seconds=61)).isoformat(timespec="seconds")
    db.set_meta(wc, PHASE_KEY, json.dumps({"attempts": [
        {"event_id": weid, "phase": "claim", "since": old},
        {"event_id": weid2, "phase": "claim", "since": old},
    ]}))
    assert warn_if_stalled(wc) is True, "列表里的 claim 超过 60s 应该告警"
    assert warn_if_stalled(wc) is False, "同一事件同一阶段警告了第二次"
    row = wc.execute("SELECT status FROM events WHERE id=?", (weid,)).fetchone()
    assert row["status"] == "running", "告警不该 kill 或回收事件"

    set_phase(wc, weid, "checks")  # fresh: under its own threshold
    assert warn_if_stalled(wc) is False, "刚写的 checks 不该报卡住"

    old_checks = (datetime.now(timezone.utc) - timedelta(seconds=301)).isoformat(timespec="seconds")
    db.set_meta(wc, PHASE_KEY, json.dumps({"attempts": [
        {"event_id": weid, "phase": "checks", "since": old_checks},
        {"event_id": weid2, "phase": "claim", "since": old},
    ]}))
    assert warn_if_stalled(wc) is True, "同一事件换成新阶段后应该再告警一次"
    wc.close()

    # #162: one claim is one task identity, not one source type. Three
    # different github_issue events are three tasks and therefore three runs;
    # each still settles its own receipt, so three completions are three digest
    # entries and zero chat messages (#147), not one merged run.
    BATCH_LIMIT = 3
    batch_calls: list[list[int]] = []

    def batch_stub(conn, events):
        batch_calls.append([e["id"] for e in events])
        return "批处理结果"

    handle_batch = batch_stub
    bconn = db.connect(":memory:")
    for n in range(1, 4):
        db.enqueue(bconn, "github_issue", f"cmyyy/wick#b{n}", {"title": f"批量 {n}"})
    assert run_once(bconn) == 3, "三条没有全部结算为 done"
    assert len(batch_calls) == 3 and all(len(ids) == 1 for ids in batch_calls), batch_calls
    rows = bconn.execute("SELECT status FROM events").fetchall()
    assert {r["status"] for r in rows} == {"done"}, [dict(r) for r in rows]
    # #147: three completions are three digest entries and zero chat messages --
    # one receipt per event is exactly the pile this ticket removes.
    assert bconn.execute("SELECT COUNT(*) c FROM deliveries").fetchone()["c"] == 0, \
        "批量完成不该逐条投递"
    batch_parked = json.loads(db.get_meta(bconn, db.DIGEST_PENDING) or "[]")
    assert len(batch_parked) == 3, batch_parked
    assert {e["event_id"] for e in batch_parked} == {i for ids in batch_calls for i in ids}, \
        (batch_parked, batch_calls)
    bconn.close()

    # The same identity under two source types is still one task: one claim,
    # one run, both rows settled with that one result.
    batch_calls.clear()
    sic = db.connect(":memory:")
    db.enqueue(sic, "github_issue", "cmyyy/wick#same", {"title": "同一件事"})
    db.enqueue(sic, "discovered", "cmyyy/wick#same", {"title": "同一件事"})
    assert run_once(sic) == 2, "同一任务身份的两条没有一起结算"
    assert len(batch_calls) == 1 and len(batch_calls[0]) == 2, batch_calls
    sic.close()

    # One failed run fails every row it claimed: they share that one result.
    def fail_stub(conn, events):
        raise RuntimeError("批处理失败")

    handle_batch = fail_stub
    fbc = db.connect(":memory:")
    for n in range(1, 4):
        db.enqueue(fbc, "github_issue", f"cmyyy/wick#f{n}", {"title": f"失败 {n}"})
    assert run_once(fbc) == 0
    rows = fbc.execute("SELECT status FROM events").fetchall()
    assert {r["status"] for r in rows} == {"failed"}, [dict(r) for r in rows]
    fbc.close()

    # manual never merges: three hand-queued tasks are three runs, even at limit 3.
    batch_calls.clear()
    handle_batch = batch_stub
    mbc = db.connect(":memory:")
    for n in range(3):
        db.enqueue(mbc, "manual", f"manual-batch-{n}", {"title": f"手派 {n}"})
    assert run_once(mbc) == 3
    assert len(batch_calls) == 3 and all(len(ids) == 1 for ids in batch_calls), batch_calls
    mbc.close()

    # #144: a failure that reaches no human is the bug. One and two consecutive
    # failures stay quiet, the third queues a visible self_alarm event; the next
    # success queues the recovery and says how much time the outage covered.
    hc = db.connect(":memory:")
    health = SourceHealth(hc, "GitHub 轮询", POLL_OK_KEY)
    poll_exc = RuntimeError("HTTP_PROXY 指向死端口 127.0.0.1:1")
    health.record(poll_exc)
    health.record(poll_exc)
    assert hc.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 0, \
        "只失败 1、2 次不该报警"
    health.record(poll_exc)
    alarms = hc.execute("SELECT id, source_type, payload FROM events ORDER BY id").fetchall()
    assert len(alarms) == 1 and alarms[0]["source_type"] == SELF_ALARM, \
        [dict(a) for a in alarms]
    alarm_text = json.loads(alarms[0]["payload"])["title"]
    assert "连续失败 3 次" in alarm_text and "127.0.0.1:1" in alarm_text, alarm_text
    # One outage, one alarm: the fourth and fifth failures must not re-alarm.
    health.record(poll_exc)
    health.record(poll_exc)
    assert hc.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 1
    # Recovery names the gap. The last success is backdated two hours first, so
    # the hour count is a measurement rather than a zero.
    old_ok = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds")
    db.set_meta(hc, POLL_OK_KEY, old_ok)
    health.record(None)
    rows = hc.execute("SELECT source_type, payload FROM events ORDER BY id").fetchall()
    assert len(rows) == 2 and {r["source_type"] for r in rows} == {SELF_ALARM}, rows
    recovered = json.loads(rows[1]["payload"])["text"]
    assert "恢复" in recovered and "2.0 小时" in recovered, recovered
    assert read_last_ok(hc, POLL_OK_KEY) is not None, "成功没有写 last_ok"
    # The alarm is its own message: handle() must not hand a health notice to the
    # agent as a task (the selftest's stub would answer "[test] ...").
    alarm_event = hc.execute("SELECT * FROM events WHERE id=?", (alarms[0]["id"],)).fetchone()
    assert handle(hc, alarm_event) == alarm_text, handle(hc, alarm_event)
    # Two due self_alarms must not be merged into one claim either: the joined
    # text would then be delivered once per event.
    pair = db.connect(":memory:")
    db.enqueue(pair, SELF_ALARM, "pair-1", {"title": "甲"})
    db.enqueue(pair, SELF_ALARM, "pair-2", {"title": "乙"})
    assert len(db.claim_batch(pair, "w-alarm", 3)) == 1, "两条 self_alarm 被并成了一次领取"
    pair.close()
    hc.close()

    # #144: nothing can record its own kill, so the NEXT start reports the gap:
    # two hours of silence with one pending event, versus the 30s of a restart.
    dead = db.connect(":memory:")
    beat_stamp = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds")
    db.set_meta(dead, HEARTBEAT_KEY, f"old#1|fix|{beat_stamp}")
    db.enqueue(dead, "manual", "left-behind", {"title": "没人接的票"})
    assert _check_previous_worker(dead) is not None, "2 小时前的心跳应该报 worker 断了"
    dead_title = json.loads(dead.execute(
        "SELECT payload FROM events WHERE source_type=?",
        (SELF_ALARM,)).fetchone()["payload"])["title"]
    assert "worker 断了 2.0 小时" in dead_title, dead_title
    assert "1 条没人接" in dead_title, dead_title
    dead.close()

    fresh = db.connect(":memory:")
    fresh_stamp = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat(timespec="seconds")
    db.set_meta(fresh, HEARTBEAT_KEY, f"old#2|fix|{fresh_stamp}")
    assert _check_previous_worker(fresh) is None, "正常重启（心跳 30s 前）不该报警"
    assert fresh.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 0
    fresh.close()

    print("worker.py selftest OK: 进→处理→出 / 去重 / 空队列 / pause 逐条生效 / "
          "预算币种解析与 ≈ 换算、未知币种报错、WICK_FX 覆盖 / "
          "日预算低于照常领、达到即停且仍 pending、在跑的跑完仍记账、0 硬停、日志只一次 / "
          "#161 预算 halted 仍领取 self_alarm、其他来源仍 pending / "
          "租约心跳 / 阶段心跳（写读、缺失与垃圾值为 None、按阶段阈值、卡住只告警一次且不回收）/ "
          "同一任务的多条只跑一次、失败整批标 failed、manual 永远单跑 / "
          "失败隔离 / 未实现 source_type 抛错且 failed 投递点名类型 / followup 走 agent 路径 / "
          "无占位投递 / 被抢后丢弃结果 / 心跳抖动不断线 / 卡死不再堵队列（并发受 MAX_HANDLERS 约束）/ "
          "卡死期间排队的投递照常发出 / "
          "超时首次回 pending、二次 failed / 看门狗让出槽位 / 超时原因链两种包装 / "
          "--once 回收且暂停真挡住 / 审批三道门 / 审批成功后 url 与 commit 回流 detail / "
          "常驻循环真发出投递 / 常驻循环真写心跳 / 长跑期间心跳不停（0.15s 内 ≥2 次且受节流）/ "
          "#144 连续失败第三次才报警、恢复报断线时长、1/2 次不打扰、上次心跳 2 小时才报 worker 断了")


    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="wick worker")
    ap.add_argument("--once", action="store_true", help="处理完当前队列就退出")
    ap.add_argument("--interval", type=int, default=POLL_INTERVAL, help="队列轮询间隔（秒）")
    ap.add_argument("--repo", default=None, help="要轮询的 GitHub 仓库（owner/name）")
    ap.add_argument("--github-interval", type=int, default=GITHUB_INTERVAL,
                    help="GitHub 轮询间隔（秒）")
    ap.add_argument("--db", default=None, help="数据库路径（默认 WICK_DB 或 ~/.wick/wick.db）")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        datefmt="%H:%M:%S",
    )

    if args.selftest:
        return _selftest()

    # #75: a bad budget is a startup error, not a default. Silently reading
    # "15 KRW" as $15 would tighten the day's cap by ~1000x; refusing to start
    # is the only safe failure mode, and the message names the currency.
    try:
        daily_budget()
    except BudgetConfigError as exc:
        print(f"worker 拒绝启动：{exc}", file=sys.stderr)
        return 2

    # #163: `wick init` stored the repo, so `wick-worker` with no flags is the
    # whole start path; --repo still wins when someone passes it explicitly.
    repo = args.repo or config.repo()
    conn = db.connect(args.db or db.DEFAULT_DB)
    # #145: one active worker per inbox. The row is the mutex; the loser exits
    # before touching the queue. A force-killed holder is detected by pid (same
    # host) or by an aged-out beat, so no stale slot needs manual cleanup.
    blocked = db.acquire_worker_lease(conn, WORKER_ID, os.getpid(), WORKER_LEASE_STALE)
    if blocked is not None:
        conn.close()
        print(f"已有 worker 在跑：{blocked['worker_id']} (pid {blocked['pid']})",
              file=sys.stderr)
        return 3
    try:
        if args.once:
            n = db.requeue_stale(conn)  # --once is how demos and debugging run: recover here too
            if n:
                log.warning("回收了 %s 条心跳超时的事件", n)
            if repo:
                poll_github(conn, repo)  # --once also refreshes the source
            pending_resumes: list[dict] = []
            ran = process_approvals(conn, on_resume=pending_resumes.append)
            if ran:
                print(f"执行了 {ran} 个已批准的动作")
            # --once goes through run_once, which is the one place that reads the
            # pause switch (#38 S2); running a one-shot while paused must not pick
            # up the work the escape hatch was meant to park (#30).
            n = run_once(conn, resumes=pending_resumes)
            print(f"处理了 {n} 条事件")
            print(f"投递: {outbox.drain(conn)}")
            return 0
        serve(conn, args.interval, repo, args.github_interval)
        return 0
    finally:
        try:
            db.release_worker_lease(conn, WORKER_ID)
        except sqlite3.Error as exc:  # a broken DB must not mask the real exit path
            log.warning("worker 租约没释放掉：%s", exc)
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
