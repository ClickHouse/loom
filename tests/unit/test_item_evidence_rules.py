"""What attributes a write to per-item reads (`labels.item_evidence`): every item entry of
its records, the cited run's included, and for a bot that keeps contexts apart, an entry
under its writer identity key only when it was read for the write's delegator and
audience; an `item_incomplete` marker; and, once every live replica records items, each
mirror a run read with no item entry under that run, or, while a read that recorded no
items may lie within the window, a bot's token run read with none under its writer
identity key. The bot's flags are read only when such an entry is there."""

from __future__ import annotations

import dataclasses
from datetime import datetime
from typing import Any

import pytest

from server.auth import machines
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core.label_scope import ItemRef
from server.memory.app import labels, run_reads
from server.memory.domain import labels as rules
from server.memory.domain.labels import ItemEntry
from server.memory.domain.run_reads import RunReads
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

ORG = "acme"
MIRROR = "acl-" + "ab" * 12
SECOND = "acl-" + "cd" * 12
PLAN = ItemRef(MIRROR, "https://docs.example.com/plan")
AT = datetime(2026, 1, 1)
WID = "wid:bot:sa:helper"


def _entry(key: str, delegator: str = "", audience: str = "", item: ItemRef = PLAN) -> ItemEntry:
    return ItemEntry(item, "", delegator, audience, AT, key)


def test_without_a_context_every_entry_attributes() -> None:
    entries = (_entry(WID, "ana@example.com", "g1"), _entry("run:r1", "bo@example.com"))
    got = rules.item_evidence(
        entries, (), incomplete=False, writer_key=WID, context=None, recorded=True
    )
    assert got.entries == entries


def test_a_context_keeps_the_identity_entries_of_its_own_and_every_run_entry() -> None:
    own = _entry(WID, "ana@example.com", "g1")
    other = _entry(WID, "bo@example.com", "g1")
    run = _entry("run:r1", "bo@example.com", "g2")
    got = rules.item_evidence(
        (own, other, run),
        (),
        incomplete=True,
        writer_key=WID,
        context=("ana@example.com", "g1"),
        recorded=True,
    )
    assert got.entries == (own, run) and got.incomplete


def test_a_mirror_read_with_no_item_entry_is_named() -> None:
    got = rules.item_evidence(
        (_entry("run:r1"),),
        {("run:r1", MIRROR), ("run:r1", SECOND)},
        incomplete=False,
        writer_key=WID,
        context=None,
        recorded=True,
    )
    assert got.mirror_without_items == (SECOND,)


@pytest.mark.parametrize("key", [WID, "run:r2"])
def test_an_item_read_outside_the_run_covers_no_mirror_the_run_read(key: str) -> None:
    """A run that read a mirror while no item was recorded keeps it named when its writer
    identity, in this run or another, or another run read an item of that mirror: that
    item says nothing of what the run read."""
    elsewhere = _entry(key)
    got = rules.item_evidence(
        (elsewhere,),
        {("run:r1", MIRROR)},
        incomplete=False,
        writer_key=WID,
        context=None,
        recorded=True,
    )
    assert got.entries == (elsewhere,) and got.mirror_without_items == (MIRROR,)
    covered = rules.item_evidence(
        (elsewhere, _entry("run:r1")),
        {("run:r1", MIRROR)},
        incomplete=False,
        writer_key=WID,
        context=None,
        recorded=True,
    )
    assert covered.mirror_without_items == ()


def _reads(*items: ItemEntry, key: str = "run:r1", **more: Any) -> RunReads:
    return RunReads(
        run_key=key,
        begin=None,
        entries=frozenset(),
        audiences=frozenset(),
        chain=(key,),
        recorded=False,
        incomplete=False,
        truncated=False,
        items=items,
        **more,
    )


def _ctx(auth: AuthInfo, audience: str = "") -> labels.WriteContext:
    return labels.WriteContext(
        ORG, "team", OPERATIONS_BY_NAME["memory.set"], auth, run_reads.principal(auth), audience
    )


@pytest.fixture(autouse=True)
def _auth_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(run_reads, "items_recorded", lambda: True)


def _own_token(isolates: bool) -> AuthInfo:
    return AuthInfo(
        subject="sa:helper",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=True,
        token_id="jti-1",
        bot_flags=BotFlags(isolates_contexts=isolates),
    )


@pytest.mark.parametrize("isolates", [True, False])
async def test_a_bots_own_token_flag_decides(isolates: bool) -> None:
    elsewhere = _entry(WID, "", "g1")
    got = await labels.item_evidence(_ctx(_own_token(isolates), audience="g2"), _reads(elsewhere))
    assert got.entries == (() if isolates else (elsewhere,))


async def test_a_delegated_token_reads_the_bots_row(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []

    async def get(name: str) -> dict[str, Any]:
        asked.append(name)
        return {"org": ORG, "isolates_contexts": True}

    monkeypatch.setattr(machines, "get", get)
    auth = AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=False,
        token_id="jti-2",
        act="sa:helper",
        credential_kind="registered_bot",
    )
    own = _entry(WID, "ana@example.com", "")
    for_another = _entry(WID, "bo@example.com", "")
    got = await labels.item_evidence(_ctx(auth), _reads(own, for_another))
    assert got.entries == (own,) and asked == ["helper"]
    # With no entry under the writer identity key, the row is not read.
    asked.clear()
    assert (await labels.item_evidence(_ctx(auth), _reads(_entry("run:r1")))).entries
    assert asked == []


async def test_a_bot_of_another_org_is_not_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    async def get(name: str) -> dict[str, Any]:
        return {"org": "globex", "isolates_contexts": True}

    monkeypatch.setattr(machines, "get", get)
    auth = AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=False,
        token_id="jti-3",
        impersonated_by="sa:helper",
    )
    entry = _entry(WID, "bo@example.com", "")
    assert (await labels.item_evidence(_ctx(auth), _reads(entry))).entries == (entry,)


async def test_a_person_is_never_isolated() -> None:
    auth = AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=False,
        token_id="jti-4",
    )
    entry = _entry("wid:tok:jti-4", "", "g1")
    assert (await labels.item_evidence(_ctx(auth), _reads(entry))).entries == (entry,)


async def test_a_cited_runs_items_attribute_and_its_mirrors_are_named() -> None:
    """The run the write cites holds item entries as a run of the write does: each
    attributes whatever its context, its markers count, and each mirror it read with no
    item entry under it is named."""
    read = _entry("run:c1", "bo@example.com", "g9")
    cited = _reads(
        read,
        key="run:c1",
        mirror_reads=frozenset({("run:c1", MIRROR), ("run:c1", SECOND)}),
        items_incomplete=True,
    )
    run = _reads(mirror_reads=frozenset({("run:r1", MIRROR)}))
    got = await labels.item_evidence(_ctx(_own_token(True), audience="g2"), run, cited=cited)
    assert got.entries == (read,) and got.incomplete
    # The cited run's item covers its own read of the mirror, not the write's run's.
    assert got.mirror_without_items == (MIRROR, SECOND)


TOKEN = "tok:jti-1::"


@pytest.fixture
def unrecorded(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether a read that recorded no items may lie within the window, as the fleet's
    beats answer it: set `[0]`; each answer asked is counted by appending to the list."""
    state = [True]

    async def in_window() -> bool:
        state.append(state[0])
        return state[0]

    monkeypatch.setattr(run_reads, "unrecorded_reads_in_window", in_window)
    return state


async def test_a_token_runs_mirror_read_is_held_by_its_writer_identitys_items(
    unrecorded: list[bool],
) -> None:
    """Fails when a token run's mirror read is judged by its age: under Postgres a repeated
    read keeps its row's first time, so an old row can stand for a read within the window
    that a process recording no items served. While such a read may lie within the window,
    each mirror the token run read, at any age, with no item entry of it under the writer
    identity key is named, and one with such an entry is covered."""
    ctx = _ctx(_own_token(False))
    token = _reads(key=TOKEN, mirror_reads=frozenset({(TOKEN, MIRROR), (TOKEN, SECOND)}))
    got = await labels.item_evidence(ctx, _reads(), token)
    assert got.mirror_without_items == (MIRROR, SECOND) and got.recorded
    covered = dataclasses.replace(token, items=(_entry(WID),))
    assert (await labels.item_evidence(ctx, _reads(), covered)).mirror_without_items == (SECOND,)


async def test_a_token_runs_mirror_read_names_nothing_once_every_read_recorded_its_items(
    unrecorded: list[bool],
) -> None:
    """Fails when a token run's read names a mirror after no read that recorded no items
    can lie within the window: every read in it then recorded its items, and an item entry
    that aged out of the window, or was stored less often than its read row, would hold
    every write of the bot. A run's own mirror reads are still named, and a write whose
    token run read no mirror never asks the fleet."""
    unrecorded[0] = False
    ctx = _ctx(_own_token(False))
    token = _reads(key=TOKEN, mirror_reads=frozenset({(TOKEN, MIRROR)}))
    run = _reads(mirror_reads=frozenset({("run:r1", SECOND)}))
    assert (await labels.item_evidence(ctx, run, token)).mirror_without_items == (SECOND,)
    asked = len(unrecorded)
    await labels.item_evidence(ctx, run)
    assert len(unrecorded) == asked


async def test_no_mirror_is_named_while_items_are_not_recorded(
    monkeypatch: pytest.MonkeyPatch, unrecorded: list[bool]
) -> None:
    """Until every live replica records item entries no read has one: no mirror is named,
    and the label rules settle the mirrors a write gathers (`recorded` false)."""
    monkeypatch.setattr(run_reads, "items_recorded", lambda: False)
    token = _reads(key=TOKEN, mirror_reads=frozenset({(TOKEN, MIRROR)}))
    run = _reads(mirror_reads=frozenset({("run:r1", MIRROR)}))
    got = await labels.item_evidence(_ctx(_own_token(False)), run, token)
    assert got.mirror_without_items == () and not got.recorded
