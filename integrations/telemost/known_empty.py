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
