from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from io import StringIO

import pytest

from backtest.nifty_opening_drive import grid, load_days, metrics, simulate
from nifty_opening_drive_paper import TOKEN, fresh_tick, read_ticks, run_session
from strategies.nifty_opening_drive import IST, OpeningDrive, Rule, Window

OPEN = datetime(2026, 1, 12, 9, 15, tzinfo=IST)
DAY = OPEN.date()


def at(second):
    return OPEN + timedelta(seconds=second)


def bar(o, h, l, c):
    return Window(*(D(str(v)) for v in (o, h, l, c)))


def test_one_minute_upper_wick_real_example():
    engine = OpeningDrive(DAY)
    prices = ["25669.05", "25700.95", "25652.90"] + ["25657.45"] * 57
    for i, price in enumerate(prices):
        assert engine.on_tick(at(i), price) is None
    entry = engine.on_tick(at(60), "25657.50")
    assert (entry.action, entry.stop, entry.target) == ("BUY_PE", D("25667.50"), D("25557.50"))
    assert engine.on_tick(at(61), "25667.49") is None
    assert engine.on_tick(at(61), "25557.50").reason == "target"
    assert engine.on_tick(at(62), "25690") is None


@pytest.mark.parametrize("direction", [-1, 1])
@pytest.mark.parametrize("move,reason", [(-10, "stop"), (-27, "stop"), (100, "target")])
def test_fast_uses_completed_window_and_actual_gap_price(direction, move, reason):
    engine = OpeningDrive(DAY, Rule(15, "impulse"))
    assert engine.on_tick(at(-1), 9000) is None
    for i in range(15):
        assert engine.on_tick(at(i), 25000 + direction*i) is None
    entry = engine.on_tick(at(15).astimezone(timezone.utc), 25000)
    assert entry.action == ("BUY_CE" if direction == 1 else "BUY_PE")
    assert entry.stop == 25000 - direction*10
    assert entry.target == 25000 + direction*100
    exit_signal = engine.on_tick(at(15), 25000 + direction*move)
    assert exit_signal.reason == reason
    assert exit_signal.price == 25000 + direction*move
    assert not engine.feed_gap


def test_no_setup_no_late_chase_and_missing_data():
    engine = OpeningDrive(DAY, Rule(15, "impulse"))
    for i in range(17):
        assert engine.on_tick(at(i), 25000 if i < 15 else 25070) is None
    assert engine.done == "no_setup"
    engine = OpeningDrive(DAY)
    engine.on_tick(at(3), 25000)
    assert engine.done == "missing_open_or_gap"
    engine = OpeningDrive(DAY)
    engine.on_tick(at(0), 25000)
    engine.on_tick(at(6), 24900)
    assert engine.done == "missing_open_or_gap"


def test_outage_exits_at_next_price_but_excludes_result():
    ticks = [(at(i), 25000+i) for i in range(16)] + [(at(900), 25031)]
    result = run_session(ticks, Rule(15, "impulse"))
    assert result["reason"] == "time" and result["gross_index_points"] == 16
    assert not result["usable"] and result["feed_gap"]
    with pytest.raises(ValueError, match="Incomplete"):
        run_session(ticks[:-1], Rule(15, "impulse"))


def test_replay_end_to_end_and_clock_exit():
    source = StringIO("timestamp,price\n" + "".join(
        f"{at(i).isoformat()},{25000+min(i, 16)}\n" for i in range(901)))
    result = run_session(read_ticks(source), Rule(15, "impulse"))
    assert result["usable"] and result["reason"] == "time"
    assert result["gross_index_points"] == 1


def test_quotes_must_be_chronological_valid_and_fresh():
    engine = OpeningDrive(DAY)
    engine.on_tick(at(1), 25000)
    for stamp, price in [(at(0), 25000), (at(2), "NaN"), (at(3), 0),
                         (at(86400), 25000), (at(2).replace(tzinfo=None), 25000)]:
        with pytest.raises(ValueError):
            engine.on_tick(stamp, price)
    tick = dict(instrument_token=TOKEN, exchange_timestamp=at(1), last_price=25000)
    assert fresh_tick(tick, at(2)) == (at(1), 25000)
    assert fresh_tick(tick, at(4)) is None
    assert fresh_tick(tick, at(0)) is None
    assert fresh_tick(dict(tick, instrument_token=1), at(1)) is None
    assert fresh_tick(dict(tick, exchange_timestamp=None), at(1)) is None


def test_rejection_limits_and_breakout():
    assert Rule().direction(bar(25020, 25040, 25000, 25030)) == 1
    assert Rule().direction(bar(25020, 25040, 25000, 25010)) == -1
    assert Rule().direction(bar(25020, 25040, 25000, 25029)) == 0
    assert Rule().direction(bar(25020, 25025, 25000, 25025)) == 0
    rule = Rule(120, "breakout")
    first = bar(25000, 25020, 24970, 25010)
    assert rule.direction(bar(25000, 25030, 24970, 25022), first) == 1
    assert rule.direction(bar(25000, 25030, 24970, 25021), first) == 0
    assert len(set(grid())) == 108


def test_minutes_use_next_open_stop_first_and_no_future_extremes():
    bars = [bar(25020, 25040, 25000, 25030)] + [bar(25035, 25040, 25035, 25036)] * 15
    bars[-1] = bar(25037, 25200, 24900, 25000)
    t = simulate(DAY, bars, Rule())
    assert (t.entry, t.exit, t.gross, t.reason) == (25035, 25037, 2, "time")
    assert metrics([t])["net"] == 0
    bars[1] = bar(25035, 25135, 25025, 25110)
    t = simulate(DAY, bars, Rule())
    assert t.both_touched and t.gross == -10 and t.reason == "stop"
    with pytest.raises(ValueError, match="ticks"):
        simulate(DAY, bars, Rule(15, "impulse"))


def test_short_gap_through_stop_and_nonretroactive_lock():
    bars = [bar(25020, 25040, 25000, 25010), bar(25010, 25015, 24970, 24975)]
    bars += [bar(25024, 25026, 25000, 25000)] * 14
    for lock in (True, False):
        t = simulate(DAY, bars, Rule(), lock=lock)
        assert (t.exit_minute, t.gross, t.reason) == (17, -14, "stop")


def test_loader_utc_and_exclusions():
    header = "date,open,high,low,close\n"
    rows = [f"{at(i*60).astimezone(timezone.utc).replace(tzinfo=None)},100,102,98,101\n"
            for i in range(16)]
    days, skipped = load_days(StringIO(header+"".join(rows)), timezone.utc)
    assert list(days) == [DAY] and not skipped
    days, skipped = load_days(StringIO(header+"".join(rows[:-1])), timezone.utc)
    assert not days and str(DAY) in skipped
    with pytest.raises(ValueError, match="Duplicate"):
        load_days(StringIO(header+"".join(rows + rows[:1])), timezone.utc)


@pytest.mark.parametrize("kwargs", [{"stop": 0}, {"target": -1}, {"wait_seconds": 0},
                                    {"setup": "breakout"}, {"setup": "unknown"}])
def test_invalid_rule(kwargs):
    with pytest.raises(ValueError):
        Rule(**kwargs)


def test_recorder_subscribes_only_to_index_and_replays_after_early_exit():
    import nifty_opening_drive_paper as paper

    class FakeTicker:
        MODE_FULL = "full"
        closed = False

        def subscribe(self, tokens):
            assert tokens == [TOKEN]

        def set_mode(self, mode, tokens):
            assert mode == self.MODE_FULL and tokens == [TOKEN]

        def connect(self, threaded):
            assert threaded
            self.on_connect(self, {})
            for second in [*range(17), 900]:
                price = 25000 + second if second < 16 else 24990
                self.on_ticks(self, [dict(exchange_timestamp=at(second), last_price=price, instrument_token=TOKEN)])

        def close(self):
            self.closed = True

    ticker = FakeTicker()
    destination = StringIO()
    stream = paper.record_ticks(ticker, DAY, destination, now_fn=lambda tz: at(second))
    for second in [*range(17), 900]:
        assert next(stream)[0] == at(second)
    assert list(stream) == [] and ticker.closed
    destination.seek(0)
    result = run_session(read_ticks(destination), Rule(15, "impulse"))
    assert result["reason"] == "stop" and result["gross_index_points"] == -25
