from datetime import datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

try:
    from sqlalchemy.orm import DeclarativeBase  # noqa: F401
except ImportError:
    pytest.skip("Live runner tests require the production SQLAlchemy 2 runtime", allow_module_level=True)

from trading.funds_fallback import ConfirmedInsufficientFunds
from nifty_noise_area_live import (allocated_quantity,
                                   available_entry_funds, confirmed_order, protection_is_active,
                                   sl_limit_retry_price, startup_allowed)
from strategies.nifty_opening_range import IST
from trading.reference_live_execution import UncertainOrder


def test_live_start_requires_early_session_window():
    assert startup_allowed(datetime(2026, 11, 10, 9, 20, tzinfo=IST))
    assert not startup_allowed(datetime(2026, 11, 10, 9, 40, tzinfo=IST))


def test_sl_limit_retry_uses_one_percent_above_broker_minimum_on_tick():
    message = "Consider increasing the limit price above Rs. 92.30."
    assert sl_limit_retry_price(message, Decimal("115.40"), Decimal("0.05")) == Decimal("93.25")


def test_sl_limit_retry_rejects_unknown_or_invalid_broker_minimum():
    assert sl_limit_retry_price("connection timed out", Decimal("115.40"), Decimal("0.05")) is None
    assert sl_limit_retry_price("increasing the limit price above Rs. 115.40", Decimal("115.40"), Decimal("0.05")) is None


def test_exchange_acknowledgement_keeps_protection_active():
    assert protection_is_active("OPEN PENDING")
    assert protection_is_active("TRIGGER PENDING")
    assert not protection_is_active("REJECTED")


def test_entry_quantity_uses_allocation_and_available_funds_in_whole_lots():
    contract = {"lot_size": 50}
    limits = Mock(amount_allocated=Decimal("50000"))
    # ₹100 premium × 50 units × 1.10 cushion = ₹5,500 per lot.
    assert allocated_quantity(contract, Decimal("100"), limits, Decimal("50000")) == 450
    assert allocated_quantity(contract, Decimal("100"), limits, Decimal("16000")) == 100


def test_entry_funds_uses_the_lowest_broker_cash_figure():
    kite = Mock()
    kite.margins.return_value = {"net": 50000,
                                 "available": {"cash": 48000, "live_balance": 45000}}
    assert available_entry_funds(kite) == Decimal("45000")


def test_confirmed_order_submits_once_and_requires_full_fill():
    kite = Mock(); kite.VARIETY_REGULAR = "regular"; kite.PRODUCT_MIS = "MIS"
    kite.ORDER_TYPE_MARKET = "MARKET"; kite.VALIDITY_DAY = "DAY"
    kite.place_order.return_value = "order-1"
    kite.order_history.return_value = [{"status": "COMPLETE", "average_price": 100,
                                        "filled_quantity": 65}]
    journal = Mock(); contract = {"tradingsymbol": "NIFTYCE"}
    order, price = confirmed_order(kite, contract, "BUY", 65, journal)
    assert order == "order-1" and str(price) == "100"
    kite.place_order.assert_called_once()


def test_rejected_order_is_never_retried():
    kite = Mock(); kite.VARIETY_REGULAR = "regular"; kite.PRODUCT_MIS = "MIS"
    kite.ORDER_TYPE_MARKET = "MARKET"; kite.VALIDITY_DAY = "DAY"
    kite.place_order.return_value = "order-1"
    kite.order_history.return_value = [{"status": "REJECTED"}]
    with pytest.raises(UncertainOrder):
        confirmed_order(kite, {"tradingsymbol": "NIFTYPE"}, "BUY", 65, Mock())
    kite.place_order.assert_called_once()


def test_insufficient_funds_rejection_is_known_not_submitted():
    kite = Mock(); kite.VARIETY_REGULAR = "regular"; kite.PRODUCT_MIS = "MIS"
    kite.ORDER_TYPE_MARKET = "MARKET"; kite.VALIDITY_DAY = "DAY"
    kite.TRANSACTION_TYPE_BUY = "BUY"
    kite.orders.return_value = []
    kite.place_order.side_effect = type("MarginException", (Exception,), {})("Insufficient funds in account")
    with pytest.raises(ConfirmedInsufficientFunds):
        confirmed_order(kite, {"tradingsymbol": "NIFTYPE"}, "BUY", 65, Mock())
    kite.place_order.assert_called_once()
