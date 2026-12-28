"""The first index of a branch takes its vectors from the indexed sibling whose tree differs
from the branch head in the fewest files, and from the entry the branch was added from
whenever that cannot be told (`bootstrap.reuse_source`)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.code.app.index import bootstrap, gitrepo
from tests.unit.code_fixtures import repo_config

_TREES = {
    "code-branch": {"a": "1", "b": "2", "c": "3"},
    "code-far": {"a": "1", "b": "x", "c": "y"},
    "code-near": {"a": "1", "b": "2", "c": "z"},
    "code-near2": {"a": "1", "b": "2", "c": "w"},
    "code-from": {"a": "1", "b": "q", "c": "3", "d": "4"},
}


class _World:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tmp_path = tmp_path
        self.members: list[Any] = []
        self.heads: dict[str, str] = {}
        self.mirror_has = True
        self.git_error = False

        async def trees(cfg: Any, sha: str) -> dict[str, str]:
            return _TREES[cfg.namespace]

        async def has_commit(git_dir: str, sha: str) -> bool:
            if self.git_error:
                raise gitrepo.GitError("boom")
            return self.mirror_has

        monkeypatch.setattr(bootstrap, "_tree_in_scope", trees)
        monkeypatch.setattr(gitrepo, "has_commit", has_commit)
        monkeypatch.setattr(
            "server.code.domain.index.repos.repo_members", lambda org, repo: list(self.members)
        )

    def entry(self, ns: str, **kw: Any) -> Any:
        d = self.tmp_path / ns
        d.mkdir(exist_ok=True)
        kw.setdefault("git_dir", str(d))
        cfg = repo_config(org="o", namespace=ns, repo="Org/Repo", **kw)
        self.members.append(cfg)
        self.heads[ns] = "a" * 40
        return cfg

    def repo(self) -> AsyncMock:
        repo = AsyncMock()

        async def get_state(org: str, ns: str, key: str) -> str:
            return self.heads.get(ns, "") if key == "git_head" else ""

        repo.get_state.side_effect = get_state
        repo.get_states.return_value = {}  # no dependents queued
        # A round of C files reads their registration facts in one statement: none held.
        repo.live_registrations_for_paths.return_value = {}
        return repo


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(tmp_path, monkeypatch)


async def _source(world: _World, branch: Any) -> str:
    return await bootstrap.reuse_source(branch, world.repo(), "b" * 40, embedder=object())


async def test_the_nearest_sibling_wins_over_the_entry_the_branch_was_added_from(
    world: _World,
) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-from")
    world.entry("code-far")
    world.entry("code-near")
    assert await _source(world, branch) == "code-near"


async def test_a_tie_takes_the_entry_the_branch_was_added_from(world: _World) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    world.entry("code-near2")
    assert await _source(world, branch) == "code-from"


async def test_no_sibling_takes_the_entry_the_branch_was_added_from(world: _World) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    assert await _source(world, branch) == "code-from"


async def test_a_sibling_without_a_first_index_is_no_candidate(world: _World) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    world.heads["code-near"] = ""
    assert await _source(world, branch) == "code-from"


async def test_a_sibling_whose_mirror_is_not_on_this_worker_is_no_candidate(
    world: _World,
) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near", git_dir=str(world.tmp_path / "absent"))
    assert await _source(world, branch) == "code-from"


async def test_a_sibling_whose_commit_is_not_in_its_mirror_is_no_candidate(
    world: _World,
) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    world.mirror_has = False
    assert await _source(world, branch) == "code-from"


async def test_a_restricted_sibling_is_taken_only_by_a_restricted_branch(world: _World) -> None:
    open_branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near", classification="restricted")
    assert await _source(world, open_branch) == "code-from"
    world.members.clear()
    closed = world.entry("code-branch", embed_reuse_from="code-from", classification="restricted")
    world.entry("code-near", classification="restricted")
    assert await _source(world, closed) == "code-near"


async def test_a_git_error_takes_the_entry_the_branch_was_added_from(world: _World) -> None:
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    world.git_error = True
    assert await _source(world, branch) == "code-from"


class _Clock:
    """A monotonic clock the test advances; stands in for `time` in the module."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def slices(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> tuple[_World, _Clock, list[tuple[str, str]]]:
    """`index_slice` over three files of ten seconds each, one to a round, where each tree
    the choice of a source reads takes four seconds."""
    clock = _Clock()
    indexed: list[tuple[str, str]] = []

    async def slow_tree(cfg: Any, sha: str) -> dict[str, str]:
        clock.now += 4.0
        return _TREES[cfg.namespace]

    async def ingest_file(repo: Any, org: str, ns: str, **kw: Any) -> Any:
        indexed.append((kw["path"], kw["embed_reuse_from"]))
        clock.now += 10.0
        return SimpleNamespace(embedded=1, embed_stubs=0)

    monkeypatch.setattr(bootstrap, "time", clock)
    monkeypatch.setattr(bootstrap, "_tree_in_scope", slow_tree)
    monkeypatch.setattr(bootstrap.settings, "code_ingest_round_files", 1)
    monkeypatch.setattr(gitrepo, "ls_tree", AsyncMock(return_value=["a.c", "b.c", "c.c"]))
    monkeypatch.setattr(gitrepo, "show_file", AsyncMock(return_value=b"int x;"))
    monkeypatch.setattr(
        "server.code.app.index.denylist.load_denylist", AsyncMock(return_value=None)
    )
    monkeypatch.setattr("server.code.app.index.ingest.ingest_file", ingest_file)
    monkeypatch.setattr(bootstrap, "_repair_slice_bindings", AsyncMock())
    monkeypatch.setattr(bootstrap, "_note_embed_outcome", lambda *_: None)
    monkeypatch.setattr(bootstrap, "_finish", AsyncMock(return_value="ready"))
    monkeypatch.setattr(
        "server.embedding.embedder.get_embedder", lambda: SimpleNamespace(model_name="m")
    )
    monkeypatch.setattr(bootstrap, "bootstrap_embedder", object)
    return world, clock, indexed


async def _pass(world: _World, clock: _Clock, branch: Any, state: dict[str, str]) -> None:
    repo = world.repo()
    heads = repo.get_state.side_effect

    async def get_state(org: str, ns: str, key: str) -> str:
        return state.get(key, "") if ns == branch.namespace else await heads(org, ns, key)

    async def set_state(org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        state[key] = value

    repo.get_state.side_effect = get_state
    repo.set_state.side_effect = set_state
    await bootstrap.index_slice(branch, repo, "b" * 40, stop_after=clock.now + 15.0)


async def test_every_pass_indexes_files_however_long_the_siblings_take_to_compare(
    slices: tuple[_World, _Clock, list[tuple[str, str]]],
) -> None:
    world, clock, indexed = slices
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    for ns in ("code-from", "code-far", "code-near"):
        world.entry(ns)
    state: dict[str, str] = {}
    await _pass(world, clock, branch, state)
    assert state[bootstrap.CURSOR_KEY] == "2", "the first pass took too few files"
    await _pass(world, clock, branch, state)
    assert indexed == [(path, "code-from") for path in ("a.c", "b.c", "c.c")]


async def test_without_an_embedder_no_sibling_is_compared(
    slices: tuple[_World, _Clock, list[tuple[str, str]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    world, clock, indexed = slices
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    world.entry("code-near")
    trees = AsyncMock()
    monkeypatch.setattr(bootstrap, "_tree_in_scope", trees)
    monkeypatch.setattr(bootstrap, "bootstrap_embedder", lambda: None)
    state: dict[str, str] = {}
    await _pass(world, clock, branch, state)
    trees.assert_not_awaited()
    assert state[bootstrap.CURSOR_KEY] == "2" and indexed[0] == ("a.c", "code-from")


async def test_a_choice_within_its_share_of_the_pass_takes_the_nearest_sibling(
    slices: tuple[_World, _Clock, list[tuple[str, str]]],
) -> None:
    world, clock, _indexed = slices
    branch = world.entry("code-branch", embed_reuse_from="code-from")
    for ns in ("code-from", "code-near"):
        world.entry(ns)
    got = await bootstrap.reuse_source(
        branch, world.repo(), "b" * 40, embedder=object(), stop_after=clock.now + 100.0
    )
    assert got == "code-near"
