import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

from day_end_option_replay import BREAKOUT, IST, estimate, fill_times, select_contract


class OptionReplayTest(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 12, 28)
        self.trade = SimpleNamespace(strategy_key=BREAKOUT, trading_date=self.day,
                                     entry_signal_time=datetime(2026, 12, 28, 8, 30),
                                     exit_signal_time=datetime(2026, 12, 28, 9),
                                     side="PE", entry_index=25314)
        self.contract = dict(expiry_role="next_weekly", expiry=date(2027, 1, 5),
                             instrument_type="PE", strike=25300, instrument_token=1,
                             tradingsymbol="NIFTY2710525300PE", tick_size=0.05, lot_size=65)
        self.db = Mock()
        self.read = self.db.execute.return_value.mappings.return_value.first
        self.kite = Mock()

    def choose(self, snapshots, chain=(), history=()):
        return select_contract(self.trade, snapshots, chain, lambda d: d.weekday() < 5,
                               date(2026, 12, 29), history)

    def test_breakout_uses_bar_close_and_one_exchange_lot(self):
        current = dict(self.contract, expiry_role="nearest_weekly", expiry=date(2026, 12, 29))
        self.assertEqual(self.choose([current, self.contract]), self.contract)
        start, end = fill_times(self.trade)
        self.assertEqual(start, datetime(2026, 12, 28, 14, 15, tzinfo=IST))
        self.assertEqual(end, start + timedelta(minutes=30))
        self.read.side_effect = [dict(open=151.45), dict(open=133.95)]
        result = estimate(self.db, self.kite, self.trade, self.contract, {})
        self.assertEqual(result["entry_premium"], Decimal("151.55"))
        self.assertEqual(result["exit_premium"], Decimal("133.85"))
        self.assertEqual(result["gross_option_pnl"], Decimal("-1150.50"))
        self.assertEqual(result["quantity"], 65)
        self.kite.historical_data.assert_not_called()

    def test_ema_rolls_to_monthly_and_fetches_exact_missing_minute(self):
        self.trade.strategy_key = "nifty_bearish_15m_9_21"
        monthly = dict(self.contract, expiry_role="monthly", expiry=date(2026, 12, 29))
        january = dict(self.contract, expiry=date(2027, 1, 25), tradingsymbol="NIFTY27JAN25300PE")
        future = dict(instrument_type="FUT", expiry=january["expiry"])
        self.assertEqual(self.choose([monthly], [future, january]), january)
        self.assertEqual(self.choose([], [future, january], [monthly["expiry"]]), january)
        start, end = fill_times(self.trade)
        self.assertEqual(start.hour, 14)
        self.assertEqual(start.minute, 0)
        self.read.side_effect = [dict(open=295.50), None]
        self.kite.historical_data.return_value = [dict(date=end, open=282.10)]
        result = estimate(self.db, self.kite, self.trade, january, {1: january["tradingsymbol"]})
        self.assertEqual(result["gross_option_pnl"], Decimal("-884.00"))
        self.assertIn("archive open / Kite open", result["error_message"])

    def test_no_nearby_strike_or_unverified_monthly(self):
        with self.assertRaisesRegex(ValueError, "exact strike"):
            self.choose([dict(self.contract, strike=25250)])
        self.trade.strategy_key = "nifty_bullish_15m_9_21"
        with self.assertRaisesRegex(ValueError, "monthly expiry"):
            self.choose([], [self.contract])

    def test_reused_token_and_later_candle_are_rejected(self):
        self.read.return_value = None
        with self.assertRaisesRegex(ValueError, "no longer listed"):
            estimate(self.db, self.kite, self.trade, self.contract, {1: "OTHER"})
        self.kite.historical_data.assert_not_called()
        start, _ = fill_times(self.trade)
        self.kite.historical_data.return_value = [dict(date=start + timedelta(minutes=1), open=145)]
        with self.assertRaisesRegex(ValueError, "missing exact"):
            estimate(self.db, self.kite, self.trade, self.contract, {1: self.contract["tradingsymbol"]})

    def test_cannot_cross_expiry_or_use_after_hours_prices(self):
        self.trade.exit_signal_time += timedelta(days=10)
        with self.assertRaisesRegex(ValueError, "spans contract expiry"):
            estimate(self.db, self.kite, self.trade, self.contract, {})
        self.trade.exit_signal_time = datetime(2026, 12, 28, 9, 45)
        with self.assertRaisesRegex(ValueError, "execution minutes"):
            fill_times(self.trade)

    def test_fixed_profit_uses_exit_close(self):
        self.trade.strategy_key = "fixed_profit_filtered"
        self.read.side_effect = [dict(open=100), dict(open=100, close=102)]
        result = estimate(self.db, self.kite, self.trade, self.contract, {})
        self.assertEqual(result["gross_option_pnl"], Decimal("117"))
