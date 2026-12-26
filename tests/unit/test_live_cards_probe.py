"""A live registration's catalogue card reads `failed` while one of its operations, shown
to the reader or not, failed its scheduled probe three times in a row, in the same three
statements whatever the number of registrations."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

import pytest

from server.live.app import broker, registrations
from server.live.app import cards as live_cards
from server.live.domain import probes
from server.live.store import specs as spec_store
from server.settings import settings
from tests.fixtures.live.clickhouse import clickhouse_registration, source_row
from tests.fixtures.live.registrations import reach, stored_override
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_live_cards import _keys_spec

_NOW = datetime(2026, 1, 2, 3, 4, 5)
_NAMESPACES = ("alpha", "beta", "gamma")


@pytest.mark.parametrize(
    ("failures", "failed"),
    [([0, probes.PROBE_FAILURES_FAILED], True), ([2, 2], False), ([], False)],
)
def test_one_operation_at_the_count_fails_its_registration(
    failures: list[int], failed: bool
) -> None:
    assert probes.registration_failed(failures) is failed


def _world(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    *,
    failures: Mapping[tuple[str, str], int] | None = None,
    rows_kw: Mapping[str, dict[str, Any]] | None = None,
) -> RecordingCH:
    """`count` registrations over three namespaces, each operation's failing probes in a
    row from `failures` by (registration, operation) and each row's columns over
    `rows_kw` by registration."""
    parsed, _ = _keys_spec()
    failures, rows_kw = failures or {}, rows_kw or {}
    rows, ops, headers = [], [], []
    for i in range(count):
        name = f"src{i:03d}"
        row = source_row(
            clickhouse_registration(name, namespace=_NAMESPACES[i % 3]),
            active_spec=parsed.digest,
            **rows_kw.get(name, {}),
        )
        rows.append(row.columns())
        stored = spec_store.pending_rows(row, parsed, actor="human:admin", now=_NOW)
        headers += [r for r in stored if r["operation"] == ""]
        ops += [
            r | {"consecutive_failures": failures.get((name, r["operation"]), 0)}
            for r in stored
            if r["operation"] != ""
        ]
    ch = (
        RecordingCH()
        .on("FROM loom.live_sources FINAL", rows)
        .on("operation != ''", ops)
        .on("operation = ''", headers)
        .install(monkeypatch)
    )
    registrations._ROWS.clear()
    live_cards._OPS.clear()
    return ch


async def _never(*_: Any, **__: Any) -> Any:
    raise AssertionError("a card reads its operations with the others, not one by one")


async def test_a_hidden_operation_failing_marks_its_card_failed_in_three_statements(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _world(
        monkeypatch,
        200,
        failures={("src000", "event"): probes.PROBE_FAILURES_FAILED, ("src001", "recent"): 2},
    )
    monkeypatch.setattr(spec_store, "active_ops", _never)
    # The reader is no admin in alpha, so src000's admin-only operation stays hidden.
    monkeypatch.setattr(broker, "request_reach", lambda auth: reach(alpha=False))
    found = await live_cards.LiveCards().cards("acme", list(_NAMESPACES))
    assert len(found) == 200 and len(ch.calls) <= 3
    by_name = {c.name: c for c in found}
    hidden = by_name["src000"]
    assert hidden.state == "failed"
    assert hidden.live is not None and "event" not in [o.id for o in hidden.live.operations]
    assert {c.state for c in found if c.name != "src000"} == {"current"}


async def test_a_registration_that_does_not_serve_keeps_its_own_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pending, refused or failing registration's card reads current, or one
    held for its environment tier reads as serving, though every call answers
    `unavailable: tier_mismatch`."""
    monkeypatch.setattr(settings, "environment_tier", "staging")
    failing = probes.PROBE_FAILURES_FAILED
    _world(
        monkeypatch,
        5,
        failures={(f"src{i:03d}", "recent"): failing for i in range(3)},
        rows_kw={
            "src000": {"check_state": "pending"},
            "src001": {"check_state": "refused"},
            "src003": {"tier": "production"},
            "src004": {"tier": "production", "tier_override": stored_override()},
        },
    )
    monkeypatch.setattr(broker, "request_reach", lambda auth: reach())
    found = await live_cards.LiveCards().cards("acme", list(_NAMESPACES))
    assert {c.name: c.state for c in found} == {
        "src000": "unknown",
        "src001": "not_syncing",
        "src002": "failed",
        "src003": "not_syncing",
        "src004": "current",
    }
