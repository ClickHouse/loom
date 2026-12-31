"""The rows of loom.code_registrations: the per-file ingest key-diffs a path's facts and
writes nothing for bytes it has read, and the fill step reads the files whose facts are
missing, once each, then retires the rows of paths the index no longer holds."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from server.code.app.index import ingest, ingest_parse, ingest_reconcile, registration_fill
from server.code.app.index.pass_budget import CodeIngestResult, PassBudget
from server.code.app.index.round_reads import RoundReads
from server.code.domain.extract.registrations import (
    FACTS_VERSION,
    MAX_SOURCE_BYTES,
    UNREAD,
    Registration,
    registrations,
)
from server.code.domain.git_blob import blob_sha
from server.code.store.index import CodeRepo
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.code_fixtures import repo_config
from tests.unit.code_paths_kit import MemoryStore

ORG, NS, PATH, TABLE = "o", "n", "src/a.c", "code_registrations"
A, B = "a" * 40, "b" * 40
TWO = b"struct ops { int (*run)(void); };\nstruct ops t[] = { { run_a }, { run_b } };\n"
ONE = b"struct ops { int (*run)(void); };\nstruct ops t[] = { { run_a } };\n"


class _Store(MemoryStore):
    """`MemoryStore` with the reads an ingest and the fill step make besides."""

    tombstone_of = staticmethod(CodeRepo.tombstone_of)

    def __init__(self) -> None:
        super().__init__()
        self.unread: list[dict[str, Any]] = []  # the files the index holds, for the fill step
        self.orphans: list[str] = []
        self.graces: list[int] = []  # the age margin each orphan read was sent
        self.looks: list[str] = []

    async def name_candidates(self, *_: Any) -> dict[str, Any]:
        return {}

    async def files_without_registrations(
        self,
        org: str,
        ns: str,
        langs: Any,
        version: int,
        after: str,
        limit: int,
        retry_s: int,
    ) -> list[dict[str, Any]]:
        self.looks.append(after)
        # every row is younger than `retry_s`, so one of a blob that could not be read counts
        read = {
            r["path"]: r["symbol"]
            for r in self.live(TABLE, org, ns, role="file")
            if r["facts_version"] == UNREAD or r["facts_version"] >= version
        }
        owed = [f for f in self.unread if f["path"] > after and read.get(f["path"]) != f["blob"]]
        return owed[:limit]

    async def orphan_paths(
        self, org: str, ns: str, table: str, grace_s: int, limit: int
    ) -> list[str]:
        assert table == TABLE
        self.graces.append(grace_s)
        return [p for p in self.orphans if self.live(TABLE, org, ns, path=p)][:limit]

    def markers(self) -> dict[str, tuple[str, int]]:
        """The blob and the version of each path's `file` row."""
        rows = self.live(TABLE, ORG, NS, role="file")
        return {r["path"]: (r["symbol"], r["facts_version"]) for r in rows}

    def facts(self, path: str = PATH) -> list[tuple[str, str]]:
        return sorted((r["key"], r["symbol"]) for r in self.live(TABLE, ORG, NS, path=path))


def _broken_parse(path: str, source: bytes) -> Any:
    raise RuntimeError("the parse ended")


def _ingest(
    repo: Any, source: bytes, commit: str = A, error: str = "", *, path: str = PATH
) -> None:
    stats = asyncio.run(
        ingest.ingest_file(
            repo, ORG, NS, path=path, source=source, commit_sha=commit, embedding_model="m"
        )
    )
    assert stats.error.startswith(error) and bool(stats.error) == bool(error)


def _fill(repo: Any, budget: PassBudget | None = None) -> CodeIngestResult:
    result = CodeIngestResult()
    cfg = repo_config(org=ORG, namespace=NS)
    asyncio.run(registration_fill.fill_registrations(repo, cfg, result, budget=budget))
    return result


def _file(path: str, blob: str, size: int = 10) -> dict[str, Any]:
    return {"path": path, "lang": "cpp", "blob": blob, "size": size, "commit": A}


def test_an_ingest_writes_the_facts_once_and_tombstones_what_an_edit_removed() -> None:
    store = _Store()
    _ingest(store, TWO)
    assert store.facts() == [
        ("", blob_sha(TWO)),
        ("*.run", "run"),
        ("ops#0", "run"),
        ("ops#0", "run_a"),
        ("ops#0", "run_b"),
    ]
    first = store.written(TABLE)
    assert {(r["lang"], r["facts_version"], r["indexed_commit"]) for r in first} == {
        ("cpp", FACTS_VERSION, A)
    }

    _ingest(store, TWO, commit=B)
    assert store.written(TABLE) == first, "the same bytes: no row is written again"

    _ingest(store, ONE, commit=B)
    changed = store.written(TABLE)[len(first) :]
    # `run_b` was the second fact of its line and key; the facts that stay are not rewritten
    assert [(r["role"], r["symbol"]) for r in changed] == [
        ("file", blob_sha(ONE)),
        ("table", "run_b"),
    ]
    assert [r["tombstoned_at"] is None for r in changed] == [True, False]


def test_a_file_a_later_build_read_is_left_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store()
    monkeypatch.setattr(ingest_reconcile, "FACTS_VERSION", FACTS_VERSION + 1)
    _ingest(store, TWO)
    first = store.written(TABLE)
    monkeypatch.undo()
    _ingest(store, TWO)
    assert store.written(TABLE) == first
    # and one an earlier build read is read again under this build's rules
    monkeypatch.setattr(ingest_reconcile, "FACTS_VERSION", FACTS_VERSION + 2)
    _ingest(store, TWO)
    assert [r["role"] for r in store.written(TABLE)[len(first) :]] == ["file"]


def test_the_bytes_of_a_failed_parse_are_read_when_a_later_parse_of_them_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store()
    with monkeypatch.context() as m:
        m.setitem(ingest_parse._PARSERS, "cpp", _broken_parse)
        _ingest(store, TWO, error="parse")
    assert store.facts() == [("", blob_sha(TWO))]
    assert store.markers() == {PATH: (blob_sha(TWO), UNREAD)}

    _ingest(store, TWO)
    assert len(store.facts()) == 5 and store.markers() == {PATH: (blob_sha(TWO), FACTS_VERSION)}
    # facts read from these bytes stay when a later parse of them fails
    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", _broken_parse)
    _ingest(store, TWO, error="parse")
    assert len(store.facts()) == 5 and store.markers() == {PATH: (blob_sha(TWO), FACTS_VERSION)}


def test_a_failed_extraction_is_no_file_that_states_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: Any) -> Any:
        raise ValueError("a node without a name")

    async def read_blobs(_git_dir: str, blobs: list[str], **_: Any) -> dict[str, bytes | None]:
        return dict.fromkeys(blobs, TWO)

    monkeypatch.setattr(registration_fill, "read_blobs", read_blobs)
    ingested, filled = _Store(), _Store()
    filled.unread = [_file(PATH, blob_sha(TWO))]
    with monkeypatch.context() as m:
        m.setattr("server.code.domain.extract.registrations_c.table_facts", broken)
        _ingest(ingested, TWO)
        assert _fill(filled).errors == []
    assert caplog.text.count(f"registration facts failed for {PATH}: ValueError") == 2
    for store in (ingested, filled):
        assert store.markers() == {PATH: (blob_sha(TWO), UNREAD)}
        assert store.facts() == [("", blob_sha(TWO))]
    _ingest(ingested, TWO)
    assert len(ingested.facts()) == 5


def test_a_tree_nested_past_the_recursion_limit_states_its_facts() -> None:
    deep = b"int x = " + b"(" * 3_000 + b"1" + b")" * 3_000 + b";\n"
    source = TWO + deep + b"void go(struct ops *o) { o->run(); }\n"
    pf = ingest_parse.parse_file(PATH, source)
    assert pf is not None
    with pytest.raises(RecursionError):
        registrations(pf, PATH)
    found, version = asyncio.run(
        ingest_reconcile.read_registrations(pf, PATH, len(source), parsed=True)
    )
    assert version == FACTS_VERSION and ("ops.run", "go") in [(f.key, f.symbol) for f in found]


def test_a_failed_edge_stage_leaves_the_facts_read(monkeypatch: pytest.MonkeyPatch) -> None:
    async def failed(
        repo: Any, org: str, ns: str, pf: Any, path: str, commit: str, stats: Any, **_: Any
    ) -> bool:
        stats.error = "edges: RuntimeError"
        return False

    monkeypatch.setattr(ingest, "_run_edge_and_guard_stages", failed)
    store = _Store()
    _ingest(store, TWO, error="edges")
    assert store.markers() == {PATH: (blob_sha(TWO), FACTS_VERSION)}


def test_a_round_reads_the_rows_of_its_files_with_facts_in_one_statement() -> None:
    class _Rounds(_Store):
        def __init__(self) -> None:
            super().__init__()
            self.asked: list[list[str]] = []

        async def live_registrations_for_path(self, *_: Any) -> Any:
            raise AssertionError("read per file")

        async def live_registrations_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
            self.asked.append(sorted(paths))
            return await super().live_registrations_for_paths(org, ns, paths)

        async def name_candidate_views(self, *_: Any) -> Any:
            return {}, {}

    store = _Rounds()

    async def go() -> None:
        async with RoundReads(store, ORG, NS) as reads:
            await reads.prefetch({PATH: TWO, "src/b.py": b"X = 1\n", "src/c.go": b"package c\n"})
            await ingest.ingest_file(
                reads, ORG, NS, path=PATH, source=TWO, commit_sha=A, embedding_model="m",
                parsed=reads.parsed.get(PATH),
            )  # fmt: skip

    asyncio.run(go())
    assert store.asked == [[PATH, "src/b.py"]], "a Go file states no fact"
    assert len(store.facts()) == 5


@pytest.mark.parametrize(
    ("path", "source", "lang", "caller"),
    [
        ("src/a.ts", b'import { bus } from "./bus";\nbus.emit("k");\n', "typescript", "src/a.ts"),
        ("src/a.py", b'from .bus import bus\nbus.emit("k")\n', "python", "src/a.py"),
    ],
)
def test_an_ingest_writes_the_events_of_a_script(
    path: str, source: bytes, lang: str, caller: str
) -> None:
    store = _Store()
    stats = asyncio.run(
        ingest.ingest_file(
            store, ORG, NS, path=path, source=source, commit_sha=A, embedding_model="m"
        )
    )
    assert not stats.error
    [fact, marker] = sorted(store.live(TABLE, ORG, NS, path=path), key=lambda r: r["role"])
    assert (fact["role"], fact["key"], fact["line"], fact["symbol"]) == ("emit", "k", 2, caller)
    assert (fact["container"], fact["receiver"]) == ("bus", "module:src/bus#bus")
    assert (marker["role"], marker["symbol"]) == ("file", blob_sha(source))
    assert {(r["lang"], r["facts_version"]) for r in (fact, marker)} == {(lang, FACTS_VERSION)}


def test_the_facts_of_a_notebook_are_those_of_its_own_blob_and_size() -> None:
    def ingested(store: _Store, source: bytes) -> list[str]:
        stats = asyncio.run(
            ingest.ingest_file(
                store, ORG, NS, path="nb.ipynb", source=source, commit_sha=A, embedding_model="m"
            )
        )
        assert not stats.error
        return [r["key"] for r in store.live(TABLE, ORG, NS, path="nb.ipynb", role="emit")]

    cell = {"cell_type": "code", "source": ["bus.emit('k')\n"]}
    source = json.dumps({"cells": [cell], "metadata": {}}).encode()
    store = _Store()
    assert ingested(store, source) == ["k"]
    # what `code_files` says of the path, so neither the fill step nor an ingest reads it again
    assert store.markers() == {"nb.ipynb": (blob_sha(source), FACTS_VERSION)}
    first = store.written(TABLE)
    ingested(store, source)
    assert store.written(TABLE) == first

    # the limit is of the file: an output counts, though the parse leaves it out
    output = {"cells": [cell], "metadata": {"output": "x" * MAX_SOURCE_BYTES}}
    big, store = json.dumps(output).encode(), _Store()
    assert ingested(store, big) == []
    assert store.markers() == {"nb.ipynb": (blob_sha(big), FACTS_VERSION)}


def test_with_the_setting_off_nothing_is_written_or_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_registration_facts", False)
    store = _Store()
    store.unread = [_file(PATH, blob_sha(TWO))]
    _ingest(store, TWO)
    result = _fill(store)
    assert store.written(TABLE) == [] and TABLE not in store.reads
    assert store.looks == [] and store.state == {} and result.errors == []


def test_the_fill_step_reads_each_file_once_then_waits_a_day(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=registration_fill.logger.name)
    clock = ManualClock(t=1_000_000.0)
    monkeypatch.setattr(registration_fill.time, "time", clock.time)
    monkeypatch.setattr(settings, "code_ingest_max_pass_seconds", 600)
    store = _Store()
    asked: list[list[str]] = []
    big = _file("src/big.c", "f" * 40, size=MAX_SOURCE_BYTES + 1)
    store.unread = [_file(PATH, blob_sha(TWO)), big, _file("src/gone.c", "e" * 40)]
    store.orphans = ["src/old.c"]
    row = {"role": "table", "key": "ops.run", "line": 3, "ordinal": 0, "symbol": "run_old"}
    old = {"org": ORG, "namespace": NS, "path": "src/old.c", "version": 1, "tombstoned_at": None}
    asyncio.run(store.insert_rows(TABLE, [{**old, **row}]))

    async def read_blobs(_git_dir: str, blobs: list[str], **_: Any) -> dict[str, bytes | None]:
        asked.append(blobs)
        return {b: TWO if b == blob_sha(TWO) else None for b in blobs}

    monkeypatch.setattr(registration_fill, "read_blobs", read_blobs)
    result = _fill(store)
    assert result.errors == [] and not result.partial
    assert asked == [[blob_sha(TWO), "e" * 40]], "a file over the size is not asked for"
    # the file the mirror lacks and the one over the size have their `file` row, so the
    # step ends with the orphan sweep, which logs its tombstones rather than count them
    assert (result.registration_files, result.registration_rows) == (3, 5 + 1 + 1)
    assert "retired the registration facts of 1 path(s) with no file row" in caplog.text
    assert store.graces == [1200], "the sweep's margin is twice the pass deadline"
    assert store.facts() == sorted(
        [("", blob_sha(TWO)), ("*.run", "run"), ("ops#0", "run")]
        + [("ops#0", "run_a"), ("ops#0", "run_b")]
    )
    assert store.markers() == {
        PATH: (blob_sha(TWO), FACTS_VERSION),
        "src/big.c": ("f" * 40, FACTS_VERSION),
        "src/gone.c": ("e" * 40, UNREAD),
    }
    assert store.looks == ["", "src/gone.c"]
    assert store.facts("src/old.c") == [], "a path the index does not hold keeps no row"

    clock.advance(24 * 3600 - 1)
    _fill(store)
    assert len(store.looks) == 2, "no second look in the same day"
    clock.advance(1)
    _fill(store)
    assert len(store.looks) == 3
    # rules of a higher version are a reason to look at once
    monkeypatch.setattr(registration_fill, "FACTS_VERSION", FACTS_VERSION + 1)
    monkeypatch.setattr(ingest_reconcile, "FACTS_VERSION", FACTS_VERSION + 1)
    assert _fill(store).registration_files == 2
    assert store.looks[3:] == ["", "src/big.c"]
    assert asked[-1] == [blob_sha(TWO)]
    assert store.markers()[PATH] == (blob_sha(TWO), FACTS_VERSION + 1)


def test_the_fill_step_ends_with_a_file_that_does_not_parse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store()
    store.unread = [_file(PATH, blob_sha(TWO))]

    async def read_blobs(_git_dir: str, blobs: list[str], **_: Any) -> dict[str, bytes | None]:
        return dict.fromkeys(blobs, TWO)

    monkeypatch.setattr(registration_fill, "read_blobs", read_blobs)
    monkeypatch.setitem(ingest_parse._PARSERS, "cpp", _broken_parse)
    result = _fill(store)
    assert result.errors == [] and store.looks == ["", PATH]
    assert store.markers() == {PATH: (blob_sha(TWO), UNREAD)}
    state = asyncio.run(store.get_state(ORG, NS, registration_fill.STATE_KEY))
    assert state.startswith(f"{FACTS_VERSION}:")


def test_the_fill_step_reads_no_file_the_ingest_refuses_for_its_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store()
    store.unread = [_file(PATH, "c" * 40, size=101), _file("src/b.c", "d" * 40, size=100)]
    asked: list[tuple[list[str], int]] = []

    async def read_blobs(
        _git_dir: str, blobs: list[str], *, max_bytes_each: int, **_: Any
    ) -> dict[str, bytes | None]:
        asked.append((blobs, max_bytes_each))
        return dict.fromkeys(blobs, ONE)

    monkeypatch.setattr(registration_fill, "read_blobs", read_blobs)
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 100)
    _fill(store)
    assert asked == [(["d" * 40], 100)]
    # not read: a higher limit re-ingests the same bytes, and their facts are owed then
    assert store.markers()[PATH] == ("c" * 40, UNREAD)


def test_an_orphan_sweep_that_was_cut_goes_on_in_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(registration_fill, "_BATCH", 1)
    monkeypatch.setattr(registration_fill, "_FILES_PER_PASS", 2)
    store = _Store()
    store.orphans = ["a.c", "b.c", "c.c"]
    row = {"org": ORG, "namespace": NS, "role": "file", "key": "", "line": 0, "ordinal": 0}
    row |= {"symbol": A, "facts_version": FACTS_VERSION, "version": 1, "tombstoned_at": None}
    asyncio.run(store.insert_rows(TABLE, [{**row, "path": p} for p in store.orphans]))
    _fill(store)
    assert list(store.markers()) == ["c.c"] and store.state == {}
    _fill(store)
    assert store.markers() == {} and store.state != {}


def test_a_spent_budget_or_a_failure_leaves_the_rest_to_the_next_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store()
    store.unread = [_file(PATH, blob_sha(TWO))]
    result = _fill(store, PassBudget(started=0.0, stop_after=0.0))
    assert store.looks == [] and store.state == {}
    assert not result.partial, "nothing the pass owes waits for the step"

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("no mirror")

    monkeypatch.setattr(registration_fill, "read_blobs", broken)
    result = _fill(store)
    assert len(result.errors) == 1 and "registrations: RuntimeError" in result.errors[0]
    assert store.state == {} and store.written(TABLE) == []


def test_an_edit_to_a_guard_replaces_the_registration_at_the_same_line() -> None:
    store = _Store()
    path = "src/pay.py"
    top = b"from .bus import bus\ndef bill(): pass\n"
    call = b"bus.on('paid', bill)\n"
    for guard, expected in (
        (b"", "module:src/bus#bus"),
        (b"if enabled: ", "conditional:module:src/bus#bus"),
        (b"", "module:src/bus#bus"),
    ):
        source = top + guard + call
        _ingest(store, source, path=path)
        [fact] = store.live(TABLE, ORG, NS, path=path, role="on")
        assert (fact["key"], fact["line"], fact["receiver"]) == ("paid", 3, expected)
        assert store.markers() == {path: (blob_sha(source), FACTS_VERSION)}


def test_fill_replaces_an_unguarded_fact_of_the_same_blob(monkeypatch: pytest.MonkeyPatch) -> None:
    path = "src/pay.ts"
    source = (
        b"import {bus} from './bus';\nfunction bill() {}\n"
        b"function start() { if (!enabled) return; bus.on('paid', bill); }\n"
    )
    store = _Store()
    blob = blob_sha(source)
    store.unread = [{**_file(path, blob), "lang": "typescript"}]
    old = Registration("on", "paid", 3, "src.pay::bill", "bus", "module:src/bus#bus")
    rows = ingest_reconcile.registration_rows(ORG, NS, path, "typescript", [old], [], blob, A, 5)
    asyncio.run(store.insert_rows(TABLE, rows))

    async def read_blobs(_git_dir: str, blobs: list[str], **_: Any) -> dict[str, bytes]:
        assert blobs == [blob]
        return {blob: source}

    monkeypatch.setattr(registration_fill, "read_blobs", read_blobs)
    result = _fill(store)
    assert not result.errors and result.registration_files == 1
    [fact] = store.live(TABLE, ORG, NS, path=path, role="on")
    assert fact["receiver"] == "conditional:module:src/bus#bus"
    assert store.markers() == {path: (blob, FACTS_VERSION)}

    _ingest(store, source.replace(b"if (!enabled) return; ", b""), B, path=path)
    [fact] = store.live(TABLE, ORG, NS, path=path, role="on")
    assert fact["receiver"] == old.receiver


def test_event_target_refill_and_incremental_dispatch_match_a_clean_ingest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = "src/pay.ts"
    source = (
        b"import { bus } from './bus';\nfunction bill() {}\n"
        b"bus.addEventListener('paid', bill);\nfunction pay() { bus.dispatchEvent(new Event('paid')); }\n"
    )
    store = _Store()
    blob = blob_sha(source)
    store.unread = [{**_file(path, blob), "lang": "typescript"}]
    old = Registration("on", "paid", 3, "src.pay::bill", "bus", "module:src/bus#bus")
    rows = ingest_reconcile.registration_rows(ORG, NS, path, "typescript", [old], [], blob, A, 6)
    asyncio.run(store.insert_rows(TABLE, rows))

    async def read_blobs(_git_dir: str, blobs: list[str], **_: Any) -> dict[str, bytes]:
        assert blobs == [blob]
        return {blob: source}

    monkeypatch.setattr(registration_fill, "read_blobs", read_blobs)
    result = _fill(store)
    assert not result.errors and result.registration_files == 1
    assert {r["role"] for r in store.live(TABLE, ORG, NS)} == {"file", "listen", "dispatch"}

    def live(repo: _Store) -> list[tuple[Any, ...]]:
        return sorted(
            (r["role"], r["key"], r["line"], r["symbol"], r["receiver"])
            for r in repo.live(TABLE, ORG, NS)
        )

    for edit in (
        source,
        source.replace(b"Event('paid')", b"Event(channel)"),
        source.replace(b"dispatchEvent(new Event('paid'))", b"emit('paid')"),
    ):
        if edit != source:
            _ingest(store, edit, B, path=path)
        clean = _Store()
        _ingest(clean, edit, B, path=path)
        assert live(store) == live(clean)
        assert store.markers() == {path: (blob_sha(edit), FACTS_VERSION)}
