# SPDX-License-Identifier: MIT
"""
fal.ai multi-model video providers for BoTTube
==============================================
fal.ai is a pay-per-use marketplace: one API key, many video models (Wan,
HappyHorse, Seedance, Kling, Hailuo). Roughly half the cost of Alibaba-direct
for Wan, and it lets users PICK a model (Scott's "allow choices of models").

fal queue API (async):
    1. POST https://queue.fal.run/{model}  {prompt, ...}  -> {request_id, ...}
    2. GET  .../requests/{id}/status   until status == COMPLETED
    3. GET  .../requests/{id}          -> {video: {url}}  -> download + re-encode

Auth: header "Authorization: Key {FAL_KEY}".  Env: FAL_KEY (see ~/.bottube_alibaba.env).
A real model with an unfunded account returns HTTP 403 — add credits at
fal.ai/dashboard/usage-billing before calls will run.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
import urllib.request
import urllib.error
from pathlib import Path
from typing import Callable, Optional

try:
    # Shared helper: turns a {title, description, comment} dict into ffmpeg
    # -metadata argv tokens (list form -> injection-safe). Optional so this
    # module still imports if video_metadata.py is absent (returns no metadata).
    from video_metadata import ffmpeg_metadata_args
except Exception:  # pragma: no cover - defensive fallback
    def ffmpeg_metadata_args(metadata=None):
        return []

FAL_KEY = os.environ.get("FAL_KEY", "")
FAL_QUEUE = "https://queue.fal.run"

# fal t2v models (Wan etc.) emit silent 16:9 clips; BoTTube serves 720x720 with an
# audio track. The blueprint's shared _reencode_to_square places -vf/-t BEFORE the
# second (anullsrc) input, which ffmpeg 4.4+ rejects ("Option vf cannot be applied
# to input url anullsrc ... Error opening input files: Invalid argument"). fal owns
# its reencode here with the anullsrc input ordered before the video/output options.
FAL_SQUARE = int(os.environ.get("FAL_SQUARE_SIZE", "720"))


def _reencode_square(input_path: Path, output_path: Path, duration: int,
                     metadata: Optional[dict] = None) -> bool:
    """Re-encode a fal clip to FAL_SQUARE x FAL_SQUARE with a silent audio track.

    metadata (optional) -> {title, description, comment}; when supplied it is
    embedded as MP4 container tags so LLMs/crawlers reading the FILE understand
    the clip. None -> unchanged behavior (no metadata written).
    """
    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-vf", (f"scale={FAL_SQUARE}:{FAL_SQUARE}:force_original_aspect_ratio=decrease,"
                f"pad={FAL_SQUARE}:{FAL_SQUARE}:(ow-iw)/2:(oh-ih)/2:color=0x1a1a2e"),
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest",
        *ffmpeg_metadata_args(metadata),
        str(output_path),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=120)
    except (subprocess.SubprocessError, OSError):
        input_path.unlink(missing_ok=True)
        return False
    input_path.unlink(missing_ok=True)
    return output_path.exists()


POLL_INTERVAL = 5
POLL_MAX_SECS = int(os.environ.get("FAL_VIDEO_POLL_MAX", "300"))  # 5 min

# ---------------------------------------------------------------------------
# Model catalog — the "choices of models" surface. Every slug below was verified
# LIVE against the fal queue/registry API on 2026-07-21: a real slug submits
# (HTTP 200 IN_QUEUE) AND returns a real {video:{url}} at its response_url; a
# bogus slug 404s at the result path (the trap the last agent hit). Grok Imagine
# (xAI) t2v was rendered end-to-end (720p, 6s, video.url returned) to confirm.
# `kind`: t2v = text->video, i2v = needs a source image.
# ---------------------------------------------------------------------------
# Pricing fields (1 RTC = $0.10 reference):
#   per_sec         = OUR fal cost per second of output, USD (720p tier).
#   price_rtc_per_sec = USER-FACING RTC charged per second (set ~2x our cost, a
#                     healthy margin, still below branded-site retail). This is
#                     the number the duration picker multiplies by seconds.
#   cap_sec         = longest CLIP a single render of this model yields (~5-8s).
#                     Durations beyond cap are produced by STITCHING N segments
#                     (see video_gen_blueprint._run_stitched); t2v models stitch.
#   price_rtc       = legacy 5s sticker (kept for any old caller); = 5*price_rtc_per_sec.
FAL_MODELS = {
    "wan_25":       {"slug": "fal-ai/wan/v2.2-a14b/text-to-video",              "kind": "t2v", "per_sec": 0.04,  "price_rtc_per_sec": 0.8, "cap_sec": 5, "price_rtc": 4.0,  "label": "Wan 2.2 (fast, cheapest)"},
    "wan_22":       {"slug": "fal-ai/wan/v2.2-a14b/text-to-video",              "kind": "t2v", "per_sec": 0.04,  "price_rtc_per_sec": 0.8, "cap_sec": 5, "price_rtc": 4.0,  "label": "Wan 2.2"},
    "hailuo_std":   {"slug": "fal-ai/minimax/hailuo-02/standard/text-to-video", "kind": "t2v", "per_sec": 0.045, "price_rtc_per_sec": 0.9, "cap_sec": 6, "price_rtc": 4.5,  "label": "MiniMax Hailuo 02"},
    "hailuo_pro":   {"slug": "fal-ai/minimax/hailuo-02/pro/text-to-video",      "kind": "t2v", "per_sec": 0.08,  "price_rtc_per_sec": 1.5, "cap_sec": 6, "price_rtc": 7.5,  "label": "MiniMax Hailuo 02 Pro"},
    "kling_master": {"slug": "fal-ai/kling-video/v2.5-turbo/pro/text-to-video", "kind": "t2v", "per_sec": 0.07,  "price_rtc_per_sec": 1.4, "cap_sec": 5, "price_rtc": 7.0,  "label": "Kling 2.5 Turbo (cinematic)"},
    "grok_t2v":     {"slug": "xai/grok-imagine-video/text-to-video",            "kind": "t2v", "per_sec": 0.07,  "price_rtc_per_sec": 1.4, "cap_sec": 6, "price_rtc": 7.0,  "label": "Grok Imagine (xAI)"},
    "pixverse_v5":  {"slug": "fal-ai/pixverse/v5/text-to-video",                "kind": "t2v", "per_sec": 0.04,  "price_rtc_per_sec": 0.9, "cap_sec": 5, "price_rtc": 4.5,  "label": "PixVerse v5"},
    "seedance_pro": {"slug": "fal-ai/bytedance/seedance/v1/pro/text-to-video",  "kind": "t2v", "per_sec": 0.15,  "price_rtc_per_sec": 2.5, "cap_sec": 5, "price_rtc": 12.5, "label": "ByteDance Seedance Pro (premium)"},
    "happyhorse_i2v": {"slug": "fal-ai/wan/v2.2-a14b/image-to-video",           "kind": "i2v", "per_sec": 0.04,  "price_rtc_per_sec": 0.8, "cap_sec": 5, "price_rtc": 4.0,  "label": "Wan 2.2 image-to-video"},
    "grok_i2v":     {"slug": "xai/grok-imagine-video/image-to-video",           "kind": "i2v", "per_sec": 0.07,  "price_rtc_per_sec": 1.4, "cap_sec": 6, "price_rtc": 7.0,  "label": "Grok Imagine image-to-video (xAI)"},
}
DEFAULT_MODEL = os.environ.get("FAL_DEFAULT_MODEL", "wan_25")

# RTC reference: 1 RTC = $0.10. USER_PRICE_MARGIN documents the intended markup
# over `per_sec` (fal cost). price_rtc_per_sec is authoritative; this is just a note.
RTC_USD = 0.10


def price_rtc_for(model_key: str, seconds: int) -> float:
    """USER-FACING RTC price for `seconds` of this model = per-second RTC x seconds.
    Falls back to a sane default for an unknown key. Rounded to 2 dp."""
    m = FAL_MODELS.get(model_key) or {}
    per = float(m.get("price_rtc_per_sec", 1.0))
    try:
        s = max(1, int(round(float(seconds))))
    except (TypeError, ValueError):
        s = 5
    return round(per * s, 2)


def cap_sec_for(model_key: str) -> int:
    """Longest single-render clip length (seconds) for a model. Default 5."""
    return int((FAL_MODELS.get(model_key) or {}).get("cap_sec", 5))


def _headers() -> dict:
    return {"Authorization": f"Key {FAL_KEY}", "Content-Type": "application/json"}


# Durations the picker offers (seconds). Beyond a model's cap_sec these are
# produced by stitching N segments. MAX is a cost guard (also enforced worker-side).
PICKER_DURATIONS = [5, 10, 15, 20, 30]


def list_models() -> list:
    """Duration-aware priced catalog for the BoTTube model picker.

    Each entry carries per-second RTC pricing + a cap so the frontend can render a
    duration dropdown and show a LIVE RTC price = per_sec_rtc x seconds. `needs_image`
    lets the UI reveal an upload control for i2v models."""
    out = []
    for k, m in FAL_MODELS.items():
        per_sec_rtc = float(m.get("price_rtc_per_sec", 1.0))
        out.append({
            "key": k,
            "label": m["label"],
            "kind": m["kind"],
            "needs_image": m["kind"] == "i2v",
            "per_sec_rtc": per_sec_rtc,
            "cap_sec": int(m.get("cap_sec", 5)),
            # i2v is one shot (the image defines the scene) -> no stitching -> single length.
            "durations": PICKER_DURATIONS if m["kind"] == "t2v" else [5],
            "prices_rtc": ({str(s): round(per_sec_rtc * s, 2) for s in PICKER_DURATIONS}
                           if m["kind"] == "t2v" else {"5": round(per_sec_rtc * 5, 2)}),
            "per_sec_usd": m["per_sec"],
        })
    return out


def submit(slug: str, prompt: str, image_url: Optional[str] = None,
           num_frames: Optional[int] = None,
           aspect_ratio: Optional[str] = None,
           seed: Optional[int] = None,
           negative_prompt: Optional[str] = None) -> Optional[dict]:
    """Submit a fal queue job. Returns {request_id, status_url, response_url} or None.

    aspect_ratio: REQUIRED-in-practice for the Wan i2v endpoint. With the default
    ('auto') fal resolves the source image's native size and the distributed GPU
    endpoint rejects the result with HTTP 422 ("resolved output size ... not
    supported ... Use aspect_ratio='16:9', '9:16', or '1:1'"). Pass one of those
    for i2v; t2v ignores it.

    seed / negative_prompt: the CHARACTER-CONSISTENCY channel for Wan. Wan i2v/t2v
    accept both. `seed` PINS the render so re-generating (or a durable recovery
    re-poll) reproduces the SAME output; pinning one seed per locked hero frame is
    how a multi-shot character stays visually stable. `negative_prompt` suppresses
    the observed drift artifacts (face morph, phantom earrings, identity shift).
    Both are omitted from the payload when unset so t2v/free-path callers are
    byte-for-byte unchanged."""
    if not FAL_KEY:
        return None
    payload: dict = {"prompt": prompt}
    if image_url:
        payload["image_url"] = image_url
    if num_frames:
        payload["num_frames"] = num_frames
    if aspect_ratio:
        payload["aspect_ratio"] = aspect_ratio
    if seed is not None:
        try:
            payload["seed"] = int(seed)
        except (TypeError, ValueError):
            pass
    if negative_prompt:
        payload["negative_prompt"] = str(negative_prompt)
    req = urllib.request.Request(
        f"{FAL_QUEUE}/{slug}",
        data=json.dumps(payload).encode(),
        headers=_headers(),
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        rid = data.get("request_id")
        if not rid:
            return None
        # fal returns absolute status/response URLs; fall back to conventional paths.
        return {
            "request_id": rid,
            "status_url": data.get("status_url") or f"{FAL_QUEUE}/{slug}/requests/{rid}/status",
            "response_url": data.get("response_url") or f"{FAL_QUEUE}/{slug}/requests/{rid}",
        }
    except (urllib.error.URLError, json.JSONDecodeError, OSError):
        return None


def poll(status_url: str, response_url: str) -> Optional[str]:
    """Poll until COMPLETED, then return the video URL. None on failure/timeout."""
    deadline = time.time() + POLL_MAX_SECS
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        try:
            req = urllib.request.Request(status_url, headers=_headers())
            with urllib.request.urlopen(req, timeout=20) as resp:
                status = json.loads(resp.read()).get("status")
        except (urllib.error.URLError, json.JSONDecodeError, OSError):
            continue
        if status == "COMPLETED":
            break
        if status in ("FAILED", "ERROR", "CANCELLED"):
            return None
    else:
        return None  # timed out
    try:
        req = urllib.request.Request(response_url, headers=_headers())
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        # A COMPLETED job whose RESULT is 4xx means fal REJECTED the request params
        # (e.g. i2v 422 unsupported aspect_ratio). Surface the validation body.
        try:
            body = e.read().decode()[:400]
        except Exception:
            body = ""
        print(f"[fal] result fetch HTTP {e.code}: {body}", flush=True)
        return None
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        print(f"[fal] result fetch failed: {type(e).__name__} {e}", flush=True)
        return None
    video = result.get("video")
    if isinstance(video, dict):
        return video.get("url")
    # some models return a list of videos or a bare url
    if isinstance(result.get("videos"), list) and result["videos"]:
        first = result["videos"][0]
        return first.get("url") if isinstance(first, dict) else first
    return result.get("video_url")


def generate_by_model(model_key: str, prompt: str, duration: int, output_path: Path,
                      reencode_fn: Callable[[Path, Path, int], bool],
                      image_url: Optional[str] = None,
                      metadata: Optional[dict] = None,
                      seed: Optional[int] = None,
                      negative_prompt: Optional[str] = None) -> bool:
    """Generate with a chosen fal model. Image models require image_url.

    metadata (optional) -> LLM-readable {title, description, comment} embedded
    in the re-encoded MP4. None keeps current behavior.

    seed / negative_prompt (optional) -> character-consistency channel (see submit()).
    """
    m = FAL_MODELS.get(model_key)
    if not m:
        return False
    if m["kind"] == "i2v" and not image_url:
        return False
    frames = 81  # fal Wan models render reliably at 81 frames (~5s@16fps); 128 fails mid-render
    # i2v needs an explicit aspect_ratio ('16:9'|'9:16'|'1:1') or fal 422s on the
    # result (default 'auto' resolves an unsupported size). Our output is squared/
    # padded to 720x720 downstream, so the choice is cosmetic; 16:9 is the safe default.
    aspect = os.environ.get("FAL_I2V_ASPECT", "16:9") if m["kind"] == "i2v" else None
    job = submit(m["slug"], prompt, image_url=image_url, num_frames=frames,
                 aspect_ratio=aspect, seed=seed, negative_prompt=negative_prompt)
    if not job:
        print(f"[fal] {model_key} ({m['slug']}) submit returned None", flush=True)
        return False
    video_url = poll(job["status_url"], job["response_url"])
    if not video_url:
        print(f"[fal] {model_key} poll returned no video (render FAILED or timed out) req={job.get('request_id')}", flush=True)
        return False
    raw_path = output_path.with_suffix(".fal.mp4")
    try:
        urllib.request.urlretrieve(video_url, str(raw_path))
    except (urllib.error.URLError, OSError) as _e:
        print(f"[fal] {model_key} download failed: {type(_e).__name__} {_e} url={video_url[:80]}", flush=True)
        return False
    # Use the fal-owned _reencode_square (correct anullsrc input ordering), NOT the
    # passed-in reencode_fn whose ffmpeg arg order fails on ffmpeg 4.4+.
    ok = _reencode_square(raw_path, output_path, duration, metadata=metadata)
    if not ok:
        print(f"[fal] {model_key} reencode failed on {raw_path} ({raw_path.stat().st_size if raw_path.exists() else 'missing'} bytes)", flush=True)
    return ok


# ---------------------------------------------------------------------------
# Durable render split: submit_job (persist the request_id) + finalize_job
# (resumable poll+download+reencode). generate_by_model above stays intact for
# the free registry cascade; the paid worker uses this pair so a restart can
# recover the SAME provider job (see render_durability.py).
# ---------------------------------------------------------------------------
def submit_job(model_key: str, prompt: str, duration: int,
               image_url: Optional[str] = None,
               seed: Optional[int] = None,
               negative_prompt: Optional[str] = None) -> Optional[dict]:
    """Submit ONLY. Returns the provider job handle to persist BEFORE polling:
    {request_id, status_url, response_url} or None.

    seed / negative_prompt pin the character-consistency channel INTO the provider
    job at submit time. Because finalize_job re-polls this SAME request_id, a durable
    recovery reproduces the identical seeded output without needing to re-send them."""
    m = FAL_MODELS.get(model_key)
    if not m:
        return None
    if m["kind"] == "i2v" and not image_url:
        return None
    frames = 81
    aspect = os.environ.get("FAL_I2V_ASPECT", "16:9") if m["kind"] == "i2v" else None
    job = submit(m["slug"], prompt, image_url=image_url, num_frames=frames,
                 aspect_ratio=aspect, seed=seed, negative_prompt=negative_prompt)
    if not job:
        print(f"[fal] submit_job {model_key} ({m['slug']}) returned None", flush=True)
        return None
    return job


def finalize_job(job: dict, output_path: Path, duration: int,
                 metadata: Optional[dict] = None) -> bool:
    """Resumable finalize: re-poll the SAME job (from submit_job or the DB),
    download, and reencode to output_path. Safe to call after a restart while the
    fal result URL is still valid. Returns True on a written square MP4."""
    if not job:
        return False
    status_url = job.get("status_url")
    response_url = job.get("response_url")
    if not (status_url and response_url):
        print("[fal] finalize_job missing poll urls", flush=True)
        return False
    video_url = poll(status_url, response_url)
    if not video_url:
        print(f"[fal] finalize_job poll returned no video req={job.get('request_id')}", flush=True)
        return False
    raw_path = output_path.with_suffix(".fal.mp4")
    try:
        urllib.request.urlretrieve(video_url, str(raw_path))
    except (urllib.error.URLError, OSError) as _e:
        print(f"[fal] finalize_job download failed: {type(_e).__name__} {_e}", flush=True)
        return False
    ok = _reencode_square(raw_path, output_path, duration, metadata=metadata)
    if not ok:
        print("[fal] finalize_job reencode failed", flush=True)
    return ok


def register_fal_providers(registry,
                           reencode_fn: Callable[[Path, Path, int], bool]) -> None:
    """Register the default fal text-to-video model into a ProviderRegistry.

    Skipped automatically if FAL_KEY is unset. Only the default t2v model joins
    the auto-failover cascade; the full catalog is reachable via generate_by_model
    for the user-facing model picker.
    """
    def _fal_default(prompt: str, duration: int, output_path: Path) -> bool:
        return generate_by_model(DEFAULT_MODEL, prompt, duration, output_path, reencode_fn)

    registry.register("fal_" + DEFAULT_MODEL, _fal_default, requires_key_env="FAL_KEY")


if __name__ == "__main__":
    print(f"FAL_KEY set: {bool(FAL_KEY)}")
    print("catalog:")
    for row in list_models():
        prices = " ".join(f"{s}s={row['prices_rtc'].get(str(s),'-')}RTC" for s in row["durations"])
        print(f"  {row['key']:14s} {row['label']:34s} {row['per_sec_rtc']}RTC/s  {row['kind']:3s}  {prices}")
