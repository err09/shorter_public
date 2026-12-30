// ==UserScript==
// @name         ⚡ Shorter Local AI Hub (YouTube + ČT)
// @namespace    http://127.0.0.1:11223/
// @version      2.6.4
// @downloadURL  http://127.0.0.1:11223/shorter.user.js
// @updateURL    http://127.0.0.1:11223/shorter.user.js
// @description  Local transcript extractor (yt-dlp + ČT API + Whisper) & multi-provider AI summarizer
// @match        https://www.youtube.com/*
// @match        https://www.ceskatelevize.cz/*
// @grant        GM_xmlhttpRequest
// @grant        unsafeWindow
// @connect      127.0.0.1
// @connect      localhost
// ==/UserScript==

(function () {
  "use strict";
  const API = "http://127.0.0.1:11223";
  const SCRIPT_VERSION = "2.6.4";

  const WHISPER_PREFS_KEY = "shorter_whisper_prefs";
  const THINKING_PREF_KEY = "shorter_thinking_mode";
  const DISMISSED_CHANGES_KEY = "shorter_dismissed_changes_ts";
  const DEFAULT_WHISPER_MODELS = [
    { id: "small", label: "small — Fast & light (~500 MB, laptop friendly)" },
    { id: "medium", label: "medium — Balanced (~1.5 GB)" },
    { id: "large-v3-turbo", label: "large-v3-turbo — High accuracy (UK/RU/CS/tough audio, ~1.6 GB)" },
  ];

  function loadWhisperPrefs() {
    try {
      const raw = JSON.parse(localStorage.getItem(WHISPER_PREFS_KEY) || "{}");
      return {
        model: typeof raw.model === "string" ? raw.model : "",
        multilingual: typeof raw.multilingual === "boolean" ? raw.multilingual : null,
      };
    } catch (_) {
      return { model: "", multilingual: null };
    }
  }

  function saveWhisperPrefs(prefs) {
    try {
      localStorage.setItem(WHISPER_PREFS_KEY, JSON.stringify(prefs));
    } catch (_) {}
  }

  function formatCacheAge(seconds) {
    if (seconds == null || isNaN(seconds)) return "";
    if (seconds < 60) return `${seconds}s ago`;
    if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
    if (seconds < 86400) return `${Math.round(seconds / 3600)}h ago`;
    return `${Math.round(seconds / 86400)}d ago`;
  }

  // ==================== BROWSER-SIDE YOUTUBE CC EXTRACTOR ====================

  function extractYouTubeVideoId(rawUrl) {
    if (!rawUrl || typeof rawUrl !== "string") return null;
    const s = rawUrl.trim();
    if (/^[0-9A-Za-z_-]{11}$/.test(s)) return s;
    const m = s.match(/(?:v=|youtu\.be\/|shorts\/|embed\/)([0-9A-Za-z_-]{11})/);
    return m ? m[1] : null;
  }

  function decodeHtmlEntities(str) {
    if (!str) return "";
    return String(str)
      .replace(/&#x([0-9a-fA-F]+);/g, (_, hex) => {
        const code = parseInt(hex, 16);
        return (!isNaN(code) && code >= 0 && code <= 0x10FFFF) ? String.fromCodePoint(code) : "";
      })
      .replace(/&#(\d+);/g, (_, dec) => {
        const code = parseInt(dec, 10);
        return (!isNaN(code) && code >= 0 && code <= 0x10FFFF) ? String.fromCodePoint(code) : "";
      })
      .replace(/&amp;/g, "&")
      .replace(/&lt;/g, "<")
      .replace(/&gt;/g, ">")
      .replace(/&quot;/g, '"')
      .replace(/&apos;|&#39;/g, "'")
      .replace(/&nbsp;/g, " ");
  }

  function cleanCaptionLine(raw) {
    if (!raw) return "";
    return decodeHtmlEntities(String(raw).replace(/<[^>]+>/g, ""))
      .replace(/\s+/g, " ")
      .trim();
  }

  function dedupeCaptionLines(rawLines) {
    const out = [];
    for (const line of rawLines) {
      const cleaned = cleanCaptionLine(line);
      if (cleaned && (out.length === 0 || out[out.length - 1] !== cleaned)) {
        out.push(cleaned);
      }
    }
    return out.join("\n").trim();
  }

  function extractJsonObjectAfterMarker(source, marker) {
    if (!source || !marker) return null;
    let searchFrom = 0;
    while (searchFrom < source.length) {
      const idx = source.indexOf(marker, searchFrom);
      if (idx === -1) return null;
      const braceStart = source.indexOf("{", idx + marker.length);
      if (braceStart === -1) return null;
      let depth = 0;
      let inStr = false;
      let escaped = false;
      for (let i = braceStart; i < source.length; i++) {
        const ch = source[i];
        if (inStr) {
          if (escaped) {
            escaped = false;
          } else if (ch === "\\") {
            escaped = true;
          } else if (ch === '"') {
            inStr = false;
          }
        } else {
          if (ch === '"') {
            inStr = true;
          } else if (ch === "{") {
            depth++;
          } else if (ch === "}") {
            depth--;
            if (depth === 0) {
              try {
                return JSON.parse(source.slice(braceStart, i + 1));
              } catch (_) {
                break;
              }
            }
          }
        }
      }
      searchFrom = idx + marker.length;
    }
    return null;
  }

  async function fetchWithTimeout(url, opts, timeoutMs) {
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    const timerId = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs || 8000) : null;
    try {
      return await fetch(url, Object.assign({}, opts || {}, ctrl ? { signal: ctrl.signal } : {}));
    } finally {
      if (timerId) clearTimeout(timerId);
    }
  }

  function getCaptionTracksFromPlayerResponse(pr) {
    const tracks = pr && pr.captions && pr.captions.playerCaptionsTracklistRenderer
      && pr.captions.playerCaptionsTracklistRenderer.captionTracks;
    return Array.isArray(tracks) ? tracks : [];
  }

  function playerResponseMatchesVideo(pr, videoId) {
    return !!(pr && pr.videoDetails && pr.videoDetails.videoId === videoId);
  }

  async function getYouTubePlayerResponse(videoId) {
    const pageWin = (typeof unsafeWindow !== "undefined" && unsafeWindow) ? unsafeWindow : window;
    const currentVideoId = extractYouTubeVideoId(window.location.href);
    let bestPr = null;

    if (videoId === currentVideoId) {
      // 1. Live movie_player.getPlayerResponse() (handles YouTube SPA navigation)
      try {
        const player = pageWin.document.getElementById("movie_player") || document.getElementById("movie_player");
        if (player && typeof player.getPlayerResponse === "function") {
          const pr = player.getPlayerResponse();
          if (playerResponseMatchesVideo(pr, videoId)) {
            bestPr = pr;
            if (getCaptionTracksFromPlayerResponse(pr).length > 0) return pr;
          }
        }
      } catch (_) {}

      // 2. window.ytInitialPlayerResponse
      try {
        const pr = pageWin.ytInitialPlayerResponse;
        if (playerResponseMatchesVideo(pr, videoId)) {
          bestPr = bestPr || pr;
          if (getCaptionTracksFromPlayerResponse(pr).length > 0) return pr;
        }
      } catch (_) {}

      // 3. Parse ytInitialPlayerResponse from inline page <script> tags
      try {
        const scripts = document.querySelectorAll("script");
        for (const s of scripts) {
          const txt = s.textContent || "";
          if (!txt.includes("ytInitialPlayerResponse")) continue;
          const pr = extractJsonObjectAfterMarker(txt, "ytInitialPlayerResponse =")
            || extractJsonObjectAfterMarker(txt, 'window["ytInitialPlayerResponse"] =');
          if (playerResponseMatchesVideo(pr, videoId)) {
            bestPr = bestPr || pr;
            if (getCaptionTracksFromPlayerResponse(pr).length > 0) return pr;
          }
        }
      } catch (_) {}
    }

    // 4. Same-origin authenticated watch-page fetch (covers SPA stale state & feed cards)
    try {
      const watchUrl = `https://www.youtube.com/watch?v=${encodeURIComponent(videoId)}`;
      const resp = await fetchWithTimeout(watchUrl, { credentials: "include" }, 9000);
      if (resp && resp.ok) {
        const htmlText = await resp.text();
        const pr = extractJsonObjectAfterMarker(htmlText, "var ytInitialPlayerResponse =")
          || extractJsonObjectAfterMarker(htmlText, "ytInitialPlayerResponse =")
          || extractJsonObjectAfterMarker(htmlText, 'window["ytInitialPlayerResponse"] =');
        if (playerResponseMatchesVideo(pr, videoId)) {
          bestPr = pr;
          if (getCaptionTracksFromPlayerResponse(pr).length > 0) return pr;
        }
      }
    } catch (_) {}

    return bestPr;
  }

  function selectBestCaptionTrack(tracks) {
    const valid = (tracks || []).filter((t) => t && typeof t.baseUrl === "string" && t.baseUrl.trim());
    if (!valid.length) return null;

    const preferredLangs = ["cs", "sk", "en", "uk", "de", "ru", "pl", "es", "fr"];
    const matchesLang = (track, pref) => {
      const code = String(track.languageCode || "").trim().toLowerCase();
      return code === pref || code.startsWith(pref + "-");
    };

    for (const pref of preferredLangs) {
      const manual = valid.find((t) => matchesLang(t, pref) && t.kind !== "asr");
      if (manual) return manual;
      const auto = valid.find((t) => matchesLang(t, pref));
      if (auto) return auto;
    }
    return valid.find((t) => t.kind !== "asr") || valid[0];
  }

  function parseJson3Captions(rawText) {
    if (!rawText) return "";
    let data;
    try {
      data = JSON.parse(rawText);
    } catch (_) {
      return "";
    }
    const events = Array.isArray(data && data.events) ? data.events : [];
    const lines = [];
    for (const ev of events) {
      if (!ev || !Array.isArray(ev.segs)) continue;
      const joined = ev.segs
        .map((seg) => (seg && typeof seg.utf8 === "string" ? seg.utf8 : ""))
        .join("");
      if (joined.trim()) lines.push(joined);
    }
    return dedupeCaptionLines(lines);
  }

  function parseXmlCaptions(rawText) {
    if (!rawText) return "";
    const lines = [];
    const re = /<(?:text|p)\b[^>]*>([\s\S]*?)<\/(?:text|p)>/gi;
    let m;
    while ((m = re.exec(rawText)) !== null) {
      if (m[1]) lines.push(m[1]);
    }
    return dedupeCaptionLines(lines);
  }

  function extractDomTranscriptSegments() {
    try {
      const segs = document.querySelectorAll("ytd-transcript-segment-renderer");
      if (!segs || !segs.length) return "";
      const lines = [];
      for (const seg of segs) {
        const textNode = seg.querySelector(".segment-text, yt-formatted-string.segment-text");
        const txt = (textNode ? textNode.textContent : seg.textContent) || "";
        if (txt.trim()) lines.push(txt);
      }
      return dedupeCaptionLines(lines);
    } catch (_) {
      return "";
    }
  }

  async function extractBrowserYouTubeTranscript(videoUrl) {
    try {
      if (!location.hostname.includes("youtube.com")) return null;
      const videoId = extractYouTubeVideoId(videoUrl);
      if (!videoId) return null;

      const pr = await getYouTubePlayerResponse(videoId);
      const vd = (pr && pr.videoDetails) || {};
      const currentVideoId = extractYouTubeVideoId(window.location.href);
      const title = String(
        vd.title || (videoId === currentVideoId ? document.title.replace(/\s*-\s*YouTube$/, "") : "")
      ).trim();
      const channel = String(vd.author || "").trim();
      const durSec = parseInt(vd.lengthSeconds || "0", 10);
      const duration = !isNaN(durSec) && durSec > 0 ? durSec : null;

      const tracks = getCaptionTracksFromPlayerResponse(pr);
      let transcriptText = "";
      let trackLang = "";
      let source = "browser_cc";

      if (tracks.length > 0) {
        const chosen = selectBestCaptionTrack(tracks);
        if (chosen && chosen.baseUrl) {
          trackLang = String(chosen.languageCode || "").trim().toLowerCase() || "und";
          if (chosen.kind === "asr") {
            source = "browser_cc_asr";
          }

          // 1. Prefer json3 format
          try {
            const json3Url = new URL(chosen.baseUrl);
            json3Url.searchParams.set("fmt", "json3");
            const rJson = await fetchWithTimeout(json3Url.toString(), { credentials: "include" }, 8000);
            if (rJson && rJson.ok) {
              const body = await rJson.text();
              transcriptText = parseJson3Captions(body);
            }
          } catch (_) {}

          // 2. Fallback to XML / srv1 format if json3 returned empty
          if (!transcriptText) {
            try {
              const xmlUrl = new URL(chosen.baseUrl);
              xmlUrl.searchParams.delete("fmt");
              const rXml = await fetchWithTimeout(xmlUrl.toString(), { credentials: "include" }, 8000);
              if (rXml && rXml.ok) {
                const body = await rXml.text();
                transcriptText = body.trim().startsWith("{")
                  ? parseJson3Captions(body)
                  : parseXmlCaptions(body);
              }
            } catch (_) {}
          }
        }
      }

      // 3. Fallback to open YouTube transcript panel segments in the DOM
      if (!transcriptText && videoId === currentVideoId) {
        const domText = extractDomTranscriptSegments();
        if (domText) {
          transcriptText = domText;
          trackLang = trackLang || "dom";
          source = "browser_dom_transcript";
        }
      }

      if (transcriptText && transcriptText.length >= 20) {
        return {
          text: transcriptText,
          lang: trackLang || "und",
          title: title || "",
          channel: channel || "",
          duration: duration,
          source: source,
        };
      }
    } catch (_) {
      // Degrade gracefully to server-side extraction
    }
    return null;
  }

  const READER_PREFS_KEY = "shorter_reader_prefs";
  const DEFAULT_READER_PREFS = {
    fontSize: 15,
    lineHeight: 1.6,
    wordSpacing: 0,
    letterSpacing: 0,
    width: 860,
    height: 0,
    expanded: false,
  };
  const LINE_HEIGHT_STEPS = [1.35, 1.6, 1.8, 2.0];
  const WORD_SPACING_STEPS = [0, 1, 2, 4];
  const LETTER_SPACING_STEPS = [0, 0.4, 0.8];

  function loadReaderPrefs() {
    try {
      const raw = JSON.parse(localStorage.getItem(READER_PREFS_KEY) || "{}");
      return {
        fontSize: Math.min(28, Math.max(12, Number(raw.fontSize) || DEFAULT_READER_PREFS.fontSize)),
        lineHeight: LINE_HEIGHT_STEPS.includes(Number(raw.lineHeight)) ? Number(raw.lineHeight) : DEFAULT_READER_PREFS.lineHeight,
        wordSpacing: WORD_SPACING_STEPS.includes(Number(raw.wordSpacing)) ? Number(raw.wordSpacing) : DEFAULT_READER_PREFS.wordSpacing,
        letterSpacing: LETTER_SPACING_STEPS.includes(Number(raw.letterSpacing)) ? Number(raw.letterSpacing) : DEFAULT_READER_PREFS.letterSpacing,
        width: Number(raw.width) > 0 ? Number(raw.width) : DEFAULT_READER_PREFS.width,
        height: Number(raw.height) > 0 ? Number(raw.height) : 0,
        expanded: !!raw.expanded,
      };
    } catch (_) {
      return { ...DEFAULT_READER_PREFS };
    }
  }

  function saveReaderPrefs(prefs) {
    try {
      localStorage.setItem(READER_PREFS_KEY, JSON.stringify(prefs));
    } catch (_) {}
  }

  const LANGUAGES = [
    ["cs", "🇨🇿 Czech"], ["en", "🇬🇧 English"], ["sk", "🇸🇰 Slovak"],
    ["uk", "🇺🇦 Ukrainian"], ["de", "🇩🇪 German"], ["pl", "🇵🇱 Polish"],
    ["ru", "🇷🇺 Russian"], ["es", "🇪🇸 Spanish"], ["fr", "🇫🇷 French"],
  ];

  const CHAIN_ICONS = {
    auto: "🔀",
    fast_reliable: "⚡",
    quality_first: "🏆",
    online_only: "☁️",
    paid_quality: "💳",
  };

  const PROVIDER_LABELS = {
    gemini: "✨ Gemini",
    cerebras: "⚡ Cerebras",
    groq: "🚀 Groq",
    openrouter: "🌐 OpenRouter (Free)",
    ovh: "🇪🇺 OVHcloud (No Key)",
    nvidia: "🟩 NVIDIA NIM",
    cohere: "🧠 Cohere",
    cloudflare: "☁️ Cloudflare",
    ai_host: "🖥️ AI Host / LAN AI",
    openrouter_paid: "💳 PAID: OpenRouter",
  };

  const PROVIDER_ORDER = [
    "gemini",
    "cerebras",
    "groq",
    "openrouter",
    "ovh",
    "nvidia",
    "cohere",
    "cloudflare",
    "ai_host",
    "openrouter_paid",
  ];

  const OLLAMA_NUM_CTX_OPTIONS = [8192, 16384, 32768, 65536, 131072];

  let providersCache = null;
  let promptsCache = [];
  // Strict in-memory paid guard — NEVER saved to localStorage!
  let allowPaidThisSession = false;
  // Persistent panel instance for non-destructive hide/show on the same video
  let activePanel = null;

  function getCanonicalVideoKey(rawUrl) {
    const s = (rawUrl || window.location.href || "").trim();
    const ytId = extractYouTubeVideoId(s);
    if (ytId) return "yt:" + ytId;
    if (s.toLowerCase().includes("ceskatelevize.cz")) {
      const ctMatch = s.match(/\/(\d{13,17})(?:\/|$|\?)/);
      if (ctMatch) return "ct:" + ctMatch[1];
    }
    try {
      const u = new URL(s, window.location.origin);
      return "url:" + u.origin + u.pathname + u.search;
    } catch (_) {
      return "raw:" + s.split("#")[0];
    }
  }

  let lastPageVideoKey = getCanonicalVideoKey(window.location.href);

  function updateFabBadge() {
    const fab = document.getElementById("shorter-fab");
    if (!fab) return;
    if (activePanel && !activePanel.isVisible && document.body.contains(activePanel.overlay)) {
      if (activePanel.isBusy()) {
        fab.textContent = "⚡ Shorter ⏳";
        fab.title = "Shorter is generating in the background — click to reopen";
      } else if (activePanel.hasContent()) {
        fab.textContent = "⚡ Shorter ●";
        fab.title = "Shorter summary & chat preserved — click to reopen";
      } else {
        fab.textContent = "⚡ Shorter";
        fab.title = "Reopen Shorter AI Hub";
      }
    } else {
      fab.textContent = "⚡ Shorter";
      fab.title = "Open Shorter AI Hub";
    }
  }

  function checkSpaNavigation() {
    const curKey = getCanonicalVideoKey(window.location.href);
    if (curKey !== lastPageVideoKey) {
      lastPageVideoKey = curKey;
      if (activePanel && !activePanel.isVisible && activePanel.videoKey !== curKey) {
        activePanel.destroy();
      }
    }
  }

  function gmFetch(method, path, bodyObj) {
    return new Promise((resolve, reject) => {
      GM_xmlhttpRequest({
        method,
        url: API + path,
        headers: bodyObj ? { "Content-Type": "application/json" } : {},
        data: bodyObj ? JSON.stringify(bodyObj) : undefined,
        timeout: 360000,
        onload: (res) => {
          try {
            resolve({
              ok: res.status >= 200 && res.status < 300,
              status: res.status,
              data: JSON.parse(res.responseText),
            });
          } catch (e) {
            reject(new Error("Invalid JSON from server (" + res.status + ")"));
          }
        },
        onerror: () => reject(new Error("Cannot reach Shorter server at " + API + " — is ./start.sh running?")),
        ontimeout: () => reject(new Error("Request timed out (Whisper may still be finishing in terminal).")),
      });
    });
  }

  function gmStreamPost(path, bodyObj, onEvent, onAbortReady) {
    return new Promise((resolve, reject) => {
      let processedLen = 0;
      let sseBuffer = "";
      let eventCount = 0;
      let settled = false;

      function processChunk(text) {
        if (!text || text.length <= processedLen) return;
        const fresh = text.slice(processedLen);
        processedLen = text.length;
        sseBuffer += fresh.replace(/\r\n/g, "\n");

        let sepIdx;
        while ((sepIdx = sseBuffer.indexOf("\n\n")) !== -1) {
          const rawBlock = sseBuffer.slice(0, sepIdx);
          sseBuffer = sseBuffer.slice(sepIdx + 2);
          if (!rawBlock.trim()) continue;

          let evName = "message";
          const dataLines = [];
          for (const line of rawBlock.split("\n")) {
            if (line.startsWith(":")) continue;
            if (line.startsWith("event:")) {
              evName = line.slice(6).trim() || "message";
            } else if (line.startsWith("data:")) {
              dataLines.push(line.slice(5).trimStart());
            }
          }
          if (!dataLines.length) continue;
          const rawData = dataLines.join("\n");
          let parsed = rawData;
          try {
            parsed = JSON.parse(rawData);
          } catch (_) {}
          eventCount += 1;
          try {
            onEvent(evName, parsed);
          } catch (_) {}
        }
      }

      const req = GM_xmlhttpRequest({
        method: "POST",
        url: API + path,
        headers: {
          "Content-Type": "application/json",
          "Accept": "text/event-stream",
        },
        data: JSON.stringify(bodyObj || {}),
        timeout: 300000,
        onprogress: (res) => {
          if (res && typeof res.responseText === "string") {
            processChunk(res.responseText);
          }
        },
        onload: (res) => {
          if (settled) return;
          settled = true;
          if (res && typeof res.responseText === "string") {
            processChunk(res.responseText);
          }
          if (res.status < 200 || res.status >= 300) {
            const err = new Error("HTTP " + res.status);
            err.status = res.status;
            err.eventCount = eventCount;
            try {
              const j = JSON.parse(res.responseText || "{}");
              if (j && j.error) err.message = j.error;
            } catch (_) {}
            reject(err);
            return;
          }
          resolve({ status: res.status, eventCount });
        },
        onerror: () => {
          if (settled) return;
          settled = true;
          const err = new Error("Streaming connection failed");
          err.eventCount = eventCount;
          reject(err);
        },
        ontimeout: () => {
          if (settled) return;
          settled = true;
          const err = new Error("Streaming request timed out (300s).");
          err.eventCount = eventCount;
          reject(err);
        },
      });
      if (typeof onAbortReady === "function" && req && typeof req.abort === "function") {
        onAbortReady(() => {
          if (!settled) {
            settled = true;
            try { req.abort(); } catch (_) {}
            const abortErr = new Error("Request aborted");
            abortErr.aborted = true;
            reject(abortErr);
          }
        });
      }
    });
  }

  function el(tag, props, children) {
    const node = document.createElement(tag);
    if (props) {
      for (const [k, v] of Object.entries(props)) {
        if (k === "style") node.style.cssText = v;
        else if (k.startsWith("on")) node.addEventListener(k.slice(2).toLowerCase(), v);
        else if (k === "text") node.textContent = v;
        else if (k === "disabled" || k === "checked") node[k] = !!v;
        else node.setAttribute(k, v);
      }
    }
    if (children) {
      for (const c of children) if (c) node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    }
    return node;
  }

  function isPaidSelection(val) {
    if (!providersCache || !val) return false;
    if (val.startsWith("chain:")) {
      const cid = val.slice("chain:".length);
      const chainCfg = providersCache.chains && providersCache.chains[cid];
      return !!(chainCfg && chainCfg.requires_paid);
    }
    const pCfg = providersCache.providers && providersCache.providers[val];
    return !!(pCfg && (pCfg.tier === "paid_key" || pCfg.active_key_is_paid));
  }

  function normalizeSavedTarget(raw) {
    if (!raw) return "chain:auto";
    if (raw === "auto") return "chain:auto";
    if (raw === "online") return "gemini";
    if (raw === "lan" || raw === "localhost") return "ai_host";
    return raw;
  }

  async function openPanel(targetUrl) {
    const urlToUse = targetUrl || window.location.href;
    const videoKey = getCanonicalVideoKey(urlToUse);

    // Non-destructive re-open when staying on the same video
    if (activePanel && activePanel.videoKey === videoKey && document.body.contains(activePanel.overlay)) {
      activePanel.show();
      return;
    }

    // Different video (or detached overlay) -> tear down old panel before building fresh state
    if (activePanel) {
      activePanel.destroy();
    }
    const old = document.getElementById("shorter-overlay");
    if (old) old.remove();

    const readerPrefs = loadReaderPrefs();
    // Strict in-memory tool toggles — reset on model change & NEVER persisted!
    let selectedTools = new Set();

    let resizeObs = null;
    let onWinResize = null;
    let onDocKeyDown = null;
    let refreshPollTimer = null;
    let refreshPollCount = 0;
    let windupTimer = null;
    let activeAbortFn = null;
    let isVisible = true;
    let isDestroyed = false;
    let isBusy = false;
    let savedScrollTop = 0;
    let wasNearBottomBeforeHide = false;
    let updatedWhileHidden = false;
    let currentSummaryText = "";
    let currentSummaryContext = null;
    let chatHistory = [];
    let activeRunSeq = 0;

    function stopWindupTimer() {
      if (windupTimer) {
        clearInterval(windupTimer);
        windupTimer = null;
      }
    }
    function abortActiveStream() {
      if (activeAbortFn) {
        const fn = activeAbortFn;
        activeAbortFn = null;
        try { fn(); } catch (_) {}
      }
    }
    function hideOverlay() {
      if (isDestroyed || !isVisible) return;
      savedScrollTop = output.scrollTop;
      wasNearBottomBeforeHide = (output.scrollHeight - output.scrollTop - output.clientHeight) < 80;
      const km = document.getElementById("shorter-keys-modal");
      if (km) km.remove();
      overlay.style.display = "none";
      isVisible = false;
      if (activePanel && activePanel.overlay === overlay) {
        activePanel.isVisible = false;
      }
      updateFabBadge();
    }
    function showOverlay() {
      if (isDestroyed) return;
      overlay.style.display = "flex";
      isVisible = true;
      if (activePanel && activePanel.overlay === overlay) {
        activePanel.isVisible = true;
      }
      applyReaderStyle(false);
      const restoreScroll = () => {
        if (wasNearBottomBeforeHide && (isBusy || updatedWhileHidden)) {
          output.scrollTop = output.scrollHeight;
        } else {
          output.scrollTop = savedScrollTop;
        }
      };
      restoreScroll();
      if (typeof requestAnimationFrame === "function") {
        requestAnimationFrame(restoreScroll);
      }
      updatedWhileHidden = false;
      updateFabBadge();
    }
    function destroyOverlay() {
      if (isDestroyed) return;
      isDestroyed = true;
      isVisible = false;
      activeRunSeq += 1;
      stopWindupTimer();
      abortActiveStream();
      if (refreshPollTimer) {
        clearTimeout(refreshPollTimer);
        refreshPollTimer = null;
      }
      if (resizeObs) {
        try { resizeObs.disconnect(); } catch (_) {}
        resizeObs = null;
      }
      if (onWinResize) {
        window.removeEventListener("resize", onWinResize);
        onWinResize = null;
      }
      if (onDocKeyDown) {
        document.removeEventListener("keydown", onDocKeyDown);
        onDocKeyDown = null;
      }
      const km = document.getElementById("shorter-keys-modal");
      if (km) km.remove();
      overlay.remove();
      if (activePanel && activePanel.overlay === overlay) {
        activePanel = null;
      }
      updateFabBadge();
    }

    const overlay = el("div", {
      id: "shorter-overlay",
      style: "position:fixed;inset:0;background:rgba(0,0,0,0.78);z-index:999999;display:flex;align-items:center;justify-content:center;font-family:system-ui,sans-serif;padding:12px;box-sizing:border-box;",
      onclick: (e) => { if (e.target === overlay) hideOverlay(); },
    });

    const box = el("div", {
      style: "background:#11141a;color:#eef;border:1px solid #30363d;border-radius:12px;width:860px;min-width:480px;min-height:360px;max-width:96vw;max-height:94vh;display:flex;flex-direction:column;box-shadow:0 12px 40px rgba(0,0,0,0.7);resize:both;overflow:hidden;box-sizing:border-box;",
    });

    // Header with always-visible version badge
    const versionBadge = el("span", {
      text: `UI v${SCRIPT_VERSION} · Server v… · Router v…`,
      style: "font-size:11px;color:#8b949e;background:#1b2028;border:1px solid #30363d;border-radius:999px;padding:2px 9px;margin-left:10px;font-family:monospace;",
    });
    const closeBtn = el("button", {
      text: "×",
      title: "Hide panel (keeps summary, chat & in-flight stream while on this video)",
      style: "background:none;border:none;color:#aaa;font-size:24px;cursor:pointer;line-height:1;",
      onclick: hideOverlay,
    });
    const keysBtn = el("button", {
      text: "🔑 Keys",
      title: "View configured .env API keys (or manage key profiles when optional ai-router is installed)",
      style: "background:#1b2028;color:#d0d7de;border:1px solid #30363d;border-radius:6px;padding:4px 9px;font-size:12px;cursor:pointer;margin-right:10px;",
    });
    const archiveLink = el("a", {
      href: API + "/archive/",
      target: "_blank",
      text: "📚 Archive",
      style: "color:#58a6ff;font-size:13px;text-decoration:none;margin-right:14px;",
    });
    const header = el("div", {
      style: "padding:11px 16px;border-bottom:1px solid #262c36;display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;",
    }, [
      el("div", { style: "display:flex;align-items:center;flex-wrap:wrap;gap:4px;" }, [
        el("span", { text: "⚡ Shorter AI Hub", style: "font-weight:700;font-size:15px;" }),
        versionBadge,
      ]),
      el("div", { style: "display:flex;align-items:center;" }, [keysBtn, archiveLink, closeBtn]),
    ]);

    // Bright yellow self-update banner (shown whenever SCRIPT_VERSION !== latest_script_version)
    const updateBanner = el("a", {
      href: API + "/shorter.user.js",
      target: "_blank",
      style: "display:none;background:#facc15;color:#111;font-weight:700;font-size:13px;padding:9px 16px;text-decoration:none;border-bottom:2px solid #ca8a04;text-align:center;",
    });

    // Controls
    const inputStyle = "background:#1b2028;color:#fff;border:1px solid #333b46;border-radius:7px;padding:6px 8px;font-size:13px;";
    const smallBtn = "background:#21262d;color:#ddd;border:1px solid #30363d;border-radius:6px;padding:5px 9px;font-size:12px;cursor:pointer;";

    const targetSel = el("select", { style: inputStyle + "min-width:230px;max-width:300px;" }, [
      el("option", { value: "chain:auto", text: "🔀 Chain: Auto (Loading...)" }),
    ]);

    const modelSel = el("select", { style: inputStyle + "max-width:250px;min-width:170px;" }, [
      el("option", { value: "", text: "Loading models..." }),
    ]);

    const langSel = el("select", { style: inputStyle },
      LANGUAGES.map(([c, l]) => el("option", { value: c, text: l }))
    );
    langSel.value = localStorage.getItem("shorter_lang") || "cs";

    // Universal Thinking Mode selector (Off / Auto / On) — UI preference saved in localStorage
    const thinkingSel = el("select", {
      title: "Model thinking / reasoning mode (Off = fast, Auto = provider default, On = enable where supported)",
      style: inputStyle,
    }, [
      el("option", { value: "off", text: "🧠 Think: Off" }),
      el("option", { value: "auto", text: "🧠 Think: Auto" }),
      el("option", { value: "on", text: "🧠 Think: On" }),
    ]);
    const savedThink = localStorage.getItem(THINKING_PREF_KEY);
    thinkingSel.value = (savedThink === "off" || savedThink === "auto" || savedThink === "on") ? savedThink : "off";
    thinkingSel.addEventListener("change", () => {
      try { localStorage.setItem(THINKING_PREF_KEY, thinkingSel.value); } catch (_) {}
    });
    function getThinkingParam() {
      if (thinkingSel.value === "off") return false;
      if (thinkingSel.value === "on") return true;
      return null;
    }

    const refreshProvidersBtn = el("button", {
      text: "🔄",
      title: "Refresh provider & model availability",
      style: smallBtn,
    });

    const chainInfoLine = el("div", {
      style: "display:none;font-size:11px;color:#9ecbff;background:#131b26;border:1px solid #26374d;border-radius:6px;padding:5px 9px;margin-top:6px;",
    });

    // Unified AI Host / LAN AI bar (shown whenever AI Host / LAN AI is selected)
    const aiHostInput = el("input", {
      type: "text",
      placeholder: "localhost, 127.0.0.1, 192.0.2.10, or host:port",
      value: localStorage.getItem("shorter_ai_host") || localStorage.getItem("shorter_lan_ollama_url") || "",
      title: "Enter any AI host or IP (bare hosts probe :11434 Ollama & :1234 LM Studio in parallel; explicit host:port probes both endpoints on that port).",
      style: inputStyle + "flex:1;min-width:210px;font-family:monospace;font-size:12px;",
    });
    const aiHostConnectBtn = el("button", {
      text: "🔌 Probe",
      title: "Probe this host for Ollama (:11434) and LM Studio / OpenAI (:1234) models",
      style: "background:#1f6feb;color:#fff;border:none;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;",
    });
    const aiHostSaveBtn = el("button", {
      text: "⭐ Save",
      title: "Save this host to your quick-pick saved hosts list",
      style: smallBtn,
    });
    const aiHostNumCtxSel = el("select", {
      title: "Ollama /api/chat options.num_ctx (default 32768 so 30k transcripts don't truncate; never sent to LM Studio/OpenAI backends)",
      style: inputStyle + "font-size:11px;padding:4px 6px;",
    }, OLLAMA_NUM_CTX_OPTIONS.map((ctx) => el("option", {
      value: String(ctx),
      text: ctx === 32768 ? "ctx 32768 (default)" : `ctx ${ctx}`,
    })));
    aiHostNumCtxSel.value = "32768";

    const aiHostSavedChips = el("div", {
      style: "display:flex;align-items:center;flex-wrap:wrap;gap:5px;flex:1;",
    });
    const aiHostStatusSpan = el("span", {
      style: "font-size:11px;color:#8b949e;",
    });
    const aiHostRow = el("div", {
      style: "display:none;flex-direction:column;gap:6px;font-size:12px;color:#c9d1d9;background:#121922;border:1px solid #283a4e;border-radius:7px;padding:7px 10px;margin-top:7px;",
    }, [
      el("div", { style: "display:flex;align-items:center;flex-wrap:wrap;gap:6px;" }, [
        el("span", { text: "🖥️ AI Host / LAN AI:", style: "color:#9ecbff;font-weight:600;font-size:12px;" }),
        aiHostInput,
        aiHostConnectBtn,
        aiHostSaveBtn,
        el("span", { text: "Ollama:", style: "font-size:11px;color:#8b949e;margin-left:2px;" }),
        aiHostNumCtxSel,
      ]),
      el("div", { style: "display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px;" }, [
        aiHostSavedChips,
        aiHostStatusSpan,
      ]),
    ]);

    // Dynamic per-model tools row (shown ONLY when a specific provider + model is selected; OFF by default)
    const toolsRow = el("div", {
      style: "display:none;align-items:center;flex-wrap:wrap;gap:6px;font-size:12px;color:#c9d1d9;background:#121822;border:1px solid #283548;border-radius:7px;padding:6px 10px;margin-top:7px;",
    });

    // Paid confirmation guard UI (strictly non-persistent!)
    const paidCheckbox = el("input", {
      type: "checkbox",
      id: "shorter-paid-confirm",
      checked: allowPaidThisSession,
      style: "cursor:pointer;margin-right:6px;",
    });
    const paidGuardBox = el("label", {
      for: "shorter-paid-confirm",
      style: "display:none;align-items:center;font-size:12px;color:#fde68a;background:#3b1f14;border:1px solid #d97706;border-radius:7px;padding:7px 10px;margin-top:7px;cursor:pointer;",
    }, [
      paidCheckbox,
      el("span", {
        text: "💳 Confirm PAID API usage — Paid API key will be used for THIS SESSION ONLY and resets on page reload.",
      }),
    ]);

    paidCheckbox.addEventListener("change", () => {
      if (paidCheckbox.checked) {
        const ok = confirm(
          "Paid API key will be used for THIS SESSION ONLY and resets on page reload.\n\nAllow paid requests for this page session?"
        );
        allowPaidThisSession = !!ok;
        paidCheckbox.checked = allowPaidThisSession;
      } else {
        allowPaidThisSession = false;
      }
    });

    const promptSel = el("select", { style: inputStyle + "flex:1;" }, [
      el("option", { value: "watch_or_not", text: "Loading prompts..." }),
    ]);

    const editorOpenDefault = localStorage.getItem("shorter_editor_open") !== "0";
    const toggleEditorBtn = el("button", {
      text: editorOpenDefault ? "▾ Hide Prompt" : "▸ Edit Prompt",
      style: smallBtn,
    });

    // Live Prompt Editor
    const promptArea = el("textarea", {
      placeholder: "Selected prompt appears here. Edit freely, or type a mood/goal and click 'Craft from Mood'...",
      style: "width:100%;height:105px;background:#0b0e13;color:#e6edf3;border:1px solid #30363d;border-radius:7px;padding:8px;font-size:12px;font-family:monospace;box-sizing:border-box;margin-top:8px;resize:vertical;",
    });

    const overwriteBtn = el("button", { text: "💾 Overwrite", style: smallBtn });
    const saveAsBtn = el("button", { text: "➕ Save As New", style: smallBtn });
    const deleteBtn = el("button", { text: "🗑️ Delete", style: "background:#3b1a1c;color:#f87171;border:1px solid #5c2629;border-radius:6px;padding:5px 9px;font-size:12px;cursor:pointer;" });
    const craftBtn = el("button", { text: "🪄 Craft from Mood", style: "background:#6e40c9;color:#fff;border:none;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;" });

    const editorBox = el("div", { style: editorOpenDefault ? "display:block;" : "display:none;" }, [
      promptArea,
      el("div", { style: "display:flex;gap:6px;margin-top:6px;flex-wrap:wrap;align-items:center;" }, [
        overwriteBtn, saveAsBtn, deleteBtn, craftBtn,
      ]),
    ]);

    toggleEditorBtn.addEventListener("click", () => {
      const willShow = editorBox.style.display === "none";
      editorBox.style.display = willShow ? "block" : "none";
      toggleEditorBtn.textContent = willShow ? "▾ Hide Prompt" : "▸ Edit Prompt";
      localStorage.setItem("shorter_editor_open", willShow ? "1" : "0");
    });

    // Offline fault-state banner (shown when zero online providers are reachable)
    const offlineRetryBtn = el("button", {
      text: "🔄 Retry Online",
      style: "background:#7c2d12;color:#ffedd5;border:1px solid #ea580c;border-radius:6px;padding:3px 9px;font-size:11px;cursor:pointer;margin-left:8px;flex-shrink:0;",
    });
    const offlineBanner = el("div", {
      style: "display:none;align-items:center;justify-content:space-between;gap:8px;background:#3b1812;color:#fed7aa;border:1px solid #c2410c;border-radius:7px;padding:6px 10px;margin-top:7px;font-size:12px;",
    }, [
      el("span", { text: "📡 Offline mode — online providers unreachable. Showing AI Host / LAN AI only." }),
      offlineRetryBtn,
    ]);

    // Catalog diff / changes summary banner (dismissible per changes_ts)
    const changesText = el("span", { style: "flex:1;" });
    const changesDismissBtn = el("button", {
      text: "×",
      title: "Dismiss update notice",
      style: "background:none;border:none;color:#93c5fd;font-size:16px;cursor:pointer;line-height:1;padding:0 4px;",
    });
    const changesBanner = el("div", {
      style: "display:none;align-items:flex-start;justify-content:space-between;gap:8px;background:#102238;color:#bfdbfe;border:1px solid #1d4ed8;border-radius:7px;padding:6px 10px;margin-top:7px;font-size:11px;line-height:1.4;",
    }, [changesText, changesDismissBtn]);

    // Local Transcription (Whisper) collapsible submenu — saved per machine in localStorage
    const whisperPrefs = loadWhisperPrefs();
    const whisperModelSel = el("select", { style: inputStyle + "max-width:360px;" });
    const whisperLangModeSel = el("select", { style: inputStyle }, [
      el("option", { value: "single", text: "Single language (fast — detect at start)" }),
      el("option", { value: "multi", text: "Multilingual per-segment (Surzhyk / mixed)" }),
    ]);
    whisperLangModeSel.value = whisperPrefs.multilingual ? "multi" : "single";

    const forceRetranscribeCb = el("input", {
      type: "checkbox",
      id: "shorter-force-whisper",
      checked: false,
      style: "cursor:pointer;margin:0;",
    });
    const forceRetranscribeLabel = el("label", {
      for: "shorter-force-whisper",
      title: "Ignore cached transcript and YouTube captions for this run, and transcribe locally with Whisper using the selected model",
      style: "display:inline-flex;align-items:center;gap:6px;font-size:11px;color:#d0d7de;cursor:pointer;user-select:none;",
    }, [
      forceRetranscribeCb,
      el("span", { text: "↻ Force Whisper re-transcribe (this run only — ignores cached transcript / bad auto-subs)" }),
    ]);

    const toggleWhisperBtn = el("button", {
      text: "🎙️ Whisper ▸",
      title: "Configure local Whisper transcription model and language mode for this machine",
      style: smallBtn,
    });
    const whisperBox = el("div", {
      style: "display:none;flex-direction:column;gap:7px;background:#121720;border:1px solid #2b3545;border-radius:7px;padding:8px 10px;margin-top:7px;font-size:12px;",
    }, [
      el("div", { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;" }, [
        el("span", { text: "🎙️ Local Whisper:", style: "color:#9ecbff;font-weight:600;font-size:12px;" }),
        whisperModelSel,
        whisperLangModeSel,
      ]),
      el("div", { style: "display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px;" }, [
        forceRetranscribeLabel,
        el("span", {
          text: "Saved locally per machine · First use of a new size downloads weights once",
          style: "font-size:10px;color:#8b949e;",
        }),
      ]),
    ]);

    function updateWhisperToggleLabel() {
      const m = whisperModelSel.value || whisperPrefs.model || "small";
      const shortM = m.length > 18 ? m.slice(0, 16) + "…" : m;
      const modeTag = whisperLangModeSel.value === "multi" ? "multi" : "fast";
      const open = whisperBox.style.display !== "none";
      const forceMark = forceRetranscribeCb.checked ? " ↻" : "";
      toggleWhisperBtn.textContent = `🎙️ ${shortM} (${modeTag})${forceMark} ${open ? "▾" : "▸"}`;
    }

    function populateWhisperOptions(whisperMeta) {
      const models = (whisperMeta && Array.isArray(whisperMeta.models) && whisperMeta.models.length)
        ? whisperMeta.models
        : DEFAULT_WHISPER_MODELS;
      const serverDefModel = (whisperMeta && whisperMeta.default_model) || "small";
      const serverDefMulti = !!(whisperMeta && whisperMeta.default_multilingual);

      whisperModelSel.textContent = "";
      models.forEach((m) => {
        whisperModelSel.appendChild(el("option", { value: m.id, text: m.label || m.id }));
      });
      const wantedModel = whisperPrefs.model || serverDefModel;
      if (![...whisperModelSel.options].some((o) => o.value === wantedModel)) {
        whisperModelSel.appendChild(el("option", { value: wantedModel, text: wantedModel }));
      }
      whisperModelSel.value = wantedModel;

      const wantedMulti = (whisperPrefs.multilingual === null) ? serverDefMulti : whisperPrefs.multilingual;
      whisperLangModeSel.value = wantedMulti ? "multi" : "single";
      updateWhisperToggleLabel();
    }
    populateWhisperOptions(null);

    toggleWhisperBtn.addEventListener("click", () => {
      const willShow = whisperBox.style.display === "none";
      whisperBox.style.display = willShow ? "flex" : "none";
      updateWhisperToggleLabel();
    });
    whisperModelSel.addEventListener("change", () => {
      whisperPrefs.model = whisperModelSel.value;
      saveWhisperPrefs(whisperPrefs);
      updateWhisperToggleLabel();
    });
    whisperLangModeSel.addEventListener("change", () => {
      whisperPrefs.multilingual = whisperLangModeSel.value === "multi";
      saveWhisperPrefs(whisperPrefs);
      updateWhisperToggleLabel();
    });
    forceRetranscribeCb.addEventListener("change", updateWhisperToggleLabel);

    const runBtn = el("button", { text: "▶ Summarize", style: "background:#238636;color:#fff;border:none;border-radius:7px;padding:7px 14px;font-weight:600;font-size:13px;cursor:pointer;" });
    const forceBtn = el("button", { text: "↻ Re-run", style: "background:#1f6feb;color:#fff;border:none;border-radius:7px;padding:7px 10px;font-size:12px;cursor:pointer;" });
    const transBtn = el("button", { text: "📄 Transcript Only", style: "background:#30363d;color:#eee;border:none;border-radius:7px;padding:7px 10px;font-size:12px;cursor:pointer;" });
    const copyBtn = el("button", { text: "📋 Copy Output", style: smallBtn });
    const statusLine = el("div", { style: "font-size:12px;color:#8b949e;margin-top:6px;", text: "Checking providers..." });

    const controls = el("div", { style: "padding:12px 16px;border-bottom:1px solid #262c36;flex-shrink:0;" }, [
      el("div", { style: "display:flex;gap:8px;flex-wrap:wrap;align-items:center;" }, [targetSel, modelSel, langSel, thinkingSel, refreshProvidersBtn]),
      offlineBanner,
      changesBanner,
      aiHostRow,
      chainInfoLine,
      toolsRow,
      paidGuardBox,
      el("div", { style: "display:flex;gap:8px;margin-top:8px;align-items:center;flex-wrap:wrap;" }, [promptSel, toggleEditorBtn, toggleWhisperBtn]),
      whisperBox,
      editorBox,
      el("div", { style: "display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;align-items:center;" }, [runBtn, forceBtn, transBtn, copyBtn]),
      statusLine,
    ]);

    const metaBar = el("div", { style: "padding:8px 16px;font-size:12px;color:#c9d1d9;background:#0c0f14;border-bottom:1px solid #1e242c;display:none;flex-shrink:0;" });

    // Reading comfort toolbar (font size, line height, word/letter spacing, expand, collapse controls)
    const readerBtnStyle = "background:#1b2028;color:#d0d7de;border:1px solid #30363d;border-radius:6px;padding:3px 8px;font-size:12px;cursor:pointer;line-height:1.2;";
    const fontMinusBtn = el("button", { text: "A−", title: "Decrease summary font size", style: readerBtnStyle });
    const fontSizeLabel = el("span", { style: "font-size:12px;color:#9ecbff;font-family:monospace;min-width:34px;text-align:center;" });
    const fontPlusBtn = el("button", { text: "A+", title: "Increase summary font size", style: readerBtnStyle });
    const lineHeightBtn = el("button", { title: "Cycle line spacing", style: readerBtnStyle });
    const wordSpacingBtn = el("button", { title: "Cycle word spacing", style: readerBtnStyle });
    const letterSpacingBtn = el("button", { title: "Cycle letter spacing", style: readerBtnStyle });
    const expandBtn = el("button", { title: "Toggle full-window reading size", style: readerBtnStyle });
    let controlsCollapsed = false;
    const toggleControlsBtn = el("button", {
      text: "▴ Hide Controls",
      title: "Collapse top controls for more reading space",
      style: readerBtnStyle,
    });
    const resetReaderBtn = el("button", {
      text: "↺",
      title: "Reset reading style & panel size to defaults",
      style: readerBtnStyle,
    });

    const readerBar = el("div", {
      style: "padding:6px 16px;background:#0e1218;border-bottom:1px solid #1e242c;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:6px;flex-shrink:0;",
    }, [
      el("div", { style: "display:flex;align-items:center;gap:5px;flex-wrap:wrap;" }, [
        el("span", { text: "Reading:", style: "font-size:11px;color:#8b949e;margin-right:2px;" }),
        fontMinusBtn,
        fontSizeLabel,
        fontPlusBtn,
        lineHeightBtn,
        wordSpacingBtn,
        letterSpacingBtn,
      ]),
      el("div", { style: "display:flex;align-items:center;gap:5px;flex-wrap:wrap;" }, [
        toggleControlsBtn,
        expandBtn,
        resetReaderBtn,
      ]),
    ]);

    const liveLogHeader = el("div", {
      style: "font-size:12px;color:#9ecbff;font-weight:600;display:flex;align-items:center;justify-content:space-between;gap:8px;",
    });
    const liveLogPre = el("pre", {
      id: "shorter-live-log-pre",
      style: "margin:0;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;line-height:1.45;color:#9ca3af;max-height:280px;overflow-y:auto;",
    });
    const liveLogBox = el("div", {
      id: "shorter-live-log",
      style: "display:none;flex-direction:column;gap:6px;background:#0a0e14;border:1px solid #26303d;border-radius:8px;padding:10px 12px;margin-bottom:12px;",
    }, [liveLogHeader, liveLogPre]);

    let liveLogLines = [];

    function resetLiveLog() {
      liveLogLines = [];
      liveLogHeader.textContent = "";
      liveLogPre.textContent = "";
      liveLogBox.style.display = "none";
      liveLogBox.style.borderColor = "#26303d";
      liveLogHeader.style.color = "#9ecbff";
    }

    function showLiveLog(headerText, isError) {
      liveLogBox.style.display = "flex";
      liveLogBox.style.borderColor = isError ? "#7f1d1d" : "#26303d";
      liveLogHeader.style.color = isError ? "#fca5a5" : "#9ecbff";
      if (typeof headerText === "string") {
        liveLogHeader.textContent = headerText;
      }
    }

    function hideLiveLog(clear) {
      liveLogBox.style.display = "none";
      if (clear) {
        liveLogLines = [];
        liveLogHeader.textContent = "";
        liveLogPre.textContent = "";
      }
    }

    function appendLiveLog(msg, startedAtMs) {
      const clean = String(msg || "").replace(/\r/g, "").trim();
      if (!clean) return;
      const elapsedSec = startedAtMs ? Math.max(0, Math.floor((Date.now() - startedAtMs) / 1000)) : 0;
      const mm = String(Math.floor(elapsedSec / 60)).padStart(2, "0");
      const ss = String(elapsedSec % 60).padStart(2, "0");
      const entry = `[${mm}:${ss}] ${clean}`;
      liveLogLines.push(entry);
      if (liveLogLines.length > 400) {
        liveLogLines = liveLogLines.slice(liveLogLines.length - 400);
      }
      const preNearBottom = (liveLogPre.scrollHeight - liveLogPre.scrollTop - liveLogPre.clientHeight) < 60;
      liveLogPre.textContent = liveLogLines.join("\n");
      if (preNearBottom) {
        liveLogPre.scrollTop = liveLogPre.scrollHeight;
      }
      if (!isVisible) updatedWhileHidden = true;
    }

    const summaryContent = el("div", {
      style: "white-space:pre-wrap;word-break:break-word;",
      text: "Ready for:\n" + urlToUse + "\n\nPick a chain or provider above, then click '▶ Summarize'.",
    });

    const chatThread = el("div", {
      id: "shorter-chat-thread",
      style: "display:none;flex-direction:column;gap:12px;margin-top:18px;padding-top:14px;border-top:1px solid #262c36;",
    });

    const output = el("div", {
      style: "padding:16px 20px;overflow-y:auto;line-height:1.6;font-size:15px;flex:1;min-height:180px;color:#e6edf3;",
    }, [liveLogBox, summaryContent, chatThread]);

    // Multi-turn Follow-Up Chat bar (revealed once a summary has finished or been loaded from archive)
    const chatInput = el("textarea", {
      id: "shorter-chat-input",
      rows: "1",
      placeholder: "Ask a follow-up question about this video...",
      title: "Enter to send · Shift+Enter for newline",
      style: "flex:1;min-height:34px;max-height:110px;background:#0b0e13;color:#e6edf3;border:1px solid #30363d;border-radius:8px;padding:7px 10px;font-size:13px;font-family:inherit;line-height:1.4;resize:none;box-sizing:border-box;overflow-y:auto;",
    });
    const chatSendBtn = el("button", {
      id: "shorter-chat-send",
      text: "▶ Send",
      style: "background:#238636;color:#fff;border:none;border-radius:7px;padding:7px 13px;font-weight:600;font-size:12px;cursor:pointer;flex-shrink:0;",
    });
    const chatClearBtn = el("button", {
      id: "shorter-chat-clear",
      text: "🗑️ Clear Chat",
      title: "Clear follow-up Q&A turns (keeps the main summary)",
      style: "display:none;background:#21262d;color:#d0d7de;border:1px solid #30363d;border-radius:7px;padding:7px 10px;font-size:12px;cursor:pointer;flex-shrink:0;",
    });
    const chatBar = el("div", {
      id: "shorter-chat-bar",
      style: "display:none;flex-direction:column;gap:5px;padding:9px 16px;border-top:1px solid #262c36;background:#0d1117;flex-shrink:0;",
    }, [
      el("div", { style: "display:flex;align-items:flex-end;gap:8px;" }, [
        chatInput,
        chatSendBtn,
        chatClearBtn,
      ]),
      el("div", {
        text: "💬 Follow-up chat uses the currently selected provider/model & Thinking mode above · Enter to send, Shift+Enter for newline",
        style: "font-size:10px;color:#6e7681;",
      }),
    ]);

    function autoSizeChatInput() {
      chatInput.style.height = "auto";
      chatInput.style.height = Math.min(110, Math.max(34, chatInput.scrollHeight)) + "px";
    }
    chatInput.addEventListener("input", autoSizeChatInput);
    // Isolate key events from YouTube global hotkeys (space, k, f, m, j, l, /) while typing
    for (const evType of ["keydown", "keypress", "keyup"]) {
      chatInput.addEventListener(evType, (e) => {
        if (e.key !== "Escape") e.stopPropagation();
      });
    }
    chatInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
        e.preventDefault();
        sendFollowUp();
      }
    });
    // Also protect prompt editor & AI host input from YouTube keyboard shortcuts
    for (const inp of [promptArea, aiHostInput]) {
      for (const evType of ["keydown", "keypress", "keyup"]) {
        inp.addEventListener(evType, (e) => {
          if (e.key !== "Escape") e.stopPropagation();
        });
      }
    }

    function applyReaderStyle(save) {
      output.style.fontSize = readerPrefs.fontSize + "px";
      output.style.lineHeight = String(readerPrefs.lineHeight);
      output.style.wordSpacing = readerPrefs.wordSpacing ? readerPrefs.wordSpacing + "px" : "normal";
      output.style.letterSpacing = readerPrefs.letterSpacing ? readerPrefs.letterSpacing + "px" : "normal";

      fontSizeLabel.textContent = readerPrefs.fontSize + "px";
      lineHeightBtn.textContent = `↕ Line ${readerPrefs.lineHeight}`;
      wordSpacingBtn.textContent = `↔ Word ${readerPrefs.wordSpacing ? "+" + readerPrefs.wordSpacing + "px" : "0"}`;
      letterSpacingBtn.textContent = `Aa Track ${readerPrefs.letterSpacing ? "+" + readerPrefs.letterSpacing : "0"}`;
      expandBtn.textContent = readerPrefs.expanded ? "◱ Compact" : "⛶ Expand";

      const maxW = Math.max(480, window.innerWidth - 24);
      const maxH = Math.max(360, window.innerHeight - 24);
      if (readerPrefs.expanded) {
        box.style.width = maxW + "px";
        box.style.height = maxH + "px";
      } else {
        const clampedW = Math.min(Math.max(480, readerPrefs.width || DEFAULT_READER_PREFS.width), maxW);
        box.style.width = clampedW + "px";
        if (readerPrefs.height > 0) {
          box.style.height = Math.min(Math.max(360, readerPrefs.height), maxH) + "px";
        } else {
          box.style.height = "";
        }
      }
      if (save) saveReaderPrefs(readerPrefs);
    }

    fontMinusBtn.addEventListener("click", () => {
      readerPrefs.fontSize = Math.max(12, readerPrefs.fontSize - 1);
      applyReaderStyle(true);
    });
    fontPlusBtn.addEventListener("click", () => {
      readerPrefs.fontSize = Math.min(28, readerPrefs.fontSize + 1);
      applyReaderStyle(true);
    });
    lineHeightBtn.addEventListener("click", () => {
      const idx = LINE_HEIGHT_STEPS.indexOf(readerPrefs.lineHeight);
      readerPrefs.lineHeight = LINE_HEIGHT_STEPS[(idx + 1) % LINE_HEIGHT_STEPS.length];
      applyReaderStyle(true);
    });
    wordSpacingBtn.addEventListener("click", () => {
      const idx = WORD_SPACING_STEPS.indexOf(readerPrefs.wordSpacing);
      readerPrefs.wordSpacing = WORD_SPACING_STEPS[(idx + 1) % WORD_SPACING_STEPS.length];
      applyReaderStyle(true);
    });
    letterSpacingBtn.addEventListener("click", () => {
      const idx = LETTER_SPACING_STEPS.indexOf(readerPrefs.letterSpacing);
      readerPrefs.letterSpacing = LETTER_SPACING_STEPS[(idx + 1) % LETTER_SPACING_STEPS.length];
      applyReaderStyle(true);
    });
    expandBtn.addEventListener("click", () => {
      readerPrefs.expanded = !readerPrefs.expanded;
      applyReaderStyle(true);
    });
    toggleControlsBtn.addEventListener("click", () => {
      controlsCollapsed = !controlsCollapsed;
      controls.style.display = controlsCollapsed ? "none" : "block";
      toggleControlsBtn.textContent = controlsCollapsed ? "▾ Show Controls" : "▴ Hide Controls";
    });
    resetReaderBtn.addEventListener("click", () => {
      Object.assign(readerPrefs, DEFAULT_READER_PREFS);
      controlsCollapsed = false;
      controls.style.display = "block";
      toggleControlsBtn.textContent = "▴ Hide Controls";
      applyReaderStyle(true);
    });

    const footer = el("div", {
      style: "padding:6px 16px;border-top:1px solid #21262d;background:#0c0f14;font-size:11px;color:#6e7681;display:flex;justify-content:space-between;align-items:center;border-radius:0 0 12px 12px;flex-shrink:0;",
    });
    const footerVersionText = el("span", { text: `UI v${SCRIPT_VERSION}` });
    const footerRight = el("span", { style: "display:flex;align-items:center;gap:10px;" }, [
      el("span", { text: "↘ Drag corner to resize", style: "color:#6e7681;" }),
      el("a", {
        href: API + "/shorter.user.js",
        target: "_blank",
        text: "⬇ UserScript URL",
        style: "color:#58a6ff;text-decoration:none;",
      }),
    ]);
    footer.appendChild(footerVersionText);
    footer.appendChild(footerRight);

    box.appendChild(header);
    box.appendChild(updateBanner);
    box.appendChild(controls);
    box.appendChild(metaBar);
    box.appendChild(readerBar);
    box.appendChild(output);
    box.appendChild(chatBar);
    box.appendChild(footer);
    overlay.appendChild(box);
    document.body.appendChild(overlay);

    activePanel = {
      videoKey,
      url: urlToUse,
      overlay,
      isVisible: true,
      hide: hideOverlay,
      show: showOverlay,
      destroy: destroyOverlay,
      isBusy: () => isBusy,
      hasContent: () => !!currentSummaryText || chatHistory.length > 0,
    };
    updateFabBadge();

    applyReaderStyle(false);

    // Persist corner-drag resizing (debounced) and clamp to viewport on window resize
    let resizeSaveTimer = null;
    let isInitialResize = true;
    if (typeof ResizeObserver !== "undefined") {
      resizeObs = new ResizeObserver(() => {
        if (isInitialResize) {
          isInitialResize = false;
          return;
        }
        if (!isVisible || overlay.style.display === "none") return;
        if (readerPrefs.expanded) return;
        // Browser CSS `resize: both` sets inline width/height when user drags the corner
        if (!box.style.height && !box.style.width) return;
        clearTimeout(resizeSaveTimer);
        resizeSaveTimer = setTimeout(() => {
          if (!isVisible || overlay.style.display === "none") return;
          const rect = box.getBoundingClientRect();
          if (rect.width >= 480 && rect.height >= 360) {
            const w = Math.round(rect.width);
            const h = Math.round(rect.height);
            const heightChanged = box.style.height && Math.abs(h - (readerPrefs.height || 0)) > 4;
            const widthChanged = Math.abs(w - (readerPrefs.width || 0)) > 4;
            if (widthChanged || heightChanged) {
              readerPrefs.width = w;
              if (box.style.height) readerPrefs.height = h;
              saveReaderPrefs(readerPrefs);
            }
          }
        }, 250);
      });
      resizeObs.observe(box);
    }
    onWinResize = () => {
      if (isVisible && overlay.style.display !== "none") applyReaderStyle(false);
    };
    window.addEventListener("resize", onWinResize);

    onDocKeyDown = (e) => {
      if (!isVisible || isDestroyed) return;
      if (e.key === "Escape") {
        const km = document.getElementById("shorter-keys-modal");
        if (km) {
          km.remove();
        } else {
          hideOverlay();
        }
      }
    };
    document.addEventListener("keydown", onDocKeyDown);

    function getSelectedPromptObj() {
      return promptsCache.find((p) => p.id === promptSel.value) || promptsCache[0] || null;
    }

    function syncTextareaFromSelected() {
      const p = getSelectedPromptObj();
      if (p) promptArea.value = p.text;
    }

    function syncPaidGuardVisibility() {
      const paid = isPaidSelection(targetSel.value);
      paidGuardBox.style.display = paid ? "flex" : "none";
      paidCheckbox.checked = allowPaidThisSession;
    }

    function populateTargetSelector() {
      if (!providersCache) return;
      const providers = providersCache.providers || {};
      const chains = providersCache.chains || {};
      const isOffline = !!providersCache.offline;
      const hasAnyPaidKey = Object.values(providers).some(
        (p) => (p.tier === "paid_key" && p.has_key) || p.active_key_is_paid
      );

      const previous = targetSel.value;
      targetSel.textContent = "";

      if (isOffline) {
        // Offline fault state: expose ONLY unified AI Host / LAN AI
        const localGroup = el("optgroup", { label: "Offline Mode — AI Host / LAN AI Only" });
        const p = providers.ai_host;
        if (p) {
          const badge = p.available ? "🟢" : "⚪";
          const hostTag = p.host ? ` (${p.host}${p.backend ? " · " + p.backend : ""})` : "";
          localGroup.appendChild(el("option", { value: "ai_host", text: `${badge} ${PROVIDER_LABELS.ai_host}${hostTag}` }));
        }
        targetSel.appendChild(localGroup);
        if (targetSel.options.length) {
          targetSel.value = targetSel.options[0].value;
        }
        return;
      }

      // Group 1: Named Chains (text capability)
      const chainGroup = el("optgroup", { label: "Fallback Chains" });
      const preferredChainOrder = ["auto", "fast_reliable", "quality_first", "online_only", "paid_quality"];
      const chainIds = [
        ...preferredChainOrder.filter((id) => chains[id]),
        ...Object.keys(chains).filter((id) => !preferredChainOrder.includes(id)),
      ];

      for (const cid of chainIds) {
        const c = chains[cid];
        if (!c) continue;
        if (c.capability && c.capability !== "text") continue;
        if (c.requires_paid && !hasAnyPaidKey) continue;
        const icon = CHAIN_ICONS[cid] || (c.requires_paid ? "💳" : "🔗");
        chainGroup.appendChild(el("option", {
          value: "chain:" + cid,
          text: `${icon} Chain: ${c.name || cid}`,
        }));
      }
      targetSel.appendChild(chainGroup);

      // Group 2: Individual Providers
      const provGroup = el("optgroup", { label: "Individual Providers" });
      const provIds = [
        ...PROVIDER_ORDER.filter((id) => providers[id]),
        ...Object.keys(providers).filter((id) => !PROVIDER_ORDER.includes(id)),
      ];
      for (const pid of provIds) {
        const p = providers[pid];
        if (!p) continue;
        const badge = p.available ? "🟢" : "⚪";
        let baseLabel = PROVIDER_LABELS[pid] || (p.tier === "paid_key" ? `💳 PAID: ${p.name}` : p.name);
        if (pid === "ai_host" && p.host) {
          baseLabel += ` (${p.host}${p.available && p.backend ? " · " + p.backend : ""})`;
        }
        const suffix = (p.tier === "paid_key" && !baseLabel.includes("PAID"))
          ? " (PAID)"
          : (p.active_key_is_paid && p.tier !== "paid_key" ? " (💳 PAID KEY)" : "");
        provGroup.appendChild(el("option", {
          value: pid,
          text: `${badge} ${baseLabel}${suffix}`,
        }));
      }
      targetSel.appendChild(provGroup);

      // Restore saved non-paid target (never auto-select a paid target on load)
      const saved = normalizeSavedTarget(localStorage.getItem("shorter_target") || "chain:auto");
      const candidate = (previous && previous !== "chain:auto" && [...targetSel.options].some((o) => o.value === previous))
        ? previous
        : saved;

      if ([...targetSel.options].some((o) => o.value === candidate) && !isPaidSelection(candidate)) {
        targetSel.value = candidate;
      } else if ([...targetSel.options].some((o) => o.value === "chain:auto")) {
        targetSel.value = "chain:auto";
      }
    }

    function populateTools() {
      selectedTools = new Set();
      toolsRow.textContent = "";
      if (!providersCache) {
        toolsRow.style.display = "none";
        return;
      }
      const sel = targetSel.value;
      const model = modelSel.value;
      // Only show tools when a specific provider AND specific model are selected (never on chains or ladder)
      if (!sel || sel.startsWith("chain:") || !model) {
        toolsRow.style.display = "none";
        return;
      }
      const p = (providersCache.providers || {})[sel];
      const meta = p && p.model_metadata && p.model_metadata[model];
      const availTools = (meta && Array.isArray(meta.supported_tools)) ? meta.supported_tools : [];

      toolsRow.style.display = "flex";
      if (!availTools.length) {
        toolsRow.appendChild(el("span", {
          text: "🛠 Tools: no built-in tools reported for this model",
          style: "color:#8b949e;font-size:11px;",
        }));
        return;
      }

      toolsRow.appendChild(el("span", {
        text: "🛠 Model Tools (off by default):",
        style: "color:#8b949e;font-size:11px;margin-right:2px;",
      }));

      for (const tool of availTools) {
        const tid = tool.id;
        if (!tid) continue;
        const cb = el("input", {
          type: "checkbox",
          checked: false,
          style: "cursor:pointer;margin:0;",
        });
        const chip = el("label", {
          title: (tool.description || tid) + (tool.source ? ` [${tool.source}]` : ""),
          style: "display:inline-flex;align-items:center;gap:5px;padding:3px 8px;border-radius:999px;border:1px solid #30363d;background:#1b2028;color:#c9d1d9;font-size:11px;cursor:pointer;user-select:none;",
        }, [cb, el("span", { text: tool.label || tid })]);

        cb.addEventListener("change", () => {
          if (cb.checked) {
            selectedTools.add(tid);
            chip.style.borderColor = "#388bfd";
            chip.style.background = "#162d4d";
            chip.style.color = "#e6f1ff";
          } else {
            selectedTools.delete(tid);
            chip.style.borderColor = "#30363d";
            chip.style.background = "#1b2028";
            chip.style.color = "#c9d1d9";
          }
        });
        toolsRow.appendChild(chip);
      }
    }

    function populateModels() {
      modelSel.textContent = "";
      if (!providersCache) return;
      const sel = targetSel.value;

      if (sel.startsWith("chain:")) {
        const cid = sel.slice("chain:".length);
        const c = (providersCache.chains || {})[cid];
        const steps = (c && c.steps) || [];
        modelSel.disabled = true;
        modelSel.appendChild(el("option", {
          value: "",
          text: `Chain (${steps.length} steps)`,
        }));
        chainInfoLine.style.display = "block";
        const preview = steps.slice(0, 6).join(" → ") + (steps.length > 6 ? ` → +${steps.length - 6} more` : "");
        chainInfoLine.textContent = `${c && c.description ? c.description + " | " : ""}Steps: ${preview}`;
      } else {
        modelSel.disabled = false;
        chainInfoLine.style.display = "none";
        const providers = providersCache.providers || {};
        const src = providers[sel] || providersCache[sel];
        const list = (src && src.models) || [];
        const modelMeta = (src && src.model_metadata) || {};
        modelSel.appendChild(el("option", {
          value: "",
          text: src && src.default ? `Default / Ladder (${src.default})` : "Default / Ladder",
        }));
        list.forEach((m) => {
          let label = m;
          if (sel === "ai_host") {
            const meta = modelMeta[m] || {};
            const displayId = meta.model_id || m;
            const tagParts = [meta.backend, meta.host].filter(Boolean);
            if (tagParts.length) {
              label = `${displayId} [${tagParts.join(" @ ")}]`;
            }
          }
          modelSel.appendChild(el("option", { value: m, text: label }));
        });
        const savedM = localStorage.getItem("shorter_model_" + sel);
        if (savedM && list.includes(savedM)) {
          modelSel.value = savedM;
        } else {
          modelSel.value = "";
        }
      }
      syncPaidGuardVisibility();
      syncAiHostRow();
      populateTools();
    }

    function renderSavedHostChips(aiHostInfo) {
      aiHostSavedChips.textContent = "";
      const activeHost = (aiHostInfo && aiHostInfo.host) || "";
      const savedHosts = Array.isArray(aiHostInfo && aiHostInfo.saved_hosts) ? aiHostInfo.saved_hosts : [];
      const chipStyleBase = "display:inline-flex;align-items:center;gap:4px;border-radius:999px;padding:2px 8px;font-size:11px;font-family:monospace;cursor:pointer;border:1px solid #30363d;background:#1b2028;color:#c9d1d9;";

      const quickHosts = ["127.0.0.1"];
      for (const h of savedHosts) {
        if (h && !quickHosts.includes(h)) quickHosts.push(h);
      }

      aiHostSavedChips.appendChild(el("span", {
        text: "Hosts:",
        style: "font-size:11px;color:#8b949e;margin-right:2px;",
      }));

      for (const h of quickHosts) {
        const isCurrent = h === activeHost || (h === "127.0.0.1" && activeHost === "localhost");
        const isSaved = savedHosts.includes(h);
        const btn = el("button", {
          type: "button",
          text: h === "127.0.0.1" ? "127.0.0.1 (local)" : h,
          title: `Probe and switch AI Host to ${h}`,
          style: chipStyleBase + (isCurrent ? "border-color:#388bfd;background:#162d4d;color:#e6f1ff;" : ""),
          onclick: () => {
            aiHostInput.value = h;
            applyAiHost({ host: h });
          },
        });
        const wrap = el("span", { style: "display:inline-flex;align-items:center;gap:2px;" }, [btn]);
        if (isSaved) {
          wrap.appendChild(el("button", {
            type: "button",
            text: "×",
            title: `Remove ${h} from saved hosts`,
            style: "background:none;border:none;color:#8b949e;font-size:12px;cursor:pointer;padding:0 3px;line-height:1;",
            onclick: (e) => {
              e.stopPropagation();
              applyAiHost({ remove_saved_host: h });
            },
          }));
        }
        aiHostSavedChips.appendChild(wrap);
      }
    }

    function syncAiHostRow() {
      const show = targetSel.value === "ai_host";
      aiHostRow.style.display = show ? "flex" : "none";
      if (!show || !providersCache) return;
      const aiInfo = (providersCache.providers || {}).ai_host || providersCache.ai_host || {};
      if (aiInfo.host && document.activeElement !== aiHostInput) {
        aiHostInput.value = aiInfo.host;
      }
      if (aiInfo.ollama_num_ctx) {
        const ctxStr = String(aiInfo.ollama_num_ctx);
        if (![...aiHostNumCtxSel.options].some((o) => o.value === ctxStr)) {
          aiHostNumCtxSel.appendChild(el("option", { value: ctxStr, text: `ctx ${ctxStr}` }));
        }
        aiHostNumCtxSel.value = ctxStr;
      }
      renderSavedHostChips(aiInfo);

      if (aiInfo.available) {
        const count = Array.isArray(aiInfo.models) ? aiInfo.models.length : 0;
        const backends = Array.isArray(aiInfo.backends)
          ? aiInfo.backends.map((b) => {
              const portMatch = String(b.base_url || "").match(/:(\d+)(?:\/|$)/);
              return `${b.backend}${portMatch ? ":" + portMatch[1] : ""}`;
            }).join(" + ")
          : (aiInfo.backend || "connected");
        aiHostStatusSpan.style.color = "#4ade80";
        aiHostStatusSpan.textContent = `🟢 ${aiInfo.host} · ${backends} (${count} model${count === 1 ? "" : "s"})`;
      } else if (aiInfo.host) {
        aiHostStatusSpan.style.color = "#fca5a5";
        aiHostStatusSpan.textContent = `⚪ ${aiInfo.error || "Unreachable (probed :11434 & :1234)"}`;
      } else {
        aiHostStatusSpan.style.color = "#8b949e";
        aiHostStatusSpan.textContent = "Enter host/IP and click Probe";
      }
    }

    async function applyAiHost(payload) {
      aiHostStatusSpan.style.color = "#9ecbff";
      aiHostStatusSpan.textContent = "⏳ Probing :11434 & :1234...";
      aiHostConnectBtn.disabled = true;
      aiHostSaveBtn.disabled = true;
      try {
        const res = await gmFetch("POST", "/ai-host", payload);
        if (!res.ok || res.data.error) {
          aiHostStatusSpan.style.color = "#f87171";
          aiHostStatusSpan.textContent = "❌ " + (res.data.error || "Invalid host");
          return;
        }
        const resolvedHost = res.data.host || "";
        const aiInfo = res.data.provider || {};
        if (resolvedHost) {
          aiHostInput.value = resolvedHost;
          try { localStorage.setItem("shorter_ai_host", resolvedHost); } catch (_) {}
        }
        if (providersCache) {
          providersCache.providers = providersCache.providers || {};
          providersCache.providers.ai_host = aiInfo;
          providersCache.ai_host = aiInfo;
        }
        populateTargetSelector();
        targetSel.value = "ai_host";
        populateModels();
      } catch (e) {
        aiHostStatusSpan.style.color = "#f87171";
        aiHostStatusSpan.textContent = "❌ " + e.message;
      } finally {
        aiHostConnectBtn.disabled = false;
        aiHostSaveBtn.disabled = false;
      }
    }

    aiHostConnectBtn.addEventListener("click", () => applyAiHost({ host: aiHostInput.value.trim() }));
    aiHostSaveBtn.addEventListener("click", () => {
      const h = aiHostInput.value.trim();
      if (!h) return;
      applyAiHost({ host: h, save: true });
    });
    aiHostInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        applyAiHost({ host: aiHostInput.value.trim() });
      }
    });
    aiHostNumCtxSel.addEventListener("change", () => {
      applyAiHost({ ollama_num_ctx: Number(aiHostNumCtxSel.value) });
    });

    targetSel.addEventListener("change", () => {
      // Never persist a paid selection to localStorage
      if (!isPaidSelection(targetSel.value)) {
        localStorage.setItem("shorter_target", targetSel.value);
      }
      populateModels();
    });
    modelSel.addEventListener("change", () => {
      if (!targetSel.value.startsWith("chain:") && !isPaidSelection(targetSel.value)) {
        localStorage.setItem("shorter_model_" + targetSel.value, modelSel.value);
      }
      populateTools();
    });
    langSel.addEventListener("change", () => localStorage.setItem("shorter_lang", langSel.value));

    changesDismissBtn.addEventListener("click", () => {
      if (providersCache && providersCache.changes_ts) {
        try { localStorage.setItem(DISMISSED_CHANGES_KEY, String(providersCache.changes_ts)); } catch (_) {}
      }
      changesBanner.style.display = "none";
    });

    function renderCacheAndChangeNotices() {
      if (!providersCache) return;
      const isOffline = !!providersCache.offline;
      offlineBanner.style.display = isOffline ? "flex" : "none";

      const summary = Array.isArray(providersCache.changes_summary) ? providersCache.changes_summary : [];
      const changesTs = providersCache.changes_ts || 0;
      const dismissedTs = localStorage.getItem(DISMISSED_CHANGES_KEY) || "";
      if (summary.length && String(changesTs) !== dismissedTs) {
        changesText.textContent = "✨ Catalog updated: " + summary.join("  •  ");
        changesBanner.style.display = "flex";
      } else {
        changesBanner.style.display = "none";
      }
    }

    async function loadMeta(selectPromptId, forceProviders, isBackgroundPoll) {
      try {
        const provPath = forceProviders ? "/providers?refresh=1" : "/providers";
        let pRes;
        if (isBackgroundPoll) {
          pRes = await gmFetch("GET", provPath);
        } else {
          const [pResp, prResp] = await Promise.all([gmFetch("GET", provPath), gmFetch("GET", "/prompts")]);
          pRes = pResp;
          promptsCache = prResp.data || [];
        }
        providersCache = pRes.data;

        const srvVer = providersCache.shorter_version || "?";
        const rtrVer = providersCache.router_version || "?";
        const latestScript = providersCache.latest_script_version || SCRIPT_VERSION;

        const verString = `UI v${SCRIPT_VERSION} · Server v${srvVer} · Router v${rtrVer}`;
        versionBadge.textContent = verString;
        footerVersionText.textContent = `${verString} · Catalog ${providersCache.catalog_version || ""}`;

        // Obvious yellow update banner whenever UI script version mismatches server's shorter.user.js
        if (latestScript && latestScript !== "unknown" && latestScript !== SCRIPT_VERSION) {
          updateBanner.style.display = "block";
          updateBanner.textContent = `⚠️ Script outdated (UI v${SCRIPT_VERSION} → Latest v${latestScript}) — Click here to update`;
        } else {
          updateBanner.style.display = "none";
        }

        if (providersCache.whisper && !isBackgroundPoll) {
          populateWhisperOptions(providersCache.whisper);
        }

        const providers = providersCache.providers || {};
        const isOffline = !!providersCache.offline;
        const readyNames = Object.entries(providers)
          .filter(([, p]) => p.available && p.tier !== "paid_key")
          .map(([pid]) => pid);
        const paidReady = !isOffline && Object.values(providers).some((p) => p.tier === "paid_key" && p.has_key);

        let cacheTag = "";
        if (isOffline) {
          cacheTag = "  |  📡 OFFLINE (AI Host / LAN AI only)";
        } else if (providersCache.cache_status === "disk_cache") {
          const ageTxt = formatCacheAge(providersCache.cache_age_seconds);
          cacheTag = `  |  📦 cached${ageTxt ? " " + ageTxt : ""}${providersCache.refreshing ? " · checking online…" : ""}`;
        } else if (providersCache.refreshing) {
          cacheTag = "  |  🔄 refreshing…";
        }

        statusLine.textContent =
          `${isOffline ? "🟠" : "🟢"} Ready (${readyNames.length}): ${readyNames.length ? readyNames.join(", ") : "none"}` +
          (paidReady ? "  |  💳 Paid key available (guarded)" : "") +
          cacheTag;

        renderCacheAndChangeNotices();
        populateTargetSelector();
        populateModels();

        if (!isBackgroundPoll) {
          promptSel.textContent = "";
          promptsCache.forEach((p) => promptSel.appendChild(el("option", { value: p.id, text: p.name })));

          const want = selectPromptId || localStorage.getItem("shorter_prompt");
          if (want && promptsCache.some((p) => p.id === want)) promptSel.value = want;
          syncTextareaFromSelected();
        }

        // If server served disk cache and is refreshing online in background, poll once ready
        if (refreshPollTimer) {
          clearTimeout(refreshPollTimer);
          refreshPollTimer = null;
        }
        if (providersCache.refreshing && refreshPollCount < 4) {
          refreshPollCount += 1;
          refreshPollTimer = setTimeout(() => {
            if (document.getElementById("shorter-overlay")) {
              loadMeta(promptSel.value, false, true);
            }
          }, 2200);
        } else if (!providersCache.refreshing) {
          refreshPollCount = 0;
        }
      } catch (e) {
        statusLine.textContent = "❌ " + e.message;
      }
    }
    loadMeta(null, false, false);

    refreshProvidersBtn.addEventListener("click", () => {
      refreshPollCount = 0;
      statusLine.textContent = "🔄 Refreshing providers...";
      loadMeta(promptSel.value, true, false);
    });
    offlineRetryBtn.addEventListener("click", () => {
      refreshPollCount = 0;
      statusLine.textContent = "🔄 Retrying online providers...";
      loadMeta(promptSel.value, true, false);
    });

    promptSel.addEventListener("change", () => {
      localStorage.setItem("shorter_prompt", promptSel.value);
      syncTextareaFromSelected();
    });

    function buildRoutingPayload() {
      const sel = targetSel.value;
      const needsPaid = isPaidSelection(sel);
      if (needsPaid && !allowPaidThisSession) {
        const confirmed = confirm(
          "Paid API key will be used for THIS SESSION ONLY and resets on page reload.\n\nProceed with this paid request?"
        );
        if (!confirmed) return null;
        allowPaidThisSession = true;
        paidCheckbox.checked = true;
      }

      if (sel.startsWith("chain:")) {
        return {
          target: "auto",
          chain: sel.slice("chain:".length),
          model: null,
          allow_paid: needsPaid ? allowPaidThisSession : false,
        };
      }
      return {
        target: sel,
        chain: null,
        model: modelSel.value || null,
        allow_paid: needsPaid ? allowPaidThisSession : false,
      };
    }

    overwriteBtn.addEventListener("click", async () => {
      const cur = getSelectedPromptObj();
      const text = promptArea.value.trim();
      if (!cur || !text) return;
      const newName = prompt("Keep or rename this prompt:", cur.name);
      if (newName === null) return;
      try {
        const res = await gmFetch("POST", "/prompts", {
          id: cur.id,
          name: newName.trim() || cur.name,
          text,
          overwrite: true,
        });
        if (res.ok) {
          await loadMeta(res.data.id, false);
          overwriteBtn.textContent = "✓ Saved!";
          setTimeout(() => { overwriteBtn.textContent = "💾 Overwrite"; }, 1400);
        }
      } catch (e) { alert(e.message); }
    });

    saveAsBtn.addEventListener("click", async () => {
      const text = promptArea.value.trim();
      if (!text) return alert("Prompt box is empty.");
      const name = prompt("Name for the new prompt:");
      if (!name || !name.trim()) return;
      try {
        const res = await gmFetch("POST", "/prompts", { name: name.trim(), text, overwrite: false });
        if (res.ok) {
          localStorage.setItem("shorter_prompt", res.data.id);
          await loadMeta(res.data.id, false);
          saveAsBtn.textContent = "✓ Added!";
          setTimeout(() => { saveAsBtn.textContent = "➕ Save As New"; }, 1400);
        }
      } catch (e) { alert(e.message); }
    });

    deleteBtn.addEventListener("click", async () => {
      const cur = getSelectedPromptObj();
      if (!cur) return;
      if (!confirm(`Delete prompt "${cur.name}"?`)) return;
      try {
        const res = await gmFetch("DELETE", "/prompts/" + encodeURIComponent(cur.id));
        if (res.ok) await loadMeta(null, false);
      } catch (e) { alert(e.message); }
    });

    craftBtn.addEventListener("click", async () => {
      const mood = promptArea.value.trim();
      if (!mood) return alert("Type your mood or goal into the box first!");
      const routing = buildRoutingPayload();
      if (!routing) return;
      craftBtn.textContent = "⏳ Crafting...";
      try {
        const res = await gmFetch("POST", "/craft-prompt", {
          mood,
          target: routing.target,
          chain: routing.chain,
          model: routing.model,
          allow_paid: routing.allow_paid,
          thinking: getThinkingParam(),
        });
        if (res.data.text) promptArea.value = res.data.text;
        else alert(res.data.error || "Failed to craft prompt");
      } catch (e) { alert(e.message); }
      craftBtn.textContent = "🪄 Craft from Mood";
    });

    copyBtn.addEventListener("click", () => {
      let fullCopy = summaryContent.textContent || "";
      if (liveLogBox.style.display !== "none" && liveLogLines.length > 0) {
        const logBlock = liveLogLines.join("\n");
        fullCopy = fullCopy ? `${fullCopy}\n\n---\nProcess Log:\n${logBlock}` : logBlock;
      }
      if (chatHistory.length > 0) {
        const turnsText = chatHistory
          .map((m) => (m.role === "user" ? `Q: ${m.content}` : `A: ${m.content}`))
          .join("\n\n");
        fullCopy = `${fullCopy}\n\n---\nFollow-Up Chat:\n\n${turnsText}`;
      }
      navigator.clipboard.writeText(fullCopy);
      copyBtn.textContent = "✓ Copied";
      setTimeout(() => { copyBtn.textContent = "📋 Copy Output"; }, 1500);
    });

    // =========================================================================
    // Key Profile Manager Modal (Shared / App / Export for BV100)
    // =========================================================================
    async function openKeysModal() {
      const existing = document.getElementById("shorter-keys-modal");
      if (existing) existing.remove();

      const modalOverlay = el("div", {
        id: "shorter-keys-modal",
        style: "position:fixed;inset:0;background:rgba(0,0,0,0.72);z-index:1000001;display:flex;align-items:center;justify-content:center;font-family:system-ui,sans-serif;padding:12px;box-sizing:border-box;",
        onclick: (e) => { if (e.target === modalOverlay) modalOverlay.remove(); },
      });

      const modalBox = el("div", {
        style: "background:#11141a;color:#eef;border:1px solid #30363d;border-radius:12px;width:680px;max-width:95vw;max-height:88vh;display:flex;flex-direction:column;box-shadow:0 12px 40px rgba(0,0,0,0.8);overflow:hidden;",
      });

      const modalStatus = el("div", {
        style: "font-size:12px;color:#8b949e;padding:6px 16px;background:#0d1117;border-bottom:1px solid #21262d;",
        text: "Loading key profiles...",
      });

      const exportBtn = el("button", {
        text: "📤 Export for BV100",
        title: "Download bv100_keys_export.json (contains raw unmasked keys for Android import)",
        style: "background:#1f6feb;color:#fff;border:none;border-radius:6px;padding:4px 10px;font-size:12px;cursor:pointer;margin-right:10px;",
      });
      const modalCloseBtn = el("button", {
        text: "×",
        style: "background:none;border:none;color:#aaa;font-size:22px;cursor:pointer;line-height:1;",
        onclick: () => modalOverlay.remove(),
      });

      const modalTitle = el("span", {
        text: "🔑 API Keys",
        style: "font-weight:700;font-size:14px;",
      });
      const modalHeader = el("div", {
        style: "padding:10px 16px;border-bottom:1px solid #262c36;display:flex;justify-content:space-between;align-items:center;gap:8px;",
      }, [
        modalTitle,
        el("div", { style: "display:flex;align-items:center;" }, [exportBtn, modalCloseBtn]),
      ]);

      // Add key form
      const bucketSel = el("select", { style: inputStyle + "min-width:150px;" });
      const aliasInput = el("input", {
        type: "text",
        placeholder: "Alias (e.g. Free, Billed)",
        style: inputStyle + "width:140px;",
      });
      const keyInput = el("input", {
        type: "password",
        placeholder: "Paste API key...",
        style: inputStyle + "flex:1;min-width:170px;font-family:monospace;font-size:12px;",
      });
      const scopeSel = el("select", { style: inputStyle }, [
        el("option", { value: "shared", text: "Shared (ai-router)" }),
        el("option", { value: "app", text: "App (shorter only)" }),
      ]);
      const isPaidCb = el("input", { type: "checkbox", checked: false, style: "cursor:pointer;margin:0;" });
      const isPaidLbl = el("label", {
        style: "display:inline-flex;align-items:center;gap:5px;font-size:12px;color:#fde68a;cursor:pointer;user-select:none;",
      }, [isPaidCb, el("span", { text: "💳 Paid (guarded)" })]);
      const addKeyBtn = el("button", {
        text: "➕ Save Key",
        style: "background:#238636;color:#fff;border:none;border-radius:6px;padding:6px 12px;font-size:12px;font-weight:600;cursor:pointer;",
      });

      const addForm = el("div", {
        style: "padding:10px 16px;border-bottom:1px solid #262c36;background:#131820;display:flex;flex-direction:column;gap:7px;",
      }, [
        el("div", { style: "display:flex;gap:6px;flex-wrap:wrap;align-items:center;" }, [
          bucketSel, aliasInput, keyInput,
        ]),
        el("div", { style: "display:flex;gap:10px;flex-wrap:wrap;align-items:center;justify-content:space-between;" }, [
          el("div", { style: "display:flex;gap:10px;align-items:center;flex-wrap:wrap;" }, [scopeSel, isPaidLbl]),
          addKeyBtn,
        ]),
      ]);

      const listBody = el("div", {
        style: "padding:12px 16px;overflow-y:auto;flex:1;display:flex;flex-direction:column;gap:10px;",
      });

      modalBox.appendChild(modalHeader);
      modalBox.appendChild(modalStatus);
      modalBox.appendChild(addForm);
      modalBox.appendChild(listBody);
      modalOverlay.appendChild(modalBox);
      document.body.appendChild(modalOverlay);

      function renderKeysData(kdata) {
        const buckets = Array.isArray(kdata.buckets) ? kdata.buckets : [];
        const profiles = Array.isArray(kdata.profiles) ? kdata.profiles : [];
        const activeByBucket = kdata.active_by_bucket || {};

        const prevBucket = bucketSel.value;
        bucketSel.textContent = "";
        buckets.forEach((b) => {
          bucketSel.appendChild(el("option", { value: b.bucket, text: `${b.bucket} — ${b.name}` }));
        });
        if (prevBucket && buckets.some((b) => b.bucket === prevBucket)) {
          bucketSel.value = prevBucket;
        }

        const isStandalone = kdata.mode === "standalone_env";
        modalTitle.textContent = isStandalone
          ? "🔑 API Keys (.env — Standalone Mode)"
          : "🔑 API Key Profiles (App → Shared → .env)";
        addForm.style.display = isStandalone ? "none" : "flex";
        exportBtn.style.display = isStandalone ? "none" : "inline-block";
        addKeyBtn.disabled = isStandalone;
        exportBtn.disabled = isStandalone;
        modalStatus.textContent = isStandalone
          ? "Standalone .env mode: add free API keys in shorter/.env and restart the server (or use local Ollama / LM Studio with no key). Paid Guard stays session-only."
          : `Stored profiles: ${profiles.length} · Resolution order: App (shorter) → Shared (ai-router) → .env · Paid Guard stays session-only`;
        listBody.textContent = "";

        for (const b of buckets) {
          const bProfiles = profiles.filter((p) => p.bucket === b.bucket);
          const card = el("div", {
            style: "background:#161b22;border:1px solid #2b323b;border-radius:8px;padding:8px 10px;",
          });
          const envBadge = b.has_env_key
            ? el("span", { text: `.env (${b.env_key}) ✓`, style: "font-size:10px;color:#7ee787;background:#132a1d;border:1px solid #2ea043;border-radius:999px;padding:1px 7px;font-family:monospace;" })
            : el("span", { text: b.tier === "no_key" ? "no-key tier" : "no .env key", style: "font-size:10px;color:#8b949e;background:#1b2028;border:1px solid #30363d;border-radius:999px;padding:1px 7px;" });

          const hdr = el("div", {
            style: "display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;margin-bottom:6px;",
          }, [
            el("span", { text: `${PROVIDER_LABELS[b.bucket] || b.name} (${b.bucket})`, style: "font-weight:600;font-size:12px;color:#e6edf3;" }),
            envBadge,
          ]);
          card.appendChild(hdr);

          if (!bProfiles.length) {
            card.appendChild(el("div", {
              text: b.has_env_key ? "Using .env fallback (no KeyStore profiles yet)." : "No saved profiles.",
              style: "font-size:11px;color:#8b949e;",
            }));
          } else {
            for (const p of bProfiles) {
              const isEffectiveActive = activeByBucket[b.bucket] === p.id;
              const row = el("div", {
                style: `display:flex;align-items:center;justify-content:space-between;gap:6px;flex-wrap:wrap;padding:5px 7px;margin-top:4px;border-radius:6px;background:${isEffectiveActive ? "#132236" : "#0d1117"};border:1px solid ${isEffectiveActive ? "#388bfd" : "#21262d"};`,
              });
              const tierBadge = p.isPaid
                ? el("span", { text: "💳 PAID", style: "font-size:10px;color:#fde68a;background:#3b1f14;border:1px solid #d97706;border-radius:999px;padding:1px 6px;font-weight:600;" })
                : el("span", { text: "FREE", style: "font-size:10px;color:#7ee787;background:#132a1d;border:1px solid #2ea043;border-radius:999px;padding:1px 6px;" });
              const scopeBadge = el("span", {
                text: p.scope === "app" ? "App" : "Shared",
                style: `font-size:10px;color:${p.scope === "app" ? "#d2a8ff" : "#9ecbff"};background:#1b2028;border:1px solid #30363d;border-radius:999px;padding:1px 6px;`,
              });

              const left = el("div", { style: "display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:12px;" }, [
                el("span", { text: isEffectiveActive ? "✓ " + p.alias : p.alias, style: `font-weight:${isEffectiveActive ? "700" : "500"};color:${isEffectiveActive ? "#e6f1ff" : "#c9d1d9"};` }),
                el("span", { text: p.key_masked || "••••", style: "font-family:monospace;font-size:11px;color:#8b949e;" }),
                tierBadge,
                scopeBadge,
              ]);

              const actions = el("div", { style: "display:flex;align-items:center;gap:5px;" });
              if (!isEffectiveActive) {
                const useBtn = el("button", {
                  text: "Use",
                  style: "background:#1f6feb;color:#fff;border:none;border-radius:5px;padding:3px 8px;font-size:11px;cursor:pointer;",
                  onclick: async () => {
                    try {
                      const r = await gmFetch("POST", "/keys/active", { bucket: b.bucket, profile_id: p.id, scope: p.scope });
                      if (r.ok) {
                        if (p.isPaid && !allowPaidThisSession) {
                          modalStatus.textContent = `Switched ${b.bucket} to PAID profile '${p.alias}' — Paid Guard remains active until confirmed for this session.`;
                        }
                        renderKeysData(r.data.keys);
                        loadMeta(promptSel.value, true, false);
                      } else {
                        alert((r.data && r.data.error) || "Failed to switch active key");
                      }
                    } catch (e) { alert(e.message); }
                  },
                });
                actions.appendChild(useBtn);
              }
              const delBtn = el("button", {
                text: "🗑️",
                title: "Delete this key profile",
                style: "background:#3b1a1c;color:#f87171;border:1px solid #5c2629;border-radius:5px;padding:3px 7px;font-size:11px;cursor:pointer;",
                onclick: async () => {
                  if (!confirm(`Delete key profile "${p.alias}" (${b.bucket})?`)) return;
                  try {
                    const r = await gmFetch("DELETE", `/keys/${encodeURIComponent(p.id)}?scope=${encodeURIComponent(p.scope)}`);
                    if (r.ok) {
                      renderKeysData(r.data.keys);
                      loadMeta(promptSel.value, true, false);
                    } else {
                      alert((r.data && r.data.error) || "Failed to delete key");
                    }
                  } catch (e) { alert(e.message); }
                },
              });
              actions.appendChild(delBtn);
              row.appendChild(left);
              row.appendChild(actions);
              card.appendChild(row);
            }
          }
          listBody.appendChild(card);
        }
      }

      async function reloadKeysModal() {
        try {
          const r = await gmFetch("GET", "/keys");
          if (r.ok) renderKeysData(r.data);
          else modalStatus.textContent = "❌ " + ((r.data && r.data.error) || "Failed to load keys");
        } catch (e) {
          modalStatus.textContent = "❌ " + e.message;
        }
      }

      addKeyBtn.addEventListener("click", async () => {
        const bucket = bucketSel.value;
        const keyVal = keyInput.value.trim();
        if (!bucket || !keyVal) {
          alert("Select a provider bucket and paste an API key.");
          return;
        }
        addKeyBtn.disabled = true;
        try {
          const r = await gmFetch("POST", "/keys", {
            bucket,
            key: keyVal,
            alias: aliasInput.value.trim(),
            isPaid: !!isPaidCb.checked,
            scope: scopeSel.value,
            set_active: true,
          });
          if (r.ok) {
            keyInput.value = "";
            aliasInput.value = "";
            isPaidCb.checked = false;
            renderKeysData(r.data.keys);
            loadMeta(promptSel.value, true, false);
          } else {
            alert((r.data && r.data.error) || "Failed to save key");
          }
        } catch (e) {
          alert(e.message);
        } finally {
          addKeyBtn.disabled = false;
        }
      });

      exportBtn.addEventListener("click", async () => {
        const ok = confirm(
          "⚠️ SECURITY WARNING:\n\nbv100_keys_export.json will contain your RAW unmasked API keys so you can import them into BV100 on Android.\n\nKeep the file private and delete it after importing.\n\nDownload export now?"
        );
        if (!ok) return;
        try {
          const r = await gmFetch("POST", "/keys/export", { scope: "all" });
          if (!r.ok) {
            alert((r.data && r.data.error) || "Export failed");
            return;
          }
          const blob = new Blob([JSON.stringify(r.data, null, 2)], { type: "application/json" });
          const dlUrl = URL.createObjectURL(blob);
          const a = document.createElement("a");
          a.href = dlUrl;
          a.download = "bv100_keys_export.json";
          document.body.appendChild(a);
          a.click();
          a.remove();
          setTimeout(() => URL.revokeObjectURL(dlUrl), 1000);
          modalStatus.textContent = "📤 Downloaded bv100_keys_export.json (contains raw keys — delete after Android import).";
        } catch (e) {
          alert(e.message);
        }
      });

      reloadKeysModal();
    }
    keysBtn.addEventListener("click", openKeysModal);

    function setBusyState(busy) {
      isBusy = !!busy;
      runBtn.disabled = isBusy;
      forceBtn.disabled = isBusy;
      transBtn.disabled = isBusy;
      chatSendBtn.disabled = isBusy;
      chatClearBtn.disabled = isBusy;
      const opacity = isBusy ? "0.65" : "1";
      runBtn.style.opacity = opacity;
      forceBtn.style.opacity = opacity;
      transBtn.style.opacity = opacity;
      chatSendBtn.style.opacity = opacity;
      updateFabBadge();
    }

    function resetChatState() {
      chatHistory = [];
      currentSummaryText = "";
      currentSummaryContext = null;
      chatThread.textContent = "";
      chatThread.style.display = "none";
      chatBar.style.display = "none";
      chatClearBtn.style.display = "none";
      chatInput.value = "";
      autoSizeChatInput();
    }

    chatClearBtn.addEventListener("click", () => {
      if (isBusy) return;
      chatHistory = [];
      chatThread.textContent = "";
      chatThread.style.display = "none";
      chatClearBtn.style.display = "none";
      updateFabBadge();
    });

    function formatModelBadgeText(d) {
      const usedProvider = d.provider_used || d.provider || "unknown";
      const usedModel = d.model_used || d.model || "unknown";
      const providerTag = (usedProvider === "ai_host" && (d.backend || d.host))
        ? `ai_host (${[d.backend, d.host].filter(Boolean).join(" @ ")})`
        : usedProvider;
      const usedTools = (Array.isArray(d.tools_used) && d.tools_used.length)
        ? ` [🛠 ${d.tools_used.join(", ")}]`
        : "";
      return `🤖 ${providerTag} / ${usedModel}${usedTools}${d.cached ? " (cached)" : ""}`;
    }

    function renderCompletedSummary(d, runMeta) {
      metaBar.textContent = "";
      metaBar.style.display = "flex";
      metaBar.style.justifyContent = "space-between";
      metaBar.style.alignItems = "center";
      metaBar.style.flexWrap = "wrap";
      metaBar.style.gap = "8px";

      const badge = el("span", {
        text: formatModelBadgeText(d),
        style: "background:#1f3a5f;color:#9ecbff;border:1px solid #305a8c;border-radius:6px;padding:2px 8px;font-weight:600;font-family:monospace;font-size:11px;",
      });
      const notes = (d.fallback_notes && d.fallback_notes.length) ? ` • fallbacks: ${d.fallback_notes.join(", ")}` : "";
      const leftInfo = el("div", { style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;" }, [
        badge,
        el("span", {
          text: `${(d.meta && d.meta.title) || ""} • ${(d.meta && d.meta.method) || ""}${notes}`,
          style: "color:#8b949e;",
        }),
      ]);
      metaBar.appendChild(leftInfo);

      const rightLinks = [];
      if (d.audio_file) {
        rightLinks.push(el("a", {
          href: API + "/archive/files/" + d.audio_file,
          target: "_blank",
          text: "🔊 Open Audio",
          style: "color:#c084fc;text-decoration:none;",
        }));
      }
      if (d.transcript_file) {
        rightLinks.push(el("a", {
          href: API + "/archive/files/" + d.transcript_file,
          target: "_blank",
          text: "📄 Open Saved Transcript",
          style: "color:#58a6ff;text-decoration:none;",
        }));
      }
      if (rightLinks.length) {
        metaBar.appendChild(el("div", { style: "display:flex;align-items:center;gap:12px;flex-wrap:wrap;" }, rightLinks));
      }
      if (typeof d.summary === "string") {
        summaryContent.textContent = d.summary;
      }

      const isTranscriptOnly = !!(runMeta && runMeta.transcriptOnly);
      if (!isTranscriptOnly && typeof d.summary === "string" && d.summary.trim()) {
        currentSummaryText = d.summary;
        currentSummaryContext = {
          prompt_id: (runMeta && runMeta.prompt_id) || promptSel.value,
          prompt_text: (runMeta && runMeta.prompt_text) || promptArea.value.trim(),
          lang: (runMeta && runMeta.lang) || langSel.value,
          meta: d.meta || null,
          transcript_file: d.transcript_file || null,
        };
        chatBar.style.display = "flex";
        chatClearBtn.style.display = chatHistory.length > 0 ? "inline-block" : "none";
      }
      if (!isVisible) updatedWhileHidden = true;
      updateFabBadge();
    }

    async function runRequest(opts) {
      const routing = opts.transcriptOnly
        ? { target: "auto", chain: null, model: null, allow_paid: false }
        : buildRoutingPayload();
      if (!routing) return;

      const myRunSeq = ++activeRunSeq;
      stopWindupTimer();
      abortActiveStream();
      resetChatState();
      resetLiveLog();
      summaryContent.textContent = "";
      setBusyState(true);
      metaBar.style.display = "none";

      const activeTools = (!opts.transcriptOnly && !routing.chain && routing.model)
        ? [...selectedTools]
        : [];
      const doForceRetranscribe = !!forceRetranscribeCb.checked;
      if (doForceRetranscribe) {
        forceRetranscribeCb.checked = false;
        updateWhisperToggleLabel();
      }

      const payload = {
        url: urlToUse,
        lang: langSel.value,
        target: routing.target,
        chain: routing.chain,
        model: routing.model,
        allow_paid: routing.allow_paid,
        thinking: getThinkingParam(),
        tools: activeTools,
        whisper_model: whisperModelSel.value || null,
        whisper_multilingual: whisperLangModeSel.value === "multi",
        force_retranscribe: doForceRetranscribe,
        prompt_id: promptSel.value,
        prompt_text: promptArea.value.trim(),
        transcript_only: !!opts.transcriptOnly,
        force_refresh: !!opts.force || doForceRetranscribe,
      };
      const runMeta = {
        transcriptOnly: !!opts.transcriptOnly,
        prompt_id: payload.prompt_id,
        prompt_text: payload.prompt_text,
        lang: payload.lang,
      };

      const startedAt = Date.now();
      const spinnerFrames = ["⏳", "⌛"];
      let spinIdx = 0;
      let currentStageLabel = "Reading transcript / warming up";
      let currentTargetLabel = routing.model || routing.chain || routing.target || "auto";
      let receivedFirstDelta = false;
      let streamedText = "";
      let streamDoneData = null;
      let streamErrorData = null;

      function isStale() {
        return isDestroyed || myRunSeq !== activeRunSeq;
      }

      function renderWindupStatus() {
        if (receivedFirstDelta || isStale()) return;
        const elapsedSec = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        const icon = spinnerFrames[spinIdx % spinnerFrames.length];
        spinIdx += 1;
        showLiveLog(`${icon} ${currentStageLabel} [${currentTargetLabel}]... (${elapsedSec}s)`, false);
      }
      renderWindupStatus();
      windupTimer = setInterval(renderWindupStatus, 1000);

      // Extract YouTube CCs directly from the authenticated browser tab to bypass server IP/bot blocks
      if (!doForceRetranscribe && location.hostname.includes("youtube.com") && extractYouTubeVideoId(urlToUse)) {
        currentStageLabel = "Reading browser captions";
        appendLiveLog("[UI] Checking browser YouTube captions...", startedAt);
        renderWindupStatus();
        const clientTranscript = await extractBrowserYouTubeTranscript(urlToUse);
        if (isStale()) return;
        if (clientTranscript && clientTranscript.text) {
          payload.client_transcript = clientTranscript;
          appendLiveLog(
            `[UI] Extracted browser captions (${clientTranscript.lang}, ${clientTranscript.text.length} chars) — sending to server.`,
            startedAt
          );
        } else {
          appendLiveLog("[UI] No browser captions found; server will extract transcript (yt-dlp / Whisper).", startedAt);
        }
        currentStageLabel = "Reading transcript / warming up";
        renderWindupStatus();
      } else if (doForceRetranscribe) {
        appendLiveLog(
          `[UI] Force Whisper re-transcribe enabled (model=${payload.whisper_model || "default"}, ${payload.whisper_multilingual ? "multilingual" : "single-language"}).`,
          startedAt
        );
      }

      function preserveLogsOnFailure(errMsg) {
        const elapsedSec = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        if (errMsg) appendLiveLog(`[UI] Failed: ${errMsg}`, startedAt);
        showLiveLog(`❌ Process failed after ${elapsedSec}s — log preserved below`, true);
        summaryContent.textContent = "❌ Error: " + (errMsg || "Unknown error");
      }

      try {
        await gmStreamPost("/summary-stream", payload, (evName, evData) => {
          if (isStale()) return;
          if (evName === "log" && evData && typeof evData === "object") {
            if (evData.message) {
              appendLiveLog(evData.message, startedAt);
              if (/\[WHISPER\]\s*Downloading/i.test(evData.message) || /^\[yt-dlp\]/i.test(evData.message)) {
                currentStageLabel = "Downloading audio";
              } else if (/\[WHISPER\]\s*Loading|Switching/i.test(evData.message)) {
                currentStageLabel = "Loading Whisper model";
              } else if (/\[WHISPER\]\s*(Transcribing|Starting speech|\[)/i.test(evData.message)) {
                currentStageLabel = "Transcribing audio with Whisper";
              }
              if (!receivedFirstDelta) renderWindupStatus();
            }
          } else if (evName === "status" && evData && typeof evData === "object") {
            const prov = evData.provider || "";
            const mod = evData.model || "";
            if (prov || mod) {
              currentTargetLabel = [prov, mod].filter(Boolean).join("/");
            }
            if (evData.stage === "fallback") {
              currentStageLabel = "Falling back to";
            } else if (evData.message && /extract/i.test(evData.message)) {
              currentStageLabel = "Extracting transcript / preparing";
            } else {
              currentStageLabel = "Reading transcript / warming up";
            }
            renderWindupStatus();
          } else if (evName === "delta" && evData && typeof evData.text === "string") {
            if (!receivedFirstDelta) {
              receivedFirstDelta = true;
              stopWindupTimer();
              hideLiveLog(false);
              summaryContent.textContent = "";
            }
            const nearBottom = isVisible && (output.scrollHeight - output.scrollTop - output.clientHeight) < 80;
            streamedText += evData.text;
            summaryContent.textContent = streamedText;
            if (!isVisible) updatedWhileHidden = true;
            if (nearBottom) output.scrollTop = output.scrollHeight;
          } else if (evName === "done" && evData && typeof evData === "object") {
            stopWindupTimer();
            streamDoneData = evData;
            hideLiveLog(true);
            renderCompletedSummary(evData, runMeta);
          } else if (evName === "error" && evData && typeof evData === "object") {
            stopWindupTimer();
            streamErrorData = evData;
            preserveLogsOnFailure(evData.error || "Unknown error");
            loadMeta(promptSel.value, false, true);
          }
        }, (abortFn) => {
          activeAbortFn = abortFn;
        });

        activeAbortFn = null;
        if (isStale()) return;
        stopWindupTimer();
        if (streamDoneData || streamErrorData) {
          return;
        }
        // Fallback if server closed stream without SSE events (e.g. older server or stripped SSE)
        throw Object.assign(new Error("Empty SSE stream"), { eventCount: 0 });
      } catch (streamErr) {
        activeAbortFn = null;
        stopWindupTimer();
        if (isStale() || (streamErr && streamErr.aborted)) return;
        // Cleanly fall back to POST /summary only if no SSE events were received yet
        if (!receivedFirstDelta && !streamErrorData && (!streamErr || !streamErr.eventCount)) {
          appendLiveLog("[UI] Streaming unavailable; falling back to POST /summary...", startedAt);
          showLiveLog("⏳ Extracting transcript & running AI (standard endpoint)...", false);
          try {
            const res = await gmFetch("POST", "/summary", payload);
            if (isStale()) return;
            if (!res.ok || res.data.error) {
              preserveLogsOnFailure((res.data && res.data.error) || "Unknown error");
              loadMeta(promptSel.value, false, true);
              return;
            }
            hideLiveLog(true);
            renderCompletedSummary(res.data, runMeta);
            return;
          } catch (fallbackErr) {
            if (isStale()) return;
            preserveLogsOnFailure(fallbackErr.message);
            return;
          }
        }
        preserveLogsOnFailure(streamErr && streamErr.message ? streamErr.message : String(streamErr));
      } finally {
        if (!isStale()) {
          setBusyState(false);
        }
      }
    }

    async function sendFollowUp() {
      const question = chatInput.value.trim();
      if (!question || isBusy || !currentSummaryText) return;

      const routing = buildRoutingPayload();
      if (!routing) return;

      const myRunSeq = ++activeRunSeq;
      stopWindupTimer();
      abortActiveStream();
      setBusyState(true);

      chatInput.value = "";
      autoSizeChatInput();

      chatThread.style.display = "flex";

      // Render User Question card
      const userTurnEl = el("div", {
        style: "background:#162336;border:1px solid #264266;border-radius:9px;padding:10px 13px;",
      }, [
        el("div", {
          text: "🙋 You",
          style: "font-size:11px;font-weight:700;color:#93c5fd;margin-bottom:4px;letter-spacing:0.2px;",
        }),
        el("div", {
          text: question,
          style: "white-space:pre-wrap;word-break:break-word;color:#eef6ff;",
        }),
      ]);
      chatThread.appendChild(userTurnEl);

      // Render Assistant Answer card
      const assistantBadge = el("span", {
        text: "🤖 Thinking...",
        style: "font-size:11px;font-weight:600;color:#9ecbff;background:#1f3a5f;border:1px solid #305a8c;border-radius:6px;padding:1px 7px;font-family:monospace;",
      });
      const assistantNotes = el("span", {
        style: "font-size:11px;color:#8b949e;",
      });
      const assistantLogPre = el("pre", {
        style: "display:none;margin:6px 0 0;padding:7px 9px;background:#0a0e14;border:1px solid #26303d;border-radius:6px;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;line-height:1.4;color:#9ca3af;max-height:160px;overflow-y:auto;",
      });
      const assistantBody = el("div", {
        style: "white-space:pre-wrap;word-break:break-word;color:#e6edf3;margin-top:6px;",
      });
      const assistantTurnEl = el("div", {
        style: "background:#141922;border:1px solid #2b3440;border-radius:9px;padding:10px 13px;",
      }, [
        el("div", {
          style: "display:flex;align-items:center;gap:8px;flex-wrap:wrap;",
        }, [assistantBadge, assistantNotes]),
        assistantLogPre,
        assistantBody,
      ]);
      chatThread.appendChild(assistantTurnEl);
      if (isVisible) {
        output.scrollTop = output.scrollHeight;
      } else {
        updatedWhileHidden = true;
      }

      const activeTools = (!routing.chain && routing.model) ? [...selectedTools] : [];
      const priorTurns = chatHistory.map((m) => ({ role: m.role, content: m.content }));
      const payload = {
        url: urlToUse,
        lang: langSel.value,
        target: routing.target,
        chain: routing.chain,
        model: routing.model,
        allow_paid: routing.allow_paid,
        thinking: getThinkingParam(),
        tools: activeTools,
        prompt_id: (currentSummaryContext && currentSummaryContext.prompt_id) || promptSel.value,
        prompt_text: (currentSummaryContext && currentSummaryContext.prompt_text) || promptArea.value.trim(),
        initial_summary: currentSummaryText,
        messages: [
          { role: "assistant", content: currentSummaryText },
          ...priorTurns,
          { role: "user", content: question },
        ],
        follow_up: question,
      };

      const startedAt = Date.now();
      const spinnerFrames = ["⏳", "⌛"];
      let spinIdx = 0;
      let currentStageLabel = "Loading transcript / warming up";
      let currentTargetLabel = routing.model || routing.chain || routing.target || "auto";
      let receivedFirstDelta = false;
      let streamedText = "";
      let streamDoneData = null;
      let streamErrorData = null;
      let followupLogLines = [];

      function appendFollowupLog(msg) {
        const clean = String(msg || "").replace(/\r/g, "").trim();
        if (!clean) return;
        const elapsedSec = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        const mm = String(Math.floor(elapsedSec / 60)).padStart(2, "0");
        const ss = String(elapsedSec % 60).padStart(2, "0");
        followupLogLines.push(`[${mm}:${ss}] ${clean}`);
        if (followupLogLines.length > 200) followupLogLines = followupLogLines.slice(-200);
        assistantLogPre.textContent = followupLogLines.join("\n");
        if (!receivedFirstDelta) {
          assistantLogPre.style.display = "block";
          assistantLogPre.scrollTop = assistantLogPre.scrollHeight;
        }
      }

      function isStale() {
        return isDestroyed || myRunSeq !== activeRunSeq;
      }

      function renderFollowupWindup() {
        if (receivedFirstDelta || isStale()) return;
        const elapsedSec = Math.max(0, Math.floor((Date.now() - startedAt) / 1000));
        const icon = spinnerFrames[spinIdx % spinnerFrames.length];
        spinIdx += 1;
        assistantBadge.textContent = `🤖 ${currentTargetLabel}`;
        assistantBody.textContent = `${icon} ${currentStageLabel} [${currentTargetLabel}]... (${elapsedSec}s)`;
      }

      function finalizeFollowupSuccess(d) {
        assistantLogPre.style.display = "none";
        assistantLogPre.textContent = "";
        followupLogLines = [];
        const finalAnswer = (typeof d.answer === "string" && d.answer)
          ? d.answer
          : ((typeof d.summary === "string" && d.summary) ? d.summary : streamedText);
        assistantBadge.textContent = formatModelBadgeText(d);
        if (d.fallback_notes && d.fallback_notes.length) {
          assistantNotes.textContent = `fallbacks: ${d.fallback_notes.join(", ")}`;
        }
        assistantBody.textContent = finalAnswer;
        chatHistory.push({ role: "user", content: question });
        chatHistory.push({
          role: "assistant",
          content: finalAnswer,
          provider: d.provider_used || d.provider,
          model: d.model_used || d.model,
        });
        chatClearBtn.style.display = "inline-block";
        if (isVisible) {
          const nearBottom = (output.scrollHeight - output.scrollTop - output.clientHeight) < 120;
          if (nearBottom) output.scrollTop = output.scrollHeight;
        } else {
          updatedWhileHidden = true;
        }
        updateFabBadge();
      }

      function finalizeFollowupError(msg) {
        assistantBadge.textContent = "❌ Error";
        assistantBadge.style.background = "#3b1a1c";
        assistantBadge.style.color = "#fca5a5";
        assistantBadge.style.borderColor = "#5c2629";
        if (followupLogLines.length > 0) {
          assistantLogPre.style.display = "block";
          assistantLogPre.style.borderColor = "#7f1d1d";
        }
        assistantBody.textContent = "❌ Error: " + (msg || "Unknown error");
        if (!isVisible) updatedWhileHidden = true;
      }

      renderFollowupWindup();
      windupTimer = setInterval(renderFollowupWindup, 1000);

      try {
        await gmStreamPost("/summary-stream", payload, (evName, evData) => {
          if (isStale()) return;
          if (evName === "log" && evData && typeof evData === "object") {
            if (evData.message) appendFollowupLog(evData.message);
          } else if (evName === "status" && evData && typeof evData === "object") {
            const prov = evData.provider || "";
            const mod = evData.model || "";
            if (prov || mod) {
              currentTargetLabel = [prov, mod].filter(Boolean).join("/");
            }
            if (evData.stage === "fallback") {
              currentStageLabel = "Falling back to";
            } else if (evData.message && /transcript/i.test(evData.message)) {
              currentStageLabel = "Loading transcript context";
            } else {
              currentStageLabel = "Warming up";
            }
            renderFollowupWindup();
          } else if (evName === "delta" && evData && typeof evData.text === "string") {
            if (!receivedFirstDelta) {
              receivedFirstDelta = true;
              stopWindupTimer();
              assistantLogPre.style.display = "none";
              assistantBody.textContent = "";
            }
            const nearBottom = isVisible && (output.scrollHeight - output.scrollTop - output.clientHeight) < 80;
            streamedText += evData.text;
            assistantBody.textContent = streamedText;
            if (!isVisible) updatedWhileHidden = true;
            if (nearBottom) output.scrollTop = output.scrollHeight;
          } else if (evName === "done" && evData && typeof evData === "object") {
            stopWindupTimer();
            streamDoneData = evData;
            finalizeFollowupSuccess(evData);
          } else if (evName === "error" && evData && typeof evData === "object") {
            stopWindupTimer();
            streamErrorData = evData;
            finalizeFollowupError(evData.error || "Unknown error");
            loadMeta(promptSel.value, false, true);
          }
        }, (abortFn) => {
          activeAbortFn = abortFn;
        });

        activeAbortFn = null;
        if (isStale()) return;
        stopWindupTimer();
        if (streamDoneData || streamErrorData) {
          return;
        }
        throw Object.assign(new Error("Empty SSE stream"), { eventCount: 0 });
      } catch (streamErr) {
        activeAbortFn = null;
        stopWindupTimer();
        if (isStale() || (streamErr && streamErr.aborted)) return;
        if (!receivedFirstDelta && !streamErrorData && (!streamErr || !streamErr.eventCount)) {
          assistantBody.textContent = "⏳ Waiting for follow-up response...\n(Using standard non-streaming endpoint)";
          try {
            const res = await gmFetch("POST", "/summary", payload);
            if (isStale()) return;
            if (!res.ok || res.data.error) {
              finalizeFollowupError((res.data && res.data.error) || "Unknown error");
              loadMeta(promptSel.value, false, true);
              return;
            }
            finalizeFollowupSuccess(res.data);
            return;
          } catch (fallbackErr) {
            if (isStale()) return;
            finalizeFollowupError(fallbackErr.message);
            return;
          }
        }
        finalizeFollowupError(streamErr && streamErr.message ? streamErr.message : String(streamErr));
      } finally {
        if (!isStale()) {
          setBusyState(false);
          if (isVisible) {
            try { chatInput.focus(); } catch (_) {}
          }
        }
      }
    }

    chatSendBtn.addEventListener("click", sendFollowUp);
    runBtn.addEventListener("click", () => runRequest({}));
    forceBtn.addEventListener("click", () => runRequest({ force: true }));
    transBtn.addEventListener("click", () => runRequest({ transcriptOnly: true }));
  }

  function injectFloatingButton() {
    if (document.getElementById("shorter-fab")) return;
    const fab = el("button", {
      id: "shorter-fab",
      text: "⚡ Shorter",
      style: "position:fixed;bottom:18px;right:18px;z-index:99999;background:#1f6feb;color:#fff;border:1px solid rgba(255,255,255,0.25);border-radius:20px;padding:8px 14px;font-weight:700;font-size:13px;cursor:pointer;box-shadow:0 4px 14px rgba(0,0,0,0.45);",
      onclick: () => openPanel(window.location.href),
    });
    document.body.appendChild(fab);
    updateFabBadge();
  }

  function injectYouTubeCards() {
    if (!location.hostname.includes("youtube.com")) return;
    const cards = document.querySelectorAll("ytd-rich-item-renderer, ytd-video-renderer, ytd-grid-video-renderer, ytd-compact-video-renderer");
    for (const card of cards) {
      if (card.querySelector(".shorter-card-btn")) continue;
      const link = card.querySelector('a[href*="/watch?v="]');
      if (!link) continue;
      const fullUrl = new URL(link.getAttribute("href"), location.origin).href;
      const target = card.querySelector("#details") || card.querySelector("#meta") || card;
      const btn = el("button", {
        class: "shorter-card-btn",
        text: "⚡ Summary",
        style: "background:rgba(31,111,235,0.85);color:#fff;border:none;border-radius:10px;padding:2px 9px;font-size:11px;font-weight:600;cursor:pointer;margin-top:4px;z-index:50;",
        onclick: (e) => { e.preventDefault(); e.stopPropagation(); openPanel(fullUrl); },
      });
      target.appendChild(btn);
    }
  }

  window.addEventListener("yt-navigate-finish", checkSpaNavigation);
  window.addEventListener("popstate", checkSpaNavigation);

  let timer = null;
  const obs = new MutationObserver(() => {
    clearTimeout(timer);
    timer = setTimeout(() => { checkSpaNavigation(); injectFloatingButton(); injectYouTubeCards(); }, 400);
  });
  obs.observe(document.body, { childList: true, subtree: true });
  injectFloatingButton();
  injectYouTubeCards();
})();
