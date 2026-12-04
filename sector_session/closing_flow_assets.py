"""Dated public fund assets and a split-aware share-count fallback."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import StringIO
from pathlib import Path
import csv
import json
import re
from time import sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


BOOK = {
    "IREN": {"IRE": 2, "IREC": 2, "IREG": 2, "IREX": 2, "IREZ": -2},
    "MSTR": {"MSTC": 2, "MSTP": 2, "MSTU": 2, "MSTX": 2, "MSTZ": -2, "SMST": -2},
    "BMNR": {"BMNG": 2, "BMNU": 2, "BNMC": 2, "BMNZ": -2},
}
FUNDS = tuple(sorted({ticker for book in BOOK.values() for ticker in book}))
FILEPOINT = "https://axsetf.filepoint.live/assets/data/"
DEFIANCE = frozenset(("IRE", "MSTX", "SMST", "BMNZ"))
LEVERAGE = {"BMNG": "bmnr", "IREG": "iren"}
CORGI = frozenset(("BNMC", "MSTC", "IREC"))
ORDER = {"reported_shares": 0, "nav_implied_shares": 1}
D = Decimal


def fetch(url):
    for attempt in range(2):
        try:
            request = Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "*/*"})
            with urlopen(request, timeout=8) as response:
                return response.read(14_000_000).decode("utf-8-sig")
        except HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504):
                return ""
        except (URLError, OSError, UnicodeError):
            pass
        if attempt == 0:
            sleep(.75)
    return ""


def number(x):
    try:
        value = D(str(x).replace(",", "").replace("$", "").strip())
        return value if value.is_finite() and value > 0 else None
    except InvalidOperation:
        return None


def date_from(x):
    try:
        return date.fromisoformat(str(x)[:10])
    except ValueError:
        try:
            return datetime.strptime(str(x), "%m/%d/%Y").date()
        except ValueError:
            return None


def observation(ticker, day, source, *, asset=None, shares=None, nav=None, basis="issuer"):
    day = date_from(day)
    if not day:
        return None
    asset, shares, nav = number(asset), number(shares), number(nav)
    share_type = "reported_shares" if shares else None
    if shares is None and asset and nav:
        shares = (asset/nav).quantize(D("1"))
        share_type = "nav_implied_shares"
    if asset is None and shares and nav:
        asset = shares * nav
        basis = "issuer_nav"
    if not asset and not shares:
        return None
    return dict(ticker=ticker, date=day.isoformat(), source=source, basis=basis,
                aum=str(asset) if asset is not None else None, shares=str(shares) if shares else None,
                share_type=share_type)


def etfiq(ticker, prior, read):
    source = f"https://etfiq.com/data/flows/assets/{ticker.lower()}/{prior.year}.json"
    body = read(source)
    data = json.loads(body) if body else {}
    if data.get("ticker") != ticker:
        return []
    return [o for row in data.get("points", [])
            if len(row) >= 3 and row[2] in ("aum.json", "daily")
            and (o := observation(ticker, row[0], source, asset=row[1], basis="etfiq"))]


def etfiq_day(prior, read):
    source = "https://etfiq.com/data/flows/daily/latest.json"
    body = read(source)
    data = json.loads(body) if body else {}
    return [o for row in data.get("funds", []) if row.get("ticker") in FUNDS
            and (o := observation(row["ticker"], row.get("startNetAssetsDate"), source,
                                  asset=row.get("startNetAssetsUsd"), basis="etfiq_start"))]


def tradr(day, read):
    source = f"{FILEPOINT}BBH_AXS_ETF_PVAL_WEB.{day:%Y%m%d}.csv"
    seen = {}
    for row in csv.DictReader(StringIO(read(source))):
        ticker = row.get("ETF Ticker", "").strip()
        if ticker not in {"IREX", "IREZ"} or date_from(row.get("Date")) != day:
            continue
        o = observation(ticker, day, source, asset=row.get("Total Net Assets"),
                        shares=row.get("Shares Outstanding"))
        if o and ticker in seen and seen[ticker] != o:
            raise ValueError("ETF holdings file reports inconsistent fund-level assets")
        if o:
            seen[ticker] = o
    return list(seen.values())


def corgi(ticker, read):
    source = f"https://corgiam.com/api/data/funds/{ticker}/daily-nav?limit=16"
    raw = read(source)
    return [o for r in json.loads(raw) if
            (o := observation(ticker, r["rate_date"], source, asset=r.get("net_assets"),
                              shares=r.get("shares_outstanding"), nav=r.get("nav")))] if raw else []


def granite(read):
    source = "https://graniteshares.com/etfs/mstp/"
    html = read(source)
    product = re.search(r'var PRODUCT_ID\s*=\s*["\']?([\w-]+)', html)
    endpoint = re.search(r'var NAV_HISTORY_URL\s*=\s*"([^"]+)"\s*\+\s*PRODUCT_ID\s*\+\s*"([^"]+)"', html)
    if not product or not endpoint:
        return []
    url = endpoint.group(1) + product.group(1) + endpoint.group(2)
    if not url.startswith("https://api.graniteshares.com/"):
        # Some issuers serve the widget from a separate US fund-data host.
        from urllib.parse import urlsplit
        hostname = urlsplit(url).hostname
        if urlsplit(url).scheme != "https" or not hostname or not (
            hostname.endswith(".graniteshares.com") or hostname.endswith(".azurewebsites.net")
        ):
            return []
    body = read(url)
    return [o for r in json.loads(body) if not r.get("IsDeleted")
            and (o := observation("MSTP", r["PriceDate"], source, asset=r.get("AUM"),
                                  shares=r.get("SharesOutstanding"), nav=r.get("Price")))] if body else []


def dated_close(ticker, value, close_prices, prior):
    close = number(value)
    if close is None:
        return None
    precision = D(1).scaleb(close.as_tuple().exponent)/2
    hits = [d for (s,d),px in close_prices.items() if s == ticker and
            prior-timedelta(days=8) <= d <= prior and abs(px-close) <= precision]
    return hits[0] if len(hits) == 1 else None


def dated_assets(ticker, value, prior, read):
    match = re.fullmatch(r"\$?([\d,.]+)\s*([KMB])?", (value or "").strip(), re.I)
    if not match:
        return None
    amount = number(match.group(1))
    if not amount:
        return None
    multiplier = D({"K": 1000, "M": 1000000, "B": 1000000000}.get((match.group(2) or "").upper(), 1))
    tolerance = D(1).scaleb(amount.as_tuple().exponent)*multiplier/2
    matches = {date.fromisoformat(r["date"]) for r in etfiq(ticker, prior, read)
               if str(prior-timedelta(days=8)) <= r["date"] <= str(prior)
               and abs(D(r["aum"])-amount*multiplier) <= tolerance}
    return next(iter(matches)) if len(matches) == 1 else None


def issuer_metrics(ticker, read, close_prices, prior):
    """Use dates tied to the issuer's trading/NAV table, never the site clock."""
    from bs4 import BeautifulSoup

    def labelled(container, label):
        node = container.find(string=lambda s: bool(s and s.strip().lower() == label.lower()))
        return node.parent.find_next_sibling().get_text(strip=True) if node and node.parent.find_next_sibling() else None

    if ticker in DEFIANCE:
        source = f"https://www.defianceetfs.com/{ticker.lower()}/"
        soup = BeautifulSoup(read(source), "html.parser")
        shares_node = soup.find(string=lambda s: bool(s and s.strip().lower() == "shares outstanding"))
        if not shares_node:
            return []
        row = shares_node.find_parent(class_="fund-table-row")
        if not row:
            return []
        section = row.parent
        day = (dated_close(ticker, labelled(section, "Closing Price"), close_prices, prior)
               or dated_assets(ticker, labelled(section, "Net Assets"), prior, read))
        item = observation(ticker, day, source, shares=labelled(section, "Shares Outstanding"),
                           nav=labelled(section, "NAV"))
        return [item] if item else []
    source = f"https://leverageshares.com/us/etfs/leverage-shares-2x-long-{LEVERAGE[ticker]}-daily-etf/"
    soup = BeautifulSoup(read(source), "html.parser")
    nav = soup.find(string=lambda t: t is not None and t.strip() == "Net Asset Value (NAV)")
    # Pricing and fund facts are on the same dated issuer page, but separate tables.
    if not nav:
        return []
    market_price = labelled(soup, "Closing Price") or labelled(soup, "Market Price")
    day = dated_close(ticker, market_price, close_prices, prior)
    item = observation(ticker, day, source, shares=labelled(soup, "Shares Outstanding"),
                       nav=labelled(soup, "Net Asset Value (NAV)"))
    return [item] if item else []


def read_cache(path):
    return json.loads(path.read_text()) if path and path.exists() else []


def collect(prior, path, *, read=fetch, seed=(), close_prices=None):
    """Fetch once per source and persist actual dated share/asset observations."""
    previous = read_cache(path)
    candidates = list(previous) + list(seed)
    queries = [(f"etfiq:{s}", etfiq, (s, prior, read)) for s in FUNDS]
    queries += [("etfiq:daily", etfiq_day, (prior, read))]
    queries += [(f"corgi:{s}", corgi, (s, read)) for s in sorted(CORGI)]
    queries += [(f"issuer:{s}", issuer_metrics, (s, read, close_prices or {}, prior))
                for s in sorted(DEFIANCE | LEVERAGE.keys())]
    queries += [("granite:MSTP", granite, (read,))]
    queries += [(f"tradr:{prior-timedelta(days=i)}", tradr, (prior-timedelta(days=i), read))
                for i in range(8) if (prior-timedelta(days=i)).weekday() < 5]
    issues = []
    with ThreadPoolExecutor(max_workers=12) as pool:
        tasks = [(label, pool.submit(f, *args)) for label, f, args in queries]
        for label, task in tasks:
            try:
                rows = task.result()
                if rows:
                    candidates.extend(rows)
                else:
                    issues.append(label)
            except (ValueError, TypeError, AttributeError, KeyError, ImportError):
                issues.append(label)
    dedup = {}
    for row in candidates:
        as_of = date_from(row["date"])
        if row["ticker"] in FUNDS and as_of and as_of <= prior:
            key = row["ticker"], row["date"], row["source"]
            dedup[key] = row
    observations = sorted(dedup.values(), key=lambda r:(r["ticker"], r["date"], r["source"]))
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = [r for r in observations if r["date"] >= str(prior-timedelta(days=180)) or r["shares"]]
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(fresh, indent=2)+"\n")
        temp.replace(path)
    return observations, issues


def resolve(observed, prior, raw_prices, split_prices, corporate_actions):
    """Prefer prior-date AUM, then shares translated into prior-date share units."""
    public = {"issuer": 0, "etfiq": 1, "etfiq_start": 2, "issuer_nav": 3}
    resolved, missing = {}, []
    for ticker in FUNDS:
        rows = [r for r in observed if r["ticker"] == ticker and r["date"] <= str(prior)]
        dated = [r for r in rows if r["date"] == str(prior) and r["basis"] in public and number(r["aum"])]
        if dated:
            exact = min(dated, key=lambda r:public[r["basis"]])
            resolved[ticker] = dict(exact, method="prior_day_aum", valuation_date=str(prior))
            continue
        share_rows = [r for r in rows if number(r["shares"]) and r.get("share_type") in ORDER]
        current_price = raw_prices.get((ticker, prior))
        if not share_rows or not current_price:
            missing.append(ticker)
            continue
        known = max(share_rows, key=lambda r:(r["date"], -ORDER[r["share_type"]]))
        reference = date.fromisoformat(known["date"])
        ratio = D(1)
        for kind in ("forward_splits", "reverse_splits"):
            seen = set()
            for event in corporate_actions.get(kind, []):
                effective = date_from(event.get("ex_date"))
                if event.get("symbol") != ticker or not effective or not reference < effective <= prior:
                    continue
                key = effective, event.get("new_rate"), event.get("old_rate")
                if key in seen:
                    continue
                seen.add(key)
                new, old = number(event.get("new_rate")), number(event.get("old_rate"))
                if not new or not old:
                    raise ValueError(f"Alpaca supplied incomplete split terms for {ticker}")
                ratio *= new/old
        old_raw = raw_prices.get((ticker, reference))
        old_split = split_prices.get((ticker, reference))
        recent_split = split_prices.get((ticker, prior))
        if reference < prior and all((old_raw, old_split, recent_split)):
            verified_ratio = (recent_split/current_price)/(old_split/old_raw)
            if abs(verified_ratio / ratio-D(1)) > D(".02"):
                missing.append(ticker)
                continue
        adjusted_shares = D(known["shares"])*ratio
        resolved[ticker] = dict(known, aum=str(adjusted_shares*current_price), valuation_date=str(prior),
                                shares_on_valuation_date=str(adjusted_shares), split_factor=str(ratio),
                                prior_close=str(current_price), method="shares_times_prior_close")
    return resolved, missing


def seed_rows():
    path = Path(__file__).with_name("closing_flow_share_seed.json")
    return json.loads(path.read_text()) if path.exists() else []
