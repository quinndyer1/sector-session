"""Chronological, cash-only, long equity paper fills on five-minute bars.

The first batch ends at 09:35 New York time. Process every batch through the
official close before using the ending account value for another session.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from datetime import datetime, time, timedelta
from math import floor, isfinite
from zoneinfo import ZoneInfo

from .context import evaluate_context
from .strategy import Bar, Daily, activate, shortlist, signal

NY = ZoneInfo("America/New_York")
BAR = timedelta(minutes=5)


@dataclass(frozen=True)
class Config:
    risk_per_trade: float = 0.0025
    max_name_fraction: float = 0.20
    max_gross_fraction: float = 0.60
    daily_loss_fraction: float = 0.01
    participation: float = 0.01
    max_positions: int = 3
    max_per_sector: int = 1
    max_trades: int = 6
    target_r: float = 2.0
    entry_chase_r: float = 0.25
    slippage_bps: float = 2.0
    fee_per_share: float = 0.005

    def __post_init__(self):
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, bool) or not isinstance(value, (float, int)) or not isfinite(value):
                raise ValueError(f"{item.name} must be a finite number")
        for name in ("risk_per_trade", "max_name_fraction", "max_gross_fraction",
                     "daily_loss_fraction", "participation"):
            if not 0 < getattr(self, name) <= 1:
                raise ValueError(f"{name} must be in (0, 1]")
        for name in ("max_positions", "max_per_sector", "max_trades"):
            if type(getattr(self, name)) is not int or getattr(self, name) < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not 0 <= self.slippage_bps < 10000 or self.fee_per_share < 0:
            raise ValueError("invalid trading costs")
        if self.target_r <= 0 or self.entry_chase_r < 0:
            raise ValueError("invalid target or entry range")


@dataclass(frozen=True)
class Order:
    symbol: str
    setup: str
    sector: str
    signal_end: str
    stop: float
    ceiling: float
    shares: int
    score: float
    risk_multiplier: float


@dataclass(frozen=True)
class Position:
    order: Order
    shares: int
    entry: float
    entry_time: str
    target: float
    initial_risk: float


class Session:
    def __init__(self, daily: dict[str, Daily], opening_equity: float,
                 close_time: datetime, config: Config = Config(), *, profiles=None):
        if not isfinite(opening_equity) or opening_equity <= 0:
            raise ValueError("opening equity must be positive and finite")
        if close_time.utcoffset() is None:
            raise ValueError("close_time must include its UTC offset")
        self.close_time = close_time.astimezone(NY)
        start = self.close_time.replace(hour=9, minute=30, second=0, microsecond=0)
        if self.close_time <= start or (self.close_time - start) % BAR:
            raise ValueError("close must follow the open on a five-minute boundary")
        self.next_end = start + BAR
        self.last_end: datetime | None = None
        self.profiles = profiles
        self.daily = dict(daily)
        if "SPY" not in self.daily:
            raise ValueError("SPY required in prior-close snapshot")
        self.short, sector_audit = shortlist(self.daily)
        self.active: set[str] = set()
        self.audit = [dict(row, event="sector_screen", session=str(start.date())) for row in sector_audit]
        market = self.daily["SPY"]
        if market.close >= market.ema8 >= market.ema21 >= market.sma50:
            self.market_regime, self.market_risk = "uptrend", 1.0
        elif market.close < market.ema8 < market.ema21 < market.sma50:
            self.market_regime, self.market_risk = "downtrend", 0.25
        else:
            self.market_regime, self.market_risk = "mixed", 0.5
        self.audit.append(dict(event="market_regime", session=str(start.date()), symbol="SPY",
                               regime=self.market_regime, risk_multiplier=self.market_risk))
        self.trades: list[dict] = []
        self.history: dict[str, list[Bar]] = defaultdict(list)
        self.positions: dict[str, Position] = {}
        self.pending: list[Order] = []
        self.entered: set[str] = set()
        self.config = config
        self.opening_equity = self.cash = self.equity = float(opening_equity)
        self.halted = self.closed = False

    @property
    def slip(self):
        return self.config.slippage_bps / 10000

    def _validate(self, bars):
        if self.closed:
            raise ValueError("session already closed")
        missing = ({"SPY"} | self.positions.keys()) - bars.keys()
        if missing:
            raise ValueError(f"missing benchmark or held symbol: {sorted(missing)}")
        for key, b in bars.items():
            if key != b.symbol or key not in self.daily:
                raise ValueError(f"unknown or mismatched symbol: {key}")
            if b.end.utcoffset() is None or b.end.astimezone(NY) != self.next_end:
                raise ValueError(f"{key}: expected completed bar ending {self.next_end.isoformat()}")
            prices = (b.open, b.high, b.low, b.close)
            if (any(not isfinite(p) or p <= 0 for p in prices)
                    or b.low > min(b.open, b.close) or b.high < max(b.open, b.close)
                    or not isfinite(b.volume) or b.volume < 0):
                raise ValueError(f"{key}: invalid prices or volume")
            if b.buy_volume is not None and (not isfinite(b.buy_volume) or not 0 <= b.buy_volume <= b.volume):
                raise ValueError(f"{key}: invalid buy volume")
            if (key in self.positions or key == "SPY") and b.volume == 0:
                raise ValueError(f"{key}: no trades for held symbol or benchmark, unable to model fills")

    def _note(self, event, end, **values):
        self.audit.append({"event": event, "bar_end": end.isoformat(), **values})

    def _mark(self, bars, field):
        return self.cash + sum(p.shares * getattr(bars[s], field) for s, p in self.positions.items())

    def _loss_halt(self, equity, end, phase):
        if not self.halted and equity <= self.opening_equity * (1 - self.config.daily_loss_fraction):
            self.halted = True
            self._note("daily_loss_halt", end, phase=phase, equity=equity)
        return self.halted

    def _exit(self, symbol, raw_price, end, reason, phase):
        pos = self.positions.pop(symbol)
        price = raw_price * (1 - self.slip)
        fee = self.config.fee_per_share * pos.shares
        self.cash += pos.shares * price - fee
        pnl = pos.shares * (price - pos.entry) - 2 * fee
        exit_time = end - BAR if phase == "open" else end
        trade = dict(symbol=symbol, sector=pos.order.sector, setup=pos.order.setup,
                     signal_time=pos.order.signal_end, entry_time=pos.entry_time,
                     exit_time=exit_time.isoformat(), exit_phase=phase,
                     entry=pos.entry, exit=price, stop=pos.order.stop, target=pos.target,
                     shares=pos.shares, reason=reason, fees=2 * fee,
                     initial_risk=pos.initial_risk, pnl=pnl, r_multiple=pnl / pos.initial_risk)
        self.trades.append(trade)
        self._note("exit", end, **trade)

    def _try_entry(self, order, bars, end):
        b = bars.get(order.symbol)
        c = self.config
        if not b or b.volume == 0:
            return "missing_or_empty_next_bar"
        if len(self.positions) >= c.max_positions or len(self.entered) >= c.max_trades:
            return "portfolio_limit"
        if sum(p.order.sector == order.sector for p in self.positions.values()) >= c.max_per_sector:
            return "sector_limit"
        fill = b.open * (1 + self.slip)
        if b.open <= order.stop or fill > order.ceiling:
            return "open_outside_entry_range"
        equity = self._mark(bars, "open")
        gross = equity - self.cash
        budget = min(c.max_name_fraction * equity, c.max_gross_fraction * equity - gross)
        unit_risk = fill - order.stop * (1 - self.slip) + 2 * c.fee_per_share
        available_risk = min(equity, self.opening_equity) * c.risk_per_trade
        shares = min(order.shares, floor(available_risk / unit_risk),
                     floor(budget / fill), floor(self.cash / (fill + c.fee_per_share)))
        if shares < 1:
            return "insufficient_buying_power_or_risk_budget"
        target = fill + c.target_r * (fill - order.stop)
        self.cash -= shares * (fill + c.fee_per_share)
        entry_time = (end - BAR).isoformat()
        self.positions[order.symbol] = Position(order, shares, fill, entry_time, target, shares * unit_risk)
        self.entered.add(order.symbol)
        self._note("entry", end, symbol=order.symbol, setup=order.setup, time=entry_time,
                   price=fill, stop=order.stop, target=target, shares=shares)
        return None

    def _queue(self, bars, end):
        # The volume used for sizing belongs to the completed signal bar.
        c = self.config
        for sym in sorted(self.history):
            history = self.history[sym]
            daily = self.daily[sym]
            if (sym in self.entered or sym == "SPY" or sym == daily.sector
                    or daily.sector not in self.active or daily.sector not in bars):
                continue
            candidate = signal(history, daily, bars["SPY"], bars[daily.sector],
                               self.daily["SPY"], self.daily[daily.sector])
            if candidate is None:
                continue
            bar = bars[sym]
            stop = candidate.stop
            if not (0 < stop < bar.close) or not isfinite(candidate.score):
                raise ValueError(f"invalid strategy signal for {sym}")
            multiplier, context_reason = 1.0, "price_volume"
            if self.profiles is not None:
                profile = self.profiles.get(sym)
                if profile is None:
                    self._note("context_rejected", end, symbol=sym, reason="missing_profile")
                    continue
                allowed, multiplier, context_reason = evaluate_context(profile, history, candidate)
                if not allowed:
                    self._note("context_rejected", end, symbol=sym, reason=context_reason)
                    continue
            multiplier *= self.market_risk
            ceiling = bar.close * (1 + self.slip) + c.entry_chase_r * (bar.close - stop)
            unit_risk = ceiling - stop * (1 - self.slip) + 2 * c.fee_per_share
            shares = min(floor(min(self.opening_equity, self.equity) * c.risk_per_trade * multiplier / unit_risk),
                         floor(bar.volume * c.participation))
            if shares < 1:
                self._note("order_canceled", end, symbol=sym, reason="size_below_one")
                continue
            order = Order(sym, candidate.setup, daily.sector, end.isoformat(), stop, ceiling, shares, candidate.score, multiplier)
            self.pending.append(order)
            self._note("signal", end, confirmation=("classified_volume" if bar.buy_volume is not None
                                                   else "ohlcv_proxy"), context=context_reason, **asdict(order))
        self.pending.sort(key=lambda order: (-order.score, order.symbol))

    def _active_sectors(self, liquid):
        return activate(self.short, self.daily, liquid)

    def step(self, bars: dict[str, Bar]):
        """Consume one completed batch. All fills are local simulated fills."""
        self._validate(bars)
        end = self.next_end
        at_close = end == self.close_time
        # Open: only previously held exposure and pending instructions exist.
        self._loss_halt(self._mark(bars, "open"), end, "open")
        for symbol, p in list(self.positions.items()):
            opened = bars[symbol].open
            if at_close or self.halted:
                self._exit(symbol, opened, end, "daily_loss" if self.halted else "session_flatten", "open")
            elif opened <= p.order.stop:
                self._exit(symbol, opened, end, "gap_stop", "open")
            elif opened >= p.target:
                self._exit(symbol, p.target, end, "gap_target", "open")
        if self._loss_halt(self._mark(bars, "open"), end, "after_open_exits"):
            for symbol in list(self.positions):
                self._exit(symbol, bars[symbol].open, end, "daily_loss", "open")
        for order in self.pending:
            reason = "session_closed_or_halted" if at_close or self.halted else self._try_entry(order, bars, end)
            if reason:
                self._note("order_canceled", end, symbol=order.symbol, reason=reason)
        self.pending = []
        # Range: open entries are in place before any same-bar bracket exits.
        for symbol, p in list(self.positions.items()):
            b = bars[symbol]
            if b.low <= p.order.stop:
                self._exit(symbol, p.order.stop, end, "stop", "within_bar")
            elif b.high >= p.target:
                self._exit(symbol, p.target, end, "target", "within_bar")
        self.equity = self._mark(bars, "close")
        self._loss_halt(self.equity, end, "close")
        intraday_time = end.time()
        if intraday_time == time(10, 15):
            liquid = {s: b for s, b in bars.items() if b.volume > 0}
            self.active = self._active_sectors(liquid)
            self._note("sector_activation", end, sectors=sorted(self.active))
        # A halt or missing stock bar invalidates its continuous setup history.
        for symbol in list(self.history):
            if symbol not in bars or bars[symbol].volume == 0:
                del self.history[symbol]
        for symbol, b in bars.items():
            if b.volume > 0:
                self.history[symbol].append(b)
        if (self.active and not self.halted and len(self.entered) < self.config.max_trades
                and end < self.close_time - timedelta(minutes=30)):
            self._queue(bars, end)
        self.last_end = end
        self.next_end += BAR
        self.closed = at_close
        if at_close:
            self._note("session_close", end, equity=self.equity)
