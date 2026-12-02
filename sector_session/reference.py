"""Prepare the official US exchange calendar and historical Alpaca split records."""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, time, timedelta
import json
import os
from pathlib import Path
import sys
import tempfile
import time as clock
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from .data import REFERENCE, positive, rows
from .feed import NoRedirect, retry_delay
from .strategy import NY

CALENDAR = "https://paper-api.alpaca.markets/v2/calendar"
CORPORATE_ACTIONS = "https://data.alpaca.markets/v1/corporate-actions"
CALENDAR_FIELDS = ("date", "close", "replay")
SPLIT_FIELDS = ("date", "symbol", "ratio")
# Published by the issuers and known to fall in the default five-year study.
# See https://www.sec.gov/Archives/edgar/data/1018724/000110465922065872/tm2215904d1_8k.htm
# and https://investor.nvidia.com/files/doc_downloads/2024/05/NVIDIA-2024-Stock-Split-FAQ.pdf
SPLIT_ANCHORS = {(date(2022, 6, 6), "AMZN"): 20.0, (date(2024, 6, 10), "NVDA"): 10.0}
# NYSE closure for the national day of mourning for President Carter.
EXPECTED_CLOSURE = date(2025, 1, 9)


class AlpacaReference:
    """GET-only client for two pinned provider resources. Credentials never leave Alpaca."""

    def __init__(self):
        self.opener = build_opener(NoRedirect())
        try:
            self.headers = {"APCA-API-KEY-ID": os.environ["APCA_API_KEY_ID"],
                            "APCA-API-SECRET-KEY": os.environ["APCA_API_SECRET_KEY"]}
        except KeyError:
            raise ValueError("Set both Alpaca paper credential environment variables") from None

    def __call__(self, url, query):
        if url not in {CALENDAR, CORPORATE_ACTIONS}:
            raise ValueError("Unexpected Alpaca reference endpoint")
        request = Request(url + "?" + urlencode(query), headers=self.headers, method="GET")
        for attempt in range(5):
            try:
                with self.opener.open(request, timeout=30) as response:
                    return json.load(response)
            except HTTPError as error:
                if error.code not in (429, 500, 502, 503, 504) or attempt == 4:
                    raise RuntimeError(f"{url} returned HTTP {error.code}") from None
                delay = retry_delay(error.headers, attempt)
                if delay > 120:
                    raise RuntimeError(f"{url} requested a retry after {delay:.0f}s") from None
            except (URLError, TimeoutError):
                if attempt == 4:
                    raise RuntimeError(f"{url} unavailable after five attempts") from None
                delay = 2 ** attempt
            clock.sleep(delay)


def create_calendar(fetch, start: date, end: date, warmup: int = 90):
    """Return exactly warmup rows before start, then the enabled exchange sessions."""
    if start > end or warmup < 0:
        raise ValueError("Require an ascending date range and nonnegative warmup")
    first = start - timedelta(days=max(14, warmup * 2 + 14))
    payload = fetch(CALENDAR, dict(start=first, end=end, date_type="TRADING"))
    if not isinstance(payload, list):
        raise ValueError("Expected an Alpaca trading calendar array")
    sessions = {}
    for record in payload:
        day = date.fromisoformat(record["date"])
        opened = time.fromisoformat(record["open"])
        closed = time.fromisoformat(record["close"])
        if (not first <= day <= end or day.weekday() >= 5 or day in sessions
                or opened != time(9, 30) or closed not in (time(13), time(16))):
            raise ValueError(f"{day}: invalid or unsupported US regular trading session")
        sessions[day] = closed.strftime("%H:%M")

    if EXPECTED_CLOSURE in sessions:
        raise ValueError("Calendar includes the closed January 9, 2025 US equity session")
    prior = [day for day in sorted(sessions) if day < start]
    active = [day for day in sorted(sessions) if day >= start]
    if len(prior) < warmup:
        raise ValueError(f"Alpaca supplied only {len(prior)} of {warmup} warmup sessions")
    if not active or active[0] - start > timedelta(days=7) or end - active[-1] > timedelta(days=7):
        raise ValueError("Alpaca calendar does not cover the requested replay window")
    dates = (prior[-warmup:] if warmup else []) + active
    return [dict(date=day.isoformat(), close=sessions[day], replay=int(day >= start)) for day in dates]


def get_splits(fetch, symbols, start: date, end: date, *, observed: date | None = None):
    """Download split actions by process date and map them by exchange ex-date.

    Query before the first needed session and through the retrieval date to
    catch process dates that differ from the economic effective date. Obtaining
    a revision today does not prove exactly when it was historically observable.
    """
    observed = observed or datetime.now(NY).date()
    if start > end or end > observed:
        raise ValueError("Split normalization requires a valid completed historical date range")
    symbols = set(symbols)
    actions = {}
    delayed = []
    requested = []
    # Quarter-length requests bound each independent paginated download.
    range_start = start - timedelta(days=90)
    while range_start <= observed:
        range_end = min(range_start + timedelta(days=89), observed)
        params = dict(types="forward_split,reverse_split", start=range_start, end=range_end,
                      limit=1000, sort="asc")
        tokens = set()
        pages = 0
        while True:
            response = fetch(CORPORATE_ACTIONS, dict(params))
            pages += 1
            groups = response.get("corporate_actions")
            if groups is None and "corporate_actions" in response:
                groups = {}
            if not isinstance(groups, dict):
                raise ValueError("Unexpected Alpaca corporate actions response")
            for group, records in groups.items():
                if group not in ("forward_splits", "reverse_splits") or not isinstance(records, list):
                    raise ValueError("Unexpected Alpaca split action type")
                for item in records:
                    ticker = item["symbol"]
                    if ticker not in symbols:
                        continue
                    try:
                        effective = date.fromisoformat(item["ex_date"])
                        processed = date.fromisoformat(item["process_date"])
                        ratio = positive(item["new_rate"]) / positive(item["old_rate"])
                    except (KeyError, ValueError, TypeError, ZeroDivisionError):
                        raise ValueError(f"{ticker}: Alpaca supplied an incomplete split action") from None
                    if ((group == "forward_splits" and not ratio > 1)
                            or (group == "reverse_splits" and not 0 < ratio < 1)):
                        raise ValueError(f"{ticker} {effective}: invalid split ratio")
                    if not range_start <= processed <= range_end:
                        raise ValueError(f"{ticker} {effective}: split process date outside requested period")
                    if not start <= effective <= end:
                        continue
                    key = (effective, ticker)
                    if key in actions and actions[key] != ratio:
                        raise ValueError(f"{ticker} {effective}: conflicting split ratios")
                    actions[key] = ratio
                    if processed > effective:
                        delayed.append(dict(symbol=ticker, ex_date=effective.isoformat(),
                                            process_date=processed.isoformat(), source_id=item.get("id")))
            token = response.get("next_page_token")
            if not token:
                break
            if token in tokens:
                raise ValueError("Repeated Alpaca corporate actions page token")
            tokens.add(token)
            params["page_token"] = token
        requested.append(dict(start=range_start.isoformat(), end=range_end.isoformat(), pages=pages))
        range_start = range_end + timedelta(days=1)
    checked = []
    for (effective, ticker), ratio in SPLIT_ANCHORS.items():
        if start <= effective <= end and ticker in symbols:
            if actions.get((effective, ticker)) != ratio:
                raise ValueError(f"Alpaca split coverage does not match the issuer's {ticker} "
                                 f"{effective} {ratio:g}-for-one split")
            checked.append(dict(symbol=ticker, ex_date=effective.isoformat(), ratio=ratio))
    records = [dict(date=day.isoformat(), symbol=ticker, ratio=ratio)
               for (day, ticker), ratio in sorted(actions.items())]
    return records, {"requests_by_process_date": requested, "actions_processed_after_ex_date": delayed,
                     "verified_split_anchors": checked}


def write_reference(root, start, end, fetch, *, warmup=90, observed=None):
    root = Path(root)
    observed = observed or datetime.now(NY).date()
    if end > observed:
        raise ValueError("Reference data cannot include future sessions")
    names = ("calendar.csv", "splits.csv", "alpaca-reference.json")
    if any((root / name).exists() for name in names):
        raise ValueError("Use a new seed directory containing membership.csv")
    symbols = {r["symbol"] for r in rows(root / "membership.csv", ("symbol",))} | REFERENCE
    generated = create_calendar(fetch, start, end, warmup)
    first = date.fromisoformat(generated[0]["date"])
    last = date.fromisoformat(generated[-1]["date"])
    splits, coverage = get_splits(fetch, symbols, first, last, observed=observed)
    report = dict(
        calendar_url=CALENDAR, corporate_actions_url=CORPORATE_ACTIONS,
        generated_on=observed.isoformat(), requested_start=start.isoformat(),
        requested_end=end.isoformat(), warmup_sessions=warmup, first_available=first.isoformat(),
        last_available=last.isoformat(), replay_sessions=len(generated) - warmup,
        early_closes=[r["date"] for r in generated if r["replay"] and r["close"] != "16:00"],
        candidate_symbols=len(symbols), split_records=len(splits), **coverage,
    )
    with tempfile.TemporaryDirectory(dir=root) as work:
        stage = Path(work)
        for filename, columns, values in (("calendar.csv", CALENDAR_FIELDS, generated),
                                          ("splits.csv", SPLIT_FIELDS, splits)):
            with (stage / filename).open("w", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=columns)
                writer.writeheader()
                writer.writerows(values)
        (stage / "alpaca-reference.json").write_text(
            json.dumps(report, indent=2) + "\n", encoding="utf-8")
        for name in names:
            (stage / name).replace(root / name)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, required=True, help="Seed folder with membership.csv")
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    args = parser.parse_args()
    try:
        result = write_reference(args.data, args.start, args.end, AlpacaReference())
        print(f"Prepared {result['warmup_sessions']} warmup sessions, {result['replay_sessions']} "
              f"replay sessions and {result['split_records']} splits.")
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as error:
        print(f"Alpaca reference: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
