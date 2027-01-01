"""The repair of a capture's failed evidence link (`memory_belief_sources`) links the stored
undecided memories the capture adopted as well as the rows it wrote. An adopted memory is
a row of an earlier session that the capture revised into a user's decision
(`pipeline._adopt`); it keeps its session, so the read of the capture's keys under its
session never finds it. The failure names each adopted row by its key and id
(`adopted`), and the retry links those rows under the capture's agent and user alone, and
links nothing when the capture's session does not read, as for the rows it wrote. A
failure an older build recorded names no adopted row: the retry links what it names, and
gives up one that names no row at all, since no later pass can tell which rows its
capture adopted. A failure stays active, the rows shown linked, while a row it names that
`loom.memory` does not show is a live head (`_unpublished`): by id, a written row of a
batch not yet published (`memory_ids`) or an adopted row, and under the Postgres memory
authority, the capture's row of a key under its session. With none of its rows live, a
failure is done, one that names its rows by key alone too. A row deleted since takes no
link, and a restore that brings it back once the failure is done brings it back without
one. A failure of rows stored apart (`memory_belief_sources_apart`) links each row by its
id while its head, read from the authority, stands for the version its capture stored
and, under the Postgres authority, once ClickHouse holds that head (`_retry_apart_links`);
one that names no id is given up."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.datetimes import naive_utc_now
from server.core.naming import shadow_of
from server.core.pg_lease import PublicationPending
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


# What a capture stored of each row it stored apart, as `_link_apart` records it: the
# version `_rows` stores and that version's label columns.
_STORED = {"version": 1, "label_set_id": 0, "reach_removed": []}


def _apart(keys: list[str], ids: list[str], *, recorded: bool = True) -> pf.ProjectionFailureRow:
    """The failure a capture records for the rows `ids` (aligned with `keys`) it stored
    apart for their label: in the derived shadow, by id, with what it stored of each
    (`versions`), or, not `recorded`, without it."""
    versions = {"versions": {mid: _STORED for mid in ids}} if recorded else {}
    failure = _failure(keys, memory_ids=ids, **versions)
    return dataclasses.replace(
        failure, namespace=shadow_of("n"), projection=pf.BELIEF_SOURCES_APART
    )


def _gone(tmp_path: Path, kind: str) -> tuple[KeptCH, pf.ProjectionFailureRow]:
    """A store whose only row of a failure is deleted, and that failure: one a capture that
    only adopted `k2` recorded, or one recorded for a row stored apart for its label, in
    the derived shadow and by its id."""
    if kind == "adopted":
        ch = _rows(tmp_path, ("a", "s0", "k2", ADOPTED, True))
        return ch, _failure([], session_id="s1", adopted=[["k2", ADOPTED]])
    ch = _rows(tmp_path, ("a", "s1", "k2", ADOPTED, True), ns=shadow_of("n"))
    return ch, _apart(["k2"], [ADOPTED])


@needs_clickhouse
async def test_a_failure_none_of_whose_rows_is_live_is_done(tmp_path: Path) -> None:
    """Fails when the repair keeps retrying, on every pass, a failure none of whose rows is
    live: a row deleted since is waited for no longer. The read of its rows by id
    (`heads_by_ids_for_write`) finds no live head either."""
    ch, failure = _gone(tmp_path, "adopted")
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (True, False, "")
    assert await ch.query_all(_LINKS) == []


@needs_clickhouse
async def test_a_failure_of_rows_stored_apart_none_of_which_stands_is_given_up(
    tmp_path: Path,
) -> None:
    """Fails when the repair of a row stored apart that ClickHouse shows deleted keeps the
    failure active or links the row: with no row left standing for the version its
    capture stored, the failure is given up (`version_changed`)."""
    ch, failure = _gone(tmp_path, "apart")
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (
        False,
        True,
        "version_changed",
    )
    assert await ch.query_all(_LINKS) == []


# The key and session of each row the authority holds, by id: the capture's written row
# and the row it adopted. The repair reads a head by id whatever its session, and reads
# ClickHouse's head of that head's whole identity, so a case of rows stored apart puts the
# adopted row's head in session `s1`, where `_gone` and the two-row case store it in
# ClickHouse (`_RESTORED`).
_HEADS = {MINE: ("k1", "s1"), ADOPTED: ("k2", "s0")}
# The adopted row stored apart, restored in the authority at version 2 above the delete
# ClickHouse shows at version 1, in the session ClickHouse holds it in.
_RESTORED = {"session_id": "s1", "version": 2}


def _authority(
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    shown: str = "",
    head: dict[str, Any] | None = None,
    by_id: dict[str, dict[str, Any]] | None = None,
) -> list[tuple[str, ...]]:
    """The Postgres memory authority. It holds the row `shown` (one ClickHouse shows live)
    live, and every other row of `_HEADS` live under `live` and deleted under `gone`; under
    `fails` every read raises. Each live head it answers by id, of agent `a` and user `u1`,
    at version 1 under no label set (`_STORED`), takes the columns `head` gives over its
    own, then those `by_id` gives for its id. Returns each read the repair made, in order:
    (org, namespace, id) for each id of a head read, then the identity key of each key
    read."""
    from server.memory.store import pg_memory

    asked: list[tuple[str, ...]] = []

    def live(memory_id: str) -> bool:
        return memory_id == shown or answer == "live"

    async def heads(org: str, namespace: str, ids: list[str], **_: Any) -> dict[str, Any]:
        asked.extend((org, namespace, mid) for mid in ids)
        if answer == "fails":
            raise ConnectionError("the authority is unreachable")
        return {
            mid: SimpleNamespace(
                **{"agent": "a", "user_id": "u1", "session_id": _HEADS[mid][1]}
                | {"memory_key": _HEADS[mid][0]}
                | _STORED
                | (head or {})
                | (by_id or {}).get(mid, {})
            )
            for mid in ids
            if live(mid)
        }

    async def live_ids(keys: list[tuple[str, ...]]) -> dict[tuple[str, ...], str]:
        asked.extend(keys)
        if answer == "fails":
            raise ConnectionError("the authority is unreachable")
        held = {(key, session): mid for mid, (key, session) in _HEADS.items() if live(mid)}
        return {k: held[k[-1], k[-2]] for k in keys if (k[-1], k[-2]) in held}

    monkeypatch.setattr(pf.pg, "enabled", lambda: True)
    monkeypatch.setattr("server.memory.store.heads_by_ids_for_write", heads)
    monkeypatch.setattr(pg_memory, "live_ids_by_keys", live_ids)
    return asked


@needs_clickhouse
@pytest.mark.parametrize(("answer", "done"), [("live", False), ("fails", False), ("gone", True)])
async def test_a_failure_with_no_row_shown_stays_while_the_authority_holds_one_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, done: bool
) -> None:
    """Fails when, under the Postgres memory authority, the repair is done with a failure
    whose adopted row the authority holds live but ClickHouse shows deleted (a deleted
    row's restore not published yet, a ClickHouse restored from a backup), or is done with
    it when the authority read fails. It is done only when neither store holds a live row
    of it."""
    asked = _authority(monkeypatch, answer)
    ch, failure = _gone(tmp_path, "adopted")
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (done, False, "")
    assert await ch.query_all(_LINKS) == []
    assert asked == [("o", failure.namespace, ADOPTED)]


def _rechecks(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The recheck after a repair links rows stored apart (`evidence.unlink_moved`), which
    reads the authority's heads of every identity, as recorded in the list returned: what
    it is given of each row linked, its key, the version stored and that version's label."""
    from server.memory.app import evidence

    rechecked: list[dict[str, Any]] = []

    async def recheck(_org: str, _shadow: str, linked: Any, *_a: Any, **_k: Any) -> None:
        rechecked.append(dict(linked))

    monkeypatch.setattr(evidence, "unlink_moved", recheck)
    return rechecked


_ADOPTED_LINK = {"memory_key": "k2", "memory_id": ADOPTED, "evidence_id": TURN}


@needs_clickhouse
@pytest.mark.parametrize(
    ("answer", "head", "published", "outcome"),
    [
        ("live", _RESTORED, False, (False, False, "", "ValueError")),
        ("live", _RESTORED, True, (True, False, "", "")),
        ("live", _RESTORED | {"label_set_id": 5}, False, (False, True, "version_changed", "")),
        ("gone", {}, False, (False, True, "version_changed", "")),
        ("fails", {}, False, (False, False, "", "ConnectionError")),
    ],
    ids=[
        "restore_unpublished",
        "restore_published",
        "restored_under_another",
        "deleted",
        "read_fails",
    ],
)
async def test_a_row_stored_apart_is_linked_once_clickhouse_holds_the_authoritys_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    head: dict[str, Any],
    published: bool,
    outcome: tuple[Any, ...],
) -> None:
    """Under the Postgres memory authority, a failure's row stored apart at version 1,
    whose delete at that version ClickHouse shows, and whose restore the authority holds at
    version 2 in the same session: not yet published, or, `published`, published, so
    ClickHouse holds version 2. Fails when the repair links the row before ClickHouse holds
    that head, which the readers of the links judge them by; does not link it once
    ClickHouse holds it while it stands for the version its capture stored (a later version
    under the same label set and removals); links it when the head is under another label
    set or deleted, keeps the failure active then, or is done while the row waits or when
    the read fails. The recheck after a link is given the version stored."""
    asked = _authority(monkeypatch, answer, head=head)
    rechecked = _rechecks(monkeypatch)
    ch, failure = _gone(tmp_path, "apart")
    if published:
        await ch.execute(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            f" memory_id, version) VALUES ('o', '{failure.namespace}', 'a', 'u1', 's1', 'k2',"
            f" '{ADOPTED}', 2)"
        )
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason, retried.error) == outcome
    linked = retried.resolved
    assert await ch.query_all(_LINKS) == ([_ADOPTED_LINK] if linked else [])
    assert rechecked == ([{ADOPTED: ("k2", 1, (0, ()))}] if linked else [])
    assert asked == [("o", failure.namespace, ADOPTED)]


@needs_clickhouse
async def test_a_failure_of_rows_stored_apart_that_names_no_version_is_given_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails closed: a failure of rows stored apart that names no version is given up
    (`version_unrecorded`) with nothing linked and no head read, though the authority
    holds its row live. Which version its capture stored, and so the label its turns were
    read under, is not known."""
    asked = _authority(monkeypatch, "live")
    ch, _ = _gone(tmp_path, "apart")
    retried = await pf._retry(_apart(["k2"], [ADOPTED], recorded=False), ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (
        False,
        True,
        "version_unrecorded",
    )
    assert await ch.query_all(_LINKS) == [] and asked == []


# The authority reads of the capture's written row `k1`: its head by id, then its key
# under the capture's session.
_BY_ID = ("o", "n", MINE)
_BY_KEY = ("o", "n", "a", "u1", "s1", "k1")


@needs_clickhouse
@pytest.mark.parametrize(
    ("answer", "error"),
    [("", ""), ("gone", ""), ("live", "ValueError"), ("fails", "ConnectionError")],
    ids=["clickhouse_authority", "authority_gone", "authority_live", "authority_fails"],
)
async def test_a_failure_that_names_its_rows_by_key_alone_is_done_once_none_is_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, error: str
) -> None:
    """Fails when the repair keeps retrying, on every pass, a failure that names its rows
    by key alone once they were deleted: under the ClickHouse memory authority the read
    of its keys under the capture's session is the store's own, so finding none live
    means each was deleted. Under the Postgres memory authority it stays while the
    authority holds the capture's row of a key live under its session, or its read of the
    keys fails, and is done once it holds none. The user's live row of that key in another
    session is not the capture's: it takes no link and keeps no failure active."""
    asked = _authority(monkeypatch, answer) if answer else []
    ch = _rows(tmp_path, ("a", "s1", "k1", MINE, True), ("a", "s2", "k1", OTHER_SESSION, False))
    retried = await pf._retry(_failure(["k1"], session_id="s1"), ch=ch)
    assert (retried.resolved, retried.abandoned, retried.error) == (not error, False, error)
    assert await ch.query_all(_LINKS) == []
    assert asked == ([_BY_KEY] if answer else [])


@needs_clickhouse
async def test_a_stored_apart_failure_that_names_no_id_is_given_up(tmp_path: Path) -> None:
    """Fails when the repair links a row stored apart by its key, or keeps retrying a
    stored-apart failure that names no memory id: such rows are linked by the ids their
    failure names alone, since another user's row of the key in the derived shadow is not
    theirs to link, so no pass can link one."""
    ch = _rows(tmp_path, ("a", "s1", "k1", MINE, False), ns=shadow_of("n"))
    failure = dataclasses.replace(
        _failure(["k1"]), namespace=shadow_of("n"), projection=pf.BELIEF_SOURCES_APART
    )
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (
        False,
        True,
        pf.NO_ROWS_NAMED,
    )
    assert await ch.query_all(_LINKS) == []


@needs_clickhouse
@pytest.mark.parametrize(
    ("answer", "error", "reads"),
    [("", "", []), ("live", "ValueError", [_BY_ID]), ("gone", "", [_BY_ID, _BY_KEY])],
    ids=["published", "unpublished_live", "unpublished_gone"],
)
async def test_a_retry_naming_memory_ids_links_the_adopted_row_beside_them(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    answer: str,
    error: str,
    reads: list[tuple[str, ...]],
) -> None:
    """Fails when the repair of a failure that names the capture's written row by id (a
    batch not yet published when the link failed) and the row it adopted links one of
    them alone, or ends while the written row is live and not yet in ClickHouse. Once
    ClickHouse shows both, both are linked and the failure is done. While it shows the
    adopted row alone, that row is linked, and the failure stays as long as the
    authority holds the written row live; once it holds it deleted, the failure is done,
    read by id and then by key under the capture's session."""
    written: list[tuple[str, str, str, str, bool]] = [("a", "s0", "k2", ADOPTED, False)]
    if not answer:
        written.append(("a", "s1", "k1", MINE, False))
    ch = _rows(tmp_path, *written)
    asked = _authority(monkeypatch, answer, shown=ADOPTED) if answer else []
    failure = _failure(["k1"], session_id="s1", memory_ids=[MINE], adopted=[["k2", ADOPTED]])
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.error) == (not error, False, error)
    linked = [{"memory_key": "k2", "memory_id": ADOPTED, "evidence_id": TURN}]
    if not answer:
        linked.insert(0, {"memory_key": "k1", "memory_id": MINE, "evidence_id": TURN})
    assert await ch.query_all(f"{_LINKS} ORDER BY memory_key") == linked
    assert asked == reads


@needs_clickhouse
@pytest.mark.parametrize(
    "stray", [{"agent": "b"}, {"user_id": "u2"}], ids=["another_agent", "another_user"]
)
async def test_a_live_head_that_is_not_the_failure_s_row_keeps_no_failure_active(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stray: dict[str, str]
) -> None:
    """Fails when the repair keeps a failure active for a live head the authority holds
    under an id it names that is not the failure's row: a head of another agent, or an
    adopted id's head of another user. The read of the failure's rows never shows such a
    head, so the failure would stay active on every pass; it is done."""
    asked = _authority(monkeypatch, "live", head=stray)
    ch, failure = _gone(tmp_path, "adopted")
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (True, False, "")
    assert asked == [("o", failure.namespace, ADOPTED)]


@needs_clickhouse
@pytest.mark.parametrize(("answer", "done", "reads"), [("gone", True, 2), ("live", False, 1)])
async def test_a_failure_missing_a_written_and_an_adopted_row_reads_heads_then_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, done: bool, reads: int
) -> None:
    """Fails when the repair of a failure whose written row and adopted row ClickHouse both
    shows deleted reads the authority for one of them alone: it is done only once the
    heads of its adopted ids and then its keys under the capture's session show no live
    row. A live adopted head keeps it active with no read of the keys."""
    asked = _authority(monkeypatch, answer)
    ch = _rows(tmp_path, ("a", "s1", "k1", MINE, True), ("a", "s0", "k2", ADOPTED, True))
    failure = _failure(["k1"], session_id="s1", adopted=[["k2", ADOPTED]])
    retried = await pf._retry(failure, ch=ch)
    assert (retried.resolved, retried.abandoned, retried.reason) == (done, False, "")
    assert asked == [("o", "n", ADOPTED), ("o", "n", "a", "u1", "s1", "k1")][:reads]
    assert await ch.query_all(_LINKS) == []


def _half(
    tmp_path: Path, missing: str
) -> tuple[KeptCH, pf.ProjectionFailureRow, str, tuple[str, ...]]:
    """A store that shows one row of a failure live and the other deleted, that failure,
    the id of the row shown, and the authority read that names the row deleted. `missing`
    names that row: the `k1` a capture wrote or the `k2` it adopted."""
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
@pytest.mark.parametrize("missing", ["written", "adopted"])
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
@pytest.mark.parametrize(
    ("answer", "error", "linked"),
    [("live", "ValueError", ["k1"]), ("gone", "", ["k1"]), ("fails", "ConnectionError", [])],
)
async def test_rows_stored_apart_are_linked_once_clickhouse_holds_the_authoritys_heads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, error: str, linked: list[str]
) -> None:
    """Two rows a capture stored apart at version 1: `k1`, which ClickHouse shows live, as
    the authority holds it, and `k2`, whose delete at version 1 ClickHouse shows and whose
    restore the authority holds at version 2 in the same session, not yet published. Fails
    when the repair links a row the authority holds deleted or `k2` before ClickHouse holds
    its restore, leaves `k1` unlinked, or is done while `k2` waits; or links anything, or
    is done, when the authority read fails. Both rows are read from the authority by id."""
    shadow = shadow_of("n")
    ch = _rows(
        tmp_path, ("a", "s1", "k1", MINE, False), ("a", "s1", "k2", ADOPTED, True), ns=shadow
    )
    asked = _authority(monkeypatch, answer, shown=MINE, by_id={ADOPTED: _RESTORED})
    _rechecks(monkeypatch)
    retried = await pf._retry(_apart(["k1", "k2"], [MINE, ADOPTED]), ch=ch)
    assert (retried.resolved, retried.abandoned, retried.error) == (not error, False, error)
    ids = {"k1": MINE, "k2": ADOPTED}
    assert await ch.query_all(f"{_LINKS} ORDER BY memory_key") == [
        {"memory_key": key, "memory_id": ids[key], "evidence_id": TURN} for key in linked
    ]
    assert asked == [("o", shadow, mid) for mid in sorted([MINE, ADOPTED])]


@needs_clickhouse
async def test_the_retry_reads_its_rows_with_sequential_consistency(tmp_path: Path) -> None:
    """Fails when the repair reads the rows to link without sequential consistency: a
    replica that has not seen a row yet answers none, and the failure would be done with a
    live row left unlinked."""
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


@pytest.mark.parametrize(
    ("written", "unpublished"),
    [(["k1"], False), ([], False), (["k1"], True)],
    ids=["wrote_and_adopted", "adopted_only", "unpublished_and_adopted"],
)
async def test_a_failed_link_names_the_memories_the_capture_adopted(
    monkeypatch: pytest.MonkeyPatch, written: list[str], unpublished: bool
) -> None:
    """Fails when a pipeline capture's failed evidence link is recorded without the rows
    it adopted: the retry reads the capture's keys under its session, and an adopted row
    is in another session, so it would stay without its link. A batch not yet published
    names its written rows by id as well (`memory_ids`), beside the adopted rows."""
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
    if unpublished:
        state.unpublished = PublicationPending()
    await project(request, msgs, state, [TURN], handler._Turns(request))
    [linked] = [f for f in failures if f["projection"] == "memory_belief_sources"]
    assert linked["memory_keys"] == written
    assert linked["payload"] == {
        "evidence_ids": [TURN],
        "session_id": "s1",
        **({"memory_ids": [MINE]} if unpublished else {}),
        "adopted": [["k2", ADOPTED]],
    }
