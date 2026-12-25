"""A recheck time flags a fact instead of expiring it.

`server/memory/domain/recheck.py` decides what each version writes: a write's own field
sets the time, a confirmation (a restatement or new value, an attestation) moves a
cadence forward and drops a passed one-off date, and every other version carries both
columns. A read derives `recheck_due` against its clock, and a due row's guidance is
`recheck_source`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from server.auth import authz
from server.auth.context import set_current_auth
from server.core import pg
from server.memory.api.models_crud import (
    MemorySetInput,
    MemoryUpdateByIdInput,
    MemoryUpdateInput,
    MemoryVerifyInput,
)
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app import for_file
from server.memory.app import update as mu
from server.memory.app import verify as mv
from server.memory.app import write as mw
from server.memory.app.ask.reader_render import reader_block
from server.memory.app.ask.rendering import _memory_line
from server.memory.app.ask.result import cited_rows, due_keys
from server.memory.app.bulk_rows import _BulkWriteState, _full_version_row
from server.memory.app.consolidate import _consolidation_canonical_row
from server.memory.domain import code_change, recheck
from server.memory.domain.evidence_pack import EvidenceItem, _line
from server.memory.domain.recheck import MAX_RECHECK_SECONDS, next_columns, state
from server.memory.domain.search_types import SHARED_AGENT
from server.memory.domain.use_guidance import (
    at_code_state,
    guidance_for_row,
    recheck_due,
    with_dispute,
)
from server.memory.domain.worklist import KINDS
from server.memory.store import MEMORY_PERSISTED_COLS, MemoryRow
from server.memory.store.worklist import KIND_SQL
from server.transport.lean_results import lean
from server.transport.mcp_tools import _memory_section_lines
from tests.unit.test_memory_verify import _row, _token, _wire

_NOW = datetime(2026, 9, 11, 12, 0, 0)
_WEEK = 7 * 86_400


@pytest.fixture(autouse=True)
def _guidance_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guidance reads the recheck time against `_NOW`."""
    from server.memory.domain import use_guidance

    monkeypatch.setattr(use_guidance, "naive_utc_now", lambda: _NOW)


class _Request:
    """A write's recheck fields, as the three write inputs carry them."""

    def __init__(
        self,
        recheck_at: datetime | None = None,
        recheck_after_seconds: int | None = None,
        clear_recheck: bool = False,
    ) -> None:
        self.recheck_at = recheck_at
        self.recheck_after_seconds = recheck_after_seconds
        self.clear_recheck = clear_recheck


def _columns(at: datetime | None, every: int = 0) -> dict[str, Any]:
    return {"recheck_at": at, "recheck_after_seconds": every}


# ---------------- the rule ----------------


@pytest.mark.parametrize(
    ("row", "request_", "confirmed", "expected"),
    [
        # a first write that names nothing has no recheck time
        (None, None, True, _columns(None)),
        # a cadence is due one cadence from now; with a date, the date is the first
        (
            None,
            _Request(recheck_after_seconds=_WEEK),
            True,
            _columns(_NOW + timedelta(days=7), _WEEK),
        ),
        (
            None,
            _Request(recheck_at=_NOW + timedelta(days=2), recheck_after_seconds=_WEEK),
            True,
            _columns(_NOW + timedelta(days=2), _WEEK),
        ),
        # one date alone replaces a cadence: it is due once
        (
            _row(recheck_at=_NOW + timedelta(days=1), recheck_after_seconds=_WEEK),
            _Request(recheck_at=_NOW - timedelta(days=1)),
            True,
            _columns(_NOW - timedelta(days=1)),
        ),
        # a clear drops both
        (
            _row(recheck_at=_NOW, recheck_after_seconds=_WEEK),
            _Request(clear_recheck=True),
            True,
            _columns(None),
        ),
        # a confirmation moves a cadence forward from now, even when it is not due yet
        (
            _row(recheck_at=_NOW + timedelta(days=3), recheck_after_seconds=_WEEK),
            None,
            True,
            _columns(_NOW + timedelta(days=7), _WEEK),
        ),
        # and keeps a first date the writer set beyond one cadence: never brought forward
        (
            _row(recheck_at=_NOW + timedelta(days=90), recheck_after_seconds=_WEEK),
            None,
            True,
            _columns(_NOW + timedelta(days=90), _WEEK),
        ),
        # a confirmation drops a one-off date that has passed, at the second it is due too
        (_row(recheck_at=_NOW - timedelta(days=1)), None, True, _columns(None)),
        (_row(recheck_at=_NOW), None, True, _columns(None)),
        # and keeps one still ahead
        (
            _row(recheck_at=_NOW + timedelta(days=1)),
            None,
            True,
            _columns(_NOW + timedelta(days=1)),
        ),
        # every other version carries both, a passed date included
        (
            _row(recheck_at=_NOW - timedelta(days=1), recheck_after_seconds=_WEEK),
            None,
            False,
            _columns(_NOW - timedelta(days=1), _WEEK),
        ),
        # a restatement that sends the row's own time back keeps it, a passed one too (the
        # dashboard's tag and expiry changes)
        (
            _row(recheck_at=_NOW - timedelta(days=1), recheck_after_seconds=_WEEK),
            _Request(recheck_at=_NOW - timedelta(days=1), recheck_after_seconds=_WEEK),
            True,
            _columns(_NOW - timedelta(days=1), _WEEK),
        ),
        (
            _row(recheck_at=_NOW - timedelta(days=1)),
            _Request(recheck_at=_NOW - timedelta(days=1)),
            True,
            _columns(_NOW - timedelta(days=1)),
        ),
        # a request that names no field is no request
        (
            _row(recheck_at=_NOW - timedelta(days=1)),
            _Request(),
            False,
            _columns(_NOW - timedelta(days=1)),
        ),
    ],
)
def test_what_a_version_writes(
    row: MemoryRow | None, request_: Any, confirmed: bool, expected: dict[str, Any]
) -> None:
    assert next_columns(row, request_, confirmed=confirmed, now=_NOW) == expected


def test_an_aware_date_is_stored_as_naive_utc_to_the_second() -> None:
    sent = datetime(2026, 9, 12, 14, 30, 15, 999, tzinfo=UTC)
    out = next_columns(None, _Request(recheck_at=sent), confirmed=True, now=_NOW)
    assert out == _columns(datetime(2026, 9, 12, 14, 30, 15))


def test_the_state_is_derived_against_the_clock() -> None:
    assert state(None, _NOW) == "not_set"
    assert state(_NOW, _NOW) == "due"
    assert state(_NOW - timedelta(seconds=1), _NOW) == "due"
    assert state(_NOW + timedelta(seconds=1), _NOW) == "not_due"
    assert state(_NOW.replace(tzinfo=UTC), _NOW) == "due"
    assert recheck.read_fields(_row(recheck_at=_NOW, recheck_after_seconds=60), _NOW) == {
        "recheck_at": _NOW,
        "recheck_after_seconds": 60,
        "recheck_due": True,
    }


# ---------------- the write inputs ----------------


_SHAPES: list[dict[str, Any]] = [
    {"memory_key": "k", "value": "v", "org": "o", "namespace": "ns", "agent": "a"},
    {"org": "o", "namespace": "ns", "memory_key": "k"},
    {"org": "o", "memory_id": "11111111-1111-1111-1111-111111111111"},
]


@pytest.mark.parametrize(
    ("model", "base"),
    list(zip((MemorySetInput, MemoryUpdateInput, MemoryUpdateByIdInput), _SHAPES, strict=True)),
)
def test_every_write_input_takes_the_fields_and_refuses_a_clear_with_a_time(
    model: Any, base: dict[str, Any]
) -> None:
    ok = model(**base, recheck_after_seconds=_WEEK, recheck_at=_NOW)
    assert (ok.recheck_after_seconds, ok.recheck_at, ok.clear_recheck) == (_WEEK, _NOW, False)
    assert model(**base, clear_recheck=True).clear_recheck
    for bad in (
        {"clear_recheck": True, "recheck_at": _NOW},
        {"clear_recheck": True, "recheck_after_seconds": _WEEK},
        {"recheck_after_seconds": 0},
        {"recheck_after_seconds": MAX_RECHECK_SECONDS + 1},
        {"recheck_at": datetime(2200, 1, 1)},
    ):
        with pytest.raises(ValidationError):
            model(**base, **bad)


@pytest.mark.asyncio
async def test_a_read_only_row_refuses_a_recheck_field_only_where_it_changes_what_a_restatement_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mw, "naive_utc_now", lambda: _NOW)
    locked = _row(lock_mode="read_only", content_sha256="")
    restated = MemorySetInput(
        org="o",
        namespace="ns",
        agent="claude-code",
        memory_key=locked.memory_key,
        value=locked.value,
    )
    ahead = locked.model_copy(update={"recheck_at": _NOW + timedelta(days=1)})
    passed = locked.model_copy(update={"recheck_at": _NOW - timedelta(days=1)})
    weekly = passed.model_copy(update={"recheck_after_seconds": _WEEK})
    assert (await mw._guard_existing_row(locked, restated, "")) == (True, None)
    for row, fields in (
        (locked, {"recheck_after_seconds": _WEEK}),
        (ahead, {"clear_recheck": True}),
        (ahead, {"recheck_at": _NOW + timedelta(days=2)}),
        (weekly, {"recheck_after_seconds": 60}),
    ):
        with pytest.raises(HTTPException) as ei:
            await mw._guard_existing_row(row, restated.model_copy(update=fields), "")
        assert ei.value.status_code == 423
        assert ei.value.detail["refused_action"] == "expire"
    # A field that writes what the plain restatement writes anyway changes nothing, so the
    # lock admits it: no time to clear, the date the row holds, a passed one-off date the
    # restatement clears, the cadence the restatement moves forward, and the row's own time
    # sent back (the dashboard's tag and expiry changes).
    for row, fields in (
        (locked, {"clear_recheck": True}),
        (ahead, {"recheck_at": ahead.recheck_at}),
        (passed, {"clear_recheck": True}),
        (weekly, {"recheck_after_seconds": _WEEK}),
        (weekly, {"recheck_at": weekly.recheck_at, "recheck_after_seconds": _WEEK}),
        (passed, {"recheck_at": passed.recheck_at}),
    ):
        assert (await mw._guard_existing_row(row, restated.model_copy(update=fields), "")) == (
            True,
            None,
        )


@pytest.mark.asyncio
async def test_a_no_delete_lock_lets_a_recheck_field_through() -> None:
    restated = MemorySetInput(
        org="o", namespace="ns", agent="claude-code", memory_key="deploy_window", value="v"
    )
    locked = _row(lock_mode="no_delete")
    await mw._guard_existing_row(locked, restated.model_copy(update={"clear_recheck": True}), "")


def test_a_revision_confirms_only_a_callers_new_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mu, "naive_utc_now", lambda: _NOW)
    row = _row(recheck_at=_NOW - timedelta(days=1), recheck_after_seconds=_WEEK)
    moved = _columns(_NOW + timedelta(days=7), _WEEK)
    kept = _columns(_NOW - timedelta(days=1), _WEEK)
    by_id = MemoryUpdateByIdInput(org="o", memory_id=row.memory_id, value="new")
    assert mu._time_columns(by_id, row, pipeline=False) == moved
    # nobody looked at the fact: a pipeline's rewrite and a tags-only edit move nothing
    assert mu._time_columns(by_id, row, pipeline=True) == kept
    tags_only = MemoryUpdateByIdInput(org="o", memory_id=row.memory_id, tags=["x"])
    assert mu._time_columns(tags_only, row, pipeline=False) == kept
    cleared = MemoryUpdateByIdInput(org="o", memory_id=row.memory_id, clear_recheck=True)
    assert mu._time_columns(cleared, row, pipeline=False) == _columns(None)
    revived = by_id.model_copy(update={"revive": True})
    assert mu._time_columns(revived, row, pipeline=False) == {**moved, "expires_at": None}


# ---------------- memory.verify ----------------


@pytest.fixture
def _auth(monkeypatch: pytest.MonkeyPatch):
    async def _plain(org: str, ns: str) -> bool:
        return False

    async def _no_grant(org: str, ns: str, subject: str) -> None:
        return None

    monkeypatch.setattr(authz, "may_be_restricted", _plain)
    monkeypatch.setattr(authz, "_lookup_grant", _no_grant)
    monkeypatch.setattr(mv, "naive_utc_now", lambda: _NOW)
    set_current_auth(_token("alice"))
    yield
    set_current_auth(None)


def _attested(**over: Any) -> MemoryRow:
    from tests.unit.test_memory_verify import _sha

    value = "Tue and Thu only; never Friday."
    return _row(verified_by="human:alice", verified_sha256=_sha(value), value=value, **over)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_auth")
async def test_a_repeat_verify_keeps_a_recheck_time_it_does_not_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No recheck time, and a one-off date still ahead, which a confirmation keeps.
    for held in (_columns(None), _columns(_NOW + timedelta(days=1))):
        row = _attested(**held)
        ch = _wire(monkeypatch, row)
        out = await mv.handle_memory_verify(MemoryVerifyInput(org="o", memory_id=row.memory_id))
        ((_, (new,)),) = ch.inserted
        assert out.changed and {k: new[k] for k in held} == held


@pytest.mark.asyncio
@pytest.mark.usefixtures("_auth")
@pytest.mark.parametrize(
    ("columns", "after"),
    [
        (_columns(_NOW - timedelta(days=1)), _columns(None)),
        (_columns(_NOW - timedelta(days=1), _WEEK), _columns(_NOW + timedelta(days=7), _WEEK)),
        (_columns(_NOW + timedelta(days=1), _WEEK), _columns(_NOW + timedelta(days=7), _WEEK)),
    ],
)
@pytest.mark.parametrize("own", [True, False], ids=["the_persons_own_call", "an_agents_call"])
async def test_a_repeat_verify_writes_the_version_that_moves_the_recheck_time(
    monkeypatch: pytest.MonkeyPatch, columns: dict[str, Any], after: dict[str, Any], own: bool
) -> None:
    """The person's own repeat renews the attestation; an agent's over it keeps the
    attestation (`confirm_only`). Both confirm the row, so both move its recheck time."""
    monkeypatch.setattr(mv, "_owners_call", lambda: own)
    row = _attested(**columns)
    ch = _wire(monkeypatch, row)
    out = await mv.handle_memory_verify(MemoryVerifyInput(org="o", memory_id=row.memory_id))
    assert out.changed and out.verified_by == "human:alice" and out.verification == "human"
    assert out.attestation_kept is not own
    ((table, (new,)),) = ch.inserted
    assert table == "loom.memory" and set(MEMORY_PERSISTED_COLS) <= set(new)
    assert {k: new[k] for k in after} == after
    assert new["verified_by"] == "human:alice" and new["confirmed_at"] == _NOW
    assert new["verified_at"] == (_NOW if own else row.verified_at)


@pytest.mark.asyncio
@pytest.mark.usefixtures("_auth")
async def test_a_first_attestation_confirms_and_a_revoke_leaves_the_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    passed = _columns(_NOW - timedelta(days=1), _WEEK)
    row = _row(**passed)
    ch = _wire(monkeypatch, row)
    await mv.handle_memory_verify(MemoryVerifyInput(org="o", memory_id=row.memory_id))
    ((_, (new,)),) = ch.inserted
    assert (new["recheck_at"], new["recheck_after_seconds"]) == (_NOW + timedelta(days=7), _WEEK)
    attested = _attested(**passed)
    ch = _wire(monkeypatch, attested)
    out = await mv.handle_memory_verify(
        MemoryVerifyInput(org="o", memory_id=attested.memory_id, revoke=True)
    )
    ((_, (revoked,)),) = ch.inserted
    assert out.changed and revoked["verified_by"] == ""
    assert {k: revoked[k] for k in passed} == passed


# ---------------- guidance ----------------


def _guidance_row(**over: Any) -> dict[str, Any]:
    return {
        "status": "active",
        "source_class": "asserted",
        "source_trace": "",
        "source_resource_id": "",
        "requires_review": 0,
        "verified_by": "",
        **over,
    }


def test_a_due_row_is_guided_to_recheck_its_source() -> None:
    due = guidance_for_row(
        _guidance_row(recheck_at=_NOW), code_state="not_applicable", dispute="none"
    )
    assert due.next_step == "recheck_source" and due.reasons[0] == "source_recheck_needed"
    assert due.freshness.recheck == "due"
    assert due.model_dump()["freshness"]["recheck"] == "due"
    ahead = guidance_for_row(
        _guidance_row(recheck_at=_NOW + timedelta(seconds=1)),
        code_state="not_applicable",
        dispute="none",
    )
    assert ahead.next_step == "validate_lead" and "source_recheck_needed" not in ahead.reasons
    assert ahead.freshness.recheck == "not_due"
    # a row with no recheck time serves the guidance it always did
    unset = guidance_for_row(_guidance_row(), code_state="not_applicable", dispute="none")
    assert unset.freshness.recheck == "not_set"
    assert "recheck" not in unset.model_dump()["freshness"]


def test_a_dispute_a_retired_row_and_changed_code_decide_before_a_passed_recheck_time() -> None:
    def guided(row: dict[str, Any], **kw: Any) -> Any:
        return guidance_for_row(_guidance_row(recheck_at=_NOW, **row), **kw)

    disputed = guided({"status": "conflicted"}, code_state="not_applicable")
    assert disputed.next_step == "clarify_dispute"
    assert disputed.reasons[:2] == ["dispute_unresolved", "source_recheck_needed"]
    retired = guided({"status": "superseded"}, code_state="not_applicable", dispute="none")
    assert retired.next_step == "inspect_only"
    code = guided({}, code_state="changed", dispute="none")
    assert code.reasons[:2] == ["code_recheck_needed", "source_recheck_needed"]


def test_a_due_decision_whose_document_was_removed_has_no_source_to_recheck() -> None:
    # As a changed source does not, a passed time does not send a decision a person keeps
    # after its document was removed to recheck that source: the hit still says it is due.
    from server.memory.domain.use_guidance import DiscussionFacts

    gone = DiscussionFacts(unconfirmed=False, flags_open=False, source_gone=True)
    guided = guidance_for_row(
        _guidance_row(recheck_at=_NOW, memory_type="decision"),
        code_state="not_applicable",
        dispute="none",
        discussion=gone,
    )
    assert guided.next_step != "recheck_source"
    assert "source_recheck_needed" not in guided.reasons and "source_removed" in guided.reasons
    assert guided.freshness.recheck == "due"


def test_a_changed_source_and_a_passed_recheck_time_name_their_reason_once() -> None:
    both = guidance_for_row(
        _guidance_row(recheck_at=_NOW),
        code_state="not_applicable",
        source_state="changed",
        dispute="none",
    )
    assert both.reasons.count("source_recheck_needed") == 1
    assert (both.freshness.source, both.freshness.recheck) == ("changed", "due")
    # An unchanged source keeps its own reason beside the one a passed time gives.
    due = guidance_for_row(
        _guidance_row(recheck_at=_NOW),
        code_state="not_applicable",
        source_state="unchanged",
        dispute="none",
    )
    assert {"source_recheck_needed", "source_unchanged"} <= set(due.reasons)
    assert (due.freshness.source, due.freshness.recheck) == ("unchanged", "due")


@pytest.mark.asyncio
async def test_a_postgres_head_serves_its_recheck_time_to_the_guidance_as_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Postgres holds a head as JSON, its recheck time as text: the guidance read decodes
    it (`pg_memory.decode_row`), so a hit's guidance reads a due row as due there too."""
    from server.core import pg
    from server.memory.store import reads

    key = ("o", "ns", "a", "", "", "k")
    stored = {**_guidance_row(), "recheck_at": "2026-09-11T12:00:00"}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        identity = dict(
            zip(
                ("org", "namespace", "agent", "user_id", "session_id", "memory_key"),
                key,
                strict=True,
            )
        )
        typed = {**identity, "memory_id": "m", "version": 1, "content_sha256": "0"}
        return [{**typed, "procedural": False, "row": stored, "content_key": None}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    head = (await reads.guidance_heads([key]))[key]
    assert head["recheck_at"] == _NOW
    guidance = guidance_for_row(head, code_state="not_applicable", dispute="none")
    assert recheck_due(guidance) and guidance.next_step == "recheck_source"


@pytest.mark.asyncio
async def test_a_postgres_passage_read_takes_the_fields_of_the_heads_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the heads a passage is marked by come from the authority, bounded and
    without their rows, their times decoded as the guidance reads them."""
    from server.core import pg
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.store import pg_memory, reads

    sent: list[Any] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        return [
            {
                "memory_key": "incident",
                "recheck_at": "2026-09-11T12:00:00",
                "status": "active",
                "redacted_at": None,
                "expires_at": None,
                "valid_to": None,
            }
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    scope = ReadFilters(scope="own_user", user_id="u", session_id=None)
    (head,) = await reads.key_recheck_heads("o", "ns", ["incident"], scope=scope, agent="a")
    assert head["recheck_at"] == _NOW and recheck.read_fields(head, _NOW)["recheck_due"]
    ((sql, args),) = sent
    assert "c.row" not in sql and "row," not in sql and "PARTITION BY memory_key" in sql
    current = f"NOT ({pg_memory._RECHECK_CURRENT} AND row->>'recheck_at' IS NOT NULL)"
    assert f"ORDER BY {current}, row->>'recheck_at' IS NULL, row->>'recheck_at')" in sql
    # The namespace comes from the request's label scope (here: no loader, its names alone).
    assert "namespace = ANY($3::text[])" in sql
    assert args == ("o", ["incident"], ["ns"], "a", "u", reads.RECHECK_HEADS_LIMIT)


@pytest.mark.asyncio
async def test_a_passage_read_bounds_each_key_on_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bound is per key, current heads with a recheck time first: a window of many
    passages cuts no key's heads for another key's."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    sent: list[tuple[str, dict[str, Any]]] = []

    class _Client:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(reads, "_default_client", lambda: _Client())
    await reads.key_recheck_heads("o", "ns", ["b", "a"], scope=WHOLE_NAMESPACE)
    ((sql, params),) = sent
    current = f"NOT ({recheck.CURRENT_SQL} AND recheck_at IS NOT NULL)"
    assert f"ORDER BY memory_key, {current}, recheck_at IS NULL, recheck_at" in " ".join(
        sql.split()
    )
    assert "LIMIT {lim:UInt32} BY memory_key" in sql
    assert params["keys"] == ["a", "b"] and params["lim"] == reads.RECHECK_HEADS_LIMIT


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_a_passage_read_takes_the_request_label_condition(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the heads a passage is marked by are read with a namespace term of their
    own instead of the request's label condition: a head the reader may not see would lend
    the passage its recheck state."""
    from server.core import label_scope
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    sent: list[str] = []
    asked: list[tuple[str, list[str]]] = []

    async def where(params: Any, *, org: str, targets: list[str], **_: Any) -> str:
        asked.append((org, list(targets)))
        return "LABEL_CONDITION"

    class _Client:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(sql)
            return []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return []

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(reads, "_default_client", lambda: _Client())
    monkeypatch.setattr(label_scope, "where_pg" if postgres else "where", where)
    await reads.key_recheck_heads("o", "ns", ["incident"], scope=WHOLE_NAMESPACE)
    ((sql,),) = [sent]
    assert asked == [("o", ["ns"])] and "LABEL_CONDITION" in sql
    assert "namespace =" not in sql and "{ns:String}" not in sql


def test_the_rust_fixture_holds_the_guidance_a_due_hit_is_served_with() -> None:
    """`sdk/rust/tests/fixtures/due_search_hit.json` is the hit the Rust SDK's compatibility
    test parses with its closed enums: a due row's guidance as the server serializes it."""
    from pathlib import Path

    from server.memory.api.models_search import MemorySearchOutput

    path = Path(__file__).resolve().parents[2] / "sdk/rust/tests/fixtures/due_search_hit.json"
    fixture = json.loads(path.read_text())
    (hit,) = fixture["results"]
    due = guidance_for_row(
        _guidance_row(recheck_at=_NOW), code_state="not_applicable", dispute="none"
    )
    assert hit["recheck_due"] is True
    assert hit["use_guidance"] == due.model_dump(mode="json")
    assert MemorySearchOutput.model_validate(fixture).results[0].recheck_due
    # The closed enums of an SDK generated before recheck times hold every value served.
    assert hit["use_guidance"]["next_step"] in _STEPS_BEFORE_RECHECK
    assert set(hit["use_guidance"]["reasons"]) <= _REASONS_BEFORE_RECHECK


# The use guidance's steps and reasons as the SDKs generated before recheck times hold
# them: a value outside these fails the typed response of such a client (the Rust SDK).
_STEPS_BEFORE_RECHECK = {
    "inspect_only",
    "clarify_dispute",
    "recheck_source",
    "obtain_review",
    "validate_lead",
    "follow_if_applicable",
}
_REASONS_BEFORE_RECHECK = {
    "diagnostic_only",
    "dispute_unresolved",
    "source_recheck_needed",
    "code_recheck_needed",
    "event_recheck_needed",
    "review_pending",
    "review_hash_mismatch",
    "required_evidence_unknown",
    "procedure_candidate",
    "human_review_current",
    "process_review_current",
    "no_attestation",
    "review_unknown",
    "source_asserted",
    "source_unchanged",
    "code_unchanged",
    "freshness_unknown",
    "dispute_unknown",
    "stage_undecided",
}


def test_a_reread_guidance_keeps_the_recheck_state() -> None:
    due = guidance_for_row(_guidance_row(recheck_at=_NOW), code_state="changed", dispute="none")
    fresh = at_code_state(due, "fresh")
    assert fresh.freshness.recheck == "due" and fresh.next_step == "recheck_source"
    assert fresh.reasons[0] == "source_recheck_needed"
    assert with_dispute(due, "none", None).freshness.recheck == "due"


# ---------------- the read surfaces ----------------


def _hit(**over: Any) -> _MemorySearchHit:
    fields: dict[str, Any] = {
        "memory_key": "vendor/rate_limit",
        "memory_type": "semantic",
        "content_excerpt": "The vendor API allows 600 requests a minute.",
        "distance": 0.1,
        "similarity": 0.9,
    }
    return _MemorySearchHit(**(fields | over))


def test_a_search_hit_says_recheck_due_only_when_it_is() -> None:
    assert "recheck_due" not in json.loads(_hit().model_dump_json())
    assert json.loads(_hit(recheck_due=True).model_dump_json())["recheck_due"] is True


def test_the_text_surfaces_mark_a_due_row() -> None:
    due = guidance_for_row(_guidance_row(recheck_at=_NOW), code_state="not_applicable")
    line = _line(EvidenceItem(citation="vendor/rate_limit", text="600 a minute", use_guidance=due))
    assert "recheck_due=true" in line
    fresh = guidance_for_row(_guidance_row(), code_state="not_applicable")
    assert "recheck_due" not in _line(
        EvidenceItem(citation="vendor/rate_limit", text="600 a minute", use_guidance=fresh)
    )
    assert "past the recheck time" in _memory_line(_hit(recheck_due=True), nonce="n")
    assert "recheck" not in _memory_line(_hit(), nonce="n")


def test_an_ask_names_the_due_rows_it_cites() -> None:
    rows = [
        _hit(recheck_due=True),
        _hit(memory_key="other"),
        _hit(memory_key="late", recheck_due=True),
    ]
    assert due_keys(rows, ["other", "vendor/rate_limit", "vendor/rate_limit"]) == [
        "vendor/rate_limit"
    ]
    assert due_keys(rows, []) == []
    # A retrieval-only answer cites every row it recalled.
    assert cited_rows(rows) == {
        "memory_keys": ["vendor/rate_limit", "other", "late"],
        "recheck_due_keys": ["vendor/rate_limit", "late"],
    }


@pytest.mark.asyncio
async def test_a_bulk_read_of_a_redacted_head_says_it_is_not_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the ClickHouse bulk read's fetch leaves out `redacted_at`, so a redacted
    head past its recheck time reads as due on memory.bulk_get, where memory.get says it
    is not."""
    import re

    from server.core import pg
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import reads

    passed = _NOW - timedelta(days=1)
    stored = _row().model_dump() | {"recheck_at": passed, "redacted_at": passed}

    class _CH:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            if "FINAL" in sql:  # the locate: key columns only
                return [{c: stored[c] for c in reads._LOCATE_COLUMNS.split(", ")}]
            # The fetch: the stored row as ClickHouse projects it onto the SELECT list.
            listed = sql.split("SELECT", 1)[1].split("FROM", 1)[0]
            return [{c: stored[c] for c in re.findall(r"\w+", listed) if c in stored}]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    identity = SimpleNamespace(org="o", namespace="ns", agent="a", user_id="-", session_id="-")
    rows = await reads.get_many_by_keys(
        identity, [stored["memory_key"]], scope=WHOLE_NAMESPACE, ch=_CH()
    )
    assert rows and rows[0].redacted_at is not None
    assert recheck.read_fields(rows[0], _NOW)["recheck_due"] is False


def test_an_ask_names_a_due_row_only_its_deep_pass_cited() -> None:
    """Fails when a due row the deep pass opened from past the window, and the answer
    cites, is in `memory_keys` but not in `recheck_due_keys`."""
    from server.memory.app.ask import cascade, pool
    from server.memory.app.ask.context_blocks import AskBlock
    from server.memory.app.ask.pipeline import _synthesized_result

    run = pool._AskRun(
        search_input=None, question="q", settings=None, target_k=1, window=1, recency_weight=0
    )
    run.memories = [_hit(memory_key="window")]
    ans = cascade._AskAnswer(tier="strong", reason="", client=object())
    ans.answer, ans.cited = (
        "600 a minute [window] [vendor/rate_limit]",
        ["window", "vendor/rate_limit"],
    )
    ans.deep_extra = [_hit(recheck_due=True)]
    out = _synthesized_result(
        run,
        SimpleNamespace(world_knowledge=False, order_turns_text="", scratchpad=""),
        ans,
        verdict=SimpleNamespace(label="", score=0.0, contradicted=False),
        note="",
        premise=SimpleNamespace(conflict=False),
        premise_text="",
        deferred_run=None,
        block=AskBlock(),
    )
    assert (out.memory_keys, out.recheck_due_keys) == (ans.cited, ["vendor/rate_limit"])


def test_the_worklist_lists_due_rows_under_their_own_kind() -> None:
    row_kinds = [k.kind for k in KINDS if k.row and k.kind != "evidence_changed"]
    assert row_kinds == list(KIND_SQL)
    kind = next(k for k in KINDS if k.kind == "recheck_due")
    assert (kind.settle_op, kind.settle_role, kind.listing_role) == (
        "memory.verify",
        "writer",
        "viewer",
    )


def test_the_line_of_a_due_row_says_so_on_every_text_surface() -> None:
    due, fresh = _hit(recheck_due=True), _hit(memory_key="vendor/support_hours")
    block = reader_block([due, fresh])[0]
    assert "[vendor/rate_limit]" in block and block.count(recheck.RECHECK_NOTE) == 1
    lines = _memory_section_lines({}, [due.model_dump(), fresh.model_dump()], top_k=5)
    marked = [line for line in lines if recheck.RECHECK_NOTE in line]
    assert len(marked) == 1 and "[vendor/rate_limit]" in marked[0]
    assert for_file._status_notes({"recheck_due": True}, decision=False) == recheck.RECHECK_NOTE
    assert for_file._status_notes({}, decision=False) == ""


def test_an_upstream_label_is_the_line_s_one_parenthetical() -> None:
    from server.memory.api.models_upstream import UpstreamFlag

    flag = UpstreamFlag(key="vendor/plan", change="revised", changed_at=_NOW)
    code = {"code_state": "changed", "code_changed_since": "c0ffee" * 6}
    hit = _hit(recheck_due=True, upstream_changed=True, upstream_change=flag, **code)
    block = reader_block([hit])[0]
    assert "(upstream changed: vendor/plan revised" in block
    note = code_change.hit_note(hit)
    assert note and note not in block and recheck.RECHECK_NOTE not in block
    (line,) = [x for x in _memory_section_lines({}, [hit.model_dump()], top_k=5) if "[vendor/" in x]
    assert "(upstream changed: vendor/plan revised" in line
    assert note not in line and recheck.RECHECK_NOTE not in line


def test_a_for_file_hit_carries_the_due_state_of_its_guidance() -> None:
    def hit(row: dict[str, Any]) -> Any:
        guidance = guidance_for_row(_guidance_row(**row), code_state="not_applicable")
        r = {"memory_key": "vendor/rate_limit", "value": "600 a minute", "use_guidance": guidance}
        return for_file._hit(r, SimpleNamespace(namespace="ns"))

    assert hit({"recheck_at": _NOW}).recheck_due is True
    assert hit({"recheck_at": _NOW + timedelta(days=1)}).recheck_due is False
    assert hit({}).recheck_due is False


def test_a_batch_revision_confirms_and_a_batch_first_write_has_no_time() -> None:
    live = _row(memory_key="k", recheck_at=_NOW - timedelta(days=1), recheck_after_seconds=_WEEK)
    state = _BulkWriteState(existing_rows={"k": live})
    new = {"memory_key": "k", "value": json.dumps("v2"), "content_sha256": "c" * 64}
    revision = _full_version_row(state, {**new, "version": live.version + 5}, _NOW)
    assert (revision["recheck_at"], revision["recheck_after_seconds"]) == (
        _NOW + timedelta(days=7),
        _WEEK,
    )
    first = _full_version_row(_BulkWriteState(), {**new, "memory_key": "other"}, _NOW)
    assert (first["recheck_at"], first["recheck_after_seconds"]) == (None, 0)


def test_a_batch_restatement_confirms_a_time_a_confirmation_moves() -> None:
    """Fails when a batch entry restating an active row whose cadence, or passed one-off
    date, a confirmation would move confirms nothing (`bulk_rows._confirms`, which
    `bulk_set._bulk_confirm` writes), so the time stays where a single memory.set would
    have moved it. A time a confirmation keeps (a one-off date ahead), no time, and a
    conflicted row confirm nothing. The batch counts each restatement unchanged."""
    from server.memory.api.models_bulk import _BulkSetEntry
    from server.memory.app.bulk_rows import _confirms, _restates_stored_row

    entry = _BulkSetEntry(memory_key="k", value="v")

    def confirms(**over: Any) -> bool:
        live = _row(memory_key="k", **over)
        state = _BulkWriteState(existing_rows={"k": live}, now_utc=_NOW.replace(tzinfo=UTC))
        assert _restates_stored_row(state, entry)
        return _confirms(state, live)

    passed, ahead = _NOW - timedelta(days=1), _NOW + timedelta(days=1)
    assert confirms(recheck_at=ahead, recheck_after_seconds=_WEEK)
    assert confirms(recheck_at=passed)
    assert not confirms(recheck_at=ahead)
    assert not confirms()
    assert not confirms(recheck_at=passed, recheck_after_seconds=_WEEK, status="conflicted")


def test_a_batch_entry_that_says_another_scope_or_stage_writes_its_own_version() -> None:
    """Fails when a batch entry repeating the stored text with another scope or stage
    (`bulk_rows._says_otherwise`) is taken for an unchanged restatement that only moves the
    recheck time: it builds a version of its own, which `_full_version_row` confirms."""
    from server.memory.api.models_bulk import _BulkSetEntry
    from server.memory.app.bulk_rows import _bulk_skip_gate

    live = _row(memory_key="k", recheck_at=_NOW - timedelta(days=1), recheck_after_seconds=_WEEK)

    def gate(**over: Any) -> tuple[bool, list[str]]:
        entry = _BulkSetEntry(memory_key="k", value=live.value, **over)
        state = _BulkWriteState(
            existing_rows={"k": live}, existing_sha={"k": "s"}, now_utc=_NOW.replace(tzinfo=UTC)
        )
        return _bulk_skip_gate(entry, "s", state, None), list(state.confirms)

    assert gate() == (True, ["k"])
    assert gate(stage="undecided") == (False, [])
    assert gate(tags=["scope:session", "lineage:s1"]) == (False, [])


def test_a_merged_row_is_due_when_its_first_source_is_at_the_shortest_cadence() -> None:
    from tests.unit.test_memory_consolidate_handler import _T0, _cand, _input

    def merged(*over: dict[str, Any]) -> dict[str, Any]:
        cluster = [
            _cand(f"k{i}", f"{i + 1:08d}-1111-1111-1111-111111111111", age_days=i, emb=[1.0], **o)
            for i, o in enumerate(over)
        ]
        return _consolidation_canonical_row(
            _input(),
            cluster,
            canonical_key="merged",
            canonical_value="merged",
            content_sha256="0" * 64,
            version=1,
            now=_T0,
            sensitivity="",
            label=None,
        )

    row = merged(
        {"recheck_at": _NOW + timedelta(days=3), "recheck_after_seconds": _WEEK},
        {"recheck_at": _NOW + timedelta(days=1), "recheck_after_seconds": 0},
        {"recheck_at": None, "recheck_after_seconds": 86_400},
    )
    assert (row["recheck_at"], row["recheck_after_seconds"]) == (_NOW + timedelta(days=1), 86_400)
    none = merged({}, {})
    assert (none["recheck_at"], none["recheck_after_seconds"]) == (None, 0)


def test_an_mcp_answer_keeps_a_due_flag_and_the_due_keys_and_drops_a_false_flag() -> None:
    from server.memory.api.models_ask import MemoryAskOutput

    answer = MemoryAskOutput(
        answer="600 a minute",
        memory_keys=["vendor/rate_limit", "other"],
        recheck_due_keys=["vendor/rate_limit"],
        results=[_hit(recheck_due=True), _hit(memory_key="other")],
    ).model_dump(mode="json")
    leaned = lean(answer, top=True)
    assert leaned["recheck_due_keys"] == ["vendor/rate_limit"]
    assert [h.get("recheck_due") for h in leaned["results"]] == [True, None]
    # An answer that cites no due row says nothing of it.
    assert "recheck_due_keys" not in lean(MemoryAskOutput().model_dump(mode="json"), top=True)


def _set_row(input: MemorySetInput, head: MemoryRow) -> dict[str, Any]:
    """The version row memory.set builds for `input` over `head`."""
    from server.memory.app.set_commit import _SetWrite

    w = _SetWrite(
        input=input,
        version=head.version + 5,
        retyped_from="",
        existing=head,
        expires_at=None,
        serialized_value=json.dumps(input.value),
        new_sha="c" * 64,
    )
    mw._set_build_memory_row(w)
    return {k: w.memory_row[k] for k in ("recheck_at", "recheck_after_seconds")}


def test_a_procedures_run_fold_keeps_its_recheck_time_and_a_revision_confirms_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from server.memory.api.models_procedure import ProcedureEvolveInput, ProcedureReviseInput
    from server.memory.app.procedure_evolve import (
        handle_procedure_evolve,
        handle_procedure_revise,
    )
    from tests.unit.test_procedure_found_identity import _ASKED, _graph, _stored_under

    monkeypatch.setattr(mw, "naive_utc_now", lambda: _NOW)
    held = _columns(_NOW - timedelta(days=1), _WEEK)
    head = _row(memory_key=_ASKED["memory_key"], **held)
    landed = _stored_under(monkeypatch, ("reader", "-", "-"))
    asyncio.run(handle_procedure_evolve(ProcedureEvolveInput(**_ASKED)))
    asyncio.run(
        handle_procedure_revise(ProcedureReviseInput(**_ASKED, graph=_graph("a", "b", "c")))
    )
    fold, revision = landed
    assert _set_row(fold, head) == held
    assert _set_row(revision, head) == _columns(_NOW + timedelta(days=7), _WEEK)


def test_a_set_confirms_the_head_it_writes_over(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mw, "naive_utc_now", lambda: _NOW)
    head = _row(**_columns(_NOW - timedelta(days=1), _WEEK))
    input = MemorySetInput(
        org="o", namespace="ns", agent="claude-code", memory_key=head.memory_key, value="v2"
    )
    assert _set_row(input, head) == _columns(_NOW + timedelta(days=7), _WEEK)


def test_an_accepted_proposal_confirms_its_recheck_time_and_a_rejected_one_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import datetimes
    from server.memory.app import proposals

    monkeypatch.setattr(datetimes, "naive_utc_now", lambda: _NOW)
    held = _columns(_NOW - timedelta(days=1), _WEEK)
    row = _row(status="proposed", requires_review=True, **held)
    accepted = proposals._decided_version(row, "accept", "human:ana", "", mark="")
    rejected = proposals._decided_version(row, "reject", "human:ana", "", mark="")
    assert {k: accepted[k] for k in held} == _columns(_NOW + timedelta(days=7), _WEEK)
    assert accepted["verified_by"] == "human:ana"
    assert {k: rejected[k] for k in held} == held
    # The writer keeping its own capture, or a proposer accepting its own proposal,
    # attests nothing; a reopen waits again. Each carries.
    kept = proposals._decided_version(
        row, "accept", "claude-code", "", mark="", kind=proposals.SELF_REVIEW
    )
    own = proposals._decided_version(
        row, "accept", "human:ana", "", mark="", kind=proposals.SELF_ACCEPTED
    )
    rejected_row = row.model_copy(update={"status": "rejected"})
    reopened = proposals._decided_version(rejected_row, "reopen", "human:ana", "", mark="")
    assert kept["verified_by"] == "" and kept["status"] == "active"
    assert {k: kept[k] for k in held} == {k: own[k] for k in held} == held
    assert {k: reopened[k] for k in held} == held


@pytest.mark.parametrize(
    ("recheck_at", "stored"), [(None, 1), (_NOW, 0), (_NOW + timedelta(days=9), 0)]
)
def test_an_answer_over_a_row_with_a_recheck_time_is_not_kept_as_a_precedent(
    monkeypatch: pytest.MonkeyPatch, recheck_at: datetime | None, stored: int
) -> None:
    from server.memory.app import after_write, precedents

    scheduled: list[Any] = []

    def schedule(coro: Any, *, name: str) -> None:
        coro.close()
        scheduled.append(name)

    monkeypatch.setattr(after_write, "schedule", schedule)
    row = _guidance_row(recheck_at=recheck_at)
    hit = _hit(
        version=3,
        use_guidance=guidance_for_row(row, code_state="not_applicable"),
    )
    hit._recheck_at, hit._recheck_read = recheck_at, True
    hit._row_identity = ("a", "-", "-")
    hit._row_content_sha256 = "c" * 64
    precedents.schedule_store(
        "k",
        org="o",
        namespace="ns",
        question="How many requests a minute?",
        shape_sha256="s",
        answer="600",
        cited_keys=[hit.memory_key],
        window=[hit],
    )
    assert len(scheduled) == stored


def test_a_retired_row_is_never_due() -> None:
    for status, due in (
        ("active", True),
        ("conflicted", True),
        ("superseded", False),
        ("proposed", False),
    ):
        row = _row(recheck_at=_NOW - timedelta(days=1), status=status)
        assert recheck.read_fields(row, _NOW)["recheck_due"] is due
        guidance = guidance_for_row(
            _guidance_row(recheck_at=_NOW, status=status), code_state="not_applicable"
        )
        assert recheck_due(guidance) is due
        assert ("source_recheck_needed" in guidance.reasons) is due
        line = _line(EvidenceItem(citation="k", text="t", use_guidance=guidance))
        assert ("recheck_due=true" in line) is due
    assert recheck_due(None) is False


def test_the_answers_leave_off_a_cadence_of_none_and_an_empty_due_list() -> None:
    from server.memory.api.models_ask import MemoryAskOutput
    from server.memory.api.models_crud import MemoryGetByIdOutput, MemoryGetOutput

    for model in (MemoryGetOutput, MemoryGetByIdOutput):
        assert "recheck_after_seconds" not in model(found=True).model_dump()
        assert (
            model(found=True, recheck_after_seconds=60).model_dump()["recheck_after_seconds"] == 60
        )
    assert "recheck_due_keys" not in MemoryAskOutput().model_dump()
    assert MemoryAskOutput(recheck_due_keys=["k"]).model_dump()["recheck_due_keys"] == ["k"]


def test_the_python_sdk_sends_the_recheck_fields_it_is_given() -> None:
    from loom.memory import MemoryClient

    payload = MemoryClient._set_payload(
        SimpleNamespace(_identity=lambda *a, **k: {}),
        "k",
        "v",
        "semantic",
        user_id=None,
        session_id=None,
        run_id=None,
        agent_id=None,
        confidence=1.0,
        source_trace="",
        recheck_after_seconds=_WEEK,
        recheck_at=_NOW,
        clear_recheck=False,
    )
    assert payload["recheck_after_seconds"] == _WEEK
    assert payload["recheck_at"] == _NOW.isoformat() and "clear_recheck" not in payload


@pytest.mark.asyncio
async def test_the_python_sdks_updates_send_the_recheck_fields_they_are_given() -> None:
    """Fails when `update()` or `update_by_id()` drops a recheck field it was given, or
    sends one it was not."""
    from loom.memory import MemoryClient

    sent: list[tuple[str, dict[str, Any]]] = []

    async def post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        sent.append((path, payload))
        return {}

    memory = MemoryClient(
        SimpleNamespace(org="o", namespace="ns", transport=SimpleNamespace(post=post))
    )  # type: ignore[arg-type]
    await memory.update("k", "v", recheck_after_seconds=_WEEK, recheck_at=_NOW)
    await memory.update_by_id("m", "v", clear_recheck=True)
    await memory.update("k", "v")
    fields = ("recheck_after_seconds", "recheck_at", "clear_recheck")
    assert [(path, {f: p[f] for f in fields if f in p}) for path, p in sent] == [
        ("/v1/memory.update", {"recheck_after_seconds": _WEEK, "recheck_at": _NOW.isoformat()}),
        ("/v1/memory.update_by_id", {"clear_recheck": True}),
        ("/v1/memory.update", {}),
    ]


def test_a_moved_key_keeps_the_sources_recheck_time_none_included() -> None:
    from server.memory.api.models_move import MemoryMoveInput
    from server.memory.app import move

    request = MemoryMoveInput(
        org="o", namespace="ns", agent="claude-code", from_key="a", to_key="b"
    )
    dest = _row(memory_key="b", recheck_at=_NOW + timedelta(days=2), recheck_after_seconds=60)
    held = _columns(_NOW - timedelta(days=1), _WEEK)
    for source, carried in ((_row(**held), held), (_row(), _columns(None))):
        write = move._destination_input(request, source)
        assert next_columns(dest, write, confirmed=True, now=_NOW) == carried


def test_a_redacted_expired_or_ended_row_is_never_due() -> None:
    passed = _NOW - timedelta(days=1)
    assert recheck.read_fields(_row(recheck_at=passed), _NOW)["recheck_due"] is True
    for over in (
        {"redacted_at": passed},
        {"expires_at": passed},
        {"valid_to": passed},
        {"status": "proposed"},
    ):
        row = _row(recheck_at=passed, **over)
        assert recheck.read_fields(row, _NOW)["recheck_due"] is False, over
    # The worklist's kind reads the same rule in SQL.
    assert recheck.CURRENT_SQL in KIND_SQL["recheck_due"]


@pytest.mark.asyncio
async def test_a_precedent_is_not_reused_over_a_row_with_a_recheck_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import precedents
    from server.memory.store import ask_precedents

    looked: list[str] = []

    async def lookup(org: str, namespace: str, key: str) -> None:
        looked.append(key)

    monkeypatch.setattr(ask_precedents, "lookup", lookup)
    for recheck_at, reads in ((None, 1), (_NOW + timedelta(days=9), 0), (_NOW, 0)):
        looked.clear()
        guided = guidance_for_row(_guidance_row(recheck_at=recheck_at), code_state="not_applicable")
        window = [_hit(version=3, use_guidance=guided)]
        window[0]._recheck_at = recheck_at
        assert await precedents.reuse("k", org="o", namespace="ns", window=window) is None
        assert len(looked) == reads


@pytest.mark.asyncio
async def test_a_move_onto_a_read_only_key_is_refused_only_when_its_recheck_time_would_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.api.models_move import MemoryMoveInput
    from server.memory.app import move

    monkeypatch.setattr(mw, "naive_utc_now", lambda: _NOW)

    request = MemoryMoveInput(
        org="o", namespace="ns", agent="claude-code", from_key="a", to_key="b"
    )
    plain, timed = _row(memory_key="a"), _row(memory_key="a", recheck_at=_NOW + timedelta(days=1))
    dest = _row(memory_key="b", value=plain.value, lock_mode="read_only", content_sha256="")
    # The same value and no recheck time on either side: a restatement the lock admits.
    assert (await mw._guard_existing_row(dest, move._destination_input(request, plain), ""))[
        0
    ] is True
    with pytest.raises(HTTPException) as ei:
        await mw._guard_existing_row(dest, move._destination_input(request, timed), "")
    assert ei.value.status_code == 423 and ei.value.detail["refused_action"] == "expire"
    # A destination that holds a time the source has none of is cleared: also a change.
    held = _row(
        memory_key="b",
        value=plain.value,
        lock_mode="read_only",
        content_sha256="",
        recheck_at=_NOW + timedelta(days=1),
    )
    with pytest.raises(HTTPException):
        await mw._guard_existing_row(held, move._destination_input(request, plain), "")
    # A destination that already holds the source's cadence and next date keeps them as
    # they are, though a restatement alone would move the date a week on.
    weekly = {"recheck_at": _NOW + timedelta(days=3), "recheck_after_seconds": _WEEK}
    source = _row(memory_key="a", **weekly)
    same = _row(
        memory_key="b", value=plain.value, lock_mode="read_only", content_sha256="", **weekly
    )
    assert (await mw._guard_existing_row(same, move._destination_input(request, source), ""))[
        0
    ] is True


def _timed(**over: Any) -> dict[str, Any]:
    """A full loom.memory row, current, with a weekly recheck time."""
    row: dict[str, Any] = dict.fromkeys(MEMORY_PERSISTED_COLS)
    return {
        **row,
        "org": "o",
        "namespace": "ns",
        "memory_key": "k",
        "status": "active",
        "recheck_at": _NOW + timedelta(days=7),
        "recheck_after_seconds": _WEEK,
        **over,
    }


def test_the_rollout_gate_names_the_migration_that_adds_the_columns() -> None:
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    # The only file of its number: a replica at another file of that number would pass
    # the gate without the columns.
    numbered = sorted(p.name for p in migrations.glob(f"{recheck.MIGRATION:03d}_*.sql"))
    assert numbered == [f"{recheck.MIGRATION:03d}_memory_recheck.sql"]


class _Fleet:
    """`instances.read_live` over a fleet a test sets: the calls it got, and `down` to fail.
    `older_age_s` is how long ago a process below the migration last beat, as
    `instances.read_below` reads it (far past by default)."""

    def __init__(self, *versions: int) -> None:
        self.rows = [{"schema_version": v} for v in versions]
        self.calls: list[tuple[Any, bool]] = []
        self.down: Exception | None = None
        self.older_age_s = 10**9

    async def read_live(self, ch: Any, *, all_deployments: bool = False) -> list[dict[str, Any]]:
        self.calls.append((ch, all_deployments))
        if self.down is not None:
            raise self.down
        return list(self.rows)

    async def read_below(self, ch: Any, migration: int) -> tuple[int, bool]:
        assert migration == recheck.MIGRATION
        return int(self.older_age_s * 1000), False


@pytest.fixture
def _fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    from server.core import instances
    from server.memory.store import pg_publish

    fleet = _Fleet(recheck.MIGRATION, recheck.MIGRATION - 1)
    monkeypatch.setattr(pg_publish, "_recheck_kept_everywhere", False)
    monkeypatch.setattr(pg_publish, "_default_client", lambda: "ch")
    monkeypatch.setattr(instances, "read_live", fleet.read_live)
    monkeypatch.setattr(instances, "read_below", fleet.read_below)
    # A heartbeat cache of this process's deployment alone is never what decides.
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": recheck.MIGRATION}])
    return fleet


@pytest.mark.asyncio
async def test_a_recheck_time_waits_under_postgres_for_every_process_to_keep_it(
    _fleet: _Fleet,
) -> None:
    from server.core.errors import OverloadedError
    from server.memory.store import pg_publish

    untimed = _timed(recheck_at=None, recheck_after_seconds=0)
    # A delete never waits.
    removed = [_timed(tombstoned_at=_NOW)]
    timed = [
        _timed(),
        # an expiry's anonymized version, a version over a redacted head, a restored one
        _timed(redacted_at=_NOW),
        _timed(recheck_after_seconds=0),
        # rows an older build could make current again
        _timed(status="proposed"),
        _timed(status="duplicate"),
        _timed(status="superseded"),
    ]
    for rows, down in (
        # The previous build's heartbeat: the migrations keep no repeat and no new gap
        # (test_migration_numeric_order), so its newest is the one below.
        ([recheck.MIGRATION, recheck.MIGRATION - 1], None),
        ([], None),
        ([recheck.MIGRATION], ConnectionError("the heartbeat read failed")),
    ):
        _fleet.rows = [{"schema_version": v} for v in rows]
        _fleet.down = down
        for row in timed:
            with pytest.raises(OverloadedError) as ei:
                await pg_publish.refuse_recheck_before_rollout([untimed, row])
            assert ei.value.to_detail()["reason"] == "rollout_incomplete"
            assert ei.value.extra["retry_after_s"] == 30
            # An empty or unread fleet says so, not that a rollout runs.
            assert ("rollout" in ei.value.message) is bool(rows and not down)
        await pg_publish.refuse_recheck_before_rollout([untimed, *removed])
    # Every deployment sharing the store is read, whatever this process's own.
    assert {all_deployments for _, all_deployments in _fleet.calls} == {True}
    _fleet.rows, _fleet.down = [{"schema_version": recheck.MIGRATION}], None
    await pg_publish.refuse_recheck_before_rollout([_timed()])
    # Once seen kept everywhere, a later older process is a rollback: nothing more is read.
    calls = len(_fleet.calls)
    _fleet.rows.append({"schema_version": recheck.MIGRATION - 1})
    await pg_publish.refuse_recheck_before_rollout([_timed()])
    assert len(_fleet.calls) == calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        pg.PostgresUnavailableError("Postgres did not answer"),
        pg.PgPoolBusyError("every pooled Postgres connection of this process is in use"),
    ],
    ids=["unavailable", "pool_busy"],
)
async def test_a_store_error_at_the_read_answers_as_for_any_write_not_as_a_rollout(
    _fleet: _Fleet, error: Exception
) -> None:
    """Fails when the check reads an error of the store as an unfinished rollout: the
    live processes are read from Postgres there, and every other write answers a
    Postgres outage or a full pool with that error."""
    from server.memory.store import pg_publish

    _fleet.down = error
    with pytest.raises(type(error)) as ei:
        await pg_publish.refuse_recheck_before_rollout([_timed()])
    assert ei.value is error
    assert pg_publish._recheck_kept_everywhere is False


@pytest.mark.asyncio
async def test_a_recheck_time_waits_out_an_older_build_that_stopped_moments_ago(
    _fleet: _Fleet,
) -> None:
    """Fails when a timed commit passes, and the check latches, while a process of a build
    without the columns beat within the margin it may still commit in: its beats failing,
    or its shutdown drain after its stop beat, which leaves it out of the live processes."""
    from server.core.errors import OverloadedError
    from server.core.usage_counts import older_build_margin_s
    from server.memory.store import pg_publish

    _fleet.rows = [{"schema_version": recheck.MIGRATION}]
    _fleet.older_age_s = older_build_margin_s() - 1
    with pytest.raises(OverloadedError) as ei:
        await pg_publish.refuse_recheck_before_rollout([_timed()])
    assert ei.value.extra["retry_after_s"] == 30 and "rollout" in ei.value.message
    assert pg_publish._recheck_kept_everywhere is False
    _fleet.older_age_s = older_build_margin_s() + 1
    await pg_publish.refuse_recheck_before_rollout([_timed()])
    assert pg_publish._recheck_kept_everywhere is True


@pytest.mark.asyncio
async def test_every_postgres_commit_a_restore_included_waits_for_the_rollout(
    monkeypatch: pytest.MonkeyPatch, _fleet: _Fleet
) -> None:
    from server.core import pg
    from server.core.errors import OverloadedError
    from server.memory.app import blacklist_guard, snapshot_rows
    from server.memory.store import pg_publish

    async def _no_policy(rows: Any, **_k: Any) -> dict[Any, int]:
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(blacklist_guard, "enforce_rows", _no_policy)
    with pytest.raises(OverloadedError):
        await pg_publish.commit([_timed()])
    with pytest.raises(OverloadedError):
        await snapshot_rows.insert_version_rows([_timed()], ch=None)


@pytest.mark.asyncio
async def test_a_restore_the_rollout_refuses_commits_none_of_its_batches(
    monkeypatch: pytest.MonkeyPatch, _fleet: _Fleet
) -> None:
    """Fails when a restore's insert commits the batches before its first row with a
    recheck time and then answers the 503: an import that writes in batches, one row
    each here, would leave part of the payload in the target."""
    from server.core import pg
    from server.core.errors import OverloadedError
    from server.memory.app import blacklist_guard, snapshot_rows
    from server.memory.store import pg_publish
    from server.settings import settings

    committed: list[list[str]] = []

    async def _no_policy(rows: Any, **_k: Any) -> dict[Any, int]:
        return {}

    async def _commit(rows: Any, **_k: Any) -> None:
        # Where a Postgres commit checks the rollout, before it writes anything.
        await pg_publish.refuse_recheck_before_rollout(rows)
        committed.append([r["memory_key"] for r in rows])

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(settings, "pg_restore_batch_rows", 1)
    monkeypatch.setattr(blacklist_guard, "enforce_rows", _no_policy)
    monkeypatch.setattr(snapshot_rows.store, "insert_memory_versions", _commit)
    untimed = _timed(memory_key="untimed", recheck_at=None, recheck_after_seconds=0)
    with pytest.raises(OverloadedError):
        await snapshot_rows.insert_version_rows([untimed, _timed()], ch=None)
    assert committed == []


@pytest.mark.asyncio
async def test_memory_update_leaves_a_follow_ups_rollout_refusal_unretryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when memory.update, which is not idempotent, marks retryable the rollout
    refusal of a follow-up's commit, raised once its revision was in: a call sent again
    would write the value a second time. The refusal of the revision's own commit is
    test_memory_metadata_contention.py's."""
    from server.memory.api.ops_crud import memory_update
    from server.memory.store import pg_publish
    from tests.unit.test_procedure_contention import _answered

    async def keyed(input: Any, ch: Any) -> list[dict[str, Any]]:
        return [{"memory_id": str(_row().memory_id)}]

    async def head(memory_id: str, **kw: Any) -> Any:
        return _row()

    async def refused(*args: Any, **kw: Any) -> Any:
        raise pg_publish.RecheckRolloutRefused("an older process serves", retry_after_s=30)

    monkeypatch.setattr(mu, "get_client", lambda: None)
    monkeypatch.setattr(mu, "live_rows_for_key", keyed)
    monkeypatch.setattr("server.memory.store.get_by_id", head)
    monkeypatch.setattr(mu, "assert_own_row", lambda *a, **kw: None)
    monkeypatch.setattr(mu, "_update_live_row", refused)
    update = MemoryUpdateInput(org="o", namespace="ns", memory_key="k", recheck_after_seconds=_WEEK)
    with pytest.raises(pg_publish.RecheckRolloutRefused) as raised:
        await mu.handle_memory_update(update)
    status, body = _answered(raised.value, memory_update)
    assert (status, body["code"], body["retry_after_s"]) == (503, "OVERLOADED", 30)
    assert body["retryable"] is False


@pytest.mark.asyncio
async def test_the_revisions_own_commit_raises_the_refusal_of_a_first_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.store import pg_publish

    async def refused(*args: Any, **kw: Any) -> Any:
        raise pg_publish.RecheckRolloutRefused("an older process serves", retry_after_s=30)

    monkeypatch.setattr(pg_publish, "commit", refused)
    with pytest.raises(pg_publish.RecheckRefusedFirstWrite) as raised:
        await mu._commit_revision(_row(), _timed(), [], None, own=False)
    assert raised.value.extra["retry_after_s"] == 30
    assert raised.value.to_detail()["reason"] == "rollout_incomplete"


@pytest.mark.asyncio
async def test_an_ask_leg_whose_key_was_deleted_since_is_not_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a key deleted between an ask leg's read and the head read, which keeps
    deleted heads, is named in `recheck_due_keys` and labelled due."""
    from server.memory.app.ask import pool
    from server.memory.store import reads

    passed = _NOW - timedelta(days=1)

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        return {k: {"status": "active", "recheck_at": passed, "tombstoned_at": _NOW} for k in keys}

    monkeypatch.setattr(reads, "guidance_heads", heads)
    monkeypatch.setattr("server.core.datetimes.naive_utc_now", lambda: _NOW)
    injected = _hit(memory_key="injected")
    injected._row_identity = ("a", "-", "-")
    run = SimpleNamespace(search_input=SimpleNamespace(org="o", namespace="ns"), ranked=[injected])
    await pool._mark_recheck(run)
    assert not injected.recheck_due and due_keys(run.ranked, ["injected"]) == []


def test_a_row_that_is_not_current_reads_as_having_no_recheck_time() -> None:
    passed = _NOW - timedelta(days=1)
    for over in ({"redacted_at": passed}, {"expires_at": passed}, {"valid_to": passed}):
        guidance = guidance_for_row(
            _guidance_row(recheck_at=passed, **over), code_state="not_applicable"
        )
        assert guidance.freshness.recheck == "not_set" and not recheck_due(guidance), over
        assert "source_recheck_needed" not in guidance.reasons
    # for_file rows name the status `status_text`.
    row = _guidance_row(recheck_at=passed, status_text="active")
    del row["status"]
    assert recheck_due(guidance_for_row(row, code_state="not_applicable"))


@pytest.mark.asyncio
async def test_an_ask_reads_the_recheck_state_of_the_rows_its_own_legs_added(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.ask import pool
    from server.memory.app.precedents import _has_recheck_time
    from server.memory.store import reads

    passed = _NOW - timedelta(days=1)
    asked: list[Any] = []

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        asked.extend(keys)
        return {k: {"status": "active", "recheck_at": passed} for k in keys}

    monkeypatch.setattr(reads, "guidance_heads", heads)
    monkeypatch.setattr("server.core.datetimes.naive_utc_now", lambda: _NOW)
    searched = _hit(memory_key="searched", recheck_due=False)
    searched._recheck_read = True  # the search read its head
    injected = _hit(memory_key="injected")
    injected._row_identity = ("a", "-", "-")
    chunk = _hit(memory_key="chunk:s:1")  # no row identity: no head to read
    run = SimpleNamespace(
        search_input=SimpleNamespace(org="o", namespace="ns"), ranked=[searched, injected, chunk]
    )
    await pool._mark_recheck(run)
    assert asked == [("o", "ns", "a", "-", "-", "injected")]
    assert injected.recheck_due and injected._recheck_at == passed and _has_recheck_time(injected)
    assert not searched.recheck_due and not chunk.recheck_due
    assert due_keys(run.ranked, ["searched", "injected"]) == ["injected"]


@pytest.mark.asyncio
async def test_an_ask_marks_a_memory_set_passage_by_the_heads_of_its_parent_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an injected passage of a due fact's memory.set chunks reaches the answer
    unmarked: the reader shows no label, `recheck_due_keys` misses it, and an answer that
    cites it is stored as a precedent."""
    from server.memory.app.ask import pool
    from server.memory.app.precedents import _has_recheck_time
    from server.memory.store import reads

    passed = _NOW - timedelta(days=1)
    asked: list[Any] = []

    async def parents(org: str, namespace: str, keys: list[str], **kw: Any) -> list[Any]:
        asked.append((org, namespace, keys, kw["agent"], kw["user_id"]))
        if namespace != "ns":  # another namespace's `incident`, with no recheck time
            return [{"memory_key": "incident", "status": "active", "recheck_at": None}]
        return [
            {"memory_key": "incident", "status": "active", "recheck_at": passed},
            {"memory_key": "incident", "status": "active", "recheck_at": None},
            {"memory_key": "runbook", "status": "active", "recheck_at": _NOW + timedelta(days=9)},
        ]

    monkeypatch.setattr(reads, "key_recheck_heads", parents)
    monkeypatch.setattr("server.core.datetimes.naive_utc_now", lambda: _NOW)
    due = _hit(memory_key="chunk:memory.set:incident:2", source="chunk")
    ahead = _hit(memory_key="chunk:memory.set:runbook:0", source="chunk")
    turn = _hit(memory_key="chunk:s:1", source="chunk")  # a conversation's: no fact
    # The same key's passage from a namespace the ask also reads is that namespace's.
    elsewhere = _hit(memory_key="chunk:memory.set:incident:2", source="chunk", namespace="b")
    search = SimpleNamespace(org="o", namespace="ns", scope="private", agent="a", user_id=None)
    run = SimpleNamespace(search_input=search, ranked=[due, ahead, turn, elsewhere])
    await pool._mark_recheck(run)
    assert sorted(asked) == [
        ("o", "b", ["incident"], "a", None),
        ("o", "ns", ["incident", "runbook"], "a", None),
    ]
    assert not elsewhere.recheck_due and elsewhere._recheck_read
    assert elsewhere._recheck_at is None and not _has_recheck_time(elsewhere)
    assert due.recheck_due and due._recheck_at == passed and _has_recheck_time(due)
    assert not ahead.recheck_due and _has_recheck_time(ahead)
    assert not turn.recheck_due and not _has_recheck_time(turn)
    assert due_keys(run.ranked, [due.memory_key, ahead.memory_key]) == [due.memory_key]
    # A read that bounds no writer reads every writer of the key.
    asked.clear()
    due._recheck_read = False
    run.search_input = SimpleNamespace(org="o", namespace="ns", scope="shared", agent="a")
    await pool._mark_recheck(run)
    assert asked == [("o", "ns", ["incident"], None, None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "due"), [("active", True), ("superseded", False)])
async def test_a_search_hit_of_a_passage_alone_is_due_only_while_its_head_is_current(
    monkeypatch: pytest.MonkeyPatch, status: str, due: bool
) -> None:
    """Fails when a search hit that shows only a passage of a fact's memory.set chunks, and
    so carries no status of its own, reads as due from a superseded head that
    `include_superseded` serves, or carries the head's review onto the passage."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import guidance

    key = ("o", "ns", "a", "u", "s", "incident")

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        assert keys == [key]
        head = {
            "version": 3,
            "status": status,
            "source_class": "asserted",
            "verified_by": "human:reviewer",
            "verified_sha256": "c" * 64,
            "content_sha256": "c" * 64,
            "recheck_at": _NOW - timedelta(days=1),
        }
        return {key: head}

    monkeypatch.setattr(guidance, "guidance_heads", heads)
    hit = _hit(memory_key="incident", version=3, status="")
    hit._row_identity, hit._row_chunk = ("a", "u", "s"), ("a", "u", 2, "d" * 64)
    hit._chunk_typed = True
    search = MemorySearchInput(org="o", namespace="ns", query="race", include_superseded=True)
    assert await guidance.attach_search_guidance(search, [hit]) == [hit]
    assert hit.use_guidance is not None
    assert hit.recheck_due is due
    assert (hit.use_guidance.next_step == "recheck_source") is due
    # The head reads as reviewed by a person; the passage takes none of it.
    assert guidance_for_row((await heads([key]))[key]).review == "human"
    assert hit.use_guidance.review == "unknown"


@pytest.mark.asyncio
async def test_memory_get_of_a_memory_set_passage_reads_the_heads_of_its_parent_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when reading back a passage `memory.ask` cited as due answers `recheck_due`
    false: `memory.get` of a memory.set chunk reads the heads of its key as the ask does,
    and a conversation's passage, which holds no fact, reads none."""
    from server.memory.api.models_crud import MemoryGetInput
    from server.memory.app import handlers
    from server.memory.store import reads
    from server.observability import degradations

    passed = _NOW - timedelta(days=1)
    asked: list[Any] = []

    async def parents(org: str, namespace: str, keys: list[str], **kw: Any) -> list[Any]:
        asked.append((org, namespace, keys, kw.get("agent"), kw.get("user_id")))
        return [
            {"memory_key": "incident", "status": "active", "recheck_at": None},
            {"memory_key": "incident", "status": "active", "recheck_at": passed},
        ]

    class _Chunks:
        async def query_all(self, *_: Any, **__: Any) -> list[dict[str, Any]]:
            return [
                {"chunk_index": 2, "content": "a race", "parent_memory_key": "", "embedding_dim": 2}
            ]

    monkeypatch.setattr(handlers, "get_client", lambda: _Chunks())
    monkeypatch.setattr(handlers, "naive_utc_now", lambda: _NOW)
    monkeypatch.setattr(reads, "key_recheck_heads", parents)

    def read(key: str) -> Any:
        return handlers._get_chunk_with_neighbors(
            MemoryGetInput(org="o", namespace="ns", agent="a", memory_key=key)
        )

    out = await read("chunk:memory.set:incident:2")
    assert out.recheck_due and out.recheck_at == passed
    assert asked == [("o", "ns", ["incident"], None, None)]
    turn = await read("chunk:s:2")
    assert not turn.recheck_due and turn.recheck_at is None and len(asked) == 1

    async def fails(*_: Any, **__: Any) -> list[Any]:
        raise TimeoutError

    monkeypatch.setattr(reads, "key_recheck_heads", fails)
    with degradations.scoped():
        unread = await read("chunk:memory.set:incident:2")
        noted = degradations.current()
    assert unread.found and not unread.recheck_due
    assert any("recheck_state_unread" in n for n in noted)


def test_a_passage_takes_its_time_from_the_heads_still_served() -> None:
    """Fails when a head past its `valid_to` or expiry, never due, lends a passage its
    earlier recheck time: the read would answer a time long past beside `recheck_due`
    false, or a due date earlier than the due head's."""
    lapsed = {"status": "active", "recheck_at": _NOW - timedelta(days=30)}
    current = {"status": "active", "recheck_at": _NOW + timedelta(days=9)}
    heads = [
        {**lapsed, "valid_to": _NOW - timedelta(days=1)},
        {**lapsed, "expires_at": _NOW - timedelta(days=1)},
        current,
    ]
    assert recheck.passage_fields(heads, _NOW) == {
        "recheck_at": current["recheck_at"],
        "recheck_due": False,
    }
    due = {"status": "active", "recheck_at": _NOW - timedelta(days=1)}
    assert recheck.passage_fields([*heads, due], _NOW) == {
        "recheck_at": due["recheck_at"],
        "recheck_due": True,
    }
    assert recheck.passage_fields(heads[:2], _NOW) == {"recheck_at": None, "recheck_due": False}


def test_a_hit_whose_guidance_was_dropped_still_keeps_the_precedent_check() -> None:
    from server.memory.app.precedents import _has_recheck_time

    hit = _hit(use_guidance=None)  # a whole body served under `bodies=unit` drops it
    hit._recheck_at, hit._recheck_read = _NOW + timedelta(days=9), True
    assert _has_recheck_time(hit)
    assert not _has_recheck_time(_hit())


@pytest.mark.asyncio
async def test_an_ask_whose_head_read_fails_answers_with_its_rows_unmarked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app.ask import pool
    from server.memory.store import reads
    from server.observability import degradations

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        raise TimeoutError

    monkeypatch.setattr(reads, "guidance_heads", heads)
    injected = _hit(memory_key="injected")
    injected._row_identity = ("a", "-", "-")
    run = SimpleNamespace(search_input=SimpleNamespace(org="o", namespace="ns"), ranked=[injected])
    with degradations.scoped():
        await pool._mark_recheck(run)
        noted = degradations.current()
    assert not injected.recheck_due and injected._recheck_at is None
    assert any("recheck_state_unread" in n for n in noted)


def test_a_fact_row_whose_recheck_state_no_read_settled_keeps_an_answer_out_of_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import after_write, precedents

    scheduled: list[str] = []

    def schedule(coro: Any, *, name: str) -> None:
        coro.close()
        scheduled.append(name)

    monkeypatch.setattr(after_write, "schedule", schedule)

    def store(hit: _MemorySearchHit) -> int:
        scheduled.clear()
        hit._row_identity, hit._row_content_sha256 = ("a", "-", "-"), "c" * 64
        precedents.schedule_store(
            "k",
            org="o",
            namespace="ns",
            question="How many requests a minute?",
            shape_sha256="s",
            answer="600",
            cited_keys=[hit.memory_key],
            window=[hit],
        )
        return len(scheduled)

    read = _hit(version=3)
    read._recheck_read = True
    assert store(read) == 1
    # The head read failed or timed out: the row may hold a time nobody saw.
    assert store(_hit(version=3)) == 0
    # A chunk is no fact row and a shared copy holds no recheck time: neither has one to miss.
    assert store(_hit(version=3, memory_key="chunk:s:1", source="chunk")) == 1
    # A passage of a fact's memory.set chunks holds its parent's recheck time.
    passage = _hit(version=3, memory_key="chunk:memory.set:incident:2", source="chunk")
    assert store(passage) == 0
    passage._recheck_read = True
    assert store(passage) == 1
    shared = _hit(version=3)
    shared._row_identity = (SHARED_AGENT, "-", "-")
    assert not precedents._has_recheck_time(shared)


def test_a_restore_keeps_the_recheck_time_of_a_redacted_row() -> None:
    """Fails when a restore drops the recheck time of a redacted row its snapshot holds:
    the source's next value over that head carries the cadence forward, so the restored
    key's would differ."""
    from server.identity.api.models import _SnapshotMemoryRow
    from server.memory.app.snapshot_rows import restore_rows

    def restored(**over: Any) -> dict[str, Any]:
        row = _SnapshotMemoryRow(
            memory_id="55555555-5555-5555-5555-555555555555",
            agent="-",
            user_id="-",
            session_id="-",
            run_id="-",
            memory_key="deploy_window",
            memory_type="semantic",
            value='"v"',
            confidence=1.0,
            source_trace="",
            pinned=False,
            recheck_at=_NOW,
            recheck_after_seconds=_WEEK,
            **over,
        )
        (out,) = restore_rows(
            [row], org="o", target_namespace="n", rebind_agent=None, version_base=7, actor="a"
        )
        return {k: out[k] for k in ("recheck_at", "recheck_after_seconds")}

    held = {"recheck_at": _NOW, "recheck_after_seconds": _WEEK}
    assert restored() == held
    assert restored(redacted_at=_NOW) == held


def test_a_copy_into_another_namespace_carries_the_sources_recheck_time() -> None:
    from server.memory.app.copy_ops import copied_memory_row

    held = _columns(_NOW + timedelta(days=2), _WEEK)
    row = copied_memory_row(
        _row(**held),
        org="o",
        namespace="other",
        agent="claude-code",
        memory_key="deploy_window",
        memory_id="22222222-2222-2222-2222-222222222222",
        version=200,
        value=json.dumps("v"),
        from_memory_id=None,
        from_namespace="ns",
        actor="human:ana",
        now=_NOW,
    )
    assert {k: row[k] for k in held} == held


@pytest.mark.parametrize(
    ("held", "sent"),
    [
        (_columns(_NOW + timedelta(days=7), _WEEK), _columns(_NOW - timedelta(days=1), _WEEK)),
        (_columns(None), _columns(_NOW - timedelta(days=1))),
        (_columns(_NOW + timedelta(days=7), _WEEK), _columns(None)),
        (_columns(_NOW + timedelta(days=7), _WEEK), _columns(_NOW + timedelta(days=30), _WEEK)),
    ],
    ids=["earlier", "set where none was", "cleared", "later"],
)
def test_an_agent_may_change_the_recheck_time_of_a_protected_memory(
    held: dict[str, Any], sent: dict[str, Any]
) -> None:
    """A recheck time flags a memory for a check and changes neither its text nor whether
    it is served, so protection, which guards those, lets an agent set, move or clear it
    (docs/features/memory/conflicts-and-refusal.md#protected-memories)."""
    from server.memory.domain import protection

    head = _attested(**held)
    assert protection.held_by(head, now=_NOW) == "verification"
    assert protection.refused_change(head.model_copy(update=sent), head) == ""
