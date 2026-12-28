"""Offline regressions for the support services when Kite login is late."""
from contextlib import nullcontext
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from nifty_15m_env import load_nifty_environment

load_nifty_environment()
import kite_market_fetcher as fetcher
import market_breath as manager
from trading import user_token as auth
from trading.service_runtime import ServiceRuntimeMonitor


START = datetime(2026, 12, 28, 9, 15, tzinfo=auth.IST)


class SupportLoginTests(TestCase):
    def test_invalid_token_reminder_formats_and_saves_next_time_once(self):
        db, sender = Mock(), Mock()
        db.execute.return_value.scalar.return_value = None
        monitor = ServiceRuntimeMonitor("market_breath", Mock())
        reminder = START + timedelta(minutes=5)
        with patch("trading.alerts.Alerter.from_db", return_value=sender), \
             patch.object(monitor, "_next_token_alert_at", return_value=reminder):
            monitor._maybe_alert_invalid_token(db, 7, "missing", None)
            payload = json.loads(db.execute.call_args.args[1]["payload"])
            self.assertEqual(payload["next_alert"], "28 Dec, 09:20 AM IST")
            self.assertIn(payload["next_alert"], sender.send.call_args.args[0])
            db.execute.return_value.scalar.return_value = payload
            monitor._maybe_alert_invalid_token(db, 7, "missing", None)
        sender.send.assert_called_once()

    def test_position_manager_waits_past_entry_window_and_reloads_same_account(self):
        now = START.replace(minute=46)
        kite, monitor = Mock(), Mock()
        connect = auth.connect_strategy_session

        def sleep(seconds):
            nonlocal now
            now += timedelta(seconds=seconds)

        def simulate(logger, account, **kwargs):
            self.assertEqual(kwargs["deadline"], START.replace(hour=15, minute=40))
            return connect(logger, account, now_fn=lambda: now, sleep_fn=sleep, **kwargs)

        with patch.object(manager, "datetime", Mock(now=lambda tz: now)), \
             patch.object(manager, "get_db", return_value=nullcontext(Mock())), \
             patch("trading.repositories.UserRepo.get_active", return_value=SimpleNamespace(id=7)), \
             patch.object(manager, "connect_strategy_session", side_effect=simulate), \
             patch.object(auth, "_load_user_token", side_effect=[auth.SessionUnavailable(), (kite, 7)]) as load:
            self.assertEqual(manager._connect_position_manager(monitor), (kite, 7))
        self.assertEqual([item.args[1] for item in load.call_args_list], [7, 7])
        monitor.degraded.assert_called_once()
        self.assertEqual(kite.mock_calls, [call.profile()])

    def test_minute_jobs_skip_missing_login_then_resume_on_next_tick(self):
        now = START + timedelta(minutes=1)
        kite, monitor = Mock(), Mock()
        with patch.object(fetcher, "datetime", Mock(now=lambda tz: now)), \
             patch.object(fetcher, "market_session_active", return_value=True), \
             patch.object(fetcher, "runtime_monitor", monitor), \
             patch.object(fetcher, "_instrument_master_cache", {}), \
             patch.object(fetcher, "get_db", return_value=nullcontext(Mock())), \
             patch("trading.ema_feed.Calendar", return_value=lambda day: True), \
             patch("market.shared_nifty_candles.sync_current_session", return_value={"complete": True}) as sync, \
             patch("market.option_snapshots.run") as capture, \
             patch.object(auth, "_load_user_token", side_effect=[
                 auth.SessionUnavailable(), auth.SessionUnavailable(), (kite, 7), (kite, 7)]):
            fetcher.refresh_shared_nifty_minutes()
            fetcher.refresh_nifty_option_minutes()
            self.assertEqual(monitor.degraded.call_count, 2)
            sync.assert_not_called()
            capture.assert_not_called()
            self.assertFalse(kite.mock_calls)
            now += timedelta(minutes=1)
            fetcher.refresh_shared_nifty_minutes()
            fetcher.refresh_nifty_option_minutes()
        sync.assert_called_once()
        capture.assert_called_once()
        kite.instruments.assert_called_once_with("NFO")
