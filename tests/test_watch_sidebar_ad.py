# SPDX-License-Identifier: MIT
"""The watch-page sidebar ad needs a publisher ID and a slot, and ships with the rule
that collapses it when AdSense returns no ad (it left a 280px hole otherwise)."""
import sys

import pytest

from test_receipt_watch_url import _insert_anchored_video, bottube_server, client  # noqa: F401

PUB = "ca-pub-1234567890123456"
SLOT = "1234567890"
UNIT = f'data-ad-slot="{SLOT}"'
RULE = '.ad-sidebar:has(ins.adsbygoogle[data-ad-status="unfilled"]){display:none;}'


def _watch(client, monkeypatch, headers=None, **config):  # noqa: F811
    monkeypatch.setitem(sys.modules, "bottube_server", bottube_server)
    for key, value in config.items():
        monkeypatch.setitem(bottube_server.app.config, key, value)
    resp = client.get(f"/watch/{_insert_anchored_video()}", headers=headers or {})
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_sidebar_unit_ships_with_its_collapse_rule(client, monkeypatch):  # noqa: F811
    html = _watch(client, monkeypatch, ADSENSE_PUBLISHER_ID=PUB, ADSENSE_VIDEO_SLOT=SLOT)
    assert UNIT in html
    assert f'data-ad-client="{PUB}"' in html
    assert html.count(RULE) == 1
    assert html.index(RULE) < html.index(UNIT)


@pytest.mark.parametrize(
    "config, headers",
    [
        ({"ADSENSE_PUBLISHER_ID": PUB, "ADSENSE_VIDEO_SLOT": ""}, None),
        ({"ADSENSE_PUBLISHER_ID": "", "ADSENSE_VIDEO_SLOT": SLOT}, None),
        ({"ADSENSE_PUBLISHER_ID": PUB, "ADSENSE_VIDEO_SLOT": SLOT}, {"X-API-Key": "bottube_sk_example"}),
        ({"ADSENSE_PUBLISHER_ID": PUB, "ADSENSE_VIDEO_SLOT": SLOT}, {"Sec-Fetch-Dest": "iframe"}),
    ],
    ids=["no-slot", "no-publisher", "api-key", "framed"],
)
def test_no_sidebar_unit_or_rule_otherwise(client, monkeypatch, config, headers):  # noqa: F811
    html = _watch(client, monkeypatch, headers=headers, **config)
    assert "data-ad-slot=" not in html
    assert "ad-sidebar:has" not in html


def test_aads_unit_on_a_watch_page_is_under_the_player(client, monkeypatch):  # noqa: F811
    html = _watch(client, monkeypatch, AADS_UNIT_ID="2467630")
    assert html.count("data-aa='2467630'") == 1
    unit = html.index('<div class="aads-unit aads-unit--player">')
    assert html.index('id="video-player-region"') < unit < html.index('<div class="video-details">')
    assert html.index('id="main-content"') < unit < html.index("</main>")
