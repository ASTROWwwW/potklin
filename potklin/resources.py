"""What the machine has left, and whether a timing measured now would mean anything."""
import ctypes
import subprocess
import sys
import time
from pathlib import Path
from .programs import find_program

# A measurement is refused outside these. They describe an idle desktop, not what the agent needs to work.
MINIMUM = {"ram_free_gb": 16.0, "commit_free_gb": 12.0}
MINIMUM_WHEN_LOADED = {"ram_free_gb": 4.0, "commit_free_gb": 6.0}
MAXIMUM = {"other_vram_mb": 3000, "gpu_busy_pct": 25, "cpu_busy_pct": 25}


def memory():
    if sys.platform == "win32":
        class Status(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
                (name, ctypes.c_uint64) for name in ("total", "free", "commit_total", "commit_free", "virtual",
                                                     "virtual_free", "extended")]

        status = Status()
        status.length = ctypes.sizeof(status)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return {}
        return {"ram_free_gb": round(status.free / 2**30, 1), "commit_free_gb": round(status.commit_free / 2**30, 1)}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return {"ram_free_gb": round(int(line.split()[1]) / 2**20, 1)}
    except OSError:
        pass
    return {}


def gpu():
    try:
        run = subprocess.run([find_program("nvidia-smi"), "--query-gpu=memory.used,memory.total,utilization.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10)
        used, total, busy = (int(v) for v in run.stdout.splitlines()[0].split(","))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return {}
    return {"vram_used_mb": used, "vram_total_mb": total, "gpu_busy_pct": busy}


def cpu_times():
    """(idle, total) processor time since boot, or None."""
    if sys.platform == "win32":
        idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
        if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
            return None
        return idle.value, kernel.value + user.value
    try:
        fields = [int(v) for v in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
    except (OSError, ValueError, IndexError):
        return None
    return fields[3] + fields[4], sum(fields[:8])


def sample(cpu_seconds=0):
    """Missing readings are simply absent. `cpu_seconds` above zero also measures processor load over that time."""
    values = {**memory(), **gpu()}
    if cpu_seconds:
        before = cpu_times()
        time.sleep(cpu_seconds)
        after = cpu_times()
        if before and after and after[1] > before[1]:
            values["cpu_busy_pct"] = round(100 * (1 - (after[0] - before[0]) / (after[1] - before[1])))
    return values


def judge(values, model_vram_mb=0):
    """Reasons not to measure now. `model_vram_mb` is what the engine already holds for the model under test."""
    loaded = model_vram_mb > 0
    reasons, unknown = [], []
    for key, floor in (MINIMUM_WHEN_LOADED if loaded else MINIMUM).items():
        if key not in values:
            unknown.append(key)
        elif values[key] < floor:
            reasons.append(f"{key} is {values[key]}, needs at least {floor}")
    readings = dict(values)
    if "vram_used_mb" in values:
        readings["other_vram_mb"] = max(0, values["vram_used_mb"] - model_vram_mb)
    for key, ceiling in MAXIMUM.items():
        if key not in readings:
            unknown.append(key)
        elif readings[key] > ceiling:
            reasons.append(f"{key} is {readings[key]}, must stay at or below {ceiling}")
    return {"ready": not reasons, "reasons": reasons, "unknown": unknown, "sample": values}


def preflight(model_vram_mb=0):
    return judge(sample(cpu_seconds=2), model_vram_mb)
