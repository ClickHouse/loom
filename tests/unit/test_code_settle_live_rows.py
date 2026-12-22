"""A settle leaves the live rows of the index as a fresh index of the head leaves them,
whatever an abandoned commit got to write. Real git, the real `ingest_file`, heal and
settle, over the repository in memory (`code_paths_kit.MemoryStore`)."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import functools
import inspect
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.cli import code_backfill
from server.code.app.index import (
    gitrepo,
    ingest,
    ingest_pass,
    ingest_reconcile,
    pass_commit,
    pass_stream,
)
from server.code.app.index.denylist import denylist_for
from server.code.app.index.ingest import ingest_file, read_capped, tombstone_file
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.app.index.round_reads import RoundReads
from server.core.ch import decision_reads_var, sequential_reads_active
from server.settings import settings
from tests.unit import code_paths_kit as kit
from tests.unit.claims_fake import memory_claims
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git

ORG, NS = kit.ORG, kit.NS
TABLES = tuple(kit._KEYS)
SQL_TEST = "tests/queries/0_stateless/01_sum.sql"


def _module(name: str, route: str) -> str:
    return (
        "import requests\n\n\n"
        f"def {name}_helper(a):\n"
        "    return a\n\n\n"
        f"def {name}(a):\n"
        "    if a > 0:\n"
        f"        {name}_helper(a)\n"
        "    dup()\n"
        f'    return requests.get("http://svc.internal/{route}")\n'
    )


# `dup` has two definitions, so a call of it is a declined site in `code_call_sites_unresolved`
A = {
    "a_lib.py": "def dup():\n    return 1\n",
    "b_lib.py": "def dup():\n    return 2\n",
    "x.py": _module("run", "v1/sum"),
    "y.py": _module("walk", "v1/walk"),
    SQL_TEST: "-- Tags: no-fasttest\nSELECT 1;\n",
}
# The commit that leaves the branch: x.py and the SQL test change, new.py comes, y.py goes
B = {
    "x.py": _module("other", "v2/other"),
    "new.py": _module("fresh", "v2/fresh"),
    "y.py": None,
    SQL_TEST: "-- Tags: no-parallel\nSELECT 2;\n",
}


class _Store(kit.MemoryStore):
    """The reads a real ingest, heal and settle take beside the shipped index's."""

    async def get_states(self, org: str, ns: str, keys: list[str]) -> dict[str, str]:
        return {k: await self.get_state(org, ns, k) for k in keys if (org, ns, k) in self.state}

    async def rewrite_state(
        self, org: str, ns: str, key: str, value: str, detail: str = ""
    ) -> None:
        await self.set_state(org, ns, key, value, detail=detail)

    async def file_manifest(
        self,
        org: str,
        ns: str,
        *,
        paths: list[str] | None = None,
        deleted: bool = False,
        **_: Any,
    ) -> dict[str, tuple[str, str]]:
        return {
            str(r["path"]): (str(r["blob_sha"]), str(r["content_hash"]))
            for r in self.tables["code_files"].values()
            if (r["tombstoned_at"] is not None) is deleted and (paths is None or r["path"] in paths)
        }

    async def name_candidates(self, org: str, ns: str, names: list[str]) -> Any:
        return (await self.name_candidate_views(org, ns, names))[0]

    async def name_candidate_views(self, org: str, ns: str, names: list[str]) -> Any:
        found: dict[str, list[tuple[str, str, str]]] = {}
        for r in self.live("code_symbols", org, ns):
            if r["name"] in names:
                cand = (str(r["symbol_id"]), str(r["qualified_name"]), str(r["kind"]))
                found.setdefault(str(r["name"]), []).append(cand)
        found = {name: sorted(c) for name, c in found.items()}
        return found, found

    async def file_identities(self, org: str, ns: str) -> list[tuple[str, str, str]]:
        return [(str(r["path"]), "", "") for r in self.live("code_files", org, ns)]

    async def set_repair_done(self, org: str, ns: str, head: str, evidence: Any) -> None:
        return None


class _Embedder:
    model_name = kit.MODEL

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        return [[float(len(t)), 0.5] for t in texts]


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    memory_claims(monkeypatch)
    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    monkeypatch.setattr("server.embedding.embedder.get_embedder", lambda: _Embedder())


def _commit(work: Path, files: dict[str, str | None]) -> str:
    if not (work / ".git").exists():
        work.mkdir(parents=True, exist_ok=True)
        git(work, "init", "-q")
    for path, text in files.items():
        if text is None:
            (work / path).unlink()
        else:
            (work / path).parent.mkdir(parents=True, exist_ok=True)
            (work / path).write_text(text)
    git(work, "add", "-A")
    git(work, "commit", "-qm", "c")
    return git(work, "rev-parse", "HEAD").strip()


def _entry(work: Path, **overrides: Any) -> Any:
    return repo_config(
        org=ORG,
        namespace=NS,
        git_dir=str(work / ".git"),
        path_prefixes=("",),
        scip_producer="",
        **overrides,
    )


async def _index(store: _Store, work: Path, sha: str, *paths: str) -> None:
    for path in paths:
        source, recorded = await read_capped(
            gitrepo.show_file,
            store,
            ORG,
            NS,
            git_dir=str(work / ".git"),
            path=path,
            commit_sha=sha,
            embedding_model=kit.MODEL,
            denylist=None,
        )
        if recorded:
            continue
        assert source is not None
        await ingest_file(
            store,
            ORG,
            NS,
            path=path,
            source=source,
            commit_sha=sha,
            embedding_model=kit.MODEL,
            embedder=_Embedder(),
        )


def _live(store: _Store) -> dict[str, list[str]]:
    """The live rows of the eight tables, without what differs between two writes of one."""
    return {
        table: sorted(
            json.dumps(
                {
                    k: v
                    for k, v in row.items()
                    if k not in ("version", "created_at", "indexed_commit")
                },
                sort_keys=True,
                default=str,
            )
            for row in store.live(table, ORG, NS)
        )
        for table in TABLES
    }


async def _fresh(work: Path, sha: str, files: dict[str, str]) -> dict[str, list[str]]:
    store = _Store()
    await _index(store, work, sha, *sorted(files))
    return _live(store)


async def _round_of(store: _Store, work: Path, base: str, sha: str) -> None:
    """The files of `base..sha` through the commit walk's rounds. A failed insert ends it."""
    git_dir = str(work / ".git")
    try:
        await pass_commit._ingest_commit_files(
            store,
            ORG,
            NS,
            git_dir,
            sha,
            await gitrepo.diff_files(git_dir, base, sha),
            embedder=_Embedder(),
            llm=None,
            describe=False,
            embed_reuse_from="",
            denylist=None,
            result=CodeIngestResult(),
            gitrepo=gitrepo,
            ingest_file=ingest_file,
            tombstone_file=tombstone_file,
        )
    except ConnectionError:
        pass


async def _abandon(store: _Store, head: str, cursor: str) -> None:
    """The commit of `cursor` leaves the branch, which is at `head`."""
    await store.set_state(ORG, NS, "git_head", head)
    await store.set_state(ORG, NS, pass_stream.SLICE_KEY, cursor)
    await pass_stream.settle_slice(store, ORG, NS, head)


async def _settle(store: _Store, work: Path, head: str, budget: Any = None) -> CodeIngestResult:
    result = CodeIngestResult()
    await ingest_pass._settle_abandoned(store, _entry(work), head, result, budget=budget)
    return result


async def _row(store: _Store) -> str:
    return await store.get_state(ORG, NS, pass_stream.ABANDONED_KEY)


async def _a_then_b(tmp_path: Path) -> tuple[_Store, Path, str, str]:
    """An index of a, and the commit b on top of it, which the index has not read yet."""
    work = tmp_path / "work"
    a = _commit(work, dict(A))
    b = _commit(work, B)
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *sorted(A))
    assert all(store.live(table, ORG, NS) for table in TABLES)
    return store, work, a, b


@pytest.mark.asyncio
@pytest.mark.parametrize("table", TABLES)
async def test_a_round_that_failed_half_way_leaves_no_row_of_the_commit(
    tmp_path: Path, table: str
) -> None:
    """A round writes one table after another. The insert into `table` fails, so the
    tables before it hold b's rows and the branch rewinds to a."""
    store, work, a, b = await _a_then_b(tmp_path)
    store.fail_inserts_into = table
    await _round_of(store, work, a, b)
    assert store.fail_inserts_into == "", "the round wrote nothing into the table"
    await _abandon(store, a, f"{a}..{b}:0")
    result = await _settle(store, work, a)
    assert result.errors == []
    assert _live(store) == await _fresh(work, a, A)
    assert await _row(store) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("settler", ["settle", "backfill"])
async def test_a_settle_reads_live_rows_as_decisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settler: str
) -> None:
    """A row the query condition cache or a lagging replica hides stays live, and the marker
    goes. So every read of live rows leaves the cache off and is sequential."""
    store, work, a, b = await _a_then_b(tmp_path)
    await _round_of(store, work, a, b)
    await _abandon(store, a, f"{a}..{b}:1")
    seen: list[tuple[str, bool]] = []
    for name in dir(_Store):
        if name.startswith("live_") or name in ("file_identities", "paths_without_file_row"):
            read = getattr(store, name)
            if not inspect.iscoroutinefunction(read):
                continue

            @functools.wraps(read)
            async def recorded(*args: Any, _name: str = name, _read: Any = read, **kw: Any) -> Any:
                seen.append((_name, decision_reads_var.get() and sequential_reads_active()))
                return await _read(*args, **kw)

            monkeypatch.setattr(store, name, recorded)
    if settler == "settle":
        await _settle(store, work, a)
    else:
        run = _backfill_run(store, work, a, abandoned=await _row(store))
        await code_backfill._retire_gone(run, sorted(A), {"errors": 0})
        await run.batch(sorted(A))
    assert {name for name, _ in seen} >= {"file_identities", "live_chunks_for_path"}
    assert [name for name, flag in seen if not flag] == []


class _MappedStore(kit.MappedChunks, _Store):
    """The store of a model whose chunks have a table of their own."""


@pytest.mark.asyncio
@pytest.mark.parametrize("settler", ["settle", "backfill"])
async def test_a_round_that_wrote_only_mapped_chunks_leaves_none_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settler: str
) -> None:
    """The chunks of new.py are its only rows, so nothing else names the path."""
    kit.map_model(monkeypatch)
    work = tmp_path / "work"
    a = _commit(work, dict(A))
    b = _commit(work, B)
    git(work, "reset", "-q", "--hard", a)
    store = _MappedStore()
    await _index(store, work, a, *sorted(A))
    insert = store.insert_rows

    async def chunks_only(table: str, rows: list[dict[str, Any]]) -> None:
        if rows and table != "code_chunks":
            raise ConnectionError("the insert did not land")
        await insert(table, rows)

    with monkeypatch.context() as patch:
        patch.setattr(store, "insert_rows", chunks_only)
        await _round_of(store, work, a, b)
    assert {t for t in TABLES if _of(store, t, "new.py")} == {"code_chunks"}
    await _abandon(store, a, f"{a}..{b}:0")
    if settler == "settle":
        assert (await _settle(store, work, a)).errors == []
        assert _live(store) == await _fresh(work, a, A)
    else:
        run = _backfill_run(store, work, a, abandoned=await _row(store))
        counters = {"errors": 0}
        await code_backfill._retire_gone(run, sorted(A), counters)
        assert _of(store, "code_chunks", "new.py") == []
        await code_backfill._clear_abandoned(run, code_backfill._unread(0, counters))
    assert await _row(store) == ""


@pytest.mark.asyncio
async def test_a_settle_whose_own_write_fails_reads_the_round_again(tmp_path: Path) -> None:
    store, work, a, b = await _a_then_b(tmp_path)
    store.fail_inserts_into = "code_files"
    await _round_of(store, work, a, b)
    await _abandon(store, a, f"{a}..{b}:0")
    store.fail_inserts_into = "code_chunks"
    await _settle(store, work, a)
    assert store.fail_inserts_into == "", "the settle wrote no chunk"
    assert await _row(store) != ""
    await _settle(store, work, a)
    assert _live(store) == await _fresh(work, a, A)
    assert await _row(store) == ""


@pytest.mark.asyncio
async def test_a_commit_that_left_again_after_the_row_was_cleared_stays(tmp_path: Path) -> None:
    """A backfill reads the cursor, the settle clears the row, and the commit comes back,
    writes and leaves again at the same count. The backfill's clear must not take it out."""
    store, work, a, b = await _a_then_b(tmp_path)

    async def leave() -> None:
        store.fail_inserts_into = "code_files"
        await _round_of(store, work, a, b)
        await _abandon(store, a, f"{a}..{b}:1")

    await leave()
    opened = await _row(store)
    await _settle(store, work, a)
    assert await _row(store) == ""
    await leave()
    await code_backfill._clear_abandoned(_backfill_run(store, work, a, abandoned=opened), "")
    assert await _row(store) != ""
    assert _live(store) != await _fresh(work, a, A)
    await _settle(store, work, a)
    assert _live(store) == await _fresh(work, a, A)


class _Budget:
    """A pass budget with time for one round of the heal and, once `spent`, none."""

    stop_after = 1.0
    spent = False

    def exhausted(self) -> bool:
        return self.spent


def _one_round(monkeypatch: pytest.MonkeyPatch) -> _Budget:
    from server.code.app.index import reconcile

    budget = _Budget()
    ticks = iter([0.0])

    def monotonic() -> float:
        now = next(ticks, None)
        budget.spent = now is None
        return 2.0 if now is None else now

    clock = SimpleNamespace(monotonic=monotonic, time=reconcile.time.time)
    monkeypatch.setattr(reconcile, "time", clock)
    return budget


@pytest.mark.asyncio
@pytest.mark.parametrize("added", [False, True], ids=["same-row", "cursor-added"])
async def test_a_cut_settle_goes_on_where_it_stopped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, added: bool
) -> None:
    from server.code.app.index import reconcile

    names = [f"f{i:02}.py" for i in range(60)]
    work = tmp_path / "work"
    a = _commit(work, {n: f"def {n[:3]}():\n    return 1\n" for n in names})
    b = _commit(work, {n: f"def {n[:3]}():\n    return 2\n" for n in names})
    git(work, "reset", "-q", "--hard", a)
    c = _commit(work, {names[0]: "def f00():\n    return 3\n"})
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *names)
    await _round_of(store, work, a, b)
    await _abandon(store, a, f"{a}..{b}:1")
    monkeypatch.setattr(settings, "code_ingest_round_files", 25)
    asked: list[list[str]] = []
    heal = reconcile.heal

    async def spy(repo: Any, cfg: Any, head: str, paths: list[str], **kw: Any) -> Any:
        asked.append(list(paths))
        return await heal(repo, cfg, head, paths, **kw)

    monkeypatch.setattr(reconcile, "heal", spy)
    with monkeypatch.context() as cut:
        await _settle(store, work, a, _one_round(cut))
    assert asked == [names] and await _row(store) != ""
    if added:
        await _abandon(store, a, f"{a}..{c}:1")
    with monkeypatch.context() as cut:
        await _settle(store, work, a, _one_round(cut))
    assert asked[1] == (names if added else names[25:])
    await _settle(store, work, a)
    assert _live(store) == await _fresh(work, a, {n: "" for n in names})
    assert await _row(store) == ""


def _odd_name_commit(work: Path, content: str, name: bytes = b"\xff.py") -> str:
    """A commit of a name that is not UTF-8, made in git's index: not every disk holds it."""
    blob = subprocess.run(
        ["git", "-C", str(work), "hash-object", "-w", "--stdin"],
        input=content.encode(),
        capture_output=True,
        check=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(work), "update-index", "--index-info"],
        input=b"100644 " + blob + b"\t" + name + b"\n",
        check=True,
    )
    git(work, "commit", "-qm", "odd name")
    return git(work, "rev-parse", "HEAD").strip()


@pytest.mark.asyncio
async def test_a_path_no_build_reads_does_not_hold_the_row(tmp_path: Path) -> None:
    """The commit that left the branch changed a file whose name is not UTF-8. Ingest
    reads no file under such a name, so it has no row to repair."""
    work = tmp_path / "work"
    _commit(work, {"x.py": "def x():\n    return 1\n"})
    a = _odd_name_commit(work, "a = 1\n")
    b = _odd_name_commit(work, "a = 2\n")
    git(work, "reset", "-q", "--soft", a)
    store = _Store()
    await _index(store, work, a, "x.py")
    await _abandon(store, a, f"{a}..{b}:1")
    result = await _settle(store, work, a)
    assert result.errors == []
    assert await _row(store) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("settler", ["settle", "backfill"])
async def test_a_name_no_build_reads_does_not_keep_the_file_it_decodes_to(
    tmp_path: Path, settler: str
) -> None:
    """a's name that is not UTF-8 reads as the name of the file b adds."""
    work = tmp_path / "work"
    _commit(work, {"a_lib.py": A["a_lib.py"]})
    a = _odd_name_commit(work, "a = 1\n")
    b = _odd_name_commit(work, B["x.py"], "\ufffd.py".encode())
    git(work, "reset", "-q", "--soft", a)
    store = _Store()
    await _index(store, work, a, "a_lib.py")
    await _round_of(store, work, a, b)
    assert _of(store, "code_chunks", "\ufffd.py")
    if settler == "settle":
        await _abandon(store, a, f"{a}..{b}:1")
        assert (await _settle(store, work, a)).errors == []
        assert await _row(store) == ""
    else:
        run = _backfill_run(store, work, a, abandoned=f"{a}..{b}:1")
        tree = await gitrepo.ls_tree(str(work / ".git"), a)
        await code_backfill._retire_gone(run, tree, {"errors": 0})
    assert _live(store) == await _fresh(work, a, {"a_lib.py": ""})


@pytest.mark.asyncio
@pytest.mark.parametrize("settler", ["settle", "backfill"])
@pytest.mark.parametrize("table", ["code_caller_guards", "code_call_sites_unresolved"])
async def test_a_failed_retire_in_any_table_keeps_the_row(
    tmp_path: Path, table: str, settler: str
) -> None:
    work = tmp_path / "work"
    a = _commit(work, dict(A))
    b = _commit(work, {"new.py": B["new.py"]})
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *sorted(A))
    await _round_of(store, work, a, b)
    await _abandon(store, a, f"{a}..{b}:1")
    row = await _row(store)
    store.fail_inserts_into = table
    if settler == "settle":
        await _settle(store, work, a)
    else:
        run = _backfill_run(store, work, a, abandoned=row)
        counters = {"errors": 0}
        await code_backfill._retire_gone(run, sorted(A), counters)
        await code_backfill._clear_abandoned(run, code_backfill._unread(0, counters))
    assert await _row(store) == row
    store.fail_inserts_into = ""
    await _settle(store, work, a)
    assert _live(store) == await _fresh(work, a, A)
    assert await _row(store) == ""


@pytest.mark.asyncio
async def test_a_refused_file_whose_guards_cannot_be_read_keeps_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a's x.py is binary, so the settle retires what b wrote of it."""
    work = tmp_path / "work"
    a = _commit(work, {**A, "x.py": "\0"})
    b = _commit(work, {"x.py": B["x.py"]})
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *sorted(A))
    await _round_of(store, work, a, b)
    await _abandon(store, a, f"{a}..{b}:1")
    row = await _row(store)

    async def unread(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("the store did not answer")

    with monkeypatch.context() as patch:
        patch.setattr(_Store, "live_call_guards_for_paths", unread)
        patch.setattr(_Store, "live_call_guards_for_path", unread)
        await _settle(store, work, a)
    assert await _row(store) == row
    await _settle(store, work, a)
    assert _live(store) == await _fresh(work, a, A)
    assert await _row(store) == ""


@pytest.mark.asyncio
async def test_a_settle_reads_only_the_paths_that_have_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A commit may change thousands of files the entry never indexed."""
    work = tmp_path / "work"
    a = _commit(work, dict(A))
    b = _commit(work, {**B, **{f"other/{i}.py": "x = 1\n" for i in range(5)}})
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *sorted(A))
    store.fail_inserts_into = "code_files"
    await _round_of(store, work, a, b)
    store.fail_inserts_into = ""
    for rows in store.tables.values():
        for key in [k for k, r in rows.items() if r["path"].startswith("other/")]:
            del rows[key]
    await _abandon(store, a, f"{a}..{b}:1")
    asked: list[str] = []
    retire = ingest.retire_file

    async def retiring(*args: Any, **kw: Any) -> Any:
        asked.append(kw["path"])
        return await retire(*args, **kw)

    monkeypatch.setattr(ingest, "retire_file", retiring)
    await _settle(store, work, a)
    assert asked == ["new.py"]
    assert await _row(store) == ""


def _long(text: str, comment: str = "#") -> str:
    """`text` padded past `_CAP`, to a file no ingest reads."""
    return text + f"{comment} {'pad ' * 250}\n"


_CAP = 200
_LIBS = {p: A[p] for p in ("a_lib.py", "b_lib.py")}
_LONG = {"x.py": _long(A["x.py"]), SQL_TEST: _long(A[SQL_TEST], "--")}
_SHORT = {"x.py": B["x.py"], SQL_TEST: B[SQL_TEST]}


def _backfill_run(store: _Store, work: Path, head: str, **kw: Any) -> Any:
    return code_backfill._Run(
        repo=store,
        cfg=_entry(work),
        args=argparse.Namespace(),
        org=ORG,
        ns=NS,
        head=head,
        model_name=kit.MODEL,
        embedder=_Embedder(),
        denylist=denylist_for(_entry(work)),
        sem=asyncio.Semaphore(1),
        **kw,
    )


async def _backfill_read(store: _Store, work: Path, head: str, *paths: str) -> dict[str, int]:
    run = _backfill_run(store, work, head)
    for path in paths:
        await run.source(path)
    return run.counters


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["commit", "backfill", "in-memory"])
async def test_an_oversize_file_keeps_no_row_of_the_short_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """A file grows past the byte cap. Whoever records that leaves only its file row."""
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", _CAP)
    work = tmp_path / "work"
    a = _commit(work, {**_LIBS, **_SHORT})
    b = _commit(work, _LONG)
    store = _Store()
    await _index(store, work, a, *sorted({**_LIBS, **_SHORT}))
    if writer == "commit":
        await _round_of(store, work, a, b)
    elif writer == "backfill":
        await _backfill_read(store, work, b, *sorted(_LONG))
    else:
        for path, text in _LONG.items():
            await ingest_file(
                store,
                ORG,
                NS,
                path=path,
                source=text.encode(),
                commit_sha=b,
                embedding_model=kit.MODEL,
                embedder=_Embedder(),
            )
    fresh = _Store()
    await _index(fresh, work, a, *sorted(_LIBS))
    if writer == "in-memory":
        for path, text in _LONG.items():
            await ingest_file(
                fresh,
                ORG,
                NS,
                path=path,
                source=text.encode(),
                commit_sha=b,
                embedding_model=kit.MODEL,
            )
    else:
        await _index(fresh, work, b, *sorted(_LONG))
    assert _live(store) == _live(fresh)


@pytest.mark.asyncio
@pytest.mark.parametrize("sql", [_LONG[SQL_TEST], "\0" + "1" * 1050], ids=["text", "binary"])
async def test_a_rewind_to_an_oversize_file_keeps_no_row_of_the_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sql: str
) -> None:
    """a's file is past the byte cap and the abandoned commit made it short, so the settle
    records the size again, or refuses its bytes, and retires the commit's rows."""
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", _CAP)
    work = tmp_path / "work"
    a = _commit(work, {**_LIBS, **_LONG, SQL_TEST: sql})
    b = _commit(work, _SHORT)
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *sorted({**_LIBS, **_LONG}))
    await _round_of(store, work, a, b)
    await _abandon(store, a, f"{a}..{b}:1")
    result = await _settle(store, work, a)
    assert result.errors == []
    assert _live(store) == await _fresh(work, a, {**_LIBS, **_LONG})
    assert await _row(store) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["x.py", "x\ufffd.py"])
async def test_a_failed_write_of_a_settle_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """U+FFFD is a character a UTF-8 name may hold, not only what a broken one decodes to."""
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", _CAP)
    work = tmp_path / "work"
    a = _commit(work, {**_LIBS, name: _LONG["x.py"]})
    b = _commit(work, {name: _SHORT["x.py"]})
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *sorted({**_LIBS, name: ""}))
    await _round_of(store, work, a, b)
    await _abandon(store, a, f"{a}..{b}:1")
    row = await _row(store)
    store.fail_inserts_into = "code_files"
    await _settle(store, work, a)
    assert await _row(store) == row
    store.fail_inserts_into = ""
    await _settle(store, work, a)
    assert _live(store) == await _fresh(work, a, {**_LIBS, name: ""})
    assert await _row(store) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("settler", ["settle", "backfill"])
async def test_a_file_the_mirror_lacks_holds_the_row_whatever_its_name(
    tmp_path: Path, settler: str
) -> None:
    name = "x\ufffd.py"
    work = tmp_path / "work"
    a = _commit(work, {name: A["x.py"]})
    b = _commit(work, {name: B["x.py"]})
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, name)
    await _round_of(store, work, a, b)
    await _abandon(store, a, f"{a}..{b}:1")
    row = await _row(store)
    blob = git(work, "rev-parse", f"{a}:{name}").strip()
    (work / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    if settler == "settle":
        await _settle(store, work, a)
    else:
        run = _backfill_run(store, work, a, abandoned=row)
        await run.source(name)
        await code_backfill._clear_abandoned(run, code_backfill._unread(0, run.counters))
    assert await _row(store) == row


@pytest.mark.asyncio
@pytest.mark.parametrize("settler", ["settle", "backfill"])
async def test_a_path_outside_narrowed_prefixes_keeps_no_row_of_the_commit(
    tmp_path: Path, settler: str
) -> None:
    """The entry's prefixes narrow while the commit is abandoned. new.py has its chunks and no
    file row, so nothing but the settler finds it."""
    store, work, a, b = await _a_then_b(tmp_path)
    store.fail_inserts_into = "code_files"
    await _round_of(store, work, a, b)
    store.fail_inserts_into = ""
    await _abandon(store, a, f"{a}..{b}:1")
    assert _of(store, "code_chunks", "new.py")
    cfg = dataclasses.replace(_entry(work), path_prefixes=("tests/",))
    if settler == "settle":
        await ingest_pass._settle_abandoned(store, cfg, a, CodeIngestResult())
        assert await _row(store) == ""
    else:
        run = _backfill_run(store, work, a, abandoned=await _row(store))
        run.cfg = cfg
        await code_backfill._retire_gone(run, sorted(A), {"errors": 0})
    outside = [p for p in B if p != SQL_TEST]
    assert {
        t: rows for t in TABLES if (rows := [r for p in outside for r in _of(store, t, p)])
    } == {}


@pytest.mark.asyncio
async def test_a_failed_retire_of_an_oversize_file_keeps_its_file_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", _CAP)
    work = tmp_path / "work"
    a = _commit(work, _SHORT)
    b = _commit(work, _LONG)
    store = _Store()
    await _index(store, work, a, "x.py")
    before = store.live("code_files", ORG, NS)
    store.fail_inserts_into = "code_chunks"
    counters = await _backfill_read(store, work, b, "x.py")
    assert (counters["errors"], store.live("code_files", ORG, NS)) == (1, before)


# What `a` holds and `b` holds of a path the head reads less of than the commit wrote
_READS_LESS = {
    "no-parser": ({"tool": "not a script\n"}, {"tool": "#!/usr/bin/env python3\n" + B["x.py"]}),
    # read for its declarations alone (`exclude_generated`), and no parser takes it
    "generated-no-parser": (
        {"tool": "# @generated\nnot a script\n"},
        {"tool": "#!/usr/bin/env python3\n" + B["x.py"]},
    ),
    "chunker-raises": ({"x.py": A["x.py"]}, {"x.py": B["x.py"]}),
    "guards-raise": ({"x.py": A["x.py"]}, {"x.py": B["x.py"]}),
    "declined-calls-raise": ({"x.py": A["x.py"]}, {"x.py": B["x.py"]}),
    "language-changed": (
        {"tool": "#!/usr/bin/env bash\necho ok\n"},
        {"tool": "#!/usr/bin/env python3\n" + B["x.py"]},
    ),
    "facets-only-b-had": (
        {"x.py": A["x.py"]},
        {
            "x.py": 'import os\n\nURL = os.environ["SERVICE_URL"]\n',
            "tests/queries/0_stateless/02_new.sql": "-- Tags: no-parallel\nSELECT 3;\n",
        },
    ),
}


def _chunker_that_raises(monkeypatch: pytest.MonkeyPatch, marker: bytes) -> None:
    chunks = ingest.chunks_and_facets

    def raising(pf: Any, path: str, source: bytes, *args: Any) -> Any:
        if marker in source:
            raise RecursionError("too deep")
        return chunks(pf, path, source, *args)

    monkeypatch.setattr(ingest, "chunks_and_facets", raising)


def _disclosure_that_raises(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """The guards or the declined calls of a's x.py, which defines `run`, cannot be derived."""
    name = "_reconcile_call_guards" if case == "guards-raise" else "write_miss_diff"
    write = getattr(ingest_reconcile, name)

    async def raising(*args: Any, **kw: Any) -> Any:
        records = next(a for a in args if isinstance(a, list))
        if any(r.from_qualified_name.endswith("run") for r in records):
            raise RecursionError("too deep")
        return await write(*args, **kw)

    monkeypatch.setattr(ingest_reconcile, name, raising)


@pytest.mark.asyncio
@pytest.mark.parametrize("settler", ["settle", "backfill"])
@pytest.mark.parametrize("case", list(_READS_LESS))
async def test_a_file_the_head_reads_less_of_keeps_no_row_of_the_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, settler: str
) -> None:
    """`ingest_file` leaves the earlier rows of a file no parser takes, of one whose chunking
    failed, and the test facets of one that carries none now. A settler does not."""
    if case == "chunker-raises":
        _chunker_that_raises(monkeypatch, b"v1/sum")
    elif case.endswith("-raise"):
        _disclosure_that_raises(monkeypatch, case)
    elif case == "generated-no-parser":
        entry = functools.partial(_entry, exclude_generated=True)
        monkeypatch.setitem(globals(), "_entry", entry)
    before, after = _READS_LESS[case]
    work = tmp_path / "work"
    a = _commit(work, {**_LIBS, **before})
    b = _commit(work, after)
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *sorted({**_LIBS, **before}))
    await _round_of(store, work, a, b)
    assert _live(store) != await _fresh(work, a, {**_LIBS, **before})
    if settler == "settle":
        await _abandon(store, a, f"{a}..{b}:1")
        assert (await _settle(store, work, a)).errors == []
    else:
        run = _backfill_run(store, work, a, abandoned=f"{a}..{b}:1")
        async with RoundReads(store, ORG, NS) as reads:
            for path in sorted(before):
                _, source = await run.source(path)
                assert source is not None
                await run.one(reads, path, source)
        if case == "facets-only-b-had":  # the new file is the retire phase's
            await code_backfill._retire_gone(run, set(before) | set(_LIBS), {"errors": 0})
    assert _live(store) == await _fresh(work, a, {**_LIBS, **before})
    if settler == "settle":
        assert await _row(store) == ""


def _of(store: _Store, table: str, path: str) -> list[dict[str, Any]]:
    return [r for r in store.live(table, ORG, NS) if r["path"] == path]


@pytest.mark.asyncio
@pytest.mark.parametrize("writer", ["in-progress", "starts-between", "lands-between"])
async def test_a_backfill_retires_nothing_of_a_commit_being_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """A round writes a file's row last, so the chunks of a file the commit adds look like
    leftovers to a backfill at an earlier head."""
    store, work, a, b = await _a_then_b(tmp_path)

    async def starts() -> None:
        await store.set_state(ORG, NS, pass_stream.SLICE_KEY, f"{a}..{b}:0")

    async def lands() -> None:
        await _round_of(store, work, a, b)
        await store.set_state(ORG, NS, "git_head", b)
        await store.set_state(ORG, NS, pass_stream.SLICE_KEY, "")

    store.fail_inserts_into = "code_files"
    await _round_of(store, work, a, b)
    between = {"starts-between": starts, "lands-between": lands}.get(writer)
    if writer != "starts-between":
        await starts()
    read = store.paths_without_file_row

    async def reading(org: str, ns: str, model: str) -> set[str]:
        nonlocal between
        paths = await read(org, ns, model)
        if between is not None:
            hook, between = between, None
            await hook()
        return paths

    monkeypatch.setattr(store, "paths_without_file_row", reading)
    cursor = f"{a}..{'c' * 40}:1"
    await store.set_state(ORG, NS, pass_stream.ABANDONED_KEY, cursor)
    run = _backfill_run(store, work, a, abandoned=cursor)
    counters = {"errors": 0}
    await code_backfill._retire_gone(run, sorted(A), counters)
    assert _of(store, "code_chunks", "new.py")
    await code_backfill._clear_abandoned(run, code_backfill._unread(0, counters))
    assert await _row(store) == ("" if writer == "lands-between" else cursor)


_NEW_SQL = "tests/queries/0_stateless/02_new.sql"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("table", "path"),
    [
        ("code_edges", "new.py"),
        ("code_call_sites_unresolved", "new.py"),
        ("code_caller_guards", "new.py"),
        ("code_contract_facets", "new.py"),
        ("code_test_facets", _NEW_SQL),
    ],
)
async def test_a_backfill_retires_a_path_left_in_one_table(
    tmp_path: Path, table: str, path: str
) -> None:
    work = tmp_path / "work"
    a = _commit(work, dict(A))
    b = _commit(work, {**B, _NEW_SQL: "-- Tags: no-parallel\nSELECT 3;\n"})
    git(work, "reset", "-q", "--hard", a)
    store = _Store()
    await _index(store, work, a, *sorted(A))
    await _round_of(store, work, a, b)
    for other in set(TABLES) - {table}:
        rows = store.tables[other]
        for key in [k for k, r in rows.items() if r["path"] == path]:
            del rows[key]
    assert _of(store, table, path)
    run = _backfill_run(store, work, a, abandoned=f"{a}..{b}:1")
    await code_backfill._retire_gone(run, sorted(A), {"errors": 0})
    assert _of(store, table, path) == []
