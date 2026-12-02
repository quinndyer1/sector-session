import csv
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from sector_session.data import adjusted_window, load_snapshot, parse_bar, prepare, read_calendar, sessions
from sector_session.demo import make_demo, write_csv


class MarketDataTests(unittest.TestCase):
    def test_bars_use_explicit_timezones_and_possible_ohlc(self):
        bar = dict(symbol="SPY", end="2024-11-26T14:35:00+00:00", open=10, high=12,
                   low=9, close=11, volume=500, buy_volume=300)
        self.assertEqual(parse_bar(bar).end.hour, 9)
        for bad in (dict(end="2024-11-26T09:35:00"), dict(low=10.1), dict(high=10),
                    dict(volume=float("nan")), dict(buy_volume=501), dict(open=-3)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_bar(dict(bar, **bad))

    def test_overnight_and_historical_splits_change_units(self):
        d1, d2, d3 = [date(2024, 4, day) for day in (1, 2, 3)]
        daily = {(d1, "ABC"): (100, 100), (d2, "ABC"): (50, 200)}
        prices, volumes = adjusted_window(daily, [d1, d2], {(d2, "ABC"): 2, (d3, "ABC"): 2}, d3, "ABC")
        self.assertEqual(prices, [25, 25])
        self.assertEqual(volumes, [400, 400])

    def test_today_and_future_prices_and_metadata_do_not_enter_snapshot(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            make_demo(root)
            day = next(iter(read_calendar(root)))
            initial = load_snapshot(root, day)
            with (root / "history.csv").open() as f:
                reader = csv.DictReader(f)
                history = list(reader)
            for r in history:
                if date.fromisoformat(r["date"]) >= day:
                    r["close"] = "8888"
            write_csv(root / "history.csv", "date,symbol,close,volume",
                      ((r["date"], r["symbol"], r["close"], r["volume"]) for r in history))
            with (root / "membership.csv").open() as f:
                membership = list(csv.DictReader(f))
            with (root / "membership.csv").open("a", newline="") as f:
                writer = csv.writer(f)
                for r in membership:
                    writer.writerow((day, r["symbol"], r["kind"], r["sector"], 450))
            prepare(root)
            self.assertEqual(load_snapshot(root, day), initial)
            following = list(read_calendar(root))[1]
            revised = load_snapshot(root, following)["DEMOA00"]
            self.assertEqual((revised.cap, revised.close), (450, 8888))

    def test_missing_daily_history_and_truncated_session_fail(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            make_demo(root)
            day = list(read_calendar(root))[-1]
            bars = root / "bars" / f"{day}.csv"
            with bars.open() as f:
                lines = [line for line in f if "T13:00:00" not in line]
            bars.write_text("".join(lines))
            with self.assertRaisesRegex(ValueError, "truncated session"):
                for d, _, _, batches in sessions(root):
                    if d == day:
                        list(batches)
            history = root / "history.csv"
            with history.open() as f:
                lines = list(f)
            history.write_text("".join(lines[:1] + lines[2:]))
            with self.assertRaisesRegex(ValueError, "missing mandatory daily"):
                prepare(root)


if __name__ == "__main__":
    unittest.main()
