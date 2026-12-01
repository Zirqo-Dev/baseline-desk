"""Offline tests for the BL-34 review fixes (2026-12-01, the owner's choices A/A/A of 2026-11-30): every reader of a
candle line uses the decision's own sighting (sight_ts match, else the covering line with the latest start, counted as
sight_fallback), and last-close fills are reported as an "assumed paper fill". Hand-built files in a temp dir only, no
network, no real data or candle file."""
import json
from datetime import datetime, timedelta, timezone
from unittest import mock

from core import book, labels
from core.book import TASK_FIELDS
from tools import backtest as bt
from tools import candles as cdl
from tests.test_backtest import OUT_FIELDS, Root, a, keys, label, verify
from tests.test_bl34_v3 import DEV, HOLD, V2_JSON, V3_JSON, World, eth_file, path_candles, spec_with, winner_loser

ts = cdl._ts
X = a(50)
SIGHT_A, LABEL_A = "2026-11-02T10:00:00Z", "2026-11-03T10:00:30Z"  # decided on a development day
SIGHT_B, LABEL_B = "2026-11-04T06:00:00Z", "2026-11-05T06:00:30Z"  # the re-sighting, decided on a holdout day


def old_pick(self, address, t, sight=None):
    """The rule before the fix (tools/backtest.py 3ffbd1f1a785): the first covering line in file order."""
    for x in self.lines.get(address, []):
        if x["start"] <= t < x["start"] + cdl.WINDOW_S or x["start"] <= t < x["end"] + cdl.CANDLE_S:
            return x, False
    return None, False


def rising(t0, n):
    """Up 0.1% a candle for n candles, then x2.5 over the next day and flat: a strategy entry at its +24 h label."""
    pre = [1 + 0.001 * j for j in range(289)]
    return path_candles(t0, pre + [pre[-1] * (1 + 1.5 * min(m, 288) / 288) for m in range(1, n - 288 + 1)])


class ResightWorld(Root):
    """Token X sighted twice within 7 days: sighting A (pool 0xpoola, candle line ending at sighting B's time, as a
    file fetched then) and sighting B (pool 0xpoolb, line to B + 7 days). At B's decision both lines cover t."""

    def build(self, a_end=None, b_end=None):
        self.days(*(DEV + HOLD))
        sa, sb = ts(SIGHT_A), ts(SIGHT_B)
        self.put("2026-11-02", "tasks", TASK_FIELDS, [verify(SIGHT_A, X, keys(qliq=20000), reason="goplus_timeout")])
        self.put("2026-11-04", "tasks", TASK_FIELDS, [verify(SIGHT_B, X, keys(qliq=20000), reason="goplus_timeout")])
        self.put("2026-11-03", "outcomes", OUT_FIELDS, [dict(label(LABEL_A, X, SIGHT_A, 24), pair_s24="50")])
        self.put("2026-11-05", "outcomes", OUT_FIELDS, [dict(label(LABEL_B, X, SIGHT_B, 24), pair_s24="50")])
        flat = [[sa + k * 300, 1.0, 1.0, 1.0, 1.0, 100.0] for k in range((sb - sa) // 300)]
        cdl.write(self.root / cdl.DIR / "2026-11-02.jsonl.gz", {"day": "2026-11-02"}, [
            {"address": X, "symbol": "X", "sight_ts": SIGHT_A, "pool": "0xpoola", "match": "single",
             "pool_created": "2026-10-01T00:00:00Z", "start": sa, "end": sb if a_end is None else a_end,
             "candles": flat}])
        cdl.write(self.root / cdl.DIR / "2026-11-04.jsonl.gz", {"day": "2026-11-04"}, [
            {"address": X, "symbol": "X", "sight_ts": SIGHT_B, "pool": "0xpoolb", "match": "single",
             "pool_created": "2026-11-04T05:00:00Z", "start": sb, "end": sb + 7 * 86400 if b_end is None else b_end,
             "candles": rising(sb, 288 + 74 * 12)}])
        for d in ["2026-10-30"] + DEV + HOLD + ["2026-11-06", "2026-11-07", "2026-11-08"]:
            eth_file(self.root, d)
        self.now = ts("2026-11-10T12:00:00Z")
        self.t = ts(LABEL_B)

    def spec(self, path=V3_JSON):
        return spec_with(path, "2026-11-03", HOLD)

    def holdout(self, spec=None):
        return bt.run_decision_spec(self.root, spec or self.spec(), holdout=True, now=self.now)


class OwnLineTest(ResightWorld):
    def test_get_and_every_reader_use_the_decisions_own_line(self):
        self.build()
        spec = self.spec()
        logs = bt.Logs(self.root, DEV + HOLD)
        cs = bt.Candles(bt.candle_paths(self.root), None, spec["match"])
        self.assertEqual(old_pick(cs, X, self.t)[0]["pool"], "0xpoola")  # the fixture: the old rule read sighting A
        sight = bt.sight_of(logs, X, self.t)
        self.assertEqual(sight, ts(SIGHT_B))
        self.assertEqual(cs.pick(X, self.t, sight), (cs.lines[X][1], False))
        self.assertEqual(cs.line(X, self.t, sight)["pool"], "0xpoolb")
        self.assertEqual(cs.line(X, self.t)["pool"], "0xpoolb")  # no sighting given: the latest start
        candles, match, end = cs.get(X, self.t, sight)
        self.assertEqual((match, end, candles[0][0]), ("single", ts(SIGHT_B) + 7 * 86400, ts(SIGHT_B)))
        f = bt.base_facts(logs, cs, X, self.t)
        self.assertAlmostEqual(f["pool_age_gt_h"], (self.t - ts("2026-11-04T05:00:00Z")) / 3600)  # B's pool
        self.assertGreater(bt.entry_facts(f, cs, bt.EthSeries(self.root), X, self.t)["ret_6h_pct"], 0)  # B's candles
        tr = {"book": "x", "address": X, "decision_t": self.t, "status": "pending", "pnl": None}
        self.assertEqual(bt.pool_age_check([tr], logs, cs), {"inside": 1, "outside": 0, "unknown": 0})
        self.assertIn("24-72 h", bt.age_report([tr], cs, spec, logs)["x"])
        self.assertEqual(bt.sight_of(logs, X, ts(LABEL_A)), ts(SIGHT_A))  # at A's decision: A's own sighting
        self.assertEqual(cs.line(X, ts(LABEL_A), ts(SIGHT_A))["pool"], "0xpoola")  # B starts later: never covers it

    def test_holdout_run_trades_on_the_own_line_and_is_not_refused(self):
        self.build()  # line A ends at B's sighting, far short of B's decision + 72 h; line B reaches
        with mock.patch.object(bt.Candles, "pick", old_pick):
            with self.assertRaisesRegex(PermissionError, r"candle line\(s\) end before decision \+ 72 h"):
                self.holdout()  # the old rule: an unfixable "fetch again"
        res = self.holdout()
        mine = [x for x in res["trades"] if x["book"] != "twin"]
        self.assertEqual([(x["address"], x["decision_t"], x["status"]) for x in mine], [(X, self.t, "closed")])
        self.assertGreater(mine[0]["pnl"], 0)  # B's rising candles, not A's flat ones
        self.assertEqual(res["sight_fallback"], {spec_name(res): 0, "twin": 0})
        self.assertEqual(res["extra"]["sight_fallback"], res["sight_fallback"])

    def test_own_line_short_is_still_refused(self):
        self.build(b_end=ts(LABEL_B) + 3600)
        with self.assertRaisesRegex(PermissionError, r"candle line\(s\) end before decision \+ 72 h \(first: "
                                                     + X + r" decided 2026-11-05T06:00:30Z, line ends 2026-11-05T07"):
            self.holdout()

    def test_validate_twin_reads_the_buys_own_line(self):
        cs = bt.Candles([], None)
        sa, sb = ts(SIGHT_A), ts("2026-11-03T06:00:00Z")
        cs.lines[X] = [{"address": X, "sight_ts": SIGHT_A, "pool": "0xpoola", "match": "exact", "start": sa,
                        "end": sa + 7 * 86400, "candles": []},
                       {"address": X, "sight_ts": "2026-11-03T06:00:00Z", "pool": "0xpoolb", "match": "exact",
                        "start": sb, "end": sb + 7 * 86400, "candles": []}]
        self.assertEqual(cs.line(X, sb + 60, "2026-11-03T06:00:00Z")["pool"], "0xpoolb")
        self.assertEqual(cs.line(X, sb + 60, SIGHT_A)["pool"], "0xpoola")  # a later buy of A's own line: kept
        src = (bt.Path(bt.__file__)).read_text()
        self.assertIn('cs.get(b["address"], t, b["ts"])', src)


def spec_name(res):
    return res["spec"]


class SingleSightingTest(World):
    def test_single_sighting_tokens_are_unchanged(self):
        self.build(16, 45, winner_loser, gap=lambda i: i % 4 == 0)
        new = self.holdout()
        with mock.patch.object(bt.Candles, "pick", old_pick):
            old = self.holdout()
        self.assertEqual(new, old)  # every trade, test, verdict, twin draw and extra line
        self.assertEqual(new["sight_fallback"], {new["spec"]: 0, "twin": 0})
        self.assertTrue([x for x in new["trades"] if x.get("fill_how") == "last_close"])


class FallbackTest(World):
    def test_a_fallback_is_counted_per_book_and_changes_nothing_else(self):
        self.build(16, 45, winner_loser)
        clean = self.holdout()
        path = self.root / cdl.DIR / "2026-11-03.jsonl.gz"
        meta, lines = cdl.read(path)
        lines[0]["sight_ts"] = cdl._iso(ts(lines[0]["sight_ts"]) + 60)  # token 0: no line with its first_seen
        cdl.write(path, meta, lines)
        res = self.holdout()
        n_twin = sum(1 for x in res["trades"] if x["book"] == "twin" and x.get("address") == a(1))
        self.assertIn(a(1), [x["address"] for x in res["trades"] if x["book"] != "twin"])
        self.assertEqual(res["sight_fallback"], {res["spec"]: 1, "twin": n_twin})
        self.assertEqual(res["extra"]["sight_fallback"], res["sight_fallback"])
        self.assertIn(f"sight_fallback (no line with that sight_ts, the latest-start line used) {res['spec']} 1, "
                      f"twin {n_twin}", bt.render_holdout(res))
        self.assertEqual(clean["sight_fallback"], {res["spec"]: 0, "twin": 0})
        drop = ("sight_fallback", "extra")
        self.assertEqual({k: v for k, v in res.items() if k not in drop}, {k: v for k, v in clean.items()
                                                                            if k not in drop})

    def test_label_first_seen_and_line_sight_ts_formats_agree(self):
        """The writers: a VERIFY row's ts (core/book.ts(), read back by tools/candles.py sightings() as sight_ts) and a
        +24 h label's first_seen (core/labels.py sight() -> add() -> row(), the watchlist's first_seen = book.ts())."""
        now = datetime(2026, 11, 4, 6, 3, 17, tzinfo=timezone.utc)
        self.put("2026-11-04", "tasks", TASK_FIELDS, [verify(book.ts(now), X, keys(qliq=20000))])
        sight_ts = cdl.sightings(self.root, "2026-11-04")[X]["sight_ts"]
        s = {"pending": {}}
        labels.add(s, [labels.sight(X, {"symbol": "X", "price": "1"}, book.ts(now), now)])
        row = labels.row(now + timedelta(hours=24), X, s["pending"][X], 24, [])
        self.assertEqual(bt._sight_s(row["first_seen"]), bt._sight_s(sight_ts))
        self.assertEqual(bt._sight_s(sight_ts), int(now.timestamp()))
        line = {"address": X, "sight_ts": sight_ts, "pool": "0xp", "match": "single", "start": ts(sight_ts),
                "end": ts(sight_ts) + 7 * 86400, "candles": []}
        cs = bt.Candles([], None)
        cs.lines[X] = [line]
        self.assertEqual(cs.pick(X, ts(sight_ts) + 86400, row["first_seen"]), (line, False))  # matched, no fallback


class AssumedPaperFillTest(World):
    def test_last_close_fills_are_labelled_and_nothing_else_changes(self):
        self.build(64, 45, winner_loser, gap=lambda i: i % 8 == 0)
        res = self.holdout()
        x = res["extra"]
        self.assertEqual(set(x), {"expected_twin", "twin_rank", "v2_no_fill", "twin_same_token", "fill_age_min",
                                  "sight_fallback", "fill_label"})  # only the two new keys
        self.assertTrue(x["fill_label"].startswith("assumed paper fill = a last-close fill"))
        self.assertIn("both books", x["fill_label"])
        lc = [t for t in res["trades"] if t.get("fill_how") == "last_close"]
        self.assertEqual({t["book"] for t in lc}, {res["spec"], "twin"})  # trades keep fill_how=last_close
        self.assertEqual(res["pass"]["verdict"], "pass")
        text = bt.render_holdout(res)
        for want in ("8 assumed paper fills (last close) v2 would drop", "last-close fill age (assumed paper fill), "
                     "strategy", x["fill_label"]):
            self.assertIn(want, text)
        out = bt.write_results(self.root, "fixture", res, res["trades"])
        summary = json.loads((out / "summary.json").read_text())
        self.assertEqual(summary["extra"]["fill_label"], x["fill_label"])
        self.assertEqual(summary["extra"]["sight_fallback"], {res["spec"]: 0, "twin": 0})
        self.assertIn("last_close", (out / "trades.csv").read_text())
        v2 = bt.run_decision_spec(self.root, self.spec(V2_JSON), holdout=True, now=self.now)
        self.assertIsNone(v2["extra"])  # v2 has no report_extra: no label, unchanged


if __name__ == "__main__":
    import unittest
    unittest.main()
