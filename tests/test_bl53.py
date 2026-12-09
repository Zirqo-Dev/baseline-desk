"""BL-53: a failed request (429, 5xx, timeout) is not a no-quote answer; only real no-quote ticks count toward
no_quote_dead (BL-51). Offline: urllib's urlopen is replaced, so the real Client.get sorts each answer."""
import csv
import io
import json
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from adapters import base
from core import alerts, config, desk, exits, report
from core.book import Book
from tests.test_adapter_base import FRESH, load
from tests.test_tick import FRESH_PAIR

T0 = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
N = config.NO_QUOTE_DEAD_TICKS
QUOTE = 0.0002443  # the fixture pool's price; liq_usd 9493.9
# entry ~21% under the fixture quote: no ladder, no stop, no time stop; entry liq under the quote's: no liq_pull
FACTS = {"symbol": "FRESH", "price": QUOTE / 1.25, "liq_usd": 9_000, "qliq": 500_000, "launchpad": "uniswap",
         "pair": FRESH_PAIR}

POOL, FALLBACK = "latest/dex/pairs/base/", "token-pairs/v1/base/"
OK = json.dumps({"pairs": load("dexscreener_fresh")}).encode()
EMPTY_POOL, EMPTY_FALLBACK = json.dumps({"pairs": None}).encode(), b"[]"


def http(code):
    return urllib.error.HTTPError("https://x", code, "err", {}, None)


ERRORS = {"429": lambda: http(429), "5xx": lambda: http(503), "timeout": lambda: TimeoutError("timed out")}

# one tick's answers: {url fragment: bytes body or exception factory}
SCENES = {
    "quote": {POOL: OK},
    "empty": {POOL: EMPTY_POOL, FALLBACK: EMPTY_FALLBACK},          # a real no-pair answer on both reads
    "404": {POOL: lambda: http(404), FALLBACK: EMPTY_FALLBACK},     # a 4xx is "pool gone", as before
    **{f"pool_{k}": {POOL: f} for k, f in ERRORS.items()},
    **{f"fallback_{k}": {POOL: EMPTY_POOL, FALLBACK: f} for k, f in ERRORS.items()},
    "bad_json": {POOL: b"<html>not json"},
    "refused": {POOL: lambda: urllib.error.URLError(ConnectionRefusedError("refused"))},
}
FETCH_ERRORS = [k for k in SCENES if k.startswith(("pool_", "fallback_"))] + ["bad_json", "refused"]


def at(k):
    return T0 + timedelta(minutes=5 * k)


class Web:
    """Stands in for urllib.request.urlopen with one scene's answers; records every URL asked."""

    def __init__(self):
        self.scene, self.urls = {}, []

    def __call__(self, req, timeout=None):
        self.urls.append(req.full_url)
        for frag, answer in self.scene.items():
            if frag in req.full_url:
                if isinstance(answer, bytes):
                    return io.BytesIO(answer)
                raise answer()
        raise AssertionError(f"unexpected request {req.full_url}")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.web = Web()
        patcher = mock.patch.object(base.urllib.request, "urlopen", self.web)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = base.Client(sleep=lambda s: None)

    def tearDown(self):
        self.tmp.cleanup()

    def quote(self, scene, pair=FRESH_PAIR):
        self.web.scene, self.web.urls = SCENES[scene], []
        return base.quote(FRESH, pair, self.client)

    def book(self, name="desk", old=False):
        b = Book(name, root=self.root)
        desk.buy(b, FRESH, dict(FACTS), T0)
        if old:  # stored before BL-51: no no_quote_exit mark
            del b.positions[FRESH]["no_quote_exit"]
            b.save()
        return b

    def ticks_run(self, b, scenes, start=1):
        """One exits.check() per scene, quoting as core/tick.py does. Returns the SELL count."""
        sold = 0
        for k, scene in enumerate(scenes, start):
            self.web.scene = SCENES[scene]
            sold += exits.check(b, lambda a: base.quote(a, b.positions[a].get("pair", ""), self.client), at(k))
        return sold

    def rows(self, name):
        p = self.root / f"data/daily/{T0:%Y-%m-%d}/{name}.csv"
        if not p.exists():
            return []
        with p.open(newline="") as fh:
            return list(csv.DictReader(fh))

    def exit_rows(self):
        return [(r["book"], r["action"], r["reason"], r["detail"]) for r in self.rows("tasks") if r["stage"] == "EXIT"]

    def ticks(self, b):
        return b.positions[FRESH].get("no_quote_ticks")


class QuoteTest(Base):
    def test_fetch_error_on_the_saved_pool(self):
        for k in ERRORS:
            with self.subTest(k):
                self.assertIs(self.quote(f"pool_{k}"), base.FETCH_ERROR)
                self.assertEqual(len(self.web.urls), 1)                  # as before: no fallback after a failure
                self.assertIn(POOL, self.web.urls[0])

    def test_fetch_error_on_the_fallback(self):
        for k in ERRORS:
            with self.subTest(k):
                self.assertIs(self.quote(f"fallback_{k}"), base.FETCH_ERROR)
                self.assertEqual([FALLBACK in u for u in self.web.urls], [False, True])

    def test_fetch_error_on_the_fallback_without_a_saved_pool(self):
        self.web.scene = {FALLBACK: ERRORS["5xx"]}
        self.assertIs(base.quote(FRESH, "", self.client), base.FETCH_ERROR)

    def test_bad_json_and_connection_errors_are_fetch_errors(self):
        """Client.get sorts these with 429, 5xx and timeout (NOTES "BL-53")."""
        self.assertIs(self.quote("bad_json"), base.FETCH_ERROR)
        self.assertIs(self.quote("refused"), base.FETCH_ERROR)

    def test_real_answers_unchanged(self):
        self.assertIsNone(self.quote("empty"))                          # no pair anywhere: None, as before
        self.assertEqual(len(self.web.urls), 2)
        self.assertIsNone(self.quote("404"))                            # 4xx = pool gone -> fallback -> none
        self.assertEqual(len(self.web.urls), 2)
        q = self.quote("quote")
        self.assertEqual((q["price"], q["liq_usd"], q["source"]), (QUOTE, 9493.9, "pool"))

    def test_missing_number_unchanged(self):
        pairs = load("dexscreener_fresh")
        del pairs[0]["liquidity"]
        self.web.scene = {POOL: json.dumps({"pairs": pairs}).encode()}
        q = base.quote(FRESH, FRESH_PAIR, self.client)
        self.assertNotIn("liq_usd", q)
        self.assertEqual(q["source"], "pool")


class ExitTest(Base):
    def test_fetch_error_holds_without_counting(self):
        for scene in FETCH_ERRORS:
            with self.subTest(scene):
                b = Book("desk", root=self.root)
                if FRESH not in b.positions:
                    b = self.book()
                before = dict(b.positions[FRESH])
                self.assertEqual(self.ticks_run(b, ["empty", "empty", scene, "empty"]), 0)
                p = b.positions[FRESH]
                self.assertEqual(self.ticks(b), (before.get("no_quote_ticks") or 0) + 3)
                self.assertEqual((p["last_price"], p["peak_price"]), (before["last_price"], before["peak_price"]))
                self.assertEqual(self.exit_rows()[-2][1:3], ("HOLD", "fetch_error"))
                self.ticks_run(b, ["quote"], start=5)                          # back to 0 for the next scene
        self.assertEqual([r for r in self.rows("trades") if r["side"] == "SELL"], [])

    def test_hold_row_carries_the_unchanged_count(self):
        b = self.book()
        self.ticks_run(b, ["empty"] * 3 + ["pool_429", "fallback_5xx", "pool_timeout"])
        self.assertEqual(self.exit_rows()[-4:], [("desk", "HOLD", "no_quote", "no_quote_ticks=3")]
                         + [("desk", "HOLD", "fetch_error", "no_quote_ticks=3")] * 3)
        self.assertEqual(self.ticks(b), 3)

    def test_first_fetch_error_creates_no_counter(self):
        b = self.book()
        self.ticks_run(b, ["pool_5xx"])
        self.assertIsNone(self.ticks(b))                                 # key not created, as asked
        self.assertEqual(self.exit_rows(), [("desk", "HOLD", "fetch_error", "no_quote_ticks=0")])

    def test_no_sell_at_11_during_an_outage(self):
        for name in ("desk", "baseline"):
            with self.subTest(name):
                b = self.book(name)
                self.ticks_run(b, ["empty"] * (N - 1) + ["pool_429", "pool_5xx", "pool_timeout",
                                                   "fallback_429", "fallback_5xx", "fallback_timeout"] * 4)
                self.assertIn(FRESH, b.positions)
                self.assertEqual(self.ticks(b), N - 1)
                b.positions.pop(FRESH)
                b.save()

    def test_empty_answer_still_counts_and_closes_on_the_12th(self):
        for name in ("desk", "baseline"):
            with self.subTest(name):
                b = self.book(name)
                self.assertEqual(self.ticks_run(b, ["empty"] * (N - 1)), 0)
                self.assertEqual(self.ticks_run(b, ["empty"], start=N), 1)
                self.assertNotIn(FRESH, b.positions)
                self.assertEqual(self.exit_rows()[-1], (name, "SELL", "no_quote_dead",
                                                        f"pct=-100.00 intended=0 quote=0 no_quote_ticks={N}"))

    def test_errors_between_real_no_quotes_close_on_the_12th_real_one(self):
        for name in ("desk", "baseline"):
            with self.subTest(name):
                b = self.book(name)
                scenes = []
                for _ in range(N - 1):
                    scenes += ["empty", "fallback_5xx"]
                self.assertEqual(self.ticks_run(b, scenes), 0)                 # 11 real + 11 errors: still open
                self.assertEqual(self.ticks(b), N - 1)
                self.assertEqual(self.ticks_run(b, ["empty"], start=len(scenes) + 1), 1)
                self.assertNotIn(FRESH, b.positions)

    def test_recovery(self):
        """A fetch error neither adds nor resets; a real quote after errors resets to 0 and the rules run again."""
        for name in ("desk", "baseline"):
            with self.subTest(name):
                b = self.book(name)
                self.ticks_run(b, ["empty", "empty", "pool_429", "pool_429", "empty"])
                self.assertEqual(self.ticks(b), 3)
                self.ticks_run(b, ["pool_timeout", "quote"], start=6)
                self.assertEqual(self.ticks(b), 0)
                self.assertEqual(b.positions[FRESH]["last_price"], QUOTE)
                self.assertEqual(self.exit_rows()[-1][1:3], ("HOLD", ""))
                self.assertTrue(self.exit_rows()[-1][3].startswith("pct="))
                self.ticks_run(b, ["fallback_5xx"], start=8)
                self.assertEqual(self.ticks(b), 0)
                self.assertEqual(self.exit_rows()[-1], (name, "HOLD", "fetch_error", "no_quote_ticks=0"))
                b.positions.pop(FRESH)
                b.save()

    def test_unmarked_position_never_sold_and_display_unchanged(self):
        """Open before BL-51: still never sold; a fetch error neither reaches nor clears the 0 display value."""
        b = self.book(old=True)
        self.ticks_run(b, ["empty"] * (N - 1) + ["pool_5xx"] * 3)
        self.assertFalse(report.no_quote_dead(b.positions[FRESH]))
        self.assertNotEqual(report.sell_value(b.positions[FRESH])[0], 0.0)
        self.ticks_run(b, ["empty"] + ["fallback_timeout"] * 3, start=N + 3)
        p = b.positions[FRESH]
        self.assertEqual(self.ticks(b), N)
        self.assertTrue(report.no_quote_dead(p))
        self.assertEqual(report.sell_value(p), (0.0, 100.0))
        self.assertIn(FRESH, b.positions)
        self.assertEqual([r for r in self.rows("trades") if r["side"] == "SELL"], [])

    def test_hold_rows_still_parse(self):
        b = self.book()
        self.ticks_run(b, ["empty", "pool_429", "pool_5xx"])
        tasks = [r for r in self.rows("tasks") if r["stage"] == "EXIT"]
        self.assertEqual([report._kv(r["detail"]) for r in tasks], [{"no_quote_ticks": "1"}] * 3)
        self.assertEqual(alerts.trade_texts(self.root, at(3)), [])       # a HOLD is never an alert
        self.assertEqual(report.book_stats(report.trades(self.root), "desk", "2026-12-08", "2026-12-09")["closes"], 0)

    def test_state_round_trip(self):
        b = self.book()
        self.ticks_run(b, ["empty", "empty", "pool_5xx"])
        again = Book("desk", root=self.root).positions[FRESH]
        self.assertEqual((again["no_quote_exit"], again["no_quote_ticks"]), (True, 2))


if __name__ == "__main__":
    unittest.main()
