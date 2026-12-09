"""Schedule read-only candle fetches at closes and safely back off on Kite 429s."""
from datetime import timedelta


class ClosedCandlePoller:
    def __init__(self,minutes=15,grace_seconds=5,retry_budget_seconds=90):
        self.minutes=minutes;self.grace_seconds=grace_seconds
        self.retry_budget=timedelta(seconds=retry_budget_seconds) if retry_budget_seconds is not None else None
        self.last_success=None;self.retry_at=None;self.first_failure=None;self.failures=0

    def slot(self,now):
        opening=now.replace(hour=9,minute=15,second=0,microsecond=0)
        number=int((now-opening-timedelta(seconds=self.grace_seconds)).total_seconds()//(self.minutes*60))
        return (now.date(),number) if number>=1 else None

    def due(self,now):
        slot=self.slot(now)
        return slot is not None and slot!=self.last_success and (self.retry_at is None or now>=self.retry_at)

    def success(self,now):
        self.last_success=self.slot(now)
        self.retry_at=self.first_failure=None;self.failures=0

    def rate_limited(self,now):
        if self.first_failure is None:self.first_failure=now
        if self.retry_budget is not None and now-self.first_failure>=self.retry_budget:
            raise RuntimeError('Candle reads remained unavailable; stop and reconcile rather than trade stale signals')
        delay=min(10*2**min(self.failures,2),40)
        self.failures+=1;self.retry_at=now+timedelta(seconds=delay)
        return delay


def is_rate_limit(exc):
    """Recognise both Kite's status-code and message-only rate-limit errors."""
    if getattr(exc, 'code', None) == 429 or getattr(exc, 'status_code', None) == 429:
        return True
    return 'too many request' in str(exc).lower() or 'rate limit' in str(exc).lower()


class RateLimitCooldown:
    """Bound broker reads after a 429 without ever retrying an order submission.

    The caller owns the retry loop.  This class merely supplies a shared,
    conservative 10/20/40/60-second cooldown and is reset after a successful
    broker interaction.
    """
    def __init__(self):
        self.retry_at = None
        self.failures = 0

    def ready(self, now):
        return self.retry_at is None or now >= self.retry_at

    def rate_limited(self, now):
        delay = min(10 * 2 ** min(self.failures, 3), 60)
        self.failures += 1
        self.retry_at = now + timedelta(seconds=delay)
        return delay

    def success(self):
        self.retry_at = None
        self.failures = 0
