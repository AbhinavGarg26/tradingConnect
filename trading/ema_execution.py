"""Restart-recoverable EMA option execution. Broker effects require an explicit adapter."""
from datetime import datetime,timezone,date
from decimal import Decimal
from sqlalchemy import select,func

from trading.funds_fallback import REASON, ConfirmedInsufficientFunds, rejected_funds, verify_flat
from trading.strategy_order_intents import IntentJournal,StrategyExecutionState,StrategyOrderIntent,event_key
from trading.strategy_records import StrategyRun,StrategyTrade,StrategyEvent
from trading.strategy_risk import EMA_KEYS, LOSS_PER_LOT, MAX_TRADE_LOSS, PREMIUM_LOSS_FRACTION
from strategies.nifty_daily_ema_monthly import Settings,quote_fill,sessions_to_expiry

FINAL={'COMPLETE','REJECTED','CANCELLED'}


def aware(t):
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t


class ReconciliationRequired(RuntimeError): pass


class ManualExitConfirmed(Exception):
    """The operator closed the whole lot. End this run without another order."""


class EntryBlocked(ValueError):
    """An expected pre-submission entry refusal; no broker effect occurred."""



class InsufficientCash(EntryBlocked):
    def __init__(self, message, contract, quantity, premium):
        super().__init__(message)
        self.contract, self.quantity, self.premium = contract, quantity, premium


class Store:
    def __init__(self,factory,user_id,key,version,mode,configuration):
        self.factory,self.user_id,self.key,self.version,self.mode,self.configuration=factory,user_id,key,version,mode,configuration
        self.journal=IntentJournal(factory)
        self.protected = mode == 'live' and key in EMA_KEYS
        self.run_id=None

    def state(self):
        return self.journal.load_state(user_id=self.user_id,strategy_key=self.key,mode=self.mode)

    def start(self,now):
        with self.factory() as db:
            # Only call while holding the account/strategy process lock.
            prior=db.scalars(select(StrategyRun).where(StrategyRun.user_id==self.user_id,StrategyRun.strategy_key==self.key,
                StrategyRun.mode==self.mode,StrategyRun.status=='running'))
            for r in prior:
                r.status='stopped';r.ended_at=now;r.error_message='Recovered after prior process stopped'
            db.flush()
            config = dict(self.configuration)
            if self.protected:
                config.update(protection="NRML_DAY_SL", premium_loss_pct=float(PREMIUM_LOSS_FRACTION*100),
                              risk_per_lot=int(LOSS_PER_LOT), max_trade_loss=int(MAX_TRADE_LOSS))
            r=StrategyRun(user_id=self.user_id,strategy_key=self.key,strategy_version=self.version,mode=self.mode,
                status='running',started_at=now,heartbeat_at=now,configuration=config)
            db.add(r);db.flush();self.run_id=r.id

    def heartbeat(self,now,status=None,message=None):
        with self.factory() as db:
            r=db.get(StrategyRun,self.run_id)
            r.heartbeat_at=r.updated_at=now
            if status:
                r.status=status;r.ended_at=now;r.error_message=message

    def event(self,action,reason,details,now):
        with self.factory() as db:
            db.add(StrategyEvent(strategy_run_id=self.run_id,occurred_at=now,action=action,reason=reason,details=details))

    def unresolved_trade(self):
        # Invalidated simulations have no exposure. Never relax live ownership checks.
        terminal = ('closed', 'rejected', 'invalidated') if self.mode == 'paper' else ('closed', 'rejected')
        return select(StrategyTrade.id).where(
            StrategyTrade.user_id == self.user_id, StrategyTrade.strategy_key == self.key,
            StrategyTrade.mode == self.mode, StrategyTrade.status.notin_(terminal)).limit(1)

    def initialize(self,candle_time):
        state=self.state()
        if state:
            if state['strategy_version']!=self.version or state['configuration']!=self.configuration:
                raise ReconciliationRequired('Checkpoint version/configuration differs; explicit migration required')
            return state
        with self.factory() as db:
            if db.scalar(self.unresolved_trade()):
                raise ReconciliationRequired('Existing trade without checkpoint; reconcile ownership before initialization')
        self.journal.save_checkpoint(user_id=self.user_id,strategy_key=self.key,strategy_version=self.version,mode=self.mode,
            expected_revision=0,candle_time=candle_time,position_trade_id=None,pending_signal={},configuration=self.configuration,status='idle')
        return self.state()

    def checkpoint(self,candle_time,pending):
        state=self.state()
        self.journal.save_checkpoint(user_id=self.user_id,strategy_key=self.key,strategy_version=self.version,mode=self.mode,
            expected_revision=state['checkpoint_revision'],candle_time=candle_time,position_trade_id=state['position_trade_id'],
            pending_signal=pending,configuration=self.configuration,status='position_open' if state['position_trade_id'] else 'idle')

    def position(self):
        state=self.state()
        if not state or not state['position_trade_id']:return None
        with self.factory() as db:
            t=db.get(StrategyTrade,state['position_trade_id'])
            fallback = (t is not None and self.mode == 'live' and t.mode == 'paper'
                        and t.entry_reason == REASON and not t.entry_order_id and not t.protection_order_id)
            if t is None or (t.user_id,t.strategy_key,t.status)!=(self.user_id,self.key,'open') or (t.mode != self.mode and not fallback):
                raise ReconciliationRequired('Checkpoint position ownership/status mismatch')
            return dict(id=t.id,fallback=fallback,symbol=t.option_symbol,expiry=t.option_expiry,side=t.side,quantity=t.quantity,
                        strike=str(t.option_strike),entry_premium=str(t.entry_premium),
                        trading_date=t.trading_date,entry_order_id=t.entry_order_id,
                        protection_order_id=t.protection_order_id, trigger=t.protection_trigger,
                        lot_count=t.lot_count)

    def paper_fill(self, pending, contract, quantity, premium, now, *, refusal=None):
        """Keep live intents unfilled. Commit the simulated trade and checkpoint together."""
        action = pending['action']
        buying = action in {'entry', 'roll_entry'}
        signal_time = datetime.fromisoformat(pending['time'])
        key = event_key(self.user_id, self.key, self.mode, signal_time, action)
        if self.mode != 'live' or not premium.is_finite() or premium <= 0 or quantity <= 0:
            raise ReconciliationRequired('Invalid EMA paper fallback')
        with self.factory() as db:
            intent = db.scalar(select(StrategyOrderIntent).where(
                StrategyOrderIntent.idempotency_key == key).with_for_update())
            state = db.scalar(select(StrategyExecutionState).where(
                StrategyExecutionState.user_id == self.user_id, StrategyExecutionState.strategy_key == self.key,
                StrategyExecutionState.mode == self.mode).with_for_update())
            if not state or state.pending_signal != pending or state.status not in {'idle','position_open'}:
                raise ReconciliationRequired('EMA fallback signal changed')
            if intent:
                if (not buying or not refusal or intent.contract != contract or intent.quantity != quantity
                        or intent.filled_quantity or intent.applied_at or intent.status not in
                        {'reserved', 'submitting', 'submitted', 'uncertain'}
                        or intent.broker_order_id not in (None, refusal.order_id)):
                    raise ReconciliationRequired('EMA fallback conflicts with live intent')
                intent.status = 'cancelled' if intent.status == 'reserved' else 'rejected'
                intent.broker_order_id = refusal.order_id
                intent.error_message = str(refusal)[:1500]
                intent.updated_at = now
            index = Decimal(contract['signal_index'])
            if buying:
                if (state.position_trade_id or db.scalar(self.unresolved_trade()) or
                        not (refusal or (action == 'roll_entry' and pending.get('paper_roll')))):
                    raise ReconciliationRequired('Cannot adopt a simulated EMA position')
                number = db.scalar(select(func.count()).select_from(StrategyTrade).where(
                    StrategyTrade.strategy_run_id == self.run_id, StrategyTrade.trading_date == now.date())) + 1
                trade = StrategyTrade(strategy_run_id=self.run_id, user_id=self.user_id, strategy_key=self.key,
                    strategy_version=self.version, mode='paper', trading_date=now.date(), trade_number=number,
                    status='open', side=contract['side'], option_symbol=contract['tradingsymbol'],
                    option_expiry=date.fromisoformat(contract['expiry']), option_strike=Decimal(contract['strike']),
                    lot_count=1, quantity=quantity, entry_signal_time=signal_time, entry_confirmed_at=now,
                    entry_reason=REASON, entry_index=index, entry_premium=premium,
                    error_message='Paper fallback: ' + (str(refusal)[:1500] if refusal else 'monthly rollover'))
                db.add(trade)
                db.flush()
                state.position_trade_id = trade.id
                state.pending_signal = {}
            else:
                trade = db.get(StrategyTrade, state.position_trade_id, with_for_update=True)
                if (not trade or trade.id != contract['trade_id'] or trade.quantity != quantity
                        or trade.option_symbol != contract['tradingsymbol'] or
                        (trade.user_id, trade.strategy_key, trade.mode, trade.status, trade.entry_reason)
                        != (self.user_id, self.key, 'paper', 'open', REASON)):
                    raise ReconciliationRequired('EMA paper exit ownership changed')
                trade.exit_signal_time = signal_time
                trade.exit_confirmed_at = trade.updated_at = now
                trade.exit_premium, trade.exit_index = premium, index
                trade.gross_option_pnl = (premium - trade.entry_premium) * quantity
                trade.index_points = (index - trade.entry_index) * (1 if trade.side == 'CE' else -1)
                trade.status = 'closed'
                trade.exit_reason = 'monthly_roll' if action == 'roll_exit' else 'ema_reversal'
                state.position_trade_id = None
                state.pending_signal = dict(pending['followup'], paper_roll=True) if action == 'roll_exit' else {}
            state.status = 'position_open' if buying else 'idle'
            state.checkpoint_revision += 1
            state.updated_at = now
            db.add(StrategyEvent(strategy_run_id=self.run_id, strategy_trade_id=trade.id, occurred_at=now,
                action='ENTRY_FILLED' if buying else 'EXIT_FILLED', reason=REASON if buying else trade.exit_reason,
                index_price=index, details=dict(mode='paper', side=trade.side, symbol=trade.option_symbol,
                    quantity=quantity, premium=str(premium), fill_source='quote_simulation',
                    rejected_order_id=refusal.order_id if refusal else None)))

    def record_external_exit(self, position, fill, now, *, broker_stop=False):
        """Atomically settle an external full fill and retire any unsent exit."""
        reason = 'broker_stop' if broker_stop else 'manual_exit'
        with self.factory() as db:
            state = db.scalar(select(StrategyExecutionState).where(
                StrategyExecutionState.user_id == self.user_id, StrategyExecutionState.strategy_key == self.key,
                StrategyExecutionState.mode == self.mode).with_for_update())
            trade = db.get(StrategyTrade, position['id'], with_for_update=True)
            if (self.mode != 'live' or not state or state.status != 'position_open'
                    or not trade or state.position_trade_id != trade.id or trade.status != 'open'
                    or (trade.user_id, trade.strategy_key, trade.mode) != (self.user_id, self.key, self.mode)
                    or trade.option_symbol != position['symbol'] or trade.quantity != position['quantity']
                    or trade.entry_order_id != position['entry_order_id'] or trade.exit_order_id
                    or (broker_stop and trade.protection_order_id != fill['order_id'])
                    or (not broker_stop and trade.trading_date != fill['time'].date())
                    or fill['time'] > now):
                raise ReconciliationRequired('Broker exit conflicts with checkpoint or trade')
            if state.pending_signal:
                pending = state.pending_signal
                if not broker_stop or pending['action'] not in {'exit', 'roll_exit'}:
                    raise ReconciliationRequired('Unexpected pending signal on broker exit')
                key = event_key(self.user_id, self.key, self.mode,
                                datetime.fromisoformat(pending['time']), pending['action'])
                intent = db.scalar(select(StrategyOrderIntent).where(
                    StrategyOrderIntent.idempotency_key == key).with_for_update())
                if intent:
                    if intent.status != 'reserved' or intent.broker_order_id:
                        raise ReconciliationRequired('Exit may already have reached the broker')
                    intent.status, intent.updated_at = 'cancelled', now
                state.pending_signal = {}
            claimed = db.scalar(select(StrategyTrade.id).where(
                StrategyTrade.user_id == self.user_id, StrategyTrade.mode == 'live',
                StrategyTrade.exit_order_id == fill['order_id']).limit(1))
            if claimed:
                raise ReconciliationRequired('Manual exit already attributed to a trade')
            trade.exit_order_id = fill['order_id']
            trade.exit_premium = fill['premium']
            trade.exit_signal_time = trade.exit_confirmed_at = fill['time']
            trade.exit_reason = reason
            trade.gross_option_pnl = (trade.exit_premium - trade.entry_premium) * trade.quantity
            trade.status = 'closed'
            trade.updated_at = now
            state.position_trade_id = None
            if broker_stop:
                state.last_processed_candle = max(aware(state.last_processed_candle),
                                                  fill['time'].astimezone(timezone.utc))
            state.status = 'idle'
            state.checkpoint_revision += 1
            state.updated_at = now
            db.add(StrategyEvent(strategy_run_id=self.run_id, strategy_trade_id=trade.id,
                occurred_at=fill['time'], action='EXIT_' + trade.side, reason=reason,
                details=dict(broker_order_id=trade.exit_order_id, premium=str(trade.exit_premium),
                             quantity=trade.quantity, mode=self.mode)))

    def cancel_reserved(self,pending,now,reason):
        key=event_key(self.user_id,self.key,self.mode,datetime.fromisoformat(pending['time']),pending['action'])
        with self.factory() as db:
            intent=db.scalar(select(StrategyOrderIntent).where(StrategyOrderIntent.idempotency_key==key).with_for_update())
            if intent and intent.status not in {'reserved','rejected','cancelled'}:
                raise ReconciliationRequired('Cannot discard an order with a possible broker effect')
            if intent and intent.status=='reserved':
                intent.status='cancelled';intent.error_message=reason;intent.updated_at=now
            state=db.scalar(select(StrategyExecutionState).where(StrategyExecutionState.user_id==self.user_id,
                StrategyExecutionState.strategy_key==self.key,StrategyExecutionState.mode==self.mode).with_for_update())
            state.pending_signal={};state.checkpoint_revision+=1;state.updated_at=now

    def intent(self,key):
        with self.factory() as db:
            row=db.scalar(select(StrategyOrderIntent).where(StrategyOrderIntent.idempotency_key==key,
                StrategyOrderIntent.user_id==self.user_id,StrategyOrderIntent.strategy_key==self.key,StrategyOrderIntent.mode==self.mode))
            if not row:return None
            return {k:getattr(row,k) for k in ('id','status','client_tag','broker_order_id','contract','quantity','action',
                                               'signal_time','average_price','filled_quantity','applied_at','idempotency_key')}

    def recoverable(self):
        with self.factory() as db:
            rows=db.scalars(select(StrategyOrderIntent).where(StrategyOrderIntent.user_id==self.user_id,
                StrategyOrderIntent.strategy_key==self.key,StrategyOrderIntent.mode==self.mode,
                StrategyOrderIntent.status.in_(['submitting','submitted','uncertain','filled']),StrategyOrderIntent.applied_at.is_(None)))
            return [r.idempotency_key for r in rows]

    def apply_fill(self,key,now):
        """Atomically apply confirmed fill, owned trade and checkpoint exactly once."""
        with self.factory() as db:
            intent=db.scalar(select(StrategyOrderIntent).where(StrategyOrderIntent.idempotency_key==key).with_for_update())
            state=db.scalar(select(StrategyExecutionState).where(StrategyExecutionState.user_id==self.user_id,
                StrategyExecutionState.strategy_key==self.key,StrategyExecutionState.mode==self.mode).with_for_update())
            if intent.applied_at:return
            if intent.status!='filled' or intent.filled_quantity!=intent.quantity or not intent.average_price:
                raise ReconciliationRequired('Only a confirmed full fill can change position ownership')
            if (intent.user_id,intent.strategy_key,intent.mode)!=(self.user_id,self.key,self.mode):
                raise ReconciliationRequired('Intent ownership mismatch')
            c=intent.contract
            index=Decimal(c['signal_index']) if c.get('signal_index') is not None else None
            if intent.action in {'entry','roll_entry'}:
                if state.position_trade_id:
                    raise ReconciliationRequired('Entry fill found while strategy already owns a position')
                if db.scalar(self.unresolved_trade()):raise ReconciliationRequired('Another unresolved strategy trade exists')
                count=db.scalar(select(func.count()).select_from(StrategyTrade).where(StrategyTrade.strategy_run_id==self.run_id,
                    StrategyTrade.trading_date==now.date())) or 0
                t=StrategyTrade(strategy_run_id=self.run_id,user_id=self.user_id,strategy_key=self.key,strategy_version=self.version,
                    mode=self.mode,trading_date=now.date(),trade_number=count+1,status='open',side=c['side'],
                    option_symbol=c['tradingsymbol'],option_expiry=date.fromisoformat(c['expiry']),option_strike=Decimal(c['strike']),
                    lot_count=1,quantity=intent.quantity,entry_signal_time=intent.signal_time,entry_confirmed_at=now,
                    entry_reason='monthly_roll' if intent.action=='roll_entry' else 'ema_crossover',entry_index=index,
                    entry_premium=intent.average_price,entry_order_id=intent.broker_order_id,initial_stop=None,current_stop=None,target=None)
                db.add(t);db.flush();state.position_trade_id=t.id
                state.pending_signal={}
            else:
                t=db.get(StrategyTrade,c['trade_id'],with_for_update=True)
                if t is None or t.id!=state.position_trade_id or (t.user_id,t.strategy_key,t.mode,t.status)!=(self.user_id,self.key,self.mode,'open'):
                    raise ReconciliationRequired('Exit cannot claim a missing/manual/closed position')
                t.exit_order_id=intent.broker_order_id;t.exit_premium=intent.average_price
                t.exit_signal_time=intent.signal_time;t.exit_confirmed_at=now;t.exit_index=index
                t.exit_reason=c.get('risk_exit') or ('monthly_roll' if intent.action=='roll_exit' else 'ema_reversal')
                t.gross_option_pnl=(t.exit_premium-t.entry_premium)*t.quantity
                if index is not None:
                    t.index_points=(index-t.entry_index)*(1 if t.side=='CE' else -1)
                if c.get('risk_exit'):
                    state.last_processed_candle=max(aware(state.last_processed_candle),now.astimezone(timezone.utc))
                t.status='closed';t.updated_at=now
                state.position_trade_id=None
                follow=state.pending_signal.get('followup') if intent.action=='roll_exit' else None
                state.pending_signal=follow or {}
            state.status='position_open' if state.position_trade_id else 'idle'
            state.checkpoint_revision+=1;state.updated_at=now
            intent.applied_at=now;intent.updated_at=now
            db.add(StrategyEvent(strategy_run_id=self.run_id,strategy_trade_id=t.id,occurred_at=now,
                action=('BUY_' if intent.action in {'entry','roll_entry'} else 'EXIT_')+t.side,reason=intent.action,
                index_price=index,details={'intent_key':key,'broker_order_id':intent.broker_order_id,'mode':self.mode,
                'premium':str(intent.average_price),'quantity':intent.quantity}))

    def reject(self,key,message,now):
        with self.factory() as db:
            intent=db.scalar(select(StrategyOrderIntent).where(StrategyOrderIntent.idempotency_key==key).with_for_update())
            if intent.status not in {'submitting','submitted','uncertain'}:raise ReconciliationRequired('Unexpected rejection state')
            intent.status='rejected';intent.error_message=message;intent.updated_at=now
            state=db.scalar(select(StrategyExecutionState).where(StrategyExecutionState.user_id==self.user_id,
                StrategyExecutionState.strategy_key==self.key,StrategyExecutionState.mode==self.mode).with_for_update())
            state.pending_signal={};state.checkpoint_revision+=1;state.updated_at=now
            if intent.action in {'exit','roll_exit'}:state.status='halted'
            db.add(StrategyEvent(strategy_run_id=self.run_id,occurred_at=now,action='ORDER_REJECTED',
                reason=message,details={'intent_key':key,'mode':self.mode}))


class Executor:
    def __init__(self,store,broker,instruments,trading_day):
        self.store,self.broker,self.instruments,self.trading_day=store,broker,instruments,trading_day
        self.settings=Settings(Decimal('30000'),2)
        self.protection = None
        if store.protected:
            from trading.ema_protection import EmaProtection
            self.protection = EmaProtection(store, broker, instruments)

    def monitor(self, now):
        """Run independently of signal candles, including while waiting on the feed."""
        if not self.protection:
            return
        state = self.store.state()
        if not state or state['status'] in {'halted','reconcile'}:
            return
        position = self.store.position()
        if not position or position['fallback']:
            return
        if position['expiry'] < now.date():
            raise ReconciliationRequired('Expired EMA position requires settlement review')
        if state['pending_signal']:
            self.execute_pending(now)
            return
        reason = self.protection.sync(position, now)
        if reason:
            pending = dict(action='exit', time=now.isoformat(), side=position['side'], risk_exit=reason)
            self.store.checkpoint(aware(state['last_processed_candle']), pending)
            self.execute_pending(now)

    def apply_confirmed(self, key, now):
        self.store.apply_fill(key, now)
        if self.protection:
            self.monitor(now)

    def recover(self,now):
        for key in self.store.recoverable(): self.reconcile(key,now)

    def reconcile(self,key,now):
        intent=self.store.intent(key)
        if intent['status']=='filled':
            self.apply_confirmed(key,now);return
        if intent['broker_order_id']:
            order=self.broker.order(intent['broker_order_id'])
            if not order:raise ReconciliationRequired('Broker no longer has pending order history; reconcile manually')
            candidates=[order]
        else:candidates=self.broker.orders()
        if not self.store.journal.attach_reconciled_order(key,candidates):
            raise ReconciliationRequired('Submission outcome unknown; no matching broker record, no automatic retry')
        order=next(o for o in candidates if o.get('tag')==intent['client_tag'])
        filled=int(order.get('filled_quantity') or 0)
        if order['status']=='COMPLETE' and filled==intent['quantity']:
            self.store.journal.confirmed_fill(key,filled_quantity=filled,average_price=order['average_price'])
            self.apply_confirmed(key,now)
        elif order['status'] in {'REJECTED','CANCELLED'} and order.get('filled_quantity') == 0:
            refusal = rejected_funds(order)
            if refusal and self.store.mode == 'live' and intent['action'] in {'entry','roll_entry'}:
                self.fallback_rejection(intent, refusal, now)
                return
            self.store.reject(key,str(order.get('status_message') or order['status']),now)
            if intent['action'] == 'entry' and 'limit price protection' in str(order.get('status_message')).lower():
                return
            raise ReconciliationRequired('Broker rejected or cancelled the order; inspect before resuming')
        else:
            self.store.journal.uncertain(key,'Pending or partial broker fill; reconcile, never resubmit')
            raise ReconciliationRequired('Order is not fully filled; strategy halted for reconciliation')

    def fallback_rejection(self, intent, refusal, now):
        pending = self.store.state()['pending_signal']
        if (not pending or pending['action'] != intent['action'] or
                event_key(self.store.user_id, self.store.key, self.store.mode,
                          datetime.fromisoformat(pending['time']), pending['action']) != intent['idempotency_key']):
            raise ReconciliationRequired('Unmatched EMA rejection')
        if now > datetime.fromisoformat(pending['deadline']):
            self.store.reject(intent['idempotency_key'], str(refusal), now)
            return
        c, qty = intent['contract'], intent['quantity']
        verify_flat(self.broker.kite, c)
        price = self.broker.premium(c, qty, True, now, self.settings)
        self.store.paper_fill(pending, c, qty, price, now, refusal=refusal)

    def select_contract(self,side,now,*,paper_roll=False):
        spot=self.broker.spot(now)
        expiries=sorted({i['expiry'] for i in self.instruments if i.get('name')=='NIFTY' and i.get('instrument_type')=='FUT'
            and i.get('expiry') and i['expiry']>=now.date()
            and sessions_to_expiry(now.date(),i['expiry'],self.trading_day)>2})
        for expiry in expiries:
            chain=[i for i in self.instruments if i.get('name')=='NIFTY' and i.get('instrument_type')==side and i.get('expiry')==expiry]
            if not chain:continue
            c=min(chain,key=lambda i:(abs(Decimal(str(i['strike']))-spot),Decimal(str(i['strike']))))
            quantity=int(c['lot_size'])
            if quantity<=0:raise ValueError('Invalid lot size')
            contract={'tradingsymbol':c['tradingsymbol'],'expiry':str(expiry),'strike':str(c['strike']),
                      'side':side,'lot_size':quantity,'tick_size':str(c.get('tick_size') or '0.05'),'exchange':'NFO','product':'NRML','signal_index':str(spot)}
            try:
                if not paper_roll:
                    self.broker.check_entry(contract,quantity,now,self.settings)
            except ValueError as exc:
                # The approved premium cap is a deliberate no-entry outcome,
                # not a runner fault.  Keep other quote/data validation errors
                # visible so a stale or malformed market-data response cannot
                # be mistaken for a safe skip.
                if str(exc) == 'One-lot premium exceeds explicit cap; skip without changing strike or size':
                    raise EntryBlocked(str(exc)) from exc
                raise
            return contract,quantity
        raise ValueError('No eligible monthly contract; entry blocked')

    def execute_pending(self,now):
        state=self.store.state();pending=state['pending_signal']
        if not pending:return
        signal_time=datetime.fromisoformat(pending['time'])
        action=pending['action']
        key=event_key(self.store.user_id,self.store.key,self.store.mode,signal_time,action)
        intent=self.store.intent(key)
        if intent and intent['status']=='filled':self.apply_confirmed(key,now);return
        if intent and intent['status'] in {'submitting','submitted','uncertain'}:self.reconcile(key,now);return
        if intent and intent['status'] in {'rejected','cancelled'}:
            self.store.cancel_reserved(pending,now,'terminal_intent');return
        if self.store.mode == 'live' and action in {'exit', 'roll_exit'}:
            position = self.store.position()
            if position and position.get('fallback'):
                if intent or position['expiry'] < now.date():
                    raise ReconciliationRequired('Unexpected live intent or expired paper option')
                c = dict(tradingsymbol=position['symbol'], trade_id=position['id'],
                         signal_index=str(self.broker.spot(now)))
                price = self.broker.premium(c, position['quantity'], False, now, self.settings)
                self.store.paper_fill(pending, c, position['quantity'], price, now)
                return
        if not intent:
            if action in {'entry','roll_entry'}:
                try:
                    if action == 'roll_entry' and pending.get('paper_roll'):
                        contract, quantity = self.select_contract(pending['side'], now, paper_roll=True)
                        price = self.broker.premium(contract, quantity, True, now, self.settings)
                        self.store.paper_fill(pending, contract, quantity, price, now)
                        return
                    contract,quantity=self.select_contract(pending['side'],now)
                except InsufficientCash as exc:
                    self.store.paper_fill(pending, exc.contract, exc.quantity, exc.premium, now,
                                          refusal=ConfirmedInsufficientFunds(exc))
                    return
                except EntryBlocked as exc:
                    self.store.cancel_reserved(pending,now,str(exc))
                    self.store.event('ENTRY_BLOCKED','pre_submission_guard',{'message':str(exc)},now)
                    return
            else:
                position=self.store.position()
                if not position:raise ReconciliationRequired('Exit signal without owned position')
                if position['expiry']<now.date():raise ReconciliationRequired('Owned contract expired; reconcile settlement')
                contract=dict(tradingsymbol=position['symbol'],expiry=str(position['expiry']),strike=position['strike'],
                    side=position['side'],exchange='NFO',product='NRML',trade_id=position['id'])
                if pending.get('risk_exit'):
                    contract['risk_exit'] = pending['risk_exit']
                else:
                    contract['signal_index'] = str(self.broker.spot(now))
                quantity=position['quantity']
                if not self.protection:
                    self.broker.check_exit(contract,quantity,now,self.settings)
            self.store.journal.reserve(user_id=self.store.user_id,strategy_key=self.store.key,strategy_version=self.store.version,
                mode=self.store.mode,signal_time=signal_time,action=action,contract=contract,quantity=quantity)
            intent=self.store.intent(key)
        buying=action in {'entry','roll_entry'}
        if buying:
            try:
                self.broker.check_entry(intent['contract'],intent['quantity'],now,self.settings)
            except InsufficientCash as exc:
                self.store.paper_fill(pending, exc.contract, exc.quantity, exc.premium, now,
                                      refusal=ConfirmedInsufficientFunds(exc))
                return
            except EntryBlocked as exc:
                self.store.cancel_reserved(pending,now,str(exc))
                self.store.event('ENTRY_BLOCKED','pre_submission_guard',{'message':str(exc)},now)
                return
        else:
            if self.protection:
                position = self.store.position()
                if (not position or position['id'] != intent['contract']['trade_id']
                        or position['symbol'] != intent['contract']['tradingsymbol']
                        or position['quantity'] != intent['quantity']):
                    raise ReconciliationRequired("EMA exit reservation no longer matches owned lot")
                # Validate liquidity before cancelling protection. Recheck
                # outstanding orders and ownership again after cancellation.
                if not intent['contract'].get('risk_exit'):
                    self.broker.premium(intent['contract'], intent['quantity'], False, now, self.settings)
                self.protection.sync(position, now, exiting=True)
                if not self.store.position():
                    return  # The stop filled during cancellation.
            self.broker.check_exit(intent['contract'],intent['quantity'],now,self.settings)
        from trading.ema_broker import PaperBroker
        if isinstance(self.broker, PaperBroker):
            if self.store.mode != "paper":
                raise ReconciliationRequired("Paper adapter cannot claim a live order")
            price = self.broker.consume_quote(intent['contract'], 'BUY' if buying else 'SELL',
                                              intent['quantity'], now)
            if not self.store.journal.claim_submission(key, paper_price=price):
                raise ReconciliationRequired("Paper intent was already claimed")
            self.store.journal.broker_submitted(key, "paper-" + intent['client_tag'])
            self.reconcile(key, now)
            return
        if not self.store.journal.claim_submission(key):raise ReconciliationRequired('Intent was already claimed')
        try:
            from kiteconnect.exceptions import InputException, OrderException
            try:
                order_id=self.broker.submit(intent['contract'],'BUY' if buying else 'SELL',intent['quantity'],intent['client_tag'],now)
            except ConfirmedInsufficientFunds as exc:
                if not buying or self.store.mode != 'live':
                    raise
                self.fallback_rejection(intent, exc, now)
                return
            except (InputException, OrderException, EntryBlocked) as exc:
                if action != 'entry' or not (isinstance(exc, EntryBlocked) or
                        'higher than the current limit price protection' in str(exc).lower()):
                    raise
                self.store.reject(key, str(exc), now)
                return
            self.store.journal.broker_submitted(key,order_id)
        except BaseException:
            self.store.journal.uncertain(key,'Submission interrupted or acknowledgement lost; reconcile before retry')
            raise
        self.reconcile(key,now)
