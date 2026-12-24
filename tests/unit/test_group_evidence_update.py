"""`group_evidence` on `knowledge.source.update` over the in-memory registry: a namespace
admin's call of its own, and a crawl source's operator's or an assigned source's
registrant's, refused `org` on a source whose copies are not mirrored, a widening
confirmed only by the `preview_sha256` of its dry run, and that dry run's read of the
mirror's lists made on a marked request alone."""

from __future__ import annotations

import asyncio
import dataclasses
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core import diagnostics, request_work
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceGroupEvidence,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import org_identity
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import GroupEvidence
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import arg_check
from tests.unit import test_assigned_source as assigned
from tests.unit.test_assigned_source import _Registry
from tests.unit.test_assigned_source import registry as registry  # the fixture
from tests.unit.test_discoverability import KEY, _added, _assigned_update, _not_admin, _refused
from tests.unit.test_discoverability import fleet as fleet  # the fixture
from tests.unit.test_knowledge_sources import NS, ORG, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ORG_EVIDENCE = GroupEvidence("org")
MIRROR = "acl-" + "0" * 24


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
        digest = org_identity.evidence_hash(src, evidence, None)
        return org_identity.EvidencePreview([], 0, None, digest)

    async def none(org: str) -> None:
        return None

    monkeypatch.setattr(org_identity, "evidence_preview", preview)
    monkeypatch.setattr(org_identity, "source_of", none)
    return fake


def _reason(e: LoomServerError) -> str:
    return str(e.to_detail().get("reason") or e.extra.get("reason"))


@pytest.fixture
def copies(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, bool]]:
    """A mirrored source whose copies in the namespace's mirror name one group the
    directory holds, with no org identity source designated; each read of the copies'
    lists is recorded with the mirror it reads and whether it runs as private work."""
    fake.rows[KEY] = dataclasses.replace(_added(fake), access=domain.MIRRORED_ACCESS)
    read: list[tuple[str, bool]] = []

    async def matches(org: str, mirror: str, source_id: str, **_: Any) -> Any:
        read.append((mirror, diagnostics.codes_only()))
        return [("g-eng", "g-eng", "id", 7)], 1

    async def counts(org: str, mirror: str, source_id: str, pairs: Any) -> Any:
        read.append((mirror, diagnostics.codes_only()))
        return {pair: (3, 1) for pair in pairs}

    monkeypatch.setattr(org_identity, "source_of", AsyncMock(return_value=None))
    monkeypatch.setattr(org_identity.mirrors, "live_mirror", AsyncMock(return_value=MIRROR))
    monkeypatch.setattr(org_identity.store, "evidence_matches", matches)
    monkeypatch.setattr(org_identity.store, "evidence_counts", counts)
    return read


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


def test_the_dry_run_counts_the_matches_past_its_list(
    mirrored: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run's answer leaves out how many groups match in all, so an
    admin who sees its list does not learn that the confirm admits more."""
    group = org_identity.EvidenceGroup("g-eng", "g-eng", "id", 7, 3, 1)

    async def preview(src: Any, evidence: GroupEvidence, *, limit: int) -> Any:
        assert limit == 100
        digest = org_identity.evidence_hash(src, evidence, None)
        return org_identity.EvidencePreview([group], 140, None, digest)

    monkeypatch.setattr(org_identity, "evidence_preview", preview)
    shown = asyncio.run(app.handle_knowledge_source_update(_org(dry_run=True))).group_evidence
    assert shown is not None and shown.groups_matched == 140
    assert [g.model_dump() for g in shown.groups] == [dataclasses.asdict(group)]


def test_it_is_set_alone_and_by_a_namespace_admin(
    mirrored: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    beside = _org(dry_run=True, paused=True)
    assert _reason(_refused(app.handle_knowledge_source_update(beside))) == "group_evidence_alone"
    _not_admin(monkeypatch)
    e = _refused(app.handle_knowledge_source_update(_org(dry_run=True)))
    assert e.status_code == 403
    assert mirrored.rows[KEY].group_evidence == GroupEvidence()


def test_a_crawl_source_takes_it_from_its_operator_alone(
    mirrored: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace administrator without the crawl operator's permit, which
    every change of a crawl source needs, widens who reads its copies."""
    from server.knowledge.app import crawl_sources

    mirrored.rows[KEY] = dataclasses.replace(mirrored.rows[KEY], credential_mode="crawl")

    async def refuse(source: Any, **_: Any) -> None:
        raise crawl_sources.unavailable()

    monkeypatch.setattr(crawl_sources, "require_operator", refuse)
    for call in (_org(dry_run=True), _org(preview_sha256="0" * 64)):
        e = _refused(app.handle_knowledge_source_update(call))
        assert e.to_detail()["code"] == "CREDENTIAL_REFUSED"
    assert mirrored.rows[KEY].group_evidence == GroupEvidence()


def test_a_worker_registration_not_assigned_is_refused_naming_the_field(
    mirrored: _Store,
) -> None:
    mirrored.rows[KEY] = dataclasses.replace(mirrored.rows[KEY], credential_mode="worker")
    e = _refused(app.handle_knowledge_source_update(_org(dry_run=True)))
    assert e.to_detail()["code"] == "SOURCE_WORKER_OWNED"
    assert str(e.to_detail()["message"]).startswith("group_evidence applies to")


def test_on_an_assigned_source_only_the_subject_that_assigned_it_sets_it(
    registry: _Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace administrator who did not assign the source widens who reads
    its copies through group evidence, as its access and discover_org_wide refuse them."""

    async def preview(src: Any, evidence: GroupEvidence, *, limit: int) -> Any:
        digest = org_identity.evidence_hash(src, evidence, None)
        return org_identity.EvidencePreview([], 0, None, digest)

    monkeypatch.setattr(org_identity, "evidence_preview", preview)
    monkeypatch.setattr(org_identity, "source_of", AsyncMock(return_value=None))
    registry.rows["notes"] = dataclasses.replace(assigned._row(), access=domain.MIRRORED_ACCESS)
    org = KnowledgeSourceGroupEvidence(mode="org")
    shown = _assigned_update(registry, monkeypatch, group_evidence=org, dry_run=True)
    digest = shown.group_evidence.preview_sha256
    with pytest.raises(LoomServerError) as refused:
        _assigned_update(
            registry,
            monkeypatch,
            subject="sa:other-admin",
            group_evidence=org,
            preview_sha256=digest,
        )
    assert refused.value.to_detail()["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
    assert registry.written == []
    _assigned_update(registry, monkeypatch, group_evidence=org, preview_sha256=digest)
    assert registry.rows["notes"].group_evidence == ORG_EVIDENCE
    assert [row.group_evidence for row in registry.written] == [ORG_EVIDENCE]


def test_the_dry_run_reads_the_mirror_on_a_marked_request(
    copies: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dry run answers the group entries a source's mirrored copies name on
    an unmarked request: its answer goes out without `mirrored: true`, and what the
    request writes after it is not held to the mirror's rule; or when its statements over
    the mirror run as public work, which logs and traces them. A source with no mirror yet
    marks it too, so the mark tells nothing of what the namespace holds."""
    op = OPERATIONS_BY_NAME["knowledge.source.update"]
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        out = asyncio.run(app.handle_knowledge_source_update(_org(dry_run=True)))
        body = arg_check.response_body(op, {}, out)
    assert bag.mirror_marked and copies == [(MIRROR, True), (MIRROR, True)]
    assert next(iter(body)) == "mirrored" and body["mirrored"] is True
    [group] = body["group_evidence"]["groups"]
    assert group == {
        "entry": "g-eng",
        "group_id": "g-eng",
        "matched_by": "id",
        "items": 7,
        "members": 3,
        "added": 1,
    }
    monkeypatch.setattr(org_identity.mirrors, "live_mirror", AsyncMock(return_value=""))
    unmirrored = request_work.RequestWork()
    with request_work.bind(unmirrored):
        out = asyncio.run(app.handle_knowledge_source_update(_org(dry_run=True)))
    assert unmirrored.mirror_marked and copies == [(MIRROR, True), (MIRROR, True)]
    assert out.group_evidence is not None and out.group_evidence.groups == []


def test_a_dry_run_on_a_request_that_cannot_be_marked_reads_no_copy(
    copies: list[tuple[str, bool]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(org_identity.request_work, "mark_mirrored", lambda: False)
    e = _refused(app.handle_knowledge_source_update(_org(dry_run=True)))
    assert e.status_code == 503
    assert copies == []


def test_the_dry_run_of_the_sources_own_evidence_reads_no_copy_and_marks_nothing(
    copies: list[tuple[str, bool]],
) -> None:
    source = KnowledgeSourceGroupEvidence(mode="source")
    bag = request_work.RequestWork()
    with request_work.bind(bag):
        out = asyncio.run(
            app.handle_knowledge_source_update(_update(group_evidence=source, dry_run=True))
        )
    assert not bag.mirror_marked and copies == []
    assert out.group_evidence is not None and out.group_evidence.groups == []
