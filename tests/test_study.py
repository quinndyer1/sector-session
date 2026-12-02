import csv
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from sector_session.compare import compare
from sector_session.data import REFERENCE, calendar_rows
from sector_session.demo import make_demo
from sector_session.strategy import NY, STEP
from sector_session.study import _session_tape, study


class HistoricalReplayTests(unittest.TestCase):
    @staticmethod
    def read(path):
        with path.open() as stream:
            return list(csv.DictReader(stream))

    def prepare_fixture(self, scratch):
        source = scratch / "demo"
        make_demo(source)
        bars = {}
        daily = self.read(source / "history.csv")
        for day, (_, replay) in calendar_rows(source).items():
            if not replay:
                continue
            path = source / "bars" / f"{day}.csv"
            bars[day] = self.read(path)
            with path.open("w", newline="") as file:
                fields = ("symbol", "end", "open", "high", "low", "close", "volume")
                writer = csv.DictWriter(file, fields, extrasaction="ignore")
                writer.writeheader()
                writer.writerows(bars[day])

        def fetch(query):
            start = datetime.fromisoformat(query["start"]).astimezone(NY)
            end = datetime.fromisoformat(query["end"]).astimezone(NY)
            symbols = set(query["symbols"].split(","))
            rows = {}
            if query["timeframe"] == "1Day":
                for row in daily:
                    day = date.fromisoformat(row["date"])
                    sym = row["symbol"]
                    if sym in symbols and start.date() <= day <= end.date():
                        rows.setdefault(sym, []).append(dict(t=day.isoformat() + "T05:00:00Z",
                                                             c=row["close"], v=row["volume"]))
            else:
                for row in bars[start.date()]:
                    sym = row["symbol"]
                    if sym in symbols:
                        stamp = datetime.fromisoformat(row["end"]) - STEP
                        rows.setdefault(sym, []).append(dict(
                            t=stamp.isoformat(), o=row["open"], h=row["high"], l=row["low"],
                            c=row["close"], v=row["volume"]))
            return {"bars": rows}

        return source, fetch

    def test_matches_existing_replay_and_reuses_past_data(self):
        with TemporaryDirectory() as tmp:
            scope = Path(tmp)
            source, fetch = self.prepare_fixture(scope)
            expected = compare(source, scope / "compare", date(2024, 11, 26))
            results = study(source, scope / "study", fetch, workers=3, cache=scope / "cache",
                            now=datetime(2024, 12, 1, tzinfo=timezone.utc))
            for policy in ("filtered", "unrestricted"):
                actual = results["costs"]["base"][policy]["all"]
                self.assertEqual(actual["trades"], expected[policy]["trades"])
                self.assertAlmostEqual(actual["net_pnl"], expected[policy]["net_pnl"])
                self.assertGreater(actual["trades"], 0)
                self.assertEqual(actual, results["costs"]["base"][policy]["2024"])

            def unexpected_fetch(_):
                self.fail("The completed historical request should have been cached")

            repeated = study(source, scope / "cached-study", unexpected_fetch, workers=2,
                             cache=scope / "cache", now=datetime(2024, 12, 1, tzinfo=timezone.utc))
            self.assertEqual(results, repeated)

    def test_missing_candidate_is_removed_before_either_replay(self):
        with TemporaryDirectory() as tmp:
            scope = Path(tmp)
            source, fetch = self.prepare_fixture(scope)

            def with_gaps(query):
                result = fetch(query)
                if query["timeframe"] == "5Min":
                    day = query["asof"]
                    if day == "2024-11-29":
                        result["bars"]["SPY"].pop()
                    elif day == "2024-11-27":
                        result["bars"]["DEMOA00"].pop()
                return result

            results = study(source, scope / "study", with_gaps, use_existing_history=True,
                            now=datetime(2024, 12, 1, tzinfo=timezone.utc))
            self.assertEqual(results["excluded_sessions"], {"2024-11-29": {"SPY": 1}})
            report = scope / "study"
            for label in ("base", "double_cost"):
                for policy in ("filtered", "unrestricted"):
                    paths = report / label / policy
                    trades = [json.loads(r) for r in (paths / "trades.jsonl").read_text().splitlines()]
                    self.assertTrue(any(r["symbol"] == "DEMOA00" for r in trades))
                    self.assertNotIn("DEMOA00", {r["symbol"] for r in trades if r["date"] == "2024-11-27"})
                    covered = json.loads((paths / "sessions.jsonl").read_text().splitlines()[-1])
                    self.assertEqual(covered["date"], "2024-11-27")

    def test_intraday_pagination_preserves_valid_early_close(self):
        close = datetime(2025, 11, 28, 13, tzinfo=NY)
        calls = []

        def supply(params):
            calls.append(params)
            start = datetime.fromisoformat(params["start"])
            group = {"SPY"} if len(calls) == 1 else REFERENCE - {"SPY"}
            return dict(bars={s: [dict(t=(start + STEP * i).isoformat(), o=1, h=2, l=1, c=1, v=5)
                                  for i in range(42)] for s in group},
                        next_page_token="page2" if len(calls) == 1 else None)

        tape = _session_tape(supply, REFERENCE, close, None)
        self.assertEqual(calls[1]["page_token"], "page2")
        self.assertEqual(len(tape.frames), 42)
        self.assertTrue(all(len(b) == len(REFERENCE) for b in tape.frames))
        self.assertFalse(tape.reference_gaps)
        self.assertFalse(tape.candidate_gaps)


if __name__ == "__main__":
    unittest.main()
