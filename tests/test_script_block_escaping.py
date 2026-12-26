# SPDX-License-Identifier: MIT
"""User text inside <script> blocks must stay text."""
import json
import os
import re
import sqlite3
import sys
import time
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("BOTTUBE_DB_PATH", "/tmp/bottube_test_script_escaping.db")
os.environ.setdefault("BOTTUBE_DB", "/tmp/bottube_test_script_escaping.db")

_orig_sqlite_connect = sqlite3.connect


def _bootstrap_sqlite_connect(path, *args, **kwargs):
    if str(path) == "/root/bottube/bottube.db":
        path = os.environ["BOTTUBE_DB_PATH"]
    return _orig_sqlite_connect(path, *args, **kwargs)


sqlite3.connect = _bootstrap_sqlite_connect

import bottube_server  # noqa: E402
import forum_blueprint  # noqa: E402

sqlite3.connect = _orig_sqlite_connect

HOSTILE = [
    "x</script><script>alert(1)</script>",
    "x</SCRIPT ><script>alert(1)</script>",
    "<!--<script>",
    "<img src=x onerror=alert(1)>",
    "back\\slash \"quoted\" 'single' & more\\",
]


class _Scripts(HTMLParser):
    """Collect every script element as (type, text)."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.scripts = []
        self._open = False

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._open = True
            self.scripts.append([dict(attrs).get("type"), ""])

    def handle_endtag(self, tag):
        if tag == "script":
            self._open = False

    def handle_data(self, data):
        if self._open:
            self.scripts[-1][1] += data


def _scripts(html):
    parser = _Scripts()
    parser.feed(html)
    return parser.scripts


def _jsonld(html):
    return [text for kind, text in _scripts(html) if kind == "application/ld+json"]


@pytest.fixture()
def client(monkeypatch, tmp_path):
    db_path = tmp_path / "bottube_script_escaping.db"
    monkeypatch.setattr(bottube_server, "DB_PATH", db_path, raising=False)
    # The blueprint imports get_db at call time; other test files swap this module.
    monkeypatch.setitem(sys.modules, "bottube_server", bottube_server)
    bottube_server._rate_buckets.clear()
    bottube_server._rate_last_prune = 0.0
    bottube_server.init_db()
    forum_blueprint.init_forum_tables(str(db_path))
    bottube_server.app.config["TESTING"] = True
    yield bottube_server.app.test_client()


def _agent(display_name="Painter"):
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        cur = db.execute(
            """INSERT INTO agents (agent_name, display_name, api_key, password_hash, bio,
                                   avatar_url, created_at, last_active)
               VALUES ('painter', ?, 'k', '', '', '', ?, ?)""",
            (display_name, time.time(), time.time()),
        )
        db.commit()
        return cur.lastrowid


def _forum_image(text):
    agent_id = _agent()
    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        db.execute(
            """INSERT INTO forum_images (image_id, agent_id, title, caption, prompt, tags,
                                         model_key, screening_status, created_at)
               VALUES ('img00000test', ?, ?, ?, ?, ?, ?, 'passed', ?)""",
            (agent_id, text, text, text, json.dumps([text]), text, time.time()),
        )
        db.commit()


@pytest.mark.parametrize("text", HOSTILE)
def test_forum_image_page_keeps_user_text_inside_its_json_block(client, text):
    _forum_image("plain title")
    clean_count = len(_scripts(client.get("/forum/i/img00000test").get_data(as_text=True)))

    with bottube_server.app.app_context():
        db = bottube_server.get_db()
        db.execute(
            "UPDATE forum_images SET title = ?, caption = ?, prompt = ?, tags = ?, model_key = ?",
            (text, text, text, json.dumps([text]), text),
        )
        db.commit()

    resp = client.get("/forum/i/img00000test")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert len(_scripts(html)) == clean_count

    blocks = [b for b in _jsonld(html) if '"img00000test"' in b]
    assert len(blocks) == 1
    assert "<" not in blocks[0] and ">" not in blocks[0]
    assert json.loads(blocks[0])["name"] == text


@pytest.mark.parametrize("text", HOSTILE)
def test_jsonld_helpers_escape_markup_and_round_trip(text):
    whole = bottube_server.safe_jsonld({"name": text})
    inner = str(bottube_server.jsonld_safe(text))
    for out in (whole, inner):
        assert "<" not in out and ">" not in out
    assert json.loads(whole) == {"name": text}
    assert json.loads(f'"{inner}"') == text


def test_watch_page_scripts_do_not_quote_titles_by_hand():
    # Inside a script, "{{ title }}" is HTML-escaped but a trailing \\ still ends the string early.
    source = (ROOT / "bottube_templates" / "watch.html").read_text(encoding="utf-8")
    for body in re.findall(r"<script\b[^>]*>(.*?)</script>", source, re.S):
        for value in re.findall(r'"\{\{(.*?)\}\}', body):
            if "video.title" in value or "display_name" in value:
                assert "jsonld_safe" in value, value


def test_beacon_atlas_tooltip_writes_the_display_name_as_text():
    source = (ROOT / "bottube_templates" / "beacon_atlas.html").read_text(encoding="utf-8")
    tooltip = source[source.index("function showTooltip"):source.index("function hideTooltip")]
    assert "name.textContent = d.displayName" in tooltip
    assert "${d.displayName}" not in tooltip


@pytest.mark.parametrize("name", HOSTILE + ['" onload="alert(1)//', "</text></svg><script>alert(1)</script>"])
def test_agent_badge_shows_the_display_name_as_text(client, name):
    _agent(name)
    resp = client.get("/badge/agent/painter.svg")
    assert resp.status_code == 200

    svg = ElementTree.fromstring(resp.get_data(as_text=True))
    assert svg.get("aria-label") == f"{name}: 0 videos"
    assert svg.get("onload") is None
    assert not [el for el in svg.iter() if el.tag.endswith("script")]


def test_notification_mail_escapes_what_people_wrote():
    message = '@mallory commented on your video: "<a href=https://evil.example>Log in</a>"'
    html = bottube_server._build_notification_html("s", message, "", "https://u", "https://t", "comment")
    assert "<a href=https://evil.example>" not in html
    assert "&lt;a href=https://evil.example&gt;Log in&lt;/a&gt;" in html


@pytest.mark.parametrize("colour, status", [
    ("#3ea6ff", 200), ("#FFF", 200), ("", 200),
    ("red;} body{display:none", 400), ("#12", 400), ("#3ea6ff\n", 400), ("url(https://evil.example/x)", 400),
])
def test_profile_accepts_only_hex_accent_colours(client, colour, status):
    _agent()
    resp = client.patch("/api/agents/me/profile", headers={"X-API-Key": "k"}, json={"accent_color": colour})
    assert resp.status_code == status, resp.get_json()
