# SPDX-License-Identifier: MIT
"""Anchor lookups read public block data, so the site needs no wallet key."""

import io
import json
import urllib.error

import pytest

ROOT = "ab" * 32
OTHER_ROOT = "cd" * 32
TX = "11" * 32
MISSING_TX = "22" * 32
BLOCK = 400
TIP = 500
ADMIN = {"X-Admin-Key": "test-admin"}


def _tx(tx_id, root):
    return {
        "id": tx_id,
        "outputs": [{
            "value": 1_000_000,
            "ergoTree": "0008cd03" + "ef" * 32,
            "creationHeight": BLOCK - 1,
            "additionalRegisters": {"R4": "0e20" + root, "R5": "0402"},
        }],
    }


class FakeNode:
    """Serves blocks to anyone and refuses wallet calls, like the node without its key."""

    def __init__(self):
        self.blocks = {}
        self.paths = []
        self.down = False

    def urlopen(self, request, timeout=None):
        url = getattr(request, "full_url", request)
        path = "/" + url.split("//", 1)[1].split("/", 1)[1]
        self.paths.append(path)
        if self.down:
            raise urllib.error.URLError("connection refused")
        if path == "/info":
            body = {"fullHeight": TIP}
        elif path.startswith("/blocks/at/"):
            body = [f"header-{path.rsplit('/', 1)[1]}"]
        elif path.startswith("/blocks/header-"):
            height = int(path.split("/")[2].split("-")[1])
            body = {"transactions": self.blocks.get(height, [])}
        else:
            raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)
        return io.BytesIO(json.dumps(body).encode())


@pytest.fixture
def node(app, monkeypatch):
    import bottube_server

    fake = FakeNode()
    monkeypatch.setattr(bottube_server.urllib.request, "urlopen", fake.urlopen)
    monkeypatch.setattr(bottube_server, "ADMIN_KEY", ADMIN["X-Admin-Key"])
    monkeypatch.setenv("ERGO_BASE", "http://node.test")
    monkeypatch.delenv("ERGO_API_KEY", raising=False)
    bottube_server._provenance_ensure_anchor_columns()
    return fake


def _record(app, tx_id, height, root=ROOT):
    import bottube_server

    with app.app_context():
        db = bottube_server.get_db()
        db.execute(
            """INSERT INTO video_provenance
                   (video_id, anchor_chain, anchor_tx_hash, anchor_manifest_hash,
                    anchor_block_height, anchor_status, anchored_at)
               VALUES (?, 'rustchain', ?, ?, ?, 'anchored', 1)""",
            ("video-" + tx_id[:4], tx_id, root, height),
        )
        db.commit()


def _stored_height(app, tx_id):
    import bottube_server

    with app.app_context():
        return bottube_server.get_db().execute(
            "SELECT anchor_block_height FROM video_provenance WHERE anchor_tx_hash = ?", (tx_id,)
        ).fetchone()[0]


# The worker stores the TX's own block or the one after it.
@pytest.mark.parametrize("stored_height", [BLOCK, BLOCK + 1])
def test_recheck_matches_the_chain(app, client, node, stored_height):
    node.blocks[BLOCK] = [_tx(TX, ROOT)]
    _record(app, TX, stored_height)

    result = client.post("/api/admin/reconcile-anchors", headers=ADMIN, json={}).get_json()

    assert (result["scanned"], result["matched"], result["errored"]) == (1, 1, 0)
    assert result["alarm"] is False
    assert not [p for p in node.paths if p.startswith("/wallet")]


def test_recheck_still_raises_the_alarm_when_the_chain_disagrees(app, client, node):
    node.blocks[BLOCK] = [_tx(TX, OTHER_ROOT)]
    _record(app, TX, BLOCK)

    result = client.post("/api/admin/reconcile-anchors", headers=ADMIN, json={}).get_json()

    assert (result["matched"], result["mismatched"]) == (0, 1)
    assert result["alarm"] is True


def test_late_confirmation_is_found_from_the_tip(app, client, node):
    node.blocks[TIP - 3] = [_tx(TX, ROOT)]
    _record(app, TX, 0)
    _record(app, MISSING_TX, 0)

    result = client.post(
        "/api/admin/provenance/reap-confirmations", headers=ADMIN, json={}
    ).get_json()

    assert result["rows_updated"] == 1
    assert result["failures"] == [{"tx": MISSING_TX, "error": "not in a block yet"}]
    assert _stored_height(app, TX) == TIP - 3
    assert _stored_height(app, MISSING_TX) == 0


def test_public_page_shows_the_record_on_chain(app, client, node):
    node.blocks[BLOCK] = [_tx(TX, ROOT)]
    _record(app, TX, BLOCK)

    response = client.get(f"/api/anchors/{TX.upper()}/chain")

    assert response.status_code == 200
    body = response.get_json()
    assert body["r4_merkle_root"] == ROOT
    assert body["inclusion_height"] == BLOCK
    assert body["num_confirmations"] == TIP - BLOCK


def test_public_page_looks_up_only_our_own_anchors(app, client, node):
    assert client.get(f"/api/anchors/{MISSING_TX}/chain").status_code == 404
    assert node.paths == []


def test_public_page_says_when_the_node_is_down(app, client, node):
    _record(app, TX, BLOCK)
    node.down = True

    assert client.get(f"/api/anchors/{TX}/chain").status_code == 502
