# Test what the sector filter adds

Choose a holdout date before inspecting outcomes. The start date must appear in the enabled exchange calendar. The study begins at that session's open, runs through the last enabled session, and gives each policy the same starting cash.

```sh
python -m sector_session.compare --data /path/to/data --out /path/to/new-study \
  --holdout 2025-06-02 --equity 100000
```

The **filtered** portfolio applies the published relative-return, rank, breadth, and morning confirmation gates. The **unrestricted** portfolio admits all sector ETFs that supplied a positive-volume bar at the same 10:15 ET decision. Both portfolios still require an eligible stock to lead its sector, outperform intraday, meet the same setup, and satisfy the same context and risk rules. Both see the same five-minute bars, sector ETF prices, liquidity and execution costs. Each portfolio's cash and available slots follow its own trade history.

`comparison.json` reports each portfolio's ending equity, trade count, net P&L, net return, maximum drawdown measured at five-minute closes, and fraction of sessions with zero trades. Return, drawdown, and no-trade-day share are fractions. Multiply their differences by 100 for percentage points. All differences subtract **unrestricted** from **filtered**. A negative difference in drawdown means the filtered portfolio had a shallower loss from its own high. The two subdirectories contain trades, marked equity, sector decisions, and daily summaries. The unrestricted audit retains the normal pre-open sector calculation for inspection. Its 10:15 activation record shows the altered decision.

This is a descriptive comparison of two simulated portfolios on one sample. A higher return after filtering can result from fewer positions, different sector exposure, or trade selection. A preselected holdout with full historical membership and transaction costs helps assess whether those outcomes generalize. Reselecting thresholds or dates after seeing results makes that period part of model development.
