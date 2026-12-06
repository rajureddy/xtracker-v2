"""Offline checks for Robinhood-mode underlying data and the Conf trend/volume parts.

No network: Robinhood and yfinance are replaced with fakes. Prints OK/BAD per case.
  python test_research.py
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pandas as pd

import research
from research import MarketData, Underlying, merge_underlying, score_contract

ET = ZoneInfo("America/New_York")
NOW = datetime(2026, 10, 30, 10, 30, tzinfo=ET)   # 60 minutes into the session


class FakeRH:
    def __init__(self, row):
        self.row = row
        self.calls = []

    def equity(self, sym):
        self.calls.append(sym)
        return self.row


def bars(n=60, start=100.0, step=0.05, vol=1000):
    idx = pd.date_range(NOW - timedelta(minutes=n - 1), periods=n, freq="1min")
    close = [start + i * step for i in range(n)]
    return pd.DataFrame({"Open": close, "High": [c + .1 for c in close], "Low": [c - .1 for c in close],
                         "Close": close, "Volume": [vol] * n}, index=idx)


def md_with(rh_row, df, avg=39000.0):
    md = MarketData(source="robinhood")
    md._rh = FakeRH(rh_row)
    md._bars_for = lambda ticker, day: df
    md._avg_volume = lambda ticker: avg
    return md


results = []


def check(name, cond, detail=""):
    results.append(cond)
    print(("OK  " if cond else "BAD ") + name + (f"  ({detail})" if detail and not cond else ""))


# 1. Robinhood row with full session fields: RH open/high/low used, VWAP + RVOL from bars.
md = md_with({"price": 105.0, "open": 101.0, "high": 106.0, "low": 99.5, "volume": 50000}, bars())
u = md.underlying("AAPL", NOW)
check("RH price/open/high/low kept", u and (u.price, u.open, u.high, u.low) == (105.0, 101.0, 106.0, 99.5), u)
check("VWAP from bars", u and u.vwap is not None and 100 < u.vwap < 104, u)
check("RVOL from bars", u and u.rvol is not None and u.rvol > 0, u)
sc = score_contract("C", 106, 1.0, u, None, 1, None, True)
check("trend + reach + rvol scored", all(k in sc.parts for k in ("trend", "reach", "rvol")), sc.parts)
check("with-trend for call above open/VWAP", sc.parts.get("trend") == 20, sc.parts)

# 2. Robinhood row with price only (today's real MCP shape): bars fill session data.
md = md_with({"price": 105.0, "open": None, "high": None, "low": None, "volume": None}, bars())
u = md.underlying("AAPL", NOW)
check("price-only RH -> open/high/low from bars", u and u.price == 105.0 and u.open == 100.0
      and u.high == 105.0 and u.low == 99.9, u)
sc = score_contract("P", 100, 1.0, u, None, 1, None, True)
check("price-only RH still scores trend/rvol", "trend" in sc.parts and "rvol" in sc.parts, sc.parts)
check("against-trend for put above open/VWAP", sc.parts.get("trend") == 0, sc.parts)

# 3. Live RH price above bar high: high stretches to the live price.
md = md_with({"price": 110.0}, bars())
u = md.underlying("AAPL", NOW)
check("high includes live price", u and u.high == 110.0, u)

# 4. No bars (Yahoo down) but RH has OHL + volume: trend from open only, RVOL from RH volume.
u = merge_underlying({"price": 105.0, "open": 101.0, "high": 106.0, "low": 99.5, "volume": 39000},
                     None, avg_daily=39000.0, now=NOW)
check("no bars: vwap None, rvol from RH volume", u and u.vwap is None and u.rvol and abs(u.rvol - 6.5) < 1e-6, u)
sc = score_contract("C", 106, 1.0, u, None, 1, None, True)
check("no bars: trend scored on open only", sc.parts.get("trend") == 20 and any("trend (open)" in r for r in sc.reasons),
      sc.reasons)

# 5. Quote only, nothing else: old behaviour (trend/reach/rvol skipped).
u = merge_underlying({"price": 105.0}, None)
sc = score_contract("C", 106, 1.0, u, None, 1, None, True)
check("quote-only still skips trend", "trend" not in sc.parts and "moneyness" in sc.parts, sc.parts)

# 6. Index ticker in Robinhood mode: never asks Robinhood for the underlying, uses bars.
md = md_with({"price": 1.0}, bars(start=7000, step=1))
u = md.underlying("SPX", NOW)
check("SPX uses Yahoo bars, not RH", u and u.price == 7059 and md._rh.calls == [], (u, md._rh.calls))

# 7. RH failure falls back to bars.
md = md_with(None, bars())
u = md.underlying("AAPL", NOW)
check("RH down -> bars underlying", u and abs(u.price - 102.95) < 1e-6, u)

# 8. Yahoo mode untouched.
md = md_with({"price": 1.0}, bars())
md.source = "yahoo"
u = md.underlying("AAPL", NOW)
check("yahoo mode ignores RH", u and md._rh.calls == [] and u.open == 100.0, u)

print(f"{sum(results)}/{len(results)} passed")
