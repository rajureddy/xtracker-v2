"""Offline checks for Robinhood-mode underlying data and the Conf trend/reach/volume parts.

No network: Robinhood and yfinance are replaced with fakes. Prints OK/BAD per case.
  python test_research.py
"""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

from research import (MarketData, OptQuote, last_session, minutes_into_session, parity_spot,
                      prior_session, rh_underlying, score_contract, session_start_utc)

ET = ZoneInfo("America/New_York")
OPEN = datetime(2026, 10, 30, 9, 31, tzinfo=ET)
NOW = datetime(2026, 10, 30, 10, 30, tzinfo=ET)   # 60 minutes into the session


class FakeRH:
    def __init__(self, row=None, opts=None, fund=None, vw=None, idx=None, idx_bars=None):
        self.row = row
        self.opts = opts or {}
        self.fund = fund or {}
        self.vw = vw or {}
        self.idx = idx or {}
        self.idx_bars = idx_bars or {}
        self.calls = []

    def fundamentals(self, symbols):
        self.calls.append(("fundamentals", tuple(symbols)))
        return {s: self.fund[s] for s in symbols if s in self.fund}

    def vwap(self, symbols, start):
        self.calls.append(("vwap", tuple(symbols), start))
        return {s: self.vw[s] for s in symbols if s in self.vw}

    def index_quote(self, sym):
        self.calls.append(("index_quote", sym))
        return self.idx.get(sym)

    def index_session(self, sym, start):
        self.calls.append(("index_session", sym, start))
        return self.idx_bars.get(sym)

    def equity(self, sym):
        self.calls.append(("equity", sym))
        return self.row

    def option(self, sym, expiry, opt_type, strike):
        self.calls.append(("option", sym, opt_type))
        return self.opts.get((sym, opt_type))


def bars(n=60, start=100.0, step=0.05, vol=1000):
    idx = pd.date_range(NOW - timedelta(minutes=n - 1), periods=n, freq="1min")
    close = [start + i * step for i in range(n)]
    return pd.DataFrame({"Open": close, "High": [c + .1 for c in close], "Low": [c - .1 for c in close],
                         "Close": close, "Volume": [vol] * n}, index=idx)


def rh_md(row=None, opts=None, **kw):
    md = MarketData(ttl=0, source="robinhood")
    md._rh = FakeRH(row, opts, **kw)

    def no_yahoo(*a, **k):
        raise AssertionError("Yahoo called in Robinhood mode")
    md._bars_for = no_yahoo
    md._avg_volume = no_yahoo
    return md


results = []


def check(name, cond, detail=""):
    results.append(bool(cond))
    print(("OK  " if cond else "BAD ") + name + (f"  ({detail})" if detail and not cond else ""))


# 1. Robinhood quote with open/high/low/volume/avg volume: all parts but VWAP run, no Yahoo.
md = rh_md({"price": 105.0, "open": 101.0, "high": 106.0, "low": 99.5, "volume": 39000, "avg_volume": 39000})
u = md.underlying("AAPL", NOW)
check("RH open/high/low kept, VWAP None", u and (u.price, u.open, u.high, u.low, u.vwap) == (105.0, 101.0, 106.0, 99.5, None), u)
check("RVOL from RH volume / avg volume", u and u.rvol and abs(u.rvol - 6.5) < 1e-6, u)
sc = score_contract("C", 106, 1.0, u, None, 1, None, True)
check("trend + reach + rvol scored", all(k in sc.parts for k in ("trend", "reach", "rvol")), sc.parts)
check("trend on open only, full credit for call above open", sc.parts.get("trend") == 20
      and any("trend (open)" in r for r in sc.reasons), sc.reasons)

# 2. Price-only quote, first seen mid-day: trend/reach/rvol skipped, moneyness kept.
md = rh_md({"price": 105.0})
u = md.underlying("AAPL", NOW)
check("price-only mid-day -> no open/high/low", u and u.open is None and u.high is None and u.low is None, u)
sc = score_contract("C", 106, 1.0, u, None, 1, None, True)
check("price-only mid-day scores moneyness only", "moneyness" in sc.parts and not
      any(k in sc.parts for k in ("trend", "reach", "rvol")), sc.parts)

# 3. Price-only quote, watched since the open: open/high/low from our own snapshots.
md = rh_md({"price": 100.0})
md.underlying("AAPL", OPEN)
for px, t in ((103.0, 10), (99.0, 20), (102.0, 59)):
    md._rh.row = {"price": px}
    u = md.underlying("AAPL", OPEN + timedelta(minutes=t))
check("snapshots since open -> open 100, high 103, low 99", u and (u.open, u.high, u.low) == (100.0, 103.0, 99.0), u)
sc = score_contract("P", 100, 1.0, u, None, 1, None, True)
check("snapshot session scores trend + reach", "trend" in sc.parts and "reach" in sc.parts, sc.parts)

# 4. Live price beyond RH high stretches the high.
u = rh_underlying({"price": 110.0, "open": 101.0, "high": 106.0, "low": 99.5}, None, NOW)
check("high includes live price", u and u.high == 110.0, u)

# 5. Put-call parity math (0DTE: S = K + C - P).
s = parity_spot(OptQuote(None, 12.0, 12.4, 0, 0, None), OptQuote(None, 4.8, 5.2, 0, 0, None), 7000, 0)
check("parity spot 0DTE", s and abs(s - 7007.2) < 1e-9, s)

# 6. SPX in Robinhood mode: spot from SPXW call/put at the posted strike, no equity call, no Yahoo.
opts = {("SPXW", "C"): {"last": 12.2, "bid": 12.0, "ask": 12.4, "volume": 0, "oi": 0, "iv": None},
        ("SPXW", "P"): {"last": 5.0, "bid": 4.8, "ask": 5.2, "volume": 0, "oi": 0, "iv": None}}
md = rh_md(opts=opts)
u = md.underlying("SPX", NOW, date(2026, 10, 30), 7000)
check("SPX spot from parity", u and abs(u.price - 7007.2) < 1e-6 and u.note, u)
check("SPX never asks RH for an equity quote", not any(c[0] == "equity" for c in md._rh.calls), md._rh.calls)
sc = score_contract("C", 7000, 10.0, u, None, 1, None, True)
check("SPX moneyness scored, parity noted", "moneyness" in sc.parts and "spot from C-P parity" in sc.reasons, sc.reasons)

# 7. Index without both legs, or VIX: no underlying rather than a guess.
md = rh_md(opts={("SPXW", "C"): opts[("SPXW", "C")]})
check("SPX missing put -> None", md.underlying("SPX", NOW, date(2026, 10, 30), 7000) is None)
check("VIX -> None", rh_md(opts=opts).underlying("VIX", NOW, date(2026, 10, 30), 20) is None)

# 8. RH down -> None (no Yahoo fallback).
check("RH down -> None", rh_md(None).underlying("AAPL", NOW) is None)

# 10. Fundamentals + VWAP fill a price-only quote (the real get_equity_quotes shape).
FUND = {"SPY": {"open": 734.19, "high": 736.20, "low": 725.665, "volume": 27_000_000,
                "avg_volume": 62_400_000, "market_date": "2026-10-30"}}
md = rh_md({"price": 730.0}, fund=FUND, vw={"SPY": 729.73})
md.ttl = 60
md.prefetch(["SPY", "SPY", "SPX"], NOW)
u = md.underlying("SPY", NOW)
check("fundamentals -> open/high/low", u and (u.open, u.high, u.low) == (734.19, 736.20, 725.665), u)
check("VWAP from technical indicators", u and u.vwap == 729.73, u)
check("RVOL from fundamentals volume", u and u.rvol and abs(u.rvol - 27e6 / (62.4e6 * 60 / 390)) < 1e-9, u)
check("prefetch batches stocks only, one call", [c for c in md._rh.calls if c[0] == "fundamentals"] == [("fundamentals", ("SPY",))],
      md._rh.calls)
check("VWAP starts at 9:30 ET", ("vwap", ("SPY",), "2026-10-30T13:30:00Z") in md._rh.calls, md._rh.calls)
sc = score_contract("P", 728, 3.0, u, None, 1, None, False)
check("all market parts scored", all(k in sc.parts for k in ("moneyness", "trend", "reach", "rvol"))
      and any("trend (VWAP/open)" in r for r in sc.reasons), sc.reasons)

# 11. Stale fundamentals (older market_date) are ignored during a live session.
stale = {"SPY": dict(FUND["SPY"], market_date="2026-10-29")}
md = rh_md({"price": 730.0}, fund=stale, vw={"SPY": 729.73})
u = md.underlying("SPY", NOW)
check("stale market_date -> no open/high/low/vwap", u and u.open is None and u.high is None and u.vwap is None, u)

# 12. Weekend / pre-open: latest session is the prior weekday, full-day RVOL.
SAT = datetime(2026, 12, 5, 19, 58, tzinfo=ET)
MON_PRE = datetime(2026, 12, 7, 8, 0, tzinfo=ET)
check("Saturday -> Friday session", last_session(SAT) == date(2026, 12, 4))
check("Monday pre-open -> Friday session", last_session(MON_PRE) == date(2026, 12, 4))
check("finished session counts 390 minutes", minutes_into_session(SAT) == 390 and minutes_into_session(MON_PRE) == 390)
check("session start in winter is 14:30Z", session_start_utc(date(2026, 12, 4)) == "2026-12-04T14:30:00Z")
fri = {"SPY": dict(FUND["SPY"], market_date="2026-12-04", volume=54_081_116, avg_volume=62_168_072)}
md = rh_md({"price": 728.08}, fund=fri)
u = md.underlying("SPY", SAT)
check("weekend uses Friday fundamentals", u and u.open == 734.19 and u.rvol and abs(u.rvol - 54_081_116 / 62_168_072) < 1e-9, u)

# 13. Index quote + index bars; XSP = SPX / 10; no option calls needed.
bars_spx = {"SPX": {"open": 7351.69, "high": 7372.14, "low": 7290.0, "market_date": "2026-12-04"}}
md = rh_md(idx={"SPX": 7297.07}, idx_bars=bars_spx)
u = md.underlying("SPX", SAT, date(2026, 12, 7), 7300)
check("SPX from index quote + bars", u and (u.price, u.open, u.high, u.low) == (7297.07, 7351.69, 7372.14, 7290.0)
      and not u.note, u)
check("SPX index path makes no option calls", not any(c[0] == "option" for c in md._rh.calls), md._rh.calls)
u = md.underlying("XSP", SAT, date(2026, 12, 7), 730)
check("XSP = SPX / 10", u and abs(u.price - 729.707) < 1e-9 and abs(u.open - 735.169) < 1e-9, u)
md = rh_md(idx={"VIX": 17.2})
u = md.underlying("VIX", SAT, date(2026, 12, 16), 20)
check("VIX spot from index quote", u and u.price == 17.2, u)

# 14. Pre-open / weekend quotes are the prior close and are labelled, never read as live.
check("prior_session: Saturday and Monday pre-open -> Friday",
      prior_session(SAT) == date(2026, 12, 4) and prior_session(MON_PRE) == date(2026, 12, 4))
check("prior_session: during the session -> None", prior_session(NOW) is None
      and prior_session(datetime(2026, 12, 7, 9, 30, tzinfo=ET)) is None)
sc = score_contract("C", 735, 3.0, rh_underlying({"price": 730.0}, None, MON_PRE), None, 1, None, False,
                    prior=prior_session(MON_PRE))
check("prior close named first in Why", sc.reasons and sc.reasons[0] == "Fri 12/04 close, not live", sc.reasons)
sc = score_contract("C", 735, 3.0, rh_underlying({"price": 730.0}, None, NOW), None, 1, None, False)
check("live session has no prior-close reason", not any("not live" in r for r in sc.reasons), sc.reasons)

# 15. A ticker first quoted pre-open still counts as watched since the open from 9:30.
md = rh_md({"price": 99.0})
md.underlying("AAPL", datetime(2026, 12, 7, 9, 5, tzinfo=ET))
for px, t in ((100.0, 31), (103.0, 45), (101.0, 60)):
    md._rh.row = {"price": px}
    u = md.underlying("AAPL", datetime(2026, 12, 7, 9, 0, tzinfo=ET) + timedelta(minutes=t))
check("pre-open price is not today's open", u and (u.open, u.high, u.low) == (100.0, 103.0, 100.0), u)

# 16. Quotes cached seconds before 9:30 are dropped at the open, not reused as today's.
mon = {"SPY": dict(FUND["SPY"], market_date="2026-12-07", open=731.0)}
md = rh_md({"price": 728.0}, fund=fri, opts={("SPY", "C"): {"last": 2.0, "bid": 1.9, "ask": 2.1,
                                                            "volume": 1, "oi": 1, "iv": None}})
md.ttl = 600
pre = datetime(2026, 12, 7, 9, 29, 50, tzinfo=ET)
u = md.underlying("SPY", pre)
q = md.option("SPY", date(2026, 12, 11), "C", 735, pre)
check("pre-open: Friday fundamentals", u and u.open == 734.19, u)
md._rh.fund = mon
md._rh.row = {"price": 732.0}
md._rh.opts = {("SPY", "C"): {"last": 2.5, "bid": 2.4, "ask": 2.6, "volume": 9, "oi": 9, "iv": None}}
post = datetime(2026, 12, 7, 9, 30, 10, tzinfo=ET)
u = md.underlying("SPY", post)
q = md.option("SPY", date(2026, 12, 11), "C", 735, post)
check("at the open: cached Friday data dropped", u and u.price == 732.0 and u.open == 731.0, u)
check("at the open: option re-quoted", q and q.last == 2.5, q)

# 17. Reach shows in Why.
u = rh_underlying({"price": 100.0, "open": 99.0, "high": 101.0, "low": 98.0}, None, NOW)
sc = score_contract("C", 102, 1.0, u, None, 1, None, False)
check("reach reason: call strike past day high", "strike 1.00% past day high" in sc.reasons, sc.reasons)
sc = score_contract("P", 99, 1.0, u, None, 1, None, False)
check("reach reason: put strike already reached", "day low reached strike" in sc.reasons, sc.reasons)

# 9. Yahoo mode unchanged: VWAP/open trend and RVOL from bars.
md = MarketData(ttl=0, source="yahoo")
md._bars_for = lambda ticker, day: bars()
md._avg_volume = lambda ticker: 39000.0
u = md.underlying("AAPL", NOW)
sc = score_contract("C", 104, 1.0, u, None, 1, None, True)
check("yahoo mode: VWAP + open + RVOL", u and u.vwap and u.open == 100.0 and u.rvol
      and any("trend (VWAP/open)" in r for r in sc.reasons), (u, sc.reasons))

print(f"{sum(results)}/{len(results)} passed")
