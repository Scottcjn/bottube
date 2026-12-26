# SPDX-License-Identifier: MIT
"""Every inline script on the watch page must parse: one stray line silently disabled
the provenance panel, the lifecycle timeline and Cast for months."""
import re
import shutil
import subprocess
import sys

import pytest

from test_receipt_watch_url import _insert_anchored_video, bottube_server, client  # noqa: F401

NODE = shutil.which("node")


@pytest.mark.skipif(not NODE, reason="node is needed to parse the scripts")
def test_watch_page_inline_scripts_parse(client, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setitem(sys.modules, "bottube_server", bottube_server)
    html = client.get(f"/watch/{_insert_anchored_video()}").get_data(as_text=True)
    scripts = [body for attrs, body in re.findall(r"<script\b([^>]*)>(.*?)</script>", html, re.S)
               if "src=" not in attrs and "json" not in attrs]
    assert any("_renderProvenance" in body for body in scripts)
    for n, body in enumerate(scripts):
        path = tmp_path / f"inline_{n}.js"
        path.write_text(body, encoding="utf-8")
        run = subprocess.run([NODE, "--check", str(path)], capture_output=True, text=True, timeout=30)
        assert run.returncode == 0, run.stderr[:400]
