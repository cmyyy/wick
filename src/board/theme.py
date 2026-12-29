"""Page CSS and inline SSE script."""
from __future__ import annotations

_CSS = """
:root{
  --bg:#f6f7f9; --panel:#ffffff; --panel2:#f8f9fb;
  --line:rgba(15,23,42,.10); --line2:rgba(15,23,42,.06);
  --ink:#0f172a; --ink2:#334155; --muted:#64748b; --dim:#94a3b8;
  --accent:#0d9488; --accent-hover:#0f766e; --accent-soft:#e3faf6;
  --ok:#16a34a; --ok-soft:#e8f7ee; --warn:#b45309; --warn-soft:#fff4e0;
  --bad:#dc2626; --bad-soft:#fdecec; --blue:#2563eb; --blue-soft:#e8f0fe;
  --shadow:0 1px 2px rgba(15,23,42,.05),0 4px 14px rgba(15,23,42,.05);
  --shadow2:0 6px 20px rgba(15,23,42,.10);
  --mono:"Cascadia Mono",Consolas,monospace;
}
*{box-sizing:border-box}
html{color-scheme:light}
html,body{margin:0}
body{
  background:var(--bg);
  color:var(--ink); font:14px/1.5 "Segoe UI","Microsoft YaHei",sans-serif;
  font-variant-numeric:tabular-nums; min-height:100vh;
}
a{color:var(--accent);text-decoration:none}
a:hover{color:var(--accent-hover);text-decoration:none}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#cbd5e1;border-radius:6px;border:2px solid var(--bg)}
::-webkit-scrollbar-thumb:hover{background:#94a3b8}

.topbar{position:sticky;top:0;z-index:20;height:56px;background:var(--panel);
  backdrop-filter:blur(10px);border-bottom:1px solid var(--line)}
.topbar-inner{max-width:1360px;margin:0 auto;padding:0 24px;height:100%;
  display:flex;align-items:center;gap:18px}
.brand{display:inline-flex;align-items:center;gap:8px;font-size:17px;font-weight:700;
  letter-spacing:-.01em;color:var(--ink)}
.brand-dot{display:inline-block;width:6px;height:6px;border-radius:50%;
  background:var(--accent)}
.tabs{display:flex;align-items:center;gap:2px;margin-left:6px}
.tab{display:inline-flex;align-items:center;height:32px;padding:0 12px;border-radius:8px;
  font-size:13.5px;font-weight:500;color:var(--muted);text-decoration:none;
  transition:background .15s ease,color .15s ease}
.tab:hover{color:var(--ink);background:var(--panel2);text-decoration:none}
.tab[aria-current="page"]{color:var(--accent);background:var(--accent-soft);
  font-weight:600}
.topbar .right{margin-left:auto;display:flex;align-items:center;gap:14px;
  font-size:12.5px;color:var(--muted);white-space:nowrap}
.topbar .updated{color:var(--muted)}
.pill{display:inline-flex;align-items:center;gap:8px;font-size:13px;color:var(--muted)}
.dot{width:8px;height:8px;border-radius:50%;background:var(--ok)}
.dot.bad{background:var(--bad)}
.sep{color:var(--line2)}

main{position:relative;z-index:1;max-width:1360px;margin:0 auto;padding:20px 24px 40px}
main.ev-main{max-width:980px}

.tiles{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(0,1fr);gap:16px;
  margin-bottom:18px}
.tile{position:relative;background:var(--panel);border:1px solid var(--line);
  border-radius:14px;padding:16px 18px 14px;display:flex;flex-direction:column;
  box-shadow:var(--shadow);
  transition:transform .15s ease,box-shadow .15s ease,border-color .15s ease}
.tile:hover{transform:translateY(-1px);box-shadow:var(--shadow2)}
.tile-link{position:absolute;inset:0;border-radius:14px;z-index:1}
.tile-link:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.tile .merge-row{position:relative;z-index:2}
.tile .k{font-size:12px;letter-spacing:.06em;font-weight:600;color:var(--muted)}
.tile .v{font-size:24px;font-weight:700;line-height:1.15;letter-spacing:-.01em;
  margin-top:3px;font-family:var(--mono)}
.tile .u{font-size:13px;font-weight:500;color:var(--muted);letter-spacing:0;
  font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.tile .s{font-size:12.5px;color:var(--ink2);margin-top:3px}
.tile .s.muted{color:var(--muted)}
.tile .s.ok{color:var(--ok)}
.tile .more{text-align:right;color:var(--muted);margin-top:auto;padding-top:8px}
.tile .progress{height:7px;border-radius:4px;background:var(--line2);
  margin:9px 0 7px;overflow:hidden}
.tile .progress>i{display:block;height:100%;border-radius:4px;
  background:var(--accent)}
.t-spend{background:var(--panel)}
.t-spend .v{color:var(--accent)}
.t-merge{background:var(--panel)}
.t-merge .v{color:var(--blue)}
.spark{display:block;width:100%;height:40px;margin-top:2px}

.grid{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:20px;
  align-items:stretch}
.panel{background:var(--panel);border:1px solid var(--line);
  border-radius:14px;box-shadow:var(--shadow)}
.panel h2{margin:0;padding:14px 18px;font-size:13px;font-weight:600;
  letter-spacing:.02em;color:var(--muted);border-bottom:1px solid var(--line2)}
.panel .body{padding:6px 18px 12px}
.panel-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;padding:14px 18px;border-bottom:1px solid var(--line2)}
.panel-head h2{padding:0;border-bottom:0}
.panel-more{font-size:12.5px;color:var(--accent);white-space:nowrap}
#heatmap{margin-bottom:18px}
.heat-head{align-items:center}
.btn{display:inline-flex;align-items:center;gap:6px;font-size:12.5px;line-height:1.3;
  padding:4px 11px;border-radius:999px;border:1px solid var(--line);
  background:var(--panel);color:var(--ink2);text-decoration:none;transition:.15s}
.btn:hover{border-color:var(--accent);color:var(--accent);text-decoration:none}
.btn.disabled{color:var(--dim);opacity:.5;pointer-events:none}
.panel .body.heat-body{display:flex;align-items:flex-end;justify-content:space-between;
  gap:16px;padding:12px 18px;flex-wrap:wrap}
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
.heat-cell{display:block;width:14px;height:14px;border-radius:3px;background:#ebedf0}
.heat-grid .heat-cell{width:auto;height:auto;min-width:0;aspect-ratio:1}
.heat-cell.lv0{background:#ebedf0}
.heat-cell.lv1{background:#9be9a8}
.heat-cell.lv2{background:#40c463}
.heat-cell.lv3{background:#30a14e}
.heat-cell.lv4{background:#216e39}
.heat-cell.blank{background:transparent}
.heat-cell.future{background:transparent;border:1px dashed var(--line);
  box-sizing:border-box}
.heat-cell[title]:not([title=""]):hover{box-shadow:0 0 0 1px rgba(48,161,78,.65)}
.heat-side{display:flex;flex-direction:column;align-items:flex-end;gap:8px;flex:none}
.heat-legend{display:flex;align-items:center;gap:4px;font-size:12px;
  color:var(--dim);white-space:nowrap}
.heat-legend .heat-cell{display:inline-block}
.ev-overview{padding:12px 18px 14px;display:flex;flex-direction:column;gap:12px}
.ev-status{display:flex;flex-direction:column;gap:6px}
.ev-status-bar{display:flex;height:16px;border-radius:4px;overflow:hidden;
  background:var(--line2)}
.ev-status-seg{display:block;height:100%}
.ev-status-seg.merged,.ev-status-swatch.merged{background:#94a3b8}
.ev-status-seg.open,.ev-status-swatch.open{background:var(--warn)}
.ev-status-seg.closed,.ev-status-swatch.closed{background:var(--muted)}
.ev-status-seg.fail,.ev-status-swatch.fail{background:var(--bad)}
.ev-status-seg.waiting,.ev-status-swatch.waiting{background:#d97706}
.ev-status-seg.other,.ev-status-swatch.other{background:#cbd5e1}
.ev-status-legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12px;
  color:var(--muted)}
.ev-status-key{display:inline-flex;align-items:center;gap:5px;white-space:nowrap}
.ev-status-swatch{display:inline-block;width:8px;height:8px;border-radius:2px;
  flex:none}
.ev-daily-wrap{display:flex;flex-direction:column;gap:4px}
.ev-daily-label{font-size:12px;color:var(--dim)}
.ev-daily{display:flex;align-items:flex-end;gap:3px;height:64px;
  padding-top:14px;box-sizing:border-box}
.ev-day{flex:1;min-width:0;height:100%;display:flex;align-items:flex-end;
  position:relative}
.ev-peak{position:absolute;top:-14px;left:0;right:0;text-align:center;
  font-size:11px;line-height:1;color:var(--ink2);white-space:nowrap;
  font-family:var(--mono)}
.ev-day-bar{display:block;width:100%;border-radius:2px 2px 0 0;
  background:var(--accent);min-height:1px}
.ev-day-bar.zero{background:#e2e8f0}
.ev-daily-axis{display:flex;justify-content:space-between;font-size:12px;
  color:var(--muted)}
.chips{display:flex;flex-wrap:wrap;gap:8px;padding:12px 18px 8px}
.chips a{font-size:12.5px;padding:3px 10px;border-radius:999px;
  border:1px solid var(--line);color:var(--muted);text-decoration:none}
.chips a:hover{border-color:var(--accent);color:var(--ink);text-decoration:none}
.chips a.on{color:#fff;background:var(--accent);border-color:var(--accent);
  font-weight:600}
.spend-top{display:flex;align-items:center;justify-content:space-between;gap:12px;
  flex-wrap:wrap}
.spend-chips{padding:0}
.spend-range{font-size:12.5px;color:var(--muted);white-space:nowrap}
.spend-tiles{display:flex;align-items:baseline;gap:0;background:var(--panel);
  border:1px solid var(--line);border-radius:14px;padding:14px 20px;
  box-shadow:var(--shadow);margin-bottom:0}
.spend-tiles .tile{background:transparent;border:0;
  border-left:1px solid var(--line2);box-shadow:none;border-radius:0;
  padding:0 22px;flex:1;min-width:0}
.spend-tiles .tile:first-child{border-left:0}
.spend-tiles .tile .v{font-size:19px;font-weight:650;color:var(--accent)}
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
.spend-bar{display:block;width:100%;border-radius:2px 2px 0 0;
  background:var(--accent);min-height:1px}
.spend-bar.zero{background:#e2e8f0}
.spend-bar.today{background:var(--accent-hover)}
.spend-axis{display:flex;gap:2px;height:14px;font-size:11px;color:var(--dim)}
.spend-tick{flex:1;min-width:0;white-space:nowrap;overflow:visible}
.spend-note{margin:4px 0 2px;font-size:12px;color:var(--dim)}
.spend-top-row{display:grid;grid-template-columns:26px 78px 56px minmax(0,1fr);
  gap:8px;align-items:baseline;padding:8px 0;border-top:1px solid var(--line2);
  color:inherit;text-decoration:none;font-size:13px}
.spend-top-row:first-child{border-top:0}
a.spend-top-row:hover{background:#f8fafc;text-decoration:none}
.spend-rank{font-size:12px;color:var(--dim);font-family:var(--mono)}
.spend-top-cost{font-family:var(--mono);color:var(--accent);white-space:nowrap}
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
.spend-table th.num{font-family:"Segoe UI","Microsoft YaHei",sans-serif}
.events-bar{display:flex;align-items:center;justify-content:space-between;gap:12px;
  padding:2px 18px 8px;font-size:12.5px;color:var(--dim);flex-wrap:wrap}
.events-meta{color:var(--dim)}
.pager{display:flex;gap:8px}
.pager .btn{color:var(--ink2)}
.pager .disabled{color:var(--dim)}
.pager-bottom{padding:4px 18px 12px;justify-content:space-between;
  align-items:center;font-size:12.5px;color:var(--dim);flex-wrap:wrap}
aside{display:flex;flex-direction:column;gap:16px;height:100%}
aside .panel{flex:1 1 auto}

.row{display:grid;grid-template-columns:64px minmax(0,1fr) 96px 88px;
  column-gap:12px;align-items:start;padding:9px 0;border-top:1px solid var(--line2);
  color:inherit;text-decoration:none;transition:background .15s ease}
.row:first-child{border-top:0}
.row:hover{background:var(--panel2)}
.badge{box-sizing:border-box;display:inline-flex;align-items:center;justify-content:center;
  height:20px;padding:0 8px;min-width:64px;text-align:center;font-size:12px;font-weight:600;
  border-radius:6px;white-space:nowrap}
.row .badge{width:100%}
.badge.pr{color:#92400e;background:#fef3c7;border:1px solid rgba(180,83,9,.18)}
.badge.wait{color:#92400e;background:#fef3c7;border:1px solid rgba(180,83,9,.18)}
.badge.merged{color:#475569;background:#f1f5f9;border:1px solid rgba(71,85,105,.14)}
.badge.closed{color:#64748b;background:#f1f5f9;border:1px solid rgba(100,116,139,.14)}
.badge.done{color:var(--ok);background:var(--ok-soft);border:1px solid rgba(22,163,74,.16)}
.badge.fail{color:#b91c1c;background:#fee2e2;border:1px solid rgba(185,28,28,.14)}
.badge.run{color:var(--accent);background:var(--accent-soft);border:1px solid rgba(13,148,136,.16)}
.title{font-size:14px;font-weight:600;color:var(--ink);display:-webkit-box;
  -webkit-box-orient:vertical;-webkit-line-clamp:2;overflow:hidden;
  white-space:normal;line-height:1.35}
.sub{font-size:12px;color:var(--muted);font-family:var(--mono);margin-top:1px}
.pr{font-size:12.5px;font-weight:600;color:var(--accent);white-space:nowrap}
.row .pr{width:96px;overflow:hidden;text-overflow:ellipsis}
.pr.none{color:var(--dim);font-weight:400}
.when{font-size:12px;color:var(--dim);text-align:right;white-space:nowrap}

.dec-bar{display:flex;height:14px;border-radius:4px;overflow:hidden;
  background:var(--line2);margin:7px 0 8px}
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
.fail-stat .v{font-size:34px;font-weight:700;line-height:1.15;color:var(--bad);
  font-family:var(--mono);margin-top:3px}
.fail-recent{font-size:12.5px;color:var(--muted);margin-top:3px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.alarm{font-size:12.5px;padding:4px 0}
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
.pr-age.stale{color:var(--warn)}
.merge-row{display:flex;flex-wrap:wrap;gap:4px;align-items:baseline;
  padding:7px 0;border-top:1px solid var(--line2);font-size:12.5px;
  color:inherit;text-decoration:none;overflow-wrap:anywhere;transition:background .15s ease}
a.merge-row:hover{background:#f8fafc}
.merge-row .what{color:var(--muted)}
.merge-row .wait{white-space:nowrap;font-weight:600;color:var(--warn)}
.empty{color:var(--muted);font-size:12.5px}
.empty-line{font-size:12px;line-height:1.4;margin:0;padding:0}
.empty-line.stale{color:var(--warn)}
.alarm-banner{padding:11px 16px;margin-bottom:20px;
  border:1px solid rgba(220,38,38,.28);border-radius:10px;
  background:var(--bad-soft);color:#b91c1c;font-size:13.5px;font-weight:600}
.foot{margin-top:18px;font-size:12px;color:var(--dim)}

.now{display:flex;align-items:center;gap:12px;padding:11px 16px;
  margin-bottom:16px;border:1px solid var(--line);border-radius:10px;
  background:var(--panel);box-shadow:var(--shadow);font-size:13.5px}
#flow{margin-bottom:18px}
.flow-head{align-items:center}
.flow-meta{font-size:12.5px;color:var(--muted);white-space:nowrap}
.flow-body{padding:12px 18px 14px}
.flow-tracks{display:flex;flex-direction:column;gap:6px}
.flow-attempt{display:flex;flex-direction:column;gap:3px}
.flow-attempt-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px}
.flow-event{font-size:12px;color:var(--muted);text-decoration:none}
.flow-event:hover{color:var(--accent);text-decoration:none}
.flow-elapsed{font-size:12px;color:var(--muted);white-space:nowrap}
.flow-track{display:flex;align-items:flex-start;justify-content:space-between}
.flow-step{display:flex;flex-direction:column;align-items:center;gap:4px;
  flex:none;min-width:40px}
.flow-dot{width:14px;height:14px;border-radius:50%;background:var(--panel);
  border:2px solid var(--dim);box-sizing:border-box;flex:none}
.flow-step.done .flow-dot{background:var(--ok);border-color:var(--ok)}
.flow-step.current .flow-dot{background:var(--accent);border-color:var(--accent);
  box-shadow:0 0 0 4px rgba(13,148,136,.18);
  animation:flow-pulse 2s ease-out infinite}
.flow-label{font-size:11.5px;color:var(--muted);line-height:1;
  white-space:nowrap}
.flow-step.current .flow-label{color:var(--ink);font-weight:700}
.flow-line{flex:1;height:2px;margin-top:6px;background:var(--line);
  border-radius:1px;min-width:12px}
.flow-line.done{background:var(--ok)}
.flow-idle{display:flex;align-items:flex-start;justify-content:space-between;
  opacity:.6}
.flow-idle-step{display:flex;flex-direction:column;align-items:center;gap:4px;
  flex:none;min-width:40px}
.flow-idle-dot{width:8px;height:8px;border-radius:50%;background:#e3e6ec;
  flex:none}
.flow-idle-line{flex:1;height:2px;margin-top:3px;background:#e3e6ec;
  border-radius:1px;min-width:12px}
.flow-idle .flow-label{color:var(--dim)}
@keyframes flow-pulse{
  0%{box-shadow:0 0 0 4px rgba(13,148,136,.18),0 0 0 0 rgba(13,148,136,.30)}
  70%{box-shadow:0 0 0 4px rgba(13,148,136,.18),0 0 0 8px rgba(13,148,136,0)}
  100%{box-shadow:0 0 0 4px rgba(13,148,136,.18),0 0 0 0 rgba(13,148,136,0)}
}
.need-hint{font-size:12px;color:var(--dim);margin-top:4px}
.need-hint code,.foot code{font-family:var(--mono);
  font-size:12px;color:var(--accent)}

.page-head{display:flex;align-items:baseline;justify-content:space-between;
  gap:12px;flex-wrap:wrap;margin:0 0 16px}
.page-head h1{margin:0;font-size:22px;font-weight:650;letter-spacing:-.01em}
.page-head .s{font-size:12.5px;color:var(--muted)}
.list-row{padding:9px 0;border-top:1px solid var(--line2);font-size:13px;
  color:var(--ink2)}
.list-row:first-child{border-top:0}
a.list-row{display:block;color:inherit;text-decoration:none;transition:background .15s ease}
a.list-row:hover{background:#f8fafc;text-decoration:none}
.list-row .row-main{overflow-wrap:anywhere}
.appr-row{display:grid;grid-template-columns:56px 44px minmax(0,1fr) 92px;
  column-gap:10px;align-items:center;padding:9px 0;border-top:1px solid var(--line2);
  font-size:13px;color:inherit;text-decoration:none}
.appr-row:first-child{border-top:0}
a.appr-row{color:inherit;text-decoration:none;transition:background .15s ease}
a.appr-row:hover{background:#f8fafc;text-decoration:none}
.appr-row .appr-id{font-family:var(--mono);font-size:12.5px;color:var(--muted);
  white-space:nowrap}
.appr-row .appr-state{justify-self:center;font-size:11px;line-height:1.3;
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
.ev-head h1{margin:0;font-size:22px;font-weight:650;letter-spacing:-.01em}
.ev-meta{display:flex;align-items:center;gap:10px;flex-wrap:wrap;
  font-size:12.5px;color:var(--muted)}
.ev-meta .ev-badge{border:0;box-shadow:none;height:22px;padding:0 9px;
  border-radius:6px;font-size:12px;font-weight:700}
.ev-badge.merged,.ev-badge.done{background:var(--ok-soft);color:var(--ok)}
.ev-badge.pr,.ev-badge.wait{background:var(--warn-soft);color:var(--warn)}
.ev-badge.closed{background:#f1f5f9;color:var(--muted)}
.ev-badge.fail{background:var(--bad-soft);color:var(--bad)}
.ev-badge.run{background:var(--accent-soft);color:var(--accent)}
.ev-pr{font-size:12.5px;font-weight:600;color:var(--accent)}
.ev-id,.ev-range{font-family:var(--mono);color:var(--muted)}
.ev-id .ev-run{font-family:"Segoe UI","Microsoft YaHei",sans-serif;
  color:var(--muted);margin-right:2px}
.ev-attempts{color:var(--muted)}
.stack{display:flex;flex-direction:column;gap:16px}
.chip{display:inline-flex;align-items:center;gap:4px;font-size:12.5px;
  padding:2px 9px;border-radius:999px;border:1px solid var(--line);
  background:var(--panel);color:var(--ink2);white-space:nowrap}
a.chip{text-decoration:none}
a.chip:hover{border-color:var(--accent);color:var(--ink);text-decoration:none}
.chip.pr-chip{color:var(--accent);border-color:rgba(13,148,136,.35)}
.pr-row{display:grid;grid-template-columns:64px 88px minmax(0,1fr) auto auto;
  column-gap:10px;align-items:center;padding:8px 0;
  border-top:1px solid var(--line2);color:inherit;text-decoration:none;
  font-size:13px;transition:background .15s ease}
.pr-row:first-child{border-top:0}
a.pr-row:hover{background:#f8fafc;text-decoration:none}
.pr-row .pr-num{font-family:var(--mono);font-size:12.5px;font-weight:600;
  color:var(--accent);white-space:nowrap}
.pr-scope{display:inline-block;max-width:88px;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap;text-align:center;
  font-size:11px;line-height:1.3;padding:1px 6px;border-radius:999px;
  border:1px solid var(--line);background:var(--panel2);color:var(--muted);
  vertical-align:baseline}
.pr-row .pr-title{min-width:0;white-space:nowrap;overflow:hidden;
  text-overflow:ellipsis;color:var(--ink2)}
.pr-row .pr-date{grid-column:5;font-size:12px;color:var(--dim);
  white-space:nowrap;text-align:right}
.pr-row .badge.closed{flex:none}
.pr-row .badge.merged{flex:none;color:var(--ok);background:var(--ok-soft);
  border:1px solid rgba(22,163,74,.18)}
.io-chips{display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:4px 0 8px}
.io-row{display:grid;grid-template-columns:64px minmax(0,1fr) 124px 76px;
  column-gap:12px;align-items:start;padding:9px 0;border-top:1px solid var(--line2)}
.io-row:first-child{border-top:0}
.io-id{font-family:var(--mono);font-size:12.5px;color:var(--muted);
  white-space:nowrap}
.io-src{min-width:0}
.io-title{font-size:14px;font-weight:600;color:var(--ink);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.io-sub{font-size:12px;color:var(--muted);font-family:var(--mono);
  margin-top:1px}
.io-when{font-size:12px;color:var(--dim);white-space:nowrap}
.io-due{font-size:12px;color:var(--muted);white-space:nowrap;
  text-align:right;font-family:var(--mono)}
.ob-row{display:grid;grid-template-columns:88px 72px 34px minmax(0,1fr) 60px;
  column-gap:10px;align-items:start;padding:9px 0;
  border-top:1px solid var(--line2);font-size:13px}
.ob-row:first-child{border-top:0}
.ob-when{font-size:12px;color:var(--dim);white-space:nowrap}
.ob-attempts{font-family:var(--mono);font-size:12px;color:var(--warn);
  white-space:nowrap}
.ob-text{display:-webkit-box;-webkit-box-orient:vertical;
  -webkit-line-clamp:2;overflow:hidden;white-space:pre-wrap;
  overflow-wrap:anywhere;color:var(--ink2);font-size:13px;line-height:1.4;
  min-width:0}
.ob-event{font-family:var(--mono);font-size:12px;color:var(--accent);
  white-space:nowrap;text-align:right}
.badge.sent{color:var(--ok);background:var(--ok-soft);
  border:1px solid rgba(22,163,74,.16)}
.badge.queued{color:#475569;background:#f1f5f9;
  border:1px solid rgba(71,85,105,.14)}
.badge.failed{color:#b91c1c;background:#fee2e2;
  border:1px solid rgba(185,28,28,.14)}
.badge.throttled{color:#92400e;background:#fef3c7;
  border:1px solid rgba(180,83,9,.18)}
.prs-empty{margin:0;padding:9px 0;font-size:13px;color:var(--ok)}
.pr-note{margin:8px 0 0;font-size:12px;color:var(--dim)}
main.prs-main{max-width:1080px}
main.ev-list-main{max-width:1140px}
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
  font-family:"Segoe UI","Microsoft YaHei",sans-serif;margin-top:1px}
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
.fold{margin:4px 0 0;font-size:12.5px;color:var(--ink2)}
.fold-inline{margin:0;display:inline-block}
.fold summary{display:flex;align-items:center;gap:8px;list-style:none;
  cursor:pointer;color:var(--ink2);font-size:13px;padding:6px 10px;
  border-radius:8px;transition:background .15s ease}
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
  font:12.5px/1.55 "Segoe UI","Microsoft YaHei",sans-serif}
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
  gap:6px 10px;margin:8px 0 0;font-size:12.5px;align-items:baseline}
.change-dl dt{color:var(--muted)}
.change-dl dd{margin:0;min-width:0;font-family:var(--mono);font-size:12px;
  color:var(--ink2);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.change-code{font-family:var(--mono);font-size:12px;color:var(--ink2)}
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
  0%{background-color:rgba(13,148,136,.08)}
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
        : ss < 3600 ? "已 " + (ss / 60).toFixed(1) + " 分钟"
        : "已 " + (ss / 3600).toFixed(1) + " 小时";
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
