"""memory.list's instruction-file filters and refs, for the dashboard's Memories page.

`instruction_state` lists the memories a repository's instruction file carries (`present`,
a kept line included) or whose line a review declined (`declined`, an undone decline left
out), from loom.memory_instruction_refs. `marker` lists the memory whose id starts with a
pasted marker's 12 hex digits, from loom.memory alone. Every entry carries its refs as
`instruction_refs`, projected or not, and leaves the field out when it has none."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.errors import PastTimeUnsupportedError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import query as Q
from server.memory.store import instructions as refs_store
from server.memory.store.instructions import MemoryRef
from server.memory.store.reads import Identity
from server.memory.store.rows import MemoryRow
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "team"
IN_FILE = "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee"
PLAIN = "11111111-2222-4333-8444-555555555555"
SHA = "aaaaaaaa" + "0" * 56
# The dashboard's fields: `instruction_refs` is never named (an older replica answers a
# named unknown field with 422).
PAGE_FIELDS = ["memory_key", "value", "tags"]


def _row(key: str, memory_id: str) -> MemoryRow:
    return MemoryRow(
        org=ORG,
        namespace=NS,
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

    async def memory_ids_in_state(org: str, ns: str, states: Any, **kw: Any) -> list[str]:
        seen["states"].append(tuple(states))
        return [IN_FILE]

    async def org_has_refs(org: str, **kw: Any) -> bool:
        return True

    async def refs_for_memories(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, Any]:
        seen["refs"].append(sorted(ids))
        return {IN_FILE: [_ref("present")]}

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", overlay)
    monkeypatch.setattr(refs_store, "memory_ids_in_state", memory_ids_in_state)
    monkeypatch.setattr(refs_store, "org_has_refs", org_has_refs)
    monkeypatch.setattr(refs_store, "refs_for_memories", refs_for_memories)
    return seen


def _list(**kw: Any) -> MemoryListInput:
    return MemoryListInput(org=ORG, namespace=NS, agent="*", **kw)


# ------------------------------------------------------------- instruction_state


@pytest.mark.parametrize(
    ("asked", "states"), [("present", ("present", "kept")), ("declined", ("declined",))]
)
async def test_the_state_filter_lists_the_ids_its_refs_hold(
    reads: dict[str, list[Any]], asked: str, states: tuple[str, ...]
) -> None:
    """`present` also lists a kept line: a reviewer kept it, so it is still in the file."""
    await Q._handle_memory_list(_list(instruction_state=asked))
    assert reads["states"] == [states]
    assert [c["memory_ids"] for c in reads["list"]] == [[IN_FILE]]
    assert [c["memory_ids"] for c in reads["count"]] == [[IN_FILE], [IN_FILE]], "total, today"


async def test_no_memory_in_the_state_is_an_empty_page_without_a_memory_read(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def none(org: str, ns: str, states: Any, **kw: Any) -> list[str]:
        return []

    monkeypatch.setattr(refs_store, "memory_ids_in_state", none)
    out = await Q._handle_memory_list(_list(instruction_state="declined", fields=PAGE_FIELDS))
    assert (out.entries, out.total, out.truncated) == ([], 0, False)
    assert reads["version"] == reads["list"] == reads["count"] == []


async def test_the_counts_under_a_state_filter_are_read_again_on_each_list(
    reads: dict[str, list[Any]],
) -> None:
    """A sync changes the ids the filter matches and leaves the namespace version as it
    was, so a count remembered for that version would be another set's."""
    for _ in range(2):
        await Q._handle_memory_list(_list(instruction_state="present"))
    assert len(reads["count"]) == 4
    reads["count"].clear()
    for _ in range(2):
        await Q._handle_memory_list(_list())
    assert len(reads["count"]) == 2, "an unfiltered list keeps remembering its counts"


async def test_no_state_is_no_filter(reads: dict[str, list[Any]]) -> None:
    await Q._handle_memory_list(_list())
    assert reads["states"] == []
    assert reads["list"][0]["memory_ids"] is None and reads["list"][0]["id_prefix"] == ""


async def test_memory_ids_in_state_reads_the_newest_ref_without_final() -> None:
    """The state is tested after the merge (`HAVING` on `argMax`), never under `FINAL` where
    a moved predicate would bring back an older row; an undone decline (no hash) never
    matches; a memory with refs in two repositories is one id."""
    ch = RecordingCH().on(
        "FROM loom.memory_instruction_refs",
        [
            {"memory_id": IN_FILE, "last_state": "present", "last_sha8": "aaaaaaaa"},
            {"memory_id": IN_FILE, "last_state": "kept", "last_sha8": "bbbbbbbb"},
            {"memory_id": PLAIN, "last_state": "present", "last_sha8": "cccccccc"},
        ],
    )
    ids = await refs_store.memory_ids_in_state(ORG, NS, ("present", "kept"), ch=ch)
    assert ids == sorted([IN_FILE, PLAIN])
    (stmt,) = ch.statements()
    assert "FINAL" not in stmt.sql and "PREWHERE" not in stmt.sql
    assert "WHERE org = {org:String} AND namespace = {ns:String}" in stmt.sql
    assert "GROUP BY repo_id, memory_id" in stmt.sql
    assert "HAVING toString(last_state) IN {states:Array(String)}" in stmt.sql
    assert "(last_state != 'declined' OR last_sha8 != '')" in stmt.sql
    assert "LIMIT 10000" in stmt.sql
    assert stmt.params == {"org": ORG, "ns": NS, "states": ["present", "kept"]}


# ------------------------------------------------------------- marker


async def test_a_marker_filters_by_its_id_prefix_and_reads_no_ref(
    reads: dict[str, list[Any]],
) -> None:
    """A marker in an open rules PR has no ref yet, so the list matches loom.memory."""
    await Q._handle_memory_list(_list(marker="loom:0123456789ab.9e1c22ab"))
    assert [c["id_prefix"] for c in reads["list"]] == ["01234567-89ab"]
    assert [c["id_prefix"] for c in reads["count"]] == ["01234567-89ab"] * 2
    assert reads["states"] == [] and reads["list"][0]["memory_ids"] is None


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
    filters = {"memory_ids": [IN_FILE], "id_prefix": "01234567-89ab"}
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **filters)  # type: ignore[arg-type]
    await memory_repo.count_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **filters)  # type: ignore[arg-type]
    statements = ch.statements("FROM loom.memory FINAL")
    assert len(statements) == 2
    for stmt in statements:
        assert "memory_id IN {memory_ids:Array(UUID)}" in stmt.sql
        assert "startsWith(toString(memory_id), {id_prefix:String})" in stmt.sql
        assert stmt.params["memory_ids"] == [IN_FILE]
        assert stmt.params["id_prefix"] == "01234567-89ab"


async def test_the_store_reads_without_id_filters_add_neither_predicate() -> None:
    ch = RecordingCH(strict=False)
    ident = Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    await memory_repo.count_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    for stmt in ch.statements("FROM loom.memory FINAL"):
        assert "memory_ids" not in stmt.sql and "id_prefix" not in stmt.sql


async def test_the_score_order_applies_both_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch, "server.memory.app.query")
    await Q._list_by_score(
        _list(sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        {"memory_ids": [IN_FILE], "id_prefix": "01234567-89ab"},
    )
    page, total = ch.statements("FROM loom.memory FINAL")
    for stmt in (page, total):
        assert "memory_id IN {memory_ids:Array(UUID)}" in stmt.sql
        assert "startsWith(toString(memory_id), {id_prefix:String})" in stmt.sql


# ------------------------------------------------------------- refs on entries


async def test_refs_ride_projected_entries_and_are_left_out_when_none(
    reads: dict[str, list[Any]],
) -> None:
    """One refs read for the page; the dashboard names `fields` without the refs and still
    gets them, and an entry with none carries no field."""
    out = await Q._handle_memory_list(_list(fields=PAGE_FIELDS))
    assert reads["refs"] == [sorted([IN_FILE, PLAIN])]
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
    out = await Q._handle_memory_list(_list())
    assert reads["refs"] == []
    assert all("instruction_refs" not in e for e in out.model_dump(mode="json")["entries"])


async def test_a_ref_at_an_older_hash_is_not_current(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def older(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, Any]:
        return {IN_FILE: [_ref("kept", sha8="bbbbbbbb", declined="aaaaaaaa")]}

    monkeypatch.setattr(refs_store, "refs_for_memories", older)
    out = await Q._handle_memory_list(_list())
    (ref,) = out.entries[0].instruction_refs
    assert (ref.state, ref.current, ref.rewrite_declined) == ("kept", False, True)
