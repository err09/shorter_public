import contextvars
import inspect
import json
import os
import sys
import time
from pathlib import Path

import requests
from google import genai

# Safe fallback path so shorter works on Linux & Windows even before `pip install -e ../ai-router`
_AI_ROUTER_FALLBACK = Path(__file__).resolve().parent.parent / "ai-router"
if _AI_ROUTER_FALLBACK.is_dir() and str(_AI_ROUTER_FALLBACK) not in sys.path:
    sys.path.insert(0, str(_AI_ROUTER_FALLBACK))

try:
    from ai_router import (  # noqa: E402
        AIRouter,
        AI_HOST_PROBE_TIMEOUT,
        DEFAULT_OLLAMA_NUM_CTX,
        __version__ as ROUTER_VERSION,
        estimate_tokens,
        normalize_ai_host,
        probe_ai_host as _core_probe_ai_host,
    )
    from ai_router.router import _query_ollama_models as _core_query_ollama_models  # noqa: E402
    USING_AI_ROUTER = True
except ImportError:
    from standalone_router import (  # noqa: E402
        AI_HOST_PROBE_TIMEOUT,
        DEFAULT_OLLAMA_NUM_CTX,
        ROUTER_VERSION,
        StandaloneEnvRouter as AIRouter,
        _query_ollama_models as _core_query_ollama_models,
        estimate_tokens,
        normalize_ai_host,
        probe_ai_host as _core_probe_ai_host,
    )
    USING_AI_ROUTER = False

from config import (  # noqa: E402
    AI_HOST,
    AI_SAVED_HOSTS,
    APP_KEYS_FILE,
    CHAINS_FILE,
    DEFAULT_GEMINI_MODEL,
    GEMINI_API_KEY,
    GEMINI_FALLBACK_CHAIN,
    OLLAMA_NUM_CTX,
    PROVIDER_CACHE_FILE,
    PROVIDER_CACHE_MAX_AGE_DAYS,
    RUNTIME_SETTINGS_FILE,
    log_server_event,
)

if not USING_AI_ROUTER:
    log_server_event("[LLM] ai-router not found; running in standalone .env fallback mode.")

_SUPPRESS_ROUTER_STREAM_LOG = contextvars.ContextVar("shorter_suppress_router_stream_log", default=False)


def _format_attempt_target(provider, model, backend=None):
    prov = (provider or "").strip()
    mod = (model or "").strip()
    if prov == "ai_host" and backend == "ollama":
        prov = "ollama"
    if prov and mod:
        return f"{prov}/{mod}"
    return prov or mod or "model"


def _log_router_attempts_and_skipped(res_or_event, emit_fn=None):
    if not isinstance(res_or_event, dict):
        return
    emitted = []
    skipped = res_or_event.get("skipped") or []
    if skipped:
        summary = "; ".join(f"{s.get('provider')}/{s.get('model')} ({s.get('reason')})" for s in skipped)
        msg = f"[AI-Router] Pre-flight skipped {len(skipped)} candidate(s): {summary}"
        log_server_event(msg)
        emitted.append(msg)
    attempts = res_or_event.get("attempts") or []
    failed = [a for a in attempts if isinstance(a, dict) and not a.get("ok")]
    if failed:
        parts = []
        for a in failed:
            target = _format_attempt_target(a.get("provider"), a.get("model"), backend=a.get("backend"))
            code = a.get("status_code")
            err = (a.get("error") or "failed").strip()
            if code:
                parts.append(f"{target} ({code}: {err[:120]})")
            else:
                parts.append(f"{target} ({err[:120]})")
        winner = _format_attempt_target(
            res_or_event.get("provider"),
            res_or_event.get("model"),
            backend=res_or_event.get("backend"),
        )
        msg = f"[AI-Router] Fallback trail ({len(failed)} failed -> {winner}): " + "; ".join(parts)
        log_server_event(msg)
        emitted.append(msg)
    if callable(emit_fn):
        for m in emitted:
            try:
                emit_fn(m)
            except Exception:
                pass


class StreamProgressLogger:
    """Real-time console + file + optional SSE progress logger for AIRouter.generate_stream() events."""

    def __init__(self, emit_fn=None):
        self.current_target = ""
        self.in_thinking = False
        self.announced_thinking = False
        self.announced_thinking_done = False
        self.thinking_via_status_only = False
        self._tag_tail = ""
        self._emit_fn = emit_fn
        self._pending_messages = []

    def _emit(self, msg):
        text = str(msg)
        log_server_event(text)
        self._pending_messages.append(text)
        if callable(self._emit_fn):
            try:
                self._emit_fn(text)
            except Exception:
                pass

    def drain_messages(self):
        msgs = list(self._pending_messages)
        self._pending_messages.clear()
        return msgs

    def _reset_candidate(self, target):
        self.current_target = target
        self.in_thinking = False
        self.announced_thinking = False
        self.announced_thinking_done = False
        self.thinking_via_status_only = False
        self._tag_tail = ""

    def _announce_thinking_start(self, target=None):
        if target:
            self.current_target = target
        self.in_thinking = True
        if not self.announced_thinking:
            label = self.current_target or "model"
            self._emit(f"[AI-Router] {label} is thinking (<think> block in progress)...")
            self.announced_thinking = True

    def _announce_thinking_done(self):
        self.in_thinking = False
        self.thinking_via_status_only = False
        if not self.announced_thinking_done:
            self._emit("[AI-Router] Thinking complete, streaming response...")
            self.announced_thinking_done = True

    def handle_event(self, event):
        if not isinstance(event, dict):
            return
        ev_type = event.get("type")
        if ev_type == "status":
            stage = str(event.get("stage") or "").strip().lower()
            provider = str(event.get("provider") or "").strip()
            model = str(event.get("model") or "").strip()
            message = str(event.get("message") or "").strip()
            target = _format_attempt_target(provider, model, backend=event.get("backend"))
            if stage in ("thinking", "reasoning") or "<think>" in message.lower():
                self.thinking_via_status_only = True
                self._announce_thinking_start(target if (provider or model) else None)
                return

            if stage == "fallback":
                if message:
                    if self.current_target and ("failed" not in message.lower()) and ("->" not in message):
                        self._emit(f"[AI-Router] {self.current_target} failed -> {message}")
                    else:
                        self._emit(f"[AI-Router] {message}")
                else:
                    self._emit(f"[AI-Router] Falling back to {target}...")
            else:
                self._emit(f"[AI-Router] {message or f'Trying {target}...'}")
            self._reset_candidate(target)
        elif ev_type in ("reasoning", "thinking"):
            provider = str(event.get("provider") or "").strip()
            model = str(event.get("model") or "").strip()
            target = _format_attempt_target(provider, model, backend=event.get("backend")) if (provider or model) else None
            self.thinking_via_status_only = True
            self._announce_thinking_start(target)
        elif ev_type == "delta":
            text = str(event.get("text") or "")
            if not text:
                return
            combined = self._tag_tail + text
            lower = combined.lower()
            if not self.in_thinking and not self.announced_thinking_done:
                open_idx = lower.find("<think>")
                if open_idx != -1:
                    self._announce_thinking_start()
                    after = lower[open_idx + 7:]
                    close_idx = after.find("</think>")
                    if close_idx != -1:
                        self._announce_thinking_done()
                        self._tag_tail = combined[open_idx + 7 + close_idx + 8:][-16:]
                        return
            elif self.in_thinking:
                close_idx = lower.find("</think>")
                if close_idx != -1:
                    self._announce_thinking_done()
                    self._tag_tail = combined[close_idx + 8:][-16:]
                    return
                if self.thinking_via_status_only and text.strip() and not lower.lstrip().startswith("<think"):
                    self._announce_thinking_done()
            self._tag_tail = combined[-16:]
        elif ev_type == "done":
            def _collect(m):
                self._pending_messages.append(m)
                if callable(self._emit_fn):
                    self._emit_fn(m)
            _log_router_attempts_and_skipped(event, emit_fn=_collect)


def _query_ollama_models(base_url, timeout=AI_HOST_PROBE_TIMEOUT):
    return _core_query_ollama_models(base_url, timeout=timeout)


def probe_ai_host(raw_host, timeout=AI_HOST_PROBE_TIMEOUT):
    return _core_probe_ai_host(raw_host, timeout=timeout)


def _env_getter(key, default=""):
    # Respect monkeypatches on module-level attributes (e.g. test_fixes.py patching GEMINI_API_KEY)
    if key == "GEMINI_API_KEY":
        return GEMINI_API_KEY
    if key == "AI_HOST":
        return AI_HOST or os.getenv("AI_HOST", default)
    if key == "AI_SAVED_HOSTS":
        if AI_SAVED_HOSTS:
            return ",".join(AI_SAVED_HOSTS)
        return os.getenv("AI_SAVED_HOSTS", default)
    if key == "OLLAMA_NUM_CTX":
        return str(OLLAMA_NUM_CTX) if OLLAMA_NUM_CTX else os.getenv("OLLAMA_NUM_CTX", default)
    return os.getenv(key, default)


def _ai_host_probe_proxy(raw_host, timeout=AI_HOST_PROBE_TIMEOUT):
    return probe_ai_host(raw_host, timeout=timeout)


_router_init_kwargs = {
    "chains_override_path": CHAINS_FILE if CHAINS_FILE.exists() else None,
    "env_getter": _env_getter,
}
_router_init_params = inspect.signature(AIRouter.__init__).parameters
if "ai_host_probe_fn" in _router_init_params:
    _router_init_kwargs["ai_host_probe_fn"] = _ai_host_probe_proxy
elif "ollama_query_fn" in _router_init_params:
    _router_init_kwargs["ollama_query_fn"] = _query_ollama_models
if "ollama_num_ctx" in _router_init_params:
    _router_init_kwargs["ollama_num_ctx"] = OLLAMA_NUM_CTX
if "cache_path" in _router_init_params:
    _router_init_kwargs["cache_path"] = PROVIDER_CACHE_FILE
if "disk_cache_max_age" in _router_init_params:
    _router_init_kwargs["disk_cache_max_age"] = PROVIDER_CACHE_MAX_AGE_DAYS * 86400
if "app_keys_path" in _router_init_params:
    _router_init_kwargs["app_keys_path"] = APP_KEYS_FILE

_ROUTER = AIRouter(**_router_init_kwargs)


def _load_runtime_settings():
    try:
        if RUNTIME_SETTINGS_FILE.exists():
            data = json.loads(RUNTIME_SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_runtime_settings(data):
    try:
        RUNTIME_SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
        RUNTIME_SETTINGS_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log_server_event(f"[LLM] Warning: failed to save runtime settings: {e}", level="WARNING")


def _apply_saved_ai_host_settings():
    settings = _load_runtime_settings()
    saved_host = (settings.get("ai_host") or settings.get("lan_ollama_url") or "").strip()
    saved_hosts = settings.get("saved_hosts")
    saved_num_ctx = settings.get("ollama_num_ctx")

    if saved_host and hasattr(_ROUTER, "_ai_host_override"):
        try:
            _ROUTER._ai_host_override = normalize_ai_host(saved_host)
        except Exception:
            pass
    if isinstance(saved_hosts, list) and hasattr(_ROUTER, "set_saved_ai_hosts"):
        try:
            _ROUTER.set_saved_ai_hosts(saved_hosts)
        except Exception:
            pass
    if saved_num_ctx and hasattr(_ROUTER, "set_ollama_num_ctx"):
        try:
            _ROUTER.set_ollama_num_ctx(saved_num_ctx)
        except Exception:
            pass


_apply_saved_ai_host_settings()


def get_ai_host_status(probe=False):
    if probe and hasattr(_ROUTER, "_discover_ai_host_provider"):
        info = _ROUTER._discover_ai_host_provider("ai_host")
    else:
        cached = _ROUTER._get_cached_provider_info("ai_host") if hasattr(_ROUTER, "_get_cached_provider_info") else None
        info = cached or (_ROUTER._discover_ai_host_provider("ai_host") if hasattr(_ROUTER, "_discover_ai_host_provider") else {})
    return {
        "host": _ROUTER.get_ai_host() if hasattr(_ROUTER, "get_ai_host") else AI_HOST,
        "saved_hosts": _ROUTER.get_saved_ai_hosts() if hasattr(_ROUTER, "get_saved_ai_hosts") else list(AI_SAVED_HOSTS),
        "ollama_num_ctx": _ROUTER.get_ollama_num_ctx() if hasattr(_ROUTER, "get_ollama_num_ctx") else DEFAULT_OLLAMA_NUM_CTX,
        "provider": info,
    }


def set_ai_host(raw_host=None, save=False, remove_saved_host=None, saved_hosts=None, ollama_num_ctx=None):
    if not hasattr(_ROUTER, "set_ai_host"):
        raise RuntimeError(
            f"Installed ai-router (v{ROUTER_VERSION}) does not support unified AI Host routing. "
            "Please update your sibling ai-router repo (git pull)."
        )
    settings = _load_runtime_settings()

    if remove_saved_host:
        updated_saved = _ROUTER.remove_saved_ai_host(remove_saved_host)
        settings["saved_hosts"] = updated_saved

    if saved_hosts is not None:
        updated_saved = _ROUTER.set_saved_ai_hosts(saved_hosts)
        settings["saved_hosts"] = updated_saved

    if ollama_num_ctx is not None:
        resolved_ctx = _ROUTER.set_ollama_num_ctx(ollama_num_ctx)
        settings["ollama_num_ctx"] = resolved_ctx

    if raw_host is not None:
        info = _ROUTER.set_ai_host(raw_host, save=bool(save))
        resolved_host = info.get("host") or ""
        if (raw_host or "").strip():
            settings["ai_host"] = resolved_host
        else:
            settings.pop("ai_host", None)
        settings.pop("lan_ollama_url", None)
        if save:
            settings["saved_hosts"] = _ROUTER.get_saved_ai_hosts()
    else:
        info = _ROUTER._discover_ai_host_provider("ai_host")
        with _ROUTER._cache_lock:
            if isinstance(_ROUTER._cache.get("providers"), dict):
                _ROUTER._cache["providers"]["ai_host"] = info
            _ROUTER._provider_cache["ai_host"] = {"ts": time.time(), "info": info}

    _save_runtime_settings(settings)
    return {
        "host": _ROUTER.get_ai_host(),
        "url": info.get("url") or "",
        "saved_hosts": _ROUTER.get_saved_ai_hosts(),
        "ollama_num_ctx": _ROUTER.get_ollama_num_ctx(),
        "provider": info,
    }


def set_lan_ollama_url(raw_url):
    """Backward-compatible wrapper for legacy /lan-ollama callers."""
    return set_ai_host(raw_host=raw_url)


def get_router():
    return _ROUTER


def list_key_profiles(bucket=None, mask_keys=True, scope="all"):
    if hasattr(_ROUTER, "list_key_profiles"):
        return _ROUTER.list_key_profiles(bucket=bucket, mask_keys=mask_keys, scope=scope)
    return []


def add_or_update_key_profile(
    bucket,
    key,
    alias="",
    is_paid=False,
    profile_id=None,
    scope="shared",
    set_active=True,
):
    if not hasattr(_ROUTER, "add_or_update_key_profile"):
        if not USING_AI_ROUTER:
            raise ValueError(
                "Key profiles require ai-router. In standalone mode, configure API keys directly in shorter/.env."
            )
        raise RuntimeError(
            f"Installed ai-router (v{ROUTER_VERSION}) does not support KeyStore profiles. "
            "Please update sibling ai-router to v0.6.0+."
        )
    return _ROUTER.add_or_update_key_profile(
        bucket=bucket,
        key=key,
        alias=alias,
        is_paid=bool(is_paid),
        profile_id=profile_id,
        scope=scope,
        set_active=bool(set_active),
    )


def delete_key_profile(profile_id, scope="auto"):
    if not hasattr(_ROUTER, "delete_key_profile"):
        if not USING_AI_ROUTER:
            raise ValueError(
                "Key profiles require ai-router. In standalone mode, edit shorter/.env directly."
            )
        raise RuntimeError(
            f"Installed ai-router (v{ROUTER_VERSION}) does not support KeyStore profiles. "
            "Please update sibling ai-router to v0.6.0+."
        )
    return _ROUTER.delete_key_profile(profile_id, scope=scope)


def set_active_key_profile(bucket, profile_id, scope="auto"):
    if not hasattr(_ROUTER, "set_active_key_profile"):
        if not USING_AI_ROUTER:
            raise ValueError(
                "Key profiles require ai-router. In standalone mode, edit shorter/.env directly."
            )
        raise RuntimeError(
            f"Installed ai-router (v{ROUTER_VERSION}) does not support KeyStore profiles. "
            "Please update sibling ai-router to v0.6.0+."
        )
    return _ROUTER.set_active_key_profile(bucket, profile_id, scope=scope)


def export_key_profiles(scope="all"):
    ks = getattr(_ROUTER, "key_store", None)
    if ks is None or not hasattr(ks, "export_payload"):
        return {"profiles": [], "active_by_bucket": {}}
    return ks.export_payload(scope=scope)


def get_paid_bucket_flags():
    """Return {provider_id: {"active_key_is_paid": bool, "has_paid_only_key": bool}} without exposing raw keys."""
    ks = getattr(_ROUTER, "key_store", None)
    flags = {}
    for pid, pcfg in getattr(_ROUTER, "providers", {}).items():
        if pcfg.get("protocol") in ("ai_host", "ollama"):
            continue
        tier = pcfg.get("tier", "free_key")
        env_key = pcfg.get("env_key")
        if tier == "paid_key":
            flags[pid] = {"active_key_is_paid": True, "has_paid_only_key": True}
            continue
        if ks is None:
            flags[pid] = {"active_key_is_paid": False, "has_paid_only_key": False}
            continue
        paid_res = ks.resolve_key(pid, env_key=env_key, tier=tier, allow_paid=True)
        free_res = ks.resolve_key(pid, env_key=env_key, tier=tier, allow_paid=False)
        flags[pid] = {
            "active_key_is_paid": bool(paid_res.get("is_paid")),
            "has_paid_only_key": bool(free_res.get("blocked_by_paid_guard")),
        }
    return flags


def get_keys_overview():
    """Return masked profiles, active_by_bucket, and .env presence flags per bucket (NEVER raw keys)."""
    profiles = list_key_profiles(mask_keys=True, scope="all")
    ks = getattr(_ROUTER, "key_store", None)

    active_by_bucket = {}
    active_by_scope = {"app": {}, "shared": {}}
    if ks is not None:
        try:
            shared_exp = ks.export_payload(scope="shared") if ks.shared_path is not None else {}
            app_exp = ks.export_payload(scope="app") if ks.app_path is not None else {}
            active_by_scope["shared"] = dict(shared_exp.get("active_by_bucket") or {})
            active_by_scope["app"] = dict(app_exp.get("active_by_bucket") or {})
            # Effective active_by_bucket (app overrides shared)
            active_by_bucket.update(active_by_scope["shared"])
            active_by_bucket.update(active_by_scope["app"])
        except Exception:
            pass

    paid_flags = get_paid_bucket_flags()
    buckets = []
    env_buckets = {}
    for pid, pcfg in getattr(_ROUTER, "providers", {}).items():
        if pcfg.get("protocol") in ("ai_host", "ollama"):
            continue
        env_key = pcfg.get("env_key") or ""
        has_env = bool(_env_getter(env_key)) if env_key else False
        pf = paid_flags.get(pid, {})
        bucket_info = {
            "bucket": pid,
            "name": pcfg.get("name", pid),
            "tier": pcfg.get("tier", "free_key"),
            "env_key": env_key,
            "has_env_key": has_env,
            "active_key_is_paid": bool(pf.get("active_key_is_paid")),
            "has_paid_only_key": bool(pf.get("has_paid_only_key")),
        }
        buckets.append(bucket_info)
        env_buckets[pid] = bucket_info

    return {
        "mode": "ai_router" if USING_AI_ROUTER else "standalone_env",
        "profiles": profiles,
        "active_by_bucket": active_by_bucket,
        "active_by_scope": active_by_scope,
        "buckets": buckets,
        "env_buckets": env_buckets,
    }


def get_chains(include_paid=True):
    chains = {}
    for cid, ccfg in _ROUTER.chains.items():
        if not include_paid and ccfg.get("requires_paid", False):
            continue
        chains[cid] = dict(ccfg)
    return chains


def _query_gemini_models():
    return _ROUTER._discover_gemini_provider("gemini")


def check_providers(force=False, capability=None, include_paid=True):
    return _ROUTER.check_providers(force=force, capability=capability, include_paid=include_paid)


def get_compatible_models(capability="text", prompt_chars=0, include_paid=False):
    return _ROUTER.get_compatible_models(
        capability=capability,
        prompt_chars=prompt_chars,
        include_paid=include_paid,
    )


def _flatten_messages_for_legacy_router(messages, fallback_prompt=""):
    """Fallback formatter if an older ai-router does not support the `messages` parameter."""
    if not messages:
        return fallback_prompt or ""
    lines = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "user").strip().upper()
        content = str(msg.get("content") or "").strip()
        if content:
            lines.append(f"[{role}]\n{content}")
    if fallback_prompt:
        lines.append(f"[USER]\n{fallback_prompt}")
    return "\n\n".join(lines)


def generate(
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
):
    norm_target = (target or "auto").strip().lower()
    # Preserve legacy behavior for target="online" where allow_fallback=False stops cross-provider fallback
    # while still walking Gemini's downward model ladder.
    allow_same_provider_fallback = True if (norm_target == "online" and not allow_fallback) else None
    kwargs = {
        "prompt": prompt or "",
        "target": target,
        "model": model,
        "chain": chain,
        "allow_fallback": allow_fallback,
        "allow_paid": bool(allow_paid),
        "capability": capability,
        "media": media,
        "allow_same_provider_fallback": allow_same_provider_fallback,
    }
    gen_params = inspect.signature(_ROUTER.generate).parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in gen_params.values())
    if "tools" in gen_params or has_var_kw:
        kwargs["tools"] = tools
    elif tools:
        raise RuntimeError(
            f"Installed ai-router (v{ROUTER_VERSION}) does not support tools={tools!r}. "
            "Please update your sibling ai-router repo (git pull) and reinstall if needed."
        )
    if ai_host is not None and ("ai_host" in gen_params or has_var_kw):
        kwargs["ai_host"] = ai_host
    if ollama_num_ctx is not None and ("ollama_num_ctx" in gen_params or has_var_kw):
        kwargs["ollama_num_ctx"] = ollama_num_ctx
    if messages is not None:
        if "messages" in gen_params or has_var_kw:
            kwargs["messages"] = messages
        else:
            kwargs["prompt"] = _flatten_messages_for_legacy_router(messages, fallback_prompt=prompt)
    if thinking is not None and ("thinking" in gen_params or has_var_kw):
        kwargs["thinking"] = thinking

    try:
        res = _ROUTER.generate(**kwargs)
    except Exception as e:
        log_server_event(f"[AI-Router] Generation failed: {e}", level="ERROR")
        raise
    _log_router_attempts_and_skipped(res)
    return res


def generate_stream(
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
):
    if not hasattr(_ROUTER, "generate_stream"):
        # Graceful fallback for older ai-router versions without streaming
        yield {
            "type": "status",
            "stage": "windup",
            "provider": target or "auto",
            "model": model or "",
            "message": "Running AI...",
        }
        res = generate(
            prompt,
            target=target,
            model=model,
            chain=chain,
            allow_fallback=allow_fallback,
            allow_paid=allow_paid,
            capability=capability,
            media=media,
            messages=messages,
            thinking=thinking,
            tools=tools,
            ai_host=ai_host,
            ollama_num_ctx=ollama_num_ctx,
        )
        if res.get("text"):
            yield {"type": "delta", "text": res["text"]}
        done_ev = dict(res)
        done_ev["type"] = "done"
        done_ev.setdefault("used_fallback", bool(res.get("fallback_notes")))
        yield done_ev
        return

    norm_target = (target or "auto").strip().lower()
    allow_same_provider_fallback = True if (norm_target == "online" and not allow_fallback) else None
    kwargs = {
        "prompt": prompt or "",
        "target": target,
        "model": model,
        "chain": chain,
        "allow_fallback": allow_fallback,
        "allow_paid": bool(allow_paid),
        "capability": capability,
        "media": media,
        "allow_same_provider_fallback": allow_same_provider_fallback,
    }
    stream_params = inspect.signature(_ROUTER.generate_stream).parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in stream_params.values())
    if "tools" in stream_params or has_var_kw:
        kwargs["tools"] = tools
    if ai_host is not None and ("ai_host" in stream_params or has_var_kw):
        kwargs["ai_host"] = ai_host
    if ollama_num_ctx is not None and ("ollama_num_ctx" in stream_params or has_var_kw):
        kwargs["ollama_num_ctx"] = ollama_num_ctx
    if messages is not None:
        if "messages" in stream_params or has_var_kw:
            kwargs["messages"] = messages
        else:
            kwargs["prompt"] = _flatten_messages_for_legacy_router(messages, fallback_prompt=prompt)
    if thinking is not None and ("thinking" in stream_params or has_var_kw):
        kwargs["thinking"] = thinking

    stream_logger = None if _SUPPRESS_ROUTER_STREAM_LOG.get() else StreamProgressLogger()
    try:
        for event in _ROUTER.generate_stream(**kwargs):
            if stream_logger is not None:
                stream_logger.handle_event(event)
            yield event
    except Exception as e:
        if stream_logger is not None:
            log_server_event(f"[AI-Router] Stream failed: {e}", level="ERROR")
        raise


def craft_prompt_from_mood(
    mood_or_goal,
    target="auto",
    model=None,
    chain=None,
    allow_paid=False,
    thinking=None,
    ai_host=None,
    ollama_num_ctx=None,
):
    meta_prompt = f"""You are a prompt engineer helping a user analyze video transcripts.
The user describes their current mood or goal:
"{mood_or_goal}"

Write a crisp, reusable, high-signal system prompt for analyzing a video transcript that fits this exact goal.
Rules:
- Output ONLY the prompt text itself (no chatter or markdown fences).
- End the prompt with the exact line:
Transcript:
"""
    return generate(
        meta_prompt,
        target=target,
        model=model,
        chain=chain,
        allow_fallback=True,
        allow_paid=bool(allow_paid),
        thinking=thinking,
        ai_host=ai_host,
        ollama_num_ctx=ollama_num_ctx,
    )
