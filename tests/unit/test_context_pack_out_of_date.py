"""context.pack labels a memory a merged or closed PR or issue made out of date, in the
startup listing, the `memory_stack` section and a taken-up namespace's pins, with the
legend line that explains the label."""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest

from server.memory.api.models_lifecycle import MemoryStackOutput, _StackEntry
from server.memory.domain import served_label
from server.memory.domain.event_refs import EventFlag
from server.settings import settings
from tests.unit.checked_pack_fakes import install_pack_target
from tests.unit.event_ref_fakes import MERGED_AT, WIDGETS_TAG, pr_12_merged
from tests.unit.test_context_pack_other_namespaces import HOME, _row, _stored, _World

OUT_OF_DATE = "(out of date: PR #12 merged 2026-12-09)"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    return _World(monkeypatch)


def _memory(namespace: str, key: str, text: str, **fields: Any) -> Any:
    """A stored row as the full `list_by_namespace` read answers it, tagged with the
    widgets repository."""
    value = json.dumps(text)
    return _stored(
        _row(
            namespace,
            key,
            text,
            **{
                "memory_id": f"id-{key}",
                "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
                "tags": [WIDGETS_TAG],
                "files": [],
                "verified_by": "",
                "verified_sha256": "",
                "verified_at": None,
                **fields,
            },
        )
    )


def _flag(writer: str = "") -> EventFlag:
    return EventFlag(
        ref="#12", kind="pr", state="merged", at=MERGED_AT, cue="in_progress", writer=writer
    )


def test_startup_listing_labels_marked_rows(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A startup pack with no query lists a memory naming a file whose PR merged with its
    label and the legend; the other row keeps its bytes."""
    marked = _memory(HOME, "auth", "Auth refactor waits on PR #12.", files=["src/a.py"])
    plain = _memory(HOME, "deploys", "Deploys are Tue/Thu.", day=2)
    world.rows[HOME] = [marked, plain]
    pr_12_merged(monkeypatch, [vars(marked)])
    out = world.pack()
    assert out.sections["memories"].splitlines() == [
        f"{served_label.OUT_OF_DATE_PART}{served_label.OTHERS_CLAUSE}.",
        "- [memory:home/deploys by=human:lee date=2026-01-02] Deploys are Tue/Thu.",
        f"- [memory:home/auth by=human:lee date=2026-01-01] {OUT_OF_DATE}"
        " Auth refactor waits on PR #12.",
    ]


def _stack(monkeypatch: pytest.MonkeyPatch, *entries: _StackEntry) -> None:
    async def handler(_input: Any) -> MemoryStackOutput:
        return MemoryStackOutput(
            entries=list(entries),
            tokens_used=sum(e.tokens for e in entries),
            tokens_budget=900,
            truncated=False,
            section_counts={"pinned": len(entries)},
        )

    install_pack_target(monkeypatch, "server.memory.app.stack.handle_memory_stack", handler)


def _pin(key: str, text: str, *, actor: str, event: EventFlag | None) -> _StackEntry:
    return _StackEntry(
        section="pinned",
        memory_key=key,
        memory_type="semantic",
        value=text,
        tokens=len(text) // 4,
        pinned=True,
        actor=actor,
        event=event,
    )


def test_stack_and_taken_up_pins_carry_the_label(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A marked pin prints its label in the `memory_stack` section and in a taken-up
    namespace's pins, each section with the legend. The stack's legend names the
    teammate clause only beside a teammate's labelled entry (its flag names a writer):
    every stack line prints `by=`, the caller's own too."""
    own = _pin("auth", "Auth refactor waits on PR #12.", actor="human:me", event=_flag())
    plain = _pin("deploys", "Deploys are Tue/Thu.", actor="human:me", event=None)
    _stack(monkeypatch, own, plain)
    assert world.pack().sections["memory_stack"].splitlines() == [
        f"{served_label.OUT_OF_DATE_PART}.",
        f"- [pinned/auth by=human:me] {OUT_OF_DATE} Auth refactor waits on PR #12.",
        "- [pinned/deploys by=human:me] Deploys are Tue/Thu.",
    ]

    theirs = _pin("login", "Login waits on PR #12.", actor="human:ana", event=_flag("human:ana"))
    _stack(monkeypatch, own, theirs)
    section = world.pack().sections["memory_stack"].splitlines()
    assert section[0] == f"{served_label.OUT_OF_DATE_PART}{served_label.OTHERS_CLAUSE}."
    assert section[2] == f"- [pinned/login by=human:ana] {OUT_OF_DATE} Login waits on PR #12."

    _stack(monkeypatch, plain)
    team_pin = _memory("team", "rules/auth", "Auth refactor waits on PR #12.")
    world.take_up("team", rows=[team_pin, _memory("team", "rules/lint", "Run make lint.", day=2)])
    pr_12_merged(monkeypatch, [vars(team_pin)])
    out = world.pack()
    assert out.sections["memory_stack"] == "- [pinned/deploys by=human:me] Deploys are Tue/Thu."
    assert out.sections["other_namespaces"].splitlines() == [
        f"{served_label.OUT_OF_DATE_PART}{served_label.OTHERS_CLAUSE}.",
        "- [memory:team/rules/lint by=human:lee date=2026-01-02] Run make lint.",
        f"- [memory:team/rules/auth by=human:lee date=2026-01-01] {OUT_OF_DATE}"
        " Auth refactor waits on PR #12.",
    ]
