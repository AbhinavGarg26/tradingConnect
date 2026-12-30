"""Database candle runner for NIFTY 15-minute signals (paper by default).

Kite session comes from the active user's encrypted exchange link in the DB.
Live orders require --live.
The process must remain running; index-triggered exits cannot be broker-native
option stop orders. Run this only while supervising the broker account.
"""

from __future__ import annotations

import argparse
import copy
import logging
import time
from datetime import date, datetime, timedelta, time as clock_time
from decimal import Decimal
from zoneinfo import ZoneInfo

from kiteconnect.exceptions import NetworkException, TokenException

from market.kite_orders import place_protected_market_order, rejected_mis_entry
from market.candle_polling import ClosedCandlePoller
from market.database_candles import read_completed_15m, CandleNotReady
from strategies.nifty_15m_breakout import Bar, Decision, Nifty15mBreakout


IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger(__name__)


def live_start_allowed(now: datetime) -> bool:
    """New signals may start after 09:15, but not near the session end."""
    return now.weekday() < 5 and clock_time(9, 15) <= now.time() < clock_time(15, 0)


def connect_live_with_token_retry(fetch_token, *, attempts=5, retry_seconds=300,
                                  now_fn=None, sleep_fn=None, on_retry=None):
    """Retry Kite until authenticated, attempts are exhausted, or entries close."""
    now_fn = now_fn or (lambda: datetime.now(IST))
    sleep_fn = sleep_fn or time.sleep
    if attempts is not None and attempts < 1:
        raise ValueError("attempts must be positive or None for session-long retries")
    attempt = 0
    while True:
        if not live_start_allowed(now_fn()):
            raise RuntimeError(
                "Live runner cannot start outside the 09:15-15:00 IST entry window"
            )
        attempt += 1
        try:
            kite, user_id = fetch_token(log)
            kite.profile()  # The DB expiry alone does not prove Kite accepts the token.
            return kite, user_id
        except (TokenException, NetworkException, SystemExit) as exc:
            if isinstance(exc, SystemExit) and exc.code != 1:
                raise
            if attempts is not None and attempt == attempts:
                raise RuntimeError(f"Kite session unavailable after {attempts} attempts") from exc
            log.warning("Kite session unavailable (attempt %s/%s); retrying in %s seconds",
                        attempt, attempts if attempts is not None else "session", retry_seconds)
            if on_retry:
                on_retry(attempt, attempts, retry_seconds)
            sleep_fn(retry_seconds)


def next_week_expiry(instruments, today: date):
    monday = today + timedelta(days=7 - today.weekday())
    sunday = monday + timedelta(days=6)
    expiries = sorted({item["expiry"] for item in instruments
                       if item.get("name") == "NIFTY" and item.get("instrument_type") in {"CE", "PE"}
                       and monday <= item["expiry"] <= sunday})
    if not expiries:
        raise RuntimeError("No next-week NIFTY option expiry in current Kite instrument list")
    return expiries[-1]


def atm_option(instruments, expiry, side, index_price):
    choices = [item for item in instruments if item.get("name") == "NIFTY"
               and item.get("instrument_type") == side and item.get("expiry") == expiry]
    if not choices:
        raise RuntimeError(f"No {side} contracts for {expiry}")
    return min(choices, key=lambda item: (abs(Decimal(str(item["strike"])) - index_price), item["strike"]))


def contract_conflict(kite, contract):
    """Only the selected contract, not unrelated NIFTY positions, can block entry."""
    symbol = contract["tradingsymbol"]
    if any(position.get("exchange") == "NFO"
           and position.get("tradingsymbol") == symbol
           and int(position.get("quantity") or 0) != 0
           for position in kite.positions().get("net", [])):
        return "option_contract_in_use"
    if any(order.get("exchange") == "NFO"
           and order.get("tradingsymbol") == symbol
           and order.get("status") not in {"COMPLETE", "REJECTED", "CANCELLED"}
           for order in kite.orders()):
        return "option_contract_order_pending"
    return None


def risk_cap_event_details(decision, reference_bar, max_risk_points):
    """Retain enough context to audit a rejected breakout without an order."""
    return {
        "candidate_side": decision.candidate_side,
        "proposed_risk_points": str(decision.proposed_risk_points),
        "max_risk_points": str(max_risk_points),
        "reference_high": str(reference_bar.high),
        "reference_low": str(reference_bar.low),
    }


def ensure_strategy_lot_available(kite, contract, quantity):
    """Never sell a manual lot or create a short if the strategy lot disappeared."""
    matching_quantity = sum(
        int(position.get("quantity") or 0)
        for position in kite.positions().get("net", [])
        if position.get("exchange") == "NFO"
        and position.get("tradingsymbol") == contract["tradingsymbol"]
        and position.get("product") == kite.PRODUCT_MIS
    )
    if matching_quantity != quantity:
        raise RuntimeError(
            f"Strategy option quantity changed for {contract['tradingsymbol']}: "
            f"expected {quantity} MIS, broker has {matching_quantity}; reconcile manually"
        )
    if any(order.get("exchange") == "NFO"
           and order.get("tradingsymbol") == contract["tradingsymbol"]
           and order.get("status") not in {"COMPLETE", "REJECTED", "CANCELLED"}
           for order in kite.orders()):
        raise RuntimeError(
            f"Pending order on strategy option {contract['tradingsymbol']}; "
            "reconcile before sending the exit"
        )


def rejected_breakout_entry(kite, contract, quantity, started):
    return rejected_mis_entry(kite, contract, quantity, started, tag="NIFTY15BREAKOUT")


def confirmed_order(kite, contract, transaction, quantity, *, on_placed=None):
    order_id = place_protected_market_order(
        kite, variety=kite.VARIETY_REGULAR, exchange="NFO",
        tradingsymbol=contract["tradingsymbol"], transaction_type=transaction,
        quantity=quantity, product=kite.PRODUCT_MIS, order_type=kite.ORDER_TYPE_MARKET,
        validity=kite.VALIDITY_DAY, tag="NIFTY15BREAKOUT",
    )
    if on_placed:
        try:
            on_placed(order_id)
        except Exception as exc:
            raise RuntimeError(f"Order {order_id} submitted but journal update failed; reconcile manually") from exc
    for _ in range(20):
        history = kite.order_history(order_id)
        status = history[-1]["status"]
        if status == "COMPLETE":
            average_price = Decimal(str(history[-1].get("average_price") or 0))
            if average_price <= 0:
                raise RuntimeError(f"Order {order_id} complete without a valid average fill price")
            if int(history[-1].get("filled_quantity") or 0) != quantity:
                raise RuntimeError(f"Order {order_id} has an unexpected filled quantity")
            return order_id, average_price
        if status in {"REJECTED", "CANCELLED"}:
            if transaction == kite.TRANSACTION_TYPE_BUY:
                from trading.funds_fallback import rejected_funds
                refusal = rejected_funds(history[-1], order_id)
                if refusal:
                    raise refusal
            raise RuntimeError(f"Order {order_id} {status}: {history[-1].get('status_message')}")
        time.sleep(1)
    raise RuntimeError(f"Order {order_id} unconfirmed; inspect Kite orders before restarting")


def place_broker_stop(kite, contract, quantity, premium, limits, recorder):
    """Protect a confirmed long option lot with a broker-held sell SL limit."""
    from trading.entry_protection import protective_prices
    trigger, limit = protective_prices(contract, premium, quantity, limits)
    order_id = kite.place_order(
        variety=kite.VARIETY_REGULAR, exchange="NFO",
        tradingsymbol=contract["tradingsymbol"],
        transaction_type=kite.TRANSACTION_TYPE_SELL,
        quantity=quantity, product=kite.PRODUCT_MIS,
        order_type=kite.ORDER_TYPE_SL, trigger_price=float(trigger),
        price=float(limit), validity=kite.VALIDITY_DAY,
        tag="NIFTY15STOP",
    )
    recorder.protection_submitted(order_id, trigger, limit)
    for _ in range(10):
        status = kite.order_history(order_id)[-1]["status"]
        if status in {"TRIGGER PENDING", "OPEN"}:
            return order_id
        if status in {"REJECTED", "CANCELLED", "COMPLETE"}:
            raise RuntimeError(f"Broker stop order {order_id} reached {status}; reconcile immediately")
        time.sleep(0.5)
    raise RuntimeError(f"Broker stop order {order_id} unconfirmed; reconcile immediately")


def run(kite, *, user_id, live=False, poll_seconds=5, max_risk_points=30,
        runtime_monitor=None):
    from trading.strategy_records import StrategyRecorder, prior_strategy_trades

    if live and prior_strategy_trades(user_id, datetime.now(IST).date()):
        raise RuntimeError(
            "This strategy already recorded a live trade today; "
            "late restart cannot safely reconstruct its position and re-entry state"
        )

    recorder = StrategyRecorder(user_id, live=live, max_risk_points=max_risk_points)
    try:
        _run_session(kite, recorder=recorder, live=live,
                     poll_seconds=poll_seconds, max_risk_points=max_risk_points,
                     runtime_monitor=runtime_monitor)
    except KeyboardInterrupt:
        recorder.mark_pending_uncertain("Runner interrupted while an order was pending")
        recorder.finish("stopped")
        raise
    except Exception as exc:
        recorder.mark_uncertain(str(exc))
        recorder.finish("failed", str(exc))
        raise


def _run_session(kite, *, recorder, live=False, poll_seconds=5, max_risk_points=30,
                 runtime_monitor=None):
    from trading.funds_fallback import ConfirmedInsufficientFunds, placement_refusal, rejected_funds, verify_flat
    from trading.reference_live_execution import fresh_price
    instruments = None
    strategy = Nifty15mBreakout(max_risk_points=max_risk_points)
    last_stop = None
    last_time = None
    initialized = False
    rejected_entries = 0
    candle_poller = ClosedCandlePoller()
    if live:
        user_id = recorder.user_id
    contract = None
    position_date = None
    paper_position = not live
    today = datetime.now(IST).date()
    if live:
        pending = [o for o in kite.orders()
                   if o.get("tag") == "NIFTY15BREAKOUT"
                   and o.get("status") not in {"COMPLETE", "REJECTED", "CANCELLED"}]
        if pending:
            raise RuntimeError("Unresolved strategy order found; reconcile in Kite before restarting")

    while True:
        now = datetime.now(IST)
        if now.date() != today or now.time() > clock_time(15, 30):
            if strategy.position or recorder.trade_id is not None:
                raise RuntimeError("Session ended with an unresolved strategy trade; reconcile manually")
            recorder.finish("completed")
            log.info("NIFTY session complete; runner is flat and stopping normally")
            return
        if instruments is None:
            instruments = [row for row in kite.instruments("NFO") if row.get("name") == "NIFTY"]
            expiry = next_week_expiry(instruments, today)
            log.info("NIFTY database candles; next-week expiry=%s; mode=%s", expiry, "LIVE" if live else "PAPER")
        if not paper_position and strategy.position and recorder.trade_id:
            from trading.database import get_db
            from trading.strategy_records import StrategyTrade
            with get_db() as db:
                trade = db.get(StrategyTrade, recorder.trade_id)
                broker_trade_status = trade.status
                if broker_trade_status not in {"open", "exit_pending"}:
                    from trading.strategy_risk import confirmed_stop_time
                    last_stop = confirmed_stop_time(trade)
                    strategy.clear_position()
                    recorder.trade_id = contract = position_date = None
            if broker_trade_status == "exit_pending":
                recorder.heartbeat()
                time.sleep(poll_seconds)
                continue
        if now.weekday() >= 5 or now.time() < clock_time(9, 30) or now.time() > clock_time(15, 30):
            time.sleep(poll_seconds)
            continue

        if not candle_poller.due(now):
            recorder.heartbeat()
            time.sleep(poll_seconds)
            continue
        try:
            records = read_completed_15m(now, after=last_time, kite=kite)
        except CandleNotReady:
            delay = candle_poller.rate_limited(datetime.now(IST))
            recorder.heartbeat()
            log.warning("Database candle incomplete; next read in %s seconds", delay)
            if runtime_monitor:
                runtime_monitor.degraded("Waiting for completed NIFTY candles in the database")
            time.sleep(poll_seconds)
            continue
        completed = [Bar(row['date'], *(Decimal(str(row[k])) for k in ('open','high','low','close'))) for row in records]
        opening = now.replace(hour=9, minute=15, second=0, microsecond=0)
        expected_close = opening + timedelta(minutes=candle_poller.slot(now)[1] * 15)
        if not completed or completed[-1].time + timedelta(minutes=15) != expected_close:
            raise RuntimeError("Database has no fresh completed NIFTY candle")
        candle_poller.success(now)
        if not initialized:
            if completed:
                strategy.previous = completed[-1]
                last_time = completed[-1].time
                initialized = True
                log.info("Primed from latest completed candle %s; awaiting next close", last_time)
                if runtime_monitor:
                    runtime_monitor.success("Primed from latest NIFTY candle; awaiting future breakout")
            time.sleep(poll_seconds)
            continue
        for bar in completed:
            bar_time = bar.time
            if last_time and bar_time <= last_time:
                continue
            if last_stop and bar_time + timedelta(minutes=15) <= last_stop:
                strategy.previous, last_time = bar, bar_time
                continue
            if now - (bar_time + timedelta(minutes=15)) > timedelta(minutes=2):
                raise RuntimeError("Missed candle close by over 2 minutes; restart and reconcile")
            state_before_bar = copy.copy(strategy)
            decision = strategy.on_bar(bar)
            last_time = bar_time
            if decision.action == "HOLD":
                if decision.reason in {"risk_cap", "trade_limit"}:
                    log.info("Skipped breakout: %s", decision.reason)
                    details = None
                    if decision.reason == "risk_cap":
                        details = risk_cap_event_details(
                            decision, state_before_bar.previous, max_risk_points)
                    recorder.event(decision, details=details)
                elif decision.reason == "trail_stop":
                    log.info("Trailed %s NIFTY stop to %s after close=%s",
                             strategy.position, decision.stop, decision.index_price)
                    recorder.trail_stop(decision)
                else:
                    recorder.heartbeat()
                continue
            log.info("%s NIFTY=%s stop=%s target=%s reason=%s", decision.action,
                     decision.index_price, decision.stop, decision.target, decision.reason)
            if decision.action.startswith("BUY"):
                contract = atm_option(instruments, expiry, decision.action[-2:], decision.index_price)
                quantity = int(contract["lot_size"])  # one exchange lot
                if quantity < 1:
                    raise RuntimeError("Selected option has an invalid lot size")
                if live:
                    from trading.strategy_risk import RiskBlocked, check_new_entry
                    from trading.entry_protection import protective_prices
                    from trading.strategy_records import STRATEGY_KEY
                    try:
                        quote = kite.quote([f"NFO:{contract['tradingsymbol']}"])[
                            f"NFO:{contract['tradingsymbol']}"]
                        quote_time = quote.get("timestamp")
                        if not isinstance(quote_time, datetime):
                            raise RiskBlocked("Option quote has no timestamp")
                        if quote_time.tzinfo is None:
                            quote_time = quote_time.replace(tzinfo=IST)
                        if datetime.now(IST) - quote_time > timedelta(seconds=20):
                            raise RiskBlocked("Option quote is stale")
                        premium_estimate = Decimal(str(quote["depth"]["sell"][0]["price"]))
                        limits = check_new_entry(user_id, STRATEGY_KEY, today,
                                                 premium_estimate, quantity)
                        if limits.stop_mode == "broker_stop_limit":
                            protective_prices(contract, premium_estimate, quantity, limits)
                    except (RiskBlocked, KeyError, IndexError, TypeError, ValueError) as exc:
                        strategy = state_before_bar
                        strategy.previous = bar
                        log.warning("Skipped %s: strategy risk gate: %s", decision.action, exc)
                        recorder.event(Decision("HOLD", decision.time, decision.index_price,
                                                reason="strategy_risk_block"),
                                       details={"message": str(exc)[:250]})
                        contract = None
                        continue
                    conflict = contract_conflict(kite, contract)
                    if conflict:
                        strategy = state_before_bar
                        strategy.previous = bar
                        log.warning("Skipped %s: %s on %s", decision.action, conflict,
                                    contract["tradingsymbol"])
                        recorder.event(
                            Decision("HOLD", decision.time, decision.index_price,
                                     reason=conflict),
                            details={"option_symbol": contract["tradingsymbol"]},
                        )
                        contract = None
                        continue
                log.info("Selected %s quantity=%s", contract["tradingsymbol"], quantity)
                paper_position = not live
                recorder.begin_trade(decision, contract, quantity, strategy.entry_count + rejected_entries)
                if live:
                    started = datetime.now(IST)
                    try:
                        order_id, premium = confirmed_order(
                            kite, contract, kite.TRANSACTION_TYPE_BUY, quantity,
                            on_placed=lambda order_id: recorder.order_submitted(order_id, exit_order=False))
                    except Exception as exc:
                        refusal = exc if isinstance(exc, ConfirmedInsufficientFunds) else None
                        if not refusal:
                            rejection = rejected_breakout_entry(kite, contract, quantity, started)
                            if rejection:
                                refusal = rejected_funds(rejection)
                            elif type(exc).__name__ == "MarginException":
                                refusal = placement_refusal(kite, contract, quantity, "NIFTY15BREAKOUT", started, exc)
                            if not refusal:
                                if not rejection:
                                    raise
                                recorder.entry_rejected(rejection["order_id"], rejection.get("status_message") or str(exc))
                                log.warning("Breakout entry rejected with zero fills: %s", exc)
                                rejected_entries += 1
                                strategy = state_before_bar
                                strategy.previous = bar
                                strategy.max_trades_per_day -= 1
                                contract = None
                                continue
                        verify_flat(kite, contract)
                        premium = fresh_price(kite, "NFO:" + contract["tradingsymbol"], datetime.now(IST))
                        recorder.entry_filled(None, premium, fallback=refusal)
                        paper_position = True
                    else:
                        recorder.entry_filled(order_id, premium)
                    if not paper_position and limits.stop_mode == "broker_stop_limit":
                        try:
                            place_broker_stop(kite, contract, quantity, premium,
                                              limits, recorder)
                        except Exception as exc:
                            from strategy_guardian import emergency_exit
                            from trading.database import get_db
                            from trading.strategy_records import StrategyTrade
                            with get_db() as db:
                                trade = db.get(StrategyTrade, recorder.trade_id)
                                db.expunge(trade)
                            emergency_exit(kite, trade, "broker_protection_failed")
                            raise RuntimeError("Broker protection failed after buy; "
                                               "emergency exit attempted") from exc
                    if not paper_position and premium * quantity > limits.amount_allocated:
                        from strategy_guardian import emergency_exit
                        from trading.database import get_db
                        from trading.strategy_records import StrategyTrade
                        with get_db() as db:
                            trade = db.get(StrategyTrade, recorder.trade_id)
                            db.expunge(trade)
                        emergency_exit(kite, trade, "allocation_exceeded")
                        raise RuntimeError("Actual option fill exceeded allocated capital; "
                                           "emergency exit attempted")
                if runtime_monitor:
                    runtime_monitor.success(f"{decision.action} {contract['tradingsymbol']} filled" if not paper_position
                                            else f"{decision.action} paper signal recorded")
                position_date = today
            else:
                if contract is None or position_date != today:
                    raise RuntimeError("No matching option position; reconcile manually")
                from contextlib import nullcontext
                from trading.trade_execution_lock import trade_execution_lock
                with (trade_execution_lock(recorder.trade_id) if not paper_position else nullcontext(True)) as acquired:
                    if not acquired:
                        raise RuntimeError("Guardian owns exit; verify completion")
                    if not paper_position:
                        from strategy_guardian import cancel_protection, finish_exit
                        from trading.database import get_db
                        from trading.strategy_records import StrategyTrade
                        with get_db() as db:
                            trade = db.get(StrategyTrade, recorder.trade_id)
                            db.expunge(trade)
                        if trade.status == "closed":
                            from trading.strategy_risk import confirmed_stop_time
                            last_stop = confirmed_stop_time(trade)
                            recorder.trade_id = contract = position_date = None
                            continue
                        if trade.status != "open":
                            raise RuntimeError("Guardian changed trade state; refusing duplicate exit")
                        completed_stop = cancel_protection(kite, trade)
                        if completed_stop is not None:
                            finish_exit(trade.id, trade.protection_order_id,
                                        completed_stop["average_price"], "broker_stop")
                            last_stop = datetime.now(IST)
                            recorder.trade_id = contract = position_date = None
                            continue
                    recorder.exit_intent(decision)
                    if not paper_position:
                        ensure_strategy_lot_available(kite, contract, int(contract["lot_size"]))
                        order_id, premium = confirmed_order(
                            kite, contract, kite.TRANSACTION_TYPE_SELL, int(contract["lot_size"]),
                            on_placed=lambda order_id: recorder.order_submitted(order_id, exit_order=True))
                        recorder.exit_filled(order_id, premium)
                    elif live:
                        premium = fresh_price(kite, "NFO:" + contract["tradingsymbol"], datetime.now(IST))
                        recorder.exit_filled(None, premium)
                    else:
                        recorder.paper_exit_complete()
                if runtime_monitor:
                    runtime_monitor.success(f"{decision.action} completed: {decision.reason}")
                contract = None
                position_date = None
        time.sleep(poll_seconds)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, help="Explicit account; preserves legacy default when omitted")
    parser.add_argument("--live", action="store_true", help="Place real one-lot NFO market orders")
    parser.add_argument("--poll-seconds", type=int, default=5)
    parser.add_argument("--token-attempts", type=int, default=0,
                        help="Live-mode Kite session attempts (0 retries until 15:00 IST; default: 0)")
    parser.add_argument("--token-retry-seconds", type=int, default=300,
                        help="Seconds between live-mode token attempts (default: 300)")
    risk_group = parser.add_mutually_exclusive_group()
    risk_group.add_argument("--max-risk-points", type=Decimal, default=Decimal(30),
                            help="Maximum distance from NIFTY entry signal to stop (default: 30)")
    risk_group.add_argument("--no-risk-cap", dest="max_risk_points", action="store_const", const=None,
                            help="Use the uncapped baseline strategy")
    args = parser.parse_args()
    if args.poll_seconds < 1:
        parser.error("--poll-seconds must be positive")
    if args.token_attempts < 0 or args.token_retry_seconds < 1:
        parser.error("--token-attempts must be nonnegative and --token-retry-seconds positive")
    if args.max_risk_points is not None and args.max_risk_points <= 0:
        parser.error("--max-risk-points must be positive")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from nifty_15m_env import load_nifty_environment
    load_nifty_environment()

    from trading.user_token import fetch_user_token
    from trading.service_runtime import ServiceRuntimeMonitor
    runtime_monitor = ServiceRuntimeMonitor(
        "nifty_15m_v3", log, token_alerts_during_market_session=True)
    runtime_monitor.start("Checking Kite session")
    try:
        if args.live:
            from market.trading_calendar import is_nse_trading_day
            if not is_nse_trading_day(datetime.now(IST).date()):
                runtime_monitor.stop("NSE holiday or weekend; no strategy run")
                return
        if args.live:
            kite, user_id = connect_live_with_token_retry(
                lambda logger: fetch_user_token(logger, user_id=args.user_id), attempts=args.token_attempts or None,
                retry_seconds=args.token_retry_seconds,
                on_retry=lambda attempt, total, seconds: runtime_monitor.degraded(
                    f"Kite session unavailable; retry {attempt + 1}"
                    f"{'/' + str(total) if total is not None else ''} in {seconds // 60} minutes"))
        else:
            kite, user_id = fetch_user_token(log, user_id=args.user_id)
        runtime_monitor.user_id = user_id
        runtime_monitor.success("Kite authenticated; monitoring NIFTY 15-minute closes")
        run(kite, user_id=user_id, live=args.live, poll_seconds=args.poll_seconds,
            max_risk_points=args.max_risk_points, runtime_monitor=runtime_monitor)
        runtime_monitor.stop("Trading session complete")
    except KeyboardInterrupt:
        runtime_monitor.stop("Strategy stopped")
        raise
    except Exception as exc:
        runtime_monitor.exception(exc, "NIFTY 15-minute strategy")
        raise


if __name__ == "__main__":
    main()
