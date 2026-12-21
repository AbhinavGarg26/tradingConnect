# NIFTY opening entries at 15, 30 and 60 seconds

**15 seconds is the first timing to validate on fresh quotes.** The strongest results came from bearish momentum in the recent sample. Three unusually large wins drove the result. Keep the rule in paper research. No broker orders or scheduled capture were activated.

## What the data supports

- The [15-second NIFTY archive](https://github.com/technovusin/nifty50-historical-data/tree/main/15sec/2026) covers 71 complete openings from 4 September to 18 December 2026. The study verifies the exchange time against the epoch, rejects duplicates and requires the 60 opening bars plus the 09:30 opening price. A candle retains four prices and loses the sequence of quotes within it.
- The project's market_snapshots table supplied 69 of these dates at one-minute resolution. The live-state table retained one latest NIFTY price. No recent full tick files were available locally. The separate trading server timed out during the file check.
- A [separate one-second quote archive](https://github.com/anshkumar/nse-tick-data) supplied an older check from August to December 2022. Of 52 weekday files examined, two had gaps and four more had a flat first minute suggesting stale prices. Its 46 usable dates are reported separately. One-second sampling can miss brief breaches.
- The project's nifty_option_snapshots and nifty_option_candles tables covered 17 sessions, 26 November through 18 December. They record selected contracts and minute premiums. Exact subminute premiums, spreads, liquidity and broker fills remain unknown.

## Same rules, different decision times

Observe prices from 09:15:00 IST up to each boundary, excluding the boundary quote. Require a move of at least 10 points and a candle body at least 60% of the range. Follow that move once or skip. The entry proxy is the next 15-second bar's open. Exit at a 10-point adverse move, 100-point favourable move, or the 09:30 open. Count a stop first on dual-touch bars. Model gaps through stops at the worse opening price, cap favourable gaps at target and deduct two illustrative index points per round trip. No main momentum trade touched both levels in the same bar. Intrabar stop fills remain optimistic when prices jump.

| Wait | Trades / 71 | Wins | Stops | Targets | Timed exits | Net index points | Worst drawdown |
|---|---:|---:|---:|---:|---:|---:|---:|
| 15s | 31 | 8 | 23 | 3 | 5 | +231.85 | 84.00 |
| 30s | 32 | 7 | 25 | 0 | 7 | +1.80 | 183.40 |
| 60s | 27 | 3 | 24 | 0 | 3 | −202.35 | 236.35 |

The 15-second version skipped 40 days and lost seven consecutive trades at one point. All ten bullish trades stopped out for −120 points. The 21 bearish trades made +351.85 points. The three full targets occurred on 28 September, 9 November and 2 December. Dropping them gives **−62.15**. Choosing only bearish trades now would use hindsight.

| Check | 15s | 30s | 60s |
|---|---:|---:|---:|
| 38 openings after the original study ended on 23 October | +167.60 | −29.40 | −164.35 |
| 17 openings with option coverage, index results | +77.10 | +52.20 | −84.00 |
| Same 31 signals determined at 15s, change only fill time | +231.85 | −37.45 | −37.05 |
| Four points of round-trip friction | +169.85 | −62.20 | −256.35 |
| 5-point stop, 100 target | +49.95 | +4.40 | −108.35 |
| 15-point stop, 100 target | +196.65 | −59.30 | −187.20 |
| 20-point stop, 100 target | +110.30 | −62.35 | −276.25 |
| 10-point stop, 40 target | +117.00 | +51.20 | −143.25 |
| 10-point stop, 60 target | +109.45 | +12.65 | −153.95 |
| Follow candle colour without momentum filter | −16.35 | −163.50 | +8.30 |
| Long-wick rejection from the earlier study | −55.80 | +194.85 | +6.00 |
| Older one-second quote replay, momentum only | +38.85 | +25.25 | +57.20 |

Each timing uses the same dates, with zero points for a skipped opening. Fifteen seconds beat 30 seconds on 15 dates, lost on 11 and tied on 45. The 95% paired bootstrap interval for their difference is −0.81 to +8.23 points per opening. Against 60 seconds the corresponding interval is +1.10 to +12.11. These are descriptive intervals from 5,000 resamples of dates, assuming independent days. They omit model selection and feed error. The older replay favoured 60 seconds, and no momentum entry in it reached 100 points. Quote-level replay books the observed breach price, so the two data sources also have different execution assumptions.

### Cross-check against the project database

On the 69 overlapping dates the median absolute difference between opening prints was 2.55 points, with 10 discrepancies over 10 points and a maximum of 31.40. The first-minute closing difference had a median of 0.10. On the 30 days where opening prints agreed within two points, momentum netted +133.80, +7.70 and −96.00 respectively. Only nine 15-second trades qualified there.

Using the project minute series alone, the 60-second momentum rule made 26 trades and lost 189.65 points. On the 17 option dates, the project's 60-second rule produced eight stops in eight trades. The separate 15-second archive produced seven stops in seven 60-second trades. The opening prints can change whether a signal qualifies. Results from the two feeds are never spliced together.

All 24 momentum entries on option-covered dates matched the nearest weekly strike using the signal spot rounded to the nearest 50 with ties down. A missing strike is flagged instead of substituted. The premium ranges are retrospective checks, since snapshots can be saved after the decision. The median high-to-low premium range during the entry minute was 47.65 points at 15s, 53.30 at 30s and 22.00 at 60s. These numbers describe the whole minute, including prices before entry. The comparison makes no claim about rupee returns.

## The likely screenshot session

The project's 18 December 09:15 one-minute bar matches the screenshot's high, low and close exactly. Its open was 25,713.80. The other feed opened at the screenshot's 25,709.60. The screenshot has no visible date, so this is a likely match. Most of the decline occurred inside the first minute of the 15-minute window.

| Wait | Bearish entry | Stop | Target | Best move through 09:29:59, ignoring stops | Simulated gross |
|---|---:|---:|---:|---:|---:|
| 15s | 25,657.45 | 25,667.45 | 25,557.45 | 98.40 | +65.10 |
| 30s | 25,642.10 | 25,652.10 | 25,542.10 | 83.05 | +49.75 |
| 60s | 25,590.10 | 25,600.10 | 25,490.10 | 31.05 | −10.00 |

The 15-second archive reached 25,559.05. The two earliest entries exited at 25,592.35 at 09:30. The first-minute 25,650 put expiring 22 December traded between ₹85.05 and ₹163.80, and its 09:30 opening premium was ₹167.80. Using the ₹99.15 first-minute open for either entry would give credit for price movement before the decision.

## Reproduce and collect

From the project root, the saved research inputs are under the ignored outputs directory. The original four public CSVs can also be supplied in full. The project minute extract uses UTC timestamps. The options extract uses IST. Both database reads were read-only.

```sh
venv/bin/python -m backtest.nifty_opening_timing --bars outputs/nifty-opening-comparison/2026-*.csv --reference outputs/nifty-opening-comparison/project_minutes.csv --options outputs/nifty-opening-comparison/project_options.csv
venv/bin/python -m backtest.nifty_opening_timing --ticks outputs/nifty-opening-comparison/control-2022/input/*.csv --output outputs/nifty-opening-comparison/control-2022
```

With the project database connected and a valid Kite session, the following command starts a single paper-only recording between 09:00 and 09:14 IST on a market day. It uses one NIFTY index stream, saves the quotes, and compares all three waits after 09:30. The second command pools previously captured sessions. No option quotes are collected by this recorder.

```sh
venv/bin/python -m backtest.nifty_opening_timing --record
venv/bin/python -m backtest.nifty_opening_timing --ticks outputs/nifty-opening-comparison/recordings/*.csv
```

Quote files require timestamp and price columns with timezone-aware timestamps and one date per file. Preserve within-second arrival order. The comparison excludes the whole date for all waits when any decision boundary or the exit has no quote within two seconds, the first minute is unchanged, a gap exceeds five seconds, or timestamps are out of sequence. Time exits occur on the first observed quote from 09:30. Treat new recordings as a prospective check, keeping the rules fixed. Exact option profit testing requires simultaneous bid and ask quotes for the selected contracts.
