"""Page CSS and inline SSE script."""
from __future__ import annotations

_CSS = """
:root{
  --bg:#090d12; --panel:#101722; --panel2:#0d131c; --line:#1d2836; --line2:#253344;
  --ink:#e6edf3; --muted:#95a6b9; --dim:#73859a;
  --cyan:#4fd1c5; --blue:#58a6ff; --green:#3fb950; --amber:#e3b341; --red:#f85149;
  --accent:#4fd1c5; --ok:#3fb950; --warn:#e3b341; --bad:#f85149;
  --mono:"Cascadia Mono",Consolas,monospace;
}
*{box-sizing:border-box}
html{color-scheme:dark}
html,body{margin:0}
body{
  background:
    radial-gradient(1000px 560px at 6% -12%, rgba(79,209,197,.13), transparent 62%),
    radial-gradient(900px 520px at 98% -6%, rgba(88,166,255,.12), transparent 58%),
    radial-gradient(700px 480px at 60% 110%, rgba(124,92,255,.08), transparent 60%),
    var(--bg);
  color:var(--ink); font:14px/1.5 "Segoe UI","Microsoft YaHei",sans-serif;
  font-variant-numeric:tabular-nums; min-height:100vh;
}
body::before{
  content:"";position:fixed;inset:0;pointer-events:none;z-index:0;
  background-image:radial-gradient(rgba(255,255,255,.055) 1px, transparent 1px);
  background-size:26px 26px;
  -webkit-mask-image:linear-gradient(180deg, rgba(0,0,0,.9), transparent 72%);
  mask-image:linear-gradient(180deg, rgba(0,0,0,.9), transparent 72%);
}
a{color:var(--cyan);text-decoration:none}
a:hover{text-decoration:underline}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#22303f;border-radius:6px;border:2px solid var(--bg)}
::-webkit-scrollbar-thumb:hover{background:#2d3f52}

header{position:relative;z-index:1;display:flex;align-items:center;gap:18px;
  background:rgba(16,23,34,.82);backdrop-filter:blur(8px);
  padding:14px 28px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.brand{font-weight:700;letter-spacing:.22em;font-size:14px;color:#fff}
.pill{display:inline-flex;align-items:center;gap:8px;font-size:13px;color:#a9b8c9}
.dot{width:8px;height:8px;border-radius:50%;background:var(--green);
  box-shadow:0 0 10px rgba(63,185,80,.9);animation:pulse 2.4s ease-out infinite}
.dot.bad{background:var(--red);box-shadow:0 0 10px rgba(248,81,73,.85);
  animation:none}
@keyframes pulse{
  0%{box-shadow:0 0 0 0 rgba(63,185,80,.55),0 0 10px rgba(63,185,80,.9)}
  70%{box-shadow:0 0 0 9px rgba(63,185,80,0),0 0 10px rgba(63,185,80,.9)}
  100%{box-shadow:0 0 0 0 rgba(63,185,80,0),0 0 10px rgba(63,185,80,.9)}
}
header .right{margin-left:auto;font-size:12.5px;color:var(--dim)}
.sep{color:var(--line2)}

main{position:relative;z-index:1;max-width:1360px;margin:0 auto;padding:20px 24px 40px}

.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:16px;margin-bottom:18px}
.tile{position:relative;background:linear-gradient(180deg,#121b27,#0e151f);
  border:1px solid var(--line);border-radius:12px;padding:14px 16px 13px;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.04), 0 0 0 rgba(0,0,0,0);
  transition:box-shadow .25s ease, border-color .25s ease}
.tile:hover{border-color:rgba(79,209,197,.35);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.05), 0 0 26px rgba(79,209,197,.14)}
.tile-link{position:absolute;inset:0;border-radius:12px;z-index:1}
.tile-link:focus-visible{outline:2px solid var(--cyan);outline-offset:2px}
.tile .more{text-align:right;color:var(--dim);margin-top:6px}
.tile .merge-row{position:relative;z-index:2}
.tile .k{font-size:12px;letter-spacing:.1em;font-weight:600;color:var(--muted)}
.tile .v{font-size:31px;font-weight:700;line-height:1.15;letter-spacing:-.01em;
  margin-top:3px;font-family:var(--mono)}
.tile .u{font-size:13px;font-weight:500;color:var(--muted);letter-spacing:0;
  font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.tile .s{font-size:12.5px;color:#c4d0dd;margin-top:3px}
.tile .s.muted{color:var(--dim)}
.tile .s.ok{color:var(--green)}
.tile .progress{height:7px;border-radius:4px;background:#1a2431;
  margin:9px 0 7px;overflow:hidden}
.tile .progress>i{display:block;height:100%;border-radius:4px;
  background:linear-gradient(90deg,#2f6f9f,#58a6ff);
  box-shadow:0 0 12px rgba(88,166,255,.55)}
.t-target{box-shadow:inset 0 2px 0 rgba(227,179,65,.7), 0 0 24px rgba(227,179,65,.05)}
.t-target .v{color:var(--amber)}
.t-spend{box-shadow:inset 0 2px 0 rgba(88,166,255,.7), 0 0 24px rgba(88,166,255,.05)}
.t-spend .v{color:var(--blue)}
.t-approve{box-shadow:inset 0 2px 0 rgba(63,185,80,.7), 0 0 24px rgba(63,185,80,.05)}
.t-approve .v{color:var(--green)}
.t-approve .v.waiting{color:var(--amber)}
.t-merge{box-shadow:inset 0 2px 0 rgba(79,209,197,.7), 0 0 24px rgba(79,209,197,.05)}
.t-merge .v{color:var(--cyan)}
.tiles-head{display:flex;align-items:flex-start;justify-content:space-between;gap:10px}
.ring{flex:none;margin-top:2px}
.ring text{font-family:var(--mono);font-size:12px;fill:#e3b341}
.spark{display:block;width:100%;height:40px;margin-top:8px}

.grid{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:20px;
  align-items:start}
.panel{background:rgba(16,23,34,.86);border:1px solid var(--line);
  border-radius:12px;box-shadow:0 8px 30px rgba(0,0,0,.25)}
.panel h2{margin:0;padding:12px 16px 10px;font-size:12px;letter-spacing:.12em;
  font-weight:600;color:var(--muted);border-bottom:1px solid var(--line)}
.panel .body{padding:4px 16px 10px}
.panel-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;padding:12px 16px 10px;border-bottom:1px solid var(--line)}
.panel-head h2{padding:0;border-bottom:0}
.panel-more{font-size:12.5px;color:var(--cyan);white-space:nowrap}
#heatmap{margin-bottom:18px}
.heat-head{align-items:center}
.heat-nav{font-size:16px;line-height:1;color:var(--cyan);text-decoration:none;
  padding:2px 7px;border-radius:6px}
.heat-nav:hover{background:rgba(79,209,197,.12);text-decoration:none}
.heat-nav.disabled{color:var(--dim);opacity:.4;pointer-events:none}
.panel .body.heat-body{display:flex;align-items:flex-end;justify-content:space-between;
  gap:16px;padding:12px 16px;flex-wrap:wrap}
.heat-wrap{display:flex;flex-direction:column;gap:5px;flex:1;min-width:0}
.heat-cal{display:flex;gap:4px;align-items:flex-start}
.heat-days{display:grid;grid-template-rows:repeat(7,14px);gap:4px;font-size:11px;
  line-height:14px;color:var(--dim)}
.heat-day{display:block;width:12px;text-align:right}
.heat-grid{display:grid;grid-auto-flow:column;grid-template-rows:repeat(7,14px);
  grid-auto-columns:14px;gap:4px}
.heat-cell{display:block;width:14px;height:14px;border-radius:3px;background:#1b2532}
.heat-grid .heat-cell{width:auto}
.heat-cell.lv0{background:#1b2532}
.heat-cell.lv1{background:#0e4a52}
.heat-cell.lv2{background:#166f75}
.heat-cell.lv3{background:#2e9a96}
.heat-cell.lv4{background:#4fd1c5}
.heat-cell.blank{background:transparent}
.heat-cell.future{background:transparent;border:1px dashed #263241;box-sizing:border-box}
.heat-cell[title]:not([title=""]):hover{box-shadow:0 0 0 1px rgba(79,209,197,.65)}
.heat-side{display:flex;flex-direction:column;align-items:flex-end;gap:8px}
.heat-summary{font-size:12px;color:var(--muted);white-space:nowrap}
.heat-legend{display:flex;align-items:center;gap:4px;font-size:12px;
  color:var(--dim);white-space:nowrap}
.heat-legend .heat-cell{display:inline-block}
.ev-overview{padding:12px 16px 14px;display:flex;flex-direction:column;gap:12px}
.ev-status{display:flex;flex-direction:column;gap:6px}
.ev-status-bar{display:flex;height:16px;border-radius:4px;overflow:hidden;
  background:#1a2431}
.ev-status-seg{display:block;height:100%}
.ev-status-seg.merged{background:#8fa3b8}
.ev-status-seg.open{background:var(--amber)}
.ev-status-seg.closed{background:var(--muted)}
.ev-status-seg.fail{background:var(--red)}
.ev-status-seg.waiting{background:#f0a92e}
.ev-status-seg.other{background:#4a5a6b}
.ev-status-legend{font-size:12px;color:var(--dim)}
.ev-daily-wrap{display:flex;flex-direction:column;gap:4px}
.ev-daily-label{font-size:12px;color:var(--dim)}
.ev-daily{display:flex;align-items:flex-end;gap:3px;height:56px}
.ev-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end}
.ev-day-bar{display:block;width:100%;border-radius:2px 2px 0 0;
  background:var(--cyan);min-height:1px}
.ev-day-bar.zero{background:#1b2532}
.chips{display:flex;flex-wrap:wrap;gap:8px;padding:12px 16px 8px}
.chips a{font-size:12.5px;padding:3px 10px;border-radius:999px;
  border:1px solid var(--line2);color:var(--muted);text-decoration:none}
.chips a:hover{border-color:rgba(79,209,197,.45);color:#dce6f0;text-decoration:none}
.chips a.on{color:#061418;background:var(--cyan);border-color:var(--cyan);font-weight:600}
.spend-chips{padding:0}
.spend-tiles{margin-bottom:0;padding-top:8px}
.spend-chart{display:flex;flex-direction:column;gap:4px;padding:8px 0 4px}
.spend-bars{display:flex;align-items:flex-end;gap:2px;height:110px}
.spend-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end}
.spend-bar{display:block;width:100%;border-radius:2px 2px 0 0;background:#2f6f9f;min-height:1px}
.spend-bar.zero{background:#1b2532}
.spend-bar.today{background:var(--cyan);box-shadow:0 0 8px rgba(79,209,197,.5)}
.spend-axis{display:flex;gap:2px;height:14px;font-size:11px;color:var(--dim)}
.spend-tick{flex:1;min-width:0;white-space:nowrap;overflow:visible}
.spend-table{width:100%;border-collapse:collapse;font-size:13px;margin:6px 0}
.spend-table th{text-align:left;font-size:12px;font-weight:600;color:var(--muted);
  padding:6px 0;border-bottom:1px solid var(--line)}
.spend-table td{padding:7px 0;border-top:1px solid var(--line);color:#dce6f0}
.spend-table tr:first-child td{border-top:0}
.spend-table .num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums}
.spend-table th.num{font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.events-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:2px 16px 8px;font-size:12.5px;color:var(--dim);flex-wrap:wrap}
.events-meta{color:var(--dim)}
.pager{display:flex;gap:10px}
.pager a{color:var(--cyan)}
.pager .disabled{color:var(--dim)}
.pager-bottom{padding:4px 16px 12px;justify-content:flex-end}
aside{display:flex;flex-direction:column;gap:16px}

.row{display:grid;grid-template-columns:64px minmax(0,1fr) 56px minmax(0,1fr) 76px;
  gap:8px;align-items:baseline;padding:9px 0;border-top:1px solid var(--line);
  color:inherit;text-decoration:none}
.row:first-child{border-top:0}
.row:hover{background:rgba(255,255,255,.03)}
.badge{display:inline-block;padding:1px 7px;border-radius:3px;font-size:12px;
  font-weight:600;white-space:nowrap;text-align:center}
.badge.pr{color:var(--amber);background:rgba(227,179,65,.12);
  border:1px solid rgba(227,179,65,.35)}
.badge.wait{color:var(--amber);background:rgba(227,179,65,.14);
  border:1px solid rgba(227,179,65,.42)}
.badge.merged{color:#8fa3b8;background:rgba(143,163,184,.12);
  border:1px solid rgba(143,163,184,.25)}
.badge.closed{color:var(--muted);background:rgba(149,166,185,.10);
  border:1px solid rgba(149,166,185,.22)}
.badge.done{color:#a9b8c9;background:rgba(149,166,185,.12);
  border:1px solid rgba(149,166,185,.22)}
.badge.fail{color:var(--red);background:rgba(248,81,73,.12);
  border:1px solid rgba(248,81,73,.35)}
.badge.run{color:var(--blue);background:rgba(88,166,255,.12);
  border:1px solid rgba(88,166,255,.35)}
.title{font-size:13.5px;color:#dce6f0;display:-webkit-box;-webkit-box-orient:vertical;
  -webkit-line-clamp:2;overflow:hidden;white-space:normal;line-height:1.35}
.sub{font-size:12px;color:var(--dim);font-family:var(--mono);margin-top:1px}
.pr{font-size:12.5px;font-weight:600;color:var(--cyan);white-space:nowrap}
.when{font-size:12px;color:var(--dim);text-align:right;white-space:nowrap}

.dec-bar{display:flex;height:14px;border-radius:4px;overflow:hidden;
  background:#1a2431;margin:7px 0 8px}
.dec-seg{display:block;height:100%}
.dec-seg.auto{background:var(--muted)}
.dec-seg.human{background:var(--green)}
.dec-seg.reject{background:var(--red)}
.dec-legend{font-size:12px;color:var(--dim)}
.dec-more,.fail-more{display:block;text-align:right;margin-top:8px}
.fail-stat .v{font-size:31px;font-weight:700;line-height:1.15;color:var(--red);
  font-family:var(--mono);margin-top:3px}
.fail-recent{font-size:12.5px;color:var(--muted);margin-top:3px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.alarm{font-size:12.5px;padding:4px 0}
.alarm .t{color:var(--dim);font-size:12px}
.alarm.open .alarm-title{color:#ff9b94;font-weight:600}
.alarm.recovered .alarm-title{color:var(--muted)}
.alarm-state{color:var(--dim);font-size:12px;font-weight:400;margin-left:6px}
a.row{color:inherit;text-decoration:none}
a.row:hover{text-decoration:none}
.pr-age{font-size:12px;color:var(--dim);padding:2px 0 6px}
.pr-age.stale{color:var(--amber)}
.merge-row{display:flex;flex-wrap:wrap;gap:4px;align-items:baseline;
  padding:7px 0;border-top:1px solid var(--line);font-size:12.5px;
  color:inherit;text-decoration:none;overflow-wrap:anywhere}
.merge-row .what{color:var(--muted)}
.merge-row .wait{white-space:nowrap;font-weight:600;color:var(--amber)}
.empty{color:var(--muted);font-size:12.5px}
.empty-line{font-size:12px;line-height:1.4;margin:0;padding:0}
.empty-line.stale{color:var(--amber)}
.alarm-banner{padding:11px 16px;margin-bottom:20px;
  border:1px solid rgba(248,81,73,.45);border-radius:10px;
  background:rgba(248,81,73,.10);color:#ff9b94;font-size:13.5px;font-weight:600}
.foot{margin-top:18px;font-size:12px;color:var(--dim)}

.now{display:flex;align-items:center;gap:12px;padding:11px 16px;
  margin-bottom:16px;border:1px solid var(--line);border-radius:10px;
  background:rgba(16,23,34,.86);font-size:13.5px}
.need-line{font-size:12px;overflow-wrap:anywhere;margin-top:4px}
.need-hint{font-size:12px;color:var(--dim);margin-top:4px}
.need-line code,.need-hint code,.foot code{font-family:var(--mono);
  font-size:12px;color:var(--cyan)}

.back{margin:0 0 14px;font-size:13px}
.page-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;flex-wrap:wrap;margin:0 0 16px}
.page-head h1{margin:0;font-size:20px;font-weight:650}
.page-head .s{font-size:12.5px;color:var(--dim)}
.list-row{padding:9px 0;border-top:1px solid var(--line);font-size:13px;
  color:#dce6f0}
.list-row:first-child{border-top:0}
a.list-row{display:block;color:inherit;text-decoration:none}
a.list-row:hover{background:rgba(255,255,255,.03);text-decoration:none}
.list-row .row-main{overflow-wrap:anywhere}
.ev-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 16px}
.ev-head h1{margin:0;font-size:18px;font-weight:650}
.stack{display:flex;flex-direction:column;gap:16px}
.kv{display:grid;grid-template-columns:96px minmax(0,1fr);gap:10px;
  padding:5px 0;font-size:13px;align-items:baseline}
.kv .k{color:var(--muted)}
.kv .v{overflow-wrap:anywhere;min-width:0}
.dump{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;
  font:12.5px/1.55 "Segoe UI","Microsoft YaHei",sans-serif}
.files{margin:0;padding-left:18px;font-family:var(--mono);font-size:12px;
  overflow-wrap:anywhere}
.delivery{padding:8px 0;border-top:1px solid var(--line);font-size:12.5px}
.delivery:first-child{border-top:0}
.delivery .dmeta{color:var(--muted);font-size:12px;margin-bottom:2px}
.delivery .dbody{white-space:pre-wrap;overflow-wrap:anywhere}

@keyframes update-flash{
  0%{background-color:rgba(79,209,197,.08)}
  100%{background-color:transparent}
}
#main.flash{animation:update-flash .18s ease-out}
@media (prefers-reduced-motion: reduce){
  *{animation:none !important;transition:none !important}
}
"""

_SCRIPT = """<script>
(function () {
  function secs(iso) {
    var t = Date.parse(iso);
    if (isNaN(t)) return null;
    return Math.max(0, (Date.now() - t) / 1000);
  }
  function relText(s) {
    if (s < 60) return "刚刚";
    if (s < 3600) return Math.floor(s / 60) + " 分钟前";
    if (s < 86400) return Math.floor(s / 3600) + " 小时前";
    return Math.floor(s / 86400) + " 天前";
  }
  function tick() {
    var rels = document.querySelectorAll("[data-rel]");
    for (var i = 0; i < rels.length; i++) {
      var s = secs(rels[i].getAttribute("datetime"));
      if (s === null) continue;
      var el = rels[i].querySelector(".rel") || rels[i];
      el.textContent = relText(s);
    }
    var beats = document.querySelectorAll("[data-beat]");
    for (var j = 0; j < beats.length; j++) {
      var bs = secs(beats[j].getAttribute("data-beat"));
      if (bs === null) continue;
      beats[j].textContent = bs < 60 ? Math.round(bs) + " 秒"
        : bs < 3600 ? (bs / 60).toFixed(1) + " 分钟"
        : (bs / 3600).toFixed(1) + " 小时";
    }
    var oks = document.querySelectorAll("[data-ok-age]");
    for (var k = 0; k < oks.length; k++) {
      var os = secs(oks[k].getAttribute("data-ok-age"));
      if (os === null) continue;
      oks[k].textContent = os < 90 ? os.toFixed(0) + " 秒前"
        : os < 5400 ? (os / 60).toFixed(0) + " 分钟前"
        : (os / 3600).toFixed(1) + " 小时前";
    }
    var sines = document.querySelectorAll("[data-since]");
    for (var m = 0; m < sines.length; m++) {
      var ss = secs(sines[m].getAttribute("data-since"));
      if (ss === null) continue;
      sines[m].textContent = ss < 60 ? "已 " + Math.floor(ss) + " 秒"
        : ss < 3600 ? "已 " + Math.floor(ss / 60) + " 分钟"
        : "已 " + Math.floor(ss / 3600) + " 小时";
    }
    var fets = document.querySelectorAll("[data-fetched]");
    for (var p = 0; p < fets.length; p++) {
      var fs = secs(fets[p].getAttribute("data-fetched"));
      if (fs === null) continue;
      var el = fets[p].querySelector(".pr-age-text");
      if (el) el.textContent = relText(fs) + (fs > 900 ? " · 可能已旧" : "");
      fets[p].classList.toggle("stale", fs > 900);
    }
  }
  tick();
  setInterval(tick, 1000);
  if (!window.EventSource) return;
  var es = new EventSource("/events");
  es.onmessage = function () {
    fetch("/", { cache: "no-store" }).then(function (r) { return r.text(); }).then(function (t) {
      var doc = new DOMParser().parseFromString(t, "text/html");
      ["hdr", "main"].forEach(function (id) {
        var fresh = doc.getElementById(id);
        var cur = document.getElementById(id);
        if (fresh && cur) cur.innerHTML = fresh.innerHTML;
      });
      var mainEl = document.getElementById("main");
      if (mainEl) {
        mainEl.classList.remove("flash");
        void mainEl.offsetWidth;
        mainEl.classList.add("flash");
        setTimeout(function () { mainEl.classList.remove("flash"); }, 200);
      }
      tick();
    }).catch(function () {});
  };
})();
</script>"""

