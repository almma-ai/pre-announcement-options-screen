# Pre-event options screen (template)

Finds unusual buying of cheap, short-dated options in the days before
market-moving announcements, and checks whether it is more unusual than
what happens before ordinary days. Built for NVDA first; any stock works by
swapping the config and event files.

Cost: $0. Data comes from the free Basic plan at Massive (formerly
Polygon.io): end-of-day options and stock bars, 2 years of history,
5 API calls per minute.

## What it does

1. **collect.py**: downloads daily bars for every short-dated, out-of-the-money
   contract in the window. It downloads contracts expiring near your events
   first. Standard library only, resumable, and stays under the free rate limit.
2. **analyze.py**: compares each contract's volume with similar contracts
   (same side, days to expiry and moneyness) on ordinary days, filters out
   noise, and writes a report.

How it filters noise:

| Filter | Why |
|---|---|
| Compare like with like (side, days to expiry, moneyness) | A far-out weekly naturally trades less than one near the money |
| Use only past, ordinary days as the baseline | No look-ahead; event days don't contaminate "normal" |
| Drop days around earnings, CPI, FOMC and pre-announced trips | Speculation before scheduled news is normal |
| Skip days when the stock had already moved the bet's way | Buying after the stock moved your way is reaction, not anticipation |
| Count only contracts expiring on or after the event | A bet that expired before the news could not profit from it |
| Placebo test against every ordinary day | Gives an empirical p-value for each event |

## Run it (Windows PowerShell; macOS/Linux are the same minus `py`)

1. Create a free account at massive.com and copy your API key.
2. In this folder:

```powershell
$env:MASSIVE_API_KEY = "paste-your-key-here"   # stays in this window only
py collect.py config_NVDA.json plan             # a few minutes: counts contracts, prints the run time
py collect.py config_NVDA.json run              # long run; Ctrl+C to pause, re-run to resume
py collect.py config_NVDA.json status
py -m pip install pandas numpy                  # once
py analyze.py config_NVDA.json                  # report in data/NVDA/report/
```

Keep the computer awake during `run`. The plan step prints the exact
estimate. If it is too long, set `"strike_step": 2.5` (or `5`) in the config
to skip in-between strikes, then run `plan` again. Settle the selection
settings before the long run: a later change only affects contracts not yet
downloaded, so some days would be built differently from others. If you
change `start` or `end`, delete `contracts.json` and `underlying.json` in the
data folder first.

If your free key can't download stock prices, the collector says so. Save a
daily price CSV (for example from Nasdaq.com historical quotes) as
`data/NVDA/underlying.csv` and run it again.

Optional second pass, for news that broke during trading hours:

```powershell
py collect.py config_NVDA.json minute data/NVDA/report/flagged_for_minute.csv
```

## Outputs (`data/<TICKER>/report/`)

| File | Contents |
|---|---|
| report.md | Summary: pass/fail verdict, events with p-values, signal days, biggest swings, limits |
| verdict.json | The four checks below, PASS or FAIL each |
| trades.csv | Every simulated trade: entry, cost, exit, net return after costs |
| tuning_grid.csv | Threshold settings tried on the training period |
| event_results.csv | One row per event: move, strongest pre-event contract, p-value, confounders |
| pre_event_contracts.csv | The top contracts before each event: price paid, volume, best later multiple, value at expiry |
| signal_days.csv | Every day that passed all filters, with what happened in the next 3 days |
| biggest_swings.csv | Largest gains from the average price paid on a day to the best later price |
| daily_by_side.csv | Daily call and put series used for everything above |

## Would following the bets work? (the four checks)

The report opens with a PASS/FAIL table. All four must pass before paying
for intraday data:

1. **Enough cases**: at least 20 flagged days.
2. **Better than chance**: a big move (2+ standard deviations, in the bet's
   direction, within 3 trading days) follows flagged days at least 2x as
   often as ordinary days, with p < 0.05.
3. **Profitable after costs**: one trade per flagged day (its strongest
   contract). Buying pays 15% + $0.01 over the trade price and selling gives
   the same up, to stand in for the bid-ask spread the free data doesn't
   show. Sell at 3x cost if reached, otherwise hold to expiry. The average
   must stay positive even without the single best trade.
4. **Holds on unseen data**: thresholds are tuned on data before
   `split_date` and tested once on data after it.

Results are shown two ways. **Same-day** entry buys at the flagged day's
last trade, which needs intraday data. **Next-day** entry buys at the next
morning's first trade, which is all the free end-of-day data allows. All
settings are in the `backtest` block of the config; if it is missing,
these defaults are used.

## Adding another stock

1. Copy `config_NVDA.json` to `config_AVGO.json`, then change `ticker`,
   `data_dir` and `events_files`.
2. Create `events/AVGO.csv` (unscheduled events: `presidential`, `government`
   or `news`) and `events/AVGO_scheduled.csv` (its `earnings` dates).
   `events/macro_2026.csv` is shared.
3. Use the first trading day the news could affect as the event date. For
   news on a weekend or after the close, that is the next trading day.

## Limits

- The free data has volume but no open interest, so it can't tell new
  positions from closing trades.
- Option buyers' identities are not public, so this flags timing, not people.
- With a handful of events, p-values are a screen, not proof.
- `tests/selftest.py` checks the whole pipeline on synthetic data with a
  planted trade (`python tests/selftest.py`, no key needed).
