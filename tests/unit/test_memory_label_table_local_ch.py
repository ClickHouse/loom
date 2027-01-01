"""Reads of `loom.memory`, of its history and of its search documents that render the
label condition for the table they read, on clickhouse-local. A reader whose shadow set is
read on its own rows alone (`own_only`, or a set that carries items under per-item `own`)
is served its own row of that set, never another writer's, and none of these reads serves
the version an open publication request names. A list names a key once where the reader
reads its person's kept version and the shared one under one identity."""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as core_ch
from server.core import label_scope, naming, per_item_scope
from server.core.label_scope import LabelScope, RequestedRow
from server.core.past_time import Instants, bound_time
from server.core.per_item_scope import Items, PerItemScope, Rows
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_graph import MemoryLineageInput
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.app import dedup, evidence_reads, upstream, upstream_worklist
from server.memory.app import past_time as reads_at
from server.memory.app.labels import SUPERSEDED_TRACE
from server.memory.domain.read_receipts import MEMORY
from server.memory.domain.upstream import Edge
from server.memory.store import (
    curator,
    history,
    lookups,
    operator_edges,
    past_time,
    reads,
    upstream_reads,
)
from server.memory.store.rows import Identity, version_time
from tests.unit._own_row_readers import LABEL_SET, ORG, OWN_MODES, TARGET, WRITER, own_reader
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

SHADOW = naming.shadow_of(TARGET)
TEXT = "c" * 64
MINE, THEIRS, ASKED = (str(uuid.UUID(int=i)) for i in (1, 2, 3))
# The label set of the version an open publication request names, which the reader holds
# no grant to.
REQUESTED_SET = 9


def _install(monkeypatch: pytest.MonkeyPatch, reader: LabelScope) -> None:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return reader

    monkeypatch.setattr(label_scope, "_loader", load)


def _row(
    memory_id: str,
    *,
    actor: str,
    agent: str,
    version: int = 1,
    label_set: int = LABEL_SET,
    namespace: str = SHADOW,
    status: str = "active",
    source: str = "",
    expires_at: str = "NULL",
) -> dict[str, str]:
    """One version of the key `k`, in the target's shadow unless `namespace` says
    otherwise, under the identity `agent`, as SQL values; `source` is its
    `source_resource_id`, which a lineage names."""
    return {
        "org": f"'{ORG}'",
        "namespace": f"'{namespace}'",
        "agent": f"'{agent}'",
        "user_id": "'-'",
        "session_id": "'-'",
        "memory_key": "'k'",
        "memory_id": f"'{memory_id}'",
        "memory_type": "'fact'",
        "value": "'v'",
        "status": f"'{status}'",
        "content_sha256": f"'{TEXT}'",
        "version": str(version),
        "actor": f"'{actor}'",
        "label_set_id": str(label_set),
        "source_resource_id": f"'{source}'",
        "expires_at": expires_at,
    }


async def _insert(kept: KeptCH, *rows: dict[str, str]) -> None:
    """`rows` in one insert, so one part holds them in the table's sort order."""
    values = ", ".join(f"({', '.join(r.values())})" for r in rows)
    await kept.execute(f"INSERT INTO loom.memory ({', '.join(rows[0])}) VALUES {values}")


async def _write(kept: KeptCH, memory_id: str, *, actor: str, agent: str, **kw: Any) -> None:
    await _insert(kept, _row(memory_id, actor=actor, agent=agent, **kw))


async def _mine_and_theirs(kept: KeptCH) -> None:
    """The reader's row of the set and another writer's row of it, under two identities."""
    await _write(kept, MINE, actor=WRITER, agent="a")
    await _write(kept, THEIRS, actor="other", agent="b")


def _requesting() -> LabelScope:
    """A reader of the target alone that an open publication request names as a holder
    of the shadow's version `ASKED`."""
    asked = RequestedRow(ASKED, REQUESTED_SET, TEXT, TARGET)
    return LabelScope(targets=(TARGET,), org=ORG, requested={SHADOW: (asked,)})


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_curators_read_by_key_serves_the_readers_own_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """Fails when the curator's reads render the condition for no table, where a set read
    on the reader's own rows reads as none."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _mine_and_theirs(kept)
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        rows = await curator.rows_by_key(ORG, TARGET, ["k"], statuses=["active"], limit=10, ch=kept)
    assert [r["id"] for r in rows] == [MINE]


def _open_axis(agent: str) -> MemoryEvidenceInput:
    """memory.evidence of `k` under `agent` and a `*` user and session."""
    return MemoryEvidenceInput(
        org=ORG, namespace=TARGET, agent=agent, user_id="*", session_id="*", memory_key="k"
    )


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_evidence_open_axis_read_serves_the_readers_own_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """`memory.evidence`'s read of a key under an open user or session axis
    (`evidence_reads._key_head`) finds the reader's own row of the set under its agent,
    and another writer's under theirs never. Fails when it renders the condition for no
    table, where a set read on the reader's own rows reads as none."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _mine_and_theirs(kept)
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        mine = await evidence_reads._key_head(kept, _open_axis("a"), WHOLE_NAMESPACE)
        theirs = await evidence_reads._key_head(kept, _open_axis("b"), WHOLE_NAMESPACE)
    assert (mine or {}).get("memory_id") == MINE
    assert theirs is None


async def test_the_evidence_open_axis_read_serves_no_requested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only row of the key is the shadow's version an open publication request names
    the reader as a holder of: the open-axis read answers as for no row, as the links it
    would follow serve none of that version's turns (`named_memories.fill_terms`). Fails
    when it renders the requested version's term."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _write(kept, ASKED, actor="other", agent="a", label_set=REQUESTED_SET)
    _install(monkeypatch, _requesting())
    assert await evidence_reads._key_head(kept, _open_axis("a"), WHOLE_NAMESPACE) is None


@pytest.mark.parametrize("own", OWN_MODES)
async def test_an_identifier_lookup_finds_the_readers_own_document(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """`memory.ask`'s identifier lookup reads the search documents, whose own-row term
    finds the writer on the memory row each one is of. Fails when it names no table."""
    kept = KeptCH(tmp_path, ddl("memory"), ddl_less_vector_codec("memory_embeddings"))
    await _mine_and_theirs(kept)
    for agent in ("a", "b"):
        document = {
            "org": f"'{ORG}'",
            "namespace": f"'{SHADOW}'",
            "agent": f"'{agent}'",
            "user_id": "'-'",
            "session_id": "'-'",
            "memory_key": "'k'",
            "memory_type": "'fact'",
            "scope": "'private'",
            "status": "'active'",
            "content_excerpt": "'PR 109741 was merged'",
            "embedding_dim": "1",
            "embedding": "[0.1]",
            "version": "1",
            "label_set_id": str(LABEL_SET),
        }
        await kept.execute(
            f"INSERT INTO loom.memory_embeddings ({', '.join(document)}) "
            f"SELECT {', '.join(document.values())}"
        )
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        found = await lookups.find_by_identifier(
            org=ORG,
            namespace=TARGET,
            identifiers=["109741"],
            session_id=None,
            session_ids=[],
            ch=kept,
            run_id=None,
            agent="*",
            user_id=None,
        )
    assert [row["agent"] for row in found] == ["a"]


async def test_the_curators_reads_report_no_requested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The curator reports on the namespace's rows and feeds its model step, so the
    version an open publication request names is none of them."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _write(kept, ASKED, actor="other", agent="a", label_set=REQUESTED_SET)
    _install(monkeypatch, _requesting())
    rows = await curator.rows_by_key(ORG, TARGET, ["k"], statuses=["active"], limit=10, ch=kept)
    assert rows == []


def _lineage(monkeypatch: pytest.MonkeyPatch, kept: KeptCH) -> MemoryLineageInput:
    monkeypatch.setattr(core_ch, "get_client", lambda: kept)
    return MemoryLineageInput(org=ORG, namespace=TARGET, agent="a", memory_key="k")


async def test_a_lineage_reads_no_requested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The only row of the key is the shadow's version an open publication request names
    the reader as a holder of: the lineage finds no row. Fails when the lineage reads
    the requested version."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _write(kept, ASKED, actor="other", agent="a", label_set=REQUESTED_SET)
    _install(monkeypatch, _requesting())
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert not lineage.found


def _target_row(memory_id: str, *, agent: str, version: int, **kw: Any) -> dict[str, str]:
    """A row of the key in the target, by another writer, under no label set."""
    return _row(
        memory_id, actor="other", agent=agent, version=version, label_set=0, namespace=TARGET, **kw
    )


async def test_a_lineage_names_the_newest_of_the_keys_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two identities hold the key in the target, the second written later: the lineage
    names the newer row, as a key read with an open axis serves it. Fails when the read
    takes the first row in the table's order."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(MINE, agent="a", version=1, source="older"),
        _target_row(THEIRS, agent="b", version=2, source="newer"),
    )
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert lineage.source_resource_id == "newer"


async def test_a_lineage_names_a_served_row_before_a_newer_superseded_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newer of two rows of the key is superseded: the lineage names the served one,
    as a key read serves it. Fails when the newest row answers whatever its status."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(MINE, agent="a", version=2, status="superseded"),
        _target_row(THEIRS, agent="b", version=1, source="served"),
    )
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert lineage.source_resource_id == "served"


async def test_a_lineage_names_the_readers_newer_own_row_over_the_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's own row in the shadow is newer than the target's row of the key: the
    lineage names the own row, as `memory.get` serves the newer of the two. Fails when the
    target's row answers first."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(THEIRS, agent="a", version=1, source="target"),
        _row(MINE, actor=WRITER, agent="a", version=2, source="own row"),
    )
    reader, _ = own_reader("own_only")
    _install(monkeypatch, reader)
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert lineage.source_resource_id == "own row"


async def test_a_lineage_names_no_row_past_its_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The newer of two served rows of the key is past its `expires_at`: the lineage names
    the live one, as `memory.get` serves it. Fails when the expired row answers."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(MINE, agent="a", version=1, source="live"),
        _target_row(THEIRS, agent="b", version=2, expires_at="now() - INTERVAL 1 DAY"),
    )
    lineage = await dedup._lineage_from_memory_tags(_lineage(monkeypatch, kept))
    assert lineage.source_resource_id == "live"


async def _versions(kept: KeptCH, *rows: dict[str, str]) -> None:
    """`rows` in the history too, in one insert, as the history's view copies a write."""
    values = ", ".join(f"({', '.join(r.values())})" for r in rows)
    await kept.execute(f"INSERT INTO loom.memory_versions ({', '.join(rows[0])}) VALUES {values}")


async def _statuses(kept: KeptCH) -> Any:
    ids = [MINE, THEIRS, ASKED]
    found = await reads.statuses_by_ids(ORG, TARGET, ids, scope=WHOLE_NAMESPACE, ch=kept)
    return sorted(r["memory_id"] for r in found)


async def _newest_versions(kept: KeptCH) -> Any:
    return sorted(
        await reads.versions_by_ids(
            ORG, TARGET, [MINE, THEIRS, ASKED], scope=WHOLE_NAMESPACE, ch=kept
        )
    )


async def _heads(kept: KeptCH) -> Any:
    heads = await reads.heads_at_keys(ORG, [TARGET], ["k"], ch=kept)
    return sorted(h.memory_id for held in heads.values() for h in held)


async def _served_heads(kept: KeptCH) -> Any:
    rows = await reads.served_heads_holding(ORG, TARGET, [("k", TEXT)], ch=kept)
    return sorted(str(r["memory_id"]) for r in rows)


async def _tally(kept: KeptCH) -> Any:
    return (await reads.live_tally(ORG, TARGET, scope=WHOLE_NAMESPACE, ch=kept))[0]


async def _writers(kept: KeptCH) -> Any:
    tally = await reads.identity_tally(
        ORG, TARGET, "agent", scope=WHOLE_NAMESPACE, limit=5, ch=kept
    )
    return tally[1]


async def _live_rows(kept: KeptCH) -> Any:
    return await reads.live_row_count(ORG, TARGET, ch=kept)


async def _actors(kept: KeptCH) -> Any:
    found = await reads.actors_by_key(ORG, [(SHADOW, "k")], scope=WHOLE_NAMESPACE, ch=kept)
    return [r["actor"] for r in found.get((SHADOW, "k"), [])]


async def _fact_guard(kept: KeptCH) -> Any:
    return await reads.key_holds_established_fact(ORG, TARGET, "k", ch=kept)


async def _history(kept: KeptCH) -> Any:
    every = Identity(org=ORG, namespace=TARGET, agent="*")
    listed = await history.list_history(every, "k", scope=WHOLE_NAMESPACE, ch=kept)
    return sorted(v.memory_id for v in listed)


async def _holder(kept: KeptCH) -> Any:
    return await past_time.holders_at(
        ORG, TARGET, ["k"], 2**62, user_id=None, scope=WHOLE_NAMESPACE, ch=kept
    )


async def _keys_of_ids(kept: KeptCH) -> Any:
    found = [
        await past_time.key_of_id(ORG, TARGET, memory_id, scope=WHOLE_NAMESPACE, ch=kept)
        for memory_id in (MINE, ASKED)
    ]
    return [key for key in found if key is not None]


async def _key_versions(kept: KeptCH) -> Any:
    rows = await history.key_versions(ORG, TARGET, "k", limit=10, ch=kept)
    return [int(r["version"]) for r in rows]


async def _changes(kept: KeptCH) -> Any:
    query = past_time.ChangeQuery(
        org=ORG,
        namespace=TARGET,
        agent=None,
        user_id=None,
        session_id=None,
        since_ns=0,
        until_ns=time.time_ns(),
        now_s=int(time.time()),
    )
    return await past_time.change_counts(query, scope=WHOLE_NAMESPACE, ch=kept)


# Reads of the namespace's memory rows or their history, each with what it answers when it
# serves the reader's own row of the set and not the other writer's, and when it serves no
# row.
OWN_ROW_READS: dict[str, tuple[Callable[[KeptCH], Awaitable[Any]], Any, Any]] = {
    "statuses_by_ids": (_statuses, [MINE], []),
    "versions_by_ids": (_newest_versions, [MINE], []),
    "heads_at_keys": (_heads, [MINE], []),
    "served_heads_holding": (_served_heads, [MINE], []),
    "live_tally": (_tally, 1, 0),
    "identity_tally": (_writers, [("a", 1)], []),
    "live_row_count": (_live_rows, 1, 0),
    "actors_by_key": (_actors, [WRITER], []),
    "key_holds_established_fact": (_fact_guard, True, False),
    "list_history": (_history, [MINE], []),
    "key_versions": (_key_versions, [1], []),
    "holders_at": (_holder, {"k": ("a", "-", "-", "k")}, {}),
    "key_of_id": (_keys_of_ids, [("a", "-", "-", "k")], []),
    "change_counts": (_changes, {"added": 1}, {}),
}


@pytest.mark.parametrize("read", sorted(OWN_ROW_READS))
@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_read_of_the_rows_serves_the_readers_own_row_of_the_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str, read: str
) -> None:
    """Each read answers for the reader's own row of the set and not for the other
    writer's. Fails when the read renders its condition, or the names it reads, for no
    table, where a set read on the reader's own rows reads as none."""
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    mine = _row(MINE, actor=WRITER, agent="a")
    theirs = _row(THEIRS, actor="other", agent="b")
    await _insert(kept, mine, theirs)
    await _versions(kept, mine, theirs)
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    run, expected, _ = OWN_ROW_READS[read]
    with block:
        assert await run(kept) == expected


@pytest.mark.parametrize("read", sorted(OWN_ROW_READS))
async def test_a_read_of_the_rows_serves_no_requested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    """The key's one row is the shadow's version an open publication request names the
    reader as a holder of: each read answers as for no row, as only a point read of the
    live heads serves that version. Fails when a read renders the requested version's term
    on the heads, or reads the shadow's name for it."""
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    asked = _row(ASKED, actor="other", agent="a", label_set=REQUESTED_SET)
    await _insert(kept, asked)
    await _versions(kept, asked)
    _install(monkeypatch, _requesting())
    run, _, none = OWN_ROW_READS[read]
    assert await run(kept) == none


@pytest.mark.parametrize("mine_first", [True, False])
async def test_a_history_read_judges_each_version_by_its_own_writer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mine_first: bool
) -> None:
    """One identity holds two versions of the key in the shadow, of a set the reader reads
    on its own rows alone, one the reader wrote and one another writer wrote: the history
    reads serve the reader's version alone, and a read that judges the identity by its
    newest version (`holders_at`) names it only when that version is the reader's. Fails
    when a version is judged by another version's writer."""
    kept = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    writers = (WRITER, "other") if mine_first else ("other", WRITER)
    versions = [
        _row(MINE, actor=actor, agent="a", version=version)
        | {"value": f"'{text}'", "content_sha256": f"'{text * 64}'"}
        for version, actor, text in zip((1, 2), writers, "de", strict=True)
    ]
    await _versions(kept, *versions)
    await _insert(kept, versions[-1])
    reader, _ = own_reader("own_only")
    _install(monkeypatch, reader)
    mine = 1 if mine_first else 2
    every = Identity(org=ORG, namespace=TARGET, agent="*")
    listed = await history.list_history(every, "k", scope=WHOLE_NAMESPACE, ch=kept)
    assert [(v.version, v.actor) for v in listed] == [(mine, WRITER)]
    assert await _key_versions(kept) == [mine]
    held = await _holder(kept)
    assert held == ({} if mine_first else {"k": ("a", "-", "-", "k")})


# The label set of the reader's person's kept version of the key.
KEPT_SET = 11


@pytest.mark.parametrize("item_rows", [Rows.ADMITTED, Rows.OWN])
async def test_a_list_names_a_key_once_where_the_kept_version_is_read_on_own_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, item_rows: Rows
) -> None:
    """The target holds the shared row of the key and its shadow the reader's kept version
    under the same identity, of a kept set read on the reader's own rows alone: the list
    and its count name the key once, by the version `memory.get` serves, the kept one.
    Fails when the condition that keeps one version of a key reads no set read on the
    reader's own rows, and the list serves both versions."""
    kept = KeptCH(tmp_path, ddl("memory"))
    await _insert(
        kept,
        _target_row(THEIRS, agent="a", version=1),
        _row(MINE, actor=WRITER, agent="a", version=2, label_set=KEPT_SET),
    )
    reader = LabelScope(
        targets=(TARGET,),
        org=ORG,
        own_only={SHADOW: frozenset({KEPT_SET})},
        own_actor=WRITER,
        kept={SHADOW: frozenset({KEPT_SET})},
    )
    _install(monkeypatch, reader)
    identity = Identity(org=ORG, namespace=TARGET, agent="a")
    with per_item_scope.bound(PerItemScope(Items.NONE, item_rows, own_actor=WRITER)):
        listed = await reads.list_by_namespace(identity, scope=WHOLE_NAMESPACE, ch=kept)
        counted = await reads.count_by_namespace(identity, scope=WHOLE_NAMESPACE, ch=kept)
    assert [(r.namespace, r.version) for r in listed] == [(SHADOW, 2)]
    assert counted == 1


# A reader of a set of the shadow on its own rows alone, beside another writer's older row of
# that set there: each read below answers, and sends its statements, as for the namespace
# without that row.


def _theirs_older(**kw: Any) -> dict[str, str]:
    """Another writer's row of the set, older than the reader's, under an identity and key
    that sort before the reader's."""
    return _row(THEIRS, actor="other", agent="0", version=5, **kw) | {"memory_key": "'j'"}


async def _with_and_without_theirs(
    tmp_path: Path,
    rows: list[dict[str, str]],
    theirs: dict[str, str],
    read: Callable[[KeptCH], Awaitable[Any]],
) -> tuple[Any, Any]:
    """What `read` answers over `rows` in the memory rows and their history, and over
    `rows` beside `theirs`."""
    answers = []
    for name, held in (("without", rows), ("with", [theirs, *rows])):
        kept = KeptCH(
            tmp_path / name,
            ddl("memory"),
            ddl("memory_versions"),
            ddl("namespaces"),
            ddl("org_retention"),
        )
        await _insert(kept, *held)
        await _versions(kept, *held)
        answers.append(await read(kept))
    return answers[0], answers[1]


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_facts_of_the_whole_history_count_no_other_writers_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """Where the namespace's history starts (`oldest_version`, a rollback's floor of the
    namespace's own name) and whether a time is before it are read under the reader's
    whole condition, each version with its writer: the reader's own row of the shadow
    counts, and another writer's older row there does not. Fails when the condition names
    no table, which leaves the reader's own row out, or when the other writer's row
    counts."""
    target = _target_row(ASKED, agent="t", version=20) | {"memory_key": "'t'"}
    mine = _row(MINE, actor=WRITER, agent="a", version=15)
    reader, block = own_reader(own)
    _install(monkeypatch, reader)

    async def facts(kept: KeptCH) -> Any:
        label = await label_scope.scope(ORG, [TARGET])
        return (
            await history.earliest_version_in_namespace(ORG, TARGET, ch=kept),
            await past_time.oldest_version(
                ORG, TARGET, label=label, scope=WHOLE_NAMESPACE, ch=kept
            ),
            await past_time.before_retained_history(
                ORG, TARGET, 10, label=label, scope=WHOLE_NAMESPACE, ch=kept
            ),
            await past_time.before_retained_history(
                ORG, TARGET, 17, label=label, scope=WHOLE_NAMESPACE, ch=kept
            ),
        )

    with block:
        without, with_theirs = await _with_and_without_theirs(
            tmp_path, [target, mine], _theirs_older(), facts
        )
    assert without == (20, 15, True, False)
    assert with_theirs == without


class _Counted(KeptCH):
    """A `KeptCH` that keeps each read it answers."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.sent.append(sql)
        return await super().query_all(sql, params, **kw)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        self.sent.append(sql)
        return await super().query_one(sql, params)


@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_list_at_another_time_sends_no_statement_for_another_writers_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """A page of one entry lists the reader's own key, with the statements of a namespace
    that holds no other row: the reduction that names the keys judges each version, so
    another writer's key that sorts first is never named, judged and dropped by a further
    run. Fails when the reduction reads the shadow by its names alone."""
    rows = [_row(MINE, actor=WRITER, agent="a", version=10)]
    pages = []
    for name, held in (("without", rows), ("with", [_theirs_older(), *rows])):
        reader, block = own_reader(own)
        _install(monkeypatch, reader)
        kept = _Counted(
            tmp_path / name,
            ddl("memory"),
            ddl("memory_versions"),
            ddl("namespaces"),
            ddl("org_retention"),
        )
        await _insert(kept, *held)
        await _versions(kept, *held)
        monkeypatch.setattr(past_time, "_default_client", lambda kept=kept: kept)
        kept.sent.clear()
        with block:
            page = await reads_at.read_scope(
                past_time.ScopeQuery(ORG, TARGET, "*", "*", "*"),
                Instants(clock="record", record_ns=time.time_ns()),
                after=None,
                limit=1,
                stated_dates_only=False,
                rule=reads_at.ReadRule(("active",), ("active",), expiry_applies=False),
                lists=lambda answer: answer.found,
            )
        pages.append((list(page.answers), len(kept.sent)))
    assert pages[0][0] == [("a", "-", "-", "k")]
    assert pages[1] == pages[0]


@pytest.mark.parametrize("own", OWN_MODES)
@pytest.mark.parametrize("kind", ["fact", "requirement"])
async def test_the_state_leg_runs_for_the_readers_own_row_and_not_another_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str, kind: str
) -> None:
    """The upstream reads run a state leg for a requirement row of the reader's own, and
    not for another writer's of the same set. Fails when the check reads the shadow by its
    names alone, which counts the other writer's row, or leaves the shadow out."""
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    mine = _row(MINE, actor=WRITER, agent="a", version=10) | {"memory_type": f"'{kind}'"}
    theirs = _theirs_older() | {"memory_type": "'requirement'"}

    async def holds(kept: KeptCH) -> bool:
        return await upstream_reads.holds_state_rows(ORG, TARGET, scope=WHOLE_NAMESPACE, ch=kept)

    with block:
        without, with_theirs = await _with_and_without_theirs(tmp_path, [mine], theirs, holds)
    assert without is (kind == "requirement")
    assert with_theirs is without


@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_change_page_sends_no_statement_for_another_writers_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """A page of one entry of `memory.changes`, its spans as short as a page allows, lists
    the reader's own key with the statements of a namespace that holds no other row: the
    reads that end a span and name the touched keys test each version, so another writer's
    key that sorts first neither ends a span nor sends a further one. Fails when they read
    the shadow by its names alone."""
    monkeypatch.setattr(past_time, "_SPAN_FLOOR", 1)
    rows = [_row(MINE, actor=WRITER, agent="a", version=10)]
    pages = []
    for name, held in (("without", rows), ("with", [_theirs_older(), *rows])):
        reader, block = own_reader(own)
        _install(monkeypatch, reader)
        kept = _Counted(tmp_path / name, ddl("memory"), ddl("memory_versions"))
        await _insert(kept, *held)
        await _versions(kept, *held)
        query = past_time.ChangeQuery(
            org=ORG,
            namespace=TARGET,
            agent=None,
            user_id=None,
            session_id=None,
            since_ns=0,
            until_ns=time.time_ns(),
            now_s=int(time.time()),
        )
        kept.sent.clear()
        with block:
            page = await past_time.changed_keys(
                query, scope=WHOLE_NAMESPACE, kinds=[], after=None, limit=1, ch=kept
            )
        assert page is not None
        pages.append(([(c.key, c.kind) for c in page.keys], page.more, len(kept.sent)))
    assert pages[0][:2] == ([(("a", "-", "-", "k"), "added")], False)
    assert pages[1] == pages[0]


# The reader's own row of the key in the target, and another writer's later row of the
# same identity in the shadow, of the set the reader reads on its own rows alone, with
# another text: what a read at another time answers for the key must not depend on it.
_WRITTEN, _THEIRS_LATER = 10, 20


def _mine_in_target() -> dict[str, str]:
    return _row(MINE, actor=WRITER, agent="a", version=_WRITTEN, label_set=0, namespace=TARGET)


def _theirs_later() -> dict[str, str]:
    return _row(THEIRS, actor="other", agent="a", version=_THEIRS_LATER) | {
        "value": "'w'",
        "content_sha256": f"'{'d' * 64}'",
    }


def _at_another_time(monkeypatch: pytest.MonkeyPatch, kept: KeptCH) -> None:
    """The reads at another time on `kept`, with no erasure and no deletion to match."""

    async def no_fence(*_a: Any, **_k: Any) -> tuple[reads_at.Fence, dict[Any, Any]]:
        return reads_at.Fence(), {}

    async def no_refusal(*_a: Any, **_k: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(past_time, "_default_client", lambda: kept)
    monkeypatch.setattr(reads_at, "_fence_and_sizes", no_fence)
    monkeypatch.setattr(reads_at, "_refused", no_refusal)
    monkeypatch.setattr(reads_at, "request_scope", lambda: WHOLE_NAMESPACE)
    monkeypatch.setattr(reads_at.settings, "retention_memory_days", 0)


@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_read_at_another_time_answers_as_the_live_read_beside_another_writers_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The live read serves the reader's row in the target, the other writer's later row
    being one it cannot read. A read at another time, after that row's write and between
    the two writes, serves the same version, never superseded and current, as it does
    where the shadow holds nothing. Fails when the key is judged over its versions under
    both names: the other writer's version then decides after its write and hides the key,
    and between the writes dates the reader's version as superseded and changed."""
    answers = []
    for name, held in (
        ("without", [_mine_in_target()]),
        ("with", [_mine_in_target(), _theirs_later()]),
    ):
        reader, block = own_reader(own)
        _install(monkeypatch, reader)
        kept = KeptCH(
            tmp_path / name,
            ddl("memory"),
            ddl("memory_versions"),
            ddl("namespaces"),
            ddl("org_retention"),
        )
        await _insert(kept, *held)
        await _versions(kept, *held)
        _at_another_time(monkeypatch, kept)
        with block:
            live = await reads.get_by_key(
                Identity(org=ORG, namespace=TARGET, agent="a"), "k", scope=WHOLE_NAMESPACE, ch=kept
            )
            found: list[Any] = [None if live is None else (live.namespace, live.version)]
            for bound in (_THEIRS_LATER + 5, _WRITTEN + 5):
                read = await reads_at.read_keys(
                    ORG, TARGET, ("a", "-", "-"), ["k"], Instants(clock="record", record_ns=bound)
                )
                answer = read.answers["k"]
                row = answer.row
                found.append(
                    None
                    if row is None
                    else (row.namespace, row.version, answer.superseded_at, answer.since)
                )
        answers.append(found)
    assert answers[0] == [
        (TARGET, _WRITTEN),
        (TARGET, _WRITTEN, None, "current"),
        (TARGET, _WRITTEN, None, "current"),
    ]
    assert answers[1] == answers[0]


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_upstream_ladder_lists_the_readers_row_beside_another_writers_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The upstream rule's ladder lists the reader's version in the target, uncut, as it
    does where the shadow holds nothing: the other writer's later version of the identity
    is under a name whose head the reader cannot read. Fails when the identity's list is
    cut there, so the rule answers unknown for the key."""

    async def ladder(kept: KeptCH) -> Any:
        versions, cut, _ = await upstream_reads.ladder_versions(
            ORG, TARGET, ["k"], scope=WHOLE_NAMESPACE, ch=kept
        )
        return [(v.namespace, v.version) for v in versions["k"]], cut

    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        without, with_theirs = await _with_and_without_theirs(
            tmp_path, [_mine_in_target()], _theirs_later(), ladder
        )
    assert without == ([(TARGET, _WRITTEN)], set())
    assert with_theirs == without


def _stamp(at: datetime) -> int:
    """The version stamp of the second `at`."""
    return int(at.timestamp()) * 1_000_000_000


def _second(version: int) -> str:
    """The second of the version stamp `version`, as a `DateTime` literal."""
    at = datetime.fromtimestamp(version // 1_000_000_000, UTC)
    return f"'{at:%Y-%m-%d %H:%M:%S}'"


def _query(since_ns: int, until_ns: int) -> past_time.ChangeQuery:
    """The change read of the target's keys between two record bounds."""
    return past_time.ChangeQuery(
        org=ORG,
        namespace=TARGET,
        agent=None,
        user_id=None,
        session_id=None,
        since_ns=since_ns,
        until_ns=until_ns,
        now_s=int(time.time()),
    )


_KEY = ("a", "-", "-", "k")


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_change_feed_lists_the_readers_key_beside_another_writers_later_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The reader wrote the key in the target, and another writer later wrote the same
    identity in the shadow, a row the reader cannot read. The change feed lists the
    reader's key as added and counts it, as where the shadow holds nothing. Fails when
    the key is decided over both names: the other writer's version is then the newest at
    the later bound and hides the key."""
    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    query = _query(0, time.time_ns())

    async def changes(kept: KeptCH) -> Any:
        page = await past_time.changed_keys(
            query, scope=WHOLE_NAMESPACE, kinds=[], after=None, limit=10, ch=kept
        )
        assert page is not None
        counts = await past_time.change_counts(query, scope=WHOLE_NAMESPACE, ch=kept)
        return [(c.key, c.kind, c.version_after) for c in page.keys], counts

    with block:
        without, with_theirs = await _with_and_without_theirs(
            tmp_path, [_mine_in_target()], _theirs_later(), changes
        )
    assert without == ([(_KEY, "added", _WRITTEN)], {"added": 1})
    assert with_theirs == without


async def test_a_labelled_rewrite_reads_alike_by_key_in_a_list_and_in_the_change_feed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's key was written in the target and rewritten with a label: the new
    version is in the shadow, of a set the reader reads, and the target's row was deleted
    one stamp later. After the rewrite a read by key, a list and the change feed agree:
    the read and the list serve the shadow's version, and the feed reads the key as
    revised, from the target's version to the shadow's. Fails when the list or the feed
    decides the key over both names, where the target's delete is the newest version: the
    list leaves the key out and the feed reads it as deleted."""
    first = _stamp(datetime.now(UTC) - timedelta(hours=1))
    between, moved_to = first + 300 * 10**9, first + 600 * 10**9
    moved, later = moved_to + 1, first + 1_200 * 10**9
    # Every row names the same columns: one insert takes them all.
    live = {"tombstoned_at": "NULL", "source_trace": "''"}
    rows = [
        _row(MINE, actor=WRITER, agent="a", version=first, label_set=0, namespace=TARGET)
        | live
        | {"created_at": _second(first)},
        _row(MINE, actor=WRITER, agent="a", version=moved_to)
        | live
        | {"created_at": _second(moved_to), "value": "'w'", "content_sha256": f"'{'d' * 64}'"},
        _row(MINE, actor=WRITER, agent="a", version=moved, label_set=0, namespace=TARGET)
        | {
            "tombstoned_at": _second(moved),
            "source_trace": f"'{SUPERSEDED_TRACE}'",
            "created_at": _second(first),
        },
    ]
    _install(monkeypatch, LabelScope(targets=(TARGET,), org=ORG, shadows={SHADOW: (LABEL_SET,)}))
    kept = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_versions"),
        ddl("namespaces"),
        ddl("org_retention"),
        ddl("erasure_requests"),
    )
    await _insert(kept, *rows)
    await _versions(kept, *rows)
    _at_another_time(monkeypatch, kept)
    at = Instants(clock="record", record_ns=later)
    by_key = await reads_at.read_keys(ORG, TARGET, ("a", "-", "-"), ["k"], at)
    page = await reads_at.read_scope(
        past_time.ScopeQuery(ORG, TARGET, "*", "*", "*"),
        at,
        after=None,
        limit=10,
        stated_dates_only=False,
        rule=reads_at.ReadRule(("active",), ("active",), expiry_applies=False),
        lists=lambda answer: answer.found,
    )
    query = _query(between, later)
    changed = await past_time.changed_keys(
        query, scope=WHOLE_NAMESPACE, kinds=[], after=None, limit=10, ch=kept
    )
    counts = await past_time.change_counts(query, scope=WHOLE_NAMESPACE, ch=kept)
    served = [by_key.answers["k"].row, *(a.row for a in page.answers.values())]
    assert [None if r is None else (r.namespace, r.version) for r in served] == [
        (SHADOW, moved_to),
        (SHADOW, moved_to),
    ]
    assert changed is not None
    assert [(c.key, c.kind, c.version_before, c.version_after) for c in changed.keys] == [
        (_KEY, "revised", first, moved_to)
    ]
    assert counts == {"revised": 1}


@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_read_at_another_time_serves_the_readers_version_under_another_writers_many(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """Another writer wrote `VERSIONS_PER_KEY` versions of the identity in the shadow
    after the reader's version in the target, rows the reader cannot read. A read by key
    at a later bound serves the reader's version, and a read of that exact version serves
    it with the statements of a namespace that holds no other row. Fails when the versions
    are limited per identity under both names: the other writer's crowd the reader's out,
    so the read by key serves nothing, and the exact read reads the key a second time."""
    theirs = [
        _theirs_later() | {"version": str(_THEIRS_LATER + i)}
        for i in range(past_time.VERSIONS_PER_KEY)
    ]
    bound = _THEIRS_LATER + past_time.VERSIONS_PER_KEY + 5
    found = []
    for name, held in (("without", [_mine_in_target()]), ("with", [_mine_in_target(), *theirs])):
        reader, block = own_reader(own)
        _install(monkeypatch, reader)
        kept = _Counted(
            tmp_path / name,
            ddl("memory"),
            ddl("memory_versions"),
            ddl("namespaces"),
            ddl("org_retention"),
        )
        await _insert(kept, *held)
        await _versions(kept, *held)
        _at_another_time(monkeypatch, kept)
        with block:
            read = await reads_at.read_keys(
                ORG, TARGET, ("a", "-", "-"), ["k"], Instants(clock="record", record_ns=bound)
            )
            row = read.answers["k"].row
            kept.sent.clear()
            exact = await reads_at.read_versions(
                ORG, TARGET, [(_KEY, _WRITTEN)], started_s=int(time.time()), admitted=True
            )
        found.append(
            (
                None if row is None else (row.namespace, row.version),
                exact.answers[(_KEY, _WRITTEN)].found,
                len(kept.sent),
            )
        )
    assert found[0][:2] == ((TARGET, _WRITTEN), True)
    assert found[1] == found[0]


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_receipt_ladder_lists_the_readers_version_under_another_writers_many(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The ladder a run's receipts are matched on (`store.ladder`) lists the reader's
    version in the target beside more than `LADDER_VERSIONS` versions another writer
    wrote of the identity in the shadow, and reads it as whole, as where those are not
    there: the shadow's list, cut past `LADDER_VERSIONS`, is of a head the reader cannot
    read. Fails when the list is limited per identity under both names, which leaves the
    reader's version out, or when a list whose newest version the reader cannot read
    counts as cut."""
    monkeypatch.setattr(past_time, "LADDER_VERSIONS", 4)
    theirs = [_theirs_later() | {"version": str(_THEIRS_LATER + i)} for i in range(5)]
    listed = []
    for name, held in (("without", [_mine_in_target()]), ("with", [_mine_in_target(), *theirs])):
        reader, block = own_reader(own)
        _install(monkeypatch, reader)
        kept = KeptCH(tmp_path / name, ddl("memory"), ddl("memory_versions"))
        await _insert(kept, *held)
        await _versions(kept, *held)
        with block:
            out, cut = await past_time.ladder(ORG, TARGET, ["k"], scope=WHOLE_NAMESPACE, ch=kept)
        listed.append(((_KEY, _WRITTEN) in [(v.key_id, v.version) for v in out["k"]], cut))
    assert listed == [(True, {}), (True, {})]


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_upstream_ladder_is_not_cut_by_another_writers_row_below_the_readers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The reader wrote the key in the target, and later its own row of the identity in
    the shadow; another writer's row of the identity sits in the shadow between the two,
    one the reader cannot read, with nothing below it there. The rule's ladder lists both
    of the reader's versions, uncut, as where that row is not there: before the reader's
    row the shadow held no head the reader may read, so the target's version stood for
    that time. Fails when the hidden version cuts the identity under both names."""
    mine_there = _row(MINE, actor=WRITER, agent="a", version=30)
    theirs = _row(THEIRS, actor="other", agent="a", version=15)

    async def ladder(kept: KeptCH) -> Any:
        versions, cut, _ = await upstream_reads.ladder_versions(
            ORG, TARGET, ["k"], scope=WHOLE_NAMESPACE, ch=kept
        )
        return [(v.namespace, v.version) for v in versions["k"]], cut

    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        without, with_theirs = await _with_and_without_theirs(
            tmp_path, [_mine_in_target(), mine_there], theirs, ladder
        )
    assert without == ([(SHADOW, 30), (TARGET, _WRITTEN)], set())
    assert with_theirs == without


@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_head_the_history_lacks_is_behind_beside_another_writers_history_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The reader's own head in the shadow has no history row yet, and the history holds
    another writer's row of the same identity there, one the reader cannot read. The head
    counts as one the history lacks, as where that row is not there. Fails when the
    history's rows are read by the names alone, so the other writer's row stands for the
    head's."""
    head = _row(MINE, actor=WRITER, agent="a", version=30)
    found = []
    theirs = _row(THEIRS, actor="other", agent="a", version=15)
    for name, history_rows in (("without", []), ("with", [theirs])):
        reader, block = own_reader(own)
        _install(monkeypatch, reader)
        kept = KeptCH(
            tmp_path / name, ddl("memory"), ddl("memory_versions"), ddl("erasure_requests")
        )
        await _insert(kept, head)
        if history_rows:
            await _versions(kept, *history_rows)
        with block:
            behind = await past_time.heads_behind(
                past_time.ScopeQuery(ORG, TARGET, "*", "*", "*"),
                time.time_ns(),
                scope=WHOLE_NAMESPACE,
                after=None,
                up_to=None,
                since_s=0,
                margin_s=0,
                ch=kept,
            )
        found.append({key: h.version for key, h in behind.items()})
    assert found[0] == {_KEY: 30}
    assert found[1] == found[0]


# The worklist's day: the key's first version, and the edge that rests on it an hour later,
# which the key's changes are listed after (`changed_upstreams`).
_START = datetime(2026, 1, 1, tzinfo=UTC)
_EDGE = Edge("d", "k", "depends_on", _START + timedelta(hours=1))


def _at(hours: float, row: dict[str, str], **cols: str) -> dict[str, str]:
    """`row` written `hours` after `_START`, with `cols` in place of its own."""
    return row | {"version": str(_stamp(_START + timedelta(hours=hours))), **cols}


def _edge_batches(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The batches of notes the worklist runs, once a run fills them: `_EDGE` rests on
    `k`, and each batch is the keys of the edges it notes."""
    batches: list[list[str]] = []

    async def edges_into(_org: str, _ns: str, keys: list[str], **_: Any) -> list[Edge]:
        return [_EDGE] if "k" in keys else []

    async def edge_notes(_org: str, _ns: str, batch: list[Edge], *_a: Any, **_k: Any) -> Any:
        batches.append([e.to_key for e in batch])
        return {}

    monkeypatch.setattr(operator_edges, "edges_into", edges_into)
    monkeypatch.setattr(upstream, "edge_notes", edge_notes)
    return batches


async def _worklist_run(
    monkeypatch: pytest.MonkeyPatch, kept: _Counted, batches: list[list[str]]
) -> tuple[list[list[str]], int]:
    """The batches of notes the worklist runs for `_EDGE` over `kept`, and the statements
    it sends."""
    monkeypatch.setattr(upstream_reads, "_default_client", lambda: kept)
    batches.clear()
    sent = len(kept.sent)
    await upstream_worklist.evaluate(
        ORG,
        TARGET,
        scope=WHOLE_NAMESPACE,
        slice_s=60,
        mode="count",
        op="memory.health",
        upstream_key="k",
    )
    return list(batches), len(kept.sent) - sent


async def _worklist_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    own: str,
    worlds: dict[str, list[dict[str, str]]],
) -> list[tuple[list[list[str]], int]]:
    """For each of `worlds`, the rows of the memory and its history, the batches of notes
    the worklist runs for `_EDGE` and the statements it sends."""
    batches = _edge_batches(monkeypatch)
    runs = []
    for name, held in worlds.items():
        reader, block = own_reader(own)
        _install(monkeypatch, reader)
        kept = _Counted(tmp_path / name, ddl("memory"), ddl("memory_versions"))
        await _insert(kept, *held)
        await _versions(kept, *held)
        with block:
            runs.append(await _worklist_run(monkeypatch, kept, batches))
    return runs


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_worklist_runs_no_batch_for_another_writers_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """An edge rests on the reader's key, written after the reader's version; another
    writer later wrote the identity in the shadow, a row the reader cannot read. The
    worklist lists no changed upstream and runs no batch of notes, with the statements of
    a namespace that holds no other row. Fails when the change read compares the versions
    by their names alone, where the other writer's version lists the key and sends a
    batch."""
    mine = _at(0, _mine_in_target())
    theirs = _at(2, _theirs_later())
    runs = await _worklist_runs(
        tmp_path, monkeypatch, own, {"without": [mine], "with": [mine, theirs]}
    )
    assert runs[0][0] == []
    assert runs[1] == runs[0]


# The reader's row of the identity in the shadow, and another writer's there, one the
# reader cannot read; each with the columns a delete and a redaction stamp, unset.
_UNSTAMPED = {"tombstoned_at": "NULL", "redacted_at": "NULL"}


def _mine_there() -> dict[str, str]:
    return _row(MINE, actor=WRITER, agent="a") | _UNSTAMPED


def _theirs_there() -> dict[str, str]:
    return _row(THEIRS, actor="other", agent="a") | _UNSTAMPED | {"content_sha256": f"'{'d' * 64}'"}


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_worklist_runs_no_batch_for_another_writers_write_over_its_hidden_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """Before the edge, another writer wrote the identity in the shadow over the reader's
    row there, a row the reader cannot read, which hides the reader's row from then on.
    After the edge that writer updates its row, then deletes it, or a redaction stamps
    the row in place. Each leaves the shadow's head hidden, so the worklist runs no batch
    of notes, with the statements of the day before. Fails when a version the reader
    cannot read is a change wherever a readable one lies below it, or at a redaction's
    time: the other writer's write lists the key and sends a batch."""
    mine, theirs = _at(0, _mine_there()), _at(0.5, _theirs_there())
    gone = _second(_stamp(_START + timedelta(hours=3)))
    worlds = {
        "before": [mine, theirs],
        "updated": [mine, theirs, _at(2, _theirs_there(), value="'w2'")],
        "deleted": [mine, theirs, _at(3, _theirs_there(), tombstoned_at=gone)],
        "redacted": [mine, theirs | {"value": "'[redacted]'", "redacted_at": gone}],
    }
    runs = await _worklist_runs(tmp_path, monkeypatch, own, worlds)
    assert runs[0][0] == []
    assert runs[1:] == [runs[0]] * 3


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_worklist_lists_the_readers_write_over_another_writers_hidden_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """Before the edge, another writer's row of the identity in the shadow hid the reader's
    row there; after it the reader writes its row again with the same text. The ladder
    then lists the reader's new version where it answered missing, so the worklist runs a
    batch of notes for the key, with the statements of a day whose change is the reader's
    own new text. Fails when the reader's versions are compared with each other alone:
    the new version holds the old one's state, and nothing is listed."""
    mine, theirs = _at(0, _mine_there()), _at(0.5, _theirs_there())
    worlds = {
        "new text": [mine, _at(2, _mine_there(), content_sha256=f"'{'e' * 64}'")],
        "over theirs": [mine, theirs, _at(2, _mine_there())],
    }
    runs = await _worklist_runs(tmp_path, monkeypatch, own, worlds)
    assert runs[0][0] == [["k"]]
    assert runs[1] == runs[0]


@pytest.mark.parametrize("own", OWN_MODES)
async def test_a_version_is_superseded_by_the_readers_shadow_head_not_another_writers_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The reader wrote the key in the target, and later its own row of the identity in
    the shadow, which a read by key serves today; another writer's row of the identity
    sits in the shadow between the two, one the reader cannot read. Read before and after
    that row, the target's version is superseded where the reader's shadow row was
    written, as where that row is not there. Fails when the first version above it in the
    shadow supersedes it, whoever wrote it."""
    # Microseconds apart: a version's time is read to the microsecond.
    mine_there = _row(MINE, actor=WRITER, agent="a", version=30_000)
    theirs = _row(THEIRS, actor="other", agent="a", version=15_000)

    async def read(kept: KeptCH) -> Any:
        _at_another_time(monkeypatch, kept)
        found = []
        for bound in (12_000, 20_000):
            at = Instants(clock="record", record_ns=bound)
            answer = (await reads_at.read_keys(ORG, TARGET, ("a", "-", "-"), ["k"], at)).answers[
                "k"
            ]
            row = answer.row
            found.append(
                None if row is None else (row.namespace, row.version, answer.superseded_at)
            )
        return found

    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        without, with_theirs = await _with_and_without_theirs(
            tmp_path, [_mine_in_target(), mine_there], theirs, read
        )
    assert without == [(TARGET, _WRITTEN, version_time(30_000))] * 2
    assert with_theirs == without


@pytest.mark.parametrize("own", OWN_MODES)
async def test_the_change_read_lists_the_readers_row_another_writer_later_covered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str
) -> None:
    """The reader's row of the identity is in the shadow. After an edge rested on it,
    another writer wrote the identity there, a row the reader cannot read, which now hides
    the reader's row from the ladder and the live read, or, with the reader's row touched
    since, cuts the identity there: the worklist's change read lists the key either way.
    Another writer's row of an identity the reader holds no row of lists nothing, nor does
    the reader's row alone, touched or not. Fails when the change read compares only the
    versions the reader may read: no change of the reader's row follows the edge, so the
    dependent is never flagged."""
    start = datetime(2026, 1, 1, tzinfo=UTC)
    mine = _row(MINE, actor=WRITER, agent="a", version=_stamp(start))
    theirs = _row(THEIRS, actor="other", agent="a", version=_stamp(start + timedelta(hours=2)))
    touched = mine | {"version": str(_stamp(start + timedelta(hours=3)))}
    since = {"k": start + timedelta(hours=1)}
    found = []
    for name, held in (
        ("mine", [mine, touched]),
        ("covered", [mine, theirs]),
        ("between", [mine, theirs, touched]),
        ("theirs", [theirs]),
    ):
        reader, block = own_reader(own)
        _install(monkeypatch, reader)
        kept = KeptCH(tmp_path / name, ddl("memory"), ddl("memory_versions"))
        await _insert(kept, *held)
        await _versions(kept, *held)
        with block:
            changed = await upstream_reads.changed_upstreams(
                ORG, TARGET, since, scope=WHOLE_NAMESPACE, limit=10, ch=kept
            )
        found.append([key for key, _ in changed])
    assert found == [[], ["k"], ["k"], []]


@pytest.mark.parametrize("own", OWN_MODES)
@pytest.mark.parametrize("there", [False, True], ids=["in the target", "in the shadow"])
async def test_a_receipts_version_is_superseded_by_the_readers_next_version_not_another_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, own: str, there: bool
) -> None:
    """A run was served the reader's version of the key in the target; another writer then
    wrote the identity in the shadow, a row the reader cannot read, and the reader later
    wrote the key again, in the target or in the shadow above that writer's row, where a
    read by key serves its own row as the shadow's head. `run.reliance` dates the
    receipt's version as superseded where the reader's next version was written, and
    judges it against that version (`changed` for new text, `current` for the same), as
    where the other writer's row is not there. Fails when the first version above it under
    either name, whoever wrote it, supersedes it: in the target, by its name; in the
    shadow, by its readability."""
    from server.tasks.app import run_as_served
    from server.tasks.domain.reliance import Served, reliance

    # Microseconds apart: a version's time is read to the microsecond.
    first = _row(MINE, actor=WRITER, agent="a", version=10_000, label_set=0, namespace=TARGET)
    again = first | {"version": "30000", "value": "'x'", "content_sha256": f"'{'e' * 64}'"}
    if there:
        again = _row(MINE, actor=WRITER, agent="a", version=30_000)
    theirs = _theirs_later() | {"version": "20000"}
    seen = Served(TARGET, MEMORY, "k", [(TEXT, 10_000, False)], datetime.now(UTC))

    async def served(kept: KeptCH) -> Any:
        _at_another_time(monkeypatch, kept)
        content = run_as_served.Content()
        await run_as_served._memory(
            ORG, TARGET, reliance([seen], [], TARGET), content, int(time.time())
        )
        [revision] = content.revisions[(MEMORY, "k")]
        found = revision.served
        return revision.match, found and (found.version, found.since, found.superseded_at)

    reader, block = own_reader(own)
    _install(monkeypatch, reader)
    with block:
        without, with_theirs = await _with_and_without_theirs(
            tmp_path, [first, again], theirs, served
        )
    since = "current" if there else "changed"
    assert without == ("hash", ("10000", since, bound_time(30_000)))
    assert with_theirs == without


async def test_the_worklist_and_the_ladder_judge_a_set_judged_by_its_entries_alike(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's shadow is capped, so its sets are judged by their entries in SQL
    (`loom.label_sets`), and the reader holds every entry of two sets there: one the scope
    names by id too, and one it does not. The reader's row of the identity there was under
    the first; after the edge the reader writes it again with the same text under the
    second. The upstream ladder lists both versions and cuts nothing, and the worklist
    finds no change and runs no batch of notes, with the statements of a world where the
    new version is under the first set. Fails when the ladder judges a version on the row
    it read, which carries no entries: the new version reads as hidden and the key as
    missing, where the worklist's change read sees no change."""
    named, entries = ["r0#0"], ["r1#0"]
    held = label_scope.label_identity(entries, 0)
    reader = LabelScope(
        targets=(TARGET,),
        org=ORG,
        shadows={SHADOW: (LABEL_SET,)},
        capped=frozenset({SHADOW}),
        admit=label_scope.AdmitContext(allowed=frozenset(named + entries), reader="r"),
    )
    _install(monkeypatch, reader)
    batches = _edge_batches(monkeypatch)
    first = _at(0, _mine_there())
    found = []
    for name, label_set in (("by id", LABEL_SET), ("by entries", held)):
        again = _at(2, _mine_there(), label_set_id=str(label_set))
        kept = _Counted(
            tmp_path / name,
            ddl("memory"),
            ddl("memory_versions"),
            ddl("label_sets"),
            "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces)"
            f" VALUES ('{ORG}', '{SHADOW}', {LABEL_SET}, {named}),"
            f" ('{ORG}', '{SHADOW}', {held}, {entries})",
        )
        await _insert(kept, first, again)
        await _versions(kept, first, again)
        run = await _worklist_run(monkeypatch, kept, batches)
        versions, cut, _ = await upstream_reads.ladder_versions(
            ORG, TARGET, ["k"], scope=WHOLE_NAMESPACE, ch=kept
        )
        listed = [(v.namespace, v.version, v.content_sha256) for v in versions["k"]]
        found.append((run, listed, cut))
    stamps = [int(again["version"]), int(first["version"])]
    assert found[0] == (([], found[0][0][1]), [(SHADOW, v, TEXT) for v in stamps], set())
    assert found[1] == found[0]


async def test_the_receipt_ladder_counts_the_cut_of_a_set_judged_by_its_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reader's shadow is capped, so its sets are judged by their entries in SQL
    (`loom.label_sets`), and the reader holds every entry of the set the identity's
    versions there are under. The identity holds more than `LADDER_VERSIONS` versions
    there, so the ladder names the lowest version it lists as the key's cut, as for a set
    the scope names by id. Fails when the readability of a version is judged on the row
    the ladder read, which carries no entries: the list reads as one whose newest version
    the reader cannot read, and cuts nothing."""
    monkeypatch.setattr(past_time, "LADDER_VERSIONS", 4)
    entries = ["r1#0"]
    held = label_scope.label_identity(entries, 0)
    reader = LabelScope(
        targets=(TARGET,),
        org=ORG,
        shadows={SHADOW: (LABEL_SET,)},
        capped=frozenset({SHADOW}),
        admit=label_scope.AdmitContext(allowed=frozenset(entries), reader="r"),
    )
    _install(monkeypatch, reader)
    kept = KeptCH(
        tmp_path / "capped",
        ddl("memory_versions"),
        ddl("label_sets"),
        "INSERT INTO loom.label_sets (org, namespace, label_set_id, input_namespaces)"
        f" VALUES ('{ORG}', '{SHADOW}', {held}, {entries})",
    )
    await _versions(
        kept, *(_row(MINE, actor="w", agent="a", version=v, label_set=held) for v in range(1, 6))
    )
    out, cut = await past_time.ladder(ORG, TARGET, ["k"], scope=WHOLE_NAMESPACE, ch=kept)
    assert cut == {"k": 2}
    assert [(v.version, v.readable) for v in out["k"]] == [
        (5, True),
        (4, True),
        (3, True),
        (2, True),
    ]


async def test_todays_row_of_a_key_under_two_names_is_the_one_a_read_by_key_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The identity holds a live row in the target and a newer one in the shadow past its
    own expiry, both readable. Today's row of the key is the target's, the head a read by
    key serves (`served_head`), which `run.reliance` shows as the item's row of today.
    Fails when today's rows are keyed by identity alone, where the row read last stands:
    the shadow's expired one here."""
    expired = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    _install(monkeypatch, LabelScope(targets=(TARGET,), org=ORG, shadows={SHADOW: (LABEL_SET,)}))
    target = _row(MINE, actor=WRITER, agent="a", version=10, label_set=0, namespace=TARGET)
    shadow = _row(
        THEIRS, actor=WRITER, agent="a", version=20, expires_at=f"'{expired:%Y-%m-%d %H:%M:%S}'"
    )
    kept = KeptCH(tmp_path / "today", ddl("memory"), ddl("memory_versions"))
    await _insert(kept, target, shadow)
    _at_another_time(monkeypatch, kept)
    today = await reads_at.rows_today(ORG, TARGET, [_KEY])
    assert {key: (row.namespace, row.version) for key, row in today.items()} == {_KEY: (TARGET, 10)}
