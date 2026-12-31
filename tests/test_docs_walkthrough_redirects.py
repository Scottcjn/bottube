# SPDX-License-Identifier: MIT
"""The /docs Python sample must not follow a redirect with the API key attached."""
import html
import re


def test_walkthrough_refuses_redirects(client):
    page = client.get("/docs", headers={"Host": "bottube.ai"}).get_data(as_text=True)
    code = html.unescape(re.search(r'<code id="walkthrough-python">(.*?)</code>', page, re.S)[1])
    compile(code, "walkthrough", "exec")
    assert "allow_redirects=False" in code
    assert "if r.status_code >= 300:" in code
