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
PORT_BASE = 8100
PORT_TOP = 8999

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
        self._readers = {}
        self._blobs = {}              # id -> {"files": {rel: b64}, "dirs": [...]}
        self._normalize()
        self._hydrate()
        self._materialize()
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
            rec = {
                "id": pid, "name": name, "runtime": runtime,
                "region": body.get("region", "render / oregon"),
                "note": body.get("note", ""),
                "autostart": bool(body.get("autostart", runtime != "static")),
                "created": _now(), "env": {}, "data": {},
                "keys": [], "health_path": body.get("health_path", "/health"),
                "public": bool(body.get("public", True)),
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
                starter["main.py"] = PY_MAIN
            elif runtime == "worker":
                starter["main.py"] = WORKER_MAIN
            blob = self._blob(pid)
            blob["files"] = {k: base64.b64encode(v.encode()).decode()
                             for k, v in starter.items()}
            blob["dirs"] = ["images", "logs", "data"]
            for rel, text in starter.items():
                open(self.path(pid, rel), "w").write(text)
            self._mutate(lambda projs: projs.append(rec))
            self._persist(pid)
            self.plog(pid, f"project created · {runtime} · {name}")
            if rec["autostart"] and os.environ.get("AGENT_AUTOSTART", "1").lower() not in ("0", "false", "no", "off"):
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
        for field in ("name", "note", "region", "health_path"):
            if field in body:
                rec[field] = body[field]
        if "autostart" in body:
            rec["autostart"] = bool(body["autostart"])
        if "public" in body:
            rec["public"] = bool(body["public"])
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

    def kill(self, pid: str) -> dict:
        """Stop the project and sweep anything left in its directory."""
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

    def start(self, pid: str) -> dict:
        wait = self.backoff_remaining(pid)
        if wait > 0:
            self.plog(pid, f"crash loop · backing off {wait}s", "WARN")
            return {"id": pid, "status": "BACKOFF", "retry_in": wait}
        rec = self._find(pid)
        if not rec:
            raise ValueError("unknown project")
        if rec.get("runtime", "static") == "static":
            return self.get(pid)
        proc = self.procs.get(pid)
        if proc and proc.poll() is None:
            return self.get(pid)
        port = self.port(pid)
        env = project_env(pid, rec, self.dir(pid), port)
        os.makedirs(self.dir(pid), exist_ok=True)
        # Render wipes the disk on every deploy, so a requirements.txt means
        # the dependency tree has to be rebuilt before the process starts
        req = self.path(pid, "requirements.txt")
        if os.path.isfile(req) and not os.path.isdir(self.path(pid, DEPS_DIR)):
            try:
                self.install_deps(pid)
            except Exception as e:
                self.plog(pid, f"dependency install failed: {e}", "WARN")
        deps = self.path(pid, DEPS_DIR)
        if os.path.isdir(deps):
            env["PYTHONPATH"] = deps
        main = self.path(pid, "main.py")
        if not os.path.exists(main):
            open(main, "w").write(PY_MAIN if rec.get("runtime") == "python" else WORKER_MAIN)
        logf = open(self.path(pid, "logs/runtime.log"), "ab", buffering=0)
        proc = subprocess.Popen(
            [sys.executable, "-u", main], cwd=self.dir(pid), env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, bufsize=0, close_fds=True,
            start_new_session=True)
        self.crashes.setdefault(pid, []).append(time.time())
        self.procs[pid] = proc
        self.started[pid] = time.time()
        self.plog(pid, f"started pid {proc.pid} on port {port}")
        threading.Thread(target=self._pump, args=(pid, proc, logf),
                         daemon=True).start()
        if rec.get("runtime") == "python":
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
        for _ in range(40):
            time.sleep(0.5)
            proc = self.procs.get(pid)
            if not proc or proc.poll() is not None:
                return
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    if r.status < 500:
                        self.plog(pid, f"healthy on :{port}")
                        return
            except Exception:
                continue
        self.plog(pid, "no /health response after 20s", "WARN")

    def stop(self, pid: str) -> dict:
        proc = self.procs.get(pid)
        if not proc:
            return self.get(pid) or {}
        # Kill the process group, not the wrapper: the app's children would
        # otherwise survive and keep polling against the same token.
        self.kill_group(pid)
        self.procs.pop(pid, None)
        self.plog(pid, "stopped by request")
        return self.get(pid)

    def restart(self, pid: str) -> dict:
        self.stop(pid)
        time.sleep(0.3)
        return self.start(pid)

    def health_check(self, pid: str, rec: dict) -> bool:
        """A live process can still be wedged; ask its health path."""
        if rec.get("runtime") != "python":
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
        except Exception:
            return False

    def supervise(self, interval: int = 20):
        while True:
            time.sleep(interval)
            try:
                for rec in self._projects():
                    pid = rec.get("id")
                    if not pid or rec.get("runtime") == "static":
                        continue
                    if not rec.get("autostart"):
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
                                self.kill(pid)
                        continue
                    self.health_misses.pop(pid, None)
                    if proc is None or proc.poll() is not None:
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
        cmd = [sys.executable, "-m", "pip", "install", "--no-cache-dir",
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
