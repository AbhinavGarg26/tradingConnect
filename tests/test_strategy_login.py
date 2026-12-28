from contextlib import nullcontext
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest
from kiteconnect.exceptions import NetworkException, TokenException
from requests.exceptions import Timeout

from nifty_15m_env import load_nifty_environment

load_nifty_environment()
from trading import user_token as auth


START = datetime(2026, 12, 28, 9, 14, tzinfo=auth.IST)


class Clock:
    def __init__(self, now=START):
        self.now = now

    def sleep(self, seconds):
        assert 0 < seconds <= 10
        self.now += timedelta(seconds=seconds)

    def connect(self, **kwargs):
        return auth.connect_strategy_session(Mock(), 7, now_fn=lambda: self.now,
                                             sleep_fn=self.sleep, **kwargs)


def test_login_arriving_at_093905_reloads_the_link_outside_the_db_transaction(monkeypatch):
    clock = Clock()
    kite, link = Mock(), Mock()
    link.decrypt_access_id.return_value = "key"
    link.decrypt_session_token.return_value = "fresh"
    ready = START.replace(minute=39, second=5)
    transactions = []

    def session():
        context = Mock(__enter__=Mock(), __exit__=Mock(return_value=False))
        transactions.append(context)
        return context

    def lookup(db, user_id):
        assert user_id == 7
        if clock.now < ready:
            return SimpleNamespace(is_session_valid=False)
        return link

    monkeypatch.setattr(auth, "get_db", session)
    monkeypatch.setattr(auth.UserRepo, "get_by_id", Mock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(auth.ExchangeLinkRepo, "get_for_user", lookup)
    monkeypatch.setattr(auth, "KiteConnect", Mock(return_value=kite))
    with patch("trading.order_failure_alerts.instrument_kite"), patch("trading.kite_reads.coordinate_reads"):
        assert clock.connect(deadline=START.replace(minute=40),
                             on_wait=lambda: transactions[-1].__exit__.assert_called_once()) == (kite, 7)
    assert ready <= clock.now < START.replace(minute=40)
    assert kite.mock_calls == [call.set_access_token("fresh"), call.profile()]


@pytest.mark.parametrize("failure", [TokenException("expired"), NetworkException("offline"), Timeout()])
def test_rejected_profile_is_replaced_before_returning(failure):
    old, new = Mock(), Mock()
    old.profile.side_effect = failure
    with patch.object(auth, "_load_user_token", side_effect=[(old, 7), (new, 7)]):
        assert Clock().connect() == (new, 7)
    assert old.mock_calls == new.mock_calls == [call.profile()]


@pytest.mark.parametrize("cutoff", [None, START.replace(minute=40), START.replace(second=25)])
def test_missing_login_stops_at_cutoff(cutoff):
    deadline = cutoff or START.replace(minute=45)
    clock = Clock(deadline - timedelta(seconds=13))
    with patch.object(auth, "_load_user_token", side_effect=auth.SessionUnavailable()) as load:
        with pytest.raises(auth.SessionUnavailable, match=str(deadline.time())):
            clock.connect(deadline=cutoff)
        assert clock.now == deadline
        assert load.call_count == 2


def test_profile_completing_after_cutoff_cannot_start_strategy():
    clock, kite = Clock(), Mock()
    kite.profile.side_effect = lambda: clock.sleep(6)
    with patch.object(auth, "_load_user_token", return_value=(kite, 7)):
        with pytest.raises(auth.SessionUnavailable):
            clock.connect(deadline=START.replace(second=5))
    assert kite.mock_calls == [call.profile()]


def test_checks_and_legacy_callers_do_not_wait():
    with patch.object(auth, "_load_user_token", side_effect=auth.SessionUnavailable()) as load:
        with pytest.raises(auth.SessionUnavailable):
            Clock().connect(check=True, deadline=START.replace(minute=40))
        with pytest.raises(SystemExit) as exc:
            auth.fetch_user_token(Mock(), 7)
        assert exc.value.code == 1
        assert load.call_count == 2


def test_account_and_configuration_failures_are_terminal():
    kite = Mock()
    with patch.object(auth, "_load_user_token", side_effect=[(kite, 8), ValueError("bad config")]):
        with pytest.raises(RuntimeError, match="account"):
            Clock().connect()
        with pytest.raises(ValueError, match="bad config"):
            Clock().connect()
    kite.profile.assert_not_called()


def test_opening_ride_missing_login_keeps_preopen_deadline_and_records_failure():
    import nifty_opening_ride_live as ride

    clock, journal, monitor = Clock(), Mock(), Mock()
    connect = auth.connect_strategy_session

    class LocalTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now

    with patch("sys.argv", ["ride", "--user-id", "7"]), patch.object(ride, "datetime", LocalTime), \
         patch("trading.database.get_db", return_value=nullcontext(Mock())), \
         patch("market.trading_calendar.is_nse_trading_day", return_value=True), \
         patch("trading.service_runtime.ServiceRuntimeMonitor", return_value=monitor), \
         patch.object(ride, "PairJournal", return_value=journal), patch.object(ride, "run") as run, \
         patch.object(auth, "connect_strategy_session", side_effect=lambda log, uid, **kw:
                      connect(log, uid, now_fn=lambda: clock.now, sleep_fn=clock.sleep, **kw)), \
         patch.object(auth, "_load_user_token", side_effect=auth.SessionUnavailable()):
        with pytest.raises(auth.SessionUnavailable, match="09:14:25"):
            ride.main()
    assert clock.now == START.replace(second=25)
    assert journal.heartbeat.called and monitor.alert_if_kite_token_is_required.called
    assert journal.finish.call_args.args[0] == "failed"
    run.assert_not_called()
