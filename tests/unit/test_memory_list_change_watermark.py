"""Memory.list carries a change watermark.

The Memories view refetches a 100-row page, a total and a today-count under
FINAL every 8 s. The answer carries the newest version among the rows of the namespace and
of its derived shadow that the request reads, under its label scope and inside its read
scope; a caller that sends it back gets `unchanged` with no rows while it stands — the load
of the request's label scope and the read of the newest version among the namespace's rows
it reads, and one read more for a request that reads rows of the shadow. A write to a row
the request is not served moves neither the watermark nor the key of the counts the list
remembers."""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta
from functools import partial
from typing import Any

import pytest

from server.memory import store as memory_repo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

SHADOW = "team~derived"
# A removal entry of `team`'s rows that lapsed and the request does not hold, and one whose
# holder a request that could not read the removals still holds (`LabelScope.allowed`).
REMOVED = "src#1:everyone"
HELD = "mine#1:everyone"
# The time the list reads while a case runs: the key of its remembered counts ends in the
# UTC day, so the lists of one case fall on one day.
NOON = datetime(2031, 5, 1, 12)


class _Calls:
    version = 0
    lists = 0
    counts = 0


def _listed(**more: Any) -> Any:
    from server.memory.api.models_crud import MemoryListInput

    return MemoryListInput(org="acme", namespace="team", agent="*", limit=100, **more)


class _Shadow:
    """`team` and its derived shadow as the store answers a request whose label scope reads
    the shadow's sets 3 and 5: the newest version among the namespace's rows the request
    reads (`namespace_version`), and the newest among the shadow's rows the request may
    read, those of every set it reads and, asked with `kept_sets`, those of its person's
    kept rows (`readable_shadow_version`). `newest[SHADOW]` is the newest version of the
    whole shadow, which any shadow write moves and which neither the watermark nor the
    count key may read: a list that read it would answer or count apart from a world
    without a write it may not read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, own: int, shadow: int) -> None:
        from server.core import label_scope

        self.newest = {"team": own, SHADOW: shadow}
        self.readable = self.kept = shadow
        self.asked: list[tuple[int, ...]] = []

        async def namespace_version(org: str, ns: str, **kw: Any) -> int:
            return self.newest[ns]

        async def readable_shadow_version(
            org: str, label: Any, *, kept_sets: Any = (), **kw: Any
        ) -> int:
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


@pytest.fixture(autouse=True)
def _fakes(monkeypatch: pytest.MonkeyPatch):
    from server.memory.app import query

    query.reset_list_counts_cache()
    monkeypatch.setattr(query, "naive_utc_now", lambda: NOON)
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
async def test_the_counts_are_read_again_on_the_next_utc_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`today` counts the rows created since UTC midnight, so the key of the remembered
    counts ends in the UTC day: the first list of the next day counts again."""
    from server.memory.app import query

    for _ in range(2):
        assert (await query._handle_memory_list(_listed(), None)).namespace_version == "4200"
    assert _Calls.counts == 2, "the same version on the same day remembers the counts"
    monkeypatch.setattr(query, "naive_utc_now", lambda: NOON + timedelta(days=1))
    assert (await query._handle_memory_list(_listed(), None)).namespace_version == "4200"
    assert _Calls.counts == 4, "the next UTC day: counted again"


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


@pytest.mark.parametrize("written", [False, True], ids=["no_write", "a_hidden_write"])
@pytest.mark.asyncio
async def test_a_shadow_write_the_request_may_not_read_leaves_the_watermark_and_the_counts(
    monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    """A write stored in the shadow for other readers moves no watermark of a request that
    may not read it, and no part of the key its counts are remembered under: its poll
    answers unchanged, and its lists count as often as in a world without the write."""
    from server.memory.app.query import _handle_memory_list

    store = _Shadow(monkeypatch, own=4200, shadow=4100)
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4200"
    if written:
        store.write(4300, read=False)
    polled = await _handle_memory_list(_listed(known_version="4200"), None)
    assert polled.unchanged is True and polled.namespace_version == "4200"
    assert (_Calls.lists, _Calls.counts) == (1, 2), "no page, no total, no today"
    for _ in range(2):
        assert (await _handle_memory_list(_listed(), None)).namespace_version == "4200"
    assert (_Calls.lists, _Calls.counts) == (3, 2), "the same versions remember the counts"


@pytest.mark.asyncio
async def test_a_namespace_write_below_a_readable_shadow_row_counts_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A write draws its version before it is stored, so one can be stored in the namespace
    under a version below that of a shadow row the request reads: the watermark stays that
    row's. The counts are remembered under the namespace's newest version beside it, so
    the next list counts again."""
    from server.memory.app.query import _handle_memory_list

    store = _Shadow(monkeypatch, own=4100, shadow=4300)
    for _ in range(2):
        assert (await _handle_memory_list(_listed(), None)).namespace_version == "4300"
    assert _Calls.counts == 2, "the same versions remember the counts"
    store.newest["team"] = 4200
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4300"
    assert _Calls.counts == 4, "the namespace's newest version moved: counted again"
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4300"
    assert _Calls.counts == 4, "the same versions remember the counts"


@pytest.mark.asyncio
async def test_two_lists_that_differ_in_the_readable_shadow_version_count_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row the request reads can be stored in the shadow under a version below the
    namespace's newest and below that of a shadow row for other readers: the watermark
    stays as it is. The counts are remembered under the newest version among the shadow
    rows the request reads, beside the namespace's, so the next list counts again."""
    from server.memory.app.query import _handle_memory_list

    store = _Shadow(monkeypatch, own=4300, shadow=4100)
    store.write(4250, read=False)
    for _ in range(2):
        assert (await _handle_memory_list(_listed(), None)).namespace_version == "4300"
    assert _Calls.counts == 2, "the same versions remember the counts"
    store.readable = 4200
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4300"
    assert _Calls.counts == 4, "the readable shadow version moved: counted again"
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "4300"
    assert _Calls.counts == 4, "the same versions remember the counts"


@pytest.mark.asyncio
async def test_a_namespace_write_below_the_watermark_during_the_page_read_serves_no_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check after the rows compares the namespace's newest version beside the
    watermark: a write stored in the namespace while the page is read, under a version
    below the watermark, leaves the answer with no version rather than one that covers
    rows it does not."""
    from server.memory.app.query import _handle_memory_list

    store = _Shadow(monkeypatch, own=4100, shadow=4300)

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        store.newest["team"] = 4200
        return []

    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    assert (await _handle_memory_list(_listed(), None)).namespace_version == ""


@pytest.mark.asyncio
async def test_a_shadow_write_below_the_watermark_during_the_page_read_serves_no_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check after the rows compares the newest version among the shadow rows the
    request reads as well: a row the request reads, stored in the shadow while the page is
    read under a version below the namespace's newest, leaves the watermark as it was and
    the answer with no version rather than one that covers rows it does not."""
    from server.memory.app.query import _handle_memory_list

    store = _Shadow(monkeypatch, own=4300, shadow=4100)

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        store.write(4200, read=True)
        return []

    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    assert (await _handle_memory_list(_listed(), None)).namespace_version == ""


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
async def test_a_poll_under_an_instruction_state_filter_reads_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sync writes the refs an `instruction_state` filter matches and no version of the
    namespace, so the memories the list matches change while its watermark stands: a
    `known_version` poll under the filter is never answered `unchanged`. The request
    notes nothing its per-item scope leaves out, so the refs probe answers the empty
    page (`query._notes_left_out`)."""
    from server.core import per_item_scope
    from server.memory.app import instruction_hide
    from server.memory.app.query import _handle_memory_list
    from server.memory.store import instructions as refs_store

    declined: list[str] = []

    async def org_has_refs(org: str) -> bool:
        return True

    async def any_memory_in_state(org: str, ns: str, states: Any, **kw: Any) -> bool:
        return bool(declined)

    monkeypatch.setattr(instruction_hide, "org_has_refs_cached", org_has_refs)
    monkeypatch.setattr(refs_store, "any_memory_in_state", any_memory_in_state)
    per_item_scope.bind(per_item_scope.UNBOUND)
    empty = await _handle_memory_list(_listed(instruction_state="declined"), None)
    assert (empty.namespace_version, _Calls.lists) == ("4200", 0), "no memory in the state"
    declined.append("a line a sync declined")
    polled = await _handle_memory_list(
        _listed(instruction_state="declined", known_version="4200"), None
    )
    assert polled.unchanged is False and polled.namespace_version == "4200"
    assert _Calls.lists == 1, "the poll read the page"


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


@pytest.mark.asyncio
async def test_the_watermark_read_has_no_final_and_no_value_column() -> None:
    """One statement over the namespace's rows, with no FINAL and no value column: with no
    label scope and the whole namespace, of every row; under a label scope that leaves rows
    out, less those its removals hide; inside a read scope, of its user's and session's rows
    alone."""
    from server.core import label_scope
    from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
    from server.memory.store import reads

    seen: list[tuple[str, dict[str, Any]]] = []

    class _Client:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            seen.append((sql, dict(params)))
            return [{"v": 4200}]

    client: Any = _Client()
    hidden = label_scope.LabelScope(targets=("team",), unheld={"team": (REMOVED,)})
    session = ReadFilters(scope="own_session", user_id="u1", session_id="s1")
    every_row = {"scope": WHOLE_NAMESPACE, "ch": client}
    assert await reads.namespace_version("acme", "team", label=None, **every_row) == 4200
    plain = label_scope.LabelScope(targets=("team",))
    assert await reads.namespace_version("acme", "team", label=plain, **every_row) == 4200
    assert await reads.namespace_version("acme", "team", label=hidden, **every_row) == 4200
    assert (
        await reads.namespace_version("acme", "team", scope=session, label=None, ch=client) == 4200
    )
    (every, _), (unhidden, _), (removed, removed_bound), (scoped, scoped_bound) = seen
    for sql, _bound in seen:
        assert sql.startswith(
            "SELECT max(version) AS v FROM loom.memory"
            " WHERE org = {org:String} AND namespace = {ns:String}"
        )
        assert "FINAL" not in sql and "value" not in sql
    assert every == unhidden and "reach_removed" not in every and "user_id" not in every
    assert "NOT hasAny(reach_removed, {lr_u:Array(String)})" in removed
    assert removed_bound["lr_u"] == [REMOVED]
    assert "user_id = {scope_uid:String}" in scoped and "session_id = {scope_sid:String}" in scoped
    assert (scoped_bound["scope_uid"], scoped_bound["scope_sid"]) == ("u1", "s1")


def test_every_caller_of_the_watermark_read_names_its_label_scope() -> None:
    """`label` is a required keyword: a caller that leaves it out fails, rather than
    reading the newest version over the rows its request's removals hide. A read of every
    row passes `label=None`."""
    from server.memory.store import reads

    label = inspect.signature(reads.namespace_version).parameters["label"]
    assert label.kind is inspect.Parameter.KEYWORD_ONLY
    assert label.default is inspect.Parameter.empty


@pytest.mark.asyncio
async def test_the_shadow_watermark_reads_the_rows_the_label_scope_admits() -> None:
    """One statement over the shadow's rows of the label sets the scope reads, of the kept
    sets alone when asked, with no FINAL and no value column: a version of another set
    never raises the answer."""
    from server.core import label_scope
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    seen: list[tuple[str, dict[str, Any]]] = []

    class _Client:
        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
            seen.append((sql, dict(params)))
            return {"v": 4300}

    label = label_scope.LabelScope(targets=("team",), shadows={SHADOW: (3, 5)})
    every_row = {"scope": WHOLE_NAMESPACE, "ch": _Client()}
    assert await reads.readable_shadow_version("acme", label, **every_row) == 4300
    assert await reads.readable_shadow_version("acme", label, kept_sets=(3,), **every_row) == 4300
    (every, bound), (kept, kept_bound) = seen
    for sql in (every, kept):
        assert sql.startswith("SELECT max(version) AS v FROM loom.memory WHERE org = {org:String}")
        assert "FINAL" not in sql and "value" not in sql
    # The shadow's rows of the sets the scope reads, and no row of the namespace itself.
    assert SHADOW in bound.values() and "team" not in bound.values()
    assert [3, 5] in [list(v) for v in bound.values() if isinstance(v, list | tuple)]
    assert "kept_sets" not in bound and "kept_sets" not in every
    assert "label_set_id IN {kept_sets:Array(UInt64)}" in kept and kept_bound["kept_sets"] == [3]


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


def _row(
    key: str,
    version: int,
    removed: tuple[str, ...] = (),
    *,
    user: str = "-",
    namespace: str = "team",
    label_set: int = 0,
) -> str:
    """One version of a row of `namespace` filed under `user`, carrying the removal entries
    `removed` and the label set `label_set`."""
    entries = ", ".join(f"'{e}'" for e in removed)
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, reach_removed, label_set_id, created_at) VALUES"
        f" ('acme', '{namespace}', 'bot', '{user}', '-', '{key}', 'fact', 'v', {version},"
        f" [{entries}], {label_set}, '2031-05-01 12:00:00')"
    )


# The rows of `team` before the hidden write: one every reader reads, one carrying an entry
# whose holder a request may hold, and one carrying the lapsed entry, written last.
_BEFORE = (
    ddl("memory"),
    _row("seen", 100),
    _row("held", 120, (HELD,)),
    _row("hidden", 150, (REMOVED,)),
)
_HIDDEN_WRITE = _row("hidden", 300, (REMOVED,))


def _label(monkeypatch: pytest.MonkeyPatch, **fields: Any) -> None:
    """The request's label scope of `team`, with `fields`."""
    from server.core import label_scope

    async def scope(org: str, targets: Any, **kw: Any) -> label_scope.LabelScope:
        return label_scope.LabelScope(targets=("team",), **fields)

    monkeypatch.setattr(label_scope, "scope", scope)


def _world(monkeypatch: pytest.MonkeyPatch, *world: str, ch: Any = None) -> None:
    """The watermark's reads against a clickhouse-local database of `world`, sent through
    `ch` when given."""
    from server.memory.store import reads

    ch = ch or LocalCH(*world)
    monkeypatch.setattr(memory_repo, "namespace_version", partial(reads.namespace_version, ch=ch))
    monkeypatch.setattr(
        memory_repo, "readable_shadow_version", partial(reads.readable_shadow_version, ch=ch)
    )


async def _served(monkeypatch: pytest.MonkeyPatch, *worlds: tuple[str, ...]) -> list[str]:
    """The watermark the same list answers against each of `worlds`."""
    from server.memory.app.query import _handle_memory_list

    served = []
    for world in worlds:
        _world(monkeypatch, *world)
        served.append((await _handle_memory_list(_listed(), None)).namespace_version)
    return served


_NEEDS_CLICKHOUSE = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


@_NEEDS_CLICKHOUSE
@pytest.mark.parametrize(
    ("label", "newest"),
    [
        pytest.param({"unheld": {"team": (REMOVED,)}}, "120", id="a_lapsed_removal_not_held"),
        pytest.param({"summary_unread": True}, "100", id="the_removals_unread"),
        pytest.param(
            {"summary_unread": True, "allowed": frozenset({"mine#1"})},
            "120",
            id="the_removals_unread_with_a_holder_held",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_write_to_a_row_the_request_is_not_served_leaves_its_watermark(
    monkeypatch: pytest.MonkeyPatch, label: dict[str, Any], newest: str
) -> None:
    """The same list, against a world where a row of the namespace the request's removals
    hide is written again and one where it is not, answers the same watermark: the newest
    version among the rows it may read. A version a hidden row carries moves no reader's
    watermark that is not served the row, so a poll learns nothing of it."""
    _label(monkeypatch, **label)
    served = await _served(monkeypatch, _BEFORE, (*_BEFORE, _HIDDEN_WRITE))
    assert served[0] == served[1], "a hidden row's write moved the watermark"
    assert served == [newest, newest], "the newest version of the rows the request reads"


@_NEEDS_CLICKHOUSE
@pytest.mark.asyncio
async def test_a_reader_of_the_row_sees_its_write_move_the_watermark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request whose scope leaves out no row of the namespace reads the statement with no
    label column, and its watermark is the newest version of every row: the write moves it."""
    from server.memory.app.query import _handle_memory_list

    sent: list[str] = []

    class _Seen(LocalCH):
        async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
            sent.append(sql)
            return await super().query_all(sql, params, **kw)

    served = []
    for world in (_BEFORE, (*_BEFORE, _HIDDEN_WRITE)):
        _world(monkeypatch, ch=_Seen(*world))
        served.append((await _handle_memory_list(_listed(), None)).namespace_version)
    assert served == ["150", "300"]
    assert sent and not any("reach_removed" in sql for sql in sent)


@_NEEDS_CLICKHOUSE
@pytest.mark.asyncio
async def test_a_revision_that_hides_a_row_moves_the_watermark_only_once_merged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A revision that adds an entry the request does not hold stores a version the request
    does not read, beside the earlier one it read: until ClickHouse merges the two, the
    watermark is the earlier version's, as in a world with no revision. Once merged, the
    earlier version is gone and the watermark is the newest of the rows left."""
    _label(monkeypatch, unheld={"team": (REMOVED,)})
    read = (ddl("memory"), _row("seen", 50), _row("k", 100))
    revised = (*read, _row("k", 200, (REMOVED,)))
    merged = (*revised, "OPTIMIZE TABLE loom.memory FINAL")
    assert await _served(monkeypatch, read, revised, merged) == ["100", "100", "50"]


@_NEEDS_CLICKHOUSE
@pytest.mark.parametrize("name", ["team", SHADOW], ids=["the_namespace", "its_shadow"])
@pytest.mark.asyncio
async def test_another_users_write_leaves_the_watermark_of_a_token_pinned_to_its_user(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """A token pinned to `u1` lists `u1`'s rows alone, so the same list against a world
    where `u2` writes again, in the namespace or in a shadow set the request reads, and one
    where `u2` does not, answers the same watermark: the newest version among `u1`'s rows."""
    from tests.unit.principals import acting_as, principal

    _label(monkeypatch, shadows={SHADOW: (3,)})
    rows = {"user": "u2", "namespace": name, "label_set": 3 if name == SHADOW else 0}
    before = (ddl("memory"), _row("mine", 100, user="u1"), _row("theirs", 150, **rows))
    with acting_as(principal(org="acme", namespaces=("team",), read_user_id="u1")):
        served = await _served(monkeypatch, before, (*before, _row("theirs", 300, **rows)))
    assert served[0] == served[1], "another user's write moved the watermark"
    assert served == ["100", "100"], "the newest version of the pinned user's rows"


@_NEEDS_CLICKHOUSE
@pytest.mark.asyncio
async def test_a_hidden_write_to_the_namespace_leaves_the_poll_and_the_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same lists, against a world where a row of the namespace the request's removals
    hide is written between them and one where it is not, answer alike and count alike: the
    poll answers unchanged, and the counts are read once and remembered, since no part of
    their key moves."""
    from server.memory.app import query

    _label(monkeypatch, unheld={"team": (REMOVED,)})
    answers = []
    for written in (False, True):
        query.reset_list_counts_cache()
        _Calls.lists, _Calls.counts = 0, 0
        _world(monkeypatch, *_BEFORE)
        first = await query._handle_memory_list(_listed(), None)
        if written:
            _world(monkeypatch, *_BEFORE, _HIDDEN_WRITE)
        polled = await query._handle_memory_list(
            _listed(known_version=first.namespace_version), None
        )
        lists = [await query._handle_memory_list(_listed(), None) for _ in range(2)]
        answers.append(
            (
                first.namespace_version,
                polled.unchanged,
                [out.namespace_version for out in lists],
                _Calls.lists,
                _Calls.counts,
            )
        )
    assert answers[0] == answers[1], "the hidden write showed in the lists"
    assert answers[0] == ("120", True, ["120", "120"], 3, 2)


@_NEEDS_CLICKHOUSE
@pytest.mark.parametrize("written", [False, True], ids=["no_write", "a_hidden_write"])
@pytest.mark.asyncio
async def test_a_hidden_write_during_the_page_read_still_serves_the_version(
    monkeypatch: pytest.MonkeyPatch, written: bool
) -> None:
    """The check after the rows compares the versions the request reads: a write to a row
    its removals hide, landing while the page is read, leaves the answer's version as it is
    in a world without that write."""
    from server.memory.app.query import _handle_memory_list

    _label(monkeypatch, unheld={"team": (REMOVED,)})
    _world(monkeypatch, *_BEFORE)

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        if written:
            _world(monkeypatch, *_BEFORE, _HIDDEN_WRITE)
        return []

    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    assert (await _handle_memory_list(_listed(), None)).namespace_version == "120"
