"""The rows a request serves (`per_item_scope.rows_served`) decide the keys
`memory.bulk_get` answers and the rows the two key reads behind an evidence export and
`memory.backlinks` judge (`reads.hidden_keys`, `reads.withheld_writer_keys`): `own` serves
the caller's own rows that carry per-item entries, by the writer each row names, and `none`
serves none. A bulk key whose row is left out answers as missing. `memory.bulk_get`,
`memory.keys` and an export answer the count their label scopes take of the rows they leave
out (`per_item_scope.counting_rows`), an edge page the same whether or not it read a link;
`memory.get` and `memory.search` too, 0 when nothing is left out, whichever key or query
was asked.
An export's chunk statement, on a table that names no writer, binds a set that carries
items only where the request serves rows of it, under `own`, and under `true` for a set a
collection limit leaves to the caller's own rows, with its chunks kept to those rows; the
key reads serve the caller's own rows of such a set too."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from functools import partial
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import label_scope, per_item_scope, request_work
from server.core.label_scope import LabelScope
from server.core.per_item_scope import BULK_LIMIT, Items, PerItemScope, Rows
from server.memory.api.models_bulk import MemoryBulkGetInput
from server.memory.api.models_crud import MemoryGetInput, MemoryGetOutput, MemoryKeysInput
from server.memory.api.models_evidence_transfer import MemoryExportEvidenceInput
from server.memory.app import evidence_transfer, per_item_marks, query
from server.memory.app.link_ends import Ends
from server.memory.store import reads
from server.memory.store.rows import MemoryRow, _hydrate
from server.observability import audit
from tests.unit.ch_fake import RecordingCH

SHADOW = "team~derived"
ME, OTHER = "sa:x", "sa:w"
# The caller reads set 7 of the shadow, and set 9, whose items its per-item check admits.
SCOPE = LabelScope(
    targets=("team",),
    shadows={SHADOW: (7, 9)},
    per_item={SHADOW: frozenset({9})},
    own_actor=ME,
    org="acme",
)
# The scope the loader takes under `own`: set 9, which holds a row the caller wrote, is
# read on the caller's own rows alone.
OWN_SCOPE = replace(SCOPE, shadows={SHADOW: (7,)}, per_item={}, own_only={SHADOW: frozenset({9})})
# The scope the loader takes under `none`, whose rows hold no set that carries items: set 9
# is no readable set, and no writer is bound.
NONE_SCOPE = replace(SCOPE, shadows={SHADOW: (7,)}, per_item={}, own_actor="")
# The address of set 9's document, which a scope taken under rows other than `admitted`
# counts as left out (`namespace_labels._note_taken`).
DOC = per_item_scope.left_out_key("acl-" + "a" * 24, "https://docs.example.com/p")
# The scope the loader takes under `true` when the bulk limit refuses the caller set 9's
# document, which its list admits: set 9 is read on the caller's own rows alone, and its
# document is counted, with the limit named (`namespace_labels._note_taken`).
CLAMPED_SCOPE = replace(OWN_SCOPE, left_out=frozenset({DOC}), clamped=frozenset({BULK_LIMIT}))
# A bulk read's default, one that sends `false`, one that sends `true`, and one that sends
# `true` under the bulk limit.
OWN = PerItemScope(Items.NONE, Rows.OWN, own_actor=ME, counts=True)
NONE = PerItemScope(Items.NONE, Rows.NONE, own_actor=ME, counts=True)
EVERY = PerItemScope(Items.ADMITTED, Rows.ADMITTED, own_actor=ME, counts=True)
LIMITED = replace(EVERY, clamp=frozenset({BULK_LIMIT}))


@pytest.fixture(autouse=True)
def scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request's scope of `team` is `SCOPE`, `OWN_SCOPE` under `own`, `NONE_SCOPE`
    under `none` or `CLAMPED_SCOPE` under the bulk limit. As the loader's scope does
    (`namespace_labels._note_taken`), taking it notes the sets it admits for the run's
    record, and taking it under rows that leave set 9's other rows out, or under the limit,
    counts its document, and names the limit."""

    async def scope_of(_org: str, targets: Any) -> LabelScope:
        assert list(targets) == ["team"]
        mode = label_scope.request_mode()
        held = {Rows.NONE: NONE_SCOPE, Rows.OWN: OWN_SCOPE}.get(mode, SCOPE)
        if per_item_scope.current().clamp:
            held = CLAMPED_SCOPE
        request_work.note_admitted(held.readable_sets, {})
        if mode is not Rows.ADMITTED or held.left_out:
            per_item_scope.note_rows_left_out(frozenset({DOC}))
        for limit in held.clamped:
            per_item_scope.note_clamped(limit)
        return held

    monkeypatch.setattr(label_scope, "scope", scope_of)


def _left_out() -> int | None:
    entry = per_item_scope.applied_entry()
    assert entry is not None
    return entry.left_out


def _row(key: str, namespace: str = SHADOW, label_set_id: int = 9, **more: Any) -> dict[str, Any]:
    """One answer row of a key read: a key's live rows of one label set and writer
    (`actor`, which the read answers as `row_actor`), or with `deleted` the newest version
    of its deleted ones."""
    deleted = more.pop("deleted", 0)
    return {
        "memory_key": key,
        "namespace": namespace,
        "label_set_id": label_set_id,
        "reach_removed": [],
        "input_namespaces": [],
        "row_actor": more.pop("actor", ""),
        "newest": deleted or 1,
        "deleted_at": "2026-10-01 10:00:00" if deleted else None,
        **more,
    }


_KEYS = [
    _row("mine", actor=ME),
    _row("theirs", actor=OTHER),
    _row("shared", label_set_id=7, actor=OTHER),
    _row("plain", "team", 0, actor=OTHER),
    # Deleted: judged, and hidden, by its newest deleted row.
    _row("gone", actor=OTHER, deleted=5),
]
_ASKED = ["mine", "theirs", "shared", "plain", "gone"]


@pytest.mark.parametrize(
    ("bound", "hidden"),
    [
        (OWN, {"theirs", "gone"}),
        (NONE, {"mine", "theirs", "gone"}),
        (EVERY, set()),
        (LIMITED, {"theirs", "gone"}),
    ],
    ids=["own", "none", "admitted", "admitted under a refusing limit"],
)
async def test_a_key_read_judges_each_row_under_the_requests_rows(
    bound: PerItemScope, hidden: set[str]
) -> None:
    """Fails when the key read judges a per-item row without its writer, so `own`, or a
    limit that leaves the set to the caller's own rows, hides the caller's own rows and a
    link to one is never exported, or when `none` serves one."""
    ch = RecordingCH().on("FROM loom.memory FINAL", _KEYS)
    with per_item_scope.bound(bound):
        found = await reads.hidden_keys("acme", "team", _ASKED, ch=ch)  # type: ignore[arg-type]
    assert found[:2] == (hidden, set(_ASKED) - {"gone"})


async def test_a_writers_key_is_judged_by_the_writer_its_rows_name() -> None:
    """Fails when `own` withholds a chunk of the caller's own per-item row."""
    ch = RecordingCH().on(
        "FROM loom.memory FINAL",
        [
            _row("plan", agent="a", uid="u1", actor=ME),
            _row("plan", "team", 0, agent="a", uid="u1", actor=ME),
            _row("prefs", agent="a", uid="u2", actor=OTHER),
        ],
    )
    asked = [reads.WriterKey("a", "u1", "plan"), reads.WriterKey("a", "u2", "prefs")]
    with per_item_scope.bound(OWN):
        withheld = await reads.withheld_writer_keys("acme", "team", asked, ch=ch)  # type: ignore[arg-type]
    assert withheld == {("a", "u2", "prefs")}


async def test_a_key_read_outside_a_request_hides_no_per_item_row() -> None:
    """Outside a request every render reads as its own mode asks (`rows_served`)."""
    ch = RecordingCH().on("FROM loom.memory FINAL", _KEYS)
    found = await reads.hidden_keys("acme", "team", _ASKED, ch=ch)  # type: ignore[arg-type]
    assert found.hidden == set()


# --- memory.bulk_get ------------------------------------------------------------------


def _memory(key: str, n: int, actor: str) -> MemoryRow:
    return _hydrate(
        {
            "memory_id": f"00000000-0000-0000-0000-00000000000{n}",
            "org": "acme",
            "namespace": SHADOW,
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "value": '"v"',
            "confidence": 1.0,
            "version": 1,
            "created_at": "2026-09-19 00:00:00",
            "status": "active",
            "pinned": False,
            "updated_at": None,
            "expires_at": None,
            "run_id": "-",
            "source_trace": "",
            "tags": [],
            "entities": [],
            "actor": actor,
            "label_set_id": 9,
        }
    )


class _Store:
    """A key read under the request's label scope: it serves `theirs`, another writer's
    per-item row, only under every row the caller's check admits, and the caller's own
    `mine` under any rows but `none`."""

    def __init__(self) -> None:
        self.reads: list[list[str]] = []

    async def __call__(self, identity: Any, keys: list[str], **_: Any) -> list[MemoryRow]:
        await label_scope.scope(identity.org, [identity.namespace])
        self.reads.append(list(keys))
        rows = per_item_scope.rows_served()
        held = {"mine": _memory("mine", 1, ME), "theirs": _memory("theirs", 2, OTHER)}
        served = {"mine"} if rows is Rows.OWN else set() if rows is Rows.NONE else set(held)
        return [held[k] for k in keys if k in served]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_Store]:
    read = _Store()

    async def _same(rows: list[Any], **_: Any) -> list[Any]:
        return rows

    async def _marked(_org: str, _namespace: str, rows: list[Any]) -> list[Any]:
        return rows

    async def _none(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def _emit_many(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(memory_repo, "get_many_by_keys", read)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", _same)
    # The answer's mark for another principal's per-item row is `per_item_marks`' own case.
    monkeypatch.setattr(per_item_marks, "served", _marked)
    monkeypatch.setattr(query, "_canonical_keys_for_rows", _none)
    monkeypatch.setattr(query, "shown_successors", _none)
    monkeypatch.setattr(audit, "emit_many", _emit_many)
    yield read


async def _bulk_get(*keys: str) -> Any:
    with request_work.collect_served():
        return await query.handle_memory_bulk_get(
            MemoryBulkGetInput(org="acme", namespace="team", agent="a", memory_keys=list(keys))
        )


@pytest.mark.parametrize(
    ("bound", "found"),
    [(OWN, ["mine"]), (NONE, [])],
    ids=["own", "none"],
)
async def test_a_bulk_key_whose_row_is_left_out_answers_missing_and_is_counted(
    store: _Store, bound: PerItemScope, found: list[str]
) -> None:
    """Fails when a key whose row the request's rows leave out is answered, when its
    answer differs from that of a key no row holds, or when the answer does not count what
    the read's label scope left out; the key is read once."""
    with per_item_scope.bound(bound):
        out = await _bulk_get("mine", "theirs", "absent")
        assert _left_out() == 1
    assert sorted(out.results) == found
    assert out.missing == [k for k in ("mine", "theirs", "absent") if k not in found]
    assert store.reads == [["mine", "theirs", "absent"]]


async def test_a_bulk_read_that_serves_every_row_answers_no_count(store: _Store) -> None:
    with per_item_scope.bound(EVERY):
        out = await _bulk_get("mine", "theirs")
        assert per_item_scope.applied_entry() is None
    assert sorted(out.results) == ["mine", "theirs"]


async def test_memory_keys_answers_the_count_its_label_scope_took(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `memory.keys` leaves out the rows `memory.list` leaves out and answers no
    count of them, or answers one for a read that serves every row."""

    async def live_keys(org: str, namespace: str, **_: Any) -> list[dict[str, str]]:
        await label_scope.scope(org, [namespace])
        return [{"agent": "a", "user_id": "-", "session_id": "-", "memory_key": "mine"}]

    monkeypatch.setattr(memory_repo, "live_keys", live_keys)
    answers = []
    for bound in (OWN, NONE, EVERY):
        with per_item_scope.bound(bound), request_work.collect_served():
            out = await query.handle_memory_keys(MemoryKeysInput(org="acme", namespace="team"))
            entry = per_item_scope.applied_entry()
        answers.append(([k.memory_key for k in out.keys], entry.left_out if entry else None))
    assert answers == [(["mine"], 1), (["mine"], 1), (["mine"], None)]


# --- the export's chunks --------------------------------------------------------------


async def _chunk_statement(bound: PerItemScope, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The parameters and statement of a chunk page under `bound`, which reads no chunk,
    with what the request noted for the run's record and the entry it answered."""
    read: list[tuple[str, dict[str, Any]]] = []

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            assert "loom.memory_chunks" in sql
            read.append((sql, params))
            return []

    monkeypatch.setattr(evidence_transfer, "get_client", lambda: _CH())
    with per_item_scope.bound(bound), request_work.collect_served() as served:
        page = await evidence_transfer.handle_memory_export_evidence(
            MemoryExportEvidenceInput(org="acme", namespace="team", kind="chunks", limit=5)
        )
        entry = per_item_scope.applied_entry()
    assert page.chunks == []
    ((sql, params),) = read
    return sql, params, served, entry


def _sets(params: dict[str, Any]) -> set[int]:
    """The label set ids a statement binds."""
    return {i for v in params.values() if isinstance(v, list) for i in v if isinstance(i, int)}


@pytest.mark.parametrize(
    ("bound", "sets", "own", "left_out"),
    [(OWN, {7, 9}, True, 1), (NONE, {7}, False, 1), (EVERY, {7, 9}, False, None)],
    ids=["own", "none", "admitted"],
)
async def test_an_export_reads_a_per_item_sets_chunks_only_where_it_serves_its_rows(
    monkeypatch: pytest.MonkeyPatch,
    bound: PerItemScope,
    sets: set[int],
    own: bool,
    left_out: int | None,
) -> None:
    """Fails when the chunk statement binds set 9 under `none`, which serves no row of it:
    a page would read every chunk of the set only to leave each out. Fails too when under
    `own` it binds none of set 9, as the condition rendered for no table does, or binds it
    without keeping its chunks to those of the caller's own live rows; or when an export
    does not answer the count its label scope took."""
    sql, params, _, entry = await _chunk_statement(bound, monkeypatch)
    assert _sets(params) == sets
    assert ("FROM loom.memory FINAL" in sql) is own
    if own:
        # A chunk names no writer: it is kept by the writer of the memory row it is of.
        assert (params["ls_s0"], params["ls_l0_k"], params["ls_o"]) == (SHADOW, [9], ME)
    assert (entry.left_out if entry else None) == left_out


async def test_an_export_sent_true_under_a_refusing_bulk_limit_reads_the_callers_own_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an export sent `true`, whose bulk limit refuses the caller set 9's
    document, reads none of the caller's own chunks of the set, which a limit leaves to the
    caller, or reads another writer's; or when it does not count the document and name
    the limit."""
    sql, params, _, entry = await _chunk_statement(LIMITED, monkeypatch)
    assert _sets(params) == {7, 9} and "FROM loom.memory FINAL" in sql
    assert (params["ls_s0"], params["ls_l0_k"], params["ls_o"]) == (SHADOW, [9], ME)
    assert entry is not None
    assert (entry.reason, entry.setting, entry.left_out) == ("clamped", BULK_LIMIT, 1)


async def test_a_false_export_notes_no_per_item_set_for_the_runs_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an export under `none` takes a label scope that admits set 9: the run's
    record of the read would name the set and its documents, though no row of it can be
    served (`run_reads._record_served`)."""
    _, _, served, _ = await _chunk_statement(NONE, monkeypatch)
    assert served.admitted == {SHADOW: {7}}


# --- the export's edges ---------------------------------------------------------------


@pytest.mark.parametrize("bound", [OWN, NONE], ids=["own", "none"])
async def test_an_edge_page_counts_alike_whether_or_not_it_read_a_hidden_link(
    monkeypatch: pytest.MonkeyPatch, bound: PerItemScope
) -> None:
    """Fails when an edge page takes its label scope only once it reads a link: a namespace
    whose only link is hidden would answer the count, and one with no link none, so the
    entry would tell them apart."""
    from server.memory.store import operator_edges

    links: list[dict[str, Any]] = []

    async def list_live(_org: str, _ns: str, **_k: Any) -> list[dict[str, Any]]:
        return list(links)

    async def every_end_hidden(_org: str, _ns: str, keys: Any, **_: Any) -> Ends:
        return Ends(set(keys), {})

    monkeypatch.setattr(operator_edges, "list_live", list_live)
    monkeypatch.setattr(evidence_transfer, "judged_ends", every_end_hidden)
    answers = []
    for held in ([], [{"from_key": "theirs", "to_key": "anchor", "relation": "related_to"}]):
        links[:] = held
        with per_item_scope.bound(bound):
            page = await evidence_transfer.handle_memory_export_evidence(
                MemoryExportEvidenceInput(org="acme", namespace="team", kind="edges", limit=5)
            )
            answers.append((page.edges, _left_out()))
    assert answers == [([], 1), ([], 1)]


# --- memory.get and memory.search -----------------------------------------------------

# A request that names no build of its client over HTTP: every item the check admits and
# the caller's own rows alone, counted. `true`: every row and item, uncounted.
EARLIER = PerItemScope(Items.ADMITTED, Rows.OWN, own_actor=ME, counts=True)
ASKED = PerItemScope(Items.ADMITTED, Rows.ADMITTED, own_actor=ME)
_TEAM = {"org": "acme", "namespace": "team", "agent": "a"}


@pytest.fixture
def keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    """`memory.get` and `memory.search` whose reads take the request's label scope of
    `team`, as theirs do, and serve `mine` alone."""
    from server.memory.api.models_search import MemorySearchOutput
    from server.memory.app import handlers
    from server.memory.app.search import handler

    async def got(input: Any) -> MemoryGetOutput:
        await label_scope.scope(input.org, [input.namespace])
        return MemoryGetOutput(found=input.memory_key == "mine")

    async def searched(input: Any) -> MemorySearchOutput:
        await label_scope.scope(input.org, [input.namespace])
        return MemorySearchOutput(results=[], embedding_model="m")

    monkeypatch.setattr(handlers, "_memory_get_op", got)
    monkeypatch.setattr(handler, "_search_op", searched)


async def _keyed_counts(bound: PerItemScope) -> list[int | None]:
    """The count each of `memory.get` of `theirs` and of `absent` and a search answers
    under `bound`, None for no entry."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app import handlers
    from server.memory.app.search import handler

    counts = []
    search = MemorySearchInput(**_TEAM, query="price")
    reads = [
        *(
            partial(handlers.handle_memory_get_op, MemoryGetInput(**_TEAM, memory_key=key))
            for key in ("theirs", "absent")
        ),
        partial(handler.handle_memory_search_op, search),
    ]
    for read in reads:
        with per_item_scope.bound(bound), request_work.collect_served():
            await read()
            entry = per_item_scope.applied_entry()
        counts.append(entry.left_out if entry else None)
    return counts


@pytest.mark.usefixtures("keyed")
@pytest.mark.parametrize(
    ("bound", "left_out"),
    [(EARLIER, 1), (OWN, 1), (NONE, 1), (ASKED, None)],
    ids=["earlier", "own", "none", "admitted"],
)
async def test_memory_get_and_search_answer_the_count_their_label_scopes_took(
    bound: PerItemScope, left_out: int | None
) -> None:
    """Fails when `memory.get` or `memory.search` under a scope that counts answers no
    count of the rows its label scope left out, or a key whose row is left out answers
    another count than a key no row holds; or when a scope that counts nothing answers
    one."""
    assert await _keyed_counts(bound) == [left_out] * 3


@pytest.mark.usefixtures("keyed")
async def test_a_keyed_read_whose_scope_leaves_nothing_out_answers_0(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reader whose check admits none of what the scope leaves out is told no
    count: a match its check refuses and no match would then read alike only by chance of
    which read counts."""

    async def nothing_left_out(_org: str, _targets: Any) -> LabelScope:
        return NONE_SCOPE

    monkeypatch.setattr(label_scope, "scope", nothing_left_out)
    assert await _keyed_counts(EARLIER) == [0, 0, 0]


def test_the_entry_rides_on_a_keyed_read_and_a_search_a_projected_one_too() -> None:
    """Fails when `memory.get` or `memory.search` has no `applied` for the transport to
    put the entry in, or a get's `fields` drops it."""
    from server.memory.api.models_search import MemorySearchOutput
    from server.operations import read_projection
    from server.transport import gates

    projected = MemoryGetOutput(found=False)
    projected._projection = read_projection.resolve(
        MemoryGetOutput, ["value"], always=read_projection.GET_ALWAYS
    )
    with per_item_scope.bound(EARLIER):
        per_item_scope.note_left_out([DOC])
        answers = [
            gates._with_per_item_entry(out)
            for out in (
                MemoryGetOutput(found=False),
                projected,
                MemorySearchOutput(results=[], embedding_model="m"),
            )
        ]
    for out in answers:
        (entry,) = out.model_dump(mode="json")["applied"]
        assert (entry["field"], entry["left_out"]) == ("include_per_item", 1), out
    assert "applied" not in MemoryGetOutput(found=False).model_dump(mode="json")
