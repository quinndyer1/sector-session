import json
import tempfile
import unittest
from datetime import date
from pathlib import Path

from sector_session.data import batches, load_snapshot, read_calendar
from sector_session.demo import make_demo
from sector_session.paper import PaperSession, pack


class PaperRecoveryTests(unittest.TestCase):
    def test_interruption_with_open_risk_and_redelivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            make_demo(path)
            d = date(2024, 11, 26)
            daily, close = load_snapshot(path, d), read_calendar(path)[d]
            archive = [json.loads(pack(batch)) for batch in batches(path, d, close, daily)]
            def open_book(name, equity=100000):
                return PaperSession(path / name, daily, equity, close)
            reference = open_book("reference.sqlite")
            for batch in archive:
                reference.accept(batch)
            book = open_book("resume.sqlite")
            for batch in archive[:11]:
                book.accept(batch)
            self.assertTrue(book.session.pending)
            book.close()
            resumed = open_book("resume.sqlite")
            self.assertEqual(resumed.accept(archive[10]), [])
            revised = [dict(row, volume=row["volume"] + 1) for row in archive[10]]
            with self.assertRaisesRegex(ValueError, "Conflicting"):
                resumed.accept(revised)
            for batch in archive[11:]:
                resumed.accept(batch)
            self.assertEqual(resumed.session.trades, reference.session.trades)
            self.assertEqual(resumed.session.equity, reference.session.equity)
            self.assertEqual(list(resumed.db.execute("SELECT payload FROM events")),
                             list(reference.db.execute("SELECT payload FROM events")))
            resumed.close()
            reference.close()
            with self.assertRaisesRegex(ValueError, "different"):
                open_book("resume.sqlite", 99999)
