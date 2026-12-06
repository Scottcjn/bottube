# SPDX-License-Identifier: MIT
"""Tests for cosmo_nasa_bot module.

Task: #1589 - Write unit tests
"""
from __future__ import annotations
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

ROOT: Path = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import cosmo_nasa_bot
from cosmo_nasa_bot import main, upload_to_bottube, browse_and_upvote


def test_cli_help_mentions_safety_flags(capsys: pytest.CaptureFixture[str]) -> None:
    """Test that CLI help mentions safety flags."""
    with pytest.raises(SystemExit) as exc:
        cosmo_nasa_bot.main(["--help"])

    assert exc.value.code == 0
    output: str = capsys.readouterr().out
    assert "--api-key" in output
    assert "--dry-run" in output
    assert "--enable-social" in output


def test_main_requires_api_key_without_dry_run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """Test that API key is required without dry-run mode."""
    monkeypatch.delenv("BOTTUBE_API_KEY", raising=False)

    with pytest.raises(SystemExit) as exc:
        cosmo_nasa_bot.main(["--apod", "--work-dir", str(tmp_path)])

    assert exc.value.code == 2
    assert "BoTTube API key required" in capsys.readouterr().err


def test_upload_dry_run_skips_network(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Test that upload dry-run mode skips network requests."""
    video_path: Path = tmp_path / "clip.mp4"
    video_path.write_bytes(b"fake-video")
    monkeypatch.setattr(cosmo_nasa_bot, "DRY_RUN", True)

    def fail_requests_post(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("requests.post should not run in dry-run mode")

    monkeypatch.setattr(cosmo_nasa_bot.requests, "post", fail_requests_post)

    result: Dict[str, Any] = cosmo_nasa_bot.upload_to_bottube(
        video_path,
        "Dry Run Clip",
        "Preview only",
        ["nasa", "demo"],
    )

    assert result["dry_run"] is True
    assert result["title"] == "Dry Run Clip"


def test_browse_and_upvote_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that browse and upvote is opt-in only."""
    monkeypatch.setattr(cosmo_nasa_bot, "DRY_RUN", False)
    monkeypatch.setattr(cosmo_nasa_bot, "ENABLE_SOCIAL", False)

    def fail_requests_get(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("requests.get should not run when social actions are disabled")

    monkeypatch.setattr(cosmo_nasa_bot.requests, "get", fail_requests_get)

    cosmo_nasa_bot.browse_and_upvote()


FACTS = "- Asteroids making a close approach to Earth today: 14\n- 2026 XY1: miss distance 1,234,567 km (3.2 lunar distances)"
GOOD = {
    "title": "Fourteen asteroids drop by",
    "description": "Fourteen space rocks pass Earth today. The closest, 2026 XY1, stays 1,234,567 km away, "
                   "about 3.2 times the distance to the Moon. Nothing to worry about, plenty to admire.",
}


def test_check_draft_accepts_numbers_from_the_facts() -> None:
    assert cosmo_nasa_bot.check_draft(GOOD, FACTS) == ""


def test_check_draft_rejects_invented_numbers() -> None:
    bad = dict(GOOD, description=GOOD["description"] + " It is 450 metres wide.")
    assert "450" in cosmo_nasa_bot.check_draft(bad, FACTS)


def test_write_post_skips_when_writer_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(*args: Any, **kwargs: Any) -> None:
        raise cosmo_nasa_bot.requests.ConnectionError("writer down")

    monkeypatch.setattr(cosmo_nasa_bot.requests, "post", down)
    monkeypatch.setattr(cosmo_nasa_bot, "LLM_FALLBACK_URL", "")
    assert cosmo_nasa_bot.write_post({"facts": ["x"]}) is None


def test_write_post_retries_after_rejected_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    drafts = [dict(GOOD, title="Fourteen asteroids, 99 problems"), GOOD]
    monkeypatch.setattr(cosmo_nasa_bot, "_chat", lambda *a, **k: drafts.pop(0))
    item = {"facts": ["Asteroids making a close approach to Earth today: 14",
                      "2026 XY1: miss distance 1,234,567 km (3.2 lunar distances)"]}
    assert cosmo_nasa_bot.write_post(item)["title"] == GOOD["title"]


def test_posted_items_are_not_repeated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cosmo_nasa_bot, "STATE_PATH", tmp_path / "posted.json")
    assert not cosmo_nasa_bot.already_posted("apod:2026-12-05")
    cosmo_nasa_bot.mark_posted("apod:2026-12-05")
    assert cosmo_nasa_bot.already_posted("apod:2026-12-05")


def test_retired_mars_mode_is_gone(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cosmo_nasa_bot.main(["--help"])
    assert "--mars" not in capsys.readouterr().out


def test_check_draft_accepts_plain_roundings() -> None:
    facts = "- 2015 FD: miss distance 47,008,503 km (122.2 lunar distances), speed 35,339 km/h"
    ok = dict(GOOD, description="It passes about 47 million km away, some 122 lunar distances, "
                                "moving at roughly 35,000 km/h. That is far, fast and perfectly safe for us.")
    assert cosmo_nasa_bot.check_draft(ok, facts) == ""
    wrong = dict(ok, description=ok["description"].replace("47 million", "4.7 million"))
    assert "4.7" in cosmo_nasa_bot.check_draft(wrong, facts)


def test_nasa_key_never_in_request_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: List[str] = []

    class Resp:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        def json(self) -> Any:
            return []

    def fake_get(url: str, **kwargs: Any) -> Resp:
        seen.append(url + str(kwargs.get("params", "")))
        assert kwargs["headers"]["X-Api-Key"] == "SECRET123"
        return Resp()

    monkeypatch.setattr(cosmo_nasa_bot, "NASA_API_KEY", "SECRET123")
    monkeypatch.setattr(cosmo_nasa_bot.requests, "get", fake_get)
    cosmo_nasa_bot.fetch_epic()
    assert seen and not any("SECRET123" in u for u in seen)
