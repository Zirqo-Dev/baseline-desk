# Learnings (weekly review)

| Week | Hypothesis (written first) | Change | Result vs baseline | Keep / Revert |
|---|---|---|---|---|
| 2026-W49 | a position with no quote for 1 h is dead; closing new ones at 0 and valuing stuck old ones at 0 makes both books' value and per-trade stats honest | BL-51: no_quote_dead (NO_QUOTE_DEAD_TICKS 12, core/config.py) closes positions entered after the deploy at 0 USD after 12 no-quote ticks, both books; positions open at the deploy are never sold but valued at 0 in liq_value, live.json and report after 12 (display only) | to be read after deploy | open |
