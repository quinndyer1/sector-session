import unittest
from dataclasses import replace
from datetime import datetime
from unittest.mock import patch

from sector_session.engine import BAR, NY, Config, Session
from sector_session.strategy import Bar, Daily, SECTORS, Signal


class ExecutionTests(unittest.TestCase):
    close = datetime(2025, 7, 3, 13, tzinfo=NY)   # NYSE early close
    gate = close.replace(hour=10, minute=15)

    def run_to_gate(self, config=Config(), extra_stock=False):
        etfs = {s: Daily(s, s, "etf", 100, 0, 0, 0, 0, 100, 100, 100) for s in (*SECTORS, "SPY")}
        stocks = ["A", "B"] if extra_stock else ["A"]
        for s in stocks:
            etfs[s] = Daily(s, "XLK", "common", 100, 1e10, 5e6, .1, .2, 90, 98, 95)
        session = Session(etfs, 100000, self.close, config)
        self.symbols = ["SPY", "XLK", *stocks]
        with patch("sector_session.engine.activate", return_value={"XLK"}), patch(
            "sector_session.engine.signal",
            side_effect=lambda h, d, *rest: Signal(d.symbol, "test", 99, 5 if d.symbol == "B" else 1)
        ):
            while session.next_end <= self.gate:
                session.step(self.batch(session))
        return session

    def batch(self, session, **changes):
        bars = {s: Bar(s, session.next_end, 100, 100.2, 99.8, 100, 10000) for s in self.symbols}
        for symbol, fields in changes.items():
            bars[symbol] = replace(bars[symbol], **fields)
        return bars

    def test_signal_cannot_fill_its_own_bar_and_collision_uses_stop(self):
        session = self.run_to_gate()
        self.assertFalse(session.positions)
        self.assertEqual(len(session.pending), 1)
        session.step(self.batch(session, A=dict(high=105, low=98, volume=1e7)))
        trade, = session.trades
        self.assertEqual(trade["entry_time"], self.gate.isoformat())
        self.assertEqual(trade["reason"], "stop")
        self.assertEqual(trade["shares"], 100)   # 1% of signal volume, not fill-bar volume
        self.assertAlmostEqual(trade["entry"], 100.02)
        self.assertAlmostEqual(trade["exit"], 99 * .9998)
        self.assertAlmostEqual(trade["pnl"], 100 * (trade["exit"] - trade["entry"]) - 1)
        self.assertAlmostEqual(trade["r_multiple"], -1)
        self.assertAlmostEqual(session.cash, 100000 + trade["pnl"])

    def test_gap_through_stop_exceeds_planned_loss(self):
        session = self.run_to_gate()
        session.step(self.batch(session))
        session.step(self.batch(session, A=dict(open=90, high=91, low=89, close=90)))
        trade, = session.trades
        self.assertLess(trade["r_multiple"], -5)
        self.assertLessEqual(trade["exit"], 90)
        self.assertTrue(session.halted)

    def test_reject_missing_position_then_retry_same_batch(self):
        session = self.run_to_gate()
        session.step(self.batch(session))
        retry_at = session.next_end
        bars = self.batch(session)
        del bars["A"]
        with self.assertRaisesRegex(ValueError, "held symbol"):
            session.step(bars)
        self.assertEqual(session.next_end, retry_at)
        self.assertIn("A", session.positions)
        session.step(self.batch(session))

    def test_gap_cancels_pending_order(self):
        session = self.run_to_gate()
        session.step(self.batch(session, A=dict(open=102, high=103, low=101, close=102)))
        self.assertFalse(session.positions)
        self.assertFalse(session.trades)
        self.assertTrue(any(e.get("reason") == "open_outside_entry_range" for e in session.audit))

    def test_price_unrealized_loss_locks_and_flattens_next_open(self):
        session = self.run_to_gate(Config(daily_loss_fraction=.0005))
        session.step(self.batch(session, A=dict(close=99.45, low=99.3)))
        self.assertTrue(session.halted)
        self.assertIn("A", session.positions)
        self.assertFalse(session.pending)
        session.step(self.batch(session))
        trade, = session.trades
        self.assertEqual(trade["reason"], "daily_loss")

    def test_priority_sector_cap_and_early_close(self):
        session = self.run_to_gate(extra_stock=True)
        session.step(self.batch(session))
        self.assertEqual(set(session.positions), {"B"})
        self.assertTrue(any(e.get("reason") == "sector_limit" for e in session.audit))
        while not session.closed:
            session.step(self.batch(session))
        trade, = session.trades
        self.assertEqual(trade["exit_time"], (self.close - BAR).isoformat())
        self.assertEqual(trade["reason"], "session_flatten")
        self.assertAlmostEqual(session.equity, 100000 + trade["pnl"])
        self.assertFalse(session.positions)
        self.assertEqual(session.last_end, self.close)

    def test_gapped_batch_rejected_before_any_state_mutation(self):
        session = self.run_to_gate()
        session.step(self.batch(session))
        batch = self.batch(session)
        invalid = {s: replace(b, end=b.end + BAR) for s, b in batch.items()}
        cash = session.cash
        with self.assertRaisesRegex(ValueError, "expected completed bar"):
            session.step(invalid)
        self.assertEqual(session.cash, cash)
        self.assertIn("A", session.positions)

    def test_costs_and_cash_limits_in_position_size(self):
        config = Config(max_name_fraction=.01, max_gross_fraction=.01)
        session = self.run_to_gate(config)
        session.step(self.batch(session))
        pos = session.positions["A"]
        self.assertEqual(pos.shares, 9)
        self.assertGreaterEqual(session.cash, 0)
        self.assertLessEqual(pos.initial_risk, session.opening_equity * config.risk_per_trade)


if __name__ == "__main__":
    unittest.main()
