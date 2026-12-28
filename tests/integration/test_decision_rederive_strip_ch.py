# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The strip of a version a privacy removal took the author of while another source still
supports it, on the real schema. Its record keeps its id and category, its texts written
`absent`; the memory row moves to an empty revision read as a decision `rederiving`, with
no text, by key, by id and as a precedent. An owner an issue's assignee gave the decision
leaves with the issue, by name and by tag, while the chat restating it states it again. A
removal of a source that only restated the version queues nothing and keeps its text.
Mining defers a candidate placed onto the decision while it waits, with no placement call,
and places it once the version is stated again. A change retired while a stripped version
stands is not found by its words once that version is current. Only the strip writes a
required field empty: a rewrite that does is refused, and the restated version passes the
record check.

Documents, mining, the removal, the cascade and the worker run in-process with the fleet
gates open, the model scripted for the re-derivation. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from fastapi import HTTPException

from server.memory.domain.decision_people import read_people
from server.memory.domain.decision_schema import OWNER_TAG, SCHEMA_NAME
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.store import decision_rederivations as store
from tests.integration import _lineage as lineage
from tests.integration import _rederive as rx
from tests.integration import _reviews as rv
from tests.integration import _versions as v
from tests.integration.test_decision_rederive_ch import model, org  # noqa: F401 — fixtures
from tests.integration.test_decision_version_cascade_ch import ASSIGNEE, _issue_restated

pytestmark = pytest.mark.asyncio

NS = v.NS
TEXTS = ("scenario", "reasoning", "outcome")


async def _states(org: str, namespace: str, record_id: str) -> dict[str, str]:
    """field -> the state of the record's field row."""
    from server.core.ch import get_client

    rows = await get_client().query_all(
        "SELECT field_name, toString(value_state) AS state FROM loom.memory_record_fields FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND record_id = {rid:UUID}",
        {"org": org, "ns": namespace, "schema": SCHEMA_NAME, "rid": record_id},
    )
    return {str(r["field_name"]): str(r["state"]) for r in rows}


async def _get(org: str, namespace: str, key: str) -> Any:
    """`memory.get` of the decision as a writer of the namespace."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app.handlers import handle_memory_get

    with rv.person(org, namespace):
        return await handle_memory_get(
            MemoryGetInput(org=org, namespace=namespace, agent=EXTRACTOR_AGENT, memory_key=key)
        )


async def _precedents(org: str, namespace: str, key: str) -> list[Any]:
    """The decision as `decision.precedents` answers a search for v2's words."""
    from server.memory.api.models_decision import DecisionPrecedentsInput
    from server.memory.app.decision import handle_decision_precedents

    with rv.person(org, namespace):
        out = await handle_decision_precedents(
            DecisionPrecedentsInput(org=org, namespace=namespace, query=v.FIVE, top_k=25)
        )
    return [p for p in out.precedents if p.memory_key == key]


async def test_the_strip_empties_the_texts_and_serves_the_decision_as_being_restated(
    org: str, model: rx.Restating
) -> None:
    """Fails when the strip writes a text field other than `absent` or drops the record's
    category, when the row keeps a text or is served by key, by id or as a precedent with
    any text, as v1, or not `rederiving`; or when the restated version fails the record
    check or leaves a text field `absent`."""
    key = v.key()
    v1, v2 = await rx.stated_twice(org, NS)
    (found,) = await _precedents(org, NS, key)
    assert rx.FIVE_WORDS in found.outcome and not found.rederiving
    await rx.removed(org, NS)
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v2 and recs[v2]["record"]["category"]
    fields = await _states(org, NS, v2)
    assert {f: fields[f] for f in TEXTS} == dict.fromkeys(TEXTS, "absent"), fields
    assert fields["category"] == "value"
    head = await v.head(org, NS, key)
    assert (head.value, head.memory_type) == ("", "decision")
    got = await _get(org, NS, key)
    assert (got.value, got.rederiving, got.memory_type) == ("", True, "decision")
    assert str(got.memory_id) == str(head.memory_id)
    seen = await rv.by_id(org, NS, str(head.memory_id))
    assert (seen.value, seen.rederiving) == ("", True)
    # The search that found v2 by its words finds no text of it, nor v1's.
    for p in await _precedents(org, NS, key):
        assert (p.scenario, p.outcome, p.rederiving) == ("", "", True), p
    assert v1 in recs  # held for the version left, never served in v2's place

    assert (await rx.run_pass()).done == 1
    fields = await _states(org, NS, v2)
    assert (fields["scenario"], fields["outcome"]) == ("value", "value"), fields
    got = await _get(org, NS, key)
    assert not got.rederiving and got.value == v.statement((await v.records_of(org, NS, key))[v2])
    (found,) = await _precedents(org, NS, key)
    assert (found.outcome, found.rederiving) == (rx.RESTATED, False)


async def _found(org: str, namespace: str, key: str, words: str) -> list[Any]:
    """The hits of the decision when `memory.search` is asked for `words`."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search.handler import handle_memory_search

    with rv.person(org, namespace):
        out = await handle_memory_search(
            MemorySearchInput(org=org, namespace=namespace, agent="*", query=words, top_k=25)
        )
    return [h for h in out.results if h.memory_key == key]


@pytest.mark.parametrize("gone", ["mined again without it", "deleted by its writer"])
async def test_a_retired_change_is_not_found_once_a_stripped_version_is_current(
    org: str, model: rx.Restating, gone: str
) -> None:
    """Fails when a mining run, or the cascade of a removal for no privacy cause, retires
    the current version, and so makes current one a removal stripped, and leaves the retired
    version's words to a search."""
    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, NS, key))
    report = await v.mine(org, NS, "design/a2.md", v.doc(v.THREE))
    assert v.action(report, key) == "restated", report.records
    await asyncio.sleep(1.1)
    report = await v.mine(org, NS, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records

    await lineage.privacy_remove(org, NS, "design/a.md")

    async def judged() -> bool:
        return bool(await rx.rows(org, NS))

    await rx.cascade(org, judged, NS)
    assert any(rx.FIVE_WORDS in h.model_dump_json() for h in await _found(org, NS, key, v.FIVE))

    if gone == "deleted by its writer":
        await lineage.delete(org, NS, "design/b.md")

        async def emptied() -> bool:
            return bool((await v.head(org, NS, key)).value == "")

        await rx.cascade(org, emptied, NS)
    else:
        model.gone = {key}
        await v.mine(org, NS, "design/b.md", v.BACKUPS)
        model.gone = set()
    assert v.active(await v.records_of(org, NS, key)) == v1
    assert (await v.head(org, NS, key)).value == ""
    found = await _found(org, NS, key, v.FIVE)
    assert not any(rx.FIVE_WORDS in h.model_dump_json() for h in found), found


async def test_a_rewrite_that_empties_a_required_field_is_refused(org: str) -> None:
    """Fails when a rewrite of a decision record other than the strip writes its outcome
    empty."""
    from server.memory.app import decisions as svc
    from server.memory.app.decision_current import held_versions
    from server.memory.app.records import RecordChange, restamp_records

    key = v.key()
    await v.mine(org, NS, "design/a.md", v.doc(v.THREE))
    (held,) = await held_versions(org, NS, key)
    record = {**svc.parse_record_json(held.record_json), "outcome": ""}
    with pytest.raises(HTTPException) as refused:
        await restamp_records(org, NS, SCHEMA_NAME, key, {held.record_id: RecordChange(record)})
    assert refused.value.detail["code"] == "MISSING_REQUIRED_FIELD", refused.value.detail
    assert (await v.records_of(org, NS, key))[held.record_id]["record"]["outcome"]


async def test_a_removal_of_a_restating_source_alone_queues_nothing(
    org: str, model: rx.Restating
) -> None:
    """Fails when the removal of a document that only restated v2 strips or queues it."""
    key = v.key()
    _v1, v2 = await rx.stated_twice(org, NS)
    before = await v.head(org, NS, key)
    await lineage.privacy_remove(org, NS, "design/c.md")

    async def dropped() -> bool:
        return "design/c.md" not in await v.edges_of(org, NS, key)

    counts = await rx.cascade(org, dropped, NS)
    assert counts["versions_rederiving"] == 0 and counts["versions_purged"] == 0, dict(counts)
    assert await rx.rows(org, NS) == []
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v2 and rx.FIVE_WORDS in recs[v2]["record"]["outcome"]
    assert (await v.head(org, NS, key)).value == before.value


async def test_a_candidate_placed_onto_a_decision_being_restated_waits_for_it(
    org: str, model: rx.Restating
) -> None:
    """Fails when mining places a candidate onto the decision while its version waits, or
    makes a placement call for it, or does not place it once the version is stated
    again."""
    key = v.key()
    await rx.stated_twice(org, NS)
    await rx.removed(org, NS)
    calls = model.placements
    report = await v.mine(org, NS, "design/d.md", v.doc(v.FIVE))
    assert v.action(report, key) == "deferred", report.records
    assert model.placements == calls
    assert "design/d.md" not in await v.edges_of(org, NS, key)

    assert (await rx.run_pass()).done == 1
    report = await lineage.extract(org, NS, "design/d.md")
    await v.edges_settled(org)
    assert v.action(report, key) != "deferred", report.records
    assert "design/d.md" in await v.edges_of(org, NS, key)


async def test_an_owner_the_removed_issue_gave_leaves_with_it_and_the_chat_states_it_again(
    org: str, model: rx.Restating, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the strip of a decision mined from an issue and restated in a chat
    leaves the owner the issue's assignee gave it (basis `field`) by name or by owner tag,
    or when the chat's words do not state it again with no owner."""
    from server.memory.app import person_identity

    async def opened() -> bool:
        return True

    # Every live server keys a participant by their verified email.
    monkeypatch.setattr(person_identity, "identities_open", opened)
    ns = "export"
    key, issue, chat = await _issue_restated(org, ns, model)
    ident = (ns, EXTRACTOR_AGENT, "-", "-", key)
    recs = await v.records_of(org, ns, key)
    rid = v.active(recs)
    owner = read_people(recs[rid]["record"], writer_agent=EXTRACTOR_AGENT)
    assert (owner.owner_basis, owner.owner and owner.owner.name) == ("field", ASSIGNEE)
    keys = owner.owner.keys if owner.owner else ()
    assert keys and {f"{OWNER_TAG}{k}" for k in keys} <= set((await v.head(org, ns, key)).tags)

    await lineage.privacy_remove(org, ns, issue)

    async def queued() -> bool:
        return bool(await store.of_key(org, ident))

    counts = await rx.cascade(org, queued, ns)
    assert counts["versions_rederiving"] == 1, dict(counts)
    record = (await v.records_of(org, ns, key))[rid]["record"]
    people = read_people(record, writer_agent=EXTRACTOR_AGENT)
    assert people.owner is None and people.owner_basis is None, people
    assert record["category"] and not record["outcome"]
    head = await v.head(org, ns, key)
    assert head.value == "" and not [t for t in head.tags if t.startswith(OWNER_TAG)], head.tags

    assert (await rx.run_pass()).done == 1
    record = (await v.records_of(org, ns, key))[rid]["record"]
    assert (record["outcome"], record["rederived_from"]) == (rx.RESTATED, f"{ns}/{chat}")
    assert read_people(record, writer_agent=EXTRACTOR_AGENT).owner is None
    head = await v.head(org, ns, key)
    assert not [t for t in head.tags if t.startswith(OWNER_TAG)], head.tags
