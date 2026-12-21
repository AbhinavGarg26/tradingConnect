"""Offline study only. Run from repo root with python -m backtest.ride_v5."""
from backtest.nifty_opening_ride import (Path, D, csv, clock, load_quarters,
    OPENING_TRAIL, Observation, read_prices, price_trade, settle, Window)
from datetime import datetime, time, timedelta
from backtest.nifty_opening_timing import read_ticks, checked_ticks, regular_session_closed
from strategies.nifty_opening_drive import IST

root=Path('outputs/nifty-option-pnl')
out=Path('outputs/ride-v5')
special='2026-12-21'

def read(p):
    with p.open() as f:
        return list(csv.DictReader(f))

def write(name,rows):
    with (out/name).open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        w.writeheader()
        w.writerows(rows)

def window(r):
    return Window(*(D(r[k]) for k in ('open','high','low','close')))

def leg(day,b,s,n,stop,late,seconds):
    entry=b[n].open
    floor,peak=-D(stop),D(0)
    for i in range(n,1441):
        if i>180 and i%4: continue
        bar=b[i] if i<180 else window(late[day,clock(i)[:5]])
        if seconds and (i-n)*15>=seconds: floor=max(floor,D(-10))
        at=s*(bar.open-entry)
        if i==1440 or (i==180 and at<=0):
            x,reason=bar.open,'time'
            break
        if i==180: floor=max(floor,at-15)
        if s*((bar.low if s>0 else bar.high)-entry)<=floor:
            x,reason=entry+s*min(at,floor),'stop' if floor<0 else 'trail'
            break
        peak=max(peak,s*((bar.high if s>0 else bar.low)-entry))
        if peak>=40: floor=max(floor,D(25))
        if peak>=50: floor=max(floor,peak-40)
    return Observation(day,'impulse',15*n,'CE' if s>0 else 'PE',clock(n),entry,clock(i),x,reason,s*(x-entry)),i

def replay(day,b,late,stop,retry,n,seconds):
    s=OPENING_TRAIL.direction(b[0])
    assert s
    first,i=leg(day,b,s,n,stop,late,seconds)
    trades=[first]
    if retry and first.reason=='stop':
        extreme=b[0].high if s>0 else b[0].low
        # Ignore the exit bar. Require a fresh completed close beyond the range.
        for j in range(i+1,20):
            if s*(b[j].close-extreme)>0:
                trades.append(leg(day,b,s,j+1,stop,late,seconds)[0])
                break
    return trades

def prices(t,quotes,options,spots):
    if t.day!=special:
        p=price_trade(t,options,spots)
        return p['entry_mark'],p['exit_mark'],p['symbol'],p['exit_low'],p['exit_high']
    strike=(t.entry+D('24.999'))//50*50
    a=quotes[t.entry_time,strike]
    z=quotes[t.exit_time,strike]
    assert a['quality']==z['quality']=='ok' and a['symbol']==z['symbol'] and int(a['lot'])==65
    buy=D('77.70') if t.seconds==15 else D(a['open'])
    lo,hi=D(z['low']),D(z['high'])
    # Known paper exit only when the original 10-point stop fired.
    if t.seconds==15 and t.gross==-10 and t.exit_time=='09:15:15':
        return buy,D(71),a['symbol'],D(71),D(71)
    return buy,D(z['close']),a['symbol'],lo,hi

def add_controls(days,bars,late):
    raw={}
    with open("outputs/fixed-profit-36-100/nifty_minute_source.csv") as f:
        for line in f:
            if not '2022-07' <= line[:7] <= '2022-12':continue
            stamp,*p=line.split(',')
            raw.setdefault(stamp[:10],{})[stamp[11:16]]=tuple(map(D,p))
    for path in sorted(Path("outputs/nifty-opening-trail/control-2022").glob('*.csv')):
        try:
            with path.open() as f: day,ticks=checked_ticks(list(read_ticks(f)),cutoff=time(10))
        except ValueError:continue
        if regular_session_closed(day):continue
        d=str(day);prev=max(x for x in raw if x<d)
        if len(raw[prev])!=375 or len(raw[d])!=375:continue
        start=datetime.combine(day,time(9,15),IST)
        groups=[[] for _ in range(180)]
        for t,p in ticks:
            i=int((t-start).total_seconds())//15
            if 0<=i<180:groups[i].append(p)
        if not all(groups):continue
        bars[d]=[Window(g[0],max(g),min(g),g[-1]) for g in groups]
        x=bars[d][0];sign=OPENING_TRAIL.direction(x)
        if not sign:continue
        level=max(a[1] for a in raw[prev].values()) if sign>0 else min(a[2] for a in raw[prev].values())
        wick=(x.high-x.close if sign>0 else x.close-x.low)/(x.high-x.low)
        days.append(dict(day=d,room=sign*(level-x.close),wick_ok=str(wick<=D('.25')),original='',side='CE' if sign>0 else 'PE'))
        for tm,v in raw[d].items():
            local=datetime.fromisoformat(d+' '+tm)+timedelta(minutes=330)
            late[d,local.strftime('%H:%M')]=dict(zip(('open','high','low','close'),v))

def main():
    bars={str(d):b for d,b in load_quarters(Path('outputs/nifty-opening-trail/data').glob('*.csv'),cutoff=OPENING_TRAIL.cutoff).items()}
    rows=read(out/'quotes.csv')
    spot=[r for r in rows if r['side']=='SPOT']
    assert len(spot)==120 and all(r['clock']==clock(i) for i,r in enumerate(spot))
    bars[special]=[window(r) if r['quality']=='ok' else None for r in spot]
    quotes={(r['clock'],D(r['strike'])):r for r in rows if r['side']=='PE'}
    opts=read_prices(root/'project_options.csv',True)
    opts.update(read_prices(root/'late_options.csv',True))
    late=read_prices(root/'late_spot.csv',False)
    spots=read_prices(root/'project_minutes.csv',False)
    spots.update(late)
    days=read(root/'opening_filters.csv')+[dict(day=special,room='118.65',wick_ok='True',original='-623.74',side='PE')]
    results=[]; ledger=[]; scores=[]
    plans=[('V1',10,False),('V2',10,False),('V3',10,False),('V4',10,False)]
    plans += [(f'V5-{base}-{stop}'+('-R' if retry else ''),stop,retry) for base in ('wick','delay') for stop in (10,15,20,25,30) for retry in (False,True)]
    plans += [(f'V5-delay-{stop}-T{secs}'+('-R' if retry else ''),stop,retry) for secs in (30,60) for stop in (15,20,25,30) for retry in (False,True)]
    plans += [(f'V5-delay-{stop}-T30',stop,False) for stop in (18,19,21,22)]
    add_controls(days,bars,late)
    for name,stop,retry in plans:
        secs=30 if '-T30' in name else 60 if '-T60' in name else 0
        group=[]
        for d in days:
            day=d['day']; room=D(d['room']); b=bars[day]
            skip=(name!='V1' and d['wick_ok']=='False') or (name=='V2' and 0<=room<=40)
            n=5 if (name=='V3' or 'delay' in name) and abs(room)<=15 else 1
            trades=[] if skip else replay(day,b,late,stop,retry,n,secs)
            row=dict(day=day,plan=name,side=d['side'],trades=len(trades),points=sum(t.net for t in trades),
                     source='15s option' if day==special else '1m estimate' if d['original'] else 'spot only')
            if d['original']:
                row.update(net=D(0),stress=D(0),exit_low_net=D(0),exit_high_net=D(0))
                for j,t in enumerate(trades):
                    buy,sell,sym,lo,hi=prices(t,quotes,opts,spots)
                    def cash(x,slip=1):return settle(buy,x,65,D(slip),D('.05'))
                    v=cash(sell)
                    row['net']+=v['net'];row['stress']+=cash(sell,2)['net']
                    row['exit_low_net']+=cash(lo)['net'];row['exit_high_net']+=cash(hi)['net']
                    ledger.append(dict(day=day,plan=name,leg=j+1,symbol=sym,start=t.entry_time,exit_bar=t.exit_time,reason=t.reason,
                                       spot_in=t.entry,spot_out=t.exit,entry_mark=buy,exit_mark=sell,**v))
                if name=='V1':assert row['net']==D(d['original']),(day,row)
                if name=='V3' and n==5 and trades:assert row['net']==D(d['delayed'])
            results.append(row);group.append(row)
        priced=[r for r in group if 'net' in r]
        pnl=[r['net'] for r in priced]
        eq=peak=dd=0
        for v in pnl:
            eq+=v;peak=max(peak,eq);dd=max(dd,peak-eq)
        scores.append(dict(plan=name,prior9=sum(pnl[:-1]),dec21=pnl[-1],combined=sum(pnl),wins=sum(x>0 for x in pnl),
            losses=sum(x<0 for x in pnl),attempts=sum(r['trades'] for r in priced),worst=min(pnl),drawdown=dd,
            double_slip=sum(r['stress'] for r in priced),without_best_two=sum(sorted(pnl)[:-2]),
            older22_points=sum(r['points'] for r in group if 'net' not in r and r['day'].startswith('2026')),
            control2022_points=sum(r['points'] for r in group if r['day'].startswith('2022'))))
    write('scores.csv',scores);write('daily.csv',results);write('trades.csv',ledger)
    write('comparison.csv',[dict(day=d['day'],**{r['plan']:r['net'] for r in results if r['day']==d['day']}) for d in days if d['original']])

if __name__=='__main__':main()
