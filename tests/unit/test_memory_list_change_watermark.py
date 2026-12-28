"""Memory.list carries a change watermark.

The Memories view refetches a 100-row page, a total and a today-count under
FINAL every 8 s. The answer carries the newest version among the rows that hold a version
the request may read; a caller that sends it back gets `unchanged` with no rows when none
of them moved — one small read, and one more for a request that reads rows of the
namespace's derived shadow."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from server.memory import store as memory_repo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

SHADOW = "team~derived"
# A version stays in the table until ClickHouse merges it into its row's newest: a merge
# here would fold the versions a case writes.
_NO_MERGE = "ALTER TABLE loom.memory MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1"


class _Calls:
    version = 0
    lists = 0
    counts = 0


def _listed(**more: Any) -> Any:
    from server.memory.api.models_crud import MemoryListInput

    return MemoryListInput(org="acme", namespace="team", agent="*", limit=100, **more)


class _Shadow:
    """`team` and its derived shadow as the store answers a request whose label scope reads
    the shadow's sets 3 and 5: each name's newest version (`namespace_version`), and the
    newest among the shadow's rows the request may read, those of every set it reads and,
    asked with `kept_sets`, those of its person's kept rows (`readable_shadow_version`)."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, own: int, shadow: int) -> None:
        from server.core import label_scope

        self.newest = {"team": own, SHADOW: shadow}
        self.readable = self.kept = shadow
        self.asked: list[tuple[int, ...]] = []

        async def namespace_version(org: str, ns: str, **kw: Any) -> int:
            return self.newest[ns]

        async def readable_shadow_version(org: str, label: Any, *, kept_sets: Any = ()) -> int:
            self.asked.append(tuple(kept_sets))
            return self.kept if kept_sets else self.readable

        async def scope(org: str, targets: Any, **kw: Any) -> label_scope.LabelScope:
            return label_scope.LabelScope(targets=("team",), shadows={SHADOW: (3, 5)})

        monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
        monkeypatch.setattr(memory_repo, "readable_shadow_version", readable_shadow_version)
        monkeypatch.setattr(label_scope, "scope", scope)

    def write(self, version: int, *, read: bool, kept: bool = False) -> None:
        """A write stored in the shadow alone at `version`: one the request may read with
        `read`, a kept row of its person with `kept`."""
        self.newest[SHADOW] = version
        if read:
            self.readable = version
        if kept:
            self.kept = version


def _stored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *sets: int) -> KeptCH:
    """`loom.memory` on clickhouse-local, read by the store's own two watermark statements
    for a request whose label scope reads `sets` of `team`'s shadow."""
    from server.core import label_scope
    from server.memory.store import reads

    kept = KeptCH(tmp_path, ddl("memory"), _NO_MERGE)

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        return await reads.namespace_version(org, ns, ch=kept)

    async def readable_shadow_version(org: str, label: Any, *, kept_sets: Any = ()) -> int:
        return await reads.readable_shadow_version(org, label, kept_sets=kept_sets, ch=kept)

    async def scope(org: str, targets: Any, **kw: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("team",), shadows={SHADOW: sets})

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "readable_shadow_version", readable_shadow_version)
    monkeypatch.setattr(label_scope, "scope", scope)
    return kept


async def _version(kept: KeptCH, namespace: str, key: str, version: int, label: int = 0) -> None:
    """One version of `key` in `namespace` under the label set `label`, a part of its own."""
    row = {"org": "acme", "namespace": namespace, "agent": "x", "memory_key": key, "value": "v"}
    await kept.insert("loom.memory", [row | {"label_set_id": label, "version": version}])


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch):
    from server.memory.app.query import reset_list_counts_cache

    reset_list_counts_cache()
    _Calls.version, _Calls.lists, _Calls.counts = 0, 0, 0

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        _Calls.version += 1
        return 4200

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        _Calls.lists += 1
        return []

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        _Calls.counts += 1
        return 0

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)


@pytest.mark.asyncio
async def test_a_matching_known_version_answers_unchanged_with_one_read() -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list

    out = await _handle_memory_list(
        MemoryListInput(org="acme", namespace="team", agent="*", limit=100, known_version=4200),
        None,
    )
    assert out.unchanged is True and out.entries == [] and out.total == 0 and out.today == 0
    assert out.namespace_version == "4200"
    assert (_Calls.version, _Calls.lists, _Calls.counts) == (1, 0, 0), "no page, no total, no today"


@pytest.mark.asyncio
async def test_a_stale_or_absent_known_version_gets_the_full_answer_with_the_watermark() -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list

    out = await _handle_memory_list(
        MemoryListInput(org="acme", namespace="team", agent="*", limit=100, known_version=4199),
        None,
    )
    assert out.unchanged is False and out.namespace_version == "4200"
    assert (_Calls.lists, _Calls.counts) == (1, 2)

    out2 = await _handle_memory_list(
        MemoryListInput(org="acme", namespace="team", agent="*", limit=100), None
    )
    assert out2.unchanged is False and out2.namespace_version == "4200"
    # The same version remembers its two counts
    assert (_Calls.lists, _Calls.counts) == (2, 2)


@pytest.mark.asyncio
async def test_a_shadow_write_the_request_reads_moves_the_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A labelled or kept write of a new key, and a disclosure in place, store a version in
    the namespace's derived shadow and none in the namespace. The watermark of a request
    that may read the write moves, so its poll reads the page and counts again."""
    from server.memory.app.query import _handle_memory_list

    store = _Shadow(monkeypatch, own=4200, shadow=4100)
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4200"
    store.write(4300, read=True)
    polled = await _handle_memory_list(_listed(known_version="4200"), None)
    assert polled.unchanged is False and polled.namespace_version == "4300"
    assert (_Calls.lists, _Calls.counts) == (2, 4)
    same = await _handle_memory_list(_listed(known_version="4300"), None)
    assert same.unchanged is True and (_Calls.lists, _Calls.counts) == (2, 4)


@pytest.mark.asyncio
async def test_a_shadow_write_the_request_may_not_read_leaves_the_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write stored in the shadow of a row the request reads no version of moves no
    watermark of that request: its poll answers unchanged. A list that reads the page
    counts again all the same, under the newest version of the whole shadow, which covers
    a revision whose earlier version a merge dropped."""
    from server.memory.app.query import _handle_memory_list

    store = _Shadow(monkeypatch, own=4200, shadow=4100)
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4200"
    store.write(4300, read=False)
    polled = await _handle_memory_list(_listed(known_version="4200"), None)
    assert polled.unchanged is True and polled.namespace_version == "4200"
    assert (_Calls.lists, _Calls.counts) == (1, 2), "no page, no total, no today"
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4200"
    assert _Calls.counts == 4, "the shadow's newest version moved: counted again"
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4200"
    assert _Calls.counts == 4, "the same two versions remember the counts"


@pytest.mark.asyncio
async def test_an_empty_namespace_never_answers_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list

    async def zero(org: str, ns: str, **kw: Any) -> int:
        return 0

    monkeypatch.setattr(memory_repo, "namespace_version", zero)
    out = await _handle_memory_list(
        MemoryListInput(org="acme", namespace="team", agent="*", limit=100, known_version=0), None
    )
    assert out.unchanged is False and _Calls.lists == 1


@pytest.mark.asyncio
async def test_a_nanosecond_version_round_trips_as_a_string(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The version is above 2^53; a JavaScript client rounds it as a number
    (…253051 comes back as …253000 and never matches)."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list

    big = 1789763207370253051

    async def nsv(org: str, ns: str, **kw: Any) -> int:
        return big

    monkeypatch.setattr(memory_repo, "namespace_version", nsv)
    full = await _handle_memory_list(
        MemoryListInput(org="acme", namespace="team", agent="*", limit=10), None
    )
    assert full.namespace_version == str(big)
    same = await _handle_memory_list(
        MemoryListInput(org="acme", namespace="team", agent="*", limit=10, known_version=str(big)),
        None,
    )
    assert same.unchanged is True
    rounded = await _handle_memory_list(
        MemoryListInput(
            org="acme", namespace="team", agent="*", limit=10, known_version=1789763207370253000
        ),
        None,
    )
    assert rounded.unchanged is False


def test_the_poll_field_is_hidden_from_the_mcp_listing() -> None:
    """The watermark is the dashboard's; an agent never sends it, and every
    listed property is paid for on every turn, on every listing that carries memory.list."""
    from server.transport.mcp_schemas import _strip_blob_fields_from_knowledge

    schema = {
        "properties": {"namespace": {"type": "string"}, "known_version": {"type": "integer"}},
        "required": [],
    }
    out = _strip_blob_fields_from_knowledge("memory.list", schema)
    assert "known_version" not in out["properties"] and "namespace" in out["properties"]
    assert _strip_blob_fields_from_knowledge("memory.get", schema) is schema


def test_the_watermark_read_has_no_final_and_no_value_column() -> None:
    # the autouse fixture fakes the function; read the module text instead
    from server.memory.store import reads

    text = inspect.getsource(reads)
    start = text.index("async def namespace_version(")
    src = text[start : text.index("\n\n\nasync def", start)]
    sql = src.split('"""')[3]
    assert "max(version)" in sql and "FINAL" not in sql and "value" not in sql


@pytest.mark.asyncio
async def test_the_shadow_watermark_reads_the_rows_that_hold_a_version_the_scope_admits() -> None:
    """One statement with no FINAL and no value column: the newest version among the
    shadow's rows, whatever their label, whose identity is among the shadow's rows of the
    label sets the scope reads, of the kept sets alone when asked."""
    from server.core import label_scope
    from server.memory.store import reads

    seen: list[tuple[str, dict[str, Any]]] = []

    class _Client:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            seen.append((" ".join(sql.split()), dict(params)))
            return {"v": 4300}

    label = label_scope.LabelScope(targets=("team",), shadows={SHADOW: (3, 5)})
    client: Any = _Client()
    assert await reads.readable_shadow_version("acme", label, ch=client) == 4300
    assert await reads.readable_shadow_version("acme", label, kept_sets=(3,), ch=client) == 4300
    row = "org, namespace, agent, user_id, session_id, memory_key"
    held = f"AND ({row}) IN ( SELECT {row} FROM loom.memory WHERE org = {{org:String}} AND "
    for sql, bound in seen:
        assert "FINAL" not in sql and "value" not in sql
        rows, _, readable = sql.partition(held)
        # The shadow's rows by name alone, and no row of the namespace itself.
        assert rows == (
            "SELECT max(version) AS v FROM loom.memory "
            "WHERE org = {org:String} AND namespace IN {lk_n:Array(String)} "
        )
        assert bound["lk_n"] == [SHADOW] and "team" not in bound.values()
        # The label sets the scope reads decide which rows, in the inner read alone.
        assert readable.startswith("((namespace = {ls_s0:String} AND label_set_id IN {ls_l0:")
        assert (bound["ls_s0"], list(bound["ls_l0"])) == (SHADOW, [3, 5])
    (every, bound), (kept, kept_bound) = seen
    assert "kept_sets" not in bound and "kept_sets" not in every
    assert kept.endswith("AND label_set_id IN {kept_sets:Array(UInt64)} )")
    assert kept_bound["kept_sets"] == [3]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_revision_the_request_may_not_read_moves_the_watermark_of_a_row_it_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A row the request lists is revised under a label set it does not read, which takes
    the row out of its list: its poll with the version it knows reads the page again. A
    write of a row the request reads no version of moves nothing."""
    from server.memory.app.query import _handle_memory_list

    kept = _stored(tmp_path, monkeypatch, 3)
    await _version(kept, "team", "plain", 4000)
    await _version(kept, SHADOW, "listed", 4100, 3)
    await _version(kept, SHADOW, "others", 4150, 9)
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4100"
    await _version(kept, SHADOW, "listed", 4300, 9)
    polled = await _handle_memory_list(_listed(known_version="4100"), None)
    assert polled.unchanged is False and polled.namespace_version == "4300"
    assert _Calls.lists == 2, "the page is read again"
    await _version(kept, SHADOW, "others", 4400, 9)
    same = await _handle_memory_list(_listed(known_version="4300"), None)
    assert same.unchanged is True and (same.namespace_version, _Calls.lists) == ("4300", 2)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_a_kept_row_revised_out_of_the_kept_sets_moves_the_kept_lists_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A kept row's new version under a set that is none of the person's kept sets takes it
    off the kept list: the list's poll with the version it knows reads the page again. A
    write of a row that holds no kept version of the person moves nothing, one the request
    may read included."""
    from server.memory.app import kept_count
    from server.memory.app.query import _handle_memory_list

    async def kept_list_sets(org: str, namespace: str) -> tuple[int, ...]:
        return (3,)

    monkeypatch.setattr(kept_count, "kept_list_sets", kept_list_sets)
    kept = _stored(tmp_path, monkeypatch, 3, 6)
    await _version(kept, "team", "plain", 4000)
    await _version(kept, SHADOW, "mine", 4100, 3)
    await _version(kept, SHADOW, "labelled", 4150, 6)
    only = {"kept_only": True}
    assert (await _handle_memory_list(_listed(**only), None)).namespace_version == "4100"
    await _version(kept, SHADOW, "mine", 4300, 6)
    polled = await _handle_memory_list(_listed(**only, known_version="4100"), None)
    assert polled.unchanged is False and polled.namespace_version == "4300"
    assert _Calls.lists == 2, "the page is read again"
    await _version(kept, SHADOW, "labelled", 4400, 6)
    same = await _handle_memory_list(_listed(**only, known_version="4300"), None)
    assert same.unchanged is True and (same.namespace_version, _Calls.lists) == ("4300", 2)


@pytest.mark.asyncio
async def test_a_version_the_rows_were_read_under_is_the_only_one_served(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write between the version sample and the row read leaves the rows newer than the
    version, so the answer names no version rather than one that covers rows it does not."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list

    seen = iter([4200, 4201])

    async def moving(org: str, ns: str, **kw: Any) -> int:
        return next(seen)

    monkeypatch.setattr(memory_repo, "namespace_version", moving)
    out = await _handle_memory_list(
        MemoryListInput(org="acme", namespace="team", agent="*", limit=100, offset=100), None
    )
    assert out.namespace_version == ""


@pytest.mark.asyncio
async def test_a_kept_list_watches_the_persons_kept_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A kept list's rows are the person's kept rows of the namespace's derived shadow, so
    its watermark is the newest version among those: a kept write of the person moves it,
    and no other write stored in the shadow does, one the request may read included."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import kept_count
    from server.memory.app.query import _handle_memory_list

    async def kept_list_sets(org: str, namespace: str) -> tuple[int, ...]:
        return (3,)

    monkeypatch.setattr(kept_count, "kept_list_sets", kept_list_sets)
    store = _Shadow(monkeypatch, own=4200, shadow=4100)
    kept = {"org": "acme", "namespace": "team", "agent": "*", "kept_only": True}
    out = await _handle_memory_list(MemoryListInput(**kept, limit=100), None)
    assert out.namespace_version == "4100" and _Calls.lists == 1
    assert store.asked == [(3,), (3,)], "the person's kept sets, before the page and after it"
    store.write(4300, read=True, kept=True)
    moved = await _handle_memory_list(MemoryListInput(**kept, known_version="4100"), None)
    assert moved.unchanged is False and moved.namespace_version == "4300"
    store.write(4400, read=True)
    same = await _handle_memory_list(MemoryListInput(**kept, known_version="4300"), None)
    assert same.unchanged is True and same.namespace_version == "4300"


@pytest.mark.asyncio
async def test_a_kept_list_of_no_kept_row_names_no_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import kept_count
    from server.memory.app.query import _handle_memory_list

    async def no_kept_set(org: str, namespace: str) -> tuple[int, ...]:
        return ()

    monkeypatch.setattr(kept_count, "kept_list_sets", no_kept_set)
    store = _Shadow(monkeypatch, own=4200, shadow=4100)
    kept = {"org": "acme", "namespace": "team", "agent": "*", "kept_only": True}
    out = await _handle_memory_list(MemoryListInput(**kept, known_version="4100"), None)
    assert (out.unchanged, out.namespace_version, out.entries) == (False, "", [])
    assert store.asked == [] and _Calls.lists == 0
