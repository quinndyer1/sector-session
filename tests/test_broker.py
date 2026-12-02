"""Paper adapter lifecycle tests. All requests go to an in-memory exchange."""
import sqlite3
import unittest
from datetime import datetime, timedelta

from sector_session.broker import BrokerError, NY, OwnershipError, Router


class Exchange:
    def __init__(self):
        self.now = datetime(2025, 7, 3, 10, 20, 2, tzinfo=NY)
        self.close = self.now.replace(hour=13, minute=0, second=0)
        self.account = dict(id="paper-id", cash="100000", last_equity="100000",
                            equity="100000", buying_power="200000")
        self.positions = []
        self.orders = {}
        self.submitted = []
        self.cancels = []
        self.timeout_after_post = False
        self.quote_overrides = {}

    def latest_quote(self, symbol):
        return dict(symbol=symbol, quote=dict({"t": self.now.isoformat(), "bp": 100.00, "ap": 100.01},
                                              **self.quote_overrides))

    def request(self, method, path, body=None):
        if path == "/clock":
            return dict(timestamp=self.now.isoformat(), next_close=self.close.isoformat(), is_open=True)
        if path == "/account":
            return self.account
        if path == "/positions":
            return list(self.positions)
        if path.startswith("/orders?"):
            open_orders = []
            for order in self.orders.values():
                if order["status"] in {"new", "partially_filled"}:
                    open_orders.append(order)
                open_orders.extend(o for o in order.get("legs", []) if o["status"] == "new")
            return open_orders
        if path.startswith("/orders:by_client_order_id"):
            return next((o for o in self.orders.values() if o["client_order_id"] == path.split("=")[-1]), None)
        if path.startswith("/orders/"):
            oid = path.removeprefix("/orders/").split("?")[0]
            if method == "DELETE":
                self.cancels.append(oid)
                for order in self.orders.values():
                    for o in (order, *(order.get("legs") or [])):
                        if o["id"] == oid:
                            o["status"] = "canceled"
                return None
            return self.orders[oid]
        if path == "/orders" and method == "POST":
            self.submitted.append(body)
            oid = str(len(self.orders) + 1)
            self.orders[oid] = dict(body, id=oid, status="new", filled_qty="0")
            if self.timeout_after_post:
                self.timeout_after_post = False
                raise BrokerError("response lost")
            return self.orders[oid]
        raise AssertionError((method, path))


class RouterTests(unittest.TestCase):
    def setUp(self):
        self.exchange = Exchange()
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.router = Router(self.exchange, self.db)
        stamp = self.exchange.now.replace(second=0).isoformat()
        self.e = dict(event="signal", bar_end=stamp, signal_end=stamp, symbol="ABC", sector="XLK",
                      ceiling=100.029, shares=2000, stop=99.009, score=4)

    def poll(self, *events):
        return self.router.poll(events, self.exchange.now)

    def test_unconfirmed_submission_is_reconciled_across_restart(self):
        self.exchange.timeout_after_post = True
        with self.assertRaisesRegex(BrokerError, "response lost"):
            self.poll(self.e)
        self.router = Router(self.exchange, self.db)
        self.poll(self.e)
        self.assertEqual(len(self.exchange.submitted), 1)
        req = self.exchange.submitted[0]
        self.assertEqual(req["order_class"], "bracket")
        self.assertEqual(req["limit_price"], "100.02")
        self.assertEqual(req["stop_loss"], {"stop_price": "99.00"})
        self.assertEqual(req["take_profit"], {"limit_price": "102.06"})
        self.assertEqual(int(req["qty"]), 199)   # 20% name limit

    def test_flat_paper_account_and_foreign_orders(self):
        self.exchange.positions = [{"symbol": "MANUAL", "qty": "1"}]
        with self.assertRaises(OwnershipError):
            self.poll(self.e)
        self.exchange.positions = []
        self.poll(self.e)
        self.exchange.orders["foreign"] = dict(id="foreign", status="new")
        with self.assertRaises(OwnershipError):
            self.poll()
        self.assertFalse(self.exchange.cancels)

    def test_stale_events_and_simulated_exits_ignored(self):
        self.exchange.now += timedelta(minutes=1)
        self.poll(self.e, {**self.e, "event": "exit"}, {**self.e, "symbol": "SPY"})
        self.assertFalse(self.exchange.submitted)

    def test_expire_entry_without_signals(self):
        self.poll(self.e)
        self.exchange.now += timedelta(minutes=5)
        self.assertEqual(self.poll(), "canceling_expired_entry")
        self.assertEqual(self.exchange.cancels, ["1"])
        self.assertEqual(len(self.exchange.submitted), 1)

    def test_stale_or_invalidated_sip_quote_skips_entry(self):
        for quote in ({"bp": 98.9, "ap": 99.1}, {"ap": 100.03},
                      {"t": (self.exchange.now - timedelta(seconds=8)).isoformat()}):
            self.exchange.quote_overrides = quote
            self.assertEqual(self.poll(self.e), "monitoring")
        self.assertFalse(self.exchange.submitted)

    def test_gap_through_stop_flattens_even_with_visible_bracket_after_restart(self):
        self.poll(self.e)
        self.exchange.orders["1"].update(status="filled", filled_qty="199", filled_avg_price="98.50",
            legs=[dict(id="leg", symbol="ABC", side="sell", type="stop", status="new",
                       qty="199", filled_qty="0", stop_price="99.00")])
        self.exchange.positions = [dict(symbol="ABC", qty="199", qty_available="199", market_value="19500")]
        self.router = Router(self.exchange, self.db)
        self.assertEqual(self.poll(), "waiting_for_cancels")
        self.assertEqual(self.poll(), "closing_position")
        self.assertEqual(self.db.execute("SELECT halt FROM sessions").fetchone()[0], "fill_below_stop")

    def test_partial_fill_cancels_first_then_closes_once(self):
        self.poll(self.e)
        self.exchange.orders["1"].update(status="partially_filled", filled_qty="10")
        self.exchange.positions = [dict(symbol="ABC", qty="10", qty_available="10", market_value="1000")]
        self.assertEqual(self.poll(), "waiting_for_cancels")
        self.assertEqual(self.poll(), "closing_position")
        self.poll()
        self.assertEqual([o["side"] for o in self.exchange.submitted], ["buy", "sell"])
        self.assertEqual(self.exchange.submitted[-1]["qty"], "10")

    def test_early_close_timer_even_with_native_protection(self):
        self.poll(self.e)
        self.exchange.orders["1"].update(status="filled", filled_qty="100", legs=[
            dict(id="stop", symbol="ABC", status="new", type="stop", side="sell", qty="100", filled_qty="0")])
        self.exchange.positions = [dict(symbol="ABC", qty="100", qty_available="100", market_value="10000")]
        self.assertEqual(self.poll(), "monitoring")
        self.exchange.now = self.exchange.close - timedelta(minutes=5)
        self.assertEqual(self.poll(), "waiting_for_cancels")
        self.assertEqual(self.poll(), "closing_position")
        self.assertEqual(self.exchange.submitted[-1]["type"], "market")

    def test_daily_loss_persists_after_restart_and_equity_recovery(self):
        self.poll()
        self.exchange.account["equity"] = "98500"
        self.assertEqual(self.poll(self.e), "halted")
        self.router = Router(self.exchange, self.db)
        self.exchange.account["equity"] = "101000"
        self.assertEqual(self.poll(self.e), "halted")
        self.assertFalse(self.exchange.submitted)
