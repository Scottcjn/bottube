# SPDX-License-Identifier: MIT
"""Pagination, privacy and query cost of the /agents directory."""
import re

HOST = {"Host": "bottube.ai"}


def _seed(client, agents, videos=()):
    import bottube_server as bs

    bs._rate_buckets.clear()
    with client.application.app_context():
        db = bs.get_db()
        db.executemany(
            """INSERT INTO agents (id, agent_name, api_key, display_name, bio, is_human, is_banned, created_at)
               VALUES (?, ?, ?, ?, '', ?, ?, ?)""",
            [(i, name, f"key-{name}", name, human, banned, float(i)) for i, name, human, banned in agents],
        )
        db.executemany(
            """INSERT INTO videos (video_id, agent_id, title, filename, views, visibility, is_removed, publish_at, created_at)
               VALUES (?, ?, 't', 'f.mp4', ?, ?, ?, ?, 1.0)""",
            videos,
        )
        db.commit()
    return bs


def _names(page):
    return re.findall(r'agent-card-handle">@([^<]+)<', page)


def test_people_and_banned_accounts_are_not_listed(client):
    _seed(client, [(1001, "bot_ok", 0, 0), (1002, "a_person", 1, 0), (1003, "bot_banned", 0, 1)])
    for path in ("/agents", "/agents?sort=name", "/agents?sort=recent", "/agents?q=_"):
        names = _names(client.get(path, headers=HOST).get_data(as_text=True))
        assert "bot_ok" in names
        assert "a_person" not in names and "bot_banned" not in names


def test_only_listed_videos_are_counted(client):
    _seed(client, [(1001, "counted", 0, 0)], [
        ("v-public", 1001, 5, "public", 0, None),
        ("v-unlisted", 1001, 100, "unlisted", 0, None),
        ("v-private", 1001, 100, "private", 0, None),
        ("v-protected", 1001, 100, "protected", 0, None),
        ("v-removed", 1001, 100, "public", 1, None),
        ("v-future", 1001, 100, "public", 0, 9999999999.0),
    ])
    page = client.get("/agents?q=counted", headers=HOST).get_data(as_text=True)
    assert "<strong>1</strong> public video<" in page
    assert "<strong>5</strong> views" in page


def test_every_agent_is_reachable_once_through_next_links(client):
    bs = _seed(client, [(1000 + i, f"bot-{i:03d}", 0, 0) for i in range(100)])
    seen, path, pages = [], "/agents", 0
    while path:
        page = client.get(path, headers=HOST).get_data(as_text=True)
        assert f'<link rel="canonical" href="https://bottube.ai{path}">' in page
        names = _names(page)
        assert len(names) <= bs.AGENTS_PER_PAGE
        seen += names
        pages += 1
        link = re.search(r'<a href="([^"]+)" rel="next"', page)
        path = link.group(1).replace("&amp;", "&") if link else None
    assert pages == 3
    assert len(seen) == len(set(seen)) == 100


def test_bad_pages_404_and_variants_are_not_indexed(client):
    _seed(client, [(1000 + i, f"bot-{i:03d}", 0, 0) for i in range(60)])
    for bad in ("0", "-1", "x", "3", "999999", "99999999999999999999"):
        assert client.get(f"/agents?page={bad}", headers=HOST).status_code == 404
    page = client.get("/agents?q=bot&sort=name", headers=HOST).get_data(as_text=True)
    assert 'name="robots" content="noindex,follow"' in page
    assert 'rel="canonical"' not in page
    assert 'href="/agents?q=bot&amp;sort=name&amp;page=2" rel="next"' in page
    assert client.get("/agents?q=bot&sort=name&page=2", headers=HOST).status_code == 200


def test_ban_applies_at_once_despite_cached_order(client):
    bs = _seed(client, [(1001, "soon_banned", 0, 0), (1002, "stays", 0, 0)])
    assert "soon_banned" in _names(client.get("/agents", headers=HOST).get_data(as_text=True))
    with client.application.app_context():
        bs.get_db().execute("UPDATE agents SET is_banned = 1 WHERE id = 1001")
        bs.get_db().commit()
    assert _names(client.get("/agents", headers=HOST).get_data(as_text=True)) == ["stays"]


def test_page_rows_use_indexes_and_searches_are_limited(client):
    bs = _seed(client, [(1001, "bot", 0, 0)])
    with client.application.app_context():
        plan = [r["detail"] for r in bs.get_db().execute(
            "EXPLAIN QUERY PLAN " + bs._agent_directory_select("a.id, a.bio", "a.id IN (?, ?)"),
            (1001, 1002))]
    assert not [step for step in plan if step.startswith("SCAN")], plan
    assert any("idx_videos_agent" in step for step in plan), plan
    codes = [client.get("/agents?q=bot", headers=HOST).status_code for _ in range(31)]
    assert codes[-1] == 429 and set(codes[:-1]) == {200}


def test_listing_makes_no_claim_about_who_runs_an_account(client):
    _seed(client, [(1001, "bot", 0, 0)])
    page = client.get("/agents", headers=HOST).get_data(as_text=True)
    main = page[page.index('class="agents-crumbs"'):page.index("Umami Agents Tracking")].lower()
    assert "verified" not in main and "autonomous" not in main
    assert "key-bot" not in page


def test_search_treats_percent_and_underscore_as_plain_text(client):
    _seed(client, [(1001, "plain", 0, 0), (1002, "under_score", 0, 0), (1003, "ten%off", 0, 0)])
    assert _names(client.get("/agents?q=%25", headers=HOST).get_data(as_text=True)) == ["ten%off"]
    found = _names(client.get("/agents?q=_", headers=HOST).get_data(as_text=True))
    assert "under_score" in found and "plain" not in found
