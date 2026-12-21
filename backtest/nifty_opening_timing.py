"""Matched NIFTY opening study. Tick and 15-second bar runs always stay separate."""
import argparse
import csv
import json
import random
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal as D, InvalidOperation
from itertools import combinations
from pathlib import Path
from statistics import median, quantiles

from backtest.nifty_opening_drive import COST, exit_on_bars, load_days, metrics, simulate, window
from backtest.session_calendar import regular_session_closed
from nifty_opening_drive_paper import monitor, read_ticks
from strategies.nifty_opening_drive import IST, OpeningDrive, Rule, Window

WAITS = (15, 30, 60)
SETUPS = ("impulse", "rejection", "direction")


@dataclass(frozen=True)
class Observation:
    day: str
    setup: str
    seconds: int
    side: str = ""
    entry_time: str = ""
    entry: D | None = None
    exit_time: str = ""
    exit: D | None = None
    reason: str = "skip"
    gross: D = D(0)
    available: D = D(0)
    both_touched: bool = False

    @property
    def net(self):
        return self.gross - COST if self.side else D(0)


def load_quarters(paths, *, cutoff=time(9, 30)):
    groups = defaultdict(dict)
    for path in paths:
        with path.open(newline="") as source:
            for row in csv.DictReader(source):
                stamp = datetime.fromisoformat(row["Timestamp"])
                stamp = stamp.replace(tzinfo=IST) if stamp.tzinfo is None else stamp.astimezone(IST)
                if not time(9, 15) <= stamp.time() <= cutoff:
                    continue
                if int(stamp.timestamp()) != int(row["Epoch"]) or stamp.microsecond or stamp.second % 15:
                    raise ValueError(f"Misaligned timestamp at {stamp}")
                day = groups[stamp.date()]
                if stamp in day:
                    raise ValueError(f"Duplicate bar at {stamp}")
                bar = Window(*(D(row[k]) for k in ("Open", "High", "Low", "Close")))
                if not (all(p.is_finite() and p > 0 for p in vars(bar).values())
                        and bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
                    raise ValueError(f"Invalid bar at {stamp}")
                day[stamp] = bar
    return {d: [g[t] for t in sorted(g)] for d, g in sorted(groups.items())}


def bar_trade(day, bars, rule, *, signal_seconds=None):
    start = datetime.combine(day, time(9, 15), IST)
    count = (datetime.combine(day, rule.cutoff, IST) - start) // timedelta(seconds=15) + 1
    if rule.wait_seconds not in WAITS or len(bars) != count:
        raise ValueError("Expected complete 15-second bars and a supported decision time")
    n = rule.wait_seconds // 15
    if signal_seconds is not None and (signal_seconds not in WAITS or signal_seconds > rule.wait_seconds):
        raise ValueError("Signal must be available at entry")
    direction = rule.direction(window(bars, (signal_seconds or rule.wait_seconds) // 15))
    if not direction:
        return Observation(str(day), rule.setup, rule.wait_seconds)
    i, price, reason, both = exit_on_bars(bars, n, direction, rule)
    entry = bars[n].open
    available = max(direction * ((b.high if direction > 0 else b.low) - entry) for b in bars[n:-1])
    return Observation(str(day), rule.setup, rule.wait_seconds, "CE" if direction > 0 else "PE",
                       str((start+timedelta(seconds=n*15)).time()), entry,
                       str((start+timedelta(seconds=i*15)).time()), price, reason,
                       direction*(price-entry), available, both)


def checked_ticks(quotes, *, cutoff=time(9, 30)):
    """Reject a day for every wait if any portion of the common path is missing."""
    if not quotes or any(t.tzinfo is None for t, _ in quotes):
        raise ValueError("Missing tick data or timezone")
    day = quotes[0][0].astimezone(IST).date()
    start = datetime.combine(day, time(9, 15), IST)
    end = datetime.combine(day, cutoff, IST)
    result = []
    prior = None
    for t, price in quotes:
        t = t.astimezone(IST)
        if t.date() != day or (prior and t < prior):
            raise ValueError("Expected one chronological tick file per day")
        prior = t
        if t < start or (result and result[-1][0] >= end):
            continue
        if not price.is_finite() or price <= 0:
            raise ValueError("Invalid quote")
        if result and t-result[-1][0] > OpeningDrive.MAX_GAP:
            raise ValueError("Gap over five seconds")
        result.append((t, price))
    if not result or result[-1][0] < end:
        raise ValueError(f"Missing {cutoff:%H:%M} exit quote")
    if len({price for t, price in result if t < start + timedelta(minutes=1)}) < 2:
        raise ValueError("Unchanged first minute, possible stale recording")
    for seconds in (0, *WAITS, int((end-start).total_seconds())):
        boundary = start + timedelta(seconds=seconds)
        if not any(boundary <= t <= boundary+timedelta(seconds=2) for t, _ in result):
            raise ValueError(f"Missing fresh quote at {boundary.time()}")
    return day, result


def tick_trade(day, quotes, rule):
    engine = OpeningDrive(day, rule)
    for i, (stamp, price) in enumerate(quotes):
        signal = engine.on_tick(stamp, price)
        if engine.done == "no_setup":
            return Observation(str(day), rule.setup, rule.wait_seconds)
        if signal and signal.action.startswith("BUY"):
            first = i
        if signal and signal.action.startswith("EXIT"):
            entry = engine.entry
            sign = 1 if entry.action == "BUY_CE" else -1
            available = max(sign*(p-entry.price) for t, p in quotes[first:] if t < engine.end)
            return Observation(str(day), rule.setup, rule.wait_seconds, entry.action[-2:],
                               str(entry.time.time()), entry.price, str(signal.time.time()), price,
                               signal.reason, sign*(price-entry.price), available)
    raise ValueError(f"Invalid tick session on {day}")


def paired_interval(diffs):
    """Resample opening dates together, including zero for skipped days."""
    if len(diffs) < 20:
        return None
    rng = random.Random(915)
    sample = [float(d) for d in diffs]
    means = [sum(rng.choices(sample, k=len(sample)))/len(sample) for _ in range(5000)]
    cuts = quantiles(means, n=40, method="inclusive")
    return [round(cuts[i], 2) for i in (0, -1)]


def summarize(rows, *, intervals=False):
    result = {}
    for setup in SETUPS:
        groups = {n: [t for t in rows if t.setup == setup and t.seconds == n] for n in WAITS}
        out = {}
        for n, group in groups.items():
            trades = [t for t in group if t.side]
            out[n] = dict(**metrics(trades), skipped=len(group)-len(trades),
                          per_open=round(float(sum(t.net for t in group))/len(group), 3),
                          by_side={s: metrics([t for t in trades if t.side == s]) for s in ("CE", "PE")},
                          excluding_targets=float(sum(t.net for t in trades if t.reason != "target")),
                          gross_points=metrics(trades, 0)["net"], net_cost4=metrics(trades, 4)["net"],
                          median_remaining=float(median(t.available for t in trades)) if trades else None)
        out["paired"] = {}
        for a, b in combinations(WAITS, 2):
            pairs = list(zip(groups[a], groups[b], strict=True))
            differences = [x.net-y.net for x, y in pairs]
            out["paired"][f"{a}_minus_{b}"] = dict(
                mean_gap_95=paired_interval(differences) if intervals else None,
                earlier_better=sum(d > 0 for d in differences), later_better=sum(d < 0 for d in differences),
                tied=differences.count(0), both_entered=sum(bool(x.side and y.side) for x, y in pairs),
                opposite=sum(bool(x.side and y.side and x.side != y.side) for x, y in pairs),
                difference=float(sum(differences)))
        result[setup] = out
    return result


def audit(days, reference, option_days=()):
    with reference.open(newline="") as source:
        minutes, _ = load_days(source, timezone.utc)
    common = sorted(days.keys() & minutes.keys())
    gaps = {d: abs(days[d][0].open-minutes[d][0].open) for d in common}
    close = [abs(days[d][3].close-minutes[d][0].close) for d in common]
    later = [abs(days[d][i*4].open-minutes[d][i].open) for d in common for i in range(1, 16)]
    if not common:
        raise ValueError("Reference archive has no matching days")
    project = [trade for d in common if (trade := simulate(d, minutes[d], Rule(60, "impulse")))]
    return dict(overlap=len(common), unmatched=sorted(map(str, days.keys()-minutes.keys())),
                project_60s=metrics(project),
                project_60s_option_dates=metrics([t for t in project if t.day in option_days]),
                median_open_gap=float(median(gaps.values())), max_open_gap=float(max(gaps.values())),
                median_first_close_gap=float(median(close)), median_later_open_gap=float(median(later)),
                open_gap_over_stop=sum(x > 10 for x in gaps.values())), gaps


def option_audit(rows, option_path, output):
    """Use each signal's spot, never the later snapshot ATM. No subminute fill inference."""
    candles = {}
    dates = set()
    with option_path.open(newline="") as source:
        for row in csv.DictReader(source):
            if row["role"] != "nearest_weekly":
                continue
            if row["expiry"] < row["day"] or row["stamp"][:10] != row["day"]:
                raise ValueError("Invalid contract date")
            dates.add(row["day"])
            key = row["day"], row["side"], D(row["strike"]), row["stamp"][11:16]
            if key in candles:
                raise ValueError("Duplicate option candle")
            candles[key] = row
    if not dates:
        raise ValueError("No nearest-weekly data")
    matched = [r for r in rows if r.day in dates and r.setup == "impulse"]
    details = []
    missing = []
    for r in matched:
        if not r.side:
            continue
        # NIFTY chain in the project archive is spaced by 50, lower on a tie.
        lower = (r.entry // 50) * 50
        strike = lower if r.entry-lower <= 25 else lower+50
        key = r.day, r.side, strike
        a = candles.get((*key, r.entry_time[:5]))
        b = candles.get((*key, r.exit_time[:5]))
        if not a or not b or a["symbol"] != b["symbol"] or min(int(a["volume"] or 0), int(b["volume"] or 0)) <= 0:
            missing.append([r.day, r.seconds, r.side, int(strike)])
            continue
        # Even when both events land in one minute, the order of option prints is unknown.
        details.append(dict(day=r.day, seconds=r.seconds, symbol=a["symbol"], expiry=a["expiry"],
                            lot=a["lot"], snapshot=a["snapshot"], entry_time=r.entry_time,
                            entry_spot=r.entry, entry_minute_open=a["open"], entry_minute_low=a["low"],
                            entry_minute_high=a["high"], exit_bar=r.exit_time, reason=r.reason,
                            exit_minute_open=b["open"], exit_minute_low=b["low"], exit_minute_high=b["high"]))
    with output.open("w", newline="") as out:
        if details:
            writer = csv.DictWriter(out, fieldnames=list(details[0]))
            writer.writeheader()
            writer.writerows(details)
    return dates, dict(first=min(dates), last=max(dates), dates=len(dates),
                       matched_days=len({r.day for r in matched}), missing=missing,
                       observations=len(details), results={n: metrics([r for r in matched if r.seconds == n
                                                                      and r.side]) for n in WAITS},
                       median_entry_minute_range={n: float(median(v)) if (v := [
                           D(r["entry_minute_high"])-D(r["entry_minute_low"])
                           for r in details if r["seconds"] == n]) else None for n in WAITS})


def study(days, *, ticks):
    if not days:
        raise ValueError("No complete sessions")
    trade = tick_trade if ticks else bar_trade
    rows = [trade(day, data, Rule(n, setup)) for day, data in sorted(days.items())
            for setup in SETUPS for n in WAITS]
    report = dict(source="recorded_ticks" if ticks else "15s_OHLC", sessions=len(days),
                  first=str(min(days)), last=str(max(days)), stop=10, target=100, cost=COST,
                  results=summarize(rows, intervals=True))
    if len(days) >= 2:
        months = sorted({t.day[:7] for t in rows})
        report["monthly"] = {m: summarize([t for t in rows if t.day.startswith(m)]) for m in months}
    if not ticks:
        report["same_15s_signals_later_fills"] = {
            n: metrics([t for d, data in sorted(days.items())
                        if (t := bar_trade(d, data, Rule(n, "impulse"), signal_seconds=15)).side])
            for n in WAITS}
    recent = [t for t in rows if t.day > "2026-10-23"]
    if recent:
        report["after_previous_archive"] = summarize(recent)
    report["sensitivity"] = {}
    for stop, target in ((5, 100), (15, 100), (20, 100), (10, 40), (10, 60)):
        report["sensitivity"][f"sl{stop}_tp{target}"] = {
            n: metrics([t for d, data in sorted(days.items())
                        if (t := trade(d, data, Rule(n, "impulse", stop, target))).side]) for n in WAITS}
    return report, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group(required=True)
    inputs.add_argument("--record", action="store_true", help="Capture one Kite opening and compare all waits")
    inputs.add_argument("--ticks", nargs="+", type=Path)
    inputs.add_argument("--bars", nargs="+", type=Path)
    parser.add_argument("--reference", type=Path, help="Project UTC minute CSV for 15s archive audit")
    parser.add_argument("--options", type=Path, help="Project nearest-weekly option minute CSV")
    parser.add_argument("--output", type=Path, default=Path("outputs/nifty-opening-comparison"))
    args = parser.parse_args()
    days, skipped = {}, {}
    if args.record:
        if args.reference:
            parser.error("--reference applies to 15-second candles only")
        recording = monitor(Rule(15, "impulse"), args.output / "recordings")
        args.ticks = [recording]
        args.output = args.output / "daily" / recording.stem
    if args.ticks:
        if args.reference:
            parser.error("--reference applies to 15-second candles only")
        for path in args.ticks:
            try:
                with path.open(newline="") as source:
                    day, data = checked_ticks(list(read_ticks(source)))
            except (ValueError, KeyError, InvalidOperation) as exc:
                skipped[str(path)] = str(exc)
                continue
            if day in days:
                parser.error(f"Duplicate tick session {day}")
            days[day] = data
    else:
        for day, bars in load_quarters(args.bars).items():
            if len(bars) != 61:
                skipped[str(day)] = "Incomplete 15-second bars"
            else:
                days[day] = bars
    for day in list(days):
        if regular_session_closed(day):
            skipped[str(day)] = "Outside regular trading calendar"
            del days[day]
    if not days:
        parser.error(f"No valid sessions. Excluded {skipped}")
    report, rows = study(days, ticks=bool(args.ticks))
    report["excluded"] = skipped
    folder = args.output / ("ticks" if args.ticks else "bars")
    folder.mkdir(parents=True, exist_ok=True)
    option_days = set()
    if args.options:
        option_days, report["option_coverage"] = option_audit(rows, args.options, folder/"option_ranges.csv")
    if args.reference:
        report["cross_check"], gaps = audit(days, args.reference, option_days)
        aligned = {str(day) for day, diff in gaps.items() if diff <= 2}
        if aligned:
            report["open_within_two_points"] = summarize([t for t in rows if t.day in aligned])
    with (folder/"sessions.csv").open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=[*Observation.__annotations__, "net"])
        writer.writeheader()
        writer.writerows(dict(**asdict(t), net=t.net) for t in rows)
    (folder/"comparison.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    print(report["source"], report["first"], report["last"], len(days), "sessions", "excluded", skipped)
    print("setup,seconds,trades,targets,stops,time_exits,wins,net,per_open,drawdown")
    for setup in SETUPS:
        for n in WAITS:
            s = report["results"][setup][n]
            print(setup, n, *(s[k] for k in ("trades","targets","stops","time_exits","wins",
                                             "net","per_open","drawdown")), sep=",")


if __name__ == "__main__":
    main()
