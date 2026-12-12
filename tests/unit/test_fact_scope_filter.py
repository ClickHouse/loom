"""The automatic surfaces serve a memory kept for one session, branch or person only on the
request's line of work, and leave one whose tags were not read out; the explicit reads
serve every row with its scope label. The statements are checked as they are sent
(`RecordingCH`); tests/unit/test_fact_scope.py checks the predicate itself."""

from __future__ import annotations

from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import serve_line
from server.memory.app.search.guidance import attach_stage
from server.memory.domain import fact_scope
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.request_repo import (
    set_request_branch,
    set_request_lineage,
    set_request_repo,
)
from server.observability import degradations
from tests.unit.ch_fake import RecordingCH

REPO = "0123456789"
OWNER = "human:dana@example.com"
PERSON = fact_scope.person_tag("o", OWNER)
LINE = ServeLine(lineage="s-abc", repo=REPO, branch="feat/x", person=PERSON[7:])
BRANCH_TAGS = ["scope:branch", "branch:feat/x", f"repo:{REPO}"]


def _hit(
    key: str, tags: list[str] | None, session: str = "-", *, writer: str = "", **more: Any
) -> _MemorySearchHit:
    """A present-time memory hit whose leg read `tags`, after the guidance stage took its
    head (`writer`: the head's recorded actor)."""
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"text of {key}",
        distance=0.1,
        similarity=0.9,
        **more,
    )
    hit._row_tags = None if tags is None else tuple(tags)
    hit._row_identity = ("a", "-", session)
    attach_stage(hit, {"actor": writer} if writer else {})
    return hit


def _keys(hits: list[Any]) -> list[str]:
    return [h.memory_key if hasattr(h, "memory_key") else h["memory_key"] for h in hits]


@pytest.fixture
def on_line(monkeypatch: pytest.MonkeyPatch) -> ServeLine:
    """The request names `LINE`: its headers and its session owner."""
    set_request_repo(f"repo:{REPO}")
    set_request_lineage("S-ABC")
    set_request_branch("feat/x")
    monkeypatch.setattr(serve_line, "session_owner", lambda: OWNER)
    return LINE


async def test_current_serve_line(on_line: ServeLine) -> None:
    assert await serve_line.current_serve_line("o", "ns") == on_line
    # A branch is named only with its repository.
    set_request_repo("")
    assert (await serve_line.current_serve_line("o", "ns")).branch == ""


async def test_startup_listing_sql_has_line(
    monkeypatch: pytest.MonkeyPatch, on_line: ServeLine
) -> None:
    ch = RecordingCH(strict=False)
    ident = memory_repo.Identity(org="o", namespace="ns", agent="*")
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, line=on_line, ch=ch)
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch)
    on, off = ch.calls
    assert fact_scope.in_line_sql() in on.sql
    assert fact_scope.in_line_params(on_line).items() <= on.params.items()
    assert fact_scope.in_line_sql() not in off.sql

    # Both listings of a startup pack, the pins and the recent rows, carry the line.
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    lines: list[Any] = []

    async def listing(ident: Any, **kw: Any) -> list[Any]:
        lines.append(kw.get("line"))
        return []

    monkeypatch.setattr(memory_repo, "list_by_namespace", listing)
    await handle_context_pack(
        ContextPackInput(org="o", namespace="ns", agent="a", mode="startup", top_k=5)
    )
    assert len(lines) >= 2 and set(lines) == {on_line}


def test_pack_drops_out_of_line_hits_and_cuts_to_top_k() -> None:
    found = [
        _hit("everywhere1", []),
        _hit("other_session", ["scope:session"], "s-other"),
        _hit("own_session", ["scope:session"], "s-abc"),
        _hit("other_branch", ["scope:branch", "branch:feat/y", f"repo:{REPO}"]),
        _hit("everywhere2", ["topic"]),
        _hit("own_branch", BRANCH_TAGS),
    ]
    taken = [_hit("taken_other", ["scope:person", "person:ffffffffffffffff"]), _hit("taken", [])]
    kept, kept_taken = serve_line.pack_hits(found, taken, LINE, top_k=3)
    assert _keys(kept) == ["everywhere1", "own_session", "everywhere2"]
    assert _keys(kept_taken) == ["taken"]


async def test_stack_sql_has_line(monkeypatch: pytest.MonkeyPatch, on_line: ServeLine) -> None:
    from server.memory.api.models_lifecycle import MemoryStackInput
    from server.memory.app import stack

    async def same_rows(_org: str, rows: list[Any]) -> tuple[list[Any], int]:
        return rows, 0

    monkeypatch.setattr(stack, "current_file_rows", same_rows)
    ch = RecordingCH(strict=False)
    input = MemoryStackInput(org="o", namespace="ns", agent="x")
    await stack._stack_pinned(ch, input, stack._StackFill(budget=4000))
    await stack._stack_recent(ch, input, stack._StackFill(budget=4000))
    reads = ch.statements("FROM loom.memory FINAL")
    assert len(reads) == 2
    for read in reads:
        assert fact_scope.in_line_sql() in read.sql
        assert fact_scope.in_line_params(on_line).items() <= read.params.items()


async def test_for_file_sql_has_line(monkeypatch: pytest.MonkeyPatch, on_line: ServeLine) -> None:
    """memory.for_file leaves the rows off the request's line out in its statement, before
    the LIMIT; a listing that serves several sessions reads on the line that names none."""
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app import for_file
    from server.memory.app.instruction_hide import NOTHING

    async def nothing_stated(*_: Any, **__: Any) -> Any:
        return NOTHING

    ch = RecordingCH(strict=False)
    monkeypatch.setattr(for_file, "get_client", lambda: ch)
    monkeypatch.setattr(for_file, "present_refs", nothing_stated)
    request = MemoryForFileInput(org="o", namespace="ns", path="src/a.py")
    await for_file.handle_memory_for_file(request)
    await for_file.listing_rows(request)
    served, listed = ch.statements("FROM loom.memory FINAL")
    for read, line in ((served, on_line), (listed, ServeLine())):
        assert f"AND {fact_scope.in_line_sql()}" in read.sql.split("ORDER BY")[0]
        assert fact_scope.in_line_params(line).items() <= read.params.items()


def test_for_file_drops_out_of_line() -> None:
    """memory.for_file serves rows as dicts, each with its tags and session id."""
    rows = [
        {"memory_key": "everywhere", "tags": [], "session_id": "-"},
        {"memory_key": "own_session", "tags": ["scope:session"], "session_id": "S-ABC"},
        {
            "memory_key": "lineage_tag",
            "tags": ["scope:session", "lineage:s-abc"],
            "session_id": "x",
        },
        {"memory_key": "other_session", "tags": ["scope:session"], "session_id": "s-other"},
        {"memory_key": "mine", "tags": ["scope:person", PERSON], "session_id": "-"},
        {"memory_key": "other_branch", "tags": ["scope:branch", "branch:main"], "session_id": "-"},
    ]
    dropped = serve_line.drop_out_of_line(rows, LINE, op="memory.for_file", surface="for_file")
    assert dropped == 2
    assert _keys(rows) == ["everywhere", "own_session", "lineage_tag", "mine"]


async def test_code_lessons_and_profile_drop_scoped() -> None:
    from server.memory.store import code_plane_reads, profile_sources

    ch = RecordingCH(strict=False)
    linked = [("n", "a", "-", "-", "k1", "11111111-1111-1111-1111-111111111111")]
    await code_plane_reads.served_excerpts("o", ["n"], linked, limit=3, ch=ch)
    assert f"AND NOT {fact_scope.SCOPED_SQL}" in ch.calls[0].sql
    assert f"AND NOT {fact_scope.SCOPED_SQL}" in profile_sources.CURRENT_FACTS


async def test_loom_search_include_scoped(on_line: ServeLine) -> None:
    def hits() -> list[Any]:
        return [
            _hit("everywhere", []),
            _hit("own_session", ["scope:session"], "s-abc"),
            _hit("other_session", ["scope:session"], "s-other"),
            # A document chunk holds no scope: it stays.
            _hit("chunk:doc#1", None, source="chunk"),
        ]

    left_out = hits()
    await serve_line.drop_scoped_search("o", "ns", left_out, include_scoped=False)
    assert _keys(left_out) == ["everywhere", "own_session", "chunk:doc#1"]
    asked = hits()
    await serve_line.drop_scoped_search("o", "ns", asked, include_scoped=True)
    assert _keys(asked) == _keys(hits())


def test_loom_search_passes_include_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler hands the field to the fan-out, which drops after the memory leg."""
    import inspect

    from server.memory.app.loom_search import fanout, handler

    assert "include_scoped=input.include_scoped" in inspect.getsource(handler.handle_search)
    assert inspect.signature(fanout.search_sections).parameters["include_scoped"].default is False


def test_memory_search_keeps_and_labels() -> None:
    """memory.search is an explicit read: every hit stays and a scoped one carries the label
    a printed line shows, on the request's line or off it."""
    hits = [
        _hit("everywhere", []),
        _hit("own_session", ["scope:session"], "s-abc"),
        _hit("other_session", ["scope:session"], "s-other", created_at="2026-12-12T09:00:00"),
        _hit("own_branch", BRANCH_TAGS),
        _hit("mine", ["scope:person", PERSON]),
        _hit("theirs", ["scope:person", "person:ffffffffffffffff"], writer="human:sam"),
        # No head was read: the writer is unknown.
        _hit("unread_head", ["scope:person", "person:ffffffffffffffff"]),
    ]
    serve_line.mark_hits(hits, LINE)
    assert [h.fact_scope_label for h in hits] == [
        "",
        "(this session only)",
        "(applies to: session of 12 Dec)",
        "(branch feat/x only)",
        "(applies to you)",
        "(applies to sam)",
        "(applies to one person)",
    ]
    wire = hits[1].model_dump()
    assert (wire["fact_scope"], wire["fact_scope_label"]) == ("session", "(this session only)")
    # An everywhere hit's wire carries none of the three fields.
    assert not {"fact_scope", "fact_branch", "fact_scope_label"} & set(hits[0].model_dump())


def test_label_is_judged_on_the_tags_the_scope_came_from() -> None:
    """A hit whose leg read no tags takes its scope from the head read, and its label is
    judged on those tags, never on the wire `tags` (empty unless asked for): another
    session's row reads as such."""
    hit = _hit("other_session", None, "s-other", created_at="2026-12-12T09:00:00")
    attach_stage(hit, {"tags": ["scope:session"]})
    serve_line.mark_hits([hit], LINE)
    assert not hit.tags
    assert (hit.fact_scope, hit.fact_scope_label) == (
        "session",
        "(applies to: session of 12 Dec)",
    )


def _selected(row: dict[str, Any]) -> Any:
    """The score listing's answer: `row` with only the columns its statement selects."""

    def answer(sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        head = sql.split("SELECT", 1)[1].split("FROM loom.memory", 1)[0]
        names = {column.rsplit(" AS ", 1)[-1].strip() for column in head.split(",")}
        return [{k: v for k, v in row.items() if k in names}]

    return answer


async def test_list_and_get_label_person_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query
    from server.memory.app.get_output import row_output
    from server.memory.store.rows import MemoryRow

    monkeypatch.setattr(serve_line, "session_owner", lambda: OWNER)

    def row(tags: list[str], actor: str = "human:dana") -> MemoryRow:
        from datetime import datetime

        return MemoryRow(
            org="o",
            namespace="ns",
            agent="a",
            user_id="-",
            session_id="-",
            memory_key="k",
            memory_type="preference",
            value="v",
            confidence=1,
            version=1,
            pinned=False,
            expires_at=None,
            created_at=datetime(2026, 12, 1),
            memory_id="11111111-1111-1111-1111-111111111111",
            tags=tags,
            actor=actor,
        )

    def got(r: MemoryRow) -> dict[str, Any]:
        out = row_output(r, sha="a" * 64, canonical_key=None, duplicate_of="", superseded_by="")
        return out.model_dump()

    async def no_refs(*_: Any) -> dict[str, Any]:
        return {}

    async def listed(r: MemoryRow) -> dict[str, Any]:
        """The entry `sort_by: "score"` serves for the row, read through its statement."""
        stored = {**r.__dict__, "value": '"v"'}
        ch = RecordingCH(strict=False).on("value_preview AS value", _selected(stored))
        monkeypatch.setattr(query, "get_client", lambda: ch)
        monkeypatch.setattr(query, "_instruction_refs", no_refs)
        out = await query._list_by_score(
            MemoryListInput(org="o", namespace="ns", agent="*", sort_by="score"),
            None,
            {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
            {"ref_states": None, "id_prefix": ""},
        )
        return out.entries[0].model_dump()

    async def read_got(r: MemoryRow) -> dict[str, Any]:
        return got(r)

    mine, theirs = ["scope:person", PERSON], ["scope:person", "person:ffffffffffffffff"]
    for read in (read_got, listed):
        assert (await read(row(mine)))["fact_scope_label"] == "(applies to you)"
        assert (await read(row(theirs, "human:sam")))["fact_scope_label"] == "(applies to sam)"
        session = await read(row(["scope:session"]))
        assert session["fact_scope"] == "session" and "fact_scope_label" not in session
        assert not {"fact_scope", "fact_branch", "fact_scope_label"} & set(await read(row([])))


def test_unknown_tags_drop_with_partial() -> None:
    """A memory hit whose tags were not read is never served on an automatic surface, even
    with the [] wire `tags` a failed `include_tags` read leaves."""
    hits = [_hit("unread", None), _hit("everywhere", [])]
    hits[0].tags = []
    with degradations.unit():
        dropped = serve_line.drop_out_of_line(hits, LINE, op="context.pack", surface="context_pack")
        assert degradations.current() == [
            "context.pack: fact_scope_unverified (1 hit(s) without tags)"
        ]
    assert dropped == 1 and _keys(hits) == ["everywhere"]


@pytest.fixture
def list_reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    from server.memory.app.query import reset_list_counts_cache

    reset_list_counts_cache()
    seen: dict[str, list[dict[str, Any]]] = {"list": [], "count": []}

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        return 4200

    async def list_by_namespace(identity: Any, **kw: Any) -> list[Any]:
        seen["list"].append(kw)
        return []

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        seen["count"].append(kw)
        return 0

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    return seen


async def test_applies_reaches_list_and_count(list_reads: dict[str, list[dict[str, Any]]]) -> None:
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list, _memory_id_filter

    await _handle_memory_list(MemoryListInput(org="o", namespace="ns", agent="*", applies="branch"))
    assert [c["applies"] for c in list_reads["list"]] == ["branch"]
    assert [c["applies"] for c in list_reads["count"]] == ["branch", "branch"], "total and today"

    # The store's list and count both take the filter as the handler hands it over.
    ids = await _memory_id_filter(
        MemoryListInput(org="o", namespace="ns", agent="*", applies="branch")
    )
    assert ids is not None
    ch = RecordingCH(strict=False)
    ident = memory_repo.Identity(org="o", namespace="ns", agent="*")
    await memory_repo.reads.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **ids)
    await memory_repo.reads.count_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **ids)
    assert len(ch.calls) == 2
    for call in ch.calls:
        assert fact_scope.applies_sql("branch") in call.sql


async def test_applies_in_count_key(list_reads: dict[str, list[dict[str, Any]]]) -> None:
    """A count remembered for one scope filter is not served for another."""
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app.query import _handle_memory_list

    for applies in ("", "session", "session", "person"):
        await _handle_memory_list(
            MemoryListInput(org="o", namespace="ns", agent="*", applies=applies)  # type: ignore[arg-type]
        )
    # Total and today once per distinct filter: the repeat is remembered.
    assert [c["applies"] for c in list_reads["count"]] == [
        "",
        "",
        "session",
        "session",
        "person",
        "person",
    ]


def test_applies_sql_by_precedence() -> None:
    assert fact_scope.applies_sql("person") == (
        "(has(tags, 'scope:person') AND NOT hasAny(tags, ['scope:session', 'scope:branch']))"
    )


def test_no_line_serves_no_session_or_branch_row() -> None:
    rows = [
        {"memory_key": "session", "tags": ["scope:session"], "session_id": ""},
        {"memory_key": "branch", "tags": BRANCH_TAGS, "session_id": ""},
        {"memory_key": "everywhere", "tags": [], "session_id": ""},
    ]
    serve_line.drop_out_of_line(rows, ServeLine(), op="memory.for_file", surface="for_file")
    assert _keys(rows) == ["everywhere"]
