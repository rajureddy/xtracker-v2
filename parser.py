"""Options-call parser: turns a post's text into zero or more OptionCall records.

Live rows need a real contract: ticker + strike price + call/put.
A strike with no C/P (``$SPX 7335@4``, ``$TBBK / 20 NOV 26 $50 / $1.10``) is returned as
a 'no-side' flagged note; the side is never guessed.
Expiry and entry are extracted when present; when missing they are flagged
(expiry is assumed 0DTE for daily-expiry index ETFs, entry shows as '-').
Recaps and previous-gain posts are dropped and never shown. Matches that are
not a real strike (a year, a percent, "put 2026 revenue"), two-outcome
setups, and trade ideas that were never entered are returned as flagged
notes so they stay out of the live table.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import List, Optional

DAILY_EXPIRY = {"SPY", "QQQ", "SPX", "SPXW", "IWM", "XSP", "NDX"}
KNOWN_BARE = DAILY_EXPIRY | {"TSLA", "NVDA", "AAPL", "AMZN", "META", "MSFT", "GOOGL", "GOOG", "AMD",
                             "INTC", "MU", "SMCI", "PLTR", "COIN", "MSTR", "NFLX", "AVGO", "DIA", "TLT", "VIX",
                             "IBIT", "TSM", "HOOD", "BABA", "CRWD", "TQQQ", "SQQQ", "UVXY", "VXX"}
NOT_TICKERS = {"ITM", "OTM", "ATM", "DTE", "EXP", "AM", "PM", "ET", "EST", "EDT", "OI", "IV", "NEW", "AVG",
               "LOTTO", "CALL", "CALLS", "PUT", "PUTS", "THE", "AND", "FOR", "ALERT", "ENTRY", "EXIT", "GM",
               "HOD", "LOD", "NHOD", "USD", "CPI", "FOMC", "SL", "TP", "PT", "I", "A", "DAY", "TRADE",
               "INCASE", "WANTS", "WAKEUP", "SIZE", "LIGHT", "HEAVY", "RISKY", "ADD", "ADDED", "ADDING",
               "BUY", "BOUGHT", "LONG", "SHORT", "TOOK", "ROLL", "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
               "JUL", "AUG", "SEP", "SEPT", "OCT", "NOV", "DEC"}
MONTHS = {m: i for i, m in enumerate(["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"], 1)}
WEEKDAYS = {d: i for i, d in enumerate(["MON", "TUE", "WED", "THU", "FRI"])}

NUM = r"\d{1,5}(?:\.\d{1,2})?"
# strike then type:  694P | 758 puts | $768 put | 912.50 CALL | 277.5p
RE_STRIKE_TYPE = re.compile(rf"(?<![\w/.:%])\$?({NUM})\s?(calls?|puts?|c|p)\b", re.I)
# type letter glued before strike: C7720 | P450
RE_TYPE_STRIKE = re.compile(rf"(?<![\w$])([cp])({NUM})\b", re.I)
# type word then strike: CALL 695 | puts 450
RE_WORD_STRIKE = re.compile(rf"\b(calls?|puts?)\s+\$?({NUM})\b(?![\d.]|,\d|\s*%|\s?[KMB]\b)", re.I)
# thousands comma: "7,200 put" | "$7,250C" | "puts 7,200"
RE_COMMA_STRIKE = re.compile(r"(?<![\d,.])(\$?)(\d{1,2}),(\d{3})(?=(?:\.\d+)?\s?(calls?|puts?|c|p)\b)", re.I)
RE_WORD_COMMA = re.compile(r"\b((?:calls?|puts?)\s+\$?)(\d{1,2}),(\d{3})\b", re.I)
RE_INDEX = re.compile(r"\b(?:SPXW?|NDX|RUT)\b", re.I)
# dated bare strike (no C/P): 20 NOV 26 $50   |  09 NOV 26 $716
RE_DATED_BARE = re.compile(
    rf"\b(\d{{1,2}})\s+(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s+(\d{{2,4}})\s+\$?({NUM})\b"
    rf"(?!\s*(?:calls?|puts?|[cp])\b)",
    re.I,
)
# strike@price with no C/P: 7335@4 | $7,335 @ .50   (not "@4pm", "@10:30", "@50%")
RE_AT_BARE = re.compile(
    rf"(?<![\w/.:%@,$])\$?(\d{{1,2}},\d{{3}}|{NUM})\s?@\s?\$?(?:\d{{1,4}}(?:\.\d{{1,3}})?|\.\d{{1,3}})"
    rf"(?![\d:%]|\.\d|\s?[ap]\.?m\b)",
    re.I,
)
# "13 NOV 26 $7,680 CALL": thousands comma in a dated strike
RE_DATED_COMMA = re.compile(
    r"(\b\d{1,2}\s+(?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s+\d{2,4}\s+\$?\d{1,2}),(\d{3})(?!\d)",
    re.I,
)
RE_DOLLAR_TICKER = re.compile(r"\$([A-Za-z]{1,5})\b(?![\d.])")
RE_BARE_TICKER = re.compile(r"\b([A-Z]{2,5})\b")
# Where a ticker is written: "$SMCI", or a known bare symbol like "SPY" / "NVDA".
RE_TICKER_MARK = re.compile(r"\$[A-Za-z]{1,5}\b(?![\d.])|\b(?:" + "|".join(sorted(KNOWN_BARE, key=len, reverse=True)) + r")\b")
RE_URL = re.compile(r"https?://\S+")

# "closed at 84.99" is a stock close, not an exit. "entry and exit" is not a recap either.
RE_RECAP = re.compile(
    # an arrow only counts between prices ("$1.18 → $4.35"), not in "Every sweep before the move →"
    # ("$48 => $77" needs the dollar sign: "715.5 => 716" is a price zone)
    r"(\d\s*(?:→|-+>|➡)\s*(?:peak\s+)?\$?\.?\d|\$\d[\d,.]*\s*=+>\s*\$?\d|\bgainer\b|\bprofit\b|\bexited\b|\bexit alert\b|\bsold\b|\btrim(med|ming)?\b|"
    r"\bclos(?:ed|ing)\s+out\b|\bclosed\s+(?:out|the|my|this|half|position)\b|"
    r"\+\s?\d[\d,]*%|\d[\d,]*%\+|\bfrom\s+\$?\.?\d|\bout on\b|\bhigh of\b|\blocked in\b|"
    # "+$3,350 across 25 contracts" | "The $SPY 741c went green" | "$277 Calls were 0.11" | "currently 3.05"
    # (not "+ $1.8B NAVY CONTRACT": a size, not a P/L)
    r"\+\$\d[\d,]*(?:\.\d{1,2})?(?![\d.,]|\s?[KMB]\b)|\bwent\s+(?:green|red)\b|\b(?:calls?|puts?)\s+(?:were|was)\s+(?:at\s+)?\$?\.?\d|\bcurrently\s+(?:at\s+)?\$?\.?\d|"
    # 2026-12-31: "$SPX puts $19.9 to $36.3" | "$SPX 7610p | 500%" | "worked beautifully" | "40% up  Take some profits"
    r"\b(?:calls?|puts?)\s+\$\d+(?:\.\d+)?\s+to\s+\$\d|\d[cp]\s+[1-9]\d{2,}\s*%|"
    r"\bworked\s+(?:out\s+)?(?:beautifully|perfectly)\b|\d%\s+up\b.{0,12}\btake\s+(?:some\s+)?profits\b|"
    # managing an open position, not a new call
    r"\btrailing\s+(?:your\s+|my\s+)?runners\b|\btrail\w*\s+your\s+runners\b)",
    re.I | re.S,
)
# P/L brags: "$94 into $380 $QQQ 669P" | "$260 $QQQ wow"
RE_PNL_BRAG = re.compile(r"\$\d[\d,.]*k?\s+into\s+\$\d|^\s*\$\d[\d,.]*k?\s+\$[A-Za-z]{1,5}\b", re.I)
# The brag itself, so that a new setup after it can still be flagged
RE_BRAG_LEAD = re.compile(
    r"(?:\$\d[\d,.]*k?\s+into\s+\$\d[\d,.]*k?\+?|^\s*\$\d[\d,.]*k?\+?(?=\s+\$[A-Za-z]{1,5}\b))"
    r"(?P<own>(?:\s+(?:on\s+the\s+)?\$?[A-Za-z]{1,5}(?=\s+\d+(?:\.\d+)?[cp]\b))?\s+(?:on\s+the\s+)?\d+(?:\.\d+)?[cp]\b)?",
    re.I)
RE_NEXT_ENTRY = re.compile(r"\bentr(?:y|ies)\b|\bfill\b|\bscal(?:e|ing)\s+in", re.I)
RE_PRIOR_GAIN = re.compile(r"(\brecaps?\b|\bgains?\b|\bin the past\b|\bpast\s+(week|day|month)\b|\bhighlight trades\b)", re.I)
RE_CALL_FOR_PCT = re.compile(r"\b(calls?|puts?)\s+for\s+\d[\d,]*(?:\.\d+)?\s*%", re.I)
RE_COMMA_PCT = re.compile(r"\d{1,3},\d{3}\s*%")
# Day / session scoreboard — not a live entry (e.g. "MU 780c 1351%" lists, win ratio)
RE_DAY_PERF = re.compile(
    r"(win\s*ratio|ideas?\s+so\s+far\s+today|so\s+far\s+today|"
    r"solid\s+day|main\s+ideas\s*:|failed\s*:|"
    r"\btoday'?s?\s+(results?|performance|recap|pnl|p/?l)\b|"
    r"\boverall\s+(performance|results?)\b|"
    r"\b\d{1,3}\s*%\s+win\b)",
    re.I,
)
RE_PCT_RESULT_LINE = re.compile(
    r"(?:\$)?[A-Za-z]{1,5}\s+\d+(?:\.\d+)?\s*[cCpP]\s+\d[\d,]*(?:\.\d+)?\s*%",
)
# Phrasing that always means someone else's trade, even when a number looks like a fill
RE_FLOW_STRONG = re.compile(
    r"\bsome(?:one|body)\s+(?:just\s+|keeps\s+)?(?:bought|buying|loaded|loading|swept|sweeping|sold|bet|added|paid|dropped)\b|"
    r"\b\d[\d,]*\s+contracts\s+of\b|\bmost unusual\b|\bunusual trades\b|\btoday'?s flow\b|\borders in under\b|"
    # flow-alert formats: "Bought Ask ... Breakeven" | "$6.10/contract" | "FLOW ALERT" | "$335K Put Buyer" | "put just came in for"
    r"\bbought\s+ask\b|\d/contract\b|\bflow alert\b|\b(?:call|put)\s+buyer\b|\b(?:calls?|puts?)\s+just\s+came\s+in\b",
    re.I,
)
RE_FLOW = re.compile(r"(at the ask|at the bid|\bsweep\b|\bblock\b|\bprint\b|OI confirmed|\bwhale\b|\$\d+(\.\d+)?M\b|unusual)", re.I)


@dataclass
class OptionCall:
    ticker: str
    opt_type: str            # 'C' or 'P'
    strike: float
    expiry: Optional[date]
    expiry_label: str        # e.g. '0DTE', '11/02', '0DTE?' (assumed)
    entry: Optional[float]
    flags: List[str] = field(default_factory=list)
    handle: str = ""
    author_id: str = ""
    post_id: str = ""
    posted_at: Optional[datetime] = None
    text: str = ""

    @property
    def key(self):
        return (self.ticker, self.strike, self.opt_type, self.expiry.isoformat() if self.expiry else self.expiry_label)

    @property
    def url(self):
        return f"https://x.com/{self.handle or 'i'}/status/{self.post_id}" if self.post_id else ""


@dataclass
class FlaggedNote:
    """A post that is not a live call: no real strike, two outcomes, or only a potential setup."""
    reason: str              # 'no-strike', 'no-side', 'conditional', 'potential', or 'flow'
    detail: str
    handle: str = ""
    author_id: str = ""
    post_id: str = ""
    posted_at: Optional[datetime] = None
    text: str = ""

    @property
    def url(self):
        return f"https://x.com/{self.handle or 'i'}/status/{self.post_id}" if self.post_id else ""


def _norm_ticker(t: str) -> str:
    t = t.upper()
    return "SPX" if t == "SPXW" else t


def _find_ticker(text: str, pos: int) -> Optional[str]:
    """Nearest $TICKER before the contract; else bare symbol just before strike; else known bare; else after.

    Prefer the symbol next to the contract so later commentary like ``incase $BTC wants to wakeup``
    cannot steal the ticker from ``Trade Alert IBIT $34C``.
    """
    before = [(m.start(), m.group(1)) for m in RE_DOLLAR_TICKER.finditer(text) if m.start() < pos]
    before = [b for b in before if b[1].upper() not in NOT_TICKERS]
    if before:
        return _norm_ticker(before[-1][1])
    # Immediate bare ticker right before the strike (within ~24 chars)
    near = text[max(0, pos - 24):pos]
    m = re.search(r"\b([A-Za-z]{1,5})\s*$", near)
    # Must look like a symbol (uppercase, or a known one like "Spy"): not "added 743C" or "02 Dec 743C"
    if m and m.group(1).upper() not in NOT_TICKERS and (m.group(1).isupper() or m.group(1).upper() in KNOWN_BARE):
        return _norm_ticker(m.group(1))
    bare = [(m.start(), m.group(1)) for m in RE_BARE_TICKER.finditer(text.upper())
            if m.group(1) in KNOWN_BARE]
    bb = [b for b in bare if b[0] < pos]
    if bb:
        return _norm_ticker(bb[-1][1])
    after = [m.group(1) for m in RE_DOLLAR_TICKER.finditer(text) if m.start() > pos and m.group(1).upper() not in NOT_TICKERS]
    after += [b[1] for b in bare if b[0] > pos]
    return _norm_ticker(after[0]) if after else None


def _next_weekday(today: date, wd: int) -> date:
    days = (wd - today.weekday()) % 7
    return today + timedelta(days=days or 7)


def _parse_expiry(text: str, ticker: str, today: date):
    t = text.upper()
    # 0DTE / ODTE (letter O) / same-day → expiry is today
    if re.search(r"\b[0O]\s?DTE\b|\bSAME[- ]DAY\b|\bEXP(IRES|IRING)? TODAY\b", t):
        return today, "0DTE"
    m = re.search(r"\b1\s?DTE\b", t)
    if m:
        d = today + timedelta(days=3 if today.weekday() == 4 else 1)
        return d, "1DTE"
    for m in re.finditer(r"(?<![\d.$])(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?![\d%])", t):
        # "take profits on 1/2" is half the position
        if m.group(0) == "1/2" and re.search(r"\b(?:ON|SOLD|SELL|TRIM(?:MED)?|OUT|OFF|TAKE|TOOK|ANOTHER)\s*$", t[:m.start()]):
            continue
        mo, dy, yr = int(m.group(1)), int(m.group(2)), m.group(3)
        if 1 <= mo <= 12 and 1 <= dy <= 31:
            y = int(yr) + (2000 if yr and len(yr) == 2 else 0) if yr else today.year
            try:
                d = date(y, mo, dy)
                if not yr and (today - d).days > 60:
                    d = date(y + 1, mo, dy)
                if d.weekday() > 4:     # nothing expires on a weekend
                    continue
                return d, d.strftime("%m/%d" if d.year == today.year else "%m/%d/%y")
            except ValueError:
                pass
    m = re.search(r"\b(\d{1,2})(?:ST|ND|RD|TH)?\s+(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s*(\d{2,4})?\b", t) or \
        re.search(r"\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s+(\d{1,2})(?:ST|ND|RD|TH)?(?:,?\s*(\d{4}))?\b", t)
    if m:
        g = m.groups()
        if g[0].isdigit():
            dy, mo, yr = int(g[0]), MONTHS[g[1][:3]], g[2]
        else:
            mo, dy, yr = MONTHS[g[0][:3]], int(g[1]), g[2]
        y = (int(yr) + (2000 if len(yr) == 2 else 0)) if yr else today.year
        try:
            d = date(y, mo, dy)
            if not yr and (today - d).days > 60:
                d = date(y + 1, mo, dy)
            return d, d.strftime("%m/%d" if d.year == today.year else "%m/%d/%y")
        except ValueError:
            pass
    # Month + year only (e.g. "March 2027 1130 put") → standard monthly expiry (3rd Friday)
    # Also "Jan '27"
    m = re.search(r"\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*\.?\s+(\d{4}\b|['’]\d{2}\b)", t)
    if m:
        yr = m.group(2).lstrip("'’")
        mo, y = MONTHS[m.group(1)[:3]], int(yr) + (2000 if len(yr) == 2 else 0)
        d = date(y, mo, 15)
        d = d + timedelta(days=(4 - d.weekday()) % 7)  # first Friday on/after the 15th ≈ 3rd Friday
        if d.day > 21:
            d -= timedelta(days=7)
        return d, d.strftime("%b %y")
    m = re.search(r"\b(?:(EXP(?:IRY|IRES)?|NEXT)\s+)(MON|TUE|WED|THU|FRI)[A-Z]*\b", t) or \
        re.search(r"\b()(MON|TUE|WED|THU|FRI)[A-Z]*\s+(?:CALLS?|PUTS?|EXP)", t)
    if m:
        wd = WEEKDAYS[m.group(2)]
        d = _next_weekday(today, wd) if (wd != today.weekday() or "NEXT" in t) else today
        return d, ("0DTE" if d == today else d.strftime("%a %m/%d"))
    # "$mu 740c 4th 15.80" — bare ordinal day: the next date with that day, if within ~10 days
    m = re.search(r"(?<![\d/])\b(\d{1,2})(?:ST|ND|RD|TH)\b"
                  r"(?!\s+(?:OF\s+)?(?:TIME|ENTRY|ENTRIES|TRY|ALERT|ADD|PLAY|TRADE|ROUND|HALF|HOUR|QUARTER|LEG|WAVE|TARGET|TRIM|CANDLE)\b)", t)
    if m:
        dy = int(m.group(1))
        for k in range(11):
            d = today + timedelta(days=k)
            if d.day == dy and d.weekday() < 5:
                return d, ("0DTE" if d == today else d.strftime("%m/%d" if d.year == today.year else "%m/%d/%y"))
    if re.search(r"\bWEEKL(Y|IES)\b|\bTHIS WEEK\b", t):
        d = today + timedelta(days=(4 - today.weekday()) % 7)
        return d, "weekly " + d.strftime("%m/%d")
    # No specific date (and daily names like SPY/QQQ) → treat as today / ODTE
    return today, "0DTE?"


# Dollar sizes like "$1.29M" / "$940K" / "2.5B" are premium or notional, never a fill.
NOT_SIZE = r"(?!\d|\.\d|\s?[KMB]\b|\s?[KMB]\+)"
RE_ENTRY_EXPLICIT = re.compile(r"(?:@|(?<!stock )(?<!spot )(?<!price )\bat\b|\bentry(?:\s+mid)?\b|\bfill(?:ed)?\b|\bavg(?:\s+is)?\b|\bfor\b|\bpaid\b)\s*:?\s*\$?\s*(\d*\.\d{1,3}|\d{1,4})" + NOT_SIZE + r"(\$)?", re.I)
RE_ENTRY_BARE = re.compile(r"(?<![\w/$%])\$?(\d*\.\d{1,3})" + NOT_SIZE + r"\$?(?![\d%/])", re.I)
# "from the 12.70 entry" / ".16 entry" — number tagged as entry (may sit after commentary)
RE_ENTRY_TAGGED = re.compile(
    r"(?:\bfrom\s+(?:the\s+)?|@)?\$?\s*(\d*\.\d{1,3}|\d{1,4})\s+entr(?:y|ies)\b",
    re.I,
)


def _join_commas(clean: str) -> str:
    """"7,200 put" is strike 7200. "bought 5,000 puts" is a contract count, so it is removed."""
    index = bool(RE_INDEX.search(clean))

    def strike(m):
        plural = m.group(4).lower() in ("calls", "puts")
        return f"{m.group(1)}{m.group(2)}{m.group(3)}" if index or m.group(1) or not plural else " "
    clean = RE_COMMA_STRIKE.sub(strike, clean)
    return RE_WORD_COMMA.sub(r"\1\2\3", clean) if index else clean


def _is_stock_price(entry: float, strike: float, flags: list) -> bool:
    """"723P @ 725.22" / "723C off that 720.93 tap": the stock's price, not a premium."""
    raw = entry * 100 if "cents?" in flags else entry
    return strike >= 20 and abs(raw - strike) <= 0.15 * strike


def _entry_val(raw: str, flags: list) -> float:
    val = float(raw)
    if "." not in raw and val >= 10:
        # "$63" style quotes usually mean cents (0.63)
        val = val / 100.0
        flags.append("cents?")
    return val


def _parse_entry(seg: str):
    """seg = text right after the contract (up to next contract)."""
    s = re.sub(r"\b\d{1,2}/\d{1,2}(/\d{2,4})?\b", " ", seg)          # strip dates
    s = re.sub(r"\b\d\s?DTE\b", " ", s, flags=re.I)
    # Underlying levels, TP/stop trails, and option marks — not the fill
    s = re.sub(
        r"\b(stock|spot|price|underlying|pt|target|trigger|stop'?s?|trail(?:ing)?|tp\d*|option)\b"
        r"\W{0,3}(is|at|of|:)?\s*~?\$?\d[\d.,]*",
        " ",
        s,
        flags=re.I,
    )
    s = re.sub(r"\b\d+m\s+clos(?:e|ed|ing)\s+at\s*~?\$?\d[\d.,]*", " ", s, flags=re.I)
    s = re.sub(r"\bclos(?:e|ed|ing)\s+at\s*~?\$?\d[\d.,]*", " ", s, flags=re.I)
    s = re.sub(r"\bthrough\s+tp\d*\s*~?\$?\d[\d.,]*", " ", s, flags=re.I)
    flags = []
    # Prefer an explicitly tagged entry anywhere in the segment (handles long mid-sentence fills)
    m = RE_ENTRY_TAGGED.search(s)
    if m:
        return _entry_val(m.group(1), flags), flags
    m = RE_ENTRY_EXPLICIT.search(s)
    if m and m.start() < 40:
        return _entry_val(m.group(1), flags), flags
    m = RE_ENTRY_BARE.search(s)
    if m and m.start() < 30:
        return float(m.group(1)), flags
    return None, flags


def _conditional_why(clean: str, hits) -> Optional[str]:
    """A post that offers two outcomes based on where price goes, not one live call."""
    call = put = False
    for _s, _e, _strike, typ, _kind in hits:
        if typ[:1].lower() == "c":
            call = True
        elif typ:
            put = True
    bull = re.search(r"\bbullish\b", clean, re.I)
    bear = re.search(r"\bbearish\b", clean, re.I)
    held = re.search(r"\bif price\b.{0,90}\b(defend|holds?|bought|above)\b", clean, re.I)
    off = re.search(r"\bhands off\b|\bstay out\b", clean, re.I)
    two = re.search(r"\btwo plays\b|\blong/short\b", clean, re.I)
    up_down = re.search(r"\bupside\b", clean, re.I) and re.search(r"\bdownside\b", clean, re.I)
    split = (re.search(r"\babove\b", clean, re.I) and re.search(r"\bbelow\b", clean, re.I)
             and re.search(r"\blongs?\b", clean, re.I) and re.search(r"\b(shorts?|fade|puts?)\b", clean, re.I))
    if (call and put) or (bull and bear) or (held and off) or two or up_down or split:
        return "two outcomes depending on the price move"
    return None


def _potential_why(clean: str) -> Optional[str]:
    """A trade idea with a trigger is a plan, not a call someone has entered."""
    if re.search(r"\b(?:you|we) could buy\b", clean, re.I):
        return "hypothetical example, not an entered call"
    if not re.search(r"\btrade idea\b", clean, re.I):
        return None
    if re.search(r"(?:@|(?:\bentry(?:\s+mid)?|\bfill(?:ed)?|\bbought|\badding|\badded|\bpaid|\bavg)\b)\s*:?\s*\$?\s*\d", clean, re.I):
        return None
    return "trade idea with a trigger, not an entered call"


# "Failing to break out ... is going to set up another entry into the $QQQ 667P 668P":
# an entry that may come later, not one the poster took.
RE_FUTURE_ENTRY = re.compile(
    r"\b(?:will|would|could|may|might|can|going to|gonna|likely to)\s+(?:(?:likely|probably|then|also)\s+)?"
    r"set\s?up\s+(?:(?:an|a|another|the|our|my|your|new|next|nice|good|great)\s+){0,3}(?:re-?)?entr(?:y|ies)\b",
    re.I,
)
RE_TOOK_TRADE = re.compile(r"\b(?:took|bought|bot|entered|grabbed|add(?:ed|ing)|filled)\b", re.I)


def _future_entry_why(clean: str) -> Optional[str]:
    """Only for posts with no fill price: a real call may still discuss the next setup."""
    if RE_FUTURE_ENTRY.search(clean) and not RE_TOOK_TRADE.search(clean):
        return "possible later entry, not an entered call"
    return None


def _is_prior_gain(clean: str) -> bool:
    """Past results / day performance boards — omit entirely (not live, not flagged)."""
    if (RE_PRIOR_GAIN.search(clean) or RE_CALL_FOR_PCT.search(clean) or RE_COMMA_PCT.search(clean)
            or RE_PNL_BRAG.search(clean)):
        return True
    if RE_DAY_PERF.search(clean):
        return True
    # Scoreboard: several "TICKER 780c 1351%" style result lines
    if len(RE_PCT_RESULT_LINE.findall(clean)) >= 3:
        return True
    if RE_RECAP.search(clean) and not re.search(r"\bentry alert\b|\btrade alert\b", clean, re.I):
        return True
    return False


def _reject_strike(clean: str, start: int, end: int, strike: float, kind: str) -> Optional[str]:
    """None when this is a strike price. Otherwise a short reason to flag, not trade."""
    if re.match(r"\s*%", clean[end:end + 6]):
        return "percent, not a strike"
    # "4 put prints" / "3 call prints" — count of flow prints, not a strike
    if re.match(r"\s*prints?\b", clean[end:end + 12], re.I):
        return "flow print count, not a strike"
    if re.match(r"\s*wall\b", clean[end:end + 8], re.I):
        return "gamma level, not a contract"
    if strike == int(strike) and 1990 <= int(strike) <= 2040:
        window = clean[max(0, start - 40):min(len(clean), end + 40)]
        if re.search(r"\b(revenue|estimates?|earnings|annual)\b", window, re.I):
            return f"{int(strike)} is not an option strike"
        if kind != "strike-type" and "$" not in clean[start:end]:
            return f"{int(strike)} looks like a year, not a strike"
    return None


def _note(reason: str, detail: str, raw: str, posted_at, handle, author_id, post_id) -> FlaggedNote:
    return FlaggedNote(reason, detail, handle, author_id, post_id, posted_at, raw)


def drop_reason(text: str) -> str:
    """Why analyze_post returned nothing, for the dropped-post log."""
    raw = (text or "").replace("&amp;", "&")
    if not raw.strip():
        return "empty"
    if raw.startswith("RT @"):
        return "repost"
    clean = _clean(raw)
    if _is_prior_gain(clean):
        for name, rx in (("recap", RE_PRIOR_GAIN), ("recap", RE_CALL_FOR_PCT), ("recap", RE_COMMA_PCT),
                         ("past gain", RE_PNL_BRAG), ("day results", RE_DAY_PERF), ("recap or exit", RE_RECAP)):
            m = rx.search(clean)
            if m:
                return f"{name}: {' '.join(m.group(0).split())}"
        return "recap: list of results"
    return "no contract found"


def _clean(raw: str) -> str:
    clean = RE_URL.sub(" ", raw)
    clean = re.sub(r"[·|]", " ", clean)
    # X renders "@0.49" as an "@0" mention link, so the scraped text reads "@0 .49"
    return re.sub(r"@\s?(\d{1,4})\s+\.(\d{1,3})\b", r"@\1.\2", clean)


def _after_brag(clean: str) -> Optional[str]:
    """Text after a P/L brag ("$40 into $110 $QQQ 661P ... $QQQ 661C or 660C next"), else None."""
    if not RE_PNL_BRAG.search(clean):
        return None
    rest = RE_BRAG_LEAD.sub(" ", clean)
    return rest if RE_NEXT_ENTRY.search(rest) and not _is_prior_gain(rest) else None


def analyze_post(text: str, posted_at: datetime, handle: str = "", author_id: str = "", post_id: str = ""):
    """Return (live calls, flagged notes). Flagged notes stay out of the live table."""
    if not text:
        return [], []
    raw = text.replace("&amp;", "&")
    if raw.startswith("RT @"):
        return [], []
    clean = _clean(raw)
    if _is_prior_gain(clean):
        rest = _after_brag(clean)
        live = analyze_post(rest, posted_at)[0] if rest else []
        if not live:
            return [], []
        names = ", ".join(f"{c.ticker} {c.strike:g}{c.opt_type}" for c in live)
        return [], [_note("potential", f"setup mentioned after a past gain: {names}",
                          raw, posted_at, handle, author_id, post_id)]
    clean = _join_commas(clean)
    clean = RE_DATED_COMMA.sub(r"\1\2", clean)
    today = posted_at.date()
    hits = []
    for m in RE_STRIKE_TYPE.finditer(clean):
        hits.append((m.start(), m.end(), m.group(1), m.group(2), "strike-type"))
    for m in RE_TYPE_STRIKE.finditer(clean):
        hits.append((m.start(), m.end(), m.group(2), m.group(1), "type-strike"))
    for m in RE_WORD_STRIKE.finditer(clean):
        if not any(h[0] <= m.start() < h[1] or m.start() <= h[0] < m.end() for h in hits):
            hits.append((m.start(), m.end(), m.group(2), m.group(1), "word"))
    # "$TBBK / 20 NOV 26 $50 / $1.10" — date + strike, no C/P (type stays empty)
    for m in RE_DATED_BARE.finditer(clean):
        s, e = m.start(), m.end()
        if any(h[0] <= s < h[1] or s <= h[0] < e for h in hits):
            continue
        hits.append((s, e, m.group(4), "", "dated-bare"))
    # "$spx 7335@4" — only when nothing else matched, so "750C 10 @ .50" is not strike 10
    if not hits:
        for m in RE_AT_BARE.finditer(clean):
            hits.append((m.start(), m.end(), m.group(1).replace(",", ""), "", "at-bare"))
    if not hits:
        return [], []
    hits.sort()
    why_two = _conditional_why(clean, hits)
    if why_two:
        return [], [_note("conditional", why_two, raw, posted_at, handle, author_id, post_id)]
    why_potential = _potential_why(clean)
    if why_potential:
        return [], [_note("potential", why_potential, raw, posted_at, handle, author_id, post_id)]
    strong_flow = bool(RE_FLOW_STRONG.search(clean))
    is_flow = strong_flow or bool(RE_FLOW.search(clean))
    out, seen, flagged, no_side = [], set(), [], []
    for i, (s, e, strike_s, typ, kind) in enumerate(hits):
        strike = float(strike_s)
        if strike <= 0.5:
            continue
        why = _reject_strike(clean, s, e, strike, kind)
        if why:
            flagged.append(_note("no-strike", f"{clean[s:e].strip()}: {why}", raw, posted_at, handle, author_id, post_id))
            continue
        ticker = _find_ticker(clean, s)
        if not typ:             # never guess the side
            if ticker:
                no_side.append(f"{ticker} {strike:g}")
            continue
        if not ticker:
            flagged.append(_note("no-strike", f"{clean[s:e].strip()}: no ticker with this strike", raw, posted_at, handle, author_id, post_id))
            continue
        opt = "C" if typ[0].lower() == "c" else "P"
        nxt = hits[i + 1][0] if i + 1 < len(hits) else len(clean)
        seg = clean[e:nxt] if nxt - e > 3 else clean[e:]
        entry, eflags = _parse_entry(seg)
        if entry is None and i + 1 < len(hits):     # "700C 699C 1.00-1.30" shared entry
            entry, eflags = _parse_entry(clean[hits[-1][1]:])
        if entry is None:  # entry written before contract, e.g. "$INTC 0dte $68 C .84" handled; "@1.2 for 450c"
            pass
        if entry is not None and _is_stock_price(entry, strike, eflags):
            entry, eflags = None, []
        prev_end = hits[i - 1][1] if i > 0 else 0
        # A date written just before the strike ("Dec 2 457.5P") wins; in a list, the text
        # after a strike usually starts the next contract's date.
        # A ticker in that window ("11/11 $SMCI 29.5C") means the date belongs to the previous contract.
        before = clean[max(prev_end, s - 16):s]
        tick = list(RE_TICKER_MARK.finditer(before))
        if tick:
            before = before[tick[-1].start():]
        exp, label = _parse_expiry(before, ticker, today)
        if "?" in label or label.startswith("weekly"):
            exp, label = _parse_expiry(clean[s:nxt], ticker, today)      # text after the contract
        # "weekly" in later commentary must not hide an explicit date written before the strike
        if "?" in label or label.startswith("weekly"):
            exp, label = _parse_expiry(clean[prev_end:nxt], ticker, today)
        if "?" in label or label.startswith("weekly"):
            exp, label = _parse_expiry(clean, ticker, today)
        flags = list(eflags)
        if "?" in label:
            flags.append("exp-assumed")
        if exp and exp < today:
            flags.append("expired")
        if entry is None:
            flags.append("no-entry")
        if is_flow:
            flags.append("flow")
        if re.search(r"\b(sell|selling|sold to open|short)\b", clean, re.I):
            flags.append("short?")
        c = OptionCall(ticker, opt, strike, exp, label, entry, flags, handle, author_id, post_id, posted_at, raw)
        if c.key in seen:
            continue
        seen.add(c.key)
        out.append(c)
    if no_side:     # one note per post: the tracker keys notes on (post, reason)
        flagged.append(_note("no-side", f"{', '.join(dict.fromkeys(no_side))}: no call or put in the post",
                             raw, posted_at, handle, author_id, post_id))
    # Flow reports ("$4.9M of SPY puts at the ask") describe someone else's trade, not a call
    # the poster took. A real call that merely says "sweep" still carries its own fill.
    if out and (strong_flow or (is_flow and not any(c.entry is not None for c in out))):
        contracts = ", ".join(f"{c.ticker} {c.strike:g}{c.opt_type}" for c in out)
        flagged.append(_note("flow", f"options flow, not the poster's trade: {contracts}",
                             raw, posted_at, handle, author_id, post_id))
        return [], flagged
    if out and not any(c.entry is not None for c in out):
        why_future = _future_entry_why(clean)
        if why_future:
            flagged.append(_note("potential", why_future, raw, posted_at, handle, author_id, post_id))
            return [], flagged
    return out, flagged


def parse_post(text: str, posted_at: datetime, handle: str = "", author_id: str = "", post_id: str = "") -> List[OptionCall]:
    return analyze_post(text, posted_at, handle, author_id, post_id)[0]
