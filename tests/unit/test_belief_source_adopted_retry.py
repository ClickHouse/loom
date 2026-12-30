"""The repair of a capture's failed evidence link (`memory_belief_sources`) links the stored
undecided memories the capture adopted as well as the rows it wrote. An adopted memory is
a row of an earlier session that the capture revised into a user's decision
(`pipeline._adopt`); it keeps its session, so the read of the capture's keys under its
session never finds it. The failure names each adopted row by its key and id
(`adopted`), and the retry links those rows under the capture's agent and user alone,
after reading the capture's session as for its own rows. A failure an older build
recorded names no adopted row: the retry links what it names, and gives up one that names
no row at all, since no later pass can tell which rows its capture adopted."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app import projection_failures as pf
from server.memory.app.pipeline_state import WorkflowState
from tests.unit.test_belief_source_retry_scope import (
    _LINKS,
    MINE,
    OTHER_SESSION,
    OTHER_USER,
    TURN,
    _failure,
    _store,
    needs_clickhouse,
)

ADOPTED = "00000000-0000-0000-0000-0000000000a1"


@pytest.fixture(autouse=True)
def _no_erasure(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.claims_fake import no_erasure

    no_erasure(monkeypatch)


@needs_clickhouse
@pytest.mark.parametrize("own", [["k1"], []], ids=["wrote_and_adopted", "adopted_only"])
async def test_a_retry_links_the_memory_the_capture_adopted(tmp_path: Path, own: list[str]) -> None:
    """Fails when the repair leaves a memory the capture adopted without the link the
    capture lost: the adopted row is the capture's user's row of an earlier session, which
    the read of the capture's keys under its session does not find. Another user's row of
    the adopted key, and the user's row of that key in a third session, take no link. A
    capture that wrote nothing new and only adopted records no key at all."""
    ch = _store(
        tmp_path,
        ("u1", "s1", "k1", MINE),
        ("u1", "s0", "k2", ADOPTED),
        ("u2", "s0", "k2", OTHER_USER),
        ("u1", "s3", "k2", OTHER_SESSION),
    )
    failure = _failure(own, session_id="s1", adopted=[["k2", ADOPTED]])
    assert (await pf._retry(failure, ch=ch)).resolved
    linked = [{"memory_key": "k1", "memory_id": MINE, "evidence_id": TURN}] if own else []
    linked.append({"memory_key": "k2", "memory_id": ADOPTED, "evidence_id": TURN})
    assert await ch.query_all(f"{_LINKS} ORDER BY memory_key") == linked


@needs_clickhouse
async def test_a_retry_links_no_adopted_row_outside_the_capture_user(tmp_path: Path) -> None:
    """Fails when the repair links an adopted row by its id alone: a failure naming
    another user's row would give that row the capture's turns as its evidence, while a
    capture adopts only rows of its own agent and user."""
    ch = _store(tmp_path, ("u1", "s1", "k1", MINE), ("u2", "s0", "k2", OTHER_USER))
    failure = _failure(["k1"], session_id="s1", adopted=[["k2", OTHER_USER]])
    assert (await pf._retry(failure, ch=ch)).resolved
    assert await ch.query_all(_LINKS) == [
        {"memory_key": "k1", "memory_id": MINE, "evidence_id": TURN}
    ]


@needs_clickhouse
async def test_a_failure_naming_adopted_rows_and_no_session_links_nothing(tmp_path: Path) -> None:
    """Fails when a failure whose capture's session does not read still links the rows it
    adopted: the retry gives up every failure whose session it cannot read, before any
    read, as for the rows the capture wrote."""
    ch = _store(tmp_path, ("u1", "s0", "k2", ADOPTED))
    failure = dataclasses.replace(
        _failure([], adopted=[["k2", ADOPTED]]),
        source_resource_id="memory.set_from_messages:proj:42:-",
    )
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (
        False,
        True,
        pf.UNREAD_SESSION,
    )
    assert await ch.query_all(_LINKS) == []


@needs_clickhouse
async def test_an_older_failure_that_names_no_row_is_given_up(tmp_path: Path) -> None:
    """Fails when the repair keeps retrying, or links anything for, a failure an older
    build recorded for a capture that only adopted: it names no key and no adopted row,
    and no later pass can tell which rows its capture adopted."""
    ch = _store(tmp_path, ("u1", "s0", "k2", ADOPTED))
    retried = await pf._retry(_failure([], session_id="s1"), ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (
        False,
        True,
        pf.NO_ROWS_NAMED,
    )
    assert await ch.query_all(_LINKS) == []


@pytest.mark.parametrize("written", [["k1"], []], ids=["wrote_and_adopted", "adopted_only"])
async def test_a_failed_link_names_the_memories_the_capture_adopted(
    monkeypatch: pytest.MonkeyPatch, written: list[str]
) -> None:
    """Fails when a pipeline capture's failed evidence link is recorded without the rows
    it adopted: the retry reads the capture's keys under its session, and an adopted row
    is in another session, so it would stay without its link."""
    from server.memory.app.extract import handler
    from tests.unit.test_extraction_stored_apart import project
    from tests.unit.test_set_from_messages_fail_closed import _stub_projections

    _stub_projections(monkeypatch)
    failures: list[dict[str, Any]] = []

    async def link(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("insert failed")

    async def record(_input: Any, **kw: Any) -> None:
        failures.append(kw)

    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", link)
    monkeypatch.setattr(handler, "record_input_projection_failure", record)
    msgs = [{"role": "user", "content": "we go with the ledger export"}]
    request = MemorySetFromMessagesInput(
        org="o", namespace="n", agent="a", user_id="u1", session_id="s1", messages=msgs
    )
    state = WorkflowState(
        written=[{"memory_key": k, "memory_id": MINE, "version": 1} for k in written]
    )
    state.adopted_links = [("k2", ADOPTED, {"value": "Export from the ledger"})]
    await project(request, msgs, state, [TURN], handler._Turns(request))
    [linked] = [f for f in failures if f["projection"] == "memory_belief_sources"]
    assert linked["memory_keys"] == written
    assert linked["payload"] == {
        "evidence_ids": [TURN],
        "session_id": "s1",
        "adopted": [["k2", ADOPTED]],
    }
