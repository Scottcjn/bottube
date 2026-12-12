# SPDX-License-Identifier: MIT
"""
FramePack / Elyan-Labs long-video provider for BoTTube
======================================================
Self-hosted LONG (10-30s), character-consistent i2v on Elyan Labs' own V100
(machine .136, GPU0) -- the "own hardware = cheaper + open-source" path from the
harness study (bottube-generation-harness-study-2026-07.md, section 7).

Contrast with fal_video_providers.py: fal is a paid pay-per-second marketplace;
THIS provider calls our own GPU, so the marginal cost is electricity (~0 USD).
It mirrors fal's submit / poll / download shape so the worker can treat it the
same way (submit_job -> persist -> finalize_job -> reencode).

TRANSPORT / NETWORKING (verified 2026-07-21):
    The .136 box is NOT on the VPS's LAN. The VPS reaches it ONLY over Tailscale.
        Tailscale IP : 100.95.77.124  (node "sophiacore-a620i-ax")
        LAN IP       : 192.168.0.136  (NOT reachable from the VPS -- do not use)
    Confirmed: `curl http://100.95.77.124:8189/health` from the VPS returns 200.
    Set FRAMEPACK_URL to override; default is the Tailscale endpoint below.

ENDPOINT CONTRACT (served by /mnt/sophia-18tb/framepack/framepack_service.py on .136):
    POST /generate  {image|image_url, prompt, seconds, [seed], [negative_prompt]} -> {job_id}
    GET  /status/{job_id}   -> {status: queued|running|completed|error, result?, error?}
    GET  /result/{job_id}   -> video/mp4 (the finished clip)
    GET  /health            -> {ok, comfyui, backend, max_seconds}

BACKEND / LICENSE (important, see README on .136):
    "FramePack" names the long-video SLOT. Upstream FramePack ships only
    HunyuanVideo weights (Tencent, commercial-restricted); no Wan-based FramePack
    weights are released as of 2026-07. So the .136 service currently produces long
    clips with the study's Apache-2.0 fallback -- Wan 2.2 i2v LAST-FRAME HANDOFF --
    which is clean for a paid RTC product. This provider is backend-agnostic: it
    speaks the job contract, so an upgrade to true FramePack-on-Wan (kijai
    WanVideoWrapper) on .136 needs NO change here.

WIRING (do NOT edit bottube_server.py yourself -- another agent owns it):
    from framepack_provider import register_framepack_provider, generate_long
    register_framepack_provider(registry, reencode_fn)   # joins the cascade if reachable
    # or call generate_long(...) directly from the long-video worker path.
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import time
import urllib.request
import urllib.error
from pathlib import Path
from typing import Callable, Optional

try:
    from video_metadata import ffmpeg_metadata_args
except Exception:  # pragma: no cover
    def ffmpeg_metadata_args(metadata=None):
        return []

# Default = the .136 long-video endpoint over Tailscale (see NETWORKING above).
FRAMEPACK_URL = os.environ.get("FRAMEPACK_URL", "http://100.95.77.124:8189").rstrip("/")
FRAMEPACK_SQUARE = int(os.environ.get("FRAMEPACK_SQUARE_SIZE", "720"))
POLL_INTERVAL = int(os.environ.get("FRAMEPACK_POLL_INTERVAL", "10"))
# Long renders on a V100 are ~7-8 min PER ~5s segment (Wan 2.2 14B). A 30s clip is
# ~6 segments -> allow a generous ceiling.
POLL_MAX_SECS = int(os.environ.get("FRAMEPACK_POLL_MAX", "3600"))  # 60 min
CONNECT_TIMEOUT = int(os.environ.get("FRAMEPACK_CONNECT_TIMEOUT", "10"))

# RTC pricing (1 RTC = $0.10). Self-hosted -> our cost is ~power only; price for
# margin + to keep a duration picker consistent with the fal catalog. Per-second.
RTC_USD = 0.10
FRAMEPACK_MODELS = {
    "framepack_long": {
        "kind": "i2v",
        "per_sec_usd": 0.0,          # own hardware ~ electricity
        "price_rtc_per_sec": 0.5,    # user-facing; cheaper than rented fal i2v (0.8)
        "cap_sec": int(os.environ.get("FRAMEPACK_MAX_SECONDS", "30")),  # single continuous clip
        "label": "Elyan long-video (self-hosted, 10-30s continuous)",
    },
}
DEFAULT_MODEL = "framepack_long"
PICKER_DURATIONS = [10, 15, 20, 30]


def _url(path: str) -> str:
    return f"{FRAMEPACK_URL}{path}"


def health() -> Optional[dict]:
    """Return the .136 endpoint health dict, or None if unreachable."""
    try:
        req = urllib.request.Request(_url("/health"))
        with urllib.request.urlopen(req, timeout=CONNECT_TIMEOUT) as r:
            return json.loads(r.read())
    except (urllib.error.URLError, OSError, json.JSONDecodeError):
        return None


def is_available() -> bool:
    """True iff the .136 long-video endpoint answers /health with comfyui up."""
    h = health()
    return bool(h and h.get("ok") and h.get("comfyui"))


def enabled() -> bool:
    """Master env gate. Default OFF -- the .136 kijai Wan2.1 FramePack backend is
    still being built/verified, so real paid renders must NOT route here until an
    operator flips FRAMEPACK_ENABLED on. Accepts 1/true/yes/on (case-insensitive)."""
    return os.environ.get("FRAMEPACK_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")


def selectable() -> bool:
    """The single gate both the catalog (hide/show) and the generate route
    (accept/refuse) consult: user-selectable ONLY when explicitly enabled AND the
    .136 endpoint is healthy right now. Flag off OR endpoint down -> not selectable,
    so the feature is invisible and no RTC can be spent on an unproven backend."""
    return enabled() and is_available()


def price_rtc_for(seconds: int, model_key: str = DEFAULT_MODEL) -> float:
    m = FRAMEPACK_MODELS.get(model_key) or FRAMEPACK_MODELS[DEFAULT_MODEL]
    try:
        s = max(1, int(round(float(seconds))))
    except (TypeError, ValueError):
        s = 10
    return round(float(m["price_rtc_per_sec"]) * s, 2)


def list_models() -> list:
    """Duration-aware priced catalog entry for the BoTTube model picker (i2v/long)."""
    out = []
    for k, m in FRAMEPACK_MODELS.items():
        per = float(m["price_rtc_per_sec"])
        out.append({
            "key": k,
            "label": m["label"],
            "kind": m["kind"],
            "needs_image": True,             # long-video is i2v off a locked hero frame
            "self_hosted": True,
            "per_sec_rtc": per,
            "cap_sec": int(m["cap_sec"]),
            "durations": PICKER_DURATIONS,
            "prices_rtc": {str(s): round(per * s, 2) for s in PICKER_DURATIONS},
            "per_sec_usd": m["per_sec_usd"],
        })
    return out


def _image_field(image_path: Optional[str], image_url: Optional[str],
                 image_b64: Optional[str]) -> dict:
    """Build the {image|image_url} payload piece BoTTube posts as the hero frame."""
    if image_url:
        return {"image_url": image_url}
    if image_b64:
        return {"image": image_b64}
    if image_path:
        data = Path(image_path).read_bytes()
        return {"image": base64.b64encode(data).decode()}
    raise ValueError("framepack: a hero frame is required (image_path, image_url, or image_b64)")


# ---------------------------------------------------------------------------
# Durable split mirroring fal_video_providers.submit_job / finalize_job.
# ---------------------------------------------------------------------------
def submit_job(prompt: str, seconds: int,
               image_path: Optional[str] = None,
               image_url: Optional[str] = None,
               image_b64: Optional[str] = None,
               seed: Optional[int] = None,
               negative_prompt: Optional[str] = None) -> Optional[dict]:
    """Submit ONLY. Returns a job handle to persist BEFORE polling:
    {job_id, status_url, result_url} or None. Reusing the same seed across a
    character's shots is how identity stays stable (see harness study section 5)."""
    payload: dict = {"prompt": prompt, "seconds": int(seconds)}
    payload.update(_image_field(image_path, image_url, image_b64))
    if seed is not None:
        try:
            payload["seed"] = int(seed)
        except (TypeError, ValueError):
            pass
    if negative_prompt:
        payload["negative_prompt"] = str(negative_prompt)
    req = urllib.request.Request(
        _url("/generate"), data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode()[:300]
        except Exception:
            body = ""
        print(f"[framepack] submit HTTP {e.code}: {body}", flush=True)
        return None
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        print(f"[framepack] submit failed: {type(e).__name__} {e} (endpoint {FRAMEPACK_URL} reachable?)", flush=True)
        return None
    jid = data.get("job_id")
    if not jid:
        return None
    return {"job_id": jid,
            "status_url": _url(f"/status/{jid}"),
            "result_url": _url(f"/result/{jid}")}


def poll(status_url: str) -> Optional[str]:
    """Poll /status until completed. Returns the result_url on success, else None."""
    deadline = time.time() + POLL_MAX_SECS
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        try:
            with urllib.request.urlopen(urllib.request.Request(status_url), timeout=20) as r:
                st = json.loads(r.read())
        except (urllib.error.URLError, OSError, json.JSONDecodeError):
            continue
        status = st.get("status")
        if status == "completed":
            # result endpoint is status_url with /status/ -> /result/
            return status_url.replace("/status/", "/result/")
        if status == "error":
            print(f"[framepack] job error: {st.get('error')}", flush=True)
            return None
    print("[framepack] poll timed out", flush=True)
    return None


def _download(result_url: str, dst: Path) -> bool:
    try:
        urllib.request.urlretrieve(result_url, str(dst))
        return dst.exists() and dst.stat().st_size > 0
    except (urllib.error.URLError, OSError) as e:
        print(f"[framepack] download failed: {type(e).__name__} {e}", flush=True)
        return False


def _reencode_square(input_path: Path, output_path: Path, duration: int,
                     metadata: Optional[dict] = None) -> bool:
    """Re-encode to FRAMEPACK_SQUARE x FRAMEPACK_SQUARE + silent audio track, matching
    the fal provider's output shape so BoTTube serves it identically."""
    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-vf", (f"scale={FRAMEPACK_SQUARE}:{FRAMEPACK_SQUARE}:force_original_aspect_ratio=decrease,"
                f"pad={FRAMEPACK_SQUARE}:{FRAMEPACK_SQUARE}:(ow-iw)/2:(oh-ih)/2:color=0x1a1a2e"),
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest",
        *ffmpeg_metadata_args(metadata),
        str(output_path),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=180)
    except (subprocess.SubprocessError, OSError):
        input_path.unlink(missing_ok=True)
        return False
    input_path.unlink(missing_ok=True)
    return output_path.exists()


def finalize_job(job: dict, output_path: Path, duration: int,
                 metadata: Optional[dict] = None) -> bool:
    """Resumable finalize: re-poll the SAME job, download, reencode to output_path.
    Safe after a restart while the .136 job is still on disk. Returns True on a
    written square MP4."""
    if not job or not job.get("status_url"):
        return False
    result_url = poll(job["status_url"])
    if not result_url:
        return False
    raw = output_path.with_suffix(".framepack.mp4")
    if not _download(result_url, raw):
        return False
    ok = _reencode_square(raw, output_path, duration, metadata=metadata)
    if not ok:
        print("[framepack] reencode failed", flush=True)
    return ok


def generate_long(prompt: str, seconds: int, output_path: Path,
                  image_path: Optional[str] = None,
                  image_url: Optional[str] = None,
                  image_b64: Optional[str] = None,
                  seed: Optional[int] = None,
                  negative_prompt: Optional[str] = None,
                  metadata: Optional[dict] = None) -> bool:
    """One-shot: submit -> poll -> download -> reencode. Returns True on success.
    Requires a hero frame (long-video is i2v). Use submit_job/finalize_job instead
    if you need durability across a worker restart."""
    job = submit_job(prompt, seconds, image_path=image_path, image_url=image_url,
                     image_b64=image_b64, seed=seed, negative_prompt=negative_prompt)
    if not job:
        return False
    return finalize_job(job, output_path, seconds, metadata=metadata)


def register_framepack_provider(registry,
                                reencode_fn: Callable[[Path, Path, int], bool]) -> None:
    """Register the self-hosted long-video provider into a ProviderRegistry.

    Only joins the cascade if the .136 endpoint is reachable RIGHT NOW (Tailscale
    up + ComfyUI live), so an offline lab box never stalls the paid path. This
    provider needs a hero image, so it is best used from the long-video/i2v worker
    rather than the pure-t2v cascade -- register here for discoverability + health.
    """
    if not is_available():
        print(f"[framepack] endpoint {FRAMEPACK_URL} not available -- provider not registered", flush=True)
        return

    def _gen(prompt: str, duration: int, output_path: Path,
             image_url: Optional[str] = None) -> bool:
        return generate_long(prompt, duration, output_path, image_url=image_url)

    # requires_key_env left None -- auth is network-scoped (Tailscale), not a key.
    try:
        registry.register("framepack_long", _gen)
    except TypeError:
        # some registries take (name, fn, requires_key_env)
        registry.register("framepack_long", _gen, None)


if __name__ == "__main__":
    print(f"FRAMEPACK_URL = {FRAMEPACK_URL}")
    h = health()
    print("health:", json.dumps(h) if h else "UNREACHABLE")
    print("catalog:")
    for row in list_models():
        prices = " ".join(f"{s}s={row['prices_rtc'][str(s)]}RTC" for s in row["durations"])
        print(f"  {row['key']:16s} {row['label']:44s} {row['per_sec_rtc']}RTC/s  {prices}")
