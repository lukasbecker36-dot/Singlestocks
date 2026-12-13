#!/usr/bin/env python3
"""Trend-following with trailing exits: catch strong runs, get out when they reverse.

Daily rules on each fund (signal on the close, trade on the NEXT day's close, since
InvestEngine deals in batches rather than instantly):

  Entry  - new 6-month closing high, AND above the 200-day average, AND 3-month return
           above ENTRY_R63. Strong, confirmed uptrends only.
  Exit   - one of three trailing rules (all compared):
             sma50       close below the 50-day average
             chandelier  close more than 3x the 20-day average daily move below the
                         highest close since entry (wider stop for volatile funds)
             trail10     close 10% below the highest close since entry
  Sizing - up to N_SLOTS positions at 1/N each, best 3-month return first, skipping
           funds that move like one already held (corr > MAX_CORR); empty slots in cash.

Also prints a trade log for gold, silver and Korea since 2025 so you can see where the
rules got in and out versus simply holding.

Usage: python trend.py
"""
from __future__ import annotations

import logging
import sys

import numpy as np
import pandas as pd

import momentum as m

N_SLOTS = 8
ENTRY_HIGH_DAYS = 126
ENTRY_R63 = 0.10
SMA_LONG, SMA_EXIT = 200, 50
ATR_DAYS, ATR_MULT = 20, 3.0
TRAIL_PCT = 0.10
MAX_CORR = 0.85
CORR_DAYS = 126
EXITS = ("sma50", "chandelier", "trail10")
CASE_STUDIES = {"SGLN": "Gold", "PHSP": "Silver", "FLRK": "Korea (Franklin)",
                "IKOR": "Korea (iShares)"}
CASE_START = "2025-01-01"

log = logging.getLogger("trend")


# Entry filters for cutting false starts. Thresholds are fixed in advance, not tuned.
ER_MIN = 0.30          # efficiency ratio: net 3-month move / total daily movement
RANK_MIN = 0.90        # 3-month return in the top 10% of all funds that day
MAX_STRETCH = 0.15     # skip if already > 15% above the 50-day average (blow-off risk)
CONFIRM_DAYS = 5       # breakout must still hold 5 days later
FILTERS = {
    "smooth": "trend is smooth: efficiency ratio > %.2f" % ER_MIN,
    "relative": "3-month return in the top %d%% of funds" % round((1 - RANK_MIN) * 100),
    "regime": "world market (VWRL) above its 200-day average",
    "aligned": "50-day avg above a rising 200-day avg",
    "confirm": "breakout still holding %d days later" % CONFIRM_DAYS,
    "not_stretched": "not > %d%% above the 50-day avg" % round(MAX_STRETCH * 100),
}


def indicators(p: pd.DataFrame) -> dict[str, pd.DataFrame]:
    sma_long = p.rolling(SMA_LONG, min_periods=SMA_LONG).mean()
    path = p.diff().abs().rolling(63).sum()
    return {
        "sma_long": sma_long,
        "sma_exit": p.rolling(SMA_EXIT, min_periods=SMA_EXIT).mean(),
        "high": p.rolling(ENTRY_HIGH_DAYS, min_periods=ENTRY_HIGH_DAYS).max(),
        "r63": p / p.shift(63) - 1,
        "atr": p.diff().abs().rolling(ATR_DAYS).mean(),
        "er": (p - p.shift(63)).abs() / path,
        "sma_long_rising": sma_long > sma_long.shift(20),
    }


def entry_signal(p: pd.DataFrame, ind: dict, filters: tuple[str, ...] = ()) -> pd.DataFrame:
    live = p.notna() & (p.diff() != 0).rolling(63).mean().gt(1 - m.STALE_FRAC)
    base = (p >= ind["high"]) & (p > ind["sma_long"]) & (ind["r63"] > ENTRY_R63) & live
    sig = base
    if "smooth" in filters:
        sig &= ind["er"] > ER_MIN
    if "relative" in filters:
        sig &= ind["r63"].rank(axis=1, pct=True) >= RANK_MIN
    if "regime" in filters:
        w = p[m.BENCHMARK]
        sig &= (w > w.rolling(SMA_LONG).mean()).to_numpy()[:, None]
    if "aligned" in filters:
        sig &= (ind["sma_exit"] > ind["sma_long"]) & ind["sma_long_rising"]
    if "not_stretched" in filters:
        sig &= p < ind["sma_exit"] * (1 + MAX_STRETCH)
    if "confirm" in filters:
        # signalled CONFIRM_DAYS ago, and price hasn't fallen back since
        sig = sig.shift(CONFIRM_DAYS, fill_value=False) & (p >= p.shift(CONFIRM_DAYS)) & live
    return sig


def should_exit(rule: str, price: float, peak: float, sma: float, atr: float) -> bool:
    if rule == "sma50":
        return price < sma
    if rule == "chandelier":
        return price < peak - ATR_MULT * atr
    return price < peak * (1 - TRAIL_PCT)


# --------------------------------------------------------------------------- #
# Single fund: trade log
# --------------------------------------------------------------------------- #
def trade_log(p: pd.Series, ind: dict, sig: pd.Series, rule: str, start: str) -> pd.DataFrame:
    t = p.name
    trades, pos, pending = [], None, None
    dates = p.loc[start:].dropna().index
    for d in dates:
        price = p[d]
        if pending == "buy":
            pos = {"entry": d, "px": price, "peak": price}
        elif pending == "sell":
            trades.append({"entry": pos["entry"].date(), "exit": d.date(),
                           "return %": (price / pos["px"] - 1) * 100})
            pos = None
        pending = None
        if pos is None:
            if sig[d]:
                pending = "buy"
        else:
            pos["peak"] = max(pos["peak"], price)
            if should_exit(rule, price, pos["peak"], ind["sma_exit"].at[d, t], ind["atr"].at[d, t]):
                pending = "sell"
    if pos is not None:
        trades.append({"entry": pos["entry"].date(), "exit": "open",
                       "return %": (p[dates[-1]] / pos["px"] - 1) * 100})
    return pd.DataFrame(trades)


# --------------------------------------------------------------------------- #
# Portfolio backtest
# --------------------------------------------------------------------------- #
def backtest(p: pd.DataFrame, ind: dict, sig: pd.DataFrame, cash_r: pd.Series,
             rule: str) -> tuple[pd.Series, pd.DataFrame]:
    rets = p.pct_change(fill_method=None).fillna(0)
    excluded = set(m.CASH_TICKERS)
    held: dict[str, dict] = {}
    pending_buy: list[str] = []
    pending_sell: list[str] = []
    daily, trades = {}, []
    w = 1 / N_SLOTS
    sma, atr, r63 = ind["sma_exit"], ind["atr"], ind["r63"]
    for i, d in enumerate(p.index[SMA_LONG:], start=SMA_LONG):
        # 1. earn today's return on what was held coming into today
        port = sum(rets.at[d, t] for t in held) * w + (1 - len(held) * w) * cash_r.iloc[i]
        # 2. execute yesterday's decisions at today's close
        for t in pending_sell:
            pos = held.pop(t)
            trades.append({"ticker": t, "entry": pos["entry"], "exit": d,
                           "ret": p.at[d, t] / pos["px"] - 1})
        for t in pending_buy:
            held[t] = {"entry": d, "px": p.at[d, t], "peak": p.at[d, t]}
        port -= (len(pending_sell) + len(pending_buy)) * w * m.COST_PER_SIDE
        daily[d] = port
        # 3. decide on today's close
        pending_sell = []
        for t, pos in held.items():
            px = p.at[d, t]
            pos["peak"] = max(pos["peak"], px)
            if should_exit(rule, px, pos["peak"], sma.at[d, t], atr.at[d, t]):
                pending_sell.append(t)
        free = N_SLOTS - len(held) + len(pending_sell)
        pending_buy = []
        if free:
            row = sig.loc[d]
            cands = r63.loc[d, row[row].index].drop(list(held) + list(excluded),
                                                    errors="ignore").sort_values(ascending=False)
            keep = [t for t in held if t not in pending_sell]
            window = rets.iloc[max(0, i - CORR_DAYS):i + 1]
            for t in cands.index:
                if len(pending_buy) == free:
                    break
                if any(window[t].corr(window[h]) > MAX_CORR for h in keep + pending_buy):
                    continue
                pending_buy.append(t)
    return pd.Series(daily), pd.DataFrame(trades)


def trade_stats(tr: pd.DataFrame, years: float) -> dict:
    wins = tr[tr.ret > 0]
    losses = tr[tr.ret <= 0]
    return {
        "Trades/yr": len(tr) / years,
        "Win %": len(wins) / len(tr) * 100 if len(tr) else np.nan,
        "Avg win %": wins.ret.mean() * 100,
        "Avg loss %": losses.ret.mean() * 100,
        "Avg days held": (tr.exit - tr.entry).dt.days.mean(),
    }


# --------------------------------------------------------------------------- #
def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    pd.set_option("display.width", 200)
    universe = pd.read_csv(m.HERE / "universe.csv")
    names = universe.set_index("ticker")["name"]
    raw = m.load_history(universe["ticker"].tolist(), refresh=False)
    close, _ = m.clean_prices(raw)
    p = close.ffill().where(close.ffill().notna())
    p = p.loc[:, p.notna().sum() > SMA_LONG]
    ind = indicators(p)
    sig = entry_signal(p, ind)
    cash_r = m.cash_series(close).reindex(p.index).fillna(0)

    # ---- Case studies ----
    print(f"\n=== Gold, silver and Korea since {CASE_START}: rule trades vs buy & hold ===")
    for t, label in CASE_STUDIES.items():
        if t not in p:
            continue
        s = p[t].loc[CASE_START:].dropna()
        bh = (s.iloc[-1] / s.iloc[0] - 1) * 100
        peak_to_now = (s.iloc[-1] / s.max() - 1) * 100
        print(f"\n{label} ({t}): buy & hold {bh:+.1f}%, peak {s.idxmax().date()}, "
              f"now {peak_to_now:+.1f}% from peak")
        for rule in EXITS:
            tl = trade_log(p[t], ind, sig[t], rule, CASE_START)
            total = ((1 + tl["return %"] / 100).prod() - 1) * 100 if len(tl) else 0.0
            legs = "; ".join(f"{r.entry}->{r.exit} {r['return %']:+.1f}%" for _, r in tl.iterrows())
            print(f"  {rule:10s} total {total:+6.1f}%  | {legs or 'no trades'}")

    # ---- Portfolio backtests ----
    me = m.month_ends(p.index)
    cash_m = m.monthly_from_prices((1 + cash_r).cumprod(), me)
    bench = m.monthly_from_prices(p[m.BENCHMARK], me)
    runs, tstats, logs = {}, {}, {}
    for rule in EXITS:
        log.info("Backtesting exit rule: %s", rule)
        d, tr = backtest(p, ind, sig, cash_r, rule)
        mon = (1 + d).groupby(d.index.to_period("M")).prod() - 1
        mon.index = me[me >= d.index[0]][:len(mon)]
        runs[f"Trend, exit={rule}"] = mon
        tstats[f"Trend, exit={rule}"] = trade_stats(tr, len(d) / 252)
        logs[rule] = tr
    runs[f"Momentum top {m.TOP_N} monthly"] = m.backtest(close, m.TOP_N)
    runs[f"Benchmark: {m.BENCHMARK}"] = bench
    common = bench.index
    for r in runs.values():
        common = common.intersection(r.dropna().index)
    table = pd.DataFrame({k: m.stats(v.reindex(common), cash_m) for k, v in runs.items()}).T
    print(f"\n=== Portfolio backtest {common[0]:%b %Y} - {common[-1]:%b %Y}, up to {N_SLOTS} "
          f"positions, next-day execution, {m.COST_PER_SIDE:.1%} per trade side ===")
    print(table.round(2).to_string())
    print("\nTrade statistics:")
    print(pd.DataFrame(tstats).T.round(1).to_string())

    yearly = pd.DataFrame({k: (1 + v.reindex(common)).groupby(common.year).prod() - 1
                           for k, v in runs.items()}) * 100
    print("\nCalendar-year returns %:")
    print(yearly.round(1).to_string())

    best = max(EXITS, key=lambda r: table.loc[f"Trend, exit={r}", "Sharpe"])
    tr = logs[best]
    recent = tr[tr.exit >= "2025-01-01"].sort_values("ret")
    recent = recent.assign(name=names.reindex(recent.ticker).str.slice(0, 38).values,
                           ret=(recent.ret * 100).round(1),
                           entry=recent.entry.dt.date, exit=recent.exit.dt.date)
    print(f"\nBest/worst closed trades since 2025 ({best} exit):")
    print(pd.concat([recent.tail(6), recent.head(6)])[["ticker", "name", "entry", "exit", "ret"]]
          .to_string(index=False))
    tr.to_csv(m.HERE / f"trend_trades_{best}.csv", index=False)

    print("\nCaveats: today's fund list only (survivorship bias); Yahoo data is cleaned but "
          "not perfect; rules were chosen before testing, not tuned. Past performance does "
          "not predict future returns. Not financial advice.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
