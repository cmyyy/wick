"""GitHub issue event source: incremental polling via `since`.

Design notes:
- stdlib only (urllib); a few dozen lines of HTTP do not justify a dependency.
- The token is reused from the gh CLI (`gh auth token`) before falling back to
  GITHUB_TOKEN, so the project never keeps a second copy of a credential.
- The watermark lives in the DB meta table and records the START of the poll
  minus POLL_MARGIN, not the last issue's updated_at. The latter can silently
  skip items updated while a paged fetch is in flight. The margin covers
  GitHub's list-index lag: an issue created just before the poll started may
  not show up until the next poll, and without the overlap its created_at
  would already be behind the watermark and it would be missed forever.
  Re-fetching the overlap window is absorbed by dedupe.
- The issues endpoint also returns pull requests. They must be filtered by the
  `pull_request` key or they get processed as issues.
- `state=all` is deliberate: a closed issue that was opened after the watermark
  still needs a decision (duplicates get merged and closed). Closing an issue
  bumps `updated_at`, though, so the 7-day first-run lookback drags in every
  issue closed in that window. The poll loop drops them and counts them in
  `skipped_closed` so a mass re-dispatch cannot happen silently.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import db  # noqa: E402

API = "https://api.github.com"
GH_CANDIDATES = [
    os.environ.get("WICK_GH_BIN"),
    str(Path.home() / "AppData" / "Local" / "gh-cli" / "bin" / "gh.exe"),
    "gh",
]
BODY_LIMIT = 4000  # issue bodies can be long; only the head is useful inside a prompt
# GitHub's issue list can lag behind creation/update by a few seconds. Back the
# watermark off by this much so an item that becomes visible one poll late is
# still inside the next `since`; duplicates are absorbed by source_id dedupe.
POLL_MARGIN = timedelta(seconds=60)
# PR states (open/merged/closed) for the board badges. Refreshed alongside the
# issue poll, at most once per interval so a newly-opened or merged PR shows up
# within one 60s poll tick instead of staying on 「已提 PR」 for minutes.
PR_STATES_KEY = "github:pr_states"
PR_STATES_INTERVAL = timedelta(seconds=60)


TRUSTED_ENV = "WICK_TRUSTED_AUTHORS"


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


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_token() -> str | None:
    """Prefer the gh CLI token (nothing on disk here), then env vars."""
    for env in ("WICK_GITHUB_TOKEN", "GITHUB_TOKEN"):
        v = os.environ.get(env)
        if v:
            return v.strip()
    for gh in GH_CANDIDATES:
        if not gh:
            continue
        try:
            p = subprocess.run([gh, "auth", "token"], capture_output=True,
                               text=True, timeout=15)
            if p.returncode == 0 and p.stdout.strip():
                return p.stdout.strip()
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            continue
    return None


def _api_get(path: str, token: str | None, params: dict | None = None) -> tuple[list, dict]:
    url = f"{API}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "wick-agent")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r), dict(r.headers)
    except urllib.error.HTTPError as e:
        hint = {
            401: "token 无效或已过期",
            403: "权限不足或触发限流",
            404: "仓库不存在或无权限",
        }.get(e.code, "")
        raise RuntimeError(f"GitHub API {e.code} {hint}: {path}") from e


def fetch_pulls(repo: str, token: str | None = None, per_page: int = 100,
                max_pages: int = 3) -> list[dict]:
    """Fetch the repo's pull requests newest-updated first (all states).

    The repo already has 200+ PRs, so `updated desc` page 1 misses the earliest
    creations. Walk pages until a short page or `max_pages` (3) to cover the
    first PR for the heatmap.
    """
    out: list[dict] = []
    for page in range(1, max_pages + 1):
        data, _headers = _api_get(f"/repos/{repo}/pulls", token, {
            "state": "all",
            "sort": "updated",
            "direction": "desc",
            "per_page": str(per_page),
            "page": str(page),
        })
        if not isinstance(data, list):
            raise RuntimeError(f"意外的响应类型: {type(data)}")
        out.extend(data)
        if len(data) < per_page:
            break
    return out


def pr_states_from_pulls(pulls: list[dict]) -> dict[str, dict]:
    """Map PR number -> {"state": merged/open/closed, "created_at": ISO}.

    `merged_at` wins over `state`: GitHub reports a merged PR as state=closed.
    `created_at` feeds the board's per-creation-day heatmap; omitted when the
    payload lacks it.
    """
    states: dict[str, dict] = {}
    for pr in pulls:
        if not isinstance(pr, dict):
            continue
        number = pr.get("number")
        if number is None:
            continue
        if pr.get("merged_at"):
            state = "merged"
        elif pr.get("state") == "open":
            state = "open"
        else:
            state = "closed"
        entry: dict[str, str] = {"state": state}
        created_at = pr.get("created_at")
        if isinstance(created_at, str) and created_at.strip():
            entry["created_at"] = created_at
        states[str(number)] = entry
    return states


def refresh_pr_states(conn, repo: str, token: str | None = None, fetch=None,
                      now: datetime | None = None) -> dict:
    """Refresh meta `github:pr_states` at most once per PR_STATES_INTERVAL.

    `fetch` is injectable (no args) for the self-check. A failed fetch leaves
    the previous value untouched and returns ok=False; callers must not let it
    break the issue poll.
    """
    now = now or _now()
    raw = db.get_meta(conn, PR_STATES_KEY)
    if raw:
        try:
            old = json.loads(raw)
            fetched_at = datetime.fromisoformat(str(old.get("fetched_at", "")))
        except (TypeError, ValueError):
            fetched_at = None
        if fetched_at is not None:
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=timezone.utc)
            if now - fetched_at < PR_STATES_INTERVAL:
                return {"ok": True, "skipped": True, "fetched": 0}

    if fetch is None:
        fetch = lambda: fetch_pulls(repo, token=token)  # noqa: E731
    try:
        pulls = fetch()
        prs = pr_states_from_pulls(pulls)
    except Exception as exc:  # noqa: BLE001 - keep the old states, never fail poll
        return {"ok": False, "fetched": 0, "error": str(exc)}
    db.set_meta(conn, PR_STATES_KEY, json.dumps(
        {"fetched_at": _iso(now), "prs": prs}, ensure_ascii=False))
    return {"ok": True, "skipped": False, "fetched": len(prs)}


def fetch_issues(repo: str, since: str | None = None, token: str | None = None,
                 per_page: int = 100, max_pages: int = 10) -> list[dict]:
    """Fetch issues (PRs included by the API, filtered by the caller), oldest update first."""
    out: list[dict] = []
    params = {
        "state": "all",
        "sort": "updated",
        "direction": "asc",
        "per_page": str(per_page),
    }
    if since:
        params["since"] = since

    path = f"/repos/{repo}/issues"
    for _ in range(max_pages):
        page, _headers = _api_get(path, token, {**params, "page": str(len(out) // per_page + 1)})
        if not isinstance(page, list):
            raise RuntimeError(f"意外的响应类型: {type(page)}")
        out.extend(page)
        if len(page) < per_page:
            break
    return out


def summarize(issue: dict, repo: str) -> dict:
    """Shrink a GitHub issue to the minimal payload the worker needs."""
    body = issue.get("body") or ""
    if len(body) > BODY_LIMIT:
        body = body[:BODY_LIMIT] + "\n\n…（正文过长已截断）"
    return {
        "number": issue["number"],
        "title": issue.get("title", ""),
        "body": body,
        "url": issue.get("html_url", ""),
        "state": issue.get("state"),
        "labels": [l["name"] for l in issue.get("labels", [])],
        "author": (issue.get("user") or {}).get("login"),
        "repo": repo,
    }


def poll(conn, repo: str, fetch=None, token: str | None = None,
         lookback_days: int = 7, fetch_prs=None) -> dict:
    """Run one incremental poll and enqueue new issues. Returns stats.

    `fetch` and `fetch_prs` are injectable so the self-check never hits the
    network. PR state refresh is skipped when `fetch` is injected without
    `fetch_prs` (old tests stay offline).
    """
    started = _now()
    watermark = started - POLL_MARGIN  # overlap window for GitHub list-index lag
    meta_key = f"github:{repo}:last_poll"
    since = db.get_meta(conn, meta_key)
    if not since:
        since = _iso(started - timedelta(days=lookback_days) - POLL_MARGIN)

    if fetch is None:
        token = token if token is not None else resolve_token()
        fetch = lambda **kw: fetch_issues(token=token, **kw)  # noqa: E731
        if fetch_prs is None:
            fetch_prs = lambda: fetch_pulls(repo, token=token)  # noqa: E731

    raw = fetch(repo=repo, since=since)
    stats = {"fetched": len(raw), "skipped_pr": 0, "skipped_closed": 0,
             "created": 0, "duplicate": 0}

    # Authors whose issues skip the approval gate get a real code task: a
    # trusted author's "go do it" is not an .md-only errand. Without allow_code
    # the agent claims the event, sees it may only touch .md, and returns
    # "0 个文件 +0/-0" while the outbox still reports 完成.
    trusted = trusted_authors(repo)

    for issue in raw:
        if "pull_request" in issue:  # a PR is not an issue event
            stats["skipped_pr"] += 1
            continue
        if issue.get("state") != "open":  # a closed issue is history, not work
            stats["skipped_closed"] += 1
            continue
        payload = summarize(issue, repo)
        if payload.get("author") in trusted:
            payload["allow_code"] = True
        _eid, created = db.enqueue(
            conn, "github_issue", f"{repo}#{issue['number']}", payload
        )
        stats["created" if created else "duplicate"] += 1

    db.set_meta(conn, meta_key, _iso(watermark))
    if fetch_prs is not None:
        try:
            stats["pr_states"] = refresh_pr_states(conn, repo, fetch=fetch_prs)
        except Exception as exc:  # noqa: BLE001 - PR states must not break the poll
            stats["pr_states"] = {"ok": False, "error": str(exc)}
    stats["since"] = since
    stats["next_since"] = _iso(watermark)
    return stats


# ---------------------------------------------------------------- selftest

def _selftest() -> int:
    """Self-check: PR filtering, closed filtering, dedupe, watermark advance,
    body truncation. No network."""
    conn = db.connect(":memory:")
    repo = "cmyyy/wick"

    def fake_fetch(repo, since):
        return [
            {"number": 1, "title": "issue 一", "body": "正文", "html_url": "u1",
             "state": "open", "labels": [{"name": "tech-debt"}], "user": {"login": "cmyyy"}},
            {"number": 2, "title": "其实是个 PR", "body": "", "html_url": "u2",
             "state": "open", "labels": [], "user": {"login": "cmyyy"},
             "pull_request": {"url": "x"}},
            {"number": 3, "title": "长正文", "body": "x" * 5000, "html_url": "u3",
             "state": "open", "labels": [], "user": {"login": "cmyyy"}},
            {"number": 4, "title": "已经关掉了", "body": "不用做", "html_url": "u4",
             "state": "closed", "labels": [], "user": {"login": "cmyyy"}},
            {"number": 5, "title": "外人开的", "body": "要你批", "html_url": "u5",
             "state": "open", "labels": [], "user": {"login": "some-outsider"}},
        ]

    s1 = poll(conn, repo, fetch=fake_fetch)
    assert s1["fetched"] == 5, s1
    assert s1["skipped_pr"] == 1, s1           # the PR is dropped
    assert s1["skipped_closed"] == 1, s1       # so is the closed issue
    assert s1["created"] == 3, s1              # only three become events
    assert s1["duplicate"] == 0, s1

    row = conn.execute("SELECT payload FROM events WHERE source_id=?",
                       (f"{repo}#1",)).fetchone()
    p = json.loads(row["payload"])
    assert p["title"] == "issue 一" and p["labels"] == ["tech-debt"], p
    long_row = conn.execute("SELECT payload FROM events WHERE source_id=?",
                            (f"{repo}#3",)).fetchone()
    assert "已截断" in json.loads(long_row["payload"])["body"]

    # The repo owner (fallback trusted author) gets a real code task...
    assert p.get("allow_code") is True, p
    # ...an outsider does not, or the agent would burn a run returning +0/-0.
    outsider = conn.execute("SELECT payload FROM events WHERE source_id=?",
                            (f"{repo}#5",)).fetchone()
    assert "allow_code" not in json.loads(outsider["payload"]), outsider["payload"]

    # The closed issue never became an event.
    assert conn.execute("SELECT COUNT(*) c FROM events WHERE source_id=?",
                        (f"{repo}#4",)).fetchone()["c"] == 0

    # A second poll over the same batch creates nothing new.
    s2 = poll(conn, repo, fetch=fake_fetch)
    assert s2["created"] == 0 and s2["duplicate"] == 3, s2
    assert conn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 3

    # The watermark advanced and is passed back into the next fetch.
    assert db.get_meta(conn, f"github:{repo}:last_poll") is not None
    captured = {}

    def capture_fetch(repo, since):
        captured["since"] = since
        return []

    before = _now()
    poll(conn, repo, fetch=capture_fetch)
    assert captured["since"].endswith("Z"), captured
    captured_dt = datetime.strptime(captured["since"], "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=timezone.utc)
    assert captured_dt < before, (captured["since"], before)  # margin > 0

    # --- PR states (#218): 3-state mapping, meta write, 60s throttle,
    # failure keeps the old value.
    assert PR_STATES_INTERVAL == timedelta(seconds=60), PR_STATES_INTERVAL
    pr_fixture = [
        {"number": 205, "state": "closed", "merged_at": "2026-12-20T00:00:00Z",
         "created_at": "2026-11-20T03:00:00Z"},
        {"number": 217, "state": "open", "merged_at": None,
         "created_at": "2026-12-21T03:00:00Z"},
        {"number": 214, "state": "closed", "merged_at": None,
         "created_at": "2026-12-14T03:00:00Z"},
    ]
    calls = []

    def fake_prs():
        calls.append(1)
        return pr_fixture

    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    r1 = refresh_pr_states(conn, repo, fetch=fake_prs, now=t0)
    assert r1["ok"] is True and r1["fetched"] == 3, r1
    stored = json.loads(db.get_meta(conn, PR_STATES_KEY))
    assert stored["fetched_at"] == "2026-12-27T12:00:00Z", stored
    assert stored["prs"] == {
        "205": {"state": "merged", "created_at": "2026-11-20T03:00:00Z"},
        "217": {"state": "open", "created_at": "2026-12-21T03:00:00Z"},
        "214": {"state": "closed", "created_at": "2026-12-14T03:00:00Z"},
    }, stored

    r2 = refresh_pr_states(conn, repo, fetch=fake_prs, now=t0 + timedelta(seconds=30))
    assert r2.get("skipped") is True and len(calls) == 1, (r2, calls)
    r3 = refresh_pr_states(conn, repo, fetch=fake_prs, now=t0 + timedelta(seconds=90))
    assert r3["ok"] is True and not r3.get("skipped") and len(calls) == 2, (r3, calls)

    old_meta = db.get_meta(conn, PR_STATES_KEY)

    def fail_500():
        raise RuntimeError("GitHub API 500 : /repos/cmyyy/wick/pulls")

    r4 = refresh_pr_states(conn, repo, fetch=fail_500, now=t0 + timedelta(minutes=22))
    assert r4["ok"] is False, r4
    assert db.get_meta(conn, PR_STATES_KEY) == old_meta, "失败必须保留旧值"

    # poll 顺带刷新 PR 状态，且失败不影响 poll 本身。
    pconn = db.connect(":memory:")
    ps = poll(pconn, repo, fetch=lambda repo, since: [],
              fetch_prs=lambda: [{"number": 9, "state": "open", "merged_at": None,
                                  "created_at": "2026-12-01T00:00:00Z"}])
    assert ps["pr_states"]["ok"] is True, ps
    pstored = json.loads(db.get_meta(pconn, PR_STATES_KEY))
    assert pstored["prs"] == {
        "9": {"state": "open", "created_at": "2026-12-01T00:00:00Z"}}, pstored
    pconn.close()

    # fetch_pulls walks pages until a short page or max_pages=3.
    orig_api_get = _api_get
    pages: list[str] = []

    def fake_api_get(path, token, params=None):
        pages.append(str((params or {}).get("page")))
        if params["page"] == "1":
            return ([{"number": i} for i in range(100)], {})
        return ([{"number": 100 + i} for i in range(5)], {})

    globals()["_api_get"] = fake_api_get
    try:
        pulls = fetch_pulls(repo)
    finally:
        globals()["_api_get"] = orig_api_get
    assert pages == ["1", "2"], pages  # page 2 is short -> stop, no page 3
    assert len(pulls) == 105, len(pulls)

    pages.clear()

    def fake_api_get_full(path, token, params=None):
        pages.append(str((params or {}).get("page")))
        return ([{"number": 1} for _ in range(100)], {})

    globals()["_api_get"] = fake_api_get_full
    try:
        pulls = fetch_pulls(repo)
    finally:
        globals()["_api_get"] = orig_api_get
    assert pages == ["1", "2", "3"], pages  # capped at 3 pages
    assert len(pulls) == 300, len(pulls)

    fconn = db.connect(":memory:")
    bad = poll(fconn, repo, fetch=lambda repo, since: [], fetch_prs=fail_500)
    assert bad["fetched"] == 0 and bad["pr_states"]["ok"] is False, bad
    assert db.get_meta(fconn, PR_STATES_KEY) is None
    fconn.close()

    conn.close()
    print("github.py selftest OK: PR 过滤 / 关闭过滤 / 去重 / 水位推进 / 正文截断 / "
          "PR 状态三态与节流 / 失败保留旧值")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
