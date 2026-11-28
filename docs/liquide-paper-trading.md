# Liquide paper trading (forward test)

This tests Liquide One recommendations going forward, before any real money goes into them. It places no orders anywhere.

## Why

Two backtests came out differently, and the later one is the better guide.

- **Dec 2025 – Feb 2026** (`tools/liquide_follow_backtest.py`, rebuilt from channel posts, 98 trades): about −0.12R per trade overall. Flash was about +0.02R and Short term about −0.55R.
- **Feb – Nov 2026** (`tools/liquide_past_trades_backtest.py`, 252 trades exported from the app): about +0.13R per trade with a stop on every trade.

| Type | Trades | Avg R per trade | P&L at ₹1,000 risk |
| --- | --- | --- | --- |
| Flash | 119 | +0.12R | +₹14,500 |
| Short term | 93 | +0.10R | +₹9,600 |
| Medium term | 40 | +0.22R | +₹8,900 |

Flash is the most reliable number, because the app gives a stop for 111 of the 119 Flash trades. Short and Medium trades have no stop in the app, so those results assume the historical stop (5.8% and 12.8%) is enforced. Without it, 26 open trades sit at −6% to −38%.

The edge is thin, about +0.1R before slippage. The daily report shows **Flash on its own line**, ahead of Short + Medium, with the backtest figure next to each. Judge Flash after about 30 closed trades.

## How it works

```text
Liquide One post ──> telegram-watch-worker ──> alert in Saved Messages (trade posts)
                                     └──────> ~/.hermes/telegram-alerts.jsonl (every post)
weekdays 16:15 IST ──> tools/liquide_paper.py update --notify
                         ├─ records posts that carry full trade details
                         ├─ applies EXIT / TARGET HIT / cost-to-cost / partial-profit posts
                         ├─ checks entry, stop, target and time exits on Yahoo daily bars
                         └─ report ──> Saved Messages, data/paper/report.txt, data/paper/ledger.csv
```

The rules are identical to the backtest's:

- **Entry:** fill at the middle of the entry range on the first day whose bar overlaps it. The window is 3 days for flash trades and 5 days for the others.
- **Exits:** the channel's own instructions on the day they're posted. Otherwise:
  - the stop or target, from daily bars;
  - when both are hit on the same day, the stop wins;
  - a gap past a level exits at the open;
  - time stop after 10, 63 or 252 trading days.
- **Sizing and costs:** ₹1,000 fixed risk per trade and 0.25% for each round trip.

## Daily use

When a "New Equity Idea" alert arrives, open the Liquide app and record the idea:

```bash
~/.hermes/venvs/liquide-paper/bin/python tools/liquide_paper.py add TATAPOWER 402-408 432 391 short
#   stock (ticker or company name)  entry-range  target  stop  flash|short|medium  [--at "2026-11-27 11:05"]
```

Use `--at` with the post time if you record the idea more than a few minutes after it was posted.

The daily report lists any idea alerts you haven't recorded yet. If you record the same idea twice, the second entry is rejected. Other commands:

- `remove ID` deletes a trade from the ledger.
- `update` recomputes now. Run it after 15:30 IST so the day's bar is complete.
- `report` shows the last report without fetching prices.

## Files and services

| What | Where |
| --- | --- |
| Recorded trades (yours plus detailed channel posts) | `data/paper/trades.csv` (git-ignored) |
| Computed ledger and report | `data/paper/ledger.csv`, `data/paper/report.txt` |
| Raw post log | `~/.hermes/telegram-alerts.jsonl` (`"log"` in `~/.hermes/telegram-alerts.json`) |
| NSE symbol list | `data/nse_EQUITY_L.csv` (from `archives.nseindia.com/content/equities/EQUITY_L.csv`) |
| Python environment | `~/.hermes/venvs/liquide-paper` (`pip install yfinance pandas`) |
| Daily job | `~/Library/LaunchAgents/local.hermes.liquide-paper.plist`, logs to `~/.hermes/logs/liquide-paper.log` |

Run the job now with `launchctl kickstart gui/$(id -u)/local.hermes.liquide-paper`.

## Limits

- **Liquide never posts stop-loss hits.** Stops come only from daily prices, and intraday order within a day is unknown, which is why the stop wins on a two-level day.
- **Prices are delayed.** Yahoo bars are delayed and sometimes missing. Corporate actions can make prices disagree with Liquide's levels; those trades are skipped as `price_mismatch`.
- **Instructions are matched by symbol.** A channel instruction is applied to the latest recorded trade in that symbol, so unrecorded ideas lose their instructions.
