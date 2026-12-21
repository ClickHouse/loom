# ruff: noqa: F811 — the `store` fixture is imported and named in signatures
"""Storing what a golden-parameter probe found (`cards.write_probe`): the operation's row
carried forward one version past it through the one write path, its failures in a row
counted, the change of state audited once; nothing written for a row probed within the
spacing, one no longer active, a registration removed, rotated or serving another spec, or
while an erasure of the namespace runs; and a write that waits for the namespace's claim
while another holds it."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core.errors import ErasureRunningError, OverloadedError
from server.live.app import cards, registrations
from server.live.domain.model import Operation, SourceRow
from server.live.domain.probes import ProbeOutcome
from server.live.store import specs as spec_store
from server.live.store.sources import SPEC_COLUMNS
from server.live.store.specs import DueOp
from tests.unit.test_live_sources import Store, store  # noqa: F401 — fixture reuse

_AT = datetime(2026, 3, 1, 12, 0)
_OP = Operation(id="errors", kind="query", title="Errors", description="Errors by service.")
_DUE = DueOp("acme", "team", "events", "d1", _OP)
_FAILING = ProbeOutcome("failing", "upstream_error:unknown_identifier")


def stored_op(**changes: Any) -> dict[str, Any]:
    """An approved operation's stored row, every column."""
    row = dict.fromkeys(SPEC_COLUMNS, "") | {
        "org": "acme",
        "namespace": "team",
        "source_name": "events",
        "spec_digest": "d1",
        "operation": "errors",
        "version": 10,
        "deleted": 0,
        "state": "active",
        "definition": "{}",
        "tags": [],
        "probe_state": "ok",
        "probed_at": _AT - timedelta(hours=1),
        "probe_reason": "",
        "consecutive_failures": 0,
        "approved_at": _AT - timedelta(days=1),
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "source_class": "asserted",
        "updated_at": _AT - timedelta(hours=1),
    }
    return row | changes


def newest_op(store: Store) -> dict[str, Any]:
    return max(store.specs, key=lambda r: r["version"])


@pytest.fixture
def audited(store: Store, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """The audit rows written, and an operation's stored row read from `store.specs`, the
    newest version of its key."""
    rows: list[tuple[str, dict[str, Any]]] = []

    async def emit(event: str, **kw: Any) -> str:
        rows.append((event, kw))
        return ""

    async def op_row(
        org: str, ns: str, name: str, digest: str, op: str, **_: Any
    ) -> dict[str, Any] | None:
        mine = [
            r
            for r in store.specs
            if (r["org"], r["namespace"], r["source_name"], r["spec_digest"], r["operation"])
            == (org, ns, name, digest, op)
        ]
        return dict(max(mine, key=lambda r: r["version"])) if mine else None

    monkeypatch.setattr(cards.audit, "emit", emit)
    monkeypatch.setattr(spec_store, "op_row", op_row)
    return rows


@pytest.fixture(autouse=True)
def _seeded(store: Store, audited: list[tuple[str, dict[str, Any]]]) -> None:
    """A ready registration serving the spec `d1`, and its operation's row."""
    store.seed(active_spec="d1", check_state="ready")
    store.specs.append(stored_op())


def _row(store: Store) -> SourceRow:
    head = store.newest("acme", "team", "events")
    assert head is not None
    return SourceRow.of(head)


async def test_a_turn_to_failing_is_written_once_and_audited(
    store: Store, audited: list[tuple[str, dict[str, Any]]]
) -> None:
    assert await cards.write_probe(_row(store), _DUE, _FAILING, at=_AT) is True
    written = newest_op(store)
    assert written == stored_op() | {
        "version": 11,
        "probe_state": "failing",
        "probed_at": _AT,
        "probe_reason": "upstream_error:unknown_identifier",
        "consecutive_failures": 1,
        "actor": "system:live",
        "updated_at": _AT,
    }
    [(event, kw)] = audited
    assert event == "live.probe"
    assert (kw["org"], kw["namespace"], kw["actor"]) == ("acme", "team", "system:live")
    assert kw["subject"] == {
        "source_id": "src-1",
        "source_name": "events",
        "operation": "errors",
        "spec_digest": "d1",
        "state": "failing",
        "reason": "upstream_error:unknown_identifier",
        "consecutive_failures": 1,
    }

    # A probe an interval later that fails alike counts the failure and audits nothing.
    later = _AT + timedelta(seconds=300)
    assert await cards.write_probe(_row(store), _DUE, _FAILING, at=later) is False
    assert newest_op(store)["consecutive_failures"] == 2 and len(audited) == 1
    # One that passes resets the count and is audited.
    passed = later + timedelta(seconds=300)
    assert await cards.write_probe(_row(store), _DUE, ProbeOutcome("ok"), at=passed) is True
    assert (newest_op(store)["probe_state"], newest_op(store)["consecutive_failures"]) == ("ok", 0)
    assert [kw["subject"]["state"] for _, kw in audited] == ["failing", "ok"]


async def test_a_row_probed_within_the_spacing_is_left_as_it_is(
    store: Store, audited: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cards.settings, "source_probe_interval_seconds", 300)
    store.specs[:] = [stored_op(probed_at=_AT - timedelta(seconds=269))]
    assert await cards.write_probe(_row(store), _DUE, _FAILING, at=_AT) is None
    assert len(store.specs) == 1 and audited == []
    # With the spacing lowered at run time, the same row is due.
    monkeypatch.setattr(cards.settings, "source_probe_interval_seconds", 60)
    assert await cards.write_probe(_row(store), _DUE, _FAILING, at=_AT) is True
    assert len(store.specs) == 2


@pytest.mark.parametrize(
    ("registration", "operation"),
    [
        ({}, {"state": "retired"}),
        ({}, {"deleted": 1}),
        ({"deleted": 1, "credential_enc": ""}, {}),
        ({"active_spec": "d2"}, {}),
        ({"source_id": "src-2"}, {}),
        ({"generation": 4}, {}),  # rotated: maybe another login or target
    ],
)
async def test_nothing_is_written_for_an_operation_that_no_longer_serves(
    store: Store,
    audited: list[tuple[str, dict[str, Any]]],
    registration: dict[str, Any],
    operation: dict[str, Any],
) -> None:
    row = _row(store)  # as the probe read it
    store.specs[:] = [stored_op(**operation)]
    if registration:
        store.seed(**{"active_spec": "d1", "check_state": "ready"} | registration)
    assert await cards.write_probe(row, _DUE, _FAILING, at=_AT) is None
    assert len(store.specs) == 1 and audited == []


async def test_a_probe_row_is_refused_while_the_namespace_is_erased(
    store: Store, audited: list[tuple[str, dict[str, Any]]]
) -> None:
    store.erasing = True
    with pytest.raises(ErasureRunningError):
        await cards.write_probe(_row(store), _DUE, _FAILING, at=_AT)
    assert len(store.specs) == 1 and audited == []


async def test_a_write_waits_for_the_claim_another_holds(
    store: Store, audited: list[tuple[str, dict[str, Any]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    claim = "live.sources/acme/team"
    store.held.add(claim)

    async def release() -> None:
        await asyncio.sleep(0.1)
        store.held.discard(claim)

    released = asyncio.create_task(release())
    assert await cards.write_probe(_row(store), _DUE, _FAILING, at=_AT) is True
    await released
    # Held past the wait, the write refuses and writes nothing.
    monkeypatch.setattr(registrations, "WRITE_WAIT_S", 0.05)
    store.held.add(claim)
    with pytest.raises(OverloadedError):
        await cards.write_probe(_row(store), _DUE, _FAILING, at=_AT + timedelta(hours=1))
    assert len(store.specs) == 2
