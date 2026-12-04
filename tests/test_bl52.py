"""BL-52 exit screen (tools/bl52.py): fixtures only, hand-built files in temp dirs; no real data file is read."""
import hashlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import config
from tools import backtest as bt
from tools import bl52 as S
from tools import candles as cdl

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-11-02"
D0 = bt._ts(f"{DAY}T00:00:00Z")
BACKTEST_SHA = "70c1322ff7ab9ce7bbc4f04fab34a270cd9c496843f26f7378dedd29f51f5d3f"
HEADER = "ts,book,stage,symbol,address,action,reason,detail\n"


def addr(i):
    return "0x%040x" % (i + 1)


def flat(f, n, p=1.0):
    return [[f + 300 * k, p, p, p, p, 1.0] for k in range(n)]


class World:
    """tokens: dicts address, symbol, day, rows [(t, qliq, s1, liq)], line {match, pool, pool_created, start, end,
    candles, sight_ts}; extra_rows: later verify rows [(address, t, qliq, liq)]."""

    def __init__(self):
        self.tokens, self.extra = [], []

    def token(self, i, hour=1, candles=None, created_h=2.0, match="single", qliq=20000, s1=5, liq=100000,
              symbol=None, end_h=49, row_off=193, day=DAY, pool=True):
        d0 = bt._ts(f"{day}T00:00:00Z")
        t = d0 + hour * 3600 + row_off
        f = d0 + hour * 3600 + 300
        cs = flat(f, 12) if candles is None else candles(f)
        line = {"address": addr(i), "symbol": symbol or f"TOK{i}", "sight_ts": bt._iso(t),
                "pool": f"0xpool{i}" if pool else None, "match": match,
                "pool_created": bt._iso(t - int(created_h * 3600)) if created_h is not None else None,
                "start": t // 300 * 300, "end": f + int(end_h * 3600), "candles": cs}
        self.tokens.append({"address": addr(i), "symbol": line["symbol"], "day": day,
                            "rows": [(t, qliq, s1, liq)], "line": line, "fill": f})
        return self.tokens[-1]

    def write(self, root):
        root = Path(root)
        by_day, lines = {}, {}
        for tk in self.tokens:
            for t, q, s1, lq in tk["rows"]:
                by_day.setdefault(tk["day"], []).append((t, tk, q, s1, lq))
            lines.setdefault(tk["day"], []).append(tk["line"])
        for a, t, q, lq in self.extra:
            tk = next(x for x in self.tokens if x["address"] == a)
            by_day.setdefault(bt._iso(t)[:10], []).append((t, tk, q, 5, lq))
        for d, rows in by_day.items():
            p = root / f"data/daily/{d}/tasks.csv"
            p.parent.mkdir(parents=True, exist_ok=True)
            body = HEADER
            for t, tk, q, s1, lq in sorted(rows, key=lambda x: x[0]):
                fs = tk.get("first_seen", tk["line"]["sight_ts"])
                body += (f"{bt._iso(t)},desk,VERIFY,{tk['symbol']},{tk['address']},WATCH,goplus_not_ready,"
                         f"first_seen={fs} checks=1 b1=3 s1={s1} b24=9 s24=9 liq={lq} dex=uniswap:v3 qliq={q}\n")
            p.write_text(body)
        for d, ls in lines.items():
            cdl.write(root / cdl.DIR / f"{d}.open.jsonl.gz", {"day": d}, ls)
        return root


def make_root(w, decisions=None, spec=True):
    r = Path(tempfile.mkdtemp())
    w.write(r)
    if spec:
        (r / S.SPEC).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / S.SPEC, r / S.SPEC)
    if decisions is not None:
        (r / S.DECISIONS).parent.mkdir(parents=True, exist_ok=True)
        (r / S.DECISIONS).write_text("| date | card | decision | why | rejected |\n|---|---|---|---|---|\n" + decisions)
    return r


def approval_row(tool=None, spec=None, owner=True):
    tool = tool or S.tool_sha()[:12]
    spec = spec or S.SPEC_SHA256[:12]
    return (f"| 2026-12-05 | BL-52 | run approved, tools/bl52.py sha256 {tool}, spec sha256 {spec}, once"
            f"{' (the owner)' if owner else ''} | x | y |\n")


class OpenSpy:
    """Logs every builtins.open / io.open (path, order); data = tasks.csv, outcomes.csv and candle files."""

    def __init__(self):
        self.seen = []
        self.real = open

    def open(self, file, *a, **k):
        self.seen.append(str(file))
        return self.real(file, *a, **k)

    def data_reads(self):
        return [p for p in self.seen if p.endswith(("tasks.csv", "outcomes.csv", ".jsonl.gz"))]

    def __enter__(self):
        self.patches = [mock.patch("builtins.open", self.open), mock.patch("io.open", self.open)]
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


def tree(p):
    return sorted(str(x.relative_to(p)) for x in Path(p).rglob("*")) if Path(p).exists() else []


def sim_world(w):
    """(select(), simulate_entries()) on a fixture world, one Candles object for both (as run())."""
    r = make_root(w)
    try:
        cs = S.load_lines(r, prices=True)
        sel = S.select(S.check_rows(r), cs)
        return sel, S.simulate_entries(sel["entries"], bt.Logs(r, S.DEV_DAYS, S.CUT), cs)
    finally:
        shutil.rmtree(r)


class Pins(unittest.TestCase):
    def test_backtest_py_unchanged(self):
        """tools/backtest.py stays byte for byte the tool of BL-34's run (70c1322ff7ab), so BL-34's outputs cannot move."""
        self.assertEqual(hashlib.sha256((ROOT / "tools/backtest.py").read_bytes()).hexdigest(), BACKTEST_SHA)

    def test_bl52_never_patches_backtest(self):
        src = (ROOT / S.TOOL).read_text()
        self.assertNotRegex(src, r"\bbt\.[A-Za-z_]+\s*=[^=]")
        self.assertNotIn("setattr(bt", src)

    def test_spec_frozen_verbatim(self):
        raw = (ROOT / S.SPEC).read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), S.SPEC_SHA256)
        text = raw.decode()
        self.assertTrue(text.startswith("# BL-52 bl52-exit-screen-v1.2\n"))
        self.assertIn("silence = the exit stamp minus the end of the last candle that ended at or before the stamp; a "
                      "candle starting at the stamp is a trade at the stamp (silence 0, its open is the sale price); "
                      "silence over 6 h = valued at 0 on the verdict path; the last-close value is reported.", text)
        self.assertNotIn("is not a trade before it", text)
        self.assertTrue(text.endswith("v1.2 applies all 8 fixes; one wording change before the freeze (silence edge, "
                                      "the owner, 2026-12-03).\n"))

    def test_core_never_imports_bl52(self):
        for p in (ROOT / "core").glob("*.py"):
            self.assertNotIn("bl52", p.read_text(), p.name)

    def test_r_is_todays_exits(self):
        e = config.EXIT
        r = S.EXITS["R"]
        for k in ("hard_stop_pct", "trail_pct", "time_stop_min", "time_stop_min_pct", "liq_drop_pct"):
            self.assertEqual(r[k], e[k], k)
        self.assertEqual([tuple(x) for x in r["ladder"]], list(e["ladder"]))
        self.assertEqual(r["max_hold_h"], 48)

    def test_h1_is_r_without_time_stop_and_h2(self):
        h1 = dict(S.EXITS["H1"])
        self.assertIsNone(h1.pop("time_stop_min"))
        self.assertIsNone(h1.pop("time_stop_min_pct"))
        r = {k: v for k, v in S.EXITS["R"].items() if not k.startswith("time_stop")}
        self.assertEqual(h1, r)
        h2 = S.EXITS["H2"]
        self.assertEqual(h2["ladder"], [[100, 0.5]])
        self.assertIsNone(h2["time_stop_min"])
        self.assertEqual((h2["trail_pct"], h2["hard_stop_pct"], h2["liq_drop_pct"], h2["max_hold_h"]), (25, -25, 40, 48))


class Fees(unittest.TestCase):
    def test_three_plus_one_plus_impact(self):
        f = S.Fees()
        px, pct = f.buy(1.0, 5.0, 10_000)
        self.assertAlmostEqual(pct, 3 + 1 + 100 * 5 / 10_000)
        self.assertAlmostEqual(px, 1.0405)
        px, pct = f.sell(2.0, 2.5, 50_000)
        self.assertAlmostEqual(pct, 3 + 1 + 100 * 5 / 50_000)
        self.assertAlmostEqual(f.sell(1.0, 1.0, 0)[1], 100.0)  # capped at 100%

    def test_sale_at_last_logged_depth_after_entry_else_entry_depth(self):
        w = World()
        tk = w.token(0, candles=lambda f: flat(f, 12))
        w.extra.append((tk["address"], tk["fill"] + 1200, 40_000, 100_000))  # a later check row, after the fill
        w.token(1, hour=3)
        sel, tr = sim_world(w)
        s0 = tr[addr(0)]["R"]["normal"]["sells"][-1]
        self.assertEqual(s0["qliq_src"], "exit")
        self.assertAlmostEqual(s0["pct"], 3 + 1 + 100 * s0["qty"] * s0["price"] / 40_000)
        s1 = tr[addr(1)]["R"]["normal"]["sells"][-1]
        self.assertEqual(s1["qliq_src"], "entry")
        self.assertAlmostEqual(s1["pct"], 3 + 1 + 100 * s1["qty"] * s1["price"] / 20_000)
        b = tr[addr(1)]["R"]["normal"]
        self.assertAlmostEqual(b["entry_pct"], 3 + 1 + 100 * 5 / 20_000)


class Entries(unittest.TestCase):
    def test_same_entries_for_all_three(self):
        w = World()
        for i in range(6):
            w.token(i, hour=1 + i, candles=lambda f: flat(f, 20, 1.0) + [[f + 6000, 1.5, 2.2, 1.4, 1.6, 1.0]])
        sel, tr = sim_world(w)
        self.assertEqual(len(tr), 6)
        for a, books in tr.items():
            fills = {books[b][p]["entry_t"] for b in S.BOOKS for p in S.PATHS}
            self.assertEqual(fills, {sel["entries"][a]["fill"]})
            self.assertEqual(set(books), set(S.BOOKS))

    def test_first_row_passing_every_filter_and_filters(self):
        w = World()
        tk = w.token(0, qliq=5_000)  # first row fails qliq
        t2 = tk["rows"][0][0] + 1800
        tk["rows"].append((t2, 20_000, 5, 100_000))
        w.token(1, s1=0)
        w.token(2, created_h=60)  # pool age out of range
        w.token(3, created_h=None, match="exact")  # missing pool age
        w.token(4, symbol="USDZ")  # stable
        w.token(5, symbol="cbETH")  # wrapped by name
        w.token(6, match="guess")
        w.token(7, created_h=0.2)  # too young
        r = make_root(w)
        try:
            sel = S.select(S.check_rows(r), S.load_lines(r))
        finally:
            shutil.rmtree(r)
        self.assertEqual(sorted(sel["entries"]), [addr(0)])
        self.assertEqual(sel["entries"][addr(0)]["t"], t2)
        self.assertEqual(sel["by_cls"]["exact"]["age_missing"], 1)
        self.assertEqual(sum(sel["by_cls"][c]["asset_skip"] for c in S.CLASSES), 2)
        self.assertEqual(sel["by_cls"]["guess"]["match_skip"], 1)

    def test_no_fill_and_no_coverage_counted(self):
        w = World()
        w.token(0, candles=lambda f: flat(f + 300, 12))  # first candle 407 s after the row: no_fill
        w.token(1, end_h=47)  # line ends before fill + 48 h + 300 s
        w.token(2, end_h=48 + 300 / 3600)  # exactly fill + 48 h + 300 s: covered
        r = make_root(w)
        try:
            sel = S.select(S.check_rows(r), S.load_lines(r))
        finally:
            shutil.rmtree(r)
        st = {a: e["status"] for a, e in sel["entries"].items()}
        self.assertEqual(st, {addr(0): "no_fill", addr(1): "no_coverage", addr(2): "covered"})

    def test_off_grid_fill_stops_the_run(self):
        w = World()
        w.token(0, candles=lambda f: [[f - 50, 1.0, 1.0, 1.0, 1.0, 1.0]] + flat(f + 300, 12))  # fill 57 s after row
        w.token(1, hour=2)
        r = make_root(w)
        try:
            cs = S.load_lines(r, prices=True)
            sel = S.select(S.check_rows(r), cs)
            self.assertEqual(sel["entries"][addr(0)]["status"], "off_grid")
            self.assertEqual(sel["out_day"][DAY]["off_grid"], 1)
            with self.assertRaises(S.Bug):
                S.simulate_entries(sel["entries"], bt.Logs(r, S.DEV_DAYS, S.CUT), cs)
        finally:
            shutil.rmtree(r)

    def test_pending_stops_the_run(self):
        w = World()
        w.token(0)
        r = make_root(w)
        try:
            cs = S.load_lines(r, prices=True)
            sel = S.select(S.check_rows(r), cs)
            pend = lambda *a, **k: {"status": "pending", "entry_t": sel["entries"][addr(0)]["fill"]}
            with self.assertRaises(S.Bug):
                S.simulate_entries(sel["entries"], bt.Logs(r, S.DEV_DAYS, S.CUT), cs, sim=pend)
            other = lambda *a, **k: {"status": "closed", "entry_t": 1, "sells": []}
            with self.assertRaises(S.Bug):  # a fill that differs from the frozen one
                S.simulate_entries(sel["entries"], bt.Logs(r, S.DEV_DAYS, S.CUT), cs, sim=other)
        finally:
            shutil.rmtree(r)

    def test_sight_fallback_uses_latest_covering_line(self):
        w = World()
        tk = w.token(0)
        tk["first_seen"] = bt._iso(tk["rows"][0][0] - 60)  # the row's sighting: no line has it
        r = make_root(w)
        try:
            sel = S.select(S.check_rows(r), S.load_lines(r))
        finally:
            shutil.rmtree(r)
        self.assertTrue(sel["entries"][addr(0)]["fallback"])
        self.assertEqual(sel["out_day"][DAY]["fallback"], 1)


class Exits(unittest.TestCase):
    def test_rungs_fill_at_the_rung_level_033_for_r_05_for_h2(self):
        w = World()
        w.token(0, candles=lambda f: flat(f, 3) + [[f + 900, 1.0, 2.5, 1.0, 1.1, 1.0]] + flat(f + 1200, 20, 1.1))
        sel, tr = sim_world(w)
        r = tr[addr(0)]["R"]["normal"]
        fill = r["entry_fill"]
        orig = S.TICKET_USD / fill
        self.assertEqual(r["sells"][0]["rule"], "ladder_1")
        self.assertAlmostEqual(r["sells"][0]["price"], fill * 1.40)
        self.assertAlmostEqual(r["sells"][0]["qty"], orig * 0.33)
        h2 = tr[addr(0)]["H2"]["normal"]
        self.assertEqual(h2["sells"][0]["rule"], "ladder_1")
        self.assertAlmostEqual(h2["sells"][0]["price"], fill * 2.0)
        self.assertAlmostEqual(h2["sells"][0]["qty"], orig * 0.5)
        h1 = tr[addr(0)]["H1"]["normal"]
        self.assertAlmostEqual(h1["sells"][0]["qty"], orig * 0.33)

    def test_r_time_stop_h1_h2_none(self):
        w = World()
        w.token(0, candles=lambda f: flat(f, 600))
        sel, tr = sim_world(w)
        self.assertEqual(tr[addr(0)]["R"]["normal"]["exit_rule"], "time_stop")
        self.assertEqual(tr[addr(0)]["H1"]["normal"]["exit_rule"], "max_hold")
        self.assertEqual(tr[addr(0)]["H2"]["normal"]["exit_rule"], "max_hold")

    def test_liquidity_pull_identical_in_all_three(self):
        w = World()
        tk = w.token(0, candles=lambda f: flat(f, 600))
        w.extra.append((tk["address"], tk["fill"] + 610, 20_000, 55_000))  # total liquidity -45% after the fill
        sel, tr = sim_world(w)
        for b in S.BOOKS:
            x = tr[addr(0)][b]["normal"]
            self.assertEqual((x["exit_rule"], x["exit_t"]), ("liq_pull", tk["fill"] + 900), b)

    def test_close_only_path(self):
        c = [[0, 1, 2, 0.5, 1.5, 9], [300, 1.5, 3, 0.1, 1.2, 8]]
        self.assertEqual(S.close_only(c, 0), [[0, 1, 2, 0.5, 1.5, 9], [300, 1.2, 1.2, 1.2, 1.2, 8]])
        w = World()  # a wick through the hard stop that closes above it: stopped only on the normal path
        w.token(0, candles=lambda f: flat(f, 2) + [[f + 600, 1.0, 1.0, 0.5, 0.95, 1.0]] + flat(f + 900, 600, 0.95))
        sel, tr = sim_world(w)
        self.assertEqual(tr[addr(0)]["H1"]["normal"]["exit_rule"], "hard_stop")
        self.assertEqual(tr[addr(0)]["H1"]["close_only"]["exit_rule"], "max_hold")


class Silence(unittest.TestCase):
    def test_silence_of(self):
        starts = [0, 300, 600]
        self.assertEqual(S.silence_of(starts, 600), 0)  # a candle starting at the stamp: a trade at the stamp
        self.assertEqual(S.silence_of(starts, 900), 0)  # the last candle ended exactly at the stamp
        self.assertEqual(S.silence_of(starts, 4500), 3600)
        with self.assertRaises(S.Bug):
            S.silence_of([600], 600 - 300)

    def test_candle_at_the_stamp_is_a_trade_silence_zero_open_is_the_price(self):
        w = World()  # H1: trades for 1 h, then nothing until a candle starting exactly at fill + 48 h
        w.token(0, candles=lambda f: flat(f, 12) + [[f + 48 * 3600, 0.9, 0.9, 0.9, 0.9, 1.0]])
        sel, tr = sim_world(w)
        h1 = tr[addr(0)]["H1"]["normal"]
        s = h1["sells"][-1]
        self.assertEqual((s["rule"], s["t"], s["price"]), ("max_hold", sel["entries"][addr(0)]["fill"] + 48 * 3600, 0.9))
        self.assertEqual(s["silence_s"], 0)
        self.assertFalse(s["zeroed"])
        self.assertAlmostEqual(h1["pnl_verdict"], h1["pnl_last_close"])

    def test_over_6h_valued_at_zero_exactly_6h_not(self):
        w = World()
        w.token(0, candles=lambda f: flat(f, 12))  # last candle ends at fill + 1 h: 47 h of silence at the cap
        w.token(1, hour=3, candles=lambda f: flat(f, 12) + [[f + 42 * 3600 - 300, 1.0, 1.0, 1.0, 1.0, 1.0]])  # 6 h
        sel, tr = sim_world(w)
        z = tr[addr(0)]["H1"]["normal"]
        self.assertEqual(z["exit_rule"], "max_hold")
        self.assertEqual(z["sells"][-1]["silence_s"], 47 * 3600)
        self.assertTrue(z["zeroed"])
        self.assertAlmostEqual(z["pnl_verdict"], -S.TICKET_USD)
        self.assertLess(z["pnl_verdict"], z["pnl_last_close"])
        six = tr[addr(1)]["H1"]["normal"]["sells"][-1]
        self.assertEqual(six["silence_s"], 6 * 3600)
        self.assertFalse(six["zeroed"])
        self.assertTrue(tr[addr(0)]["H1"]["close_only"]["zeroed"])  # both paths

    def test_partial_zero_keeps_earlier_rungs(self):
        w = World()  # a rung, then silence to the cap: only the remaining quantity is valued at 0
        w.token(0, candles=lambda f: flat(f, 2) + [[f + 600, 1.0, 1.6, 1.0, 1.3, 1.0]] + flat(f + 900, 3, 1.3))
        sel, tr = sim_world(w)
        h1 = tr[addr(0)]["H1"]["normal"]
        self.assertEqual([s["rule"] for s in h1["sells"]], ["ladder_1", "max_hold"])
        rung, last = h1["sells"]
        self.assertFalse(rung["zeroed"])
        self.assertTrue(last["zeroed"])
        self.assertAlmostEqual(last["pnl_verdict"], -(S.TICKET_USD - S.TICKET_USD * 0.33))
        self.assertAlmostEqual(h1["pnl_verdict"], rung["pnl"] + last["pnl_verdict"])


def mk(v, rule="max_hold", zeroed=False):
    return {"status": "closed", "pnl_verdict": v, "pnl_last_close": v, "exit_rule": rule, "zeroed": zeroed,
            "exit_silence_s": 0, "hold_h": 1.0}


def world_trades(n, r, h1, h2=None, r_co=None, h1_co=None, h2_co=None):
    """n entries; each value = a number or a function of the index."""
    f = lambda x, i: x(i) if callable(x) else x
    out = {}
    for i in range(n):
        out[f"a{i:03d}"] = {
            "R": {"normal": mk(f(r, i)), "close_only": mk(f(r if r_co is None else r_co, i))},
            "H1": {"normal": mk(f(h1, i)), "close_only": mk(f(h1 if h1_co is None else h1_co, i))},
            "H2": {"normal": mk(f(h1 if h2 is None else h2, i)),
                   "close_only": mk(f((h1 if h2 is None else h2) if h2_co is None else h2_co, i))}}
    return out


class Verdict(unittest.TestCase):
    def test_under_30_paired_is_parked_first(self):
        v = S.verdict(world_trades(29, -1.0, -2.0), 0.0)
        self.assertEqual((v["H1"]["verdict"], v["H1"]["paired"]), ("parked", 29))
        self.assertEqual(v["H1"]["tests"], {})

    def test_survives_and_the_10pct_park(self):
        t = world_trades(30, 0.1, 0.5)
        self.assertEqual(S.verdict(t, 10.0)["H1"]["verdict"], "survives")  # exactly 10%: not over
        v = S.verdict(t, 18.9)["H1"]
        self.assertEqual(v["verdict"], "parked")
        self.assertIn("18.9%", v["why"])

    def test_kill_on_the_close_only_path_alone(self):
        v = S.verdict(world_trades(30, 0.1, 0.5, h1_co=-0.2), 0.0)["H1"]
        self.assertEqual(v["verdict"], "killed")
        self.assertFalse(v["tests"]["normal"]["own_mean"]["kill"])
        self.assertTrue(v["tests"]["close_only"]["own_mean"]["kill"])

    def test_each_kill_test(self):
        own_top2 = world_trades(30, -0.5, lambda i: 20.0 if i < 2 else -0.1)  # mean > 0 only from the top 2
        v = S.verdict(own_top2, 0.0)["H1"]["tests"]["normal"]
        self.assertFalse(v["own_mean"]["kill"])
        self.assertTrue(v["own_mean_wo_top2"]["kill"])
        paired = world_trades(30, 1.0, 0.9)  # positive but below R
        self.assertTrue(S.verdict(paired, 0.0)["H1"]["tests"]["normal"]["paired_mean"]["kill"])
        top2 = world_trades(30, 1.0, lambda i: 5.0 if i < 2 else 0.95)  # paired mean > 0 only from the 2 largest
        v = S.verdict(top2, 0.0)["H1"]["tests"]["normal"]
        self.assertFalse(v["paired_mean"]["kill"])
        self.assertTrue(v["paired_mean_wo_top2"]["kill"])
        tiny = world_trades(30, 1.0, 1.0 + 1e-12)  # unrounded: a tiny positive paired mean is not a kill
        v = S.verdict(tiny, 0.0)["H1"]["tests"]["normal"]
        self.assertFalse(v["paired_mean"]["kill"])

    def test_last_close_line_and_flips(self):
        t = world_trades(30, 0.1, 0.5)
        for a in t:
            t[a]["H2"]["normal"]["pnl_verdict"] = -1.0  # zeroed on the verdict path only
        ev = S.verdict(t, 0.0)
        lc = S.verdict(t, 0.0, key="pnl_last_close")
        self.assertEqual((ev["H2"]["verdict"], lc["H2"]["verdict"]), ("killed", "survives"))


class NoBite(unittest.TestCase):
    def test_zeroed_cap_exits_count_as_holding(self):
        t = world_trades(10, 0.1, 0.5)
        for a in t:
            for p in S.PATHS:
                t[a]["H1"][p]["exit_rule"] = "trail"
        first = sorted(t)[0]
        t[first]["H1"]["normal"].update(exit_rule="max_hold", zeroed=True, pnl_verdict=-5.0)
        nb = S.no_bite(t)
        self.assertEqual(nb["normal"]["holding_at_cap"], 1)
        self.assertEqual(nb["normal"]["pct"], 10.0)
        self.assertIn("stays parked", nb["line"])  # 10% or more
        t[first]["H1"]["normal"]["exit_rule"] = "trail"
        self.assertIn("follows", S.no_bite(t)["line"])


class ParkRule(unittest.TestCase):
    def test_missing_pool_age_share(self):
        w = World()
        for i in range(9):
            w.token(i, hour=1 + i)
        w.token(20, hour=12, created_h=None, match="exact")
        w.token(21, hour=13, created_h=None, match="exact", candles=lambda f: flat(f + 300, 3))  # no fill: not counted
        r = make_root(w)
        try:
            sel = S.select(S.check_rows(r), S.load_lines(r))
            self.assertEqual((sel["elig_cov"], sel["skipped_missing"]), (10, 1))
            self.assertEqual(sel["missing_pct"], 10.0)
            w.token(22, hour=14, created_h=None, match="exact")
            shutil.rmtree(r)
            r = make_root(w)
            sel = S.select(S.check_rows(r), S.load_lines(r))
            self.assertEqual((sel["elig_cov"], sel["skipped_missing"]), (11, 2))
            self.assertGreater(sel["missing_pct"], 10)
        finally:
            shutil.rmtree(r)


class Tripwire(list):
    """A candle whose every value but the start time raises when read."""

    def __getitem__(self, i):
        if i != 0:
            raise AssertionError(f"a candle value other than the start time was read (index {i})")
        return list.__getitem__(self, i)

    def __iter__(self):
        raise AssertionError("a candle was iterated")


class CountOnly(unittest.TestCase):
    def test_count_never_touches_a_price_field(self):
        w = World()
        for i in range(4):
            w.token(i, hour=1 + i)
        r = make_root(w)
        real_read = cdl.read

        def read(p):
            meta, lines = real_read(p)
            for x in lines:
                x["candles"] = [Tripwire(c) for c in x["candles"]]
            return meta, lines
        try:
            with mock.patch.object(cdl, "read", read), OpenSpy() as spy:
                c = S.count(r)
                out = S.render(c)
            self.assertEqual(sum(c["out_day"][d]["covered"] for d in S.DEV_DAYS), 4)
            self.assertIn("covered fills: 4", out)
            self.assertFalse([p for p in spy.seen if p.endswith("outcomes.csv")], "count read outcomes.csv")
            cs = S.load_lines(r)
            self.assertTrue(all("candles" not in x for ls in cs.lines.values() for x in ls))
        finally:
            shutil.rmtree(r)

    def test_reads_development_days_only(self):
        w = World()
        w.token(0)
        w.token(1, day="2026-11-08")  # a holdout day: never opened
        r = make_root(w)
        try:
            with OpenSpy() as spy:
                c = S.count(r)
            self.assertFalse([p for p in spy.seen if "2026-11-08" in p])
            self.assertEqual(c["rows"], 1)
            with self.assertRaises(ValueError):
                S.check_rows(r, days=("2026-11-08",))
        finally:
            shutil.rmtree(r)


class RunGate(unittest.TestCase):
    def world(self, decisions=None, spec=True, n=3):
        w = World()
        for i in range(n):
            w.token(i, hour=1 + i)
        r = make_root(w, approval_row() if decisions is None else decisions, spec)
        self.addCleanup(shutil.rmtree, r)
        return r

    def refused(self, r, start):
        before = tree(r / S.RESULTS)
        with OpenSpy() as spy:
            with self.assertRaises(S.Refused) as e:
                S.run(r)
        msg = str(e.exception)
        self.assertTrue(msg.startswith(start), msg)
        self.assertEqual(spy.data_reads(), [], "a data file was opened before the gate passed")
        self.assertEqual(tree(r / S.RESULTS), before, "something was created")
        return msg

    def test_refusals_in_order(self):
        self.refused(self.world(spec=False), f"refused: {S.SPEC} missing")
        r = self.world()
        (r / S.SPEC).write_text((r / S.SPEC).read_text() + "x")
        self.refused(r, f"refused: {S.SPEC} sha256")
        self.refused(self.world(decisions=""), "refused: no docs/DECISIONS.md BL-52 row")
        self.refused(self.world(decisions=approval_row(owner=False)), "refused: no docs/DECISIONS.md BL-52 row")
        msg = self.refused(self.world(decisions=approval_row(tool="000000000000")), "refused: pin:")
        self.assertIn("tools/bl52.py sha256 000000000000", msg)
        msg = self.refused(self.world(decisions=approval_row(spec="000000000000")), "refused: pin:")
        self.assertIn("spec sha256 000000000000", msg)
        other = approval_row().replace("| BL-52 |", "| BL-39 |")
        self.refused(self.world(decisions=other), "refused: no docs/DECISIONS.md BL-52 row")
        r = self.world()
        S.result_dir(r).mkdir(parents=True)
        self.refused(r, f"refused: {S.RESULTS}/{S.NAME} exists")
        r = self.world()
        S.attempt_path(r).parent.mkdir(parents=True)
        S.attempt_path(r).write_text("{}")
        self.refused(r, "refused: an aborted attempt exists")

    def test_attempt_before_first_data_read_result_once(self):
        r = self.world()
        with OpenSpy() as spy:
            s = S.run(r, now=bt._ts("2026-12-05T00:00:00Z"))
        att = str(S.attempt_path(r))
        i_att = spy.seen.index(att)
        first_data = min(spy.seen.index(p) for p in spy.data_reads())
        self.assertLess(i_att, first_data)
        rec = json.loads(S.attempt_path(r).read_text())
        self.assertEqual(rec["spec_sha256"], S.SPEC_SHA256)
        self.assertEqual(rec["tool_sha256"], S.tool_sha())
        self.assertTrue((S.result_dir(r) / "summary.json").exists())
        rows = (S.result_dir(r) / "sales.csv").read_text().splitlines()
        self.assertEqual(rows[0].split(","), list(S.SALE_FIELDS))
        self.assertEqual(s["verdict"]["H1"]["verdict"], "parked")  # 3 entries < 30
        self.refused(r, f"refused: {S.RESULTS}/{S.NAME} exists")

    def test_a_bug_leaves_the_attempt_and_no_result(self):
        w = World()
        w.token(0, candles=lambda f: [[f - 50, 1.0, 1.0, 1.0, 1.0, 1.0]] + flat(f + 300, 12))
        r = make_root(w, approval_row())
        self.addCleanup(shutil.rmtree, r)
        with self.assertRaises(S.Bug):
            S.run(r)
        self.assertTrue(S.attempt_path(r).exists())
        self.assertFalse(S.result_dir(r).exists())
        with self.assertRaises(S.Refused):
            S.run(r)

    def test_cli_check_reads_no_data(self):
        r = self.world()
        buf = io.StringIO()
        with OpenSpy() as spy, mock.patch("sys.stdout", buf):
            self.assertEqual(S.main(["--check", "--root", str(r)]), 0)
        self.assertEqual(spy.data_reads(), [])
        self.assertEqual(json.loads(buf.getvalue())["run_now"], "allowed")


if __name__ == "__main__":
    unittest.main()
