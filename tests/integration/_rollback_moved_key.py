"""A memory key that a labelled write moved under its namespace's derived shadow, where an
`anonymize` expiry then rewrote it, and rollbacks of the namespace: to the recorded time of
the key's first version, and, once the key was written again, to the recorded time of that
write. The writes, the expiry and the rollbacks, and what each rollback leaves, for the
case of each storage authority.

The operations are served in this process with sign-in required
(`test_derived_shadow_methods.serving`): a server that requires no sign-in labels no write,
so it stores none in a shadow. The expiry is the expiry worker's pass, run here over the
test's org: `memory.sweep_expired` takes a namespace's own rows, and no request names a
shadow.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import naming
from server.memory import store
from server.memory.app import expiry
from server.memory.app.namespace_rollback import drain_passes
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.labels import SUPERSEDED_TRACE
from tests.integration._eventually import eventually
from tests.integration.test_derived_shadow_methods import Served, serving

KEY = "fact"
FIRST = "The launch review is on Thursday."
LABELLED = "The launch review moved to Friday, as the restricted plan says."
LATER = "The launch review is on Monday."
LATEST = "The launch review is on Tuesday."
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


@dataclass
class Outcome:
    """What the rollback planned and applied, the head each of the key's two names stores
    before it and after it (`namespace`, `shadow`), and what `memory.get` and
    `memory.history` serve an administrator who reads both."""

    plan: dict[str, Any]
    applied: dict[str, Any]
    before: dict[str, store.MemoryRow]
    after: dict[str, store.MemoryRow]
    got: dict[str, Any]
    history: dict[str, Any]


def _row(s: Served) -> dict[str, Any]:
    return {"namespace": s.c, "agent": "a", "memory_key": KEY, "memory_type": "semantic"}


def _as_of(version: int) -> str:
    """The recorded time of `version`, rounded up to its microsecond."""
    return (EPOCH + timedelta(microseconds=version // 1_000 + 1)).isoformat()


async def _heads(s: Served) -> dict[str, store.MemoryRow]:
    """The authority's head of the key under each of its names, a delete included."""
    names = {"namespace": s.c, "shadow": naming.shadow_of(s.c)}
    keys = {name: (s.org, stored, "a", "-", "-", KEY) for name, stored in names.items()}
    found = await store.memory_rows_by_identity_keys(
        list(keys.values()), sequential=True, include_tombstoned=True
    )
    return {name: found[key] for name, key in keys.items() if key in found}


async def _moved_and_expired(s: Served) -> int:
    """The key written in the namespace, written again from a read of a restricted
    namespace under an `anonymize` timer, and expired. The key's first version."""
    bot = s.bot(s.c, s.r1)
    # A bot's write declares where its content came from: `[]` for outside Loom, which
    # is stored in the namespace itself.
    wrote = await s.ok(bot, "memory.set", {**_row(s), "value": FIRST, "labels": []})
    first = int(wrote["version"])

    # Written again from a read of the restricted namespace: the row is stored in the
    # shadow under that label, and the write deletes the namespace's own version.
    timer = {"ttl_seconds": 1, "on_expire": "anonymize", "expire_reason": "retention"}
    labelled = {**_row(s), "value": LABELLED, "labels": [s.r1], **timer}
    moved = await s.ok(bot, "memory.set", labelled)
    assert moved["input_namespaces"] == [s.r1], moved

    async def _moved() -> bool:
        found = await _heads(s)
        own, apart = found.get("namespace"), found.get("shadow")
        return (
            own is not None
            and own.tombstoned_at is not None
            and own.source_trace == SUPERSEDED_TRACE
            and apart is not None
            and apart.tombstoned_at is None
            and apart.version > first
        )

    await eventually(_moved, description="the key stored in the shadow alone")

    async def _anonymized() -> bool:
        await expiry.run_pass(expiry.ExpiryConfig(org_filter=s.org))
        return (await _heads(s))["shadow"].redaction_reason.startswith(ANONYMIZED_REASON)

    await eventually(
        _anonymized, max_wait=30.0, interval=1.0, description="the expiry anonymized the key"
    )
    return first


async def _written_again(s: Served) -> int:
    """The expired key written twice more. Its head is the expiry's version in the shadow,
    and a write over a head that carries a label is stored under that label: both values
    are stored in the shadow, above the expiry's version, and the namespace keeps the
    delete the labelled write left. The version of the first write."""
    bot = s.bot(s.c, s.r1)
    left = (await _heads(s))["namespace"]
    wrote = await s.ok(bot, "memory.set", {**_row(s), "value": LATER, "labels": []})
    later = int(wrote["version"])

    async def _over_the_expiry() -> bool:
        found = await _heads(s)
        own, apart = found["namespace"], found["shadow"]
        return (
            apart.tombstoned_at is None
            and (apart.version, apart.value, apart.redaction_reason) == (later, LATER, "")
            and own.tombstoned_at is not None
            and own.version == left.version
        )

    await eventually(_over_the_expiry, description="the value stored over the expiry's version")
    await s.ok(bot, "memory.set", {**_row(s), "value": LATEST, "labels": []})
    return later


async def _rolled_back(s: Served, version: int) -> Outcome:
    """The namespace rolled back to the recorded time of `version` of the key, as a dry
    run and then applied, by an administrator of both namespaces, who reads the key's rows
    under both names."""
    before = await _heads(s)
    admin = s.token(s.c, s.r1, role="admin")
    back = {"namespace": s.c, "as_of": _as_of(version), "memory_keys": [KEY]}
    plan = await s.ok(admin, "namespace.rollback", back)
    applied = await s.ok(admin, "namespace.rollback", {**back, "dry_run": False})
    await drain_passes(timeout_s=30)
    read = {"namespace": s.c, "agent": "a", "memory_key": KEY}
    after = await _heads(s)
    # The heads the rollback wrote, and the value `memory.get` then serves: that of the
    # one that is live, or none where each is a delete.
    moved = [row for name, row in after.items() if row.version != before[name].version]
    live = [row.value for row in moved if row.tombstoned_at is None]

    async def _served() -> tuple[dict[str, Any], dict[str, Any]] | None:
        # A read may trail the authority's heads: both answers are kept once `memory.get`
        # serves what the rollback wrote.
        got = await s.ok(admin, "memory.get", read)
        if moved and got.get("value") != (live[0] if live else None):
            return None
        return got, await s.ok(admin, "memory.history", read)

    got, history = await eventually(_served, description="the reads serve the rollback's head")
    return Outcome(plan, applied, before, after, got, history)


async def rolled_back_to_before_the_move(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> Outcome:
    """The key moved to the shadow and expired there, and the namespace rolled back to the
    recorded time of the key's first version."""
    async with serving(monkeypatch, mint_test_token) as s:
        return await _rolled_back(s, await _moved_and_expired(s))


async def rolled_back_over_later_writes(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> tuple[Outcome, Outcome]:
    """The key moved to the shadow and expired there, then written twice more: the
    namespace rolled back to the recorded time of the first of those writes, and then to
    that of the key's first version."""
    async with serving(monkeypatch, mint_test_token) as s:
        first = await _moved_and_expired(s)
        later = await _written_again(s)
        return await _rolled_back(s, later), await _rolled_back(s, first)


def _serves_no_expired_text(out: Outcome) -> None:
    """Neither `memory.get` nor `memory.history` serves a text the expiry covers."""
    served = json.dumps([out.got, out.history])
    assert FIRST not in served and LABELLED not in served, served


def assert_left(out: Outcome) -> None:
    """The rollback puts the key's first version back under neither name: it plans and
    applies no reinstatement, the namespace's head stays the delete the labelled write
    left, and neither `memory.get` nor `memory.history` serves a text of the key."""
    for answer in (out.plan, out.applied):
        assert answer["reinstate"] == 0, answer
        assert [m for m in answer["sample"] if m["action"] == "reinstate"] == [], answer
    was, own = out.before["namespace"], out.after["namespace"]
    assert own.tombstoned_at is not None, own
    assert (own.version, own.source_trace) == (was.version, SUPERSEDED_TRACE), own
    rows = out.history["rows"]
    assert rows and all(r["value"] is None for r in rows), out.history
    _serves_no_expired_text(out)


def assert_put_back(out: Outcome) -> None:
    """The rollback puts back the value written over the expiry's version, which lies
    below it and covers nothing of it: the shadow's head is that value again, in a new
    version, and the namespace's head stays the delete the labelled write left."""
    for answer in (out.plan, out.applied):
        assert (answer["reinstate"], answer["remove"]) == (1, 0), answer
    was, apart = out.before["shadow"], out.after["shadow"]
    assert (was.value, was.tombstoned_at) == (LATEST, None), was
    assert (apart.value, apart.tombstoned_at) == (LATER, None), apart
    assert apart.version > was.version, apart
    assert out.after["namespace"].version == out.before["namespace"].version, out.after
    assert out.got["value"] == LATER, out.got
    _serves_no_expired_text(out)


def assert_removed(out: Outcome) -> None:
    """The rollback puts the key's first version back under neither name and leaves no
    value written since: the namespace's head stays the delete the labelled write left
    and counts with the keys gone already, and the shadow's head, of a key created there
    since the instant, is removed by a delete written over it."""
    for answer in (out.plan, out.applied):
        assert (answer["reinstate"], answer["remove"]) == (0, 1), answer
        assert [m["action"] for m in answer["sample"]] == ["remove"], answer
        assert answer["skipped_already_gone"] == 1, answer
    was, own = out.before["namespace"], out.after["namespace"]
    assert own.tombstoned_at is not None, own
    assert (own.version, own.source_trace) == (was.version, SUPERSEDED_TRACE), own
    was, apart = out.before["shadow"], out.after["shadow"]
    assert was.tombstoned_at is None, was
    assert apart.tombstoned_at is not None and apart.version > was.version, apart
    assert out.got.get("value") is None, out.got
    _serves_no_expired_text(out)
