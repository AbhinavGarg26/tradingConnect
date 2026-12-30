import os
os.environ.setdefault("DB_ENCRYPTION_KEY","unit-test-key-not-used-for-db")
from contextlib import nullcontext
from datetime import datetime, date
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock,patch
import pytest
import groww_orb_live as orb
import nifty_noise_area_live as noise
from trading.entry_protection import protective_prices
from trading.strategy_risk import Limits, RiskBlocked, remaining_limits

C=dict(name='NIFTY',tradingsymbol='TEST',instrument_type='PE',lot_size=65,
       strike=25000,tick_size=.05,expiry=date(2099,1,1))
LIMITS=SimpleNamespace(amount_allocated=D(50000),risk_per_trade=D(10000),stop_limit_buffer_pct=D(18))

@pytest.fixture(autouse=True)
def simulated_trade_lock(monkeypatch):
    monkeypatch.setattr("trading.trade_execution_lock.trade_execution_lock", lambda _: nullcontext(True))

@pytest.mark.parametrize('tick',[None,0,'NaN','Infinity','invalid',-1])
def test_invalid_tick(tick):
    with pytest.raises(RiskBlocked):
        protective_prices(dict(C,tick_size=tick),D(200),65,LIMITS)

@pytest.mark.parametrize("qty,entry,trigger", [
    (65, "100", "82"), (65, "42.85", "35.15"), (65, "178.15", "146.10"),
    (65, "427.50", "381.35"), (130, "400", "353.85"),
    (195, "400", "364.15"), (260, "400", "373.10"),
])
def test_tighter_of_premium_lots_and_absolute_cap(qty, entry, trigger):
    stop, limit = protective_prices(C, D(entry), qty, LIMITS)
    assert stop == D(trigger)
    assert 0 < limit < stop
    assert (D(entry) - stop) * qty <= min(7000, 3000 * (qty // 65), D(entry)*qty*D(".18"))


@pytest.mark.parametrize("size,qty", [(0,65), (None,65), (65,0), (65,40), (65,100)])
def test_invalid_lots_block_entry(size,qty):
    with pytest.raises(RiskBlocked):
        protective_prices(dict(C,lot_size=size), D(100), qty, LIMITS)


def test_daily_budget_and_configured_maximum_tighten_next_stop():
    limits = Limits(D(50000), D(2000), D(7000), D(3), "broker_stop_limit", "emergency_exit")
    # A changed exchange lot size must not change the meaning of one lot.
    contract = dict(C, lot_size=50)
    assert protective_prices(contract, D(400), 50, remaining_limits(limits, D(500)))[0] == D(360)
    assert protective_prices(contract, D(400), 50, remaining_limits(limits, D(-6500)))[0] == D(390)
    with pytest.raises(RiskBlocked, match="Daily"):
        remaining_limits(limits, D(-7000))
    assert limits.risk_per_trade == D(2000)


def test_execution_buffer_is_independent_of_premium_loss():
    other = SimpleNamespace(risk_per_trade=D(7000), stop_limit_buffer_pct=D(3))
    assert protective_prices(C, D(100), 65, other) == (D(82), D("79.55"))
    assert protective_prices(C, D(100), 65, LIMITS) == (D(82), D("67.25"))


def broker():
    k=Mock()
    k.positions.return_value={'net':[]}
    k.orders.return_value=[]
    k.order_history.return_value=[{'status':'TRIGGER PENDING'}]
    k.place_order.return_value='stop-id'
    return k

def test_orb_blocked_before_reservation(monkeypatch):
    k=broker()
    k.instruments.side_effect=[[dict(tradingsymbol='NIFTY 50',instrument_token=1)],[C]]
    journal=Mock()
    stamp=datetime(2026,12,23,10,tzinfo=orb.IST)
    clock=Mock()
    clock.now.return_value=stamp
    monkeypatch.setattr(orb,'datetime',clock)
    monkeypatch.setattr(orb,'Journal',Mock(return_value=journal))
    monkeypatch.setattr(orb,'ClosedCandlePoller',Mock())
    monkeypatch.setattr(orb,'completed_minute_rows',Mock(return_value=[{'date':stamp,'close':25000}]))
    monkeypatch.setattr(orb,'GrowwOrbIntraday',Mock(return_value=Mock(on_bar=Mock(return_value=[{'side':'PE'}]))))
    monkeypatch.setattr(orb,'time',SimpleNamespace(sleep=lambda _:setattr(clock.now,'return_value',stamp.replace(hour=16))))
    with patch.object(orb,'quote',return_value=D('.05')) as quote,patch('trading.strategy_risk.check_new_entry',return_value=LIMITS),patch.object(orb,'confirm') as buy:
        orb.run(k,1,live=True)
    quote.assert_called_once()
    journal.begin.assert_not_called()
    buy.assert_not_called()
    k.place_order.assert_not_called()
    assert journal.event.call_args.args[:2]==('ENTRY_SKIPPED','invalid_protective_stop')
    journal.finish.assert_called_once_with('completed')

def test_orb_uses_real_fill_for_stop():
    k=broker()
    orb.install_stop(k,C,65,D(205),LIMITS,Mock())
    assert k.place_order.call_args.kwargs['trigger_price']==168.1
    with pytest.raises(RiskBlocked):
        orb.install_stop(k,C,65,D('.05'),LIMITS,Mock())
    k.place_order.assert_called_once()

@pytest.mark.parametrize('funds,qty',[(3500,65),(13000,260)])
def test_noise_checks_final_size(funds,qty):
    k=broker()
    j,engine=Mock(),Mock()
    ex=noise.Executor(k,[C],j,1,True)
    sig=SimpleNamespace(index_price=D(25000),action='BUY_PE')
    with patch('trading.strategy_risk.check_new_entry',return_value=LIMITS),patch.object(noise,'fresh_price',return_value=D('42.85')) as price,patch.object(noise,'available_entry_funds',return_value=D(funds)),patch.object(noise,'confirmed_order',return_value=('buy',D(44))) as buy:
        result=ex.enter(sig,engine)
    price.assert_called_once()
    assert result and ex.position['quantity']==qty
    assert k.place_order.call_args.kwargs['trigger_price']==36.1
    buy.assert_called_once()
    k.place_order.assert_called_once()

def test_noise_fill_changed_preserves_emergency_exit():
    k=broker()
    j,engine=Mock(),Mock(position='PE')
    ex=noise.Executor(k,[C],j,1,True)
    with patch('trading.strategy_risk.check_new_entry',return_value=LIMITS),patch.object(noise,'fresh_price',return_value=D(155)),patch.object(noise,'available_entry_funds',return_value=D(12000)),patch.object(noise,'confirmed_order',side_effect=[('buy',D('.05')),('exit',D(152))]) as order:
        with pytest.raises(RuntimeError,match="emergency market exit confirmed"):
            ex.enter(SimpleNamespace(index_price=D(25000),action='BUY_PE'),engine)
    assert order.call_count==2
    assert order.call_args.args[2]==k.TRANSACTION_TYPE_SELL
    j.exit_filled.assert_called_once_with('exit',D(152))
    assert ex.position is None

def test_noise_paper_unchanged():
    k=broker()
    ex=noise.Executor(k,[C],Mock(),1,False)
    with patch.object(noise,'fresh_price',return_value=D('42.85')),patch('trading.entry_protection.protective_prices') as guard:
        assert ex.enter(SimpleNamespace(index_price=D(25000),action='BUY_PE'),Mock())
        guard.assert_not_called()
        k.place_order.assert_not_called()
