"""Discovery: from real signals to the few proposals worth asking a human about.

Two halves. `scan_once()` is the pure logic from #113: it takes already-gathered
signals and returns at most MAX_PROPOSALS `Proposal`s, ordered by what breaks
soonest. The signal sources below it (#116) are the outside world -- `gh` for
failing CI and open issues, PyPI for pinned packages in requirements.txt, and
`grep -rn` for TODO/FIXME in the source tree. `run_scan()` joins them: it
gathers, filters trusted authors, writes `waiting` approvals ("发现可做") and
returns how many were new.

Cadence is split on purpose. A failing CI run is cheap to ask about and goes
stale fast, so it is gathered on EVERY tick. Issues, dependencies and TODOs move
on a human scale, so they run once per local day, gated by a meta watermark
(`discover:<repo>:last_scan`, same shape as `github:<repo>:last_poll`). One
source failing prints a line and yields nothing; the other three still run.

The `scan_once` rules, in the order they apply:

    dedupe    same `key` twice = the same thing seen twice; the first wins.
    filter    an issue from a trusted author is already exempt from approval --
              it goes straight into events on another ticket, so proposing it
              here would ask permission for something that never needs it.
    sort      ci-failure > issue > dep > todo, and equal ranks keep input order
              so the caller's own ordering (usually newest-first) survives.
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
DAILY_SIGNALS = ("issue", "dep", "todo")

# Highest priority first. The order of this tuple IS the ranking; `_PRIORITY`
# turns it into the comparable integer, and nothing else may hardcode numbers.
SIGNALS = ("ci-failure", "issue", "dep", "todo")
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


def signals_issues(repo: str, gh_list=None) -> list[dict]:
    """Open issues. Key: `issue:<repo>:<number>`; `author` is what lets scan_once
    exempt a trusted author's issue instead of proposing it."""
    if gh_list is None:
        gh_list = lambda: _gh_json([  # noqa: E731
            "issue", "list", "--repo", repo, "--state", "open",
            "--json", "number,title,author", "--limit", "20"])
    out: list[dict] = []
    for issue in gh_list() or []:
        number = issue.get("number")
        if number is None:
            continue
        author = issue.get("author")
        if isinstance(author, dict):  # gh --json author returns {"login": ...}
            author = author.get("login")
        out.append({
            "signal": "issue",
            "key": f"issue:{repo}:{number}",
            "title": str(issue.get("title") or ""),
            "why": f"{author or '某人'} 开的 issue 还没关",
            "repo": repo,
            "ref": f"https://github.com/{repo}/issues/{number}",
            "author": author,
            "number": number,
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


_TODO_MARK = re.compile(r"TODO|FIXME")


def _grep_todos(root: Path) -> list[tuple[str, int, str]]:
    """`grep -rnE 'TODO|FIXME' src` as (path, line, text) triples.

    grep is preferred (it is the ticket's tool), with an in-process walk as the
    fallback: a native Windows Python process often has no coreutils on PATH, and
    a missing grep must not silently mean "the tree has no TODOs".
    """
    try:
        proc = subprocess.run(["grep", "-rnE", "TODO|FIXME", "src"],
                              cwd=str(root), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=15)
    except FileNotFoundError:
        return _walk_todos(root)
    if proc.returncode not in (0, 1):  # 1 is "no match", not a failure
        raise RuntimeError(f"grep 失败（{proc.returncode}）：{proc.stderr.strip()[:200]}")
    hits: list[tuple[str, int, str]] = []
    for line in proc.stdout.splitlines():
        path, sep, rest = line.partition(":")
        if not sep:
            continue
        number, sep, text = rest.partition(":")
        if not sep or not number.isdigit():
            continue
        hits.append((path.replace("\\", "/"), int(number), text))
    return hits


def _walk_todos(root: Path) -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for file in sorted((root / "src").rglob("*.py")):
        try:
            lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        rel = file.relative_to(root).as_posix()
        for number, text in enumerate(lines, 1):
            if _TODO_MARK.search(text):
                hits.append((rel, number, text))
    return hits


def signals_todos(root=None, scan=None) -> list[dict]:
    """Leftover TODO/FIXME notes in src/. Key: `todo:<path>:<line>`."""
    root = Path(root) if root is not None else PROJECT_ROOT
    hits = (scan or _grep_todos)(root)
    out: list[dict] = []
    for path, line, text in hits:
        # This module is full of the words it searches for -- the pattern, the
        # grep argv, its own docs and the self-check's fake data. Proposing the
        # detector as a TODO every scan is noise, so skip the scanner itself.
        try:
            if (root / path).resolve() == Path(__file__).resolve():
                continue
        except OSError:
            pass
        note = " ".join(str(text).split())[:120]
        out.append({
            "signal": "todo",
            "key": f"todo:{path}:{line}",
            "title": note or f"{path}:{line} 有段落没写完",
            "why": "源码里留着 TODO/FIXME，还没人认领",
            "repo": "",
            "ref": f"{path}:{line}",
        })
    return out


# ------------------------------------------------------------------ run_scan

def _default_gather(name: str, repo: str) -> list[dict]:
    if name == "ci-failure":
        return signals_ci(repo)
    if name == "issue":
        return signals_issues(repo)
    if name == "dep":
        return signals_deps()
    if name == "todo":
        return signals_todos()
    return []


def _gather_one(gather, name: str, repo: str) -> list[dict]:
    """One source, isolated: a dead network costs a stderr line, not the scan."""
    try:
        batch = gather(name, repo) or []
    except Exception as exc:  # noqa: BLE001 - unattended loop: log and move on
        print(f"discover: {name} 信号源失败，本轮跳过：{exc}", file=sys.stderr)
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


def run_scan(conn, repo: str, *, gather=None) -> int:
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
    hits PyPI.
    """
    gather = gather or _default_gather

    signals: list[dict] = []
    for name in EVERY_TICK_SIGNALS:
        signals.extend(_gather_one(gather, name, repo))

    watermark_key = f"discover:{repo}:last_scan"
    if _daily_due(conn, watermark_key):
        started = db.now()  # poll-start, like github.py: no gap, at most one redundant day
        for name in DAILY_SIGNALS:
            signals.extend(_gather_one(gather, name, repo))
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
    # 1. Empty in, empty out -- the scan must not invent work.
    assert scan_once([], set()) == []

    # 2. An issue from a trusted author is filtered, and it does not cost a slot.
    trusted = {"alice"}
    assert scan_once([{"signal": "issue", "key": "issue:wick:7", "author": "alice",
                       "title": "trusted", "why": "w", "repo": "wick",
                       "ref": "https://x/7"}], trusted) == []
    mixed = [
        {"signal": "issue", "key": "issue:wick:1", "author": "alice"},
        {"signal": "todo", "key": "todo:wick:2", "author": "alice"},
        {"signal": "issue", "key": "issue:wick:3", "author": "bob"},
    ]
    assert [p.key for p in scan_once(mixed, trusted)] == ["issue:wick:3", "todo:wick:2"], \
        "信任作者只该挡住 issue，别人的 issue 和他自己的 todo 不受影响"

    # 3. The properties, on random input: this is the part that would notice a
    # rewrite of the ranking or the cap going wrong, where a fixed expectation
    # would just be the implementation copied twice.
    rng = random.Random(20261122)
    authors = ["alice", "bob", "carol", "dave"]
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
                "author": rng.choice(authors),
            })
        trusted_set = {rng.choice(authors)}
        snapshot = [dict(raw) for raw in batch]   # input must not be mutated

        out = scan_once(batch, trusted_set)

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
        # 3e. A trusted author's issue never survives on its own: its key may only
        # appear when some OTHER (eligible) signal also carries that key.
        trusted_one = next(iter(trusted_set))
        eligible = {raw["key"] for raw in batch
                    if not (raw["signal"] == "issue" and raw.get("author") == trusted_one)}
        blocked = {raw["key"] for raw in batch} - eligible
        assert not blocked & set(keys), out
        assert batch == snapshot, "scan_once 改了调用者的输入列表"

    # 4. Ranking: every adjacent pair in SIGNALS must come out high-first, no
    # matter which one the caller passed first. Pairwise because a four-way
    # batch would hit the cap and test the cap instead of the ranking.
    for high, low in zip(SIGNALS, SIGNALS[1:]):
        pair = [{"signal": low, "key": f"{low}:wick:1"},
                {"signal": high, "key": f"{high}:wick:2"}]
        assert [p.signal for p in scan_once(pair, set())] == [high, low], pair

    # 5. Same signal: input order wins, and the cap drops the tail, not the head.
    five = [{"signal": "ci-failure", "key": f"ci-failure:wick:run-{i}"} for i in range(5)]
    assert [p.key for p in scan_once(five, set())] == \
        [f"ci-failure:wick:run-{i}" for i in range(3)]

    # 6. A duplicate key keeps the FIRST occurrence, even when the later copy
    # outranks it -- otherwise a re-seen signal could smuggle itself in twice.
    dupes = [
        {"signal": "todo", "key": "same:key:1", "title": "first"},
        {"signal": "ci-failure", "key": "same:key:1", "title": "second"},
    ]
    out = scan_once(dupes, set())
    assert [(p.key, p.title) for p in out] == [("same:key:1", "first")], out

    # 7. Junk: unknown signal types and empty keys are dropped, not crashed on.
    junk = [{"signal": "nonsense", "key": "nonsense:1"},
            {"signal": "dep", "key": ""},
            {"signal": "dep"},
            {"key": "ci-failure:missing"}]
    assert scan_once(junk, set()) == []

    # 8. A Proposal is frozen: later stages cannot quietly edit what was proposed.
    # setattr with a variable name so static checkers do not flag the on-purpose
    # illegal assignment as a bug in the module.
    field_name = "signal"
    try:
        setattr(scan_once([{"signal": "dep", "key": "dep:wick:9"}], set())[0],
                field_name, "todo")
    except FrozenInstanceError:
        pass
    else:
        raise AssertionError("Proposal 必须是 frozen 的")

    # 9. Each signal source, against fixed data. No gh, no PyPI, no filesystem
    # scan of this checkout.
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

    issues_raw = signals_issues("cmyyy/wick", gh_list=lambda: [
        {"number": 7, "title": "坏掉的 X", "author": {"login": "alice"}},
        {"number": 8, "title": "另一个", "author": {"login": "bob"}},
    ])
    assert [s["key"] for s in issues_raw] == ["issue:cmyyy/wick:7",
                                              "issue:cmyyy/wick:8"], issues_raw
    # author MUST be a plain login string: scan_once compares it to the trust set.
    assert issues_raw[0]["author"] == "alice" and issues_raw[0]["number"] == 7, issues_raw[0]

    import tempfile
    with tempfile.TemporaryDirectory() as td:
        req = Path(td) / "requirements.txt"
        req.write_text("requests==2.0.0\nflask>=3.0\n# 注释\nnumpy==1.0.0\n",
                       encoding="utf-8")
        deps = signals_deps(req, latest=lambda pkg: {
            "requests": "2.31.0", "numpy": "1.0.0"}[pkg])
        assert [s["key"] for s in deps] == ["dep:requests:2.0.0-2.31.0"], deps
        # A missing requirements.txt is an empty list, not an exception.
        assert signals_deps(Path(td) / "nope.txt") == []
        gone = Path(td) / "nope.txt"

    todos = signals_todos("/repo", scan=lambda root: [
        ("src/a.py", 3, "  # TODO 收拾这个"), ("src/b.py", 9, "FIXME: 修")])
    assert [s["key"] for s in todos] == ["todo:src/a.py:3", "todo:src/b.py:9"], todos
    assert todos[0]["title"] == "# TODO 收拾这个", todos[0]
    # The scanner's own file is skipped: its pattern/docs/selftest would
    # otherwise be proposed as a TODO on every scan.
    assert [s["key"] for s in signals_todos(PROJECT_ROOT, scan=lambda root: [
        ("src/discover.py", 7, "`grep -rn` for TODO/FIXME ..."),
        ("src/a.py", 1, "# TODO real")])] == ["todo:src/a.py:1"]
    assert not gone.exists()

    # 10. Trust list: env wins, empty falls back to the repo owner.
    assert trusted_authors("cmyyy/wick") == {"cmyyy"}, trusted_authors("cmyyy/wick")
    try:
        os.environ[TRUSTED_ENV] = " alice, ,bob "
        assert trusted_authors("cmyyy/wick") == {"alice", "bob"}, trusted_authors("cmyyy/wick")
    finally:
        os.environ.pop(TRUSTED_ENV, None)

    # 11. run_scan end to end on a temp DB with a fake gather.
    def fake_gather(name, repo):
        if name == "ci-failure":
            return [{"signal": "ci-failure", "key": "ci-failure:cmyyy/wick:11",
                     "title": "checks #3 失败", "why": "CI 红了", "repo": repo,
                     "ref": "https://x/11"}]
        if name == "issue":
            return [
                {"signal": "issue", "key": "issue:cmyyy/wick:7", "title": "坏掉的 X",
                 "why": "alice 开的", "repo": repo, "ref": "https://x/7",
                 "author": "alice", "number": 7},
                {"signal": "issue", "key": "issue:cmyyy/wick:8", "title": "另一个",
                 "why": "bob 开的", "repo": repo, "ref": "https://x/8",
                 "author": "bob", "number": 8},
            ]
        if name == "dep":
            return [{"signal": "dep", "key": "dep:requests:2.0.0-2.31.0",
                     "title": "升级 requests", "why": "钉在旧版", "repo": "",
                     "ref": "requirements.txt"}]
        if name == "todo":
            return [{"signal": "todo", "key": "todo:src/a.py:3", "title": "TODO",
                     "why": "没认领", "repo": "", "ref": "src/a.py:3"}]
        raise AssertionError(name)

    scan_conn = db.connect(":memory:")
    try:
        os.environ[TRUSTED_ENV] = "alice"
        n1 = run_scan(scan_conn, "cmyyy/wick", gather=fake_gather)
    finally:
        os.environ.pop(TRUSTED_ENV, None)

    # alice 的 issue 被过滤，所以这三个名额是 ci / bob 的 issue / dep。
    assert n1 == 3, n1
    rows = scan_conn.execute("SELECT * FROM approvals ORDER BY id").fetchall()
    assert len(rows) == 3, [dict(r) for r in rows]
    assert {r["action"] for r in rows} == {ACTION}, [dict(r) for r in rows]
    assert all(r["status"] == "waiting" and r["event_id"] is None for r in rows), \
        [dict(r) for r in rows]
    details = [json.loads(r["detail"]) for r in rows]
    for detail in details:
        assert set(detail) == {"signal", "key", "title", "why", "repo", "ref"}, detail
        assert detail["repo"], detail  # dep/todo 空 repo 由 run_scan 补上
    assert [d["key"] for d in details] == [
        "ci-failure:cmyyy/wick:11", "issue:cmyyy/wick:8",
        "dep:requests:2.0.0-2.31.0"], details

    # 信任作者的 issue 不进 approvals，直接进 events 等 worker 去做。身份是
    # github_issue + <repo>#<number>，和 poll 同一条（#124）。
    events = scan_conn.execute("SELECT * FROM events").fetchall()
    assert len(events) == 1 and events[0]["source_type"] == "github_issue", \
        [dict(e) for e in events]
    assert events[0]["source_id"] == "cmyyy/wick#7", dict(events[0])
    payload = json.loads(events[0]["payload"])
    assert payload["number"] == 7 and payload["author"] == "alice", payload

    # 12. Same day again: ci 每 tick 都扫，但跨轮查重挡住重复；日更三类直接不扫。
    assert db.get_meta(scan_conn, "discover:cmyyy/wick:last_scan") is not None
    again: list[str] = []

    def same_day_gather(name, repo):
        again.append(name)
        return fake_gather(name, repo)

    n2 = run_scan(scan_conn, "cmyyy/wick", gather=same_day_gather)
    assert n2 == 0, n2
    assert again == ["ci-failure"], again  # 日更三类的 watermark 挡住了它们
    assert scan_conn.execute("SELECT COUNT(*) c FROM approvals").fetchone()["c"] == 3
    assert scan_conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 1

    # 13. A watermark from before today makes the daily group run again; the same
    # keys are still deduped, so nothing is written twice.
    db.set_meta(scan_conn, "discover:cmyyy/wick:last_scan",
                "2000-01-01T00:00:00+00:00")
    seen: list[str] = []

    def counting_gather(name, repo):
        seen.append(name)
        return fake_gather(name, repo)

    try:
        os.environ[TRUSTED_ENV] = "alice"  # same trust set as run #1, so same keys
        assert run_scan(scan_conn, "cmyyy/wick", gather=counting_gather) == 0
    finally:
        os.environ.pop(TRUSTED_ENV, None)
    assert set(seen) == {"ci-failure", "issue", "dep", "todo"}, seen

    # 14. Cross-round dedupe covers rejected rows too. A fresh DB that already
    # has a rejected decision for the CI key must not propose it again -- delete
    # `_approval_seen` and this asserts 3 instead of 2.
    rejected = db.connect(":memory:")
    try:
        aid = db.request_approval(rejected, None, ACTION, {
            "signal": "ci-failure", "key": "ci-failure:cmyyy/wick:11",
            "title": "t", "why": "w", "repo": "cmyyy/wick", "ref": "r"})
        assert aid is not None
        db.decide_approval(rejected, aid, False)
        try:
            os.environ[TRUSTED_ENV] = "alice"  # keep issue 7 out, same as run #1
            n3 = run_scan(rejected, "cmyyy/wick", gather=fake_gather)
        finally:
            os.environ.pop(TRUSTED_ENV, None)
        assert n3 == 2, n3  # bob 的 issue + dep；ci 已被 rejected 记录挡住
        keys = {json.loads(r["detail"])["key"] for r in
                rejected.execute("SELECT detail FROM approvals").fetchall()}
        assert "ci-failure:cmyyy/wick:11" in keys, keys
        assert keys == {"ci-failure:cmyyy/wick:11", "issue:cmyyy/wick:8",
                        "dep:requests:2.0.0-2.31.0"}, keys
    finally:
        rejected.close()

    # 15. One source raising costs that source only: the other three still land,
    # and the failure is visible on stderr instead of killing the scan.
    import contextlib
    import io

    def flaky_gather(name, repo):
        if name == "issue":
            raise RuntimeError("网断了")
        return fake_gather(name, repo)

    flaky = db.connect(":memory:")
    try:
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            n4 = run_scan(flaky, "cmyyy/wick", gather=flaky_gather)
        assert n4 == 3, n4  # ci + dep + todo
        assert "issue" in err.getvalue() and "网断了" in err.getvalue(), err.getvalue()
        keys = {json.loads(r["detail"])["key"] for r in
                flaky.execute("SELECT detail FROM approvals").fetchall()}
        assert keys == {"ci-failure:cmyyy/wick:11", "dep:requests:2.0.0-2.31.0",
                        "todo:src/a.py:3"}, keys
    finally:
        flaky.close()

    # 16. An approved proposal becomes one discovered event, keyed by detail key.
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

    # 17. Poll and the trusted path must be ONE identity for one issue (#124).
    # poll 先派一条 issue，免批路径随后扫到同一条：db.enqueue 必须判成重复，
    # 库里只能有一行，且 poll 那条（带正文）原样保留。mutation：把 run_scan 里
    # 免批入队的 source_type 改回 "discovered"，这里立刻变成两行。
    from sources import github as github_source  # poll 的真实现，只换掉网络层

    both = db.connect(":memory:")
    try:
        def one_issue(repo, since):
            return [{"number": 7, "title": "坏掉的 X", "body": "正文来自 poll",
                     "html_url": "https://x/7", "state": "open", "labels": [],
                     "user": {"login": "alice"}}]

        stats = github_source.poll(both, "cmyyy/wick", fetch=one_issue)
        assert stats["created"] == 1, stats
        try:
            os.environ[TRUSTED_ENV] = "alice"  # same trusted author as the issue
            run_scan(both, "cmyyy/wick", gather=fake_gather)
        finally:
            os.environ.pop(TRUSTED_ENV, None)

        rows = both.execute("SELECT source_type, source_id, payload FROM events").fetchall()
        assert len(rows) == 1, [dict(r) for r in rows]
        assert rows[0]["source_type"] == "github_issue", dict(rows[0])
        assert rows[0]["source_id"] == "cmyyy/wick#7", dict(rows[0])
        assert json.loads(rows[0]["payload"])["body"] == "正文来自 poll", \
            "poll 先到的那条不能被免批路径顶掉"
    finally:
        both.close()

    scan_conn.close()

    print("discover.py selftest OK: 优先级排序 / 同级保序 / 上限 3 / key 去重留首次 / "
          "信任作者过滤 issue / 随机不变量 / 坏输入不崩 / 四个信号源假数据 / "
          "run_scan 写 waiting 审批并返回新增数 / 同日只扫一次日更源 / 跨轮查重挡 rejected / "
          "单个信号源失败不影响其他三个 / 批准转事件按 key 查重 / "
          "免批路径与 poll 共用 github_issue 身份")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
