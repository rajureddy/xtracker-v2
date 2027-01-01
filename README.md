# xtracker-v2

Local options-signal tracker fed by a Chrome extension that scrapes X (Twitter).

Posts flow **extension → localhost ingest → parser → Robinhood/Yahoo quotes → watchlist UI**.

Research / education only. **Not financial advice. Never places trades.**

## Watchlist UI

Local desk at **http://127.0.0.1:8081**:

![xtracker-v2 watchlist](docs/watchlist.png)

### Buttons (chips)

| Button | What it does |
|---|---|
| **Live** | Live option contracts only (parsed call/put + strike). Default view. |
| **Top** | Same table, but only rows where a poster is on the TraderGrader **green** list. Sorts by TG rank (best first). |
| **Flagged** | Posts that are **not** live calls: no real strike, a strike with no call or put (`$SPX 7335@4`; the side is never guessed), two outcomes / conditional, a trade idea that was never entered, a setup for a possible later entry ("is going to set up another entry into the 667P", no fill), or an options-flow report (someone else's "$4.9M of puts at the ask", or a flow-alert format such as "$6.10/contract · Bought Ask"), a gamma level ("720 Put Wall"), or a new setup mentioned after a past gain. Not scored. Posts that are neither live nor flagged are listed with the reason in `logs/dropped_<date>.csv`. |
| **All** | Live contracts and flagged notes together. |
| **Both** | Show ETFs/indexes and stocks in one table (two sections when Both is on). |
| **Stocks** | Only single-name tickers (MU, NVDA, AAPL, …). |
| **ETFs** | Only ETF / index underlyings: SPY, QQQ, IWM, SPX, SPXW, XSP, NDX, RUT, VIX, DIA, TQQQ, SQQQ, UVXY, VXX. |
| **Complete list** | Flat sorted rows (no ticker grouping). |
| **Group by ticker** | Group header per ticker, contracts under it. |

Click a column header (Time, Ticker, Strike, Conf, TG, …) to sort. Click again to flip ascending / descending.

### Table columns

| Column | Meaning | How it is calculated |
|---|---|---|
| **Time ET** | Latest post time on this contract (America/New_York). | Max `posted_at` among all posts merged into the row. |
| **Ticker** | Underlying symbol. | Parsed from the post (`SPXW` normalized to `SPX`). |
| **C/P** | Call or put. | Parsed side (`C` / `P`). |
| **Strike** | Option strike. | Parsed strike number. |
| **Expiry** | Expiration label. | Explicit date in the post, else assumed (e.g. 0DTE / weekly) with an `exp-assumed` flag when guessed. |
| **Entry** | Premium from the **first** post on this contract that had an entry. | Parsed `$` / `@` / `at` style fill; later posters show their own entry next to their handle in **Poster(s)**. |
| **Opt last/mid** | Live option mark + peak arrow. | Robinhood (or Yahoo) **last** / **mid** (mid = `(bid + ask) / 2`). Green **▲** when the mark is at today’s tracked peak; red **▼** when it has fallen below that peak. |
| **Peak** | High-water option mark while tracking this contract today. | Max mid/last seen since the row started (restored from today’s scores CSV on restart). Shows `%` vs Entry when entry exists. |
| **Undl** | Underlying last price. | Robinhood mode: live stock quote, or for index symbols like SPX/XSP the spot implied by the Robinhood call/put at the posted strike. Yahoo mode: Yahoo 1-minute bars. |
| **Dist %** | How far the strike is from the underlying. | `(strike − undl) / undl × 100`. Positive = strike above spot; negative = below. Used with side for ITM/OTM in **Why**. |
| **#Post** | How many distinct posters agree on this contract. | Count of unique handles on the same ticker / strike / C\|P / expiry. |
| **Conf** | Confidence 0–100 (not a predicted return). | Weighted score from market context + quote quality + consensus (see below). Color: ≥75 high, 50–74 mid, &lt;50 low. |
| **TG** | TraderGrader badge. | Best (lowest) rank among posters from `tradergrader.json`. Green / orange / yellow tint the row and handle. |
| **Poster(s)** | Who posted it. | Unique handles; each can show avatar, their latest entry, and a link to their post. |
| **Why / flags** | Short reasons behind Conf, plus parser tags. | Built during scoring (ITM/OTM, trend, mark vs entry, …) plus flags like `exp-assumed`, `no-entry`, `strike-far`, `flow`. |
| **Post** | Link out. | URL of the latest post on the row (or first if only one). |

One row = one contract. Multiple posts from the same or different people on that contract are merged; they are not duplicated as separate rows.

### Confidence score (Conf)

`Conf` is a 0–100 research score. Parts with no data are dropped and the rest is rescaled.

| Part | Max weight | Idea |
|---|---:|---|
| Moneyness | 20 | Closer ITM / near ATM scores higher (tighter band for 0DTE). |
| Trend | 20 | Spot vs VWAP and vs open, in the direction of the call/put. |
| Reach | 10 | Strike vs day high (calls) or day low (puts). Why shows `day high reached strike` or `strike 0.40% past day high`. |
| Relative volume | 10 | Intraday volume vs recent average (when available). |
| Option quality | 20 | Bid/ask spread, liquidity (volume + OI), mark vs entry, high IV penalty. |
| Consensus | 10 | More distinct posters on the same contract → higher. |
| Poster credibility | 10 | From X profile age / followers when that metadata is present. |

In Robinhood mode (`--quotes robinhood`) Conf uses **only Robinhood data**; Yahoo is never called, because its quotes are about 15 minutes delayed.

| Part | Robinhood mode |
|---|---|
| Moneyness | Live stock price (`get_equity_quotes`). Index spot from `get_index_quotes` (XSP = SPX / 10); if that fails, from the call/put at the posted strike by put-call parity (`spot from C-P parity` in Why). |
| Trend | Price vs session VWAP (`get_equity_technical_indicators`) and vs day open (`get_equity_fundamentals`). Indexes have no VWAP, so open only. |
| Reach | Day high/low from `get_equity_fundamentals`, or for indexes from `get_index_historicals` 5-minute bars. |
| Relative volume | Day volume vs 30-day average volume, both from `get_equity_fundamentals`, pro-rated by minutes into the session. Indexes have no volume, so it is skipped. |
| Option quality | Robinhood option quote (unchanged). |

Session data is used only when its `market_date` is the latest session (today after 9:30 ET, else the prior weekday), so on weekends and before the open it describes the prior session. Those runs are labelled, not scored as live: every row gets the `prior-close` flag and Why starts with e.g. `Fri 12/04 close, not live`, the status line starts with `PRE-OPEN`, and the prior close does not move Peak or the ▲/▼ arrow. At 9:30 ET every cached quote is dropped and re-fetched, and a ticker first quoted before the open still gets its open/high/low from the tracker's own snapshots. If session data is missing, the tracker's own price snapshots stand in for open/high/low when it has watched the ticker since 9:35 ET. All of these are read-only market-data tools in `READ_TOOLS`.

Skipped parts are dropped and Conf is rescaled from what remains. `--quotes yahoo` still uses Yahoo 1-minute bars for VWAP, open/high/low, and RVOL.

A contract with **no live option quote** is capped at **60**, so missing data cannot push it into the high band. `Why` ends with `data n/7`, the number of parts that had data.

**#Post / Consensus** counts distinct posters on the whole contract (ticker / strike / C|P / expiry), even when their posts landed in different minutes and show as separate rows.

### Agent (Take / Watch / Skip)

Each contract also gets an **Agent** column: **TAKE**, **WATCH** or **SKIP**, with a one-line reason (shown first in **Why**) and a plan on the option premium: **E** entry at the current mark, **S** stop, **T** target. The **Take** chip shows only the contracts it would take. It is advice only. It never places, reviews, or cancels an order, and Robinhood stays read-only.

The contract's own numbers come first and the TraderGrader rank second:

1. **Hard rules** (TG cannot override these). SKIP when the contract is expired or a likely misread (`strike-far`), the spread is over 30% (0DTE) / 35% (swing), IV is over 200%, volume + OI is under 100, it is more than 2% (0DTE) / 10% (swing) out of the money, the mark is already +60% (0DTE) / +80% (swing) over the poster's entry (chasing) or −50% under it (failing), or the premium is under 0.05. WATCH when there is no live option quote or the quotes are the prior close.
2. **Score.** Conf plus a small TG nudge: green top 10 +5, other green +3, orange 0, yellow −3. TAKE at 70 or more, WATCH at 50–69, SKIP below 50. When the nudge changes the call, the reason says `TG #3 green tipped it up`.
3. **Conflicts.** When the contract's numbers disagree (high Conf but against the trend, high Conf but already well up since the post, middling Conf with strong trend and RVOL), the rules play it safe with WATCH. With `--agent claude`, Claude makes that call instead and the badge shows `AI`.
4. **0DTE time window.** A 0DTE TAKE, from the rules or Claude, is held at WATCH before 10:00 ET and from the 16:00 ET close on; the reason says why. Swings are not affected. A held row is scored in `agent_outcomes` only from its first decision that is not held, so a TAKE released at 10:00 counts as a TAKE at the 10:00 price. Early-close days are not handled: the window still ends at 16:00.

Plan: 0DTE stop −30% / target +50%; swing stop −40% / target +80%. The thresholds are constants at the top of `agent.py`.

| Flag | Meaning |
|---|---|
| `--agent rules` | Default. Rules only, no API calls. |
| `--agent claude` | Rules, plus Claude (`claude-opus-5-5`, low effort) on conflicted rows only. Needs `pip install -r requirements.txt` and `ant auth login` or `ANTHROPIC_API_KEY` (env var, or `ANTHROPIC_API_KEY=...` in a gitignored `.env` next to `xtracker.py`). Rules answer until Claude replies, the same row is asked again only when its numbers move, and a run is capped at 300 asks. If Claude errors or declines, the rules answer stands and the status line says why. |
| `--agent off` | No Agent column. |
| `--agent-model`, `--agent-effort` | Claude model and effort for `--agent claude`. |

**Proving it.** The tracker logs every change of decision to `logs/decisions_<date>.csv`, and for each contract the first live decision plus the highest, lowest and last mark after it to `logs/agent_outcomes_<date>.csv` (target or stop, whichever came first). After a few sessions run:

```powershell
python score_decisions.py            # all days; or a date, or --since 2026-12-01
```

It prints target-hit rate, stop-hit rate and plan P/L for the agent's TAKE / WATCH / SKIP groups next to the plain Conf ≥75 band on the same contracts, and says whether the Takes are beating the Conf ranking.

### KPI strip

The numbers under the title (Posts, Live calls, Contracts, Calls/Puts, Conf bands, ≥2 posters, Flagged) are counts from the current day’s scored table and flagged list.

## What it does

- Reads posts from `x.com/home`, or your bell posts through `x.com/notifications`, from whoever is logged into Chrome (no X API token required in plugin mode)
- Parses option calls vs flagged notes (trade ideas, conditionals, no real strike, no call/put)
- Scores contracts with live quotes (Robinhood MCP or Yahoo)
- Serves a watchlist at **http://127.0.0.1:8081**
- Reloads today’s CSV on restart so a refresh is not a blank “fresh sync”
- Skips posts from before the session start, **except swing contracts that have not expired yet** — a backdated swing (e.g. yesterday’s `$NVDA 12/12 190C`) is kept and carried until its expiry day
- Highlights TraderGrader handles from `tradergrader.json` (green / orange / yellow)
- Splits the table into **Stocks** vs **ETFs** (SPY, QQQ, IWM, SPX, XSP, …)

This repo is the **v2** app (port **8081**). The older X-API tracker on port **8080** is a separate tree and is not required.

## Requirements

- Windows / macOS / Linux with Python 3.11+
- Chrome (for the scrape extension)
- Optional: Robinhood Trading MCP token for live option quotes

## Setup

```powershell
cd xtracker-v2
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

```bash
cd xtracker-v2
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### Robinhood quotes (optional)

Token files are **not** in git. Use the redacted examples, then put real values locally:

```powershell
copy robinhood_token.json.example robinhood_token.json
copy robinhood_client.json.example robinhood_client.json
# replace XXXXXXX with your tokens, or restore from .local-secrets\ (gitignored backup)
```

Or log in once:

```powershell
python robinhood_mcp.py
```

Without Robinhood, start with `--quotes yahoo` (delayed).

**Do not commit** `robinhood_token.json`, `robinhood_client.json`, `x_token.json`, or `.local-secrets/`.

## Chrome extension

1. Chrome → `chrome://extensions` → Developer mode → **Load unpacked**
2. Select the `extension/` folder in this repo
3. Keep an **x.com/home** (Following) or **x.com/notifications** tab open (logged in)
4. Open the extension viewer → **Start**
5. Leave **Push to xtracker-v2** on (default `http://127.0.0.1:8081/api/ingest`)

The extension follows the X account signed into that Chrome profile. Switch login, and the feed changes with it.

On **x.com/home** the tab stays there and every post in the feed is read.

On **x.com/notifications** only posts from accounts you turned the bell on for are read; other notifications (likes, replies, mentions) are ignored. X bundles bell posts into one "New post notifications for … and N others" row with no post text, so on each refresh the extension opens that row (an `x.com/i/timeline` page X only serves from the click; loading it directly lands on Home), reads the posts there, and stays on that page. To refresh, it goes to notifications for about 3 seconds and opens the row again. X keeps only the few posts near the screen in the page, so each refresh scrolls down until two screens in a row have nothing new (at most 10 screens), then returns to the top. Waits are timed by the extension's background worker, because Chrome runs a hidden or covered tab's own timers only about once a minute. A hidden tab may still not load posts while scrolling, so keep the X tab visible in its own window for the fastest and fullest reads.

**If X goes blank:** after 2 minutes without a post on screen the extension reloads the page, then waits 5 and then 10 minutes between further tries in case X is limiting requests. On weekdays 09:00–16:00 ET the watchlist shows a red warning when no posts have been read for about 3 minutes, with the time of the last read. Posts that scrolled past during a break are not recovered.

## Run

```powershell
python xtracker.py --plugin --now
```

| | |
|---|---|
| Watchlist | http://127.0.0.1:8081 |
| Ingest | `POST http://127.0.0.1:8081/api/ingest` |
| Default refresh | 30s |

`--now` keeps researching outside the weekday 09:00–16:00 ET window. Without `--now`, ingest still accepts; the research loop follows that window.

Useful flags:

| Flag | Meaning |
|---|---|
| `--plugin` | Extension ingest only (default path for v2) |
| `--now` | Ignore market hours |
| `--port 8081` | UI + ingest port |
| `--interval 30` | Quote and score refresh seconds (the web page polls for new data every 3s, or faster if this is lower) |
| `--quotes robinhood\|yahoo` | Quote source |
| `--agent rules\|claude\|off` | Take / Watch / Skip advice (see Agent above) |
| `--fresh` | Wipe today’s CSV and start empty |
| `--ingest-secret` | Optional shared secret (`XTRACKER_INGEST_SECRET`) |

Do **not** use `--fresh` for a normal start; the default reloads today’s `logs/calls_*.csv` and `flagged_*.csv`.

### Optional X API poll

```powershell
python xtracker.py --with-x-api --plugin --now
```

Needs `x_token.json` (gitignored). Prefer plugin-only.

Edit `tradergrader.json` to change green / orange / yellow handles; the tracker reloads it on the next refresh (no code change).

## Layout

| Path | Role |
|---|---|
| `xtracker.py` | Main app, CSV persistence, research loop |
| `webview.py` | Local UI + `/api/ingest` (127.0.0.1 only) |
| `parser.py` | Live vs flagged parsing |
| `research.py` | Quotes + confidence score |
| `agent.py` | Take / Watch / Skip agent (rules + optional Claude) |
| `score_decisions.py` | Scores the agent's calls against outcomes |
| `robinhood_mcp.py` | Robinhood MCP quote client |
| `tradergrader.json` | Green / orange / yellow highlight roster |
| `extension/` | MV3 scrape + push to localhost |
| `logs/` | Daily CSV (gitignored) |
| `test_parser.py` | Parser checks: `python test_parser.py` |
| `test_agent.py` | Agent checks (offline): `python test_agent.py` |
| `smoke_ingest.py` | Sample ingest without Chrome |

## Smoke test (no Chrome)

With the tracker running:

```powershell
python smoke_ingest.py
```

Or POST JSON `{ "posts": [ { "id", "handle", "text", "time", "url" } ] }` to `/api/ingest`, then open the watchlist.

## Security notes

- Server binds **127.0.0.1** only
- Real credentials stay on this machine only:
  - Working copies: `robinhood_token.json`, `robinhood_client.json`, `x_token.json` (gitignored)
  - Local backup: `.local-secrets/` (gitignored)
  - Repo templates: `*.json.example` with `XXXXXXX` placeholders
- Optional ingest auth: set the same secret in the env/flag and in the extension viewer
- Before every push, confirm `git status` does **not** list token JSON files

## Disclaimer

Public social posts are not verified fills. Quotes can be delayed or missing. This tool does not place orders and is not financial advice.
