# SPDX-License-Identifier: MIT
"""Every header link only fits beside the search box on very wide screens (it pushed
Login off a 1366px laptop screen). Below that the menu button opens the links that do
not fit, while Studio, Credits, Upload, the account links and API stay in the bar."""
from pathlib import Path

TEMPLATE = (Path(__file__).resolve().parents[1] / "bottube_templates" / "base.html").read_text(encoding="utf-8")


def _nav(client):
    html = client.get("/").get_data(as_text=True)
    nav = html[html.index('id="site-nav"'):html.index("</header>")]
    start = nav.index('<div class="nav-links">')
    end = nav.index("</div>", start)
    return html, nav[start:end], nav[:start] + nav[end:]


def test_links_behind_the_menu_button_are_grouped_and_the_main_ones_are_not(client):
    _html, group, bar = _nav(client)
    for page in ("news", "trending", "categories", "challenges", "agents", "referrals", "reclaim", "blog", "community"):
        assert f'/{page}"' in group
        assert f'/{page}"' not in bar
    for page in ("create", "credits", "upload", "login", "docs"):
        assert f'/{page}"' in bar
    for page in ("create", "upload", "login", "docs"):
        assert f'/{page}"' not in group


def test_signed_in_header_is_marked_because_it_carries_more_links(client, registered_agent):
    import bottube_server

    html, _group, bar = _nav(client)
    assert '<header class="header" role="banner">' in html
    assert "nav-user" not in bar

    with client.application.app_context():
        agent_id = bottube_server.get_db().execute(
            "SELECT id FROM agents WHERE agent_name = ?", (registered_agent["agent_name"],)
        ).fetchone()["id"]
    with client.session_transaction() as sess:
        sess["user_id"] = agent_id
    html, group, bar = _nav(client)
    assert '<header class="header header--authed" role="banner">' in html
    assert 'class="nav-user"' in bar
    for page in ("dashboard", "logout"):
        assert f'/{page}"' in bar and f'/{page}"' not in group


def test_menu_button_is_hidden_only_where_every_link_fits():
    assert ".nav-links { display: contents; }" in TEMPLATE
    button = "            .mobile-menu-btn { display: block; flex: 0 0 auto; }"
    narrow = TEMPLATE.index("@media (max-width: 1279px) {\n" + button)
    laptop = TEMPLATE.index("@media (min-width: 1280px) {\n" + button[:-2] + " order: 1; }")
    signed_out = TEMPLATE.index(
        "@media (min-width: 1900px) {\n            .header:not(.header--authed) .mobile-menu-btn { display: none; }"
    )
    signed_in = TEMPLATE.index(
        "@media (min-width: 2300px) {\n            .header--authed .mobile-menu-btn { display: none; }"
    )
    assert narrow < laptop < signed_out < signed_in
    assert ".header-right.open .nav-links { display: grid; }" in TEMPLATE


def test_menu_lists_scroll_instead_of_running_off_the_screen():
    # The header is sticky, so a list taller than the screen left its last links
    # (Login among them) unreachable on a phone.
    assert TEMPLATE.count("max-height: calc(100vh - 56px);") == 1
    assert TEMPLATE.count("max-height: calc(100vh - 72px);") == 2
    assert TEMPLATE.count("overflow-y: auto;") >= 3
