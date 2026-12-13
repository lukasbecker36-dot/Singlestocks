#!/usr/bin/env python3
"""Test entry filters for cutting false starts in trend.py's strategy.

Each filter is added on its own to the base entry rule (10% trailing stop exit), then
judged on 2012-2019 only. Filters that helped there are combined and checked on
2020-2026, which played no part in choosing them (out-of-sample test).

Usage: python filters.py
"""
from __future__ import annotations

import logging
import sys

import pandas as pd

import momentum as m
import trend as t

EXIT = "trail10"
SPLIT = "2019-12-31"


def run(p, ind, cash_r, me, filters: tuple[str, ...]) -> tuple[pd.Series, pd.DataFrame]:
    sig = t.entry_signal(p, ind, filters)
    d, tr = t.backtest(p, ind, sig, cash_r, EXIT)
    mon = (1 + d).groupby(d.index.to_period("M")).prod() - 1
    mon.index = me[me >= d.index[0]][:len(mon)]
    return mon, tr


def summarise(mon: pd.Series, tr: pd.DataFrame, cash_m: pd.Series, a: str, b: str) -> dict:
    r = mon.loc[a:b]
    trp = tr[(tr.exit > a) & (tr.exit <= b)]
    st = m.stats(r, cash_m)
    ts = t.trade_stats(trp, len(r) / 12)
    return {"CAGR %": st["CAGR %"], "Sharpe": st["Sharpe"], "Max DD %": st["Max DD %"],
            "Trades/yr": ts["Trades/yr"], "Win %": ts["Win %"],
            "Avg win %": ts["Avg win %"], "Avg loss %": ts["Avg loss %"]}


def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    pd.set_option("display.width", 200)
    universe = pd.read_csv(m.HERE / "universe.csv")
    raw = m.load_history(universe["ticker"].tolist(), refresh=False)
    close, _ = m.clean_prices(raw)
    p = close.ffill().where(close.ffill().notna())
    p = p.loc[:, p.notna().sum() > t.SMA_LONG]
    ind = t.indicators(p)
    cash_r = m.cash_series(close).reindex(p.index).fillna(0)
    me = m.month_ends(p.index)
    cash_m = m.monthly_from_prices((1 + cash_r).cumprod(), me)
    bench = m.monthly_from_prices(p[m.BENCHMARK], me)

    runs = {}
    for f in [()] + [(k,) for k in t.FILTERS]:
        print("running", f or "base", flush=True)
        runs[f] = run(p, ind, cash_r, me, f)

    def table(a, b, keys):
        rows = {("base" if not k else " + ".join(k)): summarise(*runs[k], cash_m, a, b)
                for k in keys}
        rows["VWRL (benchmark)"] = {"CAGR %": m.stats(bench.loc[a:b], cash_m)["CAGR %"],
                                    "Sharpe": m.stats(bench.loc[a:b], cash_m)["Sharpe"],
                                    "Max DD %": m.stats(bench.loc[a:b], cash_m)["Max DD %"]}
        return pd.DataFrame(rows).T.round(2)

    print("\n=== Each filter alone, 2012-2019 (in-sample: used to choose) ===")
    for k, v in t.FILTERS.items():
        print(f"  {k:14s} {v}")
    ins = table("2012-01-01", SPLIT, list(runs))
    print(ins.to_string())

    base_sharpe = ins.loc["base", "Sharpe"]
    chosen = tuple(k for k in t.FILTERS if ins.loc[k, "Sharpe"] > base_sharpe + 0.05)
    print(f"\nFilters that improved Sharpe by > 0.05 in 2012-2019: {chosen or 'none'}")
    if len(chosen) > 1:
        print("running combined", chosen, flush=True)
        runs[chosen] = run(p, ind, cash_r, me, chosen)

    print("\n=== Out-of-sample 2020-2026 (not used to choose anything) ===")
    print(table("2020-01-01", "2026-12-31", list(runs)).to_string())
    print("\n=== Full period 2012-2026 ===")
    keys = [(), chosen] if chosen else [()]
    print(table("2012-01-01", "2026-12-31", keys).to_string())
    return 0


if __name__ == "__main__":
    sys.exit(main())
