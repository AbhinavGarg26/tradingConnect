# NIFTY opening drive | Paper study

**Keep this in simulation.** The most promising pattern for further observation was an early move that failed and reversed. It missed most straight-line moves. The 15-second momentum alternative needs recorded ticks. Nothing in this project change sends an order, activates a service, or modifies the existing 15-minute breakout strategy.

## What the candle can tell us

The example opened at 25,709.60 and fell to 25,588.75. A bearish entry needed to be at or above **25,688.75** to have 100 points left before that low, ignoring execution costs. An entry after just 20.85 points of decline would have used up the full margin. The screenshot gives no tick sequence or exact entry time.

In the saved NIFTY 50 minute archive, 1,679 regular openings from 1 January 2020 to 23 October 2026 passed the data checks. The median first-quarter-hour range was 67.30 points. The high and low were at least 100 points apart on 329 days, but only 117 candles had a body that large. On 209 days the index moved 100 points in either direction from the open.

| Entry time IST | Sessions with at least 100 points still available | Share of all openings |
|---|---:|---:|
| 09:16 | 84 | 5.0% |
| 09:17 | 57 | 3.4% |
| 09:18 | 43 | 2.6% |
| 09:20 | 35 | 2.1% |

These are hindsight ceilings for entry at that minute's open, allowing perfect choice of direction and ignoring stops. A 100-point high-to-low range may include an initial move against the eventual direction. Using that finished range for a 09:15 signal would leak future information.

## Candidate to observe

1. Observe NIFTY from 09:15:00 up to but excluding 09:16:00 IST. Require a range of at least 30 points.
2. If the upper wick occupies at least half the range and the close is in the bottom quarter, signal PE. If the lower wick occupies at least half and the close is in the top quarter, signal CE. Skip all other openings. This identifies a failed push and a move away from that extreme.
3. Take one simulated entry on the first fresh quote at 09:16. Fix the stop 10 index points against the trade and the target 100 points in its favour. Exit on the first observed breach or at the first quote from 09:30. No re-entry or averaging.
4. For a separate fast momentum experiment, use the first 15 seconds, require a body of at least 10 points occupying at least 60% of the observed range, and follow its direction. Use the same stop, target and time exit. No subminute returns were inferred from the historical bars.

The 10-point setting was chosen as a tight paper compromise. On this signal, widening from 5 to 10 caught one additional 100-point move. Going wider added no more full targets. All levels are NIFTY spot points. CE and PE label bullish and bearish directions. A simulated stop depends on data arriving and can be crossed at a worse price. There is no protective order at the broker.

## Historical results

The study compared 108 configurations. Seven entry types covered candle direction, momentum, momentum capped at a 30-point body, expansion with at least a 40-point range, long-wick rejection, fading momentum, and a close two points beyond the first minute with at least ten points of displacement. Waits were 1, 2, 3 and 5 minutes, excluding a one-minute breakout against itself. Each used stops of 5, 10, 15 and 20 points and a 100-point target.

| Rule | Trades | Full targets | Stops | Net points | Max drawdown |
|---|---:|---:|---:|---:|---:|
| Follow first minute, 10 stop | 1,679 | 30 | 1,263 | −2,950.80 | 3,306.50 |
| First-minute momentum, 10 stop | 756 | 11 | 552 | −1,001.70 | 1,527.80 |
| Two-minute expansion, 5 stop | 496 | 10 | 412 | +585.85 | 414.55 |
| First-minute rejection, 5 stop | 111 | 2 | 92 | +247.00 | 138.45 |
| First-minute rejection, 10 stop | 111 | 3 | 81 | +277.35 | 203.30 |
| First-minute rejection, 15 stop | 111 | 3 | 68 | +300.90 | 227.20 |
| First-minute rejection, 20 stop | 111 | 3 | 60 | +345.10 | 248.15 |

Net figures deduct an illustrative two index points per trade. They do not establish option returns. Time exits account for trades that hit neither level. Drawdown uses closed trades.

**The development winner failed the later check.** Ranking 2020–23 by net points with at least 100 trades and 10 each year selected two-minute expansion with a 5-point stop. It made 750.95 points in development and 27.60 in 2024–25, then lost 192.70 in 2026 through 23 October. Seven of its ten targets came in 2021. Increasing assumed costs to four points turned the overall result negative.

**Rejection was an exploratory finding.** All four one-minute rejection stops were positive in each of the three pooled periods. These were the only configurations to do so. This pattern was identified after reviewing the results, so it needs fresh validation. It had only 39 development trades and failed the initial sample-size requirement. For the 10-point stop, net results were +80.85, +42.70 and +153.80. Three individual years lost money. There were 29 profitable trades, 81 stops, 27 time exits, 3 targets and a longest losing run of 11. The bullish trades contributed 248.40 of the 277.35 net points.

- Removing the three largest wins gives **−16.65**. A one-minute delay on the same signals gives **−82.00**. Four points of round-trip friction leaves +55.35.
- Resampling calendar months 5,000 times gives a descriptive 95% interval of −2.56 to +7.78 net points per trade. It includes zero and does not compensate for searching across many rules.
- With the same 10-point stop, a 40-point target hit 23 times and produced +171.45 with a 115.70 drawdown. A 60-point target hit 10 times for +190.35. The 100-point target hit 3 times for +277.35. Moving the stop to entry after a completed minute closed at least 30 points in favour raised the last result to +297.45. These are additional exploratory comparisons. The default keeps the fixed stop.

### Two bearish openings

On 12 January 2026 the index pushed up to 25,700.95 and closed the first minute at 25,657.45. The bearish simulation entered at 25,657.50 and reached 25,557.50 in the 09:24 minute. On 18 March 2020 the signal entered at 9,084.45. The 9,094.45 stop was touched in the entry minute. A later fall of 101.40 points from entry was no longer available to that trade.

## Reproduce the study

Run from the project root with the existing local archive. Its UTC timestamps and SHA-256 were checked against the adjacent source manifest. The project calendar excludes holidays and weekends. Require valid bars at 09:15 through 09:30 inclusive. The only excluded regular opening was 13 March 2020, with consecutive flat bars. This data-quality screen is retrospective.

```sh
venv/bin/python -m backtest.nifty_opening_drive outputs/fixed-profit-36-100/nifty_minute_source.csv --naive-zone UTC
```

The output directory is `outputs/nifty-opening-drive`. The full comparison is in `comparison.json`, with separate `selected_trades.csv` and `rejection_trades.csv`. Minute columns are minutes past 09:00 IST. The available column measures favourable movement through 09:29 even after exit, solely for diagnostics.

The historical model enters at the next minute open, takes the stop first if both levels are inside a bar, accounts for opening gaps through the stop, caps favourable target gaps at the target, and uses only the opening print of 09:30 for a time exit. It cannot model intraminute slippage, spreads, option premium, taxes or order latency. [Kite historical data](https://kite.trade/docs/connect/v3/historical/) starts at one-minute resolution.

## Record and replay opening ticks

Start the recorder between 09:00 and 09:14 IST on a regular trading day with the project database and a valid Kite session available. It subscribes to [Kite full-mode NIFTY index quotes](https://kite.trade/docs/connect/v3/websocket/) and writes timestamped prices through the first 09:30 quote, even when the default rule skips. Replay those same quotes to compare faster decisions. The two commands below are separate runs.

```sh
venv/bin/python nifty_opening_drive_paper.py --record
venv/bin/python nifty_opening_drive_paper.py --replay outputs/nifty-opening-drive/ticks/*.csv --setup impulse --wait-seconds 15 --stop 10 --target 100
```

To monitor fast momentum directly, append `--setup impulse --wait-seconds 15` to the recording command. Replay accepts one file per day with timezone-aware `timestamp,price` columns. It reports gross index points at observed quotes. The recorder rejects stale prices. A missed opening, a quote over two seconds late at decision time or a pre-entry gap over five seconds disqualifies entry. A gap over five seconds while in a trade invalidates its result. Missing exits are never fabricated.

Keep results from fresh sessions separate from this study. Compare 15-, 30- and 60-second windows on the same recordings, including skip days and failed setups. Before considering any capital, measure actual option bid/ask and execution costs and verify independent broker-side protection. This recorder only observes the index.

## Uncapped paper variant, added after the timing comparison

Run the separate variant with `--trail`. It keeps the 15-second momentum entry, one trade per day and a 10-point initial stop. It has no profit target. Positions may continue past 09:30 until the first quote at or after 10:00 IST. The original fixed-target mode is still available without this flag.

| Best favourable move from entry | Active rule after the 15-second interval completes |
|---|---|
| Below 50 points | Keep the 10-point initial stop |
| 50 to below 125 points | Trail 40 points behind the best observed price |
| 125 points or more | Trail 15 points behind the best observed price |

For calls, track the highest NIFTY price and subtract the trailing distance. For puts, track the lowest price and add the distance. The stop can only tighten. A 50-point move sets the stop at +10 gross, a 100-point move at +60, a 125-point move at +110 and a 150-point move at +135. Gaps can reduce those amounts. A move just short of +50 can still reverse all the way to the initial stop.

The active stop is checked on each incoming quote. A newly observed extreme can only tighten the stop for the next interval. A price that already crossed that new level at the next boundary exits at the observed price. Bar replay uses the prior stop throughout the bar and the worse open for gaps, avoiding any favourable assumption about the order of the high and low. Historical intrabar fills at the trigger may still be optimistic. The 10:00 exit uses the opening print only.

### Exit comparison

Using the [15-second archive](https://github.com/technovusin/nifty50-historical-data/tree/main/15sec/2026), 71 sessions from 4 September through 18 December 2026 produced 31 matched momentum entries. Each result below includes two index points of assumed friction per trade. Option P&L cannot be inferred from these figures.

| Exit | 09:30 | 09:45 | 10:00 |
|---|---:|---:|---:|
| 100-point fixed target | +231.85 | +230.80 | +263.40 |
| Initial stop only, uncapped | +237.45 | +312.95 | +304.30 |
| Trail after +10, gap 15 then 10 at +60 | +104.65 | +104.65 | +104.65 |
| Trail after +50, gap 40 then 15 at +125 | +250.40 | +308.35 | +396.90 |

The staged rule was chosen after inspecting the same sample. It combines earlier protection with later tightening. The study covered 30 exit rules and three cutoffs. This is an exploratory comparison with no independent validation. The change in cutoff accounts for part of the improvement. At 10:00 the staged rule improved six trades versus the fixed target, worsened two and left 23 unchanged. Its 95% paired bootstrap interval for improvement per trade was −0.28 to +9.57 points before any adjustment for selection.

There were nine winners, 22 initial stops, seven trailing exits and two time exits. Four trades exceeded 100 gross points. All nine winners were bearish. The maximum closed-trade drawdown was 84 points and the longest losing streak was seven. Dropping the three best trades leaves −6.00. Doubling friction leaves +334.90. In a separate check of [older one-second quotes](https://github.com/anshkumar/nse-tick-data), 46 usable openings through 10:00 produced 28 trades. The staged rule earned +77.85 against +136.20 for the fixed target. Six recordings failed quality checks. Keep it in paper testing.

On 28 September the bearish trade entered at 23,021.35, saw a low of 22,856.05 and exited in the 09:41 bar at 22,871.05 for +150.30 gross. On 18 December it exited at +74.05 after reaching +114.05. A fixed target held past 09:30 would have earned +100 that day.

### Commands

Start before 09:15 on a market day with the project database and Kite session available. The paper recorder now follows the configured cutoff. The replay command accepts one timezone-aware quote file per date. A previous recording ending at 09:30 cannot establish the outcome of an open trade held beyond that point.

```sh
venv/bin/python nifty_opening_drive_paper.py --record --trail
venv/bin/python nifty_opening_drive_paper.py --replay outputs/nifty-opening-trail/control-2022/*.csv --trail
venv/bin/python -m backtest.nifty_opening_trail --bars outputs/nifty-opening-trail/data/*.csv --quotes outputs/nifty-opening-trail/control-2022/*.csv
```

The last command performs the matched study and excludes incomplete sessions across all variants. The single-rule replay only checks for gaps while the strategy is evaluating or holding a position. The raw archive and generated comparisons are local research files in the ignored outputs directory. The new flag is opt-in. No service, schedule or broker order was created.
