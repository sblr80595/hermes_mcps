"""Backtest "do exactly what Liquide said" using the Liquide One Telegram channel.

Inputs: an export of channel posts (JSON list of {id, ts, text}), the NSE EQUITY_L.csv
symbol list, and daily prices from Yahoo Finance.

Trades with full details (stock, entry range, target, stop) are rebuilt from the
posts. Each trade is then walked day by day:
  * entry at the middle of the range on the first of ENTRY_WINDOW days whose bar
    overlaps the range (posts go out mid-session, so the open is not tradable);
  * channel instructions for that stock are applied on the day they were posted:
      TARGET HIT / Hit Its Target  -> exit at the posted price
      EXIT X at current price N    -> exit at N (or that day's close)
      exit at cost-to-cost         -> exit at the posted CMP, else the entry price
      Book Partial Profit at N     -> sell half at N, stop moves to the posted level
      horizon change               -> holding period extended
      "Please ignore ... target hit" cancels the preceding target post;
  * otherwise the stop loss and target are checked against daily bars (stop wins
    when both fall in one day; a gap beyond a level exits at the open);
  * flash/short/medium trades are closed at the close after 10/63/252 trading days.
Costs: 0.25% per round trip. Size: fixed Rs 1,000 risk per trade.

Liquide announces target hits and managed exits but not stop-loss hits; stops
come from price data only, which is why this needs prices at all.

Usage: python tools/liquide_follow_backtest.py channel.json EQUITY_L.csv [out.csv]
"""

from __future__ import annotations

import json
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta

import pandas as pd

sys.path.insert(0, __file__.rsplit("/", 1)[0])
from liquide_backtest import fetch, load_symbols, norm, resolve  # noqa: E402

ENTRY_WINDOW = {"flash": 3, "short": 5, "medium": 5}
HOLD_DAYS = {"flash": 10, "short": 63, "medium": 252}
COST_PCT = 0.25
RISK = 1000.0
NUM = r"₹?\s*([\d,]+(?:\.\d+)?)"


def num(value: str) -> float:
    return float(value.replace(",", ""))


def duration_kind(text: str) -> str:
    t = text.lower()
    if "medium" in t or "3-12" in t or "3 - 12" in t:
        return "medium"
    if "short" in t or "1-3" in t or "1 - 3" in t:
        return "short"
    return "flash"


@dataclass
class Trade:
    post_id: int
    ts: pd.Timestamp
    stock: str
    symbol: str | None
    kind: str
    entry_low: float
    entry_high: float
    target: float
    stop: float | None
    events: list[dict] = field(default_factory=list)
    status: str = "no_data"
    fill: float = math.nan
    exit_value: float = math.nan  # weighted average exit price
    exit_date: str = ""
    exit_reason: str = ""
    ret_pct: float = math.nan
    pnl: float = math.nan
    r_multiple: float = math.nan


def parse_trade(post: dict) -> dict | None:
    text = post["text"]
    if not re.search(r"NEW TRADE ALERT|opened a new trade", text, re.I):
        return None
    stock = re.search(r"Stock:\s*(.+)", text)
    entry = re.search(r"Recommended Price:\s*" + NUM + r"\s*-\s*" + NUM, text)
    target = re.search(r"Target:\s*" + NUM, text)
    if not (stock and entry and target):
        return None  # app-only alert without details
    stop = re.search(r"Stop\s?loss:\s*" + NUM, text, re.I)
    duration = re.search(r"Duration:?\s*-?\s*(.+)", text)
    return {
        "stock": stock.group(1).strip(), "kind": duration_kind(duration.group(1) if duration else ""),
        "entry_low": num(entry.group(1)), "entry_high": num(entry.group(2)),
        "target": num(target.group(1)), "stop": num(stop.group(1)) if stop else None,
    }


def parse_event(post: dict) -> dict | None:
    """Management instruction naming a stock (ticker or company name)."""
    text = post["text"]
    first = text.strip().split("\n")[0]
    m = re.search(r"Your trade in (\S+) has given", text)
    if m and ("TARGET HIT" in first or "Hit Its Target" in first):
        price = re.search(r"book profit now at\s*" + NUM, text, re.I)
        return {"type": "target", "stock": m.group(1), "price": num(price.group(1)) if price else None}
    m = re.search(r"ignore the above message regarding the target hit for (\S+?)\.?\s", text, re.I)
    if m:
        return {"type": "cancel_target", "stock": m.group(1)}
    m = (re.search(r"Exit (\S+) now at cost to cost", text, re.I)
         or re.search(r"exit from (\S+) at the cost to cost", text, re.I))
    if m:
        cmp_ = re.search(r"CMP:?\s*" + NUM, text)
        return {"type": "ctc", "stock": m.group(1), "price": num(cmp_.group(1)) if cmp_ else None}
    if "Cost-to-Cost Exit" in first:
        m = re.search(r"Stock:\s*(.+)", text)
        if m:
            return {"type": "ctc", "stock": m.group(1).strip(), "price": None}
    m = re.search(r"EXIT (\S+) 🚨", first) or re.search(r"Exit Alert:\s*(\S+)", first)
    if m:
        price = re.search(r"current price of\s*" + NUM, text, re.I)
        return {"type": "exit", "stock": m.group(1), "price": num(price.group(1).rstrip(".")) if price else None}
    m = re.search(r"Book partial profits? in (.+?) at\s*" + NUM, text, re.I)
    if m:
        new_stop = re.search(r"stop loss to.*?" + NUM, text, re.I)
        return {"type": "partial", "stock": m.group(1).strip(), "price": num(m.group(2).rstrip(".")),
                "new_stop": num(new_stop.group(1).rstrip(".")) if new_stop else None}
    m = re.search(r"Important Update on (.+)", first)
    if m and re.search(r"medium|short term|longer duration", text, re.I):
        new_target = re.search(r"Updated Target:\s*" + NUM, text)
        return {"type": "extend", "stock": m.group(1).strip().rstrip("."), "kind": duration_kind(text.split("to", 1)[-1]),
                "new_target": num(new_target.group(1)) if new_target else None}
    return None


def simulate(trade: Trade, bars: pd.DataFrame) -> None:
    if bars.empty:
        return
    days = bars[bars.index >= trade.ts.normalize()]
    if days.empty or abs(float(days.iloc[0]["Close"]) / trade.entry_high - 1) > 0.15:
        trade.status = "price_mismatch" if not days.empty else "no_data"
        return
    mid = (trade.entry_low + trade.entry_high) / 2
    fill_i = next((i for i, (_, b) in enumerate(days.iloc[: ENTRY_WINDOW[trade.kind]].iterrows())
                   if b["Low"] <= trade.entry_high and b["High"] >= trade.entry_low), None)
    if fill_i is None:
        trade.status = "not_filled"
        return
    trade.fill = mid
    held = days.iloc[fill_i:]
    events = {}
    for ev in trade.events:
        events.setdefault(ev["ts"].normalize(), []).append(ev)

    remaining, proceeds = 1.0, 0.0
    stop, target, hold = trade.stop, trade.target, HOLD_DAYS[trade.kind]

    def close_out(price: float, ts: pd.Timestamp, reason: str) -> None:
        nonlocal remaining, proceeds
        proceeds += remaining * price
        remaining = 0.0
        trade.exit_date, trade.exit_reason = ts.date().isoformat(), reason

    for n, (ts, bar) in enumerate(held.iterrows()):
        o, h, l, c = (float(bar[k]) for k in ("Open", "High", "Low", "Close"))
        # Price-driven exits first when the day opens beyond a level (gap).
        if n > 0 and stop is not None and o <= stop:
            close_out(o, ts, "stop")
            break
        for ev in sorted(events.get(ts.normalize(), []), key=lambda e: e["ts"]):
            if ev["type"] in ("target", "exit"):
                close_out(ev.get("price") or c, ts, ev["type"])
            elif ev["type"] == "ctc":
                close_out(ev.get("price") or trade.fill, ts, "ctc")
            elif ev["type"] == "partial" and remaining == 1.0:
                proceeds += 0.5 * ev["price"]
                remaining = 0.5
                stop = ev.get("new_stop") or trade.fill
            elif ev["type"] == "extend":
                hold = max(hold, HOLD_DAYS[ev["kind"]])
                target = ev.get("new_target") or target
            if remaining == 0:
                break
        if remaining == 0:
            break
        if n == 0:
            if stop is not None and c <= stop:
                close_out(c, ts, "stop")
                break
            continue
        if stop is not None and l <= stop:
            close_out(stop, ts, "stop")
            break
        if h >= target:
            close_out(max(o, target), ts, "target_price")
            break
        if n >= hold:
            close_out(c, ts, "time")
            break
    if remaining > 0:
        close_out(float(held.iloc[-1]["Close"]), held.index[-1], "open")
        trade.status = "open"
    else:
        trade.status = "closed"
    trade.exit_value = proceeds
    trade.ret_pct = (proceeds / trade.fill - 1) * 100 - COST_PCT
    if trade.stop is not None and trade.fill > trade.stop:
        risk_ps = trade.fill - trade.stop
        qty = math.floor(RISK / risk_ps)
        trade.pnl = qty * (proceeds - trade.fill) - qty * trade.fill * COST_PCT / 100
        trade.r_multiple = trade.pnl / RISK



def main() -> None:
    channel_path, equity_path = sys.argv[1], sys.argv[2]
    out_path = sys.argv[3] if len(sys.argv) > 3 else "liquide_follow_results.csv"
    symbols, by_name = load_symbols(equity_path)
    posts = json.load(open(channel_path))

    def sym(stock: str) -> str | None:
        return resolve(stock, symbols, by_name)[0]

    trades: list[Trade] = []
    events: list[dict] = []
    for post in posts:
        ts = pd.Timestamp(post["ts"]).tz_convert("Asia/Kolkata").tz_localize(None)
        detail = parse_trade(post)
        if detail:
            trades.append(Trade(post["id"], ts, detail["stock"], sym(detail["stock"]), detail["kind"],
                                detail["entry_low"], detail["entry_high"], detail["target"], detail["stop"]))
            continue
        ev = parse_event(post)
        if ev:
            ev["ts"], ev["id"], ev["symbol"] = ts, post["id"], sym(ev["stock"])
            events.append(ev)

    # Drop target posts that the channel later retracted.
    for cancel in [e for e in events if e["type"] == "cancel_target"]:
        prior = [e for e in events if e["type"] == "target" and e["symbol"] == cancel["symbol"] and e["ts"] <= cancel["ts"]]
        if prior:
            events.remove(prior[-1])
    events = [e for e in events if e["type"] != "cancel_target"]

    # Attach each event to the latest earlier trade in the same symbol.
    unmatched = []
    for ev in events:
        candidates = [t for t in trades if t.symbol and t.symbol == ev["symbol"] and t.ts <= ev["ts"]]
        if candidates:
            candidates[-1].events.append(ev)
        else:
            unmatched.append(ev)

    print(f"detailed trades: {len(trades)} ({trades[0].ts.date()} -> {trades[-1].ts.date()}); "
          f"instructions matched: {len(events) - len(unmatched)}, unmatched (trades without details): {len(unmatched)}")
    for t in trades:
        if not t.symbol:
            print(f"  unresolved symbol: {t.stock}")

    cache: dict[str, pd.DataFrame] = {}
    for t in trades:
        if not t.symbol:
            continue
        if t.symbol not in cache:
            cache[t.symbol] = fetch(t.symbol, date(2025, 10, 25), date.today() + timedelta(days=1))
        simulate(t, cache[t.symbol])

    df = pd.DataFrame([{k: v for k, v in t.__dict__.items() if k != "events"}
                       | {"instructions": "; ".join(f"{e['type']}@{e.get('price')}" for e in t.events)} for t in trades])
    df.to_csv(out_path, index=False)

    traded = df[df.status.isin(["closed", "open"])]
    print(f"\nstatus: {df.status.value_counts().to_dict()}")
    for label, part in [("ALL", traded)] + [(k, traded[traded.kind == k]) for k in ("flash", "short", "medium")]:
        if part.empty:
            continue
        wins = (part.ret_pct > 0).sum()
        print(f"\n=== {label}: {len(part)} trades  win rate {wins}/{len(part)} = {wins / len(part):.0%}")
        print(f"  avg net return {part.ret_pct.mean():+.2f}%  median {part.ret_pct.median():+.2f}%")
        print(f"  exits: {part.exit_reason.value_counts().to_dict()}")
        r = part.r_multiple.dropna()
        if not r.empty:
            print(f"  avg {r.mean():+.2f}R  ->  P&L at Rs{RISK:,.0f} risk/trade: Rs{part.pnl.sum():+,.0f}")
    print(f"\nper-trade results: {out_path}")

    # Whole-period announcement counts (includes app-only trades without details).
    opens = [p for p in posts if re.search(r"NEW TRADE ALERT|New Equity Idea|opened a new trade", p["text"][:200], re.I)]
    targets = [e for e in events + [ev for t in trades for ev in t.events] if e["type"] == "target"]
    print(f"\nchannel-wide: {len(opens)} trade openings announced, {len({e['id'] for e in targets})} target hits announced "
          f"(stop-loss hits are never announced)")


if __name__ == "__main__":
    main()
