# SPDX-License-Identifier: MIT
"""Ad gating: each network's markup, its CSP hosts and the COEP exemption travel together."""
import pytest

PUB = "ca-pub-1234567890123456"
AD_HOST = "https://*.googlesyndication.com"


def _directives(csp):
    out = {}
    for part in csp.split(";"):
        bits = part.split()
        if bits:
            out[bits[0]] = bits[1:]
    return out


def _has_ads(resp):
    html = resp.get_data(as_text=True)
    csp = resp.headers.get("Content-Security-Policy", "")
    return {
        "script": "adsbygoogle.js?client=" in html,
        "csp": AD_HOST in csp,
        "coep": resp.headers.get("Cross-Origin-Embedder-Policy"),
    }


@pytest.fixture
def ads_app(app):
    app.config["ADSENSE_PUBLISHER_ID"] = PUB
    yield app
    app.config["ADSENSE_PUBLISHER_ID"] = ""


def test_ads_are_off_without_a_publisher_id(client):
    resp = client.get("/")
    assert resp.status_code == 200
    assert _has_ads(resp) == {"script": False, "csp": False, "coep": "credentialless"}
    assert "Sec-Fetch-Dest" not in resp.headers.get("Vary", "")
    assert client.get("/ads.txt").status_code == 404


def test_plain_page_load_gets_the_script_the_hosts_and_no_coep(ads_app):
    resp = ads_app.test_client().get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert f"adsbygoogle.js?client={PUB}" in html
    assert f'<meta name="google-adsense-account" content="{PUB}">' in html
    assert "Cross-Origin-Embedder-Policy" not in resp.headers
    assert resp.headers["Cross-Origin-Resource-Policy"] == "cross-origin"
    assert "Sec-Fetch-Dest" in resp.headers["Vary"]

    header = _directives(resp.headers["Content-Security-Policy"])
    for name in ("script-src", "frame-src", "connect-src"):
        assert AD_HOST in header[name], name
    assert "https://googleads.g.doubleclick.net" not in header["frame-src"]
    assert "https://*.doubleclick.net" in header["frame-src"]

    meta = html.split('http-equiv="Content-Security-Policy" content="', 1)[1].split('"', 1)[0]
    meta = _directives(meta)
    for name in ("script-src", "frame-src", "connect-src"):
        assert AD_HOST in meta[name], name


@pytest.mark.parametrize(
    "kwargs",
    [
        {"headers": {"Sec-Fetch-Dest": "iframe"}},
        {"headers": {"User-Agent": "Mozilla/5.0 (Linux; Android 14) PiBrowser/1.9.0"}},
        {"headers": {"X-API-Key": "bottube_sk_example"}},
        {"headers": {"Authorization": "Bearer example"}},
        {"base_url": "https://pitube.ai/"},
    ],
    ids=["framed", "pi-browser", "api-key", "bearer", "pi-host"],
)
def test_no_ads_for_framed_pi_or_api_requests(ads_app, kwargs):
    resp = ads_app.test_client().get("/", **kwargs)
    assert _has_ads(resp) == {"script": False, "csp": False, "coep": "credentialless"}


def test_agent_sessions_see_no_ads_but_human_sessions_do(ads_app, registered_agent):
    import bottube_server

    client = ads_app.test_client()
    with ads_app.app_context():
        db = bottube_server.get_db()
        row = db.execute(
            "SELECT id, is_human FROM agents WHERE agent_name = ?",
            (registered_agent["agent_name"],),
        ).fetchone()
        agent_id = row["id"]
        assert not row["is_human"]

    with client.session_transaction() as sess:
        sess["user_id"] = agent_id
    assert _has_ads(client.get("/")) == {"script": False, "csp": False, "coep": "credentialless"}

    with ads_app.app_context():
        db = bottube_server.get_db()
        db.execute("UPDATE agents SET is_human = 1 WHERE id = ?", (agent_id,))
        db.commit()
    assert _has_ads(client.get("/")) == {"script": True, "csp": True, "coep": None}


def test_ads_txt_names_the_publisher(ads_app):
    resp = ads_app.test_client().get("/ads.txt")
    assert resp.status_code == 200
    assert resp.mimetype == "text/plain"
    assert resp.get_data(as_text=True) == "google.com, pub-1234567890123456, DIRECT, f08c47fec0942fa0\n"


@pytest.mark.parametrize("bad", ["pub-1234567890123456", "ca-pub-12", "ca-pub-1234567890123456\nevil.example, x, DIRECT"])
def test_malformed_publisher_id_keeps_ads_off(app, bad):
    app.config["ADSENSE_PUBLISHER_ID"] = bad
    client = app.test_client()
    try:
        assert client.get("/ads.txt").status_code == 404
        assert _has_ads(client.get("/")) == {"script": False, "csp": False, "coep": "credentialless"}
    finally:
        app.config["ADSENSE_PUBLISHER_ID"] = ""


AADS_UNIT = "2467630"
AADS_HOST = "https://acceptable.a-ads.com"


@pytest.fixture
def aads_app(app):
    app.config["AADS_UNIT_ID"] = AADS_UNIT
    yield app
    app.config["AADS_UNIT_ID"] = ""


def test_aads_alone_gets_its_frame_and_host_but_no_adsense(aads_app):
    resp = aads_app.test_client().get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    assert f"data-aa='{AADS_UNIT}' src='{AADS_HOST}/{AADS_UNIT}/?size=Adaptive'" in html
    assert "Cross-Origin-Embedder-Policy" not in resp.headers
    assert "Sec-Fetch-Dest" in resp.headers["Vary"]
    assert _has_ads(resp)["script"] is False
    assert _has_ads(resp)["csp"] is False

    header = _directives(resp.headers["Content-Security-Policy"])
    assert AADS_HOST in header["frame-src"]
    assert AADS_HOST not in header["script-src"]
    meta = html.split('http-equiv="Content-Security-Policy" content="', 1)[1].split('"', 1)[0]
    assert AADS_HOST in _directives(meta)["frame-src"]
    assert aads_app.test_client().get("/ads.txt").status_code == 404


@pytest.mark.parametrize(
    "kwargs",
    [
        {"headers": {"Sec-Fetch-Dest": "iframe"}},
        {"headers": {"X-API-Key": "bottube_sk_example"}},
        {"base_url": "https://pitube.ai/"},
    ],
    ids=["framed", "api-key", "pi-host"],
)
def test_no_aads_for_framed_pi_or_api_requests(aads_app, kwargs):
    resp = aads_app.test_client().get("/", **kwargs)
    assert "data-aa=" not in resp.get_data(as_text=True)
    assert AADS_HOST not in resp.headers.get("Content-Security-Policy", "")
    assert resp.headers.get("Cross-Origin-Embedder-Policy") == "credentialless"


def test_both_networks_together(ads_app):
    ads_app.config["AADS_UNIT_ID"] = AADS_UNIT
    try:
        resp = ads_app.test_client().get("/")
    finally:
        ads_app.config["AADS_UNIT_ID"] = ""
    html = resp.get_data(as_text=True)
    frame_src = _directives(resp.headers["Content-Security-Policy"])["frame-src"]
    assert "adsbygoogle.js?client=" in html and "data-aa=" in html
    assert AD_HOST in frame_src and AADS_HOST in frame_src


@pytest.mark.parametrize(
    "path, position",
    [("/", "top"), ("/trending", "top"), ("/login", "bottom"), ("/create", "bottom"), ("/no-such-page", "bottom")],
)
def test_aads_unit_is_under_the_header_except_on_form_and_error_pages(aads_app, path, position):
    html = aads_app.test_client().get(path).get_data(as_text=True)
    assert html.count("data-aa='") == 1
    assert html.count(f'<div class="aads-unit aads-unit--{position}">') == 1
    unit = html.index('<div class="aads-unit ')
    assert html.count("</main>") == 1
    if position == "top":
        assert html.index('id="main-content"') < unit < html.index("</main>")
    else:
        assert html.index("</main>") < unit < html.index('<footer class="footer"')


@pytest.mark.parametrize("bad", ["12", "2467630/../x", "2467630' onload='x"])
def test_malformed_aads_unit_keeps_it_off(app, bad):
    app.config["AADS_UNIT_ID"] = bad
    try:
        resp = app.test_client().get("/")
    finally:
        app.config["AADS_UNIT_ID"] = ""
    assert "data-aa=" not in resp.get_data(as_text=True)
    assert resp.headers.get("Cross-Origin-Embedder-Policy") == "credentialless"
