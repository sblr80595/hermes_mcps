"""Backtest Liquide equity recommendations against daily NSE prices.

For each recommendation (data/liquide_trades_history.csv) simulate:
  entry  : buy at the middle of the entry range on the first of ENTRY_WINDOW trading
           days whose bar overlaps the range. Recommendations are posted mid-session,
           so the day's open is not tradable for a subscriber; a day entirely below
           the range is treated as "outside the recommended range" (no fill).
  exit   : first of stop loss / target / time stop from the day after the fill.
           On the fill day only a close below the stop counts (intraday order unknown).
           Same-day SL+target -> SL (pessimistic). Gaps beyond a level exit at the open.
  costs  : ROUND_TRIP_COST_PCT per trade (Zerodha delivery STT + charges, approx).
  sizing : fixed RISK_PER_TRADE rupees: qty = risk / (fill - stop_loss).

Usage: python tools/liquide_backtest.py data/liquide_trades_history.csv EQUITY_L.csv [--start-next-day]
Prices: Yahoo Finance daily bars (symbol.NS), split-adjusted.
"""

from __future__ import annotations

import csv
import difflib
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta

import pandas as pd
import yfinance as yf

ENTRY_WINDOW = {"Flash (0-10d)": 3, "Short term": 5, "Medium term": 5}
HOLD_DAYS = {"Flash (0-10d)": 10, "Short term": 63, "Medium term": 252}
ROUND_TRIP_COST_PCT = 0.25
RISK_PER_TRADE = 1000.0

# Names the generic matcher cannot resolve (renames, demergers).
SYMBOL_OVERRIDES: dict[str, str] = {}


def norm(name: str) -> str:
    name = name.lower().replace("&", " and ")
    name = re.sub(r"\b(ltd|limited|the)\b\.?", " ", name)
    name = re.sub(r"[^a-z0-9 ]", " ", name)
    return re.sub(r"\s+", " ", name).strip()


def load_symbols(path: str) -> tuple[set[str], dict[str, str]]:
    symbols, by_name = set(), {}
    with open(path, newline="") as handle:
        for row in csv.DictReader(handle):
            symbol = row["SYMBOL"].strip()
            symbols.add(symbol)
            by_name[norm(row["NAME OF COMPANY"])] = symbol
    return symbols, by_name


def resolve(stock: str, symbols: set[str], by_name: dict[str, str]) -> tuple[str | None, str]:
    if stock in symbols:
        return stock, "ticker"
    key = norm(stock)
    if key in SYMBOL_OVERRIDES:
        return SYMBOL_OVERRIDES[key], "override"
    if key in by_name:
        return by_name[key], "name"
    close = difflib.get_close_matches(key, list(by_name), n=1, cutoff=0.88)
    if close:
        return by_name[close[0]], f"fuzzy:{close[0]}"
    if stock.isupper() and " " not in stock:
        return stock, "ticker-unlisted"  # possibly renamed/delisted; Yahoo may still have history
    return None, "unresolved"


@dataclass
class Result:
    date: str
    stock: str
    symbol: str | None
    type: str
    entry_low: float
    entry_high: float
    target: float
    stop: float | None
    status: str = "no_data"  # no_data | price_mismatch | not_filled | target | stop | time | open
    fill_date: str = ""
    fill: float = math.nan
    exit_date: str = ""
    exit: float = math.nan
    days_held: int = 0
    ret_pct: float = math.nan
    r_multiple: float = math.nan
    pnl: float = math.nan
    notes: list[str] = field(default_factory=list)


def fetch(symbol: str, start: date, end: date) -> pd.DataFrame:
    data = yf.download(f"{symbol}.NS", start=start.isoformat(), end=end.isoformat(),
                       interval="1d", auto_adjust=False, progress=False, threads=False)
    if data is None or data.empty:
        return pd.DataFrame()
    if isinstance(data.columns, pd.MultiIndex):
        data.columns = data.columns.get_level_values(0)
    return data[["Open", "High", "Low", "Close"]].dropna()


def simulate(row: dict, symbol: str | None, bars: pd.DataFrame, start_next_day: bool) -> Result:
    kind = row["type"]
    stop = float(row["stop_loss"]) if row["stop_loss"] else None
    result = Result(row["date"], row["stock"], symbol, kind, float(row["entry_low"]),
                    float(row["entry_high"]), float(row["target"]), stop)
    if bars.empty:
        return result
    rec_day = pd.Timestamp(row["date"])
    days = bars[bars.index > rec_day] if start_next_day else bars[bars.index >= rec_day]
    if days.empty:
        return result
    # Guard against symbol mix-ups or unadjusted corporate actions.
    first_close = float(days.iloc[0]["Close"])
    if abs(first_close / result.entry_high - 1) > 0.15:
        result.status = "price_mismatch"
        result.notes.append(f"close {first_close:.2f} vs entry {result.entry_high}")
        return result

    window = days.iloc[: ENTRY_WINDOW[kind]]
    fill_idx = None
    entry_mid = (result.entry_low + result.entry_high) / 2
    for i, (ts, bar) in enumerate(window.iterrows()):
        if bar["Low"] <= result.entry_high and bar["High"] >= result.entry_low:
            fill_idx = i
            result.fill = entry_mid
            result.fill_date = ts.date().isoformat()
            break
    if fill_idx is None:
        result.status = "not_filled"
        return result
    if stop is not None and result.fill <= stop:
        result.notes.append("gapped below stop at fill")

    held = days.iloc[fill_idx:]
    hold_limit = HOLD_DAYS[kind]
    exit_price, exit_ts, status = None, None, None
    for n, (ts, bar) in enumerate(held.iterrows()):
        o, h, l = float(bar["Open"]), float(bar["High"]), float(bar["Low"])
        if n == 0:
            # Fill day: intraday order unknown, so only a close below the stop counts.
            if stop is not None and float(bar["Close"]) <= stop:
                exit_price, exit_ts, status = float(bar["Close"]), ts, "stop"
                break
            continue
        if stop is not None and l <= stop and h >= result.target:
            result.notes.append("same-day stop+target (counted as stop)")
        if stop is not None and o <= stop:
            exit_price, exit_ts, status = o, ts, "stop"
            break
        if o >= result.target:
            exit_price, exit_ts, status = o, ts, "target"
            break
        if stop is not None and l <= stop:
            exit_price, exit_ts, status = stop, ts, "stop"
            break
        if h >= result.target:
            exit_price, exit_ts, status = result.target, ts, "target"
            break
        if n >= hold_limit:
            exit_price, exit_ts, status = float(bar["Close"]), ts, "time"
            break
    if status is None:
        last_ts = held.index[-1]
        exit_price, exit_ts = float(held.iloc[-1]["Close"]), last_ts
        status = "open" if len(held) <= hold_limit else "time"

    result.status = status
    result.exit = exit_price
    result.exit_date = exit_ts.date().isoformat()
    result.days_held = int(held.index.get_loc(exit_ts))
    gross = (exit_price / result.fill - 1) * 100
    result.ret_pct = gross - ROUND_TRIP_COST_PCT
    if stop is not None and result.fill > stop:
        risk_per_share = result.fill - stop
        qty = math.floor(RISK_PER_TRADE / risk_per_share)
        result.r_multiple = (exit_price - result.fill - result.fill * ROUND_TRIP_COST_PCT / 100) / risk_per_share
        result.pnl = qty * (exit_price - result.fill) - qty * result.fill * ROUND_TRIP_COST_PCT / 100
    return result


def summarize(results: list[Result], label: str) -> None:
    traded = [r for r in results if r.status in ("target", "stop", "time", "open")]
    print(f"\n=== {label}: {len(results)} recs, {len(traded)} filled")
    counts = pd.Series([r.status for r in results]).value_counts()
    print("  outcomes:", ", ".join(f"{k}={v}" for k, v in counts.items()))
    if not traded:
        return
    rets = pd.Series([r.ret_pct for r in traded])
    wins = sum(1 for r in traded if r.ret_pct > 0)
    rs = pd.Series([r.r_multiple for r in traded if not math.isnan(r.r_multiple)])
    pnl = sum(r.pnl for r in traded if not math.isnan(r.pnl))
    print(f"  win rate (net > 0): {wins}/{len(traded)} = {wins / len(traded):.0%}")
    print(f"  avg net return/trade: {rets.mean():+.2f}%   median {rets.median():+.2f}%   "
          f"best {rets.max():+.2f}%  worst {rets.min():+.2f}%")
    if not rs.empty:
        print(f"  avg R per trade: {rs.mean():+.2f}R   total P&L at Rs{RISK_PER_TRADE:,.0f} risk/trade: Rs{pnl:+,.0f}")
    ambiguous = sum(1 for r in traded if any("same-day" in n for n in r.notes))
    if ambiguous:
        print(f"  ambiguous same-day stop+target days (counted as stop): {ambiguous}")
    held = pd.Series([r.days_held for r in traded])
    print(f"  avg trading days held: {held.mean():.1f}")


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    start_next_day = "--start-next-day" in sys.argv
    history_path, equity_path = args[0], args[1]
    out_path = args[2] if len(args) > 2 else "liquide_backtest_results.csv"
    symbols, by_name = load_symbols(equity_path)
    rows = list(csv.DictReader(open(history_path, newline="")))

    resolved = {row["stock"]: resolve(row["stock"], symbols, by_name) for row in rows}
    for stock, (symbol, how) in sorted(resolved.items()):
        if how not in ("ticker", "name"):
            print(f"  symbol {how:<14} {stock!r} -> {symbol}")

    cache: dict[str, pd.DataFrame] = {}
    results: list[Result] = []
    for row in rows:
        symbol, _ = resolved[row["stock"]]
        bars = pd.DataFrame()
        if symbol:
            if symbol not in cache:
                cache[symbol] = fetch(symbol, date(2025, 11, 1), date.today() + timedelta(days=1))
            bars = cache[symbol]
        results.append(simulate(row, symbol, bars, start_next_day))

    for r in results:
        if r.status in ("no_data", "price_mismatch"):
            print(f"  skipped {r.status:<14} {r.date} {r.stock} ({r.symbol}) {' '.join(r.notes)}")

    summarize(results, "ALL")
    for kind in ENTRY_WINDOW:
        summarize([r for r in results if r.type == kind], kind)

    pd.DataFrame([{k: v for k, v in r.__dict__.items() if k != "notes"} | {"notes": "; ".join(r.notes)}
                  for r in results]).to_csv(out_path, index=False)
    print(f"\nper-trade results: {out_path}")


if __name__ == "__main__":
    main()
