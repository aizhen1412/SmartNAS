"""On-demand, short-lived Linux host samples for authenticated SmartNAS users."""
import csv
from functools import lru_cache
import math
from pathlib import Path
import shutil
import subprocess
import threading
import time

from .config import CONFIG, PROJECT_ROOT

_lock = threading.Lock()
_cached = None
_expires = 0.0


def _ticks():
    with open("/proc/stat", encoding="ascii") as fp:
        values = [int(x) for x in fp.readline().split()[1:9]]
    return sum(values), values[3] + values[4]


@lru_cache(maxsize=1)
def _cpu():
    raw = Path("/proc/cpuinfo").read_text()
    models = [s.split(":", 1)[1].strip() for s in raw.splitlines() if s.startswith("model name")]
    return {"name": models[0] if models else "CPU", "threads": sum(s.startswith("processor") for s in raw.splitlines())}


def _number(raw):
    try:
        value = float(raw)
        return value if math.isfinite(value) and value >= 0 else None
    except ValueError:
        return None


def _gpus():
    columns = "index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw"
    try:
        result = subprocess.run(["nvidia-smi", "--query-gpu=" + columns, "--format=csv,noheader,nounits"],
                                capture_output=True, timeout=2, check=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return []
    cards = []
    for row in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
        if len(row) != 7 or not row[0].isdigit():
            continue
        usage, used, total, temp, power = map(_number, row[2:])
        cards.append(dict(index=int(row[0]), name=row[1], percent=usage, usedMiB=used,
                          totalMiB=total, temperature=temp, power=power))
    return cards


def sample():
    global _expires, _cached
    with _lock:
        if _cached and time.monotonic() < _expires:
            return _cached
        start, idle = _ticks()
        since = time.monotonic()
        cards = _gpus()
        memory = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            if key in {"MemTotal", "MemAvailable"}:
                memory[key] = int(value.split()[0]) * 1024
        disk = shutil.disk_usage(PROJECT_ROOT / CONFIG.get("data_dir", "var/data"))
        uptime = int(float(Path("/proc/uptime").read_text().split()[0]))
        time.sleep(max(0, .35 - (time.monotonic() - since)))
        end, idle_end = _ticks()
        load = 100 * (1 - (idle_end - idle) / max(1, end - start))
        _cached = dict(cpu={**_cpu(), "percent": round(max(0, min(100, load)), 1)},
                       memory=dict(total=memory["MemTotal"], available=memory["MemAvailable"]),
                       storage=dict(total=disk.total, available=disk.free, used=disk.used),
                       gpus=cards, uptime=uptime, sampledAt=int(time.time() * 1000))
        _expires = time.monotonic() + 2
        return _cached
