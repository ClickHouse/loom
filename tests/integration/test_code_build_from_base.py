"""A new branch built from its base answers as the same head built in full.

The parity drill: a base branch is built in full and converged, a second branch is
built from it (the base's live rows copied, the files that differ healed at the
branch head, their dependents re-resolved), and the same head is built in full under a
third namespace. The two are compared by key: files; chunks by `(path, scope,
content_hash, ordinal)`; symbols; edges; declined sites; the test map the graph-stats
pass derives from each; and `code.callers` answers. Both build times are printed. A base that is
busy (dependents queued or owed, a second edge pass owed, files left to heal, an extractor
stamp migration in progress) seeds a branch that converges to the same head built in full.
The fixture's branch changes a file, moves a
definition's lines, adds a definition an unchanged caller names, and deletes a file
whose definition another unchanged file calls. A base written to during the copy is
copied again. A build that dies between a heal batch's writes and its dependents step,
or whose step fails, runs the step on its next call, before it finishes. A branch whose
source advances between the calls of its build is published at the head of the call that
finishes it, every file at that head's blob. The same drill runs on a real repository
when `LOOM_SEED_DRILL_GIT` names its clone (see `test_the_parity_drill_on_a_real_repository`).
Against the
live ClickHouse, a real git repository and the real ingest; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import seed_state
from tests.integration._resources import unique_org
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_BASE = {
    "src/lib.py": b"def helper():\n    return 1\n\n\ndef other():\n    return 2\n",
    "src/a.py": b"from lib import helper\n\n\ndef run_a():\n    return helper()\n",
    "src/b.py": b"def run_b():\n    return fresh()\n",
    "src/c.py": b"def run_c():\n    return retired()\n",
    # the file the branch deletes reads the environment, so the base holds a facet
    # row keyed on its path (`code_test_facets`): deleting it must retire that too
    "src/old.py": (
        b"import os\n\nRETIRED = os.environ.get('RETIRED_MODE', '')\n\n\n"
        b"def retired():\n    return 3\n"
    ),
    "src/changed.py": b"def changed():\n    return helper()\n",
    "src/k.cpp": b"namespace DB {\nint k() { return other_k(); }\nint other_k() { return 1; }\n}\n",
    "tests/test_lib.py": b"from lib import helper\n\n\ndef test_helper():\n    assert helper() == 1\n",
}
_BRANCH = {
    # lines above helper move its chunk and its symbol; the content stays
    "src/lib.py": b'"""Helpers."""\n\n\ndef helper():\n    return 1\n\n\ndef other():\n    return 2\n',
    "src/changed.py": b"def changed():\n    return other()\n\n\ndef extra():\n    return helper()\n",
    # a definition the unchanged src/b.py names
    "src/new.py": b"def fresh():\n    return 4\n",
    # a test the stem of a file the branch adds maps to
    "tests/test_new.py": b"from new import fresh\n\n\ndef test_fresh():\n    assert fresh() == 4\n",
}


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(work: Path, files: dict[str, bytes], gone: tuple[str, ...] = ()) -> str:
    for path, body in files.items():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        (work / path).write_bytes(body)
    for path in gone:
        (work / path).unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "change")
    return _git(work, "rev-parse", "HEAD")


@pytest.fixture
async def env(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.app.index import id_seed
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    await get_client().connect()
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: embedder)
    monkeypatch.setattr(settings, "code_ingest_dependents_enabled", True)
    monkeypatch.setattr(settings, "code_closure_repair_enabled", True)
    # These drills build 7 to 20 file repositories from a base: seed whatever the distance.
    monkeypatch.setattr(settings, "code_seed_max_differing_share", 1.0)
    monkeypatch.setattr(settings, "code_scip_lock_dir", str(tmp_path / "locks"))
    org, tag = unique_org("seed"), os.urandom(4).hex()

    def entry(name: str, branch: str) -> Any:
        return repo_config(
            org=org,
            namespace=f"code-{name}-{tag}",
            repo="example/seeded",
            git_dir=str(work / ".git"),
            git_branch=branch,
            path_prefixes=("src/", "tests/"),
            source="registry",
        )

    entries = {
        "base": entry("main", "main"),
        "seeded": entry("feat", "feat"),
        "full": entry("feat-full", "feat"),
    }
    monkeypatch.setattr(
        "server.code.domain.index.repos.configured_repos", lambda: list(entries.values())
    )
    id_seed.reset()
    yield CodeRepo(), entries, work
    id_seed.reset()


async def _build_full(
    repo: Any, cfg: Any, sha: str, *, second_pass: bool = True, skip: tuple[str, ...] = ()
) -> None:
    """A full build as `loom code backfill` runs one: every file in tree order, the
    edges-only second pass against the finished name table, then the watermark and
    the stamps. `second_pass=False` stops after the first pass; `skip` names files it
    never reaches."""
    from server.code.app.index import gitrepo
    from server.code.app.index.bootstrap import record_backfill_stamps
    from server.code.app.index.ingest import ingest_file
    from server.embedding.embedder import get_embedder

    model = get_embedder().model_name
    paths = sorted(
        p for p in await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes) if p not in skip
    )
    for edges_only in (False, True) if second_pass else (False,):
        for path in paths:
            await ingest_file(
                repo,
                cfg.org,
                cfg.namespace,
                path=path,
                source=await gitrepo.show_file(cfg.git_dir, sha, path),
                commit_sha=sha,
                embedding_model=model,
                embedder=get_embedder(),
                edges_only=edges_only,
            )
    await repo.set_state(cfg.org, cfg.namespace, "git_head", sha)
    await record_backfill_stamps(repo, cfg.org, cfg.namespace)


async def _build_from_base(repo: Any, cfg: Any, base: Any, head: str) -> list[dict[str, Any]]:
    """The first-index leg's calls until the branch is built; their progress."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    await seed.offer(cfg.org, cfg.namespace, [base.namespace])
    steps: list[dict[str, Any]] = []
    for _ in range(10):
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            progress = await seed.build_step(cfg, repo, head, result=result)
        assert progress is not None, "the build fell back to a full build"
        assert result.errors == []
        steps.append(progress)
        if progress["stage"] != "indexing":
            return steps
        assert await repo.get_state(cfg.org, cfg.namespace, "git_head") == ""
    raise AssertionError(f"not built in ten calls: {steps}")


async def _rows(ch: Any, table: str, cfg: Any, cols: str, where: str = "") -> list[tuple]:
    rows = await ch.query_all(
        f"SELECT {cols} FROM loom.{table} FINAL WHERE org = {{org:String}}"
        f" AND namespace = {{ns:String}} AND tombstoned_at IS NULL {where} ORDER BY {cols}",
        {"org": cfg.org, "ns": cfg.namespace},
    )
    return [tuple(_text(v) for v in r.values()) for r in rows]


def _text(value: Any) -> Any:
    """FixedString columns read back as bytes."""
    return value.decode().rstrip("\x00") if isinstance(value, bytes) else value


_KEYS = {
    "code_files": "path, lang, content_hash, blob_sha, chunk_count, symbol_count, index_error",
    "code_symbols": "tier, qualified_name, symbol_id, path, start_line, end_line, kind, signature",
    "code_edges": (
        "tier, edge_kind, from_symbol_id, to_symbol_id, path, line, from_qualified_name,"
        " to_qualified_name, confidence"
    ),
    "code_call_sites_unresolved": (
        "callee_name, path, line, from_symbol_id, call_text, disposition, candidates"
    ),
    "code_caller_guards": "from_symbol_id, path, guards, sites, site_callees",
    "code_test_facets": "facet_kind, name, path, ordinal, line, confidence",
}


async def _test_map(ch: Any, cfg: Any) -> list[tuple]:
    """The test map the graph-stats pass derives from the namespace's own rows."""
    from server.code.workers import graph_stats

    await graph_stats._run_repo(cfg, graph_stats.CodeGraphStatsResult())
    return await _rows(ch, "code_test_map", cfg, "src_path, test_path, method, confidence")


async def _chunks(ch: Any, cfg: Any) -> list[tuple]:
    """Chunks by (path, scope, content_hash, ordinal): the ordinal numbers a repeated
    identical chunk of one file by its position."""
    rows = await _rows(
        ch, "code_chunks", cfg, "path, scope, content_hash, start_line, end_line, kind, content"
    )
    seen: dict[tuple, int] = {}
    out = []
    for path, scope, digest, start, end, kind, content in rows:
        n = seen[(path, scope, digest)] = seen.get((path, scope, digest), -1) + 1
        out.append((path, scope, digest, n, start, end, kind, content))
    return out


async def _callers(cfg: Any, name: str) -> list[tuple]:
    from server.code.api.models_symbol import CodeCallersInput
    from server.code.app.symbol import handle_code_callers
    from server.core.errors import NotFoundError

    try:
        out = await handle_code_callers(
            CodeCallersInput(org=cfg.org, namespace=cfg.namespace, name=name)
        )
    except NotFoundError as e:
        return [("not found", e.message)]
    return sorted((e.from_symbol, e.path, e.line, e.edge_kind, e.confidence) for e in out.edges)


async def test_a_branch_built_from_its_base_answers_as_the_same_head_built_in_full(
    env, capsys
) -> None:
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=("src/old.py",))
    await _build_full(repo, base, main_sha)
    started = time.monotonic()
    await _build_full(repo, full, feat_sha)
    full_s = time.monotonic() - started

    started = time.monotonic()
    steps = await _build_from_base(repo, seeded, base, feat_sha)
    sibling_s = time.monotonic() - started
    with capsys.disabled():
        print(
            f"\nbuild times on the fixture: full {full_s:.2f} s, from the nearest sibling "
            f"{sibling_s:.2f} s ({len(_BASE) + len(_BRANCH)} files, small enough that the "
            "copy and the heal's fixed costs show)"
        )

    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("base", "") == base.namespace
    ch = get_client()
    for table, cols in _KEYS.items():
        assert await _rows(ch, table, seeded, cols) == await _rows(ch, table, full, cols), table
    assert await _chunks(ch, seeded) == await _chunks(ch, full)
    for name in ("helper", "other", "fresh", "retired", "other_k"):
        assert await _callers(seeded, name) == await _callers(full, name), name
    seeded_map, full_map = await _test_map(ch, seeded), await _test_map(ch, full)
    assert seeded_map == full_map
    assert {("src/lib.py", "tests/test_lib.py"), ("src/new.py", "tests/test_new.py")} <= {
        (src, test) for src, test, *_ in seeded_map
    }
    # The fixture's cases are in the answer, not vacuous.
    assert await _callers(seeded, "fresh") != []
    assert await _rows(ch, "code_files", seeded, "path", "AND path = 'src/old.py'") == []
    # `code_test_facets` is keyed on the file's own path, and the base's rows for it
    # are copied: a path the branch no longer has loses them as it loses its chunks
    # and its file row, so the seeded answer holds none the full build does not.
    facet_cols, where = "facet_kind, name", "AND path = 'src/old.py'"
    assert await _rows(ch, "code_test_facets", base, facet_cols, where) != []
    assert await _rows(ch, "code_test_facets", seeded, facet_cols, where) == []
    declined = await _rows(ch, "code_call_sites_unresolved", seeded, "path, callee_name")
    assert ("src/c.py", "retired") in declined
    # A chunk the base also holds keeps the base's id, the moved one included: the
    # branch computes ids with the base's seed.
    base_ids = dict(
        ((p, s, h), i)
        for p, s, h, i in await _rows(
            ch, "code_chunks", base, "path, scope, content_hash, chunk_id"
        )
    )
    kept = [
        (p, s, i == base_ids[(p, s, h)])
        for p, s, h, i in await _rows(
            ch, "code_chunks", seeded, "path, scope, content_hash, chunk_id"
        )
        if (p, s, h) in base_ids
    ]
    assert any(p == "src/lib.py" for p, *_ in kept), kept
    assert all(same for *_, same in kept), kept
    assert (await seed_state.body(seeded.org, seeded.namespace)).get(
        "chunk_id_seed", ""
    ) == base.namespace


async def test_a_base_written_to_during_the_copy_is_copied_again(env, monkeypatch) -> None:
    from server.code.app.index import gitrepo, seed, seed_state
    from server.code.app.index.ingest import ingest_file
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.embedding.embedder import get_embedder

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, _BASE)
    await _build_full(repo, base, main_sha)
    _git(work, "checkout", "-q", "-b", "feat")
    late = _commit(work, {"src/lib.py": _BASE["src/lib.py"] + b"\n\ndef late():\n    return 5\n"})
    real_copy = CodeRepo.seed_copy_table
    copies: list[str] = []

    async def copy_and_write(self: Any, t: Any, org: str, base_ns: str, target: str) -> int:
        copies.append(t.table)
        if t.table == "loom.code_symbols" and copies.count(t.table) == 1:
            # A heal of the base lands between the manifest and the graph copies.
            await ingest_file(
                repo,
                base.org,
                base.namespace,
                path="src/lib.py",
                source=await gitrepo.show_file(base.git_dir, late, "src/lib.py"),
                commit_sha=late,
                embedding_model=get_embedder().model_name,
                embedder=get_embedder(),
            )
        return await real_copy(self, t, org, base_ns, target)

    monkeypatch.setattr(CodeRepo, "seed_copy_table", copy_and_write)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    await seed_state.advance(
        seeded.org,
        seeded.namespace,
        seed.COPY,
        expect=(seed.CHOOSE,),
        base=base.namespace,
        chunk_id_seed=base.namespace,
    )
    assert await seed.copy(repo, seeded, base) == ""

    assert copies.count("loom.code_files") == 2
    ch = get_client()
    for table, cols in _KEYS.items():
        assert await _rows(ch, table, seeded, cols) == await _rows(ch, table, base, cols), table
    assert ("src/lib.py",) in await _rows(
        ch, "code_symbols", seeded, "path", "AND qualified_name LIKE '%late'"
    )


async def test_a_base_that_has_no_index_yet_is_refused_then_built_in_full(env, monkeypatch) -> None:
    from server.code.app import branch_base
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.core.errors import ValidationError

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, _BASE)
    await repo.set_state(base.org, base.namespace, "bootstrap_stage", "indexing")

    async def registry_read(force: bool = False) -> None:
        return None

    monkeypatch.setattr(branch_base, "refresh_db_repos", registry_read)
    with pytest.raises(ValidationError) as refused:
        await branch_base.seed_bases(seeded, base.namespace, restricted=False)
    assert refused.value.extra["code"] == "BASE_NOT_READY"
    assert "no index yet" in refused.value.message

    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    assert await seed.build_step(seeded, repo, main_sha, result=CodeIngestResult()) is None
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("phase") == "done"
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == ""


async def test_the_default_base_is_the_sibling_whose_files_differ_least(env) -> None:
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=("src/old.py",))
    await _build_full(repo, base, main_sha)
    # `full` indexes the branch head itself: no file differs.
    await _build_full(repo, full, feat_sha)

    await seed.offer(seeded.org, seeded.namespace, [base.namespace, full.namespace])
    with git_text_source(seeded.git_dir, feat_sha):
        await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())

    assert (await seed_state.body(seeded.org, seeded.namespace)).get("base", "") == full.namespace


class _Killed(BaseException):
    """The worker dies: nothing after this point runs, no handler catches it."""


async def _resume(repo: Any, cfg: Any, head: str) -> list[dict[str, Any]]:
    """The first-index leg's calls on a build already under way, until it is built."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    steps: list[dict[str, Any]] = []
    for _ in range(10):
        result = CodeIngestResult()
        with git_text_source(cfg.git_dir, head):
            progress = await seed.build_step(cfg, repo, head, result=result)
        assert progress is not None, "the build fell back to a full build"
        assert result.errors == []
        steps.append(progress)
        if progress["stage"] != "indexing":
            return steps
    raise AssertionError(f"not built in ten calls: {steps}")


async def _branch_and_base(repo: Any, entries: Any, work: Path) -> str:
    """The base built at main, the same branch head built in full; the branch head."""
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=("src/old.py",))
    await _build_full(repo, entries["base"], main_sha)
    await _build_full(repo, entries["full"], feat_sha)
    return feat_sha


async def _assert_parity(repo: Any, seeded: Any, full: Any) -> None:
    """The branch equals the same head built in full, and owes no dependents step."""
    from server.code.app.index import dependents
    from server.core.ch import get_client

    ch = get_client()
    for table, cols in _KEYS.items():
        assert await _rows(ch, table, seeded, cols) == await _rows(ch, table, full, cols), table
    for name in ("helper", "other", "fresh", "retired", "other_k"):
        assert await _callers(seeded, name) == await _callers(full, name), name
    assert await dependents.read_owed(repo, seeded.org, seeded.namespace) == {}


async def test_a_build_killed_between_a_heal_and_its_dependents_runs_them_on_its_next_call(
    env, monkeypatch
) -> None:
    from server.code.app.index import reconcile, seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(reconcile, "resolve_heal_dependents", killed)
        with git_text_source(seeded.git_dir, feat_sha), pytest.raises(_Killed):
            await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
    ch = get_client()
    # The heal's rows are durable; the unchanged caller of its new definition is not
    # re-resolved yet.
    assert ("src/new.py",) in await _rows(
        ch, "code_symbols", seeded, "path", "AND qualified_name LIKE '%fresh'"
    )
    declined = await _rows(ch, "code_call_sites_unresolved", seeded, "path, callee_name")
    assert ("src/b.py", "fresh") in declined
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == ""

    steps = await _resume(repo, seeded, feat_sha)

    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await _callers(seeded, "fresh") != [], "the next call binds the caller's declined site"
    await _assert_parity(repo, seeded, full)


async def test_a_build_whose_dependents_step_fails_runs_it_again_before_it_finishes(
    env, monkeypatch
) -> None:
    from server.code.app.index import dependents, seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])

    async def down(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("ch down")

    failed = CodeIngestResult()
    with monkeypatch.context() as m:
        m.setattr(dependents, "run_for_commit", down)
        with git_text_source(seeded.git_dir, feat_sha):
            progress = await seed.build_step(seeded, repo, feat_sha, result=failed)
    assert any("dependents: RuntimeError" in e for e in failed.errors)
    assert progress is not None and progress["stage"] == "indexing", (
        "a build does not finish over a dependents step it still owes"
    )
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == ""

    steps = await _resume(repo, seeded, feat_sha)

    assert steps[-1]["stage"] in ("ready", "embedding")
    await _assert_parity(repo, seeded, full)


_MANY = {f"src/m{i}.py": f"def f{i}():\n    return {i}\n".encode() for i in range(20)}


async def _seed_offer(
    env: Any,
    edit: dict[str, bytes],
    *,
    gone: tuple[str, ...] = (),
    also: dict[str, bytes] | None = None,
) -> Any:
    """A 20-file base (plus the files of `also`) built in full, a branch editing `edit`
    (and dropping `gone`), and the first call of the build from the base: its progress
    (None: the full build)."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, {**_MANY, **(also or {})})
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, edit, gone=gone)
    await _build_full(repo, base, main_sha)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    with git_text_source(seeded.git_dir, feat_sha):
        return await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())


async def _full_reason(env: Any) -> str:
    """Why the branch took the full build, as `seed._give_up` records it."""
    _repo, entries, _work = env
    doc = await seed_state.body(entries["seeded"].org, entries["seeded"].namespace)
    return str(doc.get("full") or "")


async def test_the_seed_distance_defaults_to_a_tenth_of_the_files() -> None:
    from server.settings import settings

    assert settings.code_seed_max_differing_share == 0.10


async def test_a_branch_a_few_files_from_its_base_is_seeded(env, monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_seed_max_differing_share", 0.10)
    edit = {"src/m3.py": b"def f3():\n    return 33\n"}  # 1 of 20 files differs
    assert await _seed_offer(env, edit) is not None
    repo, entries, _work = env
    seeded = entries["seeded"]
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("base", "") == (
        entries["base"].namespace
    )


async def test_files_ingest_refuses_do_not_count_as_differing(env, monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_seed_max_differing_share", 0.10)
    repo, entries, _work = env
    # binary files, which ingest refuses: no row of the base, though both trees hold them
    refused = {f"src/blob{i}.bin": bytes([137, 80, 78, 71, 0, i]) for i in range(30)}
    edit = {"src/m3.py": b"def f3():\n    return 33\n"}  # 1 of 50 files differs
    assert await _seed_offer(env, edit, also=refused) is not None
    seeded = entries["seeded"]
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("base", "") == (
        entries["base"].namespace
    )


async def test_a_branch_far_from_its_base_takes_the_full_build_and_records_why(
    env, monkeypatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_seed_max_differing_share", 0.10)
    edit = {f"src/m{i}.py": f"def f{i}():\n    return -{i}\n".encode() for i in range(6)}
    assert await _seed_offer(env, edit) is None  # 6 of 20 files differ
    repo, entries, _work = env
    seeded = entries["seeded"]
    why = await _full_reason(env)
    assert entries["base"].namespace in why and "6 of 20" in why, why
    assert "code_seed_max_differing_share" in why, why
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("base", "") == ""
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("chunk_id_seed", "") == ""


async def test_a_share_of_zero_turns_seeding_off(env, monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_seed_max_differing_share", 0.0)
    assert await _seed_offer(env, {"src/m3.py": b"def f3():\n    return 33\n"}) is None
    assert "code_seed_max_differing_share" in await _full_reason(env)


async def test_a_share_of_one_seeds_whatever_the_distance(env, monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_seed_max_differing_share", 1.0)
    # no file of the branch is a file of the base
    edit = {f"src/n{i}.py": f"def g{i}():\n    return {i}\n".encode() for i in range(20)}
    assert await _seed_offer(env, edit, gone=tuple(_MANY)) is not None


# --- a base that is busy: its owed state is carried, not refused ---------------------


async def _commits(work: Path) -> tuple[str, str, str]:
    """main (the base files), one commit later main adds `src/new.py`, and the branch
    cut from the first commit (the branch files, `src/old.py` gone; its `src/new.py` is
    the same blob as main's second commit)."""
    main_sha = _commit(work, _BASE)
    mid_sha = _commit(work, {"src/new.py": _BRANCH["src/new.py"]})
    _git(work, "checkout", "-q", "-b", "feat", main_sha)
    return main_sha, mid_sha, _commit(work, _BRANCH, gone=("src/old.py",))


async def _ingest_at(repo: Any, cfg: Any, sha: str, path: str, source: bytes | None = None) -> None:
    """One file written to the namespace the way a commit's ingest writes it: no
    dependents step."""
    from server.code.app.index import gitrepo
    from server.code.app.index.ingest import ingest_file
    from server.embedding.embedder import get_embedder

    await ingest_file(
        repo,
        cfg.org,
        cfg.namespace,
        path=path,
        source=source if source is not None else await gitrepo.show_file(cfg.git_dir, sha, path),
        commit_sha=sha,
        embedding_model=get_embedder().model_name,
        embedder=get_embedder(),
    )


async def _assert_same_as_full(repo: Any, seeded: Any, full: Any) -> None:
    """The branch holds what the same head built in full holds: files, chunks,
    symbols, edges, declined sites, caller guards, test facets, the test map and the
    callers, and owes nothing."""
    from server.code.app.index import dependents
    from server.core.ch import get_client

    ch = get_client()
    for table, cols in _KEYS.items():
        assert await _rows(ch, table, seeded, cols) == await _rows(ch, table, full, cols), table
    assert await _chunks(ch, seeded) == await _chunks(ch, full)
    for name in ("helper", "other", "fresh", "retired", "other_k"):
        assert await _callers(seeded, name) == await _callers(full, name), name
    assert await _test_map(ch, seeded) == await _test_map(ch, full)
    assert await dependents.read_owed(repo, seeded.org, seeded.namespace) == {}
    assert (await dependents.read_pending(repo, seeded.org, seeded.namespace))[0] == []
    assert await _callers(seeded, "fresh") != [], "the caller of the branch's new definition binds"


async def _busy_build(env: Any, feat_sha: str) -> list[dict[str, Any]]:
    """The branch built from the base the test left busy, and the same head in full."""
    repo, entries, _work = env
    await _build_full(repo, entries["full"], feat_sha)
    steps = await _build_from_base(repo, entries["seeded"], entries["base"], feat_sha)
    assert steps[-1]["stage"] in ("ready", "embedding")
    assert (await seed_state.body(entries["seeded"].org, entries["seeded"].namespace)).get(
        "base", ""
    ) == (entries["base"].namespace)
    return steps


async def test_a_base_with_queued_dependents_seeds_a_branch_that_drains_them(env) -> None:
    from server.code.app.index.dependents import read_pending, write_pending

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha, mid_sha, feat_sha = await _commits(work)
    await _build_full(repo, base, main_sha)
    # A commit landed `src/new.py`; the queue still holds the file that names its `fresh`.
    await _ingest_at(repo, base, mid_sha, "src/new.py")
    await repo.set_state(base.org, base.namespace, "git_head", mid_sha)
    await write_pending(repo, base.org, base.namespace, ["src/b.py"], head=mid_sha)

    await _busy_build(env, feat_sha)

    await _assert_same_as_full(repo, seeded, entries["full"])
    # The base keeps its own queue: the copy reads it, it does not consume it.
    assert (await read_pending(repo, base.org, base.namespace))[0] == ["src/b.py"]


async def test_a_base_that_owes_a_dependents_step_seeds_a_branch_that_runs_it(env) -> None:
    from server.code.app.index import dependents

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha, mid_sha, feat_sha = await _commits(work)
    await _build_full(repo, base, main_sha)
    # A reconcile of the base recorded `src/new.py` (no symbols yet), wrote it, and died.
    await dependents.owe(repo, base.org, base.namespace, {"src/new.py": []})
    await _ingest_at(repo, base, mid_sha, "src/new.py")
    await repo.set_state(base.org, base.namespace, "git_head", mid_sha)

    await _busy_build(env, feat_sha)

    await _assert_same_as_full(repo, seeded, entries["full"])
    assert await dependents.read_owed(repo, base.org, base.namespace) == {"src/new.py": []}


async def test_a_base_that_owes_its_second_edge_pass_seeds_a_branch_that_runs_it(env) -> None:
    from server.code.app.index import seed

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha, _mid_sha, feat_sha = await _commits(work)
    await _build_full(repo, base, main_sha, second_pass=False)
    await repo.set_state(base.org, base.namespace, seed._EDGES_OWED_KEY, "first-backfill")

    await _busy_build(env, feat_sha)

    await _assert_same_as_full(repo, seeded, full)
    # The branch ran the pass: it no longer owes it. The base still does.
    assert await repo.get_state(seeded.org, seeded.namespace, seed._EDGES_OWED_KEY) == ""
    assert await repo.get_state(base.org, base.namespace, seed._EDGES_OWED_KEY) == "first-backfill"


async def test_a_base_with_files_left_to_heal_seeds_a_branch_that_heals_them(env) -> None:
    import json

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha, _mid_sha, feat_sha = await _commits(work)
    # `src/c.py` was never indexed; `src/a.py` holds the rows of an older blob.
    await _build_full(repo, base, main_sha, skip=("src/c.py",))
    await _ingest_at(
        repo,
        base,
        main_sha,
        "src/a.py",
        b"from lib import helper\n\n\ndef run_a():\n    return 0\n",
    )
    await repo.set_state(
        base.org,
        base.namespace,
        "reconcile",
        "1",
        detail=json.dumps({"stale": 1, "missing": 1, "unindexable": {}}),
    )

    await _busy_build(env, feat_sha)

    await _assert_same_as_full(repo, seeded, entries["full"])
    assert ("src/c.py",) in await _rows(await _ch(), "code_files", seeded, "path")


async def _ch() -> Any:
    from server.core.ch import get_client

    return get_client()


async def test_a_base_in_a_stamp_migration_seeds_a_branch_that_continues_it(
    env, monkeypatch
) -> None:
    import json

    from server.code.app.index import ingest_pass as w
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.code.domain.extract.extractor_stamp import STAGES, extractor_stamp, stage_stamps
    from server.settings import settings

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha, _mid_sha, feat_sha = await _commits(work)
    await _build_full(repo, base, main_sha)
    # The base is three files into a migration to the running extractor, in path order.
    await repo.set_state(
        base.org,
        base.namespace,
        "extractor_stamp",
        "old-stamp",
        detail=json.dumps(
            {"target": extractor_stamp(), "cursor": 3, "total": 7, "through": "src/changed.py"}
        ),
    )
    for s in STAGES:
        await repo.set_state(base.org, base.namespace, f"extractor_stamp_{s}", f"old-{s}")

    await _busy_build(env, feat_sha)

    row = (await repo.all_state(seeded.org, seeded.namespace))["extractor_stamp"]
    assert row["value"] == "old-stamp", "the branch is as migrated as its base"
    assert json.loads(row["detail"])["through"] == "src/changed.py"
    assert await repo.get_state(seeded.org, seeded.namespace, "extractor_stamp_chunk") == (
        "old-chunk"
    )
    # The branch's own migration pass goes on after the cursor, then converges.
    monkeypatch.setattr(settings, "code_extractor_rechunk_per_pass", 2)
    for _ in range(10):
        await w._maybe_rechunk(repo, seeded, feat_sha, CodeIngestResult())
        row = (await repo.all_state(seeded.org, seeded.namespace))["extractor_stamp"]
        if row["value"] == extractor_stamp():
            break
        walk = json.loads(row["detail"])
        if "chunk" in walk["stages"]:  # the edge walk that follows starts again at the first path
            assert walk["through"] > "src/changed.py"
    assert row["value"] == extractor_stamp()
    stages = stage_stamps()
    for s in STAGES:
        assert (
            await repo.get_state(seeded.org, seeded.namespace, f"extractor_stamp_{s}")
            == (stages[s])
        )
    await _assert_same_as_full(repo, seeded, full)


async def test_a_branch_that_takes_the_full_build_after_the_copy_keeps_none_of_the_base_state(
    env,
) -> None:
    import json

    from server.code.app.index import dependents, seed, seed_state

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha, _mid_sha, _feat_sha = await _commits(work)
    await _build_full(repo, base, main_sha)
    await dependents.write_pending(repo, base.org, base.namespace, ["src/b.py"], head=main_sha)
    await dependents.owe(repo, base.org, base.namespace, {"src/a.py": []})
    await repo.set_state(base.org, base.namespace, seed._EDGES_OWED_KEY, "workers")
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    await seed_state.advance(
        seeded.org,
        seeded.namespace,
        seed.COPY,
        expect=(seed.CHOOSE,),
        base=base.namespace,
        chunk_id_seed=base.namespace,
    )
    assert await seed.copy(repo, seeded, base) == ""
    state = await repo.all_state(seeded.org, seeded.namespace)
    assert state["dependents_pending"]["value"] == "1" and "extractor_stamp" in state

    await seed._give_up(repo, seeded, "a full build is under way")

    state = await repo.all_state(seeded.org, seeded.namespace)
    assert (state.get("dependents_pending") or {}).get("value", "") in ("", "0")
    assert not json.loads((state.get("dependents_owed") or {}).get("detail") or "{}").get("paths")
    assert (state.get(seed._EDGES_OWED_KEY) or {}).get("value", "") == ""
    assert (state.get("extractor_stamp") or {}).get("value", "") == ""


async def test_a_file_the_heal_cannot_index_leaves_none_of_the_bases_payload(
    env, monkeypatch
) -> None:
    """The ingest that fails writes the target's blob, the target's commit and an
    `index_error` on a row whose chunks failed: the reconcile reads the file as current,
    so the base's chunks and symbols for it would publish under the branch's head and the
    spent-path tombstone never fires. The batch retires that file's copied payload and
    keeps its error row; the rest of the copy is built on. The row it keeps is not a file a
    second edge pass can bind: selected there, it would be re-extracted, fail the same way
    and be owed again by every pass that runs."""
    from server.code.app.index import dependents, ingest_chunks, seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=("src/old.py",))
    await _build_full(repo, base, main_sha)
    await _build_full(repo, full, feat_sha)
    ch = get_client()
    # The base the copy reads holds the file's chunks and symbols: they are what would
    # publish under the branch's head.
    assert await _rows(ch, "code_chunks", base, "path", "AND path = 'src/changed.py'")
    assert await _rows(ch, "code_symbols", base, "path", "AND path = 'src/changed.py'")

    real = ingest_chunks._chunks_for

    def _chunks_for(*args: Any, **kwargs: Any) -> Any:
        if "src/changed.py" in args:
            raise RuntimeError("a table this deep overflows the chunker")
        return real(*args, **kwargs)

    inside: list[bool] = []
    passed: list[str] = []
    edges_phase, reextract = seed._edges_phase, dependents.reextract_paths

    async def edges_phase_spy(*args: Any, **kwargs: Any) -> int:
        inside.append(True)
        try:
            return await edges_phase(*args, **kwargs)
        finally:
            inside.pop()

    async def reextract_spy(repo_: Any, org: str, ns: str, paths: list[str], **kwargs: Any) -> Any:
        if inside:
            passed.extend(paths)
        return await reextract(repo_, org, ns, paths, **kwargs)

    monkeypatch.setattr(ingest_chunks, "_chunks_for", _chunks_for)
    monkeypatch.setattr(seed, "_edges_phase", edges_phase_spy)
    monkeypatch.setattr(dependents, "reextract_paths", reextract_spy)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    with git_text_source(seeded.git_dir, feat_sha):
        step = await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())

    assert step is not None and step["stage"] != "indexing", "the branch is built, not abandoned"
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha
    assert "src/changed.py" not in passed, "the row with the error is not a pass's to bind"
    assert {"src/lib.py", "src/new.py"} <= set(passed), passed
    # None of the base's payload for the file is live under the branch's head.
    assert await _rows(ch, "code_chunks", seeded, "path", "AND path = 'src/changed.py'") == []
    assert await _rows(ch, "code_symbols", seeded, "path", "AND path = 'src/changed.py'") == []
    (row,) = await _rows(
        ch, "code_files", seeded, "path, index_error, indexed_commit", "AND path = 'src/changed.py'"
    )
    assert row[1], "the error row a file it cannot index stops at is still there"
    assert row[2] == feat_sha
    # The files the heal could index are the full build's, on the same head.
    seeded_other = {p for (p,) in await _rows(ch, "code_chunks", seeded, "path")}
    assert {"src/lib.py", "src/new.py"} <= seeded_other
    assert "src/old.py" not in seeded_other


class _StoppedAfterTheErrorRow(Exception):
    """A call that died between the ingest's error row and the retire it owes."""


async def test_a_build_that_stops_between_its_error_row_and_the_retire_leaves_no_payload(
    env, monkeypatch
) -> None:
    """The batch retires a failed file's copied payload in the call that wrote the error:
    the chunk rows of every model first (`seed_retire_chunks`), then the symbols and the
    graph (`ingest.tombstone_file`). A call that stops before the retire leaves the row
    above the copy's mark naming the head and the chunks and symbols still the copy's,
    and the resume does not heal the file again: the error row makes the reconcile read
    it as current. The rows say what is owed, so the resume settles it before its first
    batch — chunks, symbols and a manifest row that keeps the error over the target's
    blob."""
    from server.code.app.index import ingest_chunks, seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=("src/old.py",))
    await _build_full(repo, base, main_sha)

    real_chunks = ingest_chunks._chunks_for
    real_retire = type(repo).seed_retire_chunks
    stopped: list[str] = []

    def _chunks_for(*args: Any, **kwargs: Any) -> Any:
        if "src/changed.py" in args:
            raise RuntimeError("a table this deep overflows the chunker")
        return real_chunks(*args, **kwargs)

    async def _retire_once(self_: Any, org: str, ns: str, paths: list[str], **kwargs: Any) -> Any:
        # The heal's pre-pass retire is bounded by the copy mark; `_retire_payload`'s is not.
        if kwargs.get("max_version") is None and not stopped:
            stopped.extend(paths)
            raise _StoppedAfterTheErrorRow("the call died before the retire")
        return await real_retire(self_, org, ns, paths, **kwargs)

    monkeypatch.setattr(ingest_chunks, "_chunks_for", _chunks_for)
    monkeypatch.setattr(type(repo), "seed_retire_chunks", _retire_once)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    with git_text_source(seeded.git_dir, feat_sha):
        with pytest.raises(_StoppedAfterTheErrorRow):
            await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())

    ch = get_client()
    assert stopped == ["src/changed.py"], stopped
    assert await _rows(ch, "code_chunks", seeded, "path", "AND path = 'src/changed.py'")
    assert await _rows(ch, "code_symbols", seeded, "path", "AND path = 'src/changed.py'")

    # The resume is a later call: the retire is owed by the rows, not by the call that died.
    monkeypatch.setattr(type(repo), "seed_retire_chunks", real_retire)
    with git_text_source(seeded.git_dir, feat_sha):
        step = await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
    assert step is not None and step["stage"] != "indexing", "the branch is built"
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha
    assert await _rows(ch, "code_chunks", seeded, "path", "AND path = 'src/changed.py'") == []
    assert await _rows(ch, "code_symbols", seeded, "path", "AND path = 'src/changed.py'") == []
    (row,) = await _rows(
        ch,
        "code_files",
        seeded,
        "path, index_error, indexed_commit, blob_sha",
        "AND path = 'src/changed.py'",
    )
    assert row[1], "the error row a full build also stops at is still there"
    assert row[2] == feat_sha
    assert row[3], "the row names the target's blob, not the copy's"


async def test_a_branch_an_n_minus_one_replica_built_in_full_keeps_no_seed_state(env) -> None:
    """N seeds the branch; an N-1 replica then indexes its head in full. It reads no seed
    row, so the base's rows for a path the head dropped stay under its manifest, and it
    writes no clear: the seed stays armed over rows computed under the namespace's own
    name. The pass reads the head and the seed cursor together and settles that residue
    there, its reconcile retires what the copy left, N's next build is the full build, and
    nothing of the seed outlives it."""
    from server.code.app.index import id_seed, ingest_pass, seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha, _mid_sha, feat_sha = await _commits(work)
    await _build_full(repo, base, main_sha)
    await _build_full(repo, full, feat_sha)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    # What `_choose` records with the choice: the copy inherits the base's chunk-id seed, and
    # the document is at the copy step (the test skips `_choose`, and a document left at
    # `choose` would be a state the seed refresh deliberately leaves alone).
    await seed_state.advance(
        seeded.org,
        seeded.namespace,
        seed.COPY,
        expect=(seed.CHOOSE,),
        base=base.namespace,
        chunk_id_seed=base.namespace,
    )
    assert await seed.copy(repo, seeded, base) == ""
    ch = get_client()
    # The copy carried the base's rows for a path this branch's head dropped.
    assert await _rows(ch, "code_chunks", seeded, "path", "AND path = 'src/old.py'")

    # N-1: the head built in full by a replica that reads no seed row and writes no clear —
    # its finish is the head and the stamps, and the seed it never read stays armed.
    await _build_full(repo, seeded, feat_sha)
    doc = await seed_state.body(seeded.org, seeded.namespace)
    assert doc.get("chunk_id_seed") == base.namespace, "still armed"
    assert doc.get("phase") == seed.COPY, "with its phase"

    # The pass reads the seed rows and the head in one go: a namespace that carries both
    # was finished by a build that is not the seed's, and its seed state goes there.
    await id_seed.refresh(repo)
    doc = await seed_state.body(seeded.org, seeded.namespace)
    assert doc.get("phase") == "done" and not (
        {"chunk_id_seed", "carried_from", "copy_mark"} & set(doc)
    )
    await ingest_pass._maybe_reconcile(repo, seeded, feat_sha, CodeIngestResult())
    assert await _rows(ch, "code_chunks", seeded, "path", "AND path = 'src/old.py'") == []
    assert await _rows(ch, "code_symbols", seeded, "path", "AND path = 'src/old.py'") == []

    # N resumes: the seed cursor is empty, so the branch takes the full build.
    assert await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult()) is None
    await _build_full(repo, seeded, feat_sha)
    await ingest_pass._maybe_reconcile(repo, seeded, feat_sha, CodeIngestResult())
    assert await _rows(ch, "code_chunks", seeded, "path", "AND path = 'src/old.py'") == []
    doc = await seed_state.body(seeded.org, seeded.namespace)
    assert not ({"chunk_id_seed", "carried_from", "copy_mark"} & set(doc))
    await _assert_same_as_full(repo, seeded, full)


async def test_the_files_the_heal_indexed_get_the_second_edge_pass(env, monkeypatch) -> None:
    """The full build binds every file again once the name table is whole; a base that
    finished its own pass owes none, and the branch gives one to what its heal indexed."""
    from server.code.app.index import dependents, seed

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha, _mid_sha, feat_sha = await _commits(work)
    await _build_full(repo, base, main_sha)

    inside: list[bool] = []
    passed: list[str] = []
    edges_phase, reextract = seed._edges_phase, dependents.reextract_paths

    async def edges_phase_spy(*args: Any, **kwargs: Any) -> int:
        inside.append(True)
        try:
            return await edges_phase(*args, **kwargs)
        finally:
            inside.pop()

    async def reextract_spy(repo_: Any, org: str, ns: str, paths: list[str], **kwargs: Any) -> Any:
        if inside:
            passed.extend(paths)
        return await reextract(repo_, org, ns, paths, **kwargs)

    monkeypatch.setattr(seed, "_edges_phase", edges_phase_spy)
    monkeypatch.setattr(dependents, "reextract_paths", reextract_spy)
    await _build_from_base(repo, seeded, base, feat_sha)

    healed = {"src/lib.py", "src/changed.py", "src/new.py", "tests/test_new.py"}
    assert set(passed) == healed, passed


async def test_a_branch_whose_source_advances_during_its_build_is_published_at_one_commit(
    env, monkeypatch
) -> None:
    """The branch moves after its heal, while the build waits on its dependents: the call
    that finishes it runs at the new head, and the branch is published at that head with
    every file at that head's blob (not the new git_head over the files of the old one)."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha = _commit(work, _BASE)
    await _build_full(repo, base, main_sha)
    _git(work, "checkout", "-q", "-b", "feat")
    first = _commit(work, _BRANCH, gone=("src/old.py",))
    real_drain = seed._drain_phase
    calls: list[int] = []

    async def cut_once(*a: Any, **k: Any) -> int:
        calls.append(1)
        left = await real_drain(*a, **k)
        return 1 if len(calls) == 1 else left  # the pass budget stops the first call here

    monkeypatch.setattr(seed, "_drain_phase", cut_once)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    with git_text_source(seeded.git_dir, first):
        step = await seed.build_step(seeded, repo, first, result=CodeIngestResult())
    assert step is not None and step.get("partial")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == ""

    second = _commit(
        work, {"src/a.py": b"from lib import other\n\n\ndef run_a():\n    return other()\n"}
    )
    await _build_full(repo, full, second)
    steps = await _resume(repo, seeded, second)

    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == second
    await _assert_parity(repo, seeded, full)


async def test_the_parity_drill_on_a_real_repository(env, monkeypatch, capsys) -> None:
    """The parity drill on a clone of a real repository, for the two build times at a size
    the fixture cannot show. `LOOM_SEED_DRILL_GIT` is the clone, `LOOM_SEED_DRILL_BASE` and
    `LOOM_SEED_DRILL_BRANCH` the two branches, `LOOM_SEED_DRILL_PREFIXES` the comma-separated
    path prefixes to index (the whole tree by default) and `LOOM_SEED_DRILL_SHARE` the share of
    differing files up to which the branch is seeded (`code_seed_max_differing_share`, a
    tenth by default). The base is built in full, then the branch both in full
    (`_build_full`, the build `loom code backfill` runs) and from the base (the calls the
    ingest pass makes); the times are those builds' own, with no queue wait. The two answers
    must hold the same rows."""
    import dataclasses

    from server.core.ch import get_client
    from server.settings import settings

    git_dir = os.environ.get("LOOM_SEED_DRILL_GIT", "")
    if not git_dir:
        pytest.skip("LOOM_SEED_DRILL_GIT names no clone")
    base_branch = os.environ["LOOM_SEED_DRILL_BASE"]
    branch = os.environ["LOOM_SEED_DRILL_BRANCH"]
    prefixes = tuple(os.environ.get("LOOM_SEED_DRILL_PREFIXES", "").split(","))
    share = float(os.environ.get("LOOM_SEED_DRILL_SHARE", "0.1"))  # 0.1: the shipped default
    monkeypatch.setattr(settings, "code_seed_max_differing_share", share)
    repo, entries, _work = env
    for key, name in (("base", base_branch), ("seeded", branch), ("full", branch)):
        entries[key] = dataclasses.replace(
            entries[key], git_dir=git_dir, git_branch=name, path_prefixes=prefixes
        )
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    base_sha, head = (
        _git(Path(git_dir), "rev-parse", base_branch),
        _git(Path(git_dir), "rev-parse", branch),
    )

    async def build_in_full(cfg: Any, sha: str) -> float:
        started = time.monotonic()
        await _build_full(repo, cfg, sha)
        return time.monotonic() - started

    await build_in_full(base, base_sha)
    full_s = await build_in_full(full, head)
    started = time.monotonic()
    steps = await _build_from_base(repo, seeded, base, head)
    sibling_s = time.monotonic() - started

    ch = get_client()
    files = await _rows(ch, "code_files", full, "path, blob_sha")
    base_files = dict(await _rows(ch, "code_files", base, "path, blob_sha"))
    full_paths = {p for p, _ in files}
    differing = sum(1 for p, b in files if base_files.get(p) != b) + sum(
        1 for p in base_files if p not in full_paths
    )
    tables = {
        t: (await _rows(ch, t, seeded, c), await _rows(ch, t, full, c)) for t, c in _KEYS.items()
    }
    seen = {t: ({repr(r) for r in x}, {repr(r) for r in y}) for t, (x, y) in tables.items()}
    unlike = {t: len(x ^ y) for t, (x, y) in seen.items()}
    with capsys.disabled():
        print(
            f"\nparity drill {git_dir}: {base_branch} -> {branch}, {len(files)} files indexed, "
            f"{differing} differ; full build {full_s:.1f} s, from the nearest sibling "
            f"{sibling_s:.1f} s; rows that differ from the full build: "
            + ", ".join(f"{t} {n}" for t, n in unlike.items())
        )
    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == head
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("base", "") == base.namespace
    # What a full build reads in the order of the tree, a branch healed against the finished
    # name table can read better: an edge's confidence, a facet that names a file read later.
    # Two full builds of one head differ in the same way, so only these are not compared
    # exactly: every edge is there with the same ends, and every facet the full build holds.
    for table in ("code_files", "code_symbols", "code_call_sites_unresolved", "code_caller_guards"):
        assert tables[table][0] == tables[table][1], table
    assert [r[:-1] for r in tables["code_edges"][0]] == [r[:-1] for r in tables["code_edges"][1]]
    assert seen["code_test_facets"][1] <= seen["code_test_facets"][0]
    assert await _chunks(ch, seeded) == await _chunks(ch, full)
    assert await _test_map(ch, seeded) == await _test_map(ch, full)


async def test_a_file_deleted_on_the_branch_is_retired_from_every_model_table(
    env, monkeypatch
) -> None:
    """The copy fills the chunk table of every vector table, and the heal retired the
    served model's rows alone: a file the branch deleted stayed searchable through a second
    model, whose table a search that names it reads directly. Two models here: the served
    one in `code_chunks`, a second in its own table, a third label in the default table."""
    from server.core.ch import get_client
    from server.core.vectors import code_tables
    from server.settings import settings

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=("src/old.py",))
    await _build_full(repo, base, main_sha)
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        '{"second": {"table": "loom.code_chunks_prefix", "dim": 0}}',
    )
    code_tables.reset()
    ch = get_client()
    params = {"org": base.org, "ns": base.namespace}
    await ch.execute(
        "INSERT INTO loom.code_chunks_prefix (org, namespace, embedding_model, path, chunk_id,"
        " scope, kind, start_line, end_line, embedding, embedding_dim, indexed_commit)"
        " SELECT org, namespace, 'second', path, chunk_id, scope, kind, start_line, end_line,"
        " embedding, embedding_dim, indexed_commit FROM loom.code_chunks FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL",
        params,
    )
    await ch.execute(
        "INSERT INTO loom.code_chunks SELECT * REPLACE ('third' AS embedding_model)"
        " FROM loom.code_chunks FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND path = 'src/old.py' AND tombstoned_at IS NULL",
        params,
    )
    try:
        for table in ("loom.code_chunks_prefix", "loom.code_chunks"):
            assert await _model_rows(ch, table, base, "src/old.py"), table

        await _build_from_base(repo, seeded, base, feat_sha)

        for table in ("loom.code_chunks_prefix", "loom.code_chunks"):
            assert await _model_rows(ch, table, seeded, "src/old.py") == [], table
        # the files the branch kept are still there, in every table
        assert await _model_rows(ch, "loom.code_chunks_prefix", seeded, "src/a.py")
    finally:
        code_tables.reset()


async def _model_rows(ch: Any, table: str, cfg: Any, path: str) -> list[str]:
    rows = await ch.query_all(
        f"SELECT embedding_model FROM {table} FINAL WHERE org = {{org:String}}"
        " AND namespace = {ns:String} AND path = {path:String} AND tombstoned_at IS NULL",
        {"org": cfg.org, "ns": cfg.namespace, "path": path},
    )
    return sorted(str(r["embedding_model"]) for r in rows)


async def test_an_error_row_over_the_payload_an_earlier_heal_wrote_is_still_owed_cleanup(
    env,
) -> None:
    """Review 4987067283: an earlier heal of the build replaced the copy's rows of a file
    wholly (every row of every per-file table is above the copy mark), and a later
    heal's ingest wrote an error row whose verdict never landed. The rows the cleanup
    finds the file by are the live payload at any version, not only the copy's."""
    from server.code.store.index.seed_copy import seed_tables
    from server.core.ch import get_client

    repo, entries, work = env
    base = entries["base"]
    main_sha = _commit(work, _BASE)
    await _build_full(repo, base, main_sha)
    ch = get_client()
    params = {"org": base.org, "ns": base.namespace, "path": "src/changed.py"}
    row = await ch.query_one(
        "SELECT max(version) AS v FROM loom.code_files FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND path = {path:String}",
        params,
    )
    mark = int(row["v"])
    assert await repo.seed_error_payloads(base.org, base.namespace, mark) == []
    for t in seed_tables():
        if t.table == "loom.code_files":
            continue
        await ch.execute(
            f"INSERT INTO {t.table} SELECT * REPLACE ({{v:UInt64}} AS version)"
            f" FROM {t.table} FINAL WHERE org = {{org:String}} AND namespace = {{ns:String}}"
            f" AND {t.path_column} = {{path:String}} AND tombstoned_at IS NULL"
            + (f" AND {t.where}" if t.where else ""),
            {**params, "v": mark + 10},
        )
    await ch.execute(
        "INSERT INTO loom.code_files SELECT * REPLACE ('chunk: boom' AS index_error,"
        " {v:UInt64} AS version) FROM loom.code_files FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND path = {path:String} AND tombstoned_at IS NULL",
        {**params, "v": mark + 20},
    )
    assert await repo.seed_error_payloads(base.org, base.namespace, mark) == ["src/changed.py"]


_GHOST = b"def ghost_function_marker():\n    return 'ghost'\n"
_STEADY = b"def steady_function_marker():\n    return 'steady'\n"


class _StoppedAtTheManifestRow(Exception):
    """The worker dies: no handler catches it."""


async def _ghost_search(repo: Any, cfg: Any) -> list[str]:
    """The paths the lexical leg of search returns for the ghost's marker."""
    from server.code.domain.extract.tokenize import code_tokens
    from server.embedding.embedder import get_embedder

    tokens = code_tokens("ghost_function_marker")
    rows = await repo.lexical_search_chunks(
        cfg.org, cfg.namespace, get_embedder().model_name, tokens, [1.0] * len(tokens)
    )
    return sorted({str(r["path"]) for r in rows})


def _stop_at_the_manifest_row(monkeypatch: pytest.MonkeyPatch, repo: Any, path: str) -> None:
    """An ingest of `path` that dies at its `code_files` insert: its chunks and symbols are
    written, its manifest row is not."""
    real = type(repo).insert_rows

    async def _insert(self_: Any, table: str, rows: list[dict[str, Any]]) -> Any:
        if table == "code_files" and any(r.get("path") == path for r in rows):
            raise _StoppedAtTheManifestRow(path)
        return await real(self_, table, rows)

    monkeypatch.setattr(type(repo), "insert_rows", _insert)


async def test_a_base_payload_without_a_manifest_row_is_not_searchable_on_the_branch(
    env, monkeypatch
) -> None:
    """A base ingest that died after a file's chunks and symbols and before its
    `code_files` row, the file deleted by a later commit, leaves payload no manifest row
    names: the copy took it (it left out the files with an `index_error` only) and the
    branch was ready with the deleted function searchable."""
    from server.code.app.index.bootstrap import record_backfill_stamps

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    first = _commit(work, {"src/steady.py": _STEADY, "src/ghost.py": _GHOST})
    await _ingest_at(repo, base, first, "src/steady.py")
    with monkeypatch.context() as m:
        _stop_at_the_manifest_row(m, repo, "src/ghost.py")
        with pytest.raises(_StoppedAtTheManifestRow):
            await _ingest_at(repo, base, first, "src/ghost.py")
    head = _commit(work, {}, gone=("src/ghost.py",))
    await repo.set_state(base.org, base.namespace, "git_head", head)
    await record_backfill_stamps(repo, base.org, base.namespace)
    _git(work, "checkout", "-q", "-b", "feat")
    assert "src/ghost.py" in await _ghost_search(repo, base), "the base holds the orphan"

    steps = await _build_from_base(repo, seeded, base, head)

    assert steps[-1]["stage"] in ("ready", "embedding")
    assert "src/ghost.py" not in await _ghost_search(repo, seeded), (
        "the deleted function is searchable"
    )


async def test_a_heal_that_died_before_a_files_manifest_row_leaves_it_unsearchable_once_deleted(
    env, monkeypatch
) -> None:
    """The branch's own heal indexes `src/ghost.py` and dies at its `code_files` insert,
    after its chunks and symbols; the next commit deletes the file. Neither `found.gone`
    nor `found.indexed` names a path with no manifest row, so the resume published the
    branch with the deleted function searchable."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, {"src/steady.py": _STEADY})
    await _build_full(repo, base, main_sha)
    _git(work, "checkout", "-q", "-b", "feat")
    with_ghost = _commit(work, {"src/ghost.py": _GHOST})
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    with monkeypatch.context() as m:
        _stop_at_the_manifest_row(m, repo, "src/ghost.py")
        with git_text_source(seeded.git_dir, with_ghost):
            with pytest.raises(_StoppedAtTheManifestRow):
                await seed.build_step(seeded, repo, with_ghost, result=CodeIngestResult())
    assert "src/ghost.py" in await _ghost_search(repo, seeded), "the heal wrote the payload"

    head = _commit(work, {}, gone=("src/ghost.py",))
    steps = await _resume(repo, seeded, head)

    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == head
    assert "src/ghost.py" not in await _ghost_search(repo, seeded), (
        "the deleted function is searchable"
    )


async def test_a_commit_slice_left_behind_after_the_head_moved_does_not_hold_a_branch(env) -> None:
    """`CommitStream.step` writes `git_head` and clears `commit_slice` after it. A worker
    that stopped between them leaves a cursor `<old>..<head>:1` beside the published head,
    and with no later commit nothing clears it: the branch waited for a base that was
    already published (three steps in `choose`, an empty head). `branch_diff` reads the
    same row as a cursor of another base, which proves no commit under way."""
    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    old = _commit(work, {"src/steady.py": _STEADY})
    head = _commit(work, {"src/more.py": b"def more():\n    return 1\n"})
    await _build_full(repo, base, head)
    await repo.set_state(base.org, base.namespace, "commit_slice", f"{old}..{head}:1")
    _git(work, "checkout", "-q", "-b", "feat")

    steps = await _build_from_base(repo, seeded, base, head)

    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == head


async def test_every_table_a_copy_fills_is_swept_for_payload_without_a_manifest_row(
    env, monkeypatch
) -> None:
    """The sweep reads the copy's own table list (`seed_tables`, the second model's chunk
    table included), so a table added there is swept with it: one orphan row in each is
    named, a path with a manifest row is not."""
    from server.code.store.index.seed_copy import MANIFEST, seed_tables
    from server.core.ch import get_client
    from server.core.vectors import code_tables
    from server.settings import settings

    repo, entries, work = env
    base = entries["base"]
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        '{"second": {"table": "loom.code_chunks_prefix", "dim": 0}}',
    )
    code_tables.reset()
    try:
        _ingest_sha = _commit(work, {"src/steady.py": _STEADY})
        await _ingest_at(repo, base, _ingest_sha, "src/steady.py")
        ch = get_client()
        tables = [t for t in seed_tables() if t.table != MANIFEST.table]
        assert len(tables) >= 8, [t.table for t in tables]
        want = []
        for i, t in enumerate(tables):
            path = f"src/orphan_{i}.py"
            want.append(path)
            params = {"org": base.org, "ns": base.namespace, "path": path, "v": 1}
            if "chunks" in t.table:
                # a chunk row carries an embedding of the table's width: take the steady
                # file's chunk and give it the orphan's path
                await ch.execute(
                    f"INSERT INTO {t.table} (org, namespace, embedding_model, path, chunk_id,"
                    " scope, kind, start_line, end_line, embedding, embedding_dim, indexed_commit)"
                    " SELECT org, namespace, embedding_model, {path:String}, chunk_id, scope, kind,"
                    " start_line, end_line, embedding, embedding_dim, indexed_commit"
                    " FROM loom.code_chunks FINAL WHERE org = {org:String}"
                    " AND namespace = {ns:String} AND tombstoned_at IS NULL LIMIT 1",
                    params,
                )
                continue
            cols = "org, namespace, path, version" + (", tier" if "tier" in t.where else "")
            vals = "{org:String}, {ns:String}, {path:String}, {v:UInt64}" + (
                ", 'treesitter'" if "tier" in t.where else ""
            )
            await ch.execute(f"INSERT INTO {t.table} ({cols}) VALUES ({vals})", params)
        assert await repo.seed_orphan_paths(base.org, base.namespace) == sorted(want)
    finally:
        code_tables.reset()
