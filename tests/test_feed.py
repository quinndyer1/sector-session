import csv
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from sector_session.feed import download, frames, live
from sector_session.strategy import NY, STEP

OPEN = datetime(2025, 11, 28, 9, 30, tzinfo=NY)  # post-Thanksgiving early close


def raw(start):
    return {"t": start.isoformat(), "o": 100, "h": 102, "l": 99, "c": 101, "v": 5500}


class FeedTests(unittest.TestCase):
    def test_symbol_first_pagination_and_utc_window(self):
        calls = []
        def fetch(q):
            calls.append(q)
            if "page_token" not in q:
                return {"bars": {"ABC": [raw(OPEN), raw(OPEN+STEP)]}, "next_page_token": "next"}
            return {"bars": {"SPY": [raw(OPEN), raw(OPEN+STEP)]}, "next_page_token": None}
        data = list(frames(fetch, {"SPY", "ABC"}, OPEN, OPEN+STEP*2))
        self.assertEqual([[r["symbol"] for r in batch] for batch in data], [["ABC", "SPY"]]*2)
        self.assertEqual(data[0][0]["end"], "2025-11-28T09:35:00-05:00")
        self.assertEqual(calls[0]["end"], "2025-11-28T14:39:59.999999Z")
        self.assertEqual(calls[1]["page_token"], "next")
        self.assertEqual((calls[0]["asof"], calls[0]["feed"], calls[0]["adjustment"]),
                         ("2025-11-28", "sip", "raw"))

    def test_atomic_download_preserves_working_copy_on_missing_spy(self):
        with TemporaryDirectory() as root:
            target = Path(root)/"bars"/"day.csv"
            target.parent.mkdir()
            target.write_text("existing")
            with self.assertRaisesRegex(ValueError, "Missing SPY"):
                download(lambda _: {"bars": {"SPY": [raw(OPEN)]}}, ["SPY"],
                         OPEN, OPEN+STEP*2, target, OPEN+STEP*3)
            self.assertEqual(target.read_text(), "existing")
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_atomic_early_close_session(self):
        close = OPEN.replace(hour=13, minute=0)
        data = [raw(OPEN+i*STEP) for i in range(42)]
        with TemporaryDirectory() as root:
            path = Path(root)/"day.csv"
            download(lambda _: {"bars": {"SPY": data}}, ["SPY"], OPEN, close, path, close+STEP)
            with path.open() as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual(len(rows), 42)
            self.assertEqual(rows[-1]["end"], close.isoformat())
            self.assertNotIn("buy_volume", rows[-1])

    def test_delayed_delivery_never_publishes_a_stale_frame(self):
        clock = [OPEN+STEP+timedelta(seconds=6)]
        def fetch(_):
            clock[0] += timedelta(seconds=80)
            return {"bars": {"SPY": [raw(OPEN)]}}
        stream = live(fetch, ["SPY"], OPEN, OPEN+STEP, now=lambda: clock[0])
        with self.assertRaisesRegex(ValueError, "deadline"):
            next(stream)

    def test_live_checks_completeness_before_request(self):
        clock = [OPEN]
        def sleep(seconds):
            clock[0] += timedelta(seconds=seconds)
        def fetch(_):
            self.assertGreater(clock[0], OPEN+STEP)
            return {"bars": {"SPY": [raw(OPEN)]}}
        batch, = live(fetch, ["SPY"], OPEN, OPEN+STEP, now=lambda: clock[0], sleep=sleep)
        self.assertEqual(batch[0]["end"], (OPEN+STEP).isoformat())

    def test_duplicate_bars_rejected_and_never_forward_fill(self):
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            list(frames(lambda q: {"bars": {"SPY": [raw(OPEN), raw(OPEN)]}},
                        {"SPY"}, OPEN, OPEN+STEP))


if __name__ == "__main__":
    unittest.main()
