"""A source's disclosure option (`knowledge.source.update` with `disclosure`): a namespace
admin's change to a mirrored source, sent alone, refused until every live replica reads
the option, journalled before the write when it turns disclosure off and after it when it
allows it again, a refused record of the first refusing the change and one of the second
leaving it stored; a value the source already holds writes nothing, and a change over
controls this build cannot read is refused with nothing written, except `off` over a row
whose own option it reads, which is stored with the row's other controls as they are. A
list or an inspect of the source answers the option its controls store, read for the
mirrored sources alone, and `off` with a note when that read fails or the stored value is
one this build does not write, as a served source's does when its governance read fails; a
list carries the note once, whichever of its sources it is about."""

from __future__ import annotations

import asyncio
import dataclasses
from collections import Counter
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import (
    AuthInsufficientError,
    GovernanceOutboxUnavailable,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import sources as app
from server.knowledge.app.source_controls import stored_controls as read_stored_controls
from server.knowledge.domain.source_controls import DISCLOSURE_MIGRATION, Controls, StoredControls
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS
from server.memory.app.decision_lineage import CascadeTally, SourceTally
from server.observability import degradations
from server.operations.base import Role
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Governed, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture

NAME = "design-decks"
OTHER = "minutes"  # a namespace source beside it
FLEET = ("fleet", str(DISCLOSURE_MIGRATION))


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name=NAME, **kw)


def _send(**kw: Any) -> None:
    asyncio.run(app.handle_knowledge_source_update(_update(**kw)))


async def _read(handler: Any, body: Any) -> tuple[Any, list[str]]:
    """A read handler's answer and the notes it left, under a scope of its own."""
    degradations.begin()
    return await handler(body), degradations.current()


@pytest.fixture
def steps(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """A mirrored source added; the fleet gate, its journal records and its controls'
    writes logged in the order they happen. No decision is mined from it: the reads of the
    decision counts answer none, so a list or an inspect notes only what a case sets up."""
    from server.knowledge.app import source_controls

    asyncio.run(app.handle_knowledge_source_add(_add()))
    src = fake.rows[(ORG, NS, NAME)]
    fake.rows[(ORG, NS, NAME)] = dataclasses.replace(src, access=MIRRORED_ACCESS)
    log: list[tuple[str, str]] = []
    held: list[Controls] = []

    async def stored(src: Any) -> StoredControls:
        return StoredControls(held[-1] if held else Controls(src.source_id), "")

    async def write(src: Any, c: Controls, **_: Any) -> None:
        held.append(c)
        log.append(("write", c.disclosure))

    async def record(change: Any) -> list[str]:
        log.append(("journal", change.effect))
        return []

    async def fleet_at(ch: Any, migration: int) -> bool:
        log.append(("fleet", str(migration)))
        return True

    monkeypatch.setattr(source_controls, "stored_controls", stored)
    monkeypatch.setattr(source_controls, "write_controls", write)
    monkeypatch.setattr(app.governance_journal, "record", record)
    monkeypatch.setattr(app.machines, "fleet_at", fleet_at)
    monkeypatch.setattr(app.ch, "get_client", lambda: None)
    counts = app.decision_lineage
    monkeypatch.setattr(counts, "cascade_by_sources", AsyncMock(return_value={}))
    monkeypatch.setattr(counts, "cascade_by_source", AsyncMock(return_value=CascadeTally()))
    monkeypatch.setattr(counts, "source_decisions", AsyncMock(return_value=SourceTally()))
    return log


# Fails when `off` is stored before its restrictive record, or a widening is recorded
# before the write that makes it.
def test_off_is_journalled_before_its_write_and_allowing_it_after(
    steps: list[tuple[str, str]],
) -> None:
    _send(disclosure="off")
    _send(disclosure="declassify_role")
    assert steps == [
        FLEET,
        ("journal", "restrictive"),
        ("write", "off"),
        FLEET,
        ("write", "declassify_role"),
        ("journal", "widening"),
    ]


# Fails when a refused restrictive record lets `off` be stored, or a refused widening
# record fails the call after disclosure is allowed again, which a retry would find stored
# and never record, or leaves the missing record unsaid.
def test_a_refused_record_refuses_off_and_leaves_allowing_it_stored(
    steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = app.governance_journal.record

    async def refused(change: Any) -> list[str]:
        steps.append(("journal", change.effect))
        raise GovernanceOutboxUnavailable()

    async def allow() -> list[str]:
        await app.handle_knowledge_source_update(_update(disclosure="declassify_role"))
        return degradations.current()

    monkeypatch.setattr(app.governance_journal, "record", refused)
    monkeypatch.setattr(app.governance_journal, "FAILED", Counter())
    with pytest.raises(GovernanceOutboxUnavailable):
        _send(disclosure="off")
    assert steps == [FLEET, ("journal", "restrictive")]
    monkeypatch.setattr(app.governance_journal, "record", stored)
    _send(disclosure="off")
    monkeypatch.setattr(app.governance_journal, "record", refused)
    steps.clear()
    assert asyncio.run(allow()) == ["knowledge.source.update: journal_record_unwritten"]
    assert steps == [FLEET, ("write", "declassify_role"), ("journal", "widening")]
    assert app.governance_journal.FAILED["widening_after_write"] == 1


# Fails when a value the source already holds writes or journals again.
def test_the_value_the_source_holds_writes_nothing(steps: list[tuple[str, str]]) -> None:
    _send(disclosure="declassify_role")
    assert steps == [FLEET]


# Fails when the option is stored while a live replica runs a build that drops it, which
# would turn disclosure back on with that build's next controls write.
def test_before_every_replica_reads_it_nothing_is_written(
    steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def behind(ch: Any, migration: int) -> bool:
        steps.append(("fleet", str(migration)))
        return False

    monkeypatch.setattr(app.machines, "fleet_at", behind)
    with pytest.raises(OverloadedError) as e:
        _send(disclosure="off")
    assert (e.value.extra["reason"], e.value.extra["retry_after_s"]) == ("rollout_incomplete", 30)
    assert steps == [FLEET]


# Fails when the option rides along with another change, or is taken on a namespace
# source, whose items carry no list to disclose past.
def test_it_is_set_alone_and_on_a_mirrored_source(
    fake: _Store, steps: list[tuple[str, str]]
) -> None:
    with pytest.raises(ValidationError) as e:
        _send(disclosure="off", include=["pdf"])
    assert e.value.extra["reason"] == "disclosure_alone"
    src = fake.rows[(ORG, NS, NAME)]
    fake.rows[(ORG, NS, NAME)] = dataclasses.replace(src, access="namespace")
    with pytest.raises(ValidationError) as e:
        _send(disclosure="off")
    assert e.value.extra["field"] == "disclosure"
    assert steps == []


# Fails when a writer who is not the namespace's admin changes who may disclose.
def test_a_writer_is_refused(steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch) -> None:
    async def in_scope(org: str, namespace: str, role: Role = Role.VIEWER) -> bool:
        return role != Role.ADMIN

    monkeypatch.setattr(app.authz, "row_in_scope", in_scope)
    with pytest.raises(AuthInsufficientError):
        _send(disclosure="off")
    assert steps == []


def _stored_row(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """The source's controls as the store answers them, not the fixture's: a row of the
    defaults with `stored` over it, or a read that fails for None. Returns the rows a write
    that carries the stored row inserts."""
    from server.knowledge.app import source_controls
    from server.knowledge.store import source_controls as controls_store

    src = fake.rows[(ORG, NS, NAME)]
    row = controls_store.controls_row(src, Controls(src.source_id), "", actor="ada", version=1)
    inserted: list[dict[str, Any]] = []

    async def read_controls(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        if stored is None:
            raise RuntimeError("store down")
        return {NAME: {**row, **stored}}

    async def insert_controls(rows: Any, **_: Any) -> None:
        inserted.extend(dict(r) for r in rows)

    monkeypatch.setattr(controls_store, "read_controls", read_controls)
    monkeypatch.setattr(controls_store, "insert_controls", insert_controls)
    monkeypatch.setattr(controls_store, "controls_next_version", AsyncMock(return_value=2))
    monkeypatch.setattr(source_controls, "stored_controls", read_stored_controls)
    return inserted


# Fails when a change of the option over controls this build cannot read (a stored option
# it does not write, a read that fails) answers a 500, writes the row, which would replace
# a value this build cannot read, or journals a change it did not make; when a read that
# failed is not answered as one the same call can pass after; or when the refusal names a
# retention save, which a mirrored source refuses.
@pytest.mark.parametrize(
    ("stored", "retryable"),
    [({"disclosure": "everyone"}, None), (None, True)],
    ids=["an option this build does not write", "a read that fails"],
)
def test_a_change_over_controls_this_build_cannot_read_is_refused_with_nothing_written(
    fake: _Store,
    steps: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    stored: dict[str, Any] | None,
    retryable: bool | None,
) -> None:
    inserted = _stored_row(fake, monkeypatch, stored)
    for option in ("off", "declassify_role"):
        with pytest.raises(PreconditionFailedError) as refused:
            _send(disclosure=option)
        detail = refused.value.to_detail()
        assert (detail["reason"], detail.get("retryable")) == ("retention_unreadable", retryable)
        assert "its disclosure option is unchanged" in detail["message"]
        assert "set_retention" not in detail["message"]
    assert steps == [FLEET, FLEET] and inserted == []


# Fails when the fixture of the refusal above refuses a row that decodes: the same change
# over a row this build reads is stored.
def test_a_change_over_a_row_this_build_reads_is_stored(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    _stored_row(fake, monkeypatch, {})
    _send(disclosure="off")
    assert steps == [FLEET, ("journal", "restrictive"), ("write", "off")]


# Fails when `off` over a row whose other control does not decode is refused, which
# leaves an administrator no way to stop disclosure from a source whose reads honour its
# option; when the row it writes drops or decodes a control it carries, or is written
# before its restrictive record; or when a stored `off` writes again.
def test_off_over_a_row_whose_other_control_does_not_decode_is_stored_with_the_row_carried(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    held = {"recording_links": 7, "secret_policy": "later-build", "mining_json": '{"a": 1}'}
    inserted = _stored_row(fake, monkeypatch, held)
    record = app.governance_journal.record

    async def journal(change: Any) -> list[str]:
        assert inserted == []
        return await record(change)

    monkeypatch.setattr(app.governance_journal, "record", journal)
    _send(disclosure="off")
    src = fake.rows[(ORG, NS, NAME)]
    before = controls_store.controls_row(src, Controls(src.source_id), "", actor="ada", version=1)
    [row] = inserted
    stamp = {"updated_by", "updated_at", "version"}
    assert {c: v for c, v in row.items() if c not in stamp} == {
        **{c: v for c, v in before.items() if c not in stamp},
        **held,
        "disclosure": "off",
    }
    assert (row["version"], row["updated_by"]) == (2, app.writer_actor())
    assert steps == [FLEET, ("journal", "restrictive")]
    # The option the row holds then is the one asked for: nothing is written or recorded.
    held["disclosure"] = "off"
    _send(disclosure="off")
    assert len(inserted) == 1 and steps == [FLEET, ("journal", "restrictive"), FLEET]


# Fails when `off` over a row that does not decode reads the controls a second time for
# the row it writes back: the row it carries is the one the change was judged on.
def test_off_over_a_row_that_does_not_decode_reads_the_controls_once(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    inserted = _stored_row(fake, monkeypatch, {"recording_links": 7})
    read = controls_store.read_controls
    reads: list[Any] = []

    async def counted(org: str, namespace: str, names: Any, **kw: Any) -> dict[str, Any]:
        reads.append(names)
        return await read(org, namespace, names, **kw)

    monkeypatch.setattr(controls_store, "read_controls", counted)
    _send(disclosure="off")
    assert reads == [[NAME]]
    assert [(r["disclosure"], r["recording_links"]) for r in inserted] == [("off", 7)]


# Fails when `off` over a controls read that fails is stored on a second read of the same
# call, which never answers the failed read, or when the call sent again once the read
# answers does not turn disclosure off.
def test_off_over_a_read_that_fails_once_is_refused_and_stored_when_sent_again(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    inserted = _stored_row(fake, monkeypatch, {})
    read = controls_store.read_controls
    reads: list[Any] = []

    async def failing_once(org: str, namespace: str, names: Any, **kw: Any) -> dict[str, Any]:
        reads.append(names)
        if len(reads) == 1:
            raise RuntimeError("store down")
        return await read(org, namespace, names, **kw)

    monkeypatch.setattr(controls_store, "read_controls", failing_once)
    with pytest.raises(PreconditionFailedError) as refused:
        _send(disclosure="off")
    detail = refused.value.to_detail()
    assert (detail["reason"], detail.get("retryable")) == ("retention_unreadable", True)
    assert reads == [[NAME]] and steps == [FLEET] and inserted == []
    _send(disclosure="off")
    assert reads == [[NAME], [NAME]]
    assert steps == [FLEET, FLEET, ("journal", "restrictive"), ("write", "off")]


# Fails when allowing disclosure again is written over a row whose other control does not
# decode: only `off` restricts whatever that control holds.
def test_allowing_disclosure_over_a_row_that_does_not_decode_is_refused(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    inserted = _stored_row(fake, monkeypatch, {"recording_links": 7, "disclosure": "off"})
    with pytest.raises(PreconditionFailedError) as refused:
        _send(disclosure="declassify_role")
    detail = refused.value.to_detail()
    assert (detail["reason"], detail.get("retryable")) == ("retention_unreadable", None)
    assert steps == [FLEET] and inserted == []


# Fails when `off` over a row of another source id, left by a removed source of the name,
# is refused or carries that row into the source's own: the source stores no controls, so
# the option is written over the defaults, whatever the other row holds: values this
# build does not read, or ones it reads.
@pytest.mark.parametrize(
    "held",
    [{"recording_links": 7, "disclosure": "everyone"}, {"retention_days": 30}],
    ids=["values this build does not read", "values it reads"],
)
def test_off_over_a_row_of_another_source_id_is_written_over_the_defaults(
    fake: _Store,
    steps: list[tuple[str, str]],
    monkeypatch: pytest.MonkeyPatch,
    held: dict[str, Any],
) -> None:
    from server.knowledge.app import source_controls

    inserted = _stored_row(fake, monkeypatch, {"source_id": "a-removed-source", **held})
    write = source_controls.write_controls  # the fixture's, which logs the option alone
    written: list[Controls] = []

    async def kept(src: Any, c: Controls, **kw: Any) -> None:
        written.append(c)
        await write(src, c, **kw)

    monkeypatch.setattr(source_controls, "write_controls", kept)
    _send(disclosure="off")
    assert steps == [FLEET, ("journal", "restrictive"), ("write", "off")] and inserted == []
    # The defaults of the source's kind with the option: nothing the other row holds.
    source_id = fake.rows[(ORG, NS, NAME)].source_id
    assert written == [Controls(source_id, retention_scope="discussions", disclosure="off")]


# Fails when a read of a mirrored source answers the field's default for an option its
# controls store as `off` (a mirrored source has no governance view to fill the field
# from), when the read names a source that is not mirrored, or when an inspect, which can
# follow the update that set the option, reads it from a replica behind that write.
def test_a_list_and_an_inspect_answer_the_option_a_mirrored_source_stores(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    asyncio.run(app.handle_knowledge_source_add(_add(name=OTHER)))
    src = fake.rows[(ORG, NS, NAME)]
    asked: list[tuple[list[str], bool]] = []

    async def read_controls(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        asked.append((list(names), sequential_reads_active()))
        return {NAME: {"source_id": src.source_id, "disclosure": "off"}}

    monkeypatch.setattr(controls_store, "read_controls", read_controls)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert {e.name: e.disclosure for e in listed.sources} == {
        NAME: "off",
        OTHER: "declassify_role",
    }
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
    assert asyncio.run(app.handle_knowledge_source_inspect(body)).disclosure == "off"
    # For the mirrored source alone, each read sends one statement for its mining view and
    # one for the option. An inspect sends both sequentially.
    plain, sequential = ([NAME], False), ([NAME], True)
    assert [read for read in asked if NAME in read[0]] == [plain, plain, sequential, sequential]
    # A row of an earlier source of the name is not this source's option.
    stale = {NAME: {"source_id": "other", "disclosure": "off"}}

    async def read_stale(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        return stale

    monkeypatch.setattr(controls_store, "read_controls", read_stale)
    assert asyncio.run(app.handle_knowledge_source_inspect(body)).disclosure == "declassify_role"


# Fails when an inspect that follows an update reads the mining switch of the source's row, or
# the options of its governance view, from a replica behind that write.
def test_an_inspect_reads_a_namespace_source_and_its_governance_sequentially(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import source_controls

    src = fake.rows[(ORG, NS, NAME)]
    fake.rows[(ORG, NS, NAME)] = dataclasses.replace(src, access=NAMESPACE_ACCESS)
    seen: dict[str, list[bool]] = {}

    def record(module: Any, name: str) -> None:
        read = getattr(module, name)

        async def recorded(*args: Any, **kw: Any) -> Any:
            seen.setdefault(name, []).append(sequential_reads_active())
            return await read(*args, **kw)

        monkeypatch.setattr(module, name, recorded)

    record(app.store, "get_source")
    record(source_controls.store, "read_controls")
    record(source_controls.gov_store, "read_states")
    record(source_controls.rules_store, "read_active")
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
    asyncio.run(app.handle_knowledge_source_inspect(body))
    assert set(seen) == {"get_source", "read_controls", "read_states", "read_active"}
    assert seen["get_source"][0] and all(all(v) for k, v in seen.items() if k != "get_source")


# Fails when a read of a namespace that holds no mirrored source reads the controls for
# the option: no source there stores one.
def test_a_read_with_no_mirrored_source_reads_no_controls_for_the_option(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    read_controls = AsyncMock(return_value={})
    monkeypatch.setattr(controls_store, "read_controls", read_controls)
    src = dataclasses.replace(fake.rows[(ORG, NS, NAME)], access=NAMESPACE_ACCESS)
    entry = SimpleNamespace(disclosure="declassify_role")
    asyncio.run(app._fill_disclosure(ORG, NS, [src], [entry]))
    read_controls.assert_not_awaited()
    assert entry.disclosure == "declassify_role"


# Fails when a list or an inspect whose read of the controls fails answers the default,
# which allows disclosure, for a mirrored source, fails the whole read, or does not say
# the option was not read.
def test_a_controls_read_that_fails_answers_off_and_is_noted(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    async def down(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        raise RuntimeError("store down")

    monkeypatch.setattr(controls_store, "read_controls", down)
    unread = "knowledge.source: disclosure_unread (RuntimeError)"
    listed, noted = asyncio.run(
        _read(app.handle_knowledge_source_list, KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert [e.disclosure for e in listed.sources] == ["off"]
    # The mining view reads the same row, and notes its own loss.
    assert noted == ["knowledge.source.list: mining_unread (RuntimeError)", unread]
    inspected, noted = asyncio.run(
        _read(
            app.handle_knowledge_source_inspect,
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME),
        )
    )
    assert inspected.disclosure == "off"
    assert noted == ["knowledge.source.inspect: mining_unread (RuntimeError)", unread]


# Fails when a list or an inspect of a mirrored source whose controls store a value this
# build does not write answers that value or the default, which allows disclosure, or
# answers `off` as the source's choice, with no note; or when a stored `off` is noted.
def test_a_stored_value_this_build_does_not_write_answers_off_and_is_noted(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    src = fake.rows[(ORG, NS, NAME)]
    stored = {"disclosure": "everyone"}

    async def read_controls(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        return {NAME: {"source_id": src.source_id, **stored}}

    monkeypatch.setattr(controls_store, "read_controls", read_controls)
    unread = "knowledge.source: disclosure_unread (a stored value this build does not write)"
    listing = KnowledgeSourceListInput(org=ORG, namespace=NS)
    inspect = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME)
    listed, noted = asyncio.run(_read(app.handle_knowledge_source_list, listing))
    assert [e.disclosure for e in listed.sources] == ["off"]
    assert noted == [unread]
    inspected, noted = asyncio.run(_read(app.handle_knowledge_source_inspect, inspect))
    assert inspected.disclosure == "off"
    assert noted == [unread]
    # An `off` the source stores is its choice.
    stored["disclosure"] = "off"
    listed, noted = asyncio.run(_read(app.handle_knowledge_source_list, listing))
    assert [e.disclosure for e in listed.sources] == ["off"]
    assert noted == []
    inspected, noted = asyncio.run(_read(app.handle_knowledge_source_inspect, inspect))
    assert inspected.disclosure == "off"
    assert noted == []


# Fails when a list of two mirrored sources that answer `off`, one by choice and one for a
# stored value this build does not write, carries no note, one for each source or one that
# names a source; or when an inspect of each does not say which of the two it is.
def test_a_list_carries_the_note_once_and_an_inspect_says_which_source_it_is_about(
    fake: _Store, steps: list[tuple[str, str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import source_controls as controls_store

    asyncio.run(app.handle_knowledge_source_add(_add(name=OTHER)))
    other = dataclasses.replace(fake.rows[(ORG, NS, OTHER)], access=MIRRORED_ACCESS)
    fake.rows[(ORG, NS, OTHER)] = other
    stored = {
        NAME: {"source_id": fake.rows[(ORG, NS, NAME)].source_id, "disclosure": "off"},
        OTHER: {"source_id": other.source_id, "disclosure": "everyone"},
    }

    async def read_controls(org: str, namespace: str, names: Any, **_: Any) -> dict[str, Any]:
        return {name: stored[name] for name in names}

    monkeypatch.setattr(controls_store, "read_controls", read_controls)
    unread = "knowledge.source: disclosure_unread (a stored value this build does not write)"
    listing = KnowledgeSourceListInput(org=ORG, namespace=NS)
    listed, noted = asyncio.run(_read(app.handle_knowledge_source_list, listing))
    assert {e.name: e.disclosure for e in listed.sources} == {NAME: "off", OTHER: "off"}
    assert noted == [unread]
    for name, notes in ((NAME, []), (OTHER, [unread])):
        body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=name)
        inspected, noted = asyncio.run(_read(app.handle_knowledge_source_inspect, body))
        assert (inspected.disclosure, noted) == ("off", notes)
    # Two sources that store such a value are noted once.
    stored[NAME]["disclosure"] = "everyone"
    listed, noted = asyncio.run(_read(app.handle_knowledge_source_list, listing))
    assert {e.name: e.disclosure for e in listed.sources} == {NAME: "off", OTHER: "off"}
    assert noted == [unread]


# Fails when a list or an inspect whose governance read fails answers the default, which
# allows disclosure, for a served source, or does not say its controls were not read.
def test_a_governance_read_that_fails_answers_off_for_a_served_source(
    fake: _Store, governed: _Governed
) -> None:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    governed.fail_reads = True
    unread = "knowledge.source: governance_unread (RuntimeError)"
    listed, noted = asyncio.run(
        _read(app.handle_knowledge_source_list, KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert [(e.name, e.access, e.disclosure) for e in listed.sources] == [
        (NAME, NAMESPACE_ACCESS, "off")
    ]
    assert unread in noted
    inspected, noted = asyncio.run(
        _read(
            app.handle_knowledge_source_inspect,
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name=NAME),
        )
    )
    assert (inspected.access, inspected.disclosure) == (NAMESPACE_ACCESS, "off")
    assert unread in noted
