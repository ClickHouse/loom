"""The code plane's PR record is the current state."""

from __future__ import annotations

from types import SimpleNamespace as N

from server.memory.app.ask import synthesis
from server.memory.app.ask.prompts import _PR_RECORD_NOTE, _has_pr_record


def test_pool_with_a_code_plane_pr_or_item_row_gets_the_note() -> None:
    assert _has_pr_record(
        [
            N(memory_key="user_pr_state", source="fact"),
            N(memory_key="code_pr:code-clickhouse:116990", source="code_index"),
        ]
    )
    assert _has_pr_record([N(memory_key="gh_item:code-clickhouse:107091", source="code_index")])
    assert not _has_pr_record(
        [N(memory_key="user_pr_state", source="fact"), N(memory_key="chunk:s:1", source="chunk")]
    )
    # Another row of the code plane, a code unit, is no PR record.
    assert not _has_pr_record([N(memory_key="code:code-clickhouse:a.py:3", source="code_index")])
    assert "authoritative" in _PR_RECORD_NOTE and "merged or closed" in _PR_RECORD_NOTE


def test_a_memory_keyed_like_a_pr_record_gets_no_note() -> None:
    """A memory's key is text its writer chose, and the code leg alone names its hits'
    source `code_index`. Fails when a memory row keyed `code_pr:` or `gh_item:` is read
    as the code plane's record, which would tell the model to trust it over the others."""
    assert not _has_pr_record([N(memory_key="code_pr:x", source="fact")])
    assert not _has_pr_record([N(memory_key="gh_item:x", source="chunk")])
    assert not _has_pr_record([N(memory_key="code_pr:x")])  # a row that names no source


async def _system_prompt(source: str) -> str:
    """The instructions of one synthesis over a row keyed `code_pr:x` that a leg read
    as `source`."""
    sent: list[str] = []

    class _LLM:
        async def complete(self, system: str, user: str, max_tokens: int = 0) -> N:
            sent.append(system)
            return N(text="merged [code_pr:x]", model="fake")

    row = N(
        memory_key="code_pr:x",
        memory_type="semantic",
        content_excerpt="[code index] PR #7 merged 2026-01-02",
        created_at=None,
        valid_at="",
        temporal_anchor="",
        distance=0.1,
        similarity=0.9,
        source=source,
    )
    await synthesis._synthesize(_LLM(), "is PR 7 merged?", [row])
    return sent[0]


async def test_the_synthesis_instructions_hold_the_note_for_a_code_plane_row_alone() -> None:
    assert _PR_RECORD_NOTE in await _system_prompt("code_index")
    assert _PR_RECORD_NOTE not in await _system_prompt("fact")
