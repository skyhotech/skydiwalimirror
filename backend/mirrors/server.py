"""Live figures about the machine, read from /proc (Linux) with portable
POSIX/macOS fallbacks, so the admin can watch the VPS or dev server without extra dependencies."""

import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

import django
from django.conf import settings
from django.core.cache import cache
from django.db import connection

PROC = Path("/proc")
_PROCESS_STARTED = time.time()


def _read(name):
    try:
        return (PROC / name).read_text()
    except OSError:
        return ""


def _cpu_times():
    line = _read("stat").splitlines()[:1]
    if not line:
        return None
    values = [int(v) for v in line[0].split()[1:]]
    idle = values[3] + (values[4] if len(values) > 4 else 0)
    return sum(values), idle


def cpu_percent(sample=0.15):
    """Busy share of all cores over a short sample; falls back to load average ratio."""
    first = _cpu_times()
    if first is not None:
        time.sleep(sample)
        second = _cpu_times()
        if second is not None:
            total, idle = second[0] - first[0], second[1] - first[1]
            return round(100 * (1 - idle / total), 1) if total else 0.0
    if hasattr(os, "getloadavg"):
        cores = os.cpu_count() or 1
        return min(100.0, round((os.getloadavg()[0] / cores) * 100, 1))
    return None


def memory():
    info = {}
    for line in _read("meminfo").splitlines():
        key, _, rest = line.partition(":")
        info[key] = int(rest.split()[0]) * 1024 if rest.strip() else 0
    if info:
        total, available = info.get("MemTotal", 0), info.get("MemAvailable", 0)
        return {"total": total, "available": available, "used": max(0, total - available)}
    if sys.platform == "darwin":
        try:
            total = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], timeout=1).strip())
            vm = subprocess.check_output(["vm_stat"], timeout=1).decode("utf-8", errors="ignore")
            page_size = 16384
            for line in vm.splitlines():
                if "page size of" in line:
                    digits = [int(s) for s in line.split() if s.isdigit()]
                    if digits:
                        page_size = digits[0]
            pages = {}
            for line in vm.splitlines()[1:]:
                k, _, v = line.partition(":")
                v = v.strip().rstrip(".")
                if v.isdigit():
                    pages[k.strip()] = int(v)
            avail = (
                pages.get("Pages free", 0)
                + pages.get("Pages inactive", 0)
                + pages.get("Pages speculative", 0)
            ) * page_size
            avail = min(total, avail)
            return {"total": total, "available": avail, "used": max(0, total - avail)}
        except Exception:
            return None
    return None


def network():
    """Bytes received and sent since boot, all interfaces but loopback."""
    rx = tx = 0
    lines = _read("net/dev").splitlines()[2:]
    if lines:
        for line in lines:
            name, _, data = line.partition(":")
            if name.strip() == "lo" or not data:
                continue
            fields = data.split()
            rx, tx = rx + int(fields[0]), tx + int(fields[8])
        return {"received": rx, "sent": tx}
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(["netstat", "-ib"], timeout=1).decode("utf-8", errors="ignore")
            seen = set()
            for row in out.splitlines()[1:]:
                cols = row.split()
                if len(cols) >= 10 and not cols[0].startswith("lo") and "<Link#" in cols[2] and cols[0] not in seen:
                    seen.add(cols[0])
                    if cols[6].isdigit() and cols[9].isdigit():
                        rx += int(cols[6])
                        tx += int(cols[9])
        except Exception:
            pass
    return {"received": rx, "sent": tx}


def _uptime_seconds():
    uptime = _read("uptime").split()
    if uptime:
        return float(uptime[0])
    if sys.platform == "darwin":
        try:
            raw = subprocess.check_output(["sysctl", "-n", "kern.boottime"], timeout=1).decode()
            for token in raw.replace(",", " ").split():
                if token.isdigit():
                    return max(0.0, time.time() - float(token))
        except Exception:
            pass
    return max(0.0, time.time() - _PROCESS_STARTED)


def _services_health():
    db_ok = False
    try:
        connection.ensure_connection()
        db_ok = True
    except Exception:
        db_ok = False

    cache_ok = False
    try:
        cache.set("_health_ping", 1, 5)
        cache_ok = cache.get("_health_ping") == 1
    except Exception:
        cache_ok = False

    media_root = Path(settings.MEDIA_ROOT)
    media_files = 0
    media_bytes = 0
    if media_root.is_dir():
        try:
            for p in media_root.rglob("*"):
                if p.is_file() and not p.is_symlink():
                    media_files += 1
                    media_bytes += p.stat().st_size
        except OSError:
            pass

    from .extract import ocr_available

    return {
        "database": {"ok": db_ok, "engine": connection.vendor},
        "cache": {"ok": cache_ok, "backend": settings.CACHES["default"]["BACKEND"].rsplit(".", 1)[-1]},
        "ocr": {"ok": ocr_available()},
        "media": {"files": media_files, "bytes": media_bytes},
        "runtime": {
            "python": platform.python_version(),
            "django": django.get_version(),
            "platform": f"{platform.system()} {platform.release()}",
        },
    }


def snapshot():
    disk = shutil.disk_usage(settings.MEDIA_ROOT if Path(settings.MEDIA_ROOT).exists() else "/")
    load = os.getloadavg() if hasattr(os, "getloadavg") else (0, 0, 0)
    return {
        "cpu": {"percent": cpu_percent(), "cores": os.cpu_count(), "load": [round(v, 2) for v in load]},
        "memory": memory(),
        "disk": {"total": disk.total, "used": disk.used, "free": disk.free},
        "network": network(),
        "uptime": _uptime_seconds(),
        "services": _services_health(),
        "time": time.time(),
    }
