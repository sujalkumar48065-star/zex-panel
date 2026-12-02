"""airoutes.py — panel-side AI + proxy routes, isolated so a failure is local.

server.py imports this inside try/except and calls `handle(...)` at the top of
do_GET / do_POST. If anything in here raises, the handler returns 502 for that
one request and the rest of the panel keeps serving. Nothing at import time
touches the network or requires a key.

OpenAI-compatible surface (base_url = https://panel/v1)
--------------------------------------------------------
GET  /v1/models                     catalogue, ?ready=1 for live lanes only
POST /v1/chat/completions           chat, stream:true -> SSE
POST /v1/completions                legacy prompt shape, mapped to chat

Panel AI surface
----------------
GET  /api/v1/ai/providers           registry with key state per provider
GET  /api/v1/ai/models              full catalogue, optional ?provider=
GET  /api/v1/ai/stats               usage counters + sync history
GET  /api/v1/ai/route               best lane for a task (?task=code)
POST /api/v1/ai/sync                resync model lists
POST /api/v1/ai/discover            import providers from the public dataset
POST /api/v1/ai/scan                register loopback OpenAI servers
POST /api/v1/ai/chat                chat, panel shape, never streams

Proxy pool
----------
GET  /api/v1/proxies                {summary, lanes}
GET  /api/v1/proxies/live           fastest alive proxies, masked
GET  /api/v1/proxies/export         plain-text live list, alive-only
POST /api/v1/proxies/ingest         add host:port lines
POST /api/v1/proxies/fetch          pull the public lists, then validate
POST /api/v1/proxies/validate       check a rotating slice (or the whole pool)
POST /api/v1/proxies/drop           remove everything not alive
POST /api/v1/proxies/config         change the row cap at runtime
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.parse as up

HERE = os.path.dirname(os.path.abspath(__file__))

try:
    import aihub
except Exception:  # a broken hub must not take the panel down
    aihub = None

try:
    import proxies
except Exception:
    proxies = None

POOL = None
POOL_LOCK = threading.Lock()
VALIDATOR_STARTED = False


def _pool():
    """One pool object, shared by chat rotation and the proxy tab."""
    global POOL
    with POOL_LOCK:
        if POOL is None and aihub is not None:
            path = os.environ.get("NEXORA_PROXY_STATE",
                                  os.path.join(HERE, "proxies.db"))
            POOL = aihub.IpPool(path)
            seed = os.environ.get("NEXORA_PROXY_SEED", "").strip()
            if seed:
                # NEXORA_PROXY_SEED="host:port,host:port:user:pass" — vendor
                # proxies and paid lanes go in on boot, before the scanner.
                lines = [x for x in seed.replace(";", "\n").splitlines() if x.strip()]
                try:
                    POOL.add_many(lines)
                except Exception:
                    pass
        return POOL


SEED_PATH = "data/proxies-alive.txt"


def load_seed(text: str) -> int:
    """Restore the alive set saved by the previous instance.

    A host without a disk starts with an empty database every cold start. The
    seed is what makes the second boot faster than the first: the proxies that
    answered last time go straight back in and get revalidated first.
    """
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    if not lines:
        return 0
    pool = _pool()
    if pool is None:
        return 0
    return int(pool.add_many(lines).get("added") or 0)


def alive_text(limit: int = 20_000) -> str:
    pool = _pool()
    return pool.alive_text(limit) if pool is not None else ""


def seed_text(limit_alive: int = 20_000, limit_unchecked: int = 40_000) -> str:
    pool = _pool()
    return pool.seed_text(limit_alive, limit_unchecked) if pool is not None else ""


def available() -> dict:
    return {"aihub": aihub is not None, "proxies": proxies is not None}


# --------------------------------------------------------------------------
# auth: the panel's own check when present, else the master key in a query.
# --------------------------------------------------------------------------
def _authed(handler) -> bool:
    checker = getattr(handler, "_authed", None)
    if callable(checker):
        try:
            if checker():
                return True
        except Exception:
            pass
    # External clients that cannot send a cookie pass ?key= or Bearer nx_.
    q = up.parse_qs(up.urlparse(handler.path).query)
    supplied = (q.get("key") or [""])[0]
    if not supplied:
        auth = handler.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            supplied = auth[7:].strip()
    if not supplied:
        return False
    # server.py owns the key table. Look it up through the loaded module so a
    # ?key= or Bearer works exactly as it does on the panel's own routes.
    checker = getattr(handler, "key_check", None)
    if not callable(checker):
        # `python server.py` loads the panel as __main__, not as `server`.
        for name in ("server", "__main__"):
            mod = sys.modules.get(name)
            checker = getattr(mod, "key_check", None) if mod else None
            if callable(checker):
                break
    if callable(checker):
        try:
            return bool(checker(supplied))
        except Exception:
            return False
    return False


def _send(handler, code: int, payload, ctype: str = "application/json",
          extra: dict | None = None):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
    handler.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
    for k, v in (extra or {}).items():
        handler.send_header(k, v)
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except Exception:
        pass


def _stream(handler, chunks):
    """Send SSE. The first chunk is pulled before headers go out, so a chain
    that fails everywhere still produces a real 502 instead of an empty 200."""
    it = iter(chunks)
    try:
        first = next(it)
    except StopIteration:
        _send(handler, 502, {"error": "no lane answered"})
        return
    except Exception as exc:
        _send(handler, 502, {"error": f"{type(exc).__name__}: {exc}"[:200]})
        return
    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream; charset=utf-8")
    handler.send_header("Cache-Control", "no-cache, no-transform")
    # No Content-Length is possible on a live stream, so the close is the
    # framing. Saying keep-alive here leaves the client waiting for EOF.
    handler.send_header("Connection", "close")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("Access-Control-Allow-Origin", "*")
    handler.close_connection = True
    handler.end_headers()
    try:
        handler.wfile.write(first)
        handler.wfile.flush()
        for chunk in it:
            handler.wfile.write(chunk)
            handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        return
    except Exception:
        return


def _openai_models(ready_only: bool = False) -> dict:
    rows = aihub.catalogue() if aihub else []
    if ready_only:
        rows = [r for r in rows if r["ready"]]
    return {"object": "list",
            "data": [{"id": r["id"], "object": "model", "owned_by": r["provider"],
                      "provider": r["provider"], "ready": r["ready"]} for r in rows]}


def _lane(name: str) -> dict | None:
    if aihub is None:
        return None
    return aihub.BY_ID.get(name)


# --------------------------------------------------------------------------
# background validation: keeps the pool honest without anyone clicking.
# --------------------------------------------------------------------------
def start_validator(interval: float | None = None, lane: str = "pollinations") -> None:
    global VALIDATOR_STARTED
    with POOL_LOCK:
        if VALIDATOR_STARTED:
            return
        VALIDATOR_STARTED = True

    interval = interval or getattr(aihub, "POOL_INTERVAL", 300.0)

    def note(msg: str, level: str = "INFO") -> None:
        # airoutes is imported by server.py, so the panel's log ring is one
        # module lookup away. Without it a validator cycle is invisible.
        mod = sys.modules.get("__main__") if hasattr(sys.modules.get("__main__"), "log") \
            else sys.modules.get("server")
        fn = getattr(mod, "log", None) if mod else None
        if callable(fn):
            try:
                fn(msg, level)
                return
            except Exception:
                pass
        print(f"{level} {msg}", flush=True)

    def loop():
        while True:
            time.sleep(max(60.0, float(interval)))
            pool = _pool()
            if pool is None:
                continue
            started = time.time()
            budget = max(60.0, float(interval) * 0.8)
            deadline = started + budget
            try:
                target = int(getattr(pool, "target", 200_000))
                if pool.count() < target:
                    lines = aihub.fetch_sources(limit_per_source=20_000)
                    if lines:
                        added = pool.add_many(lines)
                        if added.get("added", 0) == 0:
                            time.sleep(20)
                    pool.trim()
                provider = _lane(lane) or _lane("pollinations")
                if provider:
                    # Size follows what this box actually did last cycle. A
                    # free instance scans ~10/s, not the 80/s a dev box does;
                    # a fixed size would either idle or overrun.
                    rate = float(getattr(pool, "_rate", 12.0) or 12.0)
                    size = int(max(200, min(40_000, rate * budget)))
                    result = pool.validate_batch(
                        lane, provider, workers=64, size=size, deadline=deadline)
                    spent = max(0.1, time.time() - started)
                    scanned = int(result.get("prefiltered") or result.get("scanned") or 0)
                    if scanned:
                        pool._rate = round(scanned / spent, 1)
                    note("proxy scan: %s scanned=%s tunnelled=%s alive=%s "
                         "checked=%s rate=%s/s %ss%s"
                         % (lane, scanned, result.get("tunnelled"),
                            result.get("alive"), result.get("checked"),
                            pool._rate, int(spent),
                            " (budget)" if result.get("budget_hit") else ""))
                pool.dead_drop()
                purged = pool.purge_dead(
                    age=float(os.environ.get("NEXORA_DEAD_AGE", "86400")),
                    min_fails=int(os.environ.get("NEXORA_DEAD_FAILS", "3")))
                if purged:
                    note(f"proxy purge: {purged} dead rows removed")
                if provider:
                    # An alive proxy that stopped answering is worse than an
                    # unchecked one: export serves it and the client blames us.
                    recheck = pool.recheck(lane, provider, limit=120,
                                           age=float(interval) * 2,
                                           workers=32, deadline=deadline)
                    if recheck.get("rechecked"):
                        note("proxy recheck: %s checked=%s alive=%s"
                             % (lane, recheck.get("rechecked"),
                                recheck.get("alive")))
            except Exception as e:
                note(f"proxy scan failed: {type(e).__name__}: {e}", "WARN")

    threading.Thread(target=loop, name="proxy-validator", daemon=True).start()


# --------------------------------------------------------------------------
# dispatch
# --------------------------------------------------------------------------
def handle(handler, path: str, method: str, body: dict | None = None) -> bool:
    """Return True when the route was ours. Never raises past this line."""
    try:
        return _dispatch(handler, path, method, body or {})
    except Exception as exc:
        _send(handler, 502, {"error": f"{type(exc).__name__}: {exc}"[:200]})
        return True


def _chat_payload(model: str, messages: list, body: dict) -> dict:
    return {
        "model": model,
        "messages": messages,
        "max_tokens": int(body.get("max_tokens")
                          or body.get("max_completion_tokens") or 512),
        "temperature": float(body.get("temperature") if body.get("temperature")
                             is not None else 0.7),
    }


def _dispatch(handler, path: str, method: str, body: dict) -> bool:
    # ---- OpenAI-compatible surface (any client, base_url = panel + /v1) ---
    if path == "/v1/models" and method == "GET":
        if not _authed(handler):
            _send(handler, 401, {"error": {"message": "auth"}})
            return True
        if aihub is None:
            _send(handler, 503, {"error": "aihub unavailable"})
            return True
        q = up.parse_qs(up.urlparse(handler.path).query)
        _send(handler, 200, _openai_models(
            ready_only=(q.get("ready") or ["0"])[0] in ("1", "true")))
        return True

    if path == "/v1/chat/completions" and method == "POST":
        if aihub is None:
            _send(handler, 503, {"error": "aihub unavailable"})
            return True
        if not _authed(handler):
            _send(handler, 401, {"error": {"message": "auth"}})
            return True
        model = str(body.get("model") or "pollinations:openai-fast")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            prompt = str(body.get("prompt") or body.get("q") or "")
            messages = [{"role": "user", "content": prompt}]
        args = _chat_payload(model, messages, body)
        if body.get("stream"):
            _stream(handler, aihub.chat_stream(pool=_pool(), **args))
            return True
        hit = aihub.chat(pool=_pool(), **args)
        payload = hit["data"]
        payload.setdefault("nexora", {})
        payload["nexora"].update({"provider": hit["provider"], "model": hit["model"],
                                  "ms": hit["ms"], "proxy": hit["proxy"],
                                  "tokens": hit["tokens"]})
        _send(handler, 200, payload)
        return True

    if path == "/v1/completions" and method == "POST":
        # Legacy shape: {prompt: "..."} in, text out. Same routing underneath.
        if aihub is None:
            _send(handler, 503, {"error": "aihub unavailable"})
            return True
        if not _authed(handler):
            _send(handler, 401, {"error": {"message": "auth"}})
            return True
        prompt = body.get("prompt")
        if isinstance(prompt, list):
            prompt = prompt[0] if prompt else ""
        messages = [{"role": "user", "content": str(prompt or "")}]
        model = str(body.get("model") or "pollinations:openai-fast")
        hit = aihub.chat(model, messages, max_tokens=int(body.get("max_tokens") or 256),
                         temperature=float(body.get("temperature") or 0.7),
                         pool=_pool())
        text = ((hit["data"].get("choices") or [{}])[0].get("message") or {}).get("content", "")
        _send(handler, 200, {
            "id": f"cmpl-{int(time.time() * 1000)}", "object": "text_completion",
            "created": int(time.time()), "model": hit["model"],
            "choices": [{"text": text, "index": 0, "finish_reason": "stop"}],
            "usage": hit["data"].get("usage", {}),
        })
        return True

    # ---- panel AI surface -------------------------------------------------
    if path in ("/api/v1/ai/models",) and method == "GET":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        if aihub is None:
            _send(handler, 503, {"error": "aihub unavailable"})
            return True
        q = up.parse_qs(up.urlparse(handler.path).query)
        prov = (q.get("provider") or [""])[0] or None
        rows = aihub.catalogue(prov)
        _send(handler, 200, {"count": len(rows), "models": rows})
        return True

    if path == "/api/v1/ai/chat" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        if aihub is None:
            _send(handler, 503, {"error": "aihub unavailable"})
            return True
        model = str(body.get("model") or "pollinations:openai-fast")
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            messages = [{"role": "user", "content": str(body.get("prompt") or "")}]
        hit = aihub.chat(pool=_pool(), **_chat_payload(model, messages, body))
        _send(handler, 200, {"provider": hit["provider"], "model": hit["model"],
                             "ms": hit["ms"], "tokens": hit["tokens"],
                             "proxy": hit["proxy"],
                             "choices": hit["data"].get("choices", []),
                             "usage": hit["data"].get("usage", {})})
        return True

    if path == "/api/v1/ai/providers" and method == "GET":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        rows = aihub.providers() if aihub else []
        _send(handler, 200, {"count": len(rows), "providers": rows,
                             "ready": sum(1 for r in rows if r["ready"])})
        return True

    if path == "/api/v1/ai/proxy" and method in ("GET", "POST"):
        # The per-model switch. GET lists the modes, POST sets one model or a
        # whole provider. auto means "follow the lane": lease on ip-limited
        # lanes when the pool is warm, direct everywhere else.
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        if aihub is None:
            _send(handler, 503, {"error": "aihub unavailable"})
            return True
        if method == "GET":
            state = aihub._load(aihub.STATE_PATH, {"models": {}})
            _send(handler, 200, {
                "modes": sorted(aihub.PROXY_MODES),
                "default": "auto",
                "map": state.get("proxy_modes") or {},
                "pool": {"alive": (_pool().alive_count() if _pool() else 0),
                         "min": aihub.MIN_ALIVE,
                         "warm": aihub._can_lease(_pool()) if _pool() else False},
            })
            return True
        mode = str(body.get("mode") or "auto").lower()
        provider = str(body.get("provider") or "")
        model = str(body.get("model") or "")
        if not provider:
            _send(handler, 400, {"error": "provider required"})
            return True
        if model:
            ok = aihub.proxy_set(provider, model, mode)
            changed = 1 if ok else 0
        else:
            changed = aihub.proxy_bulk(provider, mode)
            ok = True
        _send(handler, 200 if ok else 400,
              {"ok": ok, "provider": provider, "model": model,
               "mode": mode, "changed": changed})
        return True

    if path == "/api/v1/ai/stats" and method == "GET":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        _send(handler, 200, aihub.stats() if aihub else {"error": "unavailable"})
        return True

    if path == "/api/v1/ai/route" and method in ("GET", "POST"):
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        task = str(body.get("task") or "chat")
        if method == "GET":
            q = up.parse_qs(up.urlparse(handler.path).query)
            task = (q.get("task") or ["chat"])[0]
        _send(handler, 200, aihub.route(task) if aihub else {"error": "unavailable"})
        return True

    if path == "/api/v1/ai/sync" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        only = body.get("providers") if isinstance(body.get("providers"), list) else None
        _send(handler, 200, aihub.sync(only) if aihub else {"error": "unavailable"})
        return True

    if path == "/api/v1/ai/discover" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        _send(handler, 200, aihub.discover() if aihub else {"error": "unavailable"})
        return True

    if path == "/api/v1/ai/scan" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        if aihub is None:
            _send(handler, 503, {"error": "aihub unavailable"})
            return True
        rows = aihub.scan_local()
        for row in rows:
            aihub.register_local(row["port"])
        _send(handler, 200, {"found": rows})
        return True

    # ---- proxy pool -------------------------------------------------------
    if path == "/api/v1/proxies" and method == "GET":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        _send(handler, 200, {"summary": pool.summary(),
                             "lanes": pool.stats(),
                             "sources": len(getattr(aihub, "PROXY_SOURCES", [])),
                             "interval": getattr(aihub, "POOL_INTERVAL", 300)})
        return True

    if path == "/api/v1/proxies/live" and method == "GET":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        q = up.parse_qs(up.urlparse(handler.path).query)
        n = min(5000, max(1, int((q.get("n") or ["50"])[0] or 50)))
        age = float((q.get("age") or ["900"])[0] or 900)
        masked = (q.get("full") or ["0"])[0] not in ("1", "true")
        lane = (q.get("lane") or [""])[0] or None
        _send(handler, 200, {"proxies": pool.live(n, masked=masked,
                                                  max_age=age, lane=lane)})
        return True

    if path == "/api/v1/proxies/export" and method == "GET":
        # Plain text, one per line, alive only: curl -x "$(head -1 ...)" works.
        if not _authed(handler):
            _send(handler, 401, b"auth\n", "text/plain; charset=utf-8")
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, b"pool unavailable\n", "text/plain; charset=utf-8")
            return True
        q = up.parse_qs(up.urlparse(handler.path).query)
        age = float((q.get("age") or ["900"])[0] or 900)
        n = min(5000, max(1, int((q.get("n") or ["500"])[0] or 500)))
        lane = (q.get("lane") or [""])[0] or None
        _send(handler, 200, pool.export(n, age, lane).encode(),
              "text/plain; charset=utf-8")
        return True

    if path == "/api/v1/proxies/source" and method == "GET":
        # The pull side of the pool: hand another tool the proxies that are
        # alive right now, as text or json. Same freshness gate as export.
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        q = up.parse_qs(up.urlparse(handler.path).query)
        n = max(1, min(20_000, int((q.get("n") or ["500"])[0])))
        age = float((q.get("max_age") or ["900"])[0])
        lane = (q.get("lane") or [""])[0] or None
        fmt = (q.get("format") or ["txt"])[0].lower()
        scheme = (q.get("scheme") or [""])[0].lower()
        rows = pool.live(n, masked=False, max_age=age, lane=lane)
        if scheme:
            rows = [r for r in rows if str(r.get("proxy", "")).lower().startswith(scheme + "://")]
        if fmt == "json":
            _send(handler, 200, {"count": len(rows), "lane": lane,
                                 "max_age": age, "proxies": rows})
        else:
            _send(handler, 200, "".join(str(r.get("proxy")) + "\n" for r in rows).encode(),
                  "text/plain; charset=utf-8")
        return True

    if path == "/api/v1/proxies/lanes" and method == "GET":
        # What a scanner needs to try more than one lane: the host to tunnel
        # to, the base to call, and the model that base actually serves.
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        rows = []
        pool = _pool()
        for meta in (aihub.providers() if aihub else []):
            if not meta.get("ready") or meta.get("limit") != "ip":
                continue
            lane = meta.get("id", "")
            provider = aihub.BY_ID.get(lane) if aihub else None
            if not provider:
                continue
            base = aihub._base(provider)
            hp = pool._host_port(base) if (pool and base) else None
            rows.append({"lane": lane, "base": base,
                         "target": f"{hp[0]}:{hp[1]}" if hp else "",
                         "model": provider.get("default", ""),
                         "rank": provider.get("rank", 50)})
        _send(handler, 200, {"lanes": sorted(rows, key=lambda r: r["rank"])})
        return True

    if path == "/api/v1/proxies/sources" and method == "GET":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        rows = aihub.source_rows() if aihub else []
        _send(handler, 200, {"count": len(rows),
                             "disabled": sum(1 for r in rows if r["disabled"]),
                             "sources": rows})
        return True

    if path == "/api/v1/proxies/sources" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        if not aihub:
            _send(handler, 503, {"error": "hub unavailable"})
            return True
        url = str(body.get("url") or "")
        ok = aihub.source_enable(url, bool(body.get("enabled", True)))
        _send(handler, 200 if ok else 404,
              {"ok": ok, "url": url, "sources": aihub.source_rows()})
        return True

    if path == "/api/v1/proxies/purge" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        gone = pool.purge_dead(age=float(body.get("age") or 86_400),
                               min_fails=int(body.get("min_fails") or 3))
        _send(handler, 200, {"purged": gone, "summary": pool.summary()})
        return True

    if path == "/api/v1/proxies/ingest" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        raw = body.get("lines")
        if isinstance(raw, str):
            lines = raw.splitlines()
        elif isinstance(raw, list):
            lines = [str(x) for x in raw]
        else:
            lines = []
        _send(handler, 200, pool.add_many(lines))
        return True

    if path == "/api/v1/proxies/slice" and method == "GET":
        # Hand a batch to a scanner running somewhere with more CPU than this
        # box. The scanner checks with the canary, so no lane or target is
        # needed; the result comes back through report.
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        q = up.parse_qs(up.urlparse(handler.path).query)
        lane = (q.get("lane") or ["canary"])[0]
        n = max(1, min(20_000, int((q.get("n") or ["4000"])[0])))
        rows = pool._slice(n, lane)
        _send(handler, 200, {"lane": lane,
                             "canary": [c[0] for c in pool.CANARIES],
                             "rows": [url for _pid, url in rows],
                             "summary": pool.summary()})
        return True

    if path == "/api/v1/proxies/report" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        lane = str(body.get("lane") or "canary")
        alive = [str(x) for x in (body.get("alive") or [])][:5000]
        dead = [str(x) for x in (body.get("dead") or [])][:20000]
        ms = body.get("ms") if isinstance(body.get("ms"), dict) else {}
        hit = pool.mark_alive(alive, lane)
        miss = pool.mark_dead_urls(dead, lane)
        if ms:
            conn = pool._conn()
            now = int(time.time())
            with pool._write_lock:
                for url, value in list(ms.items())[:5000]:
                    row = conn.execute("SELECT id FROM proxies WHERE url=?",
                                       (str(url),)).fetchone()
                    if not row:
                        continue
                    conn.execute(
                        "UPDATE health SET ms=? WHERE proxy_id=? AND lane=?",
                        (int(value), int(row[0]), lane))
                conn.commit()
        pool.dead_drop()
        _send(handler, 200, {"alive": hit, "dead": miss,
                             "summary": pool.summary()})
        return True

    if path == "/api/v1/proxies/check" and method == "POST":
        # Standalone checker: paste a list, get a verdict, nothing stored.
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        raw = body.get("lines")
        if isinstance(raw, str):
            lines = raw.splitlines()
        elif isinstance(raw, list):
            lines = [str(x) for x in raw]
        else:
            lines = []
        lines = [x.strip() for x in lines if x.strip()][:2000]
        if not lines:
            _send(handler, 400, {"error": "no lines"})
            return True
        # No lane is involved any more: the checker fetches a neutral canary
        # over TLS through each proxy. A lane is a label on the result, not a
        # dependency, so a provider outage cannot mark the whole pool dead.
        lane = str(body.get("lane") or "canary")
        budget = float(body.get("budget") or 90)
        out = pool.check(
            lines, None,
            workers=int(body.get("workers") or 48),
            timeout=float(body.get("timeout") or 10),
            prefilter=False,
            deadline=time.time() + budget)
        alive = [r["url"] for r in out.get("rows", []) if r.get("ok")]
        out["alive_urls"] = alive
        out["summary"] = pool.summary()
        _send(handler, 200, out)
        return True

    if path == "/api/v1/proxies/recheck" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        lane = str(body.get("lane") or "canary")
        out = pool.recheck(
            lane, None, limit=int(body.get("n") or 200),
            age=float(body.get("age") or 1800),
            workers=int(body.get("workers") or 48),
            deadline=time.time() + float(body.get("budget") or 120))
        out["summary"] = pool.summary()
        _send(handler, 200, out)
        return True

    if path == "/api/v1/proxies/fetch" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        limit = int(body.get("limit") or 4000)
        lines = aihub.fetch_sources(limit_per_source=limit) if aihub else []
        added = pool.add_many(lines)
        pool.trim()
        # Fetching is the job here. Checking belongs to the validator thread or
        # to the node scanner; doing both in one request is how this endpoint
        # used to time out at 300 s and look broken.
        checked = {}
        want = int(body.get("check") or 0)
        if want:
            checked = pool.validate_lane(
                "canary", None, workers=int(body.get("workers") or 64),
                limit=want, rotating=True, prefilter=False)
        pool.dead_drop()
        _send(handler, 200, {"fetched": len(lines), **added,
                             "checked": checked, "summary": pool.summary()})
        return True

    if path == "/api/v1/proxies/validate" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        lane = str(body.get("lane") or "pollinations")
        provider = _lane(lane)
        if not provider:
            _send(handler, 400, {"error": f"unknown lane {lane}"})
            return True
        workers = int(body.get("workers") or 48)
        if body.get("limit"):
            out = pool.validate_lane(lane, provider, workers=workers,
                                     limit=int(body["limit"]))
        else:
            out = pool.validate_batch(lane, provider, workers=workers,
                                      size=int(body.get("size") or 400))
        _send(handler, 200, {**out, "summary": pool.summary()})
        return True

    if path == "/api/v1/proxies/drop" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        _send(handler, 200, {"dropped": pool.dead_drop(), "summary": pool.summary()})
        return True

    if path == "/api/v1/proxies/config" and method == "POST":
        if not _authed(handler):
            _send(handler, 401, {"error": "auth"})
            return True
        pool = _pool()
        if pool is None:
            _send(handler, 503, {"error": "proxies unavailable"})
            return True
        if body.get("max_rows"):
            pool.max_rows = max(1000, min(20_000_000, int(body["max_rows"])))
        if body.get("target_rows"):
            pool.target = max(1000, min(pool.max_rows, int(body["target_rows"])))
        pool.trim()
        _send(handler, 200, {"summary": pool.summary(),
                             "max_rows": pool.max_rows, "target": pool.target})
        return True

    return False
