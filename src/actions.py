"""Irreversible actions, only ever reached through an approved approval row.

Everything here changes something outside the worktree: it commits, pushes, and
opens a pull request. The gate is the caller's job -- `worker.process_approvals`
only runs rows the user has marked approved -- so these functions stay dumb and
just refuse to improvise: no branch guessing, no force push, no PR without a
pushed branch.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GH_CANDIDATES = [
    os.environ.get("WICK_GH_BIN"),
    str(Path.home() / "AppData" / "Local" / "gh-cli" / "bin" / "gh.exe"),
    "gh",
]
# github.com is unreachable without the local proxy on this machine; `git push`
# goes through it. api.github.com is the opposite: the proxy refuses to CONNECT
# there, so `gh` has to reach it directly (#40 T1). One HTTPS_PROXY cannot serve
# both, hence a per-program NO_PROXY instead of a global one.
# Empty string means "leave the env alone".
PROXY = os.environ.get("WICK_GITHUB_PROXY", "http://127.0.0.1:7890")
# The host `gh` must bypass the proxy for. Only `gh` gets it: git needs the
# proxy for github.com, and excluding both would break the push instead.
GH_DIRECT_HOST = "api.github.com"
# What a child that runs the agent must not inherit (#149). wick's own use of
# these is here -- the API token for issue polling, the webhook HMAC key, the
# delivery target -- and the agent needs none of them. Names, not a pattern:
# see `_child_env` for why a TOKEN|KEY|SECRET rule is wrong in both directions.
AGENT_SECRET_NAMES = frozenset({
    "GITHUB_TOKEN", "GH_TOKEN", "WICK_GITHUB_TOKEN",
    "WICK_HOOK_SECRET", "FEISHU_HOME_CHANNEL",
})


def _gh_bin() -> str:
    for gh in GH_CANDIDATES:
        if not gh:
            continue
        if gh == "gh" or Path(gh).exists():
            return gh
    raise RuntimeError("找不到 gh CLI（设 WICK_GH_BIN 或装 GitHub CLI）")


def _is_gh(argv0: str) -> bool:
    """Is this executable gh? The proxy rule differs per program, so the child's
    env is decided by what is being run, not by who called `_run`."""
    return Path(argv0).name.lower().removesuffix(".exe") == "gh"


def _child_env(argv0: str | None = None, *, strip_agent_secrets: bool = False) -> dict:
    """Env for one child process, keyed on the program it runs.

    `git push` keeps the proxy (github.com is only reachable through it); `gh`
    gets NO_PROXY=api.github.com so it talks to the API directly (#40 T1). Both
    keep HTTPS_PROXY -- the fix is an exemption, not a removal. `argv0=None`
    means "no program-specific proxy rule": used by callers that only want the
    scrubbed env.

    `strip_agent_secrets=True` is for children that run the agent (#149):
    the host agent and the self-checks. It removes exactly the
    names in `AGENT_SECRET_NAMES` and nothing else -- an allowlist of names to
    drop, not a pattern, because provider keys are spelled DEEPSEEK_API_KEY,
    ANTHROPIC_API_KEY, LLM_API_KEY, ... so any TOKEN|KEY|SECRET rule is either
    leaky (misses the next provider) or takes the host's model key away and
    stops every run from starting. The agent never needs wick's own five.
    `_run` leaves the default on purpose: `git push` / `gh pr create` are the
    main process spending its own credentials, not the agent's.

    env 剥离降低的是顺手拿到，不是拿不到——agent 与主进程同用户，仍然可以读
    ~/.wick/、profile 配置和主树里的 .env，真隔离要换用户或容器，本票不做。
    """
    env = {**os.environ}
    if strip_agent_secrets:
        # Case-insensitive: Windows treats gh_token and GH_TOKEN as one name,
        # so a lowercase spelling would otherwise walk straight through.
        for key in [k for k in env if k.upper() in AGENT_SECRET_NAMES]:
            del env[key]
    if argv0 is None or not PROXY:
        return env
    env.setdefault("HTTPS_PROXY", PROXY)
    env.setdefault("HTTP_PROXY", PROXY)
    if _is_gh(argv0):
        # Merge with whatever NO_PROXY the caller already exported: clobbering it
        # would silently widen the exemption for everything else gh calls.
        hosts = [h.strip() for h in (env.get("NO_PROXY") or "").split(",") if h.strip()]
        if GH_DIRECT_HOST not in [h.lower() for h in hosts]:
            hosts.insert(0, GH_DIRECT_HOST)
        # gh is a Go program: it reads both spellings, so set both.
        for key in ("NO_PROXY", "no_proxy"):
            env[key] = ",".join(hosts)
    return env


def _run(args: list[str], cwd: Path | str, timeout: int = 180) -> str:
    p = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       env=_child_env(args[0]))
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    if p.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])} 失败（{p.returncode}）: {out[-600:]}")
    return out


def _already_committed(worktree: Path, branch: str) -> bool:
    """Does HEAD already carry the commit this approval was meant to make?

    The "nothing staged" branch below is reached in three states, and only the
    last one is a real no-op (#40 T2):

    * `origin/<branch>` == HEAD: the commit AND the push landed and only
      `open_pr` died. This is the state the first real run got stuck in --
      re-running used to raise forever with the work already on the remote --
      so it must hand back that sha for the PR step.
    * HEAD ahead of `origin/<branch>` (or of every remote, when the push never
      landed): the commit exists, the push does not; finish it.
    * neither: nothing was committed here at all, and an empty commit would lie.

    A branch freshly cut from main has no `origin/<branch>` and no commit of its
    own, so it stays in the last bucket even though HEAD == origin/main. That is
    why the comparison is against the branch's own remote ref, not "any remote".
    """
    def git(*args: str) -> str | None:
        p = subprocess.run(["git", *args], cwd=str(worktree), capture_output=True,
                           text=True, encoding="utf-8", errors="replace")
        return (p.stdout or "").strip() if p.returncode == 0 else None

    head = git("rev-parse", "HEAD")
    remote = git("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}")
    if remote is not None and remote == head:
        # Already pushed: `git push` will say "Everything up-to-date", and the
        # only thing left to redo is the PR.
        return True
    if remote is not None:
        counting = ["rev-list", "--count", f"origin/{branch}..HEAD"]
    else:
        # The push never landed, so there is no remote branch to compare against:
        # only a commit that no remote has at all is worth finishing.
        counting = ["rev-list", "--count", "HEAD", "--not", "--remotes"]
    count = git(*counting)
    return bool(count) and int(count) > 0


def commit_and_push(worktree: Path, branch: str, message: str) -> str:
    """Commit everything in the worktree and push the branch. Returns the commit sha.

    Idempotent after a half success (#40 T2): when an earlier attempt already
    committed -- with or without the push -- and only `open_pr` failed, re-running
    finishes the job and returns that commit instead of refusing. A clean worktree
    with no commit of its own is still a real no-op and still raises.
    """
    _run(["git", "add", "-A"], worktree)
    rc = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(worktree)).returncode
    if rc == 0:
        # "Nothing staged" is not "nothing happened": the first real run committed
        # and pushed, then died in `open_pr`, and every retry tripped over this
        # guard with the commit sitting on the remote (#40 T2).
        if not _already_committed(worktree, branch):
            raise RuntimeError("worktree 里没有可提交的改动")
        sha = _run(["git", "rev-parse", "--short", "HEAD"], worktree)
        # Pushing an already-pushed commit exits 0 ("Everything up-to-date"), so
        # the recovery path is safe to take whenever the commit exists: it either
        # closes the missing push or does nothing.
        _run(["git", "push", "-u", "origin", branch], worktree, timeout=300)
        return sha
    _run(["git", "commit", "-m", message], worktree)
    sha = _run(["git", "rev-parse", "--short", "HEAD"], worktree)
    _run(["git", "push", "-u", "origin", branch], worktree, timeout=300)
    return sha


def open_pr(worktree: Path, repo: str, branch: str, base: str,
            title: str, body: str) -> str:
    """Open a PR for an already-pushed branch. Returns its URL.

    Idempotent after a half success (#288): an earlier attempt may have created
    the PR and died before the approval was marked executed, so a retry's
    `gh pr create` fails with "already exists". That is success -- fetch the
    existing PR's URL and return it. Any other error still raises.
    """
    try:
        out = _run([
            _gh_bin(), "pr", "create",
            "--repo", repo, "--head", branch, "--base", base,
            "--title", title, "--body", body,
        ], worktree, timeout=300)
    except RuntimeError as e:
        if "already exists" not in str(e):
            raise
        try:
            existing = _run([
                _gh_bin(), "pr", "list",
                "--repo", repo, "--head", branch, "--state", "all",
                "--json", "url", "--jq", ".[0].url",
            ], worktree, timeout=300).strip()
        except RuntimeError:
            existing = ""
        if existing.startswith("https://"):
            return existing
        raise
    for line in out.splitlines():
        if line.strip().startswith("https://"):
            return line.strip()
    raise RuntimeError(f"gh pr create 没有返回 PR 链接: {out[-300:]}")


def _commit_prefix(labels: list[str]) -> str:
    """Map an issue's labels to a conventional commit prefix.

    Ordered by specificity: a docs-only issue labelled both `docs` and `chore`
    should read `docs:`. Defaults to `fix` because most issues are reports.
    """
    for label, prefix in (
        ("docs", "docs"), ("documentation", "docs"),
        ("chore", "chore"), ("refactor", "refactor"),
        ("enhancement", "feat"), ("feature", "feat"),
        ("bug", "fix"), ("reliability", "fix"), ("tech-debt", "fix"),
    ):
        if any(label == str(x).lower() for x in labels):
            return prefix
    return "fix"


def _ref_suffix(number) -> str:
    """' (#12)' when there is an issue number, '' for a hand-queued task.

    A manual task has no number, and `(#?)` in a commit subject or PR title is a
    reference to nothing (#38 F3). Placeholder values count as "no number".
    """
    return f" (#{number})" if number not in (None, "", "?") else ""


def _short_title(title) -> str:
    """A one-line subject for a commit message / PR title (#54, #107).

    GitHub rejects a PR title over 256 characters, and a hand-queued task's
    `title` is the whole ticket text -- it must stay long, because the prompt
    renders it as the task description. So the short subject is derived here:
    whitespace collapsed to single spaces, cut down to the first sentence
    (a 句号 or 分号 ends it -- commas never do, they sit inside one clause),
    then truncated at 72 characters including the ellipsis, with a stable
    default when there is nothing to cut.
    """
    one_line = " ".join(str(title).split()) if title else ""
    if not one_line:
        return "wick: 自动改动"
    # #107: the ticket's first sentence is the subject; the rest is task text.
    # Split only on 句号 / 分号 -- "面板列表分页加筛选，文案去 AI 味" is one
    # sentence and cutting at "，" would drop half of it. `sep in one_line` is
    # load-bearing: without it `split(sep, 1)[0]` returns the whole string for a
    # separator that never occurs, so 分号 would never get a turn.
    for sep in ("。", "；"):
        if sep not in one_line:
            continue
        head = one_line.split(sep, 1)[0].strip()
        if head:
            one_line = head
            break
    if len(one_line) <= 72:
        return one_line
    return one_line[:71] + "…"


# Line-start report keys _pr_summary knows about. `判定` (verdict_of),
# `遗留问题` / `下次跟进` (leftover_of, follow-up scheduling) are the loop's
# bookkeeping and never belong in a PR body. `与预期不符` is different: since
# #120 it is body content ("the ticket said A, the code does B"), so only a bare
# 无 -- the prompt says to omit the line when nothing surprised the run -- is
# dropped, and prose keeps its label. Keyed, never positional: see _pr_summary.
_BOOKKEEPING_KEYS = ("判定", "遗留问题", "下次跟进", "与预期不符")


def _pr_summary(text: str) -> str:
    """The agent's report with its bookkeeping lines removed (#63).

    A `判定：已修复` at the top and `遗留问题：无` / `下次跟进：无` at the bottom are
    parsed by `progress.append`, but rendering them made every PR body look like
    a template with the answers left blank. Line-start keys only: a
    `遗留问题：` that actually carries prose keeps the prose (just the label is
    dropped), and the word 遗留 anywhere else in the report is untouched.
    """
    kept = []
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("*-•#> ").strip()
        key = value = ""
        for k in _BOOKKEEPING_KEYS:
            for sep in ("：", ":"):
                if line.startswith(k + sep):
                    key, value = k, line[len(k) + 1:].strip().strip("*").strip()
                    break
            if key:
                break
        if not key:
            kept.append(raw.rstrip())
            continue
        if key == "判定":
            continue
        if value.strip("。.，,；;！! ") in ("", "无", "None"):
            continue
        # 与预期不符 reads as "what the ticket claimed vs. what the code does", so
        # it keeps its label instead of becoming a dangling paragraph.
        kept.append(f"{key}：{value}" if key == "与预期不符" else value)
    return "\n".join(kept).strip()


def _pr_body(detail: dict, branch: str, sha: str, number: int | str | None, repo: str) -> str:
    """PR body with the sections CONTRIBUTING requires.

    #120: the body answers the one question the diff cannot -- why this change.
    The diff already is "what changed", and commit messages plus comments say
    why each line is there, so listing the files and their +X/-Y again is a
    third copy of the same fact with no new information. Only 为什么改 (the
    agent's root cause / surprises), 怎么验证的 (the checks worker really ran)
    and, when there was one, 审了什么.
    """
    summary = _pr_summary(detail.get("summary") or "") or "（未记录）"
    checks = detail.get("checks") or "?"
    # #56: `checks` is either "12/12" or the skipped sentence from
    # agent._checks_line. The second one must not get "项全绿" appended -- the
    # point of the sentence is that nothing was verified.
    if detail.get("checks_skipped"):
        checks_block = f"{checks}。"
    else:
        checks_block = (f"wick 在 worktree 里跑了项目的自检，{checks} 项全绿。"
                        f"自检由 worker 实际执行，不是 agent 自报。")
    # No number means a hand-queued task, not a missing value to paper over:
    # writing `Closes #?` would make the PR body claim a link it does not have
    # (#38 F3). Omit the line instead of printing a placeholder.
    closes = f"Closes #{number}\n\n" if number not in (None, "", "?") else ""
    # `review` is still the hook for a real review result, but a body that says
    # "未填写 —— 若这条跳过 reviewer…" on every single PR is a template with a hole
    # in it (#63). No review means no section, not a placeholder section.
    review = (detail.get("review") or "").strip()
    review_block = f"## 审了什么\n\n{review}\n\n" if review else ""
    return (
        f"{closes}"
        f"## 为什么改\n\n{summary}\n\n"
        f"## 怎么验证的\n\n"
        f"{checks_block}\n\n"
        f"{review_block}"
        f"---\n\n"
        f"由 [wick](https://github.com/{repo}) 在人工批准后自动提交。\n"
        f"- 分支 `{branch}`\n- commit `{sha}`\n"
    )


def execute_approval(approval: dict, worktree: Path) -> dict:
    """Carry out one approved action. `approval` is the row's detail as a dict."""
    action = approval.get("action") or "提 PR"
    repo = approval["repo"]
    branch = approval["branch"]
    base = approval.get("base", "main")
    number = approval.get("number")
    ref = _ref_suffix(number)
    # #54: `pr_title` is the short subject queued with the approval; older rows
    # predate that key, so they get the same shortening applied to whatever
    # title they carry instead of the raw ticket text (which GitHub rejects).
    title = approval.get("pr_title") or _short_title(
        approval.get("title") or (f"issue #{number}" if number else "手派任务"))
    prefix = _commit_prefix(approval.get("labels") or [])

    if action not in ("提 PR", "open_pr"):
        raise RuntimeError(f"不认识的动作: {action}")

    if not worktree.exists():
        raise RuntimeError(f"worktree 已不存在: {worktree}")

    sha = commit_and_push(
        worktree, branch,
        f"{prefix}: {title}{ref}\n\n"
        f"Automated by wick after a human approved the action.\n"
        f"Approved action: {action}\n",
    )
    url = open_pr(
        worktree, repo, branch, base,
        f"{prefix}: {title}{ref}",
        _pr_body(approval, branch, sha, number, repo),
    )
    return {"commit": sha, "url": url}


# ---------------------------------------------------------------- selftest

def _selftest() -> int:
    """Self-check: local commit/push against a bare repo; no network, no PR."""
    import tempfile
    global _run  # noqa: PLW0603 -- stubbed for #288 below, restored in finally

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        bare = tmp / "origin.git"
        work = tmp / "work"
        _run(["git", "init", "-q", "--bare", str(bare)], tmp)
        _run(["git", "clone", "-q", str(bare), str(work)], tmp)
        _run(["git", "config", "user.email", "t@t"], work)
        _run(["git", "config", "user.name", "t"], work)
        (work / "a.py").write_text("x = 1\n", encoding="utf-8")
        _run(["git", "add", "-A"], work)
        _run(["git", "commit", "-qm", "init"], work)
        _run(["git", "push", "-q", "-u", "origin", "HEAD:refs/heads/main"], work)
        _run(["git", "checkout", "-q", "-b", "wick/issue-9-run-9"], work)

        # T2 (#40): three clean-worktree states, and only one of them is a no-op.
        # Control 1 -- nothing happened at all: the branch is fresh, never pushed,
        # and has no commit of its own, so an empty commit would be a lie.
        try:
            commit_and_push(work, "wick/issue-9-run-9", "empty")
        except RuntimeError as e:
            assert "没有可提交的改动" in str(e), e
        else:
            raise AssertionError("空 worktree 应该拒绝提交")

        (work / "a.py").write_text("x = 2\n", encoding="utf-8")
        sha = commit_and_push(work, "wick/issue-9-run-9", "fix: 测试提交")
        assert len(sha) >= 7, sha

        # The branch really landed on the remote.
        out = _run(["git", "ls-remote", "--heads", str(bare)], tmp)
        assert "wick/issue-9-run-9" in out, out

        # Control 2 -- the reported half success: commit AND push landed, only
        # `open_pr` died. Clean worktree, HEAD == origin/<branch>. This is the
        # state the first real run was stuck in: it used to raise "没有可提交的
        # 改动" forever. It must hand back the same sha so the PR step can run.
        # Drop the equality case in _already_committed and this goes red.
        pushed_sha = _run(["git", "rev-parse", "HEAD"], work)
        commits_before_retry = _run(["git", "rev-list", "--count", "HEAD"], work)
        assert _run(["git", "rev-parse", "origin/wick/issue-9-run-9"], work) == pushed_sha, \
            "前置条件：push 已经落地"
        retried = commit_and_push(work, "wick/issue-9-run-9", "半成功后重跑")
        assert retried == sha, f"重跑应该返回已有的 commit {sha!r}，而不是 {retried!r}"
        assert _run(["git", "rev-parse", "HEAD"], work) == pushed_sha, "恢复路径不能改动 HEAD"
        assert _run(["git", "rev-list", "--count", "HEAD"], work) == commits_before_retry, \
            "恢复路径不能凭空多造一个 commit"

        # Control 3 -- commit landed, push did not. Same clean worktree, but HEAD
        # is ahead of origin/<branch>: recover and finish the push.
        (work / "a.py").write_text("x = 3\n", encoding="utf-8")
        _run(["git", "commit", "-qam", "本地已提交，但 push 没成功"], work)
        ahead_sha = _run(["git", "rev-parse", "HEAD"], work)
        commits_before = _run(["git", "rev-list", "--count", "HEAD"], work)
        assert _already_committed(work, "wick/issue-9-run-9"), "HEAD 已领先 origin，应该认得出来"
        recovered = commit_and_push(work, "wick/issue-9-run-9", "恢复路径不该再提交")
        assert recovered == _run(["git", "rev-parse", "--short", "HEAD"], work), recovered
        assert _run(["git", "rev-list", "--count", "HEAD"], work) == commits_before, \
            "恢复路径不能凭空多造一个 commit"
        assert ahead_sha in _run(["git", "ls-remote", "--heads", str(bare)], tmp), \
            "恢复路径没有把已有的 commit push 上去，后面的 open_pr 还是会失败"

        # Control 4 -- the branch was never pushed at all, so there is no
        # origin/<branch> to compare against: the commit has to be found via
        # "no remote has it". Delete that fallback and this goes red.
        _run(["git", "checkout", "-q", "-b", "wick/issue-9-run-10"], work)
        (work / "a.py").write_text("x = 4\n", encoding="utf-8")
        _run(["git", "commit", "-qam", "分支还没推过"], work)
        never_pushed = _run(["git", "rev-parse", "HEAD"], work)
        assert _already_committed(work, "wick/issue-9-run-10"), \
            "从未 push 过的分支上已经有 commit，应该认得出来"
        assert commit_and_push(work, "wick/issue-9-run-10", "恢复路径不该再提交") == \
            _run(["git", "rev-parse", "--short", "HEAD"], work)
        assert never_pushed in _run(["git", "ls-remote", "--heads", str(bare)], tmp), \
            "从未 push 过的分支，恢复路径应该把已有的 commit 推上去"

        # Unknown action is refused before touching anything.
        try:
            execute_approval({"action": "删库", "repo": "a/b", "branch": "x"}, work)
        except RuntimeError as e:
            assert "不认识的动作" in str(e), e
        else:
            raise AssertionError("未知动作应该被拒绝")

        # A missing worktree is refused, not guessed at.
        try:
            execute_approval({"action": "提 PR", "repo": "a/b", "branch": "x"},
                             tmp / "does-not-exist")
        except RuntimeError as e:
            assert "worktree 已不存在" in str(e), e
        else:
            raise AssertionError("缺失 worktree 应该被拒绝")

    # Commit prefix follows the issue's labels instead of a hardcoded `fix:`.
    assert _commit_prefix(["docs"]) == "docs"
    assert _commit_prefix(["documentation"]) == "docs"
    assert _commit_prefix(["chore"]) == "chore"
    assert _commit_prefix(["enhancement"]) == "feat"
    assert _commit_prefix(["bug"]) == "fix"
    assert _commit_prefix(["tech-debt"]) == "fix"
    assert _commit_prefix([]) == "fix"
    assert _commit_prefix(["Docs"]) == "docs", "label matching must be case-insensitive"
    assert _commit_prefix(["reliability", "docs"]) == "docs", "docs wins over a fix-ish label"

    # The PR body must carry the sections CONTRIBUTING requires.
    body = _pr_body(
        {"files": ["a.py", "b.py"], "diff": "+10/-2", "summary": "改了 a.py 的连接泄漏",
         "checks": "9/9"},
        "wick/issue-1-run-1", "abc1234", 1, "cmyyy/wick",
    )
    for section in ("Closes #1", "## 为什么改", "## 怎么验证的"):
        assert section in body, f"PR body 缺 {section}"
    assert "改了 a.py 的连接泄漏" in body and "9/9" in body
    # #120: the diff IS what changed, so the body must not restate it as a file
    # list or a +X/-Y tally. Put either one back and these go red.
    assert "## 改了什么" not in body, body[:400]
    assert "改动文件（" not in body and "+10/-2" not in body, body[:400]
    assert "- `a.py`" not in body and "- `b.py`" not in body, body[:400]
    assert "abc1234" in body and "wick/issue-1-run-1" in body
    assert "## 遗留" not in body and "无。若 review 中发现" not in body, \
        "遗留 那一节跟 summary 里的「遗留问题：无」重复且没有信息量"

    # Empty detail must still produce a valid, sectioned body.
    bare = _pr_body({}, "b", "sha", 2, "a/b")
    assert "## 为什么改" in bare and "（未记录）" in bare, bare[:200]
    assert "## 怎么验证的" in bare
    assert "改动文件（" not in bare, bare[:300]

    # 审了什么 only when there is a review. The old fallback printed
    # 「未填写 —— 若这条跳过 reviewer…」 on every PR, i.e. a template with a hole;
    # putting that fallback back must turn this red (#63).
    assert "## 审了什么" not in bare, "没有 review 时整节都该消失，不只是占位符消失"
    assert "未填写" not in bare, "未填写兜底不该再出现在 body 里"
    with_review = _pr_body({"review": "reviewer: 2 条严重，已改"}, "b", "sha", 3, "a/b")
    assert "## 审了什么" in with_review and "reviewer: 2 条严重，已改" in with_review
    # And it sits after 怎么验证的, which is where a reviewer of the PR looks.
    assert with_review.index("## 怎么验证的") < with_review.index("## 审了什么")
    # Blank/whitespace review is the same as no review, not an empty section.
    assert "## 审了什么" not in _pr_body({"review": "   "}, "b", "sha", 4, "a/b")

    # The accounting lines 判定 / 遗留问题：无 / 下次跟进：无 go to
    # progress.append, not to a PR reader. Real prose under the same keys stays.
    report = ("判定：已修复\n\n根因：actions.py 的兜底文案\n"
              "遗留问题：无\n下次跟进：无")
    cleaned = _pr_body({"summary": report, "files": ["a.py"], "diff": "+1/-0",
                        "checks": "9/9"}, "b", "sha", 5, "a/b")
    for gone in ("判定：", "遗留问题：无", "下次跟进：无"):
        assert gone not in cleaned, f"记账行 {gone!r} 漏进了 PR body"
    assert "根因：actions.py 的兜底文案" in cleaned, "删记账行不能连带删说明"
    # #120: even with `files`/`diff` present in the detail, neither the tally nor
    # the file list may reach the body.
    assert "改动文件（" not in cleaned and "+1/-0" not in cleaned, cleaned[:400]
    assert "- `a.py`" not in cleaned, cleaned[:400]
    assert "自检，9/9 项全绿" in cleaned
    # #56: a run aimed at another checkout ran nothing. The body must carry the
    # skipped sentence and must not append "项全绿" to it -- that is the claim
    # the sentence exists to deny.
    skipped_body = _pr_body(
        {"files": ["a.py"], "summary": "改了别的东西", "checks_skipped": True,
         "checks": "未跑（目标仓库不是本仓库，没有可用的自检清单）—— 本次改动没有经过自动验证"},
        "b", "sha", 5, "a/b")
    assert "未跑（目标仓库不是本仓库" in skipped_body, skipped_body[:400]
    assert "全绿" not in skipped_body and "9/9" not in skipped_body, skipped_body[:400]
    assert "没有经过自动验证" in skipped_body, skipped_body[:400]
    # A 遗留问题 that carries prose keeps the prose (label dropped), and the
    # word 遗留 in ordinary prose is not a key at all.
    with_leftover = _pr_body(
        {"summary": "判定：部分修复\n遗留问题：eval 用例还没补"}, "b", "sha", 6, "a/b")
    assert "eval 用例还没补" in with_leftover and "遗留问题：" not in with_leftover
    prose = "这条改动不动那段遗留问题：它已经没人调用了。"
    assert _pr_summary(prose) == prose, "正文中间的「遗留问题：」不是记账行，不能被截断"

    # #120: 与预期不符 is the other half of 为什么改 -- a ticket saying A while the
    # code does B is exactly what only the run knows. A bare 无 is a hole, not
    # information, so it must not reach the body.
    surprise = _pr_body({"summary": "根因：x.py:1\n与预期不符：ticket 说 A，实际是 B"},
                        "b", "sha", 7, "a/b")
    assert "与预期不符：ticket 说 A，实际是 B" in surprise, surprise[:300]
    assert "与预期不符" not in _pr_body({"summary": "根因：x.py:1\n与预期不符：无"},
                                       "b", "sha", 8, "a/b")

    # F3 (#38): a hand-queued task has no issue number. Omitting it must drop the
    # `Closes #?` line and every `(#?)` placeholder, not ship a link to nothing.
    no_number = _pr_body({"files": ["a.md"], "summary": "改了文档"},
                         "wick/issue-manual-run-1-attempt-1", "sha1", None, "cmyyy/wick")
    assert "Closes" not in no_number and "#?" not in no_number, no_number[:300]
    assert no_number.startswith("## 为什么改"), no_number[:80]
    assert _ref_suffix(None) == "" and _ref_suffix("?") == "" and _ref_suffix("") == ""
    assert _ref_suffix(12) == " (#12)"

    # #54: the subject sent to `gh pr create` and to `git commit -m` comes from
    # `_short_title`, never from the raw ticket text (GitHub rejects >256 chars,
    # and a hand-queued title is the whole task description).
    assert _short_title(None) == "wick: 自动改动" and _short_title("") == "wick: 自动改动"
    assert _short_title("  a\n b\t c ") == "a b c", "空白必须压成单行"
    length_72 = _short_title("x" * 500)
    assert len(length_72) == 72 and length_72.endswith("…"), len(length_72)
    assert _short_title("y" * 72) == "y" * 72, "正好 72 字符不该被截"

    # #107: the subject is the ticket's first sentence, not its opening 72 chars.
    # Three real historical titles: in the PR list each must read as one clause.
    # Commas are deliberately NOT separators -- #101 proves cutting at "，" would
    # drop "文案去 AI 味" and leave a meaningless half.
    assert _short_title(
        "实现 #104：删掉投递日限，只留预算闸门。用户明确要求：现在既有每日额度限制"
        "（WICK_DAILY_BUDGET 美元预算）…") == "实现 #104：删掉投递日限，只留预算闸门"
    assert _short_title(
        "实现 #103 的面板部分（不要动 outbox 限流，那是独立的活）。问题是事件列表没有"
        "区分度：39 条事件在页面上长得完全一样…"
    ) == "实现 #103 的面板部分（不要动 outbox 限流，那是独立的活）"
    assert _short_title(
        "实现 #101：面板列表分页加筛选，文案去 AI 味。两部分。一分页做在服务端不是前端切…"
    ) == "实现 #101：面板列表分页加筛选，文案去 AI 味"
    # Both separators count; and a title with neither is left as it was.
    assert _short_title("修 #99：面板定稿；顺手删限流") == "修 #99：面板定稿"
    assert _short_title("修 #98：只改渲染层") == "修 #98：只改渲染层"

    # Old approvals (queued before `pr_title` existed) must still run: the
    # consumer shortens their raw title instead of handing it to gh verbatim.
    # New approvals carry `pr_title` and it wins. A local bare origin plus a stub
    # `open_pr` keeps this off the network while still exercising the real
    # commit_and_push; the captured argv is what the check reads.
    global open_pr  # noqa: PLW0603 -- restored in the finally below
    with tempfile.TemporaryDirectory() as td:
        tmp54 = Path(td)
        bare54, work54 = tmp54 / "origin54.git", tmp54 / "work54"
        _run(["git", "init", "-q", "--bare", str(bare54)], tmp54)
        _run(["git", "clone", "-q", str(bare54), str(work54)], tmp54)
        _run(["git", "config", "user.email", "t@t"], work54)
        _run(["git", "config", "user.name", "t"], work54)
        (work54 / "a.py").write_text("x = 1\n", encoding="utf-8")
        _run(["git", "add", "-A"], work54)
        _run(["git", "commit", "-qm", "init"], work54)
        _run(["git", "push", "-q", "-u", "origin", "HEAD:refs/heads/main"], work54)
        _run(["git", "checkout", "-q", "-b", "wick/issue-manual-run-1-attempt-1"], work54)
        (work54 / "b.py").write_text("y = 2\n", encoding="utf-8")

        long_title = "修 #54：" + "这是一段很长的任务说明，本该整段进 prompt 而不是 PR 标题。" * 12
        seen: list[dict] = []
        real_open_pr = open_pr

        def stub_open_pr(worktree, repo, branch, base, title, body):
            seen.append({"repo": repo, "title": title, "body": body})
            return "https://example.invalid/pr/1"

        open_pr = stub_open_pr
        try:
            old_detail = {"action": "提 PR", "repo": "cmyyy/wick",
                          "branch": "wick/issue-manual-run-1-attempt-1",
                          "base": "main", "title": long_title, "labels": [],
                          "files": ["b.py"], "diff": "+1/-0", "summary": "s",
                          "checks": "12/12"}   # 老行：没有 pr_title
            assert execute_approval(old_detail, work54)["url"] == "https://example.invalid/pr/1"
            assert seen[0]["repo"] == "cmyyy/wick", seen[0]
            # The body really is the one _pr_body built, not just a string a
            # direct call produced: no 未填写 placeholder reaches `gh pr create`.
            assert "未填写" not in seen[0]["body"], seen[0]["body"][:300]
            assert seen[0]["title"] == f"fix: {_short_title(long_title)}", seen[0]["title"]
            assert len(_short_title(long_title)) <= 72, seen[0]["title"]

            seen.clear()
            new_detail = {**old_detail, "pr_title": "wick: 修 #54 的短标题"}
            execute_approval(new_detail, work54)
            assert "wick: 修 #54 的短标题" in seen[0]["title"], seen[0]["title"]
            assert _short_title(long_title) not in seen[0]["title"], "有 pr_title 时不该再用长标题"
        finally:
            open_pr = real_open_pr

    # T1 (#40): gh must reach api.github.com directly, git push must keep the
    # proxy. Two stub programs named exactly `gh` and `git` print the env their
    # child actually received -- asserting on _child_env() alone would stay green
    # if _run() stopped passing it down. No network: the question is env, not reach.
    import shutil

    def _stub_program(folder: Path, name: str) -> str:
        """An executable literally named `name` that dumps its own environment.

        The rule keys on the executable, so a stub with another name would prove
        nothing. Windows' printenv.exe prints the env whoever calls it, so a copy
        renamed `gh.exe` is still printenv -- that is the stub there.

        On POSIX that trick is wrong: printenv is a multi-call binary (GNU
        coreutils, busybox) that dispatches on argv[0]. Copied to `gh` it looks
        itself up as "gh", fails with `coreutils: unknown program 'gh'`, and the
        check ends up asserting coreutils' program table instead of the env --
        green on Windows, red on CI. A shebang script names printenv in its body,
        so what the file is called cannot matter. Written as bytes, not text: a
        CRLF after the shebang would break it on Linux.
        """
        if os.name == "nt":
            src = shutil.which("printenv")
            if not src:
                raise RuntimeError("selftest 需要 printenv（git 自带）")
            dst = folder / (name + ".exe")
            shutil.copy2(src, dst)
            return str(dst)
        dst = folder / name
        dst.write_bytes(b"#!/bin/sh\nexec printenv\n")
        dst.chmod(0o755)
        return str(dst)

    def _env_of(dump: str) -> dict:
        """Parse `printenv` output into env vars, uppercased.

        Windows env blocks are case-insensitive, so a child that was handed both
        NO_PROXY and no_proxy may only see one of them; comparing uppercase keys
        keeps the check about the value, not the spelling the OS happened to keep.
        """
        pairs = (line.split("=", 1) for line in dump.splitlines() if "=" in line)
        return {k.upper(): v for k, v in pairs}

    global PROXY
    saved_proxy = PROXY
    PROXY = "http://127.0.0.1:7890"  # pinned: this check is about the env shape
    saved_np = {k: os.environ.pop(k) for k in ("NO_PROXY", "no_proxy") if k in os.environ}
    try:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            gh_env = _env_of(_run([_stub_program(tmp, "gh")], tmp))
            git_env = _env_of(_run([_stub_program(tmp, "git")], tmp))
        assert GH_DIRECT_HOST in gh_env.get("NO_PROXY", ""), (
            f"gh 子进程的 NO_PROXY 里没有 {GH_DIRECT_HOST}：{gh_env.get('NO_PROXY')!r}")
        assert "NO_PROXY" not in git_env, (
            f"git 子进程不该排除代理（git push 要走代理），却拿到 NO_PROXY={git_env.get('NO_PROXY')!r}")
        # Both still see the proxy: T1 is an exemption for one host, not "drop it".
        assert gh_env.get("HTTPS_PROXY") and git_env.get("HTTPS_PROXY"), (
            f"两边都应该拿到代理：gh={gh_env.get('HTTPS_PROXY')!r} git={git_env.get('HTTPS_PROXY')!r}")
        # #149: the agent's scrub must NOT apply here. `gh pr create` is the main
        # process spending its own token, not the agent -- taking GH_TOKEN away
        # would break the approval path silently, only on machines that export it.
        with tempfile.TemporaryDirectory() as td2:
            prior_token = os.environ.get("GH_TOKEN")
            os.environ["GH_TOKEN"] = "probe-token"
            try:
                kept = _env_of(_run([_stub_program(Path(td2), "gh")], td2))
            finally:
                if prior_token is None:
                    os.environ.pop("GH_TOKEN", None)
                else:
                    os.environ["GH_TOKEN"] = prior_token
        assert kept.get("GH_TOKEN") == "probe-token", (
            f"_run 不该给自己剥凭据（gh pr create 要用），却拿到 GH_TOKEN={kept.get('GH_TOKEN')!r}")
    finally:
        PROXY = saved_proxy
        os.environ.update(saved_np)

    # #288: `gh pr create` saying the PR already exists is a half success, not a
    # failure -- an earlier attempt created the PR and died before recording it.
    # Re-running must hand back that PR's URL instead of failing the approval.
    real_run = _run
    try:
        calls: list[list[str]] = []

        def stub_existing(args, cwd, timeout=180):
            calls.append(list(args))
            if args[1:3] == ["pr", "create"]:
                raise RuntimeError(
                    'gh pr create 失败（1）: a pull request for branch '
                    '"wick/b" into branch "main" already exists')
            return "https://github.com/x/y/pull/9"

        _run = stub_existing
        found = open_pr(Path("."), "x/y", "wick/b", "main", "t", "b")
        assert found == "https://github.com/x/y/pull/9", found
        assert len(calls) == 2, calls
        lookup = calls[1]
        assert lookup[1:3] == ["pr", "list"], lookup
        for flag, value in (("--repo", "x/y"), ("--head", "wick/b"), ("--state", "all")):
            assert lookup[lookup.index(flag) + 1] == value, lookup
        assert "--json" in lookup and "url" in lookup, lookup

        # A lookup that finds nothing must not turn into a success: the original
        # "already exists" error is still what the caller sees.
        def stub_no_url(args, cwd, timeout=180):
            if args[1:3] == ["pr", "create"]:
                raise RuntimeError("gh pr create 失败（1）: ... already exists ...")
            raise RuntimeError("gh pr list 失败（1）: no pull requests found")

        _run = stub_no_url
        try:
            open_pr(Path("."), "x/y", "wick/b", "main", "t", "b")
        except RuntimeError as e:
            assert "already exists" in str(e), e
        else:
            raise AssertionError("取不到已有 PR 的 URL 时应该照旧 raise 原错误")

        # Anything that is not "already exists" must still raise, untouched.
        def stub_other(args, cwd, timeout=180):
            raise RuntimeError("gh pr create 失败（1）: HTTP 403 Forbidden")

        _run = stub_other
        try:
            open_pr(Path("."), "x/y", "wick/b", "main", "t", "b")
        except RuntimeError as e:
            assert "403" in str(e), e
        else:
            raise AssertionError("非 already exists 的错误不该被吞")
    finally:
        _run = real_run

    print("actions.py selftest OK: 空提交拒绝 / commit+push 落地 / 未知动作拒绝 / "
          "commit 前缀按 label / PR body 无 review 时不输出审了什么、记账行不进 body / "
          "body 只讲为什么改、不带文件清单和 diff 统计 / "
          "无编号时不写 Closes #? / "
          "半成功后重跑能恢复（干净且真没改动仍拒绝） / 标题短化与老审批无 pr_title 也能执行 / "
          "gh 的 NO_PROXY 含 api.github.com 而 git 不含 / "
          "主进程的 git·gh 子进程仍带自己的凭据（剥的是 agent 那一侧） / "
          "PR 已存在时取回已有 URL 当成功、其他错误照旧 raise")
    return 0


if __name__ == "__main__":
    raise SystemExit(_selftest())
