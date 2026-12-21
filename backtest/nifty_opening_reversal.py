"""Offline opening replay. Option stop checks completed minutes only."""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal as D
from pathlib import Path
import csv
from strategies.nifty_opening_drive import OPENING_TRAIL, Trail
from backtest.nifty_opening_timing import Observation, load_quarters, exit_on_bars
from backtest.nifty_opening_option_pnl import price_trade, read_prices, settle
from backtest.session_calendar import regular_session_closed


class Early(Trail):
    def update(self, entry, sign, stop, extreme):
        gain = sign * (extreme-entry)
        floor = (gain-10 if gain >= 100 else gain-15 if gain >= 75 else
                 35 if gain >= 50 else 25 if gain >= 40 else
                 10 if gain >= 25 else 0 if gain >= 15 else -10)
        return entry + sign * max(sign*(stop-entry), floor)


def clock(i):
    return str((datetime(2000,1,1,9,15)+timedelta(seconds=i*15)).time())


def replay(day, bars, early, reverse, wait=15, deadline=60):
    rule = replace(OPENING_TRAIL, trail=Early(15,15,100,10)) if early else OPENING_TRAIL
    first = bars[0]
    for b in bars[1:wait//15]:
        first = first.merge(b)
    direction = rule.direction(first)
    if not direction:
        return
    n = wait//15
    for leg in (1,2):
        i, price, reason, _ = exit_on_bars(bars,n,direction,rule)
        entry = bars[n].open
        yield Observation(str(day),"impulse",n*15,"CE" if direction>0 else "PE",
                          clock(n),entry,clock(i),price,reason,direction*(price-entry))
        if not reverse or leg == 2 or reason != "stop":
            return
        # Only inspect intervals starting after the stop interval.
        direction *= -1
        boundary = first.high if direction > 0 else first.low
        for j in range(i+1,deadline-1):
            if rule.direction(bars[j]) == direction and direction*(bars[j].close-boundary)>0:
                n = j+1
                break
        else:
            return


def premium(t, options, spots, cap):
    p = price_trade(t,options,spots)
    if cap:
        # A close-confirmed premium stop, filled on the next minute open.
        for j in range(t.seconds//60+1,46):
            stamp = clock(j*4)
            if stamp > t.exit_time:
                break
            def candle(m):
                r = options[t.day,clock(m*4)[:5],t.side,p["strike"]]
                if r["symbol"] != p["symbol"] or int(r["volume"])<=0:
                    raise ValueError("Missing active contract")
                return r
            if candle(j-1)["close"] <= p["entry_mark"]-cap:
                p.update(exit_mark=candle(j)["open"],exit_bar=stamp,reason="premium")
                break
    return p


def main():
    root = Path("outputs/nifty-option-pnl")
    opts = read_prices(root/"project_options.csv",True)
    spots = read_prices(root/"project_minutes.csv",False)
    covered = {k[0] for k in opts}
    bars = load_quarters(Path("outputs/nifty-opening-trail/data").glob("*.csv"),cutoff=OPENING_TRAIL.cutoff)
    rows = []
    plans = [("Original",0,0,0),("Reverse",0,1,0),("Early",1,0,0),("Combined",1,1,0),
             ("Premium5",1,1,5),("Premium10",1,1,10),("Premium15",1,1,15),
             ("Combined30s",1,1,10,30),("Combined60s",1,1,10,60),
             ("Combined3min",1,1,10,15,12)]
    for name,early,rev,cap,*args in plans:
        points, cash, missing, count, stops = [], [], [], 0, 0
        for day,b in sorted(bars.items()):
            if regular_session_closed(day):
                continue
            assert len(b)==181
            trades = list(replay(day,b,early,rev,*args))
            count += len(trades)
            points.append(sum(t.net for t in trades))
            total = D(0)
            valid = str(day) in covered
            for leg,t in enumerate(trades,1):
                row = dict(plan=name,day=day,leg=leg,side=t.side,entry=t.entry_time,
                           index_exit=t.exit_time,index_gross=t.gross,index_net=t.net)
                rows.append(row)
                if str(day) not in covered:
                    continue
                try:
                    p = premium(t,opts,spots,cap)
                except (KeyError,ValueError):
                    missing.append(str(day))
                    valid = False
                    continue
                stops += p["reason"]=="premium"
                row.update({k:p[k] for k in ("symbol","entry_mark","exit_mark","exit_bar","reason")})
                amounts = settle(p["entry_mark"],p["exit_mark"],p["quantity"],D(1),p["tick"])
                row.update({k:amounts[k] for k in ("buy","sell","charges","net")})
                total += amounts["net"]
                if name=="Premium10":
                    print(day,leg,t.side,t.entry_time,t.entry,t.exit,t.gross,p["exit_bar"],p["reason"],amounts["buy"],amounts["sell"],amounts["net"])
            if valid:
                cash.append(total)
        print(name,len(points),count,sum(points),sum(x>0 for x in points),sum(points[:-17]),len(cash),sum(cash),sum(x>0 for x in cash),min(cash),sum(cash)-max(cash),stops,missing)
    with (root/"reversal.csv").open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        w.writeheader()
        w.writerows(rows)


if __name__ == "__main__":
    main()
