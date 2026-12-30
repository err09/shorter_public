import logging
import os
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path
from dotenv import load_dotenv

SHORTER_VERSION = "2.6.4"

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

ARCHIVE_DIR = BASE_DIR / "archive"
PROMPTS_DIR = BASE_DIR / "prompts"
TMP_DIR = BASE_DIR / "tmp"
LOGS_DIR = BASE_DIR / "logs"

for d in (ARCHIVE_DIR, PROMPTS_DIR, TMP_DIR, LOGS_DIR):
    d.mkdir(parents=True, exist_ok=True)

LOG_FILE = LOGS_DIR / "shorter.log"
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 3

_SERVER_LOGGER_LOCK = threading.Lock()
_SERVER_LOGGER = None
_SERVER_LOG_HANDLER_PATH = None


def _get_server_logger():
    global _SERVER_LOGGER, _SERVER_LOG_HANDLER_PATH
    target_path = Path(LOG_FILE)
    with _SERVER_LOGGER_LOCK:
        if _SERVER_LOGGER is None:
            logger = logging.getLogger("shorter.server")
            logger.setLevel(logging.INFO)
            logger.propagate = False
            _SERVER_LOGGER = logger
        if _SERVER_LOG_HANDLER_PATH != target_path:
            for handler in list(_SERVER_LOGGER.handlers):
                _SERVER_LOGGER.removeHandler(handler)
                try:
                    handler.close()
                except Exception:
                    pass
            target_path.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(
                target_path,
                maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUP_COUNT,
                encoding="utf-8",
            )
            handler.setFormatter(
                logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
            )
            _SERVER_LOGGER.addHandler(handler)
            _SERVER_LOG_HANDLER_PATH = target_path
        return _SERVER_LOGGER


def log_server_event(msg, level="INFO"):
    """Write an event to the rotating log file AND flush immediately to stdout (never pass raw keys)."""
    text = str(msg)
    try:
        logger = _get_server_logger()
        lvl = getattr(logging, str(level or "INFO").upper(), logging.INFO)
        logger.log(lvl, text)
        for handler in logger.handlers:
            try:
                handler.flush()
            except Exception:
                pass
    except Exception:
        pass
    print(text, flush=True)

PROMPTS_FILE = PROMPTS_DIR / "prompts.json"
CATALOG_FILE = ARCHIVE_DIR / "catalog.json"
INDEX_HTML = ARCHIVE_DIR / "index.html"
INDEX_MD = ARCHIVE_DIR / "index.md"
CHAINS_FILE = BASE_DIR / "chains.json"
APP_KEYS_FILE = BASE_DIR / "keys.local.json"
COOKIES_FILE = BASE_DIR / "cookies.txt"
PROVIDER_CACHE_FILE = TMP_DIR / "provider_cache.json"
RUNTIME_SETTINGS_FILE = TMP_DIR / "runtime_settings.json"
PROVIDER_CACHE_MAX_AGE_DAYS = int(os.getenv("PROVIDER_CACHE_MAX_AGE_DAYS", "7"))

SERVER_HOST = os.getenv("SERVER_HOST", "0.0.0.0")
SERVER_PORT = int(os.getenv("SERVER_PORT", "11223"))

# Free & local provider keys/URLs
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
CEREBRAS_API_KEY = os.getenv("CEREBRAS_API_KEY", "").strip()
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "").strip()
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "").strip()
NVIDIA_API_KEY = os.getenv("NVIDIA_API_KEY", "").strip()
COHERE_API_KEY = os.getenv("COHERE_API_KEY", "").strip()
CLOUDFLARE_API_KEY = os.getenv("CLOUDFLARE_API_KEY", "").strip()
CLOUDFLARE_ACCOUNT_ID = os.getenv("CLOUDFLARE_ACCOUNT_ID", "").strip()
OVH_AI_ENDPOINTS_ACCESS_TOKEN = os.getenv("OVH_AI_ENDPOINTS_ACCESS_TOKEN", "").strip()

# Paid provider key (guarded: blocked unless explicitly confirmed per request)
OPENROUTER_PAID_API_KEY = os.getenv("OPENROUTER_PAID_API_KEY", "").strip()

# Unified AI Host / LAN AI (Ollama :11434 & LM Studio / OpenAI-compatible :1234)
AI_HOST = (
    os.getenv("AI_HOST", "").strip()
    or os.getenv("LAN_OLLAMA_URL", "").strip()
    or os.getenv("LOCAL_OLLAMA_URL", "").strip()
    or "127.0.0.1"
).rstrip("/")
AI_SAVED_HOSTS = [
    h.strip()
    for h in os.getenv("AI_SAVED_HOSTS", "").split(",")
    if h.strip()
]
OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "32768"))

WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small")
WHISPER_MULTILINGUAL = os.getenv("WHISPER_MULTILINGUAL", "").strip().lower() in ("1", "true", "yes")

# Ordered from flagship down to lightweight fallback (synced with ai-router v0.6.2)
GEMINI_FALLBACK_CHAIN = [
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

LANGUAGE_MAP = {
    "cs": "Czech",
    "en": "English",
    "sk": "Slovak",
    "uk": "Ukrainian",
    "de": "German",
    "ru": "Russian",
    "pl": "Polish",
    "es": "Spanish",
    "fr": "French",
    "it": "Italian",
    "pt": "Portuguese",
    "ja": "Japanese",
    "zh": "Chinese (Mandarin)",
}
