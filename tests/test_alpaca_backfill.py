from contextlib import redirect_stdout
import csv
from datetime import datetime, time, timedelta, timezone
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from sector_session.alpaca_backfill import backfill
from sector_session.data import REFERENCE, load_snapshot, sessions
from sector_session.strategy import NY, STEP


DAY = datetime(2025, 11, 28, 13, tzinfo=NY)
DAYS = [DAY.date() - timedelta(days=n) for n in reversed(range(1, 140))
        if (DAY - timedelta(days=n)).weekday() < 5][-90:]
MEMBERSHIP = [*sorted(REFERENCE), "AAA", "BBB", "UNAVAILABLE"]


def write_csv(path, header, data):
    with path.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(header)
        writer.writerows(data)


def inputs(directory):
    write_csv(directory / "calendar.csv", ("date", "close", "replay"),
              [*((d, "16:00", 0) for d in DAYS), (DAY.date(), "13:00", 1)])
    write_csv(directory / "membership.csv", ("date", "symbol", "kind", "sector", "cap"),
              [(DAYS[-5], s, "etf" if s in REFERENCE else "common",
                "" if s in REFERENCE else "XLK", 0 if s in REFERENCE else 10e9)
               for s in MEMBERSHIP])


class AlpacaStub:
    def __init__(self, *, gap_benchmark=False):
        self.requests = []
        self.gap_benchmark = gap_benchmark

    def __call__(self, request):
        self.requests.append(request)
        start = datetime.fromisoformat(request["start"])
        symbols = set(request["symbols"].split(","))
        if request["timeframe"] == "1Day":
            if "page_token" not in request:
                group = symbols & REFERENCE
            else:
                group = symbols - REFERENCE
            bars = {}
            for s in group:
                bars[s] = [{"c": 100 + i if s != "BBB" else 200 - i, "v": 2e6,
                            "t": datetime.combine(d, time(), NY).astimezone(timezone.utc).isoformat()}
                           for i, d in enumerate(DAYS)
                           if not (s == "UNAVAILABLE" and i == 0)]
            return dict(bars=bars, next_page_token=None if "page_token" in request else "next")
        frame = {}
        for s in symbols:
            omit_first = s == "SPY" and self.gap_benchmark or s == "AAA"
            frame[s] = [{"o": 100, "c": 100, "h": 101, "l": 99, "v": 200_000,
                         "t": (start + i * STEP).isoformat()}
                        for i in range(42) if not (omit_first and i == 0)]
        return {"bars": frame}


class AlpacaBackfillTests(unittest.TestCase):
    def test_paginated_read_only_backfill_and_snapshot(self):
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            base = Path(tmp)
            inputs(base)
            target = base / "output"
            fake = AlpacaStub()
            backfill(base, target, fake, now=DAY + timedelta(minutes=15), exclude_incomplete=True)
            self.assertEqual([r["timeframe"] for r in fake.requests], ["1Day", "1Day", "5Min"])
            daily_request, last_request = fake.requests[0], fake.requests[-1]
            self.assertEqual((daily_request["feed"], daily_request["adjustment"],
                              daily_request["asof"]), ("sip", "raw", "-"))
            self.assertEqual(last_request["asof"], "2025-11-28")
            self.assertTrue(REFERENCE <= set(last_request["symbols"].split(",")))
            self.assertIn("AAA", last_request["symbols"].split(","))
            self.assertNotIn("BBB", last_request["symbols"].split(","))
            self.assertNotIn("UNAVAILABLE", load_snapshot(target, DAY.date()))
            self.assertIn("BBB", load_snapshot(target, DAY.date()))
            manifest = json.loads((target / "alpaca-source.json").read_text())
            self.assertEqual(manifest["incomplete_equities_excluded"][str(DAY.date())],
                             {"UNAVAILABLE": 1})
            self.assertEqual(manifest["intraday_missing_or_zero_volume_bars"][str(DAY.date())],
                             {"AAA": 1})
            _, actual_close, _, frames = next(sessions(target))
            self.assertEqual(actual_close, DAY)
            self.assertEqual(len(list(frames)), 42)
            self.assertTrue((target / "membership-source.csv").exists())

    def test_backfill_rejects_recent_tape_and_does_not_publish(self):
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            base = Path(tmp)
            inputs(base)
            target = base / "output"
            fake = AlpacaStub()
            with self.assertRaisesRegex(ValueError, "at least 15 minutes"):
                backfill(base, target, fake, now=DAY + timedelta(minutes=14))
            self.assertFalse(fake.requests)
            self.assertFalse(target.exists())

    def test_no_partial_output_on_warmup_or_benchmark_gap(self):
        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            base = Path(tmp)
            inputs(base)
            target = base / "output"
            now = DAY + timedelta(minutes=16)
            with self.assertRaisesRegex(ValueError, "lacks 1 required prior daily bars"):
                backfill(base, target, AlpacaStub(), now=now)
            self.assertFalse(target.exists())
            with self.assertRaisesRegex(ValueError, "Missing SPY bar"):
                backfill(base, target, AlpacaStub(gap_benchmark=True), now=now,
                         exclude_incomplete=True)
            self.assertFalse(target.exists())
            self.assertEqual(sorted(f.name for f in base.iterdir()), ["calendar.csv", "membership.csv"])
