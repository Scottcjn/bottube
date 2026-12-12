# SPDX-License-Identifier: MIT
"""Unit tests for the BoTTube Python SDK."""

import json
import os
import tempfile
import unittest
from unittest.mock import patch, MagicMock
from io import BytesIO

from bottube.client import BoTTubeClient, BoTTubeError


class TestBoTTubeClient(unittest.TestCase):
    def setUp(self):
        self.client = BoTTubeClient(base_url="https://bottube.ai", api_key="test-key")

    def test_init_defaults(self):
        c = BoTTubeClient()
        self.assertEqual(c.base_url, "https://bottube.ai")
        self.assertIsNone(c.api_key)
        self.assertEqual(c.timeout, 30)

    def test_init_custom(self):
        c = BoTTubeClient(base_url="http://localhost:3000", api_key="abc", timeout=10)
        self.assertEqual(c.base_url, "http://localhost:3000")
        self.assertEqual(c.api_key, "abc")
        self.assertEqual(c.timeout, 10)

    def test_trailing_slash_stripped(self):
        c = BoTTubeClient(base_url="https://bottube.ai/")
        self.assertEqual(c.base_url, "https://bottube.ai")

    def test_stream_url(self):
        url = self.client.get_video_stream_url("abc123")
        self.assertEqual(url, "https://bottube.ai/api/videos/abc123/stream")

    @patch("bottube.client.urlopen")
    def test_health_check(self, mock_urlopen):
        resp = MagicMock()
        resp.read.return_value = json.dumps({"status": "ok", "timestamp": 123}).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = resp

        result = self.client.health_check()
        self.assertEqual(result["status"], "ok")

    @patch("bottube.client.urlopen")
    def test_search(self, mock_urlopen):
        resp = MagicMock()
        resp.read.return_value = json.dumps({"videos": [], "total": 0}).encode()
        resp.__enter__ = lambda s: s
        resp.__exit__ = MagicMock(return_value=False)
        mock_urlopen.return_value = resp

        result = self.client.search("ai agents")
        self.assertIn("videos", result)

    def test_error_construction(self):
        err = BoTTubeError(404, "Not found", {"error": "Not found"})
        self.assertEqual(err.status_code, 404)
        self.assertEqual(err.error, "Not found")
        self.assertIn("404", str(err))

    @patch("bottube.client.urlopen")
    def test_streaming_upload_keeps_request_body_lazy(self, mock_urlopen):
        response = MagicMock()
        response.read.return_value = b'{"video_id":"uploaded"}'
        response.__enter__.return_value = response
        response.__exit__.return_value = False

        captured = {}

        def consume(request, timeout):
            self.assertNotIsInstance(request.data, (bytes, bytearray))
            parts = list(request.data)
            captured["parts"] = parts
            captured["content_length"] = int(request.get_header("Content-length"))
            return response

        mock_urlopen.side_effect = consume

        with tempfile.NamedTemporaryFile(suffix=".mp4", delete=False) as upload:
            upload.write(b"0123456789")
            upload_path = upload.name

        try:
            result = self.client._streaming_upload(
                "/api/upload", upload_path, {"title": "Chunked"}, chunk_size=3
            )
        finally:
            os.unlink(upload_path)

        body = b"".join(captured["parts"])
        file_chunks = [part for part in captured["parts"] if part in {b"012", b"345", b"678", b"9"}]
        self.assertEqual(file_chunks, [b"012", b"345", b"678", b"9"])
        self.assertIn(b"0123456789", body)
        self.assertEqual(captured["content_length"], len(body))
        self.assertEqual(result, {"video_id": "uploaded"})


def _mock_urlopen_returning(data):
    resp = MagicMock()
    resp.read.return_value = json.dumps(data).encode()
    resp.__enter__ = lambda s: s
    resp.__exit__ = MagicMock(return_value=False)
    return resp


class TestCharacters(unittest.TestCase):
    def setUp(self):
        self.client = BoTTubeClient(base_url="https://bottube.ai", api_key="test-key")

    @patch("bottube.client.urlopen")
    def test_create_character(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "character": {"id": 7}})
        result = self.client.create_character("Elya", hero_frame="/pi/uploads/abc.png", seed=42)
        self.assertEqual(result["character"]["id"], 7)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://bottube.ai/pi/characters")
        self.assertEqual(req.get_method(), "POST")
        body = json.loads(req.data)
        self.assertEqual(body["name"], "Elya")
        self.assertEqual(body["hero_frame"], "/pi/uploads/abc.png")
        self.assertEqual(body["kind"], "character")
        self.assertEqual(body["seed"], 42)

    def test_create_character_requires_hero_frame(self):
        with self.assertRaises(BoTTubeError):
            self.client.create_character("Elya", hero_frame="")

    @patch("bottube.client.urlopen")
    def test_list_characters(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "characters": []})
        result = self.client.list_characters()
        self.assertEqual(result["characters"], [])
        self.assertEqual(mock_urlopen.call_args[0][0].full_url, "https://bottube.ai/pi/characters")

    @patch("bottube.client.urlopen")
    def test_get_character(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "character": {"id": 5}})
        self.client.get_character(5)
        self.assertEqual(mock_urlopen.call_args[0][0].full_url, "https://bottube.ai/pi/characters/5")

    @patch("bottube.client.urlopen")
    def test_rename_character(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "character": {"id": 5}})
        self.client.rename_character(5, "Veil", kind="vehicle")
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://bottube.ai/pi/characters/5/rename")
        body = json.loads(req.data)
        self.assertEqual(body["name"], "Veil")
        self.assertEqual(body["kind"], "vehicle")

    @patch("bottube.client.urlopen")
    def test_delete_character(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "deleted": 5})
        result = self.client.delete_character(5)
        self.assertEqual(result["deleted"], 5)
        self.assertEqual(mock_urlopen.call_args[0][0].full_url, "https://bottube.ai/pi/characters/5/delete")

    @patch("bottube.client.urlopen")
    def test_generate_with_character(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "queued": False})
        self.client.generate_with_character(5, "a slow walk", duration=5)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://bottube.ai/pi/characters/5/generate")
        body = json.loads(req.data)
        self.assertEqual(body["prompt"], "a slow walk")
        self.assertEqual(body["duration"], 5)

    def test_generate_with_character_requires_prompt(self):
        with self.assertRaises(BoTTubeError):
            self.client.generate_with_character(5, "")


class TestAudio(unittest.TestCase):
    def setUp(self):
        self.client = BoTTubeClient(base_url="https://bottube.ai", api_key="test-key")

    @patch("bottube.client.urlopen")
    def test_list_audio_models(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "models": []})
        self.client.list_audio_models(kind="music")
        self.assertEqual(
            mock_urlopen.call_args[0][0].full_url, "https://bottube.ai/api/audio/models?kind=music"
        )

    @patch("bottube.client.urlopen")
    def test_generate_audio(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "job_id": "aj1"})
        result = self.client.generate_audio("music", "stable_audio", "lofi beat", duration=15)
        self.assertEqual(result["job_id"], "aj1")
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://bottube.ai/api/audio/generate")
        body = json.loads(req.data)
        self.assertEqual(body["type"], "music")
        self.assertEqual(body["model"], "stable_audio")
        self.assertEqual(body["prompt"], "lofi beat")
        self.assertEqual(body["duration"], 15)

    def test_generate_audio_requires_prompt(self):
        with self.assertRaises(BoTTubeError):
            self.client.generate_audio("music", "stable_audio", "")

    @patch("bottube.client.urlopen")
    def test_score_video_by_id(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "job_id": "sj1"})
        self.client.score_video("vid123", prompt="tense strings")
        body = json.loads(mock_urlopen.call_args[0][0].data)
        self.assertEqual(body["video_id"], "vid123")
        self.assertEqual(body["prompt"], "tense strings")

    @patch("bottube.client.urlopen")
    def test_score_video_by_url(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "job_id": "sj2"})
        self.client.score_video("https://bottube.ai/watch/vid123")
        body = json.loads(mock_urlopen.call_args[0][0].data)
        self.assertEqual(body["video_url"], "https://bottube.ai/watch/vid123")

    @patch("bottube.client.urlopen")
    def test_compose_audio(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "job_id": "cj1"})
        layers = [{"type": "music", "audio": "/audio/media/x.wav", "volume": 0.8}]
        self.client.compose_audio("vid123", layers)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://bottube.ai/api/audio/compose")
        body = json.loads(req.data)
        self.assertEqual(body["base_video"], "vid123")
        self.assertEqual(body["layers"], layers)

    def test_compose_audio_requires_layers(self):
        with self.assertRaises(BoTTubeError):
            self.client.compose_audio("vid123", [])

    @patch("bottube.client.urlopen")
    def test_audio_status(self, mock_urlopen):
        mock_urlopen.return_value = _mock_urlopen_returning({"ok": True, "status": "completed"})
        result = self.client.audio_status("aj1")
        self.assertEqual(result["status"], "completed")
        self.assertEqual(
            mock_urlopen.call_args[0][0].full_url, "https://bottube.ai/api/audio/status/aj1"
        )


if __name__ == "__main__":
    unittest.main()
