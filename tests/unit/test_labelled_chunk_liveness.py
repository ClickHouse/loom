"""A retired ingestion of a labelled document is retired to every count that reads it.

A labelled document is stored in its target's derived shadow, and so are its chunks and
their retirements (`loom.chunk_supersessions`, which carries no label column). A read of a
target whose label condition admits the shadow's rows reads the shadow's retirements
beside them (`label_scope.read_names`), as the search legs do: `knowledge.dedup_list`'s
chunk clusters, `knowledge.inspect`'s chunk counts, a document's chunks
(`chunks.list_for_doc`) and the near-duplicate rule's reads. `knowledge.inspect`'s retired
counts count a retirement whose ingestion has a chunk the condition admits, so a labelled
document's retired versions leave the live counts for the retired ones. A row the
caller's labels hide changes none of those answers, and a scope that reads no shadow binds
no shadow name. A person's kept document in the shadow beside the shared one in the target
at one address is two documents, and each per-document read answers them apart.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import inspect as inspect_repo
from server.knowledge.store import near_duplicates as near
from server.knowledge.store import past_time as past_store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MODEL = "embed-a"
OLD_MODEL = "embed-old"
SHADOW = naming.shadow_of("ns")
READ_SET, HIDDEN_SET = 7, 8
BOILERPLATE = "Every page ends with the same footer."


def _doc(namespace: str, uri: str, version: int, label: int = 0) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version, "
        f"label_set_id) VALUES ('o', '{namespace}', '{uri}', '{uri}', 'text', {version}, {label})"
    )


def _chunk(
    namespace: str, uri: str, version: int, text: str, *, label: int = 0, model: str = MODEL
) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, "
        "content_sha256, doc_version, embedding_model, embedding_dim, embedding, label_set_id) "
        f"VALUES ('o', '{namespace}', '{uri}', 0, '{text}', hex(SHA256('{text}')), {version}, "
        f"'{model}', 3072, arrayWithConstant(3072, toBFloat16(0.1)), {label})"
    )


def _retired(namespace: str, uri: str, version: int, *, model: str = MODEL) -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('o', '{namespace}', '{model}', '{uri}', "
        f"{version}, now())"
    )


TABLES = [
    "SET enable_quantized_codec = 1",
    ddl("documents"),
    ddl("document_parses"),
    ddl("chunks"),
    ddl("chunk_supersessions"),
]
# An unlabelled document of the target at version 2, its one chunk the footer; version 1
# is retired.
PLAIN = [
    _doc("ns", "docs/plain.md", 2),
    _chunk("ns", "docs/plain.md", 1, "An earlier footer."),
    _retired("ns", "docs/plain.md", 1),
    _chunk("ns", "docs/plain.md", 2, BOILERPLATE),
]
# A document stored in the shadow under a set the reader reads, at version 2: version 1,
# written under a former model, and version 3, an attempt that never published, are
# retired, and both hold the footer.
LABELLED = [
    _doc(SHADOW, "docs/l.md", 2, READ_SET),
    _chunk(SHADOW, "docs/l.md", 1, BOILERPLATE, label=READ_SET, model=OLD_MODEL),
    _retired(SHADOW, "docs/l.md", 1, model=OLD_MODEL),
    _chunk(SHADOW, "docs/l.md", 2, "The labelled text.", label=READ_SET),
    _chunk(SHADOW, "docs/l.md", 3, BOILERPLATE, label=READ_SET),
    _retired(SHADOW, "docs/l.md", 3),
]
# A document stored in the shadow under a set the reader does not read: live chunks of
# two versions and two models, one of them the footer, and a retired attempt.
HIDDEN = [
    _doc(SHADOW, "docs/h.md", 2, HIDDEN_SET),
    _chunk(SHADOW, "docs/h.md", 1, BOILERPLATE, label=HIDDEN_SET, model=OLD_MODEL),
    _chunk(SHADOW, "docs/h.md", 2, BOILERPLATE, label=HIDDEN_SET),
    _chunk(SHADOW, "docs/h.md", 3, "An attempt.", label=HIDDEN_SET),
    _retired(SHADOW, "docs/h.md", 3),
]

# A person's kept document in the shadow beside the shared one in the target, at one
# address: the shared one at version 4 with version 3 retired, the kept one at version 6
# with version 5 retired.
KEPT_PAIR = [
    _doc("ns", "docs/k.md", 4),
    _chunk("ns", "docs/k.md", 3, "The shared draft."),
    _retired("ns", "docs/k.md", 3),
    _chunk("ns", "docs/k.md", 4, "The shared text."),
    _doc(SHADOW, "docs/k.md", 6, READ_SET),
    _chunk(SHADOW, "docs/k.md", 5, "The kept draft.", label=READ_SET),
    _retired(SHADOW, "docs/k.md", 5),
    _chunk(SHADOW, "docs/k.md", 6, "The kept text.", label=READ_SET),
]


class _Bound(LocalCH):
    """A `LocalCH` that keeps the parameters each statement binds."""

    def __init__(self, *setup: str) -> None:
        super().__init__(*setup)
        self.bound: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.bound.append(dict(params or {}))
        return await super().query_all(sql, params, **kw)

    async def query_one(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.bound.append(dict(params or {}))
        return await super().query_one(sql, params, **kw)


def _reader(monkeypatch: pytest.MonkeyPatch, *, reads_shadow: bool) -> None:
    """A caller who reads the target and, with `reads_shadow`, the shadow's `READ_SET`."""
    _reads_sets(monkeypatch, (READ_SET,) if reads_shadow else ())


def _reads_sets(monkeypatch: pytest.MonkeyPatch, sets: tuple[int, ...]) -> None:
    """A caller who reads the target and the shadow's label sets `sets`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: sets} if sets else {})

    monkeypatch.setattr(label_scope, "_loader", load)


async def _answers(ch: LocalCH) -> dict[str, Any]:
    """What each read beside the label condition answers over the namespace `ns`."""
    clusters = await chunks_repo.find_chunk_duplicate_clusters("o", "ns", ch=ch)
    listed = await chunks_repo.list_for_doc("o", "ns", "docs/l.md", embedding_model=MODEL, ch=ch)
    models = await inspect_repo.chunk_models("o", "ns", ch=ch)
    per_doc = await inspect_repo.document_chunks("o", "ns", ["docs/l.md"], MODEL, ch=ch)
    health = await inspect_repo.chunk_health("o", "ns", MODEL, ch=ch)
    sections = await near.section_counts("o", "ns", model=MODEL, ch=ch)
    # The labelled document's retired version 3, under the name the counts give it.
    retired_at = [
        (s["namespace"], s["source_uri"], 3) for s in sections if "/l." in s["source_uri"]
    ]
    spans = await near.section_spans(
        "o", "ns", model=MODEL, versions=retired_at, min_chars=1, limit=10, ch=ch
    )
    others = await near.other_model_documents("o", "ns", model=MODEL, ch=ch)
    retired = await inspect_repo.retired_versions("o", "ns", ch=ch)
    retired_of = await inspect_repo.document_retired_versions(
        "o", "ns", ["docs/plain.md", "docs/l.md", "docs/h.md"], ch=ch
    )
    assert health is not None
    return {
        "clusters": [(int(c["uri_count"]), int(c["chunk_count"])) for c in clusters],
        "listed": sorted((r.namespace, r.doc_version) for r in listed),
        "models": {r["model"]: int(r["live"]) for r in models},
        "per_doc": [
            (r["source_uri"], int(r["live"]), int(r["versions"]), int(r["other_model"]))
            for r in per_doc
        ],
        "live_docs": int(health["live_docs"]),
        "mixed": list(health["mixed_versions_uris"]),
        "sections": {s["source_uri"]: s["doc_version"] for s in sections},
        "spans": [(s["source_uri"], s["chars"]) for s in spans],
        "other_models": others,
        "retired": retired,
        "retired_of": retired_of,
    }


def test_a_retired_ingestion_of_a_labelled_document_is_not_counted_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read beside the label condition reads the target's retirements alone:
    the labelled document's retired versions would then count as live chunks, form a
    duplicate cluster with the plain document's footer, be served as its chunks, mix two
    versions under the model, stand as its newest version and as chunks under another
    model. Fails too when the retired counts read the target's retirements alone, which
    would count neither of its two retired versions."""
    _reader(monkeypatch, reads_shadow=True)
    got = asyncio.run(_answers(LocalCH(*TABLES, *PLAIN, *LABELLED)))
    assert got == {
        "clusters": [],
        "listed": [(SHADOW, 2)],
        "models": {MODEL: 2},
        "per_doc": [("docs/l.md", 1, 1, 0)],
        "live_docs": 2,
        "mixed": [],
        "sections": {"docs/plain.md": 2, "docs/l.md": 2},
        "spans": [],
        "other_models": 0,
        "retired": 3,
        "retired_of": {("ns", "docs/plain.md"): 1, (SHADOW, "docs/l.md"): 2},
    }


def test_the_rows_a_label_hides_change_no_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """A shadow document under a set the caller does not read, its live and retired
    chunks and its retirement, leaves every answer as it is without it; a caller who
    reads no set of the shadow is answered as for the target alone, and no statement it
    sends binds the shadow's name."""
    _reader(monkeypatch, reads_shadow=True)
    seen = asyncio.run(_answers(LocalCH(*TABLES, *PLAIN, *LABELLED)))
    assert asyncio.run(_answers(LocalCH(*TABLES, *PLAIN, *LABELLED, *HIDDEN))) == seen

    _reader(monkeypatch, reads_shadow=False)
    ch = _Bound(*TABLES, *PLAIN, *LABELLED, *HIDDEN)
    assert asyncio.run(_answers(ch)) == asyncio.run(_answers(LocalCH(*TABLES, *PLAIN)))
    assert ch.bound and not [p for p in ch.bound if SHADOW in json.dumps(p, default=str)]


async def _per_document(ch: LocalCH) -> dict[str, Any]:
    """What each per-document read answers at the kept pair's address."""
    uris = ["docs/k.md"]
    health = await inspect_repo.chunk_health("o", "ns", MODEL, ch=ch)
    chunks = await inspect_repo.document_chunks("o", "ns", uris, MODEL, ch=ch)
    ingestions = await past_store.document_ingestions("o", "ns", uris, ch=ch)
    sections = await near.section_counts("o", "ns", model=MODEL, ch=ch)
    spans = await near.section_spans(
        "o",
        "ns",
        model=MODEL,
        versions=[(s["namespace"], s["source_uri"], s["doc_version"]) for s in sections],
        min_chars=1,
        limit=10,
        ch=ch,
    )
    assert health is not None
    return {
        "live_docs": int(health["live_docs"]),
        "mixed": list(health["mixed_versions_uris"]),
        "chunks": sorted(
            (r["namespace"], int(r["live"]), int(r["versions"]), int(r["max_chars"]))
            for r in chunks
        ),
        "retired": await inspect_repo.document_retired_versions("o", "ns", uris, ch=ch),
        "ingestions": [(r["namespace"], int(r["doc_version"])) for r in ingestions],
        "sections": [(s["namespace"], s["doc_version"], s["sections"]) for s in sections],
        "spans": [(s["namespace"], s["chars"]) for s in spans],
        "names": sorted(
            (r["namespace"], int(r["live"]), int(r["label_set_id"]))
            for r in await inspect_repo.stored_names("o", "ns", uris, ch=ch)
        ),
    }


def test_a_kept_document_and_the_shared_one_at_one_address_are_answered_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a per-document read groups by address alone: the shared and the kept
    document's live chunks would read as one document of two versions (`mixed_versions`
    for both), their chunk counts, retired versions and ingestions would be summed into
    one entry, and the near-duplicate rule would compare the newer one alone, with the
    sections of both. A caller who reads no set of the shadow is answered of the shared
    document alone."""
    _reader(monkeypatch, reads_shadow=True)
    assert asyncio.run(_per_document(LocalCH(*TABLES, *KEPT_PAIR))) == {
        "live_docs": 2,
        "mixed": [],
        "chunks": [("ns", 1, 1, 16), (SHADOW, 1, 1, 14)],
        "retired": {("ns", "docs/k.md"): 1, (SHADOW, "docs/k.md"): 1},
        "ingestions": [(SHADOW, 6), (SHADOW, 5), ("ns", 4), ("ns", 3)],
        "sections": [("ns", 4, 1), (SHADOW, 6, 1)],
        "spans": [("ns", 16), (SHADOW, 14)],
        "names": [("ns", 1, 0), (SHADOW, 1, READ_SET)],
    }

    _reader(monkeypatch, reads_shadow=False)
    assert asyncio.run(_per_document(LocalCH(*TABLES, *KEPT_PAIR))) == {
        "live_docs": 1,
        "mixed": [],
        "chunks": [("ns", 1, 1, 16)],
        "retired": {("ns", "docs/k.md"): 1},
        "ingestions": [("ns", 4), ("ns", 3)],
        "sections": [("ns", 4, 1)],
        "spans": [("ns", 16)],
        "names": [("ns", 1, 0)],
    }


# The kept document of `KEPT_PAIR` kept out of the content checks: by its own switch, a
# newer row of it with `check_off`, or by `loom-check: false` in the parse record current
# for its live version.
KEPT_OUT = {
    "switch": (
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, version, "
        f"label_set_id, check_off) VALUES ('o', '{SHADOW}', 'docs/k.md', 'docs/k.md', 'text', "
        f"7, {READ_SET}, 1)"
    ),
    "frontmatter": (
        "INSERT INTO loom.document_parses (org, namespace, source_uri, doc_version, fm_check, "
        f"version) VALUES ('o', '{SHADOW}', 'docs/k.md', 6, 0, 1)"
    ),
}


@pytest.mark.parametrize("kept_out", sorted(KEPT_OUT))
def test_a_kept_document_kept_out_of_the_checks_leaves_the_shared_one_compared(
    monkeypatch: pytest.MonkeyPatch, kept_out: str
) -> None:
    """A person's kept document kept out of the content checks leaves the near-duplicate
    rule, and the shared document at its address stays compared, for a reader of the
    kept set and for a reader of another set of the shadow: fails when a document kept
    out is matched by its address alone, which leaves the shared one out too."""
    for sets in ((READ_SET,), (HIDDEN_SET,)):
        _reads_sets(monkeypatch, sets)
        ch = LocalCH(*TABLES, *KEPT_PAIR, KEPT_OUT[kept_out])
        sections = asyncio.run(near.section_counts("o", "ns", model=MODEL, ch=ch))
        assert [(s["namespace"], s["doc_version"], s["sections"]) for s in sections] == [
            ("ns", 4, 1)
        ], sets


def test_a_kept_pair_under_another_model_counts_as_two_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The near-duplicate rule's count of documents under another model counts a person's
    kept document and the shared one at one address apart, as its comparison does: fails
    when it counts addresses."""
    _reader(monkeypatch, reads_shadow=True)
    older = [
        _chunk("ns", "docs/k.md", 4, "The shared text.", model=OLD_MODEL),
        _chunk(SHADOW, "docs/k.md", 6, "The kept text.", label=READ_SET, model=OLD_MODEL),
    ]
    ch = LocalCH(*TABLES, *KEPT_PAIR, *older)
    assert asyncio.run(near.other_model_documents("o", "ns", model=MODEL, ch=ch)) == 2
    _reader(monkeypatch, reads_shadow=False)
    assert asyncio.run(near.other_model_documents("o", "ns", model=MODEL, ch=ch)) == 1
