#!/usr/bin/env python3
"""Render the Kaggle node notebook from a template.

Secrets are substituted into the notebook text at push time. The notebook
itself is private, so the values never become public; the repo stays clean.

Usage:
  python nbrender.py > nb.ipynb
  python nbrender.py --out nb.ipynb
"""
import json
import os
import sys

TEMPLATE = r'''
import base64, json, os, re, subprocess, sys, threading, time, urllib.request, urllib.error, shutil, socket

GH_PAT   = "__GH_PAT__"
KAGGLE_K = "__KAGGLE_KEY__"
KAGGLE_U = "__KAGGLE_USER__"
REPO     = "__REPO__"
REF      = "__REF__"
TOPIC    = "__NTFY_TOPIC__"
PANEL    = "__PANEL_URL__"
NODE_TOKEN = "__NODE_TOKEN__"
LIFETIME = 12 * 3600          # kaggle hard cap
RENEW_AT = 11 * 3600 + 15 * 60  # 45 min of headroom
SYNC_EVERY = 300
SYNC_ON = __SYNC_ON__
TUNNEL_ON = __TUNNEL_ON__

T0 = time.time()
HOST = socket.gethostname()

def sh(cmd, t=300, env=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=t, env=e)
        return (p.stdout + p.stderr).strip()
    except Exception as ex:
        return "ERR " + str(ex)

def relay(msg, title="kaggle"):
    try:
        req = urllib.request.Request(f"https://ntfy.sh/{TOPIC}", data=msg.encode(),
                                     headers={"Title": title, "Priority": "default"})
        urllib.request.urlopen(req, timeout=15).read()
    except Exception:
        pass

def panel_ping(reingest=False):
    """Inbound traffic keeps the Render free instance awake."""
    if not PANEL:
        return False
    try:
        urllib.request.urlopen(PANEL + "/api/v1/health", timeout=15).read()
    except Exception:
        return False
    if reingest:
        try:
            urllib.request.urlopen(urllib.request.Request(
                PANEL + "/api/v1/ingest",
                data=json.dumps({"url": url, "user": "", "pass": "", "host": HOST,
                                 "ref": REF, "role": "__ROLE__",
                                 "mode": "tunnel" if TUNNEL_ON else "poll",
                                 "token": NODE_TOKEN, "started": int(T0)}).encode(),
                headers={"Content-Type": "application/json"}), timeout=15).read()
        except Exception:
            pass
    return True


def kaggle_auth():
    # KGAT_* keys are bearer tokens; the 32-char legacy key is basic auth
    if KAGGLE_K.startswith("KGAT_"):
        return "Bearer " + KAGGLE_K
    return "Basic " + base64.b64encode(f"{KAGGLE_U}:{KAGGLE_K}".encode()).decode()

def kaggle(method, body):
    req = urllib.request.Request(
        f"https://api.kaggle.com/v1/kernels.KernelsApiService/{method}",
        data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": kaggle_auth(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            raw = r.read()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        return {"http": e.code, "body": e.read()[:300].decode("utf-8", "replace")}
    except Exception as e:
        return {"error": str(e)}

def git(args, cwd="/root/knode"):
    return sh(f"git {args}", cwd=None) if False else sh(f"cd {cwd} && git {args}")

print("== boot ==", flush=True)
print("host", HOST, "uid", sh("id -u"), "cores", sh("nproc"), flush=True)
print("net", sh("curl -sS -m 12 -o /dev/null -w '%{http_code}' https://github.com"), flush=True)

# ---- repo
sh("rm -rf /root/knode")
print("clone:", sh(f"git clone --depth 1 https://x-access-token:{GH_PAT}@github.com/{REPO}.git /root/knode", t=180)[-300:], flush=True)
sh("cd /root/knode && git config user.email node@nexora && git config user.name nexora-node")

# ---- tools
if not shutil.which("cloudflared"):
    sh("curl -sSL -o /usr/local/bin/cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 && chmod +x /usr/local/bin/cloudflared")
print("cfd", shutil.which("cloudflared"), flush=True)

USER, PASS = "", ""
AGENT = "/root/knode/agent.py"
if not os.path.exists(AGENT):
    print("agent.py missing from the repo — cannot start", flush=True)
agent_env = dict(os.environ)
agent_env.update({
    "AGENT_TOKEN": NODE_TOKEN, "AGENT_PORT": "8080",
    "AGENT_ROOT": "/root/nexora-projects",
    "AGENT_REPO": f"https://github.com/{REPO}.git",
    "GH_REPO": REPO,
    "NODE_ROOT": "/root/knode",
    "GH_PAT": GH_PAT,
    # The workspace branch carries projects marked autostart, and the supervisor
    # launches them on its first tick. A Telegram music bot streaming through
    # rotating proxies is the traffic pattern Kaggle kills a session for: every
    # node died 2-4 minutes in with "Canceled by backend" until this was off.
    # The node takes orders from the panel; it starts nothing on its own.
    "AGENT_AUTOSTART": "0",
    # The node is CPU only. No model weights, no CUDA context, no GPU memory
    # held by a scanner. Every child of the agent inherits this, so a stray
    # `import torch` in a project cannot quietly take the accelerator.
    "CUDA_VISIBLE_DEVICES": "",
    "NVIDIA_VISIBLE_DEVICES": "none",
    "PYTORCH_CUDA_ALLOC_CONF": "max_split_size_mb:1",
})
agent = subprocess.Popen([sys.executable, "-u", AGENT], env=agent_env,
                         stdout=open("/tmp/agent.log", "w"), stderr=subprocess.STDOUT)
cfd = None
url = None
if TUNNEL_ON:
    cfd = subprocess.Popen(["/usr/local/bin/cloudflared", "tunnel", "--no-autoupdate",
                            "--url", "http://127.0.0.1:8080"],
                           stdout=open("/tmp/cfd.log", "w"), stderr=subprocess.STDOUT)
    for _ in range(60):
        time.sleep(2)
        try:
            m = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", open("/tmp/cfd.log").read())
        except Exception:
            m = None
        if m:
            url = m.group(0)
            break
else:
    # No inbound port at all. The panel dials us by handing work to
    # /api/v1/node/poll, which this process answers outbound.
    url = ""
    print("tunnel off: outbound poll channel only", flush=True)


def _tail(path, n=8):
    try:
        with open(path, "r", errors="replace") as f:
            return " / ".join(x.strip() for x in f.readlines()[-n:] if x.strip())[:400]
    except Exception:
        return ""


def _listening(port=8080):
    try:
        with socket.create_connection(("127.0.0.1", port), 2):
            return True
    except Exception:
        return False


def diag():
    """What this notebook looks like from the inside.

    A Kaggle session has no SSH and no inbound port. Without this the panel
    can only say "no answer" about a lane that is beating every second.
    """
    rc = agent.poll()
    return {"lane": LANE, "host": HOST, "pid": os.getpid(),
            "agent_pid": agent.pid, "agent_alive": rc is None, "agent_rc": rc,
            "agent_file": os.path.exists(AGENT), "port": 8080,
            "agent_listening": _listening(8080),
            "agent_answers": _listening(8080),
            "root": "/root/knode", "root_writable": os.access("/root", os.W_OK),
            "uptime_s": int(time.time() - T0),
            "agent_log": _tail("/tmp/agent.log")}


def restart_agent():
    global agent
    before = diag()
    try:
        agent.terminate()
        try:
            agent.wait(8)
        except Exception:
            agent.kill()
    except Exception:
        pass
    time.sleep(1)
    agent = subprocess.Popen([sys.executable, "-u", AGENT], env=agent_env,
                             stdout=open("/tmp/agent.log", "w"),
                             stderr=subprocess.STDOUT)
    time.sleep(2)
    return {"restarted": True, "before": before, "after": diag()}


def forward(cmd):
    """Run one panel request against the local agent and report the answer."""
    cid = cmd.get("id")
    path = cmd.get("path") or "/health"
    method = cmd.get("method") or "GET"
    body = cmd.get("body")
    if path == "/__diag":
        return {"id": cid, "code": 200,
                "out": json.dumps(diag(), default=str)[:20000]}
    if path == "/__restart":
        return {"id": cid, "code": 200,
                "out": json.dumps(restart_agent(), default=str)[:20000]}
    if path == "/__update":
        out = sh("cd /root/knode && git pull -q --rebase origin HEAD", t=90)
        return {"id": cid, "code": 200,
                "out": json.dumps({"pulled": out[-200:] or "ok",
                                   "note": "notebook text lands on the next save"},
                                  default=str)}
    data = json.dumps(body).encode() if (method != "GET" and body is not None) else None
    req = urllib.request.Request("http://127.0.0.1:8080" + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    req.add_header("X-Node-Token", NODE_TOKEN)
    try:
        with urllib.request.urlopen(req, timeout=cmd.get("timeout") or 60) as x:
            return {"id": cid, "code": x.status,
                    "out": x.read().decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        return {"id": cid, "code": e.code,
                "out": e.read().decode("utf-8", "replace")}
    except Exception as e:
        return {"id": cid, "code": 0, "out": "ERR " + str(e)}


NODE_ID = os.environ.get("NODE_ID") or "kaggle"
LANE = os.environ.get("NODE_LANE") or "kaggle"
HOST = os.uname().nodename[:60]


def poll_loop():
    last = None
    idle = 0
    refused = 0
    while True:
        try:
            payload = {"token": NODE_TOKEN, "node_id": NODE_ID,
                       "lane": LANE, "host": HOST}
            if last:
                payload["result"] = last
            req = urllib.request.Request(
                PANEL + "/api/v1/node/poll", data=json.dumps(payload).encode(),
                headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=45) as r:
                cmd = (json.loads(r.read() or b"{}") or {}).get("cmd")
            last = forward(cmd) if cmd else None
            idle = 0
            # An agent that is alive and not listening is the failure that
            # leaves a lane answering the panel while refusing every request.
            note = str((last or {}).get("out") or "")
            if (last or {}).get("code") == 0 and "Connection refused" in note:
                refused += 1
                if refused >= 2:
                    print("agent is not listening — restarting", flush=True)
                    restart_agent()
                    refused = 0
            else:
                refused = 0
        except Exception as e:
            idle += 1
            if idle in (1, 10, 60):
                print("poll:", str(e)[:160], flush=True)
            time.sleep(2)


if not TUNNEL_ON and PANEL:
    threading.Thread(target=poll_loop, name="poll", daemon=True).start()

print("URL", url, flush=True)
relay(f"URL {url} | agent", "kaggle node up")
if PANEL:
    try:
        urllib.request.urlopen(urllib.request.Request(
            f"{PANEL}/api/v1/ingest", data=json.dumps({"url": url, "user": "", "pass": "",
                                 "host": HOST, "ref": REF, "role": "__ROLE__",
                                 "mode": "tunnel" if TUNNEL_ON else "poll",
                                 "token": NODE_TOKEN, "started": int(T0)}).encode(),
            headers={"Content-Type": "application/json"}), timeout=15).read()
    except Exception as e:
        print("panel ingest failed", e, flush=True)

def write_state(extra=None):
    st = {"url": url, "user": USER, "pass": PASS, "host": HOST,
          "started": int(T0), "expires": int(T0 + LIFETIME),
          "kernel": REF, "mode": "tunnel" if TUNNEL_ON else "poll",
          "pid": {"agent": agent.pid, "cfd": cfd.pid if cfd else None}}
    if extra:
        st.update(extra)
    os.makedirs("/root/knode/state", exist_ok=True)
    os.makedirs("/root/knode/logs", exist_ok=True)
    open("/root/knode/state/session.json", "w").write(json.dumps(st, indent=1))

write_state()

renewed = False
# Start the clock at boot instead of 0. With 0 the very first loop iteration
# fires a full write_state + git push, which put a blocking github round trip
# exactly where the kernel is most likely to be watched.
last_sync = time.time()


def git_push():
    """Push the heartbeat on a thread; a slow github never stalls the loop."""
    out = sh("cd /root/knode && git add -A && "
             "git commit -q -m 'node: heartbeat' && git push -q origin HEAD", t=60)
    if out and ("ERR" in out or "fatal" in out or "error:" in out):
        print("sync:", out[-200:], flush=True)
while True:
    time.sleep(30)
    age = time.time() - T0
    alive = agent.poll() is None and (cfd is None or cfd.poll() is None)

    if not alive:
        relay(f"DEAD agent={agent.poll()} cfd={cfd.poll()}", "kaggle node dead")
        print("tunnel died", flush=True)
        break

    if SYNC_ON and time.time() - last_sync > SYNC_EVERY:
        last_sync = time.time()
        write_state({"age_s": int(age)})
        os.makedirs("/root/knode/logs", exist_ok=True)
        with open("/root/knode/logs/session.log", "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} alive age={int(age)}s url={url}\n")
        alive_panel = panel_ping(reingest=True)
        print("panel", "ok" if alive_panel else "unreachable", flush=True)
        if not any(t.name == "gitsync" and t.is_alive() for t in threading.enumerate()):
            threading.Thread(target=git_push, name="gitsync", daemon=True).start()

    if age > RENEW_AT and not renewed and SYNC_ON:
        print("renewing", flush=True)
        # refresh from the repo first: the panel may have updated the template
        sh("cd /root/knode && git pull -q --rebase origin HEAD", t=90)
        # the panel renders the notebook (secrets live in its env) and commits
        # it to the private repo; the node just relays what it pulled
        try:
            nb_text = open("/root/knode/notebook/nb.ipynb").read()
        except Exception:
            nb_text = ""
        if not nb_text:
            print("renew skipped: notebook missing from repo", flush=True)
            relay("RENEW SKIPPED no notebook", "kaggle renew")
        else:
            owner, slug = REF.split("/", 1)
            r = kaggle("SaveKernel", {
                "slug": REF, "newTitle": slug, "text": nb_text,
                "language": "python", "kernelType": "notebook", "isPrivate": True,
                "enableGpu": False, "enableTpu": False, "enableInternet": True,
                "datasetDataSources": [], "competitionDataSources": [],
                "kernelDataSources": [], "modelDataSources": [], "categoryIds": [],
                "kernelExecutionType": "SAVE_AND_RUN_ALL",
            })
            ok = isinstance(r, dict) and r.get("versionNumber")
            print("renew push:", json.dumps(r)[:300], flush=True)
            relay(f"RENEW {'v' + str(r.get('versionNumber')) if ok else json.dumps(r)[:150]}",
                  "kaggle renew")
            write_state({"renewed_at": int(time.time()), "renew_result": r})
            # a full session table can refuse the push; keep retrying rather
            # than leaving the node to die at the 12 h cap
            if ok:
                renewed = True

print("== node stopped ==", flush=True)
relay("STOPPED", "kaggle node")
'''


def render(ref: str = "", role: str = "primary", sync=None, tunnel=None) -> str:
    vals = {
        "__GH_PAT__": os.environ.get("GH_PAT", ""),
        "__KAGGLE_KEY__": os.environ.get("KAGGLE_KEY", ""),
        "__KAGGLE_USER__": os.environ.get("KAGGLE_USER", ""),
        "__REPO__": os.environ.get("GH_REPO", "YOURNAME/nexora-panel"),
        "__REF__": ref or os.environ.get("KAGGLE_REF", "YOURNAME/nexora-node"),
        "__NTFY_TOPIC__": os.environ.get("NTFY_TOPIC", "YOUR_NTFY_TOPIC"),
        "__PANEL_URL__": os.environ.get("PANEL_URL", "https://your-panel.onrender.com"),
        "__NODE_TOKEN__": os.environ.get("NODE_TOKEN", ""),
        "__ROLE__": role,
        "__TUNNEL_ON__": "True" if (tunnel if tunnel is not None else
                                     os.environ.get("NEXORA_NODE_TUNNEL", "1")
                                     not in ("0", "false", "no")) else "False",
        "__SYNC_ON__": "True" if (sync if sync is not None else
                                  os.environ.get("NEXORA_NODE_SYNC", "1")
                                  not in ("0", "false", "no")) else "False",
    }
    body = TEMPLATE
    for k, v in vals.items():
        body = body.replace(k, v)

    nb = {
        "cells": [{
            "cell_type": "code", "id": "node", "execution_count": None,
            "metadata": {}, "outputs": [],
            "source": body.splitlines(keepends=True),
        }],
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.11"},
        },
        "nbformat": 4, "nbformat_minor": 5,
    }
    return json.dumps(nb)


if __name__ == "__main__":
    out = render()
    if "--out" in sys.argv:
        path = sys.argv[sys.argv.index("--out") + 1]
        open(path, "w").write(out)
        print(f"wrote {path} ({len(out)} bytes)")
    else:
        sys.stdout.write(out)
