"""
Jetson / system monitoring helpers — system metrics only.

Intentionally limited scope:
  - System snapshot: CPU, RAM, disk, temps, uptime, process info
  - Service status: systemd irrigation.service state
  - Log tail: last N lines of irrigation.log

Network snapshot is intentionally omitted — interface listing, DNS resolution,
and route tables add latency and are of zero value to an irrigation system.

All functions are best-effort: missing /proc files or Linux tools produce
partial data rather than exceptions.
"""
from __future__ import annotations

import os
import platform
import shutil
import socket
import subprocess
import time
from collections import deque
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = APP_ROOT / "logs" / "irrigation.log"


# ── Internal helpers ──────────────────────────────────────────────────────────

def _run(args, timeout=2):
    try:
        result = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, check=False
        )
        return result.stdout.strip() if result.returncode == 0 else None
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None


def _read_first_line(path):
    try:
        with open(path) as fh:
            return fh.readline().strip()
    except OSError:
        return ""


def _parse_meminfo():
    info = {}
    try:
        with open("/proc/meminfo") as fh:
            for line in fh:
                key, val = line.split(":", 1)
                info[key] = int(val.strip().split()[0]) * 1024
    except OSError:
        return {}
    return info


def _read_uptime_seconds():
    try:
        with open("/proc/uptime") as fh:
            return int(float(fh.read().split()[0]))
    except (OSError, ValueError, IndexError):
        return None


def _format_uptime(seconds):
    if seconds is None:
        return "unknown"
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts = []
    if days:   parts.append(f"{days}d")
    if hours or days:  parts.append(f"{hours}h")
    if mins or hours or days: parts.append(f"{mins}m")
    parts.append(f"{secs}s")
    return " ".join(parts)


def _read_temperatures():
    base = Path("/sys/class/thermal")
    zones = []
    if not base.exists():
        return zones
    for zone in sorted(base.glob("thermal_zone*")):
        raw = _read_first_line(zone / "temp")
        zone_type = _read_first_line(zone / "type") or zone.name
        if not raw:
            continue
        try:
            val = float(raw)
        except ValueError:
            continue
        if val > 1000:
            val /= 1000.0
        zones.append({"name": zone_type, "celsius": round(val, 1)})
    return zones


def _read_process_info():
    status = {}
    try:
        with open("/proc/self/status") as fh:
            for line in fh:
                if ":" in line:
                    k, v = line.split(":", 1)
                    status[k] = v.strip()
    except OSError:
        return {"pid": os.getpid()}

    vmrss = status.get("VmRSS", "")
    memory_bytes = None
    if vmrss:
        try:
            memory_bytes = int(vmrss.split()[0]) * 1024
        except (ValueError, IndexError):
            pass

    return {
        "pid":         os.getpid(),
        "threads":     int(status.get("Threads", "0") or 0),
        "vmrss_bytes": memory_bytes,
        "state":       status.get("State", "unknown"),
    }


def _safe_disk(path):
    try:
        usage = shutil.disk_usage(path)
        used = usage.total - usage.free
        return {
            "path":        str(path),
            "total_bytes": usage.total,
            "used_bytes":  used,
            "free_bytes":  usage.free,
            "used_percent": round((used / usage.total) * 100, 1) if usage.total else 0.0,
        }
    except OSError:
        return None


# ── Public API ────────────────────────────────────────────────────────────────

def get_system_snapshot():
    """
    Lightweight system health snapshot.

    Returns CPU load, RAM, disk, thermal zones, uptime, and process info.
    All fields are present but may be None on non-Linux systems.
    """
    meminfo   = _parse_meminfo()
    cpu_count = os.cpu_count() or 1
    load1, load5, load15 = os.getloadavg()

    mem_total     = meminfo.get("MemTotal")
    mem_available = meminfo.get("MemAvailable")
    mem_used      = (mem_total - mem_available) if (mem_total and mem_available) else None
    mem_pct       = round((mem_used / mem_total) * 100, 1) if (mem_used and mem_total) else None

    swap_total = meminfo.get("SwapTotal", 0)
    swap_free  = meminfo.get("SwapFree", 0)
    swap_used  = swap_total - swap_free if swap_total else 0
    swap_pct   = round((swap_used / swap_total) * 100, 1) if swap_total else 0.0

    temperatures = _read_temperatures()
    uptime_s     = _read_uptime_seconds()

    return {
        "hostname":       socket.gethostname(),
        "platform": {
            "system":  platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python":  platform.python_version(),
        },
        "uptime_seconds": uptime_s,
        "uptime_human":   _format_uptime(uptime_s),
        "cpu": {
            "count":          cpu_count,
            "load_1m":        round(load1, 2),
            "load_5m":        round(load5, 2),
            "load_15m":       round(load15, 2),
            "load_ratio_1m":  round((load1 / cpu_count) * 100, 1),
            "load_ratio_5m":  round((load5 / cpu_count) * 100, 1),
            "load_ratio_15m": round((load15 / cpu_count) * 100, 1),
        },
        "memory": {
            "total_bytes":     mem_total,
            "used_bytes":      mem_used,
            "available_bytes": mem_available,
            "used_percent":    mem_pct,
            "swap_total_bytes": swap_total,
            "swap_used_bytes":  swap_used,
            "swap_used_percent": swap_pct,
        },
        "temperatures":    temperatures,
        "primary_temp_c":  temperatures[0]["celsius"] if temperatures else None,
        "disk": {
            "root": _safe_disk("/"),
            "app":  _safe_disk(APP_ROOT),
        },
        "process":    _read_process_info(),
        "updated_at": int(time.time()),
    }


def get_service_status(service_name="irrigation"):
    """
    Query systemd for the irrigation service state.
    Returns partial data gracefully when systemd is unavailable.
    """
    output = _run([
        "systemctl", "show", service_name, "--no-page",
        "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState,ExecMainStartTimestamp",
    ])
    if not output:
        return {"name": service_name, "available": False, "status": "unavailable"}

    values = {}
    for line in output.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            values[k] = v

    return {
        "name":            service_name,
        "available":       True,
        "status":          values.get("ActiveState", "unknown"),
        "substatus":       values.get("SubState", "unknown"),
        "load_state":      values.get("LoadState"),
        "unit_file_state": values.get("UnitFileState"),
        "pid":             values.get("MainPID"),
        "started_at":      values.get("ExecMainStartTimestamp"),
    }


def get_log_tail(lines=80):
    """Return the last N lines of irrigation.log (max 200)."""
    count = max(1, min(int(lines), 200))
    if not LOG_PATH.exists():
        return {"path": str(LOG_PATH), "lines": []}
    try:
        with open(LOG_PATH) as fh:
            result = list(deque((line.rstrip("\n") for line in fh), maxlen=count))
    except OSError:
        result = []
    return {"path": str(LOG_PATH), "lines": result}
