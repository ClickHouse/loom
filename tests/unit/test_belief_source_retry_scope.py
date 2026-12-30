"""The repair of a capture's failed evidence link (`memory_belief_sources`) links the rows
the capture linked: those of its keys under its identity, which `loom.memory` holds once a
key. `loom.memory_belief_sources` keeps one link per key and turn (its sort key holds no
memory id), so a second row of a key would take the capture's turns and, under FINAL or
once the parts merge, leave one of the two rows without its link. The failure records the
capture's session; one an older build recorded names it only in its source name."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app import projection_failures as pf
from server.memory.app.pipeline_state import WorkflowState
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

MINE = "00000000-0000-0000-0000-000000000001"
MINE_TOO = "00000000-0000-0000-0000-000000000002"
OTHER_USER = "00000000-0000-0000-0000-000000000003"
OTHER_SESSION = "00000000-0000-0000-0000-000000000004"
TURN = "00000000-0000-0000-0000-0000000000e1"

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")


@pytest.fixture(autouse=True)
def _no_erasure(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.unit.claims_fake import no_erasure

    no_erasure(monkeypatch)


def _store(tmp_path: Path, *rows: tuple[str, str, str, str]) -> KeptCH:
    """A store whose `loom.memory` holds `rows`, each (user, session, key, memory id) in
    org `o`, namespace `n`, agent `a`, and no evidence link."""
    values = ", ".join(
        f"('o', 'n', 'a', '{user}', '{session}', '{key}', '{memory_id}', 1)"
        for user, session, key, memory_id in rows
    )
    return KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_belief_sources"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version) VALUES {values}",
    )


def _failure(keys: list[str], **payload: Any) -> pf.ProjectionFailureRow:
    """The failure user `u1`'s capture in session `s1` recorded for `keys`."""
    return pf.ProjectionFailureRow(
        failure_id="f1",
        org="o",
        namespace="n",
        agent="a",
        projection="memory_belief_sources",
        source_operation="memory.set_from_messages",
        source_resource_id="memory.set_from_messages:s1:-",
        memory_keys=keys,
        error_type="RuntimeError",
        error_message="insert failed",
        payload={"evidence_ids": [TURN], "user_id": "u1", **payload},
    )


_LINKS = (
    "SELECT memory_key, toString(memory_id) AS memory_id, toString(evidence_id) AS evidence_id"
    " FROM loom.memory_belief_sources"
)


@needs_clickhouse
@pytest.mark.parametrize("recorded", [{"session_id": "s1"}, {}], ids=["session", "source_name"])
async def test_a_retry_links_no_other_users_or_sessions_row_of_the_capture_key(
    tmp_path: Path, recorded: dict[str, str]
) -> None:
    """Fails when the repair links a row of the capture's key that the capture did not
    write: another user's row in its session, or its user's row in another session, would
    take the capture's turns as its evidence. Read with no FINAL, so every link the retry
    wrote shows, also one a merge would later replace. A failure that names no session (an
    older build's) is retried under the session its source name holds."""
    ch = _store(
        tmp_path,
        ("u1", "s1", "k1", MINE),
        ("u2", "s1", "k1", OTHER_USER),
        ("u1", "s2", "k1", OTHER_SESSION),
    )
    assert (await pf._retry(_failure(["k1"], **recorded), ch=ch)).resolved
    assert await ch.query_all(_LINKS) == [
        {"memory_key": "k1", "memory_id": MINE, "evidence_id": TURN}
    ]


@needs_clickhouse
async def test_each_memory_the_retry_links_keeps_its_link_under_final(tmp_path: Path) -> None:
    """Fails when a memory the capture wrote loses its link under FINAL or after a merge:
    a second row of its key linked in the same insert shares the link's sort key and
    created_at, and the table keeps one of them."""
    ch = _store(
        tmp_path,
        ("u1", "s1", "k1", MINE),
        ("u1", "s1", "k2", MINE_TOO),
        ("u2", "s1", "k1", OTHER_USER),
    )
    assert (await pf._retry(_failure(["k1", "k2"], session_id="s1"), ch=ch)).resolved
    expected = [
        {"memory_key": "k1", "memory_id": MINE, "evidence_id": TURN},
        {"memory_key": "k2", "memory_id": MINE_TOO, "evidence_id": TURN},
    ]
    assert await ch.query_all(f"{_LINKS} FINAL ORDER BY memory_key") == expected
    await ch.execute("OPTIMIZE TABLE loom.memory_belief_sources FINAL")
    assert await ch.query_all(f"{_LINKS} ORDER BY memory_key") == expected


async def test_a_failed_link_is_recorded_with_the_capture_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a capture's failed evidence link is recorded without its session: the
    retry would read it from the source name, whose `:` separators a session id may hold."""
    from server.memory.app.extract import handler
    from tests.unit.test_extraction_stored_apart import project

    failures: list[dict[str, Any]] = []

    async def link(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("insert failed")

    async def record(_input: Any, **kw: Any) -> None:
        failures.append(kw)

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", link)
    monkeypatch.setattr(handler, "record_input_projection_failure", record)
    monkeypatch.setattr(handler, "write_memory_chunks", nothing)
    monkeypatch.setattr(handler, "_write_session_summary", nothing)
    request = MemorySetFromMessagesInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="u1",
        session_id="chat:s1",
        messages=[{"content": "hi"}],
    )
    state = WorkflowState(written=[{"memory_key": "k1", "memory_id": MINE, "version": 1}])
    msgs = [{"role": "user", "content": "hi"}]
    await project(request, msgs, state, [TURN], handler._Turns(request))
    (failure,) = [f for f in failures if f["projection"] == "memory_belief_sources"]
    assert failure["memory_keys"] == ["k1"]
    assert failure["payload"] == {"evidence_ids": [TURN], "session_id": "chat:s1"}
