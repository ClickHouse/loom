"""A commit's dependents step is owed until it runs.

The commit walk writes a commit's files in rounds, then re-resolves the untouched files
whose names the commit changed. A worker that dies between the writes and that step,
a commit sliced across passes, and a step that fails all used to lose it: the rerun
compares the files against their own rows and finds no change. Each round now records
its paths' symbols before it writes them (code_index_state `dependents_owed`), and the
step takes its delta from the rows against that record. Against the live database, a
real git repository and the real commit walk; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_LIB = b"namespace DB {\nint other() { return 1; }\n}\n"
_LIB_HELPER = b"namespace DB {\nint other() { return 1; }\nint helper() { return 2; }\n}\n"
_LIB_OTHERS = b"namespace DB {\nint other() { return 1; }\nint others() { return 3; }\n}\n"
_CALLER = b"namespace DB {\nint run0() { return helper(); }\n}\n"
_CALLER_FUTURE = b"namespace DB {\nint run0() { return future(); }\n}\n"
_CALLER_PLUS = b"namespace DB {\nint run0() { return helper() + 1; }\n}\n"


class _Killed(BaseException):
    """The worker dies: nothing after this point runs, no handler catches it."""


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, files: dict[str, bytes], message: str = "change") -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", message)
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture
async def env(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    _git(tmp_path, "init", "-q")
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    monkeypatch.setattr(settings, "code_context_description_enabled", False)
    cfg = repo_config(
        org=unique_org("commit-deps"),
        namespace=f"code-commit-{os.urandom(4).hex()}",
        git_dir=str(tmp_path / ".git"),
        path_prefixes=("src/",),
        embed_reuse_from="",
    )
    repo = CodeRepo()
    first = _commit(tmp_path, {"src/lib.cpp": _LIB, "src/caller0.cpp": _CALLER})
    for path in ("src/lib.cpp", "src/caller0.cpp"):
        from server.code.app.index.gitrepo import show_file
        from server.code.app.index.ingest import ingest_file

        await ingest_file(
            repo,
            cfg.org,
            cfg.namespace,
            path=path,
            source=await show_file(cfg.git_dir, first, path),
            commit_sha=first,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
    await repo.set_state(cfg.org, cfg.namespace, "git_head", first)
    return repo, cfg, tmp_path, first


def _stream(repo: Any, cfg: Any, base: str, sha: str) -> Any:
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.app.index.pass_stream import CommitStream

    return CommitStream(cfg, repo, sha, base, [sha], CodeIngestResult())


async def _step(repo: Any, cfg: Any, base: str, sha: str) -> Any:
    stream = _stream(repo, cfg, base, sha)
    landed = await stream.step()
    return landed, stream.result


async def _bound(repo: Any, cfg: Any) -> tuple[int, list[str]]:
    """The caller's edges into DB::helper, and its declined callee names."""
    (row,) = await repo.symbols_by_name(cfg.org, cfg.namespace, "DB::helper")
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, "src/caller0.cpp", "treesitter")
    misses = await repo.live_call_misses_for_path(cfg.org, cfg.namespace, "src/caller0.cpp")
    return (
        sum(1 for e in edges if e["to_symbol_id"] == row["symbol_id"]),
        [m["callee_name"] for m in misses],
    )


async def _git_head(repo: Any, cfg: Any) -> str:
    return str(await repo.get_state(cfg.org, cfg.namespace, "git_head"))


async def test_a_clean_commit_binds_the_untouched_callers_site_and_clears_the_record(env) -> None:
    from server.code.app.index import dependents

    repo, cfg, work, first = env
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})  # caller0.cpp untouched

    landed, result = await _step(repo, cfg, first, head)

    assert landed is True and result.errors == []
    assert await _bound(repo, cfg) == (1, [])
    assert result.closure_resolved == 1
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_a_worker_killed_before_the_step_binds_the_caller_on_the_rerun(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The commit's only round landed, so its cursor still reads `:0`; the record it
    left holds that commit's writes, and the rerun's step reads them at that commit."""
    from server.code.app.index import dependents, ingest_resolve, pass_commit

    repo, cfg, work, first = env
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(pass_commit, "resolve_dependents", killed)
        with pytest.raises(_Killed):
            await _step(repo, cfg, first, head)
    assert await _bound(repo, cfg) == (0, ["helper"]), "the commit's rows are durable"
    assert await _git_head(repo, cfg) == first
    runs: list[tuple[str, Any]] = []
    run_for_commit = dependents.run_for_commit

    async def spy(*a: Any, **k: Any) -> Any:
        runs.append((k["commit_sha"], ingest_resolve._GIT_TEXT_SOURCE.get()))
        return await run_for_commit(*a, **k)

    monkeypatch.setattr(dependents, "run_for_commit", spy)
    landed, result = await _step(repo, cfg, first, head)  # the next pass reruns it

    assert landed is True and result.errors == []
    assert runs == [(head, (cfg.git_dir, head))], "the record runs at the commit it holds"
    assert await _bound(repo, cfg) == (1, []), "the rerun binds the caller's declined site"
    assert result.closure_resolved == 1
    assert await _git_head(repo, cfg) == head
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_a_failed_step_keeps_the_record_and_the_next_commit_runs_it(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import dependents

    repo, cfg, work, first = env
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})

    async def fails(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("dependents down")

    with monkeypatch.context() as m:
        m.setattr(dependents, "run_for_commit", fails)
        landed, result = await _step(repo, cfg, first, head)
    assert landed is True, "the commit's files landed: the watermark moves"
    assert any("dependents: RuntimeError" in e for e in result.errors)
    assert await _bound(repo, cfg) == (0, ["helper"])
    assert set(await dependents.read_owed(repo, cfg.org, cfg.namespace)) == {"src/lib.cpp"}

    later = _commit(work, {"src/other.cpp": b"int unrelated() { return 0; }\n"})
    landed, result = await _step(repo, cfg, head, later)

    assert landed is True and result.errors == []
    assert await _bound(repo, cfg) == (1, []), "the next step runs what the failed one owed"
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_a_sliced_commit_killed_at_the_step_binds_the_caller_when_it_resumes(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import dependents, pass_commit
    from server.code.app.index.pass_stream import SLICE_KEY
    from server.settings import settings

    repo, cfg, work, first = env
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    head = _commit(work, {"src/lib.cpp": _LIB_HELPER, "src/zz.cpp": b"int zz() { return 0; }\n"})

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(pass_commit, "resolve_dependents", killed)
        with pytest.raises(_Killed):
            await _step(repo, cfg, first, head)
    slice_at = await repo.get_state(cfg.org, cfg.namespace, SLICE_KEY)
    assert str(slice_at) == f"{first}..{head}:1", "saved after lib.cpp's round, before the step"
    assert await _bound(repo, cfg) == (0, ["helper"])

    landed, result = await _step(repo, cfg, first, head)  # resumes past lib.cpp

    assert landed is True and result.errors == []
    assert await _bound(repo, cfg) == (1, []), "the resumed step reads lib.cpp's change"
    assert await _git_head(repo, cfg) == head
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def _fails(*_a: Any, **_k: Any) -> Any:
    raise RuntimeError("settle down")


async def _settle_fails_after_closure_repair(repo: Any, cfg: Any, work: Path, first: str) -> Any:
    """Adds `helper`; closure repair binds the caller, then clearing the record fails."""
    from server.code.app.index import dependents

    head = _commit(work, {"src/lib.cpp": _LIB_HELPER})
    with pytest.MonkeyPatch.context() as m:
        m.setattr(dependents, "settle_owed", _fails)
        landed, result = await _step(repo, cfg, first, head)
    assert landed is True, "the commit's files landed: the watermark moves"
    assert any("dependents: RuntimeError" in e for e in result.errors)
    assert await _bound(repo, cfg) == (1, []), "closure repair wrote the edge"
    owed = await dependents.read_owed(repo, cfg.org, cfg.namespace)
    assert [name for name, _id in owed["src/lib.cpp"]] == ["other"], "recorded before helper"
    (helper,) = await repo.symbols_by_name(cfg.org, cfg.namespace, "DB::helper")
    return head, helper["symbol_id"]


async def _released(repo: Any, cfg: Any, helper_id: str) -> tuple[int, list[str]]:
    """The caller's edges into the removed `helper`, and its declined callee names."""
    edges = await repo.live_edges_for_path(cfg.org, cfg.namespace, "src/caller0.cpp", "treesitter")
    misses = await repo.live_call_misses_for_path(cfg.org, cfg.namespace, "src/caller0.cpp")
    return (
        sum(1 for e in edges if e["to_symbol_id"] == helper_id),
        [m["callee_name"] for m in misses],
    )


async def test_a_failed_settle_followed_by_a_revert_releases_the_callers_edge(env) -> None:
    from server.code.app.index import dependents

    repo, cfg, work, first = env
    head, helper_id = await _settle_fails_after_closure_repair(repo, cfg, work, first)
    revert = _commit(work, {"src/lib.cpp": _LIB})

    landed, result = await _step(repo, cfg, head, revert)

    assert landed is True and result.errors == []
    assert await _released(repo, cfg, helper_id) == (0, ["helper"]), "the removal reached it"
    assert await _git_head(repo, cfg) == revert
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def _heal(repo: Any, cfg: Any, work: Path) -> int:
    """A heal of the stale paths at the branch tip, ahead of the `git_head`: the worker's
    reconcile runs one there, and so did an older build's `loom code reconcile --heal`."""
    from server.cli.code_maintenance import _heal_owing
    from server.code.app.index.dependents import read_owed_record
    from server.code.app.index.reconcile import find_stale_paths
    from server.embedding.embedder import get_embedder

    tip = _git(work, "rev-parse", "HEAD")
    found = await find_stale_paths(repo, cfg.git_dir, cfg.org, cfg.namespace, tip)
    owed, revision = await read_owed_record(repo, cfg.org, cfg.namespace)
    return await _heal_owing(repo, cfg, tip, found.stale, owed, get_embedder(), revision=revision)


async def test_a_heal_runs_an_earlier_record_before_it_writes_the_same_path(env) -> None:
    """The heal reaches the revert before the commit walk does: the failed settle's record
    runs at its revision first, so healing `src/lib.cpp` over it does not hide the
    removal of `helper` from the caller."""
    from server.code.app.index import dependents

    repo, cfg, work, first = env
    head, helper_id = await _settle_fails_after_closure_repair(repo, cfg, work, first)
    revert = _commit(work, {"src/lib.cpp": _LIB})

    assert await _heal(repo, cfg, work) == 0
    landed, result = await _step(repo, cfg, head, revert)

    assert landed is True and result.errors == []
    assert await _released(repo, cfg, helper_id) == (0, ["helper"]), "the removal reached it"
    assert await _git_head(repo, cfg) == revert
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_a_heal_heals_nothing_while_an_earlier_record_cannot_be_settled(env) -> None:
    from server.code.app.index import dependents

    repo, cfg, work, first = env
    head, helper_id = await _settle_fails_after_closure_repair(repo, cfg, work, first)
    _commit(work, {"src/lib.cpp": _LIB})

    with pytest.MonkeyPatch.context() as m:
        m.setattr(dependents, "settle_owed", _fails)
        assert await _heal(repo, cfg, work) == 1
    assert await _bound(repo, cfg) == (1, []), "src/lib.cpp was not healed"
    owed, revision = await dependents.read_owed_record(repo, cfg.org, cfg.namespace)
    assert [name for name, _id in owed["src/lib.cpp"]] == ["other"] and revision == head

    assert await _heal(repo, cfg, work) == 0  # the next run

    assert await _released(repo, cfg, helper_id) == (0, ["helper"])
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_a_heal_whose_step_fails_records_the_tip_it_wrote_at(env) -> None:
    """The heal writes at the branch tip, ahead of the commit the index holds, so the
    record it leaves carries the tip: the next commit runs it there."""
    from server.code.app.index import dependents

    repo, cfg, work, first = env
    tip = _commit(work, {"src/lib.cpp": _LIB_HELPER})

    with pytest.MonkeyPatch.context() as m:
        m.setattr(dependents, "run_for_commit", _fails)
        assert await _heal(repo, cfg, work) == 1
    assert await _git_head(repo, cfg) == first
    owed, revision = await dependents.read_owed_record(repo, cfg.org, cfg.namespace)
    assert set(owed) == {"src/lib.cpp"} and revision == tip


async def _lib_rows(repo: Any, cfg: Any) -> list[list[str]]:
    """Every live row of `src/lib.cpp`: its file row, chunks and symbols, as read."""
    from server.embedding.embedder import get_embedder

    org, ns, path = cfg.org, cfg.namespace, "src/lib.cpp"
    reads = (
        await repo.live_files_for_path(org, ns, path),
        await repo.live_chunks_for_path(org, ns, path, get_embedder().model_name),
        await repo.live_symbols_for_path(org, ns, path, "treesitter"),
    )
    return [sorted(map(repr, rows)) for rows in reads]


async def test_the_walk_behind_a_heal_keeps_the_rows_the_heal_wrote(env) -> None:
    """The heal writes `src/lib.cpp` with `helper` at the branch tip, and the caller as an
    older PR left it; the walk then reaches that PR, whose `lib.cpp` has no `helper`. It
    keeps the tip's rows instead of writing that blob over them, so the caller stays bound,
    and the PR's pack lists the caller's symbols, which are the PR's own."""
    repo, cfg, work, first = env
    walked = _commit(
        work, {"src/lib.cpp": _LIB_OTHERS, "src/caller0.cpp": _CALLER_PLUS}, "Edit lib (#7)"
    )
    tip = _commit(work, {"src/lib.cpp": _LIB_HELPER})

    assert await _heal(repo, cfg, work) == 0
    healed = await _lib_rows(repo, cfg)
    rows = await repo.file_rows_for_paths(cfg.org, cfg.namespace, ["src/lib.cpp"])
    assert rows["src/lib.cpp"]["indexed_commit"] == tip, "the heal wrote at the tip"
    assert await _bound(repo, cfg) == (1, [])

    landed, result = await _step(repo, cfg, first, walked)

    assert landed is True and result.errors == []
    assert (result.kept_newer_files, result.kept_newer_deletes) == (2, 0)
    assert await _lib_rows(repo, cfg) == healed, "no row of the older blob was written"
    assert await _bound(repo, cfg) == (1, []), "the caller of helper stays bound"
    assert await _git_head(repo, cfg) == walked
    stored = await repo.context_pack(cfg.org, cfg.namespace, 7)
    # `merge_commit_sha` is a FixedString(40), read as bytes
    assert stored is not None and stored["merge_commit_sha"] == walked.encode()
    header = stored["pack"].splitlines()[1]
    assert header.endswith("symbols touched: 1 · symbols of 1 file not listed")
    assert "`DB::run0" in stored["pack"]

    landed, result = await _step(repo, cfg, walked, tip)  # the commit the heal wrote at

    assert landed is True and result.errors == []
    assert (result.files_indexed, result.kept_newer_files) == (1, 0), "written as before"
    assert await _git_head(repo, cfg) == tip


async def test_a_commit_waits_while_an_earlier_record_cannot_be_settled(env) -> None:
    from server.code.app.index import dependents

    repo, cfg, work, first = env
    head, helper_id = await _settle_fails_after_closure_repair(repo, cfg, work, first)
    revert = _commit(work, {"src/lib.cpp": _LIB})

    with pytest.MonkeyPatch.context() as m:
        m.setattr(dependents, "settle_owed", _fails)
        landed, result = await _step(repo, cfg, head, revert)
    assert landed is False, "the earlier record runs first; until it does, the commit waits"
    assert any("dependents: RuntimeError" in e for e in result.errors)
    assert await _git_head(repo, cfg) == head
    assert await _bound(repo, cfg) == (1, []), "nothing of the revert was written"

    landed, result = await _step(repo, cfg, head, revert)  # the next pass

    assert landed is True and result.errors == []
    assert await _released(repo, cfg, helper_id) == (0, ["helper"])
    assert await _git_head(repo, cfg) == revert
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def _removal_whose_step_fails(repo: Any, cfg: Any, work: Path, first: str) -> str:
    """Binds `helper`, then removes it with `run_for_commit` failing once: the caller's
    edge into the removed `helper` stays and the record is left for the next step."""
    from server.code.app.index import dependents

    bound = _commit(work, {"src/lib.cpp": _LIB_HELPER})
    landed, result = await _step(repo, cfg, first, bound)
    assert landed is True and result.errors == []
    assert await _bound(repo, cfg) == (1, [])
    removal = _commit(work, {"src/lib.cpp": _LIB})
    with pytest.MonkeyPatch.context() as m:
        m.setattr(dependents, "run_for_commit", _fails)
        landed, result = await _step(repo, cfg, bound, removal)
    assert landed is True and any("dependents: RuntimeError" in e for e in result.errors)
    assert set(await dependents.read_owed(repo, cfg.org, cfg.namespace)) == {"src/lib.cpp"}
    return removal


async def test_an_earlier_record_reads_its_dependents_at_the_commit_the_index_holds(env) -> None:
    """The next commit changes the caller; the earlier record runs first and must read
    the caller as the index holds it, not as the next commit leaves it: when the record
    then cannot be settled, nothing of the next commit's tree is in the index."""
    from server.code.app.index import dependents

    repo, cfg, work, first = env
    removal = await _removal_whose_step_fails(repo, cfg, work, first)
    later = _commit(work, {"src/caller0.cpp": _CALLER_FUTURE})

    with pytest.MonkeyPatch.context() as m:
        m.setattr(dependents, "settle_owed", _fails)
        landed, result = await _step(repo, cfg, removal, later)
    assert landed is False and any("dependents: RuntimeError" in e for e in result.errors)
    assert await _git_head(repo, cfg) == removal
    misses = await repo.live_call_misses_for_path(cfg.org, cfg.namespace, "src/caller0.cpp")
    assert [m["callee_name"] for m in misses] == ["helper"], "the caller as `removal` has it"

    landed, result = await _step(repo, cfg, removal, later)  # the next pass

    assert landed is True and result.errors == []
    misses = await repo.live_call_misses_for_path(cfg.org, cfg.namespace, "src/caller0.cpp")
    assert [m["callee_name"] for m in misses] == ["future"]
    assert await _git_head(repo, cfg) == later
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}


async def test_a_resumed_slice_runs_its_own_record_at_the_commit(
    env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sliced commit whose step was killed resumes: the record holds that commit's own
    rounds, so its step reads the dependents at the commit, and releases the caller."""
    from server.code.app.index import dependents, gitrepo, pass_commit
    from server.code.app.index.pass_stream import SLICE_KEY
    from server.settings import settings

    repo, cfg, work, first = env
    bound = _commit(work, {"src/lib.cpp": _LIB_HELPER})
    landed, result = await _step(repo, cfg, first, bound)
    assert landed is True and await _bound(repo, cfg) == (1, [])
    (helper,) = await repo.symbols_by_name(cfg.org, cfg.namespace, "DB::helper")
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)
    removal = _commit(work, {"src/lib.cpp": _LIB, "src/zz.cpp": b"int zz() { return 0; }\n"})

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(pass_commit, "resolve_dependents", killed)
        with pytest.raises(_Killed):
            await _step(repo, cfg, bound, removal)
    assert str(await repo.get_state(cfg.org, cfg.namespace, SLICE_KEY)) == f"{bound}..{removal}:1"
    read_at: list[str] = []
    show_file = gitrepo.show_file

    async def spy(git_dir: str, sha: str, path: str, **kw: Any) -> Any:
        if path == "src/caller0.cpp":
            read_at.append(sha)
        return await show_file(git_dir, sha, path, **kw)

    monkeypatch.setattr(gitrepo, "show_file", spy)
    landed, result = await _step(repo, cfg, bound, removal)  # resumes past lib.cpp

    assert landed is True and result.errors == []
    assert read_at and set(read_at) == {removal}, "the resumed record runs at its commit"
    assert await _released(repo, cfg, helper["symbol_id"]) == (0, ["helper"])
    assert await _git_head(repo, cfg) == removal
    assert await dependents.read_owed(repo, cfg.org, cfg.namespace) == {}
