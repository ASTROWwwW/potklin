"""Ceilings on a whole mission: wall-clock time, and how much its workspace may grow."""
import os
import time
from pathlib import Path

MAX_SECONDS = 86_400
MAX_DISK_BYTES = 100 * 2**30
# Walking a large workspace costs time, so growth is measured at most this often while a command runs.
DISK_INTERVAL = 2.0


def transient(path):
    """A refusal that does not repeat, as for a folder being deleted, is churn rather than something unreadable."""
    if path is None:
        return False
    for attempt in range(2):
        try:
            if os.path.isdir(path):
                os.scandir(path).close()
            else:
                os.lstat(path)
            return True
        except FileNotFoundError:
            return True
        except OSError:
            if not attempt:
                time.sleep(0.05)
    return False


def size_of(root):
    """(bytes, partial). Folders that vanish during the walk are ordinary; ones that cannot be read make it partial.
    Links are not followed."""
    total, unread = 0, []

    def skipped(error):
        if not isinstance(error, FileNotFoundError) and not transient(error.filename):
            unread.append(error)

    for base, folders, names in os.walk(root, followlinks=False, onerror=skipped):
        folders[:] = [f for f in folders if not os.path.isjunction(os.path.join(base, f))]
        for name in names:
            try:
                total += os.lstat(os.path.join(base, name)).st_size
            except OSError as error:
                skipped(error)
    return total, bool(unread)


class Limits:
    def __init__(self, root, max_seconds, max_disk_bytes, spent=0.0, baseline=None):
        if not 1 <= max_seconds <= MAX_SECONDS or not 1 <= max_disk_bytes <= MAX_DISK_BYTES:
            raise ValueError("mission limits are out of range")
        self.root = None if root is None else Path(root)
        self.max_seconds, self.max_disk_bytes = max_seconds, max_disk_bytes
        self.started = time.monotonic() - spent
        # True once some part of the workspace could not be measured: the ceiling then proves less.
        self.partial = False
        self.baseline = baseline if baseline is not None else (0 if self.root is None else self.measure())
        self.reason = None
        self.measured = 0.0

    def measure(self):
        total, partial = size_of(self.root)
        self.partial = self.partial or partial
        return total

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
            grown = self.measure() - self.baseline
            if grown > self.max_disk_bytes:
                self.reason = (f"the workspace grew by {grown // 2**20} MiB, over the disk ceiling of "
                               f"{self.max_disk_bytes // 2**20} MiB")
        return self.reason

    def breached_while_running(self):
        """The cheap form polled while a command runs."""
        return self.breached(disk=time.monotonic() - self.measured >= DISK_INTERVAL)
