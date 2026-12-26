"""The broker reads a leg's credential mode from its operation, else its registration: a
person's operation is skipped for an audience, and a service operation under a person's
registration runs as the service, its audit row naming the operation's mode. Whom a
person's operation reads as: `test_live_broker_identity`."""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any

import pytest

from server.live.app import broker
from server.live.domain.leg_identity import SERVICE
from server.live.domain.model import Leg, effective_mode, op_mode
from tests.fixtures.live.audit import audit_rows, drained
from tests.fixtures.live.engine import ScriptedEngine
from tests.fixtures.live.registrations import leg, operation, reach, registration


@pytest.fixture
def engine() -> ScriptedEngine:
    return ScriptedEngine()


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    return audit_rows(monkeypatch)


def _with_mode(reg_mode: str, own_mode: str | None, engine: ScriptedEngine) -> Leg:
    op = replace(operation(), credential_mode=own_mode)
    return leg(registration(credential_mode=reg_mode), engine, op=op)  # type: ignore[arg-type]


def test_effective_mode(engine: ScriptedEngine) -> None:
    assert effective_mode(_with_mode("service", "connected", engine)) == "connected"
    assert effective_mode(_with_mode("connected", "none", engine)) == "none"
    assert effective_mode(_with_mode("obo", None, engine)) == "obo"
    search = leg(registration(credential_mode="obo"), engine)
    assert effective_mode(search) == "obo"
    # The one rule, for a leg and for an operation of a registration alike.
    assert op_mode(None, registration(credential_mode="connected")) == "connected"
    assert op_mode(replace(operation(), credential_mode="none"), registration()) == "none"


async def test_a_person_operation_is_skipped_for_an_audience(engine: ScriptedEngine) -> None:
    one = _with_mode("service", "obo", engine)
    narrowed = replace(reach(), narrowed=True)
    [result] = await broker.run([one], time.monotonic() + 2, narrowed)
    assert (result.state, result.reason) == ("skipped", "audience")


async def test_a_service_operation_under_a_person_registration_runs_as_the_service(
    engine: ScriptedEngine, rows: list[dict[str, Any]]
) -> None:
    one = _with_mode("connected", "service", engine)
    [result] = await broker.run([one], time.monotonic() + 2, reach(person=""))
    assert result.state == "searched"
    assert engine.contexts[one.id].identity == SERVICE
    await drained()
    [row] = [r for r in rows if r["event"] == "live.leg"]
    assert row["subject"]["credential_mode"] == "service"
