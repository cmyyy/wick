"""Pick the host adapter named by WICK_ADAPTER (default: adapters.DEFAULT).

The contract is the three functions `run` / `context` / `gate` -- no ABC and
no registry; a module that defines them is an adapter. An unknown name is a
clean startup error, not an ImportError traceback: the name goes straight into
importlib, so validate it first.
"""
from __future__ import annotations

import importlib
import os
import re

import adapters as adapters_pkg


def load(name: str | None = None):
    name = name or os.environ.get("WICK_ADAPTER") or adapters_pkg.DEFAULT
    if not re.fullmatch(r"[a-z][a-z0-9_]*", name):
        raise SystemExit(f"未知 adapter：{name!r}（名字只能是小写字母、数字、下划线）")
    try:
        return importlib.import_module(f"adapters.{name}")
    except ModuleNotFoundError as exc:
        if exc.name != f"adapters.{name}":
            raise
        raise SystemExit(f"未知 adapter：{name!r}（src/adapters/{name}.py 不存在）") from None


ADAPTER = load()
run = ADAPTER.run
context = ADAPTER.context
gate = ADAPTER.gate
resume = ADAPTER.resume
review = ADAPTER.review
