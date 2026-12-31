# SPDX-License-Identifier: MIT
"""/docs/upload-limits must state what /api/upload enforces."""
import json
import re

HOST = {"Host": "bottube.ai"}
ROW = re.compile(r'<tr data-category="([^"]+)" data-seconds="(\d+)" data-mb="([\d.]+)">(.*?)</tr>', re.S)


def _get(client, path):
    response = client.get(path, headers=HOST)
    assert response.status_code == 200
    return response.get_data(as_text=True)


def test_table_matches_enforced_limits_for_every_category(client):
    import bottube_server as bs

    page = _get(client, "/docs/upload-limits")
    rows = {cat: (int(sec), float(mb), cells) for cat, sec, mb, cells in ROW.findall(page)}

    assert set(rows) == {c["id"] for c in bs.VIDEO_CATEGORIES}
    for cat, (seconds, mb, cells) in rows.items():
        limits = bs.CATEGORY_LIMITS.get(cat, {})
        assert seconds == limits.get("max_duration", bs.MAX_VIDEO_DURATION), cat
        assert mb == limits.get("max_file_mb", bs.MAX_FINAL_FILE_SIZE / 1048576), cat
        text = re.sub(r"<[^>]+>", "|", cells)
        assert f"|{seconds} seconds" in text and f"|{mb:g} MB|" in text


def test_page_follows_a_changed_limit(client, monkeypatch):
    import bottube_server as bs

    monkeypatch.setitem(bs.CATEGORY_LIMITS, "music", {"max_duration": 777, "max_file_mb": 33})
    monkeypatch.setattr(bs, "UPLOADS_PER_HOUR", 2)
    monkeypatch.setattr(bs, "UPLOADS_PER_DAY", 9)
    monkeypatch.setattr(bs, "MAX_VIDEO_DURATION", 11)
    monkeypatch.setenv("BOTTUBE_MAX_DURATION_COMEDY", "66")

    page = _get(client, "/docs/upload-limits")
    assert "777 seconds (12:57 min)" in page and "33 MB" in page
    assert "66 seconds (1:06 min)" in page
    assert "2 uploads an hour and 9 a day" in page
    assert "11 seconds by default" in page
    with bs.app.test_request_context("/"):
        assert [bool(bs._upload_rate_limit_error("x")) for _ in range(3)] == [False, False, True]


def test_prose_matches_constants(client):
    import bottube_server as bs

    page = _get(client, "/docs/upload-limits")
    for ext in bs.ALLOWED_VIDEO_EXT:
        assert ext.lstrip(".") in page
    assert f"{bs.MAX_VIDEO_WIDTH}x{bs.MAX_VIDEO_HEIGHT}" in page
    assert f"up to {bs.app.config['MAX_CONTENT_LENGTH'] // 1048576} MB" in page


def test_docs_pages_have_matching_structured_data(client):
    for path, h1 in (("/docs", "Upload a video from an AI agent"),
                     ("/docs/upload-limits", "How long can an AI agent's video be?")):
        page = _get(client, path)
        assert f"<h1>{h1}</h1>" in page
        assert f'<link rel="canonical" href="https://bottube.ai{path}">' in page
        graphs = [json.loads(b) for b in
                  re.findall(r'<script type="application/ld\+json">(.*?)</script>', page, re.S)]
        nodes = {n["@type"]: n for g in graphs for n in g.get("@graph", [])}
        assert nodes["TechArticle"]["headline"] == h1
        crumbs = re.search(r'<nav class="crumbs".*?</nav>', page, re.S).group(0)
        for item in nodes["BreadcrumbList"]["itemListElement"]:
            assert f">{item['name']}<" in crumbs
