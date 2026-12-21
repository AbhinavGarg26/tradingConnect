import csv
import json
import sys
from datetime import datetime, timedelta
from decimal import Decimal as D

import pytest

from backtest import nifty_opening_timing as timing
from strategies.nifty_opening_drive import IST, Rule, Window

START = datetime(2026, 12, 18, 9, 15, tzinfo=IST)
DAY = START.date()


def quotes():
    return [(START + timedelta(seconds=i), D(25000 + min(i, 60))) for i in range(901)]


def bar(o, h, l, c):
    return Window(*map(D, (o, h, l, c)))


def test_first_fresh_quote_after_wait_and_full_timed_exits():
    day, ticks = timing.checked_ticks(quotes())
    report, rows = timing.study({day: ticks}, ticks=True)
    assert report["source"] == "recorded_ticks"
    assert [r.entry for r in rows[:3]] == [25015, 25030, 25060]
    assert [r.net for r in rows[:3]] == [43, 28, -2]
    assert all(r.reason == "time" for r in rows[:3])
    assert report["results"]["impulse"]["paired"]["15_minus_30"]["difference"] == 15
    assert report["results"]["rejection"][15]["skipped"] == 1


@pytest.mark.parametrize("missing", [{0, 1, 2}, {15, 16, 17}, {30, 31, 32}, {60, 61, 62},
                                     set(range(120, 130)), {900}])
def test_missing_data_disqualifies_day_even_if_one_rule_would_skip(missing):
    with pytest.raises(ValueError):
        timing.checked_ticks([q for i, q in enumerate(quotes()) if i not in missing])


def test_tick_order_including_multiple_quotes_in_same_second():
    data = quotes()
    data[16:16] = [(data[15][0], D(25003)), (data[15][0], D(25120))]
    day, ticks = timing.checked_ticks(data)
    trade = timing.tick_trade(day, ticks, Rule(15, "impulse"))
    assert trade.reason == "stop" and trade.gross == -12
    assert trade.available == 105
    with pytest.raises(ValueError):
        timing.checked_ticks([data[1], data[0], *data[2:]])


def test_decision_does_not_include_entry_bar_and_stop_precedes_ambiguous_target():
    bars = [bar(25000, 25020, 25000, 25020), bar(25021, 25130, 24900, 24900)]
    bars += [bar(24900, 24900, 24900, 24900)] * 59
    trade = timing.bar_trade(DAY, bars, Rule(15, "impulse"))
    assert trade.side == "CE" and trade.both_touched and trade.net == -12
    assert timing.bar_trade(DAY, bars, Rule(30, "direction")).side == "PE"
    delayed = timing.bar_trade(DAY, bars, Rule(30, "direction"), signal_seconds=15)
    assert delayed.side == "CE" and delayed.entry == 24900
    with pytest.raises(ValueError):
        timing.bar_trade(DAY, bars, Rule(15, "direction"), signal_seconds=30)


def test_misaligned_epoch_and_duplicate_candle(tmp_path):
    path = tmp_path / "quarters.csv"
    header = "Epoch,Timestamp,Open,High,Low,Close\n"
    row = f"{int(START.timestamp())},2026-12-18T09:15:00,100,101,99,100\n"
    path.write_text(header + row + row)
    with pytest.raises(ValueError, match="Duplicate"):
        timing.load_quarters([path])
    path.write_text(header + row.replace("09:15:00", "09:15:15"))
    with pytest.raises(ValueError, match="Misaligned"):
        timing.load_quarters([path])


def test_one_recording_drives_all_three_waits(tmp_path, monkeypatch):
    path = tmp_path / "demo.csv"
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["timestamp", "price"])
        writer.writerows(quotes())
    calls = []
    monkeypatch.setattr(timing, "monitor", lambda rule, folder: calls.append(rule) or path)
    monkeypatch.setattr(sys, "argv", ["study", "--record", "--output", str(tmp_path)])
    timing.main()
    assert len(calls) == 1
    output = tmp_path / "daily" / "demo" / "ticks"
    report = json.loads((output/"comparison.json").read_text())
    assert report["sessions"] == 1
    assert report["results"]["impulse"]["30"]["net"] == 28
    assert len((output/"sessions.csv").read_text().splitlines()) == 10


def test_stale_first_minute_is_excluded():
    with pytest.raises(ValueError, match="stale"):
        timing.checked_ticks([(t, D(25000)) for t, _ in quotes()])


def test_option_ranges_use_signal_strike_and_do_not_assume_subminute_fill(tmp_path):
    path = tmp_path / "premiums.csv"
    header = "day,role,snapshot,symbol,expiry,strike,side,lot,stamp,open,high,low,close,volume\n"
    base = "2026-12-18,nearest_weekly,2026-12-18 09:16:12,TESTPE,2026-12-22,25650,PE,65,2026-12-18 "
    path.write_text(header + base + "09:15:00,99.15,163.8,85.05,162.2,12\n"
                   + base + "09:30:00,167.8,181.1,164.5,178.75,10\n")
    row = timing.Observation(str(DAY), "impulse", 15, "PE", "09:15:15", D("25657.45"),
                             "09:30:00", D("25592.35"), "time", D("65.1"))
    days, results = timing.option_audit([row], path, tmp_path / "ranges.csv")
    assert days == {str(DAY)}
    assert results["median_entry_minute_range"][15] == 78.75
    assert results["observations"] == 1
    assert not results["missing"]
    path.write_text(path.read_text().replace(",25650,", ",25700,"))
    _, results = timing.option_audit([row], path, tmp_path / "ranges.csv")
    assert results["observations"] == 0
    assert results["missing"] == [[str(DAY), 15, "PE", 25650]]
