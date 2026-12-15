"""A second branch of a multi-branch repository joins its store, stores no chunk row of
its own for a file the store already holds, and reads the store's (real ClickHouse).

A self-service repository's shape: the caller owns no namespace in the org (a code namespace's directory
row carries no owner), so the directory cannot place the creator and the creator's own
admin grant is the only grant on the name. The add still writes the trunk's member row
naming its store, `code.repo.add_branch` writes the branch's the same way, and the
branch's write of a file the trunk already indexed costs it a member row alone.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.code.app import repo_admin
from server.code.app.index import repo_registry as reg
from server.code.app.index import store_sweep, store_write
from server.code.app.index.retire import code_tables_keyed_by_namespace, refresh_code_views
from server.code.app.index.store_control.keeper import fleet as store_fleet
from server.code.app.index.store_control.keeper import membership, registry
from server.code.app.index.store_control.keeper import move as store_move
from server.code.domain.index import repos, stores
from server.code.store.index import CodeRepo, content_store
from server.code.store.index.rows import build_row, version_now
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _default_client
from server.erasure.store import steps_memory as memory_steps
from server.identity.app import org_rule_readers
from server.identity.store import grants as grants_repo
from tests.integration import _store_fleet_fakes as fleet_fakes
from tests.integration._store_registry import drop_org, registry_rows, seed_registry

PATH = "src/a.py"
BODY = "def a() -> int:\n    return 1\n"
CREATOR = "maker@acme.example"


def _chunk(org: str, namespace: str, chunk_id: str) -> dict[str, Any]:
    return build_row(
        "code_chunks",
        org=org,
        namespace=namespace,
        embedding_model="",
        path=PATH,
        chunk_id=chunk_id,
        kind="function",
        start_line=1,
        end_line=2,
        content=BODY,
        content_hash="sha16:" + "a" * 16,
        lexemes="def a int return",
        indexed_commit="abc1234",
        version=version_now(),
    )


@asynccontextmanager
async def _deployment(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, str]]:
    """The branch world, lent to one test and torn down after it.

    The eligibility seam is borrowed, not cleared: every test in the process shares the
    one `wire()` installed, so the answer is put back as it was found.
    """
    client = _default_client()
    await client.connect()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    org = "it-mb-" + uuid.uuid4().hex[:8]
    trunk, branch = "code-w-mb", "code-w-mb-dev"
    stores.reset_for_tests()
    repos.reset_for_tests()

    async def _org_readable(o: str, ns: str) -> bool:
        return True

    async def _unrestricted(o: str, ns: str) -> bool:
        return False

    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", _org_readable)
    monkeypatch.setattr("server.auth.authz.is_store_share_open", _org_readable)
    monkeypatch.setattr("server.identity.app.namespace_classification.is_restricted", _unrestricted)
    monkeypatch.setattr(store_fleet, "fleet_reads_stores", fleet_fakes.reads(True))
    previous = content_store.use_eligibility(org_rule_readers.only_org_rule_readers)
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    # The registration's own grant: admin, written by its own subject.
    await client.insert(
        "loom.namespace_grants",
        [
            {
                "org": org,
                "namespace": ns,
                "subject": CREATOR,
                "role": "admin",
                "status": "active",
                "granted_at": now,
                "granted_by": CREATOR,
                "revoked_at": None,
                "version": version_now(),
            }
            for ns in (trunk, branch)
        ],
    )
    # ... and the registration's own row, which names the creator the grant is read against.
    await client.insert(
        "loom.code_repos",
        [
            {
                "org": org,
                "namespace": ns,
                "repo": "acme/widgets",
                "git_remote": "https://git.example/acme/widgets.git",
                "git_branch": "main",
                "row_kind": "page",
                "created_by": CREATOR,
                "created_at": now,
                "updated_at": now,
                "version": version_now(),
            }
            for ns in (trunk, branch)
        ],
    )
    try:
        yield {"org": org, "trunk": trunk, "branch": branch}
    finally:
        content_store.use_eligibility(previous)
        stores.reset_for_tests()
        repos.reset_for_tests()
        for table in (
            "loom.code_chunks",
            "loom.code_chunk_members",
            "loom.code_store_intents",
            "loom.code_index_state",
            "loom.namespace_grants",
            "loom.code_repos",
        ):
            await client.execute(
                f"ALTER TABLE {table} DELETE WHERE org = {{org:String}}", {"org": org}
            )
        await drop_org(org)
        await client.disconnect()


@pytest.fixture
async def deployment(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict[str, str]]:
    async with _deployment(monkeypatch) as world:
        yield world


async def test_the_branch_world_gives_the_shared_eligibility_seam_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A test's eligibility answer must not outlive it: the whole suite shares one
    process, and a process left unwired answers INDEXING for every store read."""
    wired = content_store._eligibility
    assert wired is org_rule_readers.only_org_rule_readers, "the session wiring"
    async with _deployment(monkeypatch) as world:
        assert await content_store.member_eligible(world["org"], world["trunk"]) is True
    assert content_store._eligibility is wired


async def _create_trunk(org: str, trunk: str) -> str:
    return await repo_admin._create_store(
        org=org,
        namespace=trunk,
        repo="acme/widgets",
        git_remote="https://forge.example/acme/widgets.git",
        branch="main",
        classification="standard",
        join_policy="open",
        path_prefixes=[],
        exclude=[],
        exclude_generated=True,
    )


async def _add_branch(org: str, trunk: str, branch: str) -> str:
    org_readable = await repo_admin._shares_store(org, branch, "standard", "open")
    store = await repo_admin._join_store(org, trunk, branch, org_readable=org_readable)
    assert store is not None
    return store


async def _member_rows(org: str, namespace: str) -> list[dict[str, Any]]:
    return await _default_client().query_all(
        "SELECT chunk_id, store FROM loom.code_chunk_members FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL",
        {"org": org, "ns": namespace},
    )


async def _count(org: str, namespace: str) -> int:
    row = await _default_client().query_one(
        "SELECT count() AS n FROM loom.code_chunks FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": org, "ns": namespace},
    )
    return int((row or {}).get("n") or 0)


async def test_a_second_branch_stores_no_chunks_of_its_own(deployment: dict[str, str]) -> None:
    org, trunk, branch = deployment["org"], deployment["trunk"], deployment["branch"]
    repo = CodeRepo(_default_client())
    chunk_id = str(uuid.uuid4())

    name = await _create_trunk(org, trunk)
    trunk_member = stores.member(org, trunk)
    assert trunk_member is not None and trunk_member.store == name, (
        "the trunk's member row names its store"
    )

    # The trunk indexes the file: one store row, the content in the store's namespace.
    await store_write.write_chunk_rows(
        repo, org, trunk, path=PATH, model="", fresh=[_chunk(org, name, chunk_id)]
    )
    assert await _count(org, name) == 1
    assert [str(r["chunk_id"]) for r in await _member_rows(org, trunk)] == [chunk_id]

    # A second branch joins the same store and indexes the same file.
    joined = await _add_branch(org, trunk, branch)
    assert joined == name
    adopt = await store_write.adoption(repo, org, branch, PATH, "", [chunk_id])
    assert adopt is not None and adopt.adoptable == {chunk_id}, "the store's chunk is adoptable"

    await store_write.write_chunk_rows(
        repo, org, branch, path=PATH, model="", adopted=[_chunk(org, name, chunk_id)]
    )

    # No chunk row of its own: one member row naming the store's chunk.
    assert await _count(org, branch) == 0, "a second branch must not re-chunk what the store holds"
    members = await _member_rows(org, branch)
    assert [(str(r["chunk_id"]), str(r["store"])) for r in members] == [(chunk_id, name)]
    assert await _count(org, name) == 1

    # And it reads the store's rows through its own namespace.
    row = await repo.chunk_query_one(
        org,
        branch,
        "SELECT content FROM loom.code_chunks FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND path = {path:String}",
        {"org": org, "ns": branch, "path": PATH},
    )
    assert row is not None and row["content"] == BODY
    src = await content_store.chunk_source(org, branch)
    assert src.shared and src.store == name


async def test_the_sweep_keeps_the_creator_granted_member(deployment: dict[str, str]) -> None:
    """The registration and the sweep answer alike: the creator's own grant neither takes
    the member out at creation nor at the next pass (no create-then-move-out)."""
    org, trunk = deployment["org"], deployment["trunk"]
    name = await _create_trunk(org, trunk)
    reg.set_registry_repos(
        [
            reg.row_to_config(
                {
                    "org": org,
                    "namespace": trunk,
                    "repo": "acme/widgets",
                    "git_branch": "main",
                    "row_kind": "page",
                    "active": True,
                    "store_member": 1,
                }
            )
        ],
        frozenset(),
    )
    assert await content_store.member_eligible(org, trunk) is True
    assert await grants_repo.org_principals(org, [CREATOR]) == set(), (
        "the directory cannot place the creator — the grant alone must carry the decision"
    )
    repo = CodeRepo(_default_client())
    await store_sweep.sweep_all(repo=repo)
    [member] = [
        r
        for r in await registry.registry_rows(repo)
        if r["org"] == org and r["namespace"] == trunk and r["row_kind"] == stores.MEMBER_ROW
    ]
    assert member["active"] and member["store"] == name, "the pass left the trunk in its store"
    assert [ns for o, ns in await store_move.pending(repo) if o == org] == []


async def test_a_removed_last_member_leaves_no_active_store_row(deployment: dict[str, str]) -> None:
    """`code_store.forget` for the last member takes the repository row back and clears
    the state rows the sweep wrote under the store's name."""
    org, trunk = deployment["org"], deployment["trunk"]
    repo = CodeRepo(_default_client())
    name = await _create_trunk(org, trunk)
    await repo.set_state(org, name, "store_mark", '{"generation": 1, "mark_version": 1}')
    assert await membership.forget_member(org, trunk) == 2
    rows = [r for r in await registry_rows() if r["org"] == org]
    assert {(r["namespace"], r["row_kind"]): r["active"] for r in rows} == {
        (name, "repository"): False,
        (trunk, "member"): False,
    }
    state = await _default_client().query_one(
        "SELECT count() AS n FROM loom.code_index_state WHERE org = {org:String} "
        "AND namespace = {store:String}",
        {"org": org, "store": name},
    )
    assert int((state or {}).get("n") or 0) == 0


def _entry(org: str, namespace: str) -> Any:
    return reg.row_to_config(
        {
            "org": org,
            "namespace": namespace,
            "repo": "acme/widgets",
            "git_branch": "main",
            "row_kind": "page",
            "active": True,
            "store_member": 1,
        }
    )


async def _shared_world(deployment: dict[str, str]) -> tuple[str, str, dict[str, Any]]:
    """The trunk indexed into its store, the branch joined and naming the store's chunk —
    one store row, a member row each: the shape a repository has once its second branch has joined."""
    org, trunk, branch = deployment["org"], deployment["trunk"], deployment["branch"]
    repo = CodeRepo(_default_client())
    name = await _create_trunk(org, trunk)
    chunk_id = str(uuid.uuid4())
    await store_write.write_chunk_rows(
        repo, org, trunk, path=PATH, model="", fresh=[_chunk(org, name, chunk_id)]
    )
    assert await _add_branch(org, trunk, branch) == name
    await store_write.write_chunk_rows(
        repo, org, branch, path=PATH, model="", adopted=[_chunk(org, name, chunk_id)]
    )
    assert await _count(org, name) == 1 and await _count(org, branch) == 0
    assert len(await _member_rows(org, branch)) == 1, "the branch holds a manifest row"
    return name, branch, {"org": org, "trunk": trunk, "branch": branch}


async def test_a_retired_member_keeps_its_content_in_the_store(
    deployment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member whose index is gone — the registry row a `code.repo.remove` deactivated
    before its erasure refused the call — is not moved out. A move copies the store's
    rows into a namespace nothing indexes: the content lands twice, the store keeps its
    copy because the member rows still name it, and the reuse the store exists for is
    lost. Its `code_chunk_members` rows are the whole of what it holds."""
    from server.code.app.index import store_sweep

    name, branch, world = await _shared_world(deployment)
    org, trunk = world["org"], world["trunk"]
    # The branch's entry retires; the read of an unregistered name is False.
    reg.set_registry_repos([_entry(org, trunk)], frozenset())

    async def _not_readable(o: str, ns: str) -> bool:
        return ns != branch

    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", _not_readable)
    monkeypatch.setattr("server.auth.authz.is_store_share_open", _not_readable)
    assert repos.repo_for_namespace(org, branch) is None, "no entry names the retired member"
    assert await content_store.member_eligible(org, branch) is False

    await store_sweep.sweep_all()

    assert await _count(org, branch) == 0, "a retired member keeps no chunk row of its own"
    assert await _count(org, name) == 1, "the store still holds the content"
    assert sorted(str(r["store"]) for r in await _member_rows(org, branch)) == [name]


async def test_a_live_member_whose_readers_changed_still_moves_out(
    deployment: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rule is the retired index, not ineligibility: a member still registered whose
    readers left the org rule keeps its own copy and sheds the store, as before."""
    from server.code.app.index import store_sweep

    name, branch, world = await _shared_world(deployment)
    org, trunk = world["org"], world["trunk"]
    reg.set_registry_repos([_entry(org, trunk), _entry(org, branch)], frozenset())

    async def _not_readable(o: str, ns: str) -> bool:
        return ns != branch

    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", _not_readable)
    monkeypatch.setattr("server.auth.authz.is_store_share_open", _not_readable)
    assert repos.repo_for_namespace(org, branch) is not None
    assert await content_store.member_eligible(org, branch) is False

    await store_sweep.sweep_all()

    assert await _count(org, branch) == 1, "the live member's content moves out of the store"


async def _under(org: str, store: str) -> dict[str, int]:
    """Rows under the store's name, per table (0 is absent)."""
    ch = _default_client()
    out: dict[str, int] = {}
    for table, column in (
        ("loom.code_chunks", "namespace"),
        ("loom.code_chunk_members", "store"),
        ("loom.code_index_state", "namespace"),
        ("loom.code_store_term_df", "namespace"),
        ("loom.code_store_intents", "store"),
    ):
        row = await ch.query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{o:String}} AND {column} = {{s:String}}",
            {"o": org, "s": store},
        )
        out[table] = int((row or {}).get("n") or 0)
    return {t: n for t, n in out.items() if n}


async def _registry(org: str) -> dict[tuple[str, str], bool]:
    rows = [r for r in await registry_rows() if r["org"] == org]
    return {(str(r["namespace"]), str(r["row_kind"])): bool(r["active"]) for r in rows}


async def _remove(org: str, namespace: str) -> None:
    """The erasure saga's steps for one member, in their order."""
    await membership.succeed_trunk(org, namespace)
    await memory_steps.purge_code_index_by_namespace(
        org,
        namespace,
        code_tables=code_tables_keyed_by_namespace,
        refresh_views=refresh_code_views,
    )
    await membership.release_member(org, namespace)
    await membership.forget_member(org, namespace)


async def _two_member_repository(world: dict[str, str]) -> str:
    org, trunk, branch = world["org"], world["trunk"], world["branch"]
    repo = CodeRepo(_default_client())
    chunk_id = str(uuid.uuid4())
    name = await _create_trunk(org, trunk)
    await store_write.write_chunk_rows(
        repo, org, trunk, path=PATH, model="", fresh=[_chunk(org, name, chunk_id)]
    )
    await _add_branch(org, trunk, branch)
    await store_write.write_chunk_rows(
        repo, org, branch, path=PATH, model="", adopted=[_chunk(org, name, chunk_id)]
    )
    return name


async def test_removing_every_member_leaves_only_inactive_registry_rows(
    deployment: dict[str, str],
) -> None:
    """(a) After the last member is removed, no state row, no pin and no content row is
    left under the store name, and every registry row naming it is inactive."""
    org = deployment["org"]
    name = await _two_member_repository(deployment)
    await store_sweep.sweep_all(repo=CodeRepo(_default_client()))
    assert (await _under(org, name))["loom.code_index_state"] > 0, "the sweep wrote its state"
    for ns in (deployment["branch"], deployment["trunk"]):
        await _remove(org, ns)
    assert await _under(org, name) == {}  # nothing names a row, so none is left
    assert not any((await _registry(org)).values())


async def test_a_sweep_pass_started_before_a_removal_writes_nothing_under_the_removed_store(
    deployment: dict[str, str],
) -> None:
    """A pass reads the registry once, then sweeps store after store; a store whose last
    member is removed in between must not get its state rows back, or nothing ever
    clears them (no active row names the store, so no pass looks at it again)."""
    org = deployment["org"]
    repo = CodeRepo(_default_client())
    name = await _two_member_repository(deployment)
    rows = await registry.registry_rows(repo)  # the pass's snapshot, taken first
    head = next(r for r in rows if r["row_kind"] == stores.REPOSITORY_ROW and r["org"] == org)
    for ns in (deployment["branch"], deployment["trunk"]):
        await _remove(org, ns)
    await store_sweep.sweep_store(org, head, rows, repo=repo)
    assert await _under(org, name) == {}  # the last member left: no content, no state


async def test_the_sweep_reclaims_the_content_of_a_store_no_member_names(
    deployment: dict[str, str],
) -> None:
    """(b) An active repository row no member row names (a creation that stopped, a
    removal that stopped before its purge) is taken back by the sweep with what it held:
    the registry row, the state rows, the pins and the content rows."""
    org = deployment["org"]
    repo = CodeRepo(_default_client())
    name = stores.new_store_name()
    await seed_registry(
        repo,
        [
            {
                "org": org,
                "namespace": name,
                "row_kind": stores.REPOSITORY_ROW,
                "store": name,
                "repository": name,
                "repo_key": "acme/widgets",
                "git_remote": "https://forge.example/acme/widgets.git",
                "trunk_namespace": deployment["trunk"],
                "id_seed": deployment["trunk"],
                "active": True,
                "updated_at": naive_utc_now() - timedelta(days=2),
            }
        ],
    )
    await _default_client().insert("loom.code_chunks", [_chunk(org, name, str(uuid.uuid4()))])
    assert await _count(org, name) == 1
    reg.set_registry_repos([], frozenset())
    await store_sweep.sweep_all(repo=repo)
    assert await _under(org, name) == {}
    assert (await _registry(org))[(name, stores.REPOSITORY_ROW)] is False


async def test_the_reap_of_an_orphan_store_takes_its_chunk_member_rows_too(
    deployment: dict[str, str],
) -> None:
    """(b') The orphan's content rows are named by chunk-member rows of a namespace no
    registry row lists (a member row deleted by hand, a registry restored from before the
    add). No registry row names the store, so those bindings name nothing either: the
    reap drops them and then the content, leaving no row under the store in any table."""
    org = deployment["org"]
    repo = CodeRepo(_default_client())
    name = stores.new_store_name()
    await seed_registry(
        repo,
        [
            {
                "org": org,
                "namespace": name,
                "row_kind": stores.REPOSITORY_ROW,
                "store": name,
                "repository": name,
                "repo_key": "acme/widgets",
                "git_remote": "https://forge.example/acme/widgets.git",
                "trunk_namespace": deployment["trunk"],
                "id_seed": deployment["trunk"],
                "active": True,
                "updated_at": naive_utc_now() - timedelta(days=2),
            }
        ],
    )
    chunk_id = str(uuid.uuid4())
    await _default_client().insert("loom.code_chunks", [_chunk(org, name, chunk_id)])
    await _default_client().insert(
        "loom.code_chunk_members",
        [
            {
                "org": org,
                "namespace": "code-gone-member",
                "store": name,
                "path": PATH,
                "chunk_id": chunk_id,
                "version": version_now(),
            }
        ],
    )
    assert (await _under(org, name))["loom.code_chunk_members"] == 1
    reg.set_registry_repos([], frozenset())
    await store_sweep.sweep_all(repo=repo)
    assert await _under(org, name) == {}
    for table in await repo.store_chunk_tables():
        row = await _default_client().query_one(
            f"SELECT count() AS n FROM {table} WHERE org = {{o:String}} AND namespace = {{s:String}}",
            {"o": org, "s": name},
        )
        assert int((row or {}).get("n") or 0) == 0, table
    assert (await _registry(org))[(name, stores.REPOSITORY_ROW)] is False
