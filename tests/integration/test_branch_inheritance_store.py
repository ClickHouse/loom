"""A branch's `inherits_trunk_access` against the live store: a row written without a value
reads undecided, the refresher's decision lands only on a row still undecided and says
whether it wrote, a writer that copies the row whole keeps the decided value, and a
maintainer's access change sets it only when it names one. The path every process takes to
a config is read back each time (`registry_rows`, `row_to_config`). Skips without
LOOM_CH_HOST."""

from __future__ import annotations

import os
import time
from datetime import timedelta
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


async def _decide(repo: Any, org: str, ns: str, value: int) -> bool:
    """The decision of the row as the refresher reads it first, under sequential reads."""
    from server.core.ch import sequential_reads

    with sequential_reads():
        row = await repo.code_repo_row(org, ns)
        return bool(await repo.decide_inheritance(row, value))


async def _stored(repo: Any, org: str, ns: str) -> dict[str, Any]:
    from server.core.ch import sequential_reads

    with sequential_reads():
        row: dict[str, Any] = await repo.code_repo_row(org, ns)
    return row


async def test_an_undecided_row_is_decided_once(world: Any) -> None:
    from server.code.domain import inheritance

    repo, org, tag = world
    ns = f"code-inherit-{tag}"
    await _add(org, ns)
    assert (await _read(repo, org, ns)).inherits_trunk_access is None
    before = await _stored(repo, org, ns)
    assert await _decide(repo, org, ns, inheritance.YES)
    after = await _stored(repo, org, ns)
    # Every other column is kept: `created_at` orders the branch against a trunk added
    # from the page, so a decision that reset it would cut the branch off that trunk, and
    # `updated_at` orders the row against its directory row for the registrar.
    rewritten = {"inherits_trunk_access", "version"}
    assert {k: v for k, v in after.items() if k not in rewritten} == {
        k: v for k, v in before.items() if k not in rewritten
    }
    assert after["inherits_trunk_access"] == inheritance.YES
    assert (await _read(repo, org, ns)).inherits_trunk_access is True
    # A second decision finds no undecided row and writes nothing.
    assert not await _decide(repo, org, ns, inheritance.NO)
    assert (await _read(repo, org, ns)).inherits_trunk_access is True


async def test_a_decision_keeps_the_time_of_a_row_written_an_hour_back(world: Any) -> None:
    """A decision that wrote its own time would move `updated_at` whatever second the
    case runs in."""
    from server.code.domain import inheritance
    from server.core import pg

    if pg.enabled():
        pytest.skip(
            "the head sets a written row's time itself; its decision is read back in "
            "tests/integration/test_code_repos_head_pg.py"
        )
    repo, org, tag = world
    ns = f"code-inherit-time-{tag}"
    await _add(org, ns)
    added = await _stored(repo, org, ns)
    await repo.insert_code_repo_row(
        {**added, "updated_at": added["updated_at"] - timedelta(hours=1), "version": time.time_ns()}
    )
    before = await _stored(repo, org, ns)
    assert before["updated_at"] == added["updated_at"] - timedelta(hours=1)
    assert await _decide(repo, org, ns, inheritance.YES)
    after = await _stored(repo, org, ns)
    assert after["inherits_trunk_access"] == inheritance.YES
    assert after["updated_at"] == before["updated_at"]


async def test_a_branch_set_not_to_inherit_is_never_decided(world: Any) -> None:
    from server.code.domain import inheritance

    repo, org, tag = world
    ns = f"code-inherit-off-{tag}"
    await _add(org, ns, inherits_trunk_access=inheritance.NO)
    assert not await _decide(repo, org, ns, inheritance.YES)
    assert (await _read(repo, org, ns)).inherits_trunk_access is False


async def test_a_whole_row_writer_keeps_the_decided_value(world: Any) -> None:
    from server.code.app.index import repo_registry as reg
    from server.code.domain import inheritance

    repo, org, tag = world
    ns = f"code-inherit-kept-{tag}"
    await _add(org, ns)
    assert await _decide(repo, org, ns, inheritance.NO)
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


async def test_an_access_change_sets_the_value_only_when_it_names_one(world: Any) -> None:
    """A maintainer's access change writes a new version of the whole row with its
    classification, join policy, author and, where it names one, the value; a later change
    that names no value keeps the stored one. Every other column is copied as it was."""
    from server.code.app.index import repo_registry as reg
    from server.code.domain import inheritance

    repo, org, tag = world
    ns = f"code-inherit-set-{tag}"
    await _add(org, ns, inherits_trunk_access=inheritance.YES)
    changes: tuple[dict[str, Any], ...] = (
        {
            "classification": "restricted",
            "join_policy": "closed",
            "created_by": "maintainer-a",
            "inherits_trunk_access": inheritance.NO,
        },
        {"classification": "standard", "join_policy": "approval", "created_by": "maintainer-b"},
    )
    for change in changes:
        before = await repo.code_repo_row(org, ns)
        await reg.upsert_access(await _read(repo, org, ns), current=before, **change)
        after = await repo.code_repo_row(org, ns)
        assert _unstamped(after) == {**_unstamped(before), **change}
        assert after["version"] > before["version"]
    kept = await _read(repo, org, ns)
    assert (kept.classification, kept.inherits_trunk_access) == ("standard", False)


def _unstamped(row: dict[str, Any]) -> dict[str, Any]:
    """A registry row without the stamps every new version sets."""
    return {k: v for k, v in row.items() if k not in ("updated_at", "version")}
