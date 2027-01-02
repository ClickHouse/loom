"""A process keeps state past any one caller's scope in caches that whichever request
misses them fills: an org's vector index state (`index_state._state`,
`index_state.verified_states`), the fleet's lowest schema version
(`instances.fleet_state_cached`) and its other gates (`egress.egress_state`,
`decision_review.review_fleet_ready`, `run_reads.unrecorded_until`), the replicas' starts
(`warm.replicas`), the relink worker's cursor (`graph_support.applies`), the patch parts of
the memory copy (`patch_parts.patch_free`), which of an org's shadows a search reads
through their copy (`shadow_copy._readable`), the serving state of an org's extractors
(`link_audits.read_index`), the key kinds an org's source profiles declare
(`key_outputs._declaring`), the namespaces of an org's entity kinds and its person kinds
within an org-wide scope (`namespace_ontology.readable_kind_namespaces`,
`readable_person_kinds`), an org's namespace kinds
(`namespace_kinds`, and its Postgres snapshot, `registry_snapshots.OrgSnapshots`), the
people who left an org's directory (`decision_owners.inactive_keys`), every org's
blacklist patterns (`blacklist_guard`), an org's code repository groups
(`groups.org_groups`), the code workers' passes
(`index_status._worker_passes_from_ledger`), the content shards
(`content_directory.registry`) and the registries of every org's tracker sources, tracker
bindings and code repositories. A fill reads every namespace of the org, every org, or
every process or replica sharing the store, so it is the request's private work: what a
request counts is the same whether the cache was cold or warm, whether another request's
fill was under way, and whatever other namespaces hold.

A defect these fail on: a fill whose statements count on the request that missed the
cache, in its ledger figures or its `Server-Timing`, or carry its request id in
`log_comment`, where `cost.summary`'s compute would charge them to the caller.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, NamedTuple

import pytest
from fastapi import HTTPException

from server.auth import machines, scim
from server.code.app import groups, index_status
from server.code.app import reads as code_reads
from server.code.app.index import repo_registry
from server.code.store import index as code_store
from server.code.store import repo_groups
from server.core import (
    background,
    content_directory,
    instances,
    pg,
    pg_generations,
    pg_registry,
    request_work,
)
from server.core import ch as ch_module
from server.core.schema import vector_index_ddl
from server.core.ttl_cache import clear_all
from server.core.vectors import patch_parts
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index import warm as replica_warm
from server.identity.app import namespace_kinds, namespace_ontology
from server.identity.store import ontology as ontology_store
from server.knowledge.app import key_outputs, link_audits, shadow_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import source_rules
from server.knowledge.store import sources as sources_store
from server.memory.app import (
    blacklist_guard,
    decision_owners,
    decision_review,
    graph_support,
    person_identity,
    run_reads,
)
from server.memory.domain.person_identity import PersonIdentity
from server.memory.domain.vector_index import MEMORY_INDEX
from server.observability import degradations, egress
from server.settings import settings
from server.tracker.app import binding, registry_sources
from server.tracker.domain import sources as tracker_sources
from server.tracker.store.source import qa_intel
from server.transport.http import server_timing_header
from server.workers import status_store

ORG = "acme"
# The request's own statement: its read of the caller's namespace.
OWN_ROWS = 30
# The rows each namespace holds in a table a fill reads: state slots, sources, rules.
UNIT_ROWS = 6
REQUEST_ID = "req-1"
# The policy generations a write captured, past what the process's checks covered.
WRITE_POLICY = {(ORG, "*"): 1, ("", "*"): 1}


class _Store:
    """The stores a fill reads, holding rows of each of `namespaces`; each statement notes
    what it read on the bound work, as the clients note a statement, and the `log_comment`
    it would send."""

    def __init__(self, namespaces: list[str]) -> None:
        self.namespaces = namespaces
        self.comments: list[str] = []
        self.reads = 0

    def noted(self, rows: int) -> None:
        request_work.note_ch_summary(
            {"read_rows": rows, "read_bytes": 100 * rows, "elapsed_ns": 1_000_000}
        )
        self.comments.append(ch_module.query_settings().get("log_comment", ""))

    def read(self) -> None:
        self.reads += 1
        self.noted(UNIT_ROWS * len(self.namespaces))

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.read()
        if sql == index_state.sql(DOCUMENT_INDEX).state:
            return [
                {"org": ORG, "namespace": ns, "slot": slot, "value": value, "detail": "{}"}
                for ns in self.namespaces
                for slot, value in ((vi.METHOD, vi.HNSW), (vi.BUILD, vi.READY))
            ]
        if sql == index_state.sql(MEMORY_INDEX).org_build_states:
            return [
                {
                    "org": ORG,
                    "namespace": ns,
                    "scope": "shared",
                    "method": vi.HNSW,
                    "build": vi.READY,
                    "build_detail": json.dumps({"model": "m", "width": 4}),
                }
                for ns in self.namespaces
            ]
        if "slot IN {slots:Array(String)}" in sql:
            return [
                {
                    "org": ORG,
                    "namespace": ns,
                    "slot": shadow_copy.SLOT,
                    "value": vi.READY,
                    "detail": json.dumps({"model": "m"}),
                    "age_ms": 0,
                }
                for ns in self.namespaces
            ]
        if "FROM loom.namespaces FINAL" in sql:
            return [{"namespace": ns, "kind": "memory", "active": 1} for ns in self.namespaces]
        if sql == patch_parts.PATCH_PARTS_SQL:
            return [{"patch_parts": 0}]
        assert "argMax(schema_version, heartbeat_at)" in sql, sql
        return [{"instance_id": "i", "schema_version": MEMORY_INDEX.scopes_migration}]

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.read()
        if sql == vector_index_ddl.DECLARED:
            return {"type_full": "vector_similarity('hnsw', 'cosineDistance', 4, 'bf16', 32, 0)"}
        assert "newest_age_ms" in sql, sql
        return {"newest_age_ms": 10**9, "later_age_ms": 10**9, "lowest_live": None}

    async def nothing(self, *_: Any, **__: Any) -> list[Any]:
        self.read()
        return []

    async def declared_key_kinds(self, org: str) -> list[tuple[str, str, str, list[str]]]:
        self.read()
        return [(ns, "src", f"s-{ns}", ["ticket"]) for ns in self.namespaces]

    async def kind_namespaces(self, *_: Any, **__: Any) -> list[str]:
        self.read()
        return list(self.namespaces)

    async def person_kind_specs(self, *_: Any, **__: Any) -> list[tuple[str, str, str]]:
        self.read()
        return [(ns, "person", "{}") for ns in self.namespaces]

    async def fleet_at(self, *_: Any, **__: Any) -> bool:
        self.read()
        return True

    async def replicas(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        self.read()
        return [{"replica": "r1", "started": 1.0}]

    async def state_values_for_keys(self, keys: list[str]) -> dict[str, dict[Any, Any]]:
        self.read()
        return {key: {} for key in keys}

    def pg_read(self) -> None:
        self.reads += 1
        request_work.note_pg_statement(1.0)

    async def pg_select(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        self.pg_read()
        return [{"namespace": ns, "kind": "memory", "active": True} for ns in self.namespaces]

    # The blacklist: a pattern of each namespace, team-b's stored under another org.
    async def version_watermark(self, **_: Any) -> tuple[int, int]:
        self.read()
        return len(self.namespaces), 1

    async def active_patterns(self, **_: Any) -> list[dict[str, Any]]:
        self.read()
        return [
            {
                "pattern_id": f"p-{ns}",
                "org": ORG if ns == "team-a" else "beta",
                "namespace": ns,
                "pattern": "forbidden",
                "pattern_type": "substring",
                "scope": "namespace",
                "reason": "r",
            }
            for ns in self.namespaces
        ]

    async def generations(self, *_: Any, **__: Any) -> dict[str, int]:
        self.pg_read()
        return {ORG: 3, **({"beta": 2} if len(self.namespaces) > 1 else {})}

    # The directory: a person of each namespace who left, and their person keys.
    async def departed(self, *_: Any) -> list[tuple[str, datetime]]:
        self.read()
        return [(f"{ns}@example.com", datetime(2026, 1, 1, tzinfo=UTC)) for ns in self.namespaces]

    async def principals(self, _org: str, emails: Any, **_: Any) -> dict[str, PersonIdentity]:
        self.read()
        return {email: PersonIdentity(keys=(f"person:{email}",)) for email in emails}

    # The content shards: the deployment's registry row, and the check that it is current.
    async def registry_row(self, *_: Any) -> dict[str, Any]:
        self.pg_read()
        return {"g": 1, "shards": [], "warehouses": []}

    async def current(self, *_: Any) -> float:
        self.pg_read()
        return time.monotonic()


class _Read:
    """A read that goes through a cache, the op whose request makes it, the `log_comment`
    of the statements of its fill, and what it needs set up beside the stores. A read that
    is not `cached` reads the store each time, as a fresh read does, and fills the cache."""

    def __init__(
        self,
        op: str,
        read: Callable[[], Awaitable[Any]],
        comment: str = "",
        setup: Callable[[pytest.MonkeyPatch, _Store], None] = lambda _m, _s: None,
        *,
        cached: bool = True,
    ) -> None:
        self.op, self.read, self.comment, self.setup = op, read, comment or op, setup
        self.cached = cached


def _postgres(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_registry, "select", store.pg_select)


def _blacklist(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(blacklist_guard, "_repo", store)
    monkeypatch.setattr(blacklist_guard, "get_client", lambda: store)
    monkeypatch.setattr(pg_generations, "kind_rows", store.generations)


def _blacklist_postgres(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    _blacklist(monkeypatch, store)
    monkeypatch.setattr(pg, "enabled", lambda: True)


def _blacklist_checked(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    """A whole load that is current: the check that comes next reads the watermark, or
    under Postgres the generations and then the orgs that moved."""
    monkeypatch.setattr(blacklist_guard, "_dirty", False)
    monkeypatch.setattr(blacklist_guard, "_loaded_at", time.monotonic())


def _blacklist_watermark(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    _blacklist(monkeypatch, store)
    _blacklist_checked(monkeypatch, store)


def _blacklist_orgs(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    _blacklist_postgres(monkeypatch, store)
    _blacklist_checked(monkeypatch, store)


def _directory(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(scim, "inactive", store.departed)
    monkeypatch.setattr(person_identity, "identify_principals", store.principals)


def _content(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(pg, "fetchrow", store.registry_row)
    monkeypatch.setattr(content_directory, "current", store.current)


def _enforced(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")


def _tracker(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(registry_sources, "_read_rows", store.nothing)
    monkeypatch.setattr(tracker_sources, "set_registered", lambda _read: None)
    monkeypatch.setattr(qa_intel, "close_removed", lambda: None)
    for name in ("_BEGUN", "_HELD_FORCED", "_FORCED_NEWEST", "_UNOPENED"):
        monkeypatch.setattr(registry_sources, name, getattr(registry_sources, name))


class _CodeRepo:
    def __init__(self, store: _Store) -> None:
        self.store = store

    def __call__(self, _ch: Any = None) -> _CodeRepo:
        return self

    async def registry_rows(self) -> list[Any]:
        return await self.store.nothing()

    async def state_values_for_keys(self, keys: list[str]) -> dict[str, dict[Any, Any]]:
        return await self.store.state_values_for_keys(keys)


def _code(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(code_store, "CodeRepo", _CodeRepo(store))
    monkeypatch.setattr(repo_registry, "set_registry_repos", lambda *_: None)


def _bindings(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(code_reads, "code_index", _CodeRepo(store))
    for name in ("_OVERRIDES", "_BRANCH_OF", "_AFTER_WRITE"):
        monkeypatch.setattr(binding, name, getattr(binding, name))


async def _every(names: list[str]) -> list[str]:
    """The gate of a caller that reads every namespace."""
    return names


READS: dict[str, _Read] = {
    "slot_values": _Read("knowledge.add", lambda: index_state.slot_values(DOCUMENT_INDEX, ORG)),
    "fresh_slot_values": _Read(
        "knowledge.add",
        lambda: index_state.fresh_slot_values(DOCUMENT_INDEX, ORG),
        cached=False,
    ),
    "verified_states": _Read(
        "memory.search", lambda: index_state.verified_states(MEMORY_INDEX, ORG)
    ),
    "whole_builds_live": _Read("memory.set", lambda: index_state.whole_builds_live(MEMORY_INDEX)),
    "replicas": _Read("memory.search", lambda: replica_warm.replicas(), replica_warm.REPLICAS_TAG),
    "shadow_copy": _Read(
        "knowledge.search",
        lambda: shadow_copy.filled(
            ORG,
            index_state.SlotValues({("team-a", shadow_copy.SLOT): vi.READY}),
            ["team-a"],
            model="m",
        ),
    ),
    "extractor_serving": _Read(
        "knowledge.links.read",
        lambda: link_audits.serving_index(ORG),
        "knowledge.extractor_serving",
    ),
    "declared_key_kinds": _Read(
        "knowledge.search",
        lambda: key_outputs.declared_key_kinds(ORG, []),
        "knowledge.source.key_kinds",
    ),
    "graph_support": _Read("facts.traverse", lambda: graph_support.applies(ORG, "team-a")),
    "kind_namespaces": _Read(
        "knowledge.get",
        lambda: namespace_ontology.readable_kind_namespaces(
            ORG, "person", ("", {}), _every, cached=True
        ),
    ),
    "person_kinds": _Read(
        "memory.list",
        lambda: namespace_ontology.readable_person_kinds(ORG, ("", {}), _every, cached=True),
    ),
    "namespace_kinds": _Read("memory.search", lambda: namespace_kinds.kind_map(ORG)),
    "namespace_kinds_postgres": _Read(
        "memory.search", lambda: namespace_kinds.kind_map(ORG), setup=_postgres
    ),
    "egress_fleet": _Read("ops.capabilities", egress.egress_state, setup=_enforced),
    "review_fleet": _Read("memory.verify", decision_review.review_fleet_ready),
    "code_groups": _Read("code.repos", lambda: groups.org_groups(ORG)),
    "code_worker_passes": _Read(
        "code.index_status", lambda: index_status._worker_passes_from_ledger()
    ),
    "code_registry": _Read("code.repos", lambda: repo_registry.refresh_db_repos(), setup=_code),
    "tracker_bindings": _Read(
        "tracker.duplicate_check", lambda: binding.refresh_overrides(), setup=_bindings
    ),
    "tracker_sources": _Read(
        "tracker.source.list", lambda: registry_sources.refresh_db_sources(), setup=_tracker
    ),
    # team-b's patterns are another org's, which the whole load reads too.
    "blacklist": _Read("memory.set", lambda: _blacklist_check(), setup=_blacklist),
    "blacklist_watermark": _Read(
        "memory.set", lambda: _blacklist_check(), setup=_blacklist_watermark
    ),
    "blacklist_postgres": _Read(
        "memory.set", lambda: _blacklist_check(), setup=_blacklist_postgres
    ),
    "blacklist_postgres_orgs": _Read(
        "memory.set", lambda: _blacklist_check(), setup=_blacklist_orgs
    ),
    # A write's check at the policy it captured, past what the process's checks covered.
    "blacklist_postgres_write": _Read(
        "memory.set", lambda: _blacklist_write(), setup=_blacklist_orgs
    ),
    "departed_owners": _Read(
        "memory.search", lambda: decision_owners.inactive_keys(ORG), setup=_directory
    ),
    "run_reads_gate": _Read("memory.record.query", lambda: run_reads.unrecorded_until()),
    "patch_parts": _Read("memory.search", lambda: patch_parts.patch_free(ch_module.get_client())),
    # The registry checks its generation on each call once the listener is stale.
    "content_registry": _Read(
        "knowledge.get", lambda: content_directory.registry(), setup=_content, cached=False
    ),
}


async def _blacklist_check() -> None:
    assert await blacklist_guard.find_match(org=ORG, namespace="team-a", value="x") is None


async def _blacklist_write() -> None:
    found = await blacklist_guard.find_match(
        org=ORG, namespace="team-a", value="x", policy=WRITE_POLICY
    )
    assert found is None


def _cold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every cache the reads fill, as no read had filled it."""
    clear_all()
    index_state.reset_cache()
    namespace_kinds.reset_cache()
    graph_support.forget()
    patch_parts.reset()
    for module, name, value in (
        (decision_review, "_ready_until", 0.0),
        (binding, "_OVERRIDES_AT", -math.inf),
        (registry_sources, "_LOADED_AT", 0.0),
        (repo_registry, "_LOADED_AT", -1e12),
        (run_reads, "_unrecorded", None),
        (blacklist_guard, "_cache", {}),
        (blacklist_guard, "_dirty", True),
        (blacklist_guard, "_cached_version", (-1, -1)),
        (blacklist_guard, "_last_version_check", 0.0),
        (blacklist_guard, "_read_again_at", 0.0),
        (blacklist_guard, "_loaded_at", 0.0),
        (blacklist_guard, "_installed", -1),
        (blacklist_guard, "_changed", {}),
        (blacklist_guard, "_pool_generations", {}),
        (blacklist_guard, "_covered", {}),
        (blacklist_guard, "_pending_hits", {}),
    ):
        monkeypatch.setattr(module, name, value)


def _stores(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    """Every read of the stores goes to `store`, under the ClickHouse authority."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(index_state, "_default_client", lambda: store)
    monkeypatch.setattr(replica_warm, "_default_client", lambda: store)
    monkeypatch.setattr(replica_warm, "on_every_replica", store.replicas)
    monkeypatch.setattr(ch_module, "get_client", lambda: store)
    monkeypatch.setattr(instances, "get_client", lambda: store)
    monkeypatch.setattr(shadow_copy, "get_client", lambda: store)
    monkeypatch.setattr(run_reads, "get_client", lambda: store)
    monkeypatch.setattr(machines, "fleet_at", store.fleet_at)
    monkeypatch.setattr(sources_store, "index_sources_of", store.nothing)
    monkeypatch.setattr(source_rules, "declared_key_kinds", store.declared_key_kinds)
    monkeypatch.setattr(status_store, "read_resume_cursors", store.nothing)
    monkeypatch.setattr(status_store, "pass_summaries", store.nothing)
    monkeypatch.setattr(ontology_store, "entity_kind_namespaces", store.kind_namespaces)
    monkeypatch.setattr(ontology_store, "person_kind_specs", store.person_kind_specs)
    monkeypatch.setattr(repo_groups, "groups_of_org", store.nothing)


async def _one_request(
    store: _Store, op: str, read: Callable[[], Awaitable[Any]]
) -> tuple[tuple[int, int, int, int], str, list[str]]:
    """One HTTP request of team-a's that reads its own rows and then makes `read`: its
    counted work, its `Server-Timing` and its degradation notes."""
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}),
        request_work.bind(bag),
        ch_module.query_tag(f"{op} {REQUEST_ID}"),
    ):
        degradations.begin()
        store.noted(OWN_ROWS)
        await read()
        timing = server_timing_header(5, narrowed=False)
        notes = degradations.current()
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.pg_statements)
    return work, timing, notes


OWN_WORK = (1, OWN_ROWS, 100 * OWN_ROWS, 0)


async def _request(
    monkeypatch: pytest.MonkeyPatch, name: str, *, others: bool, warm: bool
) -> tuple[tuple[int, int, int, int], str, list[str], int]:
    """The counted work, the `Server-Timing` and the `log_comment` of each statement of one
    HTTP request of team-a's that reads its own rows and then makes the read `name`, on a
    cold cache or on one a call before it filled, and how many reads of the stores it made.
    With `others`, team-b holds rows of every store too."""
    store = _Store(["team-a", "team-b"] if others else ["team-a"])
    read = READS[name]
    _stores(monkeypatch, store)
    _cold(monkeypatch)
    read.setup(monkeypatch, store)
    if warm:
        await read.read()
        store.comments.clear()
        store.reads = 0
    work, timing, _notes = await _one_request(store, read.op, read.read)
    _cold(monkeypatch)
    return work, timing, store.comments, store.reads


@pytest.mark.parametrize(
    "name",
    [
        # graph_support's read is stubbed in unit tests unless a case is marked
        pytest.param(name, marks=pytest.mark.relink_cursor) if name == "graph_support" else name
        for name in sorted(READS)
    ],
)
def test_a_cache_fill_counts_nothing_on_the_request_that_missed_it(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """team-a's request counts its own statement alone, whether it filled the cache with
    team-b's rows in it, filled it with team-a's alone, or found it warm: the fill's
    statements, rows and bytes depend on other namespaces and on other requests' timing.
    They carry the op alone in `log_comment`, with no request id."""
    cold = asyncio.run(_request(monkeypatch, name, others=True, warm=False))
    alone = asyncio.run(_request(monkeypatch, name, others=False, warm=False))
    warm = asyncio.run(_request(monkeypatch, name, others=True, warm=True))
    work, timing, comments, reads = cold
    # The cold request filled the cache, and the warm one read nothing.
    assert reads > 0 and (warm[3] == 0 or not READS[name].cached)
    assert work == alone[0] == warm[0] == OWN_WORK
    assert timing == alone[1] == warm[1]
    assert timing.endswith('ch;dur=1.0;desc="1 statement, 3 kB"'), timing
    own, *fill = comments
    assert own == f"{READS[name].op} {REQUEST_ID}"
    assert set(fill) <= {READS[name].comment}


def test_a_request_that_joins_a_fill_under_way_counts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two requests miss the org's departed people together: the second joins the read the
    first started (`decision_owners.inactive_keys` reads once at a time), and neither
    counts it."""
    store = _Store(["team-a", "team-b"])
    _stores(monkeypatch, store)
    _cold(monkeypatch)
    _directory(monkeypatch, store)
    started, release = asyncio.Event(), asyncio.Event()
    departed = store.departed

    async def held(*args: Any) -> list[tuple[str, datetime]]:
        started.set()
        await release.wait()
        return await departed(*args)

    monkeypatch.setattr(scim, "inactive", held)

    async def both() -> list[tuple[tuple[int, int, int, int], str, list[str]]]:
        def read() -> Awaitable[Any]:
            return decision_owners.inactive_keys(ORG)

        first = asyncio.create_task(_one_request(store, "memory.search", read))
        await started.wait()
        second = asyncio.create_task(_one_request(store, "memory.list", read))
        for _ in range(5):  # the second request reaches the read under way, and waits on it
            await asyncio.sleep(0)
        assert decision_owners._reading.running(ORG) is not None
        release.set()
        return list(await asyncio.gather(first, second))

    (first, _, _), (second, _, _) = asyncio.run(both())
    _cold(monkeypatch)
    # One read of the directory and one of the keys, which the first request's fill made.
    assert store.reads == 2
    assert first == second == OWN_WORK
    # The fill runs as the first request's, with its op alone in `log_comment`.
    assert store.comments == [
        "memory.search req-1",
        "memory.list req-1",
        "memory.search",
        "memory.search",
    ]


class _Unreadable(_Store):
    """A store whose state rows cannot be read: its client logs the failure and raises."""

    async def state_values_for_keys(self, keys: list[str]) -> dict[str, dict[Any, Any]]:
        self.read()
        logging.getLogger("server.core.ch").warning("state rows unread: timeout")
        raise TimeoutError("timeout")


def test_a_failed_fill_leaves_its_note_and_its_logs_on_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A fill that fails counts nothing either, but the request still says it degraded, and
    what the fill logged inside its private work is logged once that work ends."""
    store = _Unreadable(["team-a", "team-b"])
    _stores(monkeypatch, store)
    _cold(monkeypatch)
    _bindings(monkeypatch, store)
    caplog.set_level(logging.WARNING)
    work, timing, notes = asyncio.run(
        _one_request(store, "tracker.duplicate_check", lambda: binding.refresh_overrides())
    )
    _cold(monkeypatch)
    assert store.reads == 1
    assert work == OWN_WORK
    assert timing.endswith('ch;dur=1.0;desc="1 statement, 3 kB"'), timing
    assert notes == ["tracker: binding_overrides_unread (TimeoutError)"]
    logged = [r.getMessage() for r in caplog.records]
    assert "state rows unread: timeout" in logged
    assert any(m.startswith("qa bindings: override refresh failed") for m in logged)


class _PatternsUnread(_Store):
    """A store whose blacklist patterns cannot be read."""

    async def active_patterns(self, **_: Any) -> list[dict[str, Any]]:
        self.read()
        raise TimeoutError("timeout")


@pytest.mark.parametrize(
    ("setup", "policy"),
    [(_blacklist, None), (_blacklist_postgres, None), (_blacklist_orgs, WRITE_POLICY)],
    ids=["clickhouse", "postgres", "postgres_write"],
)
def test_a_blacklist_that_cannot_be_read_refuses_the_write_inside_a_request(
    monkeypatch: pytest.MonkeyPatch,
    setup: Callable[[pytest.MonkeyPatch, _Store], None],
    policy: dict[tuple[str, str], int] | None,
) -> None:
    """A write's check whose patterns cannot be read raises inside an HTTP request too, so
    the write refuses. A whole load that fails leaves the cache to be loaded again; a
    write's load of the orgs whose generation moved, at the policy it captured, leaves that
    policy uncovered, so the next write reads the generations again. The failed fill counts
    nothing."""
    store = _PatternsUnread(["team-a", "team-b"])
    _stores(monkeypatch, store)
    _cold(monkeypatch)
    setup(monkeypatch, store)

    async def check() -> None:
        with pytest.raises(TimeoutError):
            await blacklist_guard.enforce_on_insert(
                org=ORG, namespace="team-a", value="x", policy=policy
            )

    work, _timing, _notes = asyncio.run(_one_request(store, "memory.set", check))
    dirty, covered = blacklist_guard._dirty, dict(blacklist_guard._covered)
    _cold(monkeypatch)
    assert store.reads == 2  # the watermark or the generations, then the patterns
    assert covered == {}
    assert dirty == (policy is None)
    assert work == OWN_WORK


class _Hits(_Store):
    """A store whose patterns refuse `forbidden` in team-a, and that counts each statement
    it is sent for a pattern's hit as a statement."""

    def __init__(self, namespaces: list[str]) -> None:
        super().__init__(namespaces)
        self.hit_writes: list[str] = []

    async def execute(self, sql: str, *_: Any, **__: Any) -> None:
        self.hit_writes.append(sql)
        self.noted(0)


class _Refused(NamedTuple):
    work: tuple[int, int, int, int]
    timing: str
    # The hit writes sent before the refusal answered, and once the deferred tasks ended.
    written_before_answer: int
    written: list[str]
    comments: list[str]


def test_a_refusal_counts_the_same_whether_another_caller_was_refused_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process writes a pattern's hit count at most once an interval, from the refusal
    that finds none written, with the refusals other callers made meanwhile. That write
    runs after the refusal answers, as the refusing request's private work: team-a's
    refused write answers before any hit write and counts its own read alone, whether
    another caller's refusal of the same pattern came first or none did, so neither its
    figures nor its time tell whether another caller was refused. The write still lands,
    with the op alone in `log_comment`."""
    monkeypatch.setattr(background, "_registered_tasks", set())

    def refused(earlier: bool) -> _Refused:
        store = _Hits(["team-a"])
        _stores(monkeypatch, store)
        _cold(monkeypatch)
        _blacklist(monkeypatch, store)

        async def world() -> _Refused:
            await _blacklist_check()  # a current whole load
            if earlier:
                await blacklist_guard.note_hit("p-team-a")  # another caller's refusal
                assert await background.drain_task_sets(timeout_s=5)
            store.hit_writes.clear()
            store.comments.clear()
            before_answer = -1

            async def write() -> None:
                nonlocal before_answer
                with pytest.raises(HTTPException) as refusal:
                    await blacklist_guard.enforce_on_insert(
                        org=ORG, namespace="team-a", value="a forbidden word"
                    )
                assert refusal.value.status_code == 422
                before_answer = len(store.hit_writes)

            work, timing, _notes = await _one_request(store, "memory.set", write)
            assert await background.drain_task_sets(timeout_s=5)
            return _Refused(
                work, timing, before_answer, list(store.hit_writes), list(store.comments)
            )

        try:
            return asyncio.run(world())
        finally:
            _cold(monkeypatch)

    alone, after_another = refused(earlier=False), refused(earlier=True)
    assert alone.written_before_answer == after_another.written_before_answer == 0
    # The refusal alone in its interval writes the count once it answered; the later one
    # adds to the next write.
    assert len(alone.written) == 1
    assert alone.written[0].startswith("ALTER TABLE loom.blacklist UPDATE hit_count")
    assert after_another.written == []
    assert alone.work == after_another.work == OWN_WORK
    assert alone.timing == after_another.timing
    assert alone.comments == ["memory.set req-1", "memory.set"]
    assert after_another.comments == ["memory.set req-1"]


def test_the_shutdown_flush_waits_for_a_hit_write_still_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refusal does not wait for the hit write it starts, so the shutdown flush does: the
    write lands before the flush returns and the client goes, beside the flush's own write
    of the refusals that came after it."""
    monkeypatch.setattr(background, "_registered_tasks", set())
    _cold(monkeypatch)
    started: list[str] = []
    landed: list[tuple[str, int]] = []

    async def write(pattern_id: str, n: int) -> None:
        started.append(pattern_id)
        if len(started) == 1:  # the write the first refusal started, running at the flush
            await asyncio.sleep(0.01)
        landed.append((pattern_id, n))

    monkeypatch.setattr(blacklist_guard, "_write_hits", write)

    async def shutdown() -> list[tuple[str, int]]:
        await blacklist_guard.note_hit("p-team-a")  # starts the write
        await blacklist_guard.note_hit("p-team-a")  # left for the next write
        await asyncio.sleep(0)  # the write is sent and has not landed
        assert started == ["p-team-a"] and landed == []
        assert await blacklist_guard.flush_hits() == 1
        return list(landed)

    try:
        assert asyncio.run(shutdown()) == [("p-team-a", 1), ("p-team-a", 1)]
    finally:
        _cold(monkeypatch)
