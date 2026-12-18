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
         lookback_days: int = 7) -> dict:
    """Run one incremental poll and enqueue new issues. Returns stats.

    `fetch` is injectable so the self-check never hits the network.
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

    conn.close()
    print("github.py selftest OK: PR 过滤 / 关闭过滤 / 去重 / 水位推进 / 正文截断")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
