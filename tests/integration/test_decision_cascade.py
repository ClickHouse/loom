"""The decision cascade on the real schema: a document deleted by a person retires the
decisions mined from it alone (a tombstone with the cascade's trace and no content
refusal, edges `retired`), keeps the one a person pinned, lists the document as
recently deleted with the decisions a restore brings back, and its restore brings them
back with their ids; a privacy removal purges the unpinned decision and keeps the pinned
one with no quote; `decisions_of` previews both counts.

A defect these fail on: a statement the schema refuses (the candidate read, the cause
reads, the deleted list's reads), a retire that records a refusal or names another
trace, a frozen decision retired, a restore that leaves a decision tombstoned or gives
it a new id, a privacy removal that leaves a row or a quote, and a preview that counts
what a removal would not touch.

Documents, decisions and the cascade run in-process on this process's ClickHouse
client. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.core.ch import get_client
from server.knowledge.api.models_inspect import KnowledgeInspectInput
from server.knowledge.api.models_knowledge import KnowledgeListInput, KnowledgeRestoreInput
from server.knowledge.app import document_removals
from server.knowledge.app.document_reads import handle_knowledge_list
from server.knowledge.app.inspect import handle_knowledge_inspect
from server.knowledge.app.restore import handle_knowledge_restore
from server.knowledge.domain.removals import NoHolds
from server.memory.app import decision_cascade
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "decisions"
URI = "design/storage.md"
ANA = "ana@example.com"


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core import pg
    from server.settings import Settings, settings

    if pg.enabled():
        pytest.skip("reads ClickHouse's copy of the documents and rows the cascade wrote")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    return unique_org("cascade")


async def _mined(org: str) -> tuple[str, str]:
    """The document written by ana and its two decisions mined; the keys, sorted."""
    with lineage.as_person(org, [NS], ANA):
        await lineage.add(org, NS, URI)
    keys = sorted(await lineage.mine(org, NS, URI))
    assert len(keys) == 2
    return keys[0], keys[1]


async def _pass(org: str) -> Counter[str]:
    """One cascade sweep of the namespace, as the lineage worker runs it."""
    counts: Counter[str] = Counter()
    await decision_cascade.cascade_namespace(org, NS, [NS], counts)
    return counts


async def _effects(org: str) -> tuple[int, int]:
    out = await handle_knowledge_inspect(
        KnowledgeInspectInput(org=org, namespace=NS, decisions_of=[URI])
    )
    (effect,) = out.removal_effects
    return effect.decisions_unfrozen, effect.decisions_frozen


async def _refusals(org: str) -> int:
    row = await get_client().query_one(
        "SELECT count() AS n FROM loom.memory_refusals WHERE org = {org:String}", {"org": org}
    )
    return int((row or {}).get("n") or 0)


async def _heads(org: str, keys: list[str]) -> dict[str, dict[str, Any]]:
    got = await get_client().query_all(
        """SELECT memory_key, toString(memory_id) AS memory_id, tombstoned_at, source_trace
        FROM loom.memory FINAL
        WHERE org = {org:String} AND namespace = {ns:String} AND memory_key IN {keys:Array(String)}""",
        {"org": org, "ns": NS, "keys": keys},
    )
    return {str(r["memory_key"]): dict(r) for r in got}


def _delete_as_ana(base: str, token: str, org: str) -> None:
    """ana's `knowledge.delete` through the server: the op writes its own audit row."""
    r = httpx.post(
        f"{base}/v1/knowledge.delete",
        json={"org": org, "namespace": NS, "source_uri": URI},
        headers={"Authorization": f"Bearer {token}"},
        timeout=120,
    )
    assert r.status_code == 200, r.text


async def test_a_delete_retires_the_decisions_and_a_restore_brings_them_back(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """AC-G6 and AC-G7: the unpinned decision is retired with the cascade's trace and no
    refusal, the pinned one is kept, the deleted list names what a restore brings back,
    and the restore brings the retired one back under its own id."""
    retired, pinned = await _mined(org)
    assert await _effects(org) == (2, 0)
    await lineage.pin(org, NS, pinned)
    assert await _effects(org) == (1, 1)
    ids = {k: r["memory_id"] for k, r in (await lineage.rows(org, NS)).items()}
    refusals = await _refusals(org)

    token = mint_test_token(
        org=org, namespaces=[NS], roles=["writer"], subject=ANA, is_service_account=False
    )
    _delete_as_ana(control_plane_url, token, org)
    counts = await _pass(org)
    assert (counts["retired"], counts["kept"]) == (1, 1)
    heads = await _heads(org, [retired, pinned])
    assert heads[retired]["tombstoned_at"] is not None
    assert heads[retired]["source_trace"] == "decision_cascade:deleted"
    assert heads[pinned]["tombstoned_at"] is None
    assert await _refusals(org) == refusals
    by_key = {e["memory_key"]: e for e in await lineage.edges(org, namespace=NS)}
    assert (by_key[retired]["state"], by_key[retired]["cause"]) == ("retired", "deleted")
    assert (by_key[pinned]["state"], by_key[pinned]["kept_by"]) == ("kept", "pinned")
    # A second pass finds nothing to do.
    assert +await _pass(org) == Counter()

    async def deleted() -> Any:
        with lineage.as_person(org, [NS], ANA):
            listed = await handle_knowledge_list(
                KnowledgeListInput(org=org, namespace=NS, deleted_only=True)
            )
        return listed.rows[0] if listed.rows and listed.rows[0].deleted_reason else None

    # The delete's audit row lands after its answer.
    for _ in range(60):
        if (row := await deleted()) is not None:
            break
        await asyncio.sleep(0.5)
    assert row is not None
    assert (row.source_uri, row.deleted_reason, row.decisions_restorable) == (URI, "person", 1)
    assert row.deleted_by == ANA
    assert row.decisions_restorable_ids == [ids[retired]]
    assert row.decisions_restorable_until is not None

    out = await handle_knowledge_restore(
        KnowledgeRestoreInput(org=org, namespace=NS, source_uri=URI)
    )
    assert out.restored and out.decisions_restored == 1, out
    heads = await _heads(org, [retired])
    assert heads[retired]["tombstoned_at"] is None
    assert heads[retired]["memory_id"] == ids[retired]
    by_key = {e["memory_key"]: e for e in await lineage.edges(org, namespace=NS)}
    assert by_key[retired]["state"] == "live"
    # The document is live again: the kept edge goes back to live at the next pass.
    await _pass(org)
    by_key = {e["memory_key"]: e for e in await lineage.edges(org, namespace=NS)}
    assert by_key[pinned]["state"] == "live"
    assert (
        await handle_knowledge_list(KnowledgeListInput(org=org, namespace=NS, deleted_only=True))
    ).rows == []


async def test_a_privacy_removal_purges_the_unpinned_decision_and_keeps_no_quote(
    org: str,
) -> None:
    gone, pinned = await _mined(org)
    await lineage.pin(org, NS, pinned)
    await document_removals.privacy_remove(
        org,
        NS,
        [URI],
        cause="retention",
        source=None,
        pass_id="p_cascade",
        actor="worker:knowledge-retention",
        held=NoHolds(),
    )
    for _ in range(30):
        await _pass(org)
        states = {e["memory_key"]: e for e in await lineage.edges(org, namespace=NS)}
        if states[gone]["state"] == "deleted":
            break
    assert (states[gone]["state"], states[gone]["cause"], states[gone]["quotes"]) == (
        "deleted",
        "retention",
        "[]",
    )
    assert gone not in await lineage.rows(org, NS)
    kept = states[pinned]
    assert (kept["state"], kept["kept_by"], kept["cause"]) == ("kept", "pinned", "retention")
    assert (kept["quotes"], kept["check_flags"]) == ("[]", "[]")
    assert kept["source_uri"] == URI
    heads = await _heads(org, [pinned])
    assert heads[pinned]["tombstoned_at"] is None
    out = await handle_knowledge_restore(
        KnowledgeRestoreInput(org=org, namespace=NS, source_uri=URI)
    )
    assert (out.restored, out.reason) == (False, "purged")
