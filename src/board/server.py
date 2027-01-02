"""HTTP server, routes and SSE `/events` stream."""
from __future__ import annotations

import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .approvals import render_approvals_page
from .data import (
    BIND_HOST,
    DEFAULT_DB,
    SSE_HEARTBEAT_SECONDS,
    SSE_POLL_SECONDS,
    _state_fingerprint,
    connect_ro,
)
from .detail import render_event_page
from .events import EVENT_FILTER_KEYS, render_events_page
from .home import render_page
from .outbox_page import render_outbox_page
from .prs import render_prs_page
from .spend import render_spend_page

class BoardHandler(BaseHTTPRequestHandler):
    server_version = "wick-board/1"

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        path = parts.path
        if path == "/events":
            params = parse_qs(parts.query)
            accept = self.headers.get("Accept", "")
            # /events is both the SSE stream and the events page. A query
            # string or a browser navigation (Accept: text/html) asks for the
            # page; EventSource and the SSE selftest send neither.
            if params or "text/html" in accept:
                raw_st = (params.get("st") or ["all"])[0]
                st = raw_st if raw_st in EVENT_FILTER_KEYS else "all"
                raw_page = (params.get("page") or ["1"])[0]
                try:
                    page_no = int(raw_page)
                except (TypeError, ValueError):
                    page_no = 1
                if page_no < 1:
                    page_no = 1
                page = render_events_page(
                    getattr(self.server, "db_path", DEFAULT_DB), st, page_no)
                self._send_html(page)
            else:
                self._serve_events()
            return
        if path == "/event":
            params = parse_qs(parts.query)
            raw_id = (params.get("id") or [""])[0]
            try:
                event_id = int(raw_id)
            except (TypeError, ValueError):
                self.send_error(404, "not found")
                return
            raw_from = (params.get("from") or [""])[0]
            from_st = raw_from if raw_from in EVENT_FILTER_KEYS else None
            page = render_event_page(
                getattr(self.server, "db_path", DEFAULT_DB), event_id,
                from_st)
            if page is None:
                self.send_error(404, "not found")
                return
            self._send_html(page)
            return
        if path == "/approvals":
            page = render_approvals_page(
                getattr(self.server, "db_path", DEFAULT_DB))
            self._send_html(page)
            return
        if path == "/prs":
            page = render_prs_page(getattr(self.server, "db_path", DEFAULT_DB))
            self._send_html(page)
            return
        if path == "/outbox":
            params = parse_qs(parts.query)
            raw_st = (params.get("st") or ["all"])[0]
            raw_page = (params.get("page") or ["1"])[0]
            try:
                page_no = int(raw_page)
            except (TypeError, ValueError):
                page_no = 1
            if page_no < 1:
                page_no = 1
            page = render_outbox_page(
                getattr(self.server, "db_path", DEFAULT_DB), raw_st, page_no)
            self._send_html(page)
            return
        if path == "/spend":
            params = parse_qs(parts.query)
            raw_days = (params.get("days") or ["30"])[0]
            try:
                days = int(raw_days)
            except (TypeError, ValueError):
                days = 30
            if days not in (7, 30, 90):
                days = 30
            page = render_spend_page(
                getattr(self.server, "db_path", DEFAULT_DB), days)
            self._send_html(page)
            return
        if path not in ("/", ""):
            self.send_error(404, "not found")
            return
        params = parse_qs(parts.query)
        raw_month = (params.get("m") or [None])[0]
        page = render_page(getattr(self.server, "db_path", DEFAULT_DB),
                           raw_month)
        self._send_html(page)

    def _send_html(self, page: str) -> None:
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_events(self) -> None:
        """SSE stream: `data: reload` only when the visible state changes.

        Heartbeat and lease writes touch meta/worker_leases, which are not in
        the fingerprint, so an idle worker no longer reloads the page every 5s.
        """
        db_path = getattr(self.server, "db_path", DEFAULT_DB)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        self.close_connection = True
        conn = None
        last_fp = None
        last_ping = time.monotonic()
        try:
            # Snapshot before saying "connected" so a write the client makes
            # after reading that line cannot be folded into the baseline.
            conn = connect_ro(db_path)
            last_fp = _state_fingerprint(conn) if conn is not None else None
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                if conn is None:
                    conn = connect_ro(db_path)
                    if conn is not None:
                        last_fp = _state_fingerprint(conn)
                else:
                    fp = _state_fingerprint(conn)
                    if fp != last_fp:
                        last_fp = fp
                        self.wfile.write(b"data: reload\n\n")
                        self.wfile.flush()
                if time.monotonic() - last_ping >= SSE_HEARTBEAT_SECONDS:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()
                time.sleep(SSE_POLL_SECONDS)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            if conn is not None:
                conn.close()


class BoardServer(ThreadingHTTPServer):
    """Loopback-only HTTP server; sqlite reads happen per request."""

    def __init__(self, db_path: Path | str, port: int):
        self.db_path = Path(db_path)
        super().__init__((BIND_HOST, int(port)), BoardHandler)

