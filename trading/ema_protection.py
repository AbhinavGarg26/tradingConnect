"""Broker-held NRML DAY stops. The EMA process lock is the sole exit owner."""
from datetime import datetime, timedelta, timezone
import logging
from decimal import Decimal, ROUND_CEILING
import time
from zoneinfo import ZoneInfo

from kiteconnect.exceptions import InputException, OrderException
from sqlalchemy import func, select

from trading.ema_execution import ReconciliationRequired, ManualExitConfirmed, FINAL
from trading.entry_protection import protective_prices
from trading.strategy_records import StrategyEvent, StrategyTrade
from trading.strategy_risk import (Limits, MAX_TRADE_LOSS, RiskBlocked,
                                   StrategyRiskSetting, remaining_limits)

IST = ZoneInfo("Asia/Kolkata")
log = logging.getLogger(__name__)


def limits_for(store, now):
    """EMA has no mandatory settings row. Count losses on the IST exit date."""
    start = now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    with store.factory() as db:
        row = db.scalar(select(StrategyRiskSetting).where(
            StrategyRiskSetting.user_id == store.user_id, StrategyRiskSetting.strategy_key == store.key))
        realized = db.scalar(select(func.sum(StrategyTrade.gross_option_pnl)).where(
            StrategyTrade.user_id == store.user_id, StrategyTrade.strategy_key == store.key,
            StrategyTrade.mode == "live", StrategyTrade.status == "closed",
            StrategyTrade.exit_confirmed_at >= start, StrategyTrade.exit_confirmed_at < start + timedelta(days=1)))
        risk = min(MAX_TRADE_LOSS, row.risk_per_trade) if row else MAX_TRADE_LOSS
        daily = min(MAX_TRADE_LOSS, row.max_daily_loss) if row else MAX_TRADE_LOSS
        buffer = row.stop_limit_buffer_pct if row else Decimal(18)
    return remaining_limits(Limits(Decimal(30000), risk, daily, buffer,
                                   "broker_stop_limit", "emergency_exit"), realized or Decimal(0))


def _tag(position, now):
    tag = f"ES{position['id']}D{now.astimezone(IST):%Y%m%d}"
    if len(tag) > 20:
        raise ReconciliationRequired("EMA stop tag exceeds broker limit")
    return tag


class EmaProtection:
    def __init__(self, store, broker, instruments):
        self.store, self.broker = store, broker
        self.contracts = {i['tradingsymbol']: i for i in instruments if i.get('tradingsymbol')}

    def _record(self, position, tag, trigger, limit, now, order_id=None, *, refused=False):
        """Reserve before submission. A lost acknowledgement must never create a second stop."""
        with self.store.factory() as db:
            trade = db.get(StrategyTrade, position['id'], with_for_update=True)
            if (not trade or trade.status != 'open' or trade.mode != 'live'
                    or trade.strategy_key != self.store.key or trade.user_id != self.store.user_id
                    or trade.entry_order_id != position['entry_order_id'] or trade.exit_order_id):
                raise ReconciliationRequired("EMA stop ownership changed")
            if refused:
                action = 'EMA_STOP_REFUSED'
            elif order_id is None:
                action = 'EMA_STOP_RESERVED'
                previous = db.scalar(select(StrategyEvent.id).where(
                    StrategyEvent.strategy_trade_id == trade.id, StrategyEvent.action == "EMA_STOP_RESERVED",
                    StrategyEvent.reason == tag))
                if previous:
                    raise ReconciliationRequired("EMA stop missing after submission attempt; verify broker orders")
            else:
                action = 'PROTECTION_SUBMITTED'
                trade.protection_order_id = order_id
                trade.initial_stop = trade.initial_stop or trigger
                trade.current_stop = trade.protection_trigger = trigger
                trade.protection_limit = limit
                trade.updated_at = now
            db.add(StrategyEvent(strategy_run_id=self.store.run_id, strategy_trade_id=trade.id,
                occurred_at=now, action=action,
                reason=tag, stop=trigger, details=dict(trigger=str(trigger), limit=str(limit), order_id=order_id)))

    def _session_record(self, position, tag):
        with self.store.factory() as db:
            row = db.scalar(select(StrategyEvent).where(
                StrategyEvent.strategy_trade_id == position['id'], StrategyEvent.reason == tag,
                StrategyEvent.action.in_(('EMA_STOP_RESERVED','PROTECTION_SUBMITTED','EMA_STOP_REFUSED'))
            ).order_by(StrategyEvent.id.desc()).limit(1))
            return (row.action, row.details) if row else (None, {})

    def _validate(self, order, position, tag):
        if (order.get('tag') != tag or not order.get('order_id')
                or order.get('tradingsymbol') != position['symbol'] or order.get('exchange') != 'NFO'
                or order.get('product') != 'NRML' or order.get('transaction_type') != 'SELL'
                or order.get('order_type') != 'SL' or order.get('quantity') != position['quantity']
                or order.get('filled_quantity') != (position['quantity'] if order['status'] == 'COMPLETE' else 0)):
            raise ReconciliationRequired("Partial or mismatched EMA protective order")

    def _settle(self, order, position, now):
        symbol = position['symbol']
        net = [p for p in self.broker.kite.positions()['net']
               if p.get('exchange') == 'NFO' and p.get('tradingsymbol') == symbol]
        stamp = order.get('exchange_update_timestamp') or order.get('exchange_timestamp')
        price = Decimal(str(order.get('average_price') or 0))
        if (len(net) != 1 or net[0].get('product') != 'NRML' or net[0].get('quantity') != 0
                or not isinstance(stamp, datetime) or not price.is_finite() or price <= 0):
            raise ReconciliationRequired("EMA stop fill or flat position unconfirmed")
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=IST)
        if stamp.astimezone(IST).date() != now.astimezone(IST).date():
            raise ReconciliationRequired("Unexpected EMA stop fill session")
        fill = dict(order_id=str(order['order_id']), time=stamp, premium=price)
        self.store.record_external_exit(position, fill, max(now, datetime.now(IST)), broker_stop=True)

    def _read(self, order_id, tag, position, *, cancelling=False):
        for _ in range(10):
            history = self.broker.kite.order_history(order_id)
            if history:
                order = history[-1]
                self._validate(order, position, tag)
                if str(order['order_id']) != order_id:
                    raise ReconciliationRequired("EMA protective order ID changed")
                if order['status'] in FINAL or (not cancelling and order['status'] in {'TRIGGER PENDING','OPEN'}):
                    return order
            time.sleep(.2)
        raise ReconciliationRequired("EMA protective order status uncertain; do not submit another sell")

    def _prices(self, position, now):
        instrument = self.contracts.get(position['symbol'])
        if not instrument or instrument.get('lot_size') != position['quantity'] or position['lot_count'] != 1:
            raise ReconciliationRequired("EMA monthly lot missing or changed")
        limits = limits_for(self.store, now)
        trigger, limit = protective_prices(instrument, Decimal(position['entry_premium']),
                                           position['quantity'], limits)
        if position['trigger'] and position['trigger'] > trigger:
            # A new session must not loosen yesterday's tighter risk floor.
            tick = Decimal(str(instrument['tick_size']))
            trigger = (position['trigger']/tick).to_integral_value(rounding=ROUND_CEILING)*tick
            limit = (trigger*(1-limits.stop_limit_buffer_pct/100)/tick).to_integral_value(rounding=ROUND_CEILING)*tick
        return trigger, limit

    def _breached(self, position, trigger, now):
        try:
            quote = self.broker.quote('NFO:' + position['symbol'])
        except Exception:
            # A failed optional bid read must not prevent the native stop.
            log.warning("EMA bid unavailable for %s, relying on broker protection", position['symbol'])
            return False
        stamp = quote.get('timestamp')
        bids = (quote.get('depth') or {}).get('buy') or []
        if not isinstance(stamp, datetime) or not -5 <= (now-stamp).total_seconds() <= 20:
            return False
        bid = Decimal(str(bids[0]['price'])) if bids else Decimal(0)
        return 0 < bid <= trigger

    def sync(self, position, now, *, exiting=False):
        """Return a software exit reason, or None when protected, flat or safely disarmed."""
        tag = _tag(position, now)
        orders = self.broker.orders()
        matches = [o for o in orders if o.get('tag') == tag]
        if len(matches) > 1:
            raise ReconciliationRequired("Multiple EMA stops with same trade/session tag")
        order = matches[0] if matches else None
        action, receipt = self._session_record(position, tag)
        if order:
            self._validate(order, position, tag)
            if action not in {'EMA_STOP_RESERVED', 'PROTECTION_SUBMITTED'}:
                raise ReconciliationRequired("Unreserved EMA stop tag")
            if receipt.get('order_id') and str(order['order_id']) != receipt['order_id']:
                raise ReconciliationRequired("Recorded EMA stop ID differs from broker")
        elif action in {'EMA_STOP_RESERVED', 'PROTECTION_SUBMITTED'}:
            raise ReconciliationRequired("Missing EMA stop in broker orders; no duplicate sell")
        foreign = [o for o in orders if o.get('exchange') == 'NFO'
                   and o.get('tradingsymbol') == position['symbol'] and o.get('tag') != tag
                   and o.get('status') not in FINAL]
        if foreign:
            raise ReconciliationRequired("Unrelated order on owned EMA option")
        if order:
            order_id = str(order['order_id'])
            if order_id != position['protection_order_id']:
                # Lost acknowledgement or a restart between exchange and journal writes.
                trigger, limit = Decimal(receipt['trigger']), Decimal(receipt['limit'])
                self._record(position, tag, trigger, limit, now, order_id)
                position['protection_order_id'] = order_id
            if order['status'] == 'COMPLETE':
                self._settle(order, position, now)
                return
        manual = self.broker.verify_owned(position)
        if manual:
            self.store.record_external_exit(position, manual, now)
            raise ManualExitConfirmed("Broker confirmed manual exit, ending EMA run")
        if exiting:
            if order and order['status'] not in FINAL:
                self.broker.kite.cancel_order(variety="regular", order_id=order_id)
                outcome = self._read(order_id, tag, position, cancelling=True)
                if outcome['status'] == 'COMPLETE':
                    self._settle(outcome, position, now)
            return
        if action == 'EMA_STOP_REFUSED':
            return 'protection_unavailable'
        try:
            trigger, limit = self._prices(position, now)
        except RiskBlocked:
            return 'protection_unavailable'
        if not order:
            if self._breached(position, trigger, now):
                return 'premium_stop'
            self._record(position, tag, trigger, limit, now)
            try:
                oid = self.broker.kite.place_order(variety='regular', exchange='NFO',
                    tradingsymbol=position['symbol'], product='NRML', transaction_type='SELL',
                    order_type='SL', quantity=position['quantity'], trigger_price=float(trigger),
                    price=float(limit), validity='DAY', tag=tag)
            except (InputException, OrderException):
                self._record(position, tag, trigger, limit, now, refused=True)
                return 'protection_unavailable'
            if not oid:
                raise ReconciliationRequired("No EMA stop acknowledgement")
            order_id = str(oid)
            self._record(position, tag, trigger, limit, now, order_id)
            position['protection_order_id'] = order_id
            order = self._read(order_id, tag, position)
            if order['status'] == 'COMPLETE':
                self._settle(order, position, now)
                return
        if order['status'] in {'CANCELLED', 'REJECTED'}:
            return 'protection_unavailable'
        if order['status'] == 'OPEN':
            return 'premium_stop'
        if order['status'] != 'TRIGGER PENDING':
            raise ReconciliationRequired("Unconfirmed EMA stop")
        if Decimal(str(order['trigger_price'])) < trigger:
            return 'protection_unavailable'
        if self._breached(position, trigger, now):
            return 'premium_stop'
