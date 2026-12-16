"""Take / Watch / Skip decision agent for scored contracts. ADVICE ONLY: it never places orders.

For each watchlist row the agent reads the contract's own numbers first (option quote, spread,
IV, liquidity, moneyness, trend, reach, RVOL, mark vs the poster's entry, Conf) and only then the
TraderGrader rank, which nudges a borderline score but never overrides a contract rule.

  1. Hard rules   -> SKIP (expired, misread strike, spread too wide, IV extreme, thin, far OTM,
                     already ran / already failing vs the poster's entry, penny contract)
                  -> WATCH when there is no live option quote or the quotes are the prior close.
  2. Score        -> Conf + a small TG adjustment (green +3..+5, yellow -3) against the
                     TAKE_AT / WATCH_AT thresholds.
  3. Conflicts    -> where the contract's own signals disagree (high Conf against the trend,
                     mid Conf with strong momentum), Claude makes the call if enabled
                     (--agent claude); otherwise a conservative rule decides.
  4. Time window  -> a 0DTE TAKE (rules or Claude) before 10:00 ET or from the 16:00 ET close
                     is held at WATCH.

Every decision carries a one-line reason and an entry / stop / target on the option premium.
Decisions and their outcomes are logged under logs/ (see AgentLog) so `score_decisions.py`
can check later whether Takes beat the plain Conf ranking.
"""
from __future__ import annotations

import csv
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from datetime import date, datetime, time as clock
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

TAKE, WATCH, SKIP = "TAKE", "WATCH", "SKIP"
ACTION_RANK = {TAKE: 3, WATCH: 2, SKIP: 1}

# ----------------------------------------------------------------- thresholds (contract first)
TAKE_AT = 70            # adjusted score at or above -> TAKE
WATCH_AT = 50           # adjusted score at or above -> WATCH, below -> SKIP
MAX_SPREAD_0DTE = 0.30  # (ask - bid) / mid
MAX_SPREAD_SWING = 0.35
MAX_IV = 2.00           # 200% implied volatility
MIN_LIQUIDITY = 100     # option volume + open interest
MAX_OTM_0DTE = 2.0      # % out of the money
MAX_OTM_SWING = 10.0
CHASE_0DTE = 0.60       # mark already +60% over the poster's entry
CHASE_SWING = 0.80
FAILING = -0.50         # mark already -50% under the poster's entry
MIN_MARK = 0.05
# 0DTE TAKEs are allowed only from TAKE_FROM_0DTE up to (not including) TAKE_UNTIL_0DTE, ET.
TAKE_FROM_0DTE = clock(10, 0)
TAKE_UNTIL_0DTE = clock(16, 0)
# Plan on the option premium.
STOP_0DTE, TARGET_0DTE = 0.30, 0.50     # -30% / +50%
STOP_SWING, TARGET_SWING = 0.40, 0.80   # -40% / +80%
# TraderGrader comes second: a small nudge to the contract score, never a hard rule.
TG_TOP_N = 10


def tg_adjust(rank: Optional[int], band: Optional[str]) -> int:
    if band == "green":
        return 5 if rank is not None and rank <= TG_TOP_N else 3
    if band == "yellow":
        return -3
    return 0


@dataclass
class Facts:
    """Everything the agent reads for one row. Built from a Tracker row by facts_from_row."""
    ticker: str
    side: str                      # C / P
    strike: float
    expiry: Optional[str]          # ISO date
    is_0dte: bool
    conf: int
    poster_entry: Optional[float] = None
    price: Optional[float] = None  # underlying
    vwap: Optional[float] = None
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    rvol: Optional[float] = None
    bid: Optional[float] = None
    ask: Optional[float] = None
    mark: Optional[float] = None
    volume: Optional[float] = None
    oi: Optional[float] = None
    iv: Optional[float] = None
    posters: int = 1
    tg_rank: Optional[int] = None
    tg_band: Optional[str] = None
    flags: list = field(default_factory=list)
    conf_why: str = ""

    @property
    def prior_close(self) -> bool:
        return "prior-close" in self.flags

    @property
    def otm_pct(self) -> Optional[float]:
        if not self.price:
            return None
        sign = 1 if self.side == "C" else -1
        return sign * (self.strike - self.price) / self.price * 100

    @property
    def spread(self) -> Optional[float]:
        if self.bid and self.ask and self.ask >= self.bid > 0:
            return (self.ask - self.bid) / ((self.ask + self.bid) / 2)
        return None

    @property
    def vs_entry(self) -> Optional[float]:
        if self.mark and self.poster_entry:
            return (self.mark - self.poster_entry) / self.poster_entry
        return None

    @property
    def trend(self) -> Optional[str]:
        """with / mixed / against: spot vs VWAP and open, in the direction of the call/put."""
        if self.price is None:
            return None
        refs = [r for r in (self.vwap, self.open) if r is not None]
        if not refs:
            return None
        sign = 1 if self.side == "C" else -1
        t = sum(1 for r in refs if sign * (self.price - r) > 0) / len(refs)
        return "with" if t == 1 else "against" if t == 0 else "mixed"


@dataclass
class Decision:
    action: str
    reason: str
    entry: Optional[float] = None
    stop: Optional[float] = None
    target: Optional[float] = None
    source: str = "rules"          # rules | claude | rules (claude pending) | rules (claude off)
    score: Optional[int] = None    # Conf after the TG nudge
    conflict: str = ""             # why the rules disagreed (sent to Claude), if they did
    held: bool = False             # a TAKE held at WATCH by the 0DTE time window

    def view(self) -> dict:
        return dict(action=self.action, reason=self.reason, entry=self.entry, stop=self.stop,
                    target=self.target, source=self.source, score=self.score)


def _r(x: Optional[float]) -> Optional[float]:
    return None if x is None else round(x, 2)


def make_plan(f: Facts) -> tuple[Optional[float], Optional[float], Optional[float]]:
    """Entry at the current mark (limit at mid), stop and target on the premium."""
    entry = f.mark
    if not entry:
        return None, None, None
    stop_pct, tgt_pct = (STOP_0DTE, TARGET_0DTE) if f.is_0dte else (STOP_SWING, TARGET_SWING)
    return _r(entry), _r(entry * (1 - stop_pct)), _r(entry * (1 + tgt_pct))


def hard_rules(f: Facts) -> Optional[Decision]:
    """Contract rules that decide on their own, before any score or TG rank."""
    if "expired" in f.flags:
        return Decision(SKIP, "contract expired")
    if "strike-far" in f.flags:
        return Decision(SKIP, "strike is far from spot, likely a misread")
    if f.prior_close:
        return Decision(WATCH, "quotes are the prior close, re-check after 9:30 ET")
    if not f.mark:
        return Decision(WATCH, "no live option quote yet")
    if f.mark < MIN_MARK:
        return Decision(SKIP, f"premium {f.mark:.2f} is a lotto")
    spr = f.spread
    max_spr = MAX_SPREAD_0DTE if f.is_0dte else MAX_SPREAD_SWING
    if spr is not None and spr > max_spr:
        return Decision(SKIP, f"spread {spr*100:.0f}% too wide (max {max_spr*100:.0f}%)")
    if f.iv is not None and f.iv > MAX_IV:
        return Decision(SKIP, f"IV {f.iv*100:.0f}% extreme")
    liq = (f.volume or 0) + (f.oi or 0)
    if (f.volume is not None or f.oi is not None) and liq < MIN_LIQUIDITY:
        return Decision(SKIP, f"thin contract (vol+OI {liq:.0f})")
    otm = f.otm_pct
    max_otm = MAX_OTM_0DTE if f.is_0dte else MAX_OTM_SWING
    if otm is not None and otm > max_otm:
        return Decision(SKIP, f"OTM {otm:.1f}% too far for {'0DTE' if f.is_0dte else 'a swing'}")
    ch = f.vs_entry
    chase = CHASE_0DTE if f.is_0dte else CHASE_SWING
    if ch is not None and ch > chase:
        return Decision(SKIP, f"already +{ch*100:.0f}% since the post, chasing")
    if ch is not None and ch < FAILING:
        return Decision(SKIP, f"already {ch*100:.0f}% vs the post's entry, setup failing")
    return None


def conflict_of(f: Facts) -> str:
    """Where the contract's own numbers disagree. These go to Claude when it is on."""
    if f.conf >= TAKE_AT and f.trend == "against":
        return f"Conf {f.conf} is high but price is against the trend"
    if WATCH_AT + 10 <= f.conf < TAKE_AT and f.trend == "with" and (f.rvol or 0) >= 1.5:
        return f"Conf {f.conf} is middling but trend and volume (RVOL {f.rvol:.1f}x) are strong"
    if f.conf >= TAKE_AT and f.vs_entry is not None and f.vs_entry > (CHASE_0DTE if f.is_0dte else CHASE_SWING) / 2:
        return f"Conf {f.conf} is high but the mark is already +{f.vs_entry*100:.0f}% since the post"
    return ""


def decide_rules(f: Facts) -> Decision:
    """Rule decision: contract numbers first, then the TG nudge, then a conservative conflict rule."""
    entry, stop, target = make_plan(f)
    hard = hard_rules(f)
    if hard:
        if hard.action == WATCH:
            hard.entry, hard.stop, hard.target = entry, stop, target
        hard.score = f.conf
        return hard
    adj = tg_adjust(f.tg_rank, f.tg_band)
    score = max(0, min(100, f.conf + adj))
    base = TAKE if f.conf >= TAKE_AT else WATCH if f.conf >= WATCH_AT else SKIP
    action = TAKE if score >= TAKE_AT else WATCH if score >= WATCH_AT else SKIP
    bits = [f"Conf {f.conf}"]
    if f.trend:
        bits.append(f"{f.trend} trend")
    spr = f.spread
    if spr is not None:
        bits.append(f"spread {spr*100:.0f}%")
    if action != base:
        who = f"TG #{f.tg_rank} {f.tg_band}" if f.tg_rank else f"TG {f.tg_band}"
        bits.append(f"{who} tipped it {'up' if ACTION_RANK[action] > ACTION_RANK[base] else 'down'}")
    conflict = conflict_of(f)
    if conflict and action == TAKE and f.trend == "against":
        action = WATCH
        bits.append("against trend, wait for it to turn")
    elif conflict and action == TAKE:
        action = WATCH
        bits.append("extended since the post, wait for a pullback")
    return Decision(action, ", ".join(bits), entry, stop, target, score=score, conflict=conflict)


def time_gate(f: Facts, d: Decision, asof: datetime) -> Decision:
    """Hold a 0DTE TAKE at WATCH outside the allowed window. Returns a copy: d may be Claude's cached answer."""
    if d.action != TAKE or not f.is_0dte:
        return d
    t = (asof.astimezone(ET) if asof.tzinfo else asof).time()
    if t < TAKE_FROM_0DTE:
        why = f"no 0DTE TAKE before {TAKE_FROM_0DTE:%H:%M} ET"
    elif t >= TAKE_UNTIL_0DTE:
        why = "market closed, no 0DTE TAKE"
    else:
        return d
    return replace(d, action=WATCH, reason=f"{why} ({d.reason})", held=True)


# ----------------------------------------------------------------- Claude for judgment calls
SYSTEM = """You review one options contract that a trader posted on X and decide whether a disciplined \
day trader should TAKE it now, WATCH it for a better entry, or SKIP it. You give advice only; nothing \
you say places an order.

Weigh the contract's own numbers first: premium mark vs the poster's entry, bid/ask spread, IV, \
liquidity, how far out of the money it is, days to expiry, trend (spot vs VWAP and day open), whether \
the day's high/low already reached the strike, and relative volume. Conf is the app's 0-100 summary \
of those. The TraderGrader rank of the poster comes second: use it only to break a close call.

The rule engine flagged a conflict in these numbers; resolve it. Prefer WATCH over TAKE when unsure. \
Keep the reason to one short sentence a trader can read at a glance. Give entry, stop and target as \
option premium prices: entry near the current mark, stop below entry, target above entry."""

SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": [TAKE, WATCH, SKIP]},
        "reason": {"type": "string"},
        "entry": {"type": "number"},
        "stop": {"type": "number"},
        "target": {"type": "number"},
    },
    "required": ["action", "reason", "entry", "stop", "target"],
    "additionalProperties": False,
}


def _bucket(x: Optional[float], step: float) -> Optional[float]:
    return None if x is None else round(x / step) * step


def judge_signature(f: Facts) -> tuple:
    """Coarse view of the facts: Claude is asked again only when one of these moves."""
    return (f.conf // 5, f.trend, _bucket(f.spread, 0.05), _bucket(f.vs_entry, 0.15),
            _bucket(f.otm_pct, 0.5), f.tg_band)


class ClaudeJudge:
    """Asks Claude about conflicted rows on a background thread; the rules answer until it replies."""

    def __init__(self, model: str = "claude-opus-5-5", effort: str = "low", max_calls: int = 300,
                 min_interval: float = 120.0, client=None):
        self.model = model
        self.effort = effort
        self.max_calls = max_calls          # per process run, a cost guard
        self.min_interval = min_interval    # seconds between asks for the same row
        self.calls = 0
        self.note = ""
        self._client = client
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="agent-claude")
        self._lock = threading.Lock()
        self._done: dict[tuple, tuple] = {}      # row key -> (signature, Decision)
        self._pending: set[tuple] = set()
        self._asked_at: dict[tuple, float] = {}
        self.on_result: Optional[Callable[[], None]] = None
        self.disabled = False

    def _get_client(self):
        if self._client is None:
            import anthropic   # lazy: only needed with --agent claude
            self._client = anthropic.Anthropic()
        return self._client

    def lookup(self, key: tuple, f: Facts, rules: Decision) -> Optional[Decision]:
        """Claude's decision for this row if it is current; otherwise queue an ask and return None."""
        sig = judge_signature(f)
        with self._lock:
            hit = self._done.get(key)
            if hit and hit[0] == sig:
                return hit[1]
            if self.disabled or key in self._pending or self.calls >= self.max_calls:
                return hit[1] if hit else None
            if time.time() - self._asked_at.get(key, 0) < self.min_interval:
                return hit[1] if hit else None
            self._pending.add(key)
            self._asked_at[key] = time.time()
            self.calls += 1
        self._pool.submit(self._ask, key, sig, f, rules)
        return hit[1] if hit else None

    def _prompt(self, f: Facts, rules: Decision) -> str:
        facts = {k: v for k, v in asdict(f).items() if v not in (None, [], "")}
        facts.update(otm_pct=_r(f.otm_pct), spread_pct=_r(f.spread * 100) if f.spread is not None else None,
                     mark_vs_poster_entry_pct=_r(f.vs_entry * 100) if f.vs_entry is not None else None,
                     trend=f.trend)
        return ("Contract facts (JSON):\n" + json.dumps(facts, sort_keys=True) +
                f"\n\nRule engine: {rules.action} ({rules.reason}).\nConflict: {rules.conflict}\n"
                f"Rule plan: entry {rules.entry}, stop {rules.stop}, target {rules.target}.")

    def _ask(self, key: tuple, sig: tuple, f: Facts, rules: Decision):
        dec = None
        try:
            resp = self._get_client().beta.messages.create(
                model=self.model,
                max_tokens=4000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={"effort": self.effort,
                               "format": {"type": "json_schema", "schema": SCHEMA}},
                system=SYSTEM,
                messages=[{"role": "user", "content": self._prompt(f, rules)}],
            )
            if resp.stop_reason == "refusal":
                self.note = "Claude declined; rules decide"
            else:
                text = next((b.text for b in resp.content if b.type == "text"), "")
                dec = self._parse(json.loads(text), rules)
                self.note = ""
        except ImportError:
            self.note = "anthropic package not installed (pip install -r requirements.txt); rules decide"
            self.disabled = True
        except Exception as e:   # auth, network, rate limit: keep the rules answer
            msg = str(e).splitlines()[0][:160] if str(e) else type(e).__name__
            self.note = f"Claude error: {msg}; rules decide"
            if type(e).__name__ in ("AuthenticationError", "PermissionDeniedError"):
                self.disabled = True
        with self._lock:
            self._pending.discard(key)
            if dec is not None:
                self._done[key] = (sig, dec)
        if dec is not None and self.on_result:
            try:
                self.on_result()
            except Exception:
                pass

    @staticmethod
    def _parse(d: dict, rules: Decision) -> Decision:
        action = d.get("action") if d.get("action") in ACTION_RANK else rules.action
        entry, stop, target = d.get("entry"), d.get("stop"), d.get("target")
        # Keep the rule plan when Claude's numbers are not a sane long-premium plan.
        if not (isinstance(entry, (int, float)) and isinstance(stop, (int, float))
                and isinstance(target, (int, float)) and 0 < stop < entry < target):
            entry, stop, target = rules.entry, rules.stop, rules.target
        reason = str(d.get("reason") or rules.reason).strip().replace("\n", " ")[:240]
        return Decision(action, reason, _r(entry), _r(stop), _r(target), source="claude",
                        score=rules.score, conflict=rules.conflict)


# ----------------------------------------------------------------- logging + outcome tracking
DECISION_HEADER = ["asof_et", "ticker", "type", "strike", "expiry", "callout_et", "action", "source",
                   "score", "conf", "tg_rank", "tg_band", "mark", "entry", "stop", "target",
                   "poster_entry", "reason", "url"]
OUTCOME_HEADER = ["ticker", "type", "strike", "expiry", "callout_et", "decided_et", "action", "source",
                  "conf", "tg_rank", "tg_band", "is_0dte", "entry", "stop", "target", "max_mark",
                  "min_mark", "last_mark", "result", "result_et"]


@dataclass
class Outcome:
    """What the contract did after the agent's first live decision on it."""
    action: str
    source: str
    decided_et: str
    conf: int
    tg_rank: Optional[int]
    tg_band: Optional[str]
    is_0dte: bool
    entry: float
    stop: float
    target: float
    max_mark: float
    min_mark: float
    last_mark: float
    result: str = "open"     # open | target | stop (whichever the mark reached first)
    result_et: str = ""

    def update(self, mark: float, now: str):
        self.max_mark = max(self.max_mark, mark)
        self.min_mark = min(self.min_mark, mark)
        self.last_mark = mark
        if self.result == "open":
            if mark >= self.target:
                self.result, self.result_et = "target", now
            elif mark <= self.stop:
                self.result, self.result_et = "stop", now


class AgentLog:
    """decisions_<date>.csv: one line each time a row's action changes (append-only).
    agent_outcomes_<date>.csv: per row, the first live decision and how the mark moved after it
    (rewritten each refresh; reloaded on restart)."""

    def __init__(self, log_dir: Path, day: date):
        self.decisions_csv = log_dir / f"decisions_{day.isoformat()}.csv"
        self.outcomes_csv = log_dir / f"agent_outcomes_{day.isoformat()}.csv"
        self.last: dict[tuple, tuple] = {}        # row key -> (action, source) last logged
        self.outcomes: dict[tuple, Outcome] = {}
        self._load()

    @staticmethod
    def _key(row: dict) -> tuple:
        try:
            strike = float(row.get("strike") or 0)
        except ValueError:
            strike = 0.0
        return ((row.get("ticker") or "").upper(), strike, (row.get("type") or "")[:1],
                row.get("expiry") or "", row.get("callout_et") or "")

    def _load(self):
        try:
            if self.decisions_csv.exists():
                with self.decisions_csv.open(newline="", encoding="utf-8") as fh:
                    for row in csv.DictReader(fh):
                        self.last[self._key(row)] = (row.get("action"), row.get("source"))
            if self.outcomes_csv.exists():
                with self.outcomes_csv.open(newline="", encoding="utf-8") as fh:
                    for row in csv.DictReader(fh):
                        try:
                            num = lambda k: float(row[k])
                            self.outcomes[self._key(row)] = Outcome(
                                row["action"], row["source"], row["decided_et"], int(float(row["conf"] or 0)),
                                int(row["tg_rank"]) if row.get("tg_rank") else None, row.get("tg_band") or None,
                                row.get("is_0dte") == "1", num("entry"), num("stop"), num("target"),
                                num("max_mark"), num("min_mark"), num("last_mark"),
                                row.get("result") or "open", row.get("result_et") or "")
                        except (KeyError, ValueError):
                            continue
        except OSError:
            pass

    def record(self, key: tuple, f: Facts, d: Decision, asof: datetime, url: str):
        live = bool(f.mark) and not f.prior_close
        now = asof.strftime("%Y-%m-%d %H:%M:%S")
        if self.last.get(key) != (d.action, d.source):
            self.last[key] = (d.action, d.source)
            new = not self.decisions_csv.exists()
            with self.decisions_csv.open("a", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh)
                if new:
                    w.writerow(DECISION_HEADER)
                w.writerow([now, key[0], key[2], key[1], key[3], key[4], d.action, d.source,
                            d.score if d.score is not None else "", f.conf, f.tg_rank or "", f.tg_band or "",
                            f.mark or "", d.entry or "", d.stop or "", d.target or "", f.poster_entry or "",
                            d.reason, url])
        if not live:
            return
        oc = self.outcomes.get(key)
        if oc is None and d.held:
            return   # start the outcome when the window opens, so a released TAKE is scored as a TAKE
        if oc is None and d.entry and d.stop and d.target:
            self.outcomes[key] = Outcome(d.action, d.source, now, f.conf, f.tg_rank, f.tg_band, f.is_0dte,
                                         d.entry, d.stop, d.target, f.mark, f.mark, f.mark)
        elif oc is not None:
            oc.update(f.mark, now)

    def write_outcomes(self):
        if not self.outcomes:
            return
        tmp = self.outcomes_csv.with_suffix(".tmp")
        with tmp.open("w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(OUTCOME_HEADER)
            for k, o in self.outcomes.items():
                w.writerow([k[0], k[2], k[1], k[3], k[4], o.decided_et, o.action, o.source, o.conf,
                            o.tg_rank or "", o.tg_band or "", "1" if o.is_0dte else "0", o.entry, o.stop,
                            o.target, o.max_mark, o.min_mark, o.last_mark, o.result, o.result_et])
        tmp.replace(self.outcomes_csv)


# ----------------------------------------------------------------- the agent
class TradeAgent:
    """mode: 'rules' (no API calls) or 'claude' (rules + Claude for conflicted rows)."""

    def __init__(self, mode: str = "rules", log_dir: Optional[Path] = None, day: Optional[date] = None,
                 judge: Optional[ClaudeJudge] = None, model: str = "claude-opus-5-5", effort: str = "low"):
        self.mode = mode
        self.judge = judge if judge is not None else (ClaudeJudge(model, effort) if mode == "claude" else None)
        self.log = AgentLog(log_dir, day) if log_dir is not None and day is not None else None
        self.latest: dict[tuple, Decision] = {}

    @property
    def note(self) -> str:
        if self.judge is None:
            return ""
        n = f"agent: Claude {self.judge.model}, {self.judge.calls} asks"
        return n + (f" · {self.judge.note}" if self.judge.note else "")

    def decide(self, key: tuple, f: Facts, asof: Optional[datetime] = None) -> Decision:
        d = decide_rules(f)
        if d.conflict:   # only set when no hard rule fired
            if self.judge is not None:
                got = self.judge.lookup(key, f, d)
                if got is not None:
                    d = got
                else:
                    d.source = "rules (claude pending)"
        if asof is not None:
            d = time_gate(f, d, asof)
        self.latest[key] = d
        return d

    def decide_rows(self, rows: list, facts_fn: Callable[[dict], Facts], key_fn: Callable[[dict], tuple],
                    asof: datetime, log: bool = True):
        for r in rows:
            key = key_fn(r)
            f = facts_fn(r)
            d = self.decide(key, f, asof)
            r["decision"] = d
            if log and self.log is not None:
                self.log.record(key, f, d, asof, getattr(r.get("first"), "url", "") or "")
        if log and self.log is not None:
            self.log.write_outcomes()


def facts_from_row(r: dict, asof: datetime, grade: tuple) -> Facts:
    """grade = (rank, band) of the best TraderGrader poster on the row, or (None, None)."""
    c, u, q, sc = r["first"], r.get("u"), r.get("q"), r["score"]
    mark = None
    if q is not None:
        mark = q.mid if q.mid is not None else q.last
    return Facts(
        ticker=c.ticker, side=c.opt_type, strike=c.strike,
        expiry=c.expiry.isoformat() if c.expiry else None,
        is_0dte=bool(c.expiry is None or c.expiry == asof.date()),
        conf=sc.total, poster_entry=r.get("entry"),
        price=u.price if u else None, vwap=u.vwap if u else None, open=u.open if u else None,
        high=u.high if u else None, low=u.low if u else None, rvol=u.rvol if u else None,
        bid=q.bid if q else None, ask=q.ask if q else None, mark=mark,
        volume=q.volume if q else None, oi=q.oi if q else None, iv=q.iv if q else None,
        posters=r.get("posters", len(r.get("handles") or [])),
        tg_rank=grade[0], tg_band=grade[1], flags=list(r.get("flags") or []),
        conf_why=", ".join(sc.reasons),
    )
