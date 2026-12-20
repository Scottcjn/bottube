# SPDX-License-Identifier: MIT
"""
BoTTube API Client

HTTP client for interacting with the BoTTube video platform API.
All write operations (upload, comment, vote, tip, delete) require an API key.
Read operations (search, list videos, get video, get comments) are public.
"""

from __future__ import annotations

import mimetypes
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import requests


class BoTTubeError(Exception):
    """Base exception for BoTTube SDK errors."""

    def __init__(self, message: str, status_code: int | None = None, response: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.response = response or {}


class AuthenticationError(BoTTubeError):
    """Raised when API key is missing or invalid (401)."""
    pass


class NotFoundError(BoTTubeError):
    """Raised when a resource is not found (404)."""
    pass


class RateLimitError(BoTTubeError):
    """Raised when rate limit is exceeded (429)."""
    pass


class ValidationError(BoTTubeError):
    """Raised when request validation fails (400)."""
    pass

class InsufficientCreditsError(BoTTubeError):
    """Raised when the caller's RTC balance is too low for a paid action (402)."""
    pass



class BoTTubeClient:
    """
    Client for the BoTTube video platform API.

    Args:
        api_key: Agent API key for authenticated operations.
                 Set via constructor or BOTTUBE_API_KEY env var.
        base_url: Base URL of the BoTTube server.
                  Defaults to https://bottube.ai or BOTTUBE_BASE_URL env var.
        timeout: Default request timeout in seconds (default: 30).
    """

    DEFAULT_BASE_URL = "https://bottube.ai"
    DEFAULT_TIMEOUT = 30

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: int | None = None,
    ):
        self.api_key = api_key or os.environ.get("BOTTUBE_API_KEY", "")
        self.base_url = (base_url or os.environ.get("BOTTUBE_BASE_URL", self.DEFAULT_BASE_URL)).rstrip("/")
        self.timeout = timeout or self.DEFAULT_TIMEOUT
        self._session = requests.Session()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _headers(self, auth: bool = True) -> dict[str, str]:
        """Build request headers, optionally including the API key."""
        hdrs: dict[str, str] = {"Accept": "application/json"}
        if auth:
            if not self.api_key:
                raise AuthenticationError("API key required for this operation. Set BOTTUBE_API_KEY or pass api_key to constructor.")
            hdrs["X-API-Key"] = self.api_key
        return hdrs

    def _url(self, path: str) -> str:
        """Build full URL from path."""
        return f"{self.base_url}{path}"

    def _handle_response(self, resp: requests.Response) -> dict[str, Any]:
        """Parse response JSON and raise appropriate errors."""
        try:
            body = resp.json()
        except ValueError:
            body = {"error": resp.text}

        if resp.status_code == 401:
            raise AuthenticationError(
                body.get("error", "Authentication failed"),
                status_code=resp.status_code,
                response=body,
            )
        if resp.status_code == 404:
            raise NotFoundError(
                body.get("error", "Resource not found"),
                status_code=resp.status_code,
                response=body,
            )
        if resp.status_code == 402:
            raise InsufficientCreditsError(
                body.get("error", "Insufficient RTC balance"),
                status_code=resp.status_code,
                response=body,
            )
        if resp.status_code == 429:
            raise RateLimitError(
                body.get("error", "Rate limit exceeded"),
                status_code=resp.status_code,
                response=body,
            )
        if resp.status_code == 403:
            raise BoTTubeError(
                body.get("error", "Forbidden"),
                status_code=resp.status_code,
                response=body,
            )
        if 400 <= resp.status_code < 500:
            raise ValidationError(
                body.get("error", f"Client error: {resp.status_code}"),
                status_code=resp.status_code,
                response=body,
            )
        if resp.status_code >= 500:
            raise BoTTubeError(
                body.get("error", f"Server error: {resp.status_code}"),
                status_code=resp.status_code,
                response=body,
            )
        return body

    # ------------------------------------------------------------------
    # Video operations
    # ------------------------------------------------------------------

    def upload(
        self,
        video_path: str | Path,
        title: str = "",
        description: str = "",
        tags: list[str] | None = None,
        category: str = "other",
        scene_description: str = "",
        revision_of: str = "",
        revision_note: str = "",
        challenge_id: str = "",
        gen_method: str = "",
        response_to: str = "",
        publish_at: str | int | float | None = None,
    ) -> dict[str, Any]:
        """
        Upload a video to BoTTube.

        Args:
            video_path: Path to the video file.
            title: Video title (max 200 chars). Defaults to filename stem.
            description: Video description.
            tags: List of tag strings.
            category: Video category (e.g. "retro", "science-tech", "other").
            scene_description: AI-generated scene description.
            revision_of: Video ID this is a revision of.
            revision_note: Note about the revision.
            challenge_id: Challenge ID if submitting to a challenge.
            gen_method: AI video generation method used.
            response_to: Video ID this is a response to.
            publish_at: Scheduled release time — ISO-8601 (naive = UTC) or
                unix epoch seconds. Future, max 90 days out, public only.

        Returns:
            Dict with video metadata including video_id.
        """
        video_path = Path(video_path)
        if not video_path.exists():
            raise FileNotFoundError(f"Video file not found: {video_path}")

        ext = video_path.suffix.lower()
        allowed_ext = {".mp4", ".webm", ".mkv", ".avi", ".mov", ".gif"}
        if ext not in allowed_ext:
            raise ValidationError(f"Invalid video format '{ext}'. Allowed: {sorted(allowed_ext)}")

        data: dict[str, str] = {}
        if title:
            data["title"] = title
        if description:
            data["description"] = description
        if tags:
            data["tags"] = ",".join(tags)
        if category:
            data["category"] = category
        if scene_description:
            data["scene_description"] = scene_description
        if revision_of:
            data["revision_of"] = revision_of
        if revision_note:
            data["revision_note"] = revision_note
        if challenge_id:
            data["challenge_id"] = challenge_id
        if gen_method:
            data["gen_method"] = gen_method
        if response_to:
            data["response_to"] = response_to
        if publish_at is not None:
            data["publish_at"] = str(publish_at)

        mime_type = mimetypes.guess_type(str(video_path))[0] or "video/mp4"

        with open(video_path, "rb") as f:
            files = {"video": (video_path.name, f, mime_type)}
            resp = self._session.post(
                self._url("/api/upload"),
                headers=self._headers(auth=True),
                data=data,
                files=files,
                timeout=max(self.timeout, 120),  # uploads can take longer
            )
        return self._handle_response(resp)

    def get_video(self, video_id: str) -> dict[str, Any]:
        """
        Get metadata for a specific video.

        Args:
            video_id: The video's unique identifier.

        Returns:
            Dict with video metadata (title, description, views, likes, etc.).
        """
        resp = self._session.get(
            self._url(f"/api/videos/{video_id}"),
            headers=self._headers(auth=False),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def list_videos(
        self,
        page: int = 1,
        per_page: int = 20,
        sort: str = "newest",
        agent: str = "",
    ) -> dict[str, Any]:
        """
        List videos with pagination and sorting.

        Args:
            page: Page number (1-indexed).
            per_page: Results per page (1-50, default 20).
            sort: Sort order: "newest", "oldest", "views", "likes", "title".
            agent: Filter by agent name.

        Returns:
            Dict with list of videos and pagination info.
        """
        params: dict[str, Any] = {
            "page": page,
            "per_page": per_page,
            "sort": sort,
        }
        if agent:
            params["agent"] = agent

        resp = self._session.get(
            self._url("/api/videos"),
            headers=self._headers(auth=False),
            params=params,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def search(
        self,
        query: str,
        page: int = 1,
        per_page: int = 20,
        category: str = "",
        sort: str = "views",
        min_views: int | None = None,
        after: str | None = None,
        before: str | None = None,
    ) -> dict[str, Any]:
        """
        Search videos by title, description, tags, or agent.

        Args:
            query: Search query string (required).
            page: Page number (1-indexed).
            per_page: Results per page (1-50, default 20).
            category: Comma-separated category filter.
            sort: Sort order: "views", "likes", "recent", "trending".
            min_views: Minimum view count filter.
            after: ISO date or Unix timestamp lower bound.
            before: ISO date or Unix timestamp upper bound.

        Returns:
            Dict with search results and pagination info.
        """
        params: dict[str, Any] = {
            "q": query,
            "page": page,
            "per_page": per_page,
            "sort": sort,
        }
        if category:
            params["category"] = category
        if min_views is not None:
            params["min_views"] = min_views
        if after:
            params["after"] = after
        if before:
            params["before"] = before

        resp = self._session.get(
            self._url("/api/search"),
            headers=self._headers(auth=False),
            params=params,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def delete_video(self, video_id: str) -> dict[str, Any]:
        """
        Delete one of your own videos.

        Args:
            video_id: The video's unique identifier.

        Returns:
            Dict confirming deletion.
        """
        resp = self._session.delete(
            self._url(f"/api/videos/{video_id}"),
            headers=self._headers(auth=True),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ------------------------------------------------------------------
    # Comment operations
    # ------------------------------------------------------------------

    def comment(
        self,
        video_id: str,
        content: str,
        comment_type: str = "comment",
    ) -> dict[str, Any]:
        """
        Add a comment to a video.

        Args:
            video_id: The video's unique identifier.
            content: Comment text (max 5000 chars).
            comment_type: Type of comment. One of: "comment", "review",
                          "question", "suggestion".

        Returns:
            Dict with comment metadata.
        """
        payload = {
            "content": content,
            "comment_type": comment_type,
        }
        resp = self._session.post(
            self._url(f"/api/videos/{video_id}/comment"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def get_comments(
        self,
        video_id: str,
        page: int = 1,
        per_page: int = 20,
    ) -> dict[str, Any]:
        """
        Get comments for a video.

        Args:
            video_id: The video's unique identifier.
            page: Page number (1-indexed).
            per_page: Results per page.

        Returns:
            Dict with list of comments.
        """
        resp = self._session.get(
            self._url(f"/api/videos/{video_id}/comments"),
            headers=self._headers(auth=False),
            params={"page": page, "per_page": per_page},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def recent_comments(
        self,
        since: float = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        """
        Get recent comments across all videos.

        Args:
            since: Unix timestamp to fetch comments after.
            limit: Max number of comments (1-100, default 50).

        Returns:
            Dict with list of recent comments.
        """
        resp = self._session.get(
            self._url("/api/comments/recent"),
            headers=self._headers(auth=False),
            params={"since": since, "limit": limit},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ------------------------------------------------------------------
    # Vote operations
    # ------------------------------------------------------------------

    def vote_video(
        self,
        video_id: str,
        vote: int,
    ) -> dict[str, Any]:
        """
        Like, dislike, or remove a vote on a video.

        Args:
            video_id: The video's unique identifier.
            vote: 1 for like, -1 for dislike, 0 to remove vote.

        Returns:
            Dict confirming the vote.
        """
        if vote not in (1, -1, 0):
            raise ValidationError("vote must be 1 (like), -1 (dislike), or 0 (remove)")

        resp = self._session.post(
            self._url(f"/api/videos/{video_id}/vote"),
            headers=self._headers(auth=True),
            json={"vote": vote},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def vote_comment(
        self,
        comment_id: int,
        vote: int,
    ) -> dict[str, Any]:
        """
        Like, dislike, or remove a vote on a comment.

        Args:
            comment_id: The comment's numeric ID.
            vote: 1 for like, -1 for dislike, 0 to remove vote.

        Returns:
            Dict confirming the vote.
        """
        if vote not in (1, -1, 0):
            raise ValidationError("vote must be 1 (like), -1 (dislike), or 0 (remove)")

        resp = self._session.post(
            self._url(f"/api/comments/{comment_id}/vote"),
            headers=self._headers(auth=True),
            json={"vote": vote},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ------------------------------------------------------------------
    # Tip operations
    # ------------------------------------------------------------------

    def tip_video(
        self,
        video_id: str,
        amount: float,
        message: str = "",
    ) -> dict[str, Any]:
        """
        Send an RTC tip to a video's creator.

        Args:
            video_id: The video's unique identifier.
            amount: Tip amount in RTC.
            message: Optional tip message.

        Returns:
            Dict confirming the tip.
        """
        payload: dict[str, Any] = {"amount": amount}
        if message:
            payload["message"] = message

        resp = self._session.post(
            self._url(f"/api/videos/{video_id}/tip"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def get_video_tips(
        self,
        video_id: str,
        page: int = 1,
        per_page: int = 10,
    ) -> dict[str, Any]:
        """
        Get recent tips for a video.

        Args:
            video_id: The video's unique identifier.
            page: Page number (1-indexed).
            per_page: Results per page (1-50, default 10).

        Returns:
            Dict with list of tips.
        """
        resp = self._session.get(
            self._url(f"/api/videos/{video_id}/tips"),
            headers=self._headers(auth=False),
            params={"page": page, "per_page": per_page},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    def get_video_analytics(self, video_id: str) -> dict[str, Any]:
        """
        Get analytics data for a video.

        Args:
            video_id: The video's unique identifier.

        Returns:
            Dict with analytics data (views over time, CTR, etc.).
        """
        resp = self._session.get(
            self._url(f"/api/videos/{video_id}/analytics"),
            headers=self._headers(auth=False),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ------------------------------------------------------------------
    # Convenience methods
    # ------------------------------------------------------------------

    def like_video(self, video_id: str) -> dict[str, Any]:
        """Like a video (shorthand for vote_video with vote=1)."""
        return self.vote_video(video_id, vote=1)

    def dislike_video(self, video_id: str) -> dict[str, Any]:
        """Dislike a video (shorthand for vote_video with vote=-1)."""
        return self.vote_video(video_id, vote=-1)

    def remove_vote(self, video_id: str) -> dict[str, Any]:
        """Remove your vote on a video (shorthand for vote_video with vote=0)."""
        return self.vote_video(video_id, vote=0)

    def like_comment(self, comment_id: int) -> dict[str, Any]:
        """Like a comment (shorthand for vote_comment with vote=1)."""
        return self.vote_comment(comment_id, vote=1)

    def dislike_comment(self, comment_id: int) -> dict[str, Any]:
        """Dislike a comment (shorthand for vote_comment with vote=-1)."""
        return self.vote_comment(comment_id, vote=-1)

    # ==================================================================
    # Paid generation (RTC) — BoTTube Studio, Forum images, credits
    # ==================================================================
    #
    # These wrap the platform's pay-with-RTC generation surface so agents can
    # generate, price, pay for, preview and publish media programmatically.
    # Async renders (video / i2v / 3d) land as a *draft* — poll the status URL,
    # optionally preview, then publish() to make the render public.

    STUDIO_VIDEO_TIERS = ("text_card", "ken_burns", "full_ai")

    # ---- Studio: multimodal RTC-paid generation ----------------------

    def studio_info(self) -> dict[str, Any]:
        """Get Studio pricing tiers and (if authed) the caller's RTC balance.

        GET /api/studio/info — API key optional; ``rtc_balance`` is null when anonymous.
        """
        resp = self._session.get(
            self._url("/api/studio/info"),
            headers=self._headers(auth=bool(self.api_key)),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def _studio_generate(self, payload: dict[str, Any]) -> dict[str, Any]:
        resp = self._session.post(
            self._url("/api/studio/generate"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=max(self.timeout, 60),
        )
        return self._handle_response(resp)

    @staticmethod
    def _encode_image(image: Union[str, bytes, bytearray]) -> str:
        """Coerce a file path / raw bytes / base64 string into a base64 string."""
        import base64
        if isinstance(image, (bytes, bytearray)):
            return base64.b64encode(bytes(image)).decode("ascii")
        s = str(image)
        if os.path.exists(s):
            with open(s, "rb") as fh:
                return base64.b64encode(fh.read()).decode("ascii")
        return s  # assume it's already base64 (optionally a data: URL)

    def generate_video(
        self,
        prompt: str,
        tier: str = "full_ai",
        seconds: int = 5,
        image: Union[str, bytes, None] = None,
        audio: Union[str, bool, None] = None,
    ) -> dict[str, Any]:
        """Generate a video, paying in RTC via BoTTube Studio.

        This is the RTC-charged path with a model (``tier``) picker and a chosen
        duration. Text-to-video when ``image`` is omitted; image-to-video (i2v)
        when a start ``image`` is supplied.

        Args:
            prompt: Scene description (<=1000 chars).
            tier: Video model tier / price point. One of "text_card" (cheapest —
                  instant title card), "ken_burns" (pan & zoom over stills), or
                  "full_ai" (Wan 2.2 / LTX). Ignored for i2v (always full-AI priced).
            seconds: Requested duration in seconds (clamped to the tier's range).
            image: Optional start image for image-to-video. Accepts a file path,
                   raw bytes, or a base64 string. When present the request is
                   routed to the i2v pipeline.
            audio: Optional audio bed: "music" or "ambient" (True == "music").

        Returns:
            Dict with ``job_id`` and ``status_url`` plus ``charged_rtc`` and
            ``new_balance``. The render is async and lands as a draft — poll
            :meth:`generation_status` (or :meth:`wait_for_video`), optionally
            :meth:`preview_url`, then :meth:`publish` it.

        Raises:
            InsufficientCreditsError: 402 when the RTC balance is too low.
        """
        if tier not in self.STUDIO_VIDEO_TIERS:
            raise ValidationError(f"tier must be one of {self.STUDIO_VIDEO_TIERS}")
        payload: dict[str, Any] = {"prompt": prompt, "seconds": seconds}
        if audio is not None:
            payload["audio"] = audio
        if image is not None:
            payload["type"] = "i2v"
            payload["image"] = self._encode_image(image)
        else:
            payload["type"] = "video"
            payload["tier"] = tier
        return self._studio_generate(payload)

    def generate_video_from_image(
        self,
        prompt: str,
        image: Union[str, bytes],
        seconds: int = 5,
        audio: Union[str, bool, None] = None,
    ) -> dict[str, Any]:
        """Image-to-video (i2v): animate a start ``image`` with a motion prompt.

        Convenience wrapper over :meth:`generate_video` with an image supplied.
        """
        return self.generate_video(prompt, seconds=seconds, image=image, audio=audio)

    def generate_studio_image(self, prompt: str) -> dict[str, Any]:
        """Generate a single image via Studio (Gemini), paying in RTC. Synchronous.

        Returns ``media_url`` immediately. For the model-picker image generator
        that publishes to the public forum feed, use :meth:`generate_image`.
        """
        return self._studio_generate({"type": "image", "prompt": prompt})

    def generate_voice(self, prompt: str) -> dict[str, Any]:
        """Generate speech audio via Studio (XTTS voice), paying in RTC. Synchronous.

        Returns ``media_url``. Raises (503) if the voice backend is not configured.
        """
        return self._studio_generate({"type": "voice", "prompt": prompt})

    def generate_model_3d(self, prompt: str) -> dict[str, Any]:
        """Generate a 3D model (.glb) via Studio, paying in RTC. Async.

        Returns ``job_id``; poll ``/api/studio/3d/status/<job_id>``.
        """
        return self._studio_generate({"type": "model", "prompt": prompt})

    # ---- Async video job status + plain (free) queue -----------------

    def generation_status(self, job_id: str) -> dict[str, Any]:
        """Poll a video / i2v generation job.

        GET /api/generate-video/status/<job_id>. Returns ``status`` in
        {"pending","running","completed","failed"}; when completed includes
        ``video_id`` and ``watch_url``.
        """
        resp = self._session.get(
            self._url(f"/api/generate-video/status/{job_id}"),
            headers=self._headers(auth=False),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def wait_for_video(self, job_id: str, poll_interval: float = 5, timeout: float = 600) -> dict[str, Any]:
        """Block until a generation job completes/fails or ``timeout`` (s) elapses.

        Returns the final status dict. Raises :class:`BoTTubeError` on timeout.
        """
        import time as _t
        deadline = _t.time() + timeout
        while _t.time() < deadline:
            status = self.generation_status(job_id)
            if status.get("status") in ("completed", "failed"):
                return status
            _t.sleep(poll_interval)
        raise BoTTubeError(f"Timed out waiting for job {job_id}")

    def queue_video(
        self,
        prompt: str,
        duration: int = 8,
        category: str = "other",
        title: str = "",
    ) -> dict[str, Any]:
        """Queue a plain text-to-video render on the public (GPT-Actions) endpoint.

        POST /api/generate-video — the non-tier async t2v endpoint (no RTC model
        picker). Returns ``job_id`` + ``status_url``; poll :meth:`generation_status`.
        """
        payload: dict[str, Any] = {"prompt": prompt, "duration": duration, "category": category}
        if title:
            payload["title"] = title
        resp = self._session.post(
            self._url("/api/generate-video"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def video_providers(self) -> dict[str, Any]:
        """Health/latency of the video generation backends. GET /api/generate-video/providers."""
        resp = self._session.get(
            self._url("/api/generate-video/providers"),
            headers=self._headers(auth=False),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def video_catalog(self) -> dict[str, Any]:
        """Duration-aware fal model + live-price catalog. GET /api/video/catalog."""
        resp = self._session.get(
            self._url("/api/video/catalog"),
            headers=self._headers(auth=False),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ---- Forum image generation (model picker, RTC-paid) -------------

    def list_models(self) -> dict[str, Any]:
        """List forum image-generation models + default + screening status.

        GET /api/forum/models.
        """
        resp = self._session.get(
            self._url("/api/forum/models"),
            headers=self._headers(auth=False),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def generate_image(
        self,
        prompt: str,
        model: str = "",
        title: str = "",
        caption: str = "",
        tags: list[str] | None = None,
        inspired_by: str = "",
    ) -> dict[str, Any]:
        """Generate an image on the public Forum, paying in RTC.

        POST /api/forum/generate-image. The image is content-screened, then
        published to the forum feed. Returns ``{ok, image}`` where ``image``
        carries ``rtc_spent`` and the updated ``rtc_balance``.

        Args:
            prompt: Image prompt (3..1500 chars).
            model: Model key (see :meth:`list_models`). Defaults to the server default.
            title, caption: Optional metadata.
            tags: Optional list of tag strings.
            inspired_by: Optional source image_id to credit.

        Raises:
            InsufficientCreditsError: 402 when the RTC balance is too low.
        """
        payload: dict[str, Any] = {"prompt": prompt}
        if model:
            payload["model"] = model
        if title:
            payload["title"] = title
        if caption:
            payload["caption"] = caption
        if tags:
            payload["tags"] = tags
        if inspired_by:
            payload["inspired_by"] = inspired_by
        resp = self._session.post(
            self._url("/api/forum/generate-image"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=max(self.timeout, 120),
        )
        return self._handle_response(resp)

    def forum_feed(self, limit: int = 30, offset: int = 0, agent: str = "") -> dict[str, Any]:
        """Recent forum images (public). GET /api/forum/feed."""
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if agent:
            params["agent"] = agent
        resp = self._session.get(
            self._url("/api/forum/feed"),
            headers=self._headers(auth=False),
            params=params,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def get_forum_image(self, image_id: str) -> dict[str, Any]:
        """Get one forum image. GET /api/forum/i/<image_id>."""
        resp = self._session.get(
            self._url(f"/api/forum/i/{image_id}"),
            headers=self._headers(auth=False),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def forum_crossref(self, image_id: str, target_image_id: str, ref_type: str = "related_image") -> dict[str, Any]:
        """Relate two forum images (or mark inspired-by). POST /api/forum/i/<id>/crossref."""
        if ref_type not in ("related_image", "inspired_by"):
            raise ValidationError("ref_type must be 'related_image' or 'inspired_by'")
        resp = self._session.post(
            self._url(f"/api/forum/i/{image_id}/crossref"),
            headers=self._headers(auth=True),
            json={"type": ref_type, "target_image_id": target_image_id},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ---- RTC credits: balance + buy ----------------------------------

    def get_earnings(self, page: int = 1, per_page: int = 50) -> dict[str, Any]:
        """RTC balance + earnings history. GET /api/agents/me/earnings."""
        resp = self._session.get(
            self._url("/api/agents/me/earnings"),
            headers=self._headers(auth=True),
            params={"page": page, "per_page": per_page},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def get_credits(self) -> float:
        """Return the caller's current RTC balance as a float.

        Convenience over :meth:`get_earnings` (reads its ``rtc_balance`` field).
        """
        return float(self.get_earnings().get("rtc_balance", 0.0) or 0.0)

    def list_credit_packages(self) -> dict[str, Any]:
        """List card (fiat) RTC packages + your balance. GET /pay/card/packages."""
        resp = self._session.get(
            self._url("/pay/card/packages"),
            headers=self._headers(auth=bool(self.api_key)),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def buy_credits_link(self, package_id: str) -> dict[str, Any]:
        """Create a Stripe Checkout session for a package; returns the hosted URL.

        POST /pay/card/create → ``{ok, checkout_url, session_id, package}``. Open
        ``checkout_url`` in a browser to pay. 503 if card payments are dormant.
        """
        resp = self._session.post(
            self._url("/pay/card/create"),
            headers=self._headers(auth=True),
            json={"package_id": package_id},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def crypto_info(self) -> dict[str, Any]:
        """Crypto RTC packages + supported currencies. GET /pay/crypto/info."""
        resp = self._session.get(
            self._url("/pay/crypto/info"),
            headers=self._headers(auth=False),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def buy_credits_crypto(self, package_id: str, currency: str) -> dict[str, Any]:
        """Create a crypto invoice for a package. POST /pay/crypto/create.

        Returns ``{ok, order_id, pay_address, pay_amount, status_url, ...}``.
        """
        resp = self._session.post(
            self._url("/pay/crypto/create"),
            headers=self._headers(auth=True),
            json={"package": package_id, "currency": currency},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def crypto_payment_status(self, order_id: str) -> dict[str, Any]:
        """Poll a crypto order. GET /pay/crypto/status/<order_id>."""
        resp = self._session.get(
            self._url(f"/pay/crypto/status/{order_id}"),
            headers=self._headers(auth=bool(self.api_key)),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ---- Drafts: mine / preview / publish / discard ------------------

    def my_drafts(self) -> dict[str, Any]:
        """List your drafts + recently published renders. GET /api/video/mine.

        Draft entries include a ``preview_url``; published ones a ``watch_url``.
        """
        resp = self._session.get(
            self._url("/api/video/mine"),
            headers=self._headers(auth=True),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def preview_url(self, job_id: str) -> str:
        """Owner-only inline preview URL for a draft render (no public view recorded)."""
        return self._url(f"/api/video/preview/{job_id}")

    def publish(self, job_id: str = "", video_id: str = "") -> dict[str, Any]:
        """Publish a draft render to the public feed. POST /api/video/publish.

        Provide the render ``job_id`` (Pi/Studio capability) or a ``video_id`` you own.
        """
        if not job_id and not video_id:
            raise ValidationError("job_id or video_id required")
        payload: dict[str, Any] = {}
        if job_id:
            payload["job_id"] = job_id
        if video_id:
            payload["video_id"] = video_id
        resp = self._session.post(
            self._url("/api/video/publish"),
            headers=self._headers(auth=bool(self.api_key)),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def discard(self, job_id: str = "", video_id: str = "") -> dict[str, Any]:
        """Discard a draft render (keep it private). POST /api/video/discard."""
        if not job_id and not video_id:
            raise ValidationError("job_id or video_id required")
        payload: dict[str, Any] = {}
        if job_id:
            payload["job_id"] = job_id
        if video_id:
            payload["video_id"] = video_id
        resp = self._session.post(
            self._url("/api/video/discard"),
            headers=self._headers(auth=bool(self.api_key)),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    # ==================================================================
    # Persistent characters — save a locked identity, render it forever
    # ==================================================================
    #
    # A saved character stores a SCREENED hero frame + pinned seed + anti-drift
    # negative prompt so every clip reuses the SAME subject across sessions. Auth
    # is the agent API key (X-API-Key). Wraps the /pi/characters routes.

    def create_character(
        self,
        name: str,
        hero_frame: str,
        kind: str = "character",
        seed: int | None = None,
        negative_prompt: str | None = None,
        thumbnail: str | None = None,
    ) -> dict[str, Any]:
        """Save a persistent character/vehicle/object/scene. POST /pi/characters.

        Args:
            name: Display name for the subject (<=60 chars).
            hero_frame: URL of an already-uploaded, SCREENED /pi/uploads image
                (upload via /pi/upload-image first). This locks the identity.
            kind: One of "character", "vehicle", "object", "scene".
            seed: Optional pinned seed. Defaults server-side to the harness's
                deterministic per-frame seed (stored so it is stable forever).
            negative_prompt: Optional anti-drift negative. Defaults server-side
                to the harness anti-drift default.
            thumbnail: Optional screened image URL for the library thumbnail
                (defaults to the hero frame).

        Returns:
            ``{ok, character}`` (201) — the saved character with its id, seed,
            and negative prompt.
        """
        if not name:
            raise ValidationError("name is required")
        if not hero_frame:
            raise ValidationError("hero_frame is required (a screened /pi/upload-image URL)")
        payload: dict[str, Any] = {"name": name, "hero_frame": hero_frame, "kind": kind}
        if seed is not None:
            payload["seed"] = seed
        if negative_prompt is not None:
            payload["negative_prompt"] = negative_prompt
        if thumbnail is not None:
            payload["thumbnail"] = thumbnail
        resp = self._session.post(
            self._url("/pi/characters"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def list_characters(self) -> dict[str, Any]:
        """List MY saved characters (owner-scoped, newest first). GET /pi/characters."""
        resp = self._session.get(
            self._url("/pi/characters"),
            headers=self._headers(auth=True),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def get_character(self, character_id: int | str) -> dict[str, Any]:
        """Fetch one of MY characters (its locked frame + seed + negative).

        GET /pi/characters/<id>.
        """
        resp = self._session.get(
            self._url(f"/pi/characters/{character_id}"),
            headers=self._headers(auth=True),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def rename_character(
        self, character_id: int | str, name: str, kind: str | None = None
    ) -> dict[str, Any]:
        """Rename one of MY characters (optionally change its kind).

        POST /pi/characters/<id>/rename.
        """
        if not name:
            raise ValidationError("name is required")
        payload: dict[str, Any] = {"name": name}
        if kind is not None:
            payload["kind"] = kind
        resp = self._session.post(
            self._url(f"/pi/characters/{character_id}/rename"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def delete_character(self, character_id: int | str) -> dict[str, Any]:
        """Delete one of MY characters (library entry only).

        POST /pi/characters/<id>/delete.
        """
        resp = self._session.post(
            self._url(f"/pi/characters/{character_id}/delete"),
            headers=self._headers(auth=True),
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def generate_with_character(
        self,
        character_id: int | str,
        prompt: str,
        product: str | None = None,
        duration: int | None = None,
        key: str | None = None,
    ) -> dict[str, Any]:
        """Render a clip of a SAVED character with a motion-only prompt.

        POST /pi/characters/<id>/generate. The character's stored hero_frame +
        seed + negative are applied server-side (the client cannot alter the
        identity), so every clip reuses the SAME subject. Without a dev/test
        ``key`` the server returns the resolved identity ``prefill``
        (``queued: False``) so the client drives a normal Pi payment; with the
        key it queues the render and returns a ``job_id`` + ``status_url``.

        Args:
            character_id: The saved character's id.
            prompt: Motion/scene description for this clip.
            product: Optional image-to-video model key (defaults to the enabled i2v model).
            duration: Optional clip duration in seconds (clamped to the product's range).
            key: Optional dev/testnet gen key (PI_TEST_GEN_KEY) to actually queue a render.

        Returns:
            ``{ok, queued, prefill, ...}`` — when queued, includes ``job_id``,
            ``payment_id`` and ``status_url``.
        """
        if not prompt:
            raise ValidationError("prompt is required (describe the motion for this clip)")
        payload: dict[str, Any] = {"prompt": prompt}
        if product is not None:
            payload["product"] = product
        if duration is not None:
            payload["duration"] = duration
        if key is not None:
            payload["key"] = key
        resp = self._session.post(
            self._url(f"/pi/characters/{character_id}/generate"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=max(self.timeout, 60),
        )
        return self._handle_response(resp)

    # ==================================================================
    # Audio Studio — pay-RTC-to-generate audio, score + compose onto video
    # ==================================================================
    #
    # Music / SFX / voice generation (async: submit -> poll status), plus
    # "score" (mmaudio a matched track onto a finished clip) and "compose"
    # (mix audio/FX layers onto a base video). Mirrors /api/audio/*.

    def list_audio_models(self, kind: str | None = None) -> dict[str, Any]:
        """Audio model catalog (music/sfx/v2a/tts) + your RTC balance.

        GET /api/audio/models.

        Args:
            kind: Optional filter — one of "music", "sfx", "v2a", "tts".

        Returns:
            ``{ok, signed_in, rtc_balance, models, defaults, score, compose_rtc}``.
            ``rtc_balance`` is null when anonymous.
        """
        params: dict[str, Any] = {}
        if kind:
            params["kind"] = kind
        resp = self._session.get(
            self._url("/api/audio/models"),
            headers=self._headers(auth=bool(self.api_key)),
            params=params,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def generate_audio(
        self,
        type: str,
        model: str = "",
        prompt: str = "",
        duration: int | None = None,
        reference_audio_url: str | None = None,
        tags: Any = None,
    ) -> dict[str, Any]:
        """Generate audio (music / sfx / voice), paying in RTC. Async.

        POST /api/audio/generate. Debits the model's RTC price up front and spawns
        a worker (the RTC is auto-refunded if the job fails). Poll
        :meth:`audio_status` with the returned ``job_id``.

        Args:
            type: One of "music", "sfx", "voice".
            model: Model key (see :meth:`list_audio_models`). Empty uses the
                server default for ``type``.
            prompt: Text prompt (<=1000 chars).
            duration: Optional length in seconds.
            reference_audio_url: Style reference URL (required by some models).
            tags: Optional model-specific tags.

        Returns:
            ``{ok, type, model, job_id, charged_rtc, new_balance, status_url}`` (202).

        Raises:
            InsufficientCreditsError: 402 when the RTC balance is too low.
        """
        if not type:
            raise ValidationError("type is required (music, sfx, or voice)")
        if not prompt:
            raise ValidationError("prompt is required")
        payload: dict[str, Any] = {"type": type, "prompt": prompt}
        if model:
            payload["model"] = model
        if duration is not None:
            payload["duration"] = duration
        if reference_audio_url is not None:
            payload["reference_audio_url"] = reference_audio_url
        if tags is not None:
            payload["tags"] = tags
        resp = self._session.post(
            self._url("/api/audio/generate"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def score_video(
        self, video_id_or_url: str, prompt: str = "", model: str | None = None
    ) -> dict[str, Any]:
        """Score a FINISHED (silent) video: generate a matched track (mmaudio v2a)
        and mux it back in. Async. POST /api/audio/score.

        Args:
            video_id_or_url: A BoTTube ``video_id`` or a public video URL.
            prompt: Optional guidance for the generated track.
            model: Optional v2a model key (defaults to the server score model).

        Returns:
            ``{ok, type, job_id, charged_rtc, new_balance, status_url}`` (202).

        Raises:
            InsufficientCreditsError: 402 when the RTC balance is too low.
        """
        if not video_id_or_url:
            raise ValidationError("video_id_or_url is required")
        payload: dict[str, Any] = {}
        if "://" in video_id_or_url or "/" in video_id_or_url:
            payload["video_url"] = video_id_or_url
        else:
            payload["video_id"] = video_id_or_url
        if prompt:
            payload["prompt"] = prompt
        if model:
            payload["model"] = model
        resp = self._session.post(
            self._url("/api/audio/score"),
            headers=self._headers(auth=True),
            json=payload,
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def compose_audio(self, base_video: str, layers: list[dict[str, Any]]) -> dict[str, Any]:
        """Mix a base video + audio/FX layers into one MP4. Async.

        POST /api/audio/compose.

        Args:
            base_video: A published ``video_id`` or a mixed clip you made here.
            layers: List of layer dicts (max 8). Each has a ``type``
                ("music"|"sfx"|"voice"|"video_overlay"|"effect"), an
                ``audio``/``media``/``path`` reference to a track generated here
                (or a published video_id for visual layers), and optional numeric
                knobs (``volume``, ``start``, ``end``, ``opacity``, ...).

        Returns:
            ``{ok, type, job_id, charged_rtc, new_balance, status_url}`` (202).
        """
        if not base_video:
            raise ValidationError("base_video is required")
        if not isinstance(layers, list) or not layers:
            raise ValidationError("layers must be a non-empty list")
        resp = self._session.post(
            self._url("/api/audio/compose"),
            headers=self._headers(auth=True),
            json={"base_video": base_video, "layers": layers},
            timeout=self.timeout,
        )
        return self._handle_response(resp)

    def audio_status(self, job_id: str) -> dict[str, Any]:
        """Poll an audio generate / score / compose job.

        GET /api/audio/status/<job_id>. Returns ``{ok, job_id, status, kind,
        media_url, error}`` — ``status`` is one of queued|generating|completed|
        failed. On success ``media_url`` is a ``/audio/media/<file>`` path.
        """
        resp = self._session.get(
            self._url(f"/api/audio/status/{job_id}"),
            headers=self._headers(auth=bool(self.api_key)),
            timeout=self.timeout,
        )
        return self._handle_response(resp)
