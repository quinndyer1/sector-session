import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sector_session.strategy import Bar, Daily, SECTORS, activate, shortlist, signal


START = datetime(2024, 6, 3, 9, 35, tzinfo=ZoneInfo("America/New_York"))


def candle(symbol, i, o, h, l, c, v=1000, buy=None):
    return Bar(symbol, START + timedelta(minutes=5*i), o, h, l, c, v, buy)


def snapshot(symbol, kind, sector):
    return Daily(symbol, sector, kind, 100, 2e9, 600000, .02, .08, 95, 99, 98)


def sector_universe():
    data = {s: replace(snapshot(s, "etf", s), ret20=.01, ret5=0)
            for s in (*SECTORS, "SPY")}
    data["XLK"] = replace(data["XLK"], ret20=.02, ret5=.005)
    for i in range(20):
        name = f"S{i}"
        data[name] = replace(snapshot(name, "reit" if i == 0 else "common", "XLK"),
                             ret20=0 if i < 12 else -.01, sma50=100)
    return data


class RegimeTests(unittest.TestCase):
    def test_thresholds_include_exact_boundaries_and_zero_stock_return(self):
        data = sector_universe()
        data["penny"] = replace(data["S0"], symbol="penny", close=4.99)
        passed, audit = shortlist(data)
        tech = next(row for row in audit if row["sector"] == "XLK")
        self.assertEqual(passed, {"XLK"})
        self.assertEqual(len(audit), 11)
        self.assertEqual((tech["breadth_total"], tech["breadth_passing"]), (20, 12))
        data["S0"] = replace(data["S0"], sma50=100.01)
        self.assertEqual(shortlist(data)[0], set())

    def test_missing_etf_invalidates_relative_ranking(self):
        data = sector_universe()
        del data["XLB"]
        with self.assertRaisesRegex(ValueError, "XLB"):
            shortlist(data)

    def test_same_time_activation_and_exact_relative_threshold(self):
        data = sector_universe()
        market = candle("SPY", 8, 100, 101, 99, 100.5)
        tech = candle("XLK", 8, 100, 101, 99, 100.75)
        def gate(bar):
            return activate({"XLK"}, data, {"SPY": market, "XLK": bar})
        self.assertEqual(gate(tech), {"XLK"})
        self.assertEqual(gate(replace(tech, end=tech.end-timedelta(minutes=5))), set())
        self.assertEqual(gate(replace(tech, close=100.74)), set())
        market = replace(market, close=98)
        self.assertEqual(gate(replace(tech, close=99.5)), set())


class EntryTests(unittest.TestCase):
    def setUp(self):
        self.history = [candle("S", i, 101, 101.1, 100.9, 101) for i in range(8)]
        self.history.append(candle("S", 8, 101, 101.55, 100.95, 101.5, 2000))
        self.d = snapshot("S", "common", "XLK")
        self.spy = snapshot("SPY", "etf", "SPY")
        self.tech = snapshot("XLK", "etf", "XLK")
        self.market = candle("SPY", 8, 100, 101, 100, 100.1)
        self.sector = candle("XLK", 8, 100, 101, 100, 100.5)

    def check_signal(self):
        return signal(self.history, self.d, self.market, self.sector, self.spy, self.tech)

    def test_breakout_and_real_trade_sides(self):
        result = self.check_signal()
        self.assertEqual(result.setup, "breakout")
        self.assertLess(result.stop, 100.9)
        self.history[-1] = replace(self.history[-1], buy_volume=990)
        self.assertIsNone(self.check_signal())
        self.history[-1] = replace(self.history[-1], buy_volume=1100)
        self.assertEqual(self.check_signal().setup, "breakout")

    def test_no_entry_with_hole_or_stale_sector_or_weak_participation(self):
        original = self.history[-1]
        self.history[-1] = replace(original, volume=1499)
        self.assertIsNone(self.check_signal())
        self.history[-1] = original
        self.sector = replace(self.sector, end=self.market.end-timedelta(minutes=5))
        self.assertIsNone(self.check_signal())
        self.sector = replace(self.sector, end=self.market.end)
        self.history[4] = self.history[3]
        self.assertIsNone(self.check_signal())

    def test_failure_requires_close_above_floor_and_stop_under_the_sweep(self):
        self.history[-1] = candle("S", 8, 101, 101.2, 100.7, 101.16, 2000)
        result = self.check_signal()
        self.assertEqual(result.setup, "failed_breakdown")
        self.assertLess(result.stop, 100.7)
        self.history[-1] = replace(self.history[-1], close=100.8)
        self.assertIsNone(self.check_signal())

    def test_pullback_in_earlier_impulse(self):
        self.history[5:] = [
            candle("S", 5, 101, 102.1, 100.9, 102, 1800),
            candle("S", 6, 102, 102.02, 101.5, 101.6, 700),
            candle("S", 7, 101.6, 101.65, 101.32, 101.42, 600),
            candle("S", 8, 101.42, 101.85, 101.4, 101.82, 2100),
        ]
        result = self.check_signal()
        self.assertEqual(result.setup, "pullback")
        self.assertLess(result.stop, 101.32)

    def test_double_test_requires_observed_delta_reversals(self):
        self.history[5:] = [
            candle("S", 5, 101, 101.05, 100.84, 100.96, 1000, 410),
            candle("S", 6, 100.96, 101.3, 100.95, 101.2, 1000, 580),
            candle("S", 7, 101.1, 101.12, 100.9, 101.0, 1000, 410),
            candle("S", 8, 101, 101.4, 100.97, 101.36, 2000, 1400),
        ]
        result = self.check_signal()
        self.assertEqual(result.setup, "double_test_flow")
        self.assertLess(result.stop, 100.84)
        self.history[5] = replace(self.history[5], buy_volume=None)
        result = self.check_signal()
        self.assertTrue(result is None or result.setup != "double_test_flow")


if __name__ == "__main__":
    unittest.main()
