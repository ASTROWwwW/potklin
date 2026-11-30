"""Ceilings on a whole mission: wall-clock time, and how much its workspace may grow."""
import time
from pathlib import Path
from . import tree

MAX_SECONDS = 86_400
MAX_DISK_BYTES = 100 * 2**30
# Walking a large workspace costs time, so growth is measured at most this often while a command runs.
DISK_INTERVAL = 2.0


def size_of(root):
    total = 0
    for _, path in tree.walk(root, frozenset()):
        try:
            total += path.lstat().st_size
        except FileNotFoundError:
            pass
    return total


class Limits:
    def __init__(self, root, max_seconds, max_disk_bytes, spent=0.0, baseline=None):
        if not 1 <= max_seconds <= MAX_SECONDS or not 1 <= max_disk_bytes <= MAX_DISK_BYTES:
            raise ValueError("mission limits are out of range")
        self.root = None if root is None else Path(root)
        self.max_seconds, self.max_disk_bytes = max_seconds, max_disk_bytes
        self.started = time.monotonic() - spent
        self.baseline = baseline if baseline is not None else (0 if self.root is None else size_of(self.root))
        self.reason = None
        self.measured = 0.0

    def spent(self):
        return time.monotonic() - self.started

    def remaining(self):
        return max(0.0, self.max_seconds - self.spent())

    def breached(self, disk=True):
        """The reason a ceiling was crossed, or None. Once crossed it stays crossed."""
        if self.reason:
            return self.reason
        if self.remaining() <= 0:
            self.reason = f"the mission used its {self.max_seconds} s of time"
        elif disk and self.root is not None:
            self.measured = time.monotonic()
            try:
                grown = size_of(self.root) - self.baseline
            except OSError as error:
                self.reason = f"disk use can no longer be measured: {error}"
            else:
                if grown > self.max_disk_bytes:
                    self.reason = (f"the workspace grew by {grown // 2**20} MiB, over the disk ceiling of "
                                   f"{self.max_disk_bytes // 2**20} MiB")
        return self.reason

    def breached_while_running(self):
        """The cheap form polled while a command runs."""
        return self.breached(disk=time.monotonic() - self.measured >= DISK_INTERVAL)
