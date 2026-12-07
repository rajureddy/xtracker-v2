#!/usr/bin/env python3
"""Score the agent's Take / Watch / Skip calls against what each contract did afterward.

Reads logs/agent_outcomes_<date>.csv (written by the tracker while it runs with --agent) and
compares the agent's groups with the plain Conf bands on the same contracts.

  python score_decisions.py                 # every day in logs/
  python score_decisions.py 2026-12-07      # one day
  python score_decisions.py --since 2026-12-01

For each contract the agent's plan is entry / stop / target on the option premium. "Plan P/L"
follows that plan: +target% if the mark reached the target first, -stop% if it hit the stop first,
otherwise the last mark vs entry. Marks are the tracker's refresh snapshots (about every 30s), so
a fast spike between snapshots can be missed. Research only, not financial advice.
"""
from __future__ import annotations

import argparse
import csv
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent / "logs"


def load(days: list[str] | None, since: str | None) -> list[dict]:
    rows = []
    for p in sorted(LOG_DIR.glob("agent_outcomes_*.csv")):
        day = p.stem.replace("agent_outcomes_", "")
        if days and day not in days:
            continue
        if since and day < since:
            continue
        with p.open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                try:
                    for k in ("entry", "stop", "target", "max_mark", "min_mark", "last_mark", "conf"):
                        r[k] = float(r[k])
                except (KeyError, ValueError):
                    continue
                if r["entry"] <= 0:
                    continue
                r["day"] = day
                rows.append(r)
    return rows


def plan_pl(r: dict) -> float:
    e = r["entry"]
    if r["result"] == "target":
        return (r["target"] - e) / e * 100
    if r["result"] == "stop":
        return (r["stop"] - e) / e * 100
    return (r["last_mark"] - e) / e * 100


def summarize(name: str, rows: list[dict]) -> list:
    n = len(rows)
    if not n:
        return [name, 0, "-", "-", "-", "-", "-"]
    hit = sum(r["result"] == "target" for r in rows) / n * 100
    stop = sum(r["result"] == "stop" for r in rows) / n * 100
    best = sum((r["max_mark"] - r["entry"]) / r["entry"] * 100 for r in rows) / n
    pl = [plan_pl(r) for r in rows]
    return [name, n, f"{hit:.0f}%", f"{stop:.0f}%", f"{best:+.0f}%", f"{sum(pl)/n:+.1f}%",
            f"{sum(p > 0 for p in pl)/n*100:.0f}%"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("days", nargs="*", help="YYYY-MM-DD days to include (default: all)")
    ap.add_argument("--since", help="only days on or after YYYY-MM-DD")
    a = ap.parse_args()
    rows = load(a.days or None, a.since)
    if not rows:
        print(f"No agent outcomes in {LOG_DIR}. Run the tracker with --agent rules (default) or --agent claude.")
        return
    days = sorted({r["day"] for r in rows})
    print(f"{len(rows)} contracts over {len(days)} day(s): {days[0]} .. {days[-1]}\n")
    groups = [
        ("Agent TAKE", [r for r in rows if r["action"] == "TAKE"]),
        ("  TAKE by Claude", [r for r in rows if r["action"] == "TAKE" and r["source"] == "claude"]),
        ("  TAKE by rules", [r for r in rows if r["action"] == "TAKE" and r["source"] != "claude"]),
        ("Agent WATCH", [r for r in rows if r["action"] == "WATCH"]),
        ("Agent SKIP", [r for r in rows if r["action"] == "SKIP"]),
        ("Conf >= 75 (baseline)", [r for r in rows if r["conf"] >= 75]),
        ("Conf 50-74", [r for r in rows if 50 <= r["conf"] < 75]),
        ("Conf < 50", [r for r in rows if r["conf"] < 50]),
        ("All contracts", rows),
    ]
    head = ["Group", "N", "Target hit", "Stop hit", "Avg best", "Plan P/L", "Win rate"]
    table = [head] + [summarize(n, g) for n, g in groups]
    widths = [max(len(str(r[i])) for r in table) for i in range(len(head))]
    for i, r in enumerate(table):
        print("  ".join(str(c).ljust(widths[j]) if j == 0 else str(c).rjust(widths[j]) for j, c in enumerate(r)))
        if i == 0:
            print("  ".join("-" * w for w in widths))
    take = [r for r in rows if r["action"] == "TAKE"]
    base = [r for r in rows if r["conf"] >= 75]
    if take and base:
        t = sum(map(plan_pl, take)) / len(take)
        b = sum(map(plan_pl, base)) / len(base)
        verdict = "beating" if t > b else "not beating"
        print(f"\nAgent TAKE averages {t:+.1f}% per plan vs {b:+.1f}% for Conf >= 75: {verdict} the plain Conf ranking.")
        if len(take) < 30:
            print(f"Only {len(take)} Takes so far; wait for at least 30 before trusting the comparison.")


if __name__ == "__main__":
    main()
