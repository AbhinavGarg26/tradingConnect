import os
os.environ.setdefault("DB_ENCRYPTION_KEY", "unit-test-key-not-used-for-db")
from datetime import datetime, date, timezone, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch
from contextlib import nullcontext
import pytest
from trading.kite_reads import coordinate_reads


def test_shared_master_preserves_expiry_and_leaves_execution_alone(tmp_path):
    kite = Mock()
    master = [{"expiry": date(2026, 12, 29)}]
    kite.instruments.return_value = master
    original, place, quotes = kite.instruments, kite.place_order, kite.quote
    with patch("trading.kite_reads.datetime") as clock:
        clock.now.return_value = datetime(2026, 12, 21, 9, 13)
        coordinate_reads(kite, 1, tmp_path)
        assert kite.instruments("NFO") == master
        second = Mock()
        coordinate_reads(second, 1, tmp_path)
        assert second.instruments("NFO") == master
        original.assert_called_once()
        assert place is kite.place_order and quotes is kite.quote
        clock.now.return_value = datetime(2026, 12, 22, 9, 13)
        original.return_value = [{"expiry": ""}]
        assert kite.instruments("NFO") == [{"expiry": ""}]
        assert original.call_count == 2


@pytest.mark.parametrize("strategy", ["groww_orb", "nifty_noise_area", "nifty_15m_breakout"])
def test_guardian_skips_busy_exit(strategy):
    import strategy_guardian as guardian
    with patch("trading.trade_execution_lock.trade_execution_lock",return_value=nullcontext(False)), \
            patch.object(guardian, "reserve_exit") as reserve:
        guardian.emergency_exit(Mock(), SimpleNamespace(strategy_key=strategy, id=1), "stop")
        reserve.assert_not_called()


@pytest.mark.parametrize("order_id", [None, "partial"])
def test_guardian_never_retries_missing_or_partial_ack(order_id):
    import strategy_guardian as guardian
    trade = SimpleNamespace(id=1, status="exit_pending", exit_order_id=order_id,
                            updated_at=datetime.now(timezone.utc)-timedelta(minutes=2))
    with patch.object(guardian, "order_last",return_value={"status":"CANCELLED","filled_quantity":1}), \
            patch.object(guardian, "mark_reconcile") as reconcile, \
            patch.object(guardian, "emergency_exit") as sell:
        guardian.recover_pending_trade(Mock(), trade)
        reconcile.assert_called_once()
        sell.assert_not_called()
