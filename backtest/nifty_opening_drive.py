"""Compare opening rules with completed minutes only. Never synthesize intraminute ticks."""
import argparse
import csv
import json
import random
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from statistics import mean, median, quantiles

from backtest.session_calendar import regular_session_closed
from strategies.nifty_opening_drive import IST, SETUPS, Rule, Window

COST = 2  # Illustrative round-trip friction in index points.
STOPS = (5, 10, 15, 20)
WAITS = (1, 2, 3, 5)
PERIODS = {"development": (2020, 2023), "validation": (2024, 2025), "holdout": (2026, 2026)}


def load_days(source, naive_zone):
    grouped = defaultdict(dict)
    for row in csv.DictReader(source):
        stamp = datetime.fromisoformat(row["date"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=naive_zone)
        stamp = stamp.astimezone(IST)
        if not time(9, 15) <= stamp.time() <= time(9, 30):
            continue
        minutes = grouped[stamp.date()]
        if stamp.second or stamp.microsecond or stamp.minute in minutes:
            raise ValueError(f"Duplicate or misaligned bar at {stamp}")
        bar = Window(*(Decimal(row[k]) for k in ("open", "high", "low", "close")))
        if not (all(v.is_finite() and v > 0 for v in vars(bar).values())
                and bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
            raise ValueError(f"Invalid OHLC at {stamp}")
        minutes[stamp.minute] = bar
    days, skipped = {}, {}
    if not grouped:
        raise ValueError("No opening bars found")
    day = min(grouped)
    while day <= max(grouped):
        minutes = grouped.get(day, {})
        if not regular_session_closed(day):
            if len(minutes) != 16:
                skipped[str(day)] = "missing minute(s)"
            elif any(all(minutes[j].high == minutes[j].low for j in range(i, i+3))
                     for i in range(15, 29)):
                skipped[str(day)] = "three or more consecutive flat bars"
            else:
                days[day] = [minutes[i] for i in range(15, 31)]
        day += timedelta(days=1)
    return days, skipped


def window(bars, n):
    result = bars[0]
    for bar in bars[1:n]:
        result = result.merge(bar)
    return result


@dataclass(frozen=True)
class Trade:
    day: str
    side: str
    entry_minute: int
    entry: Decimal
    exit_minute: int
    exit: Decimal
    reason: str
    both_touched: bool
    gross: Decimal
    available: Decimal


def simulate(day, bars, rule, *, lock=False, delayed=False):
    if rule.trail or rule.cutoff != time(9, 30):
        raise ValueError("Opening trails and extended exits require the 15-second replay")
    n, seconds = divmod(rule.wait_seconds, 60)
    if seconds:
        raise ValueError("Subminute timing requires actual ticks")
    direction = rule.direction(window(bars, n), bars[0])
    if not direction:
        return None
    if delayed:
        n += 1  # Keep the original signal, deliberately fill a minute later.
    i, price, reason, both = exit_on_bars(bars[:16], n, direction, rule, lock=lock)
    entry = bars[n].open
    # Diagnostic only. This includes moves after an earlier stop, never used for entry.
    available = max(direction * ((b.high if direction > 0 else b.low) - entry) for b in bars[n:15])
    return Trade(str(day), "CE" if direction > 0 else "PE", 15+n, entry, 15+i, price,
                 reason, both, direction * (price - entry), available)


def exit_on_bars(bars, n, direction, rule, *, lock=False):
    """The last bar supplies only the timed exit open. Earlier bars test both levels."""
    entry = bars[n].open
    stop = entry - direction * rule.stop
    initial_stop = stop
    target = None if rule.target is None else entry + direction * rule.target
    if lock and rule.trail:
        raise ValueError("Cannot combine breakeven and trailing models")
    for i in range(n, len(bars)):
        bar = bars[i]
        adverse, favorable = (bar.low, bar.high) if direction > 0 else (bar.high, bar.low)
        both = False
        if i == len(bars) - 1:
            price, reason = bar.open, "time"
        elif direction * (bar.open - stop) <= 0:
            price, reason = bar.open, "stop"
        elif target is not None and direction * (bar.open - target) >= 0:
            price, reason = target, "target"
        elif direction * (adverse - stop) <= 0:
            price, reason = stop, "stop"
            both = target is not None and direction * (favorable - target) >= 0
        elif target is not None and direction * (favorable - target) >= 0:
            price, reason = target, "target"
        else:
            if rule.trail:
                stop = rule.trail.update(entry, direction, stop, favorable)
            if lock and direction * (bar.close - entry) >= 30:
                stop = entry  # Effective next bar, never retroactively.
            continue
        if reason == "stop" and rule.trail and stop != initial_stop:
            reason = "trail"
        return i, price, reason, both


def metrics(trades, cost=COST):
    net = [float(t.gross) - cost for t in trades]
    equity = peak = drawdown = streak = longest = 0
    for p in net:
        equity += p
        peak = max(peak, equity)
        drawdown = max(drawdown, peak-equity)
        streak = streak + 1 if p < 0 else 0
        longest = max(longest, streak)
    losses = -sum(p for p in net if p < 0)
    return dict(trades=len(net), wins=sum(p > 0 for p in net),
                targets=sum(t.reason == "target" for t in trades),
                stops=sum(t.reason == "stop" for t in trades),
                trailing_exits=sum(t.reason == "trail" for t in trades),
                time_exits=sum(t.reason == "time" for t in trades),
                both_touched=sum(t.both_touched for t in trades),
                available100=sum(t.available >= 100 for t in trades),
                net=round(equity, 2), average=round(mean(net), 3) if net else None,
                profit_factor=round(sum(p for p in net if p > 0) / losses, 3) if losses else None,
                drawdown=round(drawdown, 2), longest_loss_streak=longest)


def breakdown(trades):
    return {name: metrics([t for t in trades if start <= int(t.day[:4]) <= end])
            for name, (start, end) in PERIODS.items()}


def evaluate(days, rule, **options):
    return [t for day, bars in days.items() if (t := simulate(day, bars, rule, **options))]


def opportunities(days):
    bars15 = [window(b, 15) for b in days.values()]
    return dict(sessions=len(days), median_range=float(median(b.high-b.low for b in bars15)),
                range100=sum(b.high-b.low >= 100 for b in bars15),
                body100=sum(abs(b.close-b.open) >= 100 for b in bars15),
                from_open100=sum(max(b.high-b.open, b.open-b.low) >= 100 for b in bars15),
                remaining100={n: sum(max(max(b.high for b in bars[n:15])-bars[n].open,
                                         bars[n].open-min(b.low for b in bars[n:15])) >= 100
                                    for bars in days.values()) for n in WAITS})


def grid():
    for setup in SETUPS:
        for n in WAITS:
            if setup == "breakout" and n == 1:
                continue
            for stop in STOPS:
                yield Rule(n*60, setup, stop)


def select_rule(days):
    # Select exclusively on the first four years, giving each session equal weight.
    development = {d: b for d, b in days.items() if 2020 <= d.year <= 2023}
    candidates = []
    for rule in grid():
        trades = evaluate(development, rule)
        if len(trades) >= 100 and all(sum(t.day.startswith(str(y)) for t in trades) >= 10
                                      for y in range(2020, 2024)):
            stats = metrics(trades)
            candidates.append((stats["net"], -stats["drawdown"], rule))
    if not candidates:
        raise ValueError("Need 2020–23 history with at least 100 trades and 10 in each year")
    return max(candidates, key=lambda x: x[:2])[2]


def bootstrap_months(days, trades):
    """Descriptive only. Does not correct for testing multiple configurations."""
    months = {str(day)[:7]: [0.0, 0] for day in days}
    for trade in trades:
        m = months[trade.day[:7]]
        m[0] += float(trade.gross) - COST
        m[1] += 1
    rng = random.Random(915)
    values = list(months.values())
    means = []
    for _ in range(5000):
        sample = rng.choices(values, k=len(values))
        count = sum(n for _, n in sample)
        if count:
            means.append(sum(p for p, _ in sample)/count)
    if len(means) < 2:
        return None
    cuts = quantiles(means, n=40, method="inclusive")
    return [round(cuts[i], 2) for i in (0, -1)]


def diagnostics(days, rule, path):
    trades = evaluate(days, rule)
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=Trade.__annotations__)
        writer.writeheader()
        writer.writerows(map(asdict, trades))
    report = dict(rule=asdict(rule), all=metrics(trades), **breakdown(trades),
                  bootstrap_mean_95=bootstrap_months(days, trades),
                  without_top_three=metrics(sorted(trades, key=lambda t: t.gross)[:-3])["net"],
                  delayed_one_minute=metrics(evaluate(days, rule, delayed=True)))
    report["yearly"] = {y: metrics([t for t in trades if t.day.startswith(str(y))])
                        for y in sorted({d.year for d in days})}
    report["sides"] = {side: metrics([t for t in trades if t.side == side]) for side in ("CE", "PE")}
    report["costs"] = {cost: metrics(trades, cost) for cost in (0, 2, 4)}
    report["exits"] = {}
    for target in (40, 60, 100):
        for lock in (False, True):
            group = evaluate(days, replace(rule, target=target), lock=lock)
            report["exits"][f"{target}_lock{lock}"] = dict(all=metrics(group), **breakdown(group))
    return report


def research(days, output):
    if not days or min(days).year < 2020 or max(days).year > 2026:
        raise ValueError("Expected study data in 2020–26")
    leader = select_rule(days)
    output.mkdir(parents=True, exist_ok=True)
    report = dict(first=str(min(days)), last=str(max(days)), round_trip_points=COST,
                  opportunities=opportunities(days), grid={})
    for rule in grid():
        trades = evaluate(days, rule)
        key = f"{rule.setup}_{rule.wait_seconds//60}m_sl{rule.stop}"
        report["grid"][key] = dict(all=metrics(trades), **breakdown(trades))
    report["development_leader"] = diagnostics(days, leader, output/"selected_trades.csv")
    report["exploratory_rejection"] = diagnostics(days, Rule(), output/"rejection_trades.csv")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_path", type=Path)
    parser.add_argument("--naive-zone", required=True, choices=["UTC", "IST"])
    parser.add_argument("--output", type=Path, default=Path("outputs/nifty-opening-drive"))
    args = parser.parse_args()
    with args.csv_path.open(newline="") as source:
        days, skipped = load_days(source, timezone.utc if args.naive_zone == "UTC" else IST)
    report = research(days, args.output)
    report["excluded"] = skipped
    (args.output/"comparison.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    print(json.dumps({k: v for k, v in report.items() if k != "grid"}, indent=2))


if __name__ == "__main__":
    main()
