from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from kiteconnect.exceptions import NetworkException

from nifty_15m_env import load_nifty_environment
load_nifty_environment()

import analytics.trade_reconciliation as audit
import trading.one_direction_profit_lock_execution as execution
from market.entry_price_tracker import CurrentEntryPriceTracker
from market.market_exit import MarketExitExecutor
from market.market_positions import _confirmed_flat
from market.position_stops import PositionStopTracker
from market.recovery_gtt_executor import ZerodhaRecoveryGttExecutor
from strategies.one_direction_profit_lock import OneDirectionProfitLock
from tests.test_entry_price_tracker import fill
from tests.test_market_exit import FakeKite, POSITION
from trading.kite_reads import coordinate_reads
from trading.strategy_risk import RiskBlocked


LIMITS = SimpleNamespace(risk_per_trade=D(4000), stop_limit_buffer_pct=D(18),
                         amount_allocated=D(30000))


def test_initial_stop_applies_even_when_premium_is_below_rupee_budget():
    contract = dict(tick_size=.05, lot_size=65)
    assert execution.protective_prices(contract, D("42.85"), 65, LIMITS) == (D("35.15"), D("28.85"))
    assert execution.protective_prices(contract, D(100), 65, LIMITS) == (D("82"), D("67.25"))
    with pytest.raises(RiskBlocked):
        execution.protective_prices(contract, D(".05"), 65, LIMITS)


def test_blocked_bid_skips_reservation_then_protects_next_fill(monkeypatch):
    kite, journal = Mock(), Mock()
    executor = execution.ProfitLockExecutor(kite, [], journal, 1, live=True, now_fn=datetime.now)
    contract = dict(tradingsymbol="PE", lot_size=65, tick_size=.05)
    book = dict(bid=D(35), ask=D("42.85"))
    for name, value in dict(fresh_price=25000, current_atm_option=contract,
                            assert_no_contract_orders=None, contract_quantity=0, option_book=book,
                            check_new_entry=LIMITS, confirm_market_order=("buy", D(43)),
                            trade_execution_lock=nullcontext(True), place_profit_stop="stop").items():
        monkeypatch.setattr(execution, name, Mock(return_value=value))
    gate = Mock(wraps=OneDirectionProfitLock())
    gate.record_entry = Mock()
    assert executor.enter("PE", Mock(), gate) is None
    journal.reserve_entry.assert_not_called()
    execution.confirm_market_order.assert_not_called()
    book["bid"] = D("42.70")
    assert executor.enter("PE", Mock(), gate).stop == D("35.30")
    execution.place_profit_stop.assert_called_once_with(kite, contract, 65, D("35.30"), D("28.95"), journal)


def test_guardian_stop_counts_realized_pnl_once():
    gate, journal = Mock(), Mock()
    executor = execution.ProfitLockExecutor(Mock(), [], journal, 1, live=True, now_fn=datetime.now)
    executor.position = Mock()
    journal.trade_snapshot.return_value = SimpleNamespace(
        status="closed", gross_option_pnl=D("-260"), exit_confirmed_at=datetime(2026,12,30,5,0),
        exit_reason="broker_stop", exit_order_id="sl-1")
    assert executor.synchronize(gate)
    assert not executor.synchronize(gate)
    gate.record_closed_trade.assert_called_once_with(D("-260"))
    journal.save_state.assert_called_once()


def test_mis_profit_floor_remains_software_protected():
    kite, db = Mock(), Mock()
    ZerodhaRecoveryGttExecutor(kite, Mock(), 1).process(db, {"product": "MIS"}, 100, 111)
    db.execute.assert_not_called()
    kite.place_gtt.assert_not_called()
    tracker = PositionStopTracker()
    assert tracker.evaluate("mis", 11, 12, [], broker_profit_floor=False) is None
    assert tracker.evaluate("mis", 5, 12, [], broker_profit_floor=False) == "PROFIT_LADDER_STOP"
    assert tracker.evaluate("nrml", 11, 12, []) is None
    assert tracker.evaluate("nrml", 5, 12, []) is None


def test_hard_ladder_with_reference_uses_market():
    kite = FakeKite()
    MarketExitExecutor(kite, Mock()).exit_position(POSITION, "PROFIT_LADDER_STOP", reference_price=105)
    assert kite.placed[0]["order_type"] == "MARKET"


@pytest.mark.parametrize("order_id,status,confirmed", [
    ("A", "COMPLETE", True), ("B", "COMPLETE", False), ("A", "OPEN", False)])
def test_cancel_race_requires_same_terminal_order(order_id, status, confirmed):
    kite = FakeKite()
    kite.order_book = [dict(POSITION, transaction_type="SELL", tag="MBL", order_id="A",
                            order_type="LIMIT", status="OPEN")]
    kite.cancel_order = Mock(side_effect=RuntimeError("already filled"))
    kite.order_history = Mock(return_value=[dict(order_id=order_id, status=status)])
    log = Mock()
    result = MarketExitExecutor(kite, log).exit_position(POSITION, "EMERGENCY_STOP")
    assert result == ("A" if confirmed else None)
    assert log.exception.called == (not confirmed)
    assert not kite.placed


def test_fifo_and_flat_check_are_product_specific():
    kite = Mock()
    order = fill("b1", "BUY", 50, "2026-12-22T09:30:00")
    kite.trades.return_value = [order, dict(order, order_id="b2", product="MIS", average_price=10)]
    assert CurrentEntryPriceTracker().resolve(kite, order) == (50, False)
    key = CurrentEntryPriceTracker.position_key(order)
    kite.positions.return_value = {"net": [dict(order, product="MIS", quantity=0)]}
    assert not _confirmed_flat(kite, key)
    kite.positions.return_value = {"net": [dict(order, quantity=0)]}
    assert _confirmed_flat(kite, key)


def test_history_transient_retried_once(tmp_path):
    kite = Mock()
    history = kite.historical_data
    history.side_effect = [NetworkException("Request failed (kt-common)."), [1],
                           NetworkException("kt-common"), NetworkException("kt-common")]
    coordinate_reads(kite, 1, tmp_path)
    with patch("trading.kite_reads.time.sleep"):
        assert kite.historical_data(1) == [1]
        with pytest.raises(NetworkException):
            kite.historical_data(2)
    assert history.call_count == 4


def test_old_flat_mismatches_are_returned_but_live_changes_repeat(monkeypatch):
    monkeypatch.setattr(audit, "_prior_flat_discrepancies", {})
    db, kite = Mock(), Mock()
    old = datetime.now(audit.IST) - timedelta(days=2)
    db.execute.return_value.fetchall.return_value = [
        SimpleNamespace(tradingsymbol="PE", net_quantity=65, latest_entry=old)]
    with patch.object(audit.logger, "critical") as alert:
        for qty in (0, 0, 10, 10, 65, 0):
            kite.positions.return_value = {"net": [dict(tradingsymbol="PE", quantity=qty)]}
            result = audit.audit_open_quantities(kite, db, 1, "account")
            assert result == ({} if qty == 65 else {"PE": (65, qty)})
        assert alert.call_count == 4


def test_pnl_checked_after_full_repair_only(monkeypatch):
    kite, db, order = Mock(), Mock(), []
    kite.positions.return_value = {"net": [], "day": []}
    db.execute.return_value.scalar_one.return_value = 2
    monkeypatch.setattr(audit, "is_before_session_reset", lambda: False)
    monkeypatch.setattr(audit, "resolve_trade_attribution", lambda *args: (1, "account"))
    monkeypatch.setattr(audit, "_sync_executions", lambda *args: order.append("sync") or set())
    monkeypatch.setattr(audit, "audit_open_quantities", lambda *args, **kw: order.append("net"))
    monkeypatch.setattr(audit, "reconcile_broker_day_pnl", lambda *args: order.append("pnl") or set())
    for full in (False, True):
        audit.reconcile_trades_from_start_of_day(kite, db, 1, correct_existing=full)
    assert order == ["sync", "net", "sync", "net", "pnl"]


def test_nifty_alias_is_restricted_to_the_verified_token(monkeypatch):
    import kite_market_fetcher as fetcher
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    monkeypatch.setattr(fetcher, "_instrument_master_cache", {})
    kite = Mock()
    tracker = dict(id=5, symbol="NIFTY 50", exchange="NSE", instrument_id=1)
    kite.instruments.return_value = [dict(tradingsymbol="NIFTY 50", exchange="NSE",
                                          segment="INDICES", instrument_token=256265)]
    with Session(create_engine("sqlite://")) as db:
        db.execute(text("CREATE TABLE instruments (id, symbol, exchange, is_active, instrument_token)"))
        db.execute(text("INSERT INTO instruments VALUES (1,'NIFTY','NSE',1,256265)"))
        with patch.object(db, "execute", wraps=db.execute) as execute:
            assert fetcher.ensure_catalog_instrument(kite, db, tracker) == 1
            statement, params = execute.call_args.args
        assert db.execute(statement, dict(params, symbol="NIFTY BANK")).scalar() is None
        assert db.execute(statement, dict(params, segment="NSE")).scalar() is None
        db.execute(text("UPDATE instruments SET instrument_token=123"))
        assert db.execute(statement, dict(params, instrument_token=123)).scalar() is None
