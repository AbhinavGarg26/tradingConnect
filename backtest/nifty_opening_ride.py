"""Offline replay. Stop changes apply only to subsequent bars."""
from backtest.nifty_opening_reversal import (Path, D, csv, clock, load_quarters,
    OPENING_TRAIL, Observation, read_prices, regular_session_closed, price_trade, settle)
from strategies.nifty_opening_drive import Window


def simulate(day,b,late,gap=40,tight=15,lock=None,confirm=False,protect=0,entry_bar=1):
    s=OPENING_TRAIL.direction(b[0])
    if not s:
        return
    n=entry_bar
    if confirm:
        if s*(b[1].close-b[0].close)<=0:
            return
        n=2
    e=b[n].open
    floor=D(-10)
    peak=D(0)
    for i in range(n,1441,1):
        if i>180 and i%4:
            continue
        stamp=clock(i)
        bar=b[i] if i<180 else Window(*(late[day,stamp[:5]][k] for k in ('open','high','low','close')))
        at=s*(bar.open-e)
        if i==180:
            if lock is None or at<=0:
                x,reason=bar.open,'time'
                break
            floor=max(floor,at-lock)
        if i==1440:
            x,reason=bar.open,'time'
            break
        if s*((bar.low if s>0 else bar.high)-e)<=floor:
            x,reason=e+s*min(at,floor),'stop' if floor<0 else 'trail'
            break
        peak=max(peak,s*((bar.high if s>0 else bar.low)-e))
        if peak>=50:
            floor=max(floor,D(0),peak-(tight if peak>=125 else gap))
        if protect and peak>=40:
            floor=max(floor,D(protect))
    return Observation(day,'impulse',15*n,'CE' if s>0 else 'PE',clock(n),e,stamp,x,reason,s*(x-e))


def main():
    root=Path('outputs/nifty-option-pnl')
    spots=read_prices(root/'project_minutes.csv',False)
    late=read_prices(root/'late_spot.csv',False)
    spots.update(late)
    opts=read_prices(root/'project_options.csv',True)
    opts.update(read_prices(root/'late_options.csv',True))
    bars=load_quarters(Path('outputs/nifty-opening-trail/data').glob('*.csv'),cutoff=OPENING_TRAIL.cutoff)
    plans={'original':{},'exact':dict(lock=0),'buffer15':dict(lock=15),
           'wide':dict(lock=15,gap=50,tight=40),'wideExact':dict(lock=0,gap=50,tight=40),
           'confirm':dict(confirm=True,lock=15),'protect':dict(protect=20,lock=15),
           'wideProtect':dict(protect=20,lock=15,gap=50,tight=40)}
    for buffer in (0,10,15,20):
        for floor in (0,20,25):
            plans[f"late{buffer}floor{floor}"]=dict(lock=buffer,tight=40,protect=floor)
    with (root/'ride.csv').open('w') as f:
        w=csv.writer(f)
        w.writerow('plan day side entry exit index_net buy sell charges option_net'.split())
        for name,kw in plans.items():
            points=[]
            cash={}
            for date,b in sorted(bars.items()):
                if regular_session_closed(date):
                    continue
                day=str(date)
                t=simulate(day,b,late,**kw)
                if not t:
                    continue
                points.append(t.net)
                values=[]
                if day>='2026-11-26':
                    p=price_trade(t,opts,spots)
                    a=settle(p['entry_mark'],p['exit_mark'],65,D(1),p['tick'])
                    values=[a[k] for k in ('buy','sell','charges','net')]
                    cash[day]=a['net']
                w.writerow([name,day,t.side,t.entry_time,t.exit_time,t.net,*values])
                if t.exit_time>='10:00:00':
                    print(day,t.exit_time,t.gross)
            print(name,len(points),sum(points),sum(cash.values()),[(d[5:],float(v)) for d,v in cash.items() if name=='original' or v!=base.get(d)])
            if name=='original':
                base=cash


if __name__=='__main__':
    main()
