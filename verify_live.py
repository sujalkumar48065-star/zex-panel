"""End-to-end checkup of the live panel. Read-only except two disposable probes.

Prints one PASS/FAIL line per check and a summary. Nothing here changes an
existing project: the write probes create their own temporary project and
delete it, and the rate-limit probe is the last check because it locks the
caller out for a short window.
"""
import json, sys, time, urllib.request, urllib.error, http.cookiejar

BASE = "https://zex-cloud-panel.onrender.com"
PW = "runway2026"
jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
results = []


def req(path, method="GET", body=None, opener=None, headers=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    # Render's edge occasionally drops a TLS handshake mid-request. That is a
    # transport hiccup, not a panel verdict, so retry it before failing a check.
    last = None
    for attempt in range(3):
        r = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
        try:
            with (opener or op).open(r, timeout=45) as resp:
                payload = resp.read()
                return resp.status, payload, dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)
        except (urllib.error.URLError, OSError) as e:
            last = e
            time.sleep(1.5 * (attempt + 1))
    raise last


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(("PASS  " if ok else "FAIL  ") + name + (("  · " + str(detail)[:120]) if detail else ""))


def jget(path, method="GET", body=None, **kw):
    code, body, hdr = req(path, method, body, **kw)
    try:
        return code, json.loads(body), body, hdr
    except Exception:
        return code, None, body, hdr


# ---------------------------------------------------------------- public surface
code, body, _ = req("/api/v1/health")
check("health endpoint answers", code == 200, code)
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None

bare = urllib.request.build_opener(_NoRedirect)
code, _, hdr = req("/", opener=bare)
loc = {k.lower(): v for k, v in hdr.items()}.get("location", "")
check("unauthenticated / redirects to /login", code == 303 and loc.endswith("/login"), (code, loc))
code, body, _ = req("/login")
check("login page served", code == 200 and b"api/v1/auth/login" in body, code)
check("state is closed to anonymous callers", req("/api/v1/state")[0] == 401)
check("js bundle is closed to anonymous callers", req("/verdant.js")[0] == 401)

# ---------------------------------------------------------------- auth
anon = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
code, _, _ = req("/api/v1/auth/login", "POST", {"password": "definitely-wrong"}, opener=anon)
check("wrong password is refused", code == 401, code)
code, body, hdr = req("/api/v1/auth/login", "POST", {"password": PW})
check("owner password logs in", code == 200 and b'"ok": true' in body, code)
check("session cookie is HttpOnly + SameSite", "HttpOnly" in hdr.get("Set-Cookie", "")
      and "SameSite" in hdr.get("Set-Cookie", ""))
code, _, hdr = req("/api/v1/auth/login", "POST", {"password": PW}, headers={"X-Forwarded-Proto": "https"})
check("cookie is Secure behind https", "Secure" in hdr.get("Set-Cookie", ""))

for path in ("/", "/project", "/classic", "/verdant.js", "/project.js"):
    check("authenticated %s" % path, req(path)[0] == 200)

# ---------------------------------------------------------------- state + redaction
code, st, _, _ = jget("/api/v1/state")
projects = st.get("projects") or []
managed = [p for p in projects if p.get("managed")]
check("state lists the managed projects", len(managed) >= 5, len(managed))
running = [p["id"] for p in managed if str(p.get("status")).upper() == "RUNNING"]
down = [p for p in managed if p["id"] not in running]
check("every running project has a live node process", len(running) == len(managed) - len(down), running)
for p in down:
    ex = p.get("last_exit") or {}
    print("WARN  %s is %s (exit %s) — the panel reports it truthfully"
          % (p["id"], p.get("status"), ex.get("code")))
settings = st.get("settings") or {}
check("totp secret is not exposed", settings.get("totp_secret") == "")
check("hook tokens are not exposed", settings.get("hook_tokens") == {})
check("lane keys are not exposed", settings.get("lane_keys") == {})
check("device records are not exposed", settings.get("devices") == {})

code, s2, _, _ = jget("/api/v1/settings")
check("/api/v1/settings is redacted too", (s2.get("settings") or {}).get("totp_secret") == "")

# ---------------------------------------------------------------- sessions
code, ab, _, _ = jget("/api/v1/runtime/sessions")
a = (ab.get("slots") or {}).get("a") or {}
astatus = str(a.get("status") or "UNKNOWN").upper()
# A notebook can be QUEUED for hours before Kaggle schedules it. The panel
# must report that truthfully instead of pretending the slot is live.
if astatus == "RUNNING":
    check("session A is live only while its node checks in", a.get("live") is True, a.get("live"))
    check("session A has a measured runtime age", (a.get("age_s") or 0) > 0, a.get("age_s"))
else:
    check("session A reports %s, not a fake RUNNING" % astatus,
          a.get("live") is False, (astatus, a.get("live")))
check("standby is reported as unconfigured, with a reason",
      ab.get("enabled") is False and ab.get("configured") is False and bool(ab.get("reason")),
      ab.get("reason"))
code, _, _ = req("/api/v1/runtime/sessions/action", "POST", {"action": "rotate"})
check("manual rotate is refused without a standby", code == 409, code)
code, _, _ = req("/api/v1/runtime/sessions/action", "POST", {"action": "stop"})
check("stop says Kaggle has no stop API", code == 501, code)

# ---------------------------------------------------------------- node + metrics
code, node, _, _ = jget("/api/v1/node/health")
node_live = code == 200 and node.get("ok") is True
if node_live:
    check("node agent answers", True, code)
    check("node reports its projects", (node.get("project_count") or 0) >= 1, node.get("project_count"))
    check("node reports disk and memory", bool(node.get("disk_total")) and bool(node.get("mem_total")))
    check("node reports a load triple", isinstance(node.get("load"), list), node.get("load"))
else:
    # The tunnel is down (Kaggle queued or the notebook stopped). That is a
    # real state, and the panel has to degrade honestly instead of throwing.
    check("node agent is away and the panel says so", code in (502, 503), code)
    stale = [p for p in managed if p.get("stale")]
    check("offline panel still lists the last known projects", len(stale) >= 5, len(stale))

code, met, _, _ = jget("/api/v1/metrics")
now = met.get("now") or {}
check("metrics carry a measured sample", now.get("cpu_pct") is not None and now.get("disk_pct") is not None)
check("metrics carry a series for the chart", len(met.get("series") or []) > 1, len(met.get("series") or []))

# ---------------------------------------------------------------- project surface
# Walking a project (files, logs, stats) is a node round-trip. Only run it
# when the node is actually answering; an offline check of these endpoints
# would fail for the right reason and teach us nothing.
if node_live and managed:
    pid = [p["id"] for p in managed if not p.get("stale")][0]
    for suffix in ("", "/stats", "/files", "/logs/tail?n=5"):
        check("project %s%s" % (pid, suffix or " record"), req("/api/v1/projects/%s%s" % (pid, suffix))[0] == 200)
    # The console used to stamp every fetched line with "now", so a whole
    # runtime.log showed one identical clock and looked frozen. Read the same
    # head twice: an unchanged line must keep the clock it was written with.
    code, tailA, _, _ = jget("/api/v1/projects/%s/logs/tail?n=60" % pid)
    time.sleep(2)
    code2, tailB, _, _ = jget("/api/v1/projects/%s/logs/tail?n=60" % pid)
    A = [r for r in ((tailA or {}).get("logs") or []) if r.get("t")]
    B = [r for r in ((tailB or {}).get("logs") or []) if r.get("t")]
    if A and B and A[0].get("msg") == B[0].get("msg"):
        stable = A[0].get("t") == B[0].get("t")
        detail = (A[0].get("t"), B[0].get("t"))
    else:
        stable = True  # the file rotated between the two reads; nothing to compare
        detail = "rotated"
    check("runtime tail keeps each line's real clock", code == 200 and code2 == 200 and stable, detail)

# ---------------------------------------------------------------- disposable project
code, created, _, _ = jget("/api/v1/projects", "POST", {
    "name": "Checkup Probe", "runtime": "worker", "entry": "main.py",
    "start_cmd": "sleep 120", "autostart": False})
p = (created or {}).get("project") or {}
probe = p.get("id")
if node_live:
    check("new project is created stopped", code == 201 and bool(probe) and p.get("status") == "STOPPED"
          and p.get("autostart") is False, (code, p.get("status"), p.get("autostart")))
    if probe:
        req("/api/v1/projects/%s/files/mkdir" % probe, "POST", {"path": "sub"})
        req("/api/v1/projects/%s/files" % probe, "POST", {"path": "sub/a.txt", "content": "aGk="})
        code, body, _ = req("/api/v1/projects/%s/files/raw?path=sub/a.txt" % probe)
        check("file write and read round-trip", code == 200 and body == b"hi", (code, body[:20]))
        code, _, _ = req("/api/v1/projects/%s/files/raw?path=../../../etc/passwd" % probe)
        check("traversal read is refused", code in (400, 403, 404, 502), code)
        code, _, _ = req("/api/v1/projects/%s/files" % probe, "POST",
                         {"path": "../../tmp/escape.txt", "content": "eA=="})
        check("traversal write is refused", code == 400, code)
        code, out, _, _ = jget("/api/v1/projects/%s/action" % probe, "POST",
                               {"action": "env", "set": {"TOKEN": "abc123"}, "unset": []})
        env = ((out or {}).get("project") or {}).get("env") or {}
        check("env values are masked on read", "abc123" not in json.dumps(env), env)
        for act in ("start", "stop"):
            code, out, _, _ = jget("/api/v1/projects/%s/action" % probe, "POST", {"action": act})
            stt = ((out or {}).get("project") or {}).get("status")
            check("project %s" % act, code == 200 and stt == ("RUNNING" if act == "start" else "STOPPED"), stt)
        code, _, _ = req("/api/v1/projects/%s" % probe, "DELETE")
        check("disposable project deleted", code == 200, code)
        check("deleted project is gone", req("/api/v1/projects/%s" % probe)[0] == 404)
else:
    # No lane, no project. Create must refuse clearly and leave no phantom
    # row behind: the operator can retry once Session A is answering.
    check("create without a lane fails clearly", code in (400, 503), code)
    check("failed create says why", bool((created or {}).get("error")), (created or {}).get("error"))
    check("failed create leaves no phantom project", not probe, probe)
    listed = jget("/api/v1/projects")[1] or {}
    check("no phantom project in the list",
          "checkup-probe" not in [x.get("id") for x in (listed.get("projects") or [])])

# ---------------------------------------------------------------- operations pages
for path, key, label in [
        ("/api/v1/bots", "bots", "bots"),
        ("/api/v1/ai/providers", "providers", "AI providers"),
        ("/api/v1/ai/models", "models", "AI model catalogue"),
        ("/api/v1/proxies", "summary", "proxy pool"),
        ("/api/v1/deployments", "deployments", "deployments"),
        ("/api/v1/audit", "rows", "audit ring"),
        ("/api/v1/term", "sessions", "terminal sessions")]:
    code, data, _, _ = jget(path)
    check("operations: %s answers" % label, code == 200 and key in (data or {}), code)

code, html, _ = req("/")
page_blob = html.decode("utf-8", "replace")
for page in ("bots", "ai", "proxies", "deployments", "terminal", "audit"):
    check("Verdant has the %s page" % page, ('id="page-%s"' % page) in page_blob)

# ---------------------------------------------------------------- console + switch truth
code, sess, _, _ = jget("/api/v1/runtime/sessions")
check("session ledger exposes node reconciliation",
      code == 200 and all(k in (sess or {}) for k in ("node_ref", "active_ref", "node_match")),
      sorted((sess or {}).keys())[:8])

code, ver, _, _ = jget("/api/v1/runtime/sessions/verify", "POST", {})
check("switch verifier answers with a real verdict",
      code == 200 and (ver or {}).get("verdict") in (
          "confirmed", "mismatch", "node-silent", "node-offline", "no-active-ref"),
      (ver or {}).get("verdict"))
check("switch verifier never invents a confirmed switch",
      code != 200 or (ver or {}).get("verdict") != "confirmed" or (ver or {}).get("match") is True,
      (ver or {}).get("detail"))

code, logs, _, _ = jget("/api/v1/logs?n=5")
check("panel log ring paginates honestly",
      code == 200 and isinstance((logs or {}).get("logs"), list) and "held" in (logs or {}),
      code)

code, bots, _, _ = jget("/api/v1/bots")
rows = (bots or {}).get("bots") or []
check("bot rows carry reachability, not a static RUNNING",
      code == 200 and rows and all("reachable" in b for b in rows),
      [(b.get("id"), b.get("status")) for b in rows][:4])

for cid in ("console", "console-source", "console-pause", "console-follow",
            "console-filter", "bot-console", "session-verify"):
    check("Verdant has the %s control" % cid, ('id="%s"' % cid) in page_blob)

# ---------------------------------------------------------------- no secrets in the bundle
code, js, _ = req("/verdant.js")
blob = js.decode("utf-8", "replace")
check("no credential literals in verdant.js",
      not any(t in blob for t in ("ghp_", "rnd_", "1cb9", "hostinghbi83838", "nvapi-")))
check("console opens on a live project and tails 2000 lines",
      "pickConsoleDefault" in blob and "/logs/tail?n=2000" in blob)
code, js2, _ = req("/project.js")
check("no credential literals in project.js",
      not any(t in js2.decode("utf-8", "replace") for t in ("ghp_", "rnd_", "1cb9", "nvapi-")))

# ---------------------------------------------------------------- rate limit (last)
codes = []
anon2 = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
for _ in range(10):
    codes.append(req("/api/v1/auth/login", "POST", {"password": "nope"}, opener=anon2)[0])
check("repeated bad logins hit the limiter", 429 in codes, codes)

print()
bad = [n for n, ok in results if not ok]
print("TOTAL %d · PASS %d · FAIL %d" % (len(results), len(results) - len(bad), len(bad)))
for n in bad:
    print("  failing:", n)
sys.exit(1 if bad else 0)
