from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from sector_session.demo import make_demo
from sector_session.engine import Config
from sector_session.research import run, Segment


class ResearchTests(unittest.TestCase):
    def test_cash_costs_benchmark_and_holdout_reconcile(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_demo(root / "data")
            out = root / "report"
            result = run(root / "data", out, 100_000, Config(), holdout=date(2024, 11, 27))
            summary = result["segments"]
            trades = [json.loads(t) for t in (out / "trades.jsonl").read_text().splitlines()]
            self.assertGreater(len(trades), 0)
            for t in trades:
                self.assertGreater(t["estimated_slippage"], 0)
                self.assertAlmostEqual(t["gross_price_pnl"] - t["fees"] - t["estimated_slippage"], t["pnl"])
            net = sum(t["pnl"] for t in trades)
            self.assertAlmostEqual(100000 + net, summary["all"]["ending_equity"])
            self.assertEqual(summary["development"]["ending_equity"], summary["holdout"]["starting_equity"])
            doubled = result["holdout_double_cost"]
            self.assertEqual(summary["holdout"]["starting_equity"], doubled["metrics"]["starting_equity"])
            self.assertEqual(doubled["config"]["slippage_bps"], 2 * Config().slippage_bps)
            self.assertEqual(doubled["metrics"]["sessions"], 2)
            benchmark = 1.
            for line in (out / "sessions.jsonl").read_text().splitlines():
                benchmark *= 1 + json.loads(line)["spy_open_to_close_return"]
            self.assertAlmostEqual(benchmark - 1, summary["all"]["spy_open_to_close_compound_return"])
            with self.assertRaises(FileExistsError):
                run(root / "data", out, 100000, Config())

    def test_truncated_input_does_not_publish_partial_reports(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            make_demo(root / "data")
            path = root / "data" / "bars" / "2024-11-29.csv"
            path.write_text(path.read_text().splitlines()[0] + "\n")
            with self.assertRaises(ValueError):
                run(root / "data", root / "report", 100000, Config())
            self.assertEqual(list(root.iterdir()), [root / "data"])

    def test_drawdown_marks_open_positions_and_preserves_peak_time(self):
        s = Segment(100)
        for stamp, value in (("open", 100), ("bar1", 110), ("bar2", 88), ("bar3", 105)):
            s.mark(value, stamp)
        self.assertAlmostEqual(s.max_drawdown, .20)
        self.assertEqual((s.dd_start, s.dd_end), ("bar1", "bar2"))


if __name__ == "__main__":
    unittest.main()
