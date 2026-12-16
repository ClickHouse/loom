"""The rows `memory.consolidate` clusters, read by its own statement on clickhouse-local
against the real `loom.memory` and `loom.memory_embeddings`: the vector's entities reach
the clustering and the summary under the name both read."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.api.models_admin import MemoryConsolidateInput
from server.memory.app import consolidate
from server.memory.domain import fact_scope
from server.memory.domain.entity_sentinels import (
    NONE_SENTINEL,
    PARSE_FAILED_SENTINEL,
    SENTINEL_ENTITIES,
)
from server.memory.domain.memory_types import JUDGED_ALONE_TYPES
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

_WIDTH = 3072  # the codec's width
_ONES = f"arrayWithConstant({_WIDTH}, 1.)"
# 2379 of 3072 components set: its cosine to `_ONES` is sqrt(2379 / 3072), about 0.88,
# between the request's threshold (0.85) and the 0.92 that clusters with no shared entity.
_PART = f"arrayConcat(arrayWithConstant(2379, 1.), arrayWithConstant({_WIDTH - 2379}, 0.))"
_THRESHOLD = 0.85


def _row(
    key: str,
    age_s: int,
    vector: str,
    entities: list[str],
    memory_id: str | None = None,
    **columns: str,
) -> list[str]:
    """A memory `age_s` seconds old and its vector, which carries `entities`; under
    `memory_id`, or an id the table draws. `columns`: other columns of the memory, each
    with its value as an SQL expression."""
    its_id = f"'{memory_id}'" if memory_id else "generateUUIDv4()"
    names = "".join(f", {name}" for name in columns)
    values = "".join(f", {value}" for value in columns.values())
    return [
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        f"memory_type, value, status, version, created_at, memory_id{names}) VALUES ('o', "
        f"'n', 'a', '-', '-', '{key}', 'semantic', 'value of {key}', 'active', 1, "
        f"now() - {age_s}, {its_id}{values})",
        "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, "
        "memory_key, embedding_model, embedding_dim, embedding, memory_key_embedding, "
        f"entities) VALUES ('o', 'n', 'a', '-', '-', '{key}', 'm', {_WIDTH}, {vector}, "
        f"{vector}, {entities})",
    ]


def _candidates(
    *rows: list[str], ids: tuple[str, ...] = (), keys: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    setup = [*EMBEDDINGS, ddl("memory"), *(statement for row in rows for statement in row)]
    params = {
        "org": "o",
        "ns": "n",
        "agent": "a",
        "uid": "-",
        "limit": 10,
        "model": "m",
        "unmerged": sorted(JUDGED_ALONE_TYPES),
        "sent": sorted(SENTINEL_ENTITIES),
        "age_cutoff": datetime.now(UTC).replace(tzinfo=None),
        "ids": list(ids),
        "keys": list(keys),
    }
    return run(setup, consolidate._CONSOLIDATION_CANDIDATES_SQL, params)


def _summary(cluster: list[dict[str, Any]]) -> dict[str, Any]:
    """The row a merge of `cluster` writes."""
    return consolidate._consolidation_canonical_row(
        MemoryConsolidateInput(org="o", namespace="n", agent="a"),
        cluster,
        canonical_key="dog",
        canonical_value="Bowie eats kibble.",
        content_sha256="0" * 64,
        version=1,
        now=datetime(2024, 1, 1),
        sensitivity="",
    )


def test_two_rows_that_share_an_entity_cluster_below_the_no_entity_cosine() -> None:
    """Fails when the statement answers the entities under a name the clustering does
    not read: the two rows about `bowie` then stay apart at a cosine of 0.88, and the
    two rows with the same vector and no entity in common merge instead."""
    rows = _candidates(
        _row("dog_name", 100, _ONES, ["bowie"]),
        _row("dog_food", 200, _PART, ["bowie", "kibble"]),
        _row("cat_food", 300, _PART, ["acana"]),
    )
    assert [r["memory_key"] for r in rows] == ["dog_name", "dog_food", "cat_food"]
    seed, close = rows[0]["embedding"], rows[1]["embedding"]
    assert _THRESHOLD <= consolidate._cos(seed, close) < 0.92

    clusters = consolidate._cluster_rows(rows, _THRESHOLD)
    assert [[r["memory_key"] for r in c] for c in clusters] == [
        ["dog_name", "dog_food"],
        ["cat_food"],
    ]
    assert [r["entities"] for r in rows] == [["bowie"], ["bowie", "kibble"], ["acana"]]


def test_the_summary_carries_its_sources_entities() -> None:
    """Fails when the summary is written with no entities: the rows it replaces carried
    them, and the entity legs of search would lose the summary."""
    cluster = _candidates(
        _row("dog_name", 100, _ONES, ["bowie"]),
        _row("dog_food", 200, _PART, ["bowie", "kibble"]),
    )
    assert _summary(cluster)["entities"] == ["bowie", "kibble"]


@pytest.mark.parametrize("mark", sorted(SENTINEL_ENTITIES))
def test_an_extractor_mark_is_no_shared_entity(mark: str) -> None:
    """Two rows at a cosine of 0.88 whose only `entities` value is the mark the entity
    extractor leaves on a row with no entity, or on one it could not read. Fails when
    the mark counts as an entity: the two rows, which share none, become one cluster."""
    rows = _candidates(_row("first", 100, _ONES, [mark]), _row("second", 200, _PART, [mark]))
    assert [r["entities"] for r in rows] == [[], []]
    clusters = consolidate._cluster_rows(rows, _THRESHOLD)
    assert [[r["memory_key"] for r in c] for c in clusters] == [["first"], ["second"]]


def test_the_summary_carries_no_extractor_mark() -> None:
    """Two rows with one vector merge whatever their entities. Fails when a source's
    mark reaches the summary: the extractor skips a row whose `entities` are not empty,
    so it would never read the summary's text."""
    cluster = _candidates(
        _row("dog_name", 100, _ONES, ["bowie"]),
        _row("dog_food", 200, _ONES, [NONE_SENTINEL]),
    )
    assert len(consolidate._cluster_rows(cluster, _THRESHOLD)) == 1
    assert _summary(cluster)["entities"] == ["bowie"]
    marked = _candidates(
        _row("dog_name", 100, _ONES, [NONE_SENTINEL]),
        _row("dog_food", 200, _ONES, [PARSE_FAILED_SENTINEL]),
    )
    assert _summary(marked)["entities"] == []


_DOG_NAME = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
_CAT_FOOD = "cccccccc-cccc-cccc-cccc-cccccccccccc"


def test_a_read_that_names_ids_answers_those_rows_only() -> None:
    """What `memory.consolidate_apply` reads of a cluster: its members, and no other row
    of the identity. Fails when the id list is not applied, when a read that names no
    id answers less than every candidate, or when an id of no row answers one."""
    rows = [
        _row("dog_name", 100, _ONES, ["bowie"], _DOG_NAME),
        _row("dog_food", 200, _PART, ["bowie"]),
        _row("cat_food", 300, _PART, ["acana"], _CAT_FOOD),
    ]
    every = _candidates(*rows)
    assert [r["memory_key"] for r in every] == ["dog_name", "dog_food", "cat_food"]
    both = [("dog_name", _DOG_NAME), ("cat_food", _CAT_FOOD)]
    named = _candidates(*rows, ids=(_CAT_FOOD, _DOG_NAME))
    assert [(r["memory_key"], r["memory_id"]) for r in named] == both
    assert _candidates(*rows, ids=("11111111-1111-1111-1111-111111111111",)) == []
    # With the members' keys beside their ids, as an apply sends both.
    keyed = _candidates(*rows, ids=(_CAT_FOOD, _DOG_NAME), keys=("cat_food", "dog_name"))
    assert [(r["memory_key"], r["memory_id"]) for r in keyed] == both
    # An id under another key than the one named is not read: it is not as previewed.
    other = _candidates(*rows, ids=(_CAT_FOOD, _DOG_NAME), keys=("dog_name",))
    assert [(r["memory_key"], r["memory_id"]) for r in other] == both[:1]


# What takes a row out of the candidates, as a column of `loom.memory` and its value.
_HELD = {
    "requires_review": "1",  # put under review
    "pinned": "1",
    "lock_mode": "'no_delete'",
    "sensitivity": "'high'",
    "tombstoned_at": "now()",  # deleted
}


def test_a_named_row_that_is_held_or_under_review_is_not_read() -> None:
    """Rows put under review, pinned, locked, labelled `high` or deleted after a preview.
    Fails when the read that names such a row's id and key answers it: an apply would
    take it as a member still as previewed and retire it."""
    ids = tuple(f"{n}0000000-0000-4000-8000-000000000000" for n in range(1, len(_HELD) + 1))
    held = [
        _row(f"k_{column}", 100, _ONES, ["bowie"], memory_id, **{column: value})
        for memory_id, (column, value) in zip(ids, _HELD.items(), strict=True)
    ]
    free = _row("free", 300, _ONES, ["bowie"], _DOG_NAME)
    keys = tuple(f"k_{column}" for column in _HELD)
    assert _candidates(*held, free, ids=ids) == []
    assert _candidates(*held, free, ids=ids, keys=keys) == []
    # The rows are there to be read: the one beside them that nothing holds is answered.
    (read,) = _candidates(*held, free, ids=(*ids, _DOG_NAME), keys=(*keys, "free"))
    assert (read["memory_key"], read["memory_id"]) == ("free", _DOG_NAME)


def _tags(values: list[str]) -> str:
    return "[" + ", ".join(f"'{t}'" for t in values) + "]"


def test_a_scoped_row_never_joins_a_cluster() -> None:
    """A session, branch and person row beside an everywhere row of one vector and one
    entity. Fails when the statement answers a scoped row: the summary is written at
    session '-' with the union of its members' tags, so the everywhere row would come
    back scoped, and a scoped row would outlive its session or branch."""
    scoped_tags = {
        "scope:session": ["scope:session", "lineage:abc"],
        "scope:branch": ["scope:branch", "repo:0a1b2c3d4e", "branch:feat/x"],
        "scope:person": ["scope:person", "person:0123456789abcdef"],
    }
    assert set(scoped_tags) == set(fact_scope.SCOPE_TAGS)
    ids = tuple(f"{n}0000000-0000-4000-8000-000000000000" for n in range(1, 4))
    # Provenance alone keeps a row a candidate.
    everywhere = _row(
        "everywhere", 100, _ONES, ["bowie"], _DOG_NAME, tags=_tags(["branch:feat/x", "lineage:abc"])
    )
    scoped = [
        _row(f"k_{i}", 200 + i, _ONES, ["bowie"], memory_id, tags=_tags(tags))
        for i, (memory_id, tags) in enumerate(zip(ids, scoped_tags.values(), strict=True))
    ]
    rows = _candidates(everywhere, *scoped)
    assert [r["memory_key"] for r in rows] == ["everywhere"]
    assert all(len(c) < 2 for c in consolidate._cluster_rows(rows, _THRESHOLD))
    # An apply that names the scoped rows, as a preview made before they were scoped did.
    keys = tuple(f"k_{i}" for i in range(len(ids)))
    assert _candidates(everywhere, *scoped, ids=ids, keys=keys) == []
