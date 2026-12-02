"""BL-51: no_quote_dead for positions entered from BL-51 on, display value 0 for positions open at the deploy."""
import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from core import alerts, baseline, config, desk, exits, live, report
from core.book import Book

T0 = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
UP = 1.25  # a quote ~+21% over the filled entry: no ladder (40%), no stop, no time stop (needs < 10%)
FACTS = {"symbol": "DEAD", "price": 1.0, "liq_usd": 150_000, "qliq": 500_000, "launchpad": "uniswap"}
N = config.NO_QUOTE_DEAD_TICKS


def at(k):
    return T0 + timedelta(minutes=5 * k)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def book(self, name="desk"):
        return Book(name, root=self.root)

    def rows(self, name):
        p = self.root / f"data/daily/{T0:%Y-%m-%d}/{name}.csv"
        if not p.exists():
            return []
        with p.open(newline="") as fh:
            return list(csv.DictReader(fh))

    def exit_rows(self):
        return [r for r in self.rows("tasks") if r["stage"] == "EXIT"]

    def no_quote(self, b, ticks, start=1):
        for k in range(start, start + ticks):
            exits.check(b, lambda a: None, at(k))

    def old_position(self, b, address="0xold", facts=FACTS):
        """A position as it was stored before BL-51: no no_quote_exit, no no_quote_ticks."""
        desk.buy(b, address, dict(facts), T0)
        p = b.positions[address]
        del p["no_quote_exit"]
        b.save()
        return p


class MarkerTest(Base):
    def test_desk_buy_marks_the_position(self):
        b = self.book()
        desk.buy(b, "0xa", dict(FACTS), T0)
        self.assertIs(b.positions["0xa"]["no_quote_exit"], True)
        self.assertNotIn("no_quote_ticks", b.positions["0xa"])

    def test_twin_buy_marks_the_position(self):
        b = self.book("baseline")
        from tests.test_baseline import dex
        pos = baseline.buy(b, {"0xb": dex(1)}, {}, set(), T0)
        self.assertIsNotNone(pos)
        self.assertIs(b.positions["0xb"]["no_quote_exit"], True)

    def test_state_round_trip(self):
        b = self.book()
        desk.buy(b, "0xa", dict(FACTS), T0)
        self.no_quote(b, 3)
        again = Book("desk", root=self.root).positions["0xa"]
        self.assertIs(again["no_quote_exit"], True)
        self.assertEqual(again["no_quote_ticks"], 3)
        raw = json.loads((self.root / config.STATE).read_text())["desk"]["positions"]["0xa"]
        self.assertEqual((raw["no_quote_exit"], raw["no_quote_ticks"]), (True, 3))


class CounterTest(Base):
    def test_counts_up_and_logs_the_count(self):
        b = self.book()
        desk.buy(b, "0xa", dict(FACTS), T0)
        exits.check(b, lambda a: None, at(1))
        exits.check(b, lambda a: {"price": 1.0}, at(2))                  # price but no liq_usd: no quote
        exits.check(b, lambda a: {"liq_usd": 150_000}, at(3))            # liq_usd but no price: no quote
        self.assertEqual(b.positions["0xa"]["no_quote_ticks"], 3)
        rows = self.exit_rows()
        self.assertEqual([(r["action"], r["reason"], r["detail"]) for r in rows],
                         [("HOLD", "no_quote", f"no_quote_ticks={i}") for i in (1, 2, 3)])

    def test_a_quote_resets(self):
        b = self.book()
        desk.buy(b, "0xa", dict(FACTS), T0)
        self.no_quote(b, N - 1)
        exits.check(b, lambda a: {"price": UP, "liq_usd": 150_000, "source": "pool"}, at(N))
        self.assertEqual(b.positions["0xa"]["no_quote_ticks"], 0)
        self.no_quote(b, N - 1, start=N + 1)
        self.assertIn("0xa", b.positions)                                # 11 + 11, never 12 in a row

    def test_a_fallback_quote_counts_as_a_quote(self):
        b = self.book()
        desk.buy(b, "0xa", dict(FACTS), T0)
        self.no_quote(b, N - 1)
        exits.check(b, lambda a: {"price": UP, "liq_usd": 150_000, "source": "fallback"}, at(N))
        self.assertEqual(b.positions["0xa"]["no_quote_ticks"], 0)
        self.assertEqual(self.exit_rows()[-1]["action"], "HOLD")
        self.assertIn("quote=fallback", self.exit_rows()[-1]["detail"])

    def test_old_position_starts_counting_at_deploy(self):
        b = self.book()
        self.old_position(b)
        exits.check(b, lambda a: None, at(1))
        self.assertEqual(b.positions["0xold"]["no_quote_ticks"], 1)

    def test_hold_row_parsers_unchanged(self):
        """The new detail is logging only: alerts' and report's parsers read the same rows and counts as before."""
        b = self.book()
        desk.buy(b, "0xa", dict(FACTS), T0)
        self.no_quote(b, 3)
        self.assertEqual(len(self.exit_rows()), 3)
        self.assertEqual(report._kv(self.exit_rows()[0]["detail"]), {"no_quote_ticks": "1"})
        self.assertEqual(alerts.trade_texts(self.root, at(3)), [])       # a HOLD is never an alert
        self.assertEqual(report.book_stats(report.trades(self.root), "desk", "2026-12-01", "2026-12-02")["closes"], 0)


class DeadExitTest(Base):
    def assert_dead_close(self, name, facts):
        b = self.book(name)
        desk.buy(b, "0xa", dict(facts), T0)
        cost = b.positions["0xa"]["cost_usd"]
        cash_before = b.cash
        self.no_quote(b, N - 1)
        self.assertIn("0xa", b.positions)                                 # 11 ticks: still open
        self.assertEqual(self.exit_rows()[-1]["reason"], "no_quote")
        sold = exits.check(b, lambda a: None, at(N))
        self.assertEqual(sold, 1)
        self.assertNotIn("0xa", b.positions)
        self.assertEqual(b.cash, cash_before)                             # closed at 0: nothing comes back
        ex = self.exit_rows()[-1]
        self.assertEqual((ex["book"], ex["action"], ex["reason"]), (name, "SELL", "no_quote_dead"))
        self.assertEqual(ex["detail"], f"pct=-100.00 intended=0 quote=0 no_quote_ticks={N}")
        sells = [r for r in self.rows("trades") if r["side"] == "SELL"]
        self.assertEqual(len(sells), 1)
        t = sells[0]
        self.assertEqual((t["book"], t["reason"], t["liq_usd"]), (name, "no_quote_dead", ""))
        self.assertEqual((float(t["usd"]), float(t["fill_price"]), float(t["intended_price"])), (0.0, 0.0, 0.0))
        self.assertAlmostEqual(float(t["pnl_usd"]), -cost)
        self.assertIn("cooldown", b.s)                                    # like any exit (BL-31)
        return t

    def test_desk_closes_at_zero_on_the_12th(self):
        self.assert_dead_close("desk", FACTS)

    def test_twin_closes_at_zero_on_the_12th(self):
        self.assert_dead_close("baseline", FACTS)

    def test_no_qliq_closes_at_zero_without_error(self):
        """No entry qliq and no exit qliq: thin_pct friction on a 0 quote, fill 0, pnl = minus the remaining cost."""
        b = self.book()
        desk.buy(b, "0xa", dict(FACTS), T0)
        p = b.positions["0xa"]
        p["entry_qliq"] = None
        p.pop("last_qliq", None)
        p["qty"] /= 2
        p["cost_usd"] /= 2                                                # a ladder already sold half
        remaining = p["cost_usd"]
        b.save()
        self.no_quote(b, N)
        t = [r for r in self.rows("trades") if r["side"] == "SELL"][0]
        self.assertEqual(float(t["fill_price"]), 0.0)
        self.assertAlmostEqual(float(t["friction_pct"]), config.FRICTION["base_pct"] + config.FRICTION["thin_pct"])
        self.assertIn("impact_pct=na qliq=na qliq_src=none", t["note"])
        self.assertAlmostEqual(float(t["pnl_usd"]), -remaining)
        self.assertEqual(report._kv(self.exit_rows()[-1]["detail"])["pct"], "-100.00")

    def test_counted_like_liq_pull_in_stats_and_alerts(self):
        b = self.book()
        desk.buy(b, "0xa", dict(FACTS), T0)
        cost = b.positions["0xa"]["cost_usd"]
        self.no_quote(b, N)
        rows = report.trades(self.root)
        st = report.book_stats(rows, "desk", "2026-12-02", "2026-12-02")
        self.assertEqual((st["closes"], st["exits_by_rule"]["no_quote_dead"]), (1, 1))
        self.assertEqual(st["avg_loss_pct"], -100.0)
        pt = report.per_trade(rows, "desk", "2026-12-01T00:00:00Z", "2026-12-02")
        self.assertEqual(pt["n"], 1)
        self.assertAlmostEqual(pt["net_usd"], round(-cost, 2))
        self.assertEqual(pt["net_per_trade_pct"], -100.0)
        texts = alerts.trade_texts(self.root, at(N))
        self.assertEqual([k for k, _ in texts], ["sell"])
        self.assertIn("SELL DEAD · no_quote_dead", texts[0][1])
        self.assertIn("price -100.00%", texts[0][1])


class OpenAtDeployTest(Base):
    def test_never_sold_valued_at_zero(self):
        b = self.book("baseline")
        p = self.old_position(b)
        exits_before = {k: p[k] for k in ("entry_fill", "entry_liq_usd", "ladder_done", "peak_price", "pair")}
        value_before = report.liq_value(b)
        self.no_quote(b, N + 5)
        self.assertIn("0xold", b.positions)
        self.assertEqual([r for r in self.rows("trades") if r["side"] == "SELL"], [])
        self.assertTrue(all(r["action"] == "HOLD" and r["reason"] == "no_quote" for r in self.exit_rows()))
        self.assertEqual(len(self.exit_rows()), N + 5)
        p = b.positions["0xold"]
        self.assertEqual({k: p[k] for k in exits_before}, exits_before)  # non-negotiable 7: exits untouched
        self.assertNotIn("no_quote_exit", p)
        self.assertEqual(report.liq_value(b), b.cash)                    # valued at 0
        self.assertLess(report.liq_value(b), value_before)

    def test_value_before_12_is_the_last_mark(self):
        b = self.book()
        self.old_position(b)
        value = report.liq_value(b)
        self.no_quote(b, N - 1)
        self.assertEqual(report.liq_value(b), value)

    def test_value_returns_with_a_quote(self):
        b = self.book()
        self.old_position(b)
        self.no_quote(b, N)
        self.assertEqual(report.liq_value(b), b.cash)
        exits.check(b, lambda a: {"price": UP, "liq_usd": 150_000}, at(N + 1))
        self.assertIn("0xold", b.positions)
        self.assertGreater(report.liq_value(b), b.cash)

    def test_live_json_value_zero_and_flag(self):
        d = self.book("desk")
        self.old_position(d, "0xold")
        desk.buy(d, "0xnew", dict(FACTS, symbol="NEW"), T0)
        stuck = d.positions["0xold"]
        stuck["no_quote_ticks"] = N
        d.save()
        card = live.book_card(Book("desk", root=self.root), at(1))
        by = {p["address"]: p for p in card["open"]}
        self.assertEqual(by["0xold"]["value_usd"], 0.0)
        self.assertEqual(by["0xold"]["value_pct"], -100.0)
        self.assertIs(by["0xold"]["no_quote"], True)
        self.assertNotIn("no_quote", by["0xnew"])
        self.assertGreater(by["0xnew"]["value_usd"], 0)
        self.assertAlmostEqual(card["value_usd"], round(d.cash + by["0xnew"]["value_usd"], 4), places=3)

    def test_report_value_and_equity_use_zero(self):
        d = self.book("desk")
        self.old_position(d)
        d.positions["0xold"]["no_quote_ticks"] = N
        d.save()
        books = [Book(n, root=self.root) for n in report.BOOKS]
        s = {"equity": {}}
        report.on_roll(s, books, "2026-12-02")
        self.assertEqual(s["equity"]["desk"][-1]["value_usd"], round(books[0].cash, 6))
        self.assertEqual(s["equity"]["desk"][-1]["open"], 1)
        self.assertEqual(report.liq_value(books[0]), books[0].cash)

    def test_live_exit_block_unchanged(self):
        self.assertEqual(live.EXIT_KEYS, ["hard_stop_pct", "time_stop_min", "time_stop_min_pct", "trail_pct"])


if __name__ == "__main__":
    unittest.main()
