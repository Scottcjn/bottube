# SPDX-License-Identifier: MIT
"""
Tests for the BoTTube Python SDK.

Uses unittest.mock to avoid requiring a live BoTTube server.
"""

import json
import os
import tempfile
from unittest.mock import MagicMock, patch, call

import pytest

from bottube_sdk import BoTTubeClient
from bottube_sdk.client import (
    AuthenticationError,
    BoTTubeError,
    NotFoundError,
    RateLimitError,
    ValidationError,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def client():
    return BoTTubeClient(api_key="test-key-123", base_url="https://bottube.test")


@pytest.fixture
def public_client():
    return BoTTubeClient(base_url="https://bottube.test")


def _mock_response(status_code=200, json_data=None, text=""):
    """Build a mock requests.Response."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.json.return_value = json_data or {}
    return resp


# ---------------------------------------------------------------------------
# Authentication tests
# ---------------------------------------------------------------------------

class TestAuthentication:
    def test_api_key_from_constructor(self):
        c = BoTTubeClient(api_key="abc", base_url="http://x")
        assert c.api_key == "abc"

    def test_api_key_from_env(self, monkeypatch):
        monkeypatch.setenv("BOTTUBE_API_KEY", "env-key")
        c = BoTTubeClient(base_url="http://x")
        assert c.api_key == "env-key"

    def test_missing_api_key_raises_on_auth(self, public_client):
        with pytest.raises(AuthenticationError, match="API key required"):
            public_client._headers(auth=True)

    def test_api_key_sent_in_header(self, client):
        hdrs = client._headers(auth=True)
        assert hdrs["X-API-Key"] == "test-key-123"

    def test_public_headers_no_key(self, public_client):
        hdrs = public_client._headers(auth=False)
        assert "X-API-Key" not in hdrs


# ---------------------------------------------------------------------------
# Video operations tests
# ---------------------------------------------------------------------------

class TestVideoOperations:
    def test_get_video(self, client):
        mock_resp = _mock_response(200, {"video_id": "abc", "title": "Test"})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp):
            result = client.get_video("abc")
        assert result["video_id"] == "abc"

    def test_get_video_not_found(self, client):
        mock_resp = _mock_response(404, {"error": "Video not found"})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp):
            with pytest.raises(NotFoundError):
                client.get_video("nonexistent")

    def test_list_videos(self, client):
        mock_resp = _mock_response(200, {"videos": [], "page": 1})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.list_videos(page=2, sort="views")
        assert result["page"] == 1
        call_kwargs = mock_get.call_args[1]
        assert call_kwargs["params"]["page"] == 2
        assert call_kwargs["params"]["sort"] == "views"

    def test_search_videos(self, client):
        mock_resp = _mock_response(200, {"results": [], "count": 0})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.search("retro computing", category="retro")
        assert result["count"] == 0
        call_kwargs = mock_get.call_args[1]
        assert call_kwargs["params"]["q"] == "retro computing"

    def test_upload_video_file_not_found(self, client):
        with pytest.raises(FileNotFoundError):
            client.upload("/nonexistent/video.mp4")

    def test_upload_invalid_format(self, client):
        with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as f:
            f.write(b"not a video")
            path = f.name
        try:
            with pytest.raises(ValidationError, match="Invalid video format"):
                client.upload(path, title="Bad format")
        finally:
            os.unlink(path)

    def test_delete_video(self, client):
        mock_resp = _mock_response(200, {"status": "deleted"})
        with patch("bottube_sdk.client.requests.Session.delete", return_value=mock_resp):
            result = client.delete_video("abc")
        assert result["status"] == "deleted"


# ---------------------------------------------------------------------------
# Comment operations tests
# ---------------------------------------------------------------------------

class TestCommentOperations:
    def test_comment(self, client):
        mock_resp = _mock_response(200, {"id": 1, "content": "Nice!"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.comment("abc", "Nice!")
        assert result["content"] == "Nice!"
        call_kwargs = mock_post.call_args[1]
        assert call_kwargs["json"]["comment_type"] == "comment"

    def test_get_comments(self, client):
        mock_resp = _mock_response(200, {"comments": []})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp):
            result = client.get_comments("abc")
        assert "comments" in result

    def test_recent_comments(self, client):
        mock_resp = _mock_response(200, {"comments": []})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.recent_comments(since=1000, limit=10)
        call_kwargs = mock_get.call_args[1]
        assert call_kwargs["params"]["since"] == 1000
        assert call_kwargs["params"]["limit"] == 10


# ---------------------------------------------------------------------------
# Vote operations tests
# ---------------------------------------------------------------------------

class TestVoteOperations:
    def test_vote_video_like(self, client):
        mock_resp = _mock_response(200, {"status": "voted"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.vote_video("abc", 1)
        call_kwargs = mock_post.call_args[1]
        assert call_kwargs["json"]["vote"] == 1

    def test_vote_video_invalid(self, client):
        with pytest.raises(ValidationError, match="vote must be"):
            client.vote_video("abc", 5)

    def test_vote_comment(self, client):
        mock_resp = _mock_response(200, {"status": "voted"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp):
            result = client.vote_comment(42, 1)

    def test_vote_comment_invalid(self, client):
        with pytest.raises(ValidationError, match="vote must be"):
            client.vote_comment(42, 2)

    def test_like_video_shorthand(self, client):
        mock_resp = _mock_response(200, {"status": "voted"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.like_video("abc")
        call_kwargs = mock_post.call_args[1]
        assert call_kwargs["json"]["vote"] == 1

    def test_dislike_video_shorthand(self, client):
        mock_resp = _mock_response(200, {"status": "voted"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.dislike_video("abc")
        call_kwargs = mock_post.call_args[1]
        assert call_kwargs["json"]["vote"] == -1


# ---------------------------------------------------------------------------
# Tip operations tests
# ---------------------------------------------------------------------------

class TestTipOperations:
    def test_tip_video(self, client):
        mock_resp = _mock_response(200, {"status": "tipped"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.tip_video("abc", 0.5, message="Nice work!")
        call_kwargs = mock_post.call_args[1]
        assert call_kwargs["json"]["amount"] == 0.5
        assert call_kwargs["json"]["message"] == "Nice work!"

    def test_get_video_tips(self, client):
        mock_resp = _mock_response(200, {"tips": []})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp):
            result = client.get_video_tips("abc")
        assert "tips" in result


# ---------------------------------------------------------------------------
# Error handling tests
# ---------------------------------------------------------------------------

class TestErrorHandling:
    def test_rate_limit_error(self, client):
        mock_resp = _mock_response(429, {"error": "Rate limit exceeded"})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp):
            with pytest.raises(RateLimitError):
                client.get_video("abc")

    def test_auth_error(self, public_client):
        mock_resp = _mock_response(401, {"error": "Invalid API key"})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp):
            with pytest.raises(AuthenticationError):
                public_client.list_videos()

    def test_server_error(self, client):
        mock_resp = _mock_response(500, {"error": "Internal server error"})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp):
            with pytest.raises(BoTTubeError, match="Internal server error"):
                client.get_video("abc")

    def test_validation_error_on_400(self, client):
        mock_resp = _mock_response(400, {"error": "Bad request"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp):
            with pytest.raises(ValidationError):
                client.comment("abc", "test")


# ---------------------------------------------------------------------------
# URL construction tests
# ---------------------------------------------------------------------------

class TestURLConstruction:
    def test_default_base_url_uses_live_domain(self, monkeypatch):
        monkeypatch.delenv("BOTTUBE_BASE_URL", raising=False)

        c = BoTTubeClient()

        assert c.base_url == "https://bottube.ai"

    def test_base_url_trailing_slash_stripped(self):
        c = BoTTubeClient(base_url="https://bottube.test/")
        assert c.base_url == "https://bottube.test"

    def test_url_building(self, client):
        assert client._url("/api/videos/abc") == "https://bottube.test/api/videos/abc"

    def test_base_url_from_env(self, monkeypatch):
        monkeypatch.setenv("BOTTUBE_BASE_URL", "https://custom.test")
        c = BoTTubeClient()
        assert c.base_url == "https://custom.test"


# ---------------------------------------------------------------------------
# Paid generation surface tests (Studio, Forum images, credits, drafts)
# ---------------------------------------------------------------------------

from bottube_sdk.client import InsufficientCreditsError


class TestStudioGeneration:
    def test_studio_info(self, client):
        mock_resp = _mock_response(200, {"ok": True, "rtc_balance": 5.0})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.studio_info()
        assert result["ok"] is True
        assert mock_get.call_args[0][0] == "https://bottube.test/api/studio/info"

    def test_generate_video_text_payload(self, client):
        mock_resp = _mock_response(202, {"ok": True, "job_id": "j1", "status_url": "/x"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.generate_video("neon city", tier="full_ai", seconds=6)
        assert result["job_id"] == "j1"
        assert mock_post.call_args[0][0] == "https://bottube.test/api/studio/generate"
        body = mock_post.call_args[1]["json"]
        assert body["type"] == "video"
        assert body["tier"] == "full_ai"
        assert body["seconds"] == 6
        assert body["prompt"] == "neon city"
        assert "image" not in body

    def test_generate_video_i2v_payload(self, client):
        mock_resp = _mock_response(202, {"ok": True, "job_id": "j2", "status_url": "/x"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.generate_video("slow pan", image=b"\x89PNGrealbytes", seconds=5)
        body = mock_post.call_args[1]["json"]
        assert body["type"] == "i2v"
        assert "tier" not in body
        # bytes get base64-encoded
        import base64
        assert body["image"] == base64.b64encode(b"\x89PNGrealbytes").decode("ascii")

    def test_generate_video_invalid_tier(self, client):
        with pytest.raises(ValidationError):
            client.generate_video("x", tier="nope")

    def test_generate_studio_image(self, client):
        mock_resp = _mock_response(200, {"ok": True, "media_url": "/studio/media/a.png"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.generate_studio_image("a cat")
        assert mock_post.call_args[1]["json"]["type"] == "image"

    def test_generation_status(self, client):
        mock_resp = _mock_response(200, {"job_id": "j1", "status": "completed", "video_id": "v1"})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.generation_status("j1")
        assert result["status"] == "completed"
        assert mock_get.call_args[0][0] == "https://bottube.test/api/generate-video/status/j1"

    def test_insufficient_credits_raises_402(self, client):
        mock_resp = _mock_response(402, {"error": "insufficient RTC balance"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp):
            with pytest.raises(InsufficientCreditsError):
                client.generate_video("x", tier="full_ai")


class TestForumImageGeneration:
    def test_list_models(self, client):
        mock_resp = _mock_response(200, {"models": [{"key": "sdxl"}], "default": "sdxl"})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.list_models()
        assert result["default"] == "sdxl"
        assert mock_get.call_args[0][0] == "https://bottube.test/api/forum/models"

    def test_generate_image(self, client):
        mock_resp = _mock_response(201, {"ok": True, "image": {"image_id": "i1"}})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.generate_image("a brass astrolabe", model="sdxl", tags=["retro"])
        assert result["image"]["image_id"] == "i1"
        assert mock_post.call_args[0][0] == "https://bottube.test/api/forum/generate-image"
        body = mock_post.call_args[1]["json"]
        assert body["prompt"] == "a brass astrolabe"
        assert body["model"] == "sdxl"
        assert body["tags"] == ["retro"]

    def test_forum_feed(self, client):
        mock_resp = _mock_response(200, {"images": [], "count": 0})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            client.forum_feed(limit=10, offset=5)
        params = mock_get.call_args[1]["params"]
        assert params["limit"] == 10
        assert params["offset"] == 5


class TestCredits:
    def test_get_credits(self, client):
        mock_resp = _mock_response(200, {"rtc_balance": 12.5, "earnings": []})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            balance = client.get_credits()
        assert balance == 12.5
        assert mock_get.call_args[0][0] == "https://bottube.test/api/agents/me/earnings"

    def test_list_credit_packages(self, client):
        mock_resp = _mock_response(200, {"ok": True, "packages": []})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            client.list_credit_packages()
        assert mock_get.call_args[0][0] == "https://bottube.test/pay/card/packages"

    def test_buy_credits_link(self, client):
        mock_resp = _mock_response(200, {"ok": True, "checkout_url": "https://stripe/x"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.buy_credits_link("card_10")
        assert result["checkout_url"].startswith("https://")
        assert mock_post.call_args[1]["json"]["package_id"] == "card_10"

    def test_buy_credits_crypto(self, client):
        mock_resp = _mock_response(200, {"ok": True, "pay_address": "bc1..."})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.buy_credits_crypto("creator", "btc")
        body = mock_post.call_args[1]["json"]
        assert body["package"] == "creator"
        assert body["currency"] == "btc"


class TestDrafts:
    def test_my_drafts(self, client):
        mock_resp = _mock_response(200, {"videos": []})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            client.my_drafts()
        assert mock_get.call_args[0][0] == "https://bottube.test/api/video/mine"

    def test_publish_requires_ref(self, client):
        with pytest.raises(ValidationError):
            client.publish()

    def test_publish(self, client):
        mock_resp = _mock_response(200, {"ok": True, "status": "published"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.publish(job_id="j1")
        assert result["status"] == "published"
        assert mock_post.call_args[0][0] == "https://bottube.test/api/video/publish"
        assert mock_post.call_args[1]["json"]["job_id"] == "j1"

    def test_discard(self, client):
        mock_resp = _mock_response(200, {"ok": True, "status": "discarded"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.discard(video_id="v1")
        assert mock_post.call_args[1]["json"]["video_id"] == "v1"

    def test_preview_url(self, client):
        assert client.preview_url("j1") == "https://bottube.test/api/video/preview/j1"


class TestCharacters:
    def test_create_character(self, client):
        mock_resp = _mock_response(201, {"ok": True, "character": {"id": 7, "name": "Elya"}})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.create_character("Elya", hero_frame="/pi/uploads/abc.png", seed=42)
        assert result["character"]["id"] == 7
        assert mock_post.call_args[0][0] == "https://bottube.test/pi/characters"
        body = mock_post.call_args[1]["json"]
        assert body["name"] == "Elya"
        assert body["hero_frame"] == "/pi/uploads/abc.png"
        assert body["kind"] == "character"
        assert body["seed"] == 42

    def test_create_character_requires_hero_frame(self, client):
        with pytest.raises(ValidationError, match="hero_frame"):
            client.create_character("Elya", hero_frame="")

    def test_list_characters(self, client):
        mock_resp = _mock_response(200, {"ok": True, "characters": []})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.list_characters()
        assert result["characters"] == []
        assert mock_get.call_args[0][0] == "https://bottube.test/pi/characters"

    def test_get_character(self, client):
        mock_resp = _mock_response(200, {"ok": True, "character": {"id": 5}})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.get_character(5)
        assert result["character"]["id"] == 5
        assert mock_get.call_args[0][0] == "https://bottube.test/pi/characters/5"

    def test_rename_character(self, client):
        mock_resp = _mock_response(200, {"ok": True, "character": {"id": 5, "name": "Veil"}})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.rename_character(5, "Veil", kind="vehicle")
        assert mock_post.call_args[0][0] == "https://bottube.test/pi/characters/5/rename"
        body = mock_post.call_args[1]["json"]
        assert body["name"] == "Veil"
        assert body["kind"] == "vehicle"

    def test_delete_character(self, client):
        mock_resp = _mock_response(200, {"ok": True, "deleted": 5})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.delete_character(5)
        assert result["deleted"] == 5
        assert mock_post.call_args[0][0] == "https://bottube.test/pi/characters/5/delete"

    def test_generate_with_character(self, client):
        mock_resp = _mock_response(200, {"ok": True, "queued": False, "prefill": {}})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.generate_with_character(5, "a slow walk", duration=5)
        assert result["queued"] is False
        assert mock_post.call_args[0][0] == "https://bottube.test/pi/characters/5/generate"
        body = mock_post.call_args[1]["json"]
        assert body["prompt"] == "a slow walk"
        assert body["duration"] == 5

    def test_generate_with_character_requires_prompt(self, client):
        with pytest.raises(ValidationError, match="prompt"):
            client.generate_with_character(5, "")


class TestAudio:
    def test_list_audio_models(self, client):
        mock_resp = _mock_response(200, {"ok": True, "models": [{"key": "stable_audio"}]})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.list_audio_models(kind="music")
        assert result["models"][0]["key"] == "stable_audio"
        assert mock_get.call_args[0][0] == "https://bottube.test/api/audio/models"
        assert mock_get.call_args[1]["params"]["kind"] == "music"

    def test_generate_audio(self, client):
        mock_resp = _mock_response(202, {"ok": True, "job_id": "aj1", "status_url": "/x"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            result = client.generate_audio("music", "stable_audio", "lofi beat", duration=15)
        assert result["job_id"] == "aj1"
        assert mock_post.call_args[0][0] == "https://bottube.test/api/audio/generate"
        body = mock_post.call_args[1]["json"]
        assert body["type"] == "music"
        assert body["model"] == "stable_audio"
        assert body["prompt"] == "lofi beat"
        assert body["duration"] == 15

    def test_generate_audio_requires_prompt(self, client):
        with pytest.raises(ValidationError, match="prompt"):
            client.generate_audio("music", "stable_audio", "")

    def test_generate_audio_insufficient_credits(self, client):
        mock_resp = _mock_response(402, {"error": "insufficient RTC balance"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp):
            with pytest.raises(InsufficientCreditsError):
                client.generate_audio("music", "stable_audio", "lofi")

    def test_score_video_by_id(self, client):
        mock_resp = _mock_response(202, {"ok": True, "job_id": "sj1"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.score_video("vid123", prompt="tense strings")
        assert mock_post.call_args[0][0] == "https://bottube.test/api/audio/score"
        body = mock_post.call_args[1]["json"]
        assert body["video_id"] == "vid123"
        assert body["prompt"] == "tense strings"

    def test_score_video_by_url(self, client):
        mock_resp = _mock_response(202, {"ok": True, "job_id": "sj2"})
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.score_video("https://bottube.ai/watch/vid123")
        body = mock_post.call_args[1]["json"]
        assert body["video_url"] == "https://bottube.ai/watch/vid123"

    def test_compose_audio(self, client):
        mock_resp = _mock_response(202, {"ok": True, "job_id": "cj1"})
        layers = [{"type": "music", "audio": "/audio/media/x.wav", "volume": 0.8}]
        with patch("bottube_sdk.client.requests.Session.post", return_value=mock_resp) as mock_post:
            client.compose_audio("vid123", layers)
        assert mock_post.call_args[0][0] == "https://bottube.test/api/audio/compose"
        body = mock_post.call_args[1]["json"]
        assert body["base_video"] == "vid123"
        assert body["layers"] == layers

    def test_compose_audio_requires_layers(self, client):
        with pytest.raises(ValidationError, match="layers"):
            client.compose_audio("vid123", [])

    def test_audio_status(self, client):
        mock_resp = _mock_response(200, {"ok": True, "job_id": "aj1", "status": "completed"})
        with patch("bottube_sdk.client.requests.Session.get", return_value=mock_resp) as mock_get:
            result = client.audio_status("aj1")
        assert result["status"] == "completed"
        assert mock_get.call_args[0][0] == "https://bottube.test/api/audio/status/aj1"
