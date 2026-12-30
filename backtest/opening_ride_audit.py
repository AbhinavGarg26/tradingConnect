"""Read-only Opening Ride replay. Usage: python -m backtest.opening_ride_audit OUTPUT_DIR.

Use a source/ folder with spot.csv and options.csv in nifty_opening_option_pnl
format, levels.csv (day/high/low), quotes.csv (15s quotes with IST clock),
and paper.csv (day/id/status/strategy_version and v3/v5/v6a result JSON).
A one-minute proxy never enters the 15-second performance series.
"""
import argparse
import csv
import json
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from pathlib import Path

from backtest.nifty_opening_option_pnl import constrain, price_trade, read_prices, settle
from backtest.nifty_opening_timing import Observation, load_quarters
from backtest.ride_v5 import clock, window
from backtest.session_calendar import regular_session_closed
from nifty_opening_ride_live import opening_filters
from strategies.nifty_opening_drive import OPENING_TRAIL


def read(path):
    with path.open(newline="") as f:
        return list(csv.DictReader(f))


def write(path, rows):
    with path.open("w", newline="") as f:
        writer = csv.DictWriter(f, list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)


def atm(price):
    return (price // 50 + int(price % 50 > 25)) * 50


def signal(bar, levels):
    sign = OPENING_TRAIL.direction(bar)
    if not sign:
        return 0, "no setup"
    rule = opening_filters(bar, "CE" if sign > 0 else "PE", levels)
    if rule["decision"] == "wick":
        return 0, "wick"
    if "room" not in rule:
        raise ValueError("previous session unavailable")
    return sign, "delayed" if abs(D(rule["room"])) <= 15 else "immediate"


def exit_bar(bars, start, sign, adaptive, step):
    """Keys are 15s intervals since 09:15. Completed extremes affect later bars only."""
    entry = bars[start].open
    floor, peak = D(-20 if adaptive else -10), D(0)
    i = start
    while i <= 1440:
        b = bars[i]
        if adaptive and i - start >= 2:
            floor = max(floor, D(-10))
        gain = sign * (b.open - entry)
        if i == 1440 or (i == 180 and gain <= 0):
            return i, b.open, "time"
        if i == 180:
            floor = max(floor, gain - 15)
        adverse = b.low if sign > 0 else b.high
        if sign * (adverse - entry) <= floor:
            return i, entry + sign * min(gain, floor), "stop" if floor < 0 else "trail"
        peak = max(peak, sign * ((b.high if sign > 0 else b.low) - entry))
        if peak >= 40:
            floor = max(floor, D(25), peak - 40)
        i += step if i < 180 else 4
    raise ValueError("no exit")


def confirm(quotes, bars, side):
    """V6-A requires real closes from both 15s windows at the second spot ATM."""
    if not "09:15:27" <= quotes[1, 0, "SPOT"]["last_quote"] < "09:15:30":
        raise ValueError("missing fresh second spot close")
    strike = atm(bars[1].close)
    other = "PE" if side == "CE" else "CE"
    pair = [quotes[i, strike, other] for i in (0, 1)]
    for i, q in enumerate(pair):
        if not f"09:15:{12 + 15*i}" <= q["last_quote"] < clock(i + 1):
            raise ValueError("missing fresh opposite premium")
    if pair[0]["symbol"] != pair[1]["symbol"]:
        raise ValueError("different opposite contracts")
    return strike, D(pair[1]["close"]) < D(pair[0]["close"])


def replay(day, bars, levels, quotes, opts, spots, version, step):
    row = dict(day=day, model="minute proxy" if step == 4 else "15s", version=version)
    try:
        sign, rule = signal(bars[0], levels)
        row.update(decision=rule, o=bars[0].open, h=bars[0].high, l=bars[0].low, c=bars[0].close)
        if not sign:
            return dict(row, status="skip")
        side = "CE" if sign > 0 else "PE"
        row.update(side=side)
        if version == "V6-A":
            if step != 1:
                raise ValueError("15s confirmation required")
            start = 2
            strike, accepted = confirm(quotes, bars, side)
            if not accepted:
                return dict(row, status="skip", decision="opposite premium did not weaken")
            row["decision"] = "opposite premium weakened"
        else:
            # For coarse bars, delay by one additional minute near the previous level.
            start = (step + 4) if rule == "delayed" else step
            strike = atm(bars[start].open)
        entry = bars[start].open
        end, exit_spot, reason = exit_bar(bars, start, sign, version != "V3", step)
        row.update(entry_time=clock(start), exit_bar=clock(end), reason=reason,
                   entry_index=entry, exit_index=exit_spot, index_points=sign*(exit_spot-entry))
        a = opts[day, clock(start)[:5], side, strike]
        z = opts[day, clock(end)[:5], side, strike]
        if any(a[k] != z[k] for k in ("symbol", "expiry", "lot", "tick")):
            raise ValueError("contract changed")
        if min(int(q["volume"] or 0) for q in (a, z)) <= 0:
            raise ValueError("untraded minute")
        qty, tick = int(a["lot"]), D(a["tick"])
        if step == 4:
            # Same-bar stop time unknown. Hold time value constant at minute open.
            buy = a["open"]
            sell = constrain(z["open"] + D(".5") * sign * (exit_spot-bars[end].open), z, tick)
            row["pricing"] = "minute open + bounded stop estimate"
            # Alternate: execute an intrabar exit at the following observed minute open.
            later = end if exit_spot == bars[end].open else end+4
            alt = opts.get((day, clock(later)[:5], side, strike))
            if alt and alt["symbol"] == a["symbol"] and int(alt["volume"] or 0) > 0:
                row["next_open_net"] = settle(buy, alt["open"], qty, D(1), tick)["net"]
        elif quotes:
            # Same convention as ride_v6: execute intrabar stops at next 15s open.
            finish = end if exit_spot == bars[end].open else end+1
            first, last = (quotes[i, strike, side] for i in (start, finish))
            if any(q["symbol"] != a["symbol"] or int(q["lot"]) != qty for q in (first, last)):
                raise ValueError("quote identity mismatch")
            buy, sell = D(first["open"]), D(last["open"])
            row.update(pricing="15s option opens", exit_mark_time=clock(finish))
        else:
            obs = Observation(day, "impulse", 15*start, side, clock(start), entry,
                              clock(end), exit_spot, reason, sign*(exit_spot-entry))
            marks = price_trade(obs, opts, spots)
            buy, sell = marks["entry_mark"], marks["exit_mark"]
            row["pricing"] = "15s index + estimated minute premiums"
        base = settle(buy, sell, qty, D(1), tick)
        stress = settle(buy, sell, qty, D(2), tick)
        return dict(row, status="priced", symbol=a["symbol"], quantity=qty,
                    entry_mark=buy, exit_mark=sell, gross=base["gross"],
                    slippage=base["slippage"], charges=base["charges"],
                    net=base["net"], stress_net=stress["net"])
    except (KeyError, ValueError) as e:
        return dict(row, status="unavailable", note=str(e))


def summary(rows):
    priced = [r for r in rows if r["status"] == "priced"]
    values = [r["net"] for r in priced]
    total = peak = dd = D(0)
    for pnl in values:
        total += pnl
        peak = max(peak, total)
        dd = max(dd, peak-total)
    return dict(sessions=len(rows), trades=len(values), skips=sum(r["status"]=="skip" for r in rows),
                missing=sum(r["status"]=="unavailable" for r in rows),
                wins=sum(p > 0 for p in values), net=total if values else None,
                stress=sum(r["stress_net"] for r in priced) if values else None,
                drawdown=dd if values else None, without_best=total-max(values) if len(values)>1 else None)


def run(root, quarters):
    source = root/"source"
    spots = read_prices(source/"spot.csv", False)
    opts = read_prices(source/"options.csv", True)
    levels = {date.fromisoformat(r["day"]): (D(r["high"]),D(r["low"])) for r in read(source/"levels.csv")}
    paper = {r["day"]: r for r in read(source/"paper.csv")}
    history = load_quarters(quarters.glob("*.csv"), cutoff=OPENING_TRAIL.cutoff)
    quotes, fine = {}, {}
    for q in read(source/"quotes.csv"):
        day = q["day"]
        fine.setdefault(day, {})
        quotes.setdefault(day, {})
        if q["quality"] != "ok" or int(q["dropped"]):
            continue
        now = datetime.strptime(q["clock"], "%H:%M:%S")
        i = (now.hour*3600+now.minute*60+now.second-33300)//15
        if clock(i) != q["clock"]:
            raise ValueError("misaligned 15s quote")
        if q["side"] == "SPOT":
            quotes[day][i, 0, "SPOT"] = q
            fine[day][i] = window(q)
        else:
            quotes[day][i, D(q["strike"]), q["side"]] = q
    for d, data in history.items():
        if len(data) == 181 and str(d) not in fine:
            fine[str(d)] = dict(enumerate(data))
    rows, agreement = [], []
    for day in sorted(set(d for d, _ in spots)):
        d = date.fromisoformat(day)
        if regular_session_closed(d):
            continue
        prev = d-timedelta(days=1)
        while regular_session_closed(prev):
            prev -= timedelta(days=1)
        prior = (prev, *levels[prev]) if prev in levels else None
        mins = {i:window(spots[day,clock(i)[:5]]) for i in range(0,1500,4)}
        recorded = paper.get(day, {})
        if all(i in fine.get(day, {}) for i in range(4)):
            first = merged = fine[day][0]
            for i in range(1, 4):
                merged = merged.merge(fine[day][i])
            def action(bar):
                return {-1:"PE", 0:"skip", 1:"CE"}[signal(bar, prior)[0]]
            agreement.append(dict(day=day, opening_15s=action(first),
                                  minute_same_feed=action(merged), minute_archive=action(mins[0]),
                                  open_difference=first.open-mins[0].open))
        for step in (1,4):
            bars = mins if step == 4 else {**fine.get(day,{}), **{i:b for i,b in mins.items() if i>=180}}
            for version in ("V3","V5","V6-A"):
                if version == "V6-A" and (step == 4 or day not in quotes):
                    continue
                row = replay(day,bars,prior,quotes.get(day,{}),opts,spots,version,step)
                if step == 1 and day not in fine:
                    row["note"] = "missing 15s opening"
                row.update(run_id=recorded.get("id"), run_status=recorded.get("status"))
                saved = json.loads(recorded.get(version.lower().replace("-","")) or "{}")
                if step == 1 and saved:
                    row["recorded_status"] = saved["status"]
                    if saved["status"] == "closed":
                        row["recorded_paper_gross"] = (D(saved["exit"])-D(saved["entry"]))*saved["quantity"]
                rows.append(row)
    write(root/"replay.csv", rows)
    write(root/"signal_comparison.csv", agreement)
    stats = []
    for model,version in dict.fromkeys((r["model"],r["version"]) for r in rows):
        selected = [r for r in rows if (r["model"],r["version"]) == (model,version)]
        stats.append(dict(model=model,version=version,**summary(selected)))
        print(stats[-1])
    write(root/"summary.csv", stats)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder",type=Path)
    parser.add_argument("--quarters",type=Path,default=Path("outputs/nifty-opening-trail/data"))
    args = parser.parse_args()
    run(args.folder,args.quarters)
