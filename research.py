"""Market-data research + 0-100 confidence score for a grouped contract.

Data: source='robinhood' uses only Robinhood MCP read-only market data (no Yahoo, ~15 min delayed).
  Stocks: live price from get_equity_quotes; day open/high/low/volume/average volume from
  get_equity_fundamentals; session VWAP from get_equity_technical_indicators. Session fields are
  used only when they belong to the latest session (market_date), else the tracker's own price
  snapshots since the open stand in for open/high/low.
  Indexes (SPX, NDX, VIX, RUT): spot from get_index_quotes, open/high/low from get_index_historicals
  5-minute bars; XSP = SPX / 10. If the index quote fails, spot falls back to put-call parity at
  the posted strike. source='yahoo' uses yfinance 1-minute bars for everything.
Weights (sum 100) -- see README "Confidence score":
  moneyness 20 | trend vs VWAP/open 20 | strike reach vs day high/low 10 | relative volume 10
  option quality (spread/liquidity/price vs entry) 20 | consensus (# posters) 10 | poster credibility 10
Components with no data (e.g. expired chain) are dropped and the score is rescaled,
but a contract with no option quote is capped at NO_QUOTE_CAP.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional

import yfinance as yf

YF_SYMBOL = {"SPX": "^SPX", "NDX": "^NDX", "VIX": "^VIX", "XSP": "^XSP", "RUT": "^RUT"}
CHAIN_SYMBOL = {"SPX": "^SPX", "NDX": "^NDX", "VIX": "^VIX", "RUT": "^RUT"}
# Robinhood has no equity instrument for these indexes (404 missing_instruments).
# Weeklies and 0DTE SPX/NDX/RUT trade on the *W / *P chain; monthlies stay on the index symbol.
RH_OPTION_CHAINS = {
    "SPX": ("SPXW", "SPX"),
    "NDX": ("NDXP", "NDX"),
    "RUT": ("RUTW", "RUT"),
}


# Highest Conf a contract can get without a live option quote (high band starts at 75).
NO_QUOTE_CAP = 60


def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


@dataclass
class Underlying:
    price: float
    open: Optional[float]
    high: Optional[float]
    low: Optional[float]
    vwap: Optional[float]
    rvol: Optional[float]
    note: str = ""


@dataclass
class OptQuote:
    last: Optional[float]
    bid: Optional[float]
    ask: Optional[float]
    volume: Optional[float]
    oi: Optional[float]
    iv: Optional[float]

    @property
    def mid(self):
        if self.bid and self.ask and self.ask >= self.bid > 0:
            return (self.bid + self.ask) / 2
        return None


def relative_volume(day_volume: float, avg_daily: float, minutes: int) -> Optional[float]:
    """Volume so far vs the average day, pro-rated by minutes into the 390-minute session."""
    if not avg_daily or day_volume <= 0:
        return None
    frac = clamp(minutes / 390.0, 1 / 390, 1)
    return day_volume / (avg_daily * frac)


ET_TZ = None


def _et(ts: datetime) -> datetime:
    global ET_TZ
    if ET_TZ is None:
        from zoneinfo import ZoneInfo
        ET_TZ = ZoneInfo("America/New_York")
    return ts.astimezone(ET_TZ)


def _session_minutes(now: datetime) -> int:
    et = _et(now)
    return int((et.hour * 60 + et.minute) - (9 * 60 + 30))


def last_session(asof: datetime):
    """Date of the latest regular session that has started (weekends/pre-open -> prior weekday).
    Exchange holidays are not modelled."""
    et = _et(asof)
    d = et.date()
    if d.weekday() < 5 and _session_minutes(asof) >= 0:
        return d
    d -= timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def prior_session(asof: datetime):
    """The finished session that quotes describe when today's regular session has not started
    (weekday pre-open, weekend), else None. Before 9:30 ET Robinhood still serves the last
    session's prices, so they must not be read as live."""
    sess = last_session(asof)
    return sess if sess != _et(asof).date() else None


def session_start_utc(d) -> str:
    """9:30 ET on date d as an ISO UTC timestamp, for Robinhood historicals/indicators."""
    _et(datetime.now(timezone.utc))
    start = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET_TZ).astimezone(timezone.utc)
    return start.strftime("%Y-%m-%dT%H:%M:%SZ")


def minutes_into_session(asof: datetime) -> int:
    """Minutes into the latest session; a finished prior session counts as the full 390."""
    if last_session(asof) != _et(asof).date():
        return 390
    return _session_minutes(asof)


# A ticker first seen by this many minutes after 9:30 ET counts as "watched since the open",
# so its first Robinhood snapshot stands in for the open and later snapshots track high/low.
OPEN_GRACE_MIN = 5
# Net carry (rate minus dividend yield) for put-call parity on index options.
INDEX_CARRY = 0.03


class SessionTracker:
    """Open/high/low from the tracker's own Robinhood price snapshots, per ticker per day."""

    def __init__(self):
        self._s: Dict[tuple, dict] = {}

    def update(self, ticker: str, price: float, asof: datetime) -> Optional[dict]:
        # Before today's session starts the price is the prior close, not a snapshot of today:
        # recording it would make a ticker first quoted pre-open never count as "since the open".
        if prior_session(asof) is not None:
            return None
        k = (ticker, _et(asof).date())
        st = self._s.get(k)
        if st is None:
            m = _session_minutes(asof)
            st = self._s[k] = {"from_open": 0 <= m <= OPEN_GRACE_MIN, "open": price, "high": price, "low": price}
        st["high"] = max(st["high"], price)
        st["low"] = min(st["low"], price)
        return st


def rh_underlying(row: Optional[dict], seen: Optional[dict], asof: datetime) -> Optional[Underlying]:
    """Build an Underlying from a Robinhood equity row only. `seen` is the SessionTracker
    state for this ticker (already updated with this price). Fields with no Robinhood source
    stay None and score_contract skips the parts that need them."""
    if not row or not row.get("price"):
        return None
    px = float(row["price"])
    from_open = bool(seen and seen.get("from_open"))
    op = row.get("open") or (seen["open"] if from_open else None)
    highs = [v for v in (row.get("high"), seen["high"] if from_open else None) if v is not None]
    lows = [v for v in (row.get("low"), seen["low"] if from_open else None) if v is not None]
    hi = max(highs + [px]) if highs else None
    lo = min(lows + [px]) if lows else None
    rvol = None
    if row.get("volume") and row.get("avg_volume"):
        rvol = relative_volume(float(row["volume"]), float(row["avg_volume"]), minutes_into_session(asof))
    return Underlying(px, op, hi, lo, row.get("vwap"), rvol)


def parity_spot(call: Optional["OptQuote"], put: Optional["OptQuote"], strike: float, years: float) -> Optional[float]:
    """Spot implied by put-call parity: S = C - P + K*exp(-carry*T). Uses mids, else marks."""
    c = call and (call.mid or call.last)
    p = put and (put.mid or put.last)
    if not c or not p:
        return None
    return c - p + strike * math.exp(-INDEX_CARRY * max(years, 0.0))


class MarketData:
    """Caches quotes. source='robinhood' uses the Trading MCP; 'yahoo' uses yfinance."""

    def __init__(self, ttl=55, source="yahoo"):
        self.ttl = ttl
        self.source = source
        self.note = ""
        self._bars: Dict[str, tuple] = {}
        self._avgvol: Dict[str, float] = {}
        self._chains: Dict[tuple, tuple] = {}
        self._rh = None
        self._rh_eq: Dict[str, tuple] = {}
        self._rh_opt: Dict[tuple, tuple] = {}
        self._opt_err: Dict[tuple, str] = {}
        self._session = SessionTracker()
        self._rh_fund: Dict[str, tuple] = {}
        self._rh_vwap: Dict[str, tuple] = {}
        self._sess = None

    def _roll(self, asof: Optional[datetime]):
        """Drop every cached quote when the latest session changes (e.g. at 9:30 ET), so a
        prior-session quote cached seconds before the open is never reused as today's."""
        if asof is None:
            return
        sess = last_session(asof)
        if sess == self._sess:
            return
        self._sess = sess
        for cache in (self._bars, self._chains, self._rh_eq, self._rh_opt, self._rh_fund, self._rh_vwap):
            cache.clear()

    def _bars_for(self, ticker: str, day):
        sym = YF_SYMBOL.get(ticker, ticker)
        k = (sym, day)
        hit = self._bars.get(k)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        try:
            df = yf.Ticker(sym).history(start=day.isoformat(), end=(day + timedelta(days=1)).isoformat(),
                                        interval="1m", prepost=False)
        except Exception:
            df = None
        self._bars[k] = (time.time(), df)
        return df

    def _avg_volume(self, ticker: str):
        sym = YF_SYMBOL.get(ticker, ticker)
        if sym in self._avgvol:
            return self._avgvol[sym]
        v = None
        try:
            d = yf.Ticker(sym).history(period="1mo", interval="1d")
            if d is not None and len(d) > 5:
                v = float(d["Volume"].iloc[:-1].tail(20).mean()) or None
        except Exception:
            pass
        self._avgvol[sym] = v
        return v

    def _robinhood(self):
        if self._rh is None:
            from robinhood_mcp import Client
            self._rh = Client()
        return self._rh

    def prefetch(self, tickers, asof: datetime):
        """Batch the Robinhood session-data calls (fundamentals: 20 symbols/call, VWAP: 10/call)
        for the stock tickers about to be scored, so each ticker doesn't cost its own calls."""
        if self.source != "robinhood":
            return
        self._roll(asof)
        now = time.time()
        stale = sorted({t for t in tickers if t not in YF_SYMBOL
                        and not (t in self._rh_fund and now - self._rh_fund[t][0] < self.ttl)})
        if stale:
            self._fetch_session(stale, asof)

    def _fetch_session(self, symbols, asof: datetime):
        sess = last_session(asof)
        now = time.time()
        try:
            fund = self._robinhood().fundamentals(list(symbols))
        except Exception as e:
            self.note = str(e)
            fund = {}
        for sym in symbols:
            f = fund.get(sym.upper())
            # Before the open (or on a holiday) fundamentals still describe an older session.
            ok = bool(f) and f.get("market_date") == sess.isoformat()
            self._rh_fund[sym] = (now, f if ok else None)
        fresh = [sym for sym in symbols if self._rh_fund[sym][1]]
        vw = {}
        if fresh:
            try:
                vw = self._robinhood().vwap(fresh, session_start_utc(sess))
            except Exception as e:
                self.note = str(e)
        for sym in symbols:
            self._rh_vwap[sym] = (now, vw.get(sym.upper()))

    def _session_fields(self, ticker: str, asof: datetime) -> dict:
        hit = self._rh_fund.get(ticker)
        if not hit or time.time() - hit[0] >= self.ttl:
            self._fetch_session([ticker], asof)
            hit = self._rh_fund[ticker]
        out = dict(hit[1] or {})
        vw = self._rh_vwap.get(ticker)
        if vw and vw[1]:
            out["vwap"] = vw[1]
        return out

    def _rh_underlying(self, ticker: str, asof: datetime) -> Optional[Underlying]:
        hit = self._rh_eq.get(ticker)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        try:
            row = self._robinhood().equity(ticker)
        except Exception as e:
            self.note = str(e)
            row = None
        u = None
        if row and row.get("price"):
            row = dict(row)
            for k, v in self._session_fields(ticker, asof).items():
                if row.get(k) is None and v is not None:
                    row[k] = v
            seen = self._session.update(ticker, float(row["price"]), asof)
            u = rh_underlying(row, seen, asof)
        self._rh_eq[ticker] = (time.time(), u)
        return u

    def _rh_index(self, ticker: str, asof: datetime) -> Optional[Underlying]:
        """Index spot from get_index_quotes plus open/high/low from 5-minute index bars.
        XSP has no Robinhood index of its own; it is SPX / 10."""
        hit = self._rh_eq.get(ticker)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        sym, scale = ("SPX", 0.1) if ticker == "XSP" else (ticker, 1.0)
        sess = last_session(asof)
        u = None
        try:
            rh = self._robinhood()
            px = rh.index_quote(sym)
            bars = rh.index_session(sym, session_start_utc(sess)) if px else None
        except Exception as e:
            self.note = str(e)
            px, bars = None, None
        if px:
            row = {"price": px * scale}
            if bars and bars.get("market_date") == sess.isoformat():
                for k in ("open", "high", "low"):
                    if bars.get(k) is not None:
                        row[k] = bars[k] * scale
            seen = self._session.update(ticker, row["price"], asof)
            u = rh_underlying(row, seen, asof)
        self._rh_eq[ticker] = (time.time(), u)
        return u

    def _rh_index_underlying(self, ticker: str, asof: datetime, expiry, strike) -> Optional[Underlying]:
        u = self._rh_index(ticker, asof)
        if u:
            return u
        # Fallback when the index quote fails: spot implied by the call and put at the posted strike.
        if ticker == "VIX" or expiry is None or strike is None:
            return None   # VIX options price off futures, not spot
        key = (ticker, expiry.isoformat(), strike)
        hit = self._rh_eq.get(key)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        years = max((expiry - _et(asof).date()).days, 0) / 365.0
        spot = parity_spot(self._rh_option(ticker, expiry, "C", strike),
                           self._rh_option(ticker, expiry, "P", strike), strike, years)
        u = None
        if spot:
            seen = self._session.update(ticker, spot, asof)
            u = rh_underlying({"price": spot}, seen, asof)
            u.note = "spot from C-P parity"
        self._rh_eq[key] = (time.time(), u)
        return u

    def _rh_option(self, ticker: str, expiry, opt_type: str, strike: float) -> Optional[OptQuote]:
        key = (ticker, expiry.isoformat(), opt_type, strike)
        hit = self._rh_opt.get(key)
        if hit and time.time() - hit[0] < self.ttl:
            return hit[1]
        row = None
        err = None
        for sym in RH_OPTION_CHAINS.get(ticker, (ticker,)):
            try:
                row = self._robinhood().option(sym, expiry.isoformat(), opt_type, strike)
            except Exception as e:
                err = str(e)
                row = None
            if row:
                err = None
                break
        if row is None and err is None:
            err = f"no Robinhood contract {ticker} {expiry.isoformat()} {strike:g}{opt_type}"
        q = OptQuote(row["last"], row["bid"], row["ask"], row["volume"], row["oi"], row["iv"]) if row else None
        if q is None and err:
            self._opt_err[key] = err
        else:
            self._opt_err.pop(key, None)
        self._rh_opt[key] = (time.time(), q)
        return q

    def option_error(self, ticker: str, expiry, opt_type: str, strike: float) -> str:
        if expiry is None:
            return ""
        return self._opt_err.get((ticker, expiry.isoformat(), opt_type, strike), "")

    def underlying(self, ticker: str, asof: datetime, expiry=None, strike=None) -> Optional[Underlying]:
        """In Robinhood mode only Robinhood data is used. Index symbols are not Robinhood
        equities (a quote request 404s), so their spot comes from option parity at `strike`."""
        self._roll(asof)
        if self.source == "robinhood":
            if ticker in YF_SYMBOL:
                return self._rh_index_underlying(ticker, asof, expiry, strike)
            return self._rh_underlying(ticker, asof)
        return self._yf_underlying(ticker, asof)

    def _yf_underlying(self, ticker: str, asof: datetime) -> Optional[Underlying]:
        df = self._bars_for(ticker, asof.date())
        if df is None or len(df) == 0:
            return None
        df = df[df.index <= asof]
        if len(df) == 0:
            return None
        tp = (df["High"] + df["Low"] + df["Close"]) / 3
        vol = df["Volume"]
        vwap = float((tp * vol).sum() / vol.sum()) if vol.sum() > 0 else float(tp.mean())
        rvol = None
        avg = self._avg_volume(ticker)
        if avg and vol.sum() > 0:
            rvol = relative_volume(float(vol.sum()), avg, len(df))
        return Underlying(float(df["Close"].iloc[-1]), float(df["Open"].iloc[0]), float(df["High"].max()),
                          float(df["Low"].min()), vwap, rvol)

    def option(self, ticker: str, expiry, opt_type: str, strike: float,
               asof: Optional[datetime] = None) -> Optional[OptQuote]:
        if expiry is None:
            return None
        self._roll(asof)
        if self.source == "robinhood":
            return self._rh_option(ticker, expiry, opt_type, strike)
        sym = CHAIN_SYMBOL.get(ticker, ticker)
        k = (sym, expiry.isoformat())
        hit = self._chains.get(k)
        if not hit or time.time() - hit[0] > self.ttl:
            chain = None
            try:
                t = yf.Ticker(sym)
                if expiry.isoformat() in (t.options or ()):
                    chain = t.option_chain(expiry.isoformat())
            except Exception:
                chain = None
            self._chains[k] = hit = (time.time(), chain)
        chain = hit[1]
        if chain is None:
            return None
        df = chain.calls if opt_type == "C" else chain.puts
        row = df[(df["strike"] - strike).abs() < 1e-6]
        if len(row) == 0:
            return None
        r = row.iloc[0]
        f = lambda c: (None if c not in r or r[c] is None or (isinstance(r[c], float) and math.isnan(r[c])) else float(r[c]))
        return OptQuote(f("lastPrice"), f("bid"), f("ask"), f("volume"), f("openInterest"), f("impliedVolatility"))


@dataclass
class Score:
    total: int
    parts: Dict[str, float] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)


def poster_cred(user: Optional[dict], now: datetime) -> Optional[float]:
    """0..1 from account age (5y = full) and followers (log scale, 100k = full)."""
    if not user:
        return None
    age = 0.0
    if user.get("created_at"):
        try:
            c = datetime.fromisoformat(user["created_at"].replace("Z", "+00:00"))
            age = clamp((now - c).days / 365 / 5)
        except ValueError:
            pass
    f = (user.get("public_metrics") or {}).get("followers_count", 0)
    fol = clamp(math.log10(max(f, 1)) / 5)
    return 0.5 * age + 0.5 * fol


def score_contract(opt_type: str, strike: float, entry: Optional[float], u: Optional[Underlying],
                   q: Optional[OptQuote], n_posters: int, cred: Optional[float], is_0dte: bool,
                   prior=None) -> Score:
    """`prior` is the session date when the quotes are that session's close (pre-open / weekend);
    the score is then labelled as not live."""
    W = {"moneyness": 20, "trend": 20, "reach": 10, "rvol": 10, "option": 20, "consensus": 10, "poster": 10}
    got, avail, why = {}, {}, []
    if prior is not None:
        why.append(f"{prior:%a %m/%d} close, not live")
    sign = 1 if opt_type == "C" else -1
    if u:
        otm = sign * (strike - u.price) / u.price * 100      # >0 = OTM %
        tol = 1.5 if is_0dte else 4.0
        got["moneyness"] = W["moneyness"] * clamp(1 - max(otm, 0) / tol)
        why.append(f"{'ITM' if otm <= 0 else 'OTM'} {abs(otm):.2f}%")
        avail["moneyness"] = W["moneyness"]
        if u.note:
            why.append(u.note)
        # Each part runs only when its own inputs exist (Robinhood mode has no VWAP, and
        # open/high/low/RVOL only when Robinhood supplies them).
        refs = [r for r in (u.vwap, u.open) if r is not None]
        if refs:
            t = sum(1 for r in refs if sign * (u.price - r) > 0) / len(refs)
            got["trend"] = W["trend"] * t
            avail["trend"] = W["trend"]
            label = "VWAP/open" if u.vwap is not None and u.open is not None else "VWAP" if u.vwap is not None else "open"
            why.append(("with" if t == 1 else "mixed" if t == .5 else "against") + f" trend ({label})")
        extreme = u.high if opt_type == "C" else u.low
        if extreme is not None:
            gap = sign * (strike - extreme) / u.price * 100
            got["reach"] = W["reach"] * clamp(1 - max(gap, 0) / 1.5)
            avail["reach"] = W["reach"]
            side = "high" if opt_type == "C" else "low"
            why.append(f"day {side} reached strike" if gap <= 0 else f"strike {gap:.2f}% past day {side}")
        if u.rvol is not None:
            got["rvol"] = W["rvol"] * clamp(u.rvol / 2)
            avail["rvol"] = W["rvol"]
            why.append(f"RVOL {u.rvol:.1f}x")
    if q and (q.last or q.mid):
        cur = q.mid or q.last
        s = 0.0
        why.append(f"mark {cur:.2f}")
        if q.mid and q.ask:
            spr = (q.ask - q.bid) / q.mid
            s += 8 * clamp(1 - (spr - 0.05) / 0.25)
            why.append(f"spread {spr*100:.0f}%")
        liq = (q.volume or 0) + (q.oi or 0)
        s += 6 * clamp(math.log10(max(liq, 1)) / 3.5)
        if entry:
            ch = (cur - entry) / entry
            s += 6 * (1.0 if -0.3 <= ch <= 0.3 else 0.5 if ch < -0.3 else clamp(1 - (ch - 0.3)))
            why.append(f"now {ch*100:+.0f}% vs entry")
        else:
            s += 3
        if q.iv and q.iv > 1.0:
            s -= 3
            why.append(f"IV {q.iv*100:.0f}% high")
        got["option"] = max(0.0, s)
        avail["option"] = W["option"]
    got["consensus"] = W["consensus"] * {1: .3, 2: .6}.get(n_posters, 1.0)
    avail["consensus"] = W["consensus"]
    if n_posters > 1:
        why.append(f"{n_posters} posters agree")
    if cred is not None:
        got["poster"] = W["poster"] * cred
        avail["poster"] = W["poster"]
    tot = sum(got.values()) / sum(avail.values()) * 100 if avail else 0
    # Rescaling drops missing parts, so a contract with no option quote could still look
    # "high". Without a live option mark the score cannot reach the high band.
    if "option" not in avail and tot > NO_QUOTE_CAP:
        tot = NO_QUOTE_CAP
        why.append(f"no option quote (capped {NO_QUOTE_CAP})")
    why.append(f"data {len(avail)}/{len(W)}")
    return Score(int(round(tot)), got, why)
