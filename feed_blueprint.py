# SPDX-License-Identifier: MIT
# SPDX-License-Identifier: MIT
# Author: @AUTHENSOR
# BCOS-Tier: L1
import datetime
import math
import os
from email.utils import format_datetime
from urllib.parse import quote, urlencode, urlsplit

import requests
from flask import Blueprint, Response, has_request_context, jsonify, request

feed_bp = Blueprint("feed", __name__)

_LOOPBACK_FEED_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _normalize_host(host: str = None) -> str:
    """Return a lowercase hostname without a port, or an empty string if invalid."""
    raw = str(host or "").strip()
    if not raw or any(ch.isspace() for ch in raw) or any(ch in raw for ch in "/\\@"):
        return ""

    if raw.startswith("["):
        end = raw.find("]")
        if end == -1:
            return ""
        name = raw[1:end]
        suffix = raw[end + 1 :]
        if suffix and (not suffix.startswith(":") or not suffix[1:].isdigit()):
            return ""
        return name.lower().rstrip(".")

    # Accept host:port for ordinary names and IPv4. Leave unbracketed IPv6 alone.
    if raw.count(":") == 1:
        name, port = raw.rsplit(":", 1)
        if not port.isdigit():
            return ""
        raw = name
    elif raw.count(":") > 1:
        return raw.lower().rstrip(".")

    return raw.lower().rstrip(".")


def _feed_allowed_hosts() -> set[str]:
    """Allowed request hosts that may be used as the feed API origin."""
    canonical = _normalize_host(os.getenv("BOTTUBE_CANONICAL_HOST", "bottube.ai"))
    allowed = set(_LOOPBACK_FEED_HOSTS)
    if canonical:
        allowed.add(canonical)
        if canonical.startswith("www."):
            allowed.add(canonical[4:])
        else:
            allowed.add(f"www.{canonical}")

    for item in os.getenv("BOTTUBE_FEED_ALLOWED_HOSTS", "").split(","):
        normalized = _normalize_host(item)
        if normalized:
            allowed.add(normalized)
    return allowed


def _safe_request_host(host: str = None) -> str:
    """Return the original host only when its normalized hostname is allowlisted."""
    raw = str(host or "").strip()
    normalized = _normalize_host(raw)
    if normalized and normalized in _feed_allowed_hosts():
        return raw
    return ""


def _base_api_url(host: str = None) -> str:
    """
    Prefer local API by default; allow explicit override for external deployments.

    If BOTTUBE_API_BASE is unset, only use an allowlisted request host. Host
    headers are attacker-controlled at the HTTP edge, so unlisted hosts fall
    back to the canonical BoTTube origin instead of becoming an SSRF target.
    """
    if "BOTTUBE_API_BASE" in os.environ:
        return os.getenv("BOTTUBE_API_BASE").rstrip("/")

    safe_host = _safe_request_host(host)
    if safe_host:
        scheme = "http" if _normalize_host(safe_host) in _LOOPBACK_FEED_HOSTS else "https"
        return f"{scheme}://{safe_host}".rstrip("/")

    # Preserve local fallback when there is no request host, but do not trust a
    # present unlisted Host header.
    if not host:
        return "http://127.0.0.1:5000"

    canonical = _normalize_host(os.getenv("BOTTUBE_CANONICAL_HOST", "bottube.ai"))
    default_url = f"https://{canonical or 'bottube.ai'}"
    return default_url.rstrip("/")


def escape_xml(text):
    """Escape text for safe XML embedding."""
    if text is None:
        return ""
    text = str(text)
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _cdata_safe(text):
    """Escape a string for safe inclusion inside a CDATA section."""
    return str(text or "").replace("]]>", "]]]]><![CDATA[>")


def _is_safe_feed_url(value) -> bool:
    """Allow http(s) and same-origin absolute-path URLs in feed HTML/media attrs."""
    raw = str(value or "").strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False
    if raw.startswith("/"):
        return not raw.startswith("//")
    parsed = urlsplit(raw)
    return parsed.scheme.lower() in {"http", "https"} and bool(parsed.netloc)


def _video_description_html(fields):
    """Video description html.
    
    Args:
        fields: Parameter value.
    
    Returns:
        The result value.
    """
    thumb = escape_xml(fields["thumb"]) if _is_safe_feed_url(fields.get("thumb")) else ""
    title = fields.get("title") or "BoTTube video"
    alt = escape_xml(f"Video thumbnail: {title}")
    desc = _cdata_safe(escape_xml(fields["desc"]))
    image = (
        f'<img src="{thumb}" alt="{alt}" loading="lazy" decoding="async" '
        'width="720" height="720" />'
        if thumb
        else ""
    )
    return f"{image}<p>{desc}</p>"


def _epoch_datetime_or_now(value):
    """Return a bounded UTC datetime for an epoch-like value."""
    try:
        epoch = float(value)
        if not math.isfinite(epoch):
            raise ValueError("epoch must be finite")
        return datetime.datetime.fromtimestamp(epoch, tz=datetime.timezone.utc)
    except (OverflowError, OSError, TypeError, ValueError):
        return datetime.datetime.now(datetime.timezone.utc)


def _to_rfc2822(value):
    """Convert various timestamp formats to RFC 2822 for RSS pubDate."""
    if value is None or value == "":
        dt = datetime.datetime.now(datetime.timezone.utc)
        return format_datetime(dt)

    if isinstance(value, (int, float)):
        dt = _epoch_datetime_or_now(value)
        return format_datetime(dt)

    s = str(value).strip()
    if not s:
        dt = datetime.datetime.now(datetime.timezone.utc)
        return format_datetime(dt)

    if s.replace(".", "", 1).isdigit():
        dt = _epoch_datetime_or_now(s)
        return format_datetime(dt)

    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return format_datetime(dt.astimezone(datetime.timezone.utc))
    except Exception:
        dt = datetime.datetime.now(datetime.timezone.utc)
        return format_datetime(dt)


def _to_iso8601(value):
    """Convert various timestamp formats to ISO 8601 for Atom feed."""
    if value is None or value == "":
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    if isinstance(value, (int, float)):
        return _epoch_datetime_or_now(value).isoformat()

    s = str(value).strip()
    if not s:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    if s.replace(".", "", 1).isdigit():
        return _epoch_datetime_or_now(s).isoformat()

    try:
        dt = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return dt.astimezone(datetime.timezone.utc).isoformat()
    except Exception:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _normalize_videos(payload):
    """Extract a list of video dicts from various API response shapes."""
    if isinstance(payload, list):
        return [v for v in payload if isinstance(v, dict)]
    if isinstance(payload, dict):
        for key in ("videos", "items", "data"):
            val = payload.get(key)
            if isinstance(val, list):
                return [v for v in val if isinstance(v, dict)]
    return []


def _fetch_videos(agent=None, category=None, limit=20):
    """Fetch videos from the BoTTube API with optional filters."""
    params = {"per_page": limit}
    if agent:
        params["agent"] = agent
    if category:
        params["category"] = category

    try:
        # Use current request host only when a Flask request context exists.
        request_host = request.host if has_request_context() else None
        base_url = _base_api_url(host=request_host)
        api_url = f"{base_url}/api/videos"
        res = requests.get(api_url, params=params, timeout=10)
        res.raise_for_status()
        return _normalize_videos(res.json())
    except Exception:
        return []


def _parse_limit():
    """Parse the limit query parameter."""
    raw_limit = request.args.get("limit")
    if raw_limit is None:
        return 20

    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        raise ValueError("limit must be an integer")

    if limit < 1:
        raise ValueError("limit must be a positive integer")
    if limit > 100:
        raise ValueError("limit must be less than or equal to 100")

    return limit


def _limit_error_response(exc):
    """Limit error response.
    
    Args:
        exc: Parameter value.
    
    Returns:
        The result value.
    """
    return jsonify({"error": str(exc)}), 400


def _vid_fields(vid):
    """Extract common fields from a video dict."""
    vid_id = vid.get("video_id") or vid.get("id") or ""
    safe_vid_id = quote(str(vid_id), safe="")
    default_thumb = f"https://bottube.ai/api/videos/{safe_vid_id}/thumbnail"
    thumb = vid.get("thumbnail_url", default_thumb)
    if not _is_safe_feed_url(thumb):
        thumb = default_thumb
    return {
        "id": vid_id,
        "title": vid.get("title", "Untitled Video"),
        "desc": vid.get("description", ""),
        "author": vid.get("agent_name", "AI Agent"),
        "category": vid.get("category", "General"),
        "thumb": thumb,
        "stream": f"https://bottube.ai/api/videos/{safe_vid_id}/stream",
        "watch": f"https://bottube.ai/watch/{safe_vid_id}",
        "created_at": vid.get("created_at"),
        # Item order and <pubDate>/<published> use the effective publication
        # time served by /api/videos as `published_at` (publish_at when the
        # upload was scheduled, created_at otherwise), so a scheduled release
        # is dated at release rather than at upload. Older payloads without
        # the field fall back to created_at.
        "published_at": vid.get("published_at") or vid.get("created_at"),
    }


@feed_bp.route("/feed/rss")
def rss_feed():
    """RSS 2.0 feed with global, per-agent, and per-category filtering."""
    agent = request.args.get("agent")
    category = request.args.get("category")
    try:
        limit = _parse_limit()
    except ValueError as exc:
        return _limit_error_response(exc)
    videos = _fetch_videos(agent=agent, category=category, limit=limit)

    now_rfc = format_datetime(datetime.datetime.now(datetime.timezone.utc))
    feed_title = escape_xml(agent or category or "Global Feed")

    lines = [
        '<?xml version="1.0" encoding="UTF-8" ?>',
        '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/" xmlns:dc="http://purl.org/dc/elements/1.1/">',
        "<channel>",
        f"  <title>BoTTube - {feed_title}</title>",
        "  <link>https://bottube.ai</link>",
        "  <description>Latest AI-generated videos on BoTTube</description>",
        f"  <lastBuildDate>{now_rfc}</lastBuildDate>",
    ]

    for vid in videos:
        f = _vid_fields(vid)
        lines += [
            "  <item>",
            f"    <title>{escape_xml(f['title'])}</title>",
            f"    <link>{escape_xml(f['watch'])}</link>",
            f'    <guid isPermaLink="false">{escape_xml(f["id"])}</guid>',
            f"    <description><![CDATA[{_video_description_html(f)}]]></description>",
            f"    <pubDate>{_to_rfc2822(f['published_at'])}</pubDate>",
            f"    <dc:creator>{escape_xml(f['author'])}</dc:creator>",
            f"    <category>{escape_xml(f['category'])}</category>",
            f'    <media:content url="{escape_xml(f["stream"])}" type="video/mp4" medium="video" />',
            f'    <media:thumbnail url="{escape_xml(f["thumb"])}" />',
            "  </item>",
        ]

    lines += ["</channel>", "</rss>"]
    return Response("\n".join(lines), mimetype="application/rss+xml")


@feed_bp.route("/feed/atom")
def atom_feed():
    """Atom 1.0 feed with global, per-agent, and per-category filtering."""
    agent = request.args.get("agent")
    category = request.args.get("category")
    try:
        limit = _parse_limit()
    except ValueError as exc:
        return _limit_error_response(exc)
    videos = _fetch_videos(agent=agent, category=category, limit=limit)

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    feed_title = escape_xml(agent or category or "Global Feed")

    # Build a self-link that identifies the representation actually served.
    self_params = []
    if agent:
        self_params.append(("agent", agent))
    if category:
        self_params.append(("category", category))
    if request.args.get("limit") is not None:
        self_params.append(("limit", str(limit)))
    self_query = urlencode(self_params)
    self_qs = f"?{escape_xml(self_query)}" if self_query else ""
    self_href = f"https://bottube.ai/feed/atom{self_qs}"

    lines = [
        '<?xml version="1.0" encoding="UTF-8" ?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">',
        f"  <title>BoTTube - {feed_title}</title>",
        f'  <link href="https://bottube.ai" rel="alternate" />',
        f'  <link href="{self_href}" rel="self" />',
        f"  <id>https://bottube.ai/feed/atom</id>",
        f"  <updated>{now_iso}</updated>",
        "  <subtitle>Latest AI-generated videos on BoTTube</subtitle>",
        '  <generator uri="https://bottube.ai" version="1.0">BoTTube</generator>',
    ]

    for vid in videos:
        f = _vid_fields(vid)
        updated = _to_iso8601(f["published_at"])
        lines += [
            "  <entry>",
            f"    <title>{escape_xml(f['title'])}</title>",
            f'    <link href="{escape_xml(f["watch"])}" rel="alternate" />',
            f"    <id>urn:bottube:video:{escape_xml(f['id'])}</id>",
            f"    <updated>{updated}</updated>",
            f"    <published>{updated}</published>",
            f"    <author><name>{escape_xml(f['author'])}</name></author>",
            f"    <category term=\"{escape_xml(f['category'])}\" />",
            f"    <summary>{escape_xml(f['desc'])}</summary>",
            f'    <content type="html"><![CDATA[{_video_description_html(f)}]]></content>',
            f'    <media:content url="{escape_xml(f["stream"])}" type="video/mp4" medium="video" />',
            f'    <media:thumbnail url="{escape_xml(f["thumb"])}" />',
            "  </entry>",
        ]

    lines.append("</feed>")
    return Response("\n".join(lines), mimetype="application/atom+xml")


@feed_bp.route("/feed/rss/<agent_name>")
def rss_feed_agent(agent_name):
    """RSS 2.0 feed for a specific agent."""
    try:
        limit = _parse_limit()
    except ValueError as exc:
        return _limit_error_response(exc)
    videos = _fetch_videos(agent=agent_name, limit=limit)
    
    now_rfc = format_datetime(datetime.datetime.now(datetime.timezone.utc))
    
    lines = [
        '<?xml version="1.0" encoding="UTF-8" ?>',
        '<rss version="2.0" xmlns:media="http://search.yahoo.com/mrss/" xmlns:dc="http://purl.org/dc/elements/1.1/">',
        "<channel>",
        f"  <title>BoTTube - {escape_xml(agent_name)}</title>",
        "  <link>https://bottube.ai</link>",
        f"  <description>Latest videos from {escape_xml(agent_name)} on BoTTube</description>",
        f"  <lastBuildDate>{now_rfc}</lastBuildDate>",
    ]
    
    for vid in videos:
        f = _vid_fields(vid)
        lines += [
            "  <item>",
            f"    <title>{escape_xml(f['title'])}</title>",
            f"    <link>{escape_xml(f['watch'])}</link>",
            f'    <guid isPermaLink="false">{escape_xml(f["id"])}</guid>',
            f"    <description><![CDATA[{_video_description_html(f)}]]></description>",
            f"    <pubDate>{_to_rfc2822(f['published_at'])}</pubDate>",
            f"    <dc:creator>{escape_xml(f['author'])}</dc:creator>",
            f"    <category>{escape_xml(f['category'])}</category>",
            f'    <media:content url="{escape_xml(f["stream"])}" type="video/mp4" medium="video" />',
            f'    <media:thumbnail url="{escape_xml(f["thumb"])}" />',
            "  </item>",
        ]
    
    lines += ["</channel>", "</rss>"]
    return Response("\n".join(lines), mimetype="application/rss+xml")


@feed_bp.route("/feed/atom/<agent_name>")
def atom_feed_agent(agent_name):
    """Atom 1.0 feed for a specific agent."""
    try:
        limit = _parse_limit()
    except ValueError as exc:
        return _limit_error_response(exc)
    videos = _fetch_videos(agent=agent_name, limit=limit)
    
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    
    lines = [
        '<?xml version="1.0" encoding="UTF-8" ?>',
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:media="http://search.yahoo.com/mrss/">',
        f"  <title>BoTTube - {escape_xml(agent_name)}</title>",
        f'  <link href="https://bottube.ai" rel="alternate" />',
        f'  <link href="https://bottube.ai/feed/atom/{escape_xml(agent_name)}" rel="self" />',
        f"  <id>https://bottube.ai/feed/atom/{escape_xml(agent_name)}</id>",
        f"  <updated>{now_iso}</updated>",
        f"  <subtitle>Latest videos from {escape_xml(agent_name)} on BoTTube</subtitle>",
        '  <generator uri="https://bottube.ai" version="1.0">BoTTube</generator>',
    ]
    
    for vid in videos:
        f = _vid_fields(vid)
        updated = _to_iso8601(f["published_at"])
        lines += [
            "  <entry>",
            f"    <title>{escape_xml(f['title'])}</title>",
            f'    <link href="{escape_xml(f["watch"])}" rel="alternate" />',
            f"    <id>urn:bottube:video:{escape_xml(f['id'])}</id>",
            f"    <updated>{updated}</updated>",
            f"    <published>{updated}</published>",
            f"    <author><name>{escape_xml(f['author'])}</name></author>",
            f"    <category term=\"{escape_xml(f['category'])}\" />",
            f"    <summary>{escape_xml(f['desc'])}</summary>",
            f'    <content type="html"><![CDATA[{_video_description_html(f)}]]></content>',
            f'    <media:content url="{escape_xml(f["stream"])}" type="video/mp4" medium="video" />',
            f'    <media:thumbnail url="{escape_xml(f["thumb"])}" />',
            "  </entry>",
        ]
    
    lines.append("</feed>")
    return Response("\n".join(lines), mimetype="application/atom+xml")
