"""`profile.render` serves the sections that carry per-item content as the request's
per-item scope says.

The statement reads every section the caller's per-item check admits, with no collection
limit, and the scope's rows mode decides which of them it serves: under `own` a section
whose label set carries items only when the caller wrote it, under `none` none of them, and
under a limit that refuses the caller none another writer wrote whose set carries a refused
document, nor, when the limits cannot be read, one whose set carries any. The sections it
leaves out are counted in the scope's `include_per_item` entry by the documents their label
sets carry, each once, as every read counts a memory it leaves out; the entry names the
caller's own such sections it served, and a failed read of the limits names no count.
Every served section is noted for the run's record of its reads. The profile layer of
`memory.stack` and the profile section of `context.pack` run the same render. The session
primer renders the profile under the scope the connection's `?include_per_item=` resolves
to, so it inlines a section labelled with another writer's per-item content, and the
caller's own kept one, as the connection asks, and ends with a line counting what it left
out and one naming the caller's own inlined sections that carry items.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.auth.namespace_labels import ShadowSet, ShadowSets
from server.core import label_scope, per_item_scope, request_work
from server.core.diagnostics import private_work
from server.core.label_scope import ItemRef, LabelScope
from server.core.naming import shadow_of
from server.core.per_item_scope import (
    BULK_LIMIT,
    RECALL_LIMIT,
    Items,
    Limit,
    PerItemScope,
    Rows,
)
from server.identity.app import per_item_limits
from server.knowledge.app import item_check
from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_lifecycle import MemoryStackInput
from server.memory.api.models_profile import ProfileRenderInput, ProfileRenderOutput
from server.memory.app import context_pack, labels, run_reads, stack
from server.memory.app.profile import handle_profile_render
from server.memory.app.provenance import writer_actor
from server.transport import mcp_primer
from tests.unit.ch_fake import Answer, RecordingCH
from tests.unit.principals import acting_as, principal

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
CALLER = principal(org=ORG, namespaces=(NS,), subject="sa:reader")
OTHER = "agent:other"
# Set 7 names a namespace alone. Set 8 carries items every one of whose lists admits the
# caller, on a row another writer labelled; set 9 carries them too, on the caller's own row
# kept for them.
PLAIN, LABELLED, KEPT = 7, 8, 9
# A document copied by the collection `docs`.
DOC = ItemRef("acl-" + "a" * 24, "https://docs.example.com/plan")


def _doc(set_id: int) -> ItemRef:
    """The document the label set `set_id` carries: each set its own, in `docs`."""
    return replace(DOC, source_uri=f"{DOC.source_uri}-{set_id}")


def _me() -> str:
    """The caller's writer actor, which their own rows carry."""
    with acting_as(CALLER):
        return writer_actor()


ME = _me()
SCOPE = LabelScope(
    targets=(NS,),
    shadows={SHADOW: (PLAIN, LABELLED, KEPT)},
    per_item={SHADOW: frozenset({LABELLED, KEPT})},
)


def _row(key: str, namespace: str, label_set_id: int, actor: str) -> dict[str, Any]:
    return {
        "memory_key": key,
        "agent": "bot",
        "value": f'"{key} text"',
        "memory_id": f"id-{key}",
        "namespace": namespace,
        "actor": actor,
        "label_set_id": label_set_id,
        "reach_removed": [],
    }


ROWS = [
    _row("launch", SHADOW, LABELLED, OTHER),
    _row("notes", SHADOW, KEPT, ME),
    _row("persona", NS, 0, OTHER),
    _row("style", SHADOW, PLAIN, OTHER),
]


def _store(
    monkeypatch: pytest.MonkeyPatch,
    answer: Answer,
    recall: Limit = "any",
    sets: Iterable[int] = (PLAIN, LABELLED, KEPT),
    carried: Iterable[int] = (LABELLED, KEPT),
) -> RecordingCH:
    """A loader that answers `SCOPE`, a store whose profile read answers `answer`, and
    whose read of the label sets the shadow's sections carry answers `sets`, and the
    collection `docs`, whose `recall_per_item` is `recall`; of the shadow's sets the loader
    holds, `carried` carry items."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return SCOPE

    async def items_of_sets(org: str, wanted: Any) -> dict:
        return {pair: (1, (_doc(pair[1]),)) for pair in wanted}

    async def collections(org: str, mirrors: Any) -> dict[str, str]:
        return {m: "docs" for m in mirrors}

    async def limits(org: str, names: Any) -> dict:
        return {n: {RECALL_LIMIT: recall, BULK_LIMIT: "any"} for n in names}

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        held = tuple(ShadowSet(i, (f"n{i}#1",), 10 * i, 1) for i in carried)
        return {s: ShadowSets((ShadowSet(PLAIN, ("ops#1",)), *held)) for s in shadows}

    client = (
        RecordingCH(strict=False)
        .on("DISTINCT label_set_id", [{"label_set_id": i} for i in sets])
        .on("memory_type = 'profile'", answer)
    )
    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    monkeypatch.setattr(labels, "items_of_sets", items_of_sets)
    monkeypatch.setattr(item_check, "collections_of", collections)
    monkeypatch.setattr(per_item_limits, "limits_for", limits)
    return client


def _statement(client: RecordingCH) -> Any:
    """The render's one read of the sections."""
    (render,) = [s for s in client.calls if "FROM loom.memory FINAL" in s.sql]
    return render


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    return _store(monkeypatch, lambda *_: list(ROWS))


def _counting(rows: Rows) -> PerItemScope:
    return PerItemScope(Items.NONE, rows, own_actor=ME, counts=True)


async def _render(
    scope: PerItemScope, labels: list[str] | None = None
) -> tuple[ProfileRenderOutput, Any]:
    """The render under `scope`, and its `include_per_item` entry."""
    with per_item_scope.bound(scope):
        out = await handle_profile_render(
            ProfileRenderInput(org=ORG, namespace=NS, agent="bot", labels=labels)
        )
        return out, per_item_scope.applied_entry()


@pytest.mark.parametrize(
    ("rows", "labels", "left_out", "own"),
    [
        (Rows.OWN, ["notes", "persona", "style"], 1, ["notes"]),
        (Rows.NONE, ["persona", "style"], 2, []),
        (Rows.ADMITTED, ["launch", "notes", "persona", "style"], 0, ["notes"]),
    ],
)
async def test_the_rows_mode_decides_which_sections_that_carry_items_are_served(
    ch: RecordingCH, rows: Rows, labels: list[str], left_out: int, own: list[str]
) -> None:
    out, entry = await _render(_counting(rows))
    assert out.labels == labels and out.section_count == len(labels)
    assert entry is not None and entry.left_out == left_out
    assert entry.served == {
        "items": "none",
        "rows": rows.value,
        **({"own_sections": own} if own else {}),
    }


async def test_the_statement_reads_every_section_the_check_admits(ch: RecordingCH) -> None:
    """Whatever the mode, so what it leaves out is counted from the same read."""
    await _render(_counting(Rows.NONE))
    render = _statement(ch)
    assert {LABELLED, KEPT} <= set(render.params["ls_l0"]) and SHADOW in render.params["lk_n"]
    assert "label_set_id" in render.sql.split("FROM", 1)[0]


# The label sets the shadow's sections carry, as the render checks them.
SECTION_SETS = (PLAIN, LABELLED, KEPT)
CHECKED = frozenset((SHADOW, i) for i in SECTION_SETS)
# More sets than one shadow's term binds: the read is cut, so none is named.
PAST_BOUND = range(1, label_scope.SHADOW_IDS_BOUND_MAX + 1)
Loaded = tuple[Items, Rows, bool, bool, frozenset[tuple[str, int]] | None]
# Every load reads every row the check admits, whatever rows the request serves.
ADMITTED = Rows.ADMITTED


@pytest.mark.parametrize(
    ("scope", "sets", "carried", "loaded"),
    [
        (_counting(Rows.OWN), SECTION_SETS, True, (Items.ADMITTED, ADMITTED, False, True, CHECKED)),
        (
            _counting(Rows.NONE),
            SECTION_SETS,
            True,
            (Items.ADMITTED, ADMITTED, False, True, CHECKED),
        ),
        (_counting(Rows.OWN), PAST_BOUND, True, (Items.ADMITTED, ADMITTED, False, True, None)),
        (_counting(Rows.OWN), (), True, (Items.NONE, ADMITTED, True, False, None)),
        (_counting(Rows.OWN), SECTION_SETS, False, (Items.NONE, ADMITTED, True, False, None)),
        (
            PerItemScope(Items.ADMITTED, Rows.ADMITTED, own_actor=ME, counts=True),
            SECTION_SETS,
            True,
            (Items.ADMITTED, ADMITTED, True, False, None),
        ),
        (per_item_scope.UNBOUND, SECTION_SETS, True, (Items.NONE, ADMITTED, False, False, None)),
    ],
    ids=[
        "own",
        "none",
        "own, sets past the bound",
        "own, no labelled section",
        "own, no set that carries items",
        "true",
        "unbound",
    ],
)
async def test_a_scope_that_serves_no_document_checks_the_sections_items_alone(
    scope: PerItemScope,
    sets: Iterable[int],
    carried: bool,
    loaded: Loaded,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under `own` and `none` a check under the request's scope would admit no item, so
    the label scope is loaded under one bound to check the items of the label sets the
    shadow's sections carry alone, or of every set when they carry more than a term binds,
    which counts nothing and marks nothing; a scope that serves documents, one whose
    shadow holds no labelled section, or no set that carries items, which reads no
    section's sets, or no bound request loads it as bound."""
    seen: list[Loaded] = []

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        held = per_item_scope.current()
        seen.append((held.items, held.rows, held.counts, held.checks_rows, held.checked_sets))
        return SCOPE

    client = _store(
        monkeypatch,
        lambda *_: list(ROWS),
        sets=sets,
        carried=(LABELLED, KEPT) if carried else (),
    )
    monkeypatch.setattr(label_scope, "_loader", load)
    await _render(scope)
    assert seen == [loaded]
    read = [s for s in client.calls if "DISTINCT label_set_id" in s.sql]
    reads_sets = scope.counts and scope.items is Items.NONE and carried
    assert [s.params["shadow"] for s in read] == ([SHADOW] if reads_sets else [])


async def test_label_state_that_cannot_be_read_leaves_the_check_to_the_load(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The load reads the shadow's sets again and reports the failure itself, so the
    render reads its sections' sets as when one carries items."""

    async def unread(org: str, shadows: Any) -> dict[str, ShadowSets]:
        raise RuntimeError("the label store is down")

    monkeypatch.setattr(namespace_labels, "shadow_sets", unread)
    await _render(_counting(Rows.OWN))
    assert [s for s in ch.calls if "DISTINCT label_set_id" in s.sql]


async def test_a_render_that_checks_its_sections_records_no_set_it_did_not_serve(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The render at `none` loads its label scope to check the items of the shadow's
    sections, which lets in the sets that carry them, and leaves those sections out. A
    stack row of the same reply noted without its label set records every set the request
    reads there: none that carries items, so the record holds no item and no entry of a
    section left out."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        # As the loader answers: the sets that carry items only under a check of them.
        checked = per_item_scope.current().items is Items.ADMITTED
        found = SCOPE if checked else LabelScope(targets=(NS,), shadows={SHADOW: (PLAIN,)})
        namespace_labels._note_taken(found)
        return found

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        held = (
            ShadowSet(PLAIN, ("ops#1",)),
            ShadowSet(LABELLED, ("launch#1",), 81, 1),
            ShadowSet(KEPT, ("notes#1",), 91, 1),
        )
        return {s: ShadowSets(held) for s in shadows}

    async def removal_holders(org: str, targets: Any) -> set[tuple[str, int]]:
        return set()

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "removal_holders", removal_holders)
    with request_work.collect_served() as served:
        out, _entry = await _render(_counting(Rows.NONE))
        # A pinned row of the pack's memory stack, whose statement selects no label set.
        request_work.note_served_row(SHADOW, label_set_id=None, reach_removed=[])
    assert out.labels == ["persona", "style"]
    entries, item_sets = await run_reads.label_entries(ORG, served, op="profile.render")
    assert item_sets == set()
    assert {e.namespace for e in entries} == {"ops"}


RECALL_CLAMPED = replace(_counting(Rows.ADMITTED), clamp=frozenset({RECALL_LIMIT}))


@pytest.mark.parametrize(
    ("recall", "found", "served", "counted"),
    [
        # `off` refuses an agent: another writer's section of a refused set is left out,
        # and the caller's own is served.
        ("off", ROWS, ["notes", "persona", "style"], (RECALL_LIMIT, 1)),
        # The limit is named the same whether or not a section of a refused set matched.
        ("off", ROWS[2:], ["persona", "style"], (RECALL_LIMIT, 0)),
        # `any` refuses no one.
        ("any", ROWS, ["launch", "notes", "persona", "style"], (None, 0)),
    ],
)
async def test_under_a_limit_another_writers_section_of_a_refused_set_is_left_out(
    monkeypatch: pytest.MonkeyPatch,
    recall: Limit,
    found: list[dict[str, Any]],
    served: list[str],
    counted: tuple[str | None, int],
) -> None:
    """The statement reads every writer's section of a refused set, and the render leaves
    out the others' and counts the documents they carry."""
    client = _store(monkeypatch, lambda *_: list(found), recall)
    out, entry = await _render(RECALL_CLAMPED)
    render = _statement(client)
    assert {LABELLED, KEPT} <= set(render.params["ls_l0"]) and "ls_o" not in render.params
    assert out.labels == served
    assert entry is not None and (entry.setting, entry.left_out) == counted


@pytest.mark.parametrize(("scope", "left_out"), [(RECALL_CLAMPED, 1), (_counting(Rows.OWN), 2)])
async def test_a_section_a_limit_leaves_out_counts_the_refused_documents_alone(
    monkeypatch: pytest.MonkeyPatch, scope: PerItemScope, left_out: int
) -> None:
    """Fails when a section a limit leaves out counts a document of a collection the limit
    does not refuse, whose copy the caller is served, where a memory read under the limit
    counts the refused documents alone; or when one the rows mode leaves out counts fewer
    than every document its set carries."""
    wiki = ItemRef("acl-" + "b" * 24, "https://wiki.example.com/terms")

    async def items_of_sets(org: str, wanted: Any) -> dict:
        return {pair: (1, (_doc(pair[1]), wiki)) for pair in wanted}

    async def collections(org: str, mirrors: Any) -> dict[str, str]:
        return {m: "wiki" if m == wiki.mirror else "docs" for m in mirrors}

    async def limits(org: str, names: Any) -> dict:
        return {
            n: {RECALL_LIMIT: "any" if n == "wiki" else "off", BULK_LIMIT: "any"} for n in names
        }

    _store(monkeypatch, lambda *_: list(ROWS))
    monkeypatch.setattr(labels, "items_of_sets", items_of_sets)
    monkeypatch.setattr(item_check, "collections_of", collections)
    monkeypatch.setattr(per_item_limits, "limits_for", limits)
    out, entry = await _render(scope)
    assert out.labels == ["notes", "persona", "style"]
    assert entry is not None and entry.left_out == left_out


async def test_a_failed_read_of_the_limits_leaves_out_other_writers_sections_uncounted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a failed read of the collection limits fails the render, which the primer
    and the pack then serve with no profile at all; when it serves another writer's section
    of a set no limit was read for; when the answer names a count or reads as verified; or
    when it reads the left-out sections' documents again to count none behind no count."""
    from server.memory.app import profile

    unverified: list[bool] = []
    asked: list[set[Any]] = []

    async def unread(org: str, names: Any) -> dict:
        raise RuntimeError("the limits are unread")

    async def items_of_sets(org: str, wanted: Any) -> dict:
        asked.append(set(wanted))
        return {pair: (1, (_doc(pair[1]),)) for pair in wanted}

    _store(monkeypatch, lambda *_: list(ROWS))
    monkeypatch.setattr(per_item_limits, "limits_for", unread)
    monkeypatch.setattr(labels, "items_of_sets", items_of_sets)
    monkeypatch.setattr(profile, "note_answered_unverified", lambda: unverified.append(True))
    out, entry = await _render(RECALL_CLAMPED)
    assert out.labels == ["notes", "persona", "style"]
    assert entry is not None and (entry.setting, entry.left_out) == (None, None)
    assert unverified == [True] and len(asked) == 1


@pytest.mark.parametrize("layer", ["stack", "pack"])
async def test_a_failed_read_of_the_limits_marks_a_render_run_in_private_work(
    monkeypatch: pytest.MonkeyPatch, layer: str
) -> None:
    """`memory.stack` and `context.pack` run their profile render as private work under a
    plan that binds a mirror (`run_checked_stack`, `run_checked_pack`). Fails when that
    private work drops the mark of a failed read of the collection limits
    (`profile._refused_sets`): the render leaves out another writer's section of a set
    that carries items, so the answer is the server's."""

    async def unread(org: str, names: Any) -> dict:
        raise RuntimeError("the limits are unread")

    _store(monkeypatch, lambda *_: list(ROWS))
    monkeypatch.setattr(per_item_limits, "limits_for", unread)
    bag = request_work.RequestWork()
    with request_work.bind(bag), per_item_scope.bound(RECALL_CLAMPED), private_work():
        if layer == "stack":
            fill = stack._StackFill(budget=10_000)
            await stack._stack_profile(MemoryStackInput(org=ORG, namespace=NS, agent="bot"), fill)
            (entry,) = fill.entries
            served = entry.value
        else:
            pack = context_pack._PackState(ContextPackInput(org=ORG, namespace=NS, agent="bot"), {})
            await context_pack._pack_profile(pack)
            served = pack.sections["profile"]
    assert "persona" in served and "launch" not in served
    assert bag.answered_unverified


async def test_the_label_scope_is_loaded_for_every_row_with_no_limit(
    ch: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the label scope is loaded under the rows the request serves rather than
    every row, where the statement could neither read nor count the sections the rows
    mode leaves out; when it is loaded under the request's limit, whose load counts the
    refused documents of every labelled memory of the namespace (`LabelScope.left_out`)
    rather than the sections left out; or when a check that failed in the load leaves the
    request's count exact."""
    loads: list[tuple[Rows, frozenset[str]]] = []
    failed = False

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        loads.append((label_scope.request_mode(), per_item_scope.current().clamp))
        if failed:
            per_item_scope.note_uncounted()
        return SCOPE

    monkeypatch.setattr(label_scope, "_loader", load)
    await _render(_counting(Rows.NONE))
    await _render(RECALL_CLAMPED)
    assert loads == [(Rows.ADMITTED, frozenset())] * 2
    failed = True
    _out, entry = await _render(_counting(Rows.OWN))
    assert entry is not None and entry.left_out is None


def _carrying(found: dict[int, tuple[ItemRef, ...]] | None) -> Any:
    """A read of the items each label set carries that answers `found`, by set (none for a
    set it lacks), or that fails when `found` is None."""

    async def items_of_sets(org: str, wanted: Any) -> dict:
        if found is None:
            raise RuntimeError("the item sets are unread")
        return {pair: (1, found.get(pair[1], ())) for pair in wanted}

    return items_of_sets


@pytest.mark.parametrize(
    ("found", "left_out"),
    [
        # Both sections carry DOC, and so does a memory the request left out elsewhere.
        ({LABELLED: (DOC,), KEPT: (DOC,)}, 1),
        ({LABELLED: (DOC,), KEPT: (DOC, _doc(KEPT))}, 2),
        (None, None),
    ],
    ids=["one document", "two documents", "items unread"],
)
async def test_the_sections_left_out_count_by_the_documents_they_carry(
    found: dict[int, tuple[ItemRef, ...]] | None,
    left_out: int | None,
    ch: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the render counts the sections it leaves out by their ids, where every
    other read counts a memory it leaves out by the documents it carries: under `none` the
    two sections that carry DOC, beside a memory of the request left out that carries DOC
    too, would count three where the caller's access admits one document. A failed read of
    the sets' items names no count."""
    monkeypatch.setattr(labels, "items_of_sets", _carrying(found))
    with per_item_scope.bound(_counting(Rows.NONE)):
        per_item_scope.note_rows_left_out(
            frozenset({per_item_scope.left_out_key(DOC.mirror, DOC.source_uri)})
        )
        out = await handle_profile_render(ProfileRenderInput(org=ORG, namespace=NS, agent="bot"))
        entry = per_item_scope.applied_entry()
    assert out.labels == ["persona", "style"]
    assert entry is not None and entry.left_out == left_out


async def test_only_the_asked_sections_are_counted(ch: RecordingCH) -> None:
    out, entry = await _render(_counting(Rows.NONE), labels=["launch", "persona"])
    assert out.labels == ["persona"] and entry is not None and entry.left_out == 1
    _out, entry = await _render(_counting(Rows.NONE), labels=["persona"])
    assert entry is not None and entry.left_out == 0


async def test_each_section_served_is_noted_with_its_label_columns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the render notes no section for the run's record, which then takes every
    set the wider scope let in (another writer's per-item set among them), or notes a
    section it leaves out or the call did not ask for."""
    rows = [{**r, "reach_removed": []} for r in ROWS]
    rows[2]["reach_removed"] = ["r1#0:hr"]
    _store(monkeypatch, lambda *_: rows)

    async def noted(labels: list[str] | None = None) -> request_work.Served:
        with request_work.collect_served() as served:
            await _render(_counting(Rows.OWN), labels)
        return served

    served = await noted()
    assert served.label_sets == {(SHADOW, KEPT), (SHADOW, PLAIN)}
    assert (served.namespaces, served.removals) == ({NS}, {"r1#0"})
    assert not served.fallback_shadows and not served.fallback_targets
    asked = await noted(["persona"])
    assert (asked.label_sets, asked.removals) == (set(), {"r1#0"})


async def test_outside_a_bound_request_no_section_that_carries_items_is_served(
    ch: RecordingCH,
) -> None:
    out, entry = await _render(per_item_scope.UNBOUND)
    assert out.labels == ["persona", "style"] and entry is None


async def test_each_served_section_is_noted_for_the_runs_record(ch: RecordingCH) -> None:
    with request_work.collect_served() as served:
        await _render(_counting(Rows.OWN))
    assert served.label_sets == {(SHADOW, PLAIN), (SHADOW, KEPT)} and served.namespaces == {NS}
    with request_work.collect_served() as served:
        await _render(_counting(Rows.NONE))
    assert served.label_sets == {(SHADOW, PLAIN)}


async def test_a_caller_without_a_writer_names_no_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under `admitted` a served section that carries items and has no writer is not the
    own section of a caller that has none either."""
    _store(monkeypatch, lambda *_: [_row("unsigned", SHADOW, LABELLED, "")])
    out, entry = await _render(PerItemScope(Items.NONE, Rows.ADMITTED, own_actor="", counts=True))
    assert out.labels == ["unsigned"]
    assert entry is not None and "own_sections" not in entry.served


async def test_the_stack_and_the_pack_leave_out_a_section_and_count_it_once(
    ch: RecordingCH,
) -> None:
    """`memory.stack`'s profile layer runs the render: under `none` it leaves out the
    sections that carry items, and a pack whose profile section and memory stack both
    render the profile counts each of them once."""
    fill = stack._StackFill(budget=10_000)
    pack = context_pack._PackState(ContextPackInput(org=ORG, namespace=NS, agent="bot"), {})
    with per_item_scope.bound(_counting(Rows.NONE)):
        await stack._stack_profile(MemoryStackInput(org=ORG, namespace=NS, agent="bot"), fill)
        by_stack = per_item_scope.applied_entry()
        await context_pack._pack_profile(pack)
        entry = per_item_scope.applied_entry()
    (layer,) = fill.entries
    assert "## persona" in layer.value and "## notes" not in layer.value
    assert fill.section_counts["profile"] == 2
    assert 'label="notes"' not in pack.sections["profile"]
    assert by_stack is not None and by_stack.left_out == 2
    assert entry is not None and entry.left_out == 2


async def test_a_statement_that_fails_names_no_count(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_: Any) -> list[dict[str, Any]]:
        raise RuntimeError("the store is down")

    _store(monkeypatch, fail)
    with per_item_scope.bound(_counting(Rows.OWN)):
        with pytest.raises(RuntimeError):
            await handle_profile_render(ProfileRenderInput(org=ORG, namespace=NS, agent="bot"))
        entry = per_item_scope.applied_entry()
    assert entry is not None and entry.left_out is None


def _section(key: str) -> str:
    return f'<section label="{key}">{key} text</section>'


ONE_LEFT_OUT = (
    "Profile sections that carry 1 per-item document were left out; "
    "`profile.render` (via loom_op) serves them."
)
TWO_LEFT_OUT = (
    "Profile sections that carry 2 per-item documents were left out; "
    "`profile.render` (via loom_op) serves them."
)
OWN_NOTES = (
    "Your profile section 'notes' carries restricted items: inlining it is a per-item read, "
    "so this session's writes carry those items too, and readers the items' access lists "
    "leave out cannot read those writes. To end that, reconnect with `include_per_item=false` "
    "in the connection URL, or delete the section and reconnect; the writes of a session that "
    "does not inline it stop carrying those items once 8h have passed since it was last "
    "inlined."
)


@pytest.mark.parametrize(
    ("sent", "inlined", "ending"),
    [
        (None, ["notes", "persona", "style"], f"{ONE_LEFT_OUT}\n\n{OWN_NOTES}"),
        ("own", ["notes", "persona", "style"], f"{ONE_LEFT_OUT}\n\n{OWN_NOTES}"),
        (False, ["persona", "style"], TWO_LEFT_OUT),
        (True, ["launch", "notes", "persona", "style"], f"delivered.\n\n{OWN_NOTES}"),
    ],
    ids=["nothing", "own", "false", "true"],
)
async def test_the_primer_inlines_a_labelled_and_a_kept_section_as_the_connection_asks(
    sent: per_item_scope.Sent,
    inlined: list[str],
    ending: str,
    ch: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another writer's labelled section only at `true`; the caller's own kept section
    unless the connection asks for none; a line counting what was left out, and one naming
    the caller's own inlined section that carries items."""
    import server.identity.app.namespace_classification as classification

    async def standard(org: str, namespace: str) -> bool:
        return False

    monkeypatch.setattr(classification, "is_restricted", standard)
    per_item_scope.bind_connection(sent)
    with acting_as(CALLER):
        text = await mcp_primer._profile_section(
            CALLER, {"org": ORG, "namespace": NS, "agent": "bot"}, toolset="core"
        )
    assert [k for k in ("launch", "notes", "persona", "style") if _section(k) in text] == inlined
    assert text.endswith(ending)
