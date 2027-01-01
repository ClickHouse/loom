"""What each surface that serves several memories prints and sends of a memory that names
something a replaced decision was about: the short form before its text, one legend a reply,
and nothing where no reader is told what it means. Which memories are marked is
`test_names_replaced.py`'s; the marks against live stores are
`tests/integration/test_names_replaced_reads.py`'s."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.memory.api.models_context import ContextPackInput, ContextPackOutput
from server.memory.api.models_replaced import NamesReplaced
from server.memory.api.models_search import (
    MemorySearchInput,
    MemorySearchOutput,
    _MemorySearchHit,
)
from server.memory.app import context_pack, names_replaced, private_notes
from server.memory.app.ask.reader_render import reader_block
from server.memory.app.for_file import guided_file_rows, render_block
from server.memory.app.names_replaced import RowRef
from server.memory.app.search.guidance import flag_replaced
from server.memory.domain import prompt_fence, replaced_names
from server.memory.domain.evidence_pack import pack_evidence
from server.memory.domain.served_label import REPLACED_PART, label, legend
from server.observability import degradations
from server.transport.mcp_tools import _memory_section_lines
from tests.unit.checked_pack_fakes import install_pack_target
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


def _after_the_fence(text: str) -> bool:
    """Whether `SAID` is printed only inside the fence that opens on `text`."""
    before, fence, after = text.partition("<<data ")
    return bool(fence) and SAID not in before and SAID in after


def test_a_copied_memory_s_mark_is_fenced_with_its_text() -> None:
    """Fails when what a copied memory names of a replaced decision, names its writers
    chose, is printed before the fence on a search line, in the reader block or on a file
    line."""
    hits = _dumped(_hit(source_class="imported"), _hit("setup/ci"))
    lines = _memory_section_lines({}, hits, 10)
    (copied,) = [line for line in lines if "[setup/tests]" in line]
    assert _after_the_fence(copied)
    assert f"[setup/ci] (ns=team) {SAID}. {EXPORT}" in "\n".join(lines)
    assert sum(REPLACED_PART in line for line in lines) == 1
    block, fenced = reader_block(hits)
    (paragraph,) = [part for part in block.split("\n\n") if "[setup/tests]" in part]
    assert fenced and _after_the_fence(paragraph)
    assert block.count(REPLACED_PART) == 1
    row = _marked(_row("setup/tests", EXPORT, source_class="imported"))
    (line,) = [line for line in _file_block(row) if "setup/tests" in line]
    assert _after_the_fence(line)
    assert any(REPLACED_PART in line for line in _file_block(row))


def test_a_label_that_quotes_a_note_explains_no_mark() -> None:
    """Fails when a reply with no marked line explains one, because a row was set aside with a
    note that has the lead's words."""
    aside = label("", "", not_current='(set aside: "a decision about caching", 15 Dec)')
    assert REPLACED_PART not in legend([aside])
    assert legend([aside, f"{SAID}. "]).endswith(f"; {REPLACED_PART}.")


async def _pack(
    monkeypatch: pytest.MonkeyPatch, *, marked: bool, token_budget: int = 2000
) -> ContextPackOutput:
    """A pack whose search answers more memories and decisions than their sections hold, and
    three private notes each longer than its share of theirs."""

    async def search(*_: Any, **__: Any) -> MemorySearchOutput:
        def hit(key: str, chars: int, **over: Any) -> _MemorySearchHit:
            found = _hit(key, marked=marked, content_excerpt=EXPORT + " x" * chars, **over)
            found._row_tags = ()
            return found

        return MemorySearchOutput.model_construct(
            results=[
                *(hit(f"setup/{n:02}", 120) for n in range(14)),
                *(hit(f"choice/{n}", 150, memory_type="decision") for n in range(6)),
            ],
            private_results=[hit(f"mine/{n}", 300, namespace="me") for n in range(3)],
            abstain=False,
            abstain_reason="",
            retrieval_confidence=0.9,
            retrieval_risk="low",
            route_agreement=1.0,
        )

    async def nothing(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    install_pack_target(monkeypatch, "server.memory.app.search.handle_memory_search", search)
    monkeypatch.setattr(context_pack, "_pack_records", nothing)
    return await context_pack.handle_context_pack(
        ContextPackInput(
            org="o",
            namespace="team",
            agent="a",
            query="tests",
            top_k=20,
            token_budget=token_budget,
            only_sections=["memories", "decisions"],
        )
    )


def _without_marks(body: str) -> str:
    return body.replace(f"{REPLACED_PART}.\n", "").replace(f"{SAID}. ", "")


async def test_a_pack_prints_the_same_lines_with_and_without_marks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a mark, or its part of the legend, is charged to the budget of a section or
    of the pack: it then cuts the text of the note it is about, pushes a line out, or moves
    `fill_ratio`."""
    plain = await _pack(monkeypatch, marked=False)
    marked = await _pack(monkeypatch, marked=True)
    for name in ("memories", "private_notes"):
        assert marked.sections[name].count(f"{SAID}. ") == marked.sections[name].count("- [")
        assert _without_marks(marked.sections[name]) == plain.sections[name]
    # Both are full: one leaves memories out, the other cuts each note.
    assert 0 < plain.sections["memories"].count("- [") < 14
    assert plain.sections["private_notes"].count("[cut here") == 3
    cut = plain.sections["decisions"].removesuffix("\n...[truncated]")
    assert _without_marks(marked.sections["decisions"]).startswith(cut)
    assert marked.fill_ratio == plain.fill_ratio
    # The pack's own cut.
    plain = await _pack(monkeypatch, marked=False, token_budget=400)
    marked = await _pack(monkeypatch, marked=True, token_budget=400)
    assert plain.truncated and marked.truncated
    cut = plain.rendered.removesuffix("\n...[truncated]")
    assert _without_marks(marked.rendered).startswith(cut)
    assert marked.fill_ratio == plain.fill_ratio <= 1.0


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


# A fence's nonce, drawn from the text it fences, as a file line prints it.
_NONCE = re.compile(rf"[0-9a-f]{{{prompt_fence.NONCE_CHARS}}}>>")


@pytest.mark.parametrize("copied", [False, True])
def test_a_file_block_has_the_same_rows_with_and_without_marks(copied: bool) -> None:
    """Fails when a mark, or its part of the legend, pushes a row out of the budget, on a
    row written in Loom and on one copied from outside it, whose mark opens its fenced
    text."""
    over = {"source_class": "imported"} if copied else {}
    rows = [_row(f"setup/{n}", f"{EXPORT} {'x' * 100}", **over) for n in range(12)]

    def lines(*block: dict[str, Any]) -> list[str]:
        return [_NONCE.sub("nonce>>", line) for line in _file_block(*block)]

    plain = lines(*rows)
    marked = lines(*map(_marked, rows))
    assert "more" in plain[-1]
    assert [line.replace(f"{SAID}. ", "") for line in marked if REPLACED_PART not in line] == plain
    assert sum(REPLACED_PART in line for line in marked) == 1
    printed = sum(line.startswith("- setup/") for line in plain)
    assert sum("<<data content " in line for line in marked) == (printed if copied else 0)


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
        return names_replaced.Listed(judged, float("inf"), 0.0)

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


async def test_a_namespace_that_cannot_be_read_leaves_the_marks_of_the_others(
    three_replaced: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one namespace of a page that holds several takes the marks of all."""

    async def confirm(_org: str, namespace: str, found: Any, *_: Any, **__: Any) -> Any:
        if namespace == "slow":
            raise TimeoutError
        return found, False

    monkeypatch.setattr(names_replaced, "confirm", confirm)
    asked = MemorySearchInput(org="o", namespace="team", query="tests")
    asked._names_replaced = True
    unread, read = _hit(marked=False, namespace="slow"), _hit(marked=False)
    with degradations.scoped():
        await flag_replaced(asked, [unread, read])
        noted = degradations.current()
    assert (bool(unread.names_replaced), bool(read.names_replaced)) == (False, True)
    assert [names_replaced.UNREAD in note for note in noted] == [True]


async def test_the_rows_past_those_one_confirmation_reads_are_named(
    three_replaced: list[str],
) -> None:
    """Fails when a page's 21st row that names something replaced has no mark and nothing says
    so: it then reads as one that names nothing."""
    asked = MemorySearchInput(org="o", namespace="team", query="tests")
    asked._names_replaced = True
    hits = [_hit(f"setup/{n:02}", marked=False) for n in range(names_replaced.ROWS_MAX + 1)]
    for served, left_out in ((hits[:-1], 0), (hits, 1)):
        with degradations.scoped():
            await flag_replaced(asked, served)
            noted = degradations.current()
        assert [names_replaced.UNREAD in note for note in noted] == [True] * left_out
    assert [bool(h.names_replaced) for h in hits] == [True] * names_replaced.ROWS_MAX + [False]


@pytest.mark.parametrize("names", [False, True])
async def test_only_the_file_op_reads_the_marks_of_its_rows(
    three_replaced: list[str], monkeypatch: pytest.MonkeyPatch, names: bool
) -> None:
    """Fails when a review brief, whose listing explains no mark, reads or prints one."""
    from server.memory.app import decision_trust, for_file

    async def none(_org: str, rows: list[Any], *_: Any, **__: Any) -> list[Any]:
        return [None] * len(rows)

    async def no_flags(_org: str, rows: list[Any], **_: Any) -> list[Any]:
        return [(None, None)] * len(rows)

    async def no_trust(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    for read in ("guidance_code_states", "guidance_source_states", "guidance_event_flags"):
        monkeypatch.setattr(for_file, read, none)
    monkeypatch.setattr(for_file, "row_flags", no_flags)
    monkeypatch.setattr(decision_trust, "trust_fields", no_trust)
    row = _row("setup/tests", EXPORT, namespace="team", user_id="-", session_id="-")
    await guided_file_rows("o", [row], names=names)
    assert (three_replaced == ["team"]) is names
    assert bool(row.get("names_replaced")) is names
