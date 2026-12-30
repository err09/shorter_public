import hashlib
import inspect
import json
import queue
import re
import threading
import time
import traceback
from flask import Flask, Response, jsonify, request, send_from_directory, stream_with_context
from flask_cors import CORS

from config import (
    ARCHIVE_DIR,
    BASE_DIR,
    INDEX_HTML,
    LANGUAGE_MAP,
    LOG_FILE,
    SERVER_HOST,
    SERVER_PORT,
    SHORTER_VERSION,
    log_server_event,
)
import llm_router
import prompts_manager
import transcript_manager
from transcript_manager import build_summary_filename, format_model_slug

app = Flask(__name__)
CORS(app)

USERSCRIPT_PATH = BASE_DIR / "shorter.user.js"
_VERSION_RE = re.compile(r"^//\s*@version\s+(\S+)", re.MULTILINE)


def get_script_version():
    try:
        content = USERSCRIPT_PATH.read_text(encoding="utf-8")
        match = _VERSION_RE.search(content)
        if match:
            return match.group(1).strip()
    except Exception:
        pass
    return "unknown"


@app.route("/shorter.user.js", methods=["GET"])
def serve_userscript():
    if not USERSCRIPT_PATH.exists():
        return jsonify({"error": "shorter.user.js not found"}), 404
    content = USERSCRIPT_PATH.read_text(encoding="utf-8")
    resp = Response(content, mimetype="text/javascript")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "shorter-hub",
        "shorter_version": SHORTER_VERSION,
        "router_version": llm_router.ROUTER_VERSION,
        "router_mode": "ai_router" if llm_router.USING_AI_ROUTER else "standalone_env",
        "latest_script_version": get_script_version(),
        "chains": llm_router.get_chains(),
        "whisper": transcript_manager.get_whisper_options(),
    })


def _parse_thinking_flag(raw):
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in ("true", "on", "1", "yes"):
        return True
    if s in ("false", "off", "0", "no"):
        return False
    return None


def _format_thinking_mode(thinking):
    if thinking is True:
        return "on"
    if thinking is False:
        return "off"
    return "auto"


def _format_route_label(target, chain=None, model=None):
    route = (chain or target or "auto").strip()
    if model and not chain:
        return f"{route}/{model}"
    return route


def _format_winner_label(llm_res):
    prov = (llm_res.get("provider") or "unknown").strip()
    backend = (llm_res.get("backend") or "").strip().lower()
    mod = (llm_res.get("model") or "unknown").strip()
    if prov == "ai_host" and backend == "ollama":
        prov = "ollama"
    return f"{prov}/{mod}"


def _sse_event(event_name, payload):
    return f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@app.route("/providers", methods=["GET"])
def providers():
    force = request.args.get("refresh") == "1"
    capability = request.args.get("capability") or None
    data = dict(llm_router.check_providers(force=force, capability=capability))
    paid_flags = llm_router.get_paid_bucket_flags()
    if isinstance(data.get("providers"), dict):
        provs_copy = {}
        for pid, pinfo in data["providers"].items():
            entry = dict(pinfo) if isinstance(pinfo, dict) else pinfo
            if isinstance(entry, dict) and pid in paid_flags:
                entry["active_key_is_paid"] = bool(paid_flags[pid].get("active_key_is_paid"))
                entry["has_paid_only_key"] = bool(paid_flags[pid].get("has_paid_only_key"))
            provs_copy[pid] = entry
        data["providers"] = provs_copy
    data["shorter_version"] = SHORTER_VERSION
    data["router_version"] = llm_router.ROUTER_VERSION
    data["latest_script_version"] = get_script_version()
    data["whisper"] = transcript_manager.get_whisper_options()
    return jsonify(data)


@app.route("/keys", methods=["GET", "POST"])
def keys_route():
    if request.method == "GET":
        return jsonify(llm_router.get_keys_overview())

    data = request.get_json(silent=True) or {}
    bucket = (data.get("bucket") or "").strip().lower()
    raw_key = (data.get("key") or "").strip()
    alias = (data.get("alias") or "").strip()
    is_paid = bool(data.get("isPaid", data.get("is_paid", False)))
    scope = (data.get("scope") or "shared").strip().lower()
    profile_id = (data.get("id") or data.get("profile_id") or "").strip() or None
    set_active = bool(data.get("set_active", True))

    if not bucket:
        return jsonify({"error": "Missing 'bucket'"}), 400
    if not raw_key:
        return jsonify({"error": "Missing 'key'"}), 400
    if scope not in ("shared", "app"):
        return jsonify({"error": "Invalid 'scope'; expected 'shared' or 'app'"}), 400

    try:
        saved = llm_router.add_or_update_key_profile(
            bucket=bucket,
            key=raw_key,
            alias=alias,
            is_paid=is_paid,
            profile_id=profile_id,
            scope=scope,
            set_active=set_active,
        )
        return jsonify({"profile": saved, "keys": llm_router.get_keys_overview()})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/keys/<profile_id>", methods=["DELETE"])
def delete_key_route(profile_id):
    data = request.get_json(silent=True) or {}
    scope = (request.args.get("scope") or data.get("scope") or "auto").strip().lower()
    if scope not in ("auto", "shared", "app"):
        return jsonify({"error": "Invalid 'scope'; expected 'auto', 'shared', or 'app'"}), 400
    try:
        deleted = llm_router.delete_key_profile(profile_id, scope=scope)
        if not deleted:
            return jsonify({"error": f"Profile '{profile_id}' not found"}), 404
        return jsonify({"deleted": profile_id, "keys": llm_router.get_keys_overview()})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/keys/active", methods=["POST"])
def set_active_key_route():
    data = request.get_json(silent=True) or {}
    bucket = (data.get("bucket") or "").strip().lower()
    profile_id = data.get("profile_id") if "profile_id" in data else data.get("id")
    scope = (data.get("scope") or "auto").strip().lower()
    if not bucket:
        return jsonify({"error": "Missing 'bucket'"}), 400
    if scope not in ("auto", "shared", "app"):
        return jsonify({"error": "Invalid 'scope'; expected 'auto', 'shared', or 'app'"}), 400
    try:
        resolved_id = llm_router.set_active_key_profile(bucket, profile_id, scope=scope)
        return jsonify({
            "bucket": bucket,
            "active_profile_id": resolved_id,
            "keys": llm_router.get_keys_overview(),
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/keys/export", methods=["POST"])
def export_keys_route():
    # Intentionally never logs response body (contains unmasked keys for BV100 import).
    data = request.get_json(silent=True) or {}
    scope = (data.get("scope") or "all").strip().lower()
    if scope not in ("all", "shared", "app"):
        return jsonify({"error": "Invalid 'scope'; expected 'all', 'shared', or 'app'"}), 400
    try:
        payload = llm_router.export_key_profiles(scope=scope)
        resp = jsonify(payload)
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/ai-host", methods=["GET", "POST"])
def ai_host_route():
    if request.method == "GET":
        probe = request.args.get("refresh") == "1"
        return jsonify(llm_router.get_ai_host_status(probe=probe))
    data = request.get_json(silent=True) or {}
    has_host = ("host" in data) or ("url" in data)
    raw_host = (data.get("host") if "host" in data else data.get("url")) if has_host else None
    if raw_host is not None:
        raw_host = str(raw_host).strip()
    save = bool(data.get("save", False))
    remove_saved_host = (data.get("remove_saved_host") or "").strip() or None
    saved_hosts = data.get("saved_hosts") if isinstance(data.get("saved_hosts"), list) else None
    ollama_num_ctx = data.get("ollama_num_ctx") if "ollama_num_ctx" in data else None
    try:
        res = llm_router.set_ai_host(
            raw_host=raw_host,
            save=save,
            remove_saved_host=remove_saved_host,
            saved_hosts=saved_hosts,
            ollama_num_ctx=ollama_num_ctx,
        )
        return jsonify(res)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/lan-ollama", methods=["POST"])
def lan_ollama_route():
    """Backward-compatible alias for older userscripts before 1-click update."""
    data = request.get_json(silent=True) or {}
    raw_url = (data.get("host") or data.get("url") or "").strip()
    try:
        res = llm_router.set_lan_ollama_url(raw_url)
        return jsonify(res)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/prompts", methods=["GET", "POST"])
def prompts_route():
    if request.method == "GET":
        return jsonify(prompts_manager.list_prompts())
    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    text = (data.get("text") or "").strip()
    overwrite = bool(data.get("overwrite", False))
    prompt_id = data.get("id")
    if not text or (not overwrite and not name):
        return jsonify({"error": "Name and prompt text are required."}), 400
    saved = prompts_manager.save_prompt(name, text, prompt_id=prompt_id, overwrite=overwrite)
    return jsonify(saved)


@app.route("/prompts/<prompt_id>", methods=["DELETE"])
def delete_prompt_route(prompt_id):
    prompts_manager.delete_prompt(prompt_id)
    return jsonify({"deleted": prompt_id})


@app.route("/craft-prompt", methods=["POST"])
def craft_prompt_route():
    data = request.get_json(silent=True) or {}
    mood = (data.get("mood") or "").strip()
    if not mood:
        return jsonify({"error": "Describe your mood or goal first."}), 400
    target = data.get("target", "auto")
    model = data.get("model")
    chain = data.get("chain") or None
    thinking = _parse_thinking_flag(data.get("thinking"))
    mood_preview = mood.replace("\n", " ")[:80]
    log_server_event(
        f"[Shorter] Request start (/craft-prompt): mood='{mood_preview}', "
        f"route/chain='{_format_route_label(target, chain=chain, model=model)}', "
        f"thinking='{_format_thinking_mode(thinking)}'"
    )
    try:
        res = llm_router.craft_prompt_from_mood(
            mood,
            target=target,
            model=model,
            chain=chain,
            allow_paid=bool(data.get("allow_paid", False)),
            thinking=thinking,
            ai_host=(data.get("ai_host") or "").strip() or None,
            ollama_num_ctx=data.get("ollama_num_ctx"),
        )
        log_server_event(
            f"[Shorter] Completed (/craft-prompt) via {_format_winner_label(res)} ({len(res.get('text') or '')} chars)"
        )
        return jsonify(res)
    except PermissionError as e:
        log_server_event(f"[Shorter] Blocked (/craft-prompt): {e}", level="WARNING")
        return jsonify({"error": str(e), "paid_blocked": True}), 403
    except Exception as e:
        log_server_event(f"[Shorter] Failed (/craft-prompt): {e}\n{traceback.format_exc()}", level="ERROR")
        return jsonify({"error": str(e)}), 500


def _normalize_chat_turns(raw_turns, allow_system=True):
    if not isinstance(raw_turns, list):
        return []
    out = []
    for item in raw_turns:
        if not isinstance(item, dict):
            continue
        raw_role = str(item.get("role") or "user").strip().lower()
        if raw_role == "model":
            role = "assistant"
        elif raw_role == "system":
            if not allow_system:
                continue
            role = "system"
        elif raw_role in ("user", "assistant"):
            role = raw_role
        else:
            continue
        content = str(item.get("content") or "").strip()
        if content:
            out.append({"role": role, "content": content})
    return out


def _parse_summary_request(data):
    url_or_id = (data.get("url") or data.get("v") or data.get("video_id") or "").strip()
    lang = (data.get("lang") or "cs").lower()
    target = data.get("target") or "auto"
    model = data.get("model") or None
    chain = data.get("chain") or None
    allow_paid = bool(data.get("allow_paid", False))
    thinking = _parse_thinking_flag(data.get("thinking"))
    ai_host = (data.get("ai_host") or "").strip() or None
    ollama_num_ctx = data.get("ollama_num_ctx")
    prompt_id = data.get("prompt_id") or "watch_or_not"
    prompt_text = (data.get("prompt_text") or data.get("custom_prompt") or "").strip()
    transcript_only = bool(data.get("transcript_only", False))
    force_refresh = bool(data.get("force_refresh", False))
    whisper_model = (data.get("whisper_model") or "").strip() or None
    whisper_multilingual = (
        bool(data["whisper_multilingual"]) if "whisper_multilingual" in data and data["whisper_multilingual"] is not None else None
    )
    force_retranscribe = bool(data.get("force_retranscribe", False))
    if force_retranscribe:
        force_refresh = True
    raw_client_transcript = data.get("client_transcript")
    client_transcript = raw_client_transcript if isinstance(raw_client_transcript, dict) else None

    messages = _normalize_chat_turns(data.get("messages"), allow_system=True)
    history = _normalize_chat_turns(data.get("history"), allow_system=False)
    follow_up = str(data.get("follow_up") or "").strip()
    initial_summary = str(data.get("initial_summary") or "").strip()
    is_followup = bool(follow_up) or bool(messages)
    if is_followup:
        transcript_only = False
        force_retranscribe = False

    raw_tools = data.get("tools") or []
    is_specific_model = (
        bool(model)
        and not chain
        and target.lower() not in ("auto", "")
        and not target.lower().startswith("chain:")
    )
    enabled_tools = (
        sorted({str(t).strip() for t in raw_tools if isinstance(t, str) and str(t).strip()})
        if (is_specific_model and isinstance(raw_tools, list))
        else []
    )
    return {
        "url_or_id": url_or_id,
        "lang": lang,
        "target": target,
        "model": model,
        "chain": chain,
        "allow_paid": allow_paid,
        "thinking": thinking,
        "ai_host": ai_host,
        "ollama_num_ctx": ollama_num_ctx,
        "prompt_id": prompt_id,
        "prompt_text": prompt_text,
        "transcript_only": transcript_only,
        "force_refresh": force_refresh,
        "whisper_model": whisper_model,
        "whisper_multilingual": whisper_multilingual,
        "force_retranscribe": force_retranscribe,
        "client_transcript": client_transcript,
        "enabled_tools": enabled_tools,
        "messages": messages,
        "history": history,
        "follow_up": follow_up,
        "initial_summary": initial_summary,
        "is_followup": is_followup,
    }


def _find_cached_summary(archive_dir, video_id, lang, prompt_tag, req):
    """Locate an existing archived summary compatible with the requested route/model."""
    prefix = f"{video_id}_{lang}_{prompt_tag}"
    legacy_path = archive_dir / f"{prefix}_summary.txt"
    req_model = (req.get("model") or "").strip()
    req_target = (req.get("target") or "auto").strip().lower()
    req_chain = (req.get("chain") or "").strip().lower()

    # 1. Specific model requested: match ONLY cached files for that model
    if req_model and not req_chain:
        candidate_providers = [req_target]
        if req_target == "ai_host":
            candidate_providers.append("ollama")
        elif req_target == "online":
            candidate_providers.append("gemini")
        for prov in candidate_providers:
            slug = format_model_slug("" if prov in ("auto", "") else prov, req_model)
            cand = archive_dir / f"{prefix}_{slug}_summary.txt"
            if cand.exists():
                return cand
        if req_target in ("auto", ""):
            model_only = format_model_slug("", req_model)
            matches = sorted(
                archive_dir.glob(f"{prefix}_*_{model_only}_summary.txt"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            if matches:
                return matches[0]
        return None

    # 2. Specific provider requested (no model, no chain): match cached files from that provider
    known_chains = {"auto", "fast_reliable", "quality_first", "online_only", "paid_quality"}
    try:
        known_chains.update(llm_router.get_chains().keys())
    except Exception:
        pass
    is_provider_target = (
        bool(req_target)
        and not req_chain
        and req_target not in known_chains
        and not req_target.startswith("chain:")
    )
    if is_provider_target:
        prov_prefixes = [format_model_slug(req_target, "")]
        if req_target == "ai_host":
            prov_prefixes.append("ollama")
        elif req_target == "online":
            prov_prefixes.append("gemini")
        matches = []
        for pp in prov_prefixes:
            if pp and pp != "unknown":
                matches.extend(archive_dir.glob(f"{prefix}_{pp}_*_summary.txt"))
                exact = archive_dir / f"{prefix}_{pp}_summary.txt"
                if exact.exists():
                    matches.append(exact)
        if matches:
            return max(matches, key=lambda p: p.stat().st_mtime)
        return None

    # 3. Chain / auto mode: match most recent tagged summary for this prompt_tag or legacy filename
    other_prompt_suffixes = []
    try:
        for p in prompts_manager.list_prompts():
            pid = p.get("id") or ""
            if pid != prompt_tag and pid.startswith(f"{prompt_tag}_"):
                other_prompt_suffixes.append(pid[len(prompt_tag):])
    except Exception:
        pass

    matches = []
    for cand in archive_dir.glob(f"{prefix}_*_summary.txt"):
        tail = cand.name[len(prefix):]
        if "_tools_" not in prompt_tag and "_tools_" in tail:
            continue
        if any(tail.startswith(f"{s}_") or tail == f"{s}_summary.txt" for s in other_prompt_suffixes):
            continue
        matches.append(cand)
    if legacy_path.exists():
        matches.append(legacy_path)
    if matches:
        return max(matches, key=lambda p: p.stat().st_mtime)
    return None


def _save_generated_summary(req, resolved, llm_res):
    provider = llm_res.get("provider") or ""
    model = llm_res.get("model") or ""
    backend = llm_res.get("backend")
    eff_provider = "ollama" if (provider.strip().lower() == "ai_host" and (backend or "").strip().lower() == "ollama") else provider
    model_slug = format_model_slug(eff_provider, model)
    sum_filename = build_summary_filename(
        resolved["video_id"],
        req["lang"],
        resolved["prompt_tag"],
        provider=provider,
        model=model,
        backend=backend,
    )
    sum_path = ARCHIVE_DIR / sum_filename
    sum_path.write_text(llm_res.get("text") or "", encoding="utf-8")
    resolved["sum_filename"] = sum_filename
    resolved["sum_path"] = sum_path
    transcript_manager.register_summary(
        resolved["video_id"],
        f"{req['lang'].upper()}:{resolved['prompt_tag']} ({model_slug})",
        sum_filename,
    )
    return sum_filename


def _resolve_prompt_and_archive(req, t_res):
    meta = t_res["meta"]
    video_id = meta["id"]
    p_obj = prompts_manager.get_prompt(req["prompt_id"])
    prompt_text = req["prompt_text"]
    if prompt_text and prompt_text.strip() != p_obj["text"].strip():
        prompt_template = prompt_text
        prompt_label = p_obj["name"] + " (edited)"
        prompt_tag = f"{p_obj['id']}_{hashlib.md5(prompt_text.encode()).hexdigest()[:6]}"
    else:
        prompt_template = p_obj["text"]
        prompt_label = p_obj["name"]
        prompt_tag = p_obj["id"]

    enabled_tools = req["enabled_tools"]
    if enabled_tools:
        tools_slug = "_".join(re.sub(r"[^a-z0-9_]+", "", t.lower()) for t in enabled_tools)
        prompt_tag = f"{prompt_tag}_tools_{tools_slug}"

    lang = req["lang"]
    cached_path = _find_cached_summary(ARCHIVE_DIR, video_id, lang, prompt_tag, req)
    sum_filename = cached_path.name if cached_path is not None else f"{video_id}_{lang}_{prompt_tag}_summary.txt"
    sum_path = cached_path if cached_path is not None else (ARCHIVE_DIR / sum_filename)

    lang_name = LANGUAGE_MAP.get(lang, lang)
    directive = f"\nIMPORTANT: Write your ENTIRE response in {lang_name}.\n\n"
    if "Transcript:" in prompt_template:
        full_prompt = prompt_template.replace("Transcript:", f"{directive}Transcript:") + "\n" + t_res["transcript"]
    else:
        full_prompt = prompt_template + directive + "Transcript:\n" + t_res["transcript"]

    return {
        "video_id": video_id,
        "meta": meta,
        "prompt_label": prompt_label,
        "prompt_tag": prompt_tag,
        "cached_path": cached_path,
        "sum_filename": sum_filename,
        "sum_path": sum_path,
        "full_prompt": full_prompt,
    }


def _build_followup_messages(req, t_res, resolved):
    """Build deterministic multi-turn messages for KV-cache prefix reuse across follow-up Q&A turns."""
    lang = req["lang"]
    lang_name = LANGUAGE_MAP.get(lang, lang)
    default_system = {
        "role": "system",
        "content": (
            "You are a helpful, accurate video transcript Q&A assistant. "
            "Answer the user's follow-up questions grounded in the provided video transcript and initial summary. "
            "Be concise, direct, and honest if something is not mentioned in the transcript.\n"
            f"IMPORTANT: Write your ENTIRE response in {lang_name}."
        ),
    }

    meta = resolved["meta"]
    title = (meta.get("title") or resolved["video_id"] or "Video").strip()
    channel = (meta.get("channel") or "").strip()
    header_lines = [f"Video Title: {title}"]
    if channel and channel != "Unknown":
        header_lines.append(f"Channel: {channel}")
    initial_user_content = "\n".join(header_lines) + "\n\n" + resolved["full_prompt"]

    initial_summary = (req.get("initial_summary") or "").strip()
    if not initial_summary:
        cached_path = resolved.get("cached_path")
        if cached_path is not None and cached_path.exists():
            try:
                initial_summary = cached_path.read_text(encoding="utf-8").strip()
            except Exception:
                initial_summary = ""

    raw_messages = list(req.get("messages") or [])
    raw_history = list(req.get("history") or [])
    follow_up = (req.get("follow_up") or "").strip()

    if raw_messages:
        system_msg = default_system
        turns = []
        for m in raw_messages:
            if m["role"] == "system" and system_msg is default_system and not turns:
                system_msg = {"role": "system", "content": m["content"]}
            elif m["role"] in ("user", "assistant"):
                turns.append({"role": m["role"], "content": m["content"]})

        transcript_body = (t_res.get("transcript") or "").strip()
        transcript_probe = transcript_body[:120] if len(transcript_body) >= 20 else transcript_body
        first_has_transcript = bool(
            turns
            and turns[0]["role"] == "user"
            and (
                "Transcript:" in turns[0]["content"]
                or (transcript_probe and transcript_probe in turns[0]["content"])
            )
        )

        if first_has_transcript:
            out = [system_msg] + turns
        else:
            out = [system_msg, {"role": "user", "content": initial_user_content}]
            if turns and turns[0]["role"] == "assistant":
                out.extend(turns)
            else:
                out.append({
                    "role": "assistant",
                    "content": initial_summary or "I have read the video transcript and am ready to answer your questions.",
                })
                out.extend(turns)
    else:
        out = [default_system, {"role": "user", "content": initial_user_content}]
        turns = [
            {"role": m["role"], "content": m["content"]}
            for m in raw_history
            if m["role"] in ("user", "assistant")
        ]
        if turns and turns[0]["role"] == "assistant":
            out.extend(turns)
        else:
            out.append({
                "role": "assistant",
                "content": initial_summary or "I have read the video transcript and am ready to answer your questions.",
            })
            out.extend(turns)

    if follow_up:
        if not out or out[-1]["role"] != "user" or out[-1]["content"] != follow_up:
            out.append({"role": "user", "content": follow_up})
    return out


def _build_completed_followup_payload(req, t_res, resolved, llm_res):
    resp_payload = _build_completed_summary_payload(req, t_res, resolved, llm_res)
    resp_payload["is_followup"] = True
    resp_payload["answer"] = llm_res["text"]
    resp_payload["summary_file"] = None
    return resp_payload


def _build_completed_summary_payload(req, t_res, resolved, llm_res):
    audio_file = t_res.get("audio_file") or (
        resolved["meta"].get("audio_file") if isinstance(resolved.get("meta"), dict) else None
    )
    resp_payload = {
        "video_id": resolved["video_id"],
        "meta": resolved["meta"],
        "lang": req["lang"],
        "transcript_file": t_res["transcript_file"],
        "audio_file": audio_file,
        "summary_file": resolved["sum_filename"],
        "summary": llm_res["text"],
        "provider": llm_res["provider"],
        "model": llm_res["model"],
        "provider_used": llm_res["provider"],
        "model_used": llm_res["model"],
        "chain_used": llm_res.get("chain"),
        "tools_used": llm_res.get("tools_used", []),
        "used_fallback": bool(llm_res.get("used_fallback", bool(llm_res.get("fallback_notes")))),
        "shorter_version": SHORTER_VERSION,
        "router_version": llm_res.get("router_version", llm_router.ROUTER_VERSION),
        "cached": False,
        "skipped": llm_res.get("skipped", []),
        "fallback_notes": llm_res.get("fallback_notes", []),
    }
    if llm_res.get("host"):
        resp_payload["host"] = llm_res["host"]
    if llm_res.get("backend"):
        resp_payload["backend"] = llm_res["backend"]
    return resp_payload


def _extract_transcript_with_logs(req, log_cb=None):
    fn = transcript_manager.get_or_extract_transcript
    kwargs = {
        "whisper_model": req["whisper_model"],
        "whisper_multilingual": req["whisper_multilingual"],
        "force_retranscribe": req["force_retranscribe"],
        "client_transcript": req["client_transcript"],
    }
    if log_cb is not None:
        try:
            sig = inspect.signature(fn)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if "log_cb" in sig.parameters or has_var_kw:
                kwargs["log_cb"] = log_cb
        except (TypeError, ValueError):
            pass
    return fn(req["url_or_id"], **kwargs)


@app.route("/summary", methods=["POST"])
def summary_route():
    data = request.get_json(silent=True) or {}
    req = _parse_summary_request(data)
    if not req["url_or_id"]:
        return jsonify({"error": "Missing 'url' or 'v'"}), 400

    try:
        t_res = transcript_manager.get_or_extract_transcript(
            req["url_or_id"],
            whisper_model=req["whisper_model"],
            whisper_multilingual=req["whisper_multilingual"],
            force_retranscribe=req["force_retranscribe"],
            client_transcript=req["client_transcript"],
        )
        meta = t_res["meta"]
        video_id = meta["id"]

        if req["transcript_only"]:
            return jsonify({
                "video_id": video_id,
                "meta": meta,
                "transcript_file": t_res["transcript_file"],
                "audio_file": t_res.get("audio_file") or (meta.get("audio_file") if isinstance(meta, dict) else None),
                "transcript_cached": t_res["cached"],
                "summary": t_res["transcript"],
                "provider": "archive",
                "model": meta.get("method", "transcript"),
                "provider_used": "archive",
                "model_used": meta.get("method", "transcript"),
                "shorter_version": SHORTER_VERSION,
                "router_version": llm_router.ROUTER_VERSION,
                "cached": t_res["cached"],
            })

        resolved = _resolve_prompt_and_archive(req, t_res)
        cached_path = resolved["cached_path"]

        if req["is_followup"]:
            followup_messages = _build_followup_messages(req, t_res, resolved)
            log_server_event(
                f"[Shorter] Follow-up start (/summary): turns={len(followup_messages)}, "
                f"route/chain='{_format_route_label(req['target'], chain=req['chain'], model=req['model'])}', "
                f"thinking='{_format_thinking_mode(req['thinking'])}', "
                f"transcript={len(t_res.get('transcript') or '')} chars"
            )
            gen_kwargs = {
                "target": req["target"],
                "model": req["model"],
                "chain": req["chain"],
                "allow_fallback": not bool(req["enabled_tools"]),
                "allow_paid": req["allow_paid"],
                "messages": followup_messages,
                "tools": req["enabled_tools"] or None,
                "ai_host": req["ai_host"],
                "ollama_num_ctx": req["ollama_num_ctx"],
            }
            if req["thinking"] is not None:
                gen_kwargs["thinking"] = req["thinking"]

            llm_res = llm_router.generate("", **gen_kwargs)
            log_server_event(
                f"[Shorter] Follow-up completed via {_format_winner_label(llm_res)} "
                f"({len(llm_res.get('text') or '')} chars)"
            )
            return jsonify(_build_completed_followup_payload(req, t_res, resolved, llm_res))

        log_server_event(
            f"[Shorter] Request start: prompt='{resolved['prompt_label']}', "
            f"route/chain='{_format_route_label(req['target'], chain=req['chain'], model=req['model'])}', "
            f"thinking='{_format_thinking_mode(req['thinking'])}', "
            f"transcript={len(t_res.get('transcript') or '')} chars"
        )

        if cached_path is not None and cached_path.exists() and not req["force_refresh"]:
            cached_text = cached_path.read_text(encoding="utf-8")
            log_server_event(
                f"[Shorter] Cache hit -> {cached_path.name} ({len(cached_text)} chars)"
            )
            return jsonify({
                "video_id": video_id,
                "meta": meta,
                "lang": req["lang"],
                "transcript_file": t_res["transcript_file"],
                "audio_file": t_res.get("audio_file") or (meta.get("audio_file") if isinstance(meta, dict) else None),
                "summary_file": cached_path.name,
                "summary": cached_text,
                "provider": "cache",
                "model": resolved["prompt_label"],
                "provider_used": "cache",
                "model_used": resolved["prompt_label"],
                "tools_used": req["enabled_tools"],
                "shorter_version": SHORTER_VERSION,
                "router_version": llm_router.ROUTER_VERSION,
                "cached": True,
                "fallback_notes": [],
            })

        gen_kwargs = {
            "target": req["target"],
            "model": req["model"],
            "chain": req["chain"],
            "allow_fallback": not bool(req["enabled_tools"]),
            "allow_paid": req["allow_paid"],
            "tools": req["enabled_tools"] or None,
            "ai_host": req["ai_host"],
            "ollama_num_ctx": req["ollama_num_ctx"],
        }
        if req["thinking"] is not None:
            gen_kwargs["thinking"] = req["thinking"]

        llm_res = llm_router.generate(resolved["full_prompt"], **gen_kwargs)
        saved_name = _save_generated_summary(req, resolved, llm_res)
        log_server_event(
            f"[Shorter] Completed via {_format_winner_label(llm_res)} "
            f"({len(llm_res.get('text') or '')} chars) -> saved {saved_name}"
        )
        return jsonify(_build_completed_summary_payload(req, t_res, resolved, llm_res))
    except PermissionError as e:
        log_server_event(f"[Shorter] Blocked (/summary): {e}", level="WARNING")
        return jsonify({"error": str(e), "paid_blocked": True}), 403
    except Exception as e:
        log_server_event(f"[Shorter] Failed (/summary): {e}\n{traceback.format_exc()}", level="ERROR")
        return jsonify({"error": str(e)}), 500


@app.route("/summary-stream", methods=["POST"])
def summary_stream_route():
    data = request.get_json(silent=True) or {}
    req = _parse_summary_request(data)
    if not req["url_or_id"]:
        return jsonify({"error": "Missing 'url' or 'v'"}), 400

    def _event_stream():
        try:
            yield _sse_event("status", {
                "stage": "windup",
                "provider": req["chain"] or req["target"] or "auto",
                "model": req["model"] or "",
                "message": "Loading transcript context..." if req["is_followup"] else "Extracting transcript...",
            })

            # Run transcript extraction (yt-dlp / ČT / Whisper) in a worker thread so subprocess logs stream live via SSE
            extract_q = queue.Queue()

            def _on_extract_log(ev):
                if isinstance(ev, dict):
                    extract_q.put(("log", ev))
                elif ev:
                    extract_q.put(("log", {"message": str(ev), "level": "INFO", "stage": "extract"}))

            def _extract_worker():
                try:
                    res = _extract_transcript_with_logs(req, log_cb=_on_extract_log)
                    extract_q.put(("result", res))
                except BaseException as exc:
                    extract_q.put(("error", exc))

            worker = threading.Thread(target=_extract_worker, daemon=True)
            worker.start()

            t_res = None
            last_yield_ts = time.monotonic()
            while True:
                try:
                    kind, payload = extract_q.get(timeout=0.4)
                except queue.Empty:
                    if time.monotonic() - last_yield_ts >= 5.0:
                        yield ": keepalive\n\n"
                        last_yield_ts = time.monotonic()
                    continue
                if kind == "log":
                    yield _sse_event("log", payload)
                    last_yield_ts = time.monotonic()
                elif kind == "result":
                    t_res = payload
                    break
                elif kind == "error":
                    raise payload

            meta = t_res["meta"]
            video_id = meta["id"]
            audio_file = t_res.get("audio_file") or (meta.get("audio_file") if isinstance(meta, dict) else None)

            if req["transcript_only"]:
                text = t_res["transcript"]
                if text:
                    yield _sse_event("delta", {"text": text})
                yield _sse_event("done", {
                    "video_id": video_id,
                    "meta": meta,
                    "transcript_file": t_res["transcript_file"],
                    "audio_file": audio_file,
                    "transcript_cached": t_res["cached"],
                    "summary": text,
                    "provider": "archive",
                    "model": meta.get("method", "transcript"),
                    "provider_used": "archive",
                    "model_used": meta.get("method", "transcript"),
                    "shorter_version": SHORTER_VERSION,
                    "router_version": llm_router.ROUTER_VERSION,
                    "cached": t_res["cached"],
                    "fallback_notes": [],
                })
                return

            resolved = _resolve_prompt_and_archive(req, t_res)
            cached_path = resolved["cached_path"]

            if req["is_followup"]:
                followup_messages = _build_followup_messages(req, t_res, resolved)
                start_msg = (
                    f"[Shorter] Follow-up start (/summary-stream): turns={len(followup_messages)}, "
                    f"route/chain='{_format_route_label(req['target'], chain=req['chain'], model=req['model'])}', "
                    f"thinking='{_format_thinking_mode(req['thinking'])}', "
                    f"transcript={len(t_res.get('transcript') or '')} chars"
                )
                log_server_event(start_msg)
                yield _sse_event("log", {"message": start_msg, "stage": "ai"})
                stream_kwargs = {
                    "target": req["target"],
                    "model": req["model"],
                    "chain": req["chain"],
                    "allow_fallback": not bool(req["enabled_tools"]),
                    "allow_paid": req["allow_paid"],
                    "messages": followup_messages,
                    "tools": req["enabled_tools"] or None,
                    "ai_host": req["ai_host"],
                    "ollama_num_ctx": req["ollama_num_ctx"],
                }
                if req["thinking"] is not None:
                    stream_kwargs["thinking"] = req["thinking"]

                progress_logger = llm_router.StreamProgressLogger()
                suppress_token = llm_router._SUPPRESS_ROUTER_STREAM_LOG.set(True)
                try:
                    for ev in llm_router.generate_stream("", **stream_kwargs):
                        progress_logger.handle_event(ev)
                        for msg in progress_logger.drain_messages():
                            yield _sse_event("log", {"message": msg, "stage": "ai"})
                        ev_type = ev.get("type")
                        if ev_type == "status":
                            yield _sse_event("status", {
                                "stage": ev.get("stage", "windup"),
                                "provider": ev.get("provider", ""),
                                "model": ev.get("model", ""),
                                "message": ev.get("message", ""),
                            })
                        elif ev_type == "delta":
                            yield _sse_event("delta", {"text": ev.get("text", "")})
                        elif ev_type == "done":
                            log_server_event(
                                f"[Shorter] Follow-up completed via {_format_winner_label(ev)} "
                                f"({len(ev.get('text') or '')} chars)"
                            )
                            yield _sse_event("done", _build_completed_followup_payload(req, t_res, resolved, ev))
                finally:
                    llm_router._SUPPRESS_ROUTER_STREAM_LOG.reset(suppress_token)
                return

            start_msg = (
                f"[Shorter] Request start: prompt='{resolved['prompt_label']}', "
                f"route/chain='{_format_route_label(req['target'], chain=req['chain'], model=req['model'])}', "
                f"thinking='{_format_thinking_mode(req['thinking'])}', "
                f"transcript={len(t_res.get('transcript') or '')} chars"
            )
            log_server_event(start_msg)
            yield _sse_event("log", {"message": start_msg, "stage": "ai"})

            if cached_path is not None and cached_path.exists() and not req["force_refresh"]:
                cached_text = cached_path.read_text(encoding="utf-8")
                cache_msg = f"[Shorter] Cache hit -> {cached_path.name} ({len(cached_text)} chars)"
                log_server_event(cache_msg)
                yield _sse_event("log", {"message": cache_msg, "stage": "cache"})
                if cached_text:
                    yield _sse_event("delta", {"text": cached_text})
                yield _sse_event("done", {
                    "video_id": video_id,
                    "meta": meta,
                    "lang": req["lang"],
                    "transcript_file": t_res["transcript_file"],
                    "audio_file": audio_file,
                    "summary_file": cached_path.name,
                    "summary": cached_text,
                    "provider": "cache",
                    "model": resolved["prompt_label"],
                    "provider_used": "cache",
                    "model_used": resolved["prompt_label"],
                    "tools_used": req["enabled_tools"],
                    "shorter_version": SHORTER_VERSION,
                    "router_version": llm_router.ROUTER_VERSION,
                    "cached": True,
                    "fallback_notes": [],
                })
                return

            stream_kwargs = {
                "target": req["target"],
                "model": req["model"],
                "chain": req["chain"],
                "allow_fallback": not bool(req["enabled_tools"]),
                "allow_paid": req["allow_paid"],
                "tools": req["enabled_tools"] or None,
                "ai_host": req["ai_host"],
                "ollama_num_ctx": req["ollama_num_ctx"],
            }
            if req["thinking"] is not None:
                stream_kwargs["thinking"] = req["thinking"]

            progress_logger = llm_router.StreamProgressLogger()
            suppress_token = llm_router._SUPPRESS_ROUTER_STREAM_LOG.set(True)
            try:
                for ev in llm_router.generate_stream(resolved["full_prompt"], **stream_kwargs):
                    progress_logger.handle_event(ev)
                    for msg in progress_logger.drain_messages():
                        yield _sse_event("log", {"message": msg, "stage": "ai"})
                    ev_type = ev.get("type")
                    if ev_type == "status":
                        yield _sse_event("status", {
                            "stage": ev.get("stage", "windup"),
                            "provider": ev.get("provider", ""),
                            "model": ev.get("model", ""),
                            "message": ev.get("message", ""),
                        })
                    elif ev_type == "delta":
                        yield _sse_event("delta", {"text": ev.get("text", "")})
                    elif ev_type == "done":
                        saved_name = _save_generated_summary(req, resolved, ev)
                        log_server_event(
                            f"[Shorter] Completed via {_format_winner_label(ev)} "
                            f"({len(ev.get('text') or '')} chars) -> saved {saved_name}"
                        )
                        yield _sse_event("done", _build_completed_summary_payload(req, t_res, resolved, ev))
            finally:
                llm_router._SUPPRESS_ROUTER_STREAM_LOG.reset(suppress_token)
        except PermissionError as e:
            log_server_event(f"[Shorter] Blocked (/summary-stream): {e}", level="WARNING")
            yield _sse_event("log", {"message": f"[Shorter] Blocked: {e}", "level": "WARNING", "stage": "error"})
            yield _sse_event("error", {"error": str(e), "paid_blocked": True, "status": 403})
        except Exception as e:
            log_server_event(f"[Shorter] Failed (/summary-stream): {e}\n{traceback.format_exc()}", level="ERROR")
            yield _sse_event("log", {"message": f"[Shorter] Error: {e}", "level": "ERROR", "stage": "error"})
            yield _sse_event("error", {"error": str(e), "status": 500})

    resp = Response(stream_with_context(_event_stream()), mimetype="text/event-stream")
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    resp.headers["X-Accel-Buffering"] = "no"
    return resp


@app.route("/archive", methods=["GET"])
@app.route("/archive/", methods=["GET"])
def archive_index():
    if ARCHIVE_DIR == transcript_manager.ARCHIVE_DIR or not (ARCHIVE_DIR / "index.html").exists():
        transcript_manager._save_catalog_and_indexes(transcript_manager._load_catalog())
    resp = send_from_directory(ARCHIVE_DIR, "index.html")
    resp.headers["Content-Type"] = "text/html; charset=utf-8"
    resp.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return resp


@app.route("/archive/files/<path:filename>", methods=["GET"])
@app.route("/archive/<path:filename>", methods=["GET"])
@app.route("/files/<path:filename>", methods=["GET"])
def archive_file(filename):
    resp = send_from_directory(ARCHIVE_DIR, filename)
    lower = filename.lower()
    if lower.endswith((".txt", ".md")):
        resp.headers["Content-Type"] = "text/plain; charset=utf-8"
    elif lower.endswith(".html"):
        resp.headers["Content-Type"] = "text/html; charset=utf-8"
    elif lower.endswith(".m4a"):
        resp.headers["Content-Type"] = "audio/mp4"
    elif lower.endswith(".opus"):
        resp.headers["Content-Type"] = "audio/ogg"
    elif lower.endswith(".webm"):
        resp.headers["Content-Type"] = "audio/webm"
    elif lower.endswith(".mp3"):
        resp.headers["Content-Type"] = "audio/mpeg"
    return resp


if __name__ == "__main__":
    script_ver = get_script_version()
    log_server_event(f"Shorter v{SHORTER_VERSION} | ai-router v{llm_router.ROUTER_VERSION} | UserScript v{script_ver}")
    log_server_event(f"Tampermonkey 1-click update URL: http://127.0.0.1:{SERVER_PORT}/shorter.user.js")
    log_server_event(f"⚡ Shorter Hub running on http://{SERVER_HOST}:{SERVER_PORT}")
    log_server_event(f"📚 Archive page: http://127.0.0.1:{SERVER_PORT}/archive")
    log_server_event(f"📝 Rotating log file: {LOG_FILE}")
    try:
        boot_prov = llm_router.check_providers(force=False)
        log_server_event(
            f"🔌 Providers ready ({boot_prov.get('cache_status', 'live')}"
            f"{', refreshing online in background...' if boot_prov.get('refreshing') else ''})"
        )
    except Exception as e:
        log_server_event(f"⚠️ Initial provider warm-up skipped: {e}", level="WARNING")
    app.run(host=SERVER_HOST, port=SERVER_PORT, debug=False, threaded=True)
