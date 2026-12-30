"""memory.list's instruction-file filters and refs, for the dashboard's Memories page.

`instruction_state` lists the memories a repository's instruction file carries (`present`,
a kept line included) or whose line a review declined (`declined`, an undone decline left
out), from loom.memory_instruction_refs, read as a subquery so the ids stay in ClickHouse.
A ref is stored under the name its memory's row had when a sync first recorded it (a
labelled row's under the namespace's derived shadow) and stays there when a write moves
the key between the two names. It matches the row under its own name and id, or the row
under the other name when the version under its own name is the one a move left, so a
person's kept version beside the shared row keeps its refs to itself. `marker` lists the
memory whose id starts with a pasted marker's 12 hex digits, from loom.memory alone. Every
entry carries its refs as `instruction_refs`, projected or not, and leaves the field out
when it has none."""

from __future__ import annotations

from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.core import label_scope, per_item_scope
from server.core.errors import PastTimeUnsupportedError
from server.core.label_scope import LabelScope
from server.core.request_work import RequestWork, bind
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import query as Q
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.store import instructions as refs_store
from server.memory.store.instructions import MemoryRef
from server.memory.store.reads import Identity
from server.memory.store.rows import MemoryRow
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "team"
SHADOW = "team~derived"
IN_FILE = "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee"
PLAIN = "11111111-2222-4333-8444-555555555555"
LABELLED = "22222222-3333-4444-8555-666666666666"
HIDDEN = "33333333-4444-4555-8666-777777777777"
MOVED = "44444444-5555-4666-8777-888888888888"
FOLLOWED = "55555555-6666-4777-8888-999999999999"
DELETED = "66666666-7777-4888-8999-aaaaaaaaaaaa"
KEPT = "77777777-8888-4999-8aaa-bbbbbbbbbbbb"
# The store's reads, before a case's fixture replaces them.
ANY_MEMORY_IN_STATE = refs_store.any_memory_in_state
REFS_FOR_MEMORIES = refs_store.refs_for_memories
SHA = "aaaaaaaa" + "0" * 56
# The state filter's term: a row matches by its name and id the refs in the state name,
# a ref's own or the other name when the version under the ref's name is one a move left.
STATE_KEYS = f"(namespace, memory_id) IN ({refs_store.REF_STATE_KEYS_SQL})"
# The dashboard's fields: `instruction_refs` is never named (an older replica answers a
# named unknown field with 422).
PAGE_FIELDS = ["memory_key", "value", "tags"]


def _row(key: str, memory_id: str, namespace: str = NS) -> MemoryRow:
    return MemoryRow(
        org=ORG,
        namespace=namespace,
        agent="bot",
        user_id="-",
        session_id="-",
        memory_id=memory_id,
        memory_key=key,
        value=f"value of {key}",
        memory_type="semantic",
        confidence=1.0,
        version=5,
        created_at=datetime(2026, 9, 1),
        expires_at=None,
        pinned=False,
        content_sha256=SHA,
        source_class="asserted",  # written in Loom: today's entry names no class
    )


def _ref(state: str, sha8: str = "aaaaaaaa", declined: str = "") -> MemoryRef:
    return MemoryRef(
        repo_id="0123456789",
        repo_name="o/app",
        path="AGENTS.md",
        commit="1" * 40,
        state=state,
        content_sha8=sha8,
        declined_sha8=declined,
    )


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The list's reads, stubbed: two rows on the page, `IN_FILE` with a present ref."""
    Q.reset_list_counts_cache()
    # The key of a list's remembered counts ends in the UTC day: the lists of a case fall
    # on one day.
    monkeypatch.setattr(Q, "naive_utc_now", lambda: datetime(2031, 5, 1, 12))
    seen: dict[str, list[Any]] = {"version": [], "list": [], "count": [], "states": [], "refs": []}

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        seen["version"].append(ns)
        return 4200

    async def list_by_namespace(identity: Any, **kw: Any) -> list[MemoryRow]:
        seen["list"].append(kw)
        return [_row("rules/pnpm", IN_FILE), _row("notes/plain", PLAIN)]

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        seen["count"].append(kw)
        return 2

    async def overlay(rows: list[MemoryRow], **kw: Any) -> list[MemoryRow]:
        return rows

    async def any_memory_in_state(org: str, ns: str, states: Any, **kw: Any) -> bool:
        seen["states"].append(tuple(states))
        return True

    async def org_has_refs(org: str, **kw: Any) -> bool:
        return True

    async def refs_for_memories(org: str, keys: Any, **kw: Any) -> dict[Any, Any]:
        seen["refs"].append(sorted(keys))
        return {(NS, IN_FILE): [_ref("present")]}

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", overlay)
    monkeypatch.setattr(refs_store, "any_memory_in_state", any_memory_in_state)
    monkeypatch.setattr(refs_store, "org_has_refs", org_has_refs)
    monkeypatch.setattr(refs_store, "refs_for_memories", refs_for_memories)
    return seen


def _score_row() -> dict[str, Any]:
    """`IN_FILE`'s row as the score statement selects it."""
    return {
        "memory_id": IN_FILE,
        "memory_key": "rules/pnpm",
        "memory_type": "semantic",
        "created_at": datetime(2026, 9, 1),
        # Selected by the score statement; the entry reads them for `expired`.
        "expires_at": None,
        "on_expire": "",
        "tombstoned_at": None,
        # Selected too: an entry serves a copied row's class and label, and the page notes
        # the row by its namespace and label columns.
        "source_class": "asserted",
        "namespace": NS,
        "label_set_id": 0,
        "input_namespaces": ["source#0"],
        "reach_removed": [],
        "content_sha256": SHA,
        "value": '"use pnpm"',
        "value_truncated": 0,
    }


def _list(**kw: Any) -> MemoryListInput:
    return MemoryListInput(org=ORG, namespace=NS, agent="*", **kw)


def _quiet() -> AbstractContextManager[None]:
    """A request whose list notes nothing it leaves out or asks for: no per-item content,
    nothing counted. The state probe answers such a list alone (`Q._notes_left_out`)."""
    return per_item_scope.bound(per_item_scope.UNBOUND)


# ------------------------------------------------------------- instruction_state


@pytest.mark.parametrize(
    ("asked", "states"), [("present", ["present", "kept"]), ("declined", ["declined"])]
)
async def test_the_state_filter_reads_its_ref_states_in_clickhouse(
    reads: dict[str, list[Any]], asked: str, states: list[str]
) -> None:
    """`present` also lists a kept line: a reviewer kept it, so it is still in the file.
    The probe runs for a list that notes nothing it leaves out (`_quiet`)."""
    with _quiet():
        await Q._handle_memory_list(_list(instruction_state=asked), None)
    assert reads["states"] == [tuple(states)]
    assert [c["ref_states"] for c in reads["list"]] == [states]
    assert [c["ref_states"] for c in reads["count"]] == [states, states], "total, today"


async def test_no_memory_in_the_state_is_an_empty_page_without_a_memory_read(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The empty page carries the namespace version. The next poll probes the refs again,
    since a sync puts a memory in the state and writes no version of the namespace, and
    answers the empty page with no memory read. Only a list that notes nothing it leaves
    out takes the probe's answer (`_quiet`)."""

    async def none(org: str, ns: str, states: Any, **kw: Any) -> bool:
        reads["states"].append(tuple(states))
        return False

    monkeypatch.setattr(refs_store, "any_memory_in_state", none)
    with _quiet():
        out = await Q._handle_memory_list(
            _list(instruction_state="declined", fields=PAGE_FIELDS), None
        )
    assert (out.entries, out.total, out.truncated) == ([], 0, False)
    assert out.namespace_version == "4200"
    assert reads["list"] == reads["count"] == []
    with _quiet():
        polled = await Q._handle_memory_list(
            _list(instruction_state="declined", known_version=out.namespace_version), None
        )
    assert (polled.unchanged, polled.entries, polled.namespace_version) == (False, [], "4200")
    assert reads["states"] == [("declined",)] * 2, "the poll probed the refs again"
    assert reads["list"] == reads["count"] == [], "and read no memory"


@pytest.mark.parametrize("sort_by", ["recency", "score"])
async def test_a_list_that_counts_what_it_leaves_out_reads_the_rows_whatever_the_refs_hold(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, sort_by: str
) -> None:
    """The probe reads the refs of the namespace and its derived shadow whatever the
    request's label scope serves, so a hidden row's ref decides it. Under a scope that
    counts what it leaves out (`include_per_item: false`), whose answer names that count
    in `applied` and in its statements, the list skips the probe and reads its rows, the
    same whether some ref is in the state or none is. Fails when the probe's empty answer
    returns the list early there."""
    ch = RecordingCH(strict=False).install(monkeypatch, "server.memory.app.query")
    probed = {"any": False}

    async def probe(org: str, ns: str, states: Any, **kw: Any) -> bool:
        reads["states"].append(tuple(states))
        return probed["any"]

    def memory_reads() -> int:
        return len(reads["list"]) + len(ch.statements("FROM loom.memory FINAL"))

    monkeypatch.setattr(refs_store, "any_memory_in_state", probe)
    counting = per_item_scope.PerItemScope(
        per_item_scope.Items.NONE, per_item_scope.Rows.NONE, counts=True
    )
    read = []
    for probed["any"] in (True, False):
        before = memory_reads()
        with per_item_scope.bound(counting):
            await Q._handle_memory_list(_list(instruction_state="present", sort_by=sort_by), None)
        read.append(memory_reads() - before)
    assert read[0] > 0 and read[1] == read[0], "the same reads with a ref and with none"
    assert reads["states"] == []
    # A list that notes nothing it leaves out keeps the probe, which spares it the read.
    before = memory_reads()
    with _quiet():
        out = await Q._handle_memory_list(_list(instruction_state="present", sort_by=sort_by), None)
    assert (out.entries, memory_reads() - before, reads["states"]) == ([], 0, [("present", "kept")])


@pytest.mark.parametrize("holds", [True, False], ids=["org-holds-refs", "org-holds-none"])
@pytest.mark.parametrize("held", [True, False], ids=["some-in-state", "none-in-state"])
async def test_a_list_withholds_its_store_parts_where_refs_it_does_not_serve_decide_its_reads(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, held: bool, holds: bool
) -> None:
    """The probe reads the refs whatever the request's label scope serves, so a ref of a
    row the caller does not read decides whether the list reads loom.memory at all: a
    list under `instruction_state` leaves the statements and the bytes read out of its
    `Server-Timing`, whatever the probe found, by recency and by score. A page's refs are
    read as private work (`instructions.instruction_refs_by_key`), counted in no request,
    so a list without the filter keeps its store parts whatever the org holds. Fails when
    a list answers them where a ref it does not serve decides them, or withholds them
    where none does."""
    RecordingCH(strict=False).install(monkeypatch, "server.memory.app.query")

    async def probe(org: str, ns: str, states: Any, **kw: Any) -> bool:
        return held

    async def has_refs(org: str, **kw: Any) -> bool:
        return holds

    monkeypatch.setattr(refs_store, "any_memory_in_state", probe)
    monkeypatch.setattr(refs_store, "org_has_refs", has_refs)
    for asked, sort_by in (("present", "recency"), ("present", "score"), ("", "recency")):
        bag = RequestWork()
        with bind(bag), _quiet():
            await Q._handle_memory_list(_list(instruction_state=asked, sort_by=sort_by), None)
        assert bag.store_parts_withheld == bool(asked), (asked, sort_by)


@pytest.mark.parametrize("sort_by", ["recency", "score"])
async def test_a_ref_of_a_namespace_the_caller_does_not_read_changes_no_state_filtered_list(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, sort_by: str
) -> None:
    """The state read covers the listed namespace and its derived shadow, never the org,
    and decides alone whether the list reads its rows. The answer, the statements, rows
    and bytes the request counts, its ledger columns and its `Server-Timing` are the same
    with or without a ref of a namespace the caller does not read, beside a memory of the
    listed namespace in the state or none. Each read of the refs is noted as one statement
    of 100 bytes a ref it selects. Fails when a read of the org's refs is counted or
    decides whether the state read runs."""
    from server.core import request_work
    from server.memory.app import instruction_hide
    from server.observability.event_args import request_work_columns
    from server.transport.http import server_timing_header

    RecordingCH(strict=False).install(monkeypatch, "server.memory.app.query")
    in_state: list[str] = []  # the namespaces that hold a ref in the state

    def note(n: int) -> None:
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1})

    async def has_refs(org: str, **kw: Any) -> bool:
        note(min(len(in_state), 1))
        return bool(in_state)

    async def probe(org: str, ns: str, states: Any, **kw: Any) -> bool:
        note(in_state.count(ns))
        return ns in in_state

    monkeypatch.setattr(refs_store, "org_has_refs", has_refs)
    monkeypatch.setattr(refs_store, "any_memory_in_state", probe)
    seen: dict[tuple[int, int], tuple[Any, ...]] = {}
    for shown in ([], [NS]):
        for hidden in ([], ["platform"]):
            in_state[:] = [*shown, *hidden]
            instruction_hide._ORG.clear()
            bag = RequestWork()
            with bind(bag), _quiet():
                out = await Q._handle_memory_list(
                    _list(instruction_state="present", sort_by=sort_by), None
                )
                header = server_timing_header(0, 0, narrowed=False)
            work = (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes)
            columns = request_work_columns(bag)
            seen[(len(shown), len(hidden))] = (out.model_dump(), work, columns, header)
    assert seen[(0, 0)] == seen[(0, 1)]
    assert seen[(1, 0)] == seen[(1, 1)]
    assert (seen[(0, 0)][1], seen[(1, 0)][1]) == ((1, 0, 0), (1, 1, 100))


@pytest.mark.parametrize("sort_by", ["recency", "score"])
async def test_a_list_serves_the_memories_in_a_state_while_the_cache_says_the_org_has_none(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch, sort_by: str
) -> None:
    """For a minute after a sync on another replica, this replica's cache can still say
    the org holds no ref. The state read finds the memories in the state and decides the
    list alone: it lists them, and marks the org as holding refs, so the entries carry
    theirs. Fails when the cached answer turns the list away, or the entries come without
    their refs."""
    from server.memory.app import instruction_hide

    async def never(org: str, **kw: Any) -> bool:
        return False

    RecordingCH(strict=False).on("value_preview AS value", [_score_row()]).install(
        monkeypatch, "server.memory.app.query"
    )
    monkeypatch.setattr(refs_store, "org_has_refs", never)
    assert await instruction_hide.org_has_refs_cached(ORG) is False  # cached for a minute
    with _quiet():
        out = await Q._handle_memory_list(_list(instruction_state="present", sort_by=sort_by), None)
    assert reads["states"] == [("present", "kept")]
    listed = ["rules/pnpm", "notes/plain"] if sort_by == "recency" else ["rules/pnpm"]
    assert [e.memory_key for e in out.entries] == listed
    assert [r.state for r in out.entries[0].instruction_refs] == ["present"]
    assert await instruction_hide.org_has_refs_cached(ORG) is True


async def test_the_counts_under_a_state_filter_are_read_again_on_each_list(
    reads: dict[str, list[Any]],
) -> None:
    """A sync changes the ids the filter matches and leaves the namespace version as it
    was, so a count remembered for that version would be another set's."""
    for _ in range(2):
        await Q._handle_memory_list(_list(instruction_state="present"), None)
    assert len(reads["count"]) == 4
    reads["count"].clear()
    for _ in range(2):
        await Q._handle_memory_list(_list(), None)
    assert len(reads["count"]) == 2, "an unfiltered list keeps remembering its counts"


async def test_no_state_is_no_filter(reads: dict[str, list[Any]]) -> None:
    await Q._handle_memory_list(_list(), None)
    assert reads["states"] == []
    assert reads["list"][0]["ref_states"] is None and reads["list"][0]["id_prefix"] == ""


async def test_the_state_probe_reads_the_newest_ref_without_final() -> None:
    """The state is tested after the merge (`HAVING` on `argMax`), never under `FINAL` where
    a moved predicate would bring back an older row, and an undone decline (no hash) never
    matches; the probe asks for one id."""
    ch = RecordingCH().on("FROM loom.memory_instruction_refs", [{"memory_id": IN_FILE}], times=1)
    assert await refs_store.any_memory_in_state(ORG, NS, ["present", "kept"], ch=ch) is True
    assert await refs_store.any_memory_in_state(ORG, NS, ["declined"], ch=ch.on("", [])) is False
    stmt = ch.statements()[0]
    assert "FINAL" not in stmt.sql and "PREWHERE" not in stmt.sql
    assert "WHERE org = {org:String} AND namespace IN {ref_names:Array(String)}" in stmt.sql
    assert "GROUP BY repo_id, namespace, memory_id" in stmt.sql
    assert "HAVING toString(argMax(state, version)) IN {ref_states:Array(String)}" in stmt.sql
    assert "argMax(content_sha8, version) != ''" in stmt.sql
    assert stmt.sql.rstrip().endswith("LIMIT 1")
    assert stmt.params == {
        "org": ORG,
        "ref_names": [NS, SHADOW],
        "ref_states": ["present", "kept"],
    }


class _BoundCH(clickhouse_local.KeptCH):
    """clickhouse-local that keeps each read's bound parameters."""

    bound: list[dict[str, Any]]

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[Any]:
        self.bound.append(dict(params or {}))
        return await super().query_all(sql, params, settings=settings)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_state_held_by_thousands_of_memories_binds_no_id_list(tmp_path: Any) -> None:
    """3,402 memories, 3,400 of them declined: a bound list of their ids would pass
    ClickHouse's 128 KiB form-field limit, so the list and its count read the set in a
    subquery and bind only the states. The newest ref decides (a decline a later sync
    found present again is present), and an undone decline is in neither state."""
    ch = _BoundCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_instruction_refs")
    )
    ch.bound = []
    uid = "toUUID(concat('00000000-0000-4000-8000-', leftPad(toString(number), 12, '0')))"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, status, version) SELECT 'acme', 'team', 'bot', '-', "
        f"'-', concat('k/', toString(number)), {uid}, 'semantic', '\"v\"', 'active', 1 "
        "FROM numbers(3402)"
    )
    refs = "INSERT INTO loom.memory_instruction_refs (org, repo_id, namespace, memory_id, "
    await ch.execute(
        f"{refs}state, content_sha8, version) SELECT 'acme', 'r1', 'team', {uid}, 'declined', "
        "'aaaaaaaa', 1 FROM numbers(3402)"
    )
    await ch.execute(  # 3400: the decline undone; 3401: the line back in the file
        f"{refs}state, content_sha8, version) SELECT 'acme', 'r1', 'team', {uid}, "
        "if(number = 3400, 'declined', 'present'), if(number = 3400, '', 'bbbbbbbb'), 2 "
        "FROM numbers(3400, 2)"
    )
    ident = Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    for states, n in ((["declined"], 3400), (["present", "kept"], 1)):
        count = await memory_repo.count_by_namespace(
            ident, scope=WHOLE_NAMESPACE, ref_states=states, ch=ch
        )
        assert count == n, states
        assert await refs_store.any_memory_in_state(ORG, NS, states, ch=ch)
    page = await memory_repo.list_by_namespace(
        ident, scope=WHOLE_NAMESPACE, ref_states=["present"], limit=5, ch=ch
    )
    assert [r.memory_key for r in page] == ["k/3401"]
    assert max(len(repr(p)) for p in ch.bound) < 1024, "every read binds a few short values"


# ------------------------------------------------------------- marker


async def test_a_marker_filters_by_its_id_prefix_and_reads_no_ref(
    reads: dict[str, list[Any]],
) -> None:
    """A marker in an open rules PR has no ref yet, so the list matches loom.memory."""
    await Q._handle_memory_list(_list(marker="loom:0123456789ab.9e1c22ab"), None)
    assert [c["id_prefix"] for c in reads["list"]] == ["01234567-89ab"]
    assert [c["id_prefix"] for c in reads["count"]] == ["01234567-89ab"] * 2
    assert reads["states"] == [] and reads["list"][0]["ref_states"] is None


@pytest.mark.parametrize(
    "marker", ["loom:0123456789AB.9e1c22ab", "loom:0123456789ab", "0123456789ab.9e1c22ab", "x"]
)
def test_a_malformed_marker_is_refused(marker: str) -> None:
    with pytest.raises(ValidationError):
        _list(marker=marker)


def test_the_two_filters_are_hidden_from_the_mcp_listing() -> None:
    """The dashboard sends them; agents read a memory's refs with memory.get."""
    for name in ("marker", "instruction_state"):
        extra = MemoryListInput.model_fields[name].json_schema_extra
        assert isinstance(extra, dict) and extra.get("x-mcp-hidden") is True, name


async def test_a_time_field_refuses_both_filters() -> None:
    """They read today's refs and today's ids: a list at another time cannot answer them."""
    then = datetime(2026, 9, 1, tzinfo=UTC)
    for kw in ({"instruction_state": "present"}, {"marker": "loom:0123456789ab.9e1c22ab"}):
        with pytest.raises(PastTimeUnsupportedError, match=next(iter(kw))):
            await Q.handle_memory_list(_list(known_as_of=then, **kw))


async def test_the_store_reads_add_both_id_predicates() -> None:
    ch = RecordingCH(strict=False)
    ident = Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    filters = {"ref_states": ["declined"], "id_prefix": "01234567-89ab"}
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **filters)  # type: ignore[arg-type]
    await memory_repo.count_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **filters)  # type: ignore[arg-type]
    statements = ch.statements("FROM loom.memory FINAL")
    assert len(statements) == 2
    for stmt in statements:
        assert STATE_KEYS in stmt.sql and stmt.params["ref_moved"] == SUPERSEDED_TRACE
        assert "startsWith(toString(memory_id), {id_prefix:String})" in stmt.sql
        assert stmt.params["org"] == ORG
        assert stmt.params["ref_names"] == [NS, SHADOW], "the subquery's scope"
        assert stmt.params["ref_states"] == ["declined"]
        assert stmt.params["id_prefix"] == "01234567-89ab"


async def test_the_store_reads_without_id_filters_add_neither_predicate() -> None:
    ch = RecordingCH(strict=False)
    ident = Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    await memory_repo.count_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    for stmt in ch.statements("FROM loom.memory FINAL"):
        assert "memory_instruction_refs" not in stmt.sql and "id_prefix" not in stmt.sql


async def test_the_score_order_applies_both_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch, "server.memory.app.query")
    await Q._list_by_score(
        _list(sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        {"ref_states": ["declined"], "id_prefix": "01234567-89ab"},
        None,
    )
    page, total = ch.statements("FROM loom.memory FINAL")
    for stmt in (page, total):
        assert STATE_KEYS in stmt.sql and stmt.params["ref_moved"] == SUPERSEDED_TRACE
        assert stmt.params["ref_names"] == [NS, SHADOW]
        assert "startsWith(toString(memory_id), {id_prefix:String})" in stmt.sql
        assert stmt.params["ref_states"] == ["declined"]


# ------------------------------------------------------------- refs on entries


async def test_refs_ride_projected_entries_and_are_left_out_when_none(
    reads: dict[str, list[Any]],
) -> None:
    """One refs read for the page; the dashboard names `fields` without the refs and still
    gets them, and an entry with none carries no field."""
    out = await Q._handle_memory_list(_list(fields=PAGE_FIELDS), None)
    assert reads["refs"] == [sorted([(NS, IN_FILE), (NS, PLAIN)])]
    in_file, plain = out.model_dump(mode="json")["entries"]
    assert in_file["instruction_refs"] == [
        {
            "repo": "repo:0123456789",
            "repo_name": "o/app",
            "path": "AGENTS.md",
            "commit": "1" * 40,
            "state": "present",
            "current": True,
            "rewrite_declined": False,
        }
    ]
    assert set(plain) == {"memory_key", "sensitivity", "said_by", "stage", "value", "tags"}


async def test_an_org_that_never_synced_reads_no_ref_for_the_page(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(org: str, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(refs_store, "org_has_refs", never)
    out = await Q._handle_memory_list(_list(), None)
    assert reads["refs"] == []
    assert all("instruction_refs" not in e for e in out.model_dump(mode="json")["entries"])


async def test_a_ref_at_an_older_hash_is_not_current(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def older(org: str, keys: Any, **kw: Any) -> dict[Any, Any]:
        return {(NS, IN_FILE): [_ref("kept", sha8="bbbbbbbb", declined="aaaaaaaa")]}

    monkeypatch.setattr(refs_store, "refs_for_memories", older)
    out = await Q._handle_memory_list(_list(), None)
    (ref,) = out.entries[0].instruction_refs
    assert (ref.state, ref.current, ref.rewrite_declined) == ("kept", False, True)


async def test_score_entries_carry_their_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The score order hashes its row as the recency order does (`selected_row_sha256`), so a
    ref at the row's hash is current and one at another hash is not."""
    RecordingCH(strict=False).on("value_preview AS value", [_score_row()]).install(
        monkeypatch, "server.memory.app.query"
    )

    async def has(org: str, **kw: Any) -> bool:
        return True

    async def refs(org: str, keys: Any, **kw: Any) -> dict[Any, Any]:
        return {(NS, IN_FILE): [_ref("present"), _ref("kept", sha8="bbbbbbbb")]}

    monkeypatch.setattr(refs_store, "org_has_refs", has)
    monkeypatch.setattr(refs_store, "refs_for_memories", refs)
    out = await Q._list_by_score(
        _list(sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        {"ref_states": None, "id_prefix": ""},
        None,
    )
    (entry,) = out.entries
    assert entry.label is not None
    assert entry.label.namespaces == ["source"]
    assert [(r.state, r.current) for r in entry.instruction_refs] == [
        ("present", True),
        ("kept", False),
    ]


# ------------------------------------------------------------- a labelled row's refs


def _reads_sets(monkeypatch: pytest.MonkeyPatch, *sets: int) -> None:
    """The request's label scope over a namespace: its derived shadow read under `sets`."""

    async def load(org: str, targets: Any) -> LabelScope:
        return LabelScope(targets=targets, shadows={SHADOW: sets} if sets else {})

    monkeypatch.setattr(label_scope, "_loader", load)


_REFS_INSERT = (
    "INSERT INTO loom.memory_instruction_refs (org, repo_id, namespace, memory_id, agent, "
    "user_id, session_id, memory_key, state, content_sha8, version) VALUES "
)


def _refs_values(*refs: tuple[str, str, str]) -> str:
    """The rows of present refs at one hash, each (namespace, memory id, key) of a memory
    the bot wrote, as a sync stores them: under the memory's identity."""
    return ", ".join(
        f"('acme', 'r1', '{ns}', '{mid}', 'bot', '-', '-', '{key}', 'present', 'aaaaaaaa', 1)"
        for ns, mid, key in refs
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_ref_lists_its_memorys_row_under_either_name_and_a_hidden_rows_adds_nothing(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ref stays under the name its key was synced in, and a labelled write moves the key
    between the namespace and its derived shadow with its id, deleting the version under
    the other name (`SUPERSEDED_TRACE`). `instruction_state` lists a memory's live row under
    either name, and a deleted row other than one a move left: the labelled row by its
    shadow's ref, the key synced before its move into the shadow by the namespace's ref,
    and a person's deleted row by its own ref. A row the label scope leaves out (another
    set) adds nothing to the list or its count, and nor does the version a move left
    under the namespace beside it. A person's kept version (set 22) beside the shared row
    of its key, with the same identity and id, holds its ref under the shadow: no move
    left it there, so the shared row is not listed for it. Fails when the filter reads the
    refs of the namespace's own name alone, matches a ref only beside the name it is
    stored under, follows one to the other name that no move left, or lists the version a
    move left."""
    ch = clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_instruction_refs")
    )
    moved = f"'{SUPERSEDED_TRACE}', '2026-09-01 00:00:00'"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, status, version, label_set_id, source_trace, "
        "tombstoned_at) VALUES "
        f"('acme', 'team', 'bot', '-', '-', 'k/plain', '{PLAIN}', 'semantic', '\"v\"', "
        "'active', 1, 0, '', NULL), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'k/labelled', '{LABELLED}', 'semantic', "
        "'\"v\"', 'active', 1, 21, '', NULL), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'k/hidden', '{HIDDEN}', 'semantic', '\"v\"', "
        "'active', 1, 22, '', NULL), "
        f"('acme', 'team', 'bot', '-', '-', 'k/moved', '{MOVED}', 'semantic', '\"v\"', "
        f"'active', 2, 0, {moved}), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'k/moved', '{MOVED}', 'semantic', '\"v\"', "
        "'active', 3, 22, '', NULL), "
        f"('acme', 'team', 'bot', '-', '-', 'k/followed', '{FOLLOWED}', 'semantic', '\"v\"', "
        f"'active', 2, 0, {moved}), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'k/followed', '{FOLLOWED}', 'semantic', "
        "'\"v\"', 'active', 3, 21, '', NULL), "
        f"('acme', 'team', 'bot', '-', '-', 'k/deleted', '{DELETED}', 'semantic', '\"v\"', "
        "'active', 2, 0, '', '2026-09-01 00:00:00'), "
        f"('acme', 'team', 'bot', '-', '-', 'k/kept', '{KEPT}', 'semantic', '\"v\"', "
        "'active', 1, 0, '', NULL), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'k/kept', '{KEPT}', 'semantic', '\"w\"', "
        "'active', 2, 22, '', NULL)"
    )
    await ch.execute(
        _REFS_INSERT
        + _refs_values(
            (SHADOW, LABELLED, "k/labelled"),
            (SHADOW, HIDDEN, "k/hidden"),
            (SHADOW, MOVED, "k/moved"),
            (NS, FOLLOWED, "k/followed"),
            (NS, DELETED, "k/deleted"),
            (SHADOW, KEPT, "k/kept"),
        )
    )
    ident = Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    present = ["present", "kept"]

    async def listed(**kw: Any) -> list[str]:
        page = await memory_repo.list_by_namespace(
            ident, scope=WHOLE_NAMESPACE, ref_states=present, limit=10, ch=ch, **kw
        )
        return sorted(f"{r.memory_key}@{r.namespace}" for r in page)

    async def counted(**kw: Any) -> int:
        return await memory_repo.count_by_namespace(
            ident, scope=WHOLE_NAMESPACE, ref_states=present, ch=ch, **kw
        )

    _reads_sets(monkeypatch, 21)
    assert await listed() == [f"k/followed@{SHADOW}", f"k/labelled@{SHADOW}"]
    assert await listed(include_tombstoned=True) == [
        "k/deleted@team",
        f"k/followed@{SHADOW}",
        f"k/labelled@{SHADOW}",
    ]
    assert (await counted(), await counted(include_tombstoned=True)) == (2, 3)
    _reads_sets(monkeypatch)
    assert await listed() == []
    assert await listed(include_tombstoned=True) == ["k/deleted@team"]
    assert (await counted(), await counted(include_tombstoned=True)) == (0, 1)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_moved_keys_live_row_carries_the_ref_stored_under_the_other_name(
    reads: dict[str, list[Any]], tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`memory.list` probes the refs of the namespace and its derived shadow, and reads each
    listed memory's refs under both names by its id: the live row of a key a labelled
    write moved into the shadow after a sync is listed under `instruction_state` with the
    ref stored under the namespace's name, and the version the move left there, listed
    beside it, carries none. The shared row beside a person's kept version, which holds
    the same identity and id and its own ref under the shadow, carries none either: no
    move left the kept version there. Fails when the probe or the row's refs read one name
    alone, or a ref only beside the name it is stored under, or beside the version a move
    left, or follow a ref to the other name that no move left."""
    ch = clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_instruction_refs")
    )
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, status, version, label_set_id, source_trace, "
        "tombstoned_at) VALUES "
        f"('acme', 'team', 'bot', '-', '-', 'rules/labelled', '{LABELLED}', 'semantic', "
        f"'\"v\"', 'active', 2, 0, '{SUPERSEDED_TRACE}', '2026-09-02 00:00:00'), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'rules/labelled', '{LABELLED}', 'semantic', "
        "'\"v\"', 'active', 3, 21, '', NULL), "
        f"('acme', 'team', 'bot', '-', '-', 'rules/kept', '{KEPT}', 'semantic', '\"v\"', "
        "'active', 1, 0, '', NULL), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'rules/kept', '{KEPT}', 'semantic', '\"w\"', "
        "'active', 2, 22, '', NULL)"
    )
    await ch.execute(
        _REFS_INSERT + _refs_values((NS, LABELLED, "rules/labelled"), (SHADOW, KEPT, "rules/kept"))
    )
    monkeypatch.setattr(refs_store, "_default_client", lambda: ch)
    monkeypatch.setattr(refs_store, "any_memory_in_state", ANY_MEMORY_IN_STATE)
    monkeypatch.setattr(refs_store, "refs_for_memories", REFS_FOR_MEMORIES)
    left = _row("rules/labelled", LABELLED).model_copy(
        update={"tombstoned_at": datetime(2026, 9, 2), "source_trace": SUPERSEDED_TRACE}
    )

    async def list_by_namespace(identity: Any, **kw: Any) -> list[MemoryRow]:
        reads["list"].append(kw)
        return [_row("rules/labelled", LABELLED, namespace=SHADOW), left, _row("rules/kept", KEPT)]

    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    out = await Q._handle_memory_list(
        _list(instruction_state="present", include_tombstoned=True), None
    )
    live, moved, shared = out.entries
    assert (live.memory_id, moved.memory_id, shared.memory_id) == (LABELLED, LABELLED, KEPT)
    assert [(r.state, r.current) for r in live.instruction_refs] == [("present", True)]
    assert moved.instruction_refs == shared.instruction_refs == []


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_memorys_refs_follow_its_key_only_from_a_version_a_move_left(
    tmp_path: Any,
) -> None:
    """The refs `memory.get` and `memory.get_by_id` show (`refs_for_memories`): a ref is the
    memory's under the name it is stored under, and under the other name of its namespace
    only when the version under its own name is the one a move left (`SUPERSEDED_TRACE`).
    A person's kept version beside the shared row of its key (same identity, same id,
    both live) keeps its ref to itself; a key moved into the shadow after its sync carries
    the namespace's ref on its live row, and the version the move left carries none.
    Fails when a ref is attached by its id under either name."""
    ch = clickhouse_local.KeptCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_instruction_refs")
    )
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, status, version, label_set_id, source_trace, "
        "tombstoned_at) VALUES "
        f"('acme', 'team', 'bot', '-', '-', 'k/kept', '{KEPT}', 'semantic', '\"v\"', "
        "'active', 1, 0, '', NULL), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'k/kept', '{KEPT}', 'semantic', '\"w\"', "
        "'active', 2, 22, '', NULL), "
        f"('acme', 'team', 'bot', '-', '-', 'k/moved', '{MOVED}', 'semantic', '\"v\"', "
        f"'active', 2, 0, '{SUPERSEDED_TRACE}', '2026-09-01 00:00:00'), "
        f"('acme', '{SHADOW}', 'bot', '-', '-', 'k/moved', '{MOVED}', 'semantic', '\"v\"', "
        "'active', 3, 21, '', NULL)"
    )
    await ch.execute(_REFS_INSERT + _refs_values((SHADOW, KEPT, "k/kept"), (NS, MOVED, "k/moved")))
    keys = [(NS, KEPT), (SHADOW, KEPT), (NS, MOVED), (SHADOW, MOVED)]
    found = await refs_store.refs_for_memories(ORG, keys, ch=ch)
    assert sorted((key, [r.state for r in refs]) for key, refs in found.items()) == [
        ((SHADOW, MOVED), ["present"]),
        ((SHADOW, KEPT), ["present"]),
    ]
