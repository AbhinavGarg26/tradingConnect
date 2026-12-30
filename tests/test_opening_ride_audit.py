"""Opening Ride research-only replay regressions."""
import unittest
from decimal import Decimal as D

from backtest.opening_ride_audit import atm, confirm, exit_bar, replay, signal, summary
from strategies.nifty_opening_drive import Window


class OpeningAuditTest(unittest.TestCase):
    def test_atm_ties_and_entry_filter(self):
        self.assertEqual(atm(D("25325")), 25300)
        self.assertEqual(atm(D("25325.05")), 25350)
        bar = Window(D(25350), D(25350), D(25315), D(25320))
        self.assertEqual(signal(bar, (None, 25400, 25315)), (-1, "delayed"))
        self.assertEqual(signal(bar, (None, 25400, 25200)), (-1, "immediate"))

    def test_tightening_after_two_completed_quarters(self):
        b = Window(100, 115, 97, 102)
        bars = {1:b, 2:b, 3:b}
        self.assertEqual(exit_bar(bars, 1, -1, False, 1), (1, 110, "stop"))
        self.assertEqual(exit_bar(bars, 1, -1, True, 1), (3, 110, "stop"))

    def test_trail_only_affects_next_bar_and_honours_gap(self):
        bars = {4:Window(100,145,95,110),8:Window(110,130,90,95)}
        self.assertEqual(exit_bar(bars, 4, 1, True, 4), (8, 110, "trail"))

    def test_fallback_waits_for_next_minute_and_checks_same_contract(self):
        bars = {0:Window(D(25281),D(25300),D(25219),D(25229)),
                4:Window(D(25228),D(25241),D(25183),D(25227))}
        opt = dict(open=D("83.10"), high=110, low=70, volume=10,
                   symbol="TESTPE", lot=65, expiry="2026-12-29",tick=".05")
        prices = {("2026-12-28", "09:16", "PE", 25250): opt}
        def run():
            return replay("2026-12-28",bars,(None,25496,25253),{},prices,{},"V3",4)
        r = run()
        self.assertEqual((r["entry_time"], r["symbol"]), ("09:16:00", "TESTPE"))
        self.assertEqual(r["net"], D("-514.28"))
        prices.clear()
        self.assertEqual(run()["status"], "unavailable")
        self.assertIsNone(summary([run()])["net"])

    def test_opposite_closes_must_be_fresh(self):
        quotes = {(1,0,"SPOT"):dict(last_quote="09:15:29"),
                  (0,25000,"CE"):dict(last_quote="09:15:14",close=92,symbol="A"),
                  (1,25000,"CE"):dict(last_quote="09:15:29",close=91,symbol="A")}
        bars = {1:Window(25000,25010,24998,D(25001))}
        self.assertEqual(confirm(quotes,bars,"PE"),(25000,True))
        quotes[1,25000,"CE"]["last_quote"] = "09:15:26"
        with self.assertRaises(ValueError):
            confirm(quotes,bars,"PE")
