"""BL-52 exit screen (spec backtest/specs/bl52-exit-screen-v1.2.md): a 48 h paired kill-only screen of two exit
hypotheses against today's exits on development days. Offline, stdlib, by hand only, never on the tick path; core/ never
imports it.

    python -m tools.bl52 --count     step 0, the counts-only gate (line metadata and candle start times only)
    python -m tools.bl52 --check     hashes and why a run is refused now (reads no data file)
    python -m tools.bl52 --run       THE run, once; refused unless docs/DECISIONS.md has the owner's BL-52 row

Data: development days 2026-10-31 .. 2026-11-07 only: data/daily/<day>/tasks.csv (desk VERIFY rows of the logging set,
replay.past_gate(), as tools/backtest.py Logs), and for --run also that day's outcomes.csv (depth and liquidity after
entry, through backtest.Logs), and backtest/candles/<day>[.open].jsonl.gz for those sight days. Every row and candle is
cut at 2026-11-08T00:00Z. Never: holdout days, backtest/liquid/, backtest/costs/, sealed snapshots.

--count keeps from each candle line its metadata (address, sight_ts, pool, match, pool_created, start, end) and each
candle's START TIME only: every other candle value is dropped as the line is loaded (test), and outcomes.csv is not read.

Entry rule (spec "Entries"): per address, the first check row passing, at that row's own time and in this order: qliq
>= 10,000; s1 > 0; GeckoTerminal pool age 0.25-48 h on the decision's own candle line (missing = skip, counted by match
class); asset exclusion asset_kind(symbol, None, address) (core/verify.py: stable by symbol, wrapped by name, the fixed
quote list; no price, no pair counts); match class exact, single or age. The decision's own line =
backtest.Candles.pick(address, t, sighting) (sighting = the row's first_seen, else its ts; no match = the covering line
with the latest start, counted as sight_fallback). Fill = the first candle of that line starting at or after the row and
less than 300 s after it, else no_fill; a fill off the 300 s grid stops the run; covered = min(line end, cut) >= fill +
48 h + 300 s, else no_coverage. Entries are frozen once and R, H1 and H2 are simulated on exactly those entries with
backtest.simulate() (unchanged), on the normal path and the close-only path (the backtest.py:846 transform).

Costs: Fees below = core/friction.py side_pct(usd, depth, "other") + 1% flat per side, impact at the depth simulate()
passes: the buy at the check row's qliq, each sale at the last logged real depth after the fill (View.last), else the
entry depth. Silence rule: at a timed exit (time stop or max hold) silence = the stamp minus the end (start + 300 s) of
the last candle that ended at or before it; a candle starting at the stamp is a trade at the stamp (silence 0, its open
is the sale price); silence over 6 h = that sale valued at 0 on the verdict path; the last-close value is reported.
"""
import argparse
import csv
import hashlib
import json
import re
import statistics
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from core import friction
from core.report import _kv
from core.verify import asset_kind
from tools import backtest as bt
from tools import candles as cdl
from tools import replay

ROOT = Path(__file__).resolve().parents[1]
NAME = "bl52-exit-screen-v1.2"
SPEC = f"backtest/specs/{NAME}.md"
SPEC_SHA256 = "01354130337fbe6d4da697b71b4043c7ead394df5d697a7dd51ea586e78980bc"  # the freeze (2026-12-03)
TOOL = "tools/bl52.py"
DECISIONS = "docs/DECISIONS.md"
RESULTS = "backtest/results"

DEV_DAYS = ("2026-10-31", "2026-11-01", "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06",
            "2026-11-07")
CUT = bt._ts("2026-11-08T00:00:00Z")
TICKET_USD = 5.0
FLAT_FEE_PCT = 1.0  # "a flat 1% (unknown launchpad = Clanker-like)"
LAUNCHPAD = "other"  # "launchpad is always 'other' on this path ... so no double fee"
MIN_QLIQ = 10_000
AGE_H = (0.25, 48)
MAX_HOLD_H = 48
MAX_HOLD_S = MAX_HOLD_H * 3600
FILL_WAIT_S = bt.FILL_WAIT_S  # 300
GRID_S = cdl.CANDLE_S  # 300: a candle's end = its start + 300 s
SILENCE_ZERO_S = 6 * 3600  # silence OVER 6 h = valued at 0
SILENCE_REPORT_S = (3600, 6 * 3600)  # "capped exits with 1-6 h of silence" (reported)
MIN_PAIRED = 30
MISSING_PARK_PCT = 10
NO_BITE_PCT = 10
QUALIFIED = ("exact", "single", "age")
CLASSES = ("exact", "single", "age", "dex", "guess", "other", "none")
TIMED = ("time_stop", "max_hold")
HYPS = ("H1", "H2")
BOOKS = ("R", "H1", "H2")
PATHS = ("normal", "close_only")

_COMMON = {"hard_stop_pct": -25, "trail_pct": 25, "liq_drop_pct": 40, "max_hold_h": MAX_HOLD_H}
EXITS = {
    # R: today's exits (core/config.py EXIT, a test checks they are equal today) + max hold 48 h
    "R": dict(_COMMON, ladder=[[40, 0.33], [100, 0.33]], time_stop_min=45, time_stop_min_pct=10),
    # H1-short: R without the 45-min time stop
    "H1": dict(_COMMON, ladder=[[40, 0.33], [100, 0.33]], time_stop_min=None, time_stop_min_pct=None),
    # H2: 0.5 of the original size at +100%, 25% trail on the rest after that rung, no time stop
    "H2": dict(_COMMON, ladder=[[100, 0.5]], time_stop_min=None, time_stop_min_pct=None),
}


class Refused(Exception):
    """The run gate said no; nothing was opened beyond hashing and nothing was created."""


class Bug(Exception):
    """The run stops: an off-grid fill, a pending trade, or entries that differ between the three sets."""


# ---- fees ----
class Fees:
    """Per side: core/friction.py side_pct(side USD, depth, "other") (3% base + impact 100 x side USD / depth) + 1%
    flat. buy() at the depth simulate() passes as qliq (the check row's qliq); sell() at the depth simulate() passes
    for that sale (friction.exit_depth(): the last logged real depth after the fill, else the entry depth). The sell
    side is capped at 100%."""

    def buy(self, price, usd, qliq):
        pct = friction.side_pct(usd, qliq, LAUNCHPAD) + FLAT_FEE_PCT
        return price * (1 + pct / 100), pct

    def sell(self, price, qty, qliq):
        pct = min(friction.CAP_PCT, friction.side_pct(qty * price, qliq, LAUNCHPAD) + FLAT_FEE_PCT)
        return price * (1 - pct / 100), pct


# ---- data ----
def check_rows(root, days=DEV_DAYS):
    """Desk VERIFY logging-set rows on development `days`, ts < CUT, oldest first: dicts t, day, address, symbol,
    sight (the row's first_seen, else its ts, unix s), qliq, s1, liq. Reads tasks.csv only."""
    out = []
    for d in days:
        if d not in DEV_DAYS:
            raise ValueError(f"not a development day: {d}")
        for r in replay._read(Path(root) / f"data/daily/{d}/tasks.csv"):
            if not replay.past_gate(r):
                continue
            t = bt._ts(r["ts"])
            if t >= CUT:
                continue
            kv = _kv(r["detail"])
            out.append({"t": t, "day": d, "address": r["address"], "symbol": r["symbol"],
                        "sight": bt._sight_s(kv.get("first_seen") or r["ts"]), "qliq": replay._num(kv.get("qliq")),
                        "s1": replay._num(kv.get("s1")), "liq": replay._num(kv.get("liq"))})
    out.sort(key=lambda x: x["t"])
    return out


def load_lines(root, prices=False, days=DEV_DAYS):
    """A backtest.Candles (cut at CUT, match QUALIFIED) over the development days' candle files. Each line gets
    "starts" (candle start times < CUT). prices=False (--count): every candle list is dropped as its line is loaded,
    so only metadata and start times stay."""
    cs = bt.Candles([], CUT, QUALIFIED)
    for p in bt.candle_paths(root, set(days)):
        for x in cdl.read(p)[1]:
            raw = x.pop("candles") or []
            x["starts"] = [int(c[0]) for c in raw if int(c[0]) < CUT]
            if prices:
                x["candles"] = raw
            cs.lines.setdefault(x["address"], []).append(x)
    return cs


def fill_of(line, t):
    """(fill time or None, no_data): the first candle start on the line at or after t, less than FILL_WAIT_S after it
    and before min(line end, CUT) (the same candle backtest.simulate() opens with)."""
    if line is None or not line.get("starts"):
        return None, True
    end = min(line["end"], CUT)
    first = next((s for s in line["starts"] if s >= t), None)
    if first is None or first >= end or first - t >= FILL_WAIT_S:
        return None, False
    return first, False


def covered(line, fill):
    return min(line["end"], CUT) >= fill + MAX_HOLD_S + FILL_WAIT_S


STAGES = ("rows", "qliq", "s1", "age_ok", "asset", "match")
OUT_KEYS = ("entries", "no_data", "no_fill", "fills", "off_grid", "covered", "fallback")


def select(rows, cs):
    """The entry rule on check rows (cumulative funnel), the frozen entries and every count the spec reports.
    Reads line metadata and candle start times only."""
    by_day = {d: dict.fromkeys(STAGES + ("age_missing", "age_out", "asset_skip", "match_skip"), 0) for d in DEV_DAYS}
    by_cls = {c: dict.fromkeys(STAGES + ("age_missing", "age_out", "asset_skip", "match_skip"), 0) for c in CLASSES}
    entries, eligible = {}, {}
    for r in rows:
        a, t, d = r["address"], r["t"], r["day"]
        line, fb = cs.pick(a, t, r["sight"])
        cls = line["match"] if line and line.get("pool") else "none"
        info = dict(r, cls=cls, line=line, fallback=fb)
        ok_q = r["qliq"] is not None and r["qliq"] >= MIN_QLIQ
        ok_s = ok_q and r["s1"] is not None and r["s1"] > 0
        created = line.get("pool_created") if line and line.get("pool") else None
        age = (t - bt._ts(created)) / 3600 if created else None
        missing = ok_s and age is None
        ok_age = ok_s and age is not None and AGE_H[0] <= age <= AGE_H[1]
        ok_asset = asset_kind(r["symbol"], None, a) == ""
        ok_match = cls in QUALIFIED
        stage = ["rows"] + (["qliq"] if ok_q else []) + (["s1"] if ok_s else [])
        if ok_age:
            stage.append("age_ok")
            if ok_asset:
                stage.append("asset")
                if ok_match:
                    stage.append("match")
        for tab, k in ((by_day, d), (by_cls, cls)):
            for s in stage:
                tab[k][s] += 1
            tab[k]["age_missing"] += int(missing)
            tab[k]["age_out"] += int(ok_s and age is not None and not ok_age)
            tab[k]["asset_skip"] += int(ok_age and not ok_asset)
            tab[k]["match_skip"] += int(ok_age and ok_asset and not ok_match)
        if "match" in stage and a not in entries:
            entries[a] = info
        if ok_s and (ok_age or missing) and ok_asset and ok_match and a not in eligible:
            eligible[a] = dict(info, age_missing=missing)
    out_day = {d: dict.fromkeys(OUT_KEYS, 0) for d in DEV_DAYS}
    out_cls = {c: dict.fromkeys(OUT_KEYS, 0) for c in QUALIFIED}
    for e in entries.values():
        fill, nodata = fill_of(e["line"], e["t"])
        e["fill"] = fill
        e["status"] = ("no_data" if nodata else "no_fill" if fill is None else "off_grid" if fill % GRID_S
                       else "covered" if covered(e["line"], fill) else "no_coverage")
        for tab, k in ((out_day, e["day"]), (out_cls, e["cls"])):
            tab[k]["entries"] += 1
            tab[k]["fallback"] += int(e["fallback"])
            if nodata:
                tab[k]["no_data"] += 1
            elif fill is None:
                tab[k]["no_fill"] += 1
            else:
                tab[k]["fills"] += 1
                tab[k]["off_grid"] += int(fill % GRID_S != 0)
                tab[k]["covered"] += int(e["status"] == "covered")
    # the 10% park rule: otherwise-eligible = addresses whose first row passing every filter but the pool-age range
    # (a missing age passes here) has a covered fill; skipped = of those, the ones with no covered entry whose first
    # such row had a missing pool age (the owner accepted this denominator, 2026-12-03)
    elig_cov = skipped = 0
    for a, e in eligible.items():
        fill, _ = fill_of(e["line"], e["t"])
        if fill is None or not covered(e["line"], fill):
            continue
        elig_cov += 1
        if e["age_missing"] and not (a in entries and entries[a]["status"] == "covered"):
            skipped += 1
    return {"rows": len(rows), "by_day": by_day, "by_cls": by_cls, "out_day": out_day, "out_cls": out_cls,
            "entries": entries, "elig_cov": elig_cov, "skipped_missing": skipped,
            "missing_pct": 100 * skipped / elig_cov if elig_cov else 0.0}


def count(root):
    """Step 0 (--count): tasks.csv and candle start times only."""
    c = select(check_rows(root), load_lines(root, prices=False))
    c["files"] = [p.name for p in bt.candle_paths(root, set(DEV_DAYS))]
    return c


# ---- the simulation ----
def close_only(candles, entry_t):
    """The backtest.py:846 transform: every candle starting after the entry becomes open = high = low = close."""
    return [[c[0], c[4], c[4], c[4], c[4], c[5]] if c[0] > entry_t else c for c in candles]


def silence_of(starts, stamp):
    """Seconds of silence before a timed exit at `stamp`: 0 when a candle starts at the stamp (a trade at the stamp,
    its open is the sale price); else the stamp minus the end (start + 300 s) of the last candle that ended at or
    before it."""
    if stamp in starts:
        return 0
    ends = [s + GRID_S for s in starts if s + GRID_S <= stamp]
    if not ends:
        raise Bug(f"no candle ended at or before the timed exit at {bt._iso(stamp)}")
    return stamp - max(ends)


def value(r, starts):
    """The verdict-path and last-close values of one closed trade: each sale gets silence_s (timed exits only) and
    zeroed (silence over 6 h: that sale's proceeds are 0, so its pnl is minus its cost share)."""
    total_v = 0.0
    for s in r["sells"]:
        s["silence_s"] = silence_of(starts, s["t"]) if s["rule"] in TIMED else None
        s["zeroed"] = s["silence_s"] is not None and s["silence_s"] > SILENCE_ZERO_S
        s["pnl_verdict"] = s["pnl"] - s["qty"] * s["fill"] if s["zeroed"] else s["pnl"]
        total_v += s["pnl_verdict"]
    last = r["sells"][-1]
    return dict(r, pnl_last_close=r["pnl"], pnl_verdict=total_v, zeroed=any(s["zeroed"] for s in r["sells"]),
                exit_silence_s=last["silence_s"], hold_h=(r["exit_t"] - r["entry_t"]) / 3600)


def simulate_entries(entries, logs, cs, sim=bt.simulate):
    """{address: {book: {path: trade}}} for every covered entry, R, H1 and H2 on both paths, through backtest.simulate()
    at the frozen fill. Stops (Bug) on an off-grid fill, a pending trade, or a fill that differs from the frozen one."""
    off = [a for a, e in entries.items() if e["status"] == "off_grid"]
    if off:
        raise Bug(f"off-grid fill (not a multiple of {GRID_S} s) for {len(off)} entr(y/ies), first {off[0]}")
    out = {}
    for a in sorted(a for a, e in entries.items() if e["status"] == "covered"):
        e = entries[a]
        candles, match, end = cs.get(a, e["t"], e["sight"])
        if cs.line(a, e["t"], e["sight"]) is not e["line"] or match != e["cls"] or not candles:
            raise Bug(f"{a}: the candle line differs from the frozen entry's")
        starts = [c[0] for c in candles]
        kw = dict(qliq=e["qliq"], liq=e["liq"],
                  qliq_at=lambda t0, t1, a=a: logs.asof(t1).last(a, "qliq", after=t0),
                  liq_at=lambda t1, a=a, t=e["t"]: logs.asof(t1).last(a, "liq", after=t))
        out[a] = {}
        for book in BOOKS:
            out[a][book] = {}
            for path in PATHS:
                cc = candles if path == "normal" else close_only(candles, e["fill"])
                r = sim(cc, end, e["t"], EXITS[book], TICKET_USD, Fees(), **kw)
                if r.get("status") == "pending":
                    raise Bug(f"{a} {book} {path}: a trade is still pending")
                if r.get("status") != "closed" or r.get("entry_t") != e["fill"]:
                    raise Bug(f"{a} {book} {path}: status {r.get('status')} entry {r.get('entry_t')}, frozen fill "
                              f"{e['fill']}")
                out[a][book][path] = value(r, starts)
    return out


# ---- the verdict ----
def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _without_top2(xs):
    return sorted(xs)[:-2] if len(xs) > 2 else []


def kill_tests(h, r):
    """The four kill tests on one path; h and r are per-entry nets in the same entry order. True = the kill holds."""
    diffs = [x - y for x, y in zip(h, r)]
    nums = {"own_mean": _mean(h), "own_mean_wo_top2": _mean(_without_top2(h)), "paired_mean": _mean(diffs),
            "paired_mean_wo_top2": _mean(_without_top2(diffs))}
    return {k: {"value": v, "kill": v is None or v <= 0} for k, v in nums.items()}


def verdict(trades, missing_pct, key="pnl_verdict"):
    """Per hypothesis, in the spec's order: (0) under MIN_PAIRED paired closed fills = parked; (1) killed if any kill
    test holds on the normal OR the close-only path; (2) else survives, unless missing-pool-age skips exceed 10% of
    otherwise-eligible entries: then parked."""
    out = {}
    for h in HYPS:
        paired = [a for a in sorted(trades) if all(trades[a][b][p]["status"] == "closed"
                                                   for b in ("R", h) for p in PATHS)]
        res = {"paired": len(paired), "tests": {}}
        if len(paired) < MIN_PAIRED:
            res.update(verdict="parked", why=f"under {MIN_PAIRED} paired closed fills ({len(paired)})")
            out[h] = res
            continue
        for p in PATHS:
            res["tests"][p] = kill_tests([trades[a][h][p][key] for a in paired], [trades[a]["R"][p][key] for a in paired])
        kills = [f"{p}: {k}" for p in PATHS for k, v in res["tests"][p].items() if v["kill"]]
        if kills:
            res.update(verdict="killed", why="; ".join(kills))
        elif missing_pct > MISSING_PARK_PCT:
            res.update(verdict="parked", why=f"would survive, but missing-pool-age skips {missing_pct:.1f}% > "
                                             f"{MISSING_PARK_PCT}% of otherwise-eligible entries")
        else:
            res.update(verdict="survives", why="no kill test holds on either path")
        out[h] = res
    return out


def no_bite(trades):
    """H1 no-bite line (an inference, not a test): H1's closed entries still holding at the 48 h cap (final sale
    max_hold, silence-zeroed ones included), per path; under 10% on both paths = the long form follows H1-short."""
    per = {}
    for p in PATHS:
        closed = [trades[a]["H1"][p] for a in trades if trades[a]["H1"][p]["status"] == "closed"]
        n = sum(x["exit_rule"] == "max_hold" for x in closed)
        per[p] = {"holding_at_cap": n, "closed": len(closed), "pct": 100 * n / len(closed) if closed else None}
    follows = all(v["pct"] is not None and v["pct"] < NO_BITE_PCT for v in per.values())
    return dict(per, line=("under 10%: the 7-14 day long form's verdict follows H1-short's" if follows else
                           "10% or more: the 7-14 day long form stays parked"))


def reported(trades, sel):
    """Reported, never the verdict."""
    rep = {"exit_mix": {}, "median_hold_h": {}, "zeroed": {}, "timed_1_6h": {}}
    for b in BOOKS:
        for p in PATHS:
            xs = [trades[a][b][p] for a in trades]
            k = f"{b} {p}"
            rep["exit_mix"][k] = dict(Counter(x["exit_rule"] for x in xs))
            rep["median_hold_h"][k] = statistics.median([x["hold_h"] for x in xs]) if xs else None
            rep["zeroed"][k] = sum(x["zeroed"] for x in xs)
            rep["timed_1_6h"][k] = {r: sum(x["exit_rule"] == r and x["exit_silence_s"] is not None
                                           and SILENCE_REPORT_S[0] <= x["exit_silence_s"] <= SILENCE_REPORT_S[1]
                                           for x in xs) for r in TIMED}
    st = Counter(e["status"] for e in sel["entries"].values())
    rep["entries"] = dict(st)
    rep["entries_per_day"] = {d: sel["out_day"][d]["entries"] for d in DEV_DAYS}
    rep["covered_per_day"] = {d: sel["out_day"][d]["covered"] for d in DEV_DAYS}
    rep["missing_pool_age_by_class"] = {c: sel["by_cls"][c]["age_missing"] for c in CLASSES}
    rep["match_class_skips"] = {c: sel["by_cls"][c]["match_skip"] for c in CLASSES}
    rep["asset_skips"] = sum(sel["by_cls"][c]["asset_skip"] for c in CLASSES)
    rep["sight_fallback"] = sum(e["fallback"] for e in sel["entries"].values() if e["status"] == "covered")
    rep["park_rule"] = {"otherwise_eligible": sel["elig_cov"], "skipped_missing": sel["skipped_missing"],
                        "pct": sel["missing_pct"]}
    return rep


def evaluate(sel, trades):
    v = verdict(trades, sel["missing_pct"])
    lc = verdict(trades, sel["missing_pct"], key="pnl_last_close")
    flips = {h: f"{v[h]['verdict']} -> {lc[h]['verdict']}" for h in HYPS if v[h]["verdict"] != lc[h]["verdict"]}
    return {"verdict": v, "last_close": lc, "last_close_flips": flips, "no_bite": no_bite(trades),
            "reported": reported(trades, sel)}


# ---- the run gate (as tools/bl39.py) ----
def sha256(path):
    """The only read of a file before the gate passes: raw bytes into the hash, nothing parsed."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tool_sha():
    return sha256(Path(__file__).resolve())


TOOL_PIN = re.compile(r"tools/bl52\.py sha256 ([0-9a-f]{12,64})\b")
SPEC_PIN = re.compile(r"spec sha256 ([0-9a-f]{12,64})\b")


def approval_rows(root):
    """docs/DECISIONS.md table rows whose card cell is BL-52, whose decision cell starts with "run approved" (case
    ignored) and which are marked "(the owner)"."""
    p = Path(root) / DECISIONS
    if not p.exists():
        return []
    out = []
    for line in p.read_text().splitlines():
        cells = [c.strip() for c in line.split("|")]
        if len(cells) >= 5 and cells[2] == "BL-52" and cells[3].lower().startswith("run approved") \
                and "(the owner)" in line:
            out.append(line)
    return out


def pin_refusal(row, tool, spec):
    """"" when the row's decision cell names "tools/bl52.py sha256 <12+ hex>" and "spec sha256 <12+ hex>" that prefix
    the current tool's and spec's sha256, else why not."""
    cells = [c.strip() for c in row.split("|")]
    text = cells[3] if len(cells) > 3 else row
    tools, specs = TOOL_PIN.findall(text), SPEC_PIN.findall(text)
    if not any(tool.startswith(x) for x in tools):
        return (f"the approval row names tools/bl52.py sha256 {', '.join(x[:12] for x in tools) or 'none'}, the tool "
                f"is {tool[:12]}")
    if not any(spec.startswith(x) for x in specs):
        return f"the approval row names spec sha256 {', '.join(x[:12] for x in specs) or 'none'}, the spec is {spec[:12]}"
    return ""


def result_dir(root):
    return Path(root) / RESULTS / NAME


def attempt_path(root):
    return Path(root) / RESULTS / f"{NAME}.attempt.json"


def refusal(root):
    """"" when THE run may start, else the first failing step: 1 the spec file exists and hashes to the freeze; 2 a
    DECISIONS BL-52 row "run approved ... (the owner)"; 3 that row names the current tool's and spec's sha256 (12+ hex
    each); 4 no result folder; 5 no attempt record (an aborted attempt is a rerun, its own story). Only the spec and
    this tool are hashed and DECISIONS read; no data file is opened and nothing is created (test, open() spy)."""
    root = Path(root)
    p = root / SPEC
    if not p.exists():
        return f"refused: {SPEC} missing"
    spec = sha256(p)
    if spec != SPEC_SHA256:
        return f"refused: {SPEC} sha256 {spec[:12]} is not the frozen {SPEC_SHA256[:12]}"
    rows = approval_rows(root)
    if not rows:
        return "refused: no docs/DECISIONS.md BL-52 row starting 'run approved' marked (the owner)"
    tool = tool_sha()
    why = [pin_refusal(r, tool, spec) for r in rows]
    if all(why):
        return "refused: pin: " + why[0]
    if result_dir(root).exists():
        return f"refused: {result_dir(root).relative_to(root)} exists: the screen runs once"
    if attempt_path(root).exists():
        return (f"refused: an aborted attempt exists ({attempt_path(root).relative_to(root)}, no result folder): a "
                "retry is a rerun, its own story")
    return ""


def _git_head(root):
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def write_attempt(root, now, row):
    """Created once (mode "x") after the gate and before the first data read; it stays after the run."""
    p = attempt_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    rec = {"spec": SPEC, "spec_sha256": sha256(Path(root) / SPEC), "tool": TOOL, "tool_sha256": tool_sha(),
           "git_head": _git_head(root), "started_at": bt._iso(now), "approval_row": row}
    with open(p, "x") as fh:
        fh.write(json.dumps(rec, indent=1) + "\n")
    return rec


SALE_FIELDS = ("address", "symbol", "entry_day", "fill_t", "book", "path", "rule", "t", "price", "qty", "fill",
               "pct", "qliq_src", "pnl_last_close", "silence_s", "zeroed", "pnl_verdict")


def write_result(root, summary, trades, entries):
    """summary.json and sales.csv (every sale leg), written once: the folder is made without exist_ok."""
    d = result_dir(root)
    d.parent.mkdir(parents=True, exist_ok=True)
    d.mkdir()
    (d / "summary.json").write_text(json.dumps(summary, indent=1, default=str) + "\n")
    with (d / "sales.csv").open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(SALE_FIELDS)
        for a in sorted(trades):
            e = entries[a]
            for b in BOOKS:
                for p in PATHS:
                    for s in trades[a][b][p]["sells"]:
                        w.writerow([a, e["symbol"], e["day"], bt._iso(e["fill"]), b, p, s["rule"], bt._iso(s["t"]),
                                    s["price"], s["qty"], s["fill"], s["pct"], s["qliq_src"], s["pnl"],
                                    "" if s["silence_s"] is None else s["silence_s"], int(s["zeroed"]),
                                    s["pnl_verdict"]])
    return d


def run(root=ROOT, now=None, sim=bt.simulate):
    """THE run, once: the gate, the attempt record, then the data; the result is written before it is returned."""
    why = refusal(root)
    if why:
        raise Refused(why)
    root = Path(root)
    now = now or int(datetime.now(timezone.utc).timestamp())
    tool, spec = tool_sha(), sha256(root / SPEC)
    row = next(r for r in approval_rows(root) if not pin_refusal(r, tool, spec))
    rec = write_attempt(root, now, row)
    rows = check_rows(root)
    cs = load_lines(root, prices=True)
    logs = bt.Logs(root, DEV_DAYS, CUT)
    sel = select(rows, cs)
    trades = simulate_entries(sel["entries"], logs, cs, sim)
    ev = evaluate(sel, trades)
    summary = dict(ev, name=NAME, spec=SPEC, spec_sha256=spec, tool=TOOL, tool_sha256=tool, git_head=rec["git_head"],
                   ran_at=bt._iso(now), approval_row=row, attempt=str(attempt_path(root).relative_to(root)),
                   counts={"rows": sel["rows"], "by_day": sel["by_day"], "by_cls": sel["by_cls"],
                           "out_day": sel["out_day"], "out_cls": sel["out_cls"]})
    write_result(root, summary, trades, sel["entries"])
    return summary


def check(root=ROOT):
    """Hashes and the gate only; no data file is opened."""
    root = Path(root)
    p = root / SPEC
    return {"spec": SPEC, "spec_sha256": sha256(p) if p.exists() else None, "frozen": SPEC_SHA256, "tool": TOOL,
            "tool_sha256": tool_sha(), "result_dir_exists": result_dir(root).exists(),
            "attempt_exists": attempt_path(root).exists(), "run_now": refusal(root) or "allowed"}


# ---- output ----
def _table(head, rows):
    w = [max(len(str(r[i])) for r in [head] + rows) for i in range(len(head))]
    fmt = lambda r: "| " + " | ".join(str(x).rjust(w[i]) if i else str(x).ljust(w[i]) for i, x in enumerate(r)) + " |"
    return "\n".join([fmt(head), "|" + "|".join("-" * (x + 2) for x in w) + "|"] + [fmt(r) for r in rows])


STAGE_LABEL = {"rows": "check rows", "qliq": "qliq>=10k", "s1": "s1>0", "age_ok": "pool age 0.25-48h",
               "asset": "asset ok", "match": "match ok"}


def render(c):
    out = [f"BL-52 counts-only gate (development days {DEV_DAYS[0]} .. {DEV_DAYS[-1]}, cut 2026-11-08T00:00Z; "
           f"tasks.csv check rows and candle start times only)",
           "candle files: " + " ".join(c["files"]), ""]
    head = ["day"] + [STAGE_LABEL[s] for s in STAGES] + ["missing pool age"]
    rows = [[d] + [c["by_day"][d][s] for s in STAGES] + [c["by_day"][d]["age_missing"]] for d in DEV_DAYS]
    rows.append(["total"] + [sum(c["by_day"][d][s] for d in DEV_DAYS) for s in STAGES + ("age_missing",)])
    out += ["Check rows surviving each filter (cumulative, rows):", _table(head, rows), ""]
    head = ["match class"] + [STAGE_LABEL[s] for s in STAGES] + ["missing pool age"]
    rows = [[k] + [c["by_cls"][k][s] for s in STAGES] + [c["by_cls"][k]["age_missing"]] for k in CLASSES]
    out += ["Same, by match class of the row's own line (missing pool age counted after s1>0):", _table(head, rows), ""]
    lab = ["entries (addresses)", "no_data", "no_fill", "fills", "off-grid fills", "covered fills", "sight_fallback"]
    rows = [[d] + [c["out_day"][d][k] for k in OUT_KEYS] for d in DEV_DAYS]
    rows.append(["total"] + [sum(c["out_day"][d][k] for d in DEV_DAYS) for k in OUT_KEYS])
    out += ["Entries (first row per address passing every filter), by the entry row's day:", _table(["day"] + lab, rows),
            ""]
    rows = [[k] + [c["out_cls"][k][x] for x in OUT_KEYS] for k in QUALIFIED]
    out += ["Entries by match class:", _table(["match class"] + lab, rows), ""]
    tot = sum(c["out_day"][d]["covered"] for d in DEV_DAYS)
    out += [f"10% park rule: otherwise-eligible addresses with a covered fill {c['elig_cov']}; skipped for missing pool "
            f"age {c['skipped_missing']} ({c['missing_pct']:.1f}%)",
            f"covered fills: {tot} ({'>= 30: wait for the owner' + chr(39) + 's build' if tot >= 30 else 'under 30: park'})"]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m tools.bl52", description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--count", action="store_true", help="step 0: the counts-only gate")
    g.add_argument("--check", action="store_true", help="hashes and the run gate only")
    g.add_argument("--run", action="store_true", help="THE run, once (needs the owner's DECISIONS row)")
    ap.add_argument("--root", type=Path, default=ROOT)
    a = ap.parse_args(argv)
    if a.count:
        print(render(count(a.root)))
        return 0
    if a.check:
        print(json.dumps(check(a.root), indent=1))
        return 0
    try:
        s = run(a.root)
    except Refused as e:
        print(str(e), file=sys.stderr)
        return 2
    except Bug as e:
        print(f"stopped as a bug: {e}", file=sys.stderr)
        return 3
    print(json.dumps({k: s[k] for k in ("verdict", "last_close_flips", "no_bite", "reported")}, indent=1, default=str))
    print(f"result: {result_dir(a.root)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
