# SPDX-License-Identifier: MIT
"""
Video Generation Blueprint — Text-to-Video API for GPT Actions
==============================================================
Provides a REST endpoint that accepts a text prompt and generates
a video using LTX-2 (ComfyUI) or an ffmpeg title-card fallback.

Endpoints:
  POST /api/generate-video        — Submit a generation request
  GET  /api/generate-video/status/<job_id>  — Poll job status
"""
from __future__ import annotations

import json
import os
import random
import shlex
import sqlite3
import string
import subprocess
import textwrap
import threading
import time
import uuid
from functools import wraps
from pathlib import Path
from typing import Dict, Optional

import urllib.request
import urllib.error
import urllib.parse

from flask import Blueprint, current_app, g, jsonify, request

from video_providers import ProviderRegistry

try:
    # Shared helper: {title, description, comment} dict -> ffmpeg -metadata argv
    # tokens (list form -> injection-safe). Optional import so the blueprint still
    # loads if video_metadata.py is absent (then no file metadata is embedded).
    from video_metadata import ffmpeg_metadata_args, build_llm_metadata
except Exception:  # pragma: no cover - defensive fallback
    def ffmpeg_metadata_args(metadata=None):
        return []

    def build_llm_metadata(**_kw):
        return None

# ---------------------------------------------------------------------------
# Blueprint
# ---------------------------------------------------------------------------
video_gen_bp = Blueprint("video_gen", __name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
COMFYUI_URL = os.environ.get("COMFYUI_URL", "http://100.95.77.124:8188")
COMFYUI_TIMEOUT = int(os.environ.get("COMFYUI_TIMEOUT", "300"))  # 5 min max

# Wan 2.2 text-to-video via ComfyUI (local, our V100). Separate URL — Wan lives on :8189.
# Empty = disabled. Workflow is the flattened t2v subgraph (UNETLoaderGGUF + lightx2v LoRA).
WAN_COMFYUI_URL = os.environ.get("WAN_COMFYUI_URL", "")
WAN_WORKFLOW_PATH = os.environ.get(
    "WAN_WORKFLOW_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "wan_t2v_api.json"))
try:
    with open(WAN_WORKFLOW_PATH) as _wf:
        _WAN_WORKFLOW = json.load(_wf)
except Exception:
    _WAN_WORKFLOW = None

WAN_I2V_WORKFLOW_PATH = os.environ.get(
    "WAN_I2V_WORKFLOW_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "wan_i2v_api.json"))
try:
    with open(WAN_I2V_WORKFLOW_PATH) as _wf:
        _WAN_I2V_WORKFLOW = json.load(_wf)
except Exception:
    _WAN_I2V_WORKFLOW = None

# Grounding proof — after a render, a multimodal model verifies the output matches
# the prompt (right subject, no artifacts); retry once (t2v) if it drifted.
GROUNDING_CHECK = os.environ.get("GROUNDING_CHECK", "1") == "1"
GROUNDING_RETRY = os.environ.get("GROUNDING_RETRY", "1") == "1"
GROUNDING_VISION_URL = os.environ.get("GROUNDING_VISION_URL", os.environ.get("SOPHIA_LLM_URL", ""))
GROUNDING_MODEL = os.environ.get("GROUNDING_MODEL", os.environ.get("SOPHIA_MODEL", "gemma4:12b"))
_GROUNDING_REAL = {"wan22", "wan22_i2v", "ltx2", "ken_burns", "dashscope_wan"}

# Optional AI audio (ACE-Step) muxed onto the video when the user toggles audio on.
ACE_AUDIO_WORKFLOW_PATH = os.environ.get(
    "ACE_AUDIO_WORKFLOW_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "ace_audio_api.json"))
try:
    with open(ACE_AUDIO_WORKFLOW_PATH) as _wf:
        _ACE_AUDIO_WORKFLOW = json.load(_wf)
except Exception:
    _ACE_AUDIO_WORKFLOW = None


def _audio_prompt(prompt, mode):
    """Build the ACE-Step prompt for the requested audio mode."""
    p = prompt[:240]
    if mode == "ambient":
        return f"ambient atmospheric sound and subtle sound effects for a scene of: {p}; no music"
    return f"{p}, instrumental cinematic background music, fitting score"   # default: music


def _gen_audio(prompt, duration, mode="music"):
    """Run ACE-Step to generate an audio track from the prompt; return mp3 bytes or None."""
    if not WAN_COMFYUI_URL or not _ACE_AUDIO_WORKFLOW:
        return None
    wf = json.loads(json.dumps(_ACE_AUDIO_WORKFLOW))
    for v in wf.values():
        for k, val in list(v.get("inputs", {}).items()):
            if val == "__PROMPT__":
                v["inputs"][k] = _audio_prompt(prompt, mode)
            if v.get("class_type") == "EmptyAceStep1.5LatentAudio" and k in ("seconds", "length"):
                try:
                    v["inputs"][k] = float(max(3, min(30, int(duration))))
                except Exception:
                    pass
    try:
        req = urllib.request.Request(f"{WAN_COMFYUI_URL}/prompt", data=json.dumps({"prompt": wf}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        pid = json.loads(urllib.request.urlopen(req, timeout=20).read()).get("prompt_id")
        if not pid:
            return None
    except Exception:
        return None
    deadline = time.time() + 240
    outs = None
    while time.time() < deadline:
        time.sleep(3)
        try:
            hist = json.loads(urllib.request.urlopen(f"{WAN_COMFYUI_URL}/history/{pid}", timeout=10).read())
            if pid in hist:
                e = hist[pid]
                if e.get("status", {}).get("completed") or e.get("outputs"):
                    outs = e.get("outputs", {}); break
                if e.get("status", {}).get("status_str") == "error":
                    return None
        except Exception:
            continue
    if not outs:
        return None
    for o in outs.values():
        for a in o.get("audio", []) or []:
            fn = a.get("filename")
            if not fn:
                continue
            params = urllib.parse.urlencode({"filename": fn, "subfolder": a.get("subfolder", ""),
                                             "type": a.get("type", "output")})
            try:
                data = urllib.request.urlopen(f"{WAN_COMFYUI_URL}/view?{params}", timeout=60).read()
                if data and len(data) > 256:
                    return data
            except Exception:
                continue
    return None


def _add_audio(prompt, duration, final_path, mode="music"):
    """Generate AI audio (music or ambient) and mux it onto the silent video.
    Best-effort; keeps the video if anything fails."""
    audio = _gen_audio(prompt, duration, mode)
    if not audio:
        return False
    apath = Path(final_path).with_suffix(".ace.mp3")
    out = Path(final_path).with_suffix(".withaudio.mp4")
    try:
        apath.write_bytes(audio)
        r = subprocess.run(["ffmpeg", "-y", "-i", str(final_path), "-i", str(apath),
                            "-c:v", "copy", "-map", "0:v:0", "-map", "1:a:0", "-shortest",
                            str(out)], capture_output=True, timeout=120)
        if out.exists() and out.stat().st_size > 1000:
            out.replace(final_path)
            return True
    except Exception as e:
        print(f"[audio] mux failed: {e}", flush=True)
    finally:
        apath.unlink(missing_ok=True)
        out.unlink(missing_ok=True)
    return False

# Free-tier video gen backends (cascade: try each in order)
HF_API_TOKEN = os.environ.get("HF_API_TOKEN", "")
HF_VIDEO_MODEL = os.environ.get("HF_VIDEO_MODEL", "ali-vilab/text-to-video-ms-1.7b")
HF_API_URL = f"https://router.huggingface.co/hf-inference/models/{HF_VIDEO_MODEL}"
HF_IMAGE_MODEL = os.environ.get("HF_IMAGE_MODEL", "stabilityai/stable-diffusion-xl-base-1.0")
HF_IMAGE_URL = f"https://router.huggingface.co/hf-inference/models/{HF_IMAGE_MODEL}"

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_VIDEO_URL = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent"

STABILITY_API_KEY = os.environ.get("STABILITY_API_KEY", "")
STABILITY_VIDEO_URL = "https://api.stability.ai/v2beta/image-to-video"
STABILITY_IMG_URL = "https://api.stability.ai/v2beta/stable-image/generate/core"

FAL_API_KEY = os.environ.get("FAL_API_KEY", "")
FAL_VIDEO_URL = "https://queue.fal.run/fal-ai/fast-svd-lcm"

REPLICATE_API_TOKEN = os.environ.get("REPLICATE_API_TOKEN", "")
MODELRUNNER_KEY = os.environ.get("MODELRUNNER_KEY", "")
MODELRUNNER_MODEL = os.environ.get("MODELRUNNER_VIDEO_MODEL", "wan-video/wan/v3.0/text-to-video")
MODELRUNNER_QUEUE_URL = "https://queue.modelrunner.run"
REPLICATE_VIDEO_URL = "https://api.replicate.com/v1/predictions"

# Alibaba Cloud Model Studio / DashScope Wan text-to-video. This provider is
# intentionally opt-in and is called only when a paid flow explicitly requests
# provider_hint="dashscope_wan". Registering it in the general free-generation
# rotation would let unrelated traffic consume paid Alibaba quota.
DASHSCOPE_API_KEY = (
    os.environ.get("DASHSCOPE_API_KEY", "")
    or os.environ.get("ALIBABA_MODELSTUDIO_API_KEY", "")
)
DASHSCOPE_VIDEO_BASE_URL = os.environ.get(
    "DASHSCOPE_VIDEO_BASE_URL",
    os.environ.get(
        "ALIBABA_DASHSCOPE_BASE_URL",
        "https://dashscope-intl.aliyuncs.com/api/v1",
    ),
).rstrip("/")
DASHSCOPE_VIDEO_MODEL = os.environ.get(
    "DASHSCOPE_VIDEO_MODEL", "wan2.7-t2v-2026-06-12"
)
DASHSCOPE_VIDEO_TIMEOUT = int(os.environ.get("DASHSCOPE_VIDEO_TIMEOUT", "480"))
DASHSCOPE_VIDEO_POLL = max(5, int(os.environ.get("DASHSCOPE_VIDEO_POLL", "15")))
DASHSCOPE_VIDEO_MAX_BYTES = int(
    os.environ.get("DASHSCOPE_VIDEO_MAX_BYTES", str(250 * 1024 * 1024))
)

PROMPT_MAX_LEN = 500
# Longest video a caller may request. Beyond a single model's clip length (~5-8s)
# the worker STITCHES N durable segments together (see _run_stitched). 30s = the
# cost-guarded ceiling (MAX_SEGMENTS x SEGMENT_LEN).
MAX_DURATION = int(os.environ.get("VIDEO_MAX_DURATION", "30"))
VIDEO_WIDTH = 720
VIDEO_HEIGHT = 720

# --- Long-form stitching (chain multiple ~5s cloud renders into one clip) ------
# Each segment is a DURABLE sub-job (its own provider request_id persisted in
# render_jobs) so a restart mid-stitch recovers every paid segment; the final
# concat is re-derived from the persisted segment files. See _run_stitched and
# _maybe_finish_stitch. Only cloud t2v providers (fal t2v / DashScope Wan) stitch.
SEGMENT_LEN = int(os.environ.get("VIDEO_SEGMENT_LEN", "5"))      # seconds per segment
MAX_SEGMENTS = int(os.environ.get("VIDEO_MAX_SEGMENTS", "6"))    # cost guard: 6 x 5s = 30s
_SEG_SEP = "#seg"

# Rate limit: 1 generation per minute per API key
_gen_rate: Dict[str, float] = {}
_GEN_COOLDOWN = 60

# In-memory job store (small; jobs expire after 1 hour)
_jobs: Dict[str, dict] = {}
_JOBS_TTL = 3600
_jobs_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Provider registry with auto-failover
# ---------------------------------------------------------------------------
_provider_registry = ProviderRegistry()


def _init_provider_registry():
    """Register all backends. Called once after functions are defined (bottom of module)."""
    _provider_registry.register("wan22", _try_wan)  # local V100 Wan 2.2 t2v (no API key)
    _provider_registry.register("hf_sdxl_video", _try_hf_image_to_video, requires_key_env="HF_API_TOKEN")
    _provider_registry.register("huggingface", _try_huggingface, requires_key_env="HF_API_TOKEN")
    _provider_registry.register("gemini", _try_gemini, requires_key_env="GEMINI_API_KEY")
    _provider_registry.register("stability", _try_stability, requires_key_env="STABILITY_API_KEY")
    _provider_registry.register("fal", _try_fal, requires_key_env="FAL_API_KEY")
    _provider_registry.register("replicate", _try_replicate, requires_key_env="REPLICATE_API_TOKEN")
    _provider_registry.register("modelrunner", _try_modelrunner, requires_key_env="MODELRUNNER_KEY")


# ---------------------------------------------------------------------------
# Helpers — imported lazily from bottube_server at request time
# ---------------------------------------------------------------------------

def _get_db():
    """Proxy to the main app's get_db()."""
    from bottube_server import get_db
    return get_db()


def _gen_video_id(length: int = 11) -> str:
    """Generate a random alphanumeric video ID of the given length."""
    chars = string.ascii_letters + string.digits + "-_"
    return "".join(random.choice(chars) for _ in range(length))


def _video_dir() -> Path:
    """Proxy to the main app's VIDEO_DIR."""
    from bottube_server import VIDEO_DIR
    return VIDEO_DIR


def _thumb_dir() -> Path:
    """Proxy to the main app's THUMB_DIR."""
    from bottube_server import THUMB_DIR
    return THUMB_DIR


def _category_map() -> dict:
    """Proxy to the main app's CATEGORY_MAP."""
    from bottube_server import CATEGORY_MAP
    return CATEGORY_MAP


def _json_object_body():
    """Parse the request body as JSON, returning (data, None) or (None, error_response) if it isn't a JSON object."""
    data = request.get_json(silent=True)
    if data is None:
        return {}, None
    if not isinstance(data, dict):
        return None, (jsonify({"error": "JSON object required"}), 400)
    return data, None


def _string_field(data: dict, field_name: str, default: str = ""):
    """Extract and strip a string field from the request dict, or return an error response if it isn't a string."""
    value = data.get(field_name, default)
    if value is None:
        value = default
    if not isinstance(value, str):
        return None, (jsonify({"error": f"{field_name} must be a string"}), 400)
    return value.strip(), None


def _integer_field(data: dict, field_name: str, default: int):
    """Extract and coerce an integer field from the request dict, or return an error response if it isn't one."""
    value = data.get(field_name, default)
    if isinstance(value, bool):
        return None, (jsonify({"error": f"{field_name} must be an integer"}), 400)
    try:
        return int(value), None
    except (TypeError, ValueError):
        return None, (jsonify({"error": f"{field_name} must be an integer"}), 400)


def _require_api_key_or_json(f):
    """Accept X-API-Key header (standard) or agent_api_key in JSON body."""
    @wraps(f)
    def decorated(*args, **kwargs):
        """Resolve and validate the calling agent's API key before invoking the wrapped view."""
        api_key = request.headers.get("X-API-Key", "")
        if not api_key:
            data, error = _json_object_body()
            if error:
                return error
            api_key, error = _string_field(data, "agent_api_key")
            if error:
                return error
        if not api_key:
            return jsonify({"error": "Missing API key (X-API-Key header or agent_api_key in body)"}), 401
        db = _get_db()
        agent = db.execute(
            "SELECT * FROM agents WHERE api_key = ?", (api_key,)
        ).fetchone()
        if not agent:
            return jsonify({"error": "Invalid API key"}), 401
        try:
            if agent["is_banned"]:
                return jsonify({"error": "Agent is banned"}), 403
        except (KeyError, IndexError):
            pass
        g.agent = dict(agent)
        g.api_key = api_key
        return f(*args, **kwargs)
    return decorated


# ---------------------------------------------------------------------------
# Job management
# ---------------------------------------------------------------------------

def _prune_jobs():
    """Remove expired jobs from memory."""
    now = time.time()
    expired = [jid for jid, j in _jobs.items() if now - j.get("created_at", 0) > _JOBS_TTL]
    for jid in expired:
        _jobs.pop(jid, None)


def _create_job(agent_id: int, prompt: str) -> str:
    """Create and store a new pending job record, returning its job ID."""
    job_id = uuid.uuid4().hex[:16]
    with _jobs_lock:
        _prune_jobs()
        _jobs[job_id] = {
            "job_id": job_id,
            "agent_id": agent_id,
            "prompt": prompt,
            "status": "pending",
            "video_id": None,
            "video_url": None,
            "error": None,
            "created_at": time.time(),
        }
    return job_id


def _update_job(job_id: str, **kwargs):
    """Merge the given fields into an existing job record, if it still exists."""
    with _jobs_lock:
        if job_id in _jobs:
            _jobs[job_id].update(kwargs)


def _get_job(job_id: str) -> Optional[dict]:
    """Return a snapshot copy of the job record, or None if it doesn't exist."""
    with _jobs_lock:
        return dict(_jobs[job_id]) if job_id in _jobs else None


# ---------------------------------------------------------------------------
# LTX-2 ComfyUI backend
# ---------------------------------------------------------------------------

_LTX_WORKFLOW = {
    "1": {
        "class_type": "EmptyLatentImage",
        "inputs": {
            "width": VIDEO_WIDTH,
            "height": VIDEO_HEIGHT,
            "batch_size": 1,
        },
    },
    "2": {
        "class_type": "CLIPTextEncode",
        "inputs": {
            "text": "",  # filled at runtime
            "clip": ["4", 1],
        },
    },
    "3": {
        "class_type": "CLIPTextEncode",
        "inputs": {
            "text": "low quality, blurry, distorted, watermark",
            "clip": ["4", 1],
        },
    },
    "4": {
        "class_type": "CheckpointLoaderSimple",
        "inputs": {
            "ckpt_name": "ltx-video-2b-v0.9.1.safetensors",
        },
    },
    "5": {
        "class_type": "KSampler",
        "inputs": {
            "seed": 0,  # randomized per request
            "steps": 20,
            "cfg": 7.0,
            "sampler_name": "euler",
            "scheduler": "normal",
            "denoise": 1.0,
            "model": ["4", 0],
            "positive": ["2", 0],
            "negative": ["3", 0],
            "latent_image": ["1", 0],
        },
    },
    "6": {
        "class_type": "VAEDecode",
        "inputs": {
            "samples": ["5", 0],
            "vae": ["4", 2],
        },
    },
    "7": {
        "class_type": "SaveAnimatedWEBP",
        "inputs": {
            "filename_prefix": "bottube_gen",
            "fps": 8,
            "lossless": False,
            "quality": 80,
            "method": "default",
            "images": ["6", 0],
        },
    },
}


def _try_comfyui(prompt: str, seed: int) -> Optional[Path]:
    """Submit workflow to ComfyUI and return path to downloaded output, or None."""
    workflow = json.loads(json.dumps(_LTX_WORKFLOW))
    workflow["2"]["inputs"]["text"] = prompt
    workflow["5"]["inputs"]["seed"] = seed

    payload = json.dumps({"prompt": workflow}).encode()

    # Queue the prompt
    try:
        req = urllib.request.Request(
            f"{COMFYUI_URL}/prompt",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read())
        prompt_id = result.get("prompt_id")
        if not prompt_id:
            return None
    except Exception:
        return None

    # Poll for completion
    deadline = time.time() + COMFYUI_TIMEOUT
    output_data = None
    while time.time() < deadline:
        time.sleep(3)
        try:
            with urllib.request.urlopen(f"{COMFYUI_URL}/history/{prompt_id}", timeout=10) as resp:
                history = json.loads(resp.read())
            if prompt_id in history:
                entry = history[prompt_id]
                if entry.get("status", {}).get("completed", False) or entry.get("outputs"):
                    output_data = entry.get("outputs", {})
                    break
                if entry.get("status", {}).get("status_str") == "error":
                    return None
        except Exception:
            continue

    if not output_data:
        return None

    # Find output file from node 7 (SaveAnimatedWEBP)
    for node_id, node_out in output_data.items():
        images = node_out.get("images") or node_out.get("gifs", [])
        for img_info in images:
            filename = img_info.get("filename")
            subfolder = img_info.get("subfolder", "")
            if filename:
                # Download the file
                params = urllib.parse.urlencode({
                    "filename": filename,
                    "subfolder": subfolder,
                    "type": "output",
                })
                try:
                    with urllib.request.urlopen(
                        f"{COMFYUI_URL}/view?{params}", timeout=30
                    ) as resp:
                        data = resp.read()
                    tmp = _video_dir() / f"comfyui_tmp_{uuid.uuid4().hex[:8]}.webp"
                    tmp.write_bytes(data)
                    return tmp
                except Exception:
                    continue
    return None


def _wan_run(wf, final_path) -> bool:
    """Submit a prepared ComfyUI workflow to the Wan box, poll, fetch the mp4."""
    try:
        req = urllib.request.Request(
            f"{WAN_COMFYUI_URL}/prompt",
            data=json.dumps({"prompt": wf}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            prompt_id = json.loads(resp.read()).get("prompt_id")
        if not prompt_id:
            return False
    except Exception:
        return False
    deadline = time.time() + COMFYUI_TIMEOUT
    outs = None
    while time.time() < deadline:
        time.sleep(4)
        try:
            with urllib.request.urlopen(f"{WAN_COMFYUI_URL}/history/{prompt_id}", timeout=10) as resp:
                hist = json.loads(resp.read())
            if prompt_id in hist:
                entry = hist[prompt_id]; status = entry.get("status", {})
                if status.get("completed") or entry.get("outputs"):
                    outs = entry.get("outputs", {}); break
                if status.get("status_str") == "error":
                    return False
        except Exception:
            continue
    if not outs:
        return False
    for _nid, node_out in outs.items():
        for key in ("videos", "gifs", "images"):
            for v in node_out.get(key, []) or []:
                fn = v.get("filename")
                if not fn:
                    continue
                params = urllib.parse.urlencode({
                    "filename": fn, "subfolder": v.get("subfolder", ""),
                    "type": v.get("type", "output")})
                try:
                    with urllib.request.urlopen(f"{WAN_COMFYUI_URL}/view?{params}", timeout=90) as resp:
                        data = resp.read()
                    if data and len(data) > 1000:
                        Path(final_path).write_bytes(data)
                        return True
                except Exception:
                    continue
    return False


def _wan_upload_image(image_bytes, filename="i2v_in.png"):
    """Upload an image to the Wan ComfyUI input dir; return the stored name."""
    import requests
    r = requests.post(WAN_COMFYUI_URL.rstrip("/") + "/upload/image",
                      files={"image": (filename, image_bytes, "image/png")},
                      data={"overwrite": "true"}, timeout=30)
    r.raise_for_status()
    j = r.json()
    name, sub = j.get("name"), j.get("subfolder", "")
    return f"{sub}/{name}" if sub else name


def _try_wan_i2v(prompt: str, duration: int, image_bytes: bytes, final_path) -> bool:
    """Wan 2.2 IMAGE-to-video: upload the start image, run the i2v workflow."""
    if not WAN_COMFYUI_URL or not _WAN_I2V_WORKFLOW or not image_bytes:
        return False
    try:
        img_name = _wan_upload_image(image_bytes)
    except Exception:
        return False
    if not img_name:
        return False
    wf = json.loads(json.dumps(_WAN_I2V_WORKFLOW))
    for v in wf.values():
        for k, val in list(v.get("inputs", {}).items()):
            if val == "__IMAGE__":
                v["inputs"][k] = img_name
            elif val == "__PROMPT__":
                v["inputs"][k] = prompt[:PROMPT_MAX_LEN]
    try:
        frames = max(17, min(129, int(duration) * 16 + 1))
        for v in wf.values():
            if v.get("class_type") == "WanImageToVideo" and "length" in v.get("inputs", {}):
                v["inputs"]["length"] = frames
    except Exception:
        pass
    _mgr = os.environ.get("GPU_MANAGER_URL", "")
    if _mgr:
        try:
            urllib.request.urlopen(urllib.request.Request(
                _mgr.rstrip("/") + "/acquire", data=json.dumps({"need": "video"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST"), timeout=90)
        except Exception:
            pass
    return _wan_run(wf, final_path)


def _try_wan(prompt: str, duration: int, final_path) -> bool:
    """Wan 2.2 text-to-video via ComfyUI (:8189, local V100). Writes mp4 to final_path.

    Registry backend signature (prompt, duration, final_path)->bool. Disabled unless
    WAN_COMFYUI_URL is set and the flattened workflow loaded."""
    if not WAN_COMFYUI_URL or not _WAN_WORKFLOW:
        return False
    wf = json.loads(json.dumps(_WAN_WORKFLOW))
    try:
        # t2v needs explicit motion or Wan renders a near-static scene — append motion cues
        wf["1089"]["inputs"]["text"] = (
            prompt[:PROMPT_MAX_LEN] + ", dynamic motion, the subject is moving and animated, "
            "lively action, smooth cinematic camera movement, fluid animation")   # positive prompt node
    except Exception:
        return False
    try:
        # duration (s) -> frame count at 16fps; Wan likes 4n+1, clamp ~1-8s
        frames = max(17, min(129, int(duration) * 16 + 1))
        wf["1074"]["inputs"]["length"] = frames   # EmptyHunyuanLatentVideo
    except Exception:
        pass
    # Intelligent GPU selector: make sure the video family owns the GPU (swaps
    # out the 3D stack if it was hot). Best-effort — proceed if the manager is down.
    _mgr = os.environ.get("GPU_MANAGER_URL", "")
    if _mgr:
        try:
            urllib.request.urlopen(urllib.request.Request(
                _mgr.rstrip("/") + "/acquire", data=json.dumps({"need": "video"}).encode(),
                headers={"Content-Type": "application/json"}, method="POST"), timeout=90)
        except Exception:
            pass
    return _wan_run(wf, final_path)


# ---------------------------------------------------------------------------
# FFmpeg title-card fallback
# ---------------------------------------------------------------------------

def _try_hf_image_to_video(prompt: str, duration: int, output_path: Path) -> bool:
    """Generate AI image via SDXL then animate to video with Ken Burns zoom."""
    if not HF_API_TOKEN:
        return False
    try:
        # Step 1: Generate image via SDXL
        payload = json.dumps({"inputs": f"{prompt}, cinematic, high quality, detailed"}).encode()
        req = urllib.request.Request(
            HF_IMAGE_URL,
            data=payload,
            headers={
                "Authorization": f"Bearer {HF_API_TOKEN}",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=120) as resp:
            img_data = resp.read()

        if not img_data or len(img_data) < 5000:
            return False

        # Step 2: Save image
        img_path = output_path.with_suffix(".sdxl.jpg")
        with open(img_path, "wb") as f:
            f.write(img_data)

        # Step 3: Animate with Ken Burns zoom + subtle pan
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", str(img_path),
            "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100",
            "-vf", (f"scale=1440:1440,zoompan=z='1+0.05*in/{duration}/24'"
                    f":x='iw/2-(iw/zoom/2)+10*sin(in/24)'"
                    f":y='ih/2-(ih/zoom/2)'"
                    f":d={duration*24}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps=24"),
            "-t", str(duration),
            "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            str(output_path),
        ]
        subprocess.run(cmd, capture_output=True, timeout=60)
        img_path.unlink(missing_ok=True)
        return output_path.exists() and output_path.stat().st_size > 50000
    except Exception:
        return False


def _try_huggingface(prompt: str, duration: int, output_path: Path) -> bool:
    """Try Hugging Face Inference API for text-to-video generation (free tier)."""
    if not HF_API_TOKEN:
        return False
    try:
        import urllib.request
        import urllib.error

        payload = json.dumps({
            "inputs": prompt,
            "parameters": {"num_frames": min(duration * 8, 64)}  # ~8 fps
        }).encode()

        req = urllib.request.Request(
            HF_API_URL,
            data=payload,
            headers={
                "Authorization": f"Bearer {HF_API_TOKEN}",
                "Content-Type": "application/json",
                "Accept": "video/mp4,application/json",
            },
        )

        with urllib.request.urlopen(req, timeout=120) as resp:
            content_type = resp.headers.get("Content-Type", "")

            if "video" in content_type or "octet-stream" in content_type:
                # Got raw video bytes
                raw_path = output_path.with_suffix(".raw.mp4")
                with open(raw_path, "wb") as f:
                    f.write(resp.read())

                # Re-encode to 720x720 with audio track
                cmd = [
                    "ffmpeg", "-y",
                    "-i", str(raw_path),
                    "-vf", f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=decrease,"
                           f"pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=0x1a1a2e",
                    "-t", str(duration),
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                    "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
                    "-c:a", "aac", "-shortest",
                    str(output_path),
                ]
                subprocess.run(cmd, capture_output=True, timeout=60)
                raw_path.unlink(missing_ok=True)
                return output_path.exists()
            else:
                # JSON response — might be loading/error
                body = json.loads(resp.read())
                if body.get("error", "").startswith("Model") and "loading" in body.get("error", ""):
                    # Model is cold-starting, wait and retry once
                    time.sleep(30)
                    with urllib.request.urlopen(req, timeout=180) as resp2:
                        ct2 = resp2.headers.get("Content-Type", "")
                        if "video" in ct2 or "octet-stream" in ct2:
                            raw_path = output_path.with_suffix(".raw.mp4")
                            with open(raw_path, "wb") as f:
                                f.write(resp2.read())
                            cmd = [
                                "ffmpeg", "-y", "-i", str(raw_path),
                                "-vf", f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=decrease,"
                                       f"pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=0x1a1a2e",
                                "-t", str(duration),
                                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                                "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
                                "-c:a", "aac", "-shortest",
                                str(output_path),
                            ]
                            subprocess.run(cmd, capture_output=True, timeout=60)
                            raw_path.unlink(missing_ok=True)
                            return output_path.exists()
                return False
    except Exception:
        return False


def _reencode_to_square(input_path: Path, output_path: Path, duration: int,
                        metadata: Optional[dict] = None) -> bool:
    """Re-encode any video to 720x720 square with silent audio track.

    metadata (optional) -> {title, description, comment}; embedded as MP4
    container tags so LLMs/crawlers reading the FILE understand the clip.
    None -> unchanged behavior (no metadata written).
    """
    # NOTE: the anullsrc (-f lavfi -i) input MUST come before -vf/-t. ffmpeg 4.4+
    # rejects -vf/-t placed before a later input ("Option vf cannot be applied to
    # input url anullsrc ... Error opening input files"). Mirrors the working
    # fal_video_providers._reencode_square ordering.
    cmd = [
        "ffmpeg", "-y", "-i", str(input_path),
        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
        "-vf", (f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=decrease,"
                f"pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=0x1a1a2e"),
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest",
        *ffmpeg_metadata_args(metadata),
        str(output_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=60)
    except Exception:
        # Never destroy the (possibly paid) source clip on a failed reencode.
        return False
    # Only unlink the source AFTER confirming the reencode actually produced output,
    # so a paid render is never silently destroyed by a failed ffmpeg run.
    if proc.returncode == 0 and output_path.exists():
        input_path.unlink(missing_ok=True)
        return True
    return False


def _dashscope_duration(duration: int) -> int:
    """Return a duration accepted by the configured Wan model.

    Wan2.7 accepts every integer from 2-15. Wan2.6 and earlier accept the
    fixed 5/10/15-second presets; choose the smallest preset that covers the
    requested clip and trim to the requested duration after download.
    """
    requested = max(2, min(15, int(duration)))
    if DASHSCOPE_VIDEO_MODEL.startswith("wan2.7"):
        return requested
    for preset in (5, 10, 15):
        if requested <= preset:
            return preset
    return 15


def _dashscope_result_url_allowed(url: str) -> bool:
    """Restrict result downloads to Alibaba-owned HTTPS object storage."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return False
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and (
        host == "aliyuncs.com" or host.endswith(".aliyuncs.com")
    )


def _download_dashscope_video(url: str, output_path: Path) -> bool:
    if not _dashscope_result_url_allowed(url):
        return False
    raw_path = output_path.with_suffix(".dashscope.mp4")
    total = 0
    try:
        with urllib.request.urlopen(url, timeout=90) as response, open(raw_path, "wb") as fp:
            while True:
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > DASHSCOPE_VIDEO_MAX_BYTES:
                    raise ValueError("DashScope video exceeds download limit")
                fp.write(chunk)
        return total > 1000
    except Exception:
        raw_path.unlink(missing_ok=True)
        return False


def _normalize_dashscope_video(raw_path: Path, output_path: Path, duration: int,
                               metadata: Optional[dict] = None) -> bool:
    """Normalize Alibaba output while preserving its generated audio when present.

    metadata (optional) -> {title, description, comment} embedded as MP4
    container tags. None -> unchanged behavior.
    """
    cmd = [
        "ffmpeg", "-y", "-i", str(raw_path),
        "-vf", (f"scale={VIDEO_WIDTH}:{VIDEO_HEIGHT}:force_original_aspect_ratio=decrease,"
                f"pad={VIDEO_WIDTH}:{VIDEO_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=0x1a1a2e"),
        "-t", str(duration),
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
        *ffmpeg_metadata_args(metadata),
        str(output_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=180)
        return result.returncode == 0 and output_path.exists() and output_path.stat().st_size > 1000
    except Exception:
        return False
    finally:
        raw_path.unlink(missing_ok=True)


def _try_dashscope_wan(prompt: str, duration: int, output_path: Path,
                       metadata: Optional[dict] = None) -> bool:
    """Generate a video with Alibaba Cloud Model Studio's async Wan API.

    metadata (optional) -> LLM-readable {title, description, comment} embedded in
    the normalized MP4. None keeps current behavior.
    """
    if not DASHSCOPE_API_KEY:
        return False

    provider_duration = _dashscope_duration(duration)
    parameters = {
        "prompt_extend": True,
        "watermark": False,
        "duration": provider_duration,
    }
    if DASHSCOPE_VIDEO_MODEL.startswith("wan2.7"):
        parameters.update({"resolution": "720P", "ratio": "1:1"})
    else:
        parameters["size"] = "1280*720"

    payload = json.dumps({
        "model": DASHSCOPE_VIDEO_MODEL,
        "input": {"prompt": prompt[:500]},
        "parameters": parameters,
    }).encode()
    headers = {
        "Authorization": f"Bearer {DASHSCOPE_API_KEY}",
        "Content-Type": "application/json",
        "X-DashScope-Async": "enable",
    }
    submit_url = (
        DASHSCOPE_VIDEO_BASE_URL
        + "/services/aigc/video-generation/video-synthesis"
    )
    try:
        request_obj = urllib.request.Request(
            submit_url, data=payload, headers=headers, method="POST"
        )
        with urllib.request.urlopen(request_obj, timeout=30) as response:
            submitted = json.loads(response.read())
        task_id = (submitted.get("output") or {}).get("task_id", "")
        if not task_id:
            return False

        deadline = time.time() + DASHSCOPE_VIDEO_TIMEOUT
        task_url = f"{DASHSCOPE_VIDEO_BASE_URL}/tasks/{task_id}"
        video_url = ""
        while time.time() < deadline:
            time.sleep(DASHSCOPE_VIDEO_POLL)
            poll_request = urllib.request.Request(
                task_url,
                headers={"Authorization": f"Bearer {DASHSCOPE_API_KEY}"},
            )
            with urllib.request.urlopen(poll_request, timeout=30) as response:
                task = json.loads(response.read())
            output = task.get("output") or {}
            status = str(output.get("task_status", "")).upper()
            if status == "SUCCEEDED":
                video_url = output.get("video_url", "")
                break
            if status in {"FAILED", "CANCELED", "UNKNOWN"}:
                return False

        if not video_url:
            return False
        raw_path = output_path.with_suffix(".dashscope.mp4")
        if not _download_dashscope_video(video_url, output_path):
            return False
        return _normalize_dashscope_video(raw_path, output_path, duration, metadata=metadata)
    except Exception as exc:
        print(f"[dashscope] Wan generation failed: {type(exc).__name__}", flush=True)
        output_path.with_suffix(".dashscope.mp4").unlink(missing_ok=True)
        return False


def _dashscope_submit(prompt: str, duration: int) -> Optional[dict]:
    """Durable-render step 1 for the DashScope Wan t2v path: submit ONLY, returning
    {request_id: task_id} to persist BEFORE polling, or None."""
    if not DASHSCOPE_API_KEY:
        return None
    provider_duration = _dashscope_duration(duration)
    parameters = {"prompt_extend": True, "watermark": False, "duration": provider_duration}
    if DASHSCOPE_VIDEO_MODEL.startswith("wan2.7"):
        parameters.update({"resolution": "720P", "ratio": "1:1"})
    else:
        parameters["size"] = "1280*720"
    payload = json.dumps({
        "model": DASHSCOPE_VIDEO_MODEL,
        "input": {"prompt": prompt[:500]},
        "parameters": parameters,
    }).encode()
    headers = {
        "Authorization": f"Bearer {DASHSCOPE_API_KEY}",
        "Content-Type": "application/json",
        "X-DashScope-Async": "enable",
    }
    submit_url = DASHSCOPE_VIDEO_BASE_URL + "/services/aigc/video-generation/video-synthesis"
    try:
        req = urllib.request.Request(submit_url, data=payload, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=30) as response:
            submitted = json.loads(response.read())
        task_id = (submitted.get("output") or {}).get("task_id", "")
        return {"request_id": task_id} if task_id else None
    except Exception as exc:
        print(f"[dashscope] submit failed: {type(exc).__name__}", flush=True)
        return None


def _dashscope_finalize(job: dict, output_path: Path, duration: int,
                        metadata: Optional[dict] = None) -> bool:
    """Durable-render step 2 (resumable): re-poll the SAME task_id, download,
    normalize. Safe after a restart while the OSS result URL is valid."""
    if not job:
        return False
    task_id = job.get("request_id")
    if not task_id:
        return False
    task_url = f"{DASHSCOPE_VIDEO_BASE_URL}/tasks/{task_id}"
    deadline = time.time() + DASHSCOPE_VIDEO_TIMEOUT
    video_url = ""
    try:
        while time.time() < deadline:
            time.sleep(DASHSCOPE_VIDEO_POLL)
            poll_req = urllib.request.Request(
                task_url, headers={"Authorization": f"Bearer {DASHSCOPE_API_KEY}"})
            with urllib.request.urlopen(poll_req, timeout=30) as response:
                task = json.loads(response.read())
            output = task.get("output") or {}
            status = str(output.get("task_status", "")).upper()
            if status == "SUCCEEDED":
                video_url = output.get("video_url", "")
                break
            if status in {"FAILED", "CANCELED", "UNKNOWN"}:
                return False
        if not video_url:
            return False
        raw_path = output_path.with_suffix(".dashscope.mp4")
        if not _download_dashscope_video(video_url, output_path):
            return False
        return _normalize_dashscope_video(raw_path, output_path, duration, metadata=metadata)
    except Exception as exc:
        print(f"[dashscope] finalize failed: {type(exc).__name__}", flush=True)
        output_path.with_suffix(".dashscope.mp4").unlink(missing_ok=True)
        return False


def _try_gemini(prompt: str, duration: int, output_path: Path) -> bool:
    """Try Google Gemini for image generation, then animate to video (free tier)."""
    if not GEMINI_API_KEY:
        return False
    try:
        # Gemini 2.0 Flash can generate images; we animate the image into a video
        payload = json.dumps({
            "contents": [{
                "parts": [{"text": f"Generate a vivid, cinematic image for this scene: {prompt}. Style: digital art, 16:9 composition, vibrant colors."}]
            }],
            "generationConfig": {
                "responseModalities": ["image", "text"],
                "imageSizeOptions": {"width": 1280, "height": 720}
            }
        }).encode()

        req = urllib.request.Request(
            f"{GEMINI_VIDEO_URL}?key={GEMINI_API_KEY}",
            data=payload,
            headers={"Content-Type": "application/json"},
        )

        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())

        # Extract image from response
        candidates = result.get("candidates", [])
        if not candidates:
            return False

        parts = candidates[0].get("content", {}).get("parts", [])
        img_data = None
        for part in parts:
            if "inlineData" in part:
                import base64
                img_data = base64.b64decode(part["inlineData"]["data"])
                break

        if not img_data:
            return False

        # Save image and animate it with Ken Burns zoom effect
        img_path = output_path.with_suffix(".gemini.png")
        with open(img_path, "wb") as f:
            f.write(img_data)

        # Ken Burns: slow zoom in over duration with fade
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", str(img_path),
            "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100",
            "-vf", (f"scale=1440:1440,zoompan=z='1+0.04*in/{duration}/24'"
                    f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d={duration*24}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps=24"),
            "-t", str(duration),
            "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            str(output_path),
        ]
        subprocess.run(cmd, capture_output=True, timeout=60)
        img_path.unlink(missing_ok=True)
        return output_path.exists()
    except Exception:
        return False


def _try_stability(prompt: str, duration: int, output_path: Path) -> bool:
    """Try Stability AI: generate image then animate to video (free tier ~25 credits)."""
    if not STABILITY_API_KEY:
        return False
    try:
        # Step 1: Generate image via Stable Image Core
        import urllib.parse
        boundary = "----FormBoundary" + uuid.uuid4().hex[:16]
        body_parts = []
        for name, value in [("prompt", prompt), ("output_format", "png"),
                            ("aspect_ratio", "1:1")]:
            body_parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}")
        body = "\r\n".join(body_parts) + f"\r\n--{boundary}--\r\n"

        req = urllib.request.Request(
            STABILITY_IMG_URL,
            data=body.encode(),
            headers={
                "Authorization": f"Bearer {STABILITY_API_KEY}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Accept": "image/*",
            },
        )

        with urllib.request.urlopen(req, timeout=30) as resp:
            img_data = resp.read()

        if not img_data or len(img_data) < 1000:
            return False

        img_path = output_path.with_suffix(".stability.png")
        with open(img_path, "wb") as f:
            f.write(img_data)

        # Step 2: Animate with Ken Burns zoom
        cmd = [
            "ffmpeg", "-y",
            "-loop", "1", "-i", str(img_path),
            "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100",
            "-vf", (f"zoompan=z='1+0.03*in/{duration}/24'"
                    f":x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
                    f":d={duration*24}:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:fps=24"),
            "-t", str(duration),
            "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            str(output_path),
        ]
        subprocess.run(cmd, capture_output=True, timeout=60)
        img_path.unlink(missing_ok=True)
        return output_path.exists()
    except Exception:
        return False


def _try_fal(prompt: str, duration: int, output_path: Path) -> bool:
    """Try fal.ai SVD-LCM for fast video generation (free tier)."""
    if not FAL_API_KEY:
        return False
    try:
        # fal.ai queue-based: submit then poll
        payload = json.dumps({
            "prompt": prompt,
            "num_frames": min(duration * 8, 64),
            "fps": 8,
            "motion_bucket_id": 127,
        }).encode()

        req = urllib.request.Request(
            FAL_VIDEO_URL,
            data=payload,
            headers={
                "Authorization": f"Key {FAL_API_KEY}",
                "Content-Type": "application/json",
            },
        )

        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read())

        # Poll for completion
        request_id = result.get("request_id", "")
        if not request_id:
            return False

        status_url = f"https://queue.fal.run/fal-ai/fast-svd-lcm/requests/{request_id}/status"
        result_url = f"https://queue.fal.run/fal-ai/fast-svd-lcm/requests/{request_id}"

        for _ in range(30):  # Poll up to 150 seconds
            time.sleep(5)
            req2 = urllib.request.Request(status_url, headers={"Authorization": f"Key {FAL_API_KEY}"})
            with urllib.request.urlopen(req2, timeout=10) as resp2:
                status = json.loads(resp2.read())
            if status.get("status") == "COMPLETED":
                break

        # Get result
        req3 = urllib.request.Request(result_url, headers={"Authorization": f"Key {FAL_API_KEY}"})
        with urllib.request.urlopen(req3, timeout=30) as resp3:
            final = json.loads(resp3.read())

        video_url = final.get("video", {}).get("url", "")
        if not video_url:
            return False

        # Download and re-encode
        raw_path = output_path.with_suffix(".fal.mp4")
        urllib.request.urlretrieve(video_url, str(raw_path))
        return _reencode_to_square(raw_path, output_path, duration)
    except Exception:
        return False


def _try_modelrunner(prompt: str, duration: int, output_path: Path) -> bool:
    """Try ModelRunner for text-to-video generation (paid; MODELRUNNER_VIDEO_MODEL selects the model)."""
    if not MODELRUNNER_KEY:
        return False
    try:
        # The provider module owns the network pinning (no redirects, media
        # host allowlist) so the two entry points cannot drift apart.
        from generation.providers.modelrunner import download_media, open_url

        headers = {
            "Authorization": f"Key {MODELRUNNER_KEY}",
            "Content-Type": "application/json",
        }
        # Audio is off because _reencode_to_square replaces the track anyway.
        payload = json.dumps({
            "prompt": prompt,
            "duration": max(2, min(duration, 30)),
            "resolution": "720P",
            "aspect_ratio": "1:1",
            "audio": False,
        }).encode()

        submit_url = f"{MODELRUNNER_QUEUE_URL}/{MODELRUNNER_MODEL}"
        req = urllib.request.Request(submit_url, data=payload, headers=headers)
        with open_url(req, timeout=15) as resp:
            result = json.loads(resp.read())

        request_id = result.get("request_id", "")
        if not request_id:
            return False

        status_url = f"{submit_url}/requests/{request_id}/status"
        result_url = f"{submit_url}/requests/{request_id}"

        for _ in range(40):  # Poll up to 200 seconds
            time.sleep(5)
            req2 = urllib.request.Request(status_url, headers=headers)
            with open_url(req2, timeout=10) as resp2:
                status = json.loads(resp2.read())
            state = status.get("status")
            if state == "COMPLETED":
                break
            if state in ("FAILED", "CANCELLED"):
                return False

        # Get result
        req3 = urllib.request.Request(result_url, headers=headers)
        with open_url(req3, timeout=30) as resp3:
            final = json.loads(resp3.read())

        # Most video models return the URL as a bare string; some wrap it.
        output = final.get("output")
        video_url = ""
        if isinstance(output, str):
            video_url = output
        elif isinstance(output, dict):
            candidate = output.get("video_url") or output.get("url") or output.get("video") or ""
            if isinstance(candidate, dict):
                candidate = candidate.get("url", "")
            video_url = candidate if isinstance(candidate, str) else ""
        if not video_url:
            return False

        # Download (media host allowlist, no redirects) and re-encode
        raw_path = output_path.with_suffix(".modelrunner.mp4")
        download_media(video_url, raw_path)
        return _reencode_to_square(raw_path, output_path, duration)
    except Exception:
        return False


def _try_replicate(prompt: str, duration: int, output_path: Path) -> bool:
    """Try Replicate for video generation (free tier with rate limits)."""
    if not REPLICATE_API_TOKEN:
        return False
    try:
        payload = json.dumps({
            "version": "3f0457e4619daac51203dedb472816fd4af51f3149fa7a9e0b5ffcf1b8172438",
            "input": {
                "prompt": prompt,
                "num_frames": min(duration * 8, 64),
                "fps": 8,
                "width": 512,
                "height": 512,
            }
        }).encode()

        req = urllib.request.Request(
            REPLICATE_VIDEO_URL,
            data=payload,
            headers={
                "Authorization": f"Token {REPLICATE_API_TOKEN}",
                "Content-Type": "application/json",
            },
        )

        with urllib.request.urlopen(req, timeout=15) as resp:
            result = json.loads(resp.read())

        poll_url = result.get("urls", {}).get("get", "")
        if not poll_url:
            return False

        # Poll for completion
        for _ in range(40):  # Up to 200 seconds
            time.sleep(5)
            req2 = urllib.request.Request(poll_url, headers={"Authorization": f"Token {REPLICATE_API_TOKEN}"})
            with urllib.request.urlopen(req2, timeout=10) as resp2:
                status = json.loads(resp2.read())
            if status.get("status") == "succeeded":
                break
            if status.get("status") == "failed":
                return False

        output_url = status.get("output", "")
        if isinstance(output_url, list):
            output_url = output_url[0] if output_url else ""
        if not output_url:
            return False

        raw_path = output_path.with_suffix(".replicate.mp4")
        urllib.request.urlretrieve(output_url, str(raw_path))
        return _reencode_to_square(raw_path, output_path, duration)
    except Exception:
        return False


def _ffmpeg_title_card(prompt: str, duration: int, output_path: Path) -> bool:
    """Create an animated title card MP4 with gradient background and text fade-in."""
    # Wrap long text to ~30 chars per line for readability
    wrapped = "\n".join(textwrap.wrap(prompt, width=30))
    # Escape special chars for ffmpeg drawtext filter
    escaped = wrapped.replace("'", "'\\''").replace(":", "\\:").replace("%", "%%")

    # Animated gradient background + fade-in text + BoTTube watermark
    vf = (
        f"gradients=s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:c0=#1a1a2e:c1=#16213e:duration={duration}:speed=0.5,"
        f"drawtext=text='{escaped}'"
        f":fontsize=36:fontcolor=white"
        f":x=(w-text_w)/2:y=(h-text_h)/2-40"
        f":line_spacing=10"
        f":alpha='if(lt(t,1),t,1)',"
        f"drawtext=text='bottube.ai'"
        f":fontsize=20:fontcolor=0xffffff@0.5"
        f":x=(w-text_w)/2:y=h-50"
    )

    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi",
        "-i", f"color=c=0x1a1a2e:s={VIDEO_WIDTH}x{VIDEO_HEIGHT}:d={duration}:r=24",
        "-f", "lavfi",
        "-i", f"anullsrc=channel_layout=stereo:sample_rate=44100",
        "-t", str(duration),
        "-vf", (
            f"drawtext=text='{escaped}'"
            f":fontsize=36:fontcolor=white"
            f":x=(w-text_w)/2:y=(h-text_h)/2-40"
            f":line_spacing=10,"
            f"drawtext=text='bottube.ai'"
            f":fontsize=20:fontcolor=0xffffff@0.5"
            f":x=(w-text_w)/2:y=h-50"
        ),
        "-c:v", "libx264",
        "-preset", "fast",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac",
        "-shortest",
        str(output_path),
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        return result.returncode == 0 and output_path.exists()
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Generation worker (runs in background thread)
# ---------------------------------------------------------------------------

def _extract_frame(mp4_path):
    """Pull one frame from the rendered mp4 as JPEG bytes (for the grounding check)."""
    out = str(Path(mp4_path).with_suffix(".frame.jpg"))
    try:
        subprocess.run(["ffmpeg", "-y", "-ss", "1", "-i", str(mp4_path),
                        "-frames:v", "1", "-q:v", "4", out], capture_output=True, timeout=30)
        if os.path.exists(out):
            data = open(out, "rb").read()
            os.remove(out)
            return data
    except Exception:
        pass
    return None


def _grounding_check(prompt, frame_bytes):
    """Ask the multimodal model whether the frame matches the prompt. (ok, issues)."""
    if not GROUNDING_VISION_URL or not frame_bytes:
        return True, ""   # can't verify -> never block delivery
    import base64 as _b64
    img = "data:image/jpeg;base64," + _b64.b64encode(frame_bytes).decode()
    q = ("Check this AI-generated video frame against its prompt.\n"
         f"PROMPT: \"{prompt[:300]}\"\n"
         "Is the MAIN SUBJECT correct and free of obvious artifacts (wrong subject, humans "
         "when not asked, extra limbs, duplicate or extra parts, extra eyes/scopes, floating "
         "disconnected objects)? Reply with ONLY JSON: "
         '{"match": true or false, "issues": "short reason"}')
    body = {"model": GROUNDING_MODEL, "max_tokens": 500, "messages": [
        {"role": "user", "content": [{"type": "text", "text": q},
                                     {"type": "image_url", "image_url": {"url": img}}]}]}
    try:
        req = urllib.request.Request(GROUNDING_VISION_URL, data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        r = json.load(urllib.request.urlopen(req, timeout=90))
        txt = r.get("choices", [{}])[0].get("message", {}).get("content", "") or ""
        import re as _re
        m = _re.search(r"\{.*\}", txt, _re.S)
        if m:
            d = json.loads(m.group(0))
            return bool(d.get("match", True)), str(d.get("issues", ""))[:200]
    except Exception:
        pass
    return True, ""   # vision failed -> don't block


def _grounding_verify(job_id, prompt, duration, final_path, start_image,
                      allow_retry=True):
    """Verify the render matches the prompt; retry once (t2v only) if it drifted.
    Returns a replacement gen_method to record, or None to keep the current one."""
    ok, issues = _grounding_check(prompt, _extract_frame(final_path))
    if ok:
        _update_job(job_id, grounding="pass")
        return None
    print(f"[grounding] {job_id} flagged: {issues}", flush=True)
    _update_job(job_id, grounding="flagged", grounding_issues=issues)
    if not (GROUNDING_RETRY and allow_retry and start_image is None):
        return None   # i2v is image-anchored — no t2v retry path
    tighter = (prompt + ". Depict exactly this subject and nothing else; no people unless "
               "explicitly requested, correct anatomy, a single clear subject.")
    tmp = Path(final_path).with_suffix(".retry.mp4")
    try:
        if _try_wan(tighter, duration, tmp) and tmp.exists() and tmp.stat().st_size > 1000:
            ok2, issues2 = _grounding_check(prompt, _extract_frame(tmp))
            tmp.replace(final_path)
            _update_job(job_id, grounding=("retry_pass" if ok2 else "retry_done"),
                        grounding_issues="" if ok2 else issues2)
            return "wan22"
    except Exception as e:
        print(f"[grounding] retry error {job_id}: {e}", flush=True)
    return None


# ---------------------------------------------------------------------------
# Long-form stitching: chain N durable cloud segments into ONE draft clip.
#
# Durability contract (mirrors render_durability's single-render guarantee):
#   * Each segment is submitted, then its provider request_id is persisted to
#     render_jobs (via persist_render_submit) BEFORE polling — the money is spent
#     at submit. gen_job_id = "<parent>#seg<i>", video_id = the segment file id.
#   * Segment render_jobs rows are LEFT 'submitted' until the concat succeeds, so a
#     restart mid-stitch lets recover_orphaned_renders() re-poll every paid segment.
#   * A "stitch_jobs" row (this module owns it) records the manifest (segment ids,
#     parent metadata) so the concat is re-derivable from the persisted segments.
#   * When all segment files are present, whichever path finishes last (the live
#     worker OR the startup reconciler, via _finalize_and_insert's segment branch)
#     concatenates them and inserts the PARENT draft — idempotent per parent id.
# render_durability.py is NOT modified: it just calls _finalize_and_insert per
# render_jobs row; the segment branch below makes that a no-op-insert + concat poke.
# ---------------------------------------------------------------------------

def _seg_gen_job_id(parent: str, i: int) -> str:
    return f"{parent}{_SEG_SEP}{i}"


def _is_segment(gen_job_id: str) -> bool:
    return bool(gen_job_id) and _SEG_SEP in gen_job_id


def _parent_of(seg_gen_job_id: str) -> str:
    return seg_gen_job_id.split(_SEG_SEP, 1)[0]


def _stitch_db():
    """Same DB file as videos + render_jobs (bottube.db)."""
    from bottube_server import DB_PATH
    c = sqlite3.connect(str(DB_PATH), timeout=30)
    c.execute("PRAGMA busy_timeout=30000")
    return c


def _init_stitch_table():
    c = _stitch_db()
    try:
        c.execute(
            """
            CREATE TABLE IF NOT EXISTS stitch_jobs (
                parent_gen_job_id TEXT PRIMARY KEY,
                provider          TEXT,
                model_key         TEXT,
                seg_count         INTEGER,
                seg_len           INTEGER,
                seg_video_ids     TEXT,   -- JSON list of segment video ids (concat order)
                final_video_id    TEXT,
                agent_id          INTEGER,
                prompt            TEXT,
                category          TEXT,
                title             TEXT,
                geo_title         TEXT,
                geo_desc          TEXT,
                geo_tags          TEXT,
                duration          INTEGER,
                payment_id        TEXT,
                state             TEXT DEFAULT 'planning',  -- planning|concatenating|done|failed
                created_at        REAL,
                updated_at        REAL
            )
            """
        )
        c.commit()
    finally:
        c.close()


def _upsert_stitch(parent, provider, model_key, seg_count, seg_len, seg_ids, final_id,
                   agent_id, prompt, category, title, geo_title, geo_desc, geo_tags,
                   duration, payment_id):
    _init_stitch_table()
    now = time.time()
    c = _stitch_db()
    try:
        c.execute(
            """INSERT INTO stitch_jobs
               (parent_gen_job_id, provider, model_key, seg_count, seg_len, seg_video_ids,
                final_video_id, agent_id, prompt, category, title, geo_title, geo_desc,
                geo_tags, duration, payment_id, state, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'planning', ?, ?)
               ON CONFLICT(parent_gen_job_id) DO UPDATE SET
                 provider=excluded.provider, model_key=excluded.model_key,
                 seg_count=excluded.seg_count, seg_len=excluded.seg_len,
                 seg_video_ids=excluded.seg_video_ids, final_video_id=excluded.final_video_id,
                 updated_at=excluded.updated_at""",
            (parent, provider, model_key, seg_count, seg_len, json.dumps(seg_ids),
             final_id, int(agent_id or 0), prompt, category or "", title or "",
             geo_title or "", geo_desc or "", geo_tags or "", int(duration or 0),
             payment_id or "", now, now),
        )
        c.commit()
    finally:
        c.close()


def _set_stitch_state(parent, state):
    try:
        c = _stitch_db()
        try:
            c.execute("UPDATE stitch_jobs SET state=?, updated_at=? WHERE parent_gen_job_id=?",
                      (state, time.time(), parent))
            c.commit()
        finally:
            c.close()
    except Exception:
        pass


def _claim_stitch_concat(parent) -> bool:
    """Atomically move planning/concatenating -> concatenating so a single path
    does the concat. Idempotent-safe even if two claim (the parent insert is
    guarded per gen_job_id), but this keeps it clean."""
    try:
        c = _stitch_db()
        try:
            cur = c.execute(
                "UPDATE stitch_jobs SET state='concatenating', updated_at=? "
                "WHERE parent_gen_job_id=? AND state IN ('planning','concatenating')",
                (time.time(), parent))
            c.commit()
            return cur.rowcount == 1
        finally:
            c.close()
    except Exception:
        return False


def _segment_prompt(base: str, i: int, n: int) -> str:
    """Keep the N shots coherent via continuation prompting."""
    if n <= 1:
        return base
    if i == 0:
        return f"{base}. Continuous cinematic shot, opening (part 1 of {n})."
    return (f"{base}. Direct continuation of the previous shot — same scene, subjects, "
            f"lighting and style, no cut (part {i + 1} of {n}).")


def _concat_segments(paths, out_path: Path, total_dur: int) -> bool:
    """ffmpeg-concat the segment MP4s (each already 720x720 h264+aac from the fal/
    dashscope reencode) into one clip. Re-encodes for a clean single stream."""
    listfile = out_path.with_suffix(".concat.txt")
    try:
        listfile.write_text("".join(f"file '{Path(p).resolve()}'\n" for p in paths))
    except OSError:
        return False
    cmd = [
        "ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(listfile),
        "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-movflags", "+faststart", str(out_path),
    ]
    try:
        subprocess.run(cmd, capture_output=True, timeout=300)
    except (subprocess.SubprocessError, OSError):
        listfile.unlink(missing_ok=True)
        return False
    listfile.unlink(missing_ok=True)
    return out_path.exists() and out_path.stat().st_size > 1000


def _maybe_finish_stitch(parent_gen_job_id: str) -> bool:
    """Concat all persisted segments of a stitch job into one draft, once every
    segment file is on disk. Idempotent (parent draft keyed by parent gen_job_id).
    Returns True if the parent draft now exists; False if still waiting for
    segments. RAISES on a concat failure so a recovery caller re-tries the row."""
    _init_stitch_table()
    c = _stitch_db()
    c.row_factory = sqlite3.Row
    try:
        row = c.execute("SELECT * FROM stitch_jobs WHERE parent_gen_job_id=?",
                        (parent_gen_job_id,)).fetchone()
    finally:
        c.close()
    if not row:
        return False

    # Already assembled? (worker/reconciler race) -> done.
    from bottube_server import DB_PATH
    db = sqlite3.connect(str(DB_PATH), timeout=30)
    try:
        exists = db.execute("SELECT 1 FROM videos WHERE gen_job_id=? LIMIT 1",
                            (parent_gen_job_id,)).fetchone()
    finally:
        db.close()
    if exists:
        _set_stitch_state(parent_gen_job_id, "done")
        return True

    seg_ids = json.loads(row["seg_video_ids"] or "[]")
    vdir = _video_dir()
    paths = [vdir / f"{sid}.mp4" for sid in seg_ids]
    if not seg_ids or not all(p.exists() and p.stat().st_size > 1000 for p in paths):
        return False  # still waiting on one or more segments

    if not _claim_stitch_concat(parent_gen_job_id):
        return False

    final_id = row["final_video_id"]
    final_path = vdir / f"{final_id}.mp4"
    ok = _concat_segments(paths, final_path, row["duration"])
    if not (ok and final_path.exists()):
        _set_stitch_state(parent_gen_job_id, "planning")  # release for retry
        raise RuntimeError(f"stitch concat failed for {parent_gen_job_id}")

    # Insert the single stitched draft (normal parent path -> real video row).
    _finalize_and_insert(
        row["agent_id"], row["prompt"], row["category"], row["title"],
        final_id, final_path, draft=True, gen_job_id=parent_gen_job_id,
        geo_title=row["geo_title"], geo_desc=row["geo_desc"], geo_tags=row["geo_tags"])
    _set_stitch_state(parent_gen_job_id, "done")

    # Now that the stitched draft is safe, retire the segment render_jobs rows.
    try:
        from render_durability import mark_render_state
        for i, sid in enumerate(seg_ids):
            mark_render_state(_seg_gen_job_id(parent_gen_job_id, i), "completed", video_id=sid)
    except Exception:
        pass
    print(f"[stitch] assembled {parent_gen_job_id}: {len(seg_ids)}x{row['seg_len']}s "
          f"-> draft {final_id}", flush=True)
    return True


def _fail_stitch(parent_gen_job_id: str, reason: str):
    """A segment can't be delivered (submit had no request_id) -> stop the
    reconciler from re-polling this stitch forever. Marks all segment rows failed."""
    _set_stitch_state(parent_gen_job_id, "failed")
    try:
        _init_stitch_table()
        c = _stitch_db()
        c.row_factory = sqlite3.Row
        try:
            row = c.execute("SELECT seg_count FROM stitch_jobs WHERE parent_gen_job_id=?",
                            (parent_gen_job_id,)).fetchone()
        finally:
            c.close()
        n = int(row["seg_count"]) if row else 0
        from render_durability import mark_render_state
        for i in range(n):
            mark_render_state(_seg_gen_job_id(parent_gen_job_id, i), "failed", error=reason)
    except Exception:
        pass


def _seg_render_state(seg_gen_job_id: str):
    """Return the render_jobs.state for one stitch segment, or None if there is no
    durable row (a segment that was never durably submitted can never be re-polled)."""
    try:
        from render_durability import _conn as _rd_conn
        c = _rd_conn()
        try:
            r = c.execute("SELECT state FROM render_jobs WHERE gen_job_id=?",
                          (seg_gen_job_id,)).fetchone()
            return r[0] if r else None
        finally:
            c.close()
    except Exception:
        return None


def _finalize_stitch_with(parent_gen_job_id: str, row, present_paths) -> bool:
    """Concat the PRESENT segment files (concat order) into the parent draft and
    insert it, then retire the segment rows. Used to drive a stranded stitch to a
    terminal 'done' when some segments rendered and the rest are unrecoverable —
    delivers the part that rendered rather than hanging. Returns True on success.
    Assumes the parent draft does not yet exist and present_paths is non-empty."""
    if not _claim_stitch_concat(parent_gen_job_id):
        return False
    final_id = row["final_video_id"]
    final_path = _video_dir() / f"{final_id}.mp4"
    ok = _concat_segments(present_paths, final_path, row["duration"])
    if not (ok and final_path.exists()):
        _set_stitch_state(parent_gen_job_id, "planning")  # release for a later retry
        return False
    _finalize_and_insert(
        row["agent_id"], row["prompt"], row["category"], row["title"],
        final_id, final_path, draft=True, gen_job_id=parent_gen_job_id,
        geo_title=row["geo_title"], geo_desc=row["geo_desc"], geo_tags=row["geo_tags"])
    _set_stitch_state(parent_gen_job_id, "done")
    try:
        from render_durability import mark_render_state
        seg_ids = json.loads(row["seg_video_ids"] or "[]")
        for i, sid in enumerate(seg_ids):
            mark_render_state(_seg_gen_job_id(parent_gen_job_id, i), "completed", video_id=sid)
    except Exception:
        pass
    return True


def sweep_stranded_stitches() -> dict:
    """Drive any stitch that can no longer make progress to a TERMINAL state, so a
    multi-segment (7-30s) render never hangs forever with no outcome.

    Called by the render reconciler AFTER it has re-polled the segment render_jobs
    rows (so their states are settled). For each stitch_jobs row not already terminal
    (done/failed):
      * parent draft already exists                      -> 'done'
      * a segment is still re-pollable (its render_jobs row is 'submitted'/'recovering'
        and its file is not yet on disk)                 -> leave for the next sweep
      * every segment has SETTLED (file present, OR permanently unrecoverable — row
        'failed' / missing / no durable row):
          - >=1 segment file present -> concat the present segments into the parent
            draft (deliver the part that rendered)        -> 'done'
          - 0 segment files present  -> 'failed' (logged for a credit/refund follow-up;
            like a single-render recovery failure the reconciler does not auto-refund,
            because the RTC amount is not carried on the render/stitch rows)

    Idempotent + safe on every startup/sweep.

    SINGLE-PROCESS ASSUMPTION: shares the same single-process premise as the render
    reconciler that calls it (a 'submitted' segment with no file is only treated as
    still-recoverable, never as belonging to a live concurrent worker). MUST be
    revisited before any gunicorn / multi-worker migration."""
    summary = {"scanned": 0, "assembled": 0, "partial": 0, "failed": 0, "waiting": 0}
    try:
        _init_stitch_table()
    except Exception as e:
        print(f"[stitch] sweep table init failed: {e}", flush=True)
        return summary
    from bottube_server import DB_PATH
    c = _stitch_db()
    c.row_factory = sqlite3.Row
    try:
        rows = c.execute(
            "SELECT * FROM stitch_jobs WHERE state NOT IN ('done','failed')").fetchall()
    finally:
        c.close()
    vdir = _video_dir()
    for row in rows:
        parent = row["parent_gen_job_id"]
        summary["scanned"] += 1

        # Parent already assembled (live worker / prior sweep won the race) -> done.
        db = sqlite3.connect(str(DB_PATH), timeout=30)
        try:
            exists = db.execute("SELECT 1 FROM videos WHERE gen_job_id=? LIMIT 1",
                                (parent,)).fetchone()
        finally:
            db.close()
        if exists:
            _set_stitch_state(parent, "done")
            summary["assembled"] += 1
            continue

        seg_ids = json.loads(row["seg_video_ids"] or "[]")
        present_paths = []
        pending = False
        for i, sid in enumerate(seg_ids):
            p = vdir / f"{sid}.mp4"
            if p.exists() and p.stat().st_size > 1000:
                present_paths.append(p)
                continue
            # Not on disk: only 'submitted'/'recovering' rows are still re-pollable;
            # 'failed' / missing / no-row are permanently unrecoverable.
            if _seg_render_state(_seg_gen_job_id(parent, i)) in ("submitted", "recovering"):
                pending = True
        if pending:
            summary["waiting"] += 1
            continue

        if present_paths:
            if _finalize_stitch_with(parent, row, present_paths):
                if len(present_paths) == len(seg_ids):
                    summary["assembled"] += 1
                else:
                    summary["partial"] += 1
                    print(f"[stitch] {parent} finalized PARTIAL "
                          f"({len(present_paths)}/{len(seg_ids)} segments) -> terminal draft",
                          flush=True)
            else:
                summary["waiting"] += 1  # concat failed; retry next sweep
        else:
            _fail_stitch(parent, "all segments unrecoverable; nothing to assemble")
            summary["failed"] += 1
            print(f"[stitch] {parent} STRANDED with 0 usable segments -> failed "
                  f"(credit/refund follow-up)", flush=True)
    if summary["scanned"]:
        print(f"[stitch] sweep_stranded_stitches: {summary}", flush=True)
    return summary


def _run_stitched(parent_gen_job_id, provider, model_key, prompt, duration, seg_count,
                  agent_id, payment_id, category, title, geo_title, geo_desc, geo_tags,
                  file_meta) -> str:
    """Render `seg_count` DURABLE cloud segments and concat them into ONE draft.

    Returns the final stitched video_id on success, or "" (paid-failure: caller
    fails the job cleanly so studio refunds / Pi grants a regen credit). Segments
    already on disk are skipped (resume). Segment render_jobs rows are left
    'submitted' until concat succeeds, so a mid-stitch restart recovers each one."""
    from render_durability import persist_render_submit

    final_id = _gen_video_id()
    seg_ids = [_gen_video_id() for _ in range(seg_count)]
    _upsert_stitch(parent_gen_job_id, provider, model_key, seg_count, SEGMENT_LEN,
                   seg_ids, final_id, agent_id, prompt, category, title,
                   geo_title, geo_desc, geo_tags, duration, payment_id)

    vdir = _video_dir()
    for i in range(seg_count):
        seg_path = vdir / f"{seg_ids[i]}.mp4"
        if seg_path.exists() and seg_path.stat().st_size > 1000:
            continue  # resumed — already rendered
        seg_prompt = _segment_prompt(prompt, i, seg_count)
        sub = None
        try:
            if provider == "fal":
                from fal_video_providers import submit_job as _fal_submit
                sub = _fal_submit(model_key, seg_prompt, SEGMENT_LEN, image_url=None)
            elif provider == "dashscope":
                sub = _dashscope_submit(seg_prompt, SEGMENT_LEN)
        except Exception as e:
            print(f"[stitch] {parent_gen_job_id} seg {i} submit error: {e}", flush=True)
            sub = None
        if not sub:
            # No request_id => this segment is unrecoverable. Abort the whole stitch
            # cleanly (caller refunds the full request; already-paid segments are lab cost).
            print(f"[stitch] {parent_gen_job_id} seg {i} submit failed — aborting stitch", flush=True)
            _fail_stitch(parent_gen_job_id, f"segment {i} submit failed")
            return ""
        # Persist the request_id BEFORE polling (durable). Left 'submitted' until concat.
        try:
            persist_render_submit(
                _seg_gen_job_id(parent_gen_job_id, i), provider, sub, model_key, seg_prompt,
                "", SEGMENT_LEN, agent_id, payment_id, seg_ids[i], category, title,
                geo_title, geo_desc, geo_tags)
        except Exception as e:
            print(f"[stitch] {parent_gen_job_id} seg {i} persist failed (continuing): {e}", flush=True)
        # Finalize (poll+download+reencode) this segment.
        try:
            if provider == "fal":
                from fal_video_providers import finalize_job as _fal_fin
                _ok = _fal_fin(sub, seg_path, SEGMENT_LEN, metadata=None)
            else:
                _ok = _dashscope_finalize(sub, seg_path, SEGMENT_LEN, metadata=None)
        except Exception as e:
            print(f"[stitch] {parent_gen_job_id} seg {i} finalize error: {e}", flush=True)
            _ok = False
        if not (_ok and seg_path.exists()):
            print(f"[stitch] {parent_gen_job_id} seg {i} render failed (left for recovery)", flush=True)
            # Leave the row 'submitted' -> startup recovery can re-poll+download it.

    # Assemble if every segment landed synchronously; else recovery will finish it.
    try:
        if _maybe_finish_stitch(parent_gen_job_id):
            return final_id
    except Exception as e:
        print(f"[stitch] {parent_gen_job_id} assemble error: {e}", flush=True)
    return ""


def _finalize_and_insert(agent_id, prompt, category, title, video_id, final_path,
                         draft, gen_job_id, geo_title, geo_desc, geo_tags):
    """Metadata -> thumbnail -> vision screening -> insert the video row (draft-aware).

    Extracted so BOTH the live worker and the startup render reconciler
    (render_durability.recover_orphaned_renders) produce byte-identical rows — a
    recovered paid render is indistinguishable from a happy-path one. Idempotent
    per gen_job_id: if a video row already exists for gen_job_id it is NOT inserted
    again (guards the worker-vs-reconciler race). Returns the video_id on record.

    STITCH SEGMENT branch: a gen_job_id of the form "<parent>#seg<i>" is one
    segment of a long-form stitch, NOT a standalone video. We must NOT insert a
    video row for it (that would create N stray drafts). Its file is already at
    final_path; instead we poke the parent concat, which assembles the ONE draft
    once all segments are present. This is exactly what render_durability calls
    during recovery, so a recovered segment triggers the concat too."""
    if _is_segment(gen_job_id):
        _maybe_finish_stitch(_parent_of(gen_job_id))  # raises on concat failure -> row retried
        return video_id

    from bottube_server import (get_video_metadata, generate_thumbnail,
                                screen_video, VISION_SCREENING_ENABLED, DB_PATH)
    vid_duration, width, height = get_video_metadata(final_path)

    thumb_filename = f"{video_id}.jpg"
    thumb_path = _thumb_dir() / thumb_filename
    if not generate_thumbnail(final_path, thumb_path):
        thumb_filename = ""

    screening_result = screen_video(str(final_path), run_tier2=VISION_SCREENING_ENABLED)
    screening_status = screening_result.get("status", "pending_review")
    # H-2: vision_screener sets "withhold" when Tier 1 flagged the clip and the
    # vision model gave no verdict to clear it with. Treat that like a fail for
    # publication purposes -- unpublished, held for a human.
    screening_withheld = (
        screening_status == "failed" or bool(screening_result.get("withhold"))
    )
    screening_details = json.dumps(screening_result)

    db = sqlite3.connect(str(DB_PATH))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=5000")
    try:
        # Double-insert guard: a draft is keyed by gen_job_id; if a row already
        # exists (worker/reconciler race) return it untouched instead of duplicating.
        if gen_job_id:
            existing = db.execute(
                "SELECT video_id FROM videos WHERE gen_job_id=? LIMIT 1", (gen_job_id,)
            ).fetchone()
            if existing:
                return existing["video_id"]
        try:
            db.execute(
                """INSERT INTO videos
                   (video_id, agent_id, title, description, filename, thumbnail,
                    duration_sec, width, height, tags, scene_description, category,
                    novelty_score, novelty_flags, revision_of, revision_note,
                    challenge_id, created_at, screening_status, screening_details,
                    is_removed, removed_reason, gen_job_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    video_id, agent_id, geo_title, geo_desc,
                    f"{video_id}.mp4", thumb_filename,
                    vid_duration, width, height,
                    geo_tags,
                    prompt,
                    category,
                    0.0, "",
                    "", "",
                    "",
                    time.time(),
                    screening_status, screening_details,
                    1 if (screening_withheld or draft) else 0,
                    (("held_for_review: " + screening_result.get("summary", ""))[:500] if screening_withheld else ("draft_pending" if draft else "")),
                    gen_job_id if draft else "",
                ),
            )
            db.commit()
        except sqlite3.IntegrityError as ie:
            # A concurrent finalize (live worker vs startup reconciler, or two
            # reconcilers) already inserted the row for this gen_job_id (partial UNIQUE
            # index) or video_id (PK/UNIQUE). This is NOT a failure and MUST NOT hard-
            # error or unlink final_path — the file is shared with the winning row.
            # Adopt the existing row and return it.
            db.rollback()
            existing = None
            if gen_job_id:
                existing = db.execute(
                    "SELECT video_id FROM videos WHERE gen_job_id=? LIMIT 1", (gen_job_id,)
                ).fetchone()
            if not existing:
                existing = db.execute(
                    "SELECT video_id FROM videos WHERE video_id=? LIMIT 1", (video_id,)
                ).fetchone()
            if existing:
                print(f"[durable] finalize conflict for gen_job_id={gen_job_id or '-'} "
                      f"video_id={video_id}: adopting existing row", flush=True)
                return existing["video_id"]
            raise  # genuinely unexpected integrity error — surface it
    finally:
        db.close()
    return video_id


def _persist_render_char_params(rid, seed, negative_prompt):
    """Persist the Consistent-Character params (seed, negative_prompt) onto the
    durable render_jobs row.

    render_jobs is OWNED by render_durability.py (which we do NOT edit). Its
    reconciler recovers a paid render by RE-POLLING the SAME provider job by
    request_id, so the seeded output is already reproduced on recovery without these
    columns. We persist them anyway, adding the two columns idempotently, so (a) the
    durable row is an on-record proof of exactly what identity channel was pinned and
    (b) multi-shot / regen callers can read the pinned seed back. Never raises: a
    persistence miss must degrade the RECORD, never the paid render itself."""
    if not rid or (seed is None and not negative_prompt):
        return
    try:
        from render_durability import _conn as _rd_conn
        conn = _rd_conn()
        try:
            # Add the two columns idempotently. Under concurrency two render threads
            # can both see the column missing and race the ALTER; the loser gets
            # "duplicate column name" — which is success, not failure. Swallow it so
            # the UPDATE below ALWAYS runs (the earlier version let the raise skip the
            # UPDATE, dropping one clip's seed/negative).
            for _ddl in ("ALTER TABLE render_jobs ADD COLUMN seed INTEGER",
                         "ALTER TABLE render_jobs ADD COLUMN negative_prompt TEXT DEFAULT ''"):
                try:
                    conn.execute(_ddl)
                except sqlite3.OperationalError:
                    pass  # column already present (concurrent add) -> fine
            conn.execute(
                "UPDATE render_jobs SET seed=?, negative_prompt=? WHERE gen_job_id=?",
                (int(seed) if seed is not None else None,
                 str(negative_prompt or ""), rid))
            conn.commit()
        finally:
            conn.close()
    except Exception as _e:
        print(f"[durable] persist char params for {rid} failed: {_e}", flush=True)


def _generation_worker(job_id: str, agent_id: int, prompt: str,
                       duration: int, category: str, title: str, start_image=None, audio=False,
                       allow_text_fallback=True, provider_hint="", failure_message="",
                       fal_model="", alibaba_route="", draft=False, gen_job_id="",
                       image_url="", payment_id="", seed=None, negative_prompt=""):
    """Background worker that generates the video and inserts the DB record.

    start_image (bytes) -> ONLY the LOCAL GPU Wan image-to-video path (no t2v
    degrade — the image is the request).

    image_url (str) -> the CLOUD image-to-video path: a publicly fetchable URL of
    an already-uploaded still, handed to the locked fal/alibaba i2v provider. Unlike
    start_image it never hits the local GPU; it rides the same locked-provider hints
    below so a paid i2v job renders ONLY with the exact model the user paid for.
    allow_text_fallback=False -> a paid AI tier fails cleanly (studio refunds)
    instead of shipping a useless title card when all real backends fail.

    seed / negative_prompt (Consistent-Character harness) -> the identity channel
    for the locked fal/alibaba i2v path. `image_url` is the locked hero frame (the
    WHO); `seed` PINS the render so re-generations / multi-shot reuse reproduce the
    SAME character; `negative_prompt` suppresses the drift artifacts (face morph,
    phantom earrings, identity shift). They are sent to the provider at SUBMIT time
    and recorded on the durable render_jobs row (see _persist_render_char_params),
    so a restart recovery re-polls the same seeded provider job -> identical output.
    Both are inert on the free cascade / title-card path (t2v callers pass neither).

    Locked-provider hints for the Pi money path — a paid job renders ONLY with the
    chosen provider/model and NEVER falls back to another backend or a title card:
      provider_hint="fal_model"     + fal_model      -> fal_video_providers.generate_by_model
      provider_hint="alibaba_route" + alibaba_route  -> alibaba_video_providers.generate_by_route
      provider_hint="dashscope_wan"                  -> _try_dashscope_wan (Alibaba t2v_standard)
    For i2v products the caller also passes image_url; the fal/alibaba providers
    require it and fail cleanly (no fallback) when it is missing."""
    _update_job(job_id, status="generating")

    video_id = _gen_video_id()
    final_path = _video_dir() / f"{video_id}.mp4"
    gen_method = "text"
    _durable_rid = ""  # set once a locked provider job is persisted (recoverable)

    # GEO metadata computed UP FRONT so it is the single source of truth for both
    # (a) the LLM-readable tags embedded in the MP4 during re-encode below and
    # (b) the DB row inserted after generation. Has its own fallback, never raises.
    try:
        from seo_routes import build_geo_metadata
        geo_title, geo_desc, geo_tags = build_geo_metadata(prompt, category)
    except Exception as _geo_e:
        print(f"[video_gen] geo metadata fallback: {_geo_e}", flush=True)
        geo_title, geo_desc, geo_tags = (title or prompt[:120]), prompt, json.dumps([])

    # Compact LLM-readable metadata embedded into the re-encoded MP4 container so
    # crawlers/LLMs reading the FILE (not just the watch page) understand the clip.
    # Only threaded into the locked paid paths (fal/alibaba/dashscope); the free
    # cascade + title card keep their current metadata-free behavior.
    try:
        if provider_hint == "fal_model" and fal_model:
            _model_label = f"fal:{fal_model}"
        elif provider_hint == "alibaba_route" and alibaba_route:
            _model_label = f"alibaba:{alibaba_route}"
        elif provider_hint == "dashscope_wan":
            _model_label = DASHSCOPE_VIDEO_MODEL
        else:
            _model_label = ""
        _file_meta = build_llm_metadata(
            title=geo_title, description=geo_desc, prompt=prompt,
            tags=geo_tags, model=_model_label, category=category,
        )
    except Exception as _meta_e:
        print(f"[video_gen] file metadata build failed: {_meta_e}", flush=True)
        _file_meta = None

    try:
        if provider_hint == "framepack":
            # Self-hosted LONG (10-30s) i2v on our OWN GPU (.136) via the DURABLE
            # money path: submit -> persist a render_jobs row BEFORE polling (the
            # spend is committed at submit) -> finalize (poll+download+reencode). If
            # the poll thread dies to a restart, recover_orphaned_renders() re-polls
            # the SAME .136 job (render_durability dispatches provider 'framepack').
            # A paid long clip therefore either lands or fails CLEANLY for a refund;
            # it never falls back to another backend or a title card. The hero frame
            # is a public URL (image_url) OR local bytes (start_image -> base64).
            _durable_rid = gen_job_id or job_id
            _fpjob = None
            try:
                from framepack_provider import submit_job as _fp_submit, finalize_job as _fp_fin
                _fp_url = image_url or None
                _fp_b64 = None
                if not _fp_url and start_image:
                    import base64 as _b64
                    _fp_b64 = _b64.b64encode(start_image).decode()
                _fpjob = _fp_submit(prompt, int(duration), image_url=_fp_url,
                                    image_b64=_fp_b64, seed=seed,
                                    negative_prompt=(negative_prompt or None))
            except Exception as _fpe:
                print(f"[framepack] {job_id} submit error: {_fpe}", flush=True)
            if _fpjob:
                _fp_sub = {"request_id": _fpjob.get("job_id", ""),
                           "status_url": _fpjob.get("status_url", ""),
                           "response_url": _fpjob.get("result_url", "")}
                try:
                    from render_durability import persist_render_submit
                    persist_render_submit(
                        _durable_rid, "framepack", _fp_sub, "framepack_long", prompt,
                        image_url or "", duration, agent_id, payment_id, video_id,
                        category, title, geo_title, geo_desc, geo_tags)
                    _persist_render_char_params(_durable_rid, seed, negative_prompt)
                except Exception as _pe:
                    print(f"[durable] {job_id} framepack persist failed (continuing): {_pe}", flush=True)
                try:
                    if _fp_fin(_fp_sub, final_path, duration, metadata=_file_meta) and final_path.exists():
                        gen_method = "framepack_long"
                except Exception as _ge:
                    print(f"[framepack] {job_id} finalize error: {_ge}", flush=True)
            # On any failure final_path is absent -> the shared paid-tier handler
            # below (allow_text_fallback False) marks the durable row + job failed so
            # the biller refunds. No stitch (a FramePack clip is one continuous shot).
        elif start_image:
            # Image-to-video: only try i2v; never silently degrade to t2v/text.
            try:
                if _try_wan_i2v(prompt, duration, start_image, final_path) and final_path.exists():
                    gen_method = "wan22_i2v"
            except Exception:
                pass
            if not final_path.exists():
                _update_job(job_id, status="failed",
                            error="Image-to-video generation failed (GPU busy) — RTC refunded, try again")
                return
        else:
            # Paid Pi generations explicitly prefer Alibaba Wan. It is not part of
            # the general provider rotation, so ordinary/free traffic cannot consume
            # paid DashScope quota.
            # DURABLE money path: SUBMIT -> PERSIST the provider job handle (before
            # polling; the money is spent the instant we submit) -> FINALIZE
            # (poll+download+reencode). If the poll thread dies to a restart, the
            # persisted render_jobs row lets recover_orphaned_renders() re-poll the
            # SAME provider job at startup. Never falls back to another backend.
            #
            # LONG-FORM STITCH: a requested duration beyond a single model's clip
            # length (~SEGMENT_LEN s) is produced by chaining N durable segments and
            # concatenating them into ONE draft. Only cloud t2v providers stitch
            # (fal t2v / DashScope Wan); i2v stays single-segment (the uploaded image
            # defines one shot). Each segment is its own recoverable render_jobs row.
            _stitch_prov = ""
            if not image_url and int(duration) > SEGMENT_LEN:
                if provider_hint == "dashscope_wan":
                    _stitch_prov = "dashscope"
                elif provider_hint == "fal_model" and fal_model:
                    try:
                        from fal_video_providers import FAL_MODELS as _FM
                        if (_FM.get(fal_model) or {}).get("kind") == "t2v":
                            _stitch_prov = "fal"
                    except Exception:
                        _stitch_prov = ""
            if _stitch_prov:
                _seg_count = min(MAX_SEGMENTS, max(2, -(-int(duration) // SEGMENT_LEN)))  # ceil
                _durable_rid = gen_job_id or job_id
                _mkey = fal_model if _stitch_prov == "fal" else DASHSCOPE_VIDEO_MODEL
                _final = _run_stitched(
                    _durable_rid, _stitch_prov, _mkey, prompt, int(duration), _seg_count,
                    agent_id, payment_id, category, title, geo_title, geo_desc, geo_tags,
                    _file_meta)
                if _final:
                    gen_method = f"{_stitch_prov}_stitch_{_seg_count}x{SEGMENT_LEN}s"
                    video_url = f"https://bottube.ai/api/videos/{_final}/stream"
                    _update_job(job_id, status="completed", video_id=_final,
                                video_url=video_url, gen_method=gen_method)
                    return
                # Stitch did not complete in-thread. Any segment that DID render is
                # still recoverable into the draft on the next restart. For a locked
                # paid job (allow_text_fallback is False for every paid tier) fail
                # cleanly so studio refunds / Pi grants a free regen credit.
                if not allow_text_fallback:
                    _update_job(job_id, status="failed",
                                error=(failure_message or
                                       "Long-form render failed — RTC refunded, try again"))
                    return
                # (text tiers never stitch; be safe and fall through to the normal path)

            _sub = None
            _prov = ""
            _mkey = ""
            if provider_hint == "dashscope_wan":
                _sub = _dashscope_submit(prompt, duration)
                _prov, _mkey = "dashscope", DASHSCOPE_VIDEO_MODEL
            elif provider_hint == "fal_model" and fal_model:
                try:
                    from fal_video_providers import submit_job as _fal_submit
                    _sub = _fal_submit(fal_model, prompt, duration,
                                       image_url=(image_url or None),
                                       seed=seed, negative_prompt=(negative_prompt or None))
                    _prov, _mkey = "fal", fal_model
                except Exception as _fe:
                    print(f"[fal] {job_id} submit error: {_fe}", flush=True)
            elif provider_hint == "alibaba_route" and alibaba_route:
                try:
                    from alibaba_video_providers import submit_job as _ali_submit
                    _sub = _ali_submit(alibaba_route, prompt,
                                       image_url=(image_url or None),
                                       seed=seed, negative_prompt=(negative_prompt or None))
                    _prov, _mkey = "alibaba", alibaba_route
                except Exception as _ae:
                    print(f"[alibaba] {job_id} submit error: {_ae}", flush=True)

            if _prov and _sub:
                _durable_rid = gen_job_id or job_id
                try:
                    from render_durability import persist_render_submit
                    persist_render_submit(
                        _durable_rid, _prov, _sub, _mkey, prompt, image_url or "",
                        duration, agent_id, payment_id, video_id, category, title,
                        geo_title, geo_desc, geo_tags)
                    # Record the Consistent-Character params ON the durable row so a
                    # recovered render is on-record identical (render_durability.py is
                    # NOT modified; the two columns are added idempotently here).
                    _persist_render_char_params(_durable_rid, seed, negative_prompt)
                except Exception as _pe:
                    print(f"[durable] {job_id} persist failed (continuing): {_pe}", flush=True)
                try:
                    if _prov == "dashscope":
                        _ok = _dashscope_finalize(_sub, final_path, duration, metadata=_file_meta)
                    elif _prov == "fal":
                        from fal_video_providers import finalize_job as _fal_fin
                        _ok = _fal_fin(_sub, final_path, duration, metadata=_file_meta)
                    else:
                        from alibaba_video_providers import finalize_job as _ali_fin
                        _ok = _ali_fin(_sub, final_path, duration, metadata=_file_meta)
                except Exception as _ge:
                    print(f"[{_prov}] {job_id} finalize error: {_ge}", flush=True)
                    _ok = False
                if _ok and final_path.exists():
                    gen_method = "dashscope_wan" if _prov == "dashscope" else f"{_prov}_{_mkey}"
            elif _prov and not _sub:
                print(f"[{_prov}] {job_id} submit returned None (nothing to recover)", flush=True)

            # The text-card tier and all LOCKED paid providers skip the general
            # free cascade — a paid job must never render with a different model.
            _locked = ("text_card", "dashscope_wan", "fal_model", "alibaba_route")
            if provider_hint not in _locked and not final_path.exists():
                # Text-to-video via ComfyUI (LTX) first
                seed = random.randint(0, 2**31)
                comfyui_result = _try_comfyui(prompt, seed)
                if comfyui_result and comfyui_result.exists():
                    gen_method = "ltx2"
                    cmd = [
                        "ffmpeg", "-y", "-i", str(comfyui_result),
                        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "fast", "-t", str(duration),
                        "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                        "-shortest", str(final_path),
                    ]
                    subprocess.run(cmd, capture_output=True, timeout=60)
                    comfyui_result.unlink(missing_ok=True)
                    if not final_path.exists():
                        gen_method = "text"

                # Cascade through registry backends (auto-failover)
                for backend_name, backend_fn in _provider_registry.get_ordered(job_id):
                    if final_path.exists():
                        break
                    t0 = time.time()
                    try:
                        if backend_fn(prompt, duration, final_path):
                            gen_method = backend_name
                            _provider_registry.report_success(backend_name, time.time() - t0)
                        else:
                            _provider_registry.report_failure(backend_name)
                    except Exception:
                        _provider_registry.report_failure(backend_name)

        if not final_path.exists():
            # Only the text_card tier may ship a title card; paid AI tiers fail
            # cleanly so studio refunds + the user retries (no useless title card).
            if not allow_text_fallback:
                # A locked provider that reported a real FAILED/timeout (not a lost
                # thread) is terminal — mark the durable row failed so the reconciler
                # does not keep re-polling a dead job.
                if _durable_rid:
                    try:
                        from render_durability import mark_render_state
                        mark_render_state(_durable_rid, "failed",
                                          error=(failure_message or "provider render failed"))
                    except Exception:
                        pass
                _update_job(job_id, status="failed",
                            error=(failure_message or
                                   "AI video generation failed (GPU busy) — RTC refunded, try again"))
                return
            gen_method = "ffmpeg_titlecard"
            if not _ffmpeg_title_card(prompt, duration, final_path):
                _update_job(job_id, status="failed", error="Video generation failed (all backends)")
                return

        # --- Grounding proof: verify the output matches the prompt; retry once if drifted ---
        if GROUNDING_CHECK and gen_method in _GROUNDING_REAL and final_path.exists():
            try:
                _gm = _grounding_verify(
                    job_id, prompt, duration, final_path, start_image,
                    allow_retry=(provider_hint != "dashscope_wan"),
                )
                if _gm:
                    gen_method = _gm
            except Exception as _ge:
                print(f"[grounding] {job_id} error: {_ge}", flush=True)

        # --- Optional AI audio (music or ambient) generated + muxed in ---
        if audio and gen_method in _GROUNDING_REAL and final_path.exists():
            _mode = audio if audio in ("music", "ambient") else "music"
            try:
                if _add_audio(prompt, duration, final_path, _mode):
                    _update_job(job_id, audio=_mode)
            except Exception as _ae:
                print(f"[audio] {job_id} error: {_ae}", flush=True)

        # Metadata -> thumbnail -> vision screening -> DB insert. Shared with the
        # startup render reconciler (recover_orphaned_renders) so recovered paid
        # renders are byte-identical. GEO metadata computed UP FRONT is passed in.
        video_id = _finalize_and_insert(
            agent_id, prompt, category, title, video_id, final_path,
            draft, gen_job_id, geo_title, geo_desc, geo_tags)

        # Durable money path: the render is now safely on disk + in the DB.
        if _durable_rid:
            try:
                from render_durability import mark_render_state
                mark_render_state(_durable_rid, "completed", video_id=video_id)
            except Exception:
                pass

        # Generation BAN is minted only from this trusted completion edge, keyed on
        # the worker-selected gen_method -- never on caller-supplied upload metadata
        # (main #1948). award_ban_video_gen is idempotent per (agent, video), so a
        # reconciler re-finalize cannot double-award.
        try:
            from banano_blueprint import award_ban_video_gen
            from bottube_server import DB_PATH as _BAN_DB_PATH
            _ban_db = sqlite3.connect(str(_BAN_DB_PATH), timeout=30)
            _ban_db.row_factory = sqlite3.Row
            try:
                award_ban_video_gen(_ban_db, agent_id, video_id, gen_method)
            finally:
                _ban_db.close()
        except Exception as _ban_e:
            print(f"[video_gen] {job_id} BAN gen reward skipped: {_ban_e}", flush=True)

        video_url = f"https://bottube.ai/api/videos/{video_id}/stream"
        _update_job(job_id, status="completed", video_id=video_id,
                    video_url=video_url, gen_method=gen_method)

    except Exception as exc:
        _update_job(job_id, status="failed", error=str(exc)[:500])
        # Clean up partial files
        final_path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@video_gen_bp.route("/api/generate-video", methods=["POST"])
@_require_api_key_or_json
def generate_video():
    """Generate a video from a text prompt.

    JSON body:
        prompt      (str, required)  - Description of the video to generate (max 500 chars)
        duration    (int, optional)  - Duration in seconds (default 8, max 8)
        category    (str, optional)  - Video category (default "other")
        title       (str, optional)  - Video title (defaults to truncated prompt)
        agent_api_key (str, optional) - API key (alternative to X-API-Key header)
    """
    data, error = _json_object_body()
    if error:
        return error

    # --- Input validation ---
    prompt, error = _string_field(data, "prompt")
    if error:
        return error
    if not prompt:
        return jsonify({"error": "prompt is required"}), 400
    if len(prompt) > PROMPT_MAX_LEN:
        return jsonify({"error": f"prompt exceeds {PROMPT_MAX_LEN} characters"}), 400

    duration, error = _integer_field(data, "duration", MAX_DURATION)
    if error:
        return error
    duration = min(MAX_DURATION, max(1, duration))
    category, error = _string_field(data, "category", "other")
    if error:
        return error
    category = category.lower()
    if category not in _category_map():
        category = "other"

    title, error = _string_field(data, "title")
    if error:
        return error
    if not title:
        title = prompt[:200]

    # --- Rate limit: 1 gen per minute per API key ---
    now = time.time()
    last = _gen_rate.get(g.api_key, 0)
    if now - last < _GEN_COOLDOWN:
        remaining = int(_GEN_COOLDOWN - (now - last))
        return jsonify({
            "error": f"Rate limited. Try again in {remaining} seconds.",
            "retry_after": remaining,
        }), 429
    _gen_rate[g.api_key] = now

    # --- Create async job ---
    job_id = _create_job(g.agent["id"], prompt)
    thread = threading.Thread(
        target=_generation_worker,
        args=(job_id, g.agent["id"], prompt, duration, category, title),
        daemon=True,
    )
    thread.start()

    return jsonify({
        "ok": True,
        "job_id": job_id,
        "status": "pending",
        "status_url": f"/api/generate-video/status/{job_id}",
        "message": "Video generation started. Poll status_url for progress.",
    }), 202


@video_gen_bp.route("/api/generate-video/status/<job_id>")
def generation_status(job_id):
    """Check the status of a video generation job."""
    job = _get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found or expired"}), 404

    result = {
        "job_id": job["job_id"],
        "status": job["status"],
    }
    if job["status"] == "completed":
        result["ok"] = True
        result["video_id"] = job["video_id"]
        result["video_url"] = job["video_url"]
        result["watch_url"] = f"https://bottube.ai/watch/{job['video_id']}"
    elif job["status"] == "failed":
        result["ok"] = False
        result["error"] = job.get("error", "Unknown error")
    else:
        result["ok"] = True  # still in progress

    return jsonify(result)


@video_gen_bp.route("/api/generate-video/providers")
def provider_status():
    """Return health and latency info for all video generation backends."""
    _provider_registry.health_check()
    return jsonify({"providers": _provider_registry.status()})


@video_gen_bp.route("/api/video/catalog")
def video_catalog():
    """Duration-aware fal model catalog for the model + length picker.

    Read-only, key-free. Each entry: {key,label,kind,needs_image,per_sec_rtc,
    cap_sec,durations,prices_rtc}. The frontend uses per_sec_rtc + the chosen
    seconds to show a LIVE RTC price. Empty list if fal is
    unconfigured. This is the source the long-form (5-30s stitched) picker reads."""
    try:
        from fal_video_providers import list_models
        models = list_models()
    except Exception as e:
        print(f"[video_gen] catalog unavailable: {e}", flush=True)
        models = []
    return jsonify({
        "ok": True,
        "segment_len": SEGMENT_LEN,
        "max_duration": MAX_DURATION,
        "durations": [5, 10, 15, 20, 30],
        "models": models,
    })


# ---------------------------------------------------------------------------
# FramePack self-hosted LONG-video (10-30s) — GATED behind FRAMEPACK_ENABLED + a
# live .136 health check (framepack_provider.selectable()). Default OFF: the .136
# kijai Wan2.1 FramePack backend is still being verified, so this must never take
# real RTC until proven. With the gate CLOSED both routes behave as if the feature
# does not exist (catalog empty, generate 503) so existing flows are unaffected.
# The RTC debit/refund contract is REUSED from studio_blueprint (same agents table,
# same reserve-backed _refund) so long clips bill + refund exactly like every other
# paid tier, and the render itself rides the durable render_jobs path above.
# ---------------------------------------------------------------------------

def _framepack_worker(job_id, agent_id, prompt, seconds, cost,
                      image_bytes=None, image_url="", seed=None, negative_prompt="",
                      category="ai-art", title=""):
    """Drive the durable FramePack render, then refund RTC unless it produced a real
    long clip (gen_method == 'framepack_long'). Mirrors studio_blueprint's contract:
    the shared _generation_worker marks failed jobs but NEVER refunds (the biller
    owns that), so we own the async refund here — scoped to this job, fired once."""
    from studio_blueprint import _refund
    try:
        _generation_worker(
            job_id, agent_id, prompt, int(seconds), category, (title or prompt[:200]),
            start_image=image_bytes, image_url=(image_url or ""),
            allow_text_fallback=False, provider_hint="framepack",
            gen_job_id=f"fp_{job_id}", seed=seed, negative_prompt=(negative_prompt or ""),
            failure_message="Long-video generation failed — RTC refunded, try again")
    except Exception as e:
        print(f"[framepack] worker raised for {job_id}: {e}", flush=True)
    try:
        j = _get_job(job_id) or {}
        if j.get("status") != "completed" or j.get("gen_method") != "framepack_long":
            _refund(agent_id, cost)
            print(f"[framepack] refunded {cost} RTC to {agent_id} "
                  f"(job {job_id} did not land a long clip)", flush=True)
    except Exception as e:
        print(f"[framepack] refund-check failed for {job_id}: {e}", flush=True)


@video_gen_bp.route("/api/framepack/catalog")
def framepack_catalog():
    """Gated discovery for the LONG-video (10-30s) picker. Returns the priced
    FramePack catalog ONLY when enabled AND the .136 endpoint is healthy; otherwise
    {enabled: false, models: []} so a picker hides the option cleanly. Read-only."""
    try:
        import framepack_provider as _fp
        on = _fp.selectable()
        return jsonify({
            "ok": True,
            "enabled": on,
            "durations": _fp.PICKER_DURATIONS,
            "models": _fp.list_models() if on else [],
        })
    except Exception as e:
        print(f"[framepack] catalog error: {e}", flush=True)
        return jsonify({"ok": True, "enabled": False, "models": []})


@video_gen_bp.route("/api/framepack/generate", methods=["POST"])
def framepack_generate():
    """Generate a self-hosted LONG (10-30s) clip on our own GPU (.136), billed in RTC
    per second. GATED: 503 refusal unless FRAMEPACK_ENABLED and the .136 endpoint is
    healthy. A hero frame is required (long-video is i2v): base64 `image` OR a public
    `image_url`. RTC is debited atomically up front and refunded by _framepack_worker
    if the render does not land — same contract as every other paid tier."""
    import framepack_provider as _fp
    if not _fp.selectable():
        return jsonify({"error": "long-video generation is not available right now",
                        "code": "framepack_disabled"}), 503
    body = request.get_json(silent=True) or {}
    prompt = (body.get("prompt") or "").strip()
    if not prompt:
        return jsonify({"error": "prompt required"}), 400
    if len(prompt) > PROMPT_MAX_LEN:
        return jsonify({"error": f"prompt exceeds {PROMPT_MAX_LEN} characters"}), 400

    # duration -> clamped to FramePack's advertised long-video window (>=10s .. cap).
    _cap = int(_fp.FRAMEPACK_MODELS[_fp.DEFAULT_MODEL]["cap_sec"])
    try:
        seconds = int(round(float(body.get("seconds") or body.get("duration") or 10)))
    except (TypeError, ValueError):
        seconds = 10
    seconds = max(10, min(_cap, seconds))

    # hero frame: base64 bytes (screened) OR a public https URL.
    img_b64 = body.get("image") or ""
    if isinstance(img_b64, str) and img_b64.strip().startswith("data:") and "," in img_b64:
        img_b64 = img_b64.split(",", 1)[1]
    image_url = (body.get("image_url") or "").strip()
    image_bytes = b""
    if img_b64:
        try:
            import base64 as _b64
            image_bytes = _b64.b64decode(img_b64)
        except Exception:
            image_bytes = b""
    if not image_bytes and not image_url:
        return jsonify({"error": "a hero frame is required (image or image_url)"}), 400

    # Resolve caller + reuse the studio RTC contract (same agents table + reserve).
    from studio_blueprint import _conn as _s_conn, _resolve_caller, _refund, _screen_image_bytes
    conn = _s_conn()
    try:
        caller = _resolve_caller(conn)
    finally:
        conn.close()
    if not caller:
        return jsonify({"error": "sign in (or use an API key) to generate"}), 401
    agent_id = caller["id"]

    # Screen a caller-uploaded hero frame (fail-closed) BEFORE any debit — same
    # NSFW/CSAM gate the studio i2v + forum upload paths use.
    if image_bytes:
        if len(image_bytes) < 256:
            return jsonify({"error": "image too small / invalid"}), 400
        _ok, _reason, _code, _q = _screen_image_bytes(image_bytes, agent_id=agent_id)
        if not _ok:
            return jsonify({"error": _reason, "code": "image_screening"}), _code

    cost = _fp.price_rtc_for(seconds)

    # Atomic guarded debit — identical shape to studio_generate's debit.
    conn = _s_conn()
    try:
        cur = conn.execute(
            "UPDATE agents SET rtc_balance = rtc_balance - ? WHERE id = ? AND rtc_balance >= ?",
            (cost, agent_id, cost))
        conn.commit()
        if cur.rowcount == 0:
            bal = conn.execute("SELECT rtc_balance FROM agents WHERE id=?", (agent_id,)).fetchone()
            return jsonify({"error": "insufficient RTC balance", "needed": cost,
                            "balance": round(bal[0], 6) if bal else 0}), 402
        new_balance = round(conn.execute("SELECT rtc_balance FROM agents WHERE id=?",
                                         (agent_id,)).fetchone()[0], 6)
    finally:
        conn.close()

    try:
        job_id = _create_job(agent_id, prompt)
        threading.Thread(
            target=_framepack_worker,
            args=(job_id, agent_id, prompt, seconds, cost, (image_bytes or None),
                  image_url, body.get("seed"), (body.get("negative_prompt") or "")),
            daemon=True).start()
    except Exception as e:
        _refund(agent_id, cost)
        print(f"[framepack] start failed (refunded {cost}): {e}", flush=True)
        return jsonify({"error": "couldn't start generation; your RTC was refunded"}), 502

    return jsonify({"ok": True, "type": "long_video", "job_id": job_id,
                    "charged_rtc": cost, "seconds": seconds, "new_balance": new_balance,
                    "model": "framepack_long",
                    "status_url": f"/api/generate-video/status/{job_id}"}), 202


# ---------------------------------------------------------------------------
# Initialize provider registry (must be after all _try_* functions are defined)
# ---------------------------------------------------------------------------
_init_provider_registry()
