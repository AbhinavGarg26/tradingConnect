import sys
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch
from market.portfolio_summary import groww_snapshot


class GrowwSummaryTests(TestCase):
    def snapshot(self, positions, kite=None):
        module = ModuleType('trading.exchange_link')
        module.ExchangeLinkRepo = Mock()
        module.ExchangeLinkRepo.get_for_user.return_value.decrypt_session_token.return_value = 'test'
        responses = []
        for rows in ([], positions):
            response = Mock()
            response.json.return_value = {'status': 'SUCCESS', 'payload': {'positions': rows}}
            responses.append(response)
        with patch.dict(sys.modules, {'trading.exchange_link': module}), \
                patch('market.portfolio_summary.httpx.get', side_effect=responses):
            return groww_snapshot(Mock(), 1, kite=kite)

    def test_documented_open_position_without_unrealised_field(self):
        kite = Mock()
        kite.ltp.return_value = {'NFO:NIFTYCE': {'last_price': 110}}
        result = self.snapshot([{'trading_symbol': 'NIFTYCE', 'exchange': 'NSE',
                                'quantity': 50, 'net_price': 100, 'realised_pnl': -200}], kite)
        self.assertEqual(result['unrealised_pnl'], 500)
        self.assertEqual(result['current_pnl'], 300)

    def test_missing_quote_preserves_realised_without_fabricating_total(self):
        result = self.snapshot([{'quantity': 50, 'net_price': 100, 'realised_pnl': -200}])
        self.assertEqual(result['realised_pnl'], -200)
        self.assertIsNone(result['current_pnl'])

    def test_closed_position_needs_no_quote(self):
        self.assertEqual(self.snapshot([{'quantity': 0, 'realised_pnl': -200}])['current_pnl'], -200)
