"""Resolve the true current open-leg entry price from Kite executions."""

from __future__ import annotations

from analytics.trade_reconciliation import aggregate_order_executions, build_fifo_trade_rows
from market.overnight_protection import carried_entry_price


class ExecutionQuantityMismatch(RuntimeError):
    """The execution ledger and broker snapshot disagree."""


class CurrentEntryPriceTracker:
    def __init__(self):
        self._cache: dict[str, tuple[tuple, float]] = {}

    @staticmethod
    def position_key(position: dict) -> str:
        return ":".join(str(position.get(key, "")) for key in (
            "exchange", "tradingsymbol", "product"
        ))

    @staticmethod
    def marker(position: dict) -> tuple:
        return (
            int(position.get("buy_quantity") or 0),
            round(float(position.get("buy_value") or 0), 4),
            int(position.get("sell_quantity") or 0),
            round(float(position.get("sell_value") or 0), 4),
            int(position.get("quantity") or 0),
        )

    def resolve(self, kite, position: dict, *, allow_overnight_fallback: bool = False) -> tuple[float, bool]:
        """Return FIFO open-leg average and whether broker executions changed."""
        key = self.position_key(position)
        marker = self.marker(position) + ("execution",)
        cached = self._cache.get(key)
        if cached and cached[0] == marker:
            return cached[1], False

        # FIFO journal rows omit product. Isolate the broker position before
        # replay so simultaneous NRML and MIS holdings never share a basis.
        fills = (fill for fill in kite.trades() if self.position_key(fill) == key)
        rows = build_fifo_trade_rows(aggregate_order_executions(fills))
        expected_quantity = int(position.get("quantity") or 0)
        expected_side = "BUY" if expected_quantity > 0 else "SELL"
        matching = [
            row for row in rows
            if row["status"] == "OPEN"
            and row["trade_type"] == expected_side
            and row["tradingsymbol"] == position["tradingsymbol"]
        ]
        total_qty = sum(int(row["quantity"]) for row in matching)
        expected_qty = abs(expected_quantity)
        if expected_qty == 0 or total_qty != expected_qty:
            fallback = carried_entry_price(position) if allow_overnight_fallback else None
            if fallback is not None:
                marker = self.marker(position) + ("overnight", round(fallback, 4))
                cached = self._cache.get(key)
                changed = cached is not None and cached[0] != marker
                self._cache[key] = (marker, round(fallback, 4))
                return round(fallback, 4), changed
            raise ExecutionQuantityMismatch(
                f"execution ledger quantity {total_qty} != broker position {expected_qty}"
            )
        price = sum(float(row["entry_price"]) * int(row["quantity"]) for row in matching) / total_qty
        changed = cached is not None and cached[0] != marker
        self._cache[key] = (marker, round(price, 4))
        return round(price, 4), changed

    def remove_missing(self, active_keys: set[str]) -> None:
        for key in set(self._cache) - active_keys:
            self._cache.pop(key, None)
