"""Per-request wall-clock budget; never changes provider quota or policy caps."""
from __future__ import annotations
import math
import subprocess
import time


class DeadlineExceeded(subprocess.TimeoutExpired):
    def __init__(self, total_seconds):
        super().__init__('managed-request', total_seconds, output='', stderr='Managed request deadline exhausted; inspect effects before retry.')


class Budget:
    def __init__(self, total_seconds=1200, started_monotonic=None):
        if type(total_seconds) is not int or not 10 <= total_seconds <= 1200:
            raise ValueError('Managed timeout_seconds must be an integer between 10 and 1200')
        started = time.monotonic() if started_monotonic is None else started_monotonic
        if type(started) not in (int, float) or not math.isfinite(started):
            raise ValueError('Invalid monotonic request start')
        self.total_seconds = total_seconds
        self.started_monotonic = float(started)

    def elapsed(self):
        return max(0.0, time.monotonic() - self.started_monotonic)

    def remaining(self, reserve_seconds=5):
        if type(reserve_seconds) not in (int, float) or not math.isfinite(reserve_seconds) or not 0 <= reserve_seconds <= self.total_seconds:
            raise ValueError('Invalid request cleanup reserve')
        remaining = self.total_seconds - self.elapsed() - reserve_seconds
        if remaining <= 0:
            raise DeadlineExceeded(self.total_seconds)
        return remaining

    def worker_timeout(self, maximum_seconds=None):
        remaining = self.remaining(reserve_seconds=5)
        if maximum_seconds is not None:
            if type(maximum_seconds) not in (int, float) or not math.isfinite(maximum_seconds) or maximum_seconds <= 0:
                raise ValueError('Invalid worker timeout ceiling')
            remaining = min(remaining, maximum_seconds)
        result = int(remaining)
        if result < 1:
            raise DeadlineExceeded(self.total_seconds)
        return result

    def metadata(self):
        return {'timeout_seconds': self.total_seconds,
                'deadline_scope': 'request_before_preparation_and_bridge',
                'cleanup_reserve_seconds': 5,
                'request_elapsed_seconds': round(self.elapsed(), 3),
                'quota_caps_changed': False}
