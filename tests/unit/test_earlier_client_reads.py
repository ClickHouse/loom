"""What an earlier client's code, namespace check and tracker reads serve and count.

An HTTP call that names no build at or above its client's entry and sends no
`include_per_item` on one of `client_build.EARLIER_AUTOMATIC_READS` serves every item its
check admits and only the caller's own per-item rows, and counts what it leaves out. A code
answer's lessons, the path hint that ranks its files for them and its personalization, and
a namespace check's samples are memory rows: each read renders its label scope on
`loom.memory`, and a check's embedding side on `loom.memory_embeddings`, so the caller's own
row of a set that carries items is served and another writer's row of it is left out, and a
shadow row's links are read under the shadow's name. These reads report on a namespace's
rows or read beside a code answer, so none reads a version an open publication request lets
in. Each of these ops counts from its start (`per_item_scope.counted`) and its answer
carries the `include_per_item` entry, which counts the documents of the label sets whose
other writers' rows its scopes leave out. A tracker record has no writer of its own, so the
tracker reads, on `loom.documents`, serve no per-item record under `own` and count it.

A defect these fail on: an earlier client's lesson, hinted or personalized path or sample of
its own labelled row left out or reported unlinked, another writer's served, a labelled
tracker record served, an answer with no entry, a report or code read that reads a requested
version, or a check statement that fails under the scope."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, fail_closed, namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets, _OrgState
from server.code.app import memory_links, result_lessons
from server.code.app.bisect import handle_code_bisect_candidates
from server.code.app.grep import handle_code_grep
from server.code.app.read import handle_code_read
from server.code.app.read_receipts import (
    receipted_code_edit_context,
    receipted_code_search,
    receipted_code_symbol,
)
from server.code.app.symbol import (
    handle_code_callees,
    handle_code_callers,
    handle_code_enclosing,
    handle_code_impact,
    handle_code_outline,
)
from server.core import label_scope, per_item_scope, pg
from server.core.client_build import EARLIER_AUTOMATIC_READS
from server.core.label_scope import ItemRef, ItemsChecked, LabelScope, RequestedRow
from server.core.per_item_scope import Applied, CensusClass, Items, RequestFacts, Rows
from server.identity.app import namespace_validate
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.app import code_link_reads, code_unlinked, for_file, path_lessons
from server.memory.app import code_plane_reads as lessons
from server.memory.app.code_link_reads import inputs_hash
from server.memory.store import code_links, code_plane_reads, dedup
from server.memory.store.reads import live_revisions
from server.operations import content
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.tracker.app.dupcheck import handle_tracker_duplicate_check
from server.tracker.domain import store_loom
from server.tracker.store.source import TrackerSource
from tests.unit import _tracker_loom as tl
from tests.unit import clickhouse_local, item_link_rows
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, ddl_less_vector_codec

ORG, NS = "acme", "c"
SHADOW = f"{NS}~derived"
ME, OTHER = "sa:x", "sa:y"
# Set 21 carries P, set 22 carries Q, set 24 carries no item. The caller's check admits both.
P = ItemRef("acl-" + "a" * 24, "https://docs.example.com/p")
Q = ItemRef("acl-" + "b" * 24, "https://docs.example.com/q")
SETS = (
    ShadowSet(21, ("r1#0",), 101, 1),
    ShadowSet(22, ("r1#0",), 102, 1),
    ShadowSet(24, ("r1#0",)),
)
ITEMS = {101: (P,), 102: (Q,)}

# The code, namespace check and tracker reads on the earlier-client list, each with the
# handler of its answer, which the registry holds inside `per_item_scope.counted`, a code
# read's lessons (`result_lessons.WithLessons`) between them.
READS: dict[str, Callable[..., Any]] = {
    "code.bisect_candidates": handle_code_bisect_candidates,
    "code.callees": handle_code_callees,
    "code.callers": handle_code_callers,
    "code.edit_context": receipted_code_edit_context,
    "code.enclosing": handle_code_enclosing,
    "code.grep": handle_code_grep,
    "code.impact": handle_code_impact,
    "code.outline": handle_code_outline,
    "code.read": handle_code_read,
    "code.search": receipted_code_search,
    "code.symbol": receipted_code_symbol,
    "namespace.validate": namespace_validate.handle_namespace_validate,
    "tracker.duplicate_check": handle_tracker_duplicate_check,
}
# The code of the function `per_item_scope.counted` returns, which each op it wraps runs.
COUNTED = per_item_scope.counted(handle_code_read).__code__

# The caller's row and another writer's of set 21, which carries P, and a row of the
# namespace itself, which every reader of it reads.
MINE = "00000000-0000-0000-0000-0000000000a1"
THEIRS = "00000000-0000-0000-0000-0000000000a2"
PLAIN = "00000000-0000-0000-0000-0000000000a3"
ROWS = {MINE: ("mine", SHADOW, 21, ME), THEIRS: ("theirs", SHADOW, 21, OTHER), PLAIN: ("plain", NS, 0, OTHER)}  # fmt: skip
CODE = "code"
USER = "u"
# The caller, whose item checks a request keeps (`namespace_labels.items_memo`).
PRINCIPAL = SimpleNamespace()


def _sha(mid: str) -> str:
    return mid[-2:] * 32


def _files(key: str) -> list[str]:
    return [f"{key}.py"]


def _memory(
    mid: str, key: str, namespace: str, label: int, actor: str, **more: Any
) -> dict[str, Any]:
    """An active, low-confidence, unsourced row written long ago, naming its file and
    repository, with `more` over its columns (its status and its canonical)."""
    return {
        "org": ORG,
        "namespace": namespace,
        "agent": "a",
        "user_id": USER,
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": f'"{key}"',
        "version": 1,
        "memory_id": mid,
        "actor": actor,
        "label_set_id": label,
        "files": _files(key),
        "tags": [f"repo:{CODE}"],
        "confidence": 0.3,
        "status": "active",
        "duplicate_of": "",
        "content_sha256": _sha(mid),
        "updated_at": "2026-01-01 00:00:00",
    } | more


def _embeddings(*, embedded: bool) -> list[dict[str, Any]]:
    """An embedding row of each row of `ROWS`: one that holds no vector and calls the row
    superseded, or once `embedded`, one that holds a vector and agrees with the row."""
    vector, status = ([0.5, 0.5], "active") if embedded else ([], "superseded")
    return [
        {
            "org": ORG,
            "namespace": ns,
            "agent": "a",
            "user_id": USER,
            "session_id": "-",
            "memory_key": key,
            "memory_type": "semantic",
            "scope": "shared",
            "content_excerpt": "",
            "embedding_model": "m",
            "embedding": vector,
            "embedding_dim": len(vector),
            "status": status,
            "label_set_id": label,
            "version": 1,
        }
        for key, ns, label, _ in ROWS.values()
    ]


# A changed link of each row, made from the row as it is now, under the name it lives in.
_LINKS = [
    {
        "org": ORG,
        "code_namespace": CODE,
        "path": f"{key}.py",
        "qualified_name": "f",
        "namespace": ns,
        "memory_id": mid,
        "memory_key": key,
        "agent": "a",
        "user_id": USER,
        "state": "changed",
        "inputs_hash": inputs_hash(_sha(mid), _files(key), CODE, USER),
        "checked_at": "2026-01-02 00:00:00",
    }
    for mid, (key, ns, _, _) in ROWS.items()
]


def _rows(*, embedded: bool = False) -> LocalCH:
    return LocalCH(
        ddl("memory"),
        ddl_less_vector_codec("memory_embeddings"),
        ddl("memory_code_links"),
        item_link_rows.insert_sql("loom.memory", [_memory(mid, *row) for mid, row in ROWS.items()]),
        item_link_rows.insert_sql("loom.memory_embeddings", _embeddings(embedded=embedded)),
        item_link_rows.insert_sql("loom.memory_code_links", _LINKS),
    )


def _hint_rows() -> LocalCH:
    """`ROWS` with a link of each, checked at commit `c1` and found as its memory says."""
    links = [link | {"state": "fresh", "checked_commit": "c1"} for link in _LINKS]
    return LocalCH(
        ddl("memory"),
        ddl("memory_code_links"),
        item_link_rows.insert_sql("loom.memory", [_memory(mid, *row) for mid, row in ROWS.items()]),
        item_link_rows.insert_sql("loom.memory_code_links", links),
    )


def _code_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each row's links live in `CODE`, the repository its tag names."""
    monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: ns if ns == CODE else "")
    monkeypatch.setattr(
        memory_links, "namespace_for_tags", lambda org, tags: CODE if f"repo:{CODE}" in tags else ""
    )


async def _hinted() -> set[str]:
    """The files of `ROWS` a code answer at commit `c1` that returns `f` in each reads first
    for a current lesson (`path_lessons.paths_with_matched_links`)."""
    paths = [_files(key)[0] for key, _, _, _ in ROWS.values()]
    source = path_lessons.SourceSpans({}, {path: {"c1"} for path in paths})
    symbols = {path: {"f"} for path in paths}
    return await path_lessons.paths_with_matched_links(
        ORG, [NS], CODE, paths, symbols, source, timeout_s=60
    )


async def _listed(path: str) -> list[str]:
    """The keys of the rows a code answer's lessons list for `path` (`for_file.listing_rows`)."""
    rows, _skipped = await for_file.listing_rows(
        MemoryForFileInput(org=ORG, namespace=NS, path=path)
    )
    return [r["memory_key"] for r in rows]


async def _unguided(org: str, rows: list[dict[str, Any]], **_: Any) -> dict[str, Any]:
    for row in rows:
        row["use_guidance"] = None
    return {}


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="no clickhouse binary")


def _earlier(op: str = "code.read") -> Any:
    """The scope an earlier client's call of `op` binds: over HTTP, from no build, with no
    `include_per_item`, by the writer `ME`."""
    facts = RequestFacts(op=op, transport="http", own_actor=ME)
    return per_item_scope.resolve(CensusClass.READ, None, facts)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> None:
    """The request scope's loader over `SETS` of `SHADOW`, whose item check admits P and Q."""

    async def check(org: str, items: Sequence[ItemRef]) -> ItemsChecked:
        return ItemsChecked(frozenset(i for i in items if i in (P, Q)))

    async def shadow_sets(org: str, shadows: Any) -> dict[str, ShadowSets]:
        return {s: ShadowSets(SETS if s == SHADOW else ()) for s in shadows}

    async def read_item_sets(org: str, ids: list[int]) -> list[tuple[int, str, str]]:
        return [(i, item.mirror, item.source_uri) for i in ids for item in ITEMS.get(i, ())]

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return name == "r1"

    async def state(org: str) -> _OrgState:
        return _OrgState(settings={}, labelled=frozenset())

    async def facts(org: str, names: Any) -> dict[str, NamespaceLabelFacts]:
        return {n: NamespaceLabelFacts() for n in names}

    async def plain(auth: Any, org: str, targets: Any, removals: Any) -> LabelScope:
        return LabelScope(targets=targets)

    async def no_removals(org: str) -> Any:
        return namespace_labels._Removals(())

    async def read_own_sets(org: str, actor: str, pairs: Any) -> set[tuple[str, int]]:
        return set(pairs) if actor == ME else set()

    monkeypatch.setattr(namespace_labels, "shadow_sets", shadow_sets)
    monkeypatch.setattr(namespace_labels, "_read_item_sets", read_item_sets)
    monkeypatch.setattr(namespace_labels, "_state", state)
    monkeypatch.setattr(namespace_labels, "facts", facts)
    monkeypatch.setattr(namespace_labels, "_scope", plain)
    monkeypatch.setattr(namespace_labels, "_removals", no_removals)
    monkeypatch.setattr(namespace_labels, "_read_own_sets", read_own_sets)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr("server.auth.context.current_auth", lambda: PRINCIPAL)
    monkeypatch.setattr(label_scope, "_item_check", check)
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(fail_closed, "note_answered_unverified", lambda: None)
    monkeypatch.setattr(pg, "enabled", lambda: False)


def _new_request() -> None:
    """A request that has loaded no scope and checked no item yet."""
    namespace_labels.items_memo.set((PRINCIPAL, namespace_labels.ItemMemo()))
    namespace_labels.scope_memo.set(None)


async def _served[T](
    read: Callable[[], Awaitable[T]], op: str = "code.read"
) -> tuple[T, Applied | None]:
    """`read`'s answer in an earlier client's call of `op` that counts from its start, and
    the entry the call's answer carries."""
    _new_request()
    with per_item_scope.bound(_earlier(op)):
        out = await per_item_scope.counted(lambda _: read())(None)
        return out, per_item_scope.applied_entry()


def _counted_both(entry: Applied | None) -> None:
    """The entry of an earlier client's call that left out the other writers' rows of the
    sets that carry P and Q: both documents counted."""
    assert entry is not None
    assert (entry.served, entry.reason, entry.left_out) == (
        {"items": "admitted", "rows": "own"},
        "left_out",
        2,
    )


# --- Each op ---------------------------------------------------------------------------


@pytest.mark.parametrize("op", sorted(READS))
def test_each_read_serves_an_earlier_client_its_own_rows_and_answers_the_entry(op: str) -> None:
    assert op in EARLIER_AUTOMATIC_READS and op in content.PER_ITEM_ENTRY
    scope = _earlier(op)
    assert (scope.items, scope.rows, scope.counts) == (Items.ADMITTED, Rows.OWN, True)
    assert "applied" in OPERATIONS_BY_NAME[op].output_model.model_fields


@pytest.mark.parametrize("op", sorted(READS))
def test_each_read_counts_from_its_start(op: str) -> None:
    """Fails when an op's registered handler does not count from its start, or wraps
    another handler than its answer's: each is `counted` around it."""
    handler = OPERATIONS_BY_NAME[op].handler
    assert handler.__code__ is COUNTED, op
    held = handler.__wrapped__
    if isinstance(held, result_lessons.WithLessons):
        held = held.handler
    assert held is READS[op], op


async def test_a_counted_answer_carries_the_entry_whatever_its_read_found(world: None) -> None:
    """Fails when `counted` counts nothing, or only once its handler reads a labelled row: an
    answer that read none carries the entry with nothing left out, one whose read took the
    namespace's scope counts the documents of the sets its other writers' rows carry, and
    one that failed names no count."""
    answer = object()

    async def read_nothing(_input: Any) -> Any:
        return answer

    async def read_the_namespace(_input: Any) -> Any:
        await label_scope.scope(ORG, [NS])
        return answer

    async def fail(_input: Any) -> Any:
        await label_scope.scope(ORG, [NS])
        raise RuntimeError("read failed")

    for read, left_out in ((read_nothing, 0), (read_the_namespace, 2), (fail, None)):
        handler = per_item_scope.counted(read)
        assert handler.__name__ == read.__name__
        _new_request()
        with per_item_scope.bound(_earlier()):
            if read is fail:
                with pytest.raises(RuntimeError):
                    await handler(None)
            else:
                assert await handler(None) is answer
            entry = per_item_scope.applied_entry()
        assert entry is not None and entry.left_out == left_out, read.__name__


# --- A code answer's lessons and personalization ------------------------------------------


@needs_clickhouse
async def test_a_symbols_lessons_serve_the_callers_own_labelled_row(
    world: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.symbol` and `code.edit_context` read a symbol's lessons from its links, which
    a shadow row holds under the shadow's name. Fails when the links are read under the
    namespace's name alone, where the caller's own labelled row has none, or another
    writer's row of the set is served: each row has a changed link to `f` in its file,
    and trunk's state is served (no branch file is read)."""
    ch = _rows()

    async def guided(org: str, rows: list[dict[str, Any]], **_: Any) -> dict[str, Any]:
        for row in rows:
            row["use_guidance"] = SimpleNamespace(model_dump=dict)
        return {}

    async def no_definitions(*_: Any) -> None:
        return None

    async def head(org: str, cns: str) -> str:
        return "h"

    async def readable(org: str, names: set[str]) -> set[str]:
        return names

    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    monkeypatch.setattr(code_plane_reads, "_default_client", lambda: ch)
    _code_repository(monkeypatch)
    monkeypatch.setattr(memory_links, "indexed_head", head)
    monkeypatch.setattr(code_link_reads, "readable_namespaces", readable)
    monkeypatch.setattr(lessons, "_definitions_at", no_definitions)
    monkeypatch.setattr(for_file, "guided_file_rows", guided)
    paths = [_files(key)[0] for key, _, _, _ in ROWS.values()]
    rows, entry = await _served(
        lambda: lessons.lessons_for_symbol(
            ORG, CODE, qualified_name="f", paths=paths, namespaces=[NS]
        ),
        "code.symbol",
    )
    assert sorted((r["memory_key"], r["code_state"]) for r in rows) == [
        ("mine", "changed"),
        ("plain", "changed"),
    ]
    _counted_both(entry)


@needs_clickhouse
async def test_a_searchs_personalization_reads_the_callers_own_labelled_files(
    world: None,
) -> None:
    paths, entry = await _served(
        lambda: code_plane_reads.user_file_paths(ORG, USER, [NS], scope=WHOLE_NAMESPACE, ch=_rows())
    )
    assert paths == ["mine.py", "plain.py"]
    _counted_both(entry)


@needs_clickhouse
async def test_a_path_hint_ranks_the_file_of_the_callers_own_labelled_lesson(
    world: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A code answer reads the lessons of the files a path hint ranks first: those with a
    current lesson at the code it returns. A shadow row's link carries the shadow's name.
    Fails when the hint reads the links under the namespace's name alone, where the caller's
    own labelled lesson has none, or ranks a file by another writer's row of the set."""
    ch = _hint_rows()
    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    _code_repository(monkeypatch)
    hinted, entry = await _served(_hinted)
    assert hinted == {"mine.py", "plain.py"}
    _counted_both(entry)


# --- A namespace check's samples ------------------------------------------------------------


@needs_clickhouse
async def test_a_stale_link_stays_with_its_writer(world: None) -> None:
    links = [link for link in _LINKS if link["memory_id"] == PLAIN]
    for change in ({"agent": "other"}, {"session_id": "other"}, {"namespace": SHADOW}):
        ch = LocalCH(
            ddl("memory"),
            ddl("memory_code_links"),
            item_link_rows.insert_sql("loom.memory", [_memory(PLAIN, *ROWS[PLAIN])]),
            item_link_rows.insert_sql("loom.memory_code_links", [links[0] | change]),
        )
        stale, _ = await _served(
            lambda ch=ch: code_links.stale_of_served(
                ORG,
                NS,
                ["changed"],
                trunk=CODE,
                tag_namespaces=[],
                readable=[CODE],
                limit=10,
                ch=ch,
            )
        )
        assert not stale, change


@needs_clickhouse
async def test_the_code_checks_read_the_callers_own_labelled_memories(world: None) -> None:
    stale, entry = await _served(
        lambda: code_links.stale_of_served(
            ORG, NS, ["changed"], trunk=CODE, tag_namespaces=[], readable=[CODE], limit=10,
            ch=_rows(),
        )
    )  # fmt: skip
    assert sorted(s["memory_key"] for s in stale) == ["mine", "plain"]
    _counted_both(entry)
    linkable, entry = await _served(
        lambda: code_links.linkable_of_namespace(ORG, NS, limit=10, ch=_rows())
    )
    assert sorted(r["memory_key"] for r in linkable) == ["mine", "plain"]
    _counted_both(entry)


class _Kept:
    """A client that keeps each statement's parameters and answers from `ch`."""

    def __init__(self, ch: LocalCH) -> None:
        self.ch, self.params = ch, []

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
        self.params.append(dict(params or {}))
        return await self.ch.query_all(sql, params, **kw)


@needs_clickhouse
async def test_the_stale_links_read_binds_lists_longer_than_one_form_field(world: None) -> None:
    """Fails when the stale links read sends the readable code namespaces, or the (repo
    tag, code namespace) pairs a memory with no trunk is placed by, as one parameter: past
    one form field ClickHouse refuses the statement. Each list rides as many parameters as
    it takes and the pairs stay aligned: the memories, tagged `repo:code`, are placed by
    the last pair and read as under their trunk."""
    many = [f"code-x{n:05d}" for n in range(6000)]
    pairs = [(f"repo:{n:010x}", cns) for n, cns in enumerate(many)] + [(f"repo:{CODE}", CODE)]
    ask = {"limit": 10}
    narrow, _ = await _served(
        lambda: code_links.stale_of_served(
            ORG, NS, ["changed"], trunk=CODE, tag_namespaces=[], readable=[CODE], ch=_rows(), **ask
        )
    )
    kept = _Kept(_rows())
    wide, _ = await _served(
        lambda: code_links.stale_of_served(
            ORG, NS, ["changed"], trunk="", tag_namespaces=pairs, readable=[*many, CODE],
            ch=kept, **ask,
        )
    )  # fmt: skip
    assert sorted(s["memory_key"] for s in wide) == sorted(s["memory_key"] for s in narrow)
    assert sorted(s["memory_key"] for s in narrow) == ["mine", "plain"]
    assert {"readable_1", "repo_tags_1", "tag_cns_1"} <= kept.params[0].keys()


@needs_clickhouse
async def test_the_callers_own_linked_memory_is_not_reported_unlinked(
    world: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code_unlinked_*`: the caller's own labelled memory, served from the namespace's
    shadow, holds a link made under the shadow's name. Fails when its links are read under
    the namespace's, where it reads as a memory the link pass read and found no file of."""
    ch = _rows()
    passed = {"queue": f'[1, 0, "{ORG}", "{NS}", "a", "-", "-", "k"]', "backfill": '{"done": 1}'}

    async def cursor(name: str, *, namespace: str) -> str:
        return passed.get(name, "")

    async def readable(org: str, names: set[str]) -> set[str]:
        return names

    monkeypatch.setattr(code_links, "_default_client", lambda: ch)
    monkeypatch.setattr(code_unlinked, "configured_repos", lambda: [SimpleNamespace(org=ORG)])
    monkeypatch.setattr(code_unlinked, "code_namespace_for", lambda org, ns, tags: CODE)
    monkeypatch.setattr(code_unlinked, "readable_namespaces", readable)
    monkeypatch.setattr(code_unlinked.code, "link_cursor", cursor)
    found, entry = await _served(lambda: code_unlinked.unlinked(ORG, NS))
    assert found == {cause: [] for cause in code_unlinked.CAUSES}
    _counted_both(entry)


@needs_clickhouse
async def test_a_findings_evidence_cites_the_callers_own_labelled_row(world: None) -> None:
    cited, entry = await _served(
        lambda: live_revisions(
            ORG, NS, scope=WHOLE_NAMESPACE, memory_ids=list(ROWS), identities=[],
            hash_max_bytes=1000, ch=_rows(),
        )
    )  # fmt: skip
    assert sorted(r["memory_id"] for r in cited) == [MINE, PLAIN]
    _counted_both(entry)


@needs_clickhouse
async def test_a_duplicate_ring_of_the_callers_own_labelled_rows_is_followed(world: None) -> None:
    """Each writer's two rows of set 21 name each other: only the caller's ring is read."""
    ring = {
        MINE: ("mine", SHADOW, 21, ME, PLAIN),
        PLAIN: ("mine-too", SHADOW, 21, ME, MINE),
        THEIRS: ("theirs", SHADOW, 21, OTHER, "00000000-0000-0000-0000-0000000000a4"),
        "00000000-0000-0000-0000-0000000000a4": ("theirs-too", SHADOW, 21, OTHER, THEIRS),
    }
    rows = [
        _memory(mid, key, ns, label, actor, status="duplicate", duplicate_of=of)
        for mid, (key, ns, label, actor, of) in ring.items()
    ]
    ch = LocalCH(ddl("memory"), item_link_rows.insert_sql("loom.memory", rows))

    async def chained() -> dict[str, str]:
        return await dedup.chained_duplicates(ORG, await label_scope.scope(ORG, [NS]), ch=ch)

    chain, entry = await _served(chained)
    assert chain == {MINE: PLAIN, PLAIN: MINE}
    _counted_both(entry)


def _check_params() -> dict[str, Any]:
    """The parameters `namespace_validate._validate` binds at the check's defaults."""
    return {
        "org": ORG, "ns": NS, "lim": 10, "age": 0, "grace": 0, "floor": 0.5,
        "cue": namespace_validate._TIME_CUE_RE, "keys": [],
    }  # fmt: skip


async def _checks(label: LabelScope, ch: LocalCH) -> dict[str, list[dict[str, Any]]]:
    """Each SQL check's rows under `label`, read as `_validate` reads them. A statement that
    fails raises here, where `_validate` would report its check skipped."""
    checks = namespace_validate._sql_checks(ch, label, _check_params())
    return {name: await query() for name, _, _, query in checks}


@needs_clickhouse
async def test_each_check_samples_the_callers_own_labelled_rows(world: None) -> None:
    """Fails when a check's statement does not run under an earlier client's scope, whose
    condition on the embedding rows finds their writer through the memory row, or samples
    another writer's labelled row: each row is low-confidence and unsourced, has no vector,
    and its embedding row calls it superseded."""

    async def checks() -> dict[str, list[dict[str, Any]]]:
        return await _checks(await label_scope.scope(ORG, [NS]), _rows())

    found, entry = await _served(checks)
    keys = {name: sorted(r["memory_key"] for r in rows) for name, rows in found.items()}
    for name in ("unsourced_low_confidence", "unembedded", "divergent_status"):
        assert keys[name] == ["mine", "plain"], name
    assert keys["orphan_vectors"] == []
    _counted_both(entry)


@needs_clickhouse
async def test_no_check_reports_a_version_a_request_lets_in() -> None:
    """A holder of an open publication request reads the version it names of another
    writer's row, `theirs`, of a set it reads no other row of. That version has an embedding
    row past the grace window, which no read of the embeddings admits, so a check that
    paired the memory row with it would call the row unembedded. Fails when a check reports
    the requested row, or when a check's statement fails under the scope, which `_validate`
    would report as skipped: the checks report on `plain` alone, whose embedding agrees."""
    requested = RequestedRow(THEIRS, 21, _sha(THEIRS), NS)
    label = LabelScope(
        targets=(NS,), shadows={SHADOW: (24,)}, requested={SHADOW: (requested,)}, org=ORG
    )
    asked = RequestFacts(op="namespace.validate", transport="http")
    with per_item_scope.bound(per_item_scope.resolve(CensusClass.READ, True, asked)):
        found = await _checks(label, _rows(embedded=True))
    reported = {name: [r["memory_key"] for r in rows] for name, rows in found.items() if rows}
    assert reported == {"unsourced_low_confidence": ["plain"]}


@needs_clickhouse
async def test_no_report_or_code_read_reads_a_version_a_request_lets_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A holder of an open publication request reads the version it names of another
    writer's row, `theirs`, on a read of the live heads (the control). A finding's evidence,
    a duplicate ring, the code checks, a code answer's lessons of a symbol and of a file, its
    path hint and a code search's personalization report on a namespace's rows or read
    beside a code answer, and read `plain` alone. Fails when one of them reads `theirs`."""
    requested = RequestedRow(THEIRS, 21, _sha(THEIRS), NS)
    label = LabelScope(
        targets=(NS,), shadows={SHADOW: (24,)}, requested={SHADOW: (requested,)}, org=ORG
    )

    async def load(org: str, targets: Any) -> LabelScope:
        return label

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(for_file, "guided_file_rows", _unguided)
    _code_repository(monkeypatch)
    ch = _rows()
    hint_ch = _hint_rows()
    ring = [
        _memory(THEIRS, "theirs", SHADOW, 21, OTHER, status="duplicate", duplicate_of=PLAIN),
        _memory(PLAIN, "plain", NS, 0, OTHER, status="duplicate", duplicate_of=THEIRS),
    ]
    linked = [(ns, "a", USER, "-", key, mid) for mid, (key, ns, _, _) in ROWS.items()]
    asked = RequestFacts(op="namespace.validate", transport="http")
    with per_item_scope.bound(per_item_scope.resolve(CensusClass.READ, True, asked)):
        params: dict[str, Any] = {"org": ORG}
        names = label_scope.namespaces_sql(label, params, table="loom.memory")
        heads = await ch.query_all(
            f"SELECT memory_key FROM loom.memory FINAL WHERE org = {{org:String}} AND {names}",
            params,
        )
        assert sorted(r["memory_key"] for r in heads) == ["plain", "theirs"]
        cited = await live_revisions(
            ORG, NS, scope=WHOLE_NAMESPACE, memory_ids=list(ROWS), identities=[],
            hash_max_bytes=1000, ch=ch,
        )  # fmt: skip
        assert [r["memory_id"] for r in cited] == [PLAIN]
        ring_ch = LocalCH(ddl("memory"), item_link_rows.insert_sql("loom.memory", ring))
        assert await dedup.chained_duplicates(ORG, label, ch=ring_ch) == {}
        stale = await code_links.stale_of_served(
            ORG, NS, ["changed"], trunk=CODE, tag_namespaces=[], readable=[CODE], limit=10, ch=ch
        )
        assert [r["memory_key"] for r in stale] == ["plain"]
        linkable = await code_links.linkable_of_namespace(ORG, NS, limit=10, ch=ch)
        assert [r["memory_key"] for r in linkable] == ["plain"]
        lessons = await code_plane_reads.served_excerpts(ORG, [NS], linked, limit=10, ch=ch)
        assert [r["memory_key"] for r in lessons] == ["plain"]
        paths = await code_plane_reads.user_file_paths(
            ORG, USER, [NS], scope=WHOLE_NAMESPACE, ch=ch
        )
        assert paths == ["plain.py"]
        monkeypatch.setattr(for_file, "get_client", lambda: ch)
        assert (await _listed("theirs.py"), await _listed("plain.py")) == ([], ["plain"])
        monkeypatch.setattr(code_links, "_default_client", lambda: hint_ch)
        assert await _hinted() == {"plain.py"}


# --- A tracker record ------------------------------------------------------------------------


# Issue 1 of the namespace, issue 2 of its shadow under set 21, which carries P, and issue 3
# there under set 24, which carries none: tracker records of a binding on Loom's store.
RECORDS = {1: (NS, 0), 2: (SHADOW, 21), 3: (SHADOW, 24)}


@pytest.fixture
def tracker(world: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A binding on Loom's store that reads `NS`, its records on clickhouse-local, read
    under the request scope's loader (`world`)."""
    path = tmp_path / "store"
    docs = [
        {
            "org": tl.ORG,
            "namespace": ns,
            "source_uri": f"github://{tl.REPO}/issues/{n}",
            "title": f"#{n} Crash on start",
            "metadata": "{}",
            "version": 1,
            "ingested_at": "2026-12-01 00:00:00",
            "label_set_id": label,
        }
        for n, (ns, label) in RECORDS.items()
    ]
    item_link_rows.kept(path, ddl("documents"), item_link_rows.insert_sql("loom.documents", docs))
    tl.bind(monkeypatch, tl.loom_row(spec=store_loom.default_spec([NS])))
    tl.reach(monkeypatch, {NS: True})

    async def row_reach(org: str, name: str, role: Any = None) -> bool:
        return name in ("r1", NS)

    # `world`'s loader and the grant of its sets, which `tl.reach` sets aside
    monkeypatch.setattr(label_scope, "_loader", namespace_labels.request_scope)
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 120_000)
    monkeypatch.setattr(settings, "tracker_loom_store_cache_ttl_s", 0.0)

    def respond(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return clickhouse_local.run([], sql, params, path=path)

    tl.install(monkeypatch, tl.LoomGate(respond=respond))


@needs_clickhouse
async def test_a_tracker_record_with_items_is_served_to_no_earlier_client(tracker: None) -> None:
    """A tracker read renders the request's condition on `loom.documents`, whose rows name
    no writer of their own: under an earlier client's scope it serves no record of a set
    that carries items, and its answer counts the documents of those sets. Fails when such
    a record is served, or the entry does not count it; with `include_per_item` it is."""

    async def read() -> list[int]:
        # a source per request, which reads its caller's scope once
        source = TrackerSource(tl.ORG, tl.NAMESPACE)
        return sorted(await source.items_by_number(tl.ORG, tl.NAMESPACE, list(RECORDS)))

    served, entry = await _served(read, "tracker.duplicate_check")
    assert served == [1, 3]
    _counted_both(entry)
    _new_request()
    asked = RequestFacts(op="tracker.duplicate_check", transport="http")
    with per_item_scope.bound(per_item_scope.resolve(CensusClass.READ, True, asked)):
        assert await read() == [1, 2, 3]
