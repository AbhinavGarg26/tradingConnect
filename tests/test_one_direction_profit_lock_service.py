from datetime import date
from decimal import Decimal as D

import pytest

from nifty_15m_env import load_nifty_environment
load_nifty_environment()

from one_direction_profit_lock_service import nearest_weekly_atm
from trading.reference_live_execution import confirm_market_order


def test_selects_nearest_unexpired_expiry_and_atm_strike():
    instruments = [
        {"name": "NIFTY", "instrument_type": side, "expiry": expiry,
         "strike": strike, "tradingsymbol": f"NIFTY-{expiry}-{strike}-{side}"}
        for expiry in (date(2026, 11, 17), date(2026, 11, 24))
        for strike in (25200, 25250, 25300)
        for side in ("CE", "PE")
    ]
    contract = nearest_weekly_atm(instruments, date(2026, 11, 14), "PE", D("25260"))
    assert contract["expiry"] == date(2026, 11, 17)
    assert contract["strike"] == 25250
    assert contract["instrument_type"] == "PE"


def test_missing_current_expiry_fails_closed():
    with pytest.raises(ValueError, match="No current"):
        nearest_weekly_atm([], date(2026, 11, 14), "CE", D("25250"))


def test_live_order_accepts_strategy_specific_broker_tag():
    class Kite:
        VARIETY_REGULAR = "regular"; PRODUCT_MIS = "MIS"; ORDER_TYPE_MARKET = "MARKET"
        VALIDITY_DAY = "DAY"; TRANSACTION_TYPE_BUY = "BUY"
        def __init__(self): self.sent = None
        def order_history(self, _):
            return [{"status": "COMPLETE", "filled_quantity": 25, "average_price": 100}]
    kite = Kite()
    from unittest.mock import Mock, patch
    contract = {"tradingsymbol": "NIFTYTEST"}
    with patch("trading.reference_live_execution.place_protected_market_order",
               side_effect=lambda _kite, **kwargs: setattr(kite, "sent", kwargs) or "1"):
        confirm_market_order(kite, contract, "BUY", 25, Mock(), tag="ODPROFITV21")
    assert kite.sent["tag"] == "ODPROFITV21"


@pytest.mark.parametrize("live",[True,False])
def test_idle_heartbeat_does_not_trade_or_poll_kite(live):
    from datetime import datetime,timedelta
    from unittest.mock import Mock,patch
    import one_direction_profit_lock_service as service
    start=datetime(2026,12,22,9,14,tzinfo=service.IST)
    elapsed=[0]
    def now():
        return start+timedelta(seconds=elapsed[0]) if elapsed[0]<125 else start.replace(hour=15,minute=21)
    def sleep(t):elapsed[0]+=t
    kite=Mock()
    kite.instruments.return_value=[]
    journal=Mock(restored_state=None,restored_runtime=None)
    executor=Mock(position=None)
    with patch('trading.one_direction_profit_lock_journal.ProfitLockJournal',return_value=journal), \
         patch('trading.one_direction_profit_lock_execution.ProfitLockExecutor',return_value=executor), \
         patch.object(service,'completed_trend_snapshot',return_value=None), \
         patch.object(service,'time',Mock(monotonic=lambda:elapsed[0])):
        service.run(kite,1,live=live,now_fn=now,sleep_fn=sleep)
    assert journal.heartbeat.call_count==4
    journal.save_state.assert_not_called()
    journal.finish.assert_called_once_with("completed")
    assert len(kite.mock_calls)==1
    kite.instruments.assert_called_once_with("NFO")
    executor.enter.assert_not_called()
