# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A local options-signal tracker. A Chrome MV3 extension scrapes X posts and POSTs them to a local Python server, which parses option calls, scores them with live quotes, and serves a watchlist at http://127.0.0.1:8081. It is a research tool and is **read-only with respect to brokerage**: it must never place, review, or cancel orders. `robinhood_mcp.py` enforces this with a `READ_TOOLS` allowlist (quote tools only). Keep it that way.

The older X-API tracker on port 8080 (`../xtracker/`) is a separate tree; this repo is v2.

## Commands

```powershell
py -m venv .venv; .\.venv\Scripts\Activate.ps1; pip install -r requirements.txt

python xtracker.py --plugin --now          # normal dev run (ignore 09:00–16:00 ET window)
python xtracker.py --plugin --now --quotes yahoo   # no Robinhood token needed (delayed)
python smoke_ingest.py                     # with tracker running: push sample posts without Chrome
python test_parser.py                      # parser regression checks
python robinhood_mcp.py                    # one-time OAuth login -> robinhood_token.json
```

- `test_research.py` is an offline (no network) check of Robinhood-mode underlying data (Robinhood only, no Yahoo: fundamentals/VWAP/index quotes, parity fallback) and the Conf trend/reach/volume parts; run it the same way.
- `node test_extension.js` checks the extension (which pages are read, blank-page reload waits, heartbeat) and `test_feed.py` the dashboard's no-posts warning; both are offline.
- There is no pytest suite, linter, or build step. `test_parser.py` is a plain script that prints `OK`/`BAD` per case and an `N/M passed` total; it does not exit non-zero on failure, so read the output. To "run one test", add or isolate a tuple in `CASES` (live calls), `NEG` (must be dropped entirely), or `FLAGGED` (must become a flagged note with a given reason). The test clock is fixed at `T = 2026-10-30 10:00 ET`, so relative expiries ("Monday", "0DTE") resolve against that date.
- Do **not** pass `--fresh` for a normal start. It wipes today's `logs/calls_*.csv` and `flagged_*.csv`. By default the app reloads them on restart.
- Load the extension from `extension/` via `chrome://extensions` → Load unpacked. It pushes to `http://127.0.0.1:8081/api/ingest`.

## Architecture

The data flow is **extension → `webview.py` `/api/ingest` → `Tracker.ingest_plugin_batch` → `parser.analyze_post` → `Tracker.research` (quotes + `research.score_contract`) → `webview.publish` → browser polls `/api/table`.**

- **`xtracker.py`** is the orchestrator: CLI (`main`), the `Tracker` class (state, grouping, CSV persistence, research), and `run_plugin`, the main loop. `run_plugin` runs the HTTP server on background threads. Ingest callbacks set a `threading.Event` (`dirty`) so the main loop wakes early instead of waiting the full `--interval`. Tracker state is guarded by `Tracker._lock`. The terminal shows a `rich` Live table, and the same data goes to the web UI via `web_payload`.
- **`parser.py`** turns post text into `(list[OptionCall], list[FlaggedNote])`. Posts end up in one of three outcomes:
  - **Live call:** a real ticker, strike, and C/P.
  - **Flagged note:** not a real strike, a strike with no C/P (never guess the side), a conditional or two-outcome setup, an idea never entered, or options flow. Flagged notes are shown but not scored.
  - **Dropped:** recaps, exits, prior-gain brag posts, and posts with no contract. Not shown, but logged with `parser.drop_reason` to `logs/dropped_<date>.csv`; check it when a post seems to be missing.

  Most parser work is regex tuning against real posts. When fixing a misparse, add the post text to `test_parser.py`.
- **`research.py`** has `MarketData`, which fetches underlying and option quotes from Robinhood MCP (lazy import of `robinhood_mcp.Client`) or yfinance, with TTL caching. It also has `score_contract`, which computes the 0–100 Conf score. Components with no data are dropped and the remaining weights are rescaled. The README "Confidence score" section documents the weights; keep it in sync when changing them.
- **`agent.py`** turns each scored row into TAKE / WATCH / SKIP with a reason and an entry/stop/target on the premium. Contract numbers first (hard rules, then Conf), TraderGrader rank second (a small score nudge, never overriding a hard rule). Rows where the contract's own signals conflict go to Claude on a background thread with `--agent claude`; otherwise rules decide. It is advice only and must never call an order tool. `Tracker._decide` runs it at the end of `research`; decisions go to `logs/decisions_<date>.csv` and outcomes to `logs/agent_outcomes_<date>.csv`, which `score_decisions.py` reads. The README "Agent" section documents the thresholds; keep it in sync. `test_agent.py` is the offline check (fake Claude client, no network).
- **`webview.py`** is a stdlib `ThreadingHTTPServer` bound to 127.0.0.1. It serves the whole UI from the inline `PAGE` HTML/JS string (there are no separate frontend files) and exposes `GET /api/table`, `POST /api/ingest`, and `POST /api/clear`. `/api/ingest` can optionally require a shared secret (`--ingest-secret` / `XTRACKER_INGEST_SECRET`).
- **`tradergrader.json`** holds handle bands (green → orange → yellow, where order within a band is the rank). It is hot-reloaded by mtime in `_reload_grades`, so no restart is needed.

### Row identity and persistence (non-obvious)

- **Row identity:** a row key is `(ticker, strike, side, expiry, callout-minute ET)` (`_row_key`). Posts on the same contract merge only if they were posted in the same minute; the same contract posted at different minutes stays as separate rows. This is newer than the README's "one row = one contract" wording.
- **Session cutoff:** `session_start` is today's `--start` time in ET. Older posts (Chrome backlog, prior days) are skipped and counted as `stale_skipped`.
- **Buckets:**
  - A **swing** is a contract with an explicit future expiry. Swings carry across days via `logs/open_swings.csv` and `open_swings_peaks.csv` until their expiry day, then are pruned.
  - Everything else is the **0DTE** bucket.
- **Daily files:** `logs/` holds `calls_<date>.csv`, `flagged_<date>.csv`, `dropped_<date>.csv`, and `scores_<date>.csv`. The scores CSV also restores the session peak option marks after a restart. All of `logs/` is gitignored runtime data.

## Secrets

`robinhood_token.json`, `robinhood_client.json`, `x_token.json`, and `.local-secrets/` hold real credentials and are gitignored. Only the `*.example` templates (with `XXXXXXX` placeholders) belong in git. Never read these files' contents into output, and check `git status` before committing.
