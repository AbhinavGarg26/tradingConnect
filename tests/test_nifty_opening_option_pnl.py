from dataclasses import replace
from decimal import Decimal as D

import pytest

from backtest.nifty_opening_option_pnl import mark, price_trade, settle
from backtest.nifty_opening_timing import Observation


def test_round_trip():
    r = settle(D("213.15"), D("208.15"), 65, D("1"), D(".05"))
    assert (r["buy"], r["sell"]) == (D("214.15"), D("207.15"))
    assert (r["gross"], r["slippage"], r["charges"]) == (-325, 130, D("79.34"))
    assert r["net"] == D("-534.34") == (r["sell"] - r["buy"]) * 65 - r["charges"]
    assert r["brokerage"] == 40
    assert r["stt"] == D("20.20")
    with pytest.raises(ValueError):
        settle(D("100"), D("105"), 65, D(".03"), D(".05"))


@pytest.mark.parametrize("delta,expected", [(".5", "104"), ("-.5", "98")])
def test_estimate_and_range(delta, expected):
    option = dict(open=D(100), close=D(104), high=D(110), low=D(90))
    spot = dict(open=D(25000), close=D(25008))
    assert mark(option, spot, D(25008), 15, D(delta), D(".05")) == (D(expected), False)
    assert mark(option, spot, D(25100), 15, D(delta), D(".05")) == (110 if D(delta)>0 else 90, True)


def test_strike_stop_and_time_exit():
    day = "2026-12-02"
    t = Observation(day, "impulse", 15, "PE", "09:15:15", D(25024), "09:15:15", D(25034), "stop", D(-10))
    option = dict(open=D(100), close=D(100), high=D(110), low=D(90), symbol="test", lot="65",
                  expiry="2026-12-08", tick=".05", volume="1000", snapshot="later")
    options = {(day, "09:15", "PE", 25000): option, (day, "10:00", "PE", 25000): dict(option, open=D(102))}
    spots = {(day, k): dict(open=D(25024), close=D(25024)) for k in ("09:15", "10:00")}
    result = price_trade(t, options, spots)
    assert (result["strike"], result["quantity"], result["entry_mark"], result["exit_mark"]) == (25000, 65, 100, 95)
    with pytest.raises(KeyError):
        price_trade(replace(t, entry=D(25026)), options, spots)
    timed = replace(t, reason="time", exit_time="10:00:00")
    assert price_trade(timed, options, spots)["exit_mark"] == 102
    options[day, "10:00", "PE", 25000]["symbol"] = "changed"
    with pytest.raises(ValueError, match="Contract changed"):
        price_trade(timed, options, spots)
