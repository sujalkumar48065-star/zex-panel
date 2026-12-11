"""Drive the real session_tick through a full A/B lifecycle with fake Kaggle.

This is the test that matters: a handover must never save the standby while the
active slot is alive, and a healthy active slot must never be pushed beside.
"""
import os, sys, time, json, types

os.environ.setdefault("PORT", "10098")
os.environ["ADMIN_PASSWORD"] = "test"
os.environ["GH_PAT"] = ""
os.environ["KAGGLE_KEY"] = ""

import server
import sessions

calls = {"push": [], "health": 0, "resume": []}
fake = {}


def fake_status(ref, ttl=0):
    return 200, {"status": fake.get(ref, "COMPLETE"), "versionNumber": 1}


def fake_push(ref, force=False, role="primary"):
    calls["push"].append({"ref": ref, "role": role, "t": int(time.time())})
    fake.setdefault(ref, "QUEUED")
    return 200, {"versionNumber": 7}


def fake_health(*a, **k):
    calls["health"] += 1
    return 200, {"ok": True}


def fake_resume(url):
    calls["resume"].append(url)


server.kaggle_status_ref = fake_status
server.kaggle_push = fake_push
server.node_forward = fake_health
server.resume_hosted = fake_resume
server.is_leader = lambda: True
server.notify = lambda *a, **k: None
server.store_save = lambda *a, **k: None       # keep the test off the disk store
server.audit = lambda *a, **k: None

A, B = "owner/node", "owner/node-b"
server.STORE["settings"]["kaggle_ref"] = A
server.STORE["settings"]["kaggle_ref_b"] = B
server.STORE["sessions_ab"] = {}
server.kaggle_ref = lambda: A
server.kaggle_ref_b = lambda: B
server.kaggle_cool = lambda: 0
server.settings = lambda: server.STORE.setdefault("settings", {})

st = server.session_ab()
now = int(time.time())
st["slots"]["a"].update({"status": "RUNNING", "started": now - 600,
                         "stop_at": now + 42600, "last_seen": now})
st["slots"]["b"].update({"status": "COMPLETE"})
fake[A] = "RUNNING"
fake[B] = "COMPLETE"

ok = True


def check(label, cond, extra=""):
    global ok
    print(("PASS " if cond else "FAIL ") + label + ((" · " + str(extra)) if extra else ""))
    ok = ok and cond


# 1. Healthy A: no handover, no push.
r = server.session_tick()
check("healthy A makes no handover", (st.get("handover") is None) and not calls["push"], r)

# 2. Manual rotate while A is alive: armed only, still no push.
st["force_rotate"] = True
r = server.session_tick()
check("rotate with live A arms without pushing",
      (st.get("handover") or {}).get("phase") == "armed" and not calls["push"], r)

# 3. Ticks keep waiting while A is alive (a few minutes).
for _ in range(4):
    r = server.session_tick()
check("armed stays armed while A runs", not calls["push"], r)

# 4. A dies. The next tick pushes the standby exactly once.
fake[A] = "COMPLETE"
r = server.session_tick()
check("A death pushes B once",
      len(calls["push"]) == 1 and calls["push"][0]["ref"] == B
      and calls["push"][0]["role"] == "standby", calls["push"])
check("handover moved to starting", (st.get("handover") or {}).get("phase") == "starting")

# 5. More ticks while B is QUEUED must not push again.
fake[B] = "QUEUED"
for _ in range(3):
    server.session_tick()
check("no second push while B boots", len(calls["push"]) == 1, calls["push"])

# 6. B checks in through the real ingest path.
slot = sessions.note_ingest(st, B, "https://tunnel.example", int(time.time()))
check("ingest maps B to its slot", slot == "b", slot)
fake[B] = "RUNNING"
r = server.session_tick()
check("B check-in moves handover to waiting",
      (st.get("handover") or {}).get("phase") == "waiting", r)

# 7. Once B's health answers, promote and resume once.
for _ in range(3):
    r = server.session_tick()
    if st.get("active") == "b":
        break
check("B promoted to active", st.get("active") == "b", r)
check("projects resumed exactly once after promotion", len(calls["resume"]) == 1, calls["resume"])
check("handover cleared after promotion", st.get("handover") is None)
check("A retired, B active",
      st["slots"]["a"]["role"] == "idle" and st["slots"]["b"]["role"] == "active",
      {k: v["role"] for k, v in st["slots"].items()})

# 8. Now B is active; kill it and prove the pair rotates back.
fake[B] = "ERROR"
r = server.session_tick()
check("B death starts a handover back to A",
      (st.get("handover") or {}).get("to") == "a", r)
check("still only two pushes so far", len(calls["push"]) == 2, calls["push"])

# 9. An UNKNOWN status is not death: no push.
server.STORE["sessions_ab"] = {}
st = server.session_ab()
now = int(time.time())
st["slots"]["a"].update({"status": "RUNNING", "started": now - 600,
                         "stop_at": now + 42600, "last_seen": now})
st["slots"]["b"].update({"status": "UNKNOWN"})
fake[A] = "RUNNING"
before = len(calls["push"])
for _ in range(2):
    server.session_tick()
check("UNKNOWN status does not trigger a push", len(calls["push"]) == before, calls["push"])

# 10. A decommissioned standby can never be pushed: clearing the setting must
#     switch the pair off, not leave a slot pointing at a notebook nobody owns.
server.STORE["settings"]["kaggle_ref_b"] = ""
server.kaggle_ref_b = lambda: ""
server.STORE["sessions_ab"] = {}
st = server.session_ab()
st["slots"]["a"].update({"status": "COMPLETE", "started": now - 60, "stop_at": now + 100})
st["force_rotate"] = True
before = len(calls["push"])
r = server.session_tick()
check("no push without a configured standby", len(calls["push"]) == before, r)
check("standby slot ref is cleared, not stale", st["slots"]["b"]["ref"] == "",
      st["slots"]["b"]["ref"])
check("pair reports disabled with a reason",
      st["effective"] is False, sessions.summary(st)["reason"])

print()
print("RESULT", "PASS" if ok else "FAIL", "| pushes:", [x["ref"] for x in calls["push"]])
sys.exit(0 if ok else 1)
