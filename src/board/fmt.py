"""Pure formatting helpers: timestamps, relative time, CNY display."""
from __future__ import annotations

import math
import os
import re
from datetime import datetime, timezone

def _parse_ts(raw) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _short_local(dt: datetime) -> str:
    return dt.astimezone().strftime("%m-%d %H:%M")


def _relative_time(dt: datetime) -> str:
    seconds = (datetime.now(timezone.utc) - dt).total_seconds()
    if seconds < 60:
        return "刚刚"
    if seconds < 3600:
        return f"{int(seconds // 60)} 分钟前"
    if seconds < 86400:
        return f"{int(seconds // 3600)} 小时前"
    return f"{int(seconds // 86400)} 天前"


def _clip(text: str, limit: int) -> str:
    """One-line text clipped with an ellipsis; never multi-line."""
    flat = " ".join(str(text).split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


DEFAULT_USD_CNY = 7.2


def _usd_cny_rate() -> float:
    """USD→CNY display rate from WICK_USD_CNY; invalid values fall back to 7.2."""
    raw = os.environ.get("WICK_USD_CNY")
    if raw is None or not str(raw).strip():
        return DEFAULT_USD_CNY
    try:
        rate = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_USD_CNY
    if not math.isfinite(rate) or rate <= 0:
        return DEFAULT_USD_CNY
    return rate


def _cny(usd: float, rate: float | None = None) -> str:
    if rate is None:
        rate = _usd_cny_rate()
    return f"¥{float(usd or 0) * rate:.2f}"


def _split_label(line: str) -> tuple[str, str]:
    parts = line.split(None, 1)
    if len(parts) == 2:
        return parts[0], parts[1]
    return (parts[0], "") if parts else ("", "")


_HTTP_URL = re.compile(r"^https?://[^\s]+$")


def _http_url(value) -> str | None:
    url = str(value or "").strip()
    if url and _HTTP_URL.match(url):
        return url
    return None


def _local_time(raw) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    ts = _parse_ts(text)
    if ts is None:
        return text
    return ts.astimezone().strftime("%Y-%m-%d %H:%M:%S")
