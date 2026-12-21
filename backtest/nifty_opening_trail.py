"""Compare exits with identical NIFTY signals. Keep the older sampled quotes separate."""
import argparse
import csv
import json
from dataclasses import asdict
from datetime import time
from pathlib import Path

from backtest.nifty_opening_drive import metrics
from backtest.nifty_opening_timing import (
    WAITS, bar_trade, checked_ticks, load_quarters, paired_interval, tick_trade,
)
from backtest.session_calendar import regular_session_closed
from nifty_opening_drive_paper import read_ticks
from strategies.nifty_opening_drive import OPENING_TRAIL, Rule, Trail

CUTOFFS = {time(9, 30): 61, time(9, 45): 121, time(10): 181}


def plans():
    yield "fixed100", 100, None
    yield "uncapped", None, None
    for arm in (10, 20, 30):
        for gap in (15, 25, 35):
            for tight in (gap, 10):
                label = f"arm{arm}_gap{gap}" + ("_tight10" if tight != gap else "")
                yield label, None, Trail(arm, gap, 60, tight)
    # Follow-up test: allow the first push to develop before locking profits.
    for arm in (50, 75, 100):
        for gap in (20, 30, 40):
            yield f"late{arm}_gap{gap}", None, Trail(arm, gap, max(100, arm+25), 15)
    # Exploratory combination of early activation and delayed tightening.
    yield "staged", None, OPENING_TRAIL.trail


def compare(days, *, seconds=15, cutoff=time(9, 30), ticks=False):
    scenarios = {}
    for label, target, trail in plans():
        rule = Rule(seconds, "impulse", 10, target, trail, cutoff)
        rows = []
        for day, data in sorted(days.items()):
            trade = tick_trade(day, data, rule) if ticks else bar_trade(day, data[:CUTOFFS[cutoff]], rule)
            if trade.side:
                rows.append(trade)
        scenarios[label] = rows
    return scenarios


def summary(trades):
    stats = metrics(trades)
    return dict(**stats, net_cost4=metrics(trades, 4)["net"],
                over100=sum(t.gross > 100 for t in trades),
                best=float(max((t.gross for t in trades), default=0)),
                without_best_three=round(float(sum(sorted(t.net for t in trades)[:-3])), 2),
                net_calls=metrics([t for t in trades if t.side == "CE"])["net"],
                net_puts=metrics([t for t in trades if t.side == "PE"])["net"])


def detail(scenarios):
    results = {}
    reference = scenarios["fixed100"]
    for name, rows in scenarios.items():
        changes = []
        for t, ref in zip(rows, reference, strict=True):
            if (t.day, t.side, t.entry) != (ref.day, ref.side, ref.entry):
                raise ValueError("Entry sets differ")
            changes.append(t.net-ref.net)
        results[name] = dict(all=summary(rows),
                             sep_oct=summary([t for t in rows if t.day < "2026-11-01"]),
                             nov_dec=summary([t for t in rows if t.day >= "2026-11-01"]),
                             improved=sum(x > 0 for x in changes), worse=sum(x < 0 for x in changes),
                             unchanged=changes.count(0), mean_change_95=paired_interval(changes))
    return results


def study(paths, output, recordings=None):
    raw = load_quarters(paths, cutoff=time(10))
    days = {day: bars for day, bars in raw.items() if len(bars) == 181 and not regular_session_closed(day)}
    if not days:
        raise ValueError("Need complete 15-second candles from 09:15 through 10:00 IST")
    output.mkdir(parents=True, exist_ok=True)
    report = dict(days=len(days), first=str(min(days)), last=str(max(days)),
                  excluded=[str(d) for d in raw if d not in days], exits={})
    for cutoff in CUTOFFS:
        key = cutoff.strftime("%H%M")
        scenarios = compare(days, cutoff=cutoff)
        report["exits"][key] = detail(scenarios)
        with (output/f"trades_{key}.csv").open("w", newline="") as out:
            writer = csv.DictWriter(out, fieldnames=["plan", "day", "seconds", "side", "entry_time",
                                    "entry", "exit_time", "exit", "reason", "gross", "net"])
            writer.writeheader()
            for plan, rows in scenarios.items():
                for t in rows:
                    values = dict(plan=plan, net=t.net, **asdict(t))
                    writer.writerow({k: values[k] for k in writer.fieldnames})
    report["other_waits"] = {
        c.strftime("%H%M"): {n: {k: summary(v) for k, v in compare(days, seconds=n, cutoff=c).items()}
                            for n in WAITS[1:]} for c in CUTOFFS}
    if recordings:
        ticks, excluded = {}, {}
        for path in recordings:
            try:
                with path.open(newline="") as source:
                    day, data = checked_ticks(list(read_ticks(source)), cutoff=time(10))
            except ValueError as error:
                excluded[path.name] = str(error)
                continue
            if day in ticks:
                raise ValueError(f"Duplicate session {day}")
            if not regular_session_closed(day):
                ticks[day] = data
        if not ticks:
            raise ValueError("No complete 09:15–10:00 quote sessions")
        report["quotes"] = dict(days=len(ticks), excluded=excluded,
                                results={c.strftime("%H%M"): {k: summary(v) for k, v in
                                         compare(ticks, ticks=True, cutoff=c).items()} for c in CUTOFFS})
    (output/"comparison.json").write_text(json.dumps(report, indent=2, allow_nan=False))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bars", type=Path, nargs="+", required=True)
    parser.add_argument("--quotes", type=Path, nargs="+")
    parser.add_argument("--output", type=Path, default=Path("outputs/nifty-opening-trail"))
    args = parser.parse_args()
    report = study(args.bars, args.output, args.quotes)
    print(report["days"], "sessions", report["first"], report["last"])
    print("rule,net_0930,wins,max_drawdown,sep_oct,nov_dec,net_0945,net_1000,older_quotes")
    for name, stats in report["exits"]["0930"].items():
        older = report["quotes"]["results"]["1000"][name]["net"] if args.quotes else ""
        print(name, stats["all"]["net"], stats["all"]["wins"], stats["all"]["drawdown"],
              stats["sep_oct"]["net"], stats["nov_dec"]["net"],
              report["exits"]["0945"][name]["all"]["net"],
              report["exits"]["1000"][name]["all"]["net"], older, sep=",")


if __name__ == "__main__":
    main()
