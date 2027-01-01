"""The five knowledge.legal_hold.* handlers against an in-memory hold store: the placement
gate, numbering, the limits, the target checks, the table-TTL refusals, the confirm and
hash of a change that lets something run, release, the erasure mark and get's pages."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.auth import context as auth_context
from server.auth import machines, reach
from server.code.domain.index.repo_documents import address, repo_id
from server.core import label_scope, leases, naming, request_work
from server.core.ch import sequential_reads_active
from server.core.cursors import encode_bound_key
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    BadConfigError,
    HoldsUnreadableError,
    LegalHoldError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    PreconditionFailedError,
    ValidationError,
    error_class,
)
from server.core.field_classes import MASKED, Declaration, OrgClasses
from server.core.label_scope import LabelScope
from server.erasure.domain.scopes import HOLD_WAITS_MIGRATION
from server.identity.api.models import NamespaceRegisterInput
from server.knowledge.api.models_legal_holds import (
    HoldTargetInput,
    KnowledgeLegalHoldGetInput,
    KnowledgeLegalHoldListInput,
    KnowledgeLegalHoldPlaceInput,
    KnowledgeLegalHoldReleaseInput,
    KnowledgeLegalHoldUpdateInput,
    WouldRun,
)
from server.knowledge.app import document_state, field_masking, legal_holds
from server.knowledge.app import sources as sources_app
from server.knowledge.domain import source_links
from server.knowledge.domain.legal_holds import (
    HOLD_TARGETS_MIGRATION,
    LEGAL_HOLDS_MIGRATION,
    Hold,
    Target,
    target_key,
    would_run_sha256,
)
from server.knowledge.store import documents as documents_repo
from server.observability import degradations
from server.observability.event_args import bounded_error
from server.settings import settings
from server.transport._common import validation_errors, validation_note
from tests.unit._field_class_world import parties_world, requests_with_another_party
from tests.unit.legal_holds_fake import ADMIN, NS, ORG, PLACED, HoldsWorld
from tests.unit.legal_holds_fake import world as world  # the fixture
from tests.unit.principals import acting_as, principal


def _src(name: str) -> HoldTargetInput:
    return HoldTargetInput(kind="source", value=name)


def _doc(uri: str) -> HoldTargetInput:
    return HoldTargetInput(kind="document", value=uri)


def _repo(value: str) -> HoldTargetInput:
    return HoldTargetInput(kind="repository", value=value)


REMOTE = "https://git.example/acme/handbook.git"
RID = repo_id(REMOTE, "acme/handbook")
MIRROR = "acl-" + "0f" * 12


def place(*targets: HoldTargetInput, dry_run: bool = False, ns: str = NS) -> Any:
    body = KnowledgeLegalHoldPlaceInput(
        org=ORG, namespace=ns, reason="Matter 2026-14", targets=list(targets), dry_run=dry_run
    )
    return asyncio.run(legal_holds.handle_knowledge_legal_hold_place(body))


def update(hold_id: str = "H-7", *, ns: str = NS, **kw: Any) -> Any:
    body = KnowledgeLegalHoldUpdateInput(org=ORG, namespace=ns, hold_id=hold_id, **kw)
    return asyncio.run(legal_holds.handle_knowledge_legal_hold_update(body))


def release(hold_id: str = "H-7", *, ns: str = NS, **kw: Any) -> Any:
    body = KnowledgeLegalHoldReleaseInput(org=ORG, namespace=ns, hold_id=hold_id, **kw)
    return asyncio.run(legal_holds.handle_knowledge_legal_hold_release(body))


@pytest.fixture
def placing(monkeypatch: pytest.MonkeyPatch) -> None:
    """A fleet that is ready."""

    async def ready() -> bool:
        return True

    monkeypatch.setattr(legal_holds, "place_ready", ready)


@pytest.fixture
def corpus(world: HoldsWorld) -> HoldsWorld:
    world.source("a")
    world.source("b")
    for n in range(31):
        world.doc(f"docs://a/{n}", "a", title=f"A {n}")
    world.doc("docs://b/0", "b", title="B 0")
    world.doc("docs://contract.pdf", title="Acme MSA")
    return world


# ---- the placement gate ----


def test_update_adding_targets_is_refused_like_a_placement(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"))
    corpus.fleet = False
    with pytest.raises(OverloadedError) as e:
        update(add_targets=[_src("b")])
    assert e.value.extra["reason"] == "holds_not_ready"
    assert corpus.writes == []


def test_list_answers_the_placement(corpus: HoldsWorld) -> None:
    def listed() -> Any:
        return asyncio.run(
            legal_holds.handle_knowledge_legal_hold_list(
                KnowledgeLegalHoldListInput(org=ORG, namespace=NS)
            )
        )

    corpus.fleet = False
    out = listed()
    assert out.placement == "rolling_out" and out.holds == []
    corpus.fleet = True
    assert listed().placement == "open"


def test_removing_a_target_and_release_are_not_refused_by_the_gate(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"), ("source", "b"))
    assert update(remove_targets=[_src("b")]).changed
    assert release().released


def test_a_place_dry_run_is_answered_without_lease_gate_or_write(corpus: HoldsWorld) -> None:
    corpus.fleet = False
    out = place(_src("a"), _doc("docs://contract.pdf"), dry_run=True)
    assert out.placed is False and out.hold.hold_id == ""
    assert out.hold.documents == 32
    assert {c.target: c.documents for c in out.hold.coverage} == {
        "source:a": 31,
        "document:docs://contract.pdf": 1,
    }
    assert corpus.leases_taken == [] and corpus.writes == [] and corpus.fleet_reads == []


def test_placement_rolling_out_answers_holds_not_ready(corpus: HoldsWorld) -> None:
    corpus.fleet = False
    with pytest.raises(OverloadedError) as e:
        place(_src("a"))
    assert e.value.extra == {"retry_after_s": 30, "reason": "holds_not_ready"}
    assert e.value.message == legal_holds.PLACE_NOT_READY
    assert error_class(e.value.code, e.value.status_code)[1] is True
    assert corpus.fleet_reads == [HOLD_WAITS_MIGRATION]
    assert corpus.leases_taken == [] and corpus.writes == []
    assert asyncio.run(legal_holds.placement()) == "rolling_out"


def test_placement_open_once_the_fleet_is_ready(corpus: HoldsWorld, placing: None) -> None:
    assert asyncio.run(legal_holds.placement()) == "open"


# ---- numbering and limits ----


def test_numbers_grow_per_namespace_and_are_never_reused(corpus: HoldsWorld, placing: None) -> None:
    corpus.source("a", ns="other")
    assert place(_src("a")).hold.hold_id == "H-1"
    assert place(_src("b")).hold.hold_id == "H-2"
    assert place(_src("a"), ns="other").hold.hold_id == "H-1"
    release("H-2")
    assert place(_src("b")).hold.hold_id == "H-3"
    assert corpus.leases_taken[0] == f"legal_holds:{ORG}:{NS}"
    assert (ORG, NS) in corpus.directory_rows


def test_the_201st_active_hold_is_refused(corpus: HoldsWorld, placing: None) -> None:
    for n in range(1, 201):
        corpus.seed(n, ("source", "a"))
    for dry_run in (True, False):
        with pytest.raises(BadConfigError) as e:
            place(_src("b"), dry_run=dry_run)
        assert e.value.extra["reason"] == "hold_limit"


def test_a_request_past_1000_targets_is_refused_before_it_is_read() -> None:
    from pydantic import ValidationError as ModelError

    many = [_doc(f"docs://a/{n % 3}") for n in range(1001)]
    with pytest.raises(ModelError):
        KnowledgeLegalHoldPlaceInput(org=ORG, namespace=NS, reason="Matter", targets=many)
    with pytest.raises(ModelError):
        KnowledgeLegalHoldUpdateInput(org=ORG, namespace=NS, hold_id="H-7", remove_targets=many)


def test_501_targets_are_refused(corpus: HoldsWorld) -> None:
    with pytest.raises(BadConfigError) as e:
        place(*[_doc(f"docs://x/{n}") for n in range(501)], dry_run=True)
    assert e.value.extra["reason"] == "target_limit"


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        (_src("nope"), "unknown_source"),
        (_src("mirror"), "source_not_held"),
        (_src("worker"), "source_not_held"),
        (_doc("docs://missing"), "unknown_document"),
    ],
)
def test_targets_are_checked(corpus: HoldsWorld, target: HoldTargetInput, reason: str) -> None:
    # Mirrored, but not by the sync (`mirror_synced`): a shared Notion source.
    corpus.source("mirror", access="mirrored", kind="notion")
    corpus.source("worker", mode="worker")
    with pytest.raises(BadConfigError) as e:
        place(target, dry_run=True)
    assert e.value.extra["reason"] == reason


def test_a_missing_document_names_up_to_twenty(corpus: HoldsWorld) -> None:
    with pytest.raises(BadConfigError) as e:
        place(*[_doc(f"docs://missing/{n}") for n in range(25)], dry_run=True)
    assert len(e.value.extra["missing"]) == 20


# ---- table TTLs ----


def test_a_namespace_retention_refuses_a_hold(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.storage import retention_overrides

    monkeypatch.setattr(retention_overrides, "namespace_retention_applies", lambda t: True)
    corpus.retention[(ORG, NS)] = 30
    with pytest.raises(BadConfigError) as e:
        place(_src("a"), dry_run=True)
    assert e.value.extra == {"reason": "table_ttl", "ttl": "namespace", "retention_days": 30}


@pytest.mark.parametrize("field", ["retention_documents_days", "retention_chunks_days"])
def test_a_deployment_ttl_refuses_a_hold(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    monkeypatch.setattr(settings, field, 7)
    with pytest.raises(BadConfigError) as e:
        place(_src("a"), dry_run=True)
    assert e.value.extra == {"reason": "table_ttl", "ttl": "deployment"}


def test_a_retention_set_while_place_waited_is_seen_under_the_directory_row(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    from server.storage import retention_overrides

    monkeypatch.setattr(retention_overrides, "namespace_retention_applies", lambda t: True)

    @asynccontextmanager
    async def register_wins(org: str, ns: str, **_: Any) -> Any:
        corpus.retention[(org, ns)] = 30  # namespace.register committed first
        yield

    monkeypatch.setattr(legal_holds, "account_change", register_wins)
    with pytest.raises(BadConfigError) as e:
        place(_src("a"))
    assert e.value.extra["reason"] == "table_ttl" and corpus.writes == []


def test_a_hold_waits_out_a_content_erasure_between_its_hold_read_and_its_keys(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a namespace erasure reads the holds, then deletes the
    source keys a hold would keep: a placement in between answers ERASURE_RUNNING, read
    under the directory row. ClickHouse-only has no content namespace and reads nothing."""
    from server.core import pg
    from server.core.errors import ErasureRunningError
    from server.knowledge.store import pg_legal_holds

    asked: list[tuple[str, str]] = []

    async def in_key_step(org: str, ns: str) -> bool:
        asked.append((org, ns))
        return True

    monkeypatch.setattr(pg_legal_holds, "in_key_step", in_key_step)
    assert place(_src("a")).placed and asked == []
    written = len(corpus.writes)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    with pytest.raises(ErasureRunningError):
        place(_src("b"))
    assert asked == [(ORG, NS)] and len(corpus.writes) == written


def test_an_update_that_adds_targets_waits_out_a_content_erasure_as_a_placement_does(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Added targets keep documents the erasure's hold read did not see: under the Postgres
    authority the update writes under the directory row and answers ERASURE_RUNNING while a
    content erasure is between its hold read and its key deletion."""
    from server.core import pg
    from server.core.errors import ErasureRunningError
    from server.knowledge.store import pg_legal_holds

    hold_id = place(_src("a")).hold.hold_id
    asked: list[tuple[str, str]] = []

    async def in_key_step(org: str, ns: str) -> bool:
        asked.append((org, ns))
        return True

    monkeypatch.setattr(pg_legal_holds, "in_key_step", in_key_step)
    written = len(corpus.writes)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    with pytest.raises(ErasureRunningError):
        update(hold_id, add_targets=[_src("b")])
    assert asked == [(ORG, NS)] and len(corpus.writes) == written
    # ClickHouse-only has no content namespace: the update writes and asks nothing.
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert update(hold_id, add_targets=[_src("b")]).changed and asked == [(ORG, NS)]


def test_an_org_default_never_reaches_documents_or_chunks(monkeypatch: pytest.MonkeyPatch) -> None:
    """org.set_retention has no hold check: its default exists only under Postgres, where
    a retention reaches neither table."""
    from server.core import pg
    from server.storage import retention_overrides

    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert not retention_overrides.namespace_retention_applies("loom.documents")
    assert not retention_overrides.namespace_retention_applies("loom.chunks")


# ---- namespace.register's half of the table-TTL lock ----


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`namespace.register` over one stored loom.namespaces row of `NS`, by its admin, on a
    deployment where a namespace's retention reaches documents and chunks."""
    from server.identity.app import namespace as h
    from server.storage import retention_overrides
    from tests.unit.test_namespace_register_preserve import _CH, _existing

    monkeypatch.setattr(retention_overrides, "namespace_retention_applies", lambda t: True)
    monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: ADMIN)

    async def is_admin(*_a: Any, **_k: Any) -> None:
        return None

    async def no_estimate(*_a: Any, **_k: Any) -> None:
        return None

    @asynccontextmanager
    async def admitted(*_a: Any, **_k: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(h, "require_admin_of_existing", is_admin)
    monkeypatch.setattr(h, "retention_admitted", admitted)
    monkeypatch.setattr(h, "_applies_by", no_estimate)

    def register(*, stored: int, days: int) -> tuple[Any, list[Any]]:
        # The stored owner is sent back, as a settings change sends it.
        owner = "ana@acme.com"
        ch = _CH(_existing(retention_days=stored, warm_days=0, active=True, owner_email=owner))
        monkeypatch.setattr(h, "get_client", lambda: ch)
        body = NamespaceRegisterInput(org=ORG, namespace=NS, owner_email=owner, retention_days=days)
        return asyncio.run(h.handle_namespace_register(body)), ch.inserts

    return register


def test_register_turning_retention_on_under_an_active_hold_is_refused(
    corpus: HoldsWorld, directory: Any
) -> None:
    corpus.seed(7, ("source", "a"))
    with pytest.raises(BadConfigError) as e:
        directory(stored=0, days=30)
    assert e.value.extra == {"reason": "table_ttl", "ttl": "namespace", "retention_days": 30}
    with pytest.raises(BadConfigError):
        directory(stored=30, days=60)  # a changed value, too


def test_register_without_an_active_hold_sets_retention(corpus: HoldsWorld, directory: Any) -> None:
    corpus.seed(7, ("source", "a"), state="released")
    out, inserts = directory(stored=0, days=30)
    assert out.registered and inserts[0][1][0]["retention_days"] == 30


@pytest.mark.parametrize(("stored", "days"), [(30, 30), (30, 0)])
def test_register_keeping_or_clearing_retention_reads_no_hold(
    corpus: HoldsWorld, directory: Any, stored: int, days: int
) -> None:
    corpus.seed(7, ("source", "a"))
    corpus.unreadable = True  # a read would refuse
    out, _ = directory(stored=stored, days=days)
    assert out.registered


def test_register_with_unreadable_holds_answers_503(corpus: HoldsWorld, directory: Any) -> None:
    corpus.unreadable = True
    with pytest.raises(HoldsUnreadableError):
        directory(stored=0, days=30)


def test_a_hold_placed_first_refuses_the_register_after_it(
    corpus: HoldsWorld, placing: None, directory: Any
) -> None:
    assert place(_src("a")).placed
    with pytest.raises(BadConfigError) as e:
        directory(stored=0, days=30)
    assert e.value.extra["reason"] == "table_ttl"


# ---- the fleet and the lease ----


def test_update_and_release_wait_for_the_fleet(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"), ("source", "b"))
    corpus.fleet = False
    for call in (lambda: update(remove_targets=[_src("b")]), lambda: release()):
        with pytest.raises(OverloadedError) as e:
            call()
        assert e.value.extra == {"retry_after_s": 30}
    assert corpus.writes == []
    assert corpus.fleet_reads == [LEGAL_HOLDS_MIGRATION, LEGAL_HOLDS_MIGRATION]


def test_a_busy_lease_answers_503(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"))
    corpus.lease_busy = True
    with pytest.raises(OverloadedError) as e:
        release()
    assert e.value.extra == {"retry_after_s": 2}


def test_dry_runs_take_no_lease_and_read_no_fleet(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"), ("source", "b"))
    corpus.lease_busy, corpus.fleet = True, False
    place(_src("a"), dry_run=True)
    update(remove_targets=[_src("b")], dry_run=True)
    release(dry_run=True)
    assert corpus.fleet_reads == [] and corpus.writes == []


# ---- update ----


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"remove_targets": [_src("a")]}, "empty_hold"),
        ({"remove_targets": [_src("b")]}, "unknown_target"),
    ],
)
def test_update_refusals(corpus: HoldsWorld, kw: dict[str, Any], reason: str) -> None:
    corpus.seed(7, ("source", "a"))
    with pytest.raises(BadConfigError) as e:
        update(**kw)
    assert e.value.extra["reason"] == reason


def test_a_released_hold_is_not_changed(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"), state="released")
    with pytest.raises(BadConfigError) as e:
        update(reason="Matter 2026-15")
    assert e.value.extra["reason"] == "hold_released"


def test_an_update_needs_a_change(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"))
    with pytest.raises(ValidationError):
        update()


def test_a_new_version_carries_every_column(corpus: HoldsWorld) -> None:
    marked = PLACED + timedelta(days=1)
    corpus.seed(7, ("source", "a"), ("source", "b"), erased_at=marked, version=5)
    update(remove_targets=[_src("b")])
    (row,) = corpus.writes
    assert row["erased_at"] == marked and row["placed_at"] == PLACED
    assert row["targets"] == [("source", "a", "id-a")] and row["version"] > 5


def test_removing_a_source_counts_what_another_hold_still_keeps(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"), ("source", "b"))
    corpus.seed(9, ("document", "docs://a/1"), ("document", "docs://a/2"))
    out = update(remove_targets=[_src("a")], dry_run=True)
    assert out.would_run.documents_let_go == 31
    assert [k.model_dump() for k in out.would_run.let_go_kept] == [
        {"hold_id": "H-9", "documents": 2}
    ]
    assert out.would_run.empty() and out.would_run.preview_sha256 == ""
    assert update(remove_targets=[_src("a")]).changed  # no confirm needed


def test_the_audit_subject_says_whether_the_matter_changed(corpus: HoldsWorld) -> None:
    """The answer carries only the new matter: the same matter sent again is no change."""
    corpus.seed(7, ("source", "a"), ("source", "b"))

    async def subject(**kw: Any) -> dict[str, Any]:
        body = KnowledgeLegalHoldUpdateInput(org=ORG, namespace=NS, hold_id="H-7", **kw)
        out = await legal_holds.handle_knowledge_legal_hold_update(body)
        return legal_holds.update_audit_subject(body, out.model_dump())

    for kw, changed in (
        ({"reason": " Matter 2026-14 ", "dry_run": True}, False),
        ({"reason": "Matter 2026-15", "dry_run": True}, True),
        ({"remove_targets": [_src("b")]}, False),
        ({"reason": "Matter 2026-15"}, True),
    ):
        assert asyncio.run(subject(**kw))["reason_changed"] is changed, kw


def test_a_document_target_is_stored_and_covered_by_address(
    corpus: HoldsWorld, placing: None
) -> None:
    out = place(_doc("docs://contract.pdf"))
    assert corpus.writes[0]["targets"] == [("document", "docs://contract.pdf", "")]
    assert [c.target for c in out.hold.coverage] == ["document:docs://contract.pdf"]
    assert out.hold.targets[0].title == "Acme MSA"


# ---- mirrored sources and repository document sets ----


@pytest.fixture
def held_elsewhere(corpus: HoldsWorld) -> HoldsWorld:
    """A folder source synced into the namespace's mirror, and a repository's document
    set beside a source's document that only links the repository."""
    corpus.source("drive", access="mirrored", kind="gdrive")
    corpus.mirrors[MIRROR] = NS
    corpus.doc("drive://f/1", "drive", ns=MIRROR)
    for path in ("README.md", "docs/a.md"):
        corpus.doc(address(RID, path), title=path)
    corpus.doc("docs://linked", "a", title="links the repository")
    return corpus


def test_a_mirrored_source_is_held_with_its_copies_uncounted(
    held_elsewhere: HoldsWorld, placing: None
) -> None:
    out = place(_src("drive"), _src("a"))
    assert held_elsewhere.writes[0]["targets"] == [
        ("source", "drive", "id-drive"),
        ("source", "a", "id-a"),
    ]
    cov = {c.target: (c.documents, c.mirrored) for c in out.hold.coverage}
    assert cov == {"source:drive": (0, True), "source:a": (32, False)}
    assert out.hold.documents == 32  # the mirror's copy is kept, not counted
    assert out.hold.targets[0].source_state == "live"


@pytest.mark.parametrize("kind", ["slack", "linear", "recording"])
def test_a_shared_chat_tracker_or_recording_source_is_held_in_its_mirror(
    corpus: HoldsWorld, placing: None, kind: str
) -> None:
    """A chat, tracker or recording source with its own credential syncs its private
    channels, teams or participants' meetings into the namespace's mirror, so its hold
    covers the mirror's copies."""
    corpus.source("feed", access="mirrored", kind=kind)
    corpus.mirrors[MIRROR] = NS
    out = place(_src("feed"))
    assert corpus.writes[0]["targets"] == [("source", "feed", "id-feed")]
    assert [(c.target, c.documents, c.mirrored) for c in out.hold.coverage] == [
        ("source:feed", 0, True)
    ]
    held = asyncio.run(legal_holds.held_set(ORG, MIRROR))
    assert held.sources == {"feed": (1,)} and not held.docs
    assert out.hold.documents == 0


@pytest.mark.parametrize("value", [REMOTE, f"repo:{RID}", RID])
def test_a_repository_target_is_stored_by_id_and_counts_its_document_set(
    held_elsewhere: HoldsWorld, placing: None, value: str
) -> None:
    inside = address(RID, "docs/a.md")
    out = place(_repo(value), _doc(inside))
    assert held_elsewhere.writes[0]["targets"] == [
        ("repository", RID, ""),
        ("document", inside, ""),
    ]
    assert [(t.kind, t.value, t.title) for t in out.hold.targets][0] == ("repository", RID, "")
    cov = {c.target: c.documents for c in out.hold.coverage}
    assert cov == {f"repository:{RID}": 2, f"document:{inside}": 1}
    assert out.hold.documents == 2  # the address inside the set is counted once


def test_get_names_the_target_that_covers_each_document(held_elsewhere: HoldsWorld) -> None:
    """A held document's target is its source tag the hold names, else its address, else
    the repository whose document set holds it."""
    inside = address(RID, "docs/a.md")
    held_elsewhere.seed(7, ("source", "b"), ("repository", RID), ("document", inside))
    out = _get(documents=True)
    assert {d.source_uri: d.target for d in out.documents} == {
        "docs://b/0": "source:b",
        inside: f"document:{inside}",
        address(RID, "README.md"): f"repository:{RID}",
    }


def test_a_repository_with_no_documents_in_the_namespace_is_refused(
    held_elsewhere: HoldsWorld,
) -> None:
    with pytest.raises(BadConfigError) as e:
        place(_repo(REMOTE), _repo("repo:0123456789"), dry_run=True)
    assert e.value.extra["reason"] == "unknown_repository"
    assert "repo:0123456789" in e.value.message
    assert held_elsewhere.statements.count("repository_counts") == 1  # one read for all
    with pytest.raises(ValidationError):
        place(_repo("repo:xyz"), dry_run=True)


def test_a_remote_that_names_no_repository_is_refused_naming_no_user_info(
    world: HoldsWorld,
) -> None:
    """Fails when the refusal of a repository target holds the user info of the remote it
    was sent, on a dry run or a write, or when a store or source read is sent before it."""
    for dry_run in (True, False):
        with pytest.raises(ValidationError) as e:
            place(_repo("https://ci:made-up@git.example/api.git"), dry_run=dry_run)
        assert e.value.message == (
            "target repository: 'git.example/api' names no repository; "
            "name one by its remote (host/owner/name) or its repo:<id> tag"
        )
    assert world.statements == [] and world.writes == []


# ---- a refusal names a target's value as a quoted name ----

ADDRESS = "https://ci:made-up@git.example/acme/api"
BOTH_QUOTE_MARKS = "team'\"" + ADDRESS
LONGEST = "https://ci:made-up@git.example/" + "a" * 2017  # the 2,048 characters a value may hold


def _refused(via: str, target: HoldTargetInput) -> BadConfigError:
    """The refusal of `target` sent as place's `targets`, update's `add_targets` or
    `remove_targets`, or get's `if_removed`."""
    with pytest.raises(BadConfigError) as e:
        if via == "targets":
            place(target, dry_run=True)
        elif via == "add_targets":
            update(add_targets=[target], dry_run=True)
        elif via == "remove_targets":
            update(remove_targets=[target])
        else:
            _get(if_removed=[target])
    return e.value


@pytest.mark.parametrize(
    ("target", "noun"), [(_src, "source"), (_doc, "document")], ids=["source", "document"]
)
@pytest.mark.parametrize(
    ("value", "written"),
    [(ADDRESS, ADDRESS), (BOTH_QUOTE_MARKS, r"team\x27\x22" + ADDRESS)],
    ids=["address", "both quote marks"],
)
def test_an_unknown_source_or_document_is_refused_as_a_quoted_name(
    corpus: HoldsWorld,
    target: Callable[[str], HoldTargetInput],
    noun: str,
    value: str,
    written: str,
) -> None:
    """Fails when the refusal of a source or a document the namespace does not have writes
    anything but the value as a quoted name, whole with each quote mark as its escape, and
    the namespace after it."""
    refusal = _refused("targets", target(value))
    assert refusal.message == f"no {noun} '{written}' in '{NS}'"
    assert refusal.extra["reason"] == f"unknown_{noun}"


@pytest.mark.parametrize("via", ["remove_targets", "if_removed"])
@pytest.mark.parametrize("target", [_doc(ADDRESS), _src(ADDRESS)], ids=["document", "source"])
def test_a_target_the_hold_does_not_name_is_refused_as_a_quoted_name(
    corpus: HoldsWorld, via: str, target: HoldTargetInput
) -> None:
    """Fails when the refusal of a target the hold does not name writes the target's value
    outside the quotes of a quoted name."""
    corpus.seed(7, ("source", "a"))
    refusal = _refused(via, target)
    assert refusal.message == f"{target.kind} '{ADDRESS}' is not a target of H-7"
    assert refusal.extra["reason"] == "unknown_target"
    kept = f"{target.kind} '…' is not a target of H-7"
    assert bounded_error(refusal) == ("BadConfigError", kept)
    assert corpus.writes == []


@pytest.mark.parametrize(
    ("via", "target", "line"),
    [
        ("targets", _src, "no source {} in '…'"),
        ("targets", _doc, "no document {} in '…'"),
        ("add_targets", _doc, "no document {} in '…'"),
        ("remove_targets", _doc, "document {} is not a target of H-7"),
        ("if_removed", _doc, "document {} is not a target of H-7"),
    ],
    ids=["place source", "place document", "add document", "remove document", "if removed"],
)
@pytest.mark.parametrize(
    ("value", "named"),
    [(ADDRESS, "'…'"), (BOTH_QUOTE_MARKS, "'…'"), (LONGEST, "(name not shown)")],
    ids=["address", "both quote marks", "longest"],
)
def test_the_first_line_of_a_hold_refusal_holds_no_part_of_a_targets_value(
    corpus: HoldsWorld,
    via: str,
    target: Callable[[str], HoldTargetInput],
    line: str,
    value: str,
    named: str,
) -> None:
    """Fails when the first line the request ledger keeps of a refusal that names a
    target's value holds a part of that value: the value stands whole inside one quoted
    span, or the refusal says `(name not shown)`."""
    corpus.seed(7, ("source", "a"))
    refusal = _refused(via, target(value))
    assert bounded_error(refusal) == ("BadConfigError", line.format(named))


def test_a_repository_the_hold_does_not_name_is_refused_by_its_id(corpus: HoldsWorld) -> None:
    """Fails when the refusal of a repository the hold does not name writes anything but
    the repository's id as a quoted name."""
    corpus.seed(7, ("source", "a"))
    for sent in (REMOTE, f"repo:{RID}"):
        refusal = _refused("remove_targets", _repo(sent))
        assert refusal.message == f"repository '{RID}' is not a target of H-7"
        assert refusal.extra["reason"] == "unknown_target"


# ---- a refusal names the namespace as a quoted name, and a hold id that is not
# H-<number> is refused in fixed words ----

# A namespace and the quoted name a refusal writes for it.
_NAMESPACES = pytest.mark.parametrize(
    ("ns", "written"),
    [
        (NS, f"'{NS}'"),
        ("team'\"api", r"'team\x27\x22api'"),
        ("team\u200bapi", "'team\\u200bapi'"),
        ("a" * 2048, "(name not shown)"),
    ],
    ids=["plain", "both quote marks", "zero-width character", "2048 characters"],
)


def _refused_in(path: str, ns: str) -> LoomServerError:
    """The refusal of a source, a document or the hold H-7 that namespace `ns` does not
    have: place's for the first two, get's for the hold."""
    with pytest.raises((BadConfigError, NotFoundError)) as e:
        if path == "source":
            place(_src("team"), dry_run=True, ns=ns)
        elif path == "document":
            place(_doc("https://git.example/acme/api"), dry_run=True, ns=ns)
        else:
            asyncio.run(
                legal_holds.handle_knowledge_legal_hold_get(
                    KnowledgeLegalHoldGetInput(org=ORG, namespace=ns, hold_id="H-7")
                )
            )
    return e.value


@pytest.mark.parametrize(
    ("path", "error", "text", "line"),
    [
        ("source", "BadConfigError", "no source 'team' in {}", "no source '…' in {}"),
        (
            "document",
            "BadConfigError",
            "no document 'https://git.example/acme/api' in {}",
            "no document '…' in {}",
        ),
        ("hold", "NotFoundError", "no legal hold H-7 in {}", "no legal hold H-7 in {}"),
    ],
    ids=["place source", "place document", "get"],
)
@_NAMESPACES
def test_a_hold_refusal_writes_the_namespace_as_a_quoted_name(
    corpus: HoldsWorld, path: str, error: str, text: str, line: str, ns: str, written: str
) -> None:
    """Fails when a hold refusal that names the namespace writes it as anything but a
    quoted name (whole between single quotes with its escapes, or `(name not shown)` for a
    name that cannot be listed), or when the first line the request ledger keeps of the
    refusal holds a part of the name."""
    refusal = _refused_in(path, ns)
    assert refusal.message == text.format(written)
    kept = "'…'" if written.startswith("'") else written
    assert bounded_error(refusal) == (error, line.format(kept))


@pytest.mark.parametrize(
    "call",
    [lambda ns: update("H-7", ns=ns, reason="Matter 2026-15"), lambda ns: release("H-7", ns=ns)],
    ids=["update", "release"],
)
@_NAMESPACES
def test_update_and_release_name_the_namespace_of_a_missing_hold_as_a_quoted_name(
    corpus: HoldsWorld, call: Callable[[str], Any], ns: str, written: str
) -> None:
    """Fails when update or release answers a hold the namespace does not have with any
    text but the hold's id and the namespace as a quoted name, or when the first line the
    request ledger keeps of the refusal holds a part of the name."""
    with pytest.raises(NotFoundError) as e:
        call(ns)
    assert e.value.message == f"no legal hold H-7 in {written}"
    kept = "'…'" if written.startswith("'") else written
    assert bounded_error(e.value) == ("NotFoundError", f"no legal hold H-7 in {kept}")


@pytest.mark.parametrize(
    "model",
    [KnowledgeLegalHoldGetInput, KnowledgeLegalHoldUpdateInput, KnowledgeLegalHoldReleaseInput],
    ids=["get", "update", "release"],
)
@pytest.mark.parametrize(
    "sent",
    ["7", ADDRESS, BOTH_QUOTE_MARKS, "https://ci:made-up@git.example/" + "team/" * 2000],
    ids=["digits", "address", "both quote marks", "10031 characters"],
)
def test_a_hold_id_that_is_not_h_number_is_refused_in_fixed_words(
    model: type[pydantic.BaseModel], sent: str
) -> None:
    """Fails when the refusal of a `hold_id` that is not `H-<number>` is anything but one
    error under `hold_id` with the fixed words, or when the first line the request ledger
    keeps of it holds a part of the value sent."""
    with pytest.raises(pydantic.ValidationError) as e:
        model(org=ORG, namespace=NS, hold_id=sent)
    listed = validation_errors(e.value)
    words = (
        "a legal hold id is H-<number>, where the number is at least 1, has no leading zero "
        "and has at most nine digits"
    )
    assert [(error["loc"], error["msg"]) for error in listed] == [(["hold_id"], words)]
    assert bounded_error(validation_note(listed)) == ("ValidationError", f"hold_id: {words}")


@pytest.mark.parametrize("sent", ["H-7", "h-7", " h-7 "])
def test_a_hold_id_is_read_in_either_case_with_spaces_around_it(sent: str) -> None:
    """Fails when a hold id written in lower case or with spaces around it is not read
    as the hold's id."""
    for model in (
        KnowledgeLegalHoldGetInput,
        KnowledgeLegalHoldUpdateInput,
        KnowledgeLegalHoldReleaseInput,
    ):
        assert model(org=ORG, namespace=NS, hold_id=sent).hold_id == "H-7"


def test_a_repository_holds_waiting_erasures_are_the_rows_in_its_document_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an erasure waiting on documents of a held repository's set, whose rows
    record no source, is listed under no hold, or under a hold that names neither the
    repository nor the source."""
    by = "human:ana@acme.com"

    def hold(no: int, *targets: Target) -> Hold:
        return Hold(ORG, NS, no, "active", "M", targets, by, PLACED, by, PLACED, "", None, None, 1)

    by_repo, by_source = hold(3, Target("repository", RID)), hold(4, Target("source", "a"))

    async def counts(org: str, namespaces: list[str], **_: Any) -> list[tuple[Any, ...]]:
        return [
            (NS, "e1", "R-1", "", "", RID, 2, 1),
            (NS, "e1", "R-1", "", "", "", 5, 0),  # in no target's set
            (NS, "e2", "R-2", "a", "", "", 1, 0),
        ]

    monkeypatch.setattr(legal_holds.store, "waiting_erasure_counts", counts)
    out = asyncio.run(legal_holds.waiting_by_hold(ORG, [by_repo, by_source], None))
    assert out is not None
    assert [(w.erasure_id, w.documents, w.turns) for w in out[(NS, 3)]] == [("e1", 2, 1)]
    assert [(w.erasure_id, w.documents) for w in out[(NS, 4)]] == [("e2", 1)]


def test_the_new_kinds_wait_for_every_server_while_a_served_source_does_not(
    held_elsewhere: HoldsWorld, placing: None
) -> None:
    held_elsewhere.fleet_short = {HOLD_TARGETS_MIGRATION}
    for target in (_src("drive"), _repo(REMOTE)):
        place(target, dry_run=True)  # a preview is answered
        with pytest.raises(OverloadedError) as e:
            place(target)
        assert e.value.extra == {"retry_after_s": 30, "reason": "rollout_incomplete"}
        assert e.value.message == machines.ROLLOUT_INCOMPLETE
    assert held_elsewhere.writes == []
    assert place(_src("a")).placed
    with pytest.raises(OverloadedError) as e:
        update("H-1", add_targets=[_repo(REMOTE)])
    assert e.value.extra["reason"] == "rollout_incomplete"
    held_elsewhere.fleet_short = set()
    assert update("H-1", add_targets=[_repo(REMOTE), _src("drive")]).changed


def test_a_delete_in_the_mirror_is_refused_naming_no_hold(held_elsewhere: HoldsWorld) -> None:
    held_elsewhere.seed(3, ("source", "drive"), ("document", "drive://f/1"))
    with pytest.raises(LegalHoldError) as e:
        asyncio.run(
            legal_holds.assert_not_held(
                ORG, MIRROR, ["drive://f/1"], verb="delete", caller_is_admin=True
            )
        )
    assert e.value.extra["held"] == ["drive://f/1"] and "hold_ids" not in e.value.extra
    assert "H-3" not in e.value.message
    # The namespace's document target names its own address, never the mirror's copy.
    held = asyncio.run(legal_holds.held_set(ORG, MIRROR))
    assert held.sources == {"drive": (3,)} and not held.docs


def test_a_mirrors_hold_reads_are_its_namespaces(held_elsewhere: HoldsWorld) -> None:
    held_elsewhere.seed(3, ("repository", RID))
    assert asyncio.run(legal_holds.held_set(ORG, MIRROR)).empty()
    assert asyncio.run(legal_holds.held_set(ORG, NS)).covers(None, address(RID, "x.md")) == (3,)


# ---- confirm and hash ----

_WAITING = WouldRun(deferred_deletions={"retention": 3}, documents_let_go=31)


@pytest.fixture
def waiting(monkeypatch: pytest.MonkeyPatch) -> list[WouldRun]:
    """`would_run` answering something that waits: PR-06's never does."""
    answers = [_WAITING]

    async def fake(
        org: str, ns: str, hold: Any, removed: Any, counted: Any
    ) -> tuple[WouldRun, str]:
        wr = answers[-1]
        if wr.empty():
            return wr, ""
        keys = [target_key(t) for t in removed]
        digest = would_run_sha256(
            hold.label,
            keys,
            groups=(),
            counts=wr.deferred_deletions or {},
            erasures=[],
            still_held=[],
            truncated=False,
        )
        return wr, digest

    monkeypatch.setattr(legal_holds, "would_run", fake)
    return answers


def _hash(label: str, *removed: Target, counts: dict[str, int]) -> str:
    return would_run_sha256(
        label,
        [target_key(t) for t in removed],
        groups=(),
        counts=counts,
        erasures=[],
        still_held=[],
        truncated=False,
    )


def test_a_change_that_lets_something_run_needs_the_id_and_the_hash(
    corpus: HoldsWorld, waiting: list[WouldRun]
) -> None:
    corpus.seed(7, ("source", "a"))
    preview = release(dry_run=True).would_run.preview_sha256
    assert preview == _hash("H-7", Target("source", "a", "id-a"), counts={"retention": 3})
    assert len(preview) == 64
    with pytest.raises(ValidationError) as e:
        release()
    assert e.value.extra["code"] == "CONFIRM_REQUIRED"
    assert e.value.extra["would_run"]["preview_sha256"] == ""
    with pytest.raises(ValidationError):
        release(confirm="h-7")
    assert corpus.leases_taken == [] and corpus.writes == []
    out = release(confirm="h-7", preview_sha256=preview)
    assert out.released and out.would_run.preview_sha256 == ""
    assert len(corpus.writes) == 1


def test_a_preview_that_changed_under_the_lease_is_stale(
    corpus: HoldsWorld, waiting: list[WouldRun], monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus.seed(7, ("source", "a"))
    preview = release(dry_run=True).would_run.preview_sha256
    real_lease = corpus.cluster_lease

    def lease_then_more(name: str, **kw: Any) -> Any:
        waiting.append(WouldRun(deferred_deletions={"retention": 4}, documents_let_go=31))
        return real_lease(name, **kw)

    from server.core import leases

    monkeypatch.setattr(leases, "cluster_lease", lease_then_more)
    with pytest.raises(PreconditionFailedError) as e:
        release(confirm="H-7", preview_sha256=preview)
    assert e.value.extra["reason"] == "preview_stale"
    assert e.value.extra["would_run"]["deferred_deletions"] == {"retention": 4}
    assert e.value.extra["would_run"]["preview_sha256"] == ""
    assert error_class(e.value.code, e.value.status_code) == ("input", False)
    assert corpus.writes == []


def test_the_hash_of_another_removal_is_stale(corpus: HoldsWorld, waiting: list[WouldRun]) -> None:
    corpus.seed(7, ("source", "a"), ("source", "b"))
    preview = update(remove_targets=[_src("a")], dry_run=True).would_run.preview_sha256
    with pytest.raises(PreconditionFailedError) as e:
        update(remove_targets=[_src("b")], confirm="H-7", preview_sha256=preview)
    assert e.value.extra["reason"] == "preview_stale"


def test_an_empty_would_run_ignores_confirm_and_hash(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"), ("source", "b"))
    out = update(remove_targets=[_src("b")], preview_sha256="f" * 64)
    assert out.changed and out.would_run.preview_sha256 == ""


# ---- release ----


def test_a_second_release_writes_nothing(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"))
    first = release()
    assert first.released and first.would_run.documents_let_go == 31
    assert not release().released
    assert len(corpus.writes) == 1


def test_a_repeated_release_and_an_unchanged_update_record_the_stored_row(
    corpus: HoldsWorld,
) -> None:
    """Fails when the repeat of a call whose record write failed records nothing: the
    hold's ClickHouse row is then one version ahead of its record until its next change.
    A dry run records nothing."""
    corpus.seed(7, ("source", "a"), version=5)
    corpus.seed(8, ("source", "b"), state="released", version=9)
    active, released = (dict(r) for r in corpus.rows)

    assert not update(reason="Matter 2026-14", dry_run=True).changed
    assert not release("H-8", dry_run=True).released
    assert corpus.recorded == []

    assert not update(reason="Matter 2026-14").changed
    assert corpus.recorded == [active]
    assert not release("H-8").released
    assert corpus.recorded == [active, released]
    assert corpus.writes == []  # neither writes a hold row


def test_target_titles(corpus: HoldsWorld) -> None:
    corpus.doc("docs://untitled")
    corpus.seed(
        7, ("source", "a"), ("document", "docs://contract.pdf"), ("document", "docs://untitled")
    )
    corpus.seed(8, ("document", "docs://gone"))
    hold = release(dry_run=True).hold
    assert [t.title for t in hold.targets] == ["", "Acme MSA", ""]
    assert release("H-8", dry_run=True).hold.targets[0].title is None


ONE, TWO = "doc://made-up/one", "doc://made-up/two"
UNTITLED, ABSENT, ELSEWHERE = (
    "doc://made-up/untitled",
    "doc://made-up/absent",
    "doc://made-up/three",
)
_H7 = {"org": ORG, "namespace": NS, "hold_id": "H-7"}


def _place_body(**kw: Any) -> KnowledgeLegalHoldPlaceInput:
    return KnowledgeLegalHoldPlaceInput(
        org=ORG, namespace=NS, reason="Matter 2026-14", targets=[_doc(ONE)], **kw
    )


async def _hold_answers() -> dict[str, Any]:
    """What each read and dry run of the hold ops answers for H-7, and a list over two
    namespaces, as the wire carries them."""
    answers = {
        "get": await legal_holds.handle_knowledge_legal_hold_get(KnowledgeLegalHoldGetInput(**_H7)),
        "documents": await legal_holds.handle_knowledge_legal_hold_get(
            KnowledgeLegalHoldGetInput(**_H7, documents=True)
        ),
        "list": await legal_holds.handle_knowledge_legal_hold_list(
            KnowledgeLegalHoldListInput(org=ORG, namespace=NS, namespaces=[NS, "other"])
        ),
        "place": await legal_holds.handle_knowledge_legal_hold_place(_place_body(dry_run=True)),
        "update": await legal_holds.handle_knowledge_legal_hold_update(
            KnowledgeLegalHoldUpdateInput(**_H7, reason="Matter 2026-15", dry_run=True)
        ),
        "release": await legal_holds.handle_knowledge_legal_hold_release(
            KnowledgeLegalHoldReleaseInput(**_H7, dry_run=True)
        ),
    }
    return {name: out.model_dump(mode="json") for name, out in answers.items()}


def _target_titles(answer: dict[str, Any]) -> list[str | None]:
    return [t["title"] for t in answer["hold"]["targets"]]


async def test_a_hold_names_a_document_by_address_alone_where_a_field_class_is_hidden_from_the_request(
    world: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an answer of a hold op (get, its document list, list, or a dry run of
    place, update or release) names a document by its title for a request a field class
    of the hold's namespace is hidden from: an admin under an audience, an agent of a bot,
    a person whose call runs through a bot, or a person or a bot on a call a trusted
    caller carries; or when it withholds an address, a target, a count or a state, the
    title of a hold in a namespace that declares no class, or a title from the admin
    alone; or reads an untitled document or a missing one as masked; or when a place
    such a request stores names the title, or says the classes were not read."""
    call, notes = "Call with ci@git.example", "Notes on ci@git.example"
    world.source("a")
    world.doc(ONE, title=call)
    world.doc(TWO, "a", title=notes)
    world.doc(UNTITLED)
    world.seed(7, ("document", ONE), ("source", "a"), ("document", UNTITLED), ("document", ABSENT))
    world.doc(ELSEWHERE, title="Plan of record", ns="other")
    world.seed(3, ("document", ELSEWHERE), ns="other")
    parties_world(monkeypatch, [Declaration(NS, "customer", "contact", "facet:a/customer")])

    alone = principal("admin", org=ORG, namespaces=(NS,), subject="ci", service_account=False)
    with acting_as(alone):
        own = await _hold_answers()
    for name in ("get", "documents", "update", "release"):
        assert _target_titles(own[name]) == [call, "", "", None], name
    assert _target_titles(own["place"]) == [call]
    assert [_target_titles({"hold": h}) for h in own["list"]["holds"]] == [
        [call, "", "", None],
        ["Plan of record"],
    ]
    assert [(d["source_uri"], d["title"]) for d in own["documents"]["documents"]] == [
        (ONE, call),
        (TWO, notes),
        (UNTITLED, ""),
    ]
    # Every other field of each answer is the admin's own: the addresses, the targets,
    # `documents`, `coverage`, `deferred_deletions`, `waiting_erasures`, `conflicts`.
    masked = json.loads(
        json.dumps(own)
        .replace(json.dumps(call), f'"{MASKED}"')
        .replace(json.dumps(notes), f'"{MASKED}"')
    )

    # The first request is under an audience, which the gate refuses for a hold op before
    # its handler; the handler answers it as the others.
    requests = await requests_with_another_party(
        monkeypatch, "knowledge.legal_hold.get", org=ORG, namespace=NS
    )
    for auth, bound in requests:
        with acting_as(auth), reach.bound(bound):
            seen = await _hold_answers()
        assert "ci@git.example" not in json.dumps(seen)
        assert _target_titles(seen["get"]) == [MASKED, "", "", None]
        # A list decides each hold by its own namespace: `other` declares no class.
        assert [_target_titles({"hold": h}) for h in seen["list"]["holds"]] == [
            [MASKED, "", "", None],
            ["Plan of record"],
        ]
        assert [(d["title"], d["target"]) for d in seen["documents"]["documents"]] == [
            (MASKED, f"document:{ONE}"),
            (MASKED, "source:a"),
            ("", f"document:{UNTITLED}"),
        ]
        assert seen == masked
    assert world.writes == []

    # A place stored for the first request that runs through a bot answers as its dry run
    # does. The classes were read, so `degraded` names nothing.
    auth, bound = next((a, b) for a, b in requests if b.bot)
    degradations.begin()
    with acting_as(auth), reach.bound(bound):
        stored = await legal_holds.handle_knowledge_legal_hold_place(_place_body())
    assert (stored.placed, stored.hold.hold_id) == (True, "H-8")
    assert [(t.value, t.title) for t in stored.hold.targets] == [(ONE, MASKED)]
    assert "ci@git.example" not in stored.model_dump_json()
    assert [(w["hold_no"], w["state"]) for w in world.writes] == [(8, "active")]
    assert not any("field_classes_unread" in note for note in degradations.current())


async def test_a_stored_hold_answers_with_its_titles_masked_when_the_classes_cannot_be_read(
    world: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read or a dry run of a hold answers while the field classes of its
    namespace cannot be read; or when a place, an update or a release that stored its
    change is refused for them, names a document's title, or leaves `degraded` without
    `field_classes_unread`."""
    world.doc(ONE, title="Call with ci@git.example")
    world.seed(7, ("document", ONE))

    async def unread(org: str) -> OrgClasses:
        raise field_masking.FieldClassesUnavailable()

    monkeypatch.setattr(field_masking, "org_classes", unread)
    for handler, body in (
        (legal_holds.handle_knowledge_legal_hold_get, KnowledgeLegalHoldGetInput(**_H7)),
        (
            legal_holds.handle_knowledge_legal_hold_list,
            KnowledgeLegalHoldListInput(org=ORG, namespace=NS),
        ),
        (legal_holds.handle_knowledge_legal_hold_place, _place_body(dry_run=True)),
        (
            legal_holds.handle_knowledge_legal_hold_update,
            KnowledgeLegalHoldUpdateInput(**_H7, reason="Matter 2026-15", dry_run=True),
        ),
        (
            legal_holds.handle_knowledge_legal_hold_release,
            KnowledgeLegalHoldReleaseInput(**_H7, dry_run=True),
        ),
    ):
        with pytest.raises(field_masking.FieldClassesUnavailable):
            await handler(body)
    assert world.writes == []
    assert not any("field_classes_unread" in note for note in degradations.current())

    out = await legal_holds.handle_knowledge_legal_hold_place(_place_body())

    assert (out.placed, out.hold.hold_id) == (True, "H-8")
    assert [(t.value, t.title) for t in out.hold.targets] == [(ONE, MASKED)]
    assert "ci@git.example" not in out.model_dump_json()
    assert [(w["hold_no"], w["state"]) for w in world.writes] == [(8, "active")]
    assert any("field_classes_unread" in note for note in degradations.current())

    # An update and a release that stored their change answer as the place does; each
    # starts from an empty note list, so the note it reads is its own.
    degradations.begin()
    changed = await legal_holds.handle_knowledge_legal_hold_update(
        KnowledgeLegalHoldUpdateInput(**_H7, reason="Matter 2026-15")
    )
    assert changed.changed and [t.title for t in changed.hold.targets] == [MASKED]
    assert any("field_classes_unread" in note for note in degradations.current())
    degradations.begin()
    released = await legal_holds.handle_knowledge_legal_hold_release(
        KnowledgeLegalHoldReleaseInput(**_H7)
    )
    assert released.released and [t.title for t in released.hold.targets] == [MASKED]
    assert any("field_classes_unread" in note for note in degradations.current())
    assert [(w["hold_no"], w["state"]) for w in world.writes] == [
        (8, "active"),
        (7, "active"),
        (7, "released"),
    ]


def test_a_marked_hold_is_released_scrubbed(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"), erased_at=PLACED + timedelta(days=1))
    release()
    (row,) = corpus.writes
    assert row["state"] == "released" and row["reason"] == "" and row["targets"] == []
    assert row["placed_by"] == row["updated_by"] == row["released_by"] == ""
    assert row["erased_at"] == PLACED + timedelta(days=1)
    assert not release().released and len(corpus.writes) == 1


def test_mark_erased_marks_only_holds_placed_before_the_erasure(corpus: HoldsWorld) -> None:
    corpus.seed(2, ("source", "a"))
    corpus.seed(5, ("source", "b"))
    corpus.rows[-1]["placed_at"] = PLACED + timedelta(days=2)
    n = asyncio.run(legal_holds.mark_erased(ORG, [NS], placed_before=PLACED + timedelta(days=1)))
    assert n == 1 and corpus.head(2)["erased_at"] is not None
    assert corpus.head(5)["erased_at"] is None
    # A resumed step finds it marked.
    again = asyncio.run(
        legal_holds.mark_erased(ORG, [NS], placed_before=PLACED + timedelta(days=1))
    )
    assert again == 0
    release("H-5")
    assert corpus.head(5)["reason"] == "Matter 2026-14" and corpus.head(5)["targets"]


# ---- get ----


def test_get_of_another_namespace_is_not_found(corpus: HoldsWorld) -> None:
    corpus.seed(1, ("source", "a"), ns="other")
    with pytest.raises(NotFoundError):
        asyncio.run(
            legal_holds.handle_knowledge_legal_hold_get(
                KnowledgeLegalHoldGetInput(org=ORG, namespace=NS, hold_id="H-1")
            )
        )


def test_get_pages_a_holds_documents_by_cursor(corpus: HoldsWorld) -> None:
    for n in range(1, 6):
        corpus.doc(f"u{n}", title=f"U{n}")
    corpus.seed(7, *[("document", f"u{n}") for n in range(1, 6)])

    def page(cursor: str | None = None, **kw: Any) -> Any:
        return asyncio.run(
            legal_holds.handle_knowledge_legal_hold_get(
                KnowledgeLegalHoldGetInput(
                    org=ORG,
                    namespace=NS,
                    hold_id="H-7",
                    documents=True,
                    limit=2,
                    cursor=cursor,
                    **kw,
                )
            )
        )

    first = page()
    assert [d.source_uri for d in first.documents] == ["u1", "u2"] and first.next_cursor
    second = page(first.next_cursor)
    assert [d.source_uri for d in second.documents] == ["u3", "u4"]
    last = page(second.next_cursor)
    assert [d.source_uri for d in last.documents] == ["u5"] and last.next_cursor is None
    assert {d.target for d in first.documents} == {"document:u1", "document:u2"}
    corpus.seed(8, ("document", "u1"))
    with pytest.raises(ValidationError):
        asyncio.run(
            legal_holds.handle_knowledge_legal_hold_get(
                KnowledgeLegalHoldGetInput(
                    org=ORG, namespace=NS, hold_id="H-8", documents=True, cursor=first.next_cursor
                )
            )
        )


def test_get_and_list_read_a_stored_holds_coverage_alike(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus.seed(7, ("source", "a"), ("source", "b"), ("document", "docs://contract.pdf"))

    async def by_namespace(*_: Any) -> Any:
        raise AssertionError("a stored hold's coverage reads its targets inside")

    monkeypatch.setattr(legal_holds.store, "source_combos", by_namespace)
    got = asyncio.run(
        legal_holds.handle_knowledge_legal_hold_get(
            KnowledgeLegalHoldGetInput(org=ORG, namespace=NS, hold_id="H-7")
        )
    ).hold
    (listed,) = _list().holds
    assert got.coverage == listed.coverage and got.documents == listed.documents == 33


class _SeenClient:
    """A ClickHouse client that notes, per statement, whether it read sequentially."""

    def __init__(self) -> None:
        self.sequential: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[Any]:
        self.sequential.append(sequential_reads_active())
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> None:
        self.sequential.append(sequential_reads_active())


@pytest.mark.legal_holds  # the real store reads, not the autouse stubs
def test_a_read_of_stored_holds_targets_reads_sequentially() -> None:
    """get, a release's preview and list read a hold's row sequentially: the statements
    that read its targets inside do too, so a lagging replica never answers what an older
    version covered beside the current row."""
    from server.knowledge.store import legal_holds as real_store

    client: Any = _SeenClient()  # a store client in duck type
    holds = [(NS, 7)]

    async def reads() -> None:
        await real_store.page_source_combos(ORG, holds, ch=client)
        await real_store.page_document_presence(ORG, holds, ch=client)
        await real_store.documents_page(ORG, NS, 7, after="", limit=1, ch=client)
        await real_store.let_go(ORG, NS, 7, ["k"], ch=client)
        await real_store.on_hold_by_source(ORG, NS, ch=client)
        await real_store.would_run_counts(ORG, NS, 7, ["k"], ch=client)
        await real_store.would_run_addresses(ORG, NS, 7, ["k"], [("a", "x")], limit=1, ch=client)
        await real_store.still_held_addresses(ORG, NS, 7, ["k"], limit=1, ch=client)
        await real_store.deferred_counts(ORG, [NS], ch=client)
        await real_store.deferred_on_document_targets(ORG, [NS], ch=client)
        await real_store.deferred_causes(ORG, NS, ["h"], ch=client)
        await real_store.held_count_of_source(ORG, NS, "a", ch=client)

    asyncio.run(reads())
    assert client.sequential == [True] * 13


def test_unreadable_holds_answer_503(corpus: HoldsWorld) -> None:
    corpus.seed(7, ("source", "a"))
    corpus.unreadable = True
    with pytest.raises(HoldsUnreadableError):
        release()


# ---- list ----


def _list(**kw: Any) -> Any:
    body = KnowledgeLegalHoldListInput(org=ORG, namespace=NS, **kw)
    return asyncio.run(legal_holds.handle_knowledge_legal_hold_list(body))


@pytest.fixture
def org_view(monkeypatch: pytest.MonkeyPatch, corpus: HoldsWorld) -> dict[str, Any]:
    """The org-wide view: who calls, and what `every_namespace_scope` hides."""
    from server.auth import authz, sharing

    view: dict[str, Any] = {"org_admin": True, "accessible": True, "params": {}, "tree": {}}

    async def scope(org: str) -> Any:
        params = dict(view["params"])
        where = " AND namespace NOT IN {ns_hidden:Array(String)}" if "ns_hidden" in params else ""
        corpus.hidden = set(params.get("ns_hidden", ()))
        return SimpleNamespace(accessible=view["accessible"], where=where, params=params)

    async def tree(org: str) -> Any:
        return SimpleNamespace(parent=view["tree"])

    monkeypatch.setattr(auth_context, "current_auth", lambda: SimpleNamespace(org=ORG))
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: view["org_admin"])
    monkeypatch.setattr(auth_context, "every_namespace_scope", scope)
    monkeypatch.setattr(sharing, "tree", tree)
    return view


def test_listing_every_namespace_needs_an_org_admin(org_view: dict[str, Any]) -> None:
    from server.core.errors import AuthInsufficientError

    org_view["org_admin"] = False
    with pytest.raises(AuthInsufficientError):
        _list(namespaces=["*"])


def test_an_org_admin_token_of_every_org_lists_no_hold_across_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An org admin's token whose org is `*` holds no org-wide view (`authz.org_reach`):
    the gate gives its role no reach past its claim and grants, so a list of every
    namespace's holds is refused before any read."""
    from server.auth import context as auth_context
    from server.auth.jwt import AuthInfo
    from server.core.errors import AuthInsufficientError
    from server.operations.base import Role

    star = AuthInfo(
        subject="ops", org="*", namespaces=("*",), roles=(Role.ORG_ADMIN,), is_service_account=False
    )

    async def unread(org: str) -> Any:
        raise AssertionError("refused before any read")

    monkeypatch.setattr(auth_context, "current_auth", lambda: star)
    monkeypatch.setattr(auth_context, "every_namespace_scope", unread)
    with pytest.raises(AuthInsufficientError):
        _list(namespaces=["*"])


def test_star_lists_alone(org_view: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _list(namespaces=["*", NS])


def test_an_org_admin_lists_every_namespace_it_may_read(
    org_view: dict[str, Any], corpus: HoldsWorld
) -> None:
    corpus.seed(1, ("source", "a"), ns="eng")
    corpus.seed(2, ("source", "a"))
    corpus.seed(1, ("source", "a"), ns="r")
    org_view["params"] = {"ns_hidden": ["r"]}
    out = _list(namespaces=["*"])
    assert [(h.namespace, h.hold_id) for h in out.holds] == [("eng", "H-1"), (NS, "H-2")]
    assert out.partial is True
    (namespaces, visible), *_ = corpus.pages
    assert namespaces is None and "ns_hidden" in visible[0] and visible[1]["ns_hidden"] == ["r"]


def test_partial_is_set_by_what_is_hidden_never_by_where_holds_are(
    org_view: dict[str, Any], corpus: HoldsWorld
) -> None:
    assert _list(namespaces=["*"]).partial is False
    org_view["params"] = {"col_readable": ["col-a"]}
    org_view["tree"] = {"col-a": "", "col-x": ""}
    assert _list(namespaces=["*"]).partial is True
    assert _list().partial is False


def test_an_unclassified_org_refuses_before_any_read(
    org_view: dict[str, Any], corpus: HoldsWorld
) -> None:
    from server.core.errors import AuthInsufficientError

    org_view["accessible"] = False
    with pytest.raises(AuthInsufficientError) as e:
        _list(namespaces=["*"])
    assert e.value.extra["reason"] == "classification_unavailable"
    assert corpus.pages == []


def test_an_org_wide_read_never_runs_unfiltered() -> None:
    from server.knowledge.store import legal_holds as real_store

    with pytest.raises(ValueError):
        asyncio.run(real_store.rows_page(ORG, None, include_released=False, after=None, limit=1))


def test_the_org_wide_filter_applies_before_the_limit() -> None:
    from server.knowledge.store import legal_holds as real_store

    sent: list[tuple[str, dict[str, Any]]] = []

    class Client:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[Any]:
            sent.append((sql, params))
            return []

    where = " AND namespace NOT IN {ns_hidden:Array(String)}"
    visible = (where, {"ns_hidden": ["r"], "col_readable": ["col-a"]})
    client: Any = Client()  # a store client in duck type
    asyncio.run(
        real_store.rows_page(
            ORG, None, include_released=False, after=None, limit=2, visible=visible, ch=client
        )
    )
    ((sql, params),) = sent
    assert sql.index(where) < sql.index("ORDER BY") < sql.index("LIMIT")
    assert params["ns_hidden"] == ["r"] and params["col_readable"] == ["col-a"]


def test_a_hidden_namespaces_holds_never_shorten_a_page(
    org_view: dict[str, Any], corpus: HoldsWorld
) -> None:
    """300 holds of a restricted namespace sort before the visible ones: the page is
    still full, and it holds and covers none of them."""
    for n in range(1, 301):
        corpus.seed(n, ("source", "a"), ns="a-restricted")
    for n in range(1, 4):
        corpus.seed(n, ("source", "a"))
    org_view["params"] = {"ns_hidden": ["a-restricted"]}
    first = _list(namespaces=["*"], limit=2)
    assert [(h.namespace, h.hold_id) for h in first.holds] == [(NS, "H-3"), (NS, "H-2")]
    rest = _list(namespaces=["*"], limit=2, cursor=first.next_cursor)
    assert [(h.namespace, h.hold_id) for h in rest.holds] == [(NS, "H-1")]
    assert rest.next_cursor is None and rest.partial is True


def test_a_cursor_is_bound_to_the_hidden_set_it_was_issued_under(
    org_view: dict[str, Any], corpus: HoldsWorld
) -> None:
    for ns in ("eng", "ops", "r"):
        corpus.seed(1, ("source", "a"), ns=ns)
    org_view["params"] = {"ns_hidden": ["r"]}
    first = _list(namespaces=["*"], limit=1)
    assert [h.namespace for h in first.holds] == ["eng"] and first.next_cursor
    for hidden in ({"ns_hidden": ["ops", "r"]}, {}):
        org_view["params"] = hidden
        with pytest.raises(ValidationError):
            _list(namespaces=["*"], limit=1, cursor=first.next_cursor)
    org_view["params"] = {"ns_hidden": ["r"]}
    nxt = _list(namespaces=["*"], limit=1, cursor=first.next_cursor)
    assert [h.namespace for h in nxt.holds] == ["ops"]


def test_naming_a_namespace_the_caller_does_not_administer_is_refused(corpus: HoldsWorld) -> None:
    from server.core.errors import AuthInsufficientError

    corpus.admin = False
    with pytest.raises(AuthInsufficientError):
        _list(namespaces=["eng"])


def test_a_cursor_is_bound_to_its_scope(corpus: HoldsWorld) -> None:
    for n in range(1, 4):
        corpus.seed(n, ("source", "a"))
    first = _list(limit=2)
    assert [h.hold_id for h in first.holds] == ["H-3", "H-2"] and first.next_cursor
    for kw in (
        {"namespaces": [NS, "eng"]},
        {"include_released": True},
    ):
        with pytest.raises(ValidationError):
            _list(limit=2, cursor=first.next_cursor, **kw)
    again = _list(limit=2, cursor=first.next_cursor, namespaces=[NS])
    assert [h.hold_id for h in again.holds] == ["H-1"] and again.next_cursor is None


def test_a_named_cursor_is_refused_org_wide_and_in_another_org(
    org_view: dict[str, Any], corpus: HoldsWorld
) -> None:
    for n in range(1, 4):
        corpus.seed(n, ("source", "a"))
    first = _list(limit=2)
    with pytest.raises(ValidationError):
        _list(limit=2, cursor=first.next_cursor, namespaces=["*"])
    elsewhere = KnowledgeLegalHoldListInput(
        org="other", namespace=NS, limit=2, cursor=first.next_cursor
    )
    with pytest.raises(ValidationError):
        asyncio.run(legal_holds.handle_knowledge_legal_hold_list(elsewhere))


@pytest.mark.parametrize("key", [f"{NS}7", f"{NS}\x00H-7", f"{NS}\x00{2**32}"])
def test_a_cursor_whose_key_is_not_a_namespace_and_number_is_refused(
    corpus: HoldsWorld, key: str
) -> None:
    """A key the op signed but never wrote: no separator, or no hold number after it."""
    scope = legal_holds._list_scope(ORG, legal_holds._names_key([NS]), False)
    with pytest.raises(ValidationError):
        _list(cursor=encode_bound_key(scope, key))


def test_a_page_of_holds_over_50_namespaces_takes_seven_statements(corpus: HoldsWorld) -> None:
    """The page, its namespaces' row counts, one combination read, one presence read
    and one source list for every hold's coverage, and two reads of what waits on them,
    however many namespaces."""
    names = [f"n{i:02}" for i in range(50)]
    for ns in names:
        corpus.source("a", ns=ns)
        for d in range(1000):
            corpus.doc(f"docs://{ns}/{d}", "a", ns=ns)
        corpus.seed(1, ("source", "a"), ("document", f"docs://{ns}/0"), ns=ns)
    corpus.statements.clear()
    out = _list(namespaces=names, limit=50)
    assert [h.namespace for h in out.holds] == names and out.next_cursor is None
    assert {h.documents for h in out.holds} == {1000}
    assert corpus.statements == [
        "rows_page",
        "document_rows",
        "page_source_combos",
        "page_document_presence",
        "active_sources_in",
        "deferred_counts",
        "deferred_on_document_targets",
    ]


def test_a_page_reads_coverage_of_its_first_namespaces_only(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(legal_holds, "LIST_COVERAGE_ROWS", 40)
    for ns in ("a1", "a2", "a3"):
        for n in range(30):
            corpus.doc(f"docs://{ns}/{n}", "a", ns=ns)
        corpus.seed(1, ("source", "a"), ns=ns)
    out = _list(namespaces=["a1", "a2", "a3"])
    assert [h.namespace for h in out.holds] == ["a1"] and out.next_cursor
    nxt = _list(namespaces=["a1", "a2", "a3"], cursor=out.next_cursor)
    assert [h.namespace for h in nxt.holds] == ["a2"]


def test_a_hold_naming_two_sources_counts_a_document_once(corpus: HoldsWorld) -> None:
    corpus.doc("docs://both", "a", "b")
    corpus.seed(7, ("source", "a"), ("source", "b"))
    (hold,) = _list().holds
    assert hold.documents == 33
    assert {c.target: c.documents for c in hold.coverage} == {"source:a": 32, "source:b": 2}


# ---- what waits on a hold (deferred removal records) ----


def _get(**kw: Any) -> Any:
    body = KnowledgeLegalHoldGetInput(org=ORG, namespace=NS, hold_id="H-7", **kw)
    return asyncio.run(legal_holds.handle_knowledge_legal_hold_get(body))


@pytest.fixture
def deferrals(world: HoldsWorld) -> HoldsWorld:
    """H-7 over five documents, two of whose deletions wait; one of those is also under
    H-9."""
    world.source("a")
    for n in range(1, 6):
        world.doc(f"u{n}", "a", title=f"U{n}")
    world.seed(7, ("source", "a"))
    world.seed(9, ("document", "u2"))
    world.defer("u2", "a", "source_retired")
    world.defer("u4", "a", "retention")
    return world


def test_get_waiting_only_lists_the_documents_whose_deletion_waits(deferrals: HoldsWorld) -> None:
    deferrals.statements.clear()
    out = _get(waiting_only=True)
    assert [(d.source_uri, d.deferred_cause, d.also_held_by) for d in out.documents] == [
        ("u2", "source_retired", ["H-9"]),
        ("u4", "retention", []),
    ]
    page = deferrals.statements[deferrals.statements.index("documents_page") :]
    assert page.count("active_rows") == 1 and page.count("deferred_causes") == 1


def test_get_lists_every_covered_document_with_its_cause(deferrals: HoldsWorld) -> None:
    out = _get(documents=True)
    assert [d.source_uri for d in out.documents] == ["u1", "u2", "u3", "u4", "u5"]
    assert {d.source_uri: d.deferred_cause for d in out.documents}["u1"] is None


def test_a_record_whose_cause_has_no_evaluator_is_listed(deferrals: HoldsWorld) -> None:
    deferrals.defer("u5", "a", "optout")  # no evaluator on this build
    out = _get(waiting_only=True)
    assert "u5" in [d.source_uri for d in out.documents]


def test_get_if_removed_lists_what_removing_the_targets_lets_go(world: HoldsWorld) -> None:
    world.source("a")
    world.doc("u1", "a")
    world.doc("u2", "a")
    world.doc("u3")
    world.seed(7, ("source", "a"), ("document", "u2"), ("document", "u3"))
    out = _get(if_removed=[_src("a")])
    assert [d.source_uri for d in out.documents] == ["u1"]
    with pytest.raises(BadConfigError) as e:
        _get(if_removed=[_src("b")])
    assert e.value.extra["reason"] == "unknown_target"


def test_get_if_removed_on_a_released_hold_is_refused(world: HoldsWorld) -> None:
    world.doc("u1")
    world.seed(7, ("document", "u1"), state="released")
    with pytest.raises(BadConfigError) as e:
        _get(if_removed=[_doc("u1")])
    assert e.value.extra["reason"] == "hold_released"


def test_a_get_cursor_is_bound_to_its_filters(deferrals: HoldsWorld) -> None:
    first = _get(waiting_only=True, limit=1)
    assert first.next_cursor
    with pytest.raises(ValidationError):
        _get(documents=True, limit=1, cursor=first.next_cursor)
    removed = _get(if_removed=[_src("a")], limit=1)
    with pytest.raises(ValidationError):
        _get(documents=True, limit=1, cursor=removed.next_cursor)
    assert _get(waiting_only=True, limit=1, cursor=first.next_cursor).documents[0].source_uri == (
        "u4"
    )


def test_a_cursor_without_filters_keeps_the_scope_it_had() -> None:
    """A page with no filter binds its cursor as before, so one issued by the build before
    this one goes on."""
    scope = legal_holds._get_scope(ORG, NS, 7, False, None)
    assert scope == ("knowledge.legal_hold.get", ORG, NS, "7")


def test_list_and_get_count_the_deletions_waiting_on_each_hold(deferrals: HoldsWorld) -> None:
    deferrals.defer("u9", "", "retention")  # by address only
    deferrals.seed(9, ("document", "u2"), ("document", "u9"))
    holds = {h.hold_id: h.deferred_deletions for h in _list().holds}
    # H-7 by its source; H-9 by its document targets, u2's record counted under both.
    assert holds["H-7"] == {"retention": 1, "source_retired": 1}
    assert holds["H-9"] == {"retention": 1, "source_retired": 1}
    assert _get().hold.deferred_deletions == holds["H-7"]


def test_a_released_hold_counts_nothing_waiting(deferrals: HoldsWorld) -> None:
    deferrals.seed(7, ("source", "a"), state="released", version=2)
    assert _get().hold.deferred_deletions == {}


def test_unread_waiting_counts_leave_the_field_out(
    deferrals: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> Any:
        raise ConnectionError("clickhouse is down")

    monkeypatch.setattr(legal_holds.store, "deferred_counts", down)
    (hold, *_) = _list().holds
    assert hold.deferred_deletions is None


# ---- a document named by a link ----

DRIVE_LINK = "https://drive.google.com/file/d/1AbC/view?usp=sharing"
PERMALINK = "https://acme.slack.com/archives/C0123ABCD/p1701234567123456"
THREAD = "slack://T0123ABCD/C0123ABCD/1701234567.123456"


@pytest.fixture
def links(monkeypatch: pytest.MonkeyPatch, corpus: HoldsWorld) -> list[list[str]]:
    """`sources.document_addresses_in` resolving the Drive link to the stored contract and
    the Slack permalink to its thread; each call's values recorded."""
    from server.knowledge.app import sources

    corpus.doc(THREAD, title="design thread")
    known = {DRIVE_LINK: "docs://contract.pdf", PERMALINK: THREAD}
    calls: list[list[str]] = []

    async def resolve(org: str, ns: str, values: list[str], **_: Any) -> dict[str, str | None]:
        assert (org, ns) == (ORG, NS)
        calls.append(list(values))
        return {v: known.get(v) for v in values}

    monkeypatch.setattr(sources, "document_addresses_in", resolve)
    return calls


def test_a_linked_document_is_stored_and_answered_by_its_address(
    corpus: HoldsWorld, placing: None, links: list[list[str]]
) -> None:
    """Fails when the link itself is stored or hashed as the target: a hold over a link
    keeps nothing, and the release leg's keys would name no document."""
    out = place(_doc(DRIVE_LINK), _doc("docs://contract.pdf"), _doc(PERMALINK))
    assert corpus.writes[0]["targets"] == [
        ("document", "docs://contract.pdf", ""),
        ("document", THREAD, ""),
    ]
    assert [t.value for t in out.hold.targets] == ["docs://contract.pdf", THREAD]
    assert links == [[DRIVE_LINK, PERMALINK]]  # one call, only for the values not stored
    stored = Target("document", "docs://contract.pdf")
    assert target_key(stored) in {target_key(Target(t.kind, t.value)) for t in out.hold.targets}


def test_stored_addresses_resolve_nothing(corpus: HoldsWorld, links: list[list[str]]) -> None:
    place(_doc("docs://contract.pdf"), _src("a"), dry_run=True)
    assert links == []


def test_a_link_that_names_no_document_is_refused_with_the_link(
    corpus: HoldsWorld, links: list[list[str]]
) -> None:
    nothing = "https://docs.google.com/document/d/9ZzZ/edit"
    with pytest.raises(BadConfigError) as e:
        place(_doc(nothing), _doc(DRIVE_LINK), dry_run=True)
    assert e.value.extra["reason"] == "unknown_document"
    assert e.value.extra["missing"] == [nothing]


def test_update_adds_and_removes_a_document_by_its_link(
    corpus: HoldsWorld, placing: None, links: list[list[str]]
) -> None:
    """Fails when a link to a document the hold names becomes a second target, or a
    removal by link is refused as no target of the hold."""
    corpus.seed(7, ("source", "a"), ("document", "docs://contract.pdf"))
    out = update(add_targets=[_doc(DRIVE_LINK), _doc(PERMALINK)])
    assert [t.value for t in out.hold.targets] == ["a", "docs://contract.pdf", THREAD]
    out = update(remove_targets=[_doc(DRIVE_LINK)])
    assert [t.value for t in out.hold.targets] == ["a", THREAD]


def test_get_if_removed_takes_a_link_to_a_target(
    corpus: HoldsWorld, links: list[list[str]]
) -> None:
    corpus.seed(7, ("source", "b"), ("document", "docs://contract.pdf"))
    out = _get(if_removed=[_doc(DRIVE_LINK)])
    assert [d.source_uri for d in out.documents] == ["docs://contract.pdf"]
    assert links == [[DRIVE_LINK]]
    # A target the hold names as given is never resolved.
    _get(if_removed=[_doc("docs://contract.pdf")])
    assert links == [[DRIVE_LINK]]


# ---- a document the caller's labels hide ----

# A removal entry of another namespace, which a scope that does not hold it leaves out once
# it lapsed (`label_scope.removals_admit`).
LAPSED = "elsewhere#0:dropped"
TEAM = "T0123ABCD"
# Before a world fakes them.
DOCUMENT_ADDRESSES_IN = sources_app.document_addresses_in
JUDGED_DOCUMENT_ADDRESSES = sources_app.judged_document_addresses


@dataclasses.dataclass(frozen=True)
class _Named:
    """A document target as an admin types it, every address it may name a document by
    (`source_links.document_addresses` in `TEAM`), the one a copy the admin's labels hide
    is stored at in one world, and the one a copy they read is stored at in both."""

    value: str
    hidden: str
    readable: str | None = None

    @property
    def forms(self) -> list[str]:
        return source_links.document_addresses(self.value, slack_team_ids=[TEAM])


# A plain address; a Drive link whose typed form holds the copy hidden and whose other form
# holds one the admin reads; a Slack reply's link whose thread holds the copy hidden and
# whose channel-day holds one the admin reads.
_TYPED = _Named("docs://payroll.pdf", hidden="docs://payroll.pdf")
_DRIVE = _Named(
    "https://drive.google.com/file/d/9PaYrOlL/view",
    hidden="https://drive.google.com/file/d/9PaYrOlL/view",
    readable="https://drive.google.com/file/d/9PaYrOlL/edit",
)
_REPLY = "https://acme.slack.com/archives/C0123ABCD/p1701234599000200?thread_ts=1701234567.123456"
_THREAD = _Named(
    _REPLY,
    hidden="slack://T0123ABCD/C0123ABCD/1701234567.123456",
    readable="slack://T0123ABCD/C0123ABCD/day/2023-11-29",
)
_NAMED = pytest.mark.parametrize(
    "named", [_TYPED, _DRIVE, _THREAD], ids=["typed", "other_form", "thread"]
)


def _hidden_heads(monkeypatch: pytest.MonkeyPatch, w: HoldsWorld, *, hiding: bool) -> None:
    """The reads hold ops take, each noted as a statement: the document heads and their
    label rows from `w`'s documents, read by the real address resolution; `TEAM` as the
    namespace's one Slack workspace; the sources' controls and states, none held, and no
    deferred removal or mirror. With `hiding`, every request's label scope of `NS` leaves
    out a row that carries `LAPSED`."""
    from server.knowledge.app import source_governance as governance

    def nothing(name: str, empty: Any) -> Any:
        async def read(*_: Any, **__: Any) -> Any:
            w.statements.append(name)
            return type(empty)()

        return read

    for module, name, empty in (
        (governance.mirrors_store, "mirrors_of", {}),
        (governance.holds_store, "deferred_at", []),
        (governance.gov_store, "deferred_rule_removals", {}),
        (governance.gov_store, "read_states_across", {}),
        (governance.store_controls, "read_controls_across", {}),
    ):
        monkeypatch.setattr(module, name, nothing(name, empty))

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={NS: (LAPSED,)} if hiding else {})

    async def labelled(org: str) -> bool:  # an org whose rows a label can hide from a reader
        return hiding

    async def heads(org: str, ns: str, keys: Any) -> dict[str, Any]:
        w.statements.append("head_facts")
        docs = w.docs.get((ORG, ns), {})
        return {
            k: document_state.HeadFacts(1, d.deleted, None, "-", "", 1, {}, tuple(d.tags))
            for k in sorted(keys)
            if (d := docs.get(k)) is not None
        }

    async def newest(org: str, ns: str, uris: list[str], *_: Any, **__: Any) -> Any:
        w.statements.append("label_rows")
        docs = w.docs.get((ORG, ns), {})
        return {
            u: {
                "source_uri": u,
                "version": 1,
                "superseded_at": None,
                "reach_removed": d.reach_removed,
            }
            for u in uris
            if (d := docs.get(u)) is not None
        }

    async def teams(org: str, ns: str) -> tuple[str, ...]:
        w.statements.append("slack_team_ids")
        return (TEAM,)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    monkeypatch.setattr(document_state, "head_facts", heads)
    monkeypatch.setattr(documents_repo, "_newest", newest)
    monkeypatch.setattr(sources_app, "document_addresses_in", DOCUMENT_ADDRESSES_IN)
    monkeypatch.setattr(sources_app, "judged_document_addresses", JUDGED_DOCUMENT_ADDRESSES)
    monkeypatch.setattr(sources_app, "slack_team_ids", teams)
    monkeypatch.setattr(legal_holds, "naive_utc_now_ms", lambda: PLACED)


def _told(w: HoldsWorld, call: Callable[[], Any]) -> tuple[Any, ...]:
    """What a hold op tells its caller, from the holds `w` holds now: its answer, or its
    refusal's status and detail; whether it held its store figures back; the statements it
    sent; and the targets it wrote. The holds are as they were before, after."""
    rows, sent = list(w.rows), len(w.statements)

    async def bound() -> tuple[Any, ...]:
        with request_work.bind(request_work.RequestWork()):
            try:
                told: tuple[Any, ...] = ((await call()).model_dump(mode="json"),)
            except LoomServerError as e:
                told = (e.status_code, e.to_detail())
            return (*told, request_work.store_parts_withheld())

    try:
        return (
            *asyncio.run(bound()),
            w.statements[sent:],
            [r["targets"] for r in w.rows[len(rows) :]],
        )
    finally:
        w.rows[:] = rows


def _in_both(
    w: HoldsWorld, named: _Named, calls: Callable[[], list[Callable[[], Any]]]
) -> list[tuple[Any, ...]]:
    """What each of `calls` tells its caller (`_told`) with nothing stored at
    `named.hidden`, checked to be what it tells with a copy there the caller's labels
    hide; a copy the caller reads at `named.readable` in both."""
    if named.readable:
        w.doc(named.readable, "c", title="Readable")
    empty = [_told(w, call) for call in calls()]
    w.doc(named.hidden, "a", title="Hidden", reach_removed=[LAPSED])
    assert [_told(w, call) for call in calls()] == empty
    return empty


def _change(hold_id: str, **kw: Any) -> Callable[[], Any]:
    body = KnowledgeLegalHoldUpdateInput(org=ORG, namespace=NS, hold_id=hold_id, **kw)
    return lambda: legal_holds.handle_knowledge_legal_hold_update(body)


def _confirmed(hold_id: str, **kw: Any) -> Callable[[], Any]:
    """An update (or with no `kw`, the release) of `hold_id` sent with the confirm and the
    hash its dry run answers: a caller whose counts are withheld confirms every removal."""

    async def call() -> Any:
        if not kw:
            body = KnowledgeLegalHoldReleaseInput(org=ORG, namespace=NS, hold_id=hold_id)
            dry = await legal_holds.handle_knowledge_legal_hold_release(
                body.model_copy(update={"dry_run": True})
            )
            sent = {"confirm": hold_id, "preview_sha256": dry.would_run.preview_sha256}
            return await legal_holds.handle_knowledge_legal_hold_release(
                body.model_copy(update=sent)
            )
        dry = await _change(hold_id, **kw, dry_run=True)()
        sent = {"confirm": hold_id, "preview_sha256": dry.would_run.preview_sha256}
        return await _change(hold_id, **kw, **sent)()

    return call


def _get_of(hold_id: str, **kw: Any) -> Callable[[], Any]:
    body = KnowledgeLegalHoldGetInput(org=ORG, namespace=NS, hold_id=hold_id, **kw)
    return lambda: legal_holds.handle_knowledge_legal_hold_get(body)


def _hold_calls(value: str) -> Callable[[], list[Callable[[], Any]]]:
    """A placement of `value`, dry and written; an update that adds it to H-7, dry and
    written; one that removes it from H-8, which names it, and from H-9, which names only
    its other forms, dry and written; and the release of H-8."""

    def place_doc(dry_run: bool) -> Callable[[], Any]:
        body = KnowledgeLegalHoldPlaceInput(
            org=ORG, namespace=NS, reason="Matter 2026-14", targets=[_doc(value)], dry_run=dry_run
        )
        return lambda: legal_holds.handle_knowledge_legal_hold_place(body)

    return lambda: [
        place_doc(True),
        place_doc(False),
        _change("H-7", add_targets=[_doc(value)], dry_run=True),
        _change("H-7", add_targets=[_doc(value)]),
        _change("H-8", remove_targets=[_doc(value)], dry_run=True),
        _confirmed("H-8", remove_targets=[_doc(value)]),
        _change("H-9", remove_targets=[_doc(value)], dry_run=True),
        _confirmed("H-9", remove_targets=[_doc(value)]),
        _confirmed("H-8"),
    ]


def _seeded(w: HoldsWorld, named: _Named) -> None:
    """H-7 over source b; H-8 over source b and every form of `named`, as an admin whose
    labels hide a row of the namespace places it; H-9 over source b and those forms but
    the value as typed."""
    w.seed(7, ("source", "b"))
    w.seed(8, ("source", "b"), *(("document", a) for a in named.forms))
    w.seed(9, ("source", "b"), *(("document", a) for a in named.forms[1:]))


@_NAMED
def test_a_copy_the_caller_s_labels_hide_is_held_and_answers_as_an_empty_address(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch, named: _Named
) -> None:
    """Fails when, to an admin whose labels hide a row of the namespace, a document target
    is held otherwise than as every address it may name a document by, so a copy stored
    at one of them that the admin's labels hide (a removal entry the admin does not hold)
    is not held; or when a placement, an update or a release of it answers otherwise than
    with nothing stored at that address: a refusal in one and not the other, another
    stored target, title, coverage or conflicts, other statements, or store figures held
    back in one and not the other."""
    _hidden_heads(monkeypatch, corpus, hiding=True)
    _seeded(corpus, named)
    told = _in_both(corpus, named, _hold_calls(named.value))
    assert named.forms[0] == named.value and named.hidden in named.forms
    assert named.readable is None or named.readable in named.forms
    *added, dry_removal, removal, dry_other, other, released = told
    for answer, withheld, _sent, _written in added:
        held = {
            t["value"]: t["title"] for t in answer["hold"]["targets"] if t["kind"] == "document"
        }
        assert (list(held), withheld, answer["hold"]["counts_withheld"]) == (
            named.forms,
            True,
            True,
        )
        assert held[named.hidden] is None  # its title is an empty address's
        if named.readable:
            assert held[named.readable] == "Readable"
    forms = [("document", a, "") for a in named.forms]
    assert [written for *_, written in added] == [
        [],
        [forms],
        [],
        [[("source", "b", "id-b"), *forms]],
    ]
    # The value as typed is that target alone; another value is each of its forms.
    rest = forms[1:]
    for answer, withheld, _sent, _written in (dry_removal, removal):
        assert [t["value"] for t in answer["hold"]["targets"]] == ["b", *named.forms[1:]]
        assert withheld
    assert (dry_removal[-1], removal[-1]) == ([], [[("source", "b", "id-b"), *rest]])
    if not rest:  # H-9 names no document
        for refused in (dry_other, other):
            assert (refused[0], refused[1]["reason"], refused[-1]) == (422, "unknown_target", [])
    else:
        for answer, withheld, _sent, _written in (dry_other, other):
            assert ([t["value"] for t in answer["hold"]["targets"]], withheld) == (["b"], True)
        assert (dry_other[-1], other[-1]) == ([], [[("source", "b", "id-b")]])
    answer, withheld, _sent, written = released
    assert (answer["released"], answer["hold"]["state"], withheld, len(written)) == (
        True,
        "released",
        True,
        1,
    )


@_NAMED
def test_get_and_list_read_a_hidden_copy_s_link_and_conflicts_as_an_empty_address(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch, named: _Named
) -> None:
    """Fails when, to an admin whose labels hide a row of the namespace, get's `if_removed`
    naming a document target resolves otherwise than with nothing stored at the address a
    copy the admin's labels hide is stored at (another set of targets let go, a refusal in
    one and not the other), or when get's or list's `conflicts`, statements or held-back
    store figures depend on that copy. Get's page of documents is stubbed: here it only
    records the targets `if_removed` lets go."""
    _hidden_heads(monkeypatch, corpus, hiding=True)
    _seeded(corpus, named)
    gone: list[Any] = []

    async def documents_page(*_: Any, **kw: Any) -> list[Any]:
        gone.append(kw["gone"])
        return []

    monkeypatch.setattr(legal_holds.store, "documents_page", documents_page)

    def calls() -> list[Callable[[], Any]]:
        body = KnowledgeLegalHoldListInput(org=ORG, namespace=NS)
        return [
            _get_of("H-8"),
            _get_of("H-8", if_removed=[_doc(named.value)]),
            _get_of("H-9", if_removed=[_doc(named.value)]),
            _get_of("H-8", if_removed=[_doc("docs://elsewhere.pdf")]),
            lambda: _listed(body),
        ]

    async def _listed(body: KnowledgeLegalHoldListInput) -> Any:
        return await legal_holds.handle_knowledge_legal_hold_list(body)

    def conflicts(told: tuple[Any, ...]) -> tuple[Any, ...]:
        answer, *rest = told
        if not isinstance(answer, dict):
            return told
        holds = answer["holds"] if "holds" in answer else [answer["hold"]]
        return ([h["conflicts"] for h in holds], *rest)

    def both() -> list[tuple[Any, ...]]:
        empty = [conflicts(_told(corpus, call)) for call in calls()]
        sent, gone[:] = list(gone), []
        corpus.doc(named.hidden, "a", title="Hidden", reach_removed=[LAPSED])
        assert [conflicts(_told(corpus, call)) for call in calls()] == empty
        assert gone == sent
        return empty

    if named.readable:
        corpus.doc(named.readable, "c", title="Readable")
    told = both()
    # H-8 names the value: that target alone. H-9 does not: each of its forms H-9 names.
    keys = [[target_key(Target("document", named.value))]]
    if rest := named.forms[1:]:
        keys.append(sorted(target_key(Target("document", a)) for a in rest))
    assert gone == keys
    plain, removing, other, refused, listed = told
    assert (refused[0], refused[1]["reason"]) == (422, "unknown_target")
    assert all(withheld for _, withheld, *_ in (plain, removing, listed))
    if rest:
        assert other[1]  # its store figures held back
    else:  # H-9 names no document
        assert (other[0], other[1]["reason"]) == (422, "unknown_target")


@pytest.mark.parametrize("op", ["place", "update", "release"])
def test_a_label_scope_that_cannot_load_refuses_before_any_write(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch, op: str
) -> None:
    """Fails when a placement, an update or a release whose label scope cannot be read
    writes a hold, or fails otherwise with a copy stored at its document target than
    without one."""
    _hidden_heads(monkeypatch, corpus, hiding=True)
    _seeded(corpus, _TYPED)

    async def unreadable(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        raise RuntimeError("the grants could not be read")

    monkeypatch.setattr(label_scope, "_loader", unreadable)
    value = _TYPED.value

    def fails() -> tuple[str, str, int]:
        rows = len(corpus.rows)
        with pytest.raises(RuntimeError) as e:
            if op == "place":
                place(_doc(value))
            elif op == "update":
                update("H-7", add_targets=[_doc(value)])
            else:
                release("H-8")
        return (type(e.value).__name__, str(e.value), len(corpus.rows) - rows)

    empty = fails()
    corpus.doc(_TYPED.hidden, "a", title="Hidden", reach_removed=[LAPSED])
    assert fails() == empty == ("RuntimeError", "the grants could not be read", 0)


def test_a_whole_reader_is_refused_an_empty_address_and_holds_a_link_as_its_address(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin whose labels hide no row of the namespace may place a hold on an
    address that holds nothing, which is a mistyped one, is not told what a document target
    it reads covers, or has a link held as more than the one address it resolves to."""
    _hidden_heads(monkeypatch, corpus, hiding=False)
    with pytest.raises(BadConfigError) as e:
        place(_doc(_TYPED.value), dry_run=True)
    assert e.value.extra["reason"] == "unknown_document"
    corpus.doc(_TYPED.hidden, "a", title="Payroll", reach_removed=[LAPSED])
    out = place(_doc(_TYPED.value), dry_run=True)
    assert [(t.value, t.title) for t in out.hold.targets] == [(_TYPED.value, "Payroll")]
    assert [c.documents for c in out.hold.coverage] == [1]
    corpus.doc(_THREAD.hidden, "a", title="Thread", reach_removed=[LAPSED])
    corpus.doc(_THREAD.readable, "c", title="Readable")
    out = place(_doc(_THREAD.value), dry_run=True)
    assert [(t.value, t.title) for t in out.hold.targets] == [(_THREAD.hidden, "Thread")]


SHADOW = naming.shadow_of(NS)
# The label set a labelled write moved a document into the derived shadow under, a set of
# that shadow the admin reads, and one no admin here reads, so each is judged.
MOVED_SET, READ_SET, UNREAD_SET = 7, 3, 9
# The kept entry of another person, whose kept version of a document the admin does not read.
KEPT = label_scope.kept_entry("someone@acme.test")


def _moved_heads(
    monkeypatch: pytest.MonkeyPatch,
    w: HoldsWorld,
    *,
    sets: tuple[int, ...] = (READ_SET,),
    kept: Collection[str] = (),
    scope: Callable[[LabelScope], LabelScope] = lambda s: s,
) -> None:
    """`_hidden_heads` for an admin whose labels hide no row of the namespace itself and who
    reads the shadow sets `sets` of the three the process loaded, in an org that may hold a
    labelled row; `scope` changes the scope the loader answers. The label rows are read
    under either name from `w`'s documents, each read noted with its name: a shadow's under
    `MOVED_SET`, another person's kept version at an address in `kept`; a deleted head is a
    day old, in its restore window."""
    _hidden_heads(monkeypatch, w, hiding=False)
    deleted_at = naive_utc_now() - timedelta(days=1)

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        loaded = {SHADOW: frozenset({READ_SET, MOVED_SET, UNREAD_SET})}
        return scope(LabelScope(targets=targets, shadows={SHADOW: sets}, loaded=loaded))

    async def labelled(org: str) -> bool:
        return True

    async def heads(org: str, ns: str, keys: Any) -> dict[str, Any]:
        w.statements.append("head_facts")
        docs = w.docs.get((ORG, ns), {})
        return {
            k: document_state.HeadFacts(
                1, d.deleted, deleted_at if d.deleted else None, "-", "", 1, {}, tuple(d.tags)
            )
            for k in sorted(keys)
            if (d := docs.get(k)) is not None
        }

    def entries(ns: str, uri: str) -> list[str]:
        if not naming.is_shadow(ns):
            return []
        return [KEPT] if uri in kept else ["elsewhere"]

    async def newest(org: str, ns: str, uris: list[str], *_: Any, **__: Any) -> Any:
        w.statements.append(f"label_rows {ns}")
        shadow = naming.is_shadow(ns)
        return {
            u: {
                "source_uri": u,
                "version": 2 if shadow else 1,
                "superseded_at": deleted_at if d.deleted else None,
                "reach_removed": d.reach_removed,
                "label_set_id": MOVED_SET if shadow else 0,
                "input_namespaces": entries(ns, u),
            }
            for u in uris
            if (d := w.docs.get((ORG, ns), {}).get(u)) is not None
        }

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(label_scope, "_labels_possible", labelled)
    monkeypatch.setattr(document_state, "head_facts", heads)
    monkeypatch.setattr(documents_repo, "_newest", newest)
    monkeypatch.setattr(auth_context, "current_auth", lambda: SimpleNamespace(org=ORG))


def _move(w: HoldsWorld, uri: str) -> None:
    """A labelled write over the namespace's document at `uri`: stored in the derived shadow
    under `MOVED_SET`, its tombstone left under the namespace with no label."""
    w.doc(uri, "a", title="Moved", deleted=True)
    w.doc(uri, "a", title="Moved", ns=SHADOW)


def _in_two_worlds(
    w: HoldsWorld,
    monkeypatch: pytest.MonkeyPatch,
    named: _Named,
    second: Callable[[], None],
) -> list[tuple[Any, ...]]:
    """What each hold op on `named` tells its caller (`_told`): the calls of
    `_hold_calls`, a get of H-8, a get of H-9 with `if_removed` and the list, over the
    holds `_seeded` stores and a copy the admin reads at `named.readable`. Checked to be
    the same once `second` has changed the world; get's page of documents is stubbed, and
    only records the targets `if_removed` lets go and whether its statement judges a
    deleted head by the shadow's rows, checked the same too."""
    _seeded(w, named)
    gone: list[Any] = []

    async def documents_page(*_: Any, **kw: Any) -> list[Any]:
        gone.append((kw["gone"], kw.get("deleted_heads")))
        return []

    monkeypatch.setattr(legal_holds.store, "documents_page", documents_page)
    if named.readable:
        w.doc(named.readable, "c", title="Readable")

    def calls() -> list[Callable[[], Any]]:
        return [
            *_hold_calls(named.value)(),
            _get_of("H-8"),
            _get_of("H-9", if_removed=[_doc(named.value)]),
            lambda: legal_holds.handle_knowledge_legal_hold_list(
                KnowledgeLegalHoldListInput(org=ORG, namespace=NS)
            ),
        ]

    first = [_told(w, call) for call in calls()]
    sent = list(gone)
    gone.clear()
    second()
    assert [_told(w, call) for call in calls()] == first
    assert gone == sent
    assert all(judged for _, judged in sent)  # each page judges a deleted head
    assert all(told[-3] for told in first)  # store figures held back in every call
    return first


@_NAMED
def test_a_target_a_labelled_write_moved_into_the_shadow_answers_as_an_empty_address(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch, named: _Named
) -> None:
    """Fails when, to an admin whose labels hide no row of the namespace itself but who
    does not read the label set a labelled write moved a document into the derived shadow
    under, a hold op answers otherwise than with nothing stored at that document's address:
    the tombstone the move left under the namespace carries no label, and judged alone it
    holds a document, so a placement or an added target was held at the address instead of
    refused or taken at the link's next form, a removal of a link resolved to it, and a
    hold naming it titled it. Compared across the two worlds: the answer or the refusal,
    the targets written, the statements sent and the store figures held back. The
    addresses are resolved by the real `document_addresses_in` and judged by the real
    `documents.label_hidden`, over faked keyed reads."""
    _moved_heads(monkeypatch, corpus)
    empty = _in_two_worlds(corpus, monkeypatch, named, lambda: _move(corpus, named.hidden))
    placed = empty[0]
    if named.readable is None:
        assert (placed[0], placed[1]["reason"]) == (422, "unknown_document")
    else:
        assert [t["value"] for t in placed[0]["hold"]["targets"]] == [named.readable]
    held = {t["value"]: t["title"] for t in empty[-3][0]["hold"]["targets"]}
    assert held[named.hidden] is None  # H-8 names it: an empty address's title
    listed = {h["hold_id"]: h["targets"] for h in empty[-1][0]["holds"]}
    assert {t["value"]: t["title"] for t in listed["H-8"]}[named.hidden] is None


@_NAMED
def test_another_person_s_kept_version_leaves_a_deleted_target_held(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch, named: _Named
) -> None:
    """Fails when a shared document deleted beside another person's kept version of it,
    which the admin does not read, answers a hold op otherwise than the same document
    deleted with no kept version: a kept version the admin is not served decides nothing,
    as a restore judges it, so the deleted document is still held and titled at its
    address, and no answer tells whether someone kept a version."""
    kept: set[str] = set()
    _moved_heads(monkeypatch, corpus, kept=kept)
    corpus.doc(named.hidden, "a", title="Deleted", deleted=True)

    def keep() -> None:
        corpus.doc(named.hidden, "a", title="Kept", ns=SHADOW)
        kept.add(named.hidden)

    alone = _in_two_worlds(corpus, monkeypatch, named, keep)
    placed = alone[0][0]["hold"]["targets"]
    assert [(t["value"], t["title"]) for t in placed] == [(named.hidden, "Deleted")]


def test_a_reader_of_the_moved_set_is_held_the_tombstone_and_a_plain_org_sends_no_label_read(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin who reads the set a labelled write moved a document under, but
    not every set of the shadow, so their hold ops judge the address, is refused a hold at
    it or is not told its title, or when an admin in an org that may hold no labelled row
    sends a label read to take a document target."""
    _moved_heads(monkeypatch, corpus, sets=(READ_SET, MOVED_SET))
    _move(corpus, _TYPED.hidden)
    out = place(_doc(_TYPED.value), dry_run=True)
    assert [(t.value, t.title) for t in out.hold.targets] == [(_TYPED.value, "Moved")]
    assert f"label_rows {SHADOW}" in corpus.statements
    _hidden_heads(monkeypatch, corpus, hiding=False)
    corpus.statements.clear()
    place(_doc(_TYPED.value), dry_run=True)
    assert not [s for s in corpus.statements if s.startswith("label_rows")]


# How the loader's scope of each reader differs from that of an admin who reads only
# `READ_SET` of the shadow, and the shadow sets that admin reads.
_MOVED_READERS: dict[str, tuple[tuple[int, ...], Callable[[LabelScope], LabelScope]]] = {
    "reads the set": ((READ_SET, MOVED_SET), lambda s: s),
    # The label sets, or a grant one names, could not be read.
    "sets unread": (
        (READ_SET, MOVED_SET),
        lambda s: dataclasses.replace(s, shadows={}, shadows_unread=True),
    ),
    # Past its bound, under the Postgres memory authority: the term binds the ids read.
    "capped shadow": ((READ_SET,), lambda s: dataclasses.replace(s, capped=frozenset({SHADOW}))),
    # The moved set carries items, and was refused unchecked while an item check failed,
    # or left out past the bound on what the request checks.
    "items unchecked": ((READ_SET,), lambda s: dataclasses.replace(s, items_unchecked=True)),
    "items past bound": ((READ_SET,), lambda s: dataclasses.replace(s, items_past_bound=True)),
    # Auth off: the plain scope reads no shadow set.
    "no caller": ((READ_SET,), lambda s: LabelScope(targets=s.targets)),
}


@pytest.mark.parametrize("reader", sorted(_MOVED_READERS))
def test_a_moved_target_stays_held_for_a_reader_of_its_set_and_a_scope_that_cannot_tell(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    """Fails when a document a labelled write moved into the derived shadow is held less
    than before the label judgement: for an admin who reads its set, judged, as they read
    not every set of the shadow; for a scope that cannot tell which rows of the shadow its
    caller reads (its label sets unread, a set that carries items unchecked or past the
    bound, or a capped shadow whose term binds only the ids the loader read); or for a
    request with no caller, which has no reader to hide a row from. Its address placed, a
    link to it placed and a link to it removed each take the moved address, where judged
    under such a scope the address is refused, the link holds its channel-day instead and
    the removal lets the channel-day go: a hold errs toward holding more. The reader of
    the set, judged, and the request with no caller, as one with nothing to hide, are told
    the tombstone's title and have the link held as that one address; a scope that cannot
    tell is told no title it cannot judge."""
    sets, scope = _MOVED_READERS[reader]
    _moved_heads(monkeypatch, corpus, sets=sets, scope=scope)
    if reader == "no caller":
        monkeypatch.setattr(auth_context, "current_auth", lambda: None)
    _move(corpus, _TYPED.hidden)
    _move(corpus, _THREAD.hidden)
    assert _THREAD.readable is not None
    corpus.doc(_THREAD.readable, "c", title="Readable")
    _seeded(corpus, _THREAD)
    corpus.statements.clear()
    title = "Moved" if reader in ("reads the set", "no caller") else None
    placed = place(_doc(_TYPED.value), dry_run=True)
    assert (_TYPED.hidden, title) in {(t.value, t.title) for t in placed.hold.targets}
    linked = place(_doc(_THREAD.value), dry_run=True)
    assert (_THREAD.hidden, title) in {(t.value, t.title) for t in linked.hold.targets}
    if title is not None:
        assert [t.value for t in linked.hold.targets] == [_THREAD.hidden]
    with request_work.bind(request_work.RequestWork()):
        asyncio.run(_confirmed("H-9", remove_targets=[_doc(_THREAD.value)])())
    assert ("document", _THREAD.hidden) not in {(k, v) for k, v, _ in corpus.head(9, NS)["targets"]}
    label_reads = [s for s in corpus.statements if s.startswith("label_rows")]
    assert bool(label_reads) == (reader != "no caller")


class _AnswerReads:
    """The document store as a hold's answer reads it (`legal_holds.documents_store`), its
    label read of the targets failing while `failing`; the reads that take a document
    value go through `sources` and are not touched."""

    def __init__(self) -> None:
        self.failing = True

    def __getattr__(self, name: str) -> Any:
        return getattr(documents_repo, name)

    async def label_hidden(self, *a: Any, **kw: Any) -> set[str]:
        if self.failing:
            raise RuntimeError("the label rows could not be read")
        return await documents_repo.label_hidden(*a, **kw)


async def test_a_failed_answer_label_read_refuses_a_read_and_degrades_a_stored_change(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hold answer's label read of its document targets, failing alone, does
    not refuse a dry run, a get or a list, which store nothing; or when it refuses a
    placement, an update or a release that stored its change, so a retry places a second
    hold; or when such an answer gives a document target any title but `null`, which says
    nothing of what is stored, or `degraded` does not name `hold_titles_unread`."""
    _moved_heads(monkeypatch, corpus)
    corpus.doc(_TYPED.hidden, "a", title="Payroll")
    corpus.seed(7, ("source", "b"), ("document", _TYPED.hidden))
    reads = _AnswerReads()
    monkeypatch.setattr(legal_holds, "documents_store", reads)
    body = KnowledgeLegalHoldPlaceInput(
        org=ORG, namespace=NS, reason="Matter 2026-14", targets=[_doc(_TYPED.value)]
    )
    refused = [
        lambda: legal_holds.handle_knowledge_legal_hold_place(
            body.model_copy(update={"dry_run": True})
        ),
        lambda: legal_holds.handle_knowledge_legal_hold_get(
            KnowledgeLegalHoldGetInput(org=ORG, namespace=NS, hold_id="H-7")
        ),
        lambda: legal_holds.handle_knowledge_legal_hold_list(
            KnowledgeLegalHoldListInput(org=ORG, namespace=NS)
        ),
    ]
    for call in refused:
        with pytest.raises(RuntimeError, match="the label rows could not be read"):
            await call()
    assert corpus.writes == []

    def untitled(out: Any) -> bool:
        noted = any("hold_titles_unread" in note for note in degradations.current())
        return noted and [t.title for t in out.hold.targets if t.kind == "document"] == [None]

    degradations.begin()
    assert untitled(await legal_holds.handle_knowledge_legal_hold_place(body))
    degradations.begin()
    assert untitled(
        await legal_holds.handle_knowledge_legal_hold_update(
            KnowledgeLegalHoldUpdateInput(org=ORG, namespace=NS, hold_id="H-7", reason="M-15")
        )
    )
    release = KnowledgeLegalHoldReleaseInput(org=ORG, namespace=NS, hold_id="H-7")
    reads.failing = False  # the dry run's answer is read; the release's fails
    dry = await legal_holds.handle_knowledge_legal_hold_release(
        release.model_copy(update={"dry_run": True})
    )
    reads.failing = True
    degradations.begin()
    confirmed = {"confirm": "H-7", "preview_sha256": dry.would_run.preview_sha256}
    released = await legal_holds.handle_knowledge_legal_hold_release(
        release.model_copy(update=confirmed)
    )
    assert released.released and untitled(released)
    assert [w["hold_no"] for w in corpus.writes] == [8, 7, 7]


async def test_an_answer_judges_its_namespaces_titles_side_by_side(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an answer whose holds name documents in several judged namespaces, as a
    list page does, reads their labels one namespace after another, or more than
    `_LABEL_READS_AT_ONCE` of them at once; when it reads a namespace whose rows the
    caller reads whole; or when an address a read hides is not hidden in its namespace."""
    judged = [f"team-{i:02}" for i in range(legal_holds._LABEL_READS_AT_ONCE + 3)]
    counted = legal_holds._Counted(
        LabelScope(targets=(*judged, "whole")), whole=frozenset({"whole"}), waits=None
    )
    running, peak, read = 0, 0, []

    async def label_hidden(
        org: str, namespace: str, uris: list[str], *, scope: LabelScope, deleted_heads: bool
    ) -> set[str]:
        nonlocal running, peak
        assert scope is counted.scope and deleted_heads
        running += 1
        peak = max(peak, running)
        for _ in range(3):
            await asyncio.sleep(0)
        running -= 1
        read.append(namespace)
        return {u for u in uris if u.endswith("/moved")}

    monkeypatch.setattr(documents_repo, "label_hidden", label_hidden)

    def hold(namespace: str, no: int) -> Hold:
        targets = (Target("document", "docs://moved"), Target("document", "docs://kept"))
        return Hold(
            ORG,
            namespace,
            no,
            "active",
            "M",
            targets,
            ADMIN,
            PLACED,
            ADMIN,
            PLACED,
            "",
            None,
            None,
            1,
        )

    holds = [hold(ns, n) for n, ns in enumerate([*judged, "whole"], start=1)]
    hidden = await legal_holds._hidden_targets(ORG, holds, counted)
    assert hidden == {(ns, "docs://moved") for ns in judged}
    assert sorted(read) == judged
    assert peak == legal_holds._LABEL_READS_AT_ONCE


# A top-level message in the reply's channel and day, stored in that channel-day alone.
_MESSAGE = _Named(
    "https://acme.slack.com/archives/C0123ABCD/p1701234600000300",
    hidden="slack://T0123ABCD/C0123ABCD/1701234600.000300",
    readable=_THREAD.readable,
)


def _hold_after(
    w: HoldsWorld, monkeypatch: pytest.MonkeyPatch, *, hiding: bool, **change: Any
) -> tuple[Any, ...]:
    """The targets H-8 answers, and those its write stores, after an update of it by an
    admin whose labels hide a row of the namespace (`hiding`) or none, confirmed with its
    dry run's hash; or the update's refusal, as its status and reason."""
    _hidden_heads(monkeypatch, w, hiding=hiding)
    answer, *told = _told(w, _confirmed("H-8", **change))
    if not isinstance(answer, dict):
        return answer, told[0]["reason"]
    return [(t["kind"], t["value"]) for t in answer["hold"]["targets"]], told[-1]


def test_removing_a_named_link_keeps_the_forms_another_link_needs(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when removing a document target the hold names as given takes the other
    forms of its value too, for an admin whose labels hide a row of the namespace: the
    channel-day a second link of the hold is stored in stops being held, or the update
    answers otherwise than to an admin whose labels hide no row."""
    both = list(dict.fromkeys(_THREAD.forms + _MESSAGE.forms))  # the channel-day once
    corpus.seed(8, ("source", "b"), *(("document", a) for a in both))
    narrowed = _hold_after(corpus, monkeypatch, hiding=True, remove_targets=[_doc(_REPLY)])
    whole = _hold_after(corpus, monkeypatch, hiding=False, remove_targets=[_doc(_REPLY)])
    assert narrowed == whole
    targets, [written] = narrowed
    kept = [("document", a) for a in both[1:]]
    assert targets == [("source", "b"), *kept]
    assert written == [("source", "b", "id-b"), *((k, v, "") for k, v in kept)]


def test_removing_a_named_link_text_removes_that_target_alone(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, for an admin whose labels hide a row of the namespace, removing the
    link's text from a hold of that link's forms removes its other forms too (or refuses
    the removal as emptying the hold), or answers otherwise than to an admin whose labels
    hide no row."""
    corpus.seed(8, *(("document", a) for a in _THREAD.forms))
    narrowed = _hold_after(corpus, monkeypatch, hiding=True, remove_targets=[_doc(_REPLY)])
    assert narrowed == _hold_after(corpus, monkeypatch, hiding=False, remove_targets=[_doc(_REPLY)])
    assert narrowed[0] == [("document", a) for a in _THREAD.forms[1:]]


def test_removing_a_link_the_hold_does_not_name_keeps_the_forms_its_other_targets_give(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, for an admin whose labels hide a row of the namespace, removing a link
    whose text the hold does not name, or naming it in get's `if_removed`, lets go a form
    another document target's forms also give (the channel-day the second link is stored
    in), or keeps one of its own forms that no other target gives."""
    seeded = list(dict.fromkeys(_THREAD.forms[1:] + _MESSAGE.forms))  # the channel-day once
    corpus.seed(8, ("source", "b"), *(("document", a) for a in seeded))
    targets, [written] = _hold_after(
        corpus, monkeypatch, hiding=True, remove_targets=[_doc(_REPLY)]
    )
    own = set(_THREAD.forms) - set(_MESSAGE.forms)  # the bare link and the thread
    kept = [("document", a) for a in seeded if a not in own]
    assert targets == [("source", "b"), *kept]
    assert written == [("source", "b", "id-b"), *((k, v, "") for k, v in kept)]
    assert _THREAD.readable in _MESSAGE.forms  # the channel-day both links name
    corpus.doc(_THREAD.hidden, "a", title="Thread")
    corpus.doc(_THREAD.readable, "c", title="Readable")
    answer, *_ = _told(corpus, _get_of("H-8", if_removed=[_doc(_REPLY)]))
    assert [d["source_uri"] for d in answer["documents"]] == [_THREAD.hidden]


# A second spelling of the reply's link: every form of it but the text is one of `_REPLY`'s.
_AGAIN = _REPLY + "&cid=C0123ABCD"


def test_a_removal_whose_every_form_on_the_hold_a_kept_target_gives_is_refused(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, for an admin whose labels hide a row of the namespace, removing (or
    naming in get's `if_removed`) a second spelling of a link the hold names lets go a
    form the named link still gives, or is not refused as no target of the hold, with
    nothing written."""
    assert _Named(_AGAIN, hidden="").forms[1:] == _THREAD.forms[1:]
    corpus.seed(8, ("source", "b"), *(("document", a) for a in _THREAD.forms))
    _hidden_heads(monkeypatch, corpus, hiding=True)
    for call in (
        _change("H-8", remove_targets=[_doc(_AGAIN)], dry_run=True),
        _change("H-8", remove_targets=[_doc(_AGAIN)]),
        _get_of("H-8", if_removed=[_doc(_AGAIN)]),
    ):
        status, detail, *_, written = _told(corpus, call)
        assert (status, detail["reason"], written) == (422, "unknown_target", [])


def test_a_narrowed_removal_of_values_the_hold_names_reads_no_form(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, for an admin whose labels hide a row of the namespace, a removal or a
    get `if_removed` whose every document value the hold names reads the namespace's Slack
    workspaces to take forms, or when one naming another link reads them more than once:
    an update confirmed with its dry run's hash takes no second pass under the lease while
    the hold is unchanged."""
    corpus.seed(8, ("source", "b"), *(("document", a) for a in _THREAD.forms))
    _hidden_heads(monkeypatch, corpus, hiding=True)
    remove = [_doc(_REPLY)]

    def reads() -> list[int]:
        dry, *_, dry_sent, _ = _told(corpus, _change("H-8", remove_targets=remove, dry_run=True))
        sent = {"confirm": "H-8", "preview_sha256": dry["would_run"]["preview_sha256"]}
        wet, *_, wet_sent, _ = _told(corpus, _change("H-8", remove_targets=remove, **sent))
        assert wet["changed"]  # applied under the lease, not refused before it
        *_, got_sent, _ = _told(corpus, _get_of("H-8", if_removed=remove))
        return [s.count("slack_team_ids") for s in (dry_sent, wet_sent, got_sent)]

    assert reads() == [0, 0, 0]
    corpus.seed(8, ("source", "b"), *(("document", a) for a in _THREAD.forms[1:]), version=2)
    assert reads() == [1, 1, 1]


def test_adding_a_value_the_hold_names_holds_its_other_forms(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, for an admin whose labels hide a row of the namespace, adding a link
    the hold names leaves the forms of it the hold lacks unheld, before the lease or
    after an update that removed the link between the two passes."""
    corpus.seed(8, ("source", "b"), ("document", _REPLY), ("document", _THREAD.hidden))
    targets, [written] = _hold_after(corpus, monkeypatch, hiding=True, add_targets=[_doc(_REPLY)])
    assert targets == [
        ("source", "b"),
        ("document", _REPLY),
        ("document", _THREAD.hidden),
        *(("document", a) for a in _THREAD.forms if a not in (_REPLY, _THREAD.hidden)),
    ]
    real_lease = corpus.cluster_lease

    def removed_meanwhile(name: str, **kw: Any) -> Any:
        corpus.seed(8, ("source", "b"), ("document", _THREAD.hidden), version=2)
        return real_lease(name, **kw)

    monkeypatch.setattr(leases, "cluster_lease", removed_meanwhile)
    targets, written = _hold_after(corpus, monkeypatch, hiding=True, add_targets=[_doc(_REPLY)])
    assert sorted(targets) == sorted([("source", "b"), *(("document", a) for a in _THREAD.forms)])


def test_a_whole_reader_s_removal_of_a_link_named_before_its_lease_removes_that_target_alone(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin whose labels hide no row removes a link the hold does not name,
    resolved to the thread the hold names, and another admin adds that link between the
    update's two passes, yet the update lets the thread go while the link stays listed:
    no order of the two updates gives that hold."""
    corpus.doc(_THREAD.hidden, "a", title="Thread")
    corpus.seed(8, ("source", "b"), ("document", _THREAD.hidden))
    # A narrowed admin's update adds the link: each of its forms the hold lacks.
    added = [("document", a) for a in _THREAD.forms if a != _THREAD.hidden]
    real_lease = corpus.cluster_lease

    def added_meanwhile(name: str, **kw: Any) -> Any:
        corpus.seed(8, ("source", "b"), ("document", _THREAD.hidden), *added, version=2)
        return real_lease(name, **kw)

    monkeypatch.setattr(leases, "cluster_lease", added_meanwhile)
    targets, [_meanwhile, written] = _hold_after(
        corpus, monkeypatch, hiding=False, remove_targets=[_doc(_REPLY)]
    )
    kept = [("source", "b"), ("document", _THREAD.hidden), *added[1:]]
    assert added[0] == ("document", _REPLY)
    assert targets == kept
    assert written == [(k, v, "id-b" if k == "source" else "") for k, v in kept]


def test_a_confirmed_removal_whose_forms_changed_before_its_lease_is_stale(
    corpus: HoldsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an admin whose labels hide a row of the namespace removes a link the
    hold does not name, confirmed with the hash of a dry run taken before another admin
    added a link of the same channel-day, and the update is applied under the lease,
    letting go the channel-day that link also gives, where it answers `preview_stale`
    and writes nothing."""
    _hidden_heads(monkeypatch, corpus, hiding=True)
    remove = [_doc(_REPLY)]
    # H-8 over source b and every form of the reply's link but its text; the lease first
    # stores it again with `_MESSAGE`'s forms added, as the other admin's update does.
    corpus.seed(8, ("source", "b"), *(("document", a) for a in _THREAD.forms[1:]))
    both = list(dict.fromkeys(_THREAD.forms[1:] + _MESSAGE.forms))  # the channel-day once
    real_lease = corpus.cluster_lease

    def added_meanwhile(name: str, **kw: Any) -> Any:
        corpus.seed(8, ("source", "b"), *(("document", a) for a in both), version=2)
        return real_lease(name, **kw)

    monkeypatch.setattr(leases, "cluster_lease", added_meanwhile)
    preview = update("H-8", remove_targets=remove, dry_run=True).would_run.preview_sha256
    with pytest.raises(PreconditionFailedError) as e:
        update("H-8", remove_targets=remove, confirm="H-8", preview_sha256=preview)
    assert e.value.extra["reason"] == "preview_stale"
    assert corpus.writes == []


_DRIVE_LINKS = [f"https://drive.google.com/file/d/F{n:04d}/view" for n in range(251)]


def test_a_narrowed_admin_s_links_count_each_form_against_the_target_limit(
    corpus: HoldsWorld, placing: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when, for an admin whose labels hide a row of the namespace, a placement or
    an update whose links are held as more than 500 targets once their forms are added is
    not refused with `target_limit`, or one that reaches 500 exactly is."""
    _hidden_heads(monkeypatch, corpus, hiding=True)
    corpus.seed(7, ("source", "b"))
    links = [_doc(v) for v in _DRIVE_LINKS]
    assert len(place(*links[:250], dry_run=True).hold.targets) == 500  # /view and /edit
    with pytest.raises(BadConfigError) as e:
        place(*links)
    assert e.value.extra["reason"] == "target_limit"
    assert len(update(add_targets=links[:249], dry_run=True).hold.targets) == 499
    for dry_run in (True, False):  # a dry run takes no second pass under the lease
        with pytest.raises(BadConfigError) as e:
            update(add_targets=links[:250], dry_run=dry_run)
        assert e.value.extra["reason"] == "target_limit"
    assert corpus.writes == []
