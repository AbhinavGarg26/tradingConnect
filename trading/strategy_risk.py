"""Shared, fail-closed risk settings for live strategy-owned option positions.

This module is strategy-agnostic. A runner must call ``check_new_entry`` before
each order and the independent guardian must keep its heartbeat current.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Numeric, String, Text, func, select
from sqlalchemy.orm import Mapped, mapped_column

from trading.database import Base, get_db
from trading.strategy_records import StrategyTrade


class RiskBlocked(RuntimeError):
    """New entries must stop without placing an order."""


# The premium loss threshold and the distance from trigger to broker limit
# are independent. Changing the latter must never loosen the former.
PREMIUM_LOSS_FRACTION = Decimal("0.18")
LOSS_PER_LOT = Decimal("3000")
MAX_TRADE_LOSS = Decimal("7000")
EMA_KEYS = frozenset({"nifty_daily_ema_monthly", "nifty_bullish_15m_9_21", "nifty_bearish_15m_9_21"})
STOP_EXITS = frozenset({"broker_stop", "hard_risk_per_trade", "hard_daily_loss",
                        "stop_limit_not_filled"})


def confirmed_stop_time(trade) -> datetime:
    """Only a settled protective exit permits the next setup. DB times are UTC."""
    if (trade.status != "closed" or trade.exit_reason not in STOP_EXITS
            or not trade.exit_order_id or trade.exit_confirmed_at is None
            or trade.gross_option_pnl is None):
        raise RiskBlocked("Missing confirmed protective exit; reconcile before re-entry")
    stamp = trade.exit_confirmed_at
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def option_risk(premium: Decimal, quantity: int, lots: int, configured: Decimal) -> Decimal:
    """Maximum planned loss on the whole long-option position, in rupees."""
    if (not premium.is_finite() or premium <= 0 or not configured.is_finite()
            or configured <= 0 or not isinstance(lots, int) or lots < 1
            or not isinstance(quantity, int) or quantity <= 0 or quantity % lots):
        raise RiskBlocked("Invalid premium, risk or lot count")
    return min(premium * quantity * PREMIUM_LOSS_FRACTION,
               LOSS_PER_LOT * lots, MAX_TRADE_LOSS, configured)


def remaining_limits(limits: Limits, realized: Decimal) -> Limits:
    remaining = limits.max_daily_loss + min(realized, Decimal(0))
    if remaining <= 0:
        raise RiskBlocked("Daily strategy loss limit reached")
    return replace(limits, risk_per_trade=min(limits.risk_per_trade, remaining))


class StrategyRiskSetting(Base):
    __tablename__ = "strategy_risk_settings"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    strategy_key: Mapped[str] = mapped_column(String, nullable=False)
    amount_allocated: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    risk_per_trade: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    max_daily_loss: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    stop_limit_buffer_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    stop_mode: Mapped[str] = mapped_column(String, nullable=False)
    adverse_action: Mapped[str] = mapped_column(String, nullable=False)
    live_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False)


class StrategyGuardianStatus(Base):
    __tablename__ = "strategy_guardian_statuses"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    strategy_key: Mapped[str] = mapped_column(String, nullable=False)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String, nullable=False)
    message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


@dataclass(frozen=True)
class Limits:
    amount_allocated: Decimal
    risk_per_trade: Decimal
    max_daily_loss: Decimal
    stop_limit_buffer_pct: Decimal
    stop_mode: str
    adverse_action: str


def load_limits(user_id: int, strategy_key: str) -> Limits:
    with get_db() as db:
        setting = db.scalar(select(StrategyRiskSetting).where(
            StrategyRiskSetting.user_id == user_id,
            StrategyRiskSetting.strategy_key == strategy_key,
        ))
        if setting is None or not setting.live_enabled:
            raise RiskBlocked("Live entries disabled until strategy risk settings are saved and enabled")
        if not (setting.amount_allocated > 0 and setting.risk_per_trade > 0
                and setting.max_daily_loss > 0 and setting.risk_per_trade <= setting.amount_allocated
                and setting.max_daily_loss <= setting.amount_allocated
                and Decimal(0) < setting.stop_limit_buffer_pct <= Decimal(20)):
            raise RiskBlocked("Strategy risk settings are incomplete or invalid")
        if setting.stop_mode != "broker_stop_limit" or setting.adverse_action != "emergency_exit":
            raise RiskBlocked("Live trading requires broker stop-limit plus emergency guardian exit")
        return Limits(setting.amount_allocated, setting.risk_per_trade,
                      setting.max_daily_loss, setting.stop_limit_buffer_pct,
                      setting.stop_mode, setting.adverse_action)


def realized_today(user_id: int, strategy_key: str, today: date) -> Decimal:
    with get_db() as db:
        return Decimal(db.scalar(select(func.coalesce(func.sum(StrategyTrade.gross_option_pnl), 0)).where(
            StrategyTrade.user_id == user_id,
            StrategyTrade.strategy_key == strategy_key,
            StrategyTrade.mode == "live",
            StrategyTrade.trading_date == today,
            StrategyTrade.status == "closed",
        )) or 0)


def guardian_fresh(user_id: int, strategy_key: str, *, max_age_seconds=20) -> bool:
    with get_db() as db:
        status = db.scalar(select(StrategyGuardianStatus).where(
            StrategyGuardianStatus.user_id == user_id,
            StrategyGuardianStatus.strategy_key == strategy_key,
        ))
        if status is None or status.status != "healthy" or status.heartbeat_at is None:
            return False
        heartbeat = status.heartbeat_at
        # Rails timestamp-without-time-zone values represent UTC.
        if heartbeat.tzinfo is None:
            heartbeat = heartbeat.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - heartbeat).total_seconds()
        return 0 <= age <= max_age_seconds


def check_new_entry(user_id: int, strategy_key: str, today: date,
                    estimated_premium: Decimal, quantity: int) -> Limits:
    limits = load_limits(user_id, strategy_key)
    if not guardian_fresh(user_id, strategy_key):
        raise RiskBlocked("Independent strategy guardian is not healthy; new entry blocked")
    if estimated_premium <= 0 or quantity <= 0:
        raise RiskBlocked("Option quote or quantity is invalid")
    # The 10% quote cushion is a pre-trade gate, not a guaranteed fill cap.
    with get_db() as db:
        unresolved = db.scalar(select(func.count()).select_from(StrategyTrade).where(
            StrategyTrade.user_id == user_id,
            StrategyTrade.strategy_key == strategy_key,
            StrategyTrade.mode == "live",
            StrategyTrade.status.in_(["entry_pending", "open", "exit_pending", "reconcile"]),
        ))
        if unresolved:
            raise RiskBlocked("Unresolved strategy order or position; new entry blocked")
    if estimated_premium * quantity * Decimal("1.10") > limits.amount_allocated:
        raise RiskBlocked("Estimated premium exceeds allocated capital")
    return remaining_limits(limits, realized_today(user_id, strategy_key, today))


def stop_limit_prices(entry_premium: Decimal, risk_rupees: Decimal, quantity: int,
                      tick_size: Decimal, buffer_pct=Decimal(3)) -> tuple[Decimal, Decimal]:
    """Sell SL trigger at rupee-loss boundary; limit below by configured %."""
    buffer_pct = Decimal(str(buffer_pct))
    if (entry_premium <= 0 or risk_rupees <= 0 or quantity <= 0 or tick_size <= 0
            or not Decimal(0) < buffer_pct <= Decimal(20)):
        raise RiskBlocked("Invalid option stop inputs")
    trigger = ((entry_premium - risk_rupees / quantity) / tick_size).to_integral_value(
        rounding=ROUND_CEILING) * tick_size
    # A SELL SL limit cannot be farther below its trigger than the configured
    # market-protection buffer.  Rounding down widens that gap by up to one
    # tick (notably at the exchange's 20% maximum), which Zerodha rejects.
    # Round upward so the actual protection gap never exceeds the cap.
    limit = ((trigger * (Decimal(1) - buffer_pct / Decimal(100))) / tick_size).to_integral_value(
        rounding=ROUND_CEILING) * tick_size
    if trigger <= tick_size or limit <= 0 or limit >= trigger:
        raise RiskBlocked("Risk limit is too large for a valid protective option stop")
    return trigger, limit
