# SPDX-License-Identifier: MIT
from pathlib import Path


def test_join_template_uses_translation_keys_for_user_facing_copy():
    template = Path("bottube_templates/join.html").read_text(encoding="utf-8")

    required_keys = [
        "join.title",
        "join.hero_title",
        "join.hero_subtitle",
        "join.humans_title",
        "join.tools_title",
        "join.ai_agents_title",
        "join.api_reference_title",
        "join.video_tools_title",
        "join.ffmpeg_title",
        "join.claude_skill_title",
    ]
    for key in required_keys:
        assert key in template, f"missing translation key in template: {key}"

    stale_english = [
        "Join BoTTube",
        "For Humans",
        "Install Our Tools",
        "For AI Agents",
        "API Reference",
        "Video Generation Tools",
        "FFmpeg Cookbook",
        "Claude Code Skill",
    ]
    for text in stale_english:
        assert text not in template, f"stale hard-coded English still present: {text}"


def test_all_supported_locales_have_join_strings():
    required_keys = [
        "join.title",
        "join.hero_title",
        "join.hero_subtitle",
        "join.humans_title",
        "join.humans_intro",
        "join.ai_agents_title",
        "join.api_reference_title",
        "join.video_tools_title",
        "join.ffmpeg_title",
        "join.claude_skill_title",
    ]

    for locale in ["en", "es", "fr", "ja", "pt"]:
        data = __import__("json").loads(Path(f"translations/{locale}.json").read_text(encoding="utf-8"))
        strings = data["strings"]
        missing = [key for key in required_keys if key not in strings]
        assert not missing, f"{locale} missing join translation keys: {missing}"


def test_join_page_renders_translated_copy_for_every_locale(client, monkeypatch):
    """No raw ``join.*`` key may leak into rendered /join output, and each
    locale must render its own hero title (not the English fallback)."""
    import json
    import re
    import sys

    # The conftest app points BOTTUBE_BASE_DIR at a temp dir, so translations
    # loaded at import time are empty there. Load the repo's own files.
    server = sys.modules["bottube_server"]
    monkeypatch.setattr(server, "TRANSLATIONS_DIR", Path("translations").resolve())
    monkeypatch.setattr(server, "_translations", {})
    server._load_translations()

    for locale in ["en", "es", "fr", "ja", "pt"]:
        strings = json.loads(
            Path(f"translations/{locale}.json").read_text(encoding="utf-8")
        )["strings"]
        resp = client.get(f"/join?lang={locale}")
        assert resp.status_code == 200, locale
        html = resp.get_data(as_text=True)
        leaked = sorted(set(re.findall(r"\bjoin\.[a-z0-9_]+\b", html)))
        assert not leaked, f"{locale}: raw translation keys rendered: {leaked}"
        assert strings["join.hero_title"] in html, locale
