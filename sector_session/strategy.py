"""Long US equities, closed five-minute bars. Returns are fractions throughout."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from math import isfinite, isclose
from statistics import mean, median
from zoneinfo import ZoneInfo

SECTORS = ("XLB", "XLC", "XLE", "XLF", "XLI", "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY")
NY = ZoneInfo("America/New_York")
STEP = timedelta(minutes=5)


@dataclass(frozen=True)
class Daily:
    """As of the prior regular close. sector is the corresponding ETF symbol."""
    symbol: str
    sector: str
    kind: str
    close: float
    cap: float
    adv90: float
    ret5: float
    ret20: float
    sma50: float
    ema8: float
    ema21: float


@dataclass(frozen=True)
class Bar:
    """end is the aware timestamp at which this completed bar became known."""
    symbol: str
    end: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float
    buy_volume: float | None = None


@dataclass(frozen=True)
class Signal:
    symbol: str
    setup: str
    stop: float
    score: float


def liquid_stock(row: Daily) -> bool:
    return (row.kind in {"common", "reit"} and row.close >= 5
            and row.cap >= 1_000_000_000 and row.adv90 >= 500_000)


def _at_least(value: float, floor: float) -> bool:
    return value >= floor or isclose(value, floor, rel_tol=0, abs_tol=1e-12)


def shortlist(daily: dict[str, Daily]) -> tuple[set[str], list[dict]]:
    """Freeze candidate sectors before the open; audit every exclusion."""
    symbols = (*SECTORS, "SPY")
    for symbol in symbols:
        row = daily.get(symbol)
        if (row is None or row.symbol != symbol or row.kind != "etf"
                or not all(isfinite(x) for x in (row.ret20, row.ret5, row.close))
                or row.close <= 0):
            raise ValueError(f"Missing or invalid reference ETF snapshot for {symbol}")
    spy = daily["SPY"]
    ranks = {s: i for i, s in enumerate(
        sorted(SECTORS, key=lambda s: (-daily[s].ret20, s)), 1)}
    universe = {s: [] for s in SECTORS}
    for stock in daily.values():
        if stock.sector in universe and liquid_stock(stock):
            universe[stock.sector].append(stock)

    allowed = set()
    audit = []
    for sector in SECTORS:
        row = daily[sector]
        base = universe[sector]
        count = sum(s.ret20 >= 0 and s.sma50 > 0 and s.close >= s.sma50 for s in base)
        ratio = count / len(base) if base else 0.0
        diff20 = row.ret20 - spy.ret20
        diff5 = row.ret5 - spy.ret5
        checks = {
            "top_four": ranks[sector] <= 4,
            "four_week_positive": row.ret20 > 0,
            "four_week_lead": _at_least(diff20, .01),
            "five_day_positive": row.ret5 > 0,
            "five_day_lead": _at_least(diff5, .005),
            "breadth_universe": len(base) >= 20,
            "breadth_share": ratio >= .60,
        }
        failures = [label for label, passed in checks.items() if not passed]
        if not failures:
            allowed.add(sector)
        audit.append(dict(sector=sector, rank=ranks[sector], ret20=row.ret20, ret5=row.ret5,
                          excess20=diff20, excess5=diff5, breadth_total=len(base),
                          breadth_passing=count, breadth=ratio, passed=not failures,
                          reasons=failures))
    return allowed, audit


def activate(short: set[str], daily: dict[str, Daily], bars: dict[str, Bar]) -> set[str]:
    """Called once at the gate. Require synchronous data observed by 10:15 ET."""
    market = bars.get("SPY")
    if market is None or market.symbol != "SPY" or market.end.utcoffset() is None:
        return set()
    if not time(10) <= market.end.astimezone(NY).time() <= time(10, 15):
        return set()
    market_return = market.close / daily["SPY"].close - 1
    result = set()
    for symbol in short:
        bar = bars.get(symbol)
        if bar is None or bar.symbol != symbol or bar.end != market.end:
            continue
        today = bar.close / daily[symbol].close - 1
        if today > 0 and _at_least(today - market_return, .0025):
            result.add(symbol)
    return result


def signal(history: list[Bar], daily: Daily, market: Bar, sector: Bar,
           market_daily: Daily, sector_daily: Daily) -> Signal | None:
    """Evaluate the most recent closed stock bar after the sector gate."""
    if len(history) < 9 or not liquid_stock(daily):
        return None
    bar = history[-1]
    if (bar.symbol != daily.symbol or bar.end.utcoffset() is None
            or sector.symbol != sector_daily.symbol or sector.symbol != daily.sector
            or market.symbol != market_daily.symbol or market.symbol != "SPY"
            or sector.end != bar.end or market.end != bar.end):
        return None
    end = bar.end.astimezone(NY)
    first = history[0].end.astimezone(NY)
    if (end.date() != first.date() or first.time() != time(9, 35)
            or any(b.symbol != daily.symbol or b.end != first + i * STEP
                   for i, b in enumerate(history))):
        return None
    if not (daily.close >= daily.ema8 > daily.ema21 > daily.sma50 > 0
            and daily.ret20 >= sector_daily.ret20):
        return None
    intraday = bar.close / daily.close - 1
    sector_return = sector.close / sector_daily.close - 1
    market_return = market.close / market_daily.close - 1
    if intraday <= 0 or not _at_least(intraday, max(sector_return, market_return)):
        return None

    prior = history[-9:-1]
    previous_close = history[-10].close if len(history) >= 10 else daily.close
    ranges = []
    for completed in prior:
        ranges.append(max(completed.high, previous_close) - min(completed.low, previous_close))
        previous_close = completed.close
    atr = mean(ranges)
    baseline_volume = median(b.volume for b in prior)
    if atr <= 0 or baseline_volume <= 0 or bar.volume <= 0 or bar.high <= bar.low:
        return None
    relative_volume = bar.volume / baseline_volume
    close_location = (bar.close - bar.low) / (bar.high - bar.low)
    if relative_volume < 1.5 or bar.close <= bar.open or close_location < 2/3:
        return None
    if bar.buy_volume is not None and not (.55 <= bar.buy_volume / bar.volume <= 1):
        return None
    # Typical-price weighted OHLCV approximation of the session VWAP.
    volume = sum(b.volume for b in history)
    vwap = sum((b.high + b.low + b.close) / 3 * b.volume for b in history) / volume
    if bar.close <= vwap:
        return None

    support = min(b.low for b in prior[-5:])
    pad = max(.01, .10 * atr)
    # Two attempts at the same support with sell-side aggression and two
    # buy-side responses. Aggregate tape sides cannot identify passive fills.
    first_test, response, retest = prior[-3:]
    old_floor = min(b.low for b in prior[-7:-3])
    tape = (first_test, response, retest, bar)
    double_test = (
        all(b.buy_volume is not None and b.volume > 0 for b in tape)
        and first_test.low <= old_floor - .01 and first_test.close >= old_floor
        and response.close > first_test.high
        and first_test.low - pad <= retest.low <= old_floor + pad
        and retest.close >= old_floor and bar.close > retest.high
        and first_test.buy_volume / first_test.volume < .5
        and response.buy_volume / response.volume >= .55
        and retest.buy_volume / retest.volume < .5
    )
    if double_test:
        setup = "double_test_flow"
        invalidation = min(first_test.low, retest.low, bar.low)
    elif bar.low <= support - .01 and bar.close > support:
        setup, invalidation = "failed_breakdown", bar.low
    else:
        base = prior[-3:]
        floor = min(b.low for b in base)
        ceiling = max(b.high for b in base)
        compressed = (ceiling - floor <= 2 * atr
                      and mean(b.volume for b in base) <= mean(b.volume for b in prior[:-3]))
        if compressed and bar.close > max(b.high for b in prior[-6:]):
            setup, invalidation = "breakout", floor
        else:
            peak, down1, down2 = prior[-3:]
            impulse = peak.close > max(b.high for b in prior[-6:-3])
            orderly_pullback = (peak.close > down1.close > down2.close
                                and mean([down1.volume, down2.volume]) <= peak.volume)
            if not (impulse and orderly_pullback and bar.close > down2.high):
                return None
            setup = "pullback"
            invalidation = min(down1.low, down2.low, bar.low)
    stop = invalidation - pad
    if stop <= 0 or stop >= bar.close:
        return None
    # A point per percentage point of excess return. Cap volume's contribution.
    score = (100 * (daily.ret20 - sector_daily.ret20)
             + 100 * (intraday - sector_return) + min(relative_volume, 5.0))
    return Signal(daily.symbol, setup, stop, score)
