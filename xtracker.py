#!/usr/bin/env python3
"""xtracker-v2 — options-signal tracker fed by Chrome extension scrape (or optional X API).

Research/education tool only. Not financial advice. It never places trades.

  python xtracker.py --plugin --now          # plugin-only (no X API token)
  python xtracker.py --plugin --port 8081
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
from collections import OrderedDict
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from rich.console import Console, Group
from rich.live import Live
from rich.table import Table
from rich.text import Text

from agent import TradeAgent, facts_from_row
from parser import FlaggedNote, OptionCall, analyze_post, drop_reason, _is_prior_gain
from research import MarketData, poster_cred, prior_session, score_contract

ET = ZoneInfo("America/New_York")
API = "https://api.x.com/2"
HERE = Path(__file__).resolve().parent
LOG_DIR = HERE / "logs"


# ----------------------------------------------------------------- plugin normalize
def _strip_at(handle: str) -> str:
    return (handle or "").lstrip("@").strip()


def _callout_minute(c: OptionCall) -> str:
    """Posted minute ET (used for same-minute multi-poster merges and Added display)."""
    if not c.posted_at:
        return ""
    return c.posted_at.astimezone(ET).strftime("%Y-%m-%d %H:%M")


def _handle_key(handle: str) -> str:
    return (handle or "").lstrip("@").strip().lower()


def _row_key(c: OptionCall) -> tuple:
    """Default new-row key: contract + callout minute."""
    return (*c.key, _callout_minute(c))


def _resolve_row_key(groups: dict, c: OptionCall) -> tuple:
    """Place a call onto an existing row when it is a repost or same-minute consensus.

    - Same contract + same handle → always one row (collapses minute-by-minute spam).
    - Same contract + different handle + same callout minute → merge (consensus).
    - Same contract + different handle + different minute → new row.
    """
    ck = c.key
    handle = _handle_key(c.handle)
    minute = _callout_minute(c)
    # 1) Collapse same-poster updates / spam on this contract.
    if handle:
        for key, calls in groups.items():
            if key[:4] != ck:
                continue
            if any(_handle_key(x.handle) == handle for x in calls):
                return key
    # 2) Same-minute consensus across posters.
    for key, calls in groups.items():
        if key[:4] == ck and len(key) > 4 and key[4] == minute:
            return key
    return (*ck, minute)


def _status_id_from_url(url: str) -> str:
    m = re.search(r"/status/([^/?#]+)", url or "")
    return m.group(1) if m else ""


def normalize_plugin_record(rec: dict) -> dict | None:
    """Map a Chrome-extension scrape row into the X API post shape Tracker.ingest expects."""
    if not isinstance(rec, dict):
        return None
    text = (rec.get("text") or "").strip()
    if not text:
        return None
    # Prefer status id from url; fall back to extension id; else hash text+handle+time
    pid = str(rec.get("id") or "") or _status_id_from_url(rec.get("url") or "")
    handle = _strip_at(rec.get("handle") or "")
    created = rec.get("time") or rec.get("created_at") or rec.get("seen")
    if isinstance(created, (int, float)):
        created = datetime.fromtimestamp(created / (1000 if created > 1e12 else 1), tz=timezone.utc).isoformat()
    if not created:
        created = datetime.now(timezone.utc).isoformat()
    if isinstance(created, str):
        # Keep any explicit offset (Z, +hh:mm, -hh:mm); bare ISO without tz → treat as UTC.
        try:
            dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            created = dt.isoformat()
        except ValueError:
            created = datetime.now(timezone.utc).isoformat()
    if not pid:
        pid = "p" + hashlib.sha1(f"{handle}|{created}|{text}".encode()).hexdigest()[:16]
    author_id = str(rec.get("author_id") or handle or pid)
    post = {
        "id": pid,
        "author_id": author_id,
        "created_at": created if isinstance(created, str) else datetime.now(timezone.utc).isoformat(),
        "text": text,
    }
    avatar = (rec.get("avatar") or rec.get("profile_image_url") or "").strip()
    user = {
        "id": author_id,
        "username": handle or author_id,
        "name": rec.get("name") or handle or "",
        "created_at": rec.get("user_created_at"),
        "public_metrics": rec.get("public_metrics") or {},
        "profile_image_url": avatar,
    }
    return {"post": post, "user": user}


def _num_or_none(raw) -> float | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _posted_et(raw: str) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=ET)
    except ValueError:
        return None


def _expiry_or_none(raw) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _expiry_display(c: OptionCall) -> str:
    """Show 0DTE/ODTE (and assumed same-day) as today's date so the desk reads a real expiry."""
    label = (c.expiry_label or "").strip()
    lab_u = label.upper().replace(" ", "")
    if c.expiry and (lab_u in ("0DTE", "ODTE", "0DTE?", "ODTE?") or lab_u.startswith("WKLY?")):
        day = c.expiry.strftime("%m/%d")
        if lab_u in ("0DTE", "ODTE"):
            return f"0DTE {day}"
        return f"0DTE? {day}"
    return label or (c.expiry.strftime("%m/%d") if c.expiry else "-")


def _was_swing(c: OptionCall) -> bool:
    """True when the contract expires after the day it was posted (not same-day / 0DTE)."""
    return bool(c.expiry and c.posted_at and c.expiry > c.posted_at.date())


def _swing_still_open(c: OptionCall, today: date) -> bool:
    """Carry a swing until its expiry calendar day (inclusive)."""
    return _was_swing(c) and c.expiry is not None and c.expiry >= today


def _bucket_for(c: OptionCall, today: date) -> str:
    """UI section: dated future expiry → swing; same-day / assumed → 0dte."""
    if c.expiry and c.expiry > today:
        return "swing"
    return "0dte"


def _call_from_csv(row: dict) -> OptionCall | None:
    """Rebuild one logged call. Same columns the original xtracker writes."""
    if not row:
        return None
    ticker = (row.get("ticker") or "").strip().upper()
    opt = (row.get("type") or "").strip().upper()[:1]
    strike = _num_or_none(row.get("strike"))
    posted = _posted_et(row.get("posted_et") or "")
    if not ticker or opt not in ("C", "P") or strike is None or posted is None:
        return None
    url = (row.get("url") or "").strip()
    handle = (row.get("handle") or "").strip().lstrip("@")
    post_id = _status_id_from_url(url)
    flags = [f for f in (row.get("flags") or "").split(";") if f]
    exp = _expiry_or_none(row.get("expiry"))
    label = (row.get("expiry_label") or "").strip()
    # ODTE / 0DTE / old wkly? with no real dated expiry → poster's session day (today when logged)
    lab_u = label.upper().replace(" ", "")
    if (not exp) or lab_u.startswith("WKLY?") or lab_u in ("0DTE?", "ODTE?", "0DTE", "ODTE") or "ODTE" in lab_u or "0DTE" in lab_u:
        if not exp:
            exp = posted.date()
        if lab_u.startswith("WKLY?") or not label:
            label = "0DTE?"
        elif lab_u in ("ODTE", "0DTE") or re.fullmatch(r"[0O]DTE", lab_u):
            label = "0DTE"
    return OptionCall(ticker, opt, strike, exp, label, _num_or_none(row.get("entry")),
                      flags, handle, handle, post_id, posted, row.get("text") or "")


def _flag_from_csv(row: dict) -> FlaggedNote | None:
    if not row:
        return None
    reason = (row.get("reason") or "").strip()
    posted = _posted_et(row.get("posted_et") or "")
    if not reason or posted is None:
        return None
    url = (row.get("url") or "").strip()
    handle = (row.get("handle") or "").strip().lstrip("@")
    return FlaggedNote(reason, row.get("detail") or "", handle, handle, _status_id_from_url(url),
                       posted, row.get("text") or "")


# ----------------------------------------------------------------- optional X client (legacy poll)
class XClient:
    def __init__(self, token_file: str | None = None):
        import requests
        self.token_file = Path(token_file or os.environ.get("X_TOKEN_FILE") or HERE / "x_token.json")
        self.tok = {}
        if os.environ.get("X_USER_ACCESS_TOKEN"):
            self.tok = {"access_token": os.environ["X_USER_ACCESS_TOKEN"]}
        elif self.token_file.exists():
            self.tok = json.loads(self.token_file.read_text())
        else:
            sys.exit("No X token. Use --plugin for extension-only mode, or run auth / set X_USER_ACCESS_TOKEN.")
        self.s = requests.Session()

    def _refresh(self) -> bool:
        import requests
        cid = os.environ.get("X_CLIENT_ID")
        if not (cid and self.tok.get("refresh_token")):
            return False
        data = {"grant_type": "refresh_token", "refresh_token": self.tok["refresh_token"], "client_id": cid}
        auth = (cid, os.environ["X_CLIENT_SECRET"]) if os.environ.get("X_CLIENT_SECRET") else None
        r = requests.post(f"{API}/oauth2/token", data=data, auth=auth, timeout=20)
        if r.status_code != 200:
            return False
        self.tok.update(r.json())
        self.token_file.write_text(json.dumps(self.tok))
        try:
            os.chmod(self.token_file, 0o600)
        except OSError:
            pass
        return True

    def get(self, path, params=None):
        for attempt in range(3):
            r = self.s.get(f"{API}{path}", params=params, timeout=20,
                           headers={"Authorization": f"Bearer {self.tok['access_token']}"})
            if r.status_code == 401 and attempt == 0 and self._refresh():
                continue
            if r.status_code == 429:
                reset = int(r.headers.get("x-rate-limit-reset", time.time() + 60))
                time.sleep(max(5, min(reset - time.time(), 900)))
                continue
            if r.status_code >= 500:
                time.sleep(5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def me(self):
        return self.get("/users/me", {"user.fields": "username"})["data"]

    def timeline(self, uid, since_id=None, start_time=None):
        params = {"max_results": 100, "tweet.fields": "created_at,author_id,public_metrics,note_tweet",
                  "expansions": "author_id", "user.fields": "created_at,public_metrics,verified,username"}
        if since_id:
            params["since_id"] = since_id
        elif start_time:
            params["start_time"] = start_time
        posts, users, newest = [], {}, None
        token = None
        for _ in range(10):
            if token:
                params["pagination_token"] = token
            js = self.get(f"/users/{uid}/timelines/reverse_chronological", params)
            posts += js.get("data", [])
            for u in js.get("includes", {}).get("users", []):
                users[u["id"]] = u
            meta = js.get("meta", {})
            newest = newest or meta.get("newest_id")
            token = meta.get("next_token")
            if not token:
                break
        return posts, users, newest


# ----------------------------------------------------------------- tracker
class Tracker:
    def __init__(self, md: MarketData, log_day=None, session_start: datetime | None = None, fresh=False,
                 quote_ttl: float | None = None):
        self.md = md
        self.quote_ttl = md.ttl if quote_ttl is None else quote_ttl
        self.session_start = session_start  # ET; posts before this are ignored
        self.groups: "OrderedDict[tuple, list[OptionCall]]" = OrderedDict()
        self._quotes: dict[tuple, dict] = {}
        self._peaks: dict[tuple, float] = {}   # contract key -> high-water option mark
        self._marks: dict[tuple, float] = {}   # contract key -> last seen mark (for arrows)
        # OptionCall.key -> distinct handles across every callout-minute row of that contract.
        # Rows stay split by minute for display; consensus counts the whole contract.
        self._contract_handles: dict[tuple, list[str]] = {}
        self.quotes_fetched = 0
        self.quotes_cached = 0
        self.users: dict = {}
        self.rows = []
        self.flagged = []
        self._flagged_keys = set()
        self._seen_post_ids: set[str] = set()
        self.stats = {"posts": 0, "calls": 0, "ingested": 0, "duplicates": 0, "stale_skipped": 0, "backdated_swings": 0}
        day = (log_day or datetime.now(ET).date()).isoformat()
        LOG_DIR.mkdir(exist_ok=True)
        self.log_day = date.fromisoformat(day)
        self.calls_csv = LOG_DIR / f"calls_{day}.csv"
        self.scores_csv = LOG_DIR / f"scores_{day}.csv"
        self.flagged_csv = LOG_DIR / f"flagged_{day}.csv"
        self.dropped_csv = LOG_DIR / f"dropped_{day}.csv"   # posts the parser kept out, with the reason
        self._dropped_ids: set[str] = self._logged_drops()
        # Durable multi-day contracts — survive overnight until expiry (not cleared by --fresh).
        self.open_swings_csv = LOG_DIR / "open_swings.csv"
        self.open_swings_peaks_csv = LOG_DIR / "open_swings_peaks.csv"
        self.load_note = ""
        self._lock = threading.Lock()
        self.agent: TradeAgent | None = None   # Take / Watch / Skip advice; set by run_plugin
        if fresh:
            self.reset(clear_logs=True)
            # Still restore open swings after a fresh day so multi-day rows carry forward.
            try:
                n_sw = self._load_open_swings()
                self._load_swing_peaks()
                if n_sw:
                    self.load_note = f"fresh day + {n_sw} open swing calls from {self.open_swings_csv.name}"
            except OSError as e:
                self.load_note = f"could not read open swings: {e}"
        else:
            self._load_logs()

    def reset(self, clear_logs=True):
        """Drop in-memory state (and optionally today's CSV) so the session starts clean."""
        with self._lock:
            self.groups.clear()
            self._quotes.clear()
            self._peaks.clear()
            self._marks.clear()
            self._contract_handles.clear()
            self.users.clear()
            self.rows = []
            self.quotes_fetched = 0
            self.quotes_cached = 0
            self.flagged = []
            self._flagged_keys.clear()
            self._seen_post_ids.clear()
            self.stats = {"posts": 0, "calls": 0, "ingested": 0, "duplicates": 0, "stale_skipped": 0, "backdated_swings": 0}
        if clear_logs:
            for f in (self.calls_csv, self.scores_csv, self.flagged_csv, self.dropped_csv):
                if f.exists():
                    f.unlink()
            self._dropped_ids.clear()
            self.load_note = ""

    def _load_logs(self):
        """Rebuild today's table from the CSV logs so a restart is not a fresh sync."""
        try:
            # Flagged first, so calls re-flagged on reload are de-duplicated, not re-logged.
            n_flags = self._load_flagged()
            n_calls = self._load_calls()
            n_swings = self._load_open_swings()
            self._load_peaks()
            self._load_swing_peaks()
            self._persist_open_swings()  # drop expired from the durable file
        except OSError as e:
            self.load_note = f"could not read logs: {e}"
            return
        bits = []
        if n_calls:
            bits.append(f"{n_calls} calls from {self.calls_csv.name}")
        if n_swings:
            bits.append(f"{n_swings} open swings")
        if n_flags:
            bits.append(f"{n_flags} flagged")
        if bits:
            self.load_note = "loaded " + ", ".join(bits)

    def _remember_loaded_post(self, post_id: str):
        if not post_id or post_id in self._seen_post_ids:
            return
        self._seen_post_ids.add(post_id)
        self.stats["posts"] += 1

    def _ingest_call_rows(self, path: Path, *, swings_only: bool, today: date) -> int:
        """Load OptionCall rows from a calls-shaped CSV into self.groups."""
        if not path.exists():
            return 0
        n = 0
        seen = {(c.post_id, c.key, c.handle, c.entry)
                for calls in self.groups.values() for c in calls}
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                text = (row.get("text") or "").strip()
                posted = _posted_et(row.get("posted_et") or "")
                handle = (row.get("handle") or "").strip().lstrip("@")
                post_id = _status_id_from_url((row.get("url") or "").strip())
                loaded = []
                if text and posted is not None:
                    if _is_prior_gain(text):
                        continue
                    parsed, notes = analyze_post(text, posted, handle, handle, post_id)
                    loaded = parsed
                    if not parsed and notes:
                        # Logged as a call under older rules, now flagged (e.g. flow) —
                        # move it to Flagged instead of restoring the stale CSV values.
                        for note in notes:
                            self._add_flag(note)
                        continue
                if not loaded:
                    c = _call_from_csv(row)
                    if c is None:
                        continue
                    if _is_prior_gain(c.text or ""):
                        continue
                    loaded = [c]
                for c in loaded:
                    if swings_only and not _swing_still_open(c, today):
                        continue
                    sig = (c.post_id, c.key, c.handle, c.entry)
                    if sig in seen:
                        continue
                    seen.add(sig)
                    key = _resolve_row_key(self.groups, c)
                    self.groups.setdefault(key, []).append(c)
                    self.stats["calls"] += 1
                    self._remember_loaded_post(c.post_id)
                    n += 1
        return n

    def _load_calls(self) -> int:
        return self._ingest_call_rows(self.calls_csv, swings_only=False, today=self.log_day)

    def _load_open_swings(self) -> int:
        return self._ingest_call_rows(self.open_swings_csv, swings_only=True, today=self.log_day)

    def _call_csv_row(self, c: OptionCall) -> list:
        return [c.posted_at.strftime("%Y-%m-%d %H:%M:%S"), c.handle, c.ticker, c.opt_type, c.strike,
                c.expiry or "", c.expiry_label, "" if c.entry is None else c.entry, ";".join(c.flags),
                c.url, c.text.replace("\n", " ")]

    def _persist_open_swings(self):
        """Rewrite durable swing store: keep contracts until expiry day, drop afterward."""
        today = self.log_day
        header = ["posted_et", "handle", "ticker", "type", "strike", "expiry", "expiry_label", "entry",
                  "flags", "url", "text"]
        peak_header = ["ticker", "type", "strike", "expiry", "callout_et", "opt_peak", "opt_mark"]
        rows: list[list] = []
        peaks: list[list] = []
        with self._lock:
            items = list(self.groups.items())
            peaks_map = dict(self._peaks)
            marks_map = dict(self._marks)
        for key, calls in items:
            keep = [c for c in calls if _swing_still_open(c, today)]
            if not keep:
                continue
            for c in keep:
                rows.append(self._call_csv_row(c))
            peak = peaks_map.get(key)
            mark = marks_map.get(key)
            first = min(keep, key=lambda c: c.posted_at or datetime.max.replace(tzinfo=ET))
            peaks.append([first.ticker, first.opt_type, first.strike,
                          first.expiry.isoformat() if first.expiry else "",
                          _callout_minute(first),
                          "" if peak is None else peak,
                          "" if mark is None else mark])
        with self.open_swings_csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        with self.open_swings_peaks_csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(peak_header)
            w.writerows(peaks)

    def _match_group_key(self, ticker: str, strike: float, typ: str, callout: str = "",
                         exp: str = "") -> tuple | None:
        """Find the in-memory group key for a logged peak (prefer callout minute)."""
        for k in self.groups:
            if k[0] != ticker or k[1] != strike or k[2] != typ:
                continue
            if callout and len(k) > 4 and k[4] == callout:
                return k
            if not callout and exp and k[3] == exp:
                return k
        if callout:
            for k in self.groups:
                if k[0] == ticker and k[1] == strike and k[2] == typ and len(k) > 4 and k[4] == callout:
                    return k
        for k in self.groups:
            if k[0] == ticker and k[1] == strike and k[2] == typ:
                return k
        return None

    def _load_swing_peaks(self):
        """Restore high-water marks for carried swing contracts."""
        if not self.open_swings_peaks_csv.exists():
            return
        with self.open_swings_peaks_csv.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                raw = (row.get("opt_peak") or "").strip()
                if not raw:
                    continue
                try:
                    peak = float(raw)
                except ValueError:
                    continue
                ticker = (row.get("ticker") or "").upper()
                typ = (row.get("type") or "").upper()[:1]
                try:
                    strike = float(row.get("strike") or "")
                except ValueError:
                    continue
                callout = (row.get("callout_et") or "").strip()
                exp = (row.get("expiry") or "").strip()
                key = self._match_group_key(ticker, strike, typ, callout, exp)
                if key is None:
                    continue
                prev = self._peaks.get(key)
                if prev is None or peak > prev:
                    self._peaks[key] = peak
                mark_raw = (row.get("opt_mark") or "").strip()
                if mark_raw:
                    try:
                        self._marks[key] = float(mark_raw)
                    except ValueError:
                        pass

    def _prune_expired_swings(self, today: date):
        """Drop carried contracts whose expiry day has passed."""
        with self._lock:
            drop = [key for key, calls in self.groups.items()
                    if calls and _was_swing(calls[0]) and calls[0].expiry and calls[0].expiry < today]
            for key in drop:
                del self.groups[key]
                self._quotes.pop(key, None)
                self._peaks.pop(key, None)
                self._marks.pop(key, None)

    def _load_flagged(self) -> int:
        if not self.flagged_csv.exists():
            return 0
        n = 0
        with self.flagged_csv.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                note = _flag_from_csv(row)
                if note is None:
                    continue
                key = (note.post_id, note.reason)
                if key in self._flagged_keys:
                    continue
                self._flagged_keys.add(key)
                self.flagged.append(note)
                self._remember_loaded_post(note.post_id)
                n += 1
        return n

    def ingest(self, posts, users):
        with self._lock:
            self.users.update(users)
            for p in sorted(posts, key=lambda p: p.get("created_at") or ""):
                pid = str(p.get("id") or "")
                if pid and pid in self._seen_post_ids:
                    self.stats["duplicates"] += 1
                    continue
                u = users.get(p.get("author_id"), {})
                raw_t = p.get("created_at") or datetime.now(timezone.utc).isoformat()
                try:
                    dt = datetime.fromisoformat(str(raw_t).replace("Z", "+00:00")).astimezone(ET)
                except ValueError:
                    dt = datetime.now(ET)
                if pid:
                    self._seen_post_ids.add(pid)  # also stops stale posts being reprocessed forever
                handle = u.get("username", p.get("author_id", ""))
                calls, notes = analyze_post(_post_text(p), dt, handle, p.get("author_id", ""), p.get("id", ""))
                if self.session_start and dt < self.session_start:
                    # Posted before this session (Chrome backlog, older days). Keep only swing
                    # contracts that have not expired yet; drop 0DTE calls and flagged notes.
                    calls = [c for c in calls if _swing_still_open(c, self.log_day)]
                    if not calls:
                        self.stats["stale_skipped"] += 1
                        self._log_drop(p, dt, handle, "posted before today's session")
                        continue
                    self.stats["backdated_swings"] += len(calls)
                    notes = []
                self.stats["posts"] += 1
                if not calls and not notes:
                    self._log_drop(p, dt, handle, drop_reason(_post_text(p)))
                for note in notes:
                    self._add_flag(note)
                for c in calls:
                    key = _resolve_row_key(self.groups, c)
                    self.groups.setdefault(key, []).append(c)
                    self.stats["calls"] += 1
                    self._log_call(c)

    def ingest_plugin_batch(self, records: list) -> dict:
        posts, users = [], {}
        rejected = 0
        for rec in records:
            norm = normalize_plugin_record(rec)
            if not norm:
                rejected += 1
                continue
            posts.append(norm["post"])
            users[norm["user"]["id"]] = norm["user"]
        before_dup = self.stats["duplicates"]
        before_posts = self.stats["posts"]
        before_stale = self.stats["stale_skipped"]
        self.ingest(posts, users)
        accepted = self.stats["posts"] - before_posts
        dups = self.stats["duplicates"] - before_dup
        stale = self.stats["stale_skipped"] - before_stale
        self.stats["ingested"] += accepted
        return {"accepted": accepted, "duplicates": dups, "rejected": rejected, "stale_skipped": stale}

    def _add_flag(self, note):
        key = (note.post_id, note.reason)
        if key in self._flagged_keys:
            return
        self._flagged_keys.add(key)
        self.flagged.append(note)
        self._log_flag(note)

    def _append_csv(self, path: Path, header: list, row: list):
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(header)
            w.writerow(row)

    def _log_call(self, c: OptionCall):
        row = self._call_csv_row(c)
        header = ["posted_et", "handle", "ticker", "type", "strike", "expiry", "expiry_label", "entry",
                  "flags", "url", "text"]
        self._append_csv(self.calls_csv, header, row)
        # Append to durable swing store (full rewrite+prune happens on research).
        if _swing_still_open(c, self.log_day):
            self._append_csv(self.open_swings_csv, header, row)

    def _log_flag(self, note):
        posted = note.posted_at.strftime("%Y-%m-%d %H:%M:%S") if note.posted_at else ""
        self._append_csv(self.flagged_csv,
                         ["posted_et", "handle", "reason", "detail", "url", "text"],
                         [posted, note.handle, note.reason, (note.detail or "").replace("\n", " "),
                          note.url, (note.text or "").replace("\n", " ")])

    def _logged_drops(self) -> set:
        """Ids already in today's dropped log, so a restart does not list them twice."""
        try:
            with self.dropped_csv.open(newline="", encoding="utf-8") as f:
                return {(r.get("url") or "").rsplit("/", 1)[-1] for r in csv.DictReader(f)}
        except (OSError, csv.Error):
            return set()

    def _log_drop(self, p: dict, dt: datetime, handle: str, reason: str):
        """Diagnostic only: a locked file (open in Excel) must never stop real calls coming in."""
        pid = str(p.get("id") or "")
        if pid in self._dropped_ids:
            return
        self._dropped_ids.add(pid)
        try:
            self._append_csv(self.dropped_csv, ["received_et", "posted_et", "handle", "reason", "url", "text"],
                             [datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S"), dt.strftime("%Y-%m-%d %H:%M:%S"), handle,
                              reason, f"https://x.com/{handle or 'i'}/status/{pid}", _post_text(p).replace("\n", " ")])
        except OSError:
            pass

    def _contract_inputs(self, calls, asof: datetime):
        # Earliest post owns Entry / score baseline; later posts still show in Poster(s).
        first = min(calls, key=lambda c: c.posted_at or datetime.max.replace(tzinfo=ET))
        handles = list(OrderedDict.fromkeys(c.handle for c in calls))
        entries = [c.entry for c in calls if c.entry is not None]
        entry = first.entry if first.entry is not None else (entries[0] if entries else None)
        creds = [x for x in (poster_cred(self.users.get(c.author_id), asof) for c in calls) if x is not None]
        cred = max(creds) if creds else None
        base_flags = tuple(sorted({f for c in calls for f in c.flags} - ({"no-entry"} if entry else set())))
        agree = len(self._contract_handles.get(first.key) or handles)
        sig = (tuple(handles), entry, base_flags, cred, first.expiry == asof.date(), agree)
        return first, handles, entry, cred, base_flags, sig

    def _index_contract_handles(self, items):
        """Distinct posters per contract (ticker/strike/side/expiry), ignoring callout minute."""
        by: dict[tuple, dict[str, None]] = {}
        for _key, calls in items:
            for c in calls:
                by.setdefault(c.key, {})[c.handle.lower()] = None
        self._contract_handles = {k: list(v) for k, v in by.items()}

    @staticmethod
    def _opt_mark(q) -> float | None:
        if q is None:
            return None
        if q.mid is not None:
            return float(q.mid)
        if q.last is not None:
            return float(q.last)
        return None

    def _note_mark(self, key: tuple, q, entry: float | None) -> tuple[float | None, float | None, str | None]:
        """Track high-water peak. Green up at/near peak; red down once the mark falls off the high."""
        mark = self._opt_mark(q)
        if mark is None:
            return None, self._peaks.get(key), None
        peak = self._peaks.get(key)
        if peak is None or mark > peak:
            peak = mark
            self._peaks[key] = peak
        self._marks[key] = mark
        # At the captured peak → ▲; anything under the peak → ▼
        move = "up" if mark >= peak - 1e-9 else "down"
        return mark, peak, move

    def _score_row(self, calls, asof: datetime, u, q, with_quotes: bool):
        first, handles, entry, cred, base_flags, sig = self._contract_inputs(calls, asof)
        posters = sig[-1]  # distinct posters on the whole contract, not just this row
        # Before 9:30 ET (and on weekends) quotes are the last session's close, not live.
        prior = prior_session(asof) if with_quotes else None
        sc = score_contract(first.opt_type, first.strike, entry, u, q, posters, cred, first.expiry == asof.date(),
                            prior=prior)
        if with_quotes and self.md.source == "robinhood" and q is None and first.expiry and first.expiry >= asof.date():
            note = self.md.option_error(first.ticker, first.expiry, first.opt_type, first.strike)
            if note:
                sc.reasons.append(note)
        flags = list(base_flags)
        if prior is not None:
            flags.append("prior-close")
        if u and abs(first.strike - u.price) / u.price > 0.5:
            flags.append("strike-far")
            sc.total = min(sc.total, 10)
        if "expired" in flags:
            sc.total = 0
        mark = peak = None
        move = None
        rkey = _row_key(first)
        if with_quotes and prior is not None:
            # Show the prior close, but it is not a new print: no peak update, no up/down arrow.
            mark, peak = self._opt_mark(q), self._peaks.get(rkey)
        elif with_quotes:
            mark, peak, move = self._note_mark(rkey, q, entry)
        elif rkey in self._peaks:
            peak = self._peaks[rkey]
            mark = self._marks.get(rkey)
        row = dict(first=first, calls=calls, handles=handles, entry=entry, u=u, q=q, score=sc,
                   flags=flags, posters=posters, mark=mark, peak=peak, move=move)
        return row, sig

    def _fetch_quotes(self, first, asof: datetime, und_now: dict):
        ticker = first.ticker
        if ticker not in und_now:
            und_now[ticker] = self.md.underlying(ticker, asof, first.expiry, first.strike)
        q = None if (first.expiry and first.expiry < asof.date()) else \
            self.md.option(first.ticker, first.expiry, first.opt_type, first.strike, asof)
        return und_now[ticker], q

    def _load_peaks(self):
        """Restore today's peak marks from scores CSV so a restart keeps the high-water print."""
        if not self.scores_csv.exists():
            return
        with self.scores_csv.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                raw = (row.get("opt_peak") or "").strip()
                if not raw:
                    continue
                try:
                    peak = float(raw)
                except ValueError:
                    continue
                ticker = (row.get("ticker") or "").upper()
                typ = (row.get("type") or "").upper()[:1]
                try:
                    strike = float(row.get("strike") or "")
                except ValueError:
                    continue
                callout = (row.get("callout_et") or "").strip()
                exp_label = (row.get("expiry") or "").strip()
                key = self._match_group_key(ticker, strike, typ, callout, exp_label)
                if key is None:
                    key = (ticker, strike, typ, exp_label, callout)
                prev = self._peaks.get(key)
                if prev is None or peak > prev:
                    self._peaks[key] = peak
                mark_raw = (row.get("opt_mid") or row.get("opt_last") or "").strip()
                if mark_raw:
                    try:
                        self._marks[key] = float(mark_raw)
                    except ValueError:
                        pass

    def _set_rows(self, by_key: dict, items):
        rows = [by_key[k] for k, _ in items if k in by_key]
        rows.sort(key=lambda r: (-r["score"].total, r["first"].posted_at or datetime.min.replace(tzinfo=ET)))
        if self.agent is not None:
            # Mid-refresh publishes keep the last decision until the agent runs on the new quotes.
            for r in rows:
                r["decision"] = self.agent.latest.get(_row_key(r["first"]))
        self.rows = rows

    def _decide(self, asof: datetime, live: bool):
        """Take / Watch / Skip for every row: contract numbers first, TraderGrader rank second.
        Advice only; nothing here places or touches an order."""
        if self.agent is None:
            return
        self.agent.decide_rows(
            self.rows,
            facts_fn=lambda r: facts_from_row(r, asof, _grade_marks(r["handles"])[:2]),
            key_fn=lambda r: _row_key(r["first"]),
            asof=asof, log=live)

    def research(self, asof: datetime, with_quotes: bool = True, on_progress=None):
        """Score one row per contract. A quote younger than quote_ttl is reused."""
        self.quotes_fetched = 0
        self.quotes_cached = 0
        self._prune_expired_swings(asof.date())
        with self._lock:
            items = list(self.groups.items())
        self._index_contract_handles(items)
        by_key: dict = {}
        fetch_keys = []
        now_ts = time.time()
        prior = prior_session(asof)
        for key, calls in items:
            _first, _handles, _entry, _cred, _flags, sig = self._contract_inputs(calls, asof)
            hit = self._quotes.get(key)
            # A quote taken before the open is never reused after it (and vice versa).
            fresh = bool(with_quotes and hit and now_ts - hit["at"] < self.quote_ttl
                         and hit.get("prior") == prior)
            if fresh:
                self.quotes_cached += 1
                if hit.get("sig") == sig and hit.get("row"):
                    row = dict(hit["row"], calls=calls)
                    row["peak"] = self._peaks.get(key, row.get("peak"))
                    row["mark"] = self._marks.get(key, row.get("mark"))
                    by_key[key] = row
                    continue
                row, sig = self._score_row(calls, asof, hit["u"], hit["q"], True)
                self._quotes[key] = dict(hit, sig=sig, row=row, prior=prior)
                by_key[key] = row
                continue
            if not with_quotes:
                row, _sig = self._score_row(calls, asof, None, None, False)
                by_key[key] = row
                continue
            fetch_keys.append(key)
            if hit and hit.get("row"):
                row = dict(hit["row"], calls=calls)
                row["peak"] = self._peaks.get(key, row.get("peak"))
                row["mark"] = self._marks.get(key, row.get("mark"))
                by_key[key] = row
        calls_by = dict(items)
        for key in fetch_keys:
            if key not in by_key:
                row, _sig = self._score_row(calls_by[key], asof, None, None, False)
                by_key[key] = row
        self._set_rows(by_key, items)
        if on_progress and fetch_keys:
            on_progress()
        und_now: dict = {}
        if fetch_keys and hasattr(self.md, "prefetch"):
            self.md.prefetch([calls_by[k][0].ticker for k in fetch_keys], asof)
        for key in fetch_keys:
            calls = calls_by[key]
            u, q = self._fetch_quotes(calls[0], asof, und_now)
            row, sig = self._score_row(calls, asof, u, q, True)
            self._quotes[key] = {"at": time.time(), "u": u, "q": q, "sig": sig, "row": row, "prior": prior}
            by_key[key] = row
            self.quotes_fetched += 1
            self._set_rows(by_key, items)
            if on_progress:
                on_progress()
        live = {k for k, _ in items}
        for key in list(self._quotes):
            if key not in live:
                del self._quotes[key]
        self._decide(asof, live=with_quotes)
        if with_quotes:
            self._write_scores(asof)
            self._persist_open_swings()
        return self.rows

    def _write_scores(self, asof):
        with self.scores_csv.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["asof_et", "ticker", "type", "strike", "expiry", "callout_et", "entry", "opt_last", "opt_mid",
                        "opt_peak", "underlying", "dist_pct", "posters", "confidence", "reasons", "flags", "handles",
                        "first_url", "agent", "agent_reason"])
            for r in self.rows:
                c, u, q = r["first"], r["u"], r["q"]
                w.writerow([asof.strftime("%Y-%m-%d %H:%M"), c.ticker, c.opt_type, c.strike, c.expiry_label,
                            _callout_minute(c), r["entry"],
                            q.last if q else "", q.mid if q else "",
                            "" if r.get("peak") is None else r["peak"],
                            f"{u.price:.2f}" if u else "",
                            f"{(c.strike-u.price)/u.price*100:.2f}" if u else "", r.get("posters", len(r["handles"])), r["score"].total,
                            "; ".join(r["score"].reasons), ";".join(r["flags"]), " ".join(r["handles"]), c.url,
                            r["decision"].action if r.get("decision") else "",
                            r["decision"].reason if r.get("decision") else ""])


# ----------------------------------------------------------------- rendering
def fmt(x, nd=2):
    return "-" if x is None else f"{x:.{nd}f}"


GREY_TAGS = {"expired", "flow", "no-entry", "exp-assumed", "side-assumed", "cents?", "short?", "strike-far"}
FLAG_LABEL = {"prior-gain": "previous gain", "no-strike": "no real strike", "no-side": "no call/put",
              "conditional": "depends on price", "potential": "potential setup",
              "flow": "options flow"}


def _post_text(p: dict) -> str:
    note = p.get("note_tweet") or {}
    if isinstance(note, dict) and note.get("text"):
        return note["text"]
    return p.get("text") or ""


def conf_style(v):
    return "bold bright_green" if v >= 75 else "yellow" if v >= 50 else "dim red"


# TraderGrader list lives in tradergrader.json so a new chart can be added
# without editing code. Reloaded when the file changes; a bad edit keeps the last good list.
TG_FILE = HERE / "tradergrader.json"
_TG: dict[str, tuple[int, str]] = {}
_TG_MTIME: float | None = None
RICH_BAND = {"green": "bold bright_green", "orange": "bold orange1", "yellow": "bold yellow"}
AGENT_STYLE = {"TAKE": "bold bright_green", "WATCH": "bold yellow", "SKIP": "dim red"}


def _reload_grades() -> None:
    global _TG, _TG_MTIME
    try:
        mtime = TG_FILE.stat().st_mtime
    except OSError:
        return
    if _TG_MTIME == mtime:
        return
    try:
        data = json.loads(TG_FILE.read_text(encoding="utf-8"))
        bands = data.get("bands") if isinstance(data, dict) else None
        if not isinstance(bands, dict):
            raise ValueError("bands must be an object")
        table: dict[str, tuple[int, str]] = {}
        rank = 1
        for band in ("green", "orange", "yellow"):
            names = bands.get(band) or []
            if not isinstance(names, list):
                continue
            for name in names:
                key = str(name).lstrip("@").strip().lower()
                if not key or key in table:
                    continue
                table[key] = (rank, band)
                rank += 1
        aliases = data.get("aliases") if isinstance(data, dict) else None
        if isinstance(aliases, dict):
            for alias, target in aliases.items():
                a = str(alias).lstrip("@").strip().lower()
                t = str(target).lstrip("@").strip().lower()
                if a and t in table and a not in table:
                    table[a] = table[t]
    except (OSError, json.JSONDecodeError, UnicodeError, ValueError) as e:
        print(f"tradergrader.json not loaded ({e}); keeping the previous list", file=sys.stderr)
        _TG_MTIME = mtime
        return
    _TG = table
    _TG_MTIME = mtime


def trader_grade(handle: str) -> tuple[int, str] | None:
    """Rank and color band for a TraderGrader handle, or None if they are not on the list."""
    _reload_grades()
    return _TG.get((handle or "").lstrip("@").lower())


def _grade_marks(handles: list[str]) -> tuple[int | None, str | None, list[dict]]:
    marks = []
    best: tuple[int, str] | None = None
    for h in handles:
        g = trader_grade(h)
        marks.append(dict(handle=h, rank=g[0] if g else None, band=g[1] if g else None))
        if g and (best is None or g[0] < best[0]):
            best = g
    return (best[0], best[1], marks) if best else (None, None, marks)


def _avatar_by_handle(users: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for u in (users or {}).values():
        if not isinstance(u, dict):
            continue
        h = _strip_at(u.get("username") or "").lower()
        av = (u.get("profile_image_url") or u.get("avatar") or "").strip()
        if h and av:
            out[h] = av
    return out


def row_view(r, avatars: dict[str, str] | None = None, today: date | None = None):
    c, u, q, sc = r["first"], r["u"], r["q"], r["score"]
    grade, band, marks = _grade_marks(r["handles"])
    latest_by: dict[str, OptionCall] = {}
    entry_by: dict[str, OptionCall] = {}
    for call in r["calls"]:
        prev = latest_by.get(call.handle)
        if prev is None or (call.posted_at and prev.posted_at and call.posted_at >= prev.posted_at):
            latest_by[call.handle] = call
        if call.entry is not None:
            prev_e = entry_by.get(call.handle)
            if prev_e is None or (call.posted_at and prev_e.posted_at and call.posted_at >= prev_e.posted_at):
                entry_by[call.handle] = call
    avatars = avatars or {}
    for m in marks:
        own = latest_by.get(m["handle"])
        with_entry = entry_by.get(m["handle"])
        m["entry"] = with_entry.entry if with_entry else (own.entry if own else None)
        m["url"] = own.url if own else ""
        m["avatar"] = avatars.get((m["handle"] or "").lstrip("@").lower(), "")
    latest = max(r["calls"], key=lambda x: x.posted_at or c.posted_at or datetime.min.replace(tzinfo=ET))
    first_posted = min(
        (x.posted_at for x in r["calls"] if x.posted_at),
        default=c.posted_at,
    )
    peak = r.get("peak")
    move = r.get("move")
    peak_pct = None
    if peak is not None and r["entry"]:
        peak_pct = round((peak - r["entry"]) / r["entry"] * 100, 1)
    day = today or datetime.now(ET).date()
    bucket = _bucket_for(c, day)
    # First callout on the list (all horizons / ticker kinds) — MM/DD HH:MM ET.
    added = first_posted.astimezone(ET).strftime("%m/%d %H:%M") if first_posted else ""
    return dict(time=latest.posted_at.strftime("%H:%M") if latest.posted_at else "",
                added=added,
                added_sort=first_posted.astimezone(ET).strftime("%Y-%m-%d %H:%M") if first_posted else "",
                ticker=c.ticker, type=c.opt_type, strike=c.strike,
                expiry=_expiry_display(c), entry=r["entry"], opt="-" if not q else f"{fmt(q.last)}/{fmt(q.mid)}",
                peak=None if peak is None else round(peak, 2),
                peak_pct=peak_pct, move=move,
                underlying=round(u.price, 2) if u else None,
                dist=round((c.strike - u.price) / u.price * 100, 2) if u else None,
                posters=r.get("posters", len(r["handles"])), conf=sc.total, handles=r["handles"], marks=marks,
                grade=grade, band=band, why=", ".join(sc.reasons),
                agent=r["decision"].view() if r.get("decision") else None,
                flags=r["flags"], url=latest.url or c.url,
                bucket=bucket,
                expiry_iso=c.expiry.isoformat() if c.expiry else "")


def flag_view(n, avatars: dict[str, str] | None = None):
    g = trader_grade(n.handle)
    av = (avatars or {}).get((n.handle or "").lstrip("@").lower(), "")
    return dict(time=n.posted_at.strftime("%H:%M") if n.posted_at else "", reason=n.reason,
                label=FLAG_LABEL.get(n.reason, n.reason), detail=n.detail, handle=n.handle,
                grade=g[0] if g else None, band=g[1] if g else None, avatar=av,
                text=n.text.replace("\n", " "), url=n.url)


def _prior_note(asof) -> str:
    """Banner for runs before the open / on weekends, when every quote is the last session's close."""
    prior = prior_session(asof)
    return f"PRE-OPEN: quotes and Conf are {prior:%a %m/%d} close, not live · " if prior else ""


def web_payload(tr, asof, status=""):
    status = _prior_note(asof) + status
    agent = getattr(tr, "agent", None)
    if agent is not None and agent.note:
        status += "  ·  " + agent.note
    avatars = _avatar_by_handle(getattr(tr, "users", {}) or {})
    today = asof.date()
    rows = [row_view(r, avatars, today) for r in tr.rows]
    # 0DTE first, then swings; within each, ticker A–Z then best conf.
    rows.sort(key=lambda r: (0 if r.get("bucket") == "0dte" else 1, r["ticker"] or "", -(r["conf"] or 0)))
    flagged = [flag_view(n, avatars) for n in tr.flagged]
    n_swing = sum(1 for r in rows if r.get("bucket") == "swing")
    summ = dict(posts=tr.stats["posts"], calls=tr.stats["calls"], contracts=len(rows),
                call_contracts=sum(r["type"] == "C" for r in rows), put_contracts=sum(r["type"] == "P" for r in rows),
                high=sum(r["conf"] >= 75 for r in rows), medium=sum(50 <= r["conf"] < 75 for r in rows),
                low=sum(r["conf"] < 50 for r in rows), multi=sum(r["posters"] >= 2 for r in rows),
                flagged=len(flagged), swing=n_swing, zerodte=len(rows) - n_swing,
                take=sum(1 for r in rows if (r.get("agent") or {}).get("action") == "TAKE"))
    return dict(asof=f"{asof:%a %b %d %H:%M}", status=status, summary=summ, rows=rows, flagged=flagged)


def build_table(tr: Tracker, asof: datetime, title_extra="", limit=40):
    n_c = sum(r["first"].opt_type == "C" for r in tr.rows)
    t = Table(title=f"{_prior_note(asof)}X OPTIONS SIGNALS v2  |  as of {asof:%a %b %d %H:%M} ET  {title_extra}",
              caption=f"{tr.stats['posts']} posts read, {tr.stats['calls']} option calls, {len(tr.rows)} contracts "
                      f"([green]{n_c} calls[/green] / [red]{len(tr.rows) - n_c} puts[/red])  |  "
                      + ("Robinhood live quotes  |  " if getattr(tr.md, "source", "") == "robinhood"
                         else "option quotes via yfinance (delayed)  |  ")
                      + "NOT financial advice",
              header_style="bold cyan", expand=False, show_lines=False)
    for col, j in [("Time ET", "left"), ("Ticker", "left"), ("C/P", "center"), ("Strike", "right"), ("Expiry", "left"),
                   ("Entry", "right"), ("Opt last/mid", "right"), ("Peak", "right"), ("Underlying", "right"), ("Dist", "right"),
                   ("#Post", "right"), ("Conf", "right"), ("TG", "right"), ("Poster(s)", "left"), ("Why / flags", "left")]:
        t.add_column(col, justify=j, no_wrap=col not in ("Why / flags",))
    for r in tr.rows[:limit]:
        v = row_view(r)
        is_call = v["type"] == "C"
        base = "green" if is_call else "red"
        cp = Text("CALL" if is_call else "PUT", style=f"bold white on {'dark_green' if is_call else 'dark_red'}")
        why = Text()
        ag = v.get("agent")
        if ag:
            why.append(ag["action"], style=AGENT_STYLE.get(ag["action"], ""))
            why.append(f" {ag['reason']} · ", style="grey70")
        why.append(v["why"])
        if v["flags"]:
            why.append(" [", style="grey50")
            for i, fl in enumerate(v["flags"]):
                why.append(("," if i else "") + fl, style="grey50" if fl in GREY_TAGS else "magenta")
            why.append("]", style="grey50")
        hs = Text()
        shown = v["marks"][:2]
        for i, p in enumerate(shown):
            if i:
                hs.append(", ", style="grey50")
            hs.append("@" + p["handle"], style=RICH_BAND.get(p["band"] or "") or None)
            if p.get("entry") is not None:
                hs.append(f" {p['entry']:g}", style="grey50")
        if len(v["marks"]) > 2:
            hs.append(f" +{len(v['marks']) - 2}", style="grey50")
        grade = Text(f"#{v['grade']}", style=RICH_BAND[v["band"]]) if v["grade"] else Text("-", style="grey50")
        opt = Text(v["opt"])
        if v.get("move") == "up":
            opt.append(" ▲", style="bold bright_green")
        elif v.get("move") == "down":
            opt.append(" ▼", style="bold bright_red")
        peak_txt = fmt(v.get("peak"))
        if v.get("peak_pct") is not None:
            peak_txt = f"{peak_txt} ({v['peak_pct']:+.0f}%)"
        t.add_row(v["time"], Text(v["ticker"], style=f"bold {base}"), cp, f"{v['strike']:g}", v["expiry"],
                  fmt(v["entry"]), opt, peak_txt, fmt(v["underlying"]),
                  "-" if v["dist"] is None else f"{v['dist']:+.2f}%",
                  str(v["posters"]), Text(str(v["conf"]), style=conf_style(v["conf"])), grade, hs, why,
                  style=f"{base}{' bold' if v['posters'] >= 2 else ''}")
    if not tr.flagged:
        return t
    f = Table(title="FLAGGED — not live calls", header_style="bold grey50", expand=False,
              caption="No real strike, two outcomes, or a trade idea that was never entered. Recaps are left out. Not scored.")
    for col, j in [("Time ET", "left"), ("Why", "left"), ("Poster", "left"), ("Note", "left")]:
        f.add_column(col, justify=j, no_wrap=col != "Note")
    for n in tr.flagged[:20]:
        v = flag_view(n)
        who = Text("@" + v["handle"], style=RICH_BAND.get(v["band"] or "", "grey50"))
        f.add_row(v["time"], v["detail"] or v["label"], who, v["text"][:140], style="grey50")
    return Group(t, f)


# ----------------------------------------------------------------- modes
def run_plugin(interval=30, start="09:00", end="16:00", ignore_hours=False, web=True, port=8081,
               secret="", md_source="robinhood", fresh=False, agent_mode="rules",
               agent_model="claude-opus-5-5", agent_effort="low"):
    import webview

    dirty = threading.Event()
    s_h, e_h = dtime.fromisoformat(start), dtime.fromisoformat(end)
    now0 = datetime.now(ET)
    # Session starts at today's --start (ET). Older Chrome backlog / smoke / prior-day
    # posts are skipped, except swing contracts that have not expired yet (kept until expiry).
    session_start = now0.replace(hour=s_h.hour, minute=s_h.minute, second=0, microsecond=0)
    tr = Tracker(MarketData(ttl=max(interval - 5, 10), source=md_source),
                 session_start=session_start, fresh=fresh, quote_ttl=interval)
    if agent_mode != "off":
        tr.agent = TradeAgent(agent_mode, LOG_DIR, tr.log_day, model=agent_model, effort=agent_effort)
        if tr.agent.judge is not None:
            # A Claude answer arrives on a worker thread; wake the loop so the table shows it.
            tr.agent.judge.on_result = dirty.set
    pending: queue.Queue = queue.Queue()

    def on_ingest(records: list) -> dict:
        result = tr.ingest_plugin_batch(records)
        if result.get("accepted"):
            dirty.set()
            pending.put(True)
        return result

    def on_clear() -> dict:
        tr.reset(clear_logs=True)
        dirty.set()
        pub(web_payload(tr, datetime.now(ET), "cleared — waiting for fresh ingest"))
        return {"ok": True, "session_start": session_start.isoformat()}

    pub = lambda *a: None
    if web:
        webview.set_ingest_handler(on_ingest, secret=secret, clear_cb=on_clear, watch_feed=True)
        webview.serve(port, interval)
        pub = webview.publish

    def rescore(now: datetime) -> str | None:
        try:
            def progress():
                pub(web_payload(tr, now, f"quoting {tr.quotes_fetched} fetched, {tr.quotes_cached} cached"))
            tr.research(now, on_progress=progress)
            return None
        except Exception as e:
            return f"research error at {now:%H:%M:%S}: {e}"

    now = datetime.now(ET)
    in_hours = ignore_hours or (now.weekday() < 5 and s_h <= now.time() <= e_h)
    session_over = (not ignore_hours) and (not in_hours) and now.time() > e_h
    # Show the restored CSV immediately, then fill quotes. A refresh during quoting
    # still has the contracts instead of an empty "fresh sync" table.
    if tr.groups or tr.flagged:
        tr.research(now, with_quotes=False)
        pub(web_payload(tr, now, f"restored · {tr.load_note or 'CSV'} · loading quotes"))
    err = rescore(now) if (tr.groups or tr.flagged) else None
    held_close = bool(session_over and not err)
    if err:
        status = err
    elif session_over:
        status = (f"market window over — kept {len(tr.rows)} contracts / {len(tr.flagged)} flagged "
                  f"from today's CSV · logs in {LOG_DIR}")
    else:
        status = (f"plugin-only · {tr.load_note or 'no CSV yet'} · "
                  f"session≥{session_start:%Y-%m-%d %H:%M} ET · "
                  f"ingest http://127.0.0.1:{port}/api/ingest")
    pub(web_payload(tr, now, status))

    con = Console()
    with Live(Text("waiting for extension posts..."), console=con, refresh_per_second=1, screen=False) as live:
        while True:
            now = datetime.now(ET)
            in_hours = ignore_hours or (now.weekday() < 5 and s_h <= now.time() <= e_h)
            session_over = (not ignore_hours) and (not in_hours) and now.time() > e_h
            if in_hours or dirty.is_set() or (session_over and not held_close):
                while not pending.empty():
                    try:
                        pending.get_nowait()
                    except queue.Empty:
                        break
                # Wake early on the next ingest; a post that arrives during research sets this again.
                dirty.clear()
                err = rescore(now)
                if err:
                    status = err
                elif session_over:
                    held_close = True
                    status = (f"market window over — kept {len(tr.rows)} contracts / {len(tr.flagged)} flagged "
                              f"from today's CSV · logs in {LOG_DIR}")
                else:
                    status = (f"plugin  session≥{session_start:%H:%M}  "
                              f"last refresh {now:%H:%M:%S} ET  "
                              f"{tr.load_note + '  ' if tr.load_note else ''}"
                              f"ingested={tr.stats['ingested']} posts={tr.stats['posts']} "
                              f"calls={tr.stats['calls']} dups={tr.stats['duplicates']} "
                              f"stale={tr.stats['stale_skipped']} backdated_swings={tr.stats['backdated_swings']}  "
                              f"quotes {tr.quotes_fetched} fetched, {tr.quotes_cached} cached  "
                              f"next in {interval}s")
            elif session_over:
                status = (f"market window over — kept {len(tr.rows)} contracts / {len(tr.flagged)} flagged "
                          f"from today's CSV · logs in {LOG_DIR}")
            else:
                status = f"waiting for {start} ET (now {now:%a %H:%M}) — ingest still accepting"
            if web:
                status += f"  |  browser: http://127.0.0.1:{port}"
            live.update(Group(build_table(tr, now, "[PLUGIN]"), Text(status, style="dim")))
            pub(web_payload(tr, now, status))
            dirty.wait(timeout=interval)


def run_live_x(token_file=None, interval=30, start="09:00", end="16:00", ignore_hours=False,
               web=True, port=8081, also_plugin=False, secret=""):
    """Optional legacy X API poll; can also accept plugin ingest on the same port."""
    import webview

    x = XClient(token_file)
    tr = Tracker(MarketData(ttl=max(interval - 5, 10), source="robinhood"), quote_ttl=interval)
    dirty = threading.Event()

    def on_ingest(records: list) -> dict:
        result = tr.ingest_plugin_batch(records)
        if result.get("accepted"):
            dirty.set()
        return result

    pub = lambda *a: None
    if web:
        if also_plugin:
            webview.set_ingest_handler(on_ingest, secret=secret)
        webview.serve(port, interval)
        pub = webview.publish
    me = x.me()
    s_h, e_h = dtime.fromisoformat(start), dtime.fromisoformat(end)
    since_id = None
    con = Console()
    status = "starting"
    held_close = False
    close_note = "market window over — table kept; logs in " + str(LOG_DIR)
    with Live(Text("loading..."), console=con, refresh_per_second=1, screen=False) as live:
        while True:
            now = datetime.now(ET)
            in_hours = ignore_hours or (now.weekday() < 5 and s_h <= now.time() <= e_h)
            session_over = (not ignore_hours) and (not in_hours) and now.time() > e_h
            if session_over:
                if not held_close:
                    try:
                        if tr.groups or tr.flagged:
                            tr.research(now, with_quotes=False)
                            pub(web_payload(tr, now, f"restored · {tr.load_note or 'CSV'} · loading quotes"))
                            tr.research(now)
                        close_note = "market window over — table kept; logs in " + str(LOG_DIR)
                    except Exception as e:
                        close_note = f"research error at {now:%H:%M:%S}: {e}"
                    held_close = True
                status = close_note
                if web:
                    status += f"  |  browser: http://127.0.0.1:{port}"
                live.update(Group(build_table(tr, now, ""), Text(status, style="dim")))
                pub(web_payload(tr, now, status))
                time.sleep(interval)
                continue
            if in_hours:
                try:
                    st = None
                    if since_id is None:
                        st = now.replace(hour=s_h.hour, minute=s_h.minute, second=0, microsecond=0) \
                            .astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%SZ")
                    posts, users, newest = x.timeline(me["id"], since_id=since_id, start_time=st)
                    since_id = newest or since_id
                    tr.ingest(posts, users)
                    tr.research(now, on_progress=lambda: pub(web_payload(
                        tr, now, f"quoting {tr.quotes_fetched} fetched, {tr.quotes_cached} cached")))
                    status = f"@{me['username']}  last poll {now:%H:%M:%S} ET: +{len(posts)} posts  next in {interval}s"
                except Exception as e:
                    status = f"poll error at {now:%H:%M:%S}: {e}"
            else:
                status = f"waiting for {start} ET (now {now:%a %H:%M})"
            if web:
                status += f"  |  browser: http://127.0.0.1:{port}"
            live.update(Group(build_table(tr, now, ""), Text(status, style="dim")))
            pub(web_payload(tr, now, status))
            time.sleep(interval)


def main():
    try:   # optional: load ANTHROPIC_API_KEY etc. from a gitignored .env; real env vars win
        from dotenv import load_dotenv
        load_dotenv(HERE / ".env", override=False)
    except ImportError:
        pass
    ap = argparse.ArgumentParser(description="xtracker-v2: Chrome-plugin (or optional X API) options tracker.")
    ap.add_argument("--plugin", "--no-x-api", dest="plugin", action="store_true",
                    help="plugin-only mode: no X API token; accept posts via /api/ingest")
    ap.add_argument("--with-x-api", action="store_true",
                    help="also poll X API (requires token); can combine with plugin ingest on the same port")
    ap.add_argument("--interval", type=int, default=30, help="table refresh seconds (default 30)")
    ap.add_argument("--web", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--port", type=int, default=8081, help="local UI + ingest port (default 8081; old app uses 8080)")
    ap.add_argument("--start", default="09:00")
    ap.add_argument("--end", default="16:00")
    ap.add_argument("--now", action="store_true", help="ignore the 9-4 ET window (testing)")
    ap.add_argument("--token-file", help="X token JSON (only with --with-x-api)")
    ap.add_argument("--ingest-secret", default=os.environ.get("XTRACKER_INGEST_SECRET", ""),
                    help="optional shared secret; extension sends X-Ingest-Secret header")
    ap.add_argument("--quotes", choices=("robinhood", "yahoo"), default="robinhood")
    ap.add_argument("--agent", choices=("off", "rules", "claude"), default="rules",
                    help="Take/Watch/Skip advice per contract (never places orders). 'claude' also asks Claude "
                         "on rows where the contract's own numbers conflict (needs ANTHROPIC_API_KEY or ant auth login)")
    ap.add_argument("--agent-model", default="claude-opus-5-5", help="Claude model for --agent claude")
    ap.add_argument("--agent-effort", choices=("low", "medium", "high"), default="low",
                    help="Claude effort for --agent claude (default low: short judgment calls)")
    ap.add_argument("--fresh", action="store_true",
                    help="wipe today's CSV and start empty (default reloads today's calls and flagged notes)")
    a = ap.parse_args()

    if a.plugin or not a.with_x_api:
        # Default for v2 is plugin-only when --with-x-api is not set
        if a.with_x_api:
            run_live_x(a.token_file, a.interval, a.start, a.end, a.now, web=a.web, port=a.port,
                       also_plugin=True, secret=a.ingest_secret)
        else:
            run_plugin(a.interval, a.start, a.end, a.now, web=a.web, port=a.port,
                       secret=a.ingest_secret, md_source=a.quotes, fresh=a.fresh, agent_mode=a.agent,
                       agent_model=a.agent_model, agent_effort=a.agent_effort)
    else:
        run_live_x(a.token_file, a.interval, a.start, a.end, a.now, web=a.web, port=a.port,
                   also_plugin=False, secret=a.ingest_secret)


if __name__ == "__main__":
    main()
