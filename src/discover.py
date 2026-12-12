"""Discovery: from real signals to the few proposals worth asking a human about.

Two halves. `scan_once()` is the pure logic from #113: it takes already-gathered
signals and returns at most MAX_PROPOSALS `Proposal`s, ordered by what breaks
soonest. The signal sources below it (#116) are the outside world -- `gh` for
failing CI on the default branch and PyPI for pinned packages in
requirements.txt. `run_scan()` joins them: it gathers, filters trusted authors,
writes `waiting` approvals ("发现可做") and returns how many were new.

Only these two kinds are proposals (#146, #142 F): both are facts a machine can
check -- CI is red, or PyPI has moved past a pin. "Should this issue be done"
and "is this TODO worth cleaning" are judgements, and over real runs the
proposals built on them were wrong every time. The issue that *is* work gets
dispatched by sources/github.py's poll, not by this scanner.

Cadence is split on purpose. A failing CI run is cheap to ask about and goes
stale fast, so it is gathered on EVERY tick. Dependencies move on a human
scale, so they run once per local day, gated by a meta watermark
(`discover:<repo>:last_scan`, same shape as `github:<repo>:last_poll`). One
source failing prints a line and yields nothing; the other still runs.

The `scan_once` rules, in the order they apply:

    dedupe    same `key` twice = the same thing seen twice; the first wins.
    filter    an issue from a trusted author is already exempt from approval --
              it goes straight into events on another ticket, so proposing it
              here would ask permission for something that never needs it. No
              source emits issues since #146, so nothing carries `author`
              today; the branch belongs to the trusted-author path and stays.
    sort      ci-failure > dep, and equal ranks keep input order so the
              caller's own ordering (usually newest-first) survives.
    cap       3. Anything past the third is dropped, not queued for later: a
              fourth proposal is a backlog disguised as a decision.

Garbage in a signal dict does not raise. Unknown `signal` values, a missing key
and missing text fields are dropped or emptied, because this runs unattended
against data from outside the process. Silence is the failure mode a human can
still see; an exception here would kill the whole scan.
"""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import urllib.request
from dataclasses import dataclass, FrozenInstanceError
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import db  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
# The approval action string. #114 renders and executes these rows; until then
# they are just decisions a human can see.
ACTION = "发现可做"
TRUSTED_ENV = "WICK_TRUSTED_AUTHORS"
# Cheap + time-sensitive vs. once-a-day. The tuples are the cadence, not a hint.
EVERY_TICK_SIGNALS = ("ci-failure",)
DAILY_SIGNALS = ("dep",)

# Highest priority first. The order of this tuple IS the ranking; `_PRIORITY`
# turns it into the comparable integer, and nothing else may hardcode numbers.
# Two entries, and the self-check asserts exactly this: #146 dropped `issue` and
# `todo` because a judgement dressed as a signal was wrong every measured time.
SIGNALS = ("ci-failure", "dep")
_PRIORITY = {name: rank for rank, name in enumerate(SIGNALS)}
MAX_PROPOSALS = 3


@dataclass(frozen=True)
class Proposal:
    """One concrete thing the agent suggests doing, with the reason it exists.

    `key` is the dedupe identity and must be stable across scans -- two runs
    seeing the same failing CI job must produce the same key, or the cap fills
    with one incident. Shape: "<signal>:<repo>:<local id>", e.g.
    "ci-failure:wick:run-12345".
    """

    signal: str
    key: str
    title: str
    why: str
    repo: str
    ref: str


def _text(raw: dict, name: str) -> str:
    value = raw.get(name)
    return "" if value is None else str(value)


def scan_once(signals: list[dict], trusted_authors: set[str]) -> list[Proposal]:
    """Rank, dedupe, filter and cap one batch of signals.

    See the module docstring for the order. The input list is not modified.
    """
    seen: set[str] = set()
    kept: list[Proposal] = []
    # Dedupe and filter BEFORE capping: three copies of one key must not eat the
    # whole budget, and a trusted author's issue must not occupy a slot either.
    for raw in signals:
        signal = raw.get("signal")
        if signal not in _PRIORITY:
            continue
        author = raw.get("author")
        if signal == "issue" and author is not None and author in trusted_authors:
            continue
        key = _text(raw, "key")
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(Proposal(
            signal=signal,
            key=key,
            title=_text(raw, "title"),
            why=_text(raw, "why"),
            repo=_text(raw, "repo"),
            ref=_text(raw, "ref"),
        ))
    # sorted() is stable, so equal signals keep the order they arrived in.
    kept.sort(key=lambda p: _PRIORITY[p.signal])
    return kept[:MAX_PROPOSALS]


# ------------------------------------------------------------ signal sources
#
# Every function here is injectable (`api=`, `gh_list=`, `latest=`, `scan=`) so
# the self-check runs fixed data and never touches the network. They raise on
# failure; run_scan is what turns that into "this source contributed nothing".

def _gh_bin() -> str:
    for gh in (os.environ.get("WICK_GH_BIN"),
               str(Path.home() / "AppData" / "Local" / "gh-cli" / "bin" / "gh.exe"),
               "gh"):
        if not gh:
            continue
        if gh == "gh" or Path(gh).exists():
            return gh
    raise RuntimeError("找不到 gh CLI（设 WICK_GH_BIN 或装 GitHub CLI）")


def _gh_json(args: list[str], timeout: int = 30):
    proc = subprocess.run([_gh_bin(), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args)} 失败（{proc.returncode}）：{proc.stderr.strip()[:200]}")
    return json.loads(proc.stdout or "null")


def signals_ci(repo: str, api=None, now=None) -> list[dict]:
    """Failing CI runs on the default branch, younger than seven days.

    A feature branch going red is normal work in progress; only a failure that
    lands on the default branch is a real problem. Older failures are history --
    either a later success replaced them or the branch is gone -- and must not
    hold one of the three proposal slots forever. Key:
    `ci-failure:<repo>:<run id>`.
    """
    if api is None:
        api = lambda path: _gh_json(["api", path])  # noqa: E731
    meta = api(f"repos/{repo}") or {}
    branch = meta.get("default_branch")
    if not branch:
        raise RuntimeError(f"读不到 {repo} 的默认分支")
    data = api(f"repos/{repo}/actions/runs?status=failure&branch={branch}&per_page=5") or {}
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=7)
    out: list[dict] = []
    # Newest first is the API's own order; five is enough for a cap of three.
    for run in data.get("workflow_runs") or []:
        created = run.get("created_at")
        if not created:
            continue
        try:
            created_at = datetime.fromisoformat(str(created).replace("Z", "+00:00"))
        except ValueError:
            continue
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        if created_at <= cutoff:
            continue
        run_id = run.get("id")
        if run_id is None:
            continue
        if len(out) >= 5:
            break
        name = run.get("name") or run.get("display_title") or "CI"
        number = run.get("run_number")
        out.append({
            "signal": "ci-failure",
            "key": f"ci-failure:{repo}:{run_id}",
            "title": f"{name} #{number} 失败" if number is not None else f"{name} 失败",
            "why": f"{run.get('head_branch') or '默认分支'} 上的 CI 跑挂了",
            "repo": repo,
            "ref": run.get("html_url") or "",
        })
    return out


# A pinned requirement, the only shape where "current vs latest" is unambiguous.
_REQ_LINE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([^\s;#]+)")


def _pypi_latest(pkg: str, timeout: int = 15) -> str | None:
    url = f"https://pypi.org/pypi/{pkg}/json"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        data = json.load(response)
    return (data.get("info") or {}).get("version")


def signals_deps(path=None, latest=None) -> list[dict]:
    """Pinned requirements that PyPI has moved past. Key: `dep:<pkg>:<old>-<new>`.

    Only `pkg==version` lines are compared: `pkg>=3` carries no "old" version, so
    there is nothing to say moved. A missing requirements.txt is empty, not an
    error -- this repo has none today.
    """
    path = Path(path) if path is not None else PROJECT_ROOT / "requirements.txt"
    if not path.exists():
        return []
    latest = latest or _pypi_latest
    out: list[dict] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _REQ_LINE.match(line)
        if not match:
            continue
        pkg, old = match.group(1), match.group(2)
        new = latest(pkg)
        if not new or new == old:
            continue
        out.append({
            "signal": "dep",
            "key": f"dep:{pkg}:{old}-{new}",
            "title": f"{pkg} 可以从 {old} 升到 {new}",
            "why": f"requirements.txt 钉在 {old}，PyPI 上最新是 {new}",
            "repo": "",
            "ref": f"requirements.txt: {pkg}=={old}",
        })
    return out


# ------------------------------------------------------------------ run_scan

def _default_gather(name: str, repo: str) -> list[dict]:
    if name == "ci-failure":
        return signals_ci(repo)
    if name == "dep":
        return signals_deps()
    return []


def _gather_one(gather, name: str, repo: str, on_error=None) -> list[dict]:
    """One source, isolated: a dead network costs a stderr line, not the scan.

    `on_error(name, exc)` exists because isolation is this function's job (#146):
    the exception must not travel up to the resident loop, so a caller that wants
    to count consecutive failures (#144) needs a callback rather than a raise.
    """
    try:
        batch = gather(name, repo) or []
    except Exception as exc:  # noqa: BLE001 - unattended loop: log and move on
        print(f"discover: {name} 信号源失败，本轮跳过：{exc}", file=sys.stderr)
        if on_error is not None:
            on_error(name, exc)
        return []
    return [raw for raw in batch if isinstance(raw, dict)]


def trusted_authors(repo: str) -> set[str]:
    """Authors whose issues skip approval entirely.

    WICK_TRUSTED_AUTHORS (comma-separated) wins; an empty list falls back to the
    repo owner -- the person who already owns the work.
    """
    raw = os.environ.get(TRUSTED_ENV, "")
    names = {name.strip() for name in raw.split(",") if name.strip()}
    if not names:
        owner = repo.split("/")[0].strip()
        if owner:
            names.add(owner)
    return names


def _daily_due(conn, meta_key: str) -> bool:
    """Has the daily group already run since local midnight?"""
    last = db.get_meta(conn, meta_key)
    if not last:
        return True
    try:
        return datetime.fromisoformat(last) < datetime.fromisoformat(db.day_cutoff())
    except ValueError:
        return True  # a watermark we cannot read must not pin the scan forever


def _approval_seen(conn, key: str) -> bool:
    """Cross-round dedupe: has any live/dead decision already recorded this key?

    #113 only deduped inside one batch. Without this, the same failing CI run is
    proposed again on the next tick, because each scan starts from an empty
    `seen` set. waiting/approved/rejected all count -- a rejected proposal must
    not come back every tick either.
    """
    needle = json.dumps(key, ensure_ascii=False)
    escaped = (needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"))
    row = conn.execute(
        "SELECT 1 FROM approvals WHERE action=? "
        "AND status IN ('waiting','approved','rejected') "
        "AND detail LIKE ? ESCAPE '\\' LIMIT 1",
        (ACTION, f"%{escaped}%"),
    ).fetchone()
    return row is not None


def run_scan(conn, repo: str, *, gather=None, on_error=None) -> int:
    """Gather real signals and record the new proposals. Returns how many.

    A proposal is an approvals row with action "发现可做", event_id NULL and
    status waiting; detail has six fields (signal/key/title/why/repo/ref). An
    issue from a trusted author is not proposed -- it is enqueued as a
    `github_issue` event so the worker just does it, which is the whole point of
    the trust list. `github_issue` is the issue's identity, the same one
    sources/github.py's poll uses (#124): two names for one GitHub issue would
    mean two dedupe keys and two runs.

    The daily watermark is stamped with the START of the daily pass and written
    once the pass returns, matching github.py's poll: a source that fails still
    costs one attempt per day, not one attempt per tick, and a crash mid-pass
    retries next tick. `gather` is injectable so the self-check never runs gh or
    hits PyPI; `on_error(name, exc)` reports each failed source without touching
    the return value, which is how the resident worker counts consecutive
    failures (#144) that isolation deliberately keeps from raising.
    """
    gather = gather or _default_gather

    signals: list[dict] = []
    for name in EVERY_TICK_SIGNALS:
        signals.extend(_gather_one(gather, name, repo, on_error))

    watermark_key = f"discover:{repo}:last_scan"
    if _daily_due(conn, watermark_key):
        started = db.now()  # poll-start, like github.py: no gap, at most one redundant day
        for name in DAILY_SIGNALS:
            signals.extend(_gather_one(gather, name, repo, on_error))
        db.set_meta(conn, watermark_key, started)

    trusted = trusted_authors(repo)

    # Trusted issues bypass the proposal flow entirely: enqueue and let the
    # worker do the work. `allow_code` because "go do it" cannot be a task that
    # only touches .md files. The identity is `github_issue` + `<repo>#<number>`,
    # exactly what sources/github.py's poll enqueues (#124): the issue's own
    # identity, not a second one, so whichever path sees it first wins and the
    # other is a duplicate.
    for raw in signals:
        if raw.get("signal") != "issue" or raw.get("author") not in trusted:
            continue
        number = raw.get("number")
        if number is None:  # no number = no identity to dedupe on
            continue
        db.enqueue(conn, "github_issue", f"{repo}#{number}", {
            "repo": repo,
            "number": number,
            "title": raw.get("title") or "",
            "url": raw.get("ref") or "",
            "author": raw.get("author"),
            "state": "open",
            "body": "",
            "why": raw.get("why") or "",
            "discovered": True,
            "allow_code": True,
        })

    written = 0
    for proposal in scan_once(signals, trusted):
        if _approval_seen(conn, proposal.key):
            continue
        detail = {
            "signal": proposal.signal,
            "key": proposal.key,
            "title": proposal.title,
            "why": proposal.why,
            "repo": proposal.repo or repo,
            "ref": proposal.ref,
        }
        if db.request_approval(conn, None, ACTION, detail) is not None:
            written += 1
    return written


# ------------------------------------------------- approved proposal -> event
#
# A "发现可做" approval is not an action the worker can carry out; it is a
# decision to turn the proposal into work. The two decide paths (cli approve,
# panel POST /decide) call this at approval time, and the worker's
# process_approvals calls it again as a safety net -- db.enqueue dedupes on
# (discovered, key), so the second call returns the first event instead of a
# duplicate. It is not an irreversible action: the event is just a queue row.

DISCOVERED_SOURCE = "discovered"


def event_payload(detail: dict) -> dict:
    """The discovered-event payload for one approved proposal detail.

    The keys are the ones worker.handle -> agent's prompt renderer reads. A
    proposal detail has no author/number of its own, so both stay None rather
    than being invented. allow_code: a proposal is "go do it" and cannot be a
    *.md-only task.
    """
    return {
        "repo": _text(detail, "repo"),
        "number": detail.get("number"),
        "title": _text(detail, "title"),
        "author": detail.get("author"),
        "url": _text(detail, "ref"),
        "body": "",
        "state": "open",
        "why": _text(detail, "why"),
        "discovered": True,
        "allow_code": True,
    }


def enqueue_approved(conn, detail: dict) -> tuple[int | None, bool]:
    """Turn one approved "发现可做" detail into a discovered event.

    Returns (event_id, created), like db.enqueue. `source_id` is the proposal
    key and db.enqueue derives the dedupe key from (source_type, source_id);
    approving the same proposal twice therefore cannot create a second event.
    A detail with no key yields (None, False) -- an event without a stable
    identity has no business being queued.
    """
    key = _text(detail, "key").strip()
    if not key:
        return None, False
    return db.enqueue(conn, DISCOVERED_SOURCE, key, event_payload(detail))


def _selftest() -> int:
    """Invariants over random input, plus the examples the ticket names."""
    # 0. The signal set IS the guard, not a detail (#146, #142 F): `issue` and
    # `todo` are judgements, both were wrong in every measured run, and a scanner
    # that quietly grows them back is the regression this assertion catches.
    assert SIGNALS == ("ci-failure", "dep"), SIGNALS

    # 1. Empty in, empty out -- the scan must not invent work.
    assert scan_once([], set()) == []

    # 2. The properties, on random input: this is the part that would notice a
    # rewrite of the ranking or the cap going wrong, where a fixed expectation
    # would just be the implementation copied twice.
    rng = random.Random(20261122)
    for _ in range(300):
        batch = []
        for i in range(rng.randrange(0, 10)):
            signal = rng.choice(SIGNALS)
            batch.append({
                "signal": signal,
                # Deliberately collides so dedupe is exercised.
                "key": f"{signal}:{rng.choice(['wick', 'a/b'])}:{rng.randrange(0, 4)}",
                "title": f"t{i}",
                "why": f"w{i}",
                "repo": rng.choice(["wick", "a/b"]),
                "ref": f"ref-{i}",
            })
        snapshot = [dict(raw) for raw in batch]   # input must not be mutated

        out = scan_once(batch, set())

        # 3a. Never more than the cap.
        assert len(out) <= MAX_PROPOSALS, out
        # 3b. Keys are unique.
        keys = [p.key for p in out]
        assert len(keys) == len(set(keys)), keys
        # 3c. Signals are non-decreasing in priority (rank 0 first).
        ranks = [_PRIORITY[p.signal] for p in out]
        assert ranks == sorted(ranks), out
        # 3d. Nothing invented: every proposal traces to a key that came in.
        assert set(keys) <= {raw["key"] for raw in batch}, out
        assert batch == snapshot, "scan_once 改了调用者的输入列表"

    # 3. Ranking: every adjacent pair in SIGNALS must come out high-first, no
    # matter which one the caller passed first. Pairwise so the batch can never
    # hide the ranking behind the cap.
    for high, low in zip(SIGNALS, SIGNALS[1:]):
        pair = [{"signal": low, "key": f"{low}:wick:1"},
                {"signal": high, "key": f"{high}:wick:2"}]
        assert [p.signal for p in scan_once(pair, set())] == [high, low], pair

    # 4. Same signal: input order wins, and the cap drops the tail, not the head.
    five = [{"signal": "ci-failure", "key": f"ci-failure:wick:run-{i}"} for i in range(5)]
    assert [p.key for p in scan_once(five, set())] == \
        [f"ci-failure:wick:run-{i}" for i in range(3)]

    # 5. A duplicate key keeps the FIRST occurrence, even when the later copy
    # outranks it -- otherwise a re-seen signal could smuggle itself in twice.
    dupes = [
        {"signal": "dep", "key": "same:key:1", "title": "first"},
        {"signal": "ci-failure", "key": "same:key:1", "title": "second"},
    ]
    out = scan_once(dupes, set())
    assert [(p.key, p.title) for p in out] == [("same:key:1", "first")], out

    # 6. Junk: unknown signal types and empty keys are dropped, not crashed on.
    junk = [{"signal": "nonsense", "key": "nonsense:1"},
            {"signal": "dep", "key": ""},
            {"signal": "dep"},
            {"key": "ci-failure:missing"}]
    assert scan_once(junk, set()) == []

    # 7. A Proposal is frozen: later stages cannot quietly edit what was proposed.
    # setattr with a variable name so static checkers do not flag the on-purpose
    # illegal assignment as a bug in the module.
    field_name = "signal"
    try:
        setattr(scan_once([{"signal": "dep", "key": "dep:wick:9"}], set())[0],
                field_name, "ci-failure")
    except FrozenInstanceError:
        pass
    else:
        raise AssertionError("Proposal 必须是 frozen 的")

    # 8. Each signal source, against fixed data. No gh, no PyPI.
    calls: list[str] = []
    fixed_now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    # main 红 3 天前 / main 红 10 天前 / feature 分支红 1 天前。
    fake_runs = [
        {"id": 11, "name": "checks", "run_number": 3, "head_branch": "main",
         "html_url": "https://x/11", "created_at": "2026-12-04T12:00:00Z"},
        {"id": 12, "name": "checks", "run_number": 2, "head_branch": "main",
         "html_url": "https://x/12", "created_at": "2026-11-27T12:00:00Z"},
        {"id": 13, "name": "lint", "run_number": 1, "head_branch": "feature/x",
         "html_url": "https://x/13", "created_at": "2026-12-06T12:00:00Z"},
    ]

    def fake_api(path):
        calls.append(path)
        if path == "repos/cmyyy/wick":  # default branch comes from the API
            return {"default_branch": "main"}
        # The real API filters by branch; mirror that here so dropping the
        # `branch=` argument lets the feature-branch run survive.
        assert path == ("repos/cmyyy/wick/actions/runs"
                        "?status=failure&branch=main&per_page=5"), path
        return {"workflow_runs": [r for r in fake_runs if r["head_branch"] == "main"]}

    ci = signals_ci("cmyyy/wick", api=fake_api, now=fixed_now)
    assert calls == ["repos/cmyyy/wick",
                     "repos/cmyyy/wick/actions/runs?status=failure&branch=main&per_page=5"], calls
    # Only the recent default-branch failure: the 10-day-old one is history and
    # the feature-branch one is work in progress.
    assert [s["key"] for s in ci] == ["ci-failure:cmyyy/wick:11"], ci
    assert ci[0]["repo"] == "cmyyy/wick" and "checks" in ci[0]["title"], ci[0]

    # The default branch is read, never assumed: answering `trunk` must make the
    # runs query ask for `trunk`.
    def trunk_api(path):
        if path == "repos/cmyyy/wick":
            return {"default_branch": "trunk"}
        assert path == ("repos/cmyyy/wick/actions/runs"
                        "?status=failure&branch=trunk&per_page=5"), path
        return {"workflow_runs": []}

    assert signals_ci("cmyyy/wick", api=trunk_api, now=fixed_now) == []

    import tempfile
    with tempfile.TemporaryDirectory() as td:
        req = Path(td) / "requirements.txt"
        req.write_text("requests==2.0.0\nflask>=3.0\n# 注释\nnumpy==1.0.0\n",
                       encoding="utf-8")
        deps = signals_deps(req, latest=lambda pkg: {
            "requests": "2.31.0", "numpy": "1.0.0"}[pkg])
        assert [s["key"] for s in deps] == ["dep:requests:2.0.0-2.31.0"], deps
        # A missing requirements.txt is an empty list, not an exception, and
        # reading it must not create one.
        gone = Path(td) / "nope.txt"
        assert signals_deps(gone) == []
        assert not gone.exists()

    # 9. Trust list: env wins, empty falls back to the repo owner.
    assert trusted_authors("cmyyy/wick") == {"cmyyy"}, trusted_authors("cmyyy/wick")
    try:
        os.environ[TRUSTED_ENV] = " alice, ,bob "
        assert trusted_authors("cmyyy/wick") == {"alice", "bob"}, trusted_authors("cmyyy/wick")
    finally:
        os.environ.pop(TRUSTED_ENV, None)

    # 10. run_scan end to end on a temp DB with a fake gather.
    def fake_gather(name, repo):
        if name == "ci-failure":
            return [{"signal": "ci-failure", "key": "ci-failure:cmyyy/wick:11",
                     "title": "checks #3 失败", "why": "CI 红了", "repo": repo,
                     "ref": "https://x/11"}]
        if name == "dep":
            return [{"signal": "dep", "key": "dep:requests:2.0.0-2.31.0",
                     "title": "升级 requests", "why": "钉在旧版", "repo": "",
                     "ref": "requirements.txt"}]
        raise AssertionError(name)

    scan_conn = db.connect(":memory:")
    n1 = run_scan(scan_conn, "cmyyy/wick", gather=fake_gather)

    # Two signals, two waiting proposals, and nothing queued as work: a
    # proposal is a question, not a task.
    assert n1 == 2, n1
    rows = scan_conn.execute("SELECT * FROM approvals ORDER BY id").fetchall()
    assert len(rows) == 2, [dict(r) for r in rows]
    assert {r["action"] for r in rows} == {ACTION}, [dict(r) for r in rows]
    assert all(r["status"] == "waiting" and r["event_id"] is None for r in rows), \
        [dict(r) for r in rows]
    details = [json.loads(r["detail"]) for r in rows]
    for detail in details:
        assert set(detail) == {"signal", "key", "title", "why", "repo", "ref"}, detail
        assert detail["repo"], detail  # dep 的空 repo 由 run_scan 补上
    assert [d["key"] for d in details] == [
        "ci-failure:cmyyy/wick:11", "dep:requests:2.0.0-2.31.0"], details
    assert scan_conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 0

    # 11. Same day again: ci 每 tick 都扫，但跨轮查重挡住重复；日更的 dep 直接不扫。
    assert db.get_meta(scan_conn, "discover:cmyyy/wick:last_scan") is not None
    again: list[str] = []

    def same_day_gather(name, repo):
        again.append(name)
        return fake_gather(name, repo)

    n2 = run_scan(scan_conn, "cmyyy/wick", gather=same_day_gather)
    assert n2 == 0, n2
    assert again == ["ci-failure"], again  # 日更源的 watermark 挡住了它
    assert scan_conn.execute("SELECT COUNT(*) c FROM approvals").fetchone()["c"] == 2

    # 12. A watermark from before today makes the daily group run again; the same
    # keys are still deduped, so nothing is written twice.
    db.set_meta(scan_conn, "discover:cmyyy/wick:last_scan",
                "2000-01-01T00:00:00+00:00")
    seen: list[str] = []

    def counting_gather(name, repo):
        seen.append(name)
        return fake_gather(name, repo)

    assert run_scan(scan_conn, "cmyyy/wick", gather=counting_gather) == 0
    assert set(seen) == {"ci-failure", "dep"}, seen

    # 13. Cross-round dedupe covers rejected rows too. A fresh DB that already
    # has a rejected decision for the CI key must not propose it again -- delete
    # `_approval_seen` and this asserts 2 instead of 1.
    rejected = db.connect(":memory:")
    try:
        aid = db.request_approval(rejected, None, ACTION, {
            "signal": "ci-failure", "key": "ci-failure:cmyyy/wick:11",
            "title": "t", "why": "w", "repo": "cmyyy/wick", "ref": "r"})
        assert aid is not None
        db.decide_approval(rejected, aid, False)
        n3 = run_scan(rejected, "cmyyy/wick", gather=fake_gather)
        assert n3 == 1, n3  # 只剩 dep；ci 已被 rejected 记录挡住
        keys = {json.loads(r["detail"])["key"] for r in
                rejected.execute("SELECT detail FROM approvals").fetchall()}
        assert "ci-failure:cmyyy/wick:11" in keys, keys
        assert keys == {"ci-failure:cmyyy/wick:11",
                        "dep:requests:2.0.0-2.31.0"}, keys
    finally:
        rejected.close()

    # 14. One source raising costs that source only: the other still lands, and
    # the failure is visible on stderr instead of killing the scan.
    import contextlib
    import io

    def flaky_gather(name, repo):
        if name == "dep":
            raise RuntimeError("网断了")
        return fake_gather(name, repo)

    flaky = db.connect(":memory:")
    try:
        err = io.StringIO()
        reported: list[tuple[str, str]] = []
        with contextlib.redirect_stderr(err):
            n4 = run_scan(flaky, "cmyyy/wick", gather=flaky_gather,
                          on_error=lambda name, exc: reported.append((name, str(exc))))
        assert n4 == 1, n4  # ci only
        assert "dep" in err.getvalue() and "网断了" in err.getvalue(), err.getvalue()
        # #144: the same failure is reported to the caller, so the resident
        # worker can count it -- isolation stays here, the counting is upward.
        assert reported == [("dep", "网断了")], reported
        keys = {json.loads(r["detail"])["key"] for r in
                flaky.execute("SELECT detail FROM approvals").fetchall()}
        assert keys == {"ci-failure:cmyyy/wick:11"}, keys
    finally:
        flaky.close()

    # 15. An approved proposal becomes one discovered event, keyed by detail key.
    # The second call is what a duplicate approval does: it must return the
    # same event instead of queueing a second one (db.enqueue's dedupe_key).
    approved_conn = db.connect(":memory:")
    try:
        detail = details[0]  # ci-failure:cmyyy/wick:11 from run_scan above
        first_id, created = enqueue_approved(approved_conn, detail)
        assert first_id is not None and created is True, (first_id, created)
        again_id, created_again = enqueue_approved(approved_conn, detail)
        assert again_id == first_id and created_again is False, (again_id, created_again)
        assert approved_conn.execute(
            "SELECT COUNT(*) c FROM events").fetchone()["c"] == 1
        row = approved_conn.execute("SELECT * FROM events WHERE id=?",
                                   (first_id,)).fetchone()
        assert row["source_type"] == DISCOVERED_SOURCE, dict(row)
        assert row["source_id"] == detail["key"], dict(row)
        body = json.loads(row["payload"])
        assert body["title"] == detail["title"] and body["repo"] == detail["repo"], body
        assert body["url"] == detail["ref"] and body["why"] == detail["why"], body
        assert body["allow_code"] is True and body["discovered"] is True, body
        # A detail without a key cannot be deduped, so it is not queued at all.
        assert enqueue_approved(approved_conn, {"title": "no key"}) == (None, False)
    finally:
        approved_conn.close()

    scan_conn.close()

    print("discover.py selftest OK: SIGNALS 只有 ci-failure/dep / 优先级排序 / 同级保序 / "
          "上限 3 / key 去重留首次 / 随机不变量 / 坏输入不崩 / 两个信号源假数据 / "
          "run_scan 写 waiting 审批并返回新增数 / 同日只扫一次日更源 / 跨轮查重挡 rejected / "
          "单个信号源失败不影响另一个 / 批准转事件按 key 查重")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
