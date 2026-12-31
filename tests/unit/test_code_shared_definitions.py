"""The definition another file holds comes back before the dependents step reads what a
commit changed (`shared_definitions.settled_changes`): which files may get the row, which
rows are written, what is reported as removed, and how many statements it costs."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index import shared_definitions
from server.code.app.index.denylist import Denylist
from server.code.app.index.dependents import CommitDelta
from server.code.app.index.gitrepo import BlobTooLarge, GitTimedOut
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.domain.git_blob import blob_sha

pytest.importorskip("tree_sitter_cpp")

_WORK = b"namespace Demo {\nint work() { return 1; }\n}\n"
_BOTH = b"namespace Demo {\nint other() { return 2; }\nint work() { return 1; }\n}\n"
_OLD, _NEW = "a" * 40, "b" * 40
_OWNER, _STAYS = "src/z.cpp", "src/a.cpp"


def _ids(source: bytes) -> dict[str, str]:
    pf, error = parse_for_ingest("src/x.cpp", source)
    assert pf is not None and not error
    return {s.name: s.id for s in pf.symbols if s.kind == "function"}


_WORK_ID = _ids(_WORK)["work"]
_LOST = {_OWNER: [["work", _WORK_ID]]}


class _Repo:
    """The rows the step reads: each file's source as indexed, and who owns each symbol."""

    def __init__(self, files: dict[str, bytes], tagged: dict[str, list[str]]) -> None:
        self.files, self.tagged = files, tagged  # path -> source; symbol id -> paths
        self.owners: dict[str, str] = {}
        self.versions: dict[str, int] = {}
        self.blobs: dict[str, str] = {}
        self.reads: list[str] = []
        self.symbols: list[dict[str, Any]] = []
        self.settled: set[Any] = set()

    async def live_symbols_for_paths(
        self, _org: str, _ns: str, paths: list[str], tier: str
    ) -> dict[str, list[dict[str, Any]]]:
        assert tier == "treesitter"
        self.reads.append("symbols")
        return {
            p: [{"name": "f", "symbol_id": i} for i, at in self.owners.items() if at == p]
            for p in paths
        }

    async def symbol_versions(
        self, _org: str, _ns: str, ids: list[str]
    ) -> dict[str, tuple[int, bool]]:
        self.reads.append("versions")
        return {i: (self.versions.get(i, 1), i in self.owners) for i in ids}

    async def paths_tagging_symbols(
        self, _org: str, _ns: str, ids: list[str], _model: str
    ) -> dict[str, list[str]]:
        self.reads.append("tags")
        return {i: self.tagged[i] for i in ids if i in self.tagged}

    async def file_rows_for_paths(
        self, _org: str, _ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        return {
            p: {"indexed_commit": _OLD, "blob_sha": self.blobs.get(p, blob_sha(self.files[p]))}
            for p in paths
            if p in self.files
        }

    async def insert_rows(self, table: str, rows: list[dict[str, Any]]) -> None:
        assert table == "code_symbols"
        self.symbols += rows
        self.owners.update({r["symbol_id"]: r["path"] for r in rows})

    async def set_repair_done(self, _org: str, _ns: str, head: str, evidence: set[Any]) -> None:
        assert head == _NEW
        self.settled |= evidence


class _Git:
    def __init__(self, tree: dict[str, bytes]) -> None:
        self.tree = tree
        self.shown: list[str] = []

    async def blob_ids_at(
        self, _git: str, shas: tuple[str, ...], paths: set[str]
    ) -> dict[str, dict[str, str]]:
        assert shas == (_NEW,)
        return {_NEW: {p: blob_sha(self.tree[p]) for p in paths if p in self.tree}}

    async def show_file(self, _git: str, sha: str, path: str, *, max_bytes: int) -> bytes:
        assert sha == _NEW
        self.shown.append(path)
        source = self.tree[path]
        if len(source) > max_bytes:
            raise BlobTooLarge(path, len(source), "c" * 40, max_bytes, source[:10])
        return source


async def _settle(
    repo: _Repo, owed: dict[str, list[list[str]]], git: _Git, denylist: Denylist | None = None
) -> CommitDelta:
    async def scope() -> shared_definitions.Scope:
        return shared_definitions.Scope("m", ("src/",), denylist or Denylist())

    stats = await shared_definitions.settled_changes(
        repo,
        "o",
        "n",
        "/git",
        _NEW,
        owed,
        gitrepo=git,
        load_scope=scope,
    )
    return CommitDelta.from_stats(stats, set(owed))


@pytest.mark.asyncio
async def test_a_commit_that_retires_no_symbol_sends_no_statement_for_it() -> None:
    repo = _Repo({}, {})
    repo.owners = {_WORK_ID: _STAYS}
    delta = await _settle(repo, {_OWNER: [], _STAYS: [["f", _WORK_ID]]}, _Git({}))
    assert repo.reads == ["symbols"]
    assert delta.empty


@pytest.mark.asyncio
async def test_a_symbol_no_other_file_holds_costs_two_statements() -> None:
    repo, git = _Repo({}, {}), _Git({})
    owed = {f"src/{n}.cpp": [["work", f"id{n}"]] for n in range(300)}
    delta = await _settle(repo, owed, git)
    assert repo.reads == ["symbols", "versions", "tags"], "for the commit, not for each file"
    assert delta.names_removed == {"work"} and len(delta.symbols_tombstoned) == 300
    assert repo.symbols == [] and git.shown == []


@pytest.mark.asyncio
async def test_the_file_that_stays_gets_the_row_and_nothing_reads_as_removed() -> None:
    repo = _Repo({_STAYS: _BOTH}, {_WORK_ID: [_STAYS]})
    delta = await _settle(repo, _LOST, _Git({_STAYS: _BOTH}))
    (row,) = repo.symbols
    assert (row["path"], row["qualified_name"], row["start_line"]) == (_STAYS, "Demo::work", 3)
    assert row["tombstoned_at"] is None
    assert row["indexed_commit"] == _OLD, "the commit of the file's own row"
    assert delta.names_added == {"work"}, "a file written while the row was gone binds again"
    assert not delta.names_removed and not delta.symbols_tombstoned


@pytest.mark.asyncio
async def test_the_row_is_above_a_tombstone_of_a_faster_clock() -> None:
    repo = _Repo({_STAYS: _WORK}, {_WORK_ID: [_STAYS]})
    repo.versions = {_WORK_ID: 2**63}
    await _settle(repo, _LOST, _Git({_STAYS: _WORK}))
    assert [r["version"] for r in repo.symbols] == [2**63 + 1]


@pytest.mark.asyncio
async def test_the_repair_record_names_the_row_before_it_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _Repo({_STAYS: _WORK}, {_WORK_ID: [_STAYS]})
    write = repo.insert_rows

    async def check(table: str, rows: list[dict[str, Any]]) -> None:
        (row,) = rows
        named = {(d.path, d.row_id, d.version) for d in repo.settled}
        assert named == {(_STAYS, _WORK_ID, row["version"])}
        await write(table, rows)

    monkeypatch.setattr(repo, "insert_rows", check)
    await _settle(repo, _LOST, _Git({_STAYS: _WORK}))
    assert len(repo.symbols) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "why",
    [
        "gone-at-the-commit",
        "other-bytes-at-the-commit",
        "no-file-row",
        "no-blob-recorded",
        "excluded",
        "outside-the-prefixes",
        "binary",
        "too-large",
        "lost-it-too",
    ],
)
async def test_a_file_the_index_may_not_hold_gets_no_row(
    why: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 200)
    path = {"outside-the-prefixes": "lib/a.cpp", "lost-it-too": _OWNER}.get(why, _STAYS)
    source = {"binary": _WORK + b"\0", "too-large": _WORK + b"//" * 200}.get(why, _WORK)
    repo, git = _Repo({path: source}, {_WORK_ID: [path]}), _Git({path: source})
    if why == "gone-at-the-commit":
        git.tree = {}
    elif why == "other-bytes-at-the-commit":
        git.tree = {path: _BOTH}
    elif why == "no-file-row":
        repo.files = {}
    elif why == "no-blob-recorded":
        repo.blobs = {path: ""}
    denylist = Denylist(patterns=(path,)) if why == "excluded" else None
    delta = await _settle(repo, _LOST, git, denylist)
    assert repo.symbols == []
    assert delta.symbols_tombstoned == {_WORK_ID}


@pytest.mark.asyncio
async def test_no_number_of_other_files_hides_the_one_that_holds_it() -> None:
    dead = [f"src/m{n}.cpp" for n in range(20)]
    edited = {f"src/n{n}.cpp": b"int spare() { return 0; }\n" for n in range(20)}
    files = {**edited, _STAYS: _WORK}
    repo = _Repo(files, {_WORK_ID: [*dead, *files]})
    await _settle(repo, _LOST, _Git(files))
    assert [r["path"] for r in repo.symbols] == [_STAYS]


@pytest.mark.asyncio
@pytest.mark.parametrize("failures", [1, 2])
async def test_a_parse_that_could_not_run_is_tried_once_more(
    failures: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    runs: list[str] = []
    parse = shared_definitions.parse_with_outcome

    def flaky(path: str, source: bytes) -> tuple[Any, str, bool]:
        runs.append(path)
        return parse(path, source) if len(runs) > failures else (None, "parse: timeout", False)

    monkeypatch.setattr(shared_definitions, "parse_with_outcome", flaky)
    repo = _Repo({_STAYS: _WORK}, {_WORK_ID: [_STAYS]})
    with caplog.at_level("WARNING", logger=shared_definitions.logger.name):
        delta = await _settle(repo, _LOST, _Git({_STAYS: _WORK}))
    assert len(runs) == 2
    assert len(repo.symbols) == 2 - failures
    assert delta.symbols_tombstoned == ({_WORK_ID} if failures == 2 else set())
    said = [r.getMessage() for r in caplog.records]
    assert [_STAYS in m and "1 definitions" in m for m in said] == [True] * (failures - 1)


@pytest.mark.asyncio
async def test_a_file_that_raises_in_the_parse_does_not_fail_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def parse(path: str, source: bytes) -> Any:
        raise ValueError("no answer")

    monkeypatch.setattr(shared_definitions, "parse_with_outcome", parse)
    repo = _Repo({_STAYS: _WORK}, {_WORK_ID: [_STAYS]})
    delta = await _settle(repo, _LOST, _Git({_STAYS: _WORK}))
    assert delta.symbols_tombstoned == {_WORK_ID}


@pytest.mark.asyncio
async def test_a_git_read_that_fails_fails_the_step(monkeypatch: pytest.MonkeyPatch) -> None:
    async def times_out(*_a: Any, **_k: Any) -> bytes:
        raise GitTimedOut("timed out")

    git = _Git({_STAYS: _WORK})
    monkeypatch.setattr(git, "show_file", times_out)
    with pytest.raises(GitTimedOut):
        await _settle(_Repo({_STAYS: _WORK}, {_WORK_ID: [_STAYS]}), _LOST, git)


@pytest.mark.asyncio
async def test_a_file_read_for_one_batch_does_not_take_a_symbol_tagged_in_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`a.cpp` holds both functions; a full index gives `work` to `b.cpp`, written later."""
    monkeypatch.setattr(shared_definitions, "_BATCH", 1)
    ids, files = _ids(_BOTH), {_STAYS: _BOTH, "src/b.cpp": _WORK}
    repo = _Repo(files, {ids["other"]: [_STAYS], ids["work"]: list(files)})
    sizes: list[int] = []
    write = repo.insert_rows

    async def count(table: str, rows: list[dict[str, Any]]) -> None:
        sizes.append(len(rows))
        await write(table, rows)

    monkeypatch.setattr(repo, "insert_rows", count)
    await _settle(repo, {_OWNER: [["other", ids["other"]], ["work", ids["work"]]]}, _Git(files))
    assert repo.owners == {ids["other"]: _STAYS, ids["work"]: "src/b.cpp"}
    assert sizes == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("wrote", [0, 1, 2])
async def test_a_step_that_is_cut_off_goes_on_from_what_it_wrote(
    wrote: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No chunk tags `other` here: it is written before `work`, the symbol its file is read
    for, so a retry that finds `work` live has lost nothing."""
    monkeypatch.setattr(shared_definitions, "_BATCH", 1)
    ids = _ids(_BOTH)
    repo = _Repo({_STAYS: _BOTH, "src/b.cpp": b"int f() { return 1; }\n"}, {})
    last = _ids(repo.files["src/b.cpp"])["f"]
    repo.tagged = {ids["work"]: [_STAYS], last: ["src/b.cpp"]}
    owed = {_OWNER: [["work", ids["work"]], ["other", ids["other"]], ["f", last]]}
    write = repo.insert_rows

    async def cut(table: str, rows: list[dict[str, Any]]) -> None:
        if len(repo.symbols) == wrote:
            raise ConnectionError("cut off")
        await write(table, rows)

    monkeypatch.setattr(repo, "insert_rows", cut)
    with pytest.raises(ConnectionError):
        await _settle(repo, owed, _Git(repo.files))
    monkeypatch.setattr(repo, "insert_rows", write)
    delta = await _settle(repo, owed, _Git(repo.files))
    written = [r["symbol_id"] for r in repo.symbols]
    assert sorted(written) == sorted([*ids.values(), last]), "once each"
    assert not delta.symbols_tombstoned
