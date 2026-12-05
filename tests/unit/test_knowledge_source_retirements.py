"""Stopped mirrored sources queue deletion independently of their replaceable names."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from server.core.errors import ValidationError
from server.knowledge.api.models_sources import KnowledgeSourceRemoveInput
from server.knowledge.app import source_push, sources
from server.knowledge.app import source_retirements as cleanup
from server.knowledge.domain.sources import MIRRORED_ACCESS, WorkerSourceHistory
from server.knowledge.store import source_retirements as queue
from server.knowledge.store import sources as store
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from tests.unit.test_knowledge_sources import NS, ORG, _add
from tests.unit.test_knowledge_sources import fake as fake


@pytest.mark.parametrize("delete_documents", [False, True])
def test_mirrored_remove_always_queues_without_counting(
    fake: Any, monkeypatch: pytest.MonkeyPatch, delete_documents: bool
) -> None:
    asyncio.run(sources.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=MIRRORED_ACCESS)
    queued = []

    async def enqueue(src: Any) -> bool:
        assert fake.rows[key].active  # durable request precedes inactivation
        queued.append(src.source_id)
        return True

    async def forbidden(*args: Any, **kw: Any) -> int:
        raise AssertionError("a mirrored remove must not count documents")

    monkeypatch.setattr(sources, "_queue_retirement", enqueue, raising=False)
    monkeypatch.setattr(store, "count_documents", forbidden)

    async def remove() -> tuple[Any, str]:
        note_budget_shape("")
        out = await sources.handle_knowledge_source_remove(
            KnowledgeSourceRemoveInput(
                org=ORG,
                namespace=NS,
                name="design-decks",
                confirm="design-decks",
                delete_documents=delete_documents,
            )
        )
        return out, current_budget_shape()

    out, shape = asyncio.run(remove())
    # The request retires nothing itself, so it is held to the op's base budget.
    assert out.documents_pending == 0 and shape == ""
    assert queued == [fake.rows[key].source_id]
    assert not fake.rows[key].active and fake.rows[key].pending_delete
    assert fake.rows[key].credential_enc == fake.rows[key].secret_enc == ""


def test_namespace_retirement_queues_mirrors_before_inactivation(
    fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    asyncio.run(sources.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=MIRRORED_ACCESS)
    queued = []

    async def enqueue(src: Any) -> bool:
        assert fake.rows[key].active
        queued.append(src.source_id)
        return True

    monkeypatch.setattr(sources, "_queue_retirement", enqueue, raising=False)
    assert asyncio.run(sources.deactivate_namespace_sources(ORG, NS)) == ["design-decks"]
    assert queued == [fake.rows[key].source_id]
    assert fake.rows[key].pending_delete


def _seed_worker_row(fake: Any, legacy_only: bool) -> tuple[Any, Any]:
    asyncio.run(sources.handle_knowledge_source_add(_add()))
    native_key = (ORG, NS, "design-decks")
    worker_key = (ORG, NS, "worker-source")
    fake.rows[worker_key] = dataclasses.replace(
        fake.rows[native_key],
        name=worker_key[2],
        source_id=str(UUID(int=2)),
        kind="notion" if legacy_only else "mcp",
        credential_mode="connected" if legacy_only else "worker",
        access=MIRRORED_ACCESS,
        worker_history=WorkerSourceHistory(
            "mcp" if legacy_only else "", "notion" if legacy_only else "mcp", "{}", "[]", "{}"
        ),
    )
    return native_key, worker_key


def _record_queue(fake: Any, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """`_queue_retirement` as a recorder that sees the row still active and queues it."""
    queued: list[str] = []

    async def enqueue(src: Any) -> bool:
        assert fake.rows[(src.org, src.namespace, src.name)].active
        queued.append(src.source_id)
        return True

    monkeypatch.setattr(sources, "_queue_retirement", enqueue)
    return queued


@pytest.mark.parametrize("legacy_only", [False, True])
def test_namespace_retirement_retires_a_worker_row_in_place(
    fake: Any, monkeypatch: pytest.MonkeyPatch, legacy_only: bool
) -> None:
    native_key, worker_key = _seed_worker_row(fake, legacy_only)
    before = fake.rows.copy()
    queued = _record_queue(fake, monkeypatch)
    push_retired: list[str] = []

    async def retire_push(src: Any) -> None:
        push_retired.append(src.name)

    monkeypatch.setattr(source_push, "retire", retire_push)
    # A namespace that goes away retires its worker row in place, so erasure proceeds.
    retired = asyncio.run(sources.deactivate_namespace_sources(ORG, NS))
    assert sorted(push_retired) == retired, "every row's push setup is retired"

    assert retired == sorted([native_key[2], worker_key[2]])
    worker = fake.rows[worker_key]
    assert not worker.active and not fake.rows[native_key].active
    assert not worker.credential_enc and not worker.secret_enc
    assert before[worker_key].credential_enc
    assert worker.worker_history == before[worker_key].worker_history
    # Its copies in the mirror are queued for retirement; the namespace source has none.
    assert queued == [worker.source_id] and worker.pending_delete


def test_namespace_retirement_clears_a_crawl_approval_on_a_worker_marked_row(
    fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, worker_key = _seed_worker_row(fake, False)
    fake.rows[worker_key] = dataclasses.replace(
        fake.rows[worker_key],
        credential_mode="crawl",
        approval_enc="sealed-approval",
        registrant_subject="admin",
    )
    _record_queue(fake, monkeypatch)
    asyncio.run(sources.deactivate_namespace_sources(ORG, NS))
    worker = fake.rows[worker_key]
    assert not worker.active and not worker.approval_enc and not worker.registrant_subject


def _remove_worker(
    fake: Any, monkeypatch: pytest.MonkeyPatch, legacy_only: bool, *, admin: bool, caller: str
) -> tuple[Any, dict[Any, Any]]:
    from server.knowledge.app import connected_accounts, connected_sources
    from server.operations.base import Role

    _, worker_key = _seed_worker_row(fake, legacy_only)
    fake.rows[worker_key] = dataclasses.replace(
        fake.rows[worker_key], owner_subject="owner", credential_enc="sealed", active=True
    )
    before = fake.rows.copy()

    async def role(_org: str, _namespace: str, wanted: Role) -> bool:
        return admin or wanted == Role.WRITER

    async def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a worker source counts no documents")

    caller_auth = object()
    monkeypatch.setattr(sources.authz, "row_in_scope", role)
    monkeypatch.setattr(connected_sources.authz, "row_in_scope", role)
    monkeypatch.setattr(connected_sources, "current_auth", lambda: caller_auth)
    monkeypatch.setattr(connected_sources.request_work, "mark_mirrored", lambda: True)
    monkeypatch.setattr(connected_accounts, "own_subject", AsyncMock(return_value=(ORG, caller)))
    monkeypatch.setattr(store, "count_documents", forbidden)
    return worker_key, before


@pytest.mark.parametrize("legacy_only", [False, True])
@pytest.mark.parametrize(("admin", "caller"), [(True, "someone"), (False, "owner")])
def test_remove_retires_a_worker_row_in_place(
    fake: Any, monkeypatch: pytest.MonkeyPatch, legacy_only: bool, admin: bool, caller: str
) -> None:
    worker_key, before = _remove_worker(fake, monkeypatch, legacy_only, admin=admin, caller=caller)
    queued = _record_queue(fake, monkeypatch)
    name = worker_key[2]
    out = asyncio.run(
        sources.handle_knowledge_source_remove(
            KnowledgeSourceRemoveInput(
                org=ORG, namespace=NS, name=name, confirm=name, delete_documents=True
            )
        )
    )
    # The copies are queued, uncounted: the delete request is the queue's answer.
    assert out.documents_pending == 0
    worker = fake.rows[worker_key]
    assert queued == [worker.source_id]
    assert not worker.active and worker.pending_delete
    assert not worker.credential_enc and not worker.secret_enc
    assert worker.worker_history == before[worker_key].worker_history


@pytest.mark.parametrize("mirror", [True, False], ids=["queued", "no-mirror"])
def test_removing_a_retired_worker_row_answers_the_queue(
    fake: Any, monkeypatch: pytest.MonkeyPatch, mirror: bool
) -> None:
    # A retired row's copies are queued again; with no mirror there is nothing to retire.
    worker_key, _ = _remove_worker(fake, monkeypatch, False, admin=True, caller="admin")
    name = worker_key[2]
    fake.rows[worker_key] = dataclasses.replace(
        fake.rows[worker_key], active=False, pending_delete=True
    )
    monkeypatch.setattr(sources, "_queue_retirement", AsyncMock(return_value=mirror))
    out = asyncio.run(
        sources.handle_knowledge_source_remove(
            KnowledgeSourceRemoveInput(
                org=ORG, namespace=NS, name=name, confirm=name, delete_documents=True
            )
        )
    )
    assert out.documents_pending == 0
    assert fake.rows[worker_key].pending_delete is mirror and not fake.rows[worker_key].active


@pytest.mark.parametrize("standing", ["expired", "lost"])
def test_remove_of_a_worker_row_words_an_owner_standing_refusal_for_the_source(
    fake: Any, monkeypatch: pytest.MonkeyPatch, standing: str
) -> None:
    # An expired sign-in or a lost standing names no connected account a worker source lacks.
    from server.knowledge.app import connected_accounts

    worker_key, before = _remove_worker(fake, monkeypatch, False, admin=False, caller="owner")
    refusal = (
        connected_accounts.unavailable()
        if standing == "expired"
        else connected_accounts.OwnerUnavailable()
    )
    monkeypatch.setattr(connected_accounts, "own_subject", AsyncMock(side_effect=refusal))
    name = worker_key[2]
    remove = sources.handle_knowledge_source_remove(
        KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=name, confirm=name)
    )
    with pytest.raises(ValidationError, match="^the source's owner account is unavailable$") as no:
        asyncio.run(remove)
    assert no.value.to_detail()["code"] == "CONNECTION_UNAVAILABLE"
    assert fake.rows == before


def test_remove_of_a_worker_row_refuses_a_writer_who_is_not_its_owner(
    fake: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker_key, before = _remove_worker(fake, monkeypatch, False, admin=False, caller="someone")
    name = worker_key[2]
    remove = sources.handle_knowledge_source_remove(
        KnowledgeSourceRemoveInput(org=ORG, namespace=NS, name=name, confirm=name)
    )
    with pytest.raises(ValidationError, match="the source's owner account is unavailable") as no:
        asyncio.run(remove)
    assert no.value.to_detail()["code"] == "CONNECTION_UNAVAILABLE"
    assert fake.rows == before


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> Any:
    world = SimpleNamespace(
        items=[],
        pending=set(),
        current={},
        docs={},
        retired=[],
        owed={},
        cursor="",
        failures=[],
        busy=set(),
        cleared=[],
        identities=[],
        # An assigned source's live copies by source id, each bulk delete's addresses, and
        # a copy that lands between a retirement's last page and the clearing scan.
        copies={},
        pages=[],
        late={},
    )

    def row(item: queue.Retirement) -> dict[str, Any]:
        # A mirrored entry as the previous build queued it: neither a reason nor a time.
        stamped = {"reason": item.reason, "queued_at": item.queued_at} if item.queued_at else {}
        return {
            "org": item.org,
            "namespace": item.home,
            "state_key": item.key,
            "org_cursor": hashlib.sha256(item.org.encode()).hexdigest().upper(),
            "detail": json.dumps(
                {
                    "namespace": item.namespace,
                    "name": item.name,
                    "source_id": item.source_id,
                    "kind": item.kind,
                    **stamped,
                }
            ),
        }

    async def copies(org: str, ns: str, source_id: str, after: str, limit: int) -> list[str]:
        if limit == 1 and source_id in world.late:
            world.copies[source_id].append(world.late.pop(source_id))
        return sorted(uri for uri in world.copies.get(source_id, []) if uri > after)[:limit]

    async def bulk_delete(input: Any) -> None:
        world.pages.append(list(input.source_uris))
        for held in world.copies.values():
            held[:] = [uri for uri in held if uri not in input.source_uris]

    async def audit_emit(event: str, **fields: Any) -> str:
        return ""

    async def page(after: tuple[str, str]) -> Any:
        rows = [row(i) for i in world.items if i.source_id in world.pending]
        return sorted(
            [r for r in rows if (r["state_key"], r["org_cursor"]) > after],
            key=lambda r: (r["state_key"], r["org_cursor"]),
        )[: queue.PAGE_SIZE]

    async def pending(item: queue.Retirement) -> bool:
        return item.source_id in world.pending

    async def write(item: queue.Retirement, *, pending: bool) -> None:
        assert not pending
        world.pending.remove(item.source_id)
        world.cleared.append(item.source_id)

    async def latest(org: str, ns: str, name: str) -> Any:
        return world.current.get((org, ns, name))

    async def docs(org: str, ns: str, tag: str) -> Any:
        return [{"source_uri": uri} for uri in world.docs.get((org, ns, tag), [])]

    async def count(org: str, ns: str, tag: str) -> int:
        return len(await docs(org, ns, tag))

    async def retire(src: Any, uri: str) -> bool:
        key = (src.org, src.mirror, "source-id:" + src.source_id)
        world.docs[key].remove(uri)
        world.retired.append((key, uri))
        return True

    async def owed(org: str, ns: str, suffix: str) -> str:
        return world.owed.get(suffix.removeprefix("#"), "")

    async def insert(src: Any) -> None:
        world.current[(src.org, src.namespace, src.name)] = src

    @contextlib.asynccontextmanager
    async def lease(name: str, **kw: Any) -> Any:
        if name in world.busy:
            raise cleanup.leases.LeaseBusy(name)
        yield None

    @contextlib.asynccontextmanager
    async def sources_lease(*args: Any, **kw: Any) -> Any:
        yield None

    async def no_erasure(*args: Any) -> None:
        pass

    monkeypatch.setattr(queue, "page", page)
    monkeypatch.setattr(queue, "pending", pending)
    monkeypatch.setattr(queue, "write", write)
    monkeypatch.setattr(cleanup.store, "latest_source", latest)
    monkeypatch.setattr(cleanup.store, "source_documents", docs)
    monkeypatch.setattr(cleanup.store, "count_documents", count)
    monkeypatch.setattr(cleanup.store, "insert_source", insert)
    monkeypatch.setattr(cleanup.store, "assigned_copies", copies)
    monkeypatch.setattr(cleanup.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr(cleanup.audit, "emit", audit_emit)
    monkeypatch.setattr(cleanup.documents, "publications_owed", owed)
    monkeypatch.setattr(cleanup.source_sync, "retire", retire)
    monkeypatch.setattr(cleanup.leases, "cluster_lease", lease)
    monkeypatch.setattr(sources, "sources_lease", sources_lease)
    monkeypatch.setattr(sources, "_require_no_erasure", no_erasure)
    monkeypatch.setattr(cleanup.pass_context, "resume_cursor", lambda: world.cursor)
    monkeypatch.setattr(cleanup.pass_context, "set_cursor", lambda s: setattr(world, "cursor", s))
    monkeypatch.setattr(
        cleanup.pass_context, "note_failure", lambda e, what: world.failures.append(str(e))
    )
    monkeypatch.setattr(
        cleanup, "set_worker_identity", lambda *a, **kw: world.identities.append((a, kw))
    )
    return world


def _item(n: int = 1, **kw: Any) -> queue.Retirement:
    return queue.Retirement(
        org=kw.get("org", "acme"),
        namespace="team",
        name=kw.get("name", "decks"),
        source_id=str(UUID(int=n)),
        kind="gdrive",
        home=kw.get("home", "acl-" + "a" * 24),
    )


def _put(work: Any, item: queue.Retirement, *uris: str) -> None:
    work.items.append(item)
    work.pending.add(item.source_id)
    work.docs[(item.org, item.home, "source-id:" + item.source_id)] = list(uris)


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).replace(microsecond=0).isoformat()


def _assigned(n: int = 1, *, age: float) -> queue.Retirement:
    """The entry of a source assigned to a worker subject, queued `age` seconds ago: its
    home is its namespace."""
    return queue.Retirement(
        "acme", "team", "notes", str(UUID(int=n)), "mcp", "team", queued_at=_ago(age)
    )


def _put_assigned(work: Any, item: queue.Retirement, *uris: str) -> None:
    work.items[:] = [i for i in work.items if i.source_id != item.source_id] + [item]
    work.pending.add(item.source_id)
    work.copies.setdefault(item.source_id, []).extend(uris)


def _clear_bound() -> float:
    return cleanup.settings.knowledge_source_sync_max_pass_seconds + cleanup.CLEAR_MARGIN_SECONDS


def test_an_entry_is_cleared_only_after_an_empty_scan_and_its_age(work: Any) -> None:
    young = _assigned(age=0)
    _put_assigned(work, young, "source-doc:a", "source-doc:b")
    asyncio.run(cleanup.run_once())
    # The copies go at once, in one page; the entry waits for an upload still in flight.
    assert work.pages == [["source-doc:a", "source-doc:b"]]
    assert work.copies[young.source_id] == [] and work.retired == []
    assert work.pending == {young.source_id} and work.cleared == []
    # An empty range just short of the bound clears nothing either.
    _put_assigned(work, _assigned(age=_clear_bound() - 30))
    asyncio.run(cleanup.run_once())
    assert work.pending == {young.source_id} and work.cleared == []
    # Past the bound, a copy that landed since the last page keeps the entry a pass more.
    aged = _assigned(age=_clear_bound() + 30)
    _put_assigned(work, aged)
    work.late[aged.source_id] = "source-doc:late"
    asyncio.run(cleanup.run_once())
    assert work.copies[aged.source_id] == ["source-doc:late"]
    assert work.pending == {aged.source_id} and work.cleared == []
    asyncio.run(cleanup.run_once())
    assert work.pages[-1] == ["source-doc:late"] and work.copies[aged.source_id] == []
    assert work.cleared == [aged.source_id] and work.pending == set()
    assert work.failures == []
    # The entry ran under its namespace, the home of an assigned source's copies.
    assert work.identities[-1] == ((cleanup.WORKER,), {"org": "acme", "namespace": "team"})


def test_an_assigned_source_retires_by_pages_inside_the_pass_time(
    work: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _assigned(age=_clear_bound() + 30)
    uris = [f"source-doc:{n:04d}" for n in range(cleanup.ASSIGNED_PAGE * 2 + 3)]
    _put_assigned(work, item, *uris)
    # The per-pass document count of a mirrored source does not bound these pages.
    monkeypatch.setattr(cleanup.settings, "knowledge_source_retire_documents_per_pass", 1)
    asyncio.run(cleanup.run_once())
    assert [len(page) for page in work.pages] == [cleanup.ASSIGNED_PAGE, cleanup.ASSIGNED_PAGE, 3]
    assert work.cleared == [item.source_id]
    # A pass out of time stops after the page in hand and leaves the entry pending.
    _put_assigned(work, item, *uris)
    monkeypatch.setattr(cleanup.PassBudget, "exhausted", lambda self: len(work.pages) > 3)
    asyncio.run(cleanup.run_once())
    assert len(work.pages) == 4 and len(work.copies[item.source_id]) == cleanup.ASSIGNED_PAGE + 3
    assert work.pending == {item.source_id} and work.cleared == [item.source_id]


def test_an_active_assignment_of_the_same_id_is_never_retired(work: Any) -> None:
    # The entry is queued before the row goes inactive: a crash between the two retires
    # nothing.
    item = _assigned(age=_clear_bound() + 30)
    _put_assigned(work, item, "source-doc:a")
    work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
        item.source(), active=True
    )
    asyncio.run(cleanup.run_once())
    assert work.pages == [] and work.pending == {item.source_id}


def test_a_mirrored_entry_still_retires_as_before(work: Any) -> None:
    # Queued by the previous build: under a mirror, with neither a reason nor a time.
    item = _item()
    _put(work, item, "address#id")
    retired = dataclasses.replace(item.source(), active=False, pending_delete=True)
    work.current[(item.org, item.namespace, item.name)] = retired
    asyncio.run(cleanup.run_once())
    key = (item.org, item.home, "source-id:" + item.source_id)
    # One document at a time by its source-id tag, no page, and cleared with no wait.
    assert work.retired == [(key, "address#id")] and work.pages == []
    assert work.cleared == [item.source_id] and work.failures == []
    assert work.current[(item.org, item.namespace, item.name)].pending_delete is False


def test_an_entry_is_filed_under_a_mirror_or_its_sources_own_namespace() -> None:
    mirrored, assigned = _item(), _assigned(age=0)
    assert not mirrored.assigned and assigned.assigned

    def stored(item: queue.Retirement, namespace: str, **detail: Any) -> dict[str, Any]:
        fields = {
            "namespace": item.namespace,
            "name": item.name,
            "source_id": item.source_id,
            "kind": item.kind,
            **detail,
        }
        return {
            "org": item.org,
            "namespace": namespace,
            "state_key": item.key,
            "detail": json.dumps(fields),
        }

    # A mirrored entry the previous build queued reads as a removal with no time.
    assert queue.from_row(stored(mirrored, mirrored.home)) == mirrored
    stamp = {"reason": "removed", "queued_at": assigned.queued_at}
    assert queue.from_row(stored(assigned, "team", **stamp)) == assigned
    refused = [
        stored(assigned, "team"),  # a namespace home with no time is never cleared
        stored(assigned, "team", queued_at="yesterday"),
        stored(assigned, "team", queued_at="2026-01-02T03:04:05"),  # no zone
        stored(assigned, "other-team", **stamp),  # another namespace is no home
    ]
    for row in refused:
        with pytest.raises(ValueError, match="SYNC_FAILED"):
            queue.from_row(row)
    with pytest.raises(ValueError, match="SYNC_FAILED"):
        asyncio.run(queue.write(dataclasses.replace(assigned, queued_at=""), pending=True))
    with pytest.raises(ValueError, match="SYNC_FAILED"):
        asyncio.run(queue.write(dataclasses.replace(mirrored, home="other-team"), pending=True))


def test_replacement_preserves_old_cleanup_and_new_documents(work: Any) -> None:
    old, new = _item(), _item(2)
    _put(work, old, "old-address#old-id")
    work.current[(new.org, new.namespace, new.name)] = dataclasses.replace(
        new.source(), active=True
    )
    new_key = (new.org, new.home, "source-id:" + new.source_id)
    work.docs[new_key] = ["same-address#new-id"]
    asyncio.run(cleanup.run_once())
    assert work.docs[new_key] == ["same-address#new-id"]
    assert work.cleared == [old.source_id]
    assert work.current[(new.org, new.namespace, new.name)].active
    assert work.identities == [((cleanup.WORKER,), {"org": old.org, "namespace": old.home})]


@pytest.mark.parametrize("active_at", ["never", "start", "finish"])
def test_pending_mirror_retirement_rechecks_an_active_worker_row(
    work: Any, monkeypatch: pytest.MonkeyPatch, active_at: str
) -> None:
    # A retired worker row's copies go like a native row's; an active registration of the
    # same id stops the retirement wherever it is found.
    item = _item()
    _put(work, item, "private-address")
    retired = dataclasses.replace(
        item.source(),
        active=False,
        pending_delete=True,
        worker_history=WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}"),
    )
    active = dataclasses.replace(retired, active=True)
    rereads = iter(
        [active if active_at == "start" else retired, active if active_at == "finish" else retired]
    )
    key = (item.org, item.namespace, item.name)

    async def latest(*_args: Any) -> Any:
        current = next(rereads)
        work.current[key] = current
        return current

    monkeypatch.setattr(cleanup.store, "latest_source", latest)
    asyncio.run(cleanup.run_once())

    assert len(work.retired) == (0 if active_at == "start" else 1)
    assert work.pending == ({item.source_id} if active_at != "never" else set())
    assert work.current[key].pending_delete is (active_at != "never")


def test_crash_before_inactivation_never_deletes_active_source(work: Any) -> None:
    item = _item()
    _put(work, item, "private-address")
    work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
        item.source(), active=True
    )
    asyncio.run(cleanup.run_once())
    assert work.retired == [] and work.pending == {item.source_id}


@pytest.mark.parametrize("owed", ["owed", "parked"])
def test_zero_clickhouse_documents_cannot_clear_pending_publication(work: Any, owed: str) -> None:
    item = _item()
    _put(work, item)
    work.owed[item.source_id] = owed
    asyncio.run(cleanup.run_once())
    assert work.pending == {item.source_id}
    assert work.failures == ["SYNC_FAILED"]
    work.owed.clear()
    asyncio.run(cleanup.run_once())
    assert work.cleared == [item.source_id]


def test_independent_bound_rotates_to_next_stopped_source(
    work: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _item(), _item(2, name="notes")
    _put(work, first, "one", "two")
    _put(work, second, "three")
    monkeypatch.setattr(cleanup.settings, "knowledge_source_retire_documents_per_pass", 1)
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["one"]
    assert "acl-" not in work.cursor
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["one", "three"]
    assert first.source_id in work.pending and second.source_id not in work.pending


def test_long_org_cannot_overflow_the_persistent_cursor(
    work: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = _item(org="x" * 2048), _item(2, name="notes")
    _put(work, first, "one", "two")
    _put(work, second, "three")
    monkeypatch.setattr(cleanup.settings, "knowledge_source_retire_documents_per_pass", 1)
    asyncio.run(cleanup.run_once())
    assert len(work.cursor) < cleanup.pass_context.MAX_CURSOR
    assert first.org not in work.cursor
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["one", "three"]


def test_a_page_of_active_markers_cannot_starve_a_stopped_source(work: Any) -> None:
    for n in range(1, queue.PAGE_SIZE + 1):
        item = _item(n, name=f"source-{n}")
        _put(work, item, "kept")
        work.current[(item.org, item.namespace, item.name)] = dataclasses.replace(
            item.source(), active=True
        )
    stopped = _item(queue.PAGE_SIZE + 1, name="stopped")
    _put(work, stopped, "removed")
    asyncio.run(cleanup.run_once())
    assert work.retired == [] and work.cursor
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["removed"]
    assert stopped.source_id not in work.pending


def test_busy_source_does_not_hold_back_another_source(work: Any) -> None:
    first, second = _item(), _item(2, name="notes")
    _put(work, first, "kept")
    _put(work, second, "removed")
    work.busy.add(cleanup.turn_lease_name(first.org, first.namespace, first.name))
    asyncio.run(cleanup.run_once())
    assert [uri for _, uri in work.retired] == ["removed"]
    assert work.pending == {first.source_id}


def test_failed_source_reports_only_a_code_and_other_cleanup_continues(
    work: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    first, second = _item(), _item(2, name="notes")
    _put(work, first, "private-file-a")
    _put(work, second, "removed")
    retire = cleanup.source_sync.retire

    async def fail(src: Any, uri: str) -> bool:
        if src.source_id == first.source_id:
            raise ValueError("private-file-a")
        return bool(await retire(src, uri))

    monkeypatch.setattr(cleanup.source_sync, "retire", fail)
    asyncio.run(cleanup.run_once())
    assert work.failures == ["SYNC_FAILED"] and "private-file-a" not in caplog.text
    assert [uri for _, uri in work.retired] == ["removed"]
    assert work.pending == {first.source_id}


@pytest.mark.parametrize("fence_at", [1, 2])
def test_erasure_fence_prevents_queue_resurrection(
    work: Any, monkeypatch: pytest.MonkeyPatch, fence_at: int
) -> None:
    item = _item()
    _put(work, item)
    calls = []

    async def fenced(*args: Any) -> None:
        calls.append(args)
        if len(calls) == fence_at:
            raise RuntimeError("private backend detail")

    monkeypatch.setattr(sources, "_require_no_erasure", fenced)
    asyncio.run(cleanup.run_once())
    assert work.cleared == [] and work.failures == ["SYNC_FAILED"]


def test_failed_enqueue_keeps_source_active(fake: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(sources.handle_knowledge_source_add(_add()))
    key = (ORG, NS, "design-decks")
    fake.rows[key] = dataclasses.replace(fake.rows[key], access=MIRRORED_ACCESS)
    before = fake.rows[key]

    async def failed(src: Any) -> bool:
        raise RuntimeError("queue unavailable")

    monkeypatch.setattr(sources, "_queue_retirement", failed)
    with pytest.raises(RuntimeError, match="queue unavailable"):
        asyncio.run(
            sources.handle_knowledge_source_remove(
                KnowledgeSourceRemoveInput(
                    org=ORG,
                    namespace=NS,
                    name="design-decks",
                    confirm="design-decks",
                )
            )
        )
    assert fake.rows[key] == before


@pytest.mark.parametrize("wrap", ["empty", "short"])
def test_cursor_wrap_survives_the_actual_supervisor_handoff(
    work: Any, monkeypatch: pytest.MonkeyPatch, wrap: str
) -> None:
    from server.workers import pass_context, supervisor

    state = supervisor.LoopState(cursor=json.dumps([_item().key, "F" * 64]))
    if wrap == "short":
        active = _item(2)
        _put(work, active, "kept")
        work.current[(active.org, active.namespace, active.name)] = dataclasses.replace(
            active.source(),
            active=True,
        )
    saved = []
    monkeypatch.setattr(supervisor.status_store, "record_pass", lambda name, **kw: saved.append(kw))
    monkeypatch.setattr(pass_context, "resume_cursor", lambda: state.cursor)

    async def run() -> None:
        context = pass_context.PassContext(worker=cleanup.WORKER)
        monkeypatch.setattr(
            pass_context, "set_cursor", lambda value: setattr(context, "cursor", value)
        )
        await cleanup.run_once()
        supervisor._record_status_row(
            cleanup.WORKER,
            started=cleanup.time.monotonic(),
            success=True,
            partial=context,
            state=state,
        )

    asyncio.run(run())
    assert state.cursor == json.dumps(["", ""])
    assert saved[-1]["resume_cursor"] == state.cursor
    stopped = _item(0, name="notes")
    _put(work, stopped, "removed")
    asyncio.run(run())
    assert [uri for _, uri in work.retired] == ["removed"]


@pytest.mark.parametrize("sync_enabled", [False, True])
@pytest.mark.parametrize("auth_required", [False, True])
def test_retirement_worker_runs_independently_of_content_sync_and_auth(
    monkeypatch: pytest.MonkeyPatch, sync_enabled: bool, auth_required: bool
) -> None:
    from server.knowledge.workers import source_retirements
    from server.workers import registry

    monkeypatch.setattr(cleanup.settings, "knowledge_source_sync_enabled", sync_enabled)
    monkeypatch.setattr(cleanup.settings, "auth_required", auth_required)
    worker = next(w for w in registry.enabled_workers() if w.name == "knowledge_source_retire")
    assert worker.pass_callable is source_retirements.run_pass
    assert worker.deadline_seconds() == 60
    assert worker.interval_seconds == cleanup.settings.knowledge_source_sync_interval_seconds
    assert (
        worker.idle_interval_seconds == cleanup.settings.knowledge_source_sync_idle_interval_seconds
    )
