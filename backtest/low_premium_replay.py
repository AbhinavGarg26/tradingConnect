"""Offline Nov-Dec 2026 replay. Input: IST timestamp, spot or strike+side, O,H,L,C."""
import csv
import sys
from collections import defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal as D, ROUND_CEILING, ROUND_HALF_DOWN
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from nifty_15m_env import load_nifty_environment
load_nifty_environment()
from trading.entry_protection import protective_prices, RiskBlocked
from strategies.groww_orb_intraday import GrowwOrbIntraday
from strategies.nifty_noise_area import NoiseAreaMomentum
from backtest.nifty_opening_option_pnl import costs

tick = D('.05')
cap = D(10000)
limits = SimpleNamespace(risk_per_trade=cap, stop_limit_buffer_pct=D(18))
minute = timedelta(minutes=1)
spot = defaultdict(list)
prices = {}


def load(path):
    with open(path) as f:
        for ts, key, *vals in csv.reader(f):
            t = datetime.fromisoformat(ts).replace(tzinfo=ZoneInfo('Asia/Kolkata'))
            o, h, l, c = map(D, vals)
            if key == 'spot':
                spot[t.date()].append(dict(date=t, open=o, high=h, low=l, close=c))
            else:
                assert (t,key) not in prices and 0 < l <= o <= h and l <= c <= h
                prices[t,key] = o,l
    for day, bars in list(spot.items()):
        if len(bars)!=375 or any(b['date'] != datetime.combine(day,time(9,15),b['date'].tzinfo)+i*minute for i,b in enumerate(bars)):
            del spot[day]


def noise_engine(day):
    hist = defaultdict(list)
    prior = sorted(d for d in spot if d < day)[-14:]
    assert len(prior)==14
    for d in prior:
        bars = spot[d]
        for b in bars:
            clock = NoiseAreaMomentum.decision_clock(b['date'])
            if clock:
                hist[clock].append(abs(b['close']/bars[0]['open']-1))
    e = NoiseAreaMomentum(hist,spot[prior[-1]][-1]['close'])
    e.start_session(spot[day][0]['date'],spot[day][0]['open'])
    return e


def replay(day, orb, fallback, slip, reserve=False):
    e = GrowwOrbIntraday() if orb else noise_engine(day)
    gross = net = D(0)
    events = []
    pos = None
    for b in spot[day]:
        t, s = b['date']+minute,b['close']
        if orb:
            signals = e.on_bar(b)
            signal = signals[0] if signals else None
            end = b['date'].time() >= time(15,23)
        else:
            signal = e.on_minute(b['date'],s)
        if pos:
            reason = None
            if orb:
                if (s-stop)*(1 if side=='CE' else -1)<0:
                    reason = 'range'
                elif end:
                    reason = 'time'
            elif signal:
                reason = signal.reason
                e.confirm_exit()
            if reason:
                pos = None
                if closed:
                    continue
                mark = prices[t,key][0]
        elif signal and (not orb or not end):
            side = signal['side'] if orb else signal.action[-2:]
            key = str(int((s/50).to_integral_value(rounding=ROUND_HALF_DOWN))*50)+side
            if (t,key) not in prices:
                return None, events+[f'{t:%H:%M} missing {key}']
            quote = prices[t,key][0]
            qty = 65 if orb else int(D(50000)//(quote*65*D('1.10')))*65
            if not qty or quote*qty*D('1.10') > (30000 if orb else 50000) or gross<=-cap:
                break
            buy = quote+slip
            try:
                for p in (quote,buy):
                    trigger,limit = protective_prices({'tick_size':tick, 'lot_size':65},p,qty,limits)
                kind = 'normal'
            except RiskBlocked:
                # Only admit fully paid long options whose entire debit plus
                # conservative fees fits the remaining daily and trade budget.
                if not fallback or buy*qty+sum(costs(buy,buy,qty).values())>min(cap,cap+net):
                    events.append(f'{t:%H:%M} skip {key} {quote}')
                    if orb:
                        continue
                    break
                trigger = D(0)
                kind = 'fallback'
            if orb:
                stop = D(str(signal['stop']))
            else:
                e.confirm_entry()
            pos,closed = key,False
            entry = f'{t:%H:%M} {key} {kind} {qty}x{buy:.2f}'
        else:
            continue
        if pos:
            if closed:
                continue
            op,lo = prices[t,pos]
            daily = ((buy-(cap+gross)/qty)/tick).to_integral_value(rounding=ROUND_CEILING)*tick
            boundary = max(trigger,daily)
            if reserve:
                # Upper bound on round-trip fees at a losing exit.
                budget = min(cap,cap+net)-sum(costs(buy,buy,qty).values())
                net_stop = ((buy+slip-budget/qty)/tick).to_integral_value(rounding=ROUND_CEILING)*tick
                boundary = max(boundary,net_stop)
            if lo>boundary:
                continue
            mark = min(op,boundary)
            reason = 'risk'
            closed = True  # live engine clears on next strategy exit
        sell = max(tick,mark-slip)
        pnl = (sell-buy)*qty
        fees = sum(costs(buy,sell,qty).values())
        gross += pnl
        net += pnl-fees
        events.append(f'{entry} {t:%H:%M} {reason} {sell:.2f} fees {fees:.2f} net {pnl-fees:.2f}')
    assert not pos or closed
    return net,events


if __name__ == '__main__':
    load(sys.argv[1])
    days = sorted({t.date() for t,k in prices})
    assert len(days)==19 and all(d in spot for d in days)
    for slip in map(D,['1.00','.50','2.00']):
        for orb in (True,False):
            totals = [D(0)]*3
            for day in days:
                pair = [replay(day,orb,f,slip) for f in (False,True)] + [replay(day,orb,True,slip,True)]
                if all(x[0] is not None for x in pair):
                    totals = [v+x[0] for v,x in zip(totals,pair)]
                if slip==1:
                    print(day,*(x[0] for x in pair),*pair[2][1])
            print('TOTAL',slip,'ORB' if orb else 'Noise',*totals)
