"""Local browser view + Chrome-extension ingest for xtracker-v2 (stdlib only).

Serves on 127.0.0.1 only:
  GET  /           HTML table
  GET  /api/table  JSON snapshot
  POST /api/ingest batch of scraped posts (optional shared-secret header)
  POST /api/clear  wipe today's session

Requests must target Host 127.0.0.1/localhost and come from this page, a Chrome
extension, or a non-browser client (no Origin header); other websites get 403.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, time as dtime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, Optional
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

STATE = {"payload": {"rows": [], "summary": {}, "asof": "", "status": "starting", "flagged": []}}
_LOCK = threading.Lock()
_INGEST_CB: Optional[Callable[[list], dict]] = None
_CLEAR_CB: Optional[Callable[[], dict]] = None
_SECRET = ""
# Changes on every server start; open tabs compare it and reload to pick up new page code.
_BUILD = str(int(time.time()))


# What the Chrome extension last reported about reading posts (epoch seconds).
ET = ZoneInfo("America/New_York")
FEED_START, FEED_END = dtime(9, 0), dtime(16, 0)   # weekdays ET; outside this a quiet feed is normal
FEED_QUIET = 180
_FEED = {"watch": False, "started": 0.0, "contact": 0.0, "last_read": 0.0, "running": True, "seconds": 30}


def note_feed(feed, now: float | None = None):
    """Record the "feed" object the extension sends with every ingest and heartbeat."""
    if not isinstance(feed, dict):
        return
    now = time.time() if now is None else now
    num = lambda v: float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 0.0
    with _LOCK:
        _FEED["contact"] = now
        _FEED["last_read"] = max(_FEED["last_read"], min(num(feed.get("lastRead")) / 1000, now))
        _FEED["running"] = feed.get("running") is not False
        _FEED["seconds"] = num(feed.get("seconds")) or 30


def feed_warning(now: float | None = None) -> str:
    """Dashboard warning when posts stopped being read, else "". Caller holds _LOCK."""
    f, now = _FEED, time.time() if now is None else now
    d = datetime.fromtimestamp(now, ET)
    if not f["watch"] or d.weekday() >= 5 or not FEED_START <= d.time() < FEED_END:
        return ""
    opened = d.replace(hour=FEED_START.hour, minute=FEED_START.minute, second=0, microsecond=0).timestamp()
    if now - max(f["last_read"], f["started"], opened) < max(FEED_QUIET, f["seconds"] * 2 + 60):
        return ""
    if f["last_read"]:
        r = datetime.fromtimestamp(f["last_read"], ET)
        when = f"since {r:%I:%M %p}".replace("since 0", "since ") + ("" if r.date() == d.date() else f" on {r:%b %d}")
        msg = f"No posts read {when} ET."
    else:
        msg = "No posts read yet."
    if now - f["contact"] > FEED_QUIET:
        return msg + " The Chrome extension is not responding: check that Chrome is open and the extension is on."
    if not f["running"]:
        return msg + " The extension is stopped: open its viewer and press Start."
    return msg + " X may be blank; its tab reloads by itself. If this stays, open the X tab and press F5."


def publish(payload: dict):
    with _LOCK:
        STATE["payload"] = payload


def set_ingest_handler(cb: Callable[[list], dict] | None, secret: str = "", clear_cb: Callable[[], dict] | None = None,
                       watch_feed: bool = False):
    """Register ingest (+ optional clear) callbacks for the Chrome extension / ops."""
    global _INGEST_CB, _CLEAR_CB, _SECRET
    _INGEST_CB = cb
    _CLEAR_CB = clear_cb
    _FEED.update(watch=watch_feed, started=time.time())
    _SECRET = secret or os.environ.get("XTRACKER_INGEST_SECRET", "")


# Visual target: tg-labs.netlify.app/#watchlist — same phosphor desk, Watchlist layout
# (vhead + filter chips + full-width .dt table). No Method section. Data columns unchanged.
PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#000000">
<title>xtracker v2 · Watchlist</title>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=VT323&family=IBM+Plex+Mono:wght@400;500;600&display=swap">
<style>
:root{
  color-scheme:dark;
  --bg:#000; --panel:#020604; --panel2:#04100a; --line:#0d2416; --line2:#1a4a2c;
  --ink:#eafff1; --dim:#8fb39c; --faint:#4f6b59;
  --amber:#39ff88; --amber2:#9dffc3; --gold:#ffe14d; --cyan:#4fd8ff;
  --up:#39ff88; --down:#ff4f4f;
  --num:"VT323","IBM Plex Mono",ui-monospace,Menlo,monospace;
  --mono:"IBM Plex Mono",ui-monospace,Menlo,Consolas,monospace;
  --head:"IBM Plex Mono",ui-monospace,Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg)}
body{color:var(--ink);font-family:var(--mono);font-size:14px;line-height:1.55;
  text-shadow:0 0 1px rgba(255,255,255,.2)}
body::after{content:"";position:fixed;inset:0;pointer-events:none;z-index:50;
  background:repeating-linear-gradient(to bottom,rgba(0,0,0,0) 0,rgba(0,0,0,0) 2px,rgba(0,0,0,.16) 3px),
  radial-gradient(ellipse at center,rgba(0,0,0,0) 65%,rgba(0,0,0,.45) 100%)}
.wrap{max-width:1760px;margin:0 auto;padding:0 max(24px,env(safe-area-inset-left,0px))}
@media (max-width:700px){.wrap{padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}}
.top{position:sticky;top:0;z-index:20;background:rgba(0,0,0,.96);border-bottom:1px solid var(--line2)}
.top .wrap{display:flex;align-items:center;gap:18px;flex-wrap:wrap;padding-block:10px}
.brand{font-family:var(--head);font-weight:600;letter-spacing:.08em;font-size:17px;color:var(--amber);
  text-shadow:0 0 6px rgba(57,255,136,.45);text-transform:uppercase}
.brand .tag{font-weight:400;font-size:11px;color:var(--dim);letter-spacing:.12em;margin-left:10px;text-transform:uppercase}
.stamp{margin-left:auto;font-size:12px;border:1px solid var(--line2);padding:5px 10px;color:var(--dim);max-width:100%}
main.view{padding:18px 0 48px;position:relative;z-index:1;display:grid;grid-template-columns:minmax(0,1fr);gap:12px}
.vhead{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;flex-wrap:wrap}
.vhead h1{font-family:var(--head);font-weight:600;color:#fff;text-transform:uppercase;
  text-shadow:0 0 8px rgba(57,255,136,.4);font-size:clamp(22px,2.6vw,32px);letter-spacing:.02em;line-height:1.05;margin:0}
.chips{display:flex;gap:6px;flex-wrap:wrap;align-items:center}
.chips .sep{width:1px;height:16px;background:var(--line2);margin:0 2px}
.chip{font:inherit;background:transparent;border:1px solid var(--line2);color:var(--dim);padding:4px 10px;cursor:pointer;font-size:12px}
.chip:hover{border-color:var(--amber);color:var(--amber2)}
.chip[aria-pressed="true"]{color:#000;background:var(--amber);border-color:var(--amber);text-shadow:none}
.kpis{display:flex;flex-wrap:wrap;align-items:baseline;gap:2px 14px;padding:6px 0 2px;border-bottom:1px solid var(--line);min-width:0}
.kpi{display:inline-flex;align-items:baseline;gap:6px;white-space:nowrap;min-width:0}
.kpi .k{color:var(--dim);font-size:10px;letter-spacing:.06em;text-transform:uppercase}
.kpi .v{font-family:var(--num);font-size:18px;line-height:1;color:var(--ink)}
.kpi .v.up{color:var(--up)}.kpi .v.down{color:var(--down)}.kpi .v.hi{color:var(--amber)}.kpi .v.mid{color:var(--gold)}.kpi .v.lo{color:var(--down)}
.panel{background:var(--panel);border:1px solid var(--line);min-width:0;margin-top:2px}
.tw{overflow-x:auto}
table.dt{width:100%;border-collapse:collapse;font-size:12.5px;font-variant-numeric:tabular-nums}
.dt th,.dt td{padding:9px 12px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
.dt th{font-family:var(--head);font-weight:600;letter-spacing:.08em;text-transform:uppercase;font-size:11px;
  color:var(--amber);background:#03150b;position:sticky;top:0;cursor:pointer;user-select:none}
.dt th:hover{color:var(--amber2)}
.dt th.sort-on{color:#fff}
.dt tbody tr:hover td{background:rgba(57,255,136,.06)}
.dt td.why{white-space:normal;max-width:min(42vw,640px);min-width:240px;color:var(--dim);line-height:1.4;overflow-wrap:anywhere}
.dt td.poster{white-space:normal;max-width:320px;line-height:1.45}
.dt td.num{font-family:var(--num);font-size:17px;letter-spacing:.02em}
.av{width:28px;height:28px;border-radius:50%;vertical-align:middle;margin-right:6px;object-fit:cover;
  background:var(--line);border:1px solid var(--line2);flex-shrink:0}
.poster-chip{display:inline-flex;align-items:center;gap:2px;margin:2px 10px 2px 0;white-space:nowrap;max-width:100%}
tr.grp td{background:#1a0812;color:#ff7ab8;font-family:var(--head);font-weight:600;letter-spacing:.08em;
  text-transform:uppercase;font-size:11px;padding:7px 12px;border-bottom:1px solid #4a1835}
tr.grp td .n{color:#c48aa8;font-weight:400;margin-left:8px;letter-spacing:.04em}
tr.grp td .best{color:#ffb3d4;font-family:var(--num);font-size:15px;font-weight:400;margin-left:10px;text-transform:none}
tr.sec td{background:#061812;color:var(--cyan);font-family:var(--head);font-weight:600;letter-spacing:.1em;
  text-transform:uppercase;font-size:12px;padding:10px 12px;border-bottom:1px solid #0e3a2c}
tr.sec td .n{color:var(--dim);font-weight:400;margin-left:8px;letter-spacing:.04em}
tr.C td.cp,tr.C td.tk{color:var(--up);font-weight:600}
tr.P td.cp,tr.P td.tk{color:var(--down);font-weight:600}
tr.multi td.tk{text-shadow:0 0 6px rgba(57,255,136,.35)}
.hi{color:var(--amber);font-weight:600}.mid{color:var(--gold)}.lo{color:var(--down);opacity:.9}
.move{font-size:14px;font-weight:700;margin-left:4px;vertical-align:middle}
.move.up{color:var(--up)}.move.down{color:var(--down)}.move.flat{color:var(--dim)}
.peak-pct{color:var(--dim);font-size:11px;margin-left:4px}
.tg-green{color:#39ff88;font-weight:600}
.tg-orange{color:#ff9a3c;font-weight:600}
.tg-yellow{color:#ffe14d;font-weight:600}
tr.tg-green{box-shadow:inset 3px 0 0 #39ff88;background:rgba(57,255,136,.07)}
tr.tg-orange{box-shadow:inset 3px 0 0 #ff9a3c;background:rgba(255,154,60,.07)}
tr.tg-yellow{box-shadow:inset 3px 0 0 #ffe14d;background:rgba(255,225,77,.06)}
tr.tg-hit td.tk{font-weight:700}
.tg-badge{display:inline-block;font-family:var(--head);font-size:10px;font-weight:600;letter-spacing:.08em;
  text-transform:uppercase;padding:1px 6px;margin-right:6px;border:1px solid;line-height:1.4;vertical-align:middle}
.tg-badge.tg-green{color:#03150b;background:#39ff88;border-color:#39ff88;text-shadow:none}
.tg-badge.tg-orange{color:#1a0c00;background:#ff9a3c;border-color:#ff9a3c;text-shadow:none}
.tg-badge.tg-yellow{color:#1a1600;background:#ffe14d;border-color:#ffe14d;text-shadow:none}
.ag{display:inline-block;font-family:var(--head);font-size:10px;font-weight:600;letter-spacing:.08em;
  padding:1px 6px;border:1px solid;line-height:1.4;text-shadow:none}
.ag.TAKE{color:#03150b;background:#39ff88;border-color:#39ff88}
.ag.WATCH{color:#1a1600;background:#ffe14d;border-color:#ffe14d}
.ag.SKIP{color:#ff8a8a;background:transparent;border-color:#5a1f1f}
.ag-src{color:var(--faint);font-size:10px;margin-left:4px}
.plan{display:block;color:var(--dim);font-size:11px;margin-top:2px}
.ag-why{color:var(--ink)}
a.who{color:inherit}
.ent{color:var(--dim);font-size:12px}
.legend{font-size:11px;letter-spacing:.04em;color:var(--faint)}
.legend .tg,.legend .tg-badge{margin-right:10px}
.tag{color:var(--faint)}.reason{color:var(--gold)}
.flag-tag{color:var(--amber2);font-size:11px;letter-spacing:.04em;margin-left:6px}
a{color:var(--cyan);text-decoration:none}a:hover{color:var(--amber2);text-decoration:underline}
.empty{padding:12px;color:var(--dim);font-size:13px;margin:0}
#st{color:var(--faint);font-size:11px;letter-spacing:.04em;margin:0}
.foot{color:var(--faint);font-size:11px;letter-spacing:.04em;max-width:80ch}
[hidden]{display:none!important}
.pulse{padding:14px;display:grid;gap:14px}
.pulse h2{font-family:var(--head);font-size:11px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;color:var(--amber);margin:0 0 6px}
.flow .meta{color:var(--dim);font-size:12px;margin-bottom:4px}
.flow .fh{display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap}
.up-t{color:var(--up)}.dn-t{color:var(--down)}
.flow svg{width:100%;height:134px;display:block}
.pulse .ax{position:relative;height:16px;color:var(--faint);font-size:10px}
.pulse .ax span{position:absolute;top:2px}
.pulse .hit:hover{fill:rgba(57,255,136,.10)}
.lg{display:flex;flex-wrap:wrap;gap:14px;color:var(--dim);font-size:11px;margin-top:4px}
.lg i{display:inline-block;width:10px;height:10px;margin-right:5px;vertical-align:-1px;border-radius:2px}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:10px}
.card{border:1px solid var(--line2);background:var(--panel2);padding:10px 12px;display:grid;gap:6px;cursor:pointer}
.card:hover{border-color:var(--amber)}
.card .hd{display:flex;align-items:baseline;gap:8px}
.card .tk{font-family:var(--head);font-weight:600;font-size:18px;color:#fff}
.card .px{font-family:var(--num);font-size:17px;color:var(--dim)}
.bias{margin-left:auto;font-family:var(--head);font-size:10px;font-weight:600;letter-spacing:.08em;padding:1px 6px;border:1px solid;text-shadow:none}
.bias.bull{color:#03150b;background:var(--up);border-color:var(--up)}
.bias.bear{color:#fff;background:#b52a2a;border-color:#ff4f4f}
.bias.mixed{color:var(--gold);border-color:#5a5020}
.split{display:flex;height:10px;gap:2px}
.split span{border-radius:2px;min-width:2px}
.split .c{background:var(--up)}.split .p{background:var(--down)}
.cnt{display:flex;justify-content:space-between;font-size:12px;color:var(--dim)}
.cnt b{font-family:var(--num);font-size:16px;font-weight:400;color:var(--ink)}
.card svg{width:100%;height:34px;display:block}
.card .stx{display:flex;flex-wrap:wrap;gap:4px}
.card .stx span{font-size:11px;border:1px solid var(--line2);padding:0 5px;color:var(--ink)}
.card .stx span.C{border-color:#1f6b40}.card .stx span.P{border-color:#6b1f1f}
.card .ft{font-size:11px;color:var(--faint)}
#feedwarn{margin:0 0 12px;padding:8px 12px;border:1px solid var(--down);color:var(--down);font-weight:600}
</style>
</head>
<body>
<header class="top"><div class="wrap">
  <div class="brand">xtracker v2<span class="tag">watchlist</span></div>
  <div class="stamp" id="asof">—</div>
</div></header>
<main class="wrap view">
  <div class="vhead">
    <div><h1 id="title">Live contracts</h1></div>
    <div class="chips">
      <div class="chips" id="filters" role="group" aria-label="Scope">
        <button type="button" class="chip" data-f="live" aria-pressed="true">Live</button>
        <button type="button" class="chip" data-f="top" aria-pressed="false">Top</button>
        <button type="button" class="chip" data-f="take" aria-pressed="false">Take</button>
        <button type="button" class="chip" data-f="flagged" aria-pressed="false">Flagged</button>
        <button type="button" class="chip" data-f="all" aria-pressed="false">All</button>
        <button type="button" class="chip" data-f="swing" aria-pressed="false">Swing</button>
      </div>
      <span class="sep" id="sep-kinds" aria-hidden="true"></span>
      <div class="chips" id="kinds" role="group" aria-label="Ticker kind">
        <button type="button" class="chip" data-kind="both" aria-pressed="true">Both</button>
        <button type="button" class="chip" data-kind="stocks" aria-pressed="false">Stocks</button>
        <button type="button" class="chip" data-kind="etfs" aria-pressed="false">ETFs</button>
      </div>
      <span class="sep" id="sep-layouts" aria-hidden="true"></span>
      <div class="chips" id="layouts" role="group" aria-label="Layout">
        <button type="button" class="chip" data-l="list" aria-pressed="false">Complete list</button>
        <button type="button" class="chip" data-l="group" aria-pressed="true">Group by ticker</button>
        <button type="button" class="chip" data-l="pulse" aria-pressed="false" title="One card per ticker: calls vs puts and how they built up over the day">Pulse</button>
      </div>
    </div>
  </div>

  <p id="feedwarn" role="alert" hidden></p>
  <div class="kpis" id="sum"></div>
  <p id="st"></p>

  <section class="panel" id="live-panel">
    <div class="pulse" id="pulse" hidden></div>
    <div class="tw" id="live-table"><table class="dt"><thead><tr>
      <th data-k="time">Time ET</th><th data-k="added">Added</th><th data-k="ticker">Ticker</th><th data-k="type">C/P</th><th data-k="strike">Strike</th>
      <th data-k="expiry">Expiry</th><th data-k="entry">Entry</th><th data-k="opt">Opt last/mid</th><th data-k="peak">Peak</th><th data-k="underlying">Undl</th>
      <th data-k="dist">Dist %</th><th data-k="posters">#Post</th><th data-k="conf">Conf</th><th data-k="agent" title="Take / Watch / Skip from the agent: contract numbers first, TraderGrader second. Advice only, never places orders.">Agent</th><th data-k="grade">TG</th><th>Poster(s)</th><th>Why / flags</th><th>Post</th>
    </tr></thead><tbody id="tb"></tbody></table></div>
    <p class="empty" id="empty" hidden>No live contracts with a real strike and call/put.</p>
  </section>

  <section class="panel" id="flag-panel" hidden>
    <div class="tw"><table class="dt"><thead><tr>
      <th>Time ET</th><th>TG</th><th>Why</th><th>Poster</th><th>Note</th><th>Post</th>
    </tr></thead><tbody id="fb"></tbody></table></div>
    <p class="empty" id="fempty" hidden>No flagged notes.</p>
  </section>

  <p class="legend">TraderGrader · <span class="tg-badge tg-green">TG #</span> in the TG column + tinted row when listed · poster avatars when known (ingest or unavatar) · <span class="tg tg-green">green</span><span class="tg tg-orange">orange</span><span class="tg tg-yellow">yellow</span> handles. Edit tradergrader.json to add.</p>
  <p class="foot">xtracker-v2 · watchlist desk · auto-refresh every few seconds · not financial advice</p>
</main>
<script>
let rows=[],flagged=[],sk="conf",asc=false,view="live",savedSort=null,pulseFocus=null;
const TITLES={flagged:"Flagged",all:"Watchlist",top:"Top traders",live:"Live contracts",swing:"Swing contracts",take:"Agent: Take"};
const LAYOUT_KEY="xtracker-v2-layout";
const KIND_KEY="xtracker-v2-kind";
const ETF_TICKERS=new Set(["SPY","QQQ","IWM","SPX","SPXW","XSP","NDX","RUT","VIX","DIA","TQQQ","SQQQ","UVXY","VXX"]);
let layout=(()=>{try{const v=localStorage.getItem(LAYOUT_KEY);return v==="list"||v==="group"||v==="pulse"?v:"group"}catch(e){return"group"}})();
let kind=(()=>{try{const v=localStorage.getItem(KIND_KEY);return v==="stocks"||v==="etfs"||v==="both"?v:"both"}catch(e){return"both"}})();
const f=x=>x==null?"-":x;
function esc(s){return String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]))}
function isEtf(t){return ETF_TICKERS.has(String(t||"").toUpperCase())}
function todayEt(){return new Date().toLocaleDateString("en-CA",{timeZone:"America/New_York"})}
// Keyed on the Added column (first time the contract was posted, ET).
function postedToday(o){
  const t=todayEt();
  if(o.added_sort)return String(o.added_sort).slice(0,10)===t;
  const m=/^(\d{2})\/(\d{2})/.exec(String(o.added||""));
  return !!m&&`${m[1]}/${m[2]}`===t.slice(5,7)+"/"+t.slice(8,10);
}
function visibleRows(){
  // Swing tab = swing-bucket rows plus anything carried over from an earlier day
  // (e.g. a swing that reached its expiry today). Every other tab = today's 0DTE posts only.
  let list=view==="swing"?rows.filter(o=>o.bucket==="swing"||!postedToday(o)):rows.filter(o=>o.bucket!=="swing"&&postedToday(o));
  if(view==="top") list=list.filter(o=>o.band==="green");
  if(view==="take") list=list.filter(o=>o.agent&&o.agent.action==="TAKE");
  if(kind==="stocks") list=list.filter(o=>!isEtf(o.ticker));
  else if(kind==="etfs") list=list.filter(o=>isEtf(o.ticker));
  return list;
}
function setView(v,redraw){
  if(v==="top"&&view!=="top"){savedSort={sk,asc};sk="grade";asc=false}
  else if(view==="top"&&v!=="top"&&savedSort){sk=savedSort.sk;asc=savedSort.asc;savedSort=null}
  view=v;
  document.querySelectorAll("#filters .chip").forEach(c=>c.setAttribute("aria-pressed",String(c.dataset.f===v)));
  const live=document.getElementById("live-panel"), fl=document.getElementById("flag-panel");
  const showLive=v==="live"||v==="all"||v==="top"||v==="swing"||v==="take", showFl=v==="flagged"||v==="all";
  live.hidden=!showLive; fl.hidden=!showFl;
  pulseFocus=null;
  document.getElementById("title").textContent=TITLES[v]||"Live contracts";
  syncLayoutChips();
  if(redraw!==false) draw();
}
function setKind(k){
  kind=(k==="stocks"||k==="etfs")?k:"both";
  try{localStorage.setItem(KIND_KEY,kind)}catch(e){}
  syncLayoutChips();
  draw();
}
function setLayout(l){
  layout=l==="list"||l==="pulse"?l:"group";
  try{localStorage.setItem(LAYOUT_KEY,layout)}catch(e){}
  syncLayoutChips();
  draw();
}
function syncLayoutChips(){
  const show=view==="live"||view==="all"||view==="top"||view==="swing"||view==="take";
  document.getElementById("layouts").hidden=!show;
  document.getElementById("kinds").hidden=!show;
  document.getElementById("sep-layouts").hidden=!show;
  document.getElementById("sep-kinds").hidden=!show;
  document.querySelectorAll("#layouts .chip").forEach(c=>c.setAttribute("aria-pressed",String(c.dataset.l===layout)));
  document.querySelectorAll("#kinds .chip").forEach(c=>c.setAttribute("aria-pressed",String(c.dataset.kind===kind)));
}
function tgBadge(band,grade){
  if(!band)return"";
  const n=grade!=null?` #${grade}`:"";
  return `<span class="tg-badge tg-${band}" title="TraderGrader ${band}${n}">TG${n}</span>`;
}
function avatarHtml(handle,avatar){
  const h=String(handle||"").replace(/^@/,"").trim();
  if(!h)return"";
  const src=avatar||("https://unavatar.io/twitter/"+encodeURIComponent(h)+"?fallback=false");
  return `<img class="av" src="${esc(src)}" alt="" width="28" height="28" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">`;
}
function posterHtml(o){
  const list=(o.marks&&o.marks.length)?o.marks:(o.handles||[]).map(h=>({handle:h}));
  return list.map(p=>{
    const who=p.band?`<span class="tg tg-${p.band}">@${esc(p.handle)}</span>`:`@${esc(p.handle)}`;
    const name=p.url?`<a class="who" href="${esc(p.url)}" target="_blank" rel="noopener">${who}</a>`:who;
    const ent=p.entry!=null?` <span class="ent">${esc(p.entry)}</span>`:"";
    return `<span class="poster-chip">${avatarHtml(p.handle,p.avatar)}${name}${ent}</span>`;
  }).join("");
}
function moveArrow(m){
  if(m==="up")return`<span class="move up" title="at session peak">▲</span>`;
  if(m==="down")return`<span class="move down" title="below session peak">▼</span>`;
  return"";
}
function peakHtml(o){
  if(o.peak==null)return`<td class="num">-</td>`;
  const pct=o.peak_pct==null?"":` <span class="peak-pct">(${o.peak_pct>=0?"+":""}${o.peak_pct}%)</span>`;
  return`<td class="num">${f(o.peak)}${pct}</td>`;
}
const AG_RANK={TAKE:3,WATCH:2,SKIP:1};
function agentHtml(a){
  if(!a)return`<td>-</td>`;
  const src=a.source&&a.source!=="rules"?`<span class="ag-src">${a.source==="claude"?"AI":esc(a.source.replace(/^rules \(|\)$/g,""))}</span>`:"";
  const plan=a.entry!=null&&a.action!=="SKIP"?`<span class="plan">E ${f(a.entry)} · S ${f(a.stop)} · T ${f(a.target)}</span>`:"";
  return `<td title="${esc(a.action+": "+a.reason+(a.score!=null?" (score "+a.score+")":""))}"><span class="ag ${esc(a.action)}">${esc(a.action)}</span>${src}${plan}</td>`;
}
function rowHtml(o){const cc=o.conf>=75?"hi":o.conf>=50?"mid":"lo";
const tags=(o.flags&&o.flags.length)?` <span class="tag">[${esc(o.flags.join(","))}]</span>`:"";
const tg=o.grade?`<td class="num">${tgBadge(o.band,o.grade)}</td>`:`<td class="num">-</td>`;
const tgCls=o.band?` tg-${o.band} tg-hit`:"";
return `<tr class="${o.type}${o.posters>=2?" multi":""}${tgCls}"><td class="num">${o.time}</td><td class="num">${esc(o.added||"—")}</td><td class="tk">${esc(o.ticker)}</td><td class="cp">${o.type=="C"?"CALL":"PUT"}</td>
<td class="num">${o.strike}</td><td>${esc(o.expiry)}</td><td class="num">${f(o.entry)}</td><td class="num">${esc(o.opt)}${moveArrow(o.move)}</td>${peakHtml(o)}<td class="num">${f(o.underlying)}</td><td class="num">${o.dist==null?"-":o.dist.toFixed(2)}</td>
<td class="num">${o.posters}</td><td class="num ${cc}">${o.conf}</td>${agentHtml(o.agent)}${tg}<td class="poster">${posterHtml(o)}</td><td class="why">${o.agent?`<span class="ag-why">${esc(o.agent.reason)}</span> · `:""}${esc(o.why)}${tags}</td>
<td>${o.url?`<a href="${esc(o.url)}" target="_blank" rel="noopener">post</a>`:""}</td></tr>`}
function cmpVal(a,b,k){let x=a[k],y=b[k];if(k==="ticker"){x=(x||"").toString().toUpperCase();y=(y||"").toString().toUpperCase();return x<y?-1:x>y?1:0}
if(k==="added"){x=a.added_sort||a.added||"";y=b.added_sort||b.added||"";return x<y?-1:x>y?1:0}
if(k==="agent"){x=a.agent?AG_RANK[a.agent.action]||0:0;y=b.agent?AG_RANK[b.agent.action]||0:0;return x>y?1:x<y?-1:0}
if(k==="grade"){x=a.grade==null?-1e9:-a.grade;y=b.grade==null?-1e9:-b.grade;return x>y?1:x<y?-1:0}
x=x==null?-1e9:x;y=y==null?-1e9:y;return x>y?1:x<y?-1:0}
function sortRows(list){
  return [...list].sort((a,b)=>{const d=cmpVal(a,b,sk)*(asc?1:-1);return d||cmpVal(b,a,"conf")});
}
function groupRows(list){
  const by={};for(const o of list){const t=(o.ticker||"?").toUpperCase();(by[t]||(by[t]=[])).push(o)}
  const groups=Object.keys(by).map(t=>{
    const items=sortRows(by[t]);
    const best=Math.max(...items.map(i=>i.conf==null?-1e9:i.conf));
    const bestGrade=Math.min(...items.map(i=>i.grade==null?1e9:i.grade));
    return{t,items,best,bestGrade,n:items.length}});
  if(sk==="ticker")groups.sort((a,b)=>asc?a.t.localeCompare(b.t):b.t.localeCompare(a.t));
  else if(sk==="grade")groups.sort((a,b)=>a.bestGrade-b.bestGrade||a.t.localeCompare(b.t));
  else groups.sort((a,b)=>b.best-a.best||a.t.localeCompare(b.t));
  return groups;
}
function renderBucket(parts,label,list,showHeader){
  if(!list.length)return;
  if(showHeader)parts.push(`<tr class="sec"><td colspan="18">${esc(label)}<span class="n">${list.length} contract${list.length===1?"":"s"}</span></td></tr>`);
  if(layout==="list"){for(const o of sortRows(list))parts.push(rowHtml(o));return}
  for(const g of groupRows(list)){
    parts.push(`<tr class="grp"><td colspan="18">${esc(g.t)}<span class="n">${g.n} contract${g.n===1?"":"s"}</span><span class="best">best ${g.best<-1e8?"—":g.best}</span></td></tr>`);
    for(const o of g.items)parts.push(rowHtml(o));
  }
}
function renderHorizon(parts,horizonLabel,list,showHorizon,showKindSplit){
  if(!list.length)return;
  if(showHorizon)parts.push(`<tr class="sec"><td colspan="18">${esc(horizonLabel)}<span class="n">${list.length} contract${list.length===1?"":"s"}</span></td></tr>`);
  const etfs=list.filter(o=>isEtf(o.ticker));
  const stocks=list.filter(o=>!isEtf(o.ticker));
  if(kind==="etfs")renderBucket(parts,"ETFs / indexes",etfs,false);
  else if(kind==="stocks")renderBucket(parts,"Stocks",stocks,false);
  else{
    // Nested under 0DTE / Swing: always label kind when Both + both horizons present.
    renderBucket(parts,"ETFs / indexes",etfs,showKindSplit);
    renderBucket(parts,"Stocks",stocks,showKindSplit);
  }
}

// ---- Pulse: per-ticker call/put balance + intraday flow. Each poster on a contract counts as one call. ----
const BK_KEY="xtracker-v2-bucket", OPEN=9*60+30, CLOSE=16*60;
let BK=(()=>{try{const v=+localStorage.getItem(BK_KEY);return [1,5,15].includes(v)?v:1}catch(e){return 1}})();
function nowEtMin(){const [h,m]=new Date().toLocaleTimeString("en-GB",{timeZone:"America/New_York",hour12:false}).split(":");return (+h)*60+(+m)}
function minOf(o){const m=/(\d{2}):(\d{2})$/.exec(String(o.added_sort||o.added||""));return m?(+m[1])*60+(+m[2]):null}
// This row's own posters. o.posters is the whole contract's count, repeated on each of its callout-minute rows.
function weight(o){return Math.max(1,(o.handles||[]).length)}
function bucketsFor(list){
  let lo=OPEN,hi=CLOSE;
  for(const o of list){const m=minOf(o);if(m==null)continue;lo=Math.min(lo,m);hi=Math.max(hi,m+1)}
  lo=Math.floor(lo/BK)*BK;hi=Math.ceil(hi/BK)*BK;
  const n=Math.max(1,(hi-lo)/BK);
  return{lo,n,c:new Array(n).fill(0),p:new Array(n).fill(0)};
}
function fillBuckets(b,list){
  for(const o of list){const m=minOf(o);if(m==null)continue;
    const i=Math.min(b.n-1,Math.max(0,Math.floor((m-b.lo)/BK)));
    (o.type==="C"?b.c:b.p)[i]+=weight(o)}
  return b;
}
const hhmm=m=>`${String(Math.floor(m/60)).padStart(2,"0")}:${String(m%60).padStart(2,"0")}`;
function flowSvg(b,h,axis){
  const W=Math.max(260,b.n*14), pad=0, mid=(h-pad)/2, max=Math.max(1,...b.c,...b.p), bw=W/b.n;
  const sc=v=>Math.max(2,v/max*(mid-2));
  let ax="", g=`<line x1="0" x2="${W}" y1="${mid}" y2="${mid}" stroke="var(--line2)" stroke-width="1"/>`;
  for(let i=0;i<b.n;i++){
    const gap=bw>6?2:bw>3?1:0, x=i*bw+gap/2, w=Math.max(1,bw-gap), c=b.c[i], p=b.p[i], t0=b.lo+i*BK;
    if(c)g+=`<rect x="${x}" y="${mid-1-sc(c)}" width="${w}" height="${sc(c)}" rx="2" fill="var(--up)"/>`;
    if(p)g+=`<rect x="${x}" y="${mid+1}" width="${w}" height="${sc(p)}" rx="2" fill="var(--down)"/>`;
    if(c||p)g+=`<rect class="hit" x="${i*bw}" y="0" width="${bw}" height="${h-pad}" fill="transparent"><title>${hhmm(t0)}–${hhmm(t0+BK)} ET · ${c} call${c===1?"":"s"} · ${p} put${p===1?"":"s"}</title></rect>`;
    if(axis&&t0%60===0)ax+=`<span style="left:${(i/b.n*100).toFixed(2)}%">${hhmm(t0)}</span>`;
  }
  const nm=nowEtMin();
  if(postedToday({added_sort:todayEt()})&&nm>=b.lo&&nm<=b.lo+b.n*BK){const nx=(nm-b.lo)/BK*bw;g+=`<line x1="${nx}" x2="${nx}" y1="0" y2="${h-pad}" stroke="var(--cyan)" stroke-width="${Math.max(1,W/700)}" stroke-dasharray="3 3" opacity=".7"><title>now ${hhmm(nm)} ET</title></line>`}
  return `<svg viewBox="0 0 ${W} ${h}" preserveAspectRatio="none" role="img" aria-label="calls above the line, puts below, per ${BK} min">${g}</svg>`+(axis?`<div class="ax">${ax}</div>`:"");
}
function biasOf(c,p){const t=c+p;if(!t)return["mixed","—"];const n=(c-p)/t;
  return n>=.33?["bull","BULLISH"]:n<=-.33?["bear","BEARISH"]:["mixed","MIXED"]}
let pulseHtml="";
function drawPulse(list){
  const el=document.getElementById("pulse");
  if(!list.length){el.innerHTML=pulseHtml="";return}
  const timed=list.filter(postedToday);
  const nt=new Set(timed.map(o=>(o.ticker||"?").toUpperCase())).size;
  const all=fillBuckets(bucketsFor(timed),timed);
  const C=all.c.reduce((a,b)=>a+b,0), P=all.p.reduce((a,b)=>a+b,0), [bc,bl]=biasOf(C,P);
  const by={};for(const o of list){const t=(o.ticker||"?").toUpperCase();(by[t]||(by[t]=[])).push(o)}
  const groups=Object.entries(by).map(([t,items])=>{
    let c=0,p=0;const handles=new Set(),strikes={};
    for(const o of items){const w=weight(o);if(o.type==="C")c+=w;else p+=w;
      for(const m of (o.marks||[]))handles.add(m.handle);for(const h of (o.handles||[]))handles.add(h);
      const k=`${o.strike}${o.type}`;strikes[k]=(strikes[k]||0)+w}
    const top=Object.entries(strikes).sort((a,b)=>b[1]-a[1]).slice(0,5);
    const last=items.map(o=>o.added_sort||"").sort().pop()||"";
    const und=items.find(o=>o.underlying!=null);
    return{t,items,c,p,n:c+p,handles:handles.size,best:Math.max(...items.map(o=>o.conf??0)),
      take:items.filter(o=>o.agent&&o.agent.action==="TAKE").length,top,last:last.slice(11),und:und?und.underlying:null}});
  groups.sort((a,b)=>b.n-a.n||b.best-a.best||a.t.localeCompare(b.t));
  const nm=nowEtMin(), recent=timed.filter(o=>{const m=minOf(o);return m!=null&&nm-m>=0&&nm-m<15});
  const rc=recent.filter(o=>o.type==="C").reduce((a,o)=>a+weight(o),0), rp=recent.filter(o=>o.type!=="C").reduce((a,o)=>a+weight(o),0);
  const bkChips=[1,5,15].map(v=>`<button type="button" class="chip bk" data-bk="${v}" aria-pressed="${v===BK}">${v} min</button>`).join("");
  const flow=timed.length?`<div class="flow"><div class="fh"><h2>Call / put flow · every ${BK} min</h2><div class="chips">${bkChips}</div></div>
    <div class="meta"><span class="bias ${bc}" style="margin:0 8px 0 0">${bl}</span>${C} calls · ${P} puts today across ${nt} ticker${nt===1?"":"s"}
      · last 15 min: <span class="up-t">${rc} call${rc===1?"":"s"}</span> / <span class="dn-t">${rp} put${rp===1?"":"s"}</span></div>
    ${flowSvg(all,134,true)}
    <div class="lg"><span><i style="background:var(--up)"></i>calls (above the line)</span><span><i style="background:var(--down)"></i>puts (below the line)</span><span><i style="background:var(--cyan)"></i>now</span><span>hover a bar for counts · each poster counts once</span></div></div>`:"";
  const cards=groups.map(g=>{
    const [cls,lab]=biasOf(g.c,g.p);
    const tl=g.items.filter(postedToday);
    const mini=tl.length?flowSvg(fillBuckets(bucketsFor(timed),tl),34,false):"";
    const cc=g.best>=75?"hi":g.best>=50?"mid":"lo";
    return `<div class="card" data-t="${esc(g.t)}" title="Click to open ${esc(g.t)} contracts in the table">
      <div class="hd"><span class="tk">${esc(g.t)}</span><span class="px">${g.und==null?"":g.und}</span><span class="bias ${cls}">${lab}</span></div>
      <div class="split">${g.c?`<span class="c" style="flex:${g.c}"></span>`:""}${g.p?`<span class="p" style="flex:${g.p}"></span>`:""}</div>
      <div class="cnt"><span><b>${g.c}</b> calls</span><span><b>${g.p}</b> puts</span></div>
      ${mini}
      <div class="stx">${g.top.map(([k,v])=>`<span class="${k.slice(-1)}">${esc(k)}${v>1?" ×"+v:""}</span>`).join("")}</div>
      <div class="ft">${g.handles} poster${g.handles===1?"":"s"} · best conf <span class="${cc}">${g.best}</span>${g.take?` · <span class="hi">${g.take} TAKE</span>`:""}${g.last?` · last ${esc(g.last)}`:""}</div>
    </div>`}).join("");
  const html=flow+`<div><h2>By ticker · most posted first</h2><div class="cards">${cards}</div></div>`;
  if(html===pulseHtml)return;  // unchanged: keep the DOM so tooltips and clicks survive the refresh
  el.innerHTML=pulseHtml=html;
  el.querySelectorAll(".chip.bk").forEach(b=>b.onclick=()=>{BK=+b.dataset.bk;try{localStorage.setItem(BK_KEY,BK)}catch(e){}draw()});
  el.querySelectorAll(".card").forEach(c=>c.onclick=()=>{pulseFocus=c.dataset.t;setLayout("group")});
}
function draw(){
let shown=visibleRows();
const pulse=layout==="pulse";
document.getElementById("pulse").hidden=!pulse;
document.getElementById("live-table").hidden=pulse;
document.getElementById("title").textContent=pulseFocus&&!pulse?pulseFocus+" contracts":(TITLES[view]||"Live contracts");
if(pulseFocus)shown=shown.filter(o=>(o.ticker||"").toUpperCase()===pulseFocus);
const empty=document.getElementById("empty");
empty.hidden=shown.length>0;
const emptyMsg=()=>{
  if(view==="take")return "No contracts the agent would take right now.";
  if(view==="top")return kind==="etfs"?"No green-list ETF posts yet.":kind==="stocks"?"No green-list stock posts yet.":"No posts yet from the green list.";
  if(view==="swing")return kind==="etfs"?"No swing ETF / index contracts yet.":kind==="stocks"?"No swing stock contracts yet.":"No swing contracts yet.";
  return kind==="etfs"?"No ETF / index contracts yet.":kind==="stocks"?"No stock contracts yet.":"No live contracts with a real strike and call/put.";
};
empty.textContent=emptyMsg();
if(pulse){drawPulse(shown);return}
document.querySelectorAll("th[data-k]").forEach(th=>th.classList.toggle("sort-on",th.dataset.k===sk));
const parts=[];
renderHorizon(parts,view==="swing"?"Swing":"0DTE",shown,false,kind==="both");
document.getElementById("tb").innerHTML=parts.join("")}
function drawFlagged(items){
const bandRank={green:0,orange:1,yellow:2};
const list=[...(items||[])].sort((a,b)=>{
  const ar=a.band!=null?bandRank[a.band]??9:9, br=b.band!=null?bandRank[b.band]??9:9;
  if(ar!==br)return ar-br;
  const ag=a.grade==null?1e9:a.grade, bg=b.grade==null?1e9:b.grade;
  if(ag!==bg)return ag-bg;
  return String(b.time||"").localeCompare(String(a.time||""));
});
document.getElementById("fempty").hidden=list.length>0;
document.getElementById("fb").innerHTML=list.map(o=>{
  const tgCls=o.band?` tg-${o.band} tg-hit`:"";
  const tg=o.band?tgBadge(o.band,o.grade):"-";
  const who=o.band?`<span class="tg tg-${o.band}">@${esc(o.handle)}</span>`:"@"+esc(o.handle);
  return `<tr class="${tgCls}"><td class="num">${esc(o.time)}</td><td class="num">${tg}</td><td class="reason">${esc(o.detail||o.label||o.reason)}</td><td class="poster"><span class="poster-chip">${avatarHtml(o.handle,o.avatar)}${who}</span></td><td class="why">${esc(o.text)}</td>
<td>${o.url?`<a href="${esc(o.url)}" target="_blank" rel="noopener">post</a>`:""}</td></tr>`;
}).join("")}
document.querySelectorAll("th[data-k]").forEach(th=>th.onclick=()=>{const k=th.dataset.k;asc=(sk==k)?!asc:false;sk=k;draw()});
document.querySelectorAll("#filters .chip").forEach(ch=>ch.onclick=()=>setView(ch.dataset.f));
document.querySelectorAll("#kinds .chip").forEach(ch=>ch.onclick=()=>setKind(ch.dataset.kind));
document.querySelectorAll("#layouts .chip").forEach(ch=>ch.onclick=()=>{pulseFocus=null;setLayout(ch.dataset.l)});
async function load(){try{const j=await (await fetch("/api/table",{cache:"no-store"})).json();
if(j.build&&j.build!=="__BUILD__"){location.reload();return}
rows=j.rows||[];flagged=j.flagged||[];
const fw=document.getElementById("feedwarn"),warn=j.feed_warning||"";if(fw.textContent!==warn)fw.textContent=warn;fw.hidden=!warn;
document.getElementById("asof").textContent="as of "+(j.asof||"—")+" ET";const s=j.summary||{};
document.getElementById("sum").innerHTML=`
<div class="kpi"><span class="k">Posts</span><span class="v">${s.posts||0}</span></div>
<div class="kpi"><span class="k">Live calls</span><span class="v">${s.calls||0}</span></div>
<div class="kpi"><span class="k">Contracts</span><span class="v">${s.contracts||0}</span></div>
<div class="kpi"><span class="k">0DTE</span><span class="v">${s.zerodte||0}</span></div>
<div class="kpi"><span class="k">Swing</span><span class="v">${s.swing||0}</span></div>
<div class="kpi"><span class="k">Calls</span><span class="v up">${s.call_contracts||0}</span></div>
<div class="kpi"><span class="k">Puts</span><span class="v down">${s.put_contracts||0}</span></div>
<div class="kpi"><span class="k">Conf ≥75</span><span class="v hi">${s.high||0}</span></div>
<div class="kpi"><span class="k">50–74</span><span class="v mid">${s.medium||0}</span></div>
<div class="kpi"><span class="k">&lt;50</span><span class="v lo">${s.low||0}</span></div>
<div class="kpi"><span class="k">Take</span><span class="v hi">${s.take||0}</span></div>
<div class="kpi"><span class="k">≥2 posters</span><span class="v">${s.multi||0}</span></div>
<div class="kpi"><span class="k">Flagged</span><span class="v mid">${s.flagged||0}</span></div>`;
document.getElementById("st").textContent=(j.status||"")+" · fetched "+new Date().toLocaleTimeString();draw();drawFlagged(flagged)}
catch(e){document.getElementById("st").textContent="fetch error: "+e}}
setView("live",false);load();setInterval(load,Math.min(__INT__,3)*1000);
</script>
</body></html>"""


def _local_hosts(port: int) -> set[str]:
    return {f"127.0.0.1:{port}", f"localhost:{port}"}


def _origin_allowed(origin: str, port: int) -> bool:
    """Browsers attach Origin to every cross-site POST/fetch. Allow only our own page and
    Chrome extensions; requests without Origin are non-browser clients (smoke_ingest, curl)."""
    if not origin:
        return True
    if origin.startswith("chrome-extension://"):
        return True
    return origin in {f"http://{h}" for h in _local_hosts(port)}


def _cors(handler: BaseHTTPRequestHandler):
    # Reflect only allowed origins (never "*") so other websites cannot read the table.
    origin = handler.headers.get("Origin", "")
    if origin and _origin_allowed(origin, handler.server.server_address[1]):
        handler.send_header("Access-Control-Allow-Origin", origin)
        handler.send_header("Vary", "Origin")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    handler.send_header("Access-Control-Allow-Headers", "Content-Type, X-Ingest-Secret")


def serve(port=8081, interval=30, host="127.0.0.1"):
    page = PAGE.replace("__INT__", str(interval)).replace("__BUILD__", _BUILD).encode()

    class H(BaseHTTPRequestHandler):
        def do_OPTIONS(self):
            self.send_response(204)
            _cors(self)
            self.end_headers()

        def _request_ok(self) -> bool:
            """Block other websites (bad Origin) and DNS-rebinding (Host not localhost)."""
            if self.headers.get("Host", "") not in _local_hosts(port):
                self._json(403, {"error": "bad host"})
                return False
            if not _origin_allowed(self.headers.get("Origin", ""), port):
                self._json(403, {"error": "origin not allowed"})
                return False
            return True

        def do_GET(self):
            if not self._request_ok():
                return
            path = urlparse(self.path).path
            if path.startswith("/api/table"):
                with _LOCK:
                    body, ct = json.dumps({**STATE["payload"], "build": _BUILD,
                                       "feed_warning": feed_warning()}).encode(), "application/json"
            elif path in ("/", "/index.html"):
                body, ct = page, "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            _cors(self)
            self.send_header("Content-Type", ct)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict):
            body = json.dumps(obj).encode()
            self.send_response(code)
            _cors(self)
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _auth_ok(self) -> bool:
            if not _SECRET:
                return True
            return self.headers.get("X-Ingest-Secret", "") == _SECRET

        def do_POST(self):
            if not self._request_ok():
                return
            path = urlparse(self.path).path
            if path not in ("/api/ingest", "/api/clear"):
                self.send_error(404)
                return
            if not self._auth_ok():
                self._json(401, {"error": "unauthorized"})
                return
            if path == "/api/clear":
                if _CLEAR_CB is None:
                    self._json(503, {"error": "clear not ready"})
                    return
                try:
                    self._json(200, _CLEAR_CB())
                except Exception as e:
                    self._json(500, {"error": str(e)[:200]})
                return
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                data = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError:
                self._json(400, {"error": "invalid json"})
                return
            if isinstance(data, dict):
                note_feed(data.get("feed"))
            posts = data.get("posts") if isinstance(data, dict) else None
            if posts is None and isinstance(data, list):
                posts = data
            if not isinstance(posts, list):
                self._json(400, {"error": 'expected {"posts": [...]}'})
                return
            if _INGEST_CB is None:
                self._json(200, {"accepted": 0, "duplicates": 0, "rejected": len(posts), "error": "ingest not ready"})
                return
            try:
                self._json(200, _INGEST_CB(posts))
            except Exception as e:
                self._json(200, {"accepted": 0, "duplicates": 0, "rejected": len(posts), "error": str(e)[:200]})

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer((host, port), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv
