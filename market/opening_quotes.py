"""Research-only 15s exchange-time bars on Opening Ride's existing socket."""
import json
import logging
from datetime import datetime, time, timedelta
from queue import Queue, Empty, Full
from threading import Thread, Event
from zoneinfo import ZoneInfo

from sqlalchemy import text

IST = ZoneInfo("Asia/Kolkata")
SPOT = 256265
log = logging.getLogger(__name__)
INSERT = text("""INSERT INTO nifty_opening_quotes_15s
 SELECT * FROM jsonb_populate_recordset(NULL::nifty_opening_quotes_15s, CAST(:rows AS jsonb))
 ON CONFLICT (session_date,bar_start,instrument_token) DO UPDATE SET
   open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
   bid=excluded.bid, ask=excluded.ask, bid_qty=excluded.bid_qty, ask_qty=excluded.ask_qty,
   cumulative_volume=excluded.cumulative_volume, oi=excluded.oi, last_trade=excluded.last_trade,
   first_quote=excluded.first_quote, last_quote=excluded.last_quote, received_at=excluded.received_at,
   updates=excluded.updates, dropped=excluded.dropped, quality=excluded.quality
 WHERE nifty_opening_quotes_15s.quality <> 'ok'
   AND excluded.updates > nifty_opening_quotes_15s.updates
   AND excluded.symbol = nifty_opening_quotes_15s.symbol""")


def chain(master, day):
    rows = [r for r in master if r.get("name") == "NIFTY" and r.get("exchange") == "NFO"
            and r.get("instrument_type") in ("CE", "PE") and r.get("expiry") and r["expiry"] >= day]
    expiry = min(r["expiry"] for r in rows)
    pairs = {}
    for r in rows:
        if r["expiry"] == expiry:
            pairs.setdefault(r["strike"], {})[r["instrument_type"]] = r
    return {k: v for k, v in pairs.items() if len(v) == 2}


def select(pairs, price):
    strikes = sorted(pairs)
    atm = min(strikes, key=lambda k: (abs(k-price), k))
    i = strikes.index(atm)
    if i < 2 or i+2 >= len(strikes):
        raise ValueError("Missing opening strikes")
    chosen = {SPOT: dict(symbol="NIFTY 50", side="SPOT")}
    for strike in strikes[i-2:i+3]:
        for side, r in pairs[strike].items():
            chosen[r["instrument_token"]] = dict(symbol=r["tradingsymbol"], side=side,
                expiry=r["expiry"], strike=strike, lot=r["lot_size"])
    if len(chosen) != 11:
        raise ValueError("Missing option pairs")
    return atm, chosen


class Recorder:
    def __init__(self, master, day, factory):
        self.start = datetime.combine(day, time(9, 15), IST)
        self.end = self.start + timedelta(minutes=30)
        self.pairs = chain(master, day)
        self.factory = factory
        self.queue = Queue(maxsize=512)
        self.rows = {}
        self.tokens = {}
        # Keep only the 120 x 11 aggregates. Backlogged ticks can improve an
        # earlier minute without retaining a session of raw packets.
        self.dirty = set()
        self.late = set()
        self.overflows = {}
        self.pending = {}
        self.drops = self.base = self.saved = 0
        self.finished = Event()
        self.disabled = False
        self.retain = None

    def launch(self):
        Thread(target=self.worker, name="opening-quotes", daemon=True).start()

    def receive(self, ws, ticks, now):
        # Called after routing the spot price to the strategy. No DB or HTTP here.
        if self.disabled or self.finished.is_set():
            return
        if now >= self.end + timedelta(seconds=2):
            self.detach(ws)
            return
        if now < self.start:
            return
        if not self.tokens:
            for t in ticks:
                stamp = t.get("exchange_timestamp")
                if (t.get("instrument_token") == SPOT and stamp and t.get("last_price", 0)>0
                        and self.start <= stamp.astimezone(IST) <= now
                        and now-stamp.astimezone(IST) <= timedelta(seconds=2)):
                    self.atm, self.tokens = select(self.pairs, t["last_price"])
                    ids = [k for k in self.tokens if k != SPOT]
                    ws.subscribe(ids)
                    ws.set_mode(ws.MODE_FULL, ids)
                    break
        if self.tokens:
            try:
                self.queue.put_nowait((now, ticks))
            except Full:
                self.drops += 1

    def detach(self, ws):
        self.disabled = True
        if self.tokens:
            keep = self.retain if isinstance(self.retain, frozenset) else {self.retain}
            ws.unsubscribe([k for k in self.tokens if k != SPOT and k not in keep])

    def add(self, now, tick):
        token = tick.get("instrument_token")
        stamp = tick.get("exchange_timestamp")
        price = tick.get("last_price")
        if token not in self.tokens or not stamp or not price or price <= 0:
            return
        stamp = stamp.astimezone(IST)
        i = (stamp-self.start)//timedelta(seconds=15)
        if not 0 <= i < 120 or stamp > now:
            return
        key = (i,token)
        if (now-stamp).total_seconds() > 2 or i < self.base:
            self.late.add(key)
        if i < self.base:
            self.dirty.add(key)
        r = self.rows.setdefault((i,token), dict(open=price, high=price, low=price,
                                 first_quote=stamp, updates=0))
        if stamp < r["first_quote"]:
            r.update(first_quote=stamp,open=price)
        if stamp < r.get("last_quote", stamp):
            r.update(high=max(price,r["high"]),low=min(price,r["low"]),updates=r["updates"]+1)
            return
        depth = tick.get("depth") or {}
        bid, ask = [(depth.get(k) or [{}])[0] for k in ("buy","sell")]
        trade = tick.get("last_trade_time")
        r.update(close=price, high=max(r["high"],price), low=min(r["low"],price),
                 updates=r["updates"]+1, last_quote=stamp, received_at=now,
                 bid=bid.get("price") or None, ask=ask.get("price") or None,
                 bid_qty=bid.get("quantity"), ask_qty=ask.get("quantity"),
                 oi=tick.get("oi"), cumulative_volume=tick.get("volume_traded"),
                 last_trade=trade.astimezone(IST) if trade else None)

    def render(self, i, token):
        start = self.start + timedelta(seconds=15*i)
        key = i,token
        r = self.rows.get(key, {"updates":0})
        dropped = self.overflows.get(i,0)
        if not r["updates"]:
            quality = "missing"
        elif dropped:
            quality = "overflow"
        elif (r["first_quote"]-start).total_seconds()>3 or (r["last_quote"]-start).total_seconds()<12:
            quality = "partial"
        elif token != SPOT and (not r["bid"] or not r["ask"] or r["bid"]>r["ask"]):
            quality = "no_book"
        elif key in self.late:
            quality = "late"
        else:
            quality = "ok"
        return dict(**self.tokens[token], **r, session_date=start.date(), bar_start=start,
                    instrument_token=token, opening_atm=self.atm, quality=quality, dropped=dropped)

    def batch(self):
        indexes = range(self.base,self.base+4)
        for i in indexes:
            self.overflows[i] = self.drops
        rows = [self.render(i,token) for i in indexes for token in self.tokens]
        self.base += 4
        self.drops = 0
        return rows

    def flush(self, rows):
        for row in rows:
            self.pending[row["bar_start"],row["instrument_token"]] = row
        for key in self.dirty:
            row = self.render(*key)
            self.pending[row["bar_start"],row["instrument_token"]] = row
        self.dirty.clear()
        # Bound database work even after an outage. Retain failed batches for
        # the next scheduled write, never fetch missing prices from the broker.
        while self.pending:
            keys = sorted(self.pending)[:132]
            batch = [self.pending[k] for k in keys]
            try:
                with self.factory() as db:
                    db.execute(text("SET LOCAL statement_timeout = '2s'"))
                    db.execute(INSERT, {"rows":json.dumps(batch,default=str)})
            except Exception:
                log.exception("Opening research write deferred (%d rows)",len(self.pending))
                return
            self.saved += len(keys)
            for k in keys:
                del self.pending[k]

    def worker(self):
        try:
            while self.base < 120:
                try:
                    now, ticks = self.queue.get(timeout=.25)
                    for tick in ticks:
                        self.add(now,tick)
                except Empty:
                    now = datetime.now(IST)
                if now >= self.start+timedelta(seconds=self.base*15+62):
                    if not self.tokens:
                        if now >= self.end:
                            log.error("No opening spot for research capture")
                            return
                        continue
                    self.flush(self.batch())
            for delay in (0.25, 1, 2):
                if not self.pending:
                    break
                self.finished.wait(delay)
                self.flush([])
            missing = 120*len(self.tokens)-len(self.rows)
            log.warning("Opening research finished: %d writes, %d missing bars, %d delayed bars, %d unsaved",
                        self.saved,missing,len(self.late),len(self.pending))
        except Exception:
            log.exception("Research capture stopped")
        finally:
            self.finished.set()
