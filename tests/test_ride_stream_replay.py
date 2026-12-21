"""Offline integration replay, no Kite connections or broker actions."""
from datetime import datetime, date, timedelta
from decimal import Decimal
from unittest.mock import Mock, patch
from types import SimpleNamespace
from queue import SimpleQueue
import nifty_opening_ride_live as ride
import nifty_noise_area_live as base
from market.opening_quotes import Recorder


def replay(outside=False, factory=None):
    day=date(2026,12,21)
    start=datetime.combine(day,ride.time(9,15),ride.IST)
    class Clock(datetime):
        sec=0
        @classmethod
        def now(cls,tz=None):
            return cls.fromtimestamp(start.timestamp()+cls.sec,tz)
    master=[dict(name="NIFTY",exchange="NFO",instrument_type=side,expiry=day+timedelta(days=1),
                 strike=25000+i*50,tradingsymbol=f"TEST{i}{side}",instrument_token=200+i*2+j,lot_size=65)
            for i in range(-4,5) for j,side in enumerate(("PE","CE"))]
    broker=Mock()
    broker.instruments.return_value=master
    prices=iter([213.15,208.15])
    broker.quote.side_effect=lambda symbols:{symbols[0]:dict(timestamp=Clock.now(ride.IST),last_price=next(prices))}
    ws=Mock()
    ws.MODE_FULL="full"
    journal=ride.RideJournal(factory,975447485,day,False) if factory else Mock()
    queue=SimpleQueue()
    token=208 if outside else 200
    delayed_spot=25200 if outside else 25000
    def send(sec,price,tid=ride.TOKEN,age=0):
        Clock.sec=sec
        t=Clock.now(ride.IST)
        ws.on_ticks(ws,[dict(instrument_token=tid,last_price=price,exchange_timestamp=t,
                             last_trade_time=t-timedelta(seconds=age))])
    def get(timeout):
        i=Clock.sec
        send(i,25020-min(i,14) if i<15 else 25006 if i==15 else 25016)
        Clock.sec+=1
        return queue.get_nowait()
    def sleep(_):
        if Clock.sec>1805:return
        assert journal.shadow["decision"]=="level"
        if not factory:journal.exit_filled.assert_called_once_with(None,Decimal("208.15"))
        send(75,delayed_spot)
        send(75,999,token,age=10)
        send(76,101,token)
        for i in range(77,1804):send(i,delayed_spot)
        assert ws.unsubscribe.called and token not in ws.unsubscribe.call_args.args[0]
        send(1804,delayed_spot+10)
        send(1805,110,token)
        Clock.sec=1806
    writes=[]
    def save(f,j,data):
        if data["status"]=="closed" and None not in writes:
            writes.append(None)
            raise RuntimeError("simulated transient write error")
        writes.append(data)
        if factory:original(f,j,data)
    original=ride.save_shadow
    with patch.object(ride,"datetime",Clock),patch.object(base,"datetime",Clock),          patch.object(ride,"timer",SimpleNamespace(sleep=sleep)),patch.object(ride,"save_shadow",save),          patch.object(ride,"previous_levels",return_value=(date(2026,12,18),25100,25000)),          patch.object(ride,"SimpleQueue",return_value=SimpleNamespace(put=queue.put,get=get)),          patch.object(Recorder,"launch",lambda self:None),patch("kiteconnect.KiteTicker",return_value=ws):
        ride.legacy_run(broker,975447485,factory,day,False,journal)
    assert broker.quote.call_count==2 and not broker.place_order.called
    assert writes[-1]["status"]=="closed" and writes[-1]["entry"]=="101" and writes[-1]["exit"]=="110"
    assert writes[-1]["symbol"]==("TEST4PE" if outside else "TEST0PE")
    assert ws.close.called
    return journal,writes[-1]


def test_early_exit():
    replay()


def test_outside_opening_range():
    replay(True)
