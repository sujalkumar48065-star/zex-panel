#!/usr/bin/env python3
"""Per-project runtimes for the Nexora panel.

Each project is a real, isolated unit: its own directory tree, its own OS
process, its own TCP port, its own environment block, its own JSON data store,
its own log ring and its own API keys. No project can read another's files —
every path is resolved and checked against the project root before it is
touched.

Three runtimes ship:

  static  files served straight off disk by the panel at /p/<id>/
  python  the project's own main.py, spawned on a private port and proxied
          through /p/<id>/app/ so it is reachable from the outside
  worker  a long-lived process with no inbound HTTP, supervised and logged

A supervisor thread restarts anything that dies with autostart enabled, and
records the exit code so the panel can tell a crash from a clean stop.
"""

import base64
import hashlib
import signal
from contextlib import suppress
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from collections import deque

LOG_CAP = 800
MAX_FILE = 4 * 1024 * 1024
STORE_QUOTA = 8 * 1024 * 1024   # bytes of project files kept in the state repo
ZIP_MAX = 16 * 1024 * 1024      # largest archive accepted in one upload
ZIP_TOTAL = 32 * 1024 * 1024    # largest expanded tree accepted from one archive
ZIP_ENTRIES = 800               # ceiling on files inside one archive
DEPS_DIR = ".deps"              # pip --target home, never persisted to the repo
DEPS_TIMEOUT = 300              # seconds pip may take before the install is failed
BUILD_TIMEOUT = 600             # seconds a project build command may take
PORT_BASE = 8100
PORT_TOP = 8999


class AttachedProc:
    """A process that outlived the supervisor, found again after a restart.

    The agent can re-exec itself to pick up new code. The project children keep
    running, so the new process must adopt them instead of starting duplicates
    that fight over the same port. `poll()` checks the pid and the command line,
    which also protects against pid reuse.
    """

    def __init__(self, pid: int, marker: str = "", cwd: str = ""):
        self.pid = int(pid)
        self.marker = marker or ""
        self.cwd = cwd or ""

    def poll(self):
        try:
            os.kill(self.pid, 0)
        except OSError:
            return 0
        if self.cwd:
            try:
                if os.path.realpath("/proc/%d/cwd" % self.pid) != os.path.realpath(self.cwd):
                    return 0
            except OSError:
                return 0
        if self.marker:
            try:
                with open("/proc/%d/cmdline" % self.pid, "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                return 0
            # A custom start command ("node index.js") need not name the
            # entry point; the directory check above already identified it.
            if self.marker not in cmd and not self.cwd:
                return 0
        return None

    def wait(self, timeout=None):
        end = time.time() + timeout if timeout else None
        while self.poll() is None:
            if end and time.time() > end:
                raise subprocess.TimeoutExpired("attached", timeout)
            time.sleep(0.5)
        return 0

    def terminate(self):
        with suppress(OSError):
            os.kill(self.pid, signal.SIGTERM)

    def kill(self):
        with suppress(OSError):
            os.kill(self.pid, signal.SIGKILL)

PY_MAIN = '''#!/usr/bin/env python3
"""Starter runtime for this project.

Listens on $PORT, answers /health, and exposes /api/echo. Replace the body
with whatever the project actually does — the supervisor keeps it running.
"""
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8000"))
NAME = os.environ.get("PROJECT_NAME", "project")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("%s %s" % (self.command, self.path), flush=True)

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            return self._json(200, {"ok": True, "project": NAME})
        self._json(200, {"project": NAME, "path": self.path, "method": "GET"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b""
        self._json(200, {"project": NAME, "path": self.path,
                         "bytes": len(raw)})


ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
'''

WORKER_MAIN = '''#!/usr/bin/env python3
"""Starter worker. Runs forever, logs to stdout, exits cleanly on SIGTERM."""
import os
import signal
import sys
import time

NAME = os.environ.get("PROJECT_NAME", "worker")
running = True


def stop(*_a):
    global running
    running = False


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)

print("worker %s starting" % NAME, flush=True)
i = 0
while running:
    i += 1
    print("tick %d %s" % (i, time.strftime("%H:%M:%S")), flush=True)
    time.sleep(30)
print("worker %s stopped" % NAME, flush=True)
'''

STATIC_INDEX = '''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>__NAME__</title>
  <style>
    :root { color-scheme: dark; }
    body { margin: 0; min-height: 100vh; display: grid; place-items: center;
           font: 16px/1.6 system-ui, sans-serif; background: #0b0a12; color: #e8e4f4; }
    main { max-width: 34rem; padding: 2.5rem; border-radius: 1rem;
           background: #14121f; border: 1px solid #262238; }
    h1 { margin: 0 0 .4rem; font-size: 1.5rem; }
    code { background: #1e1b2c; padding: .15rem .4rem; border-radius: .3rem; }
    p { color: #a8a2c0; }
  </style>
</head>
<body>
  <main>
    <h1>__NAME__</h1>
    <p>This project is live, served by the 𝐑ᴜɴ 𝐖ᴀʏ panel from its own
       isolated directory.</p>
    <p>Upload files from the File Manager, or drop them in
       <code>/tmp/nx/projects/__ID__/</code>.</p>
  </main>
</body>
</html>
'''


def _now() -> int:
    return int(time.time())


def _safe_name(raw: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", (raw or "").lower()).strip("-")
    return s[:32] or "project"


def _safe_rel(path: str) -> str:
    """Normalise a user-supplied relative path, rejecting traversal."""
    path = (path or "").replace("\\", "/").lstrip("/")
    parts = []
    for part in path.split("/"):
        if part in ("", ".", ".."):
            continue
        parts.append(part)
    return "/".join(parts)


def key_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


# ---------------------------------------------------------------- protection

# an upload is never trusted: these are the shapes that turn a "web asset"
# into something that runs on someone's machine
SUSPECT_EXT = {".exe", ".dll", ".scr", ".msi", ".bat", ".cmd", ".com", ".pif",
               ".vbs", ".vbe", ".js", ".jse", ".wsf", ".ps1", ".psm1", ".jar",
               ".sh", ".elf", ".so", ".apk", ".hta", ".lnk"}
SUSPECT_SIG = [
    (b"eval(base64", "base64 eval"),
    (b"eval(atob(", "base64 eval"),
    (b"Runtime.getRuntime().exec", "java exec"),
    (b"WScript.Shell", "windows script host"),
    (b"document.cookie", "cookie read"),
    (b"powershell -e", "encoded powershell"),
    (b"cryptography.fernet", "payload encryption"),
]
SCAN_SKIP = {"logs"}
SCAN_MAX_FILES = 800
SCAN_MAX_BYTES = 4 * 1024 * 1024


# Same rule as the node agent: a project process gets a clean environment.
# The panel's own ADMIN_PASSWORD and provider keys must not reach project code.
KEEP_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "PYTHONUNBUFFERED")


def project_env(pid: str, rec: dict, proj_dir: str, port: int, deps: str = "") -> dict:
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ}
    env.update({"PORT": str(port), "PROJECT_ID": pid, "PROJECT_NAME": rec["name"],
                "PROJECT_DIR": proj_dir, "PYTHONUNBUFFERED": "1"})
    if deps and os.path.isdir(deps):
        env["PYTHONPATH"] = deps
    env.update({str(k): str(v) for k, v in (rec.get("env") or {}).items()})
    return env


class Manager:
    def __init__(self, store, save, log, tmpdir, self_url="",
                 blob_load=None, blob_save=None):
        self.store = store            # callable -> dict
        self.save = save              # callable -> None
        self.log = log                # callable(msg, level)
        self.blob_load = blob_load    # callable(pid) -> dict | None
        self.blob_save = blob_save    # callable(pid, dict) -> None
        self.root = os.environ.get("AGENT_ROOT") or os.path.join(tmpdir, "nx", "projects")
        self.self_url = self_url
        os.makedirs(self.root, exist_ok=True)
        self.lock = threading.RLock()
        self.procs = {}               # id -> subprocess.Popen
        self.rings = {}               # id -> deque
        self.ports = {}               # id -> port
        self.started = {}             # id -> ts
        self.exits = {}               # id -> {"code", "at"}
        self.crashes = {}             # id -> [unix times of recent starts]
        self.health_misses = {}       # id -> consecutive failed health probes
        self._start_locks = {}        # id -> threading.Lock, one start at a time
        self._readers = {}
        self._blobs = {}              # id -> {"files": {rel: b64}, "dirs": [...]}
        self._normalize()
        self._hydrate()
        self._materialize()
        self.pidfile = os.path.join(os.path.dirname(self.root), "proc-pids.json")
        self._restart_logged = set()
        self._reattach()
        threading.Thread(target=self._boot_autostart, daemon=True).start()

    def _boot_autostart(self):
        """Bring every autostart project up once the payload is on disk."""
        if os.environ.get("AGENT_AUTOSTART", "1").lower() in ("0", "false", "no", "off"):
            return
        time.sleep(1.0)
        for rec in self._projects():
            pid = rec.get("id")
            if not pid or not rec.get("autostart"):
                continue
            if str(rec.get("desired_state") or "running") == "stopped":
                continue
            if rec.get("runtime", "static") == "static":
                continue
            try:
                self.start(pid)
            except Exception as e:
                self.plog(pid, f"boot autostart failed: {e}", "ERROR")

    # ------------------------------------------------------------ blobs

    def _blob(self, pid: str) -> dict:
        with self.lock:
            blob = self._blobs.get(pid)
            if blob is None:
                blob = {"files": {}, "dirs": []}
                self._blobs[pid] = blob
            return blob

    def _hydrate(self):
        """Pull every project's file payload from the state repo, in parallel."""
        if not self.blob_load:
            return
        pids = [r.get("id") for r in self._projects() if r.get("id")]
        if not pids:
            return
        results = {}

        def pull(pid):
            try:
                results[pid] = self.blob_load(pid) or {}
            except Exception as e:
                self.log(f"hydrate {pid} failed: {e}", "WARN")
                results[pid] = {}

        threads = [threading.Thread(target=pull, args=(pid,), daemon=True)
                   for pid in pids[:16]]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        for pid in pids:
            blob = results.get(pid) or {}
            self._blobs[pid] = {
                "files": {k: v for k, v in (blob.get("files") or {}).items()
                          if isinstance(v, str)},
                "dirs": [str(d) for d in (blob.get("dirs") or [])],
            }

    def _persist(self, pid: str):
        if not self.blob_save:
            return
        blob = self._blob(pid)
        try:
            self.blob_save(pid, {"files": dict(blob["files"]),
                                 "dirs": list(blob["dirs"])})
        except Exception as e:
            self.log(f"persist {pid} failed: {e}", "WARN")

    def _stored_bytes(self) -> int:
        total = 0
        with self.lock:
            for blob in self._blobs.values():
                for b64 in blob["files"].values():
                    total += len(b64) * 3 // 4
        return total

    def _materialize(self):
        """Write every stored file back to disk. Render wipes /tmp on deploy."""
        for rec in self._projects():
            pid = rec.get("id")
            if not pid:
                continue
            try:
                os.makedirs(self.dir(pid), exist_ok=True)
                for sub in ("images", "logs", "data"):
                    os.makedirs(self.path(pid, sub), exist_ok=True)
                blob = self._blob(pid)
                for rel in blob["dirs"]:
                    os.makedirs(self.path(pid, rel), exist_ok=True)
                for rel, b64 in blob["files"].items():
                    target = self.path(pid, rel)
                    os.makedirs(os.path.dirname(target) or self.dir(pid), exist_ok=True)
                    with open(target, "wb") as f:
                        f.write(base64.b64decode(b64))
                runtime = rec.get("runtime", "static")
                if runtime == "static" and not os.path.exists(self.path(pid, "index.html")):
                    open(self.path(pid, "index.html"), "w").write(
                        STATIC_INDEX.replace("__NAME__", rec.get("name", pid)).replace("__ID__", pid))
                if runtime in ("python", "worker") and not os.path.exists(self.path(pid, "main.py")):
                    open(self.path(pid, "main.py"), "w").write(
                        PY_MAIN if runtime == "python" else WORKER_MAIN)
            except Exception as e:
                self.log(f"materialize {pid} failed: {e}", "WARN")

    def _normalize(self):
        """Backfill records written before runtimes existed."""
        changed = False
        for rec in self._projects():
            if "runtime" not in rec:
                rec["runtime"] = {"website": "static", "bot": "worker",
                                  "api": "python"}.get(
                                      str(rec.get("type", "")).lower(), "static")
                rec["autostart"] = False
                rec.setdefault("env", {})
                rec.setdefault("data", {})
                rec.setdefault("keys", [])
                changed = True
            try:
                os.makedirs(self.dir(rec["id"]), exist_ok=True)
            except OSError:
                pass
        if changed:
            self.save()

    # ------------------------------------------------------------ store

    def _projects(self) -> list:
        return self.store().get("projects", [])

    def _save(self):
        self.save()

    def _find(self, pid: str):
        for p in self._projects():
            if p.get("id") == pid:
                return p
        return None

    def _mutate(self, fn):
        with self.lock:
            st = self.store()
            st.setdefault("projects", [])
            fn(st["projects"])
            self.save()

    # ------------------------------------------------------------ logs

    def ring(self, pid: str) -> deque:
        with self.lock:
            if pid not in self.rings:
                self.rings[pid] = deque(maxlen=LOG_CAP)
            return self.rings[pid]

    def plog(self, pid: str, msg: str, level: str = "INFO"):
        entry = {"t": _now(), "level": level, "msg": msg[:2000]}
        self.ring(pid).append(entry)
        self.log(f"[{pid}] {msg[:300]}", level if level != "INFO" else "INFO")

    def logs(self, pid: str, n: int = 200) -> list:
        return list(self.ring(pid))[-n:]

    # ------------------------------------------------------------ ports

    def _free_port(self) -> int:
        used = set(self.ports.values())
        for port in range(PORT_BASE, PORT_TOP):
            if port in used:
                continue
            with socket.socket() as s:
                try:
                    s.bind(("127.0.0.1", port))
                except OSError:
                    continue
            return port
        raise RuntimeError("no free port in range")

    def port(self, pid: str) -> int:
        with self.lock:
            if pid not in self.ports:
                self.ports[pid] = self._free_port()
            return self.ports[pid]

    # ------------------------------------------------------------ lifecycle

    def dir(self, pid: str) -> str:
        return os.path.join(self.root, pid)

    def path(self, pid: str, rel: str = "") -> str:
        base = self.dir(pid)
        target = os.path.abspath(os.path.join(base, _safe_rel(rel)))
        if target != base and not target.startswith(base + os.sep):
            raise ValueError("path escapes project root")
        return target

    def create(self, body: dict) -> dict:
        name = (body.get("name") or "").strip()
        if not name:
            raise ValueError("name required")
        pid = _safe_name(body.get("id") or name)
        with self.lock:
            if self._find(pid):
                pid = f"{pid}-{secrets.token_hex(2)}"
            runtime = body.get("runtime") or body.get("type") or "static"
            runtime = {"website": "static", "web": "static", "bot": "worker",
                       "api": "python"}.get(runtime, runtime)
            if runtime not in ("static", "python", "worker"):
                runtime = "static"
            entry = _safe_rel(str(body.get("entry") or "main.py")) or "main.py"
            autostart = bool(body.get("autostart", runtime != "static"))
            rec = {
                "id": pid, "name": name, "runtime": runtime,
                "region": body.get("region", "render / oregon"),
                "note": body.get("note", ""),
                "autostart": autostart,
                "desired_state": "running" if autostart else "stopped",
                "created": _now(), "env": {}, "data": {},
                "keys": [], "health_path": str(body.get("health_path") or ""),
                "public": bool(body.get("public", True)),
                "entry": entry,
                "python": str(body.get("python") or ""),
                "restart_policy": str(body.get("restart_policy") or "always"),
                "heartbeat_file": str(body.get("heartbeat_file") or ""),
                "stall_s": max(30, int(body.get("stall_s") or 900)),
                "schedule": list(body.get("schedule") or []),
                "build_cmd": str(body.get("build_cmd") or ""),
                "start_cmd": str(body.get("start_cmd") or body.get("cmd") or ""),
                "url": "",
            }
            os.makedirs(self.dir(pid), exist_ok=True)
            os.makedirs(self.path(pid, "images"), exist_ok=True)
            os.makedirs(self.path(pid, "logs"), exist_ok=True)
            os.makedirs(self.path(pid, "data"), exist_ok=True)
            starter = {}
            if runtime == "static":
                starter["index.html"] = STATIC_INDEX.replace("__NAME__", name).replace("__ID__", pid)
            elif runtime == "python":
                starter[entry] = PY_MAIN
            elif runtime == "worker":
                starter[entry] = WORKER_MAIN
            blob = self._blob(pid)
            blob["files"] = {k: base64.b64encode(v.encode()).decode()
                             for k, v in starter.items()}
            blob["dirs"] = ["images", "logs", "data"]
            for rel, text in starter.items():
                open(self.path(pid, rel), "w").write(text)
            self._mutate(lambda projs: projs.append(rec))
            self._persist(pid)
            self.plog(pid, f"project created · {runtime} · {name}")
            # A project the user just asked to start must start now. The
            # AGENT_AUTOSTART switch only controls replaying old projects on a
            # fresh node; it must not make the Create button look broken.
            if rec["autostart"]:
                try:
                    self.start(pid)
                except Exception as e:
                    self.plog(pid, f"autostart failed: {e}", "ERROR")
            return self.get(pid)

    def get(self, pid: str):
        rec = self._find(pid)
        if not rec:
            return None
        out = dict(rec)
        if out.get("env"):
            out["env_keys"] = sorted(out["env"].keys())
            out["env"] = self.mask_env(out["env"])
        else:
            out["env"], out["env_keys"] = {}, []
        proc = self.procs.get(pid)
        alive = proc is not None and proc.poll() is None
        runtime = rec.get("runtime", "static")
        out["pid"] = proc.pid if proc else None
        if runtime == "static":
            # a static project has no process: it is either serving the files
            # the panel already holds, or it has nothing to serve
            root = self.dir(pid)
            has_files = False
            if os.path.isdir(root):
                for _r, _d, fs in os.walk(root):
                    if fs:
                        has_files = True
                        break
            out["status"] = "SERVING" if has_files else "EMPTY"
        else:
            out["status"] = "RUNNING" if alive else ("STOPPED" if proc is None else "EXITED")
            lb = rec.get("last_build") or {}
            if (not alive and lb.get("ok") is False
                    and lb.get("phase") in ("BUILD_FAILED", "DEPS_FAILED", "ERROR")):
                out["status"] = str(lb["phase"])
        out["port"] = self.ports.get(pid) if runtime != "static" else None
        out["uptime_s"] = int(time.time() - self.started[pid]) if alive and pid in self.started else 0
        out["last_exit"] = self.exits.get(pid)
        out["log_lines"] = len(self.ring(pid))
        out["url"] = (f"{self.self_url}/p/{pid}/" if self.self_url else f"/p/{pid}/")
        out["file_count"] = sum(len(fs) for _r, _d, fs in os.walk(self.dir(pid)))
        out["collections"] = sorted((rec.get("data") or {}).keys())
        out["keys"] = [{"id": k["id"], "label": k["label"], "scope": k["scope"],
                        "created": k["created"], "last_used": k.get("last_used"),
                        "uses": k.get("uses", 0)} for k in rec.get("keys", [])]
        return out

    def scan(self, pid: str, seal: bool = False) -> dict:
        """Hash every file, diff against the sealed manifest, flag shapes.

        logs/ is excluded — it is append-only runtime output, not content.
        """
        rec = self._find(pid)
        if not rec:
            raise ValueError("unknown project")
        root = self.dir(pid)
        manifest, suspects, total, truncated = {}, [], 0, False
        baselined = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in SCAN_SKIP]
            for fn in filenames:
                if len(manifest) >= SCAN_MAX_FILES:
                    truncated = True
                    break
                full = os.path.join(dirpath, fn)
                rel = os.path.relpath(full, root).replace(os.sep, "/")
                try:
                    size = os.path.getsize(full)
                    if size > SCAN_MAX_BYTES:
                        manifest[rel] = "large:%d" % size
                        total += size
                        continue
                    with open(full, "rb") as fh:
                        blob = fh.read()
                except OSError:
                    continue
                manifest[rel] = hashlib.sha256(blob).hexdigest()
                total += size
                ext = os.path.splitext(fn)[1].lower()
                if ext in SUSPECT_EXT:
                    suspects.append({"path": rel, "reason": "executable " + ext})
                    continue
                for sig, why in SUSPECT_SIG:
                    if sig in blob[:65536]:
                        suspects.append({"path": rel, "reason": why})
                        break
        base = rec.get("manifest") or {}
        added = sorted(k for k in manifest if k not in base)
        changed = sorted(k for k in manifest if k in base and manifest[k] != base[k])
        removed = sorted(k for k in base if k not in manifest)
        if seal:
            rec["manifest"] = manifest
            rec["sealed_at"] = _now()
            self._save()
            self.plog(pid, f"sealed {len(manifest)} files")
            baselined = len(added) + len(changed) + len(removed)
            added = changed = removed = []
        return {
            "project": pid, "files": len(manifest), "bytes": total,
            "truncated": truncated,
            "sealed_at": rec.get("sealed_at"),
            "sealed": bool(rec.get("manifest")),
            "added": added[:80], "changed": changed[:80], "removed": removed[:80],
            "suspects": suspects[:80],
            "counts": {"added": len(added), "changed": len(changed),
                       "removed": len(removed), "suspects": len(suspects)},
            "clean": not (added or changed or removed or suspects),
            "baselined": baselined,
        }

    def list(self) -> list:
        return [self.get(p["id"]) for p in self._projects() if p.get("id")]

    def update(self, pid: str, body: dict) -> dict:
        rec = self._find(pid)
        if not rec:
            raise ValueError("unknown project")
        for field in ("name", "note", "region", "health_path", "build_cmd",
                      "start_cmd", "cmd", "heartbeat_file", "restart_policy",
                      "entry", "python"):
            if field in body:
                rec[field] = str(body.get(field) or "")
        if "entry" in body:
            rec["entry"] = _safe_rel(str(body.get("entry") or "")) or "main.py"
        if "stall_s" in body:
            try:
                rec["stall_s"] = max(30, min(86400, int(body.get("stall_s") or 900)))
            except (TypeError, ValueError):
                rec["stall_s"] = 900
        if "autostart" in body:
            rec["autostart"] = bool(body["autostart"])
        if "public" in body:
            rec["public"] = bool(body["public"])
        if isinstance(body.get("schedule"), list):
            now = _now()
            rows = []
            for raw in body["schedule"][:64]:
                if not isinstance(raw, dict):
                    continue
                row = {"action": str(raw.get("action") or "restart"),
                       "enabled": bool(raw.get("enabled", True))}
                if raw.get("every"):
                    try:
                        row["every"] = max(30, min(604800, int(raw["every"])))
                    except (TypeError, ValueError):
                        continue
                elif raw.get("at"):
                    if not re.match(r"^\d{1,2}:\d{2}$", str(raw["at"])):
                        continue
                    row["at"] = str(raw["at"])
                else:
                    continue
                row["last"] = int(raw.get("last") or now)
                rows.append(row)
            rec["schedule"] = rows
        if isinstance(body.get("env"), dict):
            env = dict(rec.get("env") or {})
            for k, v in body["env"].items():
                text = str(v if v is not None else "")
                # The UI only ever sees masked values. Echoing one back is a
                # no-op, not a write of eight bullets over the real secret.
                if text.startswith(self.MASK):
                    continue
                env[str(k)[:64]] = text[:2000]
            rec["env"] = env
        for k in (body.get("unset") or []):
            (rec.get("env") or {}).pop(str(k), None)
        self._save()
        return self.get(pid)

    def delete(self, pid: str) -> bool:
        rec = self._find(pid)
        if not rec:
            return False
        self.stop(pid)
        shutil.rmtree(self.dir(pid), ignore_errors=True)
        self._mutate(lambda projs: projs.remove(rec))
        with self.lock:
            self.ports.pop(pid, None)
            self.rings.pop(pid, None)
            self.exits.pop(pid, None)
            self._blobs.pop(pid, None)
        if self.blob_save:
            try:
                self.blob_save(pid, {"files": {}, "dirs": [], "deleted": True})
            except Exception:
                pass
        self.log(f"project deleted: {pid}", "WARN")
        return True

    MASK = "\u2022" * 8

    @staticmethod
    def mask_env(env: dict) -> dict:
        out = {}
        for k, v in (env or {}).items():
            text = str(v or "")
            out[k] = "" if not text else ("\u2022" * 8) + (text[-2:] if len(text) > 4 else "")
        return out

    def backoff_remaining(self, pid: str) -> int:
        hist = [t for t in self.crashes.get(pid, []) if time.time() - t < 600]
        self.crashes[pid] = hist
        if len(hist) < 3:
            return 0
        wait = min(300, 15 * (2 ** (len(hist) - 3)))
        return max(0, int(wait - (time.time() - hist[-1])))

    def kill_group(self, pid: str, grace: int = 6) -> int:
        """Kill the session the app owns, then anything left in its directory."""
        proc = self.procs.get(pid)
        killed = 0
        if proc:
            try:
                pgid = os.getpgid(proc.pid)
            except Exception:
                pgid = None
            if pgid:
                with suppress(Exception):
                    os.killpg(pgid, signal.SIGTERM)
                    killed += 1
            try:
                proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                with suppress(Exception):
                    os.killpg(pgid, signal.SIGKILL)
                with suppress(Exception):
                    proc.kill()
            if pgid:
                with suppress(Exception):
                    os.killpg(pgid, signal.SIGKILL)
        return killed

    def kill(self, pid: str, keep_desired: bool = False) -> dict:
        """Stop the project and sweep anything left in its directory.

        keep_desired leaves desired_state alone so the supervisor can bring a
        wedged process back. The API kill is a hard stop and records it.
        """
        rec = self._find(pid)
        if rec and not keep_desired:
            rec["desired_state"] = "stopped"
            self._save()
        n = self.kill_group(pid)
        self.procs.pop(pid, None)
        self.crashes.pop(pid, None)
        root = self.dir(pid)
        with suppress(Exception):
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                try:
                    cwd = os.readlink("/proc/%s/cwd" % entry)
                except OSError:
                    continue
                if cwd == root or cwd.startswith(root + os.sep):
                    with suppress(OSError):
                        os.kill(int(entry), signal.SIGKILL)
                        n += 1
        self.plog(pid, f"kill all · {n} group(s)", "WARN")
        return {"ok": True, "killed": n, "project": self.get(pid) or {}}

    # ------------------------------------------------------------ runtime

    def _interpreter(self, rec: dict) -> str:
        raw = str(rec.get("python") or "").strip()
        if raw and os.path.isfile(raw) and os.access(raw, os.X_OK):
            return raw
        return sys.executable

    def _entry(self, rec: dict) -> str:
        return _safe_rel(str(rec.get("entry") or "main.py")) or "main.py"

    def _deps_env(self, pid: str, rec: dict, port: int) -> dict:
        return project_env(pid, rec, self.dir(pid), port, self.path(pid, DEPS_DIR))

    def run_build(self, pid: str) -> dict:
        """Run the project's build command, if it has one.

        A real host separates build from run: the build may install OS or npm
        packages, compile assets and fail loudly, and it is not retried every
        twenty seconds by the supervisor. `build_cmd` is that hook; an empty
        value means there is nothing to build.
        """
        rec = self._find(pid)
        if not rec:
            raise ValueError("unknown project")
        cmd = str(rec.get("build_cmd") or "").strip()
        if not cmd:
            return {"ok": True, "skipped": True, "tail": []}
        self.plog(pid, "build: " + cmd[:300])
        env = self._deps_env(pid, rec, int(rec.get("port") or 0))
        try:
            proc = subprocess.run(["bash", "-lc", cmd], cwd=self.dir(pid),
                                  env=env, capture_output=True, timeout=BUILD_TIMEOUT)
        except subprocess.TimeoutExpired:
            out = {"ok": False, "phase": "BUILD_FAILED", "tail": ["timeout"]}
            rec["last_build"] = dict(out, at=_now())
            self._save()
            self.plog(pid, f"build timed out after {BUILD_TIMEOUT}s", "ERROR")
            return out
        raw = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        tail = [ln for ln in raw.strip().splitlines() if ln.strip()][-20:]
        ok = proc.returncode == 0
        rec["last_build"] = {"ok": ok, "phase": "" if ok else "BUILD_FAILED",
                             "code": proc.returncode, "at": _now(), "cmd": cmd}
        self._save()
        for line in tail[-8:]:
            self.plog(pid, "build: " + line[:300], "OUT" if ok else "ERROR")
        if ok:
            self.plog(pid, "build ready")
        else:
            self.plog(pid, f"build failed (code {proc.returncode})", "ERROR")
        return {"ok": ok, "code": proc.returncode, "tail": tail}

    def _pid_lock(self, pid: str) -> threading.Lock:
        """One start at a time per project.

        Resume-on-new-session, the watchdog and a person pressing Start can
        all call start() in the same second. The old body checked "is a
        process live?" and then spawned without holding anything, so both
        callers passed the check: two bots, one token, two answers per
        command. The lock makes the check and the spawn one decision.
        """
        with self.lock:
            lock = self._start_locks.get(pid)
            if lock is None:
                lock = self._start_locks[pid] = threading.Lock()
            return lock

    def project_pids(self, pid: str) -> list:
        """Every live OS pid whose working directory is this project.

        The supervisor only knows the children it spawned. A process adopted
        from a dead agent, a second agent on the same host, or a child that
        outlived a kill is invisible there and keeps polling the same bot
        token. /proc is the only source that sees all of them.
        """
        root = os.path.realpath(self.dir(pid))
        rows = []
        try:
            names = os.listdir("/proc")
        except OSError:
            return rows
        me = os.getpid()
        for name in names:
            if not name.isdigit():
                continue
            n = int(name)
            if n == me:
                continue
            try:
                cwd = os.path.realpath("/proc/%d/cwd" % n)
            except OSError:
                continue
            if cwd != root and not cwd.startswith(root + os.sep):
                continue
            try:
                with open("/proc/%d/cmdline" % n, "rb") as f:
                    cmd = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
            except OSError:
                cmd = ""
            rows.append({"pid": n, "cmd": cmd[:300]})
        return rows

    def kill_duplicates(self, pid: str, keep: int = 0) -> list:
        """Kill project processes that are not the one we mean to keep.

        Called before a start and after a stop. Two pollers on one token is
        exactly the failure that makes a single command look answered many
        times, and a stop that only clears the process table leaves the
        poller running.
        """
        victims = [r for r in self.project_pids(pid) if r["pid"] != int(keep or 0)]
        if not victims:
            return []
        for row in victims:
            with suppress(OSError):
                os.kill(int(row["pid"]), signal.SIGTERM)
        time.sleep(0.4)
        for row in victims:
            with suppress(OSError):
                os.kill(int(row["pid"]), signal.SIGKILL)
        self.plog(pid, "duplicate sweep · stopped %d process(es)" % len(victims),
                  "WARN")
        return victims

    def start(self, pid: str) -> dict:
        with self._pid_lock(pid):
            return self._start_locked(pid)

    def _start_locked(self, pid: str) -> dict:
        rec = self._find(pid)
        if not rec:
            raise ValueError("unknown project")
        rec["desired_state"] = "running"
        if rec.get("runtime", "static") == "static":
            self._save()
            return self.get(pid)
        wait = self.backoff_remaining(pid)
        if wait > 0:
            self.plog(pid, f"crash loop · backing off {wait}s", "WARN")
            return {"id": pid, "status": "BACKOFF", "retry_in": wait}
        proc = self.procs.get(pid)
        if proc and proc.poll() is None:
            self._save()
            return self.get(pid)
        os.makedirs(self.dir(pid), exist_ok=True)
        # Nothing we track is alive at this point. Any process still sitting
        # in the project directory is an orphan from a killed agent, a second
        # supervisor or a stop that missed it; letting it run beside the new
        # one gives one bot two pollers.
        self.kill_duplicates(pid)

        # Build first. A failed build is a failed deploy, not a process that
        # starts and then dies with an import error three seconds later.
        build = self.run_build(pid)
        if not build.get("ok"):
            self._save()
            out = self.get(pid)
            out["status"] = "BUILD_FAILED"
            out["error"] = "build failed"
            return out

        # Requirements are rebuilt whenever the file changes. install_deps()
        # already skips an unchanged digest, so this is cheap on every start
        # and correct after an edit, which the old directory check was not.
        req = self.path(pid, "requirements.txt")
        if os.path.isfile(req):
            try:
                deps = self.install_deps(pid)
            except Exception as e:
                deps = {"ok": False, "tail": [str(e)]}
            if not deps.get("ok"):
                rec["last_build"] = {"ok": False, "phase": "DEPS_FAILED",
                                     "at": _now(), "tail": deps.get("tail") or []}
                self._save()
                out = self.get(pid)
                out["status"] = "DEPS_FAILED"
                out["error"] = "dependency install failed"
                return out

        port = self.port(pid)
        env = self._deps_env(pid, rec, port)
        entry = self._entry(rec)
        target = self.path(pid, entry)
        if not os.path.exists(target):
            if entry == "main.py":
                open(target, "w").write(PY_MAIN if rec.get("runtime") == "python" else WORKER_MAIN)
            else:
                rec["last_build"] = {"ok": False, "phase": "ERROR", "at": _now(),
                                     "tail": [f"entry point {entry} not found"]}
                self._save()
                self.plog(pid, f"entry point {entry} not found", "ERROR")
                out = self.get(pid)
                out["status"] = "ERROR"
                out["error"] = f"entry point {entry} not found"
                return out
        python = self._interpreter(rec)
        start_cmd = str(rec.get("start_cmd") or rec.get("cmd") or "").strip()
        argv = ["bash", "-lc", start_cmd] if start_cmd else [python, "-u", target]
        logf = open(self.path(pid, "logs/runtime.log"), "ab", buffering=0)
        proc = subprocess.Popen(
            argv, cwd=self.dir(pid), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, bufsize=0, close_fds=True,
            start_new_session=True)
        self.crashes.setdefault(pid, []).append(time.time())
        self.procs[pid] = proc
        self.started[pid] = time.time()
        self.exits.pop(pid, None)
        rec["last_build"] = {"ok": True, "at": _now(), "cmd": start_cmd or entry}
        self._save()
        self._save_pids()
        self.plog(pid, f"started pid {proc.pid} on port {port}" +
                  (f" · {start_cmd[:120]}" if start_cmd else f" · {entry}"))
        threading.Thread(target=self._pump, args=(pid, proc, logf),
                         daemon=True).start()
        if rec.get("runtime") == "python" and not start_cmd:
            threading.Thread(target=self._wait_http, args=(pid, port),
                             daemon=True).start()
        return self.get(pid)

    def _pump(self, pid: str, proc: subprocess.Popen, logf):
        try:
            for raw in iter(proc.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").rstrip()
                if not line:
                    continue
                self.ring(pid).append({"t": _now(), "level": "OUT", "msg": line[:2000]})
                try:
                    logf.write((line + "\n").encode())
                except OSError:
                    pass
        except Exception:
            pass
        code = proc.wait()
        self.exits[pid] = {"code": code, "at": _now()}
        level = "INFO" if code == 0 else "ERROR"
        self.plog(pid, f"process exited code {code}", level)
        try:
            logf.close()
        except OSError:
            pass

    def _wait_http(self, pid: str, port: int):
        rec = self._find(pid) or {}
        path = str(rec.get("health_path") or "/health") or "/health"
        if not path.startswith("/"):
            path = "/" + path
        for _ in range(40):
            time.sleep(0.5)
            proc = self.procs.get(pid)
            if not proc or proc.poll() is not None:
                return
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}{path}", timeout=2) as r:
                    if r.status < 500:
                        self.plog(pid, f"healthy on :{port}{path}")
                        return
            except urllib.error.HTTPError as e:
                if e.code < 500:
                    self.plog(pid, f"answering on :{port}{path} ({e.code})")
                    return
            except Exception:
                continue
        self.plog(pid, f"no {path} response after 20s", "WARN")

    def stop(self, pid: str) -> dict:
        rec = self._find(pid)
        if rec:
            # Stop must stick. The old supervisor only looked at autostart and
            # brought the process back twenty seconds later, so the button
            # looked like it did nothing.
            rec["desired_state"] = "stopped"
            self._save()
        proc = self.procs.get(pid)
        if proc:
            # Kill the process group, not the wrapper: the app's children
            # would otherwise survive and keep polling against the same token.
            self.kill_group(pid)
            self.procs.pop(pid, None)
        # A stop must stop. With no tracked process the old body returned
        # "stopped" while an orphan kept running and answering, which is worse
        # than an error: the panel showed a stopped project that was still
        # live on Telegram, and the next Start added a second poller.
        left = self.kill_duplicates(pid)
        self.plog(pid, "stopped by request" +
                  (" · swept %d orphan(s)" % len(left) if left else ""))
        self._save_pids()
        return self.get(pid)

    def restart(self, pid: str) -> dict:
        rec = self._find(pid)
        if rec:
            rec["desired_state"] = "running"
            self._save()
        # Pressing Restart is a human saying "try again now"; a crash budget
        # collected by an earlier loop must not make the button look dead.
        self.crashes.pop(pid, None)
        self.stop(pid)
        time.sleep(0.3)
        return self.start(pid)

    def health_check(self, pid: str, rec: dict) -> bool:
        """A live process can still be wedged; ask its health path.

        A worker has no port, so its liveness proof is a heartbeat file the
        process touches. Both checks are honoured when both are configured.
        """
        runtime = rec.get("runtime")
        heart = str(rec.get("heartbeat_file") or "").strip()
        if heart:
            target = self.path(pid, heart)
            try:
                age = time.time() - os.path.getmtime(target)
            except OSError:
                return False
            if age > max(30, int(rec.get("stall_s") or 900)):
                return False
        if runtime != "python":
            return True
        # A python app gets a grace window to bind and migrate. Checking one
        # second after spawn restarts apps that were still booting.
        if time.time() - float(self.started.get(pid) or 0) < 30:
            return True
        path = str(rec.get("health_path") or "")
        if not path:
            return True
        if not path.startswith("/"):
            path = "/" + path
        url = "http://127.0.0.1:%d%s" % (self.port(pid), path)
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=5) as r:
                r.read(512)
                return r.status < 500
        except urllib.error.HTTPError as e:
            # 404/401/403 means the app is listening and routing; only 5xx is
            # the app saying it is broken.
            return e.code < 500
        except Exception:
            return False

    def _should_restart(self, pid: str, rec: dict) -> bool:
        policy = str(rec.get("restart_policy") or "always")
        if policy == "never":
            return False
        if policy == "on-failure":
            last = self.exits.get(pid) or {}
            return last.get("code") not in (None, 0)
        return True

    def _run_schedule_action(self, pid: str, rec: dict, action: str) -> None:
        if action == "start":
            self.start(pid)
        elif action == "stop":
            self.stop(pid)
        elif action == "restart":
            self.restart(pid)
        elif action == "ping":
            ok = self.health_check(pid, rec)
            self.plog(pid, "schedule ping · " + ("healthy" if ok else "failed"),
                      "INFO" if ok else "WARN")

    def _schedule_tick(self, rec: dict, now: float) -> None:
        rows = rec.get("schedule") or []
        if not isinstance(rows, list) or not rows:
            return
        changed = False
        pid = rec.get("id")
        for entry in rows:
            if not isinstance(entry, dict) or not entry.get("enabled", True):
                continue
            due = False
            if entry.get("every"):
                try:
                    due = now - float(entry.get("last") or 0) >= int(entry["every"])
                except (TypeError, ValueError):
                    due = False
            elif entry.get("at"):
                try:
                    hh, mm = [int(x) for x in str(entry["at"]).split(":", 1)]
                    lt = time.localtime(now)
                    due = ((lt.tm_hour * 60 + lt.tm_min) >= hh * 60 + mm
                           and time.strftime("%Y-%m-%d", lt)
                           != time.strftime("%Y-%m-%d", time.localtime(float(entry.get("last") or 0)))
                           if entry.get("last") else True)
                except Exception:
                    due = False
            if not due:
                continue
            action = str(entry.get("action") or "restart")
            try:
                self._run_schedule_action(pid, rec, action)
                self.plog(pid, f"schedule: {action}")
            except Exception as e:
                self.plog(pid, f"schedule {action} failed: {e}", "ERROR")
            entry["last"] = int(now)
            changed = True
        if changed:
            self._save()

    def supervise(self, interval: int = 20):
        while True:
            time.sleep(interval)
            try:
                now = time.time()
                for rec in self._projects():
                    pid = rec.get("id")
                    if not pid or rec.get("runtime") == "static":
                        continue
                    self._schedule_tick(rec, now)
                    if not rec.get("autostart"):
                        continue
                    if str(rec.get("desired_state") or "running") == "stopped":
                        continue
                    proc = self.procs.get(pid)
                    if proc is not None and proc.poll() is None:
                        if self.health_check(pid, rec):
                            self.health_misses.pop(pid, None)
                        else:
                            n = self.health_misses.get(pid, 0) + 1
                            self.health_misses[pid] = n
                            self.plog(pid, f"health check failed · {n}/3", "WARN")
                            if n >= 3:
                                self.health_misses.pop(pid, None)
                                self.plog(pid, "unhealthy · restarting", "WARN")
                                self.kill(pid, keep_desired=True)
                        continue
                    self.health_misses.pop(pid, None)
                    if proc is None or proc.poll() is not None:
                        lb = rec.get("last_build") or {}
                        if lb and lb.get("ok") is False and lb.get("phase") in (
                                "BUILD_FAILED", "DEPS_FAILED", "ERROR"):
                            if pid not in self._restart_logged:
                                self._restart_logged.add(pid)
                                self.plog(pid, "deploy failed (" + str(lb.get("phase"))
                                          + ") · fix it and press Start", "WARN")
                            continue
                        if not self._should_restart(pid, rec):
                            if pid not in self._restart_logged:
                                self._restart_logged.add(pid)
                                self.plog(pid, "restart policy is "
                                          + str(rec.get("restart_policy") or "always")
                                          + " · not restarting")
                            continue
                        self._restart_logged.discard(pid)
                        wait = self.backoff_remaining(pid)
                        if wait > 0:
                            continue          # crash loop: stay quiet and wait
                        self.plog(pid, "supervisor: restarting", "WARN")
                        try:
                            out = self.start(pid)
                            if out.get("status") == "BACKOFF":
                                self.plog(pid, "supervisor: backing off", "WARN")
                        except Exception as e:
                            self.plog(pid, f"supervisor restart failed: {e}", "ERROR")
            except Exception as e:
                self.log(f"supervisor error: {e}", "ERROR")

    # ------------------------------------------------------------ adoption

    def _save_pids(self) -> None:
        """Remember which OS pid belongs to which project.

        The agent re-execs itself to load new code. Without this map the new
        process would see no children, assume every autostart project is dead,
        and start a second copy on the same port.
        """
        rows = {}
        for pid, proc in list(self.procs.items()):
            try:
                if proc.poll() is None:
                    rows[pid] = {"os_pid": int(proc.pid),
                                 "port": self.ports.get(pid),
                                 "started": int(self.started.get(pid) or time.time())}
            except Exception:
                continue
        try:
            os.makedirs(os.path.dirname(self.pidfile), exist_ok=True)
            with open(self.pidfile, "w") as f:
                json.dump(rows, f)
        except OSError:
            pass

    def _reattach(self) -> None:
        try:
            with open(self.pidfile) as f:
                rows = json.load(f)
        except (OSError, ValueError):
            return
        if not isinstance(rows, dict):
            return
        for pid, row in rows.items():
            if not isinstance(row, dict):
                continue
            rec = self._find(pid)
            if not rec or rec.get("runtime") == "static":
                continue
            try:
                os_pid = int(row.get("os_pid") or 0)
            except (TypeError, ValueError):
                continue
            marker = self.path(pid, self._entry(rec))
            proc = AttachedProc(os_pid, marker, self.dir(pid))
            if proc.poll() is not None:
                continue
            self.procs[pid] = proc
            if row.get("port"):
                self.ports[pid] = int(row["port"])
            self.started[pid] = int(row.get("started") or time.time())
            self.plog(pid, f"adopted pid {os_pid} after supervisor restart")
        self._save_pids()

    # ------------------------------------------------------------ files

    def files(self, pid: str, rel: str = "") -> dict:
        target = self.path(pid, rel)
        if not os.path.isdir(target):
            raise ValueError("not a directory")
        rows = []
        for name in sorted(os.listdir(target)):
            full = os.path.join(target, name)
            st = os.stat(full)
            rows.append({
                "name": name,
                "path": _safe_rel(os.path.join(rel, name)),
                "dir": os.path.isdir(full),
                "size": 0 if os.path.isdir(full) else st.st_size,
                "modified": int(st.st_mtime),
            })
        return {"path": _safe_rel(rel), "entries": rows}

    def write_file(self, pid: str, rel: str, content_b64: str) -> dict:
        rel = _safe_rel(rel)
        if not rel:
            raise ValueError("path required")
        raw = base64.b64decode(content_b64 or "")
        if len(raw) > MAX_FILE:
            raise ValueError(f"file exceeds {MAX_FILE} bytes")
        target = self.path(pid, rel)
        os.makedirs(os.path.dirname(target) or self.dir(pid), exist_ok=True)
        b64 = base64.b64encode(raw).decode()
        with self.lock:
            if not self._find(pid):
                raise ValueError("unknown project")
            files = self._blob(pid)["files"]
            before = files.get(rel)
            delta = len(b64) - (len(before) if before else 0)
            if delta > 0 and self._stored_bytes() + delta > STORE_QUOTA:
                raise ValueError(f"project storage quota {STORE_QUOTA // 1024} KB reached")
            files[rel] = b64
        with open(target, "wb") as f:
            f.write(raw)
        self._persist(pid)
        self.plog(pid, f"uploaded {rel} ({len(raw)} B)")
        return {"path": rel, "size": len(raw)}

    def extract_zip(self, pid: str, rel: str, content_b64: str,
                    strip: bool = True) -> dict:
        """Unpack an archive into the project root.

        `strip` drops a single wrapping directory, so the usual
        `mybot/main.py` layout lands as `main.py` and the runtime finds it.
        Anything that would escape the project root is refused, not rewritten.
        """
        if not self._find(pid):
            raise ValueError("unknown project")
        rel = _safe_rel(rel or "upload.zip")
        raw = base64.b64decode(content_b64 or "")
        if not raw:
            raise ValueError("empty archive")
        if len(raw) > ZIP_MAX:
            raise ValueError(f"archive exceeds {ZIP_MAX // 1024 // 1024} MB")
        try:
            zf = zipfile.ZipFile(io.BytesIO(raw))
        except zipfile.BadZipFile:
            raise ValueError("not a zip archive")

        def clean(name: str) -> str:
            """Archive entry -> project-relative path, or "" when it is junk.

            Traversal is rejected outright rather than normalised: an archive
            that names ../anything is not a layout, it is an attack.
            """
            n = (name or "").replace("\\", "/")
            while n.startswith("./"):
                n = n[2:]
            n = n.lstrip("/")
            if not n or n.endswith("/"):
                return ""
            if ".." in n.split("/"):
                return ""
            if "__pycache__/" in n or n.startswith(".git/") or n.endswith(".DS_Store"):
                return ""
            return n

        names = [clean(i.filename) for i in zf.infolist()]
        names = [n for n in names if n]
        if len(names) > ZIP_ENTRIES:
            raise ValueError(f"archive holds more than {ZIP_ENTRIES} files")
        root = ""
        if strip and names:
            tops = {n.split("/")[0] for n in names}
            if len(tops) == 1 and all("/" in n for n in names):
                root = tops.pop() + "/"

        planned, total = {}, 0
        for info in zf.infolist():
            name = clean(info.filename)
            if not name:
                continue
            if root:
                if not name.startswith(root):
                    continue
                name = name[len(root):]
            name = _safe_rel(name)
            if not name:
                continue
            data = zf.read(info)
            total += len(data)
            if total > ZIP_TOTAL:
                raise ValueError(f"archive expands past {ZIP_TOTAL // 1024 // 1024} MB")
            planned[name] = data
        if not planned:
            raise ValueError("archive held no usable files")

        with self.lock:
            files = self._blob(pid)["files"]
            delta = 0
            for name, data in planned.items():
                b64 = base64.b64encode(data).decode()
                before = files.get(name)
                delta += len(b64) - (len(before) if before else 0)
            if delta > 0 and self._stored_bytes() + delta > STORE_QUOTA:
                raise ValueError(
                    f"project storage quota {STORE_QUOTA // 1024 // 1024} MB reached")
            for name, data in planned.items():
                files[name] = base64.b64encode(data).decode()

        for name, data in planned.items():
            target = self.path(pid, name)
            os.makedirs(os.path.dirname(target) or self.dir(pid), exist_ok=True)
            with open(target, "wb") as f:
                f.write(data)
        self._persist(pid)
        self.plog(pid, f"unpacked {rel} · {len(planned)} files · {total} B"
                  + (f" · stripped {root}" if root else ""))
        return {"path": rel, "files": len(planned), "bytes": total,
                "stripped": root or None, "entries": sorted(planned)[:200]}

    def install_deps(self, pid: str, requirements: str = "",
                     timeout: int = DEPS_TIMEOUT) -> dict:
        """pip install -r requirements.txt into the project's own .deps tree.

        The tree is deliberately outside the persisted blob: it is rebuilt from
        requirements.txt after every deploy, which keeps the state repo small
        and the install reproducible.
        """
        if not self._find(pid):
            raise ValueError("unknown project")
        if requirements.strip():
            self.write_file(pid, "requirements.txt",
                            base64.b64encode(requirements.encode()).decode())
        req = self.path(pid, "requirements.txt")
        if not os.path.isfile(req):
            raise ValueError("no requirements.txt in this project")
        deps = self.path(pid, DEPS_DIR)
        os.makedirs(deps, exist_ok=True)
        digest = hashlib.sha256(open(req, "rb").read()).hexdigest()
        stamp = os.path.join(deps, ".nexora-requirements.sha256")
        if os.path.isfile(stamp) and open(stamp).read().strip() == digest:
            self.plog(pid, "dependencies unchanged · skipping pip")
            return {"ok": True, "skipped": True, "tail": []}
        self.plog(pid, "installing dependencies")
        rec = self._find(pid) or {}
        python = self._interpreter(rec)
        cmd = [python, "-m", "pip", "install", "--no-cache-dir",
               "--disable-pip-version-check", "--target", deps, "-r", req]
        try:
            proc = subprocess.run(cmd, cwd=self.dir(pid), capture_output=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            self.plog(pid, f"pip timed out after {timeout}s", "ERROR")
            return {"ok": False, "code": None, "tail": ["timeout"]}
        out = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        tail = [ln for ln in out.strip().splitlines() if ln.strip()][-12:]
        ok = proc.returncode == 0
        if ok:
            with suppress(OSError):
                open(stamp, "w").write(digest)
        self.plog(pid, "dependencies ready" if ok else "dependency install failed",
                  "INFO" if ok else "ERROR")
        for line in tail[-5:]:
            self.plog(pid, "pip: " + line[:300], "OUT")
        return {"ok": ok, "code": proc.returncode, "tail": tail}

    def deps_info(self, pid: str) -> dict:
        """What the Dependencies card needs, without running pip."""
        rec = self._find(pid)
        if not rec:
            raise ValueError("unknown project")
        req = self.path(pid, "requirements.txt")
        deps = self.path(pid, DEPS_DIR)
        present = os.path.isfile(req)
        digest = ""
        if present:
            with open(req, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()
        stamp = os.path.join(deps, ".nexora-requirements.sha256")
        installed = ""
        stamp_at = 0
        with suppress(OSError):
            installed = open(stamp).read().strip()
            stamp_at = int(os.path.getmtime(stamp))
        packages = []
        if os.path.isdir(deps):
            with suppress(OSError):
                for name in sorted(os.listdir(deps)):
                    if name.endswith((".dist-info", ".egg-info")):
                        base = name.rsplit(".", 1)[0]          # idna-3.10
                        packages.append(base.split("-", 1)[0])  # idna
        wanted = []
        if present:
            with suppress(OSError):
                for line in open(req, encoding="utf-8", errors="replace"):
                    line = line.split("#", 1)[0].strip()
                    if not line or line.startswith("-"):
                        continue
                    name = re.split(r"[<>=!~\[ ;]", line, 1)[0].strip()
                    if name:
                        wanted.append(name.lower())
        have = {p.lower() for p in packages}
        added = [w for w in wanted if w not in have]
        ready = (not present) or (bool(installed) and installed == digest)
        if not present:
            detail = "No requirements.txt — nothing to install"
        elif ready:
            detail = "Dependencies installed from requirements.txt"
        elif installed:
            detail = "requirements.txt changed since the last install"
        else:
            detail = "requirements.txt present — install it before starting"
        return {"id": pid, "requirements": present, "digest": digest[:16],
                "installed": bool(installed and installed == digest),
                "stale": bool(present and installed != digest),
                "ready": ready, "supported": True, "detail": detail,
                "count": len(packages), "packages": packages[:200],
                "python": self._interpreter(rec),
                "stamp": {"at": stamp_at, "digest": installed[:16]},
                "dir": DEPS_DIR,
                "diff": {"added": added[:100], "removed": [], "changed": []},
                "last_build": rec.get("last_build") or {}}

    def read_file(self, pid: str, rel: str):
        target = self.path(pid, rel)
        if not os.path.isfile(target):
            return None, None
        with open(target, "rb") as f:
            return os.path.basename(target), f.read(MAX_FILE)

    def mkdir(self, pid: str, rel: str) -> dict:
        rel = _safe_rel(rel)
        if not rel:
            raise ValueError("path required")
        os.makedirs(self.path(pid, rel), exist_ok=True)
        with self.lock:
            if self._find(pid):
                dirs = self._blob(pid)["dirs"]
                if rel not in dirs:
                    dirs.append(rel)
        self._persist(pid)
        self.plog(pid, f"mkdir {rel}")
        return {"path": rel}

    def move(self, pid: str, src: str, dst: str) -> dict:
        src, dst = _safe_rel(src), _safe_rel(dst)
        if not src or not dst:
            raise ValueError("src and dst required")
        s, d = self.path(pid, src), self.path(pid, dst)
        if not os.path.exists(s):
            raise ValueError("source missing")
        os.makedirs(os.path.dirname(d) or self.dir(pid), exist_ok=True)
        shutil.move(s, d)
        with self.lock:
            if self._find(pid):
                blob = self._blob(pid)
                files, moved = blob["files"], {}
                for rel, b64 in list(files.items()):
                    if rel == src or rel.startswith(src + "/"):
                        moved[dst + rel[len(src):]] = b64
                        files.pop(rel, None)
                files.update(moved)
                blob["dirs"] = [dst + x[len(src):] if (x == src or x.startswith(src + "/")) else x
                                for x in blob["dirs"]]
        self._persist(pid)
        self.plog(pid, f"moved {src} → {dst}")
        return {"from": src, "to": dst}

    def remove_file(self, pid: str, rel: str) -> bool:
        rel = _safe_rel(rel)
        if not rel:
            return False
        target = self.path(pid, rel)
        if os.path.isdir(target):
            shutil.rmtree(target)
        elif os.path.exists(target):
            os.remove(target)
        else:
            return False
        with self.lock:
            if self._find(pid):
                blob = self._blob(pid)
                for key in [k for k in blob["files"] if k == rel or k.startswith(rel + "/")]:
                    blob["files"].pop(key, None)
                blob["dirs"] = [x for x in blob["dirs"]
                                if not (x == rel or x.startswith(rel + "/"))]
        self._persist(pid)
        self.plog(pid, f"deleted {rel}")
        return True

    # ------------------------------------------------------------ data

    def data_get(self, pid: str, coll: str):
        rec = self._find(pid)
        if not rec:
            return None
        return (rec.get("data") or {}).get(_safe_name(coll))

    def data_put(self, pid: str, coll: str, doc) -> dict:
        coll = _safe_name(coll)
        with self.lock:
            rec = self._find(pid)
            if not rec:
                raise ValueError("unknown project")
            rec.setdefault("data", {})[coll] = doc
        self._save()
        self.plog(pid, f"data write · {coll}")
        return {"collection": coll, "bytes": len(json.dumps(doc))}

    def data_delete(self, pid: str, coll: str) -> bool:
        coll = _safe_name(coll)
        with self.lock:
            rec = self._find(pid)
            if not rec:
                return False
            had = (rec.get("data") or {}).pop(coll, None) is not None
        if had:
            self._save()
            self.plog(pid, f"data dropped · {coll}")
        return had

    # ------------------------------------------------------------ keys

    SCOPES = ("read", "normal", "full")

    def mint_key(self, pid: str, label: str, scope: str) -> dict:
        if scope not in self.SCOPES:
            scope = "read"
        raw = "nx_" + secrets.token_urlsafe(24)
        rec = {"id": secrets.token_hex(4), "label": (label or "project")[:40],
               "scope": scope, "hash": key_hash(raw), "created": _now(),
               "last_used": None, "uses": 0}
        with self.lock:
            proj = self._find(pid)
            if not proj:
                raise ValueError("unknown project")
            proj.setdefault("keys", []).append(rec)
        self._save()
        self.plog(pid, f"key minted · {scope} · {rec['id']}")
        return {"id": rec["id"], "label": rec["label"], "scope": scope, "key": raw}

    def revoke_key(self, pid: str, kid: str) -> bool:
        with self.lock:
            proj = self._find(pid)
            if not proj:
                return False
            before = len(proj.get("keys", []))
            proj["keys"] = [k for k in proj.get("keys", []) if k["id"] != kid]
            gone = before - len(proj["keys"])
        if gone:
            self._save()
            self.plog(pid, f"key revoked · {kid}")
        return bool(gone)

    def check_key(self, raw: str):
        """Return (project_id, scope) for a valid key, else (None, None)."""
        if not raw or not raw.startswith("nx_"):
            return None, None
        h = key_hash(raw)
        with self.lock:
            for proj in self._projects():
                for k in proj.get("keys", []):
                    if hmac.compare_digest(k.get("hash", ""), h):
                        k["last_used"] = _now()
                        k["uses"] = int(k.get("uses", 0)) + 1
                        return proj["id"], k.get("scope", "read")
        return None, None

    def all_keys(self) -> list:
        out = []
        for proj in self._projects():
            for k in proj.get("keys", []):
                out.append({"project": proj["id"], "id": k["id"],
                            "label": k["label"], "scope": k.get("scope", "read"),
                            "created": k.get("created"), "last_used": k.get("last_used"),
                            "uses": k.get("uses", 0),
                            "masked": "nx_" + "•" * 20})
        out.sort(key=lambda x: x.get("created") or 0, reverse=True)
        return out

    # ------------------------------------------------------------ stats

    def proc_stats(self, pid: str) -> dict:
        proc = self.procs.get(pid)
        if not proc or proc.poll() is not None:
            return {}
        base = f"/proc/{proc.pid}"
        out = {"pid": proc.pid}
        try:
            with open(base + "/statm") as f:
                out["rss"] = int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except Exception:
            out["rss"] = 0
        try:
            with open(base + "/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            out["state"] = fields[0]
        except Exception:
            out["state"] = "?"
        out["uptime_s"] = int(time.time() - self.started.get(pid, time.time()))
        out["port"] = self.ports.get(pid)
        return out
