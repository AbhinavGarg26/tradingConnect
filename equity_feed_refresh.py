"""Off-session equity cache maintenance. No order or strategy execution."""
import logging
from datetime import datetime, timedelta, time
from zoneinfo import ZoneInfo
from nifty_15m_env import load_nifty_environment
from backtest.equity_universe import load_equity_universe
from backtest.smallcap_momentum_swing import load_database_data

IST = ZoneInfo("Asia/Kolkata")


def check_window():
    now = datetime.now(IST)
    if time(5) <= now.time() < time(15, 31):
        raise RuntimeError("Outside equity refresh window")
    return now


def main():
    load_nifty_environment()
    from trading.user_token import fetch_user_token
    now = check_window()
    end = now.date() - timedelta(days=int(now.hour < 5))
    symbols = load_equity_universe(("nifty500", "midcap150", "smallcap500"))
    kite, _ = fetch_user_token(logging.getLogger(__name__), 975447485)
    history = kite.historical_data
    def guarded_history(*args, **kwargs):
        check_window()
        return history(*args, **kwargs)
    kite.historical_data = guarded_history
    # The loader waits 350 ms after each response and commits per symbol.
    data = load_database_data(symbols, end - timedelta(days=40), end,
                              kite_factory=lambda: kite, skip_missing_instruments=True)
    latest = max(day for rows in data.values() for day, _ in rows)
    count = sum(bool(rows) and rows[-1][0] == latest for rows in data.values())
    print("latest", latest, "coverage", count, "universe", len(symbols), flush=True)
    if count < len(symbols) * .90 or (now.hour >= 15 and latest != end):
        raise RuntimeError("Equity daily coverage incomplete")


    refresh_candidates(kite, symbols, latest)


def refresh_candidates(kite, symbols, end):
    from backtest.smallcap_momentum_swing import summarize
    from backtest.nifty500_gap_up import daily_candidates
    from backtest.smallcap_momentum_intraday_confirmation_research import persist_bars
    from strategies.gap_up import StockGapConfig
    from trading.database import get_db
    from sqlalchemy import text
    from datetime import date
    data = load_database_data(symbols, end - timedelta(days=550), end, database_only=True)
    days = sorted({d for rows in data.values() for d, _ in rows})[-10:]
    baseline = summarize(data, requested_symbols=len(symbols),
                         universe_names=("nifty500", "midcap150", "smallcap500"))
    needed = {r["symbol"] for r in baseline["trade_log"] if date.fromisoformat(r["entry"]) in days}
    needed.update(r["symbol"] for r in daily_candidates(data, set(), price_only=True,
                                                       config=StockGapConfig()) if r["date"] in days)
    print("intraday candidates", len(needed), flush=True)
    if not needed:
        return
    tokens = {r["tradingsymbol"]: r["instrument_token"] for r in kite.instruments("NSE")
              if r["instrument_type"] == "EQ"}
    for symbol in sorted(needed):
        if symbol not in tokens:
            raise RuntimeError("Missing candidate instrument " + symbol)
        with get_db() as db:
            dates = db.execute(text("""SELECT captured_at::date FROM market_snapshots
                WHERE symbol=:s AND timeframe='15m' AND captured_at >= :start
                GROUP BY 1 HAVING count(*) >= 25"""),
                {"s": symbol, "start": days[0] - timedelta(days=45)}).scalars().all()
        missing = [d for d, _ in data[symbol] if d >= days[0] - timedelta(days=45) and d not in dates]
        if not missing:
            continue
        bars = kite.historical_data(tokens[symbol], min(missing), end, "15minute")
        valid = [bar for bar in bars if bar["date"].date() in missing]
        if not valid:
            raise RuntimeError("Empty intraday response " + symbol)
        with get_db() as db:
            persist_bars(db, symbol, valid)
        import time as clock
        clock.sleep(.36)


if __name__ == "__main__":
    main()
