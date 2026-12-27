"""`/event?id=` detail page."""
from __future__ import annotations

import html
from pathlib import Path

from .data import _PR_NUMBER, _detail, _pr_state_data, _pr_url, _query, connect_ro
from .fmt import _cny, _http_url, _local_time, _parse_ts
from .theme import _CSS
from .widgets import _back_button_html, _event_badge

def _kv_html(label: str, value_html: str) -> str:
    if not value_html:
        return ""
    return (f'<div class="kv"><span class="k">{html.escape(label)}</span>'
            f'<span class="v">{value_html}</span></div>')


def _kv(label: str, value) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    return _kv_html(label, html.escape(text))


_SOURCE_TYPE_LABELS = {
    "github_issue": "GitHub issue",
    "manual": "手动",
    "self_alarm": "自检告警",
    "followup": "跟进",
}
_EVENT_STATUS_LABELS = {
    "done": "已完成",
    "failed": "失败",
    "running": "进行中",
    "pending": "待处理",
}
_APPROVAL_STATUS_LABELS = {
    "approved": "已批准",
    "rejected": "已驳回",
    "waiting": "等你批",
}


def _label(mapping: dict, value) -> str:
    raw = str(value or "").strip()
    return mapping.get(raw, raw)


def _detail_section(title: str, body: str) -> str:
    if not body:
        return ""
    return (f'<section class="panel"><h2>{html.escape(title)}</h2>'
            f'<div class="body">{body}</div></section>')


def _event_detail_html(conn: sqlite3.Connection | None, event_id: int) -> str | None:
    rows = _query(conn, "SELECT * FROM events WHERE id = ?", (event_id,))
    if not rows:
        return None
    row = rows[0]
    payload = _detail(row["payload"])
    approvals = _query(
        conn,
        "SELECT id, action, status, detail, decided_at, executed_at "
        "FROM approvals WHERE event_id = ? ORDER BY id DESC",
        (event_id,),
    )
    appr_pairs = [(str(a["status"]), _detail(a["detail"])) for a in approvals]
    pr_states, _fetched_at = _pr_state_data(conn)
    badge_text, badge_cls = _event_badge(str(row["status"]), appr_pairs, pr_states)
    latest = approvals[0] if approvals else None
    adetail = _detail(latest["detail"]) if latest is not None else {}

    pr_url = None
    for a in approvals:
        pr_url = _pr_url(_detail(a["detail"]))
        if pr_url:
            break

    number = payload.get("number")
    title = str(payload.get("title") or "").strip() or str(row["source_id"])
    heading = f"#{number} {title}" if number is not None else title
    pr_link = ""
    if pr_url:
        match = _PR_NUMBER.search(pr_url)
        label = f"PR #{match.group(1)}" if match else "PR"
        safe = html.escape(pr_url, quote=True)
        pr_link = (f'<a class="pr" href="{safe}" title="{safe}" '
                   f'rel="noopener">{html.escape(label)}</a>')
    head = (
        '<div class="ev-head">'
        f'<h1>{html.escape(heading)}</h1>'
        f'<span class="badge {badge_cls}">{html.escape(badge_text)}</span>'
        f'{pr_link}</div>'
    )

    basic = [
        _kv("事件", f"#{row['id']}"),
        _kv("来源类型", _label(_SOURCE_TYPE_LABELS, row["source_type"])),
        _kv("来源", row["source_id"]),
        _kv("状态", _label(_EVENT_STATUS_LABELS, row["status"])),
        _kv("尝试次数", row["attempts"]),
        _kv("创建", _local_time(row["created_at"])),
        _kv("更新", _local_time(row["updated_at"])),
    ]
    cost_bits = []
    if row["cost_usd"] is not None:
        usd = float(row["cost_usd"])
        cost_bits.append(f"{_cny(usd)}（≈ ${usd:.2f}）")
    if row["api_calls"] is not None:
        cost_bits.append(f"{int(row['api_calls'])} 次调用")
    if row["total_tokens"] is not None:
        cost_bits.append(f"{int(row['total_tokens'])} tokens")
    if cost_bits:
        basic.append(_kv_html("花费 / 用量", html.escape(" · ".join(cost_bits))))
    basic_section = _detail_section("基本", "\n".join(x for x in basic if x))

    approval_body = ""
    if latest is not None:
        a_items = [
            _kv("审批", f"#{latest['id']}"),
            _kv("动作", latest["action"]),
            _kv("状态", _label(_APPROVAL_STATUS_LABELS, latest["status"])),
        ]
        risk = str(adetail.get("risk") or "").strip()
        risk_reason = str(adetail.get("risk_reason") or "").strip()
        risk_text = " · ".join(x for x in (risk, risk_reason) if x)
        if risk_text:
            a_items.append(_kv("判定", risk_text))
        reviewer = adetail.get("reviewer")
        if isinstance(reviewer, dict):
            review_text = " · ".join(
                str(x).strip() for x in
                (reviewer.get("decision"), reviewer.get("reason"))
                if x is not None and str(x).strip()
            )
            if review_text:
                a_items.append(_kv("复核", review_text))
        elif reviewer:
            a_items.append(_kv("复核", reviewer))
        a_items.append(_kv("自检", adetail.get("checks")))
        a_items.append(_kv("决定于", _local_time(latest["decided_at"])))
        a_items.append(_kv("执行于", _local_time(latest["executed_at"])))
        approval_body = _detail_section(
            "判定与审批", "\n".join(x for x in a_items if x))

    change_items = []
    files = adetail.get("files")
    if isinstance(files, (list, tuple)) and files:
        lis = "".join(f"<li>{html.escape(str(f))}</li>" for f in files)
        change_items.append(_kv_html("文件", f'<ul class="files">{lis}</ul>'))
    elif files:
        change_items.append(_kv("文件", files))
    for key, label in (("diff", "改动"), ("commit", "提交"),
                       ("pr_title", "PR 标题"), ("branch", "分支")):
        change_items.append(_kv(label, adetail.get(key)))
    url = adetail.get("url")
    if url:
        http = _http_url(url)
        if http:
            safe = html.escape(http, quote=True)
            change_items.append(_kv_html(
                "链接", f'<a href="{safe}" rel="noopener">{html.escape(http)}</a>'))
        else:
            change_items.append(_kv("链接", url))
    change_section = _detail_section(
        "改动", "\n".join(x for x in change_items if x))

    summary = adetail.get("summary")
    summary_text = str(summary or "").strip()
    summary_section = _detail_section(
        "摘要",
        f'<pre class="dump">{html.escape(str(summary or ""))}</pre>'
        if summary_text else "")

    deliveries = _query(
        conn,
        "SELECT body, status, created_at, sent_at FROM deliveries "
        "WHERE event_id = ? ORDER BY id DESC LIMIT 5",
        (event_id,),
    )
    delivery_rows = []
    for d in deliveries:
        body = str(d["body"] or "")
        if len(body) > 200:
            body = body[:200] + "…"
        when = _local_time(d["sent_at"] or d["created_at"])
        meta = str(d["status"])
        if when:
            meta = f"{meta} · {when}"
        delivery_rows.append(
            '<div class="delivery">'
            f'<div class="dmeta">{html.escape(meta)}</div>'
            f'<div class="dbody">{html.escape(body)}</div>'
            "</div>"
        )
    delivery_section = _detail_section("投递", "\n".join(delivery_rows))

    issue_url = _http_url(payload.get("url"))
    source_section = ""
    if issue_url:
        safe = html.escape(issue_url, quote=True)
        source_section = _detail_section(
            "原文",
            f'<div class="kv"><span class="v">'
            f'<a href="{safe}" rel="noopener">{html.escape(issue_url)}</a>'
            f'</span></div>')

    error = str(row["error"] or "").strip()
    error_section = _detail_section(
        "错误",
        f'<pre class="dump">{html.escape(str(row["error"]))}</pre>'
        if error else "")

    sections = "\n".join(x for x in (
        basic_section, approval_body, change_section, summary_section,
        delivery_section, source_section, error_section,
    ) if x)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>wick · 事件 #{row['id']}</title>
<style>{_CSS}</style>
</head>
<body>
<main>
<p class="back">{_back_button_html()}</p>
{head}
<div class="stack">
{sections}
</div>
</main>
</body>
</html>
"""


def render_event_page(db_path: Path | str, event_id: int) -> str | None:
    path = Path(db_path)
    conn = connect_ro(path)
    try:
        return _event_detail_html(conn, event_id)
    finally:
        if conn is not None:
            conn.close()
