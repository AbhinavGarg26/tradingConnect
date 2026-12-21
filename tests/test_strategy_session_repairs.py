from datetime import date, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from nifty_noise_area_live import available_noise_option, IST
from nifty_15m_live import rejected_breakout_entry
from trading.one_direction_profit_lock_execution import place_profit_stop, stop_state
from trading.reference_live_execution import UncertainOrder
from analytics.trade_reconciliation import reconcile_broker_day_pnl
from market.groww_position_risk import GrowwMarketExitExecutor
from market.recovery_gtt_executor import GrowwRateLimited
from market.market_exit import MarketExitExecutor


@pytest.fixture
def broker():
    kite = Mock(PRODUCT_MIS="MIS")
    kite.place_order.side_effect = ["first", "second"]
    kite.orders.return_value = []
    kite.positions.return_value = {"net": [dict(exchange="NFO", product="MIS",
                                               tradingsymbol="PE", quantity=65)]}
    return kite


def protect(kite):
    journal = Mock()
    journal.trade_snapshot.return_value = SimpleNamespace(status="open", protection_order_id="first")
    with patch("trading.one_direction_profit_lock_execution.time.sleep"):
        return place_profit_stop(kite, {"tradingsymbol": "PE"}, 65, D("14"), D("11.50"), journal)


@pytest.mark.parametrize("initial", [[{"status": "OPEN PENDING"}], [], TimeoutError()])
def test_waits_for_the_original_stop(broker, initial):
    broker.order_history.side_effect = [initial, [{"status": "TRIGGER PENDING", "filled_quantity": 0}]]
    assert protect(broker) == "first"
    broker.place_order.assert_called_once()
    broker.cancel_order.assert_not_called()


def test_replaces_only_confirmed_inactive_stop(broker):
    broker.order_history.side_effect = [[dict(status="REJECTED", filled_quantity=0)],
                                        [dict(status="TRIGGER PENDING", filled_quantity=0)]]
    assert protect(broker) == "second"
    assert broker.place_order.call_count == 2
    broker.cancel_order.assert_not_called()


@pytest.mark.parametrize("status,filled", [("OPEN PENDING", 0), ("CANCELLED", 20),
                                          ("COMPLETE", 65), ("REJECTED", None)])
def test_no_duplicate_sell_on_unknown_or_executed_stop(broker, status, filled):
    broker.order_history.return_value = [dict(status=status, filled_quantity=filled)]
    with pytest.raises(UncertainOrder):
        protect(broker)
    broker.place_order.assert_called_once()


@pytest.mark.parametrize("conflict", ["other_order", "changed_position"])
def test_no_replacement_after_ownership_change(broker, conflict):
    broker.order_history.return_value = [dict(status="CANCELLED", filled_quantity=0)]
    if conflict == "other_order":
        broker.orders.return_value = [dict(exchange="NFO", tradingsymbol="PE", status="OPEN")]
    else:
        broker.positions.return_value = {"net": []}
    with pytest.raises(UncertainOrder):
        protect(broker)
    broker.place_order.assert_called_once()


def test_trailing_stop_waits_for_correct_prices(broker):
    broker.order_history.side_effect = [
        [dict(status="TRIGGER PENDING", trigger_price=14, price=11.5)],
        [dict(status="MODIFY PENDING")],
        [dict(status="TRIGGER PENDING", trigger_price=18, price=16)]]
    with patch("trading.one_direction_profit_lock_execution.time.sleep"):
        assert stop_state(broker, "first", expected=(D(18), D(16)))["price"] == 16


@pytest.mark.parametrize("spot,occupied,want", [(100, [], 100), (101, [100], 150),
    (99, [100], 50), (100, [100], 50), (99, [50, 100], 150), (101, [50, 100, 150], None)])
def test_neighbouring_noise_strikes_only(broker, spot, occupied, want):
    chain = [dict(name="NIFTY", instrument_type="PE", expiry=date(2026,12,22),
                  strike=s, tradingsymbol=str(s)) for s in [50,100,150,200]]
    chain.extend([dict(chain[1], instrument_type="CE", tradingsymbol="other"),
                  dict(chain[1], expiry=date(2026,12,29), tradingsymbol="next")])
    broker.positions.return_value = {"net": [dict(exchange="NFO", tradingsymbol=str(s), quantity=-65)
                                             for s in occupied[:1]]}
    broker.orders.return_value = [dict(exchange="NFO", tradingsymbol=str(s), status="OPEN PENDING")
                                  for s in occupied[1:]]
    result = available_noise_option(broker, chain, chain[1], D(spot))
    assert (result["strike"] if result else None) == want
    if result:
        assert result["tradingsymbol"] == str(want)


def test_only_one_matching_zero_fill_rejection_can_be_released(broker):
    now = datetime(2026,12,21,13,45,6,tzinfo=IST)
    order = dict(exchange="NFO", product="MIS", tradingsymbol="PE", transaction_type="BUY",
                 quantity=65, filled_quantity=0, pending_quantity=65, status="REJECTED", order_id="a",
                 tag="NIFTY15BREAKOUT", order_timestamp=now.replace(tzinfo=None))
    for rows in [[order], [order, order], [dict(order, filled_quantity=1)],
                 [dict(order, order_timestamp=now.replace(hour=12))], [dict(order, status="OPEN")]]:
        broker.orders.return_value = rows
        result = rejected_breakout_entry(broker, {"tradingsymbol": "PE"}, 65, now)
        assert result == (order if rows == [order] else None)


def test_combines_products_for_symbol_pnl():
    db = Mock()
    db.execute.return_value.scalar.return_value = None
    db.execute.return_value.scalar_one.return_value = D("5411.25")
    products = [dict(tradingsymbol="PE", product=product, quantity=0, day_buy_quantity=qty,
                day_sell_quantity=qty, day_sell_value=10000+pnl, day_buy_value=10000)
                for product, qty, pnl in [("MIS",65,55.25), ("NRML",9750,5356)]]
    with patch("analytics.trade_reconciliation.logger.error") as error:
        reconcile_broker_day_pnl(db,1,"x",datetime(2026,12,21),products)
        error.assert_not_called()
        db.execute.return_value.scalar_one.assert_called_once()
        products[0]["day_sell_value"] += 10
        reconcile_broker_day_pnl(db,1,"x",datetime(2026,12,21),products)
        error.assert_called_once()


def test_groww_order_pages_and_network_retry():
    client = GrowwMarketExitExecutor("test", Mock(), 1)
    client._get_once = Mock(side_effect=[BrokenPipeError(), {"order_list": [{}]*100}, {"order_list": [{}]}])
    with patch("market.recovery_gtt_executor.time.sleep"):
        assert len(client.segment_orders("FNO")) == 101
    client._get_once = Mock(side_effect=GrowwRateLimited())
    with pytest.raises(GrowwRateLimited):
        client.segment_orders("FNO")
    client._get_once.assert_called_once()


def test_completed_profit_exit_is_never_cancelled(broker):
    position = dict(tradingsymbol="PE", exchange="NFO", product="MIS", quantity=65)
    executor = MarketExitExecutor(broker, Mock())
    key = executor._position_key(position)
    executor._submitted_orders[key] = "done"
    executor._submitted_order_types[key] = broker.ORDER_TYPE_LIMIT
    broker.orders.return_value = [dict(order_id="done", status="COMPLETE")]
    assert executor.exit_position(position, "PROFIT_LADDER_STOP") == "done"
    broker.cancel_order.assert_not_called()
    broker.place_order.assert_not_called()
