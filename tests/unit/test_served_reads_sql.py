"""The served reads on clickhouse-local against the production tables: where a read lands,
which rows of a key memory.get counts, under the request's label condition too, and the
window memory.health reads."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import label_scope
from server.core.datetimes import naive_utc_now
from server.core.label_scope import LabelScope, RequestedRow
from server.core.naming import is_reserved_name, shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import served, worklist
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

M1 = "00000000-0000-0000-0000-0000000000a1"
M2 = "00000000-0000-0000-0000-0000000000a2"
M3 = "00000000-0000-0000-0000-0000000000a3"
M4 = "00000000-0000-0000-0000-0000000000a4"
OWN_U1 = ReadFilters(scope="own_user", user_id="u1", session_id=None)
# The bounds of a pick that reads every agent, user, session and run.
EVERY_ROW: dict[str, Any] = {
    "agent": None,
    "user_id": None,
    "session_id": None,
    "session_ids": [],
    "run_id": None,
}


def _memory(mid: str, user: str, updated: str) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, updated_at) VALUES "
        f"('o', 'n', 'w', '{user}', 's', 'k', '{mid}', 'v', 1, '{updated}')"
    )


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    """u2's copy of key `k` is the newest."""
    db = KeptCH(
        tmp_path,
        ddl("memory"),
        ddl("memory_served_daily"),
        ddl("memory_usage_totals"),
    )
    db.create(
        _memory(M1, "u1", "2026-01-01 00:00:00"),
        _memory(M2, "u2", "2026-02-01 00:00:00"),
    )
    return db


def _record(ch: KeptCH, agent: str, scope: ReadFilters | None = None) -> None:
    asyncio.run(
        served.record_served("o", {"n": ["k"]}, agent=agent, scope=scope or WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    )


def _by_agent(ch: KeptCH, scope: ReadFilters | None = None) -> list[tuple[str, int]]:
    kw = {"scope": scope} if scope else {}
    rows = asyncio.run(served.served_by_agent("o", "n", "k", ch=ch, **kw))  # type: ignore[arg-type]
    return sorted((r["agent"], int(r["n"])) for r in rows)


def test_a_read_lands_on_the_newest_copy_inside_the_readers_scope(ch: KeptCH) -> None:
    _record(ch, "wide")  # a namespace-wide reader: the newest copy, u2's
    _record(ch, "mine", OWN_U1)  # u1's narrowed reader: u1's own copy
    rows = asyncio.run(
        ch.query_all("SELECT toString(memory_id) AS m, agent FROM loom.memory_served_daily")
    )
    assert sorted((r["m"], r["agent"]) for r in rows) == [(M1, "mine"), (M2, "wide")]


def test_the_key_counts_every_live_row_and_a_narrowed_reader_its_own(ch: KeptCH) -> None:
    _record(ch, "wide")
    _record(ch, "wide")
    _record(ch, "mine", OWN_U1)
    assert _by_agent(ch) == [("mine", 1), ("wide", 2)]
    # u1 sees its own agent's read, never what landed on u2's copy
    assert _by_agent(ch, OWN_U1) == [("mine", 1)]


def _read_sum(db: KeptCH) -> int:
    """The worklist's served total of `n` over the last 30 days (`served.read_sum`)."""
    since = naive_utc_now().date() - timedelta(days=30)
    return asyncio.run(served.read_sum("o", "n", since, ch=db))  # type: ignore[arg-type]


def test_the_worklists_served_total_under_a_plain_scope_sums_the_namespaces_ledger(
    ch: KeptCH,
) -> None:
    """Two reads landed on u2's copy of `k` and one on u1's: a reader of every row of `n`
    and none of its shadow (a plain label scope) sums all three from the ledger alone.
    Fails when the plain sum leaves out the reads of a copy."""
    _record(ch, "wide")
    _record(ch, "wide")
    _record(ch, "mine", OWN_U1)
    assert _read_sum(ch) == 3


S1 = "00000000-0000-0000-0000-0000000000b1"
S2 = "00000000-0000-0000-0000-0000000000b2"
S3 = "00000000-0000-0000-0000-0000000000b3"
S4 = "00000000-0000-0000-0000-0000000000b4"
# The label sets of the shadow copies: one the request reads, one it does not, one it reads
# on the rows its writer `ME` wrote alone, and one of which an open publication request
# lets it read the version `S4` holds.
READ_SET, HIDDEN_SET, OWN_SET, ASKED_SET = 7, 8, 9, 10
ME = "tok:me"
ASKED_SHA = "a" * 64


def _reading(monkeypatch: pytest.MonkeyPatch, *sets: int, own_and_asked: bool = False) -> None:
    """The request's scope reads `sets` in the shadow of each target, as the loader builds
    it: a reserved name, a shadow among them, has no shadow of its own. `own_and_asked`:
    it also reads `OWN_SET` on `ME`'s rows and the requested version of `S4`."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = [shadow_of(t) for t in targets or () if not is_reserved_name(t)]
        if not own_and_asked:
            return LabelScope(targets=targets, shadows={s: sets for s in shadows})
        asked = (RequestedRow(S4, ASKED_SET, ASKED_SHA, "n"),)
        return LabelScope(
            targets=targets,
            shadows={s: sets for s in shadows},
            own_only={s: frozenset({OWN_SET}) for s in shadows},
            own_actor=ME,
            requested={s: asked for s in shadows},
        )

    monkeypatch.setattr(label_scope, "_loader", load)


@pytest.fixture
def labelled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> KeptCH:
    """Key `k` of namespace `n` and its copies in the shadow, each copy read by its own
    agent: a person's kept version of the target's row, which keeps the row's id, in a set
    the request does not read; one copy of a set it reads and one of a set it does not;
    one of `OWN_SET` that `ME` wrote; and one of the version a publication request names.
    The request reads `READ_SET`."""
    db = KeptCH(tmp_path, ddl("memory"), ddl("memory_served_daily"), ddl("memory_usage_totals"))
    today = naive_utc_now().date().isoformat()

    def memory(
        namespace: str, agent: str, mid: str, label_set_id: int, actor: str = "", sha: str = "0"
    ) -> str:
        return (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            " memory_id, value, version, updated_at, label_set_id, actor, content_sha256)"
            f" VALUES ('o', '{namespace}', '{agent}', '-', '-', 'k', '{mid}', 'v', 1,"
            f" '2026-01-01 00:00:00', {label_set_id}, '{actor}', '{sha}')"
        )

    def read(namespace: str, mid: str, agent: str, n: int) -> str:
        return (
            "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day,"
            f" served, last_at) VALUES ('o', '{namespace}', '{mid}', '{agent}', '{today}',"
            f" {n}, '{today} 12:00:00')"
        )

    shadow = shadow_of("n")
    db.create(
        memory("n", "w", M1, 0),
        memory(shadow, "w", M1, HIDDEN_SET),
        memory(shadow, "a", S1, READ_SET),
        memory(shadow, "b", S2, HIDDEN_SET),
        memory(shadow, "c", S3, OWN_SET, actor=ME),
        memory(shadow, "d", S4, ASKED_SET, sha=ASKED_SHA),
        read("n", M1, "own", 1),
        read(shadow, M1, "kept", 4),
        read(shadow, S1, "readable", 2),
        read(shadow, S2, "hidden", 5),
        read(shadow, S3, "mine", 3),
        read(shadow, S4, "asked", 6),
    )
    _reading(monkeypatch, READ_SET)
    return db


def _labelled_by_agent(db: KeptCH, namespace: str) -> list[tuple[str, int]]:
    rows = asyncio.run(served.served_by_agent("o", namespace, "k", ch=db))  # type: ignore[arg-type]
    return sorted((r["agent"], int(r["n"])) for r in rows)


# Key `k`'s copies of M1 and S1 as changed evidence names them: the target's row of M1,
# then the kept version of M1 and S1 in the shadow.
_TARGET_M1 = (M1, "n", "w", "-", "-", "k")
_EVERY_COPY = [
    _TARGET_M1,
    (M1, shadow_of("n"), "w", "-", "-", "k"),
    (S1, shadow_of("n"), "a", "-", "-", "k"),
]


def _worklist_served(
    db: KeptCH, evidence: list[tuple[str, ...]] = _EVERY_COPY
) -> list[tuple[str, int, int]]:
    """The served reads and their agents of key `k` as the worklist's served order counts
    them (`by_key_sql`), one per name its copies are stored under, read through the whole
    ranking statement of `n` (`worklist.ranked`), whose own namespace condition binds its
    values beside the served order's: the copies `evidence` names are changed evidence, so
    each of them the request reads is a row."""
    rows = asyncio.run(
        worklist.ranked(
            "o",
            "n",
            naive_utc_now().date() - timedelta(days=30),
            10,
            scope=WHOLE_NAMESPACE,
            evidence_rows=evidence,  # type: ignore[arg-type]
            ch=db,  # type: ignore[arg-type]
        )
    )
    assert {r["memory_key"] for r in rows} == {"k"}
    return sorted({(r["namespace"], int(r["served_count"]), int(r["served_agents"])) for r in rows})


def test_a_labelled_rows_breakdown_counts_only_the_copies_its_labels_admit(
    labelled: KeptCH,
) -> None:
    """Fails when memory.get of a row stored in the shadow counts the reads of a shadow
    copy whose label set the request does not read: its agent and count would say the
    hidden row exists. The key's rows are those of the target's condition, the target's
    own copy and the readable shadow copy, whichever of them the read resolved."""
    assert _labelled_by_agent(labelled, shadow_of("n")) == [("own", 1), ("readable", 2)]


def test_a_target_rows_breakdown_counts_its_readable_shadow_copy_and_the_worklist_each_name(
    labelled: KeptCH,
) -> None:
    """Fails when memory.get of the target's own row leaves out the reads of the key's
    readable shadow copy, or counts the reads of a hidden copy, the kept version that
    shares the target row's id among them; or when the worklist's served order
    (`by_key_sql` with `by_name`) does not count each name's copies apart: the target's
    row its own read alone, the shadow's readable copy its two."""
    assert _labelled_by_agent(labelled, "n") == [("own", 1), ("readable", 2)]
    assert _worklist_served(labelled) == [("n", 1, 1), (shadow_of("n"), 2, 1)]


def test_a_reader_of_both_copies_of_one_id_counts_each_read_once(
    labelled: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read of a key whose id is live under the target and in the shadow is
    counted once for each of them, or on the other name's row: the worklist joins its
    reads to the copies by name and id, and the target's row and the kept version in the
    shadow, which shares its id, count their own."""
    _reading(monkeypatch, READ_SET, HIDDEN_SET)
    expected = [("hidden", 5), ("kept", 4), ("own", 1), ("readable", 2)]
    assert _labelled_by_agent(labelled, "n") == expected
    assert _worklist_served(labelled) == [("n", 1, 1), (shadow_of("n"), 11, 3)]
    # Evidence of the target's row lists that row alone, though its id's kept version is read.
    assert _worklist_served(labelled, [_TARGET_M1]) == [("n", 1, 1)]


def test_the_breakdown_counts_the_rows_the_point_lookup_serves(
    labelled: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the breakdown leaves out the reads of a row memory.get serves the
    request: its writer's own row of a set it reads on its own rows alone, and the version
    an open publication request lets it read; or when the worklist's served order, which
    reports on the namespace's rows, leaves out the first or counts the second."""
    _reading(monkeypatch, READ_SET, own_and_asked=True)
    expected = [("asked", 6), ("mine", 3), ("own", 1), ("readable", 2)]
    assert _labelled_by_agent(labelled, "n") == expected
    assert _worklist_served(labelled) == [("n", 1, 1), (shadow_of("n"), 5, 2)]


def test_the_worklists_served_total_counts_a_deleted_row_the_caller_may_read(
    labelled: KeptCH,
) -> None:
    """Under a label scope that is not plain the worklist's served total matches each read
    to a row of `n` or its shadow the caller may read, deleted ones included: the target's
    row M1, deleted since its read, keeps its read beside the readable shadow copy's two,
    and the reads of the copies the caller may not read, the kept version of M1 among them,
    are not summed. Fails when the matched sum keeps live rows alone, or sums a read of a
    hidden copy."""
    assert _read_sum(labelled) == 3
    labelled.create(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, value, version, updated_at, tombstoned_at) VALUES ('o', 'n', 'w', '-',"
        f" '-', 'k', '{M1}', 'v', 2, '2026-01-02 00:00:00', '2026-01-02 00:00:00')"
    )
    assert _read_sum(labelled) == 3


def _two_copies(tmp_path: Path, *setup: str) -> KeptCH:
    """Key `k` in the shadow of `n` twice: S1, of `READ_SET` and the newer, and S2, of
    `HIDDEN_SET`."""
    db = KeptCH(tmp_path, ddl("memory"), ddl("memory_served_daily"), *setup)
    shadow = shadow_of("n")

    def memory(agent: str, mid: str, label_set_id: int, updated: str) -> str:
        return (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            " memory_id, value, version, updated_at, label_set_id) VALUES"
            f" ('o', '{shadow}', '{agent}', '-', '-', 'k', '{mid}', 'v', 1,"
            f" '{updated}', {label_set_id})"
        )

    db.create(
        memory("a", S1, READ_SET, "2026-02-01 00:00:00"),
        memory("b", S2, HIDDEN_SET, "2026-01-01 00:00:00"),
    )
    return db


@pytest.mark.parametrize(
    ("label", "credited"),
    [
        # A reader of the hidden set alone: its read lands on the copy its labels admit.
        (LabelScope(targets=("n",), shadows={shadow_of("n"): (HIDDEN_SET,)}), S2),
        # A reader of both sets: on the newest copy it may read, as before.
        (LabelScope(targets=("n",), shadows={shadow_of("n"): (READ_SET, HIDDEN_SET)}), S1),
        # A read with no caller picks among every live copy, as before.
        (None, S1),
    ],
)
def test_a_read_lands_on_a_copy_its_readers_labels_admit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: LabelScope | None, credited: str
) -> None:
    """Fails when the read of a copy whose label set another reader does not read is
    recorded on the newest live copy of the key in the shadow, one of a set that other
    reader reads: that reader's breakdown would name the first reader's agent. The shadow
    holds S1, of a set the second reader reads and newer, and S2, of one it does not."""
    db = _two_copies(tmp_path)
    shadow = shadow_of("n")
    record = served.record_served(  # type: ignore[arg-type]
        "o", {shadow: ["k"]}, agent="p", scope=WHOLE_NAMESPACE, label=label, ch=db
    )
    asyncio.run(record)
    rows = asyncio.run(
        db.query_all("SELECT toString(memory_id) AS m, agent FROM loom.memory_served_daily")
    )
    assert [(r["m"], r["agent"]) for r in rows] == [(credited, "p")]
    _reading(monkeypatch, READ_SET)
    expected = [] if credited == S2 else [("p", 1)]
    assert _labelled_by_agent(db, "n") == expected


def test_a_labelled_pick_over_two_namespaces_lands_in_each_name_asked(tmp_path: Path) -> None:
    """Fails when the pick under a reader's label condition, asked for a target of one
    namespace and the shadow of another, misses either name, lands outside the copies the
    condition admits, or its statement reads a row of a pair it was not asked for: target
    `m`'s own row of `k` and S2, the copy of the set it reads, are the rows it reads, and
    not `n`'s own row nor `m`'s row of `j`, which the condition admits."""
    from server.memory.store import usage

    db = _two_copies(tmp_path)

    def memory(namespace: str, key: str, mid: str) -> str:
        return (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            f" memory_id, value, version, updated_at) VALUES ('o', '{namespace}', 'a', '-',"
            f" '-', '{key}', '{mid}', 'v', 1, '2026-01-01 00:00:00')"
        )

    db.create(memory("m", "k", M2), memory("n", "k", M1), memory("m", "j", M3))
    label = LabelScope(targets=("m", "n"), shadows={shadow_of("n"): (HIDDEN_SET,)})
    asked = {"m": ["k"], shadow_of("n"): ["k", "j"]}
    expected = [("m", "k", M2), (shadow_of("n"), "k", S2)]
    pairs = {(ns, k) for ns, keys in asked.items() for k in keys}
    read = usage._newest_admitted_ids(db, pairs, "", {"org": "o"}, label)  # type: ignore[arg-type]
    rows = asyncio.run(read)
    assert sorted((r["namespace"], r["memory_key"], r["memory_id"]) for r in rows) == expected
    rows = asyncio.run(
        usage.newest_key_ids("o", asked, scope=WHOLE_NAMESPACE, label=label, ch=db, **EVERY_ROW)  # type: ignore[arg-type]
    )
    assert sorted((r["namespace"], r["memory_key"], r["memory_id"]) for r in rows) == expected


def test_a_reader_shown_a_requested_version_is_credited_on_the_copy_health_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the reader's label condition (`recall_credit.reader_label`) keeps the
    version an open publication request lets it see: the credit would land on S4, newer
    than S1 but no row memory.health counts for its reader, and S1, the copy it holds,
    would show no use. Fails too when the pick cannot read a condition that keeps it, whose
    term on `memory_id` the output's `memory_id` must not shadow."""
    from server.auth import context
    from server.memory.app import recall_credit
    from server.memory.store import usage

    db = _two_copies(tmp_path)
    shadow = shadow_of("n")
    db.create(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_id, value, version, updated_at, label_set_id, content_sha256) VALUES"
        f" ('o', '{shadow}', 'd', '-', '-', 'k', '{S4}', 'v', 1, '2026-03-01 00:00:00',"
        f" {ASKED_SET}, '{ASKED_SHA}')"
    )
    _reading(monkeypatch, READ_SET, own_and_asked=True)
    monkeypatch.setattr(context, "current_auth", lambda: SimpleNamespace(subject="reader"))
    label = asyncio.run(recall_credit.reader_label("o", [shadow]))
    every = {"scope": WHOLE_NAMESPACE, **EVERY_ROW}
    rows = asyncio.run(usage.newest_key_ids("o", {shadow: ["k"]}, label=label, ch=db, **every))  # type: ignore[arg-type]
    assert [(r["namespace"], r["memory_id"]) for r in rows] == [(shadow, S1)]
    shown = asyncio.run(label_scope.scope("o", ["n"]))
    rows = asyncio.run(usage.newest_key_ids("o", {shadow: ["k"]}, label=shown, ch=db, **every))  # type: ignore[arg-type]
    assert [(r["namespace"], r["memory_id"]) for r in rows] == [(shadow, S4)]


# When the usage events of the next case are written.
CREDITED_AT = datetime(2026, 3, 1, 12, 0, 0)


@pytest.mark.parametrize(
    ("label", "seen"),
    [
        # A reader of the hidden set alone: its credit lands on S2, which the other reader
        # cannot read, and leaves S1's figures as they were.
        (LabelScope(targets=("n",), shadows={shadow_of("n"): (HIDDEN_SET,)}), (0, None)),
        # A credit with no caller lands on the newest copy, S1, as before.
        (None, (1, CREDITED_AT)),
    ],
)
def test_a_credited_search_raises_the_figures_of_a_copy_its_readers_labels_admit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: LabelScope | None,
    seen: tuple[int, datetime | None],
) -> None:
    """Fails when the recall credit of a reader of `HIDDEN_SET` lands on S1, the newest
    copy, whose set it does not read: memory.get of S1 by a reader of `READ_SET` floors its
    `served_count` at S1's `recall_count` and takes its `last_recalled_at`
    (`served_totals`), so it would count and date the hidden reader's search."""
    from server.core import usage_counters
    from server.memory.domain.served import served_totals
    from server.memory.store import reads, usage

    db = _two_copies(
        tmp_path,
        ddl("memory_usage_events"),
        ddl("memory_usage_totals"),
        view("memory_usage_totals_mv"),
    )
    shadow = shadow_of("n")

    async def event(
        *,
        memory_id: str,
        org: str,
        namespace: str,
        event_type: str,
        event_count: int = 1,
        agent: str = "",
        **_: Any,
    ) -> None:
        row = {
            "memory_id": memory_id,
            "org": org,
            "namespace": namespace,
            "event_type": event_type,
            "event_count": event_count,
            "agent": agent,
            "ts": CREDITED_AT,
        }
        await db.insert("loom.memory_usage_events", [row])

    monkeypatch.setattr(usage, "record_usage_event", event)
    credit = usage.record_usage_for_keys(
        "o",
        {shadow: ["k"]},
        event_type="recall",
        agent="p",
        scope=WHOLE_NAMESPACE,
        read_agent=None,
        user_id=None,
        session_id=None,
        session_ids=[],
        run_id=None,
        label=label,
        ch=db,  # type: ignore[arg-type]
    )
    assert asyncio.run(credit) == 1
    _reading(monkeypatch, READ_SET)
    totals = asyncio.run(reads.usage_totals_of_rows("o", [(shadow, S1)], ch=db))  # type: ignore[arg-type]
    counted = usage_counters.raised({}, totals.get((shadow, S1)))
    rows = asyncio.run(served.served_by_agent("o", shadow, "k", ch=db))  # type: ignore[arg-type]
    figures = served_totals(rows, counted["recall_count"], counted["last_recalled_at"])
    assert (figures["served_count"], figures["last_served_at"]) == seen


def _health_rows(db: KeptCH, since: date, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """memory.health's live rows of namespace `n`, served since `since`, read by its scan
    (`health._live_rows`) from `db`."""
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.app import health

    monkeypatch.setattr(health, "get_client", lambda: db)
    return asyncio.run(health._live_rows(MemoryHealthInput(org="o", namespace="n"), since))


def test_health_counts_the_reads_and_credits_of_the_copies_its_labels_admit(
    labelled: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.health joins the usage or the served reads to a row by its id
    alone: the hidden kept copy that shares the target row's id would lend that row its
    recall credit and its reads. Fails too when it leaves out its writer's own row, which
    the point lookup serves it, or counts as a live row, or by its reads, the version an
    open publication request lets it read: the request asks that it be shown, not
    counted."""
    labelled.create(
        "INSERT INTO loom.memory_usage_totals (org, namespace, memory_id, recall_count,"
        f" last_recalled_at) VALUES ('o', '{shadow_of('n')}', '{M1}', 5, '2026-01-02 00:00:00')"
    )
    since = naive_utc_now().date() - timedelta(days=30)

    def figures() -> list[tuple[str, int, int]]:
        rows = _health_rows(labelled, since, monkeypatch)
        return sorted(
            (str(r["memory_id"]), int(r["served_count"]), int(r["recall_count"])) for r in rows
        )

    assert figures() == [(M1, 3, 0), (S1, 3, 0)]
    _reading(monkeypatch, READ_SET, own_and_asked=True)
    assert figures() == [(M1, 6, 0), (S1, 6, 0), (S3, 6, 0)]


def test_the_owner_report_counts_the_usage_of_the_copies_its_labels_admit(
    labelled: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.owner_report joins the usage totals to the owner's rows by id
    alone: the hidden kept copy that shares the target row's id, and another org's totals
    of that id (a restore of that org's snapshot keeps its ids), would lend the target row
    their recalls, uses and harms, and a reader of both copies would count each total under
    both names."""
    from server.auth.context import labelled_scope
    from server.memory.app import owner_report

    shadow = shadow_of("n")
    totals = [("o", "n", M1, 1, 0), ("o", shadow, M1, 5, 1), ("o", shadow, S1, 2, 0)]
    totals += [("o", shadow, S2, 7, 0), ("p", "n", M1, 9, 1)]
    labelled.create(
        "INSERT INTO loom.memory_usage_totals (org, namespace, memory_id, recall_count,"
        " used_count, harm_count, last_recalled_at) VALUES "
        + ", ".join(
            f"('{org}', '{ns}', '{mid}', {recalls}, {used}, {used}, '2026-01-02 00:00:00')"
            for org, ns, mid, recalls, used in totals
        )
    )

    def usage() -> list[tuple[str, int, int, int]]:
        async def read() -> list[dict[str, Any]]:
            scope = await labelled_scope("o", ["n"])
            (_, _, (sql, params)), _ = owner_report.build_queries(
                org="o", user_id="-", scope=scope, since_hours=24, limit=10
            )
            return await labelled.query_all(sql, params)

        return sorted(
            (r["namespace"], int(r["recalls"]), int(r["used"]), int(r["harm"]))
            for r in asyncio.run(read())
        )

    assert usage() == [("n", 1, 0, 0), (shadow, 2, 0, 0)]
    _reading(monkeypatch, READ_SET, HIDDEN_SET)
    assert usage() == [("n", 1, 0, 0), (shadow, 14, 1, 1)]


def test_health_counts_served_rows_inside_the_silent_window_only(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    day = (naive_utc_now().date() - timedelta(days=40)).isoformat()
    ch.create(
        "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day, served, "
        f"last_at) VALUES ('o', 'n', '{M1}', 'a', '{day}', 3, '{day} 12:00:00')"
    )

    def served_count(days: int) -> int:
        rows = _health_rows(ch, naive_utc_now().date() - timedelta(days=days), monkeypatch)
        return {r["memory_id"]: int(r["served_count"]) for r in rows}[M1]

    assert served_count(30) == 0
    assert served_count(60) == 3


def test_health_counts_a_read_that_landed_on_a_copy_it_does_not_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read lands on the newest live copy of the key, which may be one the health rows
    leave out (a rejected copy written after the active one): the key is still read."""
    from server.memory.app import health

    db = KeptCH(tmp_path, ddl("memory"), ddl("memory_served_daily"), ddl("memory_usage_totals"))
    db.create(
        _memory(M1, "u1", "2026-01-01 00:00:00"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, version, updated_at, status) VALUES "
        f"('o', 'n', 'w', 'u1', 's2', 'k', '{M2}', 'v', 1, '2026-02-01 00:00:00', 'rejected')",
    )
    _record(db, "codex")  # lands on M2, the newest copy
    rows = _health_rows(db, naive_utc_now().date() - timedelta(days=30), monkeypatch)
    assert [(r["memory_id"], int(r["served_count"])) for r in rows] == [(M1, 1)]
    assert health.summarise([dict(r) for r in rows], silent_after_days=30, top_k=1)["silent"] == 0


def test_the_grouped_read_and_the_single_read_agree(tmp_path: Path) -> None:
    """Under a plain label scope, as in an org with no label set and no removal entry: fails
    when the grouped sum differs from the single one for a namespace, when rows of one
    `(memory, agent, day)` that no merge has folded yet are not all counted, when a
    namespace with no row in the window is in the map, when a row dated on `since` is
    counted, or when either reads `loom.memory`, which the fixture does not create."""
    db = KeptCH(tmp_path, ddl("memory_served_daily"))
    today = naive_utc_now().date()
    since = today - timedelta(days=7)

    def row(namespace: str, memory_id: str, agent: str, days_ago: int, n: int, at: int = 12) -> str:
        day = (today - timedelta(days=days_ago)).isoformat()
        return (
            "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day,"
            f" served, last_at) VALUES ('o', '{namespace}', '{memory_id}', '{agent}',"
            f" '{day}', {n}, '{day} {at}:00:00')"
        )

    db.create(
        row("team", M1, "claude-code", 0, 1),
        # Three reads of one (memory, agent, day): three parts until a merge folds them.
        row("team", M1, "claude-code", 0, 1, at=13),
        row("team", M1, "claude-code", 0, 1, at=14),
        row("team", M1, "codex", 3, 2),
        row("team", M2, "codex", 6, 4),
        row("team", M2, "codex", 7, 100),  # dated on `since`: outside the window
        row("home", M1, "claude-code", 1, 5),
        row("old", M1, "claude-code", 30, 9),
        "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day, served,"
        f" last_at) VALUES ('other', 'team', '{M1}', 'a', today(), 1000, now())",
    )
    names = ["team", "home", "old", "never"]
    sums = asyncio.run(served.read_sums("o", names, since, ch=db))  # type: ignore[arg-type]
    assert sums == {"team": 9, "home": 5}
    for namespace in names:
        single = asyncio.run(served.read_sum("o", namespace, since, ch=db))  # type: ignore[arg-type]
        assert single == sums.get(namespace, 0), namespace


def test_the_grouped_sum_takes_a_readable_shadows_reads_into_its_target(
    labelled: KeptCH,
) -> None:
    """Fails when the grouped sum answers a shadow apart from its target, or sums other
    reads than the single sum of the target does: the target's own row and the shadow copy
    the caller may read."""
    since = naive_utc_now().date() - timedelta(days=30)
    sums = asyncio.run(served.read_sums("o", ["n"], since, ch=labelled))  # type: ignore[arg-type]
    assert sums == {"n": _read_sum(labelled)} == {"n": 3}


# A removal entry that lapsed for `team` and that the request does not hold.
REMOVED = "hr#0:everyone"


def _removals_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, hidden: bool, erased: bool = False
) -> None:
    """`team`'s row M1, served twice in the window, and `home`'s M3, served once, as the
    default client; with `hidden`, `team`'s row M2 too, which carries `REMOVED`, served
    five times; with `erased`, four reads of `home`'s M4, a row no longer stored. The
    request's scope leaves out each row of `team` that carries `REMOVED`, and reads `home`
    as the plain filter does."""
    db = KeptCH(tmp_path, ddl("memory"), ddl("memory_served_daily"))
    today = naive_utc_now().date().isoformat()

    def memory(namespace: str, mid: str, removed: list[str]) -> str:
        return (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            " memory_id, value, version, updated_at, reach_removed) VALUES ('o',"
            f" '{namespace}', 'w', '-', '-', 'k-{mid[-2:]}', '{mid}', 'v', 1,"
            f" '2026-01-01 00:00:00', {removed})"
        )

    def read(namespace: str, mid: str, n: int) -> str:
        return (
            "INSERT INTO loom.memory_served_daily (org, namespace, memory_id, agent, day,"
            f" served, last_at) VALUES ('o', '{namespace}', '{mid}', 'codex', '{today}', {n},"
            f" '{today} 12:00:00')"
        )

    db.create(
        memory("team", M1, []), memory("home", M3, []), read("team", M1, 2), read("home", M3, 1)
    )
    if hidden:
        db.create(memory("team", M2, [REMOVED]), read("team", M2, 5))
    if erased:
        db.create(read("home", M4, 4))

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        unheld = {"team": (REMOVED,)} if "team" in (targets or ()) else {}
        return LabelScope(targets=targets, unheld=unheld)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr("server.core.repo_base._default_client", lambda: db)


@pytest.mark.parametrize("hidden", [False, True], ids=["without", "with-hidden-row"])
def test_the_summaries_served_figures_leave_out_the_reads_of_a_hidden_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hidden: bool
) -> None:
    """Fails when `namespace.summary`'s `served_7d` (`served_reads.served_7d`) or the Flow
    summary's per-namespace figures (`served_7d_by_namespace`) count the reads of a row
    whose removal entry the caller does not hold: the ledger holds no label column, and
    each figure must be the one a world without that row answers."""
    from server.memory.app import served_reads

    _removals_world(tmp_path, monkeypatch, hidden=hidden)
    single = asyncio.run(served_reads.served_7d("o", "team"))
    grouped = asyncio.run(served_reads.served_7d_by_namespace("o", ["team", "home"]))
    assert (single, grouped) == (2, {"team": 2, "home": 1})


def test_a_plain_namespace_beside_a_labelled_one_sums_as_it_does_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the Flow summary's figure of a namespace the request reads as the plain
    filter does (`home`) differs from `namespace.summary`'s because another namespace of
    the list (`team`) is labelled: alone it is summed from the ledger, the reads of a row
    since erased included, and beside `team` it must be too, while `team`'s leaves out
    its hidden row's reads."""
    from server.memory.app import served_reads

    _removals_world(tmp_path, monkeypatch, hidden=True, erased=True)
    single = {ns: asyncio.run(served_reads.served_7d("o", ns)) for ns in ("team", "home")}
    grouped = asyncio.run(served_reads.served_7d_by_namespace("o", ["team", "home"]))
    assert grouped == single == {"team": 2, "home": 5}
