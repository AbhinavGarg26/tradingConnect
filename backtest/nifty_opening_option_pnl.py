"""Retrospective option-mark estimates for the opening trail. Never an order or fill feed."""
from __future__ import annotations

import argparse
import csv
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D, ROUND_HALF_UP
from pathlib import Path

from backtest.nifty_opening_timing import bar_trade, load_quarters
from backtest.session_calendar import regular_session_closed
from strategies.nifty_opening_drive import IST, OPENING_TRAIL

ZERO = D(0)
PAISA = D(".01")
BASE_SLIP = D("1.00")


def rounded(price, step=PAISA):
    return (price / step).quantize(D(1), rounding=ROUND_HALF_UP) * step


def costs(buy, sell, qty):
    """Zerodha resident retail NSE option rates for Nov–Dec 2026, premium turnover."""
    if qty <= 0 or min(buy, sell) <= 0:
        raise ValueError("Expected positive quantity and premiums")
    turnover = (buy + sell) * qty
    brokerage = D(40)
    exchange = turnover * D(".0003553")
    sebi = turnover * D(".000001")
    items = dict(brokerage=brokerage, exchange=exchange, sebi=sebi,
                 stt=sell * qty * D(".0015"), stamp=buy * qty * D(".00003"),
                 gst=(brokerage + exchange + sebi) * D(".18"))
    return {k: rounded(v) for k, v in items.items()}


def settle(entry, exit_price, quantity, slip, tick):
    if not slip.is_finite() or slip < 0 or tick <= 0 or slip % tick:
        raise ValueError("Slippage must be nonnegative and tick aligned")
    buy, sell = entry + slip, exit_price - slip
    fees = costs(buy, sell, quantity)
    total = sum(fees.values())
    gross = (exit_price - entry) * quantity
    slippage = 2 * slip * quantity
    return dict(buy=buy, sell=sell, gross=gross, slippage=slippage, **fees,
                charges=total, net=gross-slippage-total)


def read_prices(path, options):
    result = {}
    with path.open(newline="") as source:
        for row in csv.DictReader(source):
            if options:
                if row["role"] != "nearest_weekly":
                    continue
                stamp = datetime.fromisoformat(row["stamp"])
                if stamp.date().isoformat() != row["day"] or row["expiry"] < row["day"]:
                    raise ValueError("Invalid contract date")
                key = row["day"], stamp.strftime("%H:%M"), row["side"], D(row["strike"])
            else:
                stamp = datetime.fromisoformat(row["date"])
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                stamp = stamp.astimezone(IST)
                key = stamp.date().isoformat(), stamp.strftime("%H:%M")
            if stamp.second or stamp.microsecond or key in result:
                raise ValueError(f"Duplicate or misaligned minute {key}")
            for name in ("open", "low", "high", "close"):
                row[name] = D(row[name])
            if not (0 < row["low"] <= min(row["open"], row["close"]) <=
                    max(row["open"], row["close"]) <= row["high"]):
                raise ValueError(f"Invalid OHLC {key}")
            result[key] = row
    return result


def constrain(value, option, tick):
    return rounded(max(option["low"], min(option["high"], value)), tick)


def mark(option, spot, index_price, seconds, delta, tick, anchor="blend"):
    """Revalue minute endpoints at event spot, then interpolate the remaining time component."""
    start = option["open"] + delta * (index_price-spot["open"])
    end = option["close"] + delta * (index_price-spot["close"])
    weight = {"blend": D(seconds)/60, "open": ZERO, "close": D(1)}[anchor]
    raw = start + weight*(end-start)
    return constrain(raw, option, tick), not option["low"] <= raw <= option["high"]


def price_trade(trade, options, spots, *, delta_abs=D(".50"), anchor="blend"):
    # Pick using the traded index, never the later snapshot's chosen ATM.
    lower = trade.entry // 50 * 50
    strike = lower if trade.entry-lower <= 25 else lower + 50
    delta = delta_abs if trade.side == "CE" else -delta_abs
    def lookup(clock):
        key = trade.day, clock[:5]
        opt = options[(*key, trade.side, strike)]
        if int(opt["volume"] or 0) <= 0:
            raise ValueError("No volume in option minute")
        return opt, spots[key]
    a, sa = lookup(trade.entry_time)
    b, sb = lookup(trade.exit_time)
    if any(a[k] != b[k] for k in ("symbol", "expiry", "lot", "tick")):
        raise ValueError("Contract changed before exit")
    tick, lot = D(a["tick"]), int(a["lot"])
    entry, clipped = mark(a, sa, trade.entry, int(trade.entry_time[-2:]), delta, tick, anchor)
    if trade.reason == "time":
        exit_price, clipped_exit = b["open"], False
    elif trade.exit_time == trade.entry_time:
        # A stop inside the entry interval is later than entry. Hold time value constant.
        raw = entry + delta*(trade.exit-trade.entry)
        exit_price = constrain(raw, b, tick)
        clipped_exit = not b["low"] <= raw <= b["high"]
    else:
        exit_price, clipped_exit = mark(b, sb, trade.exit, int(trade.exit_time[-2:]), delta, tick, anchor)
    return dict(day=trade.day, status="Estimated", symbol=a["symbol"], expiry=a["expiry"],
                strike=strike, side=trade.side, quantity=lot, tick=tick, snapshot=a["snapshot"],
                reason=trade.reason, entry_time=trade.entry_time, exit_bar=trade.exit_time,
                entry_index=trade.entry, exit_index=trade.exit, index_points=trade.gross,
                entry_low=a["low"], entry_high=a["high"], exit_low=b["low"], exit_high=b["high"],
                entry_mark=entry, exit_mark=exit_price, clipped=clipped or clipped_exit)


def build(bars, options, spots, *, slip=BASE_SLIP, delta_abs=D(".50"), anchor="blend"):
    dates = {k[0] for k in options}
    rows = []
    running = ZERO
    for day, candles in sorted(bars.items()):
        if regular_session_closed(day):
            continue
        if len(candles) != 181:
            raise ValueError(f"Incomplete index day {day}")
        trade = bar_trade(day, candles, OPENING_TRAIL)
        info = dict(day=str(day), covered=str(day) in dates)
        if not trade.side:
            info.update(status="No trade", net=ZERO)
        elif not info["covered"]:
            info.update(status="No option data", side=trade.side, index_points=trade.gross)
        else:
            try:
                price = price_trade(trade, options, spots, delta_abs=delta_abs, anchor=anchor)
            except (KeyError, ValueError) as exc:
                info.update(status="Unpriced", error=str(exc))
            else:
                info.update(price)
                info.update(settle(price["entry_mark"], price["exit_mark"], price["quantity"],
                                   slip, price["tick"]))
                running += info["net"]
        if info["covered"]:
            info["cumulative"] = running
        rows.append(info)
    return rows


def summary(rows):
    priced = [r for r in rows if r["status"] == "Estimated"]
    totals = {k: sum((r[k] for r in priced), ZERO) for k in (
        "gross", "slippage", "brokerage", "exchange", "sebi", "stt", "stamp", "gst", "charges", "net")}
    return dict(**totals, sessions=sum(r["covered"] for r in rows), trades=len(priced),
                wins=sum(r["net"] > 0 for r in priced),
                skipped=sum(r["covered"] and r["status"] == "No trade" for r in rows),
                unpriced=sum(r["status"] in ("No option data", "Unpriced") for r in rows),
                excluding_best=totals["net"]-max((r["net"] for r in priced), default=ZERO))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--bars", type=Path, nargs="+", required=True)
    p.add_argument("--options", type=Path, required=True)
    p.add_argument("--spot", type=Path, required=True)
    p.add_argument("--output", type=Path, default=Path("outputs/nifty-option-pnl"))
    args = p.parse_args()
    options = read_prices(args.options, True)
    spots = read_prices(args.spot, False)
    bars = load_quarters(args.bars, cutoff=OPENING_TRAIL.cutoff)
    rows = build(bars, options, spots)
    if not any(r["status"] == "Estimated" for r in rows):
        p.error("No matching contracts and signals")
    scenarios = {}
    views = {}
    for slip in map(D, ("0", ".50", "1", "1.50", "2", "3")):
        scenario = build(bars, options, spots, slip=slip)
        key = f"{slip:.2f}"
        scenarios[key] = summary(scenario)
        views[key] = dict(summary=scenarios[key], days=[r for r in scenario if r["covered"]])
    sensitivity = {name: summary(build(bars, options, spots, delta_abs=D(d), anchor=anchor))
                   for name, d, anchor in (("delta40", ".40", "blend"), ("delta60", ".60", "blend"),
                                           ("open_only", ".50", "open"), ("close_only", ".50", "close"))}
    report = dict(summary=summary(rows), slippage=scenarios, sensitivity=sensitivity, days=rows)
    args.output.mkdir(parents=True, exist_ok=True)
    template = Path(__file__).with_suffix(".html").read_text()
    payload = json.dumps(dict(views=views, sensitivity=sensitivity), default=str).replace("<", "\\u003c")
    (args.output/"NIFTY-daywise-PnL.html").write_text(template.replace("__DATA__", payload))
    (args.output/"daywise.json").write_text(json.dumps(report, default=str, indent=2))
    with (args.output/"daywise.csv").open("w", newline="") as f:
        fields = list(dict.fromkeys(["day", "status", "symbol", "expiry", "quantity", "buy", "sell",
                                     "gross", "slippage", "charges", "net", "cumulative",
                                     *(k for r in rows for k in r)]))
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    print(json.dumps(report["summary"], default=str))
    for r in rows:
        if r["covered"]:
            print(*(r.get(k, "-") for k in ("day", "symbol", "entry_mark", "exit_mark", "buy", "sell",
                                           "gross", "slippage", "charges", "net", "cumulative", "clipped")))
    print({k: str(v["net"]) for k, v in {**scenarios, **sensitivity}.items()})


if __name__ == "__main__":
    main()
