"""wick CLI: the human side of approvals and retries.

Commands:

Usage:
    python src/cli.py init
    python src/cli.py status
    python src/cli.py digest
    python src/cli.py approvals [--all]
    python src/cli.py approve <id>
    python src/cli.py reject <id>
    python src/cli.py retry <event_id>
    python src/cli.py cancel <event_id> [--force]
    python src/cli.py schedule <ISO 时间> <做什么>
    python src/cli.py timer add --every <24h|3600> --at <HH:MM|ISO时间> --title <文字>
    python src/cli.py timer list
    python src/cli.py timer rm <id>
    python src/cli.py enqueue --title "改什么" [--repo-dir 路径] [--number 12] [--allow-code]
    python src/cli.py pause [--off]
    python src/cli.py budget [--continue | --clear]
    python src/cli.py watchdog
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import config  # noqa: E402

# #163: `wick init`'s file supplies defaults for the WICK_* variables that the
# modules below read at import time, so it has to be loaded before they are.
config.load()

import db  # noqa: E402
import outbox  # noqa: E402

SELF_ROOT = Path(__file__).resolve().parent.parent

# #165: a hand dispatch whose title *names* an issue ("实现 #161") is that
# issue's work, not a new independent task. Only a leading reference counts: a
# title like "按 #158 的评审意见改" talks about another issue, and treating its
# number as the identity would dedupe it against unrelated work.
_TITLE_ISSUE = re.compile(r"^\s*(?:实现|修|修复|做|处理|跟进|继续|完成)?\s*#(\d+)\b")


def connect(args):
    """Open the DB from CLI args.

    Passing args.db=None to db.connect() would override its DEFAULT_DB default and
    crash on Path(None), which is exactly what happens when the flag is omitted.
    """
    return db.connect(args.db or db.DEFAULT_DB)


def _repo_slug(repo_dir: Path) -> str:
    """owner/name of repo_dir, parsed from its origin remote (#55).

    Four shapes are recognised: `git@github.com:owner/name[.git]` and
    `https://github.com/owner/name[.git]`. Anything else raises instead of being
    guessed at: the slug goes into an approval that pushes and opens a PR, so a
    wrong guess would target the wrong repo.
    """
    p = subprocess.run(["git", "remote", "get-url", "origin"], cwd=str(repo_dir),
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"{repo_dir} 读不出 origin：{(p.stdout or p.stderr or '').strip()}")
    url = (p.stdout or "").strip()
    m = re.match(r"^(?:git@|https://)github\.com[:/]([^/]+)/([^/]+)$", url)
    if m is None:
        raise RuntimeError(
            f"认不出 origin 的地址形态：{url!r}（支持 git@github.com:owner/name[.git] "
            f"和 https://github.com/owner/name[.git]）")
    name = m.group(2)[:-4] if m.group(2).endswith(".git") else m.group(2)
    if not name:
        raise RuntimeError(f"origin 地址里没有仓库名：{url!r}")
    return f"{m.group(1)}/{name}"


def _repo_dir_reason(repo_dir: Path) -> str | None:
    """Why repo_dir cannot be a task's target repo, or None when it can (#55).

    Three refusals, all before anything is queued: the directory must exist, it
    must be a git work tree, and its origin must parse to owner/name. Otherwise
    the worktree and the push would have no repo to point at.
    """
    if not repo_dir.is_dir():
        return f"--repo-dir 目录不存在：{repo_dir}"
    p = subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=str(repo_dir),
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0 or (p.stdout or "").strip() != "true":
        return f"--repo-dir 不是 git 工作区：{repo_dir}"
    try:
        _repo_slug(repo_dir)
    except RuntimeError as exc:
        return f"--repo-dir 的 origin 用不了：{exc}"
    return None


def _fmt_row(r) -> str:
    detail = json.loads(r["detail"] or "{}")
    target = detail.get("repo", "?")
    number = detail.get("number", "?")
    title = (detail.get("title") or "")[:60]
    err = detail.get("execution_error")
    line = f"  #{r['id']:<3} [{r['status']:<8}] {r['action']:<6} {target}#{number} {title}"
    if r["executed_at"]:
        line += f"  ({'已处理' if r['status'] == 'rejected' else '已执行'} {r['executed_at']}"
        line += f", 失败: {err})" if err else ")"
    return line


def _fmt_beat_age(seconds: float) -> str:
    """Human-scale age, unit included: '3.2s 前' while small, minutes after."""
    if seconds < 60:
        return f"{seconds:.1f}s 前"
    return f"{seconds / 60:.1f} 分钟前"


def _worker_line(conn) -> str:
    """One line saying whether a worker is still beating (#49).

    The pulse is the meta row worker.write_heartbeat() writes, and the threshold
    is worker.HEARTBEAT_STALE: writer and reader share the key and the number,
    so neither can drift. The age is computed from the stored UTC stamp, not
    from meta.updated_at, because that column moves on any meta write.
    """
    import worker  # local import: only `status` needs the worker's pulse contract
    beat = worker.read_heartbeat(conn)
    if beat is None:
        return f"{'worker':<12} (未知)  没有心跳记录（worker 从未运行，或记录读不懂）"
    age = max(0.0, (datetime.now(timezone.utc) - beat["at"]).total_seconds())
    who = f"{beat['worker_id']}, {beat['mode']}"
    if age <= worker.HEARTBEAT_STALE:
        return f"{'worker':<12} alive  心跳 {_fmt_beat_age(age)}（{who}）"
    return (f"{'worker':<12} STALE  心跳 {_fmt_beat_age(age)}（{who}）"
            f"——超过 {worker.HEARTBEAT_STALE}s 没更新，进程可能已死")


def _fmt_ok_age(seconds: float) -> str:
    """Compact age for the source lines: 12s ago, 8m ago, 8.0h ago (#144)."""
    if seconds < 90:
        return f"{seconds:.0f}s ago"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m ago"
    return f"{seconds / 3600:.1f}h ago"


def _source_lines(conn) -> list[str]:
    """When each external source last answered (#144).

    A worker can be alive while its poll has not succeeded for eight hours: the
    heartbeat only proves the loop runs, and the old status could not tell those
    two facts apart. Read from the meta keys the worker writes on success, so the
    writer and the reader share one spelling.
    """
    import worker  # local import: only `status` needs this contract
    now = datetime.now(timezone.utc)
    lines = []
    for label, key in (("poll", worker.POLL_OK_KEY),):
        last = worker.read_last_ok(conn, key)
        if last is None:
            lines.append(f"{label:<12} last ok (未知)  没有成功记录")
            continue
        age = max(0.0, (now - last).total_seconds())
        lines.append(f"{label:<12} last ok {_fmt_ok_age(age)}（{last.isoformat(timespec='seconds')}）")
    return lines


WATCHDOG_ALERT_REPEAT = 24 * 3600  # seconds between repeated alerts while still broken


def _watchdog_state_path() -> Path:
    """Where the watchdog's debounce state lives (`WICK_WATCHDOG_STATE` overrides)."""
    raw = os.environ.get("WICK_WATCHDOG_STATE")
    return Path(raw).expanduser() if raw else Path.home() / ".wick" / "watchdog.state.json"


def _load_watchdog_state(path: Path) -> dict:
    """Read the state file; missing or corrupt means "never alerted" (#214)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {"alerted": False}
    if not isinstance(data, dict) or not isinstance(data.get("alerted"), bool):
        return {"alerted": False}
    return data


def _save_watchdog_state(path: Path, state: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    except OSError as exc:
        # Losing the debounce state can at worst duplicate one alert; it must
        # never turn a health check into a crash.
        print(f"看门狗状态写不进去（{path}）：{exc}", file=sys.stderr)


def _state_time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _fmt_duration(seconds: float) -> str:
    if seconds >= 3600:
        return f"{seconds / 3600:.1f} 小时"
    if seconds >= 60:
        return f"{seconds / 60:.1f} 分钟"
    return f"{seconds:.0f} 秒"


def _watchdog_problems(conn, now: datetime) -> list[str]:
    """What is broken right now, in the same terms as `cli.py status` (#214)."""
    import worker
    problems = []
    beat = worker.read_heartbeat(conn)
    if beat is None:
        problems.append("worker 断了（没有心跳记录）")
    else:
        age = max(0.0, (now - beat["at"]).total_seconds())
        if age > worker.HEARTBEAT_STALE:
            problems.append(
                f"worker 断了 {_fmt_duration(age)}（上次心跳 "
                f"{beat['at'].strftime('%Y-%m-%d %H:%M:%S')} UTC）")
    poll_stale = worker.GITHUB_INTERVAL * 10
    last = worker.read_last_ok(conn, worker.POLL_OK_KEY)
    if last is None:
        problems.append("GitHub 轮询没有成功记录（poll:last_ok 缺失）")
    else:
        age = max(0.0, (now - last).total_seconds())
        if age > poll_stale:
            problems.append(
                f"GitHub 轮询停了 {_fmt_duration(age)}（上次成功 "
                f"{last.strftime('%Y-%m-%d %H:%M:%S')} UTC）")
    return problems


def _watchdog_send(message: str) -> None:
    """Send one watchdog message through the outbox's command/override path."""
    override = os.environ.get("WICK_SEND_CMD")
    if override:
        outbox.send(message, channel="feishu", cmd=override)
        return
    target = (os.environ.get("WICK_SEND_TARGET")
              or os.environ.get("FEISHU_HOME_CHANNEL") or "feishu").strip() or "feishu"
    if target != "feishu" and ":" not in target:
        target = f"feishu:{target}"
    cmd = outbox.DEFAULT_SEND.format(channel=target)
    outbox.send(message, channel=target, cmd=cmd)


def cmd_watchdog(args) -> int:
    """One watchdog check; scheduled externally every 5-10 minutes (#214).

    Silent on health. An abnormal state sends one Feishu message on the first
    transition, repeats at most once per 24h while it lasts, and sends one
    recovery message when healthy again. State lives outside the DB so a dead
    worker cannot suppress it.
    """
    now = datetime.now(timezone.utc)
    conn = connect(args)
    try:
        problems = _watchdog_problems(conn, now)
    finally:
        conn.close()

    path = _watchdog_state_path()
    state = _load_watchdog_state(path)
    alerted = state.get("alerted") is True
    stamp = now.isoformat(timespec="seconds")

    if not problems:
        if not alerted:
            return 0
        try:
            _watchdog_send("[wick] 看门狗恢复：worker 心跳与 GitHub 轮询恢复正常")
        except RuntimeError as exc:
            print(f"看门狗恢复消息没发出去：{exc}", file=sys.stderr)
            return 1
        _save_watchdog_state(path, {"alerted": False, "since": None, "last_sent": stamp})
        return 0

    if alerted:
        last_sent = _state_time(state.get("last_sent"))
        if last_sent is not None and (now - last_sent).total_seconds() < WATCHDOG_ALERT_REPEAT:
            return 0
    try:
        _watchdog_send("[wick] 看门狗告警：" + "；".join(problems))
    except RuntimeError as exc:
        print(f"看门狗告警没发出去：{exc}", file=sys.stderr)
        return 1
    since = state.get("since") if alerted and isinstance(state.get("since"), str) else stamp
    _save_watchdog_state(path, {"alerted": True, "since": since, "last_sent": stamp})
    return 0


def _phase_line(conn) -> str | None:
    """`status`'s phase line, only while an event is actually running (#52).

    The heartbeat says the process is alive; this says what it is doing. None
    means "print nothing": no phase has been written, the value is unreadable,
    or the event it names is no longer running. The last case is what keeps an
    idle worker from showing a stale phase forever -- the meta key is not
    cleared on finish, so the running check is the real gate.
    """
    import worker  # local import: only `status` needs this contract
    phase = worker.read_phase(conn)
    if phase is None:
        return None
    row = conn.execute("SELECT status FROM events WHERE id=?",
                       (phase["event_id"],)).fetchone()
    if row is None or row["status"] != "running":
        return None
    age = max(0.0, (datetime.now(timezone.utc) - phase["since"]).total_seconds())
    limit = worker.phase_timeout(phase["phase"])
    line = (f"{'phase':<12} 事件 #{phase['event_id']} · {phase['phase']} · "
            f"{_fmt_beat_age(age)}")
    if age > limit:
        return line + f"  STALLED——超过 {limit:g}s 阈值"
    return line


def _fmt_tokens(n) -> str:
    """Compact token count for one status line: 950, 12.3k, 1.4M."""
    n = int(n or 0)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M".replace(".0M", "M")
    if n >= 1_000:
        return f"{n / 1000:.1f}k".replace(".0k", "k")
    return str(n)


def _fmt_spend(row) -> str:
    """Money for one window, in three states, never "$0.00" (#51, #73).

    `runs` counts every finished event and `priced` only the ones carrying a
    cost. Three states, because the old two-state version flattened two of them
    into "0":
      runs=0                  -> "0"      (never ran, so never spent)
      runs>0, priced=0        -> "$?"     (ran, but no run was priced: amount unknown)
      priced=runs             -> "$0.05"  (fully priced)
      priced<runs             -> "$0.05+" (a floor: unpriced runs are still missing)

    An unpriced run is not a free run, so it must not render as "0" or "$0.00".
    """
    if not row["runs"]:
        return "0"
    if not row["priced"]:
        return "$?"
    text = f"${row['cost']:.2f}"
    return text if row["priced"] == row["runs"] else text + "+"


def _spend_line(conn) -> str:
    """`status`'s spend line: today and the last seven days (#51, #73).

    Reads only finished events; an empty DB sums to 0 and renders "0", not an
    error and not "$0.00". A window that ran without any priced row renders "$?"
    instead of a number (the amount is unknown, not free). The day boundary comes
    from db.day_cutoff(), the same one the worker's budget gate uses.
    """
    today_cutoff = db.day_cutoff()
    week_cutoff = ((datetime.now(timezone.utc) - timedelta(days=7))
                   .isoformat(timespec="seconds"))
    today = db.spend_since(conn, today_cutoff)
    week = db.spend_since(conn, week_cutoff)
    return (f"{'spend':<12} 今日 {_fmt_spend(today)} · {today['calls']} 次调用 · "
            f"{_fmt_tokens(today['tokens'])} tokens（近 7 天 {_fmt_spend(week)}）")


def _human_decision_count(conn, since_iso: str) -> int:
    """Human decisions decided at/after `since_iso` (#182, #222).

    Only rows a person decided count: `mark_auto_approved` records
    `auto_approved_because` in detail, and those grants were never a decision.
    """
    row = conn.execute(
        "SELECT COUNT(*) c FROM approvals "
        "WHERE status IN ('approved','rejected') AND decided_at IS NOT NULL "
        "AND decided_at >= ? "
        "AND COALESCE(detail, '') NOT LIKE '%auto_approved_because%'",
        (since_iso,),
    ).fetchone()
    return int(row["c"] or 0)


def _decisions_line(conn) -> str:
    """`status`'s human-decision count over the last 30 days (#182).

    The window is fixed at 30 days, so "is human intervention dropping?" is
    readable day to day.
    """
    cutoff = ((datetime.now(timezone.utc) - timedelta(days=30))
              .isoformat(timespec="seconds"))
    n = _human_decision_count(conn, cutoff)
    return f"{'decisions':<12} 近 30 天人工决定 {n} 次"


_MONEY_SYMBOL = {"USD": "$", "CNY": "¥", "EUR": "€", "GBP": "£",
                "JPY": "¥", "HKD": "HK$"}


def _fmt_cap(amount: float, currency: str) -> str:
    """The cap as the operator wrote it: $2.00, ¥15, €20, 200 JPY.

    USD keeps two decimals (it is the ledger's unit); other currencies trim the
    trailing zeros so a written "¥15" reads back as ¥15, not ¥15.00.
    """
    if currency == "USD":
        return f"${amount:.2f}"
    text = f"{amount:.2f}".rstrip("0").rstrip(".")
    symbol = _MONEY_SYMBOL.get(currency)
    return f"{symbol}{text}" if symbol else f"{text} {currency}"


def _fmt_approx_usd(usd: float) -> str:
    """Dollar translation for a foreign cap, marked ≈ by the caller.

    Two decimals match the documented line, but a cap below a cent would read
    "$0.00"; keep enough digits there so the number still says something.
    """
    return f"${usd:.2f}" if usd >= 0.01 else f"${usd:.4f}"


def _budget_line(conn) -> str:
    """`status`'s daily-cap line, always shown (#51 step 2, #75).

    The ledger is USD, so the dollar numbers are the measured values. A cap
    written in another currency is translated for the reader only: the ≈ marks
    it as a conversion, never a replacement for the measured spend. A cap in an
    unknown currency is reported here instead of crashing the status command;
    the worker itself refuses to start (worker.daily_budget).
    """
    import worker
    try:
        state = worker.budget_state(conn)
    except worker.BudgetConfigError as exc:
        return f"{'budget':<12} 配置错误：{exc}"
    cap = _fmt_cap(state["amount"], state["currency"]) + " 上限"
    if state["currency"] != "USD":
        cap += f"（≈{_fmt_approx_usd(state['budget'])}）"
    if state["halted"]:
        return (f"{'budget':<12} halted —— 今日 ${state['spent']:.2f} / "
                f"{cap}，超支 ${state['spent'] - state['budget']:.2f}；"
                f"明天 00:00 自动恢复（已暂停领活，"
                f"python src/cli.py budget --continue 可放行今天）")
    if state.get("override"):
        return (f"{'budget':<12} 今日 ${state['spent']:.2f} / "
                f"{cap} · 今日已人工放行（明天 00:00 恢复限制）")
    return (f"{'budget':<12} 今日 ${state['spent']:.2f} / "
            f"{cap}· 未超")


def cmd_status(args) -> int:
    conn = connect(args)
    counts = {
        "events": conn.execute("SELECT status, COUNT(*) c FROM events GROUP BY status").fetchall(),
        "deliveries": conn.execute("SELECT status, COUNT(*) c FROM deliveries GROUP BY status").fetchall(),
        "approvals": conn.execute("SELECT status, COUNT(*) c FROM approvals GROUP BY status").fetchall(),
    }
    print(f"库: {args.db or db.DEFAULT_DB}")
    print(_worker_line(conn))
    phase = _phase_line(conn)
    if phase:
        print(phase)
    for line in _source_lines(conn):
        print(line)
    print()
    for table, rows in counts.items():
        if not rows:
            print(f"{table:<12} (空)")
            continue
        parts = ", ".join(f"{r['status']}={r['c']}" for r in rows)
        print(f"{table:<12} {parts}")
    print(_spend_line(conn))
    print(_decisions_line(conn))
    budget = _budget_line(conn)
    if budget:
        print(budget)
    conn.close()
    return 0


def cmd_digest(args) -> int:
    """Send the accumulated progress as one message, now (#147).

    The daily flush happens by itself on the first drain of a new local day;
    this command is the manual trigger the issue asks for, and it takes
    everything still parked -- today's included.
    """
    conn = connect(args)
    try:
        did = outbox.flush_digest(conn)
        if did is None:
            print("没有攒下来的进展。")
            return 0
        stats = outbox.drain(conn)
        print(f"摘要已发（投递 #{did}）：{stats}")
    finally:
        conn.close()
    return 0


def cmd_approvals(args) -> int:
    conn = connect(args)
    sql = "SELECT * FROM approvals"
    if not args.all:
        sql += " WHERE status IN ('waiting','approved') AND executed_at IS NULL"
    rows = conn.execute(sql + " ORDER BY id").fetchall()
    if not rows:
        print("没有待批准的项。" if not args.all else "approvals 表是空的。")
    else:
        print("待批准（批准后 worker 会执行）：" if not args.all else "全部审批记录：")
        for r in rows:
            print(_fmt_row(r))
        if not args.all:
            print(f"\n批准: python src/cli.py approve <id>   |   拒绝: python src/cli.py reject <id>")
    conn.close()
    return 0


def _decide(args, approved: bool) -> int:
    conn = connect(args)
    try:
        row = conn.execute("SELECT * FROM approvals WHERE id=?", (args.id,)).fetchone()
        if row is None:
            print(f"审批 #{args.id} 不存在", file=sys.stderr)
            return 1
        if row["status"] != "waiting":
            print(f"审批 #{args.id} 已经是 {row['status']}，不再改动", file=sys.stderr)
            return 1
        db.decide_approval(conn, args.id, approved, note=getattr(args, "note", None))
        verb = "已批准" if approved else "已拒绝"
        print(f"{verb} #{args.id}：{row['action']}")
        if approved:
            print("worker 下一轮会执行它（若 worker 没在跑，启动 `python src/worker.py --repo cmyyy/wick`）")
        return 0
    finally:
        conn.close()


def cmd_approve(args) -> int:
    return _decide(args, True)


def cmd_reject(args) -> int:
    return _decide(args, False)


def cmd_retry(args) -> int:
    """Put a finished event back in the queue. The only retry the system has.

    done/failed are terminal: claim_next only ever picks `pending`, and dedupe
    means the same issue will not be enqueued twice. Without this command a
    second run on a task is impossible by hand as well as by machine, so the
    progress file a run writes could never be read by a later run.

    attempts is kept: it is the attempt counter, not a retry counter, and the
    next claim makes it N+1 -- which is also what keeps the old attempt's late
    writes fenced off.
    """
    conn = connect(args)
    try:
        row = conn.execute("SELECT id, status, attempts FROM events WHERE id=?",
                           (args.id,)).fetchone()
        if row is None:
            print(f"事件 #{args.id} 不存在", file=sys.stderr)
            return 1
        if row["status"] not in ("done", "failed"):
            print(f"事件 #{args.id} 当前是 {row['status']}，只有 done/failed 能 retry",
                  file=sys.stderr)
            return 1
        cur = conn.execute(
            "UPDATE events SET status='pending', worker_id=NULL, heartbeat_at=NULL, "
            "updated_at=? WHERE id=? AND status IN ('done','failed')",
            (db.now(), args.id),
        )
        conn.commit()
        if cur.rowcount != 1:
            print(f"事件 #{args.id} 状态刚刚变了，没有重排", file=sys.stderr)
            return 1
        print(f"已重排事件 #{args.id}（attempts={row['attempts']} 保留，"
              f"下次领取是 attempt {row['attempts'] + 1}）")
        return 0
    finally:
        conn.close()


def _cancel_pending(conn, event_id: int) -> bool:
    """Delete one not-yet-started event; False when it is no longer pending.

    Deleting the row IS the cancellation for this tier: nothing started, so
    there is nothing to mark, and claim_next() cannot see it any more. No new
    status and no migration -- a cancelled event has no meaning to anyone.

    The `status='pending'` predicate is the race guard, not decoration: the row
    was read a moment before this runs, and a worker can claim it in between.
    Without the predicate this DELETE would take a row that is already running,
    leaving the worker to finish against a row that no longer exists.
    """
    cur = conn.execute("DELETE FROM events WHERE id=? AND status='pending'", (event_id,))
    conn.commit()
    return cur.rowcount == 1


def _event_worktree(row) -> Path:
    """The worktree sandbox.create() made for this attempt, derived not read.

    Only a finished run records its worktree (in the approval detail), so a
    running event has no column to read it from. The branch name and the path
    both come from sandbox.branch_name(), so recomputing here cannot drift from
    what the run is actually using.
    """
    import agent
    import sandbox
    payload = json.loads(row["payload"] or "{}")
    repo_dir = Path(payload["repo_dir"]) if payload.get("repo_dir") else SELF_ROOT
    number = agent._issue_number(payload)
    branch = sandbox.branch_name(row["id"], number if number is not None else "?",
                                 row["attempts"])
    return sandbox.WORKTREE_ROOT / repo_dir.name / branch.replace("/", "-")


def _parse_process_lines(text: str) -> list[tuple[int, str]]:
    pairs = []
    for line in text.splitlines():
        head, sep, cmd = line.strip().partition("\t")
        if not sep:
            head, sep, cmd = line.strip().partition(" ")
        if not sep or not head.isdigit():
            continue
        pairs.append((int(head), cmd.strip()))
    return pairs


def _process_command_lines() -> list[tuple[int, str]]:
    """(pid, command line) for every process we can read, with no new dependency.

    Windows: Win32_Process through CIM/PowerShell. `wmic` is not on current
    Windows builds and psutil would be a dependency this repo does not take.
    POSIX: `ps`. Rows without a readable command line (system processes) are
    skipped instead of guessed at.

    #300: a CIM query under load can time out or return nothing. Retrying
    before reporting "no processes" keeps callers (cancel, the cli selftest)
    from mistaking a slow WMI response for a vanished process.
    """
    if os.name == "nt":
        # One output line per process: a CommandLine contains the whole prompt,
        # newlines included, so the newlines are folded to spaces before the
        # `pid<TAB>commandline` line is emitted. Otherwise the parser would keep
        # only the first fragment of the command line and miss the path.
        script = r"""
$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8
Get-CimInstance Win32_Process | Where-Object { $_.CommandLine } | ForEach-Object {
    $line = $_.CommandLine.Replace("`r", " ").Replace("`n", " ").Replace("`t", " ")
    "$($_.ProcessId)`t$line"
}
"""
        pairs: list[tuple[int, str]] = []
        for attempt in range(3):
            try:
                p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                                    "-Command", script],
                                   capture_output=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                p = None
            text = ""
            if p is not None:
                raw = p.stdout or b""
                for enc in ("utf-8", "gbk", "mbcs"):
                    try:
                        text = raw.decode(enc)
                        break
                    except (UnicodeDecodeError, LookupError):
                        continue
            pairs = _parse_process_lines(text)
            if pairs:
                return pairs
            if attempt < 2:
                time.sleep(1.0)
        return pairs
    try:
        p = subprocess.run(["ps", "-eww", "-o", "pid=,args="], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
    except (OSError, subprocess.SubprocessError):
        return []
    return _parse_process_lines(p.stdout or "")


def _pids_matching(needle: str) -> list[int]:
    """PIDs whose command line contains `needle`, excluding this process.

    The needle is the one thing adapter.run puts on the child's command line:
    the rendered prompt names the worktree, and `<host> -p <profile> -z
    <prompt>` passes it as argv. Case-insensitive because Windows paths are.
    """
    target = needle.lower()
    me = os.getpid()
    return sorted({pid for pid, cmd in _process_command_lines()
                   if pid != me and target in cmd.lower()})


def _kill_process_tree(pid: int) -> str:
    """`taskkill /F /T` on Windows, SIGKILL elsewhere; one line for the caller.

    /T is the point on Windows, not /F: the host wrapper runs the prompt
    through cmd.exe and may have spawned children of its own, and killing only
    the parent would leave the model run going while the event says cancelled.
    On POSIX there is no tree walk here; the matched pid is the host process
    itself.
    """
    if os.name == "nt":
        p = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=60)
        raw = (p.stdout or p.stderr or b"").strip()
        for enc in ("utf-8", "gbk", "mbcs"):
            try:
                lines = raw.decode(enc).strip().splitlines()
                return lines[0] if lines else f"exit {p.returncode}"
            except (UnicodeDecodeError, LookupError):
                continue
        return f"exit {p.returncode}"
    os.kill(pid, signal.SIGKILL)
    return f"SIGKILL {pid}"


CANCEL_ERROR = "人工取消"


def cmd_cancel(args) -> int:
    """Cancel one event, in one of two tiers (#118).

    A pending event never started, so deleting the row is the whole
    cancellation. A running event has to become `failed` with the reason
    recorded, and its process tree killed -- in that order, deliberately:
    killing first makes adapter.run raise, which the worker settles like a
    crash/timeout while the row still says `running`; that settlement can put the
    event back to pending, so the cancelled work just runs again. With the row
    already `failed`, the worker's fence drops the late result and
    requeue_stale() (which only reclaims `running`) cannot bring it back.

    done/failed are refused: a finished event has no cancellation to perform,
    and `retry` is the verb that belongs to it. An unknown id is an error, never
    a silent success -- "cancelled nothing" and "cancelled it" must be
    distinguishable by exit code.
    """
    conn = connect(args)
    try:
        row = conn.execute("SELECT id, status, attempts, payload FROM events WHERE id=?",
                           (args.event_id,)).fetchone()
        if row is None:
            print(f"事件 #{args.event_id} 不存在", file=sys.stderr)
            return 1
        if row["status"] in ("done", "failed"):
            print(f"事件 #{args.event_id} 已经是 {row['status']}，已结束的事没有取消的意义"
                  f"（要再跑一次用 retry）", file=sys.stderr)
            return 1
        if row["status"] == "pending":
            if not _cancel_pending(conn, args.event_id):
                print(f"事件 #{args.event_id} 状态刚刚变了（可能已被 worker 领走），没有删除；"
                      f"正在运行就加 --force", file=sys.stderr)
                return 1
            print(f"已取消事件 #{args.event_id}（还没开始，直接删掉）")
            return 0

        if not args.force:
            print(f"事件 #{args.event_id} 正在运行，直接删会留下一个拿着已消失的行跑完的 "
                  f"worker；加 --force 标 failed 并杀掉进程树", file=sys.stderr)
            return 1

        # attempts is part of the fence: the derived worktree belongs to this
        # attempt, and a row reclaimed and re-claimed in between is a different
        # run whose process must not be killed by mistake.
        cur = conn.execute(
            "UPDATE events SET status='failed', error=?, updated_at=? "
            "WHERE id=? AND attempts=? AND status='running'",
            (CANCEL_ERROR, db.now(), args.event_id, row["attempts"]),
        )
        conn.commit()
        if cur.rowcount != 1:
            print(f"事件 #{args.event_id} 状态刚刚变了，没有改动", file=sys.stderr)
            return 1
        worktree = _event_worktree(row)
        # Full path first: two repos with the same event id share a leaf name.
        # The leaf fallback keeps this usable from a shell that does not export
        # WICK_WORKTREES (a resident worker started elsewhere usually does): the
        # root the run used may differ, but the branch directory name still names
        # this event and attempt and nobody else's.
        pids = _pids_matching(str(worktree)) or _pids_matching(worktree.name)
        if not pids:
            print(f"事件 #{args.event_id} 已标 failed（{CANCEL_ERROR}），但没找到命令行含 "
                  f"{worktree} 的进程（可能已经退出）", file=sys.stderr)
            return 0
        for pid in pids:
            note = _kill_process_tree(pid)
            print(f"事件 #{args.event_id} 已标 failed（{CANCEL_ERROR}），"
                  f"杀掉进程 {pid}：{note}")
        return 0
    finally:
        conn.close()


def cmd_schedule(args) -> int:
    """Queue a followup by hand, the same way the agent queues its own (#14)."""
    conn = connect(args)
    try:
        eid, created = db.schedule_followup(conn, args.when, args.what)
        verb = f"已排 followup #{eid}" if created else f"已存在 followup #{eid}（dedupe 命中，未重复入队）"
        print(f"{verb}：{args.when} {args.what}")
        return 0
    except ValueError as exc:
        print(f"排不上：{exc}（时间要 ISO 8601，且必须在将来）", file=sys.stderr)
        return 1
    finally:
        conn.close()


def _parse_every(raw: str) -> int:
    """`24h` / `30m` / `60s` / `1d` / bare seconds -> positive seconds."""
    m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", str(raw), re.I)
    if not m:
        raise ValueError(f"--every 认不出：{raw!r}（示例：24h、3600、30m）")
    n = int(m.group(1))
    factor = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2).lower()]
    total = n * factor
    if total <= 0:
        raise ValueError("--every 必须大于 0")
    return total


def _fmt_every(seconds: int) -> str:
    if seconds % 3600 == 0:
        return f"{seconds // 3600}h"
    if seconds % 60 == 0:
        return f"{seconds // 60}m"
    return f"{seconds}s"


def _parse_timer_at(raw: str) -> str:
    """`HH:MM` (next local occurrence) or ISO time -> UTC now()-layout stamp."""
    text = str(raw).strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", text)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if hh > 23 or mm > 59:
            raise ValueError(f"--at 不是合法时间：{raw!r}")
        now_local = datetime.now().astimezone()
        cand = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= now_local:
            cand += timedelta(days=1)
        return cand.astimezone(timezone.utc).isoformat(timespec="seconds")
    ts = db.parse_due_at(text)
    if ts <= db.now():
        raise ValueError(f"到期时间已经过去：{raw}")
    return ts


def _fmt_local_stamp(stamp: str) -> str:
    try:
        dt = datetime.fromisoformat(str(stamp))
    except ValueError:
        return str(stamp)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def cmd_timer_add(args) -> int:
    """Add one periodic timer; the worker's tick turns it into inbox events."""
    try:
        every_s = _parse_every(args.every)
        due_at = _parse_timer_at(args.at)
    except ValueError as exc:
        print(f"排不上 timer：{exc}", file=sys.stderr)
        return 1
    payload = {"title": args.title}
    kind = db.timer_source_type(payload)
    conn = connect(args)
    try:
        cur = conn.execute(
            "INSERT INTO timers (every_s, due_at, payload, created_at) VALUES (?,?,?,?)",
            (every_s, due_at, json.dumps(payload, ensure_ascii=False), db.now()),
        )
        conn.commit()
        tid = cur.lastrowid
        print(f"已排 timer #{tid}（{kind}，每 {_fmt_every(every_s)}，"
              f"下次 {_fmt_local_stamp(due_at)}）：{args.title}")
        return 0
    finally:
        conn.close()


def cmd_timer_list(args) -> int:
    """List periodic timers: kind / every / next due / title."""
    conn = connect(args)
    try:
        rows = conn.execute("SELECT * FROM timers ORDER BY id").fetchall()
        if not rows:
            print("没有 timer。")
            return 0
        for r in rows:
            try:
                payload = json.loads(r["payload"] or "{}")
                if not isinstance(payload, dict):
                    payload = {}
            except ValueError:
                payload = {}
            kind = db.timer_source_type(payload)
            title = payload.get("title") or "(无标题)"
            print(f"  #{r['id']:<3} [{kind:<8}] every={_fmt_every(r['every_s'])} "
                  f"due={_fmt_local_stamp(r['due_at'])} {title}")
        return 0
    finally:
        conn.close()


def cmd_timer_rm(args) -> int:
    """Delete one periodic timer; unknown id is an error, not a silent success."""
    conn = connect(args)
    try:
        cur = conn.execute("DELETE FROM timers WHERE id=?", (args.id,))
        conn.commit()
        if cur.rowcount != 1:
            print(f"timer #{args.id} 不存在", file=sys.stderr)
            return 1
        print(f"已删除 timer #{args.id}")
        return 0
    finally:
        conn.close()


def cmd_enqueue(args) -> int:
    """Queue a task by hand so the worker picks it up like any other event (#30).

    source_id defaults to timestamp + random suffix. db.now() alone only has
    second resolution, and dedupe_key is UNIQUE: two dispatches in the same
    second silently collapsed into one row (#38 F1). Pass --id to deliberately
    re-use an id and hit dedupe.

    When the payload names an issue -- --number, or a title that *is* the issue
    ("实现 #161") -- the row still lands as `manual` but its dedupe_key becomes
    the issue's `github_issue:{repo}#{number}` (#165). poll derives exactly that
    identity, so whichever path runs first, the other one becomes a duplicate
    instead of a second event that burns a second run. --id is the escape hatch
    for a deliberate re-dispatch: it keeps the timestamp identity, so it never
    collapses into an issue event.

    --repo-dir names the local checkout the run may change (#55); it defaults to
    this repo. Three checks gate it before anything is queued: the directory
    exists, it is a git work tree, and its origin parses to owner/name. The slug
    is recorded in the payload so the worktree and the PR hit that repo, not a
    guess. --allow-code is the gray-release gate: without it only .md files may
    change (#55), and any other file fails the run loudly.
    """
    repo_dir = Path(args.repo_dir).expanduser() if args.repo_dir else SELF_ROOT
    reason = _repo_dir_reason(repo_dir)
    if reason:
        print(reason, file=sys.stderr)
        return 1
    conn = connect(args)
    try:
        # #165: the number decides whether this dispatch IS an issue. Read it
        # before the payload so a title-parsed number also names the branch and
        # the prompt's 编号, instead of only steering dedupe.
        number = args.number
        if number is None and not args.id:
            m = _TITLE_ISSUE.match(args.title)
            if m:
                number = int(m.group(1))
        sid = args.id or f"{db.now()}-{uuid.uuid4().hex[:6]}"
        payload = {"title": args.title, "repo_dir": str(repo_dir),
                   "repo": _repo_slug(repo_dir)}
        if number is not None:
            payload["number"] = number
        if getattr(args, "allow_code", False):
            payload["allow_code"] = True
        identity = (("github_issue", f"{payload['repo']}#{number}")
                    if number is not None and not args.id else None)
        eid, created = db.enqueue(conn, "manual", sid, payload, dedupe_as=identity)
        conn.commit()
        if created:
            gate = "" if payload.get("allow_code") else "（未加 --allow-code：只允许改 .md）"
            print(f"已派活 #{eid}（manual:{sid}）：{args.title}{gate}")
        else:
            # #165: say which event already owns the task, and how to run it
            # again -- a done/failed job deduped here is not "queued", and the
            # operator would otherwise wait for a run that will never happen.
            row = conn.execute("SELECT status FROM events WHERE id=?", (eid,)).fetchone()
            status = row["status"] if row else "?"
            hint = (f"；再跑一次用 python src/cli.py retry {eid}"
                    if status in ("done", "failed") else "")
            print(f"已存在 #{eid}（{status}，dedupe 命中，未重复入队）：{args.title}{hint}")
        return 0
    finally:
        conn.close()


def cmd_budget(args) -> int:
    """Today's budget state, or approve/revoke continuing today (#283).

    The approval is stored as today's cutoff date under worker's meta key, so
    the worker's claim gate and this command agree on what "today" means and
    yesterday's approval expires without anyone clearing it. Both mutations are
    idempotent: repeating them writes the same value and prints the same line.
    """
    import worker
    conn = connect(args)
    try:
        if getattr(args, "clear", False):
            db.set_meta(conn, worker.BUDGET_OVERRIDE_KEY, "")
            print("已撤销今天的放行（若仍超限，明天零点前保持暂停）")
            return 0
        if getattr(args, "continue_", False):
            db.set_meta(conn, worker.BUDGET_OVERRIDE_KEY, db.day_cutoff()[:10])
            print("今天已放行（明天零点恢复限制）")
            return 0
        try:
            state = worker.budget_state(conn)
        except worker.BudgetConfigError as exc:
            print(f"预算配置错误：{exc}", file=sys.stderr)
            return 1
        cap = _fmt_cap(state["amount"], state["currency"])
        if state["currency"] != "USD":
            cap += f"（≈{_fmt_approx_usd(state['budget'])}）"
        print(f"今日 ${state['spent']:.2f} / {cap}")
        print(f"halted={state['halted']} override={state['override']}")
        if state["override"]:
            print("今日已人工放行（明天零点恢复限制）")
        elif state["halted"]:
            print("已暂停领活；今天要继续：python src/cli.py budget --continue")
        return 0
    finally:
        conn.close()


def cmd_pause(args) -> int:
    """Stop handing out manual work; other sources keep running (#30).

    A switch in meta, not a deleted row: the queued work stays queued and resumes
    where it was, which is what makes this a usable escape hatch.
    """
    conn = connect(args)
    try:
        db.set_meta(conn, "manual_paused", "0" if args.off else "1")
        conn.commit()
        if args.off:
            print("已恢复：manual 派活会重新被领走")
        else:
            print("已暂停：manual 派活不再被领走（已入队的还在，--off 恢复）")
        return 0
    finally:
        conn.close()


def _ask(label: str, default: str, secret: bool = False) -> str:
    """One wizard question. Enter keeps `default`; a secret is never echoed."""
    shown = "" if secret else (f" [{default}]" if default else "")
    prompt = f"{label}{shown}: "
    raw = getpass.getpass(prompt) if secret else input(prompt)
    return raw.strip() or default


def _guess_repo() -> str:
    """owner/name of the current directory's origin, or "" when there is none."""
    try:
        return _repo_slug(Path.cwd())
    except RuntimeError:
        return ""


def cmd_init(args) -> int:
    """Ask three questions, write them once, and never ask again (#163).

    Installing wick used to mean typing thirteen WICK_* variables by hand. Twelve
    of them have a default in the module that reads them, so only repo, token and
    delivery target have no sensible default -- those are the three asked here,
    and they go into config.path(), which every entry point loads at import.

    The flags exist so the wizard is scriptable (and so the self-check can drive
    it without a terminal): an answer given on the command line skips its
    question. `--token ""` means "use `gh auth token`" and is not stored.
    """
    current = config.read()
    # Nothing to read from stdin under CI/a pipe: every question must be a flag.
    if not sys.stdin.isatty() and None in (args.repo, args.token, args.target):
        print("非交互环境：--repo / --token / --target 三个都要给（见 wick init --help）",
              file=sys.stderr)
        return 1

    repo = args.repo if args.repo is not None else _ask(
        "要轮询的 GitHub 仓库（owner/name）", current.get(config.REPO) or _guess_repo())
    repo = repo.strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        print(f"仓库要写成 owner/name，收到的是 {repo!r}", file=sys.stderr)
        return 1

    token = args.token if args.token is not None else _ask(
        "GitHub token（回车＝用 gh auth token，不落盘）", "", secret=True)
    target = args.target if args.target is not None else _ask(
        "投递目标（feishu:oc_xxx，或直接给 chat_id）", current.get(config.TARGET) or "")
    target = target.strip()
    if not target:
        print("投递目标不能为空：没有它，结果只会停在 deliveries 队列里发不出去",
              file=sys.stderr)
        return 1

    try:
        written = config.save({config.REPO: repo, config.TOKEN: token,
                               config.TARGET: target})
    except config.ConfigError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(f"已写入 {written}")
    print(f"  {config.REPO}={repo}")
    print(f"  {config.TOKEN}={'（已保存）' if token.strip() else '（不存盘，用 gh auth token）'}")
    print(f"  {config.TARGET}={target}")
    print("其余 12 个 WICK_* 变量走代码里的默认，要改再写进同一个文件（或 export）。")
    print("下一步：起常驻 worker（wick-worker），或在仓库里照 README「快速开始」派第一条任务。")
    return 0


# ---------------------------------------------------------------- selftest

def _selftest() -> int:
    """Self-check: status counts, pending list, and approve once-and-only-once."""
    import io
    import tempfile
    import time
    from contextlib import redirect_stderr, redirect_stdout

    # ignore_cleanup_errors: on Windows the sqlite WAL/SHM files of a just-closed
    # connection can still be held for a moment, which made cleanup raise after
    # every assertion had already passed.
    original_daily = os.environ.get("WICK_DAILY_BUDGET")
    os.environ["WICK_DAILY_BUDGET"] = "1000"  # budget cases below set their own cap
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        path = Path(td) / "wick.db"
        conn = db.connect(path)
        eid, _ = db.enqueue(conn, "github_issue", "cmyyy/wick#1", {"title": "outbox 节流算错"})
        assert eid is not None
        # #10 fenced every write a lease owns: claim first, and ask for the approval
        # while the event is still running (the fence refuses a finished event).
        claimed = db.claim_next(conn, "cli-selftest")
        assert claimed is not None and claimed["id"] == eid
        aid = db.request_approval(conn, eid, "提 PR",
                                  {"repo": "cmyyy/wick", "number": 1, "title": "outbox 节流算错"},
                                  worker_id="cli-selftest", attempts=claimed["attempts"])
        assert aid is not None, "running 状态下应该能插审批"
        db.finish_event(conn, eid, "done", "cli-selftest", claimed["attempts"])
        db.add_delivery(conn, eid, "已处理")
        conn.close()

        def run(fn, *, db_path=None, **kw) -> tuple[int, str]:
            # stderr goes into the same buffer: a refused command explains itself
            # there, and the assertions below need to see that text too.
            # repo_dir=None: enqueue's default, same as omitting --repo-dir.
            kw.setdefault("repo_dir", None)
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                rc = fn(argparse.Namespace(db=str(db_path or path), **kw))
            return rc, buf.getvalue()

        # enqueue (#30): a hand-queued task lands as a manual event the worker can
        # claim, and the same call twice is deduped rather than silently doubled.
        rc, out = run(cmd_enqueue, title="改一下 CONFIG 注释", number=None, id="固定-id")
        assert rc == 0 and "已派活" in out, out
        rc2, out2 = run(cmd_enqueue, title="改一下 CONFIG 注释", number=None, id="固定-id")
        assert rc2 == 0 and "dedupe 命中" in out2, out2
        c = db.connect(path)
        row = c.execute("SELECT source_type, source_id, payload FROM events "
                        "WHERE source_id='固定-id'").fetchone()
        assert row["source_type"] == "manual", row["source_type"]
        first_payload = json.loads(row["payload"])
        assert first_payload["title"] == "改一下 CONFIG 注释"
        # #55: no --repo-dir means this checkout, recorded by path and by slug.
        assert first_payload["repo_dir"] == str(SELF_ROOT), first_payload
        assert first_payload["repo"] == _repo_slug(SELF_ROOT), first_payload

        # F1 (#38): db.now() only has second resolution, so two dispatches in one
        # second used to collapse into a single row. Pin the clock and dispatch
        # twice with no --id: both must land.
        real_now = db.now
        db.now = lambda: "2026-11-25T00:00:00+00:00"
        try:
            rc, out = run(cmd_enqueue, title="同秒第一条", number=None, id=None)
            assert rc == 0 and "已派活" in out, out
            rc, out = run(cmd_enqueue, title="同秒第二条", number=None, id=None)
            assert rc == 0 and "已派活" in out, out
        finally:
            db.now = real_now
        same_second = c.execute(
            "SELECT COUNT(*) c FROM events WHERE source_type='manual' "
            "AND json_extract(payload, '$.title') LIKE '同秒第%'").fetchone()["c"]
        assert same_second == 2, f"同秒派两条只入队了 {same_second} 条"

        # #55: --repo-dir is the local checkout a run may change, and all three
        # checks must refuse before anything is queued. The refusal has to be a
        # non-zero exit code, or the caller cannot tell "dispatched" from
        # "refused": printed text plus rc 0 looks like success to every shell.
        before = c.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
        missing = Path(td) / "没有这个目录"
        plain = Path(td) / "plain-dir"
        plain.mkdir()
        no_origin = Path(td) / "no-origin"
        no_origin.mkdir()
        subprocess.run(["git", "init", "-q", str(no_origin)], check=True)
        for label, bad_dir, must in (
                ("目录不存在", missing, "目录不存在"),
                ("不是 git 仓库", plain, "不是 git 工作区"),
                ("没有 origin", no_origin, "origin")):
            rc, out = run(cmd_enqueue, title=f"被拒-{label}", repo_dir=str(bad_dir),
                          number=None, id=None)
            assert rc == 1 and must in out, (label, out)
        after = c.execute("SELECT COUNT(*) c FROM events").fetchone()["c"]
        assert after == before, f"被拒绝的派活还是写进了 events 表：{before} -> {after} 行"
        assert c.execute("SELECT COUNT(*) c FROM events WHERE "
                         "json_extract(payload, '$.title') LIKE '被拒-%'").fetchone()["c"] == 0

        # #55: _repo_slug recognises the four origin shapes and refuses to guess
        # at anything else -- the slug decides which repo the approval pushes to.
        slug_repo = Path(td) / "slug-repo"
        slug_repo.mkdir()
        subprocess.run(["git", "init", "-q", str(slug_repo)], check=True)
        for url in ("git@github.com:cmyyy/wick.git", "git@github.com:cmyyy/wick",
                    "https://github.com/cmyyy/wick.git", "https://github.com/cmyyy/wick"):
            subprocess.run(["git", "-C", str(slug_repo), "remote", "remove", "origin"],
                           capture_output=True)
            subprocess.run(["git", "-C", str(slug_repo), "remote", "add", "origin", url],
                           check=True)
            assert _repo_slug(slug_repo) == "cmyyy/wick", url
        subprocess.run(["git", "-C", str(slug_repo), "remote", "set-url", "origin",
                        "https://gitlab.com/a/b"], check=True)
        try:
            _repo_slug(slug_repo)
        except RuntimeError:
            pass
        else:
            raise AssertionError("gitlab 地址应该解析不出来，而不是被猜成一个 slug")

        # F6 (#38, #55): the gray-release gate is recorded in the payload, so the
        # run itself can refuse non-.md changes; enqueue says so out loud.
        rc, out = run(cmd_enqueue, title="只改文档", number=None, id=None, allow_code=False)
        assert rc == 0 and "--allow-code" in out, out
        rc, out = run(cmd_enqueue, title="改代码", number=None, id=None, allow_code=True)
        assert rc == 0 and "未加 --allow-code" not in out, out
        gate_row = c.execute("SELECT payload FROM events WHERE "
                             "json_extract(payload, '$.title')='改代码'").fetchone()
        assert json.loads(gate_row["payload"]).get("allow_code") is True, gate_row["payload"]

        # #165: the same issue must not be queued by both paths. A hand dispatch
        # that names the issue ("实现 #161", or --number) shares poll's
        # `github_issue:repo#N` dedupe key, so whichever path comes second is a
        # duplicate. Its own DB: the queue below is counted by later assertions.
        dpath = Path(td) / "dedupe.db"
        dconn = db.connect(dpath)
        slug = _repo_slug(SELF_ROOT)

        # Order 1, manual first then poll: poll's enqueue must find the row and
        # create nothing, or the worker runs the same issue twice.
        rc, out = run(cmd_enqueue, db_path=dpath, title="实现 #161", number=None,
                      id=None, allow_code=True)
        assert rc == 0 and "已派活" in out, out
        _eid, created = db.enqueue(dconn, "github_issue", f"{slug}#161",
                                   {"title": "poll 捞到的同一条"})
        assert created is False, "manual 派过的 issue 又被 poll 建了一条事件"
        assert dconn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 1, \
            [dict(r) for r in dconn.execute("SELECT id, source_type, source_id FROM events")]

        # Order 2, poll first then manual: the dispatch must report the existing
        # event instead of queueing a second one.
        db.enqueue(dconn, "github_issue", f"{slug}#162", {"title": "poll 先捞到"})
        rc, out = run(cmd_enqueue, db_path=dpath, title="实现 #162", number=None,
                      id=None)
        assert rc == 0 and "已存在" in out and "已派活" not in out, out
        rows = dconn.execute("SELECT source_type, source_id FROM events "
                             "WHERE dedupe_key=?",
                             (db.dedupe_key("github_issue", f"{slug}#162"),)).fetchall()
        assert len(rows) == 1 and rows[0]["source_type"] == "github_issue", \
            [dict(r) for r in rows]

        # The shared key must not change what the row IS: a hand dispatch still
        # lands as `manual` (claim_batch keeps it alone, pause still parks it),
        # and the payload carries the number that named it.
        mrow = dconn.execute("SELECT source_type, source_id, payload FROM events "
                             "WHERE dedupe_key=?",
                             (db.dedupe_key("github_issue", f"{slug}#161"),)).fetchone()
        assert mrow is not None and mrow["source_type"] == "manual", dict(mrow or {})
        assert json.loads(mrow["payload"])["number"] == 161, mrow["payload"]

        # A title that merely mentions a number is not that issue: deduping it
        # against unrelated work would silently drop a real task.
        rc, out = run(cmd_enqueue, db_path=dpath, title="按 #161 的评审意见改",
                      number=None, id=None)
        assert rc == 0 and "已派活" in out, out
        dconn.close()

        # pause (#30): excluding manual must not hide a github_issue sitting in the
        # same queue -- otherwise the escape hatch is just a stop button.
        db.enqueue(c, "github_issue", "cmyyy/wick#99", {"title": "issue 那条"})
        c.commit()
        got = db.claim_next(c, "cli-selftest", exclude_sources=("manual",))
        assert got is not None and got["source_type"] == "github_issue", dict(got) if got else None
        c.close()
        assert not [r for r in db.connect(path).execute("SELECT id FROM events WHERE source_id='固定-id' AND status='running'")]

        rc, out = run(cmd_status)
        assert rc == 0 and "events" in out and "deliveries" in out, out
        assert "queued=1" in out, out
        # #51/#73: the finished event above ran but was never priced (cost_usd
        # NULL, as an unknown-priced model leaves it). That must read "$?", never
        # "0" and never "$0.00": an unpriced run spent an unknown amount, and the
        # old two-state version rendered it "0" -- indistinguishable from a window
        # that never ran. Check the spend line itself: the always-on budget line
        # legitimately prints the measured $0.00 spent today.
        spend_out = next(ln for ln in out.splitlines() if ln.startswith("spend"))
        assert "今日 $? ·" in spend_out, out
        assert "$0.00" not in spend_out, out

        # #51: a priced run renders the documented one-liner. Drive the real
        # columns through record_usage, then read them back via `status`.
        spend_path = Path(td) / "spend.db"
        sconn = db.connect(spend_path)
        db.enqueue(sconn, "manual", "spend-1", {"title": "花了钱"})
        sev = db.claim_next(sconn, "cli-spend")
        assert sev is not None
        assert db.record_usage(sconn, sev["id"], "cli-spend", sev["attempts"],
                               cost_usd=0.41, api_calls=37, total_tokens=214_000)
        assert db.finish_event(sconn, sev["id"], "done", "cli-spend", sev["attempts"])
        sconn.close()
        spend_buf = io.StringIO()
        with redirect_stdout(spend_buf):
            assert cmd_status(argparse.Namespace(db=str(spend_path))) == 0
        spent = spend_buf.getvalue()
        assert "$0.41 · 37 次调用 · 214k tokens（近 7 天 $0.41）" in spent, spent

        # #182: decisions line counts only human approve/reject in the last 30
        # days. Auto-approved, expired and older decisions do not count.
        dec_path = Path(td) / "decisions.db"
        dconn = db.connect(dec_path)
        d_ok = db.request_approval(dconn, None, "提 PR", {"n": 1})
        d_no = db.request_approval(dconn, None, "提 PR", {"n": 2})
        d_auto = db.request_approval(dconn, None, "提 PR", {"n": 3})
        d_old = db.request_approval(dconn, None, "提 PR", {"n": 4})
        assert d_ok and d_no and d_auto and d_old
        db.decide_approval(dconn, d_ok, True)
        db.decide_approval(dconn, d_no, False)
        db.mark_auto_approved(dconn, d_auto, "risk 判定可逆")
        db.decide_approval(dconn, d_old, True)
        old_at = ((datetime.now(timezone.utc) - timedelta(days=31))
                  .isoformat(timespec="seconds"))
        dconn.execute("UPDATE approvals SET decided_at=? WHERE id=?", (old_at, d_old))
        dconn.execute(
            "INSERT INTO approvals (event_id, action, detail, status, created_at, decided_at) "
            "VALUES (NULL, '提 PR', '{}', 'expired', ?, ?)", (old_at, old_at))
        dconn.commit()
        dconn.close()
        dec_buf = io.StringIO()
        with redirect_stdout(dec_buf):
            assert cmd_status(argparse.Namespace(db=str(dec_path))) == 0
        dec_line = next(ln for ln in dec_buf.getvalue().splitlines()
                        if ln.startswith("decisions"))
        assert dec_line == "decisions    近 30 天人工决定 2 次", dec_line
        # Nobody decided anything: the line still shows 0, not an error/omission.
        zero_path = Path(td) / "decisions-zero.db"
        db.connect(zero_path).close()
        zero_buf = io.StringIO()
        with redirect_stdout(zero_buf):
            assert cmd_status(argparse.Namespace(db=str(zero_path))) == 0
        zero_line = next(ln for ln in zero_buf.getvalue().splitlines()
                         if ln.startswith("decisions"))
        assert zero_line == "decisions    近 30 天人工决定 0 次", zero_line

        # #73: the remaining spend states. An empty window prints "0" (never ran,
        # so never spent) and a fully priced window prints a plain amount; adding
        # an unpriced run to that same window turns it into a floor, "$0.05+".
        # `runs` comes from the SQL, so this also pins that column existing.
        def spend_line_for(db_path) -> str:
            buf = io.StringIO()
            with redirect_stdout(buf):
                assert cmd_status(argparse.Namespace(db=str(db_path))) == 0
            return next(ln for ln in buf.getvalue().splitlines() if ln.startswith("spend"))

        mix_path = Path(td) / "mix.db"
        xconn = db.connect(mix_path)
        db.enqueue(xconn, "manual", "mix-priced", {"title": "有价"})
        xrow = db.claim_next(xconn, "cli-mix")
        assert xrow is not None
        assert db.record_usage(xconn, xrow["id"], "cli-mix", xrow["attempts"],
                               cost_usd=0.05, api_calls=3, total_tokens=100)
        assert db.finish_event(xconn, xrow["id"], "done", "cli-mix", xrow["attempts"])
        window = db.spend_since(xconn, db.day_cutoff())
        assert window["runs"] == 1 and window["priced"] == 1, dict(window)
        priced_line = spend_line_for(mix_path)
        assert "今日 $0.05 ·" in priced_line and "+" not in priced_line, priced_line

        db.enqueue(xconn, "manual", "mix-unpriced", {"title": "没价"})
        xrow = db.claim_next(xconn, "cli-mix-2")
        assert xrow is not None
        assert db.finish_event(xconn, xrow["id"], "done", "cli-mix-2", xrow["attempts"])
        window = db.spend_since(xconn, db.day_cutoff())
        assert window["runs"] == 2 and window["priced"] == 1, dict(window)
        xconn.close()
        mixed_line = spend_line_for(mix_path)
        assert "今日 $0.05+ ·" in mixed_line, mixed_line

        empty_path = Path(td) / "empty.db"
        db.connect(empty_path).close()
        empty_line = spend_line_for(empty_path)
        assert "今日 0 ·" in empty_line and "近 7 天 0）" in empty_line, empty_line

        # #51 step 2 / #75: the budget line is always shown now, in both the
        # measured USD and (when the cap was written in another currency) its
        # ≈ conversion. At exactly the cap it must still halt (>=, not >). The
        # ≈ is mandatory: a conversion is a translation, not the measured spend.
        saved_fx = os.environ.get("WICK_FX")
        os.environ.pop("WICK_FX", None)
        try:
            os.environ["WICK_DAILY_BUDGET"] = "0.40"
            halted_buf = io.StringIO()
            with redirect_stdout(halted_buf):
                assert cmd_status(argparse.Namespace(db=str(spend_path))) == 0
            halted = halted_buf.getvalue()
            assert "budget" in halted and "halted" in halted, halted
            assert "今日 $0.41 / $0.40 上限，超支 $0.01；明天 00:00 自动恢复" in halted, halted
            assert "budget --continue" in halted, halted

            # #283: `budget` shows today's state; --continue lifts the halt for
            # today (idempotently), status says so, and --clear puts it back.
            rc, out = run(cmd_budget, db_path=spend_path, continue_=False, clear=False)
            assert rc == 0 and "halted=True" in out and "override=False" in out, out
            rc, first = run(cmd_budget, db_path=spend_path, continue_=True, clear=False)
            assert rc == 0 and "今天已放行" in first, first
            rc, second = run(cmd_budget, db_path=spend_path, continue_=True, clear=False)
            assert rc == 0 and second == first, (first, second)
            import worker as worker_mod
            bconn = db.connect(spend_path)
            try:
                bstate = worker_mod.budget_state(bconn)
                assert bstate["halted"] is False and bstate["override"] is True, bstate
                meta = db.get_meta(bconn, worker_mod.BUDGET_OVERRIDE_KEY)
                assert meta == db.day_cutoff()[:10], meta
            finally:
                bconn.close()
            ov_buf = io.StringIO()
            with redirect_stdout(ov_buf):
                assert cmd_status(argparse.Namespace(db=str(spend_path))) == 0
            assert "今日已人工放行" in ov_buf.getvalue(), ov_buf.getvalue()
            rc, out = run(cmd_budget, db_path=spend_path, continue_=False, clear=True)
            assert rc == 0 and "已撤销" in out, out
            bconn = db.connect(spend_path)
            try:
                bstate = worker_mod.budget_state(bconn)
                assert bstate["halted"] is True and bstate["override"] is False, bstate
            finally:
                bconn.close()

            os.environ["WICK_DAILY_BUDGET"] = "0.41"  # exactly at the cap
            cap_buf = io.StringIO()
            with redirect_stdout(cap_buf):
                assert cmd_status(argparse.Namespace(db=str(spend_path))) == 0
            assert "halted" in cap_buf.getvalue(), cap_buf.getvalue()

            os.environ["WICK_DAILY_BUDGET"] = "1.00"
            fine_buf = io.StringIO()
            with redirect_stdout(fine_buf):
                assert cmd_status(argparse.Namespace(db=str(spend_path))) == 0
            fine = fine_buf.getvalue()
            assert "budget" in fine and "未超" in fine, fine
            assert "halted" not in fine, fine
            assert "≈" not in fine, fine  # USD needs no translation

            # ¥15 at the default rate is ≈$2.11, so $0.41 is under the cap. The
            # line must keep the written currency prominent and mark the dollar
            # figure with ≈. Comparing 15 as dollars would make this line read
            # "未超" with a nonsensical cap and the default-rate case below red.
            os.environ["WICK_DAILY_BUDGET"] = "¥15"
            cny_buf = io.StringIO()
            with redirect_stdout(cny_buf):
                assert cmd_status(argparse.Namespace(db=str(spend_path))) == 0
            cny = cny_buf.getvalue()
            assert "¥15 上限（≈$2.11）· 未超" in cny, cny

            # An unknown currency is a config error, not a crash and not $15.
            os.environ["WICK_DAILY_BUDGET"] = "15 KRW"
            bad_buf = io.StringIO()
            with redirect_stdout(bad_buf):
                assert cmd_status(argparse.Namespace(db=str(spend_path))) == 0
            bad = bad_buf.getvalue()
            assert "配置错误" in bad and "KRW" in bad, bad
        finally:
            if saved_fx is None:
                os.environ.pop("WICK_FX", None)
            else:
                os.environ["WICK_FX"] = saved_fx
            os.environ["WICK_DAILY_BUDGET"] = "1000"

        # #49: `status` reports the worker pulse's age and freshness. A fresh beat
        # reads alive; one older than worker.HEARTBEAT_STALE reads STALE with the
        # dead-process hint. Delete the reader or the freshness branch and this
        # block goes red -- the counts above would stay green on their own.
        import worker as worker_mod
        live_stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        hb = db.connect(path)
        db.set_meta(hb, worker_mod.HEARTBEAT_KEY, f"DESKTOP-x#123|fix|{live_stamp}")
        hb.close()
        rc, out = run(cmd_status)
        assert rc == 0 and "alive" in out and "DESKTOP-x#123, fix" in out, out

        old_stamp = (datetime.now(timezone.utc)
                     - timedelta(seconds=worker_mod.HEARTBEAT_STALE + 5)).isoformat(timespec="seconds")
        hb = db.connect(path)
        db.set_meta(hb, worker_mod.HEARTBEAT_KEY, f"DESKTOP-x#123|fix|{old_stamp}")
        hb.close()
        rc, out = run(cmd_status)
        assert rc == 0 and "STALE" in out and "进程可能已死" in out, out
        assert "alive" not in out, out

        # #52: the phase line. It appears only while an event is running, names
        # the phase and its age, and marks STALLED past that phase's own
        # threshold. The 400s prompt case is the mutation guard: it is fresh for
        # prompt (750s) but would be STALLED under a single small global number;
        # the 301s checks case is STALLED, so a single large global number fails
        # there too.
        import worker as worker_mod
        pconn = db.connect(path)
        peid, _ = db.enqueue(pconn, "manual", "phase-selftest", {"title": "阶段显示"})
        assert peid is not None
        pconn.execute("UPDATE events SET status='running', worker_id='cli-selftest-phase', "
                      "attempts=1, heartbeat_at=? WHERE id=?", (db.now(), peid))
        pconn.commit()

        worker_mod.set_phase(pconn, peid, "prompt")
        rc, out = run(cmd_status)
        phase_lines = [ln for ln in out.splitlines() if ln.startswith("phase")]
        assert len(phase_lines) == 1, out
        assert f"事件 #{peid}" in phase_lines[0] and "prompt" in phase_lines[0], out
        assert "STALLED" not in phase_lines[0], out

        def phase_at(phase: str, seconds_ago: float) -> None:
            stamp = (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)) \
                .isoformat(timespec="seconds")
            db.set_meta(pconn, worker_mod.PHASE_KEY,
                        json.dumps({"event_id": peid, "phase": phase, "since": stamp}))

        phase_at("prompt", 400)
        rc, out = run(cmd_status)
        assert "prompt" in out and "STALLED" not in out, out

        phase_at("checks", 301)
        rc, out = run(cmd_status)
        assert "STALLED" in out and "300s" in out, out
        assert f"事件 #{peid}" in out and "checks" in out, out

        phase_at("prompt", 751)
        rc, out = run(cmd_status)
        assert "STALLED" in out and "750s" in out, out

        # Idle: the event finished, so the phase row stays behind but the line
        # must not. This is what keeps a stale meta value from looking like work.
        prow = pconn.execute("SELECT attempts FROM events WHERE id=?", (peid,)).fetchone()
        assert prow is not None
        db.finish_event(pconn, peid, "done", "cli-selftest-phase", prow["attempts"])
        rc, out = run(cmd_status)
        assert not [ln for ln in out.splitlines() if ln.startswith("phase")], out
        assert "STALLED" not in out, out
        pconn.close()

        # #214: the external watchdog. A fresh heartbeat + fresh poll stays
        # silent; a stale heartbeat sends one message naming worker and stamp;
        # an immediate rerun stays quiet via the state file; 24h later it
        # repeats; recovery sends one line; corrupt state is treated as absent.
        wd_path = Path(td) / "watchdog.db"
        wd_state = Path(td) / "watchdog.state.json"
        wd_log = Path(td) / "watchdog_sent.log"
        wd_script = Path(td) / "watchdog_send.py"
        wd_script.write_text(
            "import json, pathlib, sys\n"
            f"p = pathlib.Path({str(wd_log)!r})\n"
            "with p.open('a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(sys.argv[1], ensure_ascii=False) + '\\n')\n",
            encoding="utf-8")
        saved_wd = {k: os.environ.get(k) for k in
                    ("WICK_SEND_CMD", "WICK_WATCHDOG_STATE",
                     "WICK_SEND_TARGET", "FEISHU_HOME_CHANNEL")}
        os.environ["WICK_SEND_CMD"] = f'"{sys.executable}" "{wd_script}"'
        os.environ["WICK_WATCHDOG_STATE"] = str(wd_state)
        os.environ.pop("WICK_SEND_TARGET", None)
        os.environ.pop("FEISHU_HOME_CHANNEL", None)
        try:
            import worker as worker_mod
            wconn = db.connect(wd_path)
            wnow = datetime.now(timezone.utc)

            def wd_set(beat_age: float | None, poll_age: float | None) -> None:
                if beat_age is None:
                    db.set_meta(wconn, worker_mod.HEARTBEAT_KEY, "")
                else:
                    stamp = (wnow - timedelta(seconds=beat_age)).isoformat(timespec="seconds")
                    db.set_meta(wconn, worker_mod.HEARTBEAT_KEY, f"wd#1|fix|{stamp}")
                if poll_age is None:
                    db.set_meta(wconn, worker_mod.POLL_OK_KEY, "")
                else:
                    stamp = (wnow - timedelta(seconds=poll_age)).isoformat(timespec="seconds")
                    db.set_meta(wconn, worker_mod.POLL_OK_KEY, stamp)

            def wd_sent() -> list[str]:
                if not wd_log.exists():
                    return []
                return [json.loads(line) for line in
                        wd_log.read_text(encoding="utf-8").splitlines() if line.strip()]

            def wd_run() -> tuple[int, str]:
                buf = io.StringIO()
                with redirect_stdout(buf), redirect_stderr(buf):
                    rc = cmd_watchdog(argparse.Namespace(db=str(wd_path)))
                return rc, buf.getvalue()

            # Normal: fresh heartbeat and fresh poll -> no send, exit 0.
            wd_set(5, 5)
            rc, out = wd_run()
            assert rc == 0 and not wd_sent(), (rc, out, wd_sent())

            # Stale heartbeat -> exactly one send mentioning worker and the stamp.
            stale_ago = worker_mod.HEARTBEAT_STALE + 120
            wd_set(stale_ago, 5)
            rc, out = wd_run()
            sent = wd_sent()
            assert rc == 0 and len(sent) == 1, (rc, out, sent)
            assert "worker" in sent[0] and "断了" in sent[0], sent[0]
            stale_stamp = (wnow - timedelta(seconds=stale_ago)).strftime("%Y-%m-%d %H:%M:%S")
            assert stale_stamp in sent[0], sent[0]
            assert json.loads(wd_state.read_text(encoding="utf-8"))["alerted"] is True

            # Immediate rerun while still broken -> suppressed by state file.
            rc, out = wd_run()
            assert rc == 0 and len(wd_sent()) == 1, (rc, out, wd_sent())

            # Still broken after 24h -> resend once, keeping the original since.
            st = json.loads(wd_state.read_text(encoding="utf-8"))
            since_before = st["since"]
            st["last_sent"] = (wnow - timedelta(hours=25)).isoformat(timespec="seconds")
            wd_state.write_text(json.dumps(st), encoding="utf-8")
            rc, out = wd_run()
            sent = wd_sent()
            assert rc == 0 and len(sent) == 2, (rc, out, sent)
            st = json.loads(wd_state.read_text(encoding="utf-8"))
            assert st["since"] == since_before, st

            # Recovery -> one recovery message, alerted reset.
            wd_set(5, 5)
            rc, out = wd_run()
            sent = wd_sent()
            assert rc == 0 and len(sent) == 3 and "恢复" in sent[-1], (rc, out, sent)
            assert json.loads(wd_state.read_text(encoding="utf-8"))["alerted"] is False

            # Poll stalled alone -> alert names GitHub polling.
            wd_set(5, worker_mod.GITHUB_INTERVAL * 10 + 120)
            rc, out = wd_run()
            sent = wd_sent()
            assert rc == 0 and len(sent) == 4 and "GitHub" in sent[-1], (rc, out, sent)

            # Corrupt state file = never written, never a crash: alert goes out
            # again and the file is rewritten as valid JSON.
            wd_state.write_text("{not json", encoding="utf-8")
            rc, out = wd_run()
            sent = wd_sent()
            assert rc == 0 and len(sent) == 5, (rc, out, sent)
            assert json.loads(wd_state.read_text(encoding="utf-8"))["alerted"] is True
            wconn.close()
        finally:
            for k, v in saved_wd.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        rc, out = run(cmd_approvals, all=False)
        assert rc == 0 and f"#{aid}" in out and "cmyyy/wick#1" in out, out

        rc, out = run(cmd_approve, id=aid)
        assert rc == 0 and "已批准" in out, out
        rc, out = run(cmd_approve, id=aid)  # already decided: refused, no traceback
        assert rc == 1, out
        rc, out = run(cmd_approve, id=aid + 99)
        assert rc == 1, out

        # Omitting --db (args.db is None) must fall back to db.DEFAULT_DB.
        # db.connect(None) would override the default and crash on Path(None).
        original_default = db.DEFAULT_DB
        db.DEFAULT_DB = Path(td) / "fallback.db"
        try:
            empty_buf = io.StringIO()
            with redirect_stdout(empty_buf):
                rc = cmd_status(argparse.Namespace(db=None))
            assert rc == 0, "args.db=None 应该回退到 db.DEFAULT_DB，不是崩"
            assert (Path(td) / "fallback.db").exists(), "回退后的库文件没被创建"
            # #51: an empty DB must still render spend, and "nothing spent" is
            # "0", not "$0.00" (no pricing data is not the same as free). The
            # always-on budget line may legitimately show the measured $0.00.
            empty_out = empty_buf.getvalue()
            empty_spend = next(ln for ln in empty_out.splitlines() if ln.startswith("spend"))
            assert "今日 0" in empty_spend, empty_out
            assert "$0.00" not in empty_spend, empty_out
        finally:
            db.DEFAULT_DB = original_default

        # P0-1: retry is the only path that gives a task a second run (done and
        # failed are terminal, and dedupe keeps the issue from being enqueued
        # again). done -> pending, attempts kept, and claim_next must take it.
        rc, out = run(cmd_retry, id=eid)
        assert rc == 0 and "已重排" in out, out
        conn = db.connect(path)
        again = db.claim_next(conn, "cli-selftest-2")
        assert again is not None and again["id"] == eid, dict(again or {})
        assert again["attempts"] == claimed["attempts"] + 1, dict(again)
        conn.close()
        # Only a finished event can be retried; a claimed (running) one cannot.
        rc, out = run(cmd_retry, id=eid)
        assert rc == 1, ("running 事件不该被 retry", out)
        rc, out = run(cmd_retry, id=eid + 99)
        assert rc == 1, out

        # #118 cancel, A tier: a pending event never started, so the row is
        # deleted and a second cancel reports it gone. The status predicate in
        # the DELETE is the race guard: a row claimed between the read and the
        # delete must survive. This is called directly because cmd_cancel
        # re-reads the status first, so the race itself cannot be staged through
        # the command -- and this is exactly the mutation the ticket names:
        # drop `AND status='pending'` and the running row disappears here.
        cancel_path = Path(td) / "cancel.db"
        cconn = db.connect(cancel_path)

        def run_cancel(event_id, force=False) -> tuple[int, str]:
            buf = io.StringIO()
            with redirect_stdout(buf), redirect_stderr(buf):
                rc = cmd_cancel(argparse.Namespace(db=str(cancel_path),
                                                   event_id=event_id, force=force))
            return rc, buf.getvalue()

        gone_id, _ = db.enqueue(cconn, "manual", "cancel-pending", {"title": "还没开始"})
        assert gone_id is not None
        cconn.commit()
        rc, out = run_cancel(gone_id)
        assert rc == 0 and "已取消" in out, out
        assert cconn.execute("SELECT 1 FROM events WHERE id=?", (gone_id,)).fetchone() is None
        rc, out = run_cancel(gone_id)
        assert rc == 1 and "不存在" in out, out

        race_id, _ = db.enqueue(cconn, "manual", "cancel-race", {"title": "刚被领走"})
        assert race_id is not None
        cconn.commit()
        raced = db.claim_next(cconn, "cli-cancel-race")
        assert raced is not None and raced["id"] == race_id
        assert _cancel_pending(cconn, race_id) is False, \
            "DELETE 少了 status='pending'，会把正在跑的行删掉"
        assert cconn.execute("SELECT status FROM events WHERE id=?",
                             (race_id,)).fetchone()["status"] == "running"
        db.finish_event(cconn, race_id, "failed", "cli-cancel-race", raced["attempts"],
                        "测试收尾")

        # B tier: running is refused without --force, and with it the status must
        # land failed BEFORE the kill -- reversed, the worker would see the child
        # die while the row still says running and requeue the cancelled work.
        # A real process carrying the derived worktree path on its command line
        # is spawned, so taskkill /F /T is exercised, not stubbed.
        # Unique per selftest process: `_event_worktree` uses repo_dir.name and
        # the event id/attempt (both constant here), so a shared name made
        # concurrent selftests kill each other's fake process (#300).
        run_id, _ = db.enqueue(
            cconn, "manual", "cancel-running",
            {"title": "跑一半要停",
             "repo_dir": str(Path(td) / f"cancel-repo-{os.getpid()}")})
        assert run_id is not None
        cconn.commit()
        crow = db.claim_next(cconn, "cli-cancel")
        assert crow is not None and crow["id"] == run_id
        wt = _event_worktree(crow)
        fake = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)",
                                 str(wt)])
        try:
            deadline = time.time() + 90
            while fake.pid not in _pids_matching(str(wt)):
                if fake.poll() is not None:
                    raise AssertionError(
                        f"假进程提前退出（{fake.returncode}），命令行里找不到 {wt}")
                if time.time() > deadline:
                    raise AssertionError(f"假进程的命令行里找不到 {wt}")
                time.sleep(0.5)
            rc, out = run_cancel(run_id)
            assert rc == 1 and "--force" in out, out
            assert cconn.execute("SELECT status FROM events WHERE id=?",
                                 (run_id,)).fetchone()["status"] == "running", \
                "拒绝取消时不能动 running 事件"
            # Pin the order the ticket calls out: the row must already be failed
            # when the kill happens. Reversed, the worker would see the child die
            # while the row still says running and requeue the cancelled work;
            # the final state alone would not catch that.
            global _kill_process_tree
            real_kill = _kill_process_tree
            seen_at_kill = []

            def spy_kill(pid):
                seen_at_kill.append(tuple(cconn.execute(
                    "SELECT status, error FROM events WHERE id=?", (run_id,)).fetchone()))
                return real_kill(pid)

            _kill_process_tree = spy_kill
            try:
                rc, out = run_cancel(run_id, force=True)
            finally:
                _kill_process_tree = real_kill
            assert rc == 0 and CANCEL_ERROR in out and "杀掉进程" in out, out
            assert seen_at_kill and all(s == ("failed", CANCEL_ERROR) for s in seen_at_kill), \
                f"杀进程时状态还不是 failed：{seen_at_kill}"
            row = cconn.execute("SELECT status, error FROM events WHERE id=?",
                                (run_id,)).fetchone()
            assert row["status"] == "failed" and row["error"] == CANCEL_ERROR, dict(row)
            assert db.requeue_stale(cconn) == 0, "取消的事件被 requeue 了"
            assert cconn.execute("SELECT status FROM events WHERE id=?",
                                 (run_id,)).fetchone()["status"] == "failed"
            fake.wait(timeout=20)
            assert fake.poll() is not None, "进程树没被杀掉"
            # done/failed are terminal: force does not change that.
            rc, out = run_cancel(run_id, force=True)
            assert rc == 1 and "没有取消的意义" in out, out
        finally:
            if fake.poll() is None:
                fake.kill()
                fake.wait(timeout=10)
        cconn.close()

        # #290: timer add/list/rm. 03:00 rolls to the next local occurrence;
        # kinds come from the title (dreaming vs timer); bad input is refused.
        timer_path = Path(td) / "timers.db"
        rc, out = run(cmd_timer_add, db_path=timer_path, every="24h",
                      at="03:00", title="每日巡检")
        assert rc == 0 and "已排 timer" in out, out
        rc, out = run(cmd_timer_add, db_path=timer_path, every="3600",
                      at="2099-01-01T03:00:00+00:00", title="dreaming")
        assert rc == 0 and "dreaming" in out, out
        rc, out = run(cmd_timer_add, db_path=timer_path, every="0",
                      at="03:00", title="坏间隔")
        assert rc == 1, out
        rc, out = run(cmd_timer_add, db_path=timer_path, every="1h",
                      at="2000-01-01T00:00:00+00:00", title="过去时间")
        assert rc == 1, out
        tconn = db.connect(timer_path)
        trows = tconn.execute("SELECT * FROM timers ORDER BY id").fetchall()
        assert len(trows) == 2, [dict(r) for r in trows]
        t1, t2 = trows
        assert t1["every_s"] == 86400, dict(t1)
        assert json.loads(t1["payload"])["title"] == "每日巡检"
        due_local = datetime.fromisoformat(t1["due_at"]).astimezone()
        assert (due_local.hour, due_local.minute) == (3, 0), due_local
        assert t1["due_at"] > db.now(), "03:00 的下次 due 应该在将来"
        assert t2["every_s"] == 3600, dict(t2)
        assert json.loads(t2["payload"])["title"] == "dreaming"
        rc, out = run(cmd_timer_list, db_path=timer_path)
        assert rc == 0 and "每日巡检" in out and "dreaming" in out, out
        assert f"#{t1['id']}" in out and "24h" in out and "1h" in out, out
        rc, out = run(cmd_timer_rm, db_path=timer_path, id=t1["id"])
        assert rc == 0 and "已删除" in out, out
        assert tconn.execute("SELECT COUNT(*) c FROM timers").fetchone()["c"] == 1
        rc, out = run(cmd_timer_rm, db_path=timer_path, id=t1["id"])
        assert rc == 1 and "不存在" in out, out
        tconn.close()

    # #163: `wick init` writes the three answers and nothing else; the loader turns
    # them into env defaults, and a real export must still win over the file. Both
    # refusals matter too: a malformed repo and an empty target would otherwise be
    # stored and only fail much later, inside a poll or a delivery.
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as ctd:
        cfg = Path(ctd) / "config.json"
        keys = ("WICK_CONFIG", "WICK_REPO", "WICK_GITHUB_TOKEN", "WICK_SEND_TARGET")
        saved_cfg = {k: os.environ.pop(k, None) for k in keys}
        os.environ["WICK_CONFIG"] = str(cfg)
        try:
            def run_init(**kw) -> tuple[int, str]:
                buf = io.StringIO()
                with redirect_stdout(buf), redirect_stderr(buf):
                    rc = cmd_init(argparse.Namespace(**{"repo": None, "token": None,
                                                        "target": None, **kw}))
                return rc, buf.getvalue()

            rc, out = run_init(repo="cmyyy/probe", token="tok-1", target="feishu:oc_p")
            assert rc == 0 and "已写入" in out, out
            assert config.read() == {"WICK_REPO": "cmyyy/probe",
                                     "WICK_GITHUB_TOKEN": "tok-1",
                                     "WICK_SEND_TARGET": "feishu:oc_p"}, config.read()

            # A bad repo and an empty target are refused before the file is touched;
            # stored, they would only blow up later inside a poll or a delivery.
            rc, out = run_init(repo="不是/owner name", token="", target="feishu:oc_p")
            assert rc == 1 and "owner/name" in out, out
            assert config.read()["WICK_REPO"] == "cmyyy/probe", "校验失败也写了文件"
            rc, out = run_init(repo="cmyyy/probe", token="", target="  ")
            assert rc == 1 and "投递目标" in out, out

            # Re-running to change one answer keeps the others (the token is typed once).
            rc, _ = run_init(repo="cmyyy/probe", token="", target="feishu:oc_p2")
            assert rc == 0 and config.read()["WICK_GITHUB_TOKEN"] == "tok-1", config.read()

            assert config.load() == {"WICK_REPO": "cmyyy/probe",
                                     "WICK_GITHUB_TOKEN": "tok-1",
                                     "WICK_SEND_TARGET": "feishu:oc_p2"}, "文件没进环境"
            # config.repo() is what worker.main() falls back to when --repo is
            # omitted, so this is the installed-user path: no flag, still polled.
            assert config.repo() == "cmyyy/probe", config.repo()
            os.environ["WICK_SEND_TARGET"] = "feishu:from_shell"
            config.load()
            assert os.environ["WICK_SEND_TARGET"] == "feishu:from_shell", \
                "export 必须压过配置文件"
        finally:
            for k, v in saved_cfg.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    if original_daily is None:
        os.environ.pop("WICK_DAILY_BUDGET", None)
    else:
        os.environ["WICK_DAILY_BUDGET"] = original_daily
    print("cli.py selftest OK: 状态计数 / worker 心跳 alive 与 STALE 显示 / 待批准列表 / "
          "批准一次且只一次 / 缺省 --db 回退 / retry 把 done 事件放回 pending 且保留 attempts / "
          "cancel 删 pending、拒绝 running 除非 --force、--force 先标 failed 再杀进程树且不 requeue / "
          "看门狗正常静默、心跳与轮询异常告警一次、24h 重发、恢复发一条、坏状态不崩 / "
          "预算行常显、外币上限带 ≈、限额处停、未知币种报错 / budget 查看与 --continue/--clear 幂等 / "
          "--repo-dir 三条校验各自拒绝且不入队 / _repo_slug 认四种 origin 形态且拒绝猜 / "
          "手派点名的 issue 与 poll 共用去重键（两种顺序各只一条）/ "
          "timer add/list/rm（kind、every、下次 due、坏输入拒绝）/ "
          "init 只写三问、拒绝坏 repo 与空目标、重跑保留旧答案、export 压过配置文件")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="wick CLI")
    ap.add_argument("--db", default=None, help="数据库路径（默认 WICK_DB 或 ~/.wick/wick.db）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="各表状态计数").set_defaults(func=cmd_status)
    sub.add_parser("watchdog", help="外部看门狗：单次健康检查，异常发飞书（#214）").set_defaults(
        func=cmd_watchdog)
    sub.add_parser("digest", help="把攒下的进展合成一条摘要发出去（#147）").set_defaults(
        func=cmd_digest)
    sub.add_parser("selftest", help="自检").set_defaults(func=lambda _args: _selftest())

    p = sub.add_parser("approvals", help="列出待批准项")
    p.add_argument("--all", action="store_true", help="包含已决策和已执行的")
    p.set_defaults(func=cmd_approvals)

    for name, fn, desc in (("approve", cmd_approve, "批准"), ("reject", cmd_reject, "拒绝")):
        p = sub.add_parser(name, help=desc)
        p.add_argument("id", type=int)
        p.add_argument("--note", default=None, help="给原会话的说明（驳回时带回）")
        p.set_defaults(func=fn)

    p = sub.add_parser("retry", help="把 done/failed 事件重新排回 pending（保留 attempts）")
    p.add_argument("id", type=int, help="事件 id（src/cli.py status 里能看到）")
    p.set_defaults(func=cmd_retry)
    p = sub.add_parser("cancel", help="取消一条事件：pending 直接删，running 用 --force 标 failed 并杀进程树")
    p.add_argument("event_id", type=int, help="事件 id（src/cli.py status 里能看到）")
    p.add_argument("--force", action="store_true",
                   help="正在运行的也取消：先标 failed（error=人工取消），再杀进程树")
    p.set_defaults(func=cmd_cancel)
    p = sub.add_parser("schedule", help="给未来的自己排一个 followup")
    p.add_argument("when", help="ISO 时间，如 2026-11-23T09:00:00+08:00（不带偏移按本机时区）")
    p.add_argument("what", help="到时候做什么")
    p.set_defaults(func=cmd_schedule)
    p = sub.add_parser("timer", help="周期 timer：到点变成一条事件（source_type=timer）")
    tsub = p.add_subparsers(dest="timer_cmd", required=True)
    pt = tsub.add_parser("add", help="新建一个周期 timer")
    pt.add_argument("--every", required=True, help="间隔，如 24h、3600、30m、1d")
    pt.add_argument("--at", required=True,
                    help="首次到期：HH:MM（本机时间，最近一次将来）或 ISO 时间")
    pt.add_argument("--title", required=True, help="任务说明（title=dreaming 会触发 dreaming 整理）")
    pt.set_defaults(func=cmd_timer_add)
    pt = tsub.add_parser("list", help="列出 timer：kind / every / 下次 due / title")
    pt.set_defaults(func=cmd_timer_list)
    pt = tsub.add_parser("rm", help="删除一个 timer")
    pt.add_argument("id", type=int, help="timer id（timer list 里能看到）")
    pt.set_defaults(func=cmd_timer_rm)
    p = sub.add_parser("enqueue", help="派一条活给 worker（issue #30）")
    p.add_argument("--title", required=True, help="要做什么")
    p.add_argument("--repo-dir", default=None,
                   help="目标仓库的本地 clone 路径（默认本仓库）")
    p.add_argument("--number", type=int, default=None,
                   help="关联的 issue 号（给了就按这个 issue 去重，与 poll 同一把钥匙）")
    p.add_argument("--id", default=None,
                   help="source_id（默认时间戳+随机后缀；同名重派需显式给，给了就不按 issue 去重）")
    p.add_argument("--allow-code", action="store_true",
                   help="允许改任何文件（默认只允许改 .md）")
    p.set_defaults(func=cmd_enqueue)
    p = sub.add_parser("pause", help="暂停/恢复 manual 派活")
    p.add_argument("--off", action="store_true", help="恢复派活")
    p.set_defaults(func=cmd_pause)
    p = sub.add_parser("budget", help="查看今日预算；--continue 放行今天，--clear 撤销")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--continue", dest="continue_", action="store_true",
                   help="今天继续领活（次日零点自动恢复限制）")
    g.add_argument("--clear", action="store_true", help="撤销当天放行")
    p.set_defaults(func=cmd_budget)
    p = sub.add_parser("init", help="配 repo / token / 投递目标，其余环境变量走默认（#163）")
    p.add_argument("--repo", default=None, help="要轮询的 GitHub 仓库（owner/name）")
    p.add_argument("--token", default=None,
                   help="GitHub token；给空串表示用 gh auth token、不落盘")
    p.add_argument("--target", default=None, help="投递目标，如 feishu:oc_xxx")
    p.set_defaults(func=cmd_init)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
