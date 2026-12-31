"""A definition two files share survives the file that owned its row.

`code_symbols` is keyed by qualified name and signature, so files that define one symbol
share the row of the file written last. After a commit takes the definition out of that
file, the index must hold what a full index of the same commit holds: the row of a file
that still defines it, and the calls into it. Against the live database, a real git
repository and the real commit walk; skips without LOOM_CH_HOST.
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

type Tree = dict[str, bytes | None]  # None deletes the path

_WORK = b"namespace Demo {\nint work() { return 1; }\n}\n"
_OTHER = b"namespace Demo {\nint other() { return 2; }\n}\n"
_BOTH = b"namespace Demo {\nint other() { return 2; }\nint work() { return 1; }\n}\n"
_CALLER = b"namespace Demo {\nint run() { return work(); }\n}\n"
_CALLER_EDITED = b"namespace Demo {\nint spare() { return 0; }\nint run() { return work(); }\n}\n"
_GO = b"""package plat

const Limit = 4

type Handle struct {
\tID int
}

func Work() int {
\treturn Limit
}
"""
_GO_CALLER = b"package plat\n\nfunc Run() int {\n\treturn Work()\n}\n"
_CPP: Tree = {"src/a.cpp": _WORK, "src/m.cpp": _CALLER, "src/z.cpp": _WORK}


class _Killed(BaseException):
    """The worker dies: nothing after this point runs, no handler catches it."""


def _git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(work), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class _World:
    """A repository, and the namespace the commit walk keeps for it."""

    def __init__(self, repo: Any, work: Path, embedder: Any) -> None:
        self.repo, self.work, self.embedder = repo, work, embedder
        self.org = unique_org("shared-defs")
        self.cfg = self._entry()
        self.head = ""

    def _entry(self) -> Any:
        return repo_config(
            org=self.org,
            namespace=f"code-shared-{os.urandom(4).hex()}",
            git_dir=str(self.work / ".git"),
            path_prefixes=("src/",),
            embed_reuse_from="",
        )

    def commit(self, files: Tree) -> str:
        for path, body in files.items():
            target = self.work / path
            if body is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
        _git(self.work, "add", "-A")
        _git(self.work, "commit", "-qm", "change")
        return _git(self.work, "rev-parse", "HEAD")

    async def index(self, cfg: Any, sha: str) -> None:
        """A full index of `sha`: every file, in the order the walk writes them."""
        from server.code.app.index import gitrepo
        from server.code.app.index.ingest import ingest_file, read_capped
        from server.code.app.index.ingest_headers import HEADER_EXTS

        paths = await gitrepo.ls_tree(cfg.git_dir, sha, cfg.path_prefixes)
        for path in sorted(paths, key=lambda p: (not p.endswith(HEADER_EXTS), p)):
            at = {"path": path, "commit_sha": sha, "embedding_model": self.embedder.model_name}
            source, _recorded = await read_capped(
                gitrepo.show_file,
                self.repo,
                cfg.org,
                cfg.namespace,
                git_dir=cfg.git_dir,
                denylist=None,
                **at,
            )
            if source is not None:
                await ingest_file(
                    self.repo,
                    cfg.org,
                    cfg.namespace,
                    source=source,
                    embedder=self.embedder,
                    **at,
                )
        # calls into a file indexed after the caller's
        for path in paths:
            source = await gitrepo.show_file(cfg.git_dir, sha, path)
            if source is not None:
                await ingest_file(
                    self.repo,
                    cfg.org,
                    cfg.namespace,
                    path=path,
                    source=source,
                    commit_sha=sha,
                    embedding_model=self.embedder.model_name,
                    edges_only=True,
                )
        await self.repo.set_state(cfg.org, cfg.namespace, "git_head", sha)

    async def start(self, files: Tree) -> None:
        self.head = self.commit(files)
        await self.index(self.cfg, self.head)

    async def walk(self, files: Tree) -> Any:
        """Commit `files` and take the commit through the walk, to its last slice."""
        from server.code.app.index.pass_budget import CodeIngestResult
        from server.code.app.index.pass_stream import CommitStream

        base, sha = self.head, self.commit(files)
        stream = CommitStream(self.cfg, self.repo, sha, base, [sha], CodeIngestResult())
        assert await stream.step() is True
        assert stream.result.errors == []
        self.head = sha
        return stream.result

    async def rows(self, cfg: Any) -> dict[str, list[tuple[Any, ...]]]:
        """The namespace's live symbols, edges and declined sites, without the commit and
        version that say when each was written."""
        from server.code.app.index import gitrepo

        where = (cfg.org, cfg.namespace)
        tracked = await gitrepo.ls_tree(cfg.git_dir, self.head)
        # the paths of earlier commits too: a deleted file must hold no row
        seen = _git(self.work, "log", "--name-only", "--format=").split()
        paths = sorted({*tracked, *seen})
        symbols = await self.repo.live_symbols_for_paths(*where, paths, "treesitter")
        edges = await self.repo.live_edges_for_paths(*where, paths, "treesitter")
        misses = await self.repo.live_call_misses_for_paths(*where, paths)
        of = {
            "symbols": (
                symbols,
                ("qualified_name", "symbol_id", "kind", "signature", "path", "start_line"),
            ),
            "edges": (edges, ("edge_kind", "from_symbol_id", "to_symbol_id", "path", "line")),
            "misses": (misses, ("callee_name", "path", "line", "disposition")),
        }
        return {
            name: sorted(tuple(r[c] for c in cols) for rows in by_path.values() for r in rows)
            for name, (by_path, cols) in of.items()
        }

    async def assert_as_full_index(self) -> dict[str, list[tuple[Any, ...]]]:
        walked = await self.rows(self.cfg)
        full = self._entry()
        await self.index(full, self.head)
        assert walked == await self.rows(full)
        return walked

    async def owners(self, qualified: str) -> list[str]:
        rows = await self.repo.symbols_by_name(self.org, self.cfg.namespace, qualified)
        return [str(r["path"]) for r in rows]


@pytest.fixture
async def world(ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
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
    return _World(CodeRepo(), tmp_path, embedder)


@pytest.mark.parametrize(
    ("change", "owner"),
    [
        pytest.param({"src/z.cpp": None}, "src/a.cpp", id="deleted"),
        pytest.param({"src/z.cpp": _OTHER}, "src/a.cpp", id="edited-out"),
        pytest.param({"src/z.cpp": b"\x00\x01binary"}, "src/a.cpp", id="refused"),
        pytest.param({"src/z.cpp": None, "src/y.cpp": _WORK}, "src/y.cpp", id="renamed"),
        pytest.param({"src/z.cpp": None, "src/a.cpp": _BOTH}, "src/a.cpp", id="stayer-edited"),
        pytest.param({"src/z.cpp": None, "src/a.cpp": _OTHER}, "", id="stayer-edited-out"),
        pytest.param({"src/z.cpp": None, "src/a.cpp": None}, "", id="both-deleted"),
        pytest.param({"src/a.cpp": None}, "src/z.cpp", id="not-the-owner"),
        # `b.cpp` takes the row before `z.cpp` is read, whose symbols the round read earlier
        pytest.param(
            {"src/a.cpp": None, "src/b.cpp": _WORK, "src/z.cpp": _OTHER},
            "src/b.cpp",
            id="moved-to-an-earlier-file",
        ),
    ],
)
async def test_a_commit_leaves_the_rows_of_a_full_index(
    world: _World, change: Tree, owner: str
) -> None:
    await world.start(_CPP)
    assert await world.owners("Demo::work") == ["src/z.cpp"]
    await world.walk(change)
    await world.assert_as_full_index()
    assert await world.owners("Demo::work") == ([owner] if owner else [])


async def test_a_go_file_of_another_platform_keeps_its_declarations(world: _World) -> None:
    """The constant and the field, which no chunk tags, come back with the function."""
    await world.start(
        {
            "src/plat/run.go": _GO_CALLER,
            "src/plat/work_linux.go": _GO,
            "src/plat/work_windows.go": _GO,
        }
    )
    await world.walk({"src/plat/work_windows.go": None})
    rows = await world.assert_as_full_index()
    kept = {r[0].rsplit("::", 1)[-1] for r in rows["symbols"] if "linux" in r[4]}
    assert {"Work", "Limit", "Handle", "ID"} <= kept


async def test_a_caller_written_while_the_row_was_retired_is_bound(world: _World) -> None:
    """`zz.cpp` is written after the delete, so its call finds no `Demo::work`."""
    await world.start({**_CPP, "src/zz.cpp": _CALLER.replace(b"run", b"late")})
    await world.walk({"src/z.cpp": None, "src/zz.cpp": _CALLER_EDITED.replace(b"run", b"late")})
    rows = await world.assert_as_full_index()
    assert "src/zz.cpp" in {r[3] for r in rows["edges"]}
    assert rows["misses"] == []


async def test_a_shipped_delta_holds_the_file_that_got_the_row(world: _World) -> None:
    """`loom code ship` sends the paths the commit names and those with a row written since
    the last batch: `git diff` does not name `a.cpp`, whose row the receiver needs."""
    await world.start(_CPP)
    written = (world.org, world.cfg.namespace)
    before = max(
        int(r["version"]) for r in await world.repo.symbols_by_name(*written, "Demo::work")
    )
    await world.walk({"src/z.cpp": None})
    model = world.embedder.model_name
    sent = await world.repo.paths_written_since(*written, before, model, "treesitter")
    assert "src/a.cpp" in sent


async def test_three_files_hand_the_row_down_until_none_defines_it(world: _World) -> None:
    await world.start({**_CPP, "src/h.h": _WORK})
    for gone, owner in (("z.cpp", ["src/a.cpp"]), ("a.cpp", ["src/h.h"]), ("h.h", [])):
        await world.walk({f"src/{gone}": None})
        await world.assert_as_full_index()
        assert await world.owners("Demo::work") == owner


async def test_the_file_that_stays_takes_back_only_the_lost_definition(world: _World) -> None:
    """`a.cpp` shares `other` with `b.cpp`, which owns that row and did not change."""
    await world.start({"src/a.cpp": _BOTH, "src/b.cpp": _OTHER, "src/z.cpp": _WORK})
    await world.walk({"src/z.cpp": None})
    await world.assert_as_full_index()
    assert await world.owners("Demo::other") == ["src/b.cpp"]


async def test_an_owner_past_the_size_cap_hands_its_row_down(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 1_000)
    await world.start(_CPP)
    await world.walk({"src/z.cpp": _WORK + b"// padding\n" * 200})
    assert await world.owners("Demo::work") == ["src/a.cpp"]


async def test_a_pass_that_dies_before_the_dependents_step_restores_on_the_next(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import shared_definitions

    await world.start(_CPP)
    settled = shared_definitions.settled_changes

    async def die(*_a: Any, **_k: Any) -> Any:
        raise _Killed

    monkeypatch.setattr(shared_definitions, "settled_changes", die)
    with pytest.raises(_Killed):
        await world.walk({"src/z.cpp": None})
    assert await world.owners("Demo::work") == []

    monkeypatch.setattr(shared_definitions, "settled_changes", settled)
    world.head = _git(world.work, "rev-parse", "HEAD")
    await world.walk({"src/n.cpp": _OTHER})
    await world.assert_as_full_index()


async def _reconcile(world: _World) -> None:
    from server.code.app.index import ingest_pass
    from server.code.app.index.pass_budget import CodeIngestResult

    result = CodeIngestResult()
    await ingest_pass._maybe_reconcile(world.repo, world.cfg, world.head, result)
    assert result.errors == []


async def _delete_unseen(world: _World) -> None:
    """A commit deletes the owner and the walk never sees it: the reconcile finds the path
    gone at the head."""
    await world.start(_CPP)
    world.head = world.commit({"src/z.cpp": None})
    await world.repo.set_state(world.org, world.cfg.namespace, "git_head", world.head)


async def _publishing(world: _World) -> bool:
    model = world.embedder.model_name
    where = (world.org, world.cfg.namespace, world.head)
    return bool(await world.repo.rows_after_head(*where, "src/", model))


async def test_a_reconcile_restores_what_its_tombstones_retire(world: _World) -> None:
    await _delete_unseen(world)
    await _reconcile(world)
    await world.assert_as_full_index()
    # the row is written past the head's mark, and is no publication in progress
    assert not await _publishing(world)


async def test_a_pass_that_dies_after_the_restore_leaves_no_publication_open(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _delete_unseen(world)
    write = world.repo.insert_rows

    async def die_after(table: str, rows: list[dict[str, Any]]) -> None:
        await write(table, rows)
        if table == "code_symbols" and rows and rows[0]["tombstoned_at"] is None:
            raise _Killed

    monkeypatch.setattr(world.repo, "insert_rows", die_after)
    with pytest.raises(_Killed):
        await _reconcile(world)
    monkeypatch.setattr(world.repo, "insert_rows", write)
    await _reconcile(world)
    await world.assert_as_full_index()
    assert not await _publishing(world)


async def test_a_parse_that_cannot_run_moves_no_row_and_holds_no_commit(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`a.cpp` shares `other` with `b.cpp`, which owns that row."""
    from server.code.app.index import shared_definitions

    await world.start({"src/a.cpp": _BOTH, "src/b.cpp": _OTHER, "src/z.cpp": _WORK})
    monkeypatch.setattr(
        shared_definitions, "parse_with_outcome", lambda *_a: (None, "parse: timeout", False)
    )
    await world.walk({"src/z.cpp": None})
    await world.walk({"src/n.cpp": _CALLER})
    await _reconcile(world)
    assert await world.owners("Demo::work") == []
    assert await world.owners("Demo::other") == ["src/b.cpp"]
    assert await world.owners("Demo::run") == ["src/n.cpp"]
    assert not await _publishing(world)


async def test_a_file_the_same_commit_excludes_is_not_given_the_row(world: _World) -> None:
    await world.start(_CPP)
    await world.walk({"src/z.cpp": None, world.cfg.ignore_file: b"src/a.cpp\n"})
    assert await world.owners("Demo::work") == []


async def test_a_writer_whose_clock_is_behind_still_restores(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.index import shared_definitions
    from server.code.store.index import rows

    await world.start(_CPP)
    for module in (rows, shared_definitions):
        monkeypatch.setattr(module, "version_now", lambda: 1_000)
    await world.walk({"src/z.cpp": None})
    assert await world.owners("Demo::work") == ["src/a.cpp"]


async def test_a_tag_the_newest_version_of_a_chunk_dropped_names_no_file(world: _World) -> None:
    await world.start(_CPP)
    where = (world.org, world.cfg.namespace)
    (row,) = await world.repo.symbols_by_name(*where, "Demo::work")
    sid, model = str(row["symbol_id"]), world.embedder.model_name
    tagged = await world.repo.paths_tagging_symbols(*where, [sid], model)
    assert {p: sorted(paths) for p, paths in tagged.items()} == {sid: ["src/a.cpp", "src/z.cpp"]}
    chunks = await world.repo.live_chunks_for_path(*where, "src/a.cpp", model, with_embedding=True)
    await world.repo.insert_rows(
        "code_chunks", [world.repo.moved_of("code_chunks", c, symbol_ids=["other"]) for c in chunks]
    )
    assert await world.repo.paths_tagging_symbols(*where, [sid], model) == {sid: ["src/z.cpp"]}
