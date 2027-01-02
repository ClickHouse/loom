"""A memory key that a labelled write moved under its namespace's derived shadow, where an
`anonymize` expiry then rewrote it, and a rollback of the namespace to the recorded time of
the key's first version: the writes, the expiry and the rollback, and what the rollback
leaves, for the case of each storage authority.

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
from tests.integration.test_derived_shadow_methods import serving

KEY = "fact"
FIRST = "The launch review is on Thursday."
LABELLED = "The launch review moved to Friday, as the restricted plan says."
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


async def rolled_back_to_before_the_move(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any
) -> Outcome:
    """The key written in the namespace, written again from a read of a restricted
    namespace under an `anonymize` timer, expired, and the namespace rolled back to the
    recorded time of the first version, as a dry run and then applied."""
    async with serving(monkeypatch, mint_test_token) as s:
        names = {"namespace": s.c, "shadow": naming.shadow_of(s.c)}
        row = {"namespace": s.c, "agent": "a", "memory_key": KEY, "memory_type": "semantic"}

        async def heads() -> dict[str, store.MemoryRow]:
            """The authority's head of the key under each name, a delete included."""
            keys = {name: (s.org, stored, "a", "-", "-", KEY) for name, stored in names.items()}
            found = await store.memory_rows_by_identity_keys(
                list(keys.values()), sequential=True, include_tombstoned=True
            )
            return {name: found[key] for name, key in keys.items() if key in found}

        bot = s.bot(s.c, s.r1)
        # A bot's write declares where its content came from: `[]` for outside Loom, which
        # is stored in the namespace itself.
        wrote = await s.ok(bot, "memory.set", {**row, "value": FIRST, "labels": []})
        first = int(wrote["version"])
        # The recorded time of the first version, rounded up to its microsecond.
        as_of = (EPOCH + timedelta(microseconds=first // 1_000 + 1)).isoformat()

        # Written again from a read of the restricted namespace: the row is stored in the
        # shadow under that label, and the write deletes the namespace's own version.
        timer = {"ttl_seconds": 1, "on_expire": "anonymize", "expire_reason": "retention"}
        labelled = {**row, "value": LABELLED, "labels": [s.r1], **timer}
        moved = await s.ok(bot, "memory.set", labelled)
        assert moved["input_namespaces"] == [s.r1], moved

        async def _moved() -> bool:
            found = await heads()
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
            return (await heads())["shadow"].redaction_reason.startswith(ANONYMIZED_REASON)

        await eventually(
            _anonymized, max_wait=30.0, interval=1.0, description="the expiry anonymized the key"
        )
        before = await heads()

        # An administrator of both namespaces reads the key's rows under both names.
        admin = s.token(s.c, s.r1, role="admin")
        back = {"namespace": s.c, "as_of": as_of, "memory_keys": [KEY]}
        plan = await s.ok(admin, "namespace.rollback", back)
        applied = await s.ok(admin, "namespace.rollback", {**back, "dry_run": False})
        await drain_passes(timeout_s=30)
        read = {"namespace": s.c, "agent": "a", "memory_key": KEY}
        return Outcome(
            plan,
            applied,
            before,
            await heads(),
            await s.ok(admin, "memory.get", read),
            await s.ok(admin, "memory.history", read),
        )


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
    served = json.dumps([out.got, out.history])
    assert FIRST not in served and LABELLED not in served, served
