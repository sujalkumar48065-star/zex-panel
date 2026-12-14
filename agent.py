#!/usr/bin/env python3
"""Run Way node agent: project supervisor plus the panel's remote API."""

import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import projects

TOKEN = os.environ.get("AGENT_TOKEN", "").strip()
PORT = int(os.environ.get("AGENT_PORT", "8080") or 8080)
BIND = os.environ.get("AGENT_BIND", "0.0.0.0") or "0.0.0.0"
ROOT = os.path.abspath(os.environ.get("AGENT_ROOT") or "/root/nexora-projects")
GH_REPO = os.environ.get("GH_REPO", "").strip().strip("/")
GH_PAT = os.environ.get("GH_PAT", "").strip()
LOCAL = os.environ.get("NODE_ROOT") or os.path.dirname(os.path.dirname(ROOT))
STATE_FILE = os.path.join(LOCAL, "data", "node-store.json")
BLOB_DIR = os.path.join(LOCAL, "data", "node-projects")
STORE = {"projects": []}
LOCK = threading.RLock()
MGR = None
STARTED = time.time()


def say(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def gh_url(path):
    return "https://api.github.com/repos/%s/contents/%s" % (
        GH_REPO, urllib.parse.quote(path, safe="/"))


def gh_get(path):
    if not (GH_REPO and GH_PAT):
        return "", None
    req = urllib.request.Request(gh_url(path))
    req.add_header("Authorization", "Bearer " + GH_PAT)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "runway-agent")
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            data = json.loads(r.read() or b"{}")
        return data.get("sha", ""), base64.b64decode(data.get("content") or "")
    except urllib.error.HTTPError as e:
        if e.code != 404:
            say("github read %s: %s" % (path, e.code))
        return "", None
    except Exception as e:
        say("github read %s: %s" % (path, e))
        return "", None


def gh_put(path, raw, message):
    if not (GH_REPO and GH_PAT):
        return False
    for attempt in range(3):
        sha, _ = gh_get(path)
        body = {"message": message,
                "content": base64.b64encode(raw).decode(),
                "branch": "main"}
        if sha:
            body["sha"] = sha
        req = urllib.request.Request(gh_url(path), data=json.dumps(body).encode(),
                                     method="PUT")
        req.add_header("Authorization", "Bearer " + GH_PAT)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("Content-Type", "application/json")
        req.add_header("User-Agent", "runway-agent")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return 200 <= r.status < 300
        except urllib.error.HTTPError as e:
            if e.code in (409, 422) and attempt < 2:
                time.sleep(0.6)
                continue
            say("github write %s: %s %s" % (
                path, e.code, e.read(200).decode("utf-8", "replace")))
            return False
        except Exception as e:
            if attempt < 2:
                time.sleep(0.6)
                continue
            say("github write %s: %s" % (path, e))
            return False
    return False


def gh_delete(path, message):
    if not (GH_REPO and GH_PAT):
        return False
    sha, _ = gh_get(path)
    if not sha:
        return True
    req = urllib.request.Request(gh_url(path),
                                 data=json.dumps({"message": message, "sha": sha,
                                                  "branch": "main"}).encode(),
                                 method="DELETE")
    req.add_header("Authorization", "Bearer " + GH_PAT)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "runway-agent")
    try:
        with urllib.request.urlopen(req, timeout=25):
            return True
    except Exception as e:
        say("github delete %s: %s" % (path, e))
        return False


def save_store():
    global STORE
    with LOCK:
        raw = json.dumps(STORE, separators=(",", ":")).encode()
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "wb") as f:
            f.write(raw)
    except Exception:
        pass
    gh_put("data/node-store.json", raw, "node: projects")


def load_store():
    global STORE
    _, raw = gh_get("data/node-store.json")
    if not raw:
        try:
            with open(STATE_FILE, "rb") as f:
                raw = f.read()
        except OSError:
            raw = b""
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict) and isinstance(data.get("projects"), list):
                STORE = data
                return
        except Exception:
            pass
    STORE = {"projects": []}


def blob_file(pid):
    return os.path.join(BLOB_DIR, pid + ".json")


def blob_load(pid):
    _, raw = gh_get("data/node-projects/%s.json" % pid)
    if not raw:
        try:
            with open(blob_file(pid), "rb") as f:
                raw = f.read()
        except OSError:
            return None
    try:
        return json.loads(raw)
    except Exception:
        return None


def blob_save(pid, obj):
    try:
        os.makedirs(BLOB_DIR, exist_ok=True)
        raw = json.dumps(obj, separators=(",", ":")).encode()
        with open(blob_file(pid), "wb") as f:
            f.write(raw)
        if obj.get("deleted"):
            gh_delete("data/node-projects/%s.json" % pid, "node: delete project %s" % pid)
        else:
            gh_put("data/node-projects/%s.json" % pid, raw, "node: files %s" % pid)
    except Exception as e:
        say("blob save %s: %s" % (pid, e))


def log(msg, level="INFO"):
    say("[%s] %s" % (level, msg))


def clean_rel(raw):
    text = (raw or "").replace("\\", "/").lstrip("/")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError("bad path")
    return "/".join(parts)


def split_project_path(raw):
    rel = clean_rel(raw)
    if not rel:
        return "", ""
    first, _, rest = rel.partition("/")
    return first, rest


def project(pid):
    return MGR.get(pid) if MGR else None


def shape(rec):
    if not rec:
        return rec
    out = dict(rec)
    status = str(out.get("status") or "")
    out["alive"] = status in ("RUNNING", "SERVING")
    out["os_pid"] = out.get("pid")
    return out


def host_stats():
    cores = os.cpu_count() or 1
    try:
        load = list(os.getloadavg())
    except Exception:
        load = [0.0, 0.0, 0.0]
    mem_total = mem_available = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total = int(line.split()[1]) * 1024
                elif line.startswith("MemAvailable:"):
                    mem_available = int(line.split()[1]) * 1024
                if mem_total and mem_available:
                    break
    except Exception:
        pass
    try:
        disk = shutil.disk_usage(ROOT)
        disk_total, disk_free = disk.total, disk.free
    except Exception:
        disk_total = disk_free = 0
    return {"cores": cores, "load": load, "mem_total": mem_total,
            "mem_available": mem_available, "disk_total": disk_total,
            "disk_free": disk_free, "persist_bytes": 0}


def proc_all():
    rows = {}
    for rec in (MGR.list() if MGR else []):
        rows[rec.get("id")] = shape(rec)
    return {"projects": rows}


def fs_entries(path):
    rel = clean_rel(path)
    pid, sub = split_project_path(rel)
    if pid and MGR and MGR.get(pid):
        data = MGR.files(pid, sub)
        entries = [{"name": e.get("name"),
                    "dir": bool(e.get("dir")),
                    "size": e.get("size") or 0,
                    "mtime": e.get("modified") or 0}
                   for e in data.get("entries") or []]
        return {"path": rel, "entries": entries}
    base = os.path.abspath(os.path.join(ROOT, rel))
    if base != ROOT and not base.startswith(ROOT + os.sep):
        raise ValueError("path escapes root")
    if not os.path.isdir(base):
        raise ValueError("not a directory")
    rows = []
    for name in sorted(os.listdir(base)):
        full = os.path.join(base, name)
        st = os.stat(full)
        rows.append({"name": name, "dir": os.path.isdir(full),
                     "size": 0 if os.path.isdir(full) else st.st_size,
                     "mtime": int(st.st_mtime)})
    return {"path": rel, "entries": rows}


def read_path(path):
    rel = clean_rel(path)
    pid, sub = split_project_path(rel)
    if pid and MGR and MGR.get(pid):
        name, raw = MGR.read_file(pid, sub)
        if raw is None:
            raise ValueError("not found")
        return name, raw
    base = os.path.abspath(os.path.join(ROOT, rel))
    if base != ROOT and not base.startswith(ROOT + os.sep):
        raise ValueError("path escapes root")
    if not os.path.isfile(base):
        raise ValueError("not found")
    with open(base, "rb") as f:
        return os.path.basename(base), f.read()


def write_path(path, raw):
    rel = clean_rel(path)
    if not rel:
        raise ValueError("path required")
    pid, sub = split_project_path(rel)
    if pid and MGR and MGR.get(pid):
        return MGR.write_file(pid, sub, base64.b64encode(raw).decode())
    base = os.path.abspath(os.path.join(ROOT, rel))
    if base != ROOT and not base.startswith(ROOT + os.sep):
        raise ValueError("path escapes root")
    os.makedirs(os.path.dirname(base), exist_ok=True)
    with open(base, "wb") as f:
        f.write(raw)
    return {"path": rel, "size": len(raw)}


def pythons():
    rows = []
    seen = set()
    cands = [sys.executable, shutil.which("python3") or "", shutil.which("python") or ""]
    for path in cands:
        if not path or path in seen or not os.path.exists(path):
            continue
        seen.add(path)
        try:
            out = subprocess.run([path, "-c",
                                  "import sys; print(sys.version.split()[0])"],
                                 capture_output=True, text=True, timeout=8)
            version = (out.stdout or "").strip() or "?"
        except Exception:
            version = "?"
        rows.append({"path": path, "version": version,
                     "current": os.path.realpath(path) == os.path.realpath(sys.executable)})
    return {"pythons": rows}


def health(pid, fresh=True):
    rec = project(pid)
    if not rec:
        return 404, {"error": "unknown project"}
    runtime = rec.get("runtime")
    status = rec.get("status")
    checks = []
    if runtime == "static":
        ok = status == "SERVING"
        state = "serving" if ok else "empty"
    else:
        alive = status == "RUNNING"
        ok = alive
        state = "running" if alive else "stopped"
        if alive and fresh and rec.get("health_path"):
            good = MGR.health_check(pid, rec)
            checks.append({"name": "health", "ok": bool(good)})
            ok = bool(good)
            state = "running" if good else "unhealthy"
    return 200, {"id": pid, "ok": ok, "state": state, "status": status,
                 "checks": checks}


_LOG_TS = re.compile(r"^\[(\d{2}-[A-Za-z]{3}-\d{2} \d{2}:\d{2}:\d{2})")


def _line_time(line):
    """Read the clock the app already wrote into its own log line."""
    m = _LOG_TS.match(str(line or "").lstrip())
    if not m:
        return 0
    try:
        return int(time.mktime(time.strptime(m.group(1), "%d-%b-%y %H:%M:%S")))
    except (ValueError, OverflowError):
        return 0


def runtime_tail(pid, n):
    try:
        path = MGR.path(pid, "logs/runtime.log")
        with open(path, "r", errors="replace") as f:
            lines = f.readlines()[-n:]
    except Exception:
        lines = []
    return {"lines": [{"t": _line_time(line), "level": "OUT",
                       "msg": line.rstrip()[:2000]} for line in lines if line.strip()]}


class Handler(BaseHTTPRequestHandler):
    server_version = "RunWayAgent/1"

    def log_message(self, *args):
        pass

    def _json(self, code, obj):
        raw = json.dumps(obj, default=str).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send(self, code, raw, ctype, cache="no-store"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", cache)
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}") if n else {}
        except Exception:
            return {}

    def _auth(self):
        if not TOKEN:
            return True
        got = (self.headers.get("X-Node-Token") or
               self.headers.get("X-Panel-Token") or "")
        return got == TOKEN

    def _parts(self):
        u = urllib.parse.urlsplit(self.path)
        return u.path.rstrip("/") or "/", urllib.parse.parse_qs(u.query)

    def _ok(self):
        if self.path.split("?", 1)[0] == "/health":
            return True
        if not self._auth():
            self._json(401, {"error": "bad token"})
            return False
        return True

    MIME = {
        ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
        ".css": "text/css; charset=utf-8",
        ".js": "application/javascript; charset=utf-8",
        ".mjs": "application/javascript; charset=utf-8",
        ".json": "application/json", ".map": "application/json",
        ".txt": "text/plain; charset=utf-8", ".md": "text/plain; charset=utf-8",
        ".xml": "application/xml", ".pdf": "application/pdf",
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif", ".svg": "image/svg+xml", ".webp": "image/webp",
        ".ico": "image/x-icon", ".woff": "font/woff", ".woff2": "font/woff2",
        ".ttf": "font/ttf", ".otf": "font/otf", ".wasm": "application/wasm",
        ".mp3": "audio/mpeg", ".mp4": "video/mp4", ".webm": "video/webm",
    }

    def _public(self, path: str, method: str = "GET", body=None,
                ctype: str = ""):
        """Serve /p/<id>/ — a static tree, or a live app proxied to its port."""
        rest = path[len("/p/"):]
        pid, _, tail = rest.partition("/")
        rec = MGR.get(pid) if MGR else None
        if not rec:
            return self._json(404, {"error": "unknown project"})
        if rec.get("runtime") == "python":
            if str(rec.get("status") or "") not in ("RUNNING", "SERVING"):
                return self._json(503, {"error": "project is not running",
                                        "status": rec.get("status")})
            port = MGR.port(pid)
            query = urllib.parse.urlsplit(self.path).query
            target = "http://127.0.0.1:%d/%s%s" % (
                port, tail, ("?" + query) if query else "")
            req = urllib.request.Request(
                target, data=body if method not in ("GET", "HEAD") else None,
                method=method)
            if body is not None and ctype:
                req.add_header("Content-Type", ctype)
            for hdr in ("Accept", "Accept-Language", "User-Agent", "Range"):
                if self.headers.get(hdr):
                    req.add_header(hdr, self.headers[hdr])
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    raw = r.read(32 * 1024 * 1024)
                    return self._send(r.status, raw,
                                      r.headers.get("Content-Type",
                                                    "application/octet-stream"))
            except urllib.error.HTTPError as e:
                raw = e.read(1024 * 1024)
                return self._send(e.code, raw,
                                  e.headers.get("Content-Type",
                                                "application/octet-stream"))
            except Exception as e:
                return self._json(502, {"error": "app did not answer",
                                        "detail": str(e)[:240]})
        if method not in ("GET", "HEAD"):
            return self._json(405, {"error": "static files are read-only"})
        rel = tail or "index.html"
        try:
            target = MGR.path(pid, rel)
        except ValueError:
            return self._json(400, {"error": "bad path"})
        if os.path.isdir(target):
            rel = (rel.rstrip("/") + "/index.html").lstrip("/")
            target = MGR.path(pid, rel)
        if not os.path.isfile(target) and "." not in os.path.basename(rel or ""):
            # Single page apps route on the client; send them index.html.
            fallback = MGR.path(pid, "index.html")
            if os.path.isfile(fallback):
                target = fallback
                rel = "index.html"
        if not os.path.isfile(target):
            return self._json(404, {"error": "not found", "path": rel})
        ext = os.path.splitext(target)[1].lower()
        try:
            with open(target, "rb") as f:
                raw = f.read(32 * 1024 * 1024)
        except OSError as e:
            return self._json(500, {"error": str(e)})
        cache = "public, max-age=60" if ext not in (".html", ".json") else "no-store"
        return self._send(200, raw, self.MIME.get(ext,
                                                  "application/octet-stream"), cache)

    def do_GET(self):
        # Public project traffic comes from the panel with the node token; it
        # is the one route a browser reaches through the panel's own URL.
        if self.path.split("?", 1)[0].startswith("/p/"):
            if not self._auth():
                return self._json(401, {"error": "bad token"})
            try:
                return self._public(self.path.split("?", 1)[0])
            except Exception as e:
                return self._json(500, {"error": str(e)})
        if not self._ok():
            return
        path, q = self._parts()
        try:
            if path in ("/health", "/status"):
                procs = proc_all()["projects"]
                data = {"ok": True, "host": socket.gethostname(), "pid": os.getpid(),
                        "uptime": int(time.time() - STARTED),
                        "uptime_s": int(time.time() - STARTED), "root": ROOT,
                        "projects": procs, "project_count": len(procs),
                        "python": sys.version.split()[0], "oversize": []}
                data.update(host_stats())
                return self._json(200, data)
            if path == "/pythons":
                return self._json(200, pythons())
            if path == "/proc":
                return self._json(200, proc_all())
            if path == "/proc/health":
                code, data = health((q.get("id") or [""])[0],
                                    (q.get("fresh") or ["1"])[0] != "0")
                return self._json(code, data)
            if path == "/proc/logs":
                pid = (q.get("id") or [""])[0]
                return self._json(200, {"logs": MGR.logs(pid, 400)})
            if path == "/proc/logtail":
                pid = (q.get("id") or [""])[0]
                return self._json(200, runtime_tail(pid, int((q.get("n") or ["400"])[0] or 400)))
            if path == "/stats":
                pid = (q.get("id") or [""])[0]
                rec = project(pid) or {}
                data = MGR.proc_stats(pid) or {}
                data.update({"id": pid, "alive": rec.get("status") == "RUNNING",
                             "status": rec.get("status")})
                return self._json(200, data)
            if path == "/deps":
                pid = (q.get("id") or [""])[0]
                if not pid:
                    return self._json(400, {"error": "id required"})
                return self._json(200, MGR.deps_info(pid))
            if path == "/fs":
                return self._json(200, fs_entries((q.get("path") or [""])[0]))
            if path == "/fs/read":
                name, raw = read_path((q.get("path") or [""])[0])
                return self._json(200, {"name": name, "size": len(raw),
                                        "b64": base64.b64encode(raw).decode()})
            if path == "/scan":
                pid = (q.get("id") or [""])[0]
                return self._json(200, MGR.scan(pid, (q.get("seal") or ["0"])[0] == "1"))
            if path == "/data":
                pid = (q.get("id") or [""])[0]
                return self._json(200, {"id": pid, "coll": (q.get("coll") or [""])[0],
                                        "data": MGR.data_get(pid, (q.get("coll") or [""])[0])})
            if path == "/keys":
                return self._json(200, {"keys": MGR.all_keys()})
            if path.startswith("/keys/"):
                return self._json(404, {"error": "not found"})
            if path == "/files":
                return self._json(200, fs_entries((q.get("path") or [""])[0]))
            return self._json(404, {"error": "not found"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": str(e)})

    def do_POST(self):
        raw_path = self.path.split("?", 1)[0]
        if raw_path.startswith("/p/"):
            if not self._auth():
                return self._json(401, {"error": "bad token"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else None
                return self._public(raw_path, "POST", raw,
                                    self.headers.get("Content-Type", ""))
            except Exception as e:
                return self._json(500, {"error": str(e)})
        if not self._ok():
            return
        path, q = self._parts()
        body = self._body()
        try:
            if path == "/exec":
                cmd = str(body.get("cmd") or "")
                cwd = str(body.get("cwd") or "") or ROOT
                timeout = max(1, min(900, int(body.get("timeout") or 120)))
                t0 = time.time()
                try:
                    p = subprocess.run(cmd, shell=True, cwd=cwd, text=True,
                                       capture_output=True, timeout=timeout)
                    out = (p.stdout or "") + (p.stderr or "")
                    return self._json(200, {"code": p.returncode,
                                            "ms": int((time.time() - t0) * 1000),
                                            "out": out[-200000:]})
                except subprocess.TimeoutExpired as e:
                    out = ((e.stdout or "") + (e.stderr or "")) if isinstance(e.stdout, str) else ""
                    return self._json(200, {"code": 124,
                                            "ms": int((time.time() - t0) * 1000),
                                            "out": out[-200000:]})
            if path == "/proc":
                action = str(body.get("action") or "")
                pid = str(body.get("id") or "")
                if action == "create":
                    return self._json(200, {"project": shape(MGR.create(body))})
                if action == "update":
                    return self._json(200, {"project": shape(MGR.update(pid, body))})
                if action == "delete":
                    return self._json(200, {"ok": MGR.delete(pid)})
                if action == "start":
                    return self._json(200, {"project": shape(MGR.start(pid))})
                if action == "stop":
                    return self._json(200, {"project": shape(MGR.stop(pid))})
                if action == "restart":
                    return self._json(200, {"project": shape(MGR.restart(pid))})
                if action == "instances":
                    rows = MGR.project_pids(pid)
                    return self._json(200, {"id": pid, "count": len(rows),
                                            "instances": rows})
                if action == "sweep":
                    rows = MGR.kill_duplicates(pid)
                    return self._json(200, {"id": pid, "killed": rows})
                if action == "kill":
                    return self._json(200, MGR.kill(pid))
                if action == "reset-budget":
                    MGR.crashes.pop(pid, None)
                    return self._json(200, {"project": shape(MGR.get(pid))})
                if action == "env":
                    out = MGR.update(pid, {"env": body.get("set") or {},
                                           "unset": body.get("unset") or []})
                    return self._json(200, {"project": shape(out)})
                if action == "deps":
                    return self._json(200, MGR.install_deps(
                        pid, str(body.get("requirements") or "")))
                if action == "sync":
                    save_store()
                    for rec in MGR.list():
                        MGR._persist(rec.get("id"))
                    return self._json(200, {"ok": True})
                return self._json(400, {"error": "no action %s" % action})
            if path == "/fs/write":
                raw = base64.b64decode(body.get("b64") or "")
                return self._json(200, write_path(str(body.get("path") or ""), raw))
            if path == "/fs/mkdir":
                rel = clean_rel(str(body.get("path") or ""))
                pid, sub = split_project_path(rel)
                if pid and MGR.get(pid):
                    return self._json(200, MGR.mkdir(pid, sub))
                os.makedirs(os.path.join(ROOT, rel), exist_ok=True)
                return self._json(200, {"path": rel})
            if path == "/fs/move":
                src = clean_rel(str(body.get("src") or ""))
                dst = clean_rel(str(body.get("dst") or ""))
                sp, ss = split_project_path(src)
                dp, ds = split_project_path(dst)
                if sp and sp == dp and MGR.get(sp):
                    return self._json(200, MGR.move(sp, ss, ds))
                os.makedirs(os.path.dirname(os.path.join(ROOT, dst)) or ROOT, exist_ok=True)
                shutil.move(os.path.join(ROOT, src), os.path.join(ROOT, dst))
                return self._json(200, {"from": src, "to": dst})
            if path == "/fs/zip":
                pid = str(body.get("into") or "")
                return self._json(200, MGR.extract_zip(
                    pid, "", str(body.get("b64") or "")))
            if path == "/data":
                pid = str(body.get("id") or "")
                coll = str(body.get("coll") or "")
                return self._json(200, {"doc": MGR.data_put(pid, coll, body.get("doc"))})
            if path == "/keys":
                return self._json(200, {"key": MGR.mint_key(
                    str(body.get("id") or ""), str(body.get("label") or ""),
                    str(body.get("scope") or "read"))})
            if path == "/keys/check":
                raw = str(body.get("raw") or "")
                pid, scope = MGR.check_key(raw)
                return self._json(200 if pid else 401,
                                  {"project": pid, "scope": scope})
            if path == "/files":
                raw = base64.b64decode(body.get("b64") or "")
                return self._json(200, write_path(str(body.get("path") or ""), raw))
            return self._json(404, {"error": "not found"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": str(e)})

    def do_DELETE(self):
        if not self._ok():
            return
        path, q = self._parts()
        try:
            if path == "/fs":
                rel = clean_rel((q.get("path") or [""])[0])
                pid, sub = split_project_path(rel)
                if pid and MGR.get(pid):
                    return self._json(200, {"ok": MGR.remove_file(pid, sub)})
                base = os.path.abspath(os.path.join(ROOT, rel))
                if base != ROOT and not base.startswith(ROOT + os.sep):
                    raise ValueError("path escapes root")
                if os.path.isdir(base):
                    shutil.rmtree(base)
                elif os.path.exists(base):
                    os.remove(base)
                return self._json(200, {"ok": True})
            if path == "/data":
                pid = (q.get("id") or [""])[0]
                coll = (q.get("coll") or [""])[0]
                doc = (q.get("doc") or [""])[0]
                return self._json(200, {"ok": MGR.data_delete(pid, coll, doc)})
            if path.startswith("/keys/"):
                kid = urllib.parse.unquote(path[len("/keys/"):])
                for rec in MGR.list():
                    if any(k.get("id") == kid for k in rec.get("keys") or []):
                        return self._json(200, {"ok": MGR.revoke_key(rec.get("id"), kid)})
                return self._json(404, {"error": "unknown key"})
            return self._json(404, {"error": "not found"})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:
            return self._json(500, {"error": str(e)})


def main():
    global MGR
    os.makedirs(ROOT, exist_ok=True)
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    load_store()
    MGR = projects.Manager(store=lambda: STORE, save=save_store, log=log,
                           tmpdir=os.path.dirname(ROOT), self_url="",
                           blob_load=blob_load, blob_save=blob_save)
    threading.Thread(target=MGR.supervise, daemon=True).start()
    say("agent root %s · projects %d · github %s" % (
        ROOT, len(STORE.get("projects") or []), GH_REPO or "off"))
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    say("listening on %s:%s" % (BIND, PORT))
    srv.serve_forever()


if __name__ == "__main__":
    main()
