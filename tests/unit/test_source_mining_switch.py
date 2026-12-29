"""A shared source's `mine_decisions` switch: what add and update store and what list and
inspect answer, over the in-memory registries of the source ops' tests. A plain Drive
source is rolling and mined only once an admin turns mining on, so the Drive sources whose
mining a case asserts hold a terms attestation (`rolling.rolling_of`): their switch alone
decides it. Which documents the decision mining worker mines: test_decision_mining_pass.py."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import BadConfigError, OverloadedError, ValidationError
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import decision_mining, mining_view, source_windows
from server.knowledge.app import sources as app
from server.knowledge.domain import mining, rolling
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.memory.domain.decision_scope import DECISION_SCOPE_MIGRATION
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_knowledge_sources import ATTESTED, FOLDER, NS, ORG, _add, _Governed, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_sources import governed as governed  # the fixture
from tests.unit.test_source_uri_prefix import _assigned

OTHER_FOLDER = "2QrStUvWxYzAbCdEf"


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _stored(fake: _Store) -> KnowledgeSource:
    return fake.rows[(ORG, NS, "design-decks")]


def _listed(org: str = ORG, namespace: str = NS) -> dict[str, Any]:
    out = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=org, namespace=namespace))
    )
    return {entry.name: entry for entry in out.sources}


def _attest(fake: _Store) -> None:
    """The stored source given a terms attestation, which no op stores: it is not rolling,
    so its switch decides whether it is mined."""
    fake.rows[(ORG, NS, "design-decks")] = dataclasses.replace(_stored(fake), kind_options=ATTESTED)


@pytest.mark.parametrize("kind", domain.KINDS)
def test_a_row_without_the_key_reads_as_on_for_every_kind(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row written before the key existed mines: a read that takes a missing key for off
    fails here. An add without the field sends none, and the server takes the default for
    the source's origin (`test_mining_defaults`). A plain Drive source is the exception: it
    is rolling, mined only once an admin turns mining on (an add storing it unmined:
    `test_knowledge_sources.test_a_rolling_drive_source_is_mined_only_once_an_admin_turns_it_on`);
    one holding a terms attestation is not rolling, so it mines."""
    body = {"org": ORG, "namespace": NS, "name": "d", "kind": kind, "credential": "c"}
    added = KnowledgeSourceAddInput(**body)
    assert added.mine_decisions is None
    drive = kind == "gdrive"
    config = {"folder_ids": [FOLDER]} if drive else {}
    src = KnowledgeSource(
        org=ORG, namespace=NS, name="d", kind=kind, source_id="id-d", config=config
    )
    assert src.mine_decisions and mining.served_mines(src) is not drive
    if drive:
        src = dataclasses.replace(src, kind_options=ATTESTED)
    assert mining.served_mines(src)
    ch = RecordingCH()
    ch.install(monkeypatch)
    asyncio.run(store.insert_source(src))
    [row] = ch.inserted("knowledge_sources")
    # The bytes a build without the key writes, which it reads back as on.
    kept = {"kind_options": ATTESTED} if drive else {}
    if drive:
        assert json.loads(row["options_json"]) == kept
    else:
        assert row["options_json"] == "{}"
    assert mining.served_mines(store._source(row))
    # An empty column reads as on; a Drive row with it holds no attestation, so it rolls.
    blank = store._source({**row, "options_json": ""})
    assert blank.mine_decisions and mining.served_mines(blank) is not drive
    # Off is the one stored value, and it reads back off.
    asyncio.run(store.insert_source(dataclasses.replace(src, mine_decisions=False)))
    off = ch.inserted("knowledge_sources")[-1]
    assert json.loads(off["options_json"]) == {**kept, "mine_decisions": False}
    assert not mining.served_mines(store._source(off))


def test_update_without_the_field_keeps_the_stored_value(fake: _Store) -> None:
    """An update of the items that rewrote the row with the default would turn mining
    back on; the field alone changes it, with no probe and no listing asked for."""
    asyncio.run(app.handle_knowledge_source_add(_add(mine_decisions=False)))
    _attest(fake)
    assert _stored(fake).mine_decisions is False
    assert _listed()["design-decks"].mine_decisions is False
    added = {"type": "folder", "id": OTHER_FOLDER}
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[added])))
    assert len(_stored(fake).items) == 2 and _stored(fake).mine_decisions is False
    probes, state = len(fake.probes), dict(fake.states)
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    stored = _stored(fake)
    assert stored.mine_decisions is True and out.items == stored.items and len(stored.items) == 2
    assert (out.added, out.removed) == ([], [])
    assert len(fake.probes) == probes and fake.states == state
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    assert inspected.mine_decisions is True
    # One call changes the items and the switch in one row.
    asyncio.run(
        app.handle_knowledge_source_update(_update(remove_items=[added], mine_decisions=False))
    )
    assert len(_stored(fake).items) == 1 and _stored(fake).mine_decisions is False


def test_the_switch_is_set_on_a_source_with_no_items(fake: _Store) -> None:
    """A recording source has no items to update, so a switch that went through the
    items check would refuse it (BAD_KIND)."""
    config = {"provider": "zoom", "ids": ["123456789"]}
    asyncio.run(
        app.handle_knowledge_source_add(
            _add(kind="recording", config=config, credential='{"account_id": "a"}')
        )
    )
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert _stored(fake).mine_decisions is False and _stored(fake).config == config


def test_an_assigned_source_s_switch_lives_in_its_controls(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an assigned source reads on with no mining option, when its switch is
    written anywhere but its controls row's mining options (every assignment rewrites its
    registration row's options) or without the reason that an admin set it, when a switch
    the source holds is written again over the reason it holds by, or is not while a window
    holds its default off, or when it is written before every process runs the table's
    migration."""
    src = _assigned()
    fake.rows[(src.org, src.namespace, src.name)] = src
    found: dict[str, rolling.Rolling | None] = {src.source_id: None}

    async def windows(srcs: Any) -> dict[str, rolling.Rolling | None]:
        return {s.source_id: found[s.source_id] for s in srcs}

    monkeypatch.setattr(source_windows, "windows", windows)
    assert not mining.mines(src, "")
    assert _listed(src.org, src.namespace)[src.name].mine_decisions is False

    def turn(on: bool) -> Any:
        body = KnowledgeSourceUpdateInput(
            org=src.org, namespace=src.namespace, name=src.name, mine_decisions=on
        )
        return asyncio.run(app.handle_knowledge_source_update(body))

    turn(True)
    assert fake.rows[(src.org, src.namespace, src.name)] is src
    assert json.loads(governed.controls[src.name]["mining_json"]) == {
        "default_reason": "set_by_admin",
        "mine_decisions": True,
    }
    assert _listed(src.org, src.namespace)[src.name].mine_decisions is True
    written = governed.count_of("insert controls")
    turn(True)  # a value the source holds writes nothing
    assert governed.count_of("insert controls") == written
    # Nor does it take the reason from a switch its origin's default set.
    by_default = {"default_reason": "origin_listed", "mine_decisions": True}
    governed.controls[src.name]["mining_json"] = json.dumps(by_default)
    turn(True)
    assert governed.count_of("insert controls") == written
    assert json.loads(governed.controls[src.name]["mining_json"]) == by_default
    # Once a window bounds its copies, that default mines nothing, and the switch sent on is
    # the admin's, so the source mines.
    found[src.source_id] = rolling.Rolling(30, True, worker_fed=True)
    assert not mining.mines(src, json.dumps(by_default), windowed=True)
    turn(True)
    raw = governed.controls[src.name]["mining_json"]
    assert json.loads(raw) == {"default_reason": "set_by_admin", "mine_decisions": True}
    assert mining.mines(src, raw, windowed=True)
    turn(False)
    off = {"default_reason": "set_by_admin", "mine_decisions": False}
    assert json.loads(governed.controls[src.name]["mining_json"]) == off
    governed.fleet = False
    with pytest.raises(OverloadedError):
        turn(True)
    assert json.loads(governed.controls[src.name]["mining_json"]) == off


def test_a_mirrored_assigned_source_under_a_window_is_never_mined(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a per-item source a worker feeds, whose terms bound its copies, mines on
    a switch an admin set or takes one turned on: its decisions live in the namespace's
    mirror, where the window's purge removes none of them. Without a window it mines on
    the admin's switch, and its mining view says why it is not mined under one."""
    src = dataclasses.replace(_assigned(), access=domain.MIRRORED_ACCESS)
    assert mining.mines_per_item(src)
    fake.rows[(src.org, src.namespace, src.name)] = src
    found: dict[str, rolling.Rolling | None] = {src.source_id: None}

    async def windows(srcs: Any) -> dict[str, rolling.Rolling | None]:
        return {s.source_id: found[s.source_id] for s in srcs}

    monkeypatch.setattr(source_windows, "windows", windows)

    def turn(on: bool) -> Any:
        body = KnowledgeSourceUpdateInput(
            org=src.org, namespace=src.namespace, name=src.name, mine_decisions=on
        )
        return asyncio.run(app.handle_knowledge_source_update(body))

    turn(True)
    raw = governed.controls[src.name]["mining_json"]
    assert json.loads(raw) == {"default_reason": "set_by_admin", "mine_decisions": True}
    assert mining.mines(src, raw)
    found[src.source_id] = rolling.Rolling(30, True, worker_fed=True)
    assert not mining.mines(src, raw, windowed=True)
    written = governed.count_of("insert controls")
    with pytest.raises(BadConfigError) as refused:
        turn(True)
    assert str(refused.value) == mining.WINDOWED_NOT_MINED
    assert governed.count_of("insert controls") == written
    turn(False)  # turning it off is never refused
    assert json.loads(governed.controls[src.name]["mining_json"])["mine_decisions"] is False
    view = asyncio.run(
        mining_view.views(
            src.org,
            [(src, raw)],
            {},
            None,
            None,
            {},
            windows={src.name: found[src.source_id]},
            op="knowledge.source.list",
        )
    )
    assert view[src.name].not_mined == mining.WINDOWED_NOT_MINED


def test_a_mirrored_source_s_switch_lives_in_its_controls(
    fake: _Store, governed: _Governed
) -> None:
    """Fails when a mirrored source reads on by the switch its row holds, which every one
    added before it could mine holds on, when turning it on writes anywhere but its
    controls row's mining options, or before every process reads a decision of an item's
    list origin through the item's list."""
    mirrored = dataclasses.replace(
        _stored_native(), access=domain.MIRRORED_ACCESS, mine_decisions=True
    )
    fake.rows[(ORG, NS, mirrored.name)] = mirrored
    assert _listed()[mirrored.name].mine_decisions is False
    governed.below = {DECISION_SCOPE_MIGRATION}
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert governed.count_of("insert controls") == 0
    governed.below = set()
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert fake.rows[(ORG, NS, mirrored.name)] is mirrored
    assert json.loads(governed.controls[mirrored.name]["mining_json"]) == {
        "default_reason": "set_by_admin",
        "mine_decisions": True,
    }
    assert _listed()[mirrored.name].mine_decisions is True
    # Sent beside another change, it is refused as a switch set alone.
    with pytest.raises(ValidationError) as refused:
        asyncio.run(
            app.handle_knowledge_source_update(_update(mine_decisions=False, repo="acme/widgets"))
        )
    assert refused.value.to_detail()["reason"] == "mining_alone"


@pytest.mark.parametrize("mirrored", [False, True], ids=["namespace", "mirrored"])
def test_a_writer_is_refused_before_the_answer_says_whether_the_source_may_mine(
    fake: _Store, governed: _Governed, monkeypatch: pytest.MonkeyPatch, mirrored: bool
) -> None:
    """Fails when a caller who does not administer the namespace turns an assigned
    source's mining on, or learns from the refusal whether the source may mine."""
    from server.core.errors import AuthInsufficientError
    from server.operations.base import Role

    src = _assigned()
    if mirrored:
        src = dataclasses.replace(src, access=domain.MIRRORED_ACCESS)
    fake.rows[(src.org, src.namespace, src.name)] = src

    async def writer(org: str, namespace: str, role: Role, **_: Any) -> bool:
        return role is not Role.ADMIN

    async def refused(message: str, *_: Any) -> AuthInsufficientError:
        return AuthInsufficientError(message)

    monkeypatch.setattr(app.authz, "row_in_scope", writer)
    monkeypatch.setattr(app.authz, "scope_refusal", refused)
    body = KnowledgeSourceUpdateInput(
        org=src.org, namespace=src.namespace, name=src.name, mine_decisions=True
    )
    with pytest.raises(AuthInsufficientError):
        asyncio.run(app.handle_knowledge_source_update(body))
    assert governed.count_of("insert controls") == 0


@pytest.mark.parametrize("access", [domain.NAMESPACE_ACCESS, domain.MIRRORED_ACCESS])
def test_the_switch_beside_another_change_of_an_assigned_source_is_the_worker_s(
    fake: _Store, governed: _Governed, access: str
) -> None:
    """Fails when `mine_decisions` sent with another field an assigned source does not
    take is stored, rather than refused as any such change is (SOURCE_WORKER_OWNED),
    whether its copies live in the namespace or in its mirror."""
    src = dataclasses.replace(_assigned(), access=access)
    fake.rows[(src.org, src.namespace, src.name)] = src
    body = KnowledgeSourceUpdateInput(
        org=src.org,
        namespace=src.namespace,
        name=src.name,
        mine_decisions=True,
        repo="acme/widgets",
    )
    with pytest.raises(ValidationError) as refused:
        asyncio.run(app.handle_knowledge_source_update(body))
    assert refused.value.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert governed.count_of("insert controls") == 0
    assert fake.rows[(src.org, src.namespace, src.name)] is src


def test_a_connected_account_is_never_mined(fake: _Store, governed: _Governed) -> None:
    """Fails when mining may be turned on for a person's connected account, which its
    person connected for their own reads."""
    src = dataclasses.replace(
        _stored_native(), credential_mode="connected", access=domain.MIRRORED_ACCESS
    )
    fake.rows[(ORG, NS, src.name)] = src
    assert not mining.mines(src, '{"mine_decisions": true}')
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert str(refused.value) == mining.CONNECTED_NOT_MINED
    assert fake.rows[(ORG, NS, src.name)] is src


def _stored_native() -> KnowledgeSource:
    """A stored Drive source with a terms attestation: not rolling, so mined unless its
    switch or its access says otherwise."""
    config = {"folder_ids": [FOLDER]}
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="design-decks",
        kind="gdrive",
        source_id="id-design-decks",
        config=config,
        items=domain.items_from_config("gdrive", config),
        kind_options=ATTESTED,
    )


def test_pending_extract_is_zero_when_off(fake: _Store) -> None:
    """The count a pass left before the switch went off describes documents that no
    longer wait: an answer that kept it would report a backlog nothing works off."""
    detail = {"status": "ok", "pending_extract": 3, "extract_error": "pass_bound", "extracted": 2}
    fake.rows[(ORG, NS, "design-decks")] = _stored_native()
    fake.states["design-decks"] = {"state_value": "", "detail": json.dumps(detail)}
    on = _listed()["design-decks"].sync
    assert (on.pending_extract, on.extract_error, on.extracted) == (3, "pass_bound", 2)
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    off = _listed()["design-decks"].sync
    # The wait and its reason go; what the last mining turn did stays.
    assert (off.pending_extract, off.extract_error, off.extracted) == (0, "", 2)
    # On again, the stored count shows until the next pass counts the documents again.
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert _listed()["design-decks"].sync.pending_extract == 3


def test_once_every_process_mines_apart_the_counts_are_those_the_mining_pass_kept(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a list served after every live process runs the mining table's migration
    shows the counts an older build's sync pass left, or reads them once per source.
    Before then an older build mines in its sync pass, and its counts stand
    (`test_pending_extract_is_zero_when_off`)."""
    from server.knowledge.store.decision_mining import Counts

    detail = {"status": "ok", "pending_extract": 3, "extracted": 2, "flagged_pinned": 4}
    fake.rows[(ORG, NS, "design-decks")] = _stored_native()
    fake.states["design-decks"] = {"state_value": "", "detail": json.dumps(detail)}
    at = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
    reads: list[list[str]] = []

    async def fleet(migration: int) -> bool:
        return migration == mining.DECISION_MINING_MIGRATION

    async def kept(org: str, sources: Any) -> dict[str, Counts]:
        reads.append([s.source_id for s in sources])
        return {"id-design-decks": Counts(1, 5, 2, at, "not_searchable")}

    async def spent(org: str, sources: Any, day: Any, **_: Any) -> dict[str, float]:
        return {"id-design-decks": 1.25}

    async def backfilling(org: str, ids: Any) -> set[str]:
        return set()

    monkeypatch.setattr(app.instances, "fleet_at_cached", fleet)
    monkeypatch.setattr(decision_mining, "kept_counts", kept)
    monkeypatch.setattr(mining_view.mining_spend, "for_day", spent)
    monkeypatch.setattr(decision_mining, "backfilling", backfilling)
    entry = _listed()["design-decks"]
    sync = entry.sync
    # One read of the counts serves the sync block and the mining view.
    assert sync is not None and reads == [["id-design-decks"]]
    assert entry.mining is not None
    assert (entry.mining.pending, entry.mining.spent_today_usd) == (1, 1.25)
    assert (sync.pending_extract, sync.extracted, sync.unextracted) == (1, 5, 2)
    assert (sync.extract_error, sync.last_extracted_at) == ("not_searchable", at.isoformat())
    assert sync.flagged_pinned == 0


@pytest.mark.parametrize("op", ["knowledge.source.list", "knowledge.source.inspect"])
def test_counts_that_cannot_be_read_leave_the_sync_counts_and_are_noted(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a failed read of the counts the mining pass kept fails the source list or
    inspect, or is served with nothing in `degraded`."""
    from server.observability import degradations

    detail = {"status": "ok", "pending_extract": 3, "extracted": 2}
    fake.rows[(ORG, NS, "design-decks")] = _stored_native()
    fake.states["design-decks"] = {"state_value": "", "detail": json.dumps(detail)}

    async def fleet(migration: int) -> bool:
        return True

    async def down(*_: Any) -> Any:
        raise RuntimeError("replica unavailable")

    monkeypatch.setattr(app.instances, "fleet_at_cached", fleet)
    monkeypatch.setattr(decision_mining, "kept_counts", down)

    async def served() -> tuple[Any, list[str]]:
        degradations.begin()
        if op == "knowledge.source.list":
            listed = await app.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=NS)
            )
            [entry] = [e for e in listed.sources if e.name == "design-decks"]
        else:
            entry = await app.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
            )
        return entry.sync, degradations.current()

    sync, noted = asyncio.run(served())
    assert (sync.pending_extract, sync.extracted) == (3, 2)
    assert any(n.startswith(f"{op}: mining_counts_unread") for n in noted)
