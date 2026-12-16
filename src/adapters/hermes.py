"""Host adapter: run one prompt through the Hermes CLI.

This is the only module that knows which executable runs the code: the binary
and profile names, the `--usage-file` ledger flag, and the delivery command.
The rest of wick asks `adapter.run(...)` and never names the host, so swapping
runtimes means adding one file here (see src/adapter.py), not editing the core.

The child gets wick's environment minus wick's own credentials (#149).
Provider keys stay -- the host needs them to call a model -- while the tokens
for `git push` / GitHub / webhook signing do not, because those actions all run
in the parent process (actions.py, sources/github.py). The agent
never needs them.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path

import actions

ROOT = Path(__file__).resolve().parents[2]
BIN = os.environ.get("WICK_HERMES_BIN", "hermes")
# The subprocess that writes code runs as its own bot, not as the orchestrator:
# separate profile means separate memory, so it cannot mistake the orchestrator's
# assumptions for evidence (#30).
PROFILE = os.environ.get("WICK_HERMES_PROFILE", "wick-dev")
# The approval reviewer is a separate profile with its own memory, so it never
# sees the implementing agent's reasoning or self-report (#184).
REVIEWER_PROFILE = "wick-reviewer"
REVIEW_TIMEOUT = 180
# Exported so self-checks can point a child at a stub without spelling the
# host's environment-variable name in the core.
BIN_ENV = "WICK_HERMES_BIN"
PROFILE_ENV = "WICK_HERMES_PROFILE"
# wick's delivery command; the body is appended as the last argument.
SEND_CMD = "hermes send -t {channel}"
DEFAULT_TIMEOUT = 900      # seconds; a real code-reading run can take minutes

log = logging.getLogger("wick.adapter.hermes")


def _read_usage_file(path: Path) -> dict:
    """Parse the `--usage-file` ledger the host wrote. Any problem means "no data".

    A missing or unreadable file must leave the caller's dict empty rather than
    contributing zeros: "$0" is a claim about spend, and a parse failure is not
    evidence of anything (#51).
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _invoke(prompt: str, cwd: str | Path | None = None,
            timeout: int = DEFAULT_TIMEOUT,
            usage: dict | None = None,
            session_id: str | None = None) -> str:
    """Run one prompt, optionally resuming an existing session, and return its text."""
    fd, usage_name = tempfile.mkstemp(prefix="wick-usage-", suffix=".json")
    os.close(fd)
    usage_path = Path(usage_name)
    # Remove the empty probe: "file exists" must mean the host wrote a ledger,
    # not that this process created one.
    usage_path.unlink(missing_ok=True)
    try:
        cmd = [BIN, "-p", PROFILE, "--usage-file", str(usage_path)]
        if session_id:
            cmd += ["--resume", session_id]
        # --usage-file / --resume must precede -z: -z's PROMPT is the value after it.
        cmd += ["-z", prompt]
        try:
            p = subprocess.run(
                cmd,
                cwd=str(cwd or ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                env=actions._child_env(strip_agent_secrets=True),
            )
        except FileNotFoundError as e:
            raise RuntimeError(f"找不到宿主 agent 可执行文件（{BIN}）") from e
        except subprocess.TimeoutExpired as e:
            raise RuntimeError(f"宿主 agent 运行超时（{timeout}s）") from e

        out = (p.stdout or "").strip()
        if p.returncode != 0:
            err = (p.stderr or "").strip().splitlines()[-3:]
            failure = RuntimeError(f"宿主 agent 退出码 {p.returncode}: {' | '.join(err)}")
            # The code rides on the exception so callers can tell "the host said
            # no" (3, its approval gate wanted a human) from "the run crashed".
            # agent.py's salvage path (exit 3 + work done = keep the work) reads
            # exactly this attribute.
            failure.returncode = p.returncode
            raise failure
        if not out:
            raise RuntimeError("宿主 agent 没有输出任何内容")
        return out
    finally:
        if usage is not None:
            usage.update(_read_usage_file(usage_path))
        try:
            usage_path.unlink(missing_ok=True)
        except OSError:
            pass


def run(prompt: str, cwd: str | Path | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        usage: dict | None = None) -> str:
    """Run one prompt via the host CLI and return its final text.

    Raises RuntimeError on a non-zero exit, a timeout, or empty output: a failed
    run must be recorded as failed, never delivered as an empty success.

    `usage`, when given, is filled from the `--usage-file` ledger the host
    writes -- on a failed run too, because a failed run spends money. The file
    is read in `finally` for exactly that reason; a missing or malformed file
    leaves the dict untouched (no invented zeros) and never changes the run's
    outcome.
    """
    return _invoke(prompt, cwd=cwd, timeout=timeout, usage=usage)


def resume(prompt: str, session_id: str, cwd: str | Path | None = None,
           timeout: int = DEFAULT_TIMEOUT,
           usage: dict | None = None) -> str:
    """Resume one existing session with a new prompt (approval answer, #185).

    Same ledger, timeout and error contract as `run`; only `--resume` is added.
    """
    return _invoke(prompt, cwd=cwd, timeout=timeout, usage=usage,
                   session_id=session_id)


def review(prompt: str, cwd: str | Path | None = None,
           timeout: int = REVIEW_TIMEOUT) -> str:
    """Run one prompt through the reviewer profile and return its final text.

    Raises RuntimeError on a missing binary, a non-zero exit, a timeout, or an
    empty answer, so the caller can fail closed and leave the approval waiting.
    Same scrubbed env as `run`: the reviewer needs provider keys, not wick's
    own GitHub/webhook/delivery credentials.
    """
    try:
        p = subprocess.run(
            [BIN, "-p", REVIEWER_PROFILE, "-z", prompt],
            cwd=str(cwd or ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=actions._child_env(strip_agent_secrets=True),
        )
    except FileNotFoundError as e:
        raise RuntimeError(f"找不到宿主 agent 可执行文件（{BIN}）") from e
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(f"reviewer 运行超时（{timeout}s）") from e

    out = (p.stdout or "").strip()
    if p.returncode != 0:
        err = (p.stderr or "").strip().splitlines()[-3:]
        raise RuntimeError(f"reviewer 退出码 {p.returncode}: {' | '.join(err)}")
    if not out:
        raise RuntimeError("reviewer 没有输出任何内容")
    return out


def context(files) -> str:
    """Render the given files as `## <path>` sections, in order.

    This is the minimal memory seam: today it only re-hosts text the caller
    already has. A host with a real conversation API would add past messages
    here; until then, memory stays where progress.py left it.
    """
    parts = []
    for f in files:
        path = Path(f)
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        parts.append(f"## {path}\n{text.rstrip()}")
    return "\n".join(parts)


def gate(action) -> str:
    """Every irreversible action asks the human; no auto mode exists yet."""
    return "ask"
