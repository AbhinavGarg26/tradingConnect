from datetime import date
import os

os.environ.setdefault("DB_ENCRYPTION_KEY", "unit-test-key-not-used-for-db")
from groww_orb_live import available_atm_option


def _contract(strike, symbol, expiry=date(2026, 12, 10)):
    return {"name": "NIFTY", "instrument_type": "CE", "expiry": expiry,
            "strike": strike, "tradingsymbol": symbol, "lot_size": 65}


def test_occupied_atm_uses_next_closest_contract_in_same_expiry():
    contracts = [_contract(26000, "ATM"), _contract(25950, "LOWER"), _contract(26050, "HIGHER")]
    chosen = available_atm_option(contracts, date(2026, 12, 8), "CE", 26000, {"ATM"})
    assert chosen["tradingsymbol"] == "LOWER"


def test_later_expiry_is_not_used_when_nearest_expiry_is_occupied():
    contracts = [_contract(26000, "ATM"), _contract(26000, "LATER", date(2026, 12, 17))]
    try:
        available_atm_option(contracts, date(2026, 12, 8), "CE", 26000, {"ATM"})
    except RuntimeError as exc:
        assert "nearest expiry" in str(exc)
    else:
        raise AssertionError("must not silently change the strategy expiry")
