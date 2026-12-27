"""wick board: a small, read-only HTML view of wick.db (#202, #204, #206).

Two-pane monitor, refreshed by the page when a `/events` SSE stream reports
that another connection changed the database:

- header: worker heartbeat, poll last ok, today's spend / cap, render time.
- 待批准条: green when nothing waits, yellow listing waiting approvals with
  the CLI command that decides them (the page has no buttons).
- 每日 PR · 近一年: 53-week GitHub-style calendar of executed PR approvals by local day.
- 最近活动 · 最近 5 条: last 5 business events (self_alarm excluded) by
  updated_at, each with a status badge, title, source_id, PR anchor and
  local + relative time; a link opens /events for all events.
- sidebar: 30-day decision stacked bar, failed-event count + newest failure,
  newest self_alarm (marked 已恢复 when historical).

The connection is opened with SQLite's `mode=ro` URI and `query_only=ON`: the
board never creates or writes the database, and there is no approval button in
the page -- approving stays a CLI action.

Usage:
    python src/board/__main__.py [--db PATH] [--port 8765]
    python src/board/__main__.py --selftest
"""
from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))
import config  # noqa: E402

config.load()

from .approvals import render_approvals_page  # noqa: E402
from .detail import render_event_page  # noqa: E402
from .events import render_events_page  # noqa: E402
from .home import render_page  # noqa: E402
from .prs import render_prs_page  # noqa: E402
from .server import BoardHandler, BoardServer  # noqa: E402
from .spend import render_spend_page  # noqa: E402


def main(argv=None) -> int:
    from .__main__ import main as _main
    return _main(argv)


__all__ = [
    "render_page",
    "render_events_page",
    "render_spend_page",
    "render_approvals_page",
    "render_prs_page",
    "render_event_page",
    "BoardServer",
    "BoardHandler",
    "main",
]
