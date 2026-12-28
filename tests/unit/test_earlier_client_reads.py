"""What an earlier client's code, namespace check and tracker reads serve and count.

An HTTP call that names no build at or above its client's entry and sends no
`include_per_item` on one of `client_build.EARLIER_AUTOMATIC_READS` serves every item its
check admits and only the caller's own per-item rows, and counts what it leaves out. A code
answer's lessons and personalization and a namespace check's samples are memory rows: each
read renders its label scope on `loom.memory`, and a check's embedding side on
`loom.memory_embeddings`, so the caller's own row of a set that carries items is served and
another writer's row of it is left out. Each of these ops counts from its start
(`per_item_scope.counted`) and its answer carries the `include_per_item` entry, which counts
the documents of the label sets whose other writers' rows its scopes leave out. A tracker
record has no writer of its own, so the tracker reads, on `loom.documents`, serve no
per-item record under `own`.

A defect these fail on: an earlier client's lesson, personalized path or sample of its own
labelled row left out, another writer's served, an answer with no entry, or a check
statement that fails under the scope."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, fail_closed, namespace_labels
from server.auth.namespace_labels import NamespaceLabelFacts, ShadowSet, ShadowSets, _OrgState
from server.core import label_scope, per_item_scope, pg
from server.core.client_build import EARLIER_AUTOMATIC_READS
from server.core.label_scope import ItemRef, ItemsChecked, LabelScope, RequestedRow
from server.core.per_item_scope import Applied, CensusClass, Items, RequestFacts, Rows
from server.identity.app import namespace_validate
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app.code_link_reads import inputs_hash
from server.memory.store import code_links, code_plane_reads, dedup
from server.memory.store.reads import live_revisions
from server.operations import content
from server.operations.registry import OPERATIONS_BY_NAME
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

# The code, namespace check and tracker reads on the earlier-client list.
READS = frozenset({
    "code.bisect_candidates", "code.callees", "code.callers", "code.edit_context",
    "code.enclosing", "code.grep", "code.impact", "code.outline", "code.read", "code.search",
    "code.symbol", "namespace.validate", "tracker.duplicate_check",
})  # fmt: skip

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


def _memory(mid: str, key: str, namespace: str, label: int, actor: str, **more: str) -> str:
    """A VALUES tuple of `_MEMORY_COLUMNS`: an active, low-confidence, unsourced row written
    long ago, naming its file and repository, with `more` over the status and its canonical."""
    status, duplicate_of = more.get("status", "active"), more.get("duplicate_of", "")
    return (
        f"('{ORG}', '{namespace}', 'a', '{USER}', '-', '{key}', 'semantic', '\"{key}\"', 1, "
        f"'{mid}', '{actor}', {label}, {_files(key)}, ['repo:{CODE}'], 0.3, '{status}', "
        f"'{duplicate_of}', '{_sha(mid)}', '2026-01-01 00:00:00')"
    )


_MEMORY_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "memory_id, actor, label_set_id, files, tags, confidence, status, duplicate_of, "
    "content_sha256, updated_at"
)


def _memories(*values: str) -> str:
    return f"INSERT INTO loom.memory ({_MEMORY_COLUMNS}) VALUES " + ", ".join(values)


# Each row of `ROWS` with an embedding row that holds no vector and calls it superseded.
_EMBEDDINGS = (
    "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, memory_key,"
    " memory_type, scope, content_excerpt, embedding_model, embedding, status, label_set_id,"
    " version) VALUES "
    + ", ".join(
        f"('{ORG}', '{ns}', 'a', '{USER}', '-', '{key}', 'semantic', 'shared', '', 'm', [],"
        f" 'superseded', {label}, 1)"
        for key, ns, label, _ in ROWS.values()
    )
)

# A changed link of each row, made from the row as it is now.
_LINKS = (
    "INSERT INTO loom.memory_code_links (org, code_namespace, path, qualified_name, namespace,"
    " memory_id, memory_key, agent, user_id, state, inputs_hash, checked_at) VALUES "
    + ", ".join(
        f"('{ORG}', '{CODE}', '{key}.py', 'f', '{ns}', '{mid}', '{key}', 'a', '{USER}',"
        f" 'changed', '{inputs_hash(_sha(mid), _files(key), CODE, USER)}',"
        " '2026-01-02 00:00:00')"
        for mid, (key, ns, _, _) in ROWS.items()
    )
)


def _rows() -> LocalCH:
    return LocalCH(
        ddl("memory"),
        ddl_less_vector_codec("memory_embeddings"),
        ddl("memory_code_links"),
        _memories(*(_memory(mid, *row) for mid, row in ROWS.items())),
        _EMBEDDINGS,
        _LINKS,
    )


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

    async def no_removals(org: str) -> tuple[()]:
        return ()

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


async def _served[T](read: Callable[[], Awaitable[T]]) -> tuple[T, Applied | None]:
    """`read`'s answer in an earlier client's call that counts from its start, and the
    entry the call's answer carries."""
    _new_request()
    with per_item_scope.bound(_earlier()):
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
async def test_each_read_counts_from_its_start(
    op: str, world: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an op's handler counts nothing, or only once it reads a labelled row: an
    answer that read none carries the entry with nothing left out, one whose read took the
    namespace's scope counts the documents of the sets its other writers' rows carry, and
    one that failed names no count."""
    handler = OPERATIONS_BY_NAME[op].handler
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
        monkeypatch.setattr(handler, "__wrapped__", read)
        _new_request()
        with per_item_scope.bound(_earlier(op)):
            if read is fail:
                with pytest.raises(RuntimeError):
                    await handler(None)
            else:
                assert await handler(None) is answer
            entry = per_item_scope.applied_entry()
        assert entry is not None and entry.left_out == left_out, read.__name__


# --- A code answer's lessons and personalization ------------------------------------------


@needs_clickhouse
async def test_a_symbols_lessons_serve_the_callers_own_labelled_row(world: None) -> None:
    linked = [(ns, "a", USER, "-", key, mid) for mid, (key, ns, _, _) in ROWS.items()]
    rows, entry = await _served(
        lambda: code_plane_reads.served_excerpts(ORG, [NS], linked, limit=10, ch=_rows())
    )
    assert sorted(r["memory_key"] for r in rows) == ["mine", "plain"]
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


# --- A namespace check's samples ------------------------------------------------------------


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
    ch = LocalCH(
        ddl("memory"),
        _memories(
            *(
                _memory(mid, key, ns, label, actor, status="duplicate", duplicate_of=of)
                for mid, (key, ns, label, actor, of) in ring.items()
            )
        ),
    )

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
    """Each SQL check's rows under `label`, run as `_validate` runs them."""
    found = {}
    for name, (_, _, sql) in namespace_validate._CHECKS.items():
        params = _check_params()
        filled = namespace_validate._filled(sql, label, params)
        if name == "orphan_duplicates":
            found[name] = await namespace_validate._orphan_duplicates(ch, filled, params, label)
        else:
            found[name] = await ch.query_all(filled, params)
    return found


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
async def test_the_status_check_runs_where_a_request_lets_a_version_in() -> None:
    """The status check tests a requested version's id and hash in the HAVING of its
    argMax read of the memory rows: fails when that read does not select them. The
    embedding rows read no requested version, so the requested row has no status pair."""
    requested = RequestedRow(THEIRS, 21, _sha(THEIRS), NS)
    label = LabelScope(
        targets=(NS,), shadows={SHADOW: (24,)}, requested={SHADOW: (requested,)}, org=ORG
    )
    asked = RequestFacts(op="namespace.validate", transport="http")
    with per_item_scope.bound(per_item_scope.resolve(CensusClass.READ, True, asked)):
        found = await _checks(label, _rows())
    assert [r["memory_key"] for r in found["divergent_status"]] == ["plain"]


# --- A tracker record ------------------------------------------------------------------------


def test_a_tracker_record_with_items_is_served_to_no_earlier_client() -> None:
    """A tracker read renders the request's condition on `loom.documents`, whose rows name
    no writer of their own: under an earlier client's scope it reads no set that carries
    items, not even on the caller's rows, and binds no writer."""
    label = LabelScope(
        targets=(NS,),
        shadows={SHADOW: (21, 24)},
        per_item={SHADOW: frozenset({21})},
        own_actor=ME,
        org=ORG,
    )
    params: dict[str, Any] = {}
    with per_item_scope.bound(_earlier("tracker.duplicate_check")):
        label_scope.namespaces_sql(label, params, prefix="lgs")
    assert params["lgs_l0"] == [24]
    assert "lgs_l0_k" not in params and "lgs_o" not in params
