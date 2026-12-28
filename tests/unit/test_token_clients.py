"""The client setups a new token comes with (`server/identity/app/token_clients.py`).
The dashboard builds the same setups in frontend/src/lib/clients.ts; both are checked
against one fixture, this test for the server and clients.test.ts for the dashboard."""

from __future__ import annotations

import json
from pathlib import Path

from server.identity.app import token_clients

FIXTURE = Path(__file__).resolve().parents[2] / "frontend/src/lib/clientSetups.fixture.json"


def test_the_mint_builds_the_setups_the_dashboard_prints() -> None:
    for case in json.loads(FIXTURE.read_text()):
        assert set(case["setups"]) == set(token_clients.MCP_CLIENTS)
        for client, want in case["setups"].items():
            got = token_clients.client_config(client, case["mcp_url"], "T")
            assert {k: got[k] for k in want} == want, (case["mcp_url"], client)


def test_a_url_that_names_a_toolset_keeps_it_in_every_setup() -> None:
    """Fails when a coding client's setup trades the toolset a URL names for `coding`, or
    adds a second one beside it."""
    cases = json.loads(FIXTURE.read_text())
    named = [case["mcp_url"] for case in cases if "?toolset=" in case["mcp_url"]]
    assert named == ["http://x/mcp?toolset=context", "http://x/mcp?toolset=coding+context"]
    for url in named:
        for client in token_clients.MCP_CLIENTS:
            text = json.dumps(token_clients.client_config(client, url, "T"))
            assert text.count("toolset=") == text.count(url) > 0, (url, client)


def test_explicit_schema_profile_survives_a_coding_setup() -> None:
    url = "https://loom.example/mcp?schema_profile=standard"
    assert token_clients.coding_client_url(url) == url + "&toolset=coding"
    named = url + "&toolset=coding+context"
    assert token_clients.coding_client_url(named) == named
