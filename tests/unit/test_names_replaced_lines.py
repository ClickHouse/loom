"""What each surface that serves several memories prints and sends of a memory that names
something a replaced decision was about: the short form before its text, one legend a reply,
and nothing where no reader is told what it means. Which memories are marked is
`test_names_replaced.py`'s; the marks against live stores are
`tests/integration/test_names_replaced_reads.py`'s."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.memory.api.models_replaced import NamesReplaced
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app import context_pack, names_replaced, private_notes
from server.memory.app.ask.reader_render import reader_block
from server.memory.app.for_file import guided_file_rows, render_block
from server.memory.app.names_replaced import RowRef
from server.memory.app.search.guidance import flag_replaced
from server.memory.domain import replaced_names
from server.memory.domain.evidence_pack import pack_evidence
from server.memory.domain.served_label import REPLACED_PART
from server.transport.mcp_tools import _memory_section_lines
from tests.unit.test_memory_for_file import _row

EXPORT = "Export `REDIS_URL` before the tests."
SAID = "names `REDIS_URL`; a decision about Redis was replaced on 3 March (team/decisions/store)"
AT = datetime(2026, 3, 3, 9, 0, tzinfo=UTC)


def _mark() -> NamesReplaced:
    return NamesReplaced(
        name="REDIS_URL",
        about="Redis",
        change="replaced",
        changed_at=AT,
        namespace="team",
        memory_key="decisions/store",
        memory_id="id-store",
        agent="a",
        user_id="-",
        session_id="-",
        text=SAID,
    )


def _hit(key: str = "setup/tests", *, marked: bool = True, **over: Any) -> _MemorySearchHit:
    fields: dict[str, Any] = {
        "memory_key": key,
        "namespace": "team",
        "memory_type": "semantic",
        "content_excerpt": EXPORT,
        "distance": 0.1,
        "similarity": 0.9,
        "source": "fact",
        "names_replaced": [_mark()] if marked else [],
    }
    hit = _MemorySearchHit(**(fields | over))
    hit._row_identity = ("a", "-", "-")
    return hit


def _dumped(*hits: _MemorySearchHit) -> list[dict[str, Any]]:
    return [h.model_dump(mode="json") for h in hits]


def test_a_hit_that_names_nothing_replaced_sends_neither_field() -> None:
    (marked, plain) = _dumped(_hit(names_replaced_more=2), _hit(marked=False))
    assert (marked["names_replaced"][0]["text"], marked["names_replaced_more"]) == (SAID, 2)
    assert not {"names_replaced", "names_replaced_more"} & plain.keys()


def test_a_prompt_line_opens_with_the_short_form() -> None:
    """The recalled section of a prompt, which subagent and error recall print too."""
    items = [
        context_pack._hit_evidence(h, "team", group="fact", score=0.9, author="")
        for h in (_hit(), _hit("setup/ci"), _hit("setup/lint", marked=False))
    ]
    legend, *lines = pack_evidence(items, char_budget=4000).rendered.splitlines()
    assert REPLACED_PART in legend
    assert [line.split("] ", 1)[1] for line in lines] == [
        f"{SAID}. {EXPORT}",
        f"{SAID}. {EXPORT}",
        EXPORT,
    ]


def test_loom_search_prints_the_mark_after_the_label_under_one_legend() -> None:
    hits = _dumped(
        _hit(stage="undecided", said_by="user"), _hit("setup/ci"), _hit("setup/lint", marked=False)
    )
    text = "\n".join(_memory_section_lines({}, hits, 10))
    assert text.count(REPLACED_PART) == 1
    assert f"[setup/tests] (ns=team) (undecided) {SAID}. {EXPORT}" in text
    assert f"[setup/ci] (ns=team) {SAID}. {EXPORT}" in text
    assert f"[setup/lint] (ns=team) {EXPORT}" in text
    # The reader block of the same hits, which `render="reader"` prints instead.
    block, _ = reader_block(hits)
    assert block.count(REPLACED_PART) == 1
    assert f"(undecided) {SAID}. {EXPORT}" in block
    # A reply with no marked line explains none.
    assert REPLACED_PART not in "\n".join(_memory_section_lines({}, hits[2:], 10))
    assert REPLACED_PART not in reader_block(hits[2:])[0]


def _file_block(*rows: dict[str, Any], budget: int = 300) -> list[str]:
    text, _, _ = render_block("src/a.cpp", list(rows), budget)
    return text.splitlines()


def _marked(row: dict[str, Any]) -> dict[str, Any]:
    """The row with its mark as the served hit holds it."""
    return {**row, "names_replaced": [_mark().model_dump()]}


def test_a_cut_file_line_keeps_the_mark_and_its_label() -> None:
    """Fails when the cut of a long memory takes the mark, which then marks nothing."""
    long = _row("setup/tests", f"{EXPORT} {'x' * 900}", contradicted_by_user="2026-03-04")
    plain = _file_block(long)
    marked = _file_block(_marked(long))
    (line,) = [row for row in marked if "setup/tests" in row]
    (before,) = [row for row in plain if "setup/tests" in row]
    label, text = before.split("Export", 1)
    assert "(contradicted by" in label
    assert line == f"{label}{SAID}. Export{text}"
    assert line.endswith("…")


def test_a_file_block_has_the_same_rows_with_and_without_marks() -> None:
    """Fails when a mark, or its part of the legend, pushes a row out of the budget."""
    rows = [_row(f"setup/{n}", f"{EXPORT} {'x' * 100}") for n in range(12)]
    plain = _file_block(*rows)
    marked = _file_block(*map(_marked, rows))
    assert "more" in plain[-1]
    assert [line.replace(f"{SAID}. ", "") for line in marked if REPLACED_PART not in line] == plain
    assert sum(REPLACED_PART in line for line in marked) == 1


@pytest.fixture
def three_replaced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Three decisions about Redis, each replaced a day after the one before; the namespace
    whose list each read looks in."""
    asked: list[str] = []
    (name,) = replaced_names.dropped("Sessions live in Redis.", None)

    async def listed(_org: str, namespace: str) -> names_replaced.Listed:
        asked.append(namespace)
        judged = {}
        for n in range(3):
            ref = RowRef("team", "a", "-", "-", f"decisions/{n}")
            at = AT + timedelta(days=n)
            replacement = names_replaced.Replacement(
                ref, f"id-{n}", 1, AT, at, "replaced", ref, f"id-{n}", "", (), (name,)
            )
            judged[(ref[1:], f"id-{n}")] = names_replaced.Judged(None, (replacement,))
        return names_replaced.Listed(judged, float("inf"))

    async def confirm(_org: str, _ns: str, found: Any, *_: Any, **__: Any) -> Any:
        return found, False

    monkeypatch.setattr(names_replaced, "listed", listed)
    monkeypatch.setattr(names_replaced, "confirm", confirm)
    return asked


async def test_a_hit_of_a_serving_search_carries_its_newest_mark_and_counts_the_rest(
    three_replaced: list[str],
) -> None:
    asked = MemorySearchInput(org="o", namespace="team", query="tests")
    asked._names_replaced = True
    hits = [_hit(marked=False), _hit("setup/lint", marked=False, content_excerpt="Run the lint.")]
    await flag_replaced(asked, hits)
    (mark,) = hits[0].names_replaced
    assert (mark.memory_key, hits[0].names_replaced_more) == ("decisions/2", 2)
    assert mark.text.startswith("names `REDIS_URL`; a decision about Redis was replaced on 5 March")
    assert (hits[1].names_replaced, hits[1].names_replaced_more) == ([], 0)


@pytest.mark.parametrize("read", ["in process", "as_of", "merged"])
async def test_a_search_that_no_op_serves_the_marks_of_reads_none(
    three_replaced: list[str], read: str
) -> None:
    """Fails when memory.ask, whose prompts explain no mark, or a read for another time pays
    for the marks or carries one."""
    asked = MemorySearchInput(
        org="o", namespace="team", query="tests", as_of="2026-01-01" if read == "as_of" else None
    )
    asked._names_replaced = read != "in process"
    asked._merged_into_parent = read == "merged"
    hits = [_hit(marked=False)]
    await flag_replaced(asked, hits)
    assert (hits[0].names_replaced, three_replaced) == ([], [])


async def test_a_private_note_is_marked_by_the_decisions_of_its_team(
    three_replaced: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the caller's own namespace is searched for the decision, or a team the
    caller may no longer read marks the note."""
    asked = MemorySearchInput(org="o", namespace="me", query="tests")
    asked._names_replaced = True
    reach = {"team": True}

    async def allowed(_auth: Any, _role: Any, _org: str, namespace: str) -> bool:
        return reach[namespace]

    monkeypatch.setattr(private_notes, "allowed", allowed)
    note = _hit(marked=False, namespace="me")
    note._scope_tags = ["private-to:team"]
    await flag_replaced(asked, [note])
    assert three_replaced == ["team"] and note.names_replaced
    reach["team"] = False
    unread = _hit(marked=False, namespace="me")
    unread._scope_tags = ["private-to:team"]
    await flag_replaced(asked, [unread])
    assert unread.names_replaced == []


@pytest.mark.parametrize("names", [False, True])
async def test_only_the_file_op_reads_the_marks_of_its_rows(
    three_replaced: list[str], monkeypatch: pytest.MonkeyPatch, names: bool
) -> None:
    """Fails when a review brief, whose listing explains no mark, reads or prints one."""
    from server.memory.app import for_file

    async def none(_org: str, rows: list[Any], *_: Any, **__: Any) -> list[Any]:
        return [None] * len(rows)

    async def no_flags(_org: str, rows: list[Any], **_: Any) -> list[Any]:
        return [(None, None)] * len(rows)

    async def no_trust(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    for read in ("guidance_code_states", "guidance_source_states", "guidance_event_flags"):
        monkeypatch.setattr(for_file, read, none)
    monkeypatch.setattr(for_file, "row_flags", no_flags)
    monkeypatch.setattr(for_file, "trust_fields", no_trust)
    row = _row("setup/tests", EXPORT, namespace="team", user_id="-", session_id="-")
    await guided_file_rows("o", [row], names=names)
    assert (three_replaced == ["team"]) is names
    assert bool(row.get("names_replaced")) is names
