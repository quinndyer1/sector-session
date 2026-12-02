"""Route fresh signals to a dedicated Alpaca paper account and supervise it."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .engine import Config, NY
from .strategy import SECTORS

PAPER = "https://paper-api.alpaca.markets/v2"
DATA = "https://data.alpaca.markets/v2"
ENTRY_TTL = timedelta(seconds=30)
FINAL = {"filled", "canceled", "expired", "rejected", "replaced"}
CENT = Decimal("0.01")


class OwnershipError(RuntimeError):
    """Requires operator reconciliation before any further account action."""


class BrokerError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class PaperAPI:
    def __init__(self):
        self.client = build_opener(NoRedirect)
        self.headers = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
                        "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"],
                        "Content-Type": "application/json"}

    def latest_quote(self, symbol):
        return self._request(DATA, "GET", "/stocks/" + quote(symbol, safe="") + "/quotes/latest?feed=sip")

    def request(self, method, path, body=None):
        return self._request(PAPER, method, path, body)

    def _request(self, origin, method, path, body=None):
        req = Request(origin + path, method=method, headers=self.headers,
                      data=json.dumps(body).encode() if body is not None else None)
        try:
            with self.client.open(req, timeout=4) as response:
                raw = response.read()
                return json.loads(raw) if raw else None
        except HTTPError as error:
            if error.code == 404 and path.startswith("/orders:by_client_order_id?"):
                return None
            raise BrokerError(f"{method} {path.split('?')[0]} HTTP {error.code}") from None
        except (TimeoutError, URLError, OSError) as error:
            raise BrokerError(f"{method} {path.split('?')[0]} unavailable") from error


def stamp(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.utcoffset() is None:
        raise ValueError("timestamp requires UTC offset")
    return result.astimezone(NY)


def number(value):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite number")
    return result


def log(event, **values):
    print(json.dumps({"event": event, **values}), flush=True)


class Router:
    def __init__(self, api, db, config=Config()):
        self.api, self.db, self.config = api, db, config
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS owner (account_id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS sessions (day TEXT PRIMARY KEY, baseline REAL, halt TEXT);
            CREATE TABLE IF NOT EXISTS intents
              (cid TEXT PRIMARY KEY, day TEXT, symbol TEXT, sector TEXT, side TEXT,
               expires TEXT, qty INTEGER, broker_id TEXT, state TEXT);
        """)
        if "stop_price" not in {row[1] for row in db.execute("PRAGMA table_info(intents)")}:
            db.execute("ALTER TABLE intents ADD COLUMN stop_price REAL")
            db.commit()

    def _halt(self, day, reason):
        cur = self.db.execute("UPDATE sessions SET halt=? WHERE day=? AND halt IS NULL", (reason, day))
        self.db.commit()
        if cur.rowcount:
            log("router_halt", day=day, reason=reason)

    def _send(self, day, symbol, sector, side, expires, qty, order):
        seq = self.db.execute("SELECT count(*) FROM intents WHERE day=? AND symbol=? AND side=?",
                              (day, symbol, side)).fetchone()[0]
        key = hashlib.sha256(f"{day}:{symbol}:{side}:{seq}".encode()).hexdigest()[:28]
        cid = "ss1-" + key
        planned_stop = order.get("stop_loss", {}).get("stop_price")
        self.db.execute(
            """INSERT INTO intents(cid,day,symbol,sector,side,expires,qty,state,stop_price)
               VALUES(?,?,?,?,?,?,?,'unconfirmed',?)""",
            (cid, day, symbol, sector, side, expires.isoformat(), qty, planned_stop))
        self.db.commit()  # An unconfirmed intent is resolved through a read, never replayed.
        payload = dict(order, symbol=symbol, qty=str(qty), side=side, client_order_id=cid, time_in_force="day")
        response = self.api.request("POST", "/orders", payload)
        if response.get("client_order_id") != cid:
            raise BrokerError("unexpected submit acknowledgement")
        self.db.execute("UPDATE intents SET broker_id=?, state=? WHERE cid=?",
                        (response["id"], response["status"], cid))
        self.db.commit()
        log("paper_order", symbol=symbol, side=side, qty=qty, client_order_id=cid)

    def _reconcile(self, day):
        rows = self.db.execute("SELECT * FROM intents WHERE day=? ORDER BY rowid", (day,)).fetchall()
        known, unresolved, entries, exits = {}, False, {}, {}
        for r in rows:
            oid = r["broker_id"]
            if not oid:
                found = self.api.request("GET", "/orders:by_client_order_id?client_order_id=" + quote(r["cid"]))
                if not found:
                    unresolved = True
                    continue
                oid = found["id"]
            order = self.api.request("GET", "/orders/" + quote(oid, safe="") + "?nested=true")
            if order["client_order_id"] != r["cid"] or order["symbol"] != r["symbol"] or order["side"] != r["side"]:
                raise OwnershipError("broker identity disagrees with journal")
            for o in [order, *(order.get("legs") or [])]:
                known[o["id"]] = o
            collection = entries if r["side"] == "buy" else exits
            collection[r["symbol"]] = (r, order)
            self.db.execute("UPDATE intents SET broker_id=?,state=? WHERE cid=?", (oid, order["status"], r["cid"]))
        self.db.commit()
        return known, unresolved, entries, exits

    def poll(self, events, now=None):
        """Reconcile account and enforce timers even when events is empty."""
        poll_started = time.monotonic()
        local_now = now or datetime.now(timezone.utc)
        clock = self.api.request("GET", "/clock")
        t = stamp(clock["timestamp"])
        if abs((local_now - t).total_seconds()) > 15:
            raise BrokerError("broker clock is stale or local clock differs")
        day = t.date().isoformat()
        close = stamp(clock["next_close"])
        acct = self.api.request("GET", "/account")
        positions = {p["symbol"]: p for p in self.api.request("GET", "/positions")}
        orders = self.api.request("GET", "/orders?status=open&limit=500&nested=false")
        owner = self.db.execute("SELECT account_id FROM owner").fetchone()
        if owner is None:
            if positions or orders:
                raise OwnershipError("first initialization requires an empty dedicated paper account")
            self.db.execute("INSERT INTO owner VALUES(?)", (acct["id"],))
        elif acct["id"] != owner[0]:
            raise OwnershipError("account ID differs from journal")
        prior = self.db.execute("SELECT MAX(day) FROM sessions").fetchone()[0]
        if prior and day != prior and (orders or positions):
            raise OwnershipError("overnight activity requires manual reconciliation")
        equity = number(acct["equity"])
        baseline = number(acct["last_equity"])
        if min(equity, baseline) <= 0:
            raise BrokerError("invalid account equity")
        self.db.execute("INSERT OR IGNORE INTO sessions VALUES(?,?,NULL)", (day, baseline))
        self.db.commit()
        baseline = self.db.execute("SELECT baseline FROM sessions WHERE day=?", (day,)).fetchone()[0]
        known, unclear, entries, exits = self._reconcile(day)
        if any(o["id"] not in known for o in orders) or len(orders) >= 500:
            raise OwnershipError("unrecognized open order or truncated order list")
        for sym, p in positions.items():
            if sym not in entries or not 0 < number(p["qty"]) <= entries[sym][0]["qty"]:
                raise OwnershipError("unexpected position or quantity in dedicated account")
        if not clock["is_open"]:
            if orders or positions or unclear:
                raise OwnershipError("market closed with unresolved exposure, inspect paper account")
            return "closed"
        # Time spent fetching account state counts against each signal deadline.
        t += timedelta(seconds=time.monotonic() - poll_started)
        if t >= close - timedelta(minutes=5):
            self._halt(day, "session_flatten")
        if equity <= baseline * (1 - self.config.daily_loss_fraction):
            self._halt(day, "daily_loss")
        if unclear:
            self._halt(day, "unconfirmed_submission")
        for sym, (r, o) in entries.items():
            if o["status"] == "partially_filled":
                self._halt(day, "partial_parent")
            elif o["status"] not in FINAL and t >= stamp(r["expires"]):
                if o["status"] != "pending_cancel":
                    self.api.request("DELETE", "/orders/" + quote(o["id"], safe=""))
                return "canceling_expired_entry"
        for sym, p in positions.items():
            row, parent = entries[sym]
            stop_price = row["stop_price"]
            if stop_price is None:
                # Existing journals can recover the original stop from the native bracket.
                stop_price = next((leg.get("stop_price") for leg in parent.get("legs") or []
                                   if leg.get("type") == "stop"), None)
            average = parent.get("filled_avg_price") or p.get("avg_entry_price")
            if average is not None and stop_price is not None and number(average) <= number(stop_price):
                self._halt(day, "fill_below_stop")
            protective = [o for o in orders if o["symbol"] == sym and o["side"] == "sell"
                          and o["type"] == "stop" and o["status"] in {"new", "accepted", "partially_filled"}
                          and number(o["qty"]) - number(o["filled_qty"]) >= number(p["qty"])]
            if not protective:
                self._halt(day, "protection_unconfirmed")
        halt = self.db.execute("SELECT halt FROM sessions WHERE day=?", (day,)).fetchone()[0]
        if halt:
            # Cancel bracket orders and confirm removal before closing stock.
            exit_ids = {o["id"] for _, o in exits.values()}
            cancel = [o for o in orders if o["id"] not in exit_ids]
            if cancel:
                cancel.sort(key=lambda o: (o["side"] != "buy", o["id"]))
                o = next((o for o in cancel if o["status"] not in {"pending_cancel", "held"}), None)
                if o:
                    self.api.request("DELETE", "/orders/" + quote(o["id"], safe=""))
                return "waiting_for_cancels"
            for sym, p in positions.items():
                prev = exits.get(sym)
                pending_exit = self.db.execute(
                    "SELECT 1 FROM intents WHERE symbol=? AND day=? AND side='sell' AND broker_id IS NULL",
                    (sym, day)).fetchone()
                if pending_exit or (prev and prev[1]["status"] not in FINAL):
                    continue
                # Re-read after cancels and fills have settled. qty_available can
                # be zero if the venue still reserves shares for an exiting order.
                pos = {v["symbol"]: v for v in self.api.request("GET", "/positions")}.get(sym)
                if pos is None:
                    continue
                qty = number(pos["qty"])
                if qty <= 0 or not qty.is_integer() or number(pos["qty_available"]) != qty:
                    continue
                if prev and prev[1]["status"] == "filled":
                    raise OwnershipError("position still visible after confirmed close fill")
                self._send(day, sym, entries[sym][0]["sector"], "sell", close, int(qty), {"type": "market"})
                return "closing_position"
            return "halted"
        if (acct.get("trading_blocked") or acct.get("account_blocked") or
                t < t.replace(hour=10, minute=15, second=0, microsecond=0) or
                t >= close - timedelta(minutes=30)):
            return "monitoring"
        open_ids = {o["id"] for o in orders}
        for sym, (_, parent) in entries.items():
            if parent["status"] not in FINAL and parent["id"] not in open_ids:
                return "waiting_for_consistent_broker_state"
            if parent["status"] == "filled" and sym not in positions:
                if any(o["id"] in open_ids for o in (parent.get("legs") or [])):
                    return "waiting_for_consistent_broker_state"
        if time.monotonic() - poll_started > 15:
            return "delayed_account_snapshot"
        return self._enter(events, t, day, baseline, acct, positions, orders, entries, poll_started)

    def _enter(self, events, t, day, baseline, acct, positions, orders, entries, poll_started):
        config = self.config
        entered_at = time.monotonic()
        pending = [o for o in orders if o["side"] == "buy"]
        exposed = set(positions) | {o["symbol"] for o in pending}
        # Reserve buying power for pending buys in both gross and cash budgets.
        reserved = sum((number(o["qty"]) - number(o["filled_qty"])) * number(o["limit_price"]) for o in pending)
        equity = number(acct["equity"])
        invested = sum(abs(number(v["market_value"])) for v in positions.values())
        cash = min(number(acct["cash"]) - reserved, number(acct["buying_power"]))
        if len(exposed) >= config.max_positions or len(entries) >= config.max_trades:
            return "capacity"
        candidates = []
        for e in events:
            try:
                if e.get("event") != "signal":
                    continue
                end = stamp(e["signal_end"])
                symbol, sector = e["symbol"], e["sector"]
                score = number(e["score"])
                if (not 0 <= (t - end).total_seconds() <= 30 or end.minute % 5 or end.second or end.microsecond
                        or stamp(e["bar_end"]) != end or sector not in SECTORS or symbol in entries
                        or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,9}", symbol)
                        or symbol in (*SECTORS, "SPY")):
                    continue
                limit = Decimal(str(number(e["ceiling"]))).quantize(CENT, rounding=ROUND_DOWN)
                stop = Decimal(str(number(e["stop"]))).quantize(CENT, rounding=ROUND_DOWN)
                if not Decimal(1) <= stop < limit or type(e["shares"]) is not int or e["shares"] <= 0:
                    continue
                candidates.append((-score, symbol, sector, end, limit, stop, e["shares"]))
            except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
                continue
        for _, sym, sector, end, limit, stop, desired in sorted(candidates):
            if sum(entries[s][0]["sector"] == sector for s in exposed) >= config.max_per_sector:
                continue
            price = float(limit)
            unit_risk = price - float(stop) * (1 - config.slippage_bps / 10000) + 2 * config.fee_per_share
            budget = min(cash, config.max_name_fraction * equity,
                         config.max_gross_fraction * equity - reserved - invested)
            qty = min(desired, int(budget / (price + config.fee_per_share)),
                      int(config.risk_per_trade * min(baseline, equity) / unit_risk))
            if qty < 1:
                continue
            observed = self.api.latest_quote(sym)
            current = t + timedelta(seconds=time.monotonic() - entered_at)
            if time.monotonic() - poll_started > 15:
                return "delayed_account_snapshot"
            if current - end >= ENTRY_TTL:
                return "expired_signal"
            try:
                if observed["symbol"] != sym:
                    continue
                q = observed["quote"]
                if not 0 <= (current - stamp(q["t"])).total_seconds() <= 5:
                    continue
                bid, ask = number(q["bp"]), number(q["ap"])
            except (KeyError, AttributeError, TypeError, ValueError):
                continue
            if not float(stop) < bid <= ask <= float(limit):
                continue
            target = (limit + (limit - stop) * Decimal(str(config.target_r))).quantize(CENT, rounding=ROUND_UP)
            self._send(day, sym, sector, "buy", end + ENTRY_TTL, qty, {
                "type": "limit", "limit_price": str(limit), "order_class": "bracket",
                "stop_loss": {"stop_price": str(stop)}, "take_profit": {"limit_price": str(target)}})
            return "submitted"
        return "monitoring"


def read_signals(path, offset):
    events = []
    if not path.exists():
        return events, offset
    with path.open("rb") as f:
        if f.seek(0, 2) < offset:
            offset = 0
        f.seek(offset)
        for raw in f:
            if not raw.endswith(b"\n"):
                break
            offset += len(raw)
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict) and obj.get("event") == "signal":
                    events.append(obj)
            except (ValueError, UnicodeError):
                log("invalid_signal_line", byte_offset=offset)
    return events, offset


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--signals", type=Path, required=True, help="append-only strategy audit JSONL")
    parser.add_argument("--state", type=Path, required=True, help="private persistent SQLite journal")
    parser.add_argument("--config", type=Path, help="Same JSON Config overrides as the strategy")
    parser.add_argument("--dedicated-paper-account", required=True, action="store_true")
    args = parser.parse_args()
    args.state.parent.mkdir(parents=True, exist_ok=True)
    with Path(str(args.state) + ".lock").open("a") as lock, sqlite3.connect(args.state) as db:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        config = Config(**json.loads(args.config.read_text())) if args.config else Config()
        router = Router(PaperAPI(), db, config)
        offset, recent = 0, []
        while True:
            try:
                received, offset = read_signals(args.signals, offset)
            except OSError as exc:
                log("signal_file_unavailable", detail=str(exc))
                received = []
            recent.extend(received)
            now = datetime.now(timezone.utc)
            valid = []
            for event in recent:
                try:
                    if 0 <= (now - stamp(event["signal_end"])).total_seconds() <= 30:
                        valid.append(event)
                except (KeyError, ValueError, AttributeError, TypeError):
                    continue
            recent = valid
            try:
                router.poll(recent)
            except (BrokerError, TimeoutError, KeyError, TypeError, ValueError) as exc:
                print(f"Paper broker unavailable: {exc}. Reconciling on next poll.", file=sys.stderr, flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
