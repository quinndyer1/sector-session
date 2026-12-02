import csv
from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from sector_session.compare import compare
from sector_session.demo import make_demo


class ComparisonTests(unittest.TestCase):
    def test_same_holdout_capital_and_bars_selectively_remove_gate(self):
        with TemporaryDirectory() as scratch:
            data = Path(scratch) / "data"
            out = Path(scratch) / "study"
            make_demo(data)
            day = date(2024, 11, 29)
            snapshot = data / "snapshots" / f"{day}.csv"
            with snapshot.open(newline="") as stream:
                reader = csv.DictReader(stream)
                fields = reader.fieldnames
                rows = list(reader)
            # Remove sector momentum while retaining leader data, bars and setups.
            for row in rows:
                if row["kind"] == "etf":
                    row["ret5"] = "0"
            with snapshot.open("w", newline="") as stream:
                writer = csv.DictWriter(stream, fields)
                writer.writeheader()
                writer.writerows(rows)
            result = compare(data, out, day, equity=35000.)
            filtered, unrestricted = result["filtered"], result["unrestricted"]
            self.assertEqual(filtered["trades"], 0)
            self.assertGreater(unrestricted["trades"], 0)
            self.assertEqual(filtered["starting_equity"], unrestricted["starting_equity"])
            self.assertEqual(unrestricted["starting_equity"], 35000)
            self.assertEqual(filtered["no_trade_day_fraction"], 1)
            self.assertEqual(unrestricted["no_trade_day_fraction"], 0)
            self.assertEqual(filtered["first_session"], day.isoformat())
            self.assertEqual(filtered["sessions"], 1)
            self.assertEqual(result["filtered_minus_unrestricted"]["trades"], -unrestricted["trades"])
            self.assertEqual(json.loads((out / "comparison.json").read_text()), result)
