"""Offline checks for the Take / Watch / Skip agent (no network, no API key).

Prints OK/BAD per case and an N/M passed total, like test_parser.py.
  python test_agent.py
"""
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import agent
from agent import SKIP, TAKE, WATCH, AgentLog, ClaudeJudge, Decision, Facts, TradeAgent, decide_rules

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 30, 10, 30, tzinfo=ET)
results = []


def check(name, cond, got=""):
    results.append(bool(cond))
    print(("OK  " if cond else "BAD ") + name + (f"  -> {got}" if not cond else ""))


def facts(**kw):
    """A clean 0DTE call: ITM, with trend, tight spread, liquid, mark near the poster's entry."""
    base = dict(ticker="SPY", side="C", strike=600.0, expiry="2026-10-30", is_0dte=True, conf=78,
                poster_entry=1.50, price=601.0, vwap=599.0, open=598.0, high=602.0, low=597.0, rvol=1.2,
                bid=1.45, ask=1.55, mark=1.50, volume=5000, oi=8000, iv=0.25, posters=1)
    base.update(kw)
    return Facts(**base)


# ---- contract numbers decide
d = decide_rules(facts())
check("clean high-Conf contract -> TAKE", d.action == TAKE, d)
check("plan is entry / -30% / +50% on 0DTE", (d.entry, d.stop, d.target) == (1.5, 1.05, 2.25), d)
d = decide_rules(facts(is_0dte=False, expiry="2026-11-20"))
check("swing plan is -40% / +80%", (d.stop, d.target) == (0.9, 2.7), d)
check("mid Conf -> WATCH", decide_rules(facts(conf=60)).action == WATCH)
check("low Conf -> SKIP", decide_rules(facts(conf=40)).action == SKIP)

d = decide_rules(facts(bid=1.0, ask=2.0, mark=1.5))
check("spread 67% -> SKIP", d.action == SKIP and "spread" in d.reason, d)
d = decide_rules(facts(iv=2.5))
check("IV 250% -> SKIP", d.action == SKIP and "IV" in d.reason, d)
d = decide_rules(facts(volume=20, oi=30))
check("vol+OI 50 -> SKIP thin", d.action == SKIP and "thin" in d.reason, d)
d = decide_rules(facts(strike=615.0))
check("0DTE call 2.3% OTM -> SKIP", d.action == SKIP and "OTM" in d.reason, d)
d = decide_rules(facts(strike=615.0, is_0dte=False, expiry="2026-11-20"))
check("same strike as a swing is allowed", d.action != SKIP or "OTM" not in d.reason, d)
d = decide_rules(facts(mark=2.60, bid=2.55, ask=2.65))
check("mark +73% since post -> SKIP chasing", d.action == SKIP and "chasing" in d.reason, d)
d = decide_rules(facts(mark=0.60, bid=0.58, ask=0.62))
check("mark -60% vs entry -> SKIP failing", d.action == SKIP and "failing" in d.reason, d)
d = decide_rules(facts(flags=["strike-far"]))
check("strike-far misread -> SKIP", d.action == SKIP, d)
d = decide_rules(facts(flags=["expired"]))
check("expired -> SKIP", d.action == SKIP, d)
d = decide_rules(facts(mark=None, bid=None, ask=None))
check("no option quote -> WATCH", d.action == WATCH and "quote" in d.reason, d)
d = decide_rules(facts(flags=["prior-close"]))
check("prior close -> WATCH with a plan", d.action == WATCH and d.entry == 1.5, d)
d = decide_rules(facts(side="P", strike=600.0, price=599.0, vwap=601.0, open=602.0, high=603.0, low=598.5))
check("put with trend -> TAKE", d.action == TAKE, d)

# ---- TraderGrader second: nudges borderline scores, never overrides a contract rule
d = decide_rules(facts(conf=67, tg_rank=3, tg_band="green"))
check("Conf 67 + TG green top-10 -> TAKE (tipped up)", d.action == TAKE and "tipped it up" in d.reason, d)
check("Conf 67 without TG -> WATCH", decide_rules(facts(conf=67)).action == WATCH)
d = decide_rules(facts(conf=72, tg_rank=80, tg_band="yellow"))
check("Conf 72 + TG yellow -> WATCH (tipped down)", d.action == WATCH and "tipped it down" in d.reason, d)
check("orange band does not move the score", decide_rules(facts(conf=69, tg_rank=40, tg_band="orange")).action == WATCH)
d = decide_rules(facts(conf=95, tg_rank=1, tg_band="green", bid=1.0, ask=2.0))
check("TG #1 cannot rescue a 67% spread", d.action == SKIP, d)
d = decide_rules(facts(conf=45, tg_rank=1, tg_band="green"))
check("TG #1 cannot lift Conf 45 to TAKE", d.action != TAKE, d)

# ---- conflicts
d = decide_rules(facts(conf=80, vwap=603.0, open=604.0))
check("high Conf against trend -> WATCH with conflict", d.action == WATCH and d.conflict, d)
d = decide_rules(facts(conf=64, rvol=2.2))
check("mid Conf + strong momentum flagged as conflict", d.conflict != "" and d.action == WATCH, d)
check("clean TAKE has no conflict", decide_rules(facts()).conflict == "")


# ---- Claude for judgment calls (fake client, no network)
class Block:
    def __init__(self, text):
        self.type, self.text = "text", text


class Resp:
    def __init__(self, text, stop="end_turn"):
        self.content, self.stop_reason = [Block(text)], stop


class FakeMessages:
    def __init__(self, text, stop="end_turn"):
        self.text, self.stop, self.kw = text, stop, []

    def create(self, **kw):
        self.kw.append(kw)
        return Resp(self.text, self.stop)


class FakeClient:
    def __init__(self, text, stop="end_turn"):
        self.beta = type("B", (), {})()
        self.beta.messages = FakeMessages(text, stop)


def wait(judge):
    for _ in range(100):
        if not judge._pending:
            return
        time.sleep(0.02)


fc = FakeClient('{"action":"TAKE","reason":"Index reclaiming VWAP with volume","entry":1.5,"stop":1.1,"target":2.4}')
j = ClaudeJudge(client=fc)
ag = TradeAgent("claude", judge=j)
key = ("SPY", 600.0, "C", "2026-10-30", "10:15")
f = facts(conf=80, vwap=603.0, open=604.0)
d = ag.decide(key, f)
check("conflict first answer is rules while Claude is pending", d.source == "rules (claude pending)", d)
wait(j)
d = ag.decide(key, f)
check("Claude's call replaces the rules after it answers", d.source == "claude" and d.action == TAKE, d)
kw = fc.beta.messages.kw[0]
check("request: model, structured output, read-only advice prompt",
      kw["model"] == "claude-opus-5-5" and kw["output_config"]["format"]["type"] == "json_schema"
      and "nothing" in kw["system"] and kw["fallbacks"] == "default", kw.get("model"))
ag.decide(key, f)
check("same facts are not asked twice", len(fc.beta.messages.kw) == 1, len(fc.beta.messages.kw))
d = ag.decide(("SPY", 601.0, "C", "2026-10-30", "10:15"), facts())
check("clean rows never call Claude", d.source == "rules" and len(fc.beta.messages.kw) == 1, d)

bad = FakeClient('{"action":"TAKE","reason":"x","entry":1.5,"stop":2.0,"target":1.0}')
j2 = ClaudeJudge(client=bad)
ag2 = TradeAgent("claude", judge=j2)
ag2.decide(key, f)
wait(j2)
d = ag2.decide(key, f)
check("insane Claude plan falls back to the rule plan", (d.stop, d.target) == (1.05, 2.25), d)

ref = ClaudeJudge(client=FakeClient("", stop="refusal"))
ag3 = TradeAgent("claude", judge=ref)
ag3.decide(key, f)
wait(ref)
d = ag3.decide(key, f)
check("refusal keeps the rules answer", d.source != "claude" and d.action == WATCH, d)


class Boom:
    @property
    def beta(self):
        raise RuntimeError("network down")


err = ClaudeJudge(client=Boom())
ag4 = TradeAgent("claude", judge=err)
ag4.decide(key, f)
wait(err)
check("API error keeps the rules answer and notes it", "network down" in ag4.note, ag4.note)

# ---- 0DTE time window: TAKE only 10:00-16:00 ET
def at(h, m, s=0):
    return NOW.replace(hour=h, minute=m, second=s)


rag = TradeAgent("rules")
swing = facts(is_0dte=False, expiry="2026-11-20")
d = rag.decide(key, facts(), at(9, 59, 59))
check("0DTE TAKE at 09:59:59 -> held at WATCH, plan kept",
      d.action == WATCH and d.held and "before 10:00" in d.reason and d.entry == 1.5, d)
check("0DTE TAKE at 10:00 is allowed", rag.decide(key, facts(), at(10, 0)).action == TAKE)
check("0DTE TAKE at 15:59:59 is allowed", rag.decide(key, facts(), at(15, 59, 59)).action == TAKE)
d = rag.decide(key, facts(), at(16, 0))
check("0DTE TAKE at 16:00 -> held at WATCH", d.action == WATCH and d.held and "closed" in d.reason, d)
check("window is ET whatever the clock's zone",
      rag.decide(key, facts(), at(9, 50).astimezone(ZoneInfo("UTC"))).action == WATCH)
check("swing TAKE ignores the window", all(rag.decide(key, swing, t).action == TAKE for t in (at(9, 45), at(16, 5))))
d = rag.decide(key, facts(conf=40), at(9, 45))
check("0DTE SKIP stays SKIP outside the window", d.action == SKIP and not d.held, d)
d = ag.decide(key, f, at(9, 45))
check("Claude's 0DTE TAKE is held too", d.action == WATCH and d.held and d.source == "claude", d)
d = ag.decide(key, f, at(10, 5))
check("Claude's TAKE comes back when the window opens", d.action == TAKE and not d.held, d)

with tempfile.TemporaryDirectory() as td:
    gag = TradeAgent("rules", Path(td), NOW.date())
    row = {}
    run = lambda t, mark: gag.decide_rows([row], lambda r: facts(mark=mark), lambda r: key, t)
    run(at(9, 50), 1.5)
    check("held TAKE does not start an outcome", key not in gag.log.outcomes)
    run(at(10, 0), 1.6)
    oc = gag.log.outcomes.get(key)
    check("released TAKE is scored as a TAKE from its 10:00 mark",
          oc is not None and oc.action == TAKE and oc.entry == 1.6, oc)
    run(at(16, 1), 1.7)
    check("after the close the row shows WATCH but its outcome keeps the TAKE",
          row["decision"].held and gag.log.outcomes[key].action == TAKE, row)

# ---- logging and outcomes
with tempfile.TemporaryDirectory() as td:
    log = AgentLog(Path(td), NOW.date())
    k = ("SPY", 600.0, "C", "2026-10-30", "10:15")
    f0 = facts()
    d0 = decide_rules(f0)
    log.record(k, f0, d0, NOW, "https://x.com/a/status/1")
    log.record(k, f0, d0, NOW, "https://x.com/a/status/1")
    lines = log.decisions_csv.read_text().strip().splitlines()
    check("decision logged once per change", len(lines) == 2, len(lines))
    log.record(k, facts(mark=1.9, bid=1.85, ask=1.95), d0, NOW, "")
    log.record(k, facts(mark=2.3, bid=2.25, ask=2.35), d0, NOW, "")
    log.record(k, facts(mark=1.0, bid=0.95, ask=1.05), d0, NOW, "")
    oc = log.outcomes[k]
    check("outcome: target reached before the later dip", oc.result == "target" and oc.max_mark == 2.3, oc)
    log.write_outcomes()
    again = AgentLog(Path(td), NOW.date())
    check("outcomes and last decision reload after restart",
          again.outcomes[k].result == "target" and again.last[k] == (TAKE, "rules"), again.outcomes)
    lp = AgentLog(Path(td), NOW.date())
    k2 = ("QQQ", 500.0, "P", "2026-10-30", "10:20")
    lp.record(k2, facts(flags=["prior-close"]), decide_rules(facts(flags=["prior-close"])), NOW, "")
    check("prior-close marks do not start an outcome", k2 not in lp.outcomes)

# ---- end to end through the Tracker (fake market data)
import xtracker
from research import OptQuote, Underlying


class FakeMD:
    source, ttl = "robinhood", 30

    def underlying(self, ticker, asof, expiry=None, strike=None):
        return Underlying(601.0, 598.0, 602.0, 597.0, 599.0, 1.4)

    def option(self, ticker, expiry, typ, strike, asof=None):
        return OptQuote(1.5, 1.45, 1.55, 5000, 8000, 0.25)

    def option_error(self, *a):
        return ""


with tempfile.TemporaryDirectory() as td:
    xtracker.LOG_DIR = Path(td)
    tr = xtracker.Tracker(FakeMD(), log_day=NOW.date(), fresh=True,
                          session_start=NOW.replace(hour=9, minute=0))
    tr.agent = TradeAgent("rules", Path(td), NOW.date())
    tr.ingest_plugin_batch([{"id": "1", "handle": "@someone", "time": "2026-10-30T14:15:00Z",
                             "text": "SPY 600C 0DTE @1.50", "url": "https://x.com/someone/status/1"}])
    tr.research(NOW)
    v = xtracker.web_payload(tr, NOW)
    row = v["rows"][0] if v["rows"] else {}
    a = row.get("agent") or {}
    check("tracker row carries the agent decision", a.get("action") in (TAKE, WATCH, SKIP), row)
    check("web payload counts Takes", v["summary"]["take"] == sum(r["agent"]["action"] == TAKE for r in v["rows"]))
    check("decisions CSV written", (Path(td) / "decisions_2026-10-30.csv").exists())
    check("scores CSV has the agent column", "agent" in (Path(td) / "scores_2026-10-30.csv").read_text().splitlines()[0])

print(f"{sum(results)}/{len(results)} passed")
