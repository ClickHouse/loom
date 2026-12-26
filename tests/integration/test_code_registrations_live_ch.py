"""loom.code_registrations on a live ClickHouse: the rows an ingest writes read back whole
and follow the file through an edit and a delete; the fill step reads the files indexed
without facts from the mirror, writes the rows an ingest would, and retires the rows of
paths the index no longer holds; code.symbol and code.callers say where a function is
registered and what may call it, from those rows or from the text a request sends; the
namespace purge leaves none."""

from __future__ import annotations

import subprocess
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.api.models_symbol import CodeCallersInput, CodeSymbolInput
from server.code.app import registrations as served
from server.code.app.index import registration_fill, retire
from server.code.app.index.ingest import ingest_file, tombstone_file
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.app.symbol import handle_code_callers, handle_code_symbol
from server.code.domain.extract.registrations import FACTS_VERSION, MAX_SOURCE_BYTES, UNREAD
from server.code.domain.git_blob import blob_sha
from server.code.domain.index.repos import RepoConfig, set_registry_repos
from server.code.store.index import CodeRepo, build_row
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now_seconds
from server.erasure.store import steps_memory
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FIRST, SECOND = "a" * 40, "b" * 40
CMD, OTHER = "src/commands.c", "src/other.c"
SOURCE = b"""struct command { const char *name; int (*proc)(void); };
static int get_command(void) { return 0; }
static struct command commands[] = {
    {"get", get_command},
    {"set", set_command},
};
int call(struct command *cmd) { return cmd->proc(); }
"""
EDITED = SOURCE.replace(b'    {"set", set_command},\n', b"")
EVENTS, HANDLES = "tools/a.py", "tools/b.py"
EMIT = b'from .bus import bus\nbus.emit("k")\n'
HANDLER = b'from .bus import bus\ndef handle(e):\n    pass\nbus.on("k", handle)\n'
PACKAGE = "tools/__init__.py"


def _text(value: Any) -> str:
    return value.decode().rstrip("\x00") if isinstance(value, bytes) else str(value)


def _fact(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row["role"],
        row["key"],
        int(row["line"]),
        int(row["ordinal"]),
        row["symbol"],
        row["container"],
        row["receiver"],
        row["lang"],
        int(row["facts_version"]),
        _text(row["indexed_commit"]),
    )


async def _facts(repo: CodeRepo, org: str, ns: str, path: str) -> list[tuple[Any, ...]]:
    rows = await repo.live_registrations_for_path(org, ns, path)
    assert all((r["org"], r["namespace"], r["path"]) == (org, ns, path) for r in rows)
    return sorted(_fact(r) for r in rows)


async def _ingest(repo: CodeRepo, org: str, ns: str, path: str, source: bytes, sha: str) -> None:
    stats = await ingest_file(
        repo, org, ns, path=path, source=source, commit_sha=sha, embedding_model="m"
    )
    assert not stats.error and not stats.skipped


def _config(org: str, ns: str, git_dir: str) -> RepoConfig:
    return RepoConfig(
        org=org,
        namespace=ns,
        repo="acme/engine",
        git_dir=git_dir,
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
        scip_checkout_dir="",
    )


async def _count(org: str, ns: str, where: str = "1") -> int:
    row = await get_client().query_one(
        f"SELECT count() AS n FROM loom.code_registrations "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {where}",
        {"org": org, "ns": ns},
    )
    return int(row["n"])


def _expected(source: bytes, sha: str, *, call_line: int, path: str = CMD) -> list[tuple[Any, ...]]:
    def fact(role: str, key: str, line: int, symbol: str, container: str = "") -> tuple[Any, ...]:
        return (role, key, line, 0, symbol, container, "", "cpp", FACTS_VERSION, sha)

    return [
        fact("field", "*.proc", 1, "proc", "command"),
        fact("field", "command#1", 1, "proc", "command"),
        fact("field_call", "command.proc", call_line, "call"),
        fact("file", "", 0, blob_sha(source)),
        fact("table", "command#1", 4, f"{path}::get_command", "commands"),
    ]


def _second(sha: str) -> tuple[Any, ...]:
    """The entry of `SOURCE` whose function another file defines."""
    return ("table", "command#1", 5, 0, "set_command", "commands", "", "cpp", FACTS_VERSION, sha)


async def test_the_rows_follow_a_file_through_an_edit_and_a_delete(ch_client: Any) -> None:
    org, ns = unique_org("registrations"), "code-registrations"
    await get_client().connect()
    repo = CodeRepo()

    await _ingest(repo, org, ns, CMD, SOURCE, FIRST)
    first = sorted([*_expected(SOURCE, FIRST, call_line=7), _second(FIRST)])
    assert await _facts(repo, org, ns, CMD) == first
    await _ingest(repo, org, ns, OTHER, SOURCE, FIRST)
    other = await _facts(repo, org, ns, OTHER)
    assert other == sorted([*_expected(SOURCE, FIRST, call_line=7, path=OTHER), _second(FIRST)])

    written = await _count(org, ns)
    await _ingest(repo, org, ns, CMD, SOURCE, SECOND)
    assert await _count(org, ns) == written, "the same bytes write no row"

    await _ingest(repo, org, ns, CMD, EDITED, SECOND)
    kept = {f[:4]: f for f in _expected(EDITED, FIRST, call_line=6)}
    for role, key, line in (("file", "", 0), ("field_call", "command.proc", 6)):
        kept[role, key, line, 0] = (*kept[role, key, line, 0][:-1], SECOND)
    assert await _facts(repo, org, ns, CMD) == sorted(kept.values()), "a fact that stays is kept"

    await tombstone_file(repo, org, ns, path=CMD, embedding_model="m")
    assert await _facts(repo, org, ns, CMD) == []
    assert await _facts(repo, org, ns, OTHER) == other, "another file's rows stay"


async def _created(
    org: str, ns: str, path: str, *, tombstones: bool
) -> list[tuple[tuple[Any, ...], int]]:
    """Each version of `path`'s rows without a tombstone, or of its tombstones, as its fact
    and its `created_at` in epoch seconds, sorted: a second version of a fact is a second
    entry."""
    rows = await get_client().query_all(
        "SELECT role, key, line, ordinal, toUnixTimestamp(created_at) AS created "
        "FROM loom.code_registrations WHERE org = {org:String} AND namespace = {ns:String} "
        "AND path = {path:String} AND (tombstoned_at IS NOT NULL) = {tombstones:Bool}",
        {"org": org, "ns": ns, "path": path, "tombstones": tombstones},
    )
    return sorted(
        ((r["role"], r["key"], int(r["line"]), int(r["ordinal"])), int(r["created"])) for r in rows
    )


async def test_a_row_carries_the_time_it_was_written_and_its_tombstone_keeps_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("registrations"), "code-registrations"
    await get_client().connect()
    repo = CodeRepo()

    # The row builder's clock an hour back: a row stamped by ClickHouse's default at its
    # insert, or again when its tombstone is built, would read later.
    written_at = naive_utc_now_seconds() - timedelta(hours=1)
    with monkeypatch.context() as m:
        m.setattr("server.code.store.index.rows._now", lambda: written_at)
        await _ingest(repo, org, ns, CMD, SOURCE, FIRST)
    stamp = int(written_at.replace(tzinfo=UTC).timestamp())
    facts = [*_expected(SOURCE, FIRST, call_line=7), _second(FIRST)]
    expected = sorted((f[:4], stamp) for f in facts)
    assert await _created(org, ns, CMD, tombstones=False) == expected

    await tombstone_file(repo, org, ns, path=CMD, embedding_model="m")
    assert await _created(org, ns, CMD, tombstones=True) == expected


async def test_the_answers_say_where_a_function_is_registered_and_what_may_call_it(
    ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("registrations"), "code-registrations"
    await get_client().connect()
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(served, "BOUND_S", 5.0)  # the server of a test run is shared
    set_registry_repos([_config(org, ns, "")], frozenset())
    repo = CodeRepo()
    await _ingest(repo, org, ns, CMD, SOURCE, FIRST)
    for path, source in ((EVENTS, EMIT), ("tools/gone.py", HANDLER), (HANDLES, HANDLER)):
        await _ingest(repo, org, ns, path, source, FIRST)
    await tombstone_file(repo, org, ns, path="tools/gone.py", embedding_model="m")

    async def ask(answer: Any, model: Any, name: str, **sent: Any) -> tuple[list[str], Any]:
        out = await answer(model(org=org, namespace=ns, name=name, **sent))
        return [r.text for r in out.registrations], out

    try:
        table = [
            "registered in `commands` (field `proc` of `struct command`) at `src/commands.c:4`"
        ]
        assert (await ask(handle_code_symbol, CodeSymbolInput, "get_command"))[0] == table
        texts, out = await ask(handle_code_callers, CodeCallersInput, "get_command")
        assert texts == table and out.edges == [] and out.candidate_sites.total == 0
        # a second file with a function of the same name and parameters takes its one row
        await _ingest(repo, org, ns, OTHER, SOURCE, FIRST)
        others = [t.replace(CMD, OTHER) for t in table]
        assert (await ask(handle_code_symbol, CodeSymbolInput, "get_command"))[0] == others
        assert (await ask(handle_code_callers, CodeCallersInput, "get_command"))[0] == others

        texts, out = await ask(handle_code_callers, CodeCallersInput, "handle")
        assert texts == ["handles `'k'` on `bus` at `tools/b.py:4`"]
        [group] = out.candidate_sites.groups
        assert [(s.path, s.line, s.reason) for s in group.sites] == [(EVENTS, 2, "same_event")]

        moved = {"working_files": {HANDLES: "\n" + HANDLER.decode()}}
        gone = {"working_deleted": [EVENTS]}
        for answer, model in (
            (handle_code_symbol, CodeSymbolInput),
            (handle_code_callers, CodeCallersInput),
        ):
            texts, _ = await ask(answer, model, "handle", **moved)
            assert texts == ["handles `'k'` on `bus` at `tools/b.py:5`"], "of the text sent"
        _, out = await ask(handle_code_callers, CodeCallersInput, "handle", **gone)
        assert out.candidate_sites.total == 0, "the call is in a file that was deleted"

        # the compiler tier's row of a function, under the name that tier gives it
        await _ingest(repo, org, ns, PACKAGE, HANDLER.replace(b"handle", b"start"), FIRST)
        [parser] = await repo.symbols_by_name(org, ns, "start")
        assert parser["qualified_name"] == "tools.__init__::start"
        compiler = {"tier": "scip", "qualified_name": "tools::start", "symbol_id": "compiler"}
        await repo.insert_rows("code_symbols", [{**parser, **compiler}])
        for answer, model in (
            (handle_code_symbol, CodeSymbolInput),
            (handle_code_callers, CodeCallersInput),
        ):
            texts, _ = await ask(answer, model, "start")
            assert texts == ["handles `'k'` on `bus` at `tools/__init__.py:4`"]
    finally:
        set_registry_repos([], frozenset())


async def test_the_fill_step_reads_what_was_indexed_without_facts_and_a_purge_leaves_none(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def git(*args: str) -> str:
        identity = ["-c", "user.email=it@example.com", "-c", "user.name=it"]
        done = subprocess.run(
            ["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    org, ns = unique_org("registrations-fill"), "code-registrations"
    await get_client().connect()
    repo = CodeRepo()
    big = b"int x;\n" * (MAX_SOURCE_BYTES // 7 + 1)
    tree = {
        CMD: SOURCE,
        "src/big.c": big,
        "src/z.cpp": EDITED,
        EVENTS: EMIT,
        "lib/a.go": b"package a\n",
    }
    git("init", "-q", "-b", "main")
    for path, source in tree.items():
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_bytes(source)
    git("add", ".")
    git("commit", "-q", "-m", "first")
    head = git("rev-parse", "HEAD")

    # the index as a build without the table left it, and one file no commit holds
    monkeypatch.setattr(settings, "code_registration_facts", False)
    for path, source in {**tree, "src/lost.c": b"int lost;\n"}.items():
        await _ingest(repo, org, ns, path, source, head)
    assert await _count(org, ns) == 0
    monkeypatch.undo()

    # rows whose file went while no build retired them: one past the grace, one young
    day_ns = 24 * 3600 * 10**9
    old = build_row("code_registrations", org=org, namespace=ns, role="table", key="a[]")
    old |= {"path": "src/old.c", "symbol": "gone", "version": int(old["version"]) - day_ns}
    young = {**old, "path": "src/young.c", "version": int(old["version"]) + day_ns}
    await repo.insert_rows("code_registrations", [old, young])

    cfg = _config(org, ns, str(tmp_path / ".git"))
    result = CodeIngestResult()
    await registration_fill.fill_registrations(repo, cfg, result)
    assert result.errors == []
    assert result.registration_files == 5, "the C, C++ and Python files, and the lost one"
    assert await _facts(repo, org, ns, CMD) == sorted(
        [*_expected(SOURCE, head, call_line=7), _second(head)]
    )
    assert await _facts(repo, org, ns, "src/z.cpp") == _expected(
        EDITED, head, call_line=6, path="src/z.cpp"
    )
    for path, source, version in (
        ("src/big.c", big, FACTS_VERSION),
        ("src/lost.c", b"int lost;\n", UNREAD),
    ):
        (marker,) = await _facts(repo, org, ns, path)
        assert (marker[0], marker[4], marker[8]) == ("file", blob_sha(source), version)
    assert await _facts(repo, org, ns, EVENTS) == [
        ("emit", "k", 2, 0, EVENTS, "bus", "module:tools/bus#bus", "python", FACTS_VERSION, head),
        ("file", "", 0, 0, blob_sha(EMIT), "", "", "python", FACTS_VERSION, head),
    ]
    assert await _facts(repo, org, ns, "lib/a.go") == []
    assert await _facts(repo, org, ns, "src/old.c") == []
    assert len(await _facts(repo, org, ns, "src/young.c")) == 1
    state = await repo.get_state(org, ns, registration_fill.STATE_KEY)
    assert state.startswith(f"{FACTS_VERSION}:")

    # nothing is left to read: an ingest of the same bytes finds the rows it would write
    async def owed(version: int, after: str, retry_s: int) -> list[tuple[str, str]]:
        langs = registration_fill.FACT_LANGS
        files = await repo.files_without_registrations(org, ns, langs, version, after, 10, retry_s)
        return [(f["path"], f["blob"]) for f in files]

    lost = ("src/lost.c", blob_sha(b"int lost;\n"))
    assert await owed(FACTS_VERSION, "", 3600) == []
    assert await owed(FACTS_VERSION, "", 0) == [lost], "tried again once the wait is over"
    assert await owed(FACTS_VERSION + 1, CMD, 0) == [
        lost,
        ("src/z.cpp", blob_sha(EDITED)),
        (EVENTS, blob_sha(EMIT)),
    ]
    written = await _count(org, ns)
    await _ingest(repo, org, ns, CMD, SOURCE, head)
    assert await _count(org, ns) == written

    await steps_memory.purge_code_index_by_namespace(
        org,
        [ns],
        code_tables=retire.code_tables_keyed_by_namespace,
        refresh_views=retire.refresh_code_views,
        ch=get_client(),
    )
    assert await _count(org, ns) == 0


async def test_a_c_file_that_outgrows_the_ingest_loses_its_old_facts(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    org, ns = unique_org("registrations-grown"), "code-registrations"
    await get_client().connect()
    repo = CodeRepo()
    await _ingest(repo, org, ns, CMD, EDITED, FIRST)
    assert await _facts(repo, org, ns, CMD) == _expected(EDITED, FIRST, call_line=6)

    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", len(EDITED))
    stats = await ingest_file(
        repo, org, ns, path=CMD, source=SOURCE, commit_sha=SECOND, embedding_model="m"
    )
    assert stats.error.startswith("skipped")
    (file,) = await repo.live_files_for_path(org, ns, CMD)
    assert file["lang"] == "cpp", "the row of a file that was not parsed names its language"

    result = CodeIngestResult()
    await registration_fill.fill_registrations(repo, _config(org, ns, str(tmp_path)), result)
    assert (result.errors, result.registration_files) == ([], 1)
    marker = ("file", "", 0, 0, blob_sha(SOURCE), "", "", "cpp", UNREAD, SECOND)
    assert await _facts(repo, org, ns, CMD) == [marker]
