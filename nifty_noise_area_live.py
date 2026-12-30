"""NIFTY noise-area option runner. Paper by default; protected live is explicit.

Live mode requires enabled strategy risk settings and a fresh independent
guardian heartbeat. Unknown broker outcomes are never retried automatically.
"""
import argparse
import logging
import re
import time as sleeping
from collections import defaultdict
from contextlib import nullcontext
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_CEILING

from sqlalchemy import select, text

from nifty_15m_env import load_nifty_environment
load_nifty_environment()

from market.database_candles import MinuteFeed, _local
from trading.entry_protection import exchange_lots
from trading.funds_fallback import (ConfirmedInsufficientFunds, placement_refusal, rejected_funds,
                                    record_fallback, verify_flat)
from market.kite_orders import place_protected_market_order
from strategies.nifty_noise_area import KEY, VERSION, LOOKBACK, NoiseAreaMomentum, NoiseSignal
from strategies.nifty_opening_range import IST, current_atm_option
from trading.reference_live_execution import fresh_price, contract_quantity, assert_no_contract_orders, UncertainOrder

log = logging.getLogger(__name__)
TAG = "NIFTYNOISEV1"
START_CUTOFF = time(9, 40)
_SL_MINIMUM_LIMIT = re.compile(r"increasing the limit price above Rs\.\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
ENTRY_COST_BUFFER = Decimal("1.10")


def sl_limit_retry_price(message, trigger, tick_size):
    """Return a one-percent-above-exchange-minimum SELL SL limit, if safe."""
    match = _SL_MINIMUM_LIMIT.search(str(message))
    if not match:
        return None
    minimum = Decimal(match.group(1))
    tick = Decimal(str(tick_size))
    if minimum <= 0 or tick <= 0:
        return None
    price = ((minimum * Decimal("1.01")) / tick).to_integral_value(
        rounding=ROUND_CEILING) * tick
    return price if price < Decimal(str(trigger)) else None


def protection_is_active(status):
    """Whether Kite still reports the submitted stop as broker-held protection."""
    return str(status).upper() in {"TRIGGER PENDING", "OPEN", "OPEN PENDING"}


def available_entry_funds(kite):
    """Return the conservative currently available cash reported by Kite."""
    margins = kite.margins("equity")
    available = margins.get("available") or {}
    raw_values = (margins.get("net"), available.get("cash"),
                  available.get("live_balance"))
    values = []
    for value in raw_values:
        if value is None:
            continue
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise RuntimeError("Broker returned an invalid available-funds value")
        values.append(amount)
    if not values:
        raise RuntimeError("Broker did not return available funds")
    return min(values)


def allocated_quantity(contract, premium, limits, funds):
    """Buy whole lots, capped by both strategy allocation and broker funds."""
    lot_size = int(contract.get("lot_size") or 0)
    if lot_size < 1 or premium <= 0 or funds < 0:
        raise RuntimeError("Invalid option sizing inputs")
    usable_capital = min(Decimal(str(limits.amount_allocated)), Decimal(str(funds)))
    # Keep the same 10% entry cushion enforced by check_new_entry, so the
    # calculated quantity cannot pass sizing and then fail the shared gate.
    buffered_lot_cost = premium * lot_size * ENTRY_COST_BUFFER
    return int(usable_capital // buffered_lot_cost) * lot_size


def startup_allowed(now):
    return now.weekday() < 5 and time(9, 15) <= now.time() < START_CUTOFF


def load_history(factory, today):
    """Load fourteen complete prior sessions without filling data gaps."""
    start = datetime.combine(today - timedelta(days=45), time(3, 45))
    end = datetime.combine(today, time(3, 45))
    with factory() as db:
        rows = list(db.execute(text("""SELECT captured_at,open_price,high_price,low_price,close_price
            FROM market_snapshots WHERE symbol='NIFTY 50' AND timeframe='1m'
            AND captured_at>=:start AND captured_at<:end ORDER BY captured_at"""),
            {"start": start, "end": end}))
    sessions = defaultdict(list)
    for row in rows:
        stamp = _local(row[0])
        sessions[stamp.date()].append((stamp, *(Decimal(str(v)) for v in row[1:])))
    complete = []
    for day, bars in sorted(sessions.items()):
        opening = datetime.combine(day, time(9, 15), IST)
        if (len(bars) == 375 and all(bar[0] == opening + timedelta(minutes=i)
                                     for i, bar in enumerate(bars))):
            complete.append((day, bars))
    if len(complete) < LOOKBACK:
        raise RuntimeError("Need fourteen complete prior NIFTY sessions in market_snapshots")
    selected = complete[-LOOKBACK:]
    history = defaultdict(list)
    for _, bars in selected:
        session_open = bars[0][1]
        for bar in bars:
            clock = NoiseAreaMomentum.decision_clock(bar[0])
            if clock:
                history[clock].append(abs(bar[4] / session_open - 1))
    return history, selected[-1][1][-1][4]


def confirmed_order(kite, contract, transaction, quantity, journal, *, sleep_fn=sleeping.sleep):
    journal.event("ORDER_INTENT", transaction=transaction,
                  symbol=contract["tradingsymbol"], quantity=quantity)
    started = datetime.now(IST)
    try:
        order_id = place_protected_market_order(
            kite, variety=kite.VARIETY_REGULAR, exchange="NFO",
            tradingsymbol=contract["tradingsymbol"], transaction_type=transaction,
            quantity=quantity, product=kite.PRODUCT_MIS, order_type=kite.ORDER_TYPE_MARKET,
            validity=kite.VALIDITY_DAY, tag=getattr(journal, "order_tag", TAG))
    except Exception as exc:
        if transaction == kite.TRANSACTION_TYPE_BUY:
            refusal = placement_refusal(kite, contract, quantity, getattr(journal, "order_tag", TAG), started, exc)
            if refusal:
                raise refusal from exc
        raise UncertainOrder("Order submission outcome is unknown; reconcile manually") from exc
    journal.event("ORDER_SUBMITTED", order_id=str(order_id), transaction=transaction)
    for _ in range(20):
        history = kite.order_history(order_id)
        if not history:
            raise UncertainOrder("Broker returned no order history")
        state = history[-1]
        if state["status"] == "COMPLETE":
            price = Decimal(str(state.get("average_price") or 0))
            if price <= 0 or int(state.get("filled_quantity") or 0) != quantity:
                raise UncertainOrder("Unexpected broker fill; reconcile manually")
            return str(order_id), price
        if state["status"] in {"REJECTED", "CANCELLED"}:
            if transaction == kite.TRANSACTION_TYPE_BUY:
                refusal = rejected_funds(state, order_id)
                if refusal:
                    raise refusal
            raise UncertainOrder(f"Order reached {state['status']}; reconcile before retry")
        sleep_fn(1)
    raise UncertainOrder("Order remains unresolved; no automatic retry")


class Journal:
    key, version = KEY, VERSION
    parameters = {"lookback": LOOKBACK, "multiplier": "1"}

    def __init__(self, factory, user_id, today, live):
        from trading.strategy_records import StrategyRun, StrategyTrade
        self.factory, self.user_id, self.today = factory, user_id, today
        self.mode = "live" if live else "paper"; self.trade_id = None
        with factory() as db:
            unresolved = db.scalar(select(StrategyTrade.id).where(
                StrategyTrade.user_id == user_id, StrategyTrade.strategy_key == self.key,
                StrategyTrade.status != "closed").limit(1))
            prior = db.scalar(select(StrategyRun.id).where(
                StrategyRun.user_id == user_id, StrategyRun.strategy_key == self.key,
                StrategyRun.mode == self.mode,
                StrategyRun.configuration["session_date"].as_string() == str(today)).limit(1))
            if unresolved or prior:
                raise RuntimeError("Prior run or unresolved strategy position requires reconciliation")
            now = datetime.now(timezone.utc)
            run = StrategyRun(user_id=user_id, strategy_key=self.key, strategy_version=self.version,
                mode=self.mode, status="running", started_at=now, heartbeat_at=now,
                configuration={"session_date": str(today), **self.parameters, "activation": "explicit_live" if live else "paper"})
            db.add(run); db.flush(); self.run_id = run.id

    def event(self, action, **details):
        from trading.strategy_records import StrategyEvent, StrategyTrade
        now = datetime.now(timezone.utc)
        with self.factory() as db:
            trade = db.get(StrategyTrade, self.trade_id, with_for_update=True) if self.trade_id else None
            if trade:
                if action == "ORDER_SUBMITTED":
                    if details["transaction"] == "BUY": trade.entry_order_id = details["order_id"]
                    else: trade.exit_order_id = details["order_id"]
                elif action == "PROTECTION_SUBMITTED":
                    trade.protection_order_id = details["order_id"]
                    trade.protection_trigger = Decimal(details["trigger"])
                    trade.protection_limit = Decimal(details["limit"])
                elif action == "RECONCILE_REQUIRED" and trade.status != "closed": trade.status = "reconcile"
                trade.updated_at = now
            db.add(StrategyEvent(strategy_run_id=self.run_id, strategy_trade_id=self.trade_id,
                occurred_at=now, action=action, reason=str(details.get("reason", action.lower())),
                details={k: str(v) for k, v in details.items()}))

    def reserve_entry(self, signal, contract, quantity, *, paper=False):
        from trading.strategy_records import StrategyTrade
        with self.factory() as db:
            existing = list(db.scalars(select(StrategyTrade.id).where(
                StrategyTrade.user_id == self.user_id, StrategyTrade.strategy_key == self.key,
                StrategyTrade.strategy_run_id == self.run_id, StrategyTrade.trading_date == self.today)))
            trade = StrategyTrade(strategy_run_id=self.run_id, user_id=self.user_id,
                strategy_key=self.key, strategy_version=self.version, mode="paper" if paper else self.mode,
                trading_date=self.today, trade_number=len(existing) + 1,
                status="entry_pending", side=signal.action[-2:], option_symbol=contract["tradingsymbol"],
                option_expiry=contract["expiry"], option_strike=contract["strike"],
                lot_count=exchange_lots(contract, quantity),
                quantity=quantity, entry_signal_time=signal.time, entry_reason=signal.reason,
                entry_index=signal.index_price, reference_high=signal.upper,
                reference_low=signal.lower, initial_stop=None, current_stop=None, target=None)
            db.add(trade); db.flush(); self.trade_id = trade.id
        self.event("ENTRY_RESERVED", side=signal.action[-2:], symbol=contract["tradingsymbol"], quantity=quantity)

    def entry_filled(self, order_id, premium, *, fallback=None):
        from trading.strategy_records import StrategyTrade
        with self.factory() as db:
            trade = db.get(StrategyTrade, self.trade_id, with_for_update=True)
            if trade.status != "entry_pending": raise RuntimeError("Entry reservation changed")
            if fallback:
                record_fallback(db, trade, self.run_id, fallback)
            trade.status = "open"; trade.entry_order_id = order_id; trade.entry_premium = premium
            trade.entry_confirmed_at = datetime.now(timezone.utc)

    def exit_intent(self, signal):
        from trading.strategy_records import StrategyTrade
        with self.factory() as db:
            trade = db.get(StrategyTrade, self.trade_id, with_for_update=True)
            if trade.status != "open": raise RuntimeError("Position ownership changed")
            trade.updated_at = datetime.now(timezone.utc)
            trade.status = "exit_pending"; trade.exit_signal_time = signal.time
            trade.exit_reason = signal.reason; trade.exit_index = signal.index_price

    def exit_filled(self, order_id, premium):
        from trading.strategy_records import StrategyTrade
        with self.factory() as db:
            trade = db.get(StrategyTrade, self.trade_id, with_for_update=True)
            if trade.status != "exit_pending": raise RuntimeError("Exit reservation changed")
            trade.status = "closed"; trade.exit_order_id = order_id; trade.exit_premium = premium
            trade.exit_confirmed_at = datetime.now(timezone.utc)
            trade.gross_option_pnl = (premium - trade.entry_premium) * trade.quantity
            direction = Decimal(1) if trade.side == "CE" else Decimal(-1)
            trade.index_points = direction * (trade.exit_index - trade.entry_index)
        self.trade_id = None

    def heartbeat(self):
        from trading.strategy_records import StrategyRun
        with self.factory() as db:
            run = db.get(StrategyRun, self.run_id); run.heartbeat_at = run.updated_at = datetime.now(timezone.utc)

    def finish(self, status, error=None):
        from trading.strategy_records import StrategyRun
        with self.factory() as db:
            run = db.get(StrategyRun, self.run_id); run.status = status; run.error_message = error
            run.ended_at = run.heartbeat_at = run.updated_at = datetime.now(timezone.utc)


def available_noise_option(kite, instruments, atm, spot):
    """Only consider ATM and its immediate neighbours on the same option chain."""
    chain = {Decimal(str(i["strike"])): i for i in instruments
             if i.get("name") == "NIFTY" and i.get("expiry") == atm["expiry"]
             and i.get("instrument_type") == atm["instrument_type"]}
    strikes = sorted(chain)
    center = strikes.index(Decimal(str(atm["strike"])))
    nearby = strikes[max(0, center - 1):center + 2]
    occupied = {p["tradingsymbol"] for p in kite.positions()["net"]
                if p.get("exchange") == "NFO" and int(p["quantity"])}
    occupied.update(o["tradingsymbol"] for o in kite.orders()
                    if o.get("exchange") == "NFO"
                    and o.get("status") not in {"COMPLETE", "REJECTED", "CANCELLED"})
    for strike in sorted(nearby, key=lambda s: (abs(s - Decimal(str(spot))), s)):
        if chain[strike]["tradingsymbol"] not in occupied:
            return chain[strike]
    return None


class Executor:
    key, stop_tag = KEY, "NIFTYNOISESL"
    single_lot = False

    def __init__(self, kite, instruments, journal, user_id, live):
        self.kite, self.instruments, self.journal = kite, instruments, journal
        self.user_id, self.live, self.position = user_id, live, None
        self.last_stop = None

    def enter(self, signal, engine):
        # The signal is generated from the completed shared NIFTY minute candle.
        # Reuse that audited close for ATM selection instead of adding a second
        # quote request in the same burst as the option-premium quote.
        spot = signal.index_price
        contract = current_atm_option(self.instruments, datetime.now(IST).date(), signal.action[-2:], spot)
        if self.key == KEY:
            atm = contract
            contract = available_noise_option(self.kite, self.instruments, atm, spot)
            if contract is None:
                self.journal.event("ENTRY_SKIPPED", reason="nearby_contracts_occupied", atm=atm["tradingsymbol"])
                engine.reject()
                return False
            if contract != atm:
                self.journal.event("CONTRACT_SELECTED", reason="atm_occupied",
                                   atm=atm["tradingsymbol"], selected=contract["tradingsymbol"])
        lot_size = int(contract.get("lot_size") or 0)
        if lot_size < 1: raise RuntimeError("Invalid option lot size")
        if self.key != KEY and (self.live or not self.single_lot):
            assert_no_contract_orders(self.kite, contract)
            if contract_quantity(self.kite, contract):
                raise RuntimeError("Selected option contract is occupied")
        premium = fresh_price(self.kite, "NFO:" + contract["tradingsymbol"], datetime.now(IST))
        limits = None
        fallback = None
        if self.live:
            from trading.strategy_risk import check_new_entry
            # Validate the common live-entry guards before reading balance or
            # calculating a multi-lot order.  The final call below validates
            # the selected total quantity against the same allocation.
            limits = check_new_entry(self.user_id, self.key, datetime.now(IST).date(), premium, lot_size)
            quantity = allocated_quantity(contract, premium, limits, available_entry_funds(self.kite))
            if self.single_lot and quantity:
                quantity = lot_size
            if not quantity:
                # The one-lot strategy allocation and risk checks already passed.
                quantity = lot_size
                fallback = ConfirmedInsufficientFunds("Available balance cannot fund one lot")
            limits = check_new_entry(self.user_id, self.key, datetime.now(IST).date(), premium, quantity)
        else:
            quantity = lot_size
        if self.live and not fallback:
            from trading.entry_protection import protective_prices
            from trading.strategy_risk import RiskBlocked
            try:
                protective_prices(contract, premium, quantity, limits)
            except RiskBlocked as exc:
                self.journal.event("ENTRY_SKIPPED", reason="invalid_protective_stop",
                                   symbol=contract["tradingsymbol"], premium=premium,
                                   quantity=quantity, message=str(exc))
                log.warning("%s skipped before BUY: %s", self.key, exc)
                engine.reject()
                return False
        if self.live and not fallback and self.key == KEY:
            # Recheck after quote, funds and risk checks, before reserving a buy.
            try:
                assert_no_contract_orders(self.kite, contract)
                occupied = any(p.get("exchange") == "NFO"
                               and p.get("tradingsymbol") == contract["tradingsymbol"]
                               and int(p["quantity"]) for p in self.kite.positions()["net"])
            except UncertainOrder:
                occupied = True
            if occupied:
                self.journal.event("ENTRY_SKIPPED", reason="contract_became_occupied")
                engine.reject()
                return False
        if fallback:
            verify_flat(self.kite, contract)
        if fallback:
            self.journal.reserve_entry(signal, contract, quantity, paper=True)
        else:
            self.journal.reserve_entry(signal, contract, quantity)
        # The guardian must not mistake a broker fill awaiting journal
        # confirmation for a crashed runner. A lost DB session releases the lock.
        from trading.trade_execution_lock import trade_execution_lock
        lock = (trade_execution_lock(self.journal.trade_id)
                if self.live and not fallback
                else nullcontext(True))
        with lock as acquired:
            if not acquired:
                raise UncertainOrder("Guardian owns entry recovery")
            return self._enter_owned(engine, contract, quantity, premium, limits, fallback, spot)

    def _enter_owned(self, engine, contract, quantity, premium, limits, fallback, spot):
        order_id = None
        if self.live and not fallback:
            try:
                order_id, premium = confirmed_order(self.kite, contract, self.kite.TRANSACTION_TYPE_BUY,
                                                    quantity, self.journal)
            except ConfirmedInsufficientFunds as exc:
                verify_flat(self.kite, contract)
                fallback = exc
                premium = fresh_price(self.kite, "NFO:" + contract["tradingsymbol"], datetime.now(IST))
        if fallback:
            self.journal.entry_filled(None, premium, fallback=fallback)
        else:
            self.journal.entry_filled(order_id, premium)
        self.position = {"contract": contract, "quantity": quantity, "premium": premium,
                         "protection": None, "paper": not self.live or bool(fallback)}
        engine.confirm_entry()
        if not self.position["paper"]:
            from trading.entry_protection import protective_prices
            protection = None
            try:
                trigger, limit = protective_prices(contract, premium, quantity, limits)
                def submit_stop(price):
                    return self.kite.place_order(variety=self.kite.VARIETY_REGULAR, exchange="NFO",
                        tradingsymbol=contract["tradingsymbol"], transaction_type=self.kite.TRANSACTION_TYPE_SELL,
                        quantity=quantity, product=self.kite.PRODUCT_MIS, order_type=self.kite.ORDER_TYPE_SL,
                        trigger_price=float(trigger), price=float(price), validity=self.kite.VALIDITY_DAY,
                        tag=self.stop_tag)
                try:
                    protection = submit_stop(limit)
                except Exception as exc:
                    retry_limit = sl_limit_retry_price(exc, trigger, contract["tick_size"])
                    if retry_limit is None:
                        raise
                    log.warning("Broker rejected protective SL limit %s; retrying at exchange minimum +1%%: %s",
                                limit, retry_limit)
                    limit = retry_limit
                    protection = submit_stop(limit)
                status = self.kite.order_history(protection)[-1]["status"]
                # Kite can expose a newly accepted SL order as OPEN PENDING
                # while it is being acknowledged by the exchange.  It is not
                # a rejection and must remain in place as protection; treating
                # it as a failure caused an unnecessary cancellation attempt
                # (and, on broker internal-error responses, a failed run).
                if not protection_is_active(status):
                    raise RuntimeError(f"Protection order reached {status}")
                self.position["protection"] = str(protection)
                self.journal.event("PROTECTION_SUBMITTED", order_id=str(protection), trigger=trigger, limit=limit)
                if premium * quantity > limits.amount_allocated:
                    raise RuntimeError("Actual fill exceeded strategy allocation")
            except Exception as exc:
                if protection is not None:
                    self.kite.cancel_order(variety=self.kite.VARIETY_REGULAR, order_id=protection)
                    cancelled = self.kite.order_history(protection)[-1]["status"]
                    if cancelled != "CANCELLED":
                        raise UncertainOrder(
                            "Protection failure and cancellation is unconfirmed; position remains protected, reconcile") from exc
                emergency = NoiseSignal(f"EXIT_{engine.position}", datetime.now(IST), spot,
                                        "protection_failed")
                self.journal.exit_intent(emergency)
                emergency_id, emergency_price = confirmed_order(
                    self.kite, contract, self.kite.TRANSACTION_TYPE_SELL, quantity, self.journal)
                self.journal.exit_filled(emergency_id, emergency_price)
                self.position = None; engine.position = engine.pending = None
                raise RuntimeError("Protection failed after buy; emergency market exit confirmed") from exc
        return True

    def synchronize(self, engine):
        """Drop local ownership only after the guardian recorded a full exit."""
        if not self.live or not self.position or self.position["paper"]:
            return False
        from trading.strategy_records import StrategyTrade
        from trading.strategy_risk import confirmed_stop_time
        with self.journal.factory() as db:
            trade = db.get(StrategyTrade, self.journal.trade_id)
            if trade.status == "open":
                return False
            if trade.status == "exit_pending":
                return True
            self.last_stop = confirmed_stop_time(trade)
        self.position = self.journal.trade_id = None
        engine.position = engine.pending = None
        if self.single_lot:  # Opening Ride has exactly one opening decision.
            engine.done = "broker_stop"
        return False

    def exit(self, signal, engine):
        if not self.live or (self.position and self.position["paper"]) or not isinstance(self.journal, Journal):
            return self._exit_owned(signal, engine)
        from trading.trade_execution_lock import trade_execution_lock
        from trading.strategy_records import StrategyTrade
        with trade_execution_lock(self.journal.trade_id) as acquired:
            if not acquired:
                raise UncertainOrder("Guardian owns exit; verify completion")
            with self.journal.factory() as db:
                trade = db.get(StrategyTrade, self.journal.trade_id)
                if trade.status == "closed":
                    from trading.strategy_risk import confirmed_stop_time
                    self.last_stop = confirmed_stop_time(trade)
                    self.position = None
                    self.journal.trade_id = None
                    engine.confirm_exit()
                    return
            return self._exit_owned(signal, engine)

    def _exit_owned(self, signal, engine):
        if not self.position: raise RuntimeError("No owned strategy position")
        contract = self.position["contract"]; quantity = self.position["quantity"]
        self.journal.exit_intent(signal)
        if self.live and not self.position["paper"]:
            if contract_quantity(self.kite, contract) != quantity:
                raise UncertainOrder("Broker position differs from strategy ownership")
            protection = self.position["protection"]
            if protection:
                self.kite.cancel_order(variety=self.kite.VARIETY_REGULAR, order_id=protection)
                state = self.kite.order_history(protection)[-1]["status"]
                if state != "CANCELLED": raise UncertainOrder("Protection cancellation unconfirmed")
            order_id, premium = confirmed_order(self.kite, contract, self.kite.TRANSACTION_TYPE_SELL,
                                                quantity, self.journal)
        else:
            order_id = None
            premium = fresh_price(self.kite, "NFO:" + contract["tradingsymbol"], datetime.now(IST))
        self.journal.exit_filled(order_id, premium); self.position = None; engine.confirm_exit()


def run_session(kite, user_id, factory, *, live=False, poll_seconds=3, now_fn=None, sleep_fn=sleeping.sleep):
    now_fn = now_fn or (lambda: datetime.now(IST)); today = now_fn().date()
    history, previous_close = load_history(factory, today)
    engine = NoiseAreaMomentum(history, previous_close)
    journal = Journal(factory, user_id, today, live)
    executor = Executor(kite, [row for row in kite.instruments("NFO") if row.get("name") == "NIFTY"], journal, user_id, live)
    feed = MinuteFeed(kite, factory=factory); last = None
    try:
        while True:
            now = now_fn()
            if now.date() != today: raise RuntimeError("Session changed with runner active")
            if executor.synchronize(engine):
                journal.heartbeat(); sleep_fn(poll_seconds); continue
            for row in feed.read(now, after=last):
                stamp = row["date"]; last = stamp
                if engine.session_open is None:
                    if stamp.time() != time(9, 15): raise RuntimeError("Missing current session opening minute")
                    engine.start_session(stamp, row["open"])
                signal = engine.on_minute(stamp, row["close"])
                if signal and signal.action.startswith("BUY_"):
                    if executor.last_stop and signal.time <= executor.last_stop:
                        engine.reject()
                        continue
                    if executor.enter(signal, engine) is False:
                        journal.finish("completed", "Entry rejected before submission; no position was opened")
                        return
                elif signal and signal.action.startswith("EXIT_"): executor.exit(signal, engine)
            if now.time() >= time(15, 16) and not executor.position:
                journal.finish("completed"); return
            journal.heartbeat(); sleep_fn(poll_seconds)
    except BaseException as exc:
        journal.event("RECONCILE_REQUIRED", reason=type(exc).__name__)
        journal.finish("stopped" if isinstance(exc, KeyboardInterrupt) else "failed", str(exc)[:2000])
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", type=int, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--poll-seconds", type=int, default=3)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    from trading.database import get_db
    from trading.user_token import connect_strategy_session
    from market.trading_calendar import is_nse_trading_day
    now = datetime.now(IST)
    with get_db() as db: trading_day = is_nse_trading_day(now.date(), db)
    if not args.check and (not trading_day or not startup_allowed(now)):
        print("No session started: schedule before 09:40 IST on an NSE trading day."); return
    kite, user_id = connect_strategy_session(log, args.user_id, check=args.check,
        deadline=datetime.combine(now.date(), START_CUTOFF, IST))
    if args.check:
        history, previous = load_history(get_db, now.date())
        print({"strategy": KEY, "version": VERSION, "mode": "live" if args.live else "paper",
               "orders": "DISABLED", "history_sessions": min(map(len, history.values())),
               "previous_close": str(previous), "trading_day": trading_day})
        return
    run_session(kite, user_id, get_db, live=args.live, poll_seconds=args.poll_seconds)


if __name__ == "__main__":
    main()
