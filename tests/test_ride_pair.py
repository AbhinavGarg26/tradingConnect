from datetime import date,datetime,timedelta
from decimal import Decimal as D
from unittest.mock import Mock,patch
import pytest
import nifty_opening_ride_live as r

DAY=date(2026,12,22)
START=datetime.combine(DAY,r.time(9,15),r.IST)

def tick(sec,p,token=r.TOKEN):
    stamp=START+timedelta(seconds=sec)
    return dict(instrument_token=token,exchange_timestamp=stamp,last_trade_time=stamp,last_price=p)

def session(sign=-1,delay=False):
    side='CE' if sign==1 else 'PE'
    pair=r.PaperPair(DAY,(DAY,25010 if delay else 25100,24990 if delay else 24900))
    def send(sec,p,token=r.TOKEN):
        pair.update([tick(sec,p,token)],START+timedelta(seconds=sec),{42:dict(side=side,strike=25000,lot=65,symbol='TEST')})
    for i in range(16):send(i,25000+sign*(i-14) if i<15 else 25000)
    return pair,send

@pytest.mark.parametrize("sign",[-1,1])
@pytest.mark.parametrize("delay",[True,False])
def test_pair(sign,delay):
    pair,send=session(sign,delay)
    n=75 if delay else 15
    if delay:
        assert not pair.legs['paper_v3'].token
        send(n,25000)
    send(n,80,42)
    send(n+1,25000-sign*11)
    send(n+2,73,42)
    assert pair.snapshot()['paper_v3']['exit']=='73'
    assert pair.snapshot()['paper_v5']['status']=='open'
    for i in range(3,30):send(n+i,25000-sign*19)
    send(n+30,25000-sign*10)
    send(n+31,76,42)
    assert pair.done()
    send(n+32,25000)
    send(n+33,99,42)
    assert pair.snapshot()['paper_v5']['exit']=='76'
    assert all(v['entry']=='80' for v in pair.snapshot().values())

def test_tightening_preserves_profit():
    pair,send=session()
    send(15,80,42)
    for i in range(16,46):send(i,24955)
    assert pair.legs['paper_v5'].engine.stop==24975
    send(46,24975)
    send(47,95,42)
    assert pair.done() and pair.snapshot()['paper_v5']['reason']=='trail'

def test_missing_price_not_zero():
    pair,send=session()
    pair.expire(START+timedelta(seconds=19))
    assert pair.done() and all(x['status']=='unavailable' for x in pair.snapshot().values())

def test_paper_runner_shared_stream():
    broker,ws,journal=Mock(),Mock(),Mock()
    journal.mode='paper';journal.version=r.PairJournal.version
    broker.instruments.return_value=[dict(name="NIFTY",exchange="NFO",instrument_type=side,expiry=DAY,
        strike=25000+i*50,tradingsymbol=f"TEST{i}{side}",instrument_token=200+i*2+j,lot_size=65)
        for i in range(-4,5) for j,side in enumerate(("PE","CE"))]
    class Clock(datetime):
        sec=0
        @classmethod
        def now(cls,tz=None):return START+timedelta(seconds=cls.sec)
    def connect(threaded):
        ws.on_connect(ws,None)
        for i in range(16):
            Clock.sec=i
            ws.on_ticks(ws,[tick(i,25014-i if i<15 else 25000)])
            if i==14: ws.on_ticks(ws,[tick(i,90,201)])
        for i,p,t in [(15,80,200),(16,25011,r.TOKEN),(16,72,200),(17,25020,r.TOKEN),(18,68,200),(29,25000,r.TOKEN),(29,92,201),(30,25000,r.TOKEN)]:
            Clock.sec=i
            ws.on_ticks(ws,[tick(i,p,t)])
    ws.connect.side_effect=connect
    with patch('kiteconnect.KiteTicker',return_value=ws),patch.object(r,'datetime',Clock),patch.object(r,'previous_levels',return_value=(DAY,25100,24900)),patch('market.opening_quotes.Recorder.launch'),patch('market.opening_quotes.Event') as ev:
        ev.return_value.is_set.return_value=False
        r.run(broker,1,None,DAY,False,journal)
    assert len(broker.mock_calls)==1 and broker.instruments.called
    assert ws.subscribe.call_count==2 and ws.close.called
    data=journal.save_pair.call_args.args[0]
    assert set(data)=={'paper_v3','paper_v5','paper_v6a'}
    assert data['paper_v6a']['status']=='skipped'
    assert data['paper_v3']['exit']=='72' and data['paper_v5']['exit']=='68'
    journal.finish.assert_called_once_with('completed',None)

def test_v5_past_recorder_and_v3_exit():
    from market.opening_quotes import Recorder
    pair,send=session()
    send(15,90,42)
    send(16,25011)
    send(17,85,42)
    assert pair.legs['paper_v3'].deadline is None
    for i in range(18,1803):send(i,24980)
    rec=Recorder.__new__(Recorder)
    rec.tokens={r.TOKEN:{},42:{},43:{}}
    rec.retain=pair.legs['paper_v5'].token
    ws=Mock()
    rec.detach(ws)
    ws.unsubscribe.assert_called_once_with([43])
    for i in range(1803,1815):send(i,24950)
    send(1815,24980)
    send(1816,111,42)
    assert pair.done() and pair.snapshot()['paper_v5']['exit']=='111'
    assert pair.snapshot()['paper_v3']['exit']=='85'

def test_no_setup_no_legs():
    pair=r.PaperPair(DAY,None)
    for n in range(16):
        pair.update([tick(n,25000)],START+timedelta(seconds=n),{})
    assert pair.done() and not pair.legs
    assert all(v['status']=='skipped' for v in pair.snapshot().values())

def test_journal_ownership_and_copy():
    from contextlib import nullcontext
    from types import SimpleNamespace
    journal=r.PairJournal.__new__(r.PairJournal)
    journal.run_id=5
    journal.user_id=1
    row=SimpleNamespace(mode='live',user_id=1,strategy_key=r.KEY,strategy_version=journal.version,status='running',configuration={'session_date':str(DAY)})
    db=Mock()
    db.get.return_value=row
    journal.factory=lambda:nullcontext(db)
    with pytest.raises(RuntimeError):journal.save_pair({})
    row.mode='paper'
    pair,send=session()
    send(15,80,42)
    journal.save_pair(pair.snapshot())
    assert row.configuration['paper_v5']['entry']=='80'
    assert row.configuration['session_date']==str(DAY)

@pytest.mark.parametrize('sign',[-1,1])
@pytest.mark.parametrize('opposite',[99,100,None])
def test_trio(sign,opposite):
    pair=r.PaperTrio(DAY,(DAY,25100,24900))
    side='PE' if sign==-1 else 'CE'
    contracts={k:dict(side=side if k!=44 else ('CE' if sign==-1 else 'PE'),
                      strike=25000 if k==42 else 25000+50*sign,lot=65,symbol=str(k))
               for k in [42,43,44]}
    def send(i,p,k=r.TOKEN):
        pair.update([tick(i,p,k)],START+timedelta(seconds=i),contracts)
    for i in range(15):send(i,25000+sign*(i-14))
    send(14,100,44)
    send(15,25000)
    send(15,85,42)
    for i in range(16,30):send(i,25000+sign*30)
    if opposite:send(29,opposite,44)
    send(30,50,44)  # next interval cannot affect decision
    send(30,25000+sign*24)
    v=pair.snapshot()['paper_v6a']
    if opposite!=99:
        assert v['status']==('skipped' if opposite else 'unavailable')
        return
    send(30,70,43)
    assert pair.retained()=={42,43}
    send(31,25000+sign*3)
    send(32,60,43)
    v=pair.snapshot()['paper_v6a']
    assert v['status']=='closed' and v['entry']=='70' and v['exit']=='60'
    assert v['symbol']=='43' and v['second_close']=='99'
    assert pair.retained()=={42}
    from market.opening_quotes import Recorder
    rec=Recorder.__new__(Recorder)
    rec.tokens={r.TOKEN:{},**contracts}
    rec.retain=frozenset([42,43])
    ws=Mock()
    rec.detach(ws)
    ws.unsubscribe.assert_called_once_with([44])
