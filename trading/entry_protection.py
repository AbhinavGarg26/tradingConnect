"""Validate the existing Groww ORB and Noise Area stop, without broker I/O."""
from decimal import Decimal, DecimalException

from trading.strategy_risk import RiskBlocked, stop_limit_prices


def protective_prices(contract, premium, quantity, limits):
    """Run before reservation and again at the actual fill, never reuse an estimate."""
    try:
        tick = Decimal(str(contract.get("tick_size")))
        if not tick.is_finite() or tick <= 0 or not premium.is_finite():
            raise RiskBlocked("Invalid protective stop tick or premium")
        trigger, limit = stop_limit_prices(
            premium, limits.risk_per_trade, quantity, tick, limits.stop_limit_buffer_pct)
        if not 0 < limit < trigger < premium:
            raise RiskBlocked("Protective sell stop must be below the entry premium")
        return trigger, limit
    except DecimalException as exc:
        raise RiskBlocked("Invalid protective stop inputs") from exc
