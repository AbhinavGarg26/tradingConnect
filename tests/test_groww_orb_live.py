from datetime import date, datetime, timedelta
from decimal import Decimal
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch
import pytest
import os

os.environ.setdefault("DB_ENCRYPTION_KEY", "unit-test-key-not-used-for-db")
from market.candle_polling import ClosedCandlePoller, RateLimitCooldown, is_rate_limit
from groww_orb_live import IST, Journal, _interrupted, available_atm_option, enter_live, entry_funded
import signal


def _contract(strike, symbol, expiry=date(2026, 12, 10)):
    return {"name": "NIFTY", "instrument_type": "CE", "expiry": expiry,
            "strike": strike, "tradingsymbol": symbol, "lot_size": 65}


def test_occupied_atm_uses_next_closest_contract_in_same_expiry():
    contracts = [_contract(26000, "ATM"), _contract(25950, "LOWER"), _contract(26050, "HIGHER")]
    chosen = available_atm_option(contracts, date(2026, 12, 8), "CE", 26000, {"ATM"})
    assert chosen["tradingsymbol"] == "LOWER"


def test_later_expiry_is_not_used_when_nearest_expiry_is_occupied():
    contracts = [_contract(26000, "ATM"), _contract(26000, "LATER", date(2026, 12, 17))]
    try:
        available_atm_option(contracts, date(2026, 12, 8), "CE", 26000, {"ATM"})
    except RuntimeError as exc:
        assert "nearest expiry" in str(exc)
    else:
        raise AssertionError("must not silently change the strategy expiry")


def test_rate_limit_message_is_recognised_and_retried_with_backoff():
    class KiteError(Exception): pass
    error=KiteError("Too many requests")
    now=datetime(2026,12,9,9,31)
    cooldown=RateLimitCooldown()
    assert is_rate_limit(error)
    assert cooldown.rate_limited(now)==10
    assert not cooldown.ready(now)
    assert cooldown.ready(datetime(2026,12,9,9,31,10))
    assert cooldown.rate_limited(datetime(2026,12,9,9,31,10))==20


def test_minute_poller_does_not_fetch_repeatedly_inside_same_minute():
    now=datetime(2026,12,9,9,16,6)
    poller=ClosedCandlePoller(minutes=1,grace_seconds=5)
    assert poller.due(now)
    poller.success(now)
    assert not poller.due(datetime(2026,12,9,9,16,50))
    assert poller.due(datetime(2026,12,9,9,17,6))


def test_managed_stop_becomes_a_journalled_interruption():
    try:
        _interrupted(signal.SIGTERM, None)
    except KeyboardInterrupt as exc:
        assert "SIGTERM" in str(exc)
    else:
        raise AssertionError("managed stop must interrupt the runner")


def test_late_login_rebuilds_range_without_trading_pre_login_signals(monkeypatch):
    import groww_orb_live as orb
    start = datetime(2026, 12, 28, 9, 39, 5, tzinfo=IST)
    kite, journal, engine, clock = Mock(), Mock(), Mock(), Mock()
    kite.instruments.side_effect = [[dict(tradingsymbol="NIFTY 50", instrument_token=1)], []]
    clock.now.return_value = start
    bar = dict(date=start.replace(minute=38, second=0), close=25400)
    engine.on_bar.return_value = [dict(side="CE", stop=25300)]
    monkeypatch.setattr(orb, "datetime", clock)
    monkeypatch.setattr(orb, "Journal", Mock(return_value=journal))
    monkeypatch.setattr(orb, "GrowwOrbIntraday", Mock(return_value=engine))
    monkeypatch.setattr(orb, "completed_minute_rows", Mock(return_value=[bar]))
    monkeypatch.setattr(orb, "time", SimpleNamespace(sleep=lambda _: setattr(clock.now, "return_value", start.replace(hour=16))))
    orb.run(kite, 1, live=True)
    engine.on_bar.assert_called_once_with(bar)
    assert journal.event.call_args.args[:2] == ("ENTRY_SKIPPED", "signal_before_start")
    journal.begin.assert_not_called()
    kite.place_order.assert_not_called()
    journal.finish.assert_called_once_with("completed")


def test_orb_unfunded_entry_and_exit_stay_paper(monkeypatch):
    import groww_orb_live as orb
    stamp = datetime(2026, 12, 23, 9, 51, 6, tzinfo=IST)
    contract = dict(_contract(25450, "CE", date(2026, 12, 29)), tick_size=.05)
    kite, journal, clock = Mock(), Mock(), Mock()
    kite.instruments.side_effect = [[dict(tradingsymbol='NIFTY 50', instrument_token=1)], [contract]]
    kite.positions.return_value = {'net': []}
    kite.orders.return_value = []
    kite.order_margins.return_value = [dict(exchange='NFO', tradingsymbol='CE', total=33879.25)]
    kite.margins.return_value = dict(net=50000, available=dict(cash=50000, live_balance=25396.50))
    clock.now.return_value = stamp
    monkeypatch.setattr(orb, 'datetime', clock)
    monkeypatch.setattr(orb, 'Journal', Mock(return_value=journal))
    monkeypatch.setattr(orb, 'ClosedCandlePoller', Mock())
    monkeypatch.setattr(orb, 'completed_minute_rows', Mock(return_value=[
        dict(date=stamp, close=25450),dict(date=stamp+timedelta(minutes=1),close=25300)]))
    monkeypatch.setattr(orb, 'GrowwOrbIntraday', Mock(return_value=Mock(on_bar=Mock(return_value=[dict(side='CE',stop=25400)]))))
    monkeypatch.setattr(orb, 'time', SimpleNamespace(sleep=lambda _: setattr(clock.now, 'return_value', stamp.replace(hour=16))))
    monkeypatch.setattr(orb, 'quote', Mock(return_value=Decimal('150')))
    limits = SimpleNamespace(risk_per_trade=Decimal('4000'), stop_limit_buffer_pct=Decimal('18'))
    with patch('trading.strategy_risk.check_new_entry', return_value=limits):
        orb.run(kite, 1, live=True)
    request, = kite.order_margins.call_args.args[0]
    assert (request['product'], request['quantity'], request['transaction_type']) == ('MIS', 65, 'BUY')
    assert journal.begin.call_args.kwargs["paper"]
    assert journal.filled.call_args.kwargs["fallback"].order_id is None
    journal.exit.assert_called_once_with(None, Decimal("150"), "range_stop", Decimal("25300"))
    kite.place_order.assert_not_called()
    kite.cancel_order.assert_not_called()
    journal.finish.assert_called_once_with('completed')
    kite.margins.return_value['available']['live_balance'] = 40000
    assert entry_funded(kite, journal, contract, 65, Decimal('150'))
    kite.order_margins.side_effect = TimeoutError()
    assert not entry_funded(kite, journal, contract, 65, Decimal('150'))
    assert journal.event.call_args.args[:2] == ('ENTRY_SKIPPED', 'margin_unavailable')


def test_orb_rejection_needs_a_single_matching_explicit_zero_fill():
    kite, journal = Mock(), Mock()
    rejected = dict(exchange='NFO', product='MIS', tradingsymbol='CE', transaction_type='BUY',
                    quantity=65, tag='GROWWORB', order_timestamp=datetime.now(IST) + timedelta(seconds=5),
                    order_id='123', status='REJECTED', filled_quantity=0, pending_quantity=65)
    with patch('groww_orb_live.confirm', side_effect=TimeoutError()) as submit:
        for rows in [[], [rejected, rejected], [dict(rejected, filled_quantity=None)],
                     [dict(rejected, filled_quantity=1)], [dict(rejected, status='COMPLETE')],
                     [dict(rejected, tag='other')], [dict(rejected, product='NRML')]]:
            kite.orders.return_value = rows
            with pytest.raises(TimeoutError):
                enter_live(kite, {'tradingsymbol':'CE'}, 65, journal)
        journal.rejected.assert_not_called()
        submit.reset_mock()
        kite.orders.return_value = [rejected]
        assert enter_live(kite, {'tradingsymbol':'CE'}, 65, journal) is None
        submit.assert_called_once()
        journal.rejected.assert_called_once_with(rejected)
        journal.filled.assert_not_called()


def test_orb_journal_records_rejection_once_without_overwriting_trade():
    journal = object.__new__(Journal)
    journal.trade_id, journal.run_id, journal.user_id = 1, 2, 3
    trade = SimpleNamespace(id=1, strategy_run_id=2, user_id=3, status='entry_pending',
        mode='live', strategy_key='groww_orb', option_symbol='CE', quantity=65,
        entry_order_id=None, entry_confirmed_at=None, entry_premium=None,
        protection_order_id=None, exit_order_id=None)
    db = Mock()
    db.get.return_value = trade
    order = dict(order_id='123', tradingsymbol='CE', quantity=65, status='REJECTED', filled_quantity=0)
    with patch('trading.database.get_db', side_effect=lambda: nullcontext(db)):
        journal.rejected(order)
        assert (trade.status, trade.entry_order_id) == ('rejected', '123')
        assert db.add.call_args.args[0].reason == 'broker_zero_fill'
        with pytest.raises(RuntimeError):
            journal.rejected(order)
        db.add.assert_called_once()
