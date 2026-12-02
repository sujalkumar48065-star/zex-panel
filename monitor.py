#!/usr/bin/env python3
"""Host telemetry for the Nexora panel — stdlib only, cgroup aware.

Everything here reads the kernel directly: /proc for CPU and memory pressure,
/sys/fs/cgroup for the container's real quota, statvfs for the disk. No psutil,
no agent, no dependency that can fail to install on a slim image.

Render free instances get 0.15 CPU and 512 MiB, enforced by cgroup. Reading
/proc/stat would report the *host's* 64 cores and look idle forever, so the
CPU figure comes from cgroup cpu.stat deltas against cpu.max.
"""

import os
import shutil
import socket
import threading
import time
import urllib.error
import urllib.request

CGROUP_V2 = "/sys/fs/cgroup"
CGROUP_V1_CPU = "/sys/fs/cgroup/cpu,cpuacct"
CGROUP_V1_MEM = "/sys/fs/cgroup/memory"

SAMPLE_LOCK = threading.Lock()
SAMPLES = []           # [(ts, cpu_pct, mem_pct, disk_pct, net_kbps)]
SAMPLE_CAP = 480       # 480 × 15 s = 2 h of history
LAST = {}              # previous raw counters, for deltas

PROBE_LOCK = threading.Lock()
PROBE_CACHE = {"at": 0, "rows": []}
PROBE_TTL = 45


def _read(path, default=None):
    try:
        with open(path, "r") as f:
            return f.read()
    except OSError:
        return default


def _kv_block(path):
    out = {}
    raw = _read(path)
    if not raw:
        return out
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            out[parts[0]] = parts[1]
    return out



DISK_PATH = os.environ.get("NX_DISK_PATH", "")


def _loadavg():
    try:
        return os.getloadavg()
    except (AttributeError, OSError):
        raw = _read("/proc/loadavg", "")
        parts = raw.split()
        try:
            return (float(parts[0]), float(parts[1]), float(parts[2]))
        except (IndexError, ValueError):
            return (0.0, 0.0, 0.0)


def _disk():
    """statvfs on / is unreliable under Android; fall back to the app dir."""
    for path in [p for p in (DISK_PATH, "/", os.path.dirname(os.path.abspath(__file__))) if p]:
        try:
            du = shutil.disk_usage(path)
        except OSError:
            continue
        if du.total and du.free > 0:
            return du
    return shutil.disk_usage("/")


def cpu_quota_cores():
    """Container CPU allowance in cores. 0 means unlimited."""
    raw = _read(f"{CGROUP_V2}/cpu.max")
    if raw:
        parts = raw.split()
        if len(parts) == 2 and parts[0] != "max":
            try:
                return int(parts[0]) / int(parts[1])
            except (ValueError, ZeroDivisionError):
                pass
    quota = _read(f"{CGROUP_V1_CPU}/cpu.cfs_quota_us")
    period = _read(f"{CGROUP_V1_CPU}/cpu.cfs_period_us")
    if quota and period:
        try:
            q, p = int(quota.strip()), int(period.strip())
            if q > 0 and p > 0:
                return q / p
        except ValueError:
            pass
    return 0.0


def _cpu_usage_usec():
    raw = _read(f"{CGROUP_V2}/cpu.stat")
    if raw:
        for line in raw.splitlines():
            if line.startswith("usage_usec"):
                try:
                    return int(line.split()[1])
                except (IndexError, ValueError):
                    return None
    raw = _read(f"{CGROUP_V1_CPU}/cpuacct.usage")
    if raw:
        try:
            return int(raw.strip()) // 1000
        except ValueError:
            return None
    return None


def mem_limit_bytes():
    for path in (f"{CGROUP_V2}/memory.max", f"{CGROUP_V1_MEM}/memory.limit_in_bytes"):
        raw = _read(path)
        if raw:
            raw = raw.strip()
            if raw.isdigit():
                v = int(raw)
                if v < (1 << 50):     # "max" shows up as a huge sentinel
                    return v
    info = _kv_block("/proc/meminfo")
    if "MemTotal" in info:
        return int(info["MemTotal"]) * 1024
    return 0


def mem_used_bytes():
    for path in (f"{CGROUP_V2}/memory.current", f"{CGROUP_V1_MEM}/memory.usage_in_bytes"):
        raw = _read(path)
        if raw and raw.strip().isdigit():
            return int(raw.strip())
    info = _kv_block("/proc/meminfo")
    total = int(info.get("MemTotal", 0)) * 1024
    avail = int(info.get("MemAvailable", 0)) * 1024
    return max(0, total - avail)


def _net_totals():
    raw = _read("/proc/net/dev", "")
    rx = tx = 0
    for line in raw.splitlines()[2:]:
        iface, _, rest = line.partition(":")
        if iface.strip() == "lo":
            continue
        cols = rest.split()
        if len(cols) >= 9:
            try:
                rx += int(cols[0])
                tx += int(cols[8])
            except ValueError:
                pass
    return rx, tx


def cpu_model():
    info = _kv_block("/proc/cpuinfo")
    return info.get("model name") or "unknown"


def _threads():
    return len(os.listdir("/proc/self/task")) if os.path.isdir("/proc/self/task") else 1


def sample(force: bool = False) -> dict:
    """One telemetry point. Safe to call as often as you like."""
    now = time.time()
    usage = _cpu_usage_usec()
    rx, tx = _net_totals()
    quota = cpu_quota_cores()

    with SAMPLE_LOCK:
        prev = dict(LAST)
        LAST.update({"t": now, "usage": usage, "rx": rx, "tx": tx})

    cpu_pct = 0.0
    cores = 0.0
    if usage is not None and prev.get("usage") is not None:
        dt = max(1e-6, now - prev["t"])
        d_use = max(0, usage - prev["usage"])
        cores = d_use / 1e6 / dt
        if quota > 0:
            cpu_pct = min(100.0, cores / quota * 100.0)
        else:
            cpu_pct = min(100.0, cores / max(1, os.cpu_count() or 1) * 100.0)

    mem_lim = mem_limit_bytes()
    mem_use = mem_used_bytes()
    mem_pct = (mem_use / mem_lim * 100.0) if mem_lim else 0.0

    du = _disk()
    disk_pct = du.used / du.total * 100.0 if du.total else 0.0

    net_kbps = 0.0
    if prev.get("rx") is not None:
        dt = max(1e-6, now - prev["t"])
        net_kbps = (max(0, rx - prev["rx"]) + max(0, tx - prev["tx"])) / 1024.0 / dt

    load = _loadavg()

    point = {
        "ts": int(now),
        "cpu_pct": round(cpu_pct, 1),
        "cpu_cores": round(cores, 3),
        "cpu_quota": round(quota, 2),
        "mem_pct": round(mem_pct, 1),
        "mem_used": mem_use,
        "mem_limit": mem_lim,
        "disk_pct": round(disk_pct, 1),
        "disk_used": du.used,
        "disk_total": du.total,
        "disk_free": du.free,
        "net_kbps": round(net_kbps, 1),
        "load1": round(load[0], 2),
        "threads": _threads(),
        "procs": len([p for p in os.listdir("/proc") if p.isdigit()]),
        "host": socket.gethostname(),
        "cpu_model": cpu_model(),
        "cpu_count": os.cpu_count() or 1,
    }

    with SAMPLE_LOCK:
        if not SAMPLES or now - SAMPLES[-1]["ts"] >= 10 or force:
            SAMPLES.append(point)
            del SAMPLES[:-SAMPLE_CAP]
    return point


def series(limit: int = 240) -> list:
    with SAMPLE_LOCK:
        return list(SAMPLES)[-limit:]


def sampler_loop(interval: int = 15):
    sample(force=True)
    while True:
        time.sleep(interval)
        try:
            sample()
        except Exception:
            pass


# ---------------------------------------------------------------- processes

def processes(limit: int = 15) -> list:
    """Top processes by RSS, read straight from /proc."""
    page = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
    rows = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        statm = _read(f"/proc/{pid}/statm")
        if not statm:
            continue
        try:
            rss_pages = int(statm.split()[1])
        except (IndexError, ValueError):
            continue
        comm = (_read(f"/proc/{pid}/comm") or "?").strip()
        cmd = _read(f"/proc/{pid}/cmdline") or ""
        cmd = cmd.replace("\x00", " ").strip()[:120]
        state = ""
        status = _read(f"/proc/{pid}/status") or ""
        for line in status.splitlines():
            if line.startswith("State:"):
                state = line.split(":", 1)[1].strip()
                break
        rows.append({
            "pid": int(pid),
            "name": comm,
            "cmd": cmd or comm,
            "rss": rss_pages * page,
            "state": state,
            "self": int(pid) == os.getpid(),
        })
    rows.sort(key=lambda r: r["rss"], reverse=True)
    return rows[:limit]


# ---------------------------------------------------------------- probes

PROBE_TARGETS = [
    ("panel", "/api/v1/health"),
    ("kaggle-api", "https://api.kaggle.com/v1/kernels.KernelsApiService/GetKernel"),
    ("render-api", "https://api.render.com/v1/services"),
    ("github-api", "https://api.github.com/rate_limit"),
    ("ntfy", "https://ntfy.sh/"),
]


def _time_url(url: str, timeout: int = 12):
    t0 = time.time()
    code = 0
    try:
        req = urllib.request.Request(url, method="GET",
                                     headers={"User-Agent": "nexora-probe/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(2048)
            code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception:
        code = 0
    return code, int((time.time() - t0) * 1000)


def probes(self_url: str = "", force: bool = False) -> list:
    now = time.time()
    with PROBE_LOCK:
        if not force and PROBE_CACHE["rows"] and now - PROBE_CACHE["at"] < PROBE_TTL:
            return PROBE_CACHE["rows"]
    rows = []
    for name, target in PROBE_TARGETS:
        url = (self_url.rstrip("/") + target) if target.startswith("/") else target
        if target.startswith("/") and not self_url:
            url = f"http://127.0.0.1:{os.environ.get('PORT', '10000')}{target}"
        code, ms = _time_url(url)
        rows.append({"name": name, "url": url, "code": code, "ms": ms,
                     "ok": 200 <= code < 400})
    with PROBE_LOCK:
        PROBE_CACHE["at"] = now
        PROBE_CACHE["rows"] = rows
    return rows


# ---------------------------------------------------------------- storage

def dir_bytes(path: str, cap: int = 20000) -> int:
    total, seen = 0, 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            seen += 1
            if seen > cap:
                return total
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


def storage(tmpdir: str, appdir: str) -> dict:
    du = shutil.disk_usage("/")
    store = os.path.join(tmpdir, "nexora-store.json")
    return {
        "disk": {"used": du.used, "total": du.total, "free": du.free,
                 "pct": round(du.used / du.total * 100, 1) if du.total else 0},
        "app_bytes": dir_bytes(appdir),
        "tmp_bytes": dir_bytes(tmpdir),
        "store_bytes": os.path.getsize(store) if os.path.exists(store) else 0,
        "store_path": store,
        "tmpdir": tmpdir,
    }
