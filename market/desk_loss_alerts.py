"""Trading Desk loss reminders; overrides never silence notifications."""
from datetime import timedelta
from html import escape
import math
from sqlalchemy import text

from market.portfolio_summary import groww_snapshot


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
    kite_pnl = float(funds['current_pnl'])
    combined = kite_pnl + float(groww['current_pnl']) if groww is not None and groww['current_pnl'] is not None else None
    if combined is not None and not math.isfinite(combined):
        combined = None
    if combined is None:
        message = ('⚠️ <b>Portfolio loss monitoring incomplete</b>\n'
                   'Groww live P&amp;L is unavailable. Combined loss cannot be verified.\n'
                   f'Kite session P&amp;L: ₹{kite_pnl:,.2f}\nDaily loss limit: ₹{limit:,.2f}')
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
                   f'Kite: ₹{kite_pnl:,.2f} | Groww: ₹{groww["current_pnl"]:,.2f}\n'
                   f'Combined realised + open P&amp;L: ₹{combined:,.2f}\n'
                   f'Daily loss limit: ₹{limit:,.2f}\n'
                   'Pause new risk and review exposure. Reminder repeats every five minutes while breached.\n'
                   + (f'Risk override active until {escape(str(override))}; reminders remain active.\n'
                      if override else 'A 30-minute trading override requires reasons in Risk Override.\n')
                   + '\n' + escape(hint))
    if alerter.send(message):
        state['desk_loss_alert_at'] = now.isoformat()
