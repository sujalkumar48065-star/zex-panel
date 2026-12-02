#!/usr/bin/env python3
"""Nexora node runner — host agnostic.

Runs on anything with Python 3.9+ and outbound HTTPS: a Lightning Studio, a
GitHub Actions runner, a VPS, a phone in Termux. It never binds a port and
never accepts an inbound connection.

    PANEL=https://panel NODE_TOKEN=... GH_PAT=... python3 node_runner.py

What it does, in order:

  1. clone (or fast-forward) the private state repo into NODE_ROOT
  2. start agent.py with autostart off and a loopback bind
  3. check in with the panel, reporting mode=poll and its lane
  4. answer the panel's reverse channel: pull one request, run it against the
     local agent, post the answer back
  5. restart the agent if it dies, and keep going

Two settings are load-bearing and are not optional:

  AGENT_AUTOSTART=0   The state branch restores projects marked autostart, and
                      the supervisor launches them on its first tick. A music
                      bot streaming through rotating proxies is exactly the
                      traffic pattern Kaggle kills a notebook for — every node
                      died 2-4 minutes in with "Canceled by backend" until this
                      was off. The node takes orders; it starts nothing.

  AGENT_BIND=127.0.0.1  A listener on 0.0.0.0 is a public service. Loopback is
                      all the reverse channel needs.
"""
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

PANEL = os.environ.get("PANEL", "").rstrip("/")
TOKEN = os.environ.get("NODE_TOKEN", "").strip()
PAT = os.environ.get("GH_PAT", "").strip()
# The handoff repo carries this runner; the state repo carries agent.py. Two
# repos, two jobs — and a runner pointed at the wrong one polls with nothing
# behind it, which looks exactly like a lane that is up.
REPO = (os.environ.get("AGENT_REPO") or os.environ.get("REPO")
        or "YOURNAME/nexora-panel").strip()
LANE = os.environ.get("NODE_LANE", "generic").strip()
NODE_ID = os.environ.get("NODE_ID", LANE).strip() or "node"
HOST = os.uname().nodename[:60]
ROOT = os.environ.get("NODE_ROOT", "/root/knode").strip()
PORT = int(os.environ.get("AGENT_PORT", "8080").strip() or 8080)
POLL_TIMEOUT = int(os.environ.get("NODE_POLL_TIMEOUT", "45"))
AGENT = os.path.join(ROOT, "agent.py")

STOP = False
STARTED = time.time()
agent = None


def say(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def sh(cmd: str, timeout: int = 300) -> str:
    try:
        p = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           timeout=timeout)
        return (p.stdout + p.stderr).strip()
    except Exception as e:
        return "ERR " + str(e)


def beat_panel(step: str, msg: str) -> None:
    """One line to the panel before anything can fail.

    A runner that dies before its first poll is invisible: the panel only
    learns about a lane when the lane talks. This makes a dead runner a
    recorded event instead of six silent hours.
    """
    try:
        post("/api/v1/node/progress",
             {"lane": LANE, "step": step, "msg": msg[:180], "token": TOKEN}, 15)
    except Exception:
        pass


def clone() -> None:
    if not PAT:
        say("no GH_PAT — cannot fetch the agent; refusing to run")
        raise SystemExit(2)
    url = "https://x-access-token:%s@github.com/%s.git" % (PAT, REPO)
    if os.path.isdir(os.path.join(ROOT, ".git")):
        out = sh("cd %s && git fetch -q origin HEAD && git reset -q --hard "
                 "FETCH_HEAD" % ROOT, 240)
    else:
        sh("rm -rf %s" % ROOT, 60)
        out = sh("git clone --depth 1 %s %s" % (url, ROOT), 300)
    say("repo: " + (out[-120:] or "ok"))


def agent_tail(n: int = 12) -> str:
    """Last lines of the agent's own log — the only view of a crash loop."""
    logdir = os.environ.get("TMPDIR") or tempfile.gettempdir()
    path = os.path.join(logdir, "nexora-agent.log")
    try:
        with open(path, "r", errors="replace") as f:
            lines = f.readlines()[-n:]
        return " / ".join(x.strip() for x in lines if x.strip())[:400]
    except Exception:
        return ""


def spawn():
    env = dict(os.environ)
    env.update({
        "AGENT_TOKEN": TOKEN,
        "AGENT_PORT": str(PORT),
        # /root is writable on a Kaggle box and not on a GitHub runner, where
        # the user is `runner`. Defaulting there made the agent die on its
        # first makedirs() — a lane that polled forever with nothing behind it.
        "AGENT_ROOT": os.environ.get("AGENT_ROOT") or os.path.join(ROOT, "projects"),
        "AGENT_REPO": "https://github.com/%s.git" % REPO,
        "AGENT_AUTOSTART": "0",
        "AGENT_BIND": "127.0.0.1",
        "GH_PAT": PAT,
        "CUDA_VISIBLE_DEVICES": "",
        "NVIDIA_VISIBLE_DEVICES": "none",
        "PYTORCH_CUDA_ALLOC_CONF": "max_split_size_mb:1",
    })
    # /tmp is not writable on every host. Termux refuses it outright, and the
    # runner is meant to work on anything with Python and outbound HTTPS.
    logdir = os.environ.get("TMPDIR") or tempfile.gettempdir()
    try:
        os.makedirs(logdir, exist_ok=True)
    except Exception:
        pass
    log = open(os.path.join(logdir, "nexora-agent.log"), "w")
    proc = subprocess.Popen([sys.executable, "-u", AGENT], env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    say("agent pid %d on 127.0.0.1:%s" % (proc.pid, PORT))
    return proc


def post(path: str, body: dict, timeout: int):
    req = urllib.request.Request(PANEL + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def tail_file(path: str, n: int = 40) -> str:
    try:
        with open(path, "r", errors="replace") as f:
            return "\n".join(x.rstrip() for x in f.readlines()[-n:])[-3000:]
    except Exception as e:
        return "ERR " + str(e)[:120]


def diag() -> dict:
    """What this lane looks like from the inside, answered without the agent.

    A lane whose agent is dead still polls, so the panel can only ever see a
    timeout. This is the question it can ask instead of guessing: is the
    process alive, what port did it take, and what did it say before it died.
    """
    base = os.path.dirname(ROOT.rstrip("/")) or ROOT
    alive = agent is not None and agent.poll() is None
    listening = False
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=3):
            listening = True
    except Exception:
        pass
    return {
        "lane": LANE, "host": HOST, "pid": os.getpid(),
        "port": PORT, "port_free": port_free(PORT),
        "agent_alive": alive,
        "agent_rc": None if alive or agent is None else agent.poll(),
        "agent_file": os.path.isfile(AGENT),
        "agent_listening": listening,
        "agent_answers": agent_answers(PORT),
        "root": ROOT, "root_writable": os.access(ROOT, os.W_OK) if os.path.isdir(ROOT) else False,
        "uptime_s": int(time.time() - STARTED),
        "agent_log": tail_file(os.path.join(os.environ.get("TMPDIR") or tempfile.gettempdir(),
                                            "nexora-agent.log")),
        "lane_log": tail_file(os.path.join(base, "lane.log")),
    }


def restart_agent() -> dict:
    """Kill this host's agent and start a fresh one.

    The panel cannot SSH into a Kaggle notebook or a studio, and a runner
    whose agent died looks alive from every angle except the one that matters:
    it polls forever and refuses every request. The runner can fix that itself
    because it is the thing that owns the process.
    """
    global agent
    before = diag()
    if agent is not None and agent.poll() is None:
        try:
            agent.terminate()
            try:
                agent.wait(8)
            except Exception:
                agent.kill()
        except Exception:
            pass
    time.sleep(1)
    agent = spawn()
    time.sleep(2)
    say("panel repair: agent restarted")
    return {"restarted": True, "before": before, "after": diag()}


def _reexec_later(delay: float = 3.0) -> None:
    """Replace this process with the freshly pulled copy of itself.

    Delayed so the answer to /__update is posted on the next poll turn before
    the process image changes; an immediate exec would drop the very reply the
    panel is waiting for.
    """
    def go():
        time.sleep(delay)
        say("re-exec after update")
        try:
            os.execv(sys.executable, [sys.executable, "-u",
                                      os.path.abspath(__file__)] + sys.argv[1:])
        except Exception as e:
            say("re-exec failed: " + str(e)[:120])
    threading.Thread(target=go, daemon=True).start()


def update_tree() -> dict:
    """Pull the runner's own repo, restart the agent, then re-exec."""
    out = sh("cd %s && git fetch -q origin HEAD && git reset -q --hard "
             "FETCH_HEAD" % ROOT, 240)
    after = restart_agent()
    _reexec_later(3.0)
    return {"pulled": out[-300:] or "ok", "restart": after, "reexec_in": 3}


def forward(cmd: dict) -> dict:
    """Run one panel request against the local agent and return its answer."""
    path = cmd.get("path") or "/health"
    if path == "/__diag":
        return {"id": cmd.get("id"), "code": 200,
                "out": json.dumps(diag(), default=str)[:20000]}
    if path == "/__restart":
        return {"id": cmd.get("id"), "code": 200,
                "out": json.dumps(restart_agent(), default=str)[:20000]}
    if path == "/__update":
        return {"id": cmd.get("id"), "code": 200,
                "out": json.dumps(update_tree(), default=str)[:20000]}
    method = cmd.get("method") or "GET"
    body = cmd.get("body")
    data = json.dumps(body).encode() if (method != "GET" and body is not None) else None
    req = urllib.request.Request("http://127.0.0.1:%s%s" % (PORT, path),
                                 data=data, method=method)
    req.add_header("X-Node-Token", TOKEN)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=cmd.get("timeout") or 60) as r:
            return {"id": cmd.get("id"), "code": r.status,
                    "out": r.read().decode("utf-8", "replace")}
    except urllib.error.HTTPError as e:
        return {"id": cmd.get("id"), "code": e.code,
                "out": e.read().decode("utf-8", "replace")}
    except Exception as e:
        return {"id": cmd.get("id"), "code": 0, "out": "ERR " + str(e)}


def ingest() -> None:
    try:
        post("/api/v1/ingest", {"url": "", "user": "", "pass": "",
                                "host": HOST, "ref": "",
                                "role": LANE, "mode": "poll",
                                "lane": LANE, "node_id": NODE_ID,
                                "token": TOKEN,
                                "started": int(time.time())}, 20)
        say("checked in as lane=" + LANE)
    except Exception as e:
        say("ingest failed: " + str(e)[:120])


def port_free(port) -> bool:
    sock = socket.socket()
    try:
        sock.bind(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def agent_answers(port: int) -> bool:
    try:
        req = urllib.request.Request("http://127.0.0.1:%s/health" % port)
        req.add_header("X-Node-Token", TOKEN)
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status == 200
    except Exception:
        return False


def main() -> int:
    global PORT
    if not PANEL or not TOKEN:
        say("PANEL and NODE_TOKEN are required")
        return 2
    beat_panel("runner", "pid %d · repo %s · root %s" % (os.getpid(), REPO, ROOT))
    clone()
    # Two runners on one host fight over one port, and the loser's agent dies
    # in a respawn loop while its poll loop keeps answering — a lane that looks
    # alive and refuses every request. An agent that already answers is this
    # host's agent, so this process is the duplicate.
    if agent_answers(PORT):
        say("an agent already answers on %s — duplicate runner, leaving" % PORT)
        return 0
    if not port_free(PORT):
        for alt in range(PORT + 1, PORT + 40):
            if port_free(alt):
                say("port %s is taken by something else — agent moves to %s"
                    % (PORT, alt))
                PORT = alt
                break
    globals()["agent"] = spawn()
    ingest()
    last = None
    misses = 0
    refused = 0
    beat = 0.0
    while not STOP:
        if agent.poll() is not None:
            say("agent exited (%s) — respawning" % agent.returncode)
            # A crash loop used to be invisible from the panel: the runner kept
            # beating, so the lane looked alive while refusing every request.
            # The reason now rides the next beat.
            beat_panel("agent", "exit %s · %s" % (agent.returncode, agent_tail()))
            time.sleep(3)
            globals()["agent"] = spawn()
            time.sleep(5)
        try:
            payload = {"token": TOKEN, "node_id": NODE_ID,
                       "lane": LANE, "host": HOST}
            if last:
                payload["result"] = last
            reply = post("/api/v1/node/poll", payload, POLL_TIMEOUT) or {}
            cmd = reply.get("cmd")
            last = forward(cmd) if cmd else None
            misses = 0
            # An agent that exited is caught by poll(). An agent that is alive
            # and not listening is not — and that is the failure that leaves a
            # lane answering the panel while refusing every request.
            note = str((last or {}).get("out") or "")
            if (last or {}).get("code") == 0 and "Connection refused" in note:
                refused += 1
                if refused >= 2:
                    say("agent is not listening — restarting it")
                    try:
                        agent.terminate()
                    except Exception:
                        pass
                    time.sleep(2)
                    globals()["agent"] = spawn()
                    refused = 0
            else:
                refused = 0
        except Exception as e:
            misses += 1
            if misses in (1, 10, 60):
                say("poll: " + str(e)[:120])
            time.sleep(min(2 * misses, 20))
        if time.time() - beat > 300:
            beat = time.time()
            ingest()
    return 0


def bye(*_a):
    global STOP
    STOP = True
    say("stopping")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    sys.exit(main())
