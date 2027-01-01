"""The apply of a shipped index (`server.code.app.index.paths_apply`) and its worker.

A staged batch of path snapshots is merged into the entry's index tables through the
key-diffs the built-in ingest uses: the rows are this deployment's (its org, namespace,
label and versions), a chunk that only moved keeps its vector, a chunk the entry lacks is
embedded here, a row the snapshot lacks is tombstoned, and a replay writes no row. A
batch larger than a pass continues at its cursor, a delta applies only on its base and
at the extractor stamps and row-shaping settings the entry records, and what a failure
leaves depends on whether it clears on its own."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import gzip
import json
import time
import uuid
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import paths_ingest
from server.code.app.index import bootstrap, erasing, repo_registry
from server.code.app.index import paths_apply as apply
from server.code.domain.extract.extractor_stamp import (
    LANGUAGE_FAMILIES,
    STAGES,
    extractor_stamp,
    language_stamps,
    stage_stamps,
)
from server.code.domain.extract.lang_reference import (
    UNEMBEDDED_BY_DESIGN,
    UNEMBEDDED_EMBED_EXCLUDE,
)
from server.code.domain.index import path_snapshot as fmt
from server.code.domain.index import repos, tier_health
from server.code.domain.index import state as index_state
from server.code.store.index import build_row
from server.code.workers import paths_apply as worker
from server.core import org_registry
from server.core.ch import sequential_reads_active
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendTimeoutError, BackendUnavailableError, ValidationError
from server.llm import customer
from server.settings import settings
from tests.unit import code_paths_kit as kit
from tests.unit.claims_fake import FakeLockTable
from tests.unit.clock_fake import ManualClock, idle_time

ORG, NS, MODEL = kit.ORG, kit.NS, kit.MODEL
A, B, C = "a" * 40, "b" * 40, "c" * 40
TABLES = (
    "code_files",
    "code_chunks",
    "code_symbols",
    "code_edges",
    "code_call_sites_unresolved",
    "code_caller_guards",
    "code_test_facets",
    "code_contract_facets",
)


class _Embedder:
    """Records the texts it is asked to embed; `down` makes every call fail."""

    model_name = MODEL

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.down = False

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.texts.extend(texts)
        if self.down:
            raise RuntimeError("the provider is down")
        return [[float(len(t)), 0.5] for t in texts]


class _Clock:
    """`time` for the apply: the budget check reads `monotonic`, which stays at 0 for
    `rounds` checks and is past every budget after."""

    def __init__(self) -> None:
        self.rounds: float = float("inf")
        self.checks = 0

    def monotonic(self) -> float:
        self.checks += 1
        return 0.0 if self.checks <= self.rounds else 1e12

    def time(self) -> float:
        return time.time()

    def allow(self, rounds: float) -> None:
        self.rounds, self.checks = rounds, 0


class _Budget:
    """`time` for the worker: `monotonic` is 0 until `spent` is set, and past every
    budget after."""

    spent = False

    def monotonic(self) -> float:
        return 1e12 if self.spent else 0.0


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """One externally indexed entry, acme/code-x, over an in-memory repository: no
    namespace is being erased, no org is switched off, the lease table is free, the
    registry is not read (`read_registry` is the function that reads it), and the apply
    embeds with `embedder` (none: stubs)."""
    entries = [
        {"org": ORG, "namespace": NS, "repo": "acme/x", "indexer": "external"},
        {"org": ORG, "namespace": "code-here", "repo": "acme/here"},
    ]
    for name, value in {
        "code_intel_enabled": True,
        "code_self_service_enabled": False,  # the operator's entries alone
        "code_repos_json": json.dumps(entries),
        "code_repo": "",
        "code_paths_apply_enabled": True,
    }.items():
        monkeypatch.setattr(settings, name, value)
    env = SimpleNamespace(
        store=kit.MemoryStore(),
        embedder=None,
        erased=set(),
        switched_off=set(),
        registered=[],
        clock=_Clock(),
        locks=FakeLockTable(),
        read_registry=repo_registry.refresh_db_repos,
    )

    async def being_erased(org: str, ns: str, since: int | None = None) -> bool:
        return (org, ns) in env.erased

    async def switched_off_orgs() -> frozenset[str]:
        return frozenset(env.switched_off)

    async def ensure_registered(cfg: Any) -> bool:
        env.registered.append(cfg.label)
        return False

    async def refresh_db_repos() -> None:
        return None

    monkeypatch.setattr(erasing, "being_erased", being_erased)
    monkeypatch.setattr(customer, "switched_off_orgs", switched_off_orgs)
    monkeypatch.setattr(worker, "ensure_registered", ensure_registered)
    monkeypatch.setattr(worker, "CodeRepo", lambda: env.store)
    monkeypatch.setattr("server.code.app.index.repo_registry.refresh_db_repos", refresh_db_repos)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: _Embedder())
    monkeypatch.setattr(apply, "bootstrap_embedder", lambda: env.embedder)
    monkeypatch.setattr(apply, "time", env.clock)
    monkeypatch.setattr("server.core.ch.get_client", lambda: env.locks)
    yield env
    bootstrap.reset_embed_breaker()  # a test that stubbed every chunk opened it


def _cfg(ns: str = NS) -> Any:
    cfg = repos.repo_for_namespace(ORG, ns)
    assert cfg is not None
    return cfg


def _variant(cfg: Any, **changes: Any) -> Any:
    """The entry with other settings, as an operator would configure it."""
    return dataclasses.replace(cfg, **changes)


def _id(n: int) -> str:
    return str(uuid.UUID(int=n))


def _ship(env: Any, n: int, records: list[fmt.PathSnapshot], **overrides: Any) -> str:
    """Stage batch `n` holding `records`, as an upload leaves it: a complete snapshot at
    commit C unless the overrides name a `base_sha` or another `commit_sha`."""
    at = overrides.pop("at", n)
    part_chars = overrides.pop("part_chars", fmt.MAX_PART_CHARS)
    cfg = overrides.pop("cfg", None) or _cfg()
    head, payloads = kit.parts(records, cfg=cfg, part_chars=part_chars, **overrides)
    env.store.stage(_id(n), head, payloads, at=at)
    return _id(n)


async def _apply(env: Any, batch_id: str, **kw: Any) -> str:
    cfg = kw.pop("cfg", None) or _cfg()
    batch = await env.store.get_paths_batch(ORG, NS, batch_id)
    return await apply.apply_batch(env.store, cfg, batch, stop_after=1.0, **kw)


def _file(path: str, *names: str, commit: str = C, shift: int = 0) -> fmt.PathSnapshot:
    """A path holding one two-line function per name, the first `shift` lines down."""
    record = kit.snapshot(path, *((n, f"def {n}():\n    return '{n}'\n") for n in names))
    moved = [
        c.model_copy(
            update={
                "start_line": c.start_line + shift,
                "end_line": c.end_line + shift,
                "indexed_commit": commit,
            }
        )
        for c in record.chunks
    ]
    symbols = [
        s.model_copy(
            update={
                "start_line": s.start_line + shift,
                "end_line": s.end_line + shift,
                "indexed_commit": commit,
            }
        )
        for s in record.symbols
    ]
    assert record.file is not None
    file = record.file.model_copy(update={"indexed_commit": commit, "loc": record.file.loc + shift})
    return record.model_copy(update={"chunks": moved, "symbols": symbols, "file": file})


async def _shipped_back(store: kit.MemoryStore, path: str) -> fmt.PathSnapshot:
    """The path's live rows read as an indexer instance reads its own, as a record."""
    (file,) = await store.live_files_for_path(ORG, NS, path)
    return fmt.record_of(
        path,
        file,
        await store.live_chunks_for_path(ORG, NS, path, MODEL),
        await store.live_symbols_for_path(ORG, NS, path, "treesitter"),
        await store.live_edges_for_path(ORG, NS, path, "treesitter"),
        await store.live_call_misses_for_path(ORG, NS, path),
        await store.live_call_guards_for_path(ORG, NS, path),
        await store.live_facets_for_path(ORG, NS, path),
        await store.live_contracts_for_path(ORG, NS, path),
    )


def _health(env: Any) -> tier_health.TierHealth | None:
    value = env.store.state_of(ORG, NS).get("tier_health:ingest", ("", ""))[0]
    return tier_health.parse("ingest", value)


# -- one path snapshot ------------------------------------------------------------------


async def test_a_new_path_is_written_to_the_eight_tables_as_this_deployments_rows(
    env: Any,
) -> None:
    record = kit.store_record()  # built from another instance's rows, under its own org
    counters: dict[str, int] = {}
    assert await _apply(env, _ship(env, 1, [record]), counters=counters) == "applied"

    store = env.store
    for table in TABLES:
        (row,) = store.live(table, ORG, NS)
        assert (row["org"], row["namespace"], row["path"]) == (ORG, NS, kit.PATH), table
        assert row["version"] > 0 and row["created_at"] is not None, table
    (chunk,) = store.live("code_chunks", ORG, NS)
    # the served label, and a stub without an embedder
    assert chunk["embedding_model"] == MODEL
    assert (chunk["embedding"], chunk["embedding_dim"], chunk["embed_attempts"]) == ([], 0, 0)
    assert chunk["embed_last_error"] == ""
    assert store.live("code_symbols", ORG, NS)[0]["tier"] == "treesitter"
    assert store.live("code_edges", ORG, NS)[0]["tier"] == "treesitter"
    # every shipped column is the record's: a chunk's doc lines, and the commit each row
    # was indexed at, a contract fact's too
    assert chunk["doc_lines"] == record.chunks[0].doc_lines == [1]
    assert chunk["indexed_commit"] == record.chunks[0].indexed_commit
    (contract,) = store.live("code_contract_facets", ORG, NS)
    assert contract["indexed_commit"] == record.contracts[0].indexed_commit == kit.BASE
    assert await _shipped_back(store, kit.PATH) == record
    assert counters == {"paths": 1, "embedded": 0, "embed_stubs": 1}

    batch = store.batch(_id(1))
    assert (batch["status"], batch["paths_applied"], batch["error"]) == ("applied", 1, "")
    assert batch["applied_at"] is not None and batch["created_at"] is not None


async def test_a_snapshot_retags_a_chunk_without_embedding_it_again(env: Any) -> None:
    env.embedder = _Embedder()
    path = "src/a.py"
    record = _file(path, "f", "g", commit=A)
    assert await _apply(env, _ship(env, 1, [record], commit_sha=A)) == "applied"
    asked, written = len(env.embedder.texts), len(env.store.written("code_chunks"))
    updated = _file(path, "f", "g", commit=B)
    # One symbol changed identity. Neither function body moved.
    replacement = "s:revised"
    updated.chunks[0].symbol_ids[:] = [replacement]
    updated.symbols[0] = updated.symbols[0].model_copy(update={"symbol_id": replacement})
    updated.chunks[1] = record.chunks[1]
    updated.symbols[1] = record.symbols[1]
    delta = _ship(env, 2, [updated], commit_sha=B, base_sha=A)
    assert await _apply(env, delta) == "applied"
    assert len(env.embedder.texts) == asked
    (changed,) = env.store.written("code_chunks")[written:]
    assert changed["symbol_ids"] == [replacement] and changed["embedding"]
    actual = await _shipped_back(env.store, path)
    # Replacing a symbol key changes insertion order in the in-memory store.
    actual.symbols.sort(key=lambda s: s.qualified_name)
    assert actual == updated


async def test_a_moved_chunk_keeps_its_vector_and_gets_its_new_span(env: Any) -> None:
    env.embedder = _Embedder()
    first = _ship(env, 1, [_file("src/a.py", "f", "g", commit=A)], commit_sha=A)
    assert await _apply(env, first) == "applied"
    before = {r["scope"]: r for r in env.store.live("code_chunks", ORG, NS)}
    assert before["f"]["embedding"] and before["f"]["embedding_dim"] == 2
    asked, written = len(env.embedder.texts), len(env.store.written("code_chunks"))

    # a line was added above both functions: the same chunks, one line down, at commit B
    moved = _file("src/a.py", "f", "g", commit=B, shift=1)
    delta = _ship(env, 2, [moved], commit_sha=B, base_sha=A)
    assert await _apply(env, delta) == "applied"
    assert len(env.embedder.texts) == asked, "a chunk that only moved is not embedded again"
    after = {r["scope"]: r for r in env.store.live("code_chunks", ORG, NS)}
    rewritten = env.store.written("code_chunks")[written:]
    assert sorted(r["scope"] for r in rewritten) == ["f", "g"]
    for scope, row in after.items():
        was = before[scope]
        assert row["version"] > was["version"]
        span = {"start_line": was["start_line"] + 1, "end_line": was["end_line"] + 1}
        assert row == was | span | {"indexed_commit": B, "version": row["version"]}
    assert await _shipped_back(env.store, "src/a.py") == moved


async def test_a_row_the_snapshot_lacks_is_tombstoned_and_a_deleted_path_is_retired(
    env: Any,
) -> None:
    first = [_file("src/a.py", "f", "g", commit=A), kit.store_record()]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"
    assert len(env.store.live("code_chunks", ORG, NS, path="src/a.py")) == 2

    # `g` left the file, and the other file was deleted
    delta = [_file("src/a.py", "f", commit=A), fmt.deleted_record(kit.PATH)]
    assert await _apply(env, _ship(env, 2, delta, commit_sha=B, base_sha=A)) == "applied"
    assert [r["scope"] for r in env.store.live("code_chunks", ORG, NS)] == ["f"]
    assert [r["name"] for r in env.store.live("code_symbols", ORG, NS)] == ["f"]
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == ["src/a.py"]
    for table in ("code_edges", "code_call_sites_unresolved", "code_caller_guards"):
        assert env.store.live(table, ORG, NS) == [], table
    assert env.store.live("code_test_facets", ORG, NS) == []
    assert env.store.live("code_contract_facets", ORG, NS) == []
    # the tombstones mirror the rows they retire
    gone = [r for r in env.store.written("code_chunks") if r["tombstoned_at"] is not None]
    assert sorted(r["scope"] for r in gone) == ["add", "g"]
    assert all(r["content"] and r["org"] == ORG for r in gone)


async def test_a_contract_fact_a_delta_drops_is_tombstoned(env: Any) -> None:
    """A path's contract facts are reconciled as its test facets are: one the path's
    next record lacks is tombstoned, and one it keeps stays with its row's commit."""
    record = kit.store_record()
    kept = record.contracts[0]
    dropped = kept.model_copy(update={"name": "POST /v1/sum", "ordinal": 1})
    first = record.model_copy(update={"contracts": [kept, dropped]})
    assert await _apply(env, _ship(env, 1, [first], commit_sha=A)) == "applied"
    names = sorted(r["name"] for r in env.store.live("code_contract_facets", ORG, NS))
    assert names == ["GET /v1/sum", "POST /v1/sum"]

    later = record.model_copy(update={"contracts": [kept]})
    assert await _apply(env, _ship(env, 2, [later], commit_sha=B, base_sha=A)) == "applied"
    (live,) = env.store.live("code_contract_facets", ORG, NS)
    assert (live["name"], live["indexed_commit"]) == ("GET /v1/sum", kept.indexed_commit)
    (gone,) = [
        r for r in env.store.written("code_contract_facets") if r["tombstoned_at"] is not None
    ]
    assert (gone["org"], gone["path"], gone["name"]) == (ORG, kit.PATH, "POST /v1/sum")


@pytest.mark.parametrize("how", ["a delta deletes it", "a complete snapshot omits it"])
async def test_a_path_that_leaves_the_index_keeps_no_facet_row(env: Any, how: str) -> None:
    """The apply retires a deleted path, and a path a complete snapshot no longer lists,
    through `tombstone_file`, which takes its test and contract facet rows with its
    other rows."""
    first = [kit.store_record(), _file("src/a.py", "f", commit=A)]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"
    assert [r["name"] for r in env.store.live("code_test_facets", ORG, NS)] == ["no-fasttest"]
    assert [r["name"] for r in env.store.live("code_contract_facets", ORG, NS)] == ["GET /v1/sum"]

    if how == "a delta deletes it":
        batch_id = _ship(env, 2, [fmt.deleted_record(kit.PATH)], commit_sha=B, base_sha=A)
    else:
        batch_id = _ship(env, 2, [_file("src/a.py", "f", commit=A)], commit_sha=B)
    assert await _apply(env, batch_id) == "applied"
    for table in TABLES:
        assert env.store.live(table, ORG, NS, path=kit.PATH) == [], table
    (gone,) = [r for r in env.store.written("code_test_facets") if r["tombstoned_at"] is not None]
    assert (gone["org"], gone["path"], gone["name"]) == (ORG, kit.PATH, "no-fasttest")
    (contract,) = [
        r for r in env.store.written("code_contract_facets") if r["tombstoned_at"] is not None
    ]
    assert (contract["path"], contract["name"]) == (kit.PATH, "GET /v1/sum")
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == ["src/a.py"]


@pytest.mark.parametrize("how", ["a complete snapshot omits them", "a delta deletes them"])
async def test_a_retired_paths_file_row_is_written_after_its_rounds_other_rows(
    env: Any, how: str
) -> None:
    """A complete snapshot finds the paths it has still to retire by their live file
    rows. A round writes its tables one after another, and an insert that fails drops
    the tables behind it. So the file rows of the paths a round retires are written
    after every other row of the round has landed: a round that fails tombstones none
    of them, and the next pass finds the paths and retires what is left."""
    kept = _file("src/keep.py", "k", commit=A)
    first = [kit.store_record(), _file("src/a.py", "f", commit=A), kept]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"
    retired = ["src/a.py", kit.PATH]
    if how == "a delta deletes them":
        gone = [fmt.deleted_record(path) for path in retired]
        batch_id = _ship(env, 2, gone, commit_sha=B, base_sha=A)
    else:
        batch_id = _ship(env, 2, [kept], commit_sha=B)

    # the round's insert into a table other than code_files does not land
    env.store.fail_inserts_into = "code_edges"
    written = len(env.store.inserts)
    assert await _apply(env, batch_id) == "waiting"
    tables = [table for table, _ in env.store.inserts[written:]]
    assert tables == ["code_chunks", "code_symbols"]  # what was queued ahead of it
    live = sorted(r["path"] for r in env.store.live("code_files", ORG, NS))
    assert live == ["src/a.py", "src/keep.py", kit.PATH]  # no file row is tombstoned
    assert len(env.store.live("code_edges", ORG, NS, path=kit.PATH)) == 1
    health = _health(env)
    assert health is not None and health.failing and health.error == "ConnectionError"

    # the next pass finds both paths by their file rows and retires what is left of them
    written = len(env.store.inserts)
    assert await _apply(env, batch_id) == "applied"
    for table in TABLES:
        for path in retired:
            assert env.store.live(table, ORG, NS, path=path) == [], (table, path)
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == ["src/keep.py"]
    # and the order of a round that lands: the file rows after every other table
    tables = [table for table, _ in env.store.inserts[written:]]
    assert tables[-1] == "code_files" and tables.count("code_files") == 1
    assert set(tables[:-1]) == {
        "code_edges",
        "code_caller_guards",
        "code_call_sites_unresolved",
        "code_test_facets",
        "code_contract_facets",
    }
    files = env.store.inserts[-1][1]
    assert sorted(r["path"] for r in files) == sorted(retired)
    assert all(r["tombstoned_at"] is not None for r in files)


@pytest.mark.parametrize("round_of", ["added paths", "deleted paths"])
async def test_a_complete_snapshot_retires_what_a_batch_that_failed_mid_round_left(
    env: Any, monkeypatch: pytest.MonkeyPatch, round_of: str
) -> None:
    """A complete snapshot retires by the live file rows, so every path with a live row
    in any table has one: the file row is the first row of a path the apply writes and
    the last one it retires. A delta whose round does not land whole, and which then
    fails for good, leaves rows of its paths. The complete snapshot that follows does
    not hold those paths: it finds them by their file rows and retires every row."""
    kept = _file("src/keep.py", "k", commit=A)
    held, paths = [_file("src/a.py", "f", commit=A), kit.store_record()], ["src/a.py", kit.PATH]
    if round_of == "added paths":
        assert await _apply(env, _ship(env, 1, [kept], commit_sha=A)) == "applied"
        delta = _ship(env, 2, held, commit_sha=B, base_sha=A)
        landed, lost = "code_chunks", "code_symbols"
    else:
        assert await _apply(env, _ship(env, 1, [kept, *held], commit_sha=A)) == "applied"
        gone = [fmt.deleted_record(path) for path in paths]
        delta = _ship(env, 2, gone, commit_sha=B, base_sha=A)
        landed, lost = "code_symbols", "code_edges"

    # an insert of the round does not land, and the tables queued behind it are dropped
    env.store.fail_inserts_into = lost
    assert await _apply(env, delta) == "waiting"
    live = sorted(r["path"] for r in env.store.live("code_files", ORG, NS))
    assert live == ["src/a.py", "src/keep.py", kit.PATH]  # each path of the round has its file row
    added = round_of == "added paths"
    assert bool(env.store.live(landed, ORG, NS, path=kit.PATH)) == added
    assert bool(env.store.live(lost, ORG, NS, path=kit.PATH)) != added

    # the batch fails for good: the deployment was upgraded, and its header does not fit
    with monkeypatch.context() as upgraded:
        upgraded.setattr(fmt, "FORMAT_VERSION", fmt.FORMAT_VERSION + 1)
        assert await _apply(env, delta) == "failed"
    assert _mark(env) == (delta, B)

    # the complete snapshot that follows holds neither path, and leaves no row of them
    assert await _apply(env, _ship(env, 3, [kept], commit_sha=C)) == "applied"
    for table in TABLES:
        for path in paths:
            assert env.store.live(table, ORG, NS, path=path) == [], (table, path)
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == ["src/keep.py"]
    assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"] == (C, "snapshot")


@pytest.mark.parametrize("how", ["a complete snapshot omits it", "a delta deletes it"])
async def test_a_retire_whose_round_lost_rows_to_a_write_its_guard_step_swallowed_waits(
    env: Any, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """The round's buffer reaches its cap on the path's caller-guard tombstone, so that
    insert writes the buffer, and the edge tombstones do not land. The guard step logs the
    error as its own and the retire goes on. Fails when the round tombstones the file row
    anyway: the edge row stays live with no file row, and no later snapshot finds the path
    to retire it. The batch waits instead, and its next pass retires what is left."""
    kept = _file("src/keep.py", "k", commit=A)
    assert await _apply(env, _ship(env, 1, [kit.store_record(), kept], commit_sha=A)) == "applied"
    monkeypatch.setattr(settings, "code_ingest_round_write_rows", 4)  # chunk to guard rows
    if how == "a delta deletes it":
        batch_id = _ship(env, 2, [fmt.deleted_record(kit.PATH)], commit_sha=B, base_sha=A)
    else:
        batch_id = _ship(env, 2, [kept], commit_sha=B)

    env.store.fail_inserts_into = "code_edges"
    assert await _apply(env, batch_id) == "waiting"
    live = sorted(r["path"] for r in env.store.live("code_files", ORG, NS))
    assert live == ["src/keep.py", kit.PATH]
    assert len(env.store.live("code_edges", ORG, NS, path=kit.PATH)) == 1
    assert len(env.store.live("code_caller_guards", ORG, NS, path=kit.PATH)) == 1

    assert await _apply(env, batch_id) == "applied"
    for table in TABLES:
        assert env.store.live(table, ORG, NS, path=kit.PATH) == [], table


async def test_a_rounds_file_rows_are_its_first_insert_and_its_file_tombstones_its_last(
    env: Any,
) -> None:
    """In a round that lands: the file rows of its path snapshots in one insert before
    any other row, and the file rows of its deleted paths in one insert after every
    other row."""
    first = [kit.store_record(), _file("src/a.py", "f", commit=A), _file("src/b.py", "g", commit=A)]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"
    records = [
        _file("src/a.py", "f", "h", commit=B),  # changed, so its file row is written
        _file("src/added.py", "n", commit=B),  # a path the entry lacks
        fmt.deleted_record("src/b.py"),
        fmt.deleted_record(kit.PATH),
    ]
    written = len(env.store.inserts)
    assert await _apply(env, _ship(env, 2, records, commit_sha=B, base_sha=A)) == "applied"
    inserts = env.store.inserts[written:]
    tables = [table for table, _ in inserts]
    assert (tables[0], tables[-1], tables.count("code_files")) == ("code_files", "code_files", 2)
    assert len(tables) > 2 and "code_chunks" in tables and "code_test_facets" in tables
    (_, written_first), (_, written_last) = inserts[0], inserts[-1]
    assert sorted(r["path"] for r in written_first) == ["src/a.py", "src/added.py"]
    assert all(r["tombstoned_at"] is None for r in written_first)
    assert sorted(r["path"] for r in written_last) == ["src/b.py", kit.PATH]
    assert all(r["tombstoned_at"] is not None for r in written_last)
    # a batch applied again writes neither
    env.store.batch(_id(2)).update(status="pending", cursor="", paths_applied=0)
    written = len(env.store.inserts)
    assert await _apply(env, _id(2)) == "applied" and len(env.store.inserts) == written


async def test_shipped_metadata_clears_a_receivers_local_declaration_digest(env: Any) -> None:
    records = [_file("src/a.py", "f", "g")]
    assert await _apply(env, _ship(env, 1, records)) == "applied"
    (file,) = env.store.live("code_files", ORG, NS)
    await env.store.insert_rows("code_files", [{**file, "declaration_digest": "e" * 64}])
    before = len(env.store.inserts)
    assert await _apply(env, _ship(env, 2, records)) == "applied"
    assert [table for table, _ in env.store.inserts[before:]] == ["code_files"]
    (imported,) = env.store.live("code_files", ORG, NS)
    assert imported["declaration_digest"] == ""
    assert await _apply(env, _ship(env, 3, records)) == "applied"
    assert len(env.store.inserts) == before + 1


async def test_replaying_a_batch_writes_no_row(env: Any) -> None:
    records = [kit.store_record(), _file("src/a.py", "f", "g")]
    assert await _apply(env, _ship(env, 1, records)) == "applied"
    written = len(env.store.inserts)
    assert written > 0

    # the same records again, as a complete snapshot and as a delta from the commit
    for n, how in ((2, {}), (3, {"base_sha": C})):
        assert await _apply(env, _ship(env, n, records, **how)) == "applied"
        assert len(env.store.inserts) == written, how
    assert env.store.batch(_id(3))["paths_applied"] == 2


@pytest.mark.parametrize("order", ["loser first", "gainer first"])
async def test_a_symbol_that_moved_between_two_files_of_a_round_stays_live(
    env: Any, order: str
) -> None:
    """A symbol's key holds no path. `f` moves from a.py to b.py in one shipment: the
    file that lost it must not tombstone the row the file that gained it writes."""
    first = [_file("src/a.py", "f", "g", commit=A), _file("src/b.py", "h", commit=A)]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"
    loser, gainer = _file("src/a.py", "g", commit=B), _file("src/b.py", "h", "f", commit=B)
    records = [loser, gainer] if order == "loser first" else [gainer, loser]
    assert await _apply(env, _ship(env, 2, records, commit_sha=B, base_sha=A)) == "applied"
    live = {r["name"]: r["path"] for r in env.store.live("code_symbols", ORG, NS)}
    assert live == {"f": "src/b.py", "g": "src/a.py", "h": "src/b.py"}


# -- one batch --------------------------------------------------------------------------


async def test_the_counts_of_a_snapshot_of_the_head_s_own_commit_are_published_anew(
    env: Any,
) -> None:
    """Each batch that writes publishes the counts again: a complete snapshot of the
    commit the index is at changes its rows and leaves the head where it was, and a reader
    of an entry another Loom instance indexes takes the counts its last shipment published.
    They are counted sequentially consistent."""
    records = [_file("src/a.py", "f")]
    assert await _apply(env, _ship(env, 1, records)) == "applied"
    assert await _apply(env, _ship(env, 2, records)) == "applied"
    assert env.store.refreshed == ["table_counts", "coverage"] * 2
    assert all(f.startswith(C) for f in env.store.fingerprints)
    # counted sequentially, as the state the key is made from: a replica behind the
    # batch's last round would count without its rows
    assert env.store.refreshed_sequentially == [True] * 4


async def test_a_complete_snapshot_retires_the_paths_it_does_not_list(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_ingest_round_files", 2)
    paths = [f"src/f{i}.py" for i in range(6)]
    first = [_file(p, f"f{i}") for i, p in enumerate(paths)]
    assert await _apply(env, _ship(env, 1, first)) == "applied"

    # the next complete snapshot holds one path: the five others are retired, two a round
    batch_id = _ship(env, 2, first[:1], commit_sha=B)
    env.clock.allow(5)  # the round of records, the list, once read, two rounds of retiring
    assert await _apply(env, batch_id) == "partial"
    assert len(env.store.live("code_files", ORG, NS)) == 2
    batch = env.store.batch(batch_id)
    assert (batch["status"], batch["paths_applied"]) == ("pending", 1)
    assert env.store.state_of(ORG, NS)["git_head"][0] == C  # the head moves when it is done

    # the next pass reads the list again and retires what is left
    env.clock.allow(float("inf"))
    counters: dict[str, int] = {}
    assert await _apply(env, batch_id, counters=counters) == "applied"
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == paths[:1]
    assert [r["name"] for r in env.store.live("code_symbols", ORG, NS)] == ["f0"]
    assert counters == {"retired": 1}
    assert env.store.state_of(ORG, NS)["git_head"] == (B, "snapshot")

    # a list that is not the batch's records fails it: nothing is retired on its word
    head, payloads = kit.parts(first[:2], cfg=_cfg(), live_paths=False)
    env.store.stage(_id(3), head, payloads, at=3)
    assert await _apply(env, _id(3)) == "failed"
    assert env.store.batch(_id(3))["error"] == (
        "VALIDATION_FAILED: the batch lists 0 live paths and holds 2 path records"
    )
    assert len(env.store.live("code_files", ORG, NS)) == 2


async def test_the_live_rows_a_round_and_a_retire_round_read_are_read_sequentially(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A round compares the rows it writes with the live rows of its paths, and a retire
    round tombstones the live rows of the paths it retires. The batch or round before
    may have written those rows a moment ago, on another replica: every such read is
    sequentially consistent, so a row it would miss is not left live."""
    held = [_file("src/a.py", "f", commit=A), _file("src/old.py", "g", commit=A)]
    assert await _apply(env, _ship(env, 1, held, commit_sha=A)) == "applied"
    seen: list[tuple[str, bool]] = []
    for name in dir(env.store):
        if name.startswith("live_") and name != "live_path_set":
            read = getattr(env.store, name)

            async def recorded(*args: Any, _name: str = name, _read: Any = read, **kw: Any) -> Any:
                seen.append((_name, sequential_reads_active()))
                return await _read(*args, **kw)

            monkeypatch.setattr(env.store, name, recorded)
    snapshot = _ship(env, 2, [_file("src/a.py", "f", "h", commit=B)], commit_sha=B)
    assert await _apply(env, snapshot) == "applied"
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == ["src/a.py"]
    assert {name for name, _ in seen} >= {"live_chunks_for_path", "live_symbols_for_paths"}
    assert seen and all(flag for _, flag in seen), [n for n, flag in seen if not flag]


@pytest.mark.parametrize("left", ["no path to retire", "a path to retire"])
async def test_a_snapshot_is_not_published_by_a_pass_whose_budget_ended_before_its_list(
    env: Any, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    """A complete snapshot ends with the list of its live paths, which is read once its
    records are applied. The pass is asked before that read as before a round. Its
    budget ends with the last round of records: the list is not read, nothing is
    retired, the head is not written and the state goes on naming the batch. The next
    pass reads the list and finishes. A snapshot that retires no path is the case no
    round's own check stops: it was read and published by the pass whose budget ended."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    held = [_file("src/a.py", "f", commit=A)]
    if left == "a path to retire":
        held.append(_file("src/old.py", "g", commit=A))
    assert await _apply(env, _ship(env, 1, held, commit_sha=A)) == "applied"

    snapshot = _ship(env, 2, [_file("src/a.py", "f", "h", commit=B)], commit_sha=B)
    env.clock.allow(2)  # the round of its record, and the read that finds the records' end
    assert await _apply(env, snapshot) == "partial"
    batch = env.store.batch(snapshot)
    assert (batch["status"], batch["paths_applied"]) == ("pending", 1)
    assert _mark(env) == (snapshot, B) and env.store.state_of(ORG, NS)["git_head"][0] == A
    assert len(env.store.live("code_files", ORG, NS)) == len(held)

    env.clock.allow(float("inf"))
    assert await _apply(env, snapshot) == "applied"
    assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"][0] == B
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == ["src/a.py"]


async def test_the_list_of_live_paths_is_read_under_the_pass_budget_a_part_at_a_time(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long list spans parts. The pass is asked before the list, each time the next
    line starts in another part, once the list is read, and before the batch is
    published. Its budget ends between the list's two parts: the batch is not
    published, and it keeps nothing of the part it read. The next pass reads the list
    again from its first line, with a whole budget, since the paths to retire are the
    live ones the whole list lacks. With the budget it needs, a snapshot is applied in
    one pass, as it was."""
    records = [_file(f"src/f{i}.py", f"f{i}") for i in range(4)]
    paths = [r.path for r in records]
    listed = [fmt.LivePaths(live_paths=paths[:2]), fmt.LivePaths(live_paths=paths[2:])]
    body = [list(fmt.encode_lines(records)), *([line] for line in fmt.encode_lines(listed))]
    payloads = [p for lines in body for p in fmt.slice_parts(lines, fmt.MAX_PART_CHARS)]
    assert len(payloads) == 3  # the records, then each line of the list in a part of its own
    for n in (1, 2):
        head = kit.header(_cfg(), total_parts=3, paths=4, commit_sha=A if n == 1 else B)
        env.store.stage(_id(n), head, payloads, at=n)
    asked: list[int] = []  # the part the next line starts in, each time the pass is asked
    ends = apply._Run.pass_ends

    async def pass_ends(run: Any) -> Any:
        asked.append(run.body.part)
        return await ends(run)

    monkeypatch.setattr(apply._Run, "pass_ends", pass_ends)
    assert await _apply(env, _id(1)) == "applied" and asked == [0, 1, 2, 3, 3]  # one pass

    asked.clear()
    env.clock.allow(2)  # the round of the records, and the list's first part
    assert await _apply(env, _id(2)) == "partial" and asked == [0, 1, 2]
    batch = env.store.batch(_id(2))
    assert (batch["status"], batch["paths_applied"]) == ("pending", 4)
    assert batch["cursor"].startswith("1:0:")  # at the list's first line, as the round left it
    assert _mark(env) == (_id(2), B) and env.store.state_of(ORG, NS)["git_head"][0] == A

    asked.clear()
    env.clock.allow(float("inf"))
    assert await _apply(env, _id(2)) == "applied" and asked == [1, 1, 2, 3, 3]
    assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"][0] == B


async def test_a_snapshot_is_not_published_by_a_pass_whose_budget_ended_inside_its_list(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget ends while the list of live paths is read, after its first line and
    inside the one part that holds it all. The snapshot has no path to retire, so no
    round asks the pass again: the pass is asked once the list is read, and stops there.
    The head is not written and the state goes on naming the batch. The next pass reads
    the list again with a whole budget and publishes the snapshot."""
    paths = ["src/f0.py", "src/f1.py"]
    held = [_file(p, f"f{i}", commit=A) for i, p in enumerate(paths)]
    assert await _apply(env, _ship(env, 1, held, commit_sha=A)) == "applied"
    records = [_file(p, f"f{i}", commit=B) for i, p in enumerate(paths)]
    listed = [fmt.LivePaths(live_paths=[p]) for p in paths]
    lines = [*fmt.encode_lines(records), *fmt.encode_lines(listed)]
    [payload] = fmt.slice_parts(lines, fmt.MAX_PART_CHARS)
    env.store.stage(_id(2), kit.header(_cfg(), paths=2, commit_sha=B), [payload], at=2)
    checked, seen = apply._checked, []

    def ends_at_the_lists_first_line(line: bytes, number: int, run: Any) -> Any:
        record = checked(line, number, run)
        if isinstance(record, fmt.LivePaths):
            # the round of records reads the list's first line and leaves it unread; the
            # list's own read is the second time that line is checked
            seen.append(number)
            if len(seen) == 2:
                env.clock.allow(0)
        return record

    with monkeypatch.context() as spent:
        spent.setattr(apply, "_checked", ends_at_the_lists_first_line)
        assert await _apply(env, _id(2)) == "partial"
    assert seen == [3, 3, 4]  # the list was read to its end, in the pass that stopped
    batch = env.store.batch(_id(2))
    assert (batch["status"], batch["paths_applied"]) == ("pending", 2)
    assert _mark(env) == (_id(2), B) and env.store.state_of(ORG, NS)["git_head"][0] == A

    env.clock.allow(float("inf"))
    assert await _apply(env, _id(2)) == "applied"
    assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"] == (B, "snapshot")
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == paths


async def test_a_snapshot_is_not_published_by_a_pass_whose_budget_ended_in_its_live_path_read(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The list is read within the budget, which then ends while the entry's live paths
    are read to find the ones the list lacks. None is to retire, so no round asks the
    pass again: it is asked before the batch is published, and stops there. The head is
    not written and the state goes on naming the batch. The next pass reads the list and
    the live paths again, with a whole budget, and publishes the snapshot."""
    paths = ["src/f0.py", "src/f1.py"]
    held = [_file(p, f"f{i}", commit=A) for i, p in enumerate(paths)]
    assert await _apply(env, _ship(env, 1, held, commit_sha=A)) == "applied"
    snapshot = _ship(env, 2, [_file(p, f"f{i}", commit=B) for i, p in enumerate(paths)])
    live, reads = env.store.live_path_set, []

    async def ends_as_it_reads(org: str, ns: str) -> Any:
        reads.append(ns)
        env.clock.allow(0)
        return await live(org, ns)

    with monkeypatch.context() as spent:
        spent.setattr(env.store, "live_path_set", ends_as_it_reads)
        assert await _apply(env, snapshot) == "partial"
    assert reads == [NS]
    batch = env.store.batch(snapshot)
    assert (batch["status"], batch["paths_applied"]) == ("pending", 2)
    assert _mark(env) == (snapshot, C) and env.store.state_of(ORG, NS)["git_head"][0] == A

    env.clock.allow(float("inf"))
    assert await _apply(env, snapshot) == "applied"
    assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"] == (C, "snapshot")


async def test_a_delta_applies_only_on_its_base_and_a_complete_snapshot_at_any_head(
    env: Any,
) -> None:
    # a delta on an index that holds nothing
    early = _ship(env, 1, [_file("src/a.py", "f", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, early) == "failed"
    assert env.store.batch(early)["error"] == (
        "VALIDATION_FAILED: index shipment refused: the batch follows aaaaaaaaaaaa and this "
        "deployment's index is at no commit; ship a complete snapshot"
    )
    assert env.store.written() == []

    # a complete snapshot, then two deltas that follow one another, all in one pass
    _ship(env, 2, [_file("src/a.py", "f", commit=A)], commit_sha=A)
    _ship(env, 3, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    _ship(env, 4, [fmt.deleted_record("src/a.py")], commit_sha=C, base_sha=B)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.paths) == (3, 0, 3)
    assert [env.store.batch(_id(n))["status"] for n in (2, 3, 4)] == ["applied"] * 3
    assert env.store.state_of(ORG, NS)["git_head"] == (C, f"delta from {B[:12]}")
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == ["src/b.py"]

    # a delta that follows a commit the index has left
    stale = _ship(env, 5, [_file("src/c.py", "h", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, stale) == "failed"
    assert (
        "the batch follows aaaaaaaaaaaa and this deployment's index is at cccccccccccc"
        in (env.store.batch(stale)["error"])
    )
    health = _health(env)
    assert health is not None and health.failing and health.kind == "shipment"
    # a complete snapshot applies wherever the index is
    whole = _ship(env, 6, [_file("src/c.py", "h", commit=A)], commit_sha=A)
    assert await _apply(env, whole) == "applied"
    assert env.store.state_of(ORG, NS)["git_head"] == (A, "snapshot")
    assert [r["path"] for r in env.store.live("code_files", ORG, NS)] == ["src/c.py"]
    health = _health(env)
    assert health is not None and health.state == "ok"  # an applied batch clears the failure


async def test_a_complete_snapshot_is_held_to_the_paths_of_its_records(env: Any) -> None:
    """A snapshot with one record, of one path, that lists another path as live has the
    right number of both. Retiring by that list would tombstone the path the record
    wrote and keep one the snapshot does not hold: the batch fails before a path is
    retired or the head moves."""
    first = [_file("src/a.py", "f", commit=A), _file("src/b.py", "h", commit=A)]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"

    lines = [_file("src/a.py", "f", "g", commit=B), *fmt.live_path_lines(["src/b.py"])]
    payloads = list(fmt.slice_parts(fmt.encode_lines(lines), fmt.MAX_PART_CHARS))
    head = kit.header(_cfg(), commit_sha=B, paths=1, total_parts=len(payloads))
    env.store.stage(_id(2), head, payloads, at=2)
    assert await _apply(env, _id(2)) == "failed"
    batch = env.store.batch(_id(2))
    assert (batch["paths_applied"], batch["error"]) == (
        1,
        "VALIDATION_FAILED: the batch's live paths are not the paths of its records",
    )
    live = sorted(r["path"] for r in env.store.live("code_files", ORG, NS))
    assert live == ["src/a.py", "src/b.py"]
    assert env.store.state_of(ORG, NS)["git_head"] == (A, "snapshot")
    health = _health(env)
    assert health is not None and health.failing and health.kind == "shipment"


def test_the_cursor_reads_back_with_the_digest_of_the_paths_applied() -> None:
    digest = apply._digest(["src/a.py", "src/b.py"])
    assert digest == apply._digest(["src/b.py", "src/a.py"])  # in any order
    assert digest == apply._digest(["src/b.py"], apply._digest(["src/a.py"]))  # a path at a time
    assert apply._digest([]) == 0 and 0 < digest < 2**256
    assert apply._digest(["src/a.py"], 2**256 - 1) == apply._digest(["src/a.py"]) - 1

    assert apply._cursor("") == (0, 0, 0)
    assert apply._cursor("3:17") == (3, 17, 0)  # written without a digest
    text = f"3:17:{digest:064x}"
    assert len(text) == 4 + 1 + 64 and apply._cursor(text) == (3, 17, digest)
    assert apply._cursor(f"0:0:{0:064x}") == (0, 0, 0)


def _rounds_read(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The paths of each round the apply reads from here on."""
    rounds: list[list[str]] = []
    read_round = apply.RoundReads.prefetch_live

    async def prefetch_live(self: Any, paths: list[str], model: str, **retired: Any) -> None:
        rounds.append(list(paths))
        await read_round(self, paths, model, **retired)

    monkeypatch.setattr(apply.RoundReads, "prefetch_live", prefetch_live)
    return rounds


@pytest.mark.parametrize("round_files", [25, 1], ids=["a round of 25", "a round of 1"])
@pytest.mark.parametrize("last", ["a snapshot with other rows", "a deletion"])
async def test_a_path_named_again_ends_as_its_last_record_says(
    env: Any, monkeypatch: pytest.MonkeyPatch, round_files: int, last: str
) -> None:
    """A batch's records apply in the order of the body. A round's records are applied
    side by side over one set of reads, so a record of a path the round holds ends the
    round before it: the path ends as its last record says, whether the round size puts
    its two records in one round or in two."""
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    first = [_file("src/a.py", "f", commit=A), _file("src/b.py", "h", commit=A)]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"

    earlier, other = _file("src/a.py", "f", "g", commit=B), _file("src/b.py", "h", "i", commit=B)
    later = (
        fmt.deleted_record("src/a.py")
        if last == "a deletion"
        else _file("src/a.py", "g", "k", commit=B)
    )
    rounds = _rounds_read(monkeypatch)
    counters: dict[str, int] = {}
    delta = _ship(env, 2, [earlier, other, later], commit_sha=B, base_sha=A)
    assert await _apply(env, delta, counters=counters) == "applied"
    assert rounds == (
        [["src/a.py", "src/b.py"], ["src/a.py"]]
        if round_files > 1
        else [["src/a.py"], ["src/b.py"], ["src/a.py"]]
    )
    batch = env.store.batch(delta)
    assert (batch["paths_applied"], batch["error"], counters["paths"]) == (3, "", 3)

    assert await _shipped_back(env.store, "src/b.py") == other
    if last == "a deletion":
        for table in TABLES:
            assert env.store.live(table, ORG, NS, path="src/a.py") == [], table
    else:
        assert await _shipped_back(env.store, "src/a.py") == later
    names = sorted(r["name"] for r in env.store.live("code_symbols", ORG, NS))
    assert names == (["h", "i"] if last == "a deletion" else ["g", "h", "i", "k"])


async def test_a_round_reads_the_registration_facts_of_the_paths_it_retires_alone(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No index ships registration facts, so only a path that goes needs its rows, which an
    entry indexed here before it turned external still has."""
    asked: list[list[str]] = []
    read = env.store.live_registrations_for_paths

    async def recorded(org: str, ns: str, paths: list[str]) -> Any:
        asked.append(paths)
        return await read(org, ns, paths)

    monkeypatch.setattr(env.store, "live_registrations_for_paths", recorded)
    first = [_file(f"src/{name}.py", name, commit=A) for name in "abc"]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"
    await env.store.insert_rows(
        "code_registrations",
        [
            build_row("code_registrations", org=ORG, namespace=NS, role="file", path=record.path)
            for record in first
        ],
    )

    delta = [fmt.deleted_record("src/a.py"), _file("src/b.py", "b", "d", commit=B)]
    assert await _apply(env, _ship(env, 2, delta, commit_sha=B, base_sha=A)) == "applied"
    assert await _apply(env, _ship(env, 3, [_file("src/c.py", "c")])) == "applied"
    assert asked == [["src/a.py"], ["src/b.py"]]
    gone = [r["path"] for r in env.store.written("code_registrations") if r["tombstoned_at"]]
    assert gone == ["src/a.py", "src/b.py"]


async def test_a_pass_cut_before_a_path_named_again_continues_at_its_record(env: Any) -> None:
    """The record that ends a round is left unread: the cursor stays before it, and the
    next pass applies it."""
    whole = _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A)
    assert await _apply(env, whole) == "applied"
    records = [_file("src/a.py", "f", "g", commit=B), fmt.deleted_record("src/a.py")]
    delta = _ship(env, 2, records, commit_sha=B, base_sha=A)

    env.clock.allow(1)
    assert await _apply(env, delta) == "partial"
    batch = env.store.batch(delta)
    assert (batch["status"], batch["paths_applied"]) == ("pending", 1) and batch["cursor"]
    assert sorted(r["name"] for r in env.store.live("code_symbols", ORG, NS)) == ["f", "g"]

    env.clock.allow(float("inf"))
    assert await _apply(env, delta) == "applied"
    assert env.store.batch(delta)["paths_applied"] == 2
    for table in TABLES:
        assert env.store.live(table, ORG, NS) == [], table


def _tampered(record: fmt.PathSnapshot, **changes: Any) -> bytes:
    """The record's line with a key added or replaced on its first chunk."""
    sent = json.loads(next(iter(fmt.encode_lines([record]))))
    sent["chunks"][0].update(changes)
    return json.dumps(sent).encode() + b"\n"


async def test_a_bad_line_fails_the_batch(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_ingest_round_files", 2)
    good = [_file(f"src/f{i}.py", f"f{i}") for i in range(3)]
    scoped = _variant(_cfg(), path_prefixes=("src/",), exclude=("src/vendor/",))
    cases: dict[str, tuple[list[bytes], int, str]] = {
        "a path outside the entry's prefixes": (
            list(fmt.encode_lines([*good, _file("docs/x.py", "d")])),
            4,
            "docs/x.py: the path is outside the entry's scope",
        ),
        "a path the entry excludes": (
            list(fmt.encode_lines([*good, _file("src/vendor/x.py", "v")])),
            4,
            "src/vendor/x.py: the path is outside the entry's scope",
        ),
        "a hash that is not the content's": (
            [*fmt.encode_lines(good[:2]), _tampered(good[2], content="def f2(): pass\n")],
            3,
            "path record 3 of the batch: src/f2.py: chunks.0.content_hash is not what its "
            "column holds",
        ),
        "a column the format does not ship": (
            [*fmt.encode_lines(good[:2]), _tampered(good[2], namespace="code-other")],
            3,
            "path record 3 of the batch: not a path record (at chunks.0.namespace: "
            "extra_forbidden)",
        ),
        "a path twice in a complete snapshot": (
            list(fmt.encode_lines([good[0], good[0], *fmt.live_path_lines([good[0].path])])),
            2,
            "the batch lists 1 live paths and holds 2 path records",
        ),
        "fewer records than the header says": (
            list(fmt.encode_lines(good[:2])),
            3,
            "the batch holds 2 path records and its header says 3",
        ),
        "a deleted path in a complete snapshot": (
            list(fmt.encode_lines([good[0], fmt.deleted_record("src/old.py")])),
            2,
            "src/old.py: a complete snapshot holds no deleted path",
        ),
    }
    for n, (name, (lines, paths, why)) in enumerate(cases.items(), start=1):
        cfg = scoped if name.startswith("a path ") and "twice" not in name else _cfg()
        payloads = list(fmt.slice_parts(lines, fmt.MAX_PART_CHARS))
        head = kit.header(cfg, paths=paths, total_parts=len(payloads))
        env.store.stage(_id(n), head, payloads, at=n)
        assert await _apply(env, _id(n), cfg=cfg) == "failed", name
        batch = env.store.batch(_id(n))
        assert (batch["status"], batch["error"]) == ("failed", f"VALIDATION_FAILED: {why}"), name
        health = _health(env)
        assert health is not None and health.failing and health.kind == "shipment", name
        assert why in health.error, name
    # a batch that fails after its first round leaves the round it applied
    assert {r["path"] for r in env.store.live("code_files", ORG, NS)} >= {"src/f0.py", "src/f1.py"}
    assert env.store.state_of(ORG, NS).get("git_head") is None


@pytest.mark.parametrize("ends", ["in the part it began in", "in the next part"])
async def test_a_line_over_the_record_limit_is_refused_before_it_is_parsed(
    env: Any, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    """A line of the body is held to the record limit before its last fragment is
    copied, wherever it ends: the fragment that ends in the newline counts as the ones
    before it do. A line of exactly the limit is taken."""
    record = _file("src/a.py", "f")
    (line,) = fmt.encode_lines([record])
    body = line + b"".join(fmt.encode_lines(fmt.live_path_lines([record.path])))
    payloads = [fmt._encoded(body)]
    if ends == "in the next part":
        cut = len(line) // 2
        payloads = [fmt._encoded(body[:cut]), fmt._encoded(body[cut:])]
    head = kit.header(_cfg(), paths=1, total_parts=len(payloads))
    parsed: list[bytes] = []
    parse = fmt.parse_line

    def parse_recorded(read: bytes) -> Any:
        parsed.append(read)
        return parse(read)

    monkeypatch.setattr(fmt, "parse_line", parse_recorded)
    monkeypatch.setattr(fmt, "MAX_RECORD_BYTES", len(line) - 2)  # the line is one byte over
    env.store.stage(_id(1), head, payloads, at=1)
    assert await _apply(env, _id(1)) == "failed"
    assert env.store.batch(_id(1))["error"] == (
        f"VALIDATION_FAILED: a line of the batch is longer than {len(line) - 2} bytes"
    )
    assert parsed == [] and env.store.written() == []

    monkeypatch.setattr(fmt, "MAX_RECORD_BYTES", len(line) - 1)  # the line is at the limit
    env.store.stage(_id(2), head, payloads, at=2)
    assert await _apply(env, _id(2)) == "applied"
    assert parsed[0] == line[:-1]


async def test_a_pass_cut_by_its_budget_continues_at_the_cursor(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_ingest_round_files", 2)
    records = [_file(f"src/f{i}.py", f"f{i}", f"g{i}") for i in range(5)]
    # parts shorter than a line: every line spans parts
    batch_id = _ship(env, 1, records, part_chars=256)
    assert env.store.batch(batch_id)["total_parts"] > 5

    env.clock.allow(1)
    counters: dict[str, int] = {}
    assert await _apply(env, batch_id, counters=counters) == "partial"
    batch = env.store.batch(batch_id)
    assert (batch["status"], batch["paths_applied"]) == ("pending", 2)
    part, offset, digest = apply._cursor(batch["cursor"])
    assert part > 0 and offset >= 0
    # the cursor carries the digest of the paths applied so far
    assert digest == apply._digest(["src/f0.py", "src/f1.py"]) != 0
    assert sorted(r["path"] for r in env.store.live("code_files", ORG, NS)) == [
        "src/f0.py",
        "src/f1.py",
    ]
    assert counters["paths"] == 2 and "git_head" not in env.store.state_of(ORG, NS)

    # the next pass starts at the cursor: it reads no part before it
    env.clock.allow(1)
    env.store.reads.clear()
    first_part = part
    seen: list[int] = []
    read = env.store.paths_parts

    async def paths_parts(org: str, ns: str, batch_id: str, first_seq: int, limit: int) -> Any:
        seen.append(first_seq)
        return await read(org, ns, batch_id, first_seq, limit)

    monkeypatch.setattr(env.store, "paths_parts", paths_parts)
    assert await _apply(env, batch_id, counters=counters) == "partial"
    assert min(seen) == first_part
    batch = env.store.batch(batch_id)
    assert batch["paths_applied"] == 4
    assert apply._cursor(batch["cursor"])[2] == apply._digest(f"src/f{i}.py" for i in range(4))

    # the third pass applies the last record and holds the snapshot's list of live paths
    # to the digest the cursor carried through the two before it
    env.clock.allow(float("inf"))
    assert await _apply(env, batch_id, counters=counters) == "applied"
    assert counters["paths"] == 5 and env.store.batch(batch_id)["paths_applied"] == 5
    assert len(env.store.live("code_files", ORG, NS)) == 5

    # cut or not, the rows written are the same
    whole = kit.MemoryStore()
    head, payloads = kit.parts(records, cfg=_cfg())
    await apply.apply_batch(whole, _cfg(), whole.stage(_id(9), head, payloads), stop_after=1.0)
    assert len(env.store.written()) == len(whole.written())
    for table in TABLES:
        assert len(env.store.live(table, ORG, NS)) == len(whole.live(table, ORG, NS)), table


async def test_new_chunks_are_embedded_in_the_apply_and_a_failure_leaves_a_stub(
    env: Any,
) -> None:
    env.embedder = _Embedder()
    code = _file("src/a.py", "f", "g")
    counters: dict[str, int] = {}
    assert await _apply(env, _ship(env, 1, [code]), counters=counters) == "applied"
    # the text embedded is the context text the indexer built, not the content alone
    assert sorted(env.embedder.texts) == sorted(c.context_text for c in code.chunks)
    rows = {r["scope"]: r for r in env.store.live("code_chunks", ORG, NS)}
    assert rows["f"]["embedding"] == [float(len(code.chunks[0].context_text)), 0.5]
    assert (rows["f"]["embedding_dim"], rows["f"]["embed_attempts"]) == (2, 0)
    assert counters == {"paths": 1, "embedded": 2, "embed_stubs": 0}

    # a provider that fails: the chunk is stored as a stub with one attempt
    env.embedder.down = True
    failed = _file("src/b.py", "h")
    counters.clear()
    assert await _apply(env, _ship(env, 2, [code, failed]), counters=counters) == "applied"
    (stub,) = env.store.live("code_chunks", ORG, NS, path="src/b.py")
    assert (stub["embedding"], stub["embedding_dim"], stub["embed_attempts"]) == ([], 0, 1)
    assert "the provider is down" in stub["embed_last_error"]
    assert counters == {"paths": 2, "embedded": 0, "embed_stubs": 1}

    # a reference file and a path the entry leaves out of the embedder carry their
    # marker, cost no call and are no stub to fill
    env.embedder.down = False
    asked = len(env.embedder.texts)
    reference = _file("tests/q.reference", "r")
    assert reference.file is not None
    reference = reference.model_copy(
        update={"file": reference.file.model_copy(update={"lang": "reference"})}
    )
    excluded = _file("tests/t.py", "t")
    cfg = _variant(_cfg(), embed_exclude=("tests/**",))
    records = [code, failed, reference, excluded]
    counters.clear()
    assert await _apply(env, _ship(env, 3, records, cfg=cfg), cfg=cfg, counters=counters) == (
        "applied"
    )
    assert len(env.embedder.texts) == asked
    marked = {r["path"]: r for r in env.store.live("code_chunks", ORG, NS)}
    assert marked["tests/q.reference"]["embed_last_error"] == UNEMBEDDED_BY_DESIGN
    assert marked["tests/t.py"]["embed_last_error"] == UNEMBEDDED_EMBED_EXCLUDE
    for path in ("tests/q.reference", "tests/t.py"):
        assert (marked[path]["embedding_dim"], marked[path]["embed_attempts"]) == (0, 0)
    assert counters == {"paths": 4, "embedded": 0, "embed_stubs": 0}


async def test_what_each_failure_leaves(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    records = [_file("src/a.py", "f")]

    # an insert that did not land: the batch stays pending at its cursor, the tier fails
    env.store.fail_inserts_into = "code_symbols"
    dropped = _ship(env, 1, records)
    assert await _apply(env, dropped) == "waiting"
    batch = env.store.batch(dropped)
    # at the cursor its apply began with, and named by the entry's state: the round's
    # rows did not all land, and whatever ends this apply they stay under that name
    assert (batch["status"], batch["cursor"], batch["paths_applied"]) == ("pending", START, 0)
    assert _mark(env) == (dropped, C)
    health = _health(env)
    assert health is not None and health.failing and health.error == "ConnectionError"
    # the next pass applies it from the start: the chunk the first pass wrote is kept
    assert await _apply(env, dropped) == "applied"
    assert len(env.store.written("code_chunks")) == len(env.store.written("code_symbols")) == 1
    health = _health(env)
    assert health is not None and health.state == "ok"

    # a backend that is unavailable, as Loom raises it
    async def unavailable(*_a: Any, **_k: Any) -> Any:
        raise BackendUnavailableError("the store did not answer")

    waiting = _ship(env, 2, [_file("src/b.py", "g")])
    with monkeypatch.context() as patched:
        patched.setattr(env.store, "live_path_set", unavailable)
        assert await _apply(env, waiting) == "waiting"
    assert env.store.batch(waiting)["status"] == "pending"
    health = _health(env)
    assert health is not None and health.failing and "BACKEND_UNAVAILABLE" in health.error

    # a statement past its deadline, inside a round: the batch waits at its cursor too
    async def past_its_deadline(*_a: Any, **_k: Any) -> Any:
        raise BackendTimeoutError("the statement ran past its deadline")

    timed_out = _ship(env, 4, [_file("src/d.py", "d")])
    with monkeypatch.context() as patched:
        patched.setattr(apply.RoundReads, "prefetch_live", past_its_deadline)
        assert await _apply(env, timed_out) == "waiting"
    batch = env.store.batch(timed_out)
    assert (batch["status"], batch["error"], batch["paths_applied"]) == ("pending", "", 0)
    assert await _apply(env, timed_out) == "applied"

    # the org's model calls are held: pending, and no failure is recorded
    env.store.state.clear()

    class _Held(_Embedder):
        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            raise customer.ModelCallsDisabled("the org switched its model calls off")

    env.embedder = _Held()
    held = _ship(env, 3, [_file("src/c.py", "h")])
    assert await _apply(env, held) == "waiting"
    assert env.store.batch(held)["status"] == "pending"
    # the state names the batch that began, and holds no record of a failure
    assert env.store.state_of(ORG, NS) == {"index_shipment_unfinished": (held, C)}
    env.embedder = None

    # anything else is a defect of the batch or of the apply: failed, not retried
    def broken(*_a: Any, **_k: Any) -> Any:
        raise KeyError("a defect")

    monkeypatch.setattr(apply, "denylist_for", broken)
    failed = _ship(env, 4, records)
    assert await _apply(env, failed) == "failed"
    batch = env.store.batch(failed)
    assert (batch["status"], batch["error"]) == ("failed", "KeyError")
    health = _health(env)
    assert health is not None and health.failing and health.kind == "shipment"


async def test_a_part_that_is_gone_or_is_not_its_hash_fails_the_batch(env: Any) -> None:
    records = [_file(f"src/f{i}.py", f"f{i}") for i in range(4)]
    gone = _ship(env, 1, records, part_chars=256)
    del env.store.parts[(ORG, NS, gone)][2]
    assert await _apply(env, gone) == "failed"
    assert env.store.batch(gone)["error"] == (
        "VALIDATION_FAILED: part 2 of the batch is no longer stored"
    )
    other = _ship(env, 2, records, part_chars=256)
    payload, digest = env.store.parts[(ORG, NS, other)][1]
    swapped = "B" if payload[20] == "A" else "A"
    env.store.parts[(ORG, NS, other)][1] = (payload[:20] + swapped + payload[21:], digest)
    assert await _apply(env, other) == "failed"
    assert env.store.batch(other)["error"] == (
        "VALIDATION_FAILED: part 1 of the batch is not the content its hash names"
    )
    # a body that ends inside a line
    head, payloads = kit.parts(records, cfg=_cfg())
    body = b"".join(fmt.decode_part(p) for p in payloads)
    env.store.stage(_id(3), head, [fmt._encoded(body[:-1])], at=3)
    assert await _apply(env, _id(3)) == "failed"
    assert env.store.batch(_id(3))["error"] == (
        "VALIDATION_FAILED: the batch's body ends inside a line"
    )
    # a part the upload took (base64 of gzip by its first bytes) that is two members
    twice = base64.b64encode(gzip.compress(body) + gzip.compress(b"\n")).decode()
    assert fmt.part_problem(twice) == ""
    written = len(env.store.written())
    env.store.stage(_id(4), head, [twice], at=4)
    assert await _apply(env, _id(4)) == "failed"
    assert env.store.batch(_id(4))["error"] == (
        "VALIDATION_FAILED: part 0 of the batch is not the base64 text of one gzip member "
        f"of at most {fmt.MAX_DECODED_PART_BYTES} bytes"
    )
    assert len(env.store.written()) == written, "no row of a part that does not decode"


async def test_a_header_that_no_longer_fits_fails_the_batch_at_apply(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The upload checked the header; the deployment was upgraded since, to a build that
    reads another format."""
    batch_id = _ship(env, 1, [_file("src/a.py", "f")])
    newer = fmt.FORMAT_VERSION + 1
    monkeypatch.setattr(fmt, "FORMAT_VERSION", newer)
    assert await _apply(env, batch_id) == "failed"
    error = env.store.batch(batch_id)["error"]
    assert error.startswith(
        "VALIDATION_FAILED: index shipment refused: the indexer's format_version is "
        f"{newer - 1} and this deployment's is {newer}; ship from an indexer whose format"
    )
    assert env.store.written() == []
    health = _health(env)
    assert health is not None and health.kind == "shipment"
    assert health.fix.startswith("A shipped index was refused (the error names the first")


async def test_a_half_applied_batch_whose_format_is_no_longer_read_is_failed_and_stays_named(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delta's first round is applied, and then the deployment that serves the index
    moves to a build that reads another format. The next pass holds the header to it and
    fails the batch. The rows of its first round stay under the head before it, and the
    entry's state goes on naming it, so the answers say the index is stale with the
    shipment's reason, and no delta applies until a complete snapshot does."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    files = [_file(f"src/g{i}.py", f"g{i}", commit=B) for i in range(2)]
    begun = _ship(env, 2, files, commit_sha=B, base_sha=A)
    env.clock.allow(1)
    assert await _apply(env, begun) == "partial"
    env.clock.allow(float("inf"))
    monkeypatch.setattr(fmt, "FORMAT_VERSION", fmt.FORMAT_VERSION + 1)
    assert await _apply(env, begun) == "failed"
    assert "the indexer's format_version is" in env.store.batch(begun)["error"]
    assert _mark(env) == (begun, B) and env.store.state_of(ORG, NS)["git_head"][0] == A
    assert index_state.shipment_unfinished(await env.store.all_state(ORG, NS), external=True)


async def test_a_batch_begun_before_an_upgrade_goes_on_with_the_ignore_file_as_spelled(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both sides spell the ignore file `./.loomignore`, and the build before wrote the name
    into the header as it stands. The deployment is upgraded after the batch's first round:
    the next pass takes the same header and finishes the batch."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    cfg = _variant(_cfg(), ignore_file="./.loomignore")
    shape = {**fmt.shape_of(_cfg()), "ignore_file": '"./.loomignore"'}
    batch = _ship(env, 1, [_file(f"src/f{i}.py", f"f{i}") for i in range(2)], shape=shape)
    env.clock.allow(1)
    with monkeypatch.context() as before:
        before.setattr(fmt, "shape_of", lambda _cfg: shape)
        assert await _apply(env, batch, cfg=cfg) == "partial"
    env.clock.allow(float("inf"))
    assert await _apply(env, batch, cfg=cfg) == "applied", env.store.batch(batch)["error"]
    assert len(env.store.live("code_files", ORG, NS)) == 2


async def test_a_batch_built_from_another_repository_fails_at_apply(env: Any) -> None:
    """The entry's repository can change between an upload and its apply. The header is
    held to the entry again at apply: a batch of another repository writes nothing."""
    elsewhere = _variant(_cfg(), git_remote="https://git.example.test/acme/x.git")
    other = _ship(env, 1, [_file("src/a.py", "f")], cfg=elsewhere)
    assert await _apply(env, other) == "failed"
    assert env.store.batch(other)["error"].startswith(
        "VALIDATION_FAILED: index shipment refused: the indexer's shape.repo is "
        '"git.example.test/acme/x" and this deployment\'s is "github.com/acme/x"; '
    )
    assert env.store.written() == [] and env.store.batch(other)["cursor"] == ""
    mirrored = _variant(_cfg(), repo="Acme/X", git_remote="/srv/mirrors/x.git")
    same = _ship(env, 2, [_file("src/a.py", "f")], cfg=mirrored)
    assert await _apply(env, same) == "applied"


async def test_a_batch_is_applied_only_for_the_entry_it_was_uploaded_for(env: Any) -> None:
    """The rows take the entry's org and namespace, so the batch must be the entry's own:
    a caller that pairs a batch with another entry is a defect, and nothing is written."""
    batch_id = _ship(env, 1, [_file("src/a.py", "f")])
    batch = await env.store.get_paths_batch(ORG, NS, batch_id)
    for other in (_variant(_cfg(), namespace="code-y"), _variant(_cfg(), org="other-org")):
        with pytest.raises(ValueError, match="its own org and namespace"):
            await apply.apply_batch(env.store, other, batch, stop_after=1.0)
    assert env.store.written() == [] and env.store.state == {}
    assert env.store.batch(batch_id)["status"] == "pending"


async def test_a_batch_finished_under_an_erasure_writes_no_state(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    batch_id = _ship(env, 1, [_file("src/a.py", "f")])

    async def erased_after_the_rounds(org: str, ns: str) -> bool:
        return bool(env.store.batch(batch_id)["paths_applied"])

    with monkeypatch.context() as patched:
        patched.setattr(erasing, "being_erased", erased_after_the_rounds)
        assert await _apply(env, batch_id) == "waiting"
    # the row written as the apply began, before the erasure, is all the state there is
    assert env.store.state_of(ORG, NS) == {"index_shipment_unfinished": (batch_id, C)}
    assert env.store.batch(batch_id)["status"] == "pending"
    assert await _apply(env, batch_id) == "applied"


# -- the entry's state --------------------------------------------------------------------


async def test_the_state_after_a_batch(env: Any) -> None:
    chain = [(B, 1_700_000_300), (A, 1_700_000_200)]
    env.store.ledger = {A: 1_700_000_250}  # the ledger holds the change behind commit A
    first = _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A)
    assert await _apply(env, first) == "applied"
    whole = env.store.state_of(ORG, NS)
    assert whole["git_head"] == (A, "snapshot")
    assert "clone_head" not in whole and "history_until" not in whole  # the header named none
    assert whole["index_shipment_chain"] == (A, "[]")  # nor a chain
    assert json.loads(whole["extractor_stamp"][1])["shipment"] is True
    assert whole["extractor_stamp"][0] == extractor_stamp()
    for stage in STAGES:
        assert whole[f"extractor_stamp_{stage}"][0] == stage_stamps()[stage]
    for family in LANGUAGE_FAMILIES:
        assert whole[f"extractor_stamp_lang_{family}"][0] == language_stamps()[family]
    assert env.store.refreshed == ["table_counts", "coverage"]

    delta = _ship(
        env,
        2,
        [_file("src/b.py", "g", commit=B)],
        commit_sha=B,
        base_sha=A,
        remote_head=C,
        ahead=3,
        chain=chain,
    )
    stamps_at = env.store.state[(ORG, NS, "extractor_stamp")]["updated_at"]
    assert await _apply(env, delta) == "applied"
    state = env.store.state_of(ORG, NS)
    assert state["git_head"] == (B, f"delta from {A[:12]}")
    assert state["clone_head"] == (C, "main")  # the remote tip, and the branch it is of
    shipment = json.loads(state["index_shipment"][1])
    assert state["index_shipment"][0] == delta and shipment.pop("applied_at")
    assert shipment == {
        "commit": B,
        "base": A,
        "complete": False,
        "remote_head": C,
        "ahead": 3,
        "paths": 1,
        "build": kit.header().build,
    }
    # the newest ledger change among the head's first-parent commits bounds its history
    assert state["history_until"] == ("1700000250", B)
    # and the chain is kept under the shipment's commit, where the worker reads it
    assert state["index_shipment_chain"] == (B, f'[["{B}",1700000300],["{A}",1700000200]]')
    health = _health(env)
    assert health is None or health.state == "ok"
    # the stamps were recorded: not written again
    assert env.store.state[(ORG, NS, "extractor_stamp")]["updated_at"] == stamps_at

    # the remote tip moved and the index did not: a batch of no records at the same commit
    head_at = env.store.state[(ORG, NS, "git_head")]["updated_at"]
    chain_at = env.store.state[(ORG, NS, "index_shipment_chain")]["updated_at"]
    refreshed = len(env.store.refreshed)
    tip = "d" * 40
    quiet = _ship(env, 3, [], commit_sha=B, base_sha=B, remote_head=tip, ahead=1, chain=chain)
    assert await _apply(env, quiet) == "applied"
    state = env.store.state_of(ORG, NS)
    assert state["clone_head"] == (tip, "main")
    assert state["git_head"] == (B, f"delta from {A[:12]}")
    assert env.store.state[(ORG, NS, "git_head")]["updated_at"] == head_at
    # the same chain of the same commit: its row is not written again
    assert env.store.state[(ORG, NS, "index_shipment_chain")]["updated_at"] == chain_at
    assert json.loads(state["index_shipment"][1])["ahead"] == 1
    assert len(env.store.refreshed) == refreshed and env.store.batch(quiet)["status"] == "applied"


async def test_a_batch_whose_finish_was_cut_after_the_head_moved_is_finished(env: Any) -> None:
    """The apply wrote the shipment row and the head, and stopped before the batch row.
    The batch is found at its own commit with its own shipment row: finished, not
    refused for a base the index has left."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    delta = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, delta) == "applied"
    env.store.batch(delta).update(status="pending", applied_at=None)
    written = len(env.store.inserts)
    assert await _apply(env, delta) == "applied"
    assert len(env.store.inserts) == written
    # another delta at that commit, which the shipment row does not name, is refused
    other = _ship(env, 3, [_file("src/c.py", "h", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, other) == "failed"


# -- a batch whose apply began and did not reach its end ---------------------------------


START = "0:0:" + "0" * 64  # the cursor a batch row takes when its apply begins


def _mark(env: Any) -> tuple[str, str] | None:
    """The entry's row that names a shipment as not applied to its end: (batch id, its
    commit), ('', '') once it is emptied, None before any apply has begun."""
    row: tuple[str, str] | None = env.store.state_of(ORG, NS).get("index_shipment_unfinished")
    return row


def _named(env: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """(the value, the entry's head then) of each write to that row from here on."""
    writes: list[tuple[str, str]] = []
    set_state = env.store.set_state

    async def recorded(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        if key == "index_shipment_unfinished":
            writes.append((value, env.store.state_of(org, ns).get("git_head", ("", ""))[0]))
        await set_state(org, ns, key, value, detail=detail)

    monkeypatch.setattr(env.store, "set_state", recorded)
    return writes


def _ship_lines(env: Any, n: int, lines: list[bytes], **overrides: Any) -> str:
    """Stage batch `n` whose body is `lines`, as `_ship` stages records."""
    payloads = list(fmt.slice_parts(lines, fmt.MAX_PART_CHARS))
    head = kit.header(_cfg(), total_parts=len(payloads), **overrides)
    env.store.stage(_id(n), head, payloads, at=n)
    return _id(n)


REFUSED_AFTER_B = (
    "VALIDATION_FAILED: index shipment refused: the shipment at bbbbbbbbbbbb was not "
    "applied to its end and its rows are in this deployment's index; ship a complete snapshot"
)


async def test_after_a_batch_fails_part_way_only_a_complete_snapshot_applies(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delta that fails in its second round leaves the rows of its first under a head
    it never moved. A delta on that head would then apply over them: every path the
    failed one changed and the next does not name would keep the failed one's content.
    The entry's state has named the batch since its apply began, and until a complete
    snapshot is applied no other delta is."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    first = [_file("src/a.py", "f", commit=A), _file("src/b.py", "h", commit=A)]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"
    assert _mark(env) == ("", "")  # named while it was applied, emptied at its end

    changed, broken = _file("src/a.py", "f", "g", commit=B), _file("src/b.py", "h", "i", commit=B)
    lines = [*fmt.encode_lines([changed]), _tampered(broken, content="def h(): pass\n")]
    failed = _ship_lines(env, 2, lines, commit_sha=B, base_sha=A, paths=2)
    assert await _apply(env, failed) == "failed"
    assert env.store.batch(failed)["paths_applied"] == 1
    assert _mark(env) == (failed, B)
    state = env.store.state_of(ORG, NS)
    assert state["git_head"][0] == A  # the head it never moved, over rows of commit B
    assert sorted(r["name"] for r in env.store.live("code_symbols", ORG, NS)) == ["f", "g", "h"]

    # a delta on that head is refused before it begins, and the row goes on naming the other
    written = len(env.store.inserts)
    delta = _ship(env, 3, [_file("src/c.py", "k", commit=C)], commit_sha=C, base_sha=A)
    assert await _apply(env, delta) == "failed"
    refused = env.store.batch(delta)
    assert (refused["error"], refused["cursor"]) == (REFUSED_AFTER_B, "")
    assert len(env.store.inserts) == written and _mark(env) == (failed, B)
    health = _health(env)
    assert health is not None and health.failing and "ship a complete snapshot" in health.error

    # a complete snapshot takes the row over as it begins, and empties it after its head
    whole = [*first, _file("src/c.py", "k", commit=C)]
    names = _named(env, monkeypatch)
    snapshot = _ship(env, 4, whole, commit_sha=C)
    assert await _apply(env, snapshot) == "applied"
    assert names == [(snapshot, A), ("", C)]
    assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"][0] == C
    assert sorted(r["name"] for r in env.store.live("code_symbols", ORG, NS)) == ["f", "h", "k"]
    # and a delta after it applies
    after = _ship(env, 5, [_file("src/d.py", "m", commit=B)], commit_sha="d" * 40, base_sha=C)
    assert await _apply(env, after) == "applied"
    assert env.store.state_of(ORG, NS)["git_head"][0] == "d" * 40


async def test_a_batch_refused_before_it_begins_leaves_no_name_and_no_cursor(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delta refused at its base check, and a batch whose header no longer fits, are
    refused before their apply begins: the entry's state names neither, their rows take
    no cursor, the index is as it was, and the next delta applies."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    names = _named(env, monkeypatch)
    wrong = _ship(env, 2, [_file("src/b.py", "g", commit=C)], commit_sha=C, base_sha=B)
    assert await _apply(env, wrong) == "failed"
    assert "the batch follows bbbbbbbbbbbb" in env.store.batch(wrong)["error"]
    unfit = _ship(env, 3, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    with monkeypatch.context() as upgraded:
        upgraded.setattr(fmt, "FORMAT_VERSION", fmt.FORMAT_VERSION + 1)
        assert await _apply(env, unfit) == "failed"
    assert names == [] and _mark(env) == ("", "")
    assert [env.store.batch(b)["cursor"] for b in (wrong, unfit)] == ["", ""]

    right = _ship(env, 4, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, right) == "applied"
    assert env.store.state_of(ORG, NS)["git_head"][0] == B and names == [(right, A), ("", B)]


async def test_the_state_names_a_batch_and_its_row_has_a_cursor_before_its_first_round(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A round writes what it buffered even when it raises, so a batch that fails in its
    first round can have left rows. The batch row takes the cursor of the start of its
    body before the batch's parts are read, when the state names no batch yet, and the
    entry's state names the batch before that round. Both are there however the round
    ends, and the row says that the apply began."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    delta = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    seen: list[tuple[str, Any, Any]] = []
    write = env.store.write_paths_batch

    async def written(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        seen.append(("row", changes.get("cursor"), _mark(env)))
        return dict(await write(row, **changes))

    async def a_defect(*_a: Any, **_k: Any) -> Any:
        seen.append(("round", env.store.batch(delta)["cursor"], _mark(env)))
        raise KeyError("a defect")

    with monkeypatch.context() as broken:
        broken.setattr(env.store, "write_paths_batch", written)
        broken.setattr(apply, "apply_snapshot", a_defect)
        assert await _apply(env, delta) == "failed"
    # the row took the cursor before the state named the batch, and the round found both
    assert seen[:2] == [("row", START, ("", "")), ("round", START, (delta, B))]
    batch = env.store.batch(delta)
    assert (batch["error"], batch["cursor"], batch["paths_applied"]) == ("KeyError", START, 0)
    assert _mark(env) == (delta, B)
    first_at = env.store.batch(_id(1))["created_at"]
    assert await env.store.later_paths_batch_begun(ORG, NS, first_at)


async def test_a_batch_cut_by_the_budget_goes_on_under_its_own_name(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry's state names a batch from its first write to the index for as long
    as its apply lasts. A delta the pass's budget cut after a round is the batch the
    state names: the next pass does not refuse it, and its finish empties the row. A
    batch that a later pass refuses before its records (the deployment was upgraded in
    between) stays named: its first pass wrote rows."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    files = [_file(f"src/f{i}.py", f"f{i}", commit=B) for i in range(3)]
    delta = _ship(env, 2, files, commit_sha=B, base_sha=A)
    env.clock.allow(1)
    assert await _apply(env, delta) == "partial"
    assert _mark(env) == (delta, B) and env.store.batch(delta)["paths_applied"] == 1
    env.clock.allow(float("inf"))
    names = _named(env, monkeypatch)
    assert await _apply(env, delta) == "applied"
    assert names == [("", B)] and env.store.state_of(ORG, NS)["git_head"][0] == B

    more = [_file(f"src/g{i}.py", f"g{i}", commit=C) for i in range(3)]
    cut = _ship(env, 3, more, commit_sha=C, base_sha=B)
    env.clock.allow(1)
    assert await _apply(env, cut) == "partial"
    env.clock.allow(float("inf"))
    with monkeypatch.context() as upgraded:
        upgraded.setattr(fmt, "FORMAT_VERSION", fmt.FORMAT_VERSION + 1)
        assert await _apply(env, cut) == "failed"
    assert _mark(env) == (cut, C) and env.store.state_of(ORG, NS)["git_head"][0] == B
    assert len(env.store.live("code_files", ORG, NS)) == 5


async def test_a_batch_that_writes_no_row_of_the_index_is_never_named(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry's state names a batch right before its first write to the index. A
    batch the pass's budget stops before its first round, a batch whose first record is
    refused and a delta that holds no record write none, and the state names none of
    them: the refused one blocks no later delta. The one the budget stops has not been
    read, so its row takes no cursor and it overtakes no older batch. The other two
    were read: their rows have the start cursor, and they count as begun."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    first_at = env.store.batch(_id(1))["created_at"]
    names = _named(env, monkeypatch)

    # the budget is spent before the first round: nothing is written, and the next pass
    # begins the batch as it applies its first round
    late = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    env.clock.allow(0)
    assert await _apply(env, late) == "partial"
    assert names == [] and env.store.batch(late)["cursor"] == ""
    assert not await env.store.later_paths_batch_begun(ORG, NS, first_at)
    env.clock.allow(float("inf"))
    assert await _apply(env, late) == "applied"
    assert names == [(late, A), ("", B)]

    # the first record is refused: the batch is failed, and a delta on the same base applies
    refused = _tampered(_file("src/c.py", "h", commit=C), content="def h(): pass\n")
    bad = _ship_lines(env, 3, [refused], commit_sha=C, base_sha=B, paths=1)
    assert await _apply(env, bad) == "failed"
    failed = env.store.batch(bad)
    assert failed["error"].startswith("VALIDATION_FAILED: path record 1 of the batch: ")
    assert (failed["cursor"], names[2:], _mark(env)) == (START, [], ("", ""))
    assert await env.store.later_paths_batch_begun(ORG, NS, env.store.batch(late)["created_at"])
    good = _ship(env, 4, [_file("src/c.py", "h", commit=C)], commit_sha=C, base_sha=B)
    assert await _apply(env, good) == "applied"
    assert names[2:] == [(good, B), ("", C)]

    # a delta with no record applies and is never named; applied, it counts as begun
    quiet = _ship(env, 5, [], commit_sha=C, base_sha=C)
    assert await _apply(env, quiet) == "applied"
    assert names[4:] == [] and env.store.batch(quiet)["cursor"] == START
    assert await env.store.later_paths_batch_begun(ORG, NS, env.store.batch(good)["created_at"])


async def test_a_snapshot_with_no_record_is_named_before_it_retires_its_first_path(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A complete snapshot that holds no record writes its first rows when it retires
    the paths it does not list. Its row takes the start cursor before its list is read,
    and the entry's state names it before the first of those rounds writes; its finish
    empties the row."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    first = [_file("src/a.py", "f", commit=A), _file("src/b.py", "h", commit=A)]
    assert await _apply(env, _ship(env, 1, first, commit_sha=A)) == "applied"
    names = _named(env, monkeypatch)
    empty = _ship(env, 2, [], commit_sha=B)
    seen: list[tuple[Any, str]] = []
    insert = env.store.insert_rows

    async def inserted(table: str, rows: list[dict[str, Any]]) -> None:
        seen.append((_mark(env), env.store.batch(empty)["cursor"]))
        await insert(table, rows)

    with monkeypatch.context() as retiring:
        retiring.setattr(env.store, "insert_rows", inserted)
        assert await _apply(env, empty) == "applied"
    # two rounds of one path each, and every insert of both came after the two marks
    assert len(seen) >= 2 and set(seen) == {((empty, B), START)}
    assert names == [(empty, A), ("", B)]
    assert env.store.live("code_files", ORG, NS) == []
    assert env.store.state_of(ORG, NS)["git_head"] == (B, "snapshot")
    # a snapshot with no record and nothing to retire writes nothing and is never named
    again = _ship(env, 3, [], commit_sha=C)
    assert await _apply(env, again) == "applied"
    assert names[2:] == [] and env.store.batch(again)["cursor"] == START
    # it never takes the row over, and empties it at its end all the same: the index is
    # whole after a complete snapshot, and a delta after it applies
    await env.store.set_state(ORG, NS, "index_shipment_unfinished", _id(9), detail=A)
    whole = _ship(env, 4, [], commit_sha=C)
    assert await _apply(env, whole) == "applied"
    assert names[2:] == [(_id(9), C), ("", C)] and env.store.batch(whole)["cursor"] == START
    delta = _ship(env, 5, [_file("src/c.py", "k", commit=A)], commit_sha=A, base_sha=C)
    assert await _apply(env, delta) == "applied"


def _upload(env: Any, batch_id: str, seq: int, payload: str) -> Any:
    """An upload of one part at the point where it stores the part (`_store_part`):
    under the part's lease, after the checks made there."""
    from server.code.api.models_paths import CodePathsIngestInput

    part = CodePathsIngestInput(org=ORG, namespace=NS, batch_id=batch_id, seq=seq, payload=payload)
    return paths_ingest._store_part(env.store, ORG, NS, part, "pending", int(time.time()))


async def test_a_batch_the_worker_has_read_takes_no_part_in_place_of_one_that_is_gone(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker takes a batch before it reads any part of it: by its first read the
    batch row has the start cursor, and the read is sequentially consistent. A part
    whose row is gone after that read is not stored again with other content: the
    offsets the worker goes on from are counted in the bytes it read. Written only
    before the first round's write, the cursor would let that upload in."""
    from server.core.ch import sequential_reads_active

    batch_id = _ship(env, 1, [_file(f"src/f{i}.py", f"f{i}") for i in range(3)])
    key = (ORG, NS, batch_id)
    env.store.batches[key]["created_at"] = naive_utc_now()  # inside the days it takes parts
    _, other = kit.parts([_file("src/other.py", "k")], cfg=_cfg())
    read, at_the_read = env.store.paths_parts, []

    async def read_then_gone(org: str, ns: str, bid: str, first: int, limit: int) -> Any:
        rows = await read(org, ns, bid, first, limit)
        if not at_the_read:
            at_the_read.extend([sequential_reads_active(), env.store.batch(batch_id)["cursor"]])
            del env.store.parts[key][0]  # the part's row expires
            with pytest.raises(ValidationError) as refused:
                await _upload(env, batch_id, 0, other[0])
            assert "is being applied and part 0 of it is no longer stored" in refused.value.message
            at_the_read.append(refused.value.to_detail()["code"])
        return rows

    monkeypatch.setattr(env.store, "paths_parts", read_then_gone)
    assert await _apply(env, batch_id) == "applied"  # from the bytes it read
    assert at_the_read == [True, START, "BATCH_CONFLICT"] and 0 not in env.store.parts[key]
    assert _mark(env) == ("", "")
    assert sorted(r["path"] for r in env.store.live("code_files", ORG, NS)) == [
        "src/f0.py",
        "src/f1.py",
        "src/f2.py",
    ]


async def test_a_part_stored_again_before_the_take_is_the_part_the_worker_reads(
    env: Any,
) -> None:
    """A part expires while its batch waits for the worker, and an upload stores that
    number again with other content: the batch is not taken, so it takes the part. The
    worker then takes the batch and reads the part that is stored, from its start."""
    batch_id = _ship(env, 1, [_file("src/a.py", "f")])
    env.store.batches[(ORG, NS, batch_id)]["created_at"] = naive_utc_now()
    del env.store.parts[(ORG, NS, batch_id)][0]  # the part's row expires
    result = await worker.run_pass()  # a part short: not ready, and not taken
    assert result.batches_applied == 0 and env.store.batch(batch_id)["cursor"] == ""
    _, again = kit.parts([_file("src/a.py", "g")], cfg=_cfg())
    await _upload(env, batch_id, 0, again[0])
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (1, 0)
    assert [r["name"] for r in env.store.live("code_symbols", ORG, NS)] == ["g"]


async def test_a_batch_the_state_names_begins_again_and_empties_the_row_at_its_end(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The state row is written before the batch row takes its cursor. A pass cut
    between the two leaves a pending batch with no cursor that the state names: its
    apply begins again without writing the row a second time, goes on, and its finish
    empties it."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    delta = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    await env.store.set_state(ORG, NS, "index_shipment_unfinished", delta, detail=B)
    # a later delta is not refused while the batch the state names, which is older, is ready
    other = _ship(env, 3, [_file("src/c.py", "k", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, other) == "waiting"
    waits = env.store.batch(other)
    assert (waits["status"], waits["error"], waits["cursor"]) == ("pending", "", "")

    names = _named(env, monkeypatch)
    cursors: list[Any] = []
    write = env.store.write_paths_batch

    async def written(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        cursors.append(changes.get("cursor"))
        return dict(await write(row, **changes))

    monkeypatch.setattr(env.store, "write_paths_batch", written)
    assert await _apply(env, delta) == "applied"
    assert names == [("", B)] and cursors[0] == START
    assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"][0] == B


# -- the worker -------------------------------------------------------------------------


def _listed(env: Any, monkeypatch: pytest.MonkeyPatch, listed: list[dict[str, Any]]) -> None:
    """The pass's list of the namespaces to visit is `listed`, as a read made before a
    lease was held gave it. The reads under a lease are the store's."""
    ready = env.store.pending_paths_batches

    async def pending(org: str = "", ns: str = "", **page: Any) -> list[dict[str, Any]]:
        if ns:
            return list(await ready(org, ns))
        return [] if page.get("after") else listed

    monkeypatch.setattr(env.store, "pending_paths_batches", pending)


def _settled(env: Any, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """(batch id, status) of each batch row the worker settles, in the order it does."""
    settled: list[tuple[str, str]] = []
    write = env.store.write_paths_batch

    async def recorded(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        if "status" in changes:
            settled.append((str(row["batch_id"]), changes["status"]))
        return dict(await write(row, **changes))

    monkeypatch.setattr(env.store, "write_paths_batch", recorded)
    return settled


async def test_a_namespace_being_erased_or_without_an_external_entry_is_not_applied(
    env: Any,
) -> None:
    erased = _ship(env, 1, [_file("src/a.py", "f")])
    # batches of a namespace this deployment indexes itself, and of one with no entry
    head, payloads = kit.parts([_file("src/a.py", "f")], cfg=_cfg())
    env.store.stage(_id(2), head, payloads, ns="code-here")
    env.store.stage(_id(3), head, payloads, ns="code-gone")
    env.erased.add((ORG, NS))
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (0, 2)
    assert env.store.batch(erased)["status"] == "pending"
    assert env.store.written() == [] and env.store.state == {} and env.registered == []
    for ns in ("code-here", "code-gone"):
        batch = env.store.batch(_id(2 if ns == "code-here" else 3), ns=ns)
        assert (batch["status"], batch["error"]) == (
            "failed",
            "VALIDATION_FAILED: the namespace has no externally indexed entry",
        )

    # the erasure is over: the batch applies, under the entry's directory row
    env.erased.clear()
    result = await worker.run_pass()
    assert (result.batches_applied, result.paths) == (1, 1)
    assert env.registered == [f"{ORG}/{NS}"]


async def test_the_batches_of_a_namespace_without_an_external_entry_are_failed_under_its_lease(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that still holds the entry may be applying the batch: it holds the
    lease, and would write the row it has in memory over the mark. So the batch is
    failed only under the lease, as the row it is then."""
    head, payloads = kit.parts([_file("src/a.py", "f")], cfg=_cfg())
    env.store.stage(_id(1), head, payloads, ns="code-here")
    name = worker.apply_lease_name(ORG, "code-here")

    def pending() -> bool:
        return bool(env.store.batch(_id(1), ns="code-here")["status"] == "pending")

    # another worker holds the namespace, then the lease table does not answer
    env.locks.seed(name, "other-host:7:zz")
    result = await worker.run_pass()
    assert (result.batches_failed, result.errors) == (0, []) and pending()
    env.locks.keys.clear()
    env.locks.down = True
    result = await worker.run_pass()
    assert (result.batches_failed, result.errors) == (0, []) and pending()
    env.locks.down = False

    held: list[bool] = []
    write = env.store.write_paths_batch

    async def write_under_the_lease(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        held.append(env.locks.holder(name) is not None)
        return dict(await write(row, **changes))

    monkeypatch.setattr(env.store, "write_paths_batch", write_under_the_lease)
    result = await worker.run_pass()
    assert result.batches_failed == 1 and held == [True] and env.locks.holder(name) is None
    batch = env.store.batch(_id(1), ns="code-here")
    assert (batch["status"], batch["error"]) == (
        "failed",
        "VALIDATION_FAILED: the namespace has no externally indexed entry",
    )

    # a batch another worker settled after the pass listed its namespace is left as it is
    env.store.stage(_id(2), head, payloads, ns="code-here", at=2)
    listed = [dict(env.store.batch(_id(2), ns="code-here"))]
    env.store.batch(_id(2), ns="code-here").update(status="applied")
    _listed(env, monkeypatch, listed)
    result = await worker.run_pass()
    assert (result.batches_failed, result.errors) == (0, []) and held == [True]
    assert env.store.batch(_id(2), ns="code-here")["status"] == "applied"


class _Registry:
    """`loom.code_repos` as the registry snapshot is read from it; `down` fails the read."""

    rows: list[dict[str, Any]] = []
    down = False

    def __init__(self, ch: Any = None) -> None:
        pass

    async def registry_rows(self) -> list[dict[str, Any]]:
        if self.down:
            raise ConnectionError("the registry did not answer")
        return [dict(row) for row in self.rows]


async def test_a_worker_reads_the_registry_before_it_fails_a_namespaces_batches(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker's snapshot of the registry can be as old as the refresh interval. An
    entry that became another instance's to index a moment ago is not in it, while a
    replica with a newer snapshot has already taken a shipment. The worker reads the
    registry before it calls the namespace unowned: a failed read fails nothing, and
    the batch is applied once the snapshot has the entry."""
    import server.code.store.index as store

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(repo_registry, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(repo_registry, "refresh_db_repos", env.read_registry)
    monkeypatch.setattr(store, "CodeRepo", _Registry)
    monkeypatch.setattr(_Registry, "rows", [])
    monkeypatch.setattr(_Registry, "down", False)
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    page = {"org": ORG, "namespace": NS, "repo": "acme/x", "row_kind": "page", "active": True}
    repo_registry.reset_for_tests()
    try:
        await repo_registry.read_registry()
        batch_id = _ship(env, 1, [_file("src/a.py", "f")])  # for the operator's entry
        # this worker's snapshot is of a registry in which a member held the namespace
        monkeypatch.setattr(_Registry, "rows", [page])
        await repo_registry.read_registry()
        assert not repos.externally_indexed(repos.repo_for_namespace(ORG, NS))
        monkeypatch.setattr(_Registry, "rows", [])  # the row is gone; the snapshot is young

        monkeypatch.setattr(_Registry, "down", True)
        result = await worker.run_pass()
        assert (result.batches_applied, result.batches_failed, result.errors) == (0, 0, [])
        assert env.store.batch(batch_id)["status"] == "pending" and env.store.written() == []

        monkeypatch.setattr(_Registry, "down", False)
        result = await worker.run_pass()
        assert (result.batches_applied, result.batches_failed) == (1, 0)
        assert env.store.batch(batch_id)["status"] == "applied"

        # a registry that still gives the namespace no such entry: the batch is failed
        monkeypatch.setattr(_Registry, "rows", [page])
        await repo_registry.read_registry()
        later = _id(2)
        head, payloads = kit.parts([_file("src/b.py", "g")], cfg=kit.entry())
        env.store.stage(later, head, payloads, at=2)
        result = await worker.run_pass()
        assert (result.batches_applied, result.batches_failed) == (0, 1)
        assert env.store.batch(later)["error"] == (
            "VALIDATION_FAILED: the namespace has no externally indexed entry"
        )
    finally:
        repo_registry.reset_for_tests()


async def test_an_apply_under_way_stops_when_its_entry_turns_local(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member adds the namespace from the Repositories page while its batch is being
    applied. The registry snapshot then lists the member's entry in place of the
    operator's, and this deployment indexes that one itself. The apply reads the
    snapshot again once it is older than the refresh interval, starts no further round,
    and the next pass fails the batch under the lease.

    The rounds it applied stay under a head it did not move, and the entry's state has
    named the batch since its apply began. So when the namespace is another instance's
    to index again, a delta on that head is refused and writes nothing, and a complete
    snapshot converges the index."""
    import server.code.store.index as store

    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(repo_registry, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(repo_registry, "refresh_db_repos", env.read_registry)
    monkeypatch.setattr(store, "CodeRepo", _Registry)
    monkeypatch.setattr(_Registry, "rows", [])
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    page = {"org": ORG, "namespace": NS, "repo": "acme/x", "row_kind": "page", "active": True}
    repo_registry.reset_for_tests()
    try:
        await repo_registry.refresh_db_repos()  # the first read: no row of the namespace
        assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
        files = [_file(f"src/f{i}.py", f"f{i}", commit=B) for i in range(3)]
        batch_id = _ship(env, 2, files, commit_sha=B, base_sha=A)
        write = env.store.write_paths_batch

        async def written_as_the_registry_changes(
            row: dict[str, Any], **changes: Any
        ) -> dict[str, Any]:
            if changes.get("paths_applied") == 1:  # added from the page during the first round
                monkeypatch.setattr(_Registry, "rows", [page])
            if changes.get("paths_applied") == 2:  # the snapshot is as old as the interval
                clock.advance(settings.code_repos_refresh_seconds)
            return dict(await write(row, **changes))

        with monkeypatch.context() as turning:
            turning.setattr(env.store, "write_paths_batch", written_as_the_registry_changes)
            assert await _apply(env, batch_id) == "waiting"
        batch = env.store.batch(batch_id)
        # the second round ran on a snapshot younger than the interval; the third did not start
        assert (batch["status"], batch["paths_applied"]) == ("pending", 2)
        turned = repos.repo_for_namespace(ORG, NS)
        assert turned is not None and (turned.source, turned.indexer) == ("registry", "local")

        result = await worker.run_pass()
        assert (result.batches_applied, result.batches_failed) == (0, 1)
        batch = env.store.batch(batch_id)
        assert (batch["status"], batch["paths_applied"], batch["error"]) == (
            "failed",
            2,
            "VALIDATION_FAILED: the namespace has no externally indexed entry",
        )
        assert len(env.store.live("code_files", ORG, NS)) == 3  # two of them the delta's
        assert env.store.state_of(ORG, NS)["git_head"][0] == A and _mark(env) == (batch_id, B)
        assert env.locks.holder(worker.apply_lease_name(ORG, NS)) is None

        # the member's row is removed: the namespace is the operator's external entry again
        monkeypatch.setattr(_Registry, "rows", [])
        await repo_registry.read_registry()
        assert repos.externally_indexed(repos.repo_for_namespace(ORG, NS))
        written = len(env.store.inserts)
        delta = _ship(env, 3, [_file("src/c.py", "k", commit=C)], commit_sha=C, base_sha=A)
        result = await worker.run_pass()
        assert (result.batches_applied, result.batches_failed) == (0, 1)
        refused = env.store.batch(delta)
        assert (refused["error"], refused["cursor"]) == (REFUSED_AFTER_B, "")
        assert len(env.store.inserts) == written and _mark(env) == (batch_id, B)

        whole = [_file("src/a.py", "f", commit=C), _file("src/c.py", "k", commit=C)]
        _ship(env, 4, whole, commit_sha=C)
        assert (await worker.run_pass()).batches_applied == 1
        assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"][0] == C
        live = sorted(r["path"] for r in env.store.live("code_files", ORG, NS))
        assert live == ["src/a.py", "src/c.py"]
        _ship(env, 5, [_file("src/d.py", "m", commit=B)], commit_sha="d" * 40, base_sha=C)
        assert (await worker.run_pass()).batches_applied == 1
        assert env.store.state_of(ORG, NS)["git_head"][0] == "d" * 40
    finally:
        repo_registry.reset_for_tests()


OVERTAKEN = (
    "VALIDATION_FAILED: index shipment refused: the batch was started before a shipment "
    "that is already applied or being applied; ship it again"
)


def _held_back(env: Any, batch_id: str) -> tuple[int, tuple[str, str]]:
    """Take the batch's last part out of the store, as an upload that has not sent it
    yet leaves it: (its number, the part)."""
    parts = env.store.parts[(ORG, NS, batch_id)]
    seq = max(parts)
    return seq, parts.pop(seq)


@pytest.mark.parametrize("later", ["applied", "half applied", "begun"])
async def test_a_batch_that_completes_after_a_later_one_began_is_failed_not_applied(
    env: Any, monkeypatch: pytest.MonkeyPatch, later: str
) -> None:
    """A batch that lacks a part is passed over, so a batch created before another can
    become complete after it. A complete snapshot applies at any head: applied late it
    would take the head back behind an applied batch, or rewrite paths that a
    half-applied one has written and does not visit again. It is failed on its row,
    before its own apply begins, and the later batch goes on. The later batch has begun
    once its row has a cursor, whether or not a round of it has finished: its first
    round may have written rows and not landed whole."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    older = _ship(env, 1, [_file("src/old.py", "old", commit=A)], commit_sha=A, part_chars=256)
    seq, part = _held_back(env, older)
    records = [_file(f"src/f{i}.py", f"f{i}", commit=B) for i in range(3)]
    newer = _ship(env, 2, records, commit_sha=B)

    if later == "half applied":
        env.clock.allow(1)  # one round starts
    if later == "begun":
        env.store.fail_inserts_into = "code_symbols"  # the first round does not land whole
    result = await worker.run_pass()
    assert result.batches_applied == int(later == "applied")
    assert result.partial == (later == "half applied")
    assert env.store.batch(older)["status"] == "pending"  # passed over: a part is missing
    began = env.store.batch(newer)
    assert began["cursor"] and (began["paths_applied"] == 0) == (later == "begun")
    assert "old" not in str(env.store.written())

    env.store.parts[(ORG, NS, older)][seq] = part  # the last part arrives
    env.clock.allow(float("inf"))
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (int(later != "applied"), 1)
    batch = env.store.batch(older)
    assert (batch["status"], batch["error"], batch["paths_applied"]) == ("failed", OVERTAKEN, 0)
    assert batch["cursor"] == "" and _mark(env) == ("", "")  # never begun, never named
    assert env.store.batch(newer)["status"] == "applied"
    # none of the older batch's rows is written, and the index is the later shipment's
    assert "old" not in str(env.store.written())
    assert env.store.state_of(ORG, NS)["git_head"] == (B, "snapshot")
    assert sorted(r["path"] for r in env.store.live("code_files", ORG, NS)) == [
        f"src/f{i}.py" for i in range(3)
    ]
    health = _health(env)
    assert health is None or health.state == "ok"  # nothing is wrong with the index


async def test_batches_in_the_order_they_were_created_both_apply(env: Any) -> None:
    first = _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A)
    second = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (2, 0)
    # and one created after an applied batch applies in a later pass
    third = _ship(env, 3, [_file("src/c.py", "h", commit=C)], commit_sha=C, base_sha=B)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (1, 0)
    assert [env.store.batch(b)["status"] for b in (first, second, third)] == ["applied"] * 3
    assert env.store.state_of(ORG, NS)["git_head"][0] == C


def _two_deltas(env: Any) -> tuple[str, str, int, tuple[str, str]]:
    """A complete snapshot at commit A, batch 1, and two deltas staged after it: one
    from A to B that still lacks its last part, and one from B to C with every part
    stored. (The delta to B, the delta to C, the number of the part held back, the
    part.)"""
    _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A)
    files = [_file(f"src/b{i}.py", f"g{i}", commit=B) for i in range(3)]
    older = _ship(env, 2, files, commit_sha=B, base_sha=A, part_chars=256)
    seq, part = _held_back(env, older)
    newer = _ship(env, 3, [_file("src/c.py", "h", commit=C)], commit_sha=C, base_sha=B)
    return older, newer, seq, part


REFUSED_OFF_B = (
    "VALIDATION_FAILED: index shipment refused: the batch follows bbbbbbbbbbbb and this "
    "deployment's index is at aaaaaaaaaaaa; ship a complete snapshot"
)


async def test_a_batch_that_becomes_ready_before_the_lease_is_held_applies_first(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass lists a namespace while the older of its two deltas lacks its last part,
    and the part arrives before the worker holds the namespace's lease. Under the lease
    the worker reads the ready batches itself, oldest first, so both deltas apply in
    order. A pass that applied what it had listed would have refused the later one for
    good, with its predecessor ready."""
    older, newer, seq, part = _two_deltas(env)
    assert await _apply(env, _id(1)) == "applied"
    take = worker._take_lease

    async def take_once_the_part_arrived(org: str, ns: str) -> Any:
        env.store.parts[(ORG, NS, older)][seq] = part
        return await take(org, ns)

    monkeypatch.setattr(worker, "_take_lease", take_once_the_part_arrived)
    settled = _settled(env, monkeypatch)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.errors) == (2, 0, [])
    assert settled == [(older, "applied"), (newer, "applied")]
    assert env.store.batch(newer)["error"] == ""
    assert env.store.state_of(ORG, NS)["git_head"] == (C, f"delta from {B[:12]}")


async def test_a_delta_waits_for_an_older_batch_that_became_ready_after_it_was_taken(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The older delta's last part arrives after the worker read the later one as the
    namespace's oldest ready batch, and before the later one's base is checked. The
    later one is off its base and is not refused: it stays pending, with no error and
    no row written, and the next pass applies the older one, then it."""
    older, newer, seq, part = _two_deltas(env)
    assert await _apply(env, _id(1)) == "applied"
    begun = env.store.later_paths_batch_begun

    async def asked_as_the_part_arrives(org: str, ns: str, created_at: Any) -> bool:
        env.store.parts[(ORG, NS, older)][seq] = part
        return bool(await begun(org, ns, created_at))

    row, state = dict(env.store.batch(newer)), env.store.state_of(ORG, NS)
    written = len(env.store.inserts)
    with monkeypatch.context() as window:
        window.setattr(env.store, "later_paths_batch_begun", asked_as_the_part_arrives)
        result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.errors) == (0, 0, [])
    assert env.store.batch(newer) == row and row["status"] == "pending"
    assert env.store.state_of(ORG, NS) == state and len(env.store.inserts) == written

    settled = _settled(env, monkeypatch)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (2, 0)
    assert settled == [(older, "applied"), (newer, "applied")]
    assert env.store.state_of(ORG, NS)["git_head"][0] == C


async def test_a_delta_whose_predecessor_stays_a_part_short_is_refused(env: Any) -> None:
    """An upload that is not finished holds nothing back: the delta after it is off its
    base, no older batch is ready, and it is refused."""
    older, newer, _, _ = _two_deltas(env)
    assert await _apply(env, _id(1)) == "applied"
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (0, 1)
    assert env.store.batch(newer)["error"] == REFUSED_OFF_B
    assert env.store.batch(older)["status"] == "pending"


async def test_a_batch_that_becomes_ready_while_another_is_applied_is_taken_next(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker reads the namespace's oldest ready batch again after each batch. So a
    delta whose last part arrives while a long earlier batch is being applied is taken
    after that batch, ahead of the later delta that follows it, and all three apply in
    one pass."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    older, newer, seq, part = _two_deltas(env)
    long = _ship(env, 1, [_file(f"src/a{i}.py", f"f{i}", commit=A) for i in range(3)], commit_sha=A)
    settled: list[tuple[str, str]] = []
    write = env.store.write_paths_batch

    async def written_as_the_part_arrives(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        if (str(row["batch_id"]), changes.get("paths_applied")) == (long, 2):
            env.store.parts[(ORG, NS, older)][seq] = part  # in the long batch's second round
        if "status" in changes:
            settled.append((str(row["batch_id"]), changes["status"]))
        return dict(await write(row, **changes))

    monkeypatch.setattr(env.store, "write_paths_batch", written_as_the_part_arrives)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.errors) == (3, 0, [])
    assert settled == [(long, "applied"), (older, "applied"), (newer, "applied")]
    assert env.store.state_of(ORG, NS)["git_head"][0] == C


async def test_a_pass_takes_three_batches_of_a_namespace_and_none_of_them_twice(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker reads the next batch from the store after each one, so the loop is
    bounded: three batches of a namespace a pass, and a batch the store gives a second
    time ends the namespace for the pass."""
    for n in range(1, 5):
        _ship(env, n, [_file("src/a.py", f"f{n}")])
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (3, 0)
    assert [env.store.batch(_id(n))["status"] for n in range(1, 5)] == ["applied"] * 3 + ["pending"]
    assert (await worker.run_pass()).batches_applied == 1

    # a delta off its base whose row cannot be failed stays pending: the read gives it again
    stuck = _ship(env, 5, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    write = env.store.write_paths_batch

    async def the_store_refuses(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        if changes.get("status") == "failed":
            raise ConnectionError("the store did not answer")
        return dict(await write(row, **changes))

    with monkeypatch.context() as down:
        down.setattr(env.store, "write_paths_batch", the_store_refuses)
        result = await worker.run_pass()
    assert (result.batches_failed, result.errors) == (1, [])
    assert env.store.batch(stuck)["status"] == "pending"
    result = await worker.run_pass()
    assert result.batches_failed == 1 and env.store.batch(stuck)["status"] == "failed"


async def test_a_begun_batch_whose_parts_are_gone_is_taken_and_failed(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored parts expire before a batch row does. A batch whose apply has begun is
    ready whatever parts are stored, so the worker takes it: the apply fails it at the
    part it cannot read, and the entry's state goes on naming it. Ready only with every
    part stored, it would stay pending and never be taken."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    files = [_file(f"src/f{i}.py", f"f{i}") for i in range(3)]
    batch_id = _ship(env, 1, files, part_chars=256)
    env.clock.allow(1)  # one round starts
    result = await worker.run_pass()
    assert result.partial and env.store.batch(batch_id)["paths_applied"] == 1
    at_part = apply._cursor(env.store.batch(batch_id)["cursor"])[0]
    env.store.parts[(ORG, NS, batch_id)].clear()  # every part expired
    env.clock.allow(float("inf"))

    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.errors) == (0, 1, [])
    batch = env.store.batch(batch_id)
    assert (batch["status"], batch["error"]) == (
        "failed",
        f"VALIDATION_FAILED: part {at_part} of the batch is no longer stored",
    )
    assert _mark(env) == (batch_id, C) and "git_head" not in env.store.state_of(ORG, NS)
    # a batch that has not begun and has no part is not ready: no pass takes it
    idle = _ship(env, 2, files)
    env.store.parts[(ORG, NS, idle)].clear()
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (0, 0)
    assert env.store.batch(idle)["status"] == "pending"


async def test_a_pass_whose_budget_is_spent_takes_no_lease_and_reads_no_batch(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once a pass's budget is spent it visits no further namespace: it takes no lease
    and reads no batch there, and the batches it did not reach are as their uploads
    left them. Named and given a cursor by such a pass, a batch would count as begun,
    and an older batch of its namespace whose last part arrived later would be failed
    as overtaken."""
    older = _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A, part_chars=256)
    seq, part = _held_back(env, older)
    newer = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B)
    budget = _Budget()
    monkeypatch.setattr(worker, "time", budget)
    listed, take = env.store.pending_paths_batches, worker._take_lease
    taken: list[str] = []

    async def listed_as_the_budget_runs_out(
        org: str = "", ns: str = "", **page: Any
    ) -> list[dict[str, Any]]:
        if not ns:  # as the namespaces before this one would have spent it
            budget.spent = True
            env.clock.allow(0)
        return list(await listed(org, ns, **page))

    async def take_recorded(org: str, ns: str) -> Any:
        taken.append(ns)
        return await take(org, ns)

    monkeypatch.setattr(worker, "_take_lease", take_recorded)
    with monkeypatch.context() as spent:
        spent.setattr(env.store, "pending_paths_batches", listed_as_the_budget_runs_out)
        result = await worker.run_pass()
    assert (result.partial, result.batches_applied, result.batches_failed) == (True, 0, 0)
    assert (result.errors, taken, env.store.state) == ([], [], {})
    assert (env.store.batch(newer)["status"], env.store.batch(newer)["cursor"]) == ("pending", "")

    # the older batch's last part arrives: nothing overtook it, and both apply in order
    budget.spent = False
    env.clock.allow(float("inf"))
    env.store.parts[(ORG, NS, older)][seq] = part
    settled = _settled(env, monkeypatch)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.partial) == (2, 0, False)
    assert settled == [(older, "applied"), (newer, "applied")] and taken == [NS]
    assert env.store.state_of(ORG, NS)["git_head"] == (B, "snapshot")


async def test_a_pass_whose_budget_runs_out_under_a_lease_reads_no_further_batch(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget runs out while a namespace's first batch is applied. The pass does not
    read the next one: it stays as its upload left it, and the pass says it is partial."""
    first = _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A)
    second = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    budget = _Budget()
    monkeypatch.setattr(worker, "time", budget)
    write, ready = env.store.write_paths_batch, env.store.pending_paths_batches
    reads: list[str] = []

    async def written_as_the_budget_runs_out(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        if changes.get("status") == "applied":
            budget.spent = True
            env.clock.allow(0)
        return dict(await write(row, **changes))

    async def read_recorded(org: str = "", ns: str = "", **page: Any) -> list[dict[str, Any]]:
        reads.append(ns)
        return list(await ready(org, ns, **page))

    with monkeypatch.context() as spending:
        spending.setattr(env.store, "write_paths_batch", written_as_the_budget_runs_out)
        spending.setattr(env.store, "pending_paths_batches", read_recorded)
        result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.partial) == (1, 0, True)
    assert reads == ["", NS]  # the list, and one read under the lease
    assert env.store.batch(first)["status"] == "applied"
    assert (env.store.batch(second)["status"], env.store.batch(second)["cursor"]) == ("pending", "")
    assert env.locks.holder(worker.apply_lease_name(ORG, NS)) is None

    budget.spent = False
    env.clock.allow(float("inf"))
    result = await worker.run_pass()
    assert (result.batches_applied, result.partial) == (1, False)
    assert env.store.state_of(ORG, NS)["git_head"][0] == B


HELD = "held"  # another org this deployment takes shipments for


def _a_page_that_waits(env: Any, monkeypatch: pytest.MonkeyPatch, why: str) -> list[str]:
    """A full page of the pass's list: namespaces of another org, each with an
    externally indexed entry and a ready batch older than any of acme's, whose batches
    wait because of `why`. Their names, in the order the list has them."""
    names = [f"code-{i:03d}" for i in range(worker._NAMESPACES_PER_PAGE)]
    entries = json.loads(settings.code_repos_json)
    entries += [
        {"org": HELD, "namespace": ns, "repo": f"held/{ns}", "indexer": "external"} for ns in names
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    with repos.derived_once():
        for i, ns in enumerate(names):
            cfg = repos.repo_for_namespace(HELD, ns)
            assert repos.externally_indexed(cfg)
            head, payloads = kit.parts([_file("src/a.py", "f")], cfg=cfg)
            env.store.stage(_id(1000 + i), head, payloads, org=HELD, ns=ns, at=i)
    if why == "a lease held elsewhere":
        for ns in names:
            env.locks.seed(worker.apply_lease_name(HELD, ns), "other-host:7:zz")
    elif why == "model calls switched off":
        env.switched_off.add(HELD)
    else:
        env.erased.update((HELD, ns) for ns in names)
    return names


def _pages_read(env: Any, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The batch each read of a pass's list was asked to start after, as (namespace,
    batch id); None for the first page."""
    pages: list[Any] = []
    ready = env.store.pending_paths_batches

    async def read(org: str = "", ns: str = "", **page: Any) -> list[dict[str, Any]]:
        if not ns:
            after = page.get("after")
            pages.append(after and (after["namespace"], str(after["batch_id"])))
        return list(await ready(org, ns, **page))

    monkeypatch.setattr(env.store, "pending_paths_batches", read)
    return pages


def _visited(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The namespaces a pass asks the lease of, in the order it does."""
    visited: list[str] = []
    take = worker._take_lease

    async def take_recorded(org: str, ns: str) -> Any:
        visited.append(ns)
        return await take(org, ns)

    monkeypatch.setattr(worker, "_take_lease", take_recorded)
    return visited


@pytest.mark.parametrize(
    "why", ["a lease held elsewhere", "model calls switched off", "an erasure"]
)
async def test_a_pass_reaches_the_namespaces_after_a_page_whose_batches_all_wait(
    env: Any, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """The first page of a pass's list is all namespaces whose batches wait, this pass
    and the ones after it: another worker holds their leases, their org's model calls
    are off, or they are being erased. The pass reads the page after it and applies
    the batch of a namespace there. Read as one list of a page's length, those
    namespaces are every pass's whole list, and no other namespace is visited."""
    waiting = _a_page_that_waits(env, monkeypatch, why)
    behind = _ship(env, 1, [_file("src/a.py", "f")], at=len(waiting))
    pages = _pages_read(env, monkeypatch)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.partial) == (1, 0, False)
    assert result.errors == [] and env.store.batch(behind)["status"] == "applied"
    assert env.store.state_of(ORG, NS)["git_head"][0] == C
    rows = [env.store.batch(_id(1000 + i), HELD, ns) for i, ns in enumerate(waiting)]
    assert {(row["status"], row["cursor"]) for row in rows} == {("pending", "")}
    assert all(env.store.state_of(HELD, ns) == {} for ns in waiting)
    # two reads: the first page, and the page after its last batch
    assert pages == [None, (waiting[-1], str(rows[-1]["batch_id"]))]


async def test_a_namespace_that_a_later_page_names_again_is_visited_once(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass takes three batches of a namespace. The fourth is then the namespace's
    oldest ready batch, and it is younger than the last batch of the page, so the page
    after names the namespace again. The pass does not visit it a second time: the
    fourth batch waits for the next pass, as it does when the list is one page."""
    monkeypatch.setattr(worker, "_NAMESPACES_PER_PAGE", 2)
    _ship(env, 1, [_file("src/a.py", "f1")])
    head, payloads = kit.parts([_file("src/a.py", "f")], cfg=_cfg())
    other = env.store.stage(_id(2), head, payloads, ns="code-y", at=2)
    env.locks.seed(worker.apply_lease_name(ORG, "code-y"), "other-host:7:zz")
    for n in (3, 4, 5):
        _ship(env, n, [_file("src/a.py", f"f{n}")])
    visited, pages = _visited(monkeypatch), _pages_read(env, monkeypatch)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.partial) == (3, 0, False)
    assert visited == [NS, "code-y"]
    statuses = [env.store.batch(_id(n))["status"] for n in (1, 3, 4, 5)]
    assert statuses == ["applied"] * 3 + ["pending"]
    # the page after the first one was read, and it named the namespace by its fourth batch
    assert pages == [None, ("code-y", _id(2))]
    again = await env.store.pending_paths_batches(namespaces=2, after=other)
    assert [(r["namespace"], str(r["batch_id"])) for r in again] == [(NS, _id(5))]

    # the next pass: the namespace stands behind the other one now, by its fourth batch
    assert (await worker.run_pass()).batches_applied == 1
    assert visited == [NS, "code-y", "code-y", NS]


async def test_a_pass_whose_budget_is_spent_visits_no_namespace_of_the_page_it_then_reads(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The budget ends the reading of the list as it ends a namespace's batches. The
    pass visits no namespace that a page names once the budget is spent, and says it
    is partial; the next pass visits them."""
    monkeypatch.setattr(worker, "_NAMESPACES_PER_PAGE", 2)
    head, payloads = kit.parts([_file("src/a.py", "f")], cfg=_cfg())
    for n, ns in ((1, "code-y"), (3, "code-z")):
        env.store.stage(_id(n), head, payloads, ns=ns, at=n)
        env.locks.seed(worker.apply_lease_name(ORG, ns), "other-host:7:zz")
    applied = _ship(env, 2, [_file("src/a.py", "f")])
    budget = _Budget()
    monkeypatch.setattr(worker, "time", budget)
    visited, ready = _visited(monkeypatch), env.store.pending_paths_batches

    async def read(org: str = "", ns: str = "", **page: Any) -> list[dict[str, Any]]:
        if not ns and page.get("after"):  # as the first page's namespaces would have spent it
            budget.spent = True
        return list(await ready(org, ns, **page))

    with monkeypatch.context() as spent:
        spent.setattr(env.store, "pending_paths_batches", read)
        result = await worker.run_pass()
    assert (result.batches_applied, result.partial, result.errors) == (1, True, [])
    assert visited == ["code-y", NS] and env.store.batch(applied)["status"] == "applied"

    budget.spent = False
    result = await worker.run_pass()
    assert (result.batches_applied, result.partial) == (0, False)
    assert visited[2:] == ["code-y", "code-z"]


async def test_two_workers_do_not_apply_one_namespace_at_once(env: Any) -> None:
    batch_id = _ship(env, 1, [_file("src/a.py", "f")])
    name = worker.apply_lease_name(ORG, NS)
    assert name == "code_paths_apply:acme/code-x"
    env.locks.seed(name, "other-host:7:zz")
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (0, 0)
    assert env.store.batch(batch_id)["status"] == "pending" and env.store.written() == []

    # the other worker is done: the lease is taken, held while the namespace is applied,
    # and released after
    env.locks.keys.clear()
    result = await worker.run_pass()
    assert result.batches_applied == 1 and env.locks.holder(name) is None


async def test_a_lease_store_that_does_not_answer_applies_nothing_and_fails_nothing(
    env: Any,
) -> None:
    """The lease orders a namespace's applies, so nothing of it is applied without one:
    its batches wait for the next pass, and the pass counts no error for them."""
    batch_id = _ship(env, 1, [_file("src/a.py", "f")])
    env.locks.down = True
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.errors) == (0, 0, [])
    assert env.store.batch(batch_id)["status"] == "pending"
    assert env.store.written() == [] and env.store.state == {} and env.registered == []

    env.locks.down = False
    result = await worker.run_pass()
    assert result.batches_applied == 1 and env.store.batch(batch_id)["status"] == "applied"


async def test_a_batch_another_worker_applied_since_the_pass_listed_it_is_not_applied_again(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass lists the namespaces to visit before it holds a lease. A worker whose list
    held a complete snapshot, and which then finds that another worker applied it and
    the delta after it, applies nothing: under the lease it reads the namespace's ready
    batches itself, and the snapshot is not one. A complete snapshot has no base to
    refuse it, and applied again it would take the index back to its commit."""
    first = _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A)
    listed = [dict(env.store.batch(first))]  # as this worker's pass listed it: pending
    later = [_file("src/a.py", "f", "g", commit=B), _file("src/b.py", "h", commit=B)]
    _ship(env, 2, later, commit_sha=B, base_sha=A)
    assert (await worker.run_pass()).batches_applied == 2  # the other worker's pass

    _listed(env, monkeypatch, listed)
    written, row = len(env.store.inserts), dict(env.store.batch(first))
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.paths) == (0, 0, 0)
    assert result.errors == []
    assert len(env.store.inserts) == written and env.store.batch(first) == row
    assert env.store.state_of(ORG, NS)["git_head"][0] == B
    assert sorted(r["name"] for r in env.store.live("code_symbols", ORG, NS)) == ["f", "g", "h"]
    assert env.locks.holder(worker.apply_lease_name(ORG, NS)) is None


async def test_a_pass_continues_a_batch_at_the_cursor_it_reads_under_the_lease(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another worker applied two rounds of the batch after this pass listed it. The row
    read under the lease carries their cursor: the pass applies the third record alone."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    records = [_file(f"src/f{i}.py", f"f{i}") for i in range(3)]
    batch_id = _ship(env, 1, records)
    listed = [dict(env.store.batch(batch_id))]  # no cursor yet
    env.clock.allow(2)
    assert await _apply(env, batch_id) == "partial"  # the other worker's two rounds
    assert env.store.batch(batch_id)["paths_applied"] == 2 and listed[0]["cursor"] == ""

    _listed(env, monkeypatch, listed)
    env.clock.allow(float("inf"))
    rounds = _rounds_read(monkeypatch)
    result = await worker.run_pass()
    assert (result.batches_applied, result.paths) == (1, 1)
    assert rounds == [["src/f2.py"]]
    assert env.store.batch(batch_id)["paths_applied"] == 3


async def test_a_batch_waits_while_its_org_has_model_calls_switched_off(env: Any) -> None:
    batch_id = _ship(env, 1, [_file("src/a.py", "f")])
    env.switched_off.add(ORG)
    result = await worker.run_pass()
    assert result.batches_applied == 0 and env.store.batch(batch_id)["status"] == "pending"
    assert env.store.written() == [] and env.store.state == {}
    env.switched_off.clear()
    assert (await worker.run_pass()).batches_applied == 1


def _suspend(monkeypatch: pytest.MonkeyPatch, suspended: set[str] | None) -> None:
    """The org registry of a cell: `work_refused` lists the orgs in `suspended`, or says
    that the cell gate is shut for None, and `takes_work` refuses them as they are when
    it is asked."""

    async def work_refused() -> list[str] | None:
        return None if suspended is None else sorted(suspended)

    def takes_work(org: str, refused: Any) -> bool:
        return suspended is not None and org not in suspended

    monkeypatch.setattr(org_registry, "work_refused", work_refused)
    monkeypatch.setattr(org_registry, "takes_work", takes_work)


@pytest.mark.parametrize("gate", ["suspended", "shut"])
async def test_a_suspended_orgs_batches_wait_as_they_are_and_apply_once_it_is_active(
    env: Any, monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    """The org is suspended on the cell, or the cell gate is shut. Its ready batch is
    not taken, no lease is taken for it and nothing is written; nor is the batch of its
    namespace that has no externally indexed entry failed. Once the org is active the
    next pass applies the one and fails the other."""
    ready = _ship(env, 1, [_file("src/a.py", "f")])
    with repos.derived_once():
        head, payloads = kit.parts([_file("src/a.py", "f")], cfg=_cfg("code-here"))
    env.store.stage(_id(2), head, payloads, ns="code-here", at=2)  # an entry indexed here
    suspended: set[str] = {ORG}
    _suspend(monkeypatch, suspended if gate == "suspended" else None)
    take, taken = worker._take_lease, []

    async def take_recorded(org: str, ns: str) -> Any:
        taken.append(ns)
        return await take(org, ns)

    monkeypatch.setattr(worker, "_take_lease", take_recorded)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.errors) == (0, 0, [])
    assert taken == [] and env.store.written() == [] and env.store.state == {}
    rows = [env.store.batch(ready), env.store.batch(_id(2), ns="code-here")]
    assert {(row["status"], row["cursor"], row["error"]) for row in rows} == {("pending", "", "")}

    suspended.clear()
    _suspend(monkeypatch, suspended)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (1, 1)
    assert env.store.batch(ready)["status"] == "applied"
    assert env.store.batch(_id(2), ns="code-here")["status"] == "failed"


async def test_a_begun_batch_of_a_suspended_org_waits_at_its_cursor(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A delta's first round is applied, and then its org is suspended. The batch is not
    carried to its end: it stays at its cursor, still named as unfinished in the state,
    and the head stays where it was. Once the org is active the next pass finishes it."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    files = [_file(f"src/g{i}.py", f"g{i}", commit=B) for i in range(2)]
    begun = _ship(env, 2, files, commit_sha=B, base_sha=A)
    env.clock.allow(1)
    assert await _apply(env, begun) == "partial"
    row = dict(env.store.batch(begun))
    written = len(env.store.written())

    env.clock.allow(float("inf"))
    suspended: set[str] = {ORG}
    _suspend(monkeypatch, suspended)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.errors) == (0, 0, [])
    assert env.store.batch(begun) == row and len(env.store.written()) == written
    assert _mark(env) == (begun, B) and env.store.state_of(ORG, NS)["git_head"][0] == A

    suspended.clear()
    assert (await worker.run_pass()).batches_applied == 1
    assert _mark(env) == ("", "") and env.store.state_of(ORG, NS)["git_head"][0] == B


async def test_an_org_suspended_while_its_namespace_is_visited_takes_no_further_batch(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The org is suspended as its first batch is applied. The pass reads no further
    batch of it: the next one waits as its upload left it."""
    first = _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A)
    second = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    suspended: set[str] = set()
    _suspend(monkeypatch, suspended)
    write = env.store.write_paths_batch

    async def suspended_once_applied(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        if changes.get("status") == "applied":
            suspended.add(ORG)
        return dict(await write(row, **changes))

    monkeypatch.setattr(env.store, "write_paths_batch", suspended_once_applied)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (1, 0)
    assert env.store.batch(first)["status"] == "applied"
    assert (env.store.batch(second)["status"], env.store.batch(second)["cursor"]) == (
        "pending",
        "",
    )


async def test_an_org_suspended_while_its_unowned_namespace_is_visited_has_no_further_batch_failed(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace that has no externally indexed entry holds two ready batches. The org
    is suspended once the first is failed: the second stays as its upload left it, not
    failed and still ready. Once the org is active the next pass fails it."""
    with repos.derived_once():
        head, payloads = kit.parts([_file("src/a.py", "f")], cfg=_cfg("code-here"))
    for n in (1, 2):
        env.store.stage(_id(n), head, payloads, ns="code-here", at=n)
    suspended: set[str] = set()
    _suspend(monkeypatch, suspended)
    write = env.store.write_paths_batch

    async def suspended_once_failed(row: dict[str, Any], **changes: Any) -> dict[str, Any]:
        if changes.get("status") == "failed":
            suspended.add(ORG)
        return dict(await write(row, **changes))

    with monkeypatch.context() as during:
        during.setattr(env.store, "write_paths_batch", suspended_once_failed)
        result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (0, 1)
    assert env.store.batch(_id(1), ns="code-here")["status"] == "failed"
    second = env.store.batch(_id(2), ns="code-here")
    assert (second["status"], second["cursor"], second["error"]) == ("pending", "", "")
    [ready] = await env.store.pending_paths_batches(ORG, "code-here")
    assert str(ready["batch_id"]) == _id(2)

    suspended.clear()
    assert (await worker.run_pass()).batches_failed == 1
    assert env.store.batch(_id(2), ns="code-here")["status"] == "failed"


async def test_an_org_suspended_before_its_entry_is_read_has_nothing_written(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The org is suspended after the visit's first check, while the lease and the entry
    are read. Nothing is written for it: the namespace is not registered and its ready
    batch is not taken."""
    ready = _ship(env, 1, [_file("src/a.py", "f")])
    suspended: set[str] = set()
    _suspend(monkeypatch, suspended)

    async def switched_off(org: str) -> bool:
        suspended.add(org)  # the last read before the namespace's first write
        return False

    monkeypatch.setattr(customer, "switched_off", switched_off)
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, env.registered) == (0, 0, [])
    assert (env.store.batch(ready)["status"], env.store.batch(ready)["cursor"]) == ("pending", "")


@pytest.mark.parametrize("entry", ["external", "gone"])
async def test_an_org_suspended_while_its_ready_batch_is_read_has_the_batch_left_as_it_is(
    env: Any, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """The org is suspended while the read of a namespace's ready batch is in flight,
    for an entry that takes shipments (the batch would be taken) and for a namespace
    with no externally indexed entry (the batch would be failed). The batch is left as
    it is: pending, with no cursor and no error. Once the org is active the next pass
    applies or fails it."""
    ns = NS if entry == "external" else "code-here"
    with repos.derived_once():
        head, payloads = kit.parts([_file("src/a.py", "f")], cfg=_cfg(ns))
    env.store.stage(_id(1), head, payloads, ns=ns, at=1)
    suspended: set[str] = set()
    _suspend(monkeypatch, suspended)
    ready = env.store.pending_paths_batches

    async def suspended_as_it_reads(org: str = "", ns: str = "", **page: Any) -> Any:
        if ns:  # the read under the lease
            suspended.add(org)
        return await ready(org, ns, **page)

    with monkeypatch.context() as during:
        during.setattr(env.store, "pending_paths_batches", suspended_as_it_reads)
        result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed, result.errors) == (0, 0, [])
    row = env.store.batch(_id(1), ns=ns)
    assert (row["status"], row["cursor"], row["error"]) == ("pending", "", "")
    assert env.store.state == {}

    suspended.clear()
    result = await worker.run_pass()
    assert (result.batches_applied, result.batches_failed) == (
        (1, 0) if entry == "external" else (0, 1)
    )


async def test_a_batch_cut_by_the_pass_ends_its_namespace_for_the_pass(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The batches after a cut one follow its commit: none of them is started."""
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    first = _ship(
        env, 1, [_file(f"src/f{i}.py", f"f{i}", commit=A) for i in range(3)], commit_sha=A
    )
    second = _ship(env, 2, [_file("src/g.py", "g", commit=B)], commit_sha=B, base_sha=A)
    env.clock.allow(2)  # two rounds start
    result = await worker.run_pass()
    assert result.partial and (result.batches_applied, result.paths) == (0, 2)
    assert env.store.batch(first)["paths_applied"] == 2
    assert env.store.batch(second)["status"] == "pending"
    assert env.store.batch(second)["paths_applied"] == 0

    env.clock.allow(float("inf"))
    result = await worker.run_pass()
    assert (result.batches_applied, result.partial, result.paths) == (2, False, 2)
    assert env.store.state_of(ORG, NS)["git_head"][0] == B


async def test_the_worker_resolves_the_history_bound_again_each_pass(env: Any) -> None:
    """The ledger gains the head's own change after the shipment was applied."""
    chain = [(B, 1_700_000_300), (A, 1_700_000_200)]
    batch_id = _ship(env, 1, [_file("src/a.py", "f", commit=B)], commit_sha=B, chain=chain)
    assert (await worker.run_pass()).batches_applied == 1
    # no ledger change among the head's commits yet: the head's own committer time
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000300", B)
    env.store.ledger = {B: 1_700_000_900}
    await worker.run_pass()
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000900", B)
    # while the namespace is being erased nothing is written for it
    env.store.ledger = {B: 1_700_001_000}
    env.erased.add((ORG, NS))
    await worker.run_pass()
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000900", B)
    assert env.store.batch(batch_id)["status"] == "applied"


async def test_the_bound_is_resolved_from_the_kept_chain_once_the_batch_row_is_gone(
    env: Any,
) -> None:
    """A batch row expires by its TTL; the state row the apply keeps the chain in does
    not. An entry that ships nothing for longer than that still has its bound resolved
    every pass."""
    chain = [(B, 1_700_000_300), (A, 1_700_000_200)]
    batch_id = _ship(env, 1, [_file("src/a.py", "f", commit=B)], commit_sha=B, chain=chain)
    assert (await worker.run_pass()).batches_applied == 1
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000300", B)
    del env.store.batches[(ORG, NS, batch_id)], env.store.parts[(ORG, NS, batch_id)]

    env.store.ledger = {A: 1_700_000_250}
    await worker.run_pass()
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000250", B)
    assert worker._shipped_chain(await env.store.all_state(ORG, NS)) == chain


async def test_a_kept_chain_of_another_commit_than_the_head_resolves_no_bound(env: Any) -> None:
    """The chain row is of the commit its shipment was at. A head at another commit, a
    row without a chain and a detail that is no chain resolve nothing: the bound of the
    earlier head stays, which the reads ignore."""
    chain = [(B, 1_700_000_300), (A, 1_700_000_200)]
    _ship(env, 1, [_file("src/a.py", "f", commit=B)], commit_sha=B, chain=chain)
    assert (await worker.run_pass()).batches_applied == 1
    assert worker._shipped_chain(await env.store.all_state(ORG, NS)) == chain

    # a shipment at another commit whose header carries no chain: the earlier head's goes
    _ship(env, 2, [_file("src/a.py", "f", commit=C)], commit_sha=C)
    assert (await worker.run_pass()).batches_applied == 1
    state = env.store.state_of(ORG, NS)
    assert (state["git_head"][0], state["index_shipment_chain"]) == (C, (C, "[]"))
    assert worker._shipped_chain(await env.store.all_state(ORG, NS)) == []
    env.store.ledger = {B: 1_700_000_900}
    await worker.run_pass()
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000300", B)

    row = env.store.state[(ORG, NS, "index_shipment_chain")]
    row.update(value=B, detail=index_state.chain_detail(chain))  # the head is at C
    assert worker._shipped_chain(await env.store.all_state(ORG, NS)) == []
    row.update(value=C, detail='{"sha": 1}')
    assert worker._shipped_chain(await env.store.all_state(ORG, NS)) == []
    row.update(value=C, detail=index_state.chain_detail([(C, 1_700_000_400), *chain]))
    shipped = worker._shipped_chain(await env.store.all_state(ORG, NS))
    assert shipped == [(C, 1_700_000_400), *chain]
    await worker.run_pass()
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000900", C)


def test_a_chain_rows_detail_reads_back_and_any_other_detail_holds_no_chain() -> None:
    chain = [(B, 1_700_000_300), (A, 1_700_000_200)]
    detail = index_state.chain_detail(chain)
    assert detail == f'[["{B}",1700000300],["{A}",1700000200]]'
    assert index_state.chain_of(detail) == chain
    assert index_state.chain_detail([]) == "[]" and index_state.chain_of("[]") == []
    for other in ("", "null", "{}", '["ab"]', '[["a"]]', '[["a",1,2]]', '[["a","1"]]', "[[1,2]]"):
        assert index_state.chain_of(other) == [], other
    for not_seconds in ("1.5", "true", "null"):
        assert index_state.chain_of(f'[["a",{not_seconds}]]') == [], not_seconds
    # as many commits as a header carries
    longest = index_state.chain_detail([(A, 1_700_000_200)] * fmt.CHAIN_MAX)
    assert len(index_state.chain_of(longest)) == fmt.CHAIN_MAX == 200


def test_the_pass_outcome_names_what_the_worker_counts(env: Any) -> None:
    _ship(env, 1, [_file("src/a.py", "f")])
    result = asyncio.run(worker.run_pass())
    assert (result.batches_applied, result.batches_failed, result.paths) == (1, 0, 1)
    assert (result.embedded, result.embed_stubs, result.partial) == (0, 1, False)
    assert worker.MAX_PASS_SECONDS == 900.0


# -- the extractor and the settings the rows are of --------------------------------------

_STAMP_REFUSAL = (
    "VALIDATION_FAILED: index shipment refused: the index's rows are at other extractor "
    "stamps; ship a complete snapshot"
)
# What a header of an indexer at other stamps or settings carries, one field at a time.
_MOVED: dict[str, dict[str, Any]] = {
    "the combined stamp": {"extractor_stamp": "e" * 16},
    "a stage stamp": {"stage_stamps": {**stage_stamps(), "symbol": "e" * 16}},
    "a language stamp": {"language_stamps": {**language_stamps(), "python": "e" * 16}},
    "a row-shaping setting": {"settings": {**fmt.row_settings(), "code_chunk_max_chars": "7"}},
}


def _process_at_other_stamps(monkeypatch: pytest.MonkeyPatch, stage: str = "symbol") -> None:
    """This process runs an extractor whose `stage` stamp is not the one the indexer's
    headers carry."""
    from server.code.domain.extract import extractor_stamp as stamps

    moved = {**stage_stamps(), stage: "f" * 16}
    monkeypatch.setattr(stamps, "stage_stamps", lambda: dict(moved))
    monkeypatch.setattr(stamps, "extractor_stamp", lambda: "f" * 16)


_SHIPMENT_KEYS = (index_state.SHIPMENT_STAMPS_KEY, index_state.SHIPMENT_SETTINGS_KEY)


def _recorded(env: Any) -> dict[str, str]:
    """The stamps and settings the entry records, by state key."""
    held = env.store.state_of(ORG, NS)
    keys = [k for k in held if k.startswith("extractor_stamp")] + list(_SHIPMENT_KEYS)
    return {k: held[k][0] for k in keys if k in held}


@pytest.mark.parametrize("moved", list(_MOVED), ids=list(_MOVED))
async def test_a_delta_at_other_stamps_is_refused_and_a_complete_snapshot_records_them(
    env: Any, moved: str
) -> None:
    """A delta applies only on rows of the extractor and the settings it was built with:
    one whose header's stamps or row-shaping settings are not the entry's recorded ones
    fails with the text that asks for a complete snapshot, and writes nothing. A complete
    snapshot at that header applies and records its stamps and settings, and a delta at
    them applies after it."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    before = _recorded(env)
    assert before[index_state.SHIPMENT_SETTINGS_KEY] == apply._canonical(fmt.row_settings())

    header = _MOVED[moved]
    delta = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A, **header)
    written = len(env.store.inserts)
    assert await _apply(env, delta) == "failed"
    assert env.store.batch(delta)["error"] == _STAMP_REFUSAL
    assert len(env.store.inserts) == written and _recorded(env) == before
    assert env.store.state_of(ORG, NS)["git_head"][0] == A
    assert env.store.batch(delta)["cursor"] == ""  # refused before its body was read

    snapshot = _ship(env, 3, [_file("src/b.py", "g", commit=B)], commit_sha=B, **header)
    assert await _apply(env, snapshot) == "applied"
    after = _recorded(env)
    assert after == kit.recorded_stamps(kit.header(_cfg(), **header))
    assert after != before
    later = _ship(env, 4, [_file("src/c.py", "h", commit=C)], commit_sha=C, base_sha=B, **header)
    assert await _apply(env, later) == "applied"
    assert _recorded(env) == after


async def test_a_delta_is_refused_while_a_heal_is_recorded_over_the_rows(env: Any) -> None:
    """A heal this deployment began over the entry's rows (one indexed here before it was
    another instance's) leaves rows of two extractors: only a complete snapshot applies."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    stamp = env.store.state[(ORG, NS, "extractor_stamp")]
    stamp["detail"] = json.dumps({"target": "e" * 16})
    delta = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, delta) == "failed"
    assert env.store.batch(delta)["error"] == _STAMP_REFUSAL
    assert await _apply(env, _ship(env, 3, [_file("src/b.py", "g", commit=B)], commit_sha=B))
    assert not index_state.heal_recorded(await env.store.all_state(ORG, NS))


async def test_a_complete_snapshot_records_the_stamps_a_local_pass_wrote_over_again(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass of this deployment that recorded stamps over a shipped entry's (it was local
    in between) leaves the maps unread, though it wrote the same stamps. The next complete
    snapshot records them again, the combined stamp last, so its mark names whole maps."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    stamp = env.store.state[(ORG, NS, "extractor_stamp")]
    stamp["detail"] = json.dumps({"at": 1, "completed": True})
    assert not index_state.stamps_shipped(await env.store.all_state(ORG, NS))
    written: list[str] = []
    set_state = env.store.set_state

    async def recording(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        written.append(key)
        await set_state(org, ns, key, value, detail)

    monkeypatch.setattr(env.store, "set_state", recording)
    assert await _apply(env, _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B))
    assert index_state.stamps_shipped(await env.store.all_state(ORG, NS))
    stamps = [k for k in written if k.startswith("extractor_stamp") or k in _SHIPMENT_KEYS]
    assert stamps[-1] == "extractor_stamp" and index_state.SHIPMENT_STAMPS_KEY in stamps


@pytest.mark.parametrize(
    ("row", "stamp"),
    [
        ("extractor_stamp_lang_shell", language_stamps()["shell"]),
        ("extractor_stamp_guard", stage_stamps()["guard"]),
    ],
    ids=["a family", "a stage"],
)
async def test_a_complete_snapshot_at_the_recorded_stamps_writes_a_stamp_row_the_entry_lacks(
    env: Any, row: str, stamp: str
) -> None:
    """An entry whose stamps the apply recorded last can lack a row its header names, when a
    build that wrote rows only for the stages and families it runs, and not that one,
    applied the snapshot. A complete snapshot at the same stamps writes the row, so a pass
    of a build that runs the stage or family reads it if the entry turns local."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    del env.store.state[(ORG, NS, row)]
    assert index_state.stamps_shipped(await env.store.all_state(ORG, NS))
    assert await _apply(env, _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B))
    assert env.store.state_of(ORG, NS)[row][0] == stamp


async def test_a_delta_at_the_recorded_stamps_applies_whatever_this_process_runs(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry's recorded stamps decide, not this process's: a delta at them applies on
    a deployment whose extractor moved, and the stamps stay the indexer's. The entry's
    status then names the stage this deployment's extractor differs in, and its guard
    stage still counts as converged, as a local entry's does while it heals another
    stage."""
    from server.code.app import index_status

    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    before = _recorded(env)
    _process_at_other_stamps(monkeypatch)
    delta = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, delta) == "applied"
    assert _recorded(env) == before
    state = await env.store.all_state(ORG, NS)
    assert state["git_head"]["value"] == B

    *_, warnings = index_status._index_quality(_cfg(), state, [], git_head=B, fetch_overdue=False)
    (warning,) = warnings
    assert warning.startswith(
        "The indexer's extractor differs from this deployment's (symbol stage): "
    )
    assert index_state.shipped_stage_converged(state, "guard")
    assert index_state.shipped_stage_converged(state, "symbol")


async def test_a_family_one_build_lacks_is_recorded_and_compared_by_every_build(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker of a build that runs one language family and one stage fewer applies a
    complete snapshot of an indexer that runs them. The header's stamps are recorded
    whole, and a row of each, those two included: on a worker of the indexer's build the
    entry's status names no stage or family that differs, its stages count as converged, a
    delta at those stamps applies, one whose stamp of that family moved is refused, and a
    pass of that build reads the family's row at the header's stamp if the entry turns
    local: the stages and families a build knows decide nothing."""
    from server.code.app import index_status
    from server.code.domain.extract import extractor_stamp as stamps

    fewer = tuple(f for f in LANGUAGE_FAMILIES if f != "shell")
    stages = tuple(s for s in STAGES if s != "guard")
    with monkeypatch.context() as build:
        for module in (stamps, apply):
            build.setattr(module, "LANGUAGE_FAMILIES", fewer)
            build.setattr(module, "STAGES", stages)
        snapshot = _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A)
        assert await _apply(env, snapshot) == "applied"
    held = env.store.state_of(ORG, NS)
    assert held["extractor_stamp_lang_shell"][0] == language_stamps()["shell"]
    assert held["extractor_stamp_guard"][0] == stage_stamps()["guard"]
    state = await env.store.all_state(ORG, NS)
    assert index_state.shipped_stamps(state) == (stage_stamps(), language_stamps())
    assert index_status._moved_extractor(state) == []
    assert index_state.shipped_stage_converged(state, "guard")
    delta = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    assert await _apply(env, delta) == "applied"
    moved = {"language_stamps": {**language_stamps(), "shell": "e" * 16}}
    off = _ship(env, 3, [_file("src/c.py", "h", commit=C)], commit_sha=C, base_sha=B, **moved)
    assert await _apply(env, off) == "failed"
    assert env.store.batch(off)["error"] == _STAMP_REFUSAL


async def test_a_complete_snapshot_empties_a_stamp_row_neither_its_header_nor_build_names(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A family and a stage row an earlier apply wrote, which neither the header of a later
    complete snapshot nor the build that applies it names, are emptied, whatever stamp they
    held: a pass of a build that runs them, if the entry turns local, reads no stamp the
    rows are not at and re-extracts that family and stage."""
    from server.code.domain.extract import extractor_stamp as stamps

    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    held = env.store.state_of(ORG, NS)
    assert held["extractor_stamp_lang_shell"][0] == language_stamps()["shell"]
    assert held["extractor_stamp_guard"][0] == stage_stamps()["guard"]

    families = tuple(f for f in LANGUAGE_FAMILIES if f != "shell")
    stages = tuple(s for s in STAGES if s != "guard")
    header = {
        "stage_stamps": {s: stage_stamps()[s] for s in stages},
        "language_stamps": {f: language_stamps()[f] for f in families},
    }
    with monkeypatch.context() as build:
        for module in (stamps, apply):
            build.setattr(module, "LANGUAGE_FAMILIES", families)
            build.setattr(module, "STAGES", stages)
        snapshot = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, **header)
        assert await _apply(env, snapshot) == "applied"
    held = env.store.state_of(ORG, NS)
    assert held["extractor_stamp_lang_shell"][0] == held["extractor_stamp_guard"][0] == ""
    assert held["extractor_stamp_lang_python"][0] == language_stamps()["python"]
    state = await env.store.all_state(ORG, NS)
    assert index_state.shipped_stamps(state) == (header["stage_stamps"], header["language_stamps"])


def _as_written(row: dict[str, Any]) -> str:
    """A live row without the columns that say when it was written."""
    return repr({k: v for k, v in row.items() if k not in ("created_at", "version")})


async def test_two_workers_at_other_stamps_decide_a_batch_alike(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two apply workers of builds whose extractors differ take the same batches from the
    same index: each applies the delta at the recorded stamps, refuses the one at other
    stamps, and writes the same rows and the same state."""
    import copy

    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    fits = _ship(env, 2, [_file("src/b.py", "g", commit=B)], commit_sha=B, base_sha=A)
    moved = _MOVED["a stage stamp"]
    off = _ship(env, 3, [_file("src/c.py", "h", commit=C)], commit_sha=C, base_sha=B, **moved)
    start = copy.deepcopy(env.store)

    seen = []
    for stage in ("chunk", "guard"):
        env.store = copy.deepcopy(start)
        with monkeypatch.context() as process:
            _process_at_other_stamps(process, stage)
            outcomes = (await _apply(env, fits), await _apply(env, off))
        rows = {t: sorted(map(_as_written, env.store.live(t, ORG, NS))) for t in TABLES}
        state = {k: v for k, (v, _) in env.store.state_of(ORG, NS).items()}
        seen.append((outcomes, rows, state, env.store.batch(off)["error"]))
    assert seen[0][0] == ("applied", "failed")
    assert seen[0][1:] == seen[1][1:] and seen[0][0] == seen[1][0]


async def test_a_delta_of_the_head_s_own_commit_applies_its_paths_and_keeps_the_head(
    env: Any,
) -> None:
    """An indexer that re-extracts some paths at the commit it shipped last (a backfill
    of a few files) ships them as a delta whose base and commit are both that head: its
    paths are written, and the head stays where it was."""
    assert await _apply(env, _ship(env, 1, [_file("src/a.py", "f", commit=A)], commit_sha=A))
    head_at = env.store.state[(ORG, NS, "git_head")]["updated_at"]
    again = _ship(env, 2, [_file("src/a.py", "f", "g", commit=A)], commit_sha=A, base_sha=A)
    assert await _apply(env, again) == "applied"
    assert sorted(r["name"] for r in env.store.live("code_symbols", ORG, NS)) == ["f", "g"]
    assert env.store.state_of(ORG, NS)["git_head"] == (A, "snapshot")
    assert env.store.state[(ORG, NS, "git_head")]["updated_at"] == head_at
    assert _mark(env) == ("", "")


async def test_the_backlog_gauges_read_how_long_the_oldest_ready_batch_waited(
    env: Any,
) -> None:
    """A pass reads the ready batches of every namespace into the backlog gauges: how many
    there are and how long the oldest has waited. A batch a part short is not ready."""
    from datetime import timedelta

    from server.observability import metrics_gauges

    ready = _ship(env, 1, [_file("src/a.py", "f")])
    short = _ship(env, 2, [_file("src/b.py", "g")])
    del env.store.parts[(ORG, NS, short)][0]
    env.store.now = env.store.batch(ready)["created_at"] + timedelta(seconds=600)
    env.erased.add((ORG, NS))  # nothing is applied: the batch waits
    try:
        await worker.run_pass()
        (pending,) = metrics_gauges._paths_apply_pending(None)
        (lag,) = metrics_gauges._paths_apply_lag(None)
        assert pending.value == 1 and 600 <= lag.value < 660
        env.erased.clear()
        await worker.run_pass()  # applied: none is ready
        (pending,) = metrics_gauges._paths_apply_pending(None)
        (lag,) = metrics_gauges._paths_apply_lag(None)
        assert (pending.value, lag.value) == (0, 0.0)
    finally:
        metrics_gauges.clear_code_paths_apply_backlog()
    assert metrics_gauges._paths_apply_pending(None) == []


@pytest.mark.parametrize("idle", ["suspended", "switched_off"])
async def test_the_backlog_leaves_out_the_batches_that_wait_for_their_org(
    env: Any, monkeypatch: pytest.MonkeyPatch, idle: str
) -> None:
    """An org that takes no work on the cell, or whose model calls are switched off, has
    its ready batches wait for it: more workers would not apply them, so the gauges do
    not count them, and the alert does not fire for them."""
    from datetime import timedelta

    from server.observability import metrics_gauges

    ready = _ship(env, 1, [_file("src/a.py", "f")])
    env.store.now = env.store.batch(ready)["created_at"] + timedelta(seconds=5000)
    if idle == "suspended":
        _suspend(monkeypatch, {ORG})
    else:
        env.switched_off.add(ORG)
    try:
        assert (await worker.run_pass()).batches_applied == 0
        (pending,) = metrics_gauges._paths_apply_pending(None)
        (lag,) = metrics_gauges._paths_apply_lag(None)
        assert (pending.value, lag.value) == (0, 0.0)
    finally:
        metrics_gauges.clear_code_paths_apply_backlog()
    assert env.store.batch(ready)["status"] == "pending"


async def test_the_bound_of_an_entry_takes_one_state_read_a_pass(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound pass reads an entry's state once, sequentially consistent, and resolves
    the bound from that read: the chain, the head and the row it may replace."""
    chain = [(B, 1_700_000_300), (A, 1_700_000_200)]
    _ship(env, 1, [_file("src/a.py", "f", commit=B)], commit_sha=B, chain=chain)
    assert (await worker.run_pass()).batches_applied == 1
    reads: list[bool] = []
    read_state = env.store.all_state

    async def all_state(org: str, ns: str) -> Any:
        reads.append(sequential_reads_active())
        return await read_state(org, ns)

    monkeypatch.setattr(env.store, "all_state", all_state)
    env.store.ledger = {B: 1_700_000_900}
    await worker._publish_bounds(env.store, [], float("inf"))
    assert reads == [True]
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000900", B)


async def test_the_bound_pass_resolves_no_entry_past_the_cut(env: Any) -> None:
    """The bound pass runs inside the pass's deadline: past the cut it resolves no entry,
    which waits for the next pass, and before it it resolves the one left."""
    chain = [(B, 1_700_000_300), (A, 1_700_000_200)]
    _ship(env, 1, [_file("src/a.py", "f", commit=B)], commit_sha=B, chain=chain)
    assert (await worker.run_pass()).batches_applied == 1
    env.store.ledger = {B: 1_700_000_900}
    now = asyncio.get_running_loop().time()
    await worker._publish_bounds(env.store, [], now)
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000300", B)
    await worker._publish_bounds(env.store, [], now + 60)
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000900", B)


async def test_a_pass_cut_at_its_start_reads_the_backlog_and_resolves_no_bound(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass past the cut still reads the backlog, one bounded statement, so the gauges
    stay while every pass is cut; it leaves every bound to the next pass, so the
    supervisor's deadline does not cancel it there."""
    from server.observability import metrics_gauges

    chain = [(B, 1_700_000_300), (A, 1_700_000_200)]
    _ship(env, 1, [_file("src/a.py", "f", commit=B)], commit_sha=B, chain=chain)
    assert (await worker.run_pass()).batches_applied == 1
    env.store.ledger = {B: 1_700_000_900}
    metrics_gauges.clear_code_paths_apply_backlog()
    monkeypatch.setattr(worker, "MAX_PASS_SECONDS", worker._PASS_END_S)  # cut at its start
    try:
        await worker.run_pass()
        (pending,) = metrics_gauges._paths_apply_pending(None)
        assert pending.value == 0
    finally:
        metrics_gauges.clear_code_paths_apply_backlog()
    assert env.store.state_of(ORG, NS)["history_until"] == ("1700000300", B)


async def test_the_bound_pass_after_a_cut_one_starts_past_the_entry_it_resolved_last(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bound pass the cut stops after one entry leaves the others to the next pass,
    which starts past that entry: two such passes resolve two entries, not one twice."""
    entries = [
        {"org": ORG, "namespace": NS, "repo": "acme/x", "indexer": "external"},
        {"org": ORG, "namespace": "code-y", "repo": "acme/y", "indexer": "external"},
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    monkeypatch.setattr(worker, "_bound_after", "")
    clock = ManualClock()
    read: list[str] = []

    async def all_state(org: str, ns: str) -> Any:
        read.append(ns)
        clock.advance(60)  # its pass reaches the cut
        return {}

    monkeypatch.setattr(env.store, "all_state", all_state)
    with idle_time(asyncio.get_running_loop(), clock):
        for _ in range(2):
            await worker._publish_bounds(env.store, [], clock.t + 30)
    assert read == [NS, "code-y"]
