"""loom.code_registrations on a live ClickHouse: the rows an ingest writes read back whole
and follow the file through an edit and a delete; the fill step reads the files indexed
without facts from the mirror, writes the rows an ingest would, and retires the rows of
paths the index no longer holds; the namespace purge leaves none."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import registration_fill, retire
from server.code.app.index.ingest import ingest_file, tombstone_file
from server.code.app.index.pass_budget import CodeIngestResult
from server.code.domain.extract.registrations import FACTS_VERSION, MAX_SOURCE_BYTES
from server.code.domain.git_blob import blob_sha
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo, build_row
from server.core.ch import get_client
from server.erasure.store import steps_memory
from server.settings import settings
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FIRST, SECOND = "a" * 40, "b" * 40
CMD = "src/commands.c"
SOURCE = b"""struct command { const char *name; int (*proc)(void); };
static int get_command(void) { return 0; }
static struct command commands[] = {
    {"get", get_command},
    {"set", set_command},
};
int call(struct command *cmd) { return cmd->proc(); }
"""
EDITED = SOURCE.replace(b'    {"set", set_command},\n', b"")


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


async def _count(org: str, ns: str, where: str = "1") -> int:
    row = await get_client().query_one(
        f"SELECT count() AS n FROM loom.code_registrations "
        f"WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {where}",
        {"org": org, "ns": ns},
    )
    return int(row["n"])


def _expected(source: bytes, sha: str, *, call_line: int) -> list[tuple[Any, ...]]:
    def fact(role: str, key: str, line: int, symbol: str, container: str = "") -> tuple[Any, ...]:
        return (role, key, line, 0, symbol, container, "", "cpp", FACTS_VERSION, sha)

    return [
        fact("field", "*.proc", 1, "proc", "command"),
        fact("field", "command#1", 1, "proc", "command"),
        fact("field_call", "command.proc", call_line, "call"),
        fact("file", "", 0, blob_sha(source)),
        fact("table", "command#1", 4, "get_command", "commands"),
    ]


async def test_the_rows_follow_a_file_through_an_edit_and_a_delete(ch_client: Any) -> None:
    org, ns = unique_org("registrations"), "code-registrations"
    await get_client().connect()
    repo = CodeRepo()

    await _ingest(repo, org, ns, CMD, SOURCE, FIRST)
    second = ("table", "command#1", 5, 0, "set_command", "commands", "", "cpp", FACTS_VERSION)
    first = sorted([*_expected(SOURCE, FIRST, call_line=7), (*second, FIRST)])
    assert await _facts(repo, org, ns, CMD) == first
    await _ingest(repo, org, ns, "src/other.c", SOURCE, FIRST)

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
    assert await _facts(repo, org, ns, "src/other.c") == first, "another file's rows stay"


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
    tree = {CMD: SOURCE, "src/big.c": big, "src/z.cpp": EDITED, "tools/a.py": b"X = 1\n"}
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

    cfg = RepoConfig(
        org=org,
        namespace=ns,
        repo="acme/engine",
        git_dir=str(tmp_path / ".git"),
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
        scip_checkout_dir="",
    )
    result = CodeIngestResult()
    await registration_fill.fill_registrations(repo, cfg, result)
    assert result.errors == []
    assert result.registration_files == 4, "the three C and C++ files, and the lost one"
    second = ("table", "command#1", 5, 0, "set_command", "commands", "", "cpp", FACTS_VERSION)
    assert await _facts(repo, org, ns, CMD) == sorted(
        [*_expected(SOURCE, head, call_line=7), (*second, head)]
    )
    assert await _facts(repo, org, ns, "src/z.cpp") == _expected(EDITED, head, call_line=6)
    for path, source in (("src/big.c", big), ("src/lost.c", b"int lost;\n")):
        (marker,) = await _facts(repo, org, ns, path)
        assert (marker[0], marker[4]) == ("file", blob_sha(source))
    assert await _facts(repo, org, ns, "tools/a.py") == []
    assert await _facts(repo, org, ns, "src/old.c") == []
    assert len(await _facts(repo, org, ns, "src/young.c")) == 1
    state = await repo.get_state(org, ns, registration_fill.STATE_KEY)
    assert state.startswith(f"{FACTS_VERSION}:")

    # nothing is left to read: an ingest of the same bytes finds the rows it would write
    langs = registration_fill.FACT_LANGS
    assert await repo.files_without_registrations(org, ns, langs, FACTS_VERSION, "", 10) == []
    owed = await repo.files_without_registrations(org, ns, langs, FACTS_VERSION + 1, CMD, 10)
    assert [(f["path"], f["blob"]) for f in owed] == [
        ("src/lost.c", blob_sha(b"int lost;\n")),
        ("src/z.cpp", blob_sha(EDITED)),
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
