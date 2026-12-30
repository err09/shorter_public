"""Lightweight standalone .env fallback router used only when `ai-router` is not installed.

Allows `shorter` to run publicly/standalone with API keys in `.env` and/or a local/LAN
AI Host (Ollama / LM Studio) without requiring the sibling `ai-router` repository.
When `ai-router` IS available, `llm_router.py` uses `ai_router.AIRouter` directly.
"""

from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import requests
from google import genai

ROUTER_VERSION = "standalone"
AI_HOST_PROBE_TIMEOUT = 1.5
DEFAULT_OLLAMA_NUM_CTX = 32768
DEFAULT_OLLAMA_PORT = 11434
DEFAULT_OPENAI_PORT = 1234
CONNECT_TIMEOUT = 10
READ_TIMEOUT = 120
AI_HOST_READ_TIMEOUT = 300

PAID_GUARD_MESSAGE = "Paid provider blocked: explicit per-request confirmation required"
FAST_FAIL_CODES = (401, 403, 404, 413, 429)
FAST_FAIL_KEYWORDS = (
    "401", "403", "404", "413", "429",
    "UNAUTHORIZED", "PERMISSION_DENIED", "NOT_FOUND",
    "PAYLOAD TOO LARGE", "RESOURCE_EXHAUSTED", "RATE_LIMIT",
    "RATE LIMIT", "QUOTA", "CONTEXT_LENGTH", "TOKEN LIMIT",
)
TRANSIENT_CODES = (502, 503, 504)
TRANSIENT_KEYWORDS = ("502", "503", "504", "UNAVAILABLE", "HIGH DEMAND", "BAD GATEWAY", "GATEWAY TIMEOUT", "OVERLOADED")

_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)

STANDALONE_PROVIDERS = {
    "gemini": {
        "name": "Google Gemini",
        "tier": "free_key",
        "protocol": "gemini",
        "env_key": "GEMINI_API_KEY",
        "default_model": "gemini-3.5-flash-lite",
        "fallback_models": [
            "gemini-4-neon",
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemini-3.6-flash",
            "gemini-3.5-flash-lite",
            "gemini-3.1-flash-lite",
        ],
    },
    "cerebras": {
        "name": "Cerebras (Free)",
        "tier": "free_key",
        "protocol": "openai",
        "base_url": "https://api.cerebras.ai/v1",
        "env_key": "CEREBRAS_API_KEY",
        "fallback_models": ["llama-3.3-70b", "qwen-3-32b", "llama3.1-8b"],
    },
    "groq": {
        "name": "Groq (Free LPU)",
        "tier": "free_key",
        "protocol": "openai",
        "base_url": "https://api.groq.com/openai/v1",
        "env_key": "GROQ_API_KEY",
        "fallback_models": [
            "openai/gpt-oss-120b",
            "meta-llama/llama-4-scout-17b-16e-instruct",
            "qwen/qwen3-32b",
            "openai/gpt-oss-20b",
        ],
    },
    "openrouter": {
        "name": "OpenRouter (Free)",
        "tier": "free_key",
        "protocol": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "env_key": "OPENROUTER_API_KEY",
        "fallback_models": [
            "openrouter/free",
            "meta-llama/llama-3.3-70b-instruct:free",
            "google/gemma-3-27b-it:free",
            "deepseek/deepseek-r1:free",
            "qwen/qwen3-32b:free",
        ],
    },
    "nvidia": {
        "name": "NVIDIA NIM",
        "tier": "free_key",
        "protocol": "openai",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "env_key": "NVIDIA_API_KEY",
        "fallback_models": [
            "meta/llama-3.3-70b-instruct",
            "deepseek-ai/deepseek-r1",
        ],
    },
    "cohere": {
        "name": "Cohere (Free Trial)",
        "tier": "free_key",
        "protocol": "openai",
        "base_url": "https://api.cohere.ai/compatibility/v1",
        "env_key": "COHERE_API_KEY",
        "fallback_models": [
            "command-a-03-2025",
            "command-r-plus-08-2024",
            "command-r-08-2024",
        ],
    },
    "cloudflare": {
        "name": "Cloudflare Workers AI",
        "tier": "free_key",
        "protocol": "openai",
        "base_url_template": "https://api.cloudflare.com/client/v4/accounts/{CLOUDFLARE_ACCOUNT_ID}/ai/v1",
        "env_key": "CLOUDFLARE_API_KEY",
        "account_env_key": "CLOUDFLARE_ACCOUNT_ID",
        "fallback_models": [
            "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
            "@cf/meta/llama-3.1-8b-instruct",
        ],
    },
    "ovh": {
        "name": "OVHcloud AI Endpoints (EU No-Key)",
        "tier": "no_key",
        "protocol": "openai",
        "base_url": "https://oai.endpoints.kepler.ai.cloud.ovh.net/v1",
        "env_key": "OVH_AI_ENDPOINTS_ACCESS_TOKEN",
        "fallback_models": [
            "Meta-Llama-3_3-70B-Instruct",
            "Mistral-Nemo-Instruct-2407",
        ],
    },
    "openrouter_paid": {
        "name": "OpenRouter (PAID - Guarded)",
        "tier": "paid_key",
        "protocol": "openai",
        "base_url": "https://openrouter.ai/api/v1",
        "env_key": "OPENROUTER_PAID_API_KEY",
        "fallback_models": [
            "google/gemini-2.5-pro",
            "anthropic/claude-sonnet-4",
        ],
    },
    "ai_host": {
        "name": "AI Host / LAN AI",
        "tier": "no_key",
        "protocol": "ai_host",
        "host_env_key": "AI_HOST",
        "saved_hosts_env_key": "AI_SAVED_HOSTS",
        "default_host": "127.0.0.1",
        "fallback_models": [],
    },
}

DEFAULT_STANDALONE_CHAINS = {
    "auto": {
        "name": "Auto (Balanced)",
        "description": "Tries configured free .env providers, then AI Host / LAN AI (Ollama / LM Studio).",
        "capability": "text",
        "requires_paid": False,
        "steps": [
            "gemini:*", "cerebras:*", "groq:*", "openrouter:*",
            "nvidia:*", "cohere:*", "cloudflare:*", "ovh:*", "ai_host:*",
        ],
    },
    "online_only": {
        "name": "Online Free Only",
        "description": "Online free .env providers only; never falls back to AI Host.",
        "capability": "text",
        "requires_paid": False,
        "steps": [
            "gemini:*", "cerebras:*", "groq:*", "openrouter:*",
            "nvidia:*", "cohere:*", "cloudflare:*", "ovh:*",
        ],
    },
    "paid_quality": {
        "name": "Paid Quality (Guarded)",
        "description": "Requires explicit per-session confirmation.",
        "capability": "text",
        "requires_paid": True,
        "steps": ["openrouter_paid:*", "gemini:*", "ai_host:*"],
    },
}


def estimate_tokens(text):
    if not text:
        return 0
    return max(1, len(str(text)) // 4)


def strip_thinking_tags(text):
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", str(text))
    # Also strip unclosed leading <think>... if model stopped inside think block
    if cleaned.lstrip().lower().startswith("<think>"):
        idx = cleaned.lower().find("</think>")
        if idx != -1:
            cleaned = cleaned[idx + 8:]
    return cleaned.strip()


class ThinkingTagStreamFilter:
    """Streaming filter that strips <think>...</think> blocks cleanly across chunk boundaries."""

    def __init__(self, strip=True):
        self.strip = bool(strip)
        self._in_think = False
        self._buf = ""

    def feed(self, chunk):
        if not chunk:
            return ""
        if not self.strip:
            return chunk
        self._buf += chunk
        out = []
        while self._buf:
            low = self._buf.lower()
            if not self._in_think:
                idx = low.find("<think>")
                if idx != -1:
                    out.append(self._buf[:idx])
                    self._buf = self._buf[idx + 7:]
                    self._in_think = True
                    continue
                # Hold back possible partial "<think>" prefix at end of chunk
                keep = 0
                for n in range(min(6, len(low)), 0, -1):
                    if "<think>".startswith(low[-n:]):
                        keep = n
                        break
                if keep:
                    out.append(self._buf[:-keep])
                    self._buf = self._buf[-keep:]
                else:
                    out.append(self._buf)
                    self._buf = ""
                break
            else:
                idx = low.find("</think>")
                if idx != -1:
                    self._buf = self._buf[idx + 8:]
                    self._in_think = False
                    continue
                # Keep only enough tail to catch split "</think>"
                if len(self._buf) > 8:
                    self._buf = self._buf[-8:]
                break
        return "".join(out)

    def flush(self):
        if not self.strip:
            rem, self._buf = self._buf, ""
            return rem
        if self._in_think:
            self._buf = ""
            return ""
        rem, self._buf = self._buf, ""
        return rem


def normalize_ai_host(raw_host):
    raw = (raw_host or "").strip()
    if not raw:
        return ""
    if any(ch.isspace() for ch in raw):
        raise ValueError(f"Invalid AI host '{raw}': must not contain spaces.")
    if "://" in raw:
        parsed = urlsplit(raw)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Invalid AI host URL '{raw}': expected http:// or https://.")
        scheme = parsed.scheme
        host = parsed.hostname
        port = parsed.port
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{scheme}://{host}:{port}" if port else f"{scheme}://{host}"
    parsed = urlsplit("http://" + raw)
    if not parsed.hostname:
        raise ValueError(f"Invalid AI host '{raw}'.")
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{parsed.port}" if parsed.port else host


def _query_ollama_models(base_url, timeout=AI_HOST_PROBE_TIMEOUT):
    if not base_url:
        return {"available": False, "url": "", "models": [], "error": "Not configured"}
    try:
        r = requests.get(f"{base_url.rstrip('/')}/api/tags", timeout=timeout)
        r.raise_for_status()
        models = [m["name"] for m in (r.json().get("models") or []) if isinstance(m, dict) and m.get("name")]
        return {"available": True, "url": base_url.rstrip("/"), "models": models}
    except Exception as e:
        return {"available": False, "url": base_url.rstrip("/"), "models": [], "error": str(e)}


def _query_openai_local_models(base_url, timeout=AI_HOST_PROBE_TIMEOUT):
    if not base_url:
        return {"available": False, "url": "", "models": [], "error": "Not configured"}
    try:
        r = requests.get(f"{base_url.rstrip('/')}/v1/models", timeout=timeout)
        r.raise_for_status()
        data = r.json()
        models = [m["id"] for m in (data.get("data") or []) if isinstance(m, dict) and m.get("id")]
        return {"available": True, "url": base_url.rstrip("/"), "models": models}
    except Exception as e:
        return {"available": False, "url": base_url.rstrip("/"), "models": [], "error": str(e)}


def probe_ai_host(raw_host, timeout=AI_HOST_PROBE_TIMEOUT):
    norm = normalize_ai_host(raw_host)
    if not norm:
        return {
            "host": "",
            "available": False,
            "url": "",
            "backend": None,
            "detected_backends": [],
            "backends": [],
            "models": [],
            "model_ids": [],
            "error": "Not configured",
        }
    parsed = urlsplit(norm if "://" in norm else f"http://{norm}")
    scheme = parsed.scheme or "http"
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port:
        ollama_url = f"{scheme}://{host}:{parsed.port}"
        openai_url = ollama_url
    else:
        ollama_url = f"{scheme}://{host}:{DEFAULT_OLLAMA_PORT}"
        openai_url = f"{scheme}://{host}:{DEFAULT_OPENAI_PORT}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_ol = pool.submit(_query_ollama_models, ollama_url, timeout)
        f_oa = pool.submit(_query_openai_local_models, openai_url, timeout)
        ol_res = f_ol.result()
        oa_res = f_oa.result()

    backends = []
    models = []
    seen = set()
    if ol_res.get("available") and ol_res.get("models"):
        backends.append({"backend": "ollama", "host": norm, "base_url": ollama_url, "models": list(ol_res["models"])})
        for m in ol_res["models"]:
            if m not in seen:
                seen.add(m)
                models.append({"id": m, "key": m, "host": norm, "backend": "ollama", "base_url": ollama_url})
    if oa_res.get("available") and oa_res.get("models"):
        backends.append({"backend": "openai", "host": norm, "base_url": openai_url, "models": list(oa_res["models"])})
        for m in oa_res["models"]:
            if m not in seen:
                seen.add(m)
                models.append({"id": m, "key": m, "host": norm, "backend": "openai", "base_url": openai_url})

    detected = [b["backend"] for b in backends]
    return {
        "host": norm,
        "available": bool(models),
        "url": backends[0]["base_url"] if backends else "",
        "backend": "+".join(detected) if detected else None,
        "detected_backends": detected,
        "backends": backends,
        "models": models,
        "model_ids": [m["id"] for m in models],
        "error": None if models else "Unreachable (probed :11434 & :1234)",
    }


def _is_fast_fail_error(err, status_code=None):
    if status_code in FAST_FAIL_CODES:
        return True
    upper = str(err or "").upper()
    return any(k in upper for k in FAST_FAIL_KEYWORDS)


def _is_transient_error(err, status_code=None):
    if status_code in TRANSIENT_CODES:
        return True
    upper = str(err or "").upper()
    return any(k in upper for k in TRANSIENT_KEYWORDS)


def _normalize_messages(prompt="", messages=None):
    if messages:
        out = []
        for m in messages:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "user").strip().lower()
            if role == "model":
                role = "assistant"
            if role not in ("system", "user", "assistant"):
                role = "user"
            content = str(m.get("content") or "")
            if content.strip():
                out.append({"role": role, "content": content})
        if out:
            return out
    return [{"role": "user", "content": str(prompt or "")}]


class StandaloneEnvRouter:
    """Minimal .env + local AI Host router matching the interface `shorter` expects from `AIRouter`."""

    def __init__(
        self,
        chains_override_path=None,
        env_getter=None,
        ai_host_probe_fn=None,
        ollama_num_ctx=DEFAULT_OLLAMA_NUM_CTX,
        **kwargs,
    ):
        self.providers = copy.deepcopy(STANDALONE_PROVIDERS)
        self.chains = copy.deepcopy(DEFAULT_STANDALONE_CHAINS)
        self.key_store = None
        self._env_getter = env_getter
        self._ai_host_probe_fn = ai_host_probe_fn or probe_ai_host
        self._ai_host_override = None
        self._saved_hosts_override = None
        self._ollama_num_ctx = int(ollama_num_ctx or DEFAULT_OLLAMA_NUM_CTX)
        self._cache_lock = threading.RLock()
        self._cache = {"providers": {}}
        self._provider_cache = {}

        if chains_override_path:
            p = Path(chains_override_path)
            if p.exists():
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("chains"), dict):
                        self.chains.update(raw["chains"])
                except Exception:
                    pass

    def _get_env(self, key, default=""):
        if not key:
            return default
        if callable(self._env_getter):
            val = self._env_getter(key, default)
        else:
            val = os.getenv(key, default)
        return str(val or "").strip()

    def get_ai_host(self):
        if self._ai_host_override is not None:
            return self._ai_host_override
        env_host = self._get_env("AI_HOST", "") or "127.0.0.1"
        try:
            return normalize_ai_host(env_host)
        except ValueError:
            return "127.0.0.1"

    def get_saved_ai_hosts(self):
        if self._saved_hosts_override is not None:
            return list(self._saved_hosts_override)
        raw = self._get_env("AI_SAVED_HOSTS", "")
        return [h.strip() for h in raw.split(",") if h.strip()]

    def set_saved_ai_hosts(self, hosts):
        cleaned = []
        for h in hosts or []:
            try:
                nh = normalize_ai_host(str(h))
            except ValueError:
                continue
            if nh and nh not in cleaned:
                cleaned.append(nh)
        self._saved_hosts_override = cleaned
        return list(cleaned)

    def remove_saved_ai_host(self, raw_host):
        target = normalize_ai_host(raw_host)
        updated = [h for h in self.get_saved_ai_hosts() if h != target]
        self._saved_hosts_override = updated
        return list(updated)

    def get_ollama_num_ctx(self):
        return int(self._ollama_num_ctx or DEFAULT_OLLAMA_NUM_CTX)

    def set_ollama_num_ctx(self, val):
        try:
            num = int(val)
        except (TypeError, ValueError) as e:
            raise ValueError(f"Invalid ollama_num_ctx: {val}") from e
        if num < 1024 or num > 1048576:
            raise ValueError("ollama_num_ctx must be between 1024 and 1048576")
        self._ollama_num_ctx = num
        return self._ollama_num_ctx

    def set_ai_host(self, raw_host, save=False):
        norm = normalize_ai_host(raw_host) if (raw_host or "").strip() else ""
        self._ai_host_override = norm if norm else None
        if save and norm:
            saved = self.get_saved_ai_hosts()
            if norm not in saved:
                saved.append(norm)
                self._saved_hosts_override = saved
        info = self._discover_ai_host_provider("ai_host")
        with self._cache_lock:
            self._cache.setdefault("providers", {})["ai_host"] = info
            self._provider_cache["ai_host"] = {"ts": time.time(), "info": info}
        return info

    def _get_cached_provider_info(self, pid):
        with self._cache_lock:
            entry = self._provider_cache.get(pid)
            if entry and (time.time() - entry.get("ts", 0)) < 60:
                return entry.get("info")
        return None

    def _resolve_provider_key(self, pid, allow_paid=False):
        pcfg = self.providers.get(pid) or {}
        tier = pcfg.get("tier", "free_key")
        if tier == "paid_key" and not allow_paid:
            return "", True
        env_key = pcfg.get("env_key") or ""
        return (self._get_env(env_key) if env_key else ""), False

    def _provider_base_url(self, pid):
        pcfg = self.providers.get(pid) or {}
        if pcfg.get("base_url"):
            return pcfg["base_url"].rstrip("/")
        tpl = pcfg.get("base_url_template") or ""
        acct_key = pcfg.get("account_env_key") or ""
        if tpl and acct_key:
            acct = self._get_env(acct_key)
            if not acct:
                return ""
            return tpl.replace(f"{{{acct_key}}}", acct).rstrip("/")
        return ""

    def _discover_ai_host_provider(self, pid="ai_host"):
        host = self.get_ai_host()
        probe = self._ai_host_probe_fn(host, timeout=AI_HOST_PROBE_TIMEOUT)
        model_meta = {}
        model_ids = []
        for item in probe.get("models") or []:
            if isinstance(item, dict):
                mid = item.get("id") or item.get("key")
                if mid:
                    model_ids.append(mid)
                    model_meta[mid] = {
                        "model_id": mid,
                        "backend": item.get("backend"),
                        "host": item.get("host") or host,
                        "base_url": item.get("base_url"),
                    }
            elif isinstance(item, str):
                model_ids.append(item)
        if not model_ids and isinstance(probe.get("model_ids"), list):
            model_ids = list(probe["model_ids"])
        info = {
            "name": self.providers["ai_host"]["name"],
            "tier": "no_key",
            "protocol": "ai_host",
            "available": bool(probe.get("available") and model_ids),
            "has_key": True,
            "host": probe.get("host") or host,
            "url": probe.get("url") or "",
            "backend": probe.get("backend"),
            "backends": probe.get("backends") or [],
            "saved_hosts": self.get_saved_ai_hosts(),
            "ollama_num_ctx": self.get_ollama_num_ctx(),
            "models": model_ids,
            "default": model_ids[0] if model_ids else "",
            "model_metadata": model_meta,
            "error": probe.get("error"),
        }
        with self._cache_lock:
            self._provider_cache["ai_host"] = {"ts": time.time(), "info": info}
        return info

    def _discover_gemini_provider(self, pid="gemini"):
        pcfg = self.providers["gemini"]
        key = self._get_env(pcfg["env_key"])
        models = list(pcfg["fallback_models"])
        return {
            "name": pcfg["name"],
            "tier": pcfg["tier"],
            "protocol": "gemini",
            "available": bool(key),
            "has_key": bool(key),
            "models": models,
            "default": pcfg.get("default_model") or models[0],
            "model_metadata": {},
            "error": None if key else f"{pcfg['env_key']} not set in .env",
        }

    def check_providers(self, force=False, capability=None, include_paid=True):
        provs = {}
        for pid, pcfg in self.providers.items():
            tier = pcfg.get("tier", "free_key")
            if not include_paid and tier == "paid_key":
                continue
            if pid == "ai_host":
                provs[pid] = self._discover_ai_host_provider(pid)
            elif pid == "gemini":
                provs[pid] = self._discover_gemini_provider(pid)
            else:
                env_key = pcfg.get("env_key") or ""
                key_val = self._get_env(env_key) if env_key else ""
                acct_key = pcfg.get("account_env_key") or ""
                acct_ok = bool(self._get_env(acct_key)) if acct_key else True
                has_key = bool(key_val) if tier != "no_key" else True
                avail = bool(has_key and acct_ok)
                models = list(pcfg.get("fallback_models") or [])
                provs[pid] = {
                    "name": pcfg["name"],
                    "tier": tier,
                    "protocol": pcfg.get("protocol", "openai"),
                    "available": avail,
                    "has_key": bool(key_val),
                    "models": models,
                    "default": models[0] if models else "",
                    "model_metadata": {},
                    "error": None if avail else (f"{env_key} not set in .env" if not has_key else f"{acct_key} not set in .env"),
                }

        chains_out = {
            cid: dict(ccfg)
            for cid, ccfg in self.chains.items()
            if include_paid or not ccfg.get("requires_paid", False)
        }
        return {
            "providers": provs,
            "chains": chains_out,
            "offline": False,
            "cache_status": "standalone",
            "refreshing": False,
            "catalog_version": "standalone-env",
            "router_version": ROUTER_VERSION,
        }

    def get_compatible_models(self, capability="text", prompt_chars=0, include_paid=False):
        data = self.check_providers(include_paid=include_paid)
        out = []
        for pid, pinfo in data["providers"].items():
            if not pinfo.get("available"):
                continue
            for mid in pinfo.get("models") or []:
                out.append({"provider": pid, "model": mid})
        return out

    def _build_candidates(self, target="auto", model=None, chain=None, allow_fallback=True, allow_paid=False, allow_same_provider_fallback=None):
        norm_target = (target or "auto").strip().lower()
        if norm_target == "online":
            norm_target = "gemini"
        elif norm_target in ("lan", "localhost", "ollama"):
            norm_target = "ai_host"
        if norm_target.startswith("chain:"):
            chain = norm_target.split(":", 1)[1].strip()
            norm_target = "auto"

        # Enforce paid guard up front for paid chains / paid direct providers
        if chain and chain in self.chains and self.chains[chain].get("requires_paid") and not allow_paid:
            raise PermissionError(PAID_GUARD_MESSAGE)
        if not chain and norm_target in self.providers:
            if self.providers[norm_target].get("tier") == "paid_key" and not allow_paid:
                raise PermissionError(PAID_GUARD_MESSAGE)

        candidates = []

        def _add_provider_models(pid, preferred_model=None, downward_only=True):
            pcfg = self.providers.get(pid)
            if not pcfg:
                return
            if pcfg.get("tier") == "paid_key" and not allow_paid:
                return
            if pid == "ai_host":
                ai_info = self._discover_ai_host_provider("ai_host")
                avail_models = ai_info.get("models") or []
                if preferred_model:
                    if preferred_model in avail_models:
                        candidates.append(("ai_host", preferred_model, ai_info))
                        if allow_fallback:
                            for m in avail_models:
                                if m != preferred_model:
                                    candidates.append(("ai_host", m, ai_info))
                    else:
                        candidates.append(("ai_host", preferred_model, ai_info))
                else:
                    for m in avail_models:
                        candidates.append(("ai_host", m, ai_info))
                return

            ladder = list(pcfg.get("fallback_models") or [])
            if preferred_model:
                if preferred_model in ladder:
                    idx = ladder.index(preferred_model)
                    chosen = ladder[idx:] if downward_only else [preferred_model]
                else:
                    chosen = [preferred_model] + (ladder if downward_only else [])
                if not downward_only:
                    chosen = [preferred_model]
            else:
                chosen = ladder
            for m in chosen:
                if not any(c[0] == pid and c[1] == m for c in candidates):
                    candidates.append((pid, m, None))

        if chain or norm_target in ("auto", ""):
            cid = chain or "auto"
            ccfg = self.chains.get(cid) or self.chains["auto"]
            for step in ccfg.get("steps") or []:
                if ":" in step:
                    spid, smod = step.split(":", 1)
                else:
                    spid, smod = step, "*"
                spid = spid.strip().lower()
                smod = smod.strip()
                if smod == "*" or not smod:
                    _add_provider_models(spid, preferred_model=None, downward_only=True)
                else:
                    _add_provider_models(spid, preferred_model=smod, downward_only=False)
            return candidates, cid

        same_prov_fb = allow_fallback if allow_same_provider_fallback is None else bool(allow_same_provider_fallback)
        _add_provider_models(norm_target, preferred_model=model, downward_only=same_prov_fb)
        if allow_fallback and norm_target != "ai_host":
            for step in (self.chains.get("auto") or {}).get("steps", []):
                spid = step.split(":", 1)[0].strip().lower()
                if spid != norm_target:
                    _add_provider_models(spid, preferred_model=None, downward_only=True)
        return candidates, None

    def _stream_gemini(self, api_key, model_name, messages, thinking=None, stream=True):
        client = genai.Client(api_key=api_key)
        sys_parts = [m["content"] for m in messages if m["role"] == "system"]
        non_sys = [m for m in messages if m["role"] != "system"]
        if len(non_sys) == 1 and non_sys[0]["role"] == "user":
            contents = non_sys[0]["content"]
        else:
            contents = [
                {
                    "role": "model" if m["role"] == "assistant" else "user",
                    "parts": [{"text": m["content"]}],
                }
                for m in non_sys
            ]

        config_kwargs = {}
        if sys_parts:
            config_kwargs["system_instruction"] = "\n\n".join(sys_parts)
        is_flash_lite = "flash-lite" in model_name.lower()
        if thinking is False and not is_flash_lite:
            config_kwargs["thinking_config"] = {"thinking_budget": 0}
        elif thinking is True:
            config_kwargs["thinking_config"] = {"thinking_budget": 4096}

        def _invoke(use_cfg):
            call_kw = {"model": model_name, "contents": contents}
            if use_cfg:
                call_kw["config"] = use_cfg
            if stream and hasattr(client.models, "generate_content_stream"):
                return client.models.generate_content_stream(**call_kw), True
            return client.models.generate_content(**call_kw), False

        try:
            resp, is_stream = _invoke(config_kwargs)
        except Exception as e:
            if "thinking_config" in config_kwargs and ("400" in str(e) or "INVALID_ARGUMENT" in str(e).upper()):
                retry_cfg = {k: v for k, v in config_kwargs.items() if k != "thinking_config"}
                resp, is_stream = _invoke(retry_cfg)
            else:
                raise

        filt = ThinkingTagStreamFilter(strip=(thinking is False))
        if is_stream:
            for chunk in resp:
                txt = getattr(chunk, "text", None) or ""
                if txt:
                    clean = filt.feed(txt)
                    if clean:
                        yield clean
            tail = filt.flush()
            if tail:
                yield tail
        else:
            txt = getattr(resp, "text", None) or ""
            if txt:
                yield strip_thinking_tags(txt) if thinking is False else txt

    def _stream_openai(self, base_url, api_key, model_name, messages, thinking=None, timeout=READ_TIMEOUT):
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        payload = {
            "model": model_name,
            "messages": messages,
            "stream": True,
        }
        r = requests.post(
            f"{base_url.rstrip('/')}/chat/completions",
            headers=headers,
            json=payload,
            stream=True,
            timeout=(CONNECT_TIMEOUT, timeout),
        )
        try:
            if r.status_code >= 400:
                err_txt = (r.text or "")[:300]
                err = RuntimeError(f"HTTP {r.status_code}: {err_txt}")
                err.status_code = r.status_code
                raise err
            filt = ThinkingTagStreamFilter(strip=(thinking is False))
            for raw_line in r.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                line = raw_line.strip()
                if not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    obj = json.loads(data_str)
                except ValueError:
                    continue
                choices = obj.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content") or ""
                if content:
                    clean = filt.feed(content)
                    if clean:
                        yield clean
            tail = filt.flush()
            if tail:
                yield tail
        finally:
            r.close()

    def _stream_ollama(self, base_url, model_name, messages, thinking=None, num_ctx=None):
        payload = {
            "model": model_name,
            "messages": messages,
            "stream": True,
            "think": True if thinking is True else False,
            "options": {"num_ctx": int(num_ctx or self.get_ollama_num_ctx())},
        }
        url = f"{base_url.rstrip('/')}/api/chat"
        r = requests.post(url, json=payload, stream=True, timeout=(CONNECT_TIMEOUT, AI_HOST_READ_TIMEOUT))
        if r.status_code in (400, 422) and "think" in (r.text or "").lower():
            r.close()
            payload.pop("think", None)
            r = requests.post(url, json=payload, stream=True, timeout=(CONNECT_TIMEOUT, AI_HOST_READ_TIMEOUT))
        try:
            if r.status_code >= 400:
                err = RuntimeError(f"HTTP {r.status_code}: {(r.text or '')[:240]}")
                err.status_code = r.status_code
                raise err
            filt = ThinkingTagStreamFilter(strip=(thinking is not True))
            for raw_line in r.iter_lines(decode_unicode=True):
                if not raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except ValueError:
                    continue
                if obj.get("error"):
                    raise RuntimeError(obj["error"])
                token = (obj.get("message") or {}).get("content") or ""
                if token:
                    clean = filt.feed(token)
                    if clean:
                        yield clean
                if obj.get("done"):
                    break
            tail = filt.flush()
            if tail:
                yield tail
        finally:
            r.close()

    def generate_stream(
        self,
        prompt="",
        target="auto",
        model=None,
        chain=None,
        allow_fallback=True,
        allow_paid=False,
        capability=None,
        media=None,
        messages=None,
        thinking=None,
        tools=None,
        ai_host=None,
        ollama_num_ctx=None,
        allow_same_provider_fallback=None,
        _prefer_gemini_stream=True,
    ):
        allow_paid_req = bool(allow_paid)
        if ai_host:
            self.set_ai_host(ai_host)
        if ollama_num_ctx:
            self.set_ollama_num_ctx(ollama_num_ctx)

        candidates, chain_used = self._build_candidates(
            target=target,
            model=model,
            chain=chain,
            allow_fallback=allow_fallback,
            allow_paid=allow_paid_req,
            allow_same_provider_fallback=allow_same_provider_fallback,
        )
        msg_list = _normalize_messages(prompt=prompt, messages=messages)
        attempts = []
        fallback_notes = []
        skipped = []

        for idx, (pid, mod, ai_info) in enumerate(candidates):
            pcfg = self.providers.get(pid) or {}
            protocol = pcfg.get("protocol", "openai")
            tier = pcfg.get("tier", "free_key")
            backend = None
            host_used = None

            api_key, blocked_paid = self._resolve_provider_key(pid, allow_paid=allow_paid_req)
            if blocked_paid:
                skipped.append({"provider": pid, "model": mod, "reason": "paid_guard"})
                continue
            if tier != "no_key" and not api_key:
                skipped.append({"provider": pid, "model": mod, "reason": "no_env_key"})
                continue

            base_url = ""
            if protocol == "openai":
                base_url = self._provider_base_url(pid)
                if not base_url:
                    skipped.append({"provider": pid, "model": mod, "reason": "missing_base_url"})
                    continue
            elif protocol == "ai_host":
                ai_info = ai_info or self._discover_ai_host_provider("ai_host")
                if not ai_info.get("available"):
                    skipped.append({"provider": pid, "model": mod, "reason": "ai_host_unreachable"})
                    continue
                mmeta = (ai_info.get("model_metadata") or {}).get(mod) or {}
                backend = mmeta.get("backend") or (ai_info.get("backends") or [{}])[0].get("backend") or "ollama"
                base_url = mmeta.get("base_url") or ai_info.get("url") or ""
                host_used = mmeta.get("host") or ai_info.get("host") or self.get_ai_host()

            stage = "fallback" if attempts else "windup"
            yield {
                "type": "status",
                "stage": stage,
                "provider": pid,
                "backend": backend,
                "model": mod,
                "message": f"{'Falling back to' if attempts else 'Trying'} {pid}/{mod} (standalone .env mode)...",
            }

            for attempt_num in range(2):
                emitted_any = False
                collected = []
                try:
                    if protocol == "gemini":
                        gen = self._stream_gemini(
                            api_key,
                            mod,
                            msg_list,
                            thinking=thinking,
                            stream=bool(_prefer_gemini_stream),
                        )
                    elif protocol == "ai_host" and backend == "ollama":
                        gen = self._stream_ollama(base_url, mod, msg_list, thinking=thinking, num_ctx=ollama_num_ctx)
                    else:
                        timeout = AI_HOST_READ_TIMEOUT if protocol == "ai_host" else READ_TIMEOUT
                        gen = self._stream_openai(
                            f"{base_url.rstrip('/')}/v1" if (protocol == "ai_host" and not base_url.rstrip("/").endswith("/v1")) else base_url,
                            api_key,
                            mod,
                            msg_list,
                            thinking=thinking,
                            timeout=timeout,
                        )

                    for piece in gen:
                        if piece:
                            emitted_any = True
                            collected.append(piece)
                            yield {"type": "delta", "text": piece}

                    full_text = "".join(collected).strip()
                    if full_text:
                        attempts.append({"provider": pid, "backend": backend, "model": mod, "ok": True, "status_code": 200, "error": None})
                        done_ev = {
                            "type": "done",
                            "text": full_text,
                            "provider": pid,
                            "model": mod,
                            "chain": chain_used,
                            "tools_used": [],
                            "used_fallback": bool(fallback_notes),
                            "attempts": attempts,
                            "skipped": skipped,
                            "fallback_notes": fallback_notes,
                            "router_version": ROUTER_VERSION,
                        }
                        if backend:
                            done_ev["backend"] = backend
                        if host_used:
                            done_ev["host"] = host_used
                        yield done_ev
                        return
                    raise RuntimeError("Empty response from model")
                except Exception as e:
                    status_code = getattr(e, "code", None) or getattr(e, "status_code", None)
                    if not emitted_any and attempt_num == 0 and not _is_fast_fail_error(e, status_code) and _is_transient_error(e, status_code):
                        time.sleep(2)
                        continue
                    attempts.append({"provider": pid, "backend": backend, "model": mod, "ok": False, "status_code": status_code, "error": str(e)[:200]})
                    fallback_notes.append(f"{pid}/{mod} failed" + (f" ({status_code})" if status_code else ""))
                    if emitted_any:
                        raise
                    break

        if not attempts and skipped:
            reasons = "; ".join(f"{s['provider']}/{s['model']} ({s['reason']})" for s in skipped[:6])
            raise RuntimeError(f"No configured standalone providers available. Set an API key in .env or start Ollama/LM Studio. ({reasons})")
        raise RuntimeError("All standalone AI providers failed: " + "; ".join(fallback_notes or ["no candidates"]))

    def generate(self, *args, **kwargs):
        done_ev = None
        parts = []
        kwargs.setdefault("_prefer_gemini_stream", False)
        for ev in self.generate_stream(*args, **kwargs):
            if ev.get("type") == "delta":
                parts.append(ev.get("text") or "")
            elif ev.get("type") == "done":
                done_ev = dict(ev)
        if done_ev is None:
            raise RuntimeError("Standalone generation produced no completion event.")
        done_ev.pop("type", None)
        if not done_ev.get("text") and parts:
            done_ev["text"] = "".join(parts).strip()
        return done_ev
