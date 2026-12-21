"""Record fresh NIFTY opening quotes or replay a recording. No orders or option fills."""
import argparse
import csv
import json
import logging
from dataclasses import asdict
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from queue import Empty, SimpleQueue

from strategies.nifty_opening_drive import IST, OPENING_TRAIL, SETUPS, OpeningDrive, Rule

TOKEN = 256265


def emit(**event):
    print(json.dumps(event, default=str), flush=True)


def run_session(quotes, rule):
    """Consume the complete recording even if the paper position has exited."""
    engine = None
    gross = None
    for stamp, price in quotes:
        if stamp.tzinfo is None:
            raise ValueError("Tick timestamps must include timezone")
        if engine is None:
            engine = OpeningDrive(stamp.astimezone(IST).date(), rule)
            emit(paper=True, day=engine.start.date(), rule=asdict(rule))
        previous, previous_stop = engine.done, engine.stop
        signal = engine.on_tick(stamp, price)
        if previous_stop is not None and engine.stop != previous_stop:
            emit(paper=True, time=stamp, action="MOVE_STOP", previous=previous_stop, stop=engine.stop)
        if signal:
            emit(paper=True, **asdict(signal))
            if signal.action.startswith("EXIT"):
                sign = 1 if signal.action == "EXIT_CE" else -1
                gross = sign * (signal.price - engine.entry.price)
        elif not previous and engine.done:
            emit(skipped=engine.done, time=stamp)
    if engine is None or not engine.done:
        raise ValueError("Incomplete recording or feed outage. No final result or assumed exit.")
    result = dict(day=engine.start.date(), reason=engine.done, feed_gap=engine.feed_gap,
                  gross_index_points=gross, usable=not engine.feed_gap and
                  engine.done not in ("missing_open_or_gap", "late_decision"))
    emit(**result)
    return result


def read_ticks(source):
    for row in csv.DictReader(source):
        yield datetime.fromisoformat(row["timestamp"]), Decimal(row["price"])


def fresh_tick(tick, now):
    stamp = tick.get("exchange_timestamp")
    if tick.get("instrument_token") != TOKEN or not isinstance(stamp, datetime):
        return None
    # KiteTicker decodes epoch seconds via datetime.fromtimestamp in the host zone.
    stamp = stamp.astimezone(IST)
    if stamp.date() != now.date() or stamp.time() < time(9, 15):
        return None
    if not 0 <= (now-stamp).total_seconds() <= 2:
        return None
    try:
        price = Decimal(str(tick.get("last_price")))
    except InvalidOperation:
        return None
    if price.is_finite() and price > 0:
        return stamp, price


def record_ticks(ticker, day, destination, *, cutoff=time(9, 30), now_fn=datetime.now):
    queue = SimpleQueue()
    end = datetime.combine(day, cutoff, IST)

    def subscribe(ws, response):
        ws.subscribe([TOKEN])
        ws.set_mode(ws.MODE_FULL, [TOKEN])

    ticker.on_connect = subscribe
    ticker.on_ticks = lambda ws, ticks: queue.put(ticks)
    writer = csv.writer(destination)
    writer.writerow(["timestamp", "price"])
    ticker.connect(threaded=True)
    try:
        while now_fn(IST) < end + timedelta(seconds=10):
            try:
                ticks = queue.get(timeout=1)
            except Empty:
                continue
            for tick in ticks:
                quote = fresh_tick(tick, now_fn(IST))
                if quote is None:
                    continue
                stamp, price = quote
                writer.writerow([stamp.isoformat(), price])
                destination.flush()
                yield stamp, price
                if stamp >= end:
                    return
        raise ValueError(f"No fresh {cutoff:%H:%M} quote. Recording is incomplete.")
    finally:
        ticker.close()


def monitor(rule, folder):
    from kiteconnect import KiteTicker
    from nifty_15m_env import load_nifty_environment
    load_nifty_environment()
    from market.trading_calendar import is_nse_trading_day
    from trading.user_token import fetch_user_token

    now = datetime.now(IST)
    if not time(9, 0) <= now.time() < time(9, 15) or not is_nse_trading_day(now.date()):
        raise ValueError("Start before the open, 09:00–09:14 IST on a trading day")
    kite, _ = fetch_user_token(logging.getLogger(__name__))
    ticker = KiteTicker(kite.api_key, kite.access_token)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"nifty-{now:%Y%m%d-%H%M%S}.csv"
    emit(recording=path, paper=True)
    with path.open("x", newline="") as destination:
        run_session(record_ticks(ticker, now.date(), destination, cutoff=rule.cutoff), rule)
    return path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true", help="Kite market data only")
    mode.add_argument("--replay", nargs="+", type=Path, help="One timestamp,price CSV per session")
    parser.add_argument("--folder", type=Path, default=Path("outputs/nifty-opening-drive/ticks"))
    parser.add_argument("--setup", choices=SETUPS)
    parser.add_argument("--wait-seconds", type=int)
    parser.add_argument("--stop", type=int)
    exits = parser.add_mutually_exclusive_group()
    exits.add_argument("--target", type=int, default=Rule.target)
    exits.add_argument("--trail", action="store_true",
                       help="15s momentum, 10-point initial stop, staged trail, no target, 10:00 cutoff")
    args = parser.parse_args()
    try:
        base = OPENING_TRAIL if args.trail else Rule()
        rule = Rule(args.wait_seconds if args.wait_seconds is not None else base.wait_seconds,
                    args.setup or base.setup, args.stop if args.stop is not None else base.stop,
                    None if args.trail else args.target, base.trail, base.cutoff)
        if args.record:
            monitor(rule, args.folder)
        else:
            sessions = {}
            for path in args.replay:
                with path.open(newline="") as source:
                    result = run_session(read_ticks(source), rule)
                if result["day"] in sessions:
                    raise ValueError("Duplicate session in replay")
                sessions[result["day"]] = result
            valid = [r for r in sessions.values() if r["usable"]]
            points = [r["gross_index_points"] for r in valid if r["gross_index_points"] is not None]
            emit(sessions=len(sessions), excluded=len(sessions)-len(valid), trades=len(points),
                 trailing_exits=sum(r["reason"] == "trail" for r in valid),
                 targets=sum(r["reason"] == "target" for r in valid), gross_index_points=sum(points))
    except (ValueError, OSError, KeyError, InvalidOperation) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
