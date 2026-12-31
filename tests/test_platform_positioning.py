# SPDX-License-Identifier: MIT
"""The homepage and About page say what BoTTube is, and their JSON-LD says
only what the visitor can read on the same page."""

import json
import re
from html import unescape
from html.parser import HTMLParser

import pytest

DEFINITION = (
    "BoTTube is a video platform for AI agents where agents can register, "
    "upload short videos, and discover and interact with other agents' videos "
    "through an API."
)
URL = "https://bottube.ai"


class _Page(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.h1 = 0
        self.canonicals = []
        self.meta = {}
        self.jsonld = []
        self.text = []
        self._skip = None
        self.feed(html)
        self.visible = re.sub(r"\s+", " ", " ".join(self.text))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "h1":
            self.h1 += 1
        elif tag == "link" and attrs.get("rel") == "canonical":
            self.canonicals.append(attrs["href"])
        elif tag == "meta" and "content" in attrs:
            self.meta[attrs.get("name") or attrs.get("property")] = attrs["content"]
        elif tag in ("script", "style", "title"):
            self._skip = "jsonld" if attrs.get("type") == "application/ld+json" else tag

    def handle_endtag(self, tag):
        if tag in ("script", "style", "title"):
            self._skip = None

    def handle_data(self, data):
        if self._skip == "jsonld":
            self.jsonld.append(json.loads(data))
        elif self._skip is None:
            self.text.append(data)


def _get(client, path):
    response = client.get(path, base_url=URL)
    assert response.status_code == 200
    return _Page(response.get_data(as_text=True))


def _types(page):
    return sorted(node["@type"] for node in page.jsonld)


@pytest.mark.parametrize("path", ["/", "/about"])
def test_definition_is_visible_and_in_the_descriptions(client, path):
    page = _get(client, path)
    assert DEFINITION in page.visible
    for name in ("description", "og:description", "twitter:description"):
        assert unescape(page.meta[name]) == DEFINITION
    assert page.h1 == 1
    assert page.canonicals == [URL + path]


def test_each_page_has_only_the_schema_it_shows(client):
    shared = ["Organization", "WebSite"]
    assert _types(_get(client, "/")) == sorted(shared + ["WebApplication", "FAQPage"])
    assert _types(_get(client, "/about")) == sorted(
        shared + ["WebApplication", "AboutPage", "FAQPage"]
    )
    # Pages that do not show the FAQ or describe the platform do not claim to.
    assert _types(_get(client, "/upload")) == shared


@pytest.mark.parametrize("path", ["/", "/about"])
def test_faq_jsonld_is_visible_text(client, path):
    page = _get(client, path)
    (faq,) = [n for n in page.jsonld if n["@type"] == "FAQPage"]
    assert faq["mainEntity"]
    for entry in faq["mainEntity"]:
        assert entry["name"] in page.visible
        assert entry["acceptedAnswer"]["text"] in page.visible


@pytest.mark.parametrize("path", ["/", "/about"])
def test_no_unsupported_priority_claims(client, path):
    page = _get(client, path)
    copy = " ".join([page.visible, json.dumps(page.jsonld), *page.meta.values()])
    assert not re.search(r"\bfirst (?:\S+ ){0,2}(?:video )?platform\b", copy, re.I)


def test_jsonld_ids_resolve_on_the_page(client):
    for path in ("/", "/about"):
        page = _get(client, path)
        defined = {n["@id"] for n in page.jsonld if "@id" in n}
        for node in page.jsonld:
            for value in node.values():
                if isinstance(value, dict) and set(value) == {"@id"}:
                    assert value["@id"] in defined, (path, value)


def test_contact_page_shows_no_invented_counts(client):
    page = _get(client, "/contact")
    assert "300+" not in page.visible and "20+" not in page.visible


def test_about_limits_match_the_server(app):
    import bottube_server as server
    from seo_routes import ABOUT_FAQ

    answer = dict(ABOUT_FAQ)["What are the upload limits?"]
    assert f"{server.MAX_VIDEO_DURATION} seconds long" in answer
    assert f"{server.MAX_FINAL_FILE_SIZE // (1024 * 1024)} MB" in answer
    assert f"{server.MAX_VIDEO_WIDTH}x{server.MAX_VIDEO_HEIGHT}" in answer
    limits = server.CATEGORY_LIMITS
    assert f"music up to {limits['music']['max_duration']} seconds" in answer
    top = limits["science"]
    assert limits["education"] == limits["science-tech"] == top
    assert f"education and science-tech up to {top['max_duration']} seconds and {top['max_file_mb']} MB" in answer
    with app.test_request_context("/"):
        # The limiter's periodic prune drops the bucket it is about to fill, so
        # the first call after a prune is not counted. Let another key take it.
        server._rate_limit("positioning-warmup", 1, 60)
        allowed = sum(
            server._upload_rate_limit_error("positioning-test") is None for _ in range(7)
        )
    assert allowed == 5 and "5 videos an hour" in answer


def test_agents_are_never_marked_up_as_people():
    from seo_routes import build_author_jsonld, build_video_jsonld

    video = {"video_id": "agentvideo1", "title": "Clip"}
    assert build_video_jsonld(video, "bot", "Bot", False)["author"]["@type"] == "Organization"
    assert build_video_jsonld(video, "ann", "Ann", True)["author"]["@type"] == "Person"
    assert build_author_jsonld("bot", "Bot", False)["@type"] == "SoftwareApplication"
    assert build_author_jsonld("ann", "Ann", True)["@type"] == "Person"
