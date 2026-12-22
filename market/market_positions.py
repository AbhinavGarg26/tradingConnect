from database.live_market_state import (
    prune_inactive_position_risk,
    sync_instrument_live_state,
    sync_position_risk_state,
)
from market.market_exit import MarketExitExecutor
from market.entry_price_tracker import CurrentEntryPriceTracker, ExecutionQuantityMismatch
from market.position_ltp_stream import PositionLtpStream
from market.position_stops import PositionStopTracker, position_pnl_amount, position_pnl_pct
from market.overnight_protection import carried_entry_price, overnight_protection_active


ATR_MULTIPLIER = 1.5
MIN_ATR_CANDLES = 3


def _atr_trail_distance_pct(candles: list[dict], entry_price: float) -> float | None:
    """Return 1.5x ATR as entry-price percentage using completed 1m candles only."""
    completed = [candle for candle in candles if candle.get("is_complete")]
    if len(completed) < MIN_ATR_CANDLES or entry_price <= 0:
        return None

    true_ranges = []
    previous_close = None
    for candle in completed:
        high = float(candle["high"])
        low = float(candle["low"])
        ranges = [high - low]
        if previous_close is not None:
            ranges.extend((abs(high - previous_close), abs(low - previous_close)))
        true_ranges.append(max(ranges))
        previous_close = float(candle["close"])

    atr = sum(true_ranges) / len(true_ranges)
    return max(2.5, (ATR_MULTIPLIER * atr / entry_price) * 100)


def _confirmed_flat(kite, position_key):
    """Require an explicit flat row before dismissing an outdated snapshot."""
    try:
        rows = [p for p in kite.positions()["net"] if _position_key(p) == position_key]
        return len(rows) == 1 and int(rows[0]["quantity"]) == 0
    except Exception:
        return False


def _position_key(position: dict) -> str:
    return ":".join([
        str(position.get("exchange", "")),
        str(position.get("tradingsymbol", "")),
        str(position.get("product", "")),
    ])


def _rest_ltp_fallback(kite, positions: list[dict], missing_tokens: set[int]) -> dict[int, float]:
    """Fetch missing/stale prices in one quote call; never use positions.last_price."""
    instruments = [
        f"{position['exchange']}:{position['tradingsymbol']}"
        for position in positions
        if int(position.get("instrument_token", 0)) in missing_tokens
    ]
    if not instruments:
        return {}

    quotes = kite.ltp(instruments)
    result = {}
    for position in positions:
        token = int(position.get("instrument_token", 0))
        if token not in missing_tokens:
            continue
        key = f"{position['exchange']}:{position['tradingsymbol']}"
        quote = quotes.get(key, {})
        if quote.get("last_price") is not None:
            result[token] = float(quote["last_price"])
    return result


def process_open_positions(
    ignore_symbol,
    pct_loss,
    logger,
    kite,
    db,
    price_stream: PositionLtpStream,
    stop_tracker: PositionStopTracker,
    exit_executor: MarketExitExecutor,
    entry_price_tracker: CurrentEntryPriceTracker,
    publish_live_state: bool = False,
    auto_exit_enabled: bool = False,
    recovery_gtt_executor=None,
    positions_response: dict | None = None,
    max_loss_amount: float | None = None,
    stop_loss_override_symbols: set[str] | None = None,
    strategy_owned_symbols: set[str] | None = None,
    now=None,
):
    if positions_response is None:
        positions_response = kite.positions()
    net_positions = positions_response.get("net", [])
    open_positions = [position for position in net_positions if position["quantity"] != 0]
    active_keys = {_position_key(position) for position in open_positions}

    if publish_live_state:
        try:
            with db.begin_nested():
                prune_inactive_position_risk(db, active_keys)
        except Exception as exc:
            logger.error("Live position-state cleanup failed: %s", exc)

    if not open_positions:
        price_stream.update_tokens([])
        stop_tracker.remove_missing(set())
        exit_executor.remove_missing(set())
        entry_price_tracker.remove_missing(set())
        logger.info("No open positions found.")
        return 0

    tokens = {int(position["instrument_token"]) for position in open_positions}
    price_stream.update_tokens(tokens)
    live_prices = {token: price_stream.get_price(token) for token in tokens}
    missing_tokens = {token for token, price in live_prices.items() if price is None}
    if missing_tokens:
        try:
            fallback_prices = _rest_ltp_fallback(kite, open_positions, missing_tokens)
            live_prices.update(fallback_prices)
            price_stream.record_rest_prices(fallback_prices)
        except Exception as exc:
            logger.error("Fresh REST LTP fallback failed: %s", exc)

    stop_tracker.remove_missing(active_keys)
    exit_executor.remove_missing(active_keys)
    entry_price_tracker.remove_missing(active_keys)

    for position in open_positions:
        symbol = str(position["tradingsymbol"]).strip().upper()
        if symbol in (strategy_owned_symbols or set()):
            logger.info("[%s] Strategy-owned position excluded from general monitor", symbol)
            continue
        profit_rules_ignored = symbol in ignore_symbol
        stop_loss_overridden = symbol in (stop_loss_override_symbols or set())

        token = int(position["instrument_token"])
        ltp = live_prices.get(token)
        if ltp is None or ltp <= 0:
            logger.critical("[%s] No fresh WebSocket or REST LTP; stop cannot be evaluated", symbol)
            continue

        position_key = _position_key(position)
        overnight = carried_entry_price(position) is not None
        if overnight and not overnight_protection_active(now):
            logger.info("[%s] Carried-position stop protection begins at 09:30 IST", symbol)
            continue
        try:
            buy_price, entry_changed = entry_price_tracker.resolve(
                kite, position, allow_overnight_fallback=overnight
            )
        except Exception as exc:
            if isinstance(exc, ExecutionQuantityMismatch) and _confirmed_flat(kite, position_key):
                logger.info("[%s] Broker confirmed position closed during entry-price lookup", symbol)
                continue
            logger.critical("[%s] Cannot resolve execution-derived entry price: %s", symbol, exc)
            continue
        if entry_changed:
            stop_tracker.reset(position_key)
            exit_executor.reset_position(position_key)
            logger.warning("[%s] New broker execution lifecycle detected; stop state reset", symbol)

        # An ignored symbol never receives a new profit/recovery GTT. Its hard
        # percentage and rupee-loss limits remain active below.
        if recovery_gtt_executor is not None and not profit_rules_ignored:
            recovery_gtt_executor.process(db, position, buy_price, ltp)

        pnl_pct = position_pnl_pct(buy_price, ltp, position["quantity"])
        pnl_amount = position_pnl_amount(buy_price, ltp, position["quantity"])
        if pnl_pct is None or pnl_amount is None:
            logger.critical("[%s] Invalid entry, LTP, or quantity; stop cannot be evaluated", symbol)
            continue
        if publish_live_state:
            logger.info(
                "[%s] Qty: %s | Buy Avg: ₹%.2f | Live LTP: ₹%.2f | P&L: %.2f%%",
                symbol, position["quantity"], buy_price, ltp, pnl_pct,
            )

        if stop_loss_overridden:
            # A named, expiring, audited override intentionally bypasses both
            # software hard-loss boundaries. Broker-side SL/GTTs are untouched.
            logger.warning(
                "[%s] Temporary stop-loss override active; expires automatically", symbol
            )
            exit_reason = None
        elif profit_rules_ignored:
            logger.info(
                "[%s] Profit rules ignored by Market Config; hard loss limits remain active",
                symbol,
            )
            exit_reason = stop_tracker.evaluate_loss_only(
                position_key=position_key,
                pnl_pct=pnl_pct,
                hard_stop_loss_pct=pct_loss,
                pnl_amount=pnl_amount,
                max_loss_amount=max_loss_amount,
            )
        else:
            exit_reason = stop_tracker.evaluate(
                position_key=position_key,
                pnl_pct=pnl_pct,
                hard_stop_loss_pct=pct_loss,
                recent_prices=price_stream.recent_prices(token),
                broker_profit_floor=str(position.get("product", "")).upper() != "MIS",
                pnl_amount=pnl_amount,
                max_loss_amount=max_loss_amount,
            )
        if exit_reason and auto_exit_enabled:
            # A broker GTT may be protecting profit. Remove it only when a
            # software exit has actually won, never during ordinary monitoring.
            if not exit_executor.remove_legacy_gtts(position):
                logger.critical("[%s] Exit paused until broker GTT cleanup succeeds", symbol)
                continue
            stop_state = stop_tracker.snapshot(position_key) or {}
            target_pct = stop_state.get("profit_limit_target_pct")
            limit_price = (
                buy_price * (1 + float(target_pct) / 100)
                if target_pct is not None
                else None
            )
            exit_executor.exit_position(
                position,
                exit_reason,
                reference_price=ltp,
                limit_price=limit_price,
            )

        if publish_live_state:
            try:
                with db.begin_nested():
                    sync_instrument_live_state(
                        db,
                        price_stream,
                        entity_key=f"{position['exchange']}:{symbol}",
                        instrument_token=token,
                    )
                    stop_state = stop_tracker.snapshot(_position_key(position))
                    if stop_state:
                        sync_position_risk_state(
                            db,
                            position=position,
                            ltp=ltp,
                            buy_price=buy_price,
                            pnl_pct=pnl_pct,
                            hard_stop_loss_pct=pct_loss,
                            max_loss_amount=max_loss_amount,
                            stop_state=stop_state,
                            exit_reason=exit_reason,
                        )
            except Exception as exc:
                logger.error("[%s] Live-state publish failed: %s", symbol, exc)

    return len(open_positions)
