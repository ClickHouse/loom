"""`memory.set` must count a write outcome for every terminal shape.

A terminal raise the counter misses (422 CHAR_LIMIT_EXCEEDED, 422 BLACKLISTED,
409 PRECONDITION_FAILED) would make a namespace whose writes are all refused
emit nothing and look identical on the dashboard to one receiving no traffic —
the exact confusion the counter exists to remove.

These tests pin the boundary mapping rather than the whole write path: the
handler derives the refusal outcome once from the raised `HTTPException` or Loom error,
so this is where a newly-added refusal branch either gets counted or silently
does not.

A batch write counts each entry once, under the outcome `memory.set` counts for the
same verdict or refusal.
"""

from __future__ import annotations

import ast
import inspect
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

import server.memory.app.write as _mw
from server.core.errors import BackendUnavailableError, LoomServerError, ValidationError
from server.core.hashing import sha256_value
from server.memory.api.models_bulk import (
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
from server.memory.app import bulk_labels, bulk_rows, bulk_set, conflicts, set_commit
from server.memory.app import write as write_mod
from server.memory.app.bulk_verdicts import BulkVerdictPlan
from server.memory.domain.conflicts import ConflictPeer, ConflictResult
from server.observability import metrics
from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs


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
    """Each entry of a batch ticks the outcome `memory.set` counts for the same answer:
    one that stored no row (a merge, a pinned peer's rejection) is no `created`, and a
    conflict counts `conflicted` only once its mark landed."""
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


def _literal_outcomes() -> set[str]:
    """The outcomes the memory handlers hand the counter as a literal."""
    found: set[str] = set()
    for path in Path(set_commit.__file__).parent.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "count_write" in source:
            found |= set(re.findall(r'(?<![.\w])count(?:_write)?\(\s*"([a-z_]+)"', source))
    return found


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
    the write paths count, once, and no other, and no handler counts a literal outside
    them."""
    counted = _counted_outcomes()
    assert _literal_outcomes() <= counted
    assert sorted(_listed_outcomes(where)) == sorted(counted)
