"""The erasure steps on content namespaces (server/knowledge/app/content_erasure.py) without
stores: the namespace step's order, its hold reads and its failures, the user step's entries
and pages, and the steps' place in the saga.
tests/integration/test_content_erasure_pg.py runs both steps on Postgres and ClickHouse."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core import content_directory, content_placement, pg
from server.core.content_directory import Entry as Directory
from server.core.content_directory import ShardRange, ShardRefused
from server.core.errors import BackendUnavailableError, HoldsUnreadableError
from server.erasure.app import saga, saga_steps
from server.erasure.domain.scopes import ERASED
from server.erasure.store import mutations, steps_pg
from server.knowledge.app import content_erasure as ce
from server.knowledge.app import content_writer
from server.knowledge.domain import content_batch as cb
from server.knowledge.store import permission_feeds, pg_legal_holds, shard_erasure, source_keys
from server.settings import settings

TEAM = Directory(
    org="acme",
    namespace="team",
    org_id=7,
    ns_id=11,
    shards=(ShardRange(0, 0, 1),),
    state="active",
    generation=3,
    writer_buckets=2,
    models=("m",),
)
FRESH = Directory(**{**TEAM.__dict__, "ns_id": 12, "generation": 1})


class _Fakes:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entries = [TEAM]
        # The active holds each hold read finds, in turn.
        self.holds = [0, 0]
        self.placed: dict[int, content_placement.Placed] = {}
        self.renumbered = (TEAM, FRESH)
        self.take_fails: int | None = None
        # The namespace whose holds keep each one, where it is not itself.
        self.owners: dict[str, str] = {}


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> _Fakes:
    f = _Fakes()

    async def org_entries(_org: str, names: Any = None) -> list[Directory]:
        return [e for e in f.entries if names is None or e.namespace in names]

    async def take(_org: str, _ns: str, bucket: int, *, entry: object = None) -> None:
        if bucket == f.take_fails:
            raise content_writer.WriterStarting(1)
        f.calls.append(f"take:{bucket}")

    async def hand_back(_org: str, _ns: str, bucket: int) -> None:
        f.calls.append(f"hand_back:{bucket}")

    @contextlib.asynccontextmanager
    async def claim(_org: str, ns: str) -> AsyncIterator[None]:
        f.calls.append(f"claim:{ns}")
        yield

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[Any]:
        yield content_directory.Writing("conn")

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[str]:
        f.calls.append("transaction")
        yield "conn"

    async def hold_owners(_org: str, names: Any) -> dict[str, str]:
        return {n: f.owners[n] for n in names if n in f.owners}

    async def active_on(_conn: Any, _org: str, owners: Any) -> int:
        f.calls.append(f"holds:{','.join(owners)}")
        return f.holds.pop(0)

    async def begin_key_step(_w: Any, entry: Directory) -> None:
        f.calls.append("key_step")

    async def end_key_step(_w: Any, entry: Directory) -> None:
        f.calls.append("key_step cleared")

    async def writer_client(shard_id: int) -> str:
        return f"shard{shard_id}"

    async def insert(_c: Any, placed: Any) -> None:
        for p in placed:
            f.calls.append(f"placement:{p.ns_id}:{p.state}:{p.generation}")
            f.placed[p.ns_id] = p

    async def rows(_c: Any, _org_id: int, ns_ids: Any) -> dict[int, Any]:
        return {n: f.placed[n] for n in ns_ids if n in f.placed}

    async def renumber(_w: Any, _org: str, ns: str) -> tuple[Directory, Directory]:
        f.calls.append("renumber")
        old = next(e for e in f.entries if e.namespace == ns)
        return f.renumbered if old is TEAM else (old, Directory(**{**old.__dict__, "ns_id": 99}))

    async def delete_keys(_conn: Any, _org: str, names: Any, saga: str) -> int:
        f.calls.append(f"keys:{','.join(names)}:{saga}")
        return 1

    async def delete_feeds(_conn: Any, _org: str, names: Any) -> None:
        f.calls.append(f"feeds:{','.join(names)}")

    async def insert_placement(entries: Any) -> None:
        for e in entries:
            f.calls.append(f"placement:{e.ns_id}:active:{e.generation}")

    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_writer, "take_for_operation", take)
    monkeypatch.setattr(content_writer, "hand_back", hand_back)
    monkeypatch.setattr(ce, "account_change", claim)
    monkeypatch.setattr(content_directory, "writing", writing)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "connection", transaction)
    monkeypatch.setattr(ce, "hold_owners", hold_owners)
    monkeypatch.setattr(pg_legal_holds, "active_on", active_on)
    monkeypatch.setattr(content_directory, "begin_key_step", begin_key_step)
    monkeypatch.setattr(content_directory, "end_key_step", end_key_step)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(content_placement, "insert", insert)
    monkeypatch.setattr(content_placement, "rows", rows)
    monkeypatch.setattr(content_directory, "renumber", renumber)
    monkeypatch.setattr(source_keys, "delete_namespace_keys", delete_keys)
    monkeypatch.setattr(permission_feeds, "delete_namespaces", delete_feeds)
    monkeypatch.setattr(content_placement, "insert_placement", insert_placement)
    return f


def _marker(f: _Fakes) -> ce.Mark:
    async def mark(conn: Any) -> None:
        f.calls.append(f"mark:{conn}")

    return mark


# -- the namespace step ------------------------------------------------------------------


async def test_a_namespace_step_stops_the_writers_then_drops_the_old_id_and_renumbers(
    fakes: _Fakes,
) -> None:
    assert await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes), saga="s1") == 1
    assert fakes.calls == [
        "take:0",
        "take:1",
        # Its holds read with the key step marked, under the placement's lock.
        "claim:team",
        "holds:team",
        "key_step",
        # The old id dropping one generation up, read back.
        "placement:11:dropping:4",
        # The holds read again; the fresh id, the step's mark, the permission feeds and the
        # keys, last.
        "claim:team",
        "holds:team",
        "renumber",
        "mark:conn",
        "feeds:team",
        "keys:team:s1",
        "placement:12:active:1",
        "hand_back:0",
        "hand_back:1",
    ]


async def test_a_held_namespace_is_left_whole_and_its_writers_handed_back(
    fakes: _Fakes,
) -> None:
    fakes.holds = [1]
    with pytest.raises(HoldsUnreadableError):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    # The refusing read clears a key step an earlier attempt left, in its transaction.
    assert fakes.calls == [
        "take:0",
        "take:1",
        "claim:team",
        "holds:team",
        "key_step cleared",
        "hand_back:0",
        "hand_back:1",
    ]


async def test_a_hold_placed_between_the_two_reads_fails_the_step_before_any_key_goes(
    fakes: _Fakes,
) -> None:
    fakes.holds = [0, 1]
    with pytest.raises(HoldsUnreadableError):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert "placement:11:dropping:4" in fakes.calls
    assert not [c for c in fakes.calls if c.startswith(("renumber", "mark", "feeds", "keys"))]
    # The refusal clears the key step under the claim: a placement is taken again.
    assert fakes.calls[-6:] == [
        "claim:team",
        "holds:team",
        "claim:team",
        "key_step cleared",
        "hand_back:0",
        "hand_back:1",
    ]


def test_a_step_under_a_hold_runs_again_without_counting_its_attempt() -> None:
    held = ce._under_hold(TEAM)
    assert isinstance(held, HoldsUnreadableError) and held.code == "HOLDS_UNREADABLE"
    assert saga._gives_back_attempt(saga_steps.ErasureStepError("content_shards.drop", held))


async def test_a_shadow_or_a_mirror_is_dropped_under_its_owners_claim_and_holds(
    fakes: _Fakes,
) -> None:
    mirror = Directory(**{**TEAM.__dict__, "namespace": "team-mirror", "writer_buckets": 1})
    fakes.entries = [mirror]
    fakes.owners = {"team-mirror": "team"}
    assert await ce.drop_namespaces("acme", ["team-mirror"], mark=_marker(fakes)) == 1
    assert [c for c in fakes.calls if c.startswith(("claim", "holds"))] == [
        "claim:team",
        "holds:team",
    ] * 2


async def test_the_step_is_marked_with_the_last_namespaces_keys_alone(
    fakes: _Fakes,
) -> None:
    lab = Directory(**{**TEAM.__dict__, "namespace": "lab", "ns_id": 21, "writer_buckets": 1})
    fakes.entries = [lab, TEAM]
    fakes.holds = [0] * 4
    assert await ce.drop_namespaces("acme", ["lab", "team"], mark=_marker(fakes), saga="s") == 2
    keys = [c for c in fakes.calls if c.startswith(("keys", "mark"))]
    # A restore that keeps the mark keeps both namespaces' drops.
    assert keys == ["keys:lab:s", "mark:conn", "keys:team:s"]
    # The last namespace's hold fails the step: the first is dropped, and nothing marked.
    fakes.calls.clear()
    fakes.holds = [0, 0, 0, 1]
    with pytest.raises(HoldsUnreadableError):
        await ce.drop_namespaces("acme", ["lab", "team"], mark=_marker(fakes))
    assert "keys:lab:" in fakes.calls and "mark:conn" not in fakes.calls


# The calls of a step that failed after it marked the key step: cleared under the claim.
_CLEARED = ["claim:team", "key_step cleared", "hand_back:0", "hand_back:1"]


async def test_a_namespace_renumbered_since_the_first_read_deletes_nothing(
    fakes: _Fakes,
) -> None:
    other = Directory(**{**TEAM.__dict__, "ns_id": 10})
    fakes.renumbered = (other, FRESH)
    with pytest.raises(ShardRefused):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert not [c for c in fakes.calls if c.startswith(("mark", "keys"))]
    assert fakes.calls[-4:] == _CLEARED


async def test_a_shard_that_does_not_read_back_the_dropping_row_fails_the_step(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def lost(_c: Any, placed: Any) -> None:
        fakes.calls.append("placement lost")

    monkeypatch.setattr(content_placement, "insert", lost)
    with pytest.raises(BackendUnavailableError):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert "renumber" not in fakes.calls
    # The saga may give the step up: no hold placement waits for it.
    assert fakes.calls[-4:] == _CLEARED


async def test_a_key_step_left_marked_leaves_the_steps_own_failure_raised(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unanswered(_w: Any, _entry: Directory) -> None:
        raise ConnectionError("postgres is gone")

    monkeypatch.setattr(content_directory, "end_key_step", unanswered)
    fakes.holds = [0, 1]
    # The hold refusal is the one raised, so the saga still gives the attempt back.
    with pytest.raises(HoldsUnreadableError):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert fakes.calls[-3:] == ["claim:team", "hand_back:0", "hand_back:1"]


async def test_a_failed_take_hands_back_every_lease_taken_and_changes_nothing(
    fakes: _Fakes,
) -> None:
    fakes.take_fails = 1
    with pytest.raises(content_writer.WriterStarting):
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert fakes.calls == ["take:0", "hand_back:0"]


@pytest.mark.parametrize("state", ["moving", "restoring", "dropping"])
async def test_a_namespace_moved_or_restored_meanwhile_is_dropped_on_a_later_run(
    fakes: _Fakes, state: str
) -> None:
    fakes.entries = [Directory(**{**TEAM.__dict__, "state": state})]
    with pytest.raises(BackendUnavailableError) as e:
        await ce.drop_namespaces("acme", ["team"], mark=_marker(fakes))
    assert e.value.extra["reason"] == f"namespace_{state}"
    assert fakes.calls == []


async def test_a_scope_with_no_namespace_on_a_content_shard_marks_the_step_alone(
    fakes: _Fakes,
) -> None:
    assert await ce.drop_namespaces("acme", ["elsewhere"], mark=_marker(fakes)) == 0
    assert fakes.calls == ["transaction", "mark:conn"]


# -- the user step -----------------------------------------------------------------------


def _naming(n: int, *, writer: bool = True, named: tuple[str, ...] = ()) -> shard_erasure.Naming:
    return shard_erasure.Naming(11, b"k%d" % n, n, f"doc://{n}", writer, named)


async def test_a_user_step_ends_the_users_versions_and_scrubs_the_others_page_by_page(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "content_erasure_page_versions", 2)
    pages = [
        [_naming(1), _naming(2, writer=False, named=("published_by", "protected_by"))],
        [_naming(3)],
    ]
    asked: list[tuple[Any, ...]] = []
    sent: list[list[cb.Entry]] = []

    async def naming(
        c: Any, org_id: int, ns_ids: Any, user_id: str, names: Any, limit: int
    ) -> list[shard_erasure.Naming]:
        asked.append((c, org_id, ns_ids, user_id, list(names), limit))
        return pages.pop(0)

    async def submit(entry: Directory, entries: Any) -> list[None]:
        assert entry is TEAM
        sent.append(list(entries))
        return [None] * len(entries)

    monkeypatch.setattr(shard_erasure, "naming", naming)
    monkeypatch.setattr(content_writer, "submit", submit)
    dropping = Directory(**{**TEAM.__dict__, "namespace": "gone", "ns_id": 9, "state": "dropping"})
    fakes.entries = [TEAM, dropping]
    assert await ce.erase_user("acme", "ann", ["Ann@Example.com", "ann"]) == 3
    # The dropping namespace is the namespace step's; the names are compared lower-cased.
    assert asked == [("shard1", 7, [11], "ann", ["ann", "ann@example.com"], 2)] * 2
    [first, second] = sent
    assert [(e.op, e.content_version, e.erasure) for e in first] == [
        (cb.Op.ERASE, 1, True),
        (cb.Op.SCRUB, 2, True),
    ]
    assert first[1].head == {"published_by": ERASED, "protected_by": ERASED}
    assert [(e.op, e.source_uri) for e in second] == [(cb.Op.ERASE, "doc://3")]
    assert fakes.calls == ["transaction", "holds:team"] * 2


async def test_a_user_step_fails_on_a_held_namespace_or_a_refused_entry(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[Any] = []

    async def naming(*_a: Any) -> list[shard_erasure.Naming]:
        return [_naming(1)]

    async def refused(entry: Directory, entries: Any) -> list[Any]:
        sent.append(entries)
        return [cb.Refusal.ABSENT]

    monkeypatch.setattr(shard_erasure, "naming", naming)
    monkeypatch.setattr(content_writer, "submit", refused)
    fakes.holds = [1]
    with pytest.raises(HoldsUnreadableError):
        await ce.erase_user("acme", "ann", ["ann"])
    assert sent == []
    fakes.holds = [0]
    with pytest.raises(BackendUnavailableError):
        await ce.erase_user("acme", "ann", ["ann"])
    assert len(sent) == 1


async def test_a_user_step_waits_out_a_restore_of_any_namespace_of_the_org(
    fakes: _Fakes,
) -> None:
    fakes.entries = [TEAM, Directory(**{**TEAM.__dict__, "namespace": "b", "state": "restoring"})]
    with pytest.raises(BackendUnavailableError) as e:
        await ce.erase_user("acme", "ann", ["ann"])
    assert e.value.extra["reason"] == "namespace_restoring"


# -- the saga ------------------------------------------------------------------------------


def _names(steps: Any) -> list[str]:
    return [n for n, _ in steps]


def test_the_content_steps_run_under_the_postgres_authority_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace = _names(saga_steps.NAMESPACE_STEPS)
    assert namespace.index("content_shards.drop") == namespace.index("pg_knowledge.delete") + 1
    user = _names(saga_steps.USER_STEPS)
    assert user.index("content_shards.erase_by_user") == user.index("pg_knowledge.delete") + 1
    # The namespace step deletes keys in Postgres, so a Postgres restore replays it; the
    # user step writes shard heads alone.
    assert "content_shards.drop" in saga_steps.PG_ONLY_STEPS
    assert "content_shards.erase_by_user" in saga_steps.PG_AUTHORITY_STEPS
    assert "content_shards.erase_by_user" not in saga_steps.PG_ONLY_STEPS
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    for steps in (saga_steps.NAMESPACE_STEPS, saga_steps.USER_STEPS):
        assert not [n for n in _names(saga_steps.authority_steps(steps)) if "content" in n]


async def test_the_namespace_step_marks_the_running_saga_step_with_its_keys(
    fakes: _Fakes, monkeypatch: pytest.MonkeyPatch
) -> None:
    marked: list[tuple[Any, str]] = []

    async def mark(conn: Any, org: str) -> None:
        marked.append((conn, org))

    monkeypatch.setattr(steps_pg, "_mark_step", mark)
    with mutations.saga_scope("s9"):
        assert await saga_steps._step_drop_content_namespaces("acme", ["team", "other"]) == 1
    assert marked == [("conn", "acme")] and "keys:team:s9" in fakes.calls
