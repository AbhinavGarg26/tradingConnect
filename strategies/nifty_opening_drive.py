"""One simulated NIFTY directional trade in the opening candle. No broker orders."""
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
STRATEGY_NAME = "nifty_opening_drive"
STRATEGY_VERSION = "v1"
SETUPS = ("direction", "impulse", "controlled", "expansion", "rejection", "fade", "breakout")


@dataclass(frozen=True)
class Window:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal

    def merge(self, other):
        return Window(self.open, max(self.high, other.high), min(self.low, other.low), other.close)


@dataclass(frozen=True)
class Trail:
    """Distances in index points. Apply a completed 15-second extreme to the next interval."""
    arm: int
    distance: int
    tighten_at: int
    tight_distance: int

    def __post_init__(self):
        if any(type(x) is not int or x <= 0 for x in vars(self).values()):
            raise ValueError("Trailing distances must be positive integers")
        if self.tighten_at <= self.arm or self.tight_distance > self.distance:
            raise ValueError("Second stage must follow activation and cannot widen the stop")

    def update(self, entry, sign, stop, extreme):
        gain = sign * (extreme - entry)
        if gain < self.arm:
            return stop
        gap = self.tight_distance if gain >= self.tighten_at else self.distance
        locked = max(sign * (stop-entry), 0, gain-gap)
        return entry + sign * locked


@dataclass(frozen=True)
class Rule:
    wait_seconds: int = 60
    setup: str = "rejection"
    stop: int = 10
    target: int | None = 100
    trail: Trail | None = None
    cutoff: time = time(9, 30)

    def __post_init__(self):
        if self.setup not in SETUPS:
            raise ValueError("Unknown opening setup")
        if type(self.wait_seconds) is not int or not 5 <= self.wait_seconds <= 300:
            raise ValueError("Wait must be 5–300 seconds")
        if self.setup == "breakout" and self.wait_seconds <= 60:
            raise ValueError("Breakout needs a completed first minute and a later close")
        if type(self.stop) is not int or self.stop <= 0 or (
                self.target is not None and (type(self.target) is not int or self.target <= 0)):
            raise ValueError("Positive integer stop and target required")
        if self.trail is not None and (self.target is not None or not isinstance(self.trail, Trail)):
            raise ValueError("Use a trailing stop without a fixed target")
        if self.cutoff not in (time(9, 30), time(9, 45), time(10)):
            raise ValueError("Unsupported opening drive cutoff")

    def direction(self, bar, first_minute=None):
        """Use only the window that has already closed. +1 CE, -1 PE, 0 skip."""
        body = bar.close - bar.open
        side = (body > 0) - (body < 0)
        span = bar.high - bar.low
        if self.setup == "direction":
            return side
        if self.setup == "breakout":
            if first_minute is None:
                raise ValueError("First minute missing")
            if bar.close >= first_minute.high + 2 and body >= 10:
                return 1
            if bar.close <= first_minute.low - 2 and body <= -10:
                return -1
            return 0
        if self.setup == "rejection":
            # A long wick with a close back inside the opposite quarter.
            if span >= 30:
                if (min(bar.open, bar.close) - bar.low) * 2 >= span and (bar.high - bar.close) * 4 <= span:
                    return 1
                if (bar.high - max(bar.open, bar.close)) * 2 >= span and (bar.close - bar.low) * 4 <= span:
                    return -1
            return 0
        if abs(body) < 10 or abs(body) * 5 < span * 3:
            return 0
        if self.setup == "controlled" and abs(body) > 30:
            return 0
        if self.setup == "expansion" and span < 40:
            return 0
        return -side if self.setup == "fade" else side


OPENING_TRAIL = Rule(wait_seconds=15, setup="impulse", stop=10, target=None,
                     trail=Trail(50, 40, 125, 15), cutoff=time(10))


@dataclass(frozen=True)
class Signal:
    time: datetime
    action: str
    price: Decimal
    stop: Decimal
    target: Decimal | None
    reason: str


class OpeningDrive:
    """One session per instance. Paper fills use observed prices, including gaps."""
    MAX_GAP = timedelta(seconds=5)

    def __init__(self, day, rule=Rule()):
        self.rule = rule
        self.start = datetime.combine(day, time(9, 15), IST)
        self.decision = self.start + timedelta(seconds=rule.wait_seconds)
        self.end = datetime.combine(day, rule.cutoff, IST)
        self.last = None
        self.window = self.first_minute = None
        self.entry = None
        self.stop = self.best = self.bucket = None
        self.done = None
        self.feed_gap = False

    def on_tick(self, stamp, price):
        if stamp.tzinfo is None:
            raise ValueError("Timezone-aware time required")
        now = stamp.astimezone(IST)
        if now.date() != self.start.date() or (self.last and now < self.last):
            raise ValueError("Expected chronological quotes for this session")
        if self.done or now < self.start:
            return None
        price = Decimal(str(price))
        if not price.is_finite() or price <= 0:
            raise ValueError("Invalid NIFTY price")
        gap = now - (self.last or self.start)
        self.last = now
        if self.entry:
            self.feed_gap |= gap > self.MAX_GAP
            order = self.entry
            sign = 1 if order.action == "BUY_CE" else -1
            bucket = (now - self.start) // timedelta(seconds=15)
            if self.rule.trail and bucket != self.bucket and now < self.end:
                self.stop = self.rule.trail.update(order.price, sign, self.stop, self.best)
                self.bucket = bucket
            if now >= self.end:
                self.done = "time"
            elif sign * (price - self.stop) <= 0:
                self.done = "trail" if self.stop != order.stop else "stop"
            elif order.target is not None and sign * (price - order.target) >= 0:
                self.done = "target"
            else:
                if sign * (price - self.best) > 0:
                    self.best = price
                return None
            return Signal(now, "EXIT_" + order.action[-2:], price, self.stop, order.target, self.done)

        if gap > self.MAX_GAP or (self.window is None and gap > timedelta(seconds=2)):
            self.done = "missing_open_or_gap"
        elif now < self.decision:
            tick = Window(price, price, price, price)
            self.window = self.window.merge(tick) if self.window else tick
            if now < self.start + timedelta(minutes=1):
                self.first_minute = self.window
        elif self.window is None or now - self.decision > timedelta(seconds=2):
            self.done = "late_decision"
        else:
            direction = self.rule.direction(self.window, self.first_minute)
            if not direction:
                self.done = "no_setup"
                return None
            self.stop = price - direction * self.rule.stop
            self.best = price
            self.bucket = (now - self.start) // timedelta(seconds=15)
            target = None if self.rule.target is None else price + direction * self.rule.target
            self.entry = Signal(now, "BUY_CE" if direction > 0 else "BUY_PE", price,
                                self.stop, target, self.rule.setup)
            return self.entry
        return None
