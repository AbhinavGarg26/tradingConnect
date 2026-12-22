import os
os.environ.setdefault("DB_ENCRYPTION_KEY","unit-test-key-not-used-for-db")
from datetime import datetime, date
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock,patch
import pytest
import groww_orb_live as orb
import nifty_noise_area_live as noise
from trading.entry_protection import protective_prices
from trading.strategy_risk import RiskBlocked,stop_limit_prices

C=dict(name='NIFTY',tradingsymbol='TEST',instrument_type='PE',lot_size=65,
       strike=25000,tick_size=.05,expiry=date(2099,1,1))
LIMITS=SimpleNamespace(amount_allocated=D(50000),risk_per_trade=D(10000),stop_limit_buffer_pct=D(18))

@pytest.mark.parametrize('tick',[None,0,'NaN','Infinity','invalid',-1])
def test_invalid_tick(tick):
    with pytest.raises(RiskBlocked):
        protective_prices(dict(C,tick_size=tick),D(200),65,LIMITS)

def test_same_risk_and_rounding():
    with pytest.raises(RiskBlocked):
        protective_prices(C,D('42.85'),65,LIMITS)
    for qty,p in [(65,'200'),(260,'42.85'),(130,'100')]:
        assert protective_prices(C,D(p),qty,LIMITS)==stop_limit_prices(D(p),D(10000),qty,D('.05'),D(18))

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
    with patch.object(orb,'quote',return_value=D('42.85')) as quote,patch('trading.strategy_risk.check_new_entry',return_value=LIMITS),patch.object(orb,'confirm') as buy:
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
    assert k.place_order.call_args.kwargs['trigger_price']==51.2
    with pytest.raises(RiskBlocked):
        orb.install_stop(k,C,65,D(153),LIMITS,Mock())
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
    if qty==65:
        assert result is False and ex.position is None
        j.reserve_entry.assert_not_called()
        engine.reject.assert_called_once()
        buy.assert_not_called()
        k.place_order.assert_not_called()
        assert j.event.call_args.kwargs['reason']=='invalid_protective_stop'
    else:
        assert result and ex.position['quantity']==qty
        assert k.place_order.call_args.kwargs['trigger_price']==5.55
        buy.assert_called_once()
        k.place_order.assert_called_once()

def test_noise_fill_changed_preserves_emergency_exit():
    k=broker()
    j,engine=Mock(),Mock(position='PE')
    ex=noise.Executor(k,[C],j,1,True)
    with patch('trading.strategy_risk.check_new_entry',return_value=LIMITS),patch.object(noise,'fresh_price',return_value=D(155)),patch.object(noise,'available_entry_funds',return_value=D(12000)),patch.object(noise,'confirmed_order',side_effect=[('buy',D(153)),('exit',D(152))]) as order:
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
