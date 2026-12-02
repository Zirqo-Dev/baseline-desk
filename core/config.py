"""Baseline settings. The owner owns this file: thresholds change only when the owner asks."""

# Switches
PAPER = True              # paper only, always (CLAUDE.md non-negotiable 1)
PAUSED = False            # True = no new entries and no scans

# Book and sizing
START_BALANCE = 50.0      # paper USD
TICKET_USD = 5.0          # fixed ticket in both books, judged per trade (the owner, BL-31)
REFILL_TO_USD = 50.0      # both books' cash topped up to this at the first tick of each ISO week (Mon 00:03 UTC), BL-31
COOLDOWN_H = 24           # no re-entry for 24 h after any exit, by address and normalized symbol, per book (BL-31)
SIZE_PCT = 0.10           # not read since BL-31 (TICKET_USD)
MIN_TICKET = 5            # USD; below it (cash or pool cap) = SKIP size
MAX_TICKET = 250          # not read since BL-31 (TICKET_USD)
MAX_OPEN = 4              # open positions per book
SESSION_LOSS_HALT_PCT = 30  # vs total value at the start of the UTC day

# Hard skips (VERIFY). A missing number is a skip.
SKIP_IF = {
    "min_qliq_usd": 10000,      # real depth (BL-28 qliq) floor, both books, gate skip real_depth (the owner, BL-32)
    "min_liquidity_usd": 50000,  # since BL-32: logging floor for labels and trade facts; no trading rule reads it
    "min_lp_locked_pct": 90,
    "max_dev_pct": 10,
    "max_top10_pct": 35,
    "min_age_min": 15,
    "max_age_h": 48,
    "max_ticket_share": 0.01,   # ticket <= qliq * this (BL-32; was liq_usd)
    "max_buy_tax_pct": 10,
    "max_sell_tax_pct": 10,
}

# Watchlist for leads GoPlus has not indexed yet (DECISIONS 2026-10-23, BL-6 3a)
WATCH = {"recheck_min": 15, "max_h": 3}

# GoPlus calls per tick; the free API failed from the 11th call on (DECISIONS 2026-10-23, BL-7)
GOPLUS_MAX_PER_TICK = 9

# Exits
EXIT = {
    "hard_stop_pct": -25,
    "ladder": [(40, 0.33), (100, 0.33)],  # (gain %, share of position to sell)
    "trail_pct": 25,
    "time_stop_min": 45,
    "time_stop_min_pct": 10,
    "liq_drop_pct": 40,
}
NO_QUOTE_DEAD_TICKS = 12  # BL-51: ticks in a row with no quote; a position entered after BL-51 closes at 0 (no_quote_dead),
                          # one open at the BL-51 deploy is never sold but valued at 0 (display only)

# Friction per side (CLAUDE.md section 6; BL-32): base_pct + launchpad pool fee + price impact 100 x side USD / qliq
FRICTION = {
    "base_pct": 3.0,
    "thin_pct": 5.0,              # read only by the no-qliq fallback since BL-32 (in place of the impact)
    "thin_liq_usd": 100000,       # not read since BL-32
    "pool_fee_pct": {"clanker": 1.0},  # launchpad pool fee, added per side
}

# Grok X-read (can only SKIP)
GROK_ENABLED = False
GROK_DAILY_CAP = 25
MODEL = "grok-4.3"        # placeholder, verify at BL-9
MIN_X_CONFIDENCE = 0.7

# Files (relative to the repo root)
STATE = "data/state.json"
TASKS = "data/daily/{day}/tasks.csv"
TRADES = "data/daily/{day}/trades.csv"
