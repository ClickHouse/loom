"""knowledge.restore brings back the decisions mined from the document it restores, read
from the lineage edges filed under the document's namespace. No decision is mined from a
document stored in the derived shadow, and no edge names the shadow, so a restore there
reads no edge: it restores none, and notes no deferred decision when the edges cannot be
read."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import restore
from server.memory.store import decision_sources
from tests.unit.test_knowledge_restore import _doc, _restore, _World
from tests.unit.test_restore_under_shadow import READS_SET, _labelled, _left_behind, _scope


def _edge_reads(monkeypatch: pytest.MonkeyPatch) -> tuple[list[str], list[str]]:
    """The doc namespace each lineage edge read asks for, each read failing as an
    unavailable store does, and the degradations the restore notes."""
    asked: list[str] = []
    noted: list[str] = []

    async def edges_of_documents(_org: str, doc_namespace: str, *_a: Any, **_k: Any) -> Any:
        asked.append(doc_namespace)
        raise RuntimeError("the edges could not be read")

    monkeypatch.setattr(decision_sources, "edges_of_documents", edges_of_documents)
    monkeypatch.setattr(
        restore.degradations, "partial", lambda _op, effect, _e: noted.append(effect)
    )
    return asked, noted


@pytest.mark.parametrize("stored", ["target", "shadow"])
def test_only_a_document_restored_under_its_target_reads_its_decision_edges(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when a restore of a document stored in the shadow reads the lineage edges
    under the shadow's name, which no mining files any under (`decision_extract._target`
    refuses a reserved name, and `_label` a label that names a namespace): the read costs a
    statement that finds nothing, and when it fails the answer notes `decisions_deferred`
    for decisions that do not exist. A document restored under its target reads them
    there, and a failed read is noted."""
    _scope(monkeypatch, READS_SET)
    if stored == "target":
        _World(monkeypatch, _doc())
    else:
        w = _World(monkeypatch, _left_behind())
        w.shadow_reads = [_labelled()]
    asked, noted = _edge_reads(monkeypatch)
    out = _restore()
    assert out.restored and out.decisions_restored == 0
    assert out.decisions_not_restored.model_dump() == {"replaced": 0, "expired": 0}
    if stored == "target":
        assert (asked, noted) == (["team"], ["decisions_deferred"])
    else:
        assert (asked, noted) == ([], [])
