"""Cross-run memory: one progress file per task, plus a one-line index.

A task that takes several runs (a big issue fix, an analysis that needs another
pass) must start where the last run stopped instead of re-reading everything
from zero. Two files carry that:

    <home>/progress/index.md       one line per IN-FLIGHT task: status + when
    <home>/progress/<task_id>.md   append-only log: verdict, files, checks, left

Every run loads the index and its own task log, never anyone else's log. A
finished task drops out of the index (status fix / blocked / skip); its file
stays, the history is not lost. A prompt gets the index plus the last
TASK_BLOCKS rounds of its own log, so what goes into a prompt is bounded by the
number of in-flight tasks and by TASK_BLOCKS -- not by how many rounds a task
has accumulated.

A third kind of memory is not a file: `past_deliveries(conn)` reads what the
user was already told out of the `deliveries` table, so a second run on the same
task can see it has already sent that receipt (#148). Same bound, different
axis: the last PAST_DELIVERIES sent bodies, first line each.

What a killed attempt leaves behind: nothing. The log is written when a run
RETURNS, so `kill -9` loses that round entirely. The recovery point is the last
COMPLETED round's record: a reclaimed attempt continues from there, not from
the moment it died.

The directory lives OUTSIDE the worktree on purpose: sandbox.py hands every
attempt its own throwaway tree, so progress written inside one would disappear
with it (that is exactly what cross-run memory must not do).

Writes are fenced: append() takes the claim (event id, attempts, worker_id) and
refuses to write once the lease has moved on. A reclaimed attempt that runs on
after its lease died would otherwise append a loser's verdict after the
winner's, and the next prompt would read it as the latest conclusion. The index
is read-modify-write, so it also refuses to overwrite a line whose timestamp is
newer than the one being written.

ponytail: plain files, no locking, one worker per inbox (see db.py). A kill in
the middle of a write can tear the append-only log; a torn or hand-edited index
line is dropped on the next read. Other tasks' lines survive unless the index
itself was truncated -- the index is rebuilt only from what still parses, so a
lost line stays lost until that task runs again.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
INDEX_NAME = "index.md"
NOTES_DIRNAME = "notes"
INDEX_STALE_DAYS = 14   # index lines untouched this long are dropped by archive_old
ARCHIVE_DAYS = 30       # progress files not in the index and this old are archived

# `- issue-3: fix（2026-11-22T12:00:00）`; anything else in the file is ignored,
# so a hand-edited or half-written index degrades instead of raising. Group 3 is
# the timestamp, used to keep a late writer from clobbering a newer line.
INDEX_LINE = re.compile(r"^-\s+([^\s:]+):\s*([^\s（(]+)(?:[（(]([^）)]*)[）)])?")

# Verdicts from both prompt templates, shortened for the index line.
STATUS = {
    "已修复": "fix", "部分修复": "partial", "无法修复": "blocked",
    "可处理": "plan", "需补充信息": "need-info", "不处理": "skip",
}

# The index is the "what is in flight" line, not an archive: a task that reached
# a terminal status is removed from it (its own file keeps the history).
IN_FLIGHT = {"plan", "need-info", "partial", "run"}

TASK_BLOCKS = 6      # rounds of one task's own log injected into a prompt
REPORT_CHARS = 2000  # analysis report kept per round
PATCH_LINES = 100    # lines of the previous round's patch kept per round
PAST_DELIVERIES = 20   # already-delivered messages injected into a prompt
DELIVERY_CHARS = 100   # of each one's body: the first line only (#148)
# Daily digests (outbox.digest_message) start with this line and carry only a
# title, no content: they must not take up the "already said it" slots (#302).
DIGEST_PREFIX = "[wick] 进展摘要"


def _dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolved at import for PROGRESS_DIR, and callable for the selftest."""
    env = os.environ if env is None else env
    return Path(env.get("WICK_PROGRESS_DIR") or Path.home() / ".wick" / "progress")


PROGRESS_DIR = _dir()


def _memory_dir(env: Mapping[str, str] | None = None) -> Path:
    """Resolved like progress's own dir, overridable for the selftest."""
    env = os.environ if env is None else env
    return Path(env.get("WICK_MEMORY_DIR") or Path.home() / ".wick" / "memory")


MEMORY_DIR = _memory_dir()


def task_id(event) -> str:
    """`issue-<n>` for a GitHub issue, `event-<id>` for anything else.

    Pure: takes the event row, touches no disk. One task = one file is the
    whole mechanism, so this must be stable across runs and attempts.

    ponytail: no repo in the name -- wick polls one repo at a time (worker
    --repo), so issue numbers cannot collide. Sharing one DB across repos would
    make two `issue-4`s share a file; add the repo here when that happens.
    """
    payload = event["payload"]
    if isinstance(payload, str):
        try:
            payload = json.loads(payload or "{}")
        except ValueError:
            payload = {}
    number = (payload or {}).get("number")
    if event["source_type"] == "github_issue" and number is not None:
        return f"issue-{number}"
    return f"event-{event['id']}"


def path_for(task: str) -> Path:
    return PROGRESS_DIR / f"{task}.md"


def _read(path: Path) -> str:
    """File contents, or "" when missing/unreadable. Invalid bytes are replaced."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _index_lines(text: str) -> list[str]:
    """Only the lines that parse as index entries; junk never reaches a prompt."""
    return [ln for ln in text.splitlines() if INDEX_LINE.match(ln.strip())]


def parse_index(text: str) -> dict[str, str]:
    """task -> status word. Unparsable lines are skipped, never raised."""
    out = {}
    for line in text.splitlines():
        m = INDEX_LINE.match(line.strip())
        if m:
            out[m.group(1)] = m.group(2)
    return out


def _stamp() -> str:
    return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")


def index_line(task: str, status: str, ts: str) -> str:
    return f"- {task}: {status}（{ts}）"


def _update_index(task: str, status: str, ts: str) -> None:
    """Replace this task's line in place, append it, or drop it when finished.

    Other lines are untouched. A line stamped later than `ts` wins: two attempts
    can be alive long enough to write out of order (SIGSTOP, DB lock), and the
    index must show the newest known state, not the last writer.
    """
    path = PROGRESS_DIR / INDEX_NAME
    lines = _index_lines(_read(path))
    mine = None
    for i, line in enumerate(lines):
        m = INDEX_LINE.match(line.strip())
        if m and m.group(1) == task:
            mine = (i, m.group(3) or "")
            break
    if mine and mine[1] > ts:
        return
    if status in IN_FLIGHT:
        if mine:
            lines[mine[0]] = index_line(task, status, ts)
        else:
            lines.append(index_line(task, status, ts))
    elif mine:
        del lines[mine[0]]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _owns(conn, guard: tuple[int, int, str]) -> bool:
    """True while `guard` (event_id, attempts, worker_id) still owns the event."""
    if conn is None:
        return False
    event_id, attempts, worker_id = guard
    try:
        row = conn.execute(
            "SELECT attempts, worker_id, status FROM events WHERE id=?", (event_id,)
        ).fetchone()
    except sqlite3.Error:
        return False
    return bool(row and row["attempts"] == attempts and row["worker_id"] == worker_id
                and row["status"] == "running")


def _clip(text: str, limit: int = REPORT_CHARS) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit].rstrip() + "\n…（报告已截断）"


def _patch_head(patch: str, lines: int = PATCH_LINES) -> str:
    rows = (patch or "").strip().splitlines()
    if len(rows) <= lines:
        return "\n".join(rows)
    return "\n".join(rows[:lines] + [f"…（patch 共 {len(rows)} 行，只留前 {lines} 行）"])


def _tail(body: str, keep: int = TASK_BLOCKS) -> str:
    """The log's last `keep` rounds; older blocks are replaced by one marker."""
    lines = body.splitlines()
    starts = [i for i, ln in enumerate(lines) if ln.startswith("## ")]
    if len(starts) <= keep:
        return body
    return "\n".join([f"（更早的 {len(starts) - keep} 轮记录已省略）"] + lines[starts[-keep]:])


def append(task: str, *, verdict: str | None = None, files: list[str] | None = None,
           checks: str = "", leftover: str = "无", report: str = "", patch: str = "",
           ts: str | None = None, conn=None,
           guard: tuple[int, int, str] | None = None) -> Path | None:
    """Append one run's outcome to the task log and refresh its index line.

    Never overwrites history, never raises: recording a run must not be able to
    fail the run it is recording. Returns the file written, or None when the
    write was refused (the claim in `guard` is no longer ours) or impossible.

    `guard` is (event id, attempts, worker_id) from the claimed event. Without a
    conn it cannot be verified, so the write is refused rather than recorded
    unverified: a losing attempt's notes are worse than no notes.
    """
    if guard is not None and not _owns(conn, guard):
        return None

    ts = ts or _stamp()
    block = [f"## {ts}", f"- 判定：{verdict or '（未判定）'}"]
    files = files or []
    if files:
        shown = ", ".join(files[:8])
        if len(files) > 8:
            shown += f" 等 {len(files)} 个"
        block.append(f"- 改动：{shown}")
    if checks:
        block.append(f"- 自检：{checks}")
    block.append(f"- 遗留：{leftover or '无'}")
    if report:
        block.append("- 本轮报告（截断）：")
        block += [f"  {ln}" for ln in _clip(report).splitlines()]
    if patch:
        block.append(f"- 上一轮改动（patch 前 {PATCH_LINES} 行）：")
        block += [f"  {ln}" for ln in _patch_head(patch).splitlines()]

    path = path_for(task)
    try:
        PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
        fresh = not path.exists()
        with path.open("a", encoding="utf-8", errors="replace") as fh:
            if fresh:
                fh.write(f"# {task}\n\n")
            fh.write("\n".join(block) + "\n\n")
        _update_index(task, STATUS.get(verdict or "", "run"), ts)
    except OSError:
        return None
    return path


def load(task: str | None = None) -> tuple[str, str]:
    """(index_text, task_text) for a prompt: other tasks' lines, own last rounds.

    They are separate on purpose. The index says which OTHER tasks are in
    flight; it says nothing about this one. A first run therefore gets an empty
    task_text and the prompt's "first run" marker -- otherwise every new task
    would be told it is a continuation of work it never did.

    ("", "") when there is nothing to say or the files are unreadable.
    """
    index_text = "\n".join(_index_lines(_read(PROGRESS_DIR / INDEX_NAME)))
    task_text = ""
    if task:
        body = _read(path_for(task)).strip()
        if body:
            task_text = _tail(body)
    return index_text, task_text


# ------------------------------------------------------------ long-term notes

def notes_index() -> list[str]:
    """One line per note file under memory/notes/*.md: `- <stem>: <first line>`.

    The first non-empty line is the note's own one-sentence summary, so a prompt
    can carry every long-term conclusion without reading the whole note. Never
    raises: a missing dir or unreadable file is simply omitted.
    """
    directory = MEMORY_DIR / NOTES_DIRNAME
    try:
        files = sorted(p for p in directory.glob("*.md") if p.is_file())
    except OSError:
        return []
    out = []
    for path in files:
        line = _first_line(_read(path), limit=200)
        out.append(f"- {path.stem}: {line or '（空）'}")
    return out


def archive_old(days: int = ARCHIVE_DAYS, now: datetime | None = None) -> dict:
    """Tidy progress: drop stale index lines, archive old finished task files.

    Index lines whose timestamp is older than INDEX_STALE_DAYS are removed. Then
    every `progress/*.md` not remaining in the index whose mtime is older than
    `days` is moved to `progress/archive/` (never deleted). A file still listed
    in the index is in flight and stays put regardless of mtime.
    """
    local_now = now or datetime.now()
    if local_now.tzinfo is not None:
        local_now = local_now.astimezone().replace(tzinfo=None)
    index_path = PROGRESS_DIR / INDEX_NAME
    raw = _read(index_path) if index_path.exists() else ""
    keep: list[str] = []
    removed: list[str] = []
    active: set[str] = set()
    cutoff = local_now - timedelta(days=INDEX_STALE_DAYS)
    for line in _index_lines(raw):
        m = INDEX_LINE.match(line.strip())
        if not m:
            continue
        task = m.group(1)
        stale = False
        stamp = (m.group(3) or "").strip()
        if stamp:
            try:
                parsed = datetime.fromisoformat(stamp)
                if parsed.tzinfo is not None:
                    parsed = parsed.astimezone().replace(tzinfo=None)
                stale = parsed < cutoff
            except ValueError:
                stale = False
        if stale:
            removed.append(task)
        else:
            keep.append(line)
            active.add(task)
    new_raw = ("\n".join(keep) + "\n") if keep else ""
    if (index_path.exists() or keep) and new_raw != raw:
        try:
            PROGRESS_DIR.mkdir(parents=True, exist_ok=True)
            index_path.write_text(new_raw, encoding="utf-8")
        except OSError:
            pass

    archived: list[str] = []
    archive_dir = PROGRESS_DIR / "archive"
    cutoff_ts = local_now.timestamp() - days * 86400
    try:
        candidates = sorted(PROGRESS_DIR.glob("*.md"))
    except OSError:
        candidates = []
    for path in candidates:
        if path.name == INDEX_NAME or path.stem in active:
            continue
        try:
            if path.stat().st_mtime < cutoff_ts:
                archive_dir.mkdir(parents=True, exist_ok=True)
                path.replace(archive_dir / path.name)
                archived.append(path.name)
        except OSError:
            continue
    return {"archived": archived, "index_removed": removed}


# ---------------------------------------------------------- past deliveries

def _first_line(body: str, limit: int = DELIVERY_CHARS) -> str:
    """The body's first non-empty line, whitespace collapsed and clipped.

    A delivery body is a whole report (hundreds of chars); the first line is the
    one-sentence summary ("已提 PR #121（cancel 子命令）") a prompt can afford.
    """
    for raw in (body or "").splitlines():
        line = " ".join(raw.split())
        if line:
            return line if len(line) <= limit else line[:limit].rstrip() + "…"
    return ""


def _short_stamp(ts: str | None) -> str:
    """Stored UTC stamp -> local `MM-DD HH:MM`, the ticket's prompt format.

    Every other time a prompt shows (round timestamps, the ticket) is local wall
    clock, so a raw UTC stamp here would read as eight hours off in Beijing --
    the same conversion the panel needed (#93).
    """
    text = str(ts or "").strip()
    if not text:
        return "??-?? ??:??"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text.replace("T", " ")[:16]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone().strftime("%m-%d %H:%M")


def past_deliveries(conn, limit: int = PAST_DELIVERIES) -> list[dict]:
    """What the user has already been told, newest first (#148).

    Rows are `{"at": "12-07 15:40", "line": "已提 PR #121（cancel 子命令）"}`: the
    time and the body's FIRST line only. Twenty full bodies would crowd the task
    out of the prompt, and the first line is already the one-sentence summary.

    `sent` only, and ordered by the send clock rather than the id: a throttled
    row was never delivered (counting it as "already said" would suppress a
    notice the user never got), and a retried row is sent long after it was
    queued. Digest summaries (`[wick] 进展摘要…`, one title line, no content)
    are filtered out in SQL so they cannot eat the limit (#302). Never raises
    -- a prompt that cannot read history reads as one with no history, which
    is exactly the case before the first delivery.
    """
    if conn is None or limit <= 0:
        return []
    try:
        rows = conn.execute(
            "SELECT body, COALESCE(sent_at, created_at) AS at FROM deliveries "
            "WHERE status='sent' AND body NOT LIKE ? "
            "ORDER BY at DESC, id DESC LIMIT ?",
            (DIGEST_PREFIX + "%", int(limit)),
        ).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for row in rows:
        body, at = tuple(row)
        line = _first_line(body)
        if line:
            out.append({"at": _short_stamp(at), "line": line})
    return out


# ---------------------------------------------------------------- selftest

def _selftest() -> int:
    """Self-check: id mapping / append keeps history / in-flight-only index /
    tail truncation / corrupt files degrade / fenced append / ts ordering."""
    import tempfile

    import db as dbmod

    global PROGRESS_DIR, MEMORY_DIR

    # 1. Task id is the file name, so it must be stable and never collide.
    ev = {"id": 12, "source_type": "github_issue",
          "payload": json.dumps({"number": 3})}
    assert task_id(ev) == "issue-3", task_id(ev)
    assert task_id({**ev, "payload": {"number": 3}}) == "issue-3"  # Row/dict payload
    assert task_id({**ev, "payload": "{}"}) == "event-12", "缺 number 不能撞成 issue-None"
    assert task_id({**ev, "payload": "not json"}) == "event-12", "坏 payload 不能崩"
    assert task_id({**ev, "source_type": "feishu"}) == "event-12"

    # 2. Outside the repo: an attempt's throwaway worktree must not own the file.
    assert _dir({}) == Path.home() / ".wick" / "progress", _dir({})
    assert _dir({"WICK_PROGRESS_DIR": "/tmp/p"}) == Path("/tmp/p")
    assert PROJECT_ROOT not in path_for("x").parents, "进度文件落在仓库里了"

    original = PROGRESS_DIR
    original_memory = MEMORY_DIR
    try:
        with tempfile.TemporaryDirectory() as td:
            PROGRESS_DIR = Path(td) / "progress"
            index = PROGRESS_DIR / INDEX_NAME

            # 3. Nothing on disk: no history, no error.
            assert load("issue-3") == ("", "") and parse_index("") == {}
            assert parse_index("随便写的\n\n- issue-3: fix（t）\n") == {"issue-3": "fix"}

            # 4. Append, then append again -- the first block must survive.
            assert append("issue-3", verdict="已修复", files=["src/db.py"],
                          checks="10/10 通过", ts="2026-11-22T12:00:00") is not None
            append("issue-3", verdict="部分修复", files=["src/agent.py", "src/progress.py"],
                   checks="9/10 通过；失败: src/db.py", leftover="eval 用例还没补",
                   ts="2026-11-22T13:00:00")
            body = path_for("issue-3").read_text(encoding="utf-8")
            assert "## 2026-11-22T12:00:00" in body and "## 2026-11-22T13:00:00" in body, body
            assert "src/db.py" in body and "eval 用例还没补" in body, body
            assert body.count("# issue-3") == 1, "文件头重复写了"

            # 5. In-flight task: one line, updated in place, format from the ticket.
            lines = index.read_text(encoding="utf-8").splitlines()
            assert lines == ["- issue-3: partial（2026-11-22T13:00:00）"], lines

            # 6. A 200-line log does not grow the index; a finished task leaves it.
            with path_for("issue-3").open("a", encoding="utf-8") as fh:
                fh.write("\n".join(f"- 填充行 {i}" for i in range(200)) + "\n")
            append("issue-3", verdict="已修复", ts="2026-11-22T14:00:00")
            after = index.read_text(encoding="utf-8")
            assert "填充行" not in after, "索引里混进了进度正文"
            assert after.strip() == "" and parse_index(after) == {}, after
            assert "## 2026-11-22T14:00:00" in path_for("issue-3").read_text(encoding="utf-8"), \
                "从索引删掉不等于删历史"

            # 7. load(): others' index lines, but only THIS task's log.
            append("event-9", verdict="可处理", leftover="等作者回", ts="2026-11-22T14:05:00")
            idx, own = load("issue-3")
            assert "填充行 0" in own, "本任务的历史没带上"
            assert "- event-9: plan（2026-11-22T14:05:00）" in idx, idx
            assert "# event-9" not in own, "把别的任务的正文也塞进 prompt 了"

            # 8. Only the last TASK_BLOCKS rounds are injected, with a marker.
            for i in range(10):
                append("issue-7", verdict="可处理", ts=f"2026-11-22T15:{i:02d}:00")
            _, tail_body = load("issue-7")
            assert tail_body.count("## ") == TASK_BLOCKS, tail_body
            assert "更早的 4 轮记录已省略" in tail_body, tail_body
            assert "2026-11-22T15:09:00" in tail_body, tail_body
            assert "2026-11-22T15:00:00" not in tail_body, tail_body

            # 9. Missing task file: index only, no raise.
            idx, own = load("issue-404")
            assert own == "" and "# issue-404" not in own
            assert "- event-9:" in idx

            # 10. Writing where we cannot: degrade to None, not an exception.
            blocked = Path(td) / "blocked"
            blocked.write_text("I am a file, not a directory", encoding="utf-8")
            PROGRESS_DIR = blocked
            assert append("issue-3", verdict="已修复") is None, "写不进去必须返回 None"
            assert load("issue-3") == ("", ""), "读不到就是空，不能抛"

        with tempfile.TemporaryDirectory() as td:
            PROGRESS_DIR = Path(td) / "progress"
            PROGRESS_DIR.mkdir(parents=True)
            index = PROGRESS_DIR / INDEX_NAME

            # 11. Corrupt index: bad bytes and junk lines are skipped BEFORE the
            # prompt, so a garbled line never becomes model input.
            index.write_bytes(
                b"\xff\xfe\x00 not utf8\n- issue-3: fix\xef\xbc\x882026-11-22T12:00:00\xef\xbc\x89\n")
            assert parse_index(_read(index)) == {"issue-3": "fix"}
            idx, _ = load("issue-9")
            assert "2026-11-22T12:00:00" in idx and "not utf8" not in idx, idx

            # 12. Corrupt progress file: replacement chars, still loadable.
            path_for("issue-3").write_bytes(b"# issue-3\n## 2026-11-22T12:00:00\n\xff\xfe garbage\n")
            assert "garbage" in load("issue-3")[1]

            # 13. A corrupt index does not block the next append.
            assert append("issue-3", verdict="部分修复", ts="2026-11-22T15:00:00") is not None
            idx_text = _read(index)
            assert "not utf8" not in idx_text and parse_index(idx_text)["issue-3"] == "partial", \
                idx_text

            # 14. Fenced append: once the event has moved on (attempts bumped, or
            # a different owner), the write is refused and the file is unchanged.
            conn = dbmod.connect(":memory:")
            eid, _ = dbmod.enqueue(conn, "manual", "guard-1", {"title": "守卫"})
            claimed = dbmod.claim_next(conn, "w-guard")
            guard = (claimed["id"], claimed["attempts"], claimed["worker_id"])
            assert append("issue-3", verdict="部分修复", leftover="主人写的",
                          ts="2026-11-22T16:00:00", conn=conn, guard=guard) is not None
            before = _read(path_for("issue-3"))
            conn.execute("UPDATE events SET attempts=attempts+1 WHERE id=?", (eid,))
            conn.commit()
            assert append("issue-3", verdict="已修复", leftover="僵尸写的",
                          ts="2026-11-22T17:00:00", conn=conn, guard=guard) is None, \
                "僵尸 attempt 的 append 必须被拒"
            assert _read(path_for("issue-3")) == before, "被拒之后文件变了"
            assert append("issue-3", verdict="已修复", conn=None, guard=guard) is None, \
                "没有 conn 时不能假装校验过"
            conn.close()

            # 15. A late writer must not overwrite a newer index line.
            append("issue-5", verdict="可处理", ts="2026-11-22T18:00:00")
            append("issue-5", verdict="部分修复", ts="2026-11-22T17:00:00")  # older, arrives later
            assert parse_index(_read(index))["issue-5"] == "plan", \
                "旧 ts 覆盖了新 ts，索引显示的不是最新状态"

            # 16. past_deliveries (#148): sent only, first line only, newest send
            # first. `sent_at` decides the order, not the id -- a row queued days
            # ago and sent last must not look older than one queued after it.
            dconn = dbmod.connect(":memory:")
            d1 = dbmod.add_delivery(dconn, None,
                                    "已提 PR #121（cancel 子命令）\n\n正文还有几百字，不该进 prompt")
            dconn.execute("UPDATE deliveries SET status='sent', sent_at=? WHERE id=?",
                          ("2026-12-07T07:40:00+00:00", d1))
            dbmod.add_delivery(dconn, None, "还在队列里，没发出去")
            d3 = dbmod.add_delivery(dconn, None, "已提 PR #139（README 三处）\n\n详细说明")
            dconn.execute("UPDATE deliveries SET status='sent', sent_at=? WHERE id=?",
                          ("2026-12-07T08:52:00+00:00", d3))
            d4 = dbmod.add_delivery(dconn, None, "更早发出，但 id 更大")
            dconn.execute("UPDATE deliveries SET status='sent', sent_at=? WHERE id=?",
                          ("2026-12-06T01:00:00+00:00", d4))
            # #302: digest summaries (event_id NULL, body starts with the digest
            # title) are sent but carry no content -- they must not get in.
            dg = dbmod.add_delivery(dconn, None, "[wick] 进展摘要：2 件\n- cmyyy/wick#1 · 已提 PR")
            dconn.execute("UPDATE deliveries SET status='sent', sent_at=? WHERE id=?",
                          ("2026-12-07T09:30:00+00:00", dg))
            dconn.commit()
            got = past_deliveries(dconn)
            assert [r["line"] for r in got] == [
                "已提 PR #139（README 三处）",
                "已提 PR #121（cancel 子命令）",
                "更早发出，但 id 更大"], got
            assert not any("进展摘要" in r["line"] for r in got), \
                f"摘要行进了「别重复报」{got}"
            assert len(past_deliveries(dconn, limit=2)) == 2, "摘要行占掉了限额"
            assert not any("详细" in r["line"] or "正文" in r["line"] for r in got), \
                f"正文第二段进了 prompt：{got}"
            assert "还在队列里" not in "".join(r["line"] for r in got), \
                "没发出去的投递被当成了已告诉用户"
            # Local `MM-DD HH:MM`, not the stored UTC string (08:52Z is 16:52 here).
            assert re.fullmatch(r"\d\d-\d\d \d\d:\d\d", got[0]["at"]), got[0]["at"]
            assert len(past_deliveries(dconn, limit=2)) == 2, "limit 没生效"
            assert past_deliveries(dconn, limit=0) == [], "limit=0 应该什么都不给"

            # 17. No delivery / no table: empty list, never an exception.
            assert past_deliveries(dbmod.connect(":memory:")) == []
            assert past_deliveries(None) == []
            dconn.close()
            assert past_deliveries(dconn) == [], "读不了库时不能抛"

            # 18. notes_index(): one summary line per memory/notes/*.md.
            # Missing dir degrades to [], blank leading lines are skipped, and
            # each entry carries the file stem plus the first non-empty line.
            with tempfile.TemporaryDirectory() as note_td:
                PROGRESS_DIR = Path(note_td) / "progress"
                MEMORY_DIR = Path(note_td) / "memory"
                assert notes_index() == [], "没有 notes 目录时应返回空"
                nd = MEMORY_DIR / NOTES_DIRNAME
                nd.mkdir(parents=True)
                (nd / "b.md").write_text("\n  outbox 节流：上限按本地日算  \n第二行\n",
                                         encoding="utf-8")
                (nd / "a.md").write_text("# 标题行\n正文", encoding="utf-8")
                got_notes = notes_index()
                assert got_notes == ["- a: # 标题行", "- b: outbox 节流：上限按本地日算"], got_notes

                # 19. archive_old(): stale index lines (>14d) drop; files not in
                # the index with mtime >30d move to progress/archive/; an active
                # index entry keeps its file, and recent orphans stay put.
                PROGRESS_DIR.mkdir(parents=True)
                old_ts = (datetime.now() - timedelta(days=40)).timestamp()
                new_ts = (datetime.now() - timedelta(days=2)).timestamp()
                stale_file = PROGRESS_DIR / "stale.md"
                stale_file.write_text("# stale\n\n## old\n", encoding="utf-8")
                os.utime(stale_file, (old_ts, old_ts))
                orphan_old = PROGRESS_DIR / "orphan-old.md"
                orphan_old.write_text("# orphan-old\n", encoding="utf-8")
                os.utime(orphan_old, (old_ts, old_ts))
                active_file = PROGRESS_DIR / "active.md"
                active_file.write_text("# active\n", encoding="utf-8")
                os.utime(active_file, (old_ts, old_ts))
                orphan_new = PROGRESS_DIR / "orphan-new.md"
                orphan_new.write_text("# orphan-new\n", encoding="utf-8")
                os.utime(orphan_new, (new_ts, new_ts))
                now_l = datetime.now()
                index_file = PROGRESS_DIR / INDEX_NAME
                index_file.write_text(
                    index_line("active", "partial",
                               (now_l - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S"))
                    + "\n"
                    + index_line("stale", "partial",
                                 (now_l - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S"))
                    + "\n", encoding="utf-8")
                stats = archive_old(days=30)
                assert sorted(stats["archived"]) == ["orphan-old.md", "stale.md"], stats
                assert stats["index_removed"] == ["stale"], stats
                assert parse_index(_read(index_file)) == {"active": "partial"}, \
                    parse_index(_read(index_file))
                arch = PROGRESS_DIR / "archive"
                assert (arch / "stale.md").exists() and (arch / "orphan-old.md").exists()
                assert not stale_file.exists() and not orphan_old.exists(), "归档应移动而不是复制"
                assert active_file.exists(), "还在索引里的任务文件不该被归档"
                assert orphan_new.exists(), "未满 30 天的 progress 不该被归档"
                # Missing progress dir: no crash, nothing to do.
                PROGRESS_DIR = Path(note_td) / "no-progress"
                assert archive_old() == {"archived": [], "index_removed": []}
    finally:
        PROGRESS_DIR = original
        MEMORY_DIR = original_memory

    print("progress.py selftest OK: 任务 id 映射 / 追加不覆盖 / 索引只在途 / 尾部截断 / "
          "只带本任务 / 缺文件降级 / 坏索引与坏进度文件降级 / 写入 fence / 索引按 ts 比较 / "
          "已投递摘要只取 sent 首行、按发送时间倒序、限额、不含摘要行 / notes 首行摘要 / 归档旧 progress 与清理过期索引")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
