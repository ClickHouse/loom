"""`group_evidence` on `knowledge.source.update` over the in-memory registry: a namespace
admin's call of its own, refused `org` on a source whose copies are not mirrored, and a
widening confirmed only by the `preview_sha256` of its dry run."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any

import pytest

from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceGroupEvidence,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import org_identity
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import GroupEvidence
from tests.unit.test_discoverability import KEY, _added, _not_admin, _refused
from tests.unit.test_discoverability import fleet as fleet  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ORG_EVIDENCE = GroupEvidence("org")


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _org(**kw: Any) -> KnowledgeSourceUpdateInput:
    return _update(group_evidence=KnowledgeSourceGroupEvidence(mode="org"), **kw)


@pytest.fixture
def mirrored(fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> _Store:
    """A mirrored source, with no org identity source designated: a dry run answers no
    group, so no statement of the preview runs."""
    fake.rows[KEY] = dataclasses.replace(_added(fake), access=domain.MIRRORED_ACCESS)

    async def preview(src: Any, evidence: GroupEvidence, *, limit: int) -> Any:
        return [], None, org_identity.evidence_hash(src, evidence, None)

    async def none(org: str) -> None:
        return None

    monkeypatch.setattr(org_identity, "evidence_preview", preview)
    monkeypatch.setattr(org_identity, "source_of", none)
    return fake


def _reason(e: LoomServerError) -> str:
    return str(e.to_detail().get("reason") or e.extra.get("reason"))


def test_org_evidence_on_a_source_that_mirrors_no_list_is_refused(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    """Fails when `org` is stored on a source with no group entry: its dry run lists no
    group, and a later switch to mirrored access would admit the directory's members on
    the strength of that empty preview."""
    _added(fake)
    for call in (_org(), _org(dry_run=True)):
        e = _refused(app.handle_knowledge_source_update(call))
        assert (e.status_code, _reason(e)) == (422, "group_evidence_unmirrored")
    assert fake.rows[KEY].group_evidence == GroupEvidence()
    # Setting it back to the source's own needs no mirror.
    source = KnowledgeSourceGroupEvidence(mode="source")
    asyncio.run(app.handle_knowledge_source_update(_update(group_evidence=source)))


def test_a_widening_is_stored_only_with_its_dry_runs_hash(mirrored: _Store) -> None:
    preview = asyncio.run(app.handle_knowledge_source_update(_org(dry_run=True)))
    assert preview.group_evidence is not None and preview.group_evidence.groups == []
    assert mirrored.rows[KEY].group_evidence == GroupEvidence()
    assert _reason(_refused(app.handle_knowledge_source_update(_org()))) == "preview_required"
    wrong = _org(preview_sha256="0" * 64)
    assert _reason(_refused(app.handle_knowledge_source_update(wrong))) == "preview_changed"
    digest = preview.group_evidence.preview_sha256
    asyncio.run(app.handle_knowledge_source_update(_org(preview_sha256=digest)))
    assert mirrored.rows[KEY].group_evidence == ORG_EVIDENCE
    # Narrowing back needs no preview.
    source = KnowledgeSourceGroupEvidence(mode="source")
    asyncio.run(app.handle_knowledge_source_update(_update(group_evidence=source)))
    assert mirrored.rows[KEY].group_evidence == GroupEvidence()


def test_it_is_set_alone_and_by_a_namespace_admin(
    mirrored: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    beside = _org(dry_run=True, paused=True)
    assert _reason(_refused(app.handle_knowledge_source_update(beside))) == "group_evidence_alone"
    _not_admin(monkeypatch)
    e = _refused(app.handle_knowledge_source_update(_org(dry_run=True)))
    assert e.status_code == 403
    assert mirrored.rows[KEY].group_evidence == GroupEvidence()
