"""The erasure of the clustered copy's centroids, run as real SQL on clickhouse-local:
the builds under way whose generation a user erasure deletes, the namespace census of
the centroids beside a legal hold, and a derived shadow's clusters, which its target
holds.

A defect these fail on: a user erasure that keeps the generation of a build under way
whose first training sampled the user's chunk rows before the copy fill reached them,
where the user holds a document and no copy row; a namespace census that counts, as
residue, the centroids the erasure of a held namespace re-centred from the documents the
hold keeps; and an erasure that names a shadow alone and passes its census with the
shadow's clusters left under its target."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.erasure.store import census as erasure_census
from server.erasure.store import steps_held
from server.erasure.store import steps_memory as memory_steps
from server.erasure.store.predicates import CENTROIDS_NS_EQ
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

CENTROIDS = "loom.vector_centroids"
# alice's documents in `copied` and in `sampled`, whose chunk rows a first training read
# before the fill copied them and `chunks.supersede` then deleted; bob's in `other`;
# alice's in another org.
_DOCUMENTS = (
    "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, user_id)"
    " VALUES ('o', 'copied', 'doc://a', 'a', [], 1, 'alice'),"
    " ('o', 'sampled', 'doc://s', 's', [], 1, 'alice'),"
    " ('o', 'other', 'doc://b', 'b', [], 1, 'bob'),"
    " ('o2', 'elsewhere', 'doc://c', 'c', [], 1, 'alice')"
)


def _generation(namespace: str, generation: int, scope: str = "") -> str:
    """The insert of a generation of two centroids of the namespace's `scope`."""
    return (
        f"INSERT INTO {CENTROIDS} (org, namespace, vector_class, scope, embedding_model,"
        " generation, cid, centroid, rows) VALUES"
        f" ('o', '{namespace}', 'documents', '{scope}', 'm', {generation}, 1, [0.6, 0.8], 1),"
        f" ('o', '{namespace}', 'documents', '{scope}', 'm', {generation}, 2, [0.8, 0.6], 1)"
    )


async def _no_copies(*_: Any, **__: Any) -> dict[str, int]:
    return {}


async def test_a_user_erasure_finds_the_builds_under_way_where_the_user_wrote(
    tmp_path: Path,
) -> None:
    """Of the namespaces whose `ivf` build is under way, those whose generations a user
    erasure deletes: each that holds a document of the user, and no other user's or
    org's."""
    ch = KeptCH(tmp_path, ddl("documents"), _DOCUMENTS)
    building = ["copied", "elsewhere", "other", "sampled"]
    assert await memory_steps.with_documents_of("o", "alice", building, ch=ch) == [
        "copied",
        "sampled",
    ]
    assert await memory_steps.with_documents_of("o", "bob", building, ch=ch) == ["other"]
    assert await memory_steps.with_documents_of("o", "alice", ["other"], ch=ch) == []
    assert await memory_steps.with_documents_of("o", "carol", building, ch=ch) == []


async def test_a_held_namespaces_retrained_centroids_are_no_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace erasure of `kb`, under a hold, and `open`: the step re-centred `kb`'s
    clusters from the documents the hold keeps, which the census leaves out. A
    generation left in `open` is residue, and with no hold `kb`'s is too."""
    held: list[str] = []

    async def bind_held(params: dict[str, Any], *_: Any, **__: Any) -> None:
        if held:
            params["held_ns"] = held

    monkeypatch.setattr(
        erasure_census, "_CENSUS", tuple(s for s in erasure_census._CENSUS if s.table == CENTROIDS)
    )
    monkeypatch.setattr(erasure_census, "copy_residue", _no_copies)
    monkeypatch.setattr(steps_held, "bind_held", bind_held)
    ch = KeptCH(tmp_path, ddl("vector_centroids"), _generation("kb", 4))

    async def residue() -> int:
        out = await erasure_census.table_residue("o", "namespace", ["kb", "open"], ch=ch)
        return out[CENTROIDS]

    held.append("kb")
    assert await residue() == 0
    await ch.execute(_generation("open", 2))
    assert await residue() == 2
    held.clear()
    assert await residue() == 4


async def test_a_shadows_clusters_are_counted_and_deleted_under_its_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A derived shadow's clusters are its target's centroids of the scope `derived`: an
    erasure that names the shadow alone counts them as residue, alone or in a list, and
    its step deletes them by the same predicate and leaves the target's own; one that
    names the target counts them with its own."""
    (centroids,) = [s for s in erasure_census._CENSUS if s.table == CENTROIDS]
    assert centroids.predicate("namespace") == CENTROIDS_NS_EQ

    async def no_holds(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(
        erasure_census, "_CENSUS", tuple(s for s in erasure_census._CENSUS if s.table == CENTROIDS)
    )
    monkeypatch.setattr(erasure_census, "copy_residue", _no_copies)
    monkeypatch.setattr(steps_held, "bind_held", no_holds)
    ch = KeptCH(
        tmp_path,
        ddl("vector_centroids"),
        _generation("kb", 4),
        _generation("kb", 5, scope="derived"),
        _generation("open", 2, scope="derived"),
    )

    async def residue(scope: str | list[str]) -> int:
        return (await erasure_census.table_residue("o", "namespace", scope, ch=ch))[CENTROIDS]

    assert await residue("kb~derived") == 2
    assert await residue(["kb~derived", "other"]) == 2
    assert await residue("kb") == 4
    deleted = await memory_steps.delete_vector_centroids_by_namespace("o", ["kb~derived"], ch=ch)
    assert deleted == 2
    assert (await residue("kb~derived"), await residue("kb"), await residue("open")) == (0, 2, 2)
