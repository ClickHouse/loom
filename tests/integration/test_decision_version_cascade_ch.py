"""A privacy removal of one source of a mined decision on the real schema, judged version
by version: the version the removed document alone stated is purged and the version said
before it is current again (its record active, the row stating it, the ordinal above the
purged version's revision, a document resting on the purged version reading `revised`),
the memory version that served the purged one is redacted, and no text of the removed
document stays in a record, a memory version or an edge; while the purge waits for the
mutation tables, the row and a record read about any time already answer the version
left; a version a person pinned stays,
its record marked `source_gone` and its removed edge kept with no quote; a decision whose
every source was removed for privacy and that no person stood behind is purged whole; a
locked key does not hold the removal back; the owner an issue's assignee gave a pinned
decision leaves with the issue, by name, person key and tag, and stays when only the chat
that restated it goes; and a purged version between two leaves no world-time gap.

Documents, mining, the removal and the cascade run in-process with the fleet gates open;
under the Postgres authority the cascade reads ClickHouse's copy once it holds every
revision committed. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

import pytest

from server.core.datetimes import as_aware_utc, utc_now
from server.knowledge.domain.discussion import Participant
from server.memory.domain.decision_people import read_people
from server.memory.domain.decision_schema import OWNER_TAG
from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration import _speakers
from tests.integration import _versions as v
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = v.NS
FIVE_WORDS = "five times"  # what design/b.md alone says
ASSIGNEE = "Dana Smith"  # the issue's assignee, who comments in it
EXPORT_OUTCOME = "We retry the export three times with backoff."
# Each person's verified email, by the name the issue or the chat shows.
EMAILS = {"Ben": "ben@example.com", ASSIGNEE: "dana@example.com", "Ana Ruiz": "ana@example.com"}


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected, the fake model chosen on
    purpose, the cascade on and every live server past the lineage marks."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    from server.knowledge.app import item_links_write

    async def opened() -> bool:
        return True

    monkeypatch.setattr(settings, "decision_cascade_enabled", True)
    v.open_gates(monkeypatch)
    # The writes of this process run as a fleet that runs the link writers does, so a
    # purge erases the decision's lineage links.
    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    return unique_org("dvcascade")


@pytest.fixture
def model(org: str, monkeypatch: pytest.MonkeyPatch) -> v.Model:
    return v.scripted(monkeypatch)


def _days_ago(n: int) -> datetime:
    return utc_now().replace(microsecond=0) - timedelta(days=n)


async def _changed(org: str, namespace: str = NS) -> tuple[str, str]:
    """The retries decision stated by design/a.md, then changed by design/b.md a second
    later: v1 and the current v2, each with its one source."""
    key = v.key()
    await v.mine(org, namespace, "design/a.md", v.doc(v.THREE))
    v1 = v.active(await v.records_of(org, namespace, key))
    await asyncio.sleep(1.1)
    report = await v.mine(org, namespace, "design/b.md", v.doc(v.FIVE))
    assert v.action(report, key) == "version", report.records
    return v1, v.active(await v.records_of(org, namespace, key))


async def _cascade(org: str, done: Any, namespace: str = NS) -> Counter[str]:
    """Cascade passes over the namespace, as the lineage worker runs them, until `done()`
    holds; the counts of every pass."""
    from server.memory.app import decision_cascade

    counts: Counter[str] = Counter()
    for _ in range(20):
        await lineage.projected(org, namespace)
        await decision_cascade.cascade_namespace(org, namespace, [namespace], counts)
        await v.edges_settled(org)
        if await done():
            return counts
    pytest.fail(f"the cascade did not settle: {dict(counts)}")


async def _residue(org: str, namespace: str, key: str, words: str) -> dict[str, int]:
    """Rows of the decision that still hold `words`: its records, its memory versions and
    its edges."""
    from server.core.ch import get_client

    params = {"org": org, "ns": namespace, "key": key, "w": words}
    where = "org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
    out: dict[str, int] = {}
    for table, column in (
        ("memory_records", "record_json"),
        ("memory_record_versions", "record_json"),
        ("memory_versions", "value"),
        ("decision_sources", "quotes"),
    ):
        row = await get_client().query_one(
            f"SELECT count() AS n FROM loom.{table} FINAL WHERE {where}"
            f" AND position({column}, {{w:String}}) > 0",
            params,
        )
        out[table] = int((row or {}).get("n") or 0)
    return out


async def _naming(org: str, namespace: str, key: str, words: Sequence[str]) -> dict[str, int]:
    """Rows of the decision's records that hold any of `words`, every row the tables still
    hold read and not only the latest: its records, their history and their field rows."""
    from server.core.ch import get_client

    params = {"org": org, "ns": namespace, "key": key, "w": list(words)}
    scope = "org = {org:String} AND namespace = {ns:String}"
    of_key = f"{scope} AND memory_key = {{key:String}}"
    out: dict[str, int] = {}
    for table, column, where in (
        ("memory_records", "record_json", of_key),
        ("memory_record_versions", "record_json", of_key),
        (
            "memory_record_fields",
            "value_string",
            f"{scope} AND record_id IN (SELECT record_id FROM loom.memory_records WHERE {of_key})",
        ),
    ):
        row = await get_client().query_one(
            f"SELECT count() AS n FROM loom.{table} WHERE {where}"
            f" AND multiSearchAny({column}, {{w:Array(String)}})",
            params,
        )
        out[table] = int((row or {}).get("n") or 0)
    return out


async def _issue_restated(org: str, namespace: str, model: v.Model) -> tuple[str, str, str]:
    """The export decision mined from an issue thread whose head assigns ASSIGNEE, who
    comments in it, then restated by a chat thread: (key, issue address, chat address)."""
    model.fields = {
        "scenario": "Export retries",
        "outcome": "retry the export three times with backoff",
        "evidence": [EXPORT_OUTCOME],
        "reasons": [],
    }
    body = f"{EXPORT_OUTCOME} A fourth failure pages the on-call."
    comments = [(ASSIGNEE, "Three retries is right for now.")]
    issue = await _speakers.assigned_issue(org, namespace, body, comments, EMAILS)
    report = await lineage.extract(org, namespace, issue)
    (key,) = [r.memory_key for r in report.records if r.action == "written"]
    said = [("Ana Ruiz", EXPORT_OUTCOME), ("Ben", "Three is enough for the export.")]
    people = [
        Participant(name, EMAILS[name], f"U{n}", email_verified=True)
        for n, (name, _words) in enumerate(said)
    ]
    chat = await _speakers.thread(
        _speakers.source(org, namespace, "chat", "slack"), "Export retries", said, people
    )
    report = await lineage.extract(org, namespace, chat)
    assert v.action(report, key) == "restated", report.records
    await v.edges_settled(org)
    return key, issue, chat


async def _redacted(org: str, memory_id: str, version: int) -> bool:
    from server.core.ch import get_client

    row = await get_client().query_one(
        "SELECT redacted_at FROM loom.memory_versions FINAL WHERE org = {org:String}"
        " AND memory_id = {id:UUID} AND version = {v:UInt64}",
        {"org": org, "id": memory_id, "v": version},
    )
    return bool(row) and row["redacted_at"] is not None


async def test_a_privacy_removal_of_the_source_of_the_current_version_purges_it_alone(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the removal deletes the whole decision, keeps the version the removed
    document alone stated, leaves the row stating it or its memory version unredacted,
    lowers the ordinal to a revision the purged version held, leaves a document confirmed
    against the purged version reading anything but `revised`, or leaves any of the
    removed document's words in a record, a memory version or an edge."""
    key = v.key()
    v1, v2 = await _changed(org)
    served = await v.head(org, NS, key)
    before = await v.ordinal(org, NS, key)
    v.links_open(monkeypatch, org)
    await v.rest_on(org, NS, key)
    assert await v.link_state(org, NS) == "live"
    await lineage.privacy_remove(org, NS, "design/b.md")

    async def purged() -> bool:
        return v2 not in await v.records_of(org, NS, key)

    counts = await _cascade(org, purged)
    assert counts["versions_purged"] == 1 and counts["deleted"] == 0
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v1 and list(recs) == [v1]
    assert await v.ordinal(org, NS, key) > before
    head = await v.head(org, NS, key)
    assert head.value == v.statement(recs[v1]) and str(head.memory_id) == str(served.memory_id)
    assert await _redacted(org, str(served.memory_id), int(served.version))
    assert list(await v.edges_of(org, NS, key)) == ["design/a.md"]
    assert await _residue(org, NS, key, FIVE_WORDS) == {
        "memory_records": 0,
        "memory_record_versions": 0,
        "memory_versions": 0,
        "decision_sources": 0,
    }
    assert await v.link_state(org, NS) == "revised"
    # Settled: a further pass finds nothing to do.
    again = await _cascade(org, purged)
    assert again["versions_purged"] == 0 and again["deleted"] == 0


async def test_a_version_whose_purge_waits_answers_no_time_meanwhile(
    org: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a version whose purge waits for the mutation tables still answers
    `memory.record.query` about a time inside its interval, or the row still states it:
    the record holding the removed document's text stays until the purge runs, so the
    version left must answer every time the purged one did meanwhile."""
    from server.memory.app import decision_purge

    key = v.key()
    v1, v2 = await _changed(org)
    await lineage.privacy_remove(org, NS, "design/b.md")
    caught_up = decision_purge.mutations_behind

    async def behind() -> bool:
        return True

    monkeypatch.setattr(decision_purge, "mutations_behind", behind)

    async def moved() -> bool:
        return v.active(await v.records_of(org, NS, key)) == v1

    counts = await _cascade(org, moved)
    assert counts["purge_deferred"] >= 1 and counts["versions_purged"] == 0, dict(counts)
    recs = await v.records_of(org, NS, key)
    assert recs[v2]["state"] == "superseded"
    v2_start = as_aware_utc(recs[v2]["valid_at"] or recs[v2]["created_at"])
    for at in (v2_start, v2_start + timedelta(seconds=1), None):
        assert (await v.as_of(org, NS, key, at)).record_id == v1, at
    assert (await v.head(org, NS, key)).value == v.statement(recs[v1])

    monkeypatch.setattr(decision_purge, "mutations_behind", caught_up)

    async def purged() -> bool:
        return v2 not in await v.records_of(org, NS, key)

    counts = await _cascade(org, purged)
    assert counts["versions_purged"] == 1, dict(counts)
    assert (await v.as_of(org, NS, key, None)).record_id == v1
    assert await _residue(org, NS, key, FIVE_WORDS) == {
        "memory_records": 0,
        "memory_record_versions": 0,
        "memory_versions": 0,
        "decision_sources": 0,
    }


async def test_a_pinned_version_stays_without_its_removed_source(org: str) -> None:
    """Fails when the version a person pinned is purged once the document that alone
    stated it is removed for privacy, or when its record is not marked `source_gone` or
    its removed edge keeps a quote."""
    key = v.key()
    _v1, v2 = await _changed(org)
    await lineage.pin(org, NS, key)
    await lineage.privacy_remove(org, NS, "design/b.md")

    async def kept() -> bool:
        edge = (await v.edges_of(org, NS, key)).get("design/b.md")
        return edge is not None and edge["state"] == "kept"

    await _cascade(org, kept)
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v2 and recs[v2]["record"].get("source_gone") is True
    edge = (await v.edges_of(org, NS, key))["design/b.md"]
    assert (edge["kept_by"], edge["cause"], edge["quotes"], edge["speaker"]) == (
        "pinned",
        "retention",
        "[]",
        "",
    )
    assert (await v.head(org, NS, key)).tombstoned_at is None


async def test_every_source_removed_and_nothing_pinned_purges_the_decision(org: str) -> None:
    """Fails when a decision whose every source was removed for privacy, and that no
    person stood behind, keeps its row or a record."""
    key = v.key()
    await _changed(org)
    await lineage.privacy_remove(org, NS, "design/a.md")
    await lineage.privacy_remove(org, NS, "design/b.md")

    async def gone() -> bool:
        return (
            key not in await lineage.rows(org, NS)
            and not await v.records_of(org, NS, key)
            and await v.edges_of(org, NS, key) == {}
        )

    counts = await _cascade(org, gone)
    assert counts["deleted"] == 1 and counts["versions_purged"] == 0


@pytest.mark.parametrize("mode", ["read_only", "no_delete"])
async def test_a_locked_key_does_not_hold_the_removal_back(
    org: str, mode: Literal["read_only", "no_delete"]
) -> None:
    """Fails when a person's lock on the decision keeps the version the removed document
    alone stated: a `read_only` lock, which refuses the row's move to the version left,
    leaves the decision to the whole purge; a `no_delete` lock lets the row move, so the
    purged version alone goes and the lock stays."""
    from server.memory.api.models_lock import MemoryLockInput
    from server.memory.app.lock import handle_memory_lock

    key = v.key()
    v1, v2 = await _changed(org)
    with lineage.as_person(org, [NS], lineage.ANA):
        out = await handle_memory_lock(
            MemoryLockInput(
                org=org,
                namespace=NS,
                agent=EXTRACTOR_AGENT,
                memory_key=key,
                mode=mode,
                reason="the retries policy under review",
            )
        )
    assert out.locked, out
    await lineage.privacy_remove(org, NS, "design/b.md")

    async def removed() -> bool:
        return v2 not in await v.records_of(org, NS, key) and "design/b.md" not in (
            await v.edges_of(org, NS, key)
        )

    counts = await _cascade(org, removed)
    if mode == "read_only":
        assert counts["deleted"] == 1, dict(counts)
        assert key not in await lineage.rows(org, NS)
        assert not await v.records_of(org, NS, key)
        return
    assert counts["versions_purged"] == 1 and counts["deleted"] == 0, dict(counts)
    recs = await v.records_of(org, NS, key)
    assert list(recs) == [v1]
    head = await v.head(org, NS, key)
    assert head.value == v.statement(recs[v1]) and head.lock_mode == mode


async def test_an_issue_s_assignee_leaves_a_pinned_decision_with_the_issue(
    org: str, model: v.Model, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a privacy removal of the issue a pinned decision was mined from leaves
    the owner its assignee gave it (basis `field`) by name, person key or owner tag in
    any of the decision's record rows or on its row, or takes the decision's text; or
    when a removal of the chat that only restated it takes the text or the owner."""
    from server.memory.app import person_identity

    async def opened() -> bool:
        return True

    # Every live server keys a participant by their verified email.
    monkeypatch.setattr(person_identity, "identities_open", opened)
    for removed in ("issue", "chat"):
        ns = f"export-{removed}"
        key, issue, chat = await _issue_restated(org, ns, model)
        rid = v.active(await v.records_of(org, ns, key))
        owner = read_people(
            (await v.records_of(org, ns, key))[rid]["record"], writer_agent=EXTRACTOR_AGENT
        )
        assert (owner.owner_basis, owner.owner and owner.owner.name) == ("field", ASSIGNEE)
        keys = owner.owner.keys if owner.owner else ()
        assert keys, owner
        head = await v.head(org, ns, key)
        assert {f"{OWNER_TAG}{k}" for k in keys} <= set(head.tags), head.tags
        if removed == "issue":
            await lineage.pin(org, ns, key)
        gone = issue if removed == "issue" else chat
        await lineage.privacy_remove(org, ns, gone)

        async def settled(ns: str = ns, key: str = key, gone: str = gone) -> bool:
            return gone not in await v.edges_of(org, ns, key)

        await _cascade(org, settled, ns)
        recs = await v.records_of(org, ns, key)
        assert v.active(recs) == rid
        after = await v.head(org, ns, key)
        assert after.value == head.value and after.tombstoned_at is None
        people = read_people(recs[rid]["record"], writer_agent=EXTRACTOR_AGENT)
        if removed == "chat":
            assert people.owner == owner.owner and people.owner_basis == "field", people
            assert {f"{OWNER_TAG}{k}" for k in keys} <= set(after.tags), after.tags
            continue
        assert people.owner is None and people.owner_basis is None, people
        assert not [t for t in after.tags if t.startswith(OWNER_TAG)], after.tags
        assert await _naming(org, ns, key, [ASSIGNEE, *keys]) == {
            "memory_records": 0,
            "memory_record_versions": 0,
            "memory_record_fields": 0,
        }


async def test_a_purged_version_between_two_leaves_no_gap(org: str) -> None:
    """Fails when purging a version held between two others leaves the earlier one closed
    at the purged one's start, or `memory.record.query` about a time inside the purged
    interval answers no record or the latest one."""
    key = v.key()
    t1, t2, t3 = _days_ago(3), _days_ago(2), _days_ago(1)
    citation = f"knowledge:{NS}/design/first.md#{v.SECTION}"
    # The document stays: a version whose document is gone would be retired with it.
    await v.add(org, NS, "design/first.md", v.doc(v.THREE), at=t1)
    seeded = await lineage.record_as_extractor(org, NS, citation, v.SECTION, v.THREE, valid_at=t1)
    assert seeded == key
    await lineage.record_mined(org, NS, key, NS, "design/first.md", v.SECTION, v.THREE)
    v1 = v.active(await v.records_of(org, NS, key))
    await v.mine(org, NS, "design/third.md", v.doc(v.SEVEN), at=t3)
    v3 = v.active(await v.records_of(org, NS, key))
    report = await v.mine(org, NS, "design/second.md", v.doc(v.FIVE), at=t2)
    assert v.action(report, key) == "history", report.records
    (v2,) = [rid for rid in await v.records_of(org, NS, key) if rid not in (v1, v3)]
    await lineage.privacy_remove(org, NS, "design/second.md")

    async def purged() -> bool:
        return v2 not in await v.records_of(org, NS, key)

    await _cascade(org, purged)
    recs = await v.records_of(org, NS, key)
    assert v.active(recs) == v3
    assert as_aware_utc(recs[v1]["valid_to"]) == as_aware_utc(t3)
    assert (await v.as_of(org, NS, key, t2 + timedelta(hours=12))).record_id == v1
    assert (await v.head(org, NS, key)).value == v.statement(recs[v3])
