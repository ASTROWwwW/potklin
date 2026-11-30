"""Watch memory for the whole of a mission, not only when the model loads.

Levels: `ok`, `pressure` and `critical`. A level is entered after consecutive readings, and left only after
several better ones, so one spike neither suspends a mission nor hides a real shortage. On a critical level the
mission stops between requests, saved and resumable.
"""
import threading
import time
from dataclasses import dataclass
from . import resources
from .pdh import Counters


class ResourceSuspend(RuntimeError):
    """The machine is too short of memory to go on safely. Nothing is lost: the run resumes later."""


@dataclass(frozen=True)
class Thresholds:
    commit_free_gb: tuple = (6.0, 1.5)
    ram_free_gb: tuple = (6.0, 2.0)
    vram_free_mb: int = 256
    pages_input_s: int = 5000

    def __post_init__(self):
        for warn, critical in (self.commit_free_gb, self.ram_free_gb):
            if not 0 <= critical <= warn:
                raise ValueError("a critical threshold lies between 0 and its warning threshold")


ENTER = {"pressure": 2, "critical": 2}
LEAVE = 3
RELIEFS = 2
RANK = {"ok": 0, "pressure": 1, "critical": 2}


def classify(sample, limits):
    """(level of this one reading, reasons)."""
    reasons, level = [], "ok"
    for key, (warn, critical) in (("commit_free_gb", limits.commit_free_gb), ("ram_free_gb", limits.ram_free_gb)):
        value = sample.get(key)
        if value is not None and value < warn:
            grade = "critical" if value < critical else "pressure"
            level = max(level, grade, key=RANK.get)
            reasons.append(f"{key} {value} below {critical if grade == 'critical' else warn}")
    if "vram_used_mb" in sample and "vram_total_mb" in sample \
            and sample["vram_total_mb"] - sample["vram_used_mb"] < limits.vram_free_mb:
        level = max(level, "pressure", key=RANK.get)
        reasons.append(f"less than {limits.vram_free_mb} MiB of video memory free")
    if sample.get("pages_input_s", 0) > limits.pages_input_s:
        level = max(level, "pressure", key=RANK.get)
        reasons.append(f"{sample['pages_input_s']} pages read back from disk per second")
    return level, reasons


def full_sample(counters):
    return {**resources.sample(), **counters.read()}


class Watchdog:
    def __init__(self, thresholds=None, interval=5.0, sample=None, on_event=None):
        self.thresholds, self.interval = thresholds or Thresholds(), interval
        self.own_counters = sample is None
        self.counters = Counters() if self.own_counters else None
        self.sample = sample or (lambda: full_sample(self.counters))
        self.on_event = on_event or (lambda *a: None)
        self.level, self.reasons = "ok", []
        self.readings = 0
        self.failed_readings, self.last_error = 0, None
        self.relieved = 0
        self.extremes = {}
        self.events = []
        self.streak = {"pressure": 0, "critical": 0}
        self.calm = 0
        self.lock = threading.Lock()
        self.stopping = threading.Event()
        self.thread = None

    def observe(self, values=None):
        """Take one reading and update the level. Returns the level."""
        values = self.sample() if values is None else values
        with self.lock:
            self.readings += 1
            for key, pick in (("ram_free_gb", min), ("commit_free_gb", min), ("vram_used_mb", max),
                              ("gpu_shared_mb", max), ("pages_input_s", max)):
                if values.get(key) is not None:
                    self.extremes[key] = pick(values[key], self.extremes.get(key, values[key]))
            seen, reasons = classify(values, self.thresholds)
            for grade in ("pressure", "critical"):
                self.streak[grade] = self.streak[grade] + 1 if RANK[seen] >= RANK[grade] else 0
            wanted = self.level
            for grade in ("pressure", "critical"):
                if self.streak[grade] >= ENTER[grade] and RANK[grade] > RANK[wanted]:
                    wanted = grade
            self.calm = self.calm + 1 if RANK[seen] < RANK[self.level] else 0
            if self.calm >= LEAVE:
                wanted, self.calm = seen, 0
            if RANK[seen] == RANK[wanted]:
                self.reasons = reasons
            if wanted != self.level:
                self.level = wanted
                self.events.append({"level": wanted, "reasons": reasons, "at": time.time()})
                self.on_event("resources", f"memory {wanted}: {'; '.join(reasons) or 'recovered'}")
            return self.level

    def critical(self):
        """The reason to stop right now, or None. Polled between reply chunks and while a command runs."""
        with self.lock:
            return "; ".join(self.reasons) or "memory critical" if self.level == "critical" else None

    def gate(self, relieve=None, wait=60.0, pause=None):
        """Call between model requests. On a critical level, free what Potklin holds, wait for recovery, and
        suspend if it does not come."""
        if self.level != "critical":
            return
        if relieve is not None:
            if self.relieved >= RELIEFS:
                # Freeing the model brings the memory back only until it is loaded again: stop going round.
                raise ResourceSuspend(f"memory turned critical again after freeing it {RELIEFS} times: "
                                      + (self.critical() or ""))
            self.relieved += 1
            try:
                relieve()
            except (OSError, RuntimeError):
                # Freeing failed: memory may still come back, and if not the run suspends below.
                pass
        deadline = time.monotonic() + wait
        pause = pause or (lambda: time.sleep(min(self.interval, 1.0)))
        while time.monotonic() < deadline:
            pause()
            if self.thread is None:
                self.observe()
            if self.level != "critical":
                return
        raise ResourceSuspend("memory stayed critical: " + (self.critical() or "") + "; free memory, then resume")

    def try_observe(self):
        try:
            self.observe()
        except Exception as error:
            # A watch that dies leaves its last level frozen: whatever one sensor raises, keep reading.
            self.failed_readings += 1
            self.last_error = f"{type(error).__name__}: {error}"[:200]

    def run(self):
        while not self.stopping.wait(self.interval):
            self.try_observe()

    def start(self):
        if self.thread is None:
            self.stopping.clear()
            if self.own_counters and self.counters is None:
                self.counters = Counters()
            self.try_observe()
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()
        return self

    def stop(self):
        self.stopping.set()
        if self.thread is not None:
            self.thread.join(timeout=15)
            self.thread = None
        if self.counters is not None:
            self.counters.close()
            self.counters = None

    def summary(self):
        with self.lock:
            return {"readings": self.readings, "failed_readings": self.failed_readings, "last_error": self.last_error,
                    "level": self.level, "extremes": dict(self.extremes),
                    "events": self.events[-50:]}
