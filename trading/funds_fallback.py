"""Paper execution is allowed only for an unfunded, unfilled entry."""
from datetime import datetime, timezone

REASON = "insufficient_funds_paper_fallback"
FINAL = {"COMPLETE", "REJECTED", "CANCELLED"}


class UncertainOrder(RuntimeError):
    pass


class ConfirmedInsufficientFunds(RuntimeError):
    def __init__(self, message, order_id=None):
        super().__init__(str(message))
        self.order_id = str(order_id) if order_id else None


def funds_message(message):
    value = str(message or "").lower()
    return any(term in value for term in (
        "insufficient fund", "insufficient cash", "insufficient balance",
        "insufficient margin", "margin exceeds", "not enough funds",
    ))


def rejected_funds(order, order_id=None):
    """Kite may leave pending_quantity nonzero on a terminal zero-fill rejection."""
    message = order.get("status_message") or order.get("status_message_raw")
    if (order.get("status") == "REJECTED" and order.get("filled_quantity") == 0
            and funds_message(message)):
        return ConfirmedInsufficientFunds(message, order_id or order.get("order_id"))
    return None


def placement_refusal(kite, contract, quantity, tag, started, exc, *, product="MIS"):
    """Resolve only a placement failure. Never infer rejection from an empty book."""
    margin_error = type(exc).__name__ == "MarginException"
    if not margin_error and not funds_message(exc):
        return None
    from market.kite_orders import matching_entries
    candidates = matching_entries(kite, contract, quantity, started, tag=tag, product=product)
    if candidates:
        if len(candidates) == 1 and candidates[0].get("order_id"):
            return rejected_funds(candidates[0])
        return None
    if margin_error:
        return ConfirmedInsufficientFunds(exc)
    return None


def verify_flat(kite, contract):
    symbol = contract["tradingsymbol"]
    for row in kite.orders():
        if (row.get("exchange") == "NFO" and row.get("tradingsymbol") == symbol
                and row.get("status") not in FINAL):
            raise UncertainOrder("Pending order on contract; paper fallback forbidden")
    for row in kite.positions()["net"]:
        if (row.get("exchange") == "NFO" and row.get("tradingsymbol") == symbol
                and int(row["quantity"]) != 0):
            raise UncertainOrder("Position exists on contract; paper fallback forbidden")


def record_fallback(db, trade, run_id, refusal):
    """Convert a locked entry reservation in the same transaction as its simulated fill."""
    from trading.strategy_records import StrategyEvent
    if (trade.strategy_run_id != run_id or trade.status != "entry_pending"
            or trade.mode not in ("live", "paper") or trade.entry_confirmed_at
            or trade.protection_order_id or trade.exit_order_id
            or trade.entry_order_id not in (None, refusal.order_id)):
        raise UncertainOrder("Reservation changed before paper fallback")
    trade.mode = "paper"
    trade.entry_order_id = None
    trade.error_message = "Paper fallback: " + str(refusal)[:1500]
    db.add(StrategyEvent(strategy_run_id=run_id, strategy_trade_id=trade.id,
        occurred_at=datetime.now(timezone.utc), action="PAPER_FALLBACK", reason=REASON,
        details=dict(mode="paper", symbol=trade.option_symbol, quantity=trade.quantity,
                     rejected_order_id=refusal.order_id, filled_quantity=0,
                     message=str(refusal)[:1500], fill_source="quote_simulation")))
