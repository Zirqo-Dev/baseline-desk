# BL-52 bl52-exit-screen-v1.2

Kill only: a survivor earns a pre-registered forward paper card, never money, never a config change. Run once: an attempt record is written before the first data read (as BL-39); the summary and every sale leg are written once; a rerun needs an owner line in docs/DECISIONS.md.

Data. Development days 2026-10-31 to 2026-11-07 (frozen split, backtest/holdout.lock.json). Only dev-day candle files are opened; every log row and candle is cut at 2026-11-08 00:00Z. Never: Nov 8-21 holdout files, backtest/liquid/, backtest/costs/, sealed snapshots. With the coverage rule only fills by 2026-11-05 23:55Z can count, so in practice Oct 31 - Nov 5.

Entries (shared by R, H1, H2). Per token address, the first desk VERIFY check row (never a label row) that passes every filter at that row's own time: qliq >= 10,000 USD; s1 > 0; GeckoTerminal pool age 0.25-48 h at the row's time (missing = skip, counted by match class); the asset exclusion that check rows allow (stablecoin by symbol, wrapped by name, the fixed quote-asset list; core/verify.py:44, :68); candle match class exact, single or age (guess, dex, other, none = skip, counted). One entry per address. Fill at the open of the first candle of the decision's own candle line starting within 300 s after the row, else no_fill (counted). Every fill time must be a multiple of 300 s; any other fill stops the run as a bug. An entry counts only if that line, after the 2026-11-08 00:00Z cut, ends at or after fill + 48 h + 300 s, else no_coverage (counted).

Costs. 5 USD ticket. Per side: 3% + a flat 1% (unknown launchpad = Clanker-like; launchpad is always "other" on this path, tools/backtest.py:765, so no double fee) + impact 100 x side USD / qliq. Buy at the check row's qliq; each sale at the last logged real depth after entry, else the entry depth. The same in all three.

Common exit terms. -25% hard stop. Liquidity pull at 40% (core/config.py:45), identical in all three. Max hold 48 h from fill. Silence rule: at a timed exit (time stop or max hold), silence = the exit stamp minus the end of the last candle that ended at or before the stamp; a candle starting at the stamp is a trade at the stamp (silence 0, its open is the sale price); silence over 6 h = valued at 0 on the verdict path; the last-close value is reported. Stops come first; a ladder rung triggers on the candle high and fills at the rung level (tools/backtest.py:678); trail from earlier candles' peaks only.

R (candle proxy of today's exits). Ladder +40% and +100%, each 0.33 of the original size (core/config.py); 25% trail after the first rung; 45-min time stop when gain is under 10%, as the tool already does it (tools/backtest.py:652-658; fills sit on the 5-min grid, so no tool change).

H1-short. R without the 45-min time stop.

H2. Sell 0.5 of the original size at +100%; 25% trail on the rest after that rung; no 45-min time stop.

Close-only path. The existing tools/backtest.py:846 transform: every candle after entry becomes open = high = low = close.

Verdict, in this order, per hypothesis. (0) Under 30 paired closed fills = parked; any trade still pending in any set stops the run as a bug. (1) Killed if any holds, on the normal path OR the close-only path: own mean net per trade <= 0; own mean <= 0 without its top 2 trades; paired mean of (H - R) per entry <= 0, unrounded; paired mean <= 0 without the 2 largest paired differences. (2) Else survives, except: if missing-pool-age skips exceed 10% of otherwise-eligible entries, a would-be survivor is parked instead. H1 no-bite line (an inference, not a test): count H1's closed entries still holding any quantity at the 48 h cap, silence-zeroed cap exits counted as holding; under 10% means the 7-14 day cap would bind on at most 10% of entries, so the long form's verdict follows H1-short's; at 10% or more, the long form stays parked.

Reported, never the verdict. Counts of no_fill, no_data, no_coverage, missing pool age by match class, match-class skips, asset skips; exit-reason mix; median hold; the last-close valuation line and whether any kill flips under it; capped exits with 1-6 h of silence; entries per day.

Caveats. Only Oct 31 - Nov 5 fills can count, all from the >= 50k total-liquidity logging period; 4 of those 6 days are not blind (R's exits ran on Oct 31 - Nov 3 in the twin validation; BL-44 read +24 h outcomes). Missing pool age is tied to outcomes (dead pools drop out of GeckoTerminal's top-pools list), which flatters holding; hence the 10% park rule. Liquidity is logged only to sight + 24 h and a pull is not a swap, so a rug in the last 6 h before the cap keeps its pre-rug close; this favours H1 and H2 (reported). The 0-valuation lands mostly on H1 and H2 (R is usually out by 45 min); the last-close line shows whether a kill depends on it. H1-short asks whether the 45-min stop sells too early, not the owner's "held too long" question. Entries are universe picks, not the owner's spotting.

Reviews: v0 NO-GO (two read-only reviews, 2026-12-03); v1.1 fresh-context GO WITH FIXES (2026-12-03); v1.2 applies all 8 fixes; one wording change before the freeze (silence edge, the owner, 2026-12-03).
