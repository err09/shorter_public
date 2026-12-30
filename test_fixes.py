import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests

import llm_router
import server
import transcript_manager


class FakeStreamResponse:
    def __init__(self, status_code=200, lines=None, text=""):
        self.status_code = status_code
        self._lines = lines or []
        self.text = text
        self.closed = False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}: {self.text}")

    def iter_lines(self, decode_unicode=True):
        for line in self._lines:
            yield line if decode_unicode else line.encode("utf-8")

    def close(self):
        self.closed = True


class TestCeskaTelevizeSubtitles(unittest.TestCase):
    def test_find_vtt_urls_prefers_vtt_and_srt_over_json(self):
        api_streams = [
            {
                "url": "https://cdn.ct.cz/video/master.m3u8",
                "subtitles": [
                    {"format": "json", "url": "https://cdn.ct.cz/subtitles/3b23c260.json?token=abc"},
                    {"format": "srt", "url": "https://cdn.ct.cz/subtitles/3b23c260.srt?token=abc"},
                    {"format": "vtt", "url": "https://cdn.ct.cz/subtitles/3b23c260.vtt?token=abc"},
                    {"format": "vtt", "url": "https://cdn.ct.cz/subtitles/3b23c260.vtt?token=abc"},
                ],
            }
        ]
        urls = transcript_manager._find_vtt_urls(api_streams)
        self.assertEqual(
            urls,
            [
                "https://cdn.ct.cz/subtitles/3b23c260.vtt?token=abc",
                "https://cdn.ct.cz/subtitles/3b23c260.srt?token=abc",
                "https://cdn.ct.cz/subtitles/3b23c260.json?token=abc",
            ],
        )

    def test_parse_json_subtitles_cleans_html_and_deduplicates_adjacent(self):
        payload = json.dumps(
            {
                "fps": 25,
                "title": None,
                "subtitles": [
                    {"id": 1, "fromTime": "00:00:01,000", "toTime": "00:00:03,000", "text": "<i>Dobrý den</i>\na vítejte &amp; těší mě."},
                    {"id": 2, "fromTime": "00:00:03,000", "toTime": "00:00:05,000", "text": "<b>Stejná věta</b>\nStejná věta"},
                    {"id": 3, "fromTime": "00:00:05,000", "toTime": "00:00:07,000", "text": "Stejná věta"},
                    {"id": 4, "fromTime": "00:00:07,000", "toTime": "00:00:09,000", "text": "   "},
                    {"id": 5, "fromTime": "00:00:09,000", "toTime": "00:00:11,000", "text": "Další řádek."},
                ],
            },
            ensure_ascii=False,
        )
        parsed = transcript_manager._parse_vtt_or_srt_text(payload)
        self.assertEqual(
            parsed,
            "Dobrý den a vítejte & těší mě.\nStejná věta\nDalší řádek.",
        )

    def test_parse_real_archived_ct_json_fixture(self):
        fixture = Path(__file__).resolve().parent / "archive" / "ct_226411030561122_transcript.txt"
        if not fixture.exists():
            self.skipTest("Optional local archive fixture not present in clean checkout")
        raw = fixture.read_text(encoding="utf-8")
        json_part = raw.split("=" * 60, 1)[1].strip()
        parsed = transcript_manager._parse_vtt_or_srt_text(json_part)

        self.assertNotIn('"rawStlData"', parsed)
        self.assertNotIn('"fromTime"', parsed)
        self.assertNotIn('"subtitles":[', parsed)
        self.assertIn("Nedělní poledne je v ČT už tradičně prostorem pro politiku,", parsed)
        # Adjacent duplicate cues (id 235 & 236 in the real fixture) must be deduplicated
        dup_line = "že ministerstvo se rozhodlo je úplně ideální ř n."
        self.assertEqual(parsed.count(dup_line), 1)
        # Should be dramatically smaller than raw 174 KB JSON
        self.assertLess(len(parsed), len(json_part) * 0.5)

    def test_parse_standard_vtt_still_works(self):
        vtt = (
            "WEBVTT\nKind: captions\nLanguage: cs\n\n"
            "1\n00:00:01.000 --> 00:00:03.000\n<c>Ahoj</c> světe\n\n"
            "2\n00:00:03.000 --> 00:00:05.000\nAhoj světe\n\n"
            "3\n00:00:05.000 --> 00:00:07.000\nDruhá věta\n"
        )
        self.assertEqual(transcript_manager._parse_vtt_or_srt_text(vtt), "Ahoj světe\nDruhá věta")

    def test_try_ceskatelevize_prefers_vtt_even_when_json_listed_first(self):
        requested = []

        def fake_get(url, headers=None, timeout=None):
            requested.append(url)
            resp = MagicMock()
            resp.ok = True
            if "api.ceskatelevize.cz" in url:
                resp.json.return_value = {
                    "title": "Debata",
                    "duration": 1800,
                    "streams": [
                        {
                            "url": "https://cdn.ct.cz/stream.m3u8",
                            "subtitles": [
                                {"url": "https://cdn.ct.cz/subtitles/abc.json"},
                                {"url": "https://cdn.ct.cz/subtitles/abc.vtt"},
                            ],
                        }
                    ],
                }
            elif url.endswith(".vtt"):
                resp.text = (
                    "WEBVTT\n\n"
                    "00:00:01.000 --> 00:00:05.000\n"
                    "Toto je čistý text z oficiálního VTT souboru České televize.\n"
                )
            else:
                self.fail(f"Should have preferred .vtt over {url}")
            return resp

        with patch("transcript_manager.requests.get", side_effect=fake_get):
            text, method, title, duration = transcript_manager._try_ceskatelevize(
                "https://www.ceskatelevize.cz/porady/test/226411030561122/",
                "226411030561122",
            )

        self.assertEqual(method, "ct-api (vtt)")
        self.assertEqual(title, "Debata")
        self.assertEqual(duration, 1800)
        self.assertIn("čistý text z oficiálního VTT", text)
        self.assertTrue(any(u.endswith(".vtt") for u in requested))
        self.assertFalse(any(u.endswith(".json") for u in requested))

    def test_decode_http_bytes_utf8_bom_and_cp1250_fallback(self):
        sample = "Nedělní poledne je v ČT už tradičně"
        self.assertEqual(transcript_manager._decode_http_bytes(sample.encode("utf-8")), sample)
        self.assertEqual(transcript_manager._decode_http_bytes(sample.encode("utf-8-sig")), sample)
        self.assertEqual(transcript_manager._decode_http_bytes(sample.encode("cp1250")), sample)

    def test_try_ceskatelevize_decodes_utf8_vtt_without_charset_header_no_mojibake(self):
        czech_line = "Nedělní poledne je v ČT už tradičně prostorem pro politickou debatu."
        vtt_bytes = (
            "WEBVTT\n\n"
            "00:00:01.000 --> 00:00:05.000\n"
            f"{czech_line}\n"
        ).encode("utf-8")

        vtt_resp = requests.Response()
        vtt_resp.status_code = 200
        vtt_resp.headers["Content-Type"] = "text/vtt"  # No charset -> requests sets encoding="ISO-8859-1"
        vtt_resp.encoding = requests.utils.get_encoding_from_headers(vtt_resp.headers)
        vtt_resp._content = vtt_bytes
        # Sanity check: requests.Response.text produces Latin-1 mojibake here
        self.assertEqual(vtt_resp.encoding, "ISO-8859-1")
        self.assertIn("NedÄ\x9blnÃ\xad", vtt_resp.text)

        def fake_get(url, headers=None, timeout=None):
            if "api.ceskatelevize.cz" in url:
                api_resp = MagicMock()
                api_resp.ok = True
                api_resp.json.return_value = {
                    "title": "Otázky Václava Moravce",
                    "duration": 3600,
                    "streams": [
                        {
                            "url": "https://cdn.ct.cz/stream.m3u8",
                            "subtitles": [
                                {"url": "https://cdn.ct.cz/subtitles/ovm.vtt"},
                            ],
                        }
                    ],
                }
                return api_resp
            if url.endswith(".vtt"):
                return vtt_resp
            self.fail(f"Unexpected URL: {url}")

        with patch("transcript_manager.requests.get", side_effect=fake_get):
            text, method, title, duration = transcript_manager._try_ceskatelevize(
                "https://www.ceskatelevize.cz/porady/ovm/226411030561122/",
                "226411030561122",
            )

        self.assertEqual(method, "ct-api (vtt)")
        self.assertIn("Nedělní poledne je v ČT už tradičně", text)
        self.assertNotIn("Ä", text)
        self.assertNotIn("Ã", text)

    def test_archive_routes_serve_txt_and_md_with_utf8_charset(self):
        czech_text = "Nedělní poledne je v ČT už tradičně.\n"
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            (tmp_path / "sample_transcript.txt").write_text(czech_text, encoding="utf-8")
            (tmp_path / "index.md").write_text("# Přehled\n", encoding="utf-8")

            client = server.app.test_client()
            with patch.object(server, "ARCHIVE_DIR", tmp_path):
                for route in (
                    "/archive/sample_transcript.txt",
                    "/archive/files/sample_transcript.txt",
                    "/files/sample_transcript.txt",
                    "/archive/index.md",
                ):
                    with self.subTest(route=route):
                        resp = client.get(route)
                        try:
                            self.assertEqual(resp.status_code, 200)
                            content_type = resp.headers.get("Content-Type", "")
                            self.assertIn("text/plain", content_type)
                            self.assertIn("charset=utf-8", content_type.lower())
                            if route.endswith(".txt"):
                                self.assertEqual(resp.get_data(as_text=True), czech_text)
                        finally:
                            resp.close()

    def test_archive_index_html_uses_absolute_archive_file_links(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            catalog_file = tmp_path / "catalog.json"
            index_html = tmp_path / "index.html"
            index_md = tmp_path / "index.md"
            sample_catalog = {
                "abc12345678": {
                    "id": "abc12345678",
                    "title": "Sample Video",
                    "channel": "Test Channel",
                    "url": "https://www.youtube.com/watch?v=abc12345678",
                    "duration": "5:00",
                    "site": "Youtube",
                    "method": "yt-api (en)",
                    "transcript_file": "abc12345678_transcript.txt",
                    "accessed_at": "2026-12-04 16:00",
                    "summaries": [{"label": "EN:structured", "file": "abc12345678_en_structured_summary.txt"}],
                }
            }
            with (
                patch.object(transcript_manager, "CATALOG_FILE", catalog_file),
                patch.object(transcript_manager, "INDEX_HTML", index_html),
                patch.object(transcript_manager, "INDEX_MD", index_md),
            ):
                transcript_manager._save_catalog_and_indexes(sample_catalog)
            rendered = index_html.read_text(encoding="utf-8")
            self.assertIn("href='/archive/files/abc12345678_transcript.txt'", rendered)
            self.assertIn('href="/archive/files/abc12345678_en_structured_summary.txt"', rendered)
            self.assertNotIn("href='files/", rendered)
            self.assertNotIn('href="files/', rendered)

    def test_whisper_logs_stdout_when_stderr_empty_and_skips_raw_ffmpeg_on_youtube(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / "tmp"
            arch_path = Path(tmpdir) / "archive"
            tmp_path.mkdir()
            arch_path.mkdir()
            fake_proc = MagicMock(returncode=1, stderr="", stdout="ERROR: Sign in to confirm you're not a bot")
            buf = io.StringIO()
            with (
                patch.object(transcript_manager, "TMP_DIR", tmp_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", arch_path),
                patch("transcript_manager.subprocess.run", return_value=fake_proc) as mock_run,
                redirect_stdout(buf),
            ):
                text, method = transcript_manager._try_whisper_audio("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "dQw4w9WgXcQ")
            self.assertIsNone(text)
            self.assertIsNone(method)
            # Called yt-dlp once and did NOT try raw ffmpeg on a YouTube HTML URL
            self.assertEqual(mock_run.call_count, 1)
            self.assertIn("rc=1", buf.getvalue())
            self.assertIn("Sign in to confirm", buf.getvalue())

    def test_whisper_recovers_from_pyav_metadata_errors_typeerror(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / "tmp"
            arch_path = Path(tmpdir) / "archive"
            tmp_path.mkdir()
            arch_path.mkdir()
            audio_file = tmp_path / "abc12345678_audio.m4a"
            archived_audio = arch_path / "abc12345678_audio.m4a"

            calls = []

            class FakeSeg:
                text = "Transcribed via compat decoder."

            class FakeInfo:
                language = "en"

            class FakeModel:
                def transcribe(self, audio, vad_filter=True):
                    calls.append(audio)
                    if isinstance(audio, str):
                        raise TypeError("open() got an unexpected keyword argument 'metadata_errors'")
                    return [FakeSeg()], FakeInfo()

            def fake_ytdlp_run(*args, **kwargs):
                audio_file.write_bytes(b"0" * 2048)
                return MagicMock(returncode=0, stderr="", stdout="")

            fake_arr = [0.0, 0.1, -0.1]
            with (
                patch.object(transcript_manager, "TMP_DIR", tmp_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", arch_path),
                patch("transcript_manager.subprocess.run", side_effect=fake_ytdlp_run),
                patch("transcript_manager._get_whisper", return_value=FakeModel()),
                patch("transcript_manager._decode_audio_for_whisper", return_value=fake_arr) as mock_decode,
            ):
                text, method = transcript_manager._try_whisper_audio(
                    "https://www.youtube.com/watch?v=abc12345678",
                    "abc12345678",
                )

            self.assertEqual(text, "Transcribed via compat decoder.")
            self.assertIn("whisper-", method)
            mock_decode.assert_called_once_with(archived_audio, sampling_rate=16000)
            self.assertEqual(len(calls), 2)
            self.assertIsInstance(calls[0], str)
            self.assertIs(calls[1], fake_arr)
            # Temp audio file moved into archive and preserved there
            self.assertFalse(audio_file.exists())
            self.assertTrue(archived_audio.exists())

    def test_whisper_custom_model_and_multilingual_passed_through_summary_route(self):
        client = server.app.test_client()
        health_res = client.get("/health")
        self.assertEqual(health_res.status_code, 200)
        whisper_cfg = health_res.get_json()["whisper"]
        model_ids = [m["id"] for m in whisper_cfg["models"]]
        self.assertIn("small", model_ids)
        self.assertIn("large-v3-turbo", model_ids)

        captured_transcript_kwargs = []

        def fake_extract(url, **kwargs):
            captured_transcript_kwargs.append((url, kwargs))
            return {
                "meta": {"id": "vid99887766", "title": "Mixed UK/RU", "method": "whisper-large-v3-turbo (uk, multi)"},
                "transcript": "Simulated multilingual transcript.",
                "transcript_file": "vid99887766_transcript.txt",
                "cached": False,
            }

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(server, "ARCHIVE_DIR", Path(tmpdir)),
            patch("server.transcript_manager.get_or_extract_transcript", side_effect=fake_extract),
            patch("server.transcript_manager.register_summary"),
        ):
            r = client.post("/summary", json={
                "url": "https://www.youtube.com/watch?v=vid99887766",
                "transcript_only": True,
                "whisper_model": "large-v3-turbo",
                "whisper_multilingual": True,
                "force_retranscribe": True,
            })
            self.assertEqual(r.status_code, 200)
            self.assertEqual(len(captured_transcript_kwargs), 1)
            _, kw = captured_transcript_kwargs[0]
            self.assertEqual(kw["whisper_model"], "large-v3-turbo")
            self.assertTrue(kw["whisper_multilingual"])
            self.assertTrue(kw["force_retranscribe"])

    def test_whisper_multilingual_flag_forwarded_to_transcribe(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / "tmp"
            arch_path = Path(tmpdir) / "archive"
            tmp_path.mkdir()
            arch_path.mkdir()
            audio_file = tmp_path / "ml123456789_audio.m4a"
            transcribe_calls = []

            class FakeSeg:
                text = "Привіт hello"

            class FakeInfo:
                language = "uk"

            class FakeModel:
                def transcribe(self, audio, **kwargs):
                    transcribe_calls.append(kwargs)
                    return [FakeSeg()], FakeInfo()

            def fake_ytdlp_run(*args, **kwargs):
                audio_file.write_bytes(b"0" * 2048)
                return MagicMock(returncode=0, stderr="", stdout="")

            with (
                patch.object(transcript_manager, "TMP_DIR", tmp_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", arch_path),
                patch("transcript_manager.subprocess.run", side_effect=fake_ytdlp_run),
                patch("transcript_manager._get_whisper", return_value=FakeModel()) as mock_get,
            ):
                text, method = transcript_manager._try_whisper_audio(
                    "https://www.youtube.com/watch?v=ml123456789",
                    "ml123456789",
                    whisper_model="large-v3-turbo",
                    whisper_multilingual=True,
                )

            mock_get.assert_called_once_with("large-v3-turbo")
            self.assertEqual(transcribe_calls[0], {"vad_filter": True, "multilingual": True})
            self.assertEqual(text, "Привіт hello")
            self.assertEqual(method, "whisper-large-v3-turbo (uk, multi)")
            self.assertTrue((arch_path / "ml123456789_audio.m4a").exists())


class TestSummaryToolsGating(unittest.TestCase):
    def test_tools_passed_only_for_specific_provider_and_model(self):
        fake_transcript = {
            "meta": {"id": "vid12345678", "title": "Test", "method": "yt-api (en)"},
            "transcript": "Hello world transcript.",
            "transcript_file": "vid12345678_transcript.txt",
            "cached": True,
        }
        client = server.app.test_client()
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            captured = []

            def fake_generate(prompt, **kwargs):
                captured.append(kwargs)
                return {
                    "text": "Fact-checked summary",
                    "provider": kwargs.get("target") or "gemini",
                    "model": kwargs.get("model") or "gemini-2.5-flash",
                    "tools_used": kwargs.get("tools") or [],
                }

            with (
                patch.object(server, "ARCHIVE_DIR", tmp_path),
                patch("server.transcript_manager.get_or_extract_transcript", return_value=fake_transcript),
                patch("server.transcript_manager.register_summary"),
                patch("server.llm_router.generate", side_effect=fake_generate),
            ):
                # 1. Chain selected -> tools MUST be ignored, allow_fallback=True
                r1 = client.post("/summary", json={
                    "url": "https://www.youtube.com/watch?v=vid12345678",
                    "target": "auto",
                    "chain": "fast_reliable",
                    "tools": ["google_search"],
                    "force_refresh": True,
                })
                self.assertEqual(r1.status_code, 200)
                self.assertIsNone(captured[-1]["tools"])
                self.assertTrue(captured[-1]["allow_fallback"])

                # 2. Specific provider + specific model -> tools passed, allow_fallback=False
                r2 = client.post("/summary", json={
                    "url": "https://www.youtube.com/watch?v=vid12345678",
                    "target": "gemini",
                    "model": "gemini-2.5-flash",
                    "tools": ["google_search"],
                    "force_refresh": True,
                })
                self.assertEqual(r2.status_code, 200)
                self.assertEqual(captured[-1]["tools"], ["google_search"])
                self.assertFalse(captured[-1]["allow_fallback"])
                self.assertEqual(r2.get_json()["tools_used"], ["google_search"])

    def test_legacy_ai_router_without_tools_kwarg_still_works_when_tools_none(self):
        class LegacyRouter:
            def __init__(self):
                self.calls = []

            def generate(
                self,
                prompt,
                target="auto",
                model=None,
                chain=None,
                allow_fallback=True,
                allow_paid=False,
                capability=None,
                media=None,
                allow_same_provider_fallback=None,
            ):
                self.calls.append((prompt, target, model))
                return {"text": "Legacy OK", "provider": "gemini", "model": "gemini-2.5-flash"}

        legacy = LegacyRouter()
        with patch.object(llm_router, "_ROUTER", legacy):
            res = llm_router.generate("Hi", target="auto", tools=None)
            self.assertEqual(res["text"], "Legacy OK")
            with self.assertRaises(RuntimeError) as ctx:
                llm_router.generate("Hi", target="gemini", model="gemini-2.5-flash", tools=["google_search"])
            self.assertIn("ai-router", str(ctx.exception))

    def test_ai_host_route_probes_saves_hosts_and_persists_runtime_settings(self):
        client = server.app.test_client()
        with tempfile.TemporaryDirectory() as tmpdir:
            rt_file = Path(tmpdir) / "runtime_settings.json"

            def fake_probe(raw_host, timeout=1.5):
                if raw_host == "192.0.2.10":
                    return {
                        "host": "192.0.2.10",
                        "available": True,
                        "url": "http://192.0.2.10:11434",
                        "backend": "ollama+openai",
                        "detected_backends": ["ollama", "openai"],
                        "backends": [
                            {"backend": "ollama", "host": "192.0.2.10", "base_url": "http://192.0.2.10:11434", "models": ["qwen3.5:14b"]},
                            {"backend": "openai", "host": "192.0.2.10", "base_url": "http://192.0.2.10:1234", "models": ["lmstudio-qwen"]},
                        ],
                        "models": [
                            {"id": "qwen3.5:14b", "key": "qwen3.5:14b", "host": "192.0.2.10", "backend": "ollama", "base_url": "http://192.0.2.10:11434"},
                            {"id": "lmstudio-qwen", "key": "lmstudio-qwen", "host": "192.0.2.10", "backend": "openai", "base_url": "http://192.0.2.10:1234"},
                        ],
                        "model_ids": ["qwen3.5:14b", "lmstudio-qwen"],
                        "error": None,
                    }
                return {
                    "host": raw_host,
                    "available": False,
                    "url": "",
                    "backend": None,
                    "detected_backends": [],
                    "backends": [],
                    "models": [],
                    "model_ids": [],
                    "error": "Unreachable",
                }

            with (
                patch.object(llm_router, "RUNTIME_SETTINGS_FILE", rt_file),
                patch("llm_router.probe_ai_host", side_effect=fake_probe),
            ):
                r_ok = client.post("/ai-host", json={"host": "192.0.2.10", "save": True, "ollama_num_ctx": 65536})
                self.assertEqual(r_ok.status_code, 200)
                body = r_ok.get_json()
                self.assertEqual(body["host"], "192.0.2.10")
                self.assertEqual(body["ollama_num_ctx"], 65536)
                self.assertIn("192.0.2.10", body["saved_hosts"])
                self.assertTrue(body["provider"]["available"])
                self.assertEqual(body["provider"]["models"], ["qwen3.5:14b", "lmstudio-qwen"])
                self.assertTrue(rt_file.exists())
                persisted = json.loads(rt_file.read_text(encoding="utf-8"))
                self.assertEqual(persisted["ai_host"], "192.0.2.10")
                self.assertEqual(persisted["ollama_num_ctx"], 65536)
                self.assertIn("192.0.2.10", persisted["saved_hosts"])

                r_bad = client.post("/ai-host", json={"host": "ftp://bad host"})
                self.assertEqual(r_bad.status_code, 400)

                # Reset state cleanly so we don't leak overrides to other tests
                client.post("/ai-host", json={"host": "", "remove_saved_host": "192.0.2.10", "ollama_num_ctx": 32768})


class TestOllamaImprovements(unittest.TestCase):
    def _fake_ollama_probe(self, host="127.0.0.1", models=None):
        models = models or ["qwen3.5:4b"]
        return {
            "host": host,
            "available": True,
            "url": f"http://{host}:11434",
            "backend": "ollama",
            "detected_backends": ["ollama"],
            "backends": [
                {"backend": "ollama", "host": host, "base_url": f"http://{host}:11434", "models": list(models)},
            ],
            "models": [
                {"id": m, "key": m, "host": host, "backend": "ollama", "base_url": f"http://{host}:11434"}
                for m in models
            ],
            "model_ids": list(models),
            "error": None,
        }

    def test_ollama_streams_tokens_via_api_chat_with_think_false_and_default_num_ctx_32768(self):
        captured_calls = []

        def fake_post(url, json=None, stream=False, timeout=None):
            self.assertTrue(stream)
            captured_calls.append((url, dict(json)))
            return FakeStreamResponse(
                status_code=200,
                lines=[
                    '{"message": {"role": "assistant", "content": "Hello"}, "done": false}',
                    '{"message": {"role": "assistant", "content": " world!"}, "done": false}',
                    '{"message": {"role": "assistant", "content": ""}, "done": true}',
                ],
            )

        buf = io.StringIO()
        with (
            patch("llm_router.probe_ai_host", return_value=self._fake_ollama_probe("127.0.0.1")),
            patch("llm_router.requests.post", side_effect=fake_post),
            redirect_stdout(buf),
        ):
            res = llm_router.generate("Short prompt", target="ai_host", allow_fallback=False)

        self.assertEqual(res["text"], "Hello world!")
        self.assertEqual(res["provider"], "ai_host")
        self.assertEqual(res["backend"], "ollama")
        self.assertEqual(res["host"], "127.0.0.1")
        self.assertEqual(res["model"], "qwen3.5:4b")
        self.assertEqual(len(captured_calls), 1)
        url, payload = captured_calls[0]
        self.assertEqual(url, "http://127.0.0.1:11434/api/chat")
        self.assertEqual(payload["stream"], True)
        self.assertEqual(payload["think"], False)
        self.assertEqual(payload["options"], {"num_ctx": 32768})
        self.assertEqual(payload["messages"], [{"role": "user", "content": "Short prompt"}])
        if llm_router.USING_AI_ROUTER:
            self.assertIn("Hello world!", buf.getvalue())

    def test_ollama_think_false_graceful_fallback_for_older_ollama(self):
        captured_payloads = []

        def fake_post(url, json=None, stream=False, timeout=None):
            captured_payloads.append(dict(json))
            if "think" in json:
                return FakeStreamResponse(status_code=400, text='{"error":"unknown field \\"think\\""}')
            return FakeStreamResponse(
                status_code=200,
                lines=[
                    '{"message": {"role": "assistant", "content": "Fallback works"}, "done": false}',
                    '{"message": {"role": "assistant", "content": ""}, "done": true}',
                ],
            )

        buf = io.StringIO()
        with (
            patch("llm_router.probe_ai_host", return_value=self._fake_ollama_probe("127.0.0.1")),
            patch("llm_router.requests.post", side_effect=fake_post),
            redirect_stdout(buf),
        ):
            res = llm_router.generate("Short prompt", target="ai_host", allow_fallback=False)

        self.assertEqual(res["text"], "Fallback works")
        self.assertEqual(len(captured_payloads), 2)
        self.assertIn("think", captured_payloads[0])
        self.assertNotIn("think", captured_payloads[1])
        self.assertEqual(captured_payloads[1]["options"], {"num_ctx": 32768})
        self.assertEqual(captured_payloads[1]["stream"], True)

    def test_ollama_long_30k_transcript_fits_in_default_32768_and_chunks_when_num_ctx_small(self):
        transcript_lines = [f"Line {i}: This is a sample transcript sentence with details." for i in range(550)]
        long_transcript = "\n".join(transcript_lines)
        self.assertGreater(len(long_transcript), 30000)

        full_prompt = (
            "Create a 3-bullet verdict.\n"
            "IMPORTANT: Write your ENTIRE response in Czech.\n\n"
            "Transcript:\n" + long_transcript
        )

        # 1. With default num_ctx=32768, 30k+ transcript goes straight to /api/chat in ONE call!
        direct_calls = []

        def fake_post_direct(url, json=None, stream=False, timeout=None):
            direct_calls.append((url, dict(json)))
            return FakeStreamResponse(
                status_code=200,
                lines=[
                    json_dumps({"message": {"role": "assistant", "content": "Direct 32k verdict."}, "done": False}),
                    json_dumps({"message": {"role": "assistant", "content": ""}, "done": True}),
                ],
            )

        with (
            patch("llm_router.probe_ai_host", return_value=self._fake_ollama_probe("192.0.2.10")),
            patch("llm_router.requests.post", side_effect=fake_post_direct),
        ):
            res_direct = llm_router.generate(full_prompt, target="ai_host", allow_fallback=False)

        self.assertEqual(res_direct["text"], "Direct 32k verdict.")
        self.assertEqual(len(direct_calls), 1)
        self.assertEqual(direct_calls[0][0], "http://192.0.2.10:11434/api/chat")
        self.assertEqual(direct_calls[0][1]["options"], {"num_ctx": 32768})

        if not llm_router.USING_AI_ROUTER:
            return

        # 2. When num_ctx is explicitly small (e.g. 8192), map-reduce chunking kicks in automatically!
        seen_prompts = []

        def fake_post_chunked(url, json=None, stream=False, timeout=None):
            p = json["messages"][0]["content"]
            seen_prompts.append(p)
            idx = len(seen_prompts)
            reply = f"Summary of chunk {idx}." if "Transcript part " in p else "Final Czech verdict based on all chunks."
            return FakeStreamResponse(
                status_code=200,
                lines=[
                    json_dumps({"message": {"role": "assistant", "content": reply}, "done": False}),
                    json_dumps({"message": {"role": "assistant", "content": ""}, "done": True}),
                ],
            )

        buf = io.StringIO()
        with (
            patch("llm_router.probe_ai_host", return_value=self._fake_ollama_probe("192.0.2.10")),
            patch("llm_router.requests.post", side_effect=fake_post_chunked),
            redirect_stdout(buf),
        ):
            res_chunked = llm_router.generate(
                full_prompt,
                target="ai_host",
                allow_fallback=False,
                ollama_num_ctx=8192,
            )

        self.assertGreaterEqual(len(seen_prompts), 4)
        for map_p in seen_prompts[:-1]:
            self.assertIn("Transcript part ", map_p)
        final_p = seen_prompts[-1]
        self.assertIn("Create a 3-bullet verdict.", final_p)
        self.assertIn("IMPORTANT: Write your ENTIRE response in Czech.", final_p)
        self.assertIn("[Part 1/", final_p)
        self.assertEqual(res_chunked["text"], "Final Czech verdict based on all chunks.")
        stdout = buf.getvalue()
        self.assertIn("[LLM] Chunk 1/", stdout)
        self.assertIn("[LLM] Chunk 2/", stdout)

    def test_ai_host_lmstudio_openai_backend_routes_to_v1_chat_without_num_ctx(self):
        lmstudio_probe = {
            "host": "192.0.2.10",
            "available": True,
            "url": "http://192.0.2.10:1234",
            "backend": "openai",
            "detected_backends": ["openai"],
            "backends": [
                {"backend": "openai", "host": "192.0.2.10", "base_url": "http://192.0.2.10:1234", "models": ["qwen2.5-14b"]},
            ],
            "models": [
                {"id": "qwen2.5-14b", "key": "qwen2.5-14b", "host": "192.0.2.10", "backend": "openai", "base_url": "http://192.0.2.10:1234"},
            ],
            "model_ids": ["qwen2.5-14b"],
            "error": None,
        }
        captured = []

        def fake_post(url, headers=None, json=None, stream=False, timeout=None):
            captured.append((url, dict(json or {})))
            if stream:
                return FakeStreamResponse(
                    status_code=200,
                    lines=[
                        'data: {"choices":[{"delta":{"content":"LM Studio summary"}}]}',
                        "data: [DONE]",
                    ],
                )
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = {"choices": [{"message": {"content": "LM Studio summary"}}]}
            return resp

        with (
            patch("llm_router.probe_ai_host", return_value=lmstudio_probe),
            patch("llm_router.requests.post", side_effect=fake_post),
        ):
            res = llm_router.generate("Summarize", target="ai_host", model="qwen2.5-14b", allow_fallback=False)

        self.assertEqual(res["text"], "LM Studio summary")
        self.assertEqual(res["provider"], "ai_host")
        self.assertEqual(res["backend"], "openai")
        self.assertEqual(res["host"], "192.0.2.10")
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0][0], "http://192.0.2.10:1234/v1/chat/completions")
        self.assertNotIn("options", captured[0][1])
        self.assertNotIn("num_ctx", captured[0][1])

    def test_online_gemini_does_not_chunk_long_transcript(self):
        long_prompt = "Summarize.\n\nTranscript:\n" + ("word " * 5000)
        self.assertGreater(len(long_prompt), 20000)

        fake_client = MagicMock()
        fake_resp = MagicMock()
        fake_resp.text = "Direct Gemini summary"
        fake_client.models.generate_content.return_value = fake_resp

        with (
            patch.object(llm_router, "GEMINI_API_KEY", "test-key"),
            patch("llm_router.genai.Client", return_value=fake_client),
        ):
            res = llm_router.generate(long_prompt, target="online", model="gemini-4-neon", allow_fallback=False)

        self.assertEqual(res["text"], "Direct Gemini summary")
        self.assertEqual(fake_client.models.generate_content.call_count, 1)
        sent_contents = fake_client.models.generate_content.call_args.kwargs["contents"]
        self.assertEqual(sent_contents, long_prompt)


class TestSmartOnlineFallback(unittest.TestCase):
    def test_fast_fail_on_403_404_429_without_retry_and_retry_once_on_503(self):
        calls = []

        class FakeAPIError(Exception):
            def __init__(self, code, msg):
                super().__init__(f"{code} {msg}")
                self.code = code

        def fake_generate_content(model, contents):
            calls.append(model)
            if model == "gemini-4-neon":
                raise FakeAPIError(403, "PERMISSION_DENIED")
            if model == "gemini-4-hydrogen":
                raise FakeAPIError(404, "NOT_FOUND")
            if model == "gemini-3.8-flash":
                raise FakeAPIError(429, "RESOURCE_EXHAUSTED")
            if model == "gemini-3.6-flash":
                raise FakeAPIError(503, "UNAVAILABLE: high demand")
            if model == "gemini-3.5-flash-lite":
                resp = MagicMock()
                resp.text = "Recovered on flash-lite"
                return resp
            raise AssertionError(f"Unexpected model {model}")

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = fake_generate_content

        sleep_calls = []
        with (
            patch.object(llm_router, "GEMINI_API_KEY", "test-key"),
            patch("llm_router.genai.Client", return_value=fake_client),
            patch("llm_router.time.sleep", side_effect=lambda s: sleep_calls.append(s)),
        ):
            res = llm_router.generate("Hello", target="online", model="gemini-4-neon", allow_fallback=False)

        self.assertEqual(res["text"], "Recovered on flash-lite")
        self.assertEqual(res["model"], "gemini-3.5-flash-lite")
        # 403/404/429 each called ONCE; 503 called TWICE (initial + 1 retry); flash-lite ONCE
        self.assertEqual(
            calls,
            [
                "gemini-4-neon",
                "gemini-4-hydrogen",
                "gemini-3.8-flash",
                "gemini-3.6-flash",
                "gemini-3.6-flash",
                "gemini-3.5-flash-lite",
            ],
        )
        self.assertEqual(sleep_calls, [2])

    def test_503_succeeds_on_second_attempt(self):
        attempts = {"count": 0}

        def fake_generate_content(model, contents):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("503 UNAVAILABLE")
            resp = MagicMock()
            resp.text = "Succeeded on retry"
            return resp

        fake_client = MagicMock()
        fake_client.models.generate_content.side_effect = fake_generate_content

        with (
            patch.object(llm_router, "GEMINI_API_KEY", "test-key"),
            patch("llm_router.genai.Client", return_value=fake_client),
            patch("llm_router.time.sleep") as mock_sleep,
        ):
            res = llm_router.generate("Hello", target="online", model="gemini-3.5-flash-lite", allow_fallback=False)

        self.assertEqual(res["text"], "Succeeded on retry")
        self.assertEqual(attempts["count"], 2)
        mock_sleep.assert_called_once_with(2)


class TestV26KeyStoreStreamingAndThinking(unittest.TestCase):
    def _parse_sse(self, raw_text):
        events = []
        for block in raw_text.replace("\r\n", "\n").split("\n\n"):
            if not block.strip():
                continue
            ev_name = "message"
            data_lines = []
            for line in block.split("\n"):
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
            if data_lines:
                events.append((ev_name, json.loads("\n".join(data_lines))))
        return events

    def test_keys_crud_masking_export_and_paid_guard(self):
        if not llm_router.USING_AI_ROUTER:
            self.skipTest("Requires optional ai-router KeyStore")
        from ai_router import AIRouter

        with tempfile.TemporaryDirectory() as tmpdir:
            shared_keys = Path(tmpdir) / "shared_keys.local.json"
            app_keys = Path(tmpdir) / "app_keys.local.json"
            isolated_router = AIRouter(
                shared_keys_path=shared_keys,
                app_keys_path=app_keys,
                env_getter=lambda k, d="": "",
                ollama_query_fn=lambda url, timeout=1.5: {"available": False, "url": url, "models": []},
            )

            client = server.app.test_client()
            with patch.object(llm_router, "_ROUTER", isolated_router):
                # 1. Add a shared free Gemini key and an app-level PAID Gemini key
                r_add_free = client.post("/keys", json={
                    "bucket": "gemini",
                    "alias": "Free Tier",
                    "key": "demo-free-key-123456",
                    "isPaid": False,
                    "scope": "shared",
                })
                self.assertEqual(r_add_free.status_code, 200)
                free_prof = r_add_free.get_json()["profile"]
                self.assertNotIn("key", free_prof)
                self.assertEqual(free_prof["key_masked"], "demo…3456")

                r_add_paid = client.post("/keys", json={
                    "bucket": "gemini",
                    "alias": "Billed Emergency",
                    "key": "demo-paid-key-999999",
                    "isPaid": True,
                    "scope": "app",
                })
                self.assertEqual(r_add_paid.status_code, 200)
                paid_prof = r_add_paid.get_json()["profile"]

                # 2. GET /keys MUST mask keys and never expose raw secrets
                r_get = client.get("/keys")
                self.assertEqual(r_get.status_code, 200)
                raw_body = r_get.get_data(as_text=True)
                self.assertNotIn("demo-free-key-123456", raw_body)
                self.assertNotIn("demo-paid-key-999999", raw_body)
                kdata = r_get.get_json()
                self.assertEqual(len(kdata["profiles"]), 2)
                self.assertEqual(kdata["active_by_bucket"]["gemini"], paid_prof["id"])

                # 3. POST /keys/export returns unmasked bv100-compatible schema
                r_exp = client.post("/keys/export", json={"scope": "all"})
                self.assertEqual(r_exp.status_code, 200)
                self.assertIn("no-store", r_exp.headers.get("Cache-Control", ""))
                exp_json = r_exp.get_json()
                self.assertIn("profiles", exp_json)
                self.assertIn("active_by_bucket", exp_json)
                exported_keys = {p["key"] for p in exp_json["profiles"]}
                self.assertIn("demo-free-key-123456", exported_keys)
                self.assertIn("demo-paid-key-999999", exported_keys)

                # 4. Delete the free key -> only the PAID Gemini profile remains -> paid guard blocks!
                r_del = client.delete(f"/keys/{free_prof['id']}?scope=shared")
                self.assertEqual(r_del.status_code, 200)

                fake_transcript = {
                    "meta": {"id": "vidpaid001", "title": "Paid Guard Test", "method": "yt-api (en)"},
                    "transcript": "Short transcript.",
                    "transcript_file": "vidpaid001_transcript.txt",
                    "cached": True,
                }
                with (
                    patch.object(server, "ARCHIVE_DIR", Path(tmpdir)),
                    patch("server.transcript_manager.get_or_extract_transcript", return_value=fake_transcript),
                    patch("server.transcript_manager.register_summary"),
                ):
                    r_blocked = client.post("/summary", json={
                        "url": "https://www.youtube.com/watch?v=vidpaid001",
                        "target": "gemini",
                        "allow_paid": False,
                        "force_refresh": True,
                    })
                    self.assertEqual(r_blocked.status_code, 403)
                    self.assertTrue(r_blocked.get_json().get("paid_blocked"))

                # 5. Switch active profile cleanly via POST /keys/active
                r_add_free2 = client.post("/keys", json={
                    "bucket": "gemini",
                    "alias": "Free 2",
                    "key": "demo-second-free-5555",
                    "isPaid": False,
                    "scope": "app",
                    "set_active": False,
                })
                free2_id = r_add_free2.get_json()["profile"]["id"]
                r_sw = client.post("/keys/active", json={
                    "bucket": "gemini",
                    "profile_id": free2_id,
                    "scope": "app",
                })
                self.assertEqual(r_sw.status_code, 200)
                self.assertEqual(r_sw.get_json()["active_profile_id"], free2_id)
                self.assertEqual(r_sw.get_json()["keys"]["active_by_bucket"]["gemini"], free2_id)

    def test_summary_stream_sse_sequence_archiving_and_thinking_passthrough(self):
        fake_transcript = {
            "meta": {"id": "vidstream01", "title": "Streaming Video", "method": "yt-api (en)"},
            "transcript": "Streaming transcript body.",
            "transcript_file": "vidstream01_transcript.txt",
            "cached": False,
        }
        client = server.app.test_client()
        captured_kwargs = []

        def fake_generate_stream(prompt, **kwargs):
            captured_kwargs.append(kwargs)
            yield {
                "type": "status",
                "stage": "windup",
                "provider": "groq",
                "model": "openai/gpt-oss-120b",
                "message": "Trying groq/openai/gpt-oss-120b...",
            }
            yield {"type": "delta", "text": "Part 1 "}
            yield {"type": "delta", "text": "Part 2"}
            yield {
                "type": "done",
                "text": "Part 1 Part 2",
                "provider": "groq",
                "model": "openai/gpt-oss-120b",
                "chain": "fast_reliable",
                "tools_used": [],
                "used_fallback": False,
                "skipped": [],
                "fallback_notes": [],
                "router_version": llm_router.ROUTER_VERSION,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            with (
                patch.object(server, "ARCHIVE_DIR", tmp_path),
                patch("server.transcript_manager.get_or_extract_transcript", return_value=fake_transcript),
                patch("server.transcript_manager.register_summary") as mock_reg,
                patch("server.llm_router.generate_stream", side_effect=fake_generate_stream),
            ):
                resp = client.post("/summary-stream", json={
                    "url": "https://www.youtube.com/watch?v=vidstream01",
                    "lang": "en",
                    "target": "auto",
                    "chain": "fast_reliable",
                    "thinking": False,
                    "force_refresh": True,
                })
                self.assertEqual(resp.status_code, 200)
                self.assertIn("text/event-stream", resp.headers.get("Content-Type", ""))
                self.assertEqual(resp.headers.get("X-Accel-Buffering"), "no")
                self.assertIn("no-cache", resp.headers.get("Cache-Control", ""))
                raw_sse = resp.get_data(as_text=True)

            events = self._parse_sse(raw_sse)
            ev_names = [e[0] for e in events]
            self.assertIn("status", ev_names)
            self.assertEqual(ev_names.count("delta"), 2)
            self.assertEqual(ev_names[-1], "done")

            deltas = [d["text"] for name, d in events if name == "delta"]
            self.assertEqual("".join(deltas), "Part 1 Part 2")
            done_data = events[-1][1]
            self.assertEqual(done_data["summary"], "Part 1 Part 2")
            self.assertEqual(done_data["provider_used"], "groq")
            self.assertEqual(done_data["model_used"], "openai/gpt-oss-120b")
            self.assertFalse(done_data["cached"])
            self.assertEqual(captured_kwargs[0]["thinking"], False)

            # Summary MUST be archived to disk identically to /summary
            saved_file = tmp_path / done_data["summary_file"]
            self.assertTrue(saved_file.exists())
            self.assertEqual(saved_file.read_text(encoding="utf-8"), "Part 1 Part 2")
            mock_reg.assert_called_once()

    def test_thinking_passthrough_in_summary_and_craft_prompt_and_version_sync(self):
        client = server.app.test_client()
        captured_summary = []
        captured_craft = []

        fake_transcript = {
            "meta": {"id": "vidthink01", "title": "Think Test", "method": "yt-api (en)"},
            "transcript": "Hello world.",
            "transcript_file": "vidthink01_transcript.txt",
            "cached": True,
        }

        def fake_gen(prompt, **kwargs):
            captured_summary.append(kwargs)
            return {"text": "Done", "provider": "gemini", "model": "gemini-3.5-flash-lite"}

        def fake_craft(mood, **kwargs):
            captured_craft.append(kwargs)
            return {"text": "Crafted prompt\nTranscript:", "provider": "gemini", "model": "gemini-3.5-flash-lite"}

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(server, "ARCHIVE_DIR", Path(tmpdir)),
            patch("server.transcript_manager.get_or_extract_transcript", return_value=fake_transcript),
            patch("server.transcript_manager.register_summary"),
            patch("server.llm_router.generate", side_effect=fake_gen),
            patch("server.llm_router.craft_prompt_from_mood", side_effect=fake_craft),
        ):
            r_sum = client.post("/summary", json={
                "url": "https://www.youtube.com/watch?v=vidthink01",
                "thinking": True,
                "force_refresh": True,
            })
            self.assertEqual(r_sum.status_code, 200)
            self.assertEqual(captured_summary[-1]["thinking"], True)

            r_craft = client.post("/craft-prompt", json={
                "mood": "concise bullets",
                "thinking": False,
            })
            self.assertEqual(r_craft.status_code, 200)
            self.assertEqual(captured_craft[-1]["thinking"], False)

        # Verify SCRIPT_VERSION matches @version in shorter.user.js and SHORTER_VERSION in config.py
        us_text = (Path(__file__).resolve().parent / "shorter.user.js").read_text(encoding="utf-8")
        self.assertIn(f"@version      {server.SHORTER_VERSION}", us_text)
        self.assertIn(f'SCRIPT_VERSION = "{server.SHORTER_VERSION}"', us_text)


class TestV261LoggingModelSlugsAndChains(unittest.TestCase):
    def test_format_model_slug_sanitizes_and_strips_redundant_prefixes(self):
        self.assertEqual(transcript_manager.format_model_slug("ollama", "qwen3.5:9b"), "ollama_qwen3.5-9b")
        self.assertEqual(transcript_manager.format_model_slug("gemini", "gemini-3.6-flash"), "gemini_3.6-flash")
        self.assertEqual(
            transcript_manager.format_model_slug("openrouter", "google/gemma-3-27b-it:free"),
            "openrouter_gemma-3-27b-it-free",
        )
        self.assertEqual(
            transcript_manager.format_model_slug("", "google/gemma-3-27b-it:free"),
            "gemma-3-27b-it-free",
        )
        self.assertEqual(transcript_manager.format_model_slug("groq", "openai/gpt-oss-120b"), "groq_gpt-oss-120b")
        self.assertEqual(
            transcript_manager.format_model_slug("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast"),
            "cloudflare_llama-3.3-70b-instruct-fp8-fast",
        )
        self.assertEqual(transcript_manager.format_model_slug("openrouter", "openrouter/free"), "openrouter_free")
        self.assertEqual(
            transcript_manager.format_model_slug("ollama", "qwen3.5:9b  (test) / : weird***"),
            "ollama_qwen3.5-9b-test-weird",
        )
        self.assertEqual(transcript_manager.format_model_slug("", ""), "unknown")

        # build_summary_filename maps ai_host + ollama backend to ollama_<model>
        fn = transcript_manager.build_summary_filename(
            "5wGYX6DUh9Y", "en", "drama_filter", provider="ai_host", model="qwen3.5:9b", backend="ollama"
        )
        self.assertEqual(fn, "5wGYX6DUh9Y_en_drama_filter_ollama_qwen3.5-9b_summary.txt")

    def test_summaries_across_two_models_do_not_overwrite_and_archive_discovers_legacy_and_tagged(self):
        fake_transcript = {
            "meta": {
                "id": "5wGYX6DUh9Y",
                "title": "Model Comparison Video",
                "channel": "Tech Channel",
                "url": "https://www.youtube.com/watch?v=5wGYX6DUh9Y",
                "duration": "10:00",
                "site": "YouTube",
                "method": "yt-api (en)",
                "transcript_file": "5wGYX6DUh9Y_transcript.txt",
                "accessed_at": "2026-12-10 19:00",
                "summaries": [],
            },
            "transcript": "Detailed technical discussion about AI routing.",
            "transcript_file": "5wGYX6DUh9Y_transcript.txt",
            "cached": True,
        }
        client = server.app.test_client()

        def fake_generate(prompt, **kwargs):
            if kwargs.get("target") == "gemini":
                return {
                    "text": "Gemini 3.6 Flash summary",
                    "provider": "gemini",
                    "model": "gemini-3.6-flash",
                }
            return {
                "text": "Ollama Qwen 3.5 summary",
                "provider": "ai_host",
                "backend": "ollama",
                "model": "qwen3.5:9b",
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            catalog_file = tmp_path / "catalog.json"
            index_html = tmp_path / "index.html"
            index_md = tmp_path / "index.md"
            # Seed catalog and a legacy summary file on disk
            catalog_file.write_text(
                json.dumps({"5wGYX6DUh9Y": fake_transcript["meta"]}, indent=2),
                encoding="utf-8",
            )
            legacy_file = tmp_path / "5wGYX6DUh9Y_en_drama_filter_summary.txt"
            legacy_file.write_text("Legacy summary", encoding="utf-8")

            with (
                patch.object(server, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "CATALOG_FILE", catalog_file),
                patch.object(transcript_manager, "INDEX_HTML", index_html),
                patch.object(transcript_manager, "INDEX_MD", index_md),
                patch("server.transcript_manager.get_or_extract_transcript", return_value=fake_transcript),
                patch("server.llm_router.generate", side_effect=fake_generate) as mock_gen,
            ):
                r1 = client.post("/summary", json={
                    "url": "https://www.youtube.com/watch?v=5wGYX6DUh9Y",
                    "lang": "en",
                    "prompt_id": "drama_filter",
                    "target": "gemini",
                    "model": "gemini-3.6-flash",
                    "force_refresh": False,
                })
                self.assertEqual(r1.status_code, 200)
                d1 = r1.get_json()
                self.assertEqual(d1["summary_file"], "5wGYX6DUh9Y_en_drama_filter_gemini_3.6-flash_summary.txt")
                self.assertFalse(d1["cached"])

                # Running same prompt with a second model must NOT hit Gemini's cache or overwrite Gemini's file
                r2 = client.post("/summary", json={
                    "url": "https://www.youtube.com/watch?v=5wGYX6DUh9Y",
                    "lang": "en",
                    "prompt_id": "drama_filter",
                    "target": "ai_host",
                    "model": "qwen3.5:9b",
                    "force_refresh": False,
                })
                self.assertEqual(r2.status_code, 200)
                d2 = r2.get_json()
                self.assertEqual(d2["summary_file"], "5wGYX6DUh9Y_en_drama_filter_ollama_qwen3.5-9b_summary.txt")
                self.assertFalse(d2["cached"])
                self.assertEqual(mock_gen.call_count, 2)

                # Re-running Gemini model with force_refresh=False hits Gemini's cached file cleanly
                r3 = client.post("/summary", json={
                    "url": "https://www.youtube.com/watch?v=5wGYX6DUh9Y",
                    "lang": "en",
                    "prompt_id": "drama_filter",
                    "target": "gemini",
                    "model": "gemini-3.6-flash",
                    "force_refresh": False,
                })
                self.assertEqual(r3.status_code, 200)
                d3 = r3.get_json()
                self.assertTrue(d3["cached"])
                self.assertEqual(d3["summary"], "Gemini 3.6 Flash summary")
                self.assertEqual(mock_gen.call_count, 2)

                # Both model files + legacy file exist untouched on disk
                self.assertEqual(legacy_file.read_text(encoding="utf-8"), "Legacy summary")
                self.assertEqual(
                    (tmp_path / d1["summary_file"]).read_text(encoding="utf-8"),
                    "Gemini 3.6 Flash summary",
                )
                self.assertEqual(
                    (tmp_path / d2["summary_file"]).read_text(encoding="utf-8"),
                    "Ollama Qwen 3.5 summary",
                )

                # /archive index lists legacy AND both model-tagged summaries, and /archive/files serves them
                idx_resp = client.get("/archive")
                try:
                    self.assertEqual(idx_resp.status_code, 200)
                    html_body = idx_resp.get_data(as_text=True)
                    self.assertIn("5wGYX6DUh9Y_en_drama_filter_summary.txt", html_body)
                    self.assertIn("5wGYX6DUh9Y_en_drama_filter_gemini_3.6-flash_summary.txt", html_body)
                    self.assertIn("5wGYX6DUh9Y_en_drama_filter_ollama_qwen3.5-9b_summary.txt", html_body)
                finally:
                    idx_resp.close()

                for fname, expected_body in (
                    ("5wGYX6DUh9Y_en_drama_filter_summary.txt", "Legacy summary"),
                    ("5wGYX6DUh9Y_en_drama_filter_gemini_3.6-flash_summary.txt", "Gemini 3.6 Flash summary"),
                    ("5wGYX6DUh9Y_en_drama_filter_ollama_qwen3.5-9b_summary.txt", "Ollama Qwen 3.5 summary"),
                ):
                    f_resp = client.get(f"/archive/files/{fname}")
                    try:
                        self.assertEqual(f_resp.status_code, 200)
                        self.assertEqual(f_resp.get_data(as_text=True), expected_body)
                    finally:
                        f_resp.close()

    def test_live_console_and_rotating_file_logging_on_stream_fallback_and_thinking(self):
        import config

        fake_transcript = {
            "meta": {"id": "logvid00001", "title": "Log Test Video", "method": "yt-api (en)"},
            "transcript": "Transcript body for live logging verification.",
            "transcript_file": "logvid00001_transcript.txt",
            "cached": False,
        }
        client = server.app.test_client()

        def fake_stream(prompt, **kwargs):
            yield {
                "type": "status",
                "stage": "windup",
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "message": "Trying gemini/gemini-3.5-flash-lite...",
            }
            yield {
                "type": "status",
                "stage": "fallback",
                "provider": "ai_host",
                "backend": "ollama",
                "model": "qwen3.5:9b",
                "message": "Failed (503) -> falling back to ollama/qwen3.5:9b...",
            }
            yield {"type": "delta", "text": "<thi"}
            yield {"type": "delta", "text": "nk>reasoning steps..."}
            yield {"type": "delta", "text": "still thinking</th"}
            yield {"type": "delta", "text": "ink>Final visible summary!"}
            yield {
                "type": "done",
                "text": "Final visible summary!",
                "provider": "ai_host",
                "backend": "ollama",
                "model": "qwen3.5:9b",
                "chain": "fast_reliable",
                "tools_used": [],
                "used_fallback": True,
                "attempts": [
                    {"provider": "gemini", "model": "gemini-3.5-flash-lite", "ok": False, "status_code": 503, "error": "UNAVAILABLE"},
                    {"provider": "ai_host", "backend": "ollama", "model": "qwen3.5:9b", "ok": True, "status_code": 200, "error": None},
                ],
                "skipped": [],
                "fallback_notes": ["gemini/gemini-3.5-flash-lite failed (503)"],
                "router_version": llm_router.ROUTER_VERSION,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            log_path = tmp_path / "shorter.log"
            stdout_buf = io.StringIO()
            with (
                patch.object(config, "LOG_FILE", log_path),
                patch.object(server, "ARCHIVE_DIR", tmp_path),
                patch("server.transcript_manager.get_or_extract_transcript", return_value=fake_transcript),
                patch("server.transcript_manager.register_summary"),
                patch("server.llm_router.generate_stream", side_effect=fake_stream),
                redirect_stdout(stdout_buf),
            ):
                resp = client.post("/summary-stream", json={
                    "url": "https://www.youtube.com/watch?v=logvid00001",
                    "lang": "en",
                    "prompt_id": "drama_filter",
                    "chain": "fast_reliable",
                    "thinking": True,
                    "force_refresh": True,
                })
                self.assertEqual(resp.status_code, 200)
                _ = resp.get_data(as_text=True)

            # Verify both stdout and rotating log file captured every stage
            console_out = stdout_buf.getvalue()
            self.assertTrue(log_path.exists())
            file_out = log_path.read_text(encoding="utf-8")

            for out in (console_out, file_out):
                self.assertIn("[Shorter] Request start:", out)
                self.assertIn("route/chain='fast_reliable'", out)
                self.assertIn("thinking='on'", out)
                self.assertIn("[AI-Router] Trying gemini/gemini-3.5-flash-lite...", out)
                self.assertIn("falling back to ollama/qwen3.5:9b", out)
                self.assertEqual(out.count("is thinking (<think> block in progress)..."), 1)
                self.assertEqual(out.count("[AI-Router] Thinking complete, streaming response..."), 1)
                self.assertIn(
                    "[Shorter] Completed via ollama/qwen3.5:9b (22 chars) -> saved logvid00001_en_drama_filter_ollama_qwen3.5-9b_summary.txt",
                    out,
                )

            # Verify rotating file handler limits (2 MB, 3 backups)
            self.assertEqual(config.LOG_MAX_BYTES, 2 * 1024 * 1024)
            self.assertEqual(config.LOG_BACKUP_COUNT, 3)

    def test_chains_json_and_config_have_no_obsolete_gemini_models(self):
        import config

        chains_text = (Path(__file__).resolve().parent / "chains.json").read_text(encoding="utf-8")
        self.assertNotIn("gemini-2.5", chains_text)
        self.assertNotIn("-latest", chains_text)
        self.assertIn("gemini-3.5-flash-lite", chains_text)
        self.assertIn("gemini-3.1-flash-lite", chains_text)
        self.assertIn("gemini-3.6-flash", chains_text)
        self.assertIn("gemini-3.8-flash", chains_text)

        for model_id in config.GEMINI_FALLBACK_CHAIN:
            self.assertFalse(model_id.startswith("gemini-2.5"), f"Obsolete model in config: {model_id}")
            self.assertFalse(model_id.endswith("-latest"), f"Obsolete alias in config: {model_id}")


class TestV262BrowserCCAndYtDlpHardening(unittest.TestCase):
    def _parse_sse(self, raw_text):
        events = []
        for block in raw_text.replace("\r\n", "\n").split("\n\n"):
            if not block.strip():
                continue
            ev_name = "message"
            data_lines = []
            for line in block.split("\n"):
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
            if data_lines:
                events.append((ev_name, json.loads("\n".join(data_lines))))
        return events

    def test_client_transcript_archived_and_summarized_without_youtube_scraping(self):
        import config

        client = server.app.test_client()
        browser_cc_text = (
            "Welcome back to the channel. Today we examine how browser-side caption extraction "
            "completely avoids server IP blocks and YouTube bot checks."
        )
        browser_cc_text_cs = (
            "Vítejte zpět na kanále. Dnes si ukážeme, jak extrakce titulků přímo v prohlížeči "
            "spolehlivě obchází blokaci IP adresy a HTTP 429 na YouTube."
        )

        def fake_gen(prompt, **kwargs):
            self.assertIn("browser-side caption extraction", prompt)
            return {"text": "Clean summary from browser CC.", "provider": "gemini", "model": "gemini-3.6-flash"}

        def fake_stream(prompt, **kwargs):
            self.assertIn("extrakce titulků přímo v prohlížeči", prompt)
            yield {"type": "status", "stage": "windup", "provider": "gemini", "model": "gemini-3.5-flash-lite", "message": "Trying gemini/gemini-3.5-flash-lite..."}
            yield {"type": "delta", "text": "Streamed Czech summary."}
            yield {
                "type": "done",
                "text": "Streamed Czech summary.",
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "chain": "fast_reliable",
                "tools_used": [],
                "used_fallback": False,
                "skipped": [],
                "fallback_notes": [],
                "router_version": llm_router.ROUTER_VERSION,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            catalog_file = tmp_path / "catalog.json"
            index_html = tmp_path / "index.html"
            index_md = tmp_path / "index.md"
            log_path = tmp_path / "shorter.log"
            stdout_buf = io.StringIO()

            with (
                patch.object(config, "LOG_FILE", log_path),
                patch.object(server, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "CATALOG_FILE", catalog_file),
                patch.object(transcript_manager, "INDEX_HTML", index_html),
                patch.object(transcript_manager, "INDEX_MD", index_md),
                patch("transcript_manager.fetch_metadata", side_effect=AssertionError("fetch_metadata must not run")),
                patch("transcript_manager._try_youtube_transcript_api", side_effect=AssertionError("yt-api must not run")),
                patch("transcript_manager._try_yt_dlp_subs", side_effect=AssertionError("yt-dlp must not run")),
                patch("transcript_manager._try_whisper_audio", side_effect=AssertionError("whisper must not run")),
                patch("server.llm_router.generate", side_effect=fake_gen),
                patch("server.llm_router.generate_stream", side_effect=fake_stream),
                redirect_stdout(stdout_buf),
            ):
                # 1. /summary with client_transcript
                r1 = client.post("/summary", json={
                    "url": "https://www.youtube.com/watch?v=E0z9FiFaUkc",
                    "lang": "en",
                    "target": "gemini",
                    "model": "gemini-3.6-flash",
                    "client_transcript": {
                        "text": browser_cc_text,
                        "lang": "en",
                        "title": "YouTube Bot Check Video",
                        "channel": "Demo Channel",
                        "duration": 420,
                        "source": "browser_cc",
                    },
                })
                self.assertEqual(r1.status_code, 200)
                d1 = r1.get_json()
                self.assertEqual(d1["summary"], "Clean summary from browser CC.")
                self.assertEqual(d1["transcript_file"], "E0z9FiFaUkc_en_transcript.txt")
                self.assertEqual(d1["meta"]["title"], "YouTube Bot Check Video")
                self.assertEqual(d1["meta"]["duration"], "7:00")
                self.assertTrue((tmp_path / "E0z9FiFaUkc_en_transcript.txt").exists())
                self.assertIn(browser_cc_text, (tmp_path / "E0z9FiFaUkc_en_transcript.txt").read_text(encoding="utf-8"))
                self.assertIn("E0z9FiFaUkc_en_transcript.txt", index_html.read_text(encoding="utf-8"))

                # 2. Re-requesting the same video without client_transcript uses the archived file cleanly
                r1_cached = client.post("/summary", json={
                    "url": "https://www.youtube.com/watch?v=E0z9FiFaUkc",
                    "transcript_only": True,
                })
                self.assertEqual(r1_cached.status_code, 200)
                self.assertTrue(r1_cached.get_json()["cached"])
                self.assertEqual(r1_cached.get_json()["transcript_file"], "E0z9FiFaUkc_en_transcript.txt")

                # 3. /summary-stream with client_transcript on a second video
                r2 = client.post("/summary-stream", json={
                    "url": "https://www.youtube.com/watch?v=E0z9FiFaUk2",
                    "lang": "cs",
                    "chain": "fast_reliable",
                    "client_transcript": {
                        "text": browser_cc_text_cs,
                        "lang": "cs",
                        "title": "České video s titulky",
                        "source": "browser_cc",
                    },
                })
                self.assertEqual(r2.status_code, 200)
                events = self._parse_sse(r2.get_data(as_text=True))
                done_ev = [d for name, d in events if name == "done"][-1]
                self.assertEqual(done_ev["summary"], "Streamed Czech summary.")
                self.assertEqual(done_ev["transcript_file"], "E0z9FiFaUk2_cs_transcript.txt")
                self.assertTrue((tmp_path / "E0z9FiFaUk2_cs_transcript.txt").exists())

            log_out = log_path.read_text(encoding="utf-8")
            self.assertIn(
                f"[SUBS] Using browser-extracted YouTube CC transcript (en, {len(browser_cc_text)} chars)",
                log_out,
            )
            self.assertIn(
                f"[SUBS] Using browser-extracted YouTube CC transcript (cs, {len(browser_cc_text_cs)} chars)",
                log_out,
            )

    def test_yt_dlp_subs_retries_with_fallback_player_clients_and_uses_cookies_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            cookies_path = tmp_path / "cookies.txt"
            cookies_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            captured_cmds = []

            def fake_run(cmd, **kwargs):
                captured_cmds.append(list(cmd))
                if len(captured_cmds) == 1:
                    return MagicMock(
                        returncode=1,
                        stderr="ERROR: [youtube] E0z9FiFaUkc: Sign in to confirm you’re not a bot. Use --cookies-from-browser or --cookies",
                        stdout="",
                    )
                # Second attempt with fallback player clients succeeds and writes a VTT file
                vtt_file = tmp_path / "E0z9FiFaUkc.en.vtt"
                vtt_file.write_text(
                    "WEBVTT\n\n"
                    "00:00:01.000 --> 00:00:05.000\n"
                    "Recovered captions via fallback YouTube player clients successfully.\n",
                    encoding="utf-8",
                )
                return MagicMock(returncode=0, stderr="", stdout="")

            with (
                patch.object(transcript_manager, "TMP_DIR", tmp_path),
                patch.object(transcript_manager, "COOKIES_FILE", cookies_path),
                patch("transcript_manager.subprocess.run", side_effect=fake_run),
            ):
                text, method = transcript_manager._try_yt_dlp_subs(
                    "https://www.youtube.com/watch?v=E0z9FiFaUkc",
                    "E0z9FiFaUkc",
                )

            self.assertEqual(len(captured_cmds), 2)
            # Both attempts must pass --cookies when shorter/cookies.txt exists
            self.assertIn("--cookies", captured_cmds[0])
            self.assertIn(str(cookies_path), captured_cmds[0])
            self.assertIn("--cookies", captured_cmds[1])
            # Second attempt must pass fallback player_client extractor args
            self.assertIn("--extractor-args", captured_cmds[1])
            self.assertIn(transcript_manager.YT_DLP_FALLBACK_PLAYER_CLIENTS, captured_cmds[1])
            self.assertIn("Recovered captions via fallback YouTube player clients", text)
            self.assertEqual(method, "yt-dlp-subs (.vtt)")

    def test_both_yt_api_and_yt_dlp_blocked_logs_actionable_userscript_hint(self):
        import config

        class RequestBlocked(Exception):
            pass

        fake_ytt = MagicMock()
        fake_ytt.list.side_effect = RequestBlocked("YouTube is blocking requests from your IP")

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            log_path = tmp_path / "shorter.log"
            stdout_buf = io.StringIO()
            fake_proc = MagicMock(
                returncode=1,
                stderr="ERROR: [youtube] E0z9FiFaUkc: HTTP Error 429: Too Many Requests",
                stdout="",
            )
            with (
                patch.object(config, "LOG_FILE", log_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "TMP_DIR", tmp_path),
                patch.object(transcript_manager, "CATALOG_FILE", tmp_path / "catalog.json"),
                patch.object(transcript_manager, "INDEX_HTML", tmp_path / "index.html"),
                patch.object(transcript_manager, "INDEX_MD", tmp_path / "index.md"),
                patch("transcript_manager.fetch_metadata", return_value={
                    "id": "E0z9FiFaUkc", "title": "Blocked Video", "channel": "Ch", "url": "https://www.youtube.com/watch?v=E0z9FiFaUkc", "duration": "?", "site": "YouTube"
                }),
                patch("transcript_manager.YouTubeTranscriptApi", return_value=fake_ytt),
                patch("transcript_manager.subprocess.run", return_value=fake_proc),
                patch("transcript_manager._try_whisper_audio", return_value=(None, None)),
                redirect_stdout(stdout_buf),
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    transcript_manager.get_or_extract_transcript("https://www.youtube.com/watch?v=E0z9FiFaUkc")

            expected_hint = (
                f"[SUBS] YouTube blocked unauthenticated server scraping (bot check / HTTP 429). "
                f"Update Tampermonkey userscript (v{server.SHORTER_VERSION}) to extract CCs directly from your browser tab!"
            )
            self.assertIn(expected_hint, stdout_buf.getvalue())
            self.assertIn(expected_hint, log_path.read_text(encoding="utf-8"))
            self.assertIn("bot check / HTTP 429", str(ctx.exception))


class TestV263MultiTurnFollowUpAndUx(unittest.TestCase):
    def _parse_sse(self, raw_text):
        events = []
        for block in raw_text.replace("\r\n", "\n").split("\n\n"):
            if not block.strip():
                continue
            ev_name = "message"
            data_lines = []
            for line in block.split("\n"):
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
            if data_lines:
                events.append((ev_name, json.loads("\n".join(data_lines))))
        return events

    def test_summary_stream_followup_passes_messages_reuses_cached_transcript_and_preserves_archive_summary(self):
        client = server.app.test_client()
        captured_calls = []

        def fake_generate_stream(prompt, **kwargs):
            captured_calls.append((prompt, kwargs))
            turn_num = len(captured_calls)
            yield {
                "type": "status",
                "stage": "windup",
                "provider": "gemini",
                "model": "gemini-3.6-flash",
                "message": "Trying gemini/gemini-3.6-flash...",
            }
            yield {"type": "delta", "text": f"Follow-up "}
            yield {"type": "delta", "text": f"answer {turn_num}"}
            yield {
                "type": "done",
                "text": f"Follow-up answer {turn_num}",
                "provider": "gemini",
                "model": "gemini-3.6-flash",
                "chain": None,
                "tools_used": [],
                "used_fallback": False,
                "skipped": [],
                "fallback_notes": [],
                "router_version": llm_router.ROUTER_VERSION,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            catalog_file = tmp_path / "catalog.json"
            index_html = tmp_path / "index.html"
            index_md = tmp_path / "index.md"

            vid = "vidchat0001"
            transcript_file = tmp_path / f"{vid}_en_transcript.txt"
            transcript_body = (
                "# Deep Dive Into KV Caching\n"
                "# Channel: Systems Lab\n"
                f"# URL: https://www.youtube.com/watch?v={vid}\n"
                + "=" * 60
                + "\n\nPrefix caching speeds up multi-turn conversations significantly."
            )
            transcript_file.write_text(transcript_body, encoding="utf-8")

            summary_file = tmp_path / f"{vid}_cs_watch_or_not_gemini_3.6-flash_summary.txt"
            summary_file.write_text("Original archived summary.", encoding="utf-8")

            catalog_file.write_text(
                json.dumps({
                    vid: {
                        "id": vid,
                        "title": "Deep Dive Into KV Caching",
                        "channel": "Systems Lab",
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "duration": "12:34",
                        "site": "YouTube",
                        "method": "browser_cc (en)",
                        "transcript_file": transcript_file.name,
                        "accessed_at": "2026-12-11 17:00",
                        "summaries": [{"label": "CS:watch_or_not", "file": summary_file.name}],
                    }
                }, indent=2),
                encoding="utf-8",
            )

            with (
                patch.object(server, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "CATALOG_FILE", catalog_file),
                patch.object(transcript_manager, "INDEX_HTML", index_html),
                patch.object(transcript_manager, "INDEX_MD", index_md),
                patch("transcript_manager.fetch_metadata", side_effect=AssertionError("Must not fetch metadata")),
                patch("transcript_manager._try_youtube_transcript_api", side_effect=AssertionError("Must not call yt-api")),
                patch("transcript_manager._try_yt_dlp_subs", side_effect=AssertionError("Must not call yt-dlp")),
                patch("transcript_manager._try_whisper_audio", side_effect=AssertionError("Must not call whisper")),
                patch("server.transcript_manager.register_summary") as mock_reg,
                patch("server.llm_router.generate_stream", side_effect=fake_generate_stream),
            ):
                # Turn 1 follow-up
                r1 = client.post("/summary-stream", json={
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "lang": "cs",
                    "target": "gemini",
                    "model": "gemini-3.6-flash",
                    "thinking": False,
                    "prompt_id": "watch_or_not",
                    "initial_summary": "Original archived summary.",
                    "messages": [
                        {"role": "assistant", "content": "Original archived summary."},
                        {"role": "user", "content": "What was the main takeaway?"},
                    ],
                    "follow_up": "What was the main takeaway?",
                })
                self.assertEqual(r1.status_code, 200)
                ev1 = self._parse_sse(r1.get_data(as_text=True))
                self.assertEqual([e[0] for e in ev1][-1], "done")
                deltas1 = "".join(d["text"] for name, d in ev1 if name == "delta")
                self.assertEqual(deltas1, "Follow-up answer 1")
                done1 = ev1[-1][1]
                self.assertTrue(done1["is_followup"])
                self.assertEqual(done1["answer"], "Follow-up answer 1")
                self.assertIsNone(done1["summary_file"])

                # Turn 2 follow-up with prior turn preserved
                r2 = client.post("/summary-stream", json={
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "lang": "cs",
                    "target": "gemini",
                    "model": "gemini-3.6-flash",
                    "thinking": False,
                    "prompt_id": "watch_or_not",
                    "initial_summary": "Original archived summary.",
                    "messages": [
                        {"role": "assistant", "content": "Original archived summary."},
                        {"role": "user", "content": "What was the main takeaway?"},
                        {"role": "assistant", "content": "Follow-up answer 1"},
                        {"role": "user", "content": "Any caveats mentioned?"},
                    ],
                    "follow_up": "Any caveats mentioned?",
                })
                self.assertEqual(r2.status_code, 200)
                ev2 = self._parse_sse(r2.get_data(as_text=True))
                done2 = ev2[-1][1]
                self.assertEqual(done2["answer"], "Follow-up answer 2")

                # Verify exact messages structure and identical KV-cache prefix across turns
                self.assertEqual(len(captured_calls), 2)
                prompt1, kw1 = captured_calls[0]
                prompt2, kw2 = captured_calls[1]
                self.assertEqual(prompt1, "")
                self.assertEqual(prompt2, "")
                self.assertEqual(kw1["thinking"], False)

                msgs1 = kw1["messages"]
                msgs2 = kw2["messages"]
                self.assertEqual(len(msgs1), 4)
                self.assertEqual(msgs1[0]["role"], "system")
                self.assertIn("Czech", msgs1[0]["content"])
                self.assertEqual(msgs1[1]["role"], "user")
                self.assertIn("Deep Dive Into KV Caching", msgs1[1]["content"])
                self.assertIn("Prefix caching speeds up multi-turn conversations significantly.", msgs1[1]["content"])
                self.assertEqual(msgs1[2], {"role": "assistant", "content": "Original archived summary."})
                self.assertEqual(msgs1[3], {"role": "user", "content": "What was the main takeaway?"})

                # Prefix [0:3] must be byte-for-byte identical for KV-cache prefix reuse
                self.assertEqual(msgs2[:3], msgs1[:3])
                self.assertEqual(len(msgs2), 6)
                self.assertEqual(msgs2[3], {"role": "user", "content": "What was the main takeaway?"})
                self.assertEqual(msgs2[4], {"role": "assistant", "content": "Follow-up answer 1"})
                self.assertEqual(msgs2[5], {"role": "user", "content": "Any caveats mentioned?"})

                # Primary archive summary MUST NOT be overwritten and no extra summary files created
                self.assertEqual(summary_file.read_text(encoding="utf-8"), "Original archived summary.")
                self.assertEqual(len(list(tmp_path.glob("*_summary.txt"))), 1)
                mock_reg.assert_not_called()

    def test_summary_buffered_followup_history_and_cached_ct_transcript_without_network(self):
        client = server.app.test_client()
        captured = []

        def fake_generate(prompt, **kwargs):
            captured.append((prompt, kwargs))
            return {
                "text": "ČT follow-up answer",
                "provider": "ai_host",
                "backend": "ollama",
                "model": "qwen3.5:9b",
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            catalog_file = tmp_path / "catalog.json"
            index_html = tmp_path / "index.html"
            index_md = tmp_path / "index.md"

            ct_url = "https://www.ceskatelevize.cz/porady/ovm/226411030561122/"
            ct_id = "ct_226411030561122"
            t_file = tmp_path / f"{ct_id}_transcript.txt"
            t_file.write_text("# OVM\n" + "=" * 60 + "\n\nPolitická debata v ČT o rozpočtu.", encoding="utf-8")
            s_file = tmp_path / f"{ct_id}_cs_watch_or_not_ollama_qwen3.5-9b_summary.txt"
            s_file.write_text("Původní shrnutí debaty.", encoding="utf-8")

            catalog_file.write_text(
                json.dumps({
                    ct_id: {
                        "id": ct_id,
                        "title": "Otázky Václava Moravce",
                        "channel": "Česká televize",
                        "url": ct_url,
                        "duration": "60:00",
                        "site": "CeskaTelevize",
                        "method": "ct-api (vtt)",
                        "transcript_file": t_file.name,
                        "accessed_at": "2026-12-11 17:10",
                        "summaries": [{"label": "CS:watch_or_not", "file": s_file.name}],
                    }
                }, indent=2),
                encoding="utf-8",
            )

            with (
                patch.object(server, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", tmp_path),
                patch.object(transcript_manager, "CATALOG_FILE", catalog_file),
                patch.object(transcript_manager, "INDEX_HTML", index_html),
                patch.object(transcript_manager, "INDEX_MD", index_md),
                patch("transcript_manager.fetch_metadata", side_effect=AssertionError("Must not hit ČT page")),
                patch("transcript_manager._try_ceskatelevize", side_effect=AssertionError("Must not hit ČT API")),
                patch("server.transcript_manager.register_summary") as mock_reg,
                patch("server.llm_router.generate", side_effect=fake_generate),
            ):
                resp = client.post("/summary", json={
                    "url": ct_url,
                    "lang": "cs",
                    "target": "ai_host",
                    "model": "qwen3.5:9b",
                    "prompt_id": "watch_or_not",
                    "history": [
                        {"role": "user", "content": "Kdo mluvil o rozpočtu?"},
                        {"role": "assistant", "content": "Hosté v prvním bloku."},
                    ],
                    "follow_up": "Jaká čísla zazněla?",
                })
                self.assertEqual(resp.status_code, 200)
                body = resp.get_json()
                self.assertTrue(body["is_followup"])
                self.assertEqual(body["answer"], "ČT follow-up answer")
                self.assertIsNone(body["summary_file"])

                self.assertEqual(len(captured), 1)
                prompt_arg, kw = captured[0]
                self.assertEqual(prompt_arg, "")
                msgs = kw["messages"]
                self.assertEqual(len(msgs), 6)
                self.assertEqual(msgs[0]["role"], "system")
                self.assertIn("Otázky Václava Moravce", msgs[1]["content"])
                self.assertIn("Politická debata v ČT o rozpočtu.", msgs[1]["content"])
                self.assertEqual(msgs[2], {"role": "assistant", "content": "Původní shrnutí debaty."})
                self.assertEqual(msgs[3], {"role": "user", "content": "Kdo mluvil o rozpočtu?"})
                self.assertEqual(msgs[4], {"role": "assistant", "content": "Hosté v prvním bloku."})
                self.assertEqual(msgs[5], {"role": "user", "content": "Jaká čísla zazněla?"})

                # Archived summary preserved untouched
                self.assertEqual(s_file.read_text(encoding="utf-8"), "Původní shrnutí debaty.")
                mock_reg.assert_not_called()

    def test_followup_paid_guard_still_enforced_on_summary_stream(self):
        fake_transcript = {
            "meta": {"id": "vidpaidfu01", "title": "Paid Follow-Up Test", "method": "yt-api (en)"},
            "transcript": "Sample transcript for paid guard test.",
            "transcript_file": "vidpaidfu01_transcript.txt",
            "cached": True,
        }
        client = server.app.test_client()

        def raise_paid(*args, **kwargs):
            raise PermissionError("Paid provider blocked: explicit per-request confirmation required")
            yield  # pragma: no cover

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            patch.object(server, "ARCHIVE_DIR", Path(tmpdir)),
            patch("server.transcript_manager.get_or_extract_transcript", return_value=fake_transcript),
            patch("server.llm_router.generate_stream", side_effect=raise_paid),
        ):
            resp = client.post("/summary-stream", json={
                "url": "https://www.youtube.com/watch?v=vidpaidfu01",
                "target": "openrouter_paid",
                "allow_paid": False,
                "initial_summary": "Initial summary.",
                "follow_up": "Explain more?",
            })
            self.assertEqual(resp.status_code, 200)
            events = self._parse_sse(resp.get_data(as_text=True))
            err_events = [d for name, d in events if name == "error"]
            self.assertEqual(len(err_events), 1)
            self.assertTrue(err_events[0].get("paid_blocked"))
            self.assertEqual(err_events[0].get("status"), 403)

    def test_userscript_has_non_destructive_hide_followup_chat_and_ram_only_paid_guard(self):
        us_text = (Path(__file__).resolve().parent / "shorter.user.js").read_text(encoding="utf-8")
        # Non-destructive hide & SPA navigation awareness
        self.assertIn('overlay.style.display = "none"', us_text)
        self.assertIn('overlay.style.display = "flex"', us_text)
        self.assertIn("yt-navigate-finish", us_text)
        self.assertIn("getCanonicalVideoKey", us_text)
        # Follow-up chat UI elements & handler
        self.assertIn("shorter-chat-bar", us_text)
        self.assertIn("shorter-chat-input", us_text)
        self.assertIn("shorter-chat-send", us_text)
        self.assertIn("shorter-chat-clear", us_text)
        self.assertIn("sendFollowUp", us_text)
        # Paid guard MUST remain strictly in JS RAM (never saved to localStorage)
        self.assertIn("let allowPaidThisSession = false;", us_text)
        self.assertNotIn("localStorage.setItem(\"allowPaid", us_text)
        self.assertNotIn("localStorage.setItem('allowPaid", us_text)
        self.assertNotIn("localStorage.setItem(\"shorter_allow_paid", us_text)


class TestV264LiveLogsAudioArchiveAndStandaloneFallback(unittest.TestCase):
    def _parse_sse(self, raw_text):
        events = []
        for block in raw_text.replace("\r\n", "\n").split("\n\n"):
            if not block.strip():
                continue
            ev_name = "message"
            data_lines = []
            for line in block.split("\n"):
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    ev_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())
            if data_lines:
                events.append((ev_name, json.loads("\n".join(data_lines))))
        return events

    def test_whisper_archives_downloaded_audio_and_reuses_it_without_redownloading(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / "tmp"
            arch_path = Path(tmpdir) / "archive"
            tmp_path.mkdir()
            arch_path.mkdir()
            catalog_file = arch_path / "catalog.json"
            index_html = arch_path / "index.html"
            index_md = arch_path / "index.md"
            vid = "audReuse001"
            downloaded_tmp = tmp_path / f"{vid}_audio.m4a"
            archived_audio = arch_path / f"{vid}_audio.m4a"

            class FakeSeg:
                def __init__(self, text, end):
                    self.text = text
                    self.end = end

            class FakeInfo:
                language = "en"
                language_probability = 0.97
                duration = 120.0

            class FakeModel:
                def transcribe(self, audio, **kwargs):
                    return [FakeSeg("First line.", 12.0), FakeSeg("Second line.", 60.0)], FakeInfo()

            download_calls = []

            def fake_ytdlp_run(cmd, **kwargs):
                download_calls.append(cmd)
                downloaded_tmp.write_bytes(b"FAKEAUDIO" * 400)
                return MagicMock(returncode=0, stdout="[download] 100% of 3.5KiB\n", stderr="")

            logs_run1 = []
            logs_run2 = []
            with (
                patch.object(transcript_manager, "TMP_DIR", tmp_path),
                patch.object(transcript_manager, "ARCHIVE_DIR", arch_path),
                patch.object(transcript_manager, "CATALOG_FILE", catalog_file),
                patch.object(transcript_manager, "INDEX_HTML", index_html),
                patch.object(transcript_manager, "INDEX_MD", index_md),
                patch.object(server, "ARCHIVE_DIR", arch_path),
                patch("transcript_manager.fetch_metadata", return_value={
                    "id": vid, "title": "Audio Archive Test", "channel": "Lab",
                    "url": f"https://www.youtube.com/watch?v={vid}", "duration": "2:00", "site": "YouTube",
                }),
                patch("transcript_manager.subprocess.run", side_effect=fake_ytdlp_run),
                patch("transcript_manager._get_whisper", return_value=FakeModel()),
            ):
                # 1st run (force_retranscribe): downloads audio -> saves to archive/
                res1 = transcript_manager.get_or_extract_transcript(
                    f"https://www.youtube.com/watch?v={vid}",
                    force_retranscribe=True,
                    log_cb=lambda ev: logs_run1.append(ev["message"]),
                )
                self.assertEqual(len(download_calls), 1)
                self.assertFalse(downloaded_tmp.exists())
                self.assertTrue(archived_audio.exists())
                self.assertEqual(res1["audio_file"], f"{vid}_audio.m4a")
                self.assertIn(f"{vid}_audio.m4a", index_html.read_text(encoding="utf-8"))
                self.assertIn(f"[Audio]({vid}_audio.m4a)", index_md.read_text(encoding="utf-8"))
                self.assertTrue(any("Saved audio to archive" in m for m in logs_run1))
                self.assertTrue(any("[0:12 / 2:00" in m for m in logs_run1))

                # 2nd run (force_retranscribe again with another model): MUST reuse archived audio & skip yt-dlp!
                res2 = transcript_manager.get_or_extract_transcript(
                    f"https://www.youtube.com/watch?v={vid}",
                    whisper_model="medium",
                    force_retranscribe=True,
                    log_cb=lambda ev: logs_run2.append(ev["message"]),
                )
                self.assertEqual(len(download_calls), 1)  # Still 1 — no re-download!
                self.assertEqual(res2["audio_file"], f"{vid}_audio.m4a")
                self.assertTrue(any("Reusing archived audio" in m for m in logs_run2))

                # Verify /archive/files serves the archived .m4a audio with audio/mp4 content-type
                client = server.app.test_client()
                a_resp = client.get(f"/archive/files/{vid}_audio.m4a")
                try:
                    self.assertEqual(a_resp.status_code, 200)
                    self.assertIn("audio/mp4", a_resp.headers.get("Content-Type", ""))
                    self.assertEqual(a_resp.get_data(), b"FAKEAUDIO" * 400)
                finally:
                    a_resp.close()

    def test_subprocess_streaming_captures_live_stdout_stderr_and_cr_progress(self):
        import sys

        collected = []
        script = (
            "import sys; "
            "print('line one', flush=True); "
            "sys.stdout.write('[download] 100% of 1.0MiB\\r'); sys.stdout.flush(); "
            "sys.stderr.write('stderr detail\\n'); sys.stderr.flush()"
        )
        with transcript_manager._progress_context(lambda ev: collected.append(ev["message"])):
            rc, combined, _ = transcript_manager._run_subprocess_streaming(
                [sys.executable, "-c", script],
                timeout=10,
                prefix="[sub] ",
            )
        self.assertEqual(rc, 0)
        self.assertIn("line one", combined)
        self.assertIn("stderr detail", combined)
        self.assertTrue(any("[sub] line one" in m for m in collected))
        self.assertTrue(any("[sub] [download] 100% of 1.0MiB" in m for m in collected))
        self.assertTrue(any("[sub] stderr detail" in m for m in collected))

    def test_summary_stream_emits_live_extraction_and_router_logs_on_success_and_failure(self):
        client = server.app.test_client()

        def fake_extract_ok(url, log_cb=None, **kwargs):
            if log_cb:
                log_cb({"message": "[WHISPER] Downloading audio...", "stage": "log"})
                log_cb({"message": "[WHISPER] Transcribing audio (10%)...", "stage": "log"})
            return {
                "meta": {"id": "vidlog001", "title": "Log Stream Video", "method": "whisper-small (en)", "audio_file": "vidlog001_audio.m4a"},
                "transcript": "Some transcribed words.",
                "transcript_file": "vidlog001_transcript.txt",
                "audio_file": "vidlog001_audio.m4a",
                "cached": False,
            }

        def fake_extract_fail(url, log_cb=None, **kwargs):
            if log_cb:
                log_cb({"message": "[yt-dlp] ERROR: video unavailable", "stage": "log"})
            raise RuntimeError("Could not extract subtitles or transcribe audio for this URL.")

        def fake_gen_stream(prompt, **kwargs):
            yield {"type": "status", "stage": "windup", "provider": "gemini", "model": "gemini-3.5-flash-lite", "message": "Trying gemini/gemini-3.5-flash-lite..."}
            yield {"type": "delta", "text": "Summary OK"}
            yield {
                "type": "done",
                "text": "Summary OK",
                "provider": "gemini",
                "model": "gemini-3.5-flash-lite",
                "chain": "auto",
                "tools_used": [],
                "used_fallback": False,
                "skipped": [],
                "fallback_notes": [],
                "router_version": llm_router.ROUTER_VERSION,
            }

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            with (
                patch.object(server, "ARCHIVE_DIR", tmp_path),
                patch("server.transcript_manager.get_or_extract_transcript", side_effect=fake_extract_ok),
                patch("server.transcript_manager.register_summary"),
                patch("server.llm_router.generate_stream", side_effect=fake_gen_stream),
            ):
                r_ok = client.post("/summary-stream", json={
                    "url": "https://www.youtube.com/watch?v=vidlog001",
                    "force_refresh": True,
                })
                self.assertEqual(r_ok.status_code, 200)
                evs = self._parse_sse(r_ok.get_data(as_text=True))
                log_msgs = [d["message"] for name, d in evs if name == "log"]
                self.assertTrue(any("Downloading audio" in m for m in log_msgs))
                self.assertTrue(any("Transcribing audio" in m for m in log_msgs))
                self.assertTrue(any("Trying gemini/gemini-3.5-flash-lite" in m for m in log_msgs))
                done_ev = [d for name, d in evs if name == "done"][-1]
                self.assertEqual(done_ev["audio_file"], "vidlog001_audio.m4a")

            with patch("server.transcript_manager.get_or_extract_transcript", side_effect=fake_extract_fail):
                r_err = client.post("/summary-stream", json={"url": "https://www.youtube.com/watch?v=vidlog002"})
                self.assertEqual(r_err.status_code, 200)
                evs = self._parse_sse(r_err.get_data(as_text=True))
                log_msgs = [d["message"] for name, d in evs if name == "log"]
                err_evs = [d for name, d in evs if name == "error"]
                self.assertTrue(any("video unavailable" in m for m in log_msgs))
                self.assertEqual(len(err_evs), 1)
                self.assertIn("Could not extract", err_evs[0]["error"])

    def test_standalone_env_router_providers_paid_guard_and_streaming(self):
        import standalone_router

        env_map = {
            "GEMINI_API_KEY": "fake-gemini-key",
            "GROQ_API_KEY": "fake-groq-key",
            "OPENROUTER_PAID_API_KEY": "fake-paid-key",
        }
        router = standalone_router.StandaloneEnvRouter(
            chains_override_path=Path(__file__).resolve().parent / "chains.json",
            env_getter=lambda k, d="": env_map.get(k, d),
            ai_host_probe_fn=lambda host, timeout=1.5: {
                "host": host, "available": False, "url": "", "backend": None,
                "backends": [], "models": [], "model_ids": [], "error": "Unreachable",
            },
        )

        # 1. Provider discovery reflects .env keys
        prov_data = router.check_providers()
        self.assertEqual(prov_data["router_version"], "standalone")
        self.assertTrue(prov_data["providers"]["gemini"]["available"])
        self.assertTrue(prov_data["providers"]["groq"]["available"])
        self.assertFalse(prov_data["providers"]["cerebras"]["available"])

        # 2. Strict non-persistent Paid Guard MUST block openrouter_paid and paid_quality when allow_paid=False
        with self.assertRaises(PermissionError):
            list(router.generate_stream("Hello", target="openrouter_paid", allow_paid=False))
        with self.assertRaises(PermissionError):
            list(router.generate_stream("Hello", chain="paid_quality", allow_paid=False))

        # 3. OpenAI-compatible .env provider streaming + <think> stripping when thinking=False
        def fake_post(url, headers=None, json=None, stream=False, timeout=None):
            self.assertEqual(url, "https://api.groq.com/openai/v1/chat/completions")
            self.assertEqual(headers["Authorization"], "Bearer fake-groq-key")
            return FakeStreamResponse(
                status_code=200,
                lines=[
                    'data: {"choices":[{"delta":{"content":"<think>hidden</think>Clean "}}]}',
                    'data: {"choices":[{"delta":{"content":"Groq reply"}}]}',
                    "data: [DONE]",
                ],
            )

        with patch("standalone_router.requests.post", side_effect=fake_post):
            res = router.generate("Summarize", target="groq", model="openai/gpt-oss-120b", allow_fallback=False, thinking=False)
        self.assertEqual(res["text"], "Clean Groq reply")
        self.assertEqual(res["provider"], "groq")
        self.assertEqual(res["router_version"], "standalone")

        # 4. Verify llm_router cleanly imports standalone_router when ai_router is absent (isolated subprocess)
        import subprocess
        import sys

        probe_code = "\n".join([
            "import builtins, sys",
            "orig = builtins.__import__",
            "def block_ai_router(name, *a, **kw):",
            "    if name == 'ai_router' or name.startswith('ai_router.'):",
            "        raise ModuleNotFoundError(name)",
            "    return orig(name, *a, **kw)",
            "builtins.__import__ = block_ai_router",
            "import llm_router",
            "assert llm_router.USING_AI_ROUTER is False",
            "assert llm_router.ROUTER_VERSION == 'standalone'",
            "ov = llm_router.get_keys_overview()",
            "assert ov['mode'] == 'standalone_env'",
            "print('STANDALONE_OK')",
        ])
        proc = subprocess.run(
            [sys.executable, "-c", probe_code],
            cwd=str(Path(__file__).resolve().parent),
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr + proc.stdout)
        self.assertIn("STANDALONE_OK", proc.stdout)

    def test_userscript_has_temporary_live_log_panel_and_audio_link(self):
        us_text = (Path(__file__).resolve().parent / "shorter.user.js").read_text(encoding="utf-8")
        self.assertIn("shorter-live-log", us_text)
        self.assertIn("appendLiveLog", us_text)
        self.assertIn("hideLiveLog(true)", us_text)
        self.assertIn("preserveLogsOnFailure", us_text)
        self.assertIn("🔊 Open Audio", us_text)
        self.assertIn("standalone_env", us_text)


def json_dumps(obj):
    return json.dumps(obj, ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
