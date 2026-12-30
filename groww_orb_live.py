"""Frozen Groww ORB intraday option runner; paper by default, live is explicit.

Signals are generated exclusively from completed NIFTY one-minute candles.  A
live entry is one nearest-expiry ATM lot and is rejected unless the shared
risk/guardian gate is healthy; a broker-held option stop is installed before
the runner continues.  This replaces the old day-end replay only for intraday
execution -- the replay remains the independent paper-evidence source.
"""
from __future__ import annotations
import argparse
import logging
import signal
import time
from datetime import datetime, timedelta, timezone, time as clock_time
from decimal import Decimal
from zoneinfo import ZoneInfo

from market.kite_orders import place_protected_market_order, rejected_mis_entry
from market.candle_polling import ClosedCandlePoller, is_rate_limit
from strategies.groww_orb_intraday import GrowwOrbIntraday
from trading.funds_fallback import (ConfirmedInsufficientFunds, placement_refusal, record_fallback,
                                    rejected_funds, verify_flat)
from trading.strategy_records import StrategyRun, StrategyTrade, StrategyEvent

IST = ZoneInfo("Asia/Kolkata")
KEY, VERSION, TAG = "groww_orb", "v1-intraday-protected", "GROWWORB"
FINAL = {"COMPLETE", "REJECTED", "CANCELLED"}
# Zerodha accepts MIS exits only through 15:26 IST.  The timestamp of a
# completed 1-minute candle is its opening minute, so 15:23 is handled around
# 15:24 and leaves two minutes to cancel the protective stop and fill the exit.
MIS_EXIT_START = clock_time(15, 23)
log = logging.getLogger(__name__)


def completed_minute_rows(kite, token, today, *, after=None, now=None):
    """Return strictly completed, chronological one-minute NIFTY candles."""
    now = now or datetime.now(IST)
    end = now.replace(second=0, microsecond=0)
    start = datetime.combine(today, clock_time(9, 15), IST)
    if after:
        start = after + timedelta(minutes=1)
    if end <= start:
        return []
    rows = kite.historical_data(token, start, end, "minute", continuous=False, oi=False)
    result = []
    for row in rows:
        stamp = row["date"].astimezone(IST) if row["date"].tzinfo else row["date"].replace(tzinfo=IST)
        if stamp < start or stamp >= end:
            continue
        result.append({"date": stamp, **{k: row[k] for k in ("open", "high", "low", "close")}})
    return sorted(result, key=lambda row: row["date"])


def available_atm_option(instruments, today, side, spot, unavailable_symbols=()):
    """Choose the closest free strike in the nearest eligible expiry.

    A position or pending order belonging to somebody else must never be
    adopted by this strategy.  If ATM is occupied, the next closest strike is
    still a valid one-lot ORB entry and lets the signal proceed safely.
    """
    unavailable = set(unavailable_symbols)
    choices = [item for item in instruments if item.get("name") == "NIFTY"
               and item.get("instrument_type") == side and item.get("expiry") is not None
               and item["expiry"] >= today]
    if not choices:
        raise ValueError("No current NIFTY option contract available")
    expiry = min(item["expiry"] for item in choices)
    nearest_expiry = [item for item in choices if item["expiry"] == expiry]
    ranked = sorted(nearest_expiry, key=lambda item: (
        abs(Decimal(str(item["strike"])) - Decimal(str(spot))),
        Decimal(str(item["strike"])),
    ))
    contract = next((item for item in ranked if item["tradingsymbol"] not in unavailable), None)
    if contract is None:
        raise RuntimeError("Every listed contract in the nearest expiry is already in use; refusing entry")
    return contract


class Journal:
    def __init__(self, user_id, today, live):
        from trading.database import get_db
        self.user_id, self.today, self.live, self.trade_id = user_id, today, live, None
        self.trade_number = 0
        now = datetime.now(timezone.utc)
        with get_db() as db:
            existing = db.query(StrategyTrade).filter(StrategyTrade.user_id == user_id,
                StrategyTrade.strategy_key == KEY, ((StrategyTrade.trading_date == today) |
                StrategyTrade.status.in_(("open", "entry_pending", "exit_pending", "reconcile")))).first()
            if existing: raise RuntimeError("Prior or unresolved Groww ORB trade exists; reconcile before restart")
            run = StrategyRun(user_id=user_id, strategy_key=KEY, strategy_version=VERSION,
                mode="live" if live else "paper", status="running", started_at=now, heartbeat_at=now,
                configuration={"source":"completed_1m_kite_candles", "lot_count":1,
                               "expiry":"nearest_unexpired", "entry":"next_minute_open",
                               "risk":"broker_stop_limit" if live else "paper_quote"})
            db.add(run); db.flush(); self.run_id = run.id
    def heartbeat(self):
        from trading.database import get_db
        with get_db() as db:
            run=db.get(StrategyRun,self.run_id); run.heartbeat_at=run.updated_at=datetime.now(timezone.utc)
    def event(self, action, reason, details=None):
        from trading.database import get_db
        with get_db() as db: db.add(StrategyEvent(strategy_run_id=self.run_id,strategy_trade_id=self.trade_id,
            occurred_at=datetime.now(timezone.utc),action=action,reason=reason,details=details or {}))
    def begin(self, signal, contract, quantity, spot, *, paper=False):
        from trading.database import get_db
        self.trade_number += 1
        with get_db() as db:
            trade=StrategyTrade(strategy_run_id=self.run_id,user_id=self.user_id,strategy_key=KEY,
                strategy_version=VERSION,mode="live" if self.live and not paper else "paper",trading_date=self.today,
                trade_number=self.trade_number,status="entry_pending" if self.live else "open",side=signal["side"],
                option_symbol=contract["tradingsymbol"],option_expiry=contract["expiry"],option_strike=contract["strike"],
                lot_count=1,quantity=quantity,entry_signal_time=signal["signal_time"],entry_reason=signal["setup"],
                entry_index=spot,initial_stop=Decimal(str(signal["stop"])),current_stop=Decimal(str(signal["stop"])))
            db.add(trade);db.flush();self.trade_id=trade.id
    def rejected(self, order):
        from trading.database import get_db
        if (order.get("status") != "REJECTED" or order.get("filled_quantity") != 0
                or not order.get("order_id")):
            raise RuntimeError("Missing broker confirmation of zero-fill rejection")
        now = datetime.now(timezone.utc)
        with get_db() as db:
            trade = db.get(StrategyTrade, self.trade_id, with_for_update=True)
            if (trade.status != "entry_pending" or trade.strategy_run_id != self.run_id
                    or trade.user_id != self.user_id or trade.strategy_key != KEY or trade.mode != "live"
                    or trade.option_symbol != order["tradingsymbol"] or trade.quantity != int(order["quantity"])
                    or trade.entry_order_id or trade.entry_confirmed_at or trade.entry_premium is not None
                    or trade.protection_order_id or trade.exit_order_id):
                raise RuntimeError("Groww ORB entry changed; verify broker fills")
            trade.entry_order_id = str(order["order_id"])
            trade.status = "rejected"
            trade.error_message = str(order.get("status_message") or "Broker rejected entry")[:2000]
            trade.updated_at = now
            db.add(StrategyEvent(strategy_run_id=self.run_id, strategy_trade_id=trade.id,
                occurred_at=now, action="ENTRY_REJECTED", reason="broker_zero_fill",
                details={"order_id": trade.entry_order_id, "filled_quantity": 0}))
    def filled(self, order_id, premium, *, fallback=None):
        from trading.database import get_db
        with get_db() as db:
            t=db.get(StrategyTrade,self.trade_id,with_for_update=True)
            if fallback:
                record_fallback(db, t, self.run_id, fallback)
            t.entry_order_id=str(order_id) if order_id else None;t.entry_premium=premium;t.entry_confirmed_at=t.updated_at=datetime.now(timezone.utc);t.status="open"
    def protect(self, order_id, trigger, limit):
        from trading.database import get_db
        with get_db() as db:
            t=db.get(StrategyTrade,self.trade_id);t.protection_order_id=str(order_id);t.protection_trigger=trigger;t.protection_limit=limit
    def exit(self, order_id, premium, reason, spot):
        from trading.database import get_db
        with get_db() as db:
            t=db.get(StrategyTrade,self.trade_id);t.exit_order_id=str(order_id) if order_id else None;t.exit_premium=premium;t.exit_reason=reason;t.exit_index=spot;t.exit_confirmed_at=t.updated_at=datetime.now(timezone.utc);t.gross_option_pnl=(premium-t.entry_premium)*t.quantity;t.index_points=(Decimal(1) if t.side=="CE" else Decimal(-1))*(spot-t.entry_index);t.status="closed"
    def finish(self,status,message=None):
        from trading.database import get_db
        with get_db() as db:
            run=db.get(StrategyRun,self.run_id);run.status=status;run.error_message=message;run.ended_at=run.heartbeat_at=run.updated_at=datetime.now(timezone.utc)


def quote(kite, symbol):
    row=kite.quote([symbol])[symbol]; stamp=row.get("timestamp")
    if not isinstance(stamp,datetime): raise RuntimeError("Quote timestamp missing")
    if stamp.tzinfo is None: stamp=stamp.replace(tzinfo=IST)
    price = Decimal(str(row["last_price"]))
    if not -5 <= (datetime.now(IST)-stamp.astimezone(IST)).total_seconds() <= 20 or not price.is_finite() or price <= 0:
        raise RuntimeError("Stale or invalid option quote")
    return price

def entry_funded(kite, journal, contract, quantity, estimate):
    """Check the MIS market order itself, which can require more than LTP × size."""
    symbol = contract["tradingsymbol"]
    request = dict(exchange="NFO", tradingsymbol=symbol, transaction_type="BUY",
                   variety="regular", product="MIS", order_type="MARKET",
                   quantity=quantity, price=0, trigger_price=0)
    try:
        margin, = kite.order_margins([request])
        if margin["tradingsymbol"] != symbol or margin["exchange"] != "NFO":
            raise ValueError("Wrong margin contract")
        total = Decimal(str(margin["total"]))
        funds = kite.margins("equity")
        balances = [Decimal(str(value)) for value in (
            funds["net"], funds["available"]["cash"], funds["available"]["live_balance"])]
        if not total.is_finite() or total <= 0 or not all(b.is_finite() for b in balances):
            raise ValueError("Invalid margin estimate")
    except Exception as exc:
        log.warning("Skipping Groww ORB entry, margin check failed (%s)", type(exc).__name__)
        journal.event("ENTRY_SKIPPED", "margin_unavailable", {"symbol": symbol})
        return False
    required = max(total, estimate * quantity * Decimal("1.10"))
    available = min(balances)
    if available >= required:
        return True
    raise ConfirmedInsufficientFunds(f"Insufficient margin: required {required}, available {available}")


def enter_live(kite, contract, quantity, journal):
    started = datetime.now(IST)
    try:
        order, premium = confirm(kite, contract, kite.TRANSACTION_TYPE_BUY, quantity, journal)
    except ConfirmedInsufficientFunds:
        raise
    except Exception as exc:
        rejection = rejected_mis_entry(kite, contract, quantity, started, tag=TAG)
        if rejection is None:
            if type(exc).__name__ == "MarginException":
                refusal = placement_refusal(kite, contract, quantity, TAG, started, exc)
                if refusal:
                    raise refusal from exc
            raise
        refusal = rejected_funds(rejection)
        if refusal:
            raise refusal from exc
        journal.rejected(rejection)
        log.warning("Groww ORB entry rejected with zero fills, ending session")
        return None
    journal.filled(order, premium)
    return premium


def confirm(kite, contract, transaction, quantity, journal, *, exit_order=False):
    order=place_protected_market_order(kite,variety=kite.VARIETY_REGULAR,exchange="NFO",tradingsymbol=contract["tradingsymbol"],transaction_type=transaction,quantity=quantity,product=kite.PRODUCT_MIS,order_type=kite.ORDER_TYPE_MARKET,validity=kite.VALIDITY_DAY,tag=TAG)
    if exit_order:
        from trading.database import get_db
        with get_db() as db:
            row = db.get(StrategyTrade, journal.trade_id, with_for_update=True)
            if row.status != "exit_pending":
                raise RuntimeError("Exit reservation changed")
            row.exit_order_id = str(order)
    for _ in range(20):
        state=kite.order_history(order)[-1]
        if state["status"]=="COMPLETE" and int(state.get("filled_quantity") or 0)==quantity: return str(order),Decimal(str(state["average_price"]))
        if not exit_order and transaction == kite.TRANSACTION_TYPE_BUY:
            refusal = rejected_funds(state, order)
            if refusal:
                raise refusal
        if state["status"] in FINAL: raise RuntimeError("Broker order %s %s"%(order,state["status"]))
        time.sleep(1)
    raise RuntimeError("Broker order unconfirmed; reconcile manually")

def install_stop(kite, contract, quantity, premium, limits, journal):
    from trading.entry_protection import protective_prices
    trigger, limit = protective_prices(contract, premium, quantity, limits)
    order=kite.place_order(variety=kite.VARIETY_REGULAR,exchange="NFO",tradingsymbol=contract["tradingsymbol"],transaction_type=kite.TRANSACTION_TYPE_SELL,quantity=quantity,product=kite.PRODUCT_MIS,order_type=kite.ORDER_TYPE_SL,trigger_price=float(trigger),price=float(limit),validity=kite.VALIDITY_DAY,tag="GROWWORBSTOP")
    journal.protect(order,trigger,limit)
    for _ in range(10):
        if kite.order_history(order)[-1]["status"] in {"TRIGGER PENDING","OPEN"}: return
        time.sleep(.5)
    raise RuntimeError("Broker stop was not confirmed")

def close_position(kite, journal, position, spot, reason, *, live):
    """Close only the recorded lot; live exits first cancel the broker stop."""
    if not live or position.get("paper"):
        journal.exit(None,quote(kite,"NFO:"+position["contract"]["tradingsymbol"]),reason,spot); return
    from strategy_guardian import cancel_protection, finish_exit, reserve_exit, mark_reconcile
    from trading.trade_execution_lock import trade_execution_lock
    from trading.database import get_db
    with trade_execution_lock(journal.trade_id) as acquired:
        if not acquired:
            raise RuntimeError("Guardian owns exit; verify completion")
        with get_db() as db:
            trade = db.get(StrategyTrade, journal.trade_id)
            db.expunge(trade)
        if trade.status == "closed":
            return
        contract = position["contract"]
        if (trade.option_symbol != contract["tradingsymbol"] or trade.quantity != contract["lot_size"]
                or trade.mode != "live" or trade.strategy_key != KEY or trade.user_id != journal.user_id):
            raise RuntimeError("Strategy ownership mismatch")
        if not reserve_exit(trade.id, reason):
            raise RuntimeError("Exit already reserved")
        try:
            completed = cancel_protection(kite, trade)
            if completed is not None:
                finish_exit(trade.id, trade.protection_order_id, completed["average_price"], "broker_stop")
                return
            owned = sum(int(r["quantity"]) for r in kite.positions()["net"]
                        if r["exchange"] == "NFO" and r["product"] == kite.PRODUCT_MIS
                        and r["tradingsymbol"] == trade.option_symbol)
            if owned != trade.quantity or any(
                    r["exchange"] == "NFO" and r["tradingsymbol"] == trade.option_symbol
                    and r["status"] not in FINAL for r in kite.orders()):
                raise RuntimeError("Broker lot mismatch or conflicting order")
            order, premium = confirm(kite, contract, kite.TRANSACTION_TYPE_SELL,
                                     trade.quantity, journal, exit_order=True)
            journal.exit(order, premium, reason, spot)
        except Exception as exc:
            mark_reconcile(trade.id, str(exc))
            raise


def _interrupted(signum, frame):
    """Turn a managed service stop into a journalled runner outcome."""
    raise KeyboardInterrupt(f"Received {signal.Signals(signum).name}")

def run(kite,user_id,*,live=False,poll_seconds=5):
    started=datetime.now(IST)
    last_stop = None
    today=started.date(); journal=Journal(user_id,today,live); engine=GrowwOrbIntraday(); last=None; position=None
    # A historical-candle request on every five-second loop was enough to hit
    # Kite's rate limit.  Ask only after a completed minute is due; on HTTP 429
    # the poller retries the same minute after a bounded cooldown.
    # Keep waiting on a sustained 429 rather than terminate the service.  A
    # live position already has its broker-held stop; no new signal is acted
    # upon until fresh, consecutive candles can be read again.
    candle_poller=ClosedCandlePoller(minutes=1,grace_seconds=5,retry_budget_seconds=None)
    try:
        nse=next((x for x in kite.instruments("NSE") if x.get("tradingsymbol")=="NIFTY 50"),None)
        if not nse: raise RuntimeError("NIFTY 50 instrument token unavailable")
        instruments=[row for row in kite.instruments("NFO") if row.get("name") == "NIFTY"]
        while datetime.now(IST).date()==today and datetime.now(IST).time()<clock_time(15,31):
            now=datetime.now(IST)
            if now.weekday()>=5 or now.time()<clock_time(9,16): time.sleep(poll_seconds);continue
            if not candle_poller.due(now):
                journal.heartbeat();time.sleep(poll_seconds);continue
            if position and not position["paper"]:
                from trading.database import get_db
                from trading.strategy_risk import confirmed_stop_time
                with get_db() as db:
                    trade = db.get(StrategyTrade, journal.trade_id)
                    pending = trade.status == "exit_pending"
                    if not pending and trade.status != "open":
                        last_stop = confirmed_stop_time(trade)
                        position = journal.trade_id = None
                if pending:
                    journal.heartbeat();time.sleep(poll_seconds);continue
            try:
                rows=completed_minute_rows(kite,nse["instrument_token"],today,after=last,now=now)
            except Exception as exc:
                if not is_rate_limit(exc): raise
                delay=candle_poller.rate_limited(now)
                log.warning("Kite rate limited Groww ORB candle read; retrying in %ss",delay)
                journal.event("RATE_LIMIT_COOLDOWN","kite_historical_data",{"retry_in_seconds":delay})
                journal.heartbeat();time.sleep(poll_seconds);continue
            candle_poller.success(now)
            for bar in rows:
                if last and bar["date"]!=last+timedelta(minutes=1): raise RuntimeError("Missing minute candle; live execution halted")
                last=bar["date"]; signals=engine.on_bar(bar); spot=Decimal(str(bar["close"]))
                if position and ((position["side"]=="CE" and spot<position["stop"]) or (position["side"]=="PE" and spot>position["stop"])):
                    close_position(kite,journal,position,spot,"range_stop",live=live)
                    position=None; continue
                if position and bar["date"].time() >= MIS_EXIT_START:
                    close_position(kite,journal,position,spot,"session_end",live=live)
                    position=None; continue
                # Do not open a new MIS position once its time-safe exit window
                # has begun; the old 15:29 exit attempted after the broker's
                # 15:26 MIS cut-off and could leave a journal row unresolved.
                if position or not signals or bar["date"].time() >= MIS_EXIT_START: continue
                if last_stop and bar["date"] + timedelta(minutes=1) <= last_stop: continue
                signal=signals[0]
                # Rebuild the opening range after a late login, without
                # submitting entries that already triggered in our absence.
                if bar["date"] + timedelta(minutes=1) < started:
                    journal.event("ENTRY_SKIPPED", "signal_before_start", {"bar": bar["date"].isoformat()})
                    continue
                fallback = None
                if live:
                    positions = kite.positions().get("net", [])
                    orders = kite.orders()
                    unavailable = {
                        p.get("tradingsymbol") for p in positions
                        if p.get("exchange") == "NFO" and int(p.get("quantity") or 0)
                    }
                    unavailable.update(
                        order.get("tradingsymbol") for order in orders
                        if order.get("exchange") == "NFO" and order.get("status") not in FINAL
                    )
                    contract=available_atm_option(instruments,today,signal["side"],spot,unavailable)
                    quantity=int(contract["lot_size"])
                    from trading.entry_protection import protective_prices
                    from trading.strategy_risk import RiskBlocked, check_new_entry
                    estimate = quote(kite, "NFO:" + contract["tradingsymbol"])
                    limits = check_new_entry(user_id, KEY, today, estimate, quantity)
                    try:
                        protective_prices(contract, estimate, quantity, limits)
                    except RiskBlocked as exc:
                        journal.event("ENTRY_SKIPPED", "invalid_protective_stop", {
                            "symbol": contract["tradingsymbol"], "premium": str(estimate),
                            "quantity": quantity, "message": str(exc)})
                        log.warning("Groww ORB skipped before BUY: %s", exc)
                        continue
                    try:
                        if not entry_funded(kite, journal, contract, quantity, estimate):
                            continue
                    except ConfirmedInsufficientFunds as exc:
                        fallback = exc
                else:
                    contract=available_atm_option(instruments,today,signal["side"],spot)
                    quantity=int(contract["lot_size"])
                journal.begin(signal,contract,quantity,spot,paper=bool(fallback))
                if live and not fallback:
                    try:
                        premium = enter_live(kite, contract, quantity, journal)
                        if premium is None:
                            journal.finish("stopped", "Broker rejected entry with zero fills")
                            return
                    except ConfirmedInsufficientFunds as exc:
                        fallback = exc
                if fallback:
                    verify_flat(kite, contract)
                    premium = quote(kite, "NFO:"+contract["tradingsymbol"])
                    journal.filled(None, premium, fallback=fallback)
                elif live:
                    try: install_stop(kite,contract,quantity,premium,limits,journal)
                    except Exception:
                        from strategy_guardian import emergency_exit
                        from trading.database import get_db
                        with get_db() as db: t=db.get(StrategyTrade,journal.trade_id);db.expunge(t)
                        emergency_exit(kite,t,"broker_protection_failed");raise
                else: journal.filled(None,quote(kite,"NFO:"+contract["tradingsymbol"]))
                position={**signal,"contract":contract,"paper":not live or bool(fallback)}
            journal.heartbeat();time.sleep(poll_seconds)
        if position: raise RuntimeError("Session ended with an open option; reconcile manually")
        journal.finish("completed")
    except BaseException as exc:
        journal.finish("failed",str(exc));raise

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--user-id",type=int,required=True);p.add_argument("--live",action="store_true");p.add_argument("--poll-seconds",type=float,default=5);a=p.parse_args()
    from nifty_15m_env import load_nifty_environment;load_nifty_environment()
    from trading.user_token import connect_strategy_session
    logging.basicConfig(level=logging.INFO)
    kite,user_id=connect_strategy_session(log,a.user_id)
    signal.signal(signal.SIGINT,_interrupted)
    signal.signal(signal.SIGTERM,_interrupted)
    run(kite,user_id,live=a.live,poll_seconds=a.poll_seconds)
if __name__=="__main__": main()
