#!/usr/bin/env python3
"""Remote project backend — the panel's view of the Kaggle node.

The panel keeps no project state of its own when `NODE_REMOTE=1`. Everything
that used to be a local child process is now an HTTP call to the node agent:
files, processes, ports, dependencies, keys, data collections, logs.

This class mirrors the public surface of `projects.Manager` exactly, so the
route layer in `server.py` does not know or care which one it is holding. The
difference is where the work happens: on a 4-core 32 GB box that lives for
twelve hours at a time, instead of a 512 MB container that never sleeps.

Failure mode is deliberate: every call returns a shape the UI can render, and
an unreachable node raises `NodeOffline` which the route layer turns into a
503 with a readable message. Nothing here silently invents project state —
a panel that lies about what is running is worse than one that says "offline".
"""

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

# runtime.log lines already carry their own clock:
#   [14-Dec-26 03:14:39 - ERROR] - ZaraMusic - ...
# The node used to stamp every fetched line with "now", so the console showed
# one identical time for the whole file and looked frozen. Keep the real time.
_LOG_TS = re.compile(r"^\[(\d{2}-[A-Za-z]{3}-\d{2} \d{2}:\d{2}:\d{2})")


def _line_time(msg) -> int:
    m = _LOG_TS.match(str(msg or "").lstrip())
    if not m:
        return 0
    try:
        return int(time.mktime(time.strptime(m.group(1), "%d-%b-%y %H:%M:%S")))
    except (ValueError, OverflowError):
        return 0


def _stamp_rows(rows):
    out = []
    for row in rows or []:
        if isinstance(row, dict):
            row = dict(row)
            # Use only the clock the line itself carries. The node agent used
            # to stamp every fetched line with `now`, which made an unchanged
            # line appear to move on every poll; an unknown clock is shown as
            # unknown (0) instead of a invented time.
            row["t"] = _line_time(row.get("msg"))
            out.append(row)
        else:
            out.append(row)
    return out


class NodeOffline(RuntimeError):
    """The node agent did not answer. Route layer maps this to a 503."""


class RemoteProjects:
    """Same interface as projects.Manager, executed on the node."""

    def __init__(self, base, token: str, timeout: int = 120, poll=None):
        # `base` is a string or a zero-arg callable. The tunnel rotates every
        # twelve hours, so the panel must re-read the address on every call
        # rather than capturing it at boot.
        self._base = base
        self.token = token or ""
        self.timeout = timeout
        self.ports: dict = {}
        # The node polls the panel; the tunnel address is the optional path.
        # When the tunnel rotates, DNS dies and every project call used to
        # answer 502 while the node was sitting there, alive, on the poll
        # channel. `poll(rest, method, body, timeout)` is that channel.
        self._poll = poll

    @property
    def base(self) -> str:
        raw = self._base() if callable(self._base) else self._base
        return (raw or "").rstrip("/")

    # ------------------------------------------------------------ transport

    def _call(self, rest: str, method: str = "GET", body=None, timeout=None):
        t = timeout or self.timeout
        try:
            return self._direct(rest, method, body, t)
        except NodeOffline:
            # No address, or an address that no longer resolves. The node is
            # still reachable the way it always reaches us: it asked.
            if not self._poll:
                raise
            code, data = self._poll(rest, method, body, t)
            return code, data

    def _direct(self, rest: str, method: str, body, timeout):
        if not self.base:
            raise NodeOffline("node not connected")
        if not self.token:
            raise NodeOffline("NODE_TOKEN not set")
        url = self.base + rest
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("X-Node-Token", self.token)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                raw = r.read()
                return r.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return e.code, json.loads(raw or b"{}")
            except Exception:
                return e.code, {"error": raw[:400].decode("utf-8", "replace")}
        except Exception as e:
            raise NodeOffline(str(e))

    def _ok(self, rest: str, method: str = "GET", body=None, timeout=None):
        code, data = self._call(rest, method, body, timeout)
        if code >= 400:
            raise ValueError(data.get("error") or f"node returned {code}")
        return data

    # ------------------------------------------------------------ identity

    def __bool__(self):
        return True

    def dir(self, pid: str) -> str:
        return f"node:/{pid}"

    def path(self, pid: str, rel: str = "") -> str:
        return f"node:/{pid}/{rel}".rstrip("/")

    def port(self, pid: str) -> int:
        rec = self.get(pid) or {}
        return int(rec.get("port") or 0)

    # ------------------------------------------------------------ records

    def list(self) -> list:
        try:
            data = self._ok("/proc")
        except NodeOffline:
            return []
        out = []
        for pid, rec in (data.get("projects") or {}).items():
            out.append(self._shape(rec))
        return out

    def get(self, pid: str):
        try:
            data = self._ok("/proc")
        except NodeOffline:
            return None
        rec = (data.get("projects") or {}).get(pid)
        return self._shape(rec) if rec else None

    MASK = "\u2022" * 8

    @classmethod
    def _shape(cls, rec: dict) -> dict:
        out = dict(rec)
        # Belt and braces: the node masks too, but the panel must never pass a
        # secret to a browser even if it is talking to an older agent build.
        if out.get("env"):
            out["env_keys"] = sorted(out["env"].keys())
            out["env"] = {k: ("" if not v else cls.MASK + (str(v)[-2:] if len(str(v)) > 4 else ""))
                          for k, v in out["env"].items()}
        else:
            out["env"], out["env_keys"] = {}, []
        # The node computes BACKOFF / THROTTLED / STALLED / DEPS_FAILED / ERROR.
        # Never flatten that back to RUNNING/STOPPED: a card that says RUNNING
        # while the process is wedged is the lie this layer exists to prevent.
        if rec.get("status"):
            out["status"] = str(rec["status"])
        elif rec.get("runtime") == "static":
            out["status"] = "SERVING" if rec.get("alive") else "EMPTY"
        else:
            out["status"] = "RUNNING" if rec.get("alive") else "STOPPED"
        out.setdefault("healthy", out["status"] in ("RUNNING", "SERVING"))
        out.setdefault("python", rec.get("python") or "")
        out.setdefault("schedule", rec.get("schedule") or [])
        out["pid"] = rec.get("os_pid")
        out["managed"] = True
        out["type"] = str(rec.get("runtime") or "").capitalize()
        out["url"] = f"/p/{rec.get('id')}/" if rec.get("runtime") in ("static", "python") else ""
        return out

    def create(self, body: dict) -> dict:
        payload = {
            "action": "create",
            "id": body.get("id") or body.get("name") or "",
            "name": body.get("name") or body.get("id") or "",
            "runtime": body.get("runtime") or "worker",
            "entry": body.get("entry") or "main.py",
            "cmd": body.get("cmd") or "",
            "python": body.get("python") or "",
            "env": body.get("env") or {},
            "autostart": bool(body.get("autostart", True)),
            "health_path": body.get("health_path") or "",
            "heartbeat_file": body.get("heartbeat_file") or "",
            "restart_policy": body.get("restart_policy") or "always",
            "stall_s": body.get("stall_s") or 900,
            "schedule": body.get("schedule") or [],
            # The create form and the API send the same runtime fields the
            # drawer saves later; dropping them here made a project look
            # created but run with an empty build/start command.
            "build_cmd": body.get("build_cmd") or "",
            "start_cmd": body.get("start_cmd") or "",
            "note": body.get("note") or "",
            "region": body.get("region") or "",
            "public": bool(body.get("public", True)),
        }
        if body.get("port"):
            payload["port"] = int(body["port"])
        data = self._ok("/proc", "POST", payload)
        return self._shape(data.get("project") or {})

    def update(self, pid: str, body: dict) -> dict:
        payload = {"action": "update", "id": pid}
        for k in ("name", "note", "region", "entry", "cmd", "start_cmd",
                  "build_cmd", "autostart", "public", "python", "health_path",
                  "heartbeat_file", "restart_policy", "stall_s", "schedule",
                  "port"):
            if k in body:
                payload[k] = body[k]
        if isinstance(body.get("env"), dict):
            payload["env"] = body["env"]
        data = self._ok("/proc", "POST", payload)
        return self._shape(data.get("project") or {})

    def delete(self, pid: str) -> bool:
        try:
            self.kill(pid)
        except (ValueError, NodeOffline):
            pass
        try:
            self._ok("/proc", "POST", {"action": "delete", "id": pid})
            return True
        except (ValueError, NodeOffline):
            return False

    # ------------------------------------------------------------ processes

    def start(self, pid: str) -> dict:
        return self._shape(self._ok("/proc", "POST", {"action": "start", "id": pid})
                           .get("project") or {})

    def stop(self, pid: str) -> dict:
        """Stop means stop the tree, not just the wrapper.

        Delegating to kill() is deliberate: the old agent build's stop only
        terminates the parent, which is how duplicate pollers survived a
        restart. kill() falls back to stop plus a directory sweep.
        """
        return self.kill(pid).get("project") or {}

    def restart(self, pid: str) -> dict:
        # One action on the node, so the restart budget applies. Doing
        # stop + start from here would count as two operations and reset
        # nothing, which is how twenty-six MTProto re-auths happened.
        try:
            data = self._ok("/proc", "POST", {"action": "restart", "id": pid})
            return self._shape(data.get("project") or {})
        except (ValueError, NodeOffline):
            self.stop(pid)
            return self.start(pid)

    def reset_budget(self, pid: str) -> dict:
        data = self._ok("/proc", "POST", {"action": "reset-budget", "id": pid})
        return self._shape(data.get("project") or {})

    def kill(self, pid: str) -> dict:
        """Kill the whole process group plus anything matched in the project dir.

        Older agent builds have no `kill` action; the fallback stops the
        wrapper and then sweeps the project directory, which reaches the same
        result without needing the node to be running this file yet.
        """
        try:
            data = self._ok("/proc", "POST", {"action": "kill", "id": pid})
            return {"ok": True, "killed": data.get("killed", 0),
                    "project": self._shape(data.get("project") or {})}
        except (ValueError, NodeOffline):
            pass
        self._ok("/proc", "POST", {"action": "stop", "id": pid})
        safe = "".join(c for c in pid if c.isalnum() or c in "-_")
        # Match on the process working directory, not its command line: a
        # project wrapper runs `python3 -u main.py`, so there is no path in
        # argv to grep for.
        out = self._ok("/exec", "POST", {
            "cmd": ("for p in /proc/[0-9]*; do "
                    "c=$(readlink \"$p/cwd\" 2>/dev/null) || continue; "
                    "case \"$c\" in */nexora-projects/%s|*/nexora-projects/%s/*) "
                    "kill -9 \"${p#/proc/}\" 2>/dev/null; echo killed ${p#/proc/};; "
                    "esac; done; echo swept") % (safe, safe),
        })
        return {"ok": True, "killed": 1, "swept": bool(out.get("out")),
                "project": self.get(pid) or {}}

    def env_set(self, pid: str, set_: dict, unset=None) -> dict:
        """Write env without ever seeing the stored values.

        The preferred path is the node's `env` action, which merges inside the
        agent. Until the agent running on the node knows that action, the panel
        merges on its own: it reads the raw record, applies the delta, and
        writes the result back. Values stay inside this process — `_shape()`
        masks them before anything reaches a browser.
        """
        try:
            data = self._ok("/proc", "POST",
                            {"action": "env", "id": pid, "set": set_ or {}, "unset": unset or []})
            return self._shape(data.get("project") or {})
        except (ValueError, NodeOffline) as exc:
            if "no action env" not in str(exc):
                raise
        raw = self._ok("/proc")
        rec = (raw.get("projects") or {}).get(pid)
        if not rec:
            raise ValueError("unknown project")
        env = dict(rec.get("env") or {})
        for k, v in (set_ or {}).items():
            text = str(v if v is not None else "")
            if text.startswith(self.MASK):
                continue
            env[str(k)[:64]] = text[:2000]
        for k in (unset or []):
            env.pop(str(k), None)
        data = self._ok("/proc", "POST", {"action": "update", "id": pid, "env": env})
        return self._shape(data.get("project") or {})

    def supervise(self, interval: int = 20):
        """The node runs its own supervisor. Nothing to do here."""

    def proc_stats(self, pid: str) -> dict:
        try:
            return self._ok(f"/stats?id={urllib.parse.quote(pid)}")
        except (ValueError, NodeOffline):
            return {"id": pid, "alive": False}

    # ------------------------------------------------------------ logs

    def logs(self, pid: str, n: int = 200) -> list:
        try:
            data = self._ok(f"/proc/logs?id={urllib.parse.quote(pid)}")
        except (ValueError, NodeOffline):
            return []
        rows = data.get("logs") or []
        if not rows:
            # A crash loop wipes the ring; the file still explains the crash.
            try:
                rows = (self._ok(f"/proc/logtail?id={urllib.parse.quote(pid)}&n={n}")
                        .get("lines") or [])
            except (ValueError, NodeOffline):
                rows = []
        return _stamp_rows(rows)[-n:]

    def logtail(self, pid: str, n: int = 400) -> list:
        try:
            rows = (self._ok(f"/proc/logtail?id={urllib.parse.quote(pid)}&n={int(n)}")
                    .get("lines") or [])
        except (ValueError, NodeOffline):
            return []
        return _stamp_rows(rows)

    def ring(self, pid: str):
        return self.logs(pid, 300)

    def plog(self, pid: str, msg: str, level: str = "INFO"):
        """Panel-side notes about a node project go nowhere; the node logs itself."""

    # ------------------------------------------------------------ files

    def files(self, pid: str, rel: str = "") -> dict:
        path = f"{pid}/{rel}".strip("/")
        q = urllib.parse.urlencode({"path": path})
        data = self._ok(f"/fs?{q}")
        entries = []
        for e in data.get("entries") or []:
            entries.append({
                "name": e.get("name"),
                "type": "dir" if e.get("dir") else "file",
                "size": e.get("size") or 0,
                "mtime": e.get("mtime") or 0,
            })
        return {"path": rel, "entries": entries}

    def write_file(self, pid: str, rel: str, content_b64: str) -> dict:
        path = f"{pid}/{rel}".strip("/")
        return self._ok("/fs/write", "POST", {"path": path, "b64": content_b64})

    def read_file(self, pid: str, rel: str):
        path = f"{pid}/{rel}".strip("/")
        q = urllib.parse.urlencode({"path": path})
        data = self._ok(f"/fs/read?{q}")
        import base64
        return data.get("name") or rel, base64.b64decode(data.get("b64") or "")

    def mkdir(self, pid: str, rel: str) -> dict:
        path = f"{pid}/{rel}".strip("/")
        return self._ok("/fs/mkdir", "POST", {"path": path})

    def move(self, pid: str, src: str, dst: str) -> dict:
        return self._ok("/fs/move", "POST", {
            "src": f"{pid}/{src}".strip("/"),
            "dst": f"{pid}/{dst}".strip("/"),
        })

    def remove_file(self, pid: str, rel: str) -> dict:
        path = f"{pid}/{rel}".strip("/")
        q = urllib.parse.urlencode({"path": path})
        return self._ok(f"/fs?{q}", "DELETE")

    def extract_zip(self, pid: str, rel: str, content_b64: str, strip: bool = True) -> dict:
        return self._ok("/fs/zip", "POST", {
            "b64": content_b64, "into": pid,
        }, timeout=300)

    def install_deps(self, pid: str, requirements: str = "", timeout: int = 600) -> dict:
        return self._ok("/proc", "POST", {
            "action": "deps", "id": pid, "requirements": requirements or "",
        }, timeout=max(timeout, 120))

    def health(self, pid: str, fresh: bool = True) -> dict:
        q = urllib.parse.urlencode({"id": pid, "fresh": "1" if fresh else "0"})
        try:
            code, data = self._call(f"/proc/health?{q}")
        except NodeOffline as e:
            return {"id": pid, "ok": False, "state": "offline",
                    "detail": str(e), "checks": []}
        if code == 404:
            # A pre-3.13 agent has no health endpoint. Unknown is honest; red
            # would blame the project for the agent's age.
            return {"id": pid, "ok": None, "state": "unknown", "supported": False,
                    "detail": "node agent has no health endpoint yet", "checks": []}
        if code >= 400:
            return {"id": pid, "ok": False, "state": "error", "checks": [],
                    "detail": data.get("error") or f"node returned {code}"}
        return data

    def deps_info(self, pid: str) -> dict:
        q = urllib.parse.urlencode({"id": pid})
        try:
            code, data = self._call(f"/deps?{q}")
        except NodeOffline as e:
            return {"id": pid, "ready": False, "supported": False,
                    "packages": {}, "detail": str(e)}
        if code == 404:
            return {"id": pid, "ready": False, "supported": False,
                    "packages": {}, "detail": "node agent has no deps endpoint yet"}
        if code >= 400:
            raise ValueError(data.get("error") or f"node returned {code}")
        return data

    def pythons(self) -> list:
        try:
            return self._ok("/pythons").get("pythons") or []
        except (ValueError, NodeOffline):
            return []

    def scan(self, pid: str, seal: bool = False) -> dict:
        q = urllib.parse.urlencode({"id": pid, "seal": "1" if seal else "0"})
        return self._ok(f"/scan?{q}")

    # ------------------------------------------------------------ data

    def data_get(self, pid: str, coll: str) -> list:
        q = urllib.parse.urlencode({"id": pid, "coll": coll})
        try:
            return self._ok(f"/data?{q}").get("data") or []
        except (ValueError, NodeOffline):
            return []

    def data_put(self, pid: str, coll: str, doc: dict) -> dict:
        return self._ok("/data", "POST", {"id": pid, "coll": coll, "doc": doc}).get("doc") or {}

    def data_delete(self, pid: str, coll: str, doc_id: str) -> bool:
        q = urllib.parse.urlencode({"id": pid, "coll": coll, "doc": doc_id})
        try:
            return bool(self._ok(f"/data?{q}", "DELETE").get("ok"))
        except (ValueError, NodeOffline):
            return False

    # ------------------------------------------------------------ keys

    def mint_key(self, pid: str, label: str = "", scope: str = "read") -> dict:
        return self._ok("/keys", "POST", {"id": pid, "label": label, "scope": scope}).get("key") or {}

    def revoke_key(self, pid: str, kid: str) -> bool:
        try:
            self._ok(f"/keys/{urllib.parse.quote(kid)}", "DELETE")
            return True
        except (ValueError, NodeOffline):
            return False

    def all_keys(self) -> list:
        try:
            return self._ok("/keys").get("keys") or []
        except (ValueError, NodeOffline):
            return []

    def check_key(self, raw: str):
        """Project keys are minted on the node; verification happens there too."""
        if not raw or not raw.startswith("nx_"):
            return None, None
        try:
            code, data = self._call("/keys/check", "POST", {"raw": raw}, timeout=30)
        except NodeOffline:
            return None, None
        if code != 200:
            return None, None
        return data.get("project"), data.get("scope")
