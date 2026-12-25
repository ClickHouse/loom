"""Stewardship under the caller's label scope, over the in-memory table of
test_stewardship_assign: an item whose target the scope hides (a memory stored in the
namespace's derived shadow under a label set the caller does not read, a memory whose row
carries a removal the caller does not hold, or a document whose newest row the label
condition leaves out) is no item to that caller, while the target lives and after it is
deleted. The list leaves it out of its items and its counts, `get` answers `found:
false`, and `assign` and `review` answer as for a key nobody holds and nobody assigned,
so no answer confirms the key. Under the Postgres authority such a head is no head
ClickHouse trails, so the list answers at once rather than 503 for as long as the item
exists."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.datetimes import naive_utc_now
from server.core.errors import LoomServerError, NotFoundError, ValidationError
from server.core.label_scope import LabelScope
from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipAssignOutput,
    StewardshipGetInput,
    StewardshipGetOutput,
    StewardshipReviewInput,
    StewardshipReviewOutput,
)
from server.memory.app import stewardship as app
from tests.unit.principals import acting_as, principal
from tests.unit.test_stewardship_assign import ANA, NS, ORG, SHA, Postgres, _list, _World
from tests.unit.test_stewardship_assign import world as world  # the table and the grants
from tests.unit.test_stewardship_documents import URI, _Library
from tests.unit.test_stewardship_documents import library as library  # the documents

SHADOW = naming.shadow_of(NS)
SET_ID = 7
ENTRY = "r1#0:default_label"
# Bot x's labelled memory, and the shared one the world fixture holds.
KEY, AGENT = "summary", "x"
SLA = ("glossary/sla", "-")
PERSON = principal("writer", org=ORG, namespaces=(NS,), subject=ANA, service_account=False)
# A target as the helpers address it: (target_kind, target_key, agent).
Target = tuple[str, str, str]
SUMMARY: Target = ("memory", KEY, AGENT)
DOCUMENT: Target = ("document", URI, "-")


def _reads(*, label: bool) -> None:
    """A caller that reads r1, and so the shadow's label set and the removal entry, or
    one that reads neither."""

    async def loader(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if label:
            return LabelScope(targets=targets, shadows={SHADOW: (SET_ID,)})
        return LabelScope(targets=targets, unheld={NS: (ENTRY,)})

    label_scope.install(loader)


def _labelled(world: _World, form: str, key: str = KEY) -> None:
    """Bot x's `key`, hidden from a caller who does not read r1 in `form`. In the shadow
    it was first written to the namespace, and the labelled write that followed
    superseded that row: a tombstone newer than the shadow's live row, carrying the
    label of the row it replaced, which every reader reads."""
    if form == "shadow":
        world.holds(key, agent=AGENT, version=8, tombstoned_at=naive_utc_now())
        world.holds(key, agent=AGENT, namespace=SHADOW, label_set_id=SET_ID)
    else:
        world.holds(key, agent=AGENT, reach_removed=[ENTRY])


def _of(target: Target) -> dict[str, Any]:
    kind, key, agent = target
    return {"org": ORG, "namespace": NS, "target_kind": kind, "target_key": key, "agent": agent}


async def _assign(target: Target = SUMMARY, **fields: Any) -> StewardshipAssignOutput:
    return await app.handle_stewardship_assign(StewardshipAssignInput(**_of(target), **fields))


async def _get(target: Target = SUMMARY) -> StewardshipGetOutput:
    return await app.handle_stewardship_get(StewardshipGetInput(**_of(target)))


async def _review(target: Target) -> StewardshipReviewOutput:
    review = StewardshipReviewInput(**_of(target), result="confirmed", if_match_sha256=SHA)
    with acting_as(PERSON):
        return await app.handle_stewardship_review(review)


async def _outcome(call: Awaitable[Any], key: str) -> Any:
    """A refusal by its type and its message, else the answer, with `key` as `<key>`."""
    try:
        answer = await call
    except LoomServerError as e:
        return (type(e).__name__, e.message.replace(key, "<key>"))
    return answer.model_dump()


async def _answers(target: Target) -> list[Any]:
    """What `get`, each form of `assign` and `review` answer for `target`."""
    key = target[1]
    return [
        await _outcome(_get(target), key),
        await _outcome(_assign(target, review_every_days=60), key),
        await _outcome(_assign(target, steward=ANA, review_every_days=60), key),
        await _outcome(_assign(target, steward=""), key),
        await _outcome(_assign(target, review_every_days=0), key),
        await _outcome(_review(target), key),
    ]


async def _as_absent(target: Target, absent: Target) -> None:
    """Every op answers `target` as it answers `absent`, a key nobody holds and nobody
    assigned: `get` with `found: false`, an assign that puts it under stewardship with
    a 404, a review with a 422."""
    hidden = await _answers(target)
    assert hidden == await _answers(absent)
    assert hidden[0] == StewardshipGetOutput(found=False).model_dump()
    assert hidden[1] == ("NotFoundError", f"no live {target[0]} <key> in team")
    assert hidden[5][1].startswith("<key> is not under stewardship")


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
@pytest.mark.parametrize("form", ["shadow", "removal"])
async def test_an_item_whose_memory_the_callers_label_scope_hides_is_no_item(
    world: _World, form: str, deleted: bool
) -> None:
    """Fails when an item is derived for a hidden target: the list would name bot x's
    key to a caller `memory.get` answers `found: false`, and an assign or a review would
    tell an assigned hidden key from one nobody holds. A deleted memory's tombstone
    carries its label, so the item stays hidden once its memory is gone, while a deleted
    memory every reader read reads `missing` to all of them."""
    _labelled(world, form)
    _reads(label=True)
    await _assign(("memory", *SLA), steward=ANA, review_every_days=90)
    assert (await _assign(steward=ANA, review_every_days=90)).changed
    state = "never_reviewed"
    if deleted:
        world.deletes(SLA[0])
        world.deletes(KEY, agent=AGENT, namespace=SHADOW if form == "shadow" else NS, version=9)
        state = "missing"
    listed = await _list()
    assert [(i.target_key, i.agent, i.state) for i in listed.items] == [
        (*SLA, state),
        (KEY, AGENT, state),
    ]
    assert (listed.counts.total, listed.counts.by_state) == (2, {state: 2})
    rows = list(world.rows)

    _reads(label=False)
    listed = await _list()
    assert [(i.target_key, i.state) for i in listed.items] == [(SLA[0], state)]
    assert listed.counts.model_dump() == {
        "total": 1,
        "by_state": {state: 1},
        "by_problem": {},
        "nobody_to_act": 0,
    }
    await _as_absent(SUMMARY, ("memory", "absent/key", AGENT))
    assert world.rows == rows, "a caller the target is hidden from wrote over its item"

    _reads(label=True)
    item = (await _get()).item
    assert item is not None and (item.steward, item.review_every_days) == (ANA, 90)


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
async def test_an_item_whose_document_the_callers_label_scope_hides_is_no_item(
    world: _World, library: _Library, deleted: bool
) -> None:
    """A document whose newest row the label condition leaves out, live or deleted,
    is no item either, and no marks or drafts are read of it."""
    await _assign(DOCUMENT, steward=ANA, review_every_days=90)
    if deleted:
        library.delete()
    library.hidden = {URI}
    asked = len(library.drafts_asked)
    listed = await _list()
    assert (listed.items, listed.counts.total) == ([], 0)
    await _as_absent(DOCUMENT, ("document", "handbook/absent.md", "-"))
    assert len(library.drafts_asked) == asked, "drafts were read of a hidden document"
    library.hidden = set()
    item = (await _get(DOCUMENT)).item
    assert item is not None and item.state == ("missing" if deleted else "never_reviewed")


async def test_a_hidden_document_reads_no_marks(
    world: _World, library: _Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the marks of a hidden document are read: a failed count would note
    `open_marks_unread` on a `get` that a key nobody assigned answers with no read."""
    await _assign(DOCUMENT, steward=ANA, review_every_days=90)
    asked: list[list[str]] = []

    async def open_counts(org: str, ns: str, uris: list[str]) -> dict[str, int]:
        asked.append(list(uris))
        return {}

    monkeypatch.setattr(app.marks_read, "open_counts", open_counts)
    library.hidden = {URI}
    assert (await _get(DOCUMENT)).found is False
    assert (await _list()).items == []
    assert asked == []


async def test_a_pass_with_no_caller_counts_no_item_stored_in_the_shadow(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reminder pass has no caller and reads the plain filter, which reads no shadow:
    an item whose memory is stored in the shadow is left out of what it counts, never
    counted `missing` for a live memory, and one whose row carries a removal is counted."""
    _labelled(world, "shadow")
    _labelled(world, "removal", "removed")
    _reads(label=True)
    await _assign(steward=ANA, review_every_days=90)
    await _assign(("memory", "removed", AGENT), steward=ANA, review_every_days=90)
    monkeypatch.setattr(label_scope, "_loader", None)
    derived = await app.attention(ORG, NS, naive_utc_now())
    assert [(i.target_key, i.state) for i in derived.items] == [("removed", "never_reviewed")]
    assert derived.by_state == {"never_reviewed": 1}


@pytest.mark.parametrize("deleted", [False, True], ids=["live", "deleted"])
async def test_a_head_the_callers_label_scope_hides_asks_no_retry_under_the_postgres_authority(
    world: _World, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    """Under the Postgres authority the head of a key whose removal the caller does not
    hold is the authority's head, which `live_revisions` serves no row for. Fails when
    that head counts as one ClickHouse trails: the list would answer 503 for as long as
    the item exists. The caller who holds the removal reads the item; the other is
    served no item, at the first read, and a deleted head stays hidden from it."""
    _reads(label=True)
    await _assign(("memory", *SLA), steward=ANA, review_every_days=90)
    postgres = Postgres(monkeypatch)
    (head,) = postgres.heads.values()
    head["reach_removed"] = [ENTRY]
    if deleted:
        head.update(tombstoned_at=naive_utc_now(), version=9)
    state = "missing" if deleted else "never_reviewed"
    assert [i.state for i in (await _list()).items] == [state]
    _reads(label=False)
    before = len(postgres.ch.calls)
    listed = await _list()
    assert (listed.items, listed.counts.total) == ([], 0)
    assert len(postgres.ch.calls) - before == 1, "the hidden head was read again as unsettled"
    assert (await _get(("memory", *SLA))).found is False
    with pytest.raises(NotFoundError, match="no live memory glossary/sla in team"):
        await _assign(("memory", *SLA), review_every_days=60)
    with pytest.raises(ValidationError, match="glossary/sla is not under stewardship"):
        await _review(("memory", *SLA))
