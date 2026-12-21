"""A new branch built from its base answers as the same head built in full.

The parity drill: a base branch is built in full and converged, a second branch is built
from it (the base's rows of the files with the same content copied, then the reconcile of the
ingest pass), and the same head is built in full under a third namespace. The two are compared
by every row: files, chunks, symbols, edges, declined sites, caller guards, test and contract
facets, the test map the graph-stats pass derives from each, and `code.callers` answers.
The fixture's branch changes a file, moves a definition's lines, adds a definition an
unchanged caller names, deletes a file whose definition another unchanged file calls, renames
a file and deletes a test. The same drill runs on a real repository when `LOOM_SEED_DRILL_GIT`
names its clone (see `test_the_parity_drill_on_a_real_repository`). Against the live
ClickHouse, a real git repository and the real ingest; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import json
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
    "src/k.cpp": b"#include <vector>\nnamespace DB {\nint k() { return other_k(); }\nint other_k() { return 1; }\n}\n",
    "tests/test_lib.py": b"from lib import helper\n\n\ndef test_helper():\n    assert helper() == 1\n",
    "src/moved.py": b"def moved_one():\n    return other()\n",
    "src/uses_moved.py": b"def run_m():\n    return moved_one()\n",
    "tests/test_gone.py": b"from old import retired\n\n\ndef test_gone():\n    assert retired() == 3\n",
    # an import through a file that re-exports another one
    "src/web/index.ts": b"export * from './shape';\n",
    "src/web/page.ts": b"import { area } from './index';\nexport const one = () => area(1);\n",
    "src/web/user.ts": b"import { area } from './index';\nexport const user = () => area(3);\n",
    "src/web/shape.ts": b"export const area = (n: number) => n * n;\n",
}
# what the branch deletes: a source file, a renamed file's old path, a test file
_GONE = ("src/old.py", "src/moved.py", "tests/test_gone.py")
_BRANCH = {
    "src/renamed.py": _BASE["src/moved.py"],
    # lines above helper move its chunk and its symbol; the content stays
    "src/lib.py": b'"""Helpers."""\n\n\ndef helper():\n    return 1\n\n\ndef other():\n    return 2\n',
    "src/changed.py": b"def changed():\n    return other()\n\n\ndef extra():\n    return helper()\n",
    # a definition the unchanged src/b.py names
    "src/new.py": b"def fresh():\n    return 4\n",
    # both ends of the import change, so the importer is indexed before its target is back
    "src/web/page.ts": b"import { area } from './index';\nexport const two = () => area(2);\n",
    "src/web/shape.ts": b"export const area = (n: number) => 2 * n;\n",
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
    from server.code.app.index.ingest_resolve import forget_index_reads
    from server.embedding.embedder import get_embedder

    model = get_embedder().model_name
    paths = sorted(
        p for p in await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes) if p not in skip
    )
    for edges_only in (False, True) if second_pass else (False,):
        forget_index_reads()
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
    "code_files": (
        "path, lang, module, content_hash, blob_sha, chunk_count, symbol_count, index_error,"
        " indexed_commit"
    ),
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
    "code_contract_facets": "facet_kind, name, path, ordinal, line, confidence",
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
    feat_sha = _commit(work, _BRANCH, gone=_GONE)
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

    assert len(steps) == 1, "a few files differ: the build is one call of the pass"
    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("base", "") == base.namespace
    ch = get_client()
    for table, cols in _KEYS.items():
        assert await _rows(ch, table, seeded, cols) == await _rows(ch, table, full, cols), table
    assert await _chunks(ch, seeded) == await _chunks(ch, full)
    for name in ("helper", "other", "fresh", "retired", "other_k", "moved_one"):
        assert await _callers(seeded, name) == await _callers(full, name), name
    seeded_map, full_map = await _test_map(ch, seeded), await _test_map(ch, full)
    assert seeded_map == full_map
    assert {("src/lib.py", "tests/test_lib.py"), ("src/new.py", "tests/test_new.py")} <= {
        (src, test) for src, test, *_ in seeded_map
    }
    # The fixture's cases are in the answer, not vacuous.
    through = "AND path = 'src/web/page.ts' AND edge_kind = 'includes'"
    includes = await _rows(ch, "code_edges", seeded, "to_qualified_name", through)
    assert includes == [("src/web/index.ts",), ("src/web/shape.ts",)]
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

    async def copy_and_write(
        self: Any,
        t: Any,
        org: str,
        base_ns: str,
        target: str,
        head: str,
        paths: list[str],
        ceiling: int,
        version: int,
    ) -> int:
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
        return await real_copy(self, t, org, base_ns, target, head, paths, ceiling, version)

    monkeypatch.setattr(CodeRepo, "seed_copy_table", copy_and_write)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    await seed_state.advance(
        seeded.org,
        seeded.namespace,
        seed.COPY,
        expect=(seed.CHOOSE,),
        head=late,
        base=base.namespace,
        chunk_id_seed=base.namespace,
    )
    assert await seed.copy(repo, seeded, base, late) == ""

    assert copies.count("loom.code_files") == 2
    ch = get_client()
    files = await _rows(ch, "code_files", seeded, "path, blob_sha")
    assert files == await _rows(ch, "code_files", base, "path, blob_sha")
    assert ("src/lib.py",) in await _rows(
        ch, "code_symbols", seeded, "path", "AND qualified_name LIKE '%late'"
    )


async def test_a_commit_of_the_base_after_the_manifest_is_compared_is_not_copied_under_the_branch(
    env, monkeypatch
) -> None:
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
    head = _commit(work, {"src/new.py": _BRANCH["src/new.py"]})
    _git(work, "checkout", "-q", "main")
    newer = _commit(work, {"src/lib.py": _BASE["src/lib.py"] + b"\n\ndef later():\n    return 5\n"})
    newer_blob = _git(work, "rev-parse", f"{newer}:src/lib.py")
    real_copy = CodeRepo.seed_copy_table
    seen: list[tuple[str, list[str], list[str]]] = []
    written = False

    async def copy_after_a_write(self: Any, t: Any, *args: Any) -> int:
        nonlocal written
        if not written:
            written = True  # the base takes a commit after the files were compared
            await ingest_file(
                repo,
                base.org,
                base.namespace,
                path="src/lib.py",
                source=await gitrepo.show_file(base.git_dir, newer, "src/lib.py"),
                commit_sha=newer,
                embedding_model=get_embedder().model_name,
                embedder=get_embedder(),
            )
        copied = await real_copy(self, t, *args)
        ch = get_client()
        blobs = [r[0] for r in await _rows(ch, "code_files", seeded, "blob_sha")]
        texts = [r[0] for r in await _rows(ch, "code_chunks", seeded, "content")]
        seen.append((t.table, blobs, texts))
        return copied

    monkeypatch.setattr(CodeRepo, "seed_copy_table", copy_after_a_write)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    await seed_state.advance(
        seeded.org,
        seeded.namespace,
        seed.COPY,
        expect=(seed.CHOOSE,),
        head=head,
        base=base.namespace,
        chunk_id_seed=base.namespace,
    )
    assert await seed.copy(repo, seeded, base, head) == ""

    assert seen
    for table, blobs, texts in seen:
        assert newer_blob not in blobs, table
        assert not any("def later" in text for text in texts), table


async def test_a_kept_file_whose_symbol_the_base_holds_for_a_file_that_stays_out_is_indexed(
    env,
) -> None:
    """Two files define `Demo::work`; the base's one row names the last one written. The
    branch removes that file: the one it keeps has the symbol in a full index, so it is
    not copied with the manifest that says it is current."""
    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    body = b"namespace Demo {\nint work() { return 1; }\n}\n"
    main_sha = _commit(work, {"src/a.cpp": body, "src/z.cpp": body})
    await _build_full(repo, base, main_sha)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, {}, gone=("src/z.cpp",))
    await _build_full(repo, full, feat_sha)

    steps = await _build_from_base(repo, seeded, base, feat_sha)

    assert steps[-1]["stage"] in ("ready", "embedding")
    from server.core.ch import get_client

    ch = get_client()
    for table in ("code_files", "code_symbols", "code_edges"):
        assert await _rows(ch, table, seeded, _KEYS[table]) == await _rows(
            ch, table, full, _KEYS[table]
        ), table
    assert await _rows(ch, "code_symbols", seeded, "path", "AND qualified_name LIKE '%work'")


async def test_a_base_whose_commit_is_not_in_its_clone_is_refused_and_the_full_index_runs(
    env, tmp_path
) -> None:
    """Each group fetches its own branches: the base can sit at a commit this clone lacks."""
    import dataclasses

    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _git(elsewhere, "init", "-q", "-b", "main")
    main_sha = _commit(elsewhere, _BASE)
    # the base was indexed from a clone that holds the commit; the one it is configured with lacks it
    await _build_full(repo, dataclasses.replace(base, git_dir=str(elsewhere / ".git")), main_sha)
    head = _commit(work, _BRANCH)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])

    result = CodeIngestResult()
    with git_text_source(seeded.git_dir, head):
        assert await seed.build_step(seeded, repo, head, result=result) is None

    assert "is not in its clone" in await _full_reason(env)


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
    feat_sha = _commit(work, _BRANCH, gone=_GONE)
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
    feat_sha = _commit(work, _BRANCH, gone=_GONE)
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
    for name in ("helper", "other", "fresh", "retired", "other_k", "moved_one"):
        assert await _callers(seeded, name) == await _callers(full, name), name
    assert await dependents.read_owed(repo, seeded.org, seeded.namespace) == {}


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
    named: bool = False,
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
    await seed.offer(seeded.org, seeded.namespace, [base.namespace], named=named)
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


async def test_a_named_base_is_copied_from_where_the_same_one_unnamed_is_too_far(
    env, monkeypatch
) -> None:
    """The limit is the automatic choice's. The branch built from the base a person named,
    over the limit, answers as the same head built in full."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    monkeypatch.setattr(settings, "code_seed_max_differing_share", 0.10)
    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    with git_text_source(seeded.git_dir, feat_sha):
        assert await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult()) is None
    assert "code_seed_max_differing_share" in await _full_reason(env)

    await seed.offer(seeded.org, seeded.namespace, [base.namespace], named=True)
    steps = await _resume(repo, seeded, feat_sha)
    assert steps[-1]["stage"] in ("ready", "embedding")
    doc = await seed_state.body(seeded.org, seeded.namespace)
    assert doc["built_from"] == base.namespace and "named" not in doc
    await _assert_parity(repo, seeded, full)


@pytest.mark.parametrize("named", [False, True])
async def test_a_share_of_zero_turns_seeding_off(env, monkeypatch, named) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_seed_max_differing_share", 0.0)
    edit = {"src/m3.py": b"def f3():\n    return 33\n"}
    assert await _seed_offer(env, edit, named=named) is None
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
    return main_sha, mid_sha, _commit(work, _BRANCH, gone=_GONE)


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


async def _assert_same_as_full(repo: Any, seeded: Any, full: Any, *, commits: bool = True) -> None:
    """The branch holds what the same head built in full holds: files, chunks,
    symbols, edges, declined sites, caller guards, test facets, the test map and the
    callers, and owes nothing. `commits=False` leaves out the commit each file was indexed
    at: a branch that went on after its build holds the commit of the build."""
    from server.code.app.index import dependents
    from server.core.ch import get_client

    ch = get_client()
    for table, cols in _KEYS.items():
        cols = cols if commits else cols.replace(", indexed_commit", "")
        assert await _rows(ch, table, seeded, cols) == await _rows(ch, table, full, cols), table
    assert await _chunks(ch, seeded) == await _chunks(ch, full)
    for name in ("helper", "other", "fresh", "retired", "other_k", "moved_one"):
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
    for _ in range(20):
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
    main_sha, _mid_sha, feat_sha = await _commits(work)
    await _build_full(repo, base, main_sha)
    await dependents.write_pending(repo, base.org, base.namespace, ["src/b.py"], head=main_sha)
    await dependents.owe(repo, base.org, base.namespace, {"src/a.py": []})
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    await seed_state.advance(
        seeded.org,
        seeded.namespace,
        seed.COPY,
        expect=(seed.CHOOSE,),
        head=feat_sha,
        base=base.namespace,
        chunk_id_seed=base.namespace,
    )
    assert await seed.copy(repo, seeded, base, feat_sha) == ""
    pending, _detail = await dependents.read_pending(repo, seeded.org, seeded.namespace)
    assert "src/b.py" in pending
    assert "extractor_stamp" in await repo.all_state(seeded.org, seeded.namespace)

    await seed._give_up(repo, seeded, "a full build is under way")

    state = await repo.all_state(seeded.org, seeded.namespace)
    assert (state.get("dependents_pending") or {}).get("value", "") in ("", "0")
    assert not json.loads((state.get("dependents_owed") or {}).get("detail") or "{}").get("paths")
    assert (state.get("extractor_stamp") or {}).get("value", "") == ""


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
    feat_sha = _commit(work, _BRANCH, gone=_GONE)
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


async def test_a_base_whose_refresh_starts_after_the_refusal_check_is_not_copied(
    env, monkeypatch
) -> None:
    """The base's refresh from A to B starts after the check that the base is settled and
    before the copy's first sample, and stops after B replaced the chunks of a file and
    before its manifest row: both samples agree, and the copy took A's manifest with B's
    chunks. A commit under way at either sample is a base that moved."""
    from server.code.app.index import seed, seed_state

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    first = _commit(work, {"src/steady.py": _STEADY})
    await _build_full(repo, base, first)
    _git(work, "checkout", "-q", "-b", "feat")
    _git(work, "checkout", "-q", "main")
    newer = b"def newer_function_marker():\n    return 'newer'\n"
    second = _commit(work, {"src/steady.py": newer})
    real, started = seed.base_refusal, []

    async def refusal_then_refresh(repo_: Any, base_: Any, cfg: Any) -> str:
        why = await real(repo_, base_, cfg)
        if not why and not started:
            started.append(1)
            await repo.set_state(base.org, base.namespace, "commit_slice", f"{first}..{second}:1")
            with monkeypatch.context() as m:
                _stop_at_the_manifest_row(m, repo, "src/steady.py")
                with pytest.raises(_StoppedAtTheManifestRow):
                    await _ingest_at(repo, base, second, "src/steady.py")
        return why

    monkeypatch.setattr(seed, "base_refusal", refusal_then_refresh)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    await seed_state.advance(
        seeded.org,
        seeded.namespace,
        seed.COPY,
        expect=(seed.CHOOSE,),
        head=first,
        base=base.namespace,
        chunk_id_seed=base.namespace,
    )

    assert await seed.copy(repo, seeded, base, first) in ("busy", "moved")

    from server.core.ch import get_client

    texts = await _rows(get_client(), "code_chunks", seeded, "content")
    assert not any("newer_function_marker" in text for (text,) in texts)


async def test_a_base_whose_heal_stopped_before_the_manifest_row_is_not_copied_for_that_file(
    env, monkeypatch
) -> None:
    """The base's manifest says A for a file whose chunks and symbols are B's, as the heal of
    the CLI leaves them when it stops at the `code_files` insert (no commit slice is written).
    The branch at A takes the file from its own tree."""
    from server.embedding.embedder import get_embedder

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    first = _commit(work, {"src/steady.py": _STEADY, "src/other.py": _GHOST})
    await _build_full(repo, base, first)
    await _build_full(repo, full, first)
    newer = b"def newer_function_marker():\n    return 'newer'\n"
    second = _commit(work, {"src/steady.py": newer})
    with monkeypatch.context() as m:
        _stop_at_the_manifest_row(m, repo, "src/steady.py")
        with pytest.raises(_StoppedAtTheManifestRow):
            await _ingest_at(repo, base, second, "src/steady.py")
    model = get_embedder().model_name
    assert await repo.seed_unsettled(base.org, base.namespace, model) == {"src/steady.py"}

    steps = await _build_from_base(repo, seeded, base, first)

    assert steps[-1]["stage"] in ("ready", "embedding")
    await _assert_same_as_full(repo, seeded, full)


async def test_a_base_whose_file_was_edited_in_part_is_copied_for_that_file(env) -> None:
    """The unchanged chunk of an edited file keeps its first commit, and the embedding
    recovery rewrites chunks with a newer version: neither leaves the file out."""
    from server.core.ch import get_client
    from server.embedding.embedder import get_embedder

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    two = b"def one():\n    return 1\n\n\ndef two():\n    return 2\n"
    first = _commit(work, {"src/two.py": two})
    await _build_full(repo, base, first)
    second = _commit(work, {"src/two.py": two.replace(b"return 2", b"return 3")})
    await _ingest_at(repo, base, second, "src/two.py")
    await repo.set_state(base.org, base.namespace, "git_head", second)
    await _build_full(repo, full, second)
    ch = get_client()
    await ch.execute(
        "INSERT INTO loom.code_chunks SELECT * REPLACE (version + 1 AS version)"
        " FROM loom.code_chunks FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND tombstoned_at IS NULL",
        {"org": base.org, "ns": base.namespace},
    )
    model = get_embedder().model_name
    assert await repo.seed_unsettled(base.org, base.namespace, model) == set()

    steps = await _build_from_base(repo, seeded, base, second)

    assert steps[-1]["stage"] in ("ready", "embedding")
    await _assert_same_as_full(repo, seeded, full, commits=False)


async def test_a_model_routed_to_its_own_table_has_its_displaced_files_repaired(
    env, monkeypatch
) -> None:
    """Two files define `Demo::work` and the active model's chunks sit in a table of their
    own: the displacement is read there, as it is in the default table."""
    from server.core.ch import get_client
    from server.core.vectors import code_tables
    from server.embedding.embedder import get_embedder
    from server.settings import settings

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    ch = get_client()
    await ch.execute("CREATE TABLE IF NOT EXISTS loom.code_chunks_routed AS loom.code_chunks")
    model = get_embedder().model_name
    monkeypatch.setattr(
        settings,
        "code_vector_tables",
        json.dumps({model: {"table": "loom.code_chunks_routed", "dim": 0}}),
    )
    code_tables.reset()
    try:
        body = b"namespace Demo {\nint work() { return 1; }\n}\n"
        main_sha = _commit(work, {"src/a.cpp": body, "src/z.cpp": body})
        await _build_full(repo, base, main_sha)
        _git(work, "checkout", "-q", "-b", "feat")
        feat_sha = _commit(work, {}, gone=("src/z.cpp",))
        await _build_full(repo, full, feat_sha)

        await _build_from_base(repo, seeded, base, feat_sha)

        assert await _rows(ch, "code_symbols", seeded, "path", "AND qualified_name LIKE '%work'")
        for table in ("code_files", "code_symbols"):
            assert await _rows(ch, table, seeded, _KEYS[table]) == await _rows(
                ch, table, full, _KEYS[table]
            ), table
    finally:
        code_tables.reset()
        await ch.execute("DROP TABLE IF EXISTS loom.code_chunks_routed")


async def test_a_base_whose_backfill_has_not_bound_its_edges_is_refused(env) -> None:
    from server.code.app.index import seed

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, _BASE)
    await _build_full(repo, base, main_sha, second_pass=False)
    assert await seed.base_refusal(repo, base, seeded) == ""
    await repo.set_state(base.org, base.namespace, seed._EDGES_OWED_KEY, "first-backfill")
    assert "edges" in await seed.base_refusal(repo, base, seeded)


async def test_a_file_whose_row_the_base_wrote_without_a_blob_is_indexed_on_the_branch(
    env,
) -> None:
    from server.code.store.index import CodeRepo

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    live = await repo.live_files_for_path(base.org, base.namespace, "src/c.py")
    await repo.insert_rows("code_files", [CodeRepo.moved_of("code_files", live[0], blob_sha="")])

    await _build_from_base(repo, seeded, base, feat_sha)

    await _assert_same_as_full(repo, seeded, full)


async def test_what_the_copy_brings_is_true_of_the_branch(env, monkeypatch) -> None:
    """Between the copy and the repair the branch is served: every row it holds is one the
    full build of its head holds too, and no edge names what the branch does not hold."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)

    async def stopped(*_a: Any, **_k: Any) -> int:
        return 1

    with monkeypatch.context() as m:
        m.setattr(seed, "_repair", stopped)
        await seed.offer(seeded.org, seeded.namespace, [base.namespace])
        await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())

    ch = get_client()
    for table in (*_KEYS, "chunks"):
        if table == "chunks":
            mine, whole = await _chunks(ch, seeded), await _chunks(ch, full)
        else:
            cols = _KEYS[table]
            mine, whole = await _rows(ch, table, seeded, cols), await _rows(ch, table, full, cols)
        # `fresh` is the branch's own: until the file that defines it is in, the caller's
        # site is declined, as in a first index that has not reached that file
        untrue = [r for r in mine if r not in whole and "fresh" not in r]
        assert untrue == [], table
        if table in ("code_files", "code_symbols", "code_edges", "chunks"):
            assert mine, f"{table}: the copy brought nothing to judge"
    paths = {p for (p,) in await _rows(ch, "code_files", seeded, "path")}
    assert paths == (set(_BASE) - set(_GONE)) - set(_BRANCH)
    bound = {p for (p,) in await _rows(ch, "code_edges", seeded, "path")}
    assert "src/a.py" not in bound, "its edges name `src/lib.py`, which differs"
    out = await _callers(seeded, "other_k")
    assert [r[0] for r in out] != [], "what is there is served while the branch is built"


async def test_a_caller_indexed_in_an_earlier_round_than_its_callee_is_bound(
    env, monkeypatch
) -> None:
    """Both differ from the base and the callee's name is the base's too, so no change of
    names says the caller is owed: the repaired files are bound again once all are in."""
    from server.settings import settings

    repo, entries, work = env
    feat_sha = await _branch_and_base(repo, entries, work)
    monkeypatch.setattr(settings, "code_ingest_round_files", 1)

    await _build_from_base(repo, entries["seeded"], entries["base"], feat_sha)

    await _assert_same_as_full(repo, entries["seeded"], entries["full"])


async def test_a_large_difference_is_built_over_several_calls(env, monkeypatch) -> None:
    """A call takes on at most `code_bootstrap_files_per_pass` files, so a build does not
    hold the pass from the other entries, and it ends equal to the full build."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.core.ch import get_client
    from server.settings import settings

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 2)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    ch, held, calls = get_client(), -1, 0
    while True:
        step = await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
        assert step is not None, "the build fell back to a full build"
        calls += 1
        files = len(await _rows(ch, "code_files", seeded, "path"))
        assert held < 0 or files <= held + 2
        held = files
        if step["stage"] != "indexing":
            break
        assert calls < 30
    assert calls > 3
    await _assert_same_as_full(repo, seeded, full)


async def _gave_up_for_the_queue(env: Any, monkeypatch: Any, room: int) -> str:
    """The calls of the build from the base, with `room` paths of dependents queue, until the
    branch takes the full build; why it did."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    feat_sha = await _branch_and_base(repo, entries, work)
    monkeypatch.setattr(settings, "code_ingest_dependents_pending_max", room)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    for _ in range(10):
        with git_text_source(seeded.git_dir, feat_sha):
            step = await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
        if step is None:
            return await _full_reason(env)
        assert step["stage"] == "indexing"
    raise AssertionError("neither built nor given up in ten calls")


@pytest.mark.parametrize("room", [0, 5])
async def test_a_branch_whose_dependents_do_not_fit_the_queue_takes_the_full_build(
    env, monkeypatch, room
) -> None:
    """At the copy (`room` 0; five files name what stays out) and in the repair (the
    repaired files go into the queue once all are in)."""
    from server.code.app.index.seed import _QUEUE_FULL

    assert await _gave_up_for_the_queue(env, monkeypatch, room) == _QUEUE_FULL


async def test_a_queue_that_starts_with_files_the_drain_skips_is_drained_before_the_finish(
    env, monkeypatch
) -> None:
    """The base's queue names two files the branch no longer has: they are not queued on the
    branch, nor are the files it deleted that the base's rows were left out for, and the
    files behind them are drained."""
    from server.code.app.index import dependents, gitrepo, seed
    from server.code.app.index.dependents import read_pending, write_pending
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.settings import settings

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    extra = {
        "src/aa1.py": b"def aa1():\n    return 1\n",
        "src/aa2.py": b"def aa2():\n    return 2\n",
    }
    main_sha = _commit(work, {**_BASE, **extra})
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=(*_GONE, *extra))
    await _build_full(repo, base, main_sha)
    await _build_full(repo, entries["full"], feat_sha)
    await write_pending(repo, base.org, base.namespace, [*extra, "src/b.py"], head=main_sha)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 2)
    queued: set[str] = set()
    real_write = dependents.write_pending

    async def spy(repo_: Any, org: str, ns: str, paths: list[str], **kw: Any) -> None:
        if ns == seeded.namespace:
            queued.update(paths)
        await real_write(repo_, org, ns, paths, **kw)

    monkeypatch.setattr(dependents, "write_pending", spy)

    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    for _ in range(40):
        step = await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
        assert step is not None, "the build fell back to a full build"
        if step["stage"] != "indexing":
            break
    else:
        raise AssertionError("not built in forty calls")

    assert queued and queued <= set(
        await gitrepo.ls_tree(seeded.git_dir, feat_sha, ("src/", "tests/"))
    )
    assert (await read_pending(repo, seeded.org, seeded.namespace))[0] == []
    await _assert_same_as_full(repo, seeded, entries["full"])


_STOPS = {
    "in the copy": ("server.code.store.index.CodeRepo.seed_unbound_paths", 0),
    "after the copy, before the document": ("server.code.app.index.seed_state.advance", 1),
    "after a round of files": ("server.code.app.index.reconcile.record_name_table", 0),
    "before the files are bound": ("server.code.app.index.dependents.enqueue_pending", 0),
    "in the dependents step": ("server.code.app.index.dependents.run_for_commit", 0),
    "before the dependents are settled": ("server.code.app.index.dependents.settle_owed", 0),
    "in the finish": ("server.code.app.index.bootstrap._finish", 0),
    "after the finish, before the document": ("server.code.app.index.seed_state.complete", 0),
}


@pytest.mark.parametrize("stop", list(_STOPS))
async def test_a_build_stopped_anywhere_goes_on(env, monkeypatch, stop) -> None:
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    target, after = _STOPS[stop]
    owner, name = target.rsplit(".", 1)
    import importlib

    holder = (
        getattr(importlib.import_module(owner.rsplit(".", 1)[0]), owner.rsplit(".", 1)[1])
        if owner.endswith("CodeRepo")
        else importlib.import_module(owner)
    )
    real, seen = getattr(holder, name), []

    async def killed(*a: Any, **k: Any) -> Any:
        seen.append(1)
        if len(seen) > after:
            raise _Killed
        return await real(*a, **k)

    with monkeypatch.context() as m:
        m.setattr(holder, name, killed)
        with pytest.raises(_Killed):
            await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
    if await repo.get_state(seeded.org, seeded.namespace, "git_head") == "":
        steps = await _resume(repo, seeded, feat_sha)
        assert steps[-1]["stage"] in ("ready", "embedding")
    else:
        # published, the document in `repair`: the next pass ends it
        await _a_pass_of_the_worker(monkeypatch, seeded)
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("phase") == seed_state.DONE
    await _assert_same_as_full(repo, seeded, full)


async def _a_pass_of_the_worker(monkeypatch: pytest.MonkeyPatch, cfg: Any) -> None:
    """One ingest pass over the branch: its commits, then the leg its stage owes."""
    from server.code.app.index import ingest_pass

    async def fetched(*_a: Any, **_k: Any) -> bool:
        return True

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(ingest_pass, "fetch_entry", fetched)
    monkeypatch.setattr(ingest_pass, "prefetch_mirrors", nothing)
    result = await ingest_pass.run_pass(cfg.org, cfg.namespace)
    assert result.errors == []


_END_STOPS = {
    "before the first index is finished": ("server.code.app.index.bootstrap", "_finish"),
    "before the stage of the first index is written": (
        "server.code.app.index.bootstrap",
        "_write_embed_stage",
    ),
    "after the first index is finished": ("server.code.app.index.seed_state", "complete"),
}


@pytest.mark.parametrize("stop", list(_END_STOPS))
async def test_a_build_stopped_at_its_end_follows_a_commit_that_deletes_a_file(
    env, monkeypatch, stop
) -> None:
    """The copy holds files the next commit deletes: the branch ends as the same head built in
    full, with no deleted file in it, and its document ends."""
    import importlib

    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=_GONE)
    await _build_full(repo, base, main_sha)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    module, name = _END_STOPS[stop]
    holder = importlib.import_module(module)
    real = getattr(holder, name)

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(holder, name, killed)
        with pytest.raises(_Killed):
            await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
    assert real is not killed
    deleted = _commit(work, {}, gone=("src/c.py",))
    await _build_full(repo, full, deleted)

    for _ in range(4):
        await _a_pass_of_the_worker(monkeypatch, seeded)
        if await repo.get_state(seeded.org, seeded.namespace, "git_head") == deleted:
            break

    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == deleted
    assert await repo.get_state(seeded.org, seeded.namespace, "bootstrap_stage") in (
        "ready",
        "embedding",
    )
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("phase") == seed_state.DONE
    assert await _rows(get_client(), "code_files", seeded, "path", "AND path = 'src/c.py'") == []
    await _assert_same_as_full(repo, seeded, full, commits=False)


async def test_a_build_stopped_before_its_stage_is_finished_before_a_later_commit_is_taken(
    env, monkeypatch
) -> None:
    """The build stops after its watermark, before the stage of the first index; a commit that
    changes, adds and deletes a file and adds a served file to `.loomignore` lands. The pass that ends the build leaves the branch as
    the build's commit, files and watermark alike; the next one takes the commit in."""
    import importlib

    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.core.ch import get_client
    from server.settings import settings

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, {**_BRANCH, "src/ghost.py": _GHOST}, gone=_GONE)
    await _build_full(repo, base, main_sha)
    await _build_full(repo, full, feat_sha)
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    holder = importlib.import_module("server.code.app.index.bootstrap")

    async def killed(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    with monkeypatch.context() as m:
        m.setattr(holder, "_write_embed_stage", killed)
        with pytest.raises(_Killed):
            await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
    later = _commit(
        work,
        {
            "src/changed.py": b"def changed():\n    return 7\n",
            "src/extra.py": b"def extra():\n    return 8\n",
            ".loomignore": b"src/ghost.py\n",
        },
        gone=("src/c.py",),
    )

    ch = get_client()
    await _a_pass_of_the_worker(monkeypatch, seeded)
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha
    assert await _rows(ch, "code_files", seeded, "path", "AND path = 'src/extra.py'") == []
    assert await _rows(ch, "code_files", seeded, "path", "AND path = 'src/c.py'") != []
    assert await _rows(ch, "code_files", seeded, "path", "AND path = 'src/ghost.py'") != []
    await _assert_same_as_full(repo, seeded, full, commits=False)

    await _a_pass_of_the_worker(monkeypatch, seeded)
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == later
    assert await _rows(ch, "code_files", seeded, "path", "AND path = 'src/extra.py'") != []
    assert await _rows(ch, "code_files", seeded, "path", "AND path = 'src/c.py'") == []
    assert await _rows(ch, "code_files", seeded, "path", "AND path = 'src/ghost.py'") == []
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("phase") == seed_state.DONE


async def test_a_branch_seeded_after_the_last_owner_of_a_definition_was_deleted_finds_it(
    env, monkeypatch
) -> None:
    """Two files define `Demo::work`; the base deletes one and ingests the commit. The file
    left holds a chunk that names a definition with no live owner row: it is indexed again, and
    the branch finds the definition in it as a full build does."""
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    first = _commit(
        work,
        {
            "src/a.cpp": b"namespace Demo {\nint work() { return 1; }\n}\n",
            "src/z.cpp": b"namespace Demo {\nint work() { return 2; }\n}\n",
        },
    )
    await _build_full(repo, base, first)
    second = _commit(work, {}, gone=("src/z.cpp",))
    await _a_pass_of_the_worker(monkeypatch, base)
    assert await repo.get_state(base.org, base.namespace, "git_head") == second
    await _build_full(repo, full, second)

    steps = await _build_from_base(repo, seeded, base, second)

    assert steps[-1]["stage"] in ("ready", "embedding")
    ch = get_client()
    where = "AND qualified_name LIKE '%work'"
    assert await _rows(ch, "code_symbols", seeded, "path", where) == [("src/a.cpp",)]
    for table in ("code_files", "code_symbols"):
        cols = _KEYS[table].replace(", indexed_commit", "")
        assert await _rows(ch, table, seeded, cols) == await _rows(ch, table, full, cols), table


async def test_a_branch_seeded_from_a_seeded_branch_copies_every_file(env, monkeypatch) -> None:
    """A chain of two builds over identical trees: the second base was itself copied, its
    rows of every table under one version, so none of its files looks like an interrupted
    write and each build copies all three."""
    from server.code.store.index import CodeRepo
    from server.embedding.embedder import get_embedder

    repo, entries, work = env
    base, seeded, third = entries["base"], entries["seeded"], entries["full"]
    _git(work, "checkout", "-q", "-b", "feat")
    head = _commit(
        work,
        {
            "src/one.py": b"def one_marker():\n    return 1\n",
            "src/two.py": b"def two_marker():\n    return 2\n",
            "src/three.py": b"def three_marker():\n    return 3\n",
        },
    )
    await _build_full(repo, base, head)
    real_copy = CodeRepo.seed_copy_table
    manifests: list[tuple[str, int]] = []

    async def spy(self: Any, t: Any, org: str, base_ns: str, target: str, *args: Any) -> int:
        n = await real_copy(self, t, org, base_ns, target, *args)
        if t.table == "loom.code_files":
            manifests.append((target, n))
        return n

    monkeypatch.setattr(CodeRepo, "seed_copy_table", spy)
    await _build_from_base(repo, seeded, base, head)
    await _a_pass_of_the_worker(monkeypatch, seeded)
    model = get_embedder().model_name
    assert await repo.seed_unsettled(seeded.org, seeded.namespace, model) == set()
    await _build_from_base(repo, third, seeded, head)

    assert manifests == [(seeded.namespace, 3), (third.namespace, 3)]


async def test_a_plan_taken_before_the_build_finished_does_not_index_the_branch_again(
    env,
) -> None:
    """A pass took its plan for a branch without a watermark, and a build published the branch
    at a newer commit before the leg ran: the leg owes no first index and leaves the watermark."""
    import time

    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult, PassBudget, RepoPass

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    feat_sha = await _branch_and_base(repo, entries, work)
    older = _git(work, "rev-parse", f"{feat_sha}~1")
    plan = RepoPass(seeded, repo, older, "", True, bootstrap=True)
    await _build_from_base(repo, seeded, base, feat_sha)
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha

    now = time.monotonic()
    await ingest_pass._bootstrap_leg(plan, CodeIngestResult(), PassBudget(now, now + 600))

    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == feat_sha


async def test_a_live_compiler_row_under_the_branch_is_no_leftover_of_the_build(env) -> None:
    """The count of rows a build starts on and the discard of a copy take the rows the build
    writes (the fast tier): a compiler-tier symbol of the branch stays."""
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    feat_sha = await _branch_and_base(repo, entries, work)
    ch = get_client()
    await ch.execute(
        "INSERT INTO loom.code_symbols SELECT * REPLACE ({ns:String} AS namespace,"
        " 'scip' AS tier, 'scip-only' AS symbol_id, 'src/zz.py' AS path) FROM"
        " (SELECT * FROM loom.code_symbols FINAL WHERE org = {org:String}"
        " AND namespace = {base:String} AND tombstoned_at IS NULL LIMIT 1)",
        {"org": seeded.org, "ns": seeded.namespace, "base": base.namespace},
    )

    steps = await _build_from_base(repo, seeded, base, feat_sha)

    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await _rows(ch, "code_symbols", seeded, "path", "AND tier = 'scip'") == [("src/zz.py",)]


async def test_a_kept_generated_file_that_declares_a_definition_is_indexed_again(
    env, monkeypatch
) -> None:
    """Two files define `Demo::work`, one of them generated (no chunk, its declarations
    kept); the base deletes the other. The copy cannot place the generated file's symbols,
    so it is indexed again and the branch finds the definition in it, as a full build does."""
    from server.code.app.index import bootstrap
    from server.core.ch import get_client
    from server.settings import settings

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    monkeypatch.setattr(settings, "code_ingest_denylist_builtin", True)
    _commit(
        work,
        {
            "src/a.generated.cpp": b"namespace Demo {\nint work() { return 1; }\n}\n",
            "src/z.cpp": b"namespace Demo {\nint work() { return 2; }\n}\n",
        },
    )
    # one file a pass, so that the second file is the owner of the definition the base holds
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 1)
    for _ in range(3):
        await _a_pass_of_the_worker(monkeypatch, base)
    assert await repo.get_state(base.org, base.namespace, "git_head")
    second = _commit(work, {}, gone=("src/z.cpp",))
    await _a_pass_of_the_worker(monkeypatch, base)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 400)
    await bootstrap.set_stage(repo, base.org, base.namespace, "ready")
    _git(work, "branch", "feat", second)
    await _a_pass_of_the_worker(monkeypatch, full)

    steps = await _build_from_base(repo, seeded, base, second)

    assert steps[-1]["stage"] in ("ready", "embedding")
    ch = get_client()
    where = "AND qualified_name LIKE '%work'"
    assert await _rows(ch, "code_symbols", full, "path", where) == [("src/a.generated.cpp",)]
    assert await _rows(ch, "code_symbols", seeded, "path", where) == [("src/a.generated.cpp",)]


async def test_a_watermark_moved_while_the_build_ran_gives_the_branch_the_full_build(
    env, monkeypatch
) -> None:
    """`code.reindex` sets `git_head` to a newer commit while the build is in its repair: the
    pass no longer takes the build for the branch's first index, so the branch takes the full
    build and ends published at the new commit."""
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.settings import settings

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    feat_sha = await _branch_and_base(repo, entries, work)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 2)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    for _ in range(30):
        await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())
        if (await seed_state.body(seeded.org, seeded.namespace)).get("phase") == seed.REPAIR:
            break
    newer = _commit(work, {"src/a.py": b"def run_a():\n    return 9\n"})
    await repo.set_state(seeded.org, seeded.namespace, "git_head", newer)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 400)

    for _ in range(4):
        await _a_pass_of_the_worker(monkeypatch, seeded)

    assert (await seed_state.body(seeded.org, seeded.namespace)).get("phase") == seed_state.DONE
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == newer
    assert await repo.get_state(seeded.org, seeded.namespace, "bootstrap_stage") in (
        "ready",
        "embedding",
    )


async def test_a_base_whose_clone_is_not_on_this_worker_is_passed_over(env, monkeypatch) -> None:
    """The nearest base has no mirror here: it is no candidate, and the next one is built from."""
    import dataclasses

    from server.code.app.index import seed

    repo, entries, work = env
    base, seeded, absent = entries["base"], entries["seeded"], entries["full"]
    feat_sha = await _branch_and_base(repo, entries, work)
    absent = dataclasses.replace(absent, git_dir=str(work.parent / "no-such-mirror" / ".git"))
    entries["full"] = absent
    monkeypatch.setattr(
        "server.code.domain.index.repos.configured_repos", lambda: list(entries.values())
    )
    await seed.offer(seeded.org, seeded.namespace, [absent.namespace, base.namespace])

    steps = await _resume(repo, seeded, feat_sha)

    assert steps[-1]["stage"] in ("ready", "embedding")
    assert (await seed_state.body(seeded.org, seeded.namespace)).get("base") == base.namespace


async def test_a_file_the_repair_indexes_is_embedded_by_the_rules_of_a_first_index(env) -> None:
    """The branch changes the only file; the repair indexes it with the fake embedder, whose
    vector never counts: the branch is `embedding`, as the first index of the same head is."""
    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, {"src/only.py": b"def only():\n    return 1\n"})
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, {"src/only.py": b"def only():\n    return 2\n"})
    await _build_full(repo, base, main_sha)

    steps = await _build_from_base(repo, seeded, base, feat_sha)

    assert steps[-1]["stage"] == "embedding"


async def test_a_failed_drain_leaves_the_queue_to_the_reconcile_and_the_owed_record_to_the_build(
    env, monkeypatch
) -> None:
    """A file the branch deletes is called by two unchanged files; the first edges-only
    ingest of one fails and the pass takes on one file. The branch is published with nothing
    owed; what the drain left is the dependents queue, which main leaves to its reconcile
    after a first index too."""
    from server.code.app.index import dependents, ingest
    from server.settings import settings

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    callers = {
        "src/a.py": b"def run_a():\n    return z()\n",
        "src/b.py": b"def run_b():\n    return z()\n",
        "src/z.py": b"def z():\n    return 1\n",
    }
    main_sha = _commit(work, callers)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, {}, gone=("src/z.py",))
    await _build_full(repo, base, main_sha)
    await _build_full(repo, full, feat_sha)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 1)
    real, failed = ingest.ingest_file, []

    async def fail_once(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("path") == "src/a.py" and kwargs.get("edges_only") and not failed:
            failed.append(1)
            raise RuntimeError("down")
        return await real(*args, **kwargs)

    monkeypatch.setattr(ingest, "ingest_file", fail_once)
    steps = await _build_from_base(repo, seeded, base, feat_sha)

    assert failed == [1]
    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await dependents.read_owed(repo, seeded.org, seeded.namespace) == {}
    monkeypatch.setattr(settings, "code_reconcile_interval_seconds", 0)
    for _ in range(4):
        await _a_pass_of_the_worker(monkeypatch, seeded)
    assert not (await dependents.read_pending(repo, seeded.org, seeded.namespace))[0]
    await _assert_same_as_full(repo, seeded, full, commits=False)


async def test_a_branch_with_a_file_never_tried_is_not_published_over_it(env, monkeypatch) -> None:
    """Two files are new on the branch and a call takes on one file; the first ingest of the
    first fails. The call made nothing smaller, so the branch takes the full build instead of
    being published without the second file."""
    from server.code.app.index import ingest, seed
    from server.code.app.index.pass_budget import CodeIngestResult, git_text_source
    from server.settings import settings

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    main_sha = _commit(work, {"src/steady.py": b"def steady():\n    return 1\n"})
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(
        work,
        {
            "src/a.py": b"def run_a():\n    return 1\n",
            "src/b.py": b"def run_b():\n    return 2\n",
        },
    )
    await _build_full(repo, base, main_sha)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 1)
    real, failed = ingest.ingest_file, []

    async def fail_once(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("path") == "src/a.py" and not failed:
            failed.append(1)
            raise RuntimeError("down")
        return await real(*args, **kwargs)

    monkeypatch.setattr(ingest, "ingest_file", fail_once)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    with git_text_source(seeded.git_dir, feat_sha):
        step = await seed.build_step(seeded, repo, feat_sha, result=CodeIngestResult())

    assert failed == [1] and step is None
    assert "indexed none" in await _full_reason(env)
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == ""
    assert await repo.seed_target_rows(seeded.org, seeded.namespace) == 0


async def test_a_commit_during_the_build_is_the_walk_of_the_finished_branch(
    env, monkeypatch
) -> None:
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.settings import settings

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    first = await _branch_and_base(repo, entries, work)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 2)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    step = await seed.build_step(seeded, repo, first, result=CodeIngestResult())
    assert step is not None and step["stage"] == "indexing"
    second = _commit(work, {"src/a.py": b"def run_a():\n    return 7\n"})
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 400)

    await _resume(repo, seeded, second)

    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == first
    await _assert_same_as_full(repo, seeded, full)


async def test_a_head_the_clone_lost_gives_the_branch_the_full_build(env, monkeypatch) -> None:
    from server.code.app.index import seed
    from server.code.app.index.pass_budget import CodeIngestResult
    from server.settings import settings

    repo, entries, work = env
    base, seeded = entries["base"], entries["seeded"]
    first = await _branch_and_base(repo, entries, work)
    monkeypatch.setattr(settings, "code_bootstrap_files_per_pass", 2)
    await seed.offer(seeded.org, seeded.namespace, [base.namespace])
    await seed.build_step(seeded, repo, first, result=CodeIngestResult())
    await seed_state.advance(
        seeded.org, seeded.namespace, seed.REPAIR, expect=(seed.REPAIR,), head="d" * 40
    )

    assert await seed.build_step(seeded, repo, first, result=CodeIngestResult()) is None
    assert "no longer in the clone" in await _full_reason(env)
    assert await repo.seed_target_rows(seeded.org, seeded.namespace) == 0


async def test_a_file_that_cannot_be_indexed_does_not_hold_the_branch(env, monkeypatch) -> None:
    """One whose chunking fails keeps its error row, as in a full build; nothing of the base's
    version of it is in the branch."""
    from server.code.app.index import ingest_chunks
    from server.core.ch import get_client

    repo, entries, work = env
    base, seeded, full = entries["base"], entries["seeded"], entries["full"]
    main_sha = _commit(work, _BASE)
    _git(work, "checkout", "-q", "-b", "feat")
    feat_sha = _commit(work, _BRANCH, gone=_GONE)
    await _build_full(repo, base, main_sha)
    chunks_for = ingest_chunks._chunks_for

    def no_chunks(*args: Any, **kwargs: Any) -> Any:
        if "src/changed.py" in args:
            raise RuntimeError("a table this deep overflows the chunker")
        return chunks_for(*args, **kwargs)

    monkeypatch.setattr(ingest_chunks, "_chunks_for", no_chunks)
    await _build_full(repo, full, feat_sha)
    steps = await _build_from_base(repo, seeded, base, feat_sha)

    assert steps[-1]["stage"] in ("ready", "embedding")
    ch = get_client()
    for table, cols in _KEYS.items():
        assert await _rows(ch, table, seeded, cols) == await _rows(ch, table, full, cols), table
    assert await _chunks(ch, seeded) == await _chunks(ch, full)
    (row,) = await _rows(
        ch, "code_files", seeded, "path, index_error", "AND path = 'src/changed.py'"
    )
    assert row[1]


async def _build_as_the_pass_does(repo: Any, cfg: Any, sha: str, *, bind: bool) -> None:
    """The first index of the ingest pass (`bootstrap.index_slice`), its slices one after
    another; `bind` adds the edges-only second pass `loom code backfill` ends with."""
    from server.code.app.index import gitrepo
    from server.code.app.index.bootstrap import index_slice
    from server.code.app.index.denylist import load_denylist
    from server.code.app.index.dependents import reextract_paths
    from server.code.app.index.ingest import ingest_file
    from server.code.app.index.ingest_resolve import forget_index_reads
    from server.code.app.index.pass_budget import git_text_source
    from server.embedding.embedder import get_embedder

    with git_text_source(cfg.git_dir, sha):
        while (await index_slice(cfg, repo, sha))["stage"] == "indexing":
            pass
        if bind:
            forget_index_reads()
            paths = sorted(p for p, _c, _b in await repo.file_identities(cfg.org, cfg.namespace))
            await reextract_paths(
                repo,
                cfg.org,
                cfg.namespace,
                paths,
                commit_sha=sha,
                git_dir=cfg.git_dir,
                show_file=gitrepo.show_file,
                ingest_file=ingest_file,
                embedding_model=get_embedder().model_name,
                denylist=await load_denylist(cfg, sha, gitrepo.show_file),
            )


async def test_the_parity_drill_on_a_real_repository(env, monkeypatch, capsys) -> None:
    """The parity drill on a clone of a real repository, for the two build times at a size
    the fixture cannot show. `LOOM_SEED_DRILL_GIT` is the clone, `LOOM_SEED_DRILL_BASE` and
    `LOOM_SEED_DRILL_BRANCH` the two branches, `LOOM_SEED_DRILL_PREFIXES` the comma-separated
    path prefixes to index (the whole tree by default) and `LOOM_SEED_DRILL_SHARE` the share
    of differing files up to which the branch is seeded (1 by default). The base is built in
    full, then the branch in full and from the base (the calls the ingest pass makes), and
    every row of the two is compared. The time of the full build is its first index, without
    the second edge pass the comparison adds to both full builds."""
    import dataclasses

    from server.code.app.index.ingest_resolve import forget_index_reads
    from server.core.ch import get_client
    from server.settings import settings

    git_dir = os.environ.get("LOOM_SEED_DRILL_GIT", "")
    if not git_dir:
        pytest.skip("LOOM_SEED_DRILL_GIT names no clone")
    base_branch = os.environ["LOOM_SEED_DRILL_BASE"]
    branch = os.environ["LOOM_SEED_DRILL_BRANCH"]
    prefixes = tuple(os.environ.get("LOOM_SEED_DRILL_PREFIXES", "").split(","))
    share = float(os.environ.get("LOOM_SEED_DRILL_SHARE", "1"))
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
    await _build_as_the_pass_does(repo, base, base_sha, bind=True)
    forget_index_reads()
    started = time.monotonic()
    await _build_as_the_pass_does(repo, full, head, bind=False)
    full_s = time.monotonic() - started
    forget_index_reads()
    await _build_as_the_pass_does(repo, full, head, bind=True)
    started = time.monotonic()
    steps = await _build_from_base(repo, seeded, base, head)
    sibling_s = time.monotonic() - started

    ch = get_client()
    base_files = dict(await _rows(ch, "code_files", base, "path, blob_sha"))
    files = dict(await _rows(ch, "code_files", full, "path, blob_sha"))
    differing = sum(
        1 for p in files.keys() | base_files.keys() if files.get(p) != base_files.get(p)
    )
    tables = {
        t: (await _rows(ch, t, seeded, c), await _rows(ch, t, full, c)) for t, c in _KEYS.items()
    }
    tables["code_chunks"] = (await _chunks(ch, seeded), await _chunks(ch, full))
    tables["code_test_map"] = (await _test_map(ch, seeded), await _test_map(ch, full))
    unlike = {}
    for t, (mine, whole) in tables.items():
        a, b = {repr(r) for r in mine}, {repr(r) for r in whole}
        unlike[t] = (sorted(a - b), sorted(b - a), len(whole))
    with capsys.disabled():
        print(
            f"\nparity drill {git_dir}: {base_branch} -> {branch}, {len(files)} files indexed, "
            f"{differing} differ; first index in full {full_s:.1f} s, from the nearest sibling "
            f"{sibling_s:.1f} s in {len(steps)} call(s)"
        )
        for t, (mine, whole, n) in unlike.items():
            print(f"  {t}: {n} rows, {len(mine)} only from the base, {len(whole)} only in full")
            for r in [*mine[:3], *whole[:3]]:
                print("     ", r[:300])
    assert steps[-1]["stage"] in ("ready", "embedding")
    assert await repo.get_state(seeded.org, seeded.namespace, "git_head") == head
    assert {t: (m, w) for t, (m, w, _n) in unlike.items() if m or w} == {}
