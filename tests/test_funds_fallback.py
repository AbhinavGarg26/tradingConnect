"""Broker-free execution tests, including restart and position ownership."""
from contextlib import nullcontext
from datetime import datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from sqlalchemy import select
from tests import test_ema_execution as ema
from tests import test_fixed_profit_db_journal as fixed
from trading.ema_broker import KiteBroker
from trading.ema_execution import Store, Executor, ReconciliationRequired
from trading.ema_worker import Worker
from trading.funds_fallback import (REASON, ConfirmedInsufficientFunds, UncertainOrder,
                                    placement_refusal, rejected_funds, verify_flat)
from trading.strategy_records import StrategyEvent, StrategyTrade
from trading.strategy_order_intents import StrategyOrderIntent

CONTRACT = dict(tradingsymbol='TESTPE', name='NIFTY', instrument_type='PE',
                lot_size=65, strike=24000, expiry=datetime(2099, 1, 1).date(), tick_size=.05)
LIMITS = SimpleNamespace(risk_per_trade=D(4000), stop_limit_buffer_pct=D(18), amount_allocated=D(30000))
REJECTION = dict(status='REJECTED', filled_quantity=0, pending_quantity=65,
                 status_message='Insufficient funds. Margin required: 33879.25. Margin available: 25396.50.')


def broker():
    k = Mock(TRANSACTION_TYPE_BUY='BUY', TRANSACTION_TYPE_SELL='SELL', PRODUCT_MIS='MIS')
    k.orders.return_value = []
    k.positions.return_value = {'net': []}
    k.place_order.return_value = 'rejected'
    k.order_history.return_value = [REJECTION]
    return k


class FundsFallbackTests(TestCase):
    setUp = ema.ExecutionRecoveryTests.setUp
    tearDown = ema.ExecutionRecoveryTests.tearDown
    make_worker = ema.ExecutionRecoveryTests.make_worker

    def test_only_definitive_rejections_are_eligible(self):
        self.assertIsInstance(rejected_funds(REJECTION), ConfirmedInsufficientFunds)
        for change in (dict(status='CANCELLED'), dict(status='OPEN'), dict(filled_quantity=None),
                       dict(filled_quantity=1), dict(status_message='Tick size error')):
            self.assertIsNone(rejected_funds(dict(REJECTION, **change)))
        k = broker()
        error = RuntimeError('Insufficient funds')
        self.assertIsNone(placement_refusal(k, CONTRACT, 65, 'ORB', self.now, error))
        order = dict(REJECTION, order_id='rejected', tradingsymbol='TESTPE', tag='ORB',
                     order_timestamp=self.now, quantity=65, exchange='NFO', product='MIS', transaction_type='BUY')
        k.orders.return_value = [order]
        self.assertEqual(placement_refusal(k, CONTRACT, 65, 'ORB', self.now, error).order_id, 'rejected')
        for rows in ([order, order], [dict(order, tag='unrelated')], [dict(order, filled_quantity=1)]):
            k.orders.return_value = rows
            self.assertIsNone(placement_refusal(k, CONTRACT, 65, 'ORB', self.now, error))
        k.orders.return_value = [dict(order, status='OPEN')]
        with self.assertRaises(UncertainOrder):
            verify_flat(k, CONTRACT)
        k.orders.return_value = []
        k.positions.return_value = {'net': [order, dict(order, quantity=-65)]}
        with self.assertRaises(UncertainOrder):
            verify_flat(k, CONTRACT)

    def ema_live(self, kite, now, side='CE'):
        store = Store(self.factory, 1, 'test_ema', 'v1', 'live', self.config)
        store.start(now)
        adapter = KiteBroker(kite, store)
        adapter.spot = Mock(return_value=D(24000))
        adapter.premium = Mock(side_effect=lambda c, q, buy, *args: D(100 if buy else 103))
        return Worker(Executor(store, adapter, ema.catalog(), lambda d: d.weekday() < 5), side)

    @patch('trading.order_failure_alerts.notify_insufficient_cash')
    def test_ema_cash_shortfall_restart_roll_and_exit_are_paper(self, alert):
        k = broker()
        k.margins.return_value = dict(net=500, available=dict(cash=500, live_balance=500))
        worker = self.ema_live(k, self.now)
        worker.step(ema.signal(self.now, enter=True), self.now)
        self.assertTrue(worker.store.position()['fallback'])
        alert.assert_called_once()
        k.margins.side_effect = AssertionError('paper position must not consult live funds')
        k.positions.side_effect = AssertionError('paper position must not inspect real lots')
        later = self.now + timedelta(days=4)
        worker = self.ema_live(k, later)
        worker.step(ema.signal(later), later)
        self.assertTrue(worker.store.position()['fallback'])
        self.assertEqual(worker.store.position()['expiry'].month, 11)
        later += timedelta(minutes=15)
        worker.step(ema.signal(later, exit=True, valid=False), later)
        self.assertIsNone(worker.store.position())
        k.place_order.assert_not_called()
        with self.factory() as db:
            trades = list(db.scalars(select(StrategyTrade)))
            self.assertEqual(len(trades), 2)
            for t in trades:
                self.assertEqual((t.mode, t.status, t.gross_option_pnl), ('paper', 'closed', D(195)))
                self.assertIsNone(t.entry_order_id)
                self.assertIsNone(t.exit_order_id)
            self.assertIsNone(db.scalar(select(StrategyOrderIntent)))

    def test_ema_broker_reject_is_preserved_and_next_signal_can_be_live(self):
        k = broker()
        k.margins.return_value = dict(net=30000, available=dict(cash=30000, live_balance=30000))
        worker = self.ema_live(k, self.now, 'PE')
        receipts = []
        def submit(**kwargs):
            oid = str(len(receipts) + 1)
            result = REJECTION if not receipts else dict(status='COMPLETE', filled_quantity=65, average_price=100)
            receipts.append(dict(kwargs, **result, order_id=oid))
            return oid
        k.place_order.side_effect = submit
        k.orders.return_value = receipts
        worker.step(ema.signal(self.now, enter=True), self.now)
        self.assertTrue(worker.store.position()['fallback'])
        with self.factory() as db:
            intent = db.scalar(select(StrategyOrderIntent))
            self.assertEqual((intent.status, intent.filled_quantity, intent.broker_order_id), ('rejected', 0, '1'))
        later = self.now + timedelta(minutes=15)
        worker.step(ema.signal(later, exit=True, valid=False), later)
        self.assertEqual(len(receipts), 1)
        later += timedelta(minutes=15)
        worker.step(ema.signal(later, enter=True), later)
        self.assertFalse(worker.store.position()['fallback'])
        self.assertEqual([r['transaction_type'] for r in receipts], ['BUY', 'BUY'])

    def test_fixed_profit_rejected_buy_never_sends_a_sell(self):
        kite, journal, session, executor = fixed.DatabaseJournalTests.exercise_adapter(self, live=True)
        kite.order_history = Mock(return_value=[REJECTION])
        self.assertTrue(executor.enter(session))
        self.assertTrue(executor.position.paper)
        executor.exit(SimpleNamespace(reason='session_end'), session.engine)
        self.assertEqual(len(kite.sent), 1)
        self.assert_paper_exit()
        journal.close()

    def assert_paper_exit(self):
        with self.factory() as db:
            trade = db.scalar(select(StrategyTrade))
            self.assertEqual((trade.mode, trade.status), ('paper', 'closed'))
            self.assertIsNone(trade.entry_order_id)
            self.assertIsNone(trade.exit_order_id)
            self.assertIsNone(trade.protection_order_id)
            self.assertIsNotNone(trade.gross_option_pnl)
            event = db.scalar(select(StrategyEvent).where(StrategyEvent.action == 'PAPER_FALLBACK'))
            self.assertEqual(event.reason, REASON)

    def test_profit_lock_fallback_restores_trails_and_exits_without_orders(self):
        import trading.one_direction_profit_lock_execution as pl
        from trading.one_direction_profit_lock_journal import ProfitLockJournal
        journal = ProfitLockJournal(self.factory, 1, self.now.date(), live=True)
        k = broker()
        gate = Mock()
        gate.initial_stop.return_value = D(90)
        snap = SimpleNamespace(observed_at=self.now, close=D(24000))
        def create(j):
            return pl.ProfitLockExecutor(k, [CONTRACT], j, 1, live=True, now_fn=lambda: self.now)
        with patch.object(pl, 'fresh_price', return_value=D(24000)), patch.object(
                pl, 'check_new_entry', return_value=LIMITS), patch.object(
                pl, 'option_book', return_value=dict(ask=D(100), bid=D(99))):
            self.assertTrue(create(journal).enter('PE', snap, gate).paper)
            restarted = create(ProfitLockJournal(self.factory, 1, self.now.date(), live=True))
            self.assertTrue(restarted.restore({}).paper)
            restarted.trail_stop(D(95), D(105))
            self.assertEqual(restarted.exit('stop', snap), D(-65))
        k.place_order.assert_called_once()
        k.modify_order.assert_not_called()
        k.cancel_order.assert_not_called()
        self.assert_paper_exit()

    def exercise_noise(self, ride, funds):
        import nifty_noise_area_live as noise
        from nifty_opening_ride_live import RideExecutor, RideJournal
        journal = (RideJournal if ride else noise.Journal)(self.factory, 1, self.now.date(), True)
        k = broker()
        executor = (RideExecutor if ride else noise.Executor)(k, [CONTRACT], journal, 1, True)
        engine = Mock()
        signal = SimpleNamespace(action='BUY_PE', time=self.now, index_price=D(24000), reason='test',
                                 upper=D(24020), lower=D(23980))
        with patch('trading.strategy_risk.check_new_entry', return_value=LIMITS), patch.object(
                noise, 'available_entry_funds', return_value=D(funds)), patch.object(
                noise, 'fresh_price', return_value=D(100)), patch(
                'trading.trade_execution_lock.trade_execution_lock', return_value=nullcontext(True)):
            self.assertTrue(executor.enter(signal, engine))
            self.assertTrue(executor.position['paper'])
            executor.exit(signal, engine)
        self.assertEqual(k.place_order.call_count, int(bool(funds)))
        k.cancel_order.assert_not_called()
        self.assert_paper_exit()

    def test_noise_short_balance(self):
        self.exercise_noise(False, 0)

    def test_opening_ride_margin_rejection(self):
        self.exercise_noise(True, 8000)

    def test_breakout_rejected_order_records_paper_round_trip(self):
        import nifty_15m_live as breakout
        from trading.strategy_records import StrategyRecorder
        k = broker()
        k.instruments.return_value = [CONTRACT]
        class Clock(datetime):
            @classmethod
            def now(cls, tz):
                return cls.current
        Clock.current = Clock(2026, 10, 19, 9, 30, 7, tzinfo=breakout.IST)
        times = iter([Clock.current + timedelta(minutes=i) for i in (15, 30, 361)])
        prices = iter([24000, 23990, 23950])
        def candles(now, **kwargs):
            p = next(prices)
            return [dict(date=now.replace(second=0)-timedelta(minutes=15), open=p, high=p+2, low=p-2, close=p)]
        def quote(keys):
            return {keys[0]: dict(timestamp=Clock.current, depth={'sell':[dict(price=100)]}, last_price=100)}
        k.quote.side_effect = quote
        with patch('trading.strategy_records.get_db', self.factory), patch.object(breakout, 'datetime', Clock), \
                patch.object(breakout, 'next_week_expiry'), patch.object(breakout, 'atm_option', return_value=CONTRACT), \
                patch.object(breakout, 'read_completed_15m', side_effect=candles), \
                patch.object(breakout.time, 'sleep', side_effect=lambda _: setattr(Clock, 'current', next(times))), \
                patch('trading.strategy_risk.check_new_entry', return_value=SimpleNamespace(**vars(LIMITS), stop_mode='broker_stop_limit')):
            recorder = StrategyRecorder(1, live=True, max_risk_points=30)
            breakout._run_session(k, recorder=recorder, live=True)
        k.place_order.assert_called_once()
        k.cancel_order.assert_not_called()
        self.assert_paper_exit()

    def test_groww_rejected_market_order_has_no_real_stop_or_exit(self):
        import groww_orb_live as orb
        k = broker()
        k.instruments.side_effect = [[dict(tradingsymbol='NIFTY 50', instrument_token=1)], [CONTRACT]]
        k.order_margins.return_value = [dict(exchange='NFO', tradingsymbol='TESTPE', total=10000)]
        k.margins.return_value = dict(net=30000, available=dict(cash=30000, live_balance=30000))
        clock = Mock()
        clock.now.return_value = self.now
        rows = [dict(date=self.now, close=24000), dict(date=self.now+timedelta(minutes=1), close=24050)]
        signal = dict(side='PE', stop=24025, signal_time=self.now, setup='retest')
        with patch('trading.database.get_db', self.factory), patch.object(orb, 'datetime', clock), \
                patch.object(orb, 'quote', side_effect=[D(100),D(99),D(95)]), \
                patch.object(orb, 'completed_minute_rows', return_value=rows), \
                patch.object(orb, 'GrowwOrbIntraday', return_value=Mock(on_bar=Mock(return_value=[signal]))), \
                patch.object(orb.time, 'sleep', side_effect=lambda _: setattr(clock.now, 'return_value', self.now.replace(hour=16))), \
                patch('trading.strategy_risk.check_new_entry', return_value=LIMITS):
            orb.run(k, 1, live=True)
        k.place_order.assert_called_once()
        k.cancel_order.assert_not_called()
        self.assert_paper_exit()

    def test_guardian_allows_conversion_and_ignores_stale_paper_snapshot(self):
        import strategy_guardian as guardian
        trade = SimpleNamespace(id=1, status='entry_pending', entry_order_id='rejected',
                                updated_at=datetime.now(guardian.timezone.utc))
        k = broker()
        with patch.object(guardian, 'mark_reconcile') as mark:
            guardian.recover_pending_trade(k, trade)
            mark.assert_not_called()
            trade.updated_at -= timedelta(minutes=1)
            guardian.recover_pending_trade(k, trade)
            mark.assert_called_once()
        from contextlib import nullcontext
        db = Mock()
        current = SimpleNamespace(mode='paper', status='open')
        db.get.return_value = current
        with patch.object(guardian, 'get_db', return_value=nullcontext(db)):
            guardian.mark_reconcile(1, 'stale')
        self.assertEqual(current.status, 'open')
        k.place_order.assert_not_called()
