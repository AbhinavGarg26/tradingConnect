"""Offline paired comparison. Use 09:16:15 fills for completed minute signals."""
import csv,json
from datetime import timedelta
from pathlib import Path
from decimal import Decimal as D
from backtest.nifty_opening_ride import simulate,read_prices,load_quarters,OPENING_TRAIL,regular_session_closed,price_trade,settle

root=Path('outputs/nifty-option-pnl')
def read(name):
    with (root/name).open() as f:
        return list(csv.DictReader(f))
def main():
    base={r['day']:r for r in read('ride.csv') if r['plan']=='late15floor25'}
    levels={r['day']:r for r in read('levels.csv')}
    breadth=json.loads((root/'breadth.json').read_text())
    bars=load_quarters(Path('outputs/nifty-opening-trail/data').glob('*.csv'),cutoff=OPENING_TRAIL.cutoff)
    late=read_prices(root/'late_spot.csv',False)
    spots=read_prices(root/'project_minutes.csv',False)
    spots.update(late)
    opts=read_prices(root/'project_options.csv',True)
    opts.update(read_prices(root/'late_options.csv',True))
    def net(t,slip=1):
        p=price_trade(t,opts,spots)
        return settle(p['entry_mark'],p['exit_mark'],p['quantity'],D(slip),p['tick'])['net']
    data=[]
    for date,b in sorted(bars.items()):
        day=str(date)
        if day not in base:continue
        t=simulate(day,b,late,lock=15,protect=25,tight=40)
        assert t.net==D(base[day]['index_net'])
        s=1 if t.side=='CE' else -1
        prev=date-timedelta(days=1)
        while regular_session_closed(prev):prev-=timedelta(days=1)
        p=levels[max(d for d in levels if d<day)]
        assert p['day']>=str(prev)
        x=b[0]
        wick=(x.high-x.close if s>0 else x.close-x.low)/(x.high-x.low)
        gap=x.open-D(p['close'])
        room=s*(D(p['high' if s>0 else 'low'])-x.close)
        row=dict(day=day,side=t.side,wick_pct=round(wick*100,2),gap=gap,room=room,index=t.net,
                 wick_ok=wick<=D('.25'),gap_ok=gap*s>0,room_ok=not 0<=room<=40,
                 breakout=room<0,body=abs(x.close-x.open))
        if abs(room)<=50:
            row["late_index"]=simulate(day,b,late,lock=15,protect=25,tight=40,entry_bar=5).net
        data.append(row)
        if not base[day]['buy']:continue
        assert net(t)==D(base[day]['option_net'])
        strike=price_trade(t,opts,spots)['strike']
        def change(side):
            r=opts[day,'09:15',side,strike]
            return r['close']-r['open']
        support=sum(s*(v[day][1]-v[day][0])>0 for v in breadth.values())
        delay=simulate(day,b,late,lock=15,protect=25,tight=40,entry_bar=5)
        row.update(original=net(t),selected=change(t.side),opposite=change('CE' if s<0 else 'PE'),
                   support=support,delayed=net(delay),delayed_strike=price_trade(delay,opts,spots)['strike'],
                   original2=net(t,2),delayed2=net(delay,2))
        print(day,*[row[k] for k in ('wick_pct','gap','room','selected','opposite','support','delayed')])
    recent=[r for r in data if 'original' in r]
    assert len(recent)==9 and len(data)==31 and len(breadth)==10
    with (root/'opening_filters.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for row in data for k in row)));w.writeheader();w.writerows(data)
    for name,rule in [('base',lambda r:True),('wick',lambda r:r['wick_ok']),('gap',lambda r:r['gap_ok']),('room',lambda r:r['room_ok']),('breakout',lambda r:r['breakout']),('wick+room',lambda r:r['wick_ok'] and r['room_ok']),('wick+gap',lambda r:r['wick_ok'] and r['gap_ok'])]:
        a=[r for r in data if rule(r)]
        print(name,len(a),sum(r['index'] for r in a),sum(r['index'] for r in a if 'original' not in r),sum(r.get('original',0) for r in a),[r['day'][5:] for r in recent if not rule(r)])
    for name,fn in [('wait',lambda r:True),('selected',lambda r:r['selected']>0),('opposite',lambda r:r['opposite']<0),('both',lambda r:r['selected']>0>r['opposite']),('breadth',lambda r:r['support']>=6),('all',lambda r:r['support']>=6 and r['selected']>0>r['opposite'])]:
        a=[r for r in recent if fn(r)]
        print(name,len(a),sum(r['delayed'] for r in a),sum(r['delayed']>0 for r in a))
    for band in (10,15,20,25,30,40,50):
        kept=[r for r in data if r["wick_ok"]]
        def pick(r,a,b):
            return r[b] if abs(r["room"])<=band else r[a]
        print("delay",band,sum(pick(r,'index','late_index') for r in kept if "original" not in r),
              sum(pick(r,'original','delayed') for r in kept if "original" in r),
              sum(pick(r,'original2','delayed2') for r in kept if "original" in r))
    for threshold in [20,22,25,28,30]:
        a=[r for r in data if r['wick_pct']<=threshold]
        print(threshold,sum(r.get('original',0) for r in a),sum(r['index'] for r in a if 'original' not in r),sum(r.get('original2',0) for r in a))
if __name__=='__main__':main()
