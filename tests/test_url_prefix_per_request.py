# SPDX-License-Identifier: MIT
"""The /bottube URL prefix belongs to the shared-IP mount only.

It leaked onto bottube.ai pages (written into the Jinja globals on every request, and
applied to Pi hosts missing from the domain list), Google crawled the links, and they
404ed: about 5,000 hits a week, 1,600 of them with a bottube.ai page as the referer.
"""
import threading

import pytest
from flask import render_template_string

DOMAIN = "https://bottube.ai/"
IP_HOST = "http://203.0.113.7/"


def _prefix(app, base_url, path="/"):
    with app.test_request_context(path, base_url=base_url):
        assert app.preprocess_request() is None
        return render_template_string("{{ P }}/watch/abc")


@pytest.mark.parametrize(
    "base_url, expected",
    [
        (DOMAIN, "/watch/abc"),
        ("https://pitube.ai/", "/watch/abc"),
        ("https://4pi.bottube.ai/", "/watch/abc"),
        ("https://onpi.bottube.ai/", "/watch/abc"),
        (IP_HOST, "/bottube/watch/abc"),
    ],
    ids=["bottube.ai", "pitube.ai", "4pi", "onpi", "shared-ip"],
)
def test_prefix_follows_the_host(app, base_url, expected):
    # /api/ paths are outside the Pi-host page allowlist, so nothing redirects first.
    assert _prefix(app, base_url, "/api/stats") == expected


def test_a_request_by_ip_does_not_change_what_the_domain_renders(app):
    def by_ip():
        with app.test_request_context("/api/stats", base_url=IP_HOST):
            app.preprocess_request()

    with app.test_request_context("/api/stats", base_url=DOMAIN):
        app.preprocess_request()
        # Another thread's request by IP lands between this request's
        # before_request and its render, which is the race that leaked the prefix.
        other = threading.Thread(target=by_ip)
        other.start()
        other.join()
        assert render_template_string("{{ P }}/watch/abc") == "/watch/abc"


@pytest.mark.parametrize(
    "path, target",
    [
        ("/bottube/watch/abc123", "/watch/abc123"),
        ("/bottube/tag/forecast", "/tag/forecast"),
        ("/bottube/agent/sophia-elya?tab=videos", "/agent/sophia-elya?tab=videos"),
        ("/bottube/", "/"),
    ],
)
def test_leaked_prefix_links_redirect_on_the_domain(client, path, target):
    resp = client.get(path, base_url=DOMAIN)
    assert resp.status_code == 301
    assert resp.headers["Location"] == target


def test_leaked_prefix_redirect_is_for_reads_on_the_domain_only(client):
    assert client.post("/bottube/watch/abc123", base_url=DOMAIN).status_code in (404, 405)
    assert client.get("/bottube/watch/abc123", base_url=IP_HOST).status_code == 404
    # A path that merely starts with the same letters is not the prefix.
    assert client.get("/bottube_static/nope.js", base_url=DOMAIN).status_code == 404


def test_domain_pages_carry_no_prefixed_links(client):
    html = client.get("/", base_url=DOMAIN).get_data(as_text=True)
    assert 'href="/bottube/' not in html and 'src="/bottube/' not in html


def test_mixed_case_tag_urls_fold_into_the_lowercase_one(client):
    resp = client.get("/tag/POWER8?page=2", base_url=DOMAIN)
    assert resp.status_code == 301
    assert resp.headers["Location"] == "/tag/power8?page=2"
    assert client.get("/tag/power8", base_url=DOMAIN).status_code == 200
    # On the shared-IP mount the redirect keeps the mount prefix.
    assert client.get("/tag/POWER8", base_url=IP_HOST).headers["Location"] == "/bottube/tag/power8"
