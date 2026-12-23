"""The erasure of the clustered copy's centroids, run as real SQL on clickhouse-local:
the namespaces a user erasure deletes the centroids of, and the namespace census of
the centroids beside a legal hold.

A defect these fail on: a user erasure that leaves the centroids of a namespace whose
first training sampled the user's chunk rows before the copy fill reached them, where
the user holds a document and no copy row; and a namespace census that counts, as
residue, the centroids the build of a held namespace trained again from the documents
the hold keeps."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.erasure.store import census as erasure_census
from server.erasure.store import steps_held
from server.erasure.store import steps_memory as memory_steps
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

CENTROIDS = "loom.vector_centroids"
# alice's copy row in `copied`; her document in `sampled`, whose chunk rows a first
# training read before the fill copied them and `chunks.supersede` then deleted; bob's
# document and copy row in `other`.
_COPY = (
    "INSERT INTO loom.chunk_ivf (org, namespace, embedding_model, source_uri, chunk_idx,"
    " doc_version, user_id, embedding) SELECT org, ns, 'm', uri, 0, 1, uid,"
    " arrayWithConstant(3072, 0.5) FROM values('org String, ns String, uri String, uid String',"
    " ('o', 'copied', 'doc://a', 'alice'), ('o', 'other', 'doc://b', 'bob'),"
    " ('o2', 'elsewhere', 'doc://c', 'alice'))"
)
_DOCUMENTS = (
    "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, user_id)"
    " VALUES ('o', 'copied', 'doc://a', 'a', [], 1, 'alice'),"
    " ('o', 'sampled', 'doc://s', 's', [], 1, 'alice'),"
    " ('o', 'other', 'doc://b', 'b', [], 1, 'bob')"
)


def _generation(namespace: str, generation: int) -> str:
    """The insert of a generation of two centroids of the namespace."""
    return (
        f"INSERT INTO {CENTROIDS} (org, namespace, vector_class, scope, embedding_model,"
        " generation, cid, centroid, rows) VALUES"
        f" ('o', '{namespace}', 'documents', '', 'm', {generation}, 1, [0.6, 0.8], 1),"
        f" ('o', '{namespace}', 'documents', '', 'm', {generation}, 2, [0.8, 0.6], 1)"
    )


async def test_a_user_erasure_finds_the_namespaces_of_the_users_documents(
    tmp_path: Path,
) -> None:
    """The namespaces whose centroids a user erasure deletes: each that holds a copy row
    of the user's chunks or a document of the user, and no other user's or org's."""
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("chunk_ivf"),
        ddl("documents"),
        _COPY,
        _DOCUMENTS,
    )
    assert await memory_steps.namespaces_of_user_documents("o", "alice", ch=ch) == [
        "copied",
        "sampled",
    ]
    assert await memory_steps.namespaces_of_user_documents("o", "bob", ch=ch) == ["other"]
    assert await memory_steps.namespaces_of_user_documents("o", "carol", ch=ch) == []


async def test_a_held_namespaces_retrained_centroids_are_no_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace erasure of `kb`, under a hold, and `open`: the build of `kb` trained a
    new generation from the documents the hold keeps after the step, which the census
    leaves out. A generation left in `open` is residue, and with no hold `kb`'s is too."""
    held: list[str] = []

    async def bind_held(params: dict[str, Any], *_: Any, **__: Any) -> None:
        if held:
            params["held_ns"] = held

    async def no_copies(*_: Any, **__: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(
        erasure_census, "_CENSUS", tuple(s for s in erasure_census._CENSUS if s.table == CENTROIDS)
    )
    monkeypatch.setattr(erasure_census, "copy_residue", no_copies)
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
