"""Actual EMA executor and SQL journal with an isolated in-memory broker."""
import os
from datetime import datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

os.environ.setdefault('DB_ENCRYPTION_KEY','unit-test-key-not-used-for-db')
from ema_strategy_runner import finish_daily_run
from tests.test_protected_reentry import journal_db
from tests.test_ema_execution import catalog, signal
from trading.ema_execution import Store, Executor, ReconciliationRequired
from trading.ema_broker import KiteBroker
from trading.ema_worker import Worker
from trading.strategy_records import StrategyTrade
from trading.strategy_order_intents import StrategyExecutionState, StrategyOrderIntent
from trading.strategy_risk import EMA_KEYS, StrategyRiskSetting

NOW = datetime(2026,10,19,10,15,tzinfo=ZoneInfo("Asia/Kolkata"))
BULL = "nifty_bullish_15m_9_21"


class Exchange:
    def __init__(self):
        self.now = NOW
        self.book = []
        self.net = {}
        self.buy = 100
        self.bid = 99
        self.cancel_fills = self.timeout = self.reject = False
        self.counter = 0

    def margins(self, segment):
        return dict(net=60000, available=dict(cash=60000, live_balance=60000))

    def quote(self, keys):
        return {k:dict(timestamp=self.now, last_price=24000, depth=dict(
            buy=[dict(quantity=65, price=self.bid)], sell=[dict(quantity=65, price=self.buy+0.1)]))
            for k in keys}

    def orders(self):
        return self.book

    def order_history(self, oid):
        return [o for o in self.book if o['order_id']==oid]

    def positions(self):
        return dict(net=[dict(exchange='NFO', product='NRML', tradingsymbol=s, quantity=q)
                         for s,q in self.net.items()])

    def fill(self, order, price):
        symbol = order['tradingsymbol']
        qty = order['quantity']
        self.net[symbol] = self.net.get(symbol,0) + (qty if order['transaction_type']=='BUY' else -qty)
        assert self.net[symbol] in (0, 65)
        order.update(average_price=price, filled_quantity=qty, status='COMPLETE',
                     exchange_update_timestamp=self.now.replace(tzinfo=None))

    def place_order(self, **order):
        self.counter += 1
        order.update(order_id=str(self.counter), filled_quantity=0, average_price=0)
        self.book.append(order)
        if order['order_type']=='SL':
            order.update(status='REJECTED' if self.reject else 'TRIGGER PENDING')
            if self.timeout:
                raise TimeoutError("lost acknowledgement")
        else:
            self.fill(order, self.buy if order['transaction_type']=='BUY' else self.bid)
        return order['order_id']

    def cancel_order(self, variety, order_id):
        order = self.order_history(order_id)[0]
        if self.cancel_fills:
            self.fill(order, 81)
        else:
            order.update(status='CANCELLED')


@pytest.fixture
def live(journal_db):
    with journal_db() as db:
        for model in (StrategyExecutionState, StrategyOrderIntent, StrategyRiskSetting):
            model.__table__.create(db.get_bind())
    kite = Exchange()
    def worker(key=BULL, mode='live'):
        side = 'PE' if 'bearish' in key else 'CE'
        store = Store(journal_db, 1, key, 'v1', mode, dict(side=side))
        store.start(kite.now)
        broker = KiteBroker(kite, store)
        options = [dict(i,tick_size=.05) for i in catalog()]
        return Worker(Executor(store, broker, options, lambda day: day.weekday()<5), side)
    return kite, worker


@pytest.mark.parametrize('key', sorted(EMA_KEYS))
def test_actual_fill_and_restart_then_broker_exit(live, key):
    kite, worker = live
    w = worker(key)
    w.step(signal(NOW, enter=True), NOW)
    stop = kite.book[-1]
    assert (stop['order_type'],stop['trigger_price'],stop['price'],stop['product'],stop['validity']) == (
        'SL',82,67.25,'NRML','DAY')
    assert w.store.position()['trigger']==D(82)
    assert not finish_daily_run('daily_calls',w.store,NOW)
    w = worker(key)
    w.executor.monitor(NOW)
    assert len(kite.book)==2
    kite.now += timedelta(minutes=2)
    kite.fill(stop, 81)
    w.step(signal(kite.now, enter=True), kite.now)
    assert w.store.position() is None and len(kite.book)==2
    with w.store.factory() as db:
        trade = db.scalar(select(StrategyTrade))
        assert (trade.exit_reason,trade.gross_option_pnl)==('broker_stop', D(-1235))
    kite.now += timedelta(minutes=15)
    w.step(signal(kite.now, enter=True),kite.now)
    assert len(kite.book)==4 and w.store.position()['protection_order_id']=='4'


def test_rupee_ceiling_and_next_day_rearm(live):
    kite, worker = live
    kite.buy, kite.bid = 427.5, 426
    w = worker()
    w.step(signal(NOW, enter=True),NOW)
    assert kite.book[-1]['trigger_price']==381.35
    kite.now += timedelta(days=1)
    kite.book.clear()
    w = worker()
    w.executor.monitor(kite.now)
    assert len(kite.book)==1 and kite.book[0]['trigger_price']==381.35
    assert w.store.position()['protection_order_id']=='3'


@pytest.mark.parametrize('race',[False,True])
def test_stop_cancellation_and_signal_exit_race(live,race):
    kite, worker = live
    w = worker()
    w.step(signal(NOW, enter=True),NOW)
    kite.now += timedelta(minutes=15)
    kite.cancel_fills = race
    w.step(signal(kite.now, exit=True, valid=False),kite.now)
    assert not w.store.position() and not w.store.state()['pending_signal']
    assert len(kite.book)==(2 if race else 3)
    assert kite.book[1]['status']==('COMPLETE' if race else 'CANCELLED')
    assert not any(kite.net.values())


@pytest.mark.parametrize("gap", [False,True])
def test_bid_breach_between_candles_or_at_reopen(live,gap):
    kite, worker = live
    w = worker()
    w.step(signal(NOW, enter=True),NOW)
    if gap:
        kite.now += timedelta(days=1)
        kite.book.clear()
    kite.bid = 79
    w.executor.monitor(kite.now)
    assert not w.store.position()
    assert kite.book[-1]['order_type']=='MARKET' and kite.book[-1]['product']=='NRML'
    with w.store.factory() as db:
        row = db.scalar(select(StrategyTrade))
        assert (row.exit_reason,row.gross_option_pnl)==('premium_stop',D(-1365))


def test_lost_stop_ack_recovers_by_trade_and_date_without_duplicate(live):
    kite, worker = live
    w = worker()
    kite.timeout = True
    with pytest.raises(TimeoutError):
        w.step(signal(NOW, enter=True),NOW)
    w = worker()
    w.executor.monitor(NOW)
    assert w.store.position()['protection_order_id']=='2' and len(kite.book)==2
    kite.book.pop()
    with pytest.raises(ReconciliationRequired):
        w.executor.monitor(NOW)
    assert kite.counter==2


def test_confirmed_stop_rejection_exits_once(live):
    kite, worker = live
    kite.reject = True
    w = worker()
    w.step(signal(NOW, enter=True),NOW)
    assert w.store.position() is None and len(kite.book)==3
    assert not any(kite.net.values())


def test_partial_fill_blocks_duplicate_sell(live):
    kite, worker = live
    w = worker()
    w.step(signal(NOW, enter=True),NOW)
    kite.book[-1]['filled_quantity'] = 20
    with pytest.raises(ReconciliationRequired):
        w.step(signal(NOW,exit=True),NOW)
    assert len(kite.book)==2 and w.store.position()


def test_roll_protects_new_expiry_after_confirmed_sale(live):
    kite, worker = live
    w = worker()
    w.step(signal(NOW,enter=True),NOW)
    kite.now = NOW + timedelta(days=4)
    kite.book.clear()
    w.step(signal(kite.now), kite.now)
    assert [o['order_type'] for o in kite.book]==['SL','MARKET','LIMIT','SL']
    assert kite.book[0]['status']=='CANCELLED'
    assert w.store.position()['expiry'].month==11


def test_daily_budget_includes_carried_trade_closed_today(live):
    kite, worker = live
    kite.buy, kite.bid = 400, 399
    w = worker()
    w.step(signal(NOW, enter=True), NOW)
    kite.now += timedelta(days=1)
    kite.book.clear()
    kite.bid = 300  # Overnight gap consumes 6,500 of the 7,000 budget.
    w.executor.monitor(kite.now)
    assert not w.store.position()
    kite.now += timedelta(minutes=15)
    kite.bid = 399
    w.step(signal(kite.now, enter=True), kite.now)
    assert w.store.position()['trigger'] == D('392.35')
    kite.fill(kite.book[-1], 390)
    w.executor.monitor(kite.now)
    before = kite.counter
    kite.now += timedelta(minutes=15)
    w.step(signal(kite.now, enter=True), kite.now)
    assert kite.counter == before and not w.store.position()


def test_failed_exit_quote_leaves_resting_stop(live,monkeypatch):
    kite, worker = live
    w = worker()
    w.step(signal(NOW, enter=True), NOW)
    kite.now += timedelta(minutes=15)
    def bad_quote(*args):
        raise ValueError("No executable bid")
    monkeypatch.setattr(w.executor.broker, "premium", bad_quote)
    with pytest.raises(ValueError, match="No executable bid"):
        w.step(signal(kite.now, exit=True, valid=False), kite.now)
    assert kite.book[-1]['status'] == 'TRIGGER PENDING'


def test_missing_ack_and_missing_order_never_create_a_second_sell(live):
    kite, worker = live
    kite.timeout = True
    with pytest.raises(TimeoutError):
        worker().step(signal(NOW, enter=True), NOW)
    kite.book.pop()
    kite.bid = 79
    with pytest.raises(ReconciliationRequired):
        worker().executor.monitor(NOW)
    assert kite.counter == 2


def test_live_key_paper_mode_never_places_stop(live):
    from trading.ema_broker import PaperBroker
    kite, worker = live
    w = worker(mode='paper')
    w.executor.broker = PaperBroker(kite, w.store)
    w.step(signal(NOW, enter=True), NOW)
    assert w.store.position()['trigger'] is None
    assert not kite.book
