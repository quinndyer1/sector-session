from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from sector_session.alpaca_m2_paper import (
    BOOK, Journal, SessionError, allocation, compute_signal, create_plan, free_cash, run,
)
from sector_session.broker import BrokerError
from sector_session.feed import utc_stamp
from sector_session.strategy import NY

D = Decimal
TODAY = date(2026, 12, 4)
SESSIONS = [
    TODAY - timedelta(days=i) for i in reversed(range(55))
    if (TODAY - timedelta(days=i)).weekday() < 5
]
PREVIOUS = SESSIONS[-26:-1]


def bars(params):
    assert params["feed"] == "sip" and params["adjustment"] == "split"
    assert params["timeframe"] == "1Day"
    assert params["start"] == utc_stamp(datetime.combine(PREVIOUS[0], time.min, NY))
    assert params["end"] < utc_stamp(datetime.combine(TODAY, time.min, NY))
    return {"bars": {"SPY": [
        {"t": utc_stamp(datetime.combine(day, time.min, NY)),
         "c": "101.20" if i % 2 else "100.00"} for i, day in enumerate(PREVIOUS)
    ]}}


class Broker:
    def __init__(self, *, initial=None, slow_ack=False):
        self.cash = D("10000") if initial is None else D("0")
        self.value = {} if initial is None else initial.copy()
        self.orders = {}
        self.writes = []
        self.slow_ack = slow_ack

    def _request(self, *args):
        raise BrokerError("Optional IEX quote unavailable")

    def account(self):
        return dict(id="alpaca-paper-test", status="ACTIVE",
                    equity=str(self.cash + sum(self.value.values())),
                    cash=str(self.cash), buying_power=str(self.cash * 2),
                    non_marginable_buying_power=str(self.cash))

    def request(self, method, path, payload=None):
        url = urlsplit(path)
        resource = url.path
        if method == "POST":
            assert resource == "/orders"
            side, symbol, cid = (payload[k] for k in ("side", "symbol", "client_order_id"))
            assert cid not in self.orders and symbol in BOOK
            self.writes.append((side, symbol))
            if side == "sell":
                notional = D(payload["qty"]) * 100
                remaining = self.value[symbol] - notional
                if remaining:
                    self.value[symbol] = remaining
                else:
                    self.value.pop(symbol)
                self.cash += notional
            else:
                notional = D(payload["notional"])
                self.cash -= notional
                self.value[symbol] = self.value.get(symbol, D("0")) + notional
            order = dict(payload, status="filled", id=cid, filled_qty=str(notional / 100),
                         filled_avg_price="100")
            self.orders[cid] = order
            if self.slow_ack:
                self.slow_ack = False
                raise BrokerError("Submission acknowledgement timed out")
            return order
        assert method == "GET"
        if resource == "/clock":
            return {"timestamp": "2026-12-04T09:32:00-05:00", "is_open": True}
        if resource == "/calendar":
            return [{"date": str(d), "open": "09:30", "close": "16:00"} for d in SESSIONS]
        if resource == "/account":
            return self.account()
        if resource == "/positions":
            return [dict(symbol=k, side="long", qty=str(v / 100), market_value=str(v))
                    for k, v in self.value.items()]
        if resource.startswith("/assets/"):
            return dict(symbol=resource.split("/")[-1], status="active", tradable=True, fractionable=True)
        if resource == "/orders:by_client_order_id":
            return self.orders.get(parse_qs(url.query)["client_order_id"][0])
        if resource == "/orders":
            if parse_qs(url.query)["status"][0] == "open":
                return []
            return list(self.orders.values())
        if resource == "/account/activities/FILL":
            ids = parse_qs(url.query).get("order_id", [])
            if not ids:
                return []
            order = self.orders[ids[0]]
            qty = D(order["filled_qty"])
            number = 2 if order["symbol"] == "SPY" else 1
            return [
                dict(id=f"{order['id']}-{i}", order_id=order["id"], symbol=order["symbol"],
                     side=order["side"], qty=str(qty/number), price="100",
                     type="fill" if i == number else "partial_fill",
                     transaction_time="2026-12-04T14:32:05Z")
                for i in range(1, number + 1)
            ]
        raise AssertionError(path)


class M2PaperTests(unittest.TestCase):
    def test_buffer_and_fully_invested_etf_pairs(self):
        base = dict(equity="10000", cash="0")
        held = {"SPY": dict(value="10000", qty="100", available="100")}
        self.assertTrue(create_plan(base, held, {"target": "1.24"})["hold"])
        trade = create_plan(base, held, {"target": "1.25"})
        self.assertFalse(trade["hold"])
        self.assertEqual(trade["targets"], {"SPY": "8706.25", "UPRO": "1243.75", "SGOV": "0.00"})
        self.assertEqual(allocation(D("0.75")), {"SPY": D(".75"), "UPRO": D(0), "SGOV": D(".25")})
        self.assertEqual(allocation(D("3"))["UPRO"], D("1"))

    def test_gapped_or_current_day_bar_is_rejected(self):
        full = compute_signal(bars, TODAY, dict.fromkeys(SESSIONS))
        self.assertEqual(full["signal_date"], str(PREVIOUS[-1]))
        self.assertEqual(full["bar_count"], 25)

        def missing(params):
            result = bars(params)
            result["bars"]["SPY"].pop()
            return result

        with self.assertRaisesRegex(SessionError, "gap"):
            compute_signal(missing, TODAY, dict.fromkeys(SESSIONS))

        def current(params):
            result = missing(params)
            result["bars"]["SPY"].append({"t": "2026-12-04T05:00:00Z", "c": 100})
            return result

        with self.assertRaisesRegex(SessionError, "unexpected"):
            compute_signal(current, TODAY, dict.fromkeys(SESSIONS))

    def test_sells_before_cash_only_buys_and_retry_uses_broker_ids(self):
        api = Broker(initial={"SGOV": D("10000")}, slow_ack=True)
        with TemporaryDirectory() as folder, patch("sector_session.alpaca_m2_paper.time.sleep"):
            journal = Journal(Path(folder) / "paper_ledger.jsonl")
            run(api, bars, journal)
            self.assertEqual(api.writes, [("sell", "SGOV"), ("buy", "SPY"), ("buy", "UPRO")])
            self.assertGreaterEqual(api.cash, D("50"))
            self.assertEqual(sum(r["event"] == "complete" for r in journal.records), 1)
            fills = [r["fill"] for r in journal.records if r["event"] == "fill"]
            self.assertEqual(len(fills), 4)
            self.assertEqual(sum(f["type"] == "partial_fill" for f in fills), 1)

            # Re-create the interrupted journal after the first fill. The broker
            # already has the orders, so resuming must not send them again.
            kept = journal.records[:2]
            journal.path.write_text("".join(json.dumps(r) + "\n" for r in kept))
            run(api, bars, Journal(journal.path))
            self.assertEqual(len(api.writes), 3)
            retry = Journal(journal.path)
            run(api, bars, retry)
            self.assertEqual(len(api.writes), 3)
            self.assertEqual(sum(r["event"] == "fill" for r in retry.records), 4)

    def test_verify_does_not_submit_orders_and_other_holdings_block_trading(self):
        api = Broker()
        run(api, bars, None, verify=True)
        self.assertFalse(api.writes)
        api = Broker(initial={"OTHER": D("10000")})
        with TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "paper_ledger.jsonl")
            with self.assertRaisesRegex(SessionError, "outside the strategy"):
                run(api, bars, journal)
        self.assertFalse(api.writes)

    def test_does_not_spend_margin_buying_power_or_cash_reserve(self):
        self.assertEqual(free_cash(dict(equity="10000", cash="250", buying_power="10000",
                                        non_marginable_buying_power="10000"), D("10000")), D("200"))
        self.assertEqual(free_cash(dict(equity="10000", cash="30", buying_power="10000"), D("10000")), D("0"))


if __name__ == "__main__":
    unittest.main()
