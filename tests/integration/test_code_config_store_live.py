"""An operator entry that says `shared` is built by the worker into its repository's store and
answers as an index with rows of its own; its sibling entries, a fork from another remote among
them, share the chunks it holds, and an entry that does not say so is copied in when one exists.
Against the live ClickHouse and a real git repository; skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from server.code.domain.index import content_stores, repos
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

_MAIN = {f"src/{n}.py": f"def {n}_fn():\n    return '{n} v1'\n".encode() for n in "abcde"}
_NEAR = {"src/a.py": b"def a_fn():\n    return 'a v2'\n"}
REPO = "example/config"


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _sh(*args: str) -> None:
    subprocess.run(args, check=True, capture_output=True)


def _commit(work: Path, files: dict[str, bytes]) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


class _Env:
    def __init__(self, org: str, tag: str, work: Path, fork: Path) -> None:
        self.org, self.tag, self.work, self.fork = org, tag, work, fork
        self.entries: list[dict[str, Any]] = []

    def entry(self, name: str, branch: str, **kw: Any) -> dict[str, Any]:
        return {
            "org": self.org,
            "namespace": f"code-{name}-{self.tag}",
            "repo": REPO,
            "git_dir": str(self.work / ".git"),
            "git_remote": "https://example.net/config.git",
            "git_branch": branch,
            "path_prefixes": ["src/"],
            **kw,
        }

    async def configure(
        self, monkeypatch: pytest.MonkeyPatch, *entries: dict[str, Any]
    ) -> dict[str, Any]:
        """The deployment lists these entries, as a process that has just read the registry
        sees them: the routes are decided by what each namespace holds now."""
        from server.code.app.index.repo_registry import settle_operator_routes
        from server.settings import settings

        self.entries = list(entries)
        monkeypatch.setattr(settings, "code_repos_json", json.dumps(list(entries)))
        repos.reset_for_tests()
        repos.set_registry_repos([], frozenset())  # the registry is read
        await settle_operator_routes()
        return {c.namespace.split("-")[1]: c for c in repos.configured_repos()}

    @property
    def store(self) -> str:
        return content_stores.store_namespace(self.org, REPO)


@pytest.fixture
async def env(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    if settings.storage_authority == "postgres":  # what a server's boot records for the command
        from server.core import pg_profile

        await pg_profile.require_authority(get_client())
    from server.core import instances

    # A live server of this build: a new entry shares once the fleet reads the shared form.
    await instances.beat(get_client())
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    e = _Env(unique_org("cfg"), os.urandom(4).hex(), work, tmp_path / "fork.git")
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))
    monkeypatch.setattr(settings, "code_org", e.org)
    monkeypatch.setattr(settings, "code_repo", REPO)
    monkeypatch.setattr(settings, "code_namespace", f"code-main-{e.tag}")
    monkeypatch.setattr(settings, "code_git_dir", str(work / ".git"))
    yield CodeRepo(), e
    repos.reset_for_tests()


def _run_backfill(e: Any, cfg: Any) -> str:
    """`loom code backfill --workers 2` of the entry, in a process of its own that reads the
    configuration from the environment as the operator's command does; its output."""
    env = {
        **os.environ,
        "LOOM_CODE_REPOS_JSON": json.dumps(e.entries),
        "LOOM_CODE_ORG": e.org,
        "LOOM_CODE_REPO": REPO,
        "LOOM_CODE_NAMESPACE": f"code-main-{e.tag}",
        "LOOM_CODE_GIT_DIR": str(e.work / ".git"),
        "LOOM_CODE_SCIP_LOCK_DIR": str(e.work.parent / "locks"),
    }
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "server.cli",
            "code",
            "backfill",
            "--org",
            cfg.org,
            "--namespace",
            cfg.namespace,
            "--embed",
            "--allow-fake-embedder",
            "--no-fetch",
            "--workers",
            "2",
        ],  # fmt: skip
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout[-1500:] + done.stderr[-1500:]
    return done.stdout


def _reused(out: str) -> int:
    """The vectors the run took from `embed_reuse_from`, by its closing line."""
    return int(re.findall(r"'embed_reused': (\d+)", out)[-1])


async def _backfill(e: Any, cfg: Any) -> str:
    return await asyncio.to_thread(_run_backfill, e, cfg)


async def _held(repo: Any, ns: str, table: str = "loom.code_chunks") -> int:
    row = await repo._ch.query_one(
        f"SELECT count() AS n FROM {table} FINAL WHERE namespace = {{ns:String}} "
        "AND tombstoned_at IS NULL",
        {"ns": ns},
    )
    return int(row["n"])


async def _chunk_ids(repo: Any, cfg: Any, path: str) -> set[str]:
    rows = await repo._ch.query_all(
        "SELECT chunk_id FROM loom.code_chunk_members FINAL WHERE namespace = {n:String} "
        "AND path = {p:String} AND tombstoned_at IS NULL",
        {"n": cfg.namespace, "p": path},
    )
    return {str(r["chunk_id"]) for r in rows}


async def test_a_new_entry_is_built_into_the_store_and_answers_as_an_index_of_its_own(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.embedding.embedder import get_embedder

    repo, e = env
    _commit(e.work, _MAIN)
    main = (await e.configure(monkeypatch, e.entry("main", "main")))["main"]

    await _backfill(e, main)

    assert await _held(repo, main.namespace) == 0, "no chunk row of its own"
    assert await _held(repo, e.store) > 0
    assert await _held(repo, main.namespace, "loom.code_chunk_members") > 0
    model = get_embedder().model_name
    rows = await repo.chunks_for_paths(e.org, main.namespace, model, ["src/a.py"])
    assert [r["path"] for r in rows] == ["src/a.py"]
    q = [1.0] * 3072
    assert await repo.vector_search_chunks(e.org, main.namespace, model, q, pool=5)
    assert await repo.lexical_search_chunks(e.org, main.namespace, model, ["a_fn"], [1.0], pool=5)
    assert await repo.grep_chunks(e.org, main.namespace, "a v1")


async def test_a_second_entry_takes_its_vectors_from_the_first_and_the_store_holds_a_chunk_once(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, e = env
    _commit(e.work, _MAIN)
    _git(e.work, "checkout", "-q", "-b", "near")
    _commit(e.work, _NEAR)
    cfgs = await e.configure(
        monkeypatch,
        e.entry("main", "main"),
        e.entry("near", "near"),
    )
    await _backfill(e, cfgs["main"])
    in_store = await _held(repo, e.store)

    out = await _backfill(e, cfgs["near"])

    assert _reused(out) >= 4, "the store already holds the vectors of the unchanged files"
    assert await _held(repo, e.store) <= in_store + 1, "the store holds a shared chunk once"
    assert (
        await _chunk_ids(repo, cfgs["main"], "src/b.py")
        == await _chunk_ids(repo, cfgs["near"], "src/b.py")
        != set()
    ), "the two branches name one chunk"


@pytest.mark.parametrize(
    "changed",
    [
        {"repo": "Example/Config"},
        {"repo": "original/config"},
        {"git_remote": "https://example.org/moved/config.git"},
        {"repo": "original/config", "git_remote": "https://example.org/original/config.git"},
    ],
    ids=["another spelling", "another repo", "another remote", "both"],
)
async def test_an_entry_listed_under_another_repository_name_keeps_the_store_of_its_chunks(
    env: Any, monkeypatch: pytest.MonkeyPatch, changed: dict[str, str]
) -> None:
    """Two branches share a store; the configuration then names their repository or its remote
    otherwise. After the restart both read what they read before, a later backfill of one
    embeds nothing again, and the freeing takes nothing."""
    from server.code.app.index import store_sweep
    from server.embedding.embedder import get_embedder

    repo, e = env
    _commit(e.work, _MAIN)
    _git(e.work, "checkout", "-q", "-b", "near")
    _commit(e.work, _NEAR)
    before = await e.configure(monkeypatch, e.entry("main", "main"), e.entry("near", "near"))
    for cfg in before.values():
        await _backfill(e, cfg)
    model = get_embedder().model_name
    paths = sorted(_MAIN)

    async def read(name: str) -> list[tuple[str, str]]:
        rows = await repo.chunks_for_paths(e.org, before[name].namespace, model, paths)
        return sorted((str(r["path"]), str(r["content"])) for r in rows)

    held = {name: await read(name) for name in before}
    assert all({p for p, _ in rows} == set(paths) for rows in held.values())
    in_store = await _held(repo, e.store)

    after = await e.configure(
        monkeypatch, e.entry("main", "main", **changed), e.entry("near", "near", **changed)
    )

    assert {c.content_store for c in after.values()} == {e.store}
    assert {name: await read(name) for name in after} == held
    await _backfill(e, after["near"])
    assert await _held(repo, e.store) == in_store, "the same chunks, in the same store"
    assert await store_sweep.free_org(e.org) == 0
    assert {name: await read(name) for name in after} == held


async def test_an_entry_whose_member_rows_name_chunks_of_two_stores_is_left_undecided(
    env: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Which of the two is its own cannot be told from its rows: nothing is chosen, its writes
    wait, the log names both stores, and nothing it names is freed."""
    from server.code.app.index import store_sweep
    from tests.integration.store_writes import write_chunk_rows
    from tests.integration.test_code_content_store_live import _row

    repo, e = env
    _commit(e.work, _MAIN)
    main = (await e.configure(monkeypatch, e.entry("main", "main")))["main"]
    await _backfill(e, main)
    other = content_stores.store_namespace(e.org, "another/config")
    monkeypatch.setitem(repos._operator_routes, (e.org, main.namespace), other)
    row = {**_row(main.namespace, 0, "src/z.py", 1, "zero"), "org": e.org}
    await write_chunk_rows(repo, e.org, main.namespace, new=[row])
    in_store = await _held(repo, e.store)

    with caplog.at_level("WARNING"):
        await e.configure(monkeypatch, e.entry("main", "main"))

    assert repos.route_undecided(e.org, main.namespace)
    assert any(e.store in r.message and other in r.message for r in caplog.records)
    assert await store_sweep.free_org(e.org) == 0
    assert (await _held(repo, e.store), await _held(repo, other)) == (in_store, 1)


async def test_entries_with_other_embedding_exclusions_share_and_a_vector_serves_both(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main` is built into the store alone; after a restart `near`, listed before it, leaves
    `src/a.py` unembedded. Both read the store, whatever the order: `near`'s build writes its
    stub of the chunk, which does not replace `main`'s vector, and both read the vector."""
    from server.embedding.embedder import get_embedder

    repo, e = env
    _commit(e.work, _MAIN)
    _git(e.work, "checkout", "-q", "-b", "near")
    _commit(e.work, {"src/b.py": b"def b_fn():\n    return 'b v2'\n"})  # src/a.py as on main
    main = (await e.configure(monkeypatch, e.entry("main", "main")))["main"]
    await _backfill(e, main)
    model = get_embedder().model_name

    async def read(ns: str) -> list[tuple[str, int]]:
        rows = await repo.chunk_query_all(
            e.org,
            ns,
            "SELECT path, embedding_dim FROM loom.code_chunks FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND embedding_model = {model:String}"
            " AND path = 'src/a.py' AND tombstoned_at IS NULL",
            {"org": e.org, "ns": ns, "model": model},
        )
        return [(str(r["path"]), int(r["embedding_dim"]) > 0) for r in rows]

    assert await read(main.namespace) == [("src/a.py", True)]

    cfgs = await e.configure(
        monkeypatch,
        e.entry("near", "near", embed_exclude=["src/a.py"]),
        e.entry("main", "main"),
    )
    assert cfgs["main"].content_store == cfgs["near"].content_store == e.store
    await _backfill(e, cfgs["near"])

    assert await read(main.namespace) == [("src/a.py", True)]
    assert await read(cfgs["near"].namespace) == [("src/a.py", True)]


async def test_an_entry_that_shared_and_is_listed_restricted_keeps_what_its_members_name(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main` is built into the store, then listed restricted after a restart. Rows of its
    own would be empty: it is left undecided instead, and the freeing keeps every store row
    its member rows name."""
    from server.code.app.index import store_sweep

    repo, e = env
    _commit(e.work, _MAIN)
    main = (await e.configure(monkeypatch, e.entry("main", "main")))["main"]
    await _backfill(e, main)

    async def held() -> tuple[int, int]:
        rows = await repo._ch.query_one(
            "SELECT (SELECT count() FROM loom.code_chunks FINAL WHERE org = {o:String}"
            " AND namespace = {s:String} AND tombstoned_at IS NULL) AS chunks,"
            " (SELECT count() FROM loom.code_chunk_members FINAL WHERE org = {o:String}"
            " AND namespace = {n:String} AND tombstoned_at IS NULL) AS members",
            {"o": e.org, "s": e.store, "n": main.namespace},
        )
        return int(rows["chunks"]), int(rows["members"])

    before = await held()
    assert before[0] and before[1]
    cfgs = await e.configure(monkeypatch, e.entry("main", "main", classification="restricted"))

    assert repos.route_undecided(e.org, cfgs["main"].namespace)
    assert await store_sweep.free_store(e.org, e.store) == 0
    assert await held() == before


async def test_a_fork_entry_from_another_remote_shares_the_store(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, e = env
    _commit(e.work, _MAIN)
    _sh("git", "clone", "-q", "--bare", str(e.work), str(e.fork))
    _git(e.work, "checkout", "-q", "-b", "near")
    _commit(e.work, _NEAR)
    _sh("git", "-C", str(e.fork), "fetch", "-q", str(e.work), "near:near")
    cfgs = await e.configure(
        monkeypatch,
        e.entry("main", "main"),
        e.entry(
            "fork",
            "near",
            git_dir=str(e.fork),
            git_remote="https://example.org/fork/config.git",
        ),
    )
    assert set(cfgs) == {"main", "fork"}, "both load: the clones are two"
    assert {c.content_store for c in cfgs.values()} == {e.store}
    await _backfill(e, cfgs["main"])
    in_store = await _held(repo, e.store)

    out = await _backfill(e, cfgs["fork"])

    assert _reused(out) >= 4, "the store holds the vectors the fork needs"
    assert await _held(repo, e.store) <= in_store + 1
    assert await _held(repo, cfgs["fork"].namespace) == 0


async def test_an_entry_with_rows_of_its_own_keeps_them_and_is_copied_in_when_a_sibling_shares(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import store_fill
    from server.code.app.index.pass_budget import pass_budget

    repo, e = env
    _commit(e.work, _MAIN)
    _git(e.work, "checkout", "-q", "-b", "near")
    _commit(e.work, _NEAR)
    # an index from before: restricted, it keeps rows of its own
    old = (await e.configure(monkeypatch, e.entry("main", "main", classification="restricted")))[
        "main"
    ]
    await _backfill(e, old)
    own_rows = await _held(repo, old.namespace)
    assert own_rows > 0 and await _held(repo, e.store) == 0

    cfgs = await e.configure(monkeypatch, e.entry("main", "main"), e.entry("near", "near"))
    assert cfgs["main"].content_store == "" and cfgs["near"].content_store == e.store
    await _backfill(e, cfgs["near"])
    await store_fill.fill_when_owed(cfgs["main"], repo, pass_budget())

    assert await _held(repo, cfgs["main"].namespace) == own_rows, "it keeps its rows"
    members = await _held(repo, cfgs["main"].namespace, "loom.code_chunk_members")
    assert members == own_rows, "and the store holds them too"


async def test_an_entry_whose_only_rows_are_of_an_unmapped_model_keeps_its_route(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry's only chunks are in the table an older model was mapped to. Restarted with the
    mapping removed it still has rows of its own, so what it writes then is read after a restart
    with the mapping back: it never moves to the store and back."""
    from server.core.vectors import code_tables
    from server.embedding.embedder import get_embedder
    from server.settings import settings
    from tests.integration.test_code_content_store_live import _row, chunk_clone

    repo, e = env
    _commit(e.work, _MAIN)
    table = f"loom.code_chunks_older_{e.tag}"
    await chunk_clone(repo._ch, table, coded=False)

    async def restart(mapped: bool) -> Any:
        tables = {"older": {"table": table, "dim": 0}} if mapped else {}
        monkeypatch.setattr(settings, "code_vector_tables", json.dumps(tables))
        code_tables.reset()
        return (await e.configure(monkeypatch, e.entry("main", "main")))["main"]

    try:
        ns = (await restart(True)).namespace
        old = {**_row(ns, 0, "old.py", 1, "old"), "org": e.org, "embedding_model": "older"}
        await repo.insert_rows("code_chunks", [old])
        assert (await restart(True)).content_store == ""

        main = await restart(False)
        assert main.content_store == "", "the retained table counts"
        await _backfill(e, main)
        model = get_embedder().model_name
        read = await repo.live_chunks_for_paths(e.org, ns, ["src/a.py"], model)
        assert len(read["src/a.py"]) == 1

        assert (await restart(True)).content_store == ""
        assert await repo.live_chunks_for_paths(e.org, ns, ["src/a.py"], model) == read
    finally:
        monkeypatch.setattr(settings, "code_vector_tables", "")
        code_tables.reset()
        await repo._ch.execute(f"DROP TABLE IF EXISTS {table}")


async def test_a_restricted_entry_keeps_its_rows_and_never_reaches_the_store(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, e = env
    _commit(e.work, _MAIN)
    cfgs = await e.configure(
        monkeypatch,
        e.entry("main", "main"),
        e.entry("secret", "main", classification="restricted"),
    )
    await _backfill(e, cfgs["main"])
    await _backfill(e, cfgs["secret"])

    assert await _held(repo, cfgs["secret"].namespace) > 0
    assert await _held(repo, cfgs["secret"].namespace, "loom.code_chunk_members") == 0
    assert await _held(repo, cfgs["main"].namespace) == 0


async def test_an_entry_that_shared_keeps_its_store_with_self_service_off(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main` is built into the store; the process restarts with self-service off. The
    registry read decides its route as before: it reads the store, and writes go there."""
    from server.code.app.index import repo_registry as reg
    from server.embedding.embedder import get_embedder
    from server.settings import settings

    repo, e = env
    _commit(e.work, _MAIN)
    main = (await e.configure(monkeypatch, e.entry("main", "main")))["main"]
    await _backfill(e, main)
    model = get_embedder().model_name
    before = await repo.chunks_for_paths(e.org, main.namespace, model, ["src/a.py"])
    assert [r["path"] for r in before] == ["src/a.py"]

    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    repos.reset_for_tests()
    assert await reg.read_registry()

    assert repos.content_store_of(e.org, main.namespace) == e.store
    after = await repo.chunks_for_paths(e.org, main.namespace, model, ["src/a.py"])
    assert [r["path"] for r in after] == ["src/a.py"]


async def test_an_access_row_restricting_an_undecided_entry_frees_none_of_its_rows(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main` shared, then is listed restricted and left undecided; a maintainer writes a
    restricting access row for it. The freeing keeps every store row its member rows name."""
    from server.code.app.index import repo_registry as reg
    from server.code.app.index import store_sweep

    repo, e = env
    _commit(e.work, _MAIN)
    main = (await e.configure(monkeypatch, e.entry("main", "main")))["main"]
    await _backfill(e, main)
    before = await _held(repo, e.store)
    cfgs = await e.configure(monkeypatch, e.entry("main", "main", classification="restricted"))
    assert repos.route_undecided(e.org, cfgs["main"].namespace)

    await reg.upsert_access(
        cfgs["main"],
        classification="restricted",
        join_policy="closed",
        created_by="t",
        current=None,
    )
    await store_sweep.free_store(e.org, e.store)

    assert await _held(repo, e.store) == before
    assert await _held(repo, main.namespace, "loom.code_chunk_members") > 0


async def test_an_entry_whose_route_read_fails_with_self_service_off_writes_nothing(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`main` is built into the store; the process restarts with self-service off and the read
    of its member rows fails. Its route stays undecided and a write of its rows is refused;
    once the read answers, it reads the store with every file."""
    from unittest.mock import AsyncMock

    from server.code.app.index import grants
    from server.code.app.index import repo_registry as reg
    from server.code.store.index import content_store
    from server.embedding.embedder import get_embedder
    from server.settings import settings

    repo, e = env
    _commit(e.work, _MAIN)
    main = (await e.configure(monkeypatch, e.entry("main", "main")))["main"]
    await _backfill(e, main)
    model = get_embedder().model_name

    monkeypatch.setattr(settings, "code_self_service_enabled", False)
    repos.reset_for_tests()
    with monkeypatch.context() as m:
        m.setattr(
            content_store, "holds_member_rows", AsyncMock(side_effect=RuntimeError("read failed"))
        )
        await reg.refresh_db_repos(force=True)
        assert repos.route_undecided(e.org, main.namespace)
        assert not await grants.route_decided(e.org, main.namespace)
        with pytest.raises(content_store.NotGranted):
            await content_store.write_model_rows(repo, e.org, main.namespace, [])

    assert await grants.route_decided(e.org, main.namespace)
    assert repos.content_store_of(e.org, main.namespace) == e.store
    rows = await repo.chunks_for_paths(e.org, main.namespace, model, sorted(_MAIN))
    assert sorted({r["path"] for r in rows}) == sorted(_MAIN)
