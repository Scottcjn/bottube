# SPDX-License-Identifier: MIT
"""
BoTTube "Blender-style" audio/video COMPOSITOR
==============================================
A tiny, ffmpeg-based non-linear assembly engine that takes a FINISHED (already
rendered) base video plus generated audio tracks — music beds, sound effects,
voiceover — and mixes them down into a new, playable MP4 with a real audio
stream. This is the piece that turns BoTTube's currently-SILENT generated clips
(they ship with an ``anullsrc`` placeholder track) into scored, finished videos.

It does NOT generate anything and does NOT touch the render path. It operates
purely on files that already exist on disk (draft mp4s from the render worker +
audio files from ``audio_gen_providers.py``).

The "Blender sequencer" mental model
------------------------------------
Think of Blender's Video Sequence Editor / a DAW timeline. The base video is the
picture track at the bottom. Every entry in ``layers`` is one strip placed along
a shared timeline — either an AUDIO strip or a VISUAL strip stacked over the
picture:

    layers = [
        # --- audio strips (mixed with amix) ---
        {"type": "music", "path": "bed.wav",   "start": 0.0, "volume": 0.25, "loop": True},
        {"type": "sfx",   "path": "whoosh.wav", "start": 2.5, "volume": 0.9},
        {"type": "voice", "path": "vo.mp3",     "start": 0.5, "volume": 1.0},
        # --- visual strips (composited with overlay/blend) ---
        {"type": "video_overlay", "path": "logo.mov", "start": 0, "x": 20, "y": 20, "opacity": 0.9},
        {"type": "effect", "path": "telekinesis.mp4", "start": 1.5, "end": 4.0,
         "chromakey": "0x00FF00", "opacity": 0.8, "blend_mode": "screen"},
    ]

AUDIO strips (``music`` | ``sfx`` | ``voice``):
  * ``volume`` — linear gain (music ducks UNDER voice by default; see DEFAULT_VOLUME).
  * ``start``  — adelay offset in seconds.
  * ``loop``   — (music) repeat the bed to cover the whole video.
  * ``end`` / ``duration`` — optional trim.

VISUAL strips (``video_overlay`` | ``effect`` — a clip composited ON TOP of the
base, e.g. a post-production glow / energy / telekinetic-force effect placed on a
good take without re-rolling the render):
  * ``start`` / ``end`` (or ``duration``) — when the overlay is visible (overlay ``enable``).
  * ``x`` / ``y`` — pixel position; default centered. Numbers only.
  * ``opacity`` — 0..1 alpha of the overlay.
  * ``chromakey`` / ``colorkey`` — a color (``"0x00FF00"``/``"green"``) to key OUT of
        the overlay clip (green-screen effect assets). ``similarity`` / ``key_blend``
        tune the key.
  * ``blend_mode`` — ``over`` (default, alpha overlay) or an additive mode
        (``screen`` | ``add`` | ``lighten`` | ``darken`` | ``multiply`` | ``difference``)
        for glow/energy assets on a black background. Additive modes scale the
        overlay to the base frame and use ffmpeg ``blend``.
  * ``fit`` — scale the overlay to the base frame size before compositing.

All AUDIO strips are mixed with ffmpeg ``amix``; all VISUAL strips are chained
through ``overlay``/``blend`` over the base picture. When any visual strip is
present the video is re-encoded (libx264); with audio-only layers the video is
stream-copied so no visual quality is lost.

Injection safety
----------------
Every ffmpeg invocation is built as an argv LIST and run without a shell. No
user-supplied string (path, prompt, title) is ever interpolated into a shell
command. Filenames go in as single argv tokens; the filtergraph is assembled
from numbers and fixed labels only.
"""
from __future__ import annotations

import json
import re as _re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Union

try:
    # Shared injection-safe metadata argv helper (title/description/comment ->
    # -metadata tokens). Optional so the module imports standalone.
    from video_metadata import ffmpeg_metadata_args
except Exception:  # pragma: no cover - defensive fallback
    def ffmpeg_metadata_args(metadata=None):
        return []

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

# Type-based default linear gains. Music sits UNDER voice so narration stays
# intelligible (classic broadcast ducking ratio ~ -12 dB bed). SFX mid, voice at
# unity. Callers override per-layer with an explicit "volume".
DEFAULT_VOLUME = {"music": 0.25, "sfx": 0.85, "voice": 1.0}
_AUDIO_TYPES = set(DEFAULT_VOLUME.keys())
_VISUAL_TYPES = {"video_overlay", "effect"}
_VALID_TYPES = _AUDIO_TYPES | _VISUAL_TYPES

# Additive/photographic blend modes handled via ffmpeg `blend` (whole-frame);
# anything else uses the positioned alpha `overlay` path.
_BLEND_MODES = {"screen", "add", "lighten", "darken", "multiply",
                "difference", "overlay", "hardlight", "softlight"}

# amix normalizes by input count by default (each input scaled by 1/N), which
# guts perceived loudness. We disable that (normalize=0) and control level per
# strip via the volume filter instead — this is what makes leveling predictable.
_MIX_TIMEOUT = 300


class CompositorError(RuntimeError):
    """Raised when a composite cannot be produced (bad input, ffmpeg failure)."""


@dataclass
class _Strip:
    """One normalized AUDIO strip on the timeline (internal)."""
    kind: str
    path: Path
    start: float
    volume: float
    loop: bool
    trim: Optional[float]  # seconds; None = full strip


@dataclass
class _VStrip:
    """One normalized VISUAL strip (overlay/effect clip) on the timeline."""
    kind: str
    path: Path
    start: float
    end: Optional[float]      # seconds; None = base length
    opacity: float            # 0..1
    blend_mode: str           # "over" or a key of _BLEND_MODES
    key_color: Optional[str]  # chroma/color key target, e.g. "0x00FF00"
    key_type: str             # "chromakey" | "colorkey"
    similarity: float
    key_blend: float
    x: Optional[int]          # None = centered
    y: Optional[int]
    fit: bool                 # scale overlay to base frame


# ---------------------------------------------------------------------------
# ffprobe helpers
# ---------------------------------------------------------------------------
def _probe_duration(path: Path) -> Optional[float]:
    """Return media duration in seconds via ffprobe, or None if unknown."""
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
            capture_output=True, timeout=30, text=True,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    raw = (out.stdout or "").strip()
    try:
        d = float(raw)
        return d if d > 0 else None
    except ValueError:
        return None


def has_audio_stream(path: Path) -> bool:
    """True if the file has at least one audio stream (ffprobe). Used by tests
    and by callers wanting to know whether a clip is already scored."""
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(path)],
            capture_output=True, timeout=30, text=True,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return "audio" in (out.stdout or "")


def probe_streams(path: Path) -> dict:
    """Return {'has_video', 'has_audio', 'duration', 'width', 'height'}."""
    has_v = has_a = False
    try:
        out = subprocess.run(
            [FFPROBE, "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "csv=p=0", str(path)],
            capture_output=True, timeout=30, text=True,
        )
        types = (out.stdout or "")
        has_v = "video" in types
        has_a = "audio" in types
    except (subprocess.SubprocessError, OSError):
        pass
    width = height = None
    if has_v:
        try:
            out = subprocess.run(
                [FFPROBE, "-v", "error", "-select_streams", "v:0",
                 "-show_entries", "stream=width,height",
                 "-of", "csv=p=0:s=x", str(path)],
                capture_output=True, timeout=30, text=True,
            )
            wh = (out.stdout or "").strip().split("x")
            if len(wh) == 2:
                width, height = int(wh[0]), int(wh[1])
        except (subprocess.SubprocessError, OSError, ValueError):
            pass
    return {"has_video": has_v, "has_audio": has_a,
            "duration": _probe_duration(path), "width": width, "height": height}


# ---------------------------------------------------------------------------
# Layer normalization
# ---------------------------------------------------------------------------
# Filtergraph-safe color: a 0xRRGGBB / #RRGGBB hex or a plain color word. Anything
# else is rejected so a key color can never inject filtergraph syntax.
_COLOR_RE = _re.compile(r"^(0x|#)?[0-9a-fA-F]{6}$|^[a-zA-Z]{1,20}$")


def _safe_color(value) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    if not _COLOR_RE.match(s):
        raise CompositorError(f"unsafe key color {value!r}")
    if s.startswith("#"):
        s = "0x" + s[1:]
    return s


def _num(value, default, lo=None):
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if lo is not None:
        v = max(lo, v)
    return v


def _normalize_layers(layers: Sequence[dict]):
    """Validate + normalize public layer dicts into (audio_strips, visual_strips).

    Raises CompositorError on a missing/invalid path or unknown type. Unknown
    keys are ignored so the schema can grow without breaking callers. Visual
    strips preserve their ORIGINAL order (compositing is stack-order sensitive).
    """
    audio: List[_Strip] = []
    visual: List[_VStrip] = []
    for i, layer in enumerate(layers):
        if not isinstance(layer, dict):
            raise CompositorError(f"layer[{i}] is not a dict")
        kind = str(layer.get("type", "sfx")).lower()
        if kind not in _VALID_TYPES:
            raise CompositorError(
                f"layer[{i}] type {kind!r} invalid "
                "(music|sfx|voice|video_overlay|effect)")
        raw_path = layer.get("path")
        if not raw_path:
            raise CompositorError(f"layer[{i}] missing 'path'")
        path = Path(raw_path)
        if not path.is_file():
            raise CompositorError(f"layer[{i}] path not found: {path}")
        start = _num(layer.get("start", 0.0), 0.0, lo=0.0)

        if kind in _AUDIO_TYPES:
            vol = layer.get("volume")
            vol = DEFAULT_VOLUME[kind] if vol is None else _num(vol, DEFAULT_VOLUME[kind], lo=0.0)
            trim: Optional[float] = None
            if layer.get("duration") is not None:
                trim = _num(layer["duration"], None, lo=0.0)
            elif layer.get("end") is not None:
                e = _num(layer["end"], None)
                trim = max(0.0, e - start) if e is not None else None
            loop = bool(layer.get("loop", kind == "music"))
            audio.append(_Strip(kind=kind, path=path, start=start,
                                volume=vol, loop=loop, trim=trim))
        else:  # visual
            end = None
            if layer.get("end") is not None:
                end = _num(layer["end"], None)
            elif layer.get("duration") is not None:
                d = _num(layer["duration"], None, lo=0.0)
                end = (start + d) if d is not None else None
            opacity = _num(layer.get("opacity", 1.0), 1.0, lo=0.0)
            opacity = min(1.0, opacity)
            blend_mode = str(layer.get("blend_mode", "over")).lower()
            if blend_mode not in _BLEND_MODES and blend_mode != "over":
                blend_mode = "over"
            key_color = None
            key_type = "chromakey"
            if layer.get("chromakey"):
                key_color = _safe_color(layer.get("chromakey"))
                key_type = "chromakey"
            elif layer.get("colorkey"):
                key_color = _safe_color(layer.get("colorkey"))
                key_type = "colorkey"
            similarity = _num(layer.get("similarity", 0.30), 0.30, lo=0.01)
            key_blend = _num(layer.get("key_blend", 0.10), 0.10, lo=0.0)
            x = layer.get("x")
            y = layer.get("y")
            x = int(x) if isinstance(x, (int, float)) else None
            y = int(y) if isinstance(y, (int, float)) else None
            # additive blend modes need a full-frame overlay -> force fit.
            fit = bool(layer.get("fit", False)) or (blend_mode != "over")
            visual.append(_VStrip(
                kind=kind, path=path, start=start, end=end, opacity=opacity,
                blend_mode=blend_mode, key_color=key_color, key_type=key_type,
                similarity=similarity, key_blend=key_blend, x=x, y=y, fit=fit))
    return audio, visual


# ---------------------------------------------------------------------------
# The core compose() engine
# ---------------------------------------------------------------------------
def compose(base_video_path: Union[str, Path],
            layers: Sequence[dict],
            output_path: Union[str, Path],
            *,
            keep_base_audio: bool = False,
            base_audio_volume: float = 1.0,
            total_duration: Optional[float] = None,
            metadata: Optional[dict] = None) -> Path:
    """Assemble ``base_video_path`` + audio ``layers`` into a mixed MP4.

    This is the Blender-sequencer assembly call: the base video is the picture
    track; each entry in ``layers`` is an audio strip placed on the timeline
    (see the module docstring for the layer schema). All strips are volume-
    scaled, delayed to their ``start`` offset, optionally looped/trimmed, then
    mixed with ffmpeg ``amix`` (normalize disabled) and muxed over the video.

    Args:
        base_video_path: a finished video (draft mp4). Its VIDEO is stream-copied.
        layers: list of {type, path, start, volume, loop, duration/end} dicts.
        output_path: destination mp4 (overwritten).
        keep_base_audio: if True and the base already has audio, that audio is
            mixed in too (scaled by ``base_audio_volume``). Default False — a
            silent ``anullsrc`` base track is replaced, which is the point.
        base_audio_volume: gain for the base's own audio when kept.
        total_duration: force the output length (seconds). Default = the base
            video length, so ``-shortest`` clamps trailing audio to the picture.
        metadata: optional {title, description, comment} embedded as MP4 tags.

    Returns:
        Path to the written output.

    Raises:
        CompositorError on invalid input or ffmpeg failure.
    """
    base = Path(base_video_path)
    out = Path(output_path)
    if not base.is_file():
        raise CompositorError(f"base video not found: {base}")

    audio_strips, visual_strips = _normalize_layers(layers)
    base_info = probe_streams(base)
    if not base_info["has_video"]:
        raise CompositorError(f"base {base} has no video stream")
    vid_len = total_duration or base_info["duration"]
    bw = base_info.get("width") or 720
    bh = base_info.get("height") or 720

    mix_base = keep_base_audio and base_info["has_audio"]
    # When there are no explicit audio layers, pass the base's own audio through
    # untouched (a visual-only composite must not drop existing sound).
    passthru_base_audio = (not audio_strips and not mix_base
                           and base_info["has_audio"])

    if not audio_strips and not visual_strips and not mix_base:
        raise CompositorError("no layers to composite and no base audio to keep")

    # ---- build inputs (base=0, then visual inputs, then audio inputs) -----
    cmd: List[str] = [FFMPEG, "-y", "-i", str(base)]
    vis_idx: List[int] = []
    idx = 1
    for v in visual_strips:
        cmd += ["-i", str(v.path)]
        vis_idx.append(idx)
        idx += 1
    aud_idx: List[int] = []
    for s in audio_strips:
        # -stream_loop -1 BEFORE an input loops it indefinitely; length is then
        # clamped by -t / -shortest. Only music beds loop.
        if s.loop:
            cmd += ["-stream_loop", "-1"]
        cmd += ["-i", str(s.path)]
        aud_idx.append(idx)
        idx += 1

    filt_parts: List[str] = []

    # ---- VIDEO chain: overlay/blend each visual strip over the base --------
    end_default = vid_len or base_info["duration"] or 0.0
    if visual_strips:
        running = "vbase"
        filt_parts.append(f"[0:v]setsar=1[{running}]")
        for n, (v, in_idx) in enumerate(zip(visual_strips, vis_idx)):
            end = v.end if v.end is not None else end_default
            ov = f"ov{n}"
            steps = [f"[{in_idx}:v]"]
            chain = []
            if v.key_color:
                chain.append(
                    f"{v.key_type}=color={v.key_color}:"
                    f"similarity={v.similarity:.3f}:blend={v.key_blend:.3f}")
            if v.fit:
                chain.append(f"scale={bw}:{bh}")
            # delay the overlay so its own t=0 lands at `start` on the timeline
            if v.start and v.start > 0:
                chain.append(f"setpts=PTS-STARTPTS+{v.start:.3f}/TB")
            else:
                chain.append("setpts=PTS-STARTPTS")
            filt_parts.append("".join(steps) + ",".join(chain) + f"[{ov}]")

            gate = f"enable='between(t,{v.start:.3f},{end:.3f})'" if end else ""
            nxt = f"vmix{n}"
            if v.blend_mode != "over":
                # additive/photographic blend over the full frame (glow/energy).
                op = f":all_opacity={v.opacity:.3f}" if v.opacity < 1.0 else ""
                seg = f"[{running}][{ov}]blend=all_mode={v.blend_mode}{op}"
                if gate:
                    seg += f":{gate}"
                filt_parts.append(seg + f"[{nxt}]")
            else:
                pos = (f"{v.x}:{v.y}" if (v.x is not None and v.y is not None)
                       else "(W-w)/2:(H-h)/2")
                # opacity for the alpha-overlay path: pre-multiply overlay alpha
                if v.opacity < 1.0:
                    filt_parts.append(
                        f"[{ov}]format=rgba,colorchannelmixer=aa={v.opacity:.3f}[{ov}o]")
                    ov = f"{ov}o"
                seg = f"[{running}][{ov}]overlay={pos}"
                if gate:
                    seg += f":{gate}"
                filt_parts.append(seg + f"[{nxt}]")
            running = nxt
        video_out_label = running
    else:
        video_out_label = None  # stream-copy the base video

    # ---- AUDIO chain: volume/delay/trim each strip, amix ------------------
    mix_labels: List[str] = []

    def _audio_chain(in_idx: int, vol: float, start: float,
                     trim: Optional[float], label: str):
        # Numbers and fixed labels only — never user strings.
        steps = [f"[{in_idx}:a]aresample=44100", f"volume={vol:.4f}"]
        if trim is not None and trim > 0:
            steps.append(f"atrim=0:{trim:.3f}")
        if start and start > 0:
            ms = int(round(start * 1000))
            steps.append(f"adelay={ms}|{ms}")
        steps.append("aformat=sample_fmts=fltp:channel_layouts=stereo")
        filt_parts.append(",".join(steps) + f"[{label}]")

    for si, (s, in_idx) in enumerate(zip(audio_strips, aud_idx)):
        label = f"a{si}"
        _audio_chain(in_idx, s.volume, s.start, s.trim, label)
        mix_labels.append(label)
    if mix_base:
        _audio_chain(0, base_audio_volume, 0.0, None, "abase")
        mix_labels.append("abase")

    audio_out_label = None
    if mix_labels:
        if len(mix_labels) == 1:
            filt_parts.append(f"[{mix_labels[0]}]anull[aout]")
        else:
            joined = "".join(f"[{l}]" for l in mix_labels)
            filt_parts.append(
                f"{joined}amix=inputs={len(mix_labels)}:normalize=0:"
                f"dropout_transition=0[aout]")
        audio_out_label = "aout"

    # ---- assemble command -------------------------------------------------
    if filt_parts:
        cmd += ["-filter_complex", ";".join(filt_parts)]

    # video map + codec
    if video_out_label:
        cmd += ["-map", f"[{video_out_label}]", "-c:v", "libx264",
                "-preset", "fast", "-pix_fmt", "yuv420p"]
    else:
        cmd += ["-map", "0:v", "-c:v", "copy"]

    # audio map + codec
    if audio_out_label:
        cmd += ["-map", f"[{audio_out_label}]", "-c:a", "aac", "-b:a", "192k"]
    elif passthru_base_audio:
        cmd += ["-map", "0:a", "-c:a", "copy"]

    if vid_len:
        cmd += ["-t", f"{float(vid_len):.3f}"]
    else:
        cmd += ["-shortest"]
    cmd += ffmpeg_metadata_args(metadata)
    cmd += ["-movflags", "+faststart", str(out)]

    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=_MIX_TIMEOUT, text=True)
    except (subprocess.SubprocessError, OSError) as e:
        raise CompositorError(f"ffmpeg composite failed to launch: {e}") from e
    if proc.returncode != 0 or not out.is_file():
        raise CompositorError(
            f"ffmpeg composite failed (rc={proc.returncode}): "
            f"{(proc.stderr or '')[-700:]}")
    return out


# ---------------------------------------------------------------------------
# Convenience: mux a single ready audio track onto a video (the simple path)
# ---------------------------------------------------------------------------
def mux_audio(base_video_path: Union[str, Path],
              audio_path: Union[str, Path],
              output_path: Union[str, Path],
              *,
              volume: float = 1.0,
              metadata: Optional[dict] = None) -> Path:
    """Replace a video's (silent) audio with one finished audio track.

    Thin wrapper over compose() with a single voice/sfx-level strip. This is the
    one-liner behind the "add sound to my silent clip" flow.
    """
    return compose(base_video_path,
                   [{"type": "sfx", "path": str(audio_path), "volume": volume}],
                   output_path, metadata=metadata)


def concat_videos(video_paths: Sequence[Union[str, Path]],
                  output_path: Union[str, Path]) -> Path:
    """Concatenate finished clips (re-encode via concat filter) into one video.

    Useful as the "base video" builder before compose() lays music over the whole
    sequence. Re-encodes (not stream-copy) so clips with differing params join
    cleanly. Audio is normalized to a silent-safe stereo track per clip so the
    concat is valid even if some inputs are silent.
    """
    paths = [Path(p) for p in video_paths]
    for p in paths:
        if not p.is_file():
            raise CompositorError(f"concat input not found: {p}")
    out = Path(output_path)
    if not paths:
        raise CompositorError("concat_videos: no inputs")

    cmd: List[str] = [FFMPEG, "-y"]
    for p in paths:
        cmd += ["-i", str(p)]
    # Build [i:v][i:a] pairs; synthesize silence for inputs missing audio.
    parts: List[str] = []
    labels: List[str] = []
    for i, p in enumerate(paths):
        info = probe_streams(p)
        v = f"[{i}:v]scale=720:720:force_original_aspect_ratio=decrease,pad=720:720:(ow-iw)/2:(oh-ih)/2,setsar=1[v{i}]"
        parts.append(v)
        if info["has_audio"]:
            parts.append(f"[{i}:a]aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo[a{i}]")
        else:
            dur = info["duration"] or 5.0
            parts.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{dur:.3f}[a{i}]")
        labels.append(f"[v{i}][a{i}]")
    concat = "".join(labels) + f"concat=n={len(paths)}:v=1:a=1[vout][aout]"
    filtergraph = ";".join(parts + [concat])
    cmd += ["-filter_complex", filtergraph, "-map", "[vout]", "-map", "[aout]",
            "-c:v", "libx264", "-preset", "fast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-movflags", "+faststart", str(out)]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=_MIX_TIMEOUT, text=True)
    except (subprocess.SubprocessError, OSError) as e:
        raise CompositorError(f"concat failed to launch: {e}") from e
    if proc.returncode != 0 or not out.is_file():
        raise CompositorError(
            f"concat failed (rc={proc.returncode}): {(proc.stderr or '')[-600:]}")
    return out


if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3:
        b, o = sys.argv[1], sys.argv[2]
        ls = json.loads(sys.argv[3]) if len(sys.argv) > 3 else []
        print(compose(b, ls, o))
    else:
        print(__doc__)
