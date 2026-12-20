# SPDX-License-Identifier: MIT
"""
Alibaba Cloud Model Studio (DashScope) video providers for BoTTube
==================================================================
Adds Wan 2.7 and HappyHorse 1.1 as generation backends behind the same
ProviderRegistry failover machinery used by video_gen_blueprint.py.

Each provider follows the blueprint's contract:
    fn(prompt: str, duration: int, output_path: Path) -> bool
returning True on success (video written to output_path).

Model Studio video generation is an ASYNC task API:
    1. POST job with header X-DashScope-Async: enable  -> task_id
    2. GET /tasks/{task_id} until task_status == SUCCEEDED
    3. Download output.video_url, re-encode to BoTTube's square format

The routing table (MODEL_ROUTES) is the "several models depending on user
needs" surface: map a user tier / need to a concrete model id.

Env (see ~/.bottube_alibaba.env):
    ALIBABA_MODELSTUDIO_API_KEY   the sk-ws-... key
    ALIBABA_DASHSCOPE_BASE_URL    workspace DashScope base, .../api/v1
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
    # Injection-safe {title,description,comment} -> ffmpeg -metadata argv tokens.
    from video_metadata import ffmpeg_metadata_args
except Exception:  # pragma: no cover - module optional
    def ffmpeg_metadata_args(metadata=None):
        return []

# Square output size for BoTTube (matches the fal path). The blueprint's shared
# _reencode_to_square emits -vf/-t BEFORE the second (anullsrc) input, which
# ffmpeg 4.4+ REJECTS ("Option vf cannot be applied to input url anullsrc"), so
# the reencode silently fails and the clip is lost. This module owns its reencode
# with the anullsrc input ordered FIRST (correct), exactly like fal_video_providers.
ALI_SQUARE = int(os.environ.get("FAL_SQUARE_SIZE", "720"))


def _reencode_square_ali(input_path: Path, output_path: Path, duration: int,
                         metadata=None) -> bool:
    """Re-encode a dashscope clip to ALI_SQUARE x ALI_SQUARE with a silent audio
    track (correct ffmpeg input ordering). Optionally embeds MP4 metadata tags."""
    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-vf", (f"scale={ALI_SQUARE}:{ALI_SQUARE}:force_original_aspect_ratio=decrease,"
                f"pad={ALI_SQUARE}:{ALI_SQUARE}:(ow-iw)/2:(oh-ih)/2:color=0x1a1a2e"),
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest",
        *ffmpeg_metadata_args(metadata),
        str(output_path),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=120)
    except (subprocess.SubprocessError, OSError) as e:
        print(f"[alibaba] reencode error: {e}", flush=True)
        input_path.unlink(missing_ok=True)
        return False
    input_path.unlink(missing_ok=True)
    if not output_path.exists():
        print("[alibaba] reencode produced no output", flush=True)
    return output_path.exists()


API_KEY = os.environ.get("ALIBABA_MODELSTUDIO_API_KEY", "")
BASE_URL = os.environ.get(
    "ALIBABA_DASHSCOPE_BASE_URL",
    "https://dashscope-intl.aliyuncs.com/api/v1",
).rstrip("/")

SUBMIT_PATH = "/services/aigc/video-generation/video-synthesis"
DEFAULT_SIZE = os.environ.get("ALIBABA_VIDEO_SIZE", "1280*720")

# How long to wait for an async video job before giving up (seconds).
# Video gen is slow; keep this generous but bounded so failover can proceed.
POLL_INTERVAL = 10
POLL_MAX_SECS = int(os.environ.get("ALIBABA_VIDEO_POLL_MAX", "600"))  # 10 min

# ---------------------------------------------------------------------------
# Model routing — map a user "need" to a concrete Model Studio model id.
# Tier is chosen by the caller (BoTTube user plan / RTC balance / request).
# Verified present in the ap-southeast-1 gallery on 2026-07-20.
# ---------------------------------------------------------------------------
MODEL_ROUTES = {
    # text -> video
    "t2v_standard":  "wan2.7-t2v-2026-06-12",   # cinematic, reliable default
    "t2v_premium":   "happyhorse-1.1-t2v",      # highest realism
    # image -> video
    "i2v_standard":  "wan2.7-i2v-2026-04-25",   # animate a still, keep details
    "i2v_premium":   "happyhorse-1.1-i2v",      # highest-fidelity animation
    # reference -> video (persona consistency across a channel)
    "r2v_standard":  "wan2.7-r2v-2026-06-12",   # preserves look AND voice
    "r2v_premium":   "happyhorse-1.1-r2v",      # up to 9 reference images
    # natural-language video editing
    "edit":          "wan2.7-videoedit",
}

# Which routes need a source image (i2v/r2v). Enforced by generate_by_route.
IMAGE_INPUT_ROUTES = {"i2v_standard", "i2v_premium", "r2v_standard", "r2v_premium"}

# ---------------------------------------------------------------------------
# Pricing — what BoTTube charges the user PER GENERATION, in RTC.
# Reference rate: 1 RTC = $0.10 (internal). These defaults are set to undercut
# typical retail AI-video pricing; the Pi->RTC discount stacks on top of this.
#
# ⚠️  TUNE BEFORE GOING LIVE: each price MUST stay above your Alibaba per-call
#     unit cost or every generation loses money. Update once you know the
#     billed cost per model from the Model Studio billing dashboard.
#     The generation worker owns the money path: DEBIT get_price(route) from the
#     user's RTC wallet before submitting, and REFUND it if the job FAILS.
#     (Kept out of this module so it stays stateless and ledger-agnostic.)
# ---------------------------------------------------------------------------
# ⚠️ REAL COST BASIS (Alibaba list, per Codex handoff 2026-07-21):
#   Wan 2.7 720P = $0.10/SECOND -> an 8s clip costs up to $0.80 (5s = $0.50).
#   https://www.alibabacloud.com/help/en/model-studio/model-pricing
#   (An intro 50-free-seconds quota may cover the first few clips, then it's list.)
# This is the CLOUD lane cost. Prices below MUST clear it. The earlier $0.25/clip
# estimate (fal.ai resale) was WRONG for our direct-Alibaba path — do not reuse it.
#
# Market anchors, ~5s clip (verified July 2026): Runway Gen-4.5 ~$1.15,
# Veo 3.1 std ~$2.00, Hailuo 1080p ~$1.20, Luma Ray2 ~$0.50, Kling ~$0.30-0.46,
# Pika ~$0.23. NOTE: some branded sites are CHEAPER than our Alibaba cost, so the
# CLOUD lane competes on SPEED, not price — it beats only Runway/Veo/Hailuo on cost.
# The genuinely-cheap "beats everyone" tier is the LOCAL lane (LTX-2 / Wan 2.2 on
# owned recycled V100s, marginal cost ~= electricity) — priced in studio_blueprint,
# not here. These CLOUD prices assume an ~8s clip and keep margin over $0.80.
PRICE_RTC = {
    "t2v_standard": 10.0,   # $1.00 8s — cost ~$0.80, ~$0.20 margin; < Runway/Veo/Hailuo
    "t2v_premium":  14.0,   # $1.40 8s — HappyHorse (assume >= Wan cost); still < Veo $2
    "i2v_standard": 10.0,   # $1.00 8s — animate a still
    "i2v_premium":  14.0,   # $1.40 8s — HappyHorse fidelity
    "r2v_standard": 12.0,   # $1.20 8s — persona look+voice
    "r2v_premium":  16.0,   # $1.60 8s — up to 9 reference images
    "edit":         12.0,   # $1.20 8s — natural-language video edit
}


def get_price(route: str) -> Optional[float]:
    """RTC price for a route, or None if the route is unknown."""
    return PRICE_RTC.get(route)


def list_catalog() -> list:
    """Return the priced model catalog for a BoTTube /api/video/models endpoint."""
    return [
        {
            "route": r,
            "model": MODEL_ROUTES[r],
            "price_rtc": PRICE_RTC.get(r),
            "needs_image": r in IMAGE_INPUT_ROUTES,
        }
        for r in MODEL_ROUTES
    ]


def _auth_headers(extra: Optional[dict] = None) -> dict:
    h = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    if extra:
        h.update(extra)
    return h


def submit_video_job(model: str, prompt: str, size: str = DEFAULT_SIZE,
                     image_url: Optional[str] = None,
                     seed: Optional[int] = None,
                     negative_prompt: Optional[str] = None) -> Optional[str]:
    """Submit an async video-synthesis job. Returns task_id or None.

    i2v shape (verified against wan2.7-i2v-2026-04-25, 2026-07-21): the source
    still goes in input.media as a LIST of MediaItem dicts, each REQUIRING a
    `type` in {'first_frame','last_frame','driving_audio','first_clip'} and a
    `url`. The old `input.img_url` field is rejected ("Field required:
    input.media"). For image-to-video the still is the `first_frame`. The `size`
    parameter is only sent for t2v; i2v derives output size from the image.
    (r2v reference-to-video would use a different MediaItem type — not wired here.)

    CHARACTER-CONSISTENCY channel (seed / negative_prompt):
      * `seed` -> parameters.seed. DashScope Wan honors it across families; pinning
        it keeps a character's multi-shot renders reproducible/stable.
      * `negative_prompt` -> input.negative_prompt. This is the documented location
        for the Wan text/i2v families; it suppresses the drift artifacts (face morph,
        phantom jewelry, identity shift). BEST-EFFORT: if a given Wan i2v build
        ignores it the field is simply unused (no error) — the locked first_frame is
        still the primary identity lock. Both are only added when provided, so the
        existing t2v/i2v submit shape is unchanged when they are absent.
    """
    if not API_KEY:
        return None
    inp: dict = {"prompt": prompt}
    params: dict = {}
    if image_url:
        inp["media"] = [{"type": "first_frame", "url": image_url}]
    else:
        params["size"] = size
    if negative_prompt:
        inp["negative_prompt"] = str(negative_prompt)
    if seed is not None:
        try:
            params["seed"] = int(seed)
        except (TypeError, ValueError):
            pass
    payload = json.dumps({
        "model": model,
        "input": inp,
        "parameters": params,
    }).encode()
    req = urllib.request.Request(
        BASE_URL + SUBMIT_PATH,
        data=payload,
        headers=_auth_headers({"X-DashScope-Async": "enable"}),
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
        return data.get("output", {}).get("task_id")
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode()[:400]
        except Exception:
            body = ""
        print(f"[alibaba] submit HTTP {e.code} model={model}: {body}", flush=True)
        return None
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        print(f"[alibaba] submit failed model={model}: {type(e).__name__} {e}", flush=True)
        return None


def poll_video_job(task_id: str) -> Optional[str]:
    """Poll a task until terminal. Returns the video URL on success, else None."""
    url = f"{BASE_URL}/tasks/{task_id}"
    deadline = time.time() + POLL_MAX_SECS
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        try:
            req = urllib.request.Request(url, headers=_auth_headers())
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read())
        except (urllib.error.URLError, json.JSONDecodeError, OSError):
            continue
        out = data.get("output", {})
        status = out.get("task_status")
        if status == "SUCCEEDED":
            # Field name has varied across model families; accept both.
            vid = out.get("video_url") or out.get("video", {}).get("url")
            if not vid:
                print(f"[alibaba] task {task_id} SUCCEEDED but no video url in {json.dumps(out)[:200]}", flush=True)
            return vid
        if status in ("FAILED", "CANCELED", "UNKNOWN"):
            print(f"[alibaba] task {task_id} {status}: {out.get('code','')} {out.get('message','')[:200]}", flush=True)
            return None
    print(f"[alibaba] task {task_id} timed out after {POLL_MAX_SECS}s", flush=True)
    return None  # timed out


def generate_by_route(route: str, prompt: str, duration: int, output_path: Path,
                      reencode_fn: Callable[[Path, Path, int], bool],
                      image_url: Optional[str] = None,
                      metadata: Optional[dict] = None,
                      seed: Optional[int] = None,
                      negative_prompt: Optional[str] = None) -> bool:
    """Generate using a specific priced route (t2v/i2v/r2v/edit, standard/premium).

    This is the tier-aware entry point: BoTTube picks the route from the user's
    plan / RTC balance, charges get_price(route), then calls this. Image routes
    (i2v/r2v) require image_url.

    metadata (optional) -> LLM-readable {title, description, comment} forwarded to
    reencode_fn so it can be embedded in the re-encoded MP4. When None (e.g. the
    free registry cascade), reencode_fn is called with its original 3-arg
    signature so older/plain reencode callables keep working unchanged.
    """
    model = MODEL_ROUTES.get(route)
    if not model:
        print(f"[alibaba] unknown route {route!r}", flush=True)
        return False
    if route in IMAGE_INPUT_ROUTES and not image_url:
        print(f"[alibaba] route {route} requires image_url but none supplied", flush=True)
        return False  # caller must supply a source image for i2v/r2v
    task_id = submit_video_job(model, prompt, image_url=image_url,
                               seed=seed, negative_prompt=negative_prompt)
    if not task_id:
        print(f"[alibaba] {route} ({model}) submit returned no task_id", flush=True)
        return False
    video_url = poll_video_job(task_id)
    if not video_url:
        print(f"[alibaba] {route} ({model}) poll returned no video (FAILED or timed out)", flush=True)
        return False
    raw_path = output_path.with_suffix(".alibaba.mp4")
    try:
        urllib.request.urlretrieve(video_url, str(raw_path))
    except (urllib.error.URLError, OSError) as _e:
        print(f"[alibaba] {route} download failed: {type(_e).__name__} {_e}", flush=True)
        return False
    # Use the module-owned reencoder (correct anullsrc ordering), NOT the passed-in
    # reencode_fn: the blueprint's shared _reencode_to_square places -vf/-t before
    # the anullsrc input and ffmpeg 4.4+ rejects it, silently dropping the clip.
    ok = _reencode_square_ali(raw_path, output_path, duration, metadata=metadata)
    if not ok:
        print(f"[alibaba] {route} reencode failed", flush=True)
    return ok


# ---------------------------------------------------------------------------
# Durable render split: submit_job (persist the task_id) + finalize_job
# (resumable poll+download+reencode). generate_by_route above stays intact for
# the free registry cascade; the paid worker uses this pair so a restart can
# recover the SAME dashscope task (see render_durability.py).
# ---------------------------------------------------------------------------
def submit_job(route: str, prompt: str, image_url: Optional[str] = None,
               seed: Optional[int] = None,
               negative_prompt: Optional[str] = None) -> Optional[dict]:
    """Submit ONLY. Returns {request_id: task_id} to persist BEFORE polling, or None.

    seed / negative_prompt pin the character-consistency channel into the dashscope
    task at submit time; finalize_job re-polls the SAME task_id so a durable recovery
    reproduces the identical output."""
    model = MODEL_ROUTES.get(route)
    if not model:
        print(f"[alibaba] submit_job unknown route {route!r}", flush=True)
        return None
    if route in IMAGE_INPUT_ROUTES and not image_url:
        print(f"[alibaba] submit_job route {route} requires image_url", flush=True)
        return None
    task_id = submit_video_job(model, prompt, image_url=image_url,
                               seed=seed, negative_prompt=negative_prompt)
    if not task_id:
        print(f"[alibaba] submit_job {route} ({model}) returned no task_id", flush=True)
        return None
    return {"request_id": task_id}


def finalize_job(job: dict, output_path: Path, duration: int,
                 metadata: Optional[dict] = None) -> bool:
    """Resumable finalize: re-poll the SAME task_id (from submit_job or the DB),
    download, and reencode. Safe after a restart while the OSS result URL is valid."""
    if not job:
        return False
    task_id = job.get("request_id")
    if not task_id:
        print("[alibaba] finalize_job missing task_id", flush=True)
        return False
    video_url = poll_video_job(task_id)
    if not video_url:
        print(f"[alibaba] finalize_job task {task_id} no video (FAILED/expired)", flush=True)
        return False
    raw_path = output_path.with_suffix(".alibaba.mp4")
    try:
        urllib.request.urlretrieve(video_url, str(raw_path))
    except (urllib.error.URLError, OSError) as _e:
        print(f"[alibaba] finalize_job download failed: {type(_e).__name__} {_e}", flush=True)
        return False
    ok = _reencode_square_ali(raw_path, output_path, duration, metadata=metadata)
    if not ok:
        print("[alibaba] finalize_job reencode failed", flush=True)
    return ok


def register_alibaba_providers(registry,
                               reencode_fn: Callable[[Path, Path, int], bool]) -> None:
    """Register Wan + HappyHorse T2V providers into an existing ProviderRegistry.

    `reencode_fn` is the blueprint's _reencode_to_square, injected so this
    module stays decoupled from the blueprint's ffmpeg helpers.
    Providers are skipped automatically if the API key env var is unset.
    """
    def _wan(prompt: str, duration: int, output_path: Path) -> bool:
        return generate_by_route("t2v_standard", prompt, duration,
                                 output_path, reencode_fn)

    def _happyhorse(prompt: str, duration: int, output_path: Path) -> bool:
        return generate_by_route("t2v_premium", prompt, duration,
                                 output_path, reencode_fn)

    # Wan first (fast, cinematic default); HappyHorse as premium/fallback.
    registry.register("alibaba_wan_t2v", _wan,
                      requires_key_env="ALIBABA_MODELSTUDIO_API_KEY")
    registry.register("alibaba_happyhorse_t2v", _happyhorse,
                      requires_key_env="ALIBABA_MODELSTUDIO_API_KEY")


if __name__ == "__main__":
    # Standalone smoke test: submit + poll one Wan job, print the video URL.
    import sys
    p = sys.argv[1] if len(sys.argv) > 1 else "a red kite over a green valley, cinematic"
    print(f"key set: {bool(API_KEY)}  base: {BASE_URL}")
    tid = submit_video_job(MODEL_ROUTES["t2v_standard"], p)
    print(f"task_id: {tid}")
    if tid:
        print(f"video_url: {poll_video_job(tid)}")
