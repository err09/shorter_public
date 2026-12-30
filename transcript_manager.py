from contextlib import contextmanager
import gc
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
import requests
from youtube_transcript_api import YouTubeTranscriptApi

from config import (
    ARCHIVE_DIR,
    COOKIES_FILE,
    SHORTER_VERSION,
    TMP_DIR,
    CATALOG_FILE,
    INDEX_HTML,
    INDEX_MD,
    WHISPER_MODEL,
    WHISPER_MULTILINGUAL,
    log_server_event,
)

_ORIG_SUBPROCESS_RUN = subprocess.run
_EXTRACT_STATE = threading.local()
_PROGRESS_SINK = threading.local()
YT_DLP_FALLBACK_PLAYER_CLIENTS = "youtube:player_client=tv_embedded,mweb,android_vr"
_YT_BOT_OR_429_RE = re.compile(
    r"sign in to confirm|\bbot\b|too many requests|\b429\b|ipblocked|requestblocked|blocking requests",
    re.IGNORECASE,
)
_AUDIO_EXTENSIONS = (".m4a", ".webm", ".opus", ".mp3", ".ogg", ".wav", ".flac", ".aac", ".mp4")
_PROGRESS_LINE_RE = re.compile(
    r"(?:\[download\]\s+\d+(?:\.\d+)?%|\bsize=\s*\d+|\btime=\d{2}:\d{2}:\d{2})",
    re.IGNORECASE,
)

_WHISPER_INSTANCE = None
_WHISPER_LOADED_MODEL = None
WHISPER_PRESETS = [
    {"id": "small", "label": "small — Fast & light (~500 MB, laptop friendly)"},
    {"id": "medium", "label": "medium — Balanced (~1.5 GB)"},
    {"id": "large-v3-turbo", "label": "large-v3-turbo — High accuracy (UK/RU/CS/tough audio, ~1.6 GB)"},
]
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"


@contextmanager
def _progress_context(log_cb):
    prev = getattr(_PROGRESS_SINK, "cb", None)
    _PROGRESS_SINK.cb = log_cb
    try:
        yield
    finally:
        _PROGRESS_SINK.cb = prev


def _emit_progress(msg, level="INFO", stage="log"):
    """Log to rotating file + flushed stdout, and forward to any active SSE progress callback."""
    text = str(msg or "").rstrip()
    if not text:
        return
    log_server_event(text, level=level)
    cb = getattr(_PROGRESS_SINK, "cb", None)
    if callable(cb):
        try:
            cb({"message": text, "level": level, "stage": stage})
        except Exception:
            pass


def _format_file_size(num_bytes):
    try:
        size = float(num_bytes)
    except (TypeError, ValueError):
        return "?"
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{int(size)} B"


def _find_archived_audio(safe_id, archive_dir=None):
    """Find a previously archived audio file for safe_id (skipping partial downloads)."""
    base = archive_dir or ARCHIVE_DIR
    if not base or not base.exists() or not safe_id:
        return None
    candidates = []
    for p in base.glob(f"{safe_id}_audio.*"):
        try:
            if not p.is_file():
                continue
            ext = p.suffix.lower()
            if ext in (".part", ".ytdl", ".tmp", ".txt", ".json"):
                continue
            st = p.stat()
            if st.st_size <= 1024:
                continue
            ext_rank = _AUDIO_EXTENSIONS.index(ext) if ext in _AUDIO_EXTENSIONS else len(_AUDIO_EXTENSIONS)
            candidates.append((ext_rank, -st.st_mtime, p))
        except OSError:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    return candidates[0][2]


def _run_subprocess_streaming(cmd, *, timeout=60, env=None, prefix=""):
    """Run a subprocess, streaming combined stdout/stderr lines live to console and SSE progress callback.

    Falls back to ``subprocess.run`` automatically when ``subprocess.run`` is monkeypatched in unit tests.
    Returns ``(returncode, stdout_or_combined, stderr)``.
    """
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
        out_text = res.stdout or ""
        err_text = res.stderr or ""
        for raw_stream in (err_text, out_text):
            for raw_line in raw_stream.replace("\r", "\n").splitlines():
                clean = raw_line.strip()
                if clean:
                    _emit_progress(f"{prefix}{clean}")
        return res.returncode, out_text, err_text

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        env=env,
    )
    timed_out = {"flag": False}

    def _on_timeout():
        timed_out["flag"] = True
        try:
            proc.kill()
        except Exception:
            pass

    timer = threading.Timer(timeout, _on_timeout) if timeout else None
    if timer is not None:
        timer.daemon = True
        timer.start()

    collected = []
    last_progress_emit = 0.0
    buf = []

    def _flush_line(raw_line):
        nonlocal last_progress_emit
        clean = raw_line.strip()
        if not clean:
            return
        collected.append(clean)
        if len(collected) > 500:
            del collected[:100]
        is_prog = bool(_PROGRESS_LINE_RE.search(clean))
        now = time.monotonic()
        if is_prog and "100%" not in clean and (now - last_progress_emit) < 0.6:
            return
        if is_prog:
            last_progress_emit = now
        _emit_progress(f"{prefix}{clean}")

    try:
        stream = proc.stdout
        if stream is not None:
            while True:
                ch = stream.read(1)
                if ch == "":
                    break
                if ch in ("\n", "\r"):
                    if buf:
                        _flush_line("".join(buf))
                        buf.clear()
                else:
                    buf.append(ch)
            if buf:
                _flush_line("".join(buf))
                buf.clear()
        rc = proc.wait()
    finally:
        if timer is not None:
            timer.cancel()
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass

    if timed_out["flag"]:
        raise subprocess.TimeoutExpired(cmd, timeout, output="\n".join(collected))
    return rc, "\n".join(collected), ""


def get_whisper_options():
    models = [dict(p) for p in WHISPER_PRESETS]
    default_model = (WHISPER_MODEL or "small").strip()
    if default_model and not any(m["id"] == default_model for m in models):
        models.insert(0, {"id": default_model, "label": f"{default_model} — Configured in .env"})
    return {
        "default_model": default_model or "small",
        "default_multilingual": bool(WHISPER_MULTILINGUAL),
        "models": models,
    }


def _env_with_deno():
    env = os.environ.copy()
    deno_bin = str(Path.home() / ".deno" / "bin")
    path_val = env.get("PATH", "")
    if deno_bin not in path_val.split(os.pathsep):
        env["PATH"] = f"{deno_bin}{os.pathsep}{path_val}" if path_val else deno_bin
    return env


def _yt_dlp_cookie_args():
    try:
        if COOKIES_FILE and Path(COOKIES_FILE).is_file():
            return ["--cookies", str(COOKIES_FILE)]
    except Exception:
        pass
    return []


def _yt_dlp_cmd(*args):
    return [sys.executable, "-m", "yt_dlp", *_yt_dlp_cookie_args(), *args]


def _is_youtube_bot_or_429_error(text):
    return bool(text and _YT_BOT_OR_429_RE.search(str(text)))


def extract_youtube_id(url_or_id):
    if re.fullmatch(r"[0-9A-Za-z_-]{11}", url_or_id.strip()):
        return url_or_id.strip()
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([0-9A-Za-z_-]{11})", url_or_id)
    return m.group(1) if m else None


def normalize_url(url_or_id):
    s = url_or_id.strip()
    if s.startswith("http://") or s.startswith("https://"):
        return s
    yt_id = extract_youtube_id(s)
    if yt_id:
        return f"https://www.youtube.com/watch?v={yt_id}"
    return s


def _format_duration(seconds):
    if not seconds:
        return "?"
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _clean_cue_text(text):
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    parts = []
    for part in text.splitlines():
        part = re.sub(r"\s+", " ", part).strip()
        if part and (not parts or parts[-1] != part):
            parts.append(part)
    return " ".join(parts)


def _extract_json_subtitle_lines(data):
    raw_texts = []

    def _from_item(item):
        if isinstance(item, str):
            raw_texts.append(item)
        elif isinstance(item, dict):
            # YouTube json3 event format: {"segs": [{"utf8": "..."}]}
            segs = item.get("segs")
            if isinstance(segs, list):
                seg_text = "".join(
                    s.get("utf8", "") for s in segs if isinstance(s, dict) and isinstance(s.get("utf8"), str)
                )
                if seg_text.strip():
                    raw_texts.append(seg_text)
                return
            for key in ("text", "content", "body", "caption", "utf8"):
                val = item.get(key)
                if isinstance(val, str):
                    raw_texts.append(val)
                    return

    if isinstance(data, dict):
        matched_container = False
        for key in ("subtitles", "cues", "captions", "events", "items", "lines", "segments"):
            val = data.get(key)
            if isinstance(val, list):
                matched_container = True
                for item in val:
                    _from_item(item)
                break
        if not matched_container:
            direct = None
            for key in ("text", "content", "body", "caption"):
                if isinstance(data.get(key), str):
                    direct = data[key]
                    break
            if direct is not None:
                raw_texts.extend(direct.splitlines())
            else:
                def _walk(node):
                    if isinstance(node, dict):
                        for k, v in node.items():
                            if k in ("text", "content", "body", "caption", "utf8") and isinstance(v, str):
                                raw_texts.append(v)
                            elif isinstance(v, (dict, list)):
                                _walk(v)
                    elif isinstance(node, list):
                        for el in node:
                            _walk(el)
                _walk(data)
    elif isinstance(data, list):
        for item in data:
            _from_item(item)

    lines = []
    for t in raw_texts:
        cleaned = _clean_cue_text(t)
        if cleaned and (not lines or lines[-1] != cleaned):
            lines.append(cleaned)
    return lines


def _parse_vtt_or_srt_text(raw):
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            data = json.loads(stripped)
        except (ValueError, json.JSONDecodeError):
            data = None
        if data is not None:
            return "\n".join(_extract_json_subtitle_lines(data))

    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith(("WEBVTT", "Kind:", "Language:", "NOTE", "STYLE")):
            continue
        if re.fullmatch(r"\d+", line):
            continue
        if "-->" in line:
            continue
        line = re.sub(r"<[^>]+>", "", line)
        line = html.unescape(line).strip()
        if line and (not lines or lines[-1] != line):
            lines.append(line)
    return "\n".join(lines)


def _decode_http_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1250", errors="replace")


def _response_text_utf8(resp) -> str:
    raw = getattr(resp, "content", None)
    if isinstance(raw, (bytes, bytearray)):
        return _decode_http_bytes(bytes(raw))
    return resp.text or ""


def _parse_vtt_or_srt(path):
    return _parse_vtt_or_srt_text(_decode_http_bytes(path.read_bytes()))


# ==================== ČESKÁ TELEVIZE DIRECT EXTRACTOR ====================

def _is_ceskatelevize(url):
    return "ceskatelevize.cz" in url.lower()


def _extract_ct_idec_from_url(url):
    if not url:
        return None
    nums = re.findall(r"/(\d{13,17})(?:/|$|\?)", url)
    return nums[-1] if nums else None


def _extract_ct_page_info(url):
    idec = _extract_ct_idec_from_url(url)
    title = None
    # Fetch page HTML for clean title (and fallback IDEC if not in URL)
    try:
        r = requests.get(url, timeout=15, headers={"User-Agent": BROWSER_UA})
        if r.ok:
            page_text = _response_text_utf8(r)
            og = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', page_text)
            tt = re.search(r"<title>([^<]+)</title>", page_text)
            raw_title = (og.group(1) if og else (tt.group(1) if tt else ""))
            if raw_title:
                title = html.unescape(raw_title).replace(" — Česká televize", "").replace(" - iVysílání", "").strip()
            if not idec:
                for pat in (r'"idec"\s*:\s*"(\d{13,17})"', r'"episodeId"\s*:\s*"(\d{13,17})"', r'media/external/(\d{13,17})'):
                    m = re.search(pat, page_text)
                    if m:
                        idec = m.group(1)
                        break
    except Exception as e:
        _emit_progress(f"[CT] Page fetch note: {e}")
    return idec, title


def _subtitle_url_priority(url):
    path = url.split("?", 1)[0].split("#", 1)[0].lower()
    if path.endswith(".vtt") or ".vtt" in path:
        return 0
    if path.endswith(".srt") or ".srt" in path:
        return 1
    if path.endswith(".json") or ".json" in path:
        return 3
    return 2


def _find_vtt_urls(obj):
    urls = []

    def _collect(node):
        if isinstance(node, dict):
            u = node.get("url")
            if isinstance(u, str) and (".vtt" in u.lower() or ".srt" in u.lower() or "subtitle" in u.lower()):
                if u not in urls:
                    urls.append(u)
            for v in node.values():
                _collect(v)
        elif isinstance(node, list):
            for item in node:
                _collect(item)

    _collect(obj)
    return sorted(urls, key=_subtitle_url_priority)


def _try_ceskatelevize(url, idec, whisper_model=None, whisper_multilingual=None):
    _emit_progress(f"[CT] Querying Česká televize API directly for IDEC={idec}...")
    uid = str(uuid.uuid4())
    headers = {
        "User-Agent": BROWSER_UA,
        "Origin": "https://www.ceskatelevize.cz",
        "Referer": "https://www.ceskatelevize.cz/",
    }

    stream_url_non_drm = None
    vtt_urls = []
    api_title = None
    api_duration = None

    for drm, stype in (("false", "hls"), ("false", "dash"), ("true", "dash")):
        api_url = (
            f"https://api.ceskatelevize.cz/video/v1/playlist-vod/v1/stream-data/media/external/{idec}"
            f"?canPlayDrm={drm}&quality=web&streamType={stype}"
            f"&sessionId={uid}&deviceId={uid}&origin=ivysilani&client=ivysilaniweb&clientVersion=0.11.1"
        )
        try:
            r = requests.get(api_url, headers=headers, timeout=15)
            data = r.json()
            if not api_title:
                api_title = data.get("title") or data.get("name")
            if not api_duration:
                api_duration = data.get("duration")

            streams = data.get("streams") or []
            if streams:
                found_vtts = _find_vtt_urls(streams)
                for u in found_vtts:
                    if u not in vtt_urls:
                        vtt_urls.append(u)
                if drm == "false" and not stream_url_non_drm:
                    for st in streams:
                        if isinstance(st, dict) and st.get("url"):
                            stream_url_non_drm = st["url"]
                            break
                if any(_subtitle_url_priority(u) <= 1 for u in vtt_urls):
                    break  # Found preferred VTT/SRT subtitles, no need for further API calls!
        except Exception as e:
            _emit_progress(f"[CT] API attempt ({drm}/{stype}) error: {e}")

    # 1. Try downloading official subtitles directly (preferring .vtt/.srt over .json)
    vtt_urls.sort(key=_subtitle_url_priority)
    for sub_url in vtt_urls:
        try:
            _emit_progress(f"[CT] Downloading official captions: {sub_url}")
            vr = requests.get(sub_url, headers=headers, timeout=20)
            if vr.ok:
                raw_text = _response_text_utf8(vr)
                if len(raw_text) > 40:
                    parsed = _parse_vtt_or_srt_text(raw_text)
                    if len(parsed) > 40:
                        fmt = "json" if raw_text.lstrip().startswith(("{", "[")) else (
                            "srt" if _subtitle_url_priority(sub_url) == 1 else "vtt"
                        )
                        _emit_progress(f"[CT] Extracted {len(parsed)} chars from ČT {fmt.upper()} captions!")
                        return parsed, f"ct-api ({fmt})", api_title, api_duration
        except Exception as e:
            _emit_progress(f"[CT] Caption download failed: {e}")

    # 2. Fallback: transcribe non-DRM HLS/DASH audio locally with Whisper
    if stream_url_non_drm:
        _emit_progress("[CT] No VTT subtitles found; falling back to local Whisper on non-DRM stream...")
        text, method = _try_whisper_audio(
            stream_url_non_drm,
            f"ct_{idec}",
            whisper_model=whisper_model,
            whisper_multilingual=whisper_multilingual,
        )
        if text:
            return text, method, api_title, api_duration

    return None, None, api_title, api_duration


# ==================== YOUTUBE & GENERIC EXTRACTORS ====================

def fetch_metadata(url):
    if _is_ceskatelevize(url):
        idec, page_title = _extract_ct_page_info(url)
        safe_id = f"ct_{idec}" if idec else ("ct_" + hashlib.md5(url.encode()).hexdigest()[:10])
        return {
            "id": safe_id,
            "ct_idec": idec,
            "title": page_title or safe_id,
            "channel": "Česká televize",
            "url": url,
            "duration": "?",
            "site": "CeskaTelevize",
        }

    yt_id = extract_youtube_id(url)
    fallback_id = yt_id or ("vid_" + hashlib.md5(url.encode()).hexdigest()[:10])
    meta = {
        "id": fallback_id,
        "title": fallback_id,
        "channel": "Unknown",
        "url": url,
        "duration": "?",
        "site": "YouTube" if yt_id else "Web",
    }
    _emit_progress(f"[META] Fetching metadata via yt-dlp for {fallback_id}...")
    try:
        res = subprocess.run(
            _yt_dlp_cmd("--dump-single-json", "--no-playlist", "--skip-download", "--no-warnings", url),
            capture_output=True,
            text=True,
            timeout=30,
            env=_env_with_deno(),
        )
        if res.returncode == 0 and res.stdout.strip():
            info = json.loads(res.stdout)
            raw_id = info.get("id") or fallback_id
            safe_id = re.sub(r"[^0-9A-Za-z_-]", "_", str(raw_id))[:48]
            meta.update({
                "id": safe_id,
                "title": info.get("title") or meta["title"],
                "channel": info.get("channel") or info.get("uploader") or info.get("series") or "Unknown",
                "url": info.get("webpage_url") or url,
                "duration": _format_duration(info.get("duration")),
                "site": info.get("extractor_key") or meta["site"],
            })
            _emit_progress(f"[META] {meta['title']} ({meta['duration']}, {meta['channel']})")
        elif res.stderr and res.stderr.strip():
            tail = res.stderr.strip().splitlines()[-1][:200]
            _emit_progress(f"[META] yt-dlp metadata skipped (rc={res.returncode}: {tail})")
    except Exception as e:
        _emit_progress(f"[META] yt-dlp metadata fallback ({e})")
    return meta


def _try_youtube_transcript_api(video_id):
    _EXTRACT_STATE.yt_api_blocked = False
    try:
        _emit_progress(f"[SUBS] Trying YouTubeTranscriptApi for {video_id}...")
        ytt = YouTubeTranscriptApi()
        t_list = ytt.list(video_id)
        try:
            track = t_list.find_transcript(["cs", "en", "sk", "uk", "de", "ru", "pl", "es", "fr"])
        except Exception:
            track = next(iter(t_list))
        fetched = track.fetch()
        lines = [snip.text.strip() for snip in fetched if snip.text and snip.text.strip()]
        if lines:
            _emit_progress(f"[SUBS] Extracted {len(lines)} lines via YouTubeTranscriptApi ({track.language_code})")
            return "\n".join(lines), f"yt-api ({track.language_code})"
    except Exception as e:
        err_str = f"{type(e).__name__}: {e}"
        if _is_youtube_bot_or_429_error(err_str):
            _EXTRACT_STATE.yt_api_blocked = True
        _emit_progress(f"[SUBS] YouTubeTranscriptApi skipped: {e}")
    return None, None


def _try_yt_dlp_subs(url, safe_id):
    _EXTRACT_STATE.yt_dlp_blocked = False
    _emit_progress(f"[SUBS] Trying yt-dlp subtitles for {url}...")
    out_tpl = str(TMP_DIR / f"{safe_id}.%(ext)s")

    def _attempt(extra_args=None, tag=""):
        for old in TMP_DIR.glob(f"{safe_id}.*"):
            old.unlink(missing_ok=True)
        cmd_args = [
            "--skip-download",
            "--no-playlist",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs", "cs,en,sk,uk,de,ru,all,-live_chat",
            "--sub-format", "vtt/srt/best",
        ]
        if extra_args:
            cmd_args.extend(extra_args)
        cmd_args.extend(["-o", out_tpl, url])

        rc, out_text, err_text = _run_subprocess_streaming(
            _yt_dlp_cmd(*cmd_args),
            timeout=60,
            env=_env_with_deno(),
            prefix="[yt-dlp] ",
        )
        sub_files = sorted(
            [p for p in TMP_DIR.glob(f"{safe_id}.*") if p.suffix.lower() in (".vtt", ".srt")],
            key=lambda p: (0 if ".cs." in p.name else (1 if ".en." in p.name else 2), p.name),
        )
        if sub_files:
            chosen = sub_files[0]
            text = _parse_vtt_or_srt(chosen)
            for p in TMP_DIR.glob(f"{safe_id}.*"):
                p.unlink(missing_ok=True)
            if len(text) > 40:
                suffix_tag = f" {tag}" if tag else ""
                _emit_progress(f"[SUBS] Extracted via yt-dlp subs{suffix_tag} ({chosen.name})")
                return text, f"yt-dlp-subs ({chosen.suffix})", ""
        raw_err = (err_text + "\n" + out_text).strip()
        err_detail = raw_err.splitlines()
        tail = " | ".join(err_detail[-2:])[:240] if err_detail else "no output"
        _emit_progress(f"[SUBS] yt-dlp found no subtitles{(' ' + tag) if tag else ''} (rc={rc}: {tail})")
        return None, None, raw_err

    try:
        text, method, raw_err = _attempt()
        if text:
            return text, method

        if _is_youtube_bot_or_429_error(raw_err):
            _EXTRACT_STATE.yt_dlp_blocked = True
            _emit_progress(
                "[SUBS] yt-dlp hit YouTube bot check / HTTP 429; "
                f"retrying with fallback player clients ({YT_DLP_FALLBACK_PLAYER_CLIENTS})..."
            )
            text2, method2, raw_err2 = _attempt(
                extra_args=["--extractor-args", YT_DLP_FALLBACK_PLAYER_CLIENTS],
                tag="[fallback-clients]",
            )
            if text2:
                _EXTRACT_STATE.yt_dlp_blocked = False
                return text2, method2
            if _is_youtube_bot_or_429_error(raw_err2):
                _EXTRACT_STATE.yt_dlp_blocked = True
    except Exception as e:
        if _is_youtube_bot_or_429_error(str(e)):
            _EXTRACT_STATE.yt_dlp_blocked = True
        _emit_progress(f"[SUBS] yt-dlp subs failed: {e}")
    return None, None


def _get_whisper(model_name=None):
    global _WHISPER_INSTANCE, _WHISPER_LOADED_MODEL
    chosen_model = (model_name or WHISPER_MODEL or "small").strip()
    if _WHISPER_INSTANCE is None or _WHISPER_LOADED_MODEL != chosen_model:
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            pip_hint = (
                r".venv\Scripts\pip.exe install faster-whisper"
                if os.name == "nt"
                else ".venv/bin/pip install faster-whisper"
            )
            raise RuntimeError(
                "faster-whisper is not installed in this Python environment. "
                f"Install it with: {pip_hint}"
            ) from e
        if _WHISPER_INSTANCE is not None and _WHISPER_LOADED_MODEL != chosen_model:
            _emit_progress(f"[WHISPER] Switching local model {_WHISPER_LOADED_MODEL!r} -> {chosen_model!r} (freeing previous model)...")
            _WHISPER_INSTANCE = None
            _WHISPER_LOADED_MODEL = None
            gc.collect()
        _emit_progress(f"[WHISPER] Loading local faster-whisper '{chosen_model}' (CPU int8; first run downloads weights)...")
        _WHISPER_INSTANCE = WhisperModel(chosen_model, device="cpu", compute_type="int8")
        _WHISPER_LOADED_MODEL = chosen_model
        _emit_progress(f"[WHISPER] Model '{chosen_model}' ready.")
    else:
        _emit_progress(f"[WHISPER] Using loaded faster-whisper model '{chosen_model}'.")
    return _WHISPER_INSTANCE


def _decode_audio_for_whisper(audio_path, sampling_rate=16000):
    """Decode audio to a 16kHz mono float32 numpy array, avoiding PyAV 16+ metadata_errors incompatibility."""
    import numpy as np

    # 1. Fast path via ffmpeg (independent of PyAV version)
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-threads", "0",
                "-i", str(audio_path),
                "-f", "s16le", "-ac", "1", "-acodec", "pcm_s16le",
                "-ar", str(sampling_rate),
                "-",
            ],
            capture_output=True,
            timeout=300,
        )
        if proc.returncode == 0 and proc.stdout:
            return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    except FileNotFoundError:
        pass

    # 2. Fallback via PyAV without the removed `metadata_errors` kwarg
    import av

    resampler = av.audio.resampler.AudioResampler(
        format="s16",
        layout="mono",
        rate=sampling_rate,
    )
    chunks = []
    with av.open(str(audio_path), mode="r") as container:
        for frame in container.decode(audio=0):
            for resampled in resampler.resample(frame):
                chunks.append(resampled.to_ndarray().reshape(-1))
        for resampled in resampler.resample(None):
            chunks.append(resampled.to_ndarray().reshape(-1))
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def _try_whisper_audio(url, safe_id, whisper_model=None, whisper_multilingual=None):
    chosen_model = (whisper_model or WHISPER_MODEL or "small").strip()
    use_multilingual = bool(WHISPER_MULTILINGUAL if whisper_multilingual is None else whisper_multilingual)
    audio_path = _find_archived_audio(safe_id)
    try:
        if audio_path is not None:
            _emit_progress(
                f"[WHISPER] Reusing archived audio: {audio_path.name} "
                f"({_format_file_size(audio_path.stat().st_size)}) — skipping download."
            )
        else:
            _emit_progress(f"[WHISPER] Downloading audio for local transcription: {url}...")
            for old in TMP_DIR.glob(f"{safe_id}_audio.*"):
                old.unlink(missing_ok=True)
            out_tpl = str(TMP_DIR / f"{safe_id}_audio.%(ext)s")
            rc, out_text, err_text = _run_subprocess_streaming(
                _yt_dlp_cmd(
                    "--newline",
                    "--no-playlist",
                    "-f", "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
                    "-o", out_tpl,
                    url,
                ),
                timeout=300,
                env=_env_with_deno(),
                prefix="[yt-dlp] ",
            )
            audio_files = [
                p for p in TMP_DIR.glob(f"{safe_id}_audio.*")
                if p.suffix.lower() not in (".part", ".ytdl") and p.stat().st_size > 1024
            ]
            if audio_files:
                audio_path = audio_files[0]
            else:
                stderr_clean = err_text.strip()
                stdout_clean = out_text.strip()
                detail = stderr_clean[:240] if stderr_clean else (stdout_clean[-240:] if stdout_clean else "no output")
                is_yt_page = "youtube.com" in url.lower() or "youtu.be" in url.lower()
                if is_yt_page:
                    _emit_progress(
                        f"[WHISPER] yt-dlp audio failed (rc={rc}: {detail}); skipping raw ffmpeg for YouTube HTML URL.",
                        level="WARNING",
                    )
                else:
                    # Direct ffmpeg fallback (great for raw HLS .m3u8 / DASH .mpd stream URLs)
                    _emit_progress(f"[WHISPER] yt-dlp audio failed (rc={rc}: {detail}), trying direct ffmpeg...")
                    mp3_path = TMP_DIR / f"{safe_id}_audio.mp3"
                    try:
                        ff_rc, ff_out, ff_err = _run_subprocess_streaming(
                            ["ffmpeg", "-y", "-i", url, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(mp3_path)],
                            timeout=300,
                            prefix="[ffmpeg] ",
                        )
                        if ff_rc == 0 and mp3_path.exists() and mp3_path.stat().st_size > 1024:
                            audio_path = mp3_path
                        else:
                            ff_raw = (ff_err or ff_out or "").strip()
                            ff_tail = (ff_raw.splitlines() or ["no stderr"])[-1][:200]
                            _emit_progress(f"[WHISPER] direct ffmpeg failed (rc={ff_rc}: {ff_tail})", level="WARNING")
                    except FileNotFoundError:
                        _emit_progress("[WHISPER] ffmpeg is not installed or not on PATH.", level="WARNING")

            if not audio_path:
                return None, None

            # Archive downloaded audio for local listening & future reuse
            ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
            archived_dest = ARCHIVE_DIR / audio_path.name
            if audio_path.resolve() != archived_dest.resolve():
                shutil.move(str(audio_path), str(archived_dest))
                audio_path = archived_dest
            for leftover in TMP_DIR.glob(f"{safe_id}_audio.*"):
                if leftover.resolve() != audio_path.resolve():
                    leftover.unlink(missing_ok=True)
            _emit_progress(
                f"[WHISPER] Saved audio to archive: {audio_path.name} "
                f"({_format_file_size(audio_path.stat().st_size)})"
            )

        model = _get_whisper(chosen_model)
        mode_tag = "multilingual per-segment" if use_multilingual else "single-language fast"
        _emit_progress(f"[WHISPER] Transcribing {audio_path.name} locally ({chosen_model}, {mode_tag})...")
        transcribe_kwargs = {"vad_filter": True}
        if use_multilingual:
            transcribe_kwargs["multilingual"] = True
        try:
            segments, info = model.transcribe(str(audio_path), **transcribe_kwargs)
        except TypeError as e:
            if "metadata_errors" not in str(e):
                raise
            _emit_progress("[WHISPER] PyAV metadata_errors incompatibility detected; decoding audio with compat loader...")
            sr = getattr(getattr(model, "feature_extractor", None), "sampling_rate", 16000)
            audio_arr = _decode_audio_for_whisper(audio_path, sampling_rate=sr)
            segments, info = model.transcribe(audio_arr, **transcribe_kwargs)

        lang = getattr(info, "language", "auto")
        lang_prob = getattr(info, "language_probability", None)
        total_dur = getattr(info, "duration", None)
        info_parts = [f"language={lang}"]
        if isinstance(lang_prob, (int, float)) and lang_prob > 0:
            info_parts.append(f"prob={lang_prob:.0%}")
        if isinstance(total_dur, (int, float)) and total_dur > 0:
            info_parts.append(f"duration={_format_duration(total_dur)}")
        _emit_progress(f"[WHISPER] Starting speech recognition ({', '.join(info_parts)})...")

        lines = []
        last_seg_emit = 0.0
        for seg in segments:
            seg_text = (getattr(seg, "text", "") or "").strip()
            if not seg_text:
                continue
            lines.append(seg_text)
            now = time.monotonic()
            if len(lines) == 1 or len(lines) % 10 == 0 or (now - last_seg_emit) >= 2.0:
                last_seg_emit = now
                seg_end = getattr(seg, "end", None)
                snippet = seg_text[:90] + ("…" if len(seg_text) > 90 else "")
                if isinstance(seg_end, (int, float)) and seg_end >= 0:
                    if isinstance(total_dur, (int, float)) and total_dur > 0:
                        pct = min(100, int(round((seg_end / total_dur) * 100)))
                        ts_tag = f"[{_format_duration(seg_end)} / {_format_duration(total_dur)} · {pct}%]"
                    else:
                        ts_tag = f"[{_format_duration(seg_end)}]"
                    _emit_progress(f"[WHISPER] {ts_tag} ({len(lines)} segs) {snippet}")
                else:
                    _emit_progress(f"[WHISPER] ({len(lines)} segs) {snippet}")

        if lines:
            model_short = Path(chosen_model).name if ("/" in chosen_model or "\\" in chosen_model) else chosen_model
            method_suffix = f"{lang}, multi" if use_multilingual else lang
            _emit_progress(f"[WHISPER] Transcribed {len(lines)} segments (model={model_short}, {method_suffix})")
            return "\n".join(lines), f"whisper-{model_short} ({method_suffix})"
        _emit_progress("[WHISPER] Transcription completed but produced 0 speech segments.", level="WARNING")
    except Exception as e:
        _emit_progress(f"[WHISPER] Error: {e}", level="ERROR")
        for old in TMP_DIR.glob(f"{safe_id}_audio.*"):
            if audio_path is None or old.resolve() != audio_path.resolve():
                old.unlink(missing_ok=True)
    return None, None


# ==================== SUMMARY SLUG & ARCHIVE CATALOG / INDEXES ====================

def _clean_slug_segment(raw: str) -> str:
    if not raw:
        return ""
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(raw).strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = re.sub(r"_{2,}", "_", cleaned)
    cleaned = re.sub(r"(?:_-|-_)+", "-", cleaned)
    return cleaned.strip("._-")


def format_model_slug(provider: str, model: str) -> str:
    """Build a filesystem-safe '<provider>_<model>' slug for archived summary filenames."""
    prov_clean = _clean_slug_segment((provider or "").strip().lower())
    raw_model = (model or "").strip()

    # Strip redundant leading namespace/vendor prefixes (e.g. 'google/gemma-3-27b-it:free' -> 'gemma-3-27b-it:free')
    if raw_model:
        stripped_ns = re.sub(r"^(?:[A-Za-z0-9@._-]+/)+", "", raw_model)
        if stripped_ns:
            raw_model = stripped_ns

    model_clean = _clean_slug_segment(raw_model)

    # Avoid redundant provider prefix inside model (e.g. 'gemini' + 'gemini-3.6-flash' -> 'gemini_3.6-flash')
    if prov_clean and model_clean:
        ml = model_clean.lower()
        pl = prov_clean.lower()
        if ml == pl:
            model_clean = ""
        elif ml.startswith(pl + "-") or ml.startswith(pl + "_"):
            remainder = model_clean[len(prov_clean) + 1:].strip("._-")
            if remainder:
                model_clean = remainder

    if prov_clean and model_clean:
        slug = f"{prov_clean}_{model_clean}"
    elif prov_clean:
        slug = prov_clean
    elif model_clean:
        slug = model_clean
    else:
        slug = "unknown"

    slug = re.sub(r"_{2,}", "_", slug).strip("._-")
    if len(slug) > 80:
        slug = slug[:80].rstrip("._-")
    return slug or "unknown"


def build_summary_filename(
    video_id: str,
    lang: str,
    prompt_slug: str,
    provider: str = "",
    model: str = "",
    backend: str = None,
) -> str:
    eff_provider = (
        "ollama"
        if ((provider or "").strip().lower() == "ai_host" and (backend or "").strip().lower() == "ollama")
        else (provider or "")
    )
    model_slug = format_model_slug(eff_provider, model)
    return f"{video_id}_{lang}_{prompt_slug}_{model_slug}_summary.txt"


def _infer_summary_label(video_id: str, filename: str) -> str:
    prefix = f"{video_id}_"
    stem = filename[len(prefix):] if filename.startswith(prefix) else filename
    if stem.endswith("_summary.txt"):
        stem = stem[:-len("_summary.txt")]
    if "_" in stem:
        lang_part, rest = stem.split("_", 1)
        if 2 <= len(lang_part) <= 5 and lang_part.isalpha():
            return f"{lang_part.upper()}:{rest}"
    return stem or filename


def _discover_disk_summaries(catalog, archive_dir):
    """Discover any unregistered *_summary.txt and *_audio.* files on disk for cataloged videos."""
    if not archive_dir or not archive_dir.exists():
        return
    for vid, entry in catalog.items():
        if not isinstance(entry, dict):
            continue
        sums = entry.setdefault("summaries", [])
        known = {s.get("file") for s in sums if isinstance(s, dict)}
        for path in sorted(archive_dir.glob(f"{vid}_*_summary.txt")):
            if path.is_file() and path.name not in known:
                sums.append({
                    "label": _infer_summary_label(vid, path.name),
                    "file": path.name,
                })
                known.add(path.name)
        existing_audio = entry.get("audio_file")
        if not existing_audio or not (archive_dir / existing_audio).is_file():
            found_audio = _find_archived_audio(vid, archive_dir=archive_dir)
            if found_audio is not None:
                entry["audio_file"] = found_audio.name


def _load_catalog():
    if CATALOG_FILE.exists():
        try:
            return json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def _save_catalog_and_indexes(catalog):
    _discover_disk_summaries(catalog, CATALOG_FILE.parent)
    CATALOG_FILE.write_text(json.dumps(catalog, indent=2, ensure_ascii=False), encoding="utf-8")
    entries = sorted(catalog.values(), key=lambda x: x.get("accessed_at", ""), reverse=True)

    md_lines = [
        "# Shorter Transcript Archive\n",
        "| Accessed | Site | Channel | Title | Duration | Method | Files |",
        "|---|---|---|---|---|---|---|",
    ]
    for e in entries:
        t_link = f"[Transcript]({e['transcript_file']})"
        a_link = f" [Audio]({e['audio_file']})" if e.get("audio_file") else ""
        s_links = " ".join(f"[{s['label']}]({s['file']})" for s in e.get("summaries", []))
        title_clean = e["title"].replace("|", "-")
        ch_clean = e["channel"].replace("|", "-")
        md_lines.append(
            f"| {e['accessed_at']} | {e.get('site','')} | {ch_clean} | [{title_clean}]({e['url']}) | {e.get('duration','?')} | {e.get('method','')} | {t_link}{a_link} {s_links} |"
        )
    INDEX_MD.write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    rows_html = []
    for e in entries:
        t_href = f"/archive/files/{html.escape(e['transcript_file'])}"
        audio_badge = (
            f'<a class="pill audio" href="/archive/files/{html.escape(e["audio_file"])}" target="_blank">🔊 Audio</a> '
            if e.get("audio_file")
            else ""
        )
        sum_badges = "".join(
            f'<a class="pill sum" href="/archive/files/{html.escape(s["file"])}" target="_blank">{html.escape(s["label"])}</a> '
            for s in e.get("summaries", [])
        )
        rows_html.append(
            f"<tr>"
            f"<td class='dim'>{html.escape(e['accessed_at'])}</td>"
            f"<td><span class='site'>{html.escape(e.get('site',''))}</span></td>"
            f"<td>{html.escape(e['channel'])}</td>"
            f"<td><a class='title' href='{html.escape(e['url'])}' target='_blank'>{html.escape(e['title'])}</a> "
            f"<span class='dim'>({html.escape(e.get('duration','?'))})</span></td>"
            f"<td class='dim'>{html.escape(e.get('method',''))}</td>"
            f"<td><a class='pill' href='{t_href}' target='_blank'>📄 Transcript</a> {audio_badge}{sum_badges}</td>"
            f"</tr>"
        )

    page = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>⚡ Shorter Transcript Archive ({len(entries)})</title>
<style>
body{{background:#0d0f12;color:#e6e6e6;font-family:system-ui,sans-serif;margin:24px;}}
h1{{margin:0 0 12px;font-size:22px;}}
input{{width:100%;max-width:460px;padding:10px 14px;border-radius:8px;border:1px solid #333;background:#161a20;color:#fff;margin-bottom:16px;font-size:14px;}}
table{{width:100%;border-collapse:collapse;font-size:13px;}}
th,td{{text-align:left;padding:10px 8px;border-bottom:1px solid #222;vertical-align:top;}}
th{{color:#8b949e;font-weight:600;}}
a.title{{color:#58a6ff;text-decoration:none;font-weight:500;}}
a.title:hover{{text-decoration:underline;}}
.dim{{color:#8b949e;white-space:nowrap;}}
.site{{background:#1f2937;color:#93c5fd;padding:2px 7px;border-radius:6px;font-size:11px;}}
.pill{{display:inline-block;background:#1f6feb;color:#fff;padding:3px 8px;border-radius:6px;text-decoration:none;font-size:12px;margin:2px 2px 2px 0;}}
.pill.audio{{background:#8957e5;}}
.pill.sum{{background:#238636;}}
.pill:hover{{opacity:0.85;}}
</style></head><body>
<h1>⚡ Shorter Archive ({len(entries)} videos)</h1>
<input id="q" placeholder="Filter by title, channel, or ID..." oninput="filter()">
<table id="tbl"><thead><tr>
<th>Accessed</th><th>Site</th><th>Channel</th><th>Title</th><th>Source</th><th>Files</th>
</tr></thead><tbody>{''.join(rows_html)}</tbody></table>
<script>
function filter(){{
  const v=document.getElementById('q').value.toLowerCase();
  for(const r of document.querySelectorAll('#tbl tbody tr')){{
    r.style.display=r.textContent.toLowerCase().includes(v)?'':'none';
  }}
}}
</script></body></html>"""
    INDEX_HTML.write_text(page, encoding="utf-8")


def register_summary(video_id, label, filename):
    catalog = _load_catalog()
    if video_id in catalog:
        sums = catalog[video_id].setdefault("summaries", [])
        if not any(s["file"] == filename for s in sums):
            sums.append({"label": label, "file": filename})
            _save_catalog_and_indexes(catalog)


def _find_existing_transcript_file(safe_id):
    for base_dir in (ARCHIVE_DIR, TMP_DIR):
        if not base_dir or not base_dir.exists():
            continue
        direct = base_dir / f"{safe_id}_transcript.txt"
        if direct.exists():
            return direct
        tagged = sorted(base_dir.glob(f"{safe_id}_*_transcript.txt"))
        if tagged:
            return tagged[0]
    return None


def _normalize_client_transcript(client_transcript):
    if not isinstance(client_transcript, dict):
        return None
    raw_text = str(client_transcript.get("text") or "").strip()
    if len(raw_text) < 20:
        return None
    raw_lang = str(client_transcript.get("lang") or "und").strip().lower()
    lang_clean = re.sub(r"[^a-z0-9_-]+", "-", raw_lang).strip("-_")[:16] or "und"
    title = str(client_transcript.get("title") or "").strip()
    channel = str(client_transcript.get("channel") or "").strip()
    raw_dur = client_transcript.get("duration")
    if isinstance(raw_dur, (int, float)) and raw_dur > 0:
        duration = _format_duration(int(raw_dur))
    elif isinstance(raw_dur, str) and raw_dur.strip().isdigit():
        duration = _format_duration(int(raw_dur.strip()))
    elif isinstance(raw_dur, str) and raw_dur.strip():
        duration = raw_dur.strip()
    else:
        duration = "?"
    source = str(client_transcript.get("source") or "browser_cc").strip() or "browser_cc"
    return {
        "text": raw_text,
        "lang": lang_clean,
        "title": title,
        "channel": channel,
        "duration": duration,
        "source": source,
    }


def get_or_extract_transcript(
    url_or_id,
    whisper_model=None,
    whisper_multilingual=None,
    force_retranscribe=False,
    client_transcript=None,
    log_cb=None,
):
    with _progress_context(log_cb):
        return _get_or_extract_transcript_impl(
            url_or_id,
            whisper_model=whisper_model,
            whisper_multilingual=whisper_multilingual,
            force_retranscribe=force_retranscribe,
            client_transcript=client_transcript,
        )


def _get_or_extract_transcript_impl(
    url_or_id,
    whisper_model=None,
    whisper_multilingual=None,
    force_retranscribe=False,
    client_transcript=None,
):
    url = normalize_url(url_or_id)
    yt_id = extract_youtube_id(url)
    catalog = _load_catalog()

    cached_id = yt_id
    if not cached_id:
        raw_id_candidate = str(url_or_id or "").strip()
        if raw_id_candidate in catalog:
            cached_id = raw_id_candidate
        elif _is_ceskatelevize(url):
            ct_idec = _extract_ct_idec_from_url(url)
            if ct_idec:
                cached_id = f"ct_{ct_idec}"
        if not cached_id:
            for cid, centry in catalog.items():
                if isinstance(centry, dict) and centry.get("url") == url:
                    cached_id = cid
                    break
        if not cached_id and re.fullmatch(r"[0-9A-Za-z_-]{4,64}", raw_id_candidate):
            if _find_existing_transcript_file(raw_id_candidate) is not None:
                cached_id = raw_id_candidate

    if cached_id and cached_id in catalog and not force_retranscribe:
        entry = catalog[cached_id]
        t_path = ARCHIVE_DIR / entry["transcript_file"]
        if not t_path.exists():
            t_path = TMP_DIR / entry["transcript_file"]
        if t_path.exists():
            archived_audio = _find_archived_audio(cached_id)
            if archived_audio is not None:
                entry["audio_file"] = archived_audio.name
            entry["accessed_at"] = datetime.now().strftime("%Y-%m-%d %H:%M")
            _save_catalog_and_indexes(catalog)
            _emit_progress(f"[ARCHIVE] Reusing cached transcript: {entry['transcript_file']}")
            return {
                "meta": entry,
                "transcript": t_path.read_text(encoding="utf-8"),
                "transcript_file": entry["transcript_file"],
                "audio_file": entry.get("audio_file"),
                "cached": True,
            }

    # Check if an archived/tmp transcript already exists on disk for this video ID (YouTube, ČT, or generic)
    if cached_id and not force_retranscribe:
        existing_path = _find_existing_transcript_file(cached_id)
        if existing_path is not None:
            text = existing_path.read_text(encoding="utf-8")
            is_ct = _is_ceskatelevize(url) or str(cached_id).startswith("ct_")
            archived_audio = _find_archived_audio(cached_id)
            entry = catalog.get(cached_id, {})
            entry.update({
                "id": cached_id,
                "title": entry.get("title") or cached_id,
                "channel": entry.get("channel") or ("Česká televize" if is_ct else "Unknown"),
                "url": entry.get("url") or url,
                "duration": entry.get("duration") or "?",
                "site": entry.get("site") or ("CeskaTelevize" if is_ct else ("YouTube" if yt_id else "Web")),
                "method": entry.get("method") or "cached",
                "transcript_file": existing_path.name,
                "accessed_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
                "summaries": entry.get("summaries", []),
            })
            if archived_audio is not None:
                entry["audio_file"] = archived_audio.name
            if existing_path.parent == ARCHIVE_DIR:
                catalog[cached_id] = entry
                _save_catalog_and_indexes(catalog)
            _emit_progress(f"[ARCHIVE] Reusing existing transcript file: {existing_path.name}")
            return {
                "meta": entry,
                "transcript": text,
                "transcript_file": existing_path.name,
                "audio_file": entry.get("audio_file"),
                "cached": True,
            }

    # Use browser-extracted CC transcript when provided (avoids server-side YouTube bot/429 blocks)
    norm_client = None if force_retranscribe else _normalize_client_transcript(client_transcript)
    if norm_client is not None:
        safe_id = yt_id or ("vid_" + hashlib.md5(url.encode()).hexdigest()[:10])
        ct_lang = norm_client["lang"]
        ct_text = norm_client["text"]
        t_filename = f"{safe_id}_{ct_lang}_transcript.txt"
        t_path = ARCHIVE_DIR / t_filename
        method = f"{norm_client['source']} ({ct_lang})"
        _emit_progress(
            f"[SUBS] Using browser-extracted YouTube CC transcript ({ct_lang}, {len(ct_text)} chars)"
        )
        meta = {
            "id": safe_id,
            "title": norm_client["title"] or safe_id,
            "channel": norm_client["channel"] or "Unknown",
            "url": url,
            "duration": norm_client["duration"],
            "site": "YouTube" if yt_id else "Web",
        }
        header = (
            f"# {meta['title']}\n"
            f"# Channel: {meta['channel']}\n"
            f"# URL: {meta['url']}\n"
            f"# Extracted: {datetime.now().strftime('%Y-%m-%d %H:%M')} via {method}\n"
            f"{'=' * 60}\n\n"
        )
        full_text = header + ct_text
        t_path.write_text(full_text, encoding="utf-8")

        archived_audio = _find_archived_audio(safe_id)
        entry = catalog.get(safe_id, {})
        entry.update({
            "id": safe_id,
            "title": meta["title"],
            "channel": meta["channel"],
            "url": meta["url"],
            "duration": meta["duration"],
            "site": meta["site"],
            "method": method,
            "transcript_file": t_filename,
            "accessed_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
            "summaries": entry.get("summaries", []),
        })
        if archived_audio is not None:
            entry["audio_file"] = archived_audio.name
        catalog[safe_id] = entry
        _save_catalog_and_indexes(catalog)
        return {
            "meta": entry,
            "transcript": full_text,
            "transcript_file": t_filename,
            "audio_file": entry.get("audio_file"),
            "cached": False,
        }

    meta = fetch_metadata(url)
    safe_id = meta["id"]
    existing_path = None if force_retranscribe else _find_existing_transcript_file(safe_id)
    t_filename = existing_path.name if existing_path is not None else f"{safe_id}_transcript.txt"
    t_path = ARCHIVE_DIR / t_filename

    if t_path.exists() and not force_retranscribe:
        text = t_path.read_text(encoding="utf-8")
        method = catalog.get(safe_id, {}).get("method", "cached")
        cached = True
        _emit_progress(f"[ARCHIVE] Reusing cached transcript: {t_filename}")
    else:
        text, method = (None, None)
        _EXTRACT_STATE.yt_api_blocked = False
        _EXTRACT_STATE.yt_dlp_blocked = False
        yt_bot_blocked_both = False

        if force_retranscribe:
            _emit_progress("[WHISPER] Force re-transcribe enabled; skipping cached captions.")
            text, method = _try_whisper_audio(
                url,
                safe_id,
                whisper_model=whisper_model,
                whisper_multilingual=whisper_multilingual,
            )
        elif _is_ceskatelevize(url) and meta.get("ct_idec"):
            text, method, ct_title, ct_dur = _try_ceskatelevize(
                url,
                meta["ct_idec"],
                whisper_model=whisper_model,
                whisper_multilingual=whisper_multilingual,
            )
            if ct_title and meta["title"] == safe_id:
                meta["title"] = ct_title
            if ct_dur:
                meta["duration"] = _format_duration(ct_dur)
        else:
            if yt_id:
                text, method = _try_youtube_transcript_api(yt_id)
            if not text:
                text, method = _try_yt_dlp_subs(url, safe_id)
            if not text and getattr(_EXTRACT_STATE, "yt_api_blocked", False) and getattr(_EXTRACT_STATE, "yt_dlp_blocked", False):
                yt_bot_blocked_both = True
                _emit_progress(
                    f"[SUBS] YouTube blocked unauthenticated server scraping (bot check / HTTP 429). "
                    f"Update Tampermonkey userscript (v{SHORTER_VERSION}) to extract CCs directly from your browser tab!",
                    level="WARNING",
                )
            if not text:
                text, method = _try_whisper_audio(
                    url,
                    safe_id,
                    whisper_model=whisper_model,
                    whisper_multilingual=whisper_multilingual,
                )

        if not text:
            if yt_bot_blocked_both:
                raise RuntimeError(
                    "YouTube blocked unauthenticated server scraping (bot check / HTTP 429). "
                    f"Update Tampermonkey userscript (v{SHORTER_VERSION}) to extract CCs directly from your browser tab, "
                    "or provide shorter/cookies.txt."
                )
            raise RuntimeError("Could not extract subtitles or transcribe audio for this URL.")

        header = (
            f"# {meta['title']}\n"
            f"# Channel: {meta['channel']}\n"
            f"# URL: {meta['url']}\n"
            f"# Extracted: {datetime.now().strftime('%Y-%m-%d %H:%M')} via {method}\n"
            f"{'=' * 60}\n\n"
        )
        t_path.write_text(header + text, encoding="utf-8")
        text = header + text
        cached = False
        _emit_progress(f"[ARCHIVE] Saved transcript: {t_filename} ({len(text)} chars)")

    archived_audio = _find_archived_audio(safe_id)
    entry = catalog.get(safe_id, {})
    entry.update({
        "id": safe_id,
        "title": meta["title"],
        "channel": meta["channel"],
        "url": meta["url"],
        "duration": meta["duration"],
        "site": meta["site"],
        "method": method,
        "transcript_file": t_filename,
        "accessed_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "summaries": entry.get("summaries", []),
    })
    if archived_audio is not None:
        entry["audio_file"] = archived_audio.name
    catalog[safe_id] = entry
    _save_catalog_and_indexes(catalog)

    return {
        "meta": entry,
        "transcript": text,
        "transcript_file": t_filename,
        "audio_file": entry.get("audio_file"),
        "cached": cached,
    }
