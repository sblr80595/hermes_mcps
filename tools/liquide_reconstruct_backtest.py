"""Estimate results of app-only Liquide ideas (mid-Feb 2026 onward) with the historical setup.

Since mid-February 2026 the Liquide One channel posts only "New Trade Alert:
<duration>, potential of up to X%"; the stock, entry range and stop are in the
app. The stock is named later, in the outcome post (TARGET HIT / EXIT /
cost-to-cost / partial profit). Linking an outcome back to its idea by price
does not work (tested: ~9 ideas fit each outcome even on hourly bars), so
trades cannot be replayed one by one. Instead each outcome is scored with the
historical trade setup (data/liquide_trades_history.csv, Nov 2025 - Feb 2026):

  stop loss    Flash 2.99%, Short 5.83% below the entry mid (historical medians);
               Medium had no stop, so 0.57 x its target (Short's stop/target ratio)
  type         from the announced return of a target hit: <=5% Flash, <=15% Short,
               else Medium (94% right on the detailed period)
  TARGET HIT   R = (announced return - 0.25% costs) / stop %
  EXIT         historical average for exits: -1.13R
  cost-to-cost historical average: -0.21R
  partial      half at the partial price, half at the final instruction
  no outcome   Liquide never posts stop-loss hits; an idea whose stock is never
               named is counted as a stop: -(1 + costs/stop %) R

Ideas are counted from their posts; outcomes are grouped per stock into
episodes (posts for one stock within 30 days of each other belong to one trade).

  --validate   run the same estimate on the detailed period (15 Dec 2025 - 5 Feb
               2026) with the details hidden and compare with the true-setup replay.

Usage: python tools/liquide_reconstruct_backtest.py channel.json EQUITY_L.csv history.csv [--validate] [out.csv]
"""

from __future__ import annotations

import json
import math
import re
import sys
from datetime import date, timedelta
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from liquide_backtest import load_symbols, norm, resolve  # noqa: E402
from liquide_follow_backtest import COST_PCT, RISK, duration_kind, parse_event, parse_trade  # noqa: E402

IDEA = re.compile(r"NEW TRADE ALERT|New Equity Idea|opened a new trade", re.I)
POTENTIAL = re.compile(r"(?:potential of up to|Potential Returns?:)\s*([\d.]+)\s*%", re.I)
WINDOW_DAYS = {"flash": 16, "short": 100, "medium": 380}
EPISODE_GAP_DAYS = 30
EXIT_R = -1.13  # detailed period: Flash -1.14R (19), Short -1.12R (10)
CTC_R = -0.21   # detailed period: 23 cost-to-cost exits
KINDS = ("flash", "short", "medium")


def historical_stops(history_csv: str) -> dict[str, float]:
    h = pd.read_csv(history_csv)
    kind = h["type"].map(lambda t: "flash" if t.startswith("Flash") else ("short" if t.startswith("Short") else "medium"))
    sl = (h.entry_mid - h.stop_loss) / h.entry_mid * 100
    tg = (h.target - h.entry_mid) / h.entry_mid * 100
    stops = {k: float(sl[kind == k].median()) for k in ("flash", "short")}
    ratio = float((sl[kind == "short"] / tg[kind == "short"]).median())
    stops["medium"] = ratio * float(tg[kind == "medium"].median())
    return stops


def kind_from_return(ann: float) -> str:
    return "flash" if ann <= 5 else ("short" if ann <= 15 else "medium")


def to_ist(ts: str) -> pd.Timestamp:
    return pd.Timestamp(ts).tz_convert("Asia/Kolkata").tz_localize(None)


def read_channel(channel: str, equity: str):
    syms, names = load_symbols(equity)

    def sym(stock: str) -> str | None:
        symbol, _ = resolve(stock, syms, names)
        if symbol:
            return symbol
        hits = {s for n, s in names.items() if n.startswith(norm(stock) + " ")}
        return hits.pop() if len(hits) == 1 else (stock.upper() if stock.isupper() else None)

    ideas, events, detailed = [], [], []
    for post in json.load(open(channel)):
        ts, text = to_ist(post["ts"]), post["text"]
        detail = parse_trade(post)
        if detail:
            detailed.append({"ts": ts, "symbol": sym(detail["stock"]), **detail})
        if detail or IDEA.search(text[:200]):
            m = POTENTIAL.search(text)
            d = re.search(r"Duration:?\s*-?\s*(.+)", text)
            kind = detail["kind"] if detail else duration_kind(d.group(1) if d else "")
            ideas.append({"id": post["id"], "ts": ts, "kind": kind, "pot": float(m.group(1)) if m else None})
            continue
        ev = parse_event(post)
        if not ev:
            continue
        ann = re.search(r"has given\s*([\d.]+)%", text)
        ev.update(ts=ts, id=post["id"], symbol=sym(ev["stock"]), ann=float(ann.group(1)) if ann else None)
        if ev["symbol"]:
            events.append(ev)
    # Drop target posts that the channel retracted ("Please ignore ... target hit").
    for cancel in [e for e in events if e["type"] == "cancel_target"]:
        prior = [e for e in events if e["type"] == "target" and e["symbol"] == cancel["symbol"] and e["ts"] <= cancel["ts"]]
        if prior:
            events.remove(prior[-1])
    events = [e for e in events if e["type"] != "cancel_target"]
    return ideas, events, detailed


def episodes(events: list[dict]) -> list[list[dict]]:
    """Group outcome posts per stock into one list per trade."""
    by_symbol: dict[str, list[list[dict]]] = {}
    for ev in sorted(events, key=lambda e: e["ts"]):
        groups = by_symbol.setdefault(ev["symbol"], [])
        last = groups[-1] if groups else None
        closed = last and any(e["type"] in ("target", "exit", "ctc") for e in last)
        if last and ev["ts"] - last[-1]["ts"] <= timedelta(days=EPISODE_GAP_DAYS) and not (closed and ev["ts"] - last[-1]["ts"] > timedelta(days=1)):
            last.append(ev)
        else:
            groups.append([ev])
    return [g for groups in by_symbol.values() for g in groups]


def score_episode(group: list[dict], stops: dict[str, float]) -> dict | None:
    close = next((e for e in group if e["type"] in ("target", "exit", "ctc")), None)
    partial = next((e for e in group if e["type"] == "partial"), None)
    if close is None and partial is None:
        return None  # only "extend" posts: still open
    kind = kind_from_return(close["ann"]) if close and close["type"] == "target" and close.get("ann") else None

    def r_of(e: dict | None) -> float:
        if e is None:
            return 0.0  # rest of a partial with no further post: assume stop moved to cost
        if e["type"] == "target":
            stop = stops[kind or "flash"]
            ann = e.get("ann") if e.get("ann") is not None else stop * 1.45
            return (ann - COST_PCT) / stop
        return EXIT_R if e["type"] == "exit" else CTC_R

    r = r_of(close)
    if partial:
        r = 0.5 * 1.0 + 0.5 * (max(r, 0.0) if close and close["type"] != "exit" else 0.0)
    return {"ts": group[0]["ts"], "symbol": group[0]["symbol"], "kind": kind, "outcome": (close or partial)["type"],
            "ann": close.get("ann") if close else None, "partial": bool(partial), "r": r, "pnl": r * RISK,
            "posts": "; ".join(f"{e['type']}@{e.get('price') or e.get('ann')}" for e in group)}


def estimate(ideas, events, detailed, stops, start, end, outcome_end, label: str) -> pd.DataFrame:
    s, e, oe = pd.Timestamp(start), pd.Timestamp(end), pd.Timestamp(outcome_end)
    period_ideas = [i for i in ideas if s <= i["ts"] < e]
    # Outcomes for trades opened before the period (detailed posts) are not ours.
    earlier = [d for d in detailed if d["ts"] < s]

    def from_earlier(ev: dict) -> bool:
        return any(d["symbol"] == ev["symbol"] and d["ts"] <= ev["ts"] <= d["ts"] + timedelta(days=WINDOW_DAYS[d["kind"]]) for d in earlier)

    groups = [g for g in episodes([ev for ev in events if s <= ev["ts"] < oe]) if not from_earlier(g[0])]
    scored = [x for x in (score_episode(g, stops) for g in groups) if x]
    df = pd.DataFrame(scored)
    n_ideas, n_out = len(period_ideas), len(df)
    unannounced = max(n_ideas - n_out, 0)
    # Unnamed ideas, by type: ideas of each type minus target hits of that type, in proportion.
    idea_kinds = pd.Series([i["kind"] for i in period_ideas]).value_counts().reindex(KINDS, fill_value=0)
    stop_r = {k: -(1 + COST_PCT / stops[k]) for k in KINDS}
    left = (idea_kinds - df[df.outcome == "target"].kind.value_counts().reindex(KINDS, fill_value=0)).clip(lower=0)
    share = left / left.sum() if left.sum() else idea_kinds / idea_kinds.sum()
    silent_r = float(sum(share[k] * stop_r[k] for k in KINDS))
    for k in KINDS:
        df = pd.concat([df, pd.DataFrame([{"ts": pd.NaT, "symbol": "", "kind": k, "outcome": "unannounced (stop)",
                                            "r": stop_r[k], "pnl": stop_r[k] * RISK}] * round(unannounced * share[k]))],
                       ignore_index=True)
    total_r = df.r.sum()
    print(f"\n=== {label}: ideas {start} -> {end} (outcome posts to {outcome_end})")
    print(f"  ideas: {n_ideas} ({', '.join(f'{k} {idea_kinds[k]}' for k in KINDS)})")
    print(f"  outcomes named: {n_out}  -> {df[df.symbol != ''].outcome.value_counts().to_dict()}; "
          f"no outcome (counted as stop): {unannounced} at {silent_r:+.2f}R")
    print(f"  estimated: avg {total_r / max(n_ideas, 1):+.2f}R per idea, P&L Rs{total_r * RISK:+,.0f} at Rs{RISK:,.0f} risk/idea")
    named = df[df.symbol != ""]
    tg = named[named.outcome == "target"]
    for k in KINDS:
        hits = (tg.kind == k).sum()
        if idea_kinds[k]:
            print(f"     {k:<6} ideas {idea_kinds[k]:>3}  target hits {hits:>3} ({hits / idea_kinds[k]:.0%})"
                  + (f"  avg target R {tg[tg.kind == k].r.mean():+.2f}" if hits else ""))
    if not named.empty:
        monthly = named.assign(month=named.ts.dt.to_period("M")).groupby("month").agg(
            outcomes=("r", "size"), targets=("outcome", lambda o: (o == "target").sum()),
            exits=("outcome", lambda o: (o == "exit").sum()), avgR=("r", "mean"))
        ideas_m = pd.Series([i["ts"].to_period("M") for i in period_ideas]).value_counts()
        monthly.insert(0, "ideas", ideas_m.reindex(monthly.index, fill_value=0))
        monthly["silent"] = (monthly.ideas - monthly.outcomes).clip(lower=0)
        monthly["estR_per_idea"] = (monthly.avgR * monthly.outcomes + monthly.silent * silent_r) / monthly.ideas.where(monthly.ideas > 0)
        monthly["estPnL"] = monthly.estR_per_idea * monthly.ideas * RISK
        print(monthly.round(2).to_string())
    return df


def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    channel, equity, history = args[:3]
    out = args[3] if len(args) > 3 else "liquide_reconstruct_results.csv"
    stops = historical_stops(history)
    print("historical stop loss (% below entry mid):", {k: round(v, 2) for k, v in stops.items()})
    ideas, events, detailed = read_channel(channel, equity)
    if "--validate" in sys.argv:
        estimate(ideas, events, detailed, stops, "2025-12-15", "2026-02-06", "2026-02-13", "VALIDATION (details hidden)")
        ledger = Path(channel).with_name("liquide_replay_dec25-feb26_ledger.csv")
        if ledger.exists():
            real = pd.read_csv(ledger, parse_dates=["ts"])
            real = real[(real.ts < "2026-02-06") & real.status.isin(["closed", "open"])].dropna(subset=["r_multiple"])
            print(f"  true-setup replay, same ideas: {len(real)} trades, avg {real.r_multiple.mean():+.2f}R, "
                  f"P&L Rs{real.pnl.sum():+,.0f}")
        return
    today = date.today()
    cutoff = (pd.Timestamp(today) - timedelta(days=14)).date().isoformat()
    df = estimate(ideas, events, detailed, stops, "2026-02-13", cutoff, today.isoformat(), "APP-ONLY IDEAS")
    print(f"  (ideas after {cutoff} are left out: most are still open)")
    df.to_csv(out, index=False)
    print(f"\nper-outcome estimates: {out}")


if __name__ == "__main__":
    main()
