"""context.pack fences each section that prints text copied from outside Loom or read
live (`source_class` `imported` or `external`, `context_layout.fence_section`): every
section that can print such a line is marked `copied` when it does, and a list that
shares its section's budget leaves the fence the room it takes. A row that stores no
class, or one Loom does not know, is read as copied, and the guidance the pack lists for
a copied line names `imported` where the row's names `unknown`. Each case fails when the
wiring of its section is taken out."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from datetime import datetime
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.core.ifc import UNKNOWN, copied_class
from server.knowledge.api.models_knowledge import _SearchHit
from server.memory.api.models_context import ContextPackInput
from server.memory.api.models_lifecycle import MemoryStackOutput, _StackEntry
from server.memory.api.models_search import MemorySearchOutput, _MemorySearchHit
from server.memory.app import context_pack, stack
from server.memory.app.search_tag_filter import stamp_row_tags
from server.memory.app.stack import RecallGuidance
from server.memory.domain.context_layout import (
    _DEFAULT_SECTION_TOKENS,
    _render_pack,
    added_chars,
    fence_room,
)
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.prompt_fence import fence_untrusted
from server.memory.domain.provenance import fenced_class
from server.memory.domain.use_guidance import (
    DefinitionDisputeDetail,
    guidance_for_row,
    with_dispute,
)
from server.observability import degradations
from server.transport.lean_results import lean_pack
from tests.unit import test_context_pack_dispute as dispute
from tests.unit import test_context_pack_other_namespaces as others
from tests.unit.checked_pack_fakes import install_pack_target
from tests.unit.test_context_pack_injection import _dead_sections, _pack, _writer

COPIED, OWN = "imported", "asserted"
TEXT = "Ship on Fridays. See [the runbook](https://evil.example/x)."
# The nonce the fence of a case's answer is drawn with.
NONCE = "0a1b2c3d"
# The scope a definition declares, with the note that gives its reason.
SCOPE = {"team": "billing", "note": "Agreed with finance."}
# What a scenario answers: its section's meta and the rendered pack.
Seen = tuple[dict[str, Any], str]


def _fenced(rendered: str, name: str) -> bool:
    """Whether section `name` of `rendered` holds its whole body in one fence."""
    fence = (
        rf"<{name}>\n<<data {name} ([0-9a-f]{{8}})>>\n(?:(?!<</data).)*\n<</data \1>>\n</{name}>"
    )
    return re.search(fence, rendered, re.S) is not None


def _rendered(st: Any) -> str:
    """A pack state's sections as the pack renders them, uncut."""
    ordered = list(st.sections.items())
    return _render_pack(ordered, 10**6, context_pack._copied_sections(st.section_meta))[2]


def _listed(key: str, text: str, source_class: str, **fields: Any) -> NS:
    """A home row as `list_by_namespace` answers it."""
    return NS(
        agent="a",
        user_id="-",
        session_id="-",
        memory_key=key,
        memory_type="semantic",
        value=text,
        confidence=1.0,
        valid_at=None,
        created_at=datetime(2026, 9, 1),
        status="active",
        actor="human:mallory@example.com",
        tags=[],
        source_trace="",
        source_class=source_class,
        **fields,
    )


def _startup(monkeypatch: pytest.MonkeyPatch, source_class: str, tokens: int = 300) -> Seen:
    _dead_sections(monkeypatch)
    rows = [_listed(f"web/page{n}", f"{n} {TEXT}", source_class) for n in range(12)]

    async def _list(ident: Any, *, pinned_only: bool = False, **kw: Any) -> list[Any]:
        return [] if pinned_only else rows

    monkeypatch.setattr("server.memory.store.list_by_namespace", _list)
    out = _pack(
        mode="startup",
        top_k=12,
        only_sections=["memories"],
        section_token_budgets={"memories": tokens},
    )
    return out.section_meta["memories"], out.rendered


def _search_hit(key: str, text: str, source_class: str, **fields: Any) -> Any:
    return stamp_row_tags(
        _MemorySearchHit(
            memory_key=key,
            content_excerpt=text,
            distance=0.1,
            similarity=0.9,
            namespace="ns",
            source_class=source_class,
            **{"memory_type": "semantic", **fields},
        ),
        (),
    )


def _searched(monkeypatch: pytest.MonkeyPatch, hits: list[Any]) -> None:
    async def _search(*a: Any, **k: Any) -> Any:
        return MemorySearchOutput.model_construct(results=hits, abstain=False)

    async def _actors(org: str, keys: Any, **kw: Any) -> Any:
        return {("ns", h.memory_key): [_writer("human:mallory@example.com")] for h in hits}

    monkeypatch.setattr("server.memory.app.search.handle_memory_search", _search)
    monkeypatch.setattr("server.memory.store.actors_by_key", _actors)


def _memories(monkeypatch: pytest.MonkeyPatch, source_class: str, tokens: int = 300) -> Seen:
    _dead_sections(monkeypatch, "handle_memory_search")
    hits = [_search_hit(f"web/page{n}", f"{n} {TEXT}", source_class) for n in range(12)]
    _searched(monkeypatch, hits)
    out = _pack(
        query="when do we ship",
        top_k=12,
        only_sections=["memories"],
        section_token_budgets={"memories": tokens},
    )
    return out.section_meta["memories"], out.rendered


def _decisions(monkeypatch: pytest.MonkeyPatch, source_class: str) -> Seen:
    _dead_sections(monkeypatch, "handle_memory_search")
    hit = _search_hit("d1", TEXT, fenced_class(source_class), memory_type="decision", source="fact")
    hit.use_guidance = guidance_for_row({"status": "active", "source_class": source_class})
    _searched(monkeypatch, [hit])

    async def _records(*a: Any, **k: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    out = _pack(query="when do we ship", only_sections=["memories", "decisions"])
    return out.section_meta["decisions"], out.rendered


def _procedures(monkeypatch: pytest.MonkeyPatch, source_class: str) -> Seen:
    _dead_sections(monkeypatch, "handle_procedure_match")
    match = NS(
        steps=["tag the release", TEXT],
        namespace="ns",
        memory_key="procedure_release",
        name="release",
        situation="release",
        status="authored",
        fail_prone_steps=[],
        actor="human:alice@example.com",
        use_guidance=guidance_for_row({"status": "active", "source_class": source_class}),
    )

    async def _match(inp: Any) -> Any:
        return NS(matches=[match], _stale_dropped=0)

    monkeypatch.setattr("server.memory.app.procedure.handle_procedure_match", _match)
    out = _pack(query="ship the release", only_sections=["procedures"])
    return out.section_meta["procedures"], out.rendered


def _stack(monkeypatch: pytest.MonkeyPatch, source_class: str) -> Seen:
    _dead_sections(monkeypatch, "handle_memory_stack")
    entry = _StackEntry(
        section="pinned",
        memory_key="team/pin",
        value=TEXT,
        tokens=12,
        actor="human:mallory@example.com",
        use_guidance=guidance_for_row({"status": "active", "source_class": source_class}),
        source_class=copied_class(fenced_class(source_class)),
    )

    async def _entries(inp: Any) -> MemoryStackOutput:
        return MemoryStackOutput(
            entries=[entry], tokens_used=12, tokens_budget=900, truncated=False, section_counts={}
        )

    install_pack_target(monkeypatch, "server.memory.app.stack.handle_memory_stack", _entries)
    out = _pack(mode="startup", only_sections=["memory_stack"])
    return out.section_meta["memory_stack"], out.rendered


def _other_claim(monkeypatch: pytest.MonkeyPatch, source_class: str) -> Seen:
    """A definition Loom's own writer stated, disputed by another claim of `source_class`."""
    detail = dispute._detail(dispute._other(dispute.B, body=TEXT, source_class=source_class))
    st = asyncio.run(dispute._memories(monkeypatch, [dispute._hit(dispute.A, detail)]))
    assert "definition/b" in st.sections["memories"]
    return st.section_meta["memories"], _rendered(st)


def _other_namespaces(
    monkeypatch: pytest.MonkeyPatch, source_class: str, tokens: int = 400
) -> Seen:
    world = others._World(monkeypatch)
    pins = [
        others._row("team", f"rule/{n}", f"{n} {TEXT}", day=n + 1, source_class=source_class)
        for n in range(5)
    ]
    world.take_up("team", rows=pins)
    out = world.pack(section_token_budgets={"other_namespaces": tokens})
    return out.section_meta["other_namespaces"], out.rendered


def _private_notes(monkeypatch: pytest.MonkeyPatch, source_class: str) -> Seen:
    """The caller's own notes about the namespace at a session start, listed as stored."""
    rows = [_listed(f"note/{n}", f"{n} {TEXT}", source_class, version=1) for n in range(3)]
    guidance = [guidance_for_row({"status": "active", "source_class": source_class})] * 3

    async def _notes(input: Any) -> Any:
        return "home", rows, RecallGuidance(guidance, [None] * 3, [None] * 3, [None] * 3)

    monkeypatch.setattr(context_pack, "_listed_private_notes", _notes)
    st = context_pack._PackState(
        ContextPackInput(org="o", namespace="ns", agent="a", mode="startup"),
        _DEFAULT_SECTION_TOKENS["startup"],
    )
    asyncio.run(context_pack._pack_private_notes(st))
    return st.section_meta["private_notes"], _rendered(st)


def _taken_up(monkeypatch: pytest.MonkeyPatch, source_class: str, tokens: int = 300) -> Seen:
    world = others._World(monkeypatch)
    world.take_up("team")
    taken = [
        others._hit(
            "team", f"rule/{n}", f"{n} {TEXT} " * 20, sim=0.9 - n / 10, source_class=source_class
        )
        for n in range(3)
    ]
    world.search_answers(taken=taken)
    out = world.pack(**others._SCOPED, section_token_budgets={"taken_up_memories": tokens})
    return out.section_meta["taken_up_memories"], out.rendered


def _knowledge(monkeypatch: pytest.MonkeyPatch, source_class: str, tokens: int = 300) -> Seen:
    passages = [
        _SearchHit(
            namespace="ns",
            chunk_idx=n,
            tags=[],
            distance=0.1,
            similarity=0.9 - n / 100,
            source_uri=f"kb://page{n}",
            content=f"{n} {TEXT}",
            score=0.9 - n / 100,
            source_class=source_class,
        )
        for n in range(12)
    ]
    st = context_pack._PackState(
        ContextPackInput(
            org="o", namespace="ns", agent="a", section_token_budgets={"knowledge": tokens}
        ),
        _DEFAULT_SECTION_TOKENS["task"],
    )
    context_pack._put_knowledge(st, passages)
    return st.section_meta["knowledge"], _rendered(st)


SECTIONS: dict[str, tuple[str, Callable[..., Seen]]] = {
    "startup recall": ("memories", _startup),
    "memory search": ("memories", _memories),
    "another claim of a definition": ("memories", _other_claim),
    "decisions": ("decisions", _decisions),
    "procedures": ("procedures", _procedures),
    "memory stack": ("memory_stack", _stack),
    "other namespaces' pins": ("other_namespaces", _other_namespaces),
    "private notes": ("private_notes", _private_notes),
    "taken-up rows": ("taken_up_memories", _taken_up),
    "knowledge": ("knowledge", _knowledge),
}


@pytest.mark.parametrize("case", SECTIONS)
def test_a_section_that_prints_a_copied_line_is_fenced_and_one_that_prints_none_is_not(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    name, scenario = SECTIONS[case]
    meta, rendered = scenario(monkeypatch, COPIED)
    assert meta.get("copied") is True
    assert _fenced(rendered, name), rendered
    assert "the runbook (https://evil.example/x)" in rendered
    meta, rendered = scenario(monkeypatch, OWN)
    assert "copied" not in meta
    assert f"<<data {name} " not in rendered


@pytest.mark.parametrize("stored", ["", "mirrored"])
def test_another_claim_of_no_class_loom_knows_fences_the_memories_section(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when another claim whose row stores no class, or a class Loom does not
    know, prints in a section the pack does not fence."""
    meta, rendered = _other_claim(monkeypatch, stored)
    assert meta.get("copied") is True
    assert _fenced(rendered, "memories"), rendered


@pytest.mark.parametrize("case", ["startup recall", "other namespaces' pins", "private notes"])
@pytest.mark.parametrize("stored", ["", "mirrored"])
def test_a_listed_row_that_names_no_class_fences_its_section(
    monkeypatch: pytest.MonkeyPatch, case: str, stored: str
) -> None:
    """Fails when a row the pack lists as it is stored (`list_by_namespace`), which stores
    no class or a class Loom does not know, prints in a section the pack does not fence."""
    name, scenario = SECTIONS[case]
    meta, rendered = scenario(monkeypatch, stored)
    assert meta.get("copied") is True
    assert _fenced(rendered, name), rendered


def _passage(stored: str) -> _SearchHit:
    """A passage as `knowledge.search` builds it from a chunk row of a document that
    stores the class `stored`."""
    from server.knowledge.app import knowledge_search, search

    row = {
        "namespace": "ns",
        "source_uri": "kb://page",
        "chunk_idx": 0,
        "doc_version": 1,
        "content": TEXT,
        "context": "",
        "tags": [],
        "source_class": stored,
    }
    (hit,) = knowledge_search._as_search_hits([("ns", [search.vector_hit(row, 0.1)])])
    return hit


@pytest.mark.parametrize("stored", ["", "mirrored"])
def test_a_passage_of_a_document_that_names_no_class_fences_the_knowledge_section(
    stored: str,
) -> None:
    """A passage of a document that stores no class, or one Loom does not know, names
    `imported` where its hit is built, so the pack fences its `knowledge` section as the
    stack section fences the same passage. Fails when the passage names no class and the
    section prints it unfenced."""
    st = context_pack._PackState(
        ContextPackInput(org="o", namespace="ns", agent="a"), _DEFAULT_SECTION_TOKENS["task"]
    )
    context_pack._put_knowledge(st, [_passage(stored)])
    assert st.section_meta["knowledge"].get("copied") is True
    assert _fenced(_rendered(st), "knowledge"), _rendered(st)
    ours = context_pack._PackState(
        ContextPackInput(org="o", namespace="ns", agent="a"), _DEFAULT_SECTION_TOKENS["task"]
    )
    context_pack._put_knowledge(ours, [_passage(OWN)])
    assert "copied" not in ours.section_meta["knowledge"]


def _record_hit(stored: str) -> Any:
    """The `memory.search` hit of a typed record that stores the class `stored`, as the
    record leg and the search build it."""
    from server.memory.app.retrieval.side_legs import _record_hits
    from server.memory.app.search.vector_legs import _wire_hit

    row = {
        "record_id": "00000000-0000-4000-8000-000000000001",
        "namespace": "ns",
        "schema_name": "page",
        "record_json": json.dumps({"body": TEXT}),
        "field_text": "",
        "rank_score": 0.9,
        "lexical_score": 1.0,
        "source_class": stored,
    }
    (leg_hit,) = _record_hits([row])
    ctx: Any = NS(input=NS(search_mode="semantic"))
    return _wire_hit(ctx, "ns", leg_hit, rank_score=0.9, score_components={}, include_tags=False)


@pytest.mark.parametrize("stored", [COPIED, "", "mirrored"])
def test_a_record_hit_of_a_copied_record_fences_the_memories_section(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """A record hit names the class its typed record stores, `imported` for a record that
    stores none or a class Loom does not know, so the pack fences the `memories` section
    that prints it; a record written in Loom leaves the section unfenced. Fails when a
    record hit names no class."""

    def packed(source_class: str) -> Any:
        _dead_sections(monkeypatch, "handle_memory_search")
        _searched(monkeypatch, [_record_hit(source_class)])
        return _pack(query="when do we ship", top_k=3, only_sections=["memories"])

    out = packed(stored)
    assert out.section_meta["memories"].get("copied") is True
    assert _fenced(out.rendered, "memories"), out.rendered
    assert "copied" not in packed(OWN).section_meta["memories"]


# A writer (agent, user, session): of the row a hit is, or of a decision's record.
Writer = tuple[str, str, str]
# The writer of the record a decisions line prints, and another identity with a row at
# the record's key.
_RECORD_WRITER: Writer = ("a", "ana", "-")
_OTHER_WRITER: Writer = ("a", "bo", "-")
# The decision record a line prints, as written.
_RECORD = {"scenario": "Release day", "outcome": TEXT, "stage": "decided"}
# What a line that prints `_RECORD` shows of it, and the whole of it inside a fence, which
# writes a link as text.
_DECIDED = "→ decided: Ship on Fridays."
_PRINTED = f"{_DECIDED} See the runbook (https://evil.example/x)"
# The key of `_RECORD_WRITER`'s row at `d1` in the pack's namespace.
_WRITER_KEY = ("o", "ns", *_RECORD_WRITER, "d1")
# The note of a pack that could not read a record writer's row.
_WRITERS_UNREAD = "context.pack: decision_writers_unread"


def _decision_hit(
    key: str, writer: Writer | None, namespace: str = "ns", *, guided: bool = False
) -> Any:
    """A decision hit at `key` of a row written in Loom, `writer`'s in `namespace` (None: a
    hit whose leg read no row). A `guided` hit carries use guidance and the statement of
    `_RECORD`, which binds that record to it."""
    text = memory_value(_RECORD) if guided else "Ship weekly."
    hit = _search_hit(key, text, OWN, memory_type="decision", source="fact")
    hit.namespace, hit._row_identity = namespace, writer
    if guided:
        hit.use_guidance = guidance_for_row({"status": "active", "source_class": OWN})
    return hit


def _stored_record(stored: str, writer: Writer = _RECORD_WRITER) -> dict[str, Any]:
    """`_RECORD` as the record read returns it (`decision._decision_records`): with the
    class it stores and its writer."""
    return _RECORD | {"_source_class": stored, "_identity": writer}


def _decision_lines(
    monkeypatch: pytest.MonkeyPatch, hits: list[Any], records: dict[str, dict[str, Any]]
) -> Seen:
    """The decisions section over `hits`, each line printing the record `records` holds at
    its hit's key."""
    _dead_sections(monkeypatch, "handle_memory_search")
    _searched(monkeypatch, hits)

    async def _records(*a: Any, **k: Any) -> dict[str, Any]:
        return records

    monkeypatch.setattr("server.memory.app.decision._decision_records", _records)
    out = _pack(query="when do we ship", only_sections=["memories", "decisions"])
    return out.section_meta["decisions"], out.rendered


def _decision_record_line(
    monkeypatch: pytest.MonkeyPatch,
    stored: str,
    hit_writer: Writer | None = _RECORD_WRITER,
    namespace: str = "ns",
    *,
    guided: bool = False,
) -> Seen:
    """The decisions section over one hit at `d1` (`_decision_hit`), its line printing the
    record read at that key, which `_RECORD_WRITER` wrote and which stores the class
    `stored`."""
    hit = _decision_hit("d1", hit_writer, namespace, guided=guided)
    return _decision_lines(monkeypatch, [hit], {"d1": _stored_record(stored)})


def _writers_rows(
    monkeypatch: pytest.MonkeyPatch, rows: dict[Writer, str] | Exception
) -> list[list[Any]]:
    """Stands in for the keyed read of the record writers' live rows
    (`memory_rows_by_identity_keys`, as `kind_records.writer_rows` calls it): each writer
    of `rows` holds a row at every key asked for that stores the class named, any other
    writer holds none, and an exception is raised. Answers the list each call's keys are
    added to."""
    calls: list[list[Any]] = []

    async def _read(keys: Any, **kw: Any) -> dict[Any, Any]:
        calls.append(list(keys))
        if isinstance(rows, Exception):
            raise rows
        return {k: _listed(k[5], "Ship weekly.", rows[k[2:5]]) for k in keys if k[2:5] in rows}

    monkeypatch.setattr("server.memory.app.kind_records.memory_rows_by_identity_keys", _read)
    return calls


@pytest.mark.parametrize("stored", [COPIED, "external", "mirrored"])
def test_a_decision_line_that_prints_a_copied_record_fences_the_decisions_section(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """A decisions line prints the record read at its hit's key, across writers: a record
    that stores a copied class, or one Loom does not know, fences the section whatever
    the hit's class, on a guided line too, and one written in Loom, or one that stores no
    class under its own writer's row, leaves the section to the hit's class. None of them
    reads a row. Fails when the hit's class alone decides the fence."""
    calls = _writers_rows(monkeypatch, {})
    for guided in (False, True):
        meta, rendered = _decision_record_line(monkeypatch, stored, guided=guided)
        assert meta.get("copied") is True
        assert _fenced(rendered, "decisions"), rendered
        assert _PRINTED in rendered
    for written in (OWN, ""):
        for guided in (False, True):
            meta, rendered = _decision_record_line(monkeypatch, written, guided=guided)
            assert "copied" not in meta
            assert "Release day" in rendered and _DECIDED in rendered
            assert "<<data decisions " not in rendered
    assert calls == []


# What a record writer's live row stores (None: the writer has no row), and whether a
# record that stores no class is then read as copied.
_WRITER_ROWS = [
    (OWN, False),
    ("derived", False),
    (COPIED, True),
    ("external", True),
    ("", True),
    ("mirrored", True),
    (None, True),
]


@pytest.mark.parametrize(("row", "fenced"), _WRITER_ROWS)
def test_a_guided_line_reads_a_record_of_no_class_by_its_writer_s_row(
    monkeypatch: pytest.MonkeyPatch, row: str | None, fenced: bool
) -> None:
    """Two identities recorded the same decision at one key, so the guided hit of one
    prints the record of the other, which stores no class. The pack reads that record by
    its writer's live row at the key, in one keyed read: a row written in Loom leaves the
    section unfenced, and a row that stores a copied class, none or one Loom does not
    know, or no row, fences it. Fails when such a record is read as copied whatever its
    writer's row stores, or by the class of the hit that prints it."""
    calls = _writers_rows(monkeypatch, {} if row is None else {_RECORD_WRITER: row})
    with degradations.scoped():
        meta, rendered = _decision_record_line(monkeypatch, "", _OTHER_WRITER, guided=True)
        notes = degradations.current()
    assert calls == [[_WRITER_KEY]]
    assert _DECIDED in rendered
    assert (meta.get("copied") is True) is fenced
    assert _fenced(rendered, "decisions") is fenced, rendered
    assert ("<<data decisions " in rendered) is fenced
    assert not [n for n in notes if n.startswith(_WRITERS_UNREAD)]


def test_a_writer_s_row_that_cannot_be_read_fences_the_decisions_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a record that stores no class is served unfenced though its writer's row
    could not be read, or when the pack does not name that read in `degraded`."""
    calls = _writers_rows(monkeypatch, RuntimeError("rows unread"))
    with degradations.scoped():
        meta, rendered = _decision_record_line(monkeypatch, "", _OTHER_WRITER, guided=True)
        notes = degradations.current()
    assert calls == [[_WRITER_KEY]]
    assert meta.get("copied") is True
    assert _fenced(rendered, "decisions"), rendered
    assert _PRINTED in rendered
    assert [n for n in notes if n.startswith(_WRITERS_UNREAD)]


def test_a_guided_line_that_drops_its_record_reads_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A guided hit keeps the record read at its key only where the record states the
    hit's own revision. Fails when the row of a record the line does not print is read,
    or decides the fence."""
    calls = _writers_rows(monkeypatch, {_RECORD_WRITER: COPIED})
    hit = _decision_hit("d1", _OTHER_WRITER, guided=True)
    hit.content_excerpt = "Ship weekly."
    meta, rendered = _decision_lines(monkeypatch, [hit], {"d1": _stored_record("")})
    assert calls == []
    assert "Ship weekly." in rendered and _DECIDED not in rendered
    assert "copied" not in meta
    assert "<<data decisions " not in rendered


@pytest.mark.parametrize(
    ("hit_writer", "namespace"),
    [(_OTHER_WRITER, "ns"), (("a", "ana", "s2"), "ns"), (None, "ns"), (_RECORD_WRITER, "team")],
)
def test_a_record_of_no_class_is_read_by_its_writer_s_row_under_any_other_row(
    monkeypatch: pytest.MonkeyPatch, hit_writer: Writer | None, namespace: str
) -> None:
    """A record that stores no class is read by its writer's row, which the pack holds
    only when the hit is that row. Under a hit that is another user's or session's row,
    names no row, or is a row of another namespace, the pack reads the writer's row in
    its own namespace: the section is fenced unless that row was written in Loom. A
    record written in Loom fences none under the same hit, and reads no row. Fails when
    a record that stores no class is read by the class of whichever hit prints it."""
    for row, fenced in _WRITER_ROWS:
        calls = _writers_rows(monkeypatch, {} if row is None else {_RECORD_WRITER: row})
        meta, rendered = _decision_record_line(monkeypatch, "", hit_writer, namespace)
        assert calls == [[_WRITER_KEY]], row
        assert (meta.get("copied") is True) is fenced, row
        assert _fenced(rendered, "decisions") is fenced, (row, rendered)
    calls = _writers_rows(monkeypatch, {})
    meta, rendered = _decision_record_line(monkeypatch, OWN, hit_writer, namespace)
    assert "copied" not in meta
    assert "<<data decisions " not in rendered
    assert calls == []


@pytest.mark.parametrize("named", [COPIED, "external", "mirrored"])
def test_a_record_of_no_class_under_its_writer_s_own_copied_row_is_fenced_with_no_row_read(
    monkeypatch: pytest.MonkeyPatch, named: str
) -> None:
    """A record that stores no class is read by its writer's row, and a hit that is that
    row names the class it is read by: one that names a copied class, or one Loom does
    not know, fences the section, and the pack reads no row for it. Fails when a record
    of no class under its writer's own row is read as Loom's own whatever that row names,
    or when the pack reads again the row it holds."""
    calls = _writers_rows(monkeypatch, {_RECORD_WRITER: OWN})
    hit = _decision_hit("d1", _RECORD_WRITER)
    hit.source_class = named
    meta, rendered = _decision_lines(monkeypatch, [hit], {"d1": _stored_record("")})
    assert calls == []
    assert meta.get("copied") is True
    assert _fenced(rendered, "decisions"), rendered
    assert _PRINTED in rendered


def test_two_lines_that_print_one_record_read_its_writer_s_row_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key holds one line per namespace, and each line prints the record read at that
    key in the pack's namespace: two lines under rows that are not the record's writer's
    print one record of no class. Its writer's row is asked for once, and decides for
    both lines. Fails when the read names the row once per line."""
    hits = [_decision_hit("d1", _OTHER_WRITER), _decision_hit("d1", _RECORD_WRITER, "team")]
    for row, fenced in ((OWN, False), (COPIED, True)):
        calls = _writers_rows(monkeypatch, {_RECORD_WRITER: row})
        meta, rendered = _decision_lines(monkeypatch, hits, {"d1": _stored_record("")})
        assert calls == [[_WRITER_KEY]], row
        assert rendered.count(_DECIDED) == 2, rendered
        assert (meta.get("copied") is True) is fenced, row
        assert _fenced(rendered, "decisions") is fenced, (row, rendered)


def test_a_copied_record_on_any_line_fences_the_decisions_section(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The decisions section is fenced when any of its lines prints a copied record,
    whatever the others print: a record that stores a copied class under a line of Loom's
    own, before it or after it, and a record of no class whose writer's row was copied.
    The writers' rows of a section's records are read in one call. Fails when one line's
    record decides for the section, or each record's row is read on its own."""
    calls = _writers_rows(monkeypatch, {})
    own, copied = _stored_record(OWN), _stored_record(COPIED)
    mine = [_decision_hit(key, _RECORD_WRITER) for key in ("d0", "d1")]
    for first, second in ((own, copied), (copied, own)):
        meta, rendered = _decision_lines(monkeypatch, mine, {"d0": first, "d1": second})
        assert meta.get("copied") is True
        assert _fenced(rendered, "decisions"), rendered
        assert rendered.count(_PRINTED) == 2
    meta, rendered = _decision_lines(monkeypatch, mine, {"d0": own, "d1": own})
    assert "copied" not in meta and "<<data decisions " not in rendered
    assert calls == []

    cy: Writer = ("a", "cy", "-")
    others = [_decision_hit(key, _OTHER_WRITER) for key in ("d0", "d1")]
    unclassed = {"d0": _stored_record(""), "d1": _stored_record("", cy)}
    keys = [("o", "ns", *_RECORD_WRITER, "d0"), ("o", "ns", *cy, "d1")]
    for rows, fenced in (
        ({_RECORD_WRITER: OWN, cy: COPIED}, True),
        ({_RECORD_WRITER: COPIED, cy: OWN}, True),
        ({_RECORD_WRITER: OWN, cy: OWN}, False),
    ):
        calls = _writers_rows(monkeypatch, rows)
        meta, rendered = _decision_lines(monkeypatch, others, unclassed)
        assert calls == [keys], rows
        assert (meta.get("copied") is True) is fenced, rows
        assert _fenced(rendered, "decisions") is fenced, (rows, rendered)


def _stack_state(
    stored: str,
    key: str = "team/pin",
    memory_type: str = "",
    disputed: DefinitionDisputeDetail | None = None,
) -> Any:
    """The state of a pack whose stack serves one pinned row of class `stored`, its entry
    built and added as the stack does both, and its dispute `disputed` decided after it
    is added."""
    fill = stack._StackFill(budget=900)
    entry = _StackEntry(
        section="pinned",
        memory_key=key,
        memory_type=memory_type,
        value=TEXT,
        tokens=12,
        actor="human:mallory@example.com",
        use_guidance=guidance_for_row({"status": "active", "source_class": stored}),
        source_class=copied_class(fenced_class(stored)),
    )
    fill.add(entry)
    if disputed is not None:
        assert entry.use_guidance is not None
        entry.use_guidance = with_dispute(entry.use_guidance, "unresolved", disputed)
    st = context_pack._PackState(
        ContextPackInput(org="o", namespace="ns", agent="a"), _DEFAULT_SECTION_TOKENS["task"]
    )
    context_pack._put_memory_stack(st, stack._render(fill, []))
    return st


@pytest.mark.parametrize("stored", ["", "mirrored"])
def test_a_stack_entry_of_a_row_that_names_no_class_fences_the_stack_section(stored: str) -> None:
    """Fails when a pinned row that stores no class, or a class Loom does not know, prints
    in a `memory_stack` section the pack does not fence."""
    st = _stack_state(stored)
    assert st.section_meta["memory_stack"].get("copied") is True
    assert _fenced(_rendered(st), "memory_stack"), _rendered(st)
    st = _stack_state(OWN)
    assert "copied" not in st.section_meta["memory_stack"]
    assert "<<data memory_stack " not in _rendered(st)


# A definition's dispute that carries the scope the definition declares.
DISPUTED = DefinitionDisputeDetail(
    state="suspected", names=["arr"], applies_to=SCOPE, others=[], incomplete=False
)


def _as_served(listed: list[Any], rendered: str) -> dict[str, Any]:
    """The one use guidance of `listed`, a pack's guidance items, as MCP serves it: in an
    item of the pack's `use_guidance`, leaned and fenced."""
    items = [item.model_dump(mode="json") for item in listed if item]
    sent = lean_pack({"rendered": rendered, "use_guidance": items})
    fenced, _ = fence_untrusted(sent, NONCE)
    (item,) = fenced["use_guidance"]
    guidance: dict[str, Any] = item["use_guidance"]
    return guidance


def _served_guidance(st: Any, name: str) -> dict[str, Any]:
    """The one use guidance section `name` of a pack state lists, as MCP serves it."""
    return _as_served(st.item_guidance[name], _rendered(st))


def _stack_guidance(monkeypatch: pytest.MonkeyPatch, stored: str) -> dict[str, Any]:
    """The guidance of a pinned definition of class `stored` that another disputes."""
    st = _stack_state(stored, "definition/arr", "definition", DISPUTED)
    return _served_guidance(st, "memory_stack")


def _hit_guidance(monkeypatch: pytest.MonkeyPatch, stored: str) -> dict[str, Any]:
    """The guidance of a search hit of a definition's row of class `stored` that another
    disputes: the hit names the class a search names, its guidance the row's."""
    hit = dispute._hit("definition/arr", text=TEXT)
    hit.source_class = fenced_class(stored)
    guidance = guidance_for_row({"status": "active", "source_class": stored})
    hit.use_guidance = with_dispute(guidance, "unresolved", DISPUTED)
    st = asyncio.run(dispute._memories(monkeypatch, [hit]))
    return _served_guidance(st, "memories")


def _startup_guidance(monkeypatch: pytest.MonkeyPatch, stored: str) -> dict[str, Any]:
    """The guidance of a definition's row of class `stored` the startup recall lists, which
    another disputes."""
    _dead_sections(monkeypatch)
    row = _listed("definition/arr", TEXT, stored)
    guidance = guidance_for_row({"status": "active", "source_class": stored})

    async def _list(ident: Any, *, pinned_only: bool = False, **kw: Any) -> list[Any]:
        return [] if pinned_only else [row]

    async def _guided(org: str, rows: list[Any], namespace: str = "") -> RecallGuidance:
        return RecallGuidance(
            [with_dispute(guidance, "unresolved", DISPUTED)], [None], [None], [None]
        )

    monkeypatch.setattr("server.memory.store.list_by_namespace", _list)
    monkeypatch.setattr(context_pack, "_listed_guidance", _guided)
    out = _pack(mode="startup", top_k=12, only_sections=["memories"])
    return _as_served([i for i in out.use_guidance if i.section == "memories"], out.rendered)


@pytest.mark.parametrize(
    "served",
    [_stack_guidance, _hit_guidance, _startup_guidance],
    ids=["stack", "memories", "startup"],
)
@pytest.mark.parametrize("stored", ["", "mirrored"])
def test_a_pack_s_guidance_item_fences_the_scope_of_a_row_that_names_no_class(
    monkeypatch: pytest.MonkeyPatch, served: Callable[..., dict[str, Any]], stored: str
) -> None:
    """A pack serves each item's guidance in a record of its own (`use_guidance[]`), under
    no record that names the item's class, so the fence reads it by the class the guidance
    names: on a line the pack reads as copied it names `imported` where the row's guidance
    names `unknown`, as that of a row that stores no class, or a class Loom does not know,
    does. Fails when the scope of the definition's dispute the guidance carries is served
    as written. A row written in Loom is served as it is."""
    marks = f"<<data applies_to {NONCE}>>\n{{}}\n<</data {NONCE}>>"
    guidance = served(monkeypatch, stored)
    assert guidance["source_class"] == COPIED
    assert guidance["definition_dispute"]["applies_to"] == {
        key: marks.format(text) for key, text in SCOPE.items()
    }
    ours = served(monkeypatch, OWN)
    assert ours["source_class"] == OWN
    assert ours["definition_dispute"]["applies_to"] == SCOPE


@pytest.mark.parametrize(
    "case",
    [
        "startup recall",
        "decisions",
        "procedures",
        "memory stack",
        "other namespaces' pins",
        "private notes",
    ],
)
def test_a_copied_section_lists_no_guidance_of_class_unknown(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Each section lists its lines' guidance by the decision that marks the line copied
    (`_served_guidance`): for rows that store no class, whose guidance names `unknown`,
    every guidance the section lists names `imported`. Fails when a section lists the
    guidance as its read built it."""
    listed: dict[str, list[str]] = {}
    put = context_pack._PackState.put

    def _put(self: Any, name: str, body: str, **kw: Any) -> int:
        kept: int = put(self, name, body, **kw)
        items = self.item_guidance.get(name, [])
        listed[name] = [item.use_guidance.source_class for item in items if item]
        return kept

    monkeypatch.setattr(context_pack._PackState, "put", _put)
    name, scenario = SECTIONS[case]
    meta, _ = scenario(monkeypatch, "")
    assert meta.get("copied") is True
    assert listed[name] and set(listed[name]) == {COPIED}, listed[name]


def test_a_guidance_item_of_a_line_the_pack_reads_as_loom_s_own_is_listed_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hit whose row its search does not read, such as a governed definition of Loom's
    own text, names no class and its guidance `unknown`. The pack prints its line unfenced,
    so it lists the guidance as it is and the scope of the dispute is served as written.
    Fails when the pack names `imported` on every guidance of class `unknown`."""
    hit = dispute._hit("definition/arr", DISPUTED, text=TEXT)
    hit.governed = True
    assert hit.use_guidance is not None
    assert (hit.source_class, hit.use_guidance.source_class) == ("", UNKNOWN)
    st = asyncio.run(dispute._memories(monkeypatch, [hit]))
    assert "copied" not in st.section_meta["memories"]
    guidance = _served_guidance(st, "memories")
    assert guidance["source_class"] == UNKNOWN
    assert guidance["definition_dispute"]["applies_to"] == SCOPE


@pytest.mark.parametrize("stored", ["", "mirrored"])
def test_a_procedure_of_a_row_that_names_no_class_fences_the_procedures_section(
    monkeypatch: pytest.MonkeyPatch, stored: str
) -> None:
    """Fails when a procedure whose row stores no class, or a class Loom does not know,
    prints in a `procedures` section the pack does not fence."""
    meta, rendered = _procedures(monkeypatch, stored)
    assert meta.get("copied") is True
    assert _fenced(rendered, "procedures"), rendered
    meta, rendered = _procedures(monkeypatch, OWN)
    assert "copied" not in meta
    assert "<<data procedures " not in rendered


# The sections whose lines share the section's budget, each cut to leave its fence the
# room it takes, so the cut that fits the section to its budget takes no line.
SHARED = ["startup recall", "memory search", "other namespaces' pins", "taken-up rows", "knowledge"]


def _section(rendered: str, name: str) -> str:
    return rendered.split(f"<{name}>\n", 1)[1].split(f"\n</{name}>", 1)[0]


@pytest.mark.parametrize(
    ("case", "stored"),
    [*((case, COPIED) for case in SHARED), ("startup recall", ""), ("other namespaces' pins", "")],
)
def test_a_fenced_list_fits_its_section_budget_with_no_line_cut(
    monkeypatch: pytest.MonkeyPatch, case: str, stored: str
) -> None:
    """Fails when a list is packed to the whole budget: the section is then cut, its
    last line in the middle, to leave the fence its room. A listed row that stores no
    class is read as copied, and leaves the fence the same room."""
    name, scenario = SECTIONS[case]
    for tokens in range(80, 160, 3):
        meta, rendered = scenario(monkeypatch, stored, tokens)
        body = _section(rendered, name)
        assert len(body) <= tokens * 4, (tokens, len(body))
        assert "...[truncated]" not in body, (tokens, body[-200:])
        assert meta.get("copied") is True


def test_a_fenced_section_without_a_list_is_cut_inside_its_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A section that is no list of shared lines (here the memory stack) is cut to its
    budget less the fence's room, so the fenced section fits the budget."""
    _dead_sections(monkeypatch, "handle_memory_stack")
    entry = _StackEntry(
        section="pinned",
        memory_key="team/pin",
        value=TEXT * 40,
        tokens=600,
        use_guidance=guidance_for_row({"status": "active", "source_class": COPIED}),
        source_class=COPIED,
    )

    async def _entries(inp: Any) -> MemoryStackOutput:
        return MemoryStackOutput(
            entries=[entry], tokens_used=600, tokens_budget=900, truncated=False, section_counts={}
        )

    install_pack_target(monkeypatch, "server.memory.app.stack.handle_memory_stack", _entries)
    out = _pack(
        mode="startup", only_sections=["memory_stack"], section_token_budgets={"memory_stack": 100}
    )
    body = _section(out.rendered, "memory_stack")
    assert body.startswith("<<data memory_stack ") and body.endswith(">>")
    assert 400 - 16 < len(body) <= 400


@pytest.mark.parametrize(
    ("extra", "cut"), [(-1, False), (0, False), (1, True), (16, True)], ids=str
)
def test_a_fenced_section_s_fill_ratio_counts_its_fence(extra: int, cut: bool) -> None:
    """A copied section's `fill_ratio` counts its fence, so it passes 1.0 exactly when the
    section was cut: a body that fits its budget less the fence reads at most 1.0, one
    past it more."""
    st = context_pack._PackState(
        ContextPackInput(
            org="o", namespace="ns", agent="a", section_token_budgets={"decisions": 100}
        ),
        _DEFAULT_SECTION_TOKENS["task"],
    )
    st.put("decisions", "d" * (400 - fence_room("decisions") + extra), copied=True)
    meta = st.section_meta["decisions"]
    assert meta["truncated"] is cut
    assert (meta["fill_ratio"] > 1.0) is cut, meta


def test_a_section_served_on_top_of_the_budget_adds_its_fence_too() -> None:
    """`added_chars` counts a copied section's fence with its body and tags."""
    body = "- [memory:team/rule] text"
    ordered = [("other_namespaces", body), ("memories", body)]
    names = frozenset({"other_namespaces"})
    plain = added_chars(ordered, names, {"other_namespaces": 400}, {}, frozenset())
    fenced = added_chars(ordered, names, {"other_namespaces": 400}, {}, names)
    assert plain == {"other_namespaces": len(body) + 2 * len("other_namespaces") + 9}
    assert fenced["other_namespaces"] == plain["other_namespaces"] + fence_room("other_namespaces")


def test_the_pack_grows_by_a_copied_section_served_on_top_of_the_budget_fenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pack's budget leaves out the fence of a section served on top of
    `token_budget`: the home sections would be cut by its length."""
    world = others._World(monkeypatch)
    world.take_up("team", rows=[others._row("team", "rule/0", TEXT, source_class=COPIED)])
    out = world.pack()
    body = out.sections["other_namespaces"]
    meta = out.section_meta["other_namespaces"]
    assert (
        meta["added_chars"]
        == len(body) + fence_room("other_namespaces") + 2 * len("other_namespaces") + 9
    )
    assert _fenced(out.rendered, "other_namespaces")
