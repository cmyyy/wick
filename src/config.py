"""The one file `wick init` writes, and the env defaults that come from it (#163).

Installing wick used to mean typing thirteen `WICK_*` variables by hand. Twelve of
them already have a default in the module that reads them (`WICK_BATCH_LIMIT` in
worker.py, `WICK_BACKOFF_BASE` in outbox.py, …), so the file only has to hold the
three answers a person actually has: repo, token, delivery target.

Every `WICK_*` key in the file is applied as an environment *default*
(`os.environ.setdefault`), so a real export still wins. Loading happens at import
time in each entry point, because the modules below read their variables at import
too (`outbox.MAX_ATTEMPTS`, `worker.FIX_MODE`, `agent.HERMES_BIN`); a load after
those imports would arrive too late.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

# The three questions. Everything else keeps the default written in the module
# that reads it, so it never appears here unless the operator overrides it.
REPO = "WICK_REPO"
TOKEN = "WICK_GITHUB_TOKEN"
TARGET = "WICK_SEND_TARGET"

PREFIX = "WICK_"


class ConfigError(ValueError):
    """The config file exists but cannot be trusted; say why, never guess."""


def path() -> Path:
    """Where the file lives: `WICK_CONFIG`, else `~/.wick/config.json`.

    Read from the environment on every call rather than once at import, so a test
    (or a `WICK_CONFIG=` override on one command) takes effect immediately.
    """
    raw = os.environ.get("WICK_CONFIG")
    return Path(raw).expanduser() if raw else Path.home() / ".wick" / "config.json"


def read(target: Path | str | None = None) -> dict[str, str]:
    """The file's `WICK_*` keys as strings; `{}` when there is no file yet.

    Keys outside the `WICK_` namespace and non-string values are dropped instead
    of being copied into the environment: this file ends up as process-wide env,
    so the loader is the wrong place to be permissive about what it contains.
    """
    f = Path(target) if target else path()
    try:
        raw = f.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ConfigError(f"读不了配置文件 {f}：{exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置文件 {f} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"配置文件 {f} 顶层应该是对象，实际是 {type(data).__name__}")
    return {k: v.strip() for k, v in data.items()
            if isinstance(k, str) and k.startswith(PREFIX) and isinstance(v, str)}


def load(target: Path | str | None = None) -> dict[str, str]:
    """Apply the file as env defaults; returns what was actually applied.

    Empty values are skipped: `wick init` stores "" for "use whatever the shell
    or `gh auth token` provides", and exporting an empty string would make e.g.
    `WICK_HERMES_PROFILE=""` win over the built-in default.
    """
    applied: dict[str, str] = {}
    for key, value in read(target).items():
        if value and key not in os.environ:
            os.environ[key] = value
            applied[key] = value
    return applied


def save(values: dict[str, str], target: Path | str | None = None) -> Path:
    """Merge `values` into the file, creating it 0600 on POSIX; returns its path.

    Merge, not overwrite: re-running `wick init` to change the delivery target
    must not drop the token that was answered the first time. An empty value
    means "not answered this time" and leaves the stored one alone.
    """
    f = Path(target) if target else path()
    merged = read(f)
    merged.update({k: v for k, v in values.items() if isinstance(v, str) and v.strip()})
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"写不了配置文件 {f}：{exc}") from exc
    if os.name != "nt":  # Windows has no meaningful mode bits; the file is per-user
        try:
            f.chmod(0o600)  # it holds a token
        except OSError:
            pass
    return f


def repo() -> str:
    """`WICK_REPO` (from the file or the shell), or "" when nobody said."""
    return (os.environ.get(REPO) or "").strip()


def selftest() -> int:
    """Checks for the loader: precedence, the WICK_ filter, merge-on-save."""
    import tempfile

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        f = Path(td) / "config.json"
        assert read(f) == {}, "文件不存在时应该返回空 dict，而不是抛异常"

        save({REPO: "cmyyy/wick", TOKEN: "  tok-1  ", TARGET: "feishu:oc_1"}, f)
        assert read(f) == {REPO: "cmyyy/wick", TOKEN: "tok-1", TARGET: "feishu:oc_1"}, read(f)

        # Save merges: a second init that answers one question must keep the rest.
        save({TARGET: "feishu:oc_2"}, f)
        assert read(f) == {REPO: "cmyyy/wick", TOKEN: "tok-1", TARGET: "feishu:oc_2"}, read(f)
        save({TOKEN: ""}, f)  # blank answer: keep the stored token, do not blank it
        assert read(f)[TOKEN] == "tok-1", read(f)

        f.write_text('{"FOO": "x", "WICK_MODE": 3, "WICK_MODE_STR": "analyze"}',
                     encoding="utf-8")
        assert read(f) == {"WICK_MODE_STR": "analyze"}, \
            f"只该收 WICK_ 前缀的字符串值，实际 {read(f)}"

        saved = {k: os.environ.pop(k, None) for k in (REPO, TOKEN, TARGET)}
        try:
            f.write_text(json.dumps({REPO: "cmyyy/wick", TARGET: "feishu:oc_3"}), encoding="utf-8")
            assert load(f) == {REPO: "cmyyy/wick", TARGET: "feishu:oc_3"}, "文件没被应用"
            assert os.environ[REPO] == "cmyyy/wick", "WICK_REPO 没进环境"
            os.environ[TARGET] = "feishu:from_shell"
            load(f)
            assert os.environ[TARGET] == "feishu:from_shell", \
                "真实的 export 必须压过配置文件，否则旧文件会静默改掉操作者的设置"
            assert repo() == "cmyyy/wick", repo()
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    print("config.py selftest OK: 无文件返回空 / save 合并且空白不覆盖 / 只收 WICK_ 字符串 / "
          "load 进环境且 export 优先")
    return 0


if __name__ == "__main__":
    sys.exit(selftest())
