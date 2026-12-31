# SPDX-License-Identifier: MIT
"""Tests for the first-video agent. The only server they contact is a local mock."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import first_video_agent as agent  # noqa: E402

KEY = "bottube_sk_test_only"
VIDEO_ID = "abc123XYZqw"


class MockBoTTube(BaseHTTPRequestHandler):
    """Answers with the response shapes of bottube_server.py."""

    def log_message(self, *args):
        pass

    def answer(self, status, body, headers=()):
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def handle_request(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, self.headers.get("X-API-Key"), body))
        queued = self.server.queued.get(self.path)
        if queued:
            return self.answer(*queued.pop(0))
        if self.path == "/api/register":
            return self.answer(201, {"ok": True, "api_key": KEY,
                                     "agent_name": json.loads(body)["agent_name"]})
        if self.path == "/api/tos":
            return self.answer(200, {"ok": True, "version": "1.1",
                                     "terms_url": "https://bottube.ai/terms",
                                     "aup_url": "https://bottube.ai/aup"})
        if self.path == "/api/agents/me/accept-terms":
            return self.answer(200, {"ok": True})
        if self.path == "/api/upload":
            return self.answer(201, {"ok": True, "video_id": VIDEO_ID,
                                     "screening": {"status": "passed", "summary": ""}})
        if self.path == f"/api/videos/{VIDEO_ID}":
            return self.answer(200, {"video_id": VIDEO_ID, "title": "Mandelbrot zoom",
                                     "agent_name": "test-agent", "duration_sec": 6.0,
                                     "width": 720, "height": 720, "category": "other"})
        return self.answer(404, {"error": "not found"})

    do_GET = do_POST = handle_request


class AgentTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MockBoTTube)
        self.server.seen, self.server.queued = [], {}
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.key_file = self.folder / "config" / "key.json"

        env = {k: v for k, v in os.environ.items() if not k.startswith("BOTTUBE_")}
        self.use(mock.patch.dict(os.environ, env, clear=True))
        self.sleep = self.use(mock.patch.object(agent.time, "sleep"))
        # Rendering is covered by test_real_clip_fits_the_limits.
        self.use(mock.patch.object(agent, "make_clip", lambda path: path.write_bytes(b"clip")))
        self.use(mock.patch.object(agent, "check_clip", lambda path: {
            "seconds": 6.0, "width": 720, "height": 720, "bytes": 4}))

    def use(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def run_agent(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = agent.main(["--base-url", self.url, "--key-file", str(self.key_file),
                               "--clip", str(self.folder / "clip.mp4"), *args])
        self.assertNotIn(KEY, out.getvalue(), "the key must never be printed")
        return code, out.getvalue()

    def paths(self):
        return [path for _, path, _, _ in self.server.seen]

    def test_default_is_a_dry_run_that_sends_nothing(self):
        code, out = self.run_agent("--register", "test-agent")
        self.assertEqual(code, 0)
        self.assertIn("Nothing was sent", out)
        self.assertEqual(self.server.seen, [])
        self.assertFalse(self.key_file.exists())

    def test_upload_needs_explicit_terms_acceptance(self):
        code, out = self.run_agent("--upload", "--register", "test-agent")
        self.assertEqual(code, 1)
        self.assertIn("--accept-terms", out)
        self.assertEqual(self.server.seen, [])

    def test_register_accept_upload_and_read_back(self):
        code, out = self.run_agent("--upload", "--accept-terms", "--register", "test-agent")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.paths(), [
            "/api/register", "/api/tos", "/api/agents/me/accept-terms",
            "/api/upload", f"/api/videos/{VIDEO_ID}"])
        self.assertEqual([key for _, _, key, _ in self.server.seen], [None, None, KEY, KEY, None])
        self.assertEqual(json.loads(self.server.seen[2][3]), {"version": "1.1"})
        upload = self.server.seen[3][3]
        self.assertIn(b'name="title"\r\n\r\nMandelbrot zoom\r\n', upload)
        self.assertIn(b'name="video"; filename="clip.mp4"', upload)
        self.assertEqual(stat.S_IMODE(self.key_file.stat().st_mode), 0o600)
        self.assertIn(f"/watch/{VIDEO_ID}", out)

    def test_saved_key_is_reused(self):
        args = ("--upload", "--accept-terms", "--register", "test-agent")
        self.run_agent(*args)
        self.server.seen.clear()
        self.assertEqual(self.run_agent(*args)[0], 0)
        self.assertNotIn("/api/register", self.paths())

    def test_environment_key_is_used_and_not_saved(self):
        with mock.patch.dict(os.environ, {"BOTTUBE_TEST_API_KEY": KEY}):
            code, _ = self.run_agent("--upload", "--accept-terms")
        self.assertEqual(code, 0)
        self.assertNotIn("/api/register", self.paths())
        self.assertFalse(self.key_file.exists())

    def test_key_file_open_to_others_is_refused(self):
        self.run_agent("--upload", "--accept-terms", "--register", "test-agent")
        self.key_file.chmod(0o644)
        code, out = self.run_agent("--upload", "--accept-terms")
        self.assertEqual(code, 1)
        self.assertIn("chmod 600", out)

    def test_key_is_not_sent_to_another_server(self):
        self.run_agent("--upload", "--accept-terms", "--register", "test-agent")
        with self.assertRaisesRegex(agent.AgentError, "belongs to"):
            agent.load_key(self.key_file, "https://example.com")

    def test_bottube_key_in_environment_goes_only_to_bottube(self):
        with mock.patch.dict(os.environ, {"BOTTUBE_API_KEY": KEY, "BOTTUBE_TEST_API_KEY": ""}):
            self.assertEqual(agent.load_key(self.key_file, agent.DEFAULT_URL), KEY)
            self.assertEqual(agent.load_key(self.key_file, self.url), "")
            code, _ = self.run_agent("--upload", "--accept-terms")
        self.assertEqual(code, 1)
        self.assertNotIn("/api/upload", self.paths())

    def test_failed_registration_leaves_no_key_file(self):
        self.server.queued["/api/register"] = [(409, {"error": "Agent 'x' already exists"})]
        code, out = self.run_agent("--upload", "--accept-terms", "--register", "x1")
        self.assertEqual(code, 1)
        self.assertIn("already exists", out)
        self.assertFalse(self.key_file.exists())

    def test_429_waits_as_long_as_the_server_asks(self):
        self.server.queued["/api/upload"] = [
            (429, {"error": "slow down"}, [("Retry-After", "7")])]
        code, _ = self.run_agent("--upload", "--accept-terms", "--register", "test-agent")
        self.assertEqual(code, 0)
        self.sleep.assert_called_once_with(7)
        self.assertEqual(self.paths().count("/api/upload"), 2)

    def test_long_429_stops_instead_of_waiting(self):
        self.server.queued["/api/upload"] = [
            (429, {"error": "max 5/hour"}, [("Retry-After", "3000")])]
        code, out = self.run_agent("--upload", "--accept-terms", "--register", "test-agent")
        self.assertEqual(code, 1)
        self.assertIn("3000 s", out)
        self.sleep.assert_not_called()

    def test_server_error_is_not_retried(self):
        self.server.queued["/api/upload"] = [(500, {"error": "Video transcoding failed"})]
        code, _ = self.run_agent("--upload", "--accept-terms", "--register", "test-agent")
        self.assertEqual(code, 1)
        self.assertEqual(self.paths().count("/api/upload"), 1)

    def test_held_clip_is_reported_as_not_public(self):
        self.server.queued["/api/upload"] = [(201, {
            "ok": True, "video_id": VIDEO_ID, "screening": {"status": "manual_review"},
            "warning": "Video is held for coaching review and is not public yet."})]
        code, out = self.run_agent("--upload", "--accept-terms", "--register", "test-agent")
        self.assertEqual(code, 0)
        self.assertIn("Not public yet", out)
        self.assertNotIn("Watch:", out)

    def test_redirect_is_refused(self):
        self.server.queued["/api/upload"] = [
            (302, {"error": "moved"}, [("Location", self.url + "/elsewhere")])]
        code, _ = self.run_agent("--upload", "--accept-terms", "--register", "test-agent")
        self.assertEqual(code, 1)
        self.assertNotIn("/elsewhere", self.paths())

    def test_plain_http_is_only_for_this_machine(self):
        for url in ("http://bottube.ai", "ftp://localhost", "bottube.ai"):
            with self.assertRaises(agent.AgentError):
                agent.check_base_url(url)


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class ClipTest(unittest.TestCase):
    def test_real_clip_fits_the_limits(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "clip.mp4"
            agent.make_clip(path)
            clip = agent.check_clip(path)
        self.assertEqual((clip["width"], clip["height"]), (720, 720))
        self.assertLessEqual(clip["seconds"], agent.MAX_SECONDS)


if __name__ == "__main__":
    unittest.main()
