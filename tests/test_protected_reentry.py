"""Exercise the broker-stop handoff without sending any broker requests."""
import os
from contextlib import nullcontext
from datetime import datetime, time, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import Integer, JSON, create_engine, select
from sqlalchemy.orm import sessionmaker

os.environ.setdefault("DB_ENCRYPTION_KEY", "unit-test-key-not-used-for-db")
import groww_orb_live as orb
import nifty_noise_area_live as noise
import strategy_guardian as guardian
from trading import database, trade_execution_lock
from trading.strategy_records import StrategyEvent, StrategyRun, StrategyTrade
from trading.strategy_risk import RiskBlocked, confirmed_stop_time


@pytest.fixture
def journal_db(monkeypatch):
    engine = create_engine("sqlite://")
    factory = sessionmaker(engine).begin
    for model in (StrategyRun, StrategyTrade, StrategyEvent):
        table = model.__table__
        monkeypatch.setattr(table.c.id, "type", Integer())
        for key in ("configuration", "details"):
            if key in table.c:
                monkeypatch.setattr(table.c[key], "type", JSON())
        table.create(engine)
    monkeypatch.setattr(database, "get_db", factory)
    monkeypatch.setattr(guardian, "get_db", factory)
    yield factory
    engine.dispose()


CONTRACT = dict(name="NIFTY", strike=25000, tradingsymbol="TESTCE", instrument_type="CE",
                lot_size=65, tick_size=.05, expiry=datetime(2099, 1, 1).date())
START = datetime(2026, 12, 30, 9, 15, tzinfo=noise.IST)


def test_noise_stop_releases_position_for_next_half_hour_signal(journal_db, monkeypatch):
    journal = noise.Journal(journal_db, 1, START.date(), True)
    engine = noise.NoiseAreaMomentum({t: [D(".001")] * 14 for t in (time(9,45), time(10,15))}, 24900)
    engine.start_session(START, 24900)
    kite = Mock()
    kite.positions.return_value = {"net": []}
    kite.orders.return_value = []
    kite.place_order.side_effect = ["stop1", "stop2"]
    kite.order_history.return_value = [{"status": "TRIGGER PENDING"}]
    executor = noise.Executor(kite, [CONTRACT], journal, 1, True)
    limits = SimpleNamespace(risk_per_trade=D(7000), amount_allocated=D(50000),
                             stop_limit_buffer_pct=D(18))
    monkeypatch.setattr("trading.strategy_risk.check_new_entry", lambda *args: limits)
    monkeypatch.setattr(noise, "available_entry_funds", lambda kite: D(15000))
    monkeypatch.setattr(noise, "fresh_price", lambda *args: D(99))
    monkeypatch.setattr(noise, "confirmed_order", Mock(side_effect=[("buy1", D(100)), ("buy2", D(105))]))
    monkeypatch.setattr(trade_execution_lock, "trade_execution_lock", lambda _: nullcontext(True))
    assert executor.enter(engine.on_minute(START.replace(minute=44), D(25000)), engine)
    first = journal.trade_id
    with journal_db() as db:
        trade = db.get(StrategyTrade, first)
        assert (trade.lot_count, trade.quantity, trade.protection_trigger) == (2, 130, D(82))
        trade.status = "exit_pending"
    assert executor.synchronize(engine)
    assert engine.position == "CE"
    guardian.finish_exit(first, "stop1", 82, "broker_stop")
    with journal_db() as db:
        db.get(StrategyTrade, first).exit_confirmed_at = datetime(2026, 12, 30, 4, 30)
    assert not executor.synchronize(engine)
    assert executor.position is journal.trade_id is engine.position is None
    assert engine.on_minute(START.replace(hour=10, minute=5), D(25000)) is None
    signal = engine.on_minute(START.replace(hour=10, minute=14), D(25000))
    assert signal.time > executor.last_stop
    assert executor.enter(signal, engine)
    with journal_db() as db:
        trades = db.scalars(select(StrategyTrade).order_by(StrategyTrade.id)).all()
        assert [(t.trade_number,t.status,t.protection_trigger) for t in trades] == [
            (1,"closed",D(82)), (2,"open",D("86.10"))]
    assert kite.place_order.call_count == 2
    kite.cancel_order.assert_not_called()


def test_guardian_defers_to_entry_owner_and_rechecks_stale_snapshot(monkeypatch):
    trade = SimpleNamespace(id=1, strategy_key=noise.KEY, status="entry_pending", entry_order_id="buy")
    kite = Mock()
    lock = Mock(side_effect=[nullcontext(False), nullcontext(True)])
    monkeypatch.setattr(trade_execution_lock, "trade_execution_lock", lock)
    db = Mock()
    db.get.return_value = SimpleNamespace(status="open")
    monkeypatch.setattr(guardian, "get_db", lambda: nullcontext(db))
    guardian.recover_pending_trade(kite, trade)
    db.get.assert_not_called()
    guardian.recover_pending_trade(kite, trade)
    db.get.assert_called_once()
    assert not kite.mock_calls


def test_orb_distinct_setup_gets_new_trade_number(journal_db):
    journal = orb.Journal(1, START.date(), True)
    for i, setup in enumerate(("breakout", "retest"), 1):
        journal.begin(dict(signal_time=START, setup=setup, side="CE", stop=24900),
                      CONTRACT, 65, D(25000))
        journal.filled(f"buy{i}", D(100))
        guardian.finish_exit(journal.trade_id, f"stop{i}", 82, "broker_stop")
    with journal_db() as db:
        assert list(db.scalars(select(StrategyTrade.trade_number).order_by(StrategyTrade.id))) == [1, 2]


@pytest.mark.parametrize("change", [
    dict(status="exit_pending"), dict(exit_reason="protection_unavailable"),
    dict(exit_order_id=None), dict(exit_confirmed_at=None), dict(gross_option_pnl=None),
])
def test_unconfirmed_or_emergency_exit_cannot_rearm(change):
    trade = SimpleNamespace(status="closed", exit_reason="broker_stop", exit_order_id="stop",
                            exit_confirmed_at=datetime.now(timezone.utc), gross_option_pnl=D(-100))
    vars(trade).update(change)
    with pytest.raises(RiskBlocked):
        confirmed_stop_time(trade)
