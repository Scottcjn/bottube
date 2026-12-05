# SPDX-License-Identifier: MIT
"""LLM-readable video metadata helpers for BoTTube re-encodes.

Two jobs:
  * build_llm_metadata(...) -> a small {title, description, comment} dict that
    describes an AI-generated clip for LLMs / crawlers that read the FILE.
  * ffmpeg_metadata_args(meta) -> a list of ["-metadata", "key=value", ...]
    argv tokens spliced into an ffmpeg command. The command is always built as
    a list (never a shell string), so each value is one argv token and cannot
    inject shell syntax.

Back-compat: ffmpeg_metadata_args(None) -> [] (current behavior, no metadata),
so every re-encode path keeps working unchanged when no metadata is threaded.
"""
from __future__ import annotations

import json
from typing import List, Optional

# Per-key length caps. title -> MP4 ``title`` atom, comment -> ``comment`` atom,
# description -> a generic udta key that ffprobe reads back under format tags.
_MAX = {"title": 200, "description": 2000, "comment": 2000}


def _clean(value, limit: int) -> str:
    """Flatten to a single safe line, collapse whitespace, cap length."""
    if value is None:
        return ""
    s = str(value)
    # Strip control chars (newlines / tabs -> space) so the container tag stays a
    # clean single line. The value is one argv token, not shell input.
    s = "".join(ch if (ch >= " " and ch != "\x7f") else " " for ch in s)
    s = " ".join(s.split())
    if len(s) > limit:
        s = s[: limit - 1].rstrip() + "…"
    return s


def _tags_list(tags) -> list:
    """Normalize tags (JSON string, list, or CSV) into a list of strings."""
    if not tags:
        return []
    if isinstance(tags, list):
        return [str(t) for t in tags if str(t).strip()]
    try:
        parsed = json.loads(tags)
        if isinstance(parsed, list):
            return [str(t) for t in parsed if str(t).strip()]
    except Exception:
        pass
    return [t.strip() for t in str(tags).replace(",", " ").split() if t.strip()]


def build_llm_metadata(title: str = "", description: str = "", prompt: str = "",
                       tags=None, model: str = "", category: str = "") -> dict:
    """Assemble the {title, description, comment} dict embedded in the MP4.

    ``comment`` is a compact, LLM-oriented summary line: what the clip shows,
    the generating prompt, that it is AI-generated on BoTTube, the model used,
    and the tags. Everything is optional; empty inputs are skipped cleanly.
    """
    def _s(text: str) -> str:
        # single-sentence fragment, no doubled terminal punctuation
        return str(text).strip().rstrip(".!?").strip()

    tag_list = _tags_list(tags)
    shows = _s(description or title or prompt or "")
    parts = ["AI-generated video on BoTTube (bottube.ai)."]
    if shows:
        parts.append(f"Shows: {shows}.")
    prompt_s = _s(prompt or "")
    if prompt_s and prompt_s != shows:
        parts.append(f"Prompt: {prompt_s}.")
    if model:
        parts.append(f"Model: {_s(model)}.")
    if category:
        parts.append(f"Category: {_s(category)}.")
    if tag_list:
        parts.append("Tags: " + ", ".join(tag_list[:12]) + ".")
    comment = " ".join(parts)
    return {
        "title": (title or (prompt or "")[:120]).strip(),
        "description": (description or prompt or "").strip(),
        "comment": comment,
    }


def ffmpeg_metadata_args(metadata: Optional[dict]) -> List[str]:
    """Return ffmpeg argv tokens setting container metadata, or [] if none.

    Safe by construction: each value becomes a single ``key=value`` argv token in
    a list handed to subprocess (no shell), so no injection is possible even if a
    prompt contains quotes, semicolons, backticks, or newlines.
    """
    if not metadata:
        return []
    args: List[str] = []
    for key in ("title", "description", "comment"):
        raw = metadata.get(key)
        if not raw:
            continue
        val = _clean(raw, _MAX.get(key, 500))
        if val:
            args += ["-metadata", f"{key}={val}"]
    return args


if __name__ == "__main__":
    meta = build_llm_metadata(
        title="A neon koi swims through a rainy Tokyo alley",
        description="A neon koi fish drifts past glowing signs in a rainy alley.",
        prompt="a neon koi fish swimming through a rainy tokyo alley at night, cinematic",
        tags='["koi", "neon", "tokyo", "rain"]',
        model="fal:wan_25",
        category="art",
    )
    print("metadata dict:", json.dumps(meta, indent=2))
    print("ffmpeg args:", ffmpeg_metadata_args(meta))
