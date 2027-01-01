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
from tests.unit.test_write_verdict_readable_peers import _CASES, LAPSED, NS, STANDING, _set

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


async def test_a_contrast_reflection_that_restates_an_accepted_row_of_another_key_lands_at_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The contrast reflection meets, at another key, an accepted row every reader reads
    that holds its very text, such as the session's earlier reflection moved there. The
    pass writes under its own run, so the canonical match stores the reflection at the
    session's own key as that row's duplicate (`merge_or_run_duplicate`), with the one
    receipt of its write, and the pass's pick then leaves the session out. Fails while the
    write names no run: the match merges it into the row, nothing lands at
    `reflection:contrast:s-bad`, the row takes one more evidence event, and the pass picks
    the session and calls the model again on each pass."""
    from server.core.datetimes import naive_utc_now
    from server.core.hashing import sha256_value
    from server.core.naming import SENTINEL
    from server.memory.store.rows import build_first_version_row

    lesson = _CASES["merge"][0]
    left = await _reflected(monkeypatch, "merge", "")
    verdict, status, noop, _, _, duplicate_of, merged_into, _ = left["answer"]
    assert (verdict, status, noop, merged_into) == ("duplicate", "duplicate", False, "")
    assert duplicate_of == peers._PEER_ID
    value, key = _reflection(lesson), "reflection:contrast:s-bad"
    sha = sha256_value(value)
    stored = build_first_version_row(
        {
            "org": ORG,
            "namespace": NS,
            "agent": "cursor",
            "user_id": SENTINEL,
            "session_id": "s-bad",
            "run_id": "process:session_contrast",
            "memory_key": key,
            "memory_type": "reflection",
            "value": json.dumps(value),
            "value_json": json.dumps(value),
            "confidence": 0.8,
            "source_trace": "contrast:s-bad<s-good",
            "actor": "process:session_contrast",
            "source_class": "derived",
            "tags": ["reflection", "contrast", "session:s-bad", "session:s-good", "status:failed"],
            "content_sha256": sha,
            "status": "duplicate",
            "duplicate_of": peers._PEER_ID,
        },
        now=naive_utc_now(),
    )
    memory_rows = [rows for table, rows in left["stored"] if table == "loom.memory"]
    assert memory_rows == [[peers._kept(stored)]]
    assert [table for table, _ in left["stored"]] == ["loom.memory", "loom.memory_embeddings"]
    receipt = {
        "memory_key": key,
        "content_sha256": sha,
        "source_class": "derived",
        "verdict": "duplicate",
        "pinned": False,
        "row_labels": [],
    }
    assert left["receipts"] == [("memory.set", receipt, NS)]
    assert left["evidence"] == [] and left["flagged"] == []


# --- an instance transfer's import ----------------------------------------------------------

# The counts of a memory the import declines, and another text than the memory's.
_DECLINED = {"memories": 0, "memories_not_admitted": 1}
_OTHER_TEXT = "User's task branch is main."


def _brought(value: str) -> Any:
    """The source's memory, worded as `value`, that a transfer brings into a namespace the
    target serves, under a key the target holds nothing at."""
    from datetime import datetime

    from server.memory.store.rows import MemoryRow

    return MemoryRow(
        memory_id="00000000-0000-0000-0000-0000000000a1",
        org="source",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s-new",
        memory_key="user_task_brought",
        memory_type="semantic",
        value=value,
        confidence=0.9,
        pinned=False,
        expires_at=None,
        version=3,
        created_at=datetime(2026, 1, 5),
    )


async def _merged(monkeypatch: pytest.MonkeyPatch, memory: Any, batch: Any) -> dict[str, int]:
    """The counts the import of `memory` leaves (`instance_import._merge_memories`) when
    its `memory.bulk_set` call is `batch`."""
    from datetime import datetime

    from server.cli import instance_import
    from server.memory.app import bulk_set

    async def held(*_: Any, **__: Any) -> dict[Any, bool]:
        return {}

    async def kept(run: Any, d: Any, entries: list[Any], policy: Any) -> list[Any]:
        return entries

    counts: dict[str, int] = {}

    def count(d: Any, name: str, n: int) -> None:
        counts[name] = counts.get(name, 0) + n

    monkeypatch.setattr(instance_import, "_held_keys", held)
    monkeypatch.setattr(instance_import, "_not_forgotten", kept)
    monkeypatch.setattr(bulk_set, "handle_memory_bulk_set", batch)
    run = SimpleNamespace(reach={}, count=count, ch=None, now=datetime(2026, 1, 6))
    d = SimpleNamespace(target_org=ORG, target=NS)
    await instance_import._merge_memories(run, d, [memory])  # type: ignore[arg-type]
    return counts


def _answered_batch(input: Any, written: bool) -> Any:
    """The batch call's answer for its one entry: written, or declined (version 0)."""
    from server.memory.api.models_bulk import MemoryBulkSetOutput, _BulkSetResult

    (entry,) = input.entries
    version = 7 if written else 0
    return MemoryBulkSetOutput(
        written=[_BulkSetResult(memory_key=entry.memory_key, version=version)]
    )


async def _imported(monkeypatch: pytest.MonkeyPatch, removed: str | None) -> dict[str, int]:
    """The counts an instance transfer's import of one memory leaves, beside a row of the
    same identity and bytes under another key carrying `removed` (None: no such row). The
    batch call folds the entry into a keeper the real identity read finds on
    clickhouse-local (`bulk_set._bulk_identity_dupes`), and writes it otherwise."""
    from server.memory.app import bulk_set
    from tests.unit.test_bulk_identity_dedup import VALUE, _version_row, _versions_ch

    rows = [] if removed is None else [_version_row("user_task_kept", VALUE, 1, removed=removed)]
    local = _versions_ch(*rows)

    async def batch(input: Any, **_: Any) -> Any:
        return _answered_batch(input, not await bulk_set._bulk_identity_dupes(local, input))

    return await _merged(monkeypatch, _brought(VALUE), batch)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_imported_memory_beside_a_row_some_reader_is_not_served_lands_as_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds for an instance transfer, the target holding a row of the memory's
    identity and bytes that carries an entry lapsed for some of its readers, and holding
    none: the import writes the memory and counts the same in both. Fails when the batch
    call reads the target with the plain filter, which folds the memory into that row and
    counts it `memories_not_admitted`. Such a row every reader reads still takes it in, so
    the identity read runs in the bound scope."""
    hidden = await _imported(monkeypatch, LAPSED)
    missing = await _imported(monkeypatch, None)
    assert hidden == missing == {"memories": 1}
    assert await _imported(monkeypatch, STANDING) == _DECLINED


def _holder_row(value: str, removed: str) -> str:
    """A pinned row of the imported memory's key and user under another agent, in the
    scope every session reads, holding `value` and carrying `removed`."""
    from server.core.hashing import sha256_value

    quoted = value.replace("'", "\\'")
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, memory_id, value, content_sha256, status, version, pinned, "
        f"reach_removed) VALUES ('{ORG}', '{NS}', 'claude', 'u', '-', 'user_task_brought', "
        f"'semantic', generateUUIDv4(), '{quoted}', '{sha256_value(value)}', 'active', 1, 1, "
        f"{[removed] if removed else []})"
    )


async def _key_held(
    monkeypatch: pytest.MonkeyPatch, removed: str | None, value: str | None = None
) -> dict[str, int]:
    """The counts an instance transfer's import of one memory leaves, beside a pinned row
    of its key and user under another agent holding `value` (None: the memory's own
    text) and carrying `removed` (None: no such row). The batch call runs the real read of
    the rows that hold its keys on clickhouse-local (`bulk_set._bulk_existing_lookup`) and
    the real skip gate of the entry over them (`bulk_rows._bulk_skip_gate`), and declines
    the entry the gate skips."""
    from server.core.hashing import sha256_value
    from server.memory.app import bulk_rows, bulk_set
    from tests.unit.test_bulk_identity_dedup import VALUE

    held = VALUE if value is None else value
    rows = [] if removed is None else [_holder_row(held, removed)]
    local = clickhouse_local.LocalCH(clickhouse_local.ddl("memory"), *rows)

    async def batch(input: Any, **_: Any) -> Any:
        state = bulk_rows._BulkWriteState()
        await bulk_set._bulk_existing_lookup(local, input, state)
        (entry,) = input.entries
        sha = sha256_value(entry.value)  # the entry's hash, as the skip gate takes it
        holder = bulk_rows._pinned_holder(state, entry, sha, input.session_id)
        skipped = bulk_rows._bulk_skip_gate(entry, sha, state, None, holder)
        return _answered_batch(input, not skipped)

    return await _merged(monkeypatch, _brought(VALUE), batch)


@pytest.mark.pinned_holders  # the real read of the rows that hold its key
@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_an_imported_memory_beside_a_pinned_key_holder_some_reader_is_not_served_is_declined_whatever_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An instance transfer beside a pinned row of the memory's key under another agent of
    its user that carries an entry lapsed for some of the target's readers: the import
    declines the memory whether it states the row's text or another, as the guard declines
    any writer who cannot read the row, so no count tells the row's text. Without the row
    the memory is written. Fails when the batch's key-holder guard reads the row as one
    its writer may be told of, where the row's own text would be written."""
    assert await _key_held(monkeypatch, LAPSED) == _DECLINED
    assert await _key_held(monkeypatch, LAPSED, _OTHER_TEXT) == _DECLINED
    assert await _key_held(monkeypatch, None) == {"memories": 1}


@pytest.mark.pinned_holders  # the real read of the rows that hold its key
@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_pinned_key_holder_every_reader_reads_declines_only_another_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the bound scope hides from the batch's key-holder guard a pinned row of
    the memory's key under another agent that every reader reads, or keeps the read from
    finding it: the memory of its own text is written beside it, and one of another text
    is declined."""
    assert await _key_held(monkeypatch, STANDING) == {"memories": 1}
    assert await _key_held(monkeypatch, STANDING, _OTHER_TEXT) == _DECLINED


async def _declined(monkeypatch: pytest.MonkeyPatch, removed: str | None) -> dict[str, Any]:
    """What an instance transfer's import of one memory worded as the pinned case's value
    leaves, beside the case's close pinned peer carrying `removed` (None: no such row):
    the answer of the check of the entry and the import's counts. The batch call stands
    in with a `memory.set` of the entry under the batch's identity, whose conflict check
    `memory.bulk_set` runs for each entry too (`conflicts.check_on_commit`, its peers read
    beside the write), and declines the entry the check refuses. The batch's own
    key-holder guard is not run here (`_key_held` runs it)."""
    from server.memory.api.models_crud import MemorySetInput

    counts: dict[str, int] = {}

    async def bring(value: str) -> Any:
        seen: list[Any] = []

        async def batch(input: Any, **_: Any) -> Any:
            (entry,) = input.entries
            request = MemorySetInput(
                org=input.org,
                namespace=input.namespace,
                agent=input.agent,
                user_id=input.user_id,
                session_id=input.session_id,
                memory_key=entry.memory_key,
                memory_type=entry.memory_type,
                value=entry.value,
                classify=False,
                wait_for_verdict=True,
            )
            try:
                await _answering(seen)(request)
            except Exception:  # noqa: BLE001 — a refusal declines the entry
                pass
            return _answered_batch(input, not isinstance(seen[-1], Exception))

        counts.update(await _merged(monkeypatch, _brought(value), batch))
        return _answered(seen)

    left = await _set(monkeypatch, "rejected", removed, write=bring)
    return {**left, "counts": counts}


async def test_an_imported_memory_beside_a_pinned_row_some_reader_is_not_served_lands_as_without_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two worlds for an instance transfer, the target holding a close pinned row that
    carries an entry lapsed for some of its readers, and holding none: the import writes
    the memory and counts the same in both. Fails when the batch call judges the entry
    with the plain filter, where that pinned row declines it and the import counts it
    `memories_not_admitted`. Such a row every reader reads still declines it, so the
    check reads its peers in the bound scope."""
    hidden = await _declined(monkeypatch, LAPSED)
    missing = await _declined(monkeypatch, None)
    assert hidden == missing
    assert missing["answer"][0] == "clear" and missing["counts"] == {"memories": 1}
    standing = await _declined(monkeypatch, STANDING)
    assert standing["answer"][:2] == ("refused", "HTTPException")
    assert standing["counts"] == _DECLINED
