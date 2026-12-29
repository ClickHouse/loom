"""What a native source's sync recorded as mined, taken by the mining worker on the test's
own ClickHouse in this process: a Drive source's document synced, and its sync state
holding the revision a build that mined in its sync pass recorded for it (`mined`), the
first mining pass records that revision as mined, mines nothing and clears the map from
the state; the next pass takes nothing again."""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.fixtures.mining_sources import mine, mining_rows
from tests.integration import _in_process
from tests.integration._resources import seed_namespaces, unique_org
from tests.integration._sources import ATTESTED, NAME, seed_source
from tests.integration.test_knowledge_sources import _drive

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "designs"


async def _detail(org: str, name: str) -> tuple[str, dict[str, Any]]:
    """The source's stored sync state: its value and its detail."""
    from server.knowledge.domain.sources import json_object
    from server.knowledge.store import sources as source_store

    src = await source_store.get_source(org, NS, name)
    assert src is not None
    states = await source_store.read_states(org, NS, {name: src.source_id}, maps=True)
    state = states.get(name) or {}
    return str(state.get("state_value", "")), json_object(state.get("detail", ""))


async def test_a_native_sources_mined_revisions_are_taken_once(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a document whose revision the source's sync state records as mined is
    mined again, its row is not recorded as mined at that revision, the map outlives the
    first pass, or a later pass takes it again."""
    from server.clients import gdrive
    from server.core.secrets_at_rest import seal
    from server.knowledge.app.source_sync import run_sync
    from server.knowledge.domain import mining
    from server.knowledge.store import documents
    from server.knowledge.store import sources as source_store

    org = unique_org("mine-moved")
    seed_namespaces(ch_client, [{"org": org, "namespace": NS, "owner_email": "o@example.com"}])
    key = '{"type": "service_account", "client_email": "a@b", "private_key": "k"}'
    seed_source(
        ch_client,
        org,
        NS,
        NAME,
        credential=seal("knowledge_sources.credential", key),
        kind_options=ATTESTED,
    )
    file_id = f"1{uuid.uuid4().hex}"
    uri = f"https://docs.example.com/document/d/{file_id}/edit"

    async def _token(account: Any) -> str:
        return "tok"

    client = _drive(file_id, f"Join order {file_id[:8]}")
    monkeypatch.setattr(gdrive, "access_token", _token)
    monkeypatch.setattr(gdrive, "get_client", lambda: client)
    try:
        async with _in_process.stores():
            synced = await run_sync(org=org, namespace=NS, only=NAME)
            assert (synced.changed, synced.failed) == (1, 0), synced.errors
            [head] = await documents.mining_heads(org, NS, [uri])
            revision = mining.mined_revision(head)
            src = await source_store.get_source(org, NS, NAME)
            assert src is not None and mining.served_mines(src)
            value, detail = await _detail(org, NAME)
            # As a build that mined in its sync pass recorded the document.
            await source_store.write_state(
                org,
                NS,
                NAME,
                source_id=src.source_id,
                state_value=value,
                detail={**detail, "mined": {uri: revision}},
            )
            first = await mine(org)
            assert (first.mined, first.failed, first.errors) == (0, 0, [])
            assert mining_rows(ch_client, org) == {uri: ("mined", "", "document")}
            rows = ch_client.query(
                "SELECT revision, mined_revision FROM loom.decision_mining FINAL "
                "WHERE org = {org:String}",
                parameters={"org": org},
            ).result_rows
            assert rows == [(revision, revision)]
            _value, after = await _detail(org, NAME)
            assert "mined" not in after
            assert {k: v for k, v in after.items() if k != "mined"} == {
                k: v for k, v in detail.items() if k != "mined"
            }
            again = await mine(org)
            assert (again.discovered, again.mined) == (0, 0)
            assert mining_rows(ch_client, org) == {uri: ("mined", "", "document")}
    finally:
        await client.aclose()
