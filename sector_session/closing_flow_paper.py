"""Trade the three-stock 3:25 closing-flow rule on a separate Alpaca Paper account."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as wall, timedelta
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import json
import os
from pathlib import Path
import sys
import time
from urllib.parse import quote, urlencode

from .alpaca_m2_paper import decimal, get, money
from .broker import BrokerError, DATA, PaperAPI, stamp
from .closing_flow_assets import BOOK, FUNDS, collect, read_cache, resolve, seed_rows
from .feed import Alpaca, utc_stamp
from .strategy import NY


D = Decimal
ZERO = D(0)
CAP = D(".50")
BUFFER = D(".0015")
PREFIX = "flow1525-"
START = wall(15, 25)
ENTRY_END = wall(15, 25, 55)
MOC_END = wall(15, 48)
LAST_RECOVERY = wall(16, 12)
TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced", "done_for_day"}
DATA_V1 = DATA.removesuffix("/v2")


class FlowError(RuntimeError):
    """Expected problem with data, account ownership, or execution."""


def at(day, hh, mm, ss=0):
    return datetime.combine(day, wall(hh, mm, ss), NY)


def clock(api):
    record = get(api, "/clock")
    return stamp(record["timestamp"]), bool(record["is_open"])


def journal(path, kind, **fields):
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(dict(event=kind, at=datetime.now(NY).isoformat(), **fields), default=str) + "\n")


def sessions(api, day, length=75):
    calendar = get(api, "/calendar", start=day-timedelta(days=length), end=day)
    return {date.fromisoformat(r["date"]): r for r in calendar}


def bars(fetch, symbols, interval, start, end, feed="sip", adjustment="split"):
    query = dict(symbols=",".join(symbols), timeframe=interval, feed=feed, adjustment=adjustment,
                 start=utc_stamp(start), end=utc_stamp(end), limit=10000, sort="asc", asof="-")
    data = {symbol: [] for symbol in symbols}
    tokens = set()
    while True:
        answer = fetch(dict(query))
        for symbol, rows in answer.get("bars", {}).items():
            if symbol in data:
                data[symbol].extend(rows)
        token = answer.get("next_page_token")
        if not token:
            return data
        if token in tokens:
            raise FlowError("Alpaca repeated a bar pagination token")
        tokens.add(token)
        query["page_token"] = token


def daily_prices(records, field):
    return {(s, stamp(bar["t"]).date()): decimal(bar[field]) for s, rows in records.items()
            for bar in rows if bar.get("v", 0) > 0 and decimal(bar[field]) > 0}


def splits(api, start, prior):
    query = dict(symbols=",".join(FUNDS), types="forward_split,reverse_split",
                 start=start, end=prior, limit=1000)
    events, seen = {}, set()
    while True:
        response = api._request(DATA_V1, "GET", "/v1/corporate-actions?" + urlencode(query))
        for kind, records in response["corporate_actions"].items():
            events.setdefault(kind, []).extend(records)
        next_page = response.get("next_page_token")
        if not next_page:
            return events
        if next_page in seen:
            raise FlowError("Alpaca repeated a corporate-action pagination token")
        seen.add(next_page)
        query["page_token"] = next_page


def dollar_volume(fetch, day):
    start, end = at(day, 15, 30), at(day, 16, 0)-timedelta(microseconds=1)
    minute = bars(fetch, tuple(BOOK), "1Min", start, end)
    out = {}
    for symbol, prices in minute.items():
        if any(p.get("v", 0) > 0 and not p.get("vw") for p in prices):
            raise FlowError(f"Alpaca SIP omitted a traded minute's VWAP for {symbol}")
        out[symbol] = sum((decimal(x["vw"])*x["v"] for x in prices
                           if x.get("v", 0) > 0 and start <= stamp(x["t"]) <= end), ZERO)
    return out


def prepare(api, fetch, day, calendar, cache, audit):
    past = sorted(x for x in calendar if x < day)
    full = [x for x in past if calendar[x]["close"] == "16:00"][-20:]
    if len(full) != 20:
        raise FlowError("Need 20 completed full exchange sessions to calculate dollar volume")
    prior, before = past[-1], past[-2]
    seed = seed_rows()
    recorded_shares = [date.fromisoformat(r["date"]) for r in read_cache(cache)+seed if r.get("shares")]
    start = at(min([prior-timedelta(days=30)] + recorded_shares), 0, 0)
    end = at(prior, 23, 59)
    with ThreadPoolExecutor(max_workers=6) as pool:
        reference = pool.submit(bars, fetch, FUNDS, "1Day", start, end, adjustment="raw")
        historical = pool.submit(bars, fetch, tuple(BOOK), "1Day", at(full[0], 0, 0), at(prior, 23, 59))
        adjusted = pool.submit(bars, fetch, FUNDS, "1Day", start, end)
        events = pool.submit(splits, api, start.date()-timedelta(days=30), prior)
        raw_prices = daily_prices(reference.result(), "c")
        assets_job = pool.submit(collect, prior, cache, seed=seed, close_prices=raw_prices)
        batches = list(pool.map(lambda x:dollar_volume(fetch, x), full))
        observations, issues = assets_job.result()
        underlying = historical.result()
        split_prices = daily_prices(adjusted.result(), "c")
        actions = events.result()
    prices = daily_prices(underlying, "c")
    lows = daily_prices(underlying, "l")
    aum, missing = resolve(observations, prior, raw_prices, split_prices, actions)
    volumes = {symbol: sum(x[symbol] for x in batches)/20 for symbol in BOOK
               if all((symbol, d) in prices for d in full) and sum(x[symbol] for x in batches) > 0}
    prior_info = {s: dict(prior_close=prices[s, prior], average_dollar_volume=volumes[s],
                          prior_low=lows.get((s, prior)), earlier_close=prices.get((s, before)))
                  for s in volumes if (s, prior) in prices}
    journal(audit, "reference", market_date=day, aum_date=prior, assets=aum, missing=missing,
            unavailable_sources=issues, stocks=prior_info)
    return aum, prior_info, prior


def quotes(api, feed):
    route = "/stocks/quotes/latest?" + urlencode(dict(symbols=",".join(BOOK), feed=feed))
    return api._request(DATA, "GET", route).get("quotes", {})


def source_feed(api):
    try:
        if quotes(api, "sip"):
            return "sip"
    except BrokerError as e:
        if "HTTP 403" not in str(e):
            raise
    if quotes(api, "iex"):
        return "iex"
    raise FlowError("Alpaca did not supply real-time stock quotes")


def qualified_quote(value, now, max_age=30):
    if not value:
        return None
    when = stamp(value["t"])
    bid, ask = decimal(value["bp"]), decimal(value["ap"])
    if not (ZERO < bid <= ask and 0 <= (now-when).total_seconds() <= max_age):
        return None
    return bid, ask


def usable_short(asset, account, prior, real_time_low, full_regular_coverage):
    if not (account.get("shorting_enabled") and asset.get("shortable") and asset.get("easy_to_borrow")
            and full_regular_coverage and real_time_low and prior["prior_low"] and prior["earlier_close"]):
        return False
    return (real_time_low > prior["prior_close"]*D(".90") and
            prior["prior_low"] > prior["earlier_close"]*D(".90"))


def build_signals(api, fetch, now, market_open, feed, aum, info, account):
    day = now.date()
    cut = datetime.combine(day, START, NY)
    current = bars(fetch, tuple(BOOK), "5Min", market_open, cut-timedelta(microseconds=1), feed=feed)
    nbbo = quotes(api, feed)
    marks_at = datetime.now(NY)
    expected_bars = int((cut-market_open).total_seconds()/300)
    assets = {s: get(api, f"/assets/{s}") for s in BOOK}
    signals = {}
    for symbol, fund_book in BOOK.items():
        mark = qualified_quote(nbbo.get(symbol), marks_at)
        selection = current.get(symbol, [])
        signal_bar = next((x for x in reversed(selection)
                           if stamp(x["t"]) == cut-timedelta(minutes=5) and x["v"] > 0), None)
        if (not signal_bar or not mark or symbol not in info or not all(t in aum for t in fund_book)
                or not assets[symbol]["tradable"]):
            continue
        prior = info[symbol]
        price = decimal(signal_bar["c"])
        r = price/prior["prior_close"]-1
        coeff = sum((decimal(aum[k]["aum"])*(l*l-l) for k,l in fund_book.items()), ZERO)
        omega = r*coeff/prior["average_dollar_volume"]
        if not omega:
            continue
        side = "buy" if omega > 0 else "sell"
        if side == "sell":
            low = min(decimal(x["l"]) for x in selection)
            complete = len({stamp(x["t"]) for x in selection}) == expected_bars
            if not usable_short(assets[symbol], account, prior, low, complete):
                continue
        signals[symbol] = dict(omega=omega, side=side, quote=mark, signal_price=price,
                               dollar_volume=prior["average_dollar_volume"], r=r)
    return signals


def tick_price(p, side):
    tick = D(".01") if p >= D(1) else D(".0001")
    return p.quantize(tick, rounding=ROUND_DOWN if side == "buy" else ROUND_UP)


def allocations(signals, equity, buying_power):
    sizes = {}
    score_total = sum((abs(r["omega"]) for r in signals.values()), ZERO)
    for ticker, r in signals.items():
        weight = min(CAP, abs(r["omega"])/score_total)
        bid, ask = r["quote"]
        if r["side"] == "buy":
            limit = tick_price(ask*(1+BUFFER), "buy")
            if limit < ask:
                continue
            buying_cost = limit
        else:
            limit = tick_price(bid*(1-BUFFER), "sell")
            if limit > bid:
                continue
            buying_cost = max(limit, ask*D("1.03"))
        quantity = int(weight * min(equity, buying_power) / buying_cost)
        if quantity:
            sizes[ticker] = dict(side=r["side"], quantity=quantity, limit=limit, target_weight=weight)
    return sizes


def oid(day, ticker, stage):
    return f"{PREFIX}{day:%Y%m%d}-{ticker}-{stage}"


def lookup(api, client_id):
    return api.request("GET", "/orders:by_client_order_id?client_order_id=" + quote(client_id, safe=""))


def ensure_order(api, day, ticker, stage, side, qty, *, order_type, tif, limit=None, extended=False):
    cid = oid(day, ticker, stage)
    existing = lookup(api, cid)
    if existing is None:
        payload = dict(symbol=ticker, side=side, qty=str(qty), type=order_type, time_in_force=tif,
                       client_order_id=cid)
        if limit is not None:
            payload["limit_price"] = money(limit)
        if extended:
            payload["extended_hours"] = True
        try:
            existing = api.request("POST", "/orders", payload)
        except BrokerError:
            # A timed-out submission may have reached the broker. Its ID is authoritative.
            existing = lookup(api, cid)
            if existing is None:
                raise
    if (existing.get("client_order_id"), existing.get("symbol"), existing.get("side")) != (cid, ticker, side):
        raise FlowError("A paper order did not match its strategy intent")
    return existing


def signed_position(p):
    return abs(decimal(p["qty"])) * (-1 if p["side"] == "short" else 1)


def signed_fill(order):
    return decimal(order.get("filled_qty") or "0") * (1 if order["side"] == "buy" else -1)


def is_open(order):
    return order is not None and order["status"] not in TERMINAL


def new_account_only(api):
    old_key, old_secret = os.environ.get("M2_REFERENCE_KEY_ID"), os.environ.get("M2_REFERENCE_SECRET")
    if not old_key or not old_secret:
        raise FlowError("The existing SPY paper credentials are needed to verify account separation")
    reference = PaperAPI()
    reference.headers.update({"APCA-API-KEY-ID": old_key, "APCA-API-SECRET-KEY": old_secret})
    current = get(api, "/account")
    if current["id"] == get(reference, "/account")["id"]:
        raise FlowError("The three-stock workflow needs its separate Alpaca paper account")
    if current["status"] != "ACTIVE" or any(current.get(k) for k in
        ("account_blocked", "trading_blocked", "trade_suspended_by_user")):
        raise FlowError("The dedicated Alpaca Paper account is not active for trading")
    return current


def owns_only(api, day):
    prefix = f"{PREFIX}{day:%Y%m%d}-"
    orders = get(api, "/orders", status="open", nested="false", limit=500)
    positions = get(api, "/positions")
    foreign = [r for r in orders if not r.get("client_order_id", "").startswith(prefix)]
    if positions or foreign or len(orders) == 500:
        return False
    return True


def reconcile(api, day, ticker):
    enter = lookup(api, oid(day, ticker, "entry"))
    if not enter:
        return None
    stages = ("moc", "regular-exit", "extended-1", "extended-2")
    tasks = {stage: lookup(api, oid(day, ticker, stage)) for stage in stages}
    return enter, tasks


def manage(api, day, feed, audit):
    """Reconcile actual fills and close only exposure owned by today's strategy orders."""
    pos = {r["symbol"]: signed_position(r) for r in get(api, "/positions")}
    now, regular_open = clock(api)
    all_open = get(api, "/orders", status="open", nested="false", limit=500)
    total_left, touched = ZERO, False
    for ticker in BOOK:
        owner = reconcile(api, day, ticker)
        if not owner:
            continue
        touched = True
        entry, exits = owner
        if is_open(entry):
            if now.time() >= ENTRY_END:
                api.request("DELETE", "/orders/" + quote(entry["id"], safe=""))
            total_left += abs(signed_fill(entry)) + 1
            continue
        residual = signed_fill(entry)+sum((signed_fill(o) for o in exits.values() if o), ZERO)
        if not residual:
            continue
        total_left += abs(residual)
        clients = {o["client_order_id"] for o in exits.values() if o} | {entry["client_order_id"]}
        if (len(all_open) == 500 or pos.get(ticker, ZERO) != residual
                or any(r["symbol"] == ticker and r["client_order_id"] not in clients for r in all_open)):
            journal(audit, "quantity_reconciliation_pending", symbol=ticker, expected=residual,
                    actual=pos.get(ticker, ZERO))
            continue
        live = [o for o in exits.values() if is_open(o)]
        if live:
            for order in live:
                if (order["time_in_force"] == "cls" and now.time() >= wall(16, 1) or
                        order["client_order_id"].endswith("-extended-1") and now.time() >= wall(16, 5)):
                    api.request("DELETE", "/orders/" + quote(order["id"], safe=""))
            continue
        side = "sell" if residual > 0 else "buy"
        quantity = abs(residual)
        if quantity != int(quantity):
            raise FlowError("Alpaca reported fractional shares for a whole-share strategy")
        if now.time() < MOC_END and regular_open and not exits["moc"]:
            stage, order_type, tif = "moc", "market", "cls"
            limit = None
        elif regular_open and not exits["regular-exit"]:
            stage, order_type, tif = "regular-exit", "market", "day"
            limit = None
        elif wall(16, 0) <= now.time() < LAST_RECOVERY and not exits["extended-2"]:
            stage = "extended-1" if not exits["extended-1"] else "extended-2"
            mark = qualified_quote(quotes(api, feed).get(ticker), datetime.now(NY), max_age=60)
            if not mark:
                continue
            b, a = mark
            shift = D(".005") if stage == "extended-1" else D(".01")
            limit = tick_price(b*(1-shift) if side == "sell" else a*(1+shift), side)
            order_type, tif = "limit", "day"
        else:
            continue
        try:
            order = ensure_order(api, day, ticker, stage, side, int(quantity), order_type=order_type, tif=tif,
                                 limit=limit, extended=stage.startswith("extended"))
            journal(audit, "exit_order", symbol=ticker, stage=stage, qty=quantity, status=order["status"],
                    client_order_id=order["client_order_id"])
        except BrokerError as error:
            journal(audit, "exit_submit_retry", symbol=ticker, stage=stage, error=str(error))
            if stage == "moc" and regular_open and str(error).endswith(("HTTP 403", "HTTP 422")):
                fallback = ensure_order(api, day, ticker, "regular-exit", side, int(quantity),
                                        order_type="market", tif="day")
                journal(audit, "exit_order", symbol=ticker, stage="regular-exit", qty=quantity,
                        status=fallback["status"], client_order_id=fallback["client_order_id"])
    return total_left, touched


def supervise(api, day, feed, audit):
    while True:
        try:
            left, touched = manage(api, day, feed, audit)
            if not left:
                print("Paper session reconciled and flat." if touched else "No owned paper orders for this session.")
                return
        except BrokerError as error:
            journal(audit, "retry_supervision", error=str(error))
        if datetime.now(NY).time() >= LAST_RECOVERY:
            raise FlowError("A paper position or close order still requires reconciliation")
        time.sleep(10)


def wait_until(point):
    while (seconds := (point-datetime.now(NY)).total_seconds()) > 0:
        time.sleep(min(5.0, seconds))


def run(api, fetch, mode, cache, audit):
    now, _ = clock(api)
    day = now.date()
    cal = sessions(api, day)
    if mode == "trade":
        account = new_account_only(api)
        if day not in cal or cal[day]["close"] != "16:00" or now.time() < wall(15, 0):
            print("No scheduled 3:25 entry for this date or time.")
            return
        if now.time() >= ENTRY_END or any(lookup(api, oid(day, s, "entry")) for s in BOOK):
            supervise(api, day, "iex", audit)
            return
        feed = source_feed(api)
    aum, info, prior = prepare(api, fetch, day, cal, cache, audit)
    if mode == "verify":
        feed = source_feed(api)
        unavailable = [s for s in BOOK if not all(t in aum for t in BOOK[s])]
        fallback = sorted(s for s,r in aum.items() if r["method"] == "shares_times_prior_close")
        if unavailable or len(info) != len(BOOK):
            raise FlowError(f"Read-only data check incomplete for {prior}. "
                            f"Complete AUM books {len(BOOK)-len(unavailable)} of {len(BOOK)}. "
                            f"Missing input names {', '.join(sorted(set(unavailable) | (BOOK.keys()-info.keys())))}.")
        print(f"Read-only check passed for {prior}. Live feed {feed}. "
              f"Complete AUM books {len(BOOK)-len(unavailable)} of {len(BOOK)}. "
              f"Share-based fallback {', '.join(fallback) or 'none'}. "
              f"Historical dollar-volume inputs {len(info)} of {len(BOOK)}.")
        return
    if (len(aum) != len(FUNDS) or any(row["method"] != "prior_day_aum" for row in aum.values())) and (
            datetime.now(NY).time() < wall(15, 23)):
        wait_until(at(day, 15, 23))
        try:
            aum, info, prior = prepare(api, fetch, day, cal, cache, audit)
        except (FlowError, BrokerError) as error:
            journal(audit, "reference_refresh_failed", error=str(error))
    if not any(s in info and all(f in aum for f in BOOK[s]) for s in BOOK):
        raise FlowError("No complete ETF book and underlying data are available for this paper session")
    wait_until(datetime.combine(day, START, NY))
    now, market_open = clock(api)
    if now.date() != day or not market_open or now.time() >= ENTRY_END:
        print("The paper runner missed the 3:25 entry window.")
        return
    if not owns_only(api, day):
        journal(audit, "skip_existing_positions_or_orders")
        raise FlowError("The dedicated account has existing positions or other open orders")
    open_h, open_m = map(int, cal[day]["open"].split(":"))
    picks = build_signals(api, fetch, now, at(day, open_h, open_m), feed, aum, info, account)
    current = get(api, "/account")
    orders = allocations(picks, decimal(current["equity"]), decimal(current["buying_power"]))
    journal(audit, "entry_plan", data_feed=feed, signals=picks, plan=orders)
    failures = 0
    for ticker, entry in orders.items():
        if clock(api)[0].time() >= ENTRY_END:
            break
        try:
            order = ensure_order(api, day, ticker, "entry", entry["side"], entry["quantity"], order_type="limit",
                                 tif="ioc", limit=entry["limit"])
            journal(audit, "entry_order", symbol=ticker, status=order["status"], client_order_id=order["client_order_id"])
            failures += int(order["status"] == "rejected")
        except BrokerError as error:
            failures += 1
            journal(audit, "entry_failure", symbol=ticker, error=str(error))
    supervise(api, day, feed, audit)
    if failures:
        raise FlowError("An Alpaca Paper entry was rejected or could not be confirmed")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("verify", "verify-dedicated", "trade"))
    p.add_argument("--cache", type=Path)
    p.add_argument("--journal", type=Path)
    args = p.parse_args()
    api = PaperAPI()
    try:
        if args.mode == "verify-dedicated":
            new_account_only(api)
        run(api, Alpaca(), "verify" if args.mode.startswith("verify") else "trade", args.cache, args.journal)
    except (FlowError, BrokerError, RuntimeError, KeyError, ValueError) as error:
        journal(args.journal, "session_failure", error=str(error))
        print(str(error), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
