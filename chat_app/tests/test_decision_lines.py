"""A cited decision posts as the line Loom built for it, after its `[n] `, and an answer's
change history as one line per version, in the order the versions were said, each under
the number of the source it rests on. The text after each number is Loom's line byte for
byte, as the dashboard shows it after its own number: both read the lines from the same
fixture (`tests/fixtures/decision_lines.json`) the server's tests pin."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from core.turns import QUESTION, both_passes, put
from fake_loom import FakeLoom
from loom.assistant import AssistantCitation
from loom_chat_app import sources
from loom_chat_app.adapters.testing import MemoryPlatform
from loom_chat_app.config import UiConfig
from loom_chat_app.lifecycle import Runner
from loom_chat_app.renderer import ir
from loom_chat_app.sources import Numbered
from loom_chat_app.store.base import Store

LINES = json.loads(
    (Path(__file__).parents[2] / "tests" / "fixtures" / "decision_lines.json").read_text(
        encoding="utf-8"
    )
)
DECISIONS = {c["id"]: c["decision"] for c in LINES["citations"]}
HISTORY = LINES["history"]


def marker(key: str, decision: dict[str, Any]) -> str:
    return f"[memory:{key}@v{decision['version']}]"


def cited(key: str, decision: dict[str, Any], link: str = "") -> AssistantCitation:
    """A verified citation of `decision`, as the SDK reads it."""
    return AssistantCitation(
        "memory", marker(key, decision), True, ref=key, link=link, decision=decision
    )


def source_line(citation: AssistantCitation) -> ir.Context:
    [line] = sources.source_lines(
        Numbered(1, citation), ui=UiConfig(), run_id="run-1", home="handbook"
    )
    return line


def test_a_cited_decision_reads_as_its_line_after_its_number_linked_to_its_quote() -> None:
    full = DECISIONS["full"]
    quote = "https://meet.example.com/r/1?t=754"
    assert source_line(cited("decision:7a1b", full, quote)) == ir.Context(
        (ir.Text("[1] "), ir.Link(full["line"], quote))
    )
    assert ir.plain_blocks((source_line(cited("decision:7a1b", full)),)) == f"[1] {full['line']}"


def test_a_lead_owner_reads_unconfirmed_and_an_unresolved_speaker_quoted() -> None:
    lead = DECISIONS["lead"]
    shown = ir.plain_blocks((source_line(cited("decision:9c2d", lead)),))
    assert shown == f"[1] {lead['line']}"
    assert lead["owner_basis"] == "field" and not lead["owner_resolved"]
    assert f'owner "{lead["owner"]}" (unconfirmed)' in shown
    assert f'said by "{lead["speaker"]}"' in shown


@pytest.mark.parametrize("backend", ["embedded"], indirect=True)
async def test_the_posted_answer_shows_each_decision_s_line_then_its_change_history(
    store: Store, platform: MemoryPlatform, fake_loom: FakeLoom, make_runner: Callable[..., Runner]
) -> None:
    history = LINES["history_citations"]
    markers = [marker(h["memory_key"], h["decision"]) for h in history]
    fake_loom.answers[QUESTION] = "The launch moved twice: " + ", ".join(markers) + "."
    fake_loom.echo = {
        "citations": [
            {
                "kind": "memory",
                "text": m,
                "verified": True,
                "ref": h["memory_key"],
                "namespace": h["namespace"],
                "decision": h["decision"],
            }
            for m, h in zip(markers, history, strict=True)
        ],
        "decision_history": [HISTORY],
    }
    await put(store, platform)
    await both_passes(store, make_runner())
    [post] = [p for p in platform.posts if p.payload.entry == "answer"]
    shown = post.text.split("\n")
    at = shown.index("Sources")
    # Read in the order they are cited, each source's number is its place in the list.
    assert shown[at + 1 : at + 4] == [
        f"[{n}] {h['decision']['line']}" for n, h in enumerate(history, 1)
    ]
    versions = HISTORY["versions"]
    assert shown[at + 4] == "Change history"
    assert shown[at + 5 : at + 8] == [f"[{v['citation']}] {v['line']}" for v in versions]
    # Said first, the first two versions read superseded and the last current.
    assert [v["state"] for v in versions] == ["superseded", "superseded", "current"]
    assert [s.partition(": ")[0] for s in shown[at + 5 : at + 8]] == [
        f"[{v['citation']}] Version {v['version']}, {v['state']}" for v in versions
    ]
