"""Run offline with python -m backtest.ride_v6 from repository root."""
from backtest.ride_v5 import (D, Path, csv, read, window, clock, OPENING_TRAIL, leg,
                              settle, load_quarters, read_prices, price_trade, root, add_controls)
out = Path('outputs/ride-v6')
def write(name,rows):
    with (out/name).open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

def atm(p):
    return (p//50 + int(p%50>25))*50

def load():
    for r in read(out/'quotes.csv'):
        d=r['session_date']
        if r['quality']!='ok' or int(r['dropped']):continue
        k=(d,r['clock'],D(r['strike'] or 0),r['side'])
        assert k not in quotes
        quotes[k]=window(r)
    for d in sorted(set(k[0] for k in quotes)):
        bars[d]=[quotes.get((d,clock(i),0,'SPOT')) for i in range(120)]
def opt(d,i,k,s):
    return quotes[d,clock(i),k,'CE' if s==1 else 'PE']

def confirm(d,i,s,flags):
    b=bars[d]
    k=atm(b[0].close if 'F' in flags else b[i].close)
    if 'T' in flags and opt(d,i-1,k,-s).close-opt(d,i,k,-s).close<D('.5'):return False
    if 'D' in flags and s*(b[i].close-b[i-1].close)<=0:return False
    if 'B' in flags and s*(b[i].close-(b[0].high if s==1 else b[0].low))<=0:return False
    if 'P' in flags and opt(d,i,k,s).close<=opt(d,i-1,k,s).close:return False
    if 'O' in flags and opt(d,i,k,-s).close>=opt(d,i-1,k,-s).close:return False
    return True

def trade(d,n,s,k,early,stop=20):
    b=bars[d]
    t,j=leg(d,b,s,n,stop,{},30)
    a=opt(d,n,k,s).open
    reason=t.reason
    if early and j>n and s*(b[n].close-b[n].open)<=0 and opt(d,n,k,s).close<=a:
        j=n+1
        reason='failed'
    z=opt(d,j,k,s)
    # Intrabar stops use the next observed 15s open. Also stress the stop bar's extremes.
    x=opt(d,j+1,k,s).open if reason!='failed' else z.open
    def net(px,slip=1):return settle(a,px,65,D(slip),D('.05'))['net']
    return dict(day=d,side=t.side,strike=k,entry=clock(n),exit_bar=clock(j),reason=reason,
                buy=a,sell=x,net=net(x),stress=net(x,2),low=net(z.low),high=net(z.high),
                close_net=net(z.close),idx=j)

def run(d,flags='',deadline=1,early=False,reverse=False,version=5):
    b=bars[d]
    s=OPENING_TRAIL.direction(b[0])
    if not s:return []
    w=b[0]
    if version!=1 and 4*(w.high-w.close if s==1 else w.close-w.low)>w.high-w.low:return []
    prior={'2026-12-21':('25819.05','25543.30'),'2026-12-23':('25609.55','25247.85')}
    room=s*(D(prior[d][0 if s==1 else 1])-w.close)
    if version==2 and 0<=room<=40:return []
    if version in (3,5) and abs(room)<=15:
        return [trade(d,5,s,atm(b[5].open),False,20 if version==5 else 10)]
    if flags:
        i=next((i for i in range(1,deadline+1) if confirm(d,i,s,flags)),None)
        if i is None:return []
        n,k=i+1,atm(b[0].close if 'F' in flags else b[i].close)
    else:n,k=1,atm(b[1].open)
    x=trade(d,n,s,k,early,20 if version==5 else 10)
    result=[x]
    if reverse and x['reason']=='stop':
        for i in range(x['idx']+1,20):
            if confirm(d,i,-s,'BDPO'):
                result.append(trade(d,i+1,-s,atm(b[i].close),False))
                break
    return result

def controls():
    # Separate spot-only tests. No synthetic option momentum.
    history={str(d):b for d,b in load_quarters(Path('outputs/nifty-opening-trail/data').glob('*.csv'),cutoff=OPENING_TRAIL.cutoff).items()}
    late=read_prices(root/'late_spot.csv',False)
    days=read(root/'opening_filters.csv')
    add_controls(days,history,late)
    opts=read_prices(root/'project_options.csv',True)
    opts.update(read_prices(root/'late_options.csv',True))
    spots=read_prices(root/'project_minutes.csv',False)
    spots.update(late)
    rows=[]
    for r in days:
        d=r['day']
        b=history[d]
        s=OPENING_TRAIL.direction(b[0])
        if not s:continue
        row=dict(day=d)
        for name in ['V5','second','rolling','breakout']:
            n=5 if abs(D(r['room']))<=15 else 1
            if name!='V5':
                n=next((i+1 for i in range(max(1,n-1),2 if name=='second' and n==1 else 5)
                        if s*(b[i].close-b[i-1].close)>0 and (name!='breakout' or
                        s*(b[i].close-(b[0].high if s==1 else b[0].low))>0)),None)
            t=leg(d,b,s,n,20,late,30)[0] if n and r['wick_ok']=='True' else None
            row[name]=t.net if t else 0
            if r['original']:
                try:
                    p=price_trade(t,opts,spots) if t else None
                    row[name+'_est']=settle(p['entry_mark'],p['exit_mark'],65,D(1),D('.05'))['net'] if p else 0
                except (KeyError,ValueError):row[name+'_est']=None
            else:row[name+'_est']=None
        rows.append(row)
    write('spot_controls.csv',rows)
    for year in ['2022','2026']:
        g=[r for r in rows if r['day'].startswith(year) and r['V5_est'] is None]
        print(year,len(g),[sum(r[k] for r in g) for k in ['V5','second','rolling','breakout']])
    for r in rows:
        if r['V5_est'] is not None:print(r['day'],*[r[k+'_est'] for k in ['V5','second','rolling','breakout']])

if __name__=='__main__':
    quotes,bars={},{}
    load()
    cases={**{'V'+str(v):dict(version=v) for v in range(1,6)},'fixed':dict(flags='OF'),'minimum':dict(flags='OT'),'second':dict(flags='D'),'premium':dict(flags='P'),'opposite':dict(flags='O'),
           'both':dict(flags='PO'),'strict':dict(flags='DPO'),'breakout':dict(flags='B',deadline=4),
           'failed':dict(early=True),'reverse':dict(reverse=True),
           'rolling':dict(flags='D',deadline=4),'V6':dict(flags='DPO',deadline=4),
           'V6_breakout':dict(flags='BDPO',deadline=4),
           'all':dict(flags='BDPO',deadline=4,early=True,reverse=True)}
    rows=[];ledger=[]
    for name,kw in cases.items():
        row=dict(plan=name,net=0,stress=0)
        for d in bars:
            trades=run(d,**kw)
            row[d]=sum(t['net'] for t in trades)
            row['net']+=row[d]
            row['stress']+=sum(t['stress'] for t in trades)
            ledger.extend(dict(plan=name,**t) for t in trades)
        print(row)
        rows.append(row)
    assert len(bars)==3 and all(r['2026-12-22']==0 for r in rows)
    assert all(r['net']==sum(r[d] for d in bars) for r in rows)
    write('daywise.csv',[dict(session=d,**{r['plan']:r[d] for r in rows}) for d in [*bars,'net','stress']])
    write('filters.csv',rows)
    write('legs.csv',ledger)
    import sys
    if '--fast' not in sys.argv:controls()
