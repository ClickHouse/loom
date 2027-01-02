"""namespace.rollback of a key an `anonymize` expiry wrote a version of after the instant:
the key's version then is the version the expiry wrote, the shell, or the newest version
carried from it, as a read as of the instant answers. A rollback writes that version over a
value written since, leaves a key whose head it still is, and removes a key created after
the instant as it removes any other, a key that was a delete at the instant among them. On
the tables, with the statement the plan reads and the row the apply builds; the apply
leaves a key whose shell was written after the plan read it.

A key is held under two names, the namespace and its derived shadow. A live version then
under one name that carries no marker is not put back where an expiry wrote a version of
the key at or above it under the key's other name: the key is planned as a key created
since is, its head removed, or counted with the keys gone already where that head is a
delete, and the apply leaves a key whose other name's shell was written after the plan
read it. A shell a rollback put back is a copy of the version the expiry wrote and covers
nothing above that version, and a delete that carries the marker covers nothing. A dry run
of a caller who reads the namespace itself whole holds its store figures back, as its
change read of the namespace reads the shadow's versions that carry the marker."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.memory.store as store
from server.core import label_scope, request_work
from server.core.past_time import record_bound_ns
from server.memory.app import expiry
from server.memory.app import namespace_rollback as memory_rollback
from server.memory.domain import rollback as svc
from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
    ANONYMIZED_VALUE,
)
from tests.unit._rollback_world import (
    HIDES,
    MINE,
    NS,
    READS_MINE,
    SHADOW,
    THEIRS,
    ApplyWorld,
    World,
    answer,
    memory_row,
    rollback,
    stored,
)
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

KEY = "a/expired"
# The rollback's instant, as a version bound.
AT = 200
_EXPIRED_AT = datetime(2026, 1, 20)
_APPLIED_AT = datetime(2026, 2, 1)
# When a redaction, or a second sweep, stamped a version after the rollback wrote.
_STAMPED_SINCE = datetime(2026, 2, 5)

# The reason a write gave its timer, and the `redaction_reason` the expiry then stamps.
_REASONS = pytest.mark.parametrize(
    "reason,stamped",
    [("", ANONYMIZED_REASON), ("policy", f"{ANONYMIZED_REASON}|policy")],
    ids=["the-bare-marker", "the-marker-and-a-reason"],
)
# Whether the key's version at the instant carries the timer, or a later version set it.
_TIMERS = pytest.mark.parametrize(
    "timed_then", [True, False], ids=["timer-at-the-instant", "timer-set-since"]
)


def _timed(row: Any, reason: str = "") -> Any:
    """`row` with an `anonymize` timer that has passed."""
    return row.model_copy(
        update={
            "expires_at": datetime(2026, 1, 10),
            "on_expire": "anonymize",
            "expire_reason": reason,
        }
    )


def _since(namespace: str = NS, key: str = KEY, label: Any = None) -> Any:
    """A value written over the key after its expiry, with a hash of its own."""
    row = memory_row(namespace, key, 400, "since", label)
    return row.model_copy(update={"content_sha256": "since"})


def _shell(source: Any, version: int, now: datetime = _EXPIRED_AT) -> dict[str, Any]:
    """The version an `anonymize` expiry writes over `source` at `now`, as the sweep
    builds it: stamped `now`, with the edit time of `source`."""
    over = expiry.plan(source, now=now, cfg=expiry.ExpiryConfig())
    return stored(source, **store.build_memory_version_row(source, version=version, **over))


def _texts(timed_then: bool, reason: str, namespace: str = NS, label: Any = None) -> list[Any]:
    """The key's versions before its expiry, oldest first: the version at the instant, and
    without `timed_then` a later one that set the timer."""
    then = memory_row(namespace, KEY, 100, "then", label)
    if timed_then:
        return [_timed(then, reason)]
    return [then, _timed(memory_row(namespace, KEY, 250, "timed", label), reason)]


async def _seed(ch: KeptCH, versions: list[dict[str, Any]]) -> None:
    """`versions` of one key, oldest first, in the history, the last as the key's head."""
    await ch.insert("loom.memory_versions", versions)
    await ch.insert("loom.memory", versions[-1:])


async def _planned(ch: KeptCH, namespace: str = NS, **kw: Any) -> list[tuple[Any, ...]]:
    """The change read at the instant: (key, head version, version then, its delete)."""
    rows = await store.rollback_change_rows("o", namespace, AT, ch=ch, **kw)
    return [
        (r["memory_key"], int(r["version_now"]), int(r["version_at"]), int(r["tombstoned_then"]))
        for r in rows
    ]


async def _written(ch: KeptCH, version_to: int, head: Any) -> tuple[Any, Any]:
    """The version `version_to` of the key as the apply reads it, and the row it writes of
    it over `head`, once stored as the key's head."""
    (was,) = await store.fetch_version_rows("o", NS, [(KEY, version_to)], ch=ch)
    row = memory_rollback._reinstate_row(was, head, _APPLIED_AT)
    await _seed(ch, [stored(was, **row)])
    (now,) = await store.fetch_version_rows("o", NS, [(KEY, row["version"])], ch=ch)
    return was, now


@needs_clickhouse
@_REASONS
@_TIMERS
async def test_a_key_whose_head_is_the_shell_is_left(
    tmp_path: Path, reason: str, stamped: str, timed_then: bool
) -> None:
    """On the tables: a key whose expiry fell after the instant, its head the shell the
    expiry wrote. Fails when the change read holds the key: its version then is its head."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    texts = _texts(timed_then, reason)
    shell = _shell(texts[-1], 300)
    assert shell["redaction_reason"] == stamped
    await _seed(ch, [*map(stored, texts), shell])
    assert await _planned(ch) == []


@needs_clickhouse
@_REASONS
@_TIMERS
async def test_a_value_written_over_the_shell_is_rolled_back_to_the_shell(
    tmp_path: Path, reason: str, stamped: str, timed_then: bool
) -> None:
    """On the tables: a key whose expiry fell after the instant, and a value written over
    the shell since. Fails when the change read does not name the shell's version as the
    key's version then, when the row `_reinstate_row` builds of it is not the shell above
    the head, with the expiry's placeholder, its hash, its reason and its redaction time
    and no timer, or when the change read still finds the key once that row is its head,
    so a rollback sent again plans it every time."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    texts = _texts(timed_then, reason)
    head = _since()
    await _seed(ch, [*map(stored, texts), _shell(texts[-1], 300), stored(head)])
    rows = await store.rollback_change_rows("o", NS, AT, ch=ch)
    assert svc.plan_rollback(rows).reinstate == [
        svc.RollbackAction("a", "-", "-", KEY, "reinstate", 400, 300)
    ]

    was, now = await _written(ch, 300, head)
    assert now.version > head.version
    assert (now.value, now.content_sha256) == (ANONYMIZED_VALUE, ANONYMIZED_SHA)
    assert (now.redaction_reason, now.redacted_at) == (stamped, _EXPIRED_AT)
    assert (now.expires_at, now.on_expire) == (None, "")
    # Every column of the shell but its stamps.
    stamps = {"version", "updated_at"}
    assert now.model_dump(exclude=stamps) == was.model_dump(exclude=stamps)
    assert await _planned(ch) == []


# The epoch second of an instant inside a ten-day window on the rows' first write.
_IN_WINDOW = int(datetime(2026, 1, 5, tzinfo=UTC).timestamp())


@needs_clickhouse
@pytest.mark.parametrize(
    "window",
    [{}, {"retention_days": 10, "now_s": _IN_WINDOW}],
    ids=["no-window", "inside-a-window"],
)
async def test_a_key_goes_back_by_the_versions_its_own_name_stores(
    tmp_path: Path, window: dict[str, int]
) -> None:
    """On the tables: a value written over the shell since, beside newer shells of the same
    key stored under the namespace's derived shadow and under another organization. Fails
    when the change read of the namespace takes a version of either for the key's version
    then: a name is planned by the versions it stores, of its own organization, with a
    retention window in force or without one."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    (then,) = _texts(True, "")
    await _seed(ch, [stored(then), _shell(then, 300), stored(_since())])
    (shadowed,) = _texts(True, "", SHADOW, MINE)
    elsewhere = then.model_copy(update={"org": "p"})
    await ch.insert("loom.memory_versions", [_shell(shadowed, 350), _shell(elsewhere, 360)])
    assert await _planned(ch, **window) == [(KEY, 400, 300, 0)]


@needs_clickhouse
async def test_a_delete_of_the_shell_is_the_version_then(tmp_path: Path) -> None:
    """On the tables: the shell of an expiry after the instant, deleted since, and a value
    written over the delete. The delete carries the shell's reason, so it is the newest
    version the expiry's marker stands on. Fails when the change read does not name it as
    the key's version then, a delete, when the row written of it is not that delete of the
    shell, or when a rollback sent again plans the key."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    (then,) = _texts(True, "")
    await _seed(ch, [stored(then), _shell(then, 300)])
    (shell,) = await store.fetch_version_rows("o", NS, [(KEY, 300)], ch=ch)
    deleted = stored(shell, version=350, tombstoned_at=datetime(2026, 1, 25))
    head = _since()
    await _seed(ch, [deleted, stored(head)])
    assert await _planned(ch) == [(KEY, 400, 350, 1)]

    _, now = await _written(ch, 350, head)
    assert (now.tombstoned_at, now.value) == (datetime(2026, 1, 25), ANONYMIZED_VALUE)
    assert (now.content_sha256, now.redaction_reason) == (ANONYMIZED_SHA, ANONYMIZED_REASON)
    assert await _planned(ch) == []


@needs_clickhouse
@pytest.mark.parametrize("written_since", [False, True], ids=["the-shell", "a-value-since"])
async def test_a_key_created_after_the_instant_has_no_version_then(
    tmp_path: Path, written_since: bool
) -> None:
    """On the tables: a key first written after the instant, whose expiry wrote its shell
    since, the head or under a value written over it. Fails when the change read gives the
    key a version then: the plan removes its head, as it removes any key created since."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    born = _timed(memory_row(NS, KEY, 250, "born"))
    versions = [stored(born), _shell(born, 300)]
    if written_since:
        versions.append(stored(_since()))
    await _seed(ch, versions)
    head = 400 if written_since else 300
    rows = await store.rollback_change_rows("o", NS, AT, ch=ch)
    plan = svc.plan_rollback(rows)
    assert (plan.reinstate, plan.remove) == (
        [],
        [svc.RollbackAction("a", "-", "-", KEY, "remove", head, 0)],
    )


@needs_clickhouse
@pytest.mark.parametrize("rewritten", [False, True], ids=["the-shell", "a-value-over-it"])
async def test_an_expiry_at_or_before_the_instant_leaves_the_version_then_as_stored(
    tmp_path: Path, rewritten: bool
) -> None:
    """On the tables: a key whose expiry fell before the instant, the shell its version
    then, or a value written over the shell before the instant, and a value written since.
    Fails when the change read names another version than the key's newest at or before
    the instant: the marker stands at or below it."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    first = _timed(memory_row(NS, KEY, 50, "first"))
    versions = [stored(first), _shell(first, 100)]
    if rewritten:
        versions.append(stored(memory_row(NS, KEY, 150, "over the shell")))
    head = _since()
    await _seed(ch, [*versions, stored(head)])
    then = 150 if rewritten else 100
    assert await _planned(ch) == [(KEY, 400, then, 0)]

    _, now = await _written(ch, then, head)
    assert now.value == ("over the shell" if rewritten else ANONYMIZED_VALUE)
    assert await _planned(ch) == []


@needs_clickhouse
@pytest.mark.parametrize(
    "deleted", [True, False], ids=["a-delete-of-the-shell", "a-copy-of-the-shell"]
)
async def test_a_version_that_kept_the_marker_above_the_instant_is_the_version_then(
    tmp_path: Path, deleted: bool
) -> None:
    """On the tables: a key whose expiry fell before the instant, a version of the shell
    written after the instant that kept its reason, a delete of it or a live copy, and a
    value written over that. The key's version then is its newest version that carries
    the marker, the one above the instant. Fails when the change read names the shell at
    the instant, when the row written of that later version is not it, a delete as a
    delete, or when a rollback sent again plans the key."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    first = _timed(memory_row(NS, KEY, 50, "first"))
    await _seed(ch, [stored(first), _shell(first, 100)])
    (shell,) = await store.fetch_version_rows("o", NS, [(KEY, 100)], ch=ch)
    gone = datetime(2026, 1, 25) if deleted else None
    head = _since()
    await _seed(ch, [stored(shell, version=350, tombstoned_at=gone), stored(head)])
    assert await _planned(ch) == [(KEY, 400, 350, int(deleted))]

    _, now = await _written(ch, 350, head)
    assert (now.tombstoned_at, now.value) == (gone, ANONYMIZED_VALUE)
    assert (now.content_sha256, now.redaction_reason) == (ANONYMIZED_SHA, ANONYMIZED_REASON)
    assert await _planned(ch) == []


@needs_clickhouse
@pytest.mark.parametrize(
    "expired,written_since",
    [(True, False), (True, True), (False, False)],
    ids=["the-shell", "a-value-over-it", "no-expiry-since"],
)
async def test_a_key_that_was_a_delete_at_the_instant_has_no_version_then_in_a_later_life(
    tmp_path: Path, expired: bool, written_since: bool
) -> None:
    """On the tables: a key deleted before the instant and written again since. Where an
    expiry wrote the shell of that later life, the head or under a value written over it,
    the key has no version then, so the plan removes its head as it removes a key created
    since. Where no expiry did, its version then is the delete, as stored. Fails when the
    change read names a version of the later life as the version then of a key that was a
    delete at the instant, or when the delete is no longer the version then of a key no
    expiry wrote since."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    first = memory_row(NS, KEY, 50, "first")
    versions = [stored(first), stored(first, version=100, tombstoned_at=datetime(2026, 1, 5))]
    born = memory_row(NS, KEY, 250, "born")
    if expired:
        versions += [stored(_timed(born)), _shell(_timed(born), 300)]
    else:
        versions.append(stored(born))
    if written_since:
        versions.append(stored(_since()))
    await _seed(ch, versions)
    head = int(versions[-1]["version"])
    plan = svc.plan_rollback(await store.rollback_change_rows("o", NS, AT, ch=ch))
    if expired:
        moves = ([], [svc.RollbackAction("a", "-", "-", KEY, "remove", head, 0)])
    else:
        moves = ([svc.RollbackAction("a", "-", "-", KEY, "reinstate", head, 100)], [])
    assert (plan.reinstate, plan.remove) == moves


@needs_clickhouse
async def test_the_caller_reads_a_key_by_the_label_of_the_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the tables, in the derived shadow, three keys whose expiry fell after the instant
    and that a value was written over since: one kept for the caller throughout; one kept
    for another person at the instant, for the caller when it expired, and for the other
    person now; and one the reverse. A key's version then is its newest version that
    carries the marker, whoever it is kept for: every version stored at one key is one
    history to the plan, as the newest at or before the instant is the version then
    whoever reads it. The rollback writes the shell, so the caller is judged on the
    shell's label. Fails when the first is not the caller's to reinstate, when the second
    does not come into its reads under the shell's label, or when the third does not go
    out of them."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))

    async def key(name: str, then: Any, expired: Any, now: Any) -> None:
        first = memory_row(SHADOW, name, 100, "then", then)
        timed = _timed(memory_row(SHADOW, name, 250, "timed", expired))
        head = stored(_since(SHADOW, name, now))
        await _seed(ch, [stored(first), stored(timed), _shell(timed, 300), head])

    await key("b/mine", MINE, MINE, MINE)
    await key("c/back", THEIRS, MINE, THEIRS)
    await key("d/away", MINE, THEIRS, MINE)
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=READS_MINE))
    terms = await memory_rollback.label_terms("o", SHADOW)
    rows = await store.rollback_change_rows("o", SHADOW, AT, terms=terms, ch=ch)
    assert [
        (r["memory_key"], int(r["version_at"]), r["seen_now"], r["seen_at"], r["one_row"])
        for r in rows
    ] == [("b/mine", 300, 1, 1, 0), ("d/away", 300, 1, 0, 0), ("c/back", 300, 0, 1, 1)]
    plan = svc.plan_rollback(rows)
    assert [a.memory_key for a in plan.reinstate] == ["b/mine"]
    assert [a.memory_key for a in plan.remove] == ["d/away"]
    assert [(a.memory_key, a.version_to) for a in plan.seen] == [("c/back", 300)]
    labels = await store.rollback_incoming_labels(
        "o", SHADOW, AT, memory_keys=["b/mine", "c/back", "d/away"], terms=terms, ch=ch
    )
    assert [(r["memory_key"], r["label_set_id"], list(r["input_namespaces"])) for r in labels] == [
        ("c/back", MINE[0], list(MINE[1]))
    ]


async def test_a_rollback_answers_and_writes_the_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the handler, over the change read's model: a key of the namespace whose
    expiry fell after the instant, and a value written over the shell since. Fails when
    the answer does not name the shell's version as the one the key goes back to, when
    the head written is not the shell, or when a rollback sent again counts the key."""
    as_of = datetime.now(UTC) - timedelta(days=1)
    bound = record_bound_ns(as_of)
    world = World(monkeypatch, READS_MINE)
    world.clock = datetime.now(UTC)
    then = _timed(memory_row(NS, KEY, bound - 1_000, "then"))
    over = expiry.plan(then, now=_EXPIRED_AT, cfg=expiry.ExpiryConfig())
    world.history[NS, KEY] = [then, then.model_copy(update={"version": bound + 1_000, **over})]
    world.heads[NS, KEY] = memory_row(NS, KEY, bound + 2_000, "since")

    planned = await rollback(dry_run=True, as_of=as_of)
    assert (planned.reinstate, planned.remove) == (1, 0)
    assert planned.sample == [
        {
            "memory_key": KEY,
            "agent": "a",
            "action": "reinstate",
            "version_from": bound + 2_000,
            "version_to": bound + 1_000,
        }
    ]
    applied = await rollback(dry_run=False, as_of=as_of)
    assert (applied.reinstate, applied.remove) == (1, 0)
    head = world.heads[NS, KEY]
    assert head.version > bound + 2_000
    assert (json.loads(head.value), head.content_sha256) == (ANONYMIZED_VALUE, ANONYMIZED_SHA)
    assert (head.redaction_reason, head.redacted_at) == (ANONYMIZED_REASON, _EXPIRED_AT)
    again = await rollback(dry_run=False, as_of=as_of)
    assert (again.reinstate, again.remove, again.applied_at) == (0, 0, None)


async def test_a_shell_written_after_the_plan_read_its_key_is_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The apply of a name the caller reads whole, of two keys planned back to a version
    with text: an expiry wrote the first key's shell after the plan read the key. Fails
    when the version with text is written over the shell, when the other key is not
    written, or when the first is not counted as written since the plan: the rollback
    sent again finds the shell as the key's version then, and its head."""
    world = ApplyWorld(monkeypatch)
    plan = svc.RollbackPlan()
    for key in (KEY, "b/later"):
        world.versions[key, 100] = memory_row(NS, key, 100, "then")
        world.heads[key] = memory_row(NS, key, 250, "since")
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 250, 100))
    timed = _timed(world.heads[KEY])
    over = expiry.plan(timed, now=_EXPIRED_AT, cfg=expiry.ExpiryConfig())
    world.heads[KEY] = timed.model_copy(update={"version": 300, **over})

    applied = await world.apply(plan, apart=False, name=NS)
    assert [r["memory_key"] for r in world.inserted] == ["b/later"]
    assert (applied.reinstated, applied.reinstate_moved) == (1, 1)


# The name planned, and the key's other name, which holds the version an expiry wrote.
_NAMES = pytest.mark.parametrize(
    "name,other",
    [(NS, SHADOW), (SHADOW, NS)],
    ids=["the-namespace-planned", "the-shadow-planned"],
)
# The versions of the timed text and of the shell its expiry wrote under the other name:
# after the instant, or by it, each above the version then of the name planned.
_EXPIRIES = pytest.mark.parametrize(
    "expired", [(250, 300), (120, 150)], ids=["expired-since", "expired-by-the-instant"]
)
_DELETED_AT = datetime(2026, 1, 25)
_CFG = expiry.ExpiryConfig()


def _label(name: str) -> Any:
    """The label of a row stored under `name`: the caller's kept set in the shadow."""
    return MINE if name == SHADOW else None


async def _expire_under(
    ch: KeptCH, other: str, expired: tuple[int, int], key: str = KEY, **identity: str
) -> None:
    """Under `other`, a timed text of the key and the shell its `anonymize` expiry wrote,
    the key's head there, at the versions `expired`, under the identity columns given."""
    text = _timed(memory_row(other, key, expired[0], "timed", _label(other)))
    text = text.model_copy(update=identity)
    await _seed(ch, [stored(text), _shell(text, expired[1])])


async def _delete_shell(
    ch: KeptCH, other: str, shell: int, version: int, *, restamped: bool = False
) -> None:
    """Under `other`, a delete at `version` of the shell stored at `shell`, the key's head
    there, as a delete writes it and as the key's next write under its other name does: a
    copy of the shell, its marker with it, and its stamp, or with `restamped` a later
    stamp of its own, as a redaction that names the delete leaves it."""
    (was,) = await store.fetch_version_rows("o", other, [(KEY, shell)], ch=ch)
    gone = store.build_memory_version_row(
        was, version=version, tombstoned_at=_DELETED_AT, updated_at=_DELETED_AT
    )
    assert (gone["redaction_reason"], gone["redacted_at"]) == (
        was.redaction_reason,
        was.redacted_at,
    )
    assert was.redaction_reason != ""
    if restamped:
        gone["redacted_at"] = _APPLIED_AT
    await _seed(ch, [stored(was, **gone)])


async def _rolled_back(ch: KeptCH, name: str) -> svc.RollbackPlan:
    """The plan of `name` at the instant, its moves written as the apply builds them: each
    version put back with the row `_reinstate_row` makes of it over the key's head, and
    each head removed as a delete."""
    plan = svc.plan_rollback(await store.rollback_change_rows("o", name, AT, ch=ch))
    for a in plan.reinstate:
        (was,) = await store.fetch_version_rows("o", name, [(a.memory_key, a.version_to)], ch=ch)
        (head,) = await store.fetch_version_rows("o", name, [(a.memory_key, a.version_from)], ch=ch)
        await _seed(ch, [stored(was, **memory_rollback._reinstate_row(was, head, _APPLIED_AT))])
    for a in plan.remove:
        (head,) = await store.fetch_version_rows("o", name, [(a.memory_key, a.version_from)], ch=ch)
        gone = store.build_memory_version_row(
            head,
            version=store.version_over(head),
            tombstoned_at=_APPLIED_AT,
            updated_at=_APPLIED_AT,
        )
        await _seed(ch, [stored(head, **gone)])
    return plan


async def _head(ch: KeptCH, name: str, key: str = KEY) -> tuple[int, Any, Any]:
    """The key's head under `name`: its version, its value and when it was deleted."""
    found = await ch.query_one(
        "SELECT version FROM loom.memory FINAL"
        " WHERE org = 'o' AND namespace = {ns:String} AND memory_key = {key:String}",
        {"ns": name, "key": key},
    )
    (head,) = await store.fetch_version_rows("o", name, [(key, int(found["version"]))], ch=ch)
    return head.version, head.value, head.tombstoned_at


def _moves(plan: svc.RollbackPlan) -> tuple[list[tuple[str, int]], list[str]]:
    """The keys `plan` reinstates, each with the version it goes back to, and removes."""
    return (
        [(a.memory_key, a.version_to) for a in plan.reinstate],
        [a.memory_key for a in plan.remove],
    )


@needs_clickhouse
@_NAMES
@_EXPIRIES
@pytest.mark.parametrize("deleted", [True, False], ids=["a-delete", "a-value-since"])
async def test_a_version_an_expiry_under_the_other_name_covers_is_not_put_back(
    tmp_path: Path, name: str, other: str, expired: tuple[int, int], deleted: bool
) -> None:
    """On the tables: a key whose version then under the name planned is live, its head
    there a delete or a value written since, and under the key's other name the shell an
    `anonymize` expiry wrote above that version, after the instant or by it. Fails when
    the version then is put back, when the value written since stays the key's head once
    the plan is applied, when a head that is a delete is written again or not counted
    with the keys gone already, or when a rollback sent again plans a move."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    then = memory_row(name, KEY, 100, "then", _label(name))
    head = _since(name, label=_label(name))
    gone = _DELETED_AT if deleted else None
    await _seed(ch, [stored(then), stored(head, tombstoned_at=gone)])
    await _expire_under(ch, other, expired)

    plan = await _rolled_back(ch, name)
    assert _moves(plan) == ([], [] if deleted else [KEY])
    assert plan.skipped_already_gone == int(deleted)
    version, value, removed = await _head(ch, name)
    assert (value, removed) == ("since", gone if deleted else _APPLIED_AT)
    assert (version == 400) == deleted
    again = await _rolled_back(ch, name)
    assert (_moves(again), again.skipped_already_gone) == (([], []), 1)
    assert await _head(ch, name) == (version, "since", removed)


@needs_clickhouse
@_NAMES
async def test_a_covered_key_is_planned_as_a_key_created_since_is(
    tmp_path: Path, name: str, other: str
) -> None:
    """On the tables: three keys whose version then an expiry under their other name
    covers, one under a value written since, one under a head only a person may change
    and one under a delete, and a key whose version then none covers, written since. The
    change read marks the first and the deleted one, the deleted one after the keys a plan
    writes and with no place in the bound; the plan removes the first, puts the uncovered
    key back and counts the deleted one with the keys gone already, and the protected key
    stays counted as protected. Fails when a marked key is reinstated, when the first is
    not removed or takes no place in the bound, or when the protected key is marked."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    for key in (KEY, "b/plain", "c/pinned", "d/gone"):
        then = memory_row(name, key, 100, "then", _label(name))
        head = _since(name, key, _label(name))
        if key == "c/pinned":
            head = head.model_copy(update={"pinned": True, "pinned_by": "human:p"})
        gone = _DELETED_AT if key == "d/gone" else None
        await _seed(ch, [stored(then), stored(head, tombstoned_at=gone)])
        if key != "b/plain":
            await _expire_under(ch, other, (250, 300), key)
    rows = await store.rollback_change_rows("o", name, AT, keep_protected=True, ch=ch)
    assert [
        (r["memory_key"], r["withheld_then"], r["settled"], r["protected_now"]) for r in rows
    ] == [(KEY, 1, 0, 0), ("b/plain", 0, 0, 0), ("c/pinned", 0, 0, 1), ("d/gone", 1, 1, 0)]
    assert [memory_rollback.bounded(r) for r in rows] == [True, True, False, False]
    plan = svc.plan_rollback(rows)
    assert _moves(plan) == ([("b/plain", 100)], [KEY])
    assert (plan.skipped_already_gone, plan.skipped_protected) == (1, 1)


@needs_clickhouse
@_NAMES
@pytest.mark.parametrize(
    "expired,identity,deleted,restamped",
    [
        ((50, 80), {}, 0, False),
        ((50, 80), {}, 120, False),
        ((50, 80), {}, 120, True),
        ((250, 300), {"user_id": "u2"}, 0, False),
        ((250, 300), {"session_id": "s2"}, 0, False),
    ],
    ids=[
        "an-expiry-below-the-version-then",
        "its-shell-deleted-above-the-version-then",
        "that-delete-under-a-stamp-of-its-own",
        "another-user",
        "another-session",
    ],
)
async def test_an_expiry_that_does_not_cover_the_version_then_changes_no_plan(
    tmp_path: Path,
    name: str,
    other: str,
    expired: tuple[int, int],
    identity: dict[str, str],
    deleted: int,
    restamped: bool,
) -> None:
    """On the tables: a key whose version then under the name planned is live and whose
    head is a delete, and under the key's other name a shell below that version, that
    shell under a delete of it above the version then, as the key's write under the name
    planned leaves it, with the shell's stamp or a later one of its own, or a shell above
    the version then of the same `memory_key` for another `user_id` or `session_id`.
    Fails when the plan does not put the version then back, or when the change read
    marks the key: a delete that carries the marker is counted as a version an expiry
    wrote."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    then = memory_row(name, KEY, 100, "then", _label(name))
    await _seed(ch, [stored(then), stored(then, version=400, tombstoned_at=_DELETED_AT)])
    await _expire_under(ch, other, expired, **identity)
    if deleted:
        await _delete_shell(ch, other, expired[1], deleted, restamped=restamped)
    rows = await store.rollback_change_rows("o", name, AT, ch=ch)
    assert [(r["memory_key"], r["withheld_then"]) for r in rows] == [(KEY, 0)]
    plan = await _rolled_back(ch, name)
    assert _moves(plan) == ([(KEY, 100)], [])
    version, value, gone = await _head(ch, name)
    assert (version > 400, value, gone) == (True, "then", None)


@needs_clickhouse
@_NAMES
async def test_a_row_unchanged_since_the_instant_stays_live_beside_an_anonymized_copy(
    tmp_path: Path, name: str, other: str
) -> None:
    """On the tables: a row unchanged since the instant under the name planned, and under
    the key's other name a copy of it an `anonymize` expiry wrote the shell of since, as
    a writer's own kept copy is. Fails when the change read holds the key, so that a plan
    could write or delete it, or when the row is not the key's live head afterwards."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    await _seed(ch, [stored(memory_row(name, KEY, 100, "then", _label(name)))])
    await _expire_under(ch, other, (250, 300))
    assert await store.rollback_change_rows("o", name, AT, ch=ch) == []
    assert _moves(await _rolled_back(ch, name)) == ([], [])
    assert await _head(ch, name) == (100, "then", None)


@needs_clickhouse
@_NAMES
async def test_a_copy_of_a_covered_version_written_since_is_removed(
    tmp_path: Path, name: str, other: str
) -> None:
    """On the tables: a key whose head is a copy of its version then, and under the key's
    other name the shell of an `anonymize` expiry above that version. Fails when the
    change read leaves the key out, when the plan does not remove the copy, or when a
    rollback sent again does not count the key gone already. The expiry covers by
    version, so it covers no version stored above the shell."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    then = memory_row(name, KEY, 100, "then", _label(name))
    await _seed(ch, [stored(then), stored(_since(name, label=_label(name)))])
    assert _moves(await _rolled_back(ch, name)) == ([(KEY, 100)], [])
    copy, value, gone = await _head(ch, name)
    assert (copy > 400, value, gone) == (True, "then", None)
    assert await store.rollback_change_rows("o", name, AT, ch=ch) == []

    await _expire_under(ch, other, (250, 300))
    rows = await store.rollback_change_rows("o", name, AT, ch=ch)
    assert [(r["memory_key"], r["withheld_then"], r["settled"]) for r in rows] == [(KEY, 1, 0)]
    assert _moves(await _rolled_back(ch, name)) == ([], [KEY])
    version, value, gone = await _head(ch, name)
    assert (version > copy, value, gone) == (True, "then", _APPLIED_AT)
    again = await _rolled_back(ch, name)
    assert (_moves(again), again.skipped_already_gone) == (([], []), 1)
    assert await _head(ch, name) == (version, "then", _APPLIED_AT)
    later = await store.rollback_change_rows("o", name, copy, ch=ch)
    assert [(r["memory_key"], r["version_at"], r["withheld_then"]) for r in later] == [
        (KEY, copy, 0)
    ]


@needs_clickhouse
@_NAMES
@pytest.mark.parametrize("first", ["planned", "other"], ids=["its-name-first", "its-other-first"])
async def test_a_shell_a_rollback_put_back_covers_no_version_above_the_expirys(
    tmp_path: Path, name: str, other: str, first: str
) -> None:
    """On the tables: a key written since the instant under both of its names, whose
    version then under the name planned is above the shell an `anonymize` expiry wrote
    under the other name, that name's version then. A rollback of both names, in either
    order, puts each version then back, the shell as a new version that carries the
    marker and the expiry's stamp, edited when the rollback wrote it. Fails when that
    copy counts as a version an expiry wrote: when the version then of the name planned
    is not put back after the other name's, or when a rollback sent again plans a move
    under either name, before or after a redaction stamps the expiry's own version anew."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    await _expire_under(ch, other, (120, 150))
    await _seed(ch, [stored(memory_row(other, KEY, 420, "over", _label(other)))])
    then = memory_row(name, KEY, 180, "then", _label(name))
    await _seed(ch, [stored(then), stored(_since(name, label=_label(name)))])

    order = (name, other) if first == "planned" else (other, name)
    plans = {n: await _rolled_back(ch, n) for n in order}
    assert _moves(plans[name]) == ([(KEY, 180)], [])
    assert _moves(plans[other]) == ([(KEY, 150)], [])
    copy, _, gone = await _head(ch, other)
    (shell,) = await store.fetch_version_rows("o", other, [(KEY, copy)], ch=ch)
    assert (copy > 420, gone) == (True, None)
    assert (shell.redaction_reason, shell.redacted_at) == (ANONYMIZED_REASON, _EXPIRED_AT)
    assert shell.updated_at == _APPLIED_AT
    for n in (name, other):
        assert await store.rollback_change_rows("o", n, AT, ch=ch) == []
    (wrote,) = await store.fetch_version_rows("o", other, [(KEY, 150)], ch=ch)
    await ch.insert("loom.memory_versions", [stored(wrote, redacted_at=_STAMPED_SINCE)])
    for n in (name, other):
        assert await store.rollback_change_rows("o", n, AT, ch=ch) == []
    version, value, gone = await _head(ch, name)
    assert (version > 400, value, gone) == (True, "then", None)


@needs_clickhouse
@_NAMES
@pytest.mark.parametrize(
    "stamps",
    [
        (_EXPIRED_AT, _DELETED_AT),
        (_EXPIRED_AT, _EXPIRED_AT),
        (_STAMPED_SINCE, _STAMPED_SINCE),
    ],
    ids=["stamped-apart", "swept-in-one-second", "stamped-anew-as-one"],
)
async def test_each_expiry_of_a_key_covers_by_the_version_it_wrote(
    tmp_path: Path, name: str, other: str, stamps: tuple[datetime, datetime]
) -> None:
    """On the tables: under the key's other name two expiries, a shell by the instant
    and, over a timed text written since, a second shell; the version then of the name
    planned lies between the two. The shells carry stamps of their own, one stamp, as two
    sweeps in one second leave them, or one later stamp, as a redaction that names both
    does. Fails when the second shell does not count by its own version whatever the
    stamps: when the change read does not mark the key, or the plan puts the version then
    back."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    first = _timed(memory_row(other, KEY, 120, "timed", _label(other)))
    again = _timed(memory_row(other, KEY, 250, "timed again", _label(other)))
    await _seed(
        ch,
        [
            stored(first),
            _shell(first, 150, stamps[0]),
            stored(again),
            _shell(again, 300, stamps[1]),
        ],
    )
    then = memory_row(name, KEY, 180, "then", _label(name))
    await _seed(ch, [stored(then), stored(_since(name, label=_label(name)))])

    rows = await store.rollback_change_rows("o", name, AT, ch=ch)
    assert [(r["memory_key"], r["withheld_then"]) for r in rows] == [(KEY, 1)]
    assert _moves(await _rolled_back(ch, name)) == ([], [KEY])
    assert (await _head(ch, name))[1:] == ("since", _APPLIED_AT)


@needs_clickhouse
@_NAMES
async def test_a_protected_copy_of_a_covered_version_is_left_and_not_counted(
    tmp_path: Path, name: str, other: str
) -> None:
    """On the tables: two keys whose head is a copy of their version then, under a shell an
    expiry wrote under their other name above that version, one head only a person may
    change. Fails when the change read of a call that keeps protected heads does not mark
    the first for removal, or when it holds the protected copy, in a move or in the count
    of protected heads."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    for key in (KEY, "c/pinned"):
        then = memory_row(name, key, 100, "then", _label(name))
        if key == "c/pinned":
            then = then.model_copy(update={"pinned": True, "pinned_by": "human:p"})
        await _seed(ch, [stored(then), stored(then.model_copy(update={"version": 400}))])
        await _expire_under(ch, other, (250, 300), key)
    rows = await store.rollback_change_rows("o", name, AT, keep_protected=True, ch=ch)
    assert [(r["memory_key"], r["withheld_then"], r["protected"]) for r in rows] == [(KEY, 1, 0)]
    plan = svc.plan_rollback(rows)
    assert (_moves(plan), plan.skipped_protected) == (([], [KEY]), 0)


@needs_clickhouse
async def test_a_covered_copy_in_the_shadow_is_removed_by_the_read_of_its_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the tables, in the derived shadow: two keys whose head is a copy of their version
    then, one kept for the caller and one for another person, each under a shell an
    expiry wrote in the namespace above that version. Fails when the caller's read does
    not mark the copy it reads, when it holds the other, or when the read of the heads
    the caller does not read does not mark that one: each plan removes its copy."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    for key, label in (("b/mine", MINE), ("e/theirs", THEIRS)):
        then = memory_row(SHADOW, key, 100, "then", label)
        await _seed(ch, [stored(then), stored(then.model_copy(update={"version": 400}))])
        await _expire_under(ch, NS, (250, 300), key)
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=READS_MINE))
    terms = await memory_rollback.label_terms("o", SHADOW)

    rows = await store.rollback_change_rows("o", SHADOW, AT, terms=terms, ch=ch)
    assert [(r["memory_key"], r["withheld_then"]) for r in rows] == [("b/mine", 1)]
    assert _moves(svc.plan_rollback(rows)) == ([], ["b/mine"])
    apart = await store.rollback_change_rows(
        "o", SHADOW, AT, terms=terms.others(), page=svc.Page(), ch=ch
    )
    assert [(r["memory_key"], r["withheld_then"]) for r in apart] == [("e/theirs", 1)]
    assert _moves(svc.plan_rollback(apart, as_seen=False)) == ([], ["e/theirs"])


@needs_clickhouse
@_NAMES
@_EXPIRIES
async def test_a_key_created_since_is_removed_whatever_the_other_name_holds(
    tmp_path: Path, name: str, other: str, expired: tuple[int, int]
) -> None:
    """On the tables: a key first written under the name planned after the instant, and
    under the key's other name the shell of an expiry, after the instant or by it. Fails
    when the plan does not remove the key's head, as it removes any key created since."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    await _seed(ch, [stored(memory_row(name, KEY, 320, "born", _label(name)))])
    await _expire_under(ch, other, expired)
    rows = await store.rollback_change_rows("o", name, AT, ch=ch)
    assert [(r["memory_key"], r["withheld_then"]) for r in rows] == [(KEY, 0)]
    assert _moves(await _rolled_back(ch, name)) == ([], [KEY])
    version, value, gone = await _head(ch, name)
    assert (version > 320, value, gone) == (True, "born", _APPLIED_AT)


@needs_clickhouse
async def test_the_callers_plan_of_the_shadow_puts_back_no_version_the_namespace_expired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the tables, in the derived shadow, four keys written since the instant, each
    under a shell an expiry wrote in the namespace: one kept for the caller throughout,
    one that comes into its reads, one that goes out of them, and one kept for another
    person throughout. The caller's plan removes the two whose head it reads and counts
    the one that comes into its reads as it counts any, unmarked; the pass's read marks
    the two whose head the caller does not read, and its plan removes them. Fails when a
    plan reinstates one of the four, when the caller's count of the keys that come into
    its reads differs by what the namespace holds, or when the call's read marks a key
    whose head the caller does not read."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    for key, then, now in (
        ("b/mine", MINE, MINE),
        ("c/back", MINE, THEIRS),
        ("d/away", THEIRS, MINE),
        ("e/theirs", THEIRS, THEIRS),
    ):
        first = memory_row(SHADOW, key, 100, "then", then)
        await _seed(ch, [stored(first), stored(_since(SHADOW, key, now))])
        await _expire_under(ch, NS, (250, 300), key)
    monkeypatch.setattr(label_scope, "scope", AsyncMock(return_value=READS_MINE))
    terms = await memory_rollback.label_terms("o", SHADOW)

    rows = await store.rollback_change_rows("o", SHADOW, AT, terms=terms, ch=ch)
    assert [
        (r["memory_key"], r["withheld_then"], r["one_row"], r["seen_reinstate"]) for r in rows
    ] == [("b/mine", 1, 0, 1), ("d/away", 1, 0, 1), ("c/back", 0, 1, 1)]
    plan = svc.plan_rollback(rows)
    assert _moves(plan) == ([], ["b/mine", "d/away"])
    assert [(a.memory_key, a.version_to) for a in plan.seen] == [("c/back", 100)]
    keys = ["b/mine", "c/back", "d/away", "e/theirs"]
    incoming = await store.rollback_incoming_labels(
        "o", SHADOW, AT, memory_keys=keys, terms=terms, ch=ch
    )
    assert [r["memory_key"] for r in incoming] == ["c/back"]

    apart = await store.rollback_change_rows(
        "o", SHADOW, AT, terms=terms.others(), page=svc.Page(), ch=ch
    )
    assert [(r["memory_key"], r["withheld_then"]) for r in apart] == [
        ("c/back", 1),
        ("e/theirs", 1),
    ]
    assert _moves(svc.plan_rollback(apart, as_seen=False)) == ([], ["c/back", "e/theirs"])


@needs_clickhouse
async def test_the_marked_versions_are_read_by_name_and_key(tmp_path: Path) -> None:
    """On the tables: in the namespace a key with a shell, a copy of it a rollback put
    back, a second expiry's shell above both, a copy of that one a rollback put back and
    a value written over them; in its derived shadow a newer shell, a copy a rollback put
    back and a delete of it; and the same `memory_key` with a shell for another `user_id`.
    Three more keys of the namespace: one whose copy a redaction stamped after the
    rollback wrote it, one whose only version that carries the marker was edited after
    its stamp, and one whose shell an expiry wrote over a timed text a rollback put back.
    Fails when `anonymized_through` does not answer, for the keys asked and under each of
    the key's two names, the newest live version that carries the marker and the newest
    an expiry wrote: the oldest of them whatever its times, and a later one stamped at or
    after its last edit; when it counts the delete; or when it answers for a key not
    asked or with no such version."""
    ch = KeptCH(tmp_path, ddl("memory"), ddl("memory_versions"))
    (then,) = _texts(True, "")
    await _seed(ch, [stored(then), _shell(then, 300)])
    (shell,) = await store.fetch_version_rows("o", NS, [(KEY, 300)], ch=ch)
    again = _timed(memory_row(NS, KEY, 320, "timed"))
    await _seed(ch, [stored(shell, version=310, updated_at=_APPLIED_AT), stored(again)])
    await _seed(ch, [_shell(again, 330, _DELETED_AT)])
    (second,) = await store.fetch_version_rows("o", NS, [(KEY, 330)], ch=ch)
    await _seed(ch, [stored(second, version=340, updated_at=_APPLIED_AT), stored(_since())])
    await _expire_under(ch, SHADOW, (320, 350))
    (under,) = await store.fetch_version_rows("o", SHADOW, [(KEY, 350)], ch=ch)
    await _seed(ch, [stored(under, version=360, updated_at=_APPLIED_AT)])
    await _delete_shell(ch, SHADOW, 350, 370)
    await _expire_under(ch, NS, (320, 360), user_id="u2")
    await _seed(ch, [stored(memory_row(NS, "b/plain", 100, "then"))])

    stamped = _timed(memory_row(NS, "c/stamped", 100, "timed"))
    await _seed(ch, [stored(stamped), _shell(stamped, 300)])
    (copied,) = await store.fetch_version_rows("o", NS, [("c/stamped", 300)], ch=ch)
    copy = stored(copied, version=330, updated_at=_APPLIED_AT, redacted_at=_STAMPED_SINCE)
    await _seed(ch, [copy])
    only = _shell(_timed(memory_row(NS, "d/only", 100, "timed")), 300)
    await _seed(ch, [only | {"updated_at": _APPLIED_AT}])
    back = _timed(memory_row(NS, "e/again", 340, "timed")).model_copy(
        update={"updated_at": _APPLIED_AT}
    )
    first = _timed(memory_row(NS, "e/again", 100, "timed"))
    await _seed(ch, [stored(first), _shell(first, 300), stored(back)])
    await _seed(ch, [_shell(back, 350, _STAMPED_SINCE)])

    asked = [("a", "-", "-", key) for key in (KEY, "b/plain", "c/stamped", "d/only", "e/again")]
    for name in (NS, SHADOW):
        assert await store.anonymized_through("o", name, asked, ch=ch) == {
            (NS, "a", "-", "-", KEY): store.Anonymized(340, 330),
            (SHADOW, "a", "-", "-", KEY): store.Anonymized(360, 350),
            (NS, "a", "-", "-", "c/stamped"): store.Anonymized(330, 330),
            (NS, "a", "-", "-", "d/only"): store.Anonymized(300, 300),
            (NS, "a", "-", "-", "e/again"): store.Anonymized(350, 350),
        }
    assert await store.anonymized_through("o", NS, [], ch=ch) == {}


@pytest.mark.parametrize("scope", [READS_MINE, HIDES], ids=["namespace-read-whole", "not-whole"])
async def test_the_answer_removes_a_key_an_expiry_under_its_other_name_covers(
    monkeypatch: pytest.MonkeyPatch, scope: Any
) -> None:
    """Through the handler, over the change read's model: a key of the namespace under a
    shell an expiry wrote in the shadow, and a key of the shadow the caller reads under a
    shell an expiry wrote in the namespace, both under a value written since the instant,
    for a caller who reads the namespace itself whole and for one from whom a removal
    hides other rows of it. Fails when either key is reinstated, dry run or applied, when
    either value written since stays its key's head once the rollback is applied, when
    the answer does not count both as removed, or when a rollback sent again does not
    count both with the keys gone already."""
    as_of = datetime.now(UTC) - timedelta(days=1)
    bound = record_bound_ns(as_of)
    world = World(monkeypatch, scope)
    world.clock = datetime.now(UTC)
    for name, other, key in ((NS, SHADOW, KEY), (SHADOW, NS, "b/kept")):
        then = memory_row(name, key, bound - 1_000, "then", _label(name))
        world.history[name, key] = [then]
        world.heads[name, key] = memory_row(name, key, bound + 2_000, "since", _label(name))
        timed = _timed(memory_row(other, key, bound - 500, "timed", _label(other)))
        over = expiry.plan(timed, now=_EXPIRED_AT, cfg=expiry.ExpiryConfig())
        shell = timed.model_copy(update={"version": bound + 1_000, **over})
        world.history[other, key] = [timed, shell]
        world.heads[other, key] = shell

    for dry_run in (True, False):
        out = await rollback(dry_run=dry_run, as_of=as_of)
        assert (out.reinstate, out.remove) == (0, 2)
        assert sorted((m["memory_key"], m["action"]) for m in out.sample) == [
            (KEY, "remove"),
            ("b/kept", "remove"),
        ]
        assert (out.skipped_already_gone, out.skipped_no_head) == (0, 0)
    for name, key in ((NS, KEY), (SHADOW, "b/kept")):
        head = world.heads[name, key]
        assert (head.value, head.tombstoned_at is not None) == ("since", True)
    again = await rollback(dry_run=False, as_of=as_of)
    assert (again.reinstate, again.remove, again.skipped_already_gone) == (0, 0, 2)


async def test_the_answer_removes_a_copy_of_a_covered_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the handler, over the change read's model: a key of the namespace whose
    head, written since the instant, holds what its version then held, with and without a
    shell an expiry wrote in the shadow above that version. Fails when the key with no
    shell is planned, when the covered one is not removed, dry run or applied, or when a
    rollback sent again does not count it with the keys gone already."""
    as_of = datetime.now(UTC) - timedelta(days=1)
    bound = record_bound_ns(as_of)
    for covered in (False, True):
        world = World(monkeypatch, READS_MINE)
        world.clock = datetime.now(UTC)
        then = memory_row(NS, KEY, bound - 1_000, "then")
        world.history[NS, KEY] = [then]
        world.heads[NS, KEY] = then.model_copy(update={"version": bound + 2_000})
        if covered:
            timed = _timed(memory_row(SHADOW, KEY, bound - 500, "timed", MINE))
            over = expiry.plan(timed, now=_EXPIRED_AT, cfg=expiry.ExpiryConfig())
            shell = timed.model_copy(update={"version": bound + 1_000, **over})
            world.history[SHADOW, KEY] = [timed, shell]
            world.heads[SHADOW, KEY] = shell
        for dry_run in (True, False):
            out = await rollback(dry_run=dry_run, as_of=as_of)
            assert (out.reinstate, out.remove, out.skipped_already_gone) == (0, int(covered), 0)
        head = world.heads[NS, KEY]
        assert (head.value, head.tombstoned_at is not None) == ("then", covered)
        again = await rollback(dry_run=False, as_of=as_of)
        assert (again.reinstate, again.remove, again.skipped_already_gone) == (0, 0, int(covered))


async def test_the_answer_puts_both_names_of_a_key_back_over_a_shell_below_the_version_then(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the handler, over the change read's model: a key written since the instant
    under both of its names, its version then in the namespace above the shell an expiry
    wrote in the shadow by the instant, the shadow's version then. Fails when the dry run
    and the applied call differ, when either name's version then is not put back, the
    shell the call writes in the shadow counting as a version the expiry wrote, or when
    a rollback sent again plans a move."""
    as_of = datetime.now(UTC) - timedelta(days=1)
    bound = record_bound_ns(as_of)
    world = World(monkeypatch, READS_MINE)
    world.clock = datetime.now(UTC)
    timed = _timed(memory_row(SHADOW, KEY, bound - 800, "timed", MINE))
    shell = timed.model_copy(
        update={"version": bound - 500, **expiry.plan(timed, now=_EXPIRED_AT, cfg=_CFG)}
    )
    world.history[SHADOW, KEY] = [timed, shell]
    world.heads[SHADOW, KEY] = memory_row(SHADOW, KEY, bound + 2_500, "over", MINE)
    world.history[NS, KEY] = [memory_row(NS, KEY, bound - 200, "then")]
    world.heads[NS, KEY] = memory_row(NS, KEY, bound + 2_000, "since")

    for dry_run in (True, False):
        out = await rollback(dry_run=dry_run, as_of=as_of)
        assert (out.reinstate, out.remove, out.skipped_already_gone) == (2, 0, 0)
    head = world.heads[NS, KEY]
    assert (head.value, head.tombstoned_at) == ("then", None)
    copy = world.heads[SHADOW, KEY]
    assert (copy.version > bound + 2_500, copy.tombstoned_at) == (True, None)
    assert (copy.redaction_reason, copy.redacted_at) == (shell.redaction_reason, _EXPIRED_AT)
    again = await rollback(dry_run=False, as_of=as_of)
    assert (again.reinstate, again.remove, again.skipped_already_gone) == (0, 0, 0)


async def test_a_dry_run_counts_no_row_of_an_expiry_under_the_other_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the handler, over the change read's model, in an org that may hold a
    labelled row: a key of the namespace, which the caller reads whole, written since the
    instant, with and without a shell an expiry wrote of it in the derived shadow below
    its version then, kept for another person. The plan is the same in both: the key's
    version then is put back. Fails when the answers differ, when what the request counts
    of its statements (the store parts of `Server-Timing`, the ledger row's statement
    columns) differs between the two, or when the dry run keeps its store figures: the
    change read of the namespace reads the shadow's versions that carry the marker, whose
    rows no caller reads whole."""
    from server.observability.event_args import request_work_columns

    monkeypatch.setattr(label_scope, "may_hold_labelled_rows", AsyncMock(return_value=True))
    seen = []
    for expired in (False, True):
        world = World(monkeypatch, READS_MINE)
        world.changed(NS, KEY)
        if expired:
            timed = _timed(memory_row(SHADOW, KEY, 100, "timed", THEIRS))
            over = expiry.plan(timed, now=_EXPIRED_AT, cfg=expiry.ExpiryConfig())
            shell = timed.model_copy(update={"version": 150, **over})
            world.history[SHADOW, KEY] = [timed, shell]
            world.heads[SHADOW, KEY] = shell
        try:
            work = request_work.begin()
            out = await rollback(dry_run=True)
            figures = (request_work_columns(work), request_work.store_parts_withheld())
        finally:
            request_work._current.set(None)
        seen.append((answer(out), figures))
    assert seen[0] == seen[1]
    told, (_, withheld) = seen[1]
    assert (told["reinstate"], told["skipped_already_gone"], withheld) == (1, 0, True)


async def test_the_applys_reads_of_expiries_count_in_no_figure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through the handler, over the change read's model: a key of the namespace, which
    the caller reads whole, put back by an applied rollback. Before it writes, the apply
    reads the versions that carry the marker under both of the key's names, the shadow's
    whatever their label. Fails when that read is not made under both names, or when the
    request counts it."""
    world = World(monkeypatch, READS_MINE)
    world.changed(NS, KEY)
    out = await rollback(dry_run=False)
    assert out.reinstate == 1
    read = {(what, name) for what, name, _ in world.reads if what == "expiries"}
    assert read == {("expiries", NS), ("expiries", SHADOW)}
    assert [what for what, _ in world.counted() if what == "expiries"] == []


@_NAMES
async def test_a_shell_written_under_the_other_name_after_the_plan_is_left(
    monkeypatch: pytest.MonkeyPatch, name: str, other: str
) -> None:
    """The apply of three keys planned back to a version with text: an expiry wrote the
    first key's shell under the key's other name after the plan read the key, its head
    there, and the third key's head there is a delete of a shell stored below the version
    planned. Fails when the version with text is written under the name applied, when
    either other key is not written, the third as one a delete that carries the marker
    covers, or when the first is not counted as written since the plan: the rollback sent
    again plans its head removed."""
    world = ApplyWorld(monkeypatch)
    plan = svc.RollbackPlan()
    for key in (KEY, "b/later", "c/moved"):
        world.versions[key, 100] = memory_row(name, key, 100, "then", _label(name))
        world.heads[key] = memory_row(name, key, 250, "since", _label(name))
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 250, 100))
    timed = _timed(memory_row(other, KEY, 260, "timed", _label(other)))
    over = expiry.plan(timed, now=_EXPIRED_AT, cfg=expiry.ExpiryConfig())
    world.under[other, KEY] = timed.model_copy(update={"version": 300, **over})
    world.under[other, "b/later"] = memory_row(other, "b/later", 300, "beside", _label(other))
    world.under[other, "c/moved"] = timed.model_copy(
        update={"memory_key": "c/moved", "version": 120, "tombstoned_at": _DELETED_AT, **over}
    )
    world.marked = {(other, "c/moved"): 80}

    applied = await world.apply(plan, apart=False, name=name)
    assert [r["memory_key"] for r in world.inserted] == ["b/later", "c/moved"]
    assert (applied.reinstated, applied.reinstate_moved) == (2, 1)


@pytest.mark.parametrize("marked_under", [NS, SHADOW], ids=["its-own-name", "its-other-name"])
async def test_a_shell_under_a_head_written_after_the_plan_is_left(
    monkeypatch: pytest.MonkeyPatch, marked_under: str
) -> None:
    """The apply of a name the caller reads whole, of three keys planned back to a version
    with text, the first two under a head written after the plan read them: the history
    holds a shell of the first above the version planned, under the name applied or under
    the key's other name, and none of the second. Fails when the version with text is
    written over the first key's head, when either other key is not written, or when the
    history is not read once for the batch's keys."""
    world = ApplyWorld(monkeypatch)
    plan = svc.RollbackPlan()
    for key, head in ((KEY, 350), ("b/moved", 350), ("c/unmoved", 250)):
        world.versions[key, 100] = memory_row(NS, key, 100, "then")
        world.heads[key] = memory_row(NS, key, head, "since")
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 250, 100))
    world.marked = {(marked_under, KEY): 300}
    asked: list[list[str]] = []
    query = world.ch.query_all

    async def _query(sql: str, params: dict | None = None, **kw: Any) -> list:
        if "ids" in (params or {}):
            asked.append(sorted(i[-1] for i in (params or {})["ids"]))
        return await query(sql, params, **kw)

    monkeypatch.setattr(world.ch, "query_all", _query)
    applied = await world.apply(plan, apart=False, name=NS)
    assert [r["memory_key"] for r in world.inserted] == ["b/moved", "c/unmoved"]
    assert (applied.reinstated, applied.reinstate_moved) == (2, 1)
    assert asked == [[KEY, "b/moved", "c/unmoved"]]


@_NAMES
async def test_a_shell_under_a_value_written_under_the_other_name_is_left(
    monkeypatch: pytest.MonkeyPatch, name: str, other: str
) -> None:
    """The apply of two keys planned back to a version with text, each under the head the
    plan read: since the plan, an expiry wrote the first key's shell under the key's other
    name and a value was written over the shell there, that name's head. Fails when the
    version with text is written under the name applied, the cover being read from the
    other name's history and not from its head alone, when the other key is not written,
    or when the first is not counted as written since the plan."""
    world = ApplyWorld(monkeypatch)
    plan = svc.RollbackPlan()
    for key in (KEY, "b/later"):
        world.versions[key, 100] = memory_row(name, key, 100, "then", _label(name))
        world.heads[key] = memory_row(name, key, 250, "since", _label(name))
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 250, 100))
        world.under[other, key] = memory_row(other, key, 320, "over", _label(other))
    world.marked = {(other, KEY): 300}

    applied = await world.apply(plan, apart=False, name=name)
    assert [r["memory_key"] for r in world.inserted] == ["b/later"]
    assert (applied.reinstated, applied.reinstate_moved) == (1, 1)


@_NAMES
@pytest.mark.parametrize("published", [True, False], ids=["in-the-history", "not-published-yet"])
async def test_a_copy_of_a_shell_counts_in_the_apply_as_the_version_it_copies(
    monkeypatch: pytest.MonkeyPatch, name: str, other: str, published: bool
) -> None:
    """The apply of two keys planned back to a version with text, each under the head the
    plan read. Under the key's other name the history holds the shell an expiry wrote at
    150, and that name's live head is a copy of it, as a rollback of that name put it
    back, which the history holds too or does not hold yet: the first key goes back to a
    version above the shell, the second to one below it. Fails when the first is not
    written, the copy counting by its own version, or when the second is, or is not
    counted as written since the plan."""
    world = ApplyWorld(monkeypatch)
    plan = svc.RollbackPlan()
    timed = _timed(memory_row(other, KEY, 120, "timed", _label(other)))
    over = expiry.plan(timed, now=_EXPIRED_AT, cfg=_CFG)
    for key, then in ((KEY, 180), ("b/below", 100)):
        world.versions[key, then] = memory_row(name, key, then, "then", _label(name))
        world.heads[key] = memory_row(name, key, 250, "since", _label(name))
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 250, then))
        world.under[other, key] = timed.model_copy(
            update={"memory_key": key, "version": 450, "updated_at": _APPLIED_AT, **over}
        )
        world.marked[other, key] = 150
        if published:
            world.copies[other, key] = 450

    applied = await world.apply(plan, apart=False, name=name)
    assert [r["memory_key"] for r in world.inserted] == [KEY]
    assert (applied.reinstated, applied.reinstate_moved) == (1, 1)


@_NAMES
async def test_an_expirys_version_the_history_does_not_hold_yet_counts_in_the_apply(
    monkeypatch: pytest.MonkeyPatch, name: str, other: str
) -> None:
    """The apply of two keys planned back to a version with text, each under the head the
    plan read. Under the key's other name the history holds the shell an expiry wrote at
    150, and that name's live head is the shell a second expiry wrote over a timed text,
    which the history does not hold yet: the first key goes back to a version between
    the two shells, the second to one above both. Fails when the first is written, the
    head not counting as a version an expiry wrote, or is not counted as written since
    the plan, or when the second is not written."""
    world = ApplyWorld(monkeypatch)
    plan = svc.RollbackPlan()
    for key, then in ((KEY, 180), ("b/above", 500)):
        world.versions[key, then] = memory_row(name, key, then, "then", _label(name))
        world.heads[key] = memory_row(name, key, 600, "since", _label(name))
        plan.reinstate.append(svc.RollbackAction("a", "-", "-", key, "reinstate", 600, then))
        again = _timed(memory_row(other, key, 440, "timed again", _label(other)))
        over = expiry.plan(again, now=_STAMPED_SINCE, cfg=_CFG)
        world.under[other, key] = again.model_copy(update={"version": 450, **over})
        world.marked[other, key] = 150

    applied = await world.apply(plan, apart=False, name=name)
    assert [r["memory_key"] for r in world.inserted] == ["b/above"]
    assert (applied.reinstated, applied.reinstate_moved) == (1, 1)
