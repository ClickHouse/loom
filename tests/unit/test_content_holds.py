"""Legal holds on content namespaces without stores (server/knowledge/app/content_holds.py,
server/knowledge/domain/content_holds.py): a namespace's holds as its shard statements bind
them, a mirror's and unreadable holds, the hold rule's statement, the hold key's wrap
subkey, the read of held versions' document keys, and the release leg: its place in the
source governance worker, the failures it notes and the start of its read of the holds let
go.
tests/integration/test_content_holds_pg.py runs them on Postgres and ClickHouse."""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import random
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from scripts.codegen import content_schema
from server.code.domain.index.repo_documents import address_prefix
from server.core import (
    ch_params,
    content_directory,
    content_placement,
    org_registry,
    pg,
    ttl_cache,
)
from server.core.content_directory import Entry, ShardRange, doc_bucket
from server.core.errors import BackendUnavailableError, HoldsUnreadableError
from server.erasure.app import hold_waits
from server.erasure.store import hold_waits as wait_store
from server.knowledge.app import content_erasure, content_holds, content_writer
from server.knowledge.app.legal_holds import hold_row
from server.knowledge.domain import content_seal as cs
from server.knowledge.domain.content_batch import Op, Refusal
from server.knowledge.domain.content_holds import (
    HELD_KEYS_ANY,
    NO_HOLDS,
    ShardHolds,
    bucket_params,
    bucket_range,
    rule_statement,
    shard_holds,
)
from server.knowledge.domain.legal_holds import MAX_ACTIVE_HOLDS, HeldSet, Hold, Target
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import content_moves, hold_keys, pg_legal_holds
from server.knowledge.store import shard_holds as shard_store
from server.knowledge.workers import source_governance
from server.settings import settings
from server.workers import pass_context
from tests.unit import clickhouse_local
from tests.unit.ch_fake import server_error
from tests.unit.clock_fake import ManualClock

TEAM = Entry("acme", "team", 7, 11, (ShardRange(0, 0, 1),), "active", 1, 2)
MIRROR = Entry("acme", "acl-" + "a" * 24, 7, 12, (ShardRange(0, 0, 1),), "active", 1, 1)
SOURCE = uuid.UUID("11111111-2222-4333-8444-555555555555")
FOREVER = float("inf")


def _hold(hold_no: int, *targets: Target, state: str = "active") -> dict[str, Any]:
    return hold_row(
        Hold(
            org="acme",
            namespace="team",
            hold_no=hold_no,
            state=state,
            reason="matter",
            targets=targets,
            placed_by="human:ann",
            placed_at=None,
            updated_by="human:ann",
            updated_at=None,
            released_by="",
            released_at=None,
            erased_at=None,
            version=1,
        )
    )


# -- a namespace's holds -----------------------------------------------------------------


def test_a_namespaces_targets_bind_as_tags_shard_keys_and_address_prefixes() -> None:
    held = HeldSet({"drive": (1, 2)}, {"doc://a": (3,)}, {"0123456789": (2,)})
    assert shard_holds(held) == ShardHolds(
        tags=((source_tag("drive"), 1), (source_tag("drive"), 2)),
        docs=((cs.doc_address("doc://a"), 3),),
        repos=((address_prefix("0123456789"), 2),),
    )
    found = shard_holds(held)
    assert found.key_holds == {1, 2} and found.doc_holds == {3} and found.holds == {1, 2, 3}
    assert shard_holds(HeldSet({}, {})).empty() and NO_HOLDS.empty()


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    async def active_rows_in(
        _conn: Any, org: str, namespaces: Any
    ) -> dict[str, list[dict[str, Any]]]:
        assert (org, list(namespaces)) == ("acme", ["team"])
        return {"team": rows} if rows else {}

    monkeypatch.setattr(pg_legal_holds, "active_rows_in", active_rows_in)
    return rows


async def test_a_namespace_reads_its_owners_holds_and_a_mirror_their_source_targets(
    records: list[dict[str, Any]],
) -> None:
    records += [
        _hold(1, Target("source", "drive", str(SOURCE))),
        _hold(2, Target("document", "doc://a"), Target("repository", "0123456789")),
    ]
    holds = await content_holds.read_on("conn", TEAM, "team")
    assert holds.owner == "team" and holds.numbers == (1, 2)
    assert holds.shard.key_holds == {1, 2} and holds.shard.doc_holds == {2}
    assert holds.held.covers("drive", "doc://b") == (1,)
    assert holds.held.covers((), "doc://a") == (2,)
    # A mirror holds no document or repository target: only its parent's source targets.
    mirrored = await content_holds.read_on("conn", MIRROR, "team")
    assert mirrored.shard == ShardHolds(tags=((source_tag("drive"), 1),))
    assert mirrored.held.covers((), "doc://a") == () and mirrored.held.covers("drive", "x") == (1,)


async def test_more_holds_than_a_namespace_may_hold_or_one_unread_hold_everything(
    records: list[dict[str, Any]],
) -> None:
    records += [_hold(n, Target("source", "drive")) for n in range(1, MAX_ACTIVE_HOLDS + 2)]
    with pytest.raises(HoldsUnreadableError):
        await content_holds.read_on("conn", TEAM, "team")
    records[:] = [_hold(1, Target("namespace", "team"))]  # a kind this build does not know
    with pytest.raises(HoldsUnreadableError):
        await content_holds.read_on("conn", TEAM, "team")


async def test_a_hold_read_that_postgres_fails_holds_everything(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    @contextlib.asynccontextmanager
    async def gone() -> AsyncIterator[Any]:
        raise ConnectionError("postgres is gone")
        yield

    async def owner_of(entry: Entry) -> str:
        return entry.namespace

    monkeypatch.setattr(pg, "connection", gone)
    monkeypatch.setattr(content_holds, "owner_of", owner_of)
    with pytest.raises(HoldsUnreadableError):
        await content_holds.read(TEAM)


def test_a_step_runs_again_only_on_a_target_its_first_read_did_not_find() -> None:
    first = ShardHolds(tags=(("source:s", 1), ("source:s", 2)), docs=((b"d" * 16, 2),))
    # A hold released or a target removed since: what the step read keeps all the rest.
    assert first.covers(ShardHolds(tags=(("source:s", 1),)))
    assert first.covers(NO_HOLDS)
    # A new hold, or a target added to a hold the first read found.
    assert not first.covers(ShardHolds(tags=(("source:s", 3),)))
    assert not first.covers(ShardHolds(tags=(("source:s", 1),), docs=((b"e" * 16, 1),)))
    assert not first.covers(ShardHolds(repos=(("repo://x/", 1),)))


# -- the hold rule -----------------------------------------------------------------------


def test_a_bucket_range_holds_exactly_the_keys_its_writer_owns() -> None:
    for writer_buckets in (1, 2, 3, 7, 64):
        ranges = [bucket_range(b, writer_buckets) for b in range(writer_buckets)]
        assert ranges[0][0] == bytes(16) and ranges[-1][1] == b"\xff" * 16
        for key in [os.urandom(16) for _ in range(200)]:
            owner = doc_bucket(key, writer_buckets)
            assert [b for b, (lo, hi) in enumerate(ranges) if lo <= key <= hi] == [owner]
    with pytest.raises(ValueError):
        bucket_range(2, 2)


def test_the_rule_ends_only_live_superseded_and_deleted_versions_under_the_guard() -> None:
    guard = content_placement.head_guard(TEAM, erasure=True)
    sql, _ = rule_statement(guard, 7, 11, NO_HOLDS, [], [])
    assert sql.startswith("/* content:hold_rule */\nINSERT INTO heads (")
    assert "IN ('live', 'superseded', 'deleted')" in sql and "'erased'" in sql
    assert "v.top + 1" in sql and sql.rstrip().endswith("SETTINGS join_use_nulls = 0")
    assert f"AND {guard}" in sql
    # An erased head keeps no key, group or person.
    assert "v.newest_wrapped_key" not in sql and "v.newest_key_no" in sql


def test_the_rules_parameters_name_each_holds_keys_and_a_bucket_its_range() -> None:
    holds = ShardHolds(tags=(("source:drive", 1),), docs=((b"d" * 16, 2),))
    _, params = rule_statement("1", 7, 11, holds, [(SOURCE, 2), (SOURCE, 2)], [(SOURCE, 1, 1)])
    assert (params["org_id"], params["ns_id"]) == (7, 11) and "first" not in params
    assert params["live0"] == [(SOURCE, 2)] and params["kept0"] == [(SOURCE, 1, 1)]
    assert params["doc_holds"] == [2] and params["held_names0"] == [("source:drive", 1)]
    assert params["held_docs0"] == [(b"d" * 16, 2)]
    first, last = bucket_range(1, 2)
    assert bucket_params(1, 2) == {"first": first, "last": last}


# -- keys --------------------------------------------------------------------------------


def test_a_hold_keys_wrap_subkey_is_neither_a_source_keys_nor_the_whole_key() -> None:
    secret = os.urandom(cs.KEY_BYTES)
    hold_wrap = cs.hold_wrap_key(cs.HoldKey(secret))
    source_wrap, source_sealing = cs.subkeys(cs.SourceKey(secret))
    taken = {hold_wrap.secret, source_wrap.secret, source_sealing.secret}
    # Postgres re-wraps source keys under the whole hold key: no subkey is those bytes.
    assert len(taken) == 3 and secret not in taken
    with pytest.raises(TypeError):
        cs.hold_wrap_key(cs.SourceKey(secret))  # type: ignore[arg-type]
    document = cs.new_document_key()
    assert cs.unwrap(hold_wrap, cs.wrap(hold_wrap, document)) == document


def test_a_wait_names_the_sagas_erasure_or_a_fresh_one_outside_a_saga() -> None:
    saga = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
    assert str(content_holds.erasure_id(saga)) == saga
    assert content_holds.erasure_id("") != content_holds.erasure_id("")


# -- the release leg ---------------------------------------------------------------------


async def test_the_release_leg_reaches_content_shards_under_the_postgres_authority_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[str] = []

    async def release_holds(result: content_holds.Released, stop_at: float) -> None:
        ran.append("holds")
        result.holds += 1

    async def finish_waits(result: content_holds.Released, stop_at: float) -> None:
        ran.append("waits")
        result.waits += 2

    monkeypatch.setattr(content_holds, "release_holds", release_holds)
    monkeypatch.setattr(content_erasure, "finish_waits", finish_waits)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert not (await source_governance._content_holds_leg(stop_at=1e18)).any()
    assert ran == []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    done = await source_governance._content_holds_leg(stop_at=1e18)
    assert ran == ["holds", "waits"] and (done.holds, done.waits, done.left) == (1, 2, False)


@pytest.mark.parametrize("failing", ["holds", "waits"])
async def test_a_content_release_step_that_fails_is_noted_and_adds_no_work_left(
    monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """Fails when a failure that stops a step counts as work the pass left, which marks the
    pass behind for as long as the failure lasts: the failure is noted, and `left` is what
    the steps before it set, a page of holds let go with more to read here."""
    noted: list[str] = []

    async def release_holds(result: content_holds.Released, stop_at: float) -> None:
        if failing == "holds":
            raise ConnectionError("postgres is gone")
        result.left = True

    async def finish_waits(result: content_holds.Released, stop_at: float) -> None:
        raise ConnectionError("the directory is gone")

    monkeypatch.setattr(content_holds, "release_holds", release_holds)
    monkeypatch.setattr(content_erasure, "finish_waits", finish_waits)
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    done = await source_governance._content_holds_leg(stop_at=1e18)
    assert done.left == (failing == "waits") and noted == ["content legal holds"]


@pytest.mark.parametrize("state", ["moving", "restoring", "dropping"])
async def test_a_hold_let_go_on_a_namespace_that_is_not_active_keeps_its_key_and_is_no_work_left(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Fails when a hold whose namespace is being moved, restored or dropped counts as work
    the pass left, which marks the pass behind for as long as the namespace stays so, or is
    in no count: the hold keeps its key, its rule runs on nothing, `left` stays unset and
    the hold is counted `not_active`."""
    waiting = Entry(**{**TEAM.__dict__, "state": state})

    async def covered(org: str, owner: str) -> list[Entry]:
        return [waiting]

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[Any]:
        raise AssertionError("no key is deleted while a namespace it covered is not active")
        yield

    @contextlib.asynccontextmanager
    async def operation_leases(*_args: Any, **_kw: Any) -> AsyncIterator[Any]:
        raise AssertionError("no rule runs on a namespace that is not active")
        yield

    monkeypatch.setattr(content_holds, "_covered", covered)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(content_writer, "operation_leases", operation_leases)
    result = content_holds.Released()
    await content_holds._let_go("acme", "team", 1, result)
    assert not result.left and result.counts() == {**_NONE, "not_active": 1}


# The counts of a pass that did nothing.
_NONE = {"holds": 0, "erased": 0, "waits": 0, "unreadable": 0, "not_active": 0, "failed": 0}


class _LetGo:
    """The holds with a key and no active record, and the orgs and namespaces whose hold
    rule fails."""

    def __init__(self) -> None:
        self.keys: list[tuple[str, str, int]] = []
        self.fails: set[str] = set()
        self.limits: list[int] = []
        # The content namespaces an org's holds cover, where not its owner's alone, active.
        self.covered: dict[str, list[Entry]] = {}
        # The namespaces whose writer leases the passes took, in turn.
        self.leased: list[str] = []


@pytest.fixture
def let_go(monkeypatch: pytest.MonkeyPatch) -> _LetGo:
    """The stores a release pass reads and writes, in memory: each hold covers one content
    namespace, its owner's."""
    f = _LetGo()

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[str]:
        yield "conn"

    async def read_let_go(_conn: Any, limit: int, start: int) -> list[tuple[str, str, int]]:
        # As the store's statement: key order from the hold `start` picks, wrapping round.
        f.limits.append(limit)
        stored = sorted(f.keys)
        at = start % len(stored) if stored else 0
        return (stored[at:] + stored[:at])[:limit]

    async def covered(org: str, owner: str) -> list[Entry]:
        own = Entry(**{**TEAM.__dict__, "org": org, "namespace": owner})
        return f.covered.get(org, [own])

    @contextlib.asynccontextmanager
    async def operation_leases(
        org: str, namespace: str, buckets: Any, *, entry: Any = None
    ) -> AsyncIterator[list[Any]]:
        f.leased.append(namespace)
        yield []

    async def read(entry: Entry) -> content_holds.Holds:
        return content_holds.Holds(entry.namespace)

    async def apply_rule(entry: Entry, holds: content_holds.Holds) -> int:
        if f.fails & {entry.org, entry.namespace}:
            raise BackendUnavailableError("the shard's writer is down", retry_after_s=1)
        return 1

    async def delete_hold(_conn: Any, org: str, namespace: str, hold_no: int) -> None:
        f.keys.remove((org, namespace, hold_no))

    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(pg, "transaction", connection)
    monkeypatch.setattr(hold_keys, "let_go", read_let_go)
    monkeypatch.setattr(hold_keys, "delete_hold", delete_hold)
    monkeypatch.setattr(content_holds, "_covered", covered)
    monkeypatch.setattr(content_holds, "read", read)
    monkeypatch.setattr(content_holds, "apply_rule", apply_rule)
    monkeypatch.setattr(content_writer, "operation_leases", operation_leases)
    return f


@pytest.mark.parametrize("mirror_first", [False, True])
async def test_a_hold_left_for_a_namespace_that_is_not_active_rules_the_active_ones_once(
    let_go: _LetGo, caplog: pytest.LogCaptureFixture, mirror_first: bool
) -> None:
    """Fails when each pass rules again the namespaces of a hold it leaves in place, which
    takes the owner's writer leases at every pass while its mirror is being moved, or when
    a namespace listed after the mirror waits for it: the owner is ruled in the first pass
    and once, the mirror once it is active, and the hold's key goes then. Each pass that
    leaves the hold counts it `not_active`; the first says so in an info log line that names
    the hold by org, namespace and number, which no other hold has, and the next at debug,
    so a hold that waits is not a line at every pass."""
    moving = Entry(**{**MIRROR.__dict__, "state": "moving"})
    let_go.keys = [("acme", "team", 1)]
    let_go.covered["acme"] = [moving, TEAM] if mirror_first else [TEAM, moving]
    caplog.set_level(logging.DEBUG, logger=content_holds.log.name)
    left = []
    for _ in range(2):
        result = content_holds.Released()
        await content_holds.release_holds(result, FOREVER)
        left.append((result.erased, result.holds, result.not_active, result.left))
    assert left == [(1, 0, 1, False), (0, 0, 1, False)]
    assert let_go.leased == ["team"] and let_go.keys == [("acme", "team", 1)]
    line = (
        "content holds: release of acme/team/H-1 left for a later pass: "
        "a namespace it covers is moving"
    )
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.INFO, line),
        (logging.DEBUG, line),
    ]
    let_go.covered["acme"] = [MIRROR, TEAM] if mirror_first else [TEAM, MIRROR]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert let_go.leased == ["team", MIRROR.namespace] and let_go.keys == []
    assert result.counts() == {**_NONE, "holds": 1, "erased": 1}


async def test_a_namespace_restored_since_it_was_ruled_for_a_hold_is_ruled_again(
    let_go: _LetGo,
) -> None:
    """Fails when a namespace ruled for a hold left in place is taken for ruled after a
    restore, which serves it at a later generation: the hold's next pass rules it again."""
    let_go.keys = [("acme", "team", 1)]
    let_go.covered["acme"] = [TEAM, Entry(**{**MIRROR.__dict__, "state": "moving"})]
    await content_holds.release_holds(content_holds.Released(), FOREVER)
    restored = Entry(**{**TEAM.__dict__, "generation": TEAM.generation + 1})
    let_go.covered["acme"] = [restored, MIRROR]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert let_go.leased == ["team", "team", MIRROR.namespace]
    assert (result.erased, result.holds) == (2, 1) and let_go.keys == []


@pytest.mark.parametrize("flipped", [False, True], ids=["aborted", "flipped"])
async def test_a_namespace_moved_since_it_was_ruled_for_a_hold_is_ruled_again_once_flipped(
    let_go: _LetGo, flipped: bool
) -> None:
    """Fails when a move of a namespace ruled for a hold left in place is not followed: a
    flip serves the namespace from another shard a generation later, where it is ruled
    again, and a move that is aborted leaves it on the copy that took the rule, which is
    not ruled twice. While it moves, the hold is left for it and counted."""
    let_go.keys = [("acme", "team", 1)]
    mirror = Entry(**{**MIRROR.__dict__, "state": "moving"})
    let_go.covered["acme"] = [mirror, TEAM]
    await content_holds.release_holds(content_holds.Released(), FOREVER)
    let_go.covered["acme"] = [mirror, Entry(**{**TEAM.__dict__, "state": "moving"})]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert let_go.leased == ["team"] and result.counts() == {**_NONE, "not_active": 1}
    on_target = {"generation": TEAM.generation + 1, "shards": (ShardRange(0, 0, 5),)}
    let_go.covered["acme"] = [MIRROR, Entry(**{**TEAM.__dict__, **(on_target if flipped else {})})]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert let_go.leased == ["team", MIRROR.namespace, *(["team"] if flipped else [])]
    assert result.holds == 1 and let_go.keys == []


async def test_a_namespace_whose_writer_bucket_count_changed_since_it_was_ruled_is_ruled_again(
    let_go: _LetGo,
) -> None:
    """Fails when the record takes a namespace for ruled by its id and generation alone: a
    change of its writer-bucket count gives it other shard entries at the same generation,
    and the hold's next pass rules it once more, as the page says. Both rows are ones the
    directory writes: two buckets on a shard, then the entries `bucket_change` gives them
    for four."""
    placed = Entry(**{**TEAM.__dict__, "shards": content_directory.one_entry(1, 2)})
    content_directory.check_ranges(placed.shards, placed.writer_buckets)
    let_go.keys = [("acme", "team", 1)]
    let_go.covered["acme"] = [placed, Entry(**{**MIRROR.__dict__, "state": "moving"})]
    await content_holds.release_holds(content_holds.Released(), FOREVER)
    wider = content_directory.bucket_change(placed, 4)
    assert wider == (ShardRange(0, 3, 1),)
    changed = Entry(**{**placed.__dict__, "writer_buckets": 4, "shards": wider})
    let_go.covered["acme"] = [changed, MIRROR]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert let_go.leased == ["team", "team", MIRROR.namespace]
    assert (result.erased, result.holds) == (2, 1) and let_go.keys == []


async def test_a_short_page_with_a_hold_on_a_namespace_that_is_not_active_leaves_no_work(
    let_go: _LetGo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a hold left for a namespace being moved counts as work the pass left: a
    page shorter than the limit, with such a hold on it, leaves `left` unset, lets the
    other hold go and counts the one it left."""
    monkeypatch.setattr(content_holds.secrets, "randbits", lambda _bits: 0)
    let_go.keys = [("acme", "team", 1), ("zeta", "docs", 1)]
    let_go.covered["acme"] = [Entry(**{**TEAM.__dict__, "state": "moving"})]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert not result.left and let_go.keys == [("acme", "team", 1)]
    assert result.counts() == {**_NONE, "holds": 1, "erased": 1, "not_active": 1}


async def test_a_hold_whose_release_fails_is_noted_and_the_others_are_let_go(
    let_go: _LetGo, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted: list[str] = []
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    # The read starts at the hold that fails, so the other hold is read after a failure.
    monkeypatch.setattr(content_holds.secrets, "randbits", lambda _bits: 0)
    let_go.keys = [("acme", "team", 1), ("zeta", "docs", 1)]
    let_go.fails = {"acme"}
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert (result.holds, result.erased, result.failed) == (1, 1, ["acme/team/H-1"])
    assert noted == ["content hold release"] and let_go.keys == [("acme", "team", 1)]
    # The line names the hold by the key of its row: `zeta/docs` has an H-1 too.
    [warned] = [r.getMessage() for r in caplog.records if r.name == content_holds.log.name]
    assert warned.startswith("content holds: release of acme/team/H-1 left for a later pass: ")
    # The key of the hold that failed stays, so the next call reads the hold, and its rule,
    # which did not return, runs.
    let_go.fails = set()
    again = content_holds.Released()
    await content_holds.release_holds(again, FOREVER)
    assert (again.holds, again.erased, again.failed) == (1, 1, []) and let_go.keys == []
    assert noted == ["content hold release"]


async def test_a_hold_whose_rule_fails_on_one_namespace_is_ruled_there_alone_by_the_next_pass(
    let_go: _LetGo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failure forgets the namespaces ruled before it, which rules them again
    at each pass for as long as it lasts, or when a namespace is recorded before its rule
    returned, which deletes the hold's key over a rule that did not run: the next pass
    takes the leases of the namespace whose rule failed alone, and its rule runs."""
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": None)
    let_go.keys = [("acme", "team", 1)]
    let_go.covered["acme"] = [TEAM, MIRROR]
    let_go.fails = {MIRROR.namespace}
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert (result.erased, result.holds, result.failed) == (1, 0, ["acme/team/H-1"])
    assert let_go.leased == ["team", MIRROR.namespace]
    let_go.fails = set()
    again = content_holds.Released()
    await content_holds.release_holds(again, FOREVER)
    assert let_go.leased == ["team", MIRROR.namespace, MIRROR.namespace]
    assert (again.erased, again.holds, again.failed) == (1, 1, []) and let_go.keys == []


async def test_a_namespace_ruled_before_one_whose_holds_cannot_be_read_is_not_ruled_again(
    let_go: _LetGo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when holds that cannot be read forget the namespaces ruled before them, which
    rules those again at each pass for as long as the holds stay unread: the hold is counted
    `unreadable` and keeps its key, and the next pass takes the leases of the namespace
    whose holds it could not read alone."""
    unread = {MIRROR.namespace}

    async def read(entry: Entry) -> content_holds.Holds:
        if entry.namespace in unread:
            raise content_holds.unreadable(entry.namespace)
        return content_holds.Holds(entry.namespace)

    monkeypatch.setattr(content_holds, "read", read)
    let_go.keys = [("acme", "team", 1)]
    let_go.covered["acme"] = [TEAM, MIRROR]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert result.counts() == {**_NONE, "erased": 1, "unreadable": 1}
    assert let_go.leased == ["team", MIRROR.namespace] and let_go.keys == [("acme", "team", 1)]
    unread.clear()
    again = content_holds.Released()
    await content_holds.release_holds(again, FOREVER)
    assert let_go.leased == ["team", MIRROR.namespace, MIRROR.namespace]
    assert again.counts() == {**_NONE, "holds": 1, "erased": 1} and let_go.keys == []


async def test_a_hold_is_named_escaped_in_its_log_lines_and_as_stored_in_the_pass_outcome(
    let_go: _LetGo, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a log line prints a hold's org or namespace as stored: a name from before
    the name rules may hold a line break, which would start a log line of its own. Both
    lines print the hold's key escaped, and the pass outcome keeps it as stored."""
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": None)
    monkeypatch.setattr(content_holds.secrets, "randbits", lambda _bits: 0)
    failing, moving = "ac\nme", "ze\nta"
    let_go.keys = [(failing, "team", 1), (moving, "docs", 2)]
    let_go.fails = {failing}
    waiting = {"org": moving, "namespace": "docs", "state": "moving"}
    let_go.covered[moving] = [Entry(**{**TEAM.__dict__, **waiting})]
    caplog.set_level(logging.INFO, logger=content_holds.log.name)
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert result.failed == ["ac\nme/team/H-1"] and result.not_active == 1
    warned, left = [r.getMessage() for r in caplog.records if r.name == content_holds.log.name]
    assert warned.startswith("content holds: release of ac\\nme/team/H-1 left for a later pass: ")
    assert left == (
        "content holds: release of ze\\nta/docs/H-2 left for a later pass: "
        "a namespace it covers is moving"
    )


async def test_the_record_of_a_hold_goes_once_its_key_is_deleted_and_not_before(
    let_go: _LetGo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the record of the namespaces ruled for a hold outlasts the hold's key,
    held until its life or the bound ends it, or goes before the key does: a delete that
    fails keeps the record, so the next pass deletes the key over the rule that ran and
    rules nothing again, and from then the record has no entry for the hold."""
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": None)
    hold, delete = ("acme", "team", 1), hold_keys.delete_hold
    failed: list[int] = []

    async def delete_hold(conn: Any, org: str, namespace: str, hold_no: int) -> None:
        if not failed:
            failed.append(hold_no)
            raise BackendUnavailableError("the delete did not commit", retry_after_s=1)
        await delete(conn, org, namespace, hold_no)

    monkeypatch.setattr(hold_keys, "delete_hold", delete_hold)
    let_go.keys = [hold]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert (result.erased, result.holds, result.failed) == (1, 0, ["acme/team/H-1"])
    assert hold in content_holds._ruled
    again = content_holds.Released()
    await content_holds.release_holds(again, FOREVER)
    assert (again.erased, again.holds, again.failed) == (0, 1, [])
    assert let_go.leased == ["team"] and let_go.keys == []
    assert hold not in content_holds._ruled


async def test_a_hold_left_for_longer_than_its_record_lives_is_ruled_and_named_once_more(
    let_go: _LetGo, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the record of a hold left in place never ends, so that an entry no pass
    removes stays for as long as the process runs, or is renewed by each pass that reads
    it: within the hour after its last write the owner is ruled once and the hold named at
    info once, and the first pass after that hour rules the owner and names the hold at
    info again. The hour and the bound are the ones the page states."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ttl_cache, "time", clock)
    let_go.keys = [("acme", "team", 1)]
    let_go.covered["acme"] = [TEAM, Entry(**{**MIRROR.__dict__, "state": "moving"})]
    caplog.set_level(logging.DEBUG, logger=content_holds.log.name)
    record = content_holds._ruled
    assert (record.ttl_s, record.maxsize) == (3600, 10_000)
    for later in (0.0, 3599.0, 2.0):
        clock.advance(later)
        await content_holds.release_holds(content_holds.Released(), FOREVER)
    assert let_go.leased == ["team", "team"]
    said = [r.levelno for r in caplog.records if r.name == content_holds.log.name]
    assert said == [logging.INFO, logging.DEBUG, logging.INFO]


async def test_a_hold_let_go_under_unreadable_holds_is_counted_and_not_noted(
    let_go: _LetGo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when holds that cannot be read are noted on the pass as a failure, or stop the
    holds read after them: the hold let go is counted `unreadable` and keeps its key."""
    noted: list[str] = []
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": noted.append(what))
    monkeypatch.setattr(content_holds.secrets, "randbits", lambda _bits: 0)

    async def read(entry: Entry) -> content_holds.Holds:
        if entry.org == "acme":
            raise content_holds.unreadable(entry.namespace)
        return content_holds.Holds(entry.namespace)

    monkeypatch.setattr(content_holds, "read", read)
    let_go.keys = [("acme", "team", 1), ("zeta", "docs", 1)]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert (result.unreadable, result.holds, result.failed) == (1, 1, [])
    assert noted == [] and let_go.keys == [("acme", "team", 1)]


async def test_an_org_a_move_between_cells_fences_keeps_its_holds_for_the_next_cell(
    let_go: _LetGo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the release leg lets go of a fenced org's hold: both cells of the move
    reach the org's shards, and only the cell that serves it after the flip applies the rule
    and deletes the key."""
    fenced = True
    monkeypatch.setattr(org_registry, "fenced", lambda org: fenced and org == "acme")
    let_go.keys = [("acme", "team", 1), ("zeta", "docs", 1)]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert (result.holds, result.erased, result.failed) == (1, 1, [])
    assert let_go.keys == [("acme", "team", 1)]
    fenced = False
    again = content_holds.Released()
    await content_holds.release_holds(again, FOREVER)
    assert (again.holds, again.erased) == (1, 1) and let_go.keys == []


@pytest.mark.parametrize("before", [0, 1])
async def test_the_release_leg_lets_go_of_no_hold_while_the_cell_gate_is_shut(
    let_go: _LetGo, monkeypatch: pytest.MonkeyPatch, before: int
) -> None:
    """Fails when the release leg lets go of a hold while this process's gate is shut, when
    its listing may be older than a move's fence, or marks the pass behind for the full page
    it ends: the holds after the gate shut keep their keys for a pass whose gate is open."""
    monkeypatch.setattr(settings, "content_hold_release_page", 2)
    monkeypatch.setattr(content_holds.secrets, "randbits", lambda _bits: 0)
    # The gate shuts before the walk, or once it took its first hold's leases.
    shut = True
    monkeypatch.setattr(org_registry, "gate_shut", lambda: shut and len(let_go.leased) >= before)
    let_go.keys = [("acme", "team", 1), ("zeta", "docs", 1)]
    result = content_holds.Released()
    await content_holds.release_holds(result, FOREVER)
    assert (result.holds, result.failed, result.left) == (before, [], False)
    assert len(let_go.keys) == 2 - before and len(let_go.leased) == before
    shut = False
    again = content_holds.Released()
    await content_holds.release_holds(again, FOREVER)
    assert again.holds == 2 - before and let_go.keys == []


async def test_a_page_of_holds_that_never_finish_leaves_the_later_holds_to_be_let_go(
    let_go: _LetGo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pass_context, "note_failure", lambda e, what="": None)
    monkeypatch.setattr(settings, "content_hold_release_page", 4)
    monkeypatch.setattr(content_holds.secrets, "randbits", random.Random(7).getrandbits)
    stuck = [("acme", "team", n) for n in range(1, 5)]
    let_go.keys = [*stuck, *(("zeta", "docs", n) for n in range(1, 4))]
    let_go.fails = {"acme"}
    passes = 0
    while let_go.keys != stuck:
        passes += 1
        assert passes <= 8, "the random start never reached every hold that can be let go"
        result = content_holds.Released()
        await content_holds.release_holds(result, FOREVER)
        # A pass reads one page, whatever the holds it leaves in place.
        assert result.left and result.holds + len(result.failed) <= 4
    assert let_go.limits == [4] * passes


async def test_the_read_of_the_holds_let_go_sends_its_limit_and_its_start() -> None:
    sent: list[tuple[Any, ...]] = []

    class Conn:
        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            sent.append(args)
            return [{"org": "acme", "namespace": "team", "hold_no": 3}]

    assert await hold_keys.let_go(Conn(), 100, 2**62) == [("acme", "team", 3)]
    # What the statement returns for a start is held on Postgres, by the integration case.
    assert sent == [(100, 2**62)]


# -- a step's keys -------------------------------------------------------------------------


def _lacking(doc_key: bytes, hold_no: int = 2) -> shard_store.Lacking:
    return shard_store.Lacking(doc_key, 1, "doc://a", SOURCE, 1, b"w", hold_no)


@pytest.fixture
def shard(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """One shard of `TEAM`'s writer buckets, the step's statements on it recorded."""
    s: dict[str, Any] = {"calls": [], "found": None, "transactions": 0}

    @contextlib.asynccontextmanager
    async def transaction() -> AsyncIterator[str]:
        s["transactions"] += 1
        yield "conn"

    async def writer_client(shard_id: int) -> str:
        return f"shard{shard_id}"

    async def make(_conn: Any, org: str, holds: Any) -> None:
        s["calls"].append(("make", sorted(holds)))

    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(hold_keys, "make", make)
    return s


async def test_a_step_writes_the_held_keys_rows_through_the_writer_and_reads_them_back(
    shard: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The document holds' keys are made before the read of what lacks a row. The rows go as
    carries of their versions through the writer, under the step's own leases, so the batch
    log holds them. A version whose source key no hold keeps gets no row: the rule erases
    it, and the read back does not wait for it."""
    holds = content_holds.Holds("team", (2,), ShardHolds(docs=((b"a" * 16, 2),)))
    written = content_holds.held_key_row(TEAM, b"a" * 16, 1, 2, b"x")
    held = [object()]
    refusals: list[Refusal | None] = [None]

    async def lacking(*_a: Any) -> list[shard_store.Lacking]:
        shard["calls"].append(("lacking",))
        return [_lacking(b"a" * 16), _lacking(b"b" * 16)]

    async def rows(entry: Entry, owner: str, found: Any) -> dict[Any, list[dict[str, Any]]]:
        return {("doc://a", 1): [written]}

    async def write(entry: Entry, leases: Any, entries: Any) -> list[Refusal | None]:
        assert leases is held
        shard["calls"].append(("write", [(e.op, e.source_uri, e.content_version) for e in entries]))
        assert [e.rows for e in entries] == [{"held_keys": (written,)}]
        return refusals

    async def read_back(_c: Any, org_id: int, ns_id: int, versions: Any, holds: Any) -> Any:
        shard["calls"].append(("read", sorted(versions), sorted(holds)))
        return shard["found"]

    monkeypatch.setattr(shard_store, "lacking", lacking)
    monkeypatch.setattr(content_holds, "_held_key_rows", rows)
    monkeypatch.setattr(content_writer, "write_as_operation", write)
    monkeypatch.setattr(shard_store, "held_keys", read_back)
    shard["found"] = {(b"a" * 16, 1): {2: b"x"}}
    assert await content_holds.write_held_keys(TEAM, holds, held) == 1  # type: ignore[arg-type]
    assert shard["calls"] == [
        ("make", [("team", 2)]),
        ("lacking",),
        ("write", [(Op.CARRY, "doc://a", 1)]),
        ("read", [(b"a" * 16, 1)], [2]),
    ]
    # A row it wrote and did not read back, or one the writer refused, stops the step
    # before any key goes.
    shard["found"] = {}
    with pytest.raises(BackendUnavailableError):
        await content_holds.write_held_keys(TEAM, holds, held)  # type: ignore[arg-type]
    shard["found"], refusals[0] = {(b"a" * 16, 1): {2: b"x"}}, Refusal.ABSENT
    shard["calls"].clear()
    with pytest.raises(BackendUnavailableError):
        await content_holds.write_held_keys(TEAM, holds, held)  # type: ignore[arg-type]
    assert [c[0] for c in shard["calls"]] == ["make", "lacking", "write"]


async def test_a_step_with_no_document_target_makes_no_key_and_opens_no_transaction(
    shard: dict[str, Any],
) -> None:
    """Fails when a namespace whose holds keep only source keys opens a Postgres transaction
    for the document holds' keys: it has no `held_keys` row to write, and the key
    transaction makes its holds' keys."""
    holds = content_holds.Holds("team", (1,), ShardHolds(tags=(("source:s", 1),)))
    assert await content_holds.write_held_keys(TEAM, holds, []) == 0
    assert shard["calls"] == [] and shard["transactions"] == 0


async def test_a_split_namespaces_kept_keys_are_read_on_the_shard_of_each_document(
    shard: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a shard is asked for a document whose bucket another shard holds: from a
    split's flip to its drop the source copy keeps the moved buckets' rows as they were at
    the flip, so a version that lacks its kept key there would get a second row. A shard
    that holds none of the named documents is not read."""
    shards = (ShardRange(0, 0, 1), ShardRange(1, 2, 2), ShardRange(3, 3, 3))
    spread = Entry(**{**TEAM.__dict__, "shards": shards, "writer_buckets": 4})
    first, last = b"\x00" * 16, b"\xff" * 16
    assert (spread.shard_of(first), spread.shard_of(last)) == (1, 3)
    holds = content_holds.Holds(
        "team", (2, 3), ShardHolds(tags=(("source:s", 3),), docs=((first, 2), (last, 3)))
    )
    asked: dict[str, tuple[tuple[bytes, int], ...]] = {}

    async def lacking(c: str, org_id: int, ns_id: int, held: ShardHolds) -> list[Any]:
        asked[c] = held.docs
        return []

    monkeypatch.setattr(shard_store, "lacking", lacking)
    assert await content_holds.write_held_keys(spread, holds, []) == 0
    assert asked == {"shard1": ((first, 2),), "shard3": ((last, 3),)}


async def test_the_kept_source_keys_are_read_one_writer_bucket_at_a_time(
    shard: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    holds = content_holds.Holds("team", (1,), ShardHolds(tags=(("source:s", 1),)))

    async def source_keys(
        _c: Any, org_id: int, ns_id: int, held: Any, bucket: int, buckets: int
    ) -> list[tuple[uuid.UUID, int, int]]:
        shard["calls"].append(("bucket", bucket, buckets))
        return [(SOURCE, 1, 1), (SOURCE, bucket + 1, 1)]

    monkeypatch.setattr(shard_store, "source_keys", source_keys)
    both = Entry("acme", "team", 7, 11, (ShardRange(0, 1, 0),), "active", 1, 2)
    kept = await content_holds.kept_source_keys(both, holds)
    assert shard["calls"] == [("bucket", 0, 2), ("bucket", 1, 2)]
    assert kept == [("team", 1, "team", SOURCE, 1), ("team", 1, "team", SOURCE, 2)]


async def test_only_a_hold_that_keeps_source_keys_gets_a_key_in_the_key_transaction(
    shard: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def rewrap(_conn: Any, org: str, kept: Any) -> int:
        shard["calls"].append(("rewrap", list(kept)))
        return len(kept)

    monkeypatch.setattr(hold_keys, "rewrap", rewrap)
    kept = [("team", 1, "team", SOURCE, 1)]
    held = ShardHolds(tags=(("source:s", 1),), docs=((b"a" * 16, 2),))
    assert await content_holds.rewrap(
        "conn", TEAM, content_holds.Holds("team", (1, 2, 3), held), kept
    )
    assert shard["calls"] == [("make", [("team", 1)]), ("rewrap", kept)]
    shard["calls"].clear()
    docs_only = content_holds.Holds("team", (2,), ShardHolds(docs=((b"a" * 16, 2),)))
    assert await content_holds.rewrap("conn", TEAM, docs_only, []) == 0
    assert shard["calls"] == []


async def test_a_restore_applies_the_rule_unguarded_to_its_buckets_where_a_hold_was(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace whose holds' owner never had a hold gets no statement. One with a hold
    record, active or released, gets the rule on each bucket the restore replayed, on the
    restore's client, with no placement guard: the restore's fence keeps writers out."""
    calls: list[tuple[Any, ...]] = []
    recorded = [False]

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[str]:
        yield "conn"

    async def owner_of(_entry: Entry) -> str:
        return "team"

    async def any_on(_conn: Any, org: str, namespace: str) -> bool:
        calls.append(("any", org, namespace))
        return recorded[0]

    async def read_on(_conn: Any, _entry: Entry, owner: str) -> content_holds.Holds:
        return content_holds.Holds(owner, (1,), ShardHolds(tags=(("source:s", 1),)))

    async def live_keys(_conn: Any, _org: str, _namespace: str) -> list[tuple[uuid.UUID, int]]:
        return [(SOURCE, 2)]

    async def kept_keys(*_a: Any) -> list[tuple[int, uuid.UUID, int]]:
        return [(1, SOURCE, 1)]

    async def apply_rule(c: Any, sql: str, params: dict[str, Any]) -> int:
        unguarded = sql.rstrip().endswith(
            f"AND {content_holds.UNGUARDED}\nSETTINGS join_use_nulls = 0"
        )
        calls.append(("rule", c, unguarded, params["first"], params["live0"], params["kept0"]))
        return 3

    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(content_holds, "owner_of", owner_of)
    monkeypatch.setattr(pg_legal_holds, "any_on", any_on)
    monkeypatch.setattr(content_holds, "read_on", read_on)
    monkeypatch.setattr(content_holds.source_keys, "live_keys", live_keys)
    monkeypatch.setattr(hold_keys, "kept_keys", kept_keys)
    monkeypatch.setattr(shard_store, "apply_rule", apply_rule)
    assert await content_holds.rule_after_restore("new", TEAM, [1]) == 0
    assert calls == [("any", "acme", "team")]
    recorded[0] = True
    calls.clear()
    assert await content_holds.rule_after_restore("new", TEAM, [1]) == 3
    first, _ = bucket_range(1, TEAM.writer_buckets)
    assert calls == [
        ("any", "acme", "team"),
        ("rule", "new", True, first, [(SOURCE, 2)], [(SOURCE, 1, 1)]),
    ]


@pytest.mark.parametrize("state", ["draining", "dropping", "active"])
async def test_the_rule_writes_on_every_bucket_of_a_flipped_moves_source_copy_until_its_drop(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    """Fails when the rule skips the source copy a flipped move keeps until its drop, which
    then keeps the versions the rule ends on the target, plaintext vectors and postings
    among them, until an operator's next move run; when that copy takes only the buckets
    the directory row places on it, though it holds every bucket the move took, or a
    split's copy takes the buckets it kept; when a refusal there because its drop began
    fails the step, or marks the copy for a recount; or when a refusal on a copy whose
    `draining` row never landed passes."""
    calls: list[tuple[Any, ...]] = []

    async def rule(*_a: Any) -> tuple[str, dict[str, Any]]:
        return "sql", {}

    async def writer_client(shard_id: int) -> str:
        return f"shard{shard_id}"

    async def apply_rule(c: Any, sql: str, params: dict[str, Any]) -> int:
        if c == "shard5" and state != "draining":
            raise server_error(f"{content_placement.GUARD_MESSAGE}: while executing throwIf")
        calls.append(("rule", c, params["first"]))
        return 1

    async def mark_recount(c: Any, **_kw: Any) -> None:
        calls.append(("recount", c))

    moved = [ShardRange(0, 1, 5)]

    async def draining(_org: str, _ns: str, ns_id: int) -> list[ShardRange]:
        assert ns_id == TEAM.ns_id
        return moved

    async def rows(c: Any, org_id: int, ns_ids: Any) -> dict[int, content_placement.Placed]:
        assert (c, org_id, list(ns_ids)) == ("shard5", 7, [11])
        return {11: content_placement.Placed(7, 11, 2, state, 0, "acme", "team")}

    monkeypatch.setattr(content_holds, "_rule", rule)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(shard_store, "apply_rule", apply_rule)
    monkeypatch.setattr(content_holds, "mark_recount", mark_recount)
    monkeypatch.setattr(content_moves, "draining", draining)
    monkeypatch.setattr(content_placement, "rows", rows)
    holds = content_holds.Holds("team", (1,), NO_HOLDS)
    first, _ = bucket_range(0, TEAM.writer_buckets)
    second, _ = bucket_range(1, TEAM.writer_buckets)
    # The directory row places bucket 0 alone on shard 1.
    on_target = [("rule", "shard1", first), ("recount", "shard1")]
    if state == "active":
        with pytest.raises(BackendUnavailableError, match="shard 5 refused"):
            await content_holds.apply_rule(TEAM, holds)
        assert calls == on_target
        return
    written = await content_holds.apply_rule(TEAM, holds)
    if state == "dropping":
        assert written == 1 and calls == on_target
        return
    assert written == 3
    assert calls == [
        *on_target,
        ("rule", "shard5", first),
        ("rule", "shard5", second),
        ("recount", "shard5"),
    ]
    # A split's source copy takes the rule on the buckets it moved alone.
    calls.clear()
    moved[:] = [ShardRange(1, 1, 5)]
    assert await content_holds.apply_rule(TEAM, holds) == 2
    assert calls == [*on_target, ("rule", "shard5", second), ("recount", "shard5")]


# -- more targets than one field carries ---------------------------------------------------


def _joined(params: dict[str, Any], name: str) -> list[Any]:
    """The rows `ch_params.bound_rows` bound as `name0`, `name1`, ..., in order."""
    found, n = [], 0
    while f"{name}{n}" in params:
        found += params[f"{name}{n}"]
        n += 1
    return found


# Once in each bound table's SELECT, whatever the number of fields its list takes.
_ONE_TABLE = "tupleElement(p, 1)"


async def test_two_thousand_document_targets_bind_in_fields_that_each_fit() -> None:
    """Four holds of 500 documents each, beside 2,000 source targets and as many live and
    kept keys: every list each statement binds fits one field. The rule binds each list
    whole as one table and the source key read every source target and no document
    target; a read by document keys binds its own part of the document targets, and every
    part together holds them all."""
    docs = tuple((n.to_bytes(16, "big"), 1 + n % 4) for n in range(2_000))
    tags = tuple((source_tag(f"shared-drive-of-the-matter-{n:04d}"), 5) for n in range(2_000))
    holds = ShardHolds(tags=tags, docs=docs)
    live = [(uuid.UUID(int=n), 1) for n in range(2_000)]
    kept = [(uuid.UUID(int=n), 1, 5) for n in range(2_000)]
    assert not any(map(ch_params.fits, (docs, tags, live, kept)))
    sent: list[tuple[str, dict[str, Any]]] = []

    class Shard:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append((sql, params))
            return []

        async def execute(self, sql: str, params: dict[str, Any], **_options: Any) -> int:
            sent.append((sql, params))
            return 0

    def fit(statements: list[tuple[str, dict[str, Any]]]) -> bool:
        lists = [v for _, params in statements for v in params.values() if isinstance(v, list)]
        bound = all(f"{{{name}:" in sql for sql, params in statements for name in params)
        return bound and all(map(ch_params.fits, lists))

    c: Any = Shard()
    assert await shard_store.source_keys(c, 7, 11, holds, 0, 1) == []
    [(sql, params)] = sent
    assert fit(sent) and sql.count(_ONE_TABLE) == 2
    assert _joined(params, "held_names") == list(tags) and _joined(params, "held_docs") == []

    sent.clear()
    assert await shard_store.lacking(c, 7, 11, holds) == []
    assert len(sent) > 1 and fit(sent)
    assert [p for _, params in sent for p in _joined(params, "held_docs")] == list(docs)
    assert all(_joined(params, "held_names") == [] for _, params in sent)

    sent.clear()
    assert await shard_store.named(c, 7, 11, holds, [k for k, _ in docs]) == {}
    assert len(sent) > 1 and fit(sent)
    assert [p for _, params in sent for p in _joined(params, "held_docs")] == list(docs)
    assert all(_joined(params, "held_names") == list(tags) for _, params in sent)

    sent.clear()
    sql, params = rule_statement("1", 7, 11, holds, live, kept)
    await shard_store.apply_rule(c, sql, {**params, **bucket_params(0, 1)})
    assert fit(sent) and "{live1:" in sql and "{kept1:" in sql
    assert sql.count(_ONE_TABLE) == 4
    assert _joined(params, "live") == live and _joined(params, "kept") == kept
    assert _joined(params, "held_docs") == list(docs)


# -- a bucket of many documents under many targets -----------------------------------------

# A writer bucket's documents, about one block of rows: a statement that compares each head
# with a constant target list holds a copy of the list for every row.
_DOCS = 65_536
# The cap each statement runs under, on four threads.
_CAPPED = {"max_memory_usage": 1 << 30, "max_threads": 4}
_KEY = uuid.UUID(int=0xABC)
_REPO = "0123456789"


class _Capped(clickhouse_local.KeptCH):
    """A shard whose database is kept under its path, every statement under `_CAPPED`."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        return await super().query_all(sql, params, settings=_CAPPED)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> int:
        clickhouse_local.run([sql], "SELECT 1", params, path=self.path, settings=_CAPPED)
        return 0


def _shard_table(table: str) -> str:
    return content_schema.tables()[table].render().split("\nSETTINGS ")[0]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_thousands_of_targets_over_a_bucket_of_65536_documents_fit_a_memory_cap(
    tmp_path: Path,
) -> None:
    """2,000 document targets in four holds, 2,000 source targets and a repository target
    over one bucket of 65,536 live documents, all sealed by one source: the even ones under
    its live key 2, the odd ones under its deleted key 1, which the source and repository
    holds keep. Every statement runs under a 1 GiB cap and finds what the targets name; the
    rule ends each odd document no hold keeps, a document target's version without its
    `held_keys` row included."""
    drives = [source_tag(f"shared-drive-of-the-matter-{n:04d}") for n in range(2_000)]
    docs = tuple(((5 + 16 * i).to_bytes(16, "big"), 1 + i % 4) for i in range(2_000))
    holds = ShardHolds(
        tags=tuple((t, 5) for t in drives), docs=docs, repos=((address_prefix(_REPO), 6),)
    )
    c = _Capped(tmp_path, _shard_table("heads"), _shard_table("held_keys"))
    # Every 8th document from 1 carries a held source's tag, every 8th from 3 is in the
    # held repository, and the even document targets have their `held_keys` row.
    c.create(
        "INSERT INTO heads (org_id, ns_id, doc_key, content_version, head_version, state, "
        "source_uri, source_id, tags, wrapped_key, key_no) "
        "SELECT 7, 11, unhex(leftPad(hex(number), 32, '0')), 1, 1, 'live', "
        f"if(number % 8 = 3, concat('{address_prefix(_REPO)}', toString(number)), "
        f"concat('doc://d/', toString(number))), toUUID('{_KEY}'), "
        "if(number % 8 = 1, [concat('source:shared-drive-of-the-matter-', "
        "leftPad(toString(intDiv(number, 8) % 2000), 4, '0'))], []), 'w', "
        f"if(number % 2 = 0, 2, 1) FROM numbers({_DOCS})",
        "INSERT INTO held_keys (org_id, ns_id, doc_key, content_version, hold_no, wrapped_key) "
        "SELECT 7, 11, unhex(leftPad(hex(5 + 32 * number), 32, '0')), 1, "
        "1 + (2 * number) % 4, 'h' FROM numbers(1000)",
    )

    def named_by(n: int) -> tuple[int, ...]:
        """The holds that name document `n`: the source hold, the repository hold, or the
        hold of document target `i`."""
        if n % 8 == 1:
            return (5,)
        if n % 8 == 3:
            return (6,)
        i, rest = divmod(n - 5, 16)
        return (1 + i % 4,) if rest == 0 and 0 <= i < 2_000 else ()

    found = await shard_store.source_keys(c, 7, 11, holds, 0, 1)
    assert sorted(found) == [(str(_KEY), 1, 5), (str(_KEY), 1, 6)]
    keys = [n.to_bytes(16, "big") for n in range(4_000)]
    named = await shard_store.named(c, 7, 11, holds, keys)
    assert named == {k: named_by(n) for n, k in enumerate(keys) if named_by(n)}
    lacking = await shard_store.lacking(c, 7, 11, holds)
    assert sorted((x.doc_key, x.hold_no) for x in lacking) == sorted(docs[1::2])

    live = [(_KEY, 2), *((uuid.UUID(int=n), 1) for n in range(1, 2_000))]
    kept = [(_KEY, 1, 5), (_KEY, 1, 6), *((uuid.UUID(int=n), 1, 5) for n in range(1, 1_999))]
    sql, params = rule_statement("1", 7, 11, holds, live, kept)
    await shard_store.apply_rule(c, sql, {**params, **bucket_params(0, 1)})
    erased = await c.query_all("SELECT hex(doc_key) AS k FROM heads WHERE state = 'erased'")
    rowless = {int.from_bytes(k, "big") for k, _ in docs[1::2]}
    unheld = {n for n in range(1, _DOCS, 2) if not named_by(n) or n in rowless}
    assert {int(r["k"], 16) for r in erased} == unheld


# -- a user erasure's waits ----------------------------------------------------------------


class _Shard:
    """A content shard client that answers the done waits' reads from `keys`."""

    def __init__(self, keys: list[tuple[Any, ...]]) -> None:
        self.keys = keys
        self.deleted: list[list[tuple[Any, ...]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert params["before"] == NOW
        rows = [k for k in self.keys if k > params["after"]][: params["limit"]]
        names = ("org_id", "ns_id", "hold", "erasure")
        return [{**dict(zip(names, k, strict=False)), "doc_key_hex": k[4].hex()} for k in rows]

    async def execute(self, sql: str, params: dict[str, Any]) -> None:
        assert sql.startswith("/* content:hold_waits_done */ DELETE FROM hold_waits")
        assert "ins_time < {before:DateTime64(3)}" in sql and params["before"] == NOW
        self.deleted.append(list(params["keys"]))


NOW = datetime(2026, 6, 1, tzinfo=UTC)


async def test_a_finished_wait_leaves_by_key_a_page_at_a_time() -> None:
    erasure = uuid.UUID(int=5)
    keys = [(7, 11, 1, erasure, bytes([n]) * 16) for n in range(5)]
    c = _Shard(keys)
    assert await shard_store.forget_done(c, NOW, 2) == 5  # type: ignore[arg-type]
    assert c.deleted == [keys[0:2], keys[2:4], keys[4:5]]


# A shard orders a UUID by its second half first: the first id sorts before the second
# there, and after it in Python.
_EARLY = uuid.UUID("ffffffff-ffff-ffff-0000-000000000000")
_LATE = uuid.UUID("00000000-0000-0000-ffff-ffffffffffff")


def _wait_values(ns_id: int, key: tuple[int, uuid.UUID, bytes], done: int) -> str:
    hold, erasure, doc_key = key
    return (
        f"(7, {ns_id}, {hold}, '{erasure}', unhex('{doc_key.hex()}'), {done}, 'acme', 'ann', "
        f"toDateTime64({1 + done}, 3))"
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_waits_reads_draw_a_wait_of_each_namespace_and_stop_at_a_key(
    tmp_path: Path,
) -> None:
    """On a shard's `hold_waits` table: the namespaces read counts each namespace's waiting
    rows and names one of them, another under another salt, a done row outranking its wait;
    the page read past one key and up to another splits a namespace's waits in the shard's
    key order, which is not Python's for the erasure ids."""
    c = clickhouse_local.KeptCH(tmp_path, _shard_table("hold_waits"))
    keys = [(h, e, bytes([n]) * 16) for h in (1, 2) for e in (_EARLY, _LATE) for n in (1, 2, 3)]
    held = [k for k in keys if k[0] == 2]
    # The team's twelve rows wait; the lab's six of hold 1 are done.
    rows = [_wait_values(ns_id, k, 0) for ns_id in (11, 21) for k in keys]
    rows += [_wait_values(21, k, 1) for k in keys if k not in held]
    c.create(
        "INSERT INTO hold_waits (org_id, ns_id, hold, erasure, doc_key, done, org, user_id, "
        "ins_time) VALUES " + ", ".join(rows)
    )

    drawn = set()
    for salt in range(4):
        team, lab = await shard_store.waiting_namespaces(c, salt)
        assert (team.org_id, team.ns_id, team.org, team.count) == (7, 11, "acme", 12)
        assert (lab.org_id, lab.ns_id, lab.org, lab.count) == (7, 21, "acme", 6)
        assert team.drawn in keys and lab.drawn in held
        drawn.add(team.drawn)
    assert len(drawn) > 1

    async def read(after: Any, upto: Any, limit: int = 100) -> list[tuple[int, uuid.UUID, bytes]]:
        waits = await shard_store.waiting(c, 7, 11, limit, after=after, upto=upto)
        assert {w.user_id for w in waits} <= {"ann"}
        return [(w.hold, w.erasure, w.doc_key) for w in waits]

    start, end = shard_store.WAIT_START, shard_store.WAIT_END
    assert await read(start, end) == keys and sorted(keys) != keys
    assert await read(keys[4], end) == keys[5:] and await read(start, keys[4]) == keys[:5]
    assert await read(keys[4], end, 3) == keys[5:8]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_waits_of_a_speaker_erasure_are_read_by_document_and_by_erasure(
    tmp_path: Path,
) -> None:
    """On a shard's `hold_waits` table: the documents of one erasure whose newest row still
    waits, whatever its scope, a done row outranking its wait, and the erasures with such a
    row in the namespaces asked, a scope set apart left out."""
    c = clickhouse_local.KeptCH(tmp_path, _shard_table("hold_waits"))
    a, b, d = (bytes([n]) * 16 for n in (1, 2, 3))
    rows = [
        (11, _EARLY, a, 0, "speaker", 1),
        (11, _EARLY, b, 0, "speaker", 1),
        (11, _EARLY, b, 1, "speaker", 2),
        # Another step of the erasure wrote over this one's wait.
        (11, _EARLY, d, 0, "speaker", 0),
        (11, _EARLY, d, 0, "speaker_added", 1),
        (11, _LATE, a, 0, "speaker_derived", 1),
        (21, _LATE, b, 0, "speaker", 1),
    ]
    c.create(
        "INSERT INTO hold_waits (org_id, ns_id, hold, erasure, doc_key, done, org, user_id, "
        "scope_type, ins_time) VALUES "
        + ", ".join(
            f"(7, {ns_id}, 1, '{e}', unhex('{k.hex()}'), {done}, 'acme', '-', '{scope}', "
            f"toDateTime64({at}, 3))"
            for ns_id, e, k, done, scope, at in rows
        )
    )
    assert await shard_store.waited(c, 7, 11, _EARLY, [a, b, d]) == {a, d}
    assert await shard_store.waited(c, 7, 11, _LATE, [a, b]) == {a}
    assert await shard_store.waited(c, 7, 21, _EARLY, [a, b, d]) == set()
    apart = ("speaker_derived", "speaker_derived_scrub")
    both = [_EARLY, _LATE]
    assert await shard_store.erasures_waiting(c, 7, [11], both, apart=apart) == {_EARLY}
    assert await shard_store.erasures_waiting(c, 7, [11, 21], both, apart=apart) == set(both)
    assert await shard_store.erasures_waiting(c, 7, [11], both, apart=()) == set(both)
    assert await shard_store.erasures_waiting(c, 7, [], both, apart=apart) == set()


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_decision_keys_a_wait_keeps_are_read_by_hold_and_document(
    tmp_path: Path,
) -> None:
    """On a shard's `hold_waits` table: each row of one erasure with decision keys, done or
    waiting, of any scope, its newest row's keys."""
    c = clickhouse_local.KeptCH(tmp_path, _shard_table("hold_waits"))
    a, b, d = (bytes([n]) * 16 for n in (1, 2, 3))
    rows = [
        (1, _EARLY, a, 0, "speaker", "['k1']", 1),
        (1, _EARLY, a, 0, "speaker_added", "['k1', 'k2']", 2),
        (2, _EARLY, a, 1, "speaker", "['k3']", 1),
        (1, _EARLY, b, 0, "speaker", "[]", 1),
        (1, _LATE, d, 0, "speaker", "['k4']", 1),
    ]
    c.create(
        "INSERT INTO hold_waits (org_id, ns_id, hold, erasure, doc_key, done, org, user_id, "
        "scope_type, decision_keys, ins_time) VALUES "
        + ", ".join(
            f"(7, 11, {hold}, '{e}', unhex('{k.hex()}'), {done}, 'acme', '-', '{scope}', "
            f"{keys}, toDateTime64({at}, 3))"
            for hold, e, k, done, scope, keys, at in rows
        )
    )
    assert await shard_store.decision_keys(c, 7, 11, _EARLY, [a, b, d]) == {
        (1, a): ("k1", "k2"),
        (2, a): ("k3",),
    }
    assert await shard_store.decision_keys(c, 7, 11, _LATE, [a, d]) == {(1, d): ("k4",)}
    assert await shard_store.decision_keys(c, 7, 21, _EARLY, [a]) == {}


async def test_an_erasure_waits_while_a_content_shard_keeps_one_of_its_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an erasure whose documents wait on a content shard reads as finished, so
    its removal requests resolve before the release runs; ClickHouse alone reads no shard,
    and a namespace being dropped keeps nothing waiting."""
    shards: list[tuple[int, list[int], list[uuid.UUID], tuple[str, ...]]] = []
    dropping = Entry("acme", "old", 7, 13, (ShardRange(0, 0, 1),), "dropping", 1, 1)
    erasure = "3f1c2f0e-7b0a-4c59-9d0e-2a4c8f1e5b77"

    async def hold_counts(org: str, ids: Any, **_: Any) -> list[dict[str, Any]]:
        return [{"erasure_id": "e1", "state": "waiting"}, {"erasure_id": "e3", "state": "done"}]

    async def org_entries(org: str, names: Any = None) -> list[Entry]:
        return [TEAM, MIRROR, dropping]

    async def writer_client(shard_id: int) -> str:
        return f"shard{shard_id}"

    async def on_shard(
        c: str, org_id: int, ns_ids: Any, erasures: Any, *, apart: Any
    ) -> set[uuid.UUID]:
        shards.append((org_id, sorted(ns_ids), list(erasures), tuple(apart)))
        return {uuid.UUID(erasure)}

    monkeypatch.setattr(wait_store, "hold_counts", hold_counts)
    monkeypatch.setattr(content_directory, "org_entries", org_entries)
    monkeypatch.setattr(content_directory, "writer_client", writer_client)
    monkeypatch.setattr(shard_store, "erasures_waiting", on_shard)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert await hold_waits.erasures_waiting("acme", ["e1", erasure, "e3"]) == {"e1"}
    assert shards == []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert await hold_waits.erasures_waiting("acme", ["e1", erasure]) == {"e1", erasure}
    [(org_id, ns_ids, erasures, apart)] = shards
    assert (org_id, ns_ids, erasures) == (7, [11, 12], [uuid.UUID(erasure)])
    assert apart == ("speaker_derived", "speaker_derived_scrub")


# -- a version a document hold keeps -------------------------------------------------------


async def test_held_document_keys_are_read_in_parts_that_each_fit_one_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The drain asks for a whole batch of versions at once, more than one field carries:
    each part fits, and every part's rows are opened."""
    hold, document = cs.HoldKey(bytes(32)), cs.new_document_key()
    wrapped = base64.b64encode(cs.wrap(cs.hold_wrap_key(hold), document)).decode()
    versions = [(n.to_bytes(16, "big"), 1) for n in range(2_000)]
    sent: list[list[tuple[bytes, int]]] = []

    class Shard:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            assert sql == HELD_KEYS_ANY and (params["org_id"], params["ns_id"]) == (7, 11)
            sent.append(params["versions"])
            doc_key, version = params["versions"][0]
            row = {"doc_key_hex": doc_key.hex(), "content_version": version, "hold_no": 3}
            return [{**row, "wrapped_key_base64": wrapped}]

    async def owners(org: str, namespaces: Any) -> dict[str, str]:
        return {}

    @contextlib.asynccontextmanager
    async def connection() -> AsyncIterator[str]:
        yield "conn"

    async def unwrapped(_conn: Any, org: str, namespace: str, hold_nos: Any) -> Any:
        assert (org, namespace, set(hold_nos)) == ("acme", "team", {3})
        return {3: hold}

    monkeypatch.setattr(shard_store, "hold_owners", owners)
    monkeypatch.setattr(pg, "connection", connection)
    monkeypatch.setattr(hold_keys, "unwrapped", unwrapped)
    opened = await shard_store.held_document_keys(TEAM, Shard(), versions)  # type: ignore[arg-type]
    assert len(sent) > 1 and [v for part in sent for v in part] == versions
    assert all(ch_params.fits(part) for part in sent)
    assert opened == {part[0]: document for part in sent}
    parts = len(sent)
    # No versions, no statement.
    assert await shard_store.held_document_keys(TEAM, Shard(), []) == {}  # type: ignore[arg-type]
    assert len(sent) == parts


async def test_held_document_keys_binds_a_version_named_twice_once() -> None:
    """A version the list names twice is bound once, as `held_keys` binds its versions."""
    once, repeated = (bytes(16), 2), (bytes([1]) * 16, 1)
    sent: list[list[tuple[bytes, int]]] = []

    class Shard:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            sent.append(params["versions"])
            return []

    asked = [repeated, once, repeated]
    found = await shard_store.held_document_keys(TEAM, Shard(), asked)  # type: ignore[arg-type]
    assert found == {} and sent == [[once, repeated]]
