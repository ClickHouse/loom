"""The statements over loom.memory_instruction_refs, and a memory's refs on memory.get."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch as core_ch
from server.core import ch_params
from server.core.request_work import RequestWork, bind
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import instructions
from server.memory.domain.instruction_lines import NIL_ID
from server.memory.domain.labels import SUPERSEDED_TRACE
from server.memory.store import instructions as store
from server.memory.store.instructions import LocateTooBroad, MemoryRef, RefRow
from server.observability import degradations
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, server_error
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.schema_ddl import column_names
from tests.unit.test_decision_trust import reads  # noqa: F401 — the fixture
from tests.unit.test_memory_get_decision_people import _served, recorded  # noqa: F401
from tests.unit.test_memory_get_if_version import env  # noqa: F401 — the fixture

ORG, REPO, TAG = "acme", "0123456789", "repo:0123456789"
MID = "00000001-aaaa-4bbb-8ccc-dddddddddddd"


def _ref_row(memory_id: str = MID, **kw: Any) -> dict[str, Any]:
    return {
        "namespace": "P",
        "memory_id": memory_id,
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": "k1",
        "repo_name": "o/app",
        "path": "AGENTS.md",
        "content_sha8": "aaaaaaaa",
        "state": "present",
        "declined_sha8": "",
        "loaded_by": ["codex"],
        "commit": "1" * 40,
        "committed_at": 10,
        "version": 7,
    } | kw


async def test_refs_for_repo_binds_the_names_under_final_without_a_state_filter() -> None:
    ch = RecordingCH().on("FROM loom.memory_instruction_refs FINAL", [_ref_row()])
    read = await store.refs_for_repo(ORG, REPO, ["P~derived", "P"], ch=ch)
    (stmt,) = ch.statements()
    assert "WHERE org = {org:String} AND repo_id = {repo:String}" in stmt.sql
    assert "AND (namespace IN {names:Array(String)})" in stmt.sql
    assert "state =" not in stmt.sql and "PREWHERE" not in stmt.sql and "/*" not in stmt.sql
    # Sort-key order, a cap a name: a cut past it keeps each name's watermark.
    assert "ORDER BY namespace, memory_id\nLIMIT {cap:UInt32} BY namespace" in stmt.sql
    assert stmt.params == {
        "org": ORG,
        "repo": REPO,
        "names": ["P", "P~derived"],
        "cap": store.REFS_PER_NAMESPACE + 1,
    }
    assert read.over == frozenset()
    assert read.refs == {
        ("P", MID): RefRow(
            namespace="P",
            memory_id=MID,
            agent="a",
            user_id="u",
            session_id="-",
            memory_key="k1",
            repo_name="o/app",
            path="AGENTS.md",
            content_sha8="aaaaaaaa",
            state="present",
            loaded_by=("codex",),
            commit="1" * 40,
            committed_at=10,
            version=7,
        )
    }


async def test_refs_for_repo_with_ids_reads_their_refs_of_every_name_and_nothing_bare() -> None:
    """With ids, the refs of every other name whose memory id starts with one of them are
    read in the same statement, sorted first within each name; with no name and no id
    nothing is read."""
    ch = RecordingCH().on("FROM loom.memory_instruction_refs FINAL", [])
    await store.refs_for_repo(ORG, REPO, ["P"], ids=["00000001-aaaa"], ch=ch)
    assert (await store.refs_for_repo(ORG, REPO, [], ch=ch)).refs == {}
    (stmt,) = ch.statements()
    assert (
        "AND (namespace IN {names:Array(String)}"
        " OR substring(toString(memory_id), 1, 13) IN {ids:Array(String)})\n"
    ) in stmt.sql
    assert (
        "ORDER BY namespace, substring(toString(memory_id), 1, 13) NOT IN {ids:Array(String)},"
        " memory_id\nLIMIT {cap:UInt32} BY namespace"
    ) in stmt.sql
    assert stmt.params["ids"] == ["00000001-aaaa"]


@pytest.mark.parametrize(
    ("scope", "bound"),
    [
        (WHOLE_NAMESPACE, ""),
        (
            ReadFilters(scope="own", user_id="u", session_id=None),
            " AND user_id = {scope_uid:String}",
        ),
        (
            ReadFilters(scope="own_session", user_id="u", session_id="s"),
            " AND user_id = {scope_uid:String} AND session_id = {scope_sid:String}",
        ),
    ],
    ids=["whole", "own-user", "own-session"],
)
async def test_refs_for_repo_binds_a_narrowed_read_scope(scope: ReadFilters, bound: str) -> None:
    """Under a narrowed read scope the read selects only the refs of rows the scope reads,
    so the cap counts no other user's. Fails when the scope is left to the caller."""
    ch = RecordingCH().on("FROM loom.memory_instruction_refs FINAL", [])
    await store.refs_for_repo(ORG, REPO, ["P"], scope=scope, ch=ch)
    (stmt,) = ch.statements()
    assert f"AND (namespace IN {{names:Array(String)}}){bound}\nORDER BY" in stmt.sql


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_refs_for_repo_caps_each_name_alone_and_reads_no_other_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Each name keeps its first refs in memory-id order up to the cap, its watermark
    first, whatever another name holds, and one past it is named in `over`. A name not
    asked is read only for the ids given. Under `FINAL` a key's newest version is the one
    read, and two versions of a key count once. Fails when one cap is shared by the names,
    or a name not asked is read whole."""
    monkeypatch.setattr(store, "REFS_PER_NAMESPACE", 3)
    ch = KeptCH(tmp_path, ddl("memory_instruction_refs"))

    def ref(namespace: str, i: int, **kw: Any) -> dict[str, Any]:
        row = _ref_row(f"0000000{i}-aaaa-4bbb-8ccc-dddddddddddd", namespace=namespace) | kw
        return {**row, "org": ORG, "repo_id": REPO}

    wm = {"memory_id": NIL_ID, "state": "synced", "memory_key": ""}
    rows = [ref("A", 0, **wm), *(ref("A", i) for i in range(1, 5))]  # one past the cap
    rows += [ref("B", 1), ref("B", 2), ref("B", 2, state="declined", version=8)]
    rows += [ref("C", 1), ref("C", 2)]  # a name not asked
    for row in rows:
        await ch.insert("loom.memory_instruction_refs", [row])
    read = await store.refs_for_repo(ORG, REPO, ["A", "B"], ch=ch)
    assert read.over == frozenset({"A"})
    assert sorted(read.refs) == [
        ("A", NIL_ID),
        ("A", "00000001-aaaa-4bbb-8ccc-dddddddddddd"),
        ("A", "00000002-aaaa-4bbb-8ccc-dddddddddddd"),
        ("B", "00000001-aaaa-4bbb-8ccc-dddddddddddd"),
        ("B", "00000002-aaaa-4bbb-8ccc-dddddddddddd"),
    ]
    assert read.refs[("B", "00000002-aaaa-4bbb-8ccc-dddddddddddd")].state == "declined"
    assert "holds more than 3 under a name" in caplog.text
    with_ids = await store.refs_for_repo(ORG, REPO, ["B"], ids=["00000002-aaaa"], ch=ch)
    assert sorted(with_ids.refs) == [
        ("A", "00000002-aaaa-4bbb-8ccc-dddddddddddd"),
        ("B", "00000001-aaaa-4bbb-8ccc-dddddddddddd"),
        ("B", "00000002-aaaa-4bbb-8ccc-dddddddddddd"),
        ("C", "00000002-aaaa-4bbb-8ccc-dddddddddddd"),
    ]
    assert with_ids.over == frozenset()


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_refs_for_repo_keeps_a_ref_of_an_id_asked_past_the_cut_of_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A name past the cap (3 here) whose ref of an id asked for sorts after the cut still
    returns that ref, beside its watermark, and is named in `over`; under a narrowed scope
    another user's refs count toward no cap. Fails when the cut drops the refs of the ids
    a sync names, or counts refs the scope does not read."""
    monkeypatch.setattr(store, "REFS_PER_NAMESPACE", 3)
    ch = KeptCH(tmp_path, ddl("memory_instruction_refs"))

    def ref(i: int, **kw: Any) -> dict[str, Any]:
        row = _ref_row(f"0000000{i}-aaaa-4bbb-8ccc-dddddddddddd", namespace="A") | kw
        return {**row, "org": ORG, "repo_id": REPO}

    wm = {"memory_id": NIL_ID, "state": "synced", "memory_key": "", "user_id": "-"}
    rows = [ref(0, **wm), *(ref(i) for i in range(1, 9))]
    await ch.insert("loom.memory_instruction_refs", rows)
    read = await store.refs_for_repo(ORG, REPO, ["A"], ids=[NIL_ID[:13], "00000008-aaaa"], ch=ch)
    assert read.over == frozenset({"A"})
    assert sorted(read.refs) == [
        ("A", NIL_ID),
        ("A", "00000001-aaaa-4bbb-8ccc-dddddddddddd"),
        ("A", "00000008-aaaa-4bbb-8ccc-dddddddddddd"),
    ]
    bob = [
        ref(i, user_id="bob", memory_id=f"0000000{i}-bbbb-4bbb-8ccc-dddddddddddd")
        for i in (1, 2, 3)
    ]
    await ch.insert("loom.memory_instruction_refs", bob)
    mine = ReadFilters(scope="own", user_id="u", session_id=None)
    read = await store.refs_for_repo(ORG, REPO, ["A"], scope=mine, ch=ch)
    assert read.over == frozenset({"A"}), "u's own eight refs pass the cap"
    assert all(r.user_id == "u" for r in read.refs.values())
    monkeypatch.setattr(store, "REFS_PER_NAMESPACE", 8)
    read = await store.refs_for_repo(ORG, REPO, ["A"], scope=mine, ch=ch)
    assert (read.over, len(read.refs)) == (frozenset(), 8)


async def test_refs_for_memories_reads_both_names_of_a_key_and_drops_undone_declines() -> None:
    """A ref is its memory's under the name it is stored under, and under the other name
    of the memory's namespace when the version under its own name is the one a move left
    (`moved`): a key moves between a namespace and its derived shadow with its id, and its
    ref stays under the name it was synced in. A ref under the other name whose version no
    move left is another version's (a person's kept version beside its shared one), and
    another namespace's ref of the id (a restore keeps ids) is not the memory's. One
    statement reads both names and judges the move in ClickHouse."""

    def row(
        repo: str, state: str, sha8: str, namespace: str = "P", *, moved: bool = True
    ) -> dict[str, Any]:
        return {
            "repo_id": repo,
            "namespace": namespace,
            "memory_id": MID,
            "last_repo_name": "o/app",
            "last_path": "AGENTS.md",
            "last_commit": "",
            "last_state": state,
            "last_sha8": sha8,
            "last_declined_sha8": "",
            "moved": moved,
        }

    ch = RecordingCH().on(
        "FROM loom.memory_instruction_refs",
        [
            row("r1", "present", "aaaaaaaa"),
            row("r2", "declined", ""),
            row("r3", "declined", "b"),
            row("r4", "present", "aaaaaaaa", namespace="P~derived", moved=False),
            row("r5", "present", "aaaaaaaa", namespace="Q", moved=False),
            row("r6", "present", "aaaaaaaa", moved=False),
        ],
    )
    refs = await store.refs_for_memories(ORG, [("P~derived", MID)], ch=ch)
    (stmt,) = ch.statements()
    assert "argMax(state, version)" in stmt.sql
    assert "namespace IN {nss:Array(String)} AND memory_id IN {ids:Array(UUID)}" in stmt.sql
    assert "GROUP BY repo_id, namespace, memory_id" in stmt.sql
    assert "(namespace, memory_id) IN (" in stmt.sql and "AS moved" in stmt.sql
    assert "source_trace = {ref_moved:String}" in stmt.sql
    assert stmt.params == {
        "org": ORG,
        "nss": ["P", "P~derived"],
        "ids": [MID],
        "ref_moved": SUPERSEDED_TRACE,
    }
    assert list(refs) == [("P~derived", MID)]
    assert [(r.repo_id, r.state) for r in refs[("P~derived", MID)]] == [
        ("r1", "present"),
        ("r3", "declined"),
        ("r4", "present"),
    ]
    assert await store.refs_for_memories(ORG, [], ch=ch) == {}
    assert len(ch.statements()) == 1


async def test_org_has_refs() -> None:
    assert await store.org_has_refs(ORG, ch=RecordingCH().on("LIMIT 1", [{"one": 1}]))
    assert not await store.org_has_refs(ORG, ch=RecordingCH().on("LIMIT 1", []))


async def test_insert_refs_adds_the_org_and_repository() -> None:
    ch = RecordingCH()
    row = RefRow(namespace="P", memory_id=NIL_ID, state="synced", loaded_by=("codex",))
    await store.insert_refs(ORG, REPO, [row], ch=ch)
    await store.insert_refs(ORG, REPO, [], ch=ch)
    (inserted,) = ch.inserted("loom.memory_instruction_refs")
    assert inserted["org"] == ORG and inserted["repo_id"] == REPO
    assert inserted["loaded_by"] == ["codex"] and inserted["state"] == "synced"
    # Under FINAL a row replaces its key's whole row: each write carries every column but
    # the time it was observed.
    assert set(inserted) == set(column_names("memory_instruction_refs")) - {"observed_at"}


OTHER = "00000002-aaaa-4bbb-8ccc-dddddddddddd"


def _written() -> list[RefRow]:
    return [
        RefRow(namespace="P", memory_id=MID, version=40),
        RefRow(namespace="P", memory_id=OTHER, version=41),
        RefRow(namespace="P", memory_id=NIL_ID, state="synced", version=10_000),
    ]


async def test_insert_refs_reads_nothing_more_without_an_erasure() -> None:
    ch = RecordingCH().on("loom.erasure_requests", [])
    await store.insert_refs(ORG, REPO, _written(), ch=ch)
    (read,) = ch.statements()
    assert "FROM loom.erasure_requests FINAL" in read.sql and read.params["orgs"] == [ORG]
    assert len(ch.inserted("loom.memory_instruction_refs")) == 3


async def test_insert_refs_drops_the_refs_of_erased_memories_during_an_erasure() -> None:
    """A sync that read before an erasure's `code_links.delete` step and wrote after it:
    the refs of memories gone from their namespace are deleted again, up to the newest
    version written; the watermark row and a live memory's ref stay."""
    ch = (
        RecordingCH()
        .on("loom.erasure_requests", [{"org": ORG}])
        .on("FROM loom.memory ", [{"namespace": "P", "mid": OTHER}])
    )
    await store.insert_refs(ORG, REPO, _written(), ch=ch)
    (memory_read,) = ch.statements("FROM loom.memory ")
    assert memory_read.params == {"org": ORG, "nss": ["P"], "ids": sorted([MID, OTHER])}
    (delete,) = ch.statements("DELETE FROM loom.memory_instruction_refs", kind="execute")
    assert "lightweight_deletes_sync = 2" in delete.sql
    assert delete.params == {"org": ORG, "repo": REPO, "keys": [("P", MID)], "upto": 40}


async def test_insert_refs_of_watermarks_alone_reads_nothing() -> None:
    ch = RecordingCH()
    await store.insert_refs(ORG, REPO, _written()[2:], ch=ch)
    assert ch.statements() == []


async def test_locate_reads_tagged_keys_under_a_row_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "memory_instructions_locate_max_rows_to_read", 1234)
    ceilings: list[Any] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        ceilings.append(core_ch._ceilings_var.get())
        return [
            {
                "namespace": "P",
                "agent": "a",
                "user_id": "u",
                "session_id": "-",
                "memory_key": "k1",
                "head_id": MID,
                "head_tags": [TAG],
                "head_status": "active",
                "head_live": 1,
                "head_pinned": 1,
                "head_reinforcement": 2,
                "last_updated": datetime(2026, 12, 1, tzinfo=UTC),
            }
        ]

    ch = RecordingCH().on("FROM loom.memory", answer)
    (found,) = await store.locate_repo_keys(ORG, ["P"], TAG, scope=WHOLE_NAMESPACE, ch=ch)
    assert (found.memory_id, found.tags, found.live, found.pinned, found.reinforcement_count) == (
        MID,
        (TAG,),
        True,
        True,
        2,
    )
    narrowed = ReadFilters(scope="own_user", user_id="u", session_id=None)
    await store.locate_repo_keys(ORG, ["P"], TAG, scope=narrowed, prefixes=["00000001-aaaa"], ch=ch)
    whole, scoped = ch.statements()
    assert "FINAL" not in whole.sql and "has(tags, {repo:String})" in whole.sql
    assert "substring(toString(memory_id)" not in whole.sql and "scope_uid" not in whole.sql
    assert "substring(toString(memory_id), 1, 13) IN {prefixes:Array(String)}" in scoped.sql
    assert "user_id = {scope_uid:String}" in scoped.sql
    assert scoped.params["prefixes"] == ["00000001-aaaa"] and scoped.params["scope_uid"] == "u"
    assert ceilings == [{"max_rows_to_read": 1234}] * 2


async def _locate_repo_keys(ch: RecordingCH) -> object:
    return await store.locate_repo_keys(ORG, ["P"], TAG, scope=WHOLE_NAMESPACE, ch=ch)


async def _locate_per_item_keys(ch: RecordingCH) -> object:
    return await store.locate_per_item_keys(
        ORG, {"P~derived": frozenset({21})}, TAG, user_id="-", scope=WHOLE_NAMESPACE, cap=20, ch=ch
    )


@pytest.mark.parametrize("locate", [_locate_repo_keys, _locate_per_item_keys])
async def test_locate_past_its_ceiling_is_too_broad_and_other_errors_propagate(
    locate: Callable[[RecordingCH], Awaitable[object]],
) -> None:
    def too_many(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Limit for rows (controlled by 'max_rows_to_read') exceeded", 158)

    def other(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Table loom.memory does not exist", 60)

    with pytest.raises(LocateTooBroad):
        await locate(RecordingCH().on("FROM", too_many))
    with pytest.raises(Exception, match="does not exist"):
        await locate(RecordingCH().on("FROM", other))


async def test_locate_per_item_keys_splits_a_shadows_sets_over_fields_that_fit() -> None:
    """A shadow can hold more label sets that carry items than one form field carries: its
    ids are bound in as many parameters as fit, each a term, and a short list in one. Fails
    when the ids are bound whole, which ClickHouse refuses as "Field value too long"."""
    many = frozenset(range(2**63, 2**63 + 10_000))
    ch = RecordingCH().on("FROM loom.memory", [])
    await store.locate_per_item_keys(
        ORG,
        {"P~derived": many, "Q~derived": frozenset({21})},
        TAG,
        user_id="-",
        scope=WHOLE_NAMESPACE,
        cap=20,
        ch=ch,
    )
    (stmt,) = ch.statements()
    parts = [v for k, v in stmt.params.items() if k == "i0" or k.startswith("i0_")]
    assert len(parts) > 1 and all(ch_params.fits(p) for p in parts)
    assert sorted(i for p in parts for i in p) == sorted(many)
    assert "label_set_id IN {i0_1:Array(UInt64)}" in stmt.sql
    assert "(namespace = {s1:String} AND label_set_id IN {i1:Array(UInt64)})" in stmt.sql
    assert stmt.params["i1"] == [21]


# ---- a memory's refs on memory.get and memory.get_by_id


@pytest.fixture
def refs_read(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def has_refs(org: str) -> bool:
        calls.append(("has", org))
        return org == ORG

    async def for_memories(
        org: str, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], list[MemoryRef]]:
        calls.append((org, keys))

        def ref(repo: str, state: str, sha8: str, declined: str = "") -> MemoryRef:
            return MemoryRef(repo, "o/app", "AGENTS.md", "1" * 40, state, sha8, declined)

        return {
            ("P", MID): [
                ref("r1", "present", "aaaaaaaa"),
                ref("r2", "kept", "cccccccc", declined="aaaaaaaa"),
                ref("r3", "declined", "cccccccc"),
            ]
        }

    monkeypatch.setattr(store, "org_has_refs", has_refs)
    monkeypatch.setattr(store, "refs_for_memories", for_memories)
    return calls


async def test_a_memorys_refs_say_whether_they_are_at_its_current_hash(refs_read) -> None:
    sha = "aaaaaaaa" + "0" * 56
    refs = await instructions.instruction_refs_of(ORG, "P", MID, sha, op="memory.get")
    assert refs_read == [("has", ORG), (ORG, [("P", MID)])]
    assert [(r.repo, r.state, r.current, r.rewrite_declined) for r in refs] == [
        ("repo:r1", "present", True, False),
        ("repo:r2", "kept", False, True),
        ("repo:r3", "declined", False, False),
    ]
    assert refs[0].model_dump() == {
        "repo": "repo:r1",
        "repo_name": "o/app",
        "path": "AGENTS.md",
        "commit": "1" * 40,
        "state": "present",
        "current": True,
        "rewrite_declined": False,
    }


@pytest.mark.parametrize("read", ["memory.get", "memory.get_by_id"])
async def test_a_ref_the_caller_does_not_read_changes_no_get_answer_and_no_count(
    recorded: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    read: str,
) -> None:
    """Whether the org holds a ref, and the refs of a served memory's id under both names
    of its namespace (a person's kept version's too), are read as private work. The answer,
    the statements, rows and bytes the request counts, and its `Server-Timing` are the same
    with no ref in the org and with one ref of a namespace the caller does not read. Each
    refs read notes one statement of 100 bytes a ref the org holds, and the get's own
    read one of 1,000 bytes, as the client notes a statement's summary. Fails when the
    request counts either refs read, or leaves its store parts out of `Server-Timing` only
    in an org that holds a ref."""
    from server.core import request_work
    from server.transport.http import server_timing_header

    def note(refs: list[str]) -> None:
        n = len(refs)
        request_work.note_ch_summary({"read_rows": n, "read_bytes": 100 * n, "elapsed_ns": 1})

    seen = []
    for refs in ([], ["hidden-team"]):

        async def has_refs(org: str, refs: list[str] = refs) -> bool:
            note(refs)
            return bool(refs)

        async def for_memories(org: str, keys: Any, refs: list[str] = refs) -> dict[Any, Any]:
            note(refs)
            return {}  # the one ref is of a namespace the caller does not read

        monkeypatch.setattr(store, "org_has_refs", has_refs)
        monkeypatch.setattr(store, "refs_for_memories", for_memories)
        instructions.instruction_hide._ORG.clear()
        bag = RequestWork()
        with bind(bag):
            request_work.note_ch_summary({"read_rows": 1, "read_bytes": 1000, "elapsed_ns": 1})
            answer = await _served(read)
            header = server_timing_header(0, 0, narrowed=False)
        seen.append((answer, (bag.ch_statements, bag.ch_read_rows, bag.ch_read_bytes), header))
    assert seen[0] == seen[1]
    assert seen[0][1] == (1, 1, 1000) and "ch;" in seen[0][2]


async def test_a_memory_with_no_hash_matches_no_ref(refs_read) -> None:
    refs = await instructions.instruction_refs_of(ORG, "P", MID, "", op="memory.get")
    assert not any(r.current or r.rewrite_declined for r in refs)


async def test_an_org_that_never_synced_reads_no_ref(refs_read) -> None:
    assert await instructions.instruction_refs_of("other", "P", MID, "a" * 64, op="x") == []
    assert refs_read == [("has", "other")]


async def test_a_failed_read_serves_the_memory_without_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail(org: str) -> bool:
        raise RuntimeError("down")

    monkeypatch.setattr(store, "org_has_refs", fail)
    degradations.begin()
    assert await instructions.instruction_refs_of(ORG, "P", MID, "a" * 64, op="memory.get") == []
    assert any("memory.get: instruction_refs_unread" in n for n in degradations.current())


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_locate_per_item_keys_judges_each_keys_newest_version(tmp_path: Path) -> None:
    """The keys of the shadow whose newest version is tagged, live, active and stored under
    one of the sets given, with that version's set and removals. Fails when a version the
    key replaced decides (a later one dropped the tag, moved to another set, changed its
    removals or was deleted)."""
    shadow = "P~derived"
    ch = KeptCH(tmp_path, ddl("memory"))
    base = {"org": ORG, "namespace": shadow, "agent": "a", "user_id": "-", "session_id": "-"}
    base |= {"memory_type": "preference", "value": "v", "tags": [TAG], "label_set_id": 21}
    removed = ["acme/ops#0:everyone"]
    versions: dict[str, list[dict[str, Any]]] = {
        "plain": [{}],
        "removed": [{"reach_removed": removed}],
        "removal-cleared": [{"reach_removed": removed}, {}],
        "tag-dropped": [{}, {"tags": []}],
        "other-set": [{"label_set_id": 22}],
        "moved-away": [{}, {"label_set_id": 22}],
        "moved-in": [{"label_set_id": 22}, {}],
        "deleted": [{}, {"tombstoned_at": "2026-12-01 00:00:00"}],
        "another-user": [{"user_id": "u9"}],
    }
    for n, (key, rows) in enumerate(versions.items(), start=1):
        for version, over in enumerate(rows, start=1):
            row = {**base, "memory_key": key, "version": version, **over}
            row["memory_id"] = f"00000000-0000-0000-0000-{n:06d}{version:06d}"
            await ch.insert("loom.memory", [row])

    located = await store.locate_per_item_keys(
        ORG, {shadow: frozenset({21})}, TAG, user_id="-", scope=WHOLE_NAMESPACE, cap=20, ch=ch
    )
    assert sorted((h.memory_key, h.label_set_id, h.reach_removed) for h in located) == [
        ("moved-in", 21, ()),
        ("plain", 21, ()),
        ("removal-cleared", 21, ()),
        ("removed", 21, tuple(removed)),
    ]
    (head,) = await store.locate_per_item_keys(
        ORG,
        {shadow: frozenset({21})},
        TAG,
        user_id="u9",
        scope=ReadFilters(scope="own_user", user_id="u9", session_id=None),
        cap=20,
        ch=ch,
    )
    assert (head.namespace, head.memory_key, head.memory_id) == (
        shadow,
        "another-user",
        "00000000-0000-0000-0000-000009000001",
    )
