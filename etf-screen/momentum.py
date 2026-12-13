#!/usr/bin/env python3
"""Monthly momentum rotation across the InvestEngine ETF universe, plus a backtest.

Rules (evaluated on each month-end close, held for the following month):
  1. Eligible: >= 13 months of clean history, price actually trading (not a stale quote).
  2. Score: average of the 3-, 6- and 12-month total returns.
  3. Trend filter: hold only if price > 10-month average AND 12-month return > cash.
  4. Diversify: walk down the ranking, skip any fund whose daily returns over the
     past year correlate > MAX_CORR with a fund already picked (so 5 cybersecurity
     ETFs count as one idea).
  5. Hold the top N equal-weighted; any slot that fails the trend filter goes to cash.

Uses Yahoo adjusted closes (dividends reinvested) so accumulating and distributing
funds compare fairly. Prices are LSE (.L) lines as listed on InvestEngine.

Usage:
  python momentum.py                # current picks + backtest (downloads history)
  python momentum.py --refresh      # force re-download of the price history cache
  python momentum.py --top 5        # change portfolio size
"""
from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

HERE = Path(__file__).resolve().parent
CACHE = HERE / "data" / "history_adj.csv.gz"
YAHOO_SUFFIX = ".L"
BATCH_SIZE = 100
HISTORY_START = "2010-01-01"

TOP_N = 8
LOOKBACKS_M = (3, 6, 12)
SMA_MONTHS = 10
MAX_CORR = 0.85
CORR_DAYS = 252
MIN_HISTORY_M = 13
STALE_FRAC = 0.30          # > 30% unchanged days in the last 3 months = not really trading
MAX_DAILY_MOVE = 0.25      # one-way |daily return| above this is a Yahoo data error
SPIKE_MOVE = 0.08          # a move this big that reverses within SPIKE_DAYS is an error
SPIKE_DAYS = 3
PEER_CORR = 0.90           # funds this correlated track the same thing
PEER_GAP = 0.08            # daily return this far from peers = data error
COST_PER_SIDE = 0.002      # 0.2% spread/slippage per buy or sell
CASH_TICKERS = ("CSH2", "ERNS")  # GBP overnight fund, then GBP ultrashort before it existed
BENCHMARK = "VWRL"

log = logging.getLogger("momentum")


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
def download_history(tickers: list[str]) -> pd.DataFrame:
    frames = []
    ysyms = [t + YAHOO_SUFFIX for t in tickers]
    for i in range(0, len(ysyms), BATCH_SIZE):
        batch = ysyms[i:i + BATCH_SIZE]
        log.info("Downloading history %d-%d of %d", i + 1, i + len(batch), len(ysyms))
        data = yf.download(batch, start=HISTORY_START, interval="1d", auto_adjust=True,
                           threads=True, progress=False)
        if data.empty:
            continue
        c = data["Close"]
        if isinstance(c, pd.Series):
            c = c.to_frame(batch[0])
        frames.append(c)
    close = pd.concat(frames, axis=1).sort_index()
    close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
    close.columns = [c[: -len(YAHOO_SUFFIX)] for c in close.columns]
    return close.dropna(how="all", axis=1)


def load_history(tickers: list[str], refresh: bool) -> pd.DataFrame:
    if CACHE.exists() and not refresh:
        close = pd.read_csv(CACHE, index_col=0, parse_dates=True)
        if close.index[-1] >= pd.Timestamp.today().normalize() - pd.tseries.offsets.BDay(3):
            log.info("Using cached history (%s)", CACHE.name)
            return close
    close = download_history(tickers)
    CACHE.parent.mkdir(exist_ok=True)
    close.to_csv(CACHE, compression="gzip")
    return close


def clean_prices(close: pd.DataFrame) -> tuple[pd.DataFrame, pd.Series]:
    """Rebuild each fund as a return index with impossible daily moves zeroed.

    Yahoo's LSE histories sometimes switch between pence, pounds and dollars mid-series,
    which shows up as a one-day jump (0.01x, 0.6x, 1.3x, 100x...). Rules:
      - spike: a move > SPIKE_MOVE that the price undoes within SPIKE_DAYS days
        (back within 3% of where it started) is an error, whatever its size;
      - level shift: a one-way move > MAX_DAILY_MOVE is an error. Real ETF crashes
        (e.g. silver, Feb 2026: -13% to -21% a day) stay below this;
      - peer check: a fund whose day's return differs by > PEER_GAP from every one of
        the funds tracking the same thing (corr > PEER_CORR) is an error. This catches
        smaller unit switches, e.g. one Korea fund +13.6% while the others were flat.
        Conversely, a move matched by any peer is real and overrides the first two
        rules (silver really did whipsaw 10-20% a day in early 2026).
    Returns the cleaned index and the count of repaired days per fund.
    """
    r = close.pct_change(fill_method=None)
    p = close.ffill()

    # Peers: funds tracking the same thing. Returns are clipped for the correlation so
    # the bad days themselves can't hide a peer.
    recent = r.iloc[-750:]
    live = recent.columns[recent.notna().sum() > 250]
    corr = pd.DataFrame(np.corrcoef(recent[live].fillna(0).clip(-0.04, 0.04).T.values),
                        index=live, columns=live)
    confirmed = pd.DataFrame(False, index=r.index, columns=r.columns)  # a peer did the same
    peer_bad = confirmed.copy()
    for f in live:
        peers = corr[f].drop(f)
        peers = peers[peers > PEER_CORR].nlargest(5).index
        if len(peers) == 0:
            continue
        # Close to ANY peer = a real move (one look-alike is enough to confirm);
        # far from EVERY peer = error (needs two peers trading that day to call it)
        nearest = r[peers].sub(r[f], axis=0).abs().min(axis=1)
        confirmed[f] = nearest <= PEER_GAP
        enough = r[peers].notna().sum(axis=1) >= 2
        peer_bad[f] = (nearest > PEER_GAP) & enough

    bad = r.abs() > MAX_DAILY_MOVE
    for k in range(1, SPIKE_DAYS + 1):
        undone = (r.abs() > SPIKE_MOVE) & ((p.shift(-k) / p.shift(1) - 1).abs() < 0.03)
        for j in range(k + 1):
            bad |= undone.shift(j, fill_value=False)
    bad = (bad & ~confirmed) | peer_bad
    r = r.mask(bad, 0.0)
    idx = (1 + r.fillna(0)).cumprod().where(close.notna())
    return idx, bad.sum()


def cash_series(close: pd.DataFrame) -> pd.Series:
    """Daily cash returns: first available of CASH_TICKERS, 0 before any exist."""
    rets = pd.Series(0.0, index=close.index)
    for t in reversed(CASH_TICKERS):
        if t in close:
            r = close[t].pct_change()
            rets = r.where(r.notna(), rets)
    return rets


# --------------------------------------------------------------------------- #
# Signal
# --------------------------------------------------------------------------- #
def month_ends(index: pd.DatetimeIndex) -> pd.DatetimeIndex:
    s = index.to_series()
    return pd.DatetimeIndex(s.groupby(s.dt.to_period("M")).max().values)


def select(close: pd.DataFrame, daily_ret: pd.DataFrame, cash_idx: pd.Series,
           asof: pd.Timestamp, top_n: int, use_trend: bool = True) -> pd.DataFrame:
    """Rank funds at `asof` (using only data up to it) and pick the portfolio."""
    hist = close.loc[:asof]
    me = month_ends(hist.index)
    if len(me) < MIN_HISTORY_M + 1:
        return pd.DataFrame()
    m = hist.ffill().reindex(me)                       # month-end prices
    last = m.iloc[-1]

    # Eligibility: enough history and genuinely trading
    enough = m.iloc[-(MIN_HISTORY_M + 1)].notna() & last.notna()
    recent = hist.iloc[-63:]
    unchanged = (recent.diff() == 0).sum() / recent.notna().sum().clip(lower=1)
    fresh = hist.iloc[-5:].notna().any()               # traded in the last week
    eligible = enough & (unchanged < STALE_FRAC) & fresh
    eligible = eligible[eligible].index.difference(list(CASH_TICKERS))

    rets = {f"r{k}m": last / m.iloc[-1 - k] - 1 for k in LOOKBACKS_M}
    df = pd.DataFrame(rets).loc[eligible]
    df["score"] = df[[f"r{k}m" for k in LOOKBACKS_M]].mean(axis=1)
    df["sma10"] = m.iloc[-SMA_MONTHS:].mean().reindex(df.index)
    df["above_sma"] = last.reindex(df.index) > df["sma10"]
    c = cash_idx.loc[:asof]
    cash_12m = c.iloc[-1] / c.reindex(me).iloc[-13] - 1
    df["beats_cash"] = df["r12m"] > cash_12m
    df["trend_ok"] = (df["above_sma"] & df["beats_cash"]) if use_trend else True
    df = df.dropna(subset=["score"]).sort_values("score", ascending=False)

    # Greedy diversified pick
    window = daily_ret.loc[:asof].iloc[-CORR_DAYS:]
    picks: list[str] = []
    skipped_for: dict[str, str] = {}
    for t in df.index:
        if len(picks) == top_n:
            break
        dup = next((p for p in picks
                    if window[t].corr(window[p], min_periods=120) > MAX_CORR), None)
        if dup:
            skipped_for[t] = dup
            continue
        picks.append(t)
    out = df.loc[picks].copy()
    out["hold"] = np.where(out["trend_ok"], "HOLD", "CASH (fails trend)")
    out.attrs["skipped"] = skipped_for
    out.attrs["cash_12m"] = cash_12m
    return out


# --------------------------------------------------------------------------- #
# Backtest
# --------------------------------------------------------------------------- #
def backtest(close: pd.DataFrame, top_n: int, use_trend: bool = True) -> pd.Series:
    """Monthly-rebalanced strategy returns (net of costs), indexed by month-end."""
    daily_ret = close.pct_change(fill_method=None)
    cash_r = cash_series(close)
    cash_idx = (1 + cash_r).cumprod()
    me = month_ends(close.index)
    out, prev_w = {}, pd.Series(dtype=float)
    for t0, t1 in zip(me[:-1], me[1:]):
        sel = select(close, daily_ret, cash_idx, t0, top_n, use_trend)
        if sel.empty:
            continue
        w = pd.Series(1 / top_n, index=sel.index[sel["trend_ok"]])
        w_cash = 1 - w.sum()
        p = close.loc[t0:t1].ffill()
        fund_r = (p.iloc[-1] / p.iloc[0] - 1).reindex(w.index).fillna(0)
        cash_m = (1 + cash_r.loc[t0:t1].iloc[1:]).prod() - 1
        turnover = w.subtract(prev_w, fill_value=0).abs().sum()
        out[t1] = (w * fund_r).sum() + w_cash * cash_m - turnover * COST_PER_SIDE
        prev_w = w
    return pd.Series(out)


def monthly_from_prices(s: pd.Series, me: pd.DatetimeIndex) -> pd.Series:
    return s.ffill().reindex(me).pct_change().dropna()


def stats(r: pd.Series, cash: pd.Series) -> dict:
    eq = (1 + r).cumprod()
    yrs = len(r) / 12
    ex = r - cash.reindex(r.index).fillna(0)
    return {
        "CAGR %": (eq.iloc[-1] ** (1 / yrs) - 1) * 100,
        "Vol %": r.std() * np.sqrt(12) * 100,
        "Sharpe": ex.mean() / r.std() * np.sqrt(12) if r.std() else np.nan,
        "Max DD %": (eq / eq.cummax() - 1).min() * 100,
        "Worst month %": r.min() * 100,
        "Months": len(r),
    }


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--refresh", action="store_true", help="re-download price history")
    ap.add_argument("--top", type=int, default=TOP_N, help="number of holdings")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    pd.set_option("display.width", 200)

    universe = pd.read_csv(HERE / "universe.csv")
    names = universe.set_index("ticker")["name"]
    raw = load_history(universe["ticker"].tolist(), args.refresh)
    close, repaired = clean_prices(raw)
    log.info("%d funds with history; repaired %d unit/currency jumps in %d funds",
             raw.shape[1], int(repaired.sum()), int((repaired > 0).sum()))

    daily_ret = close.pct_change(fill_method=None)
    cash_r = cash_series(close)
    cash_idx = (1 + cash_r).cumprod()

    # ---- Current picks (as of the latest close) ----
    asof = close.index[-1]
    sel = select(close, daily_ret, cash_idx, asof, args.top)
    show = sel.assign(name=names.reindex(sel.index).str.slice(0, 42))
    for c in ("r3m", "r6m", "r12m", "score"):
        show[c] = (show[c] * 100).round(1)
    print(f"\n=== Momentum portfolio as of {asof.date()} (top {args.top}, equal weight) ===")
    print(f"Cash 12m return: {sel.attrs['cash_12m']:.2%}. Scores are % (avg of 3/6/12m).")
    print(show[["name", "r3m", "r6m", "r12m", "score", "above_sma", "beats_cash", "hold"]]
          .to_string())
    if sel.attrs["skipped"]:
        print("\nSkipped as near-duplicates (corr > %.2f):" % MAX_CORR)
        for t, p in list(sel.attrs["skipped"].items())[:15]:
            print(f"  {t:5s} {names.get(t, '')[:40]:40s} ~ {p}")

    # ---- Backtest ----
    me = month_ends(close.index)
    cash_m = monthly_from_prices(cash_idx, me)
    runs = {
        f"Momentum top {args.top} + trend filter": backtest(close, args.top, True),
        f"Momentum top {args.top}, no trend filter": backtest(close, args.top, False),
    }
    start = min(r.index[0] for r in runs.values())
    bench = monthly_from_prices(close[BENCHMARK], me).loc[start:]
    runs[f"Benchmark: {BENCHMARK} (FTSE All-World)"] = bench
    runs["Cash (CSH2/ERNS)"] = cash_m.loc[start:]
    common = bench.index
    table = pd.DataFrame({k: stats(v.reindex(common).dropna(), cash_m) for k, v in runs.items()}).T
    print(f"\n=== Backtest {common[0]:%b %Y} - {common[-1]:%b %Y}, monthly rebalance, "
          f"{COST_PER_SIDE:.1%} cost per trade side ===")
    print(table.round(2).to_string())

    yearly = pd.DataFrame({k: (1 + v.reindex(common)).groupby(common.year).prod() - 1
                           for k, v in runs.items()}) * 100
    print("\nCalendar-year returns %:")
    print(yearly.round(1).to_string())

    eq = pd.DataFrame({k: (1 + v.reindex(common).fillna(0)).cumprod() for k, v in runs.items()})
    eq.to_csv(HERE / "momentum_equity.csv")
    sel.drop(columns=["sma10"]).assign(name=names.reindex(sel.index)).to_csv(
        HERE / "momentum_picks.csv")

    print("\nCaveats: the universe is today's InvestEngine list, so funds that closed are "
          "missing (survivorship bias) and early years have far fewer funds to choose from. "
          "Yahoo adjusted closes approximate total return. Past performance does not "
          "predict future returns. Not financial advice.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
