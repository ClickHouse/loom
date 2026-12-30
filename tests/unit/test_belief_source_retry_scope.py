"""The repair of a capture's failed evidence link (`memory_belief_sources`) links the rows
the capture linked: those of its keys under its identity, which `loom.memory` holds once a
key. `loom.memory_belief_sources` keeps one link per key and turn (its sort key holds no
memory id), so a second row of a key would take the capture's turns and, under FINAL or
once the parts merge, leave one of the two rows without its link. The failure records the
capture's session; one an older build recorded names it only in its source name, read when
the name splits into exactly its operation, session and run. Otherwise the retry, and a
chunk retry alike, reads and writes nothing and gives the failure up as `unread_session`,
since the name does not tell the session apart. A chunk retry reads the source's turns
under the capture's session alone."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app import projection_failures as pf
from server.memory.app.pipeline_state import WorkflowState
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

MINE = "00000000-0000-0000-0000-000000000001"
MINE_TOO = "00000000-0000-0000-0000-000000000002"
OTHER_USER = "00000000-0000-0000-0000-000000000003"
OTHER_SESSION = "00000000-0000-0000-0000-000000000004"
TURN = "00000000-0000-0000-0000-0000000000e1"
OTHER_TURN = "00000000-0000-0000-0000-0000000000e2"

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


# The source name an older build's failure holds for a capture whose session id holds `:`,
# that session, and the row a read of part of the name as the session would take: `proj`'s
# for `proj:42`, and the row of no session for `:42`.
_UNREAD = [
    ("memory.set_from_messages:proj:42:-", "proj:42", ("u1", "proj", "k1", MINE)),
    ("memory.set_from_messages::42:-", ":42", ("u1", "-", "k1", MINE)),
]
_UNREAD_IDS = ["proj:42", ":42"]


@needs_clickhouse
@pytest.mark.parametrize(("source", "session", "row"), _UNREAD, ids=_UNREAD_IDS)
async def test_a_failure_whose_source_name_holds_no_exact_session_links_nothing(
    tmp_path: Path, source: str, session: str, row: tuple[str, str, str, str]
) -> None:
    """Fails when an older build's failure that names no session is retried under a session
    read from part of its source name: that session's row of the key would take the
    capture's turns. The failure is given up as `unread_session`, since the name does not
    tell the session apart."""
    ch = _store(tmp_path, row)
    failure = dataclasses.replace(_failure(["k1"]), source_resource_id=source)
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned) == (False, True)
    assert retried.reason == pf.UNREAD_SESSION
    assert await ch.query_all(_LINKS) == []


# A turn another capture stored under the same source name: session `proj` with run `42:-`
# spells the name of session `proj:42` with run `-`.
OTHER_TURN = "00000000-0000-0000-0000-0000000000e2"


@needs_clickhouse
@pytest.mark.parametrize(("source", "session", "row"), _UNREAD, ids=_UNREAD_IDS)
async def test_a_chunk_retry_whose_source_name_holds_no_exact_session_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    session: str,
    row: tuple[str, str, str, str],
) -> None:
    """Fails when an older build's failed chunk write that names no session is retried
    under a session read from part of its source name. The retry reads the turns under
    that session: `proj` for `proj:42` finds none of the capture's turns, which are stored
    under `proj:42`, and finds those of a capture in session `proj` whose run id spells the
    same name, which it would chunk as this capture's; `-` for `:42` finds none. The
    failure is given up as `unread_session`, with no chunk written."""
    from tests.unit.test_apart_turns_sql import _chunking

    turns = [f"('o', 'n', 'a', 'u1', '{session}', '{source}', '{TURN}', 'user', 'the launch')"]
    if row[1] == "proj":  # no capture in session `-` spells `::42:-`
        turns.append(
            f"('o', 'n', 'a', 'u1', 'proj', '{source}', '{OTHER_TURN}', 'user', 'a budget')"
        )
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
        ddl_less_vector_codec("memory_chunks"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, version) VALUES ('o', 'n', 'a', '{}', '{}', '{}', '{}', 1)".format(*row),
        "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
        f" source_resource_id, evidence_id, role, content) VALUES {', '.join(turns)}",
    )
    _chunking(monkeypatch, ch)
    failure = dataclasses.replace(
        _failure(["k1"]), projection="memory_chunks", source_resource_id=source, payload={}
    )
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned) == (False, True)
    assert retried.reason == pf.UNREAD_SESSION
    assert await ch.query_all("SELECT session_id FROM loom.memory_chunks") == []


async def test_a_chunk_link_retry_whose_source_name_holds_no_exact_session_sends_nothing() -> None:
    """Fails when the repair of a failed chunk link insert that names no session reads and
    links the chunks of a session taken from part of a source name: `proj:42` read as
    `proj`. It sends no statement and gives the failure up as `unread_session`."""

    class Unsent:
        async def query_all(self, sql: str, *_a: Any, **_k: Any) -> list[Any]:
            raise AssertionError(f"read sent: {sql}")

        async def insert(self, table: str, *_a: Any, **_k: Any) -> None:
            raise AssertionError(f"insert sent: {table}")

    failure = dataclasses.replace(
        _failure(["k1"]),
        projection="memory_chunk_sources",
        source_resource_id="memory.set_from_messages:proj:42:-",
        payload={"chunk_count": 1, "source_resource_id": "memory.set_from_messages:proj:42"},
    )
    retried = await pf._retry(failure, ch=Unsent())
    assert (retried.resolved, retried.abandoned) == (False, True)
    assert retried.reason == pf.UNREAD_SESSION


@needs_clickhouse
async def test_a_chunk_retry_reads_the_turns_of_the_capture_session_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the repair of a failed chunk write reads every turn stored under its
    source name: session `a` with run `b:c` and session `a:b` with run `c` spell the same
    name, so the capture's chunks would copy the other capture's turn."""
    from tests.unit.test_apart_turns_sql import _chunking

    source = "memory.set_from_messages:a:b:c"
    turns = ", ".join(
        f"('o', 'n', 'a', 'u1', '{session}', '{source}', '{turn}', 'user', '{text}')"
        for session, turn, text in (
            ("a", OTHER_TURN, "the budget review moved"),
            ("a:b", TURN, "the launch moves to the spring"),
        )
    )
    ch = KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_evidence"),
        ddl("memory_chunk_sources"),
        ddl_less_vector_codec("memory_chunks"),
        "INSERT INTO loom.memory_evidence (org, namespace, agent, user_id, session_id,"
        f" source_resource_id, evidence_id, role, content) VALUES {turns}",
    )
    _chunking(monkeypatch, ch)
    failure = dataclasses.replace(
        _failure(["k1"]),
        projection="memory_chunks",
        source_resource_id=source,
        payload={"message_count": 1, "session_id": "a:b", "user_id": "u1"},
    )
    assert (await pf._retry(failure, ch=ch)).resolved
    chunks = await ch.query_all("SELECT session_id, content FROM loom.memory_chunks")
    assert [
        (c["session_id"], "budget" in c["content"], "launch" in c["content"]) for c in chunks
    ] == [("a:b", False, True)]


async def _pipeline_capture(monkeypatch: pytest.MonkeyPatch, request: Any) -> None:
    """The projections of a pipeline capture that wrote `k1` under the call's identity."""
    from server.memory.app.extract import handler
    from tests.unit.test_extraction_stored_apart import project

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def chunks(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("insert failed")

    monkeypatch.setattr(handler, "write_memory_chunks", chunks)
    monkeypatch.setattr(handler, "_write_session_summary", nothing)
    state = WorkflowState(written=[{"memory_key": "k1", "memory_id": MINE, "version": 1}])
    msgs = [{"role": "user", "content": "hi"}]
    await project(request, msgs, state, [TURN], handler._Turns(request))


async def _record_capture(monkeypatch: pytest.MonkeyPatch, request: Any) -> None:
    """A capture in record mode (`record_schema`) that wrote the record `k1` under the
    call's identity."""
    from unittest.mock import AsyncMock

    from server.llm.client import LLMResult
    from server.memory.api.models_bulk import MemoryBulkSetOutput, _BulkSetResult
    from server.memory.app.extract import ExtractedRecord, handler
    from server.memory.app.labels import Attribution
    from server.memory.domain.labels import LabelSet

    async def attribute(_ctx: Any) -> Attribution:
        return Attribution(LabelSet((), (), "person", "person"), "u1")  # not stored apart

    async def evidence(*_a: Any, **_k: Any) -> list[str]:
        return [TURN]

    async def typed(*_a: Any, **_k: Any) -> tuple[ExtractedRecord, LLMResult]:
        return (
            ExtractedRecord(record={"amount": 4.5}),
            LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m"),
        )

    async def extracted(_bulk: Any, **_k: Any) -> tuple[MemoryBulkSetOutput, frozenset[str]]:
        row = _BulkSetResult(memory_key="k1", version=2, memory_id=MINE)
        return MemoryBulkSetOutput(written=[row]), frozenset()

    async def inline(*_a: Any, **_k: Any) -> bool:
        return True

    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())
    monkeypatch.setattr(handler.labels, "attribution_of", attribute)
    monkeypatch.setattr(handler.labels, "record_write", AsyncMock())
    monkeypatch.setattr(handler, "_write_source_evidence", evidence)
    monkeypatch.setattr(handler, "write_extracted", extracted)
    monkeypatch.setattr(handler, "_write_inline_record_projection", inline)
    monkeypatch.setattr("server.memory.app.extract.extract_typed_record_iterative", typed)
    await handler.handle_memory_set_from_messages(
        request.model_copy(update={"memory_key": "k1", "record_schema": {"amount": "number"}})
    )


@pytest.mark.parametrize(
    "capture", [_pipeline_capture, _record_capture], ids=["pipeline", "record"]
)
async def test_a_failed_link_is_recorded_with_the_capture_session(
    monkeypatch: pytest.MonkeyPatch, capture: Any
) -> None:
    """Fails when a capture's failed evidence link, from a pipeline capture or one in
    record mode, or a pipeline capture's failed chunk write, is recorded without its
    session: the retry would read it from the source name, whose `:` separators a session
    id may hold, and give the failure up."""
    from server.memory.app.extract import handler
    from tests.unit.test_set_from_messages_fail_closed import _stub_projections

    _stub_projections(monkeypatch)
    failures: list[dict[str, Any]] = []

    async def link(*_a: Any, **_k: Any) -> int:
        raise RuntimeError("insert failed")

    async def record(_input: Any, **kw: Any) -> None:
        failures.append(kw)

    monkeypatch.setattr(handler, "_link_written_memories_to_evidence", link)
    monkeypatch.setattr(handler, "record_input_projection_failure", record)
    request = MemorySetFromMessagesInput(
        org="o",
        namespace="n",
        agent="a",
        user_id="u1",
        session_id="chat:s1",
        messages=[{"role": "user", "content": "hi"}],
    )
    await capture(monkeypatch, request)
    by_projection = {f["projection"]: f for f in failures}
    linked = by_projection["memory_belief_sources"]
    assert linked["memory_keys"] == ["k1"]
    assert linked["payload"] == {"evidence_ids": [TURN], "session_id": "chat:s1"}
    if capture is _pipeline_capture:
        chunked = by_projection["memory_chunks"]
        assert chunked["payload"] == {"message_count": 1, "session_id": "chat:s1"}
