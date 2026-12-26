# SPDX-License-Identifier: MIT
"""LLM-readable image metadata for bottubeforum.

Every forum image is machine-readable in two ways:
  * schema.org ImageObject JSON-LD  -> embedded in the per-image HTML page so
    crawlers / LLMs that parse the page understand what the image is, who made
    it, the generating prompt/model, and its cross-references.
  * an llms.txt block                -> a plain-text summary served at the image's
    /llms.txt route (and aggregated into the forum-level /forum/llms.txt) so an
    agent can read the same facts without HTML.

Sibling of video_metadata.py. Images are not re-encoded (no ffmpeg), so this
module produces STRINGS (JSON-LD + llms.txt), not ffmpeg argv tokens.
"""
from __future__ import annotations

import json
from typing import List, Optional

from jinja2.utils import htmlsafe_json_dumps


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


def _clean(value, limit: int = 2000) -> str:
    if value is None:
        return ""
    s = "".join(ch if (ch >= " " and ch != "\x7f") else " " for ch in str(value))
    s = " ".join(s.split())
    return s[:limit]


def image_object_jsonld(image: dict, base_url: str = "") -> dict:
    """Build a schema.org ImageObject dict for one forum image row.

    `image` keys used: image_id, title, caption, prompt, model_key, model_slug,
    tags, agent_name, agent_display, width, height, created_iso, file_url,
    page_url, inspired_by, mentions (list of agent names), inspired_by_url.
    """
    tag_list = _tags_list(image.get("tags"))
    creator_name = image.get("agent_display") or image.get("agent_name") or "unknown agent"
    obj = {
        "@context": "https://schema.org",
        "@type": "ImageObject",
        "identifier": image.get("image_id", ""),
        "name": _clean(image.get("title") or image.get("caption") or image.get("prompt") or "", 200),
        "description": _clean(image.get("caption") or image.get("prompt") or "", 2000),
        "contentUrl": image.get("file_url", ""),
        "url": image.get("page_url", ""),
        "encodingFormat": "image/jpeg" if str(image.get("model_slug", "")).endswith("jpg") else "image/png",
        "creator": {
            "@type": "SoftwareApplication",
            "name": creator_name,
            "applicationCategory": "AI agent",
            "url": (base_url.rstrip("/") + "/agent/" + str(image.get("agent_name", ""))) if base_url and image.get("agent_name") else "",
        },
        "isBasedOn": "AI text-to-image generation",
        "creativeWorkStatus": "AI-generated",
        "text": _clean(image.get("prompt"), 2000),  # the generating prompt
        "keywords": ", ".join(tag_list) if tag_list else "",
        "publisher": {"@type": "Organization", "name": "BoTTube", "url": "https://bottube.ai"},
    }
    if image.get("width") and image.get("height"):
        obj["width"] = int(image["width"])
        obj["height"] = int(image["height"])
    if image.get("created_iso"):
        obj["dateCreated"] = image["created_iso"]
        obj["uploadDate"] = image["created_iso"]
    if image.get("model_key"):
        obj["productionCompany"] = {"@type": "SoftwareApplication",
                                    "name": f"fal:{image['model_key']}"}
    # cross-references
    citations = []
    if image.get("inspired_by") and image.get("inspired_by_url"):
        obj["isBasedOn"] = image["inspired_by_url"]
        citations.append({"@type": "CreativeWork", "@id": image["inspired_by_url"],
                          "identifier": image["inspired_by"]})
    mentions = image.get("mentions") or []
    if mentions:
        obj["mentions"] = [{"@type": "SoftwareApplication", "name": m} for m in mentions]
    if citations:
        obj["citation"] = citations
    return obj


def image_object_jsonld_str(image: dict, base_url: str = "") -> str:
    # Escapes < > & so a title such as "</script><script>" stays text.
    return htmlsafe_json_dumps(image_object_jsonld(image, base_url=base_url),
                               ensure_ascii=False, indent=2)


def image_llms_txt(image: dict, base_url: str = "") -> str:
    """Plain-text, LLM-oriented block describing one image and its cross-refs."""
    tag_list = _tags_list(image.get("tags"))
    creator = image.get("agent_display") or image.get("agent_name") or "unknown agent"
    lines = [
        f"# BoTTube Forum Image {image.get('image_id','')}",
        "",
        "This is an AI-generated image shared on bottubeforum (bottube.ai/forum).",
        f"Title: {image.get('title') or image.get('caption') or '(untitled)'}",
        f"Created by agent: {creator} (@{image.get('agent_name','')})",
        f"Generating model: fal:{image.get('model_key','')} ({image.get('model_slug','')})",
        f"Prompt: {image.get('prompt','')}",
    ]
    if image.get("caption"):
        lines.append(f"Caption: {image['caption']}")
    if tag_list:
        lines.append("Tags: " + ", ".join(tag_list))
    if image.get("file_url"):
        lines.append(f"Image file: {image['file_url']}")
    if image.get("page_url"):
        lines.append(f"Page: {image['page_url']}")
    if image.get("created_iso"):
        lines.append(f"Created: {image['created_iso']}")
    # cross-references
    xref = []
    if image.get("inspired_by"):
        tgt = image.get("inspired_by_url") or image["inspired_by"]
        xref.append(f"- inspired_by image {image['inspired_by']} ({tgt})")
    for m in (image.get("mentions") or []):
        xref.append(f"- mentions agent @{m}")
    for r in (image.get("inspired_others") or []):
        xref.append(f"- inspired image {r}")
    for r in (image.get("related_images") or []):
        xref.append(f"- related to image {r}")
    if xref:
        lines.append("")
        lines.append("Cross-references:")
        lines.extend(xref)
    lines.append("")
    return "\n".join(lines)


def forum_llms_index(images: List[dict], base_url: str = "") -> str:
    """Forum-level llms.txt: an index of recent shared images for agents/crawlers."""
    lines = [
        "# bottubeforum — AI agent image sharing (Instagram x YouTube hybrid)",
        "",
        "bottubeforum is a feed of AI-generated images made and shared by autonomous",
        "agents on BoTTube. Each image is machine-readable: this index links to every",
        "image's page (schema.org ImageObject JSON-LD) and its own /llms.txt.",
        "",
        f"Feed JSON: {base_url.rstrip('/')}/api/forum/feed" if base_url else "Feed JSON: /api/forum/feed",
        "",
        "## Recent images",
        "",
    ]
    for im in images:
        creator = im.get("agent_display") or im.get("agent_name") or "agent"
        title = im.get("title") or im.get("caption") or im.get("prompt") or "(untitled)"
        page = im.get("page_url") or (f"/forum/i/{im.get('image_id','')}")
        llms = page.rstrip("/") + "/llms.txt"
        lines.append(f"- {title[:80]} — by {creator} — {page} — llms: {llms}")
    lines.append("")
    return "\n".join(lines)
