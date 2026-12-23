from unittest.mock import Mock, patch

import pytest

from nifty_15m_env import load_nifty_environment
load_nifty_environment()

from trading.order_failure_alerts import instrument_kite


def test_telegram_connection_retry_is_bounded_and_keeps_token_out_of_logs(caplog):
    import httpx
    from trading.alerts import Alerter
    alert = Alerter('test-secret', 'chat')
    with patch('trading.alerts.httpx.post', side_effect=[httpx.ConnectError('reset'), Mock()]) as post:
        assert alert.send('message')
        assert post.call_count == 2
    with patch('trading.alerts.httpx.post', side_effect=ConnectionResetError('test-secret')) as post:
        assert not alert.send('message')
        assert post.call_count == 2
    response = httpx.Response(400, request=httpx.Request('POST', 'https://example.org/test-secret'))
    with patch('trading.alerts.httpx.post', return_value=response) as post:
        assert not alert.send('message')
        post.assert_called_once()
    assert 'test-secret' not in caplog.text


def test_kite_failure_alert_preserves_exception_and_does_not_retry():
    error = RuntimeError('Insufficient funds')
    kite = Mock(_post=Mock(side_effect=error))
    kite._order_failure_alerts_installed = False
    instrument_kite(kite, 123)
    instrument_kite(kite, 123)
    params = dict(order_type='MARKET', tradingsymbol='NIFTY', quantity=65)
    with patch('trading.order_failure_alerts.notify_order_failure') as alert:
        with pytest.raises(RuntimeError) as result:
            kite._post('order.place', params=params)
        assert result.value is error
        alert.assert_called_once_with(123, 'Kite', params, error)
    assert kite._post.__wrapped__.call_count == 1


def test_limit_failure_does_not_send_market_order_alert():
    kite = Mock(_post=Mock(side_effect=RuntimeError('rejected')))
    kite._order_failure_alerts_installed = False
    instrument_kite(kite, 123)
    with patch('trading.order_failure_alerts.notify_order_failure') as alert:
        with pytest.raises(RuntimeError):
            kite._post('order.place', params={'order_type': 'LIMIT'})
        alert.assert_not_called()


def test_groww_market_failure_preserves_exception():
    from market.recovery_gtt_executor import GrowwRecoveryGttExecutor
    client = GrowwRecoveryGttExecutor('token', Mock(), 123)
    error = RuntimeError('Insufficient funds')
    params = {'order_type': 'MARKET', 'trading_symbol': 'NIFTY'}
    with patch.object(client, '_request_impl', side_effect=error) as request, patch(
        'trading.order_failure_alerts.notify_order_failure'
    ) as alert:
        with pytest.raises(RuntimeError) as result:
            client._request('POST', '/order/create', params)
        assert result.value is error
        request.assert_called_once()
        alert.assert_called_once_with(123, 'Groww', params, error)


def test_profit_lock_exit_does_not_read_trade_after_session_closes():
    from contextlib import contextmanager
    from decimal import Decimal
    from types import SimpleNamespace
    from trading.one_direction_profit_lock_journal import ProfitLockJournal

    class Trade:
        status = 'open'
        entry_index = Decimal('25000')
        detached = False

        @property
        def side(self):
            if self.detached:
                raise RuntimeError('Detached trade attribute access')
            return 'CE'

    trade = Trade()

    @contextmanager
    def factory():
        yield SimpleNamespace(get=lambda *args, **kwargs: trade)
        trade.detached = True

    journal = object.__new__(ProfitLockJournal)
    journal.factory, journal.trade_id = factory, 1
    journal.event = Mock()
    snapshot = SimpleNamespace(observed_at='signal-time', close=Decimal('25010'))
    journal.exit_intent('stop', snapshot)
    journal.event.assert_called_once_with('EXIT_CE', 'stop', occurred_at='signal-time')
    assert trade.status == 'exit_pending'


def test_profit_lock_expires_old_paper_run_but_does_not_reuse_it():
    """Daily paper timers must not be blocked by yesterday's stopped run."""
    from contextlib import contextmanager
    from datetime import date
    from types import SimpleNamespace
    from trading.one_direction_profit_lock_journal import ProfitLockJournal

    prior = SimpleNamespace(
        id=88, configuration={'session_date': '2026-11-19'}, status='stopped',
        ended_at=None, heartbeat_at=None, updated_at=None, error_message=None,
    )
    db = Mock()
    db.scalar.side_effect = [None, prior]
    db.add.side_effect = lambda run: setattr(run, 'id', 89)

    @contextmanager
    def factory():
        yield db

    journal = ProfitLockJournal(factory, 1, date(2026, 11, 20), live=False)
    assert prior.status == 'stopped'
    assert prior.ended_at is not None
    assert prior.error_message == 'Paper session expired before next scheduled run'
    assert journal.run_id == 89


def test_cooldown_claim_suppresses_repeated_alerts():
    from contextlib import contextmanager
    from trading.order_failure_alerts import notify_order_failure

    db = Mock()
    db.execute.return_value.first.side_effect = [('123',), None]

    @contextmanager
    def factory():
        yield db

    with patch('trading.database.get_db', factory), patch('trading.alerts.Alerter.from_db') as alerter:
        for _ in range(2):
            notify_order_failure(123, 'Kite', {'order_type': 'MARKET'}, RuntimeError('rejected'))
        alerter.return_value.send.assert_called_once()
        sql = str(db.execute.call_args.args[0])
        assert "INTERVAL '5 minutes'" in sql
        assert 'ON CONFLICT' in sql
