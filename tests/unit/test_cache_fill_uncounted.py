"""A process keeps state past any one caller's scope in caches that whichever request
misses them fills: an org's vector index state (`index_state._state`,
`index_state.verified_states`), the fleet's lowest schema version
(`instances.fleet_state_cached`) and its other gates (`egress.egress_state`,
`decision_review.review_fleet_ready`), the replicas' starts (`warm.replicas`), the relink
worker's cursor (`graph_support.applies`), which of an org's shadows a search reads through
their copy (`shadow_copy._readable`), the serving state of an org's extractors
(`link_audits.read_index`), the key kinds an org's source profiles declare
(`key_outputs._declaring`), the namespaces of an org's entity kinds
(`namespace_ontology.kind_namespaces`, `person_kinds`), an org's namespace kinds
(`namespace_kinds`, and its Postgres snapshot, `registry_snapshots.OrgSnapshots`), an
org's code repository groups (`groups.org_groups`), the code workers' passes
(`index_status._worker_passes_from_ledger`) and the registries of every org's tracker
sources, tracker bindings and code repositories. A fill reads every namespace of the org,
every org, or every process or replica sharing the store, so it is the request's private
work: what a request counts is the same whether the cache was cold or warm and whatever
other namespaces hold.

A defect these fail on: a fill whose statements count on the request that missed the
cache, in its ledger figures or its `Server-Timing`, or carry its request id in
`log_comment`, where `cost.summary`'s compute would charge them to the caller.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.auth import machines
from server.code.app import groups, index_status
from server.code.app import reads as code_reads
from server.code.app.index import repo_registry
from server.code.store import index as code_store
from server.code.store import repo_groups
from server.core import ch as ch_module
from server.core import instances, pg, pg_registry, request_work
from server.core.schema import vector_index_ddl
from server.core.ttl_cache import clear_all
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index import warm as replica_warm
from server.identity.app import namespace_kinds, namespace_ontology
from server.identity.store import ontology as ontology_store
from server.knowledge.app import key_outputs, link_audits, shadow_copy
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import source_rules
from server.knowledge.store import sources as sources_store
from server.memory.app import decision_review, graph_support
from server.memory.domain.vector_index import MEMORY_INDEX
from server.observability import egress
from server.settings import settings
from server.tracker.app import binding, registry_sources
from server.transport.http import server_timing_header
from server.workers import status_store

ORG = "acme"
# The request's own statement: its read of the caller's namespace.
OWN_ROWS = 30
# The rows each namespace holds in a table a fill reads: state slots, sources, rules.
UNIT_ROWS = 6
REQUEST_ID = "req-1"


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

    async def pg_select(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
        self.reads += 1
        request_work.note_pg_statement(1.0)
        return [{"namespace": ns, "kind": "memory", "active": True} for ns in self.namespaces]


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


def _enforced(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(settings, "outbound_hosts_mode", "enforce")


def _tracker(monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    monkeypatch.setattr(registry_sources, "_read_rows", store.nothing)
    monkeypatch.setattr(registry_sources.sources, "set_registered", lambda _read: None)
    monkeypatch.setattr(registry_sources.qa_intel, "close_removed", lambda: None)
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
        "knowledge.search", lambda: key_outputs.declared_key_kinds(ORG, [])
    ),
    "graph_support": _Read("facts.traverse", lambda: graph_support.applies(ORG, "team-a")),
    "kind_namespaces": _Read(
        "knowledge.get", lambda: namespace_ontology.kind_namespaces(ORG, "person")
    ),
    "person_kinds": _Read("memory.list", lambda: namespace_ontology.person_kinds(ORG)),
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
}


def _cold(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every cache the reads fill, as no read had filled it."""
    clear_all()
    index_state.reset_cache()
    namespace_kinds.reset_cache()
    graph_support.forget()
    for module, name, value in (
        (decision_review, "_ready_until", 0.0),
        (binding, "_OVERRIDES_AT", -math.inf),
        (registry_sources, "_LOADED_AT", 0.0),
        (repo_registry, "_LOADED_AT", -1e12),
    ):
        monkeypatch.setattr(module, name, value)


async def _request(
    monkeypatch: pytest.MonkeyPatch, name: str, *, others: bool, warm: bool
) -> tuple[tuple[int, int, int, int], str, list[str], int]:
    """The counted work, the `Server-Timing` and the `log_comment` of each statement of one
    HTTP request of team-a's that reads its own rows and then makes the read `name`, on a
    cold cache or on one a call before it filled, and how many reads of the stores it made.
    With `others`, team-b holds rows of every store too."""
    store = _Store(["team-a", "team-b"] if others else ["team-a"])
    read = READS[name]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(index_state, "_default_client", lambda: store)
    monkeypatch.setattr(replica_warm, "_default_client", lambda: store)
    monkeypatch.setattr(replica_warm, "on_every_replica", store.replicas)
    monkeypatch.setattr(ch_module, "get_client", lambda: store)
    monkeypatch.setattr(instances, "get_client", lambda: store)
    monkeypatch.setattr(shadow_copy, "get_client", lambda: store)
    monkeypatch.setattr(machines, "fleet_at", store.fleet_at)
    monkeypatch.setattr(sources_store, "index_sources_of", store.nothing)
    monkeypatch.setattr(source_rules, "declared_key_kinds", store.declared_key_kinds)
    monkeypatch.setattr(status_store, "read_resume_cursors", store.nothing)
    monkeypatch.setattr(status_store, "pass_summaries", store.nothing)
    monkeypatch.setattr(ontology_store, "entity_kind_namespaces", store.kind_namespaces)
    monkeypatch.setattr(ontology_store, "person_kind_specs", store.person_kind_specs)
    monkeypatch.setattr(repo_groups, "groups_of_org", store.nothing)
    read.setup(monkeypatch, store)
    _cold(monkeypatch)
    if warm:
        await read.read()
        store.comments.clear()
        store.reads = 0
    bag = request_work.RequestWork()
    with (
        request_work.http_owner({}),
        request_work.bind(bag),
        ch_module.query_tag(f"{read.op} {REQUEST_ID}"),
    ):
        store.noted(OWN_ROWS)
        await read.read()
        timing = server_timing_header(5, narrowed=False)
    _cold(monkeypatch)
    work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes, bag.pg_statements)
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
    assert work == alone[0] == warm[0] == (1, OWN_ROWS, 100 * OWN_ROWS, 0)
    assert timing == alone[1] == warm[1]
    assert timing.endswith('ch;dur=1.0;desc="1 statement, 3 kB"'), timing
    own, *fill = comments
    assert own == f"{READS[name].op} {REQUEST_ID}"
    assert set(fill) <= {READS[name].comment}
