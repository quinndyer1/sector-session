"""Optional prior-session volume profiles, timestamped gamma context and classified trade footprints."""
import argparse
import csv
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from itertools import groupby
from math import isfinite
from pathlib import Path
import tempfile

from .strategy import Bar, NY, Signal


@dataclass(frozen=True)
class Profile:
    symbol: str
    prior_session: str
    older_session: str
    available_at: str
    val: float
    poc: float
    vah: float
    older_poc: float
    gamma: float | None = None
    gamma_unit: str = ""
    gamma_asof: str = ""
    call_wall: float | None = None
    put_wall: float | None = None
    gamma_flip: float | None = None


@dataclass(frozen=True)
class FootprintBar(Bar):
    bin_size: float = .01
    bar_poc: float = 0.
    poc_delta: float = 0.
    lower_wick_volume: float = 0.
    lower_wick_delta: float = 0.


FP_FIELDS = ("bin_size", "bar_poc", "poc_delta", "lower_wick_volume", "lower_wick_delta")
PROFILE_FIELDS = tuple(Profile.__dataclass_fields__)
BAR_FIELDS = ("symbol", "end", "open", "high", "low", "close", "volume", "buy_volume", *FP_FIELDS)


def with_footprint(bar, row):
    if all(row.get(k) in (None, "") for k in FP_FIELDS):
        return bar
    if any(row.get(k) in (None, "") for k in FP_FIELDS) or bar.buy_volume is None:
        raise ValueError("Footprint fields must appear together with classified buy volume")
    vals = [float(row[k]) for k in FP_FIELDS]
    tick, poc, delta, wick_vol, wick_delta = vals
    if (not all(isfinite(v) for v in vals) or tick <= 0 or poc <= 0
            or not bar.low - tick < poc <= bar.high + 1e-9
            or abs(delta) > bar.volume or not 0 <= wick_vol <= bar.volume
            or abs(wick_delta) > wick_vol):
        raise ValueError("Invalid footprint or volume attribution")
    return FootprintBar(**asdict(bar), **dict(zip(FP_FIELDS, vals)))


def aware(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("Input timestamp needs its observed UTC offset")
    return stamp.astimezone(NY)


def previous(root, day):
    from .data import calendar_rows
    cal = calendar_rows(root)
    if day not in cal:
        raise ValueError(f"{day} missing from calendar")
    before = [d for d in cal if d < day]
    if len(before) < 2:
        raise ValueError("Need two prior trading sessions")
    return before[-2], before[-1], cal


def _optional(r, k):
    if r.get(k) in (None, ""):
        return None
    v = float(r[k])
    if not isfinite(v):
        raise ValueError(f"Invalid value in {k}")
    return v


def _profile(r, older, prior, calendar, day):
    from .data import positive, symbol
    opened = datetime.combine(day, time(9, 30), NY)
    published = aware(r["available_at"])
    if (r["prior_session"] != str(prior) or r["older_session"] != str(older)
            or not calendar[prior][0] <= published < opened):
        raise ValueError(f"Stale or future profile for {r['symbol']}")
    vals = {k: positive(r[k]) for k in ("val", "poc", "vah", "older_poc")}
    if not vals["val"] <= vals["poc"] <= vals["vah"]:
        raise ValueError("Require VAL <= POC <= VAH")
    extras = {k: _optional(r, k) for k in ("gamma", "call_wall", "put_wall", "gamma_flip")}
    gamma_date, unit = r.get("gamma_asof", ""), r.get("gamma_unit", "")
    if any(v is not None for v in extras.values()):
        if (extras["gamma"] is None or unit != "USD_per_1pct"
                or not calendar[prior][0] <= aware(gamma_date) <= published
                or any(v is not None and v <= 0 for k, v in extras.items() if k != "gamma")):
            raise ValueError("Invalid gamma units, timestamps or wall prices")
    elif gamma_date or unit:
        raise ValueError("Gamma timestamp/units require an estimate")
    return Profile(symbol(r["symbol"]), str(prior), str(older), published.isoformat(), **vals,
                   **extras, gamma_unit=unit, gamma_asof=gamma_date)


def load_context(root, day):
    from .data import rows
    root = Path(root)
    folder = root / "profiles"
    if not folder.exists():
        return None
    older, prior, calendar = previous(root, day)
    result = {}
    for r in rows(folder / f"{day}.csv", PROFILE_FIELDS[:8]):
        p = _profile(r, older, prior, calendar, day)
        if p.symbol in result:
            raise ValueError(f"Duplicate context for {p.symbol}")
        result[p.symbol] = p
    return result


def evaluate_context(profile, history: list[Bar], signal: Signal):
    if profile is None:
        return False, 0., "missing_stock_profile"
    if len(history) < 3 or signal.symbol != profile.symbol or history[-1].symbol != signal.symbol:
        return False, 0., "profile_symbol_or_history"
    if profile.poc < profile.older_poc:
        return False, 0., "falling_point_of_control"
    b = history[-1]
    lows = min(x.low for x in history[-3:])
    if signal.setup == "failed_breakdown":
        if lows >= profile.val or b.close < profile.val:
            return False, 0., "value_low_not_reclaimed"
        if isinstance(b, FootprintBar):
            absorption = any(isinstance(x, FootprintBar) and x.low < profile.val
                             and x.bar_poc + x.bin_size <= min(x.open, x.close) + 1e-9
                             and x.poc_delta < 0 and x.lower_wick_delta < 0
                             for x in history[-2:])
            if not absorption:
                return False, 0., "no_lower_wick_sell_absorption"
    elif signal.setup == "pullback":
        if not any(lows <= level < b.close for level in (profile.val, profile.poc, profile.vah)):
            return False, 0., "pullback_missed_value_reference"
    elif signal.setup == "breakout":
        if not lows <= profile.vah < b.close:
            return False, 0., "value_high_not_crossed"
    else:
        return False, 0., "unknown_profile_setup"
    if profile.gamma is not None and profile.gamma < 0:
        return True, .5, "confirmed_negative_gamma_half_risk"
    return True, 1., "confirmed_profile"


def value_area(volumes):
    """Expand from the POC to 70% of volume, taking the larger neighbor. Ties go lower."""
    levels = sorted(volumes)
    if not levels:
        raise ValueError("Empty volume profile")
    poc = max(levels, key=lambda p: (volumes[p], -p))
    left = right = levels.index(poc)
    volume = volumes[poc]
    total = sum(volumes.values())
    while 10 * volume < 7 * total:
        if right == len(levels) - 1 or (left > 0 and volumes[levels[left-1]] >= volumes[levels[right+1]]):
            left -= 1
            volume += volumes[levels[left]]
        else:
            right += 1
            volume += volumes[levels[right]]
    return levels[left], poc, levels[right]


def footprint(prints, sym, end, tick):
    """Use integer share counts and Decimal price bins; trade order breaks timestamp ties."""
    prices, buys, sells = [], defaultdict(int), defaultdict(int)
    for price, size, side in prints:
        prices.append(price)
        level = price // tick * tick
        if level <= 0:
            raise ValueError("Choose a bin smaller than the instrument price")
        (buys if side == "buy" else sells)[level] += size
    total = {p: buys[p] + sells[p] for p in buys.keys() | sells.keys()}
    poc = max(total, key=lambda p: (total[p], -p))
    wick = [p for p in total if p + tick <= min(prices[0], prices[-1])]
    return dict(symbol=sym,end=end.isoformat(),open=prices[0],high=max(prices),low=min(prices),
                close=prices[-1],volume=sum(total.values()),buy_volume=sum(buys.values()),
                bin_size=tick,bar_poc=poc,poc_delta=buys[poc]-sells[poc],
                lower_wick_volume=sum(total[p] for p in wick),
                lower_wick_delta=sum(buys[p]-sells[p] for p in wick)), total


def _trades(path, day, close):
    from .data import rows, symbol
    start = datetime.combine(day, time(9, 30), NY)
    last = start
    seen = set()
    for r in rows(path, ("timestamp", "symbol", "price", "size", "side", "trade_id")):
        stamp = aware(r["timestamp"])
        sym = symbol(r["symbol"])
        price, qty = Decimal(r["price"]), int(r["size"])
        identity = (sym, r["trade_id"])
        if (not start <= stamp < close or stamp < last or not price.is_finite() or price <= 0
                or qty <= 0 or r["side"] not in {"buy", "sell"} or not r["trade_id"] or identity in seen):
            raise ValueError(f"Invalid, duplicate, unsorted or out-of-session print for {sym} at {stamp}")
        seen.add(identity)
        last = stamp
        minutes = int((stamp - start).total_seconds() // 300 + 1) * 5
        yield start + timedelta(minutes=minutes), sym, (price, qty, r["side"])


def _write(path, columns, records):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        writer.writerows(records)


def aggregate(root, day, trades, bin_size, available_at, totals=None):
    from .data import calendar_rows
    root = Path(root)
    close = calendar_rows(root)[day][0]
    known = aware(available_at)
    tick = Decimal(bin_size)
    if not tick.is_finite() or tick <= 0 or known < close:
        raise ValueError("Require a positive price bin and tape availability at or after the close")
    (root / "bars").mkdir(exist_ok=True)
    (root / "distributions").mkdir(exist_ok=True)
    bar_path = root / "bars" / f"{day}.csv"
    dist_path = root / "distributions" / f"{day}.csv"
    if bar_path.exists() or dist_path.exists():
        raise FileExistsError("Bar or distribution file already exists for this day")
    levels = defaultdict(lambda: defaultdict(int))
    with tempfile.TemporaryDirectory(dir=root) as work:
        tmp = Path(work)
        with (tmp / "bars").open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=BAR_FIELDS)
            writer.writeheader()
            for end, group in groupby(_trades(trades, day, close), key=lambda v: v[0]):
                by_sym = defaultdict(list)
                for _, sym, trade in group:
                    by_sym[sym].append(trade)
                for sym, prints in sorted(by_sym.items()):
                    bar, volume = footprint(prints, sym, end, tick)
                    writer.writerow(bar)
                    for p, v in volume.items():
                        levels[sym][p] += v
        if not levels:
            raise ValueError("Empty trade feed")
        if totals:
            from .data import rows
            expected = {}
            for row in rows(totals, ("symbol", "volume")):
                if row["symbol"] in expected:
                    raise ValueError("Duplicate symbol in independent volume totals")
                expected[row["symbol"]] = int(row["volume"])
            if {s: sum(v.values()) for s, v in levels.items()} != expected:
                raise ValueError("Classified tape does not reconcile to independent share totals")
        records = []
        for sym, volume in sorted(levels.items()):
            lo, poc, hi = value_area(volume)
            records.append(dict(symbol=sym, session=day, available_at=known.isoformat(),
                                val=lo, poc=poc, vah=hi))
        _write(tmp / "dist", records[0].keys(), records)
        # Exclusive hard links avoid clobbering pre-existing or concurrently generated data.
        bar_path.hardlink_to(tmp / "bars")
        try:
            dist_path.hardlink_to(tmp / "dist")
        except BaseException:
            bar_path.unlink()
            raise


def profiles(root, day, gamma=None):
    from .data import rows
    root = Path(root)
    older, prior, calendar = previous(root, day)
    rcols = ("symbol", "session", "available_at", "val", "poc", "vah")
    def read_set(path, columns):
        indexed = {}
        for r in rows(path, columns):
            if r["symbol"] in indexed:
                raise ValueError(f"Duplicate symbol in {path}")
            indexed[r["symbol"]] = r
        return indexed
    # Normalize raw profile prices into the trade session's share units.
    factors = {}
    splitfile = root / "splits.csv"
    if splitfile.is_file():
        from .data import positive
        for r in rows(splitfile, ("date", "symbol", "ratio")):
            key = (date.fromisoformat(r["date"]), r["symbol"])
            if key in factors:
                raise ValueError("Duplicate split")
            factors[key] = positive(r["ratio"])
    vals = [read_set(root / "distributions" / f"{d}.csv", rcols) for d in (older, prior)]
    gamma_rows = read_set(gamma, ("symbol", "gamma", "gamma_unit", "gamma_asof")) if gamma else {}
    records = []
    for sym in sorted(vals[0].keys() & vals[1].keys()):
        old, new = (v[sym] for v in vals)
        if old["session"] != str(older) or new["session"] != str(prior):
            raise ValueError("Distribution has wrong source session")
        ts = [aware(old["available_at"]), aware(new["available_at"])]
        if ts[0] < calendar[older][0] or ts[1] < calendar[prior][0]:
            raise ValueError("Distribution was timestamped before its source session closed")
        g = gamma_rows.get(sym, {})
        if g:
            ts.append(aware(g["gamma_asof"]))
        today_split = factors.get((day, sym), 1.)
        prior_split = factors.get((prior, sym), 1.)
        row = dict(symbol=sym, prior_session=str(prior), older_session=str(older),
                   available_at=max(ts).isoformat(), val=float(new["val"]) / today_split,
                   poc=float(new["poc"]) / today_split, vah=float(new["vah"]) / today_split,
                   older_poc=float(old["poc"]) / (prior_split * today_split))
        for k in PROFILE_FIELDS[8:]:
            row[k] = g.get(k, "")
        records.append(asdict(_profile(row, older, prior, calendar, day)))
    if not records:
        raise ValueError("No symbols overlap across prior profiles")
    folder = root / "profiles"
    folder.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as working:
        temp = Path(working) / "output"
        _write(temp, PROFILE_FIELDS, records)
        (folder / f"{day}.csv").hardlink_to(temp)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="command", required=True)
    tape = commands.add_parser("aggregate")
    levels = commands.add_parser("profiles")
    for p in (tape, levels):
        p.add_argument("--data", required=True, type=Path)
        p.add_argument("--day", required=True, type=date.fromisoformat)
    tape.add_argument("--trades", type=Path, required=True)
    tape.add_argument("--bin-size", default=".01")
    tape.add_argument("--available-at", required=True)
    tape.add_argument("--totals", type=Path)
    levels.add_argument("--gamma", type=Path)
    args = cli.parse_args()
    if args.command == "aggregate":
        aggregate(args.data, args.day, args.trades, args.bin_size, args.available_at, args.totals)
    else:
        profiles(args.data, args.day, args.gamma)


if __name__ == "__main__":
    main()
