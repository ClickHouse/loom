"""An index that another Loom instance ships, from its rows to this deployment's.

One ClickHouse holds both roles: the indexer instance's rows under one org, written by
the built-in ingest, and the serving deployment's under another org with the same
namespace name (a chunk's id holds the namespace). A shipment is built from the
indexer's live rows with the format module, uploaded a part at a time through
`code.paths_ingest`, and merged by the `code_paths_apply` pass: the storage contract
the in-memory repository of the unit tests cannot show. Skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.integration.test_code_plane import _ingest
from tests.integration.test_code_plane import code_env as code_env
from tests.unit import code_paths_kit as kit

pytestmark = pytest.mark.asyncio

A, B = "a" * 40, "b" * 40
# Each index table, and the list of a path's record that holds its rows.
_ROWS = {
    "code_chunks": "chunks",
    "code_symbols": "symbols",
    "code_edges": "edges",
    "code_call_sites_unresolved": "misses",
    "code_caller_guards": "guards",
    "code_test_facets": "facets",
    "code_contract_facets": "contracts",
}
TABLES = ("code_files", *_ROWS)

# Between them: chunks, symbols, call edges, a call no definition answers, a guarded
# call, an environment read and a contract fact (a package import), so every index table
# holds a row.
_CPP = b"""namespace DB {
class Squasher {
public:
    /// Flush buffered rows.
    void flush() { if (ready) { squashImpl(); } }
    void squashImpl() { doWork(); report(); }
    void insert(int v) { }
    void insert(double v) { }
    bool ready = false;
};
void doWork() { }
}
"""
_PY = b'''import os


def home():
    """Where shipments are kept."""
    return os.environ["SHIP_HOME"]


def load(path):
    if path:
        return parse(path)
    return home()
'''
_CLIENT = b"""from shiplib import fetch


def pull(name):
    return fetch(name)
"""

# A function that moves from one file to another keeps its symbol key: the key holds
# the qualified name and the signature, not the path.
_LOSING = (
    b"namespace DB {\nvoid keep() { }\nvoid moved() { }\n}\n",
    b"namespace DB {\nvoid keep() { }\n}\n",
)
_GAINING = (
    b"namespace DB {\nvoid other() { }\n}\n",
    b"namespace DB {\nvoid other() { }\nvoid moved() { }\n}\n",
)


@pytest.fixture
async def ship(code_env: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The indexer's org and namespace (the fixture's) and a serving org whose entry of
    the same namespace name is indexed elsewhere. The apply is on and embeds with
    `embedder`. `rounds` lists the paths of each round the last pass applied."""
    from server.code.app.index import bootstrap
    from server.code.app.index import paths_apply as apply
    from server.code.app.index.round_reads import RoundReads
    from server.code.domain.index import repos
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    repo, indexer, ns = code_env
    serving = unique_org("code-paths")
    entry = {"org": serving, "namespace": ns, "repo": "acme/shipped", "indexer": "external"}
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_paths_apply_enabled", True)
    monkeypatch.setattr(settings, "code_repos_json", json.dumps([entry]))

    env = SimpleNamespace(
        repo=repo,
        indexer=indexer,
        serving=serving,
        ns=ns,
        embedder=FakeNGramEmbedder(dim=settings.embedding_dim),
        rounds=[],
    )
    read_round = RoundReads.prefetch_live

    async def prefetch_live(self: Any, paths: list[str], model: str, **retired: Any) -> None:
        env.rounds.append(list(paths))
        await read_round(self, paths, model, **retired)

    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: env.embedder)
    monkeypatch.setattr(apply, "bootstrap_embedder", lambda: env.embedder)
    monkeypatch.setattr(RoundReads, "prefetch_live", prefetch_live)
    env.cfg = repos.repo_for_namespace(serving, ns)
    assert env.cfg is not None and repos.externally_indexed(env.cfg)
    yield env
    bootstrap.reset_embed_breaker()


class _NeverAsked:
    """The embedder of an apply that must embed nothing; `asked` holds what it was
    asked for all the same."""

    def __init__(self, like: Any) -> None:
        self._like, self.model_name = like, like.model_name
        self.asked: list[str] = []

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_many([text]))[0]

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.asked.extend(texts)
        return await self._like.embed_many(texts)


async def _record(env: Any, org: str, path: str) -> Any:
    """The path's live rows under `org`, read as an indexer instance reads its own: the
    record it ships, or the record of a path it no longer holds."""
    from server.code.domain.index import path_snapshot as fmt

    repo, ns = env.repo, env.ns
    files = await repo.live_files_for_path(org, ns, path)
    if not files:
        return fmt.deleted_record(path)
    return fmt.record_of(
        path,
        files[0],
        await repo.live_chunks_for_path(org, ns, path, env.embedder.model_name),
        await repo.live_symbols_for_path(org, ns, path, "treesitter"),
        await repo.live_edges_for_path(org, ns, path, "treesitter"),
        await repo.live_call_misses_for_path(org, ns, path),
        await repo.live_call_guards_for_path(org, ns, path),
        await repo.live_facets_for_path(org, ns, path),
        await repo.live_contracts_for_path(org, ns, path),
    )


def _shipped(record: Any) -> dict[str, Any]:
    """Every column a record ships, each table's rows in one order."""
    rows = {name: sorted(r.model_dump_json() for r in held) for name, held in record.rows().items()}
    return {"path": record.path, "deleted": record.deleted, "file": record.file, **rows}


async def _upload(
    env: Any, records: list[Any], commit: str, *, base: str = "", part_chars: int = 65536
) -> tuple[str, int]:
    """Send a shipment of `records` through `code.paths_ingest` under the serving org: a
    complete snapshot at `commit`, or a delta that follows `base`. (batch id, parts)."""
    from server.code.api.models_paths import CodePathsIngestInput
    from server.code.app.paths_ingest import handle_code_paths_ingest

    following = {"base_sha": base} if base else {}
    head, payloads = kit.parts(
        records, cfg=env.cfg, part_chars=part_chars, commit_sha=commit, **following
    )
    batch_id = str(uuid.uuid4())
    for seq, payload in enumerate(payloads):
        out = await handle_code_paths_ingest(
            CodePathsIngestInput(
                org=env.serving,
                namespace=env.ns,
                batch_id=batch_id,
                seq=seq,
                header=head if seq == 0 else None,
                payload=payload,
            )
        )
        assert (out.parts_received, out.total_parts) == (seq + 1, len(payloads))
    assert out.complete
    return batch_id, len(payloads)


async def _apply(env: Any, batch_id: str) -> Any:
    """One pass of the worker, which must apply the batch; its status after it."""
    from server.code.api.models_paths import CodePathsStatusInput
    from server.code.app.paths_ingest import handle_code_paths_status
    from server.code.workers import paths_apply as worker

    env.rounds.clear()
    result = await worker.run_pass()
    assert result.errors == [], result.errors
    status = await handle_code_paths_status(
        CodePathsStatusInput(org=env.serving, namespace=env.ns, batch_id=batch_id)
    )
    assert (status.status, status.error) == ("applied", ""), status
    return status


def _versions(ch: Any, env: Any) -> dict[str, tuple[int, int]]:
    """(version rows, newest version) the serving namespace holds in each index table,
    read without FINAL: every row ever written that no merge has collapsed."""
    out = {}
    for table in TABLES:
        ((rows, newest),) = ch.query(
            f"SELECT count(), max(version) FROM loom.{table} "
            "WHERE org = %(org)s AND namespace = %(ns)s",
            parameters={"org": env.serving, "ns": env.ns},
        ).result_rows
        out[table] = (int(rows), int(newest))
    return out


def _homes(ch: Any, env: Any, name: str) -> list[str]:
    """The path of every live `code_symbols` row of the serving namespace named `name`."""
    rows = ch.query(
        "SELECT path FROM loom.code_symbols FINAL "
        "WHERE org = %(org)s AND namespace = %(ns)s AND tier = 'treesitter' "
        "AND qualified_name = %(name)s AND tombstoned_at IS NULL ORDER BY path",
        parameters={"org": env.serving, "ns": env.ns, "name": name},
    ).result_rows
    return [str(path) for (path,) in rows]


async def _vectors(env: Any, path: str) -> dict[str, tuple[int, list[float]]]:
    """chunk id -> (first line, vector) of the path's live chunks in the serving
    namespace."""
    chunks = await env.repo.live_chunks_for_path(
        env.serving, env.ns, path, env.embedder.model_name, with_embedding=True
    )
    return {str(c["chunk_id"]): (int(c["start_line"]), list(c["embedding"])) for c in chunks}


async def test_a_shipped_index_equals_the_indexers_and_is_searchable(
    ship: Any, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_grep import CodeGrepInput
    from server.code.app.grep import handle_code_grep
    from server.settings import settings

    env = ship
    sources = {"src/S.cpp": _CPP, "src/ship.py": _PY, "src/client.py": _CLIENT}
    for path, source in sources.items():
        await _ingest(env.repo, env.indexer, env.ns, source, A, path=path)
    records = [await _record(env, env.indexer, path) for path in sources]
    assert all(any(r.rows()[name] for r in records) for name in _ROWS.values())

    # several parts, and a round a path: the cursor crosses both
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    batch, parts = await _upload(env, records, A, part_chars=1024)
    assert parts > 1
    status = await _apply(env, batch)
    assert (status.paths, status.paths_applied, status.git_head) == (3, 3, A)
    assert env.rounds == [[path] for path in sources]

    for record in records:
        assert _shipped(await _record(env, env.serving, record.path)) == _shipped(record)
    # a first index writes each shipped row once
    written = {table: rows for table, (rows, _) in _versions(ch_client, env).items()}
    assert written == {
        "code_files": len(records),
        **{table: sum(len(r.rows()[name]) for r in records) for table, name in _ROWS.items()},
    }

    found = await handle_code_grep(
        CodeGrepInput(org=env.serving, namespace=env.ns, pattern="squashImpl", include_body=False)
    )
    assert {match["path"] for match in found.matches} == {"src/S.cpp"}


async def test_a_moved_function_keeps_its_vector_and_a_replay_writes_nothing(
    ship: Any, ch_client: Any
) -> None:
    env, path = ship, "src/ship.py"
    await _ingest(env.repo, env.indexer, env.ns, _PY, A, path=path)
    batch, _ = await _upload(env, [await _record(env, env.indexer, path)], A)
    await _apply(env, batch)
    before = await _vectors(env, path)
    assert before and all(vector for _, vector in before.values())

    # a line above every function: each chunk moves, none changes
    await _ingest(env.repo, env.indexer, env.ns, b"\n" + _PY, B, path=path)
    moved = await _record(env, env.indexer, path)
    env.embedder = _NeverAsked(env.embedder)
    batch, _ = await _upload(env, [moved], B, base=A)
    await _apply(env, batch)
    assert env.embedder.asked == []
    after = await _vectors(env, path)
    assert after == {chunk: (line + 1, vector) for chunk, (line, vector) in before.items()}
    assert _shipped(await _record(env, env.serving, path)) == _shipped(moved)

    # the same records as a batch of their own: no table gains a version row
    newest = {table: version for table, (_, version) in _versions(ch_client, env).items()}
    batch, _ = await _upload(env, [moved], B)
    await _apply(env, batch)
    assert env.rounds == [[path]] and env.embedder.asked == []
    again = {table: version for table, (_, version) in _versions(ch_client, env).items()}
    assert again == newest


@pytest.mark.parametrize(
    ("round_files", "order"),
    [
        pytest.param(25, ("src/a.cpp", "src/b.cpp"), id="both files in one round"),
        pytest.param(1, ("src/b.cpp", "src/a.cpp"), id="the gaining file's round first"),
        pytest.param(1, ("src/a.cpp", "src/b.cpp"), id="the losing file's round first"),
    ],
)
async def test_a_function_that_moves_to_another_file_is_live_at_its_new_path_alone(
    ship: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    round_files: int,
    order: tuple[str, str],
) -> None:
    """A delta moves `DB::moved` from src/a.cpp to src/b.cpp. Its symbol key names no
    path, so the file that lost it and the file that gained it write the same key: in
    one round, and in two rounds either way round."""
    from server.settings import settings

    env, files = ship, {"src/a.cpp": _LOSING, "src/b.cpp": _GAINING}
    for path, (source, _) in files.items():
        await _ingest(env.repo, env.indexer, env.ns, source, A, path=path)
    batch, _ = await _upload(env, [await _record(env, env.indexer, p) for p in files], A)
    await _apply(env, batch)
    assert _homes(ch_client, env, "DB::moved") == ["src/a.cpp"]

    for path, (_, source) in files.items():
        await _ingest(env.repo, env.indexer, env.ns, source, B, path=path)
    monkeypatch.setattr(settings, "code_ingest_round_files", round_files)
    batch, _ = await _upload(env, [await _record(env, env.indexer, p) for p in order], B, base=A)
    await _apply(env, batch)
    assert env.rounds == ([list(order)] if round_files > 1 else [[p] for p in order])

    # one live row for the key, at the file that gained the function
    assert _homes(ch_client, env, "DB::moved") == ["src/b.cpp"]
    for path in files:
        indexed = await _record(env, env.indexer, path)
        assert _shipped(await _record(env, env.serving, path)) == _shipped(indexed)


async def test_a_snapshot_of_the_heads_own_commit_leaves_the_branch_diff_fence_settled(
    ship: Any,
) -> None:
    """A complete snapshot of the head's own commit that no longer lists a path retires
    it after the `git_head` row, which the apply leaves as it is, and writes no repair
    receipt: read by its row versions the entry stays a publish in progress, also after
    the same records are applied again. `code.branch.diff` fences an entry indexed
    elsewhere by its shipment marks instead, so the entry is settled at its head once
    each snapshot is applied. Each check is a call of its own, as a request is."""
    from server.code.app import branch_diff
    from server.core import request_work

    env, sources = ship, {"src/S.cpp": _CPP, "src/ship.py": _PY}
    for path, source in sources.items():
        await _ingest(env.repo, env.indexer, env.ns, source, A, path=path)
    records = [await _record(env, env.indexer, path) for path in sources]
    for retired, shipped in enumerate((records, records[:1], records[:1])):
        batch, _ = await _upload(env, shipped, A)
        await _apply(env, batch)
        request_work.begin()
        before = await branch_diff._published_heads(env.repo, env.serving, [env.ns])
        assert before == branch_diff._Published(heads=(A,), applied=(batch,), busy=False)
        assert await branch_diff._settled(
            env.repo, env.serving, {env.ns: A}, "", applied=before.applied
        )
        model = env.embedder.model_name
        assert await env.repo.rows_after_head(env.serving, env.ns, A, "", model) == bool(retired)


async def test_the_recorded_part_read_and_the_backlog_read_their_rows(ship: Any) -> None:
    """Two statements the unit tests answer in Python, on ClickHouse: the read of the parts
    a `code_paths` job recorded, by number and content hash, when the table holds two rows
    of one part; and the backlog of ready batches, without the orgs it is told to leave
    out."""
    import hashlib
    from datetime import timedelta

    from server.core.ch import get_client
    from server.core.datetimes import naive_utc_now

    env = ship
    repo, org, ns = env.repo, env.serving, env.ns
    batch = str(uuid.uuid4())
    day_ago = naive_utc_now().replace(microsecond=0) - timedelta(days=1)
    texts = ("cmVjb3JkZWQ=", "cmVmdXNlZA==")  # what these reads return, never decoded
    hashes = {text: hashlib.sha256(text.encode()).hexdigest() for text in texts}
    await repo.insert_paths_batch(
        org,
        ns,
        batch,
        header="{}",
        commit_sha=A,
        base_sha="",
        complete=True,
        total_parts=1,
        created_at=day_ago,
    )
    part = {"org": org, "namespace": ns, "batch_id": batch, "seq": 0, "created_at": day_ago}
    await get_client().insert(
        "loom.code_paths_parts",
        [{**part, "payload": t, "payload_hash": hashes[t], "payload_bytes": len(t)} for t in texts],
    )
    try:
        for text in texts:
            (row,) = await repo.paths_parts_named(org, ns, batch, {0: hashes[text]})
            assert (row["seq"], row["payload"]) == (0, text)
        assert await repo.paths_parts_named(org, ns, batch, {0: "0" * 64}) == []
        assert await repo.paths_parts_named(org, ns, batch, {1: hashes[texts[0]]}) == []

        # ready a day after its part: the oldest ready batch, unless its org is left out
        pending, oldest = await repo.ready_paths_backlog(1000, [])
        assert pending >= 1 and oldest is not None and oldest >= 86_400 - 60
        _, without = await repo.ready_paths_backlog(1000, ["another-org", org])
        assert without is None or without < 86_400 - 60
    finally:
        # settled, so no later pass in this database takes it
        stored = await repo.get_paths_batch(org, ns, batch)
        assert stored is not None
        await repo.write_paths_batch(stored, status="failed", error="test batch")
