"""Long benches run under the same memory watch as missions.

A bench does not start on a machine already short of memory, drops a reply when memory turns critical, and stops
between two runs, saying why, if freeing the model does not bring memory back. The rows already written stay.
"""
import sys
from contextlib import contextmanager
from potklin.watchdog import ResourceSuspend, Watchdog, classify

# The exit code of a bench that stopped, or would not start, for lack of memory or readiness.
STOPPED = 3


class BenchWatch:
    def __init__(self, dog):
        self.dog = dog

    def admit(self):
        """Stricter than during a run: a model is about to be loaded, so any pressure already refuses the start."""
        level, reasons = classify(self.dog.sample(), self.dog.thresholds)
        if level != "ok":
            raise ResourceSuspend(f"memory {level} before the start: " + "; ".join(reasons))

    def guard(self, client):
        client.abort = self.dog.critical
        return client

    def between(self, release=None):
        self.dog.gate(release)


@contextmanager
def watching(make=Watchdog):
    dog = make(on_event=lambda kind, text: print(text, file=sys.stderr, flush=True)).start()
    try:
        yield BenchWatch(dog)
    finally:
        dog.stop()
