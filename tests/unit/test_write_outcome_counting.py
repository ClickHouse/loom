"""`memory.set` must count a write outcome for every terminal shape.

A terminal raise the counter misses (422 CHAR_LIMIT_EXCEEDED, 422 BLACKLISTED,
409 PRECONDITION_FAILED) would make a namespace whose writes are all refused
emit nothing and look identical on the dashboard to one receiving no traffic —
the exact confusion the counter exists to remove.

These tests pin the boundary mapping rather than the whole write path: the
handler derives the refusal outcome once from the raised `HTTPException` or Loom error,
so this is where a newly-added refusal branch either gets counted or silently
does not.

A batch write counts each entry once, under the outcome a `memory.set` that waits for
its verdict counts for the same verdict or refusal.
"""

from __future__ import annotations

import ast
import functools
import inspect
import re
from collections import Counter
from collections.abc import Callable, Collection
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import server.memory.app.write as _mw
from server.core import org_quota
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    QuotaExceededError,
    ValidationError,
)
from server.core.hashing import sha256_value
from server.memory.api.models_bulk import (
    BLACKLISTED,
    CHECKS_REQUIRED,
    PROTECTED,
    REFUSED,
    REJECTED,
    REJECTED_BEFORE,
    UNCHECKED,
    WRITE_REFUSED,
    MemoryBulkSetInput,
    _BulkSetEntry,
    _BulkSetResult,
)
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import (
    blacklist_guard,
    bulk_labels,
    bulk_rows,
    bulk_set,
    capture_review,
    conflicts,
    key_supersession,
    set_commit,
)
from server.memory.app import write as write_mod
from server.memory.app.bulk_verdicts import BulkVerdictPlan
from server.memory.domain import protection
from server.memory.domain.conflicts import ConflictPeer, ConflictResult
from server.memory.domain.review_policy import NamespaceRules
from server.memory.domain.suite_gate import Check, SuiteAnswer
from server.memory.store import protection_gate, review_gate, suite_gate
from server.observability import metrics
from server.settings import settings
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
from tests.unit.tracked_files import tracked


def _input() -> MemorySetInput:
    return MemorySetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        memory_key="user_dog_name",
        value="Biscuit",
    )


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture the outcomes instead of touching OTel."""
    calls: list[str] = []
    from server.observability import metrics as m

    monkeypatch.setattr(
        m,
        "record_memory_write",
        lambda *, outcome: calls.append(outcome),
    )
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "status", "expected"),
    [
        ("PINNED_CONFLICT", 409, "rejected"),
        ("BLACKLISTED", 422, "blacklisted"),
        ("CHAR_LIMIT_EXCEEDED", 422, "too_large"),
        ("PRECONDITION_FAILED", 409, "precondition_failed"),
    ],
)
async def test_every_refusal_shape_is_counted(
    monkeypatch: pytest.MonkeyPatch,
    counted: list[str],
    code: str,
    status: int,
    expected: str,
) -> None:
    async def _raise(_input: MemorySetInput, **_: Any) -> None:
        raise HTTPException(status_code=status, detail={"code": code})

    monkeypatch.setattr(_mw, "_handle_memory_set", _raise)

    with pytest.raises(HTTPException) as exc:
        await write_mod.handle_memory_set(_input())

    # The refusal must still reach the caller unchanged.
    assert exc.value.status_code == status
    assert counted == [expected]


@pytest.mark.asyncio
async def test_unmapped_error_is_counted_but_not_as_a_refusal(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    """An unmapped HTTPException is counted, but must NOT read as `rejected`.

    `except HTTPException` catches everything the nested call graph raises —
    get_type_config, enforce_on_insert, check_on_commit, a CH query against
    loom.namespaces, any middleware 5xx. Defaulting all of that to `rejected`
    would make a ClickHouse outage indistinguishable on the panel from callers
    legitimately colliding with pinned rows, so an operator would read a policy
    problem where there is an infrastructure one. It still has to be counted —
    silence is the failure this guards — just under its own label.
    """

    async def _raise(_input: MemorySetInput, **_: Any) -> None:
        raise HTTPException(status_code=500, detail={"code": "CH_UNAVAILABLE"})

    monkeypatch.setattr(_mw, "_handle_memory_set", _raise)

    with pytest.raises(HTTPException):
        await write_mod.handle_memory_set(_input())

    assert counted == ["error"]
    assert counted[0] != "rejected", (
        "an infrastructure failure must not be labelled the same as a pinned-row refusal"
    )


@pytest.mark.asyncio
async def test_non_dict_detail_does_not_break_counting(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    """FastAPI allows a bare string detail; the mapping must tolerate it."""

    async def _raise(_input: MemorySetInput, **_: Any) -> None:
        raise HTTPException(status_code=500, detail="boom")

    monkeypatch.setattr(_mw, "_handle_memory_set", _raise)

    with pytest.raises(HTTPException):
        await write_mod.handle_memory_set(_input())

    assert counted == ["error"]


@pytest.mark.asyncio
async def test_success_is_counted_once_by_the_inner_handler_only(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    """The boundary must not double-count a served write.

    Successful shapes are counted inside `_handle_memory_set`, where the
    conflict verdict is known; the wrapper only counts refusals.
    """
    sentinel = SimpleNamespace(noop=True)  # stores nothing, so no namespace flag

    async def _ok(_input: MemorySetInput, **_: Any) -> Any:
        return sentinel

    monkeypatch.setattr(_mw, "_handle_memory_set", _ok)

    out = await write_mod.handle_memory_set(_input())

    assert out is sentinel
    assert counted == []


@pytest.mark.asyncio
async def test_infrastructure_failure_is_counted_as_error_and_still_raises(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    """A ClickHouse failure must reach the panel as `error`, not as silence.

    Nothing in the memory.set callee graph raises HTTPException for an infrastructure
    fault — server/core/ch.py raises driver exceptions or a bare RuntimeError, and
    the repository modules raise no HTTPException at all, so without this a CH
    outage would increment nothing. The exception must still
    propagate untouched; this is an accounting hook, not error handling.
    """

    async def _boom(_input: MemorySetInput, **_: Any) -> None:
        raise RuntimeError("clickhouse exploded")

    monkeypatch.setattr(_mw, "_handle_memory_set", _boom)

    with pytest.raises(RuntimeError, match="clickhouse exploded"):
        await write_mod.handle_memory_set(_input())

    assert counted == ["error"]


@pytest.mark.asyncio
async def test_unmapped_4xx_is_a_refusal_not_an_infrastructure_error(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    """An unmapped 4xx is still a caller/policy refusal.

    Classifying on the error `code` alone would label every unmapped 4xx
    `error`, pointing the operator at infrastructure for a policy problem. Classify on the
    STATUS instead.
    """

    async def _raise(_input: MemorySetInput, **_: Any) -> None:
        raise HTTPException(status_code=403, detail={"code": "SOME_POLICY_GATE"})

    monkeypatch.setattr(_mw, "_handle_memory_set", _raise)

    with pytest.raises(HTTPException):
        await write_mod.handle_memory_set(_input())

    assert counted == ["rejected"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (ValidationError("refused", reason="label_too_wide"), "rejected"),
        (BackendUnavailableError("down", retry_after_s=5), "error"),
    ],
    ids=["4xx", "5xx"],
)
async def test_a_loom_error_is_classified_on_its_status(
    monkeypatch: pytest.MonkeyPatch,
    counted: list[str],
    error: LoomServerError,
    expected: str,
) -> None:
    """A refusal raised as a Loom error (a write label's, for one) is counted as an
    HTTPException with its status would be."""

    async def _raise(_input: MemorySetInput, **_: Any) -> None:
        raise error

    monkeypatch.setattr(_mw, "_handle_memory_set", _raise)

    with pytest.raises(LoomServerError):
        await write_mod.handle_memory_set(_input())

    assert counted == [expected]


def test_every_mapped_code_is_actually_raised_by_the_handler() -> None:
    """Guard against the mapping drifting away from the code it describes.

    A mapping entry for a code the handler never raises is dead weight, and the
    reverse — a raised code with no entry — is an uncounted refusal.
    """
    import inspect
    import re

    from server.memory.app import blacklist_guard as bl

    # BLACKLISTED is raised by `enforce_on_insert`, which the handler awaits, and
    # PRECONDITION_FAILED and PINNED_CONFLICT by `stale_hash_refusal` and
    # `pinned_refusal`, which it raises: the set of reachable codes spans those too, not
    # only the handler.
    from server.memory.app import write as _memory_write
    from server.memory.app.pin_guard import pinned_refusal
    from server.memory.domain.resolved_head import stale_hash_refusal

    src = (
        inspect.getsource(_memory_write)
        + inspect.getsource(bl)
        + inspect.getsource(stale_hash_refusal)
        + inspect.getsource(pinned_refusal)
    )
    raised = set(re.findall(r'"code":\s*"([A-Z_]+)"', src))
    mapped = set(_mw._WRITE_OUTCOME_BY_ERROR_CODE)

    assert mapped <= raised, f"mapped but never raised: {sorted(mapped - raised)}"


def _row_id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _peer(n: int, *, pinned: bool = False) -> ConflictPeer:
    return ConflictPeer(
        memory_id=_row_id(n), memory_key=f"peer_{n}", similarity=0.9, pinned=pinned, canonical=""
    )


# What the store holds before the batch, by key: (row id, value, pinned).
_HELD = {
    "revised": (_row_id(1), "The dog is Biscuit.", 0),
    "restated": (_row_id(2), "The deploy window is Tuesday.", 0),
    "held_by_a_pin": (_row_id(3), "The favorite color is blue.", 1),
}
# The batch, in order: key -> the value it sends.
_SENT = {
    "fresh": "The office is in Lisbon.",
    "revised": "The dog is Bowie.",
    "restated": "The deploy window is Tuesday.",
    "held_by_a_pin": "The favorite color is green.",
    "merged": "The cat is Miso.",
    "near_copy": "The cat's name is Miso.",
    "disputed": "The cat is Mochi.",
    "beside_a_pin": "The cat is Momo.",
}
# The conflict verdict of each row the batch builds that meets one.
_VERDICTS = {
    "merged": ConflictResult(verdict="merge", peers=[_peer(4)], existing_memory_id=_row_id(4)),
    "near_copy": ConflictResult(verdict="duplicate", peers=[_peer(5)], duplicate_of_id=_row_id(5)),
    "disputed": ConflictResult(verdict="conflict", peers=[_peer(6)]),
    "beside_a_pin": ConflictResult(
        verdict="rejected", peers=[_peer(7, pinned=True)], pinned_blocker_id=_row_id(7)
    ),
}


async def _batch(monkeypatch: pytest.MonkeyPatch, *, mark: str) -> Any:
    """Write `_SENT` over `_HELD` as one batch whose rows meet `_VERDICTS`; a conflict
    mark comes to `mark` once the rows are in."""
    stored = [
        {
            "memory_key": key,
            "memory_id": memory_id,
            "content_sha256": sha256_value(value),
            "pinned": pinned,
            "created_at": datetime(2025, 1, 2, 3, 4, 5),
        }
        for key, (memory_id, value, pinned) in _HELD.items()
    ]
    wire_stubs(monkeypatch, StubCH(lookup_rows=stored), BatchEmbedder(), [])
    no_delete_in_flight(monkeypatch)

    async def verdicts(_input: Any, rows: list[dict[str, Any]], *_a: Any, **_k: Any) -> Any:
        return {
            i: _VERDICTS[row["memory_key"]]
            for i, row in enumerate(rows)
            if row["memory_key"] in _VERDICTS
        }

    async def marked(**_k: Any) -> str:
        return mark

    monkeypatch.setattr(bulk_set, "_bulk_conflict_verdicts", verdicts)
    monkeypatch.setattr(conflicts, "mark_peers_conflicted", marked)
    return await bulk_set.handle_memory_bulk_set(
        MemoryBulkSetInput(
            org="test",
            namespace="personal",
            agent="cursor",
            user_id="u",
            session_id="s",
            entries=[_BulkSetEntry(memory_key=k, value=v) for k, v in _SENT.items()],
        ),
        reinforce=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mark", "disputed"),
    [("conflict", "conflicted"), ("clear", "created")],
    ids=["marked", "clear"],
)
async def test_a_batch_counts_each_entry_once_under_the_outcome_of_its_answer(
    monkeypatch: pytest.MonkeyPatch, counted: list[str], mark: str, disputed: str
) -> None:
    """Each entry of a batch ticks the outcome a `memory.set` that waits for its verdict
    counts for the same answer: one that stored no row (a merge, a pinned peer's
    rejection) is no `created`, and a conflict counts `conflicted` only once its mark
    landed."""
    out = await _batch(monkeypatch, mark=mark)
    assert {r.memory_key: (bool(r.version), r.conflict_verdict) for r in out.written} == {
        "fresh": (True, ""),
        "revised": (True, ""),
        "restated": (False, ""),
        "held_by_a_pin": (False, "pinned"),
        "merged": (False, "merge"),
        "near_copy": (True, "duplicate"),
        "disputed": (True, mark),
        "beside_a_pin": (False, "rejected"),
    }
    expected = ["created", "updated", "unchanged", "rejected", "merged", "duplicate", disputed]
    assert Counter(counted) == Counter([*expected, "rejected"])


@pytest.mark.asyncio
async def test_a_batch_whose_settle_raises_counts_each_entry_once_as_stamped_before_it(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    """The count stands beside the audit row: a batch whose verdicts fail to settle still
    ticks once per entry, under the verdict each held before the settle, so a conflict
    whose mark was never tried counts `conflicted`."""

    async def failing(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the settle failed")

    monkeypatch.setattr(bulk_set, "_bulk_settle_verdicts", failing)
    with pytest.raises(RuntimeError, match="the settle failed"):
        await _batch(monkeypatch, mark="clear")
    expected = ["created", "updated", "unchanged", "rejected", "merged", "duplicate", "conflicted"]
    assert Counter(counted) == Counter([*expected, "rejected"])


@pytest.mark.asyncio
async def test_a_row_a_refused_retirement_flags_counts_under_its_verdict(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    """A row an older row of its key outranks is flagged beside it: the batch lists its key
    `conflicted` while its verdict is not `conflict`, and it counts under that verdict, as
    `created`, `updated` or `duplicate`."""
    outranked = ["fresh", "near_copy", "revised"]

    async def refused(*, new_rows: list[dict[str, Any]], flagged: set[str], **_k: Any) -> int:
        flagged |= {str(r["memory_id"]) for r in new_rows if r["memory_key"] in outranked}
        return 0

    monkeypatch.setattr(key_supersession, "supersede_same_key_rows", refused)
    out = await _batch(monkeypatch, mark="clear")
    assert out.conflicted == outranked
    verdicts = {r.memory_key: r.conflict_verdict for r in out.written}
    assert [verdicts[key] for key in outranked] == ["", "duplicate", ""]
    expected = ["created", "updated", "unchanged", "rejected", "merged", "duplicate", "created"]
    assert Counter(counted) == Counter([*expected, "rejected"])


# The text of the second entry of each batch of two below, and its hash.
_STANDUP = "The standup is at ten."
_STANDUP_SHA = sha256_value(_STANDUP)


class _KeeperCH(StubCH):
    """A store where another key of the writer, from an earlier session, holds the bytes
    of `_STANDUP`."""

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        if "content_sha256 IN" not in sql:
            return await super().query_all(sql, params)
        keeper = {"memory_key": "keeper", "memory_id": _row_id(8), "head_tags": []}
        return [keeper | {"namespace": "personal", "session_id": "s-old", "head_sha": _STANDUP_SHA}]


# What sets up one case of a batch of two: the store it meets and the stand-ins it runs
# under. It is handed the batch, to mark it.
_Arrange = Callable[[pytest.MonkeyPatch, MemoryBulkSetInput], None]


def _stubbed(monkeypatch: pytest.MonkeyPatch, ch: StubCH | None = None) -> None:
    """The batch path's stand-ins over the store `ch`, an empty one by default."""
    wire_stubs(monkeypatch, ch or StubCH(), BatchEmbedder(), [])
    no_delete_in_flight(monkeypatch)


def _folded(monkeypatch: pytest.MonkeyPatch, _batch: MemoryBulkSetInput) -> None:
    """Another key of the writer holds the entry's bytes: the entry folds into that row."""
    _stubbed(monkeypatch, _KeeperCH())


def _blacklisted(monkeypatch: pytest.MonkeyPatch, _batch: MemoryBulkSetInput) -> None:
    """A pattern of the namespace matches the entry's text."""

    async def find_match(*, org: str, namespace: str, value: str, **_k: Any) -> Any:
        if _STANDUP not in value:
            return None
        return blacklist_guard.BlacklistPattern(
            "p1", org, namespace, "standup", "substring", "namespace", ""
        )

    _stubbed(monkeypatch)
    monkeypatch.setattr(blacklist_guard, "find_match", find_match)


def _protected(monkeypatch: pytest.MonkeyPatch, _batch: MemoryBulkSetInput) -> None:
    """A person's pin holds the entry's key, in a namespace where only people change one."""
    pinned = {"memory_key": "standup", "memory_id": _row_id(9), "pinned": 1}
    held = [pinned | {"content_sha256": sha256_value("The standup is at nine.")}]

    async def people_only(_ch: Any, _org: str, namespaces: Any) -> dict[str, NamespaceRules]:
        return dict.fromkeys(namespaces, NamespaceRules("", protection.PEOPLE))

    _stubbed(monkeypatch, StubCH(held))
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _self: True)
    monkeypatch.setattr(review_gate, "read", people_only)
    monkeypatch.setattr(protection_gate, "_own_call", lambda: False)


def _held_by_a_suite(monkeypatch: pytest.MonkeyPatch, _batch: MemoryBulkSetInput) -> None:
    """A suite the namespace requires failed for the entry's key."""

    async def suites(org: str, namespace: str, pairs: Any, _ch: Any) -> SuiteAnswer:
        asked = [(org, namespace, key, sha) for key, sha in pairs]
        failed = Check("standups", 3, "failed", passed=1, failed=2)
        return SuiteAnswer(
            answered=frozenset(asked), checks={k: failed for k in asked if k[2] == "standup"}
        )

    _stubbed(monkeypatch)
    monkeypatch.setattr(suite_gate, "_reader", suites)


def _dropped_in_review_before(monkeypatch: pytest.MonkeyPatch, batch: MemoryBulkSetInput) -> None:
    """The batch is a capture its writer reviews, who dropped the entry's text before."""

    async def dropped_before(_ch: Any, _input: Any, shas: list[str]) -> set[str]:
        return {_STANDUP_SHA} & set(shas)

    async def no_facts(*_a: Any, **_k: Any) -> set[str]:
        return set()

    _stubbed(monkeypatch)
    batch._propose = True
    monkeypatch.setattr(capture_review, "rejected_before", dropped_before)
    monkeypatch.setattr("server.memory.store.keys_holding_facts", no_facts)


async def _batch_of_two(monkeypatch: pytest.MonkeyPatch, arrange: _Arrange) -> Any:
    """Write a new key and `_STANDUP` as one batch, over the store and the stand-ins
    `arrange` sets for it."""
    batch = MemoryBulkSetInput(
        org="test",
        namespace="personal",
        agent="cursor",
        user_id="u",
        session_id="s",
        entries=[
            _BulkSetEntry(memory_key="fresh", value="The office is in Lisbon."),
            _BulkSetEntry(memory_key="standup", value=_STANDUP),
        ],
    )
    arrange(monkeypatch, batch)
    return await bulk_set.handle_memory_bulk_set(batch, reinforce=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "verdict", "outcome"),
    [
        (_folded, "", "deduplicated"),
        (_blacklisted, BLACKLISTED, "blacklisted"),
        (_protected, PROTECTED, "protected"),
        pytest.param(_held_by_a_suite, CHECKS_REQUIRED, "rejected", marks=pytest.mark.suite_gate),
        (_dropped_in_review_before, REJECTED_BEFORE, "rejected"),
    ],
    ids=["folded", "blacklisted", "protected", "held by a suite", "dropped in review before"],
)
async def test_an_entry_a_batch_leaves_out_counts_the_outcome_of_its_answer(
    monkeypatch: pytest.MonkeyPatch,
    counted: list[str],
    arrange: _Arrange,
    verdict: str,
    outcome: str,
) -> None:
    """An entry the handler answers without writing it ticks once, beside the entry the
    batch wrote: under `deduplicated` for one folded into the row that holds its bytes,
    and under what `memory.set` counts for a refusal."""
    out = await _batch_of_two(monkeypatch, arrange)
    fresh, left_out = out.written
    assert (fresh.memory_key, bool(fresh.version)) == ("fresh", True)
    assert (left_out.memory_key, left_out.version, left_out.conflict_verdict) == (
        "standup",
        0,
        verdict,
    )
    assert out.identity_duplicates == ({"standup": "keeper"} if verdict == "" else {})
    assert counted == ["created", outcome]


def _over_its_char_limit(monkeypatch: pytest.MonkeyPatch, batch: MemoryBulkSetInput) -> None:
    """The second entry's value is longer than the `char_limit` it carries."""
    _stubbed(monkeypatch)
    batch.entries[1].char_limit = len(_STANDUP) - 1


def _over_the_orgs_quota(monkeypatch: pytest.MonkeyPatch, _batch: MemoryBulkSetInput) -> None:
    """The org holds as many memories as its limit."""

    async def refuse(_org: str, unit: str, n: int, **_k: Any) -> None:
        raise QuotaExceededError(unit, 10, 10, n, "2025-01-02T03:04:05+00:00")

    _stubbed(monkeypatch)
    monkeypatch.setattr(org_quota, "refuse", refuse)


class _LookupDownCH(StubCH):
    """A store whose read of a batch's live rows fails."""

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        if "FROM loom.memory FINAL" in sql and "PREWHERE (org, namespace" in sql:
            raise RuntimeError("the store is down")
        return await super().query_all(sql, params)


def _lookup_down(monkeypatch: pytest.MonkeyPatch, _batch: MemoryBulkSetInput) -> None:
    """The read of the keys' live rows fails: a 503 ends the call."""
    _stubbed(monkeypatch, _LookupDownCH())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "status", "code"),
    [
        (_over_its_char_limit, 422, "CHAR_LIMIT_EXCEEDED"),
        (_over_the_orgs_quota, 409, "QUOTA_EXCEEDED"),
        (_lookup_down, 503, "BACKEND_UNAVAILABLE"),
    ],
    ids=["over its char_limit", "over the org's quota", "lookup down"],
)
async def test_a_batch_that_fails_before_its_count_counts_no_entry(
    monkeypatch: pytest.MonkeyPatch, counted: list[str], arrange: _Arrange, status: int, code: str
) -> None:
    """A refusal of the whole call, or a 5xx that ends it, comes before the batch counts:
    no entry ticks and none is written, where `memory.set` counts `too_large`, `rejected`
    or `error` for the same answer."""
    with pytest.raises((HTTPException, LoomServerError)) as raised:
        await _batch_of_two(monkeypatch, arrange)
    e = raised.value
    detail = e.detail if isinstance(e, HTTPException) else e.to_detail()
    assert (e.status_code, detail["code"]) == (status, code)
    assert bulk_set.get_client().insert_calls == []
    assert counted == []


@pytest.mark.asyncio
async def test_a_batch_with_no_row_to_insert_counts_when_a_later_step_fails(
    monkeypatch: pytest.MonkeyPatch, counted: list[str]
) -> None:
    """Fails when a batch that refused every entry counts none, since it stored no row,
    once a step after its insert raises."""

    def all_blacklisted(monkeypatch: pytest.MonkeyPatch, batch: MemoryBulkSetInput) -> None:
        _blacklisted(monkeypatch, batch)
        del batch.entries[0]

    async def failing(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("the graph write failed")

    monkeypatch.setattr(bulk_set, "_drop_undeclared_of_rows_made_high", failing)
    with pytest.raises(RuntimeError, match="the graph write failed"):
        await _batch_of_two(monkeypatch, all_blacklisted)
    assert counted == ["blacklisted"]


def _answered(
    *results: tuple[str, int, str], held: tuple[str, ...] = (), folded: tuple[str, ...] = ()
) -> bulk_rows._BulkWriteState:
    """A batch's state once its entries are answered `results` ((key, version, verdict)
    each), over the live keys `held`, the keys `folded` each into another row of its bytes."""
    state = bulk_rows._BulkWriteState()
    state.existing_ids = {key: f"id-{key}" for key in held}
    state.identity_duplicates = {key: "keeper" for key in folded}
    state.results = [
        _BulkSetResult(memory_key=key, version=version, conflict_verdict=verdict)
        for key, version, verdict in results
    ]
    return state


def test_a_refused_entry_counts_what_memory_set_counts_for_the_same_refusal() -> None:
    """Every verdict that refuses an entry has the outcome of memory.set's refusal: the one
    its code maps to, `rejected` for a code it does not map, `protected` for a memory only
    a person changes."""
    by_code = _mw._WRITE_OUTCOME_BY_ERROR_CODE
    refusals = {
        verdict: by_code.get(code, "rejected")
        for code, verdict in bulk_labels._VERDICT_OF_CODE.items()
    }
    refusals |= {
        REJECTED: by_code["PINNED_CONFLICT"],
        UNCHECKED: by_code["BLACKLISTED"],
        PROTECTED: "protected",
        REJECTED_BEFORE: "rejected",
        WRITE_REFUSED: "rejected",
    }
    assert set(refusals) == REFUSED
    state = _answered(*[("k", 0, verdict) for verdict in refusals])
    assert bulk_rows.entry_outcomes(state) == list(refusals.values())


@pytest.mark.parametrize("verdict", ["", "clear", "refines", "duplicate", "conflict"])
@pytest.mark.parametrize("held", [True, False], ids=["revision", "first"])
def test_a_row_a_batch_writes_counts_what_memory_set_counts_for_its_verdict(
    verdict: str, held: bool
) -> None:
    state = _answered(("k", 7, verdict), held=("k",) if held else ())
    canonical = "peer" if verdict == "duplicate" else ""
    assert bulk_rows.entry_outcomes(state) == [
        set_commit._set_write_outcome(canonical, verdict, held)
    ]


@pytest.mark.parametrize(
    ("results", "folded", "expected"),
    [
        ([("k", 1, ""), ("k", 2, "")], (), ["created", "updated"]),
        ([("k", 1, "duplicate"), ("k", 2, "clear")], (), ["duplicate", "updated"]),
        # A merge stores no version: the entry after it writes the key's first.
        ([("k", 0, "merge"), ("k", 1, "")], (), ["merged", "created"]),
        ([("k", 0, "merge"), ("k", 0, "merge")], (), ["merged", "merged"]),
        ([("k", 1, ""), ("k", 0, "")], (), ["created", "unchanged"]),
        ([("k", 0, ""), ("k", 0, "")], ("k",), ["deduplicated", "deduplicated"]),
        # Once the batch wrote the key, an entry that writes nothing restates that row.
        (
            [("k", 0, ""), ("k", 1, ""), ("k", 0, "")],
            ("k",),
            ["deduplicated", "created", "unchanged"],
        ),
    ],
    ids=[
        "written twice",
        "after a duplicate",
        "after a merge",
        "merge repeated",
        "restated",
        "folded twice",
        "folded then written",
    ],
)
def test_each_entry_of_a_key_sent_more_than_once_has_its_own_outcome(
    results: list[tuple[str, int, str]], folded: tuple[str, ...], expected: list[str]
) -> None:
    assert bulk_rows.entry_outcomes(_answered(*results, folded=folded)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["strict_append", "review"])
async def test_an_append_and_a_batch_of_proposals_count_their_entries_once(
    monkeypatch: pytest.MonkeyPatch, counted: list[str], kind: str
) -> None:
    """The two kinds of batch that settle no row but their own tick once per entry."""

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    for name in (
        "write_entity_vectors",
        "write_entity_edges",
        "write_entity_triples",
        "write_derived_facts",
        "_bulk_audit",
    ):
        monkeypatch.setattr(bulk_set, name, nothing)
    state = _answered(("k", 1, ""), ("held", 0, "review_required"))
    setattr(state, kind, True)
    write = MemoryBulkSetInput(
        org="o",
        namespace="n",
        agent="a",
        entries=[{"memory_key": "k", "value": "v"}, {"memory_key": "held", "value": "w"}],
    )
    clock = SimpleNamespace(mark=lambda _stage: None)
    await bulk_set._bulk_follow_ups(None, write, state, BulkVerdictPlan(), None, {}, [], clock)
    assert counted == ["created", "rejected"]


_ROOT = Path(__file__).resolve().parents[2]
_COUNTER = "loom.memory.writes"


def _counted_outcomes() -> set[str]:
    """Every outcome the write paths count, read from the code that decides it: the
    boundary's map and its fallback, the outcome of a row memory.set stores, and the
    batch path's outcome of each answer an entry can get."""
    stored = {
        set_commit._set_write_outcome(canonical, verdict, held)
        for canonical in ("", "peer")
        for verdict in ("clear", "conflict")
        for held in (True, False)
    }
    answers = [("folded", 0, ""), ("k", 0, ""), ("k", 1, ""), ("k", 2, ""), ("k", 0, "merge")]
    answers += [("k", 3, "duplicate"), ("k", 4, "conflict")]
    answers += [("k", 0, verdict) for verdict in sorted(REFUSED)]
    batch = bulk_rows.entry_outcomes(_answered(*answers, folded=("folded",)))
    boundary = {*_mw._WRITE_OUTCOME_BY_ERROR_CODE.values(), _mw._WRITE_OUTCOME_UNMAPPED}
    return stored | set(batch) | boundary


# The two functions an outcome is handed to: the counter and the wrapper the handlers call.
_COUNTERS = ("record_memory_write", "count_write")
# Two of the functions that pick the outcome a caller counts from a variable: the ones
# the scan reads (`_literal_outcomes` says which outcomes are out of its reach).
_DECIDERS = (set_commit._set_write_outcome, bulk_rows.entry_outcomes)
# What binds or returns a value: the statements of a function that can name an outcome.
_BINDS = ast.Return | ast.Assign | ast.AnnAssign | ast.AugAssign | ast.NamedExpr


def _strings(*nodes: ast.AST | None) -> set[str]:
    """The string literals under `nodes`, the fixed parts of an f-string included, except
    those under a comparison."""
    found: set[str] = set()
    todo = [node for node in nodes if node is not None]
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            found.add(node.value)
        elif not isinstance(node, ast.Compare):
            todo.extend(ast.iter_child_nodes(node))
    return found


def _handed(call: ast.Call) -> list[ast.expr]:
    """What `call` is handed, by place and by name."""
    return [*call.args, *(k.value for k in call.keywords)]


def _calls(tree: ast.AST) -> list[ast.Call]:
    """Every call under `tree`."""
    return [n for n in ast.walk(tree) if isinstance(n, ast.Call)]


def _parsed(function: Any) -> ast.AST:
    """The source of `function`, parsed."""
    return ast.parse(inspect.getsource(function))


def _decided(function: ast.AST) -> set[str]:
    """The literals (`_strings`) the function parsed as `function` names where it picks an
    outcome. Read: every literal under the value of a node of `_BINDS`, a call's arguments
    and a subscript's key under it included, and every literal handed to a method of a
    bare name that stands under a value the function returns (the list an `append` fills).
    Nothing else is read: no literal handed to any other call that stands outside the
    value of a node of `_BINDS` (a log line, an error's text, the name an unbound
    `getattr` takes), none a `for` statement runs over, no parameter's default, and none a
    `yield` statement gives. A literal handed to a counter is read by the module's walk
    (`_counted`)."""
    nodes = list(ast.walk(function))
    values = [n.value for n in nodes if isinstance(n, ast.Return) and n.value is not None]
    returned = {n.id for value in values for n in ast.walk(value) if isinstance(n, ast.Name)}
    found = _strings(*(n.value for n in nodes if isinstance(n, _BINDS)))
    for call in _calls(function):
        on = call.func.value if isinstance(call.func, ast.Attribute) else None
        if isinstance(on, ast.Name) and on.id in returned:
            found |= _strings(*_handed(call))
    return found


def _counts(called: ast.expr, names: Collection[str]) -> bool:
    """Whether a call of `called` counts what it is handed: a bare name of `names`, or an
    attribute named as one of `_COUNTERS` (`metrics.record_memory_write`). A wrapper or an
    alias called as an attribute or a method is none."""
    if isinstance(called, ast.Name):
        return called.id in names
    return isinstance(called, ast.Attribute) and called.attr in _COUNTERS


def _wrappers(module: ast.Module, counters: Collection[str]) -> set[str]:
    """The names of the functions of `module`, methods and nested functions included,
    under which a counter (`_counts` of `counters`) is handed the bare name of one of the
    function's own parameters, as the handler's `count` does: a call of such a name counts
    every argument it is handed, a second string parameter's too. Not found: a wrapper
    that hands its parameter on inside an expression or to another wrapper, a `lambda`, a
    `partial`, and a wrapper another module defines. Found in error: a function whose
    nested function hands a counter a parameter named as one of its own."""
    found = set()
    for node in ast.walk(module):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            own = {a.arg for a in ast.walk(node.args) if isinstance(a, ast.arg)}
            handed = [v for c in _calls(node) if _counts(c.func, counters) for v in _handed(c)]
            if any(isinstance(v, ast.Name) and v.id in own for v in handed):
                found.add(node.name)
    return found


def _counter_names(module: ast.Module) -> set[str]:
    """The bare names a call of which counts in `module`: `_COUNTERS`, each name the
    module imports one of them under (`from … import count_write as tick`) and its
    wrappers (`_wrappers`). A name bound to a counter any other way (`tick = count_write`)
    is none."""
    imports = [n for n in ast.walk(module) if isinstance(n, ast.ImportFrom)]
    aliases = {a.asname for i in imports for a in i.names if a.name in _COUNTERS and a.asname}
    names = {*_COUNTERS, *aliases}
    return names | _wrappers(module, names)


def _counted(module: ast.Module) -> set[str]:
    """The literals (`_strings`) `module` hands to a call that counts (`_counts` of its
    `_counter_names`)."""
    names = _counter_names(module)
    return _strings(*(v for c in _calls(module) if _counts(c.func, names) for v in _handed(c)))


@functools.cache
def _handed_to_a_counter() -> dict[str, frozenset[str]]:
    """By module of `server/` that git tracks and whose text names one of `_COUNTERS`: the
    literals it counts (`_counted`). A module that calls only a wrapper another module
    defines names none of them, and is not read."""
    found: dict[str, frozenset[str]] = {}
    for rel in tracked("server"):
        source = (_ROOT / rel).read_text(encoding="utf-8") if rel.endswith(".py") else ""
        if any(name in source for name in _COUNTERS):
            found[rel] = frozenset(_counted(ast.parse(source)))
    return found


def _literal_outcomes() -> set[str]:
    """Every outcome the server names as a literal where one is counted: handed to a
    counter (`_handed_to_a_counter`), named by a function that picks one (`_decided` of
    `_DECIDERS`), or a value of the batch path's two maps. Out of its reach: an outcome a
    variable carries to a counter from any other function, and the sites the docstrings of
    `_strings`, `_decided`, `_counts`, `_wrappers` and `_counter_names` say are not read."""
    maps = {*bulk_rows._VERDICT_OUTCOMES.values(), *bulk_rows._REFUSAL_OUTCOMES.values()}
    decided = [_decided(_parsed(decides)) for decides in _DECIDERS]
    return maps.union(*_handed_to_a_counter().values(), *decided)


def _instrument_description(name: str) -> str:
    """The description `observability/metrics` creates the instrument `name` with."""
    tree = ast.parse(inspect.getsource(metrics._init_memory_instruments))
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            given = {keyword.arg: keyword.value for keyword in node.keywords}
            named = given.get("name")
            if isinstance(named, ast.Constant) and named.value == name:
                return str(ast.literal_eval(given["description"]))
    raise AssertionError(f"observability/metrics creates no instrument {name}")


def _listed_outcomes(where: str) -> list[str]:
    """The outcomes one of the four lists of them names, in its order."""
    if where == "deploy/hyperdx_dashboards.md":
        table = (_ROOT / where).read_text(encoding="utf-8").split("\n| Outcome ", 1)[1]
        return re.findall(r"^\| `([a-z_]+)`", table.split("\n\n", 1)[0], re.M)
    if where == "docs/features/observability/telemetry.md":
        rows = (_ROOT / where).read_text(encoding="utf-8").splitlines()
        (row,) = [line for line in rows if line.startswith(f"| `{_COUNTER}`")]
        return re.split(r",\s*", row.split("write outcomes: ", 1)[1].split(";", 1)[0])
    if where == "the instrument description":
        described = _instrument_description(_COUNTER)
        return described[described.index("(") + 1 : described.rindex(")")].split("/")
    enum = (set_commit.count_write.__doc__ or "").split("bounded enum:", 1)[1]
    lines = [line for line in enum.split("Keep this list", 1)[0].splitlines() if line.strip()]
    # Each line: the kind of outcome, its names between slashes, a note in brackets.
    named = [re.sub(r"\(.*", "", line).split(None, 1)[1] for line in lines]
    return [name.strip() for names in named for name in names.split("/")]


@pytest.mark.parametrize(
    "where",
    [
        "deploy/hyperdx_dashboards.md",
        "docs/features/observability/telemetry.md",
        "the instrument description",
        "the docstring of count_write",
    ],
)
def test_each_list_of_the_outcomes_names_what_the_code_counts(where: str) -> None:
    """A dashboard filter is built from any of the four lists: each names every outcome
    the write paths count, once, and no other, and the server names no literal outside
    them where it counts an outcome (`_literal_outcomes`)."""
    counted = _counted_outcomes()
    assert _literal_outcomes() <= counted
    assert sorted(_listed_outcomes(where)) == sorted(counted)


def test_the_outcome_scan_reads_the_sites_it_is_known_to_hold() -> None:
    """A scan that reads nothing names no literal outside the lists. Each of its walks,
    apart from the maps' values, finds an outcome known to stand at a site of its kind:
    one handed to the handler's wrapper, one handed to `count_write`, and one each of
    `_DECIDERS` names."""
    handed = _handed_to_a_counter()
    assert "protected" in handed.get("server/memory/app/write.py", ())
    assert "error" in handed.get("server/memory/app/kind_records.py", ())
    assert "conflicted" in _decided(_parsed(set_commit._set_write_outcome))
    assert {"rejected", "deduplicated"} <= _decided(_parsed(bulk_rows.entry_outcomes))


# A module as the scan reads one. Each literal says where it stands; none is an outcome.
_SAMPLE = """
from server.memory.app.set_commit import count_write as tick


def tally(outcome):
    tick(outcome)


def handler(log, metrics):
    tally("to a wrapper of a counter imported under another name")
    tick("to a counter imported under another name")
    tick(outcome="by name")
    metrics.record_memory_write("to a counter called as an attribute")
    log.warning("a log line")


def picks(log, state, verdict):
    outcomes = []
    outcome: str = "bound with an annotation"
    outcome += "bound in place"
    if verdict == "compared":
        raise ValueError("an error's text")
    if kept := "bound in an expression":
        outcomes.append(kept)
    log.info("a log line", getattr(state, "an attribute's name", None))
    outcomes.append("appended" if verdict == "compared in an argument" else outcome)
    return outcomes
"""


def test_the_outcome_scan_reads_each_kind_of_site_of_a_sample_module() -> None:
    """Fails when the scan stops reading a kind of site that names an outcome (a wrapper
    of a counter imported under another name, such a counter, an argument handed by name,
    a counter called as an attribute, a bind with an annotation, in place and in an
    expression, an `append` to the list returned), or reads a literal that names none (a
    log line, an error's text, the name an unbound `getattr` takes, a compared value)."""
    module = ast.parse(_SAMPLE)
    (picks,) = [n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == "picks"]
    assert _counted(module) == {
        "to a wrapper of a counter imported under another name",
        "to a counter imported under another name",
        "by name",
        "to a counter called as an attribute",
    }
    assert _decided(picks) == {
        "bound with an annotation",
        "bound in place",
        "bound in an expression",
        "appended",
    }


def test_the_page_names_each_refusal_code_the_write_paths_map() -> None:
    """The per-namespace query tells a refusal by its error code: the page names every
    code `memory.set` maps to an outcome and a batch maps to an entry's verdict."""
    page = " ".join((_ROOT / "deploy/hyperdx_dashboards.md").read_text(encoding="utf-8").split())
    named = page.split("a refusal by its error code (", 1)[1].split(")", 1)[0]
    mapped = {*_mw._WRITE_OUTCOME_BY_ERROR_CODE, *bulk_labels._VERDICT_OF_CODE}
    assert mapped <= set(re.findall(r"`([A-Z_]+)`", named))
