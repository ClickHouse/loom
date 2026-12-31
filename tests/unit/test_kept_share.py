"""A person shares a row kept in their own scope through `memory.update_by_id` with
`per_item_outcome: labelled` (`server.memory.app.share`): its checks run in order, each
refusal names no item and stores nothing, and a share stores the row's next version
without its kept entry, replacing the key's version under the other name unless a person
stands behind that version. A share sent again over a row it shared finishes replacing
what the other name holds, a share takes no change of what the row says, and one of a row
with nothing to share answers as missing."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.errors import (
    AUDIENCE_PERSON_ENTRY_TEXT,
    PER_ITEM_SHARE_TOO_WIDE_NEXT,
    PER_ITEM_SHARE_TOO_WIDE_TEXT,
    AudiencePersonEntryError,
    AuthInsufficientError,
    PerItemLabelOverLimitError,
    ValidationError,
)
from server.core.label_scope import ItemRef
from server.memory.api.models_crud import MemoryUpdateByIdInput
from server.memory.app import labels, share
from server.memory.domain.labels import Pair, Resolved, RevisedRow
from server.memory.domain.protection import MemoryProtectedError
from server.memory.store import protection_gate
from server.settings import settings

ORG = "acme"
T = "team"
SHADOW = naming.shadow_of(T)
X = "x@example.com"
ITEM = ItemRef("docs~mirror", "doc://plan")
OTHER = ItemRef("docs~mirror", "doc://budget")


def _row(namespace: str = SHADOW, *entries: str) -> Any:
    return SimpleNamespace(
        org=ORG,
        namespace=namespace,
        agent="a",
        user_id=X,
        session_id="-",
        memory_key="k",
        memory_id="m-kept",
        memory_type="fact",
        tags=[],
        version=9,
        char_limit=4000,
        label_set_id=22,
        input_namespaces=list(entries or ("r1#0", label_scope.kept_entry(X))),
        reach_removed=["r9#1:bot"],
    )


class World:
    def __init__(self) -> None:
        self.revised = RevisedRow(items=(ITEM,), kept=True, person=X, home=T)
        self.person = X
        self.recorded: list[Any] = []
        self.superseded: list[Any] = []
        self.shared_head = _row(T, "r1#0")
        self.outside: int | None = 2
        self.judged: list[tuple[tuple[Any, ...], str]] = []
        self.protected = False
        # Whether the request is served the row (`labels.serves`).
        self.reads = True


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()

    async def revised_with_set(org: str, row: Any) -> tuple[RevisedRow, int]:
        return w.revised, 70

    async def key_pair(identity: Any, key: str, **kw: Any) -> Pair[Any]:
        return Pair(
            served=None,
            hidden=(),
            live=(w.shared_head,),
            shared=w.shared_head,
        )

    async def shared_outcome(org: str, home: str, items: Any, person: str) -> Resolved:
        return Resolved(
            "labelled",
            tuple(items),
            person,
            "derived_from_mirror",
            outside=w.outside,
            names_items=w.outside is not None,
        )

    async def record_write(org: str, target: str, label: Any, *, actor: str) -> None:
        w.recorded.append((target, label))

    async def supersede_other_name(rows: Any, op: str) -> None:
        w.superseded.append((tuple(rows), op))

    async def refuse_early(heads: Any, action: str) -> None:
        w.judged.append((tuple(heads), action))
        if w.protected and heads:
            raise MemoryProtectedError("k", "pin", action, memory_id="m-shared", version=5)

    async def serves(org: str, row: Any) -> bool:
        return w.reads

    monkeypatch.setattr(labels, "revised_with_set", revised_with_set)
    monkeypatch.setattr(labels, "serves", serves)
    monkeypatch.setattr(labels, "revised_row", lambda org, row: _first(revised_with_set(org, row)))
    monkeypatch.setattr(labels, "request_person", lambda: w.person)
    monkeypatch.setattr(labels, "key_pair", key_pair)
    monkeypatch.setattr(labels, "shared_outcome", shared_outcome)
    monkeypatch.setattr(labels, "record_write", record_write)
    monkeypatch.setattr(labels, "supersede_other_name", supersede_other_name)
    monkeypatch.setattr(protection_gate, "refuse_early", refuse_early)
    return w


async def _first(pending: Any) -> Any:
    return (await pending)[0]


def _input() -> MemoryUpdateByIdInput:
    return MemoryUpdateByIdInput(org=ORG, memory_id="m-kept", per_item_outcome="labelled")


async def test_a_share_stores_the_row_without_its_kept_entry_and_replaces_the_shared_one(
    world: World,
) -> None:
    body = _input()
    assert share.asks_share(body)
    prepared = await share.prepare(body, _row())
    assert prepared is not None
    assert prepared.label.entries == ("r1#0",) and prepared.label.items == (ITEM,)
    assert prepared.label.reach_removed == ("r9#1:bot",) and prepared.label.item_set_id == 70
    # The checks store nothing; the write stores the label set right before the row
    # (`update._land_revision`), which takes its columns.
    assert world.recorded == []
    from server.memory.app import update

    stored = await update._revision_label(body, _row(), prepared)
    assert stored == (prepared.label, prepared.columns)
    assert prepared.columns == {
        "input_namespaces": ["r1#0"],
        "label_set_id": prepared.label.label_set_id,
    }
    assert prepared.replaced == (world.shared_head,)
    # The version it replaces is judged as memory.set judges a row over it.
    assert world.judged == [((world.shared_head,), "text")]
    parts = await share.finished(prepared, "memory.update_by_id")
    assert world.superseded == [((world.shared_head,), "memory.update_by_id")]
    assert parts == {"withheld": None, "withheld_from_readers": 2}


# Fails when a share's dry run stores the label set, replaces the shared version or writes
# the row's next version, answers other parts than the share it previews, or leaves out the
# pinned rows its share's next version is judged beside.
@pytest.mark.parametrize("outside", [2, None], ids=["counted", "uncounted"])
async def test_a_shares_dry_run_answers_as_the_share_and_stores_nothing(
    world: World,
    unwritten: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    outside: int | None,
) -> None:
    from server.memory.app import disclose_row, pin_guard, update

    async def revise(*a: Any, **kw: Any) -> Any:
        raise AssertionError("a share's dry run stored a revision")

    guarded: list[tuple[str, Any, bool | None]] = []

    async def relabelled(head: Any, columns: Any, *, ch: Any, items_read: bool | None) -> None:
        guarded.append((head.memory_id, dict(columns), items_read))

    monkeypatch.setattr(update, "get_client", lambda: None)
    monkeypatch.setattr(update, "_update_live_row", revise)
    monkeypatch.setattr(pin_guard, "refuse_relabelled", relabelled)
    world.outside = outside
    body = MemoryUpdateByIdInput(
        org=ORG, memory_id="m-kept", per_item_outcome="labelled", dry_run=True
    )
    disclose_row.refuse_without_disclosure(body)
    out = await update.handle_memory_update_by_id(body)
    assert (out.updated, out.dry_run, out.new_version) == (False, True, 0)
    assert out.withheld_from_readers == outside
    assert (out.withheld is None) == (outside is not None)
    if out.withheld is not None:
        assert out.withheld.kept_in is None
    assert world.judged == [((world.shared_head,), "text")]
    assert world.recorded == [] and world.superseded == []
    # The next version it would store, without the kept entry, meets the pin guard with
    # the share's own settlement of its items.
    assert [(memory_id, cols["input_namespaces"], read) for memory_id, cols, read in guarded] == [
        ("m-kept", ["r1#0"], outside is not None)
    ]


# Fails when a share's write judges the row it stores beside the pinned rows without the
# share's own settlement of its items, which says whether the caller reads the set the row
# moves to where the request's scope did not check that set.
@pytest.mark.parametrize("outside", [2, None], ids=["admitted", "not-admitted"])
async def test_a_shares_write_takes_its_settlement_to_the_pin_guard(
    world: World,
    unwritten: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    outside: int | None,
) -> None:
    from server.memory.api.models_crud import MemoryUpdateByIdOutput
    from server.memory.app import update

    revisions: list[dict[str, Any]] = []

    async def revise(input: Any, existing: Any, ch: Any, **kw: Any) -> MemoryUpdateByIdOutput:
        revisions.append(kw)
        return MemoryUpdateByIdOutput(updated=True)

    monkeypatch.setattr(update, "get_client", lambda: None)
    monkeypatch.setattr(update, "_write_revision", revise)
    unwritten["row"] = SimpleNamespace(**vars(_row()), content_sha256="", entities=[])
    world.outside = outside
    out = await update.handle_memory_update_by_id(_input())
    assert out.updated
    (kw,) = revisions
    shared = kw["shared"]
    assert shared.columns == {
        "input_namespaces": ["r1#0"],
        "label_set_id": shared.label.label_set_id,
    }
    assert shared.items_read is (outside is not None)
    # The write, not the share's checks, stores the label set.
    assert world.recorded == []


async def test_a_shares_dry_run_is_refused_as_the_share_is(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run runs the share's checks: past `write_label_max_items` it is refused
    `share_width`, with nothing stored."""
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    world.revised = RevisedRow(items=(ITEM, OTHER), kept=True, person=X, home=T)
    body = MemoryUpdateByIdInput(
        org=ORG, memory_id="m-kept", per_item_outcome="labelled", dry_run=True
    )
    with pytest.raises(PerItemLabelOverLimitError):
        await share.prepare(body, _row())
    assert world.recorded == []


# Fails when the dry run of a share over a read-only row answers a count the share's write
# would then refuse.
async def test_a_shares_dry_run_over_a_locked_row_is_refused_as_its_write_is(
    world: World, unwritten: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    from server.memory.app import update

    monkeypatch.setattr(update, "get_client", lambda: None)
    unwritten["row"] = SimpleNamespace(**vars(_row()), lock_mode="read_only", lock_until=None)
    body = MemoryUpdateByIdInput(
        org=ORG, memory_id="m-kept", per_item_outcome="labelled", dry_run=True
    )
    with pytest.raises(HTTPException) as raised:
        await update.handle_memory_update_by_id(body)
    assert raised.value.status_code == 423
    assert world.recorded == [] and world.superseded == []


# Fails when the dry run of a share of a kept decision, or a kept row tagged a decision, in
# the shadow answers a count the share's write refuses, or when the share itself stores the
# label set before it is refused: a share revises the row where it is stored, and a
# revision of a kind's row stored in a shadow is refused, so the dashboard offers no Share
# on it.
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry-run", "write"])
@pytest.mark.parametrize(
    ("memory_type", "tags"), [("decision", []), ("fact", ["decision"])], ids=["kind", "tagged"]
)
async def test_a_share_of_a_kind_row_in_the_shadow_is_refused_and_stores_nothing(
    world: World,
    unwritten: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    memory_type: str,
    tags: list[str],
    dry_run: bool,
) -> None:
    from server.core.errors import LabelTooWideError
    from server.memory.app import update

    monkeypatch.setattr(update, "get_client", lambda: None)
    unwritten["row"] = SimpleNamespace(
        **{**vars(_row()), "memory_type": memory_type, "tags": tags},
        content_sha256="",
        entities=[],
    )
    body = MemoryUpdateByIdInput(
        org=ORG, memory_id="m-kept", per_item_outcome="labelled", dry_run=dry_run
    )
    with pytest.raises(LabelTooWideError) as raised:
        await update.handle_memory_update_by_id(body)
    assert (raised.value.extra["cause"], raised.value.extra["namespaces"]) == ("record", [])
    assert world.recorded == [] and world.superseded == []


# Fails when a share refused by a check its write runs, a lock on the row's value or a stale
# `if_match_sha256`, has stored the label set of the row's next version, which then serves
# no row: the write stores it right before the row, after every refusal.
@pytest.mark.parametrize("refused", ["locked", "stale"])
async def test_a_share_refused_at_its_write_stores_no_label_set(
    world: World, unwritten: dict[str, Any], monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    from fastapi import HTTPException

    from server.memory.app import update

    @contextlib.asynccontextmanager
    async def hold(*_: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(update, "get_client", lambda: None)
    # A conditional write holds the key's lock while it reads the head again.
    monkeypatch.setattr(update.key_write_lock.key_write_locks, "hold", hold)
    monkeypatch.setattr(update, "key_in_namespace", lambda row: None)
    fields: dict[str, Any] = {
        "content_sha256": "",
        "entities": [],
        "value": "plan",
        "sensitivity": "",
    }
    if refused == "locked":
        fields |= {"lock_mode": "read_only", "lock_until": None}
    unwritten["row"] = SimpleNamespace(**vars(_row()), **fields)
    stale = {"if_match_sha256": "0" * 64} if refused == "stale" else {}
    body = MemoryUpdateByIdInput(org=ORG, memory_id="m-kept", per_item_outcome="labelled", **stale)
    with pytest.raises(HTTPException) as raised:
        await update.handle_memory_update_by_id(body)
    answered = (raised.value.status_code, raised.value.detail["code"])
    assert answered == ((423, "LOCKED") if refused == "locked" else (409, "PRECONDITION_FAILED"))
    assert world.recorded == [] and world.superseded == []


@pytest.mark.parametrize("sent", [None, 9000])
async def test_a_share_keeps_the_rows_cap_unless_it_sends_one(
    world: World, sent: int | None
) -> None:
    """A revision by id stores the cap its input sends, none when it sends none: a share,
    which stores the row as it is, carries the kept row's own. Its input is left as sent."""
    body = _input()
    body.char_limit = sent
    prepared = await share.prepare(body, _row())
    assert prepared is not None and prepared.char_limit == (4000 if sent is None else sent)
    assert body.char_limit == sent


async def test_a_share_whose_readers_cannot_be_counted_answers_withheld(world: World) -> None:
    world.outside = None
    prepared = await share.prepare(_input(), _row())
    assert prepared is not None
    parts = await share.finished(prepared, "memory.update_by_id")
    withheld = parts["withheld"]
    assert parts["withheld_from_readers"] is None and withheld is not None
    assert withheld.kept_in is None and withheld.items is None


async def test_a_share_of_a_row_with_nothing_to_share_answers_as_missing(world: World) -> None:
    """A row that is neither kept nor carries an item holds nothing to share: no check
    runs, and no label set, judgement or cap it did not send is stored."""
    world.revised = RevisedRow(items=(), kept=False, person="", home=T)
    body = _input()
    with pytest.raises(share.NotShared):
        await share.prepare(body, _row(T, "r1#0"))
    assert world.recorded == [] and world.judged == [] and body.char_limit is None


async def test_a_share_by_an_id_that_serves_a_newer_shared_version_stores_nothing(
    world: World, unwritten: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept version stored under the shared version's identity keeps its id, so once a
    newer shared version of the key holds the id too (an unattributed compare-and-set's),
    the id resolves to that version, which carries no item: the share answers as for a
    missing row and stores no revision of it."""
    from server.memory.app import update

    async def revise(*a: Any, **kw: Any) -> Any:
        raise AssertionError("a share with nothing to share stored a revision")

    world.revised = RevisedRow(items=(), kept=False, person="", home=T)
    unwritten["row"] = _row(T, "r1#0")
    monkeypatch.setattr(update, "get_client", lambda: None)
    monkeypatch.setattr(update, "_update_live_row", revise)
    out = await update.handle_memory_update_by_id(_input())
    assert out.updated is False and out.withheld is None
    assert world.recorded == [] and world.judged == [] and world.superseded == []


async def test_a_share_sent_again_over_a_row_it_shared_replaces_what_the_other_name_holds(
    world: World,
) -> None:
    """A share stopped after its revision landed and before the other name's versions
    were retired: the row carries its items and no kept entry, and the resend retires
    them, storing no label set and keeping the row's own label."""
    world.revised = RevisedRow(items=(ITEM,), kept=False, person="", home=T)
    world.person = "y@example.com"
    prepared = await share.prepare(_input(), _row(SHADOW, "r1#0"))
    assert prepared is not None and prepared.columns is None
    assert prepared.label.entries == ("r1#0",) and prepared.label.items == (ITEM,)
    assert prepared.replaced == (world.shared_head,) and world.recorded == []
    parts = await share.finished(prepared, "memory.update_by_id")
    assert world.superseded == [((world.shared_head,), "memory.update_by_id")]
    assert parts == {"withheld": None, "withheld_from_readers": 2}


@pytest.mark.parametrize("kept", [True, False], ids=["kept", "shared_already"])
async def test_a_share_of_a_row_the_request_is_not_served_answers_as_missing(
    world: World, kept: bool
) -> None:
    """A writer of the target whose label scope does not serve the row, a kept one or one
    shared already, learns nothing of it: no check runs, nothing is stored or retired, and
    no answer says the row carries items."""
    world.reads = False
    if not kept:
        world.revised = RevisedRow(items=(ITEM,), kept=False, person="", home=T)
        world.person = "y@example.com"
    with pytest.raises(share.NotShared):
        await share.prepare(_input(), _row() if kept else _row(SHADOW, "r1#0"))
    assert world.judged == [] and world.recorded == [] and world.superseded == []


async def test_a_share_over_a_version_a_person_stands_behind_is_refused(world: World) -> None:
    """A shared version a person pinned or verified is never replaced by a share an agent
    reading as the row's person sends, as memory.set would not replace it: nothing is
    stored, not the label set either."""
    world.protected = True
    with pytest.raises(MemoryProtectedError):
        await share.prepare(_input(), _row())
    assert world.judged == [((world.shared_head,), "text")]
    assert world.recorded == [] and world.superseded == []


@pytest.mark.parametrize(
    ("field", "sent"),
    [
        ("value", "Invoices close on the fifth working day."),
        ("value", []),
        ("tags", ["finance"]),
        ("tags", []),
        ("concepts", ["close_books"]),
        ("concepts", []),
        ("entities", ["invoices"]),
        ("entities", []),
        ("relations", []),
        ("entity_types", {"invoices": "topic"}),
        ("entity_types", {}),
    ],
)
def test_a_share_that_also_changes_what_the_row_says_is_refused(field: str, sent: Any) -> None:
    """The shared row carries the kept row's items, which say nothing of a read the new
    content came from: a share stores the row as it is. A field sent empty replaces the
    row's own too (`tags: []` clears its tags), so it is refused as well."""
    body = MemoryUpdateByIdInput(
        org=ORG, memory_id="m-kept", per_item_outcome="labelled", **{field: sent}
    )
    with pytest.raises(ValidationError) as raised:
        share.refuse_changes(body)
    assert raised.value.extra == {"reason": "share_changes", "field": field}
    assert str(raised.value) == share.SHARE_CHANGES_TEXT.format(field=field)


def test_a_share_with_a_field_sent_as_null_passes() -> None:
    """A field sent as null keeps the row's own, as one left out does."""
    body = MemoryUpdateByIdInput(
        org=ORG, memory_id="m-kept", per_item_outcome="labelled", value=None, tags=None
    )
    share.refuse_changes(body)


def test_a_revision_by_id_takes_no_kept_outcome() -> None:
    """`kept` is no outcome a revision by id acts on: it is refused, never read as
    `auto`."""
    import pydantic

    with pytest.raises(pydantic.ValidationError):
        MemoryUpdateByIdInput(org=ORG, memory_id="m-kept", per_item_outcome="kept")  # type: ignore[arg-type]


@pytest.mark.parametrize("person", ["y@example.com", ""])
async def test_a_row_kept_for_someone_else_answers_as_missing(world: World, person: str) -> None:
    world.person = person
    with pytest.raises(share.NotShared):
        await share.prepare(_input(), _row())
    world.person, world.revised = X, RevisedRow(items=(), kept=True, person="", home=T)
    with pytest.raises(share.NotShared):
        await share.prepare(_input(), _row(SHADOW, label_scope.kept_entry("tok:abc")))
    assert world.recorded == []


async def test_a_row_kept_in_a_personal_collection_is_refused_whatever_the_grants(
    world: World,
) -> None:
    from server.auth.sharing import PERSONAL_PREFIX

    home = f"{PERSONAL_PREFIX}x"
    world.revised = RevisedRow(items=(ITEM,), kept=True, person=X, home=home)
    with pytest.raises(AuthInsufficientError) as raised:
        await share.prepare(_input(), _row(naming.shadow_of(home)))
    assert raised.value.extra["reason"] == "personal_collection"
    assert "doc://plan" not in str(raised.value) and world.recorded == []


async def test_a_row_past_the_width_of_a_share_is_refused_with_a_disclosure_next(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "write_label_max_items", 1)
    world.revised = RevisedRow(items=(ITEM, OTHER), kept=True, person=X, home=T)
    with pytest.raises(PerItemLabelOverLimitError) as raised:
        await share.prepare(_input(), _row())
    e = raised.value
    assert str(e) == PER_ITEM_SHARE_TOO_WIDE_TEXT
    assert e.extra == {
        "reason": "per_item_label_over_limit",
        "cause": "share_width",
        "next_step": PER_ITEM_SHARE_TOO_WIDE_NEXT,
    }
    assert world.recorded == []


@pytest.mark.parametrize("entry", ["user:x@example.com", "user:x@example.com/helper"])
async def test_a_row_with_a_person_entry_from_an_audience_read_is_refused(
    world: World, entry: str
) -> None:
    with pytest.raises(AudiencePersonEntryError) as raised:
        await share.prepare(_input(), _row(SHADOW, "r1#0", entry, label_scope.kept_entry(X)))
    assert str(raised.value) == AUDIENCE_PERSON_ENTRY_TEXT
    assert raised.value.extra == {"reason": "audience_person_entry"}
    assert world.recorded == []


@pytest.fixture
def unwritten(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The row `refuse_unwritten` finds by its id, and the namespace that holds it."""
    import server.memory.store as memory_repo
    from server.memory.app import id_namespace

    found: dict[str, Any] = {"namespace": T, "row": _row()}

    async def namespace_for_id(org: str, memory_id: str, *a: Any, **kw: Any) -> str | None:
        return found["namespace"]

    async def get_by_id(memory_id: str, **kw: Any) -> Any:
        return found["row"]

    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    return found


async def test_a_person_without_write_access_is_refused_on_their_own_kept_row(
    world: World, unwritten: dict[str, Any]
) -> None:
    with pytest.raises(AuthInsufficientError) as raised:
        await share.refuse_unwritten(ORG, "m-kept")
    assert raised.value.extra["reason"] == "writer_required"
    assert "doc://plan" not in str(raised.value)
    # Another person's kept row, and a row the caller cannot read, answer as missing.
    world.person = "y@example.com"
    await share.refuse_unwritten(ORG, "m-kept")
    world.person, unwritten["namespace"] = X, None
    await share.refuse_unwritten(ORG, "m-kept")


async def test_a_person_not_served_their_kept_row_is_answered_as_for_a_missing_row(
    world: World, unwritten: dict[str, Any]
) -> None:
    """Under a `none` ceiling, or a label scope that does not serve the kept row, its
    person reads no such row by its id now, so no 403 confirms it."""
    world.reads = False
    await share.refuse_unwritten(ORG, "m-kept")


async def test_a_share_its_person_cannot_write_and_is_not_served_notes_no_namespace(
    world: World, unwritten: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a share by id that looked the row's namespace up as a viewer, to refuse
    the call there, and refused nothing leaves that namespace noted: the call answers as
    for an id no namespace holds, and its stored answer records no namespace as the
    row's."""
    from server.core import request_work
    from server.memory.app import id_namespace, update
    from server.operations.base import Role

    async def namespace_for_id(
        org: str, memory_id: str, role: Role = Role.VIEWER, **kw: Any
    ) -> str | None:
        if role is not Role.VIEWER:
            return None  # the caller writes no namespace that holds the id
        request_work.note_row_namespace(org, T)
        return T

    noted: list[tuple[str, str] | None] = []

    async def serves(org: str, row: Any) -> bool:
        noted.append(request_work.row_namespace())
        return False

    monkeypatch.setattr(id_namespace, "namespace_for_id", namespace_for_id)
    monkeypatch.setattr(update, "get_client", lambda: None)
    monkeypatch.setattr(labels, "serves", serves)
    request_work.begin()
    out = await update.handle_memory_update_by_id(_input())
    assert out.updated is False
    # The viewer's lookup noted the namespace, and the answer dropped it.
    assert noted == [(ORG, T)]
    assert request_work.row_namespace() is None


async def test_a_row_kept_in_a_personal_collection_is_refused_without_write_access_too(
    world: World, unwritten: dict[str, Any]
) -> None:
    """Whatever the caller's grants: a share never moves a row out of a personal
    collection, so the refusal is the same for a person who cannot write it."""
    from server.auth.sharing import PERSONAL_PREFIX

    world.revised = RevisedRow(items=(ITEM,), kept=True, person=X, home=f"{PERSONAL_PREFIX}x")
    with pytest.raises(AuthInsufficientError) as raised:
        await share.refuse_unwritten(ORG, "m-kept")
    assert raised.value.extra["reason"] == "personal_collection"
