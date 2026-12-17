from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo
from market.desk_loss_alerts import evaluate_desk_loss, direction_hint


class DeskLossAlertsTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 27, 10, 0, tzinfo=ZoneInfo('Asia/Kolkata'))
        self.db, self.kite, self.alerter = Mock(), Mock(), Mock()
        self.db.execute.return_value.scalar.side_effect = [4000, None, 4000]
        self.db.execute.return_value.mappings.return_value = []
        self.alerter.send.return_value = True

    @patch('market.desk_loss_alerts.direction_hint', return_value='Review direction')
    @patch('market.desk_loss_alerts.groww_snapshot', return_value={'current_pnl': -3000})
    def test_combines_brokers_and_waits_five_minutes(self, groww, hint):
        state = {}
        evaluate_desk_loss(self.db, 1, self.kite, {'current_pnl': -1000}, state, self.now, self.alerter)
        self.assertIn('Combined realised + open', self.alerter.send.call_args.args[0])
        evaluate_desk_loss(self.db, 1, self.kite, {'current_pnl': -1000}, state,
                           self.now+timedelta(minutes=4), self.alerter)
        self.assertEqual(self.alerter.send.call_count, 1)

    @patch('market.desk_loss_alerts.groww_snapshot', return_value=None)
    def test_missing_groww_is_not_zero_and_failed_send_is_retryable(self, groww):
        self.alerter.send.return_value = False
        state = {}
        evaluate_desk_loss(self.db, 1, self.kite, {'current_pnl': 100}, state, self.now, self.alerter)
        self.assertIn('cannot be verified', self.alerter.send.call_args.args[0])
        self.assertNotIn('desk_loss_alert_at', state)

    def test_only_completed_consecutive_candles(self):
        self.kite.historical_data.return_value = [
            {'date': self.now-timedelta(minutes=5-i), 'close': 100-i} for i in range(5)]
        self.assertIn('falling', direction_hint(self.kite, self.now))
        self.kite.historical_data.return_value.pop(2)
        self.assertIn('unavailable', direction_hint(self.kite, self.now))

    @patch('market.desk_loss_alerts.direction_hint', return_value='Review direction')
    @patch('market.desk_loss_alerts.groww_snapshot', return_value={'current_pnl': -2900})
    def test_charges_trigger_breach_and_are_shown_by_broker(self, groww, hint):
        self.db.execute.return_value.mappings.return_value = [
            {'provider': 'zerodha', 'charges': 75, 'incomplete': 0},
            {'provider': 'groww', 'charges': 50, 'incomplete': 1}]
        evaluate_desk_loss(self.db, 1, self.kite, {'current_pnl': -1000}, {}, self.now, self.alerter)
        message = self.alerter.send.call_args.args[0]
        self.assertIn('₹-4,025.00', message)
        self.assertIn('charges ₹75.00', message)
        self.assertIn('charges ₹50.00', message)
        self.assertIn('Carried or missing-charge trades need review', message)
