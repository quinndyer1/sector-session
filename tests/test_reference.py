import csv
from datetime import date
from pathlib import Path
import tempfile
import unittest

from sector_session.reference import (CALENDAR, CORPORATE_ACTIONS, create_calendar,
                                      get_splits, write_reference)


class HistoricalReferenceTests(unittest.TestCase):
    def test_calendar_uses_prior_sessions_and_early_close(self):
        def fetch(url, params):
            self.assertEqual(url, CALENDAR)
            self.assertEqual(params["date_type"], "TRADING")
            return [{"date": day, "open": "09:30", "close": close}
                    for day, close in [("2026-11-20", "16:00"), ("2026-11-23", "16:00"),
                                       ("2026-11-24", "16:00"), ("2026-11-25", "16:00"),
                                       ("2026-11-27", "13:00"), ("2026-11-30", "16:00")]]
        rows = create_calendar(fetch, date(2026, 11, 26), date(2026, 11, 30), warmup=2)
        self.assertEqual([(r["date"], r["replay"]) for r in rows], [
            ("2026-11-24", 0), ("2026-11-25", 0), ("2026-11-27", 1), ("2026-11-30", 1)])
        self.assertEqual(rows[2]["close"], "13:00")

    def test_ex_date_not_process_date_and_pagination(self):
        def fetch(url, params):
            self.assertEqual(url, CORPORATE_ACTIONS)
            self.assertEqual(params["types"], "forward_split,reverse_split")
            # Use an ex-date different from the queried process date.
            process = date(2024, 6, 13)
            if not params["start"] <= process <= params["end"]:
                return {"corporate_actions": None, "next_page_token": None}
            if not params.get("page_token"):
                return {"corporate_actions": {"forward_splits": [
                    dict(symbol="ABC", ex_date="2024-06-10", process_date=str(process),
                         new_rate=4, old_rate=1, id="late"),
                    dict(symbol="Z", ex_date="2024-06-10", process_date=str(process),
                         new_rate=4, old_rate=1)]}, "next_page_token": "next"}
            return {"corporate_actions": {"reverse_splits": [
                dict(symbol="DEF", ex_date="2024-06-14", process_date=str(process),
                     new_rate=1, old_rate=5),
                dict(symbol="ABC", ex_date="2024-06-17", process_date=str(process),
                     new_rate=1, old_rate=5)]}}
        rows, report = get_splits(fetch, {"ABC", "DEF"}, date(2024, 6, 3), date(2024, 6, 14),
                                  observed=date(2024, 6, 20))
        self.assertEqual(rows, [dict(date="2024-06-10", symbol="ABC", ratio=4),
                                dict(date="2024-06-14", symbol="DEF", ratio=0.2)])
        self.assertEqual(report["actions_processed_after_ex_date"][0]["source_id"], "late")
        self.assertEqual(sum(r["pages"] for r in report["requests_by_process_date"]), 3)

    def test_missing_known_split_fails_and_does_not_create_partial_seed(self):
        def fetch(url, params):
            if url == CALENDAR:
                return [{"date": day, "open": "09:30", "close": "16:00"}
                        for day in ["2024-06-07", "2024-06-10"]]
            return {"corporate_actions": {}, "next_page_token": None}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with (root / "membership.csv").open("w") as stream:
                writer = csv.writer(stream)
                writer.writerow(["symbol"])
                writer.writerow(["NVDA"])
            with self.assertRaisesRegex(ValueError, "issuer's NVDA"):
                write_reference(root, date(2024, 6, 10), date(2024, 6, 10), fetch,
                                warmup=1, observed=date(2024, 6, 11))
            self.assertEqual([p.name for p in root.iterdir()], ["membership.csv"])
