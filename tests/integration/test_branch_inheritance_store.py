"""A branch's `inherits_trunk_access` against the live store: a row written without a value
reads undecided, the refresher's decision lands only on a row still undecided, and a
writer that copies the row whole keeps the decided value. The path every process takes to
a config is read back each time (`registry_rows`, `row_to_config`). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import os
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def world(ch_client: Any) -> Any:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client

    await get_client().connect()
    yield CodeRepo(), unique_org("inherit"), os.urandom(4).hex()


async def _read(repo: Any, org: str, ns: str) -> Any:
    from server.code.app.index import repo_registry as reg

    row = next(r for r in await repo.registry_rows() if (r["org"], r["namespace"]) == (org, ns))
    return reg.row_to_config(row)


async def _add(org: str, ns: str, **kw: Any) -> None:
    from server.code.app.index import repo_registry as reg

    await reg.insert_entry(
        org=org,
        namespace=ns,
        repo="example/inherited",
        git_remote="https://example.com/example/inherited.git",
        branch="release/1.0",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="test",
        **kw,
    )


async def test_an_undecided_row_is_decided_once(world: Any) -> None:
    from server.code.domain import inheritance

    repo, org, tag = world
    ns = f"code-inherit-{tag}"
    await _add(org, ns)
    assert (await _read(repo, org, ns)).inherits_trunk_access is None
    assert await repo.decide_inheritance(org, ns, inheritance.YES)
    assert (await _read(repo, org, ns)).inherits_trunk_access is True
    # A second decision finds no undecided row and changes nothing.
    await repo.decide_inheritance(org, ns, inheritance.NO)
    assert (await _read(repo, org, ns)).inherits_trunk_access is True


async def test_a_branch_set_not_to_inherit_is_never_decided(world: Any) -> None:
    from server.code.domain import inheritance

    repo, org, tag = world
    ns = f"code-inherit-off-{tag}"
    await _add(org, ns, inherits_trunk_access=inheritance.NO)
    await repo.decide_inheritance(org, ns, inheritance.YES)
    assert (await _read(repo, org, ns)).inherits_trunk_access is False


async def test_a_whole_row_writer_keeps_the_decided_value(world: Any) -> None:
    from server.code.app.index import repo_registry as reg
    from server.code.domain import inheritance

    repo, org, tag = world
    ns = f"code-inherit-kept-{tag}"
    await _add(org, ns)
    await repo.decide_inheritance(org, ns, inheritance.NO)
    cfg = await _read(repo, org, ns)
    current = await repo.code_repo_row(org, ns)
    await reg.upsert_access(
        cfg,
        classification="standard",
        join_policy="approval",
        created_by="test",
        current=current,
    )
    kept = await _read(repo, org, ns)
    assert (kept.public, kept.inherits_trunk_access) == (False, False)
