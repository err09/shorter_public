# shorter (`v2.6.4`)

A local-first **YouTube & Česká televize (iVysílání / ČT24)** transcript extractor and multi-provider AI summarizer built on a lightweight local Flask server (`http://127.0.0.1:11223`) and a Tampermonkey browser overlay.

Works **completely standalone** out of the box using free-tier cloud API keys in `.env` (Gemini, Groq, Cerebras, OpenRouter `:free`, NVIDIA NIM, Cohere, Cloudflare, OVHcloud) and/or a local/LAN **Ollama** or **LM Studio** server—no external router repo or cloud backend required.

⚠️ Local-only use: Always set SERVER_HOST=127.0.0.1 in .env and run this only on your local machine. Do not expose this server to a LAN or public network—strict localhost default binding, CORS restrictions, and endpoint authentication are planned for the next release.

---

## Key Features

- **Browser-first YouTube captions + Česká televize support**: Extracts YouTube Closed Captions directly from your authenticated browser tab (avoiding server IP/bot blocks), falls back to `youtube-transcript-api` and `yt-dlp`, and pulls official `.vtt`/`.srt`/`.json` captions from Česká televize.
- **Local `faster-whisper` audio fallback + audio archiving**: When a video has no captions (or you tick *Force Whisper re-transcribe*), Shorter downloads the audio via `yt-dlp`/`ffmpeg`, saves `<video_id>_audio.<ext>` inside `archive/` for local listening and reuse on future re-transcriptions, and transcribes locally on CPU.
- **Live verbose process logs in the UI**: Subprocess output (`yt-dlp`, `ffmpeg`), Whisper model loading & per-segment transcription progress, and AI provider fallback steps stream live to both your terminal and temporarily inside the response box—disappearing automatically once a reply succeeds, or staying visible if anything fails.
- **Real-time SSE streaming & multi-turn Follow-Up Chat**: Summaries stream token-by-token into a resizable, non-destructively hideable overlay panel, with a Follow-Up Chat bar underneath to ask questions grounded in the cached transcript.
- **Multi-provider fallback chains (`chains.json`)**: Switch between named chains (`auto`, `fast_reliable`, `quality_first`, `online_only`, `paid_quality`) or pick any specific provider and model.
- **Unified Local / LAN AI Host (Ollama + LM Studio)**: Point to `127.0.0.1` or any LAN machine IP—Shorter probes Ollama (`:11434`) and LM Studio (`:1234`) in parallel, with configurable Ollama context window (`OLLAMA_NUM_CTX`, default `32768`).
- **Thinking Mode control**: Toggle **Off (Fast)**, **Auto**, or **On (Deep)** with `<think>...</think>` stripping during streaming.
- **Strict Non-Persistent Paid Guard**: Paid providers (`OPENROUTER_PAID_API_KEY` / `paid_quality`) are blocked by default on every request and require explicit per-session confirmation (held in browser RAM only—never saved to `localStorage`).
- **Searchable Local Archive & 1-Click Userscript Updates**: Every transcript, downloaded audio track, and model-tagged summary is saved in `archive/` with a browsable index at `http://127.0.0.1:11223/archive/`, and the userscript auto-serves at `http://127.0.0.1:11223/shorter.user.js`.

---

## Prerequisites

- **Python 3.10+**
- **`ffmpeg`** installed and on your `PATH` (used by `yt-dlp` and `faster-whisper` when transcribing audio locally):
  - **Ubuntu / Debian / Mint**: `sudo apt install ffmpeg`
  - **Fedora**: `sudo dnf install ffmpeg`
  - **Arch**: `sudo pacman -S ffmpeg`
  - **macOS (Homebrew)**: `brew install ffmpeg`
  - **Windows (winget)**: `winget install Gyan.FFmpeg`
- **Browser extension**: [Tampermonkey](https://www.tampermonkey.net/) (Chrome, Brave, Edge, or Firefox)
- **At least one AI provider**:
  - A free API key in `.env` (e.g., [Google AI Studio / Gemini](https://aistudio.google.com/apikey), [Groq](https://console.groq.com/keys), [Cerebras](https://cloud.cerebras.ai/), or [OpenRouter](https://openrouter.ai/keys)), **OR**
  - A local/LAN [Ollama](https://ollama.com/) (`:11434`) or [LM Studio](https://lmstudio.ai/) (`:1234`) server with a model loaded.
- *(Optional, Linux)* `deno` in `$HOME/.deno/bin` (helps `yt-dlp` solve YouTube JS challenges when server-side extraction is needed; `start.sh` automatically prepends it to `PATH`).

---

## Installation & Setup

### Linux / macOS

```bash
git clone <your-repo-url> shorter
cd shorter
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
```

Edit `.env` to add one or more free API keys (or leave keys empty if using local Ollama / LM Studio), then start the local server:

```bash
./start.sh
```

### Windows

```bat
git clone <your-repo-url> shorter
cd shorter
python -m venv .venv
.venv\Scripts\pip.exe install -r requirements.txt
copy .env.example .env
```

Edit `.env` with your API key(s) or `AI_HOST`, then start the local server:

```bat
start.bat
```

> **Note:** `yt-dlp`, `youtube-transcript-api`, and `faster-whisper` are all installed automatically via `requirements.txt`. The first time local Whisper runs for a given model size (`small`, `medium`, `large-v3-turbo`), it downloads the model weights once and caches them locally.

---

## Installing & Updating the Tampermonkey Userscript

1. Make sure the local server is running (`./start.sh` or `start.bat`) on `http://127.0.0.1:11223`.
2. Open **`http://127.0.0.1:11223/shorter.user.js`** in your browser.
3. Click **Install** (or **Update**) in Tampermonkey.
4. Open any YouTube video or Česká televize iVysílání page and click the floating **⚡ Shorter** button (or the **⚡ Summary** button on YouTube cards).

Whenever you pull a newer version of `shorter`, the panel detects any `UI / Server` version mismatch and shows a yellow 1-click update banner linking back to `http://127.0.0.1:11223/shorter.user.js`.

---

## Local & LAN AI Host Guide (Ollama + LM Studio)

- Set `AI_HOST` in `.env` (e.g., `127.0.0.1` for the same PC, or a LAN address like `192.0.2.10` / `host:port`) or switch hosts live in the Shorter panel when **AI Host / LAN AI** is selected.
- Quick-pick saved hosts can also be configured via `AI_SAVED_HOSTS=127.0.0.1,192.0.2.10`.
- **Ollama**: If running on another machine on your LAN, start Ollama with `OLLAMA_HOST=0.0.0.0:11434`. Shorter calls `/api/chat` with `options.num_ctx` (`OLLAMA_NUM_CTX`, default `32768`) and `"think": false/true`.
- **LM Studio**: Enable **Local Server** on port `1234` (enable *Serve on Local Network* for LAN use) and load a model. Shorter probes `:11434` and `:1234` in parallel and routes LM Studio models to `/v1/chat/completions`.

---

## Custom Prompts & Thinking Mode

- **Prompt Editor**: Pick a built-in prompt (*Watch or Not?*, *Rigor & Drama Filter*, *Clean Structured Summary*, *Ultra-Short*) or edit/save your own in `prompts/prompts.json` directly from the UI (including **🪄 Craft from Mood**).
- **Thinking Mode**:
  - **Off (Fast)**: Sends `thinking_budget = 0` (Gemini) / `"think": false` (Ollama) and strips `<think>...</think>` blocks for fast, clean summaries.
  - **Auto**: Leaves thinking at the provider's default (local Ollama defaults to fast `think: false`).
  - **On (Deep)**: Enables chain-of-thought reasoning on supported models.

---

## Optional: `ai-router` Integration

Out of the box, Shorter uses its built-in standalone `.env` + local AI Host router (`standalone_router.py`). If you also use the optional sibling `ai-router` library (`pip install -e ../ai-router`), Shorter automatically upgrades to it for live provider model discovery, multi-profile key management (`keys.local.json`), and JSON key export from the browser **Keys** button.

---

## Running Tests

```bash
# Linux / macOS
.venv/bin/python -m unittest test_fixes.py -v

# Windows
.venv\Scripts\python.exe -m unittest test_fixes.py -v
```

---

## Troubleshooting

- **Panel says server offline**: Confirm `./start.sh` or `start.bat` is running and `http://127.0.0.1:11223/health` returns JSON.
- **Outdated UI banner**: Click the yellow banner (or visit `http://127.0.0.1:11223/shorter.user.js`) to update Tampermonkey to the matching version.
- **Paid provider blocked**: Expected safety behavior. Confirm the one-time per-session Paid Guard prompt in the UI (resets automatically on page reload).
- **Missing YouTube captions / bot check**: Make sure the Tampermonkey userscript is updated so it reads captions directly from your browser tab. For server-side Whisper fallback, confirm `ffmpeg` is on `PATH` (and optionally place an exported Netscape-format `cookies.txt` in the project root, which is gitignored).
- **LAN Ollama / LM Studio not detected**: Verify firewall rules allow TCP `11434` (Ollama) or `1234` (LM Studio) on the host machine and that a model is loaded.

---

## License

Released under the [MIT License](LICENSE).
