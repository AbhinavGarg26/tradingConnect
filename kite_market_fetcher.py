#!/usr/bin/env python3
"""
kite_market_fetcher.py
Fetches Nifty / BankNifty / VIX market data via Kite Connect and writes
MarketSnapshot + InstrumentWatchlist live-price rows to the shared PostgreSQL DB.

Runs via APScheduler every 15 minutes during market hours.
Project path: /Users/abhinavgarg/Documents/Projects/kiteConnect/

Requirements:
  pip install kiteconnect apscheduler pandas pandas-ta python-dotenv sqlalchemy
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from typing import Optional

import pandas as pd
from apscheduler.schedulers.blocking import BlockingScheduler
from dotenv import load_dotenv
from kiteconnect.exceptions import NetworkException

from engines.sr_engine import compute_sr_levels
from database.records_validation.db_values import normalize_db_params
from indicators.adx import compute_adx
from indicators.macd import calculate_macd
from database.records_validation.instrument_catalog import catalog_values
from database.market_snapshot import sync_timeframe_snapshots
from database.live_market_state import upsert_live_metric
from market.tracks.price_movement import track_price_movement
from market.alerts.proximity_alerts import ALERT_WINDOW, alert_is_due, proximity_condition

load_dotenv()
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from trading.database import get_db
from trading.alerts import Alerter
from trading.service_runtime import ServiceRuntimeMonitor
from trading.repositories import MarketConfigRepo
from trading.user_token import SessionUnavailable, fetch_user_token

try:
    import talib

    USE_TALIB = True
except ImportError:
    import pandas_ta as pta

    USE_TALIB = False

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)
runtime_monitor = ServiceRuntimeMonitor(
    "kite_market_fetcher", log, token_alerts_during_market_session=True
)

IST = ZoneInfo("Asia/Kolkata")

# ── Config ────────────────────────────────────────────────────────────────────
# Tokens used for historical_data() calls
INSTRUMENT_TOKENS = {
    "NIFTY 50": 256265,
    "NIFTY BANK": 260105,
    "INDIA VIX": 264969,
}

# Quote keys used for kite.quote() — format is "EXCHANGE:TRADINGSYMBOL"
# kite.quote() does NOT accept instrument tokens, only trading symbols
QUOTE_KEYS = {
    "NIFTY 50": "NSE:NIFTY 50",
    "NIFTY BANK": "NSE:NIFTY BANK",
    "INDIA VIX": "NSE:INDIA VIX",
}

# Days of daily candles fetched to warm up sr_engine for live S/R
SR_DAILY_LOOKBACK_DAYS = 60
# Days of 15-min candles for volume profile
SR_INTRADAY_LOOKBACK_DAYS = 30

# Daily relative-volume alerts compare cumulative volume with the average
# cumulative volume at the same time across the previous trading sessions.
DAILY_RVOL_LOOKBACK_SESSIONS = 20
DAILY_RVOL_ALERT_RATIO = 1.5
MOVEMENT_ALERT_PCT = 2.0

# Anchors live for the lifetime of the continuously running fetcher. An anchor
# changes only after its symbol crosses the movement threshold.
_movement_tracking_points: dict[str, float] = {}
_known_watchlist_ids: set[str] = set()
_daily_ema_cache: dict[tuple[int, object], dict] = {}
_instrument_master_cache: dict[tuple[str, object], list[dict]] = {}

# market_breath.py owns NIFTY 50 snapshot persistence. A single writer avoids
# overlapping rows created at slightly different timestamps.
MARKET_BREATH_OWNED_SYMBOLS = {"NIFTY 50"}

ANALYSIS_TIMEFRAMES = {
    "15m": ("15minute", timedelta(minutes=30)),
    "1h": ("60minute", timedelta(hours=2)),
    "3h": ("60minute", timedelta(hours=4)),
    "1d": ("day", timedelta(days=3)),
    "1w": ("day", timedelta(days=10)),
    "1mo": ("day", timedelta(days=40)),
}
MAX_TIMEFRAME_SYNCS_PER_INSTRUMENT = 3
NIFTY_OPTION_CATALOG_REQUEST = "__NIFTY_OPTION_CHAIN__"


def market_session_active(now: Optional[datetime] = None) -> bool:
    """True only while NSE is open, including the brief post-close refresh window."""
    current = now or datetime.now(IST)
    current = current.astimezone(IST) if current.tzinfo else current.replace(tzinfo=IST)
    if current.weekday() >= 5:
        return False
    minutes = current.hour * 60 + current.minute
    return 9 * 60 + 15 <= minutes <= 15 * 60 + 35


def should_persist_market_snapshot(symbol: str) -> bool:
    return symbol not in MARKET_BREATH_OWNED_SYMBOLS


def due_analysis_timeframes(latest_by_timeframe: dict, now: datetime) -> list[str]:
    """Return missing/stale analysis candles in entry-to-regime priority order."""
    reference = analysis_freshness_reference(now)
    due = []
    for label, (_interval, freshness) in ANALYSIS_TIMEFRAMES.items():
        captured_at = latest_by_timeframe.get(label)
        if captured_at is None:
            due.append(label)
            continue
        captured_at = pd.Timestamp(captured_at)
        if captured_at.tzinfo is None:
            captured_at = captured_at.tz_localize(IST)
        else:
            captured_at = captured_at.tz_convert(IST)
        if pd.Timestamp(reference) - captured_at > freshness:
            due.append(label)
    return due


def analysis_freshness_reference(now: datetime) -> datetime:
    """Return the latest plausible NSE candle time, ignoring closed-market hours."""
    current = pd.Timestamp(now)
    if current.tzinfo is None:
        current = current.tz_localize(IST)
    else:
        current = current.tz_convert(IST)

    while current.weekday() >= 5:
        current = (current - pd.Timedelta(days=1)).normalize() + pd.Timedelta(hours=15, minutes=30)
    market_open = current.normalize() + pd.Timedelta(hours=9, minutes=15)
    market_close = current.normalize() + pd.Timedelta(hours=15, minutes=30)
    if current < market_open:
        current = current - pd.Timedelta(days=1)
        while current.weekday() >= 5:
            current -= pd.Timedelta(days=1)
        return (current.normalize() + pd.Timedelta(hours=15, minutes=30)).to_pydatetime()
    if current > market_close:
        return market_close.to_pydatetime()
    return current.to_pydatetime()


def hydrate_missing_analysis_snapshots(kite, db: Session, symbol: str, token: int, now: datetime) -> None:
    """Backfill a bounded number of missing/stale analysis timeframes per cycle."""
    rows = db.execute(text("""
        SELECT timeframe, MAX(captured_at) AS captured_at
          FROM market_snapshots
         WHERE symbol = :symbol AND timeframe IN ('15m', '1h', '3h', '1d', '1w', '1mo')
         GROUP BY timeframe
    """), {"symbol": symbol}).fetchall()
    latest = {row[0]: row[1] for row in rows}
    due = due_analysis_timeframes(latest, now)[:MAX_TIMEFRAME_SYNCS_PER_INSTRUMENT]
    for label in due:
        interval = ANALYSIS_TIMEFRAMES[label][0]
        try:
            written = sync_timeframe_snapshots(
                kite, db, symbol, token,
                interval=interval, db_timeframe_label=label,
            )
            if written:
                log.info("Hydrated %s %s analysis candles", symbol, label)
        except Exception as exc:
            log.warning("%s %s analysis hydration failed: %s", symbol, label, exc)


def hydrate_analysis_universe() -> None:
    """Hydrate active watchlist history only while the market session is active."""
    now = datetime.now(IST)
    if not market_session_active(now):
        return
    try:
        kite, _user_id = fetch_user_token(log)
        with get_db() as db:
            for tracker in get_active_watchlist(db):
                instrument_id = ensure_catalog_instrument(kite, db, tracker)
                if instrument_id is None:
                    continue
                token = db.execute(
                    text("SELECT instrument_token FROM instruments WHERE id = :id"),
                    {"id": instrument_id},
                ).scalar()
                if token:
                    hydrate_missing_analysis_snapshots(
                        kite, db, tracker["symbol"], int(token), now
                    )
    except SystemExit:
        log.warning("Analysis hydration skipped: Kite token is unavailable")
    except Exception as exc:
        log.error("Analysis universe hydration failed: %s", exc, exc_info=True)


# ── DB helpers — all accept SQLAlchemy Session ────────────────────────────────

def insert_market_snapshot(db: Session, data: dict) -> None:
    """Insert a new snapshot row (keeps full history for chart sparklines)."""
    data = normalize_db_params(data)
    cols = ", ".join(data.keys())
    ph = ", ".join(f":{k}" for k in data.keys())
    db.execute(text(f"INSERT INTO market_snapshots ({cols}) VALUES ({ph})"), data)
    db.commit()


def update_watchlist_prices(
        db: Session,
        symbol: str,
        ltp: float,
        day_pct: float,
        rsi: Optional[float],
        vol_ratio: Optional[float],
        adx: Optional[float],
        macd: Optional[float],
        macd_signal: Optional[float],
        vwap: Optional[float],
        daily_emas: dict,
) -> None:
    db.execute(
        text("""
            UPDATE instrument_watchlists
               SET ltp               = :ltp,
                   day_change_pct    = :day_pct,
                   rsi_14            = :rsi,
                   adx_14            = :adx,
                   macd_value        = :macd,
                   macd_signal       = :macd_signal,
                   vwap              = :vwap,
                   indicators_captured_at = NOW(),
                   volume_ratio      = :vol_ratio,
                   last_refreshed_at = NOW()
                 , ema_65            = :ema_65
                 , ema_100           = :ema_100
                 , ema_200           = :ema_200
                 , daily_emas_captured_at = :daily_emas_captured_at
             WHERE symbol = :symbol
        """),
        {
            "ltp": ltp,
            "day_pct": day_pct,
            "rsi": rsi,
            "adx": adx,
            "macd": macd,
            "macd_signal": macd_signal,
            "vwap": vwap,
            "vol_ratio": vol_ratio,
            "symbol": symbol,
            "ema_65": daily_emas.get(65),
            "ema_100": daily_emas.get(100),
            "ema_200": daily_emas.get(200),
            "daily_emas_captured_at": daily_emas.get("captured_at"),
        }
    )
    db.commit()


def update_watchlist_quote(
        db: Session,
        tracker_id,
        ltp: float,
        day_pct: float,
) -> None:
    """Persist a newly discovered instrument's quote before slower history work."""
    db.execute(text("""
        UPDATE instrument_watchlists
           SET ltp = :ltp,
               day_change_pct = :day_pct,
               last_refreshed_at = NOW(),
               updated_at = NOW()
         WHERE id = :tracker_id
    """), {
        "tracker_id": tracker_id,
        "ltp": ltp,
        "day_pct": day_pct,
    })
    db.commit()


def get_active_watchlist(db: Session) -> list[dict]:
    result = db.execute(text("""
        SELECT id, instrument_id, symbol, exchange, support_level, resistance_level
          FROM instrument_watchlists
         WHERE status NOT IN ('exited', 'disabled')
    """))
    cols = list(result.keys())
    return [dict(zip(cols, row)) for row in result.fetchall()]


def ensure_catalog_instrument(kite, db: Session, tracker: dict) -> Optional[int]:
    """Resolve by the exact exchange master token, including already linked trackers."""
    symbol = str(tracker["symbol"]).upper()
    exchange = str(tracker.get("exchange") or "NSE").upper()
    master_key = (exchange, datetime.now(IST).date())
    if master_key not in _instrument_master_cache:
        _instrument_master_cache[master_key] = kite.instruments(exchange)
    matches = [row for row in _instrument_master_cache[master_key]
               if str(row.get("tradingsymbol", "")).upper() == symbol
               and str(row.get("exchange", "")).upper() == exchange]
    if len(matches) != 1:
        log.warning("No unique Kite instrument for %s:%s", exchange, symbol)
        return None

    values = catalog_values(matches[0])
    instrument_id = db.execute(text("""
        SELECT id FROM instruments WHERE instrument_token = :instrument_token
        AND exchange = :exchange AND is_active
        AND (UPPER(symbol) = :symbol OR (
            :exchange = 'NSE' AND :symbol = 'NIFTY 50' AND :segment = 'INDICES'
            AND instrument_token = 256265 AND UPPER(symbol) = 'NIFTY'
        ))
    """), values).scalar()
    if instrument_id is None:
        # Never overwrite an unrelated symbol that reused this token.
        instrument_id = db.execute(text("""
            INSERT INTO instruments (
                symbol, exchange, segment, instrument_type, instrument_token,
                lot_size, tick_size, expiry_date, strike_price, is_active, created_at, updated_at
            ) VALUES (
                :symbol, :exchange, :segment, :instrument_type, :instrument_token,
                :lot_size, :tick_size, :expiry_date, :strike_price, TRUE, NOW(), NOW()
            )
            ON CONFLICT (instrument_token) DO UPDATE SET is_active = TRUE, updated_at = NOW()
            WHERE UPPER(instruments.symbol) = EXCLUDED.symbol AND instruments.exchange = EXCLUDED.exchange
            RETURNING id
        """), values).scalar()
        if instrument_id is None:
            log.error("Conflicting instrument token for %s:%s", exchange, symbol)
            return None
    elif instrument_id == tracker.get("instrument_id"):
        return instrument_id

    db.execute(text("""
        UPDATE instrument_watchlists
        SET instrument_id = :instrument_id, updated_at = NOW()
        WHERE id = :tracker_id
    """), {"instrument_id": instrument_id, "tracker_id": tracker["id"]})
    db.commit()
    tracker["instrument_id"] = instrument_id
    log.info("Linked tracker %s to Kite instrument id=%s", symbol, instrument_id)
    return instrument_id


# ── Technical indicators ──────────────────────────────────────────────────────

def _safe(val) -> Optional[float]:
    try:
        f = float(val)
        return None if (f != f or abs(f) == float("inf")) else f
    except Exception:
        return None


def _latest_indicator(values) -> Optional[float]:
    """Return the newest indicator value, including for short data series.

    pandas-ta returns ``None`` when there are fewer candles than an
    indicator's requested length.  A newly tracked instrument commonly has
    less than 50 five-minute candles, so that is an expected warm-up state and
    must not abort the complete market refresh.
    """
    if values is None:
        return None
    try:
        latest = values.iloc[-1]
    except AttributeError:
        try:
            latest = values[-1]
        except (IndexError, KeyError, TypeError):
            return None
    except IndexError:
        return None
    return _safe(latest)


def compute_indicators(candles: pd.DataFrame) -> dict:
    """
    Compute intraday indicators from 5-min candle DataFrame.
    Returns dict of latest values.

    VWAP is reset to today's session only (9:15 AM onwards).
    The full 2-day candle history is kept so RSI/EMA have enough bars,
    but VWAP cumsum only runs over today's candles.
    """
    c = candles["close"]
    v = candles["volume"]

    enriched = calculate_macd(candles.copy())
    enriched = compute_adx(enriched, period=14)
    latest = enriched.iloc[-1]

    if USE_TALIB:
        rsi = _latest_indicator(talib.RSI(c, timeperiod=14))
        ema20 = _latest_indicator(talib.EMA(c, timeperiod=20))
        ema50 = _latest_indicator(talib.EMA(c, timeperiod=50))
    else:
        rsi = _latest_indicator(pta.rsi(c, length=14))
        ema20 = _latest_indicator(pta.ema(c, length=20))
        ema50 = _latest_indicator(pta.ema(c, length=50))

    # Compare the latest completed candle with the preceding 20 candles. If
    # the current candle were included in its own baseline, large surges would
    # be understated.
    baseline_volumes = v.iloc[:-1].tail(20)
    avg_vol = baseline_volumes.mean() if not baseline_volumes.empty else float("nan")

    # VWAP resets at market open each day — filter to today's session only
    if "date" not in candles.columns:
        # historical_data returns 'date' key; ensure column exists
        today_candles = candles
    else:
        today_date = pd.Timestamp.now(tz="Asia/Kolkata").date()
        today_candles = candles[
            pd.to_datetime(candles["date"]).dt.tz_convert("Asia/Kolkata").dt.date == today_date
            ]

    if today_candles.empty:
        # Fallback: use all candles (e.g. called after hours)
        today_candles = candles

    tv = today_candles["volume"]
    typical_price = (today_candles["high"] + today_candles["low"] + today_candles["close"]) / 3
    cumvol = tv.cumsum()
    vwap_series = (typical_price * tv).cumsum() / cumvol
    vwap = vwap_series.iloc[-1] if not vwap_series.empty else float("nan")

    return {
        "rsi_14": rsi,
        "ema_20": ema20,
        "ema_50": ema50,
        "vwap": _safe(vwap),
        "adx_14": _safe(latest.get("adx")),
        "macd_value": _safe(latest.get("macd_line")),
        "macd_signal": _safe(latest.get("signal_line")),
        "volume": int(tv.iloc[-1]) if not today_candles.empty else int(v.iloc[-1]),
        "avg_volume_20d": int(avg_vol) if avg_vol == avg_vol else None,
    }


def daily_rvol_metrics(
    intraday_candles: list[dict],
    daily_candles: list[dict],
    now: datetime,
    market_close: bool = False,
) -> Optional[dict]:
    """Return time-adjusted daily RVOL, or completed-day RVOL after close.

    Intraday volume is only comparable with the same elapsed session time on
    prior days. At 10:00, for example, it uses each prior day's volume from
    09:15 through 10:00 rather than comparing with a full trading day.
    """
    if not intraday_candles:
        return None

    frame = pd.DataFrame(intraday_candles)
    required = {"date", "volume"}
    if frame.empty or not required.issubset(frame.columns):
        return None

    timestamps = pd.to_datetime(frame["date"])
    if timestamps.dt.tz is None:
        timestamps = timestamps.dt.tz_localize(IST)
    else:
        timestamps = timestamps.dt.tz_convert(IST)
    frame = frame.assign(timestamp=timestamps, volume=pd.to_numeric(frame["volume"], errors="coerce").fillna(0))
    frame = frame[(frame["timestamp"].dt.weekday < 5) & (frame["timestamp"].dt.time >= datetime.strptime("09:15", "%H:%M").time())]
    if frame.empty:
        return None

    now_ist = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    today = now_ist.date()
    if market_close:
        today_volume = int(frame.loc[frame["timestamp"].dt.date == today, "volume"].sum())
        daily_frame = pd.DataFrame(daily_candles)
        if daily_frame.empty or not {"date", "volume"}.issubset(daily_frame.columns):
            return None
        daily_dates = pd.to_datetime(daily_frame["date"])
        if daily_dates.dt.tz is None:
            daily_dates = daily_dates.dt.tz_localize(IST)
        else:
            daily_dates = daily_dates.dt.tz_convert(IST)
        completed = pd.to_numeric(daily_frame.assign(timestamp=daily_dates).loc[
            daily_dates.dt.date < today, "volume"
        ], errors="coerce").dropna().tail(DAILY_RVOL_LOOKBACK_SESSIONS)
        expected_volume = completed.mean() if not completed.empty else 0
        mode = "completed daily"
    else:
        cutoff = now_ist.time()
        comparable = frame[frame["timestamp"].dt.time < cutoff]
        volumes_by_day = comparable.groupby(comparable["timestamp"].dt.date)["volume"].sum()
        today_volume = int(volumes_by_day.get(today, 0))
        expected = volumes_by_day[volumes_by_day.index < today].tail(DAILY_RVOL_LOOKBACK_SESSIONS)
        expected_volume = expected.mean() if not expected.empty else 0
        mode = "time-adjusted daily"

    if today_volume <= 0 or not expected_volume or pd.isna(expected_volume):
        return None
    return {
        "volume": today_volume,
        "expected_volume": int(round(expected_volume)),
        "volume_ratio": round(today_volume / float(expected_volume), 2),
        "sessions": int(len(completed) if market_close else len(expected)),
        "mode": mode,
    }


def get_daily_emas(kite, instrument_token: int, now: datetime) -> dict:
    cache_key = (instrument_token, now.date())
    if cache_key in _daily_ema_cache:
        return _daily_ema_cache[cache_key]
    candles = kite.historical_data(instrument_token, now - timedelta(days=450), now, "day")
    closes = pd.Series([float(candle["close"]) for candle in candles], dtype="float64")
    values = {
        period: _safe(closes.ewm(span=period, adjust=False, min_periods=period).mean().iloc[-1])
        if len(closes) >= period else None
        for period in (65, 100, 200)
    }
    values["captured_at"] = now
    _daily_ema_cache[cache_key] = values
    return values


def active_support_levels(db: Session, user_id: int, instrument_id) -> list[dict]:
    if not instrument_id:
        return []
    return list(db.execute(text("""
        SELECT id, level_type, price_level, zone_lower, zone_upper, timeframe
        FROM support_levels
        WHERE user_id = :user_id AND instrument_id = :instrument_id
          AND is_active = TRUE
          AND (valid_from IS NULL OR valid_from <= NOW())
          AND (valid_until IS NULL OR valid_until >= NOW())
        ORDER BY level_type, price_level
    """), {"user_id": user_id, "instrument_id": instrument_id}).mappings())


def due_proximity_alerts(db: Session, user_id: int, symbol: str, conditions: list[dict], now: datetime) -> list[dict]:
    db.execute(text("""
        DELETE FROM market_live_state
        WHERE entity_type = 'INSTRUMENT' AND metric_type = 'PROXIMITY_ALERT'
          AND payload->>'expires_at' IS NOT NULL
          AND (payload->>'expires_at')::timestamptz <= NOW()
    """))
    due = []
    for condition in conditions:
        metric_key = f"{user_id}:{condition['key']}"
        state = db.execute(text("""
            SELECT payload FROM market_live_state
            WHERE entity_type = 'INSTRUMENT' AND entity_key = :symbol
              AND metric_type = 'PROXIMITY_ALERT' AND metric_key = :metric_key
        """), {"symbol": symbol, "metric_key": metric_key}).scalar() or {}
        last_alert_at = ServiceRuntimeMonitor._parse_time(state.get("last_alert_at"))
        count = int(state.get("alert_count", 0))
        expires_at = ServiceRuntimeMonitor._parse_time(state.get("expires_at")) or (now + ALERT_WINDOW)
        if alert_is_due(now, count, last_alert_at):
            due.append({
                **condition, "symbol": symbol, "metric_key": metric_key,
                "alert_count": count, "expires_at": expires_at,
            })
    return due


def mark_proximity_alerts_sent(db: Session, alerts: list[dict], now: datetime) -> None:
    for alert in alerts:
        count = alert["alert_count"] + 1
        payload = {
            "condition_key": alert["key"],
            "condition_label": alert["label"],
            "alert_count": count,
            "last_alert_at": now.isoformat(),
            "expires_at": alert["expires_at"].isoformat(),
            "reference": alert["reference"],
            "ltp": alert["ltp"],
        }
        db.execute(text("""
            INSERT INTO market_live_state (
                entity_type, entity_key, metric_type, metric_key,
                numeric_value, payload, event_time, is_complete, created_at, updated_at
            ) VALUES (
                'INSTRUMENT', :symbol, 'PROXIMITY_ALERT', :metric_key,
                :count, CAST(:payload AS JSONB), :event_time, TRUE, NOW(), NOW()
            )
            ON CONFLICT (entity_type, entity_key, metric_type, metric_key)
            DO UPDATE SET numeric_value = EXCLUDED.numeric_value,
                payload = EXCLUDED.payload, event_time = EXCLUDED.event_time,
                updated_at = NOW()
        """), {
            "symbol": alert["symbol"], "metric_key": alert["metric_key"],
            "count": count, "payload": json.dumps(payload), "event_time": now,
        })


def compute_mood_score(day_pct, week_pct, month_pct, rsi, above_vwap, vol_ratio) -> int:
    score = 0
    score += max(min((day_pct or 0) * 4, 20), -20)
    score += max(min((week_pct or 0) * 2, 10), -10)
    score += max(min((month_pct or 0) * 1, 10), -10)
    if rsi:
        score += max(min((rsi - 50) * 0.5, 25), -25)
    score += 15 if above_vwap else -15
    if vol_ratio and vol_ratio > 1.5:
        score += 10 if (day_pct or 0) > 0 else -10
    return max(min(int(score), 100), -100)


def mood_label_from_score(score: int) -> str:
    if score >= 60:  return "Strong Bull"
    if score >= 20:  return "Bull"
    if score >= -19: return "Neutral"
    if score >= -59: return "Bear"
    return "Strong Bear"


def trend_direction(score: int) -> str:
    if score >= 20:  return "bullish"
    if score <= -20: return "bearish"
    return "sideways"


def generate_trade_signals(snap: dict) -> list:
    signals = []
    ltp = snap.get("ltp", 0)
    rsi = snap.get("rsi_14")
    vwap = snap.get("vwap")
    s1 = snap.get("support_1")
    r1 = snap.get("resistance_1")

    if not all([ltp, rsi, vwap, s1, r1]):
        return signals

    if abs(ltp - s1) / s1 < 0.005 and 30 <= rsi <= 45:
        sl = round(s1 * 0.995, 2)
        target = round(ltp + (ltp - sl) * 2, 2)
        signals.append({
            "direction": "long", "strategy": "Support Bounce", "strength": "moderate",
            "entry": ltp, "stop_loss": sl, "target": target,
            "notes": f"Price at S1 ({s1}), RSI recovering from oversold",
        })

    if ltp > vwap and snap.get("day_change_pct", 0) > 0.3:
        sl = round(vwap * 0.998, 2)
        target = round(ltp + (ltp - sl) * 1.5, 2)
        signals.append({
            "direction": "long", "strategy": "VWAP Reclaim", "strength": "moderate",
            "entry": ltp, "stop_loss": sl, "target": target,
            "notes": f"Price reclaimed VWAP ({vwap})",
        })

    if abs(ltp - r1) / r1 < 0.004 and rsi > 65:
        sl = round(r1 * 1.005, 2)
        target = round(ltp - (sl - ltp) * 2, 2)
        signals.append({
            "direction": "short", "strategy": "Resistance Rejection", "strength": "moderate",
            "entry": ltp, "stop_loss": sl, "target": target,
            "notes": f"Price at R1 ({r1}), RSI overbought",
        })

    return signals


def quote_is_current_session(quote: dict, now: datetime) -> bool:
    """Return False when Kite is serving a stale quote on a market holiday."""
    quote_time = quote.get("timestamp") or quote.get("last_trade_time")
    if quote_time is None:
        # Some quote modes omit timestamps. Allow the fetch and rely on the
        # weekday/time guard instead of treating missing metadata as failure.
        return True

    parsed = pd.Timestamp(quote_time)
    if parsed.tzinfo is None:
        parsed = parsed.tz_localize(IST)
    else:
        parsed = parsed.tz_convert(IST)
    return parsed.date() == now.date()


# ── Main fetch + write job ────────────────────────────────────────────────────

def fetch_and_write():
    now = datetime.now(IST)

    if not market_session_active(now):
        log.info("Market closed — skipping fetch without checking Kite token")
        return

    try:
        kite, user_id = fetch_user_token(log)
    except SystemExit:
        runtime_monitor.degraded("Kite token expired or missing")
        return
    except Exception as e:
        log.error(f"fetch_user_token failed: {e}")
        runtime_monitor.exception(e, "Creating Kite session")
        return

    try:
        with get_db() as db:
            _run_fetch(kite, db, now, user_id)
        runtime_monitor.success("Market and watchlist refresh completed")
    except Exception as e:
        log.error(f"fetch_and_write error: {e}", exc_info=True)
        runtime_monitor.exception(e, "Market and watchlist refresh")


def refresh_new_watchlist_instrument(kite, db: Session, tracker: dict, now: datetime) -> bool:
    """Link and hydrate one new tracker without running the full market pipeline."""
    instrument_id = ensure_catalog_instrument(kite, db, tracker)
    if instrument_id is None:
        return False

    token = db.execute(
        text("SELECT instrument_token FROM instruments WHERE id = :id"),
        {"id": instrument_id},
    ).scalar()
    if not token:
        log.warning("No Kite token stored for new tracker %s", tracker["symbol"])
        return False

    exchange = str(tracker.get("exchange") or "NSE").upper()
    symbol = str(tracker["symbol"]).upper()
    quote_key = f"{exchange}:{symbol}"
    quote = kite.quote([quote_key]).get(quote_key, {})
    if not quote or quote.get("last_price") is None:
        log.warning("Kite returned no quote for new tracker %s", quote_key)
        return False

    ltp = float(quote["last_price"])
    previous_close = (quote.get("ohlc") or {}).get("close")
    day_pct = (
        round((ltp - float(previous_close)) / float(previous_close) * 100, 2)
        if previous_close else 0.0
    )

    # Make the tracker useful immediately. Historical backfill can take several
    # API calls, so it deliberately happens only after this transaction commits.
    update_watchlist_quote(db, tracker["id"], ltp, day_pct)
    _known_watchlist_ids.add(str(tracker["id"]))
    log.info("New tracker %s quote saved at %.2f", quote_key, ltp)

    hydrate_missing_analysis_snapshots(kite, db, symbol, int(token), now)
    return True


def discover_new_watchlist_instruments() -> None:
    """Promptly link and hydrate newly added active watchlist rows."""
    now = datetime.now(IST)
    if not market_session_active(now):
        return

    try:
        kite, _user_id = fetch_user_token(log)
        with get_db() as db:
            active = get_active_watchlist(db)
            active_ids = {str(inst["id"]) for inst in active}
            # Forget removed/disabled rows so enabling one causes a fresh sync.
            _known_watchlist_ids.intersection_update(active_ids)
            new_instruments = [
                inst for inst in active if str(inst["id"]) not in _known_watchlist_ids
            ]
            if not new_instruments:
                return

            log.info(
                "Discovered %d new watchlist instrument(s): %s",
                len(new_instruments),
                ", ".join(inst["symbol"] for inst in new_instruments),
            )
            for tracker in new_instruments:
                try:
                    refresh_new_watchlist_instrument(kite, db, tracker, now)
                except Exception as exc:
                    # One bad symbol must not delay the remaining new trackers.
                    log.warning(
                        "New tracker refresh failed for %s: %s",
                        tracker["symbol"], exc, exc_info=True,
                    )
    except SystemExit:
        log.warning("Watchlist discovery skipped: Kite token is unavailable")
    except Exception as e:
        log.error("Watchlist discovery failed: %s", e, exc_info=True)


def refresh_final_session_watchlist_quotes() -> None:
    """Update tracker LTPs near the close without running indicator backfills."""
    try:
        kite, _user_id = fetch_user_token(log)
        with get_db() as db:
            trackers = get_active_watchlist(db)
            quote_keys = [
                f"{str(item.get('exchange') or 'NSE').upper()}:{str(item['symbol']).upper()}"
                for item in trackers
            ]
            if not quote_keys:
                return
            quotes = kite.quote(quote_keys)
            for tracker, quote_key in zip(trackers, quote_keys):
                quote = quotes.get(quote_key, {})
                if quote.get("last_price") is None:
                    continue
                ltp = float(quote["last_price"])
                previous_close = (quote.get("ohlc") or {}).get("close")
                day_pct = (
                    round((ltp - float(previous_close)) / float(previous_close) * 100, 2)
                    if previous_close else 0.0
                )
                update_watchlist_quote(db, tracker["id"], ltp, day_pct)
    except SystemExit:
        log.warning("Final-session quote refresh skipped: Kite token unavailable")
    except Exception as exc:
        log.error("Final-session quote refresh failed: %s", exc, exc_info=True)


def send_daily_volume_alerts(market_close: bool = False) -> None:
    """Send a consolidated, session-aware daily volume alert for the watchlist."""
    now = datetime.now(IST)
    if not market_session_active(now):
        return

    try:
        kite, user_id = fetch_user_token(log)
        with get_db() as db:
            alerts: list[dict] = []
            for tracker in get_active_watchlist(db):
                if ensure_catalog_instrument(kite, db, tracker) is None:
                    continue
                symbol = str(tracker["symbol"]).upper()
                exchange = str(tracker.get("exchange") or "NSE").upper()
                quote_key = f"{exchange}:{symbol}"
                quote = kite.quote([quote_key]).get(quote_key, {})
                token = quote.get("instrument_token")
                if not token:
                    continue

                try:
                    intraday = kite.historical_data(token, now - timedelta(days=35), now, "5minute")
                    daily = kite.historical_data(token, now - timedelta(days=45), now, "day") if market_close else []
                except NetworkException as exc:
                    log.warning("RVOL history unavailable for %s: %s", quote_key, exc)
                    continue
                metrics = daily_rvol_metrics(intraday, daily, now, market_close=market_close)
                if not metrics or metrics["volume_ratio"] < DAILY_RVOL_ALERT_RATIO:
                    continue

                ltp = float(quote.get("last_price") or 0)
                previous_close = (quote.get("ohlc") or {}).get("close")
                day_pct = round((ltp - float(previous_close)) / float(previous_close) * 100, 2) if previous_close else 0.0
                alerts.append({
                    "symbol": symbol,
                    "ltp": ltp,
                    "day_pct": day_pct,
                    **metrics,
                })

            if alerts:
                Alerter.from_db(db, user_id).daily_volume_rvols(alerts, now, market_close=market_close)
                log.info("Sent %s daily RVOL alert for %d instrument(s)",
                         "close" if market_close else "time-adjusted", len(alerts))
    except SystemExit:
        log.warning("Daily RVOL alert skipped: Kite token unavailable")
    except Exception as exc:
        log.error("Daily RVOL alert failed: %s", exc, exc_info=True)


def process_instrument_catalog_requests() -> None:
    """Resolve symbol lookups queued by the Rails Instrument Tracker form."""
    try:
        with get_db() as db:
            pending = db.execute(text("""
                SELECT 1
                  FROM instrument_catalog_requests
                 WHERE status = 'pending'
                    OR (status = 'processing' AND updated_at < NOW() - INTERVAL '2 minutes')
                 LIMIT 1
            """)).scalar()
            if not pending:
                return

            # The explicit Tracker lookup is the sole out-of-session reason
            # to authenticate with Kite; idle workers never check the token.
            kite, _user_id = fetch_user_token(log)
            requests = list(db.execute(text("""
                SELECT id, symbol, exchange
                  FROM instrument_catalog_requests
                 WHERE status = 'pending'
                    OR (status = 'processing' AND updated_at < NOW() - INTERVAL '2 minutes')
                 ORDER BY created_at ASC
                 LIMIT 10
                 FOR UPDATE SKIP LOCKED
            """)).mappings())
            for request in requests:
                request_id = request["id"]
                symbol = str(request["symbol"]).strip().upper()
                exchange = str(request.get("exchange") or "NSE").strip().upper()
                kite_exchange = "NFO" if exchange == "NFO" else exchange
                db.execute(text("""
                    UPDATE instrument_catalog_requests
                       SET status = 'processing', error_message = NULL, updated_at = NOW()
                     WHERE id = :id
                """), {"id": request_id})
                db.commit()

                try:
                    if symbol == NIFTY_OPTION_CATALOG_REQUEST and kite_exchange == "NFO":
                        loaded = sync_nifty_option_chain(kite, db)
                        db.execute(text("""
                            UPDATE instrument_catalog_requests
                               SET status = 'found', error_message = :message, updated_at = NOW()
                             WHERE id = :id
                        """), {"id": request_id,
                               "message": f"Loaded {loaded} active NIFTY option contracts."})
                        db.commit()
                        log.info("Catalog refresh loaded %s NIFTY option contract(s)", loaded)
                        continue

                    master_key = (kite_exchange, datetime.now(IST).date())
                    if master_key not in _instrument_master_cache:
                        _instrument_master_cache[master_key] = kite.instruments(kite_exchange)
                    match = next((row for row in _instrument_master_cache[master_key]
                                  if str(row.get("tradingsymbol", "")).strip().upper() == symbol), None)
                    if not match:
                        db.execute(text("""
                            UPDATE instrument_catalog_requests
                               SET status = 'not_found',
                                   error_message = :message,
                                   updated_at = NOW()
                             WHERE id = :id
                        """), {"id": request_id,
                               "message": f"{symbol} was not found in Kite's {kite_exchange} instrument catalog."})
                        db.commit()
                        continue

                    values = catalog_values(match)
                    instrument_id = db.execute(text("""
                        INSERT INTO instruments (
                            symbol, exchange, segment, instrument_type, instrument_token,
                            lot_size, tick_size, expiry_date, strike_price, is_active,
                            created_at, updated_at
                        ) VALUES (
                            :symbol, :exchange, :segment, :instrument_type, :instrument_token,
                            :lot_size, :tick_size, :expiry_date, :strike_price, TRUE,
                            NOW(), NOW()
                        )
                        ON CONFLICT (instrument_token) DO UPDATE SET
                            symbol = EXCLUDED.symbol, exchange = EXCLUDED.exchange,
                            segment = EXCLUDED.segment, instrument_type = EXCLUDED.instrument_type,
                            lot_size = EXCLUDED.lot_size, tick_size = EXCLUDED.tick_size,
                            expiry_date = EXCLUDED.expiry_date, strike_price = EXCLUDED.strike_price,
                            is_active = TRUE, updated_at = NOW()
                        RETURNING id
                    """), values).scalar_one()
                    db.execute(text("""
                        UPDATE instrument_catalog_requests
                           SET status = 'found', instrument_id = :instrument_id,
                               error_message = NULL, updated_at = NOW()
                         WHERE id = :id
                    """), {"id": request_id, "instrument_id": instrument_id})
                    db.commit()
                    log.info("Catalog lookup resolved %s:%s as instrument id=%s",
                             kite_exchange, symbol, instrument_id)
                except Exception as exc:
                    db.rollback()
                    db.execute(text("""
                        UPDATE instrument_catalog_requests
                           SET status = 'error', error_message = :message, updated_at = NOW()
                         WHERE id = :id
                    """), {"id": request_id, "message": str(exc)[:250]})
                    db.commit()
                    log.warning("Catalog lookup failed for %s:%s: %s",
                                kite_exchange, symbol, exc, exc_info=True)
    except SystemExit:
        log.warning("Catalog lookup skipped: Kite token is unavailable")
        runtime_monitor.degraded("Catalog lookup needs a valid Kite token")
        runtime_monitor.alert_if_kite_token_is_required(
            "Catalog lookup needs a valid Kite token"
        )
    except Exception as exc:
        log.error("Catalog request processing failed: %s", exc, exc_info=True)


def sync_nifty_option_chain(kite, db: Session) -> int:
    """Store the nearest-expiry ATM NIFTY call/put contracts for Trading Desk.

    This is intentionally a small catalog slice, not a full NFO import. It lets
    the desk recover automatically when a fresh database has no option master.
    """
    master_key = ("NFO", datetime.now(IST).date())
    if master_key not in _instrument_master_cache:
        _instrument_master_cache[master_key] = kite.instruments("NFO")

    today = datetime.now(IST).date()
    candidates = []
    for row in _instrument_master_cache[master_key]:
        values = catalog_values(row)
        if values["instrument_type"] not in {"CE", "PE"}:
            continue
        if not values["symbol"].startswith("NIFTY") or not values["expiry_date"]:
            continue
        if values["expiry_date"] < today or values["strike_price"] is None:
            continue
        candidates.append((values, row))

    if not candidates:
        raise RuntimeError("Kite returned no active NIFTY option contracts")

    expiry = min(values["expiry_date"] for values, _row in candidates)
    expiry_contracts = [(values, row) for values, row in candidates if values["expiry_date"] == expiry]
    quote = kite.quote(["NSE:NIFTY 50"]).get("NSE:NIFTY 50", {})
    spot = float(quote.get("last_price") or 0)
    if spot <= 0:
        raise RuntimeError("Kite did not return a current NIFTY 50 price")

    strikes = sorted({values["strike_price"] for values, _row in expiry_contracts})
    atm = min(strikes, key=lambda strike: abs(strike - spot))
    index = strikes.index(atm)
    selected_strikes = set(strikes[max(0, index - 1): min(len(strikes), index + 2)])
    selected = [values for values, _row in expiry_contracts if values["strike_price"] in selected_strikes]

    for values in selected:
        db.execute(text("""
            INSERT INTO instruments (
                symbol, exchange, segment, instrument_type, instrument_token,
                lot_size, tick_size, expiry_date, strike_price, is_active,
                created_at, updated_at
            ) VALUES (
                :symbol, :exchange, :segment, :instrument_type, :instrument_token,
                :lot_size, :tick_size, :expiry_date, :strike_price, TRUE,
                NOW(), NOW()
            )
            ON CONFLICT (instrument_token) DO UPDATE SET
                symbol = EXCLUDED.symbol, exchange = EXCLUDED.exchange,
                segment = EXCLUDED.segment, instrument_type = EXCLUDED.instrument_type,
                lot_size = EXCLUDED.lot_size, tick_size = EXCLUDED.tick_size,
                expiry_date = EXCLUDED.expiry_date, strike_price = EXCLUDED.strike_price,
                is_active = TRUE, updated_at = NOW()
        """), values)
    db.commit()
    return len(selected)


def process_market_quote_requests() -> None:
    """Resolve Rails-queued open-position LTPs through each user's Kite session."""
    if not market_session_active():
        return

    try:
        with get_db() as db:
            requests = list(db.execute(text("""
                SELECT id, user_id, entity_key, kite_exchange, symbol
                  FROM market_quote_requests
                 WHERE status = 'pending'
                    OR (status = 'processing' AND updated_at < NOW() - INTERVAL '2 minutes')
                 ORDER BY requested_at ASC
                 LIMIT 100
                 FOR UPDATE SKIP LOCKED
            """)).mappings())
            if not requests:
                return

            ids = [row["id"] for row in requests]
            db.execute(text("""
                UPDATE market_quote_requests
                   SET status = 'processing', attempts = attempts + 1, updated_at = NOW()
                 WHERE id IN :ids
            """).bindparams(bindparam("ids", expanding=True)), {"ids": ids})
            db.commit()

            by_user: dict[int, list[dict]] = {}
            for request in requests:
                by_user.setdefault(int(request["user_id"]), []).append(dict(request))

            for user_id, user_requests in by_user.items():
                request_ids = [row["id"] for row in user_requests]
                try:
                    kite, _ = fetch_user_token(log, user_id=user_id)
                    quote_keys = [f"{row['kite_exchange']}:{row['symbol']}" for row in user_requests]
                    quotes = kite.ltp(quote_keys)
                except SystemExit:
                    _fail_market_quote_requests(db, request_ids, "Kite connection is missing or its token has expired")
                    continue
                except Exception as exc:
                    log.warning("Kite quote request failed for user %s: %s", user_id, exc)
                    _fail_market_quote_requests(db, request_ids, str(exc)[:500])
                    continue

                for request in user_requests:
                    key = f"{request['kite_exchange']}:{request['symbol']}"
                    ltp = (quotes.get(key) or {}).get("last_price")
                    if ltp is None or float(ltp) <= 0:
                        _fail_market_quote_requests(db, [request["id"]], "Kite returned no LTP for this instrument")
                        continue

                    upsert_live_metric(
                        db,
                        entity_type="INSTRUMENT",
                        entity_key=request["entity_key"],
                        metric_type="LTP",
                        metric_key="latest",
                        numeric_value=float(ltp),
                        payload={"ltp": float(ltp), "source": "kite_market_fetcher", "quote_key": key},
                        event_time=datetime.now(timezone.utc),
                        is_complete=True,
                    )
                    db.execute(text("""
                        UPDATE market_quote_requests
                           SET status = 'completed', last_quoted_at = NOW(), error_message = NULL, updated_at = NOW()
                         WHERE id = :id
                    """), {"id": request["id"]})
    except Exception as exc:
        log.error("Market quote request processing failed: %s", exc, exc_info=True)


def _fail_market_quote_requests(db: Session, request_ids: list, message: str) -> None:
    db.execute(text("""
        UPDATE market_quote_requests
           SET status = 'failed', error_message = :message, updated_at = NOW()
         WHERE id IN :ids
    """).bindparams(bindparam("ids", expanding=True)),
        {"ids": request_ids, "message": message})


def _run_fetch(kite, db: Session, now: datetime, user_id) -> None:
    """Core fetch logic — separated so get_db() context wraps the whole run."""

    # ── NIFTY 50 — full indicator + S/R fetch ────────────────────────────────
    token = INSTRUMENT_TOKENS["NIFTY 50"]
    quote_key = QUOTE_KEYS["NIFTY 50"]
    quote = kite.quote([quote_key])[quote_key]
    if not quote_is_current_session(quote, now):
        log.info("No current-session Kite quote — market holiday or stale feed; skipping")
        return
    ohlc = quote["ohlc"]

    from_5min = (now - timedelta(days=2)).replace(hour=9, minute=15, second=0, microsecond=0)
    candles = kite.historical_data(token, from_5min, now, "5minute")
    df_5min = pd.DataFrame(candles)

    if df_5min.empty:
        log.warning("No 5-min candle data for NIFTY 50 — skipping run")
        return

    indicators = compute_indicators(df_5min)

    ltp = float(quote["last_price"])
    prev_close = float(ohlc["close"])
    day_pct = round((ltp - prev_close) / prev_close * 100, 2)

    # Week / month % from daily candles
    daily = kite.historical_data(token, now - timedelta(days=35), now, "day")
    df_d = pd.DataFrame(daily)
    week_pct = round((ltp - float(df_d["close"].iloc[-6])) / float(df_d["close"].iloc[-6]) * 100, 2) if len(
        df_d) >= 6 else None
    month_pct = round((ltp - float(df_d["close"].iloc[-22])) / float(df_d["close"].iloc[-22]) * 100, 2) if len(
        df_d) >= 22 else None

    # S/R via sr_engine — daily + 15-min for confluence
    df_daily_sr = pd.DataFrame(
        kite.historical_data(
            token,
            now - timedelta(days=SR_DAILY_LOOKBACK_DAYS),
            now, "day"
        )
    )
    df_daily_sr["date"] = pd.to_datetime(df_daily_sr["date"])

    df_15min_sr = pd.DataFrame(
        kite.historical_data(
            token,
            now - timedelta(days=SR_INTRADAY_LOOKBACK_DAYS),
            now, "15minute"
        )
    )
    if not df_15min_sr.empty:
        df_15min_sr["date"] = pd.to_datetime(df_15min_sr["date"])

    sr_levels = compute_sr_levels(
        daily_df=df_daily_sr,
        intraday_df=df_15min_sr if not df_15min_sr.empty else pd.DataFrame(),
        ref_price=ltp,
    )

    above_vwap = ltp > indicators["vwap"] if indicators["vwap"] else False
    vol_ratio = round(indicators["volume"] / indicators["avg_volume_20d"], 2) if indicators["avg_volume_20d"] else None
    score = compute_mood_score(day_pct, week_pct or 0, month_pct or 0,
                               indicators["rsi_14"], above_vwap, vol_ratio)

    snap = {
        **indicators,
        "support_1": sr_levels.get("support_1"),
        "support_2": sr_levels.get("support_2"),
        "resistance_1": sr_levels.get("resistance_1"),
        "resistance_2": sr_levels.get("resistance_2"),
        "symbol": "NIFTY 50",
        "ltp": ltp,
        "open_price": float(ohlc["open"]),
        "high_price": float(ohlc["high"]),
        "low_price": float(ohlc["low"]),
        "close_price": prev_close,
        "day_change_pct": day_pct,
        "week_change_pct": week_pct,
        "month_change_pct": month_pct,
        "mood_score": score,
        "mood_label": mood_label_from_score(score),
        "trend_direction": trend_direction(score),
        "trade_signals": json.dumps(generate_trade_signals({
            "ltp": ltp, "rsi_14": indicators["rsi_14"],
            "vwap": indicators["vwap"], "day_change_pct": day_pct,
            **sr_levels,
        })),
        "vwap": indicators["vwap"],
        "captured_at": now,
        "created_at": now,
        "updated_at": now,
    }

    if should_persist_market_snapshot(snap["symbol"]):
        insert_market_snapshot(db, snap)
    else:
        log.info(
            "NIFTY 50 snapshot persistence skipped; market_breath is the designated writer"
        )

    # ── BankNifty + VIX — LTP + day% only ───────────────────────────────────
    for label in ["NIFTY BANK", "INDIA VIX"]:
        qkey = QUOTE_KEYS[label]
        q = kite.quote([qkey])[qkey]
        l = float(q["last_price"])
        pc = float(q["ohlc"]["close"])
        dpct = round((l - pc) / pc * 100, 2)
        insert_market_snapshot(db, {
            "symbol": label,
            "ltp": l,
            "open_price": float(q["ohlc"]["open"]),
            "high_price": float(q["ohlc"]["high"]),
            "low_price": float(q["ohlc"]["low"]),
            "close_price": pc,
            "day_change_pct": dpct,
            "captured_at": now,
            "created_at": now,
            "updated_at": now,
        })

    # ── Watchlist live price refresh ─────────────────────────────────────────
    movement_alerts: list[dict] = []
    proximity_alert_items: list[dict] = []
    proximity_buffer_pct = float(
        MarketConfigRepo.get(db, user_id, "support_zone_buffer", 0.3) or 0.3
    )
    for inst in get_active_watchlist(db):
        wsymbol = inst["symbol"]
        w_support = inst.get("support_level")
        w_resist = inst.get("resistance_level")

        try:
            if ensure_catalog_instrument(kite, db, inst) is None:
                continue
            wexchange = inst.get("exchange") or "NSE"
            wqkey = f"{wexchange}:{wsymbol}"
            wq = kite.quote([wqkey])
            wqd = wq.get(wqkey, {})
            if not wqd:
                continue

            w_ltp = float(wqd["last_price"])
            w_pc = float(wqd["ohlc"]["close"])
            w_dpct = round((w_ltp - w_pc) / w_pc * 100, 2)

            hydrate_missing_analysis_snapshots(
                kite, db, wsymbol, int(wqd["instrument_token"]), now
            )

            wrsi = wvol_ratio = wadx = wmacd = wmacd_signal = wvwap = None
            daily_emas = {}
            try:
                wc = kite.historical_data(
                    wqd["instrument_token"],
                    now - timedelta(days=2), now, "5minute"
                )
                wdf = pd.DataFrame(wc)
                if not wdf.empty and len(wdf) >= 15:
                    ind = compute_indicators(wdf)
                    wrsi = ind["rsi_14"]
                    wvol_ratio = round(ind["volume"] / ind["avg_volume_20d"], 2) if ind["avg_volume_20d"] else None
                    wadx = ind["adx_14"]
                    wmacd = ind["macd_value"]
                    wmacd_signal = ind["macd_signal"]
                    wvwap = ind["vwap"]
                    daily_emas = get_daily_emas(kite, int(wqd["instrument_token"]), now)
            except Exception as e:
                log.debug(f"  Indicator fetch skipped for {wsymbol}: {e}")

            if not daily_emas:
                try:
                    daily_emas = get_daily_emas(kite, int(wqd["instrument_token"]), now)
                except Exception as e:
                    log.warning("Daily EMA fetch skipped for %s: %s", wsymbol, e)

            pct_sup = round((w_ltp - float(w_support)) / float(w_support) * 100, 2) if w_support else None
            pct_res = round((float(w_resist) - w_ltp) / float(w_resist) * 100, 2) if w_resist else None

            update_watchlist_prices(
                db, wsymbol, w_ltp, w_dpct, wrsi, wvol_ratio,
                wadx, wmacd, wmacd_signal, wvwap, daily_emas,
            )
            _known_watchlist_ids.add(str(inst["id"]))

            movement = track_price_movement(
                _movement_tracking_points,
                wqkey,
                w_ltp,
                MOVEMENT_ALERT_PCT,
            )
            if movement:
                movement_alerts.append(movement)

            conditions = []
            for level in active_support_levels(db, user_id, inst.get("instrument_id")):
                condition = proximity_condition(
                    key=f"level:{level['id']}",
                    label=f"{str(level['level_type']).replace('_', ' ').title()} ({level.get('timeframe') or 'all'})",
                    ltp=w_ltp,
                    reference=float(level["price_level"]),
                    buffer_pct=proximity_buffer_pct,
                    zone_lower=float(level["zone_lower"]) if level["zone_lower"] is not None else None,
                    zone_upper=float(level["zone_upper"]) if level["zone_upper"] is not None else None,
                )
                if condition:
                    conditions.append(condition)
            for period in (65, 100, 200):
                ema = daily_emas.get(period)
                if ema:
                    condition = proximity_condition(
                        key=f"ema:{period}", label=f"Daily EMA {period}", ltp=w_ltp,
                        reference=float(ema), buffer_pct=proximity_buffer_pct,
                    )
                    if condition:
                        conditions.append(condition)
            proximity_alert_items.extend(
                due_proximity_alerts(db, user_id, wsymbol, conditions, now)
            )

        except Exception as e:
            log.warning(f"Watchlist update failed for {wsymbol}: {e}")

    alerter = Alerter.from_db(db, user_id) if movement_alerts or proximity_alert_items else None

    if proximity_alert_items and alerter.proximity_alerts(proximity_alert_items, now):
        mark_proximity_alerts_sent(db, proximity_alert_items, now)
        log.info("Sent proximity alert for %d condition(s)", len(proximity_alert_items))

    if movement_alerts:
        alerter.price_movements(movement_alerts, now)
        log.info("Sent price-movement alert for %d instrument(s)", len(movement_alerts))

def refresh_shared_nifty_minutes():
    """One minute writer shared with strategy cache misses and market_breath."""
    now=datetime.now(IST)
    if not (now.weekday()<5 and (9,16)<=(now.hour,now.minute)<=(15,31)):return
    try:
        from trading.ema_feed import Calendar
        if not Calendar(get_db)(now.date()):return
        from market.shared_nifty_candles import sync_current_session
        kite,_user_id=fetch_user_token(log, exit_on_missing=False)
        result=sync_current_session(kite,now,factory=get_db)
        if not result['complete']:log.warning('Shared NIFTY candle update incomplete; persistent cooldown applies')
    except SessionUnavailable:
        runtime_monitor.degraded("NIFTY minutes waiting for Kite login")
    except Exception as exc:
        log.warning('Shared NIFTY candle update failed (%s)',type(exc).__name__)


def refresh_nifty_option_minutes():
    """Pin today's NFO contracts once and retain their completed minute bars."""
    now = datetime.now(IST)
    if not market_session_active(now):
        return
    try:
        from market.option_snapshots import run
        kite, _user_id = fetch_user_token(log, exit_on_missing=False)
        master_key = ("NFO", now.date())
        if master_key not in _instrument_master_cache:
            _instrument_master_cache[master_key] = kite.instruments("NFO")
        with get_db() as db:
            run(kite, db, now, _instrument_master_cache[master_key])
    except SessionUnavailable:
        runtime_monitor.degraded("NIFTY options waiting for Kite login")
    except Exception:
        log.exception("NIFTY option snapshot/minute capture failed")


# ── Scheduler entry point ─────────────────────────────────────────────────────
if __name__ == "__main__":
    log.info("Starting kite_market_fetcher (every 15 minutes during market hours)")
    runtime_monitor.start("Starting scheduler")
    scheduler = BlockingScheduler(timezone=IST)
    scheduler.add_job(
        fetch_and_write,
        "cron",
        day_of_week="mon-fri",
        hour="9-15",
        minute="*/15",
        id="market_fetch_15_minutes",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        send_daily_volume_alerts,
        "cron",
        day_of_week="mon-fri",
        hour="10,12,15",
        minute="0",
        id="time_adjusted_daily_rvol_alerts",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        lambda: send_daily_volume_alerts(market_close=True),
        "cron",
        day_of_week="mon-fri",
        hour="15",
        minute="31",
        id="closing_daily_rvol_alert",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        discover_new_watchlist_instruments,
        "interval",
        seconds=15,
        id="watchlist_discovery",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=30,
        next_run_time=datetime.now(IST),
    )
    scheduler.add_job(
        process_instrument_catalog_requests,
        "interval",
        seconds=5,
        id="instrument_catalog_requests",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=15,
        next_run_time=datetime.now(IST),
    )
    scheduler.add_job(
        process_market_quote_requests,
        "interval",
        seconds=5,
        id="market_quote_requests",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=15,
        next_run_time=datetime.now(IST),
    )
    scheduler.add_job(
        hydrate_analysis_universe,
        "interval",
        minutes=30,
        id="analysis_snapshot_hydration",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        refresh_final_session_watchlist_quotes,
        "cron",
        day_of_week="mon-fri",
        hour="15",
        minute="0-35",
        second="*/30",
        id="final_session_watchlist_quotes",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=20,
    )
    scheduler.add_job(
        refresh_shared_nifty_minutes, 'cron', day_of_week='mon-fri', hour='9-15',
        minute='*', second=8, id='shared_nifty_minute_candles',
        max_instances=1, coalesce=True, misfire_grace_time=20,
    )
    scheduler.add_job(
        refresh_nifty_option_minutes, 'cron', day_of_week='mon-fri', hour='9-15',
        minute='*', second=12, id='nifty_option_minute_candles',
        max_instances=1, coalesce=True, misfire_grace_time=30,
    )
    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        runtime_monitor.stop("Scheduler stopped")
