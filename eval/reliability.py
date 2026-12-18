"""D9 reliability acceptance — the three checks from issue #6 that can be automated.

    python eval/reliability.py --crash    # kill /F a real worker mid-run, restart, no double delivery
    python eval/reliability.py --zombie   # hung handler: does anything reclaim it within 3 minutes?
    python eval/reliability.py --dup      # same event enqueued 3x -> 1 row, 1 attempt, 1 delivery
    python eval/reliability.py --all      # all three, then write eval/report.md
    python eval/reliability.py --selftest # metric queries + fallbacks, no subprocesses

Everything is real: a real worker subprocess, a real sqlite file in a temp dir,
a real `taskkill /F`. Nothing is mocked except the model call — `WICK_HERMES_BIN`
points at a fake `hermes` that either reports immediately or hangs, which is how
a stuck handler is produced without a network or a model.

Every conclusion prints the SQL that produced it (issue #6, acceptance #6:
"数字全部可核实"). Exit code is 0 only when every check actually passed.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC))
import db  # noqa: E402

POLL = 1                   # worker loop interval during the drills (real default is 5s)
CRASH_WAIT = 240           # how long to wait for recovery after the restart
ZOMBIE_WINDOW = 200        # the acceptance criterion is "3 分钟内": measure 3.3 minutes
SAMPLE = 10                # heartbeat sampling period during the zombie drill


# ------------------------------------------------------------------ plumbing

def sql(db_path: Path, query: str, args: tuple = ()) -> list[dict]:
    """Read the real database the worker is writing to.

    Retried: a worker that was just `taskkill`ed can leave the WAL in flux for a
    moment, and the whole point of this drill is to read across exactly that.
    """
    last: Exception | None = None
    for attempt in range(5):
        conn = sqlite3.connect(str(db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(query, args).fetchall()]
        except sqlite3.OperationalError as exc:
            last = exc
            time.sleep(0.5 * (attempt + 1))
        finally:
            conn.close()
    raise RuntimeError(f"读库失败（重试 5 次）：{last}")


def one(db_path: Path, query: str, args: tuple = ()) -> dict | None:
    rows = sql(db_path, query, args)
    return rows[0] if rows else None


def age_seconds(ts: str | None) -> float | None:
    if not ts:
        return None
    then = datetime.fromisoformat(ts)
    return round((datetime.now(timezone.utc) - then).total_seconds(), 1)


def evidence(label: str, query: str, rows) -> None:
    print(f"  证据 · {label}")
    print(f"    $ sqlite3 wick.db \"{query.strip()}\"")
    if not rows:
        print("    -> （没有行）")
    for row in rows:
        print(f"    -> {json.dumps(row, ensure_ascii=False)}")


def status_of(db_path: Path, source_id: str) -> dict | None:
    return one(db_path,
               "SELECT id, status, worker_id, attempts, heartbeat_at, error "
               "FROM events WHERE source_id=?", (source_id,))


def fake_hermes(tmp: Path) -> Path:
    """A stand-in for `hermes`: reports a verdict, or hangs when told to."""
    py = tmp / "fake_hermes.py"
    py.write_text(
        "import os, sys, time\n"
        "if os.environ.get('FAKE_HERMES_SLOW') == '1':\n"
        "    print('（假 hermes）开始处理，卡住不下班', flush=True)\n"
        "    time.sleep(float(os.environ.get('FAKE_HERMES_SLEEP', '600')))\n"
        "print('判定：可处理')\n"
        "print('结论：可靠性演练用的假报告，没有真的改代码。')\n"
        "print('遗留：无')\n",
        encoding="utf-8",
    )
    # Windows cannot execute a .py directly through CreateProcess; one .cmd hop is
    # enough and keeps the fake itself pure Python (no shell quoting games).
    cmd = tmp / "fake_hermes.cmd"
    cmd.write_text(f'@echo off\r\n"{sys.executable}" "{py}" %*\r\n', encoding="utf-8")
    return cmd


def send_recorder(tmp: Path, tag: str) -> tuple[Path, Path]:
    """A WICK_SEND_CMD stand-in: one JSON line per send, so counting is exact.

    One log per check: a shared file would count another check's sends, which is
    exactly the kind of quiet cross-talk that makes a "1 次" claim worthless.
    """
    log = tmp / f"sent-{tag}.log"
    py = tmp / f"send_recorder_{tag}.py"
    py.write_text(
        "import json, pathlib, sys\n"
        f"p = pathlib.Path(r'{log}')\n"
        "with p.open('a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n",
        encoding="utf-8",
    )
    return py, log


def worker_env(tmp: Path, fake: Path, send_py: Path, slow: bool, db_path: Path) -> dict:
    env = dict(os.environ)
    env.update({
        "WICK_MODE": "analyze",           # no worktree, no self-checks: only the run itself
        "WICK_HERMES_BIN": str(fake),
        "WICK_PROGRESS_DIR": str(tmp / "progress"),
        "WICK_SEND_CMD": f'"{sys.executable}" "{send_py}"',
        "FAKE_HERMES_SLOW": "1" if slow else "0",
        "PYTHONIOENCODING": "utf-8",
        "WICK_DB": str(db_path),          # only so the worker's own log line names the drill db
    })
    return env


def start_worker(tmp: Path, db_path: Path, env: dict, tag: str, *, once: bool = False):
    argv = [sys.executable, str(SRC / "worker.py"), "--db", str(db_path)]
    argv += ["--once"] if once else ["--interval", str(POLL)]
    log = tmp / f"worker-{tag}.log"
    out = open(log, "w", encoding="utf-8")
    _LOG_HANDLES[id(out)] = out
    proc = subprocess.Popen(argv, cwd=str(PROJECT_ROOT), env=env, stdout=out,
                            stderr=subprocess.STDOUT, text=True)
    _PROC_LOGS[proc.pid] = log
    return proc


_LOG_HANDLES: dict[int, object] = {}
_PROC_LOGS: dict[int, Path] = {}


def stop_worker(proc, *, hard: bool = False) -> None:
    if proc.poll() is None:
        if hard:
            taskkill(proc.pid)
        else:
            proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=15)
    log = _PROC_LOGS.pop(proc.pid, None)
    if log is not None:
        for key, handle in list(_LOG_HANDLES.items()):
            if getattr(handle, "name", None) == str(log):
                handle.close()  # type: ignore[attr-defined]
                _LOG_HANDLES.pop(key, None)


def taskkill(pid: int) -> str:
    """`taskkill /F`, exactly the kill the acceptance test names. Tree-kill too:
    the stuck child (`fake hermes`) must not survive its parent."""
    try:
        p = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=60)
        raw = (p.stdout or p.stderr or b"").strip()
        # taskkill prints in the console codepage (GBK on a zh-CN Windows), not UTF-8.
        for enc in ("utf-8", "gbk", "mbcs"):
            try:
                return raw.decode(enc).strip().splitlines()[0]
            except (UnicodeDecodeError, LookupError, IndexError):
                continue
        return f"exit {p.returncode}"
    except FileNotFoundError:  # not Windows: SIGKILL is the equivalent
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        return f"SIGKILL {pid}"


def wait_for(db_path: Path, source_id: str, want: tuple[str, ...], timeout: float,
             on_sample=None) -> dict | None:
    """Poll the row until its status is one of `want` (or timeout). Returns the last row."""
    deadline = time.time() + timeout
    row = None
    while time.time() < deadline:
        row = status_of(db_path, source_id)
        if row and row["status"] in want:
            return row
        if on_sample:
            on_sample(row)
        time.sleep(2)
    return status_of(db_path, source_id)


def seed(db_path: Path, source_type: str, source_id: str, payload: dict) -> int:
    conn = db.connect(db_path)
    try:
        event_id, _ = db.enqueue(conn, source_type, source_id, payload)
        assert event_id is not None
        return event_id
    finally:
        conn.close()


def sent_count(log: Path) -> int:
    if not log.exists():
        return 0
    return len([line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()])


def digest_pending(db_path: Path, event_id: int | None = None) -> list[dict]:
    """Parked progress notices (#147): the delivery side for `progress` results.

    A result is delivered either as a `deliveries` row (needs_you) or as an
    entry in meta `outbox:digest_pending` (progress, sent only after a digest
    drain). This reads the latter; unreadable values count as empty, same as
    db._digest_entries.
    """
    rows = sql(db_path, "SELECT key, value FROM meta WHERE key=?", (db.DIGEST_PENDING,))
    if not rows:
        return []
    try:
        data = json.loads(rows[0]["value"])
    except ValueError:
        return []
    entries = [e for e in data if isinstance(e, dict)] if isinstance(data, list) else []
    if event_id is not None:
        entries = [e for e in entries if e.get("event_id") == event_id]
    return entries


DELIVERY_NOTE = (
    "投递口径：deliveries 行 或 meta outbox:digest_pending 里该 event 的条目"
    "（progress 先攒着，digest drain 后才计实际发出）"
)


# ------------------------------------------------------------------- checks

def check_dup(tmp: Path) -> dict:
    """同一条事件灌 3 次：只能有 1 行、1 次尝试、1 条投递。"""
    print("\n=== 3) 重复灌入（--dup）")
    db_path = tmp / "dup.db"
    fake, send_py, log = fake_hermes(tmp), *send_recorder(tmp, "dup")
    sid = "cmyyy/wick#600"

    conn = db.connect(db_path)
    rows = [db.enqueue(conn, "github_issue", sid, {"repo": "cmyyy/wick", "number": 600, "title": "重复灌入"})
            for _ in range(3)]
    conn.close()
    print(f"  三次 enqueue 的返回：{[(eid, created) for eid, created in rows]}")
    print("  $ sqlite3 wick.db \"SELECT COUNT(*) FROM events WHERE source_id='cmyyy/wick#600'\"")

    proc = start_worker(tmp, db_path, worker_env(tmp, fake, send_py, False, db_path), "dup", once=True)
    proc.wait(timeout=180)
    stop_worker(proc)

    events = sql(db_path, "SELECT id, source_type, source_id, status, attempts, error FROM events")
    deliveries = sql(db_path, "SELECT id, event_id, status, attempts, substr(body,1,40) AS body FROM deliveries")
    pending = digest_pending(db_path, events[0]["id"] if events else None)
    evidence("灌了三次之后 events 里有几行", "SELECT * FROM events", events)
    evidence("处理后的投递（deliveries 行）", "SELECT id, event_id, status, attempts, body FROM deliveries", deliveries)
    evidence("digest 待发", "SELECT key, value FROM meta WHERE key='outbox:digest_pending'",
             sql(db_path, "SELECT key, value FROM meta WHERE key=?", (db.DIGEST_PENDING,)))
    print(f"  worker 输出尾部：")
    for line in (tmp / "worker-dup.log").read_text(encoding="utf-8").strip().splitlines()[-3:]:
        print(f"    {line}")

    # Parked progress is only sent once the digest drains; a deliveries row is
    # sent once by drain. Under the #147 semantics both count as one delivery.
    delivery_entries = len(deliveries) + len(pending)
    sends = sent_count(log)
    expected_sends = len(deliveries)
    ok = (len(events) == 1 and events[0]["status"] == "done" and events[0]["attempts"] == 1
          and delivery_entries == 1 and sends == expected_sends)
    measured = (f"events={len(events)} 行（status={events[0]['status'] if events else '?'}，"
                f"attempts={events[0]['attempts'] if events else '?'}），"
                f"deliveries={len(deliveries)} 条，digest 待发={len(pending)} 条，"
                f"实际发出={sends} 次（{DELIVERY_NOTE}）")
    print(f"  判定：{'通过' if ok else '不通过'} — {measured}")
    return {"ok": ok, "name": "重复处理率 0（同一事件灌 3 次）", "measured": measured,
            "verdict": "通过" if ok else "不通过", "repro": "python eval/reliability.py --dup"}


def check_crash(tmp: Path) -> dict:
    """处理到一半 taskkill /F，重启后同一条事件重跑，且不重复投递。"""
    print("\n=== 1) 崩溃恢复（--crash）")
    db_path = tmp / "crash.db"
    fake, send_py, log = fake_hermes(tmp), *send_recorder(tmp, "crash")
    sid = "cmyyy/wick#601"
    seed(db_path, "github_issue", sid, {"repo": "cmyyy/wick", "number": 601, "title": "崩溃恢复"})

    first = start_worker(tmp, db_path, worker_env(tmp, fake, send_py, True, db_path), "crash-1")
    print(f"  启动 worker A（pid={first.pid}），假 hermes 卡住不返回")
    running = wait_for(db_path, sid, ("running",), timeout=90)
    assert running and running["status"] == "running", f"事件没进 running：{running}"
    time.sleep(3)  # let it sit "处理到一半", and let at least one beat land
    before = status_of(db_path, sid)
    evidence("kill 之前那一行", "SELECT id,status,worker_id,attempts,heartbeat_at FROM events WHERE source_id=?",
             [before])

    killed = taskkill(first.pid)
    stop_worker(first)
    print(f"  taskkill /F /T /PID {first.pid} -> {killed}")
    time.sleep(1)
    after_kill = status_of(db_path, sid)
    assert after_kill is not None
    evidence("kill 之后（行还挂在 running，心跳停在最后一拍）",
             "SELECT id,status,worker_id,attempts,heartbeat_at FROM events WHERE source_id=?", [after_kill])
    print(f"  心跳年龄 {age_seconds(after_kill['heartbeat_at'])}s，租约 LEASE_SECONDS={db.LEASE_SECONDS}s"
          f" —— 要等租约过期，requeue_stale 才敢收")

    second = start_worker(tmp, db_path, worker_env(tmp, fake, send_py, False, db_path), "crash-2")
    print(f"  重启 worker B（pid={second.pid}），这次假 hermes 立刻返回")
    seen = {"last": None}

    def sample(row):
        if row and row != seen["last"]:
            print(f"    [{time.strftime('%H:%M:%S')}] status={row['status']:<8} "
                  f"attempts={row['attempts']} 心跳年龄={age_seconds(row['heartbeat_at'])}s")
            seen["last"] = row

    final = wait_for(db_path, sid, ("done", "failed"), timeout=CRASH_WAIT, on_sample=sample)

    events = sql(db_path, "SELECT id, status, worker_id, attempts, error FROM events")
    deliveries = sql(db_path, "SELECT id, event_id, status, attempts FROM deliveries")
    pending = digest_pending(db_path, events[0]["id"] if events else None)
    stop_worker(second, hard=False)
    evidence("最终事件行", "SELECT id,status,worker_id,attempts,error FROM events", events)
    evidence("投递条数（不重复投递 = 1，deliveries 行）", "SELECT id,event_id,status FROM deliveries", deliveries)
    evidence("digest 待发", "SELECT key, value FROM meta WHERE key='outbox:digest_pending'",
             sql(db_path, "SELECT key, value FROM meta WHERE key=?", (db.DIGEST_PENDING,)))
    sends = sent_count(log)
    print(f"  实际发出投递 {sends} 次（{DELIVERY_NOTE}）")
    for line in (tmp / "worker-crash-2.log").read_text(encoding="utf-8").strip().splitlines()[-4:]:
        print(f"    worker B: {line}")

    delivery_entries = len(deliveries) + len(pending)
    ok = (final is not None and final["status"] == "done" and final["attempts"] == 2
          and delivery_entries == 1 and sends == len(deliveries))
    measured = (f"最终 status={final['status'] if final else '?'}，attempts={final['attempts'] if final else '?'}"
                f"（1 次被 kill + 1 次重跑），deliveries={len(deliveries)} 条，"
                f"digest 待发={len(pending)} 条，实际发出={sends} 次（{DELIVERY_NOTE}）")
    print(f"  判定：{'通过' if ok else '不通过'} — {measured}")
    return {"ok": ok, "name": "崩溃恢复（kill /F 后重跑、不重复投递）", "measured": measured,
            "verdict": "通过" if ok else "不通过", "repro": "python eval/reliability.py --crash"}


def check_zombie(tmp: Path) -> dict:
    """handler 卡死、进程还活着：3 分钟内有没有把它放回 pending？

    The number that matters is the latency actually observed, from enqueue to the
    row leaving `running`. Earlier this check only asked "did it become done
    within 180s", so the "≤120s" claim elsewhere had no measurement behind it
    (#26). A run that never leaves `running` gets a lower bound instead of a
    number: that is the honest reading of a window that expired.
    """
    print("\n=== 2) 假死恢复（--zombie）")
    db_path = tmp / "zombie.db"
    fake, send_py, log = fake_hermes(tmp), *send_recorder(tmp, "zombie")
    sid = "cmyyy/wick#602"
    t_seed = time.monotonic()
    seed(db_path, "github_issue", sid, {"repo": "cmyyy/wick", "number": 602, "title": "假死恢复"})

    proc = start_worker(tmp, db_path, worker_env(tmp, fake, send_py, True, db_path), "zombie")
    print(f"  启动 worker（pid={proc.pid}），handler 卡住；不重启进程，只看它自己")
    running = wait_for(db_path, sid, ("running",), timeout=90)
    assert running and running["status"] == "running", f"事件没进 running：{running}"
    claimed_after = round(time.monotonic() - t_seed, 1)
    t0 = time.monotonic()
    samples = []
    left_running_at = None  # seconds from enqueue to the first status that is not `running`
    print(f"  开始计时，观察窗口 {ZOMBIE_WINDOW}s（验收要求「约 3 分钟内」）")
    while time.monotonic() - t0 < ZOMBIE_WINDOW:
        time.sleep(SAMPLE)
        row = status_of(db_path, sid)
        assert row is not None
        elapsed = round(time.monotonic() - t0, 1)
        samples.append({"t": elapsed, "status": row["status"], "beat_age": age_seconds(row["heartbeat_at"])})
        print(f"    t={elapsed:>6}s  status={row['status']:<8} 心跳年龄={age_seconds(row['heartbeat_at'])}s"
              f"（LEASE_SECONDS={db.LEASE_SECONDS}）")
        if row["status"] != "running":
            left_running_at = round(time.monotonic() - t_seed, 1)
            break

    alive = proc.poll() is None
    still = status_of(db_path, sid)
    assert still is not None
    print(f"  观察结束时 worker 进程{'还活着' if alive else '已退出'}，事件仍是 {still['status']}")
    stop_worker(proc, hard=True)

    final = status_of(db_path, sid)
    assert final is not None
    evidence("观察窗口结束时的行", "SELECT id,status,worker_id,attempts,heartbeat_at FROM events WHERE source_id=?",
             [final])
    evidence("假死回收计数", "SELECT key, value FROM meta WHERE key='stats:stale_requeued'",
             sql(db_path, "SELECT key, value FROM meta WHERE key='stats:stale_requeued'"))
    ok = any(s["status"] == "pending" for s in samples)
    ages = [s["beat_age"] or 0 for s in samples]
    if left_running_at is None:
        # A lower bound, not a sample: the window is the only thing that was
        # observed. Printing the sampled elapsed here would differ by a second on
        # every rerun and turn `eval/check-report.py` red for no reason.
        latency = (f"observed latency ≥{ZOMBIE_WINDOW}s（灌入后 {ZOMBIE_WINDOW}s 窗口用满，"
                   f"状态一直是 {final['status']}，本窗口没观察到回收/完成）")
    else:
        latency = f"observed latency {left_running_at}s（灌入 → {final['status']}）"
    measured = (f"{latency}；心跳年龄在 "
                f"{min(ages)}–{max(ages)}s 之间反复归零（每 30s 续一次，租约 {db.LEASE_SECONDS}s）"
                + ("" if ok else "，从未被回收，事件没回到 pending"))
    print(f"  claim 用了 {claimed_after}s（灌入 → running，含 worker 启动）")
    print(f"  判定：{'通过' if ok else '不通过'} — {measured}")
    if not ok:
        print("  为什么窗口内回不来（代码事实，非猜测）：")
        print("    · src/worker.py:168 `while not stop.wait(HEARTBEAT_INTERVAL)`（30s）——续租没有预算上限，"
              "只要 attempt 的线程活着就一直续")
        print("    · 所以 heartbeat_at 永远新鲜，db.requeue_stale（src/db.py:320 要求心跳 < now-90s）"
              "对这条卡死的事件永远命中 0 条")
        print("    · requeue_stale 现在确实有人调了（#26 第一步：主线程在 handler 跑着的时候每个 tick 都调，"
              "src/worker.py:424）—— 有人收，但这个 attempt 的心跳一直新鲜，收不到它")
        print("    · 兜底是子进程超时（analyze 900s / fix 1500s + 自检）：#26 之后第一次超时回 pending、"
              "第二次才 failed（worker._settle_timeout），但那是 15/25 分钟，不是 3 分钟")
        print("    · 队头阻塞这一半已经解决：卡死的那条只占一个槽位，队列照常消费（见 worker.py --selftest "
              "的「卡死不再堵队列」）")
    # known_limit: DECISIONS 17 says this is not expected to work yet. Rendered as
    # a warning and kept OUT of the exit code -- a gate that is always red is a gate
    # everyone learns to ignore.
    return {"ok": ok, "known_limit": True,
            "name": "假死恢复（不重启，3 分钟内放回 pending）",
            "measured": measured, "verdict": "通过" if ok else "已知上限",
            "repro": "python eval/reliability.py --zombie"}


# ------------------------------------------------------------------- metrics

# #192: the two acceptance numbers come from the real DB, never hardcoded.
# A fix event is one that went through the fix path (approval action 提 PR);
# read-only analyses produce other actions (发现可做) and stay out of the sample.
CLOSED_LOOP_OK_SQL = """
SELECT COUNT(DISTINCT e.id) FROM events e
JOIN approvals a ON a.event_id = e.id
WHERE a.action = '提 PR'
  AND a.decided_at IS NOT NULL
  AND a.executed_at IS NOT NULL
  AND COALESCE(json_extract(a.detail, '$.execution_error'), '') = ''
  AND (
    COALESCE(json_extract(a.detail, '$.url'), '') <> ''
    OR EXISTS (
      SELECT 1 FROM meta m,
           json_each(CASE WHEN json_valid(m.value) THEN m.value ELSE '[]' END) je
      WHERE m.key = 'outbox:digest_pending'
        AND json_extract(je.value, '$.event_id') = e.id
        AND COALESCE(json_extract(je.value, '$.body'), '') LIKE '%已提 PR：http%'
    )
  )
"""
CLOSED_LOOP_TOTAL_SQL = """
SELECT COUNT(DISTINCT e.id) FROM events e
JOIN approvals a ON a.event_id = e.id
WHERE a.action = '提 PR'
"""
CLOSED_LOOP_NOTE = (
    "a 段 = 该事件有过 approval 行（decided_at IS NOT NULL）；"
    "b 段 = 批准后 executed_at 非空且 detail.execution_error 为空，且 PR 已开"
    "（主判据 approvals.detail.url 非空，mark_executed 写入；无 url 时回退看"
    "meta outbox:digest_pending 里的「已提 PR：http」；不再依赖 deliveries 表）；"
    "分子 = a 且 b 都成功；分母 = 有过 approval 的 fix 事件数；只读分析不进样本；"
    "无自动重试（定义见 README，issue #29）"
)
FP_NOTE = "口径：按 approvals 驳回率（rejected / approvals 总行数），不是前 20 条人工标注"


def metrics_db_path() -> Path:
    raw = os.environ.get("WICK_DB")
    return Path(raw).expanduser() if raw else Path.home() / ".wick" / "wick.db"


def read_metrics(path: Path | None = None) -> dict | None:
    """Read the real DB (WICK_DB or ~/.wick/wick.db); None when unreadable."""
    db_path = path or metrics_db_path()
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return None
    try:
        closed_ok = conn.execute(CLOSED_LOOP_OK_SQL).fetchone()[0]
        closed_total = conn.execute(CLOSED_LOOP_TOTAL_SQL).fetchone()[0]
        approvals = conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0]
        rejected = conn.execute(
            "SELECT COUNT(*) FROM approvals WHERE status='rejected'").fetchone()[0]
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return {"closed_ok": closed_ok, "closed_total": closed_total,
            "approvals": approvals, "rejected": rejected}


def metric_rows(m: dict | None) -> list[str]:
    if m is None:
        return [
            f"| 闭环成功率 | 待测：n/0 ｜{CLOSED_LOOP_NOTE} | 待测 | — |",
            f"| 投递误报率 ≤20% | 待测（{FP_NOTE}） | 待测 | — |",
        ]
    cn, cd = m["closed_ok"], m["closed_total"]
    if cd == 0:
        closed_measured = f"0/0 ｜{CLOSED_LOOP_NOTE}"
        closed_verdict = "待测"
    else:
        closed_measured = f"{cn}/{cd} ｜{CLOSED_LOOP_NOTE}"
        closed_verdict = "已测"
    rn, rd = m["rejected"], m["approvals"]
    if rd == 0:
        fp_measured = f"0/0（{FP_NOTE}）"
        fp_verdict = "待测"
    else:
        pct = rn / rd * 100
        fp_measured = f"{rn}/{rd} = {pct:.1f}%（{FP_NOTE}）"
        fp_verdict = "✅ 达标" if pct <= 20 else "❌ 超标"
    return [
        f"| 闭环成功率 | {closed_measured} | {closed_verdict} | — |",
        f"| 投递误报率 ≤20% | {fp_measured} | {fp_verdict} | — |",
    ]


def _metrics_selftest() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="wick-metrics-"))
    try:
        # unreadable: missing file and a non-database file both fall back to 待测.
        missing = tmp / "missing.db"
        assert read_metrics(missing) is None
        corrupt = tmp / "corrupt.db"
        corrupt.write_text("not a sqlite database", encoding="utf-8")
        assert read_metrics(corrupt) is None
        for row in metric_rows(None):
            assert "待测" in row, row
        assert "0.0%" not in "\n".join(metric_rows(None))

        # empty DB: closed loop must be 0/0, never 0%.
        empty = tmp / "empty.db"
        db.connect(empty).close()
        em = read_metrics(empty)
        assert em == {"closed_ok": 0, "closed_total": 0, "approvals": 0, "rejected": 0}, em
        empty_rows = metric_rows(em)
        assert "| 闭环成功率 | 0/0 ｜" in empty_rows[0], empty_rows[0]
        assert "0.0%" not in empty_rows[0], empty_rows[0]
        assert "| 投递误报率 ≤20% | 0/0" in empty_rows[1], empty_rows[1]
        assert "0.0%" not in empty_rows[1], empty_rows[1]

        # populated DB: success needs decided + executed + no error + PR open;
        # PR open = detail.url (primary) or digest pending fallback (not deliveries);
        # rejected/execution_error/waiting count in the denominator, read-only
        # analysis is excluded; false-positive rate = rejected / all approvals.
        populated = tmp / "populated.db"
        conn = db.connect(populated)
        ts = db.now()

        def add_event(sid: str) -> int:
            eid, _ = db.enqueue(conn, "github_issue", sid, {"title": sid})
            assert eid is not None
            return eid

        def add_approval(eid: int, action: str, status: str, detail: str,
                         decided: str | None, executed: str | None) -> None:
            conn.execute(
                "INSERT INTO approvals (event_id, action, detail, status, created_at, "
                "decided_at, executed_at) VALUES (?,?,?,?,?,?,?)",
                (eid, action, detail, status, ts, decided, executed))

        def add_delivery(eid: int, body: str) -> None:
            conn.execute(
                "INSERT INTO deliveries (event_id, channel, body, status, created_at) "
                "VALUES (?,?,?,?,?)", (eid, "feishu", body, "sent", ts))

        # old deliveries-only success no longer counts: #196 moved the criterion to detail.url.
        ok = add_event("ok")
        add_approval(ok, "提 PR", "approved",
                     '{"execution_error": ""}', ts, ts)
        add_delivery(ok, "已提 PR：https://github.com/cmyyy/wick/pull/1")
        # #196: mark_executed writes detail.url; no deliveries row (progress is
        # parked in the digest) and still counts as PR open.
        urlok = add_event("urlok")
        add_approval(urlok, "提 PR", "approved",
                     '{"execution_error": "", "url": "https://github.com/cmyyy/wick/pull/3"}',
                     ts, ts)
        # #196 fallback: no url, no deliveries row, but digest pending has the message.
        digestok = add_event("digestok")
        add_approval(digestok, "提 PR", "approved",
                     '{"execution_error": ""}', ts, ts)
        db.add_progress(conn, digestok, "已提 PR：https://github.com/cmyyy/wick/pull/4")
        # executed but execution_error non-empty -> fails b.
        err = add_event("err")
        add_approval(err, "提 PR", "approved",
                     '{"execution_error": "boom", "url": "https://github.com/cmyyy/wick/pull/5"}',
                     ts, ts)
        add_delivery(err, "已提 PR：https://github.com/cmyyy/wick/pull/2")
        # rejected, never produced a PR -> fails b, counts in false positives.
        rej = add_event("rej")
        add_approval(rej, "提 PR", "rejected", "{}", ts, ts)
        # waiting (no decided_at) -> fails a but remains in the denominator.
        wait = add_event("wait")
        add_approval(wait, "提 PR", "waiting", "{}", None, None)
        # read-only analysis (发现可做) is not a fix event -> excluded from sample.
        read = add_event("read")
        add_approval(read, "发现可做", "approved", "{}", ts, ts)
        add_delivery(read, "已提 PR：https://github.com/cmyyy/wick/pull/9")
        conn.commit()
        conn.close()

        pm = read_metrics(populated)
        assert pm == {"closed_ok": 2, "closed_total": 6,
                      "approvals": 7, "rejected": 1}, pm
        rows = metric_rows(pm)
        assert rows[0].startswith("| 闭环成功率 | 2/6 ｜"), rows[0]
        assert "| 投递误报率 ≤20% | 1/7 = 14.3%" in rows[1], rows[1]

        # malformed digest meta must not break the query (digest fallback drops,
        # url still counts; deliveries-only stays excluded).
        conn = db.connect(populated)
        db.set_meta(conn, db.DIGEST_PENDING, "not json")
        conn.close()
        pm2 = read_metrics(populated)
        assert pm2 == {"closed_ok": 1, "closed_total": 6,
                       "approvals": 7, "rejected": 1}, pm2

        # delivery criterion helper: deliveries row OR digest entry for that event.
        assert digest_pending(populated, digestok) == []
        conn = db.connect(populated)
        db.set_meta(conn, db.DIGEST_PENDING, json.dumps([
            {"kind": "progress", "event_id": 42, "body": "进展 42"},
            {"kind": "progress", "event_id": 43, "body": "进展 43"},
        ], ensure_ascii=False))
        conn.close()
        assert [e["event_id"] for e in digest_pending(populated, 42)] == [42]
        assert len(digest_pending(populated)) == 2
        assert digest_pending(populated, 99) == []
        print("metrics selftest OK: 读不到回退待测 / 空库 0/0 / "
              "url·digest 两种 PR 判据 2/6、1/7 / deliveries-only 不再算 / digest 投递口径")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


# ------------------------------------------------------------------- report

def write_report(results: list[dict], path: Path) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    lines = [
        "# wick 可靠性验收（D9 / issue #6）",
        "",
        f"实测生成：{stamp}（本机实跑，非 agent 自报）。每条数字都能用第三列的复现命令重新跑出来。",
        "",
        "| 验收项 | 实测值 | 判定 | 复现命令 |",
        "| --- | --- | --- | --- |",
    ]
    for r in results:
        if r["ok"]:
            mark = "✅ "
        elif r.get("known_limit"):
            mark = "⚠️ **"
        else:
            mark = "❌ "
        close = "**" if (not r["ok"] and r.get("known_limit")) else ""
        lines.append(f"| {r['name']} | {r['measured']} | {mark}{r['verdict']}{close} | `{r['repro']}` |")
    metrics = read_metrics()
    if metrics is None:
        print("真库指标：读不到（回退待测）")
    else:
        print(f"真库指标：闭环 {metrics['closed_ok']}/{metrics['closed_total']}；"
              f"驳回 {metrics['rejected']}/{metrics['approvals']}")
    lines += metric_rows(metrics)
    lines += [
        "",
        "## 假死恢复：为什么 3 分钟做不到（计算过程）",
        "",
        f"这条已按 DECISIONS 17 降级为**已知上限**（不在 wick 内部解决）。"
        f"不是「预算比 3 分钟长一点」，是这条路径根本不存在。算一遍：",
        "",
        f"1. 续租没有上限：`worker._renew_lease` 是 `while not stop.wait(HEARTBEAT_INTERVAL)`，"
        f"`HEARTBEAT_INTERVAL=30s`，只要进程活着就一直续。心跳年龄因此永远落在 [0,30)s 内。",
        f"2. 回收条件是心跳 **< now-{db.LEASE_SECONDS}s**（`db.requeue_stale`）。"
        f"年龄永远 < 30s，所以 `requeue_stale` 对卡死的事件永远命中 0 条 —— "
        f"实测区间见上表（由 check_zombie 采样算出，不是常量），一次都没逼近 {db.LEASE_SECONDS}s。",
        f"3. `requeue_stale` 现在确实有人调（#26 第一步：handler 跑在主线程之外的线程上，主线程在等它的时候"
        f"每个 tick 都调一次，`worker.run_once`）。但没人能收：那个 attempt 的心跳线程跟着它一起活着，"
        f"心跳一直新鲜，回收条件永远不满足。",
        f"4. 兜底是子进程超时：analyze 路径 `DEFAULT_TIMEOUT=900s`，fix 路径 "
        f"`FIX_TIMEOUT=1500s`（外加 12 × `CHECK_TIMEOUT=300s` 的自检）。#26 之后超时的终点按 "
        f"`attempts` 决定（`worker._settle_timeout`）：第一次回 `pending` 重试，第二次才 `failed`。"
        f"所以卡死的事件会自己回来 —— 但要 15/25 分钟，不是 3 分钟。",
        "",
        f"结论：**3 分钟回收 = 0 次**。这条口径要成立需要两件事，成本差一个量级：一是**进度信号**"
        f"（心跳带 phase，才能区分「慢」和「死」）—— 贵；二是**机制**（handler 跑独立线程、"
        f"主线程继续消费、超时按 attempts 决定终点）—— 便宜，且顺带解决队头阻塞。两者都在 #26：**第一步已落地，"
        f"第二步没有**。所以上表这条仍是已知上限，但它现在只意味着「卡死的那条自己要 15/25 分钟才回来」，"
        f"不再意味着「整条队列陪它停摆」—— 后者由 `worker.py --selftest` 的「卡死不再堵队列」挡住。",
        "",
        "另外记一笔：编排者 ticket 里写的「预算 = `FIX_TIMEOUT + 4×CHECK_TIMEOUT`」在代码里不存在，"
        "证据：",
        "",
        "```bash",
        "$ grep -rn \"FIX_TIMEOUT + 4\" src/",
        "（无输出）",
        "```",
        "",
        "#26 第一步之后 `src/worker.py` 里确实有了一个预算，但公式不是那个："
        "`FIX_TIMEOUT + len(CHECKS)×CHECK_TIMEOUT + 60`（`worker._handler_budget`，12 条自检 = 5160s）。"
        "它量的是「合法 run 的最坏情况」，用来判断一个 attempt 是不是卡死了，"
        "**不是** 3 分钟口径的预算 —— 拿它当 3 分钟的依据是另一回事。",
        "",
        "## 口径与计算（供复核）",
        "",
        f"- 租约：`db.LEASE_SECONDS = {db.LEASE_SECONDS}`s，worker 每 {30}s 续租一次（`worker.HEARTBEAT_INTERVAL`）。",
        "  崩溃后的回收延迟上界 = 最后一拍 + 租约 = **≤120s**（心跳每 30s 一拍），不是 kill 的瞬间，"
        "且前提是有人把 worker 再起来。",
        "- 崩溃恢复：假 hermes 卡住 → `taskkill /F /T` → 心跳停在最后一拍 → 重启的 worker 在",
        "  `serve()` 启动和每次空闲时调用 `db.requeue_stale()`，租约过期后把行放回 `pending`，",
        "  第二次尝试用会立刻返回的假 hermes 跑完 → `done`。",
        "  投递口径（#147 之后）：一次结果的投递 = `deliveries` 行 **或** meta `outbox:digest_pending`",
        "  里该 event 的条目（progress 先攒着）；`sent_count` 只算真正发出去的，digest drain 后才计。",
        "  注意「投递仍 1 条」有一半是**结构性保证**：`add_delivery` 在 `handle()` 返回之后才调用，",
        "被 kill 的 attempt 根本没机会写投递。fence 本身（旧 attempt 晚到被拒）由 `db.py` 的 selftest 覆盖，",
        "**本演练没有覆盖它**。",
        "- 假死恢复：见 `--zombie` 输出；仍然没有「续租预算」，卡死的 attempt 会一直持有租约，"
        "直到 `worker._handler_budget`（5160s）到期后主线程放弃等待、按 attempts 放回 pending，"
        "或者子进程自己超时（900s/1500s）。两种情况都远在 3 分钟之外。",
        "- 重复灌入：`events.dedupe_key` 是 `UNIQUE` + `INSERT OR IGNORE`，三次 enqueue 只有第一次落行。",
        "  投递口径同崩溃恢复：`deliveries` 行 或 meta `outbox:digest_pending` 里该 event 的条目；",
        "  analyze 演练的结果是 progress，停在 digest 待发，所以实际发出 0 次（drain 后才计）。",
        "",
        "```sql",
        "-- 任意时刻自查（把 wick.db 换成你的库）",
        "SELECT id, source_type, source_id, status, attempts, heartbeat_at FROM events ORDER BY id;",
        "SELECT event_id, COUNT(*) FROM deliveries GROUP BY event_id HAVING COUNT(*) > 1;  -- 空 = 没有重复投递",
        "SELECT key, value FROM meta WHERE key='stats:stale_requeued';",
        "```",
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\n报告已写入 {path}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="wick D9 可靠性验收")
    ap.add_argument("--crash", action="store_true", help="崩溃恢复：kill /F 后重跑且不重复投递")
    ap.add_argument("--zombie", action="store_true", help="假死恢复：卡死 handler 能否被 3 分钟内回收")
    ap.add_argument("--dup", action="store_true", help="重复灌入：同一事件 3 次只处理 1 次")
    ap.add_argument("--all", action="store_true", help="三条全跑，并写 eval/report.md")
    ap.add_argument("--report", default=str(PROJECT_ROOT / "eval" / "report.md"),
                    help="报告输出路径（默认 eval/report.md）")
    ap.add_argument("--keep", action="store_true", help="保留临时目录（查日志用）")
    ap.add_argument("--selftest", action="store_true", help="自检：指标查询与回退，不起子进程")
    args = ap.parse_args(argv)

    if args.selftest:
        return _metrics_selftest()
    if not any((args.crash, args.zombie, args.dup, args.all)):
        ap.error("至少给一个：--crash / --zombie / --dup / --all")

    tmp = Path(tempfile.mkdtemp(prefix="wick-reliability-"))
    print(f"临时目录：{tmp}")
    print(f"项目根：{PROJECT_ROOT}")
    results = []
    try:
        if args.dup or args.all:
            results.append(check_dup(tmp))
        if args.crash or args.all:
            results.append(check_crash(tmp))
        if args.zombie or args.all:
            results.append(check_zombie(tmp))
    finally:
        if args.keep:
            print(f"临时目录保留在 {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)

    print("\n=== 汇总")
    for r in results:
        print(f"  [{'通过' if r['ok'] else '不通过'}] {r['name']} — {r['measured']}")
    if args.all:
        write_report(results, Path(args.report))
    # known_limit results are assertions that it does NOT work (DECISIONS 17). Counting
    # them as failures makes --all permanently red, which trains everyone to ignore it.
    failed = [r["name"] for r in results if not r["ok"] and not r.get("known_limit")]
    if failed:
        print(f"\n未通过：{'；'.join(failed)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
