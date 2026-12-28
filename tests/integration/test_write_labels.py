"""A write's label from the run records, grants and label state in a real ClickHouse
(`server.memory.app.labels.label_for_write`): a run the writer may not cite is refused in
one body whatever the reason, a companion writer cites its bot's run and its write carries
the run's reads, a mirror refuses a write that stores no content, too many namespaces
refuse the write, what everyone in the org reads leaves the label and its width, the
writer's own cited run that read nothing declares content from outside Loom, a cited item
adds its namespace and a missing one nothing, and a person's write is stored unlabelled
and reads back whole."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines, namespace_labels
from server.core import ch
from server.core.datetimes import naive_utc_now
from server.core.errors import DerivationUnknownError, DerivedFromMirrorError, LabelTooWideError
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.memory.app import labels, run_reads
from server.memory.domain.labels import Claims, Evidence, LabelSet, compute, principal_of
from server.observability import run_context
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

X = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
Y = principal_of(Claims("sa:y", token_id="jti-y", is_service_account=True))
PERSON = principal_of(Claims("p1@example.com", token_id="jti-p", person="p1@example.com"))
# Read as storing no content: a content write's per-item outcome has its own cases
# (`tests/unit/test_per_item_write.py`).
EXPERIMENTAL = SimpleNamespace(
    name="knowledge.upsert",
    maturity="experimental",
    input_model=KnowledgeUpsertInput,
    stores_content=False,
    per_item_only=False,
)
MIRROR = "acl-0123456789abcdef01234567"


async def _no_machine(name: str, **_: Any) -> None:
    return None


async def _ready() -> bool:
    return True


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    connected = CHClient()
    await connected.connect()
    monkeypatch.setattr(ch, "get_client", lambda: connected)
    # The write path's modules call the module's own `get_client`.
    monkeypatch.setattr(ch, "_ch", connected)
    monkeypatch.setattr(run_context, "claimed_run", lambda: "")
    monkeypatch.setattr(run_context, "current_session_run", lambda: "")
    monkeypatch.setattr(machines, "get", _no_machine)
    run_reads._families.clear()
    yield connected
    run_reads._families.clear()
    await connected.disconnect()


async def _read(org: str, key: str, p: Any, *names: str) -> None:
    ident = run_reads.Ident(actor=p.subject)
    await run_reads.store.insert(
        [run_reads._row(org, key, "read", n, 0, "", p, ident) for n in names]
    )


async def _label(org: str, p: Any, *, run: str = "", names: tuple[str, ...] | None = None) -> Any:
    ctx = labels.WriteContext(org, "c", EXPERIMENTAL, None, p, "")
    return await labels.label_for_write(ctx, labels.Declared((), run, names))


async def test_a_run_the_writer_may_not_cite_has_one_answer(client: Any) -> None:
    org, other = unique_org("labels"), unique_org("labels")
    await run_reads.begin(other, "o0", X)
    await run_reads.begin(org, "y0", Y)
    old = run_reads._row(org, "run:x9", "begin", "", 0, "", X, run_reads.Ident(actor="sa:x"))
    old["first_read_at"] = naive_utc_now() - timedelta(days=31)
    # As it is: the store stamps `first_read_at` when it writes a record.
    await client.insert("loom.run_reads", [old])
    bodies = []
    for run in ("never-begun", "o0", "x9", "y0"):
        with pytest.raises(DerivationUnknownError) as e:
            await _label(org, X, run=run)
        bodies.append(e.value.to_detail())
    assert all(b == bodies[0] for b in bodies)
    assert bodies[0]["reason"] == "derivation_unknown" and bodies[0]["namespaces"] == []


async def test_a_companion_writer_cites_its_bots_run(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("labels")

    async def get(name: str, **_: Any) -> Any:
        return {"org": org, "companion_writer": "y"} if name == "x" else None

    monkeypatch.setattr(machines, "get", get)
    await run_reads.begin(org, "x0", X)
    await _read(org, "run:x0", X, "r1")
    assert (await run_reads.cited(org, "x0", Y)).entries == frozenset({"r1#0"})
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", _ready)
    got = await _label(org, Y, run="x0")
    assert (got.entries, got.names, got.derived_from_run) == (("r1#0",), ("r1",), "x0")


async def test_a_cited_own_run_that_read_nothing_is_external(client: Any) -> None:
    org = unique_org("labels")
    await run_reads.begin(org, "x0", X)
    got = await _label(org, X, run="x0")
    assert (got.declaration, got.entries, got.checked) == ("external", (), True)


async def test_a_mirror_read_refuses_a_write_that_stores_no_content(client: Any) -> None:
    org = unique_org("labels")
    await _read(org, "tok:jti-x::", X, "r1", MIRROR)
    with pytest.raises(DerivedFromMirrorError) as e:
        await _label(org, X)
    assert e.value.extra["namespaces"] == [MIRROR]


async def test_twenty_restricted_reads_are_too_wide(client: Any) -> None:
    org = unique_org("labels")
    names = [f"r{i:02}" for i in range(20)]
    await _read(org, "tok:jti-x::", X, *names)
    with pytest.raises(LabelTooWideError) as e:
        await _label(org, X)
    assert (e.value.extra["cause"], e.value.extra["namespaces"]) == ("width", names)


async def test_a_persons_reads_label_nothing(client: Any) -> None:
    org = unique_org("labels")
    await _read(org, "tok:jti-p::", PERSON, *(f"repo{i:02}" for i in range(20)))
    got = await _label(org, PERSON)
    assert got.checked and got.entries == ()


async def _granted_to_everyone(org: str, names: list[str]) -> None:
    """Collections of `org`, each granted to everyone in it, as collection.create and
    grants.create write them."""
    from server.core import grant_cache
    from server.identity.store import collections as collections_repo
    from server.identity.store import grants as grants_repo

    for n in names:
        await collections_repo.write(collections_repo.collection_row(org, n))
    await grant_cache.changed(org, kind=grant_cache.COLLECTIONS)
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await grants_repo.insert_rows(
        [
            {
                "org": org,
                "namespace": n,
                "subject": "everyone",
                "role": "viewer",
                "status": "active",
                "pending_role": None,
                "pending_since": None,
                "granted_at": now,
                "granted_by": "user:admin@example.com",
                "revoked_at": None,
                "expires_at": None,
                "reason": "",
                "version": time.time_ns(),
            }
            for n in names
        ]
    )


async def test_reads_everyone_in_the_org_reaches_leave_the_label(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("labels")
    everyone = [f"col-all{i:02}" for i in range(10)]
    restricted = [f"r{i:02}" for i in range(10)]
    await _granted_to_everyone(org, everyone)
    await _read(org, "tok:jti-x::", X, *everyone, *restricted)
    ctx = labels.WriteContext(org, "c", EXPERIMENTAL, None, X, "")
    facts = await labels.target_facts(ctx, [*everyone, *restricted])
    read = Evidence(
        token_run=tuple(f"{n}#0" for n in (*everyone, *restricted)), token_recorded=True
    )
    got = compute(read, facts, "bot", "service_account", max_namespaces=16, family=X.family)
    assert isinstance(got, LabelSet)
    assert got.entries == tuple(f"{n}#0" for n in restricted)
    assert got.reach_removed == tuple(f"{n}#0:everyone" for n in everyone)
    # Twenty reads, ten of them inside the width: the write is labelled with those ten.
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    monkeypatch.setattr(namespace_labels, "removals_ready", _ready)
    stored = await _label(org, X)
    assert (stored.entries, stored.reach_removed) == (got.entries, got.reach_removed)


async def test_a_persons_write_after_its_reads_is_stored_unlabelled(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import server.memory.store as memory_repo
    from server.identity.app.request_scope import request_scope
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write
    from server.operations.registry import OPERATIONS_BY_NAME

    org = unique_org("labels")
    await _read(org, "tok:jti-p::", PERSON, *(f"repo{i:02}" for i in range(20)))
    ctx = labels.WriteContext(org, "c", OPERATIONS_BY_NAME["memory.set"], None, PERSON, "")
    monkeypatch.setattr(labels.WriteContext, "current", classmethod(lambda cls, *_, **__: ctx))
    body = MemorySetInput(
        org=org,
        namespace="c",
        agent="a",
        user_id="u1",
        session_id="s1",
        memory_key="plan",
        memory_type="semantic",
        value="ship on friday",
        tags=["t"],
        confidence=0.5,
        source_resource_id="ticket-7",
    )
    out = await write.handle_memory_set_op(body)
    assert out.label_checked is True
    identity = memory_repo.Identity(
        org=org, namespace="c", agent="a", user_id="u1", session_id="s1"
    )
    row = await memory_repo.get_by_key(identity, "plan", scope=request_scope())
    assert row is not None
    sent = body.model_dump(exclude_unset=True)
    assert row.model_dump(include=set(sent)) == sent
    assert (row.memory_id, row.version) == (out.memory_id, out.version)
    assert (row.input_namespaces, row.label_set_id, row.reach_removed) == ([], 0, [])


async def test_a_cited_item_adds_its_namespace_and_a_missing_one_nothing(
    client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.store import documents as documents_repo
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app import write
    from tests.unit.document_admission import admitting

    org = unique_org("labels")
    await write.handle_memory_set(
        MemorySetInput(org=org, namespace="r1", agent="a", memory_key="k", value="v")
    )
    page = documents_repo.build_document_row(
        prior=None,
        org=org,
        namespace="r2",
        source_uri="a.md",
        title="A",
        content="# A\n",
        version=documents_repo.version_past(),
        actor="sa:x",
        source_class="first_party",
    )
    await documents_repo.insert_many([page], admission=admitting(page), over={"a.md": 0})
    cited = ("memory:r1/k", "memory:r1/gone", "knowledge:r2/a.md", "knowledge:r2/gone.md")
    ctx = labels.WriteContext(org, "c", EXPERIMENTAL, None, X, "")
    monkeypatch.setattr(namespace_labels, "label_writes_ready", _ready)
    got = await labels.label_for_write(ctx, labels.Declared(tuple(map(labels.parse_ref, cited))))
    assert got.entries == ("r1#0", "r2#0")
    missing = labels.Declared((labels.parse_ref("memory:r1/gone"),))
    got = await labels.label_for_write(ctx, missing)
    assert (got.entries, got.declaration) == ((), "external")
