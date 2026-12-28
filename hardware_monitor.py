"""Read-only, host-wide Windows resource sampling. No subprocesses or packages."""
import ctypes as C
from dataclasses import dataclass
import math
import os
import queue
import re
import threading
import tkinter as tk
from tkinter import ttk

DWORD = C.c_uint32
QWORD = C.c_uint64
HANDLE = C.c_void_p
GIB = 1024 ** 3
PDH_MORE_DATA = 0x800007D2
PDH_FMT_DOUBLE = 0x00000200
PDH_FMT_NOCAP100 = 0x00008000
MAX_COUNTER_BUFFER = 32 * 1024 * 1024

class MemoryStatus(C.Structure):
    _fields_ = [("length", DWORD), ("load", DWORD)] + [
        (name, QWORD) for name in ("total", "available", "page_total",
        "page_available", "virtual_total", "virtual_available", "extended_available")]

class CounterNumber(C.Union):
    _fields_ = [("long", C.c_int32), ("double", C.c_double), ("large", C.c_int64),
                ("ansi", C.c_char_p), ("wide", C.c_wchar_p)]

class CounterValue(C.Structure):
    _fields_ = [("status", DWORD), ("number", CounterNumber)]

class CounterItem(C.Structure):
    _fields_ = [("name", C.c_wchar_p), ("value", CounterValue)]

@dataclass(frozen=True)
class Snapshot:
    cpu: float | None = None
    ram: float | None = None
    ram_used: int | None = None
    ram_total: int | None = None
    gpu: float | None = None
    vram: int | None = None

def cpu_percent(previous, current):
    """GetSystemTimes kernel time includes idle time."""
    if previous is None or current is None:
        return None
    idle, kernel, user = (c - p for p, c in zip(previous, current))
    total = kernel + user
    if min(idle, kernel, user) < 0 or total <= 0 or idle > total:
        return None
    return 100 * (total - idle) / total

# WDDM reports one engine instance per process. Combine processes on each
# physical adapter/engine, then take the busiest engine (not a sum or average
# across independent engines). Ignore the process ID and engine type label.
ENGINE = re.compile(r"(?:^|_)luid_(0x[0-9a-f]+_0x[0-9a-f]+)_phys_(\d+)_eng_(\d+)(?:_|$)", re.I)
ADAPTER = re.compile(r"(?:^|_)luid_(0x[0-9a-f]+_0x[0-9a-f]+)_phys_(\d+)(?:_|$)", re.I)

def gpu_percent(items):
    totals = {}
    for name, value in items:
        match = ENGINE.search(name)
        if match and math.isfinite(value) and value >= 0:
            key = tuple(part.lower() for part in match.groups())
            totals[key] = totals.get(key, 0) + value
    return min(100., max(totals.values())) if totals else None

def dedicated_bytes(items):
    # Adapter-level counters, not per-process allocations (which may share resources).
    totals = {}
    for name, value in items:
        match = ADAPTER.search(name)
        if match and math.isfinite(value) and value >= 0:
            key = tuple(part.lower() for part in match.groups())
            totals[key] = max(totals.get(key, 0), int(value))
    return sum(totals.values()) if totals else None

def signature(dll, name, args, restype=DWORD):
    f = getattr(dll, name)
    f.argtypes = args
    f.restype = restype
    return f

class GpuCounters:
    """One local PDH query. English counter paths work on localized Windows."""
    def __init__(self):
        dll = C.WinDLL("pdh.dll")
        self.open = signature(dll, "PdhOpenQueryW", [C.c_wchar_p, C.c_size_t, C.POINTER(HANDLE)])
        self.add = signature(dll, "PdhAddEnglishCounterW", [HANDLE, C.c_wchar_p, C.c_size_t, C.POINTER(HANDLE)])
        self.collect = signature(dll, "PdhCollectQueryData", [HANDLE])
        self.array = signature(dll, "PdhGetFormattedCounterArrayW",
                               [HANDLE, DWORD, C.POINTER(DWORD), C.POINTER(DWORD), C.c_void_p])
        self.close_query = signature(dll, "PdhCloseQuery", [HANDLE])
        self.query = HANDLE()
        self.engine = HANDLE()
        self.memory = HANDLE()
        if self.open(None, 0, C.byref(self.query)):
            raise OSError("GPU counter query unavailable")
        try:
            if self.add(self.query, r"\GPU Engine(*)\Utilization Percentage", 0, C.byref(self.engine)):
                self.engine = HANDLE()
            if self.add(self.query, r"\GPU Adapter Memory(*)\Dedicated Usage", 0, C.byref(self.memory)):
                self.memory = HANDLE()
            self.collect(self.query)
        except Exception:
            self.close()
            raise

    def items(self, handle):
        if not handle:
            return []
        size, count = DWORD(), DWORD()
        flags = PDH_FMT_DOUBLE | PDH_FMT_NOCAP100
        if self.array(handle, flags, C.byref(size), C.byref(count), None) != PDH_MORE_DATA:
            return []
        # Instance sets may change between calls as processes start/stop.
        for _ in range(3):
            if not 0 < size.value <= MAX_COUNTER_BUFFER:
                return []
            buffer = C.create_string_buffer(size.value)
            status = self.array(handle, flags, C.byref(size), C.byref(count), buffer)
            if status == PDH_MORE_DATA:
                continue
            if status != 0 or count.value > len(buffer) // C.sizeof(CounterItem):
                return []
            result = []
            for item in C.cast(buffer, C.POINTER(CounterItem))[:count.value]:
                if item.name and item.value.status in (0, 1):
                    result.append((item.name, item.value.number.double))
            return result
        return []

    def sample(self):
        if self.collect(self.query):
            return None, None
        return gpu_percent(self.items(self.engine)), dedicated_bytes(self.items(self.memory))

    def close(self):
        if self.query:
            self.close_query(self.query)
            self.query = HANDLE()

class WindowsSampler:
    def __init__(self):
        self.previous = None
        self.gpu = None
        self.kernel = C.WinDLL("kernel32.dll")
        self.times = signature(self.kernel, "GetSystemTimes", [C.POINTER(QWORD)] * 3, C.c_int)
        self.memory = signature(self.kernel, "GlobalMemoryStatusEx", [C.POINTER(MemoryStatus)], C.c_int)
        try:
            self.gpu = GpuCounters()
        except (OSError, AttributeError):
            pass
        self.previous = self.system_times()

    def system_times(self):
        idle, kernel, user = QWORD(), QWORD(), QWORD()
        if self.times(C.byref(idle), C.byref(kernel), C.byref(user)):
            return idle.value, kernel.value, user.value
        return None

    def sample(self):
        current = self.system_times()
        cpu = cpu_percent(self.previous, current)
        self.previous = current
        mem = MemoryStatus()
        mem.length = C.sizeof(mem)
        total = used = ram = None
        if self.memory(C.byref(mem)) and 0 <= mem.available <= mem.total and mem.total:
            total, used = mem.total, mem.total - mem.available
            ram = used / total * 100
        gpu = vram = None
        if self.gpu:
            try:
                gpu, vram = self.gpu.sample()
            except (OSError, ValueError):
                pass
        return Snapshot(cpu, ram, used, total, gpu, vram)

    def close(self):
        if self.gpu:
            self.gpu.close()

class HardwareMonitor:
    """Background sampler; only the Tk thread touches widgets."""
    def __init__(self, win, frame):
        self.win = win
        self.stop = threading.Event()
        self.samples = queue.Queue(maxsize=1)
        self.labels = {}
        self.bars = {}
        for i, (key, name) in enumerate((
                ("cpu", "Host CPU"), ("gpu", "GPU · busiest engine"),
                ("ram", "Physical RAM"), ("vram", "Dedicated GPU memory"))):
            cell = ttk.Frame(frame)
            cell.grid(row=0, column=i, sticky="ew", padx=(0, 14))
            frame.columnconfigure(i, weight=1, uniform="hardware")
            ttk.Label(cell, text=name, style="Muted.TLabel").pack(side="top", anchor="w")
            self.labels[key] = tk.StringVar(value="—")
            ttk.Label(cell, textvariable=self.labels[key], font=("Segoe UI", 11, "bold")).pack(anchor="w")
            if key != "vram":
                bar = ttk.Progressbar(cell, maximum=100, mode="determinate", length=90)
                bar.pack(fill="x", pady=(2, 0))
                self.bars[key] = bar
        self.thread = threading.Thread(target=self.sample_loop, name="Airlock hardware monitor", daemon=True)
        self.thread.start()
        self.timer = win.after(200, self.poll)

    def sample_loop(self):
        sampler = None
        try:
            if os.name == "nt":
                sampler = WindowsSampler()
            while not self.stop.wait(1.0):
                try:
                    snap = sampler.sample() if sampler else Snapshot()
                except (OSError, ValueError):
                    snap = Snapshot()
                try:
                    self.samples.get_nowait()
                except queue.Empty:
                    pass
                self.samples.put_nowait(snap)
        except (OSError, AttributeError):
            # Unsupported or unavailable counters must not stop the console.
            pass
        finally:
            if sampler:
                sampler.close()

    def poll(self):
        if self.stop.is_set():
            return
        try:
            s = self.samples.get_nowait()
        except queue.Empty:
            pass
        else:
            for key, value in (("cpu", s.cpu), ("gpu", s.gpu), ("ram", s.ram)):
                label = "—" if value is None else f"{value:.0f}%"
                if key == "ram" and s.ram_used is not None and s.ram_total is not None:
                    label += f"  ({s.ram_used/GIB:.1f} / {s.ram_total/GIB:.1f} GiB)"
                self.labels[key].set(label)
                self.bars[key]["value"] = value if value is not None else 0
            self.labels["vram"].set("—" if s.vram is None else f"{s.vram/GIB:.1f} GiB used")
        self.timer = self.win.after(200, self.poll)

    def close(self):
        self.stop.set()
        self.win.after_cancel(self.timer)
