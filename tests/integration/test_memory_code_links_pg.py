"""Under the Postgres authority the code-link worker links memories from the heads Postgres
holds, against a git repository indexed in a live ClickHouse and a Postgres database of
the test's own. A `repo:`-tagged head committed and published is linked on a pass, a
rewrite relinks it and a delete drops its links; a link made from a committed head whose
row is not yet published stays through the sweep's check, which reads Postgres; the writes
of three orgs are linked in one pass; and `memory.for_file` in the code namespace itself
serves the state of a link; and the links and the head read at an identity are those of
the head Postgres holds there. Skips without LOOM_CH_HOST or LOOM_PG_DSN."""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import content_keys, pg
from server.core.hashing import sha256_value
from server.memory.domain.sealed_memory import seal_row
from server.memory.store import pg_memory
from tests.integration._indexed_repo import Repo, index_commit, registry_snapshot
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

REMOTE = "https://github.com/acme/widgets.git"
MEM = "agent-notes"
PATH = "src/reader.py"
READ_ROWS = "src.reader::Reader::read_rows"
FETCH_PAGE = "src.reader::fetch_page"
_READER = """class Reader:
    def read_rows(self, limit):
        return limit


def fetch_page(url):
    return url
"""
_COLUMNS = [
    "org", "namespace", "agent", "user_id", "session_id", "memory_key", "memory_id",
    "memory_type", "value", "version", "tags", "files", "status", "tombstoned_at",
    "content_sha256", "updated_at",
]  # fmt: skip


@dataclass
class World:
    pool: Any
    ch: Any
    orgs: list[str]
    queue_start: Any
    repo: Repo
    code: dict[str, str]  # each org's code namespace


@pytest.fixture
async def world(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    """Three orgs that each index the repository, and the Postgres statements on a
    database of the test's own."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import asyncpg

    from server.code.app.index import repo_registry
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.memory.store import code_links as link_store
    from server.settings import settings

    async with own_database() as dsn:
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, init=pg.init_connection)

        @contextlib.asynccontextmanager
        async def transaction() -> AsyncIterator[Any]:
            async with pool.acquire() as conn, conn.transaction():
                yield conn

        ch = get_client()
        await ch.connect()
        try:
            monkeypatch.setattr(pg, "enabled", lambda: True)
            for name in ("fetch", "fetchrow", "fetchval", "execute"):
                monkeypatch.setattr(pg, name, getattr(pool, name))
            monkeypatch.setattr(pg, "transaction", transaction)
            monkeypatch.setattr(pg, "durable_transaction", transaction)
            # the writes below land at once; no in-flight write to wait for
            monkeypatch.setattr(settings, "memory_code_links_settle_seconds", 0)
            orgs = [unique_org("codelinks-pg") for _ in range(3)]
            repo = Repo(tmp_path / "widgets")
            sha = repo.commit({PATH: _READER})
            entries = [
                RepoConfig(
                    org=org,
                    namespace=f"code-widgets-{os.urandom(3).hex()}",
                    repo="acme/widgets",
                    git_dir=str(repo.root / ".git"),
                    git_remote=REMOTE,
                    git_branch="main",
                    path_prefixes=("",),
                    github_token="",
                    source="registry",
                )
                for org in orgs
            ]
            monkeypatch.setattr(repo_registry, "refresh_db_repos", registry_snapshot)
            set_registry_repos(entries, frozenset())
            for cfg in entries:
                await index_commit(cfg.org, cfg.namespace, repo, sha, [PATH])
            code = {cfg.org: cfg.namespace for cfg in entries}
            yield World(pool, ch, orgs, await link_store.queue_tail(), repo, code)
        finally:
            set_registry_repos([], frozenset())
            await ch.disconnect()
            await pool.close()


async def _commit(
    world: World,
    org: str,
    memory_id: str,
    value: str,
    *,
    version: int,
    published: bool = True,
    deleted: bool = False,
    **over: Any,
) -> None:
    """A `repo:`-tagged write of the key as a commit stores its head, sealed under the
    memory's content key, and as its publication writes its `loom.memory` row when
    `published`; `over` sets other columns of the row."""
    from server.code.domain.index.remote import repo_tag

    when = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    row = {
        "org": org, "namespace": MEM, "agent": "a", "user_id": "-", "session_id": "-",
        "memory_key": "notes/reader", "memory_id": memory_id, "memory_type": "semantic",
        "value": value, "version": version, "tags": [repo_tag(REMOTE)], "files": [PATH],
        "status": "active", "tombstoned_at": when if deleted else None,
        "content_sha256": sha256_value(value), "created_at": when, "updated_at": when,
        "confidence": 1.0, **over,
    }  # fmt: skip
    ref = (org, row["namespace"], uuid.UUID(memory_id))
    async with world.pool.acquire() as conn, conn.transaction():
        key = (await content_keys.keys_for(conn, [ref]))[ref]
        await conn.execute(
            "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
            "memory_key, memory_id, version, seq, content_sha256, row) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $8, $9, $10) "
            "ON CONFLICT (org, namespace, agent, user_id, session_id, memory_key) DO UPDATE "
            "SET memory_id = EXCLUDED.memory_id, version = EXCLUDED.version, "
            "seq = EXCLUDED.seq, content_sha256 = EXCLUDED.content_sha256, row = EXCLUDED.row",
            *(row[c] for c in _COLUMNS[:6]),
            uuid.UUID(memory_id),
            version,
            row["content_sha256"],
            seal_row(pg_memory.sparse_row(pg_memory.encode_row(row)), key),
        )
    if published:
        stored = row | {"memory_id": uuid.UUID(memory_id)}
        await world.ch.insert("loom.memory", [stored])


async def _pass(world: World) -> Any:
    """One link pass over the writes queued since the test started."""
    from server.memory.app import code_link_pass, code_links

    result = code_link_pass.PassResult()
    await code_links.link_queued(world.queue_start, 10_000, result, refused=[])
    assert not result.errors, result.errors
    return result


async def _links(org: str, memory_id: str) -> list[tuple[str, str, str]]:
    from server.memory.store import code_links as link_store

    rows = await link_store.for_memories(org, [memory_id])
    return sorted((a["path"], a["qualified_name"], a["state"]) for a in rows)


async def test_a_tagged_head_is_linked_relinked_and_unlinked(world: World) -> None:
    org, mid = world.orgs[0], str(uuid.uuid4())
    await _commit(world, org, mid, "`Reader.read_rows` returns its limit.", version=1)
    await _pass(world)
    assert await _links(org, mid) == [(PATH, READ_ROWS, "fresh")]
    await _commit(world, org, mid, "`fetch_page` returns the url it was given.", version=2)
    await _pass(world)
    assert await _links(org, mid) == [(PATH, FETCH_PAGE, "fresh")]
    await _commit(world, org, mid, "`fetch_page` returns the url.", version=3, deleted=True)
    await _pass(world)
    assert await _links(org, mid) == []


async def test_the_sweep_keeps_a_link_made_from_a_head_not_yet_published(world: World) -> None:
    # Fails when the sweep reads ClickHouse: the memory has no `loom.memory` row yet.
    from server.memory.app import code_link_pass, code_links
    from server.memory.store import code_links as link_store

    org, mid, gone = world.orgs[0], str(uuid.uuid4()), str(uuid.uuid4())
    await _commit(
        world, org, mid, "`Reader.read_rows` returns its limit.", version=1, published=False
    )
    heads = await link_store.memory_heads(org, [mid])
    await code_links.link_memories(heads, code_link_pass.PassResult(), refused=[])
    assert await _links(org, mid) == [(PATH, READ_ROWS, "fresh")]
    # a link of a memory no head holds is what the sweep drops
    (made,) = await link_store.for_memories(org, [mid])
    await link_store.insert([link_store.link_row(made, memory_id=gone)])
    dropped = await link_store._drop_unlinkable(world.ch, {org: {mid, gone}})
    assert dropped == 1
    assert await _links(org, mid) == [(PATH, READ_ROWS, "fresh")]
    assert await _links(org, gone) == []


async def test_the_links_at_an_identity_follow_the_head_postgres_holds(world: World) -> None:
    # Fails when a read takes the served memories' ids or heads from ClickHouse: the head
    # has no `loom.memory` row while it is linked, and none that says it was deleted
    # afterwards.
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.app import code_link_pass, code_links
    from server.memory.store import code_links as link_store

    org, mid = world.orgs[0], str(uuid.uuid4())
    here = (MEM, "a", "-", "-", "notes/reader")
    text = "`Reader.read_rows` returns its limit."
    await _commit(world, org, mid, text, version=1, published=False)
    heads = await link_store.memory_heads(org, [mid])
    await code_links.link_memories(heads, code_link_pass.PassResult(), refused=[])
    served = await link_store.live_links(org, [here, (MEM, "a", "-", "-", "notes/none")])
    assert [(a["memory_id"], a["qualified_name"]) for a in served] == [(mid, READ_ROWS)]
    (head,) = await link_store.served_heads(org, [here], scope=WHOLE_NAMESPACE)
    assert (head["mid"], head["memory_key"], head["files"]) == (mid, here[4], [PATH])
    # another user's read scope holds no head at the identity
    narrowed = ReadFilters(scope="own_user", user_id="someone", session_id=None)
    assert await link_store.served_heads(org, [here], scope=narrowed) == []
    # the same identity in an org that holds no head there
    assert await link_store.live_links(world.orgs[1], [here]) == []
    assert await link_store.served_heads(world.orgs[1], [here], scope=WHOLE_NAMESPACE) == []
    await _commit(world, org, mid, text, version=2, published=False, deleted=True)
    assert await _links(org, mid) == [(PATH, READ_ROWS, "fresh")]  # the link row is still there
    assert await link_store.live_links(org, [here]) == []
    assert await link_store.served_heads(org, [here], scope=WHOLE_NAMESPACE) == []


async def test_the_writes_of_three_orgs_are_linked_in_one_pass(world: World) -> None:
    mids = [str(uuid.uuid4()) for _ in world.orgs]
    for org, mid in zip(world.orgs, mids, strict=True):
        await _commit(world, org, mid, "`Reader.read_rows` returns its limit.", version=1)
    result = await _pass(world)
    for org, mid in zip(world.orgs, mids, strict=True):
        assert await _links(org, mid) == [(PATH, READ_ROWS, "fresh")]
    assert result.linked >= 3


async def test_for_file_in_the_code_namespace_shows_the_state(world: World) -> None:
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app.for_file import handle_memory_for_file

    org, mid = world.orgs[0], str(uuid.uuid4())
    code = world.code[org]
    # the text names the file by its path, so a read with no link to show marks it `unlinked`
    text = f"`Reader.read_rows` in {PATH} returns its limit."
    await _commit(world, org, mid, text, version=1, namespace=code)
    await _pass(world)
    out = await handle_memory_for_file(MemoryForFileInput(org=org, namespace=code, path=PATH))
    assert [(h.memory_key, h.code_state) for h in out.hits] == [("notes/reader", "fresh")]
