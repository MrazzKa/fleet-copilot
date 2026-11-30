"""Telemetry from real machines: samples in, faults out.

Machines (or a gateway in front of them) POST GPS samples to /api/telemetry.
`TelemetryFeed` keeps the latest sample per tractor and, on every tick, runs the
fault detector. The detector is the C++ library in native/ when it is built and
the pure-Python `PyDetector` below otherwise; both follow the same rules and the
tests compare them on the same traces.

Detected faults go onto the agent bus as messages from "telemetry" to "monitor",
the same path the AgOpenWeb twin uses, so the rest of the pipeline (planning,
Safety, Execution, incident timeline) does not change.
"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

NONE, STALL, LINK_LOST, RECOVERED = 0, 1, 2, 3
EVENT_NAMES = {STALL: "stall", LINK_LOST: "link_lost", RECOVERED: "recovered"}
DEFAULTS = {"stall_speed": 0.3, "stall_s": 4.0, "link_s": 5.0, "move_speed": 1.0, "recover_s": 3.0}

ROOT = Path(__file__).resolve().parent.parent
NATIVE_DIR = ROOT / "native"
LIB_NAME = "libfleettelemetry.dylib" if sys.platform == "darwin" else "libfleettelemetry.so"


class _Track:
    __slots__ = ("has_data", "last_seen", "speed", "seen_moving", "slow_since", "fast_since", "faulted", "saw_broken")

    def __init__(self):
        self.has_data = False
        self.last_seen = 0.0
        self.speed = 0.0
        self.seen_moving = False
        self.slow_since = -1.0
        self.fast_since = -1.0
        self.faulted = False
        self.saw_broken = False


class PyDetector:
    """Same rules as native/telemetry.cpp, kept line for line in the same order."""
    engine = "python"

    def __init__(self, stall_speed=0.3, stall_s=4.0, link_s=5.0, move_speed=1.0, recover_s=3.0):
        self.p = (stall_speed, stall_s, link_s, move_speed, recover_s)
        self.tracks: dict[int, _Track] = {}

    def _t(self, idx: int) -> _Track:
        t = self.tracks.get(idx)
        if t is None:
            t = self.tracks[idx] = _Track()
        return t

    def sample(self, idx: int, now: float, speed: float):
        t = self._t(idx)
        t.has_data, t.last_seen, t.speed = True, now, speed

    def forget(self, idx: int):
        self.tracks[idx] = _Track()

    def step(self, idx: int, now: float, want_work: bool, broken: bool) -> tuple[int, float]:
        stall_speed, stall_s, link_s, move_speed, recover_s = self.p
        t = self._t(idx)
        if not t.has_data:
            return NONE, 0.0
        age = now - t.last_seen
        fresh = age <= link_s
        if t.faulted:
            if broken:
                t.saw_broken = True
            if not broken and t.saw_broken:
                t.faulted = t.saw_broken = t.seen_moving = False
                t.fast_since = -1.0
                return NONE, 0.0
            if fresh and t.speed > move_speed:
                if t.fast_since < 0:
                    t.fast_since = now
                if now - t.fast_since >= recover_s:
                    secs = now - t.fast_since
                    t.faulted = t.saw_broken = False
                    t.fast_since = t.slow_since = -1.0
                    t.seen_moving = True
                    return RECOVERED, secs
            else:
                t.fast_since = -1.0
            return NONE, 0.0
        if broken or not want_work:
            t.slow_since = -1.0
            t.seen_moving = False
            return NONE, 0.0
        if not fresh:
            t.faulted = True
            t.slow_since = -1.0
            return LINK_LOST, age
        if t.speed > move_speed:
            t.seen_moving = True
        if t.seen_moving and t.speed < stall_speed:
            if t.slow_since < 0:
                t.slow_since = now
            if now - t.slow_since >= stall_s:
                secs = now - t.slow_since
                t.faulted = True
                t.slow_since = -1.0
                return STALL, secs
        else:
            t.slow_since = -1.0
        return NONE, 0.0


class NativeDetector:
    """ctypes wrapper around native/telemetry.cpp."""
    engine = "c++"

    def __init__(self, lib: ctypes.CDLL, stall_speed=0.3, stall_s=4.0, link_s=5.0, move_speed=1.0, recover_s=3.0):
        self.lib = lib
        self.h = lib.ft_new(stall_speed, stall_s, link_s, move_speed, recover_s)
        self._out = ctypes.c_double(0.0)

    def sample(self, idx: int, now: float, speed: float):
        self.lib.ft_sample(self.h, idx, now, speed)

    def forget(self, idx: int):
        self.lib.ft_forget(self.h, idx)

    def step(self, idx: int, now: float, want_work: bool, broken: bool) -> tuple[int, float]:
        ev = self.lib.ft_step(self.h, idx, now, int(bool(want_work)), int(bool(broken)), ctypes.byref(self._out))
        return ev, self._out.value

    def __del__(self):
        try:
            if self.h:
                self.lib.ft_free(self.h)
                self.h = None
        except Exception:  # noqa: BLE001  (interpreter shutdown)
            pass


def _bind(lib: ctypes.CDLL) -> ctypes.CDLL:
    d, i, vp = ctypes.c_double, ctypes.c_int, ctypes.c_void_p
    lib.ft_new.argtypes, lib.ft_new.restype = [d, d, d, d, d], vp
    lib.ft_free.argtypes, lib.ft_free.restype = [vp], None
    lib.ft_sample.argtypes, lib.ft_sample.restype = [vp, i, d, d], None
    lib.ft_forget.argtypes, lib.ft_forget.restype = [vp, i], None
    lib.ft_step.argtypes, lib.ft_step.restype = [vp, i, d, i, i, ctypes.POINTER(d)], i
    lib.ft_version.argtypes, lib.ft_version.restype = [], i
    return lib


def build(out_dir: Path | None = None) -> Path | None:
    """Compile native/telemetry.cpp with g++/clang++. Returns the library path or None."""
    cxx = os.getenv("CXX") or shutil.which("g++") or shutil.which("clang++")
    if not cxx:
        return None
    out_dir = Path(out_dir or NATIVE_DIR / "build")
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / LIB_NAME
    cmd = [cxx, "-O2", "-std=c++17", "-fPIC", "-shared", "-o", str(out), str(NATIVE_DIR / "telemetry.cpp")]
    try:
        subprocess.run(cmd, check=True, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    return out


def load_native(path: str | Path | None = None) -> ctypes.CDLL | None:
    p = Path(path or os.getenv("FLEET_TELEMETRY_LIB") or NATIVE_DIR / "build" / LIB_NAME)
    if not p.exists():
        return None
    try:
        return _bind(ctypes.CDLL(str(p)))
    except OSError:
        return None


def make_detector(prefer: str | None = None, lib_path: str | Path | None = None, **params):
    """prefer: "c++", "python" or None (C++ if built, else Python). FLEET_TELEMETRY_ENGINE overrides."""
    prefer = prefer or os.getenv("FLEET_TELEMETRY_ENGINE")
    cfg = {**DEFAULTS, **params}
    if prefer != "python":
        lib = load_native(lib_path)
        if lib is not None:
            return NativeDetector(lib, **cfg)
    return PyDetector(**cfg)


class TelemetryFeed:
    """Latest sample per tractor + the detector. Thread-safe: HTTP handlers call ingest(), the tick calls poll()."""

    FIELDS = ("lat", "lon", "speed", "heading", "status")

    def __init__(self, detector=None, clock=time.time):
        self.det = detector or make_detector()
        self.clock = clock
        self.lock = threading.Lock()
        self.idx: dict[str, int] = {}
        self.latest: dict[str, dict] = {}
        self.received = 0
        self.rejected = 0
        self.faults = 0

    @property
    def engine(self) -> str:
        return self.det.engine

    def ingest(self, samples: list[dict], known: set | None = None) -> dict:
        """Validate and store samples. Returns {"accepted": n, "errors": [...]}."""
        now = self.clock()
        acc, errors = 0, []
        with self.lock:
            for n, s in enumerate(samples):
                if not isinstance(s, dict):
                    errors.append(f"#{n}: not an object")
                    continue
                tid = str(s.get("tractor") or "").strip()
                if not tid or (known is not None and tid not in known):
                    errors.append(f"#{n}: unknown tractor {tid or '(missing)'}")
                    continue
                try:
                    speed = float(s.get("speed"))
                except (TypeError, ValueError):
                    errors.append(f"#{n}: speed must be a number (kph)")
                    continue
                if not (0 <= speed < 200):
                    errors.append(f"#{n}: speed out of range")
                    continue
                row = {"tractor": tid, "speed": speed, "received": now}
                for k in ("lat", "lon", "heading"):
                    if s.get(k) is not None:
                        try:
                            row[k] = float(s[k])
                        except (TypeError, ValueError):
                            pass
                if s.get("status"):
                    row["status"] = str(s["status"])[:40]
                if s.get("ts") is not None:
                    row["ts"] = s["ts"]
                i = self.idx.setdefault(tid, len(self.idx))
                self.det.sample(i, now, speed)
                self.latest[tid] = row
                acc += 1
            self.received += acc
            self.rejected += len(errors)
        return {"accepted": acc, "errors": errors}

    def clear(self):
        """Forget every machine (detector state and latest samples)."""
        with self.lock:
            self.det = type(self.det)(self.det.lib, **DEFAULTS) if isinstance(self.det, NativeDetector) else PyDetector(**DEFAULTS)
            self.idx.clear()
            self.latest.clear()
            self.received = self.rejected = self.faults = 0

    def reset(self):
        """New simulation day: clear fault state but keep the last sample of each machine."""
        with self.lock:
            for tid, i in self.idx.items():
                self.det.forget(i)
                row = self.latest.get(tid)
                if row:
                    self.det.sample(i, row["received"], row["speed"])
            self.faults = 0

    def poll(self, plan_state: dict[str, tuple[bool, bool]]) -> list[dict]:
        """plan_state: tractor -> (plan wants it moving, plan treats it as broken). Returns detected events."""
        now = self.clock()
        out = []
        with self.lock:
            for tid, i in self.idx.items():
                want, broken = plan_state.get(tid, (False, False))
                ev, secs = self.det.step(i, now, want, broken)
                if ev:
                    row = self.latest.get(tid, {})
                    out.append({"tractor": tid, "event": EVENT_NAMES[ev], "secs": round(secs, 1),
                                "speed": row.get("speed"), "age": round(now - row.get("received", now), 1)})
                    if ev in (STALL, LINK_LOST):
                        self.faults += 1
        return out

    def snapshot(self) -> dict:
        now = self.clock()
        with self.lock:
            return {"engine": self.engine, "received": self.received, "rejected": self.rejected, "faults": self.faults,
                    "tractors": {t: {**r, "age_s": round(now - r["received"], 1)} for t, r in self.latest.items()}}


if __name__ == "__main__":
    if "--build" in sys.argv:
        p = build()
        print(f"built {p}" if p else "no C++ compiler found, the Python detector will be used")
    d = make_detector()
    print(f"telemetry detector: {d.engine}")
