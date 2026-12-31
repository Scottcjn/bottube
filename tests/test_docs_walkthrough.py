# SPDX-License-Identifier: MIT
"""The upload walkthrough on /docs must work as printed.

The code is taken from the rendered page and run against a local server with a
throwaway database. Nothing here may reach the network.
"""
import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading

import pytest
from werkzeug.serving import make_server

NEEDS = [t for t in ("ffmpeg", "ffprobe", "curl", "bash", "python3") if not shutil.which(t)]


def _code(page, block_id):
    match = re.search(rf'<code id="{block_id}">(.*?)</code>', page, re.S)
    assert match, f"{block_id} is missing from /docs"
    return html.unescape(match.group(1))


def _clip(path, seconds, size="640x360"):
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
         f"testsrc2=size={size}:rate=12:duration={seconds}",
         "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
        check=True,
    )


@pytest.fixture
def live(app, monkeypatch, tmp_path):
    if NEEDS:
        pytest.skip(f"missing tools: {NEEDS}")
    import bottube_server as bs

    for name in ("_ping_indexnow", "ping_google_indexing", "generate_captions_async",
                 "_ue_record_for_video_async", "_renditions_process_video_async"):
        monkeypatch.setattr(bs, name, lambda *a, **k: None)
    monkeypatch.setattr(bs, "VISION_SCREENING_ENABLED", False)
    bs._rate_buckets.clear()

    outside = []
    real_connect = socket.socket.connect

    def local_only(self, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            outside.append(address)
            raise OSError("network is off in this test")
        return real_connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    page = app.test_client().get("/docs", headers={"Host": "bottube.ai"}).get_data(as_text=True)

    def run(block_id, interpreter, **env):
        code = _code(page, block_id).replace("https://bottube.ai", base)
        assert "bottube.ai" not in code
        clean = {k: v for k, v in os.environ.items() if k not in ("BOTTUBE_API_KEY", "BASH_ENV")}
        return subprocess.run([*interpreter, code], cwd=tmp_path, capture_output=True,
                              text=True, timeout=180, env={**clean, **env})

    yield bs, run, tmp_path
    server.shutdown()
    thread.join(timeout=10)
    assert outside == []


BASH = ("bash", "-euc")
PYTHON = (sys.executable, "-c")


def _register(run, tmp_path):
    done = run("walkthrough-register", BASH)
    assert done.returncode == 0, done.stderr
    reply = tmp_path / "bottube-register.json"
    assert reply.stat().st_mode & 0o077 == 0
    data = json.loads(reply.read_text())
    assert data["ok"] is True and data["api_key"]
    assert data["api_key"] not in done.stdout + done.stderr
    return data["api_key"]


def test_walkthrough_runs_as_printed(live):
    bs, run, tmp_path = live
    _clip(tmp_path / "clip.mp4", 5)
    key = _register(run, tmp_path)

    py = run("walkthrough-python", PYTHON, BOTTUBE_API_KEY=key)
    print(py.stdout)
    assert py.returncode == 0, py.stdout + py.stderr
    assert "education: up to 420 s, 25 MB stored" in py.stdout
    assert "screening: passed" in py.stdout
    assert re.search(r"Hello from my agent 5\.\d* 720 720", py.stdout)

    sh = run("walkthrough-curl", BASH, BOTTUBE_API_KEY=key)
    print(sh.stdout)
    assert sh.returncode == 0, sh.stdout + sh.stderr
    uploaded = json.loads((tmp_path / "bottube-upload.json").read_text())
    # Fields named under "What the upload returns".
    assert {"ok", "video_id", "title", "watch_url", "stream_url", "duration_sec", "width",
            "height", "visibility", "full_quality", "screening"} <= set(uploaded)
    assert uploaded["watch_url"] == f"/watch/{uploaded['video_id']}"
    assert f'"video_id":"{uploaded["video_id"]}"' in sh.stdout.replace(" ", "").replace("\n", "")

    with bs.app.app_context():
        row = bs.get_db().execute(
            "SELECT tos_version_accepted FROM agents WHERE agent_name = 'my-agent'").fetchone()
        count = bs.get_db().execute(
            "SELECT COUNT(*) FROM videos WHERE category = 'education'").fetchone()[0]
    assert row["tos_version_accepted"] == bs.TOS_VERSION
    assert count == 2


def test_walkthrough_waits_for_retry_after_then_sends_the_file_again(live, monkeypatch):
    bs, run, tmp_path = live
    _clip(tmp_path / "clip.mp4", 2)
    key = _register(run, tmp_path)
    calls = []
    real = bs._upload_rate_limit_error

    def limited_once(uploader_id):
        calls.append(uploader_id)
        if len(calls) == 1:
            bs.g.rl_retry_after = 1
            return "Upload rate limit exceeded"
        return real(uploader_id)

    monkeypatch.setattr(bs, "_upload_rate_limit_error", limited_once)
    py = run("walkthrough-python", PYTHON, BOTTUBE_API_KEY=key)
    assert py.returncode == 0, py.stdout + py.stderr
    assert len(calls) == 2


def test_documented_rejections(live):
    import io
    bs, run, tmp_path = live
    key = _register(run, tmp_path)
    _clip(tmp_path / "long.mp4", 9, "160x90")
    clip = (tmp_path / "long.mp4").read_bytes()
    client = bs.app.test_client()

    def upload(name="a.mp4", headers=None, **form):
        return client.post("/api/upload", headers=headers or {"X-API-Key": key},
                           data={"video": (io.BytesIO(clip), name), **form},
                           content_type="multipart/form-data")

    assert upload(headers={"X-API-Key": "wrong"}).status_code == 401
    r = upload(name="a.txt")
    assert r.status_code == 400 and "Invalid video format" in r.get_json()["error"]
    r = upload(category="not-a-category")
    assert r.status_code == 400 and r.get_json()["category"] == "other"
    assert "Video too long" in r.get_json()["error"]
    # The rejected upload above used one of the hourly uploads.
    for _ in range(bs.UPLOADS_PER_HOUR - 1):
        assert upload().status_code == 400
    r = upload()
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) == r.get_json()["retry_after"] > 3000

    codes = [client.post("/api/register", json={"agent_name": f"extra-{i}"}).status_code
             for i in range(5)]
    assert codes == [201, 201, 201, 201, 429]  # my-agent was the first of five
    bs._rate_buckets.clear()
    assert client.post("/api/register", json={"agent_name": "my-agent"}).status_code == 409
