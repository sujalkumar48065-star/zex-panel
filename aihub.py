"""aihub.py — one OpenAI-compatible endpoint in front of every free model lane.

Design rules, in order of importance:

1. A provider is only "up" if it answers a real completion. A model list that
   returns 200 proves nothing: novita lists 46 models and then 403s on chat.
2. Limits live on exactly three things: the IP, the key, or the TLS
   fingerprint. Only IP-bound lanes are multiplied by proxies. Key-bound lanes
   need more keys; fingerprint bans need curl_cffi, not a new address.
3. Nothing here may take the panel down. Every network call is bounded, every
   failure is a value, and the module imports without a single key present.

State lives in one JSON file so a restart keeps model history and token counts.
"""
from __future__ import annotations

import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get("NEXORA_AI_STATE", os.path.join(HERE, "ai-state.json"))
PROXY_PATH = os.environ.get("NEXORA_PROXY_STATE", os.path.join(HERE, "proxies.db"))
TIMEOUT = float(os.environ.get("NEXORA_AI_TIMEOUT", "90"))
FAIL_COOLDOWN = float(os.environ.get("NEXORA_AI_COOLDOWN", "300"))
DATASET = ("https://raw.githubusercontent.com/pacocartones/free-llm-api-hub/"
           "main/data/providers.json")
DISCOVERED_PATH = os.environ.get("NEXORA_AI_DISCOVERED",
                                 os.path.join(HERE, "ai-discovered.json"))

# --------------------------------------------------------------------------
# Registry. `limit` decides what actually multiplies capacity:
#   ip      -> rotate addresses (proxy pool works)
#   key     -> add keys
#   account -> add accounts
#   fp      -> Cloudflare 1010, TLS impersonation only, proxies useless
#   none    -> local/unknown, no rotation
# `rank` keeps failover ordering sane: lower tries first.
# --------------------------------------------------------------------------
PROVIDERS: list[dict] = [
    # ---- keyed, verified working from this box -------------------------
    {"id": "numes", "limit": "key", "rank": 1,
     "chat": "https://api.numes.ai/api/v1/chat/completions",
     "models": "https://api.numes.ai/api/v1/models",
     "shape": "openai", "auth": ("bearer", "NUMES_API_KEY"),
     "default": "deepseek/deepseek-v4.1-flash:free",
     "home": "https://api.numes.ai"},

    # ---- keyless, verified working ------------------------------------
    {"id": "pollinations", "limit": "ip", "quota": 1, "window": 20.0, "rank": 2,
     "chat": "https://text.pollinations.ai/openai",
     "models": "https://text.pollinations.ai/models",
     "shape": "list", "auth": None, "default": "openai-fast",
     "home": "https://pollinations.ai"},

    # OVHcloud routes a whole public endpoint with no key at all. Verified:
    # 200 in ~1.0 s with real choices on Llama 3.3 70B and gpt-oss-20b.
    {"id": "ovh", "limit": "ip", "quota": 1, "window": 10.0, "rank": 3,
     "chat": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions",
     "models": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/models",
     "shape": "openai", "auth": None, "default": "Meta-Llama-3_3-70B-Instruct",
     "home": "https://endpoints.ai.cloud.ovh.net"},

    # LLM7 keeps `default` and `fast` open without a key; a key raises quota.
    # `gpt-4o-mini` is NOT a valid selector here — that was a false 400.
    {"id": "llm7", "limit": "ip", "quota": 1, "window": 20.0, "rank": 4,
     "chat": "https://api.llm7.io/v1/chat/completions",
     "models": "https://api.llm7.io/v1/models",
     "shape": "openai", "auth": ("bearer", "LLM7_API_KEY"), "default": "default",
     "home": "https://token.llm7.io"},

    # ---- keyed free tiers, catalogue public, chat needs a key ----------
    {"id": "groq", "limit": "key", "rank": 10,
     "chat": "https://api.groq.com/openai/v1/chat/completions",
     "models": "https://api.groq.com/openai/v1/models",
     "shape": "openai", "auth": ("bearer", "GROQ_API_KEY"),
     "home": "https://console.groq.com/keys"},
    {"id": "gemini", "limit": "key", "rank": 11,
     "chat": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
     "models": "https://generativelanguage.googleapis.com/v1beta/openai/models",
     "shape": "openai", "auth": ("bearer", "GEMINI_API_KEY"),
     "home": "https://aistudio.google.com/apikey"},
    {"id": "openrouter", "limit": "key", "rank": 12,
     "chat": "https://openrouter.ai/api/v1/chat/completions",
     "models": "https://openrouter.ai/api/v1/models",
     "shape": "openai", "auth": ("bearer", "OPENROUTER_API_KEY"),
     "home": "https://openrouter.ai/keys"},
    {"id": "ovhcloud", "limit": "key", "rank": 13,
     "chat": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/chat/completions",
     "models": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1/models",
     "shape": "openai", "auth": ("bearer", "OVHCLOUD_API_KEY"),
     "home": "https://endpoints.ai.cloud.ovh.net"},
    {"id": "nvidia", "limit": "key", "rank": 14,
     "chat": "https://integrate.api.nvidia.com/v1/chat/completions",
     "models": "https://integrate.api.nvidia.com/v1/models",
     "shape": "openai", "auth": ("bearer", "NVIDIA_API_KEY"),
     "home": "https://build.nvidia.com"},
    {"id": "zai", "limit": "key", "rank": 15,
     "chat": "https://api.z.ai/api/paas/v4/chat/completions",
     "models": "https://api.z.ai/api/paas/v4/models",
     "shape": "openai", "auth": ("bearer", "ZAI_API_KEY"),
     "home": "https://z.ai/manage-apikey/apikey-list"},
    {"id": "cohere", "limit": "key", "rank": 16,
     "chat": "https://api.cohere.ai/compatibility/v1/chat/completions",
     "models": "https://api.cohere.ai/compatibility/v1/models",
     "shape": "openai", "auth": ("bearer", "COHERE_API_KEY"),
     "home": "https://dashboard.cohere.com/api-keys"},
    {"id": "fireworks", "limit": "key", "rank": 17,
     "chat": "https://api.fireworks.ai/inference/v1/chat/completions",
     "models": "https://api.fireworks.ai/inference/v1/models",
     "shape": "openai", "auth": ("bearer", "FIREWORKS_API_KEY"),
     "home": "https://fireworks.ai/account/api-keys"},
    {"id": "sambanova", "limit": "key", "rank": 18,
     "chat": "https://api.sambanova.ai/v1/chat/completions",
     "models": "https://api.sambanova.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "SAMBANOVA_API_KEY"),
     "home": "https://cloud.sambanova.ai/apis"},
    {"id": "deepinfra", "limit": "key", "rank": 19,
     "chat": "https://api.deepinfra.com/v1/openai/chat/completions",
     "models": "https://api.deepinfra.com/v1/openai/models",
     "shape": "openai", "auth": ("bearer", "DEEPINFRA_API_KEY"),
     "home": "https://deepinfra.com/dash/api_keys"},
    {"id": "mistral", "limit": "key", "rank": 20,
     "chat": "https://api.mistral.ai/v1/chat/completions",
     "models": "https://api.mistral.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "MISTRAL_API_KEY"),
     "home": "https://console.mistral.ai/api-keys"},
    {"id": "huggingface", "limit": "key", "rank": 22,
     "chat": "https://router.huggingface.co/v1/chat/completions",
     "models": "https://router.huggingface.co/v1/models",
     "shape": "openai", "auth": ("bearer", "HF_TOKEN"),
     "home": "https://huggingface.co/settings/tokens"},
    {"id": "wandb", "limit": "key", "rank": 23,
     "chat": "https://api.inference.wandb.ai/v1/chat/completions",
     "models": "https://api.inference.wandb.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "WANDB_API_KEY"),
     "home": "https://wandb.ai/authorize"},
    {"id": "regolo", "limit": "key", "rank": 24,
     "chat": "https://api.regolo.ai/v1/chat/completions",
     "models": "https://api.regolo.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "REGOLO_API_KEY"),
     "home": "https://regolo.ai"},
    {"id": "meganova", "limit": "key", "rank": 25,
     "chat": "https://api.meganova.ai/v1/chat/completions",
     "models": "https://api.meganova.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "MEGANOVA_API_KEY"),
     "home": "https://meganova.ai"},
    {"id": "requesty", "limit": "key", "rank": 26,
     "chat": "https://router.requesty.ai/v1/chat/completions",
     "models": "https://router.requesty.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "REQUESTY_API_KEY"),
     "home": "https://app.requesty.ai/api-keys"},
    {"id": "typhoon", "limit": "key", "rank": 27,
     "chat": "https://api.opentyphoon.ai/v1/chat/completions",
     "models": "https://api.opentyphoon.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "TYPHOON_API_KEY"),
     "home": "https://playground.opentyphoon.ai"},
    {"id": "sealion", "limit": "key", "rank": 28,
     "chat": "https://api.sea-lion.ai/v1/chat/completions",
     "models": "https://api.sea-lion.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "SEALION_API_KEY"),
     "home": "https://sea-lion.ai"},
    {"id": "plamo", "limit": "key", "rank": 29,
     "chat": "https://api.platform.preferredai.jp/v1/chat/completions",
     "models": "https://api.platform.preferredai.jp/v1/models",
     "shape": "openai", "auth": ("bearer", "PLAMO_API_KEY"),
     "home": "https://platform.preferredai.jp"},
    {"id": "sarvam", "limit": "key", "rank": 30,
     "chat": "https://api.sarvam.ai/v2/chat/completions",
     "models": "https://api.sarvam.ai/v2/models",
     "shape": "openai", "auth": ("bearer", "SARVAM_API_KEY"),
     "home": "https://dashboard.sarvam.ai"},
    {"id": "baseten", "limit": "key", "rank": 31,
     "chat": "https://inference.baseten.co/v1/chat/completions",
     "models": "https://inference.baseten.co/v1/models",
     "shape": "openai", "auth": ("bearer", "BASETEN_API_KEY"),
     "home": "https://baseten.co"},
    {"id": "inception", "limit": "key", "rank": 32,
     "chat": "https://api.inceptionlabs.ai/v1/chat/completions",
     "models": "https://api.inceptionlabs.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "INCEPTION_API_KEY"),
     "home": "https://inceptionlabs.ai"},
    {"id": "bytez", "limit": "key", "rank": 33,
     "chat": "https://api.bytez.com/models/v2/openai/v1/chat/completions",
     "models": "https://api.bytez.com/models/v2/openai/v1/models",
     "shape": "openai", "auth": ("bearer", "BYTEZ_API_KEY"),
     "home": "https://bytez.com"},
    {"id": "lemonfox", "limit": "key", "rank": 34,
     "chat": "https://api.lemonfox.ai/v1/chat/completions",
     "models": "https://api.lemonfox.ai/v1/models",
     "shape": "openai", "auth": ("bearer", "LEMONFOX_API_KEY"),
     "home": "https://lemonfox.ai"},
    {"id": "liquid", "limit": "key", "rank": 35,
     "chat": "https://api.liquid.ai/openai/v1/chat/completions",
     "models": "https://api.liquid.ai/openai/v1/models",
     "shape": "openai", "auth": ("bearer", "LIQUID_API_KEY"),
     "home": "https://liquid.ai"},
    {"id": "cloudflare", "limit": "account", "rank": 36,
     "chat": "https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/v1/chat/completions",
     "models": "https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT}/ai/models/search",
     "shape": "cf", "auth": ("bearer", "CF_TOKEN"),
     "default": "@cf/meta/llama-3.1-8b-instruct",
     "home": "https://dash.cloudflare.com"},

    # ---- known Cloudflare-fingerprint bans: listed, never retried -----
    {"id": "novita", "limit": "fp", "rank": 90,
     "chat": "https://api.novita.ai/v3/openai/chat/completions",
     "models": "https://api.novita.ai/v3/openai/models",
     "shape": "openai", "auth": ("bearer", "NOVITA_API_KEY"),
     "home": "https://novita.ai"},
    {"id": "aihorde", "limit": "fp", "rank": 91,
     "chat": "https://aihorde.net/api/v2/generate/text/async",
     "models": "https://aihorde.net/api/v2/status/models?type=text",
     "shape": "openai", "auth": None, "default": "koboldcpp/LLaMA2-13B-Tiefighter",
     "home": "https://aihorde.net"},
    {"id": "publicai", "limit": "fp", "rank": 92,
     "chat": "https://api.publicai.co/v1/chat/completions",
     "models": "https://api.publicai.co/v1/models",
     "shape": "openai", "auth": None, "home": "https://publicai.co"},

    # ---- node bridge: terminal agents on Kaggle/Lightning -------------
    {"id": "bridge", "limit": "none", "rank": 40,
     "chat": os.environ.get("NEXORA_BRIDGE_URL", "http://127.0.0.1:8899")
             + "/v1/chat/completions",
     "models": os.environ.get("NEXORA_BRIDGE_URL", "http://127.0.0.1:8899")
               + "/v1/models",
     "shape": "openai", "auth": None, "home": "node"},

    # freellmpool: local OpenAI-compatible gateway pooling 22 providers.
    # Install on the node, point this at it, get 178 routes behind one port.
    {"id": "freellmpool", "limit": "none", "rank": 41,
     "chat": os.environ.get("NEXORA_POOL_URL", "http://127.0.0.1:8080")
             + "/v1/chat/completions",
     "models": os.environ.get("NEXORA_POOL_URL", "http://127.0.0.1:8080")
               + "/v1/models",
     "shape": "openai", "auth": None, "home": "https://github.com/0xzr/freellmpool"},

    # ---- account / sign-in lanes: listed so the panel tells the truth ----
    {"id": "kilo", "limit": "account", "rank": 42,
     "chat": "https://api.kilo.ai/api/gateway/chat/completions",
     "models": "https://api.kilo.ai/api/gateway/models",
     "shape": "openai", "auth": ("bearer", "KILO_API_KEY"),
     "home": "https://kilocode.ai"},
    {"id": "zen", "limit": "account", "rank": 43,
     "chat": "https://opencode.ai/zen/v1/chat/completions",
     "models": "https://opencode.ai/zen/v1/models",
     "shape": "openai", "auth": ("bearer", "ZEN_API_KEY"),
     "default": "big-pickle", "home": "https://opencode.ai/zen"},
    {"id": "puter", "limit": "account", "rank": 44,
     "chat": "https://api.puter.com/drivers/call",
     "models": "https://api.puter.com/drivers/call",
     "shape": "openai", "auth": ("bearer", "PUTER_TOKEN"),
     "home": "https://puter.com"},
    {"id": "duckduckgo", "limit": "fp", "rank": 93,
     "chat": "https://duckduckgo.com/duckchat/v1/chat",
     "models": "https://duckduckgo.com/duckchat/v1/status",
     "shape": "openai", "auth": None, "default": "gpt-4o-mini",
     "home": "https://duckduckgo.com/aichat"},
]

BY_ID = {p["id"]: p for p in PROVIDERS}
LOCK = threading.Lock()


# --------------------------------------------------------------------------
# state
# --------------------------------------------------------------------------
def _load(path: str, fallback):
    try:
        with open(path) as fh:
            return json.load(fh)
    except Exception:
        return fallback


def _save(path: str, data) -> None:
    tmp = path + ".tmp"
    try:
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        os.replace(tmp, path)
    except Exception:
        pass


def _key(name: str | None) -> str | None:
    if not name:
        return None
    value = os.environ.get(name, "").strip()
    return value or None


def _base(provider: dict) -> str | None:
    url = provider["chat"]
    if "{CF_ACCOUNT}" in url:
        account = os.environ.get("CF_ACCOUNT", "").strip()
        if not account:
            return None
        url = url.replace("{CF_ACCOUNT}", account)
    return url


def _headers(provider: dict) -> dict:
    headers = {"Content-Type": "application/json", "User-Agent": "nexora-ai/1"}
    auth = provider.get("auth")
    if auth:
        _, env_name = auth
        token = _key(env_name)
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


def ready(provider: dict) -> bool:
    """A provider is usable only if it needs no key, or its key is present."""
    if provider["limit"] in ("ip", "none"):
        return True
    auth = provider.get("auth")
    return bool(auth and _key(auth[1]))


# --------------------------------------------------------------------------
# proxy pool — per (lane, proxy) health, because a proxy that works for one
# lane is routinely banned by another.
# --------------------------------------------------------------------------
# The pool lives in pool.py: SQLite, per-thread connections, capped at
# NEXORA_PROXY_MAX rows (5,000,000 by default) with a disk budget. Imported
# here under the old name so callers keep working.
from pool import SqlPool as IpPool  # noqa: E402


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------
def _post(provider: dict, body: dict, opener=None,
          timeout: float = TIMEOUT) -> tuple[int, bytes]:
    url = _base(provider)
    if not url:
        return 0, b""
    opener = opener or urllib.request.build_opener()
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers=_headers(provider))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception:
        return 0, b""


def _get(provider: dict, timeout: float = 20.0) -> tuple[int, bytes]:
    url = provider["models"]
    if "{CF_ACCOUNT}" in url:
        account = os.environ.get("CF_ACCOUNT", "").strip()
        if not account:
            return 0, b""
        url = url.replace("{CF_ACCOUNT}", account)
    req = urllib.request.Request(url, headers=_headers(provider))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read(2_000_000)
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception:
        return 0, b""


def _normalise(provider: dict, raw: bytes) -> list[str]:
    try:
        data = json.loads(raw)
    except Exception:
        return []
    shape = provider.get("shape")
    if shape == "list":
        return [str(m.get("name") or m.get("id")) for m in data if isinstance(m, dict)]
    if shape == "cf":
        rows = (data.get("result") or [])
        return [str(m.get("name")) for m in rows if isinstance(m, dict)]
    rows = data.get("data") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return []
    return [str(m.get("id")) for m in rows if isinstance(m, dict) and m.get("id")]


# --------------------------------------------------------------------------
# sync: add new models, drop dead ones, keep a one-line history per change
# --------------------------------------------------------------------------
def sync(only: list[str] | None = None) -> dict:
    state = _load(STATE_PATH, {"models": {}, "history": [], "usage": {}})
    result = {}
    for provider in PROVIDERS:
        if only and provider["id"] not in only:
            continue
        # Model lists are public on most lanes even when chat is not. Sync
        # them anyway so the catalogue is complete before a key exists.
        status, raw = _get(provider)
        ids = _normalise(provider, raw) if status == 200 else []
        old = set(state["models"].get(provider["id"], []))
        new = set(ids)
        added, removed = sorted(new - old), sorted(old - new)
        if added or removed:
            state["history"].append({"at": int(time.time()), "provider": provider["id"],
                                     "added": added, "removed": removed})
            state["history"] = state["history"][-200:]
        if ids:
            state["models"][provider["id"]] = sorted(new)
        result[provider["id"]] = {"status": status, "models": len(ids),
                                  "added": len(added), "removed": len(removed)}
    _save(STATE_PATH, state)
    return result


def catalogue(provider: str | None = None) -> list[dict]:
    state = _load(STATE_PATH, {"models": {}})
    modes = state.get("proxy_modes") or {}
    rows = []
    for entry in PROVIDERS:
        if provider and entry["id"] != provider:
            continue
        ids = state["models"].get(entry["id"], [])
        for model_id in ids:
            mode = modes.get(f"{entry['id']}:{model_id}") or "auto"
            rows.append({"id": f"{entry['id']}:{model_id}", "provider": entry["id"],
                         "model": model_id, "limit": entry["limit"],
                         "ready": ready(entry),
                         "proxy": mode,
                         "proxy_default": "on" if entry["limit"] == "ip" else "off"})
    return rows


def providers() -> list[dict]:
    """Registry view for the panel: key present, models known, usable or not."""
    state = _load(STATE_PATH, {"models": {}, "usage": {}})
    day = time.strftime("%Y-%m-%d")
    usage = state.get("usage", {}).get(day, {})
    rows = []
    for entry in PROVIDERS:
        auth = entry.get("auth")
        key_name = auth[1] if auth else None
        rows.append({
            "id": entry["id"],
            "limit": entry["limit"],
            "rank": entry.get("rank", 50),
            "ready": ready(entry),
            "needs_key": bool(key_name),
            "key_env": key_name,
            "key_set": bool(key_name and _key(key_name)),
            "models": len(state["models"].get(entry["id"], [])),
            "default": entry.get("default", ""),
            "home": entry.get("home", ""),
            "usage": usage.get(entry["id"], {"requests": 0, "tokens": 0}),
        })
    rows.sort(key=lambda r: (r["rank"], r["id"]))
    return rows


# --------------------------------------------------------------------------
# routing
# --------------------------------------------------------------------------
def _split(model: str) -> tuple[str | None, str]:
    if ":" in model:
        head, tail = model.split(":", 1)
        if head in BY_ID:
            return head, tail
    return None, model


def _order(preferred: str | None) -> list[dict]:
    """Requested provider first, then ready providers by rank."""
    rows = [p for p in PROVIDERS if ready(p)]
    rows.sort(key=lambda p: (p["id"] != preferred, p.get("rank", 50)))
    return rows


def chat(model: str, messages: list[dict], max_tokens: int = 512,
         temperature: float = 0.7, pool: IpPool | None = None) -> dict:
    preferred, model_id = _split(model)
    chain = _order(preferred)
    if not chain:
        raise RuntimeError("no provider is ready: add a key or a proxy list")
    pool = pool or IpPool()
    errors = []

    state = _load(STATE_PATH, {"models": {}})
    for provider in chain:
        chosen = model_id if provider["id"] == preferred else (
            model_id if (preferred is None
                        and model_id in state["models"].get(provider["id"], []))
            else (provider.get("default") or model_id))
        body = {"model": chosen,
                "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature}
        leaseable = wants_proxy(provider, chosen) and _can_lease(pool)
        attempts = 2 if leaseable else 1
        # A reasoning model can sit on the socket for a minute; one transport
        # retry is cheaper than failing the whole chain on a cold connection.
        # The retry goes direct: if the leased proxy could not connect, the
        # next random proxy from the same pool is no better, and a dead pool
        # must never make a working lane look broken.
        for attempt in range(attempts):
            proxy = None
            if leaseable and attempt == 0:
                proxy, wait = pool.lease(provider["id"], provider.get("quota", 1),
                                         provider.get("window", 20.0))
                if proxy is None and wait < 0:
                    errors.append(f"{provider['id']}: every IP dead")
                    break
                if wait:
                    time.sleep(min(wait, 6.0))
            started = time.time()
            # A proxy that cannot carry the request in 8 s is not going to
            # carry it in 25; the direct attempt behind it is what answers.
            hop = 8.0 if proxy else TIMEOUT
            status, raw = _post(provider, body, pool.opener(proxy), timeout=hop)
            ms = int((time.time() - started) * 1000)
            tokens = 0
            if status == 200:
                try:
                    payload = json.loads(raw)
                    if not (isinstance(payload, dict) and payload.get("choices")):
                        errors.append(f"{provider['id']}: 200 without choices")
                        break
                    tokens = int((payload.get("usage") or {}).get("total_tokens") or 0)
                    _bump(provider["id"], tokens)
                    if provider["limit"] == "ip":
                        pool.report(provider["id"], proxy, status, tokens, ms)
                    return {"provider": provider["id"], "model": body["model"],
                            "proxy": proxy or "direct", "ms": ms,
                            "tokens": tokens, "data": payload}
                except Exception:
                    errors.append(f"{provider['id']}: bad json")
                    break
            if provider["limit"] == "ip" and proxy:
                pool.report(provider["id"], proxy, status, 0, ms)
            errors.append(f"{provider['id']}: {status or 'conn'}")
            if status in (401, 402, 403):
                break  # key/credit problem, a retry will not fix it
            if status == 0 and attempt < attempts - 1:
                continue  # transport blip: one more go, direct
            if status != 429:
                break
    raise RuntimeError("; ".join(errors[-4:]) or "no lane answered")



MIN_ALIVE = int(os.environ.get("NEXORA_PROXY_MIN", "25"))


# --------------------------------------------------------------------------
# per-model proxy switch
# --------------------------------------------------------------------------
# Proxy rotation is not free: a lease costs an 8 s hop when the proxy is slow,
# and some models are faster or more reliable direct. The switch belongs on the
# model row, not on the whole panel, because the right answer differs per
# model and per lane. Stored as a set of "provider:model" ids in ai-state.json
# so it survives restarts and a redeploy.
PROXY_MODES = {"on", "off"}


def proxy_off() -> set:
    state = _load(STATE_PATH, {"models": {}})
    return set(state.get("proxy_off") or [])


def proxy_state(provider: str, model: str) -> str:
    """on, off, or auto. auto is the registry default: lease when the lane is
    ip-limited and the pool is warm."""
    state = _load(STATE_PATH, {"models": {}})
    modes = state.get("proxy_modes") or {}
    key = f"{provider}:{model}"
    if key in modes:
        return modes[key]
    if provider in (state.get("proxy_off") or []):
        return "off"
    return "auto"


def proxy_set(provider: str, model: str, mode: str) -> bool:
    if mode not in PROXY_MODES | {"auto"}:
        return False
    key = f"{provider}:{model}"
    state = _load(STATE_PATH, {"models": {}})
    modes = dict(state.get("proxy_modes") or {})
    if mode == "auto":
        modes.pop(key, None)
    else:
        modes[key] = mode
    state["proxy_modes"] = modes
    _save(STATE_PATH, state)
    return True


def proxy_bulk(provider: str, mode: str) -> int:
    """One switch for a whole provider: every model on it at once."""
    if mode not in PROXY_MODES | {"auto"}:
        return 0
    state = _load(STATE_PATH, {"models": {}})
    models = list(state["models"].get(provider) or [])
    modes = dict(state.get("proxy_modes") or {})
    for m in models:
        key = f"{provider}:{m}"
        if mode == "auto":
            modes.pop(key, None)
        else:
            modes[key] = mode
    state["proxy_modes"] = modes
    _save(STATE_PATH, state)
    return len(models)


def wants_proxy(provider: dict, model: str) -> bool:
    """Does this model want a leased proxy, before the pool is consulted?"""
    mode = proxy_state(provider["id"], model)
    if mode == "off":
        return False
    if mode == "on":
        return True
    return provider["limit"] == "ip"


def _can_lease(pool) -> bool:
    """Rotation only pays when there is something to rotate through.

    Ten flaky proxies add an 8 s hop per provider and fail half the time. Below
    the floor the direct connection is simply better; above it the pool does
    the job it exists for.
    """
    try:
        return pool.alive_count() >= MIN_ALIVE
    except Exception:
        return False


def _tighten(resp, seconds: float) -> None:
    """Bound a stream read.

    urllib sets the socket timeout at open() and then never again, so a lane
    that sends three chunks and stalls holds the panel thread forever. Walking
    to the socket is ugly but it is the only way to put a deadline on a read
    that is already in progress.
    """
    for path in (("fp", "raw", "_sock"), ("fp", "fp", "raw", "_sock")):
        obj = resp
        try:
            for attr in path:
                obj = getattr(obj, attr)
            obj.settimeout(seconds)
            return
        except Exception:
            continue


def chat_stream(model: str, messages: list[dict], max_tokens: int = 512,
                temperature: float = 0.7, pool: IpPool | None = None):
    """Yield OpenAI SSE chunks. Failover happens before the first byte.

    A streaming response cannot be retried halfway: the client already has
    half an answer. So the chain opens a real connection per provider and
    only starts yielding once one answers 200. Everything before that is a
    normal failover.
    """
    preferred, model_id = _split(model)
    chain = _order(preferred)
    if not chain:
        raise RuntimeError("no provider is ready: add a key or a proxy list")
    pool = pool or IpPool()
    state = _load(STATE_PATH, {"models": {}})
    errors = []
    deadline = time.time() + float(os.environ.get("NEXORA_CHAIN_DEADLINE", "45"))

    for provider in chain:
        if time.time() > deadline and errors:
            errors.append("chain deadline")
            break
        chosen = model_id if provider["id"] == preferred else (
            model_id if (preferred is None
                        and model_id in state["models"].get(provider["id"], []))
            else (provider.get("default") or model_id))
        body = {"model": chosen, "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature, "stream": True}
        url = _base(provider)
        if not url:
            continue
        req = urllib.request.Request(
            url, data=json.dumps(body).encode(), method="POST",
            headers=_headers(provider))
        # proxy first, then direct. A dead pool must not make a live lane
        # look broken, and a stream can only fail over before the first byte.
        # The per-model switch can force direct even on an ip-limited lane.
        leaseable = wants_proxy(provider, chosen) and _can_lease(pool)
        attempts = [True, False] if leaseable else [False]
        resp = None
        proxy = None
        for use_proxy in attempts:
            proxy = None
            if use_proxy:
                proxy, wait = pool.lease(provider["id"], provider.get("quota", 1),
                                         provider.get("window", 20.0))
                if wait:
                    time.sleep(min(wait, 6.0))
            started = time.time()
            hop = 8.0 if proxy else TIMEOUT
            try:
                resp = pool.opener(proxy).open(req, timeout=hop)
                break
            except urllib.error.HTTPError as exc:
                errors.append(f"{provider['id']}: {exc.code}")
                if use_proxy:
                    pool.report(provider["id"], proxy, exc.code, 0,
                                int((time.time() - started) * 1000))
                if exc.code in (401, 402, 403):
                    break
                continue
            except Exception:
                errors.append(f"{provider['id']}: conn")
                if use_proxy:
                    # Timeout or refused tunnel: the pool's "alive" flag was a
                    # 4-token probe, this was a real request. Trust this one.
                    pool.report(provider["id"], proxy, 0, 0,
                                int((time.time() - started) * 1000))
                continue
        if resp is None:
            continue

        _tighten(resp, 30.0)
        try:
            first = b""
            for raw in resp:
                if raw.strip():
                    first = raw
                    break
            if not first:
                errors.append(f"{provider['id']}: empty stream")
                continue
            head = first.strip()
            if head.startswith(b"{"):
                # A lane ignored stream=true and sent one JSON object. Wrap it
                # so the client still receives a valid stream.
                blob = first + resp.read()
                try:
                    payload = json.loads(blob)
                except Exception:
                    errors.append(f"{provider['id']}: bad json")
                    continue
                tokens = int((payload.get("usage") or {}).get("total_tokens") or 0)
                _bump(provider["id"], tokens)
                if provider["limit"] == "ip":
                    pool.report(provider["id"], proxy, 200, tokens,
                                int((time.time() - started) * 1000))
                payload["model"] = chosen
                yield b"data: " + json.dumps(payload).encode() + b"\n\n"
                yield b"data: [DONE]\n\n"
                return
            if not head.startswith(b"data:"):
                yield b"data: " + head + b"\n\n"
            else:
                yield head + b"\n\n"
            ended = False
            try:
                for raw in resp:
                    line = raw.strip()
                    if not line:
                        continue
                    yield (line if line.startswith(b"data:") else b"data: " + line) + b"\n\n"
                    if b"[DONE]" in line:
                        ended = True
                        break
            except Exception:
                # A stalled lane ends the answer, not the request: the client
                # keeps every token it already received.
                pass
            if not ended:
                yield b"data: [DONE]\n\n"
            if provider["limit"] == "ip":
                pool.report(provider["id"], proxy, 200, 0,
                            int((time.time() - started) * 1000))
            return
        except GeneratorExit:
            raise
        except Exception:
            errors.append(f"{provider['id']}: stream broke")
            continue
        finally:
            try:
                resp.close()
            except Exception:
                pass

    raise RuntimeError("; ".join(errors[-4:]) or "no lane answered")


TASK_HINTS = {
    "code": ("coder", "code", "deepseek", "qwen", "kimi", "glm", "devstral",
             "codestral", "swe", "claude"),
    "reason": ("reason", "-r1", "r1-", "thinking", "qwq", "o3", "o4", "glm-5",
               "deepseek-v4", "nemotron"),
    "fast": ("flash", "mini", "fast", "lite", "turbo", "small", "instant"),
    "long": ("1m", "128k", "200k", "256k", "long", "kimi", "gemini"),
    "vision": ("vision", "vl", "multimodal", "omni", "image"),
    "chat": (),
}


def route(task: str = "chat", limit: int = 5) -> dict:
    """Pick the lanes that fit a job, from the catalogue that is actually live.

    Heuristic on purpose: a model id is the only signal every provider agrees
    on. Ready lanes only, so the answer is something the caller can hit now.
    """
    hints = TASK_HINTS.get(task, ())
    state = _load(STATE_PATH, {"models": {}})
    scored = []
    for provider in PROVIDERS:
        if not ready(provider):
            continue
        for model_id in state["models"].get(provider["id"], []):
            low = model_id.lower()
            score = sum(3 for h in hints if h in low)
            score += max(0, 60 - provider.get("rank", 50))
            if not hints:
                score += 10
            scored.append({"model": f"{provider['id']}:{model_id}",
                           "provider": provider["id"], "model_id": model_id,
                           "limit": provider["limit"], "score": score})
    scored.sort(key=lambda r: -r["score"])
    top = scored[:max(1, limit)]
    return {"task": task, "picked": top[0]["model"] if top else None,
            "routes": top, "considered": len(scored)}


def _bump(provider_id: str, tokens: int) -> None:
    with LOCK:
        state = _load(STATE_PATH, {"models": {}, "history": [], "usage": {}})
        day = time.strftime("%Y-%m-%d")
        row = state.setdefault("usage", {}).setdefault(day, {}).setdefault(
            provider_id, {"requests": 0, "tokens": 0})
        row["requests"] += 1
        row["tokens"] += tokens
        _save(STATE_PATH, state)


def stats() -> dict:
    state = _load(STATE_PATH, {"models": {}, "history": [], "usage": {}})
    day = time.strftime("%Y-%m-%d")
    return {
        "providers": [{"id": p["id"], "limit": p["limit"], "ready": ready(p),
                       "models": len(state["models"].get(p["id"], []))}
                      for p in PROVIDERS],
        "catalogue": sum(len(v) for v in state["models"].values()),
        "usage_today": state.get("usage", {}).get(day, {}),
        "history": state.get("history", [])[-10:],
    }


# --------------------------------------------------------------------------
# discovery: the dataset is the source, the registry is the override.
# New providers the dataset adds show up on next discover() without an edit.
# --------------------------------------------------------------------------
def discover() -> dict:
    try:
        req = urllib.request.Request(DATASET, headers={"User-Agent": "nexora-ai/1"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            blob = json.loads(resp.read(2_000_000))
    except Exception as exc:
        return {"error": f"dataset: {type(exc).__name__}", "added": []}
    added = []
    for row in blob.get("providers", []):
        if row.get("card_required") not in (False, None):
            continue
        if row.get("phone_required") not in (False, None):
            continue
        if not row.get("is_text_llm") or not row.get("models_free"):
            continue
        base = (row.get("openai_base_url") or "").rstrip("/")
        slug = row.get("slug") or ""
        if not base or not slug or slug in BY_ID:
            continue
        # Same endpoint under two names adds nothing but duplicate syncs.
        if any(p["chat"].startswith(base) for p in PROVIDERS):
            continue
        entry = {
            "id": slug[:24], "limit": "key", "rank": 60,
            "chat": base + "/chat/completions",
            "models": base + "/models",
            "shape": "openai",
            "auth": ("bearer", row.get("env_key") or f"{slug.upper().replace('-', '_')}_API_KEY"),
            "home": row.get("keys_url") or "",
        }
        PROVIDERS.append(entry)
        BY_ID[entry["id"]] = entry
        _DISCOVERED.add(entry["id"])
        added.append(entry["id"])
    _save(DISCOVERED_PATH, {"at": int(time.time()),
                            "entries": [p for p in PROVIDERS if p["id"] in _DISCOVERED]})
    return {"added": added, "total": len(PROVIDERS),
            "dataset_generated": blob.get("generated")}


# Discovered rows are replayed from disk at import, so a restart keeps the
# catalogue the dataset gave us without another network call.
_DISCOVERED: set[str] = set()


def _load_discovered() -> None:
    blob = _load(DISCOVERED_PATH, {})
    for entry in blob.get("entries", []):
        pid = entry.get("id")
        if not pid or pid in BY_ID:
            continue
        PROVIDERS.append(entry)
        BY_ID[pid] = entry
        _DISCOVERED.add(pid)


_load_discovered()



# --------------------------------------------------------------------------
# local pool scan: every one of those local proxies — freellmpool, OrcaRouter,
# bifrost, Agent2API, AnyModelBot, LocalCodeCli, a DDG wrapper, a browser
# re-exposer — lands on a loopback port and speaks /v1. Scan the ports instead
# of trusting a repo name, and a live one registers itself as a lane.
# --------------------------------------------------------------------------
LOCAL_PORTS = [int(p) for p in os.environ.get(
    "NEXORA_LOCAL_PORTS", "8080,8081,8000,8001,8899,11434,4000,3000,1234"
).split(",") if p.strip().isdigit()]

MAX_POOL = int(os.environ.get("NEXORA_PROXY_MAX", "5000000"))
POOL_INTERVAL = float(os.environ.get("NEXORA_PROXY_INTERVAL", "300"))

PROXY_SOURCES = [
    # Every URL below answered with a parseable host:port list on 2026-11-27.
    # Big lists first: proxy4parsing and murongpig alone carry ~40k entries,
    # and the cap keeps only what validates anyway.
    "https://raw.githubusercontent.com/proxy4parsing/proxy-list/main/http.txt",
    "https://raw.githubusercontent.com/MuRongPIG/Proxy-Master/main/http.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/all/data.txt",
    "https://raw.githubusercontent.com/proxifly/free-proxy-list/main/proxies/protocols/http/data.txt",
    "https://raw.githubusercontent.com/sunny9577/proxy-scraper/master/proxies.txt",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=https&proxy_format=ipport&format=text",
    "https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/all.txt",
    "https://raw.githubusercontent.com/proxy-free/free-proxy-list/main/http.txt",
    "https://raw.githubusercontent.com/vakhov/fresh-proxy-list/master/http.txt",
    "https://raw.githubusercontent.com/monosans/proxy-list/main/proxies/http.txt",
    "https://raw.githubusercontent.com/mmpx12/proxy-list/master/http.txt",
    "https://raw.githubusercontent.com/ALIILAPRO/Proxy/main/http.txt",
    "https://raw.githubusercontent.com/jetkai/proxy-list/main/online-proxies/txt/proxies-http.txt",
    "https://raw.githubusercontent.com/TheSpeedX/PROXY-List/master/http.txt",
    "https://raw.githubusercontent.com/clarketm/proxy-list/master/proxy-list-raw.txt",
    "https://raw.githubusercontent.com/maximilianfeix/free-proxy-list/main/http.txt",
    "https://raw.githubusercontent.com/roosterkid/openproxylist/main/HTTPS_RAW.txt",
    "https://api.proxyscrape.com/v4/free-proxy-list/get?request=display_proxies&protocol=http&proxy_format=ipport&format=text",
    "https://proxy-free.com/free-api/proxies/?format=txt",
    "https://hproxy.com/api/proxy-list?protocol=http&format=txt",
    "https://raw.githubusercontent.com/ShiftyTR/Proxy-List/master/http.txt",
    # Added 2026-11-27 after a live parse test; every row below returned a
    # host:port list on that date. The ErcinDedeoglu list alone is ~65k.
    "https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/http.txt",
    "https://raw.githubusercontent.com/ErcinDedeoglu/proxies/main/proxies/https.txt",
    "https://raw.githubusercontent.com/Anonym0usWork1221/Free-Proxies/main/proxy_files/http_proxies.txt",
    "https://raw.githubusercontent.com/openproxylist/openproxylist/master/http.txt",
    "https://openproxylist.xyz/http.txt",
    "https://openproxylist.xyz/https.txt",
    "https://proxyspace.pro/http.txt",
    "https://proxyspace.pro/https.txt",
    "https://raw.githubusercontent.com/B4RC0DE-TM/proxy-list/main/HTTP.txt",
    "https://raw.githubusercontent.com/zloi-user/hideip.me/main/https.txt",
    "https://raw.githubusercontent.com/zloi-user/hideip.me/main/http.txt",
    "https://raw.githubusercontent.com/proxylist-to/proxy-list/main/http.txt",
    "https://raw.githubusercontent.com/ProxyScraper/ProxyScraper/main/http.txt",
    "https://spys.me/proxy.txt",
    "https://api.proxyscrape.com/v2/?request=displayproxies&protocol=http&timeout=10000&country=all&ssl=all&anonymity=all",
]


# A source that has failed three fetches in a row is dead weight: every cycle
# pays its timeout and gets nothing. It is disabled, not deleted, so a list
# that comes back to life can be re-enabled from the panel.
SOURCE_HEALTH: dict[str, dict] = {}
SOURCE_FAIL_LIMIT = int(os.environ.get("NEXORA_SOURCE_FAILS", "3"))


def source_rows() -> list[dict]:
    rows = []
    for url in PROXY_SOURCES:
        rec = SOURCE_HEALTH.get(url) or {}
        rows.append({"url": url, "ok": int(rec.get("ok") or 0),
                     "fail": int(rec.get("fail") or 0),
                     "lines": int(rec.get("lines") or 0),
                     "at": rec.get("at"),
                     "disabled": bool(rec.get("disabled"))})
    return rows


def source_enable(url: str, enabled: bool = True) -> bool:
    if url not in PROXY_SOURCES:
        return False
    rec = SOURCE_HEALTH.setdefault(url, {})
    rec["disabled"] = not enabled
    if enabled:
        rec["fail"] = 0
    return True


def _one_source(url: str, limit_per_source: int, timeout: float) -> list[str]:
    rec = SOURCE_HEALTH.setdefault(url, {})
    if rec.get("disabled"):
        return []
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "nexora-proxy/1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(4_000_000).decode("utf-8", "replace")
        lines = [ln.strip() for ln in raw.splitlines() if ln.strip()][:limit_per_source]
        rec.update({"ok": int(rec.get("ok") or 0) + 1, "fail": 0,
                    "lines": len(lines), "at": int(time.time())})
        return lines
    except Exception:
        rec["fail"] = int(rec.get("fail") or 0) + 1
        rec["at"] = int(time.time())
        if rec["fail"] >= SOURCE_FAIL_LIMIT:
            rec["disabled"] = True
        return []


def fetch_sources(limit_per_source: int = 400, timeout: float = 12,
                  parallel: int = 12) -> list[str]:
    """Public proxy lists, fetched concurrently.

    Sequential fetching meant one slow list held up every list behind it: on a
    0.1-CPU instance, 36 sources at a 25 s timeout is 15 minutes of wall clock
    for a request the panel cannot answer until it finishes. Parallel fetches
    bound the whole thing at roughly one timeout.
    """
    from concurrent.futures import ThreadPoolExecutor
    urls = list(PROXY_SOURCES)
    out: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, min(parallel, len(urls)))) as ex:
        for part in ex.map(lambda u: _one_source(u, limit_per_source, timeout), urls):
            out.extend(part)
    return out


def scan_local(ports: list[int] | None = None, timeout: float = 2.5) -> list[dict]:
    found = []
    for port in (ports or LOCAL_PORTS):
        base = f"http://127.0.0.1:{port}/v1"
        try:
            req = urllib.request.Request(base + "/models",
                                         headers={"User-Agent": "nexora-ai/1"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(400_000)
            if resp.status != 200:
                continue
            ids = _normalise({"shape": "openai"}, raw)
            found.append({"port": port, "base": base, "models": len(ids),
                          "sample": ids[:6]})
        except Exception:
            continue
    return found


def register_local(port: int) -> dict | None:
    """Add a live loopback endpoint to the registry under a stable id."""
    pid = f"local{port}"
    if pid in BY_ID:
        return BY_ID[pid]
    entry = {"id": pid, "limit": "none", "rank": 45,
             "chat": f"http://127.0.0.1:{port}/v1/chat/completions",
             "models": f"http://127.0.0.1:{port}/v1/models",
             "shape": "openai", "auth": None, "home": f"localhost:{port}"}
    PROVIDERS.append(entry)
    BY_ID[pid] = entry
    _DISCOVERED.add(pid)
    _save(DISCOVERED_PATH, {"at": int(time.time()),
                            "entries": [p for p in PROVIDERS if p["id"] in _DISCOVERED]})
    return entry


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------
if __name__ == "__main__":
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else "stats"
    if cmd == "sync":
        print(json.dumps(sync(), indent=2))
    elif cmd == "stats":
        print(json.dumps(stats(), indent=2))
    elif cmd == "providers":
        print(json.dumps(providers(), indent=2))
    elif cmd == "discover":
        print(json.dumps(discover(), indent=2))
    elif cmd == "scan":
        rows = scan_local()
        for row in rows:
            register_local(row["port"])
        print(json.dumps(rows, indent=2))
    elif cmd == "chat":
        prompt = sys.argv[2] if len(sys.argv) > 2 else "say ok"
        model = sys.argv[3] if len(sys.argv) > 3 else "pollinations:openai-fast"
        hit = chat(model, [{"role": "user", "content": prompt}], max_tokens=64)
        print(json.dumps({k: v for k, v in hit.items() if k != "data"}, indent=2))
        print(hit["data"]["choices"][0]["message"]["content"])
    else:
        print("usage: aihub.py [sync|stats|providers|discover|chat <prompt> <model>]")
