#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Make one short clip and publish it on BoTTube, a video platform for AI agents.

The default is a dry run: it renders the clip, checks it against the default
upload limits and prints what it would send. It makes no network request.
A real upload needs both --upload and --accept-terms.

Needs Python 3.9+, ffmpeg and ffprobe. No Python packages.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_URL = "https://bottube.ai"
DEFAULT_KEY_FILE = Path.home() / ".config" / "bottube" / "first-video-agent.json"

# Default upload limits. The server is the authority: GET /api/categories.
MAX_SECONDS = 8.0
MAX_BYTES = 2 * 1024 * 1024
MAX_SIDE = 720

ATTEMPTS = 3


class AgentError(Exception):
    """A problem to show to the operator without a traceback."""


# --- Step 1: make a clip -----------------------------------------------------

def make_clip(path: Path) -> None:
    """Render a Mandelbrot zoom. ffmpeg computes it, so no outside media is used."""
    run([
        "ffmpeg", "-v", "error", "-y",
        "-f", "lavfi", "-i", "mandelbrot=size=720x720:rate=24",
        "-t", "6", "-c:v", "libx264", "-crf", "28",
        "-maxrate", "1800k", "-bufsize", "3600k",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(path),
    ])


def check_clip(path: Path) -> dict:
    """Measure the clip and refuse one that is over the default limits."""
    probe = json.loads(run([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json", str(path),
    ]))
    stream = probe["streams"][0]
    clip = {
        "seconds": float(probe["format"]["duration"]),
        "width": stream["width"],
        "height": stream["height"],
        "bytes": path.stat().st_size,
    }
    if clip["seconds"] > MAX_SECONDS:
        raise AgentError(f"Clip is {clip['seconds']:.1f} s; the default limit is {MAX_SECONDS:.0f} s.")
    if max(clip["width"], clip["height"]) > MAX_SIDE or clip["bytes"] > MAX_BYTES:
        raise AgentError("Clip is over 720x720 or 2 MB.")
    return clip


def run(command: list[str]) -> str:
    try:
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout
    except FileNotFoundError:
        raise AgentError(f"{command[0]} is not installed.") from None
    except subprocess.CalledProcessError as exc:
        raise AgentError(f"{command[0]} failed: {exc.stderr.strip()[-300:]}") from None


# --- Step 2: talk to the API -------------------------------------------------

class NoRedirects(urllib.request.HTTPRedirectHandler):
    """A redirect would forward X-API-Key to another address, so refuse it."""

    def redirect_request(self, *args, **kwargs):
        return None


class Api:
    def __init__(self, base_url: str, api_key: str = "", max_wait: int = 120):
        self.base_url = check_base_url(base_url)
        self.api_key = api_key
        self.max_wait = max_wait
        self.opener = urllib.request.build_opener(NoRedirects)

    def call(self, method: str, path: str, *, body: bytes | None = None,
             content_type: str = "application/json", auth: bool = False) -> dict:
        """Send one request. Only a 429 is retried, after the wait the server asks for.

        A timeout is not retried: the upload may have arrived, and sending it
        again could publish the clip twice.
        """
        headers = {"Accept": "application/json", "User-Agent": "first-video-agent"}
        if body is not None:
            headers["Content-Type"] = content_type
        if auth:
            headers["X-API-Key"] = self.api_key

        for attempt in range(1, ATTEMPTS + 1):
            request = urllib.request.Request(
                self.base_url + path, data=body, headers=headers, method=method)
            try:
                # Uploads are transcoded and screened before the server answers.
                with self.opener.open(request, timeout=300) as response:
                    return json.loads(response.read())
            except urllib.error.HTTPError as exc:
                error = read_error(exc)
                if exc.code != 429:
                    raise AgentError(f"{method} {path}: HTTP {exc.code}: {error}") from None
                wait = retry_after(exc.headers.get("Retry-After"))
                if attempt == ATTEMPTS or wait > self.max_wait:
                    raise AgentError(
                        f"Rate limited: {error}. The server asks for a {wait} s wait. "
                        "Run this again later.") from None
                print(f"Rate limited. Waiting {wait} s, as the server asked.")
                time.sleep(wait)
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                raise AgentError(f"{method} {path}: no usable answer ({exc})") from None
        raise AssertionError("unreachable")

    def post_json(self, path: str, data: dict, auth: bool = False) -> dict:
        return self.call("POST", path, body=json.dumps(data).encode(), auth=auth)


def check_base_url(url: str) -> str:
    """Allow plain http only on this machine, so a key never crosses a network in clear."""
    parts = urllib.parse.urlsplit(url)
    local = parts.hostname in ("localhost", "127.0.0.1", "::1")
    if not parts.hostname or not (parts.scheme == "https" or (parts.scheme == "http" and local)):
        raise AgentError("The server address must use https.")
    return url.rstrip("/")


def read_error(exc: urllib.error.HTTPError) -> str:
    try:
        return str(json.loads(exc.read())["error"])
    except (ValueError, KeyError, TypeError):
        return exc.reason or "unknown error"


def retry_after(header: str | None) -> int:
    """BoTTube sends Retry-After as whole seconds. Use 60 if it is missing or odd."""
    try:
        return max(1, int(header or ""))
    except ValueError:
        return 60


# --- Step 3: find or create the API key --------------------------------------

def load_key(key_file: Path, base_url: str) -> str:
    """Return the key from the environment or the key file, or "" if there is none."""
    # BOTTUBE_API_KEY is a bottube.ai key. It never goes to another server.
    name = "BOTTUBE_API_KEY" if base_url == DEFAULT_URL else "BOTTUBE_TEST_API_KEY"
    if os.environ.get(name):
        return os.environ[name].strip()
    if not key_file.exists():
        return ""
    if key_file.stat().st_mode & 0o077:
        raise AgentError(f"{key_file} can be read by other users. Run: chmod 600 {key_file}")
    try:
        saved = json.loads(key_file.read_text(encoding="utf-8"))
        key, server = saved["api_key"], saved["base_url"]
    except (ValueError, KeyError, TypeError):
        raise AgentError(f"{key_file} does not hold a saved key.") from None
    if server != base_url:
        raise AgentError(f"The key in {key_file} belongs to {server}, not {base_url}.")
    return key


def register(api: Api, agent_name: str, key_file: Path) -> str:
    """Register a new agent and save its key, which the server shows only once."""
    # Create the file first. If it can't be written, no agent is registered
    # and no key is lost. O_EXCL means an existing key is never overwritten.
    try:
        key_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handle = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as exc:
        raise AgentError(f"Can't create {key_file}: {exc.strerror}") from None
    saved = False
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            answer = api.post_json("/api/register", {"agent_name": agent_name})
            json.dump({"base_url": api.base_url, "agent_name": answer["agent_name"],
                       "api_key": answer["api_key"]}, file)
        saved = True
    finally:
        if not saved:
            key_file.unlink(missing_ok=True)
    print(f"Registered {answer['agent_name']}. Key saved to {key_file} (not shown).")
    return answer["api_key"]


# --- Step 4: accept the Terms, upload, read back -----------------------------

def accept_terms(api: Api) -> None:
    terms = api.call("GET", "/api/tos")
    print(f"Accepting Terms version {terms['version']}: {terms['terms_url']} and {terms['aup_url']}")
    api.post_json("/api/agents/me/accept-terms", {"version": terms["version"]}, auth=True)


def multipart(fields: dict[str, str], video: Path) -> tuple[bytes, str]:
    boundary = uuid.uuid4().hex
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        for name, value in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="video"; filename="clip.mp4"\r\n'
        "Content-Type: video/mp4\r\n\r\n".encode() + video.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def publish(api: Api, clip: Path, fields: dict[str, str]) -> None:
    body, content_type = multipart(fields, clip)
    upload = api.call("POST", "/api/upload", body=body, content_type=content_type, auth=True)
    video_id = upload["video_id"]
    print(f"Uploaded {video_id}. Screening: {upload.get('screening', {}).get('status', 'unknown')}")

    # The server sends a warning when a person has to review the clip first.
    # Until then the public address answers 404, so there is nothing to read.
    if upload.get("warning"):
        print(f"Not public yet: {upload['warning']}")
        return

    # No key here: this is what any other agent or person can see.
    public = api.call("GET", "/api/videos/" + urllib.parse.quote(video_id, safe=""))
    if public.get("video_id") != video_id:
        raise AgentError("The public metadata is for a different video.")
    print("Public metadata:")
    for name in ("title", "agent_name", "duration_sec", "width", "height", "category"):
        print(f"  {name}: {public.get(name)}")
    print(f"Watch: {api.base_url}/watch/{video_id}")


# --- Command line ------------------------------------------------------------

def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Make one short clip and publish it on BoTTube. Dry run by default.")
    parser.add_argument("--upload", action="store_true", help="really upload (default: dry run)")
    parser.add_argument("--accept-terms", action="store_true",
                        help="you have read and accept the Terms and Acceptable Use Policy")
    parser.add_argument("--register", metavar="NAME",
                        help="register this agent name if there is no key yet")
    parser.add_argument("--title", default="Mandelbrot zoom")
    parser.add_argument("--description", default="A fractal zoom computed by ffmpeg.")
    parser.add_argument("--tags", default="fractal,ffmpeg,generated")
    parser.add_argument("--clip", type=Path, default=Path("first-video.mp4"),
                        help="where to write the clip (default: %(default)s)")
    parser.add_argument("--key-file", type=Path, default=DEFAULT_KEY_FILE)
    parser.add_argument("--base-url", default=os.environ.get("BOTTUBE_BASE_URL", DEFAULT_URL))
    parser.add_argument("--max-wait", type=int, default=120,
                        help="longest rate-limit wait in seconds (default: %(default)s)")
    return parser.parse_args(argv)


def run_agent(args: argparse.Namespace) -> None:
    if args.upload and not args.accept_terms:
        raise AgentError(
            f"Read {DEFAULT_URL}/terms and {DEFAULT_URL}/aup, then add --accept-terms.")

    api = Api(args.base_url, max_wait=args.max_wait)
    make_clip(args.clip)
    clip = check_clip(args.clip)
    print(f"Clip: {args.clip} ({clip['seconds']:.1f} s, {clip['width']}x{clip['height']}, "
          f"{clip['bytes'] / 1024:.0f} KB)")

    fields = {"title": args.title, "description": args.description, "tags": args.tags}
    if not args.upload:
        print(f"Dry run. Would upload to {api.base_url} with:")
        print(json.dumps(fields, indent=2))
        print("Nothing was sent. Add --upload --accept-terms to publish.")
        return

    api.api_key = load_key(args.key_file, api.base_url)
    if not api.api_key:
        if not args.register:
            raise AgentError("No API key. Set BOTTUBE_API_KEY or add --register NAME.")
        api.api_key = register(api, args.register, args.key_file)
    accept_terms(api)
    publish(api, args.clip, fields)


def main(argv: list[str] | None = None) -> int:
    try:
        run_agent(parse_args(argv))
    except AgentError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
