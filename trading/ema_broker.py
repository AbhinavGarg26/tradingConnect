"""Explicit Kite adapter and durable quote-based PAPER adapter for EMA strategies."""
from datetime import datetime
from decimal import Decimal,ROUND_DOWN,ROUND_UP
import time
from zoneinfo import ZoneInfo
from sqlalchemy import select
from trading.strategy_order_intents import StrategyOrderIntent
from trading.strategy_records import StrategyTrade
from strategies.nifty_daily_ema_monthly import Settings,quote_fill
from trading.ema_execution import ReconciliationRequired, EntryBlocked, InsufficientCash
from trading.funds_fallback import placement_refusal

IST=ZoneInfo('Asia/Kolkata')


def confirmed_quick_exit(position, net, orders):
    """Require an isolated, same-session NRML round trip and an explicit flat lot."""
    def matches(row):
        return row.get('exchange') == 'NFO' and row.get('tradingsymbol') == position['symbol']

    rows = [row for row in net if matches(row)]
    pair = [row for row in orders if matches(row)]
    qty = position['quantity']
    if (len(rows) != 1 or rows[0].get('product') != 'NRML' or rows[0].get('quantity') != 0
            or rows[0].get('day_buy_quantity') != qty or rows[0].get('day_sell_quantity') != qty
            or len(pair) != 2 or qty <= 0):
        return None
    if any(o.get('status') != 'COMPLETE' or o.get('product') != 'NRML'
           or o.get('quantity') != qty or o.get('filled_quantity') != qty
           or not o.get('order_id') or not isinstance(o.get('exchange_timestamp'), datetime)
           for o in pair):
        return None
    buy, sell = sorted(pair, key=lambda o: o['exchange_timestamp'])
    if (buy.get('transaction_type') != 'BUY' or str(buy['order_id']) != position['entry_order_id']
            or sell.get('transaction_type') != 'SELL' or sell.get('tag') != '[quick_exit]'
            or sell['order_id'] == buy['order_id']):
        return None
    entered, exited = [stamp.astimezone(IST) if stamp.tzinfo else stamp.replace(tzinfo=IST)
                       for stamp in (buy['exchange_timestamp'], sell['exchange_timestamp'])]
    price = Decimal(str(sell.get('average_price') or 0))
    if (not price.is_finite() or price <= 0 or exited <= entered
            or entered.date() != position['trading_date'] or exited.date() != entered.date()):
        return None
    return dict(order_id=str(sell['order_id']), premium=price, time=exited)


class Quotes:
    def __init__(self,kite,store):self.kite,self.store=kite,store

    def quote(self,symbol):
        q=dict(self.kite.quote([symbol])[symbol])
        stamp=q.get('timestamp')
        if isinstance(stamp,datetime) and stamp.tzinfo is None:q['timestamp']=stamp.replace(tzinfo=IST)
        return q

    def spot(self,now):
        q=self.quote('NSE:NIFTY 50');stamp=q.get('timestamp')
        if stamp is None or not 0<=(now-stamp).total_seconds()<=60:raise ValueError('Stale or missing spot quote')
        value=Decimal(str(q.get('last_price') or 0))
        if not value.is_finite() or value<=0:raise ValueError('Invalid spot price')
        return value

    def premium(self,c,quantity,buying,now,settings):
        return quote_fill(self.quote('NFO:'+c['tradingsymbol']),buying=buying,quantity=quantity,now=now,settings=settings)


class KiteBroker(Quotes):
    """Only the CLI's explicit user-selected live mode constructs this adapter."""
    def _positions(self,c,net=None):
        if net is None:
            net=self.kite.positions()['net']
        return [p for p in net if p.get('exchange')=='NFO'
                and p.get('tradingsymbol')==c['tradingsymbol'] and int(p.get('quantity') or 0)!=0]

    def _pending(self,c):
        return [o for o in self.kite.orders() if o.get('exchange')=='NFO' and o.get('tradingsymbol')==c['tradingsymbol']
                and o.get('status') not in {'COMPLETE','REJECTED','CANCELLED'}]

    def check_entry(self,c,quantity,now,settings):
        price=self.premium(c,quantity,True,now,settings)
        if self.store.protected is True:
            from trading.ema_protection import limits_for
            from trading.entry_protection import protective_prices, RiskBlocked
            try:
                protective_prices(c, price, quantity, limits_for(self.store, now))
            except RiskBlocked as exc:
                raise EntryBlocked(str(exc)) from exc
        if self._positions(c) or self._pending(c):raise ReconciliationRequired('Selected contract is already occupied or has pending orders')
        margin=self.kite.margins('equity')
        available=margin['available']
        balances = [Decimal(str(v)) for v in (margin['net'], available['cash'], available['live_balance'])]
        if not all(v.is_finite() for v in balances):
            raise ReconciliationRequired('Invalid broker balance')
        cash = min(balances)
        required=price*quantity+Decimal('200')
        if cash<required:
            from trading.order_failure_alerts import notify_insufficient_cash
            notify_insufficient_cash(self.store.user_id, self.store.key, c, quantity,
                                     price, cash, required, now)
            raise InsufficientCash(f'Insufficient available cash: available={cash}, required={required} '
                               '(option premium plus 200 charge buffer)', c, quantity, price)

    def check_exit(self,c,quantity,now,settings):
        positions=self._positions(c)
        if (len(positions)!=1 or positions[0].get('product')!='NRML'
            or int(positions[0].get('quantity') or 0)!=quantity or self._pending(c)):
            raise ReconciliationRequired('Owned NRML lot differs from broker or another order is pending')
        if self.store.protected is not True:
            self.premium(c,quantity,False,now,settings)

    def verify_owned(self,position):
        if not position:return
        net=self.kite.positions()['net']
        positions=self._positions({'tradingsymbol':position['symbol']},net)
        if not positions:
            orders = [o for o in self.kite.orders() if not (
                position.get('protection_order_id') and str(o.get('order_id')) == position['protection_order_id']
                and o.get('status') in {'CANCELLED','REJECTED'} and o.get('filled_quantity') == 0)]
            exit_fill = confirmed_quick_exit(position, net, orders)
            if exit_fill:
                return exit_fill
        if len(positions)!=1 or positions[0].get('product')!='NRML' or int(positions[0]['quantity'])!=position['quantity']:
            raise ReconciliationRequired('Broker-owned lot disappeared or changed; do not submit replacement orders')

    def submit(self,c,side,quantity,tag,now):
        from market.kite_orders import place_protected_market_order
        if side=='BUY':
            tick=Decimal(c.get('tick_size','0.05'))
            if not tick.is_finite() or tick<=0:raise ValueError('Invalid option tick size')
            cap=(Decimal('30000')/quantity/tick).to_integral_value(rounding=ROUND_DOWN)*tick
            ask=self.premium(c,quantity,True,now,Settings(Decimal('30000')))
            # Use the executable ask, rather than the distant premium ceiling.
            # A limit parked at the cap can fall outside Zerodha's dynamic LPP
            # range even though the verified ask is valid.  Rounding upward is
            # necessary because a buy limit below the ask is not executable.
            limit=(ask/tick).to_integral_value(rounding=ROUND_UP)*tick
            if limit>cap:raise EntryBlocked('One-lot premium exceeds explicit cap; skip without changing strike or size')
            # A buy LIMIT at the current ask bounds total paid premium.
            try:
                return str(self.kite.place_order(variety='regular',exchange='NFO',tradingsymbol=c['tradingsymbol'],
                    transaction_type='BUY',quantity=quantity,product='NRML',order_type='LIMIT',
                    price=float(limit),validity='DAY',tag=tag))
            except Exception as exc:
                refusal = placement_refusal(self.kite, c, quantity, tag, now, exc, product='NRML')
                if refusal:
                    raise refusal from exc
                raise
        return str(place_protected_market_order(self.kite,variety='regular',exchange='NFO',
            tradingsymbol=c['tradingsymbol'],transaction_type=side,quantity=quantity,product='NRML',
            order_type='MARKET',validity='DAY',tag=tag))

    def orders(self):return self.kite.orders()

    def order(self,order_id):
        last=None
        for _ in range(20):
            matches=[o for o in self.kite.orders() if str(o.get('order_id'))==str(order_id)]
            if matches:last=matches[-1]
            if last and last.get('status') in {'COMPLETE','REJECTED','CANCELLED'}:return last
            time.sleep(.5)
        return last


class PaperBroker(Quotes):
    """Reads quotes, but NEVER calls a broker order endpoint. Receipts survive restarts."""
    def check_entry(self,c,quantity,now,settings):
        price=self.premium(c,quantity,True,now,settings)
        with self.store.factory() as db:
            occupied=db.scalar(select(StrategyTrade.id).where(StrategyTrade.user_id==self.store.user_id,
                StrategyTrade.mode=='paper',StrategyTrade.option_symbol==c['tradingsymbol'],
                StrategyTrade.status.notin_(['closed','rejected','invalidated'])).limit(1))
            if occupied:raise ReconciliationRequired('Paper contract is already owned by a strategy')

        self._validated=(c.copy(),"BUY",quantity,now,price)

    def check_exit(self,c,quantity,now,settings):
        position=self.store.position()
        if not position or position['symbol']!=c['tradingsymbol'] or position['quantity']!=quantity:
            raise ReconciliationRequired('Paper exit does not match its owned lot')
        price=self.premium(c,quantity,False,now,settings)
        self._validated=(c.copy(),"SELL",quantity,now,price)

    def verify_owned(self,position):pass

    def consume_quote(self, c, side, quantity, now):
        receipt = getattr(self, '_validated', None)
        self._validated = None
        if not receipt or receipt[:4] != (c, side, quantity, now):
            raise ReconciliationRequired('Missing matching paper execution quote')
        return receipt[4]

    def submit(self, *args, **kwargs):
        raise ReconciliationRequired("Paper fills must be committed with their claim")

    def orders(self):
        with self.store.factory() as db:
            rows=db.scalars(select(StrategyOrderIntent).where(StrategyOrderIntent.user_id==self.store.user_id,
                StrategyOrderIntent.strategy_key==self.store.key,StrategyOrderIntent.mode=='paper',
                StrategyOrderIntent.broker_order_id.is_not(None)))
            return [dict(order_id=r.broker_order_id,tag=r.client_tag,tradingsymbol=r.contract['tradingsymbol'],
                exchange='NFO',product='NRML',quantity=r.quantity,filled_quantity=r.filled_quantity,
                transaction_type='BUY' if r.action in {'entry','roll_entry'} else 'SELL',
                average_price=r.average_price,status='COMPLETE' if r.filled_quantity==r.quantity else 'OPEN') for r in rows]

    def order(self,order_id):
        return next((o for o in self.orders() if o['order_id']==order_id),None)
