import sys
from datetime import datetime, time, timedelta
from decimal import Decimal as D

import pytest

from backtest.nifty_opening_timing import bar_trade, checked_ticks, tick_trade
from backtest.nifty_opening_trail import compare, plans
from nifty_opening_drive_paper import main
from strategies.nifty_opening_drive import IST, OPENING_TRAIL, OpeningDrive, Rule, Trail, Window

START = datetime(2026, 12, 18, 9, 15, tzinfo=IST)
DAY = START.date()


def stamp(i):
    return START + timedelta(seconds=i)


def feed(sign=1):
    engine = OpeningDrive(DAY, OPENING_TRAIL)
    for i in range(16):
        engine.on_tick(stamp(i), 25000 + sign * (i - 15))
    return engine


@pytest.mark.parametrize("sign", [1, -1])
def test_no_cap_and_one_way_trail(sign):
    engine = feed(sign)
    assert engine.entry.target is None
    assert engine.stop == 25000 - sign*10
    for second in range(16, 76):
        gain = {16: 50, 31: 100, 46: 125, 61: 166}.get(second)
        if gain is None:
            gain = 45 if second < 31 else 80 if second < 46 else 122 if second < 61 else 160
        assert engine.on_tick(stamp(second), 25000 + sign*gain) is None
        locked = -10 if second < 30 else 10 if second < 45 else 60 if second < 60 else 110 if second < 75 else 151
        assert engine.stop == 25000 + sign*locked
    exit_signal = engine.on_tick(stamp(76), 25000 + sign*145)
    assert exit_signal.reason == "trail" and exit_signal.price == 25000 + sign*145
    assert exit_signal.stop == 25000 + sign*151
    assert engine.on_tick(stamp(77), 25000) is None


def test_initial_stop_still_active_in_activation_bar():
    engine = feed()
    engine.on_tick(stamp(16), 25150)
    assert engine.on_tick(stamp(17), 24990).reason == "stop"
    assert engine.stop == 24990


def test_trail_never_loosens_and_can_gap_through_new_level():
    trail = OPENING_TRAIL.trail
    assert trail.update(25000, 1, 25115, 25075) == 25115
    assert trail.update(25000, -1, 24885, 24925) == 24885
    assert trail.update(25000, 1, 24990, D("25049.95")) == 24990
    engine = feed()
    for i in range(16, 30):
        engine.on_tick(stamp(i), 25080)
    exit_signal = engine.on_tick(stamp(30), 25015)
    assert (exit_signal.reason, exit_signal.stop, exit_signal.price) == ("trail", 25040, 25015)


def test_bar_and_tick_decisions_agree_for_boundary_gap():
    prices = [25000 + i - 15 for i in range(15)] + [25000, 25090] + [25020]*13 + [25010]*2671
    quotes = [(stamp(i), D(price)) for i, price in enumerate(prices)]
    ticks = tick_trade(DAY, quotes, OPENING_TRAIL)
    bars = []
    for i in range(0, len(prices), 15):
        values = list(map(D, prices[i:i+15]))
        bars.append(Window(values[0], max(values), min(values), values[-1]))
    trade = bar_trade(DAY, bars, OPENING_TRAIL)
    assert ticks == trade
    assert trade.gross == 10 and trade.exit_time == "09:15:30"
    with pytest.raises(ValueError, match="complete"):
        bar_trade(DAY, bars[:61], OPENING_TRAIL)


def test_extended_end_and_all_scenarios_use_identical_entries():
    quotes = [(stamp(i), D(25000 + min(i, 40))) for i in range(2701)]
    with pytest.raises(ValueError, match="10:00"):
        checked_ticks(quotes[:901], cutoff=time(10))
    day, ticks = checked_ticks(quotes, cutoff=time(10))
    group = compare({day: ticks}, cutoff=time(10), ticks=True)
    assert all(values[0].entry == 25015 for values in group.values())
    assert group["staged"][0].exit_time == "10:00:00"
    assert group["staged"][0].reason == "time"
    assert len(group) == len(list(plans())) == 30


def test_trail_cli_cannot_mix_target(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["paper", "--trail", "--target", "100", "--record"])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2


def test_rules_validate_stages():
    with pytest.raises(ValueError):
        Rule(trail=OPENING_TRAIL.trail)
    for values in [(0, 40, 125, 15), (50, 10, 125, 15), (125, 40, 125, 15)]:
        with pytest.raises(ValueError):
            Trail(*values)
