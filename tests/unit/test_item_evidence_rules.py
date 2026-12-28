"""What attributes a write to per-item reads (`labels.item_evidence`): every item entry of
its records, the cited run's included, and for a bot that keeps contexts apart, an entry
under its writer identity key only when it was read for the write's delegator and
audience; what holds it: a run key's `item_incomplete` marker, or a mirror a run read
with no item entry under that run or first read when a read may have recorded no items,
for as long as the run's record; its writer identity key's marker, or a mirror a bot's
token run first read by then while that time is within the window, until those reads
leave it. The bot's flags are read only when such an entry is there, and that time only
when a record holds a mirror read."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core.label_scope import ItemRef
from server.memory.app import labels, run_reads
from server.memory.domain import labels as rules
from server.memory.domain.labels import ItemEntry, MirrorRead
from server.memory.domain.run_reads import RunReads
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings

ORG = "acme"
MIRROR = "acl-" + "ab" * 12
SECOND = "acl-" + "cd" * 12
PLAN = ItemRef(MIRROR, "https://docs.example.com/plan")
AT = datetime(2026, 1, 1)
WID = "wid:bot:sa:helper"
# The latest time a read may have recorded no items, as the fleet's beats answer it.
UNRECORDED = AT - timedelta(days=1)
# A write whose bot read nothing in a token run, whose window starts at `AT`.
_NO_TOKEN_RUN: dict[str, Any] = {"token_reads": (), "since": AT}


def _entry(key: str, delegator: str = "", audience: str = "", item: ItemRef = PLAN) -> ItemEntry:
    return ItemEntry(item, "", delegator, audience, AT, key)


def _read(key: str, mirror: str = MIRROR, first_at: datetime = AT) -> MirrorRead:
    return MirrorRead(key, mirror, first_at)


def test_without_a_context_every_entry_attributes() -> None:
    entries = (_entry(WID, "ana@example.com", "g1"), _entry("run:r1", "bo@example.com"))
    got = rules.item_evidence(
        entries,
        (),
        lost=(),
        writer_key=WID,
        context=None,
        recorded=True,
        unrecorded_until=UNRECORDED,
        **_NO_TOKEN_RUN,
    )
    assert got.entries == entries


def test_a_context_keeps_the_identity_entries_of_its_own_and_every_run_entry() -> None:
    own = _entry(WID, "ana@example.com", "g1")
    other = _entry(WID, "bo@example.com", "g1")
    run = _entry("run:r1", "bo@example.com", "g2")
    got = rules.item_evidence(
        (own, other, run),
        (),
        lost=("run:r1",),
        writer_key=WID,
        context=("ana@example.com", "g1"),
        recorded=True,
        unrecorded_until=UNRECORDED,
        **_NO_TOKEN_RUN,
    )
    assert got.entries == (own, run) and got.incomplete and not got.identity_incomplete


def test_a_lost_read_holds_the_run_under_a_run_key_and_the_window_under_the_identity() -> None:
    """Fails when the writer identity key's marker is taken for a run's: it lapses as the
    reads leave the window, whatever run writes, where a run key's lasts as long as the
    run's record."""
    got = rules.item_evidence(
        (),
        (),
        lost=(WID,),
        writer_key=WID,
        context=None,
        recorded=True,
        unrecorded_until=UNRECORDED,
        **_NO_TOKEN_RUN,
    )
    assert got.identity_incomplete and not got.incomplete


def test_a_mirror_read_with_no_item_entry_is_named() -> None:
    got = rules.item_evidence(
        (_entry("run:r1"),),
        {_read("run:r1"), _read("run:r1", SECOND)},
        lost=(),
        writer_key=WID,
        context=None,
        recorded=True,
        unrecorded_until=UNRECORDED,
        **_NO_TOKEN_RUN,
    )
    assert got.mirror_without_items == (SECOND,)


@pytest.mark.parametrize(
    ("first_at", "named"),
    [
        pytest.param(UNRECORDED - timedelta(hours=1), (MIRROR,), id="before"),
        pytest.param(UNRECORDED, (MIRROR,), id="at"),
        pytest.param(UNRECORDED + timedelta(milliseconds=1), (), id="after"),
    ],
)
def test_an_item_recorded_later_covers_no_earlier_unrecorded_read(
    first_at: datetime, named: tuple[str, ...]
) -> None:
    """Fails when an item entry recorded later covers a run's earlier read of the mirror: a
    run that read documents A and B while a build that records no items served, then C
    once items were recorded, holds an entry of C alone, and a write labelled with C would
    be served to readers A's and B's lists refuse. The read row's first read tells it:
    one made by the latest time a read may have recorded no items holds the write, and one
    made after it is covered by its run's entry."""
    later = _entry("run:r1")
    got = rules.item_evidence(
        (later,),
        {_read("run:r1", first_at=first_at)},
        lost=(),
        writer_key=WID,
        context=None,
        recorded=True,
        unrecorded_until=UNRECORDED,
        **_NO_TOKEN_RUN,
    )
    assert got.entries == (later,) and got.mirror_without_items == named


@pytest.mark.parametrize("key", [WID, "run:r2"])
def test_an_item_read_outside_the_run_covers_no_mirror_the_run_read(key: str) -> None:
    """A run that read a mirror while no item was recorded keeps it named when its writer
    identity, in this run or another, or another run read an item of that mirror: that
    item says nothing of what the run read."""
    elsewhere = _entry(key)
    got = rules.item_evidence(
        (elsewhere,),
        {_read("run:r1")},
        lost=(),
        writer_key=WID,
        context=None,
        recorded=True,
        unrecorded_until=UNRECORDED,
        **_NO_TOKEN_RUN,
    )
    assert got.entries == (elsewhere,) and got.mirror_without_items == (MIRROR,)
    covered = rules.item_evidence(
        (elsewhere, _entry("run:r1")),
        {_read("run:r1")},
        lost=(),
        writer_key=WID,
        context=None,
        recorded=True,
        unrecorded_until=UNRECORDED,
        **_NO_TOKEN_RUN,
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


# When the window a writer identity's entries count in starts.
SINCE = AT - timedelta(hours=8)


@pytest.fixture(autouse=True)
def fleet(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The fleet's beats as a write reads them: `answer` is the latest time a read may have
    recorded no items, and `asked` counts the reads of it. The window starts at `SINCE`."""
    state = SimpleNamespace(answer=UNRECORDED, asked=0)

    async def unrecorded_until() -> datetime:
        state.asked += 1
        return state.answer

    monkeypatch.setattr(run_reads, "unrecorded_until", unrecorded_until)
    monkeypatch.setattr(run_reads, "window_start", lambda: SINCE)
    return state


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
        mirror_reads=frozenset({_read("run:c1"), _read("run:c1", SECOND)}),
        items_lost=frozenset({"run:c1"}),
    )
    run = _reads(mirror_reads=frozenset({_read("run:r1")}))
    got = await labels.item_evidence(_ctx(_own_token(True), audience="g2"), run, cited=cited)
    assert got.entries == (read,) and got.incomplete and not got.identity_incomplete
    # The cited run's item covers its own read of the mirror, not the write's run's.
    assert got.mirror_without_items == (MIRROR, SECOND)


TOKEN = "tok:jti-1::"


async def test_a_token_runs_mirror_read_first_made_when_items_may_have_gone_unrecorded_holds_it(
    fleet: SimpleNamespace,
) -> None:
    """Fails when a writer identity's item entry covers a token run's mirror read made when
    a read may have recorded no items: under Postgres a repeated read keeps its row's first
    time, so the row can stand for a read within the window that recorded none, while the
    entry holds a later read alone. While that time is within the window, a mirror the
    token run first read by then is named whatever entries the writer identity holds, and
    one first read after it, every read of which recorded its items, is not, with or
    without an entry. It holds the window, never the run."""
    fleet.answer = SINCE + timedelta(hours=1)
    ctx = _ctx(_own_token(False))
    token = _reads(
        _entry(WID),
        key=TOKEN,
        mirror_reads=frozenset(
            {
                _read(TOKEN, first_at=AT - timedelta(days=3)),
                _read(TOKEN, SECOND, first_at=fleet.answer + timedelta(minutes=1)),
            }
        ),
    )
    got = await labels.item_evidence(ctx, _reads(), token)
    assert got.token_unrecorded == (MIRROR,) and got.unrecorded_until == fleet.answer
    assert got.mirror_without_items == () and got.recorded and fleet.asked == 1


async def test_a_token_runs_mirror_read_names_nothing_once_that_time_left_the_window(
    fleet: SimpleNamespace,
) -> None:
    """Fails when a token run's read names a mirror after no read that recorded no items
    can lie within the window: every read in it then recorded its items, and an item entry
    that aged out of the window, or was stored less often than its read row, would hold
    every write of the bot. A run's own mirror reads are still named, and a write whose
    records hold no mirror read never asks the fleet."""
    fleet.answer = SINCE - timedelta(milliseconds=1)
    ctx = _ctx(_own_token(False))
    token = _reads(
        key=TOKEN, mirror_reads=frozenset({_read(TOKEN, first_at=SINCE - timedelta(days=1))})
    )
    run = _reads(mirror_reads=frozenset({_read("run:r1", SECOND)}))
    got = await labels.item_evidence(ctx, run, token)
    assert got.token_unrecorded == () and got.mirror_without_items == (SECOND,)
    asked = fleet.asked
    await labels.item_evidence(ctx, _reads(_entry("run:r1")), _reads(key=TOKEN))
    assert fleet.asked == asked


async def test_no_mirror_is_named_while_items_are_not_recorded(
    monkeypatch: pytest.MonkeyPatch, fleet: SimpleNamespace
) -> None:
    """Until every live replica records item entries no read has one: no mirror is named,
    the label rules settle the mirrors a write gathers (`recorded` false), and the fleet's
    beats are not read."""
    monkeypatch.setattr(run_reads, "items_recorded", lambda: False)
    fleet.answer = AT
    token = _reads(key=TOKEN, mirror_reads=frozenset({_read(TOKEN)}))
    run = _reads(mirror_reads=frozenset({_read("run:r1")}))
    got = await labels.item_evidence(_ctx(_own_token(False)), run, token)
    assert got.mirror_without_items == () and got.token_unrecorded == () and not got.recorded
    assert fleet.asked == 0
