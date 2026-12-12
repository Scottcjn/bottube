# SPDX-License-Identifier: MIT
"""
fal.ai multi-model AUDIO providers for BoTTube
==============================================
Audio sibling of image_gen_providers.py / fal_video_providers.py. One fal API
key, many audio models across four KINDS, and agents PICK a model and are charged
RTC (1 RTC = $0.10) above our cost:

  kind = "music"  text -> music / song bed          (stable-audio, lyria2, ace-step, minimax-music)
  kind = "sfx"    text -> a sound effect / foley     (stable-audio, reused w/ a short duration)
  kind = "v2a"    VIDEO -> a matched audio track     (mmaudio-v2 — "score my silent clip")
  kind = "tts"    text -> spoken voice               (elevenlabs turbo v2.5)

This module ONLY produces an audio file. Assembling audio onto a video is the
job of compositor.py; the two are wired together in add_soundtrack_to_video().

fal queue API (async), identical to the image/video siblings:
    1. POST https://queue.fal.run/{slug}  {..}  -> {request_id, status_url, response_url}
    2. GET  status_url   until status == COMPLETED
    3. GET  response_url -> a payload carrying an audio url (shape varies by model)

Auth header: "Authorization: Key {FAL_KEY}". Env: FAL_KEY (server systemd env /
~/.bottube_alibaba.env). A real slug submits 200 IN_QUEUE; a bogus slug 404s.

Slugs + request params + RESPONSE SHAPES VERIFIED LIVE against the fal queue API
on 2026-07-21 (real audio files downloaded end-to-end). Observed result shapes:
    stable-audio  -> {"audio_file": {"url": ...}}       (audio/wav)
    lyria2        -> {"audio": {"url": ...}}            (audio/wav)
    ace-step      -> {"audio": {"url": ...}}            (needs a `tags` field)
    minimax-music -> {"audio": {"url": ...}}            (needs `reference_audio_url`)
    mmaudio-v2    -> {"video": {"url": ...}, "audio"?}  (returns the video WITH audio; needs `video_url`)
    elevenlabs    -> {"audio": {"url": ...}}            (audio/mpeg)
_extract_audio_url() below tolerates all of these.

ace-step is OPEN-WEIGHTS (Apache-2.0) and mmaudio is also open — both are
LAB-SELF-HOSTABLE (POWER8 / V100), so the fal cost here is a convenience price we
can later undercut with in-lab inference. TTS likewise has a self-host path via
the lab's GptSoVITS / xtts on .136.  (fal-ai/cassetteai/music-generator is FAKE /
404 — deliberately NOT in this catalog.)
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional

FAL_KEY = os.environ.get("FAL_KEY", "")
FAL_QUEUE = os.environ.get("FAL_QUEUE_URL", "https://queue.fal.run").rstrip("/")

POLL_INTERVAL = 3
POLL_MAX_SECS = int(os.environ.get("FAL_AUDIO_POLL_MAX", "300"))  # 5 min
RTC_USD = 0.10  # 1 RTC = $0.10 reference

# ---------------------------------------------------------------------------
# Audio model catalog — the "choices of models" surface for audio.
#   kind        : music | sfx | v2a | tts  (drives the UI grouping + compositor role)
#   slug        : fal queue slug (verified live 2026-07-21)
#   cost_usd    : OUR fal list cost for a typical job (per the noted unit)
#   price_rtc   : USER-FACING price in RTC (1 RTC = $0.10), set ABOVE cost w/ margin
#   duration_param / duration_default / max_sec : how this model takes a length
#   extra       : fixed payload additions merged into every request
#   prompt_field: the request key that carries the text prompt (text vs prompt)
#   needs_video : v2a models require a video_url instead of / plus a prompt
#   needs_ref   : minimax-music requires a reference_audio_url (style seed)
#   self_host   : note that the lab can run this model in-house (open weights)
# ---------------------------------------------------------------------------
AUDIO_MODELS = {
    # ---- MUSIC ----
    "stable_audio": {
        "slug": "fal-ai/stable-audio", "kind": "music",
        "label": "Stable Audio (text->music/SFX)",
        "cost_usd": 0.02, "price_rtc": 0.5,
        "duration_param": "seconds_total", "duration_default": 30, "max_sec": 47,
        "prompt_field": "prompt", "extra": {}, "self_host": False,
    },
    "lyria2": {
        "slug": "fal-ai/lyria2", "kind": "music",
        "label": "Google Lyria 2 (instrumental music)",
        "cost_usd": 0.04, "price_rtc": 1.0,
        "duration_param": None, "duration_default": 30, "max_sec": 30,
        "prompt_field": "prompt", "extra": {}, "self_host": False,
    },
    "ace_step": {
        "slug": "fal-ai/ace-step", "kind": "music",
        "label": "ACE-Step (music, open-weights / lab-self-hostable)",
        "cost_usd": 0.02, "price_rtc": 0.6,
        "duration_param": "duration", "duration_default": 30, "max_sec": 240,
        "prompt_field": "prompt", "extra": {}, "self_host": True,
    },
    "minimax_music": {
        "slug": "fal-ai/minimax-music", "kind": "music",
        "label": "MiniMax Music (songs with vocals, needs a style reference)",
        "cost_usd": 0.04, "price_rtc": 1.2,
        "duration_param": None, "duration_default": 30, "max_sec": 60,
        "prompt_field": "prompt", "extra": {}, "needs_ref": True, "self_host": False,
    },
    # ---- SFX (stable-audio, short duration) ----
    "sfx": {
        "slug": "fal-ai/stable-audio", "kind": "sfx",
        "label": "Sound Effect (text->SFX, short)",
        "cost_usd": 0.01, "price_rtc": 0.3,
        "duration_param": "seconds_total", "duration_default": 5, "max_sec": 20,
        "prompt_field": "prompt", "extra": {}, "self_host": False,
    },
    # ---- VIDEO -> AUDIO (score a silent clip) ----
    "mmaudio_v2": {
        "slug": "fal-ai/mmaudio-v2", "kind": "v2a",
        "label": "MMAudio v2 (video->matched audio, open / lab-self-hostable)",
        "cost_usd": 0.02, "price_rtc": 0.8,
        "duration_param": "duration", "duration_default": 8, "max_sec": 30,
        "prompt_field": "prompt", "extra": {}, "needs_video": True, "self_host": True,
    },
    # ---- TTS / VOICE ----
    "eleven_tts": {
        "slug": "fal-ai/elevenlabs/tts/turbo-v2.5", "kind": "tts",
        "label": "ElevenLabs TTS Turbo v2.5 (voiceover)",
        "cost_usd": 0.03, "price_rtc": 0.8,
        "duration_param": None, "duration_default": None, "max_sec": None,
        "prompt_field": "text", "extra": {}, "self_host": False,
    },
}
DEFAULT_MUSIC_MODEL = os.environ.get("BOTTUBE_DEFAULT_MUSIC_MODEL", "stable_audio")
DEFAULT_TTS_MODEL = "eleven_tts"
DEFAULT_V2A_MODEL = "mmaudio_v2"


def _headers() -> dict:
    return {"Authorization": f"Key {FAL_KEY}", "Content-Type": "application/json"}


def list_models(kind: Optional[str] = None) -> list:
    """Priced catalog for the audio model-picker, optionally filtered by kind.

    kind in {music, sfx, v2a, tts} narrows the list; None returns all.
    """
    out = []
    for k, m in AUDIO_MODELS.items():
        if kind and m["kind"] != kind:
            continue
        out.append({
            "key": k, "label": m["label"], "kind": m["kind"], "slug": m["slug"],
            "cost_usd": m["cost_usd"], "price_rtc": m["price_rtc"],
            "max_sec": m.get("max_sec"), "duration_default": m.get("duration_default"),
            "needs_video": bool(m.get("needs_video")),
            "needs_reference": bool(m.get("needs_ref")),
            "self_hostable": bool(m.get("self_host")),
        })
    return out


def price_rtc(model_key: str) -> Optional[float]:
    m = AUDIO_MODELS.get(model_key)
    return float(m["price_rtc"]) if m else None


def _build_payload(m: dict, prompt: str, duration: Optional[int],
                   video_url: Optional[str], reference_audio_url: Optional[str],
                   negative_prompt: Optional[str], tags: Optional[str]) -> dict:
    """Assemble the model-specific request body from generic args."""
    payload: dict = {}
    payload.update(m.get("extra") or {})

    # Prompt / text field (v2a can be prompt-optional but we always pass it).
    if prompt:
        payload[m.get("prompt_field", "prompt")] = prompt

    # Duration -> the model's own param name, clamped to its max.
    dparam = m.get("duration_param")
    if dparam:
        d = duration if duration is not None else m.get("duration_default")
        if d is not None:
            try:
                d = int(round(float(d)))
            except (TypeError, ValueError):
                d = m.get("duration_default")
            cap = m.get("max_sec")
            if cap:
                d = min(int(d), int(cap))
            payload[dparam] = max(1, int(d))

    # v2a needs the source video.
    if m.get("needs_video"):
        if not video_url:
            raise ValueError(f"{m['slug']} requires video_url")
        payload["video_url"] = video_url

    # minimax-music needs a style reference audio.
    if m.get("needs_ref"):
        if not reference_audio_url:
            raise ValueError(f"{m['slug']} requires reference_audio_url")
        payload["reference_audio_url"] = reference_audio_url

    # ace-step requires a `tags` field (comma-separated genre/instrument tags).
    # Default to a light tag derived from the prompt so a caller need not supply it.
    if m["slug"].endswith("/ace-step"):
        payload["tags"] = tags or (prompt[:120] if prompt else "instrumental")

    if negative_prompt:
        payload["negative_prompt"] = str(negative_prompt)
    return payload


def submit(slug: str, payload: dict) -> Optional[dict]:
    """Submit a fal audio job. Returns {request_id, status_url, response_url} or None.

    Uses the status_url/response_url fal RETURNS (authoritative); constructs a
    conventional fallback only if absent.
    """
    if not FAL_KEY:
        return None
    req = urllib.request.Request(
        f"{FAL_QUEUE}/{slug}", data=json.dumps(payload).encode(), headers=_headers())
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode()[:300]
        except Exception:
            body = ""
        print(f"[falaud] submit {slug} HTTP {e.code}: {body}", flush=True)
        return None
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        print(f"[falaud] submit {slug} failed: {type(e).__name__} {e}", flush=True)
        return None
    rid = data.get("request_id")
    if not rid:
        return None
    return {
        "request_id": rid,
        "status_url": data.get("status_url") or f"{FAL_QUEUE}/{slug}/requests/{rid}/status",
        "response_url": data.get("response_url") or f"{FAL_QUEUE}/{slug}/requests/{rid}",
    }


def poll(status_url: str, response_url: str) -> Optional[dict]:
    """Poll until COMPLETED, then return the result dict. None on failure/timeout."""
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
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode()[:400]
        except Exception:
            body = ""
        print(f"[falaud] result fetch HTTP {e.code}: {body}", flush=True)
        return None
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as e:
        print(f"[falaud] result fetch failed: {type(e).__name__} {e}", flush=True)
        return None


def _extract_audio_url(result: dict) -> Optional[str]:
    """Pull an audio URL out of any of the observed fal result shapes.

    Handles: audio_file.{url}, audio.{url}, audio_url, audios[0].{url|str}, and
    the mmaudio case where the audio rides inside the returned video (video.url).
    """
    if not isinstance(result, dict):
        return None

    def _url(v):
        if isinstance(v, dict) and v.get("url"):
            return v["url"]
        if isinstance(v, str) and v.startswith("http"):
            return v
        return None

    for key in ("audio_file", "audio", "output", "audio_url"):
        u = _url(result.get(key))
        if u:
            return u
    for key in ("audios", "audio_files"):
        arr = result.get(key)
        if isinstance(arr, list) and arr:
            u = _url(arr[0])
            if u:
                return u
    # mmaudio-v2 returns the source video re-muxed WITH the generated audio.
    u = _url(result.get("video"))
    if u:
        return u
    return None


def result_is_video(result: dict) -> bool:
    """True if the fal result is a video-with-audio (mmaudio) rather than a bare
    audio file. Callers muxing back onto a clip should treat this url as a video."""
    return isinstance(result, dict) and isinstance(result.get("video"), dict) \
        and bool(result["video"].get("url")) and not result.get("audio_file") \
        and not result.get("audio")


def _ext_for(url: str, content_type: str = "") -> str:
    ct = (content_type or "").lower()
    if "mpeg" in ct or "mp3" in ct:
        return ".mp3"
    if "wav" in ct:
        return ".wav"
    if "mp4" in ct or "video" in ct:
        return ".mp4"
    for e in (".wav", ".mp3", ".flac", ".ogg", ".m4a", ".mp4"):
        if url.lower().split("?")[0].endswith(e):
            return e
    return ".wav"


def generate_audio(model_key: str, prompt: str, output_path: Path,
                   duration: Optional[int] = None,
                   video_url: Optional[str] = None,
                   reference_audio_url: Optional[str] = None,
                   negative_prompt: Optional[str] = None,
                   tags: Optional[str] = None) -> Optional[dict]:
    """Submit -> poll -> download audio for the chosen model.

    Args:
        model_key: a key of AUDIO_MODELS.
        prompt: text prompt (music description, SFX description, or TTS text).
        output_path: desired base path; the saved file keeps the real extension.
        duration: seconds (music/sfx/v2a); clamped to the model's max. Ignored
            by models without a duration param (lyria2, tts).
        video_url: REQUIRED for v2a (mmaudio) — the silent clip to score.
        reference_audio_url: REQUIRED for minimax-music (style seed).
        negative_prompt: optional, suppress unwanted audio traits.
        tags: optional comma-separated tags (ace-step); auto-derived if omitted.

    Returns:
        {"path": Path, "ext": str, "slug": str, "kind": str,
         "is_video": bool, "content_type": str} or None on any failure.
        is_video True means the file is a video-with-audio (mmaudio) — mux it as
        a video, not an audio track.
    """
    m = AUDIO_MODELS.get(model_key)
    if not m:
        print(f"[falaud] unknown model {model_key}", flush=True)
        return None
    try:
        payload = _build_payload(m, prompt, duration, video_url,
                                 reference_audio_url, negative_prompt, tags)
    except ValueError as e:
        print(f"[falaud] {model_key} payload error: {e}", flush=True)
        return None

    job = submit(m["slug"], payload)
    if not job:
        print(f"[falaud] {model_key} ({m['slug']}) submit returned None", flush=True)
        return None
    result = poll(job["status_url"], job["response_url"])
    if not result:
        print(f"[falaud] {model_key} poll returned nothing req={job.get('request_id')}", flush=True)
        return None
    url = _extract_audio_url(result)
    if not url:
        print(f"[falaud] {model_key} no audio url in result: {str(result)[:200]}", flush=True)
        return None

    is_video = result_is_video(result)
    # try to read the content_type off the result node
    node = result.get("audio_file") or result.get("audio") or result.get("video") or {}
    ct = node.get("content_type", "") if isinstance(node, dict) else ""
    ext = _ext_for(url, ct)
    real_path = Path(output_path).with_suffix(ext)
    try:
        urllib.request.urlretrieve(url, str(real_path))
    except (urllib.error.URLError, OSError) as e:
        print(f"[falaud] {model_key} download failed: {type(e).__name__} {e}", flush=True)
        return None
    return {
        "path": real_path, "ext": ext, "slug": m["slug"], "kind": m["kind"],
        "is_video": is_video, "content_type": ct,
    }


# ---------------------------------------------------------------------------
# The "score my silent clip" one-click path.
# ---------------------------------------------------------------------------
def add_soundtrack_to_video(video_path: Path, prompt: str, output_path: Path,
                            *, model_key: str = DEFAULT_V2A_MODEL,
                            fal_video_url: Optional[str] = None,
                            duration: Optional[int] = None,
                            metadata: Optional[dict] = None) -> Optional[dict]:
    """One-click: generate a matched audio track for a FINISHED (silent) video
    and mux it in, returning a scored MP4.

    Built on generate_audio() (mmaudio-v2 by default) + compositor.mux_audio.
    It does NOT touch the render path — it consumes a video file that already
    exists and writes a NEW file.

    mmaudio needs the video reachable by a URL. Because our draft mp4s are local,
    the caller passes ``fal_video_url`` (a public/uploaded URL of the same clip);
    if that model needs a URL and none is given, this returns None with a clear
    log rather than guessing. For a music-bed model (stable_audio/lyria2/ace_step)
    no URL is needed — the prompt alone drives it and we lay the bed under the clip.

    Returns {"video": Path, "audio": Path, "model": str, "kind": str} or None.
    """
    from compositor import mux_audio, compose, probe_streams, CompositorError

    m = AUDIO_MODELS.get(model_key)
    if not m:
        print(f"[falaud] add_soundtrack: unknown model {model_key}", flush=True)
        return None

    vinfo = probe_streams(video_path)
    clip_len = vinfo.get("duration")

    audio_base = Path(output_path).with_name(Path(output_path).stem + "_track")
    gen = generate_audio(
        model_key, prompt, audio_base,
        duration=duration if duration is not None else (int(clip_len) if clip_len else None),
        video_url=fal_video_url,
    )
    if not gen:
        return None

    try:
        if gen["is_video"]:
            # mmaudio already returned a video WITH audio; that IS the scored
            # output. Just place it at output_path (re-mux to normalize container).
            import shutil
            final = Path(output_path).with_suffix(".mp4")
            shutil.copyfile(gen["path"], final)
            return {"video": final, "audio": gen["path"], "model": model_key, "kind": gen["kind"]}
        # otherwise lay the generated audio (music bed / sfx) under the clip.
        final = Path(output_path).with_suffix(".mp4")
        layer_type = "music" if m["kind"] == "music" else ("voice" if m["kind"] == "tts" else "sfx")
        compose(video_path,
                [{"type": layer_type, "path": str(gen["path"]),
                  "volume": None, "loop": m["kind"] == "music"}],
                final, metadata=metadata)
        return {"video": final, "audio": gen["path"], "model": model_key, "kind": gen["kind"]}
    except CompositorError as e:
        print(f"[falaud] add_soundtrack compose failed: {e}", flush=True)
        return None


if __name__ == "__main__":
    print(f"FAL_KEY set: {bool(FAL_KEY)}")
    for row in list_models():
        flags = []
        if row["needs_video"]:
            flags.append("needs-video")
        if row["needs_reference"]:
            flags.append("needs-ref")
        if row["self_hostable"]:
            flags.append("self-host")
        print(f"  {row['key']:14s} [{row['kind']:5s}] {row['label']:52s} "
              f"${row['cost_usd']}->{row['price_rtc']} RTC  {' '.join(flags)}")
