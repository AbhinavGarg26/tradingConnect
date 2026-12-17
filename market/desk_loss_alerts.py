"""Trading Desk loss reminders; overrides never silence notifications."""
from datetime import datetime, time, timedelta
from html import escape
import math
from sqlalchemy import text

from market.portfolio_summary import groww_snapshot


def recorded_session_charges(db, user_id, now):
    """Charges on journal rows entered today, grouped by broker.

    Carried positions have entry and exit charges combined in one field, so
    their current-session portion cannot be identified reliably.
    """
    rows = db.execute(text('''SELECT el.provider,
        COALESCE(SUM(CASE WHEN mt.entry_time >= :start THEN mt.total_charges ELSE 0 END), 0) AS charges,
        COUNT(*) FILTER (WHERE mt.total_charges IS NULL OR mt.entry_time < :start) AS incomplete
        FROM market_trades mt JOIN exchange_links el ON el.id=mt.exchange_link_id
        WHERE mt.user_id=:user AND el.user_id=:user AND el.provider IN ('zerodha','groww')
          AND mt.entry_time < :end AND (mt.entry_time >= :start OR mt.exit_time >= :start OR mt.status='OPEN')
        GROUP BY el.provider'''), {'user': user_id, 'start': datetime.combine(now.date(), time.min),
                                   'end': now.replace(tzinfo=None)}).mappings()
    return {row['provider']: (float(row['charges']), int(row['incomplete'])) for row in rows}


def direction_hint(kite, now):
    """Use five completed NIFTY minutes, never an unfinished candle."""
    end = now.replace(second=0, microsecond=0)
    rows = kite.historical_data(256265, end - timedelta(minutes=5), end, 'minute')
    rows = sorted((r for r in rows if r['date'] < end), key=lambda r: r['date'])
    if len(rows) != 5 or any(rows[i]['date'] - rows[i-1]['date'] != timedelta(minutes=1)
                             for i in range(1, 5)) or rows[-1]['date'] != end-timedelta(minutes=1):
        return 'Direction review unavailable: incomplete one-minute candles.'
    closes = [float(r['close']) for r in rows]
    if not all(math.isfinite(v) for v in closes):
        return 'Direction review unavailable: invalid candles.'
    falling = all(a > b for a, b in zip(closes, closes[1:]))
    rising = all(a < b for a, b in zip(closes, closes[1:]))
    if falling:
        return ('NIFTY: five completed one-minute closes are falling. Long calls and short puts '
                'are bullish exposure: review them. Consider bearish setups only after confirmation; '
                'do not reverse automatically or increase risk to recover losses.')
    if rising:
        return ('NIFTY: five completed one-minute closes are rising. Long puts and short calls '
                'are bearish exposure: review them. Consider bullish setups only after confirmation; '
                'do not reverse automatically or increase risk to recover losses.')
    return 'NIFTY one-minute direction is mixed. Wait for a clear setup; avoid chasing a reversal.'


def evaluate_desk_loss(db, user_id, kite, funds, state, now, alerter):
    limit = db.execute(text('''SELECT loss_limit FROM trading_desk_limits
        WHERE user_id=:user AND trading_date=:day'''),
        {'user': user_id, 'day': now.date()}).scalar()
    # Match the Trading Desk default when today's limit has not been saved.
    limit = float(limit) if limit is not None else 4000.0
    if not math.isfinite(limit) or limit <= 0:
        return
    last = state.get('desk_loss_alert_at')
    if last:
        from market.account_risk import _due
        if not _due(last, timedelta(minutes=5), now):
            return
    try:
        groww = groww_snapshot(db, user_id, kite=kite)
    except Exception:
        groww = None
    charges = recorded_session_charges(db, user_id, now)
    kite_charges, kite_incomplete = charges.get('zerodha', (0.0, 0))
    groww_charges, groww_incomplete = charges.get('groww', (0.0, 0))
    kite_pnl = float(funds['current_pnl']) - kite_charges
    groww_pnl = float(groww['current_pnl']) - groww_charges if groww is not None and groww['current_pnl'] is not None else None
    combined = kite_pnl + groww_pnl if groww_pnl is not None else None
    charge_note = ('P&amp;L deducts recorded journal charges; unreported fees and unsynced trades may be missing.'
                   + (' Carried or missing-charge trades need review.' if kite_incomplete or groww_incomplete else ''))
    if combined is not None and not math.isfinite(combined):
        combined = None
    if combined is None:
        message = ('⚠️ <b>Portfolio loss monitoring incomplete</b>\n'
                   'Groww live P&amp;L is unavailable. Combined loss cannot be verified.\n'
                   f'Kite after recorded charges: ₹{kite_pnl:,.2f}\nDaily loss limit: ₹{limit:,.2f}\n{charge_note}')
    elif combined > -limit:
        return
    else:
        override = db.execute(text('''SELECT expires_at FROM risk_overrides
            WHERE user_id=:user AND kind='trading_lock' AND revoked_at IS NULL
              AND starts_at<=:now AND expires_at>:now ORDER BY expires_at DESC LIMIT 1'''),
            {'user': user_id, 'now': now}).scalar()
        try:
            hint = direction_hint(kite, now)
        except Exception:
            hint = 'Direction review unavailable: fresh one-minute candles could not be loaded.'
        message = ('🚨 <b>Trading Desk daily loss limit breached</b>\n'
                   f'Kite: ₹{kite_pnl:,.2f} (charges ₹{kite_charges:,.2f}) | Groww: ₹{groww_pnl:,.2f} (charges ₹{groww_charges:,.2f})\n'
                   f'Combined realised + open P&amp;L after recorded charges: ₹{combined:,.2f}\n'
                   f'{charge_note}\n'
                   f'Daily loss limit: ₹{limit:,.2f}\n'
                   'Pause new risk and review exposure. Reminder repeats every five minutes while breached.\n'
                   + (f'Risk override active until {escape(str(override))}; reminders remain active.\n'
                      if override else 'A 30-minute trading override requires reasons in Risk Override.\n')
                   + '\n' + escape(hint))
    if alerter.send(message):
        state['desk_loss_alert_at'] = now.isoformat()
