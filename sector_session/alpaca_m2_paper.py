"""Trade the fixed 25% SPY volatility rule on Alpaca Paper."""
from __future__ import annotations

import argparse
from datetime import date, datetime, time as wall_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from hashlib import sha256
import json
from math import sqrt
import os
from pathlib import Path
from statistics import stdev
import sys
import time
from urllib.parse import quote, urlencode

from .broker import BrokerError, DATA, PaperAPI, stamp
from .feed import Alpaca, utc_stamp
from .strategy import NY

D = Decimal
ZERO = D("0")
ONE = D("1")
BOOK = ("SPY", "UPRO", "SGOV")
TARGET_VOL = D("0.25")
BAND = D("0.25")
CASH_RESERVE = D("0.005")
CENT = D("0.01")
SHARE = D("0.000000001")
MIN_BUY = ONE
PREFIX = "m2p1-"
TRADE_AT = wall_time(9, 31)
STOP_AT = wall_time(9, 50)
TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced", "done_for_day"}


class SessionError(RuntimeError):
    """A condition that prevents a paper session from proceeding."""


def decimal(value):
    result = D(str(value))
    if not result.is_finite():
        raise SessionError("Non-finite number from Alpaca")
    return result


def money(value):
    return format(value, "f")


def get(api, path, **params):
    return api.request("GET", path + ("?" + urlencode(params) if params else ""))


def calendar(api, today):
    dates = get(api, "/calendar", start=today - timedelta(days=65), end=today)
    if not isinstance(dates, list):
        raise SessionError("Unexpected Alpaca calendar response")
    sessions = {date.fromisoformat(r["date"]): r for r in dates}
    if len(dates) != len(sessions):
        raise SessionError("Duplicate session in Alpaca calendar")
    return sessions


def compute_signal(fetch, today, sessions):
    previous = sorted(day for day in sessions if day < today)[-25:]
    if len(previous) != 25:
        raise SessionError("Need 25 completed calendar sessions")
    query = dict(
        symbols="SPY", timeframe="1Day", feed="sip", adjustment="split",
        start=utc_stamp(datetime.combine(previous[0], wall_time.min, NY)),
        end=utc_stamp(datetime.combine(today, wall_time.min, NY) - timedelta(microseconds=1)),
        sort="asc", limit=1000,
    )
    closes, tokens = {}, set()
    while True:
        page = fetch(dict(query))
        bars = page["bars"]
        if set(bars) != {"SPY"}:
            raise SessionError("Missing SPY daily bars from Alpaca SIP")
        for row in bars["SPY"]:
            day = stamp(row["t"]).date()
            close = decimal(row["c"])
            if day in closes or day not in previous or close <= 0:
                raise SessionError("Duplicate, unexpected, or invalid SPY closing bar")
            closes[day] = close
        token = page.get("next_page_token")
        if not token:
            break
        if token in tokens:
            raise SessionError("Repeated Alpaca bars pagination token")
        tokens.add(token)
        query["page_token"] = token
    if sorted(closes) != previous:
        raise SessionError("SPY split-adjusted SIP bars have a gap")
    values = [closes[d] for d in previous[-21:]]
    risk = stdev(float(later / earlier - ONE) for earlier, later in zip(values, values[1:])) * sqrt(252)
    target = D("3") if risk == 0 else min(D("3"), max(D("0.5"), TARGET_VOL / decimal(risk)))
    return {"signal_date": str(previous[-1]), "bar_count": len(closes),
            "volatility": risk, "target": money(target)}


def allocation(target):
    if target >= ONE:
        upro = (target - ONE) / 2
        return {"SPY": ONE - upro, "UPRO": upro, "SGOV": ZERO}
    return {"SPY": target, "UPRO": ZERO, "SGOV": ONE - target}


def account_snapshot(api):
    account = get(api, "/account")
    if (account["status"] != "ACTIVE" or account.get("account_blocked")
            or account.get("trading_blocked") or account.get("trade_suspended_by_user")):
        raise SessionError("Alpaca Paper account is unable to trade")
    equity, cash = decimal(account["equity"]), decimal(account["cash"])
    if equity <= 0 or cash < 0:
        raise SessionError("This paper strategy requires positive equity and no cash debit")
    positions = {}
    for position in get(api, "/positions"):
        symbol = position["symbol"]
        qty = decimal(position["qty"])
        value = decimal(position["market_value"])
        if symbol not in BOOK or symbol in positions or position["side"] != "long" or qty <= 0 or value <= 0:
            raise SessionError("The paper account has positions outside the strategy's long ETF book")
        available = decimal(position.get("qty_available", position["qty"]))
        if not 0 <= available <= qty:
            raise SessionError("Alpaca reported an invalid available quantity")
        positions[symbol] = {"qty": money(qty), "value": money(value), "available": money(available)}
    key = sha256(account["id"].encode()).hexdigest()
    return account, key, positions


def check_assets(api):
    for symbol in BOOK:
        asset = get(api, f"/assets/{symbol}")
        if asset["symbol"] != symbol or asset["status"] != "active" or not (
                asset["tradable"] and asset["fractionable"]):
            raise SessionError(f"{symbol} cannot be fractionally traded on Alpaca Paper")


def orders_open(api, own_prefix=None):
    entries = get(api, "/orders", status="open", limit=500, nested="false")
    if len(entries) == 500 or any(
        not own_prefix or not r.get("client_order_id", "").startswith(own_prefix)
        for r in entries
    ):
        raise SessionError("The paper account has open orders outside this session")


def prior_orders(api, day, prefix):
    midnight = datetime.combine(day, wall_time.min, NY)
    orders = get(api, "/orders", status="all", after=utc_stamp(midnight), limit=500, nested="false")
    if len(orders) == 500:
        raise SessionError("Too many paper orders to reconcile this session")
    return {r["client_order_id"]: r for r in orders if r["client_order_id"].startswith(prefix)}


def exposure(equity, positions):
    return (value(positions, "SPY") + 3 * value(positions, "UPRO")) / equity


def value(positions, symbol):
    position = positions.get(symbol)
    return decimal(position["value"]) if position else ZERO


def create_plan(account, positions, signal):
    equity = decimal(account["equity"])
    actual = exposure(equity, positions)
    target = decimal(signal["target"])
    hold = abs(target - actual) < BAND
    targets = {k: (equity * (ONE - CASH_RESERVE) * w).quantize(CENT, rounding=ROUND_DOWN)
               for k, w in allocation(target).items()}
    sells = {}
    for name, position in positions.items():
        mark = decimal(position["value"])
        excess = mark - targets[name]
        if excess < MIN_BUY:
            continue
        qty = min(decimal(position["available"]), decimal(position["qty"]) * excess / mark)
        qty = qty.quantize(SHARE, rounding=ROUND_DOWN)
        if qty > 0:
            sells[name] = money(qty)
    return dict(signal, equity=money(equity), actual=money(actual), hold=hold,
                positions=positions, targets={k: money(v) for k, v in targets.items()}, sells=sells)


def free_cash(account, initial_equity):
    reserve = CASH_RESERVE * max(decimal(account["equity"]), initial_equity)
    balances = [decimal(account["cash"]) - reserve, decimal(account["buying_power"])]
    nonmargin = account.get("non_marginable_buying_power")
    if nonmargin is not None:
        balances.append(decimal(nonmargin))
    return max(min(balances), ZERO).quantize(CENT, rounding=ROUND_DOWN)


class Journal:
    """Append-only local journal. GitHub Actions carries it between runs encrypted."""

    def __init__(self, path):
        self.path = path
        self.records = []
        if path.is_file():
            with path.open(encoding="utf-8") as stream:
                self.records = [json.loads(line) for line in stream if line.strip()]

    def add(self, day, key, event, **fields):
        record = dict(day=str(day), account=key, event=event,
                      at=datetime.now(timezone.utc).isoformat(), **fields)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n")
        self.records.append(record)

    def session(self, day, key):
        return [r for r in self.records if r["day"] == str(day) and r["account"] == key]


def trade_clock(api, day, *, wait=False):
    while True:
        clock = get(api, "/clock")
        now = stamp(clock["timestamp"])
        if now.date() != day or now.time() >= STOP_AT or now.time() < wall_time(9, 20):
            raise SessionError("Outside the 9:31 to 9:50 AM New York execution window")
        if now.time() >= TRADE_AT:
            if not clock["is_open"]:
                raise SessionError("Alpaca reports a closed market")
            return
        if not wait:
            raise SessionError("Market execution starts at 9:31 AM New York time")
        start = datetime.combine(day, TRADE_AT, NY)
        time.sleep(min(10, max(0.1, (start - now).total_seconds())))


def lookup(api, cid):
    return get(api, "/orders:by_client_order_id", client_order_id=cid)


def order_reference(api, symbol):
    """Capture an optional IEX arrival midpoint for later fill comparisons."""
    try:
        response = api._request(DATA, "GET", f"/stocks/{symbol}/quotes/latest?feed=iex")
        bar = response["quote"]
        bid, ask = decimal(bar["bp"]), decimal(bar["ap"])
        age = (datetime.now(NY) - stamp(bar["t"])).total_seconds()
        if 0 < bid <= ask and -5 <= age <= 60:
            return {"feed": "iex", "midpoint": money((bid + ask) / 2), "timestamp": bar["t"]}
    except (BrokerError, KeyError, TypeError, ValueError, InvalidOperation, SessionError):
        pass
    return None


def wait_fill(api, submitted):
    end = time.monotonic() + 48
    order = submitted
    path = "/orders/" + quote(submitted["id"], safe="")
    while order["status"] not in TERMINAL and time.monotonic() < end:
        time.sleep(2)
        order = get(api, path)
    if order["status"] not in TERMINAL:
        try:
            api.request("DELETE", path)
        except BrokerError:
            pass  # A fill and a cancel can cross. Always check broker state again.
        for _ in range(5):
            order = get(api, path)
            if order["status"] in TERMINAL:
                break
            time.sleep(2)
    return order


def execute_order(api, day, key, journal, prefix, symbol, side, fields):
    cid = f"{prefix}{symbol}-{side}"
    existing = lookup(api, cid)
    reference = None
    if existing is None:
        if not fields:
            raise SessionError("A previously submitted buy could not be reconciled")
        trade_clock(api, day)
        reference = order_reference(api, symbol)
        payload = dict(fields, client_order_id=cid, symbol=symbol, side=side,
                       type="market", time_in_force="day")
        journal.add(day, key, "order_intent", payload=payload, arrival_quote=reference)
        try:
            existing = api.request("POST", "/orders", payload)
        except BrokerError:
            # Resolve an uncertain submission at the broker before doing anything else.
            for _ in range(4):
                time.sleep(1)
                existing = lookup(api, cid)
                if existing is not None:
                    break
            if existing is None:
                raise
    if (existing["client_order_id"], existing["symbol"], existing["side"]) != (cid, symbol, side):
        raise SessionError("Alpaca acknowledgement differs from the intended order")
    report = wait_fill(api, existing)
    details = {k: report.get(k) for k in ("id", "status", "client_order_id", "symbol", "side",
               "qty", "notional", "filled_qty", "filled_avg_price", "submitted_at", "filled_at")}
    slippage = None
    if reference and details["filled_avg_price"]:
        midpoint = decimal(reference["midpoint"])
        adverse = decimal(details["filled_avg_price"]) / midpoint - ONE
        slippage = float((adverse if side == "buy" else -adverse) * 10_000)
    journal.add(day, key, "order_update", order=details, arrival_quote=reference,
                adverse_slippage_bps=slippage)
    if details["status"] != "filled":
        raise SessionError("A paper order ended without a confirmed full fill")
    return details



def append_fills(api, key, journal):
    """Read individual executions, including activity that arrives after an order update."""
    orders, known, filled = {}, set(), {}
    for record in journal.records:
        if record["account"] != key:
            continue
        if record["event"] == "order_update":
            order = record["order"]
            orders[order["id"]] = (record["day"], order)
        if record["event"] == "fill":
            trade = record["fill"]
            known.add(trade["id"])
            oid = trade["order_id"]
            filled[oid] = filled.get(oid, ZERO) + decimal(trade["qty"])
    for oid, (day, order) in orders.items():
        expected = decimal(order.get("filled_qty") or "0")
        if filled.get(oid, ZERO) >= expected:
            continue
        params = dict(order_id=oid, direction="asc", page_size=100)
        tokens = set()
        while True:
            page = get(api, "/account/activities/FILL", **params)
            if len(page) > 100:
                raise SessionError("Unexpected fill-activity page size")
            for trade in page:
                if (trade["order_id"], trade["symbol"], trade["side"]) != (
                        oid, order["symbol"], order["side"]):
                    raise SessionError("Fill activity differs from the paper order")
                if decimal(trade["qty"]) <= 0 or decimal(trade["price"]) <= 0:
                    raise SessionError("Invalid quantity or price in paper fill activity")
                if trade["id"] not in known:
                    fields = ("id", "order_id", "symbol", "side", "type", "qty", "price",
                              "cum_qty", "leaves_qty", "transaction_time")
                    journal.add(day, key, "fill", client_order_id=order["client_order_id"],
                                fill={field: trade.get(field) for field in fields})
                    known.add(trade["id"])
            if len(page) < 100:
                break
            token = page[-1]["id"]
            if token in tokens:
                raise SessionError("Repeated fill-activity page token")
            tokens.add(token)
            params["page_token"] = token


def reconcile_fill_ledger(api, key, journal):
    try:
        append_fills(api, key, journal)
    except (BrokerError, SessionError, KeyError, TypeError, InvalidOperation):
        print("Alpaca fill activity is temporarily unavailable. The next run will retry.",
              file=sys.stderr)


def after_sales(api, key, plan):
    """Allow the paper positions endpoint to catch up to confirmed sell fills."""
    for attempt in range(6):
        account, current_key, positions = account_snapshot(api)
        if current_key != key:
            raise SessionError("Paper account changed during the session")
        pending = any(
            decimal(positions.get(symbol, {}).get("qty", "0"))
            > decimal(plan["positions"][symbol]["qty"]) - decimal(qty) + SHARE
            for symbol, qty in plan["sells"].items()
        )
        if not pending:
            return account, positions
        if attempt < 5:
            time.sleep(2)
    raise SessionError("Alpaca positions have not yet reflected the sell fills")

def execute_plan(api, day, key, journal, prefix, plan, seen):
    restored = 0
    for symbol, qty in plan["sells"].items():
        execute_order(api, day, key, journal, prefix, symbol, "sell", {"qty": qty})
    for symbol in BOOK:
        cid = f"{prefix}{symbol}-buy"
        if cid in seen:
            execute_order(api, day, key, journal, prefix, symbol, "buy", {})
            restored += 1
    orders_open(api)
    account, positions = after_sales(api, key, plan)
    available = free_cash(account, decimal(plan["equity"]))
    gaps = {
        symbol: max(decimal(plan["targets"][symbol]) - value(positions, symbol), ZERO)
        for symbol in BOOK if symbol not in plan["sells"] and f"{prefix}{symbol}-buy" not in seen
    }
    desired = sum(gaps.values(), ZERO)
    ratio = min(ONE, available / desired) if desired else ZERO
    bought = restored
    for symbol, gap in gaps.items():
        if gap < MIN_BUY:
            continue
        acct, current_key, _ = account_snapshot(api)
        if current_key != key:
            raise SessionError("Paper account changed during the session")
        amount = min(gap * ratio, free_cash(acct, decimal(plan["equity"]))).quantize(
            CENT, rounding=ROUND_DOWN)
        if amount >= MIN_BUY:
            execute_order(api, day, key, journal, prefix, symbol, "buy", {"notional": money(amount)})
            bought += 1
    post, current_key, post_positions = account_snapshot(api)
    if current_key != key:
        raise SessionError("Paper account changed during the session")
    journal.add(day, key, "complete", equity=post["equity"], cash=post["cash"],
                actual=money(exposure(decimal(post["equity"]), post_positions)),
                positions=post_positions, sells=len(plan["sells"]), buys=bought,
                buy_budget_fraction=float(ratio) if desired else None)
    return len(plan["sells"]), bought


def run(api, fetch, journal, *, verify=False):
    now = stamp(get(api, "/clock")["timestamp"])
    day = now.date()
    sessions = calendar(api, day)
    if not verify and day not in sessions:
        print(f"{day} NYSE holiday or weekend. No orders.")
        return
    if verify:
        check_assets(api)
        account_snapshot(api)
        orders_open(api)
        if not isinstance(get(api, "/account/activities/FILL", page_size=1), list):
            raise SessionError("Alpaca fill activity response is invalid")
        signal = compute_signal(fetch, day, sessions)
        print(f"Verified Alpaca Paper account, fill activity, fractional eligibility for {', '.join(BOOK)}, "
              f"and {signal['bar_count']} completed SIP SPY sessions through {signal['signal_date']}.")
        return

    _, key, _ = account_snapshot(api)
    reconcile_fill_ledger(api, key, journal)
    history = journal.session(day, key)
    if any(r["event"] in ("complete", "hold") for r in history):
        print(f"{day} paper session already processed.")
        return
    plans = [r["plan"] for r in history if r["event"] == "plan"]
    check_assets(api)
    signal = compute_signal(fetch, day, sessions) if not plans else None
    trade_clock(api, day, wait=True)
    prefix = PREFIX + day.strftime("%Y%m%d") + "-"
    orders_open(api, prefix)
    seen = prior_orders(api, day, prefix)
    if seen and not plans:
        journal.add(day, key, "unreconciled_session", orders=list(seen))
        raise SessionError("Broker has same-day strategy orders and the saved plan is unavailable")
    account, current_key, positions = account_snapshot(api)
    if key != current_key:
        raise SessionError("Paper account changed during the session")
    if plans:
        if len(plans) != 1:
            raise SessionError("Multiple saved plans for one paper session")
        plan = plans[0]
    else:
        plan = create_plan(account, positions, signal)
        if plan["hold"]:
            journal.add(day, key, "hold", plan=plan)
            print(f"{day} paper exposure inside the 0.25x buffer.")
            return
        journal.add(day, key, "plan", plan=plan)
    try:
        sold, bought = execute_plan(api, day, key, journal, prefix, plan, seen)
    finally:
        reconcile_fill_ledger(api, key, journal)
    print(f"{day} paper rebalance completed with {sold} sell and {bought} buy orders.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("verify", "trade"))
    parser.add_argument("--ledger", type=Path)
    args = parser.parse_args()
    if args.mode == "trade" and args.ledger is None:
        parser.error("trade requires --ledger")
    if not all(os.environ.get(k) for k in ("APCA_API_KEY_ID", "APCA_API_SECRET_KEY")):
        parser.exit(1, "Missing existing Alpaca Paper repository secrets.\n")
    try:
        journal = Journal(args.ledger) if args.ledger else None
        run(PaperAPI(), Alpaca(), journal, verify=args.mode == "verify")
    except (SessionError, BrokerError) as exc:
        print(f"Alpaca Paper session stopped. {exc}", file=sys.stderr)
        return 1
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, InvalidOperation):
        # Keep account details and provider payloads out of public workflow logs.
        print("Alpaca Paper session stopped on a data, API, or journal error.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
