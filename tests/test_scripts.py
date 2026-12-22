"""Unit tests for the data scripts (stdlib unittest, no network).

    python -m unittest discover -s tests -v
"""
import contextlib
import datetime as dt
import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fetch_prices as fp  # noqa: E402
import fetch_set_info as fs  # noqa: E402
import backtest as bt  # noqa: E402
import weekly_summary as ws  # noqa: E402


def doc_from_closes(closes, start="2024-01-01", vol=1000):
    d0 = dt.date.fromisoformat(start)
    bars = [[(d0 + dt.timedelta(days=i)).isoformat(), c, c, c, c, vol] for i, c in enumerate(closes)]
    return {"symbol": "TEST", "name": "Test", "bars": bars}


class TestIndicators(unittest.TestCase):
    def test_sma(self):
        self.assertEqual(fp.sma([1, 2, 3, 4], 2), 3.5)
        self.assertIsNone(fp.sma([1], 2))
        self.assertEqual(fp.sma_at([1, 2, 3, 4], 2, 1), 2.5)

    def test_rsi_extremes(self):
        self.assertEqual(fp.rsi(list(range(1, 40))), 100.0)
        self.assertLess(fp.rsi(list(range(40, 1, -1))), 1)
        self.assertIsNone(fp.rsi([1, 2, 3]))

    def test_score_trend(self):
        up = [10 * 1.003 ** i for i in range(260)]
        down = [10 * 0.997 ** i for i in range(260)]
        self.assertEqual(fp.score_at(up), 6)
        self.assertEqual(fp.score_at(down), 0)
        self.assertEqual(fp.TREND_LABELS[fp.score_at(up)], "strong_up")

    def test_crossed(self):
        fast = [1, 1, 1, 3]
        slow = [2, 2, 2, 2]
        f = lambda k: fast[-1 - k]
        s = lambda k: slow[-1 - k]
        self.assertEqual(fp.crossed(f, s, 3), 1)
        self.assertEqual(fp.crossed(s, f, 3), -1)


class TestMetrics(unittest.TestCase):
    def test_uptrend_metrics(self):
        m = fp.metrics(doc_from_closes([10 * 1.003 ** i for i in range(300)]), bench_ret3m=0.0)
        self.assertEqual(m["trend"], "strong_up")
        self.assertGreater(m["r3m"], 0)
        self.assertEqual(m["rs3m"], m["r3m"])
        self.assertIn("high52", m["signals"])
        self.assertEqual(len(m["score_hist"]), fp.SCORE_HISTORY)
        self.assertAlmostEqual(m["pos52"], 100.0)

    def test_enter_uptrend_signal(self):
        # long decline then a sharp rally: trend label should flip into an uptrend recently
        closes = [20 * 0.996 ** i for i in range(250)] + [7.3 * 1.03 ** i for i in range(12)]
        m = fp.metrics(doc_from_closes(closes))
        self.assertIn(m["trend"], fp.UPTREND | {"side"})
        if m["trend"] in fp.UPTREND and m["trend_prev"] not in fp.UPTREND:
            self.assertIn("enter_up", m["signals"])

    def test_volume_spike(self):
        d = doc_from_closes([10.0] * 60)
        d["bars"][-1][5] = 5000
        self.assertIn("vol_spike", fp.metrics(d)["signals"])

    def test_short_history(self):
        m = fp.metrics(doc_from_closes([5.0, 5.5]))
        self.assertEqual(m["chg"], 10.0)
        self.assertIsNone(m["ma200"])
        self.assertIsNone(fp.metrics(doc_from_closes([5.0])))


class TestClosesOnly(unittest.TestCase):
    BARS = {"2026-12-21": ["2026-12-21"], "2026-12-22": ["2026-12-22"]}

    def days(self, hour, minute, tz=fp.ICT):
        return sorted(fp.final_bars(self.BARS, dt.datetime(2026, 12, 22, hour, minute, tzinfo=tz)))

    def test_today_dropped_before_cutoff(self):
        self.assertEqual(self.days(11, 0), ["2026-12-21"])
        self.assertEqual(self.days(17, 14), ["2026-12-21"])

    def test_today_kept_from_cutoff(self):
        self.assertEqual(self.days(17, 15), ["2026-12-21", "2026-12-22"])
        self.assertEqual(self.days(23, 59), ["2026-12-21", "2026-12-22"])

    def test_utc_now_converted(self):
        self.assertEqual(self.days(10, 20, dt.timezone.utc), ["2026-12-21", "2026-12-22"])  # 17:20 Thai
        self.assertEqual(self.days(10, 0, dt.timezone.utc), ["2026-12-21"])  # 17:00 Thai

    def test_flag_controls_filter(self):
        class Morning(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 22, 11, 0, tzinfo=tz)

        ts = [int(dt.datetime(2026, 12, d, 10, 0, tzinfo=fp.ICT).timestamp()) for d in (21, 22)]
        quote = {k: [1.0, 1.0] for k in ("open", "high", "low", "close", "volume")}
        res = {"meta": {}, "timestamp": ts, "indicators": {"quote": [quote]}}
        fake = types.SimpleNamespace(date=dt.date, datetime=Morning, timedelta=dt.timedelta, timezone=dt.timezone)
        for closes_only, want in ((False, ["2026-12-21", "2026-12-22"]), (True, ["2026-12-21"])):
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(fp, "PRICES", Path(tmp)), \
                    mock.patch.object(fp, "fetch_chart", return_value=res), mock.patch.object(fp, "dt", fake):
                doc, ok = fp.update_symbol("TEST", False, None, closes_only)
            self.assertTrue(ok)
            self.assertEqual([b[0] for b in doc["bars"]], want)


class TestHelpers(unittest.TestCase):
    def test_reserved_windows_names(self):
        self.assertEqual(fp.price_path("COM7").name, "COM7_.json")
        self.assertEqual(fp.price_path("^SET50.BK").name, "_SET50.BK.json")
        self.assertEqual(fs.detail_path("CON").name, "CON_.json")

    def test_yahoo_ticker(self):
        self.assertEqual(fp.yahoo_ticker("WHA"), "WHA.BK")
        self.assertEqual(fp.yahoo_ticker("^SET50.BK"), "^SET50.BK")

    def test_to_bars_skips_nulls(self):
        res = {"meta": {"gmtoffset": 25200}, "timestamp": [1760000000, 1760086400],
               "indicators": {"quote": [{"open": [1, None], "high": [1, 2], "low": [1, 2], "close": [1, None], "volume": [5, 6]}]}}
        _, bars, divs = fp.to_bars(res)
        self.assertEqual(len(bars), 1)
        self.assertEqual(divs, {})

    def test_merge_divs_dedupes_repeats(self):
        out = fp.merge_divs({"2022-01-28": 0.3}, {"2022-02-01": 0.3, "2023-02-03": 0.3})
        self.assertEqual(out, [["2022-01-28", 0.3], ["2023-02-03", 0.3]])


class TestDividends(unittest.TestCase):
    EVS = [
        {"type": "XD", "xdate": "2026-05-11", "amount": 0.14, "pay": "2026-05-28", "period": ["2025-01-01", "2025-12-31"]},
        {"type": "XD", "xdate": "2025-11-27", "amount": 0.07, "pay": "2025-12-12", "period": ["2025-01-01", "2025-09-30"]},
        {"type": "XD", "xdate": "2025-05-07", "amount": 0.12, "period": ["2024-01-01", "2024-12-31"]},
        {"type": "XR", "xdate": "2024-03-01", "ratio": "3 : 1", "price": 1.0},
    ]

    def test_div_by_year_uses_period_end(self):
        self.assertEqual(fs.div_by_year(self.EVS), {"2024": 0.12, "2025": 0.21})

    def test_projection_repeats_last_year(self):
        proj = fs.project_dividends(self.EVS, "2026-10-18")
        self.assertEqual([(e["xdate"], e["amount"], e["est"]) for e in proj],
                         [("2026-11-27", 0.07, True), ("2027-05-11", 0.14, True)])
        self.assertEqual(proj[0]["pay"], "2026-12-12")

    def test_projection_prefers_announced(self):
        evs = self.EVS + [{"type": "XD", "xdate": "2026-11-20", "amount": 0.09, "pay": "2026-12-05"}]
        proj = fs.project_dividends(evs, "2026-10-18")
        self.assertEqual([(e["xdate"], e["est"]) for e in proj], [("2026-11-20", False), ("2027-05-11", True)])

    def test_events_normalise(self):
        raw = [{"caType": "XR", "xdate": "2024-11-15T00:00:00+07:00", "ratio": "3 : 1", "price": 0.6,
                "rightsFor": "Common Stocks", "beginSubscription": "2024-12-09T00:00:00+07:00", "endSubscription": None}]
        e = fs.events(raw)[0]
        self.assertEqual(e["type"], "XR")
        self.assertEqual(e["xdate"], "2024-11-15")
        self.assertEqual(e["sub"], ["2024-12-09", None])


class TestBacktest(unittest.TestCase):
    def test_score_series_matches_score_at(self):
        import random
        rnd = random.Random(1)
        closes = [10.0]
        for _ in range(400):
            closes.append(max(0.5, closes[-1] * (1 + rnd.gauss(0, 0.02))))
        series = bt.score_series(closes)
        for back in (0, 1, 5, 37, 150):
            self.assertEqual(series[len(closes) - 1 - back], fp.score_at(closes, back))

    def test_spearman(self):
        self.assertAlmostEqual(bt.spearman([1, 2, 3, 4], [10, 20, 30, 40]), 1.0)
        self.assertAlmostEqual(bt.spearman([1, 2, 3, 4], [4, 3, 2, 1]), -1.0)
        self.assertIsNone(bt.spearman([1, 1, 1], [1, 2, 3]))

    def test_dividend_booking_and_total_return(self):
        dates = ["2024-01-01", "2024-01-02", "2024-01-04", "2024-01-05"]
        closes = [10.0, 10.0, 9.5, 9.5]
        per_bar = bt.dividends_on_bars(dates, closes, [("2024-01-03", 0.5), ("2023-12-01", 1.0)])
        self.assertEqual(per_bar, [0.0, 0.0, 0.5, 0.0])   # XD on a holiday -> next bar; pre-history ignored
        tr = bt.total_return_index(closes, per_bar)
        self.assertAlmostEqual(tr[-1], 10.0)               # price drop on XD offset by the dividend

    def test_dividend_cap(self):
        per_bar = bt.dividends_on_bars(["a", "b"], [1.0, 1.0], [("b", 0.5)])
        self.assertEqual(per_bar, [0.0, 0.0])              # 50% of price -> treated as data mismatch

    def test_trailing_yield(self):
        dates = ["2024-01-01", "2024-06-01", "2025-01-02"]
        y = bt.trailing_yield(dates, [10.0, 10.0, 10.0], [0.0, 0.5, 0.0])
        self.assertEqual(y, [0.0, 5.0, 5.0])
        y = bt.trailing_yield(dates + ["2025-06-02"], [10.0] * 4, [0.0, 0.5, 0.0, 0.0])
        self.assertEqual(y[-1], 0.0)                       # dropped out of the 365-day window

    def test_max_drawdown(self):
        self.assertAlmostEqual(bt.max_drawdown([1.0, 1.2, 0.6, 1.5]), -0.5)

    def test_stats(self):
        st = bt.stats([0.1, -0.1, 0.2], [0.05, -0.2, 0.1])
        self.assertEqual(st["n"], 3)
        self.assertAlmostEqual(st["hit"], 66.7)
        self.assertEqual(bt.stats([], []), {"n": 0})


class TestWeekly(unittest.TestCase):
    def bars(self, closes):
        return doc_from_closes(closes)["bars"]

    def test_flat_price_is_not_new_high(self):
        b = self.bars([1.0] * 300)
        f = ws.week_facts("X", b, b[-5][0])
        self.assertFalse(f["high52"])
        self.assertFalse(f["low52"])

    def test_strict_new_low(self):
        b = self.bars([2.0] * 296 + [1.9, 1.8, 1.7, 1.6])
        self.assertTrue(ws.week_facts("X", b, b[-5][0])["low52"])

    def test_ma200_whipsaw_not_reported(self):
        # above MA200 at week start, dips below mid-week, ends above -> neither flag
        closes = [1.0] * 294 + [1.1] + [1.05, 0.9, 0.9, 1.05, 1.06]
        b = self.bars(closes)
        f = ws.week_facts("X", b, b[-5][0])
        self.assertFalse(f["below200"])
        self.assertFalse(f["above200"])

    def test_ma200_break_down(self):
        closes = [1.0] * 295 + [1.05, 1.0, 0.95, 0.9, 0.85]
        b = self.bars(closes)
        self.assertTrue(ws.week_facts("X", b, b[-5][0])["below200"])



class TestUniverses(unittest.TestCase):
    CFG = {"holdings": ["AAA", "BBB"], "watchlist": ["CCC", "AAA"], "set100": ["BBB", "DDD", "DDD", "EEE"]}

    def test_backtest_split(self):
        u = bt.split_universes(self.CFG)
        self.assertEqual(u["holdings"], ["AAA", "BBB", "CCC"])
        self.assertEqual(u["set100"], ["BBB", "DDD", "EEE"])
        self.assertEqual(bt.split_universes({"holdings": ["A"]})["set100"], [])

    def test_fetch_extra_only_outside_dashboard(self):
        groups, extra = fp.universe(self.CFG)
        self.assertEqual(groups, {"AAA": "holding", "BBB": "holding", "CCC": "watch"})
        self.assertEqual(extra, ["DDD", "EEE"])       # BBB already a holding -> not extra

    def test_sync_set100_members(self):
        import json
        import tempfile
        import sync_symbols as sy
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(sy.set100_members(d))
            rows = [{"symbol": "ZZZ", "in_SET100": True, "yield": 5}, {"symbol": "AAA", "in_SET100": True},
                    {"symbol": "QQQ", "in_SET100": False}, {"symbol": "NNN"}]
            (Path(d) / "dividend_picks.json").write_text(json.dumps({"rows": rows}), encoding="utf-8")
            self.assertEqual(sy.set100_members(d), ["AAA", "ZZZ"])


def dated(*groups):
    """price_dates() input: dated(("2026-12-18", 3), ...) -> 3 rows of that date, ..."""
    return [{"date": day} for day, n in groups for _ in range(n)]


class TestPriceDates(unittest.TestCase):
    def test_majority_beats_max(self):
        rows = dated(("2026-12-18", 130), ("2026-12-21", 2))
        self.assertEqual(fp.price_dates(rows), ("2026-12-18", {"2026-12-21": 2}))

    def test_all_same_date(self):
        self.assertEqual(fp.price_dates(dated(("2026-12-18", 5))), ("2026-12-18", {}))

    def test_tie_takes_newer(self):
        rows = dated(("2026-12-21", 2), ("2026-12-18", 2))
        self.assertEqual(fp.price_dates(rows), ("2026-12-21", {"2026-12-18": 2}))

    def test_empty(self):
        self.assertEqual(fp.price_dates([]), (None, {}))

    def test_suspended_stock_is_listed_and_others_newest_first(self):
        rows = dated(("2025-03-01", 1), ("2026-12-18", 10), ("2026-12-21", 2))
        as_of, other = fp.price_dates(rows)
        self.assertEqual(as_of, "2026-12-18")
        self.assertEqual(list(other.items()), [("2026-12-21", 2), ("2025-03-01", 1)])


class TestSummaryBuild(unittest.TestCase):
    """main() / weekly build() on a temp data dir (no network, real data untouched)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        prices = self.dir / "prices"
        prices.mkdir()
        for target, name, value in ((fp, "PRICES", prices), (fp, "SUMMARY", self.dir / "summary.json"),
                                    (fp, "SYMBOLS", self.dir / "symbols.json"), (ws, "DATA", self.dir)):
            p = mock.patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        fp.SYMBOLS.write_text(json.dumps({"holdings": ["AAA", "BBB", "CCC"]}), encoding="utf-8")
        # 2026-12-18 is the last bar of most symbols; CCC has one more day
        for sym, days in (("TDEX", 10), ("AAA", 10), ("BBB", 10), ("CCC", 11)):
            fp.price_path(sym).write_text(json.dumps(doc_from_closes([10.0] * days, start="2026-12-09")),
                                          encoding="utf-8")

    def rebuild(self):
        with mock.patch.object(sys, "argv", ["fetch_prices.py", "--no-fetch"]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(fp.main(), 0)
        return json.loads(fp.SUMMARY.read_text(encoding="utf-8")), out.getvalue()

    def test_dates_in_output(self):
        # doc_from_closes names every doc TEST; only the dates matter here
        s, printed = self.rebuild()
        self.assertEqual(s["as_of"], "2026-12-18")
        self.assertEqual(s["other_dates"], {"2026-12-19": 1})
        self.assertEqual(list(s)[:3], ["generated", "as_of", "other_dates"])
        self.assertIn("1 at other dates", printed)

    def test_no_fetch_keeps_generated(self):
        fp.SUMMARY.write_text(json.dumps({"generated": "2026-12-18T18:15+07:00"}), encoding="utf-8")
        self.assertEqual(self.rebuild()[0]["generated"], "2026-12-18T18:15+07:00")

    def test_event_window_starts_at_run_date(self):
        class RunDay(dt.datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 23, 9, 0, tzinfo=tz)

        row = {"symbol": "AAA", "date": "2026-12-18", "close": 10.0, "trend": "side", "signals": [], "r1w": 0.0}
        fp.SUMMARY.write_text(json.dumps({"as_of": "2026-12-18", "rows": [row]}), encoding="utf-8")
        xdates = ["2026-12-21", "2026-12-23", "2026-12-24", "2027-01-09", "2027-01-10"]
        (self.dir / "set_info.json").write_text(
            json.dumps({"upcoming": [{"symbol": "AAA", "type": "XD", "xdate": x} for x in xdates]}), encoding="utf-8")
        fake = types.SimpleNamespace(date=dt.date, datetime=RunDay, timedelta=dt.timedelta)
        with mock.patch.object(ws, "dt", fake):
            w = ws.build()
        self.assertEqual([e["xdate"] for e in w["events"]], ["2026-12-24", "2027-01-09"])
        self.assertEqual(w["week"][1], "2026-12-18")


if __name__ == "__main__":
    unittest.main()
