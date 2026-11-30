"""Windows performance counters read by their English names, which work on any display language."""
import ctypes
import sys
from ctypes import wintypes

COUNTERS = {"pages_input_s": r"\Memory\Pages Input/sec", "gpu_shared_mb": r"\GPU Adapter Memory(*)\Shared Usage",
            "gpu_dedicated_mb": r"\GPU Adapter Memory(*)\Dedicated Usage"}
DOUBLE = 0x00000200
MORE_DATA = 0x800007D2


class _Value(ctypes.Structure):
    _fields_ = [("status", wintypes.DWORD), ("double", ctypes.c_double)]


class _Item(ctypes.Structure):
    _fields_ = [("name", wintypes.LPWSTR), ("value", _Value)]


class Counters:
    """One open query. `read` returns what could be read; the rate counter needs two reads to appear."""

    def __init__(self):
        self.handles = {}
        self.query = None
        if sys.platform != "win32":
            return
        self.pdh = ctypes.WinDLL("pdh")
        self.pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
        self.pdh.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t,
                                                   ctypes.POINTER(wintypes.HANDLE)]
        self.pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        self.pdh.PdhGetFormattedCounterArrayW.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                                          ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
        self.pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        query = wintypes.HANDLE()
        if self.pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)):
            return
        self.query = query
        for name, path in COUNTERS.items():
            handle = wintypes.HANDLE()
            if not self.pdh.PdhAddEnglishCounterW(query, path, 0, ctypes.byref(handle)):
                self.handles[name] = handle
        self.pdh.PdhCollectQueryData(query)

    def values(self, handle):
        size, count = wintypes.DWORD(0), wintypes.DWORD(0)
        status = self.pdh.PdhGetFormattedCounterArrayW(handle, DOUBLE, ctypes.byref(size), ctypes.byref(count), None)
        if status & 0xFFFFFFFF != MORE_DATA:
            return []
        buffer = ctypes.create_string_buffer(size.value)
        if self.pdh.PdhGetFormattedCounterArrayW(handle, DOUBLE, ctypes.byref(size), ctypes.byref(count), buffer):
            return []
        items = ctypes.cast(buffer, ctypes.POINTER(_Item * count.value)).contents
        return [item.value.double for item in items if item.value.status in (0, 1)]

    def read(self):
        if self.query is None or self.pdh.PdhCollectQueryData(self.query):
            return {}
        out = {}
        for name, handle in self.handles.items():
            found = self.values(handle)
            if found:
                total = sum(found)
                out[name] = round(total / 2**20) if name.endswith("_mb") else round(total)
        return out

    def close(self):
        if self.query is not None:
            self.pdh.PdhCloseQuery(self.query)
            self.query = None
