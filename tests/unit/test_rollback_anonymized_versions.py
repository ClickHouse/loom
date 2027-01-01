"""namespace.rollback of a key an `anonymize` expiry wrote a version of after the instant:
the key's version then is the version the expiry wrote, the shell, or the newest version
carried from it, as a read as of the instant answers. A rollback writes that version over a
value written since, leaves a key whose head it still is, and removes a key created after
the instant as it removes any other, a key that was a delete at the instant among them. On
the tables, with the statement the plan reads and the row the apply builds; the apply
leaves a key whose shell was written after the plan read it."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

import server.memory.store as store
from server.core import label_scope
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
    MINE,
    NS,
    READS_MINE,
    SHADOW,
    THEIRS,
    ApplyWorld,
    World,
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


def _shell(source: Any, version: int) -> dict[str, Any]:
    """The version an `anonymize` expiry writes over `source`, as the sweep builds it."""
    over = expiry.plan(source, now=_EXPIRED_AT, cfg=expiry.ExpiryConfig())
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
