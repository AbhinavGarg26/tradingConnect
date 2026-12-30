"""Opening Ride. V3/V5/V6-A paper mode, separate legacy explicit live path."""
import argparse
import logging
import time as timer
from datetime import datetime, time, timedelta
from decimal import Decimal
from queue import Empty, SimpleQueue

from nifty_noise_area_live import Executor, Journal, NoiseSignal
from nifty_opening_drive_paper import TOKEN, fresh_tick
from strategies.nifty_opening_drive import IST, OPENING_TRAIL, OpeningDrive

KEY, VERSION = "nifty_opening_ride", "opening_ride_v1"


def previous_levels(factory, day):
    """Read only completed prior sessions. Daily snapshots use UTC-naive times."""
    from sqlalchemy import text
    with factory() as db:
        db.execute(text("SET LOCAL statement_timeout = '1500ms'"))
        row = db.execute(text("""
            SELECT (captured_at + interval '5 hours 30 minutes')::date, high_price, low_price
            FROM market_snapshots WHERE symbol='NIFTY 50' AND timeframe='1d'
            AND captured_at < :cutoff ORDER BY captured_at DESC LIMIT 1
        """), {"cutoff": datetime.combine(day,time.min)-timedelta(hours=5,minutes=30)}).first()
        if not row or not 0 < row[2] < row[1] or (day-row[0]).days > 10:
            return None
        from market.trading_calendar import is_nse_trading_day
        if any(is_nse_trading_day(row[0]+timedelta(days=i),db) for i in range(1,(day-row[0]).days)):
            return None
        return tuple(row)


def opening_filters(window, side, levels):
    """Use the completed opening window and the previous session only."""
    span = window.high-window.low
    wick = window.high-window.close if side=="CE" else window.close-window.low
    result = dict(side=side,
                  wick_pct=str(round(100*wick/span,4)), close=str(window.close))
    if levels:
        day,high,low = levels
        room = high-window.close if side=="CE" else window.close-low
        result.update(previous=str(day), high=str(high), low=str(low), room=str(room))
    if wick*4 > span:
        result["decision"]="wick"
    elif not levels:
        result["decision"]="unavailable"
    elif 0 <= room <= 40:
        result["decision"]="level"
    else:
        result["decision"]="accept"
    return result


def shadow_v2(window, side, levels):
    return dict(opening_filters(window,side,levels),version="opening_ride_v2",mode="paper")


class RideJournal(Journal):
    shadow = None
    key, version, order_tag = KEY, VERSION, "NIFTYRIDE15"
    parameters = dict(plan="late15floor25", wait=15, stop=10, lock_at=40, floor=25,
                      trail_at=50, distance=40, checkpoint="10:00", buffer=15, end="15:15", lots=1)

    def record_stop(self, stop):
        from trading.strategy_records import StrategyTrade
        with self.factory() as db:
            trade = db.get(StrategyTrade, self.trade_id, with_for_update=True)
            if trade.initial_stop is None:
                trade.initial_stop = stop
                if self.mode == "paper" and self.shadow:
                    from trading.strategy_records import StrategyRun
                    run = db.get(StrategyRun, self.run_id)
                    run.configuration = {**run.configuration, "paper_v2": self.shadow}
            trade.current_stop = stop
        self.event("MOVE_STOP", stop=stop)


class PaperQuotes:
    """Expose only read-only quotes to paper execution. Keep the raw market evidence."""
    def __init__(self, kite, journal):
        self.source = kite.quote
        self.journal = journal

    def quote(self, symbols):
        data = self.source(symbols)
        row = data.get(symbols[0]) or {}
        now = datetime.now(IST)
        stamp = row.get("timestamp")
        if not isinstance(stamp, datetime):
            raise RuntimeError("Option quote has no exchange timestamp")
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=IST)
        if not -2 <= (now-stamp).total_seconds() <= 5:
            raise RuntimeError("Stale option quote")
        depth = row.get("depth") or {}
        self.journal.event("OPTION_QUOTE", symbol=symbols[0], quote_time=stamp, received=now,
                           ltp=row.get("last_price"), last_trade=row.get("last_trade_time"),
                           bid=(depth.get("buy") or [{}])[0].get("price"),
                           ask=(depth.get("sell") or [{}])[0].get("price"))
        return data


class RideExecutor(Executor):
    key, stop_tag, single_lot = KEY, "NIFTYRIDE15SL", True


class Ride:
    def __init__(self, day):
        self.opening = OpeningDrive(day, OPENING_TRAIL)
        self.position = self.pending = self.done = self.stop = None
        self.checkpoint = False
        self.peak = Decimal(0)

    def confirm_entry(self):
        self.position, self.pending = self.pending, None

    def confirm_exit(self):
        self.position = None

    def reject(self):
        self.done = "rejected"

    def tick(self, stamp, price):
        if self.done:
            return
        if not self.position:
            signal = self.opening.on_tick(stamp, price)
            self.done = self.opening.done
            if not signal:
                return
            self.pending = signal.action[-2:]
            self.entry, self.stop, self.bucket = price, signal.stop, 1
            self.sign = 1 if self.pending == "CE" else -1
            w = self.opening.window
            return NoiseSignal(signal.action, stamp, price, "opening_impulse", w.high, w.low)
        seconds = int((stamp-self.opening.start).total_seconds())
        bucket = seconds//15 if seconds < 2700 else 180+(seconds-2700)//60
        s = self.sign
        gain = s*(price-self.entry)
        floor = s*(self.stop-self.entry)
        if bucket != self.bucket:
            self.bucket = bucket
            if self.peak >= 40:
                floor = max(floor, 25)
            if self.peak >= 50:
                floor = max(floor, self.peak-40)
        if seconds >= 21600:
            self.done = "time"
        elif seconds >= 2700 and not self.checkpoint:
            self.checkpoint = True
            if gain <= 0:
                self.done = "time"
            else:
                floor = max(floor, gain-15)
        self.stop = self.entry+s*floor
        if not self.done and gain <= floor:
            self.done = "stop" if floor < 0 else "trail"
        self.peak = max(self.peak, gain)
        if self.done:
            return NoiseSignal("EXIT_"+self.position, stamp, price, self.done)


class DelayedPaper:
    """V3 uses the first streamed contract update after each delayed spot signal."""
    def __init__(self, day, side, *, wait=75, adaptive=False):
        self.engine = Ride(day)
        self.adaptive = adaptive
        self.fixed_strike = None
        self.tighten = None
        self.side = side
        self.due = self.engine.opening.start + timedelta(seconds=wait)
        self.deadline = self.due + timedelta(seconds=3)
        self.token = self.last = self.pending = None
        self.data = dict(mode="paper", version="opening_ride_v5" if adaptive else "opening_ride_v3", status="waiting", side=side)

    def step(self, stamp, price):
        e = self.engine
        if self.tighten and stamp >= self.tighten:
            # Tightening may never undo a pre-existing profit lock.
            e.stop = e.entry + e.sign*max(-10, e.sign*(e.stop-e.entry))
            self.tighten = None
        return e.tick(stamp, price)

    def fail(self, reason):
        self.data = dict(self.data, status="unavailable", reason=reason)
        self.deadline = None

    def update(self, ticks, now, contracts, *, ws=None, pairs=None):
        if not self.deadline or now < self.due:
            return
        if now > self.deadline:
            self.fail("stale or missing stream")
            return
        for t in ticks:
            stamp = t.get("exchange_timestamp")
            if not stamp or not t.get("last_price"):
                continue
            stamp = stamp.astimezone(IST)
            if stamp < self.due or not 0 <= (now-stamp).total_seconds() <= 2:
                continue
            price = Decimal(str(t["last_price"]))
            if not price.is_finite() or price <= 0:
                continue
            token = t.get("instrument_token")
            e = self.engine
            if token == TOKEN and not e.done:
                if self.last and stamp < self.last:
                    continue
                self.last = stamp
                if not self.token:
                    strike = self.fixed_strike or (int(price//50)*50 + (50 if price%50 > 25 else 0))
                    match = next(((k,c) for k,c in contracts.items()
                                  if c["side"]==self.side and c["strike"]==strike),None)
                    if not match and ws is not None and pairs:
                        # Use the existing instrument master and socket, never an HTTP quote.
                        item = pairs.get(strike, {}).get(self.side)
                        if item:
                            ids = [item["instrument_token"]]
                            ws.subscribe(ids)
                            ws.set_mode(ws.MODE_FULL, ids)
                            match = ids[0], dict(symbol=item["tradingsymbol"], lot=item["lot_size"])
                    if not match:
                        self.fail("ATM outside available strikes")
                        return
                    self.token,c = match
                    e.position,e.sign,e.entry = self.side,1 if self.side=="CE" else -1,price
                    e.bucket = (stamp-e.opening.start) // timedelta(seconds=15)
                    e.stop = price-e.sign*(20 if self.adaptive else 10)
                    if self.adaptive:
                        self.tighten = stamp + timedelta(seconds=30)
                    self.data = dict(self.data,symbol=c["symbol"],quantity=c["lot"],
                                     entry_index=str(price),entry_signal=stamp.isoformat())
                    self.pending = ("entry",stamp)
                    self.deadline = now+timedelta(seconds=2)
                elif self.step(stamp, price):
                    if self.pending:
                        self.fail("exit before entry quote")
                        return
                    self.pending = ("exit",stamp)
                    self.deadline = now+timedelta(seconds=2)
                    self.data = dict(self.data,exit_index=str(price),exit_signal=stamp.isoformat(),reason=e.done)
                elif not self.pending:
                    self.deadline = now+timedelta(seconds=6)
            elif token == self.token and self.pending and stamp >= self.pending[1]:
                traded = t.get("last_trade_time")
                if traded and not 0 <= (now-traded.astimezone(IST)).total_seconds() <= 2:
                    continue
                leg = self.pending[0]
                self.pending = None
                self.data = dict(self.data, **{leg:str(price),leg+"_time":stamp.isoformat()},
                                 status="open" if leg=="entry" else "closed")
                if traded:
                    self.data = dict(self.data, **{leg+"_trade_time":traded.astimezone(IST).isoformat()})
                self.deadline = now+timedelta(seconds=6) if leg=="entry" else None
                if not self.deadline:
                    return


def save_shadow(factory, journal, data):
    from trading.strategy_records import StrategyRun
    with factory() as db:
        row = db.get(StrategyRun, journal.run_id, with_for_update=True)
        if row.mode != "paper" or row.strategy_key != KEY:
            raise ValueError("Expected Opening Ride paper run")
        row.configuration = {**row.configuration, "paper_v3":data}


def legacy_run(kite, uid, factory, day, live, journal):
    from kiteconnect import KiteTicker
    from trading.reference_live_execution import fresh_price
    levels = None
    if not live:
        try:
            levels = previous_levels(factory,day)
        except Exception:
            logging.exception("V2 levels unavailable. V1 unchanged.")
    instruments = kite.instruments("NFO")
    ticker = KiteTicker(kite.api_key, kite.access_token)
    queue = SimpleQueue()

    def subscribe(ws, response):
        ws.subscribe([TOKEN])
        ws.set_mode(ws.MODE_FULL, [TOKEN])

    ticker.on_connect = subscribe
    recorder = None
    try:
        from market.opening_quotes import Recorder
        recorder = Recorder(instruments, day, factory)
        recorder.launch()
    except Exception:
        recorder = None
        logging.exception("Opening research unavailable")
    delayed = None
    saved = None
    def flush_shadow():
        nonlocal saved
        if delayed and delayed.data is not saved:
            snapshot = delayed.data
            try:
                save_shadow(factory, journal, snapshot)
            except Exception:
                logging.exception("V3 result write failed")
                return
            saved = snapshot

    def dispatch(ws, ticks):
        spot = [t for t in ticks if t.get("instrument_token") == TOKEN]
        if spot and not engine.done:
            queue.put(spot)
        if delayed and delayed.deadline:
            try:
                delayed.update(ticks, datetime.now(IST), recorder.tokens if recorder else {},
                               ws=ws, pairs=recorder.pairs if recorder else None)
                if recorder and delayed.token:
                    recorder.retain = delayed.token
            except Exception:
                delayed.fail("invalid market data")
                logging.exception("V3 data error")
        if recorder and not recorder.disabled:
            try:
                if recorder.finished.is_set():
                    recorder.detach(ws)
                else:
                    recorder.receive(ws, ticks, datetime.now(IST))
            except Exception:
                recorder.disabled = True
                logging.exception("Research subscription disabled")
    ticker.on_ticks = dispatch
    engine = Ride(day)
    executor = RideExecutor(kite if live else PaperQuotes(kite, journal), instruments, journal, uid, live)
    last = beat = None
    try:
        ticker.connect(threaded=True)
        while not engine.done:
            now = datetime.now(IST)
            flush_shadow()
            if not beat or now-beat >= timedelta(seconds=10):
                journal.heartbeat()
                beat = now
            if executor.synchronize(engine):
                timer.sleep(0.5)
                continue
            if engine.done:
                break
            if not engine.position and now > engine.opening.decision+timedelta(seconds=3):
                raise RuntimeError("Missing fresh opening data")
            if engine.position and now-last > timedelta(seconds=6):
                price = fresh_price(kite, "NSE:NIFTY 50", now, max_age_seconds=5)
                executor.exit(NoiseSignal("EXIT_"+engine.position, now, price, "feed_gap"), engine)
                engine.done = "feed_gap"
                break
            try:
                batch = queue.get(timeout=0.5)
            except Empty:
                continue
            for tick in batch:
                quote = fresh_tick(tick, datetime.now(IST))
                if not quote or (last and quote[0] < last):
                    continue
                last, price = quote
                old = engine.stop
                signal = engine.tick(last, price)
                if signal and signal.action.startswith("EXIT"):
                    executor.exit(signal, engine)
                elif signal:
                    if not live:
                        try:
                            journal.shadow = shadow_v2(engine.opening.window, signal.action[-2:], levels)
                            if (journal.shadow["decision"] in ("accept","level")
                                    and abs(Decimal(journal.shadow["room"])) <= 15):
                                delayed = DelayedPaper(day,signal.action[-2:])
                        except Exception:
                            logging.exception("V2 comparison unavailable")
                    executor.enter(signal, engine)
                if executor.position and old != engine.stop:
                    journal.record_stop(engine.stop)
                if engine.done:
                    break
        journal.event("SESSION_END", reason=engine.done)
        if engine.done in ("missing_open_or_gap", "late_decision"):
            raise RuntimeError("Opening feed incomplete")
        journal.finish("completed")
        # A delayed paper trade can outlast both V1 and the 30-minute recording.
        while delayed and delayed.deadline:
            deadline = delayed.deadline
            if deadline and datetime.now(IST) > deadline and delayed.deadline == deadline:
                delayed.fail("stream timeout")
            flush_shadow()
            timer.sleep(.25)
        for attempt in range(3):
            flush_shadow()
            if not delayed or saved is delayed.data:
                break
            timer.sleep(1)
        if delayed and saved is not delayed.data:
            raise RuntimeError("V3 paper result could not be saved")
        if recorder and not recorder.disabled:
            recorder.finished.wait(max(0, (recorder.end-datetime.now(IST)).total_seconds()+8))
    except BaseException as exc:
        journal.event("RECONCILE_REQUIRED", reason=type(exc).__name__)
        journal.finish("failed", str(exc)[:1000])
        raise
    finally:
        ticker.close()


class PairJournal(Journal):
    key, version = KEY, "opening_ride_v3_v5_v6a"
    parameters = dict(versions=["v3","v5","v6a"], v6a_wait=30, wait=15, delay=75, v3_stop=10,
                      v5_stop=20, tighten_after=30, tight_stop=10, reentry=False, lots=1)

    def save_pair(self, data):
        from trading.strategy_records import StrategyRun
        with self.factory() as db:
            row = db.get(StrategyRun, self.run_id, with_for_update=True)
            if (row.mode != "paper" or row.strategy_key != KEY or row.user_id != self.user_id
                    or row.strategy_version != self.version or row.status != "running"):
                raise RuntimeError("Paper pair ownership changed")
            row.configuration = {**row.configuration, **data}


class PaperPair:
    """One common entry, two single-use exits. No broker or socket access."""
    def __init__(self, day, levels):
        self.day, self.levels = day, levels
        self.opening = OpeningDrive(day, OPENING_TRAIL)
        self.legs = {}
        self.result = {}
        self.decision = None

    def finish(self, reason, status="unavailable"):
        self.result = {key:dict(version="opening_ride_"+key[-2:],mode="paper",
                                status=status,reason=reason) for key in ("paper_v3","paper_v5")}

    def update(self, ticks, now, contracts):
        if self.result:
            return
        if not self.legs:
            for i,t in enumerate(ticks):
                q = fresh_tick(t,now)
                if not q or (self.opening.last and q[0]<self.opening.last):
                    continue
                signal = self.opening.on_tick(*q)
                if self.opening.done:
                    self.finish(self.opening.done,"skipped" if self.opening.done=="no_setup" else "unavailable")
                    return
                if signal:
                    side = signal.action[-2:]
                    rule = opening_filters(self.opening.window,side,self.levels)
                    if rule["decision"] == "wick":
                        self.finish("wick","skipped")
                        return
                    if "room" not in rule:
                        self.finish("previous levels unavailable")
                        return
                    wait = 75 if abs(Decimal(rule["room"])) <= 15 else 15
                    self.decision = "delayed" if wait==75 else "immediate"
                    self.legs = {k:DelayedPaper(self.day,side,wait=wait,adaptive=k=="paper_v5")
                                 for k in ("paper_v3","paper_v5")}
                    ticks = ticks[i:]
                    break
        for leg in self.legs.values():
            leg.update(ticks,now,contracts)
        self.expire(now)

    def expire(self,now):
        if self.result:
            return
        if not self.legs and now>self.opening.decision+timedelta(seconds=3):
            self.finish("opening stream timeout")
        for leg in self.legs.values():
            if leg.deadline and now>leg.deadline:
                leg.fail("stream timeout")

    def snapshot(self):
        if self.result:
            return self.result
        return {k:dict(leg.data,decision=self.decision) for k,leg in self.legs.items()}

    def done(self):
        return bool(self.result or (self.legs and all(not leg.deadline for leg in self.legs.values())))


class PaperTrio(PaperPair):
    """V6-A compares completed opposite-option closes at the second window's ATM."""
    def __init__(self, day, levels):
        super().__init__(day, levels)
        self.closes = {}
        self.v6 = None
        self.cut = self.opening.start + timedelta(seconds=30)

    def observe(self, ticks, now, contracts):
        for t in ticks:
            token, stamp = t.get("instrument_token"), t.get("exchange_timestamp")
            if not stamp or (token != TOKEN and token not in contracts):
                continue
            stamp = stamp.astimezone(IST)
            if not self.opening.start <= stamp < self.cut or not 0 <= (now-stamp).total_seconds() <= 2:
                continue
            p = Decimal(str(t.get("last_price") or 0))
            if not p.is_finite() or p <= 0:
                continue
            key = (token, int(stamp >= self.cut-timedelta(seconds=15)))
            if key not in self.closes or stamp >= self.closes[key][0]:
                self.closes[key] = stamp,p

    def confirm(self, contracts):
        leg = self.v6
        spot = self.closes.get((TOKEN,1))
        if not spot or spot[0] < self.cut-timedelta(seconds=3):
            return leg.fail("missing second spot close")
        p = spot[1]
        strike = int(p//50)*50 + (50 if p%50 > 25 else 0)
        opposite = next((k for k,c in contracts.items() if c["side"] in ("CE","PE")
                         and c["side"] != leg.side and c["strike"] == strike),None)
        prices = []
        for i in (0,1):
            mark = self.closes.get((opposite,i))
            if not mark or mark[0] < self.cut-timedelta(seconds=18-15*i):
                return leg.fail("missing or stale opposite premium")
            prices.append(mark[1])
        leg.fixed_strike = strike
        leg.data.update(strike=strike, opposite=contracts[opposite]["symbol"],
                        first_close=str(prices[0]), second_close=str(prices[1]))
        if prices[1] >= prices[0]:
            leg.data.update(status="skipped",reason="opposite premium did not weaken")
            leg.deadline = None

    def update(self, ticks, now, contracts):
        if self.v6 is None or self.v6.fixed_strike is None and self.v6.deadline:
            self.observe(ticks,now,contracts)
        super().update(ticks,now,contracts)
        if self.legs and self.v6 is None:
            self.v6 = DelayedPaper(self.day,self.legs["paper_v3"].side,wait=30,adaptive=True)
            self.v6.data.update(version="opening_ride_v6a",decision="opposite premium")
        if self.v6 and self.v6.deadline and now >= self.cut:
            if self.v6.fixed_strike is None:
                self.confirm(contracts)
            self.v6.update(ticks,now,contracts)
        self.expire(now)

    def expire(self, now):
        super().expire(now)
        if self.v6 and self.v6.deadline and now > self.v6.deadline:
            self.v6.fail("stream timeout")

    def snapshot(self):
        data = super().snapshot()
        if self.result:
            data = dict(data,paper_v6a=dict(data["paper_v5"],version="opening_ride_v6a"))
        elif self.v6:
            data["paper_v6a"] = dict(self.v6.data)
        return data

    def done(self):
        return bool(super().done() and (self.result or (self.v6 and not self.v6.deadline)))

    def retained(self):
        legs = list(self.legs.values()) + ([self.v6] if self.v6 else [])
        return frozenset(x.token for x in legs if x.token and x.deadline)


def run(kite, uid, factory, day, live, journal):
    if live:
        return legacy_run(kite,uid,factory,day,True,journal)
    from kiteconnect import KiteTicker
    from market.opening_quotes import Recorder
    from queue import Queue, Full
    from threading import Event
    if journal.mode!="paper" or journal.version!=PairJournal.version:
        raise RuntimeError("Expected V3/V5 paper journal")
    pair = PaperTrio(day,previous_levels(factory,day))
    recorder = Recorder(kite.instruments("NFO"),day,factory)
    ticker = KiteTicker(kite.api_key,kite.access_token)
    inbox,overflow,complete = Queue(maxsize=512),Event(),Event()

    def connect(ws,response):
        ws.subscribe([TOKEN])
        ws.set_mode(ws.MODE_FULL,[TOKEN])

    def dispatch(ws,ticks):
        now = datetime.now(IST)
        if not recorder.disabled:
            if recorder.finished.is_set():
                recorder.detach(ws)
            else:
                recorder.receive(ws,ticks,now)
        if not complete.is_set():
            try:
                inbox.put_nowait((now,ticks))
            except Full:
                overflow.set()

    ticker.on_connect,ticker.on_ticks = connect,dispatch
    saved = beat = None
    recorder.launch()
    try:
        ticker.connect(threaded=True)
        while not pair.done():
            now = datetime.now(IST)
            if not beat or now-beat >= timedelta(seconds=10):
                journal.heartbeat()
                beat = now
            if overflow.is_set():
                raise RuntimeError("Paper stream queue overflow")
            try:
                received,ticks = inbox.get(timeout=.25)
            except Empty:
                pair.expire(datetime.now(IST))
            else:
                pair.update(ticks,received,recorder.tokens)
                recorder.retain = pair.retained()
            data = pair.snapshot()
            if data and data!=saved:
                for attempt in range(3):
                    try:
                        journal.save_pair(data)
                        saved = data
                        break
                    except Exception:
                        if attempt==2:
                            raise
                        timer.sleep(.1)
        complete.set()
        failures = [v["reason"] for v in saved.values() if v["status"]=="unavailable"]
        journal.finish("failed" if failures else "completed",", ".join(failures) or None)
        # The recorder seals its final 15s bucket 47 seconds after 09:45.
        recorder.finished.wait(max(0,(recorder.end-datetime.now(IST)).total_seconds()+60))
    finally:
        ticker.close()


def main():
    from trading.database import get_db
    from trading.user_token import connect_strategy_session
    from trading.service_runtime import ServiceRuntimeMonitor
    from market.trading_calendar import is_nse_trading_day
    parser = argparse.ArgumentParser()
    parser.add_argument("--user-id", type=int, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    now = datetime.now(IST)
    with get_db() as db:
        session = is_nse_trading_day(now.date(), db)
    if args.check:
        print(KEY, PairJournal.version if not args.live else VERSION, "orders disabled",
              RideJournal.parameters if args.live else PairJournal.parameters)
        return
    if not session or not time(9) <= now.time() < time(9,15):
        return
    journal = (RideJournal if args.live else PairJournal)(get_db, args.user_id, now.date(), args.live)
    try:
        logger = logging.getLogger(KEY)
        monitor = ServiceRuntimeMonitor(KEY, logger)
        monitor.user_id = args.user_id
        def waiting():
            journal.heartbeat()
            # The regular token alerts start after this strategy's cutoff.
            monitor.alert_if_kite_token_is_required("Opening Ride pre-open login")

        kite, uid = connect_strategy_session(logger, args.user_id, on_wait=waiting,
            deadline=datetime.combine(now.date(), time(9, 14, 25), IST))
        run(kite, uid, get_db, now.date(), args.live, journal)
    except BaseException as exc:
        journal.finish("failed", type(exc).__name__ + ": " + str(exc)[:300])
        raise


if __name__ == "__main__":
    main()
