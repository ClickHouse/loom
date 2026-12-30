"""The repair of a capture's failed evidence link (`memory_belief_sources`) links the stored
undecided memories the capture adopted as well as the rows it wrote. An adopted memory is
a row of an earlier session that the capture revised into a user's decision
(`pipeline._adopt`); it keeps its session, so the read of the capture's keys under its
session never finds it. The failure names each adopted row by its key and id
(`adopted`), and the retry links those rows under the capture's agent and user alone,
after reading the capture's session as for its own rows. A failure an older build
recorded names no adopted row: the retry links what it names, and gives up one that names
no row at all, since no later pass can tell which rows its capture adopted. A failure none
of whose rows is live is given up once it is older than `OWED_GRACE_S`. Under the Postgres
memory authority a failure stays active, the rows shown linked, while that authority holds
live a row of it that `loom.memory` does not show: a deleted row's restore not published
yet, or a ClickHouse restored from a backup. A row deleted since takes no link, and a
restore that brings it back once the failure is given up brings it back without one."""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import jobs
from server.core.ch import sequential_reads_active
from server.core.datetimes import naive_utc_now
from server.core.naming import shadow_of
from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app import projection_failures as pf
from server.memory.app.pipeline_state import WorkflowState
from tests.unit.clickhouse_local import KeptCH, ddl
from tests.unit.test_belief_source_retry_scope import (
    _LINKS,
    MINE,
    MINE_TOO,
    OTHER_SESSION,
    OTHER_TURN,
    OTHER_USER,
    TURN,
    _failure,
    _store,
    needs_clickhouse,
)

ADOPTED = "00000000-0000-0000-0000-0000000000a1"
OTHER_AGENT = "00000000-0000-0000-0000-0000000000b1"
NOW = naive_utc_now()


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
    the adopted key, the user's row of that key in a third session, and the row of that key
    in the capture's session, which the capture neither wrote nor adopted, take no link. A
    capture that wrote nothing new and only adopted records no key at all."""
    ch = _store(
        tmp_path,
        ("u1", "s1", "k1", MINE),
        ("u1", "s0", "k2", ADOPTED),
        ("u2", "s0", "k2", OTHER_USER),
        ("u1", "s3", "k2", OTHER_SESSION),
        ("u1", "s1", "k2", MINE_TOO),
    )
    failure = _failure(own, session_id="s1", adopted=[["k2", ADOPTED]])
    assert (await pf._retry(failure, ch=ch)).resolved
    linked = [{"memory_key": "k1", "memory_id": MINE, "evidence_id": TURN}] if own else []
    linked.append({"memory_key": "k2", "memory_id": ADOPTED, "evidence_id": TURN})
    assert await ch.query_all(f"{_LINKS} ORDER BY memory_key") == linked


@needs_clickhouse
async def test_a_repaired_adopted_link_names_each_turn_with_no_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the repair links an adopted row other than as it links the rows the
    capture wrote: once to each turn of the capture, as `extracted_from`, with no span
    (`char_start` and `char_end` 0), live."""
    from server.memory.app import evidence

    at = NOW.replace(microsecond=0)
    monkeypatch.setattr(evidence, "naive_utc_now", lambda: at)
    ch = _store(tmp_path, ("u1", "s0", "k2", ADOPTED))
    failure = _failure(
        [], session_id="s1", adopted=[["k2", ADOPTED]], evidence_ids=[TURN, OTHER_TURN]
    )
    assert (await pf._retry(failure, ch=ch)).resolved
    linked = await ch.query_all(
        "SELECT * FROM loom.memory_belief_sources FINAL ORDER BY evidence_id"
    )
    assert linked == [
        {
            "org": "o",
            "namespace": "n",
            "memory_key": "k2",
            "memory_id": ADOPTED,
            "evidence_id": turn,
            "support_type": "extracted_from",
            "char_start": 0,
            "char_end": 0,
            "created_at": at,
            "tombstoned_at": None,
        }
        for turn in (TURN, OTHER_TURN)
    ]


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


def _rows(tmp_path: Path, *rows: tuple[str, str, str, str, bool], ns: str = "n") -> KeptCH:
    """A store whose `loom.memory` holds `rows`, each (agent, session, key, memory id,
    tombstoned) of user `u1` in org `o`, namespace `ns`, and no evidence link."""
    values = ", ".join(
        f"('o', '{ns}', '{agent}', 'u1', '{session}', '{key}', '{memory_id}', 1,"
        f" {'now()' if gone else 'NULL'})"
        for agent, session, key, memory_id, gone in rows
    )
    return KeptCH(
        tmp_path,
        "SET enable_quantized_codec = 1",
        ddl("memory"),
        ddl("memory_belief_sources"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        f" memory_id, version, tombstoned_at) VALUES {values}",
    )


def _aged(failure: pf.ProjectionFailureRow, age_s: float, held: str) -> pf.ProjectionFailureRow:
    """`failure` recorded `age_s` before `NOW`: by its row's creation time, as the
    ClickHouse table lists it, or by its job's, as a claimed job under the Postgres
    authority gives it (`_claimed`)."""
    created = NOW - timedelta(seconds=age_s)
    if held == "row":
        return dataclasses.replace(failure, created_at=created)
    job = jobs.Job(
        org="o",
        id=uuid.uuid4(),
        kind="projection_repair",
        namespace="n",
        payload={},
        attempts=0,
        token=1,
        created_at=created.replace(tzinfo=UTC),
        deadline=0.0,
    )
    return dataclasses.replace(failure, created_at=pf._claimed(job).created_at, job=job)


@pytest.fixture
def _now(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pf, "naive_utc_now", lambda: NOW)


@needs_clickhouse
async def test_a_retry_links_no_adopted_row_of_another_agent(tmp_path: Path) -> None:
    """Fails when the repair links an adopted row of another agent of the capture's user:
    a capture adopts only rows of its own agent, so that row would take turns that never
    decided it."""
    ch = _rows(tmp_path, ("a", "s1", "k1", MINE, False), ("b", "s0", "k2", OTHER_AGENT, False))
    failure = _failure(["k1"], session_id="s1", adopted=[["k2", OTHER_AGENT]])
    assert (await pf._retry(failure, ch=ch)).resolved
    assert await ch.query_all(_LINKS) == [
        {"memory_key": "k1", "memory_id": MINE, "evidence_id": TURN}
    ]


@needs_clickhouse
async def test_a_deleted_adopted_row_beside_a_written_row_takes_no_link(tmp_path: Path) -> None:
    """Fails when the repair links an adopted row deleted since, or gives up the written
    row beside it: a row deleted since takes no link, and the live one still needs its
    link."""
    ch = _rows(tmp_path, ("a", "s1", "k1", MINE, False), ("a", "s0", "k2", ADOPTED, True))
    failure = _failure(["k1"], session_id="s1", adopted=[["k2", ADOPTED]])
    assert (await pf._retry(failure, ch=ch)).resolved
    assert await ch.query_all(_LINKS) == [
        {"memory_key": "k1", "memory_id": MINE, "evidence_id": TURN}
    ]


def _gone(tmp_path: Path, kind: str) -> tuple[KeptCH, pf.ProjectionFailureRow]:
    """A store whose only row of a failure is deleted, and that failure: one a capture that
    only adopted `k2` recorded, or one recorded for a row stored apart for its label, in
    the derived shadow and by its id."""
    if kind == "adopted":
        ch = _rows(tmp_path, ("a", "s0", "k2", ADOPTED, True))
        return ch, _failure([], session_id="s1", adopted=[["k2", ADOPTED]])
    ch = _rows(tmp_path, ("a", "s1", "k2", ADOPTED, True), ns=shadow_of("n"))
    failure = _failure(["k2"], memory_ids=[ADOPTED])
    return ch, dataclasses.replace(
        failure, namespace=shadow_of("n"), projection=pf.BELIEF_SOURCES_APART
    )


@needs_clickhouse
@pytest.mark.usefixtures("_now")
@pytest.mark.parametrize("kind", ["adopted", "apart"])
@pytest.mark.parametrize("held", ["row", "job"])
async def test_a_failure_none_of_whose_rows_is_live_is_given_up_past_the_bound(
    tmp_path: Path, kind: str, held: str
) -> None:
    """Fails when the repair keeps retrying, on every pass, a failure none of whose rows is
    live once it is older than `OWED_GRACE_S`. A failure of rows stored apart is given up
    alike. Under the Postgres authority the age is the job's."""
    ch, failure = _gone(tmp_path, kind)
    retried = await pf._retry(_aged(failure, pf.OWED_GRACE_S + 1, held), ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (
        False,
        True,
        pf.NO_LIVE_ROWS,
    )
    assert await ch.query_all(_LINKS) == []


@needs_clickhouse
@pytest.mark.usefixtures("_now")
@pytest.mark.parametrize(
    ("kind", "age_s", "held"),
    [
        ("adopted", pf.OWED_GRACE_S - 1, "row"),
        ("adopted", pf.OWED_GRACE_S - 1, "job"),
        ("adopted", None, "row"),
        ("apart", pf.OWED_GRACE_S - 1, "row"),
        ("apart", pf.OWED_GRACE_S - 1, "job"),
    ],
    ids=["row", "job", "age_unread", "apart_row", "apart_job"],
)
async def test_a_failure_whose_rows_are_not_live_yet_stays_within_the_bound(
    tmp_path: Path, kind: str, age_s: float | None, held: str
) -> None:
    """Fails when the repair gives up a failure whose rows it does not find before
    `OWED_GRACE_S` passed, or whose age it cannot read: the failure stays active until
    then, so a row restored meanwhile takes its link on a later pass."""
    ch, failure = _gone(tmp_path, kind)
    failure = failure if age_s is None else _aged(failure, age_s, held)
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.error) == (False, False, "ValueError")
    assert await ch.query_all(_LINKS) == []


# The key and session of each row the authority holds, by id: the capture's written row
# and the row it adopted. A head read by id is not matched on its session, so the rows
# stored apart, which `_gone` and `_half` store in session `s1`, read the same.
_HEADS = {MINE: ("k1", "s1"), ADOPTED: ("k2", "s0")}


def _authority(
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    shown: str = "",
    head: dict[str, str] | None = None,
) -> list[tuple[str, ...]]:
    """The Postgres memory authority. It holds the row `shown` (one ClickHouse shows live)
    live, and every other row of `_HEADS` live under `live` and deleted under `gone`; under
    `fails` every read raises. Each head it answers, of agent `a` and user `u1`, takes the
    columns `head` gives over its own. Returns each read the repair made, in order:
    (org, namespace, id) for a head read, then the identity key of each key read."""
    from server.memory.store import pg_memory

    asked: list[tuple[str, ...]] = []

    def live(memory_id: str) -> bool:
        return memory_id == shown or answer == "live"

    async def heads(ids: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        asked.extend(ids)
        if answer == "fails":
            raise ConnectionError("the authority is unreachable")
        return [
            {"org": org, "namespace": n, "agent": "a", "user_id": "u1"}
            | {"session_id": _HEADS[mid][1], "memory_key": _HEADS[mid][0], "memory_id": mid}
            | {"tombstoned_at": None if live(mid) else NOW}
            | (head or {})
            for org, n, mid in ids
        ]

    async def live_ids(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], str]:
        asked.extend(keys)
        if answer == "fails":
            raise ConnectionError("the authority is unreachable")
        held = {(key, session): mid for mid, (key, session) in _HEADS.items() if live(mid)}
        return {k: held[k[-1], k[-2]] for k in keys if (k[-1], k[-2]) in held}

    monkeypatch.setattr(pf.pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "heads_holding_ids_in", heads)
    monkeypatch.setattr(pg_memory, "live_ids_by_keys", live_ids)
    return asked


@needs_clickhouse
@pytest.mark.usefixtures("_now")
@pytest.mark.parametrize("kind", ["adopted", "written", "apart"])
@pytest.mark.parametrize(
    ("answer", "given_up"), [("live", False), ("fails", False), ("gone", True)]
)
async def test_a_failure_past_the_bound_is_given_up_only_when_the_authority_holds_no_live_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, answer: str, given_up: bool
) -> None:
    """Fails when, under the Postgres memory authority, the repair gives up a failure past
    `OWED_GRACE_S` whose adopted, written or stored-apart row the authority holds live but
    ClickHouse does not show yet (a deleted row's restore not published yet, a ClickHouse
    restored from a backup), or gives it up when the authority read fails. It is given up
    only when neither store holds a live row of it. A row stored apart is the derived
    shadow's, named by its id."""
    asked = _authority(monkeypatch, answer)
    if kind != "written":
        ch, failure = _gone(tmp_path, kind)
    else:
        ch = _rows(tmp_path, ("a", "s1", "k1", MINE, True))
        failure = _failure(["k1"], session_id="s1")
    retried = await pf._retry(_aged(failure, pf.OWED_GRACE_S + 1, "job"), ch=ch)
    assert (retried.resolved, retried.abandoned) == (False, given_up)
    assert retried.reason == (pf.NO_LIVE_ROWS if given_up else "")
    assert await ch.query_all(_LINKS) == []
    read = (
        ("o", "n", "a", "u1", "s1", "k1")
        if kind == "written"
        else ("o", failure.namespace, ADOPTED)
    )
    assert asked == [read]


@needs_clickhouse
@pytest.mark.usefixtures("_now")
@pytest.mark.parametrize(
    ("kind", "stray"),
    [("adopted", {"agent": "b"}), ("adopted", {"user_id": "u2"}), ("apart", {"memory_key": "k9"})],
    ids=["another_agent", "another_user", "unnamed_key"],
)
async def test_a_live_head_that_is_not_the_failure_s_row_keeps_no_failure_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, stray: dict[str, str]
) -> None:
    """Fails when the repair keeps a failure past `OWED_GRACE_S` active for a live head
    the authority holds under an id it names that is not the failure's row: a head of
    another agent, an adopted id's head of another user, a stored-apart id's head of a key
    the failure does not name. The read of the failure's rows never shows such a head, so
    the failure would stay active on every pass; it is given up."""
    asked = _authority(monkeypatch, "live", head=stray)
    ch, failure = _gone(tmp_path, kind)
    retried = await pf._retry(_aged(failure, pf.OWED_GRACE_S + 1, "job"), ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (
        False,
        True,
        pf.NO_LIVE_ROWS,
    )
    assert asked == [("o", failure.namespace, ADOPTED)]


@needs_clickhouse
@pytest.mark.usefixtures("_now")
@pytest.mark.parametrize(("answer", "given_up", "reads"), [("gone", True, 2), ("live", False, 1)])
async def test_a_failure_missing_a_written_and_an_adopted_row_reads_heads_then_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, given_up: bool, reads: int
) -> None:
    """Fails when the repair of a failure past `OWED_GRACE_S` whose written row and adopted
    row ClickHouse both shows deleted reads the authority for one of them alone: it is
    given up only once the heads of its adopted ids and then its keys under the capture's
    session show no live row. A live adopted head keeps it active with no read of the
    keys."""
    asked = _authority(monkeypatch, answer)
    ch = _rows(tmp_path, ("a", "s1", "k1", MINE, True), ("a", "s0", "k2", ADOPTED, True))
    failure = _failure(["k1"], session_id="s1", adopted=[["k2", ADOPTED]])
    retried = await pf._retry(_aged(failure, pf.OWED_GRACE_S + 1, "job"), ch=ch)
    assert (retried.resolved, retried.abandoned) == (False, given_up)
    assert retried.reason == (pf.NO_LIVE_ROWS if given_up else "")
    assert asked == [("o", "n", ADOPTED), ("o", "n", "a", "u1", "s1", "k1")][:reads]
    assert await ch.query_all(_LINKS) == []


def _half(
    tmp_path: Path, missing: str
) -> tuple[KeptCH, pf.ProjectionFailureRow, str, tuple[str, ...]]:
    """A store that shows one row of a failure live and the other deleted, that failure,
    the id of the row shown, and the authority read that names the row deleted. `missing`
    names that row: the `k1` a capture wrote or the `k2` it adopted, or, of rows `k1` and
    `k2` stored apart in the derived shadow and named by id, `k2`."""
    if missing == "apart":
        shadow = shadow_of("n")
        ch = _rows(
            tmp_path, ("a", "s1", "k1", MINE, False), ("a", "s1", "k2", ADOPTED, True), ns=shadow
        )
        failure = _failure(["k1", "k2"], memory_ids=[MINE, ADOPTED])
        failure = dataclasses.replace(failure, namespace=shadow, projection=pf.BELIEF_SOURCES_APART)
        return ch, failure, MINE, ("o", shadow, ADOPTED)
    written_gone = missing == "written"
    ch = _rows(
        tmp_path,
        ("a", "s1", "k1", MINE, written_gone),
        ("a", "s0", "k2", ADOPTED, not written_gone),
    )
    failure = _failure(["k1"], session_id="s1", adopted=[["k2", ADOPTED]])
    if written_gone:
        return ch, failure, ADOPTED, ("o", "n", "a", "u1", "s1", "k1")
    return ch, failure, MINE, ("o", "n", ADOPTED)


@needs_clickhouse
@pytest.mark.parametrize("missing", ["written", "adopted", "apart"])
@pytest.mark.parametrize(
    ("answer", "error"), [("live", "ValueError"), ("fails", "ConnectionError"), ("gone", "")]
)
async def test_a_failure_one_of_whose_rows_only_the_authority_holds_live_stays_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str, answer: str, error: str
) -> None:
    """Fails when, under the Postgres memory authority, the repair resolves a failure once
    it linked the row ClickHouse shows, while the authority holds live another row of it
    that ClickHouse shows deleted (a restore not published yet): that row would never take
    its link. The failure stays active, also when the authority read fails, and is
    resolved once the authority holds that row deleted too. The row shown is linked
    either way, and the authority is read for the row deleted alone: it holds the row
    shown live, so a read of that row would keep every failure active."""
    ch, failure, shown, read = _half(tmp_path, missing)
    asked = _authority(monkeypatch, answer, shown=shown)
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.error) == (not error, False, error)
    assert await ch.query_all(_LINKS) == [
        {"memory_key": _HEADS[shown][0], "memory_id": shown, "evidence_id": TURN}
    ]
    assert asked == [read]


@needs_clickhouse
async def test_the_retry_reads_its_rows_with_sequential_consistency(tmp_path: Path) -> None:
    """Fails when the repair reads the rows to link without sequential consistency: a
    replica that has not seen a row yet answers none, and a failure past the bound would be
    given up for rows that are live."""
    ch = _rows(tmp_path, ("a", "s1", "k1", MINE, False))
    seen: list[bool] = []

    class Recorded:
        def __getattr__(self, name: str) -> Any:
            return getattr(ch, name)

        async def query_all(self, sql: str, *a: Any, **kw: Any) -> list[Any]:
            if "FROM loom.memory FINAL" in sql:
                seen.append(sequential_reads_active())
            return await ch.query_all(sql, *a, **kw)

    assert (await pf._retry(_failure(["k1"], session_id="s1"), ch=Recorded())).resolved
    assert seen == [True]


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
