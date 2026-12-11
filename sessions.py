"""Kaggle A/B session rotation.

One account, two notebook slots. Only one slot hosts work at a time: the
standby slot is started after the active slot is confirmed gone, never beside
it. Kaggle's scheduler is account-wide, so pushing while a session is healthy
is what turns a handover into a cancellation.

This module keeps the ledger only. server.py owns the Kaggle calls, the node
health check and the project resume, because those already exist there.
"""

import time

DEFAULTS = {
    "enabled": True,
    # Stop accepting new work at 11h50m; Kaggle's hard cap is 12h.
    "rotate_after_s": 11 * 3600 + 50 * 60,
    "session_max_s": 12 * 3600,
    "retry_limit": 3,
    "retry_gap_s": 5 * 60,
    "verify_timeout_s": 10 * 60,
}


def _now() -> int:
    return int(time.time())


def _slot(ref: str) -> dict:
    return {
        "ref": ref,
        "role": "standby",
        "status": "UNKNOWN",
        "started": 0,
        "stop_at": 0,
        "last_seen": 0,
        "url": "",
        "version": 0,
        "failure": "",
        "checked": 0,
        "note": "",
    }


def ensure(store: dict, ref_a: str, ref_b: str) -> dict:
    """Return the A/B ledger, creating or repairing it in place."""
    st = store.setdefault("sessions_ab", {})
    if not isinstance(st, dict):
        st = {}
        store["sessions_ab"] = st
    for key, value in DEFAULTS.items():
        if key not in st:
            st[key] = value
    if st.get("active") not in ("a", "b"):
        st["active"] = "a"
    slots = st.setdefault("slots", {})
    if not isinstance(slots, dict):
        slots = {}
        st["slots"] = slots
    for name, ref in (("a", ref_a), ("b", ref_b)):
        cur = slots.get(name)
        if not isinstance(cur, dict):
            cur = _slot(ref)
            slots[name] = cur
        # A changed notebook ref is a new slot, not the old slot's history.
        if ref and cur.get("ref") != ref:
            fresh = _slot(ref)
            fresh["role"] = cur.get("role") or "standby"
            slots[name] = fresh
        elif ref:
            cur["ref"] = ref
        else:
            # No ref means no such slot. Keeping the old one would let a
            # handover push a notebook the operator has since removed.
            cur["ref"] = ""
            cur["status"] = "UNKNOWN"
            cur["last_seen"] = 0
            cur["url"] = ""
    active = st.get("active") or "a"
    if active in slots:
        slots[active]["role"] = "active"
    st.setdefault("handover", None)
    st.setdefault("history", [])
    if not isinstance(st["history"], list):
        st["history"] = []
    st["history"] = st["history"][-40:]
    return st


def slot_for_ref(st: dict, ref: str):
    for name, row in (st.get("slots") or {}).items():
        if ref and row.get("ref") == ref:
            return name
    return None


def note_ingest(st: dict, ref: str, url: str, started: int,
                role: str = "", now: int = 0) -> str:
    """Record a node check-in. Returns the slot name, or "" if unknown."""
    now = now or _now()
    name = slot_for_ref(st, ref)
    if not name:
        return ""
    row = st["slots"][name]
    row["last_seen"] = now
    row["url"] = url or row.get("url") or ""
    if started:
        row["started"] = int(started)
    if not row.get("started"):
        row["started"] = now
    row["stop_at"] = int(row["started"]) + int(st.get("session_max_s") or 43200)
    if role:
        row["note"] = str(role)[:32]
    active = st.get("active") or "a"
    row["role"] = "active" if name == active else "standby"
    hand = st.get("handover") or {}
    if name == hand.get("to"):
        hand["target_seen"] = now
    return name


def mark_status(st: dict, name: str, status: str, failure: str = "",
                version=0, now: int = 0) -> None:
    row = (st.get("slots") or {}).get(name)
    if not row:
        return
    now = now or _now()
    row["status"] = str(status or "UNKNOWN").upper()
    row["failure"] = str(failure or "")[:400]
    row["checked"] = now
    if version:
        row["version"] = int(version)


def is_alive(status: str) -> bool:
    return str(status or "").upper() in ("RUNNING", "QUEUED", "PENDING")


# Only these mean Kaggle has ended the run. "UNKNOWN" is not one of them: an
# API failure is ignorance, and treating ignorance as death is how a healthy
# session gets cancelled by a standby push. Kaggle's kernel states use both
# spellings of cancelled depending on the endpoint.
DEAD = {"COMPLETE", "COMPLETED", "ERROR", "FAILED", "CANCELED", "CANCELLED",
        "NOT_FOUND", "STOPPED", "EXPIRED"}


def is_dead(status: str) -> bool:
    return str(status or "").upper() in DEAD


def active_row(st: dict) -> dict:
    return (st.get("slots") or {}).get(st.get("active") or "a") or {}


def due(st: dict, status: str, stale_s: int, now: int = 0):
    """Why the active slot should hand over, or None.

    `stale_s` is the age of the last real answer from the active node, not the
    age of its last poll. A poll is not an answer.
    """
    now = now or _now()
    row = active_row(st)
    started = int(row.get("started") or 0)
    age = now - started if started else 0
    max_s = int(st.get("session_max_s") or 43200)
    rotate_after = int(st.get("rotate_after_s") or (11 * 3600 + 50 * 60))
    up = str(status or "?").upper()
    if started and age >= max_s:
        return "expired"
    if started and age >= rotate_after and is_dead(up):
        return "expiry"
    # Positive evidence only. An UNKNOWN answer from a flaky API is not proof
    # that the notebook stopped, and a push based on it cancels a live run.
    if is_dead(up):
        return "down"
    if up == "RUNNING" and stale_s > 1200:
        return "zombie"
    return None


def begin(st: dict, reason: str, now: int = 0) -> dict:
    """Queue a handover from the active slot to the other one."""
    now = now or _now()
    cur = st.get("active") or "a"
    target = "b" if cur == "a" else "a"
    hand = {
        "from": cur,
        "to": target,
        "reason": str(reason or "handover")[:80],
        # "armed" is a handover that has been requested but must not push yet:
        # the active slot is still alive. Kaggle's scheduler is account-wide,
        # so pushing beside it is what turns a handover into a cancellation.
        "phase": "armed",
        "waiting_for": cur,
        "status": "",
        "started": now,
        "attempts": 0,
        "next_at": now,
        "target_seen": 0,
        "error": "",
    }
    st["handover"] = hand
    return hand


def attempt(st: dict, now: int = 0) -> dict:
    hand = st.get("handover") or {}
    hand["attempts"] = int(hand.get("attempts") or 0) + 1
    hand["next_at"] = (now or _now()) + int(st.get("retry_gap_s") or 300)
    hand["phase"] = "starting"
    hand["error"] = ""
    st["handover"] = hand
    return hand


def target(st: dict) -> dict:
    hand = st.get("handover") or {}
    return (st.get("slots") or {}).get(hand.get("to") or "") or {}


def fail(st: dict, error: str, now: int = 0) -> bool:
    """Record a failed attempt. True when the retry budget is exhausted."""
    now = now or _now()
    hand = st.get("handover") or {}
    hand["error"] = str(error or "handover failed")[:400]
    hand["phase"] = "retrying"
    hand["next_at"] = now + int(st.get("retry_gap_s") or 300)
    st["handover"] = hand
    return int(hand.get("attempts") or 0) >= int(st.get("retry_limit") or 3)


def promote(st: dict, now: int = 0) -> dict:
    """Make the handover target active and retire the old slot."""
    now = now or _now()
    hand = st.get("handover") or {}
    old = hand.get("from") or st.get("active") or "a"
    new = hand.get("to") or ("b" if old == "a" else "a")
    slots = st.get("slots") or {}
    if old in slots:
        slots[old]["role"] = "idle"
        slots[old]["note"] = "retired after handover"
    if new in slots:
        slots[new]["role"] = "active"
        slots[new]["note"] = "active after handover"
    st["active"] = new
    st["handover"] = None
    st["history"].append({
        "at": now, "from": old, "to": new,
        "reason": hand.get("reason") or "handover",
    })
    st["history"] = st["history"][-40:]
    return {"from": old, "to": new}


def summary(st: dict, now: int = 0) -> dict:
    now = now or _now()
    slots = {}
    for name, row in (st.get("slots") or {}).items():
        started = int(row.get("started") or 0)
        stop_at = int(row.get("stop_at") or 0)
        seen = int(row.get("last_seen") or 0)
        status = str(row.get("status") or "UNKNOWN").upper()
        # `live` is about the node answering, not about what Kaggle says. A
        # notebook can be RUNNING in Kaggle's book while its tunnel has been
        # dead for hours; calling that live is the exact lie that made the
        # dashboard look healthy while every project call failed.
        reachable = bool(seen and now - seen <= 900)
        slots[name] = {
            "slot": name,
            "ref": row.get("ref") or "",
            "role": row.get("role") or "standby",
            "status": status,
            "started": started,
            "stop_at": stop_at,
            "age_s": max(0, now - started) if started else 0,
            "remaining_s": max(0, stop_at - now) if stop_at else 0,
            "last_seen": seen,
            "stale_s": (now - seen) if seen else 0,
            "reachable": reachable,
            "live": reachable,
            "url": row.get("url") or "",
            "version": row.get("version") or 0,
            "failure": row.get("failure") or "",
            "note": row.get("note") or "",
        }
    hand = st.get("handover")
    configured = bool((st.get("slots") or {}).get("a", {}).get("ref")
                      and (st.get("slots") or {}).get("b", {}).get("ref"))
    requested = bool(st.get("enabled", True))
    effective = requested and configured
    return {
        # `enabled` is what the supervisor actually does. `requested` keeps the
        # operator's intent so turning B on later does not need a second visit.
        "enabled": effective,
        "requested": requested,
        "configured": configured,
        "reason": "" if effective else (
            "standby notebook not configured" if requested
            else "switched off in settings"),
        "active": st.get("active") or "a",
        "slots": slots,
        "handover": hand,
        "history": list(st.get("history") or [])[-12:],
        "settings": {
            "rotate_after_s": int(st.get("rotate_after_s") or 0),
            "session_max_s": int(st.get("session_max_s") or 0),
            "retry_limit": int(st.get("retry_limit") or 0),
            "retry_gap_s": int(st.get("retry_gap_s") or 0),
            "verify_timeout_s": int(st.get("verify_timeout_s") or 0),
        },
    }
