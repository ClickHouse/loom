"""A content reply's mirrored documents are recorded as item reads before it leaves
(`server.memory.app.run_reads.record_reply`): one row per hold and one under the reader's
writer identity key, written again under a run as soon as its namespace rows are and under
the identity key only after an eighth of the window, an `item_incomplete` marker per key
when the record fails, and a refusal for a person too when the marker fails as well. A row
under the identity key expires once no window can count it."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import machines
from server.auth.bot_flags import BotFlags
from server.auth.jwt import AuthInfo
from server.core import label_scope, ttl_cache
from server.core.datetimes import as_aware_utc
from server.core.errors import OverloadedError, RunLabelUnavailableError, ValidationError
from server.core.label_scope import ItemRef
from server.core.request_work import Served
from server.identity.app import account_admin
from server.memory.app import run_reads
from server.memory.store import run_reads_pg
from server.observability import run_context
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.settings.catalog import token_run_window_cap_s
from tests.unit.test_run_reads_record import (
    _CH,
    SETS,
    _bot,
    _person,
    _record,
    _refusals,
    recording_store,
)

ORG = "acme"
MIRROR = "acl-" + "ab" * 12
DOC = ItemRef(MIRROR, "https://docs.example.com/plan")
OTHER = ItemRef(MIRROR, "https://docs.example.com/budget")


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    """`recording_store` with every live replica at the per-item migration."""
    monkeypatch.setattr(run_reads.instances, "every_live_replica_at", lambda m: True)
    yield from recording_store(monkeypatch)


class _Clock:
    """The monotonic time the process-local caches read."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(ttl_cache.time, "monotonic", c)
    return c


@pytest.fixture(autouse=True)
def _fresh() -> Iterator[None]:
    run_reads._items_seen.clear()
    yield
    run_reads._items_seen.clear()


def _served(*items: ItemRef, names: tuple[str, ...] = ()) -> Served:
    return Served({*names, *(i.mirror for i in items)}, items=set(items))


def _item_rows(store: _CH) -> list[dict[str, Any]]:
    return [r for r in store.rows() if r["kind"] == "item"]


def _session_run(monkeypatch: pytest.MonkeyPatch, store: _CH, family: str, run: str) -> None:
    """The MCP session's run `run`, begun by `family`."""
    monkeypatch.setattr(run_context, "current_session_run", lambda: run)
    store.begin = [{"family": family, "first_read_at": run_reads.naive_utc_now()}]


async def test_one_row_per_hold_and_one_under_the_writer_identity(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_run(monkeypatch, store, "ana@example.com", "s-1")
    await _record(_person(), _served(DOC))
    rows = _item_rows(store)
    assert [r["run_key"] for r in rows] == ["run:s-1", "wid:tok:jti-2"]
    assert {(r["namespace"], r["item"]) for r in rows} == {(MIRROR, DOC.source_uri)}
    assert len(store.inserts) == 1  # with the namespace rows, in one waited insert
    assert {r["kind"] for r in store.rows()} == {"read", "item"}


async def test_a_header_run_and_the_session_run_are_both_holds(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_run(monkeypatch, store, "ana@example.com", "s-1")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-2")
    await _record(_person(), _served(DOC))
    keys = [r["run_key"] for r in _item_rows(store)]
    assert keys == ["run:r-2", "run:s-1", "wid:tok:jti-2"]
    # The namespace rows stay under the request's run alone.
    assert {r["run_key"] for r in store.rows() if r["kind"] == "read"} == {"run:r-2"}


async def test_a_bots_token_run_key_holds_no_item(store: _CH) -> None:
    await _record(_bot(), _served(DOC))
    assert [r["run_key"] for r in _item_rows(store)] == ["wid:bot:sa:helper"]
    assert {r["run_key"] for r in store.rows() if r["kind"] == "read"} == {"tok:jti-1::"}


async def test_a_person_without_a_run_records_the_item_under_the_identity_alone(
    store: _CH,
) -> None:
    await _record(_person(), _served(DOC))
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [("wid:tok:jti-2", "item")]


async def test_a_read_that_serves_no_item_records_none(store: _CH) -> None:
    """A read that counts or checks an item notes nothing, so nothing is recorded for it;
    without a run a person's read records nothing at all."""
    await _record(_person(), Served({MIRROR}))
    assert store.inserts == []


# An op whose handler notes nothing: the record reads its answer for the namespaces.
_UNNOTED = SimpleNamespace(name="memory.search", row_scoped=False)


async def test_without_a_run_an_answers_shadow_rows_record_their_items(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no run the answer is still read: a shadow row it names records its label set's
    items under the writer identity key, as the same read in a run does."""
    SETS["team~derived"] = ((7, ("team#0",), 42, 2),)

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {42: (DOC,)}

    monkeypatch.setattr(run_reads.namespace_labels, "item_sets", item_sets)
    served = Served(admitted={"team~derived": {7}})
    answer = {"results": [{"namespace": "team~derived"}]}
    await _record(_person(), served, namespace=None, op=_UNNOTED, answer=answer)
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [("wid:tok:jti-2", "item")]


async def test_a_served_lines_items_are_recorded_and_kept_for_a_replay(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task or run line served with its text records its item set's items as reads, as
    a served shadow row's are, the retired marker left out, and they join the noted
    documents a stored answer keeps for its replay."""

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {i: (DOC, label_scope.RETIRED_ITEM) for i in ids if i == 42}

    monkeypatch.setattr(run_reads.namespace_labels, "item_sets", item_sets)
    served = Served({"team"}, item_sets={42})
    await _record(_person(), served)
    assert [(r["run_key"], r["item"]) for r in _item_rows(store)] == [
        ("wid:tok:jti-2", DOC.source_uri)
    ]
    assert served.items == {DOC}


async def test_without_a_run_an_answer_too_large_to_name_marks_the_writer_identity(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer too large to name may hold any item: with no run, the writer identity key
    takes an item marker and the read is served."""
    monkeypatch.setattr(run_reads, "ANSWER_NODES_MAX", 2)
    answer = [[{"namespace": "team"}], [{"namespace": "other"}]]
    await _record(_person(), Served(), namespace=None, op=_UNNOTED, answer=answer)
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [
        ("wid:tok:jti-2", "item_incomplete")
    ]


async def test_two_items_of_one_mirror_are_two_rows_with_the_reader_and_audience(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound = SimpleNamespace(
        org=ORG,
        mode="delegated",
        person="ana@example.com",
        audience=SimpleNamespace(wire=lambda: ""),
        bot_for_group=False,
    )
    monkeypatch.setattr(run_reads.reach, "current", lambda: bound)

    async def flags(org: str, subject: str) -> BotFlags:
        return BotFlags()

    monkeypatch.setattr(run_reads.bot_flags, "for_subject", flags)
    auth = AuthInfo(
        subject="ana@example.com",
        org=ORG,
        namespaces=("team",),
        roles=(),
        is_service_account=False,
        token_id="jti-3",
        act="sa:helper",
        credential_kind="registered_bot",
    )
    await _record(auth, _served(DOC, OTHER))
    rows = _item_rows(store)
    assert sorted(r["item"] for r in rows) == sorted([DOC.source_uri, OTHER.source_uri])
    assert {(r["reader_person"], r["delegator"], r["audience"]) for r in rows} == {
        ("ana@example.com", "ana@example.com", "")
    }
    assert all("ana@example.com" in r["subjects"] for r in rows)


async def test_an_item_is_recorded_again_after_an_eighth_of_the_window(
    store: _CH, clock: _Clock
) -> None:
    await _record(_person(), _served(DOC))
    await _record(_person(), _served(DOC))
    assert len(_item_rows(store)) == 1
    clock.now += settings.labels_token_run_window_s // 8 + 1
    await _record(_person(), _served(DOC))
    assert len(_item_rows(store)) == 2


async def test_an_item_under_a_run_is_recorded_again_as_soon_as_its_namespace_rows_are(
    store: _CH, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An erasure that deleted a run's entry leaves a later read unrecorded there no longer
    than it does the run's namespace rows; the writer identity key's entry waits for its
    eighth of the window."""
    _session_run(monkeypatch, store, "ana@example.com", "s-1")
    await _record(_person(), _served(DOC))
    store.inserts.clear()
    clock.now += run_reads._REWRITE_S + 1
    await _record(_person(), _served(DOC))
    assert [r["run_key"] for r in _item_rows(store)] == ["run:s-1"]
    assert {r["run_key"] for r in store.rows() if r["kind"] == "read"} == {"run:s-1"}


async def test_a_new_context_records_the_item_again(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _record(_bot(), _served(DOC))
    bound = SimpleNamespace(
        org=ORG,
        mode="own",
        person="",
        audience=SimpleNamespace(wire=lambda: "g1"),
        bot_for_group=False,
    )
    monkeypatch.setattr(run_reads.reach, "current", lambda: bound)
    await _record(_bot(), _served(DOC))
    assert [r["audience"] for r in _item_rows(store)] == ["", "g1"]


async def test_a_read_for_another_session_or_end_user_records_the_item_again(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each reader (the session, by the namespace the request named as its own, and the
    end user) keeps an entry of its own, so the erasure of one leaves the other's read."""
    readers = (
        ("team", "-", "s-1"),
        ("team", "-", "s-2"),
        ("team", "u-2", "s-2"),
        ("team", "u-2", "s-2"),
        ("other", "u-2", "s-2"),
    )
    for namespace, user_id, session_id in readers:
        ident = run_reads.Ident(
            namespace=namespace, user_id=user_id, session_id=session_id, actor="ana@example.com"
        )
        monkeypatch.setattr(run_reads, "identity", lambda input, p, namespace=None, i=ident: i)
        await _record(_person(), _served(DOC))
    assert [(r["session_namespace"], r["user_id"], r["session_id"]) for r in _item_rows(store)] == [
        ("team", "-", "s-1"),
        ("team", "-", "s-2"),
        ("team", "u-2", "s-2"),
        ("other", "u-2", "s-2"),
    ]


async def test_a_served_shadow_rows_item_set_is_recorded(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    SETS["team~derived"] = ((7, ("team#0",), 42, 2),)
    loaded: list[list[int]] = []

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        loaded.append(list(ids))
        return {42: (DOC, label_scope.RETIRED_ITEM)}

    monkeypatch.setattr(run_reads.namespace_labels, "item_sets", item_sets)
    served = Served({"team"}, label_sets={("team~derived", 7)})
    await _record(_person(), served)
    assert loaded == [[42]]
    assert [(r["namespace"], r["item"]) for r in _item_rows(store)] == [(MIRROR, DOC.source_uri)]


async def test_a_failed_record_leaves_an_item_marker_per_key(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _session_run(monkeypatch, store, "ana@example.com", "s-1")
    store.fail_records = True
    await _record(_person(), _served(DOC))
    (_, rows, sent), *_ = store.inserts
    assert sent == {"async_insert": 0}
    assert [(r["run_key"], r["kind"]) for r in rows] == [
        ("run:s-1", "incomplete"),
        ("run:s-1", "item_incomplete"),
        ("wid:tok:jti-2", "item_incomplete"),
    ]
    seen = (ORG, "run:s-1", MIRROR, DOC.source_uri, "", "", "", "-", "-")
    assert run_reads._items_seen.get(seen) is None


async def test_a_person_whose_item_marker_fails_too_is_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _refusals(monkeypatch)
    store.fail_records = store.fail_markers = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await _record(_person(), _served(DOC))
    assert refused.value.extra["cause"] == "items"
    assert said == ["items"]


async def test_a_bot_whose_record_fails_is_refused_as_before(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    said = _refusals(monkeypatch)
    store.fail_records = True
    with pytest.raises(RunLabelUnavailableError):
        await _record(_bot(), _served(DOC))
    assert said == ["store_unavailable"] and store.inserts == []


async def test_before_every_replica_runs_the_migration_no_item_is_recorded(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        run_reads.instances,
        "every_live_replica_at",
        lambda m: m < label_scope.PER_ITEM_MIGRATION,
    )
    await _record(_bot(), _served(DOC))
    assert _item_rows(store) == [] and {r["kind"] for r in store.rows()} == {"read"}


async def test_under_postgres_the_items_go_with_the_namespace_rows(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[tuple[list[str], list[str]]] = []

    async def record(rows: Any, items: Any) -> None:
        recorded.append(([r["kind"] for r in rows], [r["run_key"] for r in items]))

    monkeypatch.setattr(run_reads.pg, "enabled", lambda: True)
    monkeypatch.setattr(run_reads.run_reads_pg, "record", record)
    await _record(_bot(), _served(DOC))
    assert recorded == [(["read"], ["wid:bot:sa:helper"])]
    assert store.inserts == []


async def test_under_postgres_an_item_it_cannot_index_is_marked_lost_under_its_key(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A source URI too long for a key Postgres indexes leaves a marker under the key in
    its place, in the write of the reply's other rows, and again at each later read."""
    recorded: list[tuple[list[str], list[tuple[str, str, str]]]] = []

    async def record(rows: Any, items: Any) -> None:
        kept = [(r["run_key"], r["kind"], r["item"]) for r in items]
        recorded.append(([r["kind"] for r in rows], kept))

    monkeypatch.setattr(run_reads.pg, "enabled", lambda: True)
    monkeypatch.setattr(run_reads.run_reads_pg, "record", record)
    long = ItemRef(MIRROR, "https://docs.example.com/" + "x" * run_reads_pg.pg.KEY_MAX_BYTES)
    await _record(_bot(), _served(DOC, long))
    await _record(_bot(), _served(DOC, long))
    key = "wid:bot:sa:helper"
    assert recorded == [
        (["read"], [(key, "item", DOC.source_uri), (key, "item_incomplete", "")]),
        ([], [(key, "item_incomplete", "")]),
    ]


def test_postgres_refuses_an_item_row_it_cannot_store_or_index() -> None:
    p = run_reads.principal(_person())
    assert p is not None
    row = run_reads._row(ORG, "run:r1", "item", MIRROR, 0, "", p, run_reads.Ident())
    assert not run_reads_pg.unindexable_item({**row, "item": DOC.source_uri})
    assert run_reads_pg.unindexable_item({**row, "item": "https://docs.example.com/\x00"})
    row["item"] = "https://docs.example.com/" + "x" * run_reads_pg.pg.KEY_MAX_BYTES
    assert run_reads_pg.unindexable_item(row)
    with pytest.raises(ValidationError, match="bytes it can index"):
        run_reads_pg._item_columns([row])


async def test_a_replay_records_the_documents_its_stored_answer_kept(store: _CH) -> None:
    """A replay runs no handler: each document its first call served, which the stored
    answer keeps, is recorded under the resend's keys as that call recorded it."""
    op = OPERATIONS_BY_NAME["knowledge.synthesize"]
    rec = await run_reads.recording(op, _bot(), ORG, SimpleNamespace(org=ORG), "team")
    assert rec is not None
    await run_reads.record_replay(rec, op, "team", {"answer": "x"}, [], [MIRROR], [DOC])
    rows = _item_rows(store)
    assert [(r["run_key"], r["namespace"], r["item"]) for r in rows] == [
        ("wid:bot:sa:helper", MIRROR, DOC.source_uri)
    ]


async def test_a_run_of_another_family_holds_no_item(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-9")
    store.begin = [{"family": "sa:other", "first_read_at": run_reads.naive_utc_now()}]
    await _record(_person(), _served(DOC))
    assert [r["run_key"] for r in _item_rows(store)] == ["wid:tok:jti-2"]


async def test_a_bot_that_keeps_contexts_apart_waits_for_every_replica(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[int] = []

    async def fleet_at(client: Any, migration: int) -> bool:
        asked.append(migration)
        return migration < label_scope.PER_ITEM_MIGRATION

    saved: list[Any] = []
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(machines, "save", lambda *a, **k: saved.append(a))
    _, public = machines.generate_key()
    bot = account_admin.bot_from(
        name="helper",
        org=ORG,
        namespace_roles=["team=writer"],
        public_key_pem=public.decode(),
        isolates_contexts=True,
    )
    with pytest.raises(OverloadedError) as refused:
        await account_admin.create_bot(bot, by="test", replace=False)
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert asked == [label_scope.PER_ITEM_MIGRATION] and saved == []


def _begin_reads(store: _CH) -> int:
    return sum("kind = 'begin'" in sql for sql, _ in store.reads)


async def test_the_session_run_is_looked_up_only_for_a_reply_that_may_serve_an_item(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read under a header run serving no item reads no begin row of the MCP session's
    run; one serving an item reads it once, to tell whether that run holds the item."""
    _session_run(monkeypatch, store, "ana@example.com", "s-1")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-2")
    await _record(_person(), Served({"team"}))
    assert _begin_reads(store) == 1  # the header run's own
    store.reads.clear()
    run_reads._families.clear()
    await _record(_person(), _served(DOC))
    assert _begin_reads(store) == 2


async def test_a_session_run_whose_begin_row_cannot_be_read_holds_the_item(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lookup only decides where the item goes: its failure refuses nothing, and the
    session run, which the transport derived from the caller's own subject, holds it."""
    _session_run(monkeypatch, store, "ana@example.com", "s-1")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-2")
    began = run_reads.BeginRow("ana@example.com", run_reads.naive_utc_now())
    run_reads._families.put((ORG, "run:r-2"), began)
    store.fail_reads = True
    await _record(_person(), _served(DOC))
    keys = [r["run_key"] for r in _item_rows(store)]
    assert keys == ["run:r-2", "run:s-1", "wid:tok:jti-2"]


async def test_a_session_run_without_a_begin_row_gets_one_and_holds_the_item(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The transport derived the session's run from the caller's own subject: one with no
    begin row gets it in the reply's insert and holds the item, and a later reply reads
    that row once instead of looking for it every time."""
    monkeypatch.setattr(run_context, "current_session_run", lambda: "s-1")
    monkeypatch.setattr(run_context, "claimed_run", lambda: "r-2")
    began = run_reads.BeginRow("ana@example.com", run_reads.naive_utc_now())
    run_reads._families.put((ORG, "run:r-2"), began)
    await _record(_person(), _served(DOC))
    assert len(store.inserts) == 1
    keys = [r["run_key"] for r in _item_rows(store)]
    assert keys == ["run:r-2", "run:s-1", "wid:tok:jti-2"]
    begins = [r for r in store.rows() if r["kind"] == "begin"]
    assert [(r["run_key"], r["family"]) for r in begins] == [("run:s-1", "ana@example.com")]
    store.begin = [{"family": "ana@example.com", "first_read_at": begins[0]["first_read_at"]}]
    looked_up: list[int] = []
    for _ in range(2):
        store.inserts.clear()
        store.reads.clear()
        run_reads._items_seen.clear()
        await _record(_person(), _served(DOC))
        assert [r["run_key"] for r in _item_rows(store)] == keys
        assert all(r["kind"] != "begin" for r in store.rows())
        looked_up.append(_begin_reads(store))
    assert looked_up == [1, 0]  # found once, then held


async def test_a_lowered_window_records_an_item_again_at_its_own_eighth(
    store: _CH, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _record(_person(), _served(DOC))
    monkeypatch.setattr(settings, "labels_token_run_window_s", 600)
    clock.now += 600 // 8 + 1
    await _record(_person(), _served(DOC))
    assert len(_item_rows(store)) == 2


async def test_without_a_run_only_the_item_sets_are_read(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply recorded under no run key reads its shadow rows' item sets and no removal
    summary, so a summary it could not read marks no item read lost."""
    SETS["team~derived"] = ((7, ("team#0",), 42, 2),)

    async def item_sets(org: str, ids: Any) -> dict[int, tuple[ItemRef, ...]]:
        return {42: (DOC,)}

    async def removal_holders(org: str, targets: Any) -> set[tuple[str, int]]:
        raise run_reads.namespace_labels.LabelStateUnavailable()

    monkeypatch.setattr(run_reads.namespace_labels, "item_sets", item_sets)
    monkeypatch.setattr(run_reads.namespace_labels, "removal_holders", removal_holders)
    served = Served({"team"}, label_sets={("team~derived", 7)}, fallback_targets={"team"})
    await _record(_person(), served)
    assert [(r["run_key"], r["kind"]) for r in store.rows()] == [("wid:tok:jti-2", "item")]


def test_postgres_item_rows_that_repeat_a_key_go_as_one_at_the_latest_times() -> None:
    """A repeated key is merged, since one statement may not update a row twice; a read
    in another session is a key of its own."""
    p = run_reads.principal(_person())
    assert p is not None
    first = run_reads._row(ORG, "run:r1", "item", MIRROR, 0, "", p, run_reads.Ident())
    first["item"] = DOC.source_uri
    later = {
        **first,
        "first_read_at": first["first_read_at"] + timedelta(minutes=5),
        "expires_at": first["expires_at"] - timedelta(minutes=5),
    }
    other_session = {**first, "session_id": "s-2"}
    merged = run_reads_pg._item_columns([first, later, other_session])
    columns = dict(zip(run_reads_pg.ITEM_COLUMNS, merged, strict=True))
    assert columns["item"] == [DOC.source_uri] * 2
    assert columns["session_id"] == ["-", "s-2"]
    assert columns["first_read_at"][0] == as_aware_utc(later["first_read_at"])
    assert columns["expires_at"][0] == as_aware_utc(first["expires_at"])


def test_a_writer_identity_row_expires_once_no_window_can_count_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run's row is kept `run_reads_retention_days`; a writer identity's at most the
    longest `labels_token_run_window_s` can be, and never longer than a run's."""
    p = run_reads.principal(_person())
    assert p is not None
    at = datetime(2026, 1, 1, 12)
    monkeypatch.setattr(run_reads, "naive_utc_now", lambda: at)

    def kept(key: str) -> timedelta:
        row = run_reads._row(ORG, key, "item", MIRROR, 0, "", p, run_reads.Ident())
        return row["expires_at"] - at

    assert kept("run:r1") == timedelta(days=settings.run_reads_retention_days)
    assert kept("wid:tok:jti-2") == timedelta(seconds=token_run_window_cap_s())
    monkeypatch.setattr(settings, "run_reads_retention_days", 1)
    assert kept("wid:tok:jti-2") == kept("run:r1") == timedelta(days=1)
