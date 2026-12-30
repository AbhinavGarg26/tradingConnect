"""Shared long-option stop calculation for protected live strategies."""
from decimal import Decimal, DecimalException

from trading.strategy_risk import RiskBlocked, option_risk, stop_limit_prices


def exchange_lots(contract, quantity):
    size = contract.get("lot_size")
    if not isinstance(size, int) or size <= 0 or quantity <= 0 or quantity % size:
        raise RiskBlocked("Expected a positive whole number of exchange lots")
    return quantity // size


def protective_prices(contract, premium, quantity, limits):
    """Run before reservation and again at the actual fill, never reuse an estimate."""
    try:
        tick = Decimal(str(contract.get("tick_size")))
        if not tick.is_finite() or tick <= 0 or not premium.is_finite():
            raise RiskBlocked("Invalid protective stop tick or premium")
        risk = option_risk(premium, quantity, exchange_lots(contract, quantity), limits.risk_per_trade)
        trigger, limit = stop_limit_prices(
            premium, risk, quantity, tick, limits.stop_limit_buffer_pct)
        if not 0 < limit < trigger < premium:
            raise RiskBlocked("Protective sell stop must be below the entry premium")
        return trigger, limit
    except DecimalException as exc:
        raise RiskBlocked("Invalid protective stop inputs") from exc
