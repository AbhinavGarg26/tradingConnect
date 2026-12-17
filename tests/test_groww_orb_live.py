from datetime import date
import os

os.environ.setdefault("DB_ENCRYPTION_KEY", "unit-test-key-not-used-for-db")
from datetime import datetime
from market.candle_polling import ClosedCandlePoller, RateLimitCooldown, is_rate_limit
from groww_orb_live import _interrupted, available_atm_option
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
