"""A pull request's sent files over a live index: two Python files are ingested, one is sent
edited, and code.callers and code.callees read both directions as the sent text has them.
Handlers run in this process; skips without LOOM_CH_HOST."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.observability import degradations
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

NS = "code-overlay"
UTIL, APP = "pkg/util.py", "pkg/app.py"
UTIL_TEXT = "def load():\n    return 1\n\n\ndef store():\n    return 2\n"
APP_TEXT = """\
from pkg.util import load, store


def run():
    load()
    return store()


def idle():
    return 0
"""
COMMIT = "a" * 40


async def _ingest(org: str, files: dict[str, str]) -> None:
    from server.code.app.index.ingest import ingest_file
    from server.code.store.index import CodeRepo

    for path, text in files.items():
        await ingest_file(
            CodeRepo(),
            org,
            NS,
            path=path,
            source=text.encode(),
            commit_sha=COMMIT,
            embedding_model="fake-ngram-1024",
        )


@pytest.fixture
async def indexed(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    """The org whose code namespace holds both files."""
    from server.code.app.index import pr_overlay
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    org = unique_org("overlay")
    entry = RepoConfig(
        org=org,
        namespace=NS,
        repo="acme/widgets",
        git_dir="",
        git_remote="https://github.com/acme/widgets.git",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([entry], frozenset())
    pr_overlay.reset_cache_for_tests()
    await _ingest(org, {UTIL: UTIL_TEXT, APP: APP_TEXT})
    await CodeRepo().set_state(org, NS, "git_head", COMMIT)
    yield org
    set_registry_repos([], frozenset())
    pr_overlay.reset_cache_for_tests()


async def _hop(org: str, direction: str, name: str, **sent: Any) -> list[tuple[Any, ...]]:
    from server.code.api.models_symbol import CodeCallersInput
    from server.code.app.symbol.graph import handle_code_callees, handle_code_callers

    handler = handle_code_callers if direction == "callers" else handle_code_callees
    with degradations.unit():
        out = await handler(CodeCallersInput(org=org, namespace=NS, name=name, **sent))
        assert degradations.current() == []
    return sorted((e.from_symbol, e.to_symbol, e.path, e.line, e.resolved) for e in out.edges)


async def test_a_sent_file_answers_in_place_of_its_index_rows(indexed: str) -> None:
    run, idle = "pkg.app::run", "pkg.app::idle"
    load, store = "pkg.util::load", "pkg.util::store"
    assert await _hop(indexed, "callees", run) == [
        (run, load, APP, 5, True),
        (run, store, APP, 6, True),
    ]
    # `load` is no longer called by `run`, `store` is one line lower, `idle` calls `load`
    now = APP_TEXT.replace("    load()\n", "    a = 1\n    b = 2\n").replace(
        "return 0", "return load()"
    )
    sent = {"pr_number": 7, "pr_files": {APP: now}}
    assert await _hop(indexed, "callees", run, **sent) == [(run, store, APP, 7, True)]
    assert await _hop(indexed, "callers", store, **sent) == [(run, store, APP, 7, True)]
    assert await _hop(indexed, "callers", load, **sent) == [(idle, load, APP, 11, True)]
    # nothing was written
    assert await _hop(indexed, "callers", load) == [(run, load, APP, 5, True)]


async def test_a_removed_definition_leaves_its_callers_unresolved(indexed: str) -> None:
    now = UTIL_TEXT.replace("def store", "def save")
    got = await _hop(indexed, "callers", "pkg.util::store", pr_number=8, pr_files={UTIL: now})
    assert got == [("pkg.app::run", "pkg.util::store", APP, 6, False)]


async def test_the_declined_calls_of_a_sent_file_are_counted_in_its_text(indexed: str) -> None:
    from server.code.api.models_symbol import CodeCallersInput
    from server.code.app.symbol.graph import handle_code_callers

    call = "def {}(thing):\n    thing.save()\n"
    one, two = "pkg/one.py", "pkg/two.py"
    stores = "class A:\n    def save(self): pass\n\n\nclass B:\n    def save(self): pass\n"
    await _ingest(indexed, {"pkg/stores.py": stores, one: call.format("f"), two: call.format("g")})

    async def declined(**sent: Any) -> tuple[int, int]:
        name = "pkg.stores::A::save"
        out = await handle_code_callers(
            CodeCallersInput(org=indexed, namespace=NS, name=name, **sent)
        )
        return out.ambiguous_calls, out.unresolved_calls

    assert await declined() == (2, 0)
    twice = call.format("f") + "\n\n" + call.format("h")
    for text, count in (("def f(thing):\n    return 1\n", 1), (twice, 3)):
        assert await declined(pr_number=10, pr_files={one: text}) == (count, 0)


async def test_a_table_keeps_the_callers_whose_sql_is_in_the_sent_files(
    indexed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SQL of a string calls the table by the name of its statement."""
    from server.settings import settings

    monkeypatch.setattr(settings, "code_sql_statement_records", True)
    table, go, ts = "db.schema::events", "jobs/store.go", "web/store.ts"
    files = {
        "db/schema.sql": "CREATE TABLE events (id UInt64) ENGINE = Memory;\n",
        go: 'package jobs\n\nfunc Load() {\n\tdb.Query("SELECT id FROM events")\n}\n',
        ts: "const all = `SELECT id FROM events`;\n",
    }
    await _ingest(indexed, files)
    before = await _hop(indexed, "callers", table)
    assert [(path, line) for _, _, path, line, _ in before] == [(go, 4), (ts, 1)]
    sent = {go: files[go].replace("func", "// a note\nfunc"), ts: "\n" + files[ts]}
    after = await _hop(indexed, "callers", table, pr_number=9, pr_files=sent)
    assert after == [(caller, to, path, line + 1, ok) for caller, to, path, line, ok in before]


async def test_the_ids_defined_outside_read_by_the_primary_key(
    indexed: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.store.index import CodeRepo

    repo = CodeRepo()
    rows = (await repo.live_symbols_for_paths(indexed, NS, [UTIL, APP], "treesitter")).values()
    keys = [(r["qualified_name"], r["symbol_id"]) for of_path in rows for r in of_path]
    ids = {symbol_id for name, symbol_id in keys if name.startswith("pkg.app")}
    assert len(ids) == 2 and await repo.ids_defined_outside(indexed, NS, keys, {UTIL}) == ids
    assert await repo.ids_defined_outside(indexed, NS, keys, {UTIL, APP}) == set()

    asked: list[tuple[str, dict[str, Any]]] = []

    async def query_all(sql: str, params: dict[str, Any]) -> list[Any]:
        asked.append((sql, params))
        return []

    monkeypatch.setattr(repo._ch, "query_all", query_all)
    await repo.ids_defined_outside(indexed, NS, keys, {UTIL})
    [(sql, params)] = asked
    explained = ch_client.query(f"EXPLAIN indexes = 1 {sql}", parameters=params)
    plan = [str(row[0]) for row in explained.result_rows]
    at = next(i for i, line in enumerate(plan) if "PrimaryKey" in line)
    used = [line.strip("│ ") for line in plan[at + 2 : at + 7]]
    assert used == ["org", "namespace", "tier", "qualified_name", "symbol_id"], plan
