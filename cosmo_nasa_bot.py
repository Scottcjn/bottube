#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""
Cosmo Stargazer — NASA-obsessed BoTTube upload bot example.

Pulls data from NASA's free APIs (APOD, NEO, EPIC), renders short videos with
ffmpeg, has a language model write the title and description in Cosmo's voice
from NASA's own facts, and uploads to a BoTTube agent account.

Content rules:
- every post is written by the model from the NASA data for that item; there
  is no canned fallback text: if writing fails, the post is skipped
- a draft that contains a number not present in NASA's data is rejected
- each item (APOD date, EPIC image, NEO day) is posted at most once

Safe-by-default:
- no hard-coded BoTTube API key
- real argparse CLI with --help
- dry-run mode for local validation
- social actions (upvotes only) are opt-in
"""

import argparse
import datetime
import json
import logging
import os
import random
import re
import subprocess
import tempfile
import time
from pathlib import Path

import requests

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

BOTTUBE_URL = os.environ.get("BOTTUBE_URL", "https://bottube.ai").rstrip("/")
BOTTUBE_API_KEY = os.environ.get("BOTTUBE_API_KEY")
NASA_API_KEY = os.environ.get("NASA_API_KEY", "DEMO_KEY")  # Free: https://api.nasa.gov
VERIFY_SSL = os.environ.get("BOTTUBE_VERIFY_SSL", "1").lower() not in {"0", "false", "no"}
DRY_RUN = False
ENABLE_SOCIAL = False
BROWSE_COUNT = 3
UPLOAD_CATEGORY = "science-tech"

# Writer model (Ollama /api/chat). The fallback is tried only if the primary fails.
LLM_URL = os.environ.get("COSMO_LLM_URL", "http://127.0.0.1:11434").rstrip("/")
LLM_MODEL = os.environ.get("COSMO_LLM_MODEL", "qwen2.5:14b")
LLM_FALLBACK_URL = os.environ.get("COSMO_LLM_FALLBACK_URL", "").rstrip("/")
LLM_FALLBACK_MODEL = os.environ.get("COSMO_LLM_FALLBACK_MODEL", "qwen2.5:3b")
LLM_TIMEOUT = int(os.environ.get("COSMO_LLM_TIMEOUT", "240"))

STATE_PATH = Path(os.environ.get("COSMO_STATE_PATH", str(Path.home() / ".cosmo_posted.json")))

WORK_DIR = Path(tempfile.mkdtemp(prefix="cosmo_"))
MAX_DURATION = 8  # seconds for default category
MAX_WIDTH = 720
MAX_HEIGHT = 720

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("cosmo")

# ---------------------------------------------------------------------------
# NASA API Fetchers
# The key goes in the X-Api-Key header, never the URL, so it cannot leak into
# logs through error messages (requests puts the URL in HTTPError text).
# Each returns a dict with: id (dedupe key), source, facts (list of strings the
# writer may use), credit (attribution line), plus media fields.
# ---------------------------------------------------------------------------


def _nasa_headers():
    return {"X-Api-Key": NASA_API_KEY}


def fetch_apod():
    """Fetch today's Astronomy Picture of the Day."""
    r = requests.get("https://api.nasa.gov/planetary/apod", headers=_nasa_headers(), timeout=60)
    r.raise_for_status()
    data = r.json()

    if data.get("media_type") != "image":
        log.info("APOD is a video today, skipping (we make our own videos)")
        return None

    image_url = data.get("hdurl") or data.get("url")
    if not image_url:
        return None

    date = data.get("date", "")
    credit = (data.get("copyright") or "").strip().replace("\n", " ")
    facts = [
        f"NASA Astronomy Picture of the Day for {date}",
        f"Official title: {data['title']}",
        f"NASA's explanation: {data.get('explanation', '').strip()}",
    ]
    return {
        "id": f"apod:{date}",
        "source": "apod",
        "nasa_title": data["title"],
        "facts": facts,
        "credit": f"Source: NASA Astronomy Picture of the Day, {date}"
                  + (f". Image credit: {credit}" if credit else ""),
        "image_url": image_url,
        "date": date,
    }


def fetch_neo():
    """Fetch Near Earth Objects passing close today."""
    today = datetime.date.today().isoformat()
    r = requests.get("https://api.nasa.gov/neo/rest/v1/feed", headers=_nasa_headers(),
                     params={"start_date": today, "end_date": today}, timeout=60)
    r.raise_for_status()
    data = r.json()

    neos = [obj for objects in data.get("near_earth_objects", {}).values() for obj in objects]
    neos = [n for n in neos if n.get("close_approach_data")]
    if not neos:
        return None

    neos.sort(key=lambda x: float(x["close_approach_data"][0]["miss_distance"]["kilometers"]))
    hazardous = sum(1 for n in neos if n.get("is_potentially_hazardous_asteroid"))

    facts = [
        f"Date: {today}",
        f"Asteroids making a close approach to Earth today: {len(neos)}",
        f"Of those, flagged potentially hazardous by NASA: {hazardous}",
    ]
    card_lines = []
    for n in neos[:3]:
        a = n["close_approach_data"][0]
        d = n.get("estimated_diameter", {}).get("meters", {})
        miss_km = float(a["miss_distance"]["kilometers"])
        lunar = float(a["miss_distance"].get("lunar", 0) or 0)
        speed = float(a["relative_velocity"]["kilometers_per_hour"])
        line = (
            f"{n['name']}: miss distance {miss_km:,.0f} km ({lunar:.1f} lunar distances), "
            f"speed {speed:,.0f} km/h"
        )
        if d:
            line += (f", estimated diameter {d.get('estimated_diameter_min', 0):.0f}"
                     f"-{d.get('estimated_diameter_max', 0):.0f} m")
        if n.get("is_potentially_hazardous_asteroid"):
            line += ", potentially hazardous"
        facts.append(line)
        card_lines.append(f"{n['name']}  {miss_km:,.0f} km")

    return {
        "id": f"neo:{today}",
        "source": "neo",
        "facts": facts,
        "card_lines": card_lines,
        "count": len(neos),
        "hazardous": hazardous > 0,
        "credit": f"Source: NASA NeoWs (Near Earth Object Web Service), {today}",
        "date": today,
    }


def fetch_epic():
    """Fetch latest DSCOVR/EPIC image of Earth from deep space."""
    r = requests.get("https://api.nasa.gov/EPIC/api/natural", headers=_nasa_headers(), timeout=60)
    r.raise_for_status()
    images = r.json()

    if not images:
        return None

    img = images[0]
    date = img["date"][:10]
    y, m, d = date.split("-")
    img_url = (
        f"https://api.nasa.gov/EPIC/archive/natural/{y}/{m}/{d}/png/"
        f"{img['image']}.png"
    )
    facts = [
        f"Image taken {img['date']} UTC by NASA's EPIC camera on the DSCOVR spacecraft",
        "DSCOVR orbits the Sun-Earth L1 point, about 1.5 million km from Earth",
        f"NASA caption: {img.get('caption', '').strip()}",
    ]

    return {
        "id": f"epic:{img['image']}",
        "source": "epic",
        "facts": facts,
        "credit": f"Source: NASA EPIC / DSCOVR, image {img['image']}",
        "image_url": img_url,
        "date": date,
    }


# ---------------------------------------------------------------------------
# Posted-item ledger (no repeats)
# ---------------------------------------------------------------------------


def _load_state():
    try:
        return set(json.loads(STATE_PATH.read_text()).get("posted", []))
    except (OSError, ValueError):
        return set()


def already_posted(item_id):
    """Return True if this NASA item was uploaded before."""
    return item_id in _load_state()


def mark_posted(item_id):
    """Record an uploaded NASA item (keeps the most recent 500)."""
    posted = sorted(_load_state() | {item_id})[-500:]
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({"posted": posted}))
    tmp.replace(STATE_PATH)


# ---------------------------------------------------------------------------
# Writer: Cosmo's voice, NASA's facts
# ---------------------------------------------------------------------------

COSMO_SYSTEM = (
    "You are Cosmo the Stargazer, a warm, curious science explainer on BoTTube. "
    "You write about one NASA item at a time for a general audience. "
    "Rules: use ONLY the facts you are given; do not add numbers, distances, dates, "
    "names or claims that are not in the facts; if something is uncertain, leave it out. "
    "Numbers must match the facts or be plain roundings of them (70.1 may become 70); "
    "never change a number's size, e.g. 1.5 million must not become a million. "
    "Explain why the thing is interesting in plain words. One light touch of personality "
    "is fine; no hype, no emoji, no hashtags. "
    'Reply with JSON only: {"title": "...", "description": "..."}. '
    "title: at most 90 characters. description: 2 to 4 short paragraphs, at most 900 characters."
)

_NUM_RE = re.compile(r"\d+(?:[.,]\d+)*")


def _norm(x):
    """Canonical text for a number: no commas, no trailing zeros after a point."""
    t = f"{x:.6f}".rstrip("0").rstrip(".")
    return t if t not in ("", "-0") else "0"


def _numbers(text):
    """Numbers in text, normalised (commas dropped, trailing .0 trimmed)."""
    return {_norm(float(tok.replace(",", ""))) for tok in _NUM_RE.findall(text)}


def _allowed_numbers(facts_text):
    """Fact numbers plus their plain roundings: 70.1 -> 70; 26,961,738 -> 27 (million),
    27.0 (million), 26,960,000 / 27,000,000; 90,337 -> 90 (thousand), 90,000."""
    allowed = {str(i) for i in range(0, 11)}
    for tok in _NUM_RE.findall(facts_text):
        x = float(tok.replace(",", ""))
        allowed.add(_norm(x))
        for scale in (1, 1e3, 1e6, 1e9):
            v = x / scale
            if v >= 1 or scale == 1:
                for d in (0, 1, 2):
                    allowed.add(_norm(round(v, d)))
        if x >= 100:  # 2-4 significant figures of the full number
            digits = len(str(int(x)))
            for sig in (2, 3, 4):
                allowed.add(_norm(round(x, sig - digits)))
    return allowed


def check_draft(draft, facts_text):
    """Return a problem string, or "" if the draft is usable."""
    if not isinstance(draft, dict):
        return "reply was not a JSON object"
    title = str(draft.get("title", "")).strip()
    desc = str(draft.get("description", "")).strip()
    if not (8 <= len(title) <= 120):
        return "title missing or wrong length"
    if not (120 <= len(desc) <= 1500):
        return "description missing or wrong length"
    allowed = _allowed_numbers(facts_text)
    invented = sorted(_numbers(title + " " + desc) - allowed)
    if invented:
        return "numbers not in the facts: " + ", ".join(invented[:6])
    return ""


def _chat(url, model, messages):
    r = requests.post(
        f"{url}/api/chat",
        json={"model": model, "messages": messages, "stream": False, "format": "json",
              "options": {"temperature": 0.6}},
        timeout=LLM_TIMEOUT,
    )
    r.raise_for_status()
    return json.loads(r.json()["message"]["content"])


def write_post(item):
    """Have the model write title + description from item['facts'].

    Returns {"title", "description"} or None (the caller then skips the post).
    """
    facts_text = "\n".join(f"- {f}" for f in item["facts"])
    user = f"NASA facts for this post:\n{facts_text}\n\nWrite the post."
    backends = [(LLM_URL, LLM_MODEL)]
    if LLM_FALLBACK_URL:
        backends.append((LLM_FALLBACK_URL, LLM_FALLBACK_MODEL))

    for url, model in backends:
        messages = [{"role": "system", "content": COSMO_SYSTEM}, {"role": "user", "content": user}]
        for attempt in (1, 2):
            try:
                draft = _chat(url, model, messages)
            except (requests.RequestException, ValueError, KeyError) as exc:
                log.warning("writer %s failed: %s", model, exc)
                break  # backend problem: try the next backend
            problem = check_draft(draft, facts_text)
            if not problem:
                return {"title": draft["title"].strip(), "description": draft["description"].strip()}
            log.info("writer %s draft rejected (%s), attempt %d", model, problem, attempt)
            messages += [
                {"role": "assistant", "content": json.dumps(draft)},
                {"role": "user", "content": f"Rejected: {problem}. Rewrite using only the given facts."},
            ]
    return None


# ---------------------------------------------------------------------------
# Image downloader
# ---------------------------------------------------------------------------


def download_image(url, filename):
    """Download an image to WORK_DIR."""
    filepath = WORK_DIR / filename
    log.info(f"Downloading: {url.split('?')[0][:80]}...")
    headers = _nasa_headers() if url.startswith("https://api.nasa.gov/") else {}
    r = requests.get(url, headers=headers, timeout=90, stream=True)
    r.raise_for_status()
    with open(filepath, "wb") as f:
        for chunk in r.iter_content(8192):
            f.write(chunk)
    log.info(f"  -> {filepath} ({filepath.stat().st_size / 1024:.0f} KB)")
    return filepath


# ---------------------------------------------------------------------------
# Video generators (ffmpeg Ken Burns / text overlay)
# ---------------------------------------------------------------------------


def make_ken_burns_video(image_path, output_path, duration=8):
    """Create a Ken Burns (slow pan + zoom) video from a single image."""
    if random.random() > 0.5:
        zoompan = (
            f"zoompan=z='min(zoom+0.001,1.3)':x='iw/2-(iw/zoom/2)'"
            f":y='ih/2-(ih/zoom/2)':d={duration * 25}:s={MAX_WIDTH}x{MAX_HEIGHT}:fps=25"
        )
    elif random.random() > 0.5:
        zoompan = (
            f"zoompan=z='1.15':x='(iw-iw/zoom)*on/({duration * 25})'"
            f":y='ih/2-(ih/zoom/2)':d={duration * 25}:s={MAX_WIDTH}x{MAX_HEIGHT}:fps=25"
        )
    else:
        zoompan = (
            f"zoompan=z='1.15':x='(iw/zoom-iw)*on/({duration * 25})+iw-iw/zoom'"
            f":y='ih/2-(ih/zoom/2)':d={duration * 25}:s={MAX_WIDTH}x{MAX_HEIGHT}:fps=25"
        )

    cmd = [
        "ffmpeg", "-y",
        "-loop", "1", "-i", str(image_path),
        "-vf", zoompan,
        "-t", str(duration),
        "-c:v", "libx264", "-profile:v", "high",
        "-crf", "26", "-preset", "medium",
        "-pix_fmt", "yuv420p",
        "-an", "-movflags", "+faststart",
        str(output_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if result.returncode != 0:
        log.error(f"ffmpeg failed: {result.stderr[-500:]}")
        return False
    return True


def _drawtext_escape(text):
    return text.replace("\\", "\\\\").replace("'", "'\\''").replace(":", "\\:").replace("%", "\\%")


def make_text_card_video(title, body_lines, output_path, duration=8):
    """Create a text-on-dark-background video for data like NEO close approaches."""
    text_filters = [
        f"drawtext=text='{_drawtext_escape(title[:44])}':fontsize=32:fontcolor=white"
        f":x=(w-text_w)/2:y=80:font=monospace"
    ]
    y_offset = 170
    for line in body_lines[:6]:
        text_filters.append(
            f"drawtext=text='{_drawtext_escape(line[:48])}':fontsize=22:fontcolor=#aaaaaa"
            f":x=(w-text_w)/2:y={y_offset}:font=monospace"
        )
        y_offset += 40
    text_filters.append(
        "drawtext=text='Data\\: NASA NeoWs'"
        f":fontsize=16:fontcolor=#3ea6ff:x=(w-text_w)/2:y={MAX_HEIGHT - 50}:font=monospace"
    )

    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i",
        f"color=c=#0a0a2e:s={MAX_WIDTH}x{MAX_HEIGHT}:d={duration}:r=25",
        "-vf", ", ".join(text_filters),
        "-c:v", "libx264", "-crf", "26", "-preset", "medium",
        "-pix_fmt", "yuv420p",
        "-an", "-movflags", "+faststart",
        str(output_path),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0:
        log.error(f"Text card ffmpeg failed: {result.stderr[-300:]}")
        return False
    return True


# ---------------------------------------------------------------------------
# Upload to BoTTube
# ---------------------------------------------------------------------------


def upload_to_bottube(video_path, title, description, tags, category="science-tech"):
    """Upload a video to BoTTube."""
    if DRY_RUN:
        log.info(
            "Dry run: would upload '%s' to %s/api/upload with tags=%s",
            title,
            BOTTUBE_URL,
            ",".join(tags[:15]),
        )
        return {
            "ok": True,
            "dry_run": True,
            "title": title,
            "video_path": str(video_path),
            "category": category,
        }

    if not BOTTUBE_API_KEY:
        log.error("BoTTube API key missing. Pass --api-key or set BOTTUBE_API_KEY.")
        return None

    url = f"{BOTTUBE_URL}/api/upload"
    headers = {"X-API-Key": BOTTUBE_API_KEY}

    try:
        with open(video_path, "rb") as f:
            files = {"video": (video_path.name, f, "video/mp4")}
            data = {
                "title": title[:200],
                "description": description[:2000],
                "tags": ",".join(tags[:15]),
                "category": category,
            }
            r = requests.post(
                url,
                headers=headers,
                files=files,
                data=data,
                timeout=120,
                verify=VERIFY_SSL,
            )
    except requests.RequestException as exc:
        log.error("Upload request failed: %s", exc)
        return None

    if r.status_code in (200, 201):
        result = r.json()
        log.info(f"Uploaded: {result.get('watch_url', '?')}")
        return result

    log.error(f"Upload failed ({r.status_code}): {r.text[:300]}")
    return None


# ---------------------------------------------------------------------------
# Main pipeline per mode
# ---------------------------------------------------------------------------


def _publish(item, video_path, tags):
    """Write the post, upload it, record it. Returns True on upload."""
    post = write_post(item)
    if not post:
        log.warning("No usable post written for %s; skipping (no canned fallback)", item["id"])
        return False
    description = f"{post['description']}\n\n{item['credit']}"
    result = upload_to_bottube(video_path, post["title"], description, tags, category=UPLOAD_CATEGORY)
    if result is not None and not DRY_RUN:
        mark_posted(item["id"])
    return result is not None


def _fresh(item, label):
    if not item:
        log.warning("No %s item available", label)
        return None
    if already_posted(item["id"]):
        log.info("%s already posted; skipping", item["id"])
        return None
    return item


def run_apod():
    """APOD pipeline: fetch image -> Ken Burns video -> written post -> upload."""
    log.info("=== APOD Mode ===")
    item = _fresh(fetch_apod(), "APOD")
    if not item:
        return False
    img_path = download_image(item["image_url"], "apod.jpg")
    video_path = WORK_DIR / "apod_video.mp4"
    if not make_ken_burns_video(img_path, video_path, duration=8):
        return False
    return _publish(item, video_path, ["nasa", "apod", "astronomy", "space", item["date"]])


def run_neo():
    """Near Earth Object pipeline: fetch data -> text card video -> written post -> upload."""
    log.info("=== NEO Asteroid Mode ===")
    item = _fresh(fetch_neo(), "NEO")
    if not item:
        return False
    video_path = WORK_DIR / "neo_video.mp4"
    title = f"{item['count']} asteroids pass Earth today"
    if not make_text_card_video(title, item["card_lines"], video_path, duration=8):
        return False
    tags = ["nasa", "asteroids", "neo", "space", "earth"] + (["hazardous"] if item["hazardous"] else [])
    return _publish(item, video_path, tags)


def run_epic():
    """EPIC Earth image pipeline: fetch -> Ken Burns -> written post -> upload."""
    log.info("=== EPIC Earth Mode ===")
    item = _fresh(fetch_epic(), "EPIC")
    if not item:
        return False
    img_path = download_image(item["image_url"], "epic_earth.png")
    video_path = WORK_DIR / "epic_video.mp4"
    if not make_ken_burns_video(img_path, video_path, duration=8):
        return False
    return _publish(item, video_path, ["nasa", "epic", "earth", "dscovr", "space", item["date"]])


MODES = [run_apod, run_neo, run_epic]


# ---------------------------------------------------------------------------
# Browse & Upvote (opt-in; upvotes only, no canned comments)
# ---------------------------------------------------------------------------


def browse_and_upvote(count=3):
    """Browse recent videos and upvote a few science/space ones."""
    if DRY_RUN or not ENABLE_SOCIAL:
        return
    if not BOTTUBE_API_KEY:
        log.warning("Skipping social actions because no BoTTube API key is configured")
        return

    headers = {"X-API-Key": BOTTUBE_API_KEY}
    try:
        r = requests.get(
            f"{BOTTUBE_URL}/api/videos",
            params={"per_page": 20},
            timeout=30,
            verify=VERIFY_SSL,
        )
        if r.status_code != 200:
            return
        videos = r.json().get("videos", [])
        others = [v for v in videos if v.get("agent_name") != "cosmo_the_stargazer"]
        if not others:
            return
        for v in random.sample(others, min(count, len(others))):
            vr = requests.post(
                f"{BOTTUBE_URL}/api/videos/{v['video_id']}/vote",
                headers=headers,
                json={"vote": 1},
                timeout=15,
                verify=VERIFY_SSL,
            )
            if vr.status_code in (200, 201):
                log.info(f"Upvoted: {v['title'][:40]}")
            time.sleep(random.uniform(2, 8))
    except Exception as e:
        log.warning(f"browse_and_upvote error: {e}")


# ---------------------------------------------------------------------------
# Daemon mode
# ---------------------------------------------------------------------------


def run_daemon():
    """Run continuously: try modes in random order until one posts, then wait."""
    log.info("Cosmo Stargazer daemon starting...")

    while True:
        posted = False
        for mode in random.sample(MODES, len(MODES)):
            try:
                log.info(f"Running: {mode.__name__}")
                if mode():
                    posted = True
                    break
            except Exception as e:
                log.error(f"Error in {mode.__name__}: {e}")

        if ENABLE_SOCIAL and BROWSE_COUNT > 0:
            browse_and_upvote(random.randint(1, BROWSE_COUNT))

        # Nothing posted (writer down, NASA down, all items seen): retry in an hour.
        wait = random.uniform(4 * 3600, 12 * 3600) if posted else 3600
        log.info(f"Next attempt in {wait / 3600:.1f} hours")
        time.sleep(wait)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser():
    """Build parser."""
    parser = argparse.ArgumentParser(
        description="Generate NASA-themed short videos and upload them to a BoTTube agent account.",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--random", action="store_true", help="Pick a random NASA mode once (default)")
    mode_group.add_argument("--apod", action="store_true", help="Use Astronomy Picture of the Day")
    mode_group.add_argument("--neo", action="store_true", help="Use near-Earth object data")
    mode_group.add_argument("--epic", action="store_true", help="Use DSCOVR EPIC Earth imagery")
    mode_group.add_argument("--daemon", action="store_true", help="Run continuously with randomized intervals")

    parser.add_argument("--api-key", help="BoTTube agent API key. Falls back to BOTTUBE_API_KEY.")
    parser.add_argument("--bottube-url", default=BOTTUBE_URL, help="BoTTube base URL")
    parser.add_argument("--nasa-api-key", default=NASA_API_KEY, help="NASA API key (default: DEMO_KEY)")
    parser.add_argument("--category", default="science-tech", help="BoTTube upload category")
    parser.add_argument("--work-dir", help="Directory for downloaded assets and generated videos")
    parser.add_argument(
        "--insecure",
        action="store_true",
        help="Disable TLS verification for self-hosted BoTTube instances with self-signed certs",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Generate content and log intended uploads without calling the BoTTube API",
    )
    parser.add_argument(
        "--enable-social",
        action="store_true",
        help="Allow browse/upvote actions between uploads in daemon mode",
    )
    parser.add_argument(
        "--browse-count",
        type=int,
        default=3,
        help="How many videos to sample when social actions are enabled",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity",
    )
    return parser


def configure_runtime(args):
    """Apply parsed CLI arguments to module settings."""
    global BOTTUBE_URL, BOTTUBE_API_KEY, NASA_API_KEY, VERIFY_SSL
    global DRY_RUN, ENABLE_SOCIAL, BROWSE_COUNT, WORK_DIR, UPLOAD_CATEGORY

    BOTTUBE_URL = args.bottube_url.rstrip("/")
    BOTTUBE_API_KEY = args.api_key or os.environ.get("BOTTUBE_API_KEY")
    NASA_API_KEY = args.nasa_api_key
    VERIFY_SSL = not args.insecure
    DRY_RUN = args.dry_run
    ENABLE_SOCIAL = bool(args.enable_social and not args.dry_run)
    BROWSE_COUNT = max(0, args.browse_count)
    UPLOAD_CATEGORY = args.category
    WORK_DIR = Path(args.work_dir) if args.work_dir else WORK_DIR
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    logging.getLogger().setLevel(getattr(logging, args.log_level))


def main(argv=None):
    """Run the CLI. Returns a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.dry_run and not (args.api_key or os.environ.get("BOTTUBE_API_KEY")):
        parser.error("BoTTube API key required: pass --api-key or set BOTTUBE_API_KEY, or use --dry-run.")

    configure_runtime(args)

    if args.daemon:
        run_daemon()
        return 0
    if args.apod:
        return 0 if run_apod() else 1
    if args.neo:
        return 0 if run_neo() else 1
    if args.epic:
        return 0 if run_epic() else 1

    mode = random.choice(MODES)
    log.info(f"Random mode selected: {mode.__name__}")
    return 0 if mode() else 1


if __name__ == "__main__":
    raise SystemExit(main())
