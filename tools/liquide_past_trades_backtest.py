"""Score the exported Liquide trade history (data/liquide_past_trades.csv, Feb-Nov 2026).

Each row has the app's own result (return_pct) for a closed trade. Two views:

  A) AS PUBLISHED  the app's returns as they are; open trades marked at the app's
                   current return. Short/Medium trades have no stop, so losers stay
                   open instead of closing as stop-loss trades.
  B) WITH A STOP   every trade gets a stop loss: the app's own where it shows one,
                   otherwise the historical median (Flash 2.99%, Short 5.83%,
                   Medium 12.78% below entry). Daily prices decide whether the stop
                   was touched between entry and the app's exit (or today, if open):
                     * a trade whose stop was touched exits at the stop (or the open,
                       if it gapped below);
                     * a trade that reached its app exit first keeps the app's result;
                     * on the entry day only a close below the stop counts, and on
                       the app's exit day only a gap-open below it (intraday order
                       within a day is unknown, so the app's exit wins).
Costs: 0.25% per round trip. Risk: Rs 1,000 per trade, so R = net return / stop %.

Usage: python tools/liquide_past_trades_backtest.py data/liquide_past_trades.csv EQUITY_L.csv [out.csv]
"""

from __future__ import annotations

import logging
import math
import sys
import time
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from liquide_backtest import fetch, load_symbols, norm, resolve  # noqa: E402

COST = 0.25
RISK = 1000.0
HIST_STOP = {"Flash": 2.99, "Short term": 5.83, "Medium term": 12.78}  # % below entry mid
CACHE = Path(__file__).resolve().parent.parent / "data" / "price_cache"


def bars_for(symbol: str) -> pd.DataFrame:
    CACHE.mkdir(parents=True, exist_ok=True)
    path = CACHE / f"{symbol.replace('&', '_')}.csv"
    if path.exists() and time.time() - path.stat().st_mtime < 12 * 3600:
        return pd.read_csv(path, index_col=0, parse_dates=True)
    bars = pd.DataFrame()
    for attempt in range(3):
        bars = fetch(symbol, date(2026, 2, 1), date.today() + timedelta(days=1))
        if not bars.empty:
            bars.to_csv(path)
            return bars
        time.sleep(4 * (attempt + 1))
    return bars


def stop_check(bars: pd.DataFrame, entry_day: pd.Timestamp, until: pd.Timestamp, stop: float, exit_known: bool):
    """First stop touch after entry: (date, price) or None."""
    days = bars[(bars.index >= entry_day) & (bars.index <= until)]
    for n, (ts, bar) in enumerate(days.iterrows()):
        o, l, c = float(bar["Open"]), float(bar["Low"]), float(bar["Close"])
        if n == 0:
            if c <= stop:
                return ts, c
            continue
        if exit_known and ts == until:
            if o <= stop:
                return ts, o
            return None
        if o <= stop:
            return ts, o
        if l <= stop:
            return ts, stop
    return None


def main() -> None:
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    path, equity = sys.argv[1], sys.argv[2]
    out = sys.argv[3] if len(sys.argv) > 3 else "liquide_past_trades_results.csv"
    syms, names = load_symbols(equity)
    d = pd.read_csv(path)
    d["mid"] = (d.entry_low + d.entry_high) / 2
    rows = []
    for _, r in d.iterrows():
        symbol, _ = resolve(r.stock, syms, names)
        hits = {s for n, s in names.items() if n.startswith(norm(r.stock) + " ")}
        symbol = symbol or (hits.pop() if len(hits) == 1 else None)
        app_stop_pct = (r.mid - r.stop_loss) / r.mid * 100 if pd.notna(r.stop_loss) and pd.notna(r.mid) else math.nan
        # An app stop above entry would be a data error; fall back to the historical stop.
        stop_pct = app_stop_pct if app_stop_pct > 0 else HIST_STOP[r.type]
        row = dict(date=r.date, stock=r.stock, symbol=symbol, type=r.type, status=r.status, exit_reason=r.exit_reason,
                   app_ret=r.return_pct, stop_pct=stop_pct, stop_source="app" if app_stop_pct > 0 else "historical")
        # A: as published.
        row["a_ret"] = r.return_pct - COST
        # B: with a stop.
        row["b_ret"], row["b_reason"] = row["a_ret"], r.exit_reason if r.status == "closed" else "open"
        if r.status == "closed" and r.exit_reason == "stop_loss":
            row["b_reason"] = "stop_loss"
        elif pd.notna(r.mid) and symbol:
            bars = bars_for(symbol)
            entry_day = pd.Timestamp(r.date)
            closed = r.status == "closed" and pd.notna(r.exit_date)
            until = pd.Timestamp(r.exit_date) if closed else (bars.index[-1] if not bars.empty else entry_day)
            stop_price = r.stop_loss if app_stop_pct > 0 else r.mid * (1 - stop_pct / 100)
            day = bars[bars.index >= entry_day]
            # Skip the price check when Yahoo's bar does not match the app's entry price (bonus/split
            # dates, listing days) or when the app closed the trade on the entry day itself.
            consistent = (not day.empty and day.index[0] - entry_day <= timedelta(days=4)
                          and float(day.iloc[0]["Low"]) <= r.mid * 1.03 and float(day.iloc[0]["High"]) >= r.mid * 0.97)
            if not consistent:
                row["price_check"] = "skipped (price mismatch)"
            elif closed and until <= day.index[0]:
                row["price_check"] = "skipped (closed on entry day)"
            hit = stop_check(bars, entry_day, until, stop_price, closed) if consistent and not (closed and until <= day.index[0]) else None
            if hit and (r.status == "open" or r.exit_reason in ("target", "cost_to_cost", "partial_then_exit")):
                row["b_ret"] = (hit[1] / r.mid - 1) * 100 - COST
                row["b_reason"] = "stop_loss (applied)"
                row["stop_date"] = hit[0].date().isoformat()
            elif r.status == "open" and not bars.empty:
                row["b_ret"] = (float(bars.iloc[-1]["Close"]) / r.mid - 1) * 100 - COST  # mark to market, no stop touched
                row["b_reason"] = "open (stop not touched)"
        row["a_r"], row["b_r"] = row["a_ret"] / stop_pct, row["b_ret"] / stop_pct
        row["a_pnl"], row["b_pnl"] = row["a_r"] * RISK, row["b_r"] * RISK
        rows.append(row)
    df = pd.DataFrame(rows)
    df.to_csv(out, index=False)

    def block(title: str, part: pd.DataFrame) -> None:
        if part.empty:
            return
        print(f"\n--- {title}: {len(part)} trades")
        for label, col in (("A as published", "a"), ("B with a stop ", "b")):
            r = part[f"{col}_r"]
            print(f"   {label}: win {(r > 0).mean():.0%}  avg {r.mean():+.2f}R  total Rs{part[f'{col}_pnl'].sum():+,.0f}"
                  f"  avg return {part[f'{col}_ret'].mean():+.2f}%")

    block("ALL", df)
    for k in HIST_STOP:
        block(k, df[df.type == k])
    closed, opened = df[df.status == "closed"], df[df.status == "open"]
    block("closed only", closed)
    block("open only", opened)
    print("\nprice checks skipped:", df.price_check.value_counts().to_dict() if "price_check" in df else {})
    print("\nB exits:", df.b_reason.value_counts().to_dict())
    df["month"] = pd.to_datetime(df.date).dt.to_period("M")
    m = df.groupby("month").agg(n=("b_r", "size"), flash=("type", lambda t: (t == "Flash").sum()),
                                A_R=("a_r", "mean"), B_R=("b_r", "mean"), B_pnl=("b_pnl", "sum"))
    print("\n", m.round(2).to_string())
    by = df.groupby("type").agg(n=("b_r", "size"), B_win=("b_r", lambda r: (r > 0).mean()), B_R=("b_r", "mean"), B_pnl=("b_pnl", "sum"))
    print("\n", by.round(2).to_string())
    for k in HIST_STOP:
        part = df[df.type == k]
        print(f"  {k}: exits {part.b_reason.value_counts().to_dict()}")
    eq = df.sort_values("date").b_pnl.cumsum()
    print(f"\nB equity (by entry date): final Rs{eq.iloc[-1]:+,.0f}, peak Rs{eq.max():+,.0f}, max drawdown Rs{(eq - eq.cummax()).min():,.0f}")
    print(f"per-trade results: {out}")


if __name__ == "__main__":
    main()
