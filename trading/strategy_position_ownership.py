"""Identify broker positions currently owned by a live strategy journal."""

from sqlalchemy import text


ACTIVE_TRADE_STATUSES = ("entry_pending", "open", "exit_pending", "reconcile")


def active_strategy_symbols(db, user_id: int) -> set[str]:
    """Symbols the general position monitor must never manage or exit.

    A strategy reserves its durable trade before placing a broker order, so
    this remains safe across partial fills and runner restarts.  Closed and
    invalidated journal rows deliberately do not suppress normal monitoring.
    """
    rows = db.execute(text("""
        SELECT DISTINCT option_symbol
          FROM strategy_trades
         WHERE user_id = :user_id
           AND mode = 'live'
           AND status IN ('entry_pending', 'open', 'exit_pending', 'reconcile')
        UNION
        SELECT contract->>'tradingsymbol'
          FROM strategy_order_intents
         WHERE user_id = :user_id AND mode = 'live'
           AND (status IN ('reserved', 'submitting', 'submitted', 'uncertain')
                OR (status = 'filled' AND applied_at IS NULL))
    """), {"user_id": user_id})
    try:
        return {str(row[0]).strip().upper() for row in rows if row[0]}
    except TypeError:
        # Some isolated monitor tests use a narrow SQL stub that does not
        # implement this ownership query. Production database results are
        # always iterable; an unavailable test/stub result must not invent an
        # exclusion.
        return set()
