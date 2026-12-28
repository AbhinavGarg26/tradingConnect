from __future__ import annotations

import sys
import time
from datetime import datetime, time as clock_time
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
load_dotenv()

from trading.database import get_db
from trading.exchange_link import ExchangeLinkRepo
from trading.repositories import UserRepo

from kiteconnect import KiteConnect
from kiteconnect.exceptions import NetworkException, TokenException
from requests.exceptions import ConnectionError, Timeout

IST = ZoneInfo("Asia/Kolkata")


class SessionUnavailable(RuntimeError):
    """The account exists but has no current Kite login."""


def fetch_user_token(logger, user_id: int | None = None, *, exit_on_missing=True):
    """Let scheduled jobs handle missing login without terminating their worker."""
    try:
        return _load_user_token(logger, user_id)
    except SessionUnavailable as exc:
        if not exit_on_missing:
            raise
        logger.critical("%s", exc)
        sys.exit(1)


def _load_user_token(logger, user_id):
    with get_db() as db:
        user = UserRepo.get_by_id(db, user_id) if user_id is not None else UserRepo.get_active(db)
        if not user:
            logger.critical("No active user in DB — exiting")
            sys.exit(1)

        link = ExchangeLinkRepo.get_for_user(db, user.id)
        if not link or not link.is_session_valid:
            raise SessionUnavailable(
                "Session token expired or missing. "
                "Paste a fresh token via Rails UI first."
            )

        api_key      = link.decrypt_access_id(db)
        api_secret = link.decrypt_access_secret(db)
        access_token = link.decrypt_session_token(db)
        user_id      = user.id

    # Build Kite client
    kite = KiteConnect(api_key=api_key)
    kite.set_access_token(access_token)
    from trading.order_failure_alerts import instrument_kite
    instrument_kite(kite, user_id)

    from trading.kite_reads import coordinate_reads
    coordinate_reads(kite, user_id)
    return kite, user_id


def connect_strategy_session(logger, user_id, *, deadline=None, check=False,
                             on_wait=None, now_fn=None, sleep_fn=time.sleep):
    """Retry only startup authentication, before entering the strategy loop.

    Read-only checks and later manual starts make a single attempt. A scheduled
    wait stays bound to the original morning, even if the host sleeps overnight.
    """
    now_fn = now_fn or (lambda: datetime.now(IST))
    start = now_fn()
    if check:
        deadline = None
    elif deadline is None and start.weekday() < 5 and clock_time(9) <= start.time() < clock_time(9, 45):
        deadline = datetime.combine(start.date(), clock_time(9, 45), IST)
    warned = False
    while deadline is None or now_fn() < deadline:
        try:
            kite, account = _load_user_token(logger, user_id)
            if account != user_id:
                raise RuntimeError("Authenticated account does not match requested user")
            kite.profile()
        except (SessionUnavailable, TokenException, NetworkException, ConnectionError, Timeout) as exc:
            if deadline is None:
                raise
            if not warned:
                logger.warning("Waiting for Kite login until %s IST (%s)",
                               deadline.time(), type(exc).__name__)
                warned = True
            if on_wait:
                on_wait()
            remaining = (deadline - now_fn()).total_seconds()
            if remaining > 0:
                sleep_fn(min(10, remaining))
            continue
        if deadline is not None and now_fn() >= deadline:
            break
        return kite, account
    raise SessionUnavailable(f"Kite login unavailable before {deadline.time()} IST. Session not started.")
