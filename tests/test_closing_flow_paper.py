import unittest
from datetime import date
from decimal import Decimal as D
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sector_session.broker import BrokerError
from sector_session.closing_flow_assets import dated_assets, observation, resolve
from sector_session.closing_flow_paper import (
    allocations, at, ensure_order, manage, oid, usable_short,
)


DAY = date(2026, 12, 4)


class PaperVenue:
    def __init__(self):
        self.orders = {}
        self.positions = {}
        self.sent = []
        self.now = at(DAY, 15, 25)
        self.reject_moc = False
        self.ambiguous = False

    def request(self, method, path, body=None):
        route = urlsplit(path)
        if route.path == "/clock":
            return {"timestamp": self.now.isoformat(), "is_open": self.now.hour < 16}
        if route.path == "/positions":
            return [{"symbol": s, "qty": str(abs(q)), "side": "long" if q > 0 else "short"}
                    for s,q in self.positions.items() if q]
        if route.path.endswith(":by_client_order_id"):
            return self.orders.get(parse_qs(route.query)["client_order_id"][0])
        if route.path == "/orders" and method == "GET":
            return [r for r in self.orders.values() if r["status"] == "accepted"]
        if route.path == "/orders" and method == "POST":
            self.sent.append(dict(body))
            if self.reject_moc and body["time_in_force"] == "cls":
                raise BrokerError("POST /orders HTTP 422")
            if self.ambiguous and body["time_in_force"] == "cls":
                raise BrokerError("POST /orders unavailable")
            return self.put(body, filled=body["qty"] if body["time_in_force"] == "ioc" else "0")
        raise AssertionError((method, path))

    def put(self, body, filled):
        cid = body["client_order_id"]
        existing = dict(body, id=cid, filled_qty=str(filled), status="filled" if filled == body["qty"] else "accepted")
        self.orders[cid] = existing
        if int(filled):
            s = body["symbol"]
            self.positions[s] = self.positions.get(s, 0) + int(filled)*(1 if body["side"] == "buy" else -1)
        return existing

    def entry(self, ticker, side, qty):
        return ensure_order(self, DAY, ticker, "entry", side, qty, order_type="limit", tif="ioc", limit=D("30"))


class ClosingFlowTests(unittest.TestCase):
    def test_rounded_issuer_assets_can_identify_an_ambiguous_price_date(self):
        read = lambda _: '{"ticker":"IRE","points":[["2026-12-02",64252051,"aum.json"],["2026-11-30",56560702,"aum.json"]]}'
        self.assertEqual(dated_assets("IRE", "$64.25M", date(2026, 12, 3), read), date(2026, 12, 2))
        self.assertIsNone(dated_assets("IRE", "$64.25M", date(2026, 12, 1), read))

    def test_prior_exact_aum_wins_and_share_fallback_translates_reverse_split(self):
        prior, old = date(2026, 12, 3), date(2026, 12, 1)
        known = observation("MSTU", old, "issuer", asset=1000, shares=100)
        exact = observation("MSTU", prior, "etfiq", asset=2500, basis="etfiq")
        raw = {("MSTU", prior):D(45), ("MSTU", old):D(5)}
        split = {("MSTU", prior):D(45), ("MSTU", old):D(50)}
        action = {"reverse_splits":[{"symbol":"MSTU","ex_date":"2026-12-03","new_rate":1,"old_rate":10}]}
        out, _ = resolve([known], prior, raw, split, action)
        self.assertEqual(D(out["MSTU"]["aum"]), D(450))
        self.assertEqual(out["MSTU"]["method"], "shares_times_prior_close")
        out, _ = resolve([known, exact], prior, raw, split, action)
        self.assertEqual(D(out["MSTU"]["aum"]), D(2500))
        self.assertEqual(out["MSTU"]["method"], "prior_day_aum")

    def test_undocumented_split_unit_mismatch_does_not_use_old_shares(self):
        prior, old = date(2026, 12, 3), date(2026, 12, 1)
        known = observation("MSTU", old, "issuer", shares=100)
        raw = {("MSTU", prior):D(45), ("MSTU", old):D(5)}
        split = {("MSTU", prior):D(45), ("MSTU", old):D(50)}
        out, missing = resolve([known], prior, raw, split, {})
        self.assertNotIn("MSTU", out)
        self.assertIn("MSTU", missing)

    def test_weights_cap_before_rounding_and_short_buying_power(self):
        legs = dict(MSTR=dict(omega=D("-.10"), side="sell", quote=(D(99),D(100))),
                    IREN=dict(omega=D(".01"), side="buy", quote=(D(39),D(40))))
        sizes = allocations(legs, D(100000), D(100000))
        self.assertEqual(sizes["MSTR"]["target_weight"], D(".5"))
        self.assertLessEqual(sizes["MSTR"]["quantity"]*D(103), D(50000))
        self.assertEqual(sizes["IREN"]["target_weight"], D(1)/11)

    def test_price_screen_requires_borrow_and_both_prior_and_current_lows(self):
        asset = {"shortable": True, "easy_to_borrow": True}
        account = {"shorting_enabled": True}
        info = dict(prior_close=D(100), prior_low=D(98), earlier_close=D(100))
        self.assertTrue(usable_short(asset, account, info, D(91), True))
        self.assertFalse(usable_short(asset, account, info, D(90), True))
        self.assertFalse(usable_short(dict(asset, easy_to_borrow=False), account, info, D(98), True))

    def test_retry_uses_existing_entry_and_actual_short_fill_gets_a_buy_moc(self):
        venue = PaperVenue()
        a = venue.entry("MSTR", "sell", 12)
        self.assertEqual(venue.entry("MSTR", "sell", 12)["id"], a["id"])
        self.assertEqual(len(venue.sent), 1)
        partial = venue.orders[oid(DAY, "MSTR", "entry")]
        partial.update(filled_qty="7", status="canceled")
        venue.positions["MSTR"] = -7
        manage(venue, DAY, "iex", None)
        self.assertEqual(venue.sent[-1]["side"], "buy")
        self.assertEqual(venue.sent[-1]["qty"], "7")
        self.assertEqual(venue.sent[-1]["time_in_force"], "cls")
        manage(venue, DAY, "iex", None)
        self.assertEqual(len(venue.sent), 2)

    def test_rejected_moc_closes_in_regular_session(self):
        venue = PaperVenue()
        venue.entry("IREN", "buy", 8)
        venue.reject_moc = True
        manage(venue, DAY, "iex", None)
        self.assertEqual([x["time_in_force"] for x in venue.sent], ["ioc", "cls", "day"])
        self.assertEqual(venue.sent[-1]["side"], "sell")

    def test_ambiguous_moc_and_unattributed_positions_do_not_duplicate_exit(self):
        venue = PaperVenue()
        venue.entry("BMNR", "buy", 8)
        venue.ambiguous = True
        manage(venue, DAY, "iex", None)
        self.assertEqual([x["time_in_force"] for x in venue.sent], ["ioc", "cls"])
        venue.positions["BMNR"] = 7
        manage(venue, DAY, "iex", None)
        self.assertEqual(len(venue.sent), 2)

    def test_cancelled_moc_uses_an_after_hours_same_day_limit(self):
        venue = PaperVenue()
        venue.entry("BMNR", "buy", 8)
        manage(venue, DAY, "iex", None)
        venue.orders[oid(DAY, "BMNR", "moc")]["status"] = "canceled"
        venue.now = at(DAY, 16, 2)
        with patch("sector_session.closing_flow_paper.qualified_quote", return_value=(D(30),D(31))), \
             patch("sector_session.closing_flow_paper.quotes", return_value={}):
            manage(venue, DAY, "iex", None)
        self.assertTrue(venue.sent[-1]["extended_hours"])
        self.assertEqual(venue.sent[-1]["type"], "limit")
        self.assertEqual(venue.sent[-1]["qty"], "8")


if __name__ == "__main__":
    unittest.main()
