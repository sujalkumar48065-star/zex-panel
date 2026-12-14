#!/usr/bin/env python3
"""𝐑ᴜɴ 𝐖ᴀʏ control plane — real backend.

Everything the dashboard shows comes from here: projects registry, deployments,
files, master keys, settings, logs, node status. State persists to a private
GitHub repo so it survives Render's ephemeral disk.

Env:
  ADMIN_PASSWORD   panel password (required)
  KAGGLE_KEY       Kaggle API key, KGAT_*
  RENDER_KEY       Render API key
  GH_PAT           GitHub token, contents:write on GH_REPO
  GH_REPO          owner/name of the private state repo
  NTFY_TOPIC       relay topic
  KAGGLE_REF       owner/slug of the node kernel
  PANEL_TOKEN      shared secret the node uses to call /ingest
  PORT             listen port, default 10000
"""

import base64
import copy
import hashlib
import hmac
import io
import json
import os
import secrets
import shlex
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque
from contextlib import suppress

import monitor
import nodeview
import projects as projectmod
import sessions
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# AI + proxy routes live in their own module. A missing dependency or a bad
# import there degrades those routes only: the panel never stops serving.
try:
    import airoutes
except Exception as _ai_exc:  # pragma: no cover - reported once at boot
    airoutes = None
    _AI_IMPORT_ERROR = f"{type(_ai_exc).__name__}: {_ai_exc}"
else:
    _AI_IMPORT_ERROR = ""

HERE = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(HERE, "index.html")
LIVE = os.path.join(HERE, "live.js")
TMPDIR = tempfile.gettempdir()
LOCAL_STORE = os.path.join(TMPDIR, "nexora-store.json")

PORT = int(os.environ.get("PORT", "10000"))
PANEL_VERSION = "15.16.30"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
# A generated password is unreachable: it is minted in the server process and
# never shown anywhere, so the panel would look up while refusing every login.
# If the variable is missing, generate one, say so at boot, and keep the hash of
# the live value on disk so the operator can recover it without a restart.
ADMIN_PASSWORD_EPHEMERAL = False
if not ADMIN_PASSWORD:
    ADMIN_PASSWORD = secrets.token_urlsafe(12)
    ADMIN_PASSWORD_EPHEMERAL = True
KAGGLE_KEY = os.environ.get("KAGGLE_KEY", "").strip()
KAGGLE_USER = os.environ.get("KAGGLE_USER", "").strip()
NODE_TOKEN = os.environ.get("NODE_TOKEN", "").strip()
NODE_REMOTE = os.environ.get("NODE_REMOTE", "").lower() in ("1", "true", "yes", "on")
# A standby panel is a second origin, not a second brain. It serves the same
# UI from the same repo, and every write it would make to shared state is
# dropped, because two panels writing data/state.json race each other into
# losing one of the two. The edge only sends traffic here when the primary is
# down, so in the only window where this matters there is no primary to race.
STANDBY = os.environ.get("NEXORA_STANDBY", "").lower() in ("1", "true", "yes", "on")
RENDER_KEY = os.environ.get("RENDER_KEY", "").strip()
GH_PAT = os.environ.get("GH_PAT", "").strip()
GH_REPO = os.environ.get("GH_REPO", "YOURNAME/nexora-state").strip()
# The repo that carries node_runner.py. GH_REPO is the state repo — a node
# bootstrapped from it would clone data and find no runner.
BOOTSTRAP_REPO = os.environ.get("BOOTSTRAP_REPO",
                                "YOURNAME/nexora-deploy").strip()
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "YOUR_NTFY_TOPIC")
KAGGLE_REF = os.environ.get("KAGGLE_REF", "YOURNAME/nexora-node")
# The AI lane's model. `gemini-3.1-flash-lite` answers in under two seconds on
# the free tier; the older names 404 for new keys, so the fallbacks are the
# ones that still exist rather than the ones that used to.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
GEMINI_FALLBACKS = ("gemini-3.5-flash", "gemini-flash-lite-latest")
AI_WORKFLOW = "ai-lane.yml"
PANEL_TOKEN = os.environ.get("PANEL_TOKEN", "")
SELF_URL = os.environ.get("SELF_URL") or os.environ.get("RENDER_EXTERNAL_URL", "")

RENDER_SERVICES = {
    "nexora-cloud": os.environ.get("RENDER_SERVICE_ID") or "YOUR_SERVICE_ID",
}

START = time.time()
LOG_CAP = 2000
LOGS = deque(maxlen=LOG_CAP)
LOGS_LOCK = threading.Lock()
# token -> {"at": epoch, "ip": remote}. A cookie outlives the tab that made it,
# so the age is checked here as well as in Max-Age.
SESSIONS = {}
SESSIONS_LOCK = threading.Lock()
# A panel that asks for the password every morning is a panel people stop
# using. The cookie lives for a month and a device token can mint a fresh one
# after that, until it is revoked.
SESSION_TTL = int(os.environ.get("NEXORA_SESSION_TTL", str(30 * 24 * 3600)))
DEVICE_TTL = int(os.environ.get("NEXORA_DEVICE_TTL", str(180 * 24 * 3600)))
STORE_LOCK = threading.Lock()
NODE = {}
PROJECTS = None
STORE = {"projects": [], "keys": [], "settings": {}, "ui": {},
         "project_cache": {}}
# The sha of data/store.json this process last read or wrote. A second origin
# serves the same store, so a change made on one has to become visible on the
# other without a restart — otherwise the hot standby answers with the page as
# it was when the standby booted, which is the one moment it matters.
_STORE_SHA = ""
_STORE_AT = 0.0

# ---------------------------------------------------------------- leadership
# Two origins serve one panel, and only one of them may write. The old rule
# was an env flag read once at boot, which meant a standby that got promoted
# kept answering reads and silently dropped every write: an edit made while
# the primary was down was gone on the next restart, and the watchdog never
# pushed Kaggle because it had never been started.
#
# A lease in the state repo fixes both halves. Whoever holds it writes; when
# the holder stops renewing for two minutes, the other one takes it and starts
# writing, watching, probing and pushing. No human, no deploy, no flapping:
# a returning primary finds a live lease and stays a follower.
LEASE_PATH = "data/leader.json"
LEASE_TTL = 120          # four missed renewals before anyone else may claim
LEASE_RENEW = 30
LEADER_ID = (os.environ.get("NEXORA_INSTANCE", "").strip()
             or ("standby" if STANDBY else "primary"))
_LEASE = {"owner": "", "at": 0.0, "panel": ""}
_LEASE_AT = 0.0


def is_leader() -> bool:
    """May this process write shared state?

    Cheap and local on purpose — it is asked on every save, and a network
    round trip in that path would make a store write depend on GitHub being
    reachable at that instant. The lease is refreshed by leader_loop.
    """
    if not GH_PAT:
        return not STANDBY
    return _LEASE.get("owner") == LEADER_ID


def lease_refresh() -> str:
    """Renew the lease, or take it if it has gone stale. Returns the owner."""
    global _LEASE, _LEASE_AT
    if not GH_PAT:
        # No repo means no shared lease. Fall back to the boot flag and say
        # nothing: this is a single-origin panel, not a broken election.
        _LEASE = {"owner": LEADER_ID if not STANDBY else "",
                  "at": time.time(), "panel": PANEL_VERSION}
        _LEASE_AT = time.time()
        return _LEASE.get("owner") or ""
    sha, text = gh_file(LEASE_PATH)
    data = {}
    if text:
        try:
            data = json.loads(text)
        except Exception:
            data = {}
    owner = str(data.get("owner") or "")
    at = float(data.get("at") or 0)
    now = time.time()
    stale = (now - at) > LEASE_TTL
    if owner == LEADER_ID:
        mine, payload = True, {"owner": LEADER_ID, "at": now,
                               "panel": PANEL_VERSION}
    elif not owner or stale:
        mine, payload = True, {"owner": LEADER_ID, "at": now,
                               "panel": PANEL_VERSION}
        log("lease: %s → %s (%s)" % (
            owner or "none", LEADER_ID,
            "unclaimed" if not owner else "stale %ds" % int(now - at)),
            "WARN" if owner else "INFO")
    else:
        mine, payload = False, None
    if mine:
        body = {"message": "leader: %s" % LEADER_ID,
                "content": base64.b64encode(
                    json.dumps(payload).encode()).decode(),
                "branch": "main"}
        if sha:
            body["sha"] = sha
        code, _ = http_json(
            "https://api.github.com/repos/%s/contents/%s" % (GH_REPO, LEASE_PATH),
            "PUT", body, {"Authorization": "Bearer " + GH_PAT}, timeout=40)
        if code in (200, 201):
            _LEASE = payload
            _LEASE_AT = now
        return _LEASE.get("owner") or ""
    _LEASE = {"owner": owner, "at": at, "panel": str(data.get("panel") or "")}
    _LEASE_AT = now
    return owner


def leader_loop() -> None:
    """Keep the lease current and say so when leadership moves."""
    global _LEASE
    time.sleep(8)
    while True:
        try:
            before = _LEASE.get("owner") or ""
            after = lease_refresh()
            if after != before:
                log("leader now: %s (this origin %s)" % (
                    after or "none",
                    "LEADS" if after == LEADER_ID else "follows"), "WARN")
        except Exception as e:
            log("lease: %s" % e, "WARN")
        time.sleep(LEASE_RENEW)
# Served-request counters. Cheap to bump, and the dashboard reads them as a
# liveness signal that does not depend on the node.
REQS = {"total": 0, "get": 0, "post": 0, "errors": 0, "client_errors": 0, "last": 0}
REQS_LOCK = threading.Lock()
_KAG = {"at": 0, "code": 0, "data": None}
_DEPLOYS = {"at": 0, "rows": []}
_RSTAT = {"at": 0, "status": "unknown"}
LAST_CLEAN = {"at": 0, "files": 0, "bytes": 0, "log_lines": 0,
              "uploads": 0, "node": 0, "tmp_bytes": 0}

DEFAULT_SETTINGS = {
    "ntfy_topic": NTFY_TOPIC,
    "kaggle_ref": KAGGLE_REF,
    "kaggle_ref_b": "",
    "cleanup_seconds": 300,
    "sync_seconds": 300,
    "require_key": True,
    "site_html": "",
    "cf_url": "",
    "cf_published": 0,
    "webhooks": [],
    "totp_secret": "",
    "maintenance": False,
    "announcement": "",
    "hook_tokens": {},
    "kaggle_cool_until": 0,
    "node_sync": True,
    "node_tunnel": True,
    "node_watchdog": True,
    # role and capacity are part of the row, not a caption: the order Olivia
    # reads is the order a machine should be trusted with work. Kaggle has the
    # RAM and the disk, so it leads; GitHub is a 2000-minute clock and ends the
    # list, where a clock belongs.
    "lanes": [
        {"id": "kaggle", "name": "Kaggle", "kind": "kaggle", "enabled": True,
         "role": "primary", "vcpu": 4, "ram_gb": 32, "disk_gb": 20,
         "limit": "12 h session · renews itself",
         "note": "4 vCPU / 32 GB RAM / 20 GB working disk · the workhorse"},
        {"id": "lightning", "name": "Lightning", "kind": "studio", "enabled": False,
         "role": "backup", "vcpu": 4, "ram_gb": 16, "disk_gb": 100,
         "limit": "4 h x 6 studios · funnel primary",
         "note": "4 vCPU / 16 GB RAM / 100 GB disk · standby"},
        {"id": "render", "name": "Render", "kind": "panel", "enabled": True,
         "role": "panel", "vcpu": 0.1, "ram_gb": 0.5, "disk_gb": 1,
         "limit": "free tier · sleeps when idle",
         "note": "0.1 vCPU / 512 MB · panel, URL, logs, store"},
        {"id": "cloudflare", "name": "Cloudflare", "kind": "edge", "enabled": True,
         "role": "edge", "vcpu": 0, "ram_gb": 0, "disk_gb": 0,
         "limit": "worker · 100k requests/day",
         "note": "edge worker · wakes the panel · no cold start for the client"},
        {"id": "colab", "name": "Google Colab", "kind": "studio", "enabled": False,
         "role": "bonus", "vcpu": 2, "ram_gb": 12, "disk_gb": 100,
         "limit": "on demand · no schedule",
         "note": "2 vCPU / 12 GB · bonus capacity when a tab is open"},
        {"id": "github", "name": "GitHub", "kind": "fallback", "enabled": False,
         "role": "fallback", "vcpu": 2, "ram_gb": 7, "disk_gb": 14,
         "limit": "2000 min/month · on demand only",
         "note": "fallback compute, not hosting · 2000 minutes a month"},
        {"id": "phone", "name": "Phone", "kind": "client", "enabled": False,
         "role": "client", "vcpu": 0, "ram_gb": 0, "disk_gb": 0,
         "limit": "client only · never hosts",
         "note": "this device is a client, not a server"},
    ],
}

ENDPOINTS = [
    ("POST", "/auth/login", "Verify admin credentials, create session"),
    ("POST", "/auth/logout", "End the admin session"),
    ("GET", "/state", "Snapshot: projects, stats, logs, endpoints"),
    ("GET", "/about", "Panel, host, limits and node facts"),
    ("GET", "/projects", "List projects"),
    ("POST", "/projects", "Register a project"),
    ("DELETE", "/projects/{id}", "Remove a project"),
    ("GET", "/deployments", "Render deployment history"),
    ("GET", "/files", "Private repo file tree"),
    ("GET", "/keys", "List master keys (masked)"),
    ("POST", "/keys", "Mint a master key, shown once"),
    ("DELETE", "/keys/{id}", "Revoke a master key"),
    ("GET", "/settings", "Read runtime settings"),
    ("POST", "/settings", "Update runtime settings"),
    ("GET", "/logs/stream", "Live log tail (SSE)"),
    ("GET", "/metrics", "CPU, RAM, disk, net, load, history"),
    ("GET", "/errors", "WARN and ERROR entries only"),
    ("GET", "/processes", "Top processes by RSS"),
    ("GET", "/storage", "Disk, tmp, app and store footprint"),
    ("GET", "/backends", "Backend services and their runtime"),
    ("POST", "/notify", "Send an ntfy notification"),
    ("POST", "/node/prune", "Forget node sessions other than the primary"),
    ("GET", "/projects/{id}", "One project with runtime status"),
    ("POST", "/projects/{id}/action", "start | stop | restart | kill | env"),
    ("GET", "/projects/{id}/logs", "Per-project log ring"),
    ("GET", "/projects/{id}/files", "Directory listing"),
    ("POST", "/projects/{id}/files", "Upload a file (base64)"),
    ("POST", "/projects/{id}/files/mkdir", "Create a folder"),
    ("POST", "/projects/{id}/files/move", "Move or rename"),
    ("POST", "/projects/{id}/files/zip", "Unpack a zip archive into the project"),
    ("POST", "/projects/{id}/deps", "pip install the project requirements"),
    ("DELETE", "/projects/{id}/files", "Delete a file or folder"),
    ("GET", "/projects/{id}/scan", "Integrity diff + suspicious-file scan"),
    ("POST", "/projects/{id}/seal", "Baseline the integrity manifest"),
    ("GET", "/projects/{id}/data/{collection}", "Read project data"),
    ("POST", "/projects/{id}/data/{collection}", "Write project data"),
    ("POST", "/projects/{id}/keys", "Mint a project API key"),
    ("DELETE", "/projects/{id}/keys/{kid}", "Revoke a project key"),
    ("GET", "/kaggle/status", "Node kernel session status"),
    ("POST", "/kaggle/push", "Push and run the node notebook"),
    ("POST", "/ingest", "Node check-in with tunnel URL"),
    ("POST", "/ping", "Latency probe"),
    ("GET", "/clean", "Run cleanup, report reclaimed bytes"),
    ("GET", "/health", "Liveness, no auth"),
]


# ---------------------------------------------------------------- logging

STDOUT_LOG = os.environ.get("NEXORA_LOG_STDOUT", "1") != "0"


def log(msg: str, level: str = "INFO") -> None:
    with LOGS_LOCK:
        LOGS.append({"t": int(time.time()), "level": level, "msg": msg})
    if STDOUT_LOG:
        # Render and a bare shell both read stdout; the ring is for the UI.
        try:
            print(f"{level:<5} {msg}", flush=True)
        except Exception:
            pass


# A dead node makes every list path fail on every poll. That is one fact,
# not a line every second; log the failure once per distinct message and the
# recovery once, so the ring stays readable while the node is away.
_FAULT_LOCK = threading.Lock()
_FAULT: dict = {}


def _fault(label: str, msg: str = "") -> None:
    with _FAULT_LOCK:
        st = _FAULT.setdefault(label, {"msg": "", "at": 0})
        if msg:
            if st["msg"] != msg or time.time() - st["at"] > 3600:
                st.update({"msg": msg, "at": int(time.time())})
                log(f"{label} failed: {msg}", "WARN")
        elif st["msg"]:
            st.update({"msg": "", "at": int(time.time())})
            log(f"{label} recovered", "INFO")


# ---------------------------------------------------------------- http

def http_json(url: str, method: str = "GET", body=None, headers=None,
              timeout: int = 25):
    data = None
    hdrs = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode()
        hdrs["Content-Type"] = "application/json"
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw) if raw.strip() else {}
        except Exception:
            return e.code, {"raw": raw[:200].decode("utf-8", "replace")}
    except Exception as e:
        return 0, {"error": str(e)}


# ---------------------------------------------------------------- store

def gh_file(path: str):
    """Read a file from the private repo. Returns (sha, text) or (None, None)."""
    if not GH_PAT:
        return None, None
    code, data = http_json(
        f"https://api.github.com/repos/{GH_REPO}/contents/{path}",
        headers={"Authorization": "Bearer " + GH_PAT})
    if code != 200 or not isinstance(data, dict):
        return None, None
    try:
        return data.get("sha"), base64.b64decode(data.get("content", "")).decode()
    except Exception:
        return None, None


def gh_write(path: str, text: str, message: str) -> bool:
    # Leadership, not the boot flag: a promoted standby has to be able to save
    # the store it is now the only owner of.
    if not is_leader():
        return False
    if not GH_PAT:
        return False
    sha, _ = gh_file(path)
    body = {"message": message, "content": base64.b64encode(text.encode()).decode(),
            "branch": "main"}
    if sha:
        body["sha"] = sha
    code, _ = http_json(f"https://api.github.com/repos/{GH_REPO}/contents/{path}",
                        "PUT", body, {"Authorization": "Bearer " + GH_PAT}, timeout=40)
    return code in (200, 201)


def gh_delete(path: str) -> bool:
    if not GH_PAT:
        return False
    sha, _ = gh_file(path)
    if not sha:
        return True
    req = urllib.request.Request(
        f"https://api.github.com/repos/{GH_REPO}/contents/{path}",
        method="DELETE",
        data=json.dumps({"message": f"drop {path}", "sha": sha,
                         "branch": "main"}).encode())
    req.add_header("Authorization", "Bearer " + GH_PAT)
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=40):
            return True
    except Exception as e:
        log(f"gh_delete {path}: {e}", "WARN")
        return False


def node_load() -> None:
    _sha, text = gh_file("data/node.json")
    if not text:
        return
    try:
        data = json.loads(text)
    except Exception:
        return
    if isinstance(data, dict):
        NODE.update({k: data.get(k) for k in ("url", "user", "pass", "host",
                                              "mode", "lane") if data.get(k)})
        NODE["at"] = int(data.get("at") or 0)
        NODE["_seen"] = [u for u in (data.get("_seen") or []) if isinstance(u, str)]
        NODE["_sessions"] = {k: v for k, v in (data.get("_sessions") or {}).items()
                             if isinstance(v, dict)}


def node_save() -> None:
    try:
        gh_write("data/node.json", json.dumps(NODE, separators=(",", ":")), "node: check-in")
    except Exception:
        pass


def blob_load(pid: str):
    _sha, text = gh_file(f"data/projects/{pid}.json")
    if not text:
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def blob_save(pid: str, obj: dict) -> None:
    path = f"data/projects/{pid}.json"
    if obj.get("deleted"):
        gh_delete(path)
        return
    gh_write(path, json.dumps(obj, separators=(",", ":")), f"project files: {pid}")


def _store_apply(text: str) -> bool:
    global STORE
    try:
        data = json.loads(text)
    except Exception as e:
        log(f"store parse failed: {e}", "WARN")
        return False
    if not isinstance(data, dict):
        log("store parse failed: not an object", "WARN")
        return False
    with STORE_LOCK:
        STORE = {
            "projects": data.get("projects", []),
            "keys": data.get("keys", []),
            "settings": {**DEFAULT_SETTINGS, **data.get("settings", {})},
            # The panel's own page lives here, not in the image. Editing it
            # from the studio takes effect on the next request; a Render
            # deploy is for code, not for copy.
            "ui": data.get("ui") if isinstance(data.get("ui"), dict) else {},
            # The last project records the node showed. Purely a read
            # cache: it keeps an offline panel useful, and it never creates
            # or starts anything behind the operator's back.
            "project_cache": data.get("project_cache")
                              if isinstance(data.get("project_cache"), dict) else {},
        }
    return True


STORE_WATCH_S = 60
STORE_LOCAL_GRACE = 90


def store_watch_loop() -> None:
    """Pick up a store written by the other origin.

    The store is the panel's whole state — projects, keys, settings, the live
    ui layer — and both origins read it from the same repo. Without this, an
    edit made on the primary is invisible on the standby until the standby
    restarts, and the standby is exactly the process that gets promoted when
    the primary is gone.

    One sha check a minute. A local write parks the loop for ninety seconds so
    a reload can never land in the middle of a write it did not make.
    """
    global _STORE_SHA, _STORE_AT
    time.sleep(min(20, STORE_WATCH_S))
    while True:
        try:
            # A deferred save is still the newest copy. Flush it before the
            # watch loop reloads an older one on top.
            if _STORE_PENDING and is_leader():
                store_save(force=True)
            if time.time() - _STORE_AT < STORE_LOCAL_GRACE:
                time.sleep(STORE_WATCH_S)
                continue
            sha, text = gh_file("data/store.json")
            if sha and text and sha != _STORE_SHA:
                if _store_apply(text):
                    _STORE_SHA = sha
                    _STORE_AT = time.time()
                    log("store reloaded from repo: %d projects, %d keys, ui rev %s"
                        % (len(STORE["projects"]), len(STORE["keys"]),
                           (STORE.get("ui") or {}).get("rev") or 0))
                else:
                    log("store reload refused: unusable copy", "WARN")
        except Exception as e:
            log("store watch: %s" % e, "WARN")
        time.sleep(STORE_WATCH_S)


def store_load() -> None:
    global STORE
    # Repo copy first: it is the one that survives a Render restart. The local
    # file is only a cache, and a half-written one must not wipe the registry.
    global _STORE_SHA, _STORE_AT
    candidates = []
    _sha, remote = gh_file("data/store.json")
    if remote:
        candidates.append(("repo", remote))
        _STORE_SHA = _sha or ""
        _STORE_AT = time.time()
    for path in (LOCAL_STORE, LOCAL_STORE + ".bak"):
        try:
            if os.path.exists(path):
                candidates.append((path, open(path).read()))
        except OSError:
            pass
    for name, text in candidates:
        if not text:
            continue
        if _store_apply(text):
            log(f"store loaded from {name}: {len(STORE['projects'])} projects, "
                f"{len(STORE['keys'])} keys")
            return
        log(f"store candidate {name} unusable", "WARN")
    with STORE_LOCK:
        STORE = {"projects": [], "keys": [], "settings": dict(DEFAULT_SETTINGS),
                 "ui": {}, "project_cache": {}}
    log("store: no usable copy, starting empty", "WARN")


# One commit a minute is already generous for a state file that a device
# heartbeat touches on every request. Coalescing turns a firehose into a
# trickle without losing anything: the local cache is always current, and a
# forced save (a key, a setting, a lane, a handed-off job) still goes now.
STORE_COALESCE_S = 60
_STORE_SAVE_AT = 0.0
_STORE_PENDING = False
_STORE_SAVE_LOCK = threading.Lock()


def store_save(force: bool = False) -> bool:
    global _STORE_PENDING, _STORE_SAVE_AT
    with STORE_LOCK:
        payload = json.dumps(STORE, indent=1)
    # Render can kill the process at any moment, so the cache is replaced, never
    # truncated in place: write a sibling, fsync it, keep the previous version as
    # .bak, then rename over the original. A parse failure on boot falls back to
    # .bak instead of an empty registry.
    tmp = LOCAL_STORE + ".tmp"
    try:
        with open(tmp, "w") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        if os.path.exists(LOCAL_STORE):
            try:
                with open(LOCAL_STORE, "rb") as src:
                    prev = src.read()
                if prev.strip():
                    with open(LOCAL_STORE + ".bak", "wb") as bak:
                        bak.write(prev)
                        bak.flush()
                        os.fsync(bak.fileno())
            except OSError:
                pass
        os.replace(tmp, LOCAL_STORE)
    except OSError as e:
        log(f"store cache write failed: {e}", "WARN")
    global _STORE_AT, _STORE_SHA
    if not is_leader():
        # A follower that saved locally would be overwritten by the watch loop
        # on its next pass, which is the right outcome — but saying nothing
        # about it is how an edit disappears with no trace.
        log("store: not the leader, repo copy not written", "WARN")
        return False
    with _STORE_SAVE_LOCK:
        if not force and _STORE_SAVE_AT and \
                time.time() - _STORE_SAVE_AT < STORE_COALESCE_S:
            _STORE_PENDING = True
            return True
        _STORE_PENDING = False
    if gh_write("data/store.json", payload, "store: update"):
        _STORE_AT = time.time()
        _STORE_SAVE_AT = time.time()
        _sha, _ = gh_file("data/store.json")
        _STORE_SHA = _sha or _STORE_SHA
        log("store saved to repo")
        return True
    _STORE_PENDING = True
    return False


def settings() -> dict:
    with STORE_LOCK:
        return dict(STORE["settings"])


def settings_public() -> dict:
    """Settings safe to hand to a browser.

    Even an authenticated owner does not need the TOTP secret, the hook tokens
    or the lane bootstrap keys in the DOM: those are credentials, and a page
    that carries them can leak them through a screenshot, an extension or a
    saved copy. The UI gets the shape (is 2FA on, how many hooks) and nothing
    that can be replayed.
    """
    out = dict(settings())
    out["totp_secret"] = ""
    out["totp_enabled"] = bool(settings().get("totp_secret"))
    out["hook_tokens"] = {}
    out["hook_token_count"] = len(settings().get("hook_tokens") or {})
    out["lane_keys"] = {}
    # Device records are keyed by a hash of the device token. The hash is not
    # the token, but it is still credential material and the UI reads devices
    # from /api/v1/auth/devices, which returns only safe rows.
    out["devices"] = {}
    out["device_count"] = len(settings().get("devices") or {})
    hooks_out = []
    for h in (out.get("webhooks") or []):
        if not isinstance(h, dict):
            continue
        row = dict(h)
        row.pop("token", None)
        hooks_out.append(row)
    out["webhooks"] = hooks_out
    return out


# A one-shot bootstrap code is right for a host you touch once. A lane that has
# to come back after a restart needs a key that does not burn: the host re-reads
# the same URL every time it wakes, and the key lives in the store so a deploy
# does not orphan it.
def lane_keys() -> dict:
    with STORE_LOCK:
        return dict(STORE["settings"].get("lane_keys") or {})


def lane_key_make(lane: str) -> str:
    key = secrets.token_urlsafe(24)
    with STORE_LOCK:
        keys = dict(STORE["settings"].get("lane_keys") or {})
        keys[key] = {"lane": lane, "at": int(time.time())}
        STORE["settings"]["lane_keys"] = keys
    store_save()
    return key


def lane_key_lane(key: str):
    row = lane_keys().get(key) or {}
    return str(row.get("lane") or "") or None


def lane_key_revoke(key: str) -> bool:
    with STORE_LOCK:
        keys = dict(STORE["settings"].get("lane_keys") or {})
        gone = keys.pop(key, None) is not None
        STORE["settings"]["lane_keys"] = keys
    if gone:
        store_save()
    return gone


# ------------------------------------------------------------------ health
# A lane that answers the poll and fails every request is worse than a lane
# that is down: the down one is skipped, the broken one keeps winning the
# freshness race and eating the work. Health is its own record — separate from
# `enabled` (a policy decision) and from `live` (a fact about the socket).
LANE_FAIL_WINDOW = 600
LANE_FAIL_LIMIT = 3
LANE_COOL = 900


def lane_health() -> dict:
    with STORE_LOCK:
        return dict(STORE["settings"].get("lane_health") or {})


def lane_health_put(lane: str, row: dict) -> None:
    with STORE_LOCK:
        h = dict(STORE["settings"].get("lane_health") or {})
        h[lane] = row
        STORE["settings"]["lane_health"] = h


def lane_quarantine_left(lane: str) -> int:
    row = lane_health().get(lane) or {}
    left = int(row.get("quarantine_until") or 0) - int(time.time())
    return left if left > 0 else 0


def lane_routable(lane: str) -> bool:
    """May this lane take work right now?"""
    return bool(lane) and lane_quarantine_left(lane) == 0


def lane_note_ok(lane: str) -> None:
    if not lane:
        return
    row = lane_health().get(lane) or {}
    if not row.get("fails") and not row.get("quarantine_until"):
        return
    if lane_quarantine_left(lane):
        return  # a success never lifts a quarantine; the clock or a human does
    lane_health_put(lane, {"fails": 0, "last_ok": int(time.time())})
    store_save()


def lane_note_fail(lane: str, why: str = "") -> dict:
    if not lane:
        return {}
    now = int(time.time())
    row = dict(lane_health().get(lane) or {})
    fails = int(row.get("fails") or 0)
    if now - int(row.get("last_fail") or 0) > LANE_FAIL_WINDOW:
        fails = 0
    fails += 1
    row.update({"fails": fails, "last_fail": now, "why": str(why)[:160]})
    if fails >= LANE_FAIL_LIMIT and lane_quarantine_left(lane) == 0:
        row["quarantine_until"] = now + LANE_COOL
        row["by"] = "auto"
        log("lane %s quarantined %ss after %d fails: %s"
            % (lane, LANE_COOL, fails, why), "WARN")
        _LANES_CACHE.clear()
    lane_health_put(lane, row)
    store_save()
    return row


def lane_quarantine(lane: str, seconds: int = 0, reason: str = "manual") -> dict:
    now = int(time.time())
    row = dict(lane_health().get(lane) or {})
    row.update({"quarantine_until": now + max(60, min(int(seconds or 6 * 3600),
                                                      7 * 86400)),
                "by": str(reason)[:60], "why": str(reason)[:160],
                "last_fail": now})
    lane_health_put(lane, row)
    store_save()
    _LANES_CACHE.clear()   # a stale "routable" for twenty seconds is a lie
    return row


def lane_restore(lane: str) -> bool:
    with STORE_LOCK:
        h = dict(STORE["settings"].get("lane_health") or {})
        gone = h.pop(lane, None) is not None
        STORE["settings"]["lane_health"] = h
    if gone:
        store_save()
    _LANES_CACHE.clear()
    return gone


# ------------------------------------------------------------------ lane view

_LANE_STATS_CACHE: dict = {}
_ACTIONS_CACHE: dict = {}


def lane_id(row: dict) -> str:
    return str(row.get("id") or "")


# The line Olivia reads is ordered by what a host can carry. A role is a
# promise about the machine, so it decides the column; RAM and disk break ties
# inside a role. Anything unranked sorts after the known roles.
LANE_ROLE_RANK = {"primary": 0, "backup": 1, "panel": 2, "edge": 3,
                  "bonus": 4, "fallback": 5, "client": 6}


def lane_rank(row: dict):
    role = str(row.get("role") or "").lower()
    try:
        ram = float(row.get("ram_gb") or 0)
    except (TypeError, ValueError):
        ram = 0.0
    try:
        disk = float(row.get("disk_gb") or 0)
    except (TypeError, ValueError):
        disk = 0.0
    return (LANE_ROLE_RANK.get(role, 6), -ram, -disk,
            str(row.get("name") or row.get("id") or ""))


def lane_link(row: dict) -> str:
    """Where a person goes to look at this lane with their own eyes.

    A lane row that only says "checked in" is a status line. The link is the
    difference between reading about a host and opening it.
    """
    url = str(row.get("url") or "").strip()
    if url:
        return url
    kind = str(row.get("kind") or "")
    if kind == "kaggle":
        ref = str(settings().get("kaggle_ref") or "").strip()
        return ("https://www.kaggle.com/code/" + ref) if ref else \
            "https://www.kaggle.com/code"
    if kind == "panel":
        return (SELF_URL or "").rstrip("/")
    if kind == "edge":
        try:
            return str(cf_state().get("url") or "")
        except Exception:
            return ""
    if lane_id(row) == "colab":
        # Colab has no CLI and no API. The lane is the runner that runs the
        # same model call, so the link goes to the runs, not to a notebook.
        if kind == "actions":
            return ("https://github.com/%s/actions/workflows/%s"
                    % (GH_REPO, AI_WORKFLOW))
        return "https://colab.research.google.com/"
    if lane_id(row) == "phone":
        return ""
    if kind == "fallback" or lane_id(row) == "github":
        # A clock is opened at the runs page, where the minutes are visible.
        return ("https://github.com/%s/actions" % GH_REPO) if GH_REPO else \
            "https://github.com"
    if kind == "studio":
        return "https://lightning.ai/"
    return ""


def lane_stats(lane_id: str, probe: bool = True) -> dict:
    """Everything the panel knows about one lane, in one answer.

    Three sources, kept separate because they answer different questions:
    the row (policy and isolation), the channel (is it polling), the agent
    (what is the host actually doing). Collapsing them into one boolean is
    how a panel lies.
    """
    lane_id = str(lane_id or "").strip()[:24]
    if not lane_id:
        return {}
    state = lanes_state(ttl=20)
    row = None
    for r in (state.get("lanes") or []):
        if str(r.get("id")) == lane_id:
            row = r
            break
    if row is None:
        return {}

    out = dict(row)
    out["link"] = lane_link(row)
    out["at"] = int(time.time())
    out["note"] = str(row.get("note") or "")
    out["kind"] = str(row.get("kind") or "")
    out["channels"] = []
    out["channel"] = None
    out["health"] = None

    kind = out["kind"]
    chans = node_poll_channels()
    mine = [c for c in chans
            if lane_id in (str(c.get("lane") or ""), str(c.get("id") or ""))]
    out["channels"] = mine
    live_chan = next((c for c in mine if c.get("online")), None)
    out["channel"] = live_chan or (mine[0] if mine else None)

    if probe and live_chan and kind in ("studio", "generic", "actions"):
        # A dead agent answers nothing, so the probe waits out its whole
        # budget. Twenty seconds of cache turns a card that stalls into a card
        # that is one refresh behind.
        key = (lane_id, str(live_chan["id"]))
        hit = _LANE_STATS_CACHE.get(key)
        if hit and time.time() - hit[0] < 20:
            code, h = hit[1], hit[2]
        else:
            code, h = node_probe_call(str(live_chan["id"]), "/health", 8)
            _LANE_STATS_CACHE[key] = (time.time(), code, h)
        if code == 200 and isinstance(h, dict):
            total = int(h.get("mem_total") or 0)
            free = int(h.get("mem_available") or 0)
            dtot = int(h.get("disk_total") or 0)
            dfree = int(h.get("disk_free") or 0)
            projects = h.get("projects") or {}
            alive = 0
            if isinstance(projects, dict):
                for rec in projects.values():
                    if isinstance(rec, dict) and rec.get("alive"):
                        alive += 1
            out["health"] = {
                "cores": h.get("cores"),
                "load": h.get("load"),
                "uptime": h.get("uptime"),
                "root": h.get("root"),
                "now": h.get("now"),
                "mem_total": total,
                "mem_available": free,
                "mem_used": max(0, total - free),
                "mem_pct": (round(100.0 * (total - free) / total, 1)
                            if total else None),
                "disk_total": dtot,
                "disk_free": dfree,
                "disk_used": max(0, dtot - dfree),
                "disk_pct": (round(100.0 * (dtot - dfree) / dtot, 1)
                             if dtot else None),
                "projects_total": len(projects) if isinstance(projects, dict) else 0,
                "projects_alive": alive,
            }
        else:
            # h can be None, a dict with no "error" key, or a string. Slicing
            # None raises, and a stats view that kills the connection is a
            # stats view that looks like a down panel.
            why = (h.get("error") if isinstance(h, dict) else h) or (
                "no answer in 8s" if code in (None, 0) else "http %s" % code)
            out["health_error"] = str(why)[:200]
            out["health_hint"] = ("the channel is polling but the local agent "
                                  "did not answer — re-arm this lane to restart it")

    if kind == "kaggle":
        slots = []
        for ref in node_slots():
            _c, d = kaggle_status_ref(ref, ttl=30)
            slots.append({"ref": ref,
                          "status": ((d.get("status") if isinstance(d, dict)
                                      else str(d)) or "?")})
        out["slots"] = slots
        out["cool_left"] = kaggle_cool()

    if kind == "panel":
        out["panel"] = {"version": PANEL_VERSION, "uptime": int(time.time() - START),
                        "standby": STANDBY,
                        "origins": CF_ORIGINS}

    if kind == "edge":
        try:
            out["edge"] = cf_state()
        except Exception as e:
            out["edge"] = {"error": str(e)[:160]}

    return out


# ------------------------------------------------------------------ handoff
# The lanes share no disk, so a job that starts on one and dies with it has to
# leave its work where another can reach it. The store is that place: it is
# already replicated to a private repo, already read at every panel boot, and
# it survives a deploy. A handoff is a payload with a deadline, not a queue —
# the lane that takes it is the lane that drops it.
HANDOFF_TTL = 6 * 3600
HANDOFF_BYTES = 64 * 1024
HANDOFF_MAX = 32


def handoff_all() -> dict:
    with STORE_LOCK:
        return dict(STORE["settings"].get("handoff") or {})


def handoff_prune(rows=None) -> dict:
    now = int(time.time())
    rows = dict(rows if rows is not None else handoff_all())
    return {k: v for k, v in rows.items() if int(v.get("expires") or 0) > now}


def handoff_put(job: str, lane: str, payload, ttl: int = 0) -> dict:
    job = str(job or "").strip()[:80]
    if not job:
        raise ValueError("job id required")
    raw = json.dumps(payload if payload is not None else {})
    if len(raw.encode()) > HANDOFF_BYTES:
        raise ValueError("payload over %d bytes" % HANDOFF_BYTES)
    now = int(time.time())
    rows = handoff_prune()
    if len(rows) >= HANDOFF_MAX:
        oldest = min(rows, key=lambda k: rows[k].get("at") or 0)
        rows.pop(oldest, None)
    row = {"job": job, "lane": str(lane or "")[:24], "at": now,
           "expires": now + max(300, min(int(ttl or HANDOFF_TTL), 86400)),
           "bytes": len(raw.encode()),
           "payload": payload if payload is not None else {}}
    rows[job] = row
    with STORE_LOCK:
        STORE["settings"]["handoff"] = rows
    store_save(force=True)
    return row


def handoff_get(job: str):
    return handoff_prune().get(str(job or "").strip()[:80])


def handoff_drop(job: str) -> bool:
    rows = handoff_prune()
    gone = rows.pop(str(job or "").strip()[:80], None) is not None
    if gone:
        with STORE_LOCK:
            STORE["settings"]["handoff"] = rows
        store_save(force=True)
    return gone


# ---------------------------------------------------------------- bots
# A bot is a project the supervisor is allowed to keep alive. Nothing new is
# stored: autostart, backoff and the log ring already live in projects.py.
# These helpers only shape that state for the panel and the webhook ingress.

def _bot_proc(pid: str):
    return getattr(PROJECTS, "procs", {}).get(pid) if PROJECTS else None


def bot_rows() -> list[dict]:
    # Hosted things come from three places: the built-in external rows (the
    # kaggle node, this panel), whatever the node reports, and the local store.
    rows = [dict(p) for p in default_projects()]
    if PROJECTS:
        try:
            rows.extend(PROJECTS.list() or [])
        except Exception as e:
            _fault("bots: list", str(e))
        else:
            _fault("bots: list")
    seen = {r.get("id") for r in rows}
    with STORE_LOCK:
        for rec in STORE.get("projects", []):
            if rec.get("id") and rec["id"] not in seen:
                rows.append(dict(rec))
    out = []
    for rec in rows:
        pid = rec.get("id")
        if not pid or rec.get("runtime") == "static":
            continue
        proc = _bot_proc(pid)
        alive = proc is not None and proc.poll() is None
        exits = getattr(PROJECTS, "exits", {}) or {}
        crashes = getattr(PROJECTS, "crashes", {}) or {}
        recent = [t for t in crashes.get(pid, []) if time.time() - t < 3600]
        status = rec.get("status") or ("RUNNING" if alive else "STOPPED")
        reachable = True
        last_seen = int(NODE.get("last_seen") or NODE.get("at") or 0)
        if rec.get("runtime") == "external" and pid == "kaggle-node":
            # A Kaggle notebook is not "running" because a static row says so.
            # It is running only while its node keeps checking in.
            reachable = bool(last_seen and time.time() - last_seen < 1200)
            status = "RUNNING" if reachable else "STALE"
        out.append({
            "id": pid,
            "name": rec.get("name") or pid,
            "runtime": rec.get("runtime", "python"),
            "status": status,
            "reachable": reachable,
            "last_seen": last_seen,
            "pid": proc.pid if proc else (rec.get("pid") or rec.get("os_pid")),
            "port": rec.get("port"),
            "uptime_s": rec.get("uptime_s", 0),
            "autorestart": bool(rec.get("autostart")),
            "health_path": rec.get("health_path", ""),
            "last_exit": exits.get(pid) or rec.get("last_exit"),
            "restarts_1h": len(recent),
            "url": rec.get("url", ""),
        })
    return out


def bot_one(pid: str) -> dict | None:
    for row in bot_rows():
        if row["id"] == pid:
            return row
    return None


def bot_action(pid: str, action: str, body: dict | None = None) -> dict:
    row = bot_one(pid)
    if not row:
        return {"error": "unknown bot"}
    action = (action or "").lower()
    if row.get("runtime") == "external":
        # No process lives here. A kaggle node is restarted by pushing its
        # kernel; the panel restarts itself through Render, which is a bad
        # thing to trigger from a public webhook.
        if action in ("status", "info", ""):
            return row
        if pid == "kaggle-node" and action in ("restart", "start"):
            out = kaggle_push()
            return {"id": pid, "action": "kernel push", "result": out}
        return {"id": pid, "action": action, "ok": False,
                "error": "external project has no local process",
                "hint": "kaggle-node supports restart; nexora-cloud is managed by Render"}
    if not PROJECTS:
        return {"error": "no project runtime"}
    if action == "autorestart":
        value = bool((body or {}).get("value", True))
        PROJECTS.update(pid, {"autostart": value})
        log(f"bot {pid}: autorestart {'on' if value else 'off'}")
        return {"id": pid, "autorestart": value}
    if action == "start":
        return PROJECTS.start(pid)
    if action == "stop":
        return PROJECTS.stop(pid)
    if action == "restart":
        return PROJECTS.restart(pid)
    if action == "kill":
        return PROJECTS.kill(pid)
    return {"error": f"unknown action {action}"}


def hook_tokens() -> dict:
    raw = settings().get("hook_tokens") or {}
    return raw if isinstance(raw, dict) else {}


def hook_mint(pid: str) -> dict:
    known = False
    if PROJECTS:
        try:
            known = bool(PROJECTS.get(pid))
        except Exception:
            known = False
    if not known:
        known = any(p.get("id") == pid for p in default_projects())
    if not known:
        with STORE_LOCK:
            known = any(p.get("id") == pid for p in STORE.get("projects", []))
    if not known:
        return {"error": "unknown project"}
    token = secrets.token_urlsafe(24)
    with STORE_LOCK:
        tokens = dict(STORE["settings"].get("hook_tokens") or {})
        tokens[token] = {"project": pid, "created": int(time.time())}
        STORE["settings"]["hook_tokens"] = tokens
    store_save()
    log(f"hook minted for {pid}")
    return {"token": token, "project": pid,
            "url": f"{SELF_URL}/api/v1/hooks/{token}" if SELF_URL else f"/api/v1/hooks/{token}"}


# ---------------------------------------------------------------- readiness

PROXY_SAVE_EVERY = float(os.environ.get("NEXORA_PROXY_SAVE", "600"))
_proxy_saved = {"text": ""}


def proxy_persist_loop() -> None:
    """Keep the alive set in the repo, not on a disk that does not exist.

    Render's free plan has no volume: every cold start begins with an empty
    database. Writing the alive list to data/proxies-alive.txt turns a cold
    start into a warm one - the proxies that answered last time are the first
    candidates checked this time.
    """
    while True:
        time.sleep(max(120.0, PROXY_SAVE_EVERY))
        try:
            if airoutes is None or not is_leader():
                continue
            text = airoutes.seed_text()
            if not text.strip() or text == _proxy_saved["text"]:
                continue
            lines = len([x for x in text.splitlines() if x.strip()])
            if gh_write(airoutes.SEED_PATH, text,
                        f"proxy pool: {lines} rows, alive first"):
                _proxy_saved["text"] = text
                log(f"proxy seed saved: {lines} alive")
        except Exception as e:
            log(f"proxy seed save failed: {e}", "WARN")


def ready_report() -> dict:
    """What a load balancer should know: can this instance do its job?"""
    checks = {}
    checks["store"] = os.access(os.path.dirname(LOCAL_STORE) or ".", os.W_OK)
    checks["auth"] = bool(ADMIN_PASSWORD or PANEL_TOKEN)
    checks["ai"] = bool(airoutes is not None)
    try:
        checks["pool"] = bool(airoutes and airoutes._pool() is not None)
    except Exception:
        checks["pool"] = False
    last = NODE.get("at") or 0
    checks["node"] = bool(last and time.time() - last < 900)
    checks["projects"] = PROJECTS is not None
    hard = ("store", "auth", "projects")
    ok = all(checks[k] for k in hard)
    return {"ok": ok, "version": PANEL_VERSION, "checks": checks,
            "node_age_s": int(time.time() - last) if last else None}


def default_site() -> str:
    """The page /site serves until the owner saves their own html.

    No external assets, no font fetch, no analytics: this has to render on a
    cold origin and inside a worker cache. Numbers are read live so the page
    is never a lie about the instance that served it.
    """
    lanes = 0
    models = 0
    alive = 0
    try:
        if airoutes and airoutes.aihub:
            rows = airoutes.aihub.providers()
            lanes = sum(1 for r in rows if r["ready"])
            models = len(airoutes.aihub.catalogue())
        if airoutes:
            pool = airoutes._pool()
            alive = pool.alive_count() if pool else 0
    except Exception:
        pass
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>𝐑ᴜɴ 𝐖ᴀʏ</title>
<style>
:root{{color-scheme:dark}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:grid;place-items:center;
background:radial-gradient(900px 600px at 70% -10%,#2a1b4d 0%,#0a0812 55%,#07060c 100%);
color:#e9e4ff;font:15px/1.6 ui-sans-serif,system-ui,-apple-system,sans-serif}}
.card{{width:min(640px,92vw);padding:40px 36px;border-radius:22px;
background:rgba(20,16,34,.72);border:1px solid rgba(199,180,255,.16);
box-shadow:0 30px 80px rgba(0,0,0,.45);backdrop-filter:blur(14px)}}
.pill{{display:inline-flex;align-items:center;gap:8px;font-size:12px;
letter-spacing:.08em;text-transform:uppercase;color:#c9b6ff;
border:1px solid rgba(199,180,255,.24);padding:5px 11px;border-radius:999px}}
.dot{{width:7px;height:7px;border-radius:50%;background:#5eead4;box-shadow:0 0 12px #5eead4}}
h1{{margin:16px 0 8px;font-size:30px;letter-spacing:-.02em}}
p{{margin:0 0 20px;color:#a8a2c0}}
.grid{{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:22px 0}}
.stat{{padding:14px;border-radius:14px;background:rgba(157,123,255,.08);
border:1px solid rgba(199,180,255,.12)}}
.stat b{{display:block;font-size:22px;letter-spacing:-.02em}}
.stat span{{font-size:12px;color:#8b84a8}}
.row{{display:flex;gap:10px;flex-wrap:wrap;margin-top:18px}}
a.btn{{display:inline-flex;align-items:center;gap:8px;text-decoration:none;
font-weight:600;padding:11px 16px;border-radius:12px;background:#9d7bff;color:#100c1d}}
a.ghost{{background:transparent;color:#c9b6ff;border:1px solid rgba(199,180,255,.28)}}
code{{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;color:#c9b6ff}}
.small{{font-size:12px;color:#6f6889;margin-top:22px}}
</style></head><body>
<div class="card">
  <div class="pill"><span class="dot"></span>online · v{PANEL_VERSION}</div>
  <h1>𝐑ᴜɴ 𝐖ᴀʏ</h1>
  <p>One OpenAI-compatible endpoint in front of every free model lane, with a
  rotating proxy pool underneath it. Point any client at <code>/v1</code>.</p>
  <div class="grid">
    <div class="stat"><b>{lanes}</b><span>lanes ready</span></div>
    <div class="stat"><b>{models}</b><span>models in catalogue</span></div>
    <div class="stat"><b>{alive}</b><span>proxies alive</span></div>
  </div>
  <div class="row">
    <a class="btn" href="/">Open panel</a>
    <a class="btn ghost" href="/v1/models">/v1/models</a>
    <a class="btn ghost" href="/api/v1/ready">readiness</a>
  </div>
  <div class="small">This page is served by the panel itself. Save your own html
  from the Cloudflare view to replace it.</div>
</div>
</body></html>"""


CHANGELOG = [
    {"version": "15.16.20", "at": "2026-11-30",
     "notes": [
         "the store was written to the repo on every authenticated request — a device heartbeat, a lane check-in, a health miss — measured at 12 commits in 12 minutes, which is a firehose wearing a sync badge",
         "writes coalesce to one a minute now. A key, a setting, a lane toggle, a handed-off job, a project change and a UI edit still force an immediate commit, because those are hands on switches, not heartbeats",
         "the watch loop flushes a deferred save before it reloads, so a follower never reads an older copy over the leader's newest one",
     ]},
    {"version": "15.16.19", "at": "2026-11-30",
     "notes": [
         "the Kaggle row said 32 GB because a note said so. The node reports 15.3 GiB, so the button says 16 GB. A capacity on the board is a measurement, not a memory",
     ]},
    {"version": "15.16.18", "at": "2026-11-30",
     "notes": [
         "every platform has a capacity and a role now, including the two that used to be bare names: Colab is bonus (2 vCPU / 12 GB / 100 GB, on demand) and the phone is a client, which never hosts and never sorts above one that does",
         "a client and a fallback are both non-hosting: neither is routable, whatever their enabled flag says",
     ]},
    {"version": "15.16.17", "at": "2026-11-30",
     "notes": [
         "the lane line is ordered by what a host can carry: Kaggle leads with 4 vCPU / 32 GB / 20 GB disk, then the machines behind it, then the edge, then GitHub — a 2000-minute clock at the end where a clock belongs",
         "every platform is its own row and its own button: Kaggle, Lightning, Render, Cloudflare, GitHub, plus any host that checks in. The dashboard reads /lanes and paints them in that order",
         "GitHub is marked fallback, not hosting: 2000 private minutes a month, on demand only, never routable. A row saved before the capacity fields existed inherits the defaults instead of rendering blank",
     ]},
    {"version": "15.16.12", "at": "2026-11-29",
     "notes": [
         "15.16.11 only reached the read-only answer when the fetch threw. The common failure is a 502 during a deploy, which returned the origin's own error page instead of the snapshot the edge already holds. The last origin's 5xx is now held and only used when there is nothing better",
     ]},
    {"version": "15.16.11", "at": "2026-11-29",
     "notes": [
         "when every origin refuses, the edge answers /api/v1/health, /api/v1/lanes and /api/v1/projects from the snapshot with 200 and X-Nexora-Edge-Cache: 1, instead of a 503. Reads survive the panel; writes still fail, because a stale read is a delay and a stale write is a lie",
         "the holding page is 200 now, not 503 — it renders real lane and origin data, so it is a page rather than an error",
     ]},
    {"version": "15.16.10", "at": "2026-11-29",
     "notes": [
         "a registration refreshes the edge immediately instead of waiting for the leader's four-minute snapshot. A host that has just come up should be usable now — during a Render outage those four minutes are the outage",
     ]},
    {"version": "15.16.9", "at": "2026-11-29",
     "notes": [
         "POST /api/v1/edge/origin with remove=true drops a URL from both lists. A tunnel URL is minted per start, so without a way to drop one the list fills with dead hosts and the edge spends its failover budget on tombstones",
     ]},
    {"version": "15.16.8", "at": "2026-11-29",
     "notes": [
         "registration granted trust, so the registration token was worth the same as the origin token — and the proxy handed the origin token to any origin in the list, including a stranger. Two lists now: the origin token registers a trusted host, EDGE_REG_TOKEN registers a public one, and a public origin is a stranger from the first request",
         "the origin token is never sent to an untrusted origin, on a proxy or on a probe. A stranger that received it would become trusted",
         "anyone holding the registration token can contribute capacity and nobody holding it can reach a session",
     ]},
    {"version": "15.16.7", "at": "2026-11-29",
     "notes": [
         "GET /__edge reads the live origin list instead of the compiled one, so a registered tunnel shows up in the diagnostic with its own status, latency and build",
         "each row now says trusted (a stranger never receives an authenticated request) and registered (learned from the snapshot, not compiled into the worker)",
     ]},
    {"version": "15.16.6", "at": "2026-11-29",
     "notes": [
         "the edge learns its origin list from the panel snapshot instead of only from the compiled CF_ORIGIN. A host that comes back on a new URL — a tunnel is minted per start — reports it once and the edge uses it within one snapshot, no worker redeploy",
         "POST /api/v1/edge/origin: a host announces the URL it answers on, authenticated by the origin token the edge already stamps on every proxied request",
     ]},
    {"version": "15.16.5", "at": "2026-11-29",
     "notes": [
         "an origin we do not own is a stranger: an entry in CF_ORIGIN carrying a |u suffix answers anonymous pages only — an authenticated request never reaches it, and its response can never set a cookie, so a compromised third-party host gets a logged-out visitor instead of an account",
         "a panel with ORIGIN_ENFORCE set answers only requests carrying the edge's X-Nexora-Origin-Token header. A quick tunnel is public the moment it is minted; without this, anyone who found the URL reached the login form and the API directly, and the panel never knew it had not come through the edge",
         "trusted origins are tried first and strangers last, whatever order CF_ORIGIN lists them in",
     ]},
    {"version": "15.16.4", "at": "2026-11-29",
     "notes": [
         "the edge cron probed every origin every two minutes, which kept both Render services awake 24/7 — and Render grants 750 free instance hours per workspace per month, so two always-on services spend the allowance in about fifteen days and every free service in the workspace is suspended until the next month. The cron now keeps the first origin warm and leaves the rest asleep; they wake on the first request that needs them",
         "an origin counted as live on any 200, including Render's own spinning-up page, so a sleeping service was reported healthy before it could serve anything. Healthy now means the health route returned a panel field",
     ]},
    {"version": "15.16.3", "at": "2026-11-29",
     "notes": [
         "the lane list said \"no snapshot\" for the edge after every restart, about a snapshot that was there — the same boot-stamp mistake as 15.16.2, in the other caller",
     ]},
    {"version": "15.16.3", "at": "2026-11-29",
     "notes": [
         "the edge copy read \"never\" after any restart, because the stamp only knew about pushes this process made — a copy that was sitting in KV the whole time. It asks the edge now, once per report",
     ]},
    {"version": "15.16.1", "at": "2026-11-29",
     "notes": [
         "sync was real but invisible: four copies of the store exist and nothing said which one was current. /api/v1/sync reports the lease, the store sha and revision, and the age of every copy — memory, local cache, state repo, edge kv — plus the channel owner per lane",
     ]},
    {"version": "15.16.0", "at": "2026-11-29",
     "notes": [
         "a standby could be promoted and still be read-only forever: the flag that says who may write was read once at boot, so every save after a primary outage was dropped with no trace. Leadership is a lease in the state repo now — the holder writes and runs the watchdog, uptime probes, pinger, proxy persistence and edge snapshot; when the holder stops renewing for two minutes the other origin takes all of it over, and a returning primary follows instead of flapping",
         "a write that lands on a follower is refused with 409 and the name of the current leader, instead of being accepted, applied locally and silently overwritten on the next sync",
     ]},
    {"version": "15.15.8", "at": "2026-11-29",
     "notes": [
         "the store was read once at boot, so a site edit made on the primary was invisible on the standby until the standby restarted — and the standby is the process that gets promoted when the primary is gone. It re-reads the repo every minute, keyed on the file sha, and parks for ninety seconds after a local write so a reload can never land inside one",
     ]},
    {"version": "15.15.7", "at": "2026-11-29",
     "notes": [
         "the old-runner hint was checked after the status test, and the runner reports the agent's 404 as the answer's status, so the hint never fired — a live lane with stale notebook text still read as silent",
     ]},
    {"version": "15.15.6", "at": "2026-11-29",
     "notes": [
         "the studio grew a Pull code button: it pulls the deploy repo, restarts the panel process on the same port, and waits until the new build answers before it says so — a code change is a click, not a curl and not a build",
     ]},
    {"version": "15.15.5", "at": "2026-11-29",
     "notes": [
         "the self-update handoff spawned a child and exited, so Render saw the container's pid 1 stop and restarted the image — the code that had just been pulled was thrown away and the panel came back on the old build. It execs in place now: same pid, one process, the container is never restarted",
     ]},
    {"version": "15.15.4", "at": "2026-11-29",
     "notes": [
         "a lane whose notebook predates /__diag answered the diagnosis with a plain 404, and the panel called that 'lane did not answer' — which reads as a dead host when the host is alive and taking work; it now says the runner is old and that one save lands the routes",
     ]},
    {"version": "15.15.3", "at": "2026-11-29",
     "notes": [
         "self-update could never work: Render strips .git from the image, so the route found no repo and told the caller to deploy instead — the one thing it exists to avoid. It pulls a tarball over the contents API now, which needs nothing but the PAT already in the env",
         "the tarball is staged in a temp dir and only copied over after the staged server.py parses, so a bad download or a truncated archive leaves the running panel untouched",
     ]},
    {"version": "15.15.2", "at": "2026-11-29",
     "notes": [
         "a slug with two live sessions had both of them pulling from one queue, so work split between two agents with two project roots — the first host to poll now owns the channel and anyone else is told to wait; ownership lapses after thirty seconds of silence, which is what lets a replacement take over",
         "the channel view names the owner and the standby sessions instead of counting hosts and leaving the reader to guess which one is running work",
     ]},
    {"version": "15.15.1", "at": "2026-11-29",
     "notes": [
         "the host counter read a variable that only exists in the request handler, so every poll raised and the whole fleet went mute for ten minutes — the host is passed into node_poll_serve now instead of reached for",
     ]},
    {"version": "15.15.0", "at": "2026-11-29",
     "notes": [
         "the panel page is data now: head and body fragments, css, js, named assets and a full page override live in the store, are applied on the way out, and take effect on the next request — editing the site is no longer a Render deploy",
         "a studio at /studio edits that layer from inside the panel: one tab per slot, save, reload, and a preview of the live page; nothing restarts",
         "POST /api/v1/system/self-update pulls the repo and hands off to a fresh process on the same port in about two seconds, so a code change does not need a Render build either",
         "a page override that drops the id=\"app\" mount point is refused before it is stored, because a panel nobody can log into cannot be repaired from the panel",
     ]},
    {"version": "15.14.6", "at": "2026-11-29",
     "notes": [
         "a channel kept only the last host that polled it, so a slug with two live sessions looked like one node — every host that polled inside fifteen minutes is now counted and the lane row says 'two sessions'",
     ]},
    {"version": "15.14.5", "at": "2026-11-29",
     "notes": [
         "the uptime probe was still hitting the tunnel URL of a notebook that had been replaced, so 'probe node failed' fired every two minutes and taught everyone to ignore it — a poll-mode fleet is probed over its channel instead",
         "the lane beat asks the three freshest channels one /health and logs only when the answer changes, so a silent fleet is one line and not a drumbeat",
     ]},
    {"version": "15.14.4", "at": "2026-11-29",
     "notes": [
         "the colab lane was still configured as a GitHub Actions lane, so it reported the state of a workflow instead of the runner that was actually answering — a lane with a beating channel now renders as a host regardless of what the store says it is",
         "the edge row reports how old its snapshot is; a worker returning 200 with a two-day-old lane table is up and useless and the row says which",
     ]},
    {"version": "15.14.3", "at": "2026-11-29",
     "notes": [
         "the Kaggle notebook carried its own poll loop with no /__diag and no self-heal, so the lane could only ever report 'no answer' about a session that was beating every second — it now answers /__diag, restarts a dead agent on /__restart, and heals an agent that is alive but not listening",
         "POST /api/v1/kaggle/render commits the current template to the state repo without saving a version, so the notebook's own eleven-hour renewal carries a template fix without a forced push",
     ]},
    {"version": "15.14.2", "at": "2026-11-29",
     "notes": [
         "the watchdog counted a poll as a live lane, so a studio whose agent died kept the notebook switched off for as long as it kept beating — liveness is now one /health question to the three freshest lanes",
         "a notebook that reports RUNNING while its lane has been silent for twenty minutes is a zombie, and the watchdog forces the replacement push instead of being refused by its own guard",
         "POST /api/v1/lanes/mute ignores a host that outlived its studio; the lane id stays free for the replacement runner",
     ]},
    {"version": "15.14.1", "at": "2026-11-29",
     "notes": [
         "repair and update were registered on the GET dispatcher, so every POST came back 404",
         "a runner answering code 0 — \"my agent is not reachable\" — is now a diagnosis instead of a timeout; the lane that says that can be repaired instead of guessed at",
     ]},
    {"version": "15.14.0", "at": "2026-11-29",
     "notes": [
         "kaggle is one notebook again — the second slug never escaped the cancel, because Kaggle's scheduler is account-wide",
         "a push now refuses to save over a RUNNING session and always starts a twenty-minute cooldown; the settle window is persisted, so a deploy no longer resets it and pushes immediately",
         "a deleted kernel answers 403 permission-denied, not 404 — that now reads MISSING instead of a question mark, so the watchdog knows to recreate it",
         "POST /api/v1/lanes/{id}/repair restarts a lane's agent over the reverse channel it already speaks; diag finally asks the lane it names instead of falling through to a healthy one",
         "POST /api/v1/lanes/{id}/update pulls the runner tree and re-execs it — a studio armed before self-heal can become current without a paste",
         "the watchdog no longer dispatches GitHub runners: a scheduled six-hour job is 21,600 minutes a month on a 2,000-minute free plan, so the colab lane is on demand only",
     ]},
    {"version": "15.13.12", "at": "2026-11-29",
     "notes": [
         "a GitHub runner lives exactly as long as its job — when the job ended the colab lane simply vanished and stayed gone until the next twelve-hour cron",
         "the watchdog now dispatches a fresh runner when the lane has been silent for seven minutes and no run is in flight, rate limited to one every fifteen",
     ]},
    {"version": "15.13.11", "at": "2026-11-29",
     "notes": [
         "the diag route decoded the answer twice and returned an empty shell",
     ]},
    {"version": "15.13.10", "at": "2026-11-29",
     "notes": [
         "a lane whose agent is dead still polls, so the panel could only ever report a timeout — no port, no exit code, no log line",
         "GET /api/v1/lanes/{id}/diag answers from the runner itself: agent pid and exit code, which port it took, whether it is listening, and the last lines of its own log",
     ]},
    {"version": "15.13.9", "at": "2026-11-29",
     "notes": [
         "the agent defaulted its project root to /root/nexora-projects; on a GitHub runner the user is runner, so makedirs() threw and the agent died in a loop while the runner kept polling — a lane that looked alive and refused everything",
         "the agent root now lives under the runner's own base, and a crash loop beats its last twelve log lines to the panel instead of staying invisible",
     ]},
    {"version": "15.13.8", "at": "2026-11-29",
     "notes": [
         "the ai-lane workflow would not parse: a python one-liner inside run: | fell back to column 1, which ends the block scalar — GitHub answered workflow_dispatch with 422 forever",
         "the mint step now extracts the code with one sed line and the file parses clean",
     ]},
    {"version": "15.13.7", "at": "2026-11-29",
     "notes": [
         "the ai lane called python run_ai.py at the repo root, but the mirror writes it to .github/run_ai.py — every scheduled run died in two seconds with No such file",
         "a scheduled run now mints its own bootstrap code with the node token and hosts a real lane, instead of idling as an AI-only loop that hosts nothing",
         "POST /api/v1/node/bootstrap accepts the node token: it already grants a shell on the node, and the code it mints is single-use and fifteen minutes old",
     ]},
    {"version": "15.13.6", "at": "2026-11-29",
     "notes": [
         "a runner whose agent had died still answered every queued call with code 0, which the panel turned into a 502 and handed to the caller — no failover, every project call dead",
         "code 0 now reads as lane failure, so the request moves to the next live lane instead of returning an error nobody can act on",
     ]},
    {"version": "15.13.5", "at": "2026-11-29",
     "notes": [
         "pinning project calls to one lane meant the project list died when the kaggle host id changed from node to kaggle, with a live lane answering the whole time",
         "every host clones the state repo into its project root, so project calls now follow any live lane; PROJECTS_LANE still pins when set",
     ]},
    {"version": "15.13.4", "at": "2026-11-29",
     "notes": [
         "every project call answered 502 while the node was alive and polling — RemoteProjects only knew the tunnel address, and the tunnel had rotated",
         "RemoteProjects now falls back to the poll channel the node already holds, pinned to the lane that owns project state",
     ]},
    {"version": "15.13.3", "at": "2026-11-29",
     "notes": [
         "the runner crashed on its first bind: AGENT_PORT is a string and port_free() handed it to socket.bind(), so the Colab lane died before its first poll and the panel saw nothing; spawn() then handed the same int to Popen env and crashed again",
         "the runner now clones the state repo for agent.py and the handoff repo for itself, instead of one REPO doing both jobs badly",
         "a runner beats once before it clones, so a lane that dies on startup is a recorded step rather than six silent hours",
     ]},
    {"version": "15.13.2", "at": "2026-11-29",
     "notes": [
         "the bootstrap exported PANEL, NODE_TOKEN and GH_PAT but not REPO, so the runner cloned the state repo and found no agent — the lane polled with nothing behind it",
         "the ai-lane step now fails when the bootstrap starts nothing, instead of sleeping six hours on a lane that never came up",
     ]},
    {"version": "15.13.1", "at": "2026-11-29",
     "notes": [
         "the workflow fetched /api/v1/node/bootstrap/{code}.sh; the public path is /api/v1/bootstrap/{code}/sh, so the first dispatch would have 404ed",
         "an actions lane with a runner up now probes it, so the card shows the host when there is a host to show",
     ]},
    {"version": "15.13.0", "at": "2026-11-29",
     "notes": [
         "Colab has no CLI and no API, so the lane is a GitHub runner running the same model call on a 12-hour schedule — no tab, no GPU, no browser",
         "the key stays on the panel: a runner asks POST /api/v1/model/ask with the node token it already holds, and never carries GEMINI_API_KEY",
         "the workflow and its script are written into the state repo by the dispatch path, so the file Actions runs is generated, never hand-edited",
         "lane kind `actions` reads GitHub's own run list as its health record; a queued run is live, a green run twelve hours old is idle",
     ]},
    {"version": "15.12.4", "at": "2026-11-29",
     "notes": [
         "a lane with a dead agent made every stats read wait out the probe budget; the answer is cached for twenty seconds and the budget is eight",
         "the card paints twice — policy and channel instantly, the host numbers when the box answers — so a slow lane never freezes the view",
     ]},
    {"version": "15.12.3", "at": "2026-11-29",
     "notes": [
         "a lane whose agent died reads 502 on its stats view — the probe error path sliced None and killed the connection instead of reporting the failure",
         "links are per lane, not per kind: colab goes to Colab, the phone has no link because the phone is off by request",
         "the POST node proxy takes ?lane= too, so exec can be aimed at one host instead of whichever polled last",
     ]},
    {"version": "15.12.2", "at": "2026-11-29",
     "notes": [
         "GET /api/v1/lanes/{id}/stats answers the three questions a lane row flattens: the policy (enabled), the channel (polling) and the host itself (cores, memory, disk, load, uptime, projects)",
         "the stats probe never touches the health record. Looking at a sick lane must not be the thing that quarantines it",
         "every lane now carries a link — the studio, the notebook, the dashboard — because a status line is not the same as a place to look",
     ]},
    {"version": "15.12.1", "at": "2026-11-29",
     "notes": [
         "a multipart worker upload without body_part is refused with 10021: the API cannot tell which part is the script. The metadata now names it",
     ]},
    {"version": "15.12.0", "at": "2026-11-29",
     "notes": [
         "the edge was a proxy with a pretty error page. It is a backend now: a Workers KV namespace holds the last panel snapshot and the probe history, so when every origin is down the page still answers with the real lane table instead of a shrug",
         "the panel pushes a sanitized snapshot (lanes, health, build — no tokens, no keys) to the edge every four minutes; the edge stores it for seven days and renders it, never serves it raw without the shared token",
         "a cron trigger probes every origin every two minutes and writes the result to KV, so GET /__edge answers from history instead of paying for a live probe on every read",
         "worker uploads are multipart now, because a plain body upload cannot carry bindings",
     ]},
    {"version": "15.11.2", "at": "2026-11-28",
     "notes": [
         "the edge had one origin, so a Render outage was a total outage with a pretty page on top. CF_ORIGIN now takes a comma-separated list and the worker walks it: network failure or a 5xx moves to the next origin, and only when every origin has refused does the wake page show",
         "failover is idempotent only — a GET or HEAD is replayed on the next origin, a POST is not, because a consumed body stream cannot be replayed and a duplicated write is worse than a visible error",
         "both origins are kept warm by the scheduled trigger; a backup that needs forty seconds to answer is not a backup",
         "a standby no longer runs the uptime and pinger loops: two supervisors mean two alerts for one outage",
         "GET /__edge reports every origin with its own status, latency and build, and ?__o=N pins one request to one origin so failover can be tested without an outage",
     ]},
    {"version": "15.11.1", "at": "2026-11-28",
     "notes": [
         "the lanes read is cached for twenty seconds, so a lane that had just been isolated still showed routable=true. Quarantine, restore and an automatic isolation now drop the cache",
     ]},
    {"version": "15.11.0", "at": "2026-11-28",
     "notes": [
         "a lane that is up but broken used to win every routing race — it was the freshest poll, so it took the first slice of every job and timed out on all of them. Lane health is now its own record: three failures inside ten minutes isolates a lane for fifteen, and failover skips it until the clock or a human puts it back",
         "POST /api/v1/lanes/quarantine and /api/v1/lanes/restore isolate or recover one lane by hand, with the reason kept. Hosting never stops: the other lanes keep serving while one is pulled out",
         "POST /api/v1/lane/handoff parks a job payload in the replicated store so a lane that dies mid-job leaves its work where the next lane can take it; the taker drops it, and it expires in six hours",
         "the lane rows now say which of the three reasons a lane is not taking work: disabled, asleep, or isolated",
     ]},
    {"version": "15.10.2", "at": "2026-11-28",
     "notes": [
         "POST /api/v1/lanes with a lanes list replaced the whole list with the rows it named — enabling one lane silently dropped kaggle, render and cloudflare. It merges now, which is what its own docstring promised",
     ]},
    {"version": "15.10.1", "at": "2026-11-28",
     "notes": [
         "a studio lane that is polling showed live=False whenever its enabled flag was off — the row conflated \"is this host up\" with \"may it take work\". A polling lane now reads live=True with status \"checked in · parked\"",
         "the progress beacon keeps the last twelve steps per lane instead of overwriting, so a finished install can still be read back",
     ]},
    {"version": "15.10.0", "at": "2026-11-28",
     "notes": [
         "a one-shot code is wrong for a lane that has to come back after the host restarts every four hours. POST /api/v1/node/enroll mints a stable key, and GET /api/v1/node/boot/{key}/sh serves the handoff every time it is read instead of burning it",
         "the handoff now writes lane.env and on_start.sh, and drops a copy into .lightning_studio/on_start.sh wherever the home is writable — a studio re-arms its own lane on every start, no paste",
         "the writable-base probe prefers a directory that survives a restart (teamspace mount, workspace) over /tmp, which is writable everywhere and keeps nothing",
         "starting twice is now a no-op: an alive node_runner is left alone",
     ]},
    {"version": "15.9.2", "at": "2026-11-28",
     "notes": [
         "the lane starts under setsid when the host has it, so a runner outlives the notebook cell that launched it — Colab and a studio both reap the cell process group on completion",
         "the pid file reads the runner back with pgrep, because setsid forks and $! is the parent that already exited",
     ]},
    {"version": "15.9.1", "at": "2026-11-28",
     "notes": [
         "the progress beat landed in do_GET again — the bootstrap anchor it was inserted against exists in both handlers and the first match won. A POST to /api/v1/node/progress was answered by the GET branch with 401 auth. The branch now sits inside do_POST",
     ]},
    {"version": "15.9.0", "at": "2026-11-28",
     "notes": [
         "the handoff beats each step to POST /api/v1/node/progress, so a host with no inbound port can still be watched while it installs — GET /api/v1/node/progress returns the last step per lane with age",
         "this is the answer to 'install it and tell me when it is done' on a box that refuses every command channel: the box reports, the panel records, nobody sits and watches a terminal",
     ]},
    {"version": "15.8.9", "at": "2026-11-28",
     "notes": [
         "the handoff now installs the whole node, not just the lane: llm, "
         "aider-chat, freellmpool, g4f and jupyterlab, each best effort and "
         "each logged to install.log. pip retries with --break-system-packages "
         "for an externally-managed Ubuntu python",
         "the lane starts before the installs, because node_runner.py is "
         "stdlib only — a node is checking in while pip is still working",
         "leaves status.sh next to the lane so 'bash <base>/status.sh' answers "
         "whether it is alive without digging through a log",
     ]},
    {"version": "15.8.8", "at": "2026-11-28",
     "notes": [
         "the bootstrap script assumed a writable /root — a Lightning studio "
         "hands out a read-only /root, so the clone died on 'could not create "
         "leading directories'. The script now probes for a writable base "
         "(HOME, /root, /tmp, the teamspace mount) and puts the clone, the "
         "state repo and the log under whichever answers",
         "falls back to a GitHub tarball when git is missing or refuses, and "
         "falls back to python when python3 is not on PATH",
         "the lane name rides the mint instead of being hardcoded to lightning",
         "the clone target was GH_REPO, which is the state repo — it has no "
         "node_runner.py in it. Bootstrap now pulls BOOTSTRAP_REPO",
     ]},
    {"version": "15.8.7", "at": "2026-11-28",
     "notes": [
         "the mint branch had landed in the GET handler, so a POST to "
         "/api/v1/node/bootstrap fell through to 404 — the POST side has its "
         "own dispatch and now carries the branch",
     ]},
    {"version": "15.8.6", "at": "2026-11-28",
     "notes": [
         "POST /api/v1/node/bootstrap was still being swallowed by the generic "
         "node proxy and answering 404 with a lane tag — the POST exemption "
         "list and the GET one are separate, and only the GET one had it",
     ]},
    {"version": "15.8.5", "at": "2026-11-28",
     "notes": [
         "POST /api/v1/node/bootstrap mints the handoff and returns the paste "
         "line directly, instead of making a person assemble it out of a code",
     ]},
    {"version": "15.8.4", "at": "2026-11-28",
     "notes": [
         "GET /api/v1/bootstrap/{code}/sh hands out a runnable lane script. "
         "The code is single-use and dies in fifteen minutes, and the token "
         "is baked in at fetch time — so the one line a person pastes into a "
         "fresh host carries nothing worth stealing",
         "this is the way onto a host the panel cannot reach: a Lightning "
         "Studio whose command API refuses an external credential, a VPS with "
         "no SSH key, anything with a terminal and outbound HTTPS",
     ]},
    {"version": "15.8.3", "at": "2026-11-28",
     "notes": [
         "a lane that checks in under a name nobody configured now shows up "
         "in /api/v1/lanes. The list used to be fixed, so a working host "
         "looked dead just because it was not in settings",
         "channels idle for an hour are pruned. A channel is a live session, "
         "not a record",
         "node_runner writes its agent log to TMPDIR instead of /tmp, which "
         "is not writable on Termux and is not writable on every host",
     ]},
    {"version": "15.8.2", "at": "2026-11-28",
     "notes": [
         "channel order is decided on the real timestamp. age_s is whole "
         "seconds, so three channels polling inside the same second tied and "
         "fell back to insertion order — the oldest channel went first, the "
         "opposite of what failover wants",
     ]},
    {"version": "15.8.1", "at": "2026-11-28",
     "notes": [
         "failover was broken by its own budget: the first lane was handed "
         "the entire deadline, so when it timed out there was nothing left "
         "and the loop broke before lane two. The deadline is now sliced "
         "evenly across the lanes — a dead lane costs its share, not the "
         "request",
     ]},
    {"version": "15.8.0", "at": "2026-11-28",
     "notes": [
         "NEXORA_STANDBY=1 turns a second panel into a second origin without "
         "turning it into a second brain: every shared-state write is dropped "
         "and the watchdog never starts. The edge only sends traffic to a "
         "standby when the primary is down, which is the one window where "
         "there is no primary to race",
         "health reports standby, so the edge and the lane card can tell a "
         "serving primary from a serving standby",
     ]},
    {"version": "15.7.2", "at": "2026-11-28",
     "notes": [
         "watchdog stands down while any lane is answering the poll channel. "
         "It used to push Kaggle whenever the notebook looked stale, even "
         "when a studio was carrying the work — the push queued a cancel "
         "against the node that was still alive",
     ]},
    {"version": "15.7.1", "at": "2026-11-28",
     "notes": [
         "/api/v1/node/channels was being swallowed by the generic node proxy "
         "and forwarded to the agent, which answered 'not found'. It is a "
         "panel-side route, so it is exempted from the proxy the same way "
         "/node/poll and /node/template are",
     ]},
    {"version": "15.7.0", "at": "2026-11-28",
     "notes": [
         "one reverse channel per lane instead of one channel for the fleet: "
         "a request meant for the studio can no longer be answered by the "
         "notebook, and a node dying mid-request no longer stalls the others",
         "node_poll_call fails over. A lane that stops pulling leaves its "
         "request in a queue nothing will drain, so a timeout re-queues the "
         "same request on the next live lane, once per lane, under one "
         "deadline — the caller never waits longer than it asked",
         "GET /api/v1/node/channels lists every channel with its age, hit "
         "count and queue depth; studio lanes in /api/v1/lanes read from it",
     ]},
    {"version": "15.6.1", "at": "2026-11-28",
     "notes": [
         "edge lane probe: Cloudflare answers a plain urllib GET to a "
         "workers.dev host with 403 error 1010 before the worker runs — it "
         "refuses the TLS fingerprint, not the request. curl is tried first, "
         "and a 1010 is read as reachable because it proves Cloudflare is "
         "serving the hostname",
         "node mode and lane survive a redeploy: they are part of node.json, "
         "so the card stops reporting 'tunnel' for a node on the poll channel",
     ]},
    {"version": "15.6.0", "at": "2026-11-28",
     "notes": [
         "/api/v1/lanes: every host that can carry work, with the cheapest "
         "live question asked of each. A lane that cannot be probed reads "
         "unknown, never down — a failed probe from a sleeping panel is not "
         "evidence about the lane",
         "lanes are editable from the panel: enable, disable, annotate, or "
         "replace the list. Disable keeps the row and the address; removing "
         "one is how you lose the address on the day you need it",
         "/api/v1/system/deploy triggers a Render deploy from the panel, so "
         "shipping a change no longer needs a laptop",
         "node card shows every lane, which one is live, and the node's own "
         "lane in the header of the card",
     ]},
    {"version": "15.5.0", "at": "2026-11-28",
     "notes": [
         "node_runner.py: one host-agnostic runner. Lightning Studio, GitHub "
         "runner, VPS or phone — clone, start the agent on loopback with "
         "autostart off, then answer the panel's reverse channel. No port "
         "bound, no tunnel, nothing for a provider to detect as a service",
         "lane is recorded on check-in, so the node card names which host is "
         "carrying the work instead of assuming it is Kaggle",
         "node dict reports mode and lane, so 'outbound poll' vs 'tunnel' is "
         "visible without reading the logs",
     ]},
    {"version": "15.4.2", "at": "2026-11-28",
     "notes": [
         "node renders AGENT_AUTOSTART=0: the workspace branch restores projects "
         "marked autostart and the supervisor launched them on its first tick, "
         "which is what Kaggle was killing at 2-4 minutes — a streaming bot on "
         "rotating proxies is exactly the traffic pattern it hunts",
         "diagnosis chain, each step a separate kernel: plain notebook survives; "
         "clone-only survives; clone + agent on 0.0.0.0 dies; loopback bind still "
         "dies; clone + agent with autostart off survives",
     ]},
    {"version": "15.4.1", "at": "2026-11-28",
     "notes": [
         "watchdog no longer double-pushes: a 900 s account-wide settle "
         "window after any successful push, so a dead primary can't drag the "
         "backup slot into a second session five minutes later",
         "node_watchdog setting (default on) turns the auto-push loop off "
         "entirely while a single controlled test is running",
         "kaggle_push records _last_push so manual and automatic pushes share "
         "the same settle window",
     ]},
    {"version": "15.4.0", "at": "2026-11-28",
     "notes": [
         "outbound-only node: POST /api/v1/node/poll is a reverse channel, so "
         "a node behind NAT needs no inbound port and no public tunnel. The "
         "panel queues the request, the node forwards it to its own local "
         "agent and returns the answer; node_forward() uses it automatically "
         "while the node is polling",
         "node_tunnel setting (default on): off renders a notebook that never "
         "starts cloudflared, reports mode=poll on check-in, and is driven "
         "entirely through the reverse channel",
         "/api/v1/ingest records the node mode, so a tunnel-less node still "
         "shows up as connected",
     ]},
    {"version": "15.3.2", "at": "2026-11-28",
     "notes": [
         "node heartbeat no longer blocks on github: the first sync used to "
         "fire on the very first loop iteration and run git push inline for "
         "up to 90 s, right where the kernel gets watched",
         "git push moved to a background thread with a 60 s cap, and the "
         "sync clock now starts at boot instead of 0",
         "node_sync setting (default on): off renders a notebook with no "
         "git push, no pull and no self-renew — one less variable when a "
         "session dies for reasons the notebook cannot explain",
     ]},
    {"version": "15.3.1", "at": "2026-11-28",
     "notes": [
         "kaggle cooldown: POST /api/v1/kaggle/cool {minutes} blocks every "
         "push and the watchdog until the window passes — the backend "
         "cancels fresh kernels (exit 137, ~120 s) when a slug is saved too "
         "often, and pushing into that window keeps the throttle alive",
         "/api/v1/kaggle/status reports cool_left; the node card shows it",
     ]},
    {"version": "15.3.0", "at": "2026-11-28",
     "notes": [
         "two node slots: a primary and a backup notebook. The watchdog "
         "pushes whichever slot has gone longest without a push, so a slug "
         "with a cancel still queued against it is never the one relaunched",
         "kaggle push accepts {ref} or {slot: backup}; the node reports its "
         "own ref and role on every check-in",
         "/api/v1/kaggle/status returns every slot and which one is live",
         "the node notebook renders its own ref, so a self-renew targets the "
         "slug it is actually running as instead of a hard-coded default",
     ]},
    {"version": "15.2.1", "at": "2026-11-28",
     "notes": [
         "source fetching is concurrent: 36 lists at once instead of one after "
         "another, so /proxies/fetch answers in ~12 s instead of timing out",
         "fetch no longer checks in the same request by default; the validator "
         "thread and the node scanner do that work",
     ]},
    {"version": "15.2.0", "at": "2026-11-28",
     "notes": [
         "per-model proxy switch: every model row is auto, on, or off, and the "
         "choice is stored in ai-state.json so it survives a redeploy",
         "AI lane card gets Proxy all on / Proxy all off for a whole registry",
         "proxy checking no longer calls a model: a proxy is alive when it "
         "carries a real HTTPS fetch to a neutral canary (CONNECT + TLS + 200)",
         "three verdicts in the checker: alive, valid (tunnels but no fetch), "
         "dead (port never answered)",
         "proxycheck.py: standalone stdlib tool, --watch rechecks forever and "
         "rewrites the alive file, no lane and no panel required",
         "proxyscan.py is canary-only too, so a provider outage cannot mark "
         "the pool dead",
         "nodes are CPU only: the agent environment blocks CUDA and the GPU "
         "device entirely, so no project can take the accelerator",
     ]},
    {"version": "15.1.1", "at": "2026-11-28",
     "notes": [
         "cold start keeps a working set: the repo seed now carries every "
         "alive proxy plus 40k unchecked rows, so a restart does not refetch "
         "lists it already had",
         "/api/v1/proxies/lanes tells a scanner every ip lane it can try",
         "proxyscan.py tries each survivor against every ready ip lane and "
         "reports the lane that actually answered",
     ]},
    {"version": "15.1.0", "at": "2026-11-28",
     "notes": [
         "stay signed in: 30-day session cookie plus a device token, so a "
         "cleared cookie jar re-authenticates without the password",
         "device list and revoke in /api/v1/auth/devices",
         "standalone proxy checker: paste a list, tunnel + real completion, "
         "verdict per line, nothing stored unless you add the alive ones",
         "recheck alive: /api/v1/proxies/recheck and an automatic pass each "
         "validator cycle, so export freshness is earned, not assumed",
         "proxy scan cycles now stop at a deadline and size themselves from "
         "the measured rate of the previous cycle",
         "scan offload: /api/v1/proxies/slice and /report for a scanner on a "
         "box with real CPU (proxyscan.py)",
         "bots and hooks see the built-in external rows (kaggle node, panel)",
         "proxy source endpoint for other tools: /api/v1/proxies/source?format=txt|json",
         "dead sources disable themselves after three failed fetches; source "
         "list and re-enable at /api/v1/proxies/sources",
         "automatic purge of proxies dead for a day (NEXORA_DEAD_AGE/FAILS)",
     ]},
    {"version": "15.0.0", "at": "2026-11-27",
     "notes": [
         "proxy pool moved to SQLite: cap 5,000,000 rows, flat memory, disk budget",
         "rotating validation slices, alive-only export with a freshness gate",
         "OpenAI streaming (SSE) on /v1/chat/completions and legacy /v1/completions",
         "ai route picker: /api/v1/ai/route?task=code|reason|fast|long|vision",
         "bots view: supervisor state, autorestart toggle, inbound webhook ingress",
         "panel-hosted site at /site, readiness probe at /api/v1/ready",
         "proxy config endpoint, lane-scoped export, pool summary shape",
     ]},
    {"version": "3.13.4", "at": "2026-11-26",
     "notes": ["node card survives a kernel swap", "health probe fallback"]},
]


# ---------------------------------------------------------------- kaggle

def kaggle_auth() -> dict:
    """Kaggle issues two key shapes: KGAT_* wants Bearer, the 32-char legacy
    key wants Basic with the username in front of it."""
    if not KAGGLE_KEY:
        return {}
    if KAGGLE_KEY.startswith("KGAT_"):
        return {"Authorization": "Bearer " + KAGGLE_KEY}
    user = KAGGLE_USER or kaggle_ref().split("/")[0]
    token = base64.b64encode(f"{user}:{KAGGLE_KEY}".encode()).decode()
    return {"Authorization": "Basic " + token}


def kaggle_call(method: str, body: dict):
    if not KAGGLE_KEY:
        return 0, {"error": "KAGGLE_KEY not set"}
    return http_json(
        f"https://api.kaggle.com/v1/kernels.KernelsApiService/{method}",
        "POST", body, kaggle_auth(), timeout=60)


NODE_BACKUP = os.environ.get("NEXORA_NODE_BACKUP", "").strip()
# Every save queues a cancel against the previous run. Twenty minutes is
# longer than Kaggle's own cancel window, so a push never lands on top of a
# cancel the last push caused.
KAGGLE_COOL_MIN = 20


def node_slots() -> list[str]:
    """The notebook slots, A and B.

    They are two slugs on one Kaggle account. They never run work at the same
    time: B is pushed only after A is confirmed gone. Kaggle's scheduler is
    account-wide, so pushing beside a healthy A is how a handover becomes a
    cancellation. There is no cancel call anywhere in this file — the save
    itself is what queues Kaggle's cancel, and that is not ours to send early.
    """
    out = [kaggle_ref()]
    try:
        b = kaggle_ref_b()
        if b and b != out[0]:
            out.append(b)
    except Exception:
        pass
    return out


def kaggle_cool() -> int:
    """Seconds left on the kaggle cooldown, 0 when clear.

    Kaggle cancels a session from its own scheduler when a slug is saved too
    many times in a short window ("Canceled by backend", exit 137, ~120 s in).
    Nothing in the notebook causes that and nothing in the notebook fixes it,
    so the only correct response is to stop pushing until the window passes.
    """
    try:
        until = float(settings().get("kaggle_cool_until") or 0)
    except (TypeError, ValueError):
        until = 0.0
    return max(0, int(until - time.time()))


def kaggle_cool_set(minutes: float) -> int:
    with STORE_LOCK:
        STORE["settings"]["kaggle_cool_until"] = (
            int(time.time() + minutes * 60) if minutes > 0 else 0)
    store_save()
    return kaggle_cool()


_LANES_CACHE: dict = {}


def kaggle_status_ref(ref: str, ttl: int = 45):
    """Kernel status for an arbitrary ref, not just the primary."""
    if ref == kaggle_ref():
        return kaggle_status(ttl)
    key = "ref:" + ref
    hit = _KAG.get(key) or {}
    if hit.get("data") is not None and time.time() - hit.get("at", 0) < ttl:
        return hit.get("code"), hit.get("data")
    owner, slug = ref.split("/", 1)
    code, data = kaggle_call("GetKernelSessionStatus",
                             {"user_name": owner, "kernel_slug": slug})
    if code == 200:
        payload = dict(data) if isinstance(data, dict) else {}
        payload["status"] = kaggle_state(data)
        payload.setdefault("raw", data)
    else:
        payload = data
    if code in (403, 404):
        # A deleted kernel answers 403 "Permission 'kernels.get' was denied",
        # not 404 — the slug is gone, the key is fine. MISSING is the
        # difference between "re-push it" and "the credential is broken".
        payload = {"status": "MISSING"}
    if code in (200, 403, 404):
        _KAG[key] = {"at": time.time(), "code": code, "data": payload}
    return code, payload


def node_live_slot() -> tuple[str, str]:
    """(ref, status) for the slot that is RUNNING, or the primary if none is."""
    slots = node_slots()
    for ref in slots:
        _code, state = kaggle_status_ref(ref, ttl=20)
        if str(state).upper() == "RUNNING":
            return ref, "RUNNING"
    _code, state = kaggle_status_ref(slots[0], ttl=20)
    return slots[0], str(state)


def kaggle_ref() -> str:
    return settings().get("kaggle_ref") or KAGGLE_REF


def kaggle_ref_b() -> str:
    """The standby notebook, or "" when none is configured.

    There is deliberately no derived default. Inventing `owner/slug-b` would
    make the panel poll, and eventually push, a notebook nobody created — a
    save against a slug that does not exist still costs a scheduler slot, and
    an A/B pair that is half real is worse than no pair at all. Until an
    operator names the standby, the single-slot watchdog stays in charge.
    """
    return str(settings().get("kaggle_ref_b") or "").strip()


def session_ab() -> dict:
    """The A/B ledger, repaired in place against the current refs."""
    st = sessions.ensure(STORE, kaggle_ref(), kaggle_ref_b())
    a_ref = str((st.get("slots") or {}).get("a", {}).get("ref") or "")
    b_ref = str((st.get("slots") or {}).get("b", {}).get("ref") or "")
    st["configured"] = bool(a_ref and b_ref)
    st["effective"] = bool(st.get("enabled", True)) and st["configured"]
    return st


def session_ab_save() -> None:
    store_save(True)


_SESSION_ENRICH = {"at": 0.0, "uptime": 0}


def session_ab_summary() -> dict:
    """The A/B ledger, with Session A's real state filled in when known.

    Until a standby is configured the supervisor never polls Kaggle, so the
    active slot would sit at UNKNOWN on the dashboard while the notebook is
    plainly running. Ask Kaggle once a minute (its own cache bounds this) and
    take the runtime age from the node's uptime, which is the only honest
    measurement of how long this machine has been up.
    """
    st = session_ab()
    row = (st.get("slots") or {}).get("a") or {}
    ref = str(row.get("ref") or "")
    if ref:
        # Ask every time (the Kaggle helper caches for 45 s). Only asking when
        # the ledger said UNKNOWN froze the first RUNNING answer forever: the
        # dashboard kept claiming a live notebook hours after Kaggle had
        # ended it. The node's own check-ins decide `live`; this decides what
        # Kaggle thinks, and the two are shown separately.
        try:
            _code, data = kaggle_status_ref(ref, ttl=45)
            status = data.get("status") if isinstance(data, dict) else data
            version = data.get("versionNumber") if isinstance(data, dict) else 0
            if status and str(status).upper() not in ("?",):
                sessions.mark_status(st, "a", str(status), "", version or 0)
        except Exception:
            pass
    now = time.time()
    if ref and not row.get("started") and now - _SESSION_ENRICH["at"] > 30:
        try:
            code, health = node_forward("/health", timeout=6)
            if code == 200 and isinstance(health, dict) and health.get("uptime_s"):
                _SESSION_ENRICH["at"] = now
                _SESSION_ENRICH["uptime"] = int(health["uptime_s"])
        except Exception:
            pass
    if ref and not row.get("started") and _SESSION_ENRICH["uptime"]:
        started = int(now) - int(_SESSION_ENRICH["uptime"])
        row["started"] = started
        row["stop_at"] = started + int(st.get("session_max_s") or 43200)
    out = sessions.summary(st)
    # Which slot is actually checking in? The ledger says which slot *should*
    # be active; the node's own check-in says which notebook is really alive.
    # The switch is only confirmed when those two agree.
    sessions_map = NODE.get("_sessions") or {}
    rows = []
    for item in sessions_map.values():
        if not isinstance(item, dict):
            continue
        rows.append({
            "ref": str(item.get("ref") or ""),
            "role": str(item.get("role") or ""),
            "host": str(item.get("host") or ""),
            "at": int(item.get("at") or 0),
            "started": int(item.get("started") or 0),
            "url": str(item.get("url") or ""),
        })
    rows.sort(key=lambda r: r.get("at") or 0, reverse=True)
    current = sessions_map.get(NODE.get("url") or "") or {}
    active_name = out.get("active") or "a"
    active_ref = str(((out.get("slots") or {}).get(active_name) or {}).get("ref") or "")
    node_ref = str(current.get("ref") or "")
    out["node_sessions"] = rows[:8]
    out["node_ref"] = node_ref
    out["node_role"] = str(current.get("role") or "")
    out["active_ref"] = active_ref
    out["node_match"] = bool(node_ref and active_ref and node_ref == active_ref)
    out["node_last_at"] = int(NODE.get("last_seen") or NODE.get("at") or 0)
    return out


def session_ab_slot(ref: str) -> str:
    return sessions.slot_for_ref(session_ab(), ref)


def kaggle_state(payload) -> str:
    """Normalise whatever Kaggle answered into one uppercase word.

    The v1 status endpoint omits the enum when its value is the zero value,
    which is QUEUED. Reading that empty object as the string "None" made the
    watchdog blind: a queued run that never started was neither dead nor a
    zombie, so nothing ever pushed a replacement. The same endpoint also
    returns enum names like `KernelWorkerStatus.RUNNING` on some responses.
    """
    if isinstance(payload, dict):
        raw = payload.get("status") or payload.get("state") or ""
    else:
        raw = payload or ""
    text = str(raw).strip()
    if not text or text.lower() in ("none", "null", "empty"):
        return "QUEUED"
    text = text.rsplit(".", 1)[-1]
    return text.upper() or "QUEUED"


def kaggle_status(ttl: int = 45):
    """Kernel status, cached.

    The dashboard polls every 30 s and /state calls this too. Kaggle rate
    limits the API, so a short cache is the difference between a healthy
    panel and a 429 loop.
    """
    if _KAG["data"] is not None and time.time() - _KAG["at"] < ttl:
        return _KAG["code"], _KAG["data"]
    ref = kaggle_ref()
    owner, slug = ref.split("/", 1)
    code, data = kaggle_call("GetKernelSessionStatus",
                             {"user_name": owner, "kernel_slug": slug})
    if code == 200:
        payload = dict(data) if isinstance(data, dict) else {}
        payload["status"] = kaggle_state(data)
        payload.setdefault("raw", data)
    else:
        payload = data
    if code in (403, 404):
        payload = {"status": "MISSING"}
    if code in (200, 403, 404):
        _KAG.update({"at": time.time(), "code": code, "data": payload})
    return code, payload


def notebook_text(ref: str = "", role: str = "primary") -> str:
    rnd = os.path.join(HERE, "nbrender.py")
    if os.path.exists(rnd) and KAGGLE_KEY:
        import importlib.util
        spec = importlib.util.spec_from_file_location("nbrender", rnd)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.render(ref or kaggle_ref(), role,
                          bool(settings().get("node_sync", True)),
                          bool(settings().get("node_tunnel", True)))
    path = os.path.join(HERE, "nb.ipynb")
    return open(path).read() if os.path.exists(path) else ""


def kaggle_push(ref: str = "", force: bool = False, role: str = "primary"):
    """Save and run one notebook slot.

    A push is a save, and Kaggle answers a save with a cancel against the
    previous run. That is why this refuses to push while the target notebook is
    RUNNING: the only thing a second save can do to a live session is kill it.
    `force` is for a human who has decided the session is a zombie; the
    watchdog never sets it. Every push, forced or not, starts the cooldown.
    """
    cool = kaggle_cool()
    if cool and not force:
        return 429, {"error": f"kaggle cooling down, {cool}s left",
                     "cool_until": int(settings().get("kaggle_cool_until") or 0)}
    ref = (ref or kaggle_ref()).strip()
    if ref not in node_slots():
        return 400, {"error": "unknown notebook slot", "ref": ref,
                     "slots": node_slots()}
    if not force:
        _c, state = kaggle_status_ref(ref, ttl=5)
        st = str((state or {}).get("status") if isinstance(state, dict) else state)
        if st.upper() == "RUNNING":
            return 409, {"error": "already running", "ref": ref, "status": st}
    if role not in ("primary", "standby", "active"):
        role = "standby" if ref != kaggle_ref() else "primary"
    text = notebook_text(ref, role)
    if not text:
        return 0, {"error": "notebook template missing from image"}
    owner, slug = ref.split("/", 1)
    body = {
        "slug": ref, "newTitle": slug, "text": text,
        "language": "python", "kernelType": "notebook", "isPrivate": True,
        "enableGpu": False, "enableTpu": False, "enableInternet": True,
        "datasetDataSources": [], "competitionDataSources": [],
        "kernelDataSources": [], "modelDataSources": [], "categoryIds": [],
        "kernelExecutionType": "SAVE_AND_RUN_ALL",
    }
    code, data = kaggle_call("SaveKernel", body)
    if code == 200 and not data.get("error"):
        NODE["_last_push"] = time.time()
        with STORE_LOCK:
            STORE["settings"]["kaggle_push_at"] = int(time.time())
        kaggle_cool_set(KAGGLE_COOL_MIN)
        log(f"kaggle push v{data.get('versionNumber')} → {ref} · "
            f"cool {KAGGLE_COOL_MIN}m")
        # keep the repo copy in sync so the node's self-renewal relays the
        # current notebook instead of the one it booted from
        if role == "primary" and text != (gh_file("notebook/nb.ipynb")[1] or ""):
            try:
                gh_write("notebook/nb.ipynb", text, "node: rendered notebook")
            except Exception:
                pass
    elif data.get("error"):
        log(f"kaggle push refused: {data['error']}", "WARN")
    return code, data


# ---------------------------------------------------------------- render

def render_call(path: str, method: str = "GET", body=None):
    if not RENDER_KEY:
        return 0, {"error": "RENDER_KEY not set"}
    return http_json("https://api.render.com/v1" + path, method, body,
                     {"Authorization": "Bearer " + RENDER_KEY})


def render_suspend(name: str, suspend: bool):
    sid = RENDER_SERVICES.get(name)
    if not sid:
        return 0, {"error": f"unknown service {name}"}
    path = f"/services/{sid}/" + ("suspend" if suspend else "resume")
    code, data = render_call(path, "POST", {})
    log(f"render {name} {'suspend' if suspend else 'resume'} → {code}",
        "INFO" if code in (200, 202) else "WARN")
    return code, data


def deployments(ttl: int = 60) -> list:
    if _DEPLOYS["rows"] and time.time() - _DEPLOYS["at"] < ttl:
        return list(_DEPLOYS["rows"])
    out = []
    for name, sid in RENDER_SERVICES.items():
        code, data = render_call(f"/services/{sid}/deploys?limit=5")
        if code != 200 or not isinstance(data, list):
            continue
        for item in data:
            d = item.get("deploy", item)
            out.append({
                "project": name,
                "environment": "production",
                "commit": (d.get("commit") or {}).get("id", "")[:7] or "—",
                "status": d.get("status", "unknown"),
                "when": d.get("finishedAt") or d.get("createdAt") or "",
                "id": d.get("id", ""),
            })
    out.sort(key=lambda x: x["when"] or "", reverse=True)
    out = out[:20]
    _DEPLOYS.update({"at": time.time(), "rows": out})
    return out


def about() -> dict:
    import platform as _pl
    code, data = kaggle_status()
    sysd = system_facts()
    return {
        "panel": {
            "name": "𝐑ᴜɴ 𝐖ᴀʏ", "version": PANEL_VERSION,
            "commit": (os.environ.get("RENDER_GIT_COMMIT") or "local")[:7],
            "branch": os.environ.get("RENDER_GIT_BRANCH") or "main",
            "started": int(START), "uptime_s": int(time.time() - START),
            "endpoints": len(ENDPOINTS_SPEC),
            "standby": STANDBY,
        },
        "host": {
            "platform": _pl.platform(), "machine": _pl.machine(),
            "python": _pl.python_version(),
            "cpus": os.cpu_count() or 0,
            "pid": os.getpid(),
        },
        "render": {
            "service": os.environ.get("RENDER_SERVICE_NAME") or "local",
            "service_id": os.environ.get("RENDER_SERVICE_ID") or "",
            "instance": (os.environ.get("RENDER_INSTANCE_ID") or "")[:18],
            "region": os.environ.get("RENDER_REGION") or "",
            "external_url": SELF_URL,
        },
        "features": {
            "project_health": bool(PROJECTS and hasattr(PROJECTS, "health")),
            "interpreter_picker": True,
            "deps_diff": True,
            "scheduled_actions": True,
            "runtime_log_tail": True,
            "device_sessions": True,
            "restart_budget": True,
            "stalled_status": True,
            "exec_2fa": bool(settings().get("totp_secret")),
        },
        "limits": {
            "cpu_cores": 0.15, "memory_mib": 512,
            "instance_hours_per_month": 750, "sleep_after_idle_s": 900,
            "upload_json_mb": UPLOAD_HTTP_MAX // (1024 * 1024),
            "upload_staged_gb": UPLOAD_FILE_MAX // (1024 ** 3), "persist_file_mb": 20,
        },
        "now": {
            "cpu_pct": sysd.get("cpu_pct"), "mem_pct": (sysd.get("memory") or {}).get("pct"),
            "disk_pct": (sysd.get("disk") or {}).get("pct"),
            "load1": (sysd.get("load") or {}).get("1"),
            "projects": len(project_list()),
            "managed": len(managed_rows()),
            "keys": len(key_list()),
        },
        "node": {
            "url": NODE.get("url") or "", "host": NODE.get("host") or "",
            "at": NODE.get("at") or 0,
            "mode": NODE.get("mode") or "tunnel",
            "lane": NODE.get("lane") or "",
            "kaggle": (data.get("status") if isinstance(data, dict) else str(data))[:40]
                      if code == 200 else "unknown",
            "ref": kaggle_ref(),
        },
        "repo": {"name": GH_REPO, "private": True},
    }


def files() -> list:
    if not GH_PAT:
        return []
    code, data = http_json(f"https://api.github.com/repos/{GH_REPO}/git/trees/main?recursive=1",
                           headers={"Authorization": "Bearer " + GH_PAT}, timeout=40)
    if code != 200 or "tree" not in data:
        return []
    return [{"path": t["path"], "type": t["type"],
             "size": t.get("size", 0)} for t in data["tree"]][:200]


# ---------------------------------------------------------------- projects

def default_projects() -> list:
    return [
        {"id": "kaggle-node", "name": "Run Way Node", "type": "Worker",
         "region": "kaggle / eu", "url": "", "note": kaggle_ref(),
         "runtime": "external", "status": "RUNNING", "managed": False},
        {"id": "nexora-cloud", "name": "Run Way Cloud", "type": "Website",
         "region": "render / oregon", "url": SELF_URL, "note": "control plane",
         "runtime": "external", "status": "RUNNING", "managed": False},
    ]


_PROJECT_CACHE_SAVE = {"at": 0.0}


def managed_rows() -> list:
    """The node's project rows, or an empty list when no lane answers.

    Every read path must survive a dead tunnel. `RemoteProjects.list()` raises
    `ValueError("no routable lane")` while the node is away, and an unguarded
    call inside `/api/v1/state` turned the whole dashboard into a 502.
    """
    if not PROJECTS:
        return []
    try:
        rows = PROJECTS.list() or []
    except Exception as e:
        _fault("managed list", str(e))
        return []
    _fault("managed list")
    return rows


def project_list() -> list:
    base = default_projects()
    if PROJECTS:
        try:
            rows = PROJECTS.list()
        except Exception:
            rows = []
        now = time.time()
        answered = int(NODE.get("answered_at") or 0)
        # `RemoteProjects.list()` returns [] for both "no projects" and "node
        # did not answer". The panel must tell those apart: an empty live node
        # is the truth, while an offline node should show the last known rows
        # marked stale instead of making every project vanish from the UI.
        fresh = bool(rows) or (answered and now - answered < 600)
        cache = STORE.get("project_cache") if isinstance(STORE.get("project_cache"), dict) else {}
        if fresh:
            clean = [{k: v for k, v in r.items() if k != "stale"} for r in rows]
            if clean != (cache.get("rows") or []) and now - _PROJECT_CACHE_SAVE["at"] > 30:
                with STORE_LOCK:
                    STORE["project_cache"] = {"at": int(now), "rows": clean}
                _PROJECT_CACHE_SAVE["at"] = now
                store_save()
        else:
            # First boot after this cache existed, or a cache that was never
            # written: the node's own durable store in the state repo still
            # has the project records. Read it once instead of showing an
            # offline panel with none of the operator's projects.
            if not (cache.get("rows") or []) and now - _PROJECT_CACHE_SAVE.get("gh_at", 0) > 300:
                _PROJECT_CACHE_SAVE["gh_at"] = now
                _sha, text = gh_file("data/node-store.json")
                if text:
                    try:
                        saved = json.loads(text).get("projects") or []
                    except Exception:
                        saved = []
                    saved = [r for r in saved if isinstance(r, dict)]
                    if saved:
                        cache = {"at": int(now), "rows": saved}
                        with STORE_LOCK:
                            STORE["project_cache"] = cache
                        store_save()
            rows = [dict(r, stale=True) for r in (cache.get("rows") or [])]
        for p in rows:
            runtime = str(p.get("runtime") or "worker")
            p["runtime"] = runtime
            p["type"] = runtime.capitalize()
            p["managed"] = True
            p.setdefault("stale", False)
            # Cached rows come from the node's durable store, which keeps the
            # configuration but not the last process verdict. Saying STOPPED
            # is honest for a record whose process the panel cannot see.
            p.setdefault("status", "EMPTY" if runtime == "static" else "STOPPED")
            p.setdefault("entry", p.get("entry") or "main.py")
            base.append(p)
    st_code, st = kaggle_status()
    node_live = False
    if st != "RUNNING" and node_base():
        # Kaggle reports the kernel, not the process. A kernel that was
        # replaced (or deleted) can report NOT_FOUND while the tunnel and the
        # agent are still up and serving. The node's own health is the truth
        # about whether the node is reachable.
        try:
            code, _ = node_forward("/health", timeout=8)
            node_live = code == 200
        except Exception:
            node_live = False
    for p in base:
        if p["id"] == "kaggle-node":
            p["name"] = kaggle_ref().split("/", 1)[-1]
            if st == "RUNNING":
                p["status"] = "RUNNING"
            elif node_live:
                p["status"] = "RUNNING"
                st = "RUNNING (node verified)"
            else:
                p["status"] = "IDLE" if st_code == 200 else "ERROR"
            p["url"] = NODE.get("url") or ""
            p["meta"] = {"session": st, "user": NODE.get("user"), "pass": NODE.get("pass")}
        elif p["id"] == "nexora-cloud":
            p["status"] = "RUNNING"
    return base


# ---------------------------------------------------------------- keys

def key_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def mint_key(label: str, scope: str = "master") -> dict:
    """Mint a key. `website` can control this panel; `master` is full admin.

    The prefix is part of the contract, not decoration: a client can tell a
    website key from an admin key without calling the panel, and the request
    gate can refuse the dangerous routes before any handler runs.
    """
    scope = "website" if str(scope or "").lower() == "website" else "master"
    raw = ("ws_" if scope == "website" else "nx_") + secrets.token_urlsafe(24)
    rec = {"id": secrets.token_hex(4), "label": label or scope,
           "scope": scope, "hash": key_hash(raw), "created": int(time.time()),
           "last_used": None, "uses": 0}
    with STORE_LOCK:
        STORE["keys"].append(rec)
    store_save(force=True)
    log(f"key minted: {rec['label']} ({rec['id']}) scope {scope}")
    return {"id": rec["id"], "label": rec["label"], "scope": scope, "key": raw}


def key_check(raw: str) -> bool:
    h = key_hash(raw)
    with STORE_LOCK:
        for k in STORE["keys"]:
            if hmac.compare_digest(k["hash"], h):
                k["last_used"] = int(time.time())
                k["uses"] = int(k.get("uses", 0)) + 1
                return True
    return False


def key_list() -> list:
    with STORE_LOCK:
        out = []
        for k in STORE["keys"]:
            scope = k.get("scope") or "master"
            out.append({"id": k["id"], "label": k["label"],
                        "scope": scope,
                        "created": k["created"],
                        "last_used": k.get("last_used"),
                        "uses": k.get("uses", 0),
                        "masked": ("ws_" if scope == "website" else "nx_")
                                  + "•" * 20})
        return out


# ---------------------------------------------------------------- stats

_NTFY_CACHE = {"at": 0.0, "value": None}


def ntfy_latest(ttl: int = 60):
    # This is an outbound poll to ntfy.sh. It used to run inside /state on
    # every load, adding a full internet round-trip to the dashboard. The
    # link it returns changes rarely, so poll at most once a minute.
    now = time.time()
    if _NTFY_CACHE["at"] and now - _NTFY_CACHE["at"] < ttl:
        return _NTFY_CACHE["value"]
    code, data = http_json(
        f"https://ntfy.sh/{settings().get('ntfy_topic', NTFY_TOPIC)}/json?poll=1&since=2h",
        timeout=15)
    if code != 200:
        _NTFY_CACHE.update({"at": now, "value": None})
        return None
    items = data if isinstance(data, list) else []
    if isinstance(data, dict):
        items = [data]
    for item in reversed(items):
        msg = (item.get("message") or "").strip()
        if msg.startswith("URL ") or msg.startswith("LINK "):
            _NTFY_CACHE.update({"at": now, "value": msg})
            return msg
    _NTFY_CACHE.update({"at": now, "value": None})
    return None


_DIR_CACHE = {"at": 0.0, "path": "", "bytes": 0}


def dir_bytes(path: str, ttl: int = 30) -> int:
    # /tmp is walked on every /state. A cold walk of a real upload directory
    # was taking seconds and turning the dashboard into a spinner. The number
    # only feeds a stat card, so a 30 s cache is exact enough and cheap.
    now = time.time()
    if (_DIR_CACHE["path"] == path and _DIR_CACHE["at"]
            and now - _DIR_CACHE["at"] < ttl):
        return _DIR_CACHE["bytes"]
    total = 0
    for root, _d, fs in os.walk(path):
        for f in fs:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    _DIR_CACHE.update({"at": now, "path": path, "bytes": total})
    return total


def stats() -> dict:
    code, data = kaggle_status()
    deps = deployments()
    sample = monitor.sample()
    return {
        "uptime_s": int(time.time() - START),
        "logs_held": len(LOGS),
        "log_cap": LOG_CAP,
        "tmp_bytes": dir_bytes(TMPDIR),
        "disk_free": shutil.disk_usage("/").free,
        "kaggle_status": data if code == 200 else None,
        "kaggle_code": code,
        "link": NODE.get("url") or ntfy_latest(),
        "node_user": NODE.get("user"),
        "node_pass": NODE.get("pass"),
        "projects": len(project_list()),
        "managed": len(managed_rows()),
        "running": len([p for p in managed_rows() if p.get("status") == "RUNNING"]),
        "deployments": len(deps),
        "keys": len(key_list()),
        "endpoints": len(ENDPOINTS_SPEC),
        "repo": GH_REPO,
        "python": "%d.%d.%d" % __import__("sys").version_info[:3],
        "cpu_pct": sample["cpu_pct"],
        "mem_pct": sample["mem_pct"],
        "disk_pct": sample["disk_pct"],
    }


# ---------------------------------------------------------------- housekeeping

def cleanup() -> dict:
    removed, freed = 0, 0
    cutoff = time.time() - 3600
    for root, _d, fs in os.walk(TMPDIR):
        for f in fs:
            p = os.path.join(root, f)
            if os.path.abspath(p) == LOCAL_STORE:
                continue
            try:
                st = os.stat(p)
                if st.st_mtime < cutoff:
                    freed += st.st_size
                    os.remove(p)
                    removed += 1
            except OSError:
                pass
    with LOGS_LOCK:
        before = len(LOGS)
        while len(LOGS) > LOG_CAP // 2:
            LOGS.popleft()
        trimmed = before - len(LOGS)
    # Staged uploads that were started and abandoned hold their chunks in RAM
    # until the process restarts. Drop anything older than two hours.
    with UPLOADS_LOCK:
        stale = [k for k, v in UPLOADS.items()
                 if time.time() - float(v.get("at") or 0) > 7200]
        for k in stale:
            UPLOADS.pop(k, None)
    # The node has its own temp tree: staged upload parts and bytecode from
    # every run. Clear the old ones so a long-lived session does not fill disk.
    node_clean = 0
    if NODE.get("url"):
        try:
            out = node_exec(
                "find /root/nexora-projects -type d -name .nexora-tmp -mmin +120 "
                "-exec rm -rf {} + 2>/dev/null; "
                "find /root/nexora-projects -type d -name __pycache__ -mmin +720 "
                "-exec rm -rf {} + 2>/dev/null; echo ok", timeout=60)
            node_clean = 1 if "ok" in (out.get("out") or "") else 0
        except Exception:
            node_clean = 0
    tmp_now = dir_bytes(TMPDIR)
    LAST_CLEAN.update({"at": int(time.time()), "files": removed, "bytes": freed,
                       "log_lines": trimmed, "uploads": len(stale),
                       "node": node_clean, "tmp_bytes": tmp_now})
    log(f"cleanup: {removed} files, {freed} bytes, {trimmed} log lines, "
        f"{len(stale)} stale uploads")
    return {"files": removed, "bytes": freed, "log_lines": trimmed,
            "uploads": len(stale), "node": node_clean, "tmp_bytes": tmp_now}


def device_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def device_mint(ua: str = "") -> str:
    token = "dv_" + secrets.token_urlsafe(32)
    with STORE_LOCK:
        rows = dict(STORE["settings"].get("devices") or {})
        rows[device_hash(token)] = {"at": int(time.time()), "last": int(time.time()),
                                    "ua": ua[:120]}
        STORE["settings"]["devices"] = rows
    store_save()
    return token


def device_check(token: str) -> bool:
    if not token or not token.startswith("dv_"):
        return False
    key = device_hash(token)
    with STORE_LOCK:
        rows = dict(STORE["settings"].get("devices") or {})
        rec = rows.get(key)
        if not rec:
            return False
        if time.time() - float(rec.get("at") or 0) > DEVICE_TTL:
            rows.pop(key, None)
            STORE["settings"]["devices"] = rows
            return False
        rec["last"] = int(time.time())
        rows[key] = rec
        STORE["settings"]["devices"] = rows
    store_save()
    return True


def device_rows() -> list:
    now = time.time()
    with STORE_LOCK:
        rows = dict(STORE["settings"].get("devices") or {})
    out = []
    for key, rec in rows.items():
        out.append({"id": key[:12], "at": rec.get("at"), "last": rec.get("last"),
                    "ua": rec.get("ua", ""),
                    "expires_in": max(0, int(DEVICE_TTL - (now - float(rec.get("at") or now))))})
    return sorted(out, key=lambda r: r.get("last") or 0, reverse=True)


def device_revoke(prefix: str = "", all_devices: bool = False) -> int:
    with STORE_LOCK:
        rows = dict(STORE["settings"].get("devices") or {})
        if all_devices:
            gone = len(rows)
            STORE["settings"]["devices"] = {}
        else:
            keep = {k: v for k, v in rows.items() if not k.startswith(prefix)}
            gone = len(rows) - len(keep)
            STORE["settings"]["devices"] = keep
    store_save()
    return gone


def session_valid(token: str) -> bool:
    """A cookie is valid only while it is in the table and inside its TTL."""
    with SESSIONS_LOCK:
        rec = SESSIONS.get(token)
        if not rec:
            return False
        if time.time() - float(rec.get("at") or 0) > SESSION_TTL:
            SESSIONS.pop(token, None)
            return False
        rec["last"] = time.time()
        return True


def sweep_sessions() -> int:
    cutoff = time.time() - SESSION_TTL
    with SESSIONS_LOCK:
        dead = [v for v, r in SESSIONS.items() if float(r.get("at") or 0) < cutoff]
        for v in dead:
            SESSIONS.pop(v, None)
        return len(dead)


def session_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:10]


def session_rows(current_token: str = "") -> list:
    now = time.time()
    with SESSIONS_LOCK:
        rows = []
        for token, rec in SESSIONS.items():
            rows.append({"id": session_id(token),
                         "ip": rec.get("ip") or "",
                         "at": int(float(rec.get("at") or 0)),
                         "last": int(float(rec.get("last") or rec.get("at") or 0)),
                         "age_s": int(now - float(rec.get("at") or now)),
                         "expires_in": max(0, int(SESSION_TTL - (now - float(rec.get("at") or now)))),
                         "ua": str(rec.get("ua") or "")[:160],
                         "current": bool(current_token and token == current_token)})
    rows.sort(key=lambda r: r["last"], reverse=True)
    return rows


def session_revoke(sid: str, keep_current: str = "", others: bool = False) -> int:
    gone = 0
    with SESSIONS_LOCK:
        for token in list(SESSIONS):
            if others and token == keep_current:
                continue
            if others or session_id(token) == sid:
                SESSIONS.pop(token, None)
                gone += 1
    return gone


def cleaner_loop():
    while True:
        time.sleep(int(settings().get("cleanup_seconds", 300)))
        try:
            gone = sweep_sessions()
            if gone:
                log(f"sessions: dropped {gone} expired")
            cleanup()
        except Exception as e:
            log(f"cleanup failed: {e}", "ERROR")


def pinger_loop():
    while True:
        time.sleep(240)
        if not is_leader():
            continue
        target = SELF_URL or f"http://127.0.0.1:{PORT}"
        t0 = time.time()
        code, _ = http_json(target + "/api/v1/health", timeout=20)
        log(f"ping {target} → {code} in {int((time.time() - t0) * 1000)}ms",
            "INFO" if code == 200 else "WARN")
        kc, ks = kaggle_status()
        if kc == 200:
            log(f"node session {ks}")
        else:
            log(f"node status error {kc}", "WARN")



# ---------------------------------------------------------------- backends

def backends() -> list:
    """Every machine the panel talks to, with the truth about it."""
    ref = kaggle_ref()
    kc, ks = kaggle_status()
    rows = [{
        "id": "kaggle-node", "name": "Run Way Node", "kind": "compute",
        "endpoint": ref, "state": ks if kc == 200 else "unreachable",
        "detail": f"session {ks}" if kc == 200 else f"http {kc}",
        "checked": int(time.time()),
        "url": NODE.get("url") or "",
    }, {
        "id": "nexora-cloud", "name": "Run Way Cloud", "kind": "control",
        "endpoint": SELF_URL or f"127.0.0.1:{PORT}", "state": "running",
        "detail": f"pid {os.getpid()} · up {int(time.time() - START)}s",
        "checked": int(time.time()), "url": SELF_URL,
    }]
    for name, sid in RENDER_SERVICES.items():
        if name == "nexora-cloud":
            continue
        code, data = render_call(f"/services/{sid}")
        if code == 200 and isinstance(data, dict):
            svc = data.get("service", data)
            rows.append({
                "id": name, "name": svc.get("name", name), "kind": "render",
                "endpoint": sid,
                "state": svc.get("suspended", "unknown"),
                "detail": f"{(svc.get('serviceDetails') or {}).get('plan', '?')} · "
                          f"{(svc.get('serviceDetails') or {}).get('region', '?')}",
                "checked": int(time.time()),
                "url": (svc.get("serviceDetails") or {}).get("url", ""),
            })
        else:
            rows.append({"id": name, "name": name, "kind": "render",
                         "endpoint": sid, "state": "error",
                         "detail": f"http {code}", "checked": int(time.time()),
                         "url": ""})
    return rows


def notify(message: str, title: str = "Run Way", priority: str = "default"):
    topic = settings().get("ntfy_topic") or NTFY_TOPIC
    if not message:
        return 0, {"error": "message required"}
    req = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=message.encode(),
        headers={"Title": title, "Priority": priority, "Tags": "robot"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            log(f"notify sent: {title}")
            return r.status, {"ok": True, "topic": topic}
    except Exception as e:
        log(f"notify failed: {e}", "WARN")
        return 0, {"error": str(e)}


# ---------------------------------------------------------------- handler

BOOTSTRAP = {}
BOOTSTRAP_LOCK = threading.Lock()

# A host we cannot dial into still has to be able to say where it is. The
# handoff beats once per step; the panel keeps the last line per lane so a
# person who pasted a script and walked away can be told when it finished.
BOOT_PROGRESS = {}
BOOT_PROGRESS_LOCK = threading.Lock()
BOOT_PROGRESS_TTL = 3600


def boot_progress_put(lane: str, step: str, msg: str) -> None:
    lane = (lane or "node").strip()[:40] or "node"
    now = time.time()
    with BOOT_PROGRESS_LOCK:
        for k in [k for k, v in BOOT_PROGRESS.items()
                  if now - v["at"] > BOOT_PROGRESS_TTL]:
            BOOT_PROGRESS.pop(k, None)
        prev = BOOT_PROGRESS.get(lane) or {}
        hist = list(prev.get("steps") or [])
        hist.append({"step": str(step)[:32], "msg": str(msg)[:200],
                     "at": int(now)})
        BOOT_PROGRESS[lane] = {"lane": lane, "step": str(step)[:32],
                               "msg": str(msg)[:200], "at": int(now),
                               "steps": hist[-12:]}


def boot_progress_rows():
    now = time.time()
    with BOOT_PROGRESS_LOCK:
        rows = [dict(v, age_s=int(now - v["at"])) for v in BOOT_PROGRESS.values()]
    return sorted(rows, key=lambda r: r["at"])


def bootstrap_mint(ttl: int = 900, lane: str = "node") -> str:
    """A single-use, short-lived handoff for a host with no agent on it.

    The code is worth nothing after one read and nothing after an hour. The
    node token and the PAT are baked into the script at fetch time, not at
    mint time, so the code itself carries no secret.
    """
    code = secrets.token_urlsafe(24)
    lane = (lane or "node").strip().lower()[:24] or "node"
    with BOOTSTRAP_LOCK:
        cutoff = time.time() - 3600
        for k in [k for k, v in BOOTSTRAP.items() if v["expires"] < cutoff]:
            BOOTSTRAP.pop(k, None)
        BOOTSTRAP[code] = {
            "expires": time.time() + ttl,
            "payload": {
                "node_token": NODE_TOKEN,
                "repo": BOOTSTRAP_REPO,
                "pat": GH_PAT,
                "panel": SELF_URL,
                "ntfy": NTFY_TOPIC,
                "lane": lane,
            },
        }
    return code


BOOTSTRAP_TEMPLATE = r"""#!/bin/bash
# Nexora lane bootstrap — one paste, then the host re-arms itself.
#   base probe -> runner -> lane up -> env + on-start hook -> deps -> routers
set -u

PANEL='__PANEL__'
NODE_TOKEN='__TOKEN__'
GH_PAT='__PAT__'
LANE='__LANE__'
REPO='__REPO__'

# Every step is also a beat to the panel, so a host nobody can dial into can
# still be watched from outside. Best effort: a dead network never stops it.
beat() {
  curl -s -m 5 -X POST \
    -H 'Content-Type: application/json' \
    -H "X-Panel-Token: $NODE_TOKEN" \
    --data "{\"lane\":\"$LANE\",\"step\":\"$1\",\"msg\":\"$2\"}" \
    "$PANEL/api/v1/node/progress" >/dev/null 2>&1 || true
}
say() { echo "[$1] $2"; beat "$1" "$2"; }

# The host picks its own writable directory, and it prefers one that survives a
# restart. /tmp is writable everywhere and keeps nothing; the teamspace mount
# is the one a studio restores from.
pick_base() {
  for d in "${NEXORA_HOME:-}" "$HOME" /root /teamspace/studios/this_studio \
           /workspace /content /tmp /var/tmp /home/*; do
    [ -n "$d" ] || continue
    [ -d "$d" ] || continue
    if mkdir -p "$d/.nxprobe" 2>/dev/null; then
      rmdir "$d/.nxprobe" 2>/dev/null
      echo "$d"
      return 0
    fi
  done
  return 1
}

BASE=$(pick_base) || { say fail "no writable directory on this host"; exit 1; }
say 1 "base $BASE"

# Two repos, two jobs: this script comes from the handoff repo, agent.py lives
# in the state repo. AGENT_REPO is what the runner clones; REPO stays the
# handoff's own target.
export PANEL NODE_TOKEN GH_PAT
export AGENT_REPO='YOURNAME/nexora-panel'
export NODE_LANE="$LANE"
export NODE_ID="$LANE"
export NODE_ROOT="$BASE/knode"
# The agent writes projects under its own root; on a GitHub runner /root is
# not writable and the agent died on its first makedirs().
export AGENT_ROOT="$BASE/projects"
export AGENT_BIND='127.0.0.1'
export AGENT_AUTOSTART='0'
export AGENT_PORT='8080'
export TMPDIR="$BASE/tmp"
mkdir -p "$TMPDIR" "$BASE/work" || exit 1

ND="$BASE/nd"
say 2 "fetching runner"
if command -v git >/dev/null 2>&1; then
  rm -rf "$ND"
  git clone -q --depth 1 \
    "https://x-access-token:$GH_PAT@github.com/$REPO.git" "$ND" || ND=""
fi
if [ -z "${ND:-}" ] || [ ! -f "$ND/node_runner.py" ]; then
  say 2b "git unavailable or refused, pulling a tarball"
  rm -rf "$ND"
  mkdir -p "$ND"
  curl -sL -H "Authorization: token $GH_PAT" \
    "https://api.github.com/repos/$REPO/tarball" \
    | tar xz -C "$ND" --strip-components=1 || {
      say fail "could not fetch the runner"; exit 1; }
fi
[ -f "$ND/node_runner.py" ] || { say fail "runner missing"; exit 1; }

PY=python3
command -v python3 >/dev/null 2>&1 || PY=python

say 3 "starting lane $LANE"
if pgrep -f "node_runner.py" >/dev/null 2>&1; then
  say ok "runner already alive, not starting a second"
else
  cd "$ND" || exit 1
  # A notebook runtime reaps the cell's process group when the cell ends.
  # setsid puts the lane in its own session so it outlives the cell.
  if command -v setsid >/dev/null 2>&1; then
    setsid nohup "$PY" node_runner.py > "$BASE/lane.log" 2>&1 &
  else
    nohup "$PY" node_runner.py > "$BASE/lane.log" 2>&1 &
  fi
  sleep 2
  pgrep -f "node_runner.py" 2>/dev/null | head -1 > "$BASE/lane.pid" || true
  [ -s "$BASE/lane.pid" ] || echo "$!" > "$BASE/lane.pid"
fi

say 3b "writing lane.env and the on-start hook"
cat > "$BASE/lane.env" <<ENVEOF
PANEL=$PANEL
NODE_TOKEN=$NODE_TOKEN
GH_PAT=$GH_PAT
NODE_LANE=$LANE
NODE_ID=$LANE
NODE_ROOT=$NODE_ROOT
AGENT_BIND=127.0.0.1
AGENT_AUTOSTART=0
AGENT_PORT=8080
ENVEOF
chmod 600 "$BASE/lane.env" 2>/dev/null

cat > "$BASE/on_start.sh" <<'ONSEOF'
#!/bin/bash
# Re-arms the lane after the host restarts. Written by the Nexora handoff.
B="$(cd "$(dirname "$0")" && pwd)"
[ -f "$B/lane.env" ] || exit 0
set -a
. "$B/lane.env"
set +a
export TMPDIR="$B/tmp"
mkdir -p "$TMPDIR" 2>/dev/null
cd "$B/nd" 2>/dev/null || exit 0
pgrep -f "node_runner.py" >/dev/null 2>&1 && exit 0
P=python3
command -v python3 >/dev/null 2>&1 || P=python
if command -v setsid >/dev/null 2>&1; then
  setsid nohup "$P" node_runner.py > "$B/lane.log" 2>&1 &
else
  nohup "$P" node_runner.py > "$B/lane.log" 2>&1 &
fi
sleep 2
pgrep -f "node_runner.py" 2>/dev/null | head -1 > "$B/lane.pid"
ONSEOF
chmod +x "$BASE/on_start.sh" 2>/dev/null

# Lightning runs .lightning_studio/on_start.sh every time a studio starts.
# Write it wherever the home actually is; a read-only /root just falls through.
for d in "$HOME/.lightning_studio" "/root/.lightning_studio" \
         "$BASE/.lightning_studio"; do
  [ -n "$d" ] || continue
  mkdir -p "$d" 2>/dev/null || continue
  if cp "$BASE/on_start.sh" "$d/on_start.sh" 2>/dev/null; then
    chmod +x "$d/on_start.sh" 2>/dev/null
    say ok "on_start $d/on_start.sh"
    break
  fi
done

say 4 "dependencies (best effort, log $BASE/install.log)"
: > "$BASE/install.log"
pipi() {
  say dep "installing $*"
  "$PY" -m pip install -q --no-input "$@" >>"$BASE/install.log" 2>&1 \
    && { say ok "$*"; return 0; }
  "$PY" -m pip install -q --no-input --break-system-packages "$@" \
    >>"$BASE/install.log" 2>&1 && { say ok "$*"; return 0; }
  say skip "$*"
}
pipi --upgrade pip
pipi llm aider-chat freellmpool
pipi "g4f[api]"
pipi jupyterlab

if command -v node >/dev/null 2>&1; then
  if ! command -v opencode >/dev/null 2>&1; then
    npm install -g opencode-ai >>"$BASE/install.log" 2>&1 \
      && say ok opencode || say skip opencode
  else
    say ok opencode
  fi
fi

say 5 "local routers"
if command -v freellmpool >/dev/null 2>&1; then
  pgrep -f "freellmpool proxy" >/dev/null 2>&1 || {
    nohup freellmpool proxy --port 8081 >"$BASE/freellmpool.log" 2>&1 &
    sleep 3
    say ok "freellmpool :8081"
  }
fi
if command -v g4f >/dev/null 2>&1; then
  pgrep -f "g4f api" >/dev/null 2>&1 || {
    nohup g4f api --port 8080 >"$BASE/g4f.log" 2>&1 &
    sleep 3
    say ok "g4f :8080"
  }
fi

say 6 "jupyter"
if "$PY" -c "import jupyterlab" >/dev/null 2>&1; then
  say ok "jupyterlab installed — open the Jupyter panel in the sidebar"
else
  say warn "jupyterlab not importable; the host's own Jupyter still runs"
fi

cat > "$BASE/status.sh" <<'EOS'
#!/bin/bash
B="$(cd "$(dirname "$0")" && pwd)"
echo "lane pid: $(cat "$B/lane.pid" 2>/dev/null || echo -)"
echo "--- last lane lines ---"
tail -4 "$B/lane.log" 2>/dev/null || echo "no log yet"
EOS
chmod +x "$BASE/status.sh" 2>/dev/null

sleep 8
say done "lane $LANE · base $BASE · status $BASE/status.sh"
echo "--- lane log ---"
tail -6 "$BASE/lane.log" 2>/dev/null || true
"""


def boot_script(lane: str) -> str:
    """The handoff rendered for a lane, no code spent."""
    panel = (SELF_URL or "").rstrip("/")
    return (BOOTSTRAP_TEMPLATE
            .replace("__PANEL__", panel)
            .replace("__TOKEN__", NODE_TOKEN)
            .replace("__PAT__", GH_PAT)
            .replace("__LANE__", (lane or "node").strip().lower()[:24] or "node")
            .replace("__REPO__", BOOTSTRAP_REPO))


def bootstrap_script(code: str) -> str:
    """The handoff as a shell script, for a host with no agent on it yet.

    The code is consumed on first fetch and dies within the hour, so the one
    line a person pastes into a fresh terminal carries nothing worth stealing.
    The token and the PAT are baked in at fetch time, not at mint time, and
    they never leave the machine that runs it.
    """
    payload = bootstrap_take(code)
    if not payload:
        return ""
    panel = (payload.get("panel") or SELF_URL or "").rstrip("/")
    return (BOOTSTRAP_TEMPLATE
            .replace("__PANEL__", panel)
            .replace("__TOKEN__", str(payload.get("node_token") or ""))
            .replace("__PAT__", str(payload.get("pat") or ""))
            .replace("__LANE__", str(payload.get("lane") or "node"))
            .replace("__REPO__", str(payload.get("repo") or BOOTSTRAP_REPO)))


def bootstrap_take(code: str):
    with BOOTSTRAP_LOCK:
        rec = BOOTSTRAP.pop(code, None)
    if not rec:
        return None
    if rec["expires"] < time.time():
        return None
    return rec["payload"]


ENDPOINTS_SPEC = [
    ("GET", "/api/v1/health", "public", "liveness probe"),
    ("GET", "/api/v1/bootstrap/{code}/sh", "public",
     "single-use lane bootstrap script, consumed on first fetch"),
    ("GET", "/api/v1/lanes/{id}/diag", "session",
     "the lane's own view of itself: port, agent pid, last log lines"),
    ("GET", "/api/v1/lanes/{id}/stats", "session",
     "one lane with its channel, its agent health and its link"),
    ("POST", "/api/v1/edge/snapshot", "session",
     "push the panel state to the edge so it can answer while every origin is down"),
    ("POST", "/api/v1/lanes/quarantine", "session",
     "isolate a lane from routing, with a reason and a clock"),
    ("POST", "/api/v1/lanes/restore", "session", "put an isolated lane back"),
    ("POST", "/api/v1/lanes/mute", "session",
     "ignore a host that outlived its lane"),
    ("POST", "/api/v1/lanes/{id}/repair", "session",
     "restart a lane's own agent over the poll channel"),
    ("POST", "/api/v1/lanes/{id}/update", "session",
     "pull the lane's runner tree and re-exec it"),
    ("POST", "/api/v1/lane/handoff", "token",
     "park a job payload where another lane can take it"),
    ("GET", "/api/v1/lane/handoff/{job}", "token",
     "take a parked payload; the taker drops it"),
    ("POST", "/api/v1/node/enroll", "session",
     "a stable lane key and its paste line — does not burn on use"),
    ("GET", "/api/v1/node/enroll", "session", "every enrolled lane key"),
    ("GET", "/api/v1/node/boot/{key}/sh", "public",
     "the handoff for a stable key, served every time the host wakes"),
    ("POST", "/api/v1/node/progress", "token",
     "a bootstrapped host reports the step it is on"),
    ("GET", "/api/v1/node/progress", "session",
     "last reported step per lane, with age"),
    ("POST", "/api/v1/node/bootstrap", "session",
     "mint a one-line paste that turns any host into a lane"),
    ("POST", "/api/v1/auth/login", "public", "password -> session cookie"),
    ("POST", "/api/v1/login", "public", "alias of /api/v1/auth/login"),
    ("GET", "/api/v1/auth/status", "public", "is this browser already carrying a live session"),
    ("POST", "/api/v1/auth/logout", "session", "drop the session"),
    ("GET", "/api/v1/sessions", "session", "signed-in devices"),
    ("POST", "/api/v1/sessions/revoke", "session", "revoke a device or all others"),
    ("GET", "/api/v1/state", "session", "projects, stats, logs, settings in one call"),
    ("GET", "/api/v1/about", "session", "panel, host, render, kaggle facts"),
    ("GET", "/api/v1/docs", "session|key", "machine-readable manual (markdown)"),
    ("GET", "/api/v1/docs/raw", "session|key", "the same manual as text/markdown"),
    ("GET", "/api/v1/system", "session", "cpu, memory, disk, load, uptime, node"),
    ("GET", "/api/v1/endpoints", "session", "this table, machine readable"),
    ("GET", "/api/v1/metrics", "session", "sample, series, probes"),
    ("GET", "/api/v1/processes", "session", "top processes on the panel"),
    ("GET", "/api/v1/storage", "session", "disk and app footprint"),
    ("GET", "/api/v1/logs", "session", "panel log ring"),
    ("GET", "/api/v1/logs/stream", "session", "server-sent events"),
    ("GET", "/api/v1/errors", "session", "warn and error entries"),
    ("GET", "/api/v1/notify", "session", "ntfy topic and url"),
    ("GET", "/status", "public", "public status page (html)"),
    ("GET", "/api/v1/status", "public", "public status payload"),
    ("GET", "/api/v1/audit", "session", "who did what, newest first"),
    ("GET", "/api/v1/uptime", "session", "probe results and latency history"),
    ("GET", "/api/v1/templates", "session", "app templates that can be created"),
    ("POST", "/api/v1/templates/create", "session", "create a project from a template"),
    ("GET", "/api/v1/history", "session", "Render deploy history"),
    ("POST", "/api/v1/history/rollback", "session", "roll Render back to a deploy"),
    ("GET", "/api/v1/2fa", "session", "2FA state"),
    ("POST", "/api/v1/2fa/setup", "session", "mint a TOTP secret and otpauth uri"),
    ("POST", "/api/v1/2fa/enable", "session", "verify a code and switch 2FA on"),
    ("POST", "/api/v1/2fa/disable", "session", "verify a code and switch 2FA off"),
    ("GET", "/api/v1/webhooks", "session", "outgoing hooks"),
    ("POST", "/api/v1/webhooks", "session", "add a hook"),
    ("POST", "/api/v1/webhooks/test", "session", "fire a test event"),
    ("GET", "/api/v1/janitor", "session", "last cleanup, log ring, tmp size"),
    ("POST", "/api/v1/janitor", "session", "clean tmp, logs, stale uploads now"),
    ("GET", "/api/v1/render", "session", "Render services and their state"),
    ("GET", "/api/v1/cloudflare", "session", "edge worker, origin, publish state"),
    ("GET", "/api/v1/cloudflare/site", "session", "backup/wake page html"),
    ("POST", "/api/v1/cloudflare/site", "session", "save the site html, optionally publish"),
    ("POST", "/api/v1/cloudflare/publish", "session", "upload the edge worker to Cloudflare"),
    ("GET", "/api/v1/projects", "session", "every project, local and node"),
    ("POST", "/api/v1/projects", "session", "create"),
    ("GET", "/api/v1/projects/{id}", "session|key", "one project"),
    ("POST", "/api/v1/projects/{id}", "session|key", "update, including env"),
    ("DELETE", "/api/v1/projects/{id}", "session|full", "delete"),
    ("POST", "/api/v1/projects/{id}/action", "session|full", "start, stop, restart, kill, env"),
    ("GET", "/api/v1/projects/{id}/logs", "session|key", "ring buffer"),
    ("GET", "/api/v1/projects/{id}/logs/tail", "session|key", "runtime.log tail, survives a crash"),
    ("GET", "/api/v1/projects/{id}/health", "session|key", "per-project liveness probe"),
    ("GET", "/api/v1/projects/{id}/deps", "session|key", "interpreter, installed packages, last diff"),
    ("GET", "/api/v1/projects/{id}/files", "session|key", "listing"),
    ("POST", "/api/v1/projects/{id}/files", "session|normal", "write one file"),
    ("POST", "/api/v1/projects/{id}/files/zip", "session|normal", "unpack an archive"),
    ("POST", "/api/v1/projects/{id}/deps", "session|normal", "pip into .deps"),
    ("GET", "/api/v1/projects/{id}/data/{coll}", "session|key", "collection read"),
    ("POST", "/api/v1/projects/{id}/data/{coll}", "session|normal", "collection write"),
    ("POST", "/api/v1/projects/{id}/keys", "session|full", "mint a project key"),
    ("GET", "/api/v1/keys", "session", "master and project keys"),
    ("POST", "/api/v1/keys", "session", "mint a master key"),
    ("DELETE", "/api/v1/keys/{id}", "session", "revoke"),
    ("GET", "/api/v1/node/health", "session", "node host facts"),
    ("GET", "/api/v1/node/pythons", "session", "interpreters available on the node"),
    ("POST", "/api/v1/node/exec", "session", "one-shot shell on the node"),
    ("POST", "/api/v1/term", "session|key", "terminal: run a command, keep the cwd"),
    ("GET", "/api/v1/term", "session|key", "terminal sessions and history"),
    ("POST", "/api/v1/term/reset", "session|key", "forget the cwd and history"),
    ("POST", "/api/v1/projects/{id}/upload/init", "session", "start a staged upload"),
    ("POST", "/api/v1/projects/{id}/upload/put/{uid}", "session", "send one chunk"),
    ("POST", "/api/v1/projects/{id}/upload/finish/{uid}", "session", "assemble, optionally unzip"),
    ("GET", "/api/v1/node/fs", "session", "node directory listing"),
    ("POST", "/api/v1/node/fs/write", "session", "write a node file"),
    ("POST", "/api/v1/node/fs/zip", "session", "unpack on the node"),
    ("GET", "/api/v1/node/proc", "session", "node project records"),
    ("POST", "/api/v1/node/proc", "session", "node project action"),
    ("GET", "/api/v1/node/proc/logs", "session", "node ring buffer"),
    ("GET", "/api/v1/node/data", "session", "node collection read"),
    ("POST", "/api/v1/node/data", "session", "node collection write"),
    ("GET", "/api/v1/node/keys", "session", "node project keys"),
    ("POST", "/api/v1/node/keys", "session", "mint on the node"),
    ("GET", "/api/v1/node/scan", "session", "integrity scan"),
    ("GET", "/api/v1/node/stats", "session", "one node process"),
    ("POST", "/api/v1/node/prune", "session", "keep one node session"),
    ("POST", "/api/v1/node/template", "session", "render the notebook"),
    ("POST", "/api/v1/ingest", "token", "node announces its tunnel"),
    ("POST", "/api/v1/node/poll", "token", "reverse channel: node pulls one request"),
    ("GET", "/api/v1/node/channels", "session", "every reverse channel, one per lane"),
    ("POST", "/api/v1/ping", "token", "node keepalive"),
    ("GET", "/api/v1/kaggle/status", "session", "kernel status"),
    ("GET", "/api/v1/runtime/sessions", "session", "A/B session ledger, roles and remaining time"),
    ("POST", "/api/v1/runtime/sessions/action", "session", "rotate, stop, enable or disable A/B"),
    ("POST", "/api/v1/runtime/sessions/settings", "session", "handover window, retry budget, standby ref"),
    ("POST", "/api/v1/runtime/sessions/verify", "session", "compare the node's check-in with the active slot"),
    ("POST", "/api/v1/kaggle/push", "session", "push a fresh version"),
    ("POST", "/api/v1/kaggle/cool", "session", "block kaggle pushes during a throttle window"),
    ("GET", "/api/v1/actions", "session", "AI lane runs on GitHub Actions"),
    ("POST", "/api/v1/actions/dispatch", "session", "start the AI lane now"),
    ("POST", "/api/v1/actions/mirror", "session", "write the AI lane into the repo"),
    ("GET", "/api/v1/model/list", "token", "models this panel can reach"),
    ("POST", "/api/v1/model/ask", "token", "one completion, key stays here"),
    ("GET", "/api/v1/github", "session", "workflow and repo state"),
    ("POST", "/api/v1/github/dispatch", "session", "run the fallback workflow"),
    ("POST", "/api/v1/github/cancel", "session", "stop the fallback workflow"),
    ("GET", "/api/v1/backup", "session", "state repo and mirror state"),
    ("POST", "/api/v1/backup", "session", "push state now"),
    ("GET", "/api/v1/sync", "session", "every copy of the store, and its age"),
    ("GET", "/api/v1/lanes", "session", "every compute lane with its live answer"),
    ("POST", "/api/v1/lanes", "session", "enable, disable or annotate a lane"),
    ("POST", "/api/v1/system/deploy", "session", "trigger a Render deploy of the panel"),
    ("GET", "/api/v1/deployments", "session", "render deploys"),
    ("GET", "/api/v1/files", "session", "panel files"),
    ("POST", "/api/v1/clean", "session", "self clean"),
    ("GET", "/p/{id}/*", "public", "static files and proxied apps"),
    ("GET", "/api/v1/ready", "public", "readiness: store, ai, pool, node"),
    ("GET", "/api/v1/changelog", "public", "release notes, newest first"),
    ("GET", "/api/v1/bots", "session", "projects as supervised bots"),
    ("POST", "/api/v1/bots/{id}/action", "session", "start | stop | restart | autorestart"),
    ("GET", "/api/v1/bots/{id}/logs", "session", "bot log ring"),
    ("POST", "/api/v1/hooks/mint", "session", "mint an inbound webhook token"),
    ("POST", "/api/v1/hooks/{token}", "token", "public ingress: start/stop/restart a bot"),
    ("GET", "/site", "public", "panel-hosted site html"),
]


def system_facts() -> dict:
    """Everything a person needs to know whether the machine is healthy."""
    import platform
    import shutil as _shutil
    now = int(time.time())
    out = {
        "panel": {
            "version": PANEL_VERSION,
            "uptime_s": int(time.time() - START),
            "pid": os.getpid(),
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpus": os.cpu_count(),
        },
        "load": {},
        "memory": {},
        "disk": {},
        "node": {},
        "kaggle": {},
        "render": {},
    }
    try:
        out["load"] = {"1": os.getloadavg()[0], "5": os.getloadavg()[1],
                       "15": os.getloadavg()[2]}
    except Exception:
        try:
            with open("/proc/loadavg") as f:
                parts = f.read().split()
            out["load"] = {"1": float(parts[0]), "5": float(parts[1]),
                           "15": float(parts[2])}
        except Exception:
            out["load"] = {"1": 0, "5": 0, "15": 0}
    # /proc/meminfo reports the whole physical host. Inside a container that is
    # a lie: Render gives 512 MiB and would OOM long before 32 GB. The cgroup
    # limit is the number that actually kills the process.
    # memory.current includes page cache: a 50 MB upload reads as "used" until
    # the kernel evicts it. Report anon + kernel as used, cache separately, and
    # keep `current` for anyone who wants the raw cgroup number.
    mem = {"total": 0, "used": 0, "available": 0, "pct": 0.0,
           "cache": 0, "anon": 0, "kernel": 0, "current": 0, "source": "none"}
    try:
        mem["total"] = monitor.mem_limit_bytes()
        mem["current"] = monitor.mem_used_bytes()
        stats = {}
        try:
            with open("/sys/fs/cgroup/memory.stat") as f:
                for line in f:
                    k, _, v = line.partition(" ")
                    try:
                        stats[k] = int(v)
                    except ValueError:
                        pass
        except OSError:
            pass
        anon = stats.get("anon", 0)
        cache = stats.get("file", 0)
        kern = stats.get("kernel") or (stats.get("slab", 0) + stats.get("sock", 0))
        if anon or kern:
            used = anon + kern
            mem.update({"anon": anon, "cache": cache, "kernel": kern,
                        "used": used, "source": "cgroup-stat"})
        else:
            used = mem["current"]
            mem.update({"anon": used, "source": "cgroup-current"})
        if mem["total"]:
            mem["available"] = max(0, mem["total"] - used)
            mem["pct"] = round(100 * used / mem["total"], 1)
        out["memory"] = mem
    except Exception:
        out["memory"] = mem
    if not out.get("memory", {}).get("total"):
        try:
            info = {}
            with open("/proc/meminfo") as f:
                for line in f:
                    k, v = line.split(":", 1)
                    info[k] = int(v.split()[0]) * 1024
            total = info.get("MemTotal", 0)
            avail = info.get("MemAvailable", 0)
            out["memory"] = {"total": total, "available": avail,
                             "used": max(0, total - avail),
                             "pct": round(100 * (total - avail) / total, 1) if total else 0,
                             "cache": 0, "anon": max(0, total - avail), "kernel": 0,
                             "current": max(0, total - avail), "source": "meminfo"}
        except Exception:
            pass
    # Read the last recorded point rather than calling sample(): sample() moves
    # its own delta baseline, which would shorten the next sampler window and
    # make the 15 s series jumpy.
    smp = {}
    try:
        rows = monitor.series(1)
        smp = rows[-1] if rows else monitor.sample()
    except Exception:
        smp = {}
    cpu = {
        "pct": smp.get("cpu_pct"),
        "cores": smp.get("cpu_cores"),
        "quota": smp.get("cpu_quota"),
        "threads": smp.get("threads"),
        "model": smp.get("cpu_model") or "",
        "count": smp.get("cpu_count") or os.cpu_count() or 1,
        "usage_usec": None,
        "throttled": None,
        "periods": None,
    }
    try:
        with open("/sys/fs/cgroup/cpu.stat") as f:
            for line in f:
                k, _, v = line.partition(" ")
                if k == "usage_usec":
                    cpu["usage_usec"] = int(v)
                elif k == "nr_throttled":
                    cpu["throttled"] = int(v)
                elif k == "nr_periods":
                    cpu["periods"] = int(v)
    except (OSError, ValueError):
        pass
    out["cpu"] = cpu
    out["cpu_pct"] = cpu["pct"]
    out["cpu_cores_used"] = cpu["cores"]
    out["cpu_quota"] = cpu["quota"]
    out["threads"] = cpu["threads"]
    out["net_kbps"] = smp.get("net_kbps")
    out["procs"] = smp.get("procs")
    try:
        rx, tx = monitor._net_totals()
        out["net"] = {"rx": rx, "tx": tx, "kbps": smp.get("net_kbps")}
    except Exception:
        out["net"] = {"rx": 0, "tx": 0, "kbps": smp.get("net_kbps")}
    try:
        st = _shutil.disk_usage(HERE)
        out["disk"] = {"total": st.total, "free": st.free, "used": st.used,
                       "pct": round(100 * st.used / st.total, 1) if st.total else 0,
                       "path": HERE, "shared": True}
    except Exception:
        out["disk"] = {"total": 0, "free": 0, "used": 0, "pct": 0, "path": HERE}
    node_age = now - int(NODE.get("at") or 0)
    out["node"] = {
        "url": NODE.get("url") or "",
        "age_s": node_age,
        "online": bool(NODE.get("url")) and node_age < 900,
        "sessions": len(NODE.get("_sessions") or {}),
        "host": NODE.get("host") or "",
    }
    try:
        code, data = kaggle_status()
        out["kaggle"] = {"code": code, "status": data if isinstance(data, str) else str(data),
                         "ref": kaggle_ref()}
    except Exception as e:
        out["kaggle"] = {"code": 0, "status": f"error: {e}", "ref": kaggle_ref()}
    out["render"] = {
        "service": os.environ.get("RENDER_SERVICE_ID", "YOUR_SERVICE_ID"),
        "name": os.environ.get("RENDER_SERVICE_NAME") or "Run Way Cloud",
        "region": os.environ.get("RENDER_REGION") or "",
        "self_url": SELF_URL,
        "free_tier": True,
        "sleep_after_s": 900,
    }
    try:
        projects = project_list()
        out["projects"] = {
            "total": len(projects),
            "managed": len([p for p in projects if p.get("managed")]),
            "running": len([p for p in projects
                            if p.get("status") in ("RUNNING", "SERVING")]),
            "python": len([p for p in projects if p.get("runtime") == "python"]),
            "worker": len([p for p in projects if p.get("runtime") == "worker"]),
            "static": len([p for p in projects if p.get("runtime") == "static"]),
        }
    except Exception as e:
        out["projects"] = {"total": 0, "managed": 0, "running": 0,
                           "python": 0, "worker": 0, "static": 0,
                           "error": str(e)[:120]}
    with REQS_LOCK:
        reqs = dict(REQS)
    reqs["uptime_s"] = out["panel"]["uptime_s"]
    reqs["per_min"] = round(reqs["total"] / max(1, reqs["uptime_s"]) * 60, 2)
    out["requests"] = reqs
    out["limits"] = {"cpu_cores": out.get("cpu", {}).get("quota") or 0.15,
                     "memory_mib": round(out.get("memory", {}).get("total", 0) / 1048576),
                     "sleep_after_s": 900,
                     "upload_json_mb": UPLOAD_HTTP_MAX // (1024 * 1024),
                     "upload_staged_gb": UPLOAD_FILE_MAX // (1024 ** 3)}
    return out


def gh_call(path: str, method: str = "GET", body=None):
    """GitHub REST with the PAT. Returns (code, parsed)."""
    if not GH_PAT:
        return 0, {"error": "GH_PAT not set"}
    url = "https://api.github.com" + path
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + GH_PAT)
    req.add_header("Accept", "application/vnd.github+json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}")
        except Exception:
            return e.code, {"error": raw[:300].decode("utf-8", "replace")}
    except Exception as e:
        return 0, {"error": str(e)}


def github_state() -> dict:
    """Repo, workflows, latest runs. Read-only unless dispatch is called."""
    if not GH_PAT:
        return {"error": "GH_PAT not set"}
    out = {"repo": GH_REPO, "workflows": [], "runs": []}
    code, data = gh_call(f"/repos/{GH_REPO}/actions/workflows")
    if code == 200:
        for wf in data.get("workflows") or []:
            out["workflows"].append({
                "id": wf.get("id"), "name": wf.get("name"),
                "path": wf.get("path"), "state": wf.get("state"),
            })
    code, data = gh_call(f"/repos/{GH_REPO}/actions/runs?per_page=10")
    if code == 200:
        for r in data.get("workflow_runs") or []:
            out["runs"].append({
                "id": r.get("id"), "name": r.get("name"),
                "status": r.get("status"), "conclusion": r.get("conclusion"),
                "created": r.get("created_at"), "url": r.get("html_url"),
            })
    return out


FALLBACK_WORKFLOW = "fallback.yml"
FALLBACK_CAP = int(os.environ.get("FALLBACK_MINUTES_CAP", "1200"))


def fallback_budget() -> dict:
    """Minutes the fallback workflow has burned this calendar month.

    GitHub's private-repo allowance is 2000 minutes. This keeps a hard ceiling
    well under it so a stuck run can never eat the whole month: the panel
    refuses to dispatch past the cap, and every run is bounded by its own
    timeout as well.
    """
    if not GH_PAT:
        return {"used": 0, "cap": FALLBACK_CAP, "left": FALLBACK_CAP,
                "runs": 0, "ok": True, "error": "GH_PAT not set"}
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    code, data = gh_call(
        f"/repos/{GH_REPO}/actions/runs?per_page=100&created=>={month_start.isoformat()}")
    if code != 200:
        return {"used": 0, "cap": FALLBACK_CAP, "left": FALLBACK_CAP,
                "runs": 0, "ok": True, "error": f"github {code}"}
    used = 0.0
    runs = 0
    for r in data.get("workflow_runs") or []:
        if r.get("name") != "fallback-node":
            continue
        runs += 1
        try:
            start = _dt.datetime.fromisoformat(r["run_started_at"].replace("Z", "+00:00"))
            end_raw = r.get("updated_at") or r["run_started_at"]
            end = _dt.datetime.fromisoformat(end_raw.replace("Z", "+00:00"))
            if r.get("status") != "completed":
                end = now
            used += max(0, (end - start).total_seconds() / 60)
        except Exception:
            continue
    used = round(used)
    return {"used": used, "cap": FALLBACK_CAP, "left": max(0, FALLBACK_CAP - used),
            "runs": runs, "ok": used < FALLBACK_CAP, "month": month_start.strftime("%Y-%m")}


def gh_dispatch(workflow: str, ref: str = "main", inputs=None) -> dict:
    if not GH_PAT:
        return {"error": "GH_PAT not set"}
    code, data = gh_call(f"/repos/{GH_REPO}/actions/workflows/{workflow}/dispatches",
                         "POST", {"ref": ref, "inputs": inputs or {}})
    return {"code": code, "data": data}


GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/openai"
_MODEL_CACHE: dict = {}


def gemini_call(prompt: str, model: str = "", max_tokens: int = 512) -> dict:
    """One completion, with the fallbacks a free key actually needs.

    A 404 means the model name is retired for this key and a 503 means the
    model is busy; both are answered by the next name, not by a failure. Any
    other status is the key or the quota and is returned as-is — retrying it
    just burns the lane's time.
    """
    prompt = str(prompt or "").strip()
    if not prompt:
        return {"ok": False, "error": "prompt required"}
    if not GEMINI_API_KEY:
        return {"ok": False, "error": "GEMINI_API_KEY is not set on the panel"}
    model = (model or GEMINI_MODEL).strip()
    order = [model] + [m for m in GEMINI_FALLBACKS if m != model]
    last = {}
    for name in order:
        body = {"model": name,
                "max_tokens": max(16, min(4096, int(max_tokens or 512))),
                "messages": [{"role": "user", "content": prompt}]}
        code, data = http_json(GEMINI_API + "/chat/completions", "POST", body,
                               {"Authorization": "Bearer " + GEMINI_API_KEY},
                               timeout=90)
        if code == 200 and isinstance(data, dict):
            choice = (data.get("choices") or [{}])[0]
            return {"ok": True, "model": name,
                    "text": ((choice.get("message") or {}).get("content") or "").strip(),
                    "usage": data.get("usage") or {}}
        msg = ""
        if isinstance(data, dict):
            err = data.get("error")
            msg = (err.get("message") if isinstance(err, dict) else str(err or ""))
        last = {"ok": False, "model": name, "code": code,
                "error": (msg or str(data))[:300]}
        if code not in (404, 429, 503):
            break
    return last


def gemini_models(ttl: int = 300) -> dict:
    hit = _MODEL_CACHE
    if hit.get("at") and time.time() - hit["at"] < ttl:
        return hit["data"]
    out = {"models": [], "default": GEMINI_MODEL, "keyed": bool(GEMINI_API_KEY)}
    if not GEMINI_API_KEY:
        _MODEL_CACHE.update({"at": time.time(), "data": out})
        return out
    code, data = http_json(GEMINI_API + "/models", headers={
        "Authorization": "Bearer " + GEMINI_API_KEY}, timeout=40)
    if code == 200 and isinstance(data, dict):
        out["models"] = [m.get("id") for m in (data.get("data") or [])]
    else:
        out["error"] = str(data)[:200]
    _MODEL_CACHE.update({"at": time.time(), "data": out})
    return out


def actions_runs(limit: int = 5, ttl: int = 25) -> dict:
    """What the AI lane's workflow is doing right now.

    GitHub is the host, so its own run list is the health record. A queued run
    is live — the runner exists and is warming; a green run twelve hours old is
    idle, not down, because the lane is on a schedule.
    """
    hit = _ACTIONS_CACHE
    if hit.get("at") and time.time() - hit["at"] < ttl and hit.get("data"):
        return hit["data"]
    out = {"repo": GH_REPO, "workflow": AI_WORKFLOW, "runs": [],
           "url": "https://github.com/%s/actions/workflows/%s" % (GH_REPO, AI_WORKFLOW),
           "live": False, "last": None}
    if not GH_PAT:
        out["error"] = "GH_PAT not set"
        return out
    code, data = gh_call("/repos/%s/actions/workflows/%s/runs?per_page=%s"
                         % (GH_REPO, AI_WORKFLOW, max(1, min(20, limit))))
    if code == 200 and isinstance(data, dict):
        for r in (data.get("workflow_runs") or []):
            out["runs"].append({
                "id": r.get("id"),
                "status": r.get("status"),
                "conclusion": r.get("conclusion"),
                "event": r.get("event"),
                "created": r.get("created_at"),
                "updated": r.get("updated_at"),
                "url": r.get("html_url"),
            })
        live = [r for r in out["runs"]
                if r["status"] in ("queued", "in_progress", "waiting", "requested")]
        out["live"] = bool(live)
        out["last"] = out["runs"][0] if out["runs"] else None
    elif code == 404:
        # The workflow has not been mirrored into the state repo yet. That is
        # "not configured", not a failing backend; keep it out of /errors.
        out["missing"] = True
    else:
        out["error"] = str(data)[:200]
    _ACTIONS_CACHE.update({"at": time.time(), "data": out})
    return out


def mirror_ai_lane(force: bool = False) -> dict:
    """Keep the workflow and its script in the repo GitHub actually runs.

    The source of truth is the file in this image. The state repo is where
    Actions looks, and a copy that has to be edited by hand drifts the first
    time someone fixes a bug. So the dispatch path writes it, and the file in
    the repo is generated rather than authored.
    """
    here = os.path.dirname(os.path.abspath(__file__))
    wrote = []
    pairs = [
        (".github/run_ai.py", os.path.join(here, "run_ai.py"),
         "ai lane: the script GitHub runs"),
        (".github/workflows/" + AI_WORKFLOW,
         os.path.join(here, ".github", "workflows", AI_WORKFLOW),
         "ai lane: the 12-hour schedule"),
    ]
    for path, local, msg in pairs:
        try:
            with open(local, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            wrote.append({"path": path, "ok": False, "error": str(e)[:120]})
            continue
        sha, cur = gh_file(path)
        if not force and cur == text:
            wrote.append({"path": path, "ok": True, "changed": False})
            continue
        ok = gh_write(path, text, msg)
        wrote.append({"path": path, "ok": ok, "changed": True})
    return {"files": wrote, "ok": all(x.get("ok") for x in wrote)}


_ACTIONS_KEEP = {"at": 0.0, "why": ""}


def actions_keepalive(quiet_s: int = 420, gap_s: int = 900) -> dict:
    """A GitHub lane lives exactly as long as its job.

    Six hours and the runner is gone; the next scheduled run is up to twelve
    hours away. The panel owns the schedule, so the panel owns the restart: if
    the lane is meant to be up, nothing is polling it, and no run is warming,
    dispatch one now. Rate limited, because a dispatch storm is worse than a
    gap — GitHub starts refusing and the lane stays down for longer.
    """
    out = {"dispatched": False, "why": ""}
    if not GH_PAT:
        out["why"] = "no GH_PAT"
        return out
    lane = "colab"
    if lane not in [l.get("id") for l in lanes_state().get("lanes") or []]:
        out["why"] = "no lane"
        return out
    if not lane_routable(lane):
        # Quarantined means up and refusing, not gone. Restarting it would
        # throw away a host that is already talking to us.
        out["why"] = "quarantined"
        return out
    live = [c for c in node_poll_channels() if c["id"] == lane and c["online"]]
    if live:
        out["why"] = "online"
        return out
    quiet = min([int(c["age_s"]) for c in node_poll_channels()
                 if c["id"] == lane] or [10 ** 6])
    if quiet < quiet_s:
        out["why"] = "recent %ss" % quiet
        return out
    runs = actions_runs(limit=5, ttl=0).get("runs") or []
    if any(str(r.get("status")) in ("in_progress", "queued", "requested", "waiting")
           for r in runs):
        out["why"] = "run in flight"
        return out
    if time.time() - float(_ACTIONS_KEEP.get("at") or 0) < gap_s:
        out["why"] = "cooling %ds" % int(gap_s - (time.time() - _ACTIONS_KEEP["at"]))
        return out
    _ACTIONS_KEEP["at"] = time.time()
    res = actions_dispatch(minutes=340)
    out["dispatched"] = bool(res.get("ok"))
    out["why"] = "dispatch %s" % res.get("dispatch")
    if out["dispatched"]:
        log("watchdog: %s lane silent %ss — dispatched a fresh runner" % (lane, quiet), "WARN")
        notify("colab lane was gone — a fresh runner is starting", "Run Way watchdog")
    else:
        log("watchdog: %s dispatch failed: %s" % (lane, str(res)[:160]), "WARN")
    return out


def actions_dispatch(minutes: int = 340, prompt: str = "") -> dict:
    """Start the AI lane now, on a fresh single-use code.

    A dispatched lane is a real node: it clones, it runs an agent, the panel can
    reach it. A dispatched probe is one question with no lane at all. The code
    is minted here and dies on first read, so the workflow file carries nothing
    worth stealing.
    """
    if not GH_PAT:
        return {"ok": False, "error": "GH_PAT not set"}
    mirror_ai_lane()
    if prompt:
        inputs = {"prompt": str(prompt)[:500]}
    else:
        inputs = {"code": bootstrap_mint(900, "colab"),
                  "minutes": str(max(30, min(350, int(minutes or 340))))}
    out = gh_dispatch(AI_WORKFLOW, "main", inputs)
    ok = out.get("code") in (204, 201, 200)
    _ACTIONS_CACHE.clear()
    return {"ok": ok, "dispatch": out.get("code"),
            "lane": "colab", "minutes": inputs.get("minutes"),
            "prompt": bool(prompt),
            "url": "https://github.com/%s/actions/workflows/%s"
                   % (GH_REPO, AI_WORKFLOW)}


def gh_cancel_all() -> dict:
    if not GH_PAT:
        return {"error": "GH_PAT not set"}
    code, data = gh_call(f"/repos/{GH_REPO}/actions/runs?status=in_progress&per_page=20")
    stopped = []
    for r in (data.get("workflow_runs") or []):
        c, _ = gh_call(f"/repos/{GH_REPO}/actions/runs/{r['id']}/cancel", "POST")
        stopped.append({"id": r["id"], "code": c})
    return {"stopped": stopped}


def node_base() -> str:
    return (NODE.get("url") or "").rstrip("/")


_RUNTIME_CACHE = {}
_PUBLIC_CACHE = {}
_RUNTIME_TTL = 60
DOCS_PATH = os.path.join(HERE, "docs.md")


def project_public(pid: str) -> bool:
    now = time.time()
    hit = _PUBLIC_CACHE.get(pid)
    if hit and now - hit[0] < _RUNTIME_TTL:
        return hit[1]
    public = True
    try:
        rec = PROJECTS.get(pid) if PROJECTS else None
        if rec is not None:
            public = bool(rec.get("public", True))
    except Exception:
        public = True
    _PUBLIC_CACHE[pid] = (now, public)
    return public


def project_runtime(pid: str) -> str:
    """Runtime for a project, cached for a minute.

    The proxy needs this on every asset request and the record lives on the
    node, so a call per request would double the hop count for a CSS file.
    A wrong answer only costs a 404 for one minute.
    """
    now = time.time()
    hit = _RUNTIME_CACHE.get(pid)
    if hit and now - hit[0] < _RUNTIME_TTL:
        return hit[1]
    runtime = ""
    try:
        rec = PROJECTS.get(pid) if PROJECTS else None
        runtime = (rec or {}).get("runtime") or ""
    except Exception:
        runtime = ""
    _RUNTIME_CACHE[pid] = (now, runtime)
    return runtime


# ---------------------------------------------------------------- node poll
# A node behind Kaggle's NAT cannot be dialled, and a public tunnel is exactly
# what Kaggle's own staff describe as blocked. So the node can instead hold no
# inbound port at all: it calls /api/v1/node/poll every second, the panel hands
# it one request, and the node forwards that request to its own local agent.
# Nothing listens on the internet; the whole control plane runs outbound.
_POLL_LOCK = threading.Lock()
# One channel per node. Two nodes must never share a queue: a request meant
# for the studio cannot be answered by the notebook, and a node that dies
# mid-request must not take the other lanes down with it.
_POLLS: dict = {}
_POLL_SEQ = 0
POLL_WINDOW = 25


def _chan(node_id: str) -> dict:
    ch = _POLLS.get(node_id)
    if ch is None:
        ch = {"id": node_id, "q": [], "res": {}, "last": 0.0, "hits": 0,
              "lane": "", "host": "", "hosts": {}, "owner": "",
              "owner_at": 0.0}
        _POLLS[node_id] = ch
    return ch


def node_poll_channels(window: int = POLL_WINDOW) -> list:
    """Every channel the panel knows, freshest first."""
    now = time.time()
    out = []
    with _POLL_LOCK:
        for ch in _POLLS.values():
            age = int(now - ch["last"]) if ch["last"] else None
            hosts = [{"host": h, "age_s": int(now - t)}
                     for h, t in (ch.get("hosts") or {}).items()
                     if now - t < 900]
            hosts.sort(key=lambda r: r["age_s"])
            owner = str(ch.get("owner") or "")
            out.append({"id": ch["id"], "lane": ch.get("lane") or "",
                        "host": ch.get("host") or "",
                        "age_s": age, "online": age is not None and age < window,
                        "hits": ch["hits"], "queued": len(ch["q"]),
                        "hosts": hosts, "host_count": len(hosts),
                        "owner": owner,
                        "standby_hosts": [h["host"] for h in hosts
                                          if owner and h["host"] != owner],
                        "_last": ch["last"]})
    # Freshest first, on the real timestamp. age_s is whole seconds, so three
    # channels that all polled inside the same second sort as a tie and the
    # order falls back to dict insertion — which picks the oldest channel, the
    # exact opposite of what failover wants.
    out.sort(key=lambda r: (not r["online"], -r.get("_last", 0)))
    for r in out:
        r.pop("_last", None)
    return out


def node_poll_online(window: int = POLL_WINDOW) -> bool:
    now = time.time()
    with _POLL_LOCK:
        return any((now - ch["last"]) < window for ch in _POLLS.values())


CHANNEL_OWNER_S = 30


def node_poll_serve(result=None, wait: int = 15, node_id: str = "node",
                    host: str = ""):
    """One turn of the reverse channel: drop a result, hand back a request.

    A lane has one channel, and a channel has one owner. Two sessions can be
    alive under the same lane id — a save queues a cancel against the run that
    was already there, and the cancel lands minutes later — and when that
    happens both would pull from the same queue and the work would split
    between two agents with two different project roots. The first host to
    poll claims the channel; anyone else is told to wait. Ownership lapses
    after half a minute of silence, which is what makes the replacement take
    over without a human.
    """
    node_id = (node_id or "node")[:40]
    with _POLL_LOCK:
        # A channel is a live session, not a record. Anything that has not
        # polled in an hour is gone, and keeping it makes the list look like a
        # fleet when it is one host and five corpses.
        cutoff = time.time() - 3600
        for dead in [k for k, v in _POLLS.items() if v["last"] < cutoff]:
            _POLLS.pop(dead, None)
        ch = _chan(node_id)
        now = time.time()
        owner = str(ch.get("owner") or "")
        owner_at = float(ch.get("owner_at") or 0)
        if host:
            if not owner or owner == host or now - owner_at > CHANNEL_OWNER_S:
                if owner != host:
                    log("lane %s: channel owner %s → %s" % (
                        node_id, owner or "none", host), "WARN" if owner else "INFO")
                ch["owner"] = host
                ch["owner_at"] = now
            elif owner != host:
                # Somebody else's turn. Do not touch last, do not touch the
                # queue: a poll that changes nothing is the whole point.
                return {"ignored": True, "owner": owner}
        ch["last"] = now
        ch["hits"] += 1
        # One slug can have two sessions alive at once: a save queues a cancel
        # against the run that was already there and the cancel lands minutes
        # later, so the old kernel keeps polling next to the new one. The
        # channel is keyed by lane id, which is what routing needs, but the
        # hosts have to be counted separately or the overlap is invisible and
        # the panel quietly reports one node when there are two.
        host_seen = str(host or "")[:60]
        if host_seen:
            hosts = ch.setdefault("hosts", {})
            hosts[host_seen] = time.time()
            for old_host in [h for h, t in hosts.items() if time.time() - t > 900]:
                hosts.pop(old_host, None)
        if result and result.get("id"):
            ch["res"][str(result["id"])] = {
                "code": result.get("code") or 0,
                "out": result.get("out") or "",
                "at": time.time(),
            }
            if len(ch["res"]) > 256:
                old = sorted(ch["res"], key=lambda k: ch["res"][k]["at"])[:-128]
                for k in old:
                    ch["res"].pop(k, None)
        if ch["q"]:
            return ch["q"].pop(0)
    deadline = time.time() + wait
    while time.time() < deadline:
        time.sleep(0.4)
        with _POLL_LOCK:
            ch = _chan(node_id)
            ch["last"] = time.time()
            if host and str(ch.get("owner") or "") == host:
                ch["owner_at"] = time.time()
            if ch["q"]:
                return ch["q"].pop(0)
    return None


def _poll_pick(exclude=()):
    """Freshest live channel not already tried."""
    now = time.time()
    best, best_age = None, None
    with _POLL_LOCK:
        for ch in _POLLS.values():
            if ch["id"] in exclude:
                continue
            age = now - ch["last"]
            if age >= POLL_WINDOW:
                continue
            if best_age is None or age < best_age:
                best, best_age = ch["id"], age
    return best


def lane_direct_call(node_id: str, rest: str, timeout: int = 20):
    """One question to one lane, quarantine or not.

    A diagnosis is a read. Routing it through the failover order is how a
    quarantined lane could never be asked why it is quarantined: every
    question went to a healthy lane and came back as that lane's answer —
    `diag lightning` reported the colab host for hours.
    """
    node_id = str(node_id or "").strip()[:40]
    if not node_id:
        return None, None
    with _POLL_LOCK:
        ch = _POLLS.get(node_id)
        if not ch or time.time() - ch["last"] >= POLL_WINDOW:
            return None, None
    cid = _poll_queue(node_id, rest, "GET", None, max(4, int(timeout)))
    # A runner that answers "I could not reach my agent" is a diagnosis, not a
    # timeout. Hiding code 0 here is what made every sick lane look identical.
    return _poll_wait(node_id, cid, max(4, int(timeout)), allow_zero=True)


def node_probe_call(node_id: str, rest: str, timeout: int = 12):
    """Ask one lane one question without touching its health record.

    A stats view is a read. If opening a panel counted as a failure, looking
    at a sick lane would be the thing that quarantined it — and the lane a
    person is most likely to inspect is the one already struggling.
    """
    if not node_id:
        return 503, {"error": "no lane"}
    share = max(4, int(timeout))
    cid = _poll_queue(node_id, rest, "GET", None, share)
    return _poll_wait(node_id, cid, share)


def _poll_queue(node_id: str, rest: str, method: str, body, timeout: int) -> str:
    global _POLL_SEQ
    with _POLL_LOCK:
        ch = _chan(node_id)
        _POLL_SEQ += 1
        cid = "%x-%d" % (int(time.time() * 1000), _POLL_SEQ)
        ch["q"].append({"id": cid, "path": rest, "method": method,
                        "body": body if body is not None else {},
                        "timeout": min(int(timeout), 300)})
        if len(ch["q"]) > 64:
            ch["q"] = ch["q"][-64:]
    return cid


def _poll_wait(node_id: str, cid: str, timeout: int, allow_zero: bool = False):
    deadline = time.time() + timeout
    while time.time() < deadline:
        with _POLL_LOCK:
            hit = _chan(node_id)["res"].pop(cid, None)
        if hit:
            # code 0 is the runner saying "I could not reach my own agent".
            # That is not an answer from the lane, it is the lane being dead
            # while its poll loop keeps beating — so fail over instead of
            # handing the caller a 502 it can do nothing with.
            code = hit.get("code")
            if not code and not allow_zero:
                return None, None
            text = hit.get("out") or ""
            try:
                return code, json.loads(text or "{}")
            except Exception:
                return code, {"raw": text[:2000]}
        time.sleep(0.3)
    return None, None


def node_poll_call(rest: str, method: str, body, timeout: int, node_id: str = ""):
    """Queue a request on a lane and wait; fail over to the next lane.

    A queued request is answered by the node that pulled it. When that node
    stops pulling — session recycled, container killed — the request sits in
    a queue nothing will ever drain. So a timeout is not the end of the call:
    the same request is queued again on the next live lane until one answers
    or the lanes run out. One deadline covers every attempt, so a caller never
    waits longer than it asked.
    """
    if not NODE_TOKEN:
        return 503, {"error": "NODE_TOKEN not set"}

    order = []
    live = node_poll_channels()
    # A quarantined lane is up and untrusted. Leaving it in the order is how a
    # host that fails every request keeps costing a slice of every job.
    live_ids = [c["id"] for c in live if c["online"] and lane_routable(c["id"])]
    if node_id and node_id in live_ids:
        order.append(node_id)
    order += [x for x in live_ids if x != node_id]
    if not order:
        return 503, {"error": "no routable lane",
                     "channels": [c["id"] for c in live],
                     "quarantined": [c["id"] for c in live
                                     if c["online"] and not lane_routable(c["id"])]}

    # One deadline, sliced across the lanes. Handing the first lane the whole
    # budget is the same as having no failover at all: it burns the clock, the
    # loop sees nothing left and gives up before trying lane two. Each attempt
    # gets an equal share, so a dead lane costs its slice, not the request.
    hard = time.time() + max(5, timeout)
    tried = []
    for i, nid in enumerate(order):
        left = hard - time.time()
        if left < 3:
            break
        share = max(4, int(left / (len(order) - i)))
        tried.append(nid)
        cid = _poll_queue(nid, rest, method, body, share)
        code, data = _poll_wait(nid, cid, share)
        if code is not None:
            if isinstance(data, dict):
                data.setdefault("_lane", nid)
            lane_note_ok(nid)
            NODE["answered_at"] = int(time.time())
            return code, data
        lane_note_fail(nid, "poll timeout %ss" % share)
        log("poll lane %s timed out after %ss — failing over" % (nid, share), "WARN")
        if str(method).upper() not in ("GET", "HEAD"):
            # A write the lane pulled may have run even though the answer did
            # not come back in time. Re-queueing it on the next lane is how a
            # start, a kill or a bot command executes twice. Report the
            # uncertainty instead and let the caller decide.
            return 504, {"error": "no answer to a write; not retried to avoid "
                                  "running it twice", "tried": tried}
    return 504, {"error": "no lane answered on the poll channel",
                 "tried": tried}


_NODE_FACTS = {"at": 0.0, "data": {}}
_NODE_FACTS_LOCK = threading.Lock()
NODE_FACTS_CMD = (
    "python3 -c 'import os,json,shutil;"
    "d=shutil.disk_usage(\"/root/nexora-projects\");m={};"
    "f=open(\"/proc/meminfo\");"
    "[m.__setitem__(x.split(\":\")[0],int(x.split()[1])*1024) for x in f "
    "if x.startswith((\"MemTotal:\",\"MemAvailable:\"))];"
    "print(json.dumps({\"cores\":os.cpu_count() or 1,"
    "\"load\":list(os.getloadavg()),\"mem_total\":m.get(\"MemTotal\",0),"
    "\"mem_available\":m.get(\"MemAvailable\",0),"
    "\"disk_total\":d.total,\"disk_free\":d.free}))'"
)


def node_health_enrich(code, data):
    """Old node agents report only host/pid/uptime. Add the facts the panel
    renders without forcing every node to be redeployed mid-session."""
    if code != 200 or not isinstance(data, dict):
        return code, data
    if isinstance(data.get("projects"), dict) and data.get("cores"):
        return code, data
    try:
        pc, proc = node_forward("/proc", timeout=8)
        if pc == 200 and isinstance(proc, dict):
            projects = proc.get("projects")
            if isinstance(projects, dict):
                data["projects"] = projects
                data["project_count"] = len(projects)
    except Exception:
        pass
    now = time.time()
    with _NODE_FACTS_LOCK:
        facts = dict(_NODE_FACTS["data"]) if now - _NODE_FACTS["at"] < 15 else {}
    if not facts:
        try:
            sc, ex = node_forward("/exec", "POST",
                                  {"cmd": NODE_FACTS_CMD, "timeout": 15},
                                  timeout=25)
            if sc == 200 and isinstance(ex, dict):
                facts = json.loads(ex.get("out") or "{}")
                if isinstance(facts, dict):
                    with _NODE_FACTS_LOCK:
                        _NODE_FACTS["at"] = now
                        _NODE_FACTS["data"] = dict(facts)
        except Exception:
            facts = {}
    for key in ("cores", "load", "mem_total", "mem_available",
                "disk_total", "disk_free"):
        if facts.get(key) is not None:
            data[key] = facts[key]
    data.setdefault("oversize", [])
    data["uptime"] = data.get("uptime") or data.get("uptime_s") or 0
    return code, data


def node_fresh(within: int = 1200) -> bool:
    """Did the node answer recently enough for its data to be called live?"""
    at = int(NODE.get("answered_at") or NODE.get("last_seen") or 0)
    return bool(at and time.time() - at < within)


def node_forward(rest: str, method: str = "GET", body=None, timeout: int = 180,
                 node_id: str = ""):
    """Call the node agent. `rest` keeps its leading slash and query string.

    node_id pins the call to one lane. Without it the request goes to whichever
    host polled last, which is right for "the node" and wrong for "that node".
    """
    if node_poll_online():
        return node_poll_call(rest, method, body, timeout, node_id=node_id)
    base = node_base()
    if not base:
        return 503, {"error": "node not connected"}
    if not NODE_TOKEN:
        return 503, {"error": "NODE_TOKEN not set"}
    # A tunnel URL is minted per boot and dies with the session. Dialling a
    # trycloudflare hostname that the node stopped renewing hours ago turns
    # every project call into a five-second DNS wait, and the UI reads that as
    # a frozen panel. The check-in timestamp already answers this.
    if not node_fresh(1200):
        at = int(NODE.get("answered_at") or NODE.get("last_seen") or 0)
        return 503, {"error": "node offline",
                     "last_seen": at or None,
                     "age_s": (int(time.time()) - at) if at else None,
                     "note": "waiting for the node to check in"}
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + rest, data=data, method=method)
    req.add_header("X-Node-Token", NODE_TOKEN)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            try:
                return r.status, json.loads(raw or b"{}")
            except Exception:
                return r.status, {"raw": raw[:2000].decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}")
        except Exception:
            return e.code, {"error": raw[:300].decode("utf-8", "replace")}
    except Exception as e:
        return 502, {"error": str(e)}


# ---------------------------------------------------------------- terminal

TERM = {}
TERM_LOCK = threading.Lock()
UPLOAD_CHUNK = 8 * 1024 * 1024
UPLOAD_HTTP_MAX = 96 * 1024 * 1024
UPLOAD_FILE_MAX = 4 * 1024 * 1024 * 1024
UPLOADS = {}
UPLOADS_LOCK = threading.Lock()

UNZIP_LINES = [
    "import os, sys, zipfile",
    "zpath, into = sys.argv[1], sys.argv[2]",
    "zf = zipfile.ZipFile(zpath)",
    "infos = [i for i in zf.infolist() if not i.is_dir()]",
    "if sum(i.file_size for i in infos) > 2 * 1024 ** 3:",
    "    sys.exit('expanded tree over 2 GB')",
    "tops = {i.filename.split('/')[0] for i in infos}",
    "root = ''",
    "if len(tops) == 1 and all('/' in i.filename for i in infos):",
    "    root = list(tops)[0] + '/'",
    "n = 0",
    "for i in infos[:20000]:",
    "    p = i.filename.replace(chr(92), '/')",
    "    if root:",
    "        if not p.startswith(root):",
    "            continue",
    "        p = p[len(root):]",
    "    if not p or '..' in p.split('/') or '__pycache__/' in p:",
    "        continue",
    "    d = os.path.join(into, p)",
    "    os.makedirs(os.path.dirname(d) or into, exist_ok=True)",
    "    with open(d, 'wb') as f:",
    "        f.write(zf.read(i))",
    "    n += 1",
    "print('files', n)",
]
UNZIP_SCRIPT = "\n".join(UNZIP_LINES) + "\n"


_RESUME = {"url": "", "at": 0, "running": False}
_RESUME_LOCK = threading.Lock()


def resume_hosted(url: str) -> None:
    """Bring managed projects back after the node starts a new session.

    A Kaggle notebook is a new 12-hour machine every time. Files and settings
    live in the store, but the processes do not, so without this a site that
    was RUNNING before the renewal silently reads STOPPED afterwards. Only
    projects the user left in the running state are resumed; a project that
    was stopped, or whose last build failed, stays down.
    """
    # Two ingests for one boot used to run two resume loops at once. Both saw
    # STOPPED and both called start(); the node-side lock now prevents a
    # double spawn, and this prevents the wasted build/deps work on top.
    with _RESUME_LOCK:
        if _RESUME.get("running"):
            log("resume: already running — skipping duplicate pass", "INFO")
            return
        if _RESUME.get("url") == url and time.time() - float(_RESUME.get("at") or 0) < 300:
            log("resume: already handled this session — skipping", "INFO")
            return
        _RESUME["running"] = True
    try:
        _resume_hosted_locked(url)
        with _RESUME_LOCK:
            _RESUME["url"] = url
            _RESUME["at"] = time.time()
    finally:
        with _RESUME_LOCK:
            _RESUME["running"] = False


def _resume_hosted_locked(url: str) -> None:
    if not PROJECTS:
        return
    for _ in range(40):
        try:
            code, _h = node_forward("/health", timeout=8)
            if code == 200:
                break
        except Exception:
            pass
        time.sleep(3)
    else:
        return
    try:
        rows = PROJECTS.list()
    except Exception as e:
        log(f"resume: cannot list projects: {e}", "WARN")
        return
    for rec in rows:
        pid = rec.get("id")
        runtime = rec.get("runtime")
        if not pid or runtime not in ("python", "worker"):
            continue
        if str(rec.get("status") or "") in ("RUNNING", "SERVING"):
            continue
        lb = rec.get("last_build") or {}
        if lb.get("ok") is False and lb.get("phase") in (
                "BUILD_FAILED", "DEPS_FAILED", "ERROR"):
            continue
        desired = str(rec.get("desired_state") or "")
        if not desired:
            desired = "running" if rec.get("autostart") else "stopped"
        if desired != "running":
            continue
        try:
            log(f"resume {pid}: node session changed · starting")
            PROJECTS.start(pid)
        except Exception as e:
            log(f"resume {pid} failed: {e}", "WARN")


def node_exec(cmd: str, cwd: str = "", timeout: int = 300) -> dict:
    code, data = node_forward("/exec", "POST",
                              {"cmd": cmd, "cwd": cwd, "timeout": timeout},
                              timeout=timeout + 30)
    if code != 200:
        raise RuntimeError((data or {}).get("error") or ("node exec %s" % code))
    return data


def term_run(sid: str, cmd: str, timeout: int = 120) -> dict:
    """One command in a shell that remembers where it is.

    The node agent runs each exec in its own process, so a `cd` cannot survive
    on its own. The shell prints its final working directory after the command
    and the panel carries that forward — cd, export-free state, same feel.
    """
    with TERM_LOCK:
        st = TERM.setdefault(sid, {"cwd": "", "history": []})
        cwd = st["cwd"]
    script = (("cd %s 2>/dev/null; " % shlex.quote(cwd)) if cwd else "") + cmd
    script += "\nprintf '\\n__NXCWD__%s' \"$PWD\""
    out = node_exec(script, timeout=timeout)
    text = out.get("out") or ""
    if "__NXCWD__" in text:
        body_text, _, newcwd = text.rpartition("__NXCWD__")
        if newcwd.strip():
            st["cwd"] = newcwd.strip()
    else:
        body_text = text
    st["history"].append(cmd)
    st["history"] = st["history"][-200:]
    return {"session": sid, "cmd": cmd, "code": out.get("code"),
            "ms": out.get("ms"), "cwd": st["cwd"] or "/root",
            "out": body_text.rstrip("\n")}


def node_write_bytes(pid: str, rel: str, data: bytes) -> dict:
    """Write a file of any size.

    The agent caps a single /fs/write at 16 MB. Anything bigger is staged as
    8 MB parts and stitched with `cat` on the node, so the ceiling is the
    node's disk, not the transport.
    """
    if len(data) <= 12 * 1024 * 1024:
        return PROJECTS.write_file(pid, rel, base64.b64encode(data).decode())
    stage = ".nexora-tmp/" + uuid.uuid4().hex
    n = 0
    for i in range(0, len(data), UPLOAD_CHUNK):
        PROJECTS.write_file(pid, "%s/part%05d" % (stage, n),
                            base64.b64encode(data[i:i + UPLOAD_CHUNK]).decode())
        n += 1
    parent = os.path.dirname(rel)
    cmd = "cat %s/part* > %s && rm -rf %s && stat -c %%s %s" % (
        shlex.quote(stage), shlex.quote(rel), shlex.quote(stage), shlex.quote(rel))
    if parent:
        cmd = "mkdir -p %s && %s" % (shlex.quote(parent), cmd)
    out = node_exec(cmd, cwd=pid, timeout=600)
    return {"path": "%s/%s" % (pid, rel), "size": len(data), "chunks": n,
            "bytes_on_node": (out.get("out") or "").strip()}


def node_write_path(pid: str, rel: str, src: str, size: int) -> dict:
    """Upload a file that lives on disk, without ever holding it in RAM.

    The agent takes 8 MB base64 parts and stitches them with `cat`, so this
    walks the source file once and keeps at most one chunk alive.
    """
    stage = ".nexora-tmp/" + uuid.uuid4().hex
    n = 0
    with open(src, "rb") as f:
        while True:
            block = f.read(UPLOAD_CHUNK)
            if not block:
                break
            PROJECTS.write_file(pid, "%s/part%05d" % (stage, n),
                                base64.b64encode(block).decode())
            n += 1
    parent = os.path.dirname(rel)
    cmd = "cat %s/part* > %s && rm -rf %s && stat -c %%s %s" % (
        shlex.quote(stage), shlex.quote(rel), shlex.quote(stage), shlex.quote(rel))
    if parent:
        cmd = "mkdir -p %s && %s" % (shlex.quote(parent), cmd)
    out = node_exec(cmd, cwd=pid, timeout=max(600, int(size / (1024 * 1024)) * 3))
    return {"path": "%s/%s" % (pid, rel), "size": size, "chunks": n,
            "bytes_on_node": (out.get("out") or "").strip()}


def unzip_bytes(pid: str, data: bytes) -> dict:
    """Unpack an archive, at any size.

    Small archives go through the agent. Large ones are streamed to the node
    and unpacked there by a script, because the agent refuses archives over
    64 MB and a project with a model or a dataset is bigger than that.
    """
    if len(data) <= 48 * 1024 * 1024:
        return PROJECTS.extract_zip(pid, "upload.zip",
                                    base64.b64encode(data).decode(), True)
    tmp = ".nexora-tmp/%s.zip" % uuid.uuid4().hex
    script = ".nexora-tmp/unzip-%s.py" % uuid.uuid4().hex
    node_write_bytes(pid, tmp, data)
    node_write_bytes(pid, script, UNZIP_SCRIPT.encode())
    out = node_exec("python3 %s %s . && rm -f %s %s" % (
        shlex.quote(script), shlex.quote(tmp),
        shlex.quote(script), shlex.quote(tmp)), cwd=pid, timeout=900)
    text = (out.get("out") or "").strip()
    files = 0
    if text.startswith("files "):
        try:
            files = int(text.split()[1])
        except Exception:
            files = 0
    return {"files": files, "bytes": len(data), "mode": "streamed", "raw": text[-400:]}


def upload_disk_guard(size: int) -> None:
    """Fail before the first chunk if the staged bytes cannot fit."""
    try:
        free = shutil.disk_usage(TMPDIR).free
    except OSError:
        return
    if size > free * 0.8:
        raise ValueError("not enough scratch space for %d bytes" % size)


def upload_begin(pid: str, rel: str, kind: str, size: int) -> dict:
    if not rel:
        raise ValueError("path required")
    size = int(size or 0)
    if size > UPLOAD_FILE_MAX:
        raise ValueError("file exceeds %d bytes" % UPLOAD_FILE_MAX)
    upload_disk_guard(size)
    uid = secrets.token_urlsafe(12)
    # Chunks land in a directory, never in a dict of byte strings: a 4 GB
    # upload through Render's 512 MB container must not depend on RAM.
    stage = os.path.join(TMPDIR, "nexora-up", uid)
    os.makedirs(stage, exist_ok=True)
    with UPLOADS_LOCK:
        UPLOADS[uid] = {"pid": pid, "path": rel, "kind": kind or "file",
                        "size": size, "dir": stage, "parts": set(), "bytes": 0,
                        "at": time.time()}
        for k in [k for k, v in UPLOADS.items() if time.time() - v["at"] > 7200]:
            UPLOADS.pop(k, None)
            shutil.rmtree(os.path.join(TMPDIR, "nexora-up", k), ignore_errors=True)
    return {"upload_id": uid, "chunk_size": UPLOAD_CHUNK,
            "chunked": size > UPLOAD_HTTP_MAX,
            "max_chunk": 12 * 1024 * 1024, "kind": kind or "file",
            "path": rel, "max_file": UPLOAD_FILE_MAX}


def upload_put(uid: str, index, raw: bytes) -> dict:
    with UPLOADS_LOCK:
        rec = UPLOADS.get(uid)
        if not rec:
            raise ValueError("unknown upload")
        if len(raw) > 12 * 1024 * 1024:
            raise ValueError("chunk too large")
        index = int(index)
        if rec["size"] and rec["bytes"] + len(raw) > rec["size"] + 1024:
            raise ValueError("more bytes than declared")
        # Written outside the lock so a slow disk does not serialise every
        # upload, but the record is only updated after the write returns.
        stage, total = rec["dir"], rec["bytes"]
        parts = rec["parts"]
    if index in parts:
        raise ValueError("chunk %d already received" % index)
    with open(os.path.join(stage, "part-%05d" % index), "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    with UPLOADS_LOCK:
        rec = UPLOADS.get(uid)
        if not rec:
            raise ValueError("upload cancelled")
        rec["parts"].add(index)
        rec["bytes"] = total + len(raw)
        return {"upload_id": uid, "received": len(rec["parts"]),
                "bytes": rec["bytes"], "total": rec["size"]}


def upload_finish(uid: str) -> dict:
    with UPLOADS_LOCK:
        rec = UPLOADS.pop(uid, None)
    if not rec:
        raise ValueError("unknown upload")
    stage = rec["dir"]
    try:
        order = sorted(rec["parts"])
        if not order or order != list(range(len(order))):
            raise ValueError("missing chunks: got %s" % (order[:5],))
        packed = os.path.join(TMPDIR, "nexora-up", uid + ".bin")
        with open(packed, "wb") as out:
            for i in order:
                with open(os.path.join(stage, "part-%05d" % i), "rb") as part:
                    shutil.copyfileobj(part, out, 4 * 1024 * 1024)
            out.flush()
            os.fsync(out.fileno())
        size = os.path.getsize(packed)
        if rec["kind"] == "zip":
            if size > 1024 * 1024 * 1024:
                raise ValueError("archive over 1 GB is not supported")
            with open(packed, "rb") as f:
                data = f.read()
            return unzip_bytes(rec["pid"], data)
        return node_write_path(rec["pid"], rec["path"], packed, size)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        with suppress(OSError):
            os.remove(os.path.join(TMPDIR, "nexora-up", uid + ".bin"))


# ---------------------------------------------------------------- cloudflare
#
# The panel's job is small on purpose: auth, logs, a stable URL. The edge in
# front of it is a Cloudflare Worker that proxies everything to Render and
# serves a static wake page when the origin is asleep. That makes Cloudflare
# the front door and Render the origin/backup, which is exactly the split the
# kitchen wants: Render holds no project state.

CF_TOKEN = os.environ.get("CF_TOKEN", "").strip()
CF_ACCOUNT = os.environ.get("CF_ACCOUNT", "").strip()
CF_WORKER = os.environ.get("CF_WORKER", "runway").strip()
CF_SUBDOMAIN = os.environ.get("CF_SUBDOMAIN", "").strip()
CF_ORIGIN = (os.environ.get("CF_ORIGIN") or SELF_URL
             or "https://your-panel.onrender.com").rstrip("/")
# One origin is a single point with a nice status page. The edge tries these in
# order: the primary first, then whatever else is standing. Order is a
# preference, not a hierarchy — every entry must be able to answer on its own.
# An origin listed with a |u suffix is one we do not own: a third-party host,
# a tunnel, anything that could be compromised or scanned. It may serve an
# anonymous page and nothing else.
_CF_RAW = [o.strip() for o in CF_ORIGIN.split(",") if o.strip()]
CF_UNTRUSTED = {o[:-2].rstrip("/") for o in _CF_RAW if o.endswith("|u")}
CF_ORIGINS = [o[:-2].rstrip("/") if o.endswith("|u") else o.rstrip("/") for o in _CF_RAW]
if not CF_ORIGINS:
    CF_ORIGINS = ["https://your-panel.onrender.com"]

# The shared secret between the edge and an origin. A quick tunnel is public
# the moment it is minted and a third-party host is a stranger, so a panel
# that sets ORIGIN_ENFORCE answers only traffic carrying this header. The
# health route is exempt: that is the question the edge asks to decide
# whether an origin is alive, and it carries nothing.
ORIGIN_TOKEN = os.environ.get("ORIGIN_TOKEN", "").strip()
# Weaker than ORIGIN_TOKEN on purpose: it buys a place in the public origin
# list, which the edge only ever hands an anonymous page to.
EDGE_REG_TOKEN = os.environ.get("EDGE_REG_TOKEN", "").strip()
# The previous origin token, accepted but never sent. Rotating a shared secret
# has a window where the edge and the origin disagree; this closes it. Set the
# new token, publish the worker, then clear this one.
ORIGIN_TOKEN_PREV = os.environ.get("ORIGIN_TOKEN_PREV", "").strip()
ORIGIN_ENFORCE = os.environ.get("ORIGIN_ENFORCE", "").lower() in ("1", "true", "yes", "on")
# Paths the origin gate lets through unauthenticated. Both authenticate
# themselves: /health answers liveness to anyone the edge probes, and the
# origin register endpoint checks a credential of its own — a stranger reaching
# it with nothing still gets a 401, which is why it can be reachable at all.
ORIGIN_OPEN = ("/api/v1/health", "/api/v1/edge/origin")

CF_SITE_DEFAULT = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>𝐑ᴜɴ 𝐖ᴀʏ — waking up</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;
  background:radial-gradient(900px 600px at 70% -10%,#2a1b4d 0%,#0a0812 55%,#07060c 100%);
  color:#e9e4ff;font:15px/1.6 ui-sans-serif,system-ui,-apple-system,sans-serif}
.card{width:min(560px,92vw);padding:38px 34px;border-radius:22px;
  background:rgba(20,16,34,.72);border:1px solid rgba(199,180,255,.16);
  box-shadow:0 30px 80px rgba(0,0,0,.45);backdrop-filter:blur(14px)}
.pill{display:inline-flex;align-items:center;gap:8px;font-size:12px;letter-spacing:.08em;
  text-transform:uppercase;color:#c9b6ff;border:1px solid rgba(199,180,255,.24);
  padding:5px 11px;border-radius:999px;margin-bottom:18px}
.dot{width:7px;height:7px;border-radius:50%;background:#ffb86b;box-shadow:0 0 12px #ffb86b}
h1{margin:0 0 10px;font-size:30px;letter-spacing:-.02em}
p{margin:0 0 18px;color:#a8a2c0}
.row{display:flex;gap:10px;flex-wrap:wrap;margin-top:22px}
a.btn{display:inline-flex;align-items:center;gap:8px;text-decoration:none;font-weight:600;
  padding:11px 16px;border-radius:12px;background:#9d7bff;color:#100c1d}
a.ghost{background:transparent;color:#c9b6ff;border:1px solid rgba(199,180,255,.28)}
code{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;color:#c9b6ff}
.small{font-size:12px;color:#6f6889;margin-top:20px}
</style></head><body>
<div class="card">
  <div class="pill"><span class="dot"></span>edge online · origin waking</div>
  <h1>𝐑ᴜɴ 𝐖ᴀʏ is waking up.</h1>
  <p>The Cloudflare edge answered. Render sleeps after 15 minutes idle on the
  free tier and takes 20–40 seconds to come back. This page retries itself.</p>
  <div class="row">
    <a class="btn" href="/" id="retry">Try now</a>
    <a class="btn ghost" href="__ORIGIN__">Direct origin</a>
    <a class="btn ghost" href="/__edge">Edge status</a>
  </div>
  <div class="small">Retrying in <span id="n">8</span>s · origin
    <code>__ORIGIN__</code></div>
</div>
<script>
var n = 8, el = document.getElementById("n");
setInterval(function () {
  n -= 1; el.textContent = n;
  if (n <= 0) location.reload();
}, 1000);
</script>
</body></html>
"""

CF_WORKER_TMPL = r"""const ORIGINS = __ORIGINS__;
const SITE = __SITE__;
const BUILD = "__EDGE_BUILD__";
const SNAP_TOKEN = __SNAP_TOKEN__;
const KV_KEY = "nexora:snapshot";
const HEALTH_KEY = "nexora:health";
const ORIGIN_TOKEN = __ORIGIN_TOKEN__;
const UNTRUSTED = __UNTRUSTED__;

// An origin we do not own. It can serve an anonymous page and nothing else:
// no cookie, no Authorization header, and never the origin token.
function isUntrusted(origin) {
  if (UNTRUSTED.indexOf(origin) >= 0) return true;
  return ORIGIN_STATE.untrusted.indexOf(origin) >= 0;
}

let ORIGIN_STATE = { at: 0, list: ORIGINS, untrusted: UNTRUSTED.slice(),
                     token: ORIGIN_TOKEN };

// Origins the panel registered after this worker was compiled. Cached for a
// minute: one KV read per minute, not one per request.
//
// Two lists, not one. A host we own registers with the origin token and is
// trusted; a host somebody else runs registers with the lower-value edge
// registration token and is a stranger from the first request. Contribution
// without custody: extra capacity can be added by anyone holding the weak
// token, and no session can ever reach them.
async function originState() {
  if (Date.now() - ORIGIN_STATE.at < 60000) return ORIGIN_STATE;
  const snap = await kvJson(KV_KEY);
  const list = ORIGINS.slice();
  const untrusted = UNTRUSTED.slice();
  const extra = (snap && snap.origins) || [];
  const pub = (snap && snap.public_origins) || [];
  for (let i = 0; i < extra.length; i++) {
    if (list.indexOf(extra[i]) < 0) list.push(extra[i]);
  }
  for (let i = 0; i < pub.length; i++) {
    if (list.indexOf(pub[i]) < 0) list.push(pub[i]);
    if (untrusted.indexOf(pub[i]) < 0) untrusted.push(pub[i]);
  }
  // A quick tunnel is a backup by definition: its hostname is minted per start,
  // so it must never sit ahead of a stable origin. Registration order alone
  // cannot guarantee that — the backup re-registers whenever it restarts and
  // would drift forward. Rank, then keep the relative order.
  const rank = function (u) { return u.indexOf(".trycloudflare.com") >= 0 ? 1 : 0; };
  list.sort(function (a, b) { return rank(a) - rank(b); });
  ORIGIN_STATE = { at: Date.now(), list: list, untrusted: untrusted,
                   token: (snap && snap.origin_token) || ORIGIN_TOKEN };
  return ORIGIN_STATE;
}

addEventListener("fetch", function (event) {
  event.respondWith(handle(event));
});

// Render's free tier spins an idle instance down after 15 minutes. Both
// origins are kept warm: a backup that needs forty seconds to answer is not a
// backup, because by then the client has already reloaded into the wake page.
addEventListener("scheduled", function (event) {
  event.waitUntil(tick());
});

async function tick() {
  // Render bills 750 free instance hours per workspace per calendar month, and
  // both origins live in one workspace. Probing both every two minutes keeps
  // both awake and spends the whole allowance in about fifteen days, at which
  // point Render suspends every free service in the workspace. So the first
  // origin is kept warm and the rest are left to sleep; they wake on the first
  // request that actually needs them.
  const st = await originState();
  const rows = [await probe(st.list[0], st.token, 45000)];
  if (!rows[0].ok) {
    for (const o of st.list.slice(1)) rows.push(await probe(o, st.token));
  }
  try {
    await NEXORA_KV.put(HEALTH_KEY, JSON.stringify({ at: Date.now(), origins: rows }),
                        { expirationTtl: 86400 });
  } catch (err) {}
  return rows;
}

async function probe(origin, tok, deadlineMs) {
  const t0 = Date.now();
  // A probe must not outlive its usefulness. A dead origin that never answers
  // would otherwise hold the whole /__edge response until Cloudflare's own
  // fetch timeout — a minute of a diagnostic page doing nothing.
  const limit = deadlineMs || 12000;
  const ac = new AbortController();
  const timer = setTimeout(function () { ac.abort(); }, limit);
  // A stranger origin is probed the way a visitor would reach it. Handing it
  // the origin token would make the probe a credential delivery.
  const send = (tok && !isUntrusted(origin))
    ? { "X-Nexora-Origin-Token": tok } : {};
  try {
    const res = await fetch(origin + "/api/v1/health", {
      cf: { cacheTtl: 0 },
      headers: send,
      signal: ac.signal,
    });
    clearTimeout(timer);
    let body = {};
    try { body = await res.json(); } catch (err) {}
    // A 200 is not an answer. Render serves its own "spinning up" page with a
    // 200 while a free service wakes, so a status test alone marks an origin
    // live before it can serve anything.
    return { origin: origin, ok: res.status === 200 && !!body.panel,
             status: res.status, ms: Date.now() - t0, build: body.panel || "",
             standby: !!body.standby };
  } catch (err) {
    clearTimeout(timer);
    return { origin: origin, ok: false, status: 0, ms: Date.now() - t0,
             error: String(err).slice(0, 80) };
  }
}

async function kvJson(key) {
  try { return await NEXORA_KV.get(key, "json"); } catch (err) { return null; }
}

async function handle(event) {
  const req = event.request;
  const url = new URL(req.url);

  if (url.pathname === "/__edge") {
    const st = await originState();
    const rows = await Promise.all(st.list.map(function (o) {
      // Parallel, so the page costs the slowest origin, not the sum. The
      // primary still gets its cold-start allowance; nothing else does.
      return probe(o, st.token, o === st.list[0] ? 45000 : 12000);
    }));
    let live = 0;
    for (const r of rows) {
      r.trusted = !isUntrusted(r.origin);
      r.registered = ORIGINS.indexOf(r.origin) < 0;
      if (r.ok) live += 1;
    }
    const snap = await kvJson(KV_KEY);
    return json({ edge: "cloudflare", build: BUILD, origins: rows,
                  count: rows.length, live: live, ok: live > 0,
                  snapshot_age_s: snap && snap.at
                    ? Math.max(0, Math.round(Date.now() / 1000 - snap.at)) : null,
                  snapshot_panel: snap ? snap.panel : null });
  }
  if (url.pathname === "/__site") {
    return new Response(SITE, { status: 200, headers: pageHeaders(0) });
  }

  // The snapshot is the panel's own state, pushed on a timer. It lives at the
  // edge so the last known truth outlives every origin: when both are down the
  // page still answers with real data instead of a shrug.
  if (url.pathname === "/api/v1/snapshot") {
    if (req.method === "POST") {
      if (req.headers.get("x-snap-token") !== SNAP_TOKEN) {
        return json({ error: "bad token" }, 401);
      }
      const body = await req.text();
      if (body.length > 96 * 1024) {
        return json({ error: "snapshot over 96 KB" }, 413);
      }
      try {
        JSON.parse(body);
      } catch (err) {
        return json({ error: "snapshot is not json" }, 400);
      }
      await NEXORA_KV.put(KV_KEY, body, { expirationTtl: 604800 });
      return json({ stored: true, bytes: body.length });
    }
    if (req.headers.get("x-snap-token") !== SNAP_TOKEN) {
      return json({ error: "bad token" }, 401);
    }
    const snap = await kvJson(KV_KEY);
    if (!snap) return json({ error: "no snapshot yet" }, 404);
    return json(snap);
  }

  if (url.pathname === "/__status") {
    const snap = await kvJson(KV_KEY);
    const h = await kvJson(HEALTH_KEY);
    return new Response(degradedPage(snap, h), {
      status: 200, headers: pageHeaders(15),
    });
  }

  // Diagnostic: ?__o=2 pins one request to the second origin, so failover can
  // be exercised without taking the primary down.
  // Every host we control answers first. An origin we do not own is a last
  // resort, reached only once the whole trusted set has refused.
  const st = await originState();
  let order = st.list.slice().sort(function (a, b) {
    return (isUntrusted(a) ? 1 : 0) - (isUntrusted(b) ? 1 : 0);
  });
  const pin = parseInt(url.searchParams.get("__o") || "", 10);
  if (pin > 0 && st.list[pin - 1]) order = [st.list[pin - 1]];

  // A request body is a stream: once a fetch has consumed it there is nothing
  // left to replay on the next origin. Only idempotent calls fail over.
  const retriable = req.method === "GET" || req.method === "HEAD";
  const accept = req.headers.get("Accept") || "";
  const wantsPage = retriable && accept.indexOf("text/html") >= 0;
  let lastErr = "no origin configured";
  // The last origin's own 5xx, kept rather than returned. If the edge has a
  // snapshot it answers from that; if it does not, this is the most honest
  // body available and it goes back unchanged.
  let lastRes = null;

  for (let i = 0; i < order.length; i++) {
    const origin = order[i];
    const target = new URL(url.pathname + url.search, origin);
    // A stranger never receives a session. An authenticated request does not
    // go to an origin we do not own at all; an anonymous one goes without its
    // credential headers, so the origin has nothing to replay or log.
    const stranger = isUntrusted(origin);
    if (stranger && (req.headers.get("Cookie") || req.headers.get("Authorization"))) {
      lastErr = "untrusted origin cannot serve an authenticated request";
      continue;
    }
    const headers = new Headers(req.headers);
    headers.set("X-Forwarded-Host", url.host);
    headers.set("X-Forwarded-Proto", "https");
    if (stranger) {
      headers.delete("Cookie");
      headers.delete("Authorization");
      // The origin token is the edge's own credential. A stranger origin
      // would become a trusted one the moment it received it, so it never
      // does — not on a proxy, not on a probe.
      headers.delete("X-Nexora-Origin-Token");
    } else if (st.token) {
      headers.set("X-Nexora-Origin-Token", st.token);
    }

    const init = { method: req.method, headers: headers, redirect: "manual" };
    if (req.method !== "GET" && req.method !== "HEAD") init.body = req.body;
    if (req.method === "GET" &&
        (url.pathname === "/ui.js" || url.pathname.indexOf("/assets/") === 0)) {
      init.cf = { cacheEverything: true, cacheTtl: 300 };
    }

    // A dead origin must not hold the request. Render is first and can take
    // ~40s to wake from a cold start, so it gets a long deadline; every later
    // origin is a failover target and should answer or get out of the way.
    // Without this, a black-holed origin stalls the client for the full
    // Cloudflare fetch timeout before the next one is tried.
    // The long deadline belongs to the primary, not to whichever origin the
    // loop happens to try first: a pinned request is a one-item list, and it
    // must not inherit Render's cold-start allowance.
    const deadline = origin === st.list[0] ? 45000 : 8000;
    const ac = new AbortController();
    const timer = setTimeout(function () { ac.abort(); }, deadline);
    init.signal = ac.signal;

    let res;
    try {
      res = await fetch(target, init);
    } catch (err) {
      lastErr = "unreachable";
      clearTimeout(timer);
      if (!retriable) break;
      continue;
    }
    clearTimeout(timer);

    if (res.status >= 500) {
      lastErr = "http " + res.status;
      const more = retriable && i + 1 < order.length;
      // An API call wants the origin's own error body, not HTML — but only
      // when the edge has nothing better. Hold it and let the tail decide.
      if (!wantsPage) {
        if (more) continue;
        lastRes = { res: res, origin: origin };
        break;
      }
      if (more) continue;
      break;
    }

    const out = new Response(res.body, res);
    out.headers.set("X-Nexora-Edge", "cloudflare");
    out.headers.set("X-Nexora-Edge-Build", BUILD);
    out.headers.set("X-Nexora-Origin", origin);
    if (stranger) {
      out.headers.delete("Set-Cookie");
      out.headers.set("X-Nexora-Origin-Trust", "untrusted");
    }
    if (url.pathname === "/status" || url.pathname === "/api/v1/status") {
      out.headers.set("Cache-Control", "no-store");
    }
    const loc = out.headers.get("Location");
    if (loc && loc.indexOf(origin) === 0) {
      out.headers.set("Location", loc.slice(origin.length) || "/");
    }
    return out;
  }

  // Every origin refused. The edge has the panel's own state in KV, so it
  // answers what it can instead of a blank wall.
  //
  // This is the failover that needs no second host: reads survive the panel,
  // writes do not. A stale read is a delay; a stale write is a lie.
  const snapNow = await kvJson(KV_KEY);
  if (retriable) {
    const ro = readOnlyAnswer(url.pathname, snapNow);
    if (ro) {
      return new Response(JSON.stringify(ro.body), {
        status: ro.status,
        headers: { "content-type": "application/json",
                   "cache-control": "no-store",
                   "x-nexora-edge-cache": "1",
                   "x-nexora-edge-failover": lastErr },
      });
    }
  }
  if (wantsPage) {
    const h = await kvJson(HEALTH_KEY);
    const page = degradedPage(snapNow, h, lastErr);
    const hd = pageHeaders(10);
    hd["X-Nexora-Edge-Failover"] = lastErr;
    hd["X-Nexora-Edge-Cache"] = "1";
    // A page that renders real data is a page, not an error.
    return new Response(page, { status: 200, headers: hd });
  }
  // No snapshot answer and no page: pass the origin's own failure through
  // rather than inventing one.
  if (lastRes) {
    const err = new Response(lastRes.res.body, {
      status: 502, headers: lastRes.res.headers,
    });
    err.headers.set("X-Nexora-Edge", "cloudflare");
    err.headers.set("X-Nexora-Origin", lastRes.origin);
    err.headers.set("X-Nexora-Failover", lastErr);
    return err;
  }
  const hd = pageHeaders(10);
  hd["X-Nexora-Edge-Failover"] = lastErr;
  return new Response(JSON.stringify({ error: "no origin answered", detail: lastErr }),
                      { status: 503, headers: { "content-type": "application/json",
                                                "cache-control": "no-store",
                                                "x-nexora-edge-failover": lastErr } });
}

function esc(v) {
  return String(v === undefined || v === null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function ago(ts) {
  if (!ts) return "never";
  const d = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (d < 60) return d + "s ago";
  if (d < 3600) return Math.round(d / 60) + "m ago";
  if (d < 86400) return Math.round(d / 3600) + "h ago";
  return Math.round(d / 86400) + "d ago";
}

// What the edge can answer on its own. Every route here is a GET whose truth
// is already in the snapshot; nothing here can change state.
function readOnlyAnswer(path, snap) {
  if (!snap) return null;
  const age = snap.at
    ? Math.max(0, Math.round(Date.now() / 1000 - snap.at)) : null;
  const base = { edge: "read-only", stale: true, snapshot_age_s: age,
                 panel: snap.panel || null };
  if (path === "/api/v1/health") {
    const lanes = snap.lanes || [];
    let live = 0;
    for (const l of lanes) { if (l.live) live += 1; }
    return { status: 200, body: Object.assign(
      { ok: true, lanes_live: live, lanes_total: lanes.length }, base) };
  }
  if (path === "/api/v1/lanes") {
    return { status: 200, body: Object.assign(
      { lanes: snap.lanes || [] }, base) };
  }
  if (path === "/api/v1/projects") {
    return { status: 200, body: Object.assign(
      { projects: snap.projects || [] }, base) };
  }
  return null;
}

function degradedPage(snap, health, reason) {
  const lanes = (snap && snap.lanes) || [];
  const origins = (health && health.origins) || [];
  let laneRows = "";
  for (const l of lanes) {
    const dot = l.live ? "#3ddc84" : (l.routable === false ? "#ff6b6b" : "#ffb86b");
    laneRows += "<tr><td><span class=\"d\" style=\"background:" + dot + "\"></span>" +
      esc(l.id) + "</td><td>" + esc(l.status || "") + "</td><td class=\"m\">" +
      esc((l.detail || "").slice(0, 54)) + "</td></tr>";
  }
  if (!laneRows) laneRows = "<tr><td colspan=3 class=\"m\">no snapshot at the edge yet</td></tr>";
  let originRows = "";
  for (const o of origins) {
    originRows += "<tr><td class=\"m\">" + esc(String(o.origin).replace("https://", "")) +
      "</td><td>" + (o.ok ? "ok" : "down") + "</td><td class=\"m\">" +
      esc(o.ms) + " ms</td></tr>";
  }
  if (!originRows) originRows = "<tr><td colspan=3 class=\"m\">no probe yet</td></tr>";
  return "<!doctype html><html lang=en><head><meta charset=utf-8>" +
    "<meta name=viewport content=\"width=device-width,initial-scale=1\">" +
    "<meta http-equiv=refresh content=15><title>𝐑ᴜɴ 𝐖ᴀʏ — edge holding</title><style>" +
    ":root{color-scheme:dark}body{margin:0;min-height:100vh;display:grid;place-items:center;" +
    "background:radial-gradient(900px 600px at 70% -10%,#2a1b4d 0%,#0a0812 55%,#07060c 100%);" +
    "color:#e9e4ff;font:15px/1.6 ui-sans-serif,system-ui,-apple-system,sans-serif}" +
    ".card{width:min(680px,94vw);padding:30px 28px;border-radius:20px;background:rgba(20,16,34,.78);" +
    "border:1px solid rgba(199,180,255,.16);box-shadow:0 30px 80px rgba(0,0,0,.45)}" +
    ".pill{display:inline-flex;gap:8px;align-items:center;font-size:12px;letter-spacing:.08em;" +
    "text-transform:uppercase;color:#c9b6ff;border:1px solid rgba(199,180,255,.24);" +
    "padding:5px 11px;border-radius:999px;margin-bottom:16px}" +
    ".dot{width:7px;height:7px;border-radius:50%;background:#ffb86b;box-shadow:0 0 12px #ffb86b}" +
    "h1{margin:0 0 6px;font-size:24px;letter-spacing:-.02em}p{margin:0 0 18px;color:#a8a2c0}" +
    "table{width:100%;border-collapse:collapse;font-size:13px;margin:10px 0 4px}" +
    "td{padding:7px 6px;border-bottom:1px solid rgba(199,180,255,.10)}" +
    ".m{color:#8d86a8}.d{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:8px}" +
    "h2{font-size:12px;text-transform:uppercase;letter-spacing:.1em;color:#8d86a8;margin:20px 0 0}" +
    ".small{font-size:12px;color:#6f6889;margin-top:18px}code{color:#c9b6ff;font-size:12px}" +
    "</style></head><body><div class=card>" +
    "<div class=pill><span class=dot></span>edge online · origins unreachable</div>" +
    "<h1>Holding the last known state.</h1>" +
    "<p>Cloudflare answered. Both origins refused (" + esc(reason || "unknown") +
    "). This page reads the snapshot the panel pushed to the edge, so it is as " +
    "fresh as <code>" + esc(ago(snap && snap.at)) + "</code>.</p>" +
    "<h2>lanes</h2><table>" + laneRows + "</table>" +
    "<h2>origins</h2><table>" + originRows + "</table>" +
    "<div class=small>edge build <code>" + esc(BUILD) + "</code> · panel build <code>" +
    esc((snap && snap.panel) || "unknown") + "</code> · retrying every 15s</div>" +
    "</div></body></html>";
}

function json(obj, status) {
  return new Response(JSON.stringify(obj), {
    status: status || 200,
    headers: { "content-type": "application/json", "cache-control": "no-store" },
  });
}

function pageHeaders(retry) {
  return {
    "content-type": "text/html; charset=utf-8",
    "cache-control": "no-store",
    "retry-after": String(retry),
  };
}
"""


def cf_call(path: str, method: str = "GET", body=None, raw: bytes = None,
            ctype: str = "application/json", timeout: int = 60,
            parse: bool = True):
    if not CF_TOKEN:
        return 0, {"error": "CF_TOKEN not set"}
    data = raw if raw is not None else (json.dumps(body).encode()
                                       if body is not None else None)
    req = urllib.request.Request("https://api.cloudflare.com/client/v4" + path,
                                 data=data, method=method)
    req.add_header("Authorization", "Bearer " + CF_TOKEN)
    req.add_header("Content-Type", ctype)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            if not parse:
                return r.status, {"bytes": len(data)}
            return r.status, json.loads(data or b"{}")
    except urllib.error.HTTPError as e:
        raw_err = e.read()
        try:
            return e.code, json.loads(raw_err or b"{}")
        except Exception:
            return e.code, {"error": raw_err[:300].decode("utf-8", "replace")}
    except Exception as e:
        return 0, {"error": str(e)}


def cf_account() -> str:
    if CF_ACCOUNT:
        return CF_ACCOUNT
    code, data = cf_call("/accounts")
    rows = data.get("result") or []
    return (rows[0].get("id") if rows else "")


def cf_site() -> str:
    html = (settings().get("site_html") or "").strip()
    if not html:
        html = CF_SITE_DEFAULT.replace("__ORIGIN__", CF_ORIGINS[0])
    return html


def edge_token() -> str:
    """The shared secret between the panel and its own edge.

    The edge holds a copy of the panel's state so it can answer while every
    origin is down. That copy is not public: the worker renders it, it never
    hands the raw json to a caller that does not carry this token.
    """
    with STORE_LOCK:
        tok = str(STORE["settings"].get("edge_token") or "")
    if tok:
        return tok
    tok = secrets.token_urlsafe(24)
    with STORE_LOCK:
        STORE["settings"]["edge_token"] = tok
    store_save()
    return tok


def cf_kv_id() -> str:
    """The namespace the edge keeps its snapshot and probe history in."""
    with STORE_LOCK:
        kid = str(STORE["settings"].get("cf_kv_id") or "")
    if kid:
        return kid
    aid = cf_account()
    if not aid:
        return ""
    code, d = cf_call(f"/accounts/{aid}/storage/kv/namespaces", "POST",
                      {"title": "nexora-edge"})
    kid = ""
    if code in (200, 201):
        kid = str((d.get("result") or {}).get("id") or "")
    if not kid:
        code, d = cf_call(f"/accounts/{aid}/storage/kv/namespaces")
        for row in (d.get("result") or []):
            if row.get("title") == "nexora-edge":
                kid = str(row.get("id") or "")
    if kid:
        with STORE_LOCK:
            STORE["settings"]["cf_kv_id"] = kid
        store_save()
    return kid


def cf_worker_put(src: str, bindings: list) -> tuple:
    """Upload the script with its bindings, as one multipart PUT.

    A plain body upload cannot carry bindings, so a worker that needs KV is a
    multipart form with a metadata part. The PUT is atomic: a failed upload
    leaves the previous version live.
    """
    aid = cf_account()
    if not aid:
        return 0, {"error": "cloudflare account not resolved"}
    boundary = "----nexora" + secrets.token_hex(12)
    # body_part names the form part that carries the script. Without it the
    # API refuses a multipart upload (10021) because it cannot tell which part
    # is the worker and which is metadata.
    meta = json.dumps({"body_part": "script", "bindings": bindings}).encode()
    body = b"".join([
        ("--%s\r\n" % boundary).encode(),
        b'Content-Disposition: form-data; name="metadata"; filename="metadata.json"\r\n',
        b"Content-Type: application/json\r\n\r\n",
        meta,
        ("\r\n--%s\r\n" % boundary).encode(),
        b'Content-Disposition: form-data; name="script"; filename="worker.js"\r\n',
        b"Content-Type: application/javascript\r\n\r\n",
        src.encode("utf-8"),
        ("\r\n--%s--\r\n" % boundary).encode(),
    ])
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{aid}"
        f"/workers/scripts/{CF_WORKER}", data=body, method="PUT")
    req.add_header("Authorization", "Bearer " + CF_TOKEN)
    req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw or b"{}")
        except Exception:
            return e.code, {"error": raw[:300].decode("utf-8", "replace")}
    except Exception as e:
        return 0, {"error": str(e)}


def cf_worker_source(site: str = "") -> str:
    site = site or cf_site()
    return (CF_WORKER_TMPL
            .replace("__ORIGINS__", json.dumps(CF_ORIGINS))
            .replace("__SITE__", json.dumps(site))
            .replace("__SNAP_TOKEN__", json.dumps(edge_token()))
            .replace("__ORIGIN_TOKEN__", json.dumps(ORIGIN_TOKEN))
            .replace("__UNTRUSTED__", json.dumps(sorted(CF_UNTRUSTED)))
            .replace("__EDGE_BUILD__", PANEL_VERSION))


STUDIO_PAGE = r"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#08080c">
<title>Studio — 𝐑ᴜɴ 𝐖ᴀʏ</title>
<style>
:root{--bg:#08080c;--elev:#0d0d14;--surf:#101017;--line:#1e1e2a;--ink:#e8e8f0;
--dim:#8b8ba0;--accent:#6ee7b7;--warn:#fbbf24;--bad:#f87171}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--ink);
font:14px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif}
body{display:flex;flex-direction:column;overflow:hidden}
header{display:flex;align-items:center;gap:12px;padding:10px 16px;
border-bottom:1px solid var(--line);background:var(--elev);flex:0 0 auto}
header h1{font-size:13px;font-weight:600;letter-spacing:.08em;text-transform:uppercase;
margin:0;color:var(--dim)}
.rev{font:11px/1 ui-monospace,SFMono-Regular,Menlo,monospace;color:var(--accent);
border:1px solid var(--line);border-radius:999px;padding:4px 9px}
.spacer{flex:1}
button{font:inherit;font-size:13px;padding:7px 14px;border-radius:8px;cursor:pointer;
border:1px solid var(--line);background:var(--surf);color:var(--ink);
transition:border-color .15s,background .15s}
button:hover{border-color:#2e2e40}
button.primary{background:var(--accent);color:#04110c;border-color:var(--accent);
font-weight:600}
button.primary:hover{filter:brightness(1.08)}
button.ghost{background:transparent}
button.danger{color:var(--bad);border-color:#3a1f24}
button:disabled{opacity:.45;cursor:not-allowed}
main{display:flex;flex:1;min-height:0}
nav{width:190px;flex:0 0 auto;border-right:1px solid var(--line);
background:var(--elev);padding:10px;display:flex;flex-direction:column;gap:2px;
overflow:auto}
nav a{display:flex;align-items:center;gap:8px;padding:9px 11px;border-radius:8px;
color:var(--dim);text-decoration:none;font-size:13px;cursor:pointer;
border:1px solid transparent}
nav a:hover{background:var(--surf);color:var(--ink)}
nav a.on{background:var(--surf);color:var(--ink);border-color:var(--line)}
nav a .tag{font:10px/1 ui-monospace,monospace;color:var(--accent);margin-left:auto}
section{flex:1;display:flex;flex-direction:column;min-width:0;min-height:0}
.bar{display:flex;align-items:center;gap:8px;padding:9px 14px;
border-bottom:1px solid var(--line);flex:0 0 auto;flex-wrap:wrap}
.bar .hint{font-size:12px;color:var(--dim)}
.pane{flex:1;display:none;min-height:0;flex-direction:column}
.pane.on{display:flex}
textarea{flex:1;width:100%;resize:none;border:0;outline:0;padding:16px 18px;
background:var(--bg);color:var(--ink);tab-size:2;
font:13px/1.65 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
white-space:pre;overflow:auto}
iframe{flex:1;width:100%;border:0;background:#fff}
.split{display:flex;flex:1;min-height:0}
.split>*{min-width:0}
.split .half{flex:1;display:flex;flex-direction:column;min-height:0}
.split .half+.half{border-left:1px solid var(--line)}
.assets{padding:16px 18px;overflow:auto;display:flex;flex-direction:column;gap:10px}
.arow{display:flex;gap:8px;align-items:center}
.arow input{flex:1;font:13px ui-monospace,monospace;padding:8px 10px;border-radius:8px;
border:1px solid var(--line);background:var(--surf);color:var(--ink)}
.toast{position:fixed;bottom:18px;left:50%;transform:translateX(-50%) translateY(80px);
background:var(--surf);border:1px solid var(--line);border-radius:10px;
padding:11px 18px;font-size:13px;opacity:0;transition:.22s;pointer-events:none;
box-shadow:0 12px 40px #000a}
.toast.on{opacity:1;transform:translateX(-50%) translateY(0)}
.toast.bad{border-color:#4a2026;color:#fecaca}
.gate{flex:1;display:flex;align-items:center;justify-content:center;flex-direction:column;
gap:14px;padding:40px}
.gate input{font:inherit;padding:11px 14px;border-radius:9px;border:1px solid var(--line);
background:var(--surf);color:var(--ink);width:260px}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
@media(max-width:760px){
 nav{width:auto;flex-direction:row;border-right:0;border-bottom:1px solid var(--line);
 padding:6px;overflow-x:auto}
 main{flex-direction:column}
 .split{flex-direction:column}
 .split .half+.half{border-left:0;border-top:1px solid var(--line)}
}
</style>
</head>
<body>
<header>
  <h1>Studio</h1>
  <span class="rev" id="rev">rev —</span>
  <span class="spacer"></span>
  <button class="ghost" id="reload">Reload</button>
  <button class="ghost" id="pull" title="Pull the deploy repo and restart the panel process on the same port — no build">Pull code</button>
  <button class="primary" id="save">Save</button>
</header>

<div class="gate" id="gate" hidden>
  <div class="hint">Sign in to the panel first, then come back.</div>
  <input type="password" id="pw" placeholder="admin password" autocomplete="current-password">
  <button class="primary" id="login">Sign in</button>
</div>

<main id="main" hidden>
  <nav>
    <a data-tab="body" class="on">Body <span class="tag">inject</span></a>
    <a data-tab="head">Head <span class="tag">inject</span></a>
    <a data-tab="css">CSS <span class="tag">append</span></a>
    <a data-tab="js">JS <span class="tag">append</span></a>
    <a data-tab="html">Page <span class="tag">override</span></a>
    <a data-tab="assets">Assets</a>
    <a data-tab="preview">Preview</a>
  </nav>
  <section>
    <div class="bar" id="bar"></div>

    <div class="pane on" data-pane="body">
      <textarea id="ta-body" spellcheck="false" placeholder="HTML injected before &lt;/body&gt;. A banner, a footer, a floating chip — anything that appends."></textarea>
    </div>
    <div class="pane" data-pane="head">
      <textarea id="ta-head" spellcheck="false" placeholder="HTML injected before &lt;/head&gt;. Meta tags, a font, a preload."></textarea>
    </div>
    <div class="pane" data-pane="css">
      <textarea id="ta-css" spellcheck="false" placeholder="CSS appended to the page in its own style block."></textarea>
    </div>
    <div class="pane" data-pane="js">
      <textarea id="ta-js" spellcheck="false" placeholder="JS appended to /ui.js after the panel's own. Runs on every page load."></textarea>
    </div>
    <div class="pane" data-pane="html">
      <textarea id="ta-html" spellcheck="false" placeholder="Full page override. Empty means the page shipped in the image."></textarea>
    </div>
    <div class="pane" data-pane="assets">
      <div class="assets" id="assets"></div>
    </div>
    <div class="pane" data-pane="preview">
      <iframe id="pv" src="/"></iframe>
    </div>
  </section>
</main>

<div class="toast" id="toast"></div>

<script>
(function () {
  "use strict";
  var S = { state: null, tab: "body", dirty: {} };
  var $ = function (id) { return document.getElementById(id); };

  function toast(msg, bad) {
    var t = $("toast");
    t.textContent = msg;
    t.className = "toast on" + (bad ? " bad" : "");
    clearTimeout(t._t);
    t._t = setTimeout(function () { t.className = "toast"; }, 2600);
  }

  function api(path, opts) {
    opts = opts || {};
    opts.credentials = "same-origin";
    opts.headers = Object.assign({"Content-Type": "application/json"}, opts.headers || {});
    return fetch(path, opts).then(function (r) {
      return r.text().then(function (txt) {
        var data = {};
        try { data = JSON.parse(txt || "{}"); } catch (e) { data = { raw: txt }; }
        if (!r.ok) {
          var err = new Error(data.error || ("http " + r.status));
          err.status = r.status;
          throw err;
        }
        return data;
      });
    });
  }

  function login(pw) {
    return api("/api/v1/auth/login", {
      method: "POST", body: JSON.stringify({ password: pw })
    });
  }

  var HINTS = {
    body: "Appended before </body> on every page load. No restart, no deploy.",
    head: "Appended before </head>. Good for meta, fonts, preloads.",
    css: "A <style> block at the end of head. Wins by order.",
    js: "Appended to /ui.js. Runs after the panel's own script.",
    html: "Replaces the whole page. Must keep id=\"app\" or the panel cannot log in.",
    assets: "Files served from /assets/<name>. CSS, JS, SVG, PNG, ICO.",
    preview: "The live page as it is right now. Save, then reload."
  };

  function setTab(name) {
    S.tab = name;
    Array.prototype.forEach.call(document.querySelectorAll("nav a"), function (a) {
      a.classList.toggle("on", a.dataset.tab === name);
    });
    Array.prototype.forEach.call(document.querySelectorAll(".pane"), function (p) {
      p.classList.toggle("on", p.dataset.pane === name);
    });
    var bar = $("bar");
    bar.innerHTML = "";
    var hint = document.createElement("span");
    hint.className = "hint";
    hint.textContent = HINTS[name] || "";
    bar.appendChild(hint);
    if (name === "preview") {
      $("pv").src = "/?_r=" + Date.now();
    }
    if (name === "assets") { renderAssets(); }
    var sp = document.createElement("span");
    sp.className = "spacer";
    sp.style.flex = "1";
    bar.appendChild(sp);
    if (name !== "preview" && name !== "assets") {
      var rev = document.createElement("button");
      rev.className = "ghost";
      rev.textContent = "Revert";
      rev.onclick = function () { load(); toast("reloaded from the live copy"); };
      bar.appendChild(rev);
      var clr = document.createElement("button");
      clr.className = "danger";
      clr.textContent = "Clear";
      clr.onclick = function () { clearField(name); };
      bar.appendChild(clr);
    }
  }

  function clearField(name) {
    if (name === "html") {
      api("/api/v1/ui/clear", { method: "POST", body: JSON.stringify({ what: "html" }) })
        .then(function (d) { afterSave(d); toast("page override removed"); })
        .catch(function (e) { toast(e.message, true); });
      return;
    }
    api("/api/v1/ui/clear", { method: "POST", body: JSON.stringify({ what: name }) })
      .then(function (d) { afterSave(d); toast(name + " cleared"); })
      .catch(function (e) { toast(e.message, true); });
  }

  function afterSave(d) {
    if (d && d.rev) { $("rev").textContent = "rev " + d.rev; }
    S.dirty = {};
    load();
  }

  function load() {
    return api("/api/v1/ui").then(function (d) {
      S.state = d;
      $("rev").textContent = "rev " + (d.rev || 0);
      $("ta-body").value = d.body || "";
      $("ta-head").value = d.head || "";
      $("ta-css").value = d.css || "";
      $("ta-js").value = d.js || "";
      $("ta-html").value = (d.html && d.html.live) || "";
      if (d.html && d.html.from === "image" && d.html.override === false) {
        // keep the shipped page in the box so an edit starts from the truth
        $("ta-html").value = d.html.live || "";
      }
      renderAssets();
    });
  }

  function renderAssets() {
    var box = $("assets");
    if (!box) { return; }
    var names = (S.state && S.state.assets) || [];
    box.innerHTML = "";
    names.forEach(function (name) {
      var row = document.createElement("div");
      row.className = "arow";
      var inp = document.createElement("input");
      inp.value = name;
      inp.readOnly = true;
      var open = document.createElement("button");
      open.textContent = "Edit";
      open.onclick = function () {
        var content = prompt("Content of /assets/" + name);
        if (content === null) { return; }
        var patch = { assets: {} };
        patch.assets[name] = content;
        api("/api/v1/ui", { method: "POST", body: JSON.stringify(patch) })
          .then(function (d) { afterSave(d); toast(name + " saved"); })
          .catch(function (e) { toast(e.message, true); });
      };
      var del = document.createElement("button");
      del.className = "danger";
      del.textContent = "Delete";
      del.onclick = function () {
        var patch = { assets: {} };
        patch.assets[name] = "";
        api("/api/v1/ui", { method: "POST", body: JSON.stringify(patch) })
          .then(function (d) { afterSave(d); toast(name + " deleted"); })
          .catch(function (e) { toast(e.message, true); });
      };
      row.appendChild(inp); row.appendChild(open); row.appendChild(del);
      box.appendChild(row);
    });
    var add = document.createElement("button");
    add.className = "primary";
    add.textContent = "New asset";
    add.onclick = function () {
      var name = prompt("Asset name, e.g. extra.css");
      if (!name) { return; }
      var content = prompt("Content") || "";
      var patch = { assets: {} };
      patch.assets[name] = content;
      api("/api/v1/ui", { method: "POST", body: JSON.stringify(patch) })
        .then(function (d) { afterSave(d); toast(name + " created"); })
        .catch(function (e) { toast(e.message, true); });
    };
    box.appendChild(add);
  }

  function save() {
    var patch = {};
    ["body", "head", "css", "js"].forEach(function (f) {
      patch[f] = $("ta-" + f).value;
    });
    // Only send the page override when it differs from what the image ships,
    // so a save from any other tab never pins a stale copy of the page.
    var htmlBox = $("ta-html").value;
    var st = S.state || {};
    var shipped = st.html && st.html.from === "image" ? (st.html.live || "") : null;
    if (htmlBox && htmlBox !== shipped) { patch.html = htmlBox; }
    api("/api/v1/ui", { method: "POST", body: JSON.stringify(patch) })
      .then(function (d) { afterSave(d); toast("saved · rev " + d.rev); })
      .catch(function (e) { toast(e.message, true); });
  }

  function boot() {
    Array.prototype.forEach.call(document.querySelectorAll("nav a"), function (a) {
      a.onclick = function () { setTab(a.dataset.tab); };
    });
    $("save").onclick = save;
    $("reload").onclick = function () { load().then(function () { toast("reloaded"); }); };
    $("pull").onclick = function () {
      var b = $("pull");
      b.disabled = true;
      b.textContent = "Pulling…";
      api("/api/v1/system/self-update", { method: "POST", body: "{}" })
        .then(function (d) {
          if (d.ok === false) {
            toast(d.error || "pull failed", true);
            return;
          }
          if (d.from === d.to) {
            toast("already current · " + d.to);
          } else {
            toast("pulled " + d.to + " · restarting");
            // The process replaces itself; poll until the new build answers.
            var tries = 0;
            var wait = setInterval(function () {
              tries++;
              fetch("/api/v1/health", { credentials: "same-origin" })
                .then(function (r) { return r.json(); })
                .then(function (h) {
                  if (h.panel && h.panel !== d.from) {
                    clearInterval(wait);
                    $("rev").textContent = "rev —";
                    toast("running " + h.panel);
                    load().catch(function () {});
                  }
                })
                .catch(function () {});
              if (tries > 40) { clearInterval(wait); toast("restart taking too long", true); }
            }, 1000);
          }
        })
        .catch(function (e) { toast(e.message, true); })
        .then(function () { b.disabled = false; b.textContent = "Pull code"; });
    };
    $("login").onclick = function () {
      login($("pw").value).then(function () { start(); })
        .catch(function (e) { toast(e.message, true); });
    };
    $("pw").addEventListener("keydown", function (e) {
      if (e.key === "Enter") { $("login").click(); }
    });
    ["body", "head", "css", "js", "html"].forEach(function (f) {
      $("ta-" + f).addEventListener("input", function () { S.dirty[f] = true; });
    });
    document.addEventListener("keydown", function (e) {
      if ((e.metaKey || e.ctrlKey) && e.key === "s") { e.preventDefault(); save(); }
    });
    start();
  }

  function start() {
    load().then(function () {
      $("gate").hidden = true;
      $("main").hidden = false;
      setTab(S.tab);
    }).catch(function (e) {
      if (e.status === 401) {
        $("main").hidden = true;
        $("gate").hidden = false;
        $("pw").focus();
      } else {
        toast(e.message, true);
      }
    });
  }

  boot();
})();
</script>
</body>
</html>
"""


# ------------------------------------------------------------------ live ui
# The panel used to serve its page out of the image, which meant every edit to
# a headline, a colour or a whole new section was a Render deploy: a git push,
# two builds, sixty seconds, and a window where the old page and the new
# process disagree. That is the wrong shape. A page is data.
#
# The layer has two levels so a small change never has to carry a big one:
#
#   slots   head / body fragments, css, js, named assets. Injected at serve
#           time into the shipped page. Adding a banner is a banner.
#   html    the whole page, for when a section has to move rather than be
#           appended. Guarded, because a page without the app mount point is
#           a panel nobody can log into.
#
# Nothing here restarts anything. store_save writes to the private repo, the
# next request reads it, and every origin picks it up on its own.

UI_MAX_BYTES = 512 * 1024


_SRV = None


def reexec_self(port: int = 0, want: str = "") -> None:
    """Replace this process with a fresh one, keeping the same pid.

    Three shapes were tried before this one and each failed in its own way:

    - exit and let the platform start the next one: Render sees the
      container's pid 1 stop and restarts the image, which throws away the
      code that was just pulled.
    - spawn a child and exit: the child dies with the container.
    - spawn a child and park the parent as its supervisor: correct, but it
      doubles the resident set and this runs on a 512 MB instance.

    execv replaces the image in place. The pid survives, so the container is
    never restarted, and there is only ever one process. The one thing that
    has to happen first is closing the listen socket: an inherited fd keeps
    the port taken and the new image cannot bind, which looks exactly like a
    crashed panel from the outside.
    """
    try:
        srv = globals().get("_SRV")
        if srv is not None:
            with suppress(Exception):
                srv.server_close()
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        with suppress(Exception):
            stream.flush()
    log("self-update handoff: exec into %s" % (want or "the new build"))
    try:
        os.execv(sys.executable,
                 [sys.executable, "-u", os.path.join(HERE, "server.py")])
    except Exception as e:
        # Nothing left to fall back to inside this process; leaving lets the
        # platform restart the image, which is the known-good build.
        log("self-update exec failed: %s" % e, "ERROR")
        os._exit(1)


SELF_SKIP = (".git", "data", "__pycache__", ".venv", "venv", "node_modules",
             ".nexora-stage", ".pytest_cache", ".mypy_cache")


def self_pull() -> dict:
    """Fetch the deploy repo and lay it over HERE. No git, no build.

    Render strips .git from the image, so `git pull` was never going to work
    there — the route used to check for .git and tell the caller to deploy
    instead, which is the thing this is supposed to avoid. A tarball over the
    contents API needs nothing but the PAT that already ships in the env.

    Everything is staged in a temp dir and only copied over after the staged
    server.py parses, so a bad download leaves the running panel untouched.
    """
    if not GH_PAT:
        return {"ok": False, "error": "no GH_PAT in this image"}
    repo = BOOTSTRAP_REPO
    url = "https://api.github.com/repos/%s/tarball/main" % repo
    tmp = tempfile.mkdtemp(prefix="selfpull-")
    try:
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + GH_PAT,
            "User-Agent": "nexora-panel",
            "Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=90) as x:
            blob = x.read()
        if not blob:
            return {"ok": False, "error": "empty tarball"}
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tf:
            members = tf.getmembers()
            if not members:
                return {"ok": False, "error": "empty archive"}
            # One top-level directory, named repo-sha.
            root = members[0].name.split("/")[0]
            safe = []
            for m in members:
                rel = m.name[len(root):].lstrip("/")
                if not rel:
                    continue
                head = rel.split("/")[0]
                if head in SELF_SKIP:
                    continue
                if rel.startswith("..") or "/../" in rel:
                    continue
                m2 = copy.copy(m)
                m2.name = rel
                safe.append(m2)
            tf.extractall(tmp, members=safe)
        staged = os.path.join(tmp, "server.py")
        if not os.path.isfile(staged):
            return {"ok": False, "error": "archive has no server.py"}
        want = ""
        for line in open(staged, encoding="utf-8", errors="replace"):
            if line.startswith("PANEL_VERSION = "):
                want = line.split('"')[1]
                break
        if not want:
            return {"ok": False, "error": "staged server.py has no PANEL_VERSION"}
        # Parse before it lands: a syntax error copied over a working panel is
        # a panel that cannot restart itself out of the hole.
        try:
            compile(open(staged, encoding="utf-8", errors="replace").read(),
                    "server.py", "exec")
        except SyntaxError as e:
            return {"ok": False, "error": "staged server.py does not parse: %s" % e}
        wrote = 0
        for base, dirs, files in os.walk(tmp):
            dirs[:] = [d for d in dirs if d not in SELF_SKIP]
            for name in files:
                src = os.path.join(base, name)
                rel = os.path.relpath(src, tmp)
                if rel.split(os.sep)[0] in SELF_SKIP:
                    continue
                dst = os.path.join(HERE, rel)
                os.makedirs(os.path.dirname(dst) or HERE, exist_ok=True)
                shutil.copy2(src, dst)
                wrote += 1
        return {"ok": True, "repo": repo, "version": want, "files": wrote,
                "bytes": len(blob)}
    except Exception as e:
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def sh_quiet(cmd: str, t: int = 60) -> str:
    """Run a shell command and return its output, never raising."""
    try:
        out = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                             timeout=t)
        return ((out.stdout or "") + (out.stderr or "")).strip()
    except Exception as e:
        return str(e)[:200]


def ui_bundle() -> dict:
    with STORE_LOCK:
        ui = dict(STORE.get("ui") or {})
    out = {"html": str(ui.get("html") or ""),
           "head": str(ui.get("head") or ""),
           "body": str(ui.get("body") or ""),
           "css": str(ui.get("css") or ""),
           "js": str(ui.get("js") or ""),
           "rev": int(ui.get("rev") or 0),
           "assets": {str(k): str(v) for k, v in (ui.get("assets") or {}).items()}}
    return out


def ui_inject(html: str, ui: dict = None) -> str:
    """Apply the store's fragments to a page on the way out.

    Cheap on purpose: two finds and two slices when the layer is empty, which
    is the common case. A page that is rewritten on every request would be a
    cache miss pretending to be a feature.
    """
    ui = ui if ui is not None else ui_bundle()
    head = ui.get("head") or ""
    body = ui.get("body") or ""
    css = ui.get("css") or ""
    if css:
        head = (head + "\n<style>\n" + css + "\n</style>") if head else (
            "<style>\n" + css + "\n</style>")
    if head and "</head>" in html:
        html = html.replace("</head>", head + "\n</head>", 1)
    if body and "</body>" in html:
        html = html.replace("</body>", body + "\n</body>", 1)
    return html


def ui_page() -> str:
    """The panel page: the store's copy when it has one, the image's otherwise."""
    ui = ui_bundle()
    if ui.get("html"):
        return ui_inject(ui["html"], ui)
    try:
        with open(INDEX, "r", encoding="utf-8", errors="replace") as f:
            return ui_inject(f.read(), ui)
    except OSError:
        return ""


def ui_script() -> str:
    """ui.js, plus whatever the store appended to it."""
    ui = ui_bundle()
    try:
        with open(os.path.join(HERE, "ui.js"), "r", encoding="utf-8",
                  errors="replace") as f:
            base = f.read()
    except OSError:
        base = ""
    extra = ui.get("js") or ""
    return base + ("\n;\n" + extra if extra else "")


def ui_asset(name: str):
    """A file from the store's asset map, or None."""
    ui = ui_bundle()
    hit = (ui.get("assets") or {}).get(name)
    return hit if isinstance(hit, str) else None


def ui_write(body: dict) -> dict:
    """Merge a patch into the layer and bump the revision.

    Every field is optional and absent means untouched, because the studio
    sends one tab at a time. An explicit empty string is a delete, which is
    how a fragment gets removed without a second endpoint.
    """
    if not is_leader():
        raise RuntimeError("this origin is a follower; the lease moves in "
                           "under two minutes — retry then")
    with STORE_LOCK:
        ui = STORE.setdefault("ui", {})
        # Stage first, validate the staged result, commit only if it is safe.
        # A refused write that has already landed is worse than no write: the
        # panel would be broken and the thing that broke it would be the thing
        # that refuses to store a fix.
        staged = {f: str(ui.get(f) or "") for f in ("html", "head", "body", "css", "js")}
        wrote = []
        for field in ("html", "head", "body", "css", "js"):
            if field not in body:
                continue
            val = body.get(field)
            val = "" if val is None else str(val)
            if len(val.encode("utf-8")) > UI_MAX_BYTES:
                raise ValueError("%s over %d KB" % (field, UI_MAX_BYTES // 1024))
            staged[field] = val
            wrote.append(field)
        assets = dict(ui.get("assets") or {})
        if isinstance(body.get("assets"), dict):
            for name, val in body["assets"].items():
                key = str(name).strip()[:120]
                if not key or "/" in key or key.startswith("."):
                    continue
                if val is None or val == "":
                    assets.pop(key, None)
                else:
                    assets[key] = str(val)[:UI_MAX_BYTES]
                wrote.append("asset:" + key)
        # A page with no mount point cannot be logged into, and a panel that
        # cannot be logged into cannot be repaired from the panel.
        if staged["html"] and 'id="app"' not in staged["html"]:
            raise ValueError('page must keep the id="app" mount point')
        ui.update(staged)
        ui["assets"] = assets
        ui["rev"] = int(ui.get("rev") or 0) + 1
        rev = ui["rev"]
    store_save(force=True)
    log("ui rev %d: %s" % (rev, ", ".join(wrote) or "no change"))
    return {"rev": rev, "wrote": wrote}


def ui_clear(what: str = "all") -> dict:
    if not is_leader():
        raise RuntimeError("this origin is a follower; the lease moves in "
                           "under two minutes — retry then")
    with STORE_LOCK:
        ui = STORE.setdefault("ui", {})
        if what == "all":
            STORE["ui"] = {}
        elif what == "assets":
            ui["assets"] = {}
        else:
            ui[what] = ""
        STORE.setdefault("ui", {})["rev"] = int(
            (STORE.get("ui") or {}).get("rev") or 0) + 1
        rev = STORE["ui"]["rev"]
    store_save(force=True)
    log("ui reset: %s (rev %d)" % (what, rev))
    return {"rev": rev, "cleared": what}


def ui_state() -> dict:
    """What the studio needs to open every tab with the live text in it."""
    ui = ui_bundle()
    try:
        disk_html = open(INDEX, "r", encoding="utf-8", errors="replace").read()
    except OSError:
        disk_html = ""
    try:
        disk_js = open(os.path.join(HERE, "ui.js"), "r", encoding="utf-8",
                       errors="replace").read()
    except OSError:
        disk_js = ""
    return {
        "rev": ui["rev"],
        "html": {"live": ui["html"] or disk_html,
                 "from": "store" if ui["html"] else "image",
                 "override": bool(ui["html"])},
        "js": {"live": ui["js"], "from": "store" if ui["js"] else "image",
               "override": bool(ui["js"])},
        "head": ui["head"], "body": ui["body"], "css": ui["css"],
        "assets": sorted((ui.get("assets") or {}).keys()),
        "limits": {"max_kb": UI_MAX_BYTES // 1024},
    }


def edge_snapshot_age():
    """Seconds since the panel last pushed a snapshot the edge accepted.

    Only a stored snapshot counts. A push that failed left the edge with the
    previous copy, so the age has to be the age of that copy, not of the try.
    """
    at = float(_EDGE_SNAP_AT.get("at") or 0)
    if at:
        return int(time.time() - at)
    # Nothing pushed since this process booted — but that is not the same as
    # the edge having nothing. After every restart this said "no snapshot"
    # about a copy that was sitting in KV, so ask.
    age, _panel = edge_kv_age()
    return age


def edge_kv_age() -> tuple:
    """Ask the edge how old its copy is. (age_s, panel) or (None, "").

    The in-memory stamp only knows about pushes this process made, so after a
    restart it says "never" about a copy that is actually there. The edge is
    the authority on what the edge holds.
    """
    url = str(settings().get("cf_url") or "").rstrip("/")
    if not url:
        return None, ""
    try:
        req = urllib.request.Request(url + "/__edge")
        req.add_header("User-Agent", EDGE_UA)
        with urllib.request.urlopen(req, timeout=6) as r:
            d = json.loads(r.read() or b"{}")
        age = d.get("snapshot_age_s")
        return (int(age) if age is not None else None), str(d.get("snapshot_panel") or "")
    except Exception:
        return None, ""


def edge_origin_changed() -> dict:
    """Tell the edge about a new origin list now, not on the next snapshot.

    The leader pushes a snapshot every four minutes. A host that has just come
    up should be usable immediately — during a Render outage those four minutes
    are the outage. A standby does not own the push, so it says so and the
    leader's next tick carries it.
    """
    try:
        if not is_leader():
            return {"pushed": False, "reason": "not leader"}
        return {"pushed": True, "result": edge_snapshot_push()}
    except Exception as e:  # the edge being unreachable never fails a register
        return {"pushed": False, "error": str(e)[:160]}


def public_origin_list() -> list:
    """Origins anyone may contribute, and that never receive a session.

    The edge registration token is the credential for this list. It is worth
    far less than the origin token: adding a URL here costs the panel nothing
    but a probe, and the edge will only ever hand that origin an anonymous
    page. Capacity without custody.
    """
    with STORE_LOCK:
        return [str(o).strip().rstrip("/")
                for o in (STORE["settings"].get("public_origins") or [])][:6]


def origin_list() -> list:
    """Every origin the edge may use: the compiled ones, then the live ones.

    A tunnel URL is minted per start, so a compiled constant is dead by the
    time it is used. The panel keeps the list the hosts actually report and
    the edge reads it from the snapshot.
    """
    with STORE_LOCK:
        extra = [str(o).strip().rstrip("/")
                 for o in (STORE["settings"].get("origins") or [])]
    out = list(CF_ORIGINS)
    for o in extra:
        if o.startswith("https://") and o not in out:
            out.append(o)
    return out[:6]


def edge_snapshot() -> dict:
    """The panel state the edge is allowed to keep.

    Lanes, their health and the build. No tokens, no keys, no addresses that
    are not already public. The edge renders this; it never serves it raw.
    """
    d = lanes_state(ttl=0)
    keep = ("id", "name", "kind", "enabled", "live", "status", "detail",
            "routable", "fails", "quarantine_left")
    rows = [{k: r.get(k) for k in keep} for r in (d.get("lanes") or [])]
    return {"at": int(time.time()), "panel": PANEL_VERSION,
            "leader": _LEASE.get("owner") or "", "instance": LEADER_ID,
            "lanes": rows, "channels": len(d.get("channels") or []),
            "routable": [r.get("id") for r in rows if r.get("routable")],
            # The edge merges this with its compiled list. A host that
            # reconnects with a new URL reports it here and the edge picks it
            # up within one snapshot instead of needing a worker redeploy.
            "origins": origin_list(),
            "public_origins": public_origin_list(),
            # Enough for the edge to answer a read while the panel is down.
            # Names and counts, never a credential: this snapshot sits in KV
            # and is read by the worker on every cold start.
            "projects": [{"id": str(p.get("id") or ""),
                          "name": str(p.get("name") or ""),
                          "type": str(p.get("runtime") or p.get("type") or ""),
                          "status": str(p.get("status") or "")}
                         for p in (STORE.get("projects") or [])][:40],
            "keys": len(STORE.get("keys") or []),
            "rev": int((STORE.get("ui") or {}).get("rev") or 0)}


def sync_report() -> dict:
    """Every copy of the panel's data, and how old each one is.

    The store is the panel's whole state — projects, keys, settings, the live
    ui layer — and it exists in four places at once: this process's memory, a
    local cache on disk, the state repo, and the edge's KV snapshot. A
    failover is only safe if the copy that gets promoted is the one that was
    written last, so this reports when each was touched instead of asserting
    that syncing works.

    Ages are seconds. -1 means never, which is a different thing from 0.
    """
    now = time.time()
    ui = STORE.get("ui") or {}
    # One call, not two: the edge is a network round trip.
    edge_age, edge_panel = edge_kv_age()
    try:
        local_age = int(now - os.path.getmtime(LOCAL_STORE))
    except OSError:
        local_age = -1
    return {
        "at": int(now),
        "instance": LEADER_ID,
        "leader": _LEASE.get("owner") or "",
        "writes": is_leader(),
        "lease": {
            "owner": _LEASE.get("owner") or "",
            "age_s": int(now - _LEASE_AT) if _LEASE_AT else -1,
            "ttl_s": LEASE_TTL,
            "renew_s": LEASE_RENEW,
        },
        "store": {
            "rev": ui.get("rev") or 0,
            "projects": len(STORE.get("projects") or []),
            "keys": len(STORE.get("keys") or []),
            "sha": (_STORE_SHA or "")[:12],
            "touched_s": int(now - _STORE_AT) if _STORE_AT else -1,
            "local_cache_s": local_age,
            "watch_every_s": STORE_WATCH_S,
            "local_grace_s": STORE_LOCAL_GRACE,
        },
        "copies": [
            {"where": "memory", "age_s": 0, "note": "this process"},
            {"where": "local cache", "age_s": local_age,
             "note": LOCAL_STORE},
            {"where": "state repo", "age_s": int(now - _STORE_AT) if _STORE_AT else -1,
             "note": "data/store.json · " + (GH_REPO or "no repo")},
            {"where": "edge kv",
             "age_s": edge_age if edge_age is not None else -1,
             "note": "snapshot, lanes only" + (" · panel " + edge_panel
                                               if edge_panel else "")},
        ],
        "channels": [{"id": c["id"], "owner": c.get("owner") or "",
                      "online": bool(c.get("online")), "age_s": c.get("age_s")}
                     for c in node_poll_channels()],
    }


EDGE_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

# In memory on purpose: the edge's own /__edge reports the true age, and a
# git commit every four minutes to record a timestamp is noise in the history.
_EDGE_SNAP_AT: dict = {}


def edge_snapshot_push() -> dict:
    url = str(settings().get("cf_url") or "").rstrip("/")
    tok = edge_token()
    if not url:
        return {"ok": False, "error": "edge not published"}
    snap = edge_snapshot()
    raw = json.dumps(snap).encode()
    req = urllib.request.Request(url + "/api/v1/snapshot", data=raw, method="POST")
    req.add_header("x-snap-token", tok)
    req.add_header("Content-Type", "application/json")
    # Cloudflare answers urllib's default UA with 1010 before the worker even
    # runs. A browser UA is the difference between "blocked at the door" and
    # "handled by the script".
    req.add_header("User-Agent", EDGE_UA)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read() or b"{}")
        out["bytes"] = len(raw)
        if out.get("stored"):
            _EDGE_SNAP_AT["at"] = snap["at"]
        return out
    except urllib.error.HTTPError as e:
        return {"ok": False, "status": e.code,
                "error": e.read(200).decode("utf-8", "replace")}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def edge_snapshot_loop():
    """Keep the edge's copy warm. A snapshot that is hours old is a rumour."""
    time.sleep(90)
    while True:
        try:
            if is_leader() and settings().get("edge_snapshot", True) and settings().get("cf_url"):
                out = edge_snapshot_push()
                if not out.get("stored"):
                    log("edge snapshot: %s" % str(out)[:160], "WARN")
        except Exception as e:
            log(f"edge snapshot loop: {e}", "WARN")
        time.sleep(240)


def cf_publish() -> dict:
    """Upload the proxy worker. Returns the live edge URL.

    A Worker is a single PUT: script body in, live at
    <name>.<account-subdomain>.workers.dev. No build step, no Pages project,
    no repository wiring.
    """
    aid = cf_account()
    if not aid:
        raise RuntimeError("cloudflare account not resolved")
    src = cf_worker_source()
    bindings = []
    kid = cf_kv_id()
    if kid:
        bindings.append({"type": "kv_namespace", "name": "NEXORA_KV",
                         "namespace_id": kid})
    bindings.append({"type": "plain_text", "name": "EDGE_BUILD",
                     "text": PANEL_VERSION})
    code, data = cf_worker_put(src, bindings)
    if code not in (200, 201):
        err = data.get("errors") or data.get("error") or data
        raise RuntimeError("worker upload %s: %s" % (code, str(err)[:300]))
    sub = CF_SUBDOMAIN
    if not sub:
        c2, d2 = cf_call(f"/accounts/{aid}/workers/subdomain")
        sub = ((d2.get("result") or {}).get("subdomain") or "") if c2 == 200 else ""
    try:
        cf_call(f"/accounts/{aid}/workers/scripts/{CF_WORKER}/subdomain", "POST",
                {"enabled": True, "previews_enabled": False})
    except Exception:
        pass
    # A probe that only runs when someone visits is a probe that never runs.
    try:
        cf_call(f"/accounts/{aid}/workers/scripts/{CF_WORKER}/schedules", "PUT",
                [{"cron": "*/2 * * * *"}])
    except Exception:
        pass
    url = ("https://%s.%s.workers.dev" % (CF_WORKER, sub)) if sub else ""
    site_len = len(cf_site())
    with STORE_LOCK:
        STORE["settings"]["cf_url"] = url
        STORE["settings"]["cf_published"] = int(time.time())
        STORE["settings"]["cf_site_bytes"] = site_len
    store_save()
    log("cloudflare: worker %s published, %d bytes" % (CF_WORKER, len(src)))
    audit("edge.publish", "%s %s" % (CF_WORKER, url))
    hook_fire("edge.publish", {"worker": CF_WORKER, "url": url})
    push = edge_snapshot_push() if url else {}
    return {"ok": True, "worker": CF_WORKER, "account": aid, "subdomain": sub,
            "url": url, "origins": CF_ORIGINS, "bytes": len(src),
            "kv": bool(kid), "snapshot": push,
            "site_bytes": len(cf_site()), "published": int(time.time())}


def cf_state() -> dict:
    aid = CF_ACCOUNT or ""
    return {
        "configured": bool(CF_TOKEN),
        "account": aid,
        "worker": CF_WORKER,
        "subdomain": CF_SUBDOMAIN,
        "url": (settings().get("cf_url")
                or ("https://%s.%s.workers.dev" % (CF_WORKER, CF_SUBDOMAIN)
                    if CF_SUBDOMAIN else "")),
        "origin": CF_ORIGIN,
        "origins": CF_ORIGINS,
        "snapshot": _EDGE_SNAP_AT.get("at") or 0,
        "kv": settings().get("cf_kv_id") or "",
        "published": settings().get("cf_published") or 0,
        "site_bytes": len(cf_site()),
        "site_custom": bool((settings().get("site_html") or "").strip()),
    }



# ---------------------------------------------------------------- platform
#
# Four small engines that make the panel feel like a product rather than a
# script: an audit ring, an uptime prober, a template registry, and webhooks.
# All of them are in-memory plus settings; the store already knows how to
# persist settings, so nothing here needs a new file on disk.

AUDIT = deque(maxlen=600)
AUDIT_LOCK = threading.Lock()

UPTIME = {}            # target -> {"ok": bool, "ms": int, "at": int, "code": int}
UPTIME_HIST = {}       # target -> deque[(t, ms, ok)]
UPTIME_LOCK = threading.Lock()

RL_BUCKETS = {}        # key id -> [window_start, count]
RL_LOCK = threading.Lock()
RL_PER_MIN = 240


def audit(action: str, detail: str = "", who: str = "admin") -> None:
    row = {"t": int(time.time()), "who": who, "action": action,
           "detail": str(detail)[:240]}
    with AUDIT_LOCK:
        AUDIT.appendleft(row)
    # Audit rows are cheap but the endpoints list is not: keep the newest 600.
    log("audit: %s %s" % (action, detail[:120]), "AUDIT")


def audit_list(limit: int = 200) -> list:
    with AUDIT_LOCK:
        return list(AUDIT)[:max(1, min(600, int(limit or 200)))]


LOGIN_FAILS = {}          # ip -> {win, count, until, strikes, last}
LOGIN_LOCK = threading.Lock()
LOGIN_MAX = 8             # failures per window before the IP is parked
LOGIN_WINDOW = 10 * 60
LOGIN_PARK_BASE = 30      # first short lockout, then doubled
LOGIN_PARK_MAX = 15 * 60


def login_blocked(ip: str) -> int:
    """Seconds an IP still has to wait, 0 when it may try again.

    Eight failures park the IP for 30 s; the next eight park it for a minute,
    then two, four, eight, up to fifteen. A short lockout is enough to stop a
    password spray without turning a typo into a ten-minute outage.
    """
    now = time.time()
    with LOGIN_LOCK:
        rec = LOGIN_FAILS.get(ip)
        if not rec:
            return 0
        until = float(rec.get("until") or 0)
        if until > now:
            return int(until - now) + 1
        if now - float(rec.get("win") or 0) >= LOGIN_WINDOW:
            LOGIN_FAILS.pop(ip, None)
            return 0
        if int(rec.get("count") or 0) >= LOGIN_MAX:
            return int(LOGIN_WINDOW - (now - float(rec["win"])))
        return 0


def login_fail(ip: str) -> None:
    now = time.time()
    with LOGIN_LOCK:
        rec = LOGIN_FAILS.get(ip)
        if not rec or now - float(rec.get("win") or 0) >= LOGIN_WINDOW:
            rec = {"win": now, "count": 0, "until": 0, "strikes": 0, "last": now}
        rec["count"] = int(rec.get("count") or 0) + 1
        rec["last"] = now
        if rec["count"] >= LOGIN_MAX:
            strikes = int(rec.get("strikes") or 0) + 1
            delay = min(LOGIN_PARK_MAX, LOGIN_PARK_BASE * (2 ** (strikes - 1)))
            rec["until"] = now + delay
            rec["strikes"] = strikes
            rec["count"] = 0
            rec["win"] = now
        LOGIN_FAILS[ip] = rec
        if len(LOGIN_FAILS) > 256:
            cutoff = now - LOGIN_WINDOW
            for k in [k for k, v in LOGIN_FAILS.items()
                      if float(v.get("last") or 0) < cutoff]:
                LOGIN_FAILS.pop(k, None)


def login_ok(ip: str) -> None:
    with LOGIN_LOCK:
        LOGIN_FAILS.pop(ip, None)


def rate_ok(key_id: str) -> bool:
    """Token bucket per project key, 240 requests per rolling minute. The master
    key never reaches this function — it is checked before the project scope."""
    if not key_id:
        return True
    now = time.time()
    with RL_LOCK:
        win, count = RL_BUCKETS.get(key_id, [now, 0])
        if now - win >= 60:
            win, count = now, 0
        count += 1
        RL_BUCKETS[key_id] = [win, count]
        if len(RL_BUCKETS) > 512:
            for k in [k for k, v in RL_BUCKETS.items() if now - v[0] > 300]:
                RL_BUCKETS.pop(k, None)
        return count <= RL_PER_MIN


def _dur(seconds) -> str:
    """Human duration for the lane card. No units library, no surprises."""
    try:
        n = int(seconds)
    except Exception:
        return "—"
    if n < 0:
        return "—"
    if n < 90:
        return "%ds" % n
    if n < 5400:
        return "%dm" % (n // 60)
    return "%.1fh" % (n / 3600.0)


def lane_defaults() -> list:
    """Fresh copies: DEFAULT_SETTINGS is shared and lanes are edited live."""
    return [dict(x) for x in DEFAULT_SETTINGS["lanes"]]


def lanes_state(ttl: int = 20) -> dict:
    """Every lane the system can run on, with the live answer for each.

    A lane is a host that can carry work, not a setting that promises one is
    up. The panel asks each lane the cheapest question that proves it is
    alive, and says "unknown" when the question itself could not be asked —
    never "down", because a failed probe from a sleeping panel is not
    evidence about the lane.
    """
    now = time.time()
    hit = _LANES_CACHE
    if hit.get("at") and now - hit["at"] < ttl and hit.get("data"):
        return hit["data"]

    chans = node_poll_channels()
    defaults = {str(x.get("id")): x for x in lane_defaults()}
    configured = [dict(x) for x in (settings().get("lanes") or [])]
    if not configured:
        configured = lane_defaults()
    # A row saved before the capacity fields existed must not render as a
    # blank line: the defaults are the floor, the store is the override.
    have = {str(x.get("id")) for x in configured}
    for d in lane_defaults():
        if str(d.get("id")) not in have and d.get("role") == "fallback":
            configured.append(dict(d))
    rows = []
    for lane in configured:
        row = dict(lane)
        d = defaults.get(str(row.get("id")) or "")
        if d:
            for k in ("role", "vcpu", "ram_gb", "disk_gb", "limit"):
                if row.get(k) in (None, ""):
                    row[k] = d[k]
        row["live"] = False
        row["status"] = "off" if not row.get("enabled", True) else "unknown"
        row["detail"] = ""
        kind = row.get("kind") or ""
        # The colab lane was configured as a GitHub Actions lane back when a
        # workflow carried it. The schedule is gone and the runner polls, so
        # the row was reading a workflow's state to describe a host that was
        # answering on the other side of the building. A channel is stronger
        # evidence than a settings field: if this lane has one, it is a host.
        lid_now = str(row.get("id") or "")
        if kind == "actions" and any(
                lid_now in (c.get("lane"), c.get("id")) for c in chans):
            kind = "studio"
            row["kind"] = "studio"
            note = str(row.get("note") or "")
            if "schedule" in note or "workflow" in note or "GitHub runner" in note:
                row["note"] = "Colab runner · outbound only · no schedule"

        if kind == "kaggle":
            slots = []
            for ref in node_slots():
                _c, d = kaggle_status_ref(ref, ttl=30)
                slots.append({"ref": ref,
                              "status": (d.get("status") if isinstance(d, dict)
                                         else str(d)) or "?"})
            running = [x for x in slots if x["status"].upper() == "RUNNING"]
            row["slots"] = slots
            if not row.get("enabled", True):
                pass
            elif running:
                row["live"] = True
                row["status"] = "running"
                row["detail"] = running[0]["ref"]
            elif (NODE or {}).get("url") and (now - int((NODE or {}).get("at") or 0)) < 300:
                # The Kaggle API can answer "None" while the tunnel is live.
                # The tunnel is the stronger fact: work is actually reachable.
                row["live"] = True
                row["status"] = "running"
                row["detail"] = "%s · tunnel live" % ((NODE or {}).get("host") or "tunnel")
            elif slots:
                row["status"] = "idle"
                row["detail"] = slots[0]["status"]

        elif kind == "actions":
            act = actions_runs()
            row["actions"] = {k: act.get(k) for k in
                              ("repo", "workflow", "url", "live", "last", "error")}
            row["runs"] = act.get("runs") or []
            if not row.get("enabled", True):
                pass
            elif act.get("live"):
                row["live"] = True
                row["status"] = "running"
                row["detail"] = "workflow dispatched · runner warming"
            elif act.get("last"):
                row["status"] = "idle"
                row["detail"] = "last run %s" % (act["last"].get("conclusion")
                                                 or act["last"].get("status") or "?")
            elif act.get("error"):
                row["status"] = "unknown"
                row["detail"] = str(act["error"])[:80]
            else:
                row["status"] = "never run"
                row["detail"] = "dispatch it from the panel"

        elif kind == "studio":
            lane_id = str(row.get("id") or "")
            mine = [c for c in chans if lane_id in (c["lane"], c["id"])]
            up = [c for c in mine if c["online"]]
            # live answers "is this host up", not "may it take work". A lane
            # that is disabled but polling is up and parked; calling it down
            # would be the same lie as calling a sleeping panel dead.
            if up:
                row["live"] = True
                row["status"] = ("checked in" if row.get("enabled", True)
                                 else "checked in · parked")
                # "Checked in" is not "answering". A runner whose agent died
                # beats every second and refuses every request; the health row
                # knows that, and the lane table should not hide it.
                left = lane_quarantine_left(lane_id)
                why = str((lane_health().get(lane_id) or {}).get("why") or "")
                if left:
                    row["status"] += " · quarantined"
                    row["detail"] = "%s · %s" % (_dur(left) + " left", why or "no answer")
                else:
                    row["detail"] = "%s · poll %s ago" % (up[0]["id"],
                                                          _dur(up[0]["age_s"]))
                    # Two sessions on one slug is normal for a few minutes
                    # after a save, and a problem if it lasts: both take
                    # orders and both hold a machine. Say it out loud.
                    hosts = [h for c in up for h in (c.get("hosts") or [])]
                    if len(hosts) > 1:
                        row["detail"] += " · %d sessions" % len(hosts)
                        row["duplicate_hosts"] = [h["host"] for h in hosts]
            elif not row.get("enabled", True):
                row["status"] = "off"
                row["detail"] = "disabled"
            elif mine:
                row["status"] = "idle"
                row["detail"] = "last poll %s ago" % _dur(mine[0]["age_s"])
            else:
                row["status"] = "idle"
                row["detail"] = "no check-in"

        elif kind == "panel":
            if row.get("enabled", True):
                row["live"] = True
                row["status"] = "serving"
                row["detail"] = "%s · up %s" % (PANEL_VERSION, _dur(now - START))

        elif kind == "edge":
            url = str(settings().get("cf_url") or "").rstrip("/")
            if not url and CF_SUBDOMAIN:
                url = "https://%s.%s.workers.dev" % (CF_WORKER, CF_SUBDOMAIN)
            row["url"] = url
            if not row.get("enabled", True):
                pass
            elif not url:
                row["status"] = "unset"
                row["detail"] = "publish the worker to get a hostname"
            else:
                try:
                    code, note = _probe_edge(url + "/__edge", timeout=8)
                    row["live"] = code == 200
                    row["status"] = "edge" if code == 200 else "http %s" % code
                    # The edge is only as good as the last snapshot it got.
                    # A worker answering 200 with a two-day-old lane table is
                    # up and useless, and the row has to say which.
                    age = edge_snapshot_age()
                    bits = [x for x in (note, "snap %s ago" % _dur(age)
                                        if age is not None else "no snapshot") if x]
                    row["detail"] = " · ".join(bits)
                except Exception as e:
                    row["status"] = "unreachable"
                    row["detail"] = str(e)[:60]

        elif kind == "client":
            row["hosting"] = False
            row["status"] = "client" if row.get("enabled", True) else "off"
            row["detail"] = str(row.get("limit") or "client only")
        elif kind == "fallback":
            # GitHub is a clock, not a box: 2000 private minutes a month, spent
            # on purpose. It stays on the list so nobody mistakes it for
            # capacity, and it never becomes routable.
            row["hosting"] = False
            row["status"] = "fallback" if row.get("enabled", True) else "off"
            row["detail"] = str(row.get("limit") or "on demand only")
        rows.append(row)

    # A lane is a host that carries work, not a row in a settings file. Any
    # channel that checked in under a name nobody configured is a lane that
    # exists — the phone, a spare VPS, whatever Olivia brings up next. Hiding
    # it because the list is fixed is how a working host looks dead.
    known = {str(r.get("id") or "") for r in rows}
    for ch in chans:
        name = (ch.get("lane") or "").strip()
        if not name or name in known or ch["id"] in known:
            continue
        known.add(name)
        rows.append({"id": name, "kind": "studio", "enabled": True,
                     "role": "bonus", "limit": "checked-in host",
                     "live": bool(ch["online"]),
                     "status": "checked in" if ch["online"] else "idle",
                     "detail": "%s · poll %s ago" % (ch["id"], _dur(ch["age_s"]))})

    # Kaggle first, then the machines behind it, then the edge, then the
    # clock. Sorting here means every reader — the panel, the snapshot, the
    # edge — sees one order.
    rows.sort(key=lane_rank)

    # Health rides on the row: "why is this lane not taking work" has three
    # different answers — disabled, asleep, isolated — and one boolean would
    # flatten all three into the wrong one.
    health = lane_health()
    for row in rows:
        lid = str(row.get("id") or "")
        h = health.get(lid) or {}
        left = lane_quarantine_left(lid)
        row["fails"] = int(h.get("fails") or 0)
        row["quarantine_left"] = left
        role = str(row.get("role") or "").lower()
        row["hosting"] = bool(row.get("hosting", role not in ("fallback", "client")))
        row["routable"] = (bool(row.get("enabled", True)) and left == 0
                           and row["hosting"])
        row["link"] = lane_link(row)
        if left:
            row["status"] = "quarantined"
            row["detail"] = "%s · %s left" % (
                str(h.get("why") or "isolated")[:60], _dur(left))

    hosts = [{"id": r.get("id"), "name": r.get("name") or r.get("id"),
              "role": r.get("role") or "", "kind": r.get("kind") or "",
              "vcpu": r.get("vcpu"), "ram_gb": r.get("ram_gb"),
              "disk_gb": r.get("disk_gb"), "limit": r.get("limit") or "",
              "live": bool(r.get("live")), "status": r.get("status") or "",
              "hosting": bool(r.get("hosting", True)),
              "link": r.get("link") or ""} for r in rows]
    data = {"lanes": rows, "hosts": hosts, "at": int(now),
            "node": {"mode": (NODE or {}).get("mode") or "tunnel",
                     "lane": (NODE or {}).get("lane") or "",
                     "age_s": int(now - NODE["at"]) if (NODE or {}).get("at") else None},
            "channels": chans,
            "live": [r["id"] for r in rows if r.get("live")]}
    _LANES_CACHE.update({"at": now, "data": data})
    return data


def uptime_targets() -> list:
    out = []
    if SELF_URL:
        out.append(("panel", SELF_URL.rstrip("/") + "/api/v1/health"))
    if CF_SUBDOMAIN:
        out.append(("edge", "https://%s.%s.workers.dev/__edge"
                    % (CF_WORKER, CF_SUBDOMAIN)))
    # A poll lane has no URL. The fleet moved off tunnels, so the address
    # still sitting in the store belongs to a notebook that was replaced
    # hours ago — probing it logged "node failed" every two minutes and
    # taught everyone to ignore the one warning that means the node is gone.
    # Tunnel mode still gets probed, because then the URL is the node.
    node = (NODE or {}).get("url")
    if node and str((NODE or {}).get("mode") or "") != "poll":
        out.append(("node", node.rstrip("/") + "/health"))
    return out


def _probe_edge(url: str, timeout: int = 8):
    """(status, note) for a Cloudflare-fronted host.

    A plain urllib GET to a workers.dev host is answered by Cloudflare's bot
    check with 403 "error code: 1010" before the worker ever runs — the
    ClientHello fingerprint is what it refuses, not the request. curl presents
    a different one and gets through, so it is tried first; when it is missing
    the urllib answer is still useful, because a 1010 proves Cloudflare is
    serving the hostname even though the probe was turned away.
    """
    import shutil
    import subprocess
    curl = shutil.which("curl")
    if curl:
        try:
            out = subprocess.run([curl, "-sS", "-o", "/dev/null", "-w", "%{http_code}",
                                  "--max-time", str(timeout), url],
                                 capture_output=True, text=True, timeout=timeout + 4)
            code = int((out.stdout or "0").strip() or 0)
            if code:
                return code, ""
        except Exception:
            pass
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", "Mozilla/5.0 (compatible; nexora-panel)")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read(200).decode("utf-8", "replace")
        except Exception:
            pass
        if e.code == 403 and "1010" in body:
            return 200, "reachable · cloudflare bot check turns the probe away"
        return e.code, body[:60]
    except Exception as e:
        return 0, str(e)[:60]


def _probe(url: str, headers=None, timeout: int = 12) -> int:
    req = urllib.request.Request(url, method="GET")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read(2048)
            return r.status
    except urllib.error.HTTPError as e:
        # An HTTP error is still an answer: Cloudflare's bot rule returns 403
        # to datacentre egress, and that proves the edge responded.
        return e.code
    except Exception:
        return 0


_LANE_BEAT: dict = {}


def probe_lane_once() -> dict:
    """One liveness beat against the freshest channel that has a runner.

    The poll channel is the only way to reach a lane that never opened a
    port, which is every lane the fleet runs on now. This is the same
    question the watchdog asks, at a lighter weight: the first channel that
    answers is the node, and the rest are not probed this round.
    """
    for c in node_poll_channels()[:3]:
        if not c.get("online"):
            continue
        code, h = lane_direct_call(c["id"], "/health", 15)
        if code == 200 and isinstance(h, dict):
            with UPTIME_LOCK:
                UPTIME["lane"] = {"ok": True, "ms": 0, "at": int(time.time()),
                                  "code": 200, "id": c["id"]}
                UPTIME_HIST.setdefault("lane", deque(maxlen=180)).append(
                    (int(time.time()), 0, True))
            NODE["answered_at"] = int(time.time())
            lane_note_ok(c["id"])
            return {"lane": c["id"], "ok": True}
    # Tunnel nodes do not appear on the poll channel. Probe the tunnel
    # directly before declaring the fleet silent.
    node_url = str((NODE or {}).get("url") or "")
    if node_url and str((NODE or {}).get("mode") or "") != "poll":
        headers = {"X-Node-Token": NODE_TOKEN} if NODE_TOKEN else {}
        code = _probe(node_url.rstrip("/") + "/health", headers)
        if 200 <= code < 400:
            with UPTIME_LOCK:
                UPTIME["lane"] = {"ok": True, "ms": 0, "at": int(time.time()),
                                  "code": 200, "id": "tunnel"}
                UPTIME_HIST.setdefault("lane", deque(maxlen=180)).append(
                    (int(time.time()), 0, True))
            NODE["answered_at"] = int(time.time())
            NODE["at"] = int(time.time())
            return {"lane": "tunnel", "ok": True}
    with UPTIME_LOCK:
        UPTIME["lane"] = {"ok": False, "ms": 0, "at": int(time.time()),
                          "code": 0, "id": ""}
        UPTIME_HIST.setdefault("lane", deque(maxlen=180)).append(
            (int(time.time()), 0, False))
    return {"lane": "", "ok": False}


def probe_once() -> None:
    for name, url in uptime_targets():
        t0 = time.time()
        headers = {}
        if name == "node" and NODE_TOKEN:
            headers["X-Node-Token"] = NODE_TOKEN
        code = _probe(url, headers)
        # reachable means "something answered": 0 is silence, 403 from the edge
        # is still the edge. The node answer is a real 200.
        ok = bool(code) if name == "edge" else (200 <= code < 400)
        ms = int((time.time() - t0) * 1000)
        with UPTIME_LOCK:
            prev = dict(UPTIME.get(name) or {})
            UPTIME[name] = {"ok": ok, "ms": ms, "at": int(time.time()), "code": code}
            h = UPTIME_HIST.setdefault(name, deque(maxlen=180))
            h.append((int(time.time()), ms, ok))
        # A component that has been down for five hours is one fact, not a
        # line every two minutes. Log transitions only, and say when it
        # recovers, so the ring stays readable during a real outage.
        if not ok and (not prev or prev.get("ok") is not False):
            log("probe %s failed: %s" % (name, code or "no answer"), "WARN")
        elif ok and prev and prev.get("ok") is False:
            log("probe %s recovered: %s" % (name, code), "INFO")
    beat = probe_lane_once()
    # A silent fleet is worth one line, and only when it changes state. The
    # old behaviour logged every two minutes forever, which is how a real
    # outage gets scrolled past.
    was = bool(_LANE_BEAT.get("ok"))
    _LANE_BEAT["ok"] = beat["ok"]
    if beat["ok"] != was:
        log("lane beat: %s" % (("answering · " + beat["lane"]) if beat["ok"]
                               else "no lane answered"), "INFO" if beat["ok"] else "WARN")


def uptime_loop() -> None:
    time.sleep(20)
    while True:
        try:
            if is_leader():
                probe_once()
        except Exception as e:
            log("probe loop: %s" % e, "WARN")
        time.sleep(120)


def uptime_state() -> dict:
    # Render takes ~50 s to answer after a cold start, and the node tunnel is
    # dead until the next renewal. Before any probe has landed, "down" is a lie:
    # the component is unknown.
    grace = (time.time() - START) < 180
    with UPTIME_LOCK:
        rows = []
        # The lane beat rides here so the fleet's liveness sits beside the
        # panel and the edge instead of behind a table nobody scrolls to.
        targets = list(uptime_targets()) + [("lane", None)]
        for name, _url in targets:
            st = dict(UPTIME.get(name) or {})
            hist = list(UPTIME_HIST.get(name) or [])
            st["name"] = name
            # Within the grace window a failure is ambiguous (cold start, DNS);
            # a success is not — show it immediately.
            if not st.get("at") or (grace and not st.get("ok")):
                st["state"] = "unknown"
            else:
                st["state"] = "up" if st.get("ok") else "down"
            st["history"] = [{"t": t, "ms": ms, "ok": ok} for t, ms, ok in hist[-60:]]
            st["uptime_pct"] = round(100.0 * sum(1 for _t, _m, ok in hist if ok)
                                     / len(hist), 1) if hist else None
            st["avg_ms"] = int(sum(ms for _t, ms, _ok in hist) / len(hist)) if hist else None
            rows.append(st)
        return {"targets": rows, "interval_s": 120, "samples": 60}


# --- templates -------------------------------------------------------------
# A template is a manifest, not a directory: the files are written through the
# same project API the drawer uses, so it works identically on the local
# manager and on the remote node.

TPL = {
    "python-web": {
        "label": "Python web app", "runtime": "python", "kind": "Application",
        "note": "stdlib HTTP app on $PORT, served at /p/<id>/app/",
        "files": {
            "main.py": (
                "import os, json, http.server\n\n"
                "class H(http.server.BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n"
                "        body = json.dumps({'ok': True, 'path': self.path,\n"
                "                           'service': os.environ.get('NEXORA_PROJECT', 'app')}).encode()\n"
                "        self.send_response(200)\n"
                "        self.send_header('Content-Type', 'application/json')\n"
                "        self.send_header('Content-Length', str(len(body)))\n"
                "        self.end_headers()\n"
                "        self.wfile.write(body)\n"
                "    def log_message(self, *a):\n"
                "        pass\n\n"
                "if __name__ == '__main__':\n"
                "    port = int(os.environ.get('PORT', 8080))\n"
                "    http.server.ThreadingHTTPServer(('0.0.0.0', port), H).serve_forever()\n"),
            "requirements.txt": "",
        }},
    "static-site": {
        "label": "Static site", "runtime": "static", "kind": "Website",
        "note": "plain files on /p/<id>/, no process",
        "files": {
            "index.html": (
                "<!doctype html>\n<html lang=\"en\"><head><meta charset=\"utf-8\">\n"
                "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">\n"
                "<title>New site</title>\n<style>body{font:16px/1.6 system-ui;margin:0;\n"
                "display:grid;place-items:center;min-height:100vh;background:#0b0b10;color:#eee}</style>\n"
                "</head><body><main><h1>It is live.</h1>\n"
                "<p>Drop your files in the project file manager.</p></main></body></html>\n"),
        }},
    "telegram-bot": {
        "label": "Telegram bot (polling)", "runtime": "worker", "kind": "Bot",
        "note": "long polling, survives renewals, token from env",
        "files": {
            "main.py": (
                "import os, time, json, urllib.request\n\n"
                "TOKEN = os.environ['BOT_TOKEN']\n"
                "BASE = 'https://api.telegram.org/bot' + TOKEN + '/'\n\n"
                "def call(method, **payload):\n"
                "    data = json.dumps(payload).encode()\n"
                "    req = urllib.request.Request(BASE + method, data=data,\n"
                "                                 headers={'Content-Type': 'application/json'})\n"
                "    with urllib.request.urlopen(req, timeout=30) as r:\n"
                "        return json.loads(r.read())\n\n"
                "def main():\n"
                "    offset = 0\n"
                "    while True:\n"
                "        try:\n"
                "            upd = call('getUpdates', offset=offset, timeout=25).get('result', [])\n"
                "        except Exception:\n"
                "            time.sleep(3)\n"
                "            continue\n"
                "        for u in upd:\n"
                "            offset = u['update_id'] + 1\n"
                "            msg = u.get('message') or {}\n"
                "            chat = (msg.get('chat') or {}).get('id')\n"
                "            if chat and msg.get('text'):\n"
                "                call('sendMessage', chat_id=chat,\n"
                "                     text='alive: ' + msg['text'][:200])\n\n"
                "if __name__ == '__main__':\n"
                "    main()\n"),
            "requirements.txt": "",
        }},
    "worker": {
        "label": "Background worker", "runtime": "worker", "kind": "Worker",
        "note": "no inbound port, supervised, restarts on crash",
        "files": {
            "main.py": (
                "import os, time\n\n"
                "def main():\n"
                "    n = 0\n"
                "    while True:\n"
                "        n += 1\n"
                "        print('tick', n, flush=True)\n"
                "        time.sleep(int(os.environ.get('TICK', 30)))\n\n"
                "if __name__ == '__main__':\n"
                "    main()\n"),
        }},
}


def tpl_list() -> list:
    return [{"name": k, "label": v["label"], "runtime": v["runtime"],
             "kind": v["kind"], "note": v["note"], "files": len(v["files"])}
            for k, v in sorted(TPL.items())]


# --- webhooks --------------------------------------------------------------

def hooks() -> list:
    return list(settings().get("webhooks") or [])


def hook_fire(event: str, data: dict) -> None:
    targets = [h for h in hooks() if h.get("url")
               and (not h.get("events") or event in h["events"])]
    if not targets:
        return

    def send():
        for h in targets:
            url = h["url"]
            kind = (h.get("kind") or "generic").lower()
            if kind == "discord":
                payload = {"content": "**%s** %s" % (event, json.dumps(data)[:1600])}
            elif kind == "telegram" and h.get("chat"):
                payload = None
                text = "%s %s" % (event, json.dumps(data)[:1600])
                url = "https://api.telegram.org/bot%s/sendMessage" % h.get("token", "")
                payload = {"chat_id": h["chat"], "text": text}
            else:
                payload = {"event": event, "at": int(time.time()), "data": data}
            try:
                body = json.dumps(payload).encode()
                req = urllib.request.Request(url, data=body, method="POST",
                                             headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=12) as r:
                    log("webhook %s %s -> %s" % (kind, event, r.status))
            except Exception as e:
                log("webhook %s failed: %s" % (kind, e), "WARN")

    threading.Thread(target=send, daemon=True).start()


# --- totp ------------------------------------------------------------------

def _b32encode(raw: bytes) -> str:
    return base64.b32encode(raw).decode().rstrip("=")


def _b32decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 8)
    return base64.b32decode(text.upper() + pad)


def totp_now(secret: str, step: int = 30, digits: int = 6) -> str:
    counter = int(time.time() // step)
    digest = hmac.new(_b32decode(secret), struct.pack(">Q", counter),
                      hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF
    return str(code % (10 ** digits)).zfill(digits)


def totp_ok(secret: str, code: str, window: int = 1) -> bool:
    code = str(code or "").strip().replace(" ", "")
    if not secret or not code.isdigit():
        return False
    counter = int(time.time() // 30)
    for delta in range(-window, window + 1):
        c = counter + delta
        digest = hmac.new(_b32decode(secret), struct.pack(">Q", c),
                          hashlib.sha1).digest()
        off = digest[-1] & 0x0F
        got = str((struct.unpack(">I", digest[off:off + 4])[0] & 0x7FFFFFFF)
                  % 1000000).zfill(6)
        if hmac.compare_digest(got, code):
            return True
    return False


TOTP_ISSUER = "𝐑ᴜɴ 𝐖ᴀʏ"



# --- public status ---------------------------------------------------------

STATUS_CSS = """
:root{color-scheme:dark light}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;background:#08080c;color:#f1f0f7;
  font:14px/1.6 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  display:flex;flex-direction:column;align-items:center;padding:56px 20px 80px}
.wrap{width:min(760px,100%)}
.head{display:flex;align-items:center;gap:12px;margin-bottom:8px}
.mark{width:12px;height:12px;border-radius:4px;
  background:linear-gradient(140deg,#8474ff,#4fd1b5);box-shadow:0 0 0 4px rgba(132,116,255,.15)}
h1{font-size:24px;margin:0;letter-spacing:-.025em;font-weight:650}
.sub{color:#7f7c92;font-size:13px;margin:0 0 30px}
.banner{display:flex;align-items:center;gap:10px;padding:15px 18px;border-radius:14px;
  border:1px solid rgba(79,209,181,.22);background:rgba(79,209,181,.08);margin-bottom:22px}
.banner.degraded{border-color:rgba(240,180,41,.22);background:rgba(240,180,41,.08)}
.banner.down{border-color:rgba(244,112,127,.22);background:rgba(244,112,127,.08)}
.banner b{font-size:14px}
.dot{width:8px;height:8px;border-radius:50%;background:#4fd1b5;box-shadow:0 0 0 3px rgba(79,209,181,.18)}
.card{border:1px solid rgba(255,255,255,.075);border-radius:16px;background:#101017;
  overflow:hidden;box-shadow:0 8px 24px -8px rgba(0,0,0,.6)}
.row{display:flex;align-items:center;gap:12px;padding:14px 18px;
  border-bottom:1px solid rgba(255,255,255,.05)}
.row:last-child{border-bottom:0}
.row .name{font-weight:600;font-size:13px;min-width:120px}
.row .meta{margin-left:auto;font-family:ui-monospace,Menlo,monospace;font-size:11.5px;color:#7f7c92}
.spark{display:flex;gap:2px;align-items:flex-end;height:18px}
.spark i{width:3px;border-radius:1px;background:#4fd1b5;opacity:.8;display:block}
.spark i.bad{background:#f4707f}
.ok{color:#4fd1b5}.warn{color:#f0b429}.bad{color:#f4707f}
.foot{margin-top:26px;color:#56536a;font-size:11.5px;display:flex;gap:16px;flex-wrap:wrap}
.foot a{color:#7f7c92;text-decoration:none}
.foot a:hover{color:#f1f0f7}
@media(prefers-color-scheme:light){body{background:#f5f4f8;color:#15131f}
  .card{background:#fff;border-color:rgba(20,16,40,.09)}
  .row{border-color:rgba(20,16,40,.06)}.sub,.meta,.foot{color:#6f6a85}}
"""


def status_data(public: bool = False) -> dict:
    up = uptime_state()
    rows = []
    for r in up["targets"]:
        rows.append({"name": r["name"], "ok": bool(r.get("ok")),
                     "state": r.get("state") or ("unknown" if not r.get("at")
                                                 else "up" if r.get("ok") else "down"),
                     "ms": r.get("ms"), "at": r.get("at"),
                     "code": r.get("code"),
                     "uptime_pct": r.get("uptime_pct"),
                     "history": r.get("history", [])[-40:]})
    with LOGS_LOCK:
        recent = list(LOGS)[-200:]
    warns = sum(1 for l in recent if l.get("level") == "WARN")
    errs = sum(1 for l in recent if l.get("level") == "ERROR")
    node = NODE or {}
    projects = [{"id": p.get("id"), "status": p.get("status"),
                 "healthy": bool(p.get("healthy")),
                 "health": (p.get("health") or {}).get("state") or "unknown",
                 "python": p.get("python") or ""}
                for p in (project_list() if not public else [])]
    if public:
        projects = []
    down = [r["name"] for r in rows if r.get("state") == "down"]
    known = [r for r in rows if r.get("state") != "unknown"]
    overall = "operational"
    if not known:
        overall = "unknown"
    elif down:
        overall = "degraded" if len(down) < len(known) else "outage"
    return {
        "ok": True,
        "overall": overall,
        "version": PANEL_VERSION,
        "panel_uptime_s": int(time.time() - START),
        "maintenance": bool(settings().get("maintenance")),
        "announcement": str(settings().get("announcement") or ""),
        "components": rows,
        "node": {"online": bool(node.get("url")),
                 "age_s": int(time.time() - node["at"]) if node.get("at") else None},
        "projects": projects,
        "errors_recent": errs, "warnings_recent": warns,
        "generated": int(time.time()),
    }


def status_page() -> str:
    d = status_data(public=True)
    overall = d["overall"]
    cls = {"operational": "", "unknown": "degraded",
           "degraded": "degraded", "outage": "down"}[overall]
    label = {"operational": "All systems operational",
             "unknown": "Checking components",
             "degraded": "Partial degradation",
             "outage": "Major outage"}[overall]
    rows = []
    for c in d["components"]:
        hist = c.get("history") or []
        bars = "".join('<i class="%s" style="height:%dpx"></i>'
                       % ("bad" if not h["ok"] else "",
                          max(3, min(18, int((h.get("ms") or 0) / 40) + 3)))
                       for h in hist[-34:])
        state = {"up": "operational", "unknown": "no data"}.get(
            c.get("state"), "down")
        colour = {"up": "#4fd1b5", "unknown": "#8b93a7"}.get(
            c.get("state"), "#f4707f")
        pct = c.get("uptime_pct")
        rows.append(
            '<div class="row"><span class="dot" style="background:%s"></span>'
            '<span class="name">%s</span>'
            '<span class="spark">%s</span>'
            '<span class="meta">%s%s</span></div>'
            % (colour, c["name"], bars,
               (("%.1f%% · " % pct) if pct is not None else ""),
               ("%d ms" % c["ms"]) if c.get("ms") else state))
    note = ("<div class='sub'>%s</div>" % d["announcement"]) if d["announcement"] else ""
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>𝐑ᴜɴ 𝐖ᴀʏ — status</title><style>{STATUS_CSS}</style>
<meta http-equiv="refresh" content="60"></head>
<body><div class="wrap">
<div class="head"><span class="mark"></span><h1>𝐑ᴜɴ 𝐖ᴀʏ</h1></div>
<p class="sub">Live status · checked every 120 seconds · renders in {d['panel_uptime_s'] // 3600}h {d['panel_uptime_s'] % 3600 // 60}m</p>
{note}
<div class="banner {cls}"><span class="dot" style="background:{'#4fd1b5' if overall == 'operational' else '#8b93a7' if overall == 'unknown' else '#f0b429' if overall == 'degraded' else '#f4707f'}"></span>
  <b>{label}</b></div>
<div class="card">{''.join(rows)}</div>
<div class="foot">
  <span>v{d['version']}</span>
  <span>{d['warnings_recent']} warnings · {d['errors_recent']} errors in the last 200 log lines</span>
  <a href="/">control centre</a>
  <span>updated {time.strftime('%H:%M:%S', time.gmtime(d['generated']))} UTC</span>
</div>
</div></body></html>"""


SW_JS = "const CACHE_PREFIXES = ['nexora', 'runway', 'zex'];\nself.addEventListener('install', () => self.skipWaiting());\nself.addEventListener('activate', (event) => {\n  event.waitUntil((async () => {\n    try {\n      const keys = await caches.keys();\n      await Promise.all(keys.filter((key) => CACHE_PREFIXES.some((p) => key.toLowerCase().includes(p))).map((key) => caches.delete(key)));\n      await self.registration.unregister();\n      const clients = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });\n      clients.forEach((client) => client.navigate(client.url));\n    } catch (e) {}\n  })());\n});"

RESET_HTML = '<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Reset Run Way</title>\n<style>body{background:#0b0d12;color:#e8ecf7;font:16px system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;margin:0}main{text-align:center;padding:24px}h1{font-size:22px;margin:0 0 10px}p{color:#9aa7c2;margin:0 0 18px}a,button{background:#4f7cff;color:#fff;border:0;border-radius:10px;padding:12px 18px;font:inherit;text-decoration:none;cursor:pointer}</style>\n<main><h1>𝐑ᴜɴ 𝐖ᴀʏ</h1><p id="s">Clearing old panel cache…</p><a href="/">Open panel</a></main>\n<script>(async()=>{try{if(\'serviceWorker\'in navigator){const rs=await navigator.serviceWorker.getRegistrations();await Promise.all(rs.map(r=>r.unregister()));}if(window.caches){const ks=await caches.keys();await Promise.all(ks.map(k=>caches.delete(k)));}if(window.localStorage)localStorage.clear();if(window.sessionStorage)sessionStorage.clear();document.getElementById(\'s\').textContent=\'Cache cleared. Opening fresh panel…\';setTimeout(()=>location.replace(\'/\'),700);}catch(e){document.getElementById(\'s\').textContent=\'Tap Open panel\';}})();</script>'


def maintenance_page() -> str:
    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>𝐑ᴜɴ 𝐖ᴀʏ — maintenance</title><style>%s</style>
<meta http-equiv="refresh" content="120"></head><body><div class="wrap">
<div class="head"><span class="mark"></span><h1>𝐑ᴜɴ 𝐖ᴀʏ</h1></div>
<div class="banner degraded"><b>Maintenance in progress.</b></div>
<p class="sub">The control plane is temporarily closed to requests. Project
traffic on the node is unaffected. This page retries in two minutes.</p>
<div class="foot"><a href="/status">status</a></div>
</div></body></html>""" % STATUS_CSS


class Handler(BaseHTTPRequestHandler):
    server_version = "Nexora/2.0"

    def log_message(self, fmt, *args):
        pass

    def _session_cookie(self, token: str, max_age: int = None) -> str:
        """The session cookie, marked Secure whenever the request is HTTPS.

        Render terminates TLS at the edge and forwards the original scheme in
        X-Forwarded-Proto, so the panel knows the client is on HTTPS even
        though the socket in front of it is plain HTTP. Local staging stays
        non-Secure so a plain-http smoke test can still log in.
        """
        if max_age is None:
            max_age = SESSION_TTL
        proto = str(self.headers.get("X-Forwarded-Proto") or "").lower()
        https = proto == "https" or (not proto and SELF_URL.startswith("https://"))
        secure = "; Secure" if https else ""
        return ("nx_session=%s; Path=/; HttpOnly; SameSite=Lax; "
                "Max-Age=%d%s" % (token, max_age, secure))

    def _page(self, name: str, ctype="text/html; charset=utf-8"):
        """Serve one of the supplied design files byte for byte."""
        file_path = os.path.join(HERE, name)
        if not os.path.isfile(file_path):
            return self._json(404, {"error": "%s missing" % name})
        try:
            body = open(file_path, "rb").read()
        except OSError as e:
            return self._json(500, {"error": str(e)})
        return self._send(200, body, ctype, {"Cache-Control": "no-store"})

    def _redirect(self, to: str):
        return self._send(303, b"", "text/html; charset=utf-8",
                          {"Location": to, "Cache-Control": "no-store"})

    def _send(self, code, body: bytes, ctype="application/json", extra=None):
        # A browser that navigates away mid-response is not a server error.
        # Writing to a closed socket raised BrokenPipeError, which the caller's
        # except block logged as a failure and showed up on the error card.
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            return

    def _json(self, code, obj, extra=None):
        if code >= 400:
            with REQS_LOCK:
                if code >= 500:
                    REQS["errors"] += 1
                else:
                    REQS["client_errors"] = REQS.get("client_errors", 0) + 1
        self._send(code, json.dumps(obj).encode(), "application/json", extra)

    def _origin_ok(self, path: str) -> bool:
        """Did this request come through the edge?

        Only enforced where ORIGIN_ENFORCE is set — a third-party host or a
        tunnel. The edge holds the same secret and stamps every proxied
        request; a leaked tunnel URL finds a wall instead of a login form.
        """
        if not ORIGIN_ENFORCE:
            return True
        if path in ORIGIN_OPEN:
            return True
        # Enforce without a token is a misconfiguration, not a licence to
        # serve. Refuse: a dark origin is visible in the edge health row,
        # an open one is invisible until someone finds it.
        if not ORIGIN_TOKEN:
            return False
        got = self.headers.get("X-Nexora-Origin-Token", "")
        if hmac.compare_digest(got, ORIGIN_TOKEN):
            return True
        # A rotation in progress: the edge has not been republished yet.
        return bool(ORIGIN_TOKEN_PREV
                    and hmac.compare_digest(got, ORIGIN_TOKEN_PREV))

    def _session_token(self) -> str:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "nx_session":
                return v
        return ""

    def _node_ok(self) -> bool:
        """Session, or the node token a runner already holds.

        The AI proxy is for hosts, not people: a runner has the node token and
        no cookie, and giving it an admin session to ask one question would be
        a much larger credential than the job needs.
        """
        if self._authed():
            return True
        expected = (NODE_TOKEN or PANEL_TOKEN or "").strip()
        got = str(self.headers.get("X-Panel-Token", "")).strip()
        if not expected or not got:
            return False
        return hmac.compare_digest(got, expected)

    def _key_scope(self) -> str:
        """The scope of the bearer key on this request, or "" for a cookie."""
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer ws_"):
            return "website"
        if auth.startswith("Bearer nx_"):
            return "master"
        return ""

    _WEBSITE_DENIED = (
        "/api/v1/keys", "/api/v1/settings", "/api/v1/2fa",
        "/api/v1/auth", "/api/v1/node", "/api/v1/render",
        "/api/v1/github", "/api/v1/cloudflare", "/api/v1/ui",
        "/api/v1/edge", "/api/v1/lanes", "/api/v1/devices",
        "/api/v1/secret", "/api/v1/deploy",
    )

    def _scope_denied(self, path: str) -> bool:
        """A website key controls projects, sessions and automation, not the
        panel's own credentials, provider tokens or a root shell."""
        if self._key_scope() != "website":
            return False
        return any(path == p or path.startswith(p + "/")
                   or (p.endswith("s") and path.startswith(p[:-1]))
                   for p in self._WEBSITE_DENIED)

    def _authed(self) -> bool:
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer nx_") or auth.startswith("Bearer ws_"):
            raw = auth[7:].strip()
            bucket = "m:" + raw[-6:]
            if not rate_ok(bucket):
                log("master key rate limit hit", "WARN")
                return False
            if key_check(raw):
                return True
            # A wrong key falls through to the cookie: a browser that sends a
            # stale header should not be logged out of a live session.
        elif auth.startswith("Bearer "):
            # Cookie-blocked browsers keep a session token in localStorage and
            # send it as a bearer header. HttpOnly cookies remain the default.
            if session_valid(auth[7:].strip()):
                return True
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            k, _, v = part.strip().partition("=")
            if k == "nx_session":
                return session_valid(v)
        return False

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    # ---- project routing

    def _project_key_scope(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer nx_") or not PROJECTS:
            return None, None
        token = auth[7:].strip()
        pid, scope = PROJECTS.check_key(token)
        if pid and not rate_ok(pid + ":" + token[-6:]):
            log("rate limit hit for %s" % pid, "WARN")
            return None, None
        return pid, scope

    def _project_route_ok(self, path: str, method: str, pid: str, scope: str) -> bool:
        """A project key may only touch its own project, and only as far as its scope."""
        base = f"/api/v1/projects/{pid}"
        if path != base and not path.startswith(base + "/"):
            return False
        tail = path[len(base):].strip("/")
        parts = [x for x in tail.split("/") if x]
        head = parts[0] if parts else ""
        if head == "keys":
            return scope == "full"
        if head == "action":
            return scope == "full"
        if method == "GET":
            return True
        if method == "POST":
            return scope in ("normal", "full")
        if method == "DELETE":
            return scope == "full"
        return False

    def _node_proxy(self, override: str = ""):
        """Forward the whole request to the node agent, byte for byte."""
        base = node_base()
        q = urllib.parse.urlparse(self.path).query
        url = base + (override or self.path) + (("?" + q) if q and override else "")
        n = int(self.headers.get("Content-Length") or 0)
        data = self.rfile.read(n) if n else None
        req = urllib.request.Request(url, data=data, method=self.command)
        ctype = self.headers.get("Content-Type")
        if ctype:
            req.add_header("Content-Type", ctype)
        # Project traffic is public at the panel but the node only accepts
        # requests that carry its token. Without this every /p/ request was a
        # 401 and a hosted site looked down.
        if NODE_TOKEN:
            req.add_header("X-Node-Token", NODE_TOKEN)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read(8 * 1024 * 1024)
                return self._send(r.status, raw,
                                  r.headers.get("Content-Type", "application/octet-stream"))
        except urllib.error.HTTPError as e:
            return self._send(e.code, e.read()[:65536],
                              e.headers.get("Content-Type", "application/json"))
        except Exception as e:
            return self._json(502, {"error": str(e)})

    def _serve_project(self, path: str):
        """Public surface: /p/<id>/ static files, /p/<id>/app/* proxied."""
        if NODE_REMOTE and node_base():
            # /p/<id>/app/<tail> is the public shape; the project expects
            # /<tail>. Strip it here so an app never learns it is proxied and
            # root-relative links keep working.
            rest = path[len("/p/"):]
            pid, _, tail = rest.partition("/")
            if not project_public(pid) and not self._authed():
                return self._json(403, {"error": "private project"})
            if tail in ("app", "app/") or tail.startswith("app/"):
                if project_runtime(pid) == "python":
                    tail = tail[3:].lstrip("/")
                    return self._node_proxy("/p/%s/%s" % (pid, tail))
            return self._node_proxy()
        if not PROJECTS:
            return self._json(404, {"error": "no projects"})
        rest = path[len("/p/"):]
        pid, _, tail = rest.partition("/")
        rec = PROJECTS.get(pid)
        if not rec:
            return self._json(404, {"error": "unknown project"})
        if not rec.get("public", True) and not self._authed():
            return self._json(403, {"error": "private project"})
        if tail.startswith("app/") and rec["runtime"] == "python":
            return self._proxy(pid, tail[4:])
        rel = tail or "index.html"
        target = PROJECTS.path(pid, rel)
        if os.path.isdir(target):
            rel = (rel.rstrip("/") + "/index.html").lstrip("/")
            target = PROJECTS.path(pid, rel)
        if not os.path.isfile(target):
            return self._json(404, {"error": "not found", "path": rel})
        ext = os.path.splitext(target)[1].lower()
        ctype = {
            ".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
            ".js": "application/javascript; charset=utf-8", ".json": "application/json",
            ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".gif": "image/gif", ".svg": "image/svg+xml", ".webp": "image/webp",
            ".ico": "image/x-icon", ".txt": "text/plain; charset=utf-8",
            ".pdf": "application/pdf", ".woff2": "font/woff2",
        }.get(ext, "application/octet-stream")
        with open(target, "rb") as f:
            return self._send(200, f.read(), ctype)

    def _proxy(self, pid: str, tail: str):
        port = PROJECTS.ports.get(pid)
        if not port:
            return self._json(503, {"error": "project not running"})
        url = f"http://127.0.0.1:{port}/{tail}"
        if self.command == "POST":
            body = self._body()
            data = json.dumps(body).encode()
            req = urllib.request.Request(url, data=data, method="POST",
                                         headers={"Content-Type": "application/json"})
        else:
            req = urllib.request.Request(url, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                raw = r.read()
                return self._send(r.status, raw,
                                  r.headers.get("Content-Type", "application/json"))
        except urllib.error.HTTPError as e:
            return self._send(e.code, e.read(), "application/json")
        except Exception as e:
            return self._json(502, {"error": str(e)})

    def _lanes_update(self, body: dict) -> dict:
        """Enable, disable or annotate a lane. Never deletes one.

        A lane that is removed from the list is a lane the panel has no
        address for, and the one time it matters is the one time it is
        needed. Disable keeps the row and the address.
        """
        cur = [dict(x) for x in (settings().get("lanes") or lane_defaults())]
        by_id = {str(x.get("id")): x for x in cur}

        if isinstance(body.get("lanes"), list):
            # Merge, never replace. A request that names one lane is a request
            # about that lane; dropping every lane it did not mention is how a
            # routine enable quietly deletes the addresses the panel needs.
            for raw in body["lanes"]:
                if not isinstance(raw, dict) or not raw.get("id"):
                    continue
                lid = str(raw["id"])[:24]
                row = by_id.get(lid)
                if row is None:
                    row = {"id": lid, "name": lid, "kind": "generic"}
                    cur.append(row)
                    by_id[lid] = row
                for k in ("name", "kind", "note", "url"):
                    if raw.get(k) is not None:
                        row[k] = str(raw[k])[:200]
                if "enabled" in raw:
                    row["enabled"] = bool(raw["enabled"])

        lid = str(body.get("id") or "").strip()
        if lid:
            row = by_id.get(lid)
            if row is None:
                return {"error": "unknown lane " + lid, "lanes": cur}
            if "enabled" in body:
                row["enabled"] = bool(body["enabled"])
            for k in ("name", "note", "url", "kind"):
                if body.get(k) is not None:
                    row[k] = str(body[k])[:200]

        with STORE_LOCK:
            STORE["settings"]["lanes"] = cur
        store_save(force=True)
        _LANES_CACHE.clear()
        log("lanes updated: " + (lid or "%d rows" % len(cur)))
        return lanes_state(ttl=0)

    def _project(self, pid: str):
        rec = None
        if PROJECTS:
            try:
                rec = PROJECTS.get(pid)
            except Exception:
                rec = None
        if rec:
            return rec
        # While the node is away, the last known record is still readable.
        # The row is marked stale by project_list(), so the UI can say so.
        for row in project_list():
            if str(row.get("id")) == pid and row.get("stale"):
                return row
        return None

    def do_HEAD(self):
        # Uptime monitors and curl -I use HEAD. BaseHTTPRequestHandler answers
        # 501 for it, which the edge turns into a 502 and the panel looks down.
        path = urllib.parse.urlparse(self.path).path
        if not self._origin_ok(path):
            return self._send(403, b"", "application/json", {})
        if path in ("/", "/login", "/project", "/classic",
                    "/status", "/api/v1/status", "/api/v1/health"):
            return self._send(200, b"", "text/html; charset=utf-8",
                              {"Cache-Control": "no-store"})
        return self._send(405, b"", "application/json", {})

    def do_OPTIONS(self):
        # Browser clients and OpenAI SDKs preflight /v1. Answer without a body.
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers",
                         "Authorization, Content-Type, X-Requested-With")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Max-Age", "86400")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        with REQS_LOCK:
            REQS["total"] += 1
            REQS["get"] += 1
            REQS["last"] = time.time()
        path = urllib.parse.urlparse(self.path).path

        if path == "/sw.js":
            return self._send(200, SW_JS.encode("utf-8"),
                              "application/javascript; charset=utf-8",
                              {"Cache-Control": "no-store",
                               "Service-Worker-Allowed": "/"})
        if path in ("/reset", "/reset.html"):
            return self._send(200, RESET_HTML.encode("utf-8"),
                              "text/html; charset=utf-8",
                              {"Cache-Control": "no-store"})

        if not self._origin_ok(path):
            return self._json(403, {"error": "origin token required"})

        if self._scope_denied(path):
            return self._json(403, {"error": "this key controls projects, sessions "
                                             "and automation only", "scope": "website"})

        if (settings().get("maintenance") and not self._authed()
                and not path.startswith(("/api/v1/health", "/status",
                                         "/api/v1/status", "/assets/",
                                         "/api/v1/auth/",
                                         "/login"))):
            return self._send(503, maintenance_page().encode("utf-8"),
                              "text/html; charset=utf-8",
                              {"Cache-Control": "no-store", "Retry-After": "120"})

        # AI + proxy routes. Dispatch is isolated: any failure inside is
        # answered as a 502 for that request and the panel keeps serving.
        if airoutes is not None and path.startswith(
                ("/api/v1/ai/", "/api/v1/proxies", "/v1/")):
            if airoutes.handle(self, path, "GET"):
                return

        # ---- new shell: supplied designs, same authoritative backend ------
        # The three supplied pages are served as files, not rebuilt from
        # templates: the design files stay the design. Only /classic keeps the
        # old index.html + ui.js pair, so a cutover is one URL away from rollback.
        if path in ("/login", "/login.html"):
            return self._page("login.html")
        if path in ("/", "/index.html"):
            if not self._authed():
                return self._redirect("/login")
            return self._page("verdant.html")
        if path in ("/project", "/project/"):
            if not self._authed():
                return self._redirect("/login")
            return self._page("project.html")
        if path in ("/classic", "/classic/"):
            if not self._authed():
                return self._redirect("/login")
            page = ui_page()
            if not page:
                return self._json(500, {"error": "index.html missing"})
            return self._send(200, page.encode("utf-8"),
                              "text/html; charset=utf-8",
                              {"Cache-Control": "no-store",
                               "X-Nexora-Ui-Rev": str(ui_bundle()["rev"])})
        if path in ("/verdant.js", "/project.js"):
            if not self._authed():
                return self._json(401, {"error": "auth"})
            name = path.lstrip("/")
            file_path = os.path.join(HERE, name)
            if not os.path.isfile(file_path):
                return self._json(404, {"error": "missing"})
            return self._send(200, open(file_path, "rb").read(),
                              "application/javascript; charset=utf-8",
                              {"Cache-Control": "no-store"})
        if path.startswith("/assets/"):
            # Panel-owned assets. Only files that live directly in HERE and
            # carry an allowlisted extension are reachable; no traversal.
            name = path[len("/assets/"):]
            if "/" in name or name.startswith(".") or ".." in name:
                return self._json(404, {"error": "missing"})
            asset = os.path.join(HERE, name)
            ext = os.path.splitext(name)[1].lower()
            types = {".webp": "image/webp", ".png": "image/png",
                     ".jpg": "image/jpeg", ".svg": "image/svg+xml",
                     ".ico": "image/x-icon", ".css": "text/css; charset=utf-8",
                     ".js": "application/javascript; charset=utf-8",
                     ".json": "application/json"}
            stored = ui_asset(name)
            if stored is not None and ext in types:
                return self._send(200, stored.encode("utf-8"), types[ext],
                                  {"Cache-Control": "no-store"})
            if ext not in types or not os.path.isfile(asset):
                return self._json(404, {"error": "missing"})
            return self._send(200, open(asset, "rb").read(), types[ext],
                              {"Cache-Control": "public, max-age=3600"})
        if path == "/ui.js":
            return self._send(200, ui_script().encode("utf-8"),
                              "application/javascript; charset=utf-8",
                              {"Cache-Control": "no-store",
                               "X-Nexora-Ui-Rev": str(ui_bundle()["rev"])})
        if path in ("/live.js", "/app.js"):
            asset = os.path.join(HERE, path.lstrip("/"))
            if not os.path.exists(asset):
                return self._json(404, {"error": "missing"})
            return self._send(200, open(asset, "rb").read(),
                              "application/javascript; charset=utf-8",
                              {"Cache-Control": "no-store"})
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if path.startswith("/p/"):
            return self._serve_project(path)
        if path == "/api/v1/node/pythons":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            rows = PROJECTS.pythons() if (PROJECTS and hasattr(PROJECTS, "pythons")) else []
            return self._json(200, {"pythons": rows, "supported": bool(rows)})

        if path == "/api/v1/node/enroll":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            rows = [{"key": k, "lane": v.get("lane"), "at": v.get("at")}
                    for k, v in lane_keys().items()]
            return self._json(200, {"keys": sorted(rows, key=lambda r: r["at"])})

        if path == "/api/v1/lane/handoff":
            tok = str(self.headers.get("X-Panel-Token", "")) or \
                (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                 .get("token") or [""])[0]
            expected = NODE_TOKEN or PANEL_TOKEN
            if expected and not hmac.compare_digest(tok, expected):
                return self._json(401, {"error": "bad token"})
            rows = handoff_prune()
            out = [{k: r[k] for k in ("job", "lane", "at", "expires", "bytes")}
                   for r in rows.values()]
            return self._json(200, {"jobs": sorted(out, key=lambda r: r["at"])})

        if path.startswith("/api/v1/lane/handoff/"):
            tok = str(self.headers.get("X-Panel-Token", "")) or \
                (urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                 .get("token") or [""])[0]
            expected = NODE_TOKEN or PANEL_TOKEN
            if expected and not hmac.compare_digest(tok, expected):
                return self._json(401, {"error": "bad token"})
            job = path[len("/api/v1/lane/handoff/"):].strip("/")
            row = handoff_get(job)
            if not row:
                return self._json(404, {"error": "no such job", "job": job})
            return self._json(200, row)

        if path.startswith("/api/v1/node/boot/"):
            tail = path[len("/api/v1/node/boot/"):].strip("/")
            if not tail.endswith("/sh"):
                return self._json(404, {"error": "not found"})
            lane = lane_key_lane(tail[:-3].strip("/"))
            if not lane:
                return self._json(404, {"error": "unknown lane key"})
            script = boot_script(lane)
            return self._send(200, script.encode("utf-8"),
                              "text/x-shellscript; charset=utf-8",
                              {"Cache-Control": "no-store"})

        if path.startswith("/api/v1/node/") and path not in (
                "/api/v1/node/template", "/api/v1/node/prune",
                "/api/v1/node/poll", "/api/v1/node/channels",
                "/api/v1/node/bootstrap", "/api/v1/node/progress"):
            if not self._authed():
                return self._json(401, {"error": "auth"})
            if path == "/api/v1/node/exec":
                # A shell on the node is root with a 12-hour session. When 2FA
                # is configured, the cookie alone is not enough: ask for a live
                # code on the request itself, so a stolen cookie cannot exec.
                sec = str(settings().get("totp_secret") or "")
                if sec and not totp_ok(sec, str(self.headers.get("X-2FA-Code") or "")):
                    return self._json(401, {"error": "2FA code required for shell",
                                            "totp": True})
            rest = path[len("/api/v1/node"):]
            q = urllib.parse.urlparse(self.path).query
            pin = ""
            if q:
                pairs = urllib.parse.parse_qsl(q, keep_blank_values=True)
                keep = [(k, v) for k, v in pairs if k != "lane"]
                pin = next((v for k, v in pairs if k == "lane"), "")
                q = urllib.parse.urlencode(keep)
            code, data = node_forward(rest + ("?" + q if q else ""),
                                      node_id=pin)
            if rest == "/health":
                code, data = node_health_enrich(code, data)
            return self._json(code, data)
        if path == "/api/v1/node/bootstrap":
            # A scheduled runner has no cookie and no secret — only the node
            # token it already holds, which is strictly more power than the
            # code it is asking for. Without this, every cron run was an
            # AI-only lane that hosted nothing.
            if not self._node_ok():
                return self._json(401, {"error": "auth"})
            lane = str(body.get("lane") or "lightning")[:24]
            ttl = int(body.get("ttl") or 900)
            code = bootstrap_mint(max(60, min(ttl, 3600)), lane=lane)
            base = (SELF_URL or "").rstrip("/") or "https://" + str(
                self.headers.get("Host") or "")
            return self._json(200, {
                "code": code, "lane": lane, "ttl_s": ttl,
                "paste": "curl -sL %s/api/v1/bootstrap/%s/sh | bash" % (base, code),
                "note": "single use, dies in %d minutes" % (ttl // 60)})
        if path.startswith("/api/v1/bootstrap/"):
            tail = path[len("/api/v1/bootstrap/"):].strip("/")
            if tail.endswith("/sh"):
                code = tail[:-3].strip("/")
                script = bootstrap_script(code)
                if not script:
                    return self._json(404, {"error": "bad or expired code"})
                return self._send(200, script.encode("utf-8"),
                                  "text/x-shellscript; charset=utf-8",
                                  {"Cache-Control": "no-store"})
            payload = bootstrap_take(tail)
            if not payload:
                return self._json(404, {"error": "bad or expired code"})
            return self._json(200, payload)
        if path == "/api/v1/term":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            with TERM_LOCK:
                sessions = [{"session": k, "cwd": v["cwd"] or "/root",
                             "history": v["history"][-20:]} for k, v in TERM.items()]
            return self._json(200, {"sessions": sessions})
        if path == "/status":
            return self._send(200, status_page().encode("utf-8"),
                              "text/html; charset=utf-8",
                              {"Cache-Control": "no-store"})
        if path == "/api/v1/status":
            return self._json(200, status_data(public=True))
        if path == "/api/v1/audit":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, {"rows": audit_list(300),
                                    "held": len(AUDIT), "cap": AUDIT.maxlen})
        if path == "/api/v1/uptime":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, uptime_state())
        if path == "/api/v1/templates":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, {"templates": tpl_list()})
        if path == "/api/v1/history":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            sid = RENDER_SERVICES.get("nexora-cloud")
            code, data = render_call(f"/services/{sid}/deploys?limit=20")
            rows = []
            for item in (data if isinstance(data, list) else []):
                d = item.get("deploy", item)
                rows.append({"id": d.get("id"), "status": d.get("status"),
                             "created": d.get("createdAt"),
                             "finished": d.get("finishedAt"),
                             "commit": (d.get("commit") or {}).get("id"),
                             "message": (d.get("commit") or {}).get("message")})
            return self._json(200, {"deploys": rows, "count": len(rows)})
        if path == "/api/v1/2fa":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            sec = str(settings().get("totp_secret") or "")
            return self._json(200, {"enabled": bool(sec), "issuer": TOTP_ISSUER,
                                    "digits": 6, "step": 30})
        if path == "/api/v1/webhooks":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, {"hooks": hooks()})
        if path == "/api/v1/cloudflare":
            out = cf_state()
            out["worker_exists"] = False
            try:
                aid = cf_account()
                if aid:
                    code, _d = cf_call(f"/accounts/{aid}/workers/scripts/{CF_WORKER}",
                                       parse=False)
                    out["worker_exists"] = code == 200
            except Exception:
                pass
            return self._json(200, out)
        if path == "/api/v1/cloudflare/site":
            html = cf_site()
            return self._json(200, {
                "html": html,
                "custom": bool((settings().get("site_html") or "").strip()),
                "bytes": len(html)})
        if path == "/api/v1/janitor":
            with LOGS_LOCK:
                held = len(LOGS)
            return self._json(200, {
                "last": LAST_CLEAN,
                "every_s": int(settings().get("cleanup_seconds", 300)),
                "log_cap": LOG_CAP, "logs_held": held,
                "tmp_bytes": dir_bytes(TMPDIR),
                "upload_sessions": len(UPLOADS)})
        if path == "/api/v1/render":
            code, data = render_call("/services?limit=100")
            rows = []
            for item in (data if isinstance(data, list) else []):
                svc = item.get("service", item)
                rows.append({"id": svc.get("id"), "name": svc.get("name"),
                             "type": svc.get("type"),
                             "suspended": svc.get("suspended"),
                             "url": (svc.get("serviceDetails") or {}).get("url"),
                             "repo": svc.get("repo")})
            return self._json(200, {"count": len(rows), "services": rows,
                                    "panel_service": RENDER_SERVICES.get("nexora-cloud")})
        if path == "/api/v1/docs":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            try:
                with open(DOCS_PATH, "r", encoding="utf-8") as f:
                    text = f.read()
            except OSError:
                return self._json(404, {"error": "docs.md is not deployed"})
            return self._json(200, {"markdown": text, "bytes": len(text.encode()),
                                    "updated": int(os.path.getmtime(DOCS_PATH)),
                                    "panel": PANEL_VERSION})
        if path == "/api/v1/docs/raw":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            try:
                with open(DOCS_PATH, "rb") as f:
                    raw = f.read()
            except OSError:
                return self._json(404, {"error": "docs.md is not deployed"})
            return self._send(200, raw, "text/markdown; charset=utf-8",
                              {"Cache-Control": "no-store"})
        if path == "/api/v1/health":
            return self._json(200, {"ok": True, "panel": PANEL_VERSION,
                                    "standby": STANDBY,
                                    "instance": LEADER_ID,
                                    "leader": _LEASE.get("owner") or "",
                                    "writes": is_leader(),
                                    "lease_age_s": int(time.time() - _LEASE_AT)
                                                   if _LEASE_AT else -1,
                                    "uptime_s": int(time.time() - START)})

        # A cheap public answer lets the UI avoid probing /state before login
        # (which produced a visible 401 in the browser console on every visit).
        if path == "/api/v1/auth/status":
            return self._json(200, {"authed": bool(self._authed())})

        # ---- readiness: one probe that says whether the panel can work ----
        if path == "/api/v1/ready":
            return self._json(200 if ready_report()["ok"] else 503, ready_report())

        if path in ("/studio", "/studio/"):
            return self._send(200, STUDIO_PAGE.encode("utf-8"),
                              "text/html; charset=utf-8",
                              {"Cache-Control": "no-store"})

        if path == "/api/v1/ui":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, ui_state())

        if path == "/api/v1/changelog":
            return self._json(200, {"version": PANEL_VERSION,
                                    "releases": CHANGELOG})

        # ---- the panel-hosted site: no Cloudflare required ---------------
        if path in ("/site", "/site/"):
            html = str(settings().get("site_html") or "").strip()
            if not html:
                html = default_site()
            return self._send(200, html.encode("utf-8"),
                              "text/html; charset=utf-8",
                              {"Cache-Control": "public, max-age=60"})

        if path == "/api/v1/auth/devices":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, {"devices": device_rows()})

        if path == "/api/v1/logs/stream":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._sse()
        if not self._authed():
            pid_k, scope_k = self._project_key_scope()
            if not (pid_k and self._project_route_ok(path, "GET", pid_k, scope_k)):
                return self._json(401, {"error": "auth"})

        if path == "/api/v1/state":
            return self._json(200, {
                "base_url": SELF_URL or f"http://127.0.0.1:{PORT}",
                "node": {"url": NODE.get("url") or "", "user": NODE.get("user") or "",
                         "pass": NODE.get("pass") or "", "host": NODE.get("host") or "",
                         "at": NODE.get("at") or 0,
                         "sessions": sorted((NODE.get("_sessions") or {}).values(),
                                            key=lambda x: x.get("at") or 0,
                                            reverse=True)[:5]},
                "projects": project_list(), "stats": stats(),
                "logs": list(LOGS)[-120:], "endpoints": ENDPOINTS,
                "settings": settings_public(),
            })
        if path == "/api/v1/logs":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            n = max(1, min(4000, int((q.get("n") or ["500"])[0] or 500)))
            since = int((q.get("since") or ["0"])[0] or 0)
            with LOGS_LOCK:
                rows = list(LOGS)
            if since:
                rows = [e for e in rows if int(e.get("t") or 0) >= since]
            return self._json(200, {"logs": rows[-n:], "held": len(LOGS)})
        if path == "/api/v1/sessions":
            return self._json(200, {"sessions": session_rows(self._session_token()),
                                    "ttl_s": SESSION_TTL})
        if path == "/api/v1/projects":
            return self._json(200, {"projects": project_list()})
        if path.startswith("/api/v1/projects/"):
            parts = [x for x in path.split("/") if x][3:]
            pid = parts[0] if parts else ""
            tail = parts[1:]
            rec = self._project(pid)
            if not rec:
                return self._json(404, {"error": "unknown project"})
            if not tail:
                return self._json(200, {"project": rec})
            if tail[0] == "health":
                if hasattr(PROJECTS, "health"):
                    return self._json(200, PROJECTS.health(pid))
                return self._json(503, {"error": "node agent too old for health"})
            if tail[0] == "deps":
                if hasattr(PROJECTS, "deps_info"):
                    try:
                        return self._json(200, PROJECTS.deps_info(pid))
                    except ValueError as e:
                        return self._json(400, {"error": str(e)})
                return self._json(503, {"error": "node agent too old for deps"})
            if tail[0] == "logs" and len(tail) > 1 and tail[1] == "tail":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                n = max(1, min(2000, int((q.get("n") or ["400"])[0] or 400)))
                online = (not NODE_REMOTE) or node_fresh()
                if hasattr(PROJECTS, "logtail"):
                    return self._json(200, {
                        "logs": PROJECTS.logtail(pid, n),
                        "project": pid, "source": "runtime.log",
                        "online": online,
                        "note": "" if online else "node is offline; this is the last known tail"})
                return self._json(200, {"logs": PROJECTS.logs(pid, n),
                                        "project": pid, "source": "ring",
                                        "online": online})
            if tail[0] == "logs":
                online = (not NODE_REMOTE) or node_fresh()
                return self._json(200, {"logs": PROJECTS.logs(pid, 300),
                                        "project": pid, "source": "ring",
                                        "online": online,
                                        "note": "" if online else "node is offline; ring may be empty"})
            if tail[0] == "files" and len(tail) == 1:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                try:
                    return self._json(200, PROJECTS.files(pid, (q.get("path") or [""])[0]))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})
            if tail[0] == "files" and len(tail) > 1 and tail[1] == "raw":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                name, raw = PROJECTS.read_file(pid, (q.get("path") or [""])[0])
                if raw is None:
                    return self._json(404, {"error": "not found"})
                return self._send(200, raw, "application/octet-stream",
                                  {"Content-Disposition": f'attachment; filename="{name}"'})
            if tail[0] == "data" and len(tail) > 1:
                return self._json(200, {"collection": tail[1],
                                        "data": PROJECTS.data_get(pid, tail[1])})
            if tail[0] == "keys":
                merged = [k for k in key_list() if k.get("project") == pid]
                if PROJECTS:
                    merged += [k for k in PROJECTS.all_keys() if k.get("project") == pid]
                return self._json(200, {"keys": merged})
            if tail[0] == "stats":
                return self._json(200, PROJECTS.proc_stats(pid))
            if tail[0] == "scan":
                try:
                    return self._json(200, PROJECTS.scan(pid))
                except ValueError as e:
                    return self._json(400, {"error": str(e)})

        if path == "/api/v1/keys":
            merged = key_list() + (PROJECTS.all_keys() if PROJECTS else [])
            return self._json(200, {"keys": merged})

        # ---- bots: projects seen through the supervisor ------------------
        if path == "/api/v1/bots" or path == "/api/v1/bots/":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, {"bots": bot_rows()})
        if path.startswith("/api/v1/bots/"):
            if not self._authed():
                return self._json(401, {"error": "auth"})
            rest = path[len("/api/v1/bots/"):].strip("/")
            pid, _, tail = rest.partition("/")
            row = bot_one(pid)
            if row is None:
                return self._json(404, {"error": "unknown bot"})
            if tail == "logs":
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                n = min(2000, max(1, int((q.get("n") or ["200"])[0] or 200)))
                if row.get("runtime") == "external":
                    # No local process means no stdout ring. Return the panel
                    # lines that mention this node, and say where stdout lives,
                    # instead of an empty list that looks like "no output".
                    with LOGS_LOCK:
                        mine = [e for e in list(LOGS)
                                if pid in str(e.get("msg") or "").lower()
                                or (pid == "kaggle-node" and
                                    "node" in str(e.get("msg") or "").lower())]
                    return self._json(200, {
                        "id": pid, "logs": mine[-n:],
                        "source": "panel",
                        "online": bool(row.get("reachable", True)),
                        "note": ("External runtime: process stdout lives on %s, "
                                 "not in the panel ring. These are the panel's "
                                 "own node events." % ("Kaggle" if pid == "kaggle-node" else "Render")),
                    })
                return self._json(200, {
                    "id": pid, "logs": PROJECTS.logs(pid, n),
                    "source": "node",
                    "online": (not NODE_REMOTE) or node_fresh(),
                })
            return self._json(200, row)

        if path == "/api/v1/settings":
            return self._json(200, {"settings": settings_public()})
        if path == "/api/v1/node/template":
            text = notebook_text()
            return self._json(200, {
                "bytes": len(text),
                "rendered": bool(text),
                "secrets": {
                    "github": bool(GH_PAT), "kaggle": bool(KAGGLE_KEY),
                    "panel_url": bool(SELF_URL),
                },
                "missing": [k for k, v in {
                    "GH_PAT": GH_PAT, "KAGGLE_KEY": KAGGLE_KEY}.items() if not v],
            })
        if path == "/api/v1/kaggle/status":
            slots = []
            for ref in node_slots():
                _c, d = kaggle_status_ref(ref, ttl=15)
                slots.append({"ref": ref,
                              "status": (d.get("status") if isinstance(d, dict)
                                         else str(d)) or "?"})
            live = [s for s in slots if s["status"].upper() == "RUNNING"]
            return self._json(200, {"code": 200,
                                    "status": slots[0]["status"],
                                    "ref": slots[0]["ref"],
                                    "live": live[0]["ref"] if live else "",
                                    "cool_left": kaggle_cool(),
                                    "slots": slots})
        if path == "/api/v1/runtime/sessions":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            out = session_ab_summary()
            out["ref_a"] = kaggle_ref()
            out["ref_b"] = kaggle_ref_b()
            out["kaggle_ref"] = kaggle_ref()
            out["cool_left"] = kaggle_cool()
            out["node_url"] = NODE.get("url") or ""
            out["node_host"] = NODE.get("host") or ""
            out["node_at"] = NODE.get("last_seen") or 0
            return self._json(200, out)
        if path == "/api/v1/metrics":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            want = (q.get("probes") or ["1"])[0] not in ("0", "false", "no")
            return self._json(200, {
                "now": monitor.sample(),
                "series": monitor.series(240),
                "probes": monitor.probes(SELF_URL) if want else [],
            })
        if path == "/api/v1/errors":
            with LOGS_LOCK:
                bad = [e for e in LOGS if e["level"] in ("WARN", "ERROR")][-200:]
            return self._json(200, {"errors": bad, "count": len(bad)})
        if path == "/api/v1/processes":
            return self._json(200, {"processes": monitor.processes(20)})
        if path == "/api/v1/storage":
            return self._json(200, monitor.storage(TMPDIR, HERE))
        if path == "/api/v1/backends":
            return self._json(200, {"backends": backends()})
        if path == "/api/v1/about":
            try:
                return self._json(200, about())
            except Exception as e:
                import traceback
                log(f"about failed: {e}", "ERROR")
                log(traceback.format_exc().splitlines()[-1][:200], "ERROR")
                return self._json(500, {"error": str(e)})
        if path == "/api/v1/sync":
            return self._json(200, sync_report())
        if path == "/api/v1/lanes":
            return self._json(200, lanes_state())
        if path.startswith("/api/v1/lanes/") and path.endswith("/stats"):
            if not self._authed():
                return self._json(401, {"error": "auth"})
            lid = path[len("/api/v1/lanes/"):-len("/stats")].strip("/")
            want = urllib.parse.parse_qs(
                urllib.parse.urlparse(self.path).query).get("probe", ["1"])
            try:
                out = lane_stats(lid, probe=want[0] not in ("0", "no", "false"))
            except Exception as e:
                log("lane stats %s: %s" % (lid, str(e)[:160]), "WARN")
                return self._json(502, {"error": str(e)[:200], "id": lid})
            if not out:
                return self._json(404, {"error": "unknown lane", "id": lid})
            return self._json(200, out)
        if path.startswith("/api/v1/lanes/") and path.endswith("/diag"):
            # Ask the lane about itself instead of inferring from timeouts.
            # The answer comes from the runner, not the agent, so a dead
            # agent still produces a diagnosis.
            if not self._authed():
                return self._json(401, {"error": "auth"})
            lid = path[len("/api/v1/lanes/"):-len("/diag")].strip("/")
            code, out = lane_direct_call(lid, "/__diag", 35)
            # A runner that predates /__diag forwards it to its agent, and the
            # agent has no such route, so the answer is a 404 body. Saying
            # "did not answer" there sends the reader looking for a dead host
            # when the host is fine and the notebook text is old. This has to
            # be checked before the code test, because the runner reports the
            # agent's 404 as the answer's status.
            body_text = str((out or {}).get("error")
                            if isinstance(out, dict) else out).lower()
            if "not found" in body_text or body_text.strip() == "404":
                return self._json(502, {"error": "runner predates /__diag",
                                        "lane": lid, "detail": str(out)[:200],
                                        "hint": "the lane is alive and taking work; "
                                                "only the self-heal routes are missing. "
                                                "One save of the notebook lands them."})
            if code != 200 or not isinstance(out, dict):
                return self._json(502, {"error": "lane did not answer",
                                        "lane": lid, "detail": str(out)[:300]})
            # _poll_wait already decodes the runner's answer, so `out` is the
            # diag itself. Unwrap only if a runner handed back its envelope.
            if "out" in out and "code" in out and "port" not in out:
                try:
                    return self._json(200, json.loads(out.get("out") or "{}"))
                except Exception:
                    pass
            return self._json(200, out)
        if path == "/api/v1/node/progress":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, {"progress": boot_progress_rows()})
        if path == "/api/v1/node/channels":
            return self._json(200, {"channels": node_poll_channels(),
                                    "online": node_poll_online(),
                                    "window": POLL_WINDOW})
        if path == "/api/v1/deployments":
            return self._json(200, {"deployments": deployments()})
        if path == "/api/v1/files":
            return self._json(200, {"files": files()})
        if path == "/api/v1/notify":
            topic = settings().get("ntfy_topic") or NTFY_TOPIC
            return self._json(200, {"topic": topic, "url": f"https://ntfy.sh/{topic}"})
        if path == "/api/v1/clean":
            return self._json(200, cleanup())
        if path == "/api/v1/system":
            return self._json(200, system_facts())
        if path == "/api/v1/endpoints":
            return self._json(200, {
                "count": len(ENDPOINTS_SPEC),
                "endpoints": [{"method": m, "path": p, "auth": a, "what": w}
                              for m, p, a, w in ENDPOINTS_SPEC]})
        if path == "/api/v1/actions":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, actions_runs(limit=10))

        if path == "/api/v1/model/list":
            if not self._node_ok():
                return self._json(401, {"error": "auth"})
            return self._json(200, gemini_models())

        if path == "/api/v1/github":
            out = github_state()
            out["budget"] = fallback_budget()
            return self._json(200, out)
        if path == "/api/v1/backup":
            return self._json(200, {
                "repo": GH_REPO, "branch": "main",
                "mirror": "" if GH_REPO == "YOURNAME/spotifyplayxbot" else GH_REPO,
                "node_sessions": len(NODE.get("_sessions") or {}),
                "last_sync": NODE.get("_synced_at") or 0,
            })
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        with REQS_LOCK:
            REQS["total"] += 1
            REQS["post"] += 1
            REQS["last"] = time.time()
        path = urllib.parse.urlparse(self.path).path
        # A hosted web app owns its own POST endpoints. Route public project
        # traffic before the admin origin check: the browser talking to a
        # user's site is not an admin, and the panel adds the node token when
        # it forwards the request.
        if path.startswith("/p/"):
            return self._serve_project(path)
        if not self._origin_ok(path):
            return self._json(403, {"error": "origin token required"})
        if self._scope_denied(path):
            return self._json(403, {"error": "this key controls projects, sessions "
                                             "and automation only", "scope": "website"})
        body = self._body()

        # ---- public webhook ingress: the token is the credential ----------
        # Telegram, GitHub, a cron box — anything that can POST can wake a bot.
        if path.startswith("/api/v1/hooks/") and path != "/api/v1/hooks/mint":
            token = path[len("/api/v1/hooks/"):].strip("/")
            row = hook_tokens().get(token)
            if not row:
                return self._json(404, {"error": "unknown hook"})
            pid = str(row.get("project") or "")
            action = str(body.get("action") or "restart")
            try:
                out = bot_action(pid, action, body)
            except Exception as e:
                return self._json(500, {"error": str(e)})
            log(f"hook {pid}: {action} from {self.client_address[0]}")
            return self._json(200, {"ok": True, "project": pid, "action": action,
                                    "result": out})
        if path == "/api/v1/hooks/mint":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            pid = str(body.get("project") or body.get("id") or "")
            return self._json(200, hook_mint(pid))
        if path.startswith("/api/v1/bots/"):
            if not self._authed():
                return self._json(401, {"error": "auth"})
            rest = path[len("/api/v1/bots/"):].strip("/")
            pid, _, tail = rest.partition("/")
            if tail not in ("action", ""):
                return self._json(404, {"error": "missing"})
            action = str(body.get("action") or "restart")
            try:
                out = bot_action(pid, action, body)
            except Exception as e:
                return self._json(500, {"error": str(e)})
            # bot_action reports managed failures in-band. Returning 200 for
            # those made every button look successful while nothing started.
            if isinstance(out, dict) and (out.get("error") or out.get("ok") is False):
                return self._json(409, {
                    "error": out.get("error") or "bot action failed",
                    "hint": out.get("hint") or "",
                    "bot": bot_one(pid), "result": out})
            return self._json(200, {"ok": True, "bot": bot_one(pid), "result": out})

        if airoutes is not None and path.startswith(
                ("/api/v1/ai/", "/api/v1/proxies", "/v1/")):
            if airoutes.handle(self, path, "POST", body):
                return

        if path == "/api/v1/model/ask":
            # A runner holds the node token and nothing else. It asks the panel
            # for a completion so the key never has to live in the workflow.
            if not self._node_ok():
                return self._json(401, {"error": "auth"})
            out = gemini_call(str(body.get("prompt") or ""),
                              str(body.get("model") or ""),
                              int(body.get("max_tokens") or 512))
            return self._json(200 if out.get("ok") else 502, out)

        if path == "/api/v1/actions/dispatch":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            out = actions_dispatch(int(body.get("minutes") or 340),
                                   str(body.get("prompt") or ""))
            return self._json(200 if out.get("ok") else 502, out)

        if path == "/api/v1/actions/mirror":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, mirror_ai_lane(force=bool(body.get("force"))))

        if path == "/api/v1/github/dispatch":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            wf = str(body.get("workflow") or "fallback.yml")
            inputs = dict(body.get("inputs") or {})
            budget = fallback_budget()
            if not budget.get("ok"):
                return self._json(429, {
                    "error": f"fallback budget spent: {budget['used']} of {budget['cap']} min",
                    "budget": budget})
            minutes = int(body.get("minutes") or 90)
            inputs.setdefault("minutes", str(min(180, max(15, minutes))))
            inputs.setdefault("code", bootstrap_mint())
            return self._json(200, gh_dispatch(wf, str(body.get("ref") or "main"), inputs))
        if path == "/api/v1/github/cancel":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, gh_cancel_all())
        if path == "/api/v1/backup":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            code, data = gh_call(f"/repos/{GH_REPO}/commits?per_page=1")
            latest = ((data[0] if isinstance(data, list) and data else {}) or {})
            return self._json(200, {
                "ok": code == 200,
                "latest": latest.get("sha", "")[:8],
                "at": (latest.get("commit") or {}).get("committer", {}).get("date", ""),
            })

        if path == "/api/v1/term":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            cmd = str(body.get("cmd") or "").strip()
            if not cmd:
                return self._json(400, {"error": "cmd required"})
            sid = str(body.get("session") or "default")[:40]
            try:
                return self._json(200, term_run(sid, cmd,
                                                min(600, int(body.get("timeout") or 120))))
            except Exception as e:
                return self._json(502, {"error": str(e)})
        if path == "/api/v1/term/reset":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            sid = str(body.get("session") or "default")[:40]
            with TERM_LOCK:
                TERM[sid] = {"cwd": "", "history": []}
            return self._json(200, {"session": sid, "cwd": "/root"})
        if path.startswith("/api/v1/projects/") and "/upload" in path:
            if not self._authed():
                return self._json(401, {"error": "auth"})
            bits = [x for x in path.split("/") if x]
            pid = bits[3] if len(bits) > 3 else ""
            rest = bits[5:]
            if not (PROJECTS and self._project(pid)):
                return self._json(404, {"error": "unknown project"})
            try:
                if rest and rest[0] == "init":
                    return self._json(201, upload_begin(
                        pid, str(body.get("path") or ""),
                        str(body.get("kind") or "file"), int(body.get("size") or 0)))
                if rest and rest[0] == "put" and len(rest) > 1:
                    raw = base64.b64decode(body.get("content") or "")
                    return self._json(200, upload_put(rest[1], body.get("index", 0), raw))
                if rest and rest[0] == "finish" and len(rest) > 1:
                    return self._json(201, upload_finish(rest[1]))
                if rest and rest[0] == "cancel" and len(rest) > 1:
                    with UPLOADS_LOCK:
                        gone = UPLOADS.pop(rest[1], None) is not None
                    return self._json(200, {"cancelled": gone})
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            except Exception as e:
                return self._json(502, {"error": str(e)})
            return self._json(400, {"error": "upload route"})

        if path.startswith("/api/v1/lanes/") and path.endswith("/repair"):
            # A lane whose agent died still polls, so every panel call times
            # out and looks identical to a dead host. The runner can restart
            # its own agent over the same reverse channel it already speaks —
            # no SSH, no paste, no studio URL.
            if not self._authed():
                return self._json(401, {"error": "auth"})
            lid = path[len("/api/v1/lanes/"):-len("/repair")].strip("/")
            _c, before = lane_direct_call(lid, "/__diag", 35)
            if isinstance(before, dict) and "out" in before and "code" in before \
                    and "port" not in before:
                try:
                    before = json.loads(before.get("out") or "{}")
                except Exception:
                    pass
            known = isinstance(before, dict) and "agent_alive" in before
            healthy = bool(known and before.get("agent_alive")
                           and before.get("agent_listening")
                           and before.get("agent_answers"))
            if healthy:
                return self._json(200, {"lane": lid, "repaired": False,
                                        "healthy": True, "diag": before})
            _c, restart = lane_direct_call(lid, "/__restart", 45)
            if isinstance(restart, dict) and "out" in restart and "code" in restart:
                try:
                    restart = json.loads(restart.get("out") or "{}")
                except Exception:
                    pass
            restarted = isinstance(restart, dict) and restart.get("restarted")
            _c, after = lane_direct_call(lid, "/__diag", 35)
            if isinstance(after, dict) and "out" in after and "code" in after \
                    and "port" not in after:
                try:
                    after = json.loads(after.get("out") or "{}")
                except Exception:
                    pass
            ok = bool(isinstance(after, dict) and after.get("agent_answers"))
            log("lane %s repair: %s" % (lid, "healthy" if ok else "still sick"),
                "INFO" if ok else "WARN")
            out = {"lane": lid, "repaired": ok, "healthy": ok,
                   "before": before, "restart": restart, "after": after}
            if not known and not restarted:
                out.update({"mute": True,
                            "error": "runner does not implement /__diag or /__restart",
                            "hint": "re-arm it once: POST /api/v1/node/bootstrap "
                                    "{\"lane\":\"%s\"} then run the paste line" % lid})
            return self._json(200 if ok else 502, out)
        if path.startswith("/api/v1/lanes/") and path.endswith("/update"):
            # Pull the runner's own tree and re-exec it. A lane that was armed
            # before the self-heal existed can become current without a human
            # pasting anything into a web terminal.
            if not self._authed():
                return self._json(401, {"error": "auth"})
            lid = path[len("/api/v1/lanes/"):-len("/update")].strip("/")
            code, out = lane_direct_call(lid, "/__update", 60)
            if isinstance(out, dict) and "out" in out and "code" in out:
                try:
                    out = json.loads(out.get("out") or "{}")
                except Exception:
                    pass
            return self._json(200 if code == 200 else 502,
                              {"lane": lid, "code": code, "update": out})
        if path == "/api/v1/lanes/mute":
            # A runner that outlived its studio cannot be reached, killed or
            # repaired. Muting its host is the only control left, and it is
            # enough: the lane id stays free for the replacement.
            if not self._authed():
                return self._json(401, {"error": "auth"})
            host = str(body.get("host") or "").strip()[:60]
            on = bool(body.get("on", True))
            rows = [str(x) for x in (settings().get("lane_mute_hosts") or [])
                    if str(x)]
            if on and host and host not in rows:
                rows.append(host)
            if not on:
                rows = [x for x in rows if x != host]
            with STORE_LOCK:
                STORE["settings"]["lane_mute_hosts"] = rows
            store_save()
            log("lane host %s %s" % (host or "?", "muted" if on else "unmuted"),
                "WARN" if on else "INFO")
            return self._json(200, {"muted": rows, "host": host, "on": on})
        if path == "/api/v1/lanes/quarantine":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            lane = str(body.get("id") or body.get("lane") or "").strip()[:24]
            if not lane:
                return self._json(400, {"error": "id required"})
            row = lane_quarantine(lane, int(body.get("seconds") or 0),
                                  str(body.get("reason") or "manual"))
            return self._json(200, {
                "id": lane,
                "quarantine_until": row["quarantine_until"],
                "seconds": row["quarantine_until"] - int(time.time()),
                "routable": lane_routable(lane)})

        if path == "/api/v1/lanes/restore":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            lane = str(body.get("id") or body.get("lane") or "").strip()[:24]
            return self._json(200, {"id": lane, "restored": lane_restore(lane),
                                    "routable": lane_routable(lane)})

        if path == "/api/v1/lane/handoff":
            tok = str(body.get("token", "")) or self.headers.get("X-Panel-Token", "")
            expected = NODE_TOKEN or PANEL_TOKEN
            if expected and not hmac.compare_digest(tok, expected):
                return self._json(401, {"error": "bad token"})
            try:
                row = handoff_put(str(body.get("job") or ""),
                                  str(body.get("lane") or ""),
                                  body.get("payload"), int(body.get("ttl") or 0))
            except ValueError as e:
                return self._json(400, {"error": str(e)})
            return self._json(201, {"job": row["job"], "lane": row["lane"],
                                    "expires": row["expires"], "bytes": row["bytes"]})

        if (path.startswith("/api/v1/lane/handoff/")
                and path.endswith("/drop")):
            tok = str(body.get("token", "")) or self.headers.get("X-Panel-Token", "")
            expected = NODE_TOKEN or PANEL_TOKEN
            if expected and not hmac.compare_digest(tok, expected):
                return self._json(401, {"error": "bad token"})
            job = path[len("/api/v1/lane/handoff/"):-len("/drop")].strip("/")
            return self._json(200, {"job": job, "dropped": handoff_drop(job)})

        if path == "/api/v1/node/enroll":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            lane = str(body.get("lane") or "node").strip().lower()[:24] or "node"
            key = lane_key_make(lane)
            base = (SELF_URL or "").rstrip("/") or ("https://" + str(
                self.headers.get("Host") or ""))
            line = "curl -sL %s/api/v1/node/boot/%s/sh | bash" % (base, key)
            return self._json(200, {
                "lane": lane, "key": key, "paste": line, "cell": "!" + line,
                "note": "stable — survives restarts, revoke with /api/v1/node/enroll/revoke"})

        if path == "/api/v1/node/enroll/revoke":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            key = str(body.get("key") or "").strip()
            return self._json(200, {"revoked": lane_key_revoke(key), "key": key})

        if path == "/api/v1/node/progress":
            tok = str(body.get("token", "")) or self.headers.get("X-Panel-Token", "")
            expected = NODE_TOKEN or PANEL_TOKEN
            if expected and not hmac.compare_digest(tok, expected):
                return self._json(401, {"error": "bad token"})
            boot_progress_put(str(body.get("lane") or "node"),
                              str(body.get("step") or ""),
                              str(body.get("msg") or ""))
            return self._json(200, {"ok": True})

        if path == "/api/v1/node/bootstrap":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            lane = str(body.get("lane") or "lightning")[:24]
            ttl = int(body.get("ttl") or 900)
            code = bootstrap_mint(max(60, min(ttl, 3600)), lane=lane)
            base = (SELF_URL or "").rstrip("/") or ("https://" + str(
                self.headers.get("Host") or ""))
            return self._json(200, {
                "code": code, "lane": lane, "ttl_s": ttl,
                "paste": "curl -sL %s/api/v1/bootstrap/%s/sh | bash" % (base, code),
                "note": "single use, dies in %d minutes" % (ttl // 60)})

        if path.startswith("/api/v1/node/") and path not in (
                "/api/v1/node/template", "/api/v1/node/prune",
                "/api/v1/node/poll", "/api/v1/node/bootstrap",
                "/api/v1/node/progress"):
            if not self._authed():
                return self._json(401, {"error": "auth"})
            if path == "/api/v1/node/exec":
                # A shell on the node is root with a 12-hour session. When 2FA
                # is configured, the cookie alone is not enough: ask for a live
                # code on the request itself, so a stolen cookie cannot exec.
                sec = str(settings().get("totp_secret") or "")
                if sec and not totp_ok(sec, str(self.headers.get("X-2FA-Code") or "")):
                    return self._json(401, {"error": "2FA code required for shell",
                                            "totp": True})
            rest = path[len("/api/v1/node"):]
            q = urllib.parse.urlparse(self.path).query
            pin = ""
            if q:
                pairs = urllib.parse.parse_qsl(q, keep_blank_values=True)
                keep = [(k, v) for k, v in pairs if k != "lane"]
                pin = next((v for k, v in pairs if k == "lane"), "")
                q = urllib.parse.urlencode(keep)
            code, data = node_forward(rest + ("?" + q if q else ""), "POST", body,
                                      node_id=pin)
            return self._json(code, data)

        if path in ("/api/v1/auth/login", "/api/v1/login"):
            ip = self.client_address[0]
            wait = login_blocked(ip)
            if wait:
                log(f"login rate limited from {ip} · {wait}s", "WARN")
                return self._json(429, {"error": "too many attempts",
                                        "retry_in": wait},
                                  {"Retry-After": str(wait)})
            pw = str(body.get("password", ""))
            if not ADMIN_PASSWORD or not hmac.compare_digest(pw, ADMIN_PASSWORD):
                login_fail(ip)
                log("login failed", "WARN")
                return self._json(401, {"error": "Invalid password"})
            secret = str(settings().get("totp_secret") or "")
            if secret and not totp_ok(secret, str(body.get("code", ""))):
                audit("login.2fa_failed", self.client_address[0])
                log("login: 2fa code rejected", "WARN")
                return self._json(401, {"error": "2FA code required", "totp": True})
            login_ok(ip)
            token = secrets.token_urlsafe(24)
            with SESSIONS_LOCK:
                SESSIONS[token] = {"at": time.time(), "last": time.time(), "ip": ip,
                                   "ua": str(self.headers.get("User-Agent") or "")[:160]}
            audit("login", ip)
            log("admin signed in")
            ua = str(self.headers.get("User-Agent") or "")[:160]
            device = ""
            if body.get("remember", True):
                device = device_mint(ua)
            return self._json(200, {"ok": True, "authenticated": True,
                                    "session": token, "device": device,
                                    "user": {"name": "admin", "role": "owner"}},
                              {"Set-Cookie": self._session_cookie(token)})

        if path == "/api/v1/auth/device":
            ip = self.client_address[0]
            wait = login_blocked(ip)
            if wait:
                return self._json(429, {"error": "too many attempts",
                                        "retry_in": wait},
                                  {"Retry-After": str(wait)})
            raw = str(body.get("token") or "")
            if not device_check(raw):
                login_fail(ip)
                return self._json(401, {"error": "device not recognized"})
            login_ok(ip)
            token = secrets.token_urlsafe(24)
            with SESSIONS_LOCK:
                SESSIONS[token] = {"at": time.time(), "last": time.time(), "ip": ip,
                                   "ua": str(self.headers.get("User-Agent") or "")[:160]}
            audit("login.device", ip)
            return self._json(200, {"ok": True, "authenticated": True, "session": token},
                              {"Set-Cookie": self._session_cookie(token)})

        if path == "/api/v1/auth/devices":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, {"devices": device_rows()})

        if path == "/api/v1/auth/devices/revoke":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            gone = device_revoke(str(body.get("id") or ""),
                                 all_devices=bool(body.get("all")))
            log(f"devices revoked: {gone}", "WARN")
            return self._json(200, {"ok": True, "revoked": gone})

        if path == "/api/v1/auth/logout":
            if body.get("forget"):
                device_revoke(all_devices=True)
            raw = self.headers.get("Cookie", "")
            for part in raw.split(";"):
                k, _, v = part.strip().partition("=")
                if k == "nx_session":
                    with SESSIONS_LOCK:
                        SESSIONS.pop(v, None)
            return self._json(200, {"ok": True},
                              {"Set-Cookie": "nx_session=; Path=/; Max-Age=0"})

        if path == "/api/v1/sessions/revoke":
            sid = str(body.get("id") or "").strip()
            others = bool(body.get("others"))
            if not sid and not others:
                return self._json(400, {"error": "id or others required"})
            gone = session_revoke(sid, keep_current=self._session_token(),
                                  others=others)
            audit("session.revoke", ("all others" if others else sid) + " · %d" % gone)
            log("sessions revoked: %d" % gone, "WARN")
            return self._json(200, {"ok": True, "revoked": gone})

        if path == "/api/v1/node/poll":
            tok = str(body.get("token", "")) or self.headers.get("X-Panel-Token", "")
            expected = NODE_TOKEN or PANEL_TOKEN
            if expected and not hmac.compare_digest(tok, expected):
                return self._json(401, {"error": "bad token"})
            host_in = str(body.get("host") or "")[:60]
            muted = [str(x) for x in (settings().get("lane_mute_hosts") or [])
                     if str(x)]
            if host_in and host_in in muted:
                # A host that was replaced but never died keeps polling under
                # the same lane id. It cannot be killed from here, so it is
                # ignored: no channel, no queue, no share of the failover.
                return self._json(200, {"ok": True, "muted": True,
                                        "now": int(time.time())})
            nid = str(body.get("node_id") or body.get("host")
                      or body.get("lane") or "node")[:40]
            with _POLL_LOCK:
                ch = _chan(nid)
                if body.get("lane"):
                    ch["lane"] = str(body["lane"])[:24]
                if body.get("host"):
                    ch["host"] = str(body["host"])[:60]
            cmd = node_poll_serve(body.get("result"), wait=15, node_id=nid,
                                  host=host_in)
            if isinstance(cmd, dict) and cmd.get("ignored"):
                # A second session on the same slug. It is not broken and it
                # is not wrong to be alive; it just does not get to run work
                # while the channel already has an owner.
                return self._json(200, {"cmd": None, "ignored": True,
                                        "owner": cmd.get("owner"),
                                        "now": int(time.time()), "lane": nid})
            return self._json(200, {"cmd": cmd, "now": int(time.time()),
                                    "lane": nid,
                                    "lanes": [c["id"] for c in node_poll_channels()]})
        if path == "/api/v1/ingest":
            tok = str(body.get("token", "")) or self.headers.get("X-Panel-Token", "")
            expected = NODE_TOKEN or PANEL_TOKEN
            if expected and not hmac.compare_digest(tok, expected):
                return self._json(401, {"error": "bad token"})
            url_in = str(body.get("url") or "")
            promoted = False
            mode_in = str(body.get("mode") or ("tunnel" if url_in else "poll"))
            NODE["mode"] = mode_in
            lane_in = str(body.get("lane") or body.get("role") or "").strip()[:24]
            if lane_in and lane_in not in ("primary", "backup"):
                NODE["lane"] = lane_in
            NODE["last_seen"] = int(time.time())
            sess_map = NODE.setdefault("_sessions", {})
            ref_in = str(body.get("ref") or "")
            role_in = str(body.get("role") or "primary")
            started_in = int(body.get("started") or 0)
            if url_in:
                sess_map[url_in] = {
                    "url": url_in, "user": body.get("user") or "",
                    "pass": body.get("pass") or "",
                    "host": body.get("host") or "", "at": int(time.time()),
                    "started": started_in,
                    # which kernel slot this session belongs to, so the panel
                    # can say "primary is live" instead of guessing
                    "ref": ref_in,
                    "role": role_in,
                }
                if len(sess_map) > 8:
                    for old in sorted(sess_map.values(), key=lambda x: x["at"])[:-8]:
                        sess_map.pop(old["url"], None)
                # only a strictly newer boot takes the card. Sessions from the
                # pre-`started` notebook report 0 and can never promote, so a
                # stale session that keeps its old tunnel alive cannot win.
                cur = sess_map.get(NODE.get("url") or "") or {}
                if not NODE.get("url") or cur.get("url") is None:
                    NODE.update({"url": url_in, "user": sess_map[url_in].get("user") or "",
                                 "pass": sess_map[url_in].get("pass") or "",
                                 "host": sess_map[url_in].get("host") or ""})
                    promoted = True
                elif url_in != NODE.get("url"):
                    if (sess_map[url_in].get("started") or 0) > (cur.get("started") or 0):
                        NODE.update({"url": url_in, "user": sess_map[url_in].get("user") or "",
                                     "pass": sess_map[url_in].get("pass") or "",
                                     "host": sess_map[url_in].get("host") or ""})
                        promoted = True
                    else:
                        NODE["at"] = int(time.time())
                        return self._json(200, {"ok": True, "ignored": "older session",
                                                "primary": NODE.get("url")})
                if ref_in:
                    try:
                        ab = session_ab()
                        slot = sessions.note_ingest(ab, ref_in, url_in,
                                                    started_in, role_in)
                        if slot:
                            session_ab_save()
                            log(f"session {slot.upper()}: {ref_in} checked in "
                                f"via {url_in[:48]}")
                    except Exception as e:
                        log(f"session ingest: {e}", "WARN")
            NODE["at"] = int(time.time())
            changed = bool(body.get("url")) and body.get("url") != NODE.get("_saved_url")
            due = time.time() - float(NODE.get("_saved_at") or 0) > 1800
            if changed or due:
                NODE["_saved_url"] = NODE.get("url")
                NODE["_saved_at"] = time.time()
                threading.Thread(target=node_save, daemon=True).start()
            log(f"node checked in: {body.get('host')} {body.get('url')}")
            # A new tunnel URL means a new machine (or a repaired agent). Its
            # old processes are gone; resume what the user left running.
            if promoted and NODE.get("url"):
                _RESUME["url"] = NODE["url"]
                _RESUME["at"] = time.time()
                # During an A/B handover the standby is allowed to check in,
                # but no project starts until session_tick has verified its
                # health and promoted it. Otherwise the old session could
                # still be running the same bot and both would hold a copy.
                hand = {}
                try:
                    hand = session_ab().get("handover") or {}
                except Exception:
                    pass
                if hand and hand.get("to") == sessions.slot_for_ref(
                        session_ab(), ref_in):
                    log(f"session: {ref_in} is the handover target — "
                        "waiting for health before resuming projects")
                else:
                    threading.Thread(target=resume_hosted, args=(NODE["url"],),
                                     daemon=True).start()
            return self._json(200, {"ok": True})

        if path == "/api/v1/ping":
            target = str(body.get("url", "")).strip()
            if not target.startswith(("http://", "https://")):
                return self._json(400, {"error": "bad url"})
            t0 = time.time()
            code, _ = http_json(target, timeout=20)
            return self._json(200, {"code": code, "ms": int((time.time() - t0) * 1000)})

        if path == "/api/v1/edge/origin":
            # A host announces the URL it is reachable on.
            #
            # Two credentials, two outcomes. The origin token is the secret the
            # edge already stamps on every request it proxies, so a holder is a
            # host we own and the URL joins the trusted list. The registration
            # token is weaker and cheaper to hand out: a URL registered with it
            # joins the public list, where the edge treats it as a stranger —
            # anonymous pages only, no cookie, no Authorization, never the
            # origin token. Nothing registered here can see a session.
            got = self.headers.get("X-Nexora-Origin-Token", "")
            reg = self.headers.get("X-Nexora-Reg-Token", "")
            trusted = bool(got and (
                (ORIGIN_TOKEN and hmac.compare_digest(got, ORIGIN_TOKEN))
                or (ORIGIN_TOKEN_PREV
                    and hmac.compare_digest(got, ORIGIN_TOKEN_PREV))))
            public = bool(EDGE_REG_TOKEN and reg
                          and hmac.compare_digest(reg, EDGE_REG_TOKEN))
            if not (self._authed() or trusted or public):
                return self._json(401, {"error": "auth"})
            u = str(body.get("url") or "").strip().rstrip("/")
            if not u.startswith("https://") or len(u) > 200:
                return self._json(400, {"error": "https url required"})
            # Removal is part of the same endpoint: a tunnel URL is minted per
            # start, so without a way to drop one the list fills with dead
            # hosts and the edge spends its failover budget on tombstones.
            if body.get("remove"):
                with STORE_LOCK:
                    for k in ("origins", "public_origins"):
                        STORE["settings"][k] = [
                            x for x in (STORE["settings"].get(k) or [])
                            if str(x).rstrip("/") != u]
                store_save()
                audit("edge.origin", "removed " + u)
                return self._json(200, {"ok": True, "removed": u,
                                        "origins": origin_list(),
                                        "public_origins": public_origin_list(),
                                        "edge": edge_origin_changed()})
            # An authenticated admin always gets a trusted entry; the tokens
            # decide for everyone else.
            if self._authed() or trusted:
                key, cap = "origins", 5
            else:
                key, cap = "public_origins", 6
            with STORE_LOCK:
                lst = [x for x in (STORE["settings"].get(key) or [])
                       if str(x).rstrip("/") != u]
                lst.append(u)
                STORE["settings"][key] = lst[-cap:]
                # A URL cannot be on both lists. Promotion beats demotion.
                other = "public_origins" if key == "origins" else "origins"
                STORE["settings"][other] = [
                    x for x in (STORE["settings"].get(other) or [])
                    if str(x).rstrip("/") != u]
            store_save()
            audit("edge.origin",
                  "%s %s" % ("trusted" if key == "origins" else "public", u))
            return self._json(200, {"ok": True, "trusted": key == "origins",
                                    "origins": origin_list(),
                                    "public_origins": public_origin_list(),
                                    "edge": edge_origin_changed()})

        if not self._authed():
            pid_k, scope_k = self._project_key_scope()
            if not (pid_k and self._project_route_ok(path, "POST", pid_k, scope_k)):
                return self._json(401, {"error": "auth"})

        if path == "/api/v1/edge/snapshot":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            return self._json(200, edge_snapshot_push())

        if path == "/api/v1/cloudflare/publish":
            try:
                return self._json(200, cf_publish())
            except Exception as e:
                return self._json(502, {"error": str(e)})
        if path == "/api/v1/cloudflare/site":
            html = str(body.get("html") or "")
            if len(html) > 512 * 1024:
                return self._json(413, {"error": "site html over 512 KB"})
            with STORE_LOCK:
                STORE["settings"]["site_html"] = html
            store_save()
            out = {"saved": True, "bytes": len(html)}
            if body.get("publish"):
                try:
                    out.update(cf_publish())
                except Exception as e:
                    return self._json(502, {"error": str(e), "saved": True})
            return self._json(200, out)
        if path == "/api/v1/janitor":
            return self._json(200, cleanup())

        if path == "/api/v1/templates/create":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            name = str(body.get("template") or "")
            pid = str(body.get("id") or "").strip().lower()
            tpl = TPL.get(name)
            if not tpl:
                return self._json(404, {"error": "no such template"})
            if not pid or not pid.replace("-", "").replace("_", "").isalnum():
                return self._json(400, {"error": "id must be letters, digits, - or _"})
            try:
                proj = PROJECTS.create({"id": pid, "name": body.get("name") or pid,
                                        "runtime": tpl["runtime"], "kind": tpl["kind"],
                                        "note": tpl["note"]})
                for fname, content in tpl["files"].items():
                    # write_file stores base64, exactly like the upload route;
                    # passing the raw template source made every non-empty
                    # template creation fail with "Incorrect padding".
                    PROJECTS.write_file(
                        pid, fname, base64.b64encode(content.encode()).decode())
                audit("project.create", "%s from %s" % (pid, name))
                hook_fire("project.created", {"id": pid, "template": name})
                return self._json(200, {"ok": True, "project": proj,
                                        "files": len(tpl["files"])})
            except Exception as e:
                return self._json(400, {"error": str(e)})
        if path == "/api/v1/webhooks":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            url = str(body.get("url") or "").strip()
            if not url.startswith(("http://", "https://")):
                return self._json(400, {"error": "url must be http(s)"})
            row = {"id": "wh_" + secrets.token_hex(4), "url": url,
                   "kind": str(body.get("kind") or "generic").lower(),
                   "events": [e for e in (body.get("events") or []) if isinstance(e, str)],
                   "chat": body.get("chat") or "", "token": body.get("token") or "",
                   "added": int(time.time())}
            with STORE_LOCK:
                STORE["settings"].setdefault("webhooks", []).append(row)
            store_save()
            audit("webhook.add", "%s %s" % (row["kind"], url))
            return self._json(200, {"ok": True, "hook": row})
        if path == "/api/v1/webhooks/test":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            hook_fire("test", {"note": "hello from Run Way", "panel": SELF_URL})
            return self._json(200, {"ok": True, "fired_at": len(hooks())})
        if path == "/api/v1/2fa/setup":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            sec = _b32encode(secrets.token_bytes(20))
            label = urllib.parse.quote("nexora:admin")
            iss = urllib.parse.quote(TOTP_ISSUER)
            uri = ("otpauth://totp/%s?secret=%s&issuer=%s&digits=6&period=30"
                   % (label, sec, iss))
            return self._json(200, {"secret": sec, "uri": uri,
                                    "current": totp_now(sec)})
        if path == "/api/v1/2fa/enable":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            sec = str(body.get("secret") or "").strip()
            if not totp_ok(sec, str(body.get("code") or "")):
                return self._json(400, {"error": "code did not verify"})
            with STORE_LOCK:
                STORE["settings"]["totp_secret"] = sec
            store_save()
            audit("2fa.enabled")
            return self._json(200, {"ok": True, "enabled": True})
        if path == "/api/v1/2fa/disable":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            sec = str(settings().get("totp_secret") or "")
            if sec and not totp_ok(sec, str(body.get("code") or "")):
                return self._json(400, {"error": "code did not verify"})
            with STORE_LOCK:
                STORE["settings"]["totp_secret"] = ""
            store_save()
            audit("2fa.disabled")
            return self._json(200, {"ok": True, "enabled": False})
        if path == "/api/v1/history/rollback":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            dep = str(body.get("deploy") or "")
            if not dep.startswith("dep-"):
                return self._json(400, {"error": "deploy id required"})
            sid = RENDER_SERVICES.get("nexora-cloud")
            code, data = render_call(f"/services/{sid}/rollback", "POST",
                                     {"deployId": dep})
            audit("deploy.rollback", "%s -> %s" % (dep, code))
            hook_fire("deploy.rollback", {"deploy": dep, "code": code})
            return self._json(200 if code < 300 else code,
                              {"ok": code < 300, "code": code, "raw": data})
        if path == "/api/v1/kaggle/cool":
            try:
                mins = float(body.get("minutes") or 0)
            except (TypeError, ValueError):
                mins = 0.0
            left = kaggle_cool_set(mins)
            log(f"kaggle cooldown set: {int(mins)}m ({left}s left)")
            return self._json(200, {"cool_left": left,
                                    "cool_until": int(settings().get("kaggle_cool_until") or 0)})
        if path == "/api/v1/kaggle/render":
            # Commit the current template without saving a version. The running
            # notebook renews at 11 h 15 m by pulling this file, so a template
            # fix reaches the next run without cancelling this one.
            ref = kaggle_ref()
            text = notebook_text(ref, "primary")
            if not text:
                return self._json(500, {"error": "notebook template missing"})
            same = text == (gh_file("notebook/nb.ipynb")[1] or "")
            ok = True if same else gh_write("notebook/nb.ipynb", text,
                                            "node: rendered notebook")
            log("kaggle render: %d B · %s" % (
                len(text), "unchanged" if same else
                ("committed" if ok else "commit failed")))
            return self._json(200, {"ref": ref, "bytes": len(text),
                                    "changed": not same, "committed": bool(ok)})
        if path == "/api/v1/runtime/sessions/action":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            action = str(body.get("action") or "").strip().lower()
            st = session_ab()
            if action in ("rotate", "switch", "start"):
                if action == "start" and str(body.get("slot") or "") == st.get("active"):
                    return self._json(409, {"error": "that session is already active",
                                            "active": st.get("active")})
                if not st.get("configured"):
                    # A handover needs somewhere to go. Queueing one against an
                    # unset standby used to answer 200 and then do nothing,
                    # which reads as a silent failure to the person clicking.
                    return self._json(409, {
                        "error": "no standby notebook configured",
                        "hint": "set the standby ref (owner/slug) in A/B settings first",
                        "active": st.get("active")})
                st["force_rotate"] = True
                hand = st.get("handover") or {}
                if hand and hand.get("phase") in ("degraded", "retrying"):
                    st["handover"] = None
                session_ab_save()
                audit("session.rotate", "manual")
                threading.Thread(target=session_tick_guarded, daemon=True).start()
                return self._json(200, {"ok": True, "queued": True,
                                        "active": st.get("active"),
                                        "note": "handover queued"})
            if action == "stop":
                return self._json(501, {
                    "error": "Kaggle has no supported stop call",
                    "note": "A session ends itself at its 12 h cap. Use Rotate "
                            "to move to the other slot, or let it expire."})
            if action == "enable":
                st["enabled"] = True
                st["force_rotate"] = False
                st["handover"] = None
                session_ab_save()
                return self._json(200, {"ok": True, "summary": session_ab_summary()})
            if action == "disable":
                st["enabled"] = False
                st["force_rotate"] = False
                session_ab_save()
                return self._json(200, {"ok": True, "summary": session_ab_summary()})
            return self._json(400, {"error": "unknown action",
                                    "allowed": ["rotate", "stop", "enable", "disable"]})

        if path == "/api/v1/runtime/sessions/settings":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            st = session_ab()
            for key in ("enabled",):
                if key in body:
                    st[key] = bool(body.get(key))
            for key in ("rotate_after_s", "session_max_s", "retry_limit",
                        "retry_gap_s", "verify_timeout_s"):
                if key in body:
                    try:
                        st[key] = max(60, min(86400, int(body.get(key))))
                    except (TypeError, ValueError):
                        return self._json(400, {"error": f"bad {key}"})
            ref_b = str(body.get("ref_b") or "").strip()
            if ref_b:
                if "/" not in ref_b or len(ref_b) > 120:
                    return self._json(400, {"error": "ref_b must be owner/slug"})
                with STORE_LOCK:
                    STORE["settings"]["kaggle_ref_b"] = ref_b
            session_ab_save()
            return self._json(200, {"ok": True, "summary": session_ab_summary(),
                                    "ref_b": kaggle_ref_b()})

        if path == "/api/v1/runtime/sessions/verify":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            summary = session_ab_summary()
            started_at = time.time()
            code, health = node_forward("/health", timeout=8)
            ms = int((time.time() - started_at) * 1000)
            node_ok = code == 200 and isinstance(health, dict)
            active = summary.get("active") or "a"
            active_ref = summary.get("active_ref") or ""
            node_ref = summary.get("node_ref") or ""
            match = bool(node_ref and active_ref and node_ref == active_ref)
            if not node_ok:
                verdict = "node-offline"
                detail = (health or {}).get("error") if isinstance(health, dict) else ""
                detail = detail or ("node answered %s" % code)
            elif not active_ref:
                verdict = "no-active-ref"
                detail = "the active slot has no notebook ref"
            elif not node_ref:
                verdict = "node-silent"
                detail = "the node answered but did not report which slot it belongs to (older agent)"
            elif match:
                verdict = "confirmed"
                detail = "node checks in from the active slot"
            else:
                verdict = "mismatch"
                detail = "node reports %s while the ledger says %s" % (node_ref, active_ref)
            if node_ok:
                try:
                    audit("session.verify", "%s · %s" % (verdict, detail))
                except Exception:
                    pass
            return self._json(200, {
                "ok": verdict in ("confirmed", "node-silent"),
                "verdict": verdict,
                "detail": detail,
                "active": active,
                "active_ref": active_ref,
                "node_ref": node_ref,
                "match": match,
                "code": code,
                "ms": ms,
                "checked_at": int(time.time()),
                "summary": summary,
                "health": ({k: health.get(k) for k in (
                    "host", "root", "uptime_s", "project_count", "python")}
                           if node_ok else {}),
            })

        if path == "/api/v1/kaggle/push":
            want = str(body.get("ref") or "").strip()
            force = bool(body.get("force"))
            role = "standby" if want and want == kaggle_ref_b() else "primary"
            code, data = kaggle_push(want, force=force, role=role)
            status = code if code in (200, 400, 409, 429) else 502
            return self._json(status, {"code": code, "ref": want or kaggle_ref(),
                                       "result": data, "slots": node_slots(),
                                       "force": force})
        if path == "/api/v1/metrics":
            return self._json(200, {
                "now": monitor.sample(),
                "series": monitor.series(240),
                "probes": monitor.probes(SELF_URL),
            })
        if path == "/api/v1/errors":
            with LOGS_LOCK:
                bad = [e for e in LOGS if e["level"] in ("WARN", "ERROR")][-200:]
            return self._json(200, {"errors": bad, "count": len(bad)})
        if path == "/api/v1/processes":
            return self._json(200, {"processes": monitor.processes(20)})
        if path == "/api/v1/storage":
            return self._json(200, monitor.storage(TMPDIR, HERE))
        if path == "/api/v1/backends":
            return self._json(200, {"backends": backends()})
        if path == "/api/v1/clean":
            return self._json(200, cleanup())
        if path == "/api/v1/node/prune":
            keep = NODE.get("url") or ""
            before = len(NODE.get("_sessions") or {})
            NODE["_sessions"] = ({keep: NODE["_sessions"][keep]}
                                 if keep and keep in (NODE.get("_sessions") or {}) else {})
            NODE["_seen"] = []
            threading.Thread(target=node_save, daemon=True).start()
            log(f"node sessions pruned: {before} → {len(NODE['_sessions'])}")
            return self._json(200, {"kept": keep, "removed": before - len(NODE["_sessions"])})
        if path == "/api/v1/notify":
            code, data = notify(str(body.get("message", "")),
                                str(body.get("title", "nexora")),
                                str(body.get("priority", "default")))
            return self._json(200 if code in (200, 201) else 502, data)

        if path == "/api/v1/projects":
            if not PROJECTS:
                return self._json(503, {"error": "project manager offline"})
            try:
                return self._json(201, {"project": PROJECTS.create(body)})
            except ValueError as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/v1/keys":
            return self._json(201, mint_key(str(body.get("label", "")),
                                            str(body.get("scope") or "master")))

        if path == "/api/v1/lanes":
            return self._json(200, self._lanes_update(body))

        if path == "/api/v1/ui":
            # The write half of the live layer. A PATCH is the studio sending
            # one tab; DELETE takes the layer back to the image.
            if not self._authed():
                return self._json(401, {"error": "auth"})
            try:
                return self._json(200, ui_write(body if isinstance(body, dict) else {}))
            except RuntimeError as e:
                return self._json(409, {"error": str(e),
                                        "leader": _LEASE.get("owner") or ""})
            except ValueError as e:
                return self._json(400, {"error": str(e)})

        if path == "/api/v1/ui/clear":
            if not self._authed():
                return self._json(401, {"error": "auth"})
            what = str(body.get("what") or "all")
            if what not in ("all", "assets", "html", "head", "body", "css", "js"):
                return self._json(400, {"error": "unknown field " + what})
            try:
                return self._json(200, ui_clear(what))
            except RuntimeError as e:
                return self._json(409, {"error": str(e),
                                        "leader": _LEASE.get("owner") or ""})

        if path == "/api/v1/system/self-update":
            # A code change does not need a Render build. The image has no
            # .git — Render strips it — so this pulls a tarball over the
            # contents API instead, which needs nothing but the PAT that is
            # already in the env.
            if not self._authed():
                return self._json(401, {"error": "auth"})
            before = PANEL_VERSION
            pull = self_pull()
            if not pull.get("ok"):
                log("self-update failed: %s" % pull.get("error"), "WARN")
                return self._json(502, {"ok": False, "from": before,
                                        "error": pull.get("error"),
                                        "note": "nothing was changed"})
            want = str(pull.get("version") or "")
            log("self-update: %s → %s (%d files, %d KB)" % (
                before, want or "?", pull.get("files") or 0,
                (pull.get("bytes") or 0) // 1024))
            if want and want != before:
                # Hand off rather than restart in place: execv keeps the
                # listening socket alive across the image swap and the new
                # process then loses the bind. Close the door, start the next
                # process, and let this one exit.
                try:
                    self._json(200, {"ok": True, "from": before, "to": want,
                                     "note": "restarting in place"})
                    self.wfile.flush()
                except Exception:
                    pass
                threading.Timer(0.5, reexec_self).start()
                return
            return self._json(200, {"ok": True, "from": before, "to": want or before,
                                    "files": pull.get("files"),
                                    "note": "already current"})

        if path == "/api/v1/system/deploy":
            name = str(body.get("service") or "nexora-cloud").strip()
            sid = RENDER_SERVICES.get(name)
            if not sid:
                return self._json(400, {"error": "unknown service " + name})
            code, data = render_call(
                "/services/%s/deploys" % sid, "POST",
                {"clearCache": str(body.get("clear_cache") or "do_not_clear")})
            ok = code in (200, 201, 202)
            log("deploy requested for %s → %s" % (name, code),
                "INFO" if ok else "WARN")
            return self._json(200 if ok else 502,
                              {"code": code, "service": name, "deploy": data})

        if path == "/api/v1/settings":
            allowed = set(DEFAULT_SETTINGS)
            upd = {k: v for k, v in body.items() if k in allowed}
            with STORE_LOCK:
                STORE["settings"].update(upd)
            store_save(force=True)
            log(f"settings updated: {', '.join(upd) or 'none'}")
            return self._json(200, {"settings": settings_public()})

        if path.startswith("/api/v1/projects/"):
            parts = [x for x in path.split("/") if x][3:]
            pid = parts[0] if parts else ""
            rec = self._project(pid)
            if rec:
                tail = parts[1:]
                if tail and tail[0] == "scan":
                    try:
                        return self._json(200, PROJECTS.scan(pid, seal=False))
                    except ValueError as e:
                        return self._json(400, {"error": str(e)})
                if tail and tail[0] == "seal":
                    try:
                        out = PROJECTS.scan(pid, seal=True)
                        log(f"[{pid}] sealed {out['files']} files")
                        return self._json(200, out)
                    except ValueError as e:
                        return self._json(400, {"error": str(e)})
                if tail and tail[0] == "files":
                    if len(tail) > 1 and tail[1] == "mkdir":
                        try:
                            return self._json(201, PROJECTS.mkdir(pid, str(body.get("path", ""))))
                        except ValueError as e:
                            return self._json(400, {"error": str(e)})
                    if len(tail) > 1 and tail[1] == "move":
                        try:
                            return self._json(200, PROJECTS.move(pid, str(body.get("src", "")),
                                                                 str(body.get("dst", ""))))
                        except ValueError as e:
                            return self._json(400, {"error": str(e)})
                    if len(tail) > 1 and tail[1] == "zip":
                        try:
                            return self._json(201, PROJECTS.extract_zip(
                                pid, str(body.get("path", "upload.zip")),
                                str(body.get("content", "")),
                                bool(body.get("strip", True))))
                        except Exception as e:
                            return self._json(400, {"error": str(e)})
                    content = str(body.get("content", ""))
                    # One JSON body is base64 and has to be parsed whole. Keep
                    # that ceiling at 96 MB and send anything bigger through
                    # /upload, which stages on disk and stitches on the node.
                    if len(content) * 3 // 4 > UPLOAD_HTTP_MAX:
                        return self._json(413, {
                            "error": "body over %d bytes" % UPLOAD_HTTP_MAX,
                            "use": "/api/v1/projects/%s/upload/init" % pid})
                    try:
                        return self._json(201, PROJECTS.write_file(
                            pid, str(body.get("path", "")), content))
                    except Exception as e:
                        return self._json(400, {"error": str(e)})
                if tail and tail[0] == "deps":
                    try:
                        return self._json(200, PROJECTS.install_deps(
                            pid, str(body.get("requirements", ""))))
                    except ValueError as e:
                        return self._json(400, {"error": str(e)})
                if tail and tail[0] == "data" and len(tail) > 1:
                    try:
                        return self._json(200, PROJECTS.data_put(pid, tail[1], body.get("data")))
                    except ValueError as e:
                        return self._json(400, {"error": str(e)})
                if tail and tail[0] == "keys":
                    try:
                        return self._json(201, PROJECTS.mint_key(
                            pid, str(body.get("label", "")), str(body.get("scope", "read"))))
                    except ValueError as e:
                        return self._json(400, {"error": str(e)})
                if not tail:
                    try:
                        out = PROJECTS.update(pid, body)
                        # A visibility or runtime change must be visible on the
                        # next request, not after the one-minute cache expires.
                        _PUBLIC_CACHE.pop(pid, None)
                        _RUNTIME_CACHE.pop(pid, None)
                        return self._json(200, {"project": out})
                    except ValueError as e:
                        return self._json(400, {"error": str(e)})

        if path.startswith("/api/v1/projects/") and path.endswith("/action"):
            pid = path.split("/")[4]
            action = str(body.get("action", ""))
            if pid == "kaggle-node" and action == "push":
                code, data = kaggle_push()
                return self._json(200 if code == 200 else 502, {"code": code, "result": data})
            if pid in RENDER_SERVICES and action in ("resume", "suspend"):
                code, data = render_suspend(pid, action == "suspend")
                return self._json(200 if code in (200, 202) else 502, {"code": code, "result": data})
            if pid == "nexora-cloud" and action == "clean":
                return self._json(200, cleanup())
            if PROJECTS and self._project(pid):
                try:
                    if action == "start":
                        return self._json(200, {"project": PROJECTS.start(pid)})
                    if action == "stop":
                        return self._json(200, {"project": PROJECTS.stop(pid)})
                    if action == "restart":
                        return self._json(200, {"project": PROJECTS.restart(pid)})
                    if action == "env":
                        if hasattr(PROJECTS, "env_set"):
                            out = PROJECTS.env_set(pid, body.get("set") or {},
                                                   body.get("unset") or [])
                        else:
                            out = PROJECTS.update(pid, {"env": body.get("set") or {},
                                                        "unset": body.get("unset") or []})
                        audit("project.env", "%s · set %d, unset %d"
                              % (pid, len(body.get("set") or {}), len(body.get("unset") or [])))
                        return self._json(200, {"ok": True, "project": out})
                    if action == "reset-budget":
                        if hasattr(PROJECTS, "reset_budget"):
                            out = PROJECTS.reset_budget(pid)
                            audit("project.budget", pid)
                            return self._json(200, {"ok": True, "project": out})
                        return self._json(503, {"error": "node agent too old for budget reset"})
                    if action == "kill":
                        if hasattr(PROJECTS, "kill"):
                            out = PROJECTS.kill(pid)
                        else:
                            PROJECTS.stop(pid)
                            out = {"killed": 1}
                        audit("project.kill", "%s · %s group(s)" % (pid, out.get("killed", 0)))
                        return self._json(200, out)
                except Exception as e:
                    return self._json(500, {"error": str(e)})
            return self._json(400, {"error": f"no action {action} for {pid}"})

        return self._json(404, {"error": "not found"})

    def do_PUT(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/p/"):
            return self._serve_project(path)
        return self._json(405, {"error": "method not allowed"})

    def do_PATCH(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/p/"):
            return self._serve_project(path)
        return self._json(405, {"error": "method not allowed"})

    def do_DELETE(self):
        path = urllib.parse.urlparse(self.path).path
        if path.startswith("/p/"):
            return self._serve_project(path)
        if not self._origin_ok(path):
            return self._json(403, {"error": "origin token required"})
        if not self._authed():
            pid_k, scope_k = self._project_key_scope()
            if not (pid_k and self._project_route_ok(path, "DELETE", pid_k, scope_k)):
                return self._json(401, {"error": "auth"})
        if path.startswith("/api/v1/webhooks/"):
            hid = path.rsplit("/", 1)[-1]
            with STORE_LOCK:
                before = len(STORE["settings"].get("webhooks") or [])
                STORE["settings"]["webhooks"] = [h for h in
                    (STORE["settings"].get("webhooks") or []) if h.get("id") != hid]
                after = len(STORE["settings"]["webhooks"])
            if after == before:
                return self._json(404, {"error": "no such hook"})
            store_save(force=True)
            audit("webhook.remove", hid)
            return self._json(200, {"ok": True, "removed": hid})
        if path.startswith("/api/v1/node/"):
            if not self._authed():
                return self._json(401, {"error": "auth"})
            if path == "/api/v1/node/exec":
                # A shell on the node is root with a 12-hour session. When 2FA
                # is configured, the cookie alone is not enough: ask for a live
                # code on the request itself, so a stolen cookie cannot exec.
                sec = str(settings().get("totp_secret") or "")
                if sec and not totp_ok(sec, str(self.headers.get("X-2FA-Code") or "")):
                    return self._json(401, {"error": "2FA code required for shell",
                                            "totp": True})
            rest = path[len("/api/v1/node"):]
            q = urllib.parse.urlparse(self.path).query
            code, data = node_forward(rest + ("?" + q if q else ""), "DELETE")
            return self._json(code, data)
        if path.startswith("/api/v1/keys/"):
            kid = path.rsplit("/", 1)[-1]
            with STORE_LOCK:
                before = len(STORE["keys"])
                STORE["keys"] = [k for k in STORE["keys"] if k["id"] != kid]
                gone = before - len(STORE["keys"])
            store_save(force=True)
            log(f"key revoked: {kid}" if gone else f"key not found: {kid}", "INFO")
            return self._json(200, {"revoked": gone})
        if path.startswith("/api/v1/projects/"):
            parts = [x for x in path.split("/") if x][3:]
            pid = parts[0] if parts else ""
            tail = parts[1:]
            if PROJECTS and self._project(pid):
                if tail and tail[0] == "keys" and len(tail) > 1:
                    return self._json(200, {"revoked": PROJECTS.revoke_key(pid, tail[1])})
                if tail and tail[0] == "files":
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    return self._json(200, {"removed": PROJECTS.remove_file(
                        pid, (q.get("path") or [""])[0])})
                if tail and tail[0] == "data" and len(tail) > 1:
                    return self._json(200, {"dropped": PROJECTS.data_delete(pid, tail[1])})
                out = PROJECTS.delete(pid)
                _PUBLIC_CACHE.pop(pid, None)
                _RUNTIME_CACHE.pop(pid, None)
                return self._json(200, {"removed": out})
            with STORE_LOCK:
                before = len(STORE["projects"])
                STORE["projects"] = [p for p in STORE["projects"] if p["id"] != pid]
                gone = before - len(STORE["projects"])
            store_save()
            return self._json(200, {"removed": gone})
        return self._json(404, {"error": "not found"})

    def _sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        # Render and Cloudflare sit between the browser and this process.
        # Without these two headers the edge holds the body until the socket
        # closes, so EventSource stayed "connecting" and the log page looked
        # frozen even though the panel was writing events the whole time.
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        seen = len(LOGS)
        deadline = time.time() + 300
        try:
            self.wfile.write(b"retry: 5000\n: connected\n\n")
            self.wfile.flush()
            while time.time() < deadline:
                time.sleep(2)
                with LOGS_LOCK:
                    if len(LOGS) < seen:
                        seen = 0
                    batch = list(LOGS)[seen:]
                    seen = len(LOGS)
                for e in batch:
                    self.wfile.write(f"data: {json.dumps(e)}\n\n".encode())
                self.wfile.write(b": keepalive\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


def _session_status(st: dict, name: str) -> str:
    row = (st.get("slots") or {}).get(name) or {}
    return str(row.get("status") or "UNKNOWN").upper()


def _session_push(st: dict, now: int) -> dict:
    """Push the handover target, once. The ledger records every attempt."""
    hand = st.get("handover") or {}
    target = hand.get("to") or ""
    row = (st.get("slots") or {}).get(target) or {}
    ref = str(row.get("ref") or "")
    if not ref:
        hand["phase"] = "degraded"
        hand["error"] = "no standby notebook configured"
        store_save(True)
        return {"ok": False, "error": hand["error"]}
    sessions.attempt(st, now)
    sessions.mark_status(st, target, "QUEUED", "", 0, now)
    store_save(True)
    code, data = kaggle_push(ref, role="standby")
    version = (data or {}).get("versionNumber") if isinstance(data, dict) else 0
    if code == 200 and version:
        started = int(now)
        row["started"] = started
        row["stop_at"] = started + int(st.get("session_max_s") or 43200)
        row["last_seen"] = 0
        row["url"] = ""
        row["version"] = int(version)
        sessions.mark_status(st, target, "QUEUED", "", version, now)
        log(f"session: warm push {target.upper()} {ref} v{version}")
        notify(f"Session {target.upper()} pushed — waiting for it to come up",
               "Run Way sessions", "default")
        store_save(True)
        return {"ok": True, "slot": target, "version": version}
    err = ""
    if isinstance(data, dict):
        err = str(data.get("error") or data.get("message") or data)
    else:
        err = str(data)
    exhausted = sessions.fail(st, err or f"push failed ({code})", now)
    hand = st.get("handover") or {}
    if exhausted:
        hand["phase"] = "degraded"
        log(f"session: handover degraded after {hand.get('attempts')} attempts: {err}", "WARN")
        notify(f"Session handover failed — degraded: {err[:140]}",
               "Run Way sessions", "high")
    else:
        log(f"session: push {target} failed ({code}): {err[:160]} — retrying", "WARN")
    store_save(True)
    return {"ok": False, "slot": target, "error": err, "degraded": exhausted}


def session_tick() -> dict:
    """One A/B reconciliation pass. The lease holder is the only caller."""
    if not is_leader():
        return {"ok": True, "skipped": "not leader"}
    st = session_ab()
    if not st.get("effective"):
        # Drop a request that cannot be honoured, so enabling the standby
        # later does not trigger a handover nobody asked for at that moment.
        if st.get("force_rotate"):
            st["force_rotate"] = False
            store_save(True)
        return {"ok": True, "enabled": False,
                "reason": "standby notebook not configured"}
    now = int(time.time())
    for name in ("a", "b"):
        row = (st.get("slots") or {}).get(name)
        if not row or not row.get("ref"):
            continue
        code, payload = kaggle_status_ref(row["ref"], ttl=120)
        status = "UNKNOWN"
        failure = ""
        version = 0
        if isinstance(payload, dict):
            status = payload.get("status") or payload.get("state") or "UNKNOWN"
            failure = payload.get("failure") or payload.get("error") or ""
            version = payload.get("versionNumber") or 0
        else:
            status = str(payload)
        sessions.mark_status(st, name, status, str(failure), version, now)

    hand = st.get("handover")
    active = st.get("active") or "a"
    arow = (st.get("slots") or {}).get(active) or {}
    status = _session_status(st, active)
    seen = int(arow.get("last_seen") or 0)
    # A poll is not an answer. Ask the active node once when the ledger has
    # gone quiet, so a healthy tunnel is not mistaken for a zombie.
    if not hand and status == "RUNNING" and (not seen or now - seen > 240):
        code, health = node_forward("/health", timeout=8)
        if code == 200 and isinstance(health, dict) and health.get("ok"):
            arow["last_seen"] = now
            seen = now
    stale = now - seen if seen else 10 ** 9

    if hand:
        phase = str(hand.get("phase") or "")
        target = hand.get("to") or ""
        trow = (st.get("slots") or {}).get(target) or {}
        old = (st.get("slots") or {}).get(hand.get("from") or "") or {}
        tseen = int(trow.get("last_seen") or 0)
        tstatus = _session_status(st, target)
        if phase == "armed":
            # Wait until the active slot is confirmed gone before saving the
            # standby. A push is a save, and a save cancels the account's
            # current run — the exact thing this handover is trying to avoid.
            expired = (int(arow.get("stop_at") or 0)
                       and now > int(arow["stop_at"]) + 120)
            zombie = (str(hand.get("reason") or "") == "zombie"
                      and seen and now - seen > 1200)
            gone = sessions.is_dead(status) or expired or zombie
            if not gone:
                hand["status"] = status
                return {"ok": True, "phase": "armed",
                        "waiting_for": hand.get("from"),
                        "status": status}
            hand["phase"] = "starting"
            hand["started"] = now
            store_save(True)
            log(f"session: {str(hand.get('from')).upper()} is gone — "
                f"pushing standby {str(target).upper()}")
            _session_push(st, now)
        elif phase == "starting":
            if tseen and now - tseen < 180:
                hand["phase"] = "waiting"
                log(f"session: {target.upper()} checked in — waiting for "
                    f"{str(hand.get('from')).upper()} to stop")
                store_save(True)
            elif sessions.is_alive(tstatus) and tstatus != "QUEUED":
                # Running but not talking yet: give the tunnel time to appear.
                pass
            elif now - int(hand.get("started") or now) > int(st.get("verify_timeout_s") or 600):
                exhausted = sessions.fail(st, "standby did not check in", now)
                if exhausted:
                    (st.get("handover") or {})["phase"] = "degraded"
                    notify("Session handover: standby never checked in",
                           "Run Way sessions", "high")
                store_save(True)
        elif phase == "waiting":
            old_alive = sessions.is_alive(_session_status(st, hand.get("from") or ""))
            old_seen = int(old.get("last_seen") or 0)
            old_expired = int(old.get("stop_at") or 0) and now > int(old["stop_at"]) + 120
            if not old_alive or old_expired or (old_seen and now - old_seen > 240):
                hand["phase"] = "verifying"
                hand["verify_at"] = now
                store_save(True)
        elif phase in ("verifying", "retrying"):
            if phase == "retrying":
                # A standby that is already running does not need another
                # push; a second save would only cancel it. Re-check health.
                if sessions.is_alive(tstatus) and tseen and now - tseen < 300:
                    hand["phase"] = "verifying"
                    hand["verify_at"] = now
                    store_save(True)
                    return {"ok": True, "phase": "verifying"}
                if int(hand.get("attempts") or 0) >= int(st.get("retry_limit") or 3):
                    hand["phase"] = "degraded"
                    store_save(True)
                    return {"ok": False, "degraded": True}
                if now < int(hand.get("next_at") or 0):
                    return {"ok": True, "waiting": "retry"}
                _session_push(st, now)
                return {"ok": True, "pushed": target}
            code, health = node_forward("/health", timeout=10)
            if code == 200 and isinstance(health, dict) and health.get("ok"):
                url = str(trow.get("url") or NODE.get("url") or "")
                out = sessions.promote(st, now)
                store_save(True)
                log(f"session: {out['to'].upper()} is active — "
                    f"{out['from'].upper()} retired · resuming projects")
                notify(f"Session {out['to'].upper()} is now active",
                       "Run Way sessions", "default")
                threading.Thread(target=resume_hosted, args=(url,),
                                 daemon=True).start()
                return {"ok": True, "promoted": out}
            if now - int(hand.get("verify_at") or now) > int(st.get("verify_timeout_s") or 600):
                exhausted = sessions.fail(st, f"health check failed ({code})", now)
                if exhausted:
                    (st.get("handover") or {})["phase"] = "degraded"
                    notify("Session handover: standby health check failed",
                           "Run Way sessions", "high")
                store_save(True)
        elif phase == "degraded":
            # Leave the ledger in place so the UI can show why. A manual
            # rotate clears it; the loop does not spin on a dead slot.
            return {"ok": False, "degraded": True, "error": hand.get("error") or ""}
        return {"ok": True, "phase": (st.get("handover") or {}).get("phase")}

    reason = None
    was_force = bool(st.get("force_rotate"))
    if was_force:
        reason = "manual"
        st["force_rotate"] = False
    else:
        reason = sessions.due(st, status, stale, now)
    if not reason:
        if was_force:
            store_save(True)
        return {"ok": True, "reason": None}
    cool = kaggle_cool()
    if cool:
        return {"ok": True, "reason": reason, "cooldown": cool}
    hand = sessions.begin(st, reason, now)
    store_save(True)
    log(f"session: handover {hand['from'].upper()} → {hand['to'].upper()} "
        f"({reason}, A age {int((now - int(arow.get('started') or now)) / 60)}m)")
    expired = (int(arow.get("stop_at") or 0)
               and now > int(arow["stop_at"]) + 120)
    zombie = (reason == "zombie" and seen and now - seen > 1200)
    gone = sessions.is_dead(status) or expired or zombie
    if not gone:
        # Armed, not pushed. The next ticks wait for the confirmation that the
        # active slot is gone; until then the standby stays cold on purpose.
        log(f"session: handover armed — waiting for "
            f"{str(hand.get('from')).upper()} to stop before pushing "
            f"{str(hand.get('to')).upper()}")
        return {"ok": True, "reason": reason, "armed": hand.get("to"),
                "waiting_for": hand.get("from"), "status": status}
    hand["phase"] = "starting"
    hand["started"] = now
    _session_push(st, now)
    return {"ok": True, "reason": reason, "pushed": hand.get("to")}


_SESSION_TICK_LOCK = threading.Lock()


def session_tick_guarded() -> dict:
    """One tick at a time. A manual rotate and the loop can collide."""
    if not _SESSION_TICK_LOCK.acquire(blocking=False):
        return {"ok": True, "skipped": "busy"}
    try:
        return session_tick()
    finally:
        _SESSION_TICK_LOCK.release()


def session_loop() -> None:
    """A/B supervisor: one tick a minute, only on the lease holder."""
    time.sleep(90)
    while True:
        try:
            if is_leader():
                session_tick_guarded()
        except Exception as e:
            log(f"session loop: {e}", "WARN")
        time.sleep(60)


def watchdog_loop():
    """Last line of defence: if the node goes quiet, start a new one.

    Runs inside Render, so it survives the node dying. A push starts a
    twenty-minute cooldown, which is what stops a genuinely broken notebook
    from spinning without a human.
    """
    time.sleep(120)
    while True:
        try:
            if not is_leader():
                # A follower that pushed would save the notebook a second
                # time and cancel the run the leader is depending on.
                time.sleep(60)
                continue
            # A poll is not an answer. An orphaned studio beat every second
            # for hours while its agent was dead, and because any poll counted
            # as a live lane the watchdog never pushed Kaggle. Ask the three
            # freshest lanes one question; only a real answer is life.
            live_lane = ""
            for c in node_poll_channels()[:3]:
                if not (c["online"] and lane_routable(c["id"])):
                    continue
                code, h = lane_direct_call(c["id"], "/health", 12)
                if code == 200 and isinstance(h, dict):
                    live_lane = c["id"]
                    NODE["answered_at"] = int(time.time())
                    lane_note_ok(c["id"])
                    break
            # Tunnel nodes do not appear on the poll channel. Ask the node
            # directly before treating a live session as a zombie and pushing
            # a replacement that Kaggle will refuse.
            if not live_lane and node_base():
                try:
                    code, h = node_forward("/health", timeout=12)
                    if code == 200 and isinstance(h, dict) and h.get("ok"):
                        live_lane = "tunnel"
                        NODE["answered_at"] = int(time.time())
                except Exception:
                    pass
            any_lane = bool(live_lane)
            answered = int(NODE.get("answered_at") or 0)
            stale_s = time.time() - answered if answered else float("inf")
            stale_txt = ("no check-in since boot" if not answered
                         else "%ds" % int(stale_s))
            # One notebook, one push. The settle window survives a panel
            # restart because it is written to the store — a deploy used to
            # reset it to zero and the next tick pushed immediately.
            last_push = max(float(NODE.get("_last_push") or 0),
                            float(settings().get("kaggle_push_at") or 0))
            settle = time.time() - last_push
            # Pushing Kaggle while another host is answering is how a healthy
            # fleet ends up fighting itself: the save queues a cancel against
            # the notebook that is still carrying work.
            if (KAGGLE_KEY and not kaggle_cool() and not any_lane
                    and settings().get("node_watchdog", True)
                    and not session_ab().get("effective")
                    and settle > 900):
                ref = kaggle_ref()
                _c, d = kaggle_status_ref(ref, ttl=30)
                state = str((d or {}).get("status") if isinstance(d, dict) else d) or "?"
                up = state.upper()
                # A deleted notebook answers MISSING; a failed status call is
                # "?" — both need a push, and the cooldown stops a retry storm
                # if the key itself is the thing that is broken.
                dead = up in ("ERROR", "CANCELED", "CANCELLED", "FAILED",
                              "COMPLETE", "CANCEL_ACKNOWLEDGED", "MISSING", "?")
                # A zombie reports RUNNING while its node is gone, so a long
                # silence overrides the status and the push is forced; a dead
                # session needs no silence. The save is what queues Kaggle's
                # own cancel — that is the mechanism, not a call we make.
                zombie = up == "RUNNING" and stale_s > 1200
                # A queued run is a real run: Kaggle has it, the scheduler is
                # simply busy. Re-pushing sooner would cancel it and lose the
                # queue position, so give it three hours before declaring the
                # queue stuck. Short retries here are worse than waiting.
                queued = up in ("QUEUED", "PENDING", "NONE", "")
                stuck_queue = queued and stale_s > 3 * 3600 and settle > 3 * 3600
                due = (dead and stale_s > 240) or zombie or stuck_queue
                if due:
                    why = "queued too long" if stuck_queue else "node quiet"
                    log(f"watchdog: {why}, {stale_txt}, state {state} — "
                        f"pushing {ref}{' (forced)' if zombie else ''}", "WARN")
                    code, res = kaggle_push(ref, force=zombie)
                    if code != 200 or not (res or {}).get("versionNumber"):
                        log(f"watchdog: {ref} refused: {str(res)[:160]}", "WARN")
                    notify(f"node down ({state}) — {ref} pushed",
                           "Run Way watchdog", "high")
            # GitHub is a free-tier clock, not a host. Its minutes cannot
            # carry a 24/7 lane and a scheduled six-hour job burns the whole
            # monthly allowance in a week, so the colab lane is on demand and
            # the watchdog does not dispatch it unless a human turns that on.
            if settings().get("actions_keepalive", False):
                actions_keepalive()
        except Exception as e:
            log(f"watchdog error: {e}", "WARN")
        time.sleep(300)


def main():
    log("𝐑ᴜɴ 𝐖ᴀʏ boot")
    if ADMIN_PASSWORD_EPHEMERAL:
        log("ADMIN_PASSWORD is not set — generated one for this process", "ERROR")
        log(f"generated password: {ADMIN_PASSWORD}", "ERROR")
        log("set ADMIN_PASSWORD in the service environment; this one dies on restart",
            "ERROR")
        try:
            path = os.path.join(TMPDIR, "nexora-password.txt")
            with open(path, "w") as f:
                f.write(ADMIN_PASSWORD)
            os.chmod(path, 0o600)
            log(f"password also written to {path}")
        except OSError:
            pass
    log("auth enabled")
    log(f"kaggle {'keyed' if KAGGLE_KEY else 'NO KEY'} · {kaggle_ref()}")
    log(f"render {'keyed' if RENDER_KEY else 'NO KEY'} · github {'keyed' if GH_PAT else 'NO KEY'}")
    store_load()
    # Who leads has to be known before a single loop starts, or the first
    # watchdog tick and the first store write both guess.
    try:
        lease_refresh()
    except Exception as e:
        log("lease at boot: %s" % e, "WARN")
    # Both origins share one store; the one that did not write has to notice.
    threading.Thread(target=store_watch_loop, daemon=True).start()
    node_load()
    global PROJECTS
    if NODE_REMOTE and NODE_TOKEN:
        # Projects live on the Kaggle node. The panel keeps no project state,
        # starts no child processes and stores no blobs: it authenticates the
        # user and forwards. A dead node reports 503, never invented state.
        # The node is reached by its own poll, not by an address that rotates
        # every session. `poll` is the channel it already keeps open; the
        # tunnel URL is the shortcut that stops working first.
        PROJECTS = nodeview.RemoteProjects(
            node_base, NODE_TOKEN,
            poll=lambda rest, method, body, timeout: node_poll_call(
                rest, method, body, timeout,
                node_id=str(os.environ.get("PROJECTS_LANE", "")).strip()))
        # No lane is pinned by default. Every agent host clones the state repo
        # into its project root, so any live lane carries the same projects —
        # pinning one meant a host id change (node → kaggle) took the project
        # list down while a perfectly good lane sat answering.
        log("projects: remote (%s, poll channel)"
            % (os.environ.get("PROJECTS_LANE") or "any live lane"))
    else:
        PROJECTS = projectmod.Manager(store=lambda: STORE, save=lambda: store_save(True),
                                      log=log, tmpdir=TMPDIR, self_url=SELF_URL,
                                      blob_load=blob_load, blob_save=blob_save)
        threading.Thread(target=PROJECTS.supervise, daemon=True).start()
        log("projects: local")
    threading.Thread(target=monitor.sampler_loop, daemon=True).start()
    threading.Thread(target=cleaner_loop, daemon=True).start()
    # A standby is a server, not a second supervisor. Two uptime loops mean two
    # alerts for one outage, and two pingers mean two votes on a status page
    # that only one of them should be writing.
    # Every loop runs on every origin and each one asks the lease first. That
    # is what makes a promotion real: the standby does not need a restart to
    # start watching, probing and pushing, it just needs to win the lease.
    threading.Thread(target=uptime_loop, daemon=True).start()
    threading.Thread(target=pinger_loop, daemon=True).start()
    threading.Thread(target=edge_snapshot_loop, daemon=True).start()
    threading.Thread(target=watchdog_loop, daemon=True).start()
    threading.Thread(target=session_loop, daemon=True).start()
    threading.Thread(target=leader_loop, daemon=True).start()
    log("leadership: this origin is %s, lease held by %s" % (
        LEADER_ID, _LEASE.get("owner") or "nobody yet"))
    if airoutes is not None:
        try:
            try:
                _seed_sha, _seed = gh_file(airoutes.SEED_PATH)
                if _seed:
                    restored = airoutes.load_seed(_seed)
                    log(f"proxy seed: {restored} alive proxies restored")
            except Exception as e:
                log(f"proxy seed skipped: {e}", "WARN")
            if not STANDBY:
                threading.Thread(target=proxy_persist_loop, daemon=True).start()
            airoutes.start_validator(float(os.environ.get("NEXORA_PROXY_INTERVAL", "300")))
            state = airoutes.available()
            log("ai routes: hub=%s proxies=%s" % (state.get("aihub"), state.get("proxies")))
        except Exception as e:
            log(f"ai routes: validator not started ({e})", "WARN")
    elif _AI_IMPORT_ERROR:
        log(f"ai routes disabled: {_AI_IMPORT_ERROR}", "WARN")
    global _SRV
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    _SRV = srv
    log(f"listening on :{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
