from datetime import datetime
from zoneinfo import ZoneInfo
from parser import analyze_post, drop_reason, parse_post
T = datetime(2026, 10, 30, 10, 0, tzinfo=ZoneInfo("America/New_York"))
CASES = [
    ("QQQ 694P 0DTE @1.14", ("QQQ", "P", 694, "0DTE", 1.14)),
    ("$QQQ 694P 1.14 LIGHT SIZE LOTTO", ("QQQ", "P", 694, "0DTE?", 1.14)),
    ("$SPY 758 puts 0dte 1.09", ("SPY", "P", 758, "0DTE", 1.09)),
    ("$SPY 758p 1.09 LOTTO Friday", ("SPY", "P", 758, "0DTE?", 1.09)),
    ("SPX 7570C", ("SPX", "C", 7570, "0DTE?", None)),
    ("AMZN 230P @.80 exp Monday", ("AMZN", "P", 230, "Mon 11/02", 0.80)),
    ("$AMZN 230p .80$ added small exp Monday", ("AMZN", "P", 230, "Mon 11/02", 0.80)),
    ("$JNJ 277.5p", ("JNJ", "P", 277.5, "0DTE?", None)),
    ("$HOOD 76P @.17", ("HOOD", "P", 76, "0DTE?", 0.17)),
    ("$HOOD 76P ODTE @.17", ("HOOD", "P", 76, "0DTE", 0.17)),
    ("$SPX 0dte C7720 @.75", ("SPX", "C", 7720, "0DTE", 0.75)),
    ("$768 put spy 0dte @.89", ("SPY", "P", 768, "0DTE", 0.89)),
    ("$SPY 11/5 770c @ 1.80 NEW AVG IN TO SWING", ("SPY", "C", 770, "11/05", 1.80)),
    ("$UPS 30 OCT 26 $110 CALL $0.07 GAP FILL", ("UPS", "C", 110, "10/30", 0.07)),
    ("Today's free #0DTE — 9:41 AM ET  $QQQ CALL 695 · entry mid $3.98", ("QQQ", "C", 695, "0DTE", 3.98)),
    ("Adding more $INTC 0dte $68 C .30", ("INTC", "C", 68, "0DTE", 0.30)),
    ("$HOOD November 6th 86C @ 2.10", ("HOOD", "C", 86, "11/06", 2.10)),
    # Thousands comma in a dated strike (was read as strike 7 / 26)
    ("$SPX 13 NOV 26 $7,680 CALL $7.50  INSIDE BAR  + EXTREMELY HIGH-RISK", ("SPX", "C", 7680, "11/13", 7.5)),
    ("$NDX 17 NOV 26 $26,600 PUT $20.00  EXTREMELY HIGH-RISK SWING TRADE", ("NDX", "P", 26600, "11/17", 20.0)),
    ("$spx 7175p@4", ("SPX", "P", 7175, "0DTE?", 4.0)),
    # A size before "@" is not a second strike
    ("$SPY 750C 10 @ .50", ("SPY", "C", 750, "0DTE?", 0.50)),
    ("$SPY  09 NOV 26 $716 PUT  $1.15  high risk", ("SPY", "P", 716, "11/09", 1.15)),
    # Prefer IBIT next to the strike; ignore later $BTC commentary; ".16 entry" past filler words
    ("Trade Alert IBIT $34C 11/24 Day Trade incase $BTC wants to wakeup .16 entry  @TraderGrader",
     ("IBIT", "C", 34, "11/24", 0.16)),
    # TP update: ignore stock close / TP levels; take "from the 12.70 entry"
    ("TP1 HIT: $TSM 11/27 360P   5m close at 347.66, through TP1 349.26. Option at 16.25, +28.0% from the 12.70 entry",
     ("TSM", "P", 360, "11/27", 12.70)),
    # X renders "@0.49" as an "@0" mention link, so scraped text reads "@0 .49" (2026-12-02 posts)
    ("$TSLA 412.5P 12/2  @0 .49  @tradergrader", ("TSLA", "P", 412.5, "12/02", 0.49)),
    ("Trade Alert SPX $7390P 12/02  @12 .00 Day Trade  @TraderGrader", ("SPX", "P", 7390, "12/02", 12.0)),
    ("$SNDK Dec 4 C91.88  @2 .10", ("SNDK", "C", 91.88, "12/04", 2.10)),
    ("Trade Alert LOTTO SPY $736P 12/02  @0 .25  @0 .25 Day Trade  @TraderGrader", ("SPY", "P", 736, "12/02", 0.25)),
    # "Dec" before the strike is the expiry month, not a ticker
    ("02 Dec 743C @ 61 $SPY", ("SPY", "C", 743, "12/02", 0.61)),
    # bare ordinal day after the contract is the expiry (T is Fri 10/30 -> Wed 11/04)
    ("$mu 740c 4th 15.80 HOW TO BUY A DIP 101", ("MU", "C", 740, "11/04", 15.8)),
    ("I'm in $SPX 7340 puts but don't really love it my AVG is 6.00 on these", ("SPX", "P", 7340, "0DTE?", 6.0)),
]
CASES += [
    # 2026-12-31 misreads
    ('$SPX 0DTE $7,500 PUT $2.40  HIGH-RISK LOTTERY TICKET TRADE', ('SPX', 'P', 7500, '0DTE', 2.4)),
    ('12/10 $SPX 7,125c  @1 .65  100 CONTRACTS HERE', ('SPX', 'C', 7125, '12/10', 1.65)),
    ('$QQQ 662C 663C 1.10 - .80 fill  Cut under 660  it’s likely another rejection will set up off of those areas until the 2nd half of the day', ('QQQ', 'C', 662, '0DTE?', 1.1)),
    ('$SPY 734c Jan 5 @ 2.43  Either take profits on 1/2 OR move stops to breakeven/ trail', ('SPY', 'C', 734, '01/05/27', 2.43)),
    ('$SPY MR SELL 723P @ 725.22 Scale 724.72 Target 719.29 Stop 729.17 NFA  @tradergrader', ('SPY', 'P', 723, '0DTE?', None)),
    ("careful here, will post next play but just holding runners and grabbed a few $SPY 723C's off of that 720.93 tap", ('SPY', 'C', 723, '0DTE?', None)),
    ('My zone I want back down to is around 715.5 => 716  Taking some lotto puts  $SPY 716P .75', ('SPY', 'P', 716, '0DTE?', 0.75)),
    # Mentions a later setup, but the poster has a fill or says they took it: stays live
    ("$QQQ 682C 681C 1.10 - 1.20 fill   Failing to break above will set up another entry into puts", ("QQQ", "C", 682, "0DTE?", 1.10)),
    ("Took $SPY 700 puts. A bounce will set up another entry", ("SPY", "P", 700, "0DTE?", None)),
]
NEG = ["$TSLA 395C 10/30 | $1.18 → $4.35 | +269%", "EXIT ALERT $SPX $7785C 10/30/26 @ $0.20", "GM! Happy Friday $SPY $QQQ",
       "1,700 stocks are down 2% or more today", "$AIOK update; $31.09 NHOD",
       "Weekly Recap: $SPY 763P | 1,050% $SPY 770C | 600%",
       "in the past WEEK I gave YOU ALL over 970% in GAINS $AMD $570 CALL FOR 691%",
       "HIGHLIGHT TRADES JUST FROM THIS WEEK $LMT $635 30 OCT 26 CALL with ENTRY AND EXIT",
       "$XSP 760p 0.35  3.40 871%+",
       "$3.9K PROFIT IN 5 MINUTES TRADING SPX 0DTE! Once SPX held above my 7655 call trigger, I entered 7705C . I locked in",
       "#lottofriday Ideas so Far Today:\n71% Win ratio today\n\nMU 780c 1351%\nNBIS 118c 446%\nMETA 645c 334%\n\nFailed:\nSNDK\nMETA",
       # 2026-12-02 recaps / brags that showed up as live calls
       "BDT LIVE took $AVGO 337.5 C at 1.60 this morning, currently 3.05",
       "Gotta start trusting these top side @onsightlabs Nodes!!! IWM pumping!!! $277 Calls were 0.11 on PML touch "
       "Could’ve taken some profits & caught a @Lostsymbol4 multi-bagger type play",
       "A member's $SPX 7400 puts off the 7417-7420 break this morning, using the team's levels: +$3,350 across 25 contracts.",
       "The $SPY 741c went green",
       "$94 into $380 $QQQ 669P   I hope you’re ready for what’s coming.",
       # "@" followed by a time or percent is not a strike@price
       "$SPX 7335 @10:30 watch this level", "$SPY 725 @ 4pm close",
       '$SPX puts $19.9 to $36.3 Kaboom   Almost 100%',
       '$ES_F Bearish Bias    Trade: $SPX 7610p | 500%   Visual breakdown & Image  below',
       'What a day!    $SPY 721 PUT worked beautifully in our favor   Another great move!',
       "These are already way up  $SPY 700 Puts January 11th EXP  $78 => $160  Job's not finished but sell when you're happy",
       "IT JUST DOUBLED   The Jan 29 $SPX 7,200 put was $51 on Christmas Eve, the morning I posted about hedging. Yesterday it was $77. Now it's $102.",
       '$NVDA 132p $3.2 now  40% up  Take some profits!',
       '$SPX Put Swing Update  Keep trailing your runners. “Free Money”  $SPX 6835p 1/8/2027 hit 5.00 as expected',
       '$140 into $2,300+ $QQQ 650P',
       'Someone on X bought 5,000 puts today',]
FLAGGED = [
    # 2026-12-31: wrongly dropped, or shown live
    ('$META 707.5C Jan 4 · BULLISH  $53.4K · $2.67/contract  Bought Ask Breakeven $710.17 · Spot $697.58 · 4 DTE  Highly unusual bet: these calls keep getting bought at the ask.   Every sweep before the move →  https:// darkflow.pro/outcomes/v2 · #smartmoney', 'flow'),
    ('$150 $QQQ nothing has changed unless this reclaims over 660. Another pushdown is setting up and should monitor for entry back into $QQQ 657P 656P cut if above 660', 'potential'),
    ('$40 into $110 $QQQ 661P off of the rejection.   As long as support holds between 660–658  $QQQ 661C 660C or Monday exp .50 fill area', 'potential'),
    ('$260 $QQQ wow.   You have the plans for what needs to break out to confirm holding calls - careful here. Otherwise anticipate an entry into the $QQQ 669P /668P', 'potential'),
    ('$IONQ 33P Jan 8 · BEARISH  $40K · $1.66/contract  Bought Ask Breakeven $31.34 · Spot $33.23 · 8 DTE  Smaller buyer still paid the ask', 'flow'),
    ('FLOW ALERT   $MU - $335K Put Buyer - 12/31 0DTE  $680P ATM, 1K contracts vs 2.12K OI, all on the ask', 'flow'),
    ('1/8 $spy $699 put just came in for over a million    waterfall incoming', 'flow'),
    ('Next test: the 7,250 Put Wall (-26 BILLION net GEX) right overhead $SPX', 'no-strike'),
    ('$SPY just lost its 720 Put Wall   It sat right above it since noon', 'no-strike'),
    # No C/P: flag it, never guess the side (first one: 2026-12-31 post)
    ("$spx 7335@4🚩lotto", "no-side"),
    ("SPX 7,335 @ .50", "no-side"),
    ("ADDING HEAVY\n\n$TBBK\n20 NOV 26 $50\n$1.15", "no-side"),
    ("SMALL ACCOUNT CHALLENGE\n$TBBK\n20 NOV 26 $50\n$1.10", "no-side"),
    ("$RKLB looks like an insane long-term opportunity. The estimates shown put 2026 revenue around $940M.", "no-strike"),
    ("$HOOD Trade Idea: November 6th 86C. Trigger: 85.28. This means we have a setup if price can defend and the dip gets bought. Below it is hands off for long.", "conditional"),
    ("$LLY Trade Idea: November 6th 1455C / 1400P. Bullish trigger 1449. Bearish trigger 1408. two plays, long/short.", "conditional"),
    ("A+ $SPY SETUP: Over 758, 760c any exp will work. Below 750, 750p any exp will work.", "conditional"),
    ("$SPX November 6th 7560P. Exactly where we closed. Above it, longs to 7600 are scalpable and below can fade.", "conditional"),
    ("$MU November 6th 850P. Ready for upside as well. If it fails to the downside, 858 is the line.", "conditional"),
    ("$MU Trade Idea: November 6th 850P. The weekly chart is consolidating.", "potential"),
    ("$TWLO Trade Idea: November 6th 210C. Trigger: 206.91 Target: 215.79 Stop: 202. If you see a first move down tomorrow, wait one more day.", "potential"),
    ("$TSLA Trade Idea: Nov 6 410C. Trigger: 400. Targets: 410, 414. Stop: 395. Calls can work above 400 this week.", "potential"),
    ("$QQQ Trade Idea: Nov 5 700C. Trigger: 693. Target: 700. Stop: 690. If QQQ can hold 685 and reclaim 700 a bottom should form.", "potential"),
    # 2026-12-22: a setup that may come later, no fill
    ("This could make $220 - $300 even $500+ $QQQ   Not advice of any kind.   Failing to break out over 668.60–671 "
     "is going to set up another entry into the $QQQ 667P 668P", "potential"),
    ("$QQQ immediate move to the upside. It is extremely important to break out through $175 and $200+ on the 682 call, "
     "or it is likely that will be the area to exit. It’ll also correlate to a breakout through 683 to target into  "
     "warning if this area fails, it will set up an entry into…", "potential"),
    # 2026-12-02: a lowercase word before the strike is not a ticker
    ("added 743C @.16 lotto size ; looking for potential range day", "no-strike"),
    # Flow reports stay flagged even when a size looks like a fill
    ("Someone just loaded $8.6M+ of $AMZN calls   $2.6M on Jan '27 $270C $2.1M on Jan '27 $260C 9 orders in under an hour  "
     "Amazon's at $262 and they keep reloading.", "flow"),
    ("Someone bought 78,096 contracts of the $775c on $SPY targeting the December 31st expiry.  "
     "The order was made above the ask and 4.6% OTM.", "flow"),
    ("If you missed today's flow, here's the 7 most unusual trades from the session   $NVDA Jun '27 170C: $19.4 MILLION "
     "in 5 prints, led by a $7.3M block $AMZN calls: $8.6M+ across 9 prints, led by Jan '27 270C $2.6M", "flow"),
    ("You could buy 100 shares of $AVGO right now for about $33,836.  Or you could buy the $350 call LEAP expiring "
     "January 2028 for about $6,983.", "potential"),
]
ok = 0
for txt, exp in CASES:
    r = parse_post(txt, T)
    got = (r[0].ticker, r[0].opt_type, r[0].strike, r[0].expiry_label, r[0].entry) if r else None
    good = got == exp
    ok += good
    print("OK " if good else "BAD", txt, "->", got)
for txt in NEG:
    live, notes = analyze_post(txt, T)
    good = not live and not notes
    ok += good
    print("OK " if good else "BAD", "(drop)", txt, live and live[0].key, [(n.reason, n.detail) for n in notes])
for txt, reason in FLAGGED:
    live, notes = analyze_post(txt, T)
    good = (not live) and any(n.reason == reason for n in notes)
    ok += good
    print("OK " if good else "BAD", "(flag)", reason, txt, [(n.reason, n.detail) for n in notes])
# "4 put prints" must not become strike 4
flow_txt = "Someone just added another $12M+ of $MU puts  4 put prints in 39 minutes, led by a $6.9M March 2027 1130 put"
flow_live, flow_notes = analyze_post(flow_txt, T)
flow_ok = (not any(c.strike == 4 for c in flow_live)) and any("print" in (n.detail or "") for n in flow_notes)
ok += flow_ok
print("OK " if flow_ok else "BAD", "(no strike-4 from put prints)", [(c.strike, c.expiry_label) for c in flow_live], [(n.reason, n.detail) for n in flow_notes])
# Flow list: each contract takes the date written before it; "$1.29M" sizes are not entries
amd_txt = ("$AMD up 7% since Monday.   But as it went up puts were being bought the entire time.   "
           "$14M ask-side today: Dec 2 457.5P - $1.29M Dec 4 460P - $1.24M Dec 18 450P - $2.54M  "
           "Now the question is if this is a hedge for the rally or a bet for a fade.   455 on AMD is very strong")
amd_live, amd_notes = analyze_post(amd_txt, T)
amd = [n.detail for n in amd_notes if n.reason == "flow"]
amd_ok = (not amd_live) and amd == ["options flow, not the poster's trade: AMD 457.5P, AMD 460P, AMD 450P"]
ok += amd_ok
print("OK " if amd_ok else "BAD", "(flow post -> flagged, not live)", [c.key for c in amd_live], amd)
# A real call that only says "sweep" in commentary keeps its fill and stays live
sw = [(c.ticker, c.strike, c.entry) for c in parse_post("$SPY 747c .42   Don't go heavy against momentum  Needs vwap to sweep and hold", T)]
sw_ok = sw == [("SPY", 747.0, 0.42)]
ok += sw_ok
print("OK " if sw_ok else "BAD", "(call mentioning 'sweep' stays live)", sw)
# "TICKER strike date" list: a date before the next ticker belongs to the previous contract
scan_txt = "LIVE scanner plays $AVGO 352.5C 11/11 $SMCI 29.5C 11/13 $ORCL 127C 11/13"
scan = [(c.ticker, c.expiry_label) for c in parse_post(scan_txt, T)]
scan_ok = scan == [("AVGO", "11/11"), ("SMCI", "11/13"), ("ORCL", "11/13")]
ok += scan_ok
print("OK " if scan_ok else "BAD", "(scanner list expiries)", scan)
# Sentence period after the fill is not part of a size
nv = [(c.expiry_label, c.entry) for c in parse_post("$NVDA 165p for 11/13 @ 1.9. Stop Loss over 172.5.", T)]
nv_ok = nv == [("11/13", 1.9)]
ok += nv_ok
print("OK " if nv_ok else "BAD", "(entry before a period)", nv)
# "calls $2.6M" is a dollar size, never strike 2; "Jan '27" is the Jan 2027 monthly
amzn_live, amzn_notes = analyze_post(FLAGGED[-4][0], T)
amzn_ok = (not amzn_live) and "AMZN 270C, AMZN 260C" in " ".join(n.detail for n in amzn_notes) \
    and not any("AMZN 2C" in n.detail for n in amzn_notes)
ok += amzn_ok
print("OK " if amzn_ok else "BAD", "(no strike-2 from $2.6M)", [n.detail for n in amzn_notes])
jan = [c.expiry_label for c in parse_post("$NVDA Jan '27 170C @ 19.40", T)]
jan_ok = jan == ["Jan 27"]
ok += jan_ok
print("OK " if jan_ok else "BAD", "(Jan '27 expiry)", jan)
# Dropped posts say why
why = [drop_reason(t) for t in ("GM! Happy Friday $SPY $QQQ", "$TSLA 395C 10/30 | $1.18 → $4.35", "RT @abc: SPY 700C", "$94 into $380 $QQQ 669P")]
why_ok = why == ["no contract found", "recap or exit: 8 → $4", "repost", "past gain: $94 into $3"]
ok += why_ok
print("OK " if why_ok else "BAD", "(drop reasons)", why)
print(f"{ok}/{len(CASES)+len(NEG)+len(FLAGGED)+8} passed")
