from datetime import date, timedelta
from decimal import Decimal as D
import pytest
from nifty_opening_ride_live import Ride, RideExecutor, KEY
from deploy.strategy_unit_control import command_for


@pytest.mark.parametrize('s',[1,-1])
def test_ride(s):
    r=Ride(date(2026,12,2))
    def tick(sec,change):
        return r.tick(r.opening.start+timedelta(seconds=sec),D(25000+s*change))
    for sec in range(15):
        tick(sec,sec-14)
    assert tick(15,0).action==('BUY_CE' if s==1 else 'BUY_PE')
    r.confirm_entry()
    tick(20,40)
    assert r.stop==25000-10*s
    tick(30,37)
    assert r.stop==25000+25*s
    tick(45,140)
    tick(60,132)
    assert r.stop==25000+100*s
    tick(2700,130)
    assert r.stop==25000+115*s
    tick(2715,180)
    tick(2730,155)
    assert r.stop==25000+115*s
    assert tick(2760,135).reason=='trail'
    assert r.stop==25000+140*s


def test_control():
    assert '--live' not in command_for(KEY,'paper',1,'/x')
    assert command_for(KEY,'live',1,'/x').endswith(' --live')
    assert RideExecutor.key==KEY and RideExecutor.single_lot


def test_quote_only_paper_roundtrip():
    from unittest.mock import Mock
    from datetime import datetime
    from nifty_opening_ride_live import PaperQuotes, IST, NoiseSignal
    now=datetime.now(IST)
    broker, journal, engine=Mock(), Mock(), Mock()
    broker.quote.side_effect=[{"NFO:TEST":dict(last_price=p,timestamp=now)} for p in (213.15,208.15)]
    quotes=PaperQuotes(broker,journal)
    contract=dict(name="NIFTY",instrument_type="PE",expiry=now.date(),strike=25800,
                  lot_size=65,tradingsymbol="TEST")
    executor=RideExecutor(quotes,[contract],journal,1,False)
    executor.enter(NoiseSignal("BUY_PE",now,D(25800),"opening"),engine)
    executor.exit(NoiseSignal("EXIT_PE",now,D(25810),"stop"),engine)
    journal.entry_filled.assert_called_once_with(None,D("213.15"))
    journal.exit_filled.assert_called_once_with(None,D("208.15"))
    assert journal.event.call_count==2 and not hasattr(quotes,"place_order")
    assert [m[0] for m in broker.mock_calls]==["quote","quote"]
    broker.quote.side_effect=None
    broker.quote.return_value={"NFO:TEST":dict(last_price=100,timestamp=now-timedelta(seconds=20))}
    with pytest.raises(RuntimeError,match="Stale"):
        quotes.quote(["NFO:TEST"])


@pytest.mark.parametrize('side',['CE','PE'])
def test_shadow_boundaries(side):
    from nifty_opening_ride_live import shadow_v2
    from strategies.nifty_opening_drive import Window
    def check(wick, room):
        close = D(1000)
        high = close + (wick if side=='CE' else 40-wick)
        low = high-40
        prior = None if room is None else (date(2026,12,18),close+room,close-100) if side=='CE' else (date(2026,12,18),close+100,close-room)
        return shadow_v2(Window(low if side=='CE' else high,high,low,close),side,prior)['decision']
    assert check(10,41)=='accept'
    assert check(11,41)=='wick'
    assert check(10,40)=='level'
    assert check(10,0)=='level'
    assert check(10,-1)=='accept'
    assert check(10,None)=='unavailable'


@pytest.mark.parametrize("side,stop",[("PE",25010),("CE",24990)])
def test_delayed_paper(side,stop):
    from nifty_opening_ride_live import DelayedPaper, TOKEN
    d=DelayedPaper(date(2026,12,21),side)
    def send(sec,token,price):
        t=d.due+timedelta(seconds=sec)
        d.update([dict(exchange_timestamp=t,instrument_token=token,last_price=price)], t,
                 {21:dict(side=side,strike=25000,lot=65,symbol='TEST')})
    send(-1,TOKEN,25000)
    assert d.token is None
    send(0,TOKEN,25000)
    send(1,21,105)
    assert d.data["status"]=="open"
    send(2,TOKEN,stop)
    send(3,21,100)
    assert d.data['status']=='closed' and d.data['exit']=='100' and d.data['entry']=='105'
    assert d.deadline is None


def test_unrecorded_delayed_strike():
    from nifty_opening_ride_live import DelayedPaper, TOKEN
    d=DelayedPaper(date(2026,12,21),"PE")
    d.update([dict(exchange_timestamp=d.due,instrument_token=TOKEN,last_price=25000)],d.due,{})
    assert d.data['status']=='unavailable'
