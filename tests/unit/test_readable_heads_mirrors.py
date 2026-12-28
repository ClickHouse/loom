"""`document_reads.readable_heads`, which a write's label reads the documents it cites
through: an address the namespace does not hold is answered from the newest admitted copy
of a mirror the namespace marks, every copy checked from metadata together and each
mirror's heads read once, with no text read and no mirror noted as served."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.namespace_labels import LabelStateUnavailable
from server.core import label_scope
from server.knowledge.app import copy_freshness, document_reads, source_access, source_documents
from server.knowledge.app.source_access import Admitted
from server.knowledge.store import documents as documents_repo

ORG, NS = "acme", "docs"
MIRROR_A, MIRROR_B = "acl-a", "acl-b"
OWN, ONE, TWO = "guide.md", "plan.md", "notes.md"


def _head(namespace: str, uri: str) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "namespace": namespace,
        "version": 1,
        "superseded_at": None,
        "revision": 1,
        "label_set_id": 0,
        "input_namespaces": [],
        "reach_removed": [],
    }


def _copy(mirror: str, uri: str, at: int) -> Admitted:
    return Admitted(
        namespace=NS,
        candidate={"namespace": mirror, "source_uri": uri},
        document={"version": 1, "revision": 1, "ingested_at": datetime(2026, 1, at, tzinfo=UTC)},
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {
        "heads": {NS: {OWN}},
        "admitted": [],
        "checks": [],
        "head_reads": [],
        "failed": False,
    }
    plan = SimpleNamespace(
        org=ORG,
        marked=True,
        failed=False,
        unread=False,
        discovery_sources={(MIRROR_A, "s1"): NS, (MIRROR_B, "s2"): NS, ("acl-c", "s3"): "other"},
    )
    state["plan"] = plan

    async def served(org: str, namespace: str, uris: Any, **_: Any) -> list[str]:
        return list(uris)

    async def head_reach(org: str, namespace: str, uris: list[str]) -> dict[str, Any]:
        state["head_reads"].append((namespace, sorted(uris)))
        held = state["heads"].get(namespace, set())
        return {u: _head(namespace, u) for u in uris if u in held}

    async def scope(org: str, names: Any) -> Any:
        return None

    async def prepare(org: str, names: Any) -> Any:
        return plan

    async def admitted_copies(plan: Any, namespace: str, copies: list[Any]) -> list[Admitted]:
        state["checks"].append(sorted(copies))
        plan.failed = plan.unread = state["failed"]
        return [] if state["failed"] else state["admitted"]

    async def no_get(*_: Any, **__: Any) -> Any:
        raise AssertionError("a copy's text was read")

    monkeypatch.setattr(copy_freshness, "served", served)
    monkeypatch.setattr(documents_repo, "head_reach", head_reach)
    monkeypatch.setattr(label_scope, "scope", scope)
    monkeypatch.setattr(label_scope, "admits", lambda row, scope: True)
    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_documents, "admitted_copies", admitted_copies)
    monkeypatch.setattr(source_documents, "get", no_get)
    return state


async def test_the_copies_of_every_missing_address_are_checked_together(
    world: dict[str, Any],
) -> None:
    """Fails when an address the namespace does not hold reads its copy's text, one
    address at a time, or reads a mirror's heads once per address."""
    newer, older = f"{ONE}#s2", f"{ONE}#s1"
    world["admitted"] = [
        _copy(MIRROR_A, older, 1),
        _copy(MIRROR_B, newer, 2),
        _copy(MIRROR_A, f"{TWO}#s1", 1),
    ]
    world["heads"].update({MIRROR_A: {older, f"{TWO}#s1"}, MIRROR_B: {newer}})
    got = await document_reads.readable_heads(ORG, NS, [OWN, ONE, TWO])
    assert sorted((h["namespace"], h["source_uri"]) for h in got) == [
        (MIRROR_A, f"{TWO}#s1"),
        (MIRROR_B, newer),
        (NS, OWN),
    ]
    assert world["checks"] == [
        sorted(
            [(MIRROR_A, f"{ONE}#s1"), (MIRROR_A, f"{TWO}#s1")]
            + [(MIRROR_B, f"{ONE}#s2"), (MIRROR_B, f"{TWO}#s2")]
        )
    ]
    assert world["head_reads"] == [
        (NS, sorted([OWN, ONE, TWO])),
        (MIRROR_A, [f"{TWO}#s1"]),
        (MIRROR_B, [newer]),
    ]


async def test_an_address_no_copy_admits_is_left_out(world: dict[str, Any]) -> None:
    got = await document_reads.readable_heads(ORG, NS, [OWN, ONE])
    assert [h["source_uri"] for h in got] == [OWN]
    assert world["head_reads"] == [(NS, sorted([OWN, ONE]))]


async def test_an_unread_mirror_check_refuses(world: dict[str, Any]) -> None:
    """Fails when a mirror whose check could not be read answers its copy as missing,
    which would label the write without the document the caller may read."""
    world["failed"] = True
    with pytest.raises(LabelStateUnavailable):
        await document_reads.readable_heads(ORG, NS, [OWN, ONE])
