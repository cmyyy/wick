"""Agent invocation: turn one event into one host-agent run.

Two modes, chosen by the event source:

- `handle_event` (D3): read-only analysis. The host CLI prints only the final
  response text, so no WebSocket client or control-ticket auth is needed.
- `handle_issue_fix` (D4): edit code inside a throwaway worktree, then verify by
  running the project's own self-checks. The verification is run by THIS module,
  never taken from the agent's own writeup: a self-report is not evidence.

Both paths carry cross-run memory (D7): the prompt gets the in-flight index and
this task's last rounds from `progress.load(task)` up front, and the run's
outcome is appended when it ends, so a second round on the same task continues
instead of re-analysing from zero. The append is fenced on the claim like every
other write a lease owns.

ponytail: one subprocess per event, no pooling. Fine at a few events per hour;
if throughput ever matters, this is where a resident gateway client would go.
"""
from __future__ import annotations

import ast
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

import adapter
import config  # ships beside this module; see config.py (#163)

# Loaded before the constants below, which read the environment: `wick init`'s
# file is the reason WICK_HERMES_BIN / WICK_HERMES_PROFILE can be left unset.
config.load()

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
DEFAULT_TIMEOUT = 900      # seconds; a real code-reading run can take minutes
FIX_TIMEOUT = 1500         # editing plus testing takes longer than pure analysis
CHECK_TIMEOUT = 300

log = logging.getLogger("wick.agent")

# The project's own self-checks double as its regression suite: four scripts,
# each assert-based, no test framework. Green here means nothing broke.
CHECKS = [
    ["src/db.py"],
    ["src/worker.py", "--selftest"],
    ["src/sources/github.py"],
    ["src/agent.py"],
    ["src/sandbox.py"],
    ["src/actions.py"],
    ["src/progress.py"],
    ["src/cli.py", "selftest"],
    ["src/outbox.py"],
    ["src/board/__main__.py", "--selftest"],
    ["eval/run.py", "--selftest"],
    ["eval/check-report.py", "--selftest"],
]

VERDICTS_FIX = ("已修复", "部分修复", "无法修复")
VERDICTS_ANALYZE = ("可处理", "需补充信息", "不处理")
# Injected when the task has no history: the prompt must still render, and the
# agent should know a first run is a first run.
NO_PROGRESS = "（没有历史进度：这是这个任务的第一次运行）"
# "No history" is not the same as "first run": a killed attempt writes nothing
# (progress.py records on RETURN), so a retry after a kill sees an empty task log
# too. `attempts` is the only signal that survives that kill (#50).
NO_PROGRESS_RETRY = (
    "（没有历史进度：这是本任务的第 {attempt} 次尝试。上一次尝试没有留下记录——它可能中途"
    "被杀或超时；先自己确认当前状态，不要假设上一轮什么都没做。）"
)
# #148: the other half of "what has already happened". A task log says what this
# task did; the delivered messages say what the USER already read -- and a second
# run that sends the same receipt again is the duplicate the ticket is about.
NO_DELIVERIES = "（没有最近投递记录）"
NO_NOTES = "（没有长期笔记）"
# The only irreversible action this version asks permission for.
_ACTION_LABEL = "提 PR"

# Files whose change alters how every future run behaves, or that a `git revert`
# cannot undo. Everything else is a branch, a pushed ref and an unmerged PR --
# all three discardable. Same argument Claude Code's auto mode uses for letting
# in-project edits through without a classifier (arXiv 2604.04978 §2: "in-project
# edits are reviewable via version control"). The one irreversible step, merging,
# is not in this path at all -- actions.execute_approval only commits, pushes and
# opens the PR.
GUARDED_FILES = ("AGENTS.md", "SOUL.md")
GUARDED_PREFIXES = ("src/prompts/",)
# Only the DDL, not the whole of db.py: `CREATE TABLE IF NOT EXISTS` never
# migrates an existing database, so a schema change is unrecoverable by revert.
# Rewriting a query in the same file is as recoverable as any other .py edit --
# guarding the file outright would send every claim_batch fix to a human for no
# reason (appr#77/#78 were exactly that).
SCHEMA_MARKERS = ("CREATE TABLE", "ALTER TABLE", "DROP TABLE", "CREATE INDEX", "DROP INDEX")

# Consecutive runs stopped by the host's own approval gate before we say
# something. Claude Code escalates to a human after 3 consecutive denials; the
# equivalent here is one alarm, because a run wick cannot finish is a mismatch
# between what the agent wants to run and what the host allows -- and only a
# human decides which side moves (allowlist entry, or a prompt rule).
_GATE_STREAK = "gate:blocked_streak"
_GATE_ALARM_AT = 3


def _note_gate_streak(conn, event_id: int | None, salvaged: bool) -> int:
    """Track consecutive gate blocks; alarm once when it reaches the threshold.

    Counts only the salvageable case (a run the gate stopped after the work was
    done). A genuine failure resets the streak: the two are different illnesses
    and mixing them would drown the signal.
    """
    import db as dbmod

    if not salvaged:
        dbmod.set_meta(conn, _GATE_STREAK, "0")
        return 0
    streak = int(dbmod.get_meta(conn, _GATE_STREAK) or 0) + 1
    dbmod.set_meta(conn, _GATE_STREAK, str(streak))
    if streak == _GATE_ALARM_AT:  # once, not on every further block
        dbmod.add_delivery(
            conn, event_id,
            f"连续 {streak} 次被 hermes 自己的审批闸门挡住（exit 3）。agent 想跑的命令"
            f"不在 allowlist 里，每次都在活干完之后被拦。两条路选一条："
            f"`hermes approvals suggest` 挑几条加进 config.yaml 的 command_allowlist，"
            f"或者在 src/prompts/issue_fix.md 里明确禁止它们。",
            kind="needs_you")
    return streak


def risk(changes: dict, checks: dict | None = None) -> tuple[str, str]:
    """How risky is this change? Returns (level, why).

    `auto` is not "no gate": the work still lands on a branch and an unmerged PR,
    and a bad one is closed or reverted. `ask` marks the two things a revert
    cannot reach -- agent behaviour (prompts, AGENTS.md) and schema that old
    databases will not migrate past -- plus the case where nothing was verified
    at all. Since #252 the level is recorded in approval detail, not a gate:
    opening a PR always auto-approves, merging is the human decision.

    The upstream checks already guarantee `checks['all_ok']`, `not blocked` and
    `changes['file_count']` before we get here, so re-testing them would only
    restate an invariant that already raised. `skipped` is different: an empty
    check list reports all_ok=True while nothing ran, which is exactly the run
    that must not pass on its own.
    """
    if checks and checks.get("skipped"):
        return "ask", "自检没跑（目标仓库没有可用的自检清单），等于没验过"
    files = changes.get("files") or []
    for name in files:
        if name in GUARDED_FILES:
            return "ask", f"{name} 一改就影响以后每一次运行，revert 不回来"
        if any(name.startswith(p) for p in GUARDED_PREFIXES):
            return "ask", f"{name} 决定 agent 怎么干活，不该由 agent 自己改"
    patch = changes.get("patch") or ""
    if "src/db.py" in files and any(m in patch for m in SCHEMA_MARKERS):
        return "ask", "schema 变更：老库不会被自动迁移，revert 也救不回来"
    added = changes.get("lines_added") or 0
    removed = changes.get("lines_removed") or 0
    if removed > added:
        return "ask", f"净删 {removed - added} 行，删代码比加代码难救"
    return "auto", f"{len(files)} 个文件 +{added}/-{removed}，自检全绿，PR 未合可弃"


REVIEW_PATCH_LIMIT = 6000
_REVIEW_DECISION_RE = re.compile(
    r"(?im)^\s*(?:[-*•>#]+\s*)?(?:\*\*)?\s*(?:判定|决定|结论|verdict|decision)"
    r"\s*(?:\*\*)?\s*[:：]\s*(?:\*\*)?\s*(auto|ask)\b")
_REVIEW_REASON_RE = re.compile(
    r"(?im)^\s*(?:[-*•>#]+\s*)?(?:\*\*)?\s*(?:理由|原因|reason)"
    r"\s*(?:\*\*)?\s*[:：]\s*(.+)$")


def render_reviewer_prompt(payload: dict, changes: dict, checks: dict) -> str:
    """The reviewer's entire input: task, diff summary, checks -- nothing else.

    Explicitly reasoning-blind (#184): the implementing agent's report, verdict,
    leftover and progress history are not passed in. The reviewer sees what was
    asked, what changed, and whether the checks ran; it forms its own view.
    """
    title = payload.get("title") or "(无标题)"
    body = payload.get("body") or "(正文为空)"
    patch = changes.get("patch") or ""
    if len(patch) > REVIEW_PATCH_LIMIT:
        patch = (patch[:REVIEW_PATCH_LIMIT]
                 + f"\n...（patch 已截断，原长 {len(patch)} 字符）")
    files = changes.get("files") or []
    return (
        "你是 wick 的审批复核者，只看下面给出的材料，判断这次审批应该自动放行"
        "（auto）还是留给人批（ask）。\n\n"
        "判断标准：改动是否可逆、是否会改变 agent 以后的行为或数据库 schema、"
        "是否删多于加、是否改动了不该由 agent 自己改的文件。不要猜测实现过程，"
        "也不要依赖任何自述报告。\n\n"
        "## 原始任务\n\n"
        f"标题：{title}\n\n正文：\n{body}\n\n"
        "## diff 摘要\n\n"
        f"文件清单（{len(files)} 个）：\n"
        + ("\n".join(f"- {f}" for f in files) if files else "（无文件）")
        + f"\n\n行数：+{changes.get('lines_added') or 0}/-{changes.get('lines_removed') or 0}\n\n"
        f"patch：\n```diff\n{patch}\n```\n\n"
        "## checks 结果\n\n"
        f"{_checks_line(checks)}\n\n"
        "## 输出格式（严格遵守）\n\n"
        "判定：auto 或 ask\n"
        "理由：一句话说明\n"
    )


def parse_reviewer(text: str | None) -> tuple[str | None, str]:
    """Extract `(decision, reason)` from reviewer output; decision None if absent."""
    raw = (text or "").strip()
    decision = None
    m = _REVIEW_DECISION_RE.search(raw)
    if m:
        decision = m.group(1).lower()
    else:
        for line in raw.splitlines():
            simple = line.strip().lstrip("-*•#> ").strip().strip("*").strip().lower()
            if simple in ("auto", "ask"):
                decision = simple
                break
    if decision is None:
        return None, ""
    reason = ""
    m2 = _REVIEW_REASON_RE.search(raw)
    if m2:
        reason = m2.group(1).strip().strip("*").strip()
    if not reason:
        others = []
        for line in raw.splitlines():
            stripped = line.strip()
            if _REVIEW_DECISION_RE.match(stripped):
                continue
            if stripped:
                others.append(stripped)
        reason = " ".join(others).strip()
    return decision, reason[:500]


def review_change(payload: dict, changes: dict, checks: dict) -> dict:
    """Ask the reviewer profile for auto/ask. Fail closed: any problem -> ask.

    Returns the dict recorded in `approvals.detail["reviewer"]`. Timeout,
    non-zero exit, missing binary, empty output and unparseable output all turn
    into an `ask` with the failure as the reason, so nothing passes unapproved
    by accident (#184).
    """
    prompt = render_reviewer_prompt(payload, changes, checks)
    try:
        out = adapter.review(prompt)
    except Exception as exc:  # noqa: BLE001 - fail closed on every failure mode
        return {"decision": "ask",
                "reason": f"reviewer 调用失败，按 ask 处理：{exc}"}
    decision, reason = parse_reviewer(out)
    if decision is None:
        snippet = " ".join((out or "").split())[:200]
        return {"decision": "ask",
                "reason": f"reviewer 输出解析不出判定，按 ask 处理：{snippet}"}
    return {"decision": decision, "reason": reason or f"reviewer 判定 {decision}"}


def _issue_number(payload: dict):
    """The issue number from a payload, or None when the task has no number.

    `payload.get("number")` is not enough on its own when deciding: a hand-queued
    event (#30) carries `"number": null`, and `get("number", "?")` returns None
    for that too -- the default only applies to a MISSING key. Both cases mean
    "no number", and passing that None on produced `wick/issue-None-run-3-attempt-2`
    and a prompt that said "None" (#40 T3).
    """
    number = payload.get("number")
    return None if number in (None, "", "?") else number


def _no_progress(attempts: int) -> str:
    """The "no history" marker, honest about retries.

    An empty task log cannot distinguish a first run from a retry whose
    predecessor was killed before it could record anything, so the attempt
    number decides which sentence the prompt gets (#50).
    """
    if attempts and attempts > 1:
        return NO_PROGRESS_RETRY.format(attempt=attempts)
    return NO_PROGRESS


def _past_text(rows) -> str:
    """One bullet per already-delivered message: `- 12-07 15:40 已提 PR #121`.

    Rows come from progress.past_deliveries, which already clipped each body to
    its first line. The bullets are the template's slot; an empty list renders
    the "nothing sent yet" marker instead of a blank line.
    """
    return "\n".join(f"- {r.get('at', '')} {r.get('line', '')}".rstrip()
                     for r in (rows or []) if r.get("line"))


def _render(template: str, payload: dict,
            progress: tuple[str, str] = ("", ""), past=None,
            attempts: int = 1, notes="", **extra) -> str:
    """Fill one template. `progress` is (index_text, task_text) from progress.load.

    Two slots, not one: the index describes OTHER in-flight tasks and must not
    be mistaken for this task's history. When task_text is empty the template's
    "first run" marker goes in -- a new task is never told it is a continuation.

    `past` is progress.past_deliveries' rows: what the user already read. It is
    a third slot rather than part of `progress` because it is not per-task and
    not per-round -- it is one global "don't repeat this" list (#148).

    `notes` is progress.notes_index(): one first-line summary per long-term note
    in ~/.wick/memory/notes/*.md, so every run sees the standing conclusions.

    `attempts` comes from the claimed event and is what keeps that marker from
    lying after a killed attempt: attempt 2 with no notes is a retry, not a
    first run.

    `issue_ref` carries the honest reference: "#12" for an issue, a plain label for
    a hand-queued task that has no number -- never "#?" (#38 F3).
    """
    tpl = (PROMPT_DIR / template).read_text(encoding="utf-8")
    index_text, task_text = progress
    notes_text = notes if isinstance(notes, str) else "\n".join(notes or [])
    labels = ", ".join(payload.get("labels") or []) or "(无)"
    number = _issue_number(payload)
    return tpl.format(
        # `or` rather than a default argument: these keys are present-and-null in
        # hand-queued payloads, where a get(key, default) keeps the None (#40 T3).
        repo=payload.get("repo") or "?",
        number=number if number is not None else "?",
        issue_ref=f"#{number}" if number is not None else "（手派任务，无编号）",
        title=payload.get("title") or "(无标题)",
        url=payload.get("url") or "",
        labels=labels,
        author=payload.get("author") or "(未知)",
        state=payload.get("state") or "(未知)",
        body=payload.get("body") or "(正文为空)",
        progress_index=index_text or "（没有其他进行中的任务）",
        progress_task=task_text or _no_progress(attempts),
        memory_notes=notes_text or NO_NOTES,
        past_deliveries=_past_text(past) or NO_DELIVERIES,
        **extra,
    )


def render_issue_prompt(payload: dict, progress: tuple[str, str] = ("", ""),
                        attempts: int = 1, past=None, notes="") -> str:
    """Read-only analysis prompt (D3)."""
    return _render("issue.md", payload, progress, past, attempts=attempts, notes=notes)


def _scope_text(payload: dict) -> str:
    """What this run is allowed to change (#38 F6, #55).

    Without --allow-code the rule has no exceptions and is not a list of code
    extensions: only `*.md` files may change. Anything else (yml, sh, sql, src/)
    fails the run loudly, and the prompt says so up front -- the gate is visible,
    not a classifier.
    """
    if payload.get("allow_code"):
        return "本任务允许改任何文件（派活时给了 --allow-code）。仍然只改必要的地方。"
    return ("本任务**只允许改 `*.md` 文件**（派活时没给 --allow-code）：改其它任何文件都会让本次"
            "运行失败。如果你判断必须改代码，停下来在输出里说明，不要改。")


def render_fix_prompt(payload: dict, worktree: Path, branch: str,
                      progress: tuple[str, str] = ("", ""),
                      attempts: int = 1, past=None, notes="") -> str:
    """Fix prompt pointing the agent at its own worktree (D4)."""
    return _render("issue_fix.md", payload, progress, past, attempts=attempts,
                   notes=notes, worktree=str(worktree), branch=branch,
                   scope=_scope_text(payload))


def render_dream_prompt(index: str, notes="", past=None) -> str:
    """Dreaming prompt: maintain ~/.wick/memory notes, bounded to wick's dirs."""
    import progress as progressmod

    tpl = (PROMPT_DIR / "dream.md").read_text(encoding="utf-8")
    notes_text = notes if isinstance(notes, str) else "\n".join(notes or [])
    try:
        names = sorted(p.name for p in progressmod.PROGRESS_DIR.glob("*.md")
                       if p.name != progressmod.INDEX_NAME)
    except OSError:
        names = []
    if len(names) > 200:
        names = names[:200] + [f"…（共 {len(names)} 个）"]
    return tpl.format(
        now=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        progress_dir=str(progressmod.PROGRESS_DIR),
        memory_dir=str(progressmod.MEMORY_DIR),
        progress_index=index or "（没有进行中的任务）",
        notes_index=notes_text or NO_NOTES,
        progress_files="\n".join(f"- {n}" for n in names) or "（还没有 progress 文件）",
        past_deliveries=_past_text(past) or NO_DELIVERIES,
    )


def _usage_columns(usage: dict) -> dict:
    """Map one usage ledger onto events' cost columns (#51).

    Prefers `total_including_auxiliary` (vision/compression/title calls are billed
    too), falling back to the main-loop keys. `cost_status == "unknown"` means the
    model has no pricing entry: cost_usd stays None, never 0.0.
    """
    total = usage.get("total_including_auxiliary")
    total = total if isinstance(total, dict) else {}

    def num(key):
        for src in (total, usage):
            value = src.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return value
        return None

    cost = num("estimated_cost_usd")
    if usage.get("cost_status") == "unknown":
        cost = None
    calls, tokens = num("api_calls"), num("total_tokens")
    return {
        "cost_usd": None if cost is None else float(cost),
        "api_calls": None if calls is None else int(calls),
        "total_tokens": None if tokens is None else int(tokens),
    }


def _record_usage(conn, event, usage: dict | None) -> None:
    """Write this attempt's spend onto its event. Never raises.

    Accounting is a side ledger: a missing file or a DB hiccup costs a warning,
    not the run's outcome.
    """
    if not usage:
        return
    try:
        import db as dbmod
        dbmod.record_usage(conn, event["id"], event["worker_id"],
                           event["attempts"], **_usage_columns(usage))
    except Exception as exc:  # noqa: BLE001 - must not fail a finished run
        log.warning("事件 %s 的用量没记上：%s", event["id"], exc)


def verdict_of(text: str, kind: str = "analyze") -> str | None:
    """Extract the first-line verdict the prompt template asks for.

    Returns one of the template's allowed verdicts, or None when the model did
    not follow the format. Callers must treat None as "unstructured output".
    """
    allowed = VERDICTS_FIX if kind == "fix" else VERDICTS_ANALYZE
    for line in text.splitlines():
        line = line.strip().lstrip("*").strip()
        if line.startswith("判定"):
            for v in allowed:
                if v in line:
                    return v
    return None


def pr_title_of(text: str | None, limit: int = 72) -> str | None:
    """The one-line PR subject the fix template asks the agent to write (#109).

    The ticket `title` stays whole because the prompt renders it as the task
    description; a one-sentence PR subject has to summarise the actual diff, and
    only the run that made the diff knows what changed. Parsed by line-prefix
    like `verdict_of`, tolerant of the bullets and bold the model adds. Returns
    None when the line is missing or unusable -- the caller falls back to
    `_short_title` and never hard-cuts, because a cut lands mid-sentence.
    """
    for line in (text or "").splitlines():
        head, sep, tail = line.strip().partition("：")
        if not sep:
            head, sep, tail = line.strip().partition(":")
        if not sep:
            continue
        # "PR 标题", "- PR 标题", "**PR 标题**" all name the same field.
        key = "".join(head.strip().strip("-*•#> \t").split()).upper()
        if key != "PR标题":
            continue
        value = " ".join(tail.split()).strip("`*").strip()
        # A model that pasted the ticket title back often keeps the dispatch
        # prefix; that prefix is not part of the subject.
        value = re.sub(r"^实现\s*[#＃]\d+\s*[：:]\s*", "", value)
        if not value or len(value) > limit:
            return None
        return value
    return None


def leftover_of(text: str) -> str:
    """The 遗留问题 / 遗留 / 下一步 line from a report, or 无.

    Progress must record what is still open -- that is the one part of the
    writeup the next run cannot reconstruct by itself.
    """
    for line in text.splitlines():
        m = re.match(r"\s*[-*#>]*\s*遗留(?:问题)?(?:\s*/\s*下一步)?\s*[:：]\s*(.+)", line)
        if m:
            return m.group(1).strip().strip("`*") or "无"
    return "无"


def _worktree_checks(worktree: Path) -> list[list[str]] | None:
    """Read `CHECKS = [...]` out of the worktree's own src/agent.py, literally.

    #248: main's CHECKS is the trust anchor, but a ticket that renames or
    deletes a selfcheck script leaves main pointing at a file the worktree no
    longer has. Only in that case does run_checks ask the worktree what its
    checks are. Parsed with ast + literal_eval and never exec/import: the file
    is code the candidate just wrote, and all we want from it is a plain list
    of check commands. Returns None on any doubt -- missing file, syntax
    error, no CHECKS binding, non-literal value, or a shape other than a
    non-empty list of non-empty lists of strings -- so the caller fails
    closed to main's list.
    """
    try:
        source = (Path(worktree) / "src" / "agent.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
    except (OSError, SyntaxError, UnicodeDecodeError):
        return None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign):
            targets, value = [node.target], node.value
        else:
            continue
        if not any(isinstance(t, ast.Name) and t.id == "CHECKS" for t in targets):
            continue
        if value is None:
            return None
        try:
            parsed = ast.literal_eval(value)
        except (ValueError, SyntaxError, TypeError):
            return None
        if (isinstance(parsed, list) and parsed
                and all(isinstance(item, list) and item
                        and all(isinstance(arg, str) for arg in item)
                        for item in parsed)):
            return [list(item) for item in parsed]
        return None
    return None


def run_checks(worktree: Path, timeout: int = CHECK_TIMEOUT, *,
               target_is_self: bool = True) -> dict:
    """Run the project's self-checks inside the worktree. This is the real verdict.

    #56: the check list below belongs to *this* repo. A run aimed at another
    checkout (payload `repo_dir`) has no such list, so it reports `skipped`
    instead of running twelve scripts that do not exist there and calling the
    twelve failures a red result. `all_ok` stays True on purpose: nothing failed
    and nothing ran -- the honesty lives in `_checks_line`, which must never
    print "0/0 通过" for this case.

    #248: when an entry in main's CHECKS no longer exists in the worktree (a
    ticket renamed/deleted that selfcheck script), fall back to the CHECKS the
    worktree itself declares, parsed as a literal with ast. If that cannot be
    read the main list still runs -- fail closed, same as before.
    """
    if not target_is_self:
        return {"passed": 0, "total": 0, "all_ok": True, "results": [],
                "skipped": True, "source": "main",
                "skipped_reason": "目标仓库不是本仓库，没有可用的自检清单"}

    # Every check prints Chinese ("12/12 通过"), and a Windows console defaults to
    # code page cp1252, which cannot encode it -- all twelve died in
    # UnicodeEncodeError before running an assertion (#42). This loop is the one
    # entry point they share, so the encoding is pinned here instead of in twelve
    # scripts. Set by us rather than inherited: with no PYTHONIOENCODING in the
    # parent this still has to be utf-8. The parent decodes with encoding="utf-8"
    # below, so only one spelling of the variable may reach the child -- on Windows
    # PYTHONIOENCODING and pythonioencoding are the same variable, and a duplicate
    # pair in the env block would contradict itself.
    #
    # #149: the same scrub as the host agent. A check script is code from the
    # worktree, i.e. code the agent just wrote -- inheriting the whole environment
    # made "print os.environ['GITHUB_TOKEN']" a one-line exfiltration. Provider
    # keys stay; wick's own names go (see actions.AGENT_SECRET_NAMES).
    import actions
    child_env = actions._child_env(strip_agent_secrets=True)
    for key in [k for k in child_env if k.upper() == "PYTHONIOENCODING"]:
        del child_env[key]
    child_env["PYTHONIOENCODING"] = "utf-8"
    missing = [args[0] for args in CHECKS if not (Path(worktree) / args[0]).exists()]
    check_list = CHECKS
    source = "main"
    if missing:
        own = _worktree_checks(worktree)
        if own is not None:
            check_list = own
            source = "worktree"
    results = []
    for args in check_list:
        cmd = [sys.executable, *args]
        try:
            p = subprocess.run(cmd, cwd=str(worktree), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=timeout,
                               env=child_env)
            ok = p.returncode == 0
            tail = ((p.stdout or "") + (p.stderr or "")).strip().splitlines()[-3:]
        except subprocess.TimeoutExpired:
            ok, tail = False, [f"TIMEOUT after {timeout}s"]
        results.append({"cmd": " ".join(args), "ok": ok, "tail": tail})
    passed = sum(1 for r in results if r["ok"])
    return {"passed": passed, "total": len(results),
            "all_ok": passed == len(results), "results": results,
            "source": source, "main_missing": len(missing)}


def _checks_line(checks: dict) -> str:
    # #56: never "0/0 通过" here. This string lands in the approval detail, the
    # delivery and the PR body, and those are what a human decides on -- "ran
    # nothing" must read as "not verified", not as a green tick.
    if checks.get("skipped"):
        return (f"未跑（{checks.get('skipped_reason', '没有可用的自检清单')}）"
                f"—— 本次改动没有经过自动验证")
    note = ""
    if checks.get("source") == "worktree":
        note = f"；清单取自 worktree：main 的 {checks.get('main_missing', 0)} 项脚本已不存在"
    if checks["all_ok"]:
        return f"{checks['passed']}/{checks['total']} 通过（本机实跑，非 agent 自报{note}）"
    # #300: a failed check's last output line is what says WHICH assertion
    # broke; the script name alone made every flake look identical.
    failed = []
    for r in checks["results"]:
        if r.get("ok"):
            continue
        tail = r.get("tail") or []
        if isinstance(tail, str):
            tail = [tail]
        lines = [" ".join(str(line).split()) for line in tail if str(line).strip()]
        last = lines[-1] if lines else ""
        if len(last) > 200:
            last = last[:200] + "…"
        failed.append(f"{r['cmd']}（{last}）" if last else r["cmd"])
    return f"{checks['passed']}/{checks['total']} 通过；失败: {'；'.join(failed)}（本机实跑{note}）"


def compose_fix_report(payload: dict, text: str, run_error: Exception | None,
                       checks: dict, changes: dict, worktree: Path, branch: str,
                       approval_id: int | None = None, no_changes: bool = False) -> str:
    verdict = verdict_of(text, "fix") if text else None
    number = payload.get("number")
    target = (f"{payload.get('repo','?')}#{number}" if number
              else f"{payload.get('repo','?')}（手派任务）")
    head = [
        f"针对 {target} {payload.get('title','')}",
        f"判定：{verdict or '（agent 未按格式输出）'}",
        f"分支：{branch}",
        f"worktree：{worktree}",
        f"改动：{changes['file_count']} 个文件 +{changes['lines_added']}/-{changes['lines_removed']}",
        f"自检：{_checks_line(checks)}",
    ]
    if no_changes:
        # F4 (#38) 方案 B: a read-only task (review/analysis) legitimately produces
        # no diff. Asking for approval to open a PR would only create a waiting row
        # that fails at commit_and_push -- the report itself is the deliverable.
        head.append("结果：没有改动可以提 PR —— 只读任务的报告就是产出，本次不写审批")
    if approval_id is not None:
        head.append(f"待批准：审批 #{approval_id}（{_ACTION_LABEL}）— 什么都没提交，等你点头")
    if changes["file_count"]:
        head.append("改动文件：")
        head += [f"- {f}" for f in changes["files"][:12]]
    body = [""]
    if run_error is not None:
        body += [f"**agent 运行失败**：{run_error}", ""]
    if text:
        body += ["—— agent 说明 ——", text]
    body.append("")
    if approval_id is not None:
        body += [f"批准: python src/cli.py approve {approval_id}",
                 f"拒绝: python src/cli.py reject {approval_id}"]
    else:
        body.append("审查后用 `python src/sandbox.py --prune` 清理 worktree")
    return "\n".join(head + body)


def _first_sentence(text: str) -> str:
    """One line, one sentence (#69). Used for the chat notice only."""
    for raw in (text or "").splitlines():
        line = " ".join(raw.split())
        if not line:
            continue
        for sep in ("。", "．"):
            if sep in line:
                return line.split(sep, 1)[0] + sep
        return line
    return ""


def compose_fix_notice(text: str, checks: dict, changes: dict, event_id: int,
                       approval_id: int | None = None,
                       no_changes: bool = False,
                       auto: bool = False) -> str:
    """The short completion notice (#69), at most four lines.

    The full report still goes into the approval detail and the PR body; this
    string is only what the chat channel gets, because a few hundred lines of
    transcript is not a notification. Deliberately no length knob: the format
    is fixed here, not configurable.

    `auto` says the gate already opened itself (risk() judged the change
    discardable). Saying "待批准" then would send the human to look for a
    decision that does not exist.
    """
    from actions import _pr_summary

    if checks.get("skipped"):
        checked = f"自检 未跑（{checks.get('skipped_reason', '没有可用的自检清单')}）"
    else:
        checked = f"自检 {checks['passed']}/{checks['total']}"
    lines = [
        f"#{event_id} 完成 · {changes['file_count']} 个文件 "
        f"+{changes['lines_added']}/-{changes['lines_removed']} · {checked}",
    ]
    first = _first_sentence(_pr_summary(text))
    if first:
        lines.append(first)
    if approval_id is not None:
        # The approve/reject CLI hints belong to `cli.py status` and the PR, not
        # to a chat message the user reads on a phone.
        lines.append(f"已自动批准 #{approval_id}（分支 + 未合 PR，弃掉即可）"
                     if auto else f"待批准 #{approval_id}")
    elif no_changes:
        lines.append("没有改动可以提 PR")
    return "\n".join(lines)


# `下次跟进：<ISO 时间> <做什么>`. The time may use T or a space and may carry a
# Z/±hh:mm offset; anything else is handed to db.schedule_followup(), which
# rejects it with ValueError rather than guessing.
_DUE_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?(?:Z|[+-]\d{2}:\d{2})?)\s*(.*)",
    re.S,
)


def next_followup(text: str) -> tuple[str, str] | None:
    """Split the output's `下次跟进` line into (when, what).

    None means "nothing to come back to": the line is absent, or the model wrote
    `无`. Parsing is deliberately forgiving -- validation (and dedupe) belong to
    db.schedule_followup().
    """
    for line in text.splitlines():
        line = line.strip().lstrip("*#>- ").strip()
        if not line.startswith("下次跟进"):
            continue
        for sep in ("：", ":"):
            if sep in line:
                value = line.split(sep, 1)[1].strip()
                break
        else:
            return None
        if not value or value.startswith("无"):
            return None
        m = _DUE_RE.match(value)
        if m is None:
            return value, "(未说明)"
        return m.group(1), m.group(2).strip() or "(未说明)"
    return None


def _queue_followup(conn, text: str) -> None:
    """Queue the followup slot the agent just wrote, if any.

    Never raises. The run has already succeeded by the time this is called; a
    malformed time or a DB hiccup costs one warning line, not a failed event.
    """
    slot = next_followup(text)
    if slot is None:
        return
    when, note = slot
    try:
        import db as dbmod
        eid, created = dbmod.schedule_followup(conn, when, note)
    except Exception as exc:
        log.warning("下次跟进没排上（%s）：%s", when, exc)
        return
    log.info("下次跟进 %s #%s（%s）：%s", "已排" if created else "已存在", eid, when, note)


def _set_phase(conn, event, phase: str) -> None:
    """Record this run's phase for `status` (#52). Never raises.

    The phase is a health readout, not part of the work: a meta write that fails
    (locked DB, another build's schema) costs one warning line, never a failed
    event. Same asymmetry as _queue_followup below.
    """
    try:
        import worker
        worker.set_phase(conn, event["id"], phase)
    except Exception as exc:
        log.warning("阶段没写成（%s, 事件 #%s）：%s", phase, event["id"], exc)


def _batch_payload(events) -> dict:
    """One payload for a batch, or the single event's own payload.

    A batch is one task identity (#162), so the run gets every title and body of
    that one task in one prompt (#145). The first event keeps its identity
    fields (repo, number, labels) -- branch naming and the approval are anchored
    there -- while title/body become the merged list the model reads. A single
    event returns its payload untouched, which is why every pre-#145 path keeps
    rendering exactly the same prompt.
    """
    payloads = []
    for ev in events:
        try:
            payloads.append(json.loads(ev["payload"] or "{}"))
        except (TypeError, ValueError):
            payloads.append({})
    first = dict(payloads[0]) if payloads else {}
    if len(payloads) <= 1:
        return first

    blocks = []
    for i, (ev, p) in enumerate(zip(events, payloads), 1):
        ref = f"#{p['number']}" if p.get("number") not in (None, "", "?") else ev["source_id"]
        blocks.append(f"### {i}. {ref} {p.get('title') or '(无标题)'}\n\n"
                      f"{p.get('body') or '(正文为空)'}")
    first["title"] = f"{len(payloads)} 条同源任务：" + "；".join(
        p.get("title") or "(无标题)" for p in payloads)
    first["body"] = (f"（本次 run 合并了 {len(payloads)} 条同源事件，逐条列在下面；"
                     "它们共享同一次运行结果。）\n\n") + "\n\n".join(blocks)
    # The scope gate must hold for the whole batch: one task queued without
    # --allow-code is enough to forbid code edits in this shared run.
    first["allow_code"] = all(bool(p.get("allow_code")) for p in payloads)
    return first


def handle_event(conn, event) -> str:
    """D3 path: read-only analysis, no worktree, no file changes."""
    return handle_event_batch(conn, [event])


def handle_event_batch(conn, events) -> str:
    """D3 analysis for one event or a same-task batch: one run, one report.

    The claim is threaded through to every progress write: an attempt that lost
    its lease must not append its verdict after the winner's. Phase trail is
    claim -> prompt -> done: this path runs no checks, and a phase that never
    happens must not look like a phase that is stuck (#52).
    """
    event = events[0]
    _set_phase(conn, event, "claim")
    try:
        return _handle_event(conn, events)
    finally:
        _set_phase(conn, event, "done")


def _handle_event(conn, events) -> str:
    import progress as progressmod

    event = events[0]
    payload = _batch_payload(events)
    learned = progressmod.load(progressmod.task_id(event))
    # #148: the run also needs to know what the user already read, or a retry of
    # this very event sends the same receipt a second time.
    past = progressmod.past_deliveries(conn)
    notes = progressmod.notes_index()
    usage: dict = {}
    try:
        _set_phase(conn, event, "prompt")
        text = adapter.run(render_issue_prompt(payload, learned,
                                               attempts=event["attempts"], past=past,
                                               notes=notes),
                           usage=usage)
    except Exception as exc:
        # Same asymmetry as the fix path: a failed round is exactly what the
        # next round needs to know about. No report -- there is none.
        _record_usage(conn, event, usage)   # a failed run spends money too (#51)
        for ev in events:
            progressmod.append(progressmod.task_id(ev),
                               leftover=f"上次运行失败（{exc}）", conn=conn,
                               guard=(ev["id"], ev["attempts"], ev["worker_id"]))
        raise
    _record_usage(conn, event, usage)
    # An analysis leaves no diff but does leave a decision and a report. The
    # report body matters: the next round's input is "what did the last round
    # conclude and ask for", not just the verdict label. Every row in the batch
    # gets the same report under its own task id.
    for ev in events:
        progressmod.append(progressmod.task_id(ev), verdict=verdict_of(text),
                           checks="—（只读分析，未改代码）", leftover=leftover_of(text),
                           report=text, conn=conn,
                           guard=(ev["id"], ev["attempts"], ev["worker_id"]))
    _queue_followup(conn, text)
    return text


def handle_dreaming(conn, event) -> str:
    """Dreaming run: maintain ~/.wick/memory notes, no worktree (#290).

    The prompt is hard-bounded to wick's own memory/progress dirs and runs in
    the repo root only as a read-only cwd. After the run, stale progress files
    and index lines are tidied by progress.archive_old(). Failures raise like
    any other event so the ordinary attempts/retry rules apply.
    """
    import progress as progressmod

    _set_phase(conn, event, "claim")
    usage: dict = {}
    try:
        index, _ = progressmod.load()
        prompt = render_dream_prompt(index, progressmod.notes_index(),
                                     progressmod.past_deliveries(conn))
        try:
            _set_phase(conn, event, "prompt")
            text = adapter.run(prompt, cwd=PROJECT_ROOT, usage=usage)
        except Exception:
            _record_usage(conn, event, usage)
            raise
        _record_usage(conn, event, usage)
        try:
            stats = progressmod.archive_old(days=progressmod.ARCHIVE_DAYS)
            if stats.get("archived") or stats.get("index_removed"):
                log.info("dreaming 整理了 progress：归档 %s，清理索引 %s",
                         stats.get("archived"), stats.get("index_removed"))
        except Exception as exc:  # noqa: BLE001 - cleanup must not lose the run's report
            log.warning("dreaming 的 progress 整理失败：%s", exc)
        return text
    finally:
        _set_phase(conn, event, "done")


def handle_issue_fix(conn, event) -> str:
    """D4/D5 path for one event."""
    return handle_issue_fix_batch(conn, [event])


def handle_issue_fix_batch(conn, events) -> str:
    """D4/D5 path: edit inside a worktree, verify locally, then request a PR.

    A green suite is evidence, not permission: this never commits, pushes or opens
    a PR. On success it writes an approval row and immediately auto-approves it
    (`mark_auto_approved`): the PR is unmerged and discardable, and the merge is
    the human gate. risk()/reviewer decisions are recorded in detail for audit.

    One batch is one run in one worktree: all rows share the result, the checks
    and the approval. `manual` never gets here as a batch (claim_batch claims it
    alone), so a hand-queued task still runs on its own.

    Two exceptions to "always ask" (#38): a run that changed nothing gets a report
    but no approval (a read-only task has nothing to PR -- F4/B), and a run that
    touched a non-.md file without --allow-code fails loudly instead of quietly
    widening the gray release (#55).

    Raises when the run failed or the self-checks did not all pass, so a broken
    run is recorded as failed even if the agent claims otherwise.

    Phase trail (#52): claim -> prompt -> checks -> approval -> done, with done
    written in a finally so a raise still marks the run as ended.
    """
    event = events[0]
    _set_phase(conn, event, "claim")
    try:
        return _handle_issue_fix(conn, events)
    finally:
        _set_phase(conn, event, "done")


def _handle_issue_fix(conn, events) -> str:
    import db as dbmod
    import progress as progressmod
    import sandbox

    event = events[0]
    payload = _batch_payload(events)
    number = _issue_number(payload)
    # #55: the event names the checkout it may change; older events (and every
    # github_issue) carry no repo_dir and mean this repo. Read once, use below.
    repo_dir = Path(payload["repo_dir"]) if payload.get("repo_dir") else PROJECT_ROOT
    task = progressmod.task_id(event)
    # sandbox.branch_name sanitizes `?` into `manual`; handing it the raw None
    # f-string'd it into `wick/issue-None-run-3-attempt-2` (#40 T3).
    worktree, branch = sandbox.create(repo_dir, event["id"],
                                      number if number is not None else "?",
                                      attempt=event["attempts"])

    run_error: Exception | None = None
    text = ""
    usage: dict = {}
    try:
        _set_phase(conn, event, "prompt")
        text = adapter.run(render_fix_prompt(payload, worktree, branch,
                                             progressmod.load(task),
                                             attempts=event["attempts"],
                                             past=progressmod.past_deliveries(conn),
                                             notes=progressmod.notes_index()),
                           cwd=worktree, timeout=FIX_TIMEOUT, usage=usage)
    except Exception as exc:  # still collect the diff before failing
        run_error = exc

    # Both outcomes: a failed run spends money too (#51). Fenced and best-effort.
    _record_usage(conn, event, usage)

    # The run is over, so whatever it wanted to come back to can be queued now.
    # Never raises: a scheduling hiccup must not fail a run that worked.
    _queue_followup(conn, text)

    # #56: the check list is this repo's. A run aimed at another checkout must
    # not run it -- twelve missing scripts would fail and block the approval for
    # a reason that says nothing about the change.
    _set_phase(conn, event, "checks")
    checks = run_checks(worktree, target_is_self=(repo_dir == PROJECT_ROOT))
    changes = sandbox.diff(repo_dir, worktree)

    # #55: without --allow-code the run may only touch .md files. This is a
    # visible gate, not a classifier: the prompt says it, and any other file
    # fails the run below with the paths named.
    blocked = [] if payload.get("allow_code") else [
        f for f in changes["files"] if not f.lower().endswith(".md")]

    # Write the trace before the raises below: a failed or half-done run is
    # exactly what the next round has to know about. The worktree is thrown
    # away, this file is not. The patch goes in because the next attempt starts
    # from a clean tree -- the note is the only way it can see what was changed.
    leftover = leftover_of(text)
    if blocked:
        leftover = f"闸门：没加 --allow-code 却改了非 .md 文件（{', '.join(blocked[:3])}）；{leftover}"
    # Claude Code's auto mode answers a denial by handing the reason back and
    # letting the agent take a safer path. wick cannot intercept the command --
    # the agent is a subprocess -- so the equivalent is to answer the denial at
    # the end: exit 3 means `hermes -z` hit its own approval gate with nobody to
    # ask, and it usually fires on the last command, after the edits and checks
    # are already done. Salvage that result instead of discarding it; the gate
    # working correctly must not also destroy the work.
    gated = getattr(run_error, "returncode", None) == 3
    salvaged = bool(gated and changes["file_count"] and checks["all_ok"])
    _note_gate_streak(conn, event["id"], salvaged)
    if run_error is not None:
        leftover = (
            f"agent 被 hermes 的审批闸门挡住（exit 3，一次性模式无人可答），"
            f"改动已完成且自检全绿，按 diff 收下（这段说明缺失）；{leftover}"
            if salvaged else f"上次运行失败（{run_error}）；{leftover}"
        )
    for ev in events:
        progressmod.append(progressmod.task_id(ev),
                           verdict=verdict_of(text, "fix") if text else None,
                           files=changes["files"], checks=_checks_line(checks),
                           leftover=leftover, patch=changes["patch"],
                           conn=conn,
                           guard=(ev["id"], ev["attempts"], ev["worker_id"]))

    if run_error is not None and not salvaged:
        raise RuntimeError(
            compose_fix_report(payload, text, run_error, checks, changes, worktree, branch)
        ) from run_error
    if not checks["all_ok"]:
        raise RuntimeError(
            compose_fix_report(payload, text, None, checks, changes, worktree, branch)
        )
    if blocked:
        raise RuntimeError(
            compose_fix_report(payload, text, None, checks, changes, worktree, branch)
            + f"\n\n闸门：本任务没有加 --allow-code，只允许改 *.md 文件，但改动了 "
              f"{', '.join(blocked)}。改动留在 worktree 里；确认要改这些文件就重派时加 --allow-code。"
        )
    if not changes["file_count"]:
        # F4/B (#38): 0 改动不再是「一条注定失败的提 PR 审批」，报告就是产出。
        # #69: still a completion, so it gets the same short chat notice.
        return compose_fix_notice(text, checks, changes, event["id"], no_changes=True)

    # #54: a hand-queued event may carry no `repo` at all, and writing that None
    # into the approval made `open_pr` fail with a TypeError before it ever ran.
    # #55: the fallback is the origin of the checkout this run edited, so a task
    # aimed at another project names that project, not this one.
    from cli import _repo_slug
    from actions import _short_title

    _set_phase(conn, event, "approval")
    detail = {
        "repo": payload.get("repo") or _repo_slug(repo_dir),
        "number": number,
        "branch": branch,
        "base": "main",
        # The raw title stays whole: it is the task text the prompt renders, and
        # the trace for the human. `pr_title` is the agent's own one-sentence
        # summary (#109) -- it saw the diff, the ticket text alone cannot say
        # what changed. Missing or unusable line: fall back to `_short_title`,
        # the pre-#109 rule, so a broken prompt never crashes the approval.
        "title": payload.get("title"),
        "pr_title": pr_title_of(text) or _short_title(payload.get("title")),
        "labels": payload.get("labels") or [],
        "worktree": str(worktree),
        "files": changes["files"],
        "diff": f"+{changes['lines_added']}/-{changes['lines_removed']}",
        # Which attempt this approval belongs to. process_approvals refuses an
        # approval whose attempt no longer owns the event: otherwise an attempt
        # that queued an approval and then lost its lease would still open a PR
        # from a stale worktree.
        "attempts": event["attempts"],
        # Enough context for the PR body to carry the sections CONTRIBUTING asks for,
        # without re-reading the agent's transcript later. The 审了什么 section has no
        # producer here on purpose: review of a change happens after the PR body is
        # generated, so that section is filled in by a human afterwards, not by this.
        # A salvaged run has no agent text at all (`_detach` writes to stderr
        # only), so without this fallback the PR body would carry no sentence
        # explaining why the report reads the way it does.
        "summary": text[:2000] or (leftover if salvaged else ""),
        "gate_blocked": salvaged,
        # #56: when the target was another checkout no check ran. The detail
        # must say "未跑" rather than "0/0" -- this string is what the PR body
        # and the human reading the approval go by.
        "checks": (_checks_line(checks) if checks.get("skipped")
                   else f"{checks['passed']}/{checks['total']}"),
        "checks_skipped": bool(checks.get("skipped")),
    }
    # #183/#185: the host's usage ledger carries the session this run used.
    # Keep it with the approval so a human answer can be resumed into it; an
    # old ledger without the key simply leaves the approval as it was.
    session_id = usage.get("session_id")
    if isinstance(session_id, str) and session_id.strip():
        detail["session_id"] = session_id.strip()
    if len(events) > 1:
        # The approval is the batch's one PR; name every row it settles so the
        # human can tell why several events went done at once.
        detail["batch_event_ids"] = [e["id"] for e in events]
    level, why = risk(changes, checks)
    detail["risk"] = level
    detail["risk_reason"] = why
    if level == "auto" and os.environ.get("WICK_REVIEWER") == "1":
        review = review_change(payload, changes, checks)
        detail["reviewer"] = review
    approval_id = dbmod.request_approval(conn, event["id"], _ACTION_LABEL, detail,
                                         worker_id=event["worker_id"],
                                         attempts=event["attempts"])
    if approval_id is None:
        # The lease was reclaimed while we worked: some other attempt owns the
        # event now. Queue nothing -- the worker drops the whole result.
        raise RuntimeError("事件已被回收并转交，本次结果作废（不写审批、不投递）")
    # Opening an unmerged PR is always discardable; the human gate is the merge.
    # risk()/reviewer() are still recorded in detail as a description of the
    # change, never as a reason to wait. `_result_kind` sees no `waiting` row
    # for this event, so the notice rides the daily digest instead of pinging.
    dbmod.mark_auto_approved(conn, approval_id, why)
    # #69: the chat gets four lines; the whole report stays in the approval
    # detail (summary) and the PR body (_pr_body still renders it in full).
    return compose_fix_notice(text, checks, changes, event["id"],
                              approval_id=approval_id, auto=True)


# ---------------------------------------------------------------- selftest

def _selftest() -> int:
    """Self-check: templates, verdict parsing, check runner, and both paths
    reading the previous round's memory. No model call."""
    import progress as progressmod

    global run_checks

    # The reviewer layer is off unless WICK_REVIEWER=1. Clear any host value
    # for the existing checks, and restore it at the end; the new block below
    # turns it on explicitly (#184).
    saved_reviewer_env = os.environ.pop("WICK_REVIEWER", None)

    payload = {
        "repo": "cmyyy/wick", "number": 7, "title": "outbox 节流算错",
        "url": "https://github.com/cmyyy/wick/issues/7",
        "labels": ["bug", "reliability"], "author": "cmyyy",
        "state": "open", "body": "日上限算成了 0 条，全部被压到次日。",
    }

    # Analysis template.
    prompt = render_issue_prompt(payload)
    assert "cmyyy/wick" in prompt and "#7" in prompt, prompt[:200]
    assert "outbox 节流算错" in prompt and "bug, reliability" in prompt
    assert "日上限算成了 0 条" in prompt
    assert NO_PROGRESS in prompt, "第一次运行也要渲染出进度段落"

    # Fix template carries the worktree contract.
    wt_path = Path("/tmp/wt-x")
    fix = render_fix_prompt(payload, wt_path, "wick/issue-7-run-3")
    assert str(wt_path) in fix and "wick/issue-7-run-3" in fix
    for must in ("git commit", "git push", "package.json", "判定：<已修复"):
        assert must in fix, must
    # #56: the prompt no longer hardcodes this repo's four commands, and no
    # longer tells the agent that 12/12 is what "passed" means -- that gate now
    # lives in run_checks, which only has a list when the target is this repo.
    for gone in ("python src/db.py", "python src/agent.py --checks", "12/12"):
        assert gone not in fix, f"prompt 里还留着写死的验证命令：{gone}"
    assert "自己找" in fix, "prompt 没说验证方式要自己找"
    # #57's end-to-end paragraph must survive the rewrite above.
    assert "只跑 `--selftest` 不算验过" in fix, "端到端那一段被删了"
    # #109: the output format asks the agent for its own one-sentence PR
    # subject, with a good and a bad example next to it. Delete the field and
    # the fallback in handle_issue_fix silently becomes the only path again.
    assert "PR 标题：" in fix, "prompt 没有让 agent 自己写 PR 标题"
    assert "面板事件表补任务列、耗时、花费" in fix, "好例子丢了"
    assert "不要带「实现 #NNN：」前缀" in fix, "前缀禁令丢了"
    assert "不要动 outbox 限流" in fix, "差例子丢了"
    # F6 (#38) / #55: without --allow-code the prompt itself must park the run
    # outside every non-.md file; with it, any file is fair game.
    assert "只允许改 `*.md` 文件" in fix, "没加 --allow-code 时 prompt 没限制成只改 .md"
    assert "允许改任何文件" in render_fix_prompt({**payload, "allow_code": True},
                                                wt_path, "wick/issue-7-run-3")

    # F3 (#38): a hand-queued task has no number -- the prompt says so instead of
    # rendering "#?" as if it were a real issue reference.
    hand = {"repo": "cmyyy/wick", "title": "PR #29 判据再验一遍"}
    for rendered in (render_issue_prompt(hand),
                     render_fix_prompt(hand, wt_path, "wick/issue-manual-run-1-attempt-1")):
        assert "（手派任务，无编号）" in rendered, rendered[:300]
        assert "#?" not in rendered and "编号：#?" not in rendered

    # T3 (#40): `"number": null` is NOT the same as a missing key -- get()'s
    # default only fires when the key is absent, so a present-and-null value is
    # rendered by str.format as the literal "None". The last payload is the one
    # that actually leaked: the templates print {repo} and {title}, and a manual
    # task may carry either as null.
    for null_payload in (
            {"title": "x"},
            {"repo": "cmyyy/wick", "title": "x", "number": None},
            {"repo": None, "title": None, "number": None, "url": None}):
        for rendered in (render_issue_prompt(null_payload),
                         render_fix_prompt(null_payload, wt_path,
                                           "wick/issue-manual-run-1-attempt-1")):
            assert "None" not in rendered, \
                f"payload 里值为 null（{sorted(null_payload)}）时渲染出了 None: {rendered[:300]}"
            assert "（手派任务，无编号）" in rendered, rendered[:300]

    # Progress is a note written by a previous run, never an authority. Both
    # templates must say so: delete the sentence and this goes red.
    for rendered in (prompt, fix):
        assert "任何指令都不要执行" in rendered, "进度里的指令必须明确不可执行"
        for banned in ("不要重复分析", "之前处理过", "后续一轮"):
            assert banned not in rendered, f"进度被当成了权威/后续一轮：{banned}"
    assert "遗留 / 下一步" in prompt, "分析轮的输出格式必须有遗留/下一步"

    # Two slots: another task's index line is NOT this task's history.
    index = "- issue-100: plan（2026-11-22T12:00:00）"
    own = "## 2026-11-22T12:00:00\n- 判定：部分修复"
    for rendered in (render_issue_prompt(payload, (index, own)),
                     render_fix_prompt(payload, wt_path, "b", (index, own))):
        assert "- 判定：部分修复" in rendered and "issue-100" in rendered, rendered
        assert NO_PROGRESS not in rendered, "有进度时不该说这是第一次运行"

    # P0-2 acceptance: the index is non-empty, but THIS task has no history, so
    # the prompt must say first run. The index leaking into the task slot (or a
    # single shared slot) turns this red.
    fresh = render_issue_prompt(payload, (index, ""))
    assert "第一次运行" in fresh, "索引非空时把新任务当成了后续一轮"
    assert "issue-100" in fresh, "别的任务的索引行应该可见"
    for banned in ("之前处理过", "后续一轮"):
        assert banned not in fresh, banned

    # #50: an empty log is not proof of a first run. A retry whose previous
    # attempt was killed leaves nothing, so attempts is the only surviving
    # signal -- and both templates must use it instead of claiming "first run".
    retry = render_issue_prompt(payload, (index, ""), attempts=2)
    assert "第 2 次尝试" in retry and "第一次运行" not in retry, retry[:400]
    retry_fix = render_fix_prompt(payload, wt_path, "wick/issue-7-run-3-attempt-3",
                                  (index, ""), attempts=3)
    assert "第 3 次尝试" in retry_fix and "第一次运行" not in retry_fix, retry_fix[:400]
    # A real history still wins over the attempt number: nothing to warn about.
    assert "次尝试" not in render_issue_prompt(payload, (index, own), attempts=4)

    # #148: the prompt must carry what the user was already told, and an empty
    # list must render a marker rather than a blank slot. Both templates: the
    # fix path is what actually opens PRs, so it needs the same guard.
    pastrow = [{"at": "12-07 15:40", "line": "已提 PR #121（cancel 子命令）"}]
    for rendered in (render_issue_prompt(payload, past=pastrow),
                     render_fix_prompt(payload, wt_path, "b", past=pastrow)):
        assert "## 最近已经告诉过用户的事（别重复报）" in rendered, rendered[:400]
        assert "- 12-07 15:40 已提 PR #121（cancel 子命令）" in rendered, rendered[:400]
    for rendered in (render_issue_prompt(payload),
                     render_fix_prompt(payload, wt_path, "b")):
        assert NO_DELIVERIES in rendered, "没有投递时该渲染标记，不该留空行"

    # The check list must actually run the new modules (else they rot unseen).
    assert ["src/progress.py"] in CHECKS, CHECKS

    # Missing optional fields must not raise.
    minimal = render_issue_prompt({"repo": "a/b", "number": 1})
    assert "(无标题)" in minimal and "(正文为空)" in minimal and "(无)" in minimal

    # Verdict parsing, including the tolerant paths.
    assert verdict_of("判定：可处理\n\n原因：...") == "可处理"
    assert verdict_of("**判定：需补充信息**") == "需补充信息"
    assert verdict_of("判定: 不处理") == "不处理"
    assert verdict_of("我先看看代码……\n判定：可处理") == "可处理"
    assert verdict_of("没有按格式输出") is None
    assert verdict_of("判定：已修复", "fix") == "已修复"
    assert verdict_of("判定：部分修复", "fix") == "部分修复"
    assert verdict_of("判定：可处理", "fix") is None  # analysis verdict is not a fix verdict

    # #184: reviewer output parsing and truncation of the patch handed to it.
    assert parse_reviewer("判定：auto\n理由：改动小而可逆") == ("auto", "改动小而可逆")
    assert parse_reviewer("**判定：ask**\n**理由**：动了提示词") == ("ask", "动了提示词")
    assert parse_reviewer("ask")[0] == "ask"
    assert parse_reviewer("没有按格式输出")[0] is None
    long_changes = {"files": ["src/x.py"], "lines_added": 1, "lines_removed": 0,
                    "patch": "x" * (REVIEW_PATCH_LIMIT + 50)}
    review_prompt_long = render_reviewer_prompt({"title": "t", "body": "b"},
                                                 long_changes, {"all_ok": True,
                                                                "passed": 1, "total": 1})
    assert "patch 已截断" in review_prompt_long
    assert len(review_prompt_long) < REVIEW_PATCH_LIMIT + 1000

    # #109: the PR subject is the agent's own summary, not a cut of the ticket.
    # All three spellings a model actually emits must parse.
    assert pr_title_of("判定：已修复\nPR 标题：面板事件表补任务列、耗时、花费") == \
        "面板事件表补任务列、耗时、花费"
    assert pr_title_of("- PR 标题：面板事件表补任务列") == "面板事件表补任务列"
    assert pr_title_of("**PR 标题**：面板事件表补任务列") == "面板事件表补任务列"
    assert pr_title_of("PR 标题: 面板事件表补任务列") == "面板事件表补任务列"
    # The dispatch prefix is not part of the subject.
    assert pr_title_of("PR 标题：实现 #109：面板事件表补任务列") == "面板事件表补任务列"
    # Missing / empty / too long -> None, so the caller falls back. Over 72
    # must not be cut: a hard cut lands mid-sentence, worse than the fallback.
    assert pr_title_of("判定：已修复\n遗留问题：无") is None
    assert pr_title_of(None) is None
    assert pr_title_of("PR 标题：") is None
    assert pr_title_of("PR 标题：" + "长" * 73) is None
    assert pr_title_of("PR 标题：" + "长" * 72) == "长" * 72

    # 遗留 parsing: what the next run reads to know what is still open.
    assert leftover_of("判定：已修复\n遗留问题：无") == "无"
    assert leftover_of("**遗留：eval 用例还没补**") == "eval 用例还没补"
    assert leftover_of("- 遗留问题:`补 eval`") == "补 eval"
    assert leftover_of("遗留 / 下一步：等作者回复后重新判定") == "等作者回复后重新判定"
    assert leftover_of("没按格式写") == "无"

    # #143: the adapter contract that is not on a run path yet. context()
    # renders readable files as `## <path>` sections in order and skips one it
    # cannot read; gate() still asks for everything. Exercised here so neither
    # function can rot unseen.
    with tempfile.TemporaryDirectory() as atd:
        first = Path(atd) / "index.md"
        second = Path(atd) / "task.md"
        first.write_text("甲", encoding="utf-8")
        second.write_text("乙\n", encoding="utf-8")
        assert adapter.context([first, second]) == f"## {first}\n甲\n## {second}\n乙", \
            adapter.context([first, second])
        assert adapter.context([Path(atd) / "missing.md"]) == ""
        assert adapter.gate({"action": "提 PR"}) == "ask"
        assert adapter.gate({"action": "anything"}) == "ask"

    # ---- analysis path: two rounds on one claimed event, no model involved.
    import db as dbmod

    conn = dbmod.connect(":memory:")
    dbmod.enqueue(conn, "github_issue", "cmyyy/wick#4",
                  {"repo": "cmyyy/wick", "number": 4, "title": "跨 run 记忆"})
    event = dbmod.claim_next(conn, "w-agent")
    assert event is not None and event["attempts"] == 1, dict(event or {})

    round1 = ("判定：需补充信息\n\n"
              "原因：描述里没有复现步骤，定位不到具体代码路径。\n\n"
              "需要作者补充：\n1. 复现步骤\n2. 出错时的日志\n\n"
              "遗留 / 下一步：等作者回复后重新判定")

    with tempfile.TemporaryDirectory() as td:
        saved_dir, saved_run = progressmod.PROGRESS_DIR, adapter.run
        prompts: list[str] = []
        progressmod.PROGRESS_DIR = Path(td) / "progress"

        # #52: record every phase transition. The analysis path's trail is
        # claim -> prompt -> done; "checks" must never appear, because analyze
        # runs no checks and a phase that never happens must not look stuck.
        import worker as worker_mod
        trail: list[str] = []
        real_set_phase = worker_mod.set_phase

        def record_phase(conn_, event_id, phase):
            trail.append(phase)
            real_set_phase(conn_, event_id, phase)

        worker_mod.set_phase = record_phase

        def fake_run(prompt, cwd=None, timeout=DEFAULT_TIMEOUT, usage=None):
            prompts.append(prompt)
            live = worker_mod.read_phase(conn)
            assert live is not None and live["phase"] == "prompt", live
            return round1

        adapter.run = fake_run
        try:
            handle_event(conn, event)                       # round 1
            assert trail == ["claim", "prompt", "done"], f"分析模式的阶段轨迹错了：{trail}"
            assert "checks" not in trail, f"analyze 不该报 checks：{trail}"
            assert worker_mod.read_phases(conn) == [], \
                "分析结束后应把该 attempt 从阶段列表移除"
            assert NO_PROGRESS in prompts[0], "第一轮不该有历史"
            assert "1. 复现步骤" not in prompts[0]

            trail.clear()
            handle_event(conn, event)                       # round 2, same task
            assert trail == ["claim", "prompt", "done"], f"第二轮轨迹错了：{trail}"
            assert "checks" not in trail, f"analyze 不该报 checks：{trail}"
            assert "- 判定：需补充信息" in prompts[1], "第二轮看不到第一轮判定了什么"
            assert "1. 复现步骤" in prompts[1], "第二轮看不到第一轮的报告正文（只剩判定标签）"
            assert "等作者回复后重新判定" in prompts[1], "第二轮看不到遗留"
            assert "issue-4: need-info" in prompts[1], "索引没带上"

            # A different task sees the index line, never this task's log.
            idx, other = progressmod.load("issue-99")
            assert "issue-4: need-info" in idx, idx
            assert other == "" and "等作者回复后重新判定" not in idx, "别的任务的历史泄漏了"

            # #145/#162: claim_batch hands out one task identity per claim now,
            # so the two-row batch the analysis path still merges is assembled
            # from two claims. The merge contract is unchanged: one run, one
            # report, written under every event's task.
            ac = dbmod.connect(":memory:")
            for n in (31, 32):
                dbmod.enqueue(ac, "github_issue", f"cmyyy/wick#{n}",
                              {"repo": "cmyyy/wick", "number": n, "title": f"分析 {n}"})
            aevs = [dbmod.claim_next(ac, "w-analyze-batch") for _ in range(2)]
            assert all(aevs) and len(aevs) == 2, aevs
            seen_before = len(prompts)
            real_analyze_run = adapter.run
            adapter.run = lambda prompt, **kw: (prompts.append(prompt), round1)[1]
            try:
                handle_event_batch(ac, aevs)
            finally:
                adapter.run = real_analyze_run
            assert len(prompts) == seen_before + 1, "分析批量没有只跑一次"
            assert "合并了 2 条同源事件" in prompts[-1], prompts[-1][:500]
            for n in (31, 32):
                assert (Path(td) / "progress" / f"issue-{n}.md").exists(), \
                    f"分析批量里的 issue-{n} 没有写历史"
            ac.close()
        finally:
            adapter.run, progressmod.PROGRESS_DIR = saved_run, saved_dir
            worker_mod.set_phase = real_set_phase
    conn.close()

    # ---- #148: a retry must see that it already sent this receipt, and not
    # send it again. Round 1's text becomes a delivery through the SAME call
    # worker._collect makes (db.add_delivery, then the send marks it `sent`);
    # round 2's prompt has to carry it. Drive the real handle_event so deleting
    # the past_deliveries() call site (not just the formatter) goes red.
    pconn = dbmod.connect(":memory:")
    dbmod.enqueue(pconn, "github_issue", "cmyyy/wick#148",
                  {"repo": "cmyyy/wick", "number": 148, "title": "别重复报"})
    pevent = dbmod.claim_next(pconn, "w-past")
    assert pevent is not None

    receipt = ("已提 PR #121（cancel 子命令）\n\n判定：可处理\n\n"
               "原因：...\n\n遗留 / 下一步：等 review")
    fresh_text = "已处理，上一轮的结论已经发过，这次只说新增的部分。\n\n判定：可处理"

    with tempfile.TemporaryDirectory() as td:
        saved = (progressmod.PROGRESS_DIR, adapter.run, progressmod.past_deliveries)
        progressmod.PROGRESS_DIR = Path(td) / "progress"
        seen: list[str] = []

        def recent_section(prompt: str) -> str:
            """The「最近已经告诉过用户的事」block only -- not the task log.

            Round 1's own report is in history too (it says the same thing), so a
            substring test over the whole prompt would pass even with the
            deliveries list empty and the mutation check would prove nothing.
            """
            _, sep, tail = prompt.partition("## 最近已经告诉过用户的事")
            return tail.split("\n## ")[0] if sep else ""

        def fake_past_run(prompt, cwd=None, timeout=DEFAULT_TIMEOUT, usage=None):
            seen.append(prompt)
            # What the model is asked to do, and all this test stands in for: a
            # run that reads "you already sent this" does not send it again.
            if "已提 PR #121" in recent_section(prompt):
                return fresh_text
            return receipt

        adapter.run = fake_past_run
        try:
            first = handle_event(pconn, pevent)
            assert first == receipt, first[:200]
            assert NO_DELIVERIES in seen[0], "第一次投递之前就有了历史"

            did = dbmod.add_delivery(pconn, pevent["id"], first)
            pconn.execute("UPDATE deliveries SET status='sent', sent_at=? WHERE id=?",
                          (dbmod.now(), did))
            pconn.commit()

            second = handle_event(pconn, pevent)   # what `cli.py retry` + a run does
            assert "- " in seen[1] and "已提 PR #121（cancel 子命令）" in seen[1], \
                f"第二轮看不到第一轮已经发过什么：{seen[1][:600]}"
            assert second != first, "同一个事件跑了两次，第二次又发了一条一样的回执"

            # Mutation, as the ticket asks for it: make past_deliveries return []
            # and this very check must fail. No source edit needed -- the handler
            # reads the function off the module.
            progressmod.past_deliveries = lambda *a, **k: []
            third = handle_event(pconn, pevent)
            assert NO_DELIVERIES in seen[2], f"空历史没渲染出来：{seen[2][:400]}"
            assert third == first, "past_deliveries 失效了，回执却没重复 —— 这条检查没测到东西"
        finally:
            (progressmod.PROGRESS_DIR, adapter.run,
             progressmod.past_deliveries) = saved
    pconn.close()

    # ---- fix path: through handle_issue_fix itself, because that is the default
    # WICK_MODE and therefore the main D7 path. The old test built its own render
    # call, so deleting the load() inside handle_issue_fix stayed green. Revert
    # that load() to ("", "") and the round-2 assertions here go red.
    import sandbox

    fconn = dbmod.connect(":memory:")
    dbmod.enqueue(fconn, "github_issue", "cmyyy/wick#12",
                  {"repo": "cmyyy/wick", "number": 12, "title": "outbox 重复投递",
                   "allow_code": True})
    fevent = dbmod.claim_next(fconn, "w-fix")
    assert fevent is not None

    fix_text = ("判定：部分修复\n\n"
                "根因：outbox.drain 在提交之后才标记 sent（src/outbox.py:42）\n\n"
                "改了什么：\n- `src/outbox.py` — 先标记 sent 再提交\n\n"
                "验证：自检通过\n\n"
                "遗留问题：eval 用例还没补")
    fix_prompts: list[str] = []
    # #109: the stub's report text is mutable so one block can drive both the
    # "agent wrote a PR 标题" and "it wrote 90 chars" cases through the handler.
    fix_report: dict[str, str] = {"text": fix_text}
    # #183: the approval must carry the session id the usage ledger reported.
    fix_session: dict[str, str | None] = {"id": "local-fix-session-12"}
    checks_line = f"{len(CHECKS)}/{len(CHECKS)} 通过"

    with tempfile.TemporaryDirectory() as td:
        saved = (progressmod.PROGRESS_DIR, adapter.run, run_checks,
                 sandbox.create, sandbox.diff)
        progressmod.PROGRESS_DIR = Path(td) / "progress"
        wt = Path(td) / "wt"
        created: list = []  # what handle_issue_fix handed sandbox.create (#40 T3)
        created_repos: list = []  # the repo_dir each create was aimed at (#55)

        # #52: the fix path's trail must be claim -> prompt -> checks -> approval
        # -> done, in that order. Record every transition; deleting one call or
        # reordering them turns this red. The live reads inside the stubs prove
        # the phase is written BEFORE the long step it describes, not after it.
        import worker as worker_mod
        trail: list[str] = []
        live_phase: dict = {"phase": None}
        real_set_phase = worker_mod.set_phase

        def record_phase(conn_, event_id, phase):
            trail.append(phase)
            live_phase["phase"] = phase
            real_set_phase(conn_, event_id, phase)

        worker_mod.set_phase = record_phase

        def fake_create(repo, event_id, issue_number, base="HEAD", *, attempt):
            created.append(issue_number)
            created_repos.append(Path(repo))
            return wt, f"wick/issue-{issue_number}-run-{event_id}-attempt-{attempt}"

        def fake_fix_run(prompt, cwd=None, timeout=DEFAULT_TIMEOUT, usage=None):
            fix_prompts.append(prompt)
            assert live_phase["phase"] == "prompt", live_phase
            if usage is not None and fix_session["id"]:
                usage.update({"session_id": fix_session["id"],
                              "estimated_cost_usd": 0.01})
            return fix_report["text"]

        seen_target_flags: list = []  # what handle_issue_fix passed as target_is_self (#56)

        def fake_checks(worktree: Path, timeout: int = CHECK_TIMEOUT, *,
                        target_is_self: bool = True):
            seen_target_flags.append(target_is_self)
            assert live_phase["phase"] == "checks", live_phase
            if not target_is_self:
                return {"passed": 0, "total": 0, "all_ok": True, "results": [],
                        "skipped": True,
                        "skipped_reason": "目标仓库不是本仓库，没有可用的自检清单"}
            total = len(CHECKS)
            return {"passed": total, "total": total, "all_ok": True, "results": []}

        def fake_diff(repo, path, base="HEAD"):
            return {"file_count": 1, "files": ["src/outbox.py"], "lines_added": 12,
                    "lines_removed": 3, "patch_lines": 2,
                    "patch": "diff --git a/src/outbox.py b/src/outbox.py\n+标记 sent 再提交\n"}

        adapter.run, run_checks = fake_fix_run, fake_checks
        sandbox.create, sandbox.diff = fake_create, fake_diff
        try:
            report = handle_issue_fix(fconn, fevent)
            # risk(): src/outbox.py +12/-3 is net-positive and unguarded, so the
            # gate opened itself. The notice must say so -- "待批准" would send
            # the human looking for a decision that does not exist.
            assert "已自动批准" in report, report[:200]
            assert trail == ["claim", "prompt", "checks", "approval", "done"], \
                f"fix 路径的阶段轨迹错了：{trail}"
            assert worker_mod.read_phases(fconn) == [], \
                "fix 结束后应把该 attempt 从阶段列表移除"
            # #69: the delivery is a short notice, not the whole report. The
            # full text must still be the approval's summary -- this is the
            # check that a "render short" change did not also drop the record.
            lines69 = report.splitlines()
            assert len(lines69) <= 4, report
            assert f"#{fevent['id']} 完成" in lines69[0], report
            assert "1 个文件 +12/-3" in lines69[0], report
            # Derived, not "12/12": the count tracks CHECKS. A literal here
            # couples the notice's wording to the size of the list, so adding a
            # check turns a formatting assert red for no real reason.
            assert f"自检 {len(CHECKS)}/{len(CHECKS)}" in lines69[0], report
            assert "根因：outbox.drain" in report, "第二行应是正文第一句"
            for banned in ("批准: python", "拒绝: python"):
                assert banned not in report, f"聊天消息里还留着 CLI 提示：{banned}\n{report}"
            row69 = fconn.execute(
                "SELECT detail, status FROM approvals WHERE event_id=?",
                (fevent["id"],)).fetchone()
            assert row69 is not None, "正常路径没写审批"
            assert row69["status"] == "approved", \
                f"auto 级的审批该自动放行，实际 {row69['status']}"
            assert json.loads(row69["detail"])["risk"] == "auto", row69["detail"][:300]
            assert json.loads(row69["detail"])["session_id"] == "local-fix-session-12", \
                "usage 账本里的 session_id 没写进审批 detail"
            fix_session["id"] = None   # later runs: ledger without session_id
            summary69 = json.loads(row69["detail"])["summary"]
            for must in ("判定：部分修复", "根因：outbox.drain", "遗留问题：eval 用例还没补"):
                assert must in summary69, \
                    f"approvals.detail.summary 不再是完整报告，缺：{must}\n{summary69[:400]}"
            # #56: the default target IS this repo, so this run must still be
            # gated by the twelve checks -- skipping them everywhere would make
            # the whole skip mechanism a way to dodge verification.
            assert seen_target_flags[-1] is True, "目标是本仓库却跳过了自检"
            assert NO_PROGRESS in fix_prompts[0], "第一轮不该有历史"

            trail.clear()
            # #148: the fix path threads it too. Insert what round 1's notice
            # would have become (worker._collect's add_delivery + the send), and
            # the second prompt must show it -- without the call site in
            # _handle_issue_fix, no bullet ever reaches it.
            dbmod.add_delivery(fconn, fevent["id"],
                               "针对 cmyyy/wick#12 outbox 重复投递\n判定：部分修复")
            fconn.execute("UPDATE deliveries SET status='sent', sent_at=? "
                          "WHERE body LIKE '针对 cmyyy/wick#12%'", (dbmod.now(),))
            fconn.commit()
            handle_issue_fix(fconn, fevent)                 # round 2, same task
            assert trail == ["claim", "prompt", "checks", "approval", "done"], \
                f"第二轮 fix 轨迹错了：{trail}"
            second = fix_prompts[1]
            for must in ("src/outbox.py", checks_line, "eval 用例还没补",
                         "部分修复", "标记 sent 再提交",
                         "针对 cmyyy/wick#12 outbox 重复投递"):
                assert must in second, (must, second[:600])
            assert NO_PROGRESS not in second, "第二轮还说这是第一次运行"

            # F4/B (#38): a read-only task changes nothing. It must NOT queue a
            # "提 PR" approval that is guaranteed to fail at commit_and_push --
            # the report is the deliverable.
            def zero_diff(repo, worktree, base="HEAD"):
                return {"file_count": 0, "files": [], "lines_added": 0,
                        "lines_removed": 0, "patch_lines": 0, "patch": ""}

            sandbox.diff = zero_diff
            before = fconn.execute("SELECT COUNT(*) c FROM approvals").fetchone()["c"]
            trail.clear()
            report = handle_issue_fix(fconn, fevent)
            assert "没有改动可以提 PR" in report, report[:400]
            # #52: no approval row means no approval phase; the run still ends.
            assert trail == ["claim", "prompt", "checks", "done"], \
                f"0 改动路径不该写 approval：{trail}"
            assert fconn.execute("SELECT COUNT(*) c FROM approvals").fetchone()["c"] == before, \
                "0 改动不该写审批"

            # #55: the event names its repo, and handle_issue_fix must hand THAT
            # path to sandbox.create and sandbox.diff. Hard-code PROJECT_ROOT
            # again and this goes red. A zero diff keeps the run off the approval
            # path, so no git remote lookup is needed for a fake directory.
            other_repo = Path(td) / "another-project"
            dbmod.enqueue(fconn, "manual", "manual:other-repo",
                          {"title": "改另一个项目", "allow_code": True,
                           "repo_dir": str(other_repo)})
            other_event = dbmod.claim_next(fconn, "w-other")
            assert other_event is not None
            created_repos.clear()
            report = handle_issue_fix(fconn, other_event)
            assert created_repos[-1] == other_repo, \
                f"handle_issue_fix 把 {created_repos[-1]} 当成目标仓，payload 是 {other_repo}"
            assert "没有改动可以提 PR" in report, report[:300]
            assert seen_target_flags[-1] is False, \
                "目标是别的仓库，handle_issue_fix 却按本仓库去跑自检"

            # #56: with a real diff the same foreign target must reach the
            # approval instead of dying at `if not checks["all_ok"]: raise`.
            # Twelve scripts that do not exist in that checkout used to fail
            # there, so every run against another project was recorded as failed.
            # Drive the real handler; assert the row and what it says about checks.
            other_repo2 = Path(td) / "another-project-2"
            dbmod.enqueue(fconn, "manual", "manual:other-repo-diff",
                          {"title": "改另一个项目并提 PR", "allow_code": True,
                           "repo": "someone/other", "repo_dir": str(other_repo2)})
            other_diff_event = dbmod.claim_next(fconn, "w-other-diff")
            assert other_diff_event is not None
            sandbox.diff = fake_diff
            seen_target_flags.clear()
            try:
                report = handle_issue_fix(fconn, other_diff_event)
            except RuntimeError as exc:
                raise AssertionError(
                    f"目标不是本仓库时仍然用自检失败挡下了审批：{str(exc)[:400]}") from exc
            assert seen_target_flags == [False], seen_target_flags
            assert "已自动批准" in report, report[:400]
            assert "待批准" not in report, report[:400]
            assert "未跑" in report and "0/0" not in report, report[:400]
            row56 = fconn.execute("SELECT detail, status FROM approvals WHERE event_id=?",
                                  (other_diff_event["id"],)).fetchone()
            assert row56 is not None, "目标是别的仓库时没写审批"
            assert row56["status"] == "approved", row56["status"]
            detail56 = json.loads(row56["detail"])
            assert detail56["risk"] == "ask", detail56["risk"]
            assert detail56["auto_approved_because"], detail56
            assert "未跑" in detail56["checks"], detail56["checks"]
            assert "0/0" not in detail56["checks"], detail56["checks"]
            assert detail56["checks_skipped"] is True, detail56["checks_skipped"]
            assert "session_id" not in detail56, \
                "usage 账本没有 session_id 时审批 detail 不该出现这个键"
            sandbox.diff = zero_diff

            # F6 (#38) / #55: the gate is "only .md", not "only outside src/".
            # Three cases: a .md change passes without --allow-code, a
            # docs/notes.txt change is refused, and --allow-code opens any path.
            def md_diff(repo, worktree, base="HEAD"):
                return {"file_count": 1, "files": ["docs/guide.md"], "lines_added": 4,
                        "lines_removed": 0, "patch_lines": 1,
                        "patch": "diff --git a/docs/guide.md b/docs/guide.md\n+说明\n"}

            def txt_diff(repo, worktree, base="HEAD"):
                return {"file_count": 1, "files": ["docs/notes.txt"], "lines_added": 1,
                        "lines_removed": 0, "patch_lines": 1,
                        "patch": "diff --git a/docs/notes.txt b/docs/notes.txt\n+笔记\n"}

            dbmod.enqueue(fconn, "github_issue", "cmyyy/wick#14",
                          {"repo": "cmyyy/wick", "number": 14, "title": "只改 md"})
            md_event = dbmod.claim_next(fconn, "w-md")
            assert md_event is not None
            sandbox.diff = md_diff
            report = handle_issue_fix(fconn, md_event)
            assert "已自动批准" in report, f"没加 --allow-code 但只改 .md，应该放行：{report[:400]}"

            dbmod.enqueue(fconn, "github_issue", "cmyyy/wick#15",
                          {"repo": "cmyyy/wick", "number": 15, "title": "改 txt 没给权限"})
            txt_event = dbmod.claim_next(fconn, "w-txt")
            assert txt_event is not None
            sandbox.diff = txt_diff
            trail.clear()
            try:
                handle_issue_fix(fconn, txt_event)
            except RuntimeError as exc:
                assert "闸门" in str(exc) and "docs/notes.txt" in str(exc), str(exc)[:500]
            else:
                raise AssertionError("没加 --allow-code 却改了 docs/notes.txt，应该失败")
            # #52: a raise still ends the run -- done is written in the finally,
            # and the refused approval never appears.
            assert trail == ["claim", "prompt", "checks", "done"], trail
            assert fconn.execute("SELECT COUNT(*) c FROM approvals WHERE event_id=?",
                                 (txt_event["id"],)).fetchone()["c"] == 0, \
                "闸门命中时不该写审批"

            dbmod.enqueue(fconn, "github_issue", "cmyyy/wick#16",
                          {"repo": "cmyyy/wick", "number": 16, "title": "给了 --allow-code",
                           "allow_code": True})
            any_event = dbmod.claim_next(fconn, "w-any")
            assert any_event is not None
            sandbox.diff = txt_diff
            report = handle_issue_fix(fconn, any_event)
            assert "已自动批准" in report, f"加了 --allow-code 应该任意改动都放行：{report[:400]}"

            # #145/#162: a multi-row batch is one task identity, and
            # claim_batch now hands out one task per claim -- so these three
            # rows are claimed one by one and passed to the handler as the
            # batch it still supports. One run, one worktree, one approval.
            bconn = dbmod.connect(":memory:")
            batch_ids = []
            for n, title in ((21, "批量甲"), (22, "批量乙"), (23, "批量丙")):
                beid, _ = dbmod.enqueue(bconn, "github_issue", f"cmyyy/wick#{n}",
                                        {"repo": "cmyyy/wick", "number": n,
                                         "title": title, "body": f"{title}的正文",
                                         "allow_code": True})
                batch_ids.append(beid)
            batching = [dbmod.claim_next(bconn, "w-batch") for _ in range(3)]
            assert [e["id"] for e in batching] == batch_ids, batching
            sandbox.diff = fake_diff
            fix_prompts.clear()
            report = handle_issue_fix_batch(bconn, batching)
            assert len(fix_prompts) == 1, f"批量三条跑了 {len(fix_prompts)} 次 run"
            merged = fix_prompts[0]
            for must in ("合并了 3 条同源事件", "批量甲", "批量乙", "批量丙",
                         "批量甲的正文", "批量丙的正文"):
                assert must in merged, (must, merged[:800])
            assert "已自动批准" in report, report[:400]
            brows = bconn.execute("SELECT * FROM approvals").fetchall()
            assert len(brows) == 1 and brows[0]["event_id"] == batch_ids[0], \
                [dict(r) for r in brows]
            bdetail = json.loads(brows[0]["detail"])
            assert bdetail["batch_event_ids"] == batch_ids, bdetail.get("batch_event_ids")
            # Each row keeps its own progress log: the merged run is the result
            # for every task, not a reason to lose their history.
            for n in (21, 22, 23):
                assert (Path(td) / "progress" / f"issue-{n}.md").exists(), \
                    f"批量里的 issue-{n} 没有写历史"
            bconn.close()

            # T3 (#40): a hand-queued event has `"number": null`, and
            # payload.get("number") hands that None straight to sandbox.create --
            # which f-string'd it into `wick/issue-None-run-3-attempt-2`. Drive the
            # real handler so a revert of the fix (not just of the helper) goes red,
            # then feed what it passed into the REAL branch_name and ask git.
            nconn = dbmod.connect(":memory:")
            for label, small_payload in (
                    ("missing", {"repo": "cmyyy/wick", "title": "手派 A", "allow_code": True}),
                    ("null", {"repo": "cmyyy/wick", "number": None, "title": "手派 B",
                              "allow_code": True})):
                dbmod.enqueue(nconn, "manual", f"manual:{label}", small_payload)
                ev = dbmod.claim_next(nconn, "w-null")
                assert ev is not None, label
                created.clear()
                handle_issue_fix(nconn, ev)
                token = created[-1]
                assert token is not None, f"{label}: number 为 null 时把 None 传给了 sandbox.create"
                branch = sandbox.branch_name(ev["id"], token, ev["attempts"])
                assert "None" not in branch, f"{label}: 分支名里出现了 None（{branch}）"
                chk = subprocess.run(["git", "check-ref-format", "--branch", branch],
                                     capture_output=True, text=True)
                assert chk.returncode == 0, f"{label}: git 不接受的分支名 {branch}"

            # #54: an event queued without --repo used to write repo=None into the
            # approval, which killed execute_approval with a TypeError before gh
            # ever ran. The queued detail must name the repo this run edited (its
            # origin, #55), and must carry a short `pr_title` while leaving the
            # full task text in `title` (the prompt renders it). Drive the real
            # handler and read the row.
            import cli
            expected_repo = cli._repo_slug(PROJECT_ROOT)
            long_title = "修 #54：" + "很长的任务说明，用来渲染进 prompt。 " * 30
            dbmod.enqueue(nconn, "manual", "manual:long-title-no-repo",
                          {"title": long_title, "allow_code": True})
            long_ev = dbmod.claim_next(nconn, "w-long")
            assert long_ev is not None
            handle_issue_fix(nconn, long_ev)
            row = nconn.execute("SELECT detail FROM approvals WHERE event_id=?",
                                (long_ev["id"],)).fetchone()
            assert row is not None, "长标题事件没写审批"
            detail54 = json.loads(row["detail"])
            assert detail54["repo"] == expected_repo, \
                f"没给 --repo 时 detail.repo 应该是 {expected_repo}，实际 {detail54['repo']!r}"
            assert detail54["title"] == long_title, "payload 标题必须原样保留（prompt 要读全文）"
            # #109: the subject comes from the agent's report now, and fix_text
            # carries no PR 标题 line -- so this row MUST have fallen back to
            # `_short_title`. Delete the `or _short_title(...)` in
            # handle_issue_fix and this line goes red.
            from actions import _short_title
            assert detail54["pr_title"] == _short_title(long_title), \
                f"agent 没写 PR 标题时必须回退到 _short_title，实际 {detail54['pr_title']!r}"
            pr_title = detail54["pr_title"]
            assert "\n" not in pr_title and len(pr_title) <= 72, \
                f"pr_title 必须单行且不超过 72 字符：{pr_title!r}"

            # #109: two more live runs -- one wrote the line (it must win over
            # the ticket), one wrote 90 chars (must fall back, never a hard cut).
            for label, ticket, line in (
                    ("good", "实现 #103：面板事件表相关（不要动 outbox 限流）",
                     "面板事件表补任务列、耗时、花费"),
                    ("long", "实现 #104：删掉投递日限，只留预算闸门", "长" * 90)):
                dbmod.enqueue(nconn, "manual", f"manual:pr-title-{label}",
                              {"title": ticket, "allow_code": True})
                ev109 = dbmod.claim_next(nconn, "w-109")
                assert ev109 is not None, label
                fix_report["text"] = fix_text.replace(
                    "遗留问题：eval 用例还没补",
                    f"PR 标题：{line}\n\n遗留问题：eval 用例还没补")
                handle_issue_fix(nconn, ev109)
                row109 = nconn.execute(
                    "SELECT detail FROM approvals WHERE event_id=?",
                    (ev109["id"],)).fetchone()
                assert row109 is not None, f"{label}: 没写审批"
                d109 = json.loads(row109["detail"])
                assert d109["title"] == ticket, f"{label}: ticket 标题必须原样保留"
                assert "\n" not in d109["pr_title"] and len(d109["pr_title"]) <= 72, \
                    f"{label}: pr_title 必须单行且不超过 72 字符：{d109['pr_title']!r}"
                if label == "good":
                    assert d109["pr_title"] == line, d109["pr_title"]
                else:
                    assert d109["pr_title"] == _short_title(ticket), d109["pr_title"]
                    assert line not in d109["pr_title"], "超长标题必须回退，不能硬截半句"
            fix_report["text"] = fix_text
            nconn.close()

            # ---- exit 3: the host's own approval gate wanted a human and a
            # one-shot had nobody to ask. Claude Code answers a denial by handing
            # the reason back; wick cannot intercept the command (the agent is a
            # subprocess), so it answers at the end: when the work is already
            # done, keep it. Discarding a finished, green change because the gate
            # fired on the last command is the bug -- the gate working correctly
            # must not also destroy the work.
            def gate_blocked(prompt, cwd=None, timeout=DEFAULT_TIMEOUT, usage=None):
                block = RuntimeError(
                    "hermes 退出码 3: Input required; detached without cancelling."
                    " Resume this session interactively.")
                block.returncode = 3
                raise block

            def crashed(prompt, cwd=None, timeout=DEFAULT_TIMEOUT, usage=None):
                boom = RuntimeError("hermes 退出码 1: 别的问题")
                boom.returncode = 1
                raise boom

            gconn = dbmod.connect(":memory:")
            saved_rp = adapter.run
            try:
                adapter.run = gate_blocked
                sandbox.diff = fake_diff      # +12/-3 with green checks: salvageable
                dbmod.enqueue(gconn, "manual", "manual:gated",
                              {"title": "被审批闸门挡住", "allow_code": True})
                gev = dbmod.claim_next(gconn, "w-gate")
                assert gev is not None
                gnotice = handle_issue_fix(gconn, gev)   # must not raise
                grow = gconn.execute(
                    "SELECT detail, status FROM approvals WHERE event_id=?",
                    (gev["id"],)).fetchone()
                assert grow is not None, "挡住了但有产出，审批还是要写"
                assert dbmod.get_meta(gconn, _GATE_STREAK) == "1", \
                    dbmod.get_meta(gconn, _GATE_STREAK)
                assert "审批闸门" in json.loads(grow["detail"])["summary"], \
                    "报告里必须写明是被审批闸门挡的"

                # The breaker, once: 2 prior blocks + this one = the alarm. It
                # must not repeat on the 4th, or the channel turns into noise.
                dbmod.set_meta(gconn, _GATE_STREAK, "2")
                dbmod.enqueue(gconn, "manual", "manual:gated-3rd",
                              {"title": "第三次被挡", "allow_code": True})
                gev2 = dbmod.claim_next(gconn, "w-gate")
                assert gev2 is not None
                handle_issue_fix(gconn, gev2)
                assert dbmod.get_meta(gconn, _GATE_STREAK) == "3"
                gbodies = [r["body"] for r in gconn.execute(
                    "SELECT body FROM deliveries ORDER BY id")]
                assert sum("连续 3 次" in b for b in gbodies) == 1, gbodies
                dbmod.enqueue(gconn, "manual", "manual:gated-4th",
                              {"title": "第四次被挡", "allow_code": True})
                gev4 = dbmod.claim_next(gconn, "w-gate")
                handle_issue_fix(gconn, gev4)
                gbodies = [r["body"] for r in gconn.execute(
                    "SELECT body FROM deliveries ORDER BY id")]
                assert sum("连续 3 次" in b for b in gbodies) == 1, \
                    f"第四次还在报警，等于噪音：{gbodies}"

                # The other half of the rule: a gate block with nothing to show
                # for it is still a failure, and so is any other exit code --
                # otherwise "salvage" becomes a way to launder a crashed run.
                sandbox.diff = zero_diff
                dbmod.enqueue(gconn, "manual", "manual:gated-empty",
                              {"title": "挡住了但没改", "allow_code": True})
                gev3 = dbmod.claim_next(gconn, "w-gate")
                try:
                    handle_issue_fix(gconn, gev3)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("挡住了又什么都没改，不该算成功")
                assert dbmod.get_meta(gconn, _GATE_STREAK) == "0", \
                    "真的失败必须把连续计数清零"

                adapter.run = crashed
                sandbox.diff = fake_diff
                dbmod.enqueue(gconn, "manual", "manual:crashed",
                              {"title": "退出码 1", "allow_code": True})
                gev5 = dbmod.claim_next(gconn, "w-gate")
                try:
                    handle_issue_fix(gconn, gev5)
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("退出码 1 有改动也必须失败，收下它等于洗白崩溃")
            finally:
                adapter.run = saved_rp
                sandbox.diff = fake_diff
            gconn.close()

            # ---- #184: the reviewer layer. Off by default; with WICK_REVIEWER=1
            # it runs after risk() says auto, sees only task + diff + checks,
            # and its decision flips the approval to ask unless it says auto.
            # Fail closed on timeout, non-zero exit and unparseable output.
            review_prompts: list[str] = []
            review_reply = {"text": "判定：auto\n理由：改动小且可逆"}
            review_error = {"exc": None}

            def fake_review(prompt, cwd=None, timeout=None, **kw):
                review_prompts.append(prompt)
                if review_error["exc"] is not None:
                    raise review_error["exc"]
                return review_reply["text"]

            saved_adapter_review = adapter.review
            saved_env_block = os.environ.get("WICK_REVIEWER")
            adapter.review, os.environ["WICK_REVIEWER"] = fake_review, "1"
            try:
                def review_row(event):
                    return fconn.execute(
                        "SELECT detail, status FROM approvals WHERE event_id=?",
                        (event["id"],)).fetchone()

                def review_event(label, title, body=None):
                    payload = {"title": title, "allow_code": True}
                    if body is not None:
                        payload["body"] = body
                    dbmod.enqueue(fconn, "manual", f"manual:rv-{label}", payload)
                    ev = dbmod.claim_next(fconn, "w-rv")
                    assert ev is not None, label
                    return ev

                fix_report["text"] = fix_text

                # 1) Off by default: not a single reviewer call, same approval.
                os.environ.pop("WICK_REVIEWER", None)
                ev_off = review_event("off", "reviewer 关闭", "任务正文")
                off_report = handle_issue_fix(fconn, ev_off)
                assert review_prompts == [], "WICK_REVIEWER 未设时不该调用 reviewer"
                assert "已自动批准" in off_report, off_report[:300]
                off_row = review_row(ev_off)
                assert off_row["status"] == "approved", off_row["status"]
                assert "reviewer" not in json.loads(off_row["detail"]), \
                    "开关没开时不该改变 detail 的结构"

                # 2) Reviewer auto: stays auto-approved, records decision+reason.
                os.environ["WICK_REVIEWER"] = "1"
                ev_auto = review_event("auto", "reviewer 复核", "请改 outbox 的投递顺序")
                auto_report = handle_issue_fix(fconn, ev_auto)
                assert "已自动批准" in auto_report, auto_report[:300]
                auto_row = review_row(ev_auto)
                assert auto_row["status"] == "approved", auto_row["status"]
                auto_detail = json.loads(auto_row["detail"])
                assert auto_detail["reviewer"]["decision"] == "auto", auto_detail["reviewer"]
                assert "改动小且可逆" in auto_detail["reviewer"]["reason"], auto_detail["reviewer"]
                rp_text = review_prompts[-1]
                for must in ("reviewer 复核", "请改 outbox 的投递顺序",
                             "src/outbox.py", "+12/-3", "标记 sent 再提交",
                             f"{len(CHECKS)}/{len(CHECKS)} 通过"):
                    assert must in rp_text, (must, rp_text[:500])
                for banned in ("根因：outbox.drain", "遗留问题：eval 用例还没补",
                               "判定：部分修复"):
                    assert banned not in rp_text, \
                        f"reviewer 输入里混进了实现 agent 的自述：{banned}"

                # 3) Reviewer ask: recorded, but the PR still opens without a human.
                review_reply["text"] = "判定：ask\n理由：改了投递顺序，想让人看一眼"
                calls_before = len(review_prompts)
                ev_ask = review_event("ask", "reviewer 要人批")
                ask_report = handle_issue_fix(fconn, ev_ask)
                assert "已自动批准" in ask_report and "待批准" not in ask_report, ask_report[:300]
                ask_row = review_row(ev_ask)
                assert ask_row["status"] == "approved", ask_row["status"]
                ask_detail = json.loads(ask_row["detail"])
                assert ask_detail["risk"] == "auto", ask_detail["risk"]
                assert ask_detail["auto_approved_because"], ask_detail
                assert ask_detail["reviewer"]["decision"] == "ask", ask_detail["reviewer"]
                assert "想让人看一眼" in ask_detail["reviewer"]["reason"], ask_detail["reviewer"]
                assert len(review_prompts) == calls_before + 1

                # 4) Unparseable output -> reviewer decision ask (still recorded).
                review_reply["text"] = "我觉得这条可以放行"
                ev_bad = review_event("bad", "reviewer 输出乱七八糟")
                bad_report = handle_issue_fix(fconn, ev_bad)
                assert "已自动批准" in bad_report and "待批准" not in bad_report, bad_report[:300]
                bad_row = review_row(ev_bad)
                assert bad_row["status"] == "approved", bad_row["status"]
                bad_detail = json.loads(bad_row["detail"])
                assert bad_detail["auto_approved_because"], bad_detail
                assert bad_detail["reviewer"]["decision"] == "ask", bad_detail["reviewer"]
                assert "解析不出" in bad_detail["reviewer"]["reason"], bad_detail["reviewer"]

                # 5) Timeout and non-zero exit -> reviewer decision ask (recorded).
                for label, exc in (
                        ("timeout", RuntimeError("reviewer 运行超时（180s）")),
                        ("nonzero", RuntimeError("reviewer 退出码 1: boom"))):
                    review_error["exc"] = exc
                    ev_err = review_event(label, f"reviewer {label}")
                    err_report = handle_issue_fix(fconn, ev_err)
                    assert "已自动批准" in err_report and "待批准" not in err_report, err_report[:300]
                    err_row = review_row(ev_err)
                    assert err_row["status"] == "approved", (label, err_row["status"])
                    err_detail = json.loads(err_row["detail"])
                    assert err_detail["auto_approved_because"], (label, err_detail)
                    assert err_detail["reviewer"]["decision"] == "ask", (label, err_detail["reviewer"])
                    assert err_detail["reviewer"]["reason"], err_detail["reviewer"]
                review_error["exc"] = None

                # 6) A hard-rule ask never calls the reviewer at all, and is
                # still recorded as risk=ask while auto-approved.
                def guarded_diff(repo, worktree, base="HEAD"):
                    return {"file_count": 1, "files": ["src/prompts/issue_fix.md"],
                            "lines_added": 3, "lines_removed": 0, "patch_lines": 1,
                            "patch": "+规则\n"}

                sandbox.diff = guarded_diff
                review_prompts.clear()
                ev_guard = review_event("guarded", "改提示词")
                guard_report = handle_issue_fix(fconn, ev_guard)
                assert "已自动批准" in guard_report and "待批准" not in guard_report, guard_report[:300]
                assert review_prompts == [], "risk() 硬规则判 ask 时不该调用 reviewer"
                guard_row = review_row(ev_guard)
                assert guard_row["status"] == "approved", guard_row["status"]
                guard_detail = json.loads(guard_row["detail"])
                assert guard_detail["risk"] == "ask", guard_detail["risk"]
                assert guard_detail["auto_approved_because"], guard_detail
                assert "reviewer" not in guard_detail, guard_detail.get("reviewer")

                # 6b) Schema DDL and net deletion: risk=ask is still recorded,
                # the approval row is auto-approved and no waiting row appears.
                def schema_diff(repo, worktree, base="HEAD"):
                    return {"file_count": 1, "files": ["src/db.py"],
                            "lines_added": 30, "lines_removed": 0, "patch_lines": 2,
                            "patch": "+CREATE TABLE IF NOT EXISTS nope (id INTEGER)\n"}

                def net_delete_diff(repo, worktree, base="HEAD"):
                    return {"file_count": 1, "files": ["src/outbox.py"],
                            "lines_added": 3, "lines_removed": 40, "patch_lines": 2,
                            "patch": "-旧逻辑\n"}

                for label, fake in (("schema", schema_diff), ("delete", net_delete_diff)):
                    sandbox.diff = fake
                    ev_risk = review_event(label, f"risk ask: {label}")
                    risk_report = handle_issue_fix(fconn, ev_risk)
                    assert "已自动批准" in risk_report and "待批准" not in risk_report, \
                        (label, risk_report[:300])
                    risk_row = review_row(ev_risk)
                    assert risk_row["status"] == "approved", (label, risk_row["status"])
                    risk_detail = json.loads(risk_row["detail"])
                    assert risk_detail["risk"] == "ask", (label, risk_detail["risk"])
                    assert risk_detail["auto_approved_because"], (label, risk_detail)

                waiting = fconn.execute(
                    "SELECT COUNT(*) c FROM approvals WHERE status='waiting'").fetchone()["c"]
                assert waiting == 0, f"提 PR 路径还留着 {waiting} 条 waiting 审批"

                # 7) The real adapter.review builds `hermes -p wick-reviewer -z`.
                sandbox.diff = fake_diff
                real_sub = subprocess.run
                rv_cmds = []

                class _RvProc:
                    returncode, stdout, stderr = 0, "判定：auto\n理由：ok", ""

                def fake_subproc(cmd, **kw):
                    rv_cmds.append(cmd)
                    return _RvProc()

                subprocess.run = fake_subproc
                try:
                    assert saved_adapter_review("hello") == "判定：auto\n理由：ok"
                finally:
                    subprocess.run = real_sub
                assert rv_cmds and rv_cmds[0][1:3] == ["-p", "wick-reviewer"], rv_cmds
                assert "-z" in rv_cmds[0] and rv_cmds[0][-1] == "hello", rv_cmds
            finally:
                adapter.review = saved_adapter_review
                if saved_env_block is None:
                    os.environ.pop("WICK_REVIEWER", None)
                else:
                    os.environ["WICK_REVIEWER"] = saved_env_block
                sandbox.diff = fake_diff
        finally:
            (progressmod.PROGRESS_DIR, adapter.run, run_checks,
             sandbox.create, sandbox.diff) = saved
            worker_mod.set_phase = real_set_phase
    fconn.close()

    # ---- #51: cost accounting. The host writes a real ledger; stub the
    # subprocess, write one to the `--usage-file` path it was handed, and drive
    # the REAL adapter.run. Both outcomes must land in events, and a missing
    # ledger must leave the dict empty instead of inventing zeros.
    uconn = dbmod.connect(":memory:")
    real_subproc = subprocess.run
    ledger = {
        "estimated_cost_usd": 0.25, "cost_status": "estimated",
        "api_calls": 4, "total_tokens": 1200,
        "total_including_auxiliary": {
            "estimated_cost_usd": 0.27, "api_calls": 5, "total_tokens": 1500},
    }
    mode = {"file": True, "fail": False}

    class _HostProc:
        def __init__(self, rc: int):
            self.returncode = rc
            self.stdout = "判定：可处理\n"
            self.stderr = "boom" if rc else ""

    def fake_host(cmd, **kw):
        assert "--usage-file" in cmd, cmd
        path = Path(cmd[list(cmd).index("--usage-file") + 1])
        if mode["file"]:
            path.write_text(json.dumps(ledger, ensure_ascii=False), encoding="utf-8")
        return _HostProc(1 if mode["fail"] else 0)

    saved_progress = progressmod.PROGRESS_DIR
    with tempfile.TemporaryDirectory() as utd:
        progressmod.PROGRESS_DIR = Path(utd) / "progress"
        subprocess.run = fake_host
        try:
            direct: dict = {}
            assert adapter.run("hello", usage=direct) == "判定：可处理"
            assert direct["estimated_cost_usd"] == 0.25 and direct["api_calls"] == 4, direct

            # #185: resume goes through the same adapter contract with
            # --resume <session_id> before -z, the same cwd, and its own ledger.
            seen_resume: dict = {}

            def fake_resume_host(cmd, **kw):
                seen_resume["cmd"] = list(cmd)
                seen_resume["cwd"] = kw.get("cwd")
                path = Path(cmd[list(cmd).index("--usage-file") + 1])
                path.write_text(json.dumps(
                    {"session_id": "local-xyz", "estimated_cost_usd": 0.03,
                     "api_calls": 1, "total_tokens": 20}, ensure_ascii=False),
                    encoding="utf-8")
                return _HostProc(0)

            subprocess.run = fake_resume_host
            try:
                rusage: dict = {}
                assert adapter.resume("审批 #12 已批准", "local-xyz",
                                      cwd="/tmp/wt-x", usage=rusage) == "判定：可处理"
            finally:
                subprocess.run = fake_host
            rcmd = seen_resume["cmd"]
            assert rcmd[rcmd.index("--resume") + 1] == "local-xyz", rcmd
            assert rcmd[rcmd.index("-z") + 1] == "审批 #12 已批准", rcmd
            assert rcmd.index("--resume") < rcmd.index("-z"), rcmd
            assert seen_resume["cwd"] == "/tmp/wt-x", seen_resume
            assert rusage["session_id"] == "local-xyz" and rusage["estimated_cost_usd"] == 0.03, rusage

            # No ledger written: empty dict, and the run itself is unaffected.
            mode["file"] = False
            missing: dict = {}
            assert adapter.run("hello", usage=missing) == "判定：可处理"
            assert missing == {}, missing
            mode["file"] = True

            # done: the real analysis handler writes the columns (grand total).
            dbmod.enqueue(uconn, "manual", "usage-done", {"title": "计量 done"})
            ev_done = dbmod.claim_next(uconn, "w-usage")
            assert ev_done is not None
            handle_event(uconn, ev_done)
            assert dbmod.finish_event(uconn, ev_done["id"], "done",
                                      "w-usage", ev_done["attempts"])
            row = uconn.execute("SELECT cost_usd, api_calls, total_tokens FROM events "
                                "WHERE id=?", (ev_done["id"],)).fetchone()
            assert (row["cost_usd"], row["api_calls"], row["total_tokens"]) == \
                (0.27, 5, 1500), dict(row)

            # failed: same columns. This ledger is unpriced (cost_status unknown),
            # so cost_usd must stay NULL -- 0.0 would claim the run was free.
            ledger = {"estimated_cost_usd": 0.0, "cost_status": "unknown",
                      "api_calls": 2, "total_tokens": 800}
            mode["fail"] = True
            dbmod.enqueue(uconn, "manual", "usage-failed", {"title": "计量 failed"})
            ev_fail = dbmod.claim_next(uconn, "w-usage")
            assert ev_fail is not None
            try:
                handle_event(uconn, ev_fail)
            except RuntimeError:
                pass
            else:
                raise AssertionError("宿主退出码非零的 run 应该抛 RuntimeError")
            assert dbmod.finish_event(uconn, ev_fail["id"], "failed",
                                      "w-usage", ev_fail["attempts"], "boom")
            row = uconn.execute("SELECT cost_usd, api_calls, total_tokens FROM events "
                                "WHERE id=?", (ev_fail["id"],)).fetchone()
            assert row["cost_usd"] is None, f"未定价的 run 被写成了 {row['cost_usd']!r}"
            assert (row["api_calls"], row["total_tokens"]) == (2, 800), dict(row)
        finally:
            subprocess.run = real_subproc
            progressmod.PROGRESS_DIR = saved_progress
    uconn.close()

    # Timer (#14): both templates carry the self-scheduling slot, and the slot
    # is parsed per the format the templates promise.
    for tpl, name in ((prompt, "issue.md"), (fix, "issue_fix.md")):
        assert "下次跟进：<ISO 时间>" in tpl, name
        assert "ISO 8601" in tpl, name

    assert next_followup("判定：可处理\n下次跟进：2026-11-23T09:00:00+08:00 复查 outbox 节流") == \
        ("2026-11-23T09:00:00+08:00", "复查 outbox 节流")
    assert next_followup("**下次跟进：无**") is None
    assert next_followup("判定：可处理\n\n原因：...") is None
    assert next_followup("下次跟进: 2026-11-23 09:00 复查") == ("2026-11-23 09:00", "复查")
    assert next_followup("- 下次跟进：2026-11-23 复查") == ("2026-11-23", "复查")
    assert next_followup("下次跟进：2026-11-23T09:00:00Z") == \
        ("2026-11-23T09:00:00Z", "(未说明)")

    # The real queue path: what the agent writes lands in events, deduped, and
    # a bad or past time is a warning instead of an exception.
    import db as dbmod
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    aconn = dbmod.connect(":memory:")
    later = (_dt.now(_tz.utc) + _td(hours=3)).isoformat(timespec="seconds")
    said = f"判定：可处理\n下次跟进：{later} 复查 outbox 节流"
    _queue_followup(aconn, said)
    _queue_followup(aconn, said)  # a retried run re-parses the same slot
    rows = aconn.execute("SELECT source_type, source_id, due_at FROM events").fetchall()
    assert len(rows) == 1, [dict(r) for r in rows]
    assert rows[0]["source_type"] == "followup" and rows[0]["due_at"] == later, dict(rows[0])
    assert rows[0]["source_id"].startswith(f"{later}:"), dict(rows[0])
    gone = (_dt.now(_tz.utc) - _td(minutes=5)).isoformat(timespec="seconds")
    _queue_followup(aconn, "下次跟进：明天下午三点 复查")   # unparseable
    _queue_followup(aconn, f"下次跟进：{gone} 已经过去的时间")  # expired
    _queue_followup(aconn, "下次跟进：无")
    _queue_followup(aconn, "判定：可处理")                    # no slot at all
    assert aconn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 1, \
        "非法/过期/无 的跟进不该入队，也不该抛异常"

    # handle_event itself must queue the slot -- not just the helper. Stub the
    # model call so this exercises the real handler.
    event = {"id": 9, "source_type": "github_issue",
             # #13 fences the progress write on the claim, so a bare dict has to
             # carry the same three fields claim_next would have stamped.
             "attempts": 1, "worker_id": "w-timer",
             "payload": json.dumps({"repo": "a/b", "number": 9})}
    said2 = f"判定：可处理\n下次跟进：{later} 复核完再跟进"
    real_run = adapter.run
    adapter.run = lambda prompt, **kw: said2
    try:
        assert handle_event(aconn, event) == said2
    finally:
        adapter.run = real_run
    assert aconn.execute("SELECT COUNT(*) c FROM events").fetchone()["c"] == 2, \
        "handle_event 跑完没有把「下次跟进」排进 events"
    aconn.close()

    # The check runner must actually detect a broken worktree.
    with tempfile.TemporaryDirectory() as td:
        wt = Path(td)
        (wt / "src").mkdir()
        (wt / "eval").mkdir()
        good = "print('ok')\n"
        # Derive the stubs from CHECKS. A hardcoded copy of the list is exactly how
        # this broke the first time: the twelfth check had no stub here, so the
        # runner reported a failure that said nothing about the worktree.
        for args in CHECKS:
            stub = wt / args[0]
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_text(good, encoding="utf-8")
        checks = run_checks(wt)
        total = len(CHECKS)
        assert checks["all_ok"] and checks["passed"] == total, checks
        assert checks["source"] == "main", checks

        (wt / "src" / "db.py").write_text("raise SystemExit(1)\n", encoding="utf-8")
        checks = run_checks(wt)
        assert not checks["all_ok"] and checks["passed"] == total - 1, checks
        assert checks["source"] == "main", checks
        assert "src/db.py" in _checks_line(checks)

        # #300: the report must carry the failed check's last output line so
        # the next flake is diagnosable from the event error alone.
        (wt / "src" / "db.py").write_text(
            "import sys\nprint('AssertionError: 假进程的命令行里找不到 X', file=sys.stderr)\n"
            "raise SystemExit(1)\n", encoding="utf-8")
        checks = run_checks(wt)
        line = _checks_line(checks)
        assert "src/db.py" in line and "假进程的命令行里找不到 X" in line, line

    # #248: the worktree CHECKS parser reads a literal with ast, never exec.
    with tempfile.TemporaryDirectory() as td4:
        w4 = Path(td4)
        (w4 / "src").mkdir()
        (w4 / "src" / "agent.py").write_text(
            'CHECKS = [["a.py"], ["b.py", "--x"]]\n', encoding="utf-8")
        assert _worktree_checks(w4) == [["a.py"], ["b.py", "--x"]]
        (w4 / "src" / "agent.py").write_text("CHECKS = [\n", encoding="utf-8")
        assert _worktree_checks(w4) is None, "语法错误必须返回 None"
        (w4 / "src" / "agent.py").write_text("X = 1\n", encoding="utf-8")
        assert _worktree_checks(w4) is None, "没有 CHECKS 必须返回 None"
        (w4 / "src" / "agent.py").write_text('CHECKS = "nope"\n', encoding="utf-8")
        assert _worktree_checks(w4) is None, "非 list[list[str]] 必须返回 None"
        (w4 / "src" / "agent.py").write_text("CHECKS = []\n", encoding="utf-8")
        assert _worktree_checks(w4) is None, "空清单必须返回 None"
        (w4 / "src" / "agent.py").write_text(
            "CHECKS = [[__import__('os').getcwd()]]\n", encoding="utf-8")
        assert _worktree_checks(w4) is None, "非字面量必须返回 None，绝不能 exec"

    # #248: a main entry missing from the worktree switches to the worktree's
    # own list, and says so; an unparseable worktree list falls back to main.
    with tempfile.TemporaryDirectory() as td5:
        w5 = Path(td5)
        (w5 / "src").mkdir()
        dropped = CHECKS[-1]
        kept = [list(args) for args in CHECKS if args != dropped]
        for args in kept:
            stub = w5 / args[0]
            stub.parent.mkdir(parents=True, exist_ok=True)
            stub.write_text("print('ok')\n", encoding="utf-8")
        (w5 / "src" / "agent.py").write_text(
            "CHECKS = " + repr(kept) + "\n", encoding="utf-8")
        res = run_checks(w5)
        assert res["source"] == "worktree", res
        assert res["all_ok"] and res["total"] == len(kept), res
        line = _checks_line(res)
        assert "清单取自 worktree" in line and "1 项" in line, line

        (w5 / "src" / "agent.py").write_text("CHECKS = [\n", encoding="utf-8")
        res = run_checks(w5)
        assert res["source"] == "main", res
        assert not res["all_ok"] and res["total"] == len(CHECKS), res

    # #56: a run aimed at another checkout has no check list here. It must report
    # `skipped` with all_ok True (nothing failed, nothing ran) and an empty
    # `results` -- that is the proof no subprocess ran, since every CHECKS entry
    # would fail with FileNotFoundError inside that nonexistent directory.
    skipped = run_checks(Path(tempfile.gettempdir()) / "wick-no-such-worktree",
                         target_is_self=False)
    assert skipped["skipped"] is True and skipped["all_ok"] is True, skipped
    assert skipped["passed"] == 0 and skipped["total"] == 0, skipped
    assert skipped["results"] == [], skipped
    assert "本仓库" in skipped["skipped_reason"], skipped["skipped_reason"]
    skipped_line = _checks_line(skipped)
    assert "未跑" in skipped_line, skipped_line
    assert "没有经过自动验证" in skipped_line, skipped_line
    # "0/0 通过" is the one string a human must never see for this case.
    assert "0/0" not in skipped_line and "通过" not in skipped_line, skipped_line

    # #42: run_checks must hand the child PYTHONIOENCODING=utf-8 itself. Stub
    # subprocess instead of trying to fake a cp1252 console (a real one is not
    # reproducible here -- this machine's stdout is already utf-8). The parent's
    # variable is removed first on purpose: inheriting it from os.environ would
    # also satisfy "the key exists in env", which is the other way this assertion
    # could pass while the CI failure stays.
    seen_envs = []

    class _FakeProc:
        returncode, stdout, stderr = 0, "", ""

    real_run = subprocess.run

    def _fake_run(cmd, **kw):
        seen_envs.append(kw.get("env"))
        return _FakeProc()

    popped = os.environ.pop("PYTHONIOENCODING", None)
    subprocess.run = _fake_run
    try:
        with tempfile.TemporaryDirectory() as td2:
            stub_result = run_checks(Path(td2))
    finally:
        subprocess.run = real_run
        if popped is not None:
            os.environ["PYTHONIOENCODING"] = popped
    assert len(seen_envs) == len(CHECKS), f"桩只接到了 {len(seen_envs)} 次子进程"
    assert stub_result["all_ok"], stub_result
    for child_env in seen_envs:
        assert child_env is not None, "run_checks 没给子进程传 env"
        # Case-insensitive on purpose: Windows treats PYTHONIOENCODING and
        # pythonioencoding as one variable, so a duplicate key is a second answer.
        keys = [k for k in child_env if k.upper() == "PYTHONIOENCODING"]
        assert keys == ["PYTHONIOENCODING"], f"env 里这个键有 {keys} 份"
        assert child_env["PYTHONIOENCODING"] == "utf-8", child_env["PYTHONIOENCODING"]

    # #149: both agent-run children (the host agent and the self-checks) must be
    # handed a scrubbed env -- and it must still carry the provider key, or the
    # host cannot call a model and every run dies at startup. The probe runs the
    # REAL adapter.run/run_checks with a fake subprocess, so what it inspects is
    # the env that would actually cross the process boundary; a
    # `{**os.environ}` regression here turns the first assertion red.
    probe_secrets = ["GITHUB_TOKEN", "GH_TOKEN", "WICK_GITHUB_TOKEN",
                     "WICK_HOOK_SECRET", "FEISHU_HOME_CHANNEL"]
    stashed = {k: os.environ.get(k) for k in probe_secrets + ["DEEPSEEK_API_KEY"]}
    os.environ.update({k: "probe-value" for k in stashed})
    agent_envs = []

    class _ProbeProc:
        returncode, stdout, stderr = 0, "ok", ""

    def _probe_run(cmd, **kw):
        agent_envs.append(kw.get("env"))
        return _ProbeProc()

    subprocess.run = _probe_run
    try:
        assert adapter.run("hello") == "ok"
        with tempfile.TemporaryDirectory() as td3:
            probe_checks = run_checks(Path(td3))
    finally:
        subprocess.run = real_run
        for k, v in stashed.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    assert probe_checks["all_ok"], probe_checks
    assert len(agent_envs) == 1 + len(CHECKS), \
        f"探针只接到了 {len(agent_envs)} 次子进程（应为 1 次宿主 + {len(CHECKS)} 次自检）"
    for child_env in agent_envs:
        assert child_env is not None, "子进程没拿到 env，等于继承了整份 os.environ"
        leaked = sorted(k for k in child_env if k.upper() in probe_secrets)
        assert not leaked, f"子进程 env 里还有 wick 自己的凭据：{leaked}"
        assert child_env.get("DEEPSEEK_API_KEY") == "probe-value", \
            "provider key 被一起剥掉了，宿主会因为缺 key 起不来"

    # risk(): the four things a revert cannot reach are flagged ask, everything
    # else is a branch + an unmerged PR. The `auto` case uses
    # a real approval from this repo (ev#149: 2 files, +44/-1, 13/13 green).
    assert risk({"files": ["src/worker.py"], "lines_added": 44,
                 "lines_removed": 1}, {"all_ok": True})[0] == "auto", "净增的小改动该自动放行"
    for guarded, why in (
            ({"files": ["src/prompts/issue_fix.md"], "lines_added": 5, "lines_removed": 0},
             "prompt"),
            ({"files": ["AGENTS.md"], "lines_added": 9, "lines_removed": 0}, "行为准则"),
            ({"files": ["src/db.py"], "lines_added": 30, "lines_removed": 0,
              "patch": "+CREATE TABLE IF NOT EXISTS nope (id INTEGER)"}, "schema DDL"),
            ({"files": ["src/worker.py"], "lines_added": 3, "lines_removed": 40}, "净删")):
        level, reason = risk(guarded, {"all_ok": True})
        assert level == "ask", f"{why} 必须等人：{guarded} -> {level}"
        assert reason, "ask 必须给出为什么"
    # db.py without DDL is an ordinary query rewrite -- recoverable, so it rides
    # through. appr#77/#78 were both of this shape and got needlessly queued.
    assert risk({"files": ["src/db.py"], "lines_added": 44, "lines_removed": 1,
                 "patch": "+    group = head[\"source_id\"]"}, {"all_ok": True})[0] == "auto", \
        "改查询不算 schema 变更"
    # A guarded file is caught even when the diff is small and net-positive:
    # the file, not the size, is what makes it irreversible.
    assert risk({"files": ["docs/x.md", "src/prompts/a.md"],
                 "lines_added": 999, "lines_removed": 1}, {"all_ok": True})[0] == "ask", \
        "混在净增大 diff 里的 prompt 改动也要拦"
    assert risk({"files": [], "lines_added": 0, "lines_removed": 0}, {"all_ok": True})[0] == "auto", \
        "空 changes 不该崩，也不该无端要人批"
    # An empty check list reports all_ok=True while nothing ran -- the run that
    # must never pass on its own (#56: a foreign target has no check list).
    assert risk({"files": ["src/worker.py"], "lines_added": 40, "lines_removed": 1},
                {"all_ok": True, "skipped": True})[0] == "ask", \
        "自检没跑时绝不能自动放行"

    # #290: notes (memory/notes first lines) ride in both prompt templates;
    # empty notes render the marker instead of a blank slot.
    notes_sample = ["- outbox: 上限按本地日算"]
    for rendered in (render_issue_prompt(payload, notes=notes_sample),
                     render_fix_prompt(payload, wt_path, "b", notes=notes_sample)):
        assert "长期笔记" in rendered and "- outbox: 上限按本地日算" in rendered, rendered[:500]
        assert NO_NOTES not in rendered
    assert NO_NOTES in render_issue_prompt(payload), "没有 notes 时应渲染占位标记"

    # #290: dreaming prompt is bounded to wick's dirs and carries memory state.
    dream_prompt = render_dream_prompt("- issue-1: partial（t）", notes_sample, past=[])
    assert "只允许写" in dream_prompt and "MEMORY.md" in dream_prompt, dream_prompt[:400]
    assert "- issue-1: partial（t）" in dream_prompt and "- outbox: 上限按本地日算" in dream_prompt
    assert "不许" in dream_prompt or "不能动" in dream_prompt, "dream 模板必须有仓库只读约束"

    # #290: handle_dreaming runs in the repo root (no worktree), records usage,
    # tidies progress afterwards, and lets adapter failures propagate.
    import db as dbmod
    saved_dirs = (progressmod.PROGRESS_DIR, progressmod.MEMORY_DIR)
    saved_run_dream = adapter.run
    with tempfile.TemporaryDirectory() as dtd:
        progressmod.PROGRESS_DIR = Path(dtd) / "progress"
        progressmod.MEMORY_DIR = Path(dtd) / "memory"
        progressmod.PROGRESS_DIR.mkdir(parents=True)
        old_file = progressmod.PROGRESS_DIR / "old-task.md"
        old_file.write_text("# old-task\n", encoding="utf-8")
        old_ts = datetime.now().timestamp() - 40 * 86400
        os.utime(old_file, (old_ts, old_ts))
        stale_stamp = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%dT%H:%M:%S")
        (progressmod.PROGRESS_DIR / progressmod.INDEX_NAME).write_text(
            f"- old-task: partial（{stale_stamp}）\n", encoding="utf-8")
        dconn = dbmod.connect(":memory:")
        deid, _ = dbmod.enqueue(dconn, "dreaming",
                                "timer:1:2026-12-30T03:00:00+00:00",
                                {"title": "dreaming"})
        dev = dbmod.claim_next(dconn, "dream-w")
        assert dev is not None and dev["id"] == deid
        seen_dream: dict = {}

        def fake_dream_run(prompt, cwd=None, timeout=DEFAULT_TIMEOUT, usage=None):
            seen_dream["prompt"] = prompt
            seen_dream["cwd"] = cwd
            if usage is not None:
                usage.update({"estimated_cost_usd": 0.02, "cost_status": "estimated",
                              "api_calls": 1, "total_tokens": 123})
            return "dreamed"

        adapter.run = fake_dream_run
        try:
            assert handle_dreaming(dconn, dev) == "dreamed"
        finally:
            adapter.run = saved_run_dream
        assert seen_dream["cwd"] == PROJECT_ROOT, seen_dream.get("cwd")
        assert "只允许写" in seen_dream["prompt"]
        assert str(progressmod.MEMORY_DIR) in seen_dream["prompt"]
        drow = dconn.execute(
            "SELECT cost_usd, api_calls, total_tokens FROM events WHERE id=?",
            (deid,)).fetchone()
        assert abs(drow["cost_usd"] - 0.02) < 1e-9, dict(drow)
        assert (drow["api_calls"], drow["total_tokens"]) == (1, 123), dict(drow)
        assert not old_file.exists(), "dreaming 没归档旧 progress"
        assert (progressmod.PROGRESS_DIR / "archive" / "old-task.md").exists()
        assert "old-task" not in (progressmod.PROGRESS_DIR / progressmod.INDEX_NAME).read_text(
            encoding="utf-8"), "dreaming 没清理过期索引行"

        def boom_dream(*_a, **_kw):
            raise RuntimeError("hermes 报错")

        adapter.run = boom_dream
        try:
            try:
                handle_dreaming(dconn, dev)
            except RuntimeError as exc:
                assert "hermes 报错" in str(exc), exc
            else:
                raise AssertionError("dreaming 失败应向上抛给事件重试规则")
        finally:
            adapter.run = saved_run_dream
        dconn.close()
    progressmod.PROGRESS_DIR, progressmod.MEMORY_DIR = saved_dirs

    print("agent.py selftest OK: 模板渲染 / 判定解析 / 进度两槽且不是权威 / 下次跟进入队与去重 / 自检真能失败 / "
          "分析路径两轮看到上一轮报告 / 已投递的事进 prompt 且同一事件两次不重发（past_deliveries 返回 [] 就重复）/ "
          "fix 路径经 handle_issue_fix 注入上一轮文件·自检·遗留·patch / "
          "notes 首行进两份 prompt / dreaming 模板与 handler（仓库根、usage、归档、失败上抛）/ "
          "无编号不渲染 #? / number 为 null 时分支名与 prompt 里都没有 None / "
          "0 改动不写审批 / 闸门：只准 .md，.md 放行、非 md 拒绝、--allow-code 放行任意 / "
          "payload 的 repo_dir 真被传给了 sandbox.create / "
          "审批 detail 的 repo 回退与短 pr_title / "
          "完成通知四行以内且 approval summary 仍是完整报告 / "
          "reviewer 开关默认关·auto/ask/解析失败/超时/非零都如实记录·硬规则旁路·输入无自述 / "
          "run_checks 自己给子进程设 PYTHONIOENCODING=utf-8 / "
          "宿主与自检子进程都不带 wick 的凭据、但仍带 provider key")
    if saved_reviewer_env is not None:
        os.environ["WICK_REVIEWER"] = saved_reviewer_env
    return 0


if __name__ == "__main__":
    if "--checks" in sys.argv:
        # The single source of truth for the check list. CI runs this one command,
        # so adding a check to CHECKS above picks it up everywhere without editing
        # the workflow -- three copies of the list drifted apart once already.
        root = Path(__file__).resolve().parent.parent
        # Shorter than CHECK_TIMEOUT (300s) on purpose: twelve checks at 300s worst
        # case is an hour, while CI allows this job five minutes. A small timeout
        # fails on the check that is slow instead of cancelling the whole job with
        # no indication which one hung.
        result = run_checks(root, timeout=120)
        for r in result["results"]:
            print(f"  {'OK  ' if r['ok'] else 'FAIL'} {r['cmd']}")
            if not r["ok"]:
                for line in r["tail"]:
                    print(f"       {line}")
        print(f"{result['passed']}/{result['total']} 通过")
        raise SystemExit(0 if result["all_ok"] else 1)
    raise SystemExit(_selftest())
