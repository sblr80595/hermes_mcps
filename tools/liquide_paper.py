"""Paper-trade Liquide recommendations forward: no orders, just a ledger.

Same rules as tools/liquide_follow_backtest.py, so forward results compare
directly with the backtest: buy at the middle of the entry range once a daily
bar overlaps it, follow the channel's exit / target / cost-to-cost / partial
instructions on the day they are posted, otherwise stop / target / time exit
from daily bars. Fixed Rs 1,000 risk per trade, 0.25% round-trip costs.

Where trades come from:
  * the Telegram watch worker logs every Liquide One post to a JSONL file
    ("log" in ~/.hermes/telegram-alerts.json). Posts that carry full details,
    and every exit/target/cost-to-cost instruction, are read from it;
  * "New Equity Idea" posts are app-only: open the app and record the idea
    with `add`. `update` lists the ideas you have not recorded yet.

Usage:
  python tools/liquide_paper.py add TATAPOWER 402-408 432 391 short [--at "2026-11-27 11:05"]
  python tools/liquide_paper.py remove 3
  python tools/liquide_paper.py update [--notify]   # after 15:30 IST; --notify sends to Saved Messages
  python tools/liquide_paper.py report               # last computed report, no price fetch
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import logging
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from liquide_backtest import fetch, load_symbols, norm, resolve  # noqa: E402
from liquide_follow_backtest import (  # noqa: E402
    ENTRY_WINDOW, RISK, Trade, parse_event, parse_trade, simulate,
)

REPO = HERE.parent
DATA = Path(os.environ.get("LIQUIDE_PAPER_DIR", REPO / "data" / "paper"))
TRADES = DATA / "trades.csv"
LEDGER = DATA / "ledger.csv"
REPORT = DATA / "report.txt"
EQUITY = REPO / "data" / "nse_EQUITY_L.csv"
ALERTS_CONFIG = Path(os.environ.get("TELEGRAM_ALERTS_CONFIG", "~/.hermes/telegram-alerts.json")).expanduser()
RULE = "Liquide One"
IST = "Asia/Kolkata"
KINDS = ("flash", "short", "medium")
FIELDS = ["id", "at", "stock", "symbol", "kind", "entry_low", "entry_high", "target", "stop", "source", "post_id"]
IDEA = re.compile(r"New Equity Idea|NEW TRADE ALERT|opened a new trade", re.I)
# Backtest references printed next to the live score (docs/liquide-paper-trading.md).
FLASH_REFERENCE = "backtest: Flash +0.12R/trade, 51% win, 119 trades Feb-Nov 2026"
POSITIONAL_REFERENCE = "backtest: Short +0.10R, Medium +0.22R, only with a 5.8% / 12.8% stop"


def now_ist() -> pd.Timestamp:
    return pd.Timestamp.now(tz=IST).tz_localize(None).floor("min")


def to_ist(ts: str) -> pd.Timestamp:
    return pd.Timestamp(ts).tz_convert(IST).tz_localize(None)


def symbols():
    if not EQUITY.exists():
        sys.exit(f"missing {EQUITY}: download https://archives.nseindia.com/content/equities/EQUITY_L.csv there")
    return load_symbols(str(EQUITY))


def resolve_stock(stock: str, syms, names) -> tuple[str | None, str]:
    symbol, how = resolve(stock, syms, names)
    if symbol:
        return symbol, how
    # "Tata Power" -> "tata power company": accept a unique company-name prefix.
    key = norm(stock)
    hits = {sym for name, sym in names.items() if name.startswith(key + " ")}
    return (hits.pop(), "prefix") if len(hits) == 1 else (None, "unresolved")


HOLD_CALENDAR_DAYS = {"flash": 14, "short": 92, "medium": 365}


def duplicate(rows: list[dict], symbol: str, low: float, target: float, at: pd.Timestamp) -> dict | None:
    """Same idea already recorded (a re-post, or app + channel) within its holding period."""
    return next((r for r in rows if r["symbol"] == symbol and float(r["entry_low"]) == low
                 and float(r["target"]) == target
                 and abs(pd.Timestamp(r["at"]) - at) <= timedelta(days=HOLD_CALENDAR_DAYS[r["kind"]])), None)


def fetch_bars(symbol: str, start: date) -> pd.DataFrame:
    """Yahoo daily bars, retried: it throttles bursts and then returns nothing."""
    for attempt in range(3):
        bars = fetch(symbol, start, date.today() + timedelta(days=1))
        if not bars.empty:
            return bars
        time.sleep(5 * (attempt + 1))
    print(f"warning: no Yahoo prices for {symbol}.NS", file=sys.stderr)
    return bars


def read_trades() -> list[dict]:
    if not TRADES.exists():
        return []
    with TRADES.open(newline="") as handle:
        return list(csv.DictReader(handle))


def write_trades(rows: list[dict]) -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    with TRADES.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def next_id(rows: list[dict]) -> int:
    return max((int(r["id"]) for r in rows), default=0) + 1


def alert_log_path() -> Path | None:
    if not ALERTS_CONFIG.exists():
        return None
    log = json.loads(ALERTS_CONFIG.read_text()).get("log")
    return Path(log).expanduser() if log else None


def read_posts() -> list[dict]:
    """Liquide One posts from the worker's alert log, oldest first, deduped."""
    path = alert_log_path()
    if not path or not path.exists():
        return []
    posts: dict[tuple, dict] = {}
    for line in path.read_text().splitlines():
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue  # partial line from a crash mid-write
        if entry.get("rule") == RULE:
            posts[(entry["chat"], entry["id"])] = entry
    return sorted(posts.values(), key=lambda p: p["id"])


def cmd_add(args) -> None:
    syms, names = symbols()
    symbol, how = resolve_stock(args.stock, syms, names)
    if not symbol:
        sys.exit(f"cannot resolve {args.stock!r} to an NSE symbol; pass the ticker")
    m = re.fullmatch(r"\s*([\d.]+)\s*-\s*([\d.]+)\s*", args.entry)
    if not m:
        sys.exit("entry must look like 402-408")
    low, high = sorted((float(m.group(1)), float(m.group(2))))
    target, stop = float(args.target), float(args.stop)
    if not stop < low <= high < target:
        sys.exit(f"expected stop < entry < target, got stop {stop}, entry {low}-{high}, target {target}")
    at = pd.Timestamp(args.at) if args.at else now_ist()
    rows = read_trades()
    if (dup := duplicate(rows, symbol, low, target, at)) and not args.force:
        sys.exit(f"already recorded as #{dup['id']} ({dup['at']}); pass --force to add it again")
    row = {"id": next_id(rows), "at": at.isoformat(sep=" "), "stock": args.stock, "symbol": symbol, "kind": args.kind,
           "entry_low": low, "entry_high": high, "target": target, "stop": stop, "source": "app", "post_id": ""}
    write_trades(rows + [row])
    risk_ps = (low + high) / 2 - stop
    print(f"#{row['id']} {symbol} ({how}) {args.kind}: buy {low}-{high}, target {target}, stop {stop}  "
          f"-> paper qty {math.floor(RISK / risk_ps)} at Rs{RISK:,.0f} risk")


def cmd_remove(args) -> None:
    rows = read_trades()
    kept = [r for r in rows if r["id"] != str(args.id)]
    if len(kept) == len(rows):
        sys.exit(f"no trade #{args.id}")
    write_trades(kept)
    print(f"removed #{args.id}")


def sync_channel_trades(rows: list[dict], posts: list[dict], syms, names) -> int:
    """Record posts that carry full trade details; returns how many were added."""
    known = {r["post_id"] for r in rows if r["post_id"]}
    added = 0
    for post in posts:
        detail = parse_trade(post)
        if not detail or str(post["id"]) in known:
            continue
        symbol, _ = resolve_stock(detail["stock"], syms, names)
        at = to_ist(post["ts"])
        known.add(str(post["id"]))
        if symbol and duplicate(rows, symbol, detail["entry_low"], detail["target"], at):
            continue
        rows.append({"id": next_id(rows), "at": at.isoformat(sep=" "), "stock": detail["stock"],
                     "symbol": symbol or "", "kind": detail["kind"], "entry_low": detail["entry_low"],
                     "entry_high": detail["entry_high"], "target": detail["target"],
                     "stop": detail["stop"] if detail["stop"] is not None else "", "source": "channel",
                     "post_id": post["id"]})
        added += 1
    return added


def unrecorded_ideas(rows: list[dict], posts: list[dict]) -> list[dict]:
    """App-only idea posts with no trade recorded at or after them (within 2 days)."""
    times = sorted(pd.Timestamp(r["at"]) for r in rows if r["source"] == "app")
    missing, used = [], set()
    for post in posts:
        if not IDEA.search(post["text"][:200]) or parse_trade(post):
            continue
        ts = to_ist(post["ts"])
        # `at` defaults to when you ran `add`, so match the first unused one after the post.
        match = next((t for t in times if t not in used and ts - timedelta(minutes=10) <= t <= ts + timedelta(days=2)), None)
        if match is None:
            missing.append({"ts": ts, "text": post["text"]})
        else:
            used.add(match)
    return missing


def evaluate(rows: list[dict], posts: list[dict], syms, names) -> list[Trade]:
    trades = [Trade(int(r["id"]), pd.Timestamp(r["at"]), r["stock"], r["symbol"] or None, r["kind"],
                    float(r["entry_low"]), float(r["entry_high"]), float(r["target"]),
                    float(r["stop"]) if r["stop"] else None) for r in rows]
    for post in posts:
        ev = parse_event(post)
        if not ev or ev["type"] == "cancel_target":
            continue
        ev["ts"], ev["id"], ev["symbol"] = to_ist(post["ts"]), post["id"], resolve_stock(ev["stock"], syms, names)[0]
        prior = [t for t in trades if t.symbol and t.symbol == ev["symbol"] and t.ts <= ev["ts"]]
        if prior:
            prior[-1].events.append(ev)
    for post in posts:  # retracted target posts
        m = re.search(r"ignore the above message regarding the target hit for (\S+?)\.?\s", post["text"], re.I)
        if m:
            symbol = resolve_stock(m.group(1), syms, names)[0]
            for t in trades:
                hits = [e for e in t.events if e["type"] == "target" and e["symbol"] == symbol and e["id"] < post["id"]]
                if hits:
                    t.events.remove(hits[-1])

    start = min((t.ts for t in trades), default=now_ist()).date() - timedelta(days=7)
    cache: dict[str, pd.DataFrame] = {}
    for t in trades:
        if not t.symbol:
            continue
        if t.symbol not in cache:
            cache[t.symbol] = fetch_bars(t.symbol, start)
        bars = cache[t.symbol]
        simulate(t, bars)
        t.last = float(bars.iloc[-1]["Close"]) if not bars.empty else math.nan
        # The backtest calls a trade unfilled once its window is over; forward, the window may still be open.
        days = len(bars[bars.index >= t.ts.normalize()]) if not bars.empty else 0
        if t.status == "not_filled" and days < ENTRY_WINDOW[t.kind]:
            t.status = "awaiting_entry"
        if t.status == "no_data" and t.ts.date() >= date.today():
            t.status = "awaiting_entry"
    return trades


def render(trades: list[Trade], missing: list[dict], added: int) -> str:
    today = now_ist()
    lines = [f"📒 Liquide paper trades · {today:%d %b %H:%M}"]
    if added:
        lines.append(f"(+{added} recorded from channel posts)")
    opened = [t for t in trades if t.status == "open"]
    closed = [t for t in trades if t.status == "closed"]
    waiting = [t for t in trades if t.status == "awaiting_entry"]
    if opened:
        lines.append("\nOPEN")
        for t in sorted(opened, key=lambda t: t.kind != "flash"):
            r = f"{t.r_multiple:+.2f}R" if not math.isnan(t.r_multiple) else ""
            lines.append(f" #{t.post_id} {t.symbol} {t.kind}: fill {t.fill:g}, last {t.last:g} ({t.ret_pct:+.1f}% {r}) "
                         f"T {t.target:g} / SL {t.stop if t.stop is not None else '-'}" + (f" · {len(t.events)} instr." if t.events else ""))
    if waiting:
        lines.append("\nWAITING FOR ENTRY")
        for t in waiting:
            lines.append(f" #{t.post_id} {t.symbol}: buy {t.entry_low:g}-{t.entry_high:g}, last {t.last:g}")
    recent = [t for t in closed if t.exit_date and pd.Timestamp(t.exit_date) >= today.normalize() - timedelta(days=1)]
    if recent:
        lines.append("\nCLOSED TODAY/YESTERDAY")
        for t in recent:
            lines.append(f" #{t.post_id} {t.symbol}: {t.exit_reason} at {t.exit_value:g} ({t.ret_pct:+.1f}%, {t.r_multiple:+.2f}R, Rs{t.pnl:+,.0f})")
    other = {s: sum(1 for t in trades if t.status == s) for s in ("not_filled", "price_mismatch", "no_data")}
    if any(other.values()):
        lines.append("\nskipped: " + ", ".join(f"{k}={v}" for k, v in other.items() if v))

    done = [t for t in closed if not math.isnan(t.r_multiple)]
    lines.append("\nSCORE (closed trades)")

    def score_line(label: str, part: list[Trade], reference: str, judge_after: int = 30) -> None:
        if not part:
            lines.append(f" {label}: none yet   [{reference}]")
            return
        wins = sum(1 for t in part if t.pnl > 0)
        avg_r = sum(t.r_multiple for t in part) / len(part)
        lines.append(f" {label}: {len(part)} · win {wins / len(part):.0%} · avg {avg_r:+.2f}R · "
                     f"P&L Rs{sum(t.pnl for t in part):+,.0f}   [{reference}]")
        if len(part) < judge_after:
            lines.append(f"    {judge_after - len(part)} more closed trades before this means much")

    # Flash first: it is the only type with a backtest edge and an app-given stop.
    flash = [t for t in done if t.kind == "flash"]
    positional = [t for t in done if t.kind != "flash"]
    score_line("⚡ FLASH", flash, FLASH_REFERENCE)
    score_line("Short + Medium", positional, POSITIONAL_REFERENCE)
    if done:
        lines.append(f" all types: {len(done)} · avg {sum(t.r_multiple for t in done) / len(done):+.2f}R · "
                     f"P&L Rs{sum(t.pnl for t in done):+,.0f}")
    open_flash = [t for t in opened if t.kind == "flash"]
    if opened:
        open_pnl = sum(t.pnl for t in opened if not math.isnan(t.pnl))
        flash_pnl = sum(t.pnl for t in open_flash if not math.isnan(t.pnl))
        lines.append(f" open P&L (marked at close): Rs{open_pnl:+,.0f} (flash Rs{flash_pnl:+,.0f})")
    if missing:
        lines.append(f"\n⚠️ {len(missing)} app-only idea(s) not recorded. Open Liquide and run `add` for:")
        for m in missing[-10:]:
            info = [l.strip() for l in m["text"].splitlines() if re.search(r"return|duration", l, re.I)]
            lines.append(f"  {m['ts']:%d %b %H:%M} " + " · ".join(info))
    return "\n".join(lines)


def cmd_update(args) -> None:
    syms, names = symbols()
    rows, posts = read_trades(), read_posts()
    if alert_log_path() is None:
        print("note: no \"log\" in the alerts config, so channel instructions are not applied", file=sys.stderr)
    added = sync_channel_trades(rows, posts, syms, names)
    if added:
        write_trades(rows)
    trades = evaluate(rows, posts, syms, names)
    text = render(trades, unrecorded_ideas(rows, posts), added)
    DATA.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(text + "\n")
    pd.DataFrame([{k: v for k, v in t.__dict__.items() if k != "events"}
                  | {"instructions": "; ".join(f"{e['type']}@{e.get('price')}" for e in t.events)}
                  for t in trades]).rename(columns={"post_id": "id"}).to_csv(LEDGER, index=False)
    print(text)
    if args.notify:
        subprocess.run(["node", f"--env-file={REPO / '.env'}", str(REPO / "dist/telegram/notify.js")],
                       input=text, text=True, check=True)


def cmd_report(_args) -> None:
    print(REPORT.read_text() if REPORT.exists() else "no report yet: run `update`")


def main() -> None:
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add", help="record an app-only recommendation")
    add.add_argument("stock")
    add.add_argument("entry", help="entry range, e.g. 402-408")
    add.add_argument("target")
    add.add_argument("stop")
    add.add_argument("kind", choices=KINDS)
    add.add_argument("--force", action="store_true", help="add even if the same idea is already recorded")
    add.add_argument("--at", help='when it was posted, IST, e.g. "2026-11-27 11:05" (default: now)')
    add.set_defaults(func=cmd_add)
    remove = sub.add_parser("remove")
    remove.add_argument("id", type=int)
    remove.set_defaults(func=cmd_remove)
    update = sub.add_parser("update", help="fetch prices, apply channel instructions, write the report")
    update.add_argument("--notify", action="store_true", help="send the report to Telegram Saved Messages")
    update.set_defaults(func=cmd_update)
    sub.add_parser("report").set_defaults(func=cmd_report)
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
