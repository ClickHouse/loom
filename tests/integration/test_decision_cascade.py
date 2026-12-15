"""The decision cascade on the real schema, under either memory authority: a document
deleted by a person retires the decisions mined from it alone (a tombstone with the
cascade's trace and no content refusal, edges `retired`), keeps the one a person pinned,
lists the document as recently deleted with the decisions a restore brings back, and its
restore brings them back with their ids; a privacy removal purges the unpinned decision
and keeps the pinned one with no quote; `decisions_of` previews both counts. A
document an older build deletes and restores (its own tombstone and row) retires and
revives them; a move retires them as `moved`; a decision a person restores while its
document is gone is kept; a restore past the window answers `expired`, and one whose key
another writer took answers `replaced`. A key mined again from a second document follows
that document, and a privacy removal of the first keeps a pinned row with the second's
edge untouched.

A defect these fail on: a statement the schema refuses (the candidate read, the cause
reads, the deleted list's reads), a retire that records a refusal or names another
trace, a frozen decision retired, a restore that leaves a decision tombstoned or gives
it a new id, a privacy removal that leaves a row or a quote, a preview that counts what
a removal would not touch, a keep that empties the quotes of a live document, and a key
selected again once settled.

Documents, decisions and the cascade run in-process on this process's stores. The
cascade reads ClickHouse's copy of the rows and documents, so under the Postgres
authority each pass first waits until the copy holds every committed revision. Skips
without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import pg
from server.core.ch import get_client
from server.knowledge.api.models_inspect import KnowledgeInspectInput
from server.knowledge.api.models_knowledge import KnowledgeListInput, KnowledgeRestoreInput
from server.knowledge.app import document_removals, document_state
from server.knowledge.app.document_reads import handle_knowledge_list
from server.knowledge.app.inspect import handle_knowledge_inspect
from server.knowledge.app.restore import handle_knowledge_restore
from server.knowledge.domain.removals import NoHolds
from server.memory.app import decision_cascade
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import memory_rows_by_identity_keys
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "decisions"
URI = "design/storage.md"
ANA = "ana@example.com"
PAGE_OUTCOME = "Readers fetch one page of rows at a time."
RETRY_OUTCOME = "Writes retry three times with backoff."


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.settings import Settings, settings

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


async def _pass(org: str, ns: str = NS, doc_namespaces: tuple[str, ...] = (NS,)) -> Counter[str]:
    """One cascade sweep of the namespace, as the lineage worker runs it, once ClickHouse
    holds every revision the authority committed."""
    await lineage.projected(org, ns)
    counts: Counter[str] = Counter()
    await decision_cascade.cascade_namespace(org, ns, list(doc_namespaces), counts)
    return counts


async def _effects(org: str) -> tuple[int, int]:
    out = await handle_knowledge_inspect(
        KnowledgeInspectInput(org=org, namespace=NS, decisions_of=[URI])
    )
    (effect,) = out.removal_effects
    return effect.decisions_unfrozen, effect.decisions_frozen


async def _refusals(org: str) -> int:
    """The org's content refusals, where the authority keeps them."""
    if pg.enabled():
        import asyncpg

        conn = await asyncpg.connect(os.environ["LOOM_PG_DSN"])
        try:
            n = await conn.fetchval("SELECT count(*) FROM loom.memory_refusals WHERE org = $1", org)
        finally:
            await conn.close()
        return int(n or 0)
    row = await get_client().query_one(
        "SELECT count() AS n FROM loom.memory_refusals WHERE org = {org:String}", {"org": org}
    )
    return int((row or {}).get("n") or 0)


async def _heads(org: str, keys: list[str], ns: str = NS) -> dict[str, dict[str, Any]]:
    """key -> the extractor's head of each key as the authority holds it, a tombstone
    included."""
    idents = [(org, ns, EXTRACTOR_AGENT, "-", "-", k) for k in keys]
    found = await memory_rows_by_identity_keys(idents, sequential=True, include_tombstoned=True)
    return {
        row.memory_key: {
            "memory_id": str(row.memory_id),
            "tombstoned_at": row.tombstoned_at,
            "source_trace": row.source_trace or "",
        }
        for row in found.values()
    }


def _by_key(edges: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for e in edges:
        out.setdefault(e["memory_key"], []).append(e)
    return out


def _as_ana(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    """ana's call through the server: the op writes its own audit row."""
    r = httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=120
    )
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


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
    _as_ana(
        control_plane_url,
        token,
        "knowledge.delete",
        {"org": org, "namespace": NS, "source_uri": URI},
    )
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


async def _older_build_writes(org: str, *, deleted: bool) -> None:
    """The document's tombstone, or its row live again, as a build without the cascade
    writes it: one version over the head it read, with no audit row."""
    from server.knowledge.store import documents
    from tests.unit.document_admission import admitting

    doc = await documents.get_one(org, NS, URI, include_superseded=True)
    assert doc is not None
    gone_at = datetime.now(UTC).replace(tzinfo=None, microsecond=0) if deleted else None
    row = documents.build_document_row(
        doc, version=documents.version_past(doc.version), superseded_at=gone_at
    )
    await documents.insert_one(row, admission=admitting(row), over=doc.version)


async def test_a_document_an_older_build_deletes_and_restores_retires_and_revives(
    org: str,
) -> None:
    """AC-G8 and the revive (R3): the cascade reads the tombstone whichever build wrote
    it (cause `deleted`, no audit row naming the address), and a restore an older build
    writes, which brings no decision back itself, revives them at the next pass."""
    first, second = await _mined(org)
    ids = {k: r["memory_id"] for k, r in (await lineage.rows(org, NS)).items()}
    await _older_build_writes(org, deleted=True)
    assert (await _pass(org))["retired"] == 2
    edges = _by_key(await lineage.edges(org, namespace=NS))
    assert {(e["state"], e["cause"]) for k in (first, second) for e in edges[k]} == {
        ("retired", "deleted")
    }
    await _older_build_writes(org, deleted=False)
    assert (await _pass(org))["restored"] == 2
    heads = await _heads(org, [first, second])
    assert {k: (h["tombstoned_at"], h["memory_id"]) for k, h in heads.items()} == {
        first: (None, ids[first]),
        second: (None, ids[second]),
    }
    edges = _by_key(await lineage.edges(org, namespace=NS))
    assert {e["state"] for k in (first, second) for e in edges[k]} == {"live"}
    assert +await _pass(org) == Counter()


async def test_a_decision_a_person_restores_while_its_document_is_gone_is_kept(
    org: str,
) -> None:
    """AC-G35: the person's restore stands. Fails when the next pass retires the row
    again, or when a later pass selects the kept key."""
    from server.memory.api.models_crud import MemoryRestoreInput
    from server.memory.app.restore import handle_memory_restore

    restored, _other = await _mined(org)
    await lineage.delete(org, NS, URI)
    assert (await _pass(org))["retired"] == 2
    with lineage.as_person(org, [NS], ANA):
        out = await handle_memory_restore(
            MemoryRestoreInput(
                org=org,
                namespace=NS,
                agent=EXTRACTOR_AGENT,
                user_id="-",
                session_id="-",
                memory_key=restored,
            )
        )
    assert out.restored, out
    assert (await _pass(org))["kept"] == 1
    (edge,) = _by_key(await lineage.edges(org, namespace=NS))[restored]
    assert (edge["state"], edge["kept_by"], edge["cause"]) == ("kept", "restored", "deleted")
    for _ in range(2):
        assert +await _pass(org) == Counter()
    assert (await _heads(org, [restored]))[restored]["tombstoned_at"] is None


async def test_a_move_retires_the_decisions_as_moved_and_keeps_a_pinned_one(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """AC-G34: a move out of the namespace leaves every read there. Fails when the
    retire's cause is not `moved` (the move's own row is written where the document
    went) or when the pinned decision is retired."""
    retired, pinned = await _mined(org)
    await lineage.pin(org, NS, pinned)
    token = mint_test_token(
        org=org,
        namespaces=[NS, "elsewhere"],
        roles=["writer"],
        subject=ANA,
        is_service_account=False,
    )
    since = datetime.now(UTC) - timedelta(minutes=1)
    move = {"org": org, "namespace": NS, "to_namespace": "elsewhere", "source_uris": [URI]}
    assert _as_ana(control_plane_url, token, "knowledge.move", move)["results"][0]["moved"]
    # The move's audit row lands after its answer; the cause is read from it.
    for _ in range(60):
        if URI in await document_state.removal_events(org, NS, [URI], since):
            break
        await asyncio.sleep(0.5)
    counts = await _pass(org)
    assert (counts["retired"], counts["kept"]) == (1, 1)
    edges = _by_key(await lineage.edges(org, namespace=NS))
    assert [(e["state"], e["cause"]) for e in edges[retired]] == [("retired", "moved")]
    assert [(e["state"], e["kept_by"]) for e in edges[pinned]] == [("kept", "pinned")]


async def test_a_restore_past_the_window_and_one_another_writer_took_bring_nothing_back(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision another agent recorded under the key while the document was gone
    answers `replaced` and its extractor row stays tombstoned (served once, R3r); the
    other answers `expired` once its tombstone is older than 14 days."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app import restore as memory_restore
    from server.memory.app.decision import handle_decision_record

    await lineage.add(org, NS, URI)
    keys = {}
    for section, outcome in (("Page reads", PAGE_OUTCOME), ("Retries", RETRY_OUTCOME)):
        citation = f"knowledge:{NS}/{URI}#{section}"
        keys[section] = await lineage.record_as_extractor(org, NS, citation, section, outcome)
        await lineage.record_mined(org, NS, keys[section], NS, URI, section, outcome)
    taken, aged = keys["Page reads"], keys["Retries"]
    await lineage.delete(org, NS, URI)
    assert (await _pass(org))["retired"] == 2
    out = await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=NS,
            agent="planner",
            category="design:fake",
            scenario="Page reads",
            reasoning="The planner decided it again.",
            outcome=PAGE_OUTCOME,
            confidence=0.9,
        )
    )
    assert out.memory_key == taken

    class _Later(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime.now(tz) + timedelta(days=15)

    # memory.restore reads the tombstone's age with this clock; only the aged key's.
    real = memory_restore.handle_memory_restore

    async def restore(input: Any) -> Any:
        if input.memory_key == aged:
            monkeypatch.setattr(memory_restore, "datetime", _Later)
        try:
            return await real(input)
        finally:
            monkeypatch.setattr(memory_restore, "datetime", datetime)

    monkeypatch.setattr(memory_restore, "handle_memory_restore", restore)
    out = await handle_knowledge_restore(
        KnowledgeRestoreInput(org=org, namespace=NS, source_uri=URI)
    )
    assert out.restored and out.decisions_restored == 0, out
    assert (out.decisions_not_restored.replaced, out.decisions_not_restored.expired) == (1, 1)
    heads = await _heads(org, [taken, aged])
    assert heads[taken]["tombstoned_at"] is not None and heads[aged]["tombstoned_at"] is not None
    # The document is live again and the row retired 0 days ago: R3r leaves it.
    assert (await _pass(org))["restored"] == 0
    assert (await _heads(org, [taken]))[taken]["tombstoned_at"] is not None


async def test_a_key_mined_again_from_another_document_follows_it_and_a_privacy_removal_of_the_first_keeps_a_pinned_row(
    org: str,
) -> None:
    """K mined from A (m1), retired with A, mined again from B (m2). Two passes select
    nothing for A's gone document. A privacy removal of A purges the unpinned key though
    B is live, and keeps the pinned m2 with its own edge at B untouched (live, quotes
    kept) and A's edge `kept` without its quotes; the next pass selects nothing."""
    first, pinned = await _mined(org)
    await lineage.delete(org, NS, URI)
    assert (await _pass(org))["retired"] == 2
    other = "design/storage-copy.md"
    await lineage.add(org, NS, other)
    assert sorted(await lineage.mine(org, NS, other)) == [first, pinned]
    rows = await lineage.rows(org, NS)
    edges = _by_key(await lineage.edges(org, namespace=NS))
    for key in (first, pinned):
        by_uri = {e["source_uri"]: e for e in edges[key]}
        assert (
            by_uri[other]["state"] == "live"
            and by_uri[other]["memory_id"] == rows[key]["memory_id"]
        )
        assert (
            by_uri[URI]["state"] == "retired" and by_uri[URI]["memory_id"] != rows[key]["memory_id"]
        )
    for _ in range(2):
        assert +await _pass(org) == Counter()
    await lineage.pin(org, NS, pinned)
    await document_removals.privacy_remove(
        org,
        NS,
        [URI],
        cause="retention",
        source=None,
        pass_id="p_remined",
        actor="worker:knowledge-retention",
        held=NoHolds(),
    )
    for _ in range(30):
        await _pass(org)
        edges = _by_key(await lineage.edges(org, namespace=NS))
        if all(e["state"] == "deleted" for e in edges.get(first, [])):
            break
    assert first not in await lineage.rows(org, NS)
    by_uri = {e["source_uri"]: e for e in edges[pinned]}
    assert (by_uri[other]["state"], by_uri[other]["cause"]) == ("live", "")
    assert by_uri[other]["quotes"] != "[]"
    kept = by_uri[URI]
    assert (kept["state"], kept["kept_by"], kept["cause"], kept["quotes"]) == (
        "kept",
        "pinned",
        "retention",
        "[]",
    )
    assert (await _heads(org, [pinned]))[pinned]["tombstoned_at"] is None
    assert +await _pass(org) == Counter()
