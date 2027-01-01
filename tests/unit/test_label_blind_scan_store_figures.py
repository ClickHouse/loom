"""Namespace scans whose answers or store figures could follow a row the caller is not served.

`memory.sweep_expired` and `memory.reindex` read a namespace's own rows by its name, and
`governance.declassify`'s selection reads the target's and its shadow's rows, whatever the
caller is served. `memory.inspect`'s views, `memory.outline`'s rows by type and profile,
and the rule scans of `namespace.audit` and `namespace.validate` read a scope's names and
apply its label condition to the rows those names prune to. Either way the rows and bytes
each reads grow with a row the caller is not served, which the `ch` and `pg` parts of
`Server-Timing` and the request's ledger row would tell from no row. Each decides before
its first statement: by the scope it reads under and the org
(`request_work.withhold_store_parts_under`), or, for the declassify selection, by the org
alone (`withhold_store_parts_in`).

The answers of `memory.sweep_expired` and `memory.reindex` take only the rows the caller's
scope keeps (`label_scope.removals_and`, and under the Postgres authority the head it
holds): a hidden row is no candidate of the caller's pass and no row of a walk's page. The
audit's scan-ceiling check counts every vector row of the namespace, so it does not run for
a caller whose scope leaves rows of the namespace out.

A defect these fail on: an op whose figures differ between a world with a hidden row and
one without, one whose decision comes after a statement it counts, a sweep, reindex or
audit whose answer counts or names a row a removal hides from the caller, and a plain
filter that holds the figures back in an org with no labelled row.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

import pytest

import server.core.ch as ch_mod
import server.embedding
from server.core import label_scope, pg, request_work
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.api.models_namespace_catalog import (
    NamespaceAuditInput,
    NamespaceValidateInput,
)
from server.identity.app import namespace_audit, namespace_validate
from server.memory.api.models_admin import MemoryReindexInput
from server.memory.api.models_crud import MemorySweepExpiredInput
from server.memory.api.models_declassify import GovernanceDeclassifyInput
from server.memory.api.models_inspect import MemoryInspectInput
from server.memory.api.models_temporal import MemoryOutlineInput
from server.memory.app import declassify, extraction_policy
from server.memory.app.apply_ops import handle_memory_sweep_expired
from server.memory.app.curation import handle_memory_outline
from server.memory.app.inspect import handle_memory_inspect
from server.memory.app.ops import handle_memory_reindex
from server.memory.store import sweeps
from server.memory.store.rows import MemoryRow
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, ddl_less_vector_codec

ORG, NS = "acme", "team"
SHADOW = shadow_of(NS)
# The removal entry a row of NS carries, lapsed, which the caller does not hold.
REMOVED = "other#1:everyone"

# The scopes a reader of NS may hold: its shadow's label set 1, the namespace's rows less
# those that carry the removal the reader does not hold, and neither.
READS_A_SET = LabelScope(targets=(NS,), shadows={SHADOW: (1,)}, org=ORG)
LEAVES_REMOVED_OUT = LabelScope(targets=(NS,), unheld={NS: (REMOVED,)}, org=ORG)
PLAIN = LabelScope(targets=(NS,))


class _FiguresCH:
    """A ClickHouse client whose every statement reads one row more in the world with the
    row the caller is not served, and answers no row: the read leaves that row out after
    reading it. Each statement's summary is folded into the request as the client folds
    it, and whether the request held its figures back when it was sent is noted."""

    def __init__(self, hidden: bool) -> None:
        self.hidden = hidden
        self.held: list[bool] = []

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.held.append(request_work.store_parts_withheld())
        read = 1 + int(self.hidden)
        request_work.note_ch_summary(
            {"read_rows": read, "read_bytes": 4096 * read, "elapsed_ns": 1_000_000}
        )
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        await self.query_all(sql, params)
        return None


class _Embedder:
    model_name = "m"
    dim = 3

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[0.1, 0.2, 0.3] for _ in texts]


async def _sweep() -> Any:
    return await handle_memory_sweep_expired(
        MemorySweepExpiredInput(org=ORG, namespace=NS, dry_run=True)
    )


async def _reindex() -> Any:
    return await handle_memory_reindex(MemoryReindexInput(org=ORG, namespace=NS))


async def _inspect() -> Any:
    return await handle_memory_inspect(
        MemoryInspectInput(org=ORG, namespace=NS, subject="user", id="u1")
    )


async def _outline() -> Any:
    return await handle_memory_outline(
        MemoryOutlineInput(
            org=ORG, namespace=NS, agent="a", user_id="u1", hubs_limit=0, communities_limit=0
        )
    )


async def _audit() -> Any:
    return await namespace_audit.handle_namespace_audit(NamespaceAuditInput(org=ORG, namespace=NS))


async def _validate() -> Any:
    return await namespace_validate.handle_namespace_validate(
        NamespaceValidateInput(org=ORG, namespace=NS)
    )


async def _declassify() -> Any:
    return await declassify.handle_governance_declassify(
        GovernanceDeclassifyInput(org=ORG, namespace=NS, run="r1", drop_namespaces=["other"])
    )


Op = Callable[[], Awaitable[Any]]

# The ops that decide by the scope they read under and the org.
SCOPED: dict[str, Op] = {
    "memory.sweep_expired": _sweep,
    "memory.reindex": _reindex,
    "memory.inspect": _inspect,
    "memory.outline": _outline,
    "namespace.audit": _audit,
    "namespace.validate": _validate,
}
# The selection that reads whatever the caller is served: the org decides.
BY_ORG: dict[str, Op] = {"governance.declassify": _declassify}


@pytest.fixture(autouse=True)
def world(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ClickHouse authority, an embedder, a caller with the role to drop `other`, and
    an extraction policy no caller may read."""
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(server.embedding, "get_embedder", _Embedder)

    async def drop_set(input: Any) -> tuple[list[str], None]:
        return list(input.drop_namespaces), None

    async def facts(org: str, names: Any) -> dict[str, Any]:
        return {n: type("Facts", (), {"incarnation": 1})() for n in names}

    async def no_policy(org: str, namespace: str) -> Any:
        return extraction_policy.CallerPolicy(None, "", "")

    monkeypatch.setattr(declassify, "_drop_set", drop_set)
    monkeypatch.setattr(declassify.namespace_labels, "facts", facts)
    monkeypatch.setattr(extraction_policy, "for_caller", no_policy)


@pytest.fixture
def org_labels(monkeypatch: pytest.MonkeyPatch) -> Callable[[bool], list[str]]:
    """Install the check of whether an org may hold a labelled row, answering `possible`;
    the orgs it was asked about."""
    asked: list[str] = []

    def install(possible: bool) -> list[str]:
        async def check(org: str) -> bool:
            asked.append(org)
            return possible

        monkeypatch.setattr(label_scope, "_labels_possible", check)
        return asked

    return install


@pytest.fixture
def scope_of(monkeypatch: pytest.MonkeyPatch) -> Callable[[LabelScope], None]:
    """Install a loader whose scope is the one given, on the targets asked."""

    def install(found: LabelScope) -> None:
        async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
            return dataclasses.replace(found, targets=targets)

        monkeypatch.setattr(label_scope, "_loader", load)

    return install


@contextmanager
def _request() -> Iterator[request_work.RequestWork]:
    """An HTTP request's context and its bag, as the transports bind them."""
    with request_work.http_owner({}):
        yield request_work.begin()


async def _timing(
    op: Op, monkeypatch: pytest.MonkeyPatch, *, hidden: bool
) -> tuple[str, list[bool]]:
    """`Server-Timing` of a request that ran `op` in the world with or without the row the
    caller is not served, and whether the figures were held back at each statement."""
    ch = _FiguresCH(hidden)
    # The reports name the client as they import it.
    for module in (ch_mod, namespace_audit, namespace_validate):
        monkeypatch.setattr(module, "get_client", lambda: ch)
    with _request():
        await op()
        timing = server_timing_header(1, narrowed=False)
    return timing, ch.held


@pytest.mark.parametrize("scope", [READS_A_SET, LEAVES_REMOVED_OUT], ids=["a set", "a removal"])
@pytest.mark.parametrize("name", sorted(SCOPED))
async def test_a_row_the_scope_leaves_out_leaves_the_figures_as_no_row(
    name: str,
    scope: LabelScope,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under a scope that leaves a row out, the request's `Server-Timing` is the same with
    and without that row, decided before its first statement, even where this replica's
    check of the org has seen no labelled row yet."""
    org_labels(False)
    scope_of(scope)
    alone, alone_held = await _timing(SCOPED[name], monkeypatch, hidden=False)
    beside, beside_held = await _timing(SCOPED[name], monkeypatch, hidden=True)
    assert alone == beside == "app;dur=1"
    assert alone_held and all(alone_held) and all(beside_held)


@pytest.mark.parametrize("name", sorted(SCOPED))
@pytest.mark.parametrize(
    ("possible", "withheld"),
    [(True, True), (False, False)],
    ids=["an org that may hold a labelled row", "an org that holds none"],
)
async def test_the_plain_filter_decides_by_the_org_check(
    name: str,
    possible: bool,
    withheld: bool,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plain filter names no shadow, but a granule at the edge of the namespace's rows
    can hold rows of a derived shadow sorted beside it: the figures are held back where the
    org may hold a labelled row, and kept where it holds none."""
    asked = org_labels(possible)
    scope_of(PLAIN)
    timing, held = await _timing(SCOPED[name], monkeypatch, hidden=True)
    assert held and all(h is withheld for h in held)
    assert ("ch;" in timing) is not withheld
    assert set(asked) == {ORG}


@pytest.mark.parametrize("scope", [PLAIN, READS_A_SET], ids=["the plain filter", "a set"])
async def test_the_declassify_selection_decides_by_the_org(
    scope: LabelScope,
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The selection reads the target's and its shadow's rows that carry a dropped entry
    whatever the caller is served, and passes over the others: in an org that may hold a
    labelled row, whatever the caller's scope, its figures are the same with and without
    a row the caller is not served."""
    org_labels(True)
    scope_of(scope)
    alone, alone_held = await _timing(BY_ORG["governance.declassify"], monkeypatch, hidden=False)
    beside, beside_held = await _timing(BY_ORG["governance.declassify"], monkeypatch, hidden=True)
    assert alone == beside == "app;dur=1"
    assert alone_held and all(alone_held) and all(beside_held)


async def test_the_declassify_selection_keeps_its_figures_in_an_org_with_no_label(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = org_labels(False)
    scope_of(PLAIN)
    timing, held = await _timing(BY_ORG["governance.declassify"], monkeypatch, hidden=True)
    assert held and not any(held) and "ch;" in timing
    assert set(asked) == {ORG}


# --- The answers of the sweep and the reindex, on clickhouse-local ----------------------

_MEMORY = (
    "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
    "memory_id, value, memory_type, version, status, actor, created_at, expires_at, "
    "reach_removed) VALUES "
)
# Two rows of NS due for expiry, k2 first, and one that a removal entry hides from the
# caller, due before both, so it would be the first candidate. The newest is written first.
_DUE = (
    _MEMORY + f"('{ORG}', '{NS}', 'a', '-', '-', 'k1', generateUUIDv4(), '\"one\"', "
    "'semantic', 3, 'active', 'human:bo', '2026-01-03 00:00:00', '2026-01-05 00:00:00', []), "
    f"('{ORG}', '{NS}', 'a', '-', '-', 'k2', generateUUIDv4(), '\"two\"', "
    "'semantic', 2, 'active', 'human:bo', '2026-01-02 00:00:00', '2026-01-04 00:00:00', [])"
)
_HIDDEN_DUE = (
    _MEMORY + f"('{ORG}', '{NS}', 'a', '-', '-', 'hidden', generateUUIDv4(), '\"three\"', "
    "'semantic', 1, 'active', 'human:ana', '2026-01-01 00:00:00', '2026-01-02 00:00:00', "
    f"['{REMOVED}'])"
)
_TABLES = ("CREATE DATABASE IF NOT EXISTS loom", ddl("memory"), ddl("namespaces"))


def _local(*rows: str) -> LocalCH:
    return LocalCH(*_TABLES, ddl_less_vector_codec("memory_embeddings"), *rows)


needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


@needs_clickhouse
async def test_the_sweep_s_answer_counts_and_names_only_rows_its_caller_is_served(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dry run of one row's limit answers the same whether or not a row the caller is not
    served is due before it: the hidden row takes no slot, and no count or sample names
    it."""
    org_labels(True)
    scope_of(LEAVES_REMOVED_OUT)
    answers = {}
    for case, rows in {"no row": [_DUE], "a hidden row": [_DUE, _HIDDEN_DUE]}.items():
        local = _local(*rows)
        monkeypatch.setattr(ch_mod, "get_client", lambda local=local: local)
        out = await handle_memory_sweep_expired(
            MemorySweepExpiredInput(org=ORG, namespace=NS, limit=1, dry_run=True)
        )
        answers[case] = out.model_dump()
    assert answers["a hidden row"] == answers["no row"]
    assert answers["no row"]["tombstoned"] == 1
    assert [s["memory_key"] for s in answers["no row"]["sample"]] == ["k2"]


@needs_clickhouse
async def test_the_worker_s_pass_still_reads_every_due_row() -> None:
    """With no scope, as the worker passes it, the read takes the row a removal hides too."""
    local = _local(_DUE, _HIDDEN_DUE)
    rows = await sweeps.find_expired_candidates(
        org_filter=ORG, namespace_filter=NS, refused=(), ch=local
    )
    assert sorted(r.memory_key for r in rows) == ["hidden", "k1", "k2"]


# A row of NS, due first, that carries no removal in ClickHouse; the Postgres authority
# holds a newer version of its key that carries the removal, still due.
_MOVED_ON = (
    _MEMORY + f"('{ORG}', '{NS}', 'a', '-', '-', 'moved', generateUUIDv4(), '\"four\"', "
    "'semantic', 1, 'active', 'human:ana', '2026-01-01 00:00:00', '2026-01-02 00:00:00', [])"
)


async def _authority_heads(rows: list[MemoryRow]) -> list[MemoryRow | None]:
    """The Postgres authority's heads: the version read, but for `moved`, whose head is a
    newer version that carries the removal."""
    return [
        r.model_copy(update={"version": r.version + 1, "reach_removed": [REMOVED]})
        if r.memory_key == "moved"
        else r
        for r in rows
    ]


@needs_clickhouse
async def test_under_the_postgres_authority_a_hidden_newer_head_is_no_candidate(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse's row of a key can trail the authority's head, a newer version that a
    removal hides from the caller: the sweep's answer counts and names that key no more
    than one that does not exist."""
    org_labels(True)
    scope_of(LEAVES_REMOVED_OUT)
    monkeypatch.setattr("server.memory.store.authority_heads", _authority_heads)
    answers = {}
    for case, rows in {"no row": [_DUE], "a hidden head": [_DUE, _MOVED_ON]}.items():
        local = _local(*rows)
        monkeypatch.setattr(ch_mod, "get_client", lambda local=local: local)
        out = await handle_memory_sweep_expired(
            MemorySweepExpiredInput(org=ORG, namespace=NS, dry_run=True)
        )
        answers[case] = out.model_dump()
    assert answers["a hidden head"] == answers["no row"]
    assert (answers["no row"]["scanned"], answers["no row"]["moved_skipped"]) == (2, 0)
    assert sorted(s["memory_key"] for s in answers["no row"]["sample"]) == ["k1", "k2"]


_VECTOR = (
    "INSERT INTO loom.memory_embeddings (org, namespace, agent, user_id, session_id, scope, "
    "memory_key, embedding_model, content_excerpt, embedding_dim, version, created_at, "
    "reach_removed) VALUES "
)
# Each memory's vector of the model, its excerpt holding an escape (`\\u00e9`), so the
# walk's second part takes it.
_VECTORS = (
    _VECTOR + f"('{ORG}', '{NS}', 'a', '-', '-', 'private', 'k1', 'm', '\"caf\\\\u00e9\"', 3, "
    "3, '2026-01-03 00:00:00', []), "
    f"('{ORG}', '{NS}', 'a', '-', '-', 'private', 'k2', 'm', '\"caf\\\\u00e9\"', 3, "
    "2, '2026-01-02 00:00:00', [])"
)
_HIDDEN_VECTOR = (
    _VECTOR + f"('{ORG}', '{NS}', 'a', '-', '-', 'private', 'hidden', 'm', "
    f"'\"caf\\\\u00e9\"', 3, 1, '2026-01-01 00:00:00', ['{REMOVED}'])"
)


@needs_clickhouse
@pytest.mark.parametrize(
    ("force", "rows", "hidden"),
    [(True, [_DUE], [_HIDDEN_DUE]), (False, [_DUE, _VECTORS], [_HIDDEN_DUE, _HIDDEN_VECTOR])],
    ids=["the memories", "the escaped vectors"],
)
async def test_the_reindex_walk_reads_only_rows_its_caller_is_served(
    force: bool, rows: list[str], hidden: list[str]
) -> None:
    """Each page of the walk, and where it ends, is the same whether or not a row the
    caller is not served is beside the rows it reads: the first part's memories and the
    second part's vectors alike."""
    walks = {}
    for case, setup in {"no row": rows, "a hidden row": rows + hidden}.items():
        local = _local(*setup)
        after = None if force else sweeps.ReindexPosition(sweeps.DOCUMENT_WALK, "", "", "", "")
        pages = []
        for _ in range(4):
            page, after = await sweeps.find_memories_to_reindex(
                ORG,
                NS,
                embedding_model="m",
                force=force,
                limit=1,
                label=LEAVES_REMOVED_OUT,
                after=after,
                ch=local,
            )
            pages.append(([r["memory_key"] for r in page], after))
            if after is None:
                break
        walks[case] = pages
    assert walks["a hidden row"] == walks["no row"]
    assert [keys for keys, _ in walks["no row"]] == [["k1"], ["k2"], []]


async def _walk(local: LocalCH, *, limit: int) -> list[tuple[list[str], Any]]:
    """The pages of the walk's second part under `LEAVES_REMOVED_OUT`, and where each ends."""
    after = sweeps.ReindexPosition(sweeps.DOCUMENT_WALK, "", "", "", "")
    pages: list[tuple[list[str], Any]] = []
    for _ in range(6):
        page, after = await sweeps.find_memories_to_reindex(
            ORG,
            NS,
            embedding_model="m",
            force=False,
            limit=limit,
            label=LEAVES_REMOVED_OUT,
            after=after,
            ch=local,
        )
        pages.append(([r["memory_key"] for r in page], after))
        if after is None:
            return pages
    raise AssertionError("the walk did not end")


# The hidden memory's vector, carrying no removal: one written before the removal reached
# its memory row.
_UNMARKED_VECTOR = (
    _VECTOR + f"('{ORG}', '{NS}', 'a', '-', '-', 'private', 'hidden', 'm', "
    "'\"caf\\\\u00e9\"', 3, 1, '2026-01-01 00:00:00', [])"
)


@needs_clickhouse
async def test_the_walk_takes_no_hidden_memory_whose_vector_lacks_the_removal() -> None:
    """A hidden memory whose vector row does not carry its removal: the vector takes its
    place in the window and a page, so where a page ends follows it, but no page holds the
    memory and the rows walked are those of the world without it."""
    walks = {
        case: await _walk(_local(*rows), limit=1)
        for case, rows in {
            "no row": [_DUE, _VECTORS],
            "a hidden row": [_DUE, _VECTORS, _HIDDEN_DUE, _UNMARKED_VECTOR],
        }.items()
    }
    keys = {case: [k for page, _ in pages for k in page] for case, pages in walks.items()}
    assert keys["a hidden row"] == keys["no row"] == ["k1", "k2"]
    assert [page for page, _ in walks["no row"]] == [["k1"], ["k2"], []]
    # The page boundaries follow the unmarked vector: its slot comes back empty.
    assert [page for page, _ in walks["a hidden row"]] == [[], ["k1"], ["k2"], []]


@needs_clickhouse
async def test_the_window_counts_no_vector_its_caller_is_not_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window's end is read without `FINAL`: under the removal term a hidden key's
    vector takes no place in it, so the window ends where it ends without that key, and
    so do the pages."""
    monkeypatch.setattr(sweeps, "_DOCUMENT_WINDOW", 2)
    walks = {
        case: await _walk(_local(*rows), limit=10)
        for case, rows in {
            "no row": [_DUE, _VECTORS],
            "a hidden row": [_DUE, _VECTORS, _HIDDEN_DUE, _HIDDEN_VECTOR],
        }.items()
    }
    assert walks["a hidden row"] == walks["no row"]
    assert [page for page, _ in walks["no row"]] == [["k1", "k2"], []]


_CEILING = "namespace_over_scan_ceiling"


async def _ceiling(local: LocalCH) -> tuple[list[dict[str, Any]], list[str]]:
    """The audit's scan-ceiling finding, if it runs, and the report's skipped lines."""
    audit = await namespace_audit.new_audit(NamespaceAuditInput(org=ORG, namespace=NS), ch=local)
    codes = [c for c in audit.codes() if c == _CEILING]
    await namespace_audit.run_checks(audit, codes, summary_steps=())
    return [f.model_dump() for f in audit.findings], audit.rules.skipped


@needs_clickhouse
async def test_the_audit_s_scan_ceiling_check_counts_no_row_its_caller_is_not_served(
    org_labels: Callable[[bool], list[str]],
    scope_of: Callable[[LabelScope], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check counts every vector row of the namespace, as the write's flag does: under
    a scope that leaves rows of it out the check does not run, the same with and without
    a hidden row, and says so in `skipped`. A scope that keeps every row still gets the
    count."""
    org_labels(True)
    monkeypatch.setattr(settings, "namespace_scan_ceiling_rows", 1)
    scope_of(LEAVES_REMOVED_OUT)
    reports = {
        case: await _ceiling(_local(*rows))
        for case, rows in {
            "no row": [_VECTORS],
            "a hidden row": [_VECTORS, _HIDDEN_VECTOR],
        }.items()
    }
    assert reports["a hidden row"] == reports["no row"] == ([], [f"{_CEILING}: label_scoped"])
    scope_of(PLAIN)
    findings, skipped = await _ceiling(_local(_VECTORS))
    assert [(f["code"], f["count"], f["population"]) for f in findings] == [(_CEILING, 1, 2)]
    assert skipped == []
