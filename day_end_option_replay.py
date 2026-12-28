"""Estimate gross premiums for closed, synthetic day-end NIFTY trades only."""
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_DOWN
import logging

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError

from strategies.nifty_daily_ema_monthly import sessions_to_expiry
from strategies.nifty_opening_range import IST

log = logging.getLogger(__name__)
BREAKOUT = "nifty_15m_breakout"
EMA_KEYS = {"nifty_daily_ema_monthly", "nifty_bearish_15m_9_21", "nifty_bullish_15m_9_21"}
REPLAY_KEYS = EMA_KEYS | {BREAKOUT, "nifty_30m_reference", "fixed_profit_filtered"}
PROXY_NOTE = "Day-end paper index proxy; option premium was not reconstructed."
ESTIMATE_NOTE = "Day-end paper option estimate"
OPTION_SLIPPAGE_TICKS = Decimal("2")


def fill_times(trade):
    # Rails stores UTC in timestamp-without-time-zone columns. Breakout labels
    # the candle by its start, whereas the EMA backtests already use next open.
    def local(stamp):
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.astimezone(IST)

    start, end = local(trade.entry_signal_time), local(trade.exit_signal_time)
    if trade.strategy_key == BREAKOUT:
        start += timedelta(minutes=15)
        end += timedelta(minutes=15)
    if (start.date() != trade.trading_date or end < start or
            any(t.second or t.microsecond or not time(9, 15) <= t.time() < time(15, 30)
                for t in (start, end))):
        raise ValueError("invalid execution minutes")
    return start, end


def select_contract(trade, snapshots, instruments, calendar, today, monthly_history=()):
    """Use historical expiry evidence, never today's nearest expiry for an old signal."""
    day, key, side = trade.trading_date, trade.strategy_key, trade.side
    if key not in REPLAY_KEYS or side not in ("PE", "CE") or not trade.entry_index:
        raise ValueError("unsupported replay")
    roles = {c["expiry_role"]: c["expiry"] for c in snapshots}
    if key in EMA_KEYS:
        monthly = roles.get("monthly")
        if not monthly and day != today:
            # For pre-archive dates require evidence of that month's expiry.
            # A current instrument list alone would shift old signals forward.
            monthly = next((d for d in monthly_history if (d.year, d.month) == (day.year, day.month)), None)
            if not monthly:
                raise ValueError("monthly expiry unavailable")
        expiry = monthly
        if not expiry or sessions_to_expiry(day, expiry, calendar) <= 2:
            # In the roll window the pinned monthly may already be too close.
            # Require the immediately following monthly futures series.
            expiries = set(monthly_history) | {c["expiry"] for c in instruments if c["instrument_type"] == "FUT"}
            expiry = min((d for d in expiries if sessions_to_expiry(day, d, calendar) > 2), default=None)
            if monthly and expiry and (expiry.year * 12 + expiry.month -
                                       monthly.year * 12 - monthly.month != 1):
                raise ValueError("next monthly expiry unavailable")
    elif key == BREAKOUT:
        monday = day + timedelta(days=7 - day.weekday())
        expiry = min((d for d in set(roles.values()) | {c["expiry"] for c in instruments
                     if c["instrument_type"] == side} if monday <= d < monday + timedelta(days=7)),
                     default=None)
    else:
        expiry = roles.get("nearest_weekly")
        if expiry is None and day == today:
            expiry = min((c["expiry"] for c in instruments
                          if c["instrument_type"] == side and c["expiry"] >= day), default=None)
    if not expiry or expiry < day:
        raise ValueError("no verified expiry")

    # The archive only captures five strikes. Do not silently clamp ATM to
    # its outermost strike after the index has moved away.
    step = Decimal(50)
    strike = (Decimal(str(trade.entry_index)) / step).quantize(Decimal(1), rounding=ROUND_HALF_DOWN) * step
    if key == "nifty_30m_reference":
        strike += (2 if side == "CE" else -2) * step
    for chain in (snapshots, instruments):
        match = next((c for c in chain if c["expiry"] == expiry and c["instrument_type"] == side
                      and Decimal(str(c["strike"])) == strike), None)
        if match:
            if not (match["lot_size"] > 0 and match["tick_size"] > 0 and match["instrument_token"]):
                raise ValueError("invalid option metadata")
            return match
    raise ValueError("exact strike unavailable")


def _premium(db, kite, contract, stamp, listed, field):
    # Verify date AND identity, since exchange instrument tokens can be reused.
    row = db.execute(text("""
        SELECT c.open, c.close FROM nifty_option_candles c
         WHERE c.session_date=:day AND c.instrument_token=:token AND c.candle_at=:stamp
           AND EXISTS (SELECT 1 FROM nifty_option_snapshots s
             WHERE s.session_date=c.session_date AND s.instrument_token=c.instrument_token
               AND s.symbol=:symbol AND s.expiry=:expiry)
    """), dict(day=stamp.date(), token=contract["instrument_token"], stamp=stamp,
               symbol=contract["tradingsymbol"], expiry=contract["expiry"])).mappings().first()
    source = "archive"
    if row is None:
        if not kite or listed.get(contract["instrument_token"]) != contract["tradingsymbol"]:
            raise ValueError("contract no longer listed and minute not archived")
        source = "Kite"
        end = stamp + timedelta(minutes=1)
        bars = kite.historical_data(contract["instrument_token"], stamp, end, "minute")
        row = next((bar for bar in bars if bar["date"].tzinfo and bar["date"] == stamp), None)
    if not row or row[field] is None:
        raise ValueError("missing exact option minute")
    value = Decimal(str(row[field]))
    if not value.is_finite() or value <= 0:
        raise ValueError("invalid option premium")
    return value, source


def estimate(db, kite, trade, contract, listed):
    entry_at, exit_at = fill_times(trade)
    if contract["expiry"] < exit_at.date():
        raise ValueError("trade spans contract expiry")
    entry, bought = _premium(db, kite, contract, entry_at, listed, "open")
    # Fixed Profit's exit timestamp identifies the minute containing the stop/target.
    field = "close" if trade.strategy_key == "fixed_profit_filtered" else "open"
    exit_price, sold = _premium(db, kite, contract, exit_at, listed, field)
    tick = Decimal(str(contract["tick_size"]))
    slip = OPTION_SLIPPAGE_TICKS * tick
    entry += slip
    exit_price -= slip
    if exit_price <= 0:
        raise ValueError("nonpositive sell estimate")
    quantity = int(contract["lot_size"])
    return dict(option_symbol=contract["tradingsymbol"], option_expiry=contract["expiry"],
                option_strike=Decimal(str(contract["strike"])), lot_count=1, quantity=quantity,
                entry_premium=entry, exit_premium=exit_price,
                entry_confirmed_at=entry_at.astimezone(timezone.utc),
                exit_confirmed_at=exit_at.astimezone(timezone.utc),
                gross_option_pnl=(exit_price - entry) * quantity,
                error_message=f"{ESTIMATE_NOTE} ({bought} open / {sold} {field}, two adverse ticks per side)")


def price_proxies(factory, kite, instruments, user_id, *, keys=REPLAY_KEYS, dates=None, dry_run=False):
    """Value only unpriced day-end proxies. Re-running never reprices a completed estimate."""
    from trading.ema_feed import Calendar
    from trading.strategy_records import StrategyRun, StrategyTrade as T

    calendar = Calendar(factory)
    contracts = [c for c in instruments if c.get("name") == "NIFTY" and c.get("expiry")
                 and c.get("instrument_type") in {"CE", "PE", "FUT"}]
    listed = {c["instrument_token"]: c["tradingsymbol"] for c in contracts}
    query = select(T, StrategyRun).join(StrategyRun, T.strategy_run_id == StrategyRun.id).where(
        T.user_id == user_id, T.strategy_key.in_(REPLAY_KEYS.intersection(keys)),
        T.mode == "paper", T.status == "closed", T.error_message == PROXY_NOTE,
        T.gross_option_pnl.is_(None), T.entry_premium.is_(None), T.exit_premium.is_(None),
        T.entry_order_id.is_(None), T.exit_order_id.is_(None), T.protection_order_id.is_(None),
        T.exit_signal_time.is_not(None), StrategyRun.user_id == user_id,
        StrategyRun.strategy_key == T.strategy_key, StrategyRun.mode == "paper",
        StrategyRun.status == "completed").order_by(T.id)
    if dates is not None:
        query = query.where(T.trading_date.in_(dates))
    if not dry_run:
        query = query.with_for_update()
    count = 0
    now = datetime.now(timezone.utc)
    snapshots = {}
    with factory() as db:
        monthly_history = db.scalars(select(T.option_expiry).distinct().where(
            T.user_id == user_id, T.strategy_key.in_(EMA_KEYS), T.entry_premium > 0,
            T.option_symbol.like("NIFTY%"), T.entry_reason != "day_end_replay",
            T.status.in_(("closed", "open"))).order_by(T.option_expiry)).all()
        for trade, run in db.execute(query).all():
            if ((run.configuration or {}).get("day_end_backfill") is not True or
                    trade.option_symbol != f"NIFTY INDEX PROXY {trade.side}"):
                continue
            day = trade.trading_date
            if day not in snapshots:
                snapshots[day] = db.execute(text("""
                    SELECT expiry_role, expiry, strike, option_type AS instrument_type,
                           instrument_token, symbol AS tradingsymbol, lot_size, tick_size
                      FROM nifty_option_snapshots WHERE session_date=:day
                """), {"day": day}).mappings().all()
            try:
                contract = select_contract(trade, snapshots[day], contracts, calendar,
                                           now.astimezone(IST).date(), monthly_history)
                values = estimate(db, kite, trade, contract, listed)
            except ValueError as exc:
                log.warning("Replay #%s kept as index only: %s", trade.id, exc)
                continue
            except SQLAlchemyError:
                raise
            except Exception as exc:
                log.warning("Replay #%s option read failed (%s)", trade.id, type(exc).__name__)
                continue
            log.info("Replay #%s %s buy=%s sell=%s qty=%s estimated gross=%s", trade.id,
                     values["option_symbol"], values["entry_premium"], values["exit_premium"],
                     values["quantity"], values["gross_option_pnl"])
            if not dry_run:
                for name, value in values.items():
                    setattr(trade, name, value)
                trade.updated_at = now
                run.configuration = {**run.configuration, "price_source": "nifty_index_with_option_estimates",
                                     "option_slippage_ticks": str(OPTION_SLIPPAGE_TICKS)}
                run.updated_at = now
            count += 1
    return count
