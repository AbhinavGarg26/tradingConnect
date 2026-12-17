import os

os.environ.setdefault("DB_ENCRYPTION_KEY", "unit-test-key-not-used-for-db")

from trading.strategy_position_ownership import active_strategy_symbols


def test_only_active_live_strategy_trades_are_excluded():
    class Db:
        def execute(self, _query, _params):
            return [("NIFTY26D2225600CE",), (" nifty26d2225500pe ",), (None,)]

    assert active_strategy_symbols(Db(), 1) == {
        "NIFTY26D2225600CE", "NIFTY26D2225500PE"
    }
