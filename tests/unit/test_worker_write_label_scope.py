"""A worker's write is judged beside only the rows every reader of its namespace reads.

A worker runs in no request: no token is bound, so a read that takes the request's label
scope reads the plain filter, every row of the namespace, a row that carries a removal
entry whose rule lapsed among them. Such a row is served only to a reader the gate admits
to the removed namespace, while what a write's verdict leaves (the row stored or not, its
status, a peer's flag, the code a worker records for it) is served to every reader. Each
worker below binds the label scope of no principal around its write
(`label_scope.judged_as`, `namespace_labels.unattended_loader`), as the extraction
queue's replay and the observe worker do, so the write leaves the same beside such a row
as beside none.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import write as write_mod
from tests.unit import clickhouse_local
from tests.unit import test_write_verdict_readable_peers as peers
from tests.unit.test_queued_write_label_scope import labels  # noqa: F401 — autouse fixture
from tests.unit.test_write_verdict_readable_peers import _CASES, LAPSED, NS, _set

ORG = "test"  # the org the memory.set harness writes to

# `memory.set` as the workers call it, before a test wraps it.
_HANDLE_SET = write_mod.handle_memory_set


def _answering(seen: list[Any]) -> Any:
    """`memory.set` that keeps its answer, or its refusal, in `seen`."""

    async def handle(request: Any, **kw: Any) -> Any:
        try:
            seen.append(await _HANDLE_SET(request, **kw))
        except Exception as e:  # a refusal is what the write leaves
            seen.append(e)
            raise
        return seen[-1]

    return handle


def _answered(seen: list[Any]) -> Any:
    """The one answer `_answering` kept, raised when it was a refusal."""
    (out,) = seen
    if isinstance(out, Exception):
        raise out
    return out


# --- the curator's draft ----------------------------------------------------------------


async def _drafted(
    monkeypatch: pytest.MonkeyPatch, verdict: str, removed: str | None
) -> dict[str, Any]:
    """What the curator's check of a draft worded as `verdict`'s case's value leaves
    (`curator_drafts._refused`, the dry run of the write an accepted draft makes), beside
    a peer carrying `removed` (None: no such row): the write's answer and the code the
    draft's question ends with."""
    from server.memory.app import curator_drafts

    ended: list[str] = []

    async def draft(value: str) -> Any:
        seen: list[Any] = []
        monkeypatch.setattr(curator_drafts, "handle_memory_set", _answering(seen))
        row = {
            "candidate_id": "cand-1",
            "memory_key": "draft_release_day",
            "proposed_value": json.dumps(value),
            "evidence": json.dumps({"kind": "document", "key": "runbook.md", "version": 1}),
        }
        ended.append(await curator_drafts._refused(ORG, NS, row))
        return _answered(seen)

    left = await _set(monkeypatch, verdict, removed, write=draft)
    return {**left, "code": ended}


# A draft names no run, so the run's duplicate case is a merge; the other three tell.
_DRAFTED = [v for v in _CASES if v != "duplicate"]


@pytest.mark.parametrize("verdict", _DRAFTED)
async def test_a_drafted_answer_beside_a_row_some_reader_is_not_served_ends_as_without_it(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """Two worlds for the curator's draft step: the namespace holding a peer that carries
    an entry lapsed for some of its readers, and holding none. The dry run leaves the same
    answer and the draft's question the same code in both. Fails when the check runs with
    the plain filter, which serves the worker that peer: a merge would end the question as
    `duplicate_of_fact` and a pinned peer as `pinned_conflict`, where without it a
    candidate is written."""
    hidden = await _drafted(monkeypatch, verdict, LAPSED)
    missing = await _drafted(monkeypatch, verdict, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear" and missing["code"] == [""]


# --- the curator's prepared correction ----------------------------------------------------


async def _corrected(
    monkeypatch: pytest.MonkeyPatch, verdict: str, removed: str | None
) -> dict[str, Any]:
    """What the close of a correction the curator prepared leaves when its plan's text is
    `verdict`'s case's value (`curator_corrections._planned`), beside a peer carrying
    `removed` (None: no such row): the answer of the dry run the close's checks make of
    the plan's write (`correction_plan._dry_run`, the close's other checks left out) and
    the code the reported fact ends with, `prepared` or the refusal that cancels it."""
    from server.knowledge.app import correction_plan, corrections
    from server.memory.app import curator_corrections as cc

    ended: list[str] = []
    cancelled: list[str] = []

    async def close(
        org: str, namespace: str, correction_id: str, result: str, reason: str, _: Any, plan: Any
    ) -> None:
        (item,) = plan.items
        target = {"agent": "cursor", "user_id": "-", "session_id": "-"}
        target |= {"memory_key": "release_day", "memory_type": "semantic"}
        add = {"item": item["item"], "action": "add", "target": target, "value": item["value"]}
        await correction_plan._dry_run({"org": org, "namespace": namespace}, add, None)

    async def cancel(org: str, namespace: str, correction_id: str, code: str, _: Any) -> None:
        cancelled.append(code)

    async def correct(value: str) -> Any:
        seen: list[Any] = []
        monkeypatch.setattr(write_mod, "handle_memory_set", _answering(seen))
        monkeypatch.setattr(corrections, "close_correction", close)
        monkeypatch.setattr(corrections, "cancel_correction", cancel)
        at = cc._Pass(ORG, NS, 0.0, "run-1", "full", True)
        report = SimpleNamespace(report_id="report-1", version=1)
        memory_id, sha = "00000000-0000-0000-0000-0000000000f1", "a" * 64
        fact = cc._Fact(report, memory_id, 1, sha, "Deploys happen on Thursday")  # type: ignore[arg-type]
        ended.append(await cc._planned(at, fact, "correction-1", value, []))
        return _answered(seen)

    left = await _set(monkeypatch, verdict, removed, write=correct)
    return {**left, "code": ended, "cancelled": cancelled}


@pytest.mark.parametrize("verdict", _DRAFTED)
async def test_a_prepared_correction_beside_a_row_some_reader_is_not_served_ends_as_without_it(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """Two worlds for the curator's correction step: the close it sends runs the dry run
    of the plan's write, which leaves the same answer beside a peer carrying a lapsed
    entry as beside none, and the reported fact ends `prepared` in both. Fails when the
    close runs with the plain filter: a merge would cancel the correction as
    `already_stated` and a pinned peer as `pinned_conflict`."""
    hidden = await _corrected(monkeypatch, verdict, LAPSED)
    missing = await _corrected(monkeypatch, verdict, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear" and missing["code"] == ["prepared"]


# --- reflection_distill's contrast reflection ---------------------------------------------


def _reflection(lesson: str) -> dict[str, Any]:
    """The value of the contrast reflection whose one lesson is `lesson`."""
    return {
        "source": "contrast",
        "lessons": [lesson],
        "what_failed": "The deploy went out on the wrong day.",
        "supports": ["s-good"],
        "contradicts": ["s-bad"],
        "pair_similarity": 0.9,
    }


async def _reflected(
    monkeypatch: pytest.MonkeyPatch, verdict: str, removed: str | None
) -> dict[str, Any]:
    """What reflection_distill's contrast reflection leaves
    (`session_outcomes.write_contrast_reflection`, a proposal) when its one lesson is
    `verdict`'s case's value, beside a reflection peer whose lesson is the case's peer
    value, carrying `removed` (None: no such row)."""
    from server.memory.app import session_outcomes

    head = peers._head

    def reflection_head(value: str, pinned: int, removed: str) -> dict[str, Any]:
        reflection = {"memory_type": "reflection", "value": json.dumps(_reflection(value))}
        return {**head(value, pinned, removed), **reflection}

    async def reflect(value: str) -> Any:
        seen: list[Any] = []
        monkeypatch.setattr(write_mod, "handle_memory_set", _answering(seen))
        await session_outcomes.write_contrast_reflection(
            org=ORG,
            namespace=NS,
            agent="cursor",
            user_id="-",
            neg_session="s-bad",
            pos_session="s-good",
            lessons=[value],
            what_failed="The deploy went out on the wrong day.",
            confidence=0.8,
            pair_similarity=0.9,
        )
        return _answered(seen)

    monkeypatch.setattr(peers, "_head", reflection_head)
    return await _set(monkeypatch, verdict, removed, write=reflect)


@pytest.mark.parametrize("verdict", ["merge", "rejected"])
async def test_a_contrast_reflection_beside_a_row_some_reader_is_not_served_leaves_what_it_leaves_without_it(
    monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    """Two worlds for reflection_distill's contrast reflection, a proposal, which the
    conflict check judges as any write: it leaves the same beside a reflection carrying a
    lapsed entry as beside none. Fails when the reflection is written with the plain
    filter: merged into the hidden reflection, or refused by it when it is pinned."""
    hidden = await _reflected(monkeypatch, verdict, LAPSED)
    missing = await _reflected(monkeypatch, verdict, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear"


# --- an instance transfer's import ----------------------------------------------------------


async def _imported(monkeypatch: pytest.MonkeyPatch, removed: str | None) -> dict[str, int]:
    """The counts an instance transfer's import of one memory into a namespace the target
    serves leaves (`instance_import._merge_memories`), beside a row of the same identity
    and bytes under another key carrying `removed` (None: no such row). The batch call
    folds an entry into each keeper the real identity read finds on clickhouse-local
    (`bulk_set._bulk_identity_dupes`), and writes the rest."""
    from datetime import datetime

    from server.cli import instance_import
    from server.memory.api.models_bulk import MemoryBulkSetOutput, _BulkSetResult
    from server.memory.app import bulk_set
    from server.memory.store.rows import MemoryRow
    from tests.unit.test_bulk_identity_dedup import VALUE, _version_row, _versions_ch

    rows = [] if removed is None else [_version_row("user_task_kept", VALUE, 1, removed=removed)]
    local = _versions_ch(*rows)

    async def held(*_: Any, **__: Any) -> dict[Any, bool]:
        return {}

    async def kept(run: Any, d: Any, entries: list[Any], policy: Any) -> list[Any]:
        return entries

    async def batch(input: Any, **_: Any) -> MemoryBulkSetOutput:
        folded = await bulk_set._bulk_identity_dupes(local, input)
        version = 0 if folded else 7
        written = [_BulkSetResult(memory_key=e.memory_key, version=version) for e in input.entries]
        return MemoryBulkSetOutput(written=written)

    counts: dict[str, int] = {}

    def count(d: Any, name: str, n: int) -> None:
        counts[name] = counts.get(name, 0) + n

    monkeypatch.setattr(instance_import, "_held_keys", held)
    monkeypatch.setattr(instance_import, "_not_forgotten", kept)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    memory = MemoryRow(
        memory_id="00000000-0000-0000-0000-0000000000a1",
        org="source",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s-new",
        memory_key="user_task_brought",
        memory_type="semantic",
        value=VALUE,
        confidence=0.9,
        pinned=False,
        expires_at=None,
        version=3,
        created_at=datetime(2026, 1, 5),
    )
    run = SimpleNamespace(reach={}, count=count, ch=None, now=datetime(2026, 1, 6))
    d = SimpleNamespace(target_org=ORG, target=NS)
    await instance_import._merge_memories(run, d, [memory])  # type: ignore[arg-type]
    return counts


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_imported_memory_beside_a_row_some_reader_is_not_served_lands_as_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds for an instance transfer, the target holding a row of the memory's
    identity and bytes that carries an entry lapsed for some of its readers, and holding
    none: the import writes the memory and counts the same in both. Fails when the batch
    call reads the target with the plain filter, which folds the memory into that row and
    counts it `memories_not_admitted`."""
    hidden = await _imported(monkeypatch, LAPSED)
    missing = await _imported(monkeypatch, None)
    assert hidden == missing == {"memories": 1}
