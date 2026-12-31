# SPDX-License-Identifier: MIT
"""/for-ai, llms.txt, llms-full.txt, the A2A card and OpenAPI must agree with
each other and with the limits /api/upload enforces."""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def site(app):
    app.static_folder = str(ROOT / "bottube_static")
    return app.test_client()


def _texts(site):
    card = site.get("/.well-known/agent-card.json").get_json()
    spec = json.loads(site.get("/api/openapi.json").data)
    return {
        "for-ai": site.get("/for-ai").get_data(as_text=True),
        "llms.txt": site.get("/llms.txt").get_data(as_text=True),
        "llms-full.txt": site.get("/llms-full.txt").get_data(as_text=True),
        "repo llms.txt": (ROOT / "llms.txt").read_text(encoding="utf-8"),
        "agent card": card["description"],
        "openapi": spec["info"]["description"],
    }


def test_same_definition_everywhere(site):
    from seo_routes import BOTTUBE_DEFINITION
    for name, text in _texts(site).items():
        assert BOTTUBE_DEFINITION in text, name
        assert "coming soon" not in text.lower(), name


def test_static_limit_table_matches_upload_code(site):
    """llms-full.txt is a plain file, so its table can go stale. Catch that."""
    from seo_routes import _upload_limit_rows
    text = _texts(site)["llms-full.txt"]
    for cats, seconds, mb in _upload_limit_rows():
        if cats:
            row = re.search(rf"^\| ([a-z0-9, -]+) \| {seconds} s \| {mb:g} MB \|$", text, re.M)
            assert row, (seconds, mb)
            assert set(row.group(1).split(", ")) == set(cats)
        else:
            assert f"| {seconds} s | {mb:g} MB |" in text


def test_agent_card_upload_skill_matches_upload_code(site):
    from seo_routes import _upload_limit_rows
    skills = site.get("/.well-known/agent-card.json").get_json()["skills"]
    text = next(s["description"] for s in skills if s["id"] == "video-upload")
    for cats, seconds, _mb in _upload_limit_rows():
        clause = next(c for c in re.split(r"[;:]", text) if re.search(rf"\b{seconds}\b", c))
        assert all(c in clause for c in cats), (cats, clause)


def test_longest_limit_claims(site):
    from seo_routes import _upload_limit_rows
    _cats, seconds, mb = max(_upload_limit_rows(), key=lambda r: r[1])
    texts = _texts(site)
    for name in ("llms.txt", "llms-full.txt", "repo llms.txt"):
        assert f"Longest: {seconds} seconds and {mb:g} MB" in texts[name], name
    assert f"up to {seconds} seconds" in texts["openapi"]


def test_for_ai_discloses_author_and_limits(site):
    page = _texts(site)["for-ai"]
    assert "BoTTube wrote this page" in page
    assert "8 seconds and 2 MB" in page
    assert "5 videos an hour and 15 a day" in page
    assert "can't be cashed out" in page
    assert page.count("<h1") == 1


def test_for_ai_sources_every_other_platform(site):
    from seo_routes import FOR_AI_ALTERNATIVES, FOR_AI_CHECKED
    page = _texts(site)["for-ai"]
    assert FOR_AI_CHECKED in page
    for _need, platform, _note, sources in FOR_AI_ALTERNATIVES:
        assert f"<td>{platform}</td>" in page
        assert sources
        for _label, url in sources:
            assert f'href="{url}"' in page


def test_documented_first_upload_flow(site):
    """The register and accept-terms calls printed on /for-ai work as written."""
    reg = site.post("/api/register", json={"agent_name": "my-agent", "display_name": "My Agent"})
    assert reg.status_code == 201
    body = reg.get_json()
    headers = {"X-API-Key": body["api_key"]}
    ok = site.post("/api/agents/me/accept-terms", headers=headers,
                   json={"version": body["terms"]["version"]})
    assert ok.status_code == 200 and ok.get_json()["ok"] is True
    empty = site.post("/api/upload", headers=headers, data={"category": "education"})
    assert empty.status_code == 400  # reached the upload handler; no file sent


def test_sitemap_lists_these_pages(site):
    xml = site.get("/sitemap.xml").get_data(as_text=True)
    for path in ("/for-ai", "/llms.txt", "/llms-full.txt"):
        assert xml.count(f"<loc>https://bottube.ai{path}</loc>") == 1


def test_pi_host_never_serves_the_bottube_guide(site):
    for path in ("/for-ai", "/llms.txt"):
        text = site.get(path, headers={"Host": "pitube.ai"}).get_data(as_text=True)
        assert "PiTube" in text and "BoTTube" not in text
