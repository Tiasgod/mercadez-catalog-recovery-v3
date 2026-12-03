"""Cooperative deadline with time reserved for synchronization and reporting."""
import math
import os
import signal
import time


class BudgetExpired(Exception):
    pass


class Budget:
    def __init__(self, seconds=None):
        self.deadline = time.monotonic() + seconds if seconds is not None else float('inf')
        self.stopped = False

    def stop(self, *_):
        self.stopped = True

    def remaining(self):
        return 0.0 if self.stopped else max(0.0, self.deadline - time.monotonic())

    def expired(self):
        return self.remaining() <= 0

    def ensure(self):
        if self.expired():
            raise BudgetExpired('Orcamento de tempo encerrado')

    def timeout_ms(self, maximum=60000):
        self.ensure()
        return max(1, int(min(maximum, self.remaining() * 1000)))

    @classmethod
    def from_env(cls):
        seconds = float(os.getenv('SCRAPER_BUDGET_SECONDS', '18900'))
        end = os.getenv('SCRAPER_DEADLINE_EPOCH')
        if end:
            seconds = min(seconds, float(end) - time.time())
        if not math.isfinite(seconds):
            raise ValueError('Orcamento de tempo invalido')
        budget = cls(max(0, seconds))
        signal.signal(signal.SIGTERM, budget.stop)
        signal.signal(signal.SIGINT, budget.stop)
        return budget
