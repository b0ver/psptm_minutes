"""Fail closed on unknown, stale or discontinuous admitted-room evidence."""
import math


class KnownEmpty:
    SECONDS = 120
    MAX_SAMPLE_GAP = 10

    def __init__(self):
        self.reset()

    def reset(self):
        self.since = self.last = None

    def observe(self, sample, at):
        valid_number = lambda value: type(value) in (int, float) and math.isfinite(value)
        seconds = sample.get('seconds') if isinstance(sample, dict) else None
        if (not valid_number(at) or not isinstance(sample, dict) or
                type(sample.get('version')) is not int or sample['version'] != 1 or
                sample.get('status') != 'only_bot' or not valid_number(seconds) or seconds < 0):
            self.reset()
            return False
        if self.last is None or at < self.last or at - self.last > self.MAX_SAMPLE_GAP:
            self.since = at
        self.last = at
        # Both clocks must agree: DOM continuity catches a person returning
        # between polls; monotonic Python continuity catches a hung UI request.
        return min(at - self.since, seconds) >= self.SECONDS


class Departure:
    """One instance per admitted recording. A bot waiting for guests must stay."""

    def __init__(self, clock, enabled):
        self.clock = clock
        self.enabled = enabled
        self.seen_other = False
        self.reset()

    def reset(self):
        self.clock.reset()
        self.status = 'unknown'
        self.seconds = 0
        self.due = False

    def observe(self, sample, at):
        valid = (
            isinstance(sample, dict)
            and type(sample.get('version')) is int
            and sample['version'] == 1
            and type(sample.get('seconds')) in (int, float)
            and math.isfinite(sample['seconds'])
            and sample['seconds'] >= 0
            and math.isfinite(at)
        )
        if not valid or sample.get('status') not in ('occupied', 'only_bot'):
            self.reset()
            return False
        self.status = sample['status']
        if self.status == 'occupied':
            self.seen_other = True
        if not self.seen_other or self.status == 'occupied':
            self.clock.reset()
            self.seconds = 0
            self.due = False
            return False
        self.due = self.clock.observe(sample, at)
        self.seconds = int(min(sample['seconds'], self.clock.last - self.clock.since))
        return self.enabled and self.due

    def snapshot(self):
        return dict(auto_leave_enabled=self.enabled, occupancy=self.status,
                    seen_other=self.seen_other, alone_seconds=self.seconds,
                    auto_leave_due=self.due)
