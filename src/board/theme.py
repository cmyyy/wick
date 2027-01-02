"""Page CSS and inline SSE script."""
from __future__ import annotations

_CSS = """
:root{
  --bg:#f4f5f7; --panel:#ffffff; --panel2:#f8f9fb;
  --line:rgba(15,23,42,.10); --line2:rgba(15,23,42,.06);
  --ink:#0f172a; --ink2:#334155; --muted:#64748b; --dim:#5b6878;
  --accent:#0d9488; --accent-hover:#0f766e; --accent2:#0f766e; --accent-ink:#0f766e;
  --accent-soft:#e3faf6; --soft:#e3faf6; --mute:#f1f5f9;
  --ok:#166534; --ok-soft:#e6f5ec; --info:#0369a1; --info-soft:#e0f2fe;
  --bad:#b91c1c; --bad-soft:#fdecec; --blue:#2563eb; --blue-soft:#e8f0fe;
  --p-ok-bg:#eaf4ee; --p-ok-ink:#1f6b44;
  --p-run-bg:#e6f2f0; --p-run-ink:#0e6960;
  --p-info-bg:#e9f0f8; --p-info-ink:#1f4f76;
  --p-idle-bg:#eef1f4; --p-idle-ink:#5a6675;
  --p-bad-bg:#f9eceb; --p-bad-ink:#99352f;
  --p-warn-bg:#f1ecfe; --p-warn-ink:#5b21b6;
  --shadow:0 1px 2px rgba(15,23,42,.05),0 4px 14px rgba(15,23,42,.05);
  --shadow2:0 6px 20px rgba(15,23,42,.10);
  --sans:"Segoe UI","Microsoft YaHei",sans-serif;
  --mono:"Cascadia Mono",Consolas,monospace;
}
*{box-sizing:border-box}
html{color-scheme:light}
html,body{margin:0}
body{
  background:var(--bg);
  color:var(--ink); font:14px/1.5 var(--sans);
  font-variant-numeric:tabular-nums; min-height:100vh;
}
a{color:var(--accent-ink);text-decoration:none}
a:hover{color:var(--accent-hover);text-decoration:none}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#cbd5e1;border-radius:6px;border:2px solid var(--bg)}
::-webkit-scrollbar-thumb:hover{background:#94a3b8}

.shell{display:flex;min-height:100vh;align-items:stretch}
.side{width:176px;flex:0 0 176px;position:sticky;top:0;height:100vh;
  background:var(--panel);display:flex;flex-direction:column;padding:14px 12px;
  gap:4px;z-index:20}
.side-brand{display:flex;align-items:center;gap:8px;font-size:18px;font-weight:700;
  letter-spacing:-.01em;color:var(--ink);padding:4px 8px 14px}
.brand-dot{display:inline-block;width:6px;height:6px;border-radius:50%;
  background:var(--accent)}
.side-nav{display:flex;flex-direction:column;gap:2px}
.side-nav a{display:flex;align-items:center;height:34px;padding:0 10px;
  border-radius:9px;font-size:13px;font-weight:500;color:var(--muted);
  text-decoration:none;transition:background .15s ease,color .15s ease}
.side-nav a:hover{background:var(--panel2);color:var(--ink);text-decoration:none}
.side-nav a[aria-current="page"]{background:var(--soft);color:var(--accent2);
  font-weight:600}
.side-foot{margin-top:auto;padding:10px 8px 4px;display:flex;flex-direction:column;
  gap:4px;font-size:12px;color:var(--muted)}
.side-worker{display:flex;align-items:center;gap:6px}
.side-updated{color:var(--dim)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--ok);flex:none}
.dot.bad{background:var(--bad)}
.pill{display:inline-flex;align-items:center;gap:8px;font-size:13px;color:var(--muted)}
.sep{color:var(--line2)}

main{flex:1;padding:22px 26px 40px}
main{position:relative;z-index:1;min-width:0}

.bento{display:grid;grid-template-columns:repeat(12,minmax(0,1fr));gap:14px}
.span-3{grid-column:span 3}
.span-4{grid-column:span 4}
.span-5{grid-column:span 5}
.span-7{grid-column:span 7}
.span-8{grid-column:span 8}
.span-12{grid-column:span 12}
.row-2{grid-row:span 2}
.card{position:relative;background:var(--panel);border-radius:16px;
  padding:16px 18px;display:flex;flex-direction:column;min-width:0}
.card.hl{transition:transform .15s ease,box-shadow .15s ease}
.card.hl:hover{box-shadow:0 8px 24px rgba(15,23,42,.09);transform:translateY(-1px)}
.card-head{display:flex;align-items:center;justify-content:space-between;gap:10px;
  margin-bottom:10px}
.card-meta{font-size:12px;color:var(--muted);margin-left:auto}
.card-head.alarm-head{padding:16px 18px 0;margin-bottom:0}
.alarm-head .alarm-h{padding:0}
.card h2,.card>h2{margin:0;font-size:12px;font-weight:600;
  letter-spacing:.03em;color:var(--muted)}
.chip-link{display:inline-flex;align-items:center;justify-content:center;
  height:22px;padding:0 10px;border-radius:999px;border:1px solid var(--line);
  font-size:12px;color:var(--muted);background:transparent;text-decoration:none;
  white-space:nowrap;transition:background .15s ease}
.chip-link:hover{background:#eef2f6;color:var(--ink);text-decoration:none}
.chip-link.bad{color:var(--bad);background:var(--bad-soft);
  border-color:rgba(220,38,38,.16)}
.chip-link.ok{color:var(--p-idle-ink);background:var(--p-idle-bg)}
.card-chips{display:flex;align-items:center;gap:6px;flex-wrap:wrap}

.tile{position:relative;background:var(--panel);border-radius:14px;
  padding:16px 18px;display:flex;flex-direction:column;
  transition:transform .15s ease,box-shadow .15s ease}
.tile .k{font-size:12px;letter-spacing:.03em;font-weight:600;color:var(--muted)}
.tile .v{font-size:24px;font-weight:700;line-height:1.15;letter-spacing:-.01em;
  margin-top:3px}
.tile .u{font-size:13px;font-weight:500;color:var(--muted);letter-spacing:0}
.tile .s{font-size:12px;color:var(--ink2);margin-top:3px}
.tile .s.muted{color:var(--muted)}
.tile .s.ok{color:var(--ok)}
.tile .more{text-align:right;color:var(--muted);margin-top:auto;padding-top:8px}
.tile .progress{height:6px;border-radius:4px;background:var(--line2);
  margin:9px 0 7px;overflow:hidden}
.tile .progress>i{display:block;height:100%;border-radius:4px;
  background:var(--accent)}
.tile-link{position:absolute;inset:0;border-radius:14px;z-index:1}
.tile .merge-row{position:relative;z-index:2}
.spark{display:block;width:100%;height:96px;margin-top:2px}
.spend-big{font-family:var(--sans);font-size:28px;
  font-weight:700;line-height:1.15;letter-spacing:-.01em;color:var(--accent-ink)}
.spend-big .spend-cap{font-size:12px;font-weight:500;color:var(--muted);
  letter-spacing:0;margin-left:6px}
.spend-progress{height:6px;border-radius:4px;background:var(--line2);
  margin:9px 0 7px;overflow:hidden}
.spend-progress>i{display:block;height:100%;border-radius:4px;
  background:var(--accent)}
.spend-meta{font-size:12px;color:var(--ink2)}
#spend{display:flex;flex-direction:column}
#spend .spend-cols{display:flex;gap:26px;flex:1;min-height:0;align-items:stretch}
#spend .spend-left{display:flex;flex-direction:column;justify-content:center;gap:10px;width:232px;flex:none}
#spend .spend-graph{flex:1;min-width:0;display:flex;flex-direction:column;min-height:150px}
.spend7{position:relative;flex:1;min-height:0;display:flex;align-items:stretch;gap:12px}
.spend7-col{position:relative;flex:1;min-width:0;display:flex;align-items:flex-end;justify-content:center}
.spend7-col>i{display:block;width:100%;max-width:38px;border-radius:5px 5px 2px 2px;background:#5fc9b4}
.spend7-col.today>i{background:var(--accent)}
.spend7-col.ghost>i{background:#e6eaee}
.spend7-val{position:absolute;left:50%;transform:translateX(-50%);font-size:12px;color:var(--muted);white-space:nowrap}
.spend7-cap{position:absolute;left:0;right:0;border-top:1px dashed var(--line)}
.spark-axis{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));gap:12px;
  text-align:center;font-size:12px;color:var(--dim);margin-top:2px;width:100%}
.kpi-num{font-family:var(--sans);font-size:18px;
  font-weight:700;line-height:1.25;color:var(--ink)}
.kpi-sub{font-size:12px;color:var(--muted);margin-top:2px}

.dec-bar{display:flex;height:12px;border-radius:4px;overflow:hidden;
  background:var(--line2);margin:2px 0 8px}
.dec-seg{display:block;height:100%}
.dec-seg.auto{background:#94a3b8}
.dec-seg.human{background:var(--accent)}
.dec-seg.reject{background:var(--bad)}
.dec-legend{font-size:12px;color:var(--dim)}
.dec-key{display:inline-flex;align-items:center;gap:4px}
.dec-swatch{display:inline-block;width:8px;height:8px;border-radius:2px;flex:none}
.dec-swatch.auto{background:#94a3b8}
.dec-swatch.human{background:var(--accent)}
.dec-swatch.reject{background:var(--bad)}
.fail-stat{margin-top:10px;padding-top:9px;border-top:1px solid var(--line2);
  font-size:12px;color:var(--muted)}
.fail-stat .fail-num,.fail-stat .v{font-family:var(--sans);
  font-size:18px;font-weight:700;line-height:1.2;color:var(--bad);margin-right:4px}
.fail-recent{font-size:12px;color:var(--muted);display:inline}

.journey-meta{font-size:12px;color:var(--dim);white-space:nowrap}
.journey-lanes{display:flex;flex-direction:column}
.journey-lane+.journey-lane{border-top:1px solid var(--line2);
  margin-top:12px;padding-top:12px}
.journey-head{display:flex;align-items:center;gap:8px;min-width:0}
.journey-badge{display:inline-flex;align-items:center;justify-content:center;
  height:20px;padding:0 8px;border-radius:6px;font-size:12px;font-weight:600;
  white-space:nowrap;flex:none}
.journey-badge.run{background:var(--soft);color:var(--accent2)}
.journey-badge.pending{background:var(--p-idle-bg);color:var(--p-idle-ink)}
.journey-title{font-size:13px;font-weight:600;color:var(--ink);min-width:0;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.journey-id{font-family:var(--mono);font-size:12px;color:var(--muted);
  white-space:nowrap;flex:none}
.journey-time{margin-left:auto;font-size:12px;color:var(--muted);
  white-space:nowrap;flex:none}
.journey-track{display:flex;align-items:flex-start;margin-top:10px}
.jstep,.lnode{display:flex;flex-direction:column;align-items:center;gap:4px;
  flex:none;min-width:46px}
.jdot{width:10px;height:10px;border-radius:50%;background:#e2e7ec;flex:none}
.jstep.done .jdot,.jstep.current .jdot,.lnode.done .jdot,.lnode.current .jdot{background:var(--accent)}
.jstep.current .jdot,.lnode.current .jdot{box-shadow:0 0 0 3px rgba(13,148,136,.16)}
.jlabel{font-size:12px;color:var(--dim);line-height:1;white-space:nowrap}
.jstep.done .jlabel,.lnode.done .jlabel{color:var(--ink2)}
.jstep.current .jlabel,.lnode.current .jlabel{color:var(--accent2);font-weight:600}
.jline{flex:1;height:2px;background:#e2e7ec;border-radius:1px;min-width:12px;
  margin-top:4px}

.alarm-bar{display:flex;align-items:center;gap:8px;padding:11px 18px;
  font-size:12px;color:var(--muted)}
.alarm-bar.open{color:#b91c1c}
.alarm-bar .alarm-line{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.card>h2.alarm-h{padding:16px 18px 0}

.outbox-list{display:flex;flex-direction:column}
.ob-row{display:grid;grid-template-columns:88px minmax(0,1fr) auto 78px;
  column-gap:12px;align-items:center;padding:8px 0;border-top:1px solid var(--line2);
  color:inherit;text-decoration:none;font-size:13px}
.ob-row:first-child{border-top:0}
a.ob-row:hover{background:var(--panel2);text-decoration:none}
.ob-row .badge{width:100%}
.ob-body{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  color:var(--ink2)}
.ob-event{font-family:var(--mono);font-size:12px;color:var(--accent-ink);
  white-space:nowrap}
.ob-when{font-size:12px;color:var(--dim);white-space:nowrap;text-align:right}
.ob-attempts{font-family:var(--mono);font-size:12px;color:var(--info)}

.badge.sent{color:var(--p-ok-ink);background:var(--p-ok-bg)}
.badge.queued{color:var(--p-idle-ink);background:var(--p-idle-bg)}
.badge.failed{color:var(--p-bad-ink);background:var(--p-bad-bg)}
.badge.throttled{color:var(--p-info-ink);background:var(--p-info-bg)}

.io-pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px;margin-bottom:18px}
.io-counts{font-size:12px;color:var(--dim);white-space:nowrap}
.io-row{display:grid;grid-template-columns:88px minmax(0,1fr) auto 62px;
  column-gap:10px;align-items:baseline;padding:8px 0;border-top:1px solid var(--line2);
  color:inherit;text-decoration:none;font-size:13px}
.io-row:first-child{border-top:0}
a.io-row:hover{background:var(--panel2);text-decoration:none}
.io-row.outbox-row{grid-template-columns:88px 82px minmax(0,1fr) 40px}
.io-id{font-family:var(--mono);font-size:12px;color:var(--muted);white-space:nowrap}
.io-main{min-width:0}
.io-title{display:block;min-width:0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;color:var(--ink2)}
.io-sub{font-family:var(--mono);font-size:12px;color:var(--muted)}
.io-when{font-size:12px;color:var(--dim);white-space:nowrap}
.io-due{font-size:12px;color:var(--info);text-align:right;white-space:nowrap}
.io-due.none{color:var(--dim)}
.io-body{min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  color:var(--ink2)}
.io-event{font-family:var(--mono);font-size:12px;color:var(--accent-ink);white-space:nowrap}

.grid{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:20px;
  align-items:stretch}
.panel{background:var(--panel);border-radius:16px;padding:16px 18px}
.panel h2{margin:0 0 10px;font-size:12px;font-weight:600;
  letter-spacing:.03em;color:var(--muted)}
.panel .body{padding:0}
.panel-head{display:flex;align-items:center;justify-content:space-between;
  gap:12px;margin-bottom:10px}
.panel-head h2{margin:0}
.panel-more{font-size:12px;color:var(--muted);white-space:nowrap}
#heatmap{margin-bottom:0}
.heat-head{align-items:center}
.btn{display:inline-flex;align-items:center;gap:6px;font-size:12px;line-height:1.3;
  padding:4px 11px;border-radius:999px;border:1px solid var(--line);
  background:var(--panel);color:var(--ink2);text-decoration:none;transition:.15s}
.btn:hover{border-color:var(--accent);color:var(--accent-ink);text-decoration:none}
.btn.disabled{color:var(--dim);opacity:.5;pointer-events:none}
.panel .body.heat-body{display:flex;align-items:flex-end;justify-content:space-between;
  gap:16px;padding:4px 0 0;flex-wrap:wrap}
.heat-wrap{display:flex;flex-direction:column;gap:6px;flex:1;min-width:0}
.heat-cal{display:flex;flex-direction:column;gap:4px;min-width:0}
.heat-months{display:flex;justify-content:space-between;margin-left:20px;
  font-size:12px;line-height:1;color:var(--dim);min-width:0;gap:4px}
.heat-month{white-space:nowrap;overflow:visible}
.heat-body-row{display:flex;gap:6px;min-width:0}
.heat-weekdays{display:grid;grid-template-rows:repeat(7,minmax(0,1fr));
  gap:3px;width:14px;flex:none;font-size:12px;line-height:1;color:var(--dim)}
.heat-weekdays span{display:flex;align-items:center;justify-content:center}
.heat-grid{display:grid;grid-auto-flow:column;
  grid-template-rows:repeat(7,minmax(0,1fr));
  grid-auto-columns:minmax(0,1fr);gap:3px;min-width:0;flex:1}
.heat-cell{display:block;width:14px;height:14px;border-radius:3px;background:#e9edf1}
.heat-grid .heat-cell{width:auto;height:auto;min-width:0;aspect-ratio:1}
.heat-cell.lv0{background:#e9edf1}
.heat-cell.lv1{background:#cdeee6}
.heat-cell.lv2{background:#8ddcc9}
.heat-cell.lv3{background:#3bb69c}
.heat-cell.lv4{background:#0d9488}
.heat-cell.blank{background:transparent}
.heat-cell.future{background:transparent;border:1px dashed var(--line);
  box-sizing:border-box}
.heat-cell[title]:not([title=""]):hover{box-shadow:0 0 0 1px rgba(13,148,136,.65)}
.heat-side{display:flex;flex-direction:column;align-items:flex-end;gap:8px;flex:none}
.heat-legend{display:flex;align-items:center;gap:4px;font-size:12px;
  color:var(--dim);white-space:nowrap}
.heat-legend .heat-cell{display:inline-block}
.heat-legend-foot{justify-content:flex-end;padding-top:2px}
.ev-overview{padding:4px 0 0;display:flex;flex-direction:column;gap:12px}
.ev-status{display:flex;flex-direction:column;gap:6px}
.ev-status-bar{display:flex;height:16px;border-radius:4px;overflow:hidden;
  background:var(--line2)}
.ev-status-seg{display:block;height:100%}
.ev-status-seg.merged,.ev-status-swatch.merged{background:#94a3b8}
.ev-status-seg.done,.ev-status-swatch.done{background:var(--accent)}
.ev-status-seg.open,.ev-status-swatch.open{background:#0ea5e9}
.ev-status-seg.closed,.ev-status-swatch.closed{background:var(--muted)}
.ev-status-seg.fail,.ev-status-swatch.fail{background:var(--bad)}
.ev-status-seg.waiting,.ev-status-swatch.waiting{background:var(--info)}
.ev-status-seg.other,.ev-status-swatch.other{background:#cbd5e1}
.ev-status-legend{display:flex;flex-wrap:wrap;gap:6px 8px;font-size:12px;
  color:var(--ink2)}
.ev-status-key{display:inline-flex;align-items:center;gap:5px;white-space:nowrap;
  height:22px;padding:0 8px;border-radius:6px;background:var(--mute)}
.ev-status-key b{font-weight:700;color:var(--ink)}
.ev-status-swatch{display:inline-block;width:8px;height:8px;border-radius:2px;
  flex:none}
.ev-daily-wrap{display:flex;flex-direction:column;gap:4px}
.ev-daily{display:flex;align-items:flex-end;gap:3px;height:64px;
  padding-top:14px;box-sizing:border-box;border-bottom:1px solid #e6eaee;
  position:relative}
.ev-daily-gridline{position:absolute;left:0;right:0;border-top:1px dashed var(--line);
  pointer-events:none}
.ev-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end;
  position:relative}
.ev-peak{position:absolute;top:-14px;left:0;right:0;text-align:center;
  font-size:12px;line-height:1;color:var(--ink2);white-space:nowrap;
  font-family:var(--mono)}
.ev-day-bar{display:block;width:100%;border-radius:2px 2px 0 0;
  background:var(--accent);min-height:1px}
.ev-day-bar.zero{background:#e2e8f0}
.ev-daily-axis{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));
  font-size:12px;color:var(--muted);text-align:center}
.chips{display:flex;flex-wrap:wrap;gap:8px;padding:0 0 10px}
.chips a{font-size:12px;padding:3px 10px;border-radius:999px;
  border:1px solid var(--line);color:var(--muted);text-decoration:none}
.chips a:hover{border-color:var(--accent);color:var(--ink);text-decoration:none}
.chips a.on{color:#fff;background:var(--accent-hover);border-color:var(--accent-hover);
  font-weight:600}
.spend-top{display:flex;align-items:center;justify-content:space-between;gap:12px;
  flex-wrap:wrap}
.spend-chips{padding:0}
.spend-range{font-size:12px;color:var(--muted);white-space:nowrap}
.spend-tiles{display:flex;align-items:baseline;gap:0;background:var(--panel);
  border-radius:16px;padding:14px 20px;margin-bottom:0}
.spend-tiles .tile{background:transparent;border-left:1px solid var(--line2);
  border-radius:0;padding:0 22px;flex:1;min-width:0}
.spend-tiles .tile:first-child{border-left:0}
.spend-tiles .tile .v{font-size:18px;font-weight:650;color:var(--accent-ink)}
.t-spend .k{font-size:12px;letter-spacing:.03em;font-weight:600;color:var(--muted)}
.t-spend .v{font-size:24px;font-weight:700;line-height:1.15;letter-spacing:-.01em;
  margin-top:3px;color:var(--ink)}
.spend-chart{display:flex;flex-direction:column;gap:4px;padding:8px 0 4px}
.spend-plot{display:flex;gap:8px;align-items:stretch}
.spend-yaxis{display:flex;flex-direction:column;justify-content:space-between;
  align-items:flex-end;font-size:12px;line-height:1;color:var(--dim);
  flex:none;min-width:42px;padding:14px 0}
.spend-ymax,.spend-ymid{font-family:var(--mono);white-space:nowrap}
.spend-yunit{color:var(--dim)}
.spend-bars-wrap{flex:1;min-width:0}
.spend-bars{display:flex;align-items:flex-end;gap:2px;height:118px;
  padding-top:14px;box-sizing:border-box;position:relative}
.spend-grid{position:absolute;left:0;right:0;top:14px;bottom:0;pointer-events:none}
.spend-gridline{position:absolute;left:0;right:0;border-top:1px dashed var(--line)}
.spend-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end;
  position:relative}
.spend-peak{position:absolute;top:-14px;left:0;right:0;text-align:center;
  font-size:12px;line-height:1;color:var(--ink2);white-space:nowrap;
  font-family:var(--mono)}
.spend-peak.second{top:auto;color:var(--muted)}
.spend-bar{display:block;width:100%;border-radius:2px 2px 0 0;
  background:var(--accent);min-height:1px}
.spend-bar.zero{background:#e2e8f0}
.spend-bar.today{background:var(--accent-hover)}
.spend-axis{display:flex;gap:2px;height:14px;font-size:12px;color:var(--dim)}
.spend-tick{flex:1;min-width:0;white-space:nowrap;overflow:visible}
.spend-note{margin:4px 0 2px;font-size:12px;color:var(--dim)}
.spend-top-row{display:grid;grid-template-columns:26px 78px 56px minmax(0,1fr);
  gap:8px;align-items:baseline;padding:8px 0;border-top:1px solid var(--line2);
  color:inherit;text-decoration:none;font-size:13px}
.spend-top-row:first-child{border-top:0}
a.spend-top-row:hover{background:#f8fafc;text-decoration:none}
.spend-rank{font-size:12px;color:var(--dim);font-family:var(--mono)}
.spend-top-cost{font-family:var(--mono);color:var(--accent-ink);white-space:nowrap}
.spend-top-issue{font-family:var(--mono);font-size:12px;color:var(--muted);
  white-space:nowrap}
.spend-top-title{min-width:0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;color:var(--ink2)}
.spend-table{width:100%;border-collapse:collapse;font-size:13px;margin:6px 0}
.spend-table th{text-align:left;font-size:12px;font-weight:600;color:var(--muted);
  padding:6px 0;border-bottom:1px solid var(--line)}
.spend-table td{padding:7px 0;border-top:1px solid var(--line2);color:var(--ink2)}
.spend-table tr:first-child td{border-top:0}
.spend-table .num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums}
.spend-table th.num{font-family:var(--sans)}
.events-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:2px 0 8px;font-size:12px;color:var(--dim);flex-wrap:wrap}
.events-meta{color:var(--dim)}
.pager{display:flex;gap:8px}
.pager .btn{color:var(--ink2)}
.pager .disabled{color:var(--dim)}
.pager-bottom{padding:4px 0 2px;justify-content:space-between;
  align-items:center;font-size:12px;color:var(--dim);flex-wrap:wrap}
aside{display:flex;flex-direction:column;gap:16px;height:100%}
aside .panel{flex:1 1 auto}

.row{display:grid;grid-template-columns:88px minmax(0,1fr) 88px;
  column-gap:12px;align-items:start;padding:9px 0;border-top:1px solid var(--line2);
  color:inherit;text-decoration:none;transition:background .15s ease}
.row:first-child{border-top:0}
.row:hover{background:var(--panel2)}
.row-mid{min-width:0;display:flex;align-items:baseline;gap:8px}
.row-title{min-width:0;color:inherit;text-decoration:none}
.row-title:hover{text-decoration:none}
.badge{box-sizing:border-box;display:inline-flex;align-items:center;justify-content:center;
  height:20px;padding:0 9px;width:88px;text-align:center;font-size:12px;font-weight:600;
  border-radius:999px;white-space:nowrap}
.row .badge{width:100%}
.badge.pr{color:var(--p-info-ink);background:var(--p-info-bg)}
.badge.wait{color:var(--p-warn-ink);background:var(--p-warn-bg)}
.badge.merged{color:var(--p-ok-ink);background:var(--p-ok-bg)}
.badge.closed{color:var(--p-idle-ink);background:var(--p-idle-bg)}
.badge.done{color:var(--p-ok-ink);background:var(--p-ok-bg)}
.badge.fail{color:var(--p-bad-ink);background:var(--p-bad-bg)}
.badge.run{color:var(--p-run-ink);background:var(--p-run-bg)}
.title{font-size:14px;font-weight:600;color:var(--ink);display:-webkit-box;
  -webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;
  white-space:normal;line-height:1.35}
.sub{font-size:12px;color:var(--muted);font-family:var(--mono);margin-top:1px}
.pr{font-size:12px;font-weight:600;color:var(--accent-ink);white-space:nowrap}
.row-mid .pr{width:96px;overflow:hidden;text-overflow:ellipsis}
.pr.none{color:var(--dim);font-weight:400}
.when{font-size:12px;color:var(--dim);text-align:right;white-space:nowrap}

.alarm{font-size:12px;padding:4px 0}
.alarm .t{color:var(--dim);font-size:12px}
.alarm.open{background:var(--bad-soft);border:1px solid rgba(220,38,38,.28);
  border-radius:8px;padding:8px 10px;margin:4px 0}
.alarm.open .alarm-title{color:#b91c1c;font-weight:600}
.alarm.recovered{color:var(--dim);font-size:12px;padding:4px 0}
.alarm.recovered .alarm-line{display:-webkit-box;-webkit-line-clamp:2;
  -webkit-box-orient:vertical;overflow:hidden}
a.row{color:inherit;text-decoration:none}
a.row:hover{text-decoration:none}
.pr-age{font-size:12px;color:var(--dim);padding:2px 0 6px}
.pr-age.stale{color:var(--info)}
.merge-row{display:flex;flex-wrap:wrap;gap:4px;align-items:baseline;
  padding:7px 0;border-top:1px solid var(--line2);font-size:12px;
  color:inherit;text-decoration:none;overflow-wrap:anywhere;transition:background .15s ease}
a.merge-row:hover{background:#f8fafc}
.merge-row .what{color:var(--muted)}
.merge-row .wait{white-space:nowrap;font-weight:600;color:var(--info)}
.empty{color:var(--muted);font-size:12px}
.empty-line{font-size:12px;line-height:1.4;margin:0;padding:0}
.empty-line.stale{color:var(--info)}
.alarm-banner{padding:11px 16px;margin-bottom:14px;
  border:1px solid rgba(220,38,38,.28);border-radius:10px;
  background:var(--bad-soft);color:#b91c1c;font-size:13px;font-weight:600}
.foot{margin-top:18px;font-size:12px;color:var(--dim)}

.now{display:flex;align-items:center;gap:12px;padding:11px 16px;
  margin-bottom:14px;border-radius:10px;
  background:var(--panel);font-size:13px}
.need-hint{font-size:12px;color:var(--dim);margin-top:4px}
.need-hint code,.foot code{font-family:var(--mono);
  font-size:12px;color:var(--accent-ink)}

.page-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;flex-wrap:wrap;margin:0 0 16px}
.page-head h1{margin:0;font-size:24px;font-weight:650;letter-spacing:-.01em}
.page-head .s{font-size:12px;color:var(--muted)}
.list-row{padding:9px 0;border-top:1px solid var(--line2);font-size:13px;
  color:var(--ink2)}
.list-row:first-child{border-top:0}
a.list-row{display:block;color:inherit;text-decoration:none;transition:background .15s ease}
a.list-row:hover{background:#f8fafc;text-decoration:none}
.list-row .row-main{overflow-wrap:anywhere}
.appr-row{display:grid;grid-template-columns:88px 84px minmax(0,1fr) 88px;
  column-gap:10px;align-items:center;padding:9px 0;border-top:1px solid var(--line2);
  font-size:13px;color:inherit;text-decoration:none}
.appr-row:first-child{border-top:0}
a.appr-row{color:inherit;text-decoration:none;transition:background .15s ease}
a.appr-row:hover{background:#f8fafc;text-decoration:none}
.appr-row .appr-id{font-family:var(--mono);font-size:12px;color:var(--muted);
  white-space:nowrap}
.appr-row .appr-state{justify-self:center;font-size:12px;line-height:1.3;
  padding:1px 6px;border-radius:999px;white-space:nowrap;font-weight:600}
.appr-row .appr-state.auto{color:var(--muted);background:var(--panel2);
  border:1px solid var(--line)}
.appr-row .appr-state.approved{color:var(--ok);background:var(--ok-soft);
  border:1px solid rgba(22,163,74,.18)}
.appr-row .appr-state.rejected{color:var(--bad);background:var(--bad-soft);
  border:1px solid rgba(220,38,38,.18)}
.appr-row .appr-title{min-width:0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;color:var(--ink2)}
.appr-row .appr-when{font-size:12px;color:var(--dim);text-align:right;
  white-space:nowrap}
.ev-head{display:flex;flex-direction:column;align-items:flex-start;gap:6px;
  margin:0 0 18px}
.ev-head h1{margin:0;font-size:24px;font-weight:650;letter-spacing:-.01em}
.ev-head-row{display:flex;align-items:center;justify-content:space-between;
  gap:12px;flex-wrap:wrap;margin-bottom:0}
.card-head .ev-title{margin:0;font-size:18px;font-weight:700;color:var(--ink);
  letter-spacing:-.01em}
.ev-kv-rows{display:flex;flex-direction:column;gap:0;margin-bottom:10px}
.ev-kv-row{display:grid;grid-template-columns:76px minmax(0,1fr);
  gap:10px;align-items:baseline;padding:5px 0;
  border-top:1px solid var(--line2);font-size:12px}
.ev-kv-row:first-child{border-top:0}
.ev-kv-row .k{color:var(--muted)}
.ev-kv-row .v{color:var(--ink2);min-width:0;overflow-wrap:anywhere}
.ev-block+.ev-block{margin-top:14px;padding-top:12px;border-top:1px solid var(--line2)}
.ev-block h3{margin:0 0 8px;font-size:12px;font-weight:600;color:var(--muted)}
.ev-approval-row{display:grid;grid-template-columns:88px minmax(0,1fr) 88px 88px;
  gap:10px;align-items:center;padding:6px 0;font-size:12px;
  border-top:1px solid var(--line2)}
.ev-approval-row:first-child{border-top:0}
.ev-approval-row .badge{width:100%;min-width:0}
.card-head .chips{padding:0}
.card-head .events-bar{padding:0}
.card-head .events-meta{font-size:12px;color:var(--dim)}
.ev-meta{display:flex;align-items:center;gap:10px;flex-wrap:wrap;
  font-size:12px;color:var(--muted)}
.ev-meta .ev-badge{border:0;box-shadow:none;height:20px;padding:0 9px;
  border-radius:999px;font-size:12px;font-weight:600}
.ev-badge.merged,.ev-badge.done{background:var(--p-ok-bg);color:var(--p-ok-ink)}
.ev-badge.pr{background:var(--p-info-bg);color:var(--p-info-ink)}
.ev-badge.wait{background:var(--p-warn-bg);color:var(--p-warn-ink)}
.ev-badge.closed{background:var(--p-idle-bg);color:var(--p-idle-ink)}
.ev-badge.fail{background:var(--p-bad-bg);color:var(--p-bad-ink)}
.ev-badge.run{background:var(--p-run-bg);color:var(--p-run-ink)}
.ev-pr{font-size:12px;font-weight:600;color:var(--accent-ink)}
.ev-id,.ev-range{font-family:var(--mono);color:var(--muted)}
.ev-id .ev-run{font-family:var(--sans);
  color:var(--muted);margin-right:2px}
.ev-attempts{color:var(--muted)}
.stack{display:flex;flex-direction:column;gap:16px}
.chip{display:inline-flex;align-items:center;gap:4px;font-size:12px;
  padding:2px 9px;border-radius:999px;border:1px solid var(--line);
  background:var(--panel);color:var(--ink2);white-space:nowrap}
a.chip{text-decoration:none}
a.chip:hover{border-color:var(--accent);color:var(--ink);text-decoration:none}
.chip.pr-chip{color:var(--accent-ink);border-color:rgba(13,148,136,.35)}
.pr-row{display:grid;grid-template-columns:88px 88px minmax(0,1fr) 72px;
  column-gap:10px;align-items:center;padding:8px 0;
  border-top:1px solid var(--line2);color:inherit;text-decoration:none;
  font-size:13px;transition:background .15s ease}
.pr-row:first-child{border-top:0}
a.pr-row:hover{background:#f8fafc;text-decoration:none}
.pr-row .pr-num{font-family:var(--mono);font-size:12px;font-weight:600;
  color:var(--accent-ink);white-space:nowrap}
.pr-scope{display:inline-block;max-width:88px;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap;text-align:center;
  font-size:12px;line-height:1.3;padding:1px 6px;border-radius:999px;
  border:0;background:var(--p-idle-bg);color:var(--p-idle-ink);
  vertical-align:baseline}
.pr-row .pr-title{min-width:0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;color:var(--ink2)}
.pr-row .pr-date{grid-column:5;font-size:12px;color:var(--dim);
  white-space:nowrap;text-align:right}
.pr-row .badge.closed{flex:none}
.pr-row .badge.merged{flex:none}
.prs-empty{margin:0;padding:9px 0;font-size:13px;color:var(--ok)}
.pr-note{margin:8px 0 0;font-size:12px;color:var(--dim)}
.outbox-row{display:grid;grid-template-columns:auto minmax(0,1fr) 92px 88px;
  column-gap:12px;align-items:center;padding:10px 0;border-top:1px solid var(--line2);
  font-size:13px;color:inherit;text-decoration:none}
.outbox-row:first-child{border-top:0}
a.outbox-row:hover{background:var(--panel2);text-decoration:none}
.outbox-row .ob-badge-wrap{display:flex;align-items:center;gap:4px;min-width:0}
.outbox-row .badge{width:88px;flex:none}
.outbox-row .ob-time{font-size:12px;color:var(--dim);white-space:nowrap;
  text-align:right}
.outbox-row .ob-attempts{font-family:var(--mono);font-size:12px;color:var(--info);
  white-space:nowrap}
.outbox-row .ob-body{min-width:0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;color:var(--ink2);line-height:1.4}
.outbox-row .ob-event{font-family:var(--mono);font-size:12px;color:var(--accent-ink);
  white-space:nowrap;text-align:right}
#tip{position:fixed;pointer-events:none;z-index:60;background:var(--panel);
  border:1px solid var(--line);border-radius:6px;padding:4px 8px;
  box-shadow:var(--shadow2);font-size:12px;color:var(--ink);display:none;
  white-space:nowrap}
.code-chip{display:inline-block;font-family:var(--mono);font-size:12px;
  padding:1px 6px;border-radius:4px;border:1px solid var(--line);
  background:var(--panel2);color:var(--ink2)}
.ev-stats{display:grid;grid-template-columns:repeat(4,1fr);align-items:stretch;
  gap:0;border-top:1px solid var(--line);border-bottom:1px solid var(--line);
  padding:12px 0;margin-bottom:4px}
.ev-stat{padding:0 18px;border-left:1px solid var(--line);min-width:0}
.ev-stat:first-child{border-left:0;padding-left:0}
.ev-stat:last-child{padding-right:0}
.ev-stat .k{font-size:12px;letter-spacing:.1em;
  color:var(--muted);font-weight:600}
.ev-stat .v{font-size:24px;font-weight:700;line-height:1.2;
  font-family:var(--mono);margin-top:2px}
.ev-stat .u{font-size:12px;font-weight:500;color:var(--muted);
  font-family:var(--sans);margin-top:1px}
.ev-chips{display:flex;flex-wrap:wrap;gap:6px;padding:10px 0 2px}
.chips.ev-chips{padding:10px 0 2px}
.ev-sections{display:flex;flex-direction:column;gap:24px}
.ev-sec{border-top:1px solid var(--line2);padding:20px 0 0}
.ev-sec:first-child{border-top:0;padding-top:0}
.ev-sec h2{margin:0 0 10px;font-size:13px;letter-spacing:.02em;
  text-transform:none;font-weight:600;color:var(--ink2)}
.ev-sec-body{font-size:13px}
.ev-judge{display:flex;align-items:center;gap:6px;flex-wrap:wrap;
  font-size:13px;color:var(--ink2)}
.ev-kv{color:var(--ink2)}
.ev-sep{color:var(--dim)}
.fold{margin:4px 0 0;font-size:12px;color:var(--ink2)}
.fold-inline{margin:0;display:inline-block}
.fold summary{display:flex;align-items:center;gap:8px;list-style:none;
  cursor:pointer;color:var(--ink2);font-size:12px;height:28px;padding:0 10px;
  box-sizing:border-box;border-radius:8px;transition:background .15s ease}
.fold summary::-webkit-details-marker{display:none}
.fold summary::before{content:"";width:0;height:0;
  border-left:5px solid var(--muted);border-top:4px solid transparent;
  border-bottom:4px solid transparent;flex:none;transition:transform .15s ease}
.fold[open] summary::before{transform:rotate(90deg)}
.fold summary:hover{background:#f1f5f9}
.fold-body{margin-top:6px;padding:0 10px}
.fold-body p{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px}
.diff-wrap{display:flex;align-items:center;gap:10px;margin:2px 0 12px}
.diff-bar{display:flex;height:5px;border-radius:3px;overflow:hidden;
  background:var(--line2);flex:1;min-width:80px}
.diff-seg{display:block;height:100%;min-width:4px}
.diff-seg.add{background:rgba(22,163,74,.65)}
.diff-seg.del{background:rgba(220,38,38,.65)}
.diff-counts{display:flex;gap:8px;font-family:var(--mono);font-size:12px;
  font-weight:600;white-space:nowrap}
.diff-add{color:var(--ok)}
.diff-del{color:var(--bad)}
.dump{margin:0;white-space:pre-wrap;overflow-wrap:anywhere;
  font:12px/1.55 var(--sans)}
.files{margin:0 0 8px;padding-left:16px;font-family:var(--mono);font-size:12px;
  color:var(--ink2);overflow-wrap:anywhere;line-height:1.6}
.file-groups{margin:0 0 10px}
.file-group{margin:0 0 8px}
.file-dir{font-family:var(--mono);font-size:12px;color:var(--muted);
  line-height:1.6}
.file-name{font-family:var(--mono);font-size:12px;color:var(--ink2);
  line-height:1.6;padding-left:12px}
.file-line{font-family:var(--mono);font-size:12px;color:var(--ink2);
  margin:0 0 8px;overflow-wrap:anywhere}
.change-dl{display:grid;grid-template-columns:56px minmax(0,1fr);
  gap:6px 10px;margin:8px 0 0;font-size:12px;align-items:baseline}
.change-dl dt{color:var(--muted)}
.change-dl dd{margin:0;min-width:0;font-family:var(--mono);font-size:12px;
  color:var(--ink2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.change-code{font-family:var(--mono);font-size:12px;color:var(--ink2)}
.change-meta-row{display:flex;flex-wrap:wrap;align-items:center;gap:10px;
  font-size:12px;color:var(--muted)}
.branch{font-family:var(--mono);font-size:12px;color:var(--dim)}
.delivery-line{display:grid;grid-template-columns:84px 52px minmax(0,1fr);
  gap:8px;align-items:baseline;padding:5px 0;font-size:12px}
.delivery-line .dtime{color:var(--dim);font-family:var(--mono);font-size:12px}
.delivery-line .dstatus{color:var(--muted);font-size:12px}
.delivery-line .dtext{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
  min-width:0;color:var(--ink2)}

[hidden]{display:none!important}
.seg-btn{display:inline-flex;align-items:center;height:22px;padding:0 10px;
  border-radius:999px;border:1px solid var(--line);background:transparent;
  color:var(--muted);font:inherit;font-size:12px;cursor:pointer;white-space:nowrap}
.seg-btn:hover{border-color:var(--accent);color:var(--ink)}
.seg-btn[aria-pressed="true"]{background:var(--accent-hover);border-color:var(--accent-hover);
  color:#fff;font-weight:600}
.heat-body{display:flex;align-items:flex-end;justify-content:space-between;
  gap:16px;flex-wrap:wrap}
.pr-view{display:flex;align-items:flex-end;justify-content:space-between;
  gap:16px;flex-wrap:wrap;width:100%;min-width:0}
.pr-curve{display:flex;flex-direction:column;gap:4px;width:100%;min-width:0}
.pr-curve-svg{display:block;width:100%;height:92px}
.pr-curve-axis{display:flex;justify-content:space-between;font-size:12px;
  color:var(--dim)}

@keyframes update-flash{
  0%{background-color:rgba(13,148,136,.08)}
  100%{background-color:transparent}
}
#main.flash{animation:update-flash .18s ease-out}
@media (prefers-reduced-motion:reduce){*{transition:none!important;animation:none!important}}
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
  document.addEventListener("click", function (e) {
    var b = e.target && e.target.closest ? e.target.closest(".seg-btn[data-view]") : null;
    if (!b) return;
    var v = b.getAttribute("data-view");
    var heat = document.getElementById("pr-heat");
    var line = document.getElementById("pr-curve");
    if (heat) heat.hidden = v !== "heat";
    if (line) line.hidden = v !== "line";
    var btns = document.querySelectorAll(".seg-btn[data-view]");
    for (var i = 0; i < btns.length; i++)
      btns[i].setAttribute("aria-pressed", btns[i] === b ? "true" : "false");
  });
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