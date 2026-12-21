from datetime import date, timedelta
from unittest.mock import Mock
from market.opening_quotes import Recorder, SPOT

DAY = date(2026,12,21)


def create():
    master = [dict(name="NIFTY",exchange="NFO",instrument_type=side,expiry=DAY+timedelta(days=d),
                   strike=25000+i*50,tradingsymbol=f"{i}{side}",instrument_token=100+d*100+i*2+j,lot_size=65)
              for d in (1,8) for i in range(-4,5) for j,side in enumerate(("PE","CE"))]
    return Recorder(master, DAY, None)


def test_fixed_selection_bars():
    r=create()
    ws=Mock()
    t=r.start
    first=dict(exchange_timestamp=t,instrument_token=SPOT,last_price=25025)
    r.receive(ws,[first],t)
    r.receive(ws,[dict(first,last_price=25100)],t)
    assert r.atm==25000 and len(r.tokens)==11 and ws.subscribe.call_count==1
    assert SPOT not in ws.subscribe.call_args.args[0]
    for sec,price in [(1,100),(5,120),(10,95),(14,110),(15,119),(1800,103)]:
        stamp=t+timedelta(seconds=sec)
        r.add(stamp,dict(exchange_timestamp=stamp,instrument_token=200,last_price=price,
              depth=dict(buy=[dict(price=price-1)],sell=[dict(price=price+1)])))
    rows=r.batch()
    assert len(rows)==44
    a,b,c,d=[row for row in rows if row["instrument_token"]==200]
    assert [a[x] for x in ("open","high","low","close","bid","ask","quality")]==[100,120,95,110,109,111,"ok"]
    assert b["quality"]=="partial" and c["quality"]=="missing" and "close" not in d
    r.receive(ws,[],r.end+timedelta(seconds=2))
    assert ws.unsubscribe.call_args.args[0]==ws.subscribe.call_args.args[0]


def test_backpressure_and_stale():
    r=create()
    ws=Mock()
    t=r.start
    tick=dict(exchange_timestamp=t,instrument_token=SPOT,last_price=25000)
    r.receive(ws,[tick],t+timedelta(seconds=4))
    assert not r.tokens
    for i in range(514):
        r.receive(ws,[tick],t)
    assert r.queue.qsize()==512 and r.drops==2
    r.add(t+timedelta(seconds=3),tick)
    assert (0,SPOT) in r.late and r.render(0,SPOT)["quality"] != "ok"
    assert sum(len(r.batch()) for _ in range(30))==1320


def test_delayed_research_only_and_correct_minute():
    from nifty_opening_drive_paper import fresh_tick
    from contextlib import nullcontext
    import json
    r=create()
    r.tokens={SPOT:dict(symbol="NIFTY 50",side="SPOT")}
    r.atm=25000
    db=Mock()
    r.factory=lambda:nullcontext(db)
    r.flush(r.batch())
    for sec in (14,0,7):
        t=r.start+timedelta(seconds=sec)
        tick=dict(exchange_timestamp=t,instrument_token=SPOT,last_price=25000+sec)
        now=r.start+timedelta(minutes=7)
        assert fresh_tick(tick,now) is None
        r.add(now,tick)
    r.flush(r.batch())
    rows=json.loads(db.execute.call_args.args[1]['rows'])
    assert len(rows)==5
    first=rows[0]
    assert first['quality']=='late' and first['updates']==3
    assert first['open']==25000 and first['close']==25014
    assert first['low']==25000 and first['high']==25014
    assert all(x['quality']=='missing' for x in rows[1:])


def test_write_retry_without_making_up_bars():
    from contextlib import nullcontext
    r=create()
    r.tokens={SPOT:dict(symbol='NIFTY 50',side='SPOT')}
    r.atm=25000
    db=Mock()
    r.factory=lambda:nullcontext(db)
    db.execute.side_effect=[None,RuntimeError("timeout"),None,None]
    r.flush(r.batch())
    assert len(r.pending)==4 and not r.saved
    r.flush(r.batch())
    assert not r.pending and r.saved==8 and not r.rows


def test_replay_all_120_intervals_with_six_minute_backlog():
    r=create()
    r.atm=25000
    from market.opening_quotes import select
    _,r.tokens=select(r.pairs,25000)
    for i in range(120):
        for offset in (0,14):
            stamp=r.start+timedelta(seconds=i*15+offset)
            received=max(stamp,r.start+timedelta(seconds=1650)) if 84<=i<110 else stamp
            for token in r.tokens:
                r.add(received,dict(exchange_timestamp=stamp,instrument_token=token,last_price=100,
                      depth={"buy":[{"price":99}],"sell":[{"price":101}]}))
        if i%4==3:r.batch()
    assert len(r.rows)==1320
    assert len(r.late)==26*11
    assert all(r.render(*key)['quality']=='late' for key in r.late)
