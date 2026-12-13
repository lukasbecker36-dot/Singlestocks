#!/usr/bin/env python3
"""Backtest simple alternatives to momentum rotation, against a world tracker.

  A. Fixed mix 70/20/10: world equity / UK gilts / gold, rebalanced yearly
  B. Fixed mix 60/40: world equity / UK gilts, rebalanced yearly
  C. Core-satellite: 85% world equity + 15% momentum top-8 sleeve (momentum.py rules)
  D. Inverse volatility: world equity, gilts, index-linked gilts, gold, weighted by
     1 / (6-month volatility), rebalanced monthly

Reuses momentum.py's price cache, data cleaning and stats. Run momentum.py first if
the cache doesn't exist yet.

Usage: python alternatives.py
"""
from __future__ import annotations

import logging
import sys

import numpy as np
import pandas as pd

import momentum as m

EQUITY, GILTS, LINKERS, GOLD = "VWRL", "IGLT", "INXG", "SGLN"
FIXED_MIXES = {
    "A. 70/20/10 world/gilts/gold": {EQUITY: 0.70, GILTS: 0.20, GOLD: 0.10},
    "B. 60/40 world/gilts": {EQUITY: 0.60, GILTS: 0.40},
}
CORE_WEIGHT = 0.85
INV_VOL_ASSETS = (EQUITY, GILTS, LINKERS, GOLD)
VOL_DAYS = 126

log = logging.getLogger("alternatives")


def fixed_mix(monthly: pd.DataFrame, weights: dict[str, float],
              rebalance_month: int = 12) -> pd.Series:
    """Buy-and-hold between yearly rebalances, so weights drift as markets move."""
    target = pd.Series(weights)
    w = target.copy()
    out = {}
    for dt, row in monthly[target.index].iterrows():
        growth = w * (1 + row)
        r = growth.sum() - 1
        w = growth / growth.sum()
        if dt.month == rebalance_month:
            r -= (w - target).abs().sum() * m.COST_PER_SIDE
            w = target.copy()
        out[dt] = r
    return pd.Series(out)


def inverse_vol(close: pd.DataFrame, monthly: pd.DataFrame,
                me: pd.DatetimeIndex) -> pd.Series:
    daily = close[list(INV_VOL_ASSETS)].pct_change(fill_method=None)
    out, prev = {}, pd.Series(0.0, index=list(INV_VOL_ASSETS))
    for t0, t1 in zip(me[:-1], me[1:]):
        vol = daily.loc[:t0].iloc[-VOL_DAYS:].std()
        if vol.isna().any():
            continue
        w = (1 / vol) / (1 / vol).sum()
        out[t1] = (w * monthly.loc[t1, w.index]).sum() - (w - prev).abs().sum() * m.COST_PER_SIDE
        prev = w
    return pd.Series(out)


def latest_inv_vol_weights(close: pd.DataFrame) -> pd.Series:
    vol = close[list(INV_VOL_ASSETS)].pct_change(fill_method=None).iloc[-VOL_DAYS:].std()
    return (1 / vol) / (1 / vol).sum()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    pd.set_option("display.width", 200)
    universe = pd.read_csv(m.HERE / "universe.csv")
    raw = m.load_history(universe["ticker"].tolist(), refresh=False)
    close, _ = m.clean_prices(raw)
    me = m.month_ends(close.index)
    monthly = close.ffill().reindex(me).pct_change()
    cash_m = m.monthly_from_prices((1 + m.cash_series(close)).cumprod(), me)

    bench = monthly[EQUITY].dropna()
    runs: dict[str, pd.Series] = {f"Benchmark: 100% {EQUITY}": bench}
    for name, w in FIXED_MIXES.items():
        runs[name] = fixed_mix(monthly.loc[bench.index], w)
    mom = m.backtest(close, m.TOP_N)
    runs["C. Core-satellite 85% world + 15% momentum"] = (
        CORE_WEIGHT * bench + (1 - CORE_WEIGHT) * mom.reindex(bench.index))
    runs["D. Inverse vol (world/gilts/linkers/gold)"] = inverse_vol(close, monthly, me)
    runs[f"Momentum top {m.TOP_N} (for reference)"] = mom

    # Common window where every run has data
    common = bench.index
    for r in runs.values():
        common = common.intersection(r.dropna().index)
    table = pd.DataFrame({k: m.stats(v.reindex(common), cash_m) for k, v in runs.items()}).T
    print(f"\n=== Backtest {common[0]:%b %Y} - {common[-1]:%b %Y}, "
          f"{m.COST_PER_SIDE:.1%} cost per trade side ===")
    print(table.round(2).to_string())

    yearly = pd.DataFrame({k[:2] if k[1] == "." else k.split()[0]:
                           (1 + v.reindex(common)).groupby(common.year).prod() - 1
                           for k, v in runs.items()}) * 100
    print("\nCalendar-year returns % (columns: Benchmark, A-D, Momentum):")
    print(yearly.round(1).to_string())

    # Biggest stress periods for the benchmark
    eq = pd.DataFrame({k: (1 + v.reindex(common)).cumprod() for k, v in runs.items()})
    eq.to_csv(m.HERE / "alternatives_equity.csv")
    print("\nReturn over key sell-offs %:")
    periods = {"2018 Q4": ("2018-09", "2018-12"), "Covid Feb-Mar 2020": ("2020-01", "2020-03"),
               "2022": ("2021-12", "2022-12")}
    stress = {}
    for label, (a, b) in periods.items():
        start = eq.loc[:a].iloc[-1]
        end = eq.loc[:b].iloc[-1]
        stress[label] = (end / start - 1) * 100
    print(pd.DataFrame(stress).round(1).to_string())

    print("\nInverse-vol weights today:",
          ", ".join(f"{k} {v:.0%}" for k, v in latest_inv_vol_weights(close).items()))
    print("\nFunds: VWRL world equity, IGLT UK gilts, INXG index-linked gilts, SGLN gold. "
          "Total returns from Yahoo adjusted closes. Past performance does not predict "
          "future returns. Not financial advice.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
