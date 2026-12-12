"""The hidden-text part of the extractor contract: the reference extractor
declares `hidden_text`, the server reads the declaration (true only when it says
`true`), and the reasons a block can carry are the ones the contract page lists."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx
import pytest

from loom_extractor import hidden, service
from server.core.paths import REPO_ROOT
from server.knowledge.app import extractors

TOKEN = "t" * 24


async def test_the_reference_extractor_declares_hidden_text_and_the_server_reads_it() -> None:
    app = service.create_app(service.Config(token=TOKEN))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
        r = await c.get("/v1/capabilities", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.json()["hidden_text"] is True and r.json()["contract_version"] == 1
    assert extractors._capabilities(r.content).hidden_text is True


@pytest.mark.parametrize(
    ("declared", "read"), [(True, True), (False, False), ("true", False), (1, False), (None, False)]
)
def test_hidden_text_reads_true_only_when_declared_true(declared: Any, read: bool) -> None:
    body: dict[str, Any] = {
        "contract_version": 1,
        "extractor": {"name": "x"},
        "max_bytes": 1,
        "formats": [],
    }
    assert extractors._capabilities(json.dumps(body).encode()).hidden_text is False
    body["hidden_text"] = declared
    assert extractors._capabilities(json.dumps(body).encode()).hidden_text is read


def test_the_reasons_are_those_the_contract_page_lists() -> None:
    page = (REPO_ROOT / "docs/reference/extractor-contract.md").read_text()
    (row,) = [
        line
        for line in page.splitlines()
        if line.startswith("| `blocks[].attrs.hidden_text.reason`")
    ]
    listed = set(re.findall(r"`([a-z_]+)`", row.split("|")[3]))
    assert listed == hidden.REASONS
