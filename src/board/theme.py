"""Page CSS and inline SSE script."""
from __future__ import annotations

_CSS = """
:root{
  --bg:#08090a; --panel:#0f1011; --panel2:#191a1b; --hover:#28282c;
  --line:rgba(255,255,255,.08); --line2:rgba(255,255,255,.05);
  --ink:#f7f8f8; --ink2:#d0d6e0; --muted:#8a8f98; --dim:#62666d;
  --accent:#7170ff; --accent-hover:#828fff;
  --ok:#10b981; --warn:#c69026; --bad:#e5534b; --blue:#58a6ff;
  --mono:"Cascadia Mono",Consolas,monospace;
}
*{box-sizing:border-box}
html{color-scheme:dark}
html,body{margin:0}
body{
  background:
    radial-gradient(1000px 560px at 6% -12%, rgba(113,112,255,.10), transparent 62%),
    radial-gradient(900px 520px at 98% -6%, rgba(113,112,255,.06), transparent 58%),
    radial-gradient(700px 480px at 60% 110%, rgba(113,112,255,.05), transparent 60%),
    var(--bg);
  color:var(--ink); font:14px/1.5 "Segoe UI","Microsoft YaHei",sans-serif;
  font-variant-numeric:tabular-nums; min-height:100vh;
}
body::before{
  content:"";position:fixed;inset:0;pointer-events:none;z-index:0;
  background-image:radial-gradient(rgba(255,255,255,.03) 1px, transparent 1px);
  background-size:26px 26px;
  -webkit-mask-image:linear-gradient(180deg, rgba(0,0,0,.9), transparent 72%);
  mask-image:linear-gradient(180deg, rgba(0,0,0,.9), transparent 72%);
}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#28282c;border-radius:6px;border:2px solid var(--bg)}
::-webkit-scrollbar-thumb:hover{background:#35353a}

header{position:relative;z-index:1;display:flex;align-items:center;gap:18px;
  background:rgba(15,16,17,.82);backdrop-filter:blur(8px);
  padding:14px 28px;border-bottom:1px solid var(--line);flex-wrap:wrap}
.brand{font-weight:700;letter-spacing:.22em;font-size:14px;color:var(--ink)}
.pill{display:inline-flex;align-items:center;gap:8px;font-size:13px;color:var(--muted)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--ok);
  box-shadow:0 0 8px rgba(16,185,129,.7);animation:pulse 2.4s ease-out infinite}
.dot.bad{background:var(--bad);box-shadow:0 0 8px rgba(229,83,75,.7);
  animation:none}
@keyframes pulse{
  0%{box-shadow:0 0 0 0 rgba(16,185,129,.45), 0 0 8px rgba(16,185,129,.7)}
  70%{box-shadow:0 0 0 9px rgba(16,185,129,0), 0 0 8px rgba(16,185,129,.7)}
  100%{box-shadow:0 0 0 0 rgba(16,185,129,0), 0 0 8px rgba(16,185,129,.7)}
}
header .right{margin-left:auto;font-size:12.5px;color:var(--dim)}
.sep{color:var(--line2)}

main{position:relative;z-index:1;max-width:1360px;margin:0 auto;padding:20px 24px 40px}
main.ev-main{max-width:980px}

.tiles{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin-bottom:18px}
.tile{position:relative;background:rgba(255,255,255,.03);
  border:1px solid var(--line);border-radius:12px;padding:14px 16px 13px;
  display:flex;flex-direction:column;
  transition:border-color .25s ease}
.tile:hover{border-color:rgba(255,255,255,.14)}
.tile-link{position:absolute;inset:0;border-radius:12px;z-index:1}
.tile-link:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.tile .merge-row{position:relative;z-index:2}
.tile .k{font-size:12px;letter-spacing:.1em;font-weight:600;color:var(--muted)}
.tile .v{font-size:31px;font-weight:700;line-height:1.15;letter-spacing:-.01em;
  margin-top:3px;font-family:var(--mono)}
.tile .u{font-size:13px;font-weight:500;color:var(--muted);letter-spacing:0;
  font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.tile .s{font-size:12.5px;color:var(--ink2);margin-top:3px}
.tile .s.muted{color:var(--muted)}
.tile .s.ok{color:var(--ok)}
.tile .more{text-align:right;color:var(--dim);margin-top:auto;padding-top:6px}
.tile .progress{height:7px;border-radius:4px;background:rgba(255,255,255,.06);
  margin:9px 0 7px;overflow:hidden}
.tile .progress>i{display:block;height:100%;border-radius:4px;
  background:linear-gradient(90deg,#5e5ad6,var(--accent))}
.t-spend{background:rgba(113,112,255,.10);border-color:rgba(113,112,255,.28);
  box-shadow:inset 0 2px 0 var(--accent)}
.t-spend .v{color:var(--accent)}
.t-merge{background:rgba(88,166,255,.09);border-color:rgba(88,166,255,.25);
  box-shadow:inset 0 2px 0 var(--blue)}
.t-merge.waiting{background:rgba(198,144,38,.10);
  border-color:rgba(198,144,38,.30);box-shadow:inset 0 2px 0 var(--warn)}
.t-merge .v{color:var(--blue)}
.t-merge.waiting .v{color:var(--warn)}
.spark{display:block;width:100%;height:40px;margin-top:2px}
.spark-label{font-size:11px;color:var(--dim);margin-top:8px;line-height:1}

.grid{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:20px;
  align-items:start}
.panel{background:var(--panel);border:1px solid var(--line);
  border-radius:12px}
.panel h2{margin:0;padding:12px 16px 10px;font-size:12px;letter-spacing:.12em;
  font-weight:600;color:var(--muted);border-bottom:1px solid var(--line)}
.panel .body{padding:4px 16px 10px}
.panel-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;padding:12px 16px 10px;border-bottom:1px solid var(--line)}
.panel-head h2{padding:0;border-bottom:0}
.panel-more{font-size:12.5px;color:var(--accent);white-space:nowrap}
#heatmap{margin-bottom:18px}
.heat-head{align-items:center}
.btn{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;line-height:1.3;
  padding:4px 11px;border-radius:999px;border:1px solid var(--line);
  background:rgba(255,255,255,.02);color:var(--ink2);text-decoration:none}
.btn:hover{border-color:rgba(255,255,255,.16);color:var(--ink);text-decoration:none}
.btn.disabled{color:var(--dim);opacity:.5;pointer-events:none}
.panel .body.heat-body{display:flex;align-items:flex-end;justify-content:space-between;
  gap:16px;padding:12px 16px;flex-wrap:wrap}
.heat-wrap{display:flex;flex-direction:column;gap:6px;flex:1;min-width:0}
.heat-cal{display:flex;flex-direction:column;gap:4px;min-width:0}
.heat-months{display:grid;grid-template-columns:repeat(var(--weeks),minmax(0,1fr));
  gap:3px;margin-left:20px;font-size:11px;line-height:1;color:var(--dim);min-width:0}
.heat-month{white-space:nowrap;overflow:visible}
.heat-body-row{display:flex;gap:6px;min-width:0}
.heat-weekdays{display:grid;grid-template-rows:repeat(7,minmax(0,1fr));
  gap:3px;width:14px;flex:none;font-size:11px;line-height:1;color:var(--dim)}
.heat-weekdays span{display:flex;align-items:center;justify-content:center}
.heat-grid{display:grid;grid-auto-flow:column;
  grid-template-rows:repeat(7,minmax(0,1fr));
  grid-auto-columns:minmax(0,1fr);gap:3px;min-width:0;flex:1}
.heat-cell{display:block;width:14px;height:14px;border-radius:3px;background:#161b22}
.heat-grid .heat-cell{width:auto;height:auto;min-width:0;aspect-ratio:1}
.heat-cell.lv0{background:#161b22}
.heat-cell.lv1{background:#0e4429}
.heat-cell.lv2{background:#006d32}
.heat-cell.lv3{background:#26a641}
.heat-cell.lv4{background:#39d353}
.heat-cell.blank{background:transparent}
.heat-cell.future{background:transparent;border:1px dashed rgba(255,255,255,.08);
  box-sizing:border-box}
.heat-cell[title]:not([title=""]):hover{box-shadow:0 0 0 1px rgba(57,211,83,.65)}
.heat-since{font-size:11px;color:var(--dim);line-height:1}
.heat-side{display:flex;flex-direction:column;align-items:flex-end;gap:8px;flex:none}
.heat-summary{font-size:12px;color:var(--muted);white-space:nowrap}
.heat-legend{display:flex;align-items:center;gap:4px;font-size:12px;
  color:var(--dim);white-space:nowrap}
.heat-legend .heat-cell{display:inline-block}
.ev-overview{padding:12px 16px 14px;display:flex;flex-direction:column;gap:12px}
.ev-status{display:flex;flex-direction:column;gap:6px}
.ev-status-bar{display:flex;height:16px;border-radius:4px;overflow:hidden;
  background:rgba(255,255,255,.06)}
.ev-status-seg{display:block;height:100%}
.ev-status-seg.merged{background:#8a8f98}
.ev-status-seg.open{background:var(--warn)}
.ev-status-seg.closed{background:var(--muted)}
.ev-status-seg.fail{background:var(--bad)}
.ev-status-seg.waiting{background:#de9a2e}
.ev-status-seg.other{background:#4a4f57}
.ev-status-legend{font-size:12px;color:var(--dim)}
.ev-daily-wrap{display:flex;flex-direction:column;gap:4px}
.ev-daily-label{font-size:12px;color:var(--dim)}
.ev-daily{display:flex;align-items:flex-end;gap:3px;height:56px}
.ev-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end}
.ev-day-bar{display:block;width:100%;border-radius:2px 2px 0 0;
  background:var(--accent);min-height:1px}
.ev-day-bar.zero{background:#1a1b20}
.chips{display:flex;flex-wrap:wrap;gap:8px;padding:12px 16px 8px}
.chips a{font-size:12.5px;padding:3px 10px;border-radius:999px;
  border:1px solid var(--line);color:var(--muted);text-decoration:none}
.chips a:hover{border-color:rgba(113,112,255,.45);color:var(--ink);text-decoration:none}
.chips a.on{color:#fff;background:var(--accent);border-color:var(--accent);font-weight:600}
.spend-top{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.spend-chips{padding:0}
.spend-range{font-size:12.5px;color:var(--muted);white-space:nowrap}
.spend-tiles{margin-bottom:0;padding-top:8px;
  grid-template-columns:repeat(4,minmax(0,1fr))}
.spend-tiles .t-spend{background:rgba(255,255,255,.03);
  border-color:var(--line);box-shadow:none}
.spend-tiles .t-spend .v{color:var(--accent)}
.spend-chart{display:flex;flex-direction:column;gap:4px;padding:8px 0 4px}
.spend-plot{display:flex;gap:8px;align-items:stretch}
.spend-yaxis{display:flex;flex-direction:column;justify-content:space-between;
  align-items:flex-end;font-size:11px;line-height:1;color:var(--dim);
  flex:none;min-width:42px;padding-bottom:1px}
.spend-ymax{font-family:var(--mono);white-space:nowrap}
.spend-yunit{color:var(--dim)}
.spend-bars-wrap{flex:1;min-width:0}
.spend-bars{display:flex;align-items:flex-end;gap:2px;height:118px;
  padding-top:14px;box-sizing:border-box}
.spend-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end;
  position:relative}
.spend-peak{position:absolute;top:-14px;left:0;right:0;text-align:center;
  font-size:11px;line-height:1;color:var(--ink2);white-space:nowrap;
  font-family:var(--mono)}
.spend-bar{display:block;width:100%;border-radius:2px 2px 0 0;background:#4d4bb0;min-height:1px}
.spend-bar.zero{background:#1a1b20}
.spend-bar.today{background:var(--accent)}
.spend-axis{display:flex;gap:2px;height:14px;font-size:11px;color:var(--dim)}
.spend-tick{flex:1;min-width:0;white-space:nowrap;overflow:visible}
.spend-note{margin:4px 0 2px;font-size:12px;color:var(--dim)}
.spend-top-row{display:grid;grid-template-columns:26px 78px 56px minmax(0,1fr);
  gap:8px;align-items:baseline;padding:8px 0;border-top:1px solid var(--line);
  color:inherit;text-decoration:none;font-size:13px}
.spend-top-row:first-child{border-top:0}
a.spend-top-row:hover{background:rgba(255,255,255,.03);text-decoration:none}
.spend-rank{font-size:12px;color:var(--dim);font-family:var(--mono)}
.spend-top-cost{font-family:var(--mono);color:var(--accent);white-space:nowrap}
.spend-top-issue{font-family:var(--mono);font-size:12px;color:var(--muted);
  white-space:nowrap}
.spend-top-title{min-width:0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;color:var(--ink2)}
.spend-table{width:100%;border-collapse:collapse;font-size:13px;margin:6px 0}
.spend-table th{text-align:left;font-size:12px;font-weight:600;color:var(--muted);
  padding:6px 0;border-bottom:1px solid var(--line)}
.spend-table td{padding:7px 0;border-top:1px solid var(--line);color:var(--ink2)}
.spend-table tr:first-child td{border-top:0}
.spend-table .num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums}
.spend-table th.num{font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.events-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:2px 16px 8px;font-size:12.5px;color:var(--dim);flex-wrap:wrap}
.events-meta{color:var(--dim)}
.pager{display:flex;gap:8px}
.pager .btn{color:var(--ink2)}
.pager .disabled{color:var(--dim)}
.pager-bottom{padding:4px 16px 12px;justify-content:flex-end}
aside{display:flex;flex-direction:column;gap:16px}

.row{display:grid;grid-template-columns:64px minmax(0,1fr) 72px minmax(0,1fr) 76px;
  gap:8px;align-items:baseline;padding:9px 0;border-top:1px solid var(--line);
  color:inherit;text-decoration:none}
.row:first-child{border-top:0}
.row:hover{background:rgba(255,255,255,.03)}
.badge{box-sizing:border-box;display:inline-flex;align-items:center;justify-content:center;
  height:20px;padding:0 6px;min-width:58px;text-align:center;font-size:12px;font-weight:600;
  border-radius:4px;white-space:nowrap}
.row .badge{width:100%}
.badge.pr{color:var(--warn);background:rgba(198,144,38,.12);
  border:1px solid rgba(198,144,38,.35)}
.badge.wait{color:var(--warn);background:rgba(198,144,38,.14);
  border:1px solid rgba(198,144,38,.42)}
.badge.merged{color:#b0b6c3;background:rgba(176,182,195,.10);
  border:1px solid rgba(176,182,195,.22)}
.badge.closed{color:var(--muted);background:rgba(138,143,152,.10);
  border:1px solid rgba(138,143,152,.22)}
.badge.done{color:var(--ink2);background:rgba(208,214,224,.08);
  border:1px solid rgba(208,214,224,.18)}
.badge.fail{color:var(--bad);background:rgba(229,83,75,.12);
  border:1px solid rgba(229,83,75,.35)}
.badge.run{color:var(--accent);background:rgba(113,112,255,.12);
  border:1px solid rgba(113,112,255,.35)}
.title{font-size:13.5px;color:var(--ink2);display:-webkit-box;-webkit-box-orient:vertical;
  -webkit-line-clamp:2;overflow:hidden;white-space:normal;line-height:1.35}
.sub{font-size:12px;color:var(--dim);font-family:var(--mono);margin-top:1px}
.pr{font-size:12.5px;font-weight:600;color:var(--accent);white-space:nowrap}
.row .pr{width:72px;text-align:right}
.when{font-size:12px;color:var(--dim);text-align:right;white-space:nowrap}

.dec-bar{display:flex;height:14px;border-radius:4px;overflow:hidden;
  background:rgba(255,255,255,.06);margin:7px 0 8px}
.dec-seg{display:block;height:100%}
.dec-seg.auto{background:var(--muted)}
.dec-seg.human{background:var(--ok)}
.dec-seg.reject{background:var(--bad)}
.dec-legend{font-size:12px;color:var(--dim)}
.dec-key{display:inline-flex;align-items:center;gap:4px}
.dec-swatch{display:inline-block;width:8px;height:8px;border-radius:2px;flex:none}
.dec-swatch.auto{background:var(--muted)}
.dec-swatch.human{background:var(--ok)}
.dec-swatch.reject{background:var(--bad)}
.dec-more,.fail-more{display:block;text-align:right;margin-top:8px}
.fail-stat .v{font-size:31px;font-weight:700;line-height:1.15;color:var(--bad);
  font-family:var(--mono);margin-top:3px}
.fail-recent{font-size:12.5px;color:var(--muted);margin-top:3px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.alarm{font-size:12.5px;padding:4px 0}
.alarm .t{color:var(--dim);font-size:12px}
.alarm.open{background:rgba(229,83,75,.10);border:1px solid rgba(229,83,75,.45);
  border-radius:8px;padding:8px 10px;margin:4px 0}
.alarm.open .alarm-title{color:#f08a84;font-weight:600}
.alarm.recovered{color:var(--dim);font-size:12px;padding:4px 0}
.alarm.recovered .alarm-line{white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis}
.alarm-state{color:var(--dim);font-size:12px;font-weight:400}
a.row{color:inherit;text-decoration:none}
a.row:hover{text-decoration:none}
.pr-age{font-size:12px;color:var(--dim);padding:2px 0 6px}
.pr-age.stale{color:var(--warn)}
.merge-row{display:flex;flex-wrap:wrap;gap:4px;align-items:baseline;
  padding:7px 0;border-top:1px solid var(--line);font-size:12.5px;
  color:inherit;text-decoration:none;overflow-wrap:anywhere}
.merge-row .what{color:var(--muted)}
.merge-row .wait{white-space:nowrap;font-weight:600;color:var(--warn)}
.empty{color:var(--muted);font-size:12.5px}
.empty-line{font-size:12px;line-height:1.4;margin:0;padding:0}
.empty-line.stale{color:var(--warn)}
.alarm-banner{padding:11px 16px;margin-bottom:20px;
  border:1px solid rgba(229,83,75,.45);border-radius:10px;
  background:rgba(229,83,75,.10);color:#f08a84;font-size:13.5px;font-weight:600}
.foot{margin-top:18px;font-size:12px;color:var(--dim)}

.now{display:flex;align-items:center;gap:12px;padding:11px 16px;
  margin-bottom:16px;border:1px solid var(--line);border-radius:10px;
  background:var(--panel);font-size:13.5px}
.need-hint{font-size:12px;color:var(--dim);margin-top:4px}
.need-hint code,.foot code{font-family:var(--mono);
  font-size:12px;color:var(--accent)}

.back{margin:0 0 14px;font-size:13px}
.crumbs{margin:0 0 14px;font-size:13px;color:var(--muted)}
.crumbs a{color:var(--accent);text-decoration:none}
.crumbs a:hover{text-decoration:underline}
.crumbs .sep{margin:0 6px;color:var(--dim)}
.page-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;flex-wrap:wrap;margin:0 0 16px}
.page-head h1{margin:0;font-size:20px;font-weight:650}
.page-head .s{font-size:12.5px;color:var(--muted)}
.list-row{padding:9px 0;border-top:1px solid var(--line);font-size:13px;
  color:var(--ink2)}
.list-row:first-child{border-top:0}
a.list-row{display:block;color:inherit;text-decoration:none}
a.list-row:hover{background:rgba(255,255,255,.03);text-decoration:none}
.list-row .row-main{overflow-wrap:anywhere}
.ev-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:0 0 14px}
.ev-head h1{margin:0;font-size:20px;font-weight:650}
.stack{display:flex;flex-direction:column;gap:16px}
.chip{display:inline-flex;align-items:center;gap:4px;font-size:12.5px;
  padding:2px 9px;border-radius:999px;border:1px solid var(--line);
  background:rgba(255,255,255,.02);color:var(--ink2);white-space:nowrap}
a.chip{text-decoration:none}
a.chip:hover{border-color:rgba(113,112,255,.45);color:var(--ink);text-decoration:none}
.chip.pr-chip{color:var(--accent);border-color:rgba(113,112,255,.35)}
.pr-row{display:flex;align-items:center;gap:8px;padding:8px 0;
  border-top:1px solid var(--line);color:inherit;text-decoration:none;
  font-size:13px}
.pr-row:first-child{border-top:0}
a.pr-row:hover{background:rgba(255,255,255,.03);text-decoration:none}
.pr-row .pr-num{font-family:var(--mono);font-size:12.5px;font-weight:600;
  color:var(--accent);white-space:nowrap;flex:none}
.pr-row .pr-scope{flex:none;font-size:11px;line-height:1.3;padding:1px 6px;
  border-radius:999px;border:1px solid var(--line);
  background:rgba(255,255,255,.03);color:var(--muted);white-space:nowrap}
.pr-row .pr-title{flex:1;min-width:0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;color:var(--ink2)}
.pr-row .pr-date{flex:none;font-size:12px;color:var(--dim);white-space:nowrap}
.pr-row .badge.closed{flex:none}
.prs-empty{margin:0;padding:9px 0;font-size:13px;color:var(--ok)}
.pr-note{margin:8px 0 0;font-size:12px;color:var(--dim)}
main.prs-main{max-width:1080px}
#tip{position:fixed;pointer-events:none;z-index:60;background:#191a1b;
  border:1px solid rgba(255,255,255,.12);border-radius:6px;padding:4px 8px;
  font-size:12px;color:var(--ink);display:none;white-space:nowrap}
.code-chip{display:inline-block;font-family:var(--mono);font-size:12px;
  padding:1px 6px;border-radius:4px;border:1px solid var(--line);
  background:rgba(255,255,255,.04);color:var(--ink2)}
.ev-stats{display:flex;flex-wrap:wrap;align-items:stretch;gap:0;
  border-top:1px solid var(--line);border-bottom:1px solid var(--line);
  padding:12px 0}
.ev-stat{padding:0 24px;border-left:1px solid var(--line);min-width:110px}
.ev-stat:first-child{border-left:0;padding-left:0}
.ev-stat .k{font-size:12px;letter-spacing:.1em;
  color:var(--muted);font-weight:600}
.ev-stat .v{font-size:24px;font-weight:700;line-height:1.2;
  font-family:var(--mono);margin-top:2px}
.ev-stat .u{font-size:12px;font-weight:500;color:var(--muted);
  font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.ev-chips{display:flex;flex-wrap:wrap;gap:6px;padding:10px 0 2px}
.chips.ev-chips{padding:10px 0 2px}
.ev-sections{display:flex;flex-direction:column;gap:0}
.ev-sec{border-top:1px solid var(--line);padding:14px 0 16px}
.ev-sec h2{margin:0 0 8px;font-size:12px;letter-spacing:.12em;
  text-transform:uppercase;font-weight:600;color:var(--muted)}
.ev-sec-body{font-size:13px}
.fold{margin:8px 0 0;font-size:12.5px;color:var(--ink2)}
.fold summary{cursor:pointer;color:var(--ink2);font-size:13px;padding:5px 0}
.fold summary:hover{color:var(--ink)}
.fold-body{margin-top:8px}
.fold-body p{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px}
.diff-wrap{display:flex;align-items:center;gap:10px;margin:2px 0 10px}
.diff-bar{display:flex;height:9px;border-radius:4px;overflow:hidden;
  background:rgba(255,255,255,.06);flex:1;min-width:80px}
.diff-seg{display:block;height:100%;min-width:4px}
.diff-seg.add{background:var(--ok)}
.diff-seg.del{background:var(--bad)}
.diff-counts{display:flex;gap:8px;font-family:var(--mono);font-size:12px;
  font-weight:600;white-space:nowrap}
.diff-add{color:var(--ok)}
.diff-del{color:var(--bad)}
.dump{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;
  font:12.5px/1.55 "Segoe UI","Microsoft YaHei",sans-serif}
.files{margin:0 0 8px;padding-left:16px;font-family:var(--mono);font-size:12px;
  color:var(--ink2);overflow-wrap:anywhere;line-height:1.6}
.file-line{font-family:var(--mono);font-size:12px;color:var(--ink2);
  margin:0 0 8px;overflow-wrap:anywhere}
.change-meta-row{display:flex;flex-wrap:wrap;align-items:center;gap:10px;
  font-size:12.5px;color:var(--muted)}
.branch{font-family:var(--mono);font-size:12px;color:var(--dim)}
.delivery-line{display:grid;grid-template-columns:84px 52px minmax(0,1fr);
  gap:8px;align-items:baseline;padding:5px 0;font-size:12.5px}
.delivery-line .dtime{color:var(--dim);font-family:var(--mono);font-size:12px}
.delivery-line .dstatus{color:var(--muted);font-size:12px}
.delivery-line .dtext{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  min-width:0;color:var(--ink2)}

@keyframes update-flash{
  0%{background-color:rgba(113,112,255,.08)}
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
  var tip = document.getElementById("tip");
  function hideTip() { if (tip) tip.style.display = "none"; }
  document.addEventListener("mouseover", function (e) {
    var cell = e.target && e.target.closest
      ? e.target.closest(".heat-cell[data-tip]") : null;
    if (!cell) { hideTip(); return; }
    if (!tip) return;
    tip.textContent = cell.getAttribute("data-tip");
    tip.style.display = "block";
    var x = e.clientX + 12, y = e.clientY + 12;
    var w = tip.offsetWidth, h = tip.offsetHeight;
    if (x + w > window.innerWidth - 8) x = e.clientX - w - 12;
    if (y + h > window.innerHeight - 8) y = e.clientY - h - 12;
    tip.style.left = Math.max(4, x) + "px";
    tip.style.top = Math.max(4, y) + "px";
  });
  document.addEventListener("mouseout", function (e) {
    var cell = e.target && e.target.closest
      ? e.target.closest(".heat-cell[data-tip]") : null;
    if (!cell) return;
    var to = e.relatedTarget;
    if (to && cell.contains(to)) return;
    hideTip();
  });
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

