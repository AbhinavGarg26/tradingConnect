"""Matched frozen rules. Older sample uses observed seconds then minute bars at 10."""
import csv,json
from decimal import Decimal as D
from datetime import time,datetime,timedelta
from pathlib import Path
from collections import defaultdict
from backtest.nifty_opening_timing import checked_ticks,read_ticks,regular_session_closed
from nifty_opening_ride_live import Ride,IST
from strategies.nifty_opening_drive import Window,OPENING_TRAIL

ROOT=Path("outputs/nifty-option-pnl")

def older():
    raw=defaultdict(dict)
    with open("outputs/fixed-profit-36-100/nifty_minute_source.csv") as f:
        for line in f:
            if not '2022-07' <= line[:7] <= '2022-12':continue
            stamp,*p=line.split(',')
            raw[stamp[:10]][stamp[11:16]]=tuple(map(D,p))
    days=sorted(raw)
    result=[]; valid=0
    for path in sorted(Path("outputs/nifty-opening-trail/control-2022").glob('*.csv')):
        try:
            with path.open() as f: day,ticks=checked_ticks(list(read_ticks(f)),cutoff=time(10))
        except ValueError: continue
        if regular_session_closed(day):continue
        valid+=1
        start=datetime.combine(day,time(9,15),IST)
        quotes=[p for t,p in ticks if t<start+timedelta(seconds=15)]
        bar=Window(quotes[0],max(quotes),min(quotes),quotes[-1])
        s=OPENING_TRAIL.direction(bar)
        if not s:continue
        d=str(day)
        prev=days[days.index(d)-1]
        if len(raw[prev])!=375 or len(raw[d])!=375:
            print('incomplete',d,prev,len(raw[d]),len(raw[prev]));continue
        level=(max(p[1] for p in raw[prev].values()) if s>0 else min(p[2] for p in raw[prev].values()))
        room=s*(level-bar.close)
        wick=(bar.high-bar.close if s>0 else bar.close-bar.low)/(bar.high-bar.low)
        def play(wait):
            r=Ride(day)
            for t,p in ticks:
                if t>=start+timedelta(minutes=45):break
                if t<start+timedelta(seconds=wait):continue
                if not r.position:
                    assert (t-start).total_seconds()<=wait+2
                    r.position='CE' if s>0 else 'PE'
                    r.sign=s;r.entry=p;r.stop=p-10*s;r.bucket=wait//15
                elif r.tick(t,p):return s*(p-r.entry)-2
            for m in range(316):
                stamp=start+timedelta(minutes=45+m)
                o,h,l,c=raw[d][(stamp-timedelta(minutes=330)).strftime('%H:%M')]
                for j,p in enumerate((o,h,l,c)):
                    if r.tick(stamp+timedelta(seconds=j),p):
                        return s*((r.stop if j else p)-r.entry)-2
            raise ValueError(d)
        net=play(15)
        result.append(dict(day=d,index=net,late_index=play(75) if abs(room)<=15 else net,
                           wick_ok=wick<=D('.25'),room_ok=not 0<=room<=40,room=room))
    print("usable",valid)
    return result

def summary(rows):
    data={}
    for mode in ('V1','Wick','Level','V2','V3'):
        pnl=[];cash=[];stress=[];delay=[]
        for r in rows:
            if mode in ('V2','V3','Wick') and str(r['wick_ok'])=='False':continue
            if mode in ('V2','Level') and str(r['room_ok'])=='False':continue
            late=mode=='V3' and abs(D(r['room']))<=15
            if late:delay.append([r['day'],str(r['index']),str(r['late_index'])])
            pnl.append(D(r['late_index' if late else 'index']))
            if r.get('original'):
                cash.append(D(r['delayed' if late else 'original']))
                stress.append(D(r['delayed2' if late else 'original2']))
        eq=peak=dd=streak=worst=0
        for p in pnl:
            eq+=p;peak=max(peak,eq);dd=max(dd,peak-eq)
            streak=streak+1 if p<0 else 0;worst=max(worst,streak)
        data[mode]=dict(trades=len(pnl),wins=sum(p>0 for p in pnl),net=eq,drawdown=dd,
            worst_streak=worst,without_best_three=sum(sorted(pnl)[:-3]),doubled_cost=eq-2*len(pnl),
            option_net=sum(cash) if cash else None,higher_slip=sum(stress) if cash else None,without_top_two=sum(sorted(cash)[:-2]) if cash else None,delayed=delay)
        print(mode,*list(data[mode].values()))
    return data

if __name__=='__main__':
    with (ROOT/'opening_filters.csv').open() as f:recent=list(csv.DictReader(f))
    old=older()
    out={'2026':summary(recent),'2022':summary(old)}
    (ROOT/'ride_review.json').write_text(json.dumps(out,default=str,indent=2))
