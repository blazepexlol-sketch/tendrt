"""Coordinate concurrent requests and recovery for each origin."""
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
from threading import Condition
from time import monotonic, time

def retry_seconds(value):
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - time())
        except (ValueError, TypeError, OverflowError):
            return 0

class Origin:
    def __init__(self):
        self.active = self.successes = 0
        self.limit = 2
        self.next = 0.

class Throttle:
    def __init__(self, interval, maximum=4):
        self.interval, self.maximum = interval, maximum
        self.cv, self.origins = Condition(), {}
        self.errors = 0

    @contextmanager
    def slot(self, host):
        with self.cv:
            state = self.origins.setdefault(host, Origin())
            while True:
                delay = state.next - monotonic()
                if delay > 30:
                    from app.core.network import SourceError
                    raise SourceError(f"Источник попросил повторить через {int(delay)+1} с", 429)
                if state.active < state.limit and delay <= 0:
                    break
                self.cv.wait(delay if delay > 0 else None)
            state.active += 1
            state.next = monotonic() + self.interval
        try:
            yield
        finally:
            with self.cv:
                state.active -= 1
                self.cv.notify_all()

    def feedback(self, host, status, retry_after=None):
        with self.cv:
            state = self.origins[host]
            if status == 0 or status >= 400:
                self.errors += 1
            if status in {0, 403, 429, 500, 502, 503, 504}:
                state.limit = max(1, state.limit // 2)
                state.successes = 0
                state.next = max(state.next, monotonic() + max(1, retry_seconds(retry_after)))
            elif 200 <= status < 400:
                state.successes += 1
                if state.successes >= 8:
                    state.limit = min(self.maximum, state.limit + 1)
                    state.successes = 0
            self.cv.notify_all()
