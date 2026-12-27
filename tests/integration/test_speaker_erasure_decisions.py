"""A person erasure's judgement and writes over a decision's versions, on the real schema
(`server.memory.app.speaker_decisions`, `server.memory.app.decision_purge`,
`server.memory.store.decision_purge`).

A decision whose current version quotes the person is judged `quoting` and purged. One an
earlier version of which quotes them, seeded once as a version that was current and once
as a history-only one, is judged `scrub_only`: the version's record is emptied and marked
`scrubbed` in the version reader, its quotes and memory version go, `memory.history`
serves no text of it, the current version stays as written, and a rerun rewrites no
record; one restating the current text leaves the memory versions the current one holds.
A pending proposal that quotes them is deleted. A decision no version quotes or names is
judged untouched. A decision whose stored records name the person as owner, in a
superseded record too, is found by its people fields and loses their keys from every
record, field row and people tag, keeping the name, or goes whole when asked to delete
the decisions naming them; so do another writer's tombstoned record and a writer's
records older than the history a read serves. The census counts what each case holds
before its writes and nothing after them.

Handlers run in-process; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.ch import get_client
from server.erasure.domain import speaker_match as sm
from server.memory.app import decision_purge as purge_app
from server.memory.app import speaker_decisions as sd
from server.memory.app.decision_versions_read import versions
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_verdicts import Judged, Kept
from server.memory.domain.decision_versions import VersionRead
from server.memory.domain.lineage import EXTRACTOR_AGENT, MemoryKey, Quote
from server.memory.store import decision_purge, decision_sources
from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "planning"
URI = "zoom://acme/meetings/weekly"
CITATION = f"knowledge:{NS}/{URI}"
SAID = "Ana: we ship the export on friday after the review"
OTHER = "The export ships once the review signs off"
ERASED = {URI: sm.quote_runs([SAID])}
PERSON = sm.HashedPerson("o", frozenset(), frozenset(), frozenset())
PKEYS = ("pk-ana",)


@pytest.fixture
async def org() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    return unique_org("speakerdec")


async def _decided(org: str, *outcomes: str) -> MemoryKey:
    """A decision of the extractor re-decided once per outcome: each a record version, the
    last active and current, each written with a memory version; its key."""
    scenario = f"When the export ships {uuid.uuid4().hex[:6]}"
    keys = {await lineage.record_as_extractor(org, NS, CITATION, scenario, o) for o in outcomes}
    (key,) = keys
    return (NS, EXTRACTOR_AGENT, "-", "-", key)


async def _read(org: str, key: MemoryKey) -> list[VersionRead]:
    return (await versions(org, NS, [key[4]], with_proposals=True)).get(key, [])


async def _cite(org: str, key: MemoryKey, record_ids: tuple[str, ...], text: str) -> None:
    """The key's edge from `URI` supporting `record_ids`, with one quote of `text`."""
    from server.memory.app import decision_lineage
    from server.memory.store import memory_rows_by_identity_keys

    ident = (org, *key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    fresh = decision_lineage.fresh_edge(
        org,
        row,
        doc_namespace=NS,
        source_uri=URI,
        section="",
        doc_revision=1,
        doc_metadata={},
        quotes=[Quote(text, None, "", None, None, None, "")],
        check_flags=(),
    )
    await decision_sources.write_edges([replace(fresh, record_ids=record_ids)])


async def _active_record(org: str, key: MemoryKey) -> dict[str, Any]:
    """The key's active record, as stored."""
    stored = await get_client().query_one(
        "SELECT record_json FROM loom.memory_records FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND schema_name = {schema:String}"
        " AND memory_key = {key:String} AND status = 'active'",
        {"org": org, "ns": NS, "schema": SCHEMA_NAME, "key": key[4]},
    )
    assert stored is not None
    record: dict[str, Any] = json.loads(stored["record_json"])
    return record


async def _closed(
    org: str, key: MemoryKey, record: Mapping[str, Any], *, agent: str = EXTRACTOR_AGENT
) -> str:
    """A superseded record of the key by `agent`, said two days ago, with no memory
    version; its id."""
    from server.memory.api.models_records import MemoryRecordWriteInput, RecordFieldInput
    from server.memory.app import records as record_app

    fields = {n: RecordFieldInput(value=v) for n, v in record.items() if v not in (None, "")}
    said = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=2)
    return await record_app.write_closed_record(
        MemoryRecordWriteInput(
            org=org,
            namespace=NS,
            schema_name=SCHEMA_NAME,
            memory_key=key[4],
            agent=agent,
            fields=fields,
            valid_at=said,
        )
    )


async def _history_only(org: str, key: MemoryKey, outcome: str) -> str:
    """A superseded record of the extractor's key said two days ago, with no memory
    version."""
    return await _closed(org, key, await _active_record(org, key) | {"outcome": outcome})


def _ref(*keys: str) -> str:
    """A people field naming Ana Ruiz by `keys`, as `decision_people.to_record` stores it."""
    return json.dumps({"group": "", "keys": list(keys), "name": "Ana Ruiz"})


async def _named_as_owner(org: str, key: MemoryKey) -> None:
    """Every record version of the key names the person as owner, by PKEYS and another
    key, and its live row carries their owner tag, as the decision's writer stores them."""
    from server.memory.app import records as record_app
    from server.memory.store import lifecycle

    owned = {"owner": "Ana Ruiz", "owner_ref": _ref(*PKEYS, "pk-ben")}
    for v in await _read(org, key):
        stored = await get_client().query_one(
            "SELECT record_json FROM loom.memory_records FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND record_id = {rid:UUID}",
            {"org": org, "ns": NS, "rid": v.version_id},
        )
        assert stored is not None
        record = json.loads(stored["record_json"]) | owned
        changed = {v.version_id: record_app.RecordChange(record)}
        assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key[4], changed) == 1
    row = await get_client().query_one(
        "SELECT toString(memory_id) AS id, tags FROM loom.memory FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND memory_key = {key:String}",
        {"org": org, "ns": NS, "key": key[4]},
    )
    assert row is not None
    tags = [*row["tags"], f"decision:owner:{PKEYS[0]}"]
    assert await lifecycle.write_versions_by_ids(
        org, [row["id"]], lambda _r: {"tags": tags}, namespace=NS
    )


async def _found(org: str, key: MemoryKey) -> sd.FoundDecision:
    (found,) = [
        f
        for f in await sd.find_decisions(
            org, NS, ERASED, person_labels={}, person_turn_ids={}, needles=PERSON.needles
        )
        if f.key == key
    ]
    return found


async def _judged(org: str, key: MemoryKey, quoted: frozenset[str]) -> Judged:
    judged = await sd.judge_keys(
        org,
        [key],
        sd.quoted_in({key: quoted}),
        person_keys=PKEYS,
        needles=PERSON.needles,
    )
    return judged[key]


async def _keep(org: str, kept: Kept) -> None:
    """A kept decision's writes, in the step's order."""
    assert await sd.restamp_kept(org, kept.key, kept.scrub, person_keys=PKEYS) == 0
    assert await sd.scrub_versions(org, kept.key, kept.scrub, redacted_by="erasure") == 0
    await sd.delete_proposals(org, kept.key, kept.proposals)
    if kept.clear:
        await purge_app.clear_people(org, kept.key, PKEYS)


async def _history_text(org: str, key: MemoryKey) -> str:
    from server.memory.api.models_temporal import MemoryHistoryInput
    from server.memory.app.curation import handle_memory_history

    out = await handle_memory_history(
        MemoryHistoryInput(org=org, namespace=NS, agent=EXTRACTOR_AGENT, memory_key=key[4])
    )
    return json.dumps([r.model_dump(mode="json") for r in out.rows])


async def test_a_decision_whose_current_version_quotes_the_person_is_purged(org: str) -> None:
    """Fails when a decision quoting the person in its current version is judged anything
    but `quoting`, or its purge leaves a row the census counts."""
    key = await _decided(org, OTHER, SAID)
    current = next(v for v in await _read(org, key) if v.current)
    await _cite(org, key, (current.version_id,), SAID)
    found = await _found(org, key)
    assert found.quoting and found.quoted == frozenset({current.version_id})
    assert (await _judged(org, key, found.quoted)).judgement == "quoting"
    assert await sd.residue(org, [key])
    assert await sd.purge(org, [key], erasure_id=uuid.uuid4().hex) == []
    assert await sd.residue(org, [key]) == {}


@pytest.mark.parametrize("seeded", ["was_current", "history_only"])
async def test_an_earlier_version_that_quotes_the_person_is_scrubbed_and_the_decision_kept(
    org: str, seeded: str
) -> None:
    """Fails when a decision only an earlier version of which quotes the person is judged
    anything but `scrub_only`, when its scrub leaves the version's text in a record, an edge
    quote or a memory version, when the version reader stops listing it or does not mark it
    `scrubbed`, when `memory.history` serves its text, when the current version changes, or
    when the census misses what the version holds before the scrub or counts after it."""
    if seeded == "was_current":
        key = await _decided(org, SAID, OTHER)
        earlier = next(v for v in await _read(org, key) if not v.current).version_id
    else:
        key = await _decided(org, OTHER)
        earlier = await _history_only(org, key, SAID)
    await _cite(org, key, (earlier,), SAID)
    found = await _found(org, key)
    assert not found.quoting and found.quoted == frozenset({earlier})
    judged = await _judged(org, key, found.quoted)
    assert judged.judgement == "scrub_only" and not judged.purged(include_naming=True)
    assert set(judged.scrub) == {earlier}
    held = judged.scrub[earlier]
    assert bool(held) == (seeded == "was_current")
    kept = Kept(key, judged.scrub)
    # Every stored row of the version counts, an unmerged lower one too.
    before = await sd.kept_residue(org, NS, [kept], person_keys=PKEYS)
    assert before["decision_scrub:loom.memory_records"] >= 1
    assert before["decision_scrub:loom.decision_sources"] == 1
    assert ("decision_scrub:loom.memory_versions" in before) == bool(held)

    await _keep(org, kept)
    after = {v.version_id: v for v in await _read(org, key)}
    assert after[earlier].scrubbed and not any(after[earlier].texts.values())
    (current,) = [v for v in after.values() if v.current]
    assert current.texts["outcome"] == OTHER and not current.scrubbed
    assert SAID not in await _history_text(org, key)
    assert await sd.kept_residue(org, NS, [kept], person_keys=PKEYS) == {}
    # A rerun rewrites no record: the scrub settled it, and it holds no key of the person.
    settled = await decision_purge.records_holding(
        org, NS, key[4], PKEYS, [earlier], after=sd._FIRST_RECORD, limit=5
    )
    assert settled == []
    # Judged again, the kept decision stays kept.
    assert (await _judged(org, key, frozenset({earlier}))).judgement == "scrub_only"


async def test_an_earlier_version_restating_the_current_text_leaves_the_live_head(
    org: str,
) -> None:
    """Fails when the scrub of an earlier version that quotes the person takes a memory
    version the current version also holds, the live head among them: its redaction is
    refused, and the census would count it after every run."""
    key = await _decided(org, SAID, OTHER, SAID)
    read = await _read(org, key)
    (current,) = [v for v in read if v.current]
    earlier = next(v for v in read if not v.current and v.texts["outcome"] == SAID)
    assert set(earlier.memory_versions) & set(current.memory_versions)  # one text
    await _cite(org, key, (earlier.version_id,), SAID)
    found = await _found(org, key)
    assert found.quoted == frozenset({earlier.version_id})
    judged = await _judged(org, key, found.quoted)
    assert judged.judgement == "scrub_only"
    assert not set(judged.scrub[earlier.version_id]) & set(current.memory_versions)
    kept = Kept(key, judged.scrub)
    assert await sd.kept_residue(org, NS, [kept], person_keys=PKEYS)

    await _keep(org, kept)
    assert await sd.kept_residue(org, NS, [kept], person_keys=PKEYS) == {}
    after = {v.version_id: v for v in await _read(org, key)}
    assert after[earlier.version_id].scrubbed
    assert after[current.version_id].texts["outcome"] == SAID
    assert not after[current.version_id].scrubbed


async def test_a_pending_proposal_that_quotes_the_person_is_deleted(org: str) -> None:
    """Fails when a pending proposal quoting the person is not judged for deletion, when
    the decision is purged for it, or when the deleted proposal still counts."""
    key = await _decided(org, OTHER)
    await _cite(org, key, (), OTHER)  # the current version's edge, which finds it
    proposal = uuid.uuid4().hex
    await get_client().insert(
        "loom.decision_proposals",
        [
            {
                "org": org,
                "namespace": NS,
                "agent": EXTRACTOR_AGENT,
                "user_id": "-",
                "session_id": "-",
                "memory_key": key[4],
                "proposal_id": proposal,
                "record_json": json.dumps({"outcome": SAID}),
                "said_at": datetime.now(UTC),
                "doc_namespace": NS,
                "source_uri": URI,
                "doc_user_id": "",
                "quotes": json.dumps([{"text": SAID}]),
                "state": "pending",
            }
        ],
    )
    found = await _found(org, key)
    judged = await _judged(org, key, found.quoted)
    assert judged.judgement == "scrub_only" and judged.proposals == (proposal,)
    kept = Kept(key, proposals=judged.proposals)
    assert await sd.kept_residue(org, NS, [kept], person_keys=PKEYS) == {
        "decision_scrub:loom.decision_proposals": 1
    }
    await _keep(org, kept)
    assert await sd.kept_residue(org, NS, [kept], person_keys=PKEYS) == {}
    assert [v.proposal for v in await _read(org, key)] == [False]


async def test_a_decision_no_version_quotes_or_names_is_untouched(org: str) -> None:
    key = await _decided(org, OTHER, "The export ships on the first of the month")
    await _cite(org, key, (), OTHER)
    found = await sd.find_decisions(
        org, NS, ERASED, person_labels={}, person_turn_ids={}, needles=PERSON.needles
    )
    assert [f for f in found if f.key == key] == []
    assert (await _judged(org, key, frozenset())).judgement == ""


async def test_the_person_leaves_the_people_fields_of_a_kept_decision(org: str) -> None:
    """Fails when a decision whose active and superseded records name the person as owner
    is not found by their keys, when a record, a field row or the row's tags keep one of
    them after the clear, when the name goes with them, or when the census misses them
    before the clear or counts after it."""
    from server.memory.app.decision_people_read import naming

    key = await _decided(org, OTHER)
    await _history_only(org, key, "The export ships in the spring")
    await _named_as_owner(org, key)

    assert NS in await sd.decision_namespaces(org)
    pages = [p async for p in sd.holding_pages(org, NS, PKEYS, limit=sd.HOLDING_PAGE)]
    assert pages == [[key]]
    judged = await _judged(org, key, frozenset())
    assert (judged.judgement, judged.by_field, judged.clear) == ("naming", True, True)
    kept = Kept(key, clear=True)
    before = await sd.kept_residue(org, NS, [kept], person_keys=PKEYS)
    assert {t for t in before} >= {
        "decision_people:loom.memory",
        "decision_people:loom.memory_records",
        "decision_people:loom.memory_record_versions",
        "decision_people:loom.memory_record_fields",
    }

    await _keep(org, kept)
    assert await sd.kept_residue(org, NS, [kept], person_keys=PKEYS) == {}
    assert await naming(org, [NS], list(PKEYS), limit=5) == []
    assert [p async for p in sd.holding_pages(org, NS, PKEYS, limit=5)] == []
    for v in await _read(org, key):
        assert v.people.owner is not None
        assert (v.people.owner.name, v.people.owner.keys) == ("Ana Ruiz", ("pk-ben",))
    # Another key of the ref still finds the decision, paged by (key, writer) after `after`.
    assert await decision_purge.keys_holding(org, NS, ["pk-ben"], after=None, limit=1) == [key]
    assert await decision_purge.keys_holding(org, NS, ["pk-ben"], after=key, limit=1) == []


async def test_a_decision_naming_the_person_only_as_owner_goes_whole_when_asked(org: str) -> None:
    """Fails when a decision that names the person only as its owner is judged anything
    but `naming`, is purged without `include_naming_decisions` or kept with it, or when its
    purge leaves a record, a field row or a tag holding one of their keys, so the people
    read still answers it."""
    from server.memory.app.decision_people_read import naming

    key = await _decided(org, OTHER)
    await _cite(org, key, (), OTHER)
    await _named_as_owner(org, key)
    judged = await _judged(org, key, frozenset())
    assert (judged.judgement, judged.by_field) == ("naming", True)
    assert judged.purged(include_naming=True) and not judged.purged(include_naming=False)
    assert await decision_purge.people_left(org, NS, [key[4]], PKEYS)

    assert await sd.purge(org, [key], erasure_id=uuid.uuid4().hex) == []
    assert await sd.residue(org, [key]) == {}
    assert await decision_purge.people_left(org, NS, [key[4]], PKEYS) == {}
    assert await naming(org, [NS], list(PKEYS), limit=5) == []
    assert [p async for p in sd.holding_pages(org, NS, PKEYS, limit=5)] == []


async def test_the_clear_reaches_every_writers_records_past_the_history_a_read_serves(
    org: str,
) -> None:
    """Another writer at the decision's key holds a tombstoned record naming the person as
    decision maker, and a third holds the history a read serves (its newest
    KIND_RECORD_HISTORY_PER_WRITER records) over an older record naming them as owner.
    Fails when the people read or the clear misses either record, when a record loses its
    status, the name or another key with the person's, or when the census misses them
    before the clear or counts after it."""
    from server.memory.app import records as record_app
    from server.memory.store.records import KIND_RECORD_HISTORY_PER_WRITER

    key = await _decided(org, OTHER)
    record = await _active_record(org, key)
    made = record | {"decision_maker": "Ana Ruiz", "decision_maker_ref": _ref(*PKEYS)}
    tombstoned = await _closed(org, key, made, agent="reviewer")
    change = {tombstoned: record_app.RecordChange(made, status="tombstoned")}
    assert await record_app.restamp_records(org, NS, SCHEMA_NAME, key[4], change) == 1
    owned = record | {"owner": "Ana Ruiz", "owner_ref": _ref(*PKEYS, "pk-ben")}
    oldest = await _closed(org, key, owned, agent="planner")
    for week in range(KIND_RECORD_HISTORY_PER_WRITER):
        later = record | {"outcome": f"The export ships in week {week}"}
        await _closed(org, key, later, agent="planner")

    pages = [p async for p in sd.holding_pages(org, NS, PKEYS, limit=sd.HOLDING_PAGE)]
    # One decision per writer whose records hold the person's keys, each its own.
    [held] = pages
    assert [(k[1], k[4]) for k in held] == [("planner", key[4]), ("reviewer", key[4])]
    found = held[0]
    judged = await _judged(org, found, frozenset())
    assert (judged.judgement, judged.by_field, judged.clear) == ("naming", True, True)
    before = await decision_purge.people_left(org, NS, [key[4]], PKEYS)
    assert before.keys() >= {
        "loom.memory_records",
        "loom.memory_record_versions",
        "loom.memory_record_fields",
    }

    await _keep(org, Kept(found, clear=True))
    assert await decision_purge.people_left(org, NS, [key[4]], PKEYS) == {}
    assert await decision_purge.keys_holding(org, NS, list(PKEYS), after=None, limit=5) == []
    stored = {
        str(r["rid"]): r
        for r in await get_client().query_all(
            "SELECT toString(record_id) AS rid, toString(status) AS state, record_json"
            " FROM loom.memory_records FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND record_id IN {rids:Array(UUID)}",
            {"org": org, "ns": NS, "rids": [tombstoned, oldest]},
        )
    }
    maker = json.loads(json.loads(stored[tombstoned]["record_json"])["decision_maker_ref"])
    owner = json.loads(json.loads(stored[oldest]["record_json"])["owner_ref"])
    assert (stored[tombstoned]["state"], maker["name"], maker["keys"]) == (
        "tombstoned",
        "Ana Ruiz",
        [],
    )
    assert (stored[oldest]["state"], owner["name"], owner["keys"]) == (
        "superseded",
        "Ana Ruiz",
        ["pk-ben"],
    )
