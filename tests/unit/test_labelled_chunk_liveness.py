"""A retired ingestion of a labelled document is retired to every count that reads it.

A labelled document is stored in its target's derived shadow, and so are its chunks and
their retirements (`loom.chunk_supersessions`, which carries no label column). A read of a
target whose label condition admits the shadow's rows reads the shadow's retirements
beside them (`label_scope.read_names`), as the search legs do: `knowledge.dedup_list`'s
chunk clusters, `knowledge.inspect`'s chunk counts, a document's chunks
(`chunks.list_for_doc`) and the near-duplicate rule's reads. `knowledge.inspect`'s retired
counts count a retirement whose ingestion has a chunk the condition admits, so a labelled
document's retired versions leave the live counts for the retired ones, and its listed
revisions are dated by the retirements filed under the shadow. A row the caller's labels
hide changes none of those answers, and a scope that reads no shadow binds no shadow name.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.api.models_inspect import InspectDocument, KnowledgeInspectInput
from server.knowledge.app import inspect as inspect_app
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import inspect as inspect_repo
from server.knowledge.store import near_duplicates as near
from server.knowledge.store import past_time as past_store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

MODEL = "embed-a"
OLD_MODEL = "embed-old"
SHADOW = naming.shadow_of("ns")
READ_SET, HIDDEN_SET = 7, 8
BOILERPLATE = "Every page ends with the same footer."
# When the labelled document's version 2 retired its version 1, and when its attempt at
# version 3 was retired; every other retirement is filed at the first.
REPLACED_AT = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)
ATTEMPT_RETIRED_AT = REPLACED_AT + timedelta(minutes=5)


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


def _retired(
    namespace: str, uri: str, version: int, *, model: str = MODEL, at: datetime = REPLACED_AT
) -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('o', '{namespace}', '{model}', '{uri}', "
        f"{version}, '{at:%Y-%m-%d %H:%M:%S}')"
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
# written under a former model and retired by version 2, and version 3, an attempt that
# never published, are retired, and both hold the footer.
LABELLED = [
    _doc(SHADOW, "docs/l.md", 2, READ_SET),
    _chunk(SHADOW, "docs/l.md", 1, BOILERPLATE, label=READ_SET, model=OLD_MODEL),
    _retired(SHADOW, "docs/l.md", 1, model=OLD_MODEL),
    _chunk(SHADOW, "docs/l.md", 2, "The labelled text.", label=READ_SET),
    _chunk(SHADOW, "docs/l.md", 3, BOILERPLATE, label=READ_SET),
    _retired(SHADOW, "docs/l.md", 3, at=ATTEMPT_RETIRED_AT),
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

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = {SHADOW: (READ_SET,)} if reads_shadow else {}
        return LabelScope(targets=targets, shadows=shadows)

    monkeypatch.setattr(label_scope, "_loader", load)


async def _answers(ch: LocalCH) -> dict[str, Any]:
    """What each read beside the label condition answers over the namespace `ns`."""
    clusters = await chunks_repo.find_chunk_duplicate_clusters("o", "ns", ch=ch)
    listed = await chunks_repo.list_for_doc("o", "ns", "docs/l.md", embedding_model=MODEL, ch=ch)
    models = await inspect_repo.chunk_models("o", "ns", ch=ch)
    per_doc = await inspect_repo.document_chunks("o", "ns", ["docs/l.md"], MODEL, ch=ch)
    health = await inspect_repo.chunk_health("o", "ns", MODEL, ch=ch)
    sections = await near.section_counts("o", "ns", model=MODEL, ch=ch)
    spans = await near.section_spans(
        "o", "ns", model=MODEL, versions=[("docs/l.md", 3)], min_chars=1, limit=10, ch=ch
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
        "retired_of": {"docs/plain.md": 1, "docs/l.md": 2},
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


def test_a_labelled_documents_revisions_are_dated_by_the_shadows_retirements(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`knowledge.inspect`'s revisions of the labelled document, newest first: the attempt
    retired at `ATTEMPT_RETIRED_AT`, version 2 live, and version 1 retired by it at
    `REPLACED_AT`. Fails when the retirements are read under the target's name alone,
    which would date neither retired version. The hidden document's retired attempt is
    listed nowhere, and a caller who reads no set of the shadow is listed no revision of
    the labelled document."""
    tables = KeptCH(tmp_path, *TABLES, *PLAIN, *LABELLED, *HIDDEN)
    monkeypatch.setattr(past_store, "_default_client", lambda: tables)
    monkeypatch.setattr(inspect_app.document_drafts, "published_notes", AsyncMock(return_value={}))
    monkeypatch.setattr(inspect_app.store, "head_notes", AsyncMock(return_value={}))

    def revisions() -> dict[str, list[tuple[int, datetime | None]]]:
        report = inspect_app._Inspect(KnowledgeInspectInput(org="o", namespace="ns"))
        docs = [InspectDocument.model_construct(source_uri=u) for u in ("docs/l.md", "docs/h.md")]
        asyncio.run(report.revisions(docs))
        assert not report.skipped
        return {
            d.source_uri: [(r.doc_version, r.retired_at) for r in d.revisions or []] for d in docs
        }

    _reader(monkeypatch, reads_shadow=True)
    assert revisions() == {
        "docs/l.md": [(3, ATTEMPT_RETIRED_AT), (2, None), (1, REPLACED_AT)],
        "docs/h.md": [],
    }
    _reader(monkeypatch, reads_shadow=False)
    assert revisions() == {"docs/l.md": [], "docs/h.md": []}
