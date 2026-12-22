"""A repository added from the UI carries `exclude_generated`
and `scip_producer`; an empty producer is inferred from the tree's build
manifests, and each compiler-tier worker owns an entry only for its own."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.code.api.models_repos import CodeRepoAddInput
from server.code.app.index import producer_inference as pi
from server.code.app.index.repo_registry import row_to_config
from server.code.domain.index.compiler_tiers import TIERS, TierSpec
from tests.unit.claims_fake import memory_claims
from tests.unit.code_fixtures import repo_config


def test_manifests_name_their_producers() -> None:
    assert pi.infer_producers(["go.mod", "cmd/main.go"]) == ["go"]
    assert pi.infer_producers(["svc/go.mod", "svc/main.go"]) == ["go"]  # a monorepo: below the root
    assert pi.infer_producers(["package.json", "src/a.js", "jsconfig.json"]) == ["typescript"]
    assert pi.infer_producers(["CMakeLists.txt", "src/a.cpp"]) == ["clang"]
    # a vendored library's CMake file is not the repository's build
    assert pi.infer_producers(["contrib/zlib/CMakeLists.txt", "src/a.cpp"]) == []
    assert pi.infer_producers(["pyproject.toml", "pkg/a.py"]) == ["python"]
    assert pi.infer_producers(["pom.xml", "src/main/java/A.java"]) == ["jvm"]
    # a Gradle build's settings or build file, in Groovy or Kotlin
    for gradle in ("settings.gradle", "settings.gradle.kts", "build.gradle", "build.gradle.kts"):
        assert pi.infer_producers([gradle, "src/main/kotlin/A.kt"]) == ["jvm"]
    assert pi.infer_producers(["build.sbt", "src/main/scala/A.scala"]) == ["jvm"]
    # a platform monorepo names several tiers, in one stable order
    assert pi.infer_producers(["svc/go.mod", "ui/package.json", "pyproject.toml"]) == [
        "go",
        "typescript",
        "python",
    ]
    assert pi.infer_producers(["README.md", "docs/a.md"]) == []


def test_a_named_tier_runs_and_a_detected_one_runs_unless_excluded() -> None:
    named = _Entry(scip_producer="clang", scip_extra_producers=("typescript",))
    assert pi.selected_by(named, "clang", ["go"]) == "scip_producer"
    assert pi.selected_by(named, "typescript", []) == "scip_extra_producers"
    assert pi.selected_by(named, "go", ["go"]) == "tree"
    assert pi.selected_by(named, "python", ["go"]) == ""
    excluding = _Entry(scip_producer="clang", scip_excluded_producers=("python",))
    assert pi.selected_by(excluding, "python", ["python"]) == ""
    # naming a tier beats excluding it
    both = _Entry(scip_producer="python", scip_excluded_producers=("python",))
    assert pi.selected_by(both, "python", ["python"]) == "scip_producer"
    # an entry naming none defers to its tree
    assert pi.selected_by(_Entry(), "go", ["go", "typescript"]) == "tree"
    assert pi.selected_by(_Entry(), "clang", []) == ""


def test_the_status_names_the_rule_behind_each_tier() -> None:
    cfg = _Entry(
        scip_producer="python",
        scip_extra_producers=("typescript",),
        scip_excluded_producers=("clang",),
    )
    assert pi.tier_rules(cfg, ["go", "clang", "typescript", "python"]) == {
        "python": "scip_producer",
        "typescript": "scip_extra_producers",
        "go": "tree",
        "clang": "scip_excluded_producers",
    }
    assert pi.tier_rules(cfg, []) == {
        "python": "scip_producer",
        "typescript": "scip_extra_producers",
    }


@pytest.mark.parametrize("tier", TIERS, ids=lambda t: t.tool)
def test_a_tool_name_is_its_tier_as_the_primary_an_extra_and_an_excluded_producer(
    tier: TierSpec,
) -> None:
    other = "go" if tier.producer == "python" else "python"
    primary = _Entry(scip_producer=tier.tool)
    assert pi.tier_rules(primary, [tier.producer]) == {tier.producer: "scip_producer"}
    extra = _Entry(scip_producer=other, scip_extra_producers=(tier.tool,))
    assert pi.runnable_producers(extra, []) == (other, tier.producer)
    excluded = _Entry(scip_producer=other, scip_excluded_producers=(tier.tool,))
    assert pi.tier_rules(excluded, [tier.producer])[tier.producer] == pi.EXCLUDED
    assert pi.runnable_producers(excluded, [tier.producer]) == (other,)


@pytest.mark.asyncio
async def test_tree_producers_reads_root_markers_then_a_go_mod_below() -> None:
    repo = AsyncMock()
    repo.live_paths_present.return_value = {"package.json", "jsconfig.json"}
    repo.live_paths_named.return_value = ["services/go.mod"]
    assert await pi.tree_producers(repo, "o", "n") == ["go", "typescript"]
    repo.live_paths_present.assert_awaited_once()
    repo.live_paths_named.assert_awaited_once_with("o", "n", "go.mod", limit=1)
    # a root go.mod needs no second read
    repo2 = AsyncMock()
    repo2.live_paths_present.return_value = {"go.mod"}
    assert await pi.tree_producers(repo2, "o", "n") == ["go"]
    repo2.live_paths_named.assert_not_awaited()


# The state row an abandoned commit's cursor moves to (`pass_stream.ABANDONED_KEY`)
ABANDONED = "abandoned_slice"


@pytest.fixture(autouse=True)
def _claims(monkeypatch: pytest.MonkeyPatch) -> None:
    memory_claims(monkeypatch)


def _bare(row: str) -> str:
    """The cursors of `abandoned_slice` without the stamp each was added with."""
    return ";".join(c.partition("@")[0] for c in row.split(";"))


def _Entry(**kw: Any) -> Any:
    return repo_config(**{"org": "o", "namespace": "n", "scip_producer": "", **kw})


class _StateRepo:
    """The state rows and live file rows of one entry, read the ways the code plane does."""

    def __init__(self, state: dict[str, str], live: set[str] | None = None) -> None:
        self.state, self.live, self.reads = state, live or set(), 0

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.reads += 1
        return self.state.get(key, "")

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        self.reads += 1
        return {k: self.state[k] for k in keys if k in self.state}

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        self.reads += 1
        return {p for p in paths if p in self.live}

    async def live_paths_named(self, org: str, ns: str, name: str, *, limit: int) -> list[str]:
        return []


def _published_repo(*tiers: str) -> _StateRepo:
    """An entry whose head's published tree calls for `tiers`; its live rows hold no build file."""
    head = "b" * 40
    row = f"{head}:{pi.tree_scope(_Entry())}:{','.join(tiers)}"
    return _StateRepo({"git_head": head, pi.TREE_KEY: row})


class _HeadWatch(_StateRepo):
    """State rows whose every write is checked: once `git_head` names a commit, the tree row
    must hold that commit's entry. `unknown` lists the keys whose write left it without one."""

    def __init__(self, state: dict[str, str], cfg: Any) -> None:
        super().__init__(state)
        self.cfg = cfg
        self.unknown: list[str] = []

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.state[key] = value
        rows = {k: {"value": v} for k, v in self.state.items()}
        if self.state.get("git_head") and pi.published_tree(rows, self.cfg) is None:
            self.unknown.append(key)

    async def all_state(self, org: str, ns: str) -> dict[str, Any]:
        return {k: {"value": v} for k, v in self.state.items()}

    async def chunk_embed_coverage(self, org: str, ns: str) -> tuple[int, int]:
        return 0, 0


@pytest.mark.asyncio
async def test_worker_ownership_by_name_or_by_marker() -> None:
    repo = _published_repo("go")
    assert await pi.worker_owns(repo, _Entry(), "go") is True
    assert await pi.worker_owns(repo, _Entry(), "typescript") is False
    assert await pi.worker_owns(repo, _Entry(), "clang") is False

    # a named tier owns its entry without a tree read
    quiet = _StateRepo({})
    assert await pi.worker_owns(quiet, _Entry(scip_producer="clang"), "clang") is True
    assert quiet.reads == 0
    # a tier the tree calls for runs beside the named one
    assert await pi.worker_owns(repo, _Entry(scip_producer="clang"), "go") is True
    assert await pi.worker_owns(repo, _Entry(scip_producer="clang"), "typescript") is False


def test_the_tiers_an_entry_runs_follow_its_tree() -> None:
    cfg = _Entry(scip_producer="clang", scip_excluded_producers=("python",))
    assert pi.runnable_producers(cfg, ["go", "python"]) == ("clang", "go")
    assert pi.runnable_producers(cfg, []) == ("clang",)
    # the tree unknown: every tier the entry may run
    assert pi.runnable_producers(cfg) == ("clang", "go", "typescript", "jvm")


def test_the_published_tree_answers_only_for_the_head_and_scope_it_names() -> None:
    """A row with no entry for the head's commit (none published yet, a failed publish, or a
    head an older build moved) or only one under another scope (the entry's prefixes or
    exclusions changed) is unknown: a status or coverage answer then waits on every tier the
    entry may run."""
    a, b = "a" * 40, "b" * 40
    cfg = _Entry()
    scope = pi.tree_scope(cfg)

    def state(tree: str | None) -> dict[str, Any]:
        rows: dict[str, Any] = {"git_head": {"value": b}}
        if tree is not None:
            rows[pi.TREE_KEY] = {"value": tree}
        return rows

    assert pi.published_tree(state(f"{b}:{scope}:go,clang"), cfg) == ["go", "clang"]
    assert pi.published_tree(state(f"{b}:{scope}:"), cfg) == []
    assert pi.published_tree(state(f"{b}:{scope}:go,cobol"), cfg) == ["go"]
    assert pi.published_tree(state(f"{a}:{scope}:go"), cfg) is None
    assert pi.published_tree(state(f"{b}:{scope}:go"), _Entry(exclude=("tools/",))) is None
    assert pi.published_tree(state(f"{b}:go"), cfg) is None
    assert pi.published_tree(state(None), cfg) is None
    assert pi.published_tree({pi.TREE_KEY: {"value": f":{scope}:go"}}, cfg) is None
    assert pi.published_tree(state(f"{a}:{scope}:go;{b}:{scope}:clang"), cfg) == ["clang"]
    assert pi.published_tree(state(f"{b}:{scope}:clang;{a}:{scope}:go"), cfg) == ["clang"]
    assert pi.published_tree(state(f"{a}:{scope}:go;{b}:other:clang"), cfg) is None


@pytest.mark.asyncio
async def test_the_commit_walk_publishes_each_tree_before_its_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cursor names each commit before its first file row. Once the commit's rows land,
    its tree is published, then `git_head` names it and the cursor clears. The row keeps the
    entry of the head the commit replaced."""
    import server.workers.cost_event as cost_event
    from server.code.app.index import pass_stream
    from server.code.app.index.pass_budget import CodeIngestResult

    cfg = _Entry(scip_producer="clang")
    b, c, d = "b" * 40, "c" * 40, "d" * 40
    trees = {c: ["clang"], d: ["typescript", "clang"]}
    events: list[tuple[str, str]] = []

    class Index:
        def __init__(self) -> None:
            self.state = {"git_head": b}

        async def get_state(self, org: str, ns: str, key: str) -> str:
            return self.state.get(key, "")

        async def set_state(
            self, org: str, ns: str, key: str, value: str, detail: str = ""
        ) -> None:
            self.state[key] = value
            events.append((key, value))

    async def ingest_commit(*args: Any, **kw: Any) -> None:
        events.append(("rows", args[5]))

    async def commit_producers(cfg: Any, sha: str) -> list[str]:
        return trees[sha]

    async def changed(cfg: Any, base: str, sha: str) -> bool:
        return True

    monkeypatch.setattr(pass_stream, "_ingest_commit", ingest_commit)
    monkeypatch.setattr(pi, "commit_producers", commit_producers)
    monkeypatch.setattr(pi, "_tree_inputs_changed", changed)
    monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", lambda **kw: None)
    stream = pass_stream.CommitStream(cfg, Index(), d, b, [c, d], CodeIngestResult())
    stream._ctx = {}
    assert await stream.step() is True and await stream.step() is True
    slice_key, scope = pass_stream.SLICE_KEY, pi.tree_scope(cfg)
    assert events == [
        (slice_key, f"{b}..{c}:0"),
        ("rows", c),
        (pi.TREE_KEY, f"{c}:{scope}:clang"),
        ("git_head", c),
        (slice_key, ""),
        (slice_key, f"{c}..{d}:0"),
        ("rows", d),
        (pi.TREE_KEY, f"{d}:{scope}:typescript,clang;{c}:{scope}:clang"),
        ("git_head", d),
        (slice_key, ""),
    ]


@pytest.mark.asyncio
async def test_no_reader_sees_a_head_the_commit_walk_moved_without_its_tree(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each commit's tree is published before `git_head` names it, and the row keeps the
    entry of the head it replaces, so a reader between the two writes finds the tree of the
    head it reads. b touches no build file and carries a's tiers over; c adds package.json."""
    import server.workers.cost_event as cost_event
    from server.code.app.index import pass_stream
    from server.code.app.index.pass_budget import CodeIngestResult

    async def ingest_commit(*args: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(pass_stream, "_ingest_commit", ingest_commit)
    monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", lambda **kw: None)
    a = _commit(tmp_path, {"go.mod": "module t\n"})
    b = _commit(tmp_path, {"main.go": "package main\n"})
    c = _commit(tmp_path, {"package.json": "{}\n"})
    cfg = _Entry(git_dir=str(tmp_path / ".git"), path_prefixes=("",))
    scope = pi.tree_scope(cfg)
    repo = _HeadWatch({"git_head": a, pi.TREE_KEY: f"{a}:{scope}:go"}, cfg)
    stream = pass_stream.CommitStream(cfg, repo, c, a, [b, c], CodeIngestResult())
    stream._ctx = {}
    assert await stream.step() is True and await stream.step() is True
    assert repo.state["git_head"] == c and repo.unknown == []
    assert repo.state[pi.TREE_KEY] == f"{c}:{scope}:go,typescript;{b}:{scope}:go"
    assert await pi.worker_owns(repo, cfg, "typescript") is True
    assert await pi.worker_owns(repo, cfg, "clang") is False


@pytest.mark.asyncio
async def test_a_commit_that_replaces_an_abandoned_cursor_keeps_it_for_the_settle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A watermark reset abandoned a sliced commit and its cursor stayed. The next commit
    replaces the cursor with its own and lands, and the replaced cursor waits for the
    settle in `abandoned_slice` instead of being lost: its five durable files may hold
    rows the head does not."""
    import server.workers.cost_event as cost_event
    from server.code.app.index import pass_stream
    from server.code.app.index.pass_budget import CodeIngestResult

    b, c = "b" * 40, "c" * 40
    state = {"git_head": b, pass_stream.SLICE_KEY: f"{'e' * 40}..{'f' * 40}:5"}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.set_state.side_effect = lambda org, ns, key, value, detail="": state.__setitem__(
        key, value
    )

    async def ingest_commit(*args: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(pass_stream, "_ingest_commit", ingest_commit)
    monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", lambda **kw: None)
    cfg = _Entry(git_dir="/nonexistent/mirror.git")  # the tree is not published; no matter
    stream = pass_stream.CommitStream(cfg, repo, c, b, [c], CodeIngestResult())
    stream._ctx = {}
    assert await stream.step() is True
    assert state["git_head"] == c and state[pass_stream.SLICE_KEY] == ""
    assert _bare(state.get(ABANDONED, "")) == f"{'e' * 40}..{'f' * 40}:5"


@pytest.mark.asyncio
async def test_a_pass_with_nothing_to_ingest_clears_the_landed_cursor_and_keeps_an_abandoned_one(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pass stopped after `git_head` named the commit and before it cleared the cursor.
    The next pass has nothing to ingest and clears it, so prose discovery does not wait for
    another commit. A cursor that names a commit the branch dropped after five durable
    files is cleared too, and moves to `abandoned_slice` for the settle."""
    from server.code.app.index import bootstrap, gitrepo, ingest_pass, pass_stream, registry
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.store import index as store_index

    b, c, d = "b" * 40, "c" * 40, "d" * 40
    state = {"git_head": c, pass_stream.SLICE_KEY: f"{b}..{c}:5"}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.get_states.side_effect = lambda org, ns, keys: {k: state.get(k, "") for k in keys}
    repo.set_state.side_effect = lambda org, ns, key, value, detail="": state.__setitem__(
        key, value
    )
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(registry, "ensure_registered", AsyncMock(return_value=False))
    monkeypatch.setattr(bootstrap, "restrict_if_restricted", AsyncMock())
    monkeypatch.setattr(ingest_pass, "fetch_entry", AsyncMock(return_value=True))
    monkeypatch.setattr(ingest_pass.tier_lags, "publish", AsyncMock())
    monkeypatch.setattr(ingest_pass, "_publish_clone_head", AsyncMock())
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=c))
    monkeypatch.setattr(pi, "publish_tree", AsyncMock())
    cfg = _Entry(git_dir=str(tmp_path))
    await ingest_pass._run_repo(cfg, CodeIngestResult())
    assert state[pass_stream.SLICE_KEY] == "" and state.get(ABANDONED, "") == ""
    state[pass_stream.SLICE_KEY] = f"{c}..{d}:5"
    await ingest_pass._run_repo(cfg, CodeIngestResult())
    assert state[pass_stream.SLICE_KEY] == ""
    assert _bare(state.get(ABANDONED, "")) == f"{c}..{d}:5"


@pytest.mark.asyncio
@pytest.mark.parametrize("rewound", [True, False], ids=["rewound", "reset"])
async def test_a_commit_that_failed_before_its_first_round_and_left_the_branch_leaves_its_cursor_to_the_settle(
    rewound: bool, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Index a, start b, and b fails before its first round, which leaves `a..b:0`. The branch
    then rewinds to a, or moves to c off a's line (a watermark reset). No commit is in flight,
    so the next pass clears the cursor. A `:0` cursor does not prove no row was written (a
    round writes rows before its count is saved), so it moves to `abandoned_slice` for the
    settle."""
    import server.workers.cost_event as cost_event
    from server.code.app.index import bootstrap, gitrepo, ingest_pass, pass_stream, registry
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.store import index as store_index

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    state = {"git_head": a}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.get_states.side_effect = lambda org, ns, keys: {k: state.get(k, "") for k in keys}
    repo.set_state.side_effect = lambda org, ns, key, value, detail="": state.__setitem__(
        key, value
    )

    async def fails(*args: Any, **kw: Any) -> None:
        raise RuntimeError("embedder down")

    monkeypatch.setattr(pass_stream, "_ingest_commit", fails)
    monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", lambda **kw: None)
    cfg = _Entry(git_dir=str(tmp_path))
    stream = pass_stream.CommitStream(cfg, repo, b, a, [b], CodeIngestResult())
    stream._ctx = {}
    assert await stream.step() is False
    assert state[pass_stream.SLICE_KEY] == f"{a}..{b}:0"

    head = a if rewound else c
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(registry, "ensure_registered", AsyncMock(return_value=False))
    monkeypatch.setattr(bootstrap, "restrict_if_restricted", AsyncMock())
    monkeypatch.setattr(ingest_pass, "fetch_entry", AsyncMock(return_value=True))
    monkeypatch.setattr(ingest_pass.tier_lags, "publish", AsyncMock())
    monkeypatch.setattr(ingest_pass, "_publish_clone_head", AsyncMock())
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=head))
    monkeypatch.setattr(gitrepo, "commits_between", AsyncMock(return_value=[]))
    monkeypatch.setattr(pi, "publish_tree", AsyncMock())
    await ingest_pass._run_repo(cfg, CodeIngestResult())
    assert state["git_head"] == head
    assert state[pass_stream.SLICE_KEY] == ""
    assert _bare(state.get(ABANDONED, "")) == f"{a}..{b}:0"


async def _rewound_entry(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, cursor: str = ""
) -> tuple[Any, Any, dict[str, str], str, str]:
    """a holds x.py; b changes x.py and adds new.py, and the pass made one of b's files
    durable (`a..b:1`, or `cursor`). The branch then rewinds to a, b staying an object in
    the mirror, and the next pass runs with nothing to ingest."""
    from server.code.app.index import bootstrap, gitrepo, ingest_pass, pass_stream, registry
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.store import index as store_index

    a = _commit(tmp_path, {"x.py": "x = 1\n"})
    b = _commit(tmp_path, {"x.py": "x = 2\n", "new.py": "n = 1\n"})
    _rewind(tmp_path, a)
    state = {"git_head": a, pass_stream.SLICE_KEY: cursor or f"{a}..{b}:1"}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.get_states.side_effect = lambda org, ns, keys: {k: state.get(k, "") for k in keys}
    repo.set_state.side_effect = lambda org, ns, key, value, detail="": state.__setitem__(
        key, value
    )
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(registry, "ensure_registered", AsyncMock(return_value=False))
    monkeypatch.setattr(bootstrap, "restrict_if_restricted", AsyncMock())
    monkeypatch.setattr(ingest_pass, "fetch_entry", AsyncMock(return_value=True))
    monkeypatch.setattr(ingest_pass.tier_lags, "publish", AsyncMock())
    monkeypatch.setattr(ingest_pass, "_publish_clone_head", AsyncMock())
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=a))
    monkeypatch.setattr(pi, "publish_tree", AsyncMock())
    cfg = _Entry(git_dir=str(tmp_path / ".git"))
    await ingest_pass._run_repo(cfg, CodeIngestResult())
    return cfg, repo, state, a, b


def _rewind(work: Any, sha: str) -> None:
    """The branch moves back to `sha`; the commits past it stay objects of the repository."""
    import subprocess

    subprocess.run(["git", "reset", "-q", "--hard", sha], cwd=work, check=True)


def _blob(work: Any, rev: str) -> str:
    import subprocess

    run = subprocess.run(["git", "rev-parse", rev], cwd=work, check=True, capture_output=True)
    return run.stdout.decode().strip()


@pytest.mark.asyncio
async def test_a_rewind_after_a_flushed_round_keeps_the_index_unsettled(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """b's first round made x.py durable and the branch rewound to a, the watermark. The
    pass clears the cursor, which names no commit in flight, and keeps it in
    `abandoned_slice`: b's rows of x.py are still live, so the index is not settled at a."""
    from server.code.app.index import pass_stream

    _, _, state, a, b = await _rewound_entry(tmp_path, monkeypatch)
    assert state[pass_stream.SLICE_KEY] == ""
    assert _bare(state.get(ABANDONED, "")) == f"{a}..{b}:1"


def _manifest(live: dict[str, str]) -> Any:
    async def file_manifest(
        org: str, ns: str, *, paths: list[str] | None = None, deleted: bool = False, **_: Any
    ) -> dict[str, tuple[str, str]]:
        rows = {} if deleted else live
        return {p: (blob, "") for p, blob in rows.items() if paths is None or p in paths}

    return file_manifest


def _has_rows(repo: AsyncMock, *paths: str) -> None:
    repo.file_identities.return_value = [(p, "", "") for p in paths]
    repo.paths_without_file_row.return_value = set()


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True], ids=["healed", "cut"])
async def test_the_settle_reads_a_changed_path_again_and_tombstones_one_the_head_lacks(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, partial: bool
) -> None:
    """After the rewind, the index holds b's x.py and b's new.py live. The settle reads x.py
    again at a whatever its file row says, tombstones new.py, which a lacks, and clears the
    row. A heal the budget cut leaves the row for the next pass. The row is read as this pass wrote it (the pass may
    have just moved a cursor there), never from a replica behind that write. The dependents
    of the paths it writes are owed first, as every reconcile writer does."""
    import contextlib

    from server.code.app.index import dependents, ingest_pass, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.core import ch
    from server.settings import settings

    cfg, repo, state, a, b = await _rewound_entry(tmp_path, monkeypatch)
    own = {"reads": False}

    @contextlib.contextmanager
    def own_write_reads() -> Any:
        own["reads"] = True
        try:
            yield
        finally:
            own["reads"] = False

    def get_states(org: str, ns: str, keys: list[str]) -> dict[str, str]:
        assert ABANDONED not in keys or own["reads"], "abandoned_slice read off a replica"
        return {k: state.get(k, "") for k in keys}

    monkeypatch.setattr(ch, "own_write_reads", own_write_reads)
    repo.get_states.side_effect = get_states
    live = {"x.py": _blob(tmp_path, f"{b}:x.py"), "new.py": _blob(tmp_path, f"{b}:new.py")}
    repo.file_manifest.side_effect = _manifest(live)
    _has_rows(repo, *live)
    writes: list[str] = []

    async def symbol_keys(repo: Any, org: str, ns: str, paths: list[str]) -> dict[str, Any]:
        writes.append(f"owe {','.join(paths)}")
        return {p: [] for p in paths}

    async def healed(*args: Any, **kw: Any) -> Any:
        writes.append("heal")
        return reconcile.HealResult(files=1, attempted=1, partial=partial)

    heal = AsyncMock(side_effect=healed)
    gone = AsyncMock(
        side_effect=lambda repo, cfg, head, paths, **_: [SimpleNamespace(path=p) for p in paths]
    )
    repo.all_state.return_value = {}  # nothing owed yet
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(reconcile, "symbol_keys", symbol_keys)
    monkeypatch.setattr(dependents, "owe", AsyncMock())
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(ingest_pass, "_tombstone_gone", gone)
    result = CodeIngestResult()
    await ingest_pass._settle_abandoned(repo, cfg, a, result)
    assert result.errors == []
    # the dependents of every path it writes are owed before the first write
    assert writes == ["owe x.py,new.py", "heal"]
    assert heal.await_args.args[2:4] == (a, ["x.py"])
    if partial:
        assert _bare(state[ABANDONED]) == f"{a}..{b}:1" and gone.await_count == 0
    else:
        assert gone.await_args.args[2:4] == (a, ["new.py"])
        assert state[ABANDONED] == ""


@pytest.mark.asyncio
async def test_the_settle_reads_the_paths_of_every_abandoned_commit(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two commits left the branch, b and then c, each off a. The settle reads again the
    paths of both diffs: x.py, at the blob c left, and the files only they added."""
    from server.code.app.index import dependents, ingest_pass, pass_stream, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult

    cfg, repo, state, a, b = await _rewound_entry(tmp_path, monkeypatch)
    c = _commit(tmp_path, {"x.py": "x = 3\n", "other.py": "o = 1\n"})
    _rewind(tmp_path, a)
    state[pass_stream.SLICE_KEY] = f"{a}..{c}:2"
    await ingest_pass._run_repo(cfg, CodeIngestResult())
    assert _bare(state[ABANDONED]) == f"{a}..{c}:2;{a}..{b}:1"
    live = {
        "new.py": _blob(tmp_path, f"{b}:new.py"),
        "other.py": _blob(tmp_path, f"{c}:other.py"),
        "x.py": _blob(tmp_path, f"{c}:x.py"),
    }
    repo.file_manifest.side_effect = _manifest(live)
    _has_rows(repo, *live)
    repo.all_state.return_value = {}  # nothing owed yet
    heal = AsyncMock(return_value=reconcile.HealResult(files=1, attempted=1))
    gone = AsyncMock(
        side_effect=lambda repo, cfg, head, paths, **_: [SimpleNamespace(path=p) for p in paths]
    )
    monkeypatch.setattr(reconcile, "symbol_keys", AsyncMock(return_value={}))
    monkeypatch.setattr(dependents, "owe", AsyncMock())
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(ingest_pass, "_tombstone_gone", gone)
    await ingest_pass._settle_abandoned(repo, cfg, a, CodeIngestResult())
    assert heal.await_args.args[3] == ["x.py"]
    assert gone.await_args.args[3] == ["new.py", "other.py"]
    assert state[ABANDONED] == ""


async def _settle_while_the_row_changes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, cursor: str
) -> tuple[str, str, str]:
    """The settle of `a..b:1`, during whose heal `cursor` (`a` and `b` filled in) leaves
    the branch. Returns the row after it, `a` and `b`."""
    from server.code.app.index import dependents, ingest_pass, pass_stream, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult

    cfg, repo, state, a, b = await _rewound_entry(tmp_path, monkeypatch)
    repo.file_manifest.side_effect = _manifest({"x.py": _blob(tmp_path, f"{b}:x.py")})
    repo.all_state.return_value = {}  # nothing owed yet

    async def heal(*_a: Any, **_k: Any) -> Any:
        state[pass_stream.SLICE_KEY] = cursor.format(a=a, b=b)
        await pass_stream.settle_slice(repo, "o", "n", a)
        return reconcile.HealResult(files=1, attempted=1)

    async def gone(_repo: Any, _cfg: Any, _head: str, paths: list[str], **_: Any) -> list[Any]:
        return [SimpleNamespace(path=p) for p in paths]

    monkeypatch.setattr(reconcile, "symbol_keys", AsyncMock(return_value={}))
    monkeypatch.setattr(dependents, "owe", AsyncMock())
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(ingest_pass, "_tombstone_gone", gone)
    result = CodeIngestResult()
    await ingest_pass._settle_abandoned(repo, cfg, a, result)
    assert result.errors == []
    return state[ABANDONED], a, b


@pytest.mark.asyncio
async def test_a_cursor_added_while_the_settle_reads_stays(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another commit leaves the branch while the settle heals. The settle takes out the
    cursor it read and leaves the one added since."""
    other = "c" * 40
    row, a, _ = await _settle_while_the_row_changes(tmp_path, monkeypatch, f"{{a}}..{other}:2")
    assert _bare(row) == f"{a}..{other}:2"


@pytest.mark.asyncio
async def test_a_commit_that_leaves_again_at_the_same_count_stays(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit being settled comes back and leaves again at the same count while the
    settle heals. Its new cursor has another text, so it is not the one the settle read."""
    row, a, b = await _settle_while_the_row_changes(tmp_path, monkeypatch, "{a}..{b}:1")
    assert [c.startswith(f"{a}..{b}:1") for c in row.split(";")] == [True]


@pytest.mark.asyncio
async def test_two_writers_of_the_row_lose_no_cursor() -> None:
    """A settler's clear and the pass's add rewrite the row at once. The first read of the
    row lets the other writer run as far as it can, and neither write undoes the other."""
    from server.cli import code_backfill
    from server.code.app.index import pass_stream

    head, old, new = "a" * 40, f"{'a' * 40}..{'b' * 40}:1", f"{'a' * 40}..{'c' * 40}:2"

    class Slow(_StateRepo):
        paused = False

        async def get_state(self, org: str, ns: str, key: str) -> str:
            value = self.state.get(key, "")
            if key == ABANDONED and not self.paused:
                self.paused = True
                for _ in range(50):
                    await asyncio.sleep(0)
            return value

        async def set_state(self, org: str, ns: str, key: str, value: str, **_: Any) -> None:
            self.state[key] = value

    repo = Slow({ABANDONED: old, pass_stream.SLICE_KEY: new})
    run: Any = SimpleNamespace(repo=repo, org="o", ns="n", abandoned=old, head=head)
    await asyncio.gather(
        code_backfill._clear_abandoned(run, ""),
        pass_stream.settle_slice(repo, "o", "n", head),
    )
    assert _bare(repo.state[ABANDONED]) == new


@pytest.mark.asyncio
async def test_an_abandoned_commit_the_mirror_lacks_waits_for_a_full_backfill(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row names a commit this mirror never held (a fresh clone after a force-push).
    Its paths cannot be listed, so the row stays and the pass names the fix."""
    from server.code.app.index import ingest_pass, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult

    lost = f"{'1' * 40}..{'9' * 40}:3"
    cfg, repo, state, a, _ = await _rewound_entry(tmp_path, monkeypatch, cursor=lost)
    assert _bare(state[ABANDONED]) == lost
    repo.file_manifest.side_effect = _manifest({})
    heal = AsyncMock()
    monkeypatch.setattr(reconcile, "heal", heal)
    result = CodeIngestResult()
    await ingest_pass._settle_abandoned(repo, cfg, a, result)
    assert _bare(state[ABANDONED]) == lost and heal.await_count == 0
    assert "loom code backfill" in result.note


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failing", "how"),
    [(".loomignore", "timeout"), (".gitattributes", "timeout"), (".loomignore", "missing")],
    ids=["ignore-file-timed-out", "gitattributes-timed-out", "ignore-blob-missing"],
)
async def test_the_settle_keeps_the_row_until_it_reads_the_head_s_ignore_files(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, failing: str, how: str
) -> None:
    """b stopped ignoring gen.py and wrote it before the branch rewound to a, whose ignore
    file refuses it. Read as empty, an ignore file whose read timed out or whose blob the
    mirror lacks would put gen.py in scope: the settle would read it again in place of
    retiring it, and clear the row. The row stays, and the next pass retires gen.py."""
    from server.code.app.index import dependents, gitrepo, ingest_pass, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.domain.git_blob import blob_sha

    files = {
        "x.py": "x = 1\n",
        "gen.py": "g = 1\n",
        ".loomignore": "gen.py\n",
        ".gitattributes": "*.snap linguist-generated\n",
    }
    a = _commit(tmp_path, dict(files))
    b = _commit(tmp_path, {"x.py": "x = 2\n", "gen.py": "g = 2\n", ".loomignore": "\n"})
    _rewind(tmp_path, a)
    cursor = f"{a}..{b}:1"
    state = {"git_head": a, ABANDONED: cursor}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.get_states.side_effect = lambda org, ns, keys: {k: state.get(k, "") for k in keys}
    repo.set_state.side_effect = lambda org, ns, key, value, detail="": state.__setitem__(
        key, value
    )
    repo.file_manifest.side_effect = _manifest(
        {p: _blob(tmp_path, f"{b}:{p}") for p in ("x.py", "gen.py")}
    )
    _has_rows(repo, "x.py", "gen.py")
    repo.all_state.return_value = {}  # nothing owed yet
    heal = AsyncMock(return_value=reconcile.HealResult(files=1, attempted=1))
    gone = AsyncMock(
        side_effect=lambda repo, cfg, head, paths, **_: [SimpleNamespace(path=p) for p in paths]
    )
    monkeypatch.setattr(reconcile, "symbol_keys", AsyncMock(return_value={}))
    monkeypatch.setattr(dependents, "owe", AsyncMock())
    monkeypatch.setattr(reconcile, "heal", heal)
    monkeypatch.setattr(ingest_pass, "_tombstone_gone", gone)
    obj = tmp_path / ".git" / "objects" / "unused"
    kept = b""
    if how == "timeout":
        show_file = gitrepo.show_file
        fail_once = [failing]

        async def flaky(git_dir: str, sha: str, path: str, max_bytes: int = 0) -> bytes | None:
            if path in fail_once:
                fail_once.remove(path)
                raise gitrepo.GitTimedOut(f"git cat-file {path} timed out")
            return await show_file(git_dir, sha, path, max_bytes=max_bytes)

        monkeypatch.setattr(gitrepo, "show_file", flaky)
    else:
        oid = blob_sha(files[failing].encode())
        obj = tmp_path / ".git" / "objects" / oid[:2] / oid[2:]
        kept = obj.read_bytes()
        obj.unlink()
    cfg = _Entry(git_dir=str(tmp_path / ".git"))
    result = CodeIngestResult()
    await ingest_pass._settle_abandoned(repo, cfg, a, result)
    assert state[ABANDONED] == cursor
    assert heal.await_count == 0 and gone.await_count == 0
    assert len(result.errors) == 1 and ": settle: " in result.errors[0]
    if kept:
        obj.write_bytes(kept)
    await ingest_pass._settle_abandoned(repo, cfg, a, CodeIngestResult())
    assert heal.await_args.args[3] == [".loomignore", "x.py"]
    assert gone.await_args.args[3] == ["gen.py"]
    assert state[ABANDONED] == ""


@pytest.mark.asyncio
async def test_the_settle_keeps_the_row_until_the_mirror_reads_the_blob_at_the_head(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the rewind b's x.py is live, and the mirror has no blob for a's x.py though a's
    tree lists it. The heal reads nothing and fails no file, so the row stays with a note.
    Once the blob is back the next pass reads x.py again and clears the row."""
    from server.code.app.index import dependents, ingest, ingest_pass, reconcile
    from server.code.app.index.ingest_stats import FileIngestStats
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.domain.git_blob import blob_sha
    from server.settings import settings

    cfg, repo, state, a, b = await _rewound_entry(tmp_path, monkeypatch)
    repo.file_manifest.side_effect = _manifest({"x.py": _blob(tmp_path, f"{b}:x.py")})
    repo.all_state.return_value = {}  # nothing owed yet
    read: list[str] = []

    async def ingest_file(*_a: Any, path: str, **_k: Any) -> FileIngestStats:
        read.append(path)
        return FileIngestStats(path=path)

    monkeypatch.setattr(settings, "code_ingest_round_files", 0)
    monkeypatch.setattr(reconcile, "symbol_keys", AsyncMock(return_value={}))
    monkeypatch.setattr(dependents, "owe", AsyncMock())
    monkeypatch.setattr(ingest, "ingest_file", ingest_file)
    oid = blob_sha(b"x = 1\n")
    obj = tmp_path / ".git" / "objects" / oid[:2] / oid[2:]
    kept = obj.read_bytes()
    obj.unlink()
    result = CodeIngestResult()
    await ingest_pass._settle_abandoned(repo, cfg, a, result)
    assert _bare(state[ABANDONED]) == f"{a}..{b}:1"
    assert read == [] and result.errors == []
    assert "no blob in the mirror" in result.note
    obj.write_bytes(kept)
    await ingest_pass._settle_abandoned(repo, cfg, a, CodeIngestResult())
    assert read == ["x.py"]
    assert state[ABANDONED] == ""


@pytest.mark.asyncio
async def test_the_settle_sees_the_abandoned_commit_s_rows_past_a_lagging_replica(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """b changed x.py, deleted y.py and added new.py before the branch rewound to a. A
    replica behind b still answers with a's rows, which are the head's, so an ordinary read
    finds nothing wrong. Both manifests, the heal and the tombstones read sequentially."""
    from server.code.app.index import dependents, ingest_pass, reconcile
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.core.ch import sequential_reads_active

    a = _commit(tmp_path, {"x.py": "x = 1\n", "y.py": "y = 1\n"})
    b = _commit(tmp_path, {"x.py": "x = 2\n", "y.py": None, "new.py": "n = 1\n"})
    _rewind(tmp_path, a)
    state = {"git_head": a, ABANDONED: f"{a}..{b}:3"}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.get_states.side_effect = lambda org, ns, keys: {k: state.get(k, "") for k in keys}
    repo.set_state.side_effect = lambda org, ns, key, value, detail="": state.__setitem__(
        key, value
    )
    repo.all_state.return_value = {}  # nothing owed yet
    y = (_blob(tmp_path, f"{a}:y.py"), "")
    behind = {"x.py": (_blob(tmp_path, f"{a}:x.py"), ""), "y.py": y}
    live = {p: (_blob(tmp_path, f"{b}:{p}"), "") for p in ("x.py", "new.py")}

    async def file_manifest(*_a: Any, deleted: bool = False, **_k: Any) -> dict[str, Any]:
        if not sequential_reads_active():
            return {} if deleted else behind
        return {"y.py": y} if deleted else live

    async def file_identities(*_a: Any) -> list[tuple[str, str, str]]:
        return [(p, "", "") for p in (live if sequential_reads_active() else behind)]

    fresh: list[bool] = []

    async def heal(*_a: Any, **_k: Any) -> Any:
        fresh.append(sequential_reads_active())
        return reconcile.HealResult(files=2, attempted=2)

    async def retire(_repo: Any, _cfg: Any, _head: str, paths: list[str], **_: Any) -> list[Any]:
        fresh.append(sequential_reads_active())
        return [SimpleNamespace(path=p) for p in paths]

    healed, gone = AsyncMock(side_effect=heal), AsyncMock(side_effect=retire)
    repo.file_manifest.side_effect = file_manifest
    repo.file_identities.side_effect = file_identities
    repo.paths_without_file_row.return_value = set()
    monkeypatch.setattr(reconcile, "symbol_keys", AsyncMock(return_value={}))
    monkeypatch.setattr(dependents, "owe", AsyncMock())
    monkeypatch.setattr(reconcile, "heal", healed)
    monkeypatch.setattr(ingest_pass, "_tombstone_gone", gone)
    cfg = _Entry(git_dir=str(tmp_path / ".git"))
    await ingest_pass._settle_abandoned(repo, cfg, a, CodeIngestResult())
    assert [c.args[3] for c in healed.await_args_list] == [["x.py", "y.py"]]
    assert [c.args[3] for c in gone.await_args_list] == [["new.py"]]
    assert fresh == [True, True]
    assert state[ABANDONED] == ""


@pytest.mark.asyncio
async def test_a_tree_that_cannot_be_read_is_not_published() -> None:
    """The mirror cannot list the commit. It has landed, so the pass goes on; the row keeps
    naming the older commit, which reads as unknown."""
    repo = AsyncMock()
    repo.get_state.return_value = ""
    cfg = _Entry(scip_producer="clang", git_dir="/nonexistent/mirror.git")
    await pi.publish_tree(repo, cfg, "b" * 40)
    repo.set_state.assert_not_awaited()


def _commit(work: Any, files: dict[str, str | None]) -> str:
    """Write (or with None remove) `files` in the work tree, commit, return the sha."""
    import subprocess

    def git(*args: str) -> str:
        env = {
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(work),
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
        }
        run = subprocess.run(["git", *args], cwd=work, check=True, capture_output=True, env=env)
        return run.stdout.decode().strip()

    if not (work / ".git").exists():
        git("init", "-q", "-b", "main")
    for path, text in files.items():
        target = work / path
        if text is None:
            git("rm", "-q", path)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        git("add", path)
    git("commit", "-q", "-m", "c")
    return git("rev-parse", "HEAD")


@pytest.mark.asyncio
async def test_the_published_tree_is_read_from_the_commit_not_the_live_rows(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The index has reached none of these files (a path past the ingest cap, one a heal
    brings back later), and the tiers still come from each commit's own tree: under the
    entry's prefixes, less what its ignore file refuses at that commit. A diff that touches
    no build or ignore file carries the tiers over without listing the tree."""
    from server.code.app.index import gitrepo

    a = _commit(tmp_path, {"CMakeLists.txt": "", "f": "a"})
    b = _commit(tmp_path, {"tools/go.mod": "module t"})
    c = _commit(tmp_path, {"f": "c"})
    d = _commit(
        tmp_path,
        {"tools/go.mod": None, "vendored/go.mod": "module v", ".loomignore": "vendored/\n"},
    )
    cfg = _Entry(scip_producer="clang", git_dir=str(tmp_path / ".git"), path_prefixes=("",))
    state: dict[str, str] = {}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.set_state.side_effect = lambda org, ns, key, value: state.__setitem__(key, value)
    repo.live_paths_present.return_value = set()
    repo.live_paths_named.return_value = []
    listed: list[str] = []
    ls_tree = gitrepo.ls_tree

    async def counted(git_dir: str, sha: str, prefixes: tuple[str, ...] = ()) -> list[str]:
        listed.append(sha)
        return await ls_tree(git_dir, sha, prefixes)

    monkeypatch.setattr(gitrepo, "ls_tree", counted)

    scope = pi.tree_scope(cfg)
    await pi.publish_tree(repo, cfg, a)
    assert state[pi.TREE_KEY] == f"{a}:{scope}:clang"
    await pi.publish_tree(repo, cfg, b, base=a)
    assert state[pi.TREE_KEY] == f"{b}:{scope}:go,clang"
    await pi.publish_tree(repo, cfg, c, base=b)
    assert state[pi.TREE_KEY] == f"{c}:{scope}:go,clang" and listed == [a, b]
    await pi.publish_tree(repo, cfg, d, base=c)
    assert state[pi.TREE_KEY] == f"{d}:{scope}:clang"
    await pi.publish_tree(repo, cfg, d, only_if_missing=True)
    assert repo.set_state.await_count == 4 and listed == [a, b, d]
    repo.live_paths_present.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_scope_change_publishes_the_tree_again(tmp_path: Any) -> None:
    """The entry's scope changes while the indexed head stays. The row published under the
    old scope is not kept, and a later commit that touches no build file does not carry
    the old scope's tiers over."""
    a = _commit(tmp_path, {"CMakeLists.txt": "", "tools/go.mod": "module t"})
    b = _commit(tmp_path, {"f": "b"})
    entry = {"scip_producer": "clang", "git_dir": str(tmp_path / ".git"), "path_prefixes": ("",)}
    whole, narrowed = _Entry(**entry), _Entry(**entry, exclude=("tools/",))
    state: dict[str, str] = {}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.set_state.side_effect = lambda org, ns, key, value: state.__setitem__(key, value)

    def tiers() -> str:
        return state[pi.TREE_KEY].rsplit(":", 1)[-1]

    await pi.publish_tree(repo, whole, a)
    assert tiers() == "go,clang"
    await pi.publish_tree(repo, narrowed, a, only_if_missing=True)
    assert tiers() == "clang"
    await pi.publish_tree(repo, whole, b, base=a)
    assert tiers() == "go,clang"


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", [".loomignore", ".gitattributes"])
async def test_a_failed_ignore_file_read_publishes_no_tiers_until_a_read_succeeds(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Read as empty, an ignore file whose read failed would let the `package.json` it
    refuses publish a TypeScript tier with the head, and the next pass would keep that row.
    The row stays unpublished, and the next pass publishes what the file allows."""
    from server.code.app.index import gitrepo

    a = _commit(
        tmp_path,
        {
            "CMakeLists.txt": "",
            "package.json": "{}",
            ".loomignore": "package.json\n",
            ".gitattributes": "*.snap linguist-generated\n",
        },
    )
    cfg = _Entry(scip_producer="clang", git_dir=str(tmp_path / ".git"), path_prefixes=("",))
    state: dict[str, str] = {}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.set_state.side_effect = lambda org, ns, key, value: state.__setitem__(key, value)
    show_file = gitrepo.show_file
    fail_once = [failing]

    async def flaky(git_dir: str, sha: str, path: str, max_bytes: int = 0) -> bytes | None:
        if path in fail_once:
            fail_once.remove(path)
            raise gitrepo.GitError(f"git cat-file {path} timed out")
        return await show_file(git_dir, sha, path, max_bytes=max_bytes)

    monkeypatch.setattr(gitrepo, "show_file", flaky)
    await pi.publish_tree(repo, cfg, a)
    assert pi.TREE_KEY not in state
    await pi.publish_tree(repo, cfg, a, only_if_missing=True)
    assert state[pi.TREE_KEY] == f"{a}:{pi.tree_scope(cfg)}:clang"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [".loomignore", ".gitattributes"])
async def test_an_ignore_file_listed_without_its_blob_publishes_no_tiers_until_it_is_read(
    tmp_path: Any, missing: str
) -> None:
    """A mirror whose tree lists the ignore file but has lost its blob cannot say what the
    file refuses. That is no missing file: the row stays unpublished until the blob is back."""
    from server.code.domain.git_blob import blob_sha

    files = {
        "CMakeLists.txt": "",
        "package.json": "{}",
        ".loomignore": "package.json\n",
        ".gitattributes": "*.snap linguist-generated\n",
    }
    a = _commit(tmp_path, dict(files))
    oid = blob_sha(files[missing].encode())
    obj = tmp_path / ".git" / "objects" / oid[:2] / oid[2:]
    kept = obj.read_bytes()
    obj.unlink()
    cfg = _Entry(scip_producer="clang", git_dir=str(tmp_path / ".git"), path_prefixes=("",))
    state: dict[str, str] = {}
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(key, "")
    repo.set_state.side_effect = lambda org, ns, key, value: state.__setitem__(key, value)
    await pi.publish_tree(repo, cfg, a)
    assert pi.TREE_KEY not in state
    obj.write_bytes(kept)
    await pi.publish_tree(repo, cfg, a, only_if_missing=True)
    assert state[pi.TREE_KEY] == f"{a}:{pi.tree_scope(cfg)}:clang"


@pytest.mark.asyncio
async def test_an_excluded_tier_does_not_run_though_the_tree_calls_for_it() -> None:
    repo = _published_repo("go", "python")
    cfg = _Entry(scip_producer="clang", scip_excluded_producers=("python",))
    assert await pi.worker_owns(repo, cfg, "go") is True
    repo.reads = 0
    assert await pi.worker_owns(repo, cfg, "python") is False
    assert repo.reads == 0  # the entry's answer needs no tree read
    # an entry naming no producer can exclude too
    assert await pi.worker_owns(repo, _Entry(scip_excluded_producers=("go",)), "go") is False
    # a tier the entry names runs even when it is also excluded
    both = _Entry(scip_extra_producers=("python",), scip_excluded_producers=("python",))
    assert await pi.worker_owns(repo, both, "python") is True


@pytest.mark.asyncio
async def test_an_entry_whose_producer_names_no_tier_runs_none_its_tree_calls_for() -> None:
    """`scip_producer: none` names no tier and opted the entry out of the tiers its tree
    calls for. With a manifest present no worker takes it, and no tree is read."""
    repo = _published_repo("python", "go")
    cfg = _Entry(scip_producer="none")
    for producer in pi.PRODUCERS:
        assert await pi.worker_owns(repo, cfg, producer) is False
    assert repo.reads == 0
    # a tier it names beside `none` still runs
    extra = _Entry(scip_producer="none", scip_extra_producers=("go",))
    assert await pi.worker_owns(repo, extra, "go") is True
    assert await pi.worker_owns(repo, extra, "python") is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("published", "live"),
    [
        ("clang", set()),  # a build file the index has not reached yet
        ("", {"go.mod", "CMakeLists.txt"}),  # a build file the tree no longer has
        ("go,python", {"pyproject.toml"}),
        (None, {"go.mod"}),  # no row for the head: every tier the entry may run
    ],
)
async def test_a_worker_owns_a_tier_exactly_when_coverage_waits_on_it(
    published: str | None, live: set[str]
) -> None:
    """Coverage and the workers read the tree published with the head, so a build file
    only the published tree has (or only the live rows have) never leaves a watch waiting
    on a tier no worker runs, nor a worker running one coverage does not wait on. Here the
    entry names no branch, so the tip is the head."""
    head = "b" * 40
    cfg = _Entry(scip_producer="")
    state = {"git_head": head}
    if published is not None:
        state[pi.TREE_KEY] = f"{head}:{pi.tree_scope(cfg)}:{published}"
    index_state = {k: {"value": v} for k, v in state.items()}
    judged = pi.judged_producers(cfg, index_state)
    repo = _StateRepo(state, live)
    owned = {p: await pi.worker_owns(repo, cfg, p) for p in pi.PRODUCERS}
    assert owned == {p: p in judged for p in pi.PRODUCERS}
    assert set(judged) == (
        set(pi.PRODUCERS) if published is None else set(published.split(",")) - {""}
    )


@pytest.mark.asyncio
async def test_a_tier_the_branch_tip_adds_runs_while_the_parser_is_behind(tmp_path: Any) -> None:
    """The parser indexed Go-only a, and the mirror's tip b adds the first root
    pyproject.toml. The Python worker indexes b (`compiler_target`), so it owns the entry now,
    while coverage at a waits on Go alone. Crossref runs at the head and does not take it.
    When the tip drops the last go.mod, Go stays owned while coverage at the head waits on it."""
    a = _commit(tmp_path, {"go.mod": "module t\n", "main.go": "package main\n"})
    b = _commit(tmp_path, {"pyproject.toml": "[project]\nname = 't'\n"})
    cfg = _Entry(git_dir=str(tmp_path / ".git"), git_branch="main", path_prefixes=("",))
    state = {"git_head": a, pi.TREE_KEY: f"{a}:{pi.tree_scope(cfg)}:go"}
    repo = _StateRepo(state)
    assert pi.judged_producers(cfg, {k: {"value": v} for k, v in state.items()}) == ("go",)
    owned = {p: await pi.worker_owns(repo, cfg, p) for p in pi.PRODUCERS}
    assert owned == {"go": True, "typescript": False, "clang": False, "python": True, "jvm": False}
    assert await pi.worker_owns(repo, cfg, "python", at_head=True) is False

    _commit(tmp_path, {"go.mod": None})
    state.update({"git_head": b, pi.TREE_KEY: f"{b}:{pi.tree_scope(cfg)}:go,python"})
    assert await pi.worker_owns(repo, cfg, "go") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "built"),
    [({"pyproject.toml": None}, False), ({"app.py": "x = 1\n"}, True)],
    ids=["tip-drops-the-build-file", "tip-keeps-it"],
)
async def test_a_tier_run_builds_only_a_tip_whose_tree_calls_for_it(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, change: dict[str, str | None], built: bool
) -> None:
    """The parser indexed Go only a, and the mirror's tip b adds the first root
    pyproject.toml, so the Python pass takes the entry. Then c lands before the entry's run
    reads the commit it builds. A c that drops pyproject.toml calls for no Python and nor
    does the head's tree: the run builds nothing and names the skip. A c that keeps it is
    built."""
    import asyncio
    from dataclasses import dataclass, field
    from unittest.mock import patch

    from server.code.app.index import compiler_tier, tier_health
    from server.workers import pass_context

    a = _commit(tmp_path, {"go.mod": "module t\n", "main.go": "package main\n"})
    _commit(tmp_path, {"pyproject.toml": "[project]\nname = 't'\n"})
    cfg = _Entry(git_dir=str(tmp_path / ".git"), git_branch="main", path_prefixes=("",))
    repo = _StateRepo({"git_head": a, pi.TREE_KEY: f"{a}:{pi.tree_scope(cfg)}:go"})
    landed: list[str] = []
    real_owned = compiler_tier._owned

    async def taken_then_c_lands(*args: Any, **kwargs: Any) -> bool:
        owns = await real_owned(*args, **kwargs)
        if not landed:
            landed.append(await asyncio.to_thread(_commit, tmp_path, change))
        return owns

    reads: list[str] = []

    async def run_repo(r: Any, c: Any, _result: Any) -> None:
        reads.append(await compiler_tier.compiler_target(r, c))

    @dataclass
    class Result:
        repos_checked: int = 0
        deltas_applied: int = 0
        skipped: list[str] = field(default_factory=list)
        errors: list[str] = field(default_factory=list)

    monkeypatch.setattr(compiler_tier, "_owned", taken_then_c_lands)
    health = {name: AsyncMock() for name in ("record", "owned", "forget")}
    for name, mock in health.items():
        monkeypatch.setattr(tier_health, name, mock)
    pass_context.begin("w")
    try:
        with (
            patch("server.code.store.index.CodeRepo", return_value=repo),
            patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
        ):
            result = await compiler_tier.run_tier(
                "code_scip_py_delta", "python", "scip_commit_py", Result(), run_repo
            )
    finally:
        pass_context.clear()
    (c,) = landed
    skip = f"{cfg.namespace}: the tree at {c[:12]} does not call for the python tier"
    assert (reads, result.skipped, result.errors) == (([c], [], []) if built else ([], [skip], []))
    if not built:
        health["record"].assert_not_awaited()  # a skip moves no health record


def test_coverage_waits_on_no_tier_for_an_entry_whose_producer_names_none() -> None:
    """The tree published with the head calls for Python, and the tree may be unknown. A
    coverage answer for an entry opted out with `none` holds a card for neither."""
    from server.code.domain.index.compiler_tiers import compiler_tiers

    head = "b" * 40
    cfg = _Entry(scip_producer="none")
    published = {
        "git_head": {"value": head},
        pi.TREE_KEY: {"value": f"{head}:{pi.tree_scope(cfg)}:python,go"},
    }
    for state in (published, {"git_head": {"value": head}}):
        runs = pi.judged_producers(cfg, state)
        cards = compiler_tiers(pi.judged_primary(cfg, state), state, {}, runs)
        assert [c["producer"] for c in cards] == []


def test_registry_row_carries_the_knobs_and_defaults_them_for_old_rows() -> None:
    row = {
        "org": "o",
        "namespace": "code-x",
        "repo": "acme/x",
        "git_branch": "main",
        "path_prefixes": [],
        "exclude": ["*.snap"],
        "classification": "standard",
        "join_policy": "open",
        "github_token_enc": "",
        "exclude_generated": True,
        "scip_producer": "go",
    }
    cfg = row_to_config(row)
    assert cfg.exclude_generated is True and cfg.scip_producer == "go"
    old = {k: v for k, v in row.items() if k not in ("exclude_generated", "scip_producer")}
    cfg_old = row_to_config(old)
    assert cfg_old.exclude_generated is False and cfg_old.scip_producer == ""  # inferred


def test_add_input_defaults_and_choices() -> None:
    inp = CodeRepoAddInput(org="o", repo="acme/x")
    assert inp.exclude_generated is True and inp.scip_producer == ""
    assert CodeRepoAddInput(org="o", repo="acme/x", scip_producer="go").scip_producer == "go"
    with pytest.raises(ValidationError):
        CodeRepoAddInput(org="o", repo="acme/x", scip_producer="rust")


def test_add_takes_jvm_and_refuses_a_language_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """`jvm` is the JVM tier's one producer name, which the dashboard's Java / Kotlin /
    Scala option sends. A language name is no producer: `code.repo.add` refuses it with
    VALIDATION_FAILED, and the error names the values the field takes."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.settings import settings
    from server.transport import http as http_mod

    assert CodeRepoAddInput(org="o", repo="acme/x", scip_producer="jvm").scip_producer == "jvm"
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    monkeypatch.setattr(http_mod, "schedule_code_trace_validation_failure", lambda *a: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    client = TestClient(app)
    allowed = "'', 'go', 'typescript', 'clang', 'python' or 'jvm'"
    for name in ("java", "kotlin", "scala"):
        r = client.post(
            "/v1/code.repo.add", json={"org": "o", "repo": "acme/x", "scip_producer": name}
        )
        assert r.status_code == 422, r.text
        detail = r.json()["detail"]
        assert detail["code"] == "VALIDATION_FAILED"
        assert detail["errors"] == [
            {
                "type": "literal_error",
                "loc": ["scip_producer"],
                "msg": f"Input should be {allowed}",
                "ctx": {"expected": allowed},
            }
        ]


@pytest.mark.asyncio
async def test_insert_entry_writes_the_knobs(monkeypatch) -> None:
    from server.code.app.index import repo_registry as reg

    ch = AsyncMock()
    await reg.insert_entry(
        org="o",
        namespace="code-x",
        repo="acme/x",
        branch="main",
        classification="standard",
        join_policy="open",
        github_token="",
        path_prefixes=[],
        exclude=[],
        created_by="me",
        exclude_generated=False,
        scip_producer="typescript",
        ch=ch,
    )
    table, rows = ch.insert.await_args.args
    assert table == "loom.code_repos"
    assert rows[0]["exclude_generated"] is False and rows[0]["scip_producer"] == "typescript"


def test_registry_entry_gets_its_own_checkout(monkeypatch, tmp_path) -> None:
    """A Repositories-page entry never shares the operator entry's checkout: a tier
    pass would check that repository out over it (the operator's C++ and Python
    tiers then fail on every pass)."""
    from server.code.app.index.compiler_tier import resolve_checkout
    from server.code.app.index.repo_registry import checkout_dir_for
    from server.code.app.index.repo_registry import settings as reg_settings
    from server.code.domain.index.repos import checkout_for

    monkeypatch.setattr(reg_settings, "code_repos_root", str(tmp_path))
    monkeypatch.setattr(reg_settings, "code_scip_checkout_dir", str(tmp_path / "checkout"))
    row = {"org": "o", "namespace": "code-x", "repo": "acme/x", "scip_producer": "python"}
    cfg = row_to_config(row)
    assert checkout_for(cfg, "python") == cfg.scip_checkout_dir == checkout_dir_for("o", "code-x")
    assert Path(cfg.scip_checkout_dir).parent == tmp_path
    Path(cfg.git_dir).mkdir()
    checkout, _bare, missing = resolve_checkout(cfg, "python")
    assert missing is None and (checkout / ".git").is_dir()  # created on first use
    assert not (tmp_path / "checkout").exists()


def test_the_dashboard_producer_options_are_all_registrable() -> None:
    """The Add-repository dialog must not offer a producer the server refuses:
    picking one sends it to `code.repo_add`, where a Literal validation error
    would strand the form. The options live in the frontend; this check keeps
    them a subset of the server's registration contract."""
    root = Path(__file__).resolve().parents[2]
    view = (root / "frontend/src/views/Code.tsx").read_text()
    block = view.split("const PRODUCERS:", 1)[1].split("];", 1)[0]
    options = re.findall(r'\{ value: "([^"]*)", label:', block)
    assert options  # the list is present and readable
    for producer in options:
        assert (
            CodeRepoAddInput(org="o", repo="acme/x", scip_producer=producer).scip_producer
            == producer
        ), producer


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("files", "tier"),
    [
        ({"go.mod": "module t\n", "main.go": "package main\n"}, "go"),
        ({"pyproject.toml": "[project]\nname = 't'\n", "app.py": "x = 1\n"}, "python"),
    ],
    ids=["go", "python"],
)
async def test_the_first_worker_pass_after_a_bootstrap_runs_only_the_tiers_the_tree_calls_for(
    tmp_path: Any, files: dict[str, str], tier: str
) -> None:
    """The bootstrap's last slice moves `git_head` with no ingest pass after it. The tree is
    published before the head, so the first compiler-tier pass takes the tier the tree calls
    for and no other, and coverage waits on that tier alone."""
    from server.code.app.index import bootstrap as bs

    head = _commit(tmp_path, files)
    cfg = _Entry(git_dir=str(tmp_path / ".git"), git_branch="main", path_prefixes=("",))
    repo = _HeadWatch({bs.CURSOR_KEY: str(len(files))}, cfg)  # every path indexed
    progress = await bs.index_slice(cfg, repo, head)
    assert progress["stage"] == "ready" and repo.state["git_head"] == head
    owned = {p: await pi.worker_owns(repo, cfg, p) for p in pi.PRODUCERS}
    assert owned == {p: p == tier for p in pi.PRODUCERS}
    state = {k: {"value": v} for k, v in repo.state.items()}
    assert pi.judged_producers(cfg, state) == (tier,)
    assert repo.unknown == []


@pytest.mark.asyncio
async def test_a_watermark_reset_publishes_the_tree_before_the_head(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The watermark is no ancestor of the branch tip, so the pass resets it. The tip's tree
    is published first: the first compiler-tier pass after the reset judges the tip, which
    dropped package.json, and does not take TypeScript."""
    from server.code.app.index import bootstrap, gitrepo, ingest_pass, registry
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.store import index as store_index

    a = _commit(tmp_path, {"package.json": "{}\n"})
    c = _commit(tmp_path, {"package.json": None, "go.mod": "module t\n"})
    cfg = _Entry(git_dir=str(tmp_path / ".git"), path_prefixes=("",))
    repo = _HeadWatch({"git_head": a, pi.TREE_KEY: f"{a}:{pi.tree_scope(cfg)}:typescript"}, cfg)
    monkeypatch.setattr(store_index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(registry, "ensure_registered", AsyncMock(return_value=False))
    monkeypatch.setattr(bootstrap, "restrict_if_restricted", AsyncMock())
    monkeypatch.setattr(ingest_pass, "fetch_entry", AsyncMock(return_value=True))
    monkeypatch.setattr(ingest_pass.tier_lags, "publish", AsyncMock())
    monkeypatch.setattr(ingest_pass, "_publish_clone_head", AsyncMock())
    monkeypatch.setattr(gitrepo, "head_sha", AsyncMock(return_value=c))
    monkeypatch.setattr(gitrepo, "commits_between", AsyncMock(return_value=[]))
    result = CodeIngestResult()
    await ingest_pass._run_repo(cfg, result)
    assert result.note == "watermark reset (non-ancestor)" and repo.state["git_head"] == c
    assert repo.unknown == []
    assert await pi.worker_owns(repo, cfg, "typescript") is False
    assert await pi.worker_owns(repo, cfg, "go") is True


@pytest.mark.asyncio
async def test_code_reindex_publishes_the_tree_before_the_head(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.reindex` moves the head back to a Go-only commit. Its tree is published first, so
    no compiler-tier pass takes TypeScript for it before the next ingest pass."""
    from server.code.api.models_ingest import CodeReindexInput
    from server.code.app import admin

    a = _commit(tmp_path, {"go.mod": "module t\n"})
    c = _commit(tmp_path, {"go.mod": None, "package.json": "{}\n"})
    cfg = _Entry(git_dir=str(tmp_path / ".git"), path_prefixes=("",))
    repo = _HeadWatch({"git_head": c, pi.TREE_KEY: f"{c}:{pi.tree_scope(cfg)}:typescript"}, cfg)
    monkeypatch.setattr(admin, "require_code_intel", lambda: None)
    monkeypatch.setattr(admin, "resolve_code_identity", lambda org, ns: ("o", "n"))
    monkeypatch.setattr(admin, "repo_for_namespace", lambda org, ns: cfg)
    monkeypatch.setattr(admin, "CodeRepo", lambda: repo)
    out = await admin.handle_code_reindex(CodeReindexInput(org="o", namespace="n", git_head=a))
    assert out.previous_head == c and repo.state["git_head"] == a
    assert repo.unknown == []
    assert await pi.worker_owns(repo, cfg, "typescript") is False
    assert await pi.worker_owns(repo, cfg, "go") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", ["./.loomignore", ".//.loomignore", "/.loomignore", "d/../.loomignore"]
)
async def test_an_ignore_file_is_read_however_its_name_is_spelled(tmp_path: Any, name: str) -> None:
    """The tree lists `.loomignore`. Its rules hold under every spelling of that path: the
    tiers leave out what it refuses, and a commit that changes it lists the tree again."""
    work = tmp_path / "work"
    work.mkdir()
    a = _commit(work, {"go.mod": "module x\n", "gen/go.mod": "module g\n", ".loomignore": ""})
    b = _commit(work, {".loomignore": "go.mod\ngen/\n"})
    cfg = repo_config(git_dir=str(work / ".git"), scip_producer="", ignore_file=name)
    assert cfg.ignore_file == ".loomignore"
    assert [await pi.commit_producers(cfg, sha) for sha in (a, b)] == [["go"], []]
    assert await pi._tree_inputs_changed(cfg, a, b)


@pytest.mark.parametrize("name", ["", ".", "..", "../x", "/", "d/../../x"])
def test_an_ignore_file_name_that_leaves_the_tree_honours_none(name: str) -> None:
    assert repo_config(ignore_file=name).ignore_file == ""
