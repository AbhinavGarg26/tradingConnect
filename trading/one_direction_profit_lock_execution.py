"""Paper and protected-live execution for One Direction Profit Lock."""
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_CEILING

from strategies.nifty_opening_range import current_atm_option
from trading.funds_fallback import ConfirmedInsufficientFunds, verify_flat
from trading.one_direction_profit_lock_journal import KEY
from trading.reference_live_execution import (
    FINAL, UncertainOrder, assert_no_contract_orders, confirm_market_order,
    contract_quantity, fresh_price,
)
from trading.strategy_risk import RiskBlocked, check_new_entry, stop_limit_prices
from trading.trade_execution_lock import trade_execution_lock

log = logging.getLogger(__name__)
ENTRY_TAG = "ODPROFITV21"
STOP_TAG = "ODPROFITSL"


def option_book(kite, contract, now, *, max_age_seconds=20):
    key = "NFO:" + contract["tradingsymbol"]
    quote = kite.quote([key]).get(key) or {}
    timestamp = quote.get("timestamp")
    if not isinstance(timestamp, datetime): raise RuntimeError("Option quote timestamp missing")
    if timestamp.tzinfo is None: timestamp = timestamp.replace(tzinfo=now.tzinfo)
    if not -5 <= (now - timestamp).total_seconds() <= max_age_seconds:
        raise RuntimeError("Option quote is stale")
    depth = quote.get("depth") or {}
    buys, sells = depth.get("buy") or [], depth.get("sell") or []
    bid = Decimal(str(buys[0].get("price") or 0)) if buys else Decimal(0)
    ask = Decimal(str(sells[0].get("price") or 0)) if sells else Decimal(0)
    if bid <= 0 or ask <= 0 or ask < bid: raise RuntimeError("Executable option bid/ask unavailable")
    return {"bid": bid, "ask": ask, "spread": ask - bid, "timestamp": timestamp}


@dataclass
class ProfitPosition:
    contract: dict
    quantity: int
    entry: Decimal
    peak: Decimal
    stop: Decimal
    paper: bool


def initial_stop_prices(premium, quantity, tick, limits, gate):
    """Keep a representable rupee stop, falling back to the strategy's initial stop."""
    risk = limits.risk_per_trade
    try:
        trigger, limit = stop_limit_prices(premium, risk, quantity, tick, limits.stop_limit_buffer_pct)
    except RiskBlocked:
        # The maximum loss may exceed the lot value on expiry day. The
        # strategy's percentage stop is tighter and uses the same tick rules.
        fallback_risk = (premium - gate.initial_stop(premium)) * quantity
        if not 0 < fallback_risk < risk:
            raise
        trigger, limit = stop_limit_prices(
            premium, fallback_risk, quantity, tick, limits.stop_limit_buffer_pct)
    if trigger >= premium:
        raise RiskBlocked("Initial stop must be below the option premium")
    return trigger, limit


def stop_state(kite, order_id, *, expected=None):
    """Poll the same order through exchange acknowledgement, including modifications."""
    last = {}
    for attempt in range(10):
        if attempt:
            time.sleep(0.3)
        try:
            history = kite.order_history(order_id)
            last = history[-1] if history else {}
        except Exception as exc:
            log.warning("Stop %s history unavailable (%s)", order_id, type(exc).__name__)
            last = {}
        if not last or (attempt == 9 and last.get("status") not in FINAL):
            try:
                last = next((o for o in kite.orders() if str(o.get("order_id")) == str(order_id)), last)
            except Exception:
                pass
        status = last.get("status")
        if status in FINAL or int(last.get("filled_quantity") or 0):
            return last
        if status in {"TRIGGER PENDING", "OPEN"}:
            if expected is None or matches_prices(last, *expected):
                return last
    return last


def matches_prices(order, trigger, limit):
    return (Decimal(str(order.get("trigger_price") or 0)) == trigger
            and Decimal(str(order.get("price") or 0)) == limit)


def place_profit_stop(kite, contract, quantity, trigger, limit, journal):
    """Called under the trade lock. Replace only a proven inactive, unfilled stop."""
    for attempt in range(2):
        if attempt:
            trade = journal.trade_snapshot()
            if not trade or trade.status != "open" or str(trade.protection_order_id) != str(order_id):
                raise UncertainOrder("Stop ownership changed")
            positions = [p for p in kite.positions()["net"] if p.get("exchange") == "NFO"
                         and p.get("tradingsymbol") == contract["tradingsymbol"] and int(p["quantity"])]
            if (len(positions) != 1 or positions[0]["product"] != kite.PRODUCT_MIS
                    or int(positions[0]["quantity"]) != quantity):
                raise UncertainOrder("Position changed before stop replacement")
            assert_no_contract_orders(kite, contract)
            journal.event("PROTECTION_RETRY", state["status"], details={"old_order_id": str(order_id)})
        order_id = kite.place_order(
            variety=kite.VARIETY_REGULAR, exchange="NFO",
            tradingsymbol=contract["tradingsymbol"], transaction_type=kite.TRANSACTION_TYPE_SELL,
            quantity=quantity, product=kite.PRODUCT_MIS, order_type=kite.ORDER_TYPE_SL,
            trigger_price=float(trigger), price=float(limit), validity=kite.VALIDITY_DAY,
            tag=STOP_TAG,
        )
        if not order_id:
            raise UncertainOrder("Missing protective stop acknowledgement")
        journal.protection_submitted(order_id, trigger, limit)
        state = stop_state(kite, order_id)
        status = state.get("status")
        if int(state.get("filled_quantity") or 0):
            # The locked exit path reconciles a filled stop before any further sale.
            raise UncertainOrder("Stop already has executions")
        if status in {"TRIGGER PENDING", "OPEN"}:
            return str(order_id)
        if status not in {"CANCELLED", "REJECTED"} or state.get("filled_quantity") is None:
            break
    raise UncertainOrder(f"Profit Lock stop {order_id} not confirmed ({status})")


class ProfitLockExecutor:
    def __init__(self, kite, instruments, journal, user_id, *, live, now_fn):
        self.kite, self.instruments, self.journal, self.user_id = kite, instruments, journal, user_id
        self.live, self.now_fn, self.position = live, now_fn, None

    def restore(self, runtime):
        trade = self.journal.trade_snapshot()
        if trade is None: return None
        if trade.status == "reconcile": raise UncertainOrder("Persisted Profit Lock trade requires reconciliation")
        contract = next((item for item in self.instruments
                         if item.get("tradingsymbol") == trade.option_symbol), None)
        if contract is None: raise UncertainOrder("Persisted option contract is no longer listed")
        paper = not self.live or trade.mode == "paper"
        if trade.status == "exit_pending":
            if paper: raise UncertainOrder("Paper exit was interrupted; reconcile recorded quote")
            return None  # Guardian owns live pending-exit recovery.
        if trade.status not in {"open", "entry_pending"}:
            raise UncertainOrder(f"Unexpected persisted trade status {trade.status}")
        if trade.status == "entry_pending":
            raise UncertainOrder("Interrupted entry requires broker reconciliation")
        if not paper:
            quantity = contract_quantity(self.kite, contract)
            if quantity != trade.quantity: raise UncertainOrder("Broker quantity differs from durable journal")
            state = stop_state(self.kite, trade.protection_order_id) if trade.protection_order_id else {}
            if state.get("status") not in {"TRIGGER PENDING", "OPEN"} or int(state.get("filled_quantity") or 0):
                raise UncertainOrder("Durable trade has no active broker protection")
        self.position = ProfitPosition(
            contract, trade.quantity, Decimal(trade.entry_premium),
            Decimal(str(runtime.get("peak", trade.entry_premium))), Decimal(trade.current_stop),
            paper,
        )
        return self.position

    def enter(self, side, snapshot, gate):
        if self.position: raise RuntimeError("Profit Lock already owns a position")
        now = self.now_fn()
        spot = fresh_price(self.kite, "NSE:NIFTY 50", now)
        contract = current_atm_option(self.instruments, now.date(), side, spot)
        quantity = int(contract.get("lot_size") or 0)
        if quantity < 1: raise RuntimeError("Invalid exchange lot size")
        assert_no_contract_orders(self.kite, contract)
        if contract_quantity(self.kite, contract): raise UncertainOrder("Selected option contract is occupied")
        book = option_book(self.kite, contract, now)
        premium = book["ask"]
        self.journal.event("OPTION_BOOK", "entry_quote", details=book)
        initial_stop = gate.initial_stop(premium)
        if self.live:
            tick = Decimal(str(contract["tick_size"]))
            try:
                limits = check_new_entry(self.user_id, KEY, now.date(), premium, quantity)
                trigger, _ = initial_stop_prices(premium, quantity, tick, limits, gate)
                if trigger >= book["bid"]:
                    raise RiskBlocked("Bid is already at or below the planned stop")
            except RiskBlocked as exc:
                self.journal.event("ENTRY_SKIPPED", "risk_blocked", details={
                    "symbol": contract["tradingsymbol"], "premium": premium, "reason": str(exc)})
                log.warning("Profit Lock entry skipped: %s", exc)
                return None
        self.journal.reserve_entry(side, snapshot, contract, quantity, premium)
        order_id = None
        fallback = None
        if self.live:
            try:
                order_id, premium = confirm_market_order(
                    self.kite, contract, self.kite.TRANSACTION_TYPE_BUY, quantity, self.journal,
                    tag=ENTRY_TAG,
                )
            except ConfirmedInsufficientFunds as exc:
                verify_flat(self.kite, contract)
                fallback = exc
                premium = option_book(self.kite, contract, self.now_fn())["ask"]
                initial_stop = gate.initial_stop(premium)
        if self.live and not fallback:
            try:
                trigger, limit = initial_stop_prices(premium, quantity, tick, limits, gate)
            except Exception:
                # Record the actual fill even if slippage invalidated the preflight.
                from strategy_guardian import emergency_exit
                self.journal.entry_filled(order_id, premium, None)
                emergency_exit(self.kite, self.journal.trade_snapshot(), "invalid_post_fill_stop")
                raise
            initial_stop = trigger
        self.journal.entry_filled(order_id, premium, initial_stop, fallback=fallback)
        self.position = ProfitPosition(contract, quantity, premium, premium, initial_stop, not self.live or bool(fallback))
        gate.record_entry(side, snapshot)
        if not self.position.paper:
            try:
                with trade_execution_lock(self.journal.trade_id) as acquired:
                    if not acquired: raise UncertainOrder("Guardian owns post-fill reconciliation")
                    place_profit_stop(self.kite, contract, quantity, trigger, limit, self.journal)
                    if premium * quantity > limits.amount_allocated:
                        raise UncertainOrder("Confirmed premium exceeds allocated capital")
            except Exception as exc:
                from strategy_guardian import emergency_exit
                trade = self.journal.trade_snapshot()
                if trade and trade.status == "open": emergency_exit(self.kite, trade, "broker_protection_failed")
                raise UncertainOrder("Protection failed; emergency handling attempted") from exc
        return self.position

    def exit(self, reason, snapshot):
        position = self.position
        if position is None: raise RuntimeError("No Profit Lock position")
        self.journal.exit_intent(reason, snapshot)
        if position.paper:
            order_id = None
            book = option_book(self.kite, position.contract, self.now_fn())
            premium = book["bid"]
            self.journal.event("OPTION_BOOK", "exit_quote", details=book)
        else:
            from strategy_guardian import cancel_protection, finish_exit
            with trade_execution_lock(self.journal.trade_id) as acquired:
                if not acquired: return None
                trade = self.journal.trade_snapshot()
                completed = cancel_protection(self.kite, trade)
                if completed is not None:
                    finish_exit(trade.id, trade.protection_order_id, completed["average_price"], "broker_stop")
                    premium = Decimal(str(completed["average_price"])); self.position = None
                    return (premium - position.entry) * position.quantity
                assert_no_contract_orders(self.kite, position.contract)
                if contract_quantity(self.kite, position.contract) != position.quantity:
                    raise UncertainOrder("Position changed after stop cancellation")
                order_id, premium = confirm_market_order(
                    self.kite, position.contract, self.kite.TRANSACTION_TYPE_SELL,
                    position.quantity, self.journal, exit_order=True, tag=ENTRY_TAG,
                )
        pnl = self.journal.exit_filled(order_id, premium)
        self.position = None
        return pnl

    def synchronize(self, gate):
        if not self.live or self.position is None or self.position.paper is True: return False
        trade = self.journal.trade_snapshot()
        if trade.status == "closed":
            if trade.gross_option_pnl is None:
                raise UncertainOrder("Closed broker trade is missing its realized P&L")
            gate.record_closed_trade(trade.gross_option_pnl)
            gate.record_exit(self.now_fn())
            self.journal.save_state(gate.state(), {})
            self.position = None
            self.journal.trade_id = None
            return True
        if trade.status == "exit_pending": return True
        if trade.status != "open": raise UncertainOrder(f"Trade is {trade.status}; reconcile")
        return False

    def trail_stop(self, stop, peak):
        if self.position is None or stop <= self.position.stop: return
        if not self.live or self.position.paper:
            self.journal.update_profit_stop(stop, peak); self.position.stop = stop; return
        from trading.strategy_risk import load_limits
        limits = load_limits(self.user_id, KEY)
        tick = Decimal(str(self.position.contract["tick_size"]))
        trigger = (Decimal(stop) / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        limit = ((trigger * (Decimal(1) - limits.stop_limit_buffer_pct / Decimal(100))) / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        trade = self.journal.trade_snapshot()
        if not trade.protection_order_id or limit <= 0 or limit >= trigger:
            raise UncertainOrder("Cannot safely trail broker protection")
        with trade_execution_lock(trade.id) as acquired:
            if not acquired: return
            try:
                self.kite.modify_order(
                    variety=self.kite.VARIETY_REGULAR, order_id=trade.protection_order_id,
                    order_type=self.kite.ORDER_TYPE_SL, trigger_price=float(trigger), price=float(limit),
                )
            except Exception as exc:
                log.warning("Checking existing stop after modify error (%s)", type(exc).__name__)
            state = stop_state(self.kite, trade.protection_order_id, expected=(trigger, limit))
            if state.get("status") not in {"TRIGGER PENDING", "OPEN"} or int(state.get("filled_quantity") or 0):
                log.warning("Stop change pending guardian verification for trade %s", trade.id)
                return
            if not matches_prices(state, trigger, limit):
                log.warning("Retaining existing broker stop for trade %s, retry next cycle", trade.id)
                return
            self.journal.protection_submitted(trade.protection_order_id, trigger, limit)
            self.journal.update_profit_stop(trigger, peak); self.position.stop = trigger
