# Pre-announcement options screen

**Check the tape before you believe the story.**

On November 23, 2026, Nvidia's board reinstated Jensen Huang and the stock rose
31%. Within minutes a viral post claimed someone had turned $3.4 million of
Friday call options into $312 million. Major outlets reported within two days that
trading records did not support it.

This repository provides the method and reproducible code to ask the broader
question for any stock: did unusual buying of cheap, short-dated options show up
*before* market-moving government, presidential or company news, more than it
does before ordinary days? And would copying such buying have made money?

Results of the main screen are not published here. It runs on market data
licensed to each user, and that license does not permit sharing the data or
results built from it. Run it with your own data access to see the results for
yourself. A second version, below, runs on free public data from the Options
Clearing Corporation (OCC), and its results can be shared with credit to OCC.

Nothing here is a finding that anyone did or did not trade on inside
information. The point is the discipline capital allocation requires: test a
market narrative against the data before acting on it.

## How the screen works

1. **Compare like with like.** Each contract's daily volume is compared with
   contracts of the same side, days to expiry and moneyness on ordinary days,
   using only data available before that day.
2. **Remove scheduled catalysts.** Days around earnings, CPI, FOMC decisions and
   pre-announced summits are excluded, because speculation before them is normal.
3. **Options must lead the stock.** Buying after the stock has already moved the
   bet's way is treated as reaction, not anticipation.
4. **Placebo test.** Each event's pre-event reading is ranked against the same
   statistic before every ordinary day in the sample.
5. **Four pass/fail checks** before anyone should pay for faster data: enough
   cases, better than chance, profitable after realistic costs, and holds on data
   the thresholds were not tuned on.

## Run it yourself (free)

Requires Python 3.9+ and a free API key from Massive (massive.com). The
collector uses only the standard library and stays under the free plan's limit
of 5 calls per minute (about 17 hours for six months of NVDA). The analyzer
needs pandas and numpy.

```bash
export MASSIVE_API_KEY=...            # PowerShell: $env:MASSIVE_API_KEY = "..."
python collect.py config_NVDA.json plan
python collect.py config_NVDA.json run
python analyze.py config_NVDA.json    # report in data/NVDA/report/
python tests/selftest.py              # end-to-end test on synthetic data, no key needed
```

Details, outputs and how to add another stock: [`docs/HOW_TO_RUN.md`](docs/HOW_TO_RUN.md).

## A version you can publish from: OCC public volume

OCC, which clears every listed U.S. option, publishes daily options volume on
its website free of charge, on a rolling two-year window. `occ_collect.py`
downloads it for one stock, and `occ_analyze.py` asks a narrower question: in
the days before each unscheduled announcement, was customer volume in the
contracts expiring right after it unusual for that stock? Each event's reading
is compared with the prior 40 ordinary days and ranked against the same score
on every ordinary day (placebo test), with earnings, CPI, FOMC and other news
windows left out.

What the data has: daily contract volume by expiration date, calls and puts,
and account type (customer, firm, market maker). What it lacks: strikes,
prices and trade times. So it cannot separate trading in the hour before an
intraday announcement from the reaction after it, and it cannot tell buying
from selling.

```bash
python occ_collect.py probe config_occ_NVDA.json 2026-11-20   # one request: checks access
python occ_collect.py run config_occ_NVDA.json                # about an hour for a year of NVDA
python occ_collect.py compile config_occ_NVDA.json
python occ_analyze.py config_occ_NVDA.json                    # report in data/occ/NVDA/report/
python tests/occ_selftest.py                                  # mock OCC server, no network needed
```

The collector waits two seconds between requests and caches every response, so
a stopped run resumes where it left off. Please keep the wait as it is.

## Data and terms

No market data or results derived from it are stored here. Each user downloads
their own data under their own account and its terms; for the OCC version,
that is OCC's public website. The event lists in
`events/` cite public sources.

## Disclaimer

Research and educational use only. Not investment, legal or trading advice. No
allegation of wrongdoing against any person is made or implied.

## AI use

The code, tests and this write-up were generated with an AI model (Claude,
Anthropic) at the author's direction. The author set the research question,
the pass/fail criteria and the publication decision, and reviewed the results.
