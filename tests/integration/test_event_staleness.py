"""The refs leg of the code-link worker against a live ClickHouse: a memory written
through memory.set that names a PR in in-flight wording gets a ref in its repository's
trunk, a memory of a repository not indexed here keeps its numbers under its `repo:`
tag, one of no repository any more loses its refs, and a procedure gets none.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import os
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("eventrefs")
REMOTE = "https://github.com/acme/widgets.git"
ELSEWHERE = "https://github.com/acme/elsewhere.git"


@pytest.fixture
async def env(ch_client, tmp_path, monkeypatch):
    """A trunk of `acme/widgets` in the registry, and the queue's newest write."""
    import server.code.app.memory_links as code_side
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.memory.store import code_links as link_store
    from server.settings import settings

    await get_client().connect()
    start = await link_store.queue_tail()
    trunk, mem = f"code-widgets-{os.urandom(3).hex()}", f"agent-refs-{os.urandom(3).hex()}"
    entry = RepoConfig(
        org=ORG,
        namespace=trunk,
        repo="acme/widgets",
        git_dir=str(tmp_path / "widgets.git"),
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "memory_code_links_settle_seconds", 0)
    set_registry_repos([entry], frozenset())

    async def _no_refresh() -> None:
        return None

    monkeypatch.setattr(code_side, "refresh_repos", _no_refresh)
    yield {"start": start, "trunk": trunk, "mem": mem}
    set_registry_repos([], frozenset())


async def _remember(namespace: str, key: str, value: str, remote: str | None = REMOTE) -> str:
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    out = await handle_memory_set(
        MemorySetInput(
            org=ORG,
            namespace=namespace,
            agent="claude-code",
            memory_key=key,
            value=value,
            tags=[repo_tag(remote)] if remote else [],
        )
    )
    return str(out.memory_id)


async def _pass(start: Any) -> None:
    from server.memory.app import code_link_pass, code_links

    result = code_link_pass.PassResult()
    cursor = start
    while True:
        read = result.queued
        cursor = await code_links.link_queued(cursor, 10_000, result, refused=[])
        if result.queued - read < 10_000:
            break
    assert not result.errors, result.errors


async def _refs(namespace: str, memory_id: str) -> list[tuple[str, str, str]]:
    from server.memory.store import event_refs

    rows = await event_refs.refs_for_memories(ORG, [(namespace, memory_id)])
    return sorted((r["code_namespace"], r["ref"], r["cue"]) for r in rows)


async def test_the_worker_writes_a_memorys_refs_in_its_trunk(env) -> None:
    mid = await _remember(
        env["mem"], "auth-status", "Auth refactor in progress, waiting on PR #4127."
    )
    await _pass(env["start"])
    assert await _refs(env["mem"], mid) == [(env["trunk"], "4127", "waiting")]


async def test_a_repository_not_indexed_here_gets_tag_rows(env) -> None:
    from server.code.domain.index.remote import repo_tag

    text = "Blocked by #12 until the vendor ships."
    mid = await _remember(env["mem"], "vendor-status", text, remote=ELSEWHERE)
    await _pass(env["start"])
    assert await _refs(env["mem"], mid) == [(repo_tag(ELSEWHERE), "12", "until")]


async def test_a_memory_of_no_repository_any_more_loses_its_refs(env) -> None:
    """A rewrite drops the memory's `repo:` tag; it is in no code namespace and has no
    links, so only its refs bring its head to the leg, which tombstones them."""
    from server.core.ch import get_client

    text = "The migration waits on #12."
    mid = await _remember(env["mem"], "migration-status", text)
    await _pass(env["start"])
    assert await _refs(env["mem"], mid) == [(env["trunk"], "12", "waiting")]
    assert await _remember(env["mem"], "migration-status", text, remote=None) == mid
    await _pass(env["start"])
    assert await _refs(env["mem"], mid) == []
    rows = await get_client().query_all(
        "SELECT ref, tombstoned_at FROM loom.memory_event_refs FINAL "
        "WHERE org = {org:String} AND memory_id = {mid:UUID}",
        params={"org": ORG, "mid": mid},
    )
    assert [(r["ref"], r["tombstoned_at"] is not None) for r in rows] == [("12", True)]


async def test_a_procedure_has_no_refs(env) -> None:
    from server.code.domain.index.remote import repo_tag
    from server.memory.api.models_procedure import ProcedureAddInput
    from server.memory.app.procedure import handle_procedure_add

    out = await handle_procedure_add(
        ProcedureAddInput(
            org=ORG,
            namespace=env["mem"],
            agent="claude-code",
            name="auth refactor",
            situation="Auth refactor in progress, waiting on PR #12",
            steps=["rebase", "rerun the suite"],
            tags=[repo_tag(REMOTE)],
        )
    )
    control = await _remember(
        env["mem"], "auth-note", "Auth refactor in progress, waiting on PR #12"
    )
    await _pass(env["start"])
    assert await _refs(env["mem"], out.memory_id) == []
    assert await _refs(env["mem"], control) == [(env["trunk"], "12", "waiting")]
