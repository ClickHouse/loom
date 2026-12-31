"""memory.redact of a version an `anonymize` expiry wrote keeps the expiry's marker.

An `anonymize` expiry writes a version whose `redaction_reason` starts with
`expired:anonymize`, followed by `|<expire_reason>` when the expired write gave one. The
version keeps the expired head's `evidence`, `concepts` and `rejection_reason`, which a
redaction clears. A redaction of that version, once it is no longer the key's live head,
scrubs it, stamps the call's time and leaves the marker alone as its reason, in
`loom.memory` and `loom.memory_versions`, under either memory authority. A version without
the marker takes the call's reason and actor. A delete's tombstone of the expiry's version
carries its stamp and is scrubbed with it: it takes the same time and reason under
ClickHouse, and keeps its first under Postgres. A caller's `reason` may not start with the
marker. The cases that run a statement use clickhouse-local and skip without the binary.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemoryRedactInput
from server.memory.app import curation
from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
    ANONYMIZED_VALUE,
)
from server.memory.store import redaction
from tests.unit.clickhouse_local import CLICKHOUSE, ddl
from tests.unit.test_profile_redaction import _redact_setup, _StatefulLocalCH
from tests.unit.test_redact_derived_facts import _LIVE, _MID, _TEXT, _head_at, _spend

_TABLES = ("memory", "memory_versions")
_KEY = ("o", "n", "a", "-", "-", "spend")
# The writer's profile, one version of which a model built from the memory.
_PROFILE = "structured_profile"
_PROFILE_ID = "00000000-0000-0000-0000-0000000000f1"
# What the expired head held beside its value, which the expiry's version keeps.
_EVIDENCE = "said: a Trek bike"
_CONCEPTS = ["bikes"]
_REJECTION = "wrong: it was a Giant"
# When the expiry ran, in epoch seconds, and a redaction's time at the store.
_EXPIRED_AT = 1700000000
_REDACTED_AT = datetime(2026, 1, 1)
# The two reasons an expiry stamps: the marker alone, and with the write's `expire_reason`.
_EXPIRY_REASONS = pytest.mark.parametrize(
    "stamped", [ANONYMIZED_REASON, f"{ANONYMIZED_REASON}|retention"], ids=["bare", "with-reason"]
)
# The newest version of the key that carries the marker, as the past-time reads find it.
_ANONYMIZED_THROUGH = (
    "SELECT maxIf(version, startsWith(redaction_reason, {anonymized:String})) AS version "
    "FROM loom.memory_versions "
    "WHERE org = 'o' AND namespace = 'n' AND agent = 'a' AND memory_key = 'spend'"
)


def _expired(version: int, stamped: str, *, deleted: bool = False) -> list[str]:
    """Version `version` of `spend` as an `anonymize` expiry writes it over a rejected
    head, in the table of heads and in the history: the marker value and its hash, the
    expiry's time and the reason `stamped`, and the head's evidence, concepts and
    rejection reason. With `deleted`, the tombstone a delete writes over that version,
    which carries all of them."""
    tombstoned_at = f"toDateTime({_EXPIRED_AT})" if deleted else "NULL"
    return [
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, status, evidence, concepts, "
        "rejection_reason, redacted_at, redaction_reason, tombstoned_at) VALUES "
        f"('o', 'n', 'a', '-', '-', 'spend', 'semantic', '{json.dumps(ANONYMIZED_VALUE)}', "
        f"'{_MID}', '{ANONYMIZED_SHA}', {version}, 'rejected', '{_EVIDENCE}', {_CONCEPTS!r}, "
        f"'{_REJECTION}', toDateTime({_EXPIRED_AT}), '{stamped}', {tombstoned_at})"
        for table in _TABLES
    ]


def _versions(stamped: str) -> list[str]:
    """`spend`: a version with text, the expiry's version over it, then the live head with
    other text."""
    return [*_spend((_MID, 1, _TEXT)), *_expired(2, stamped), *_spend((_MID, 3, _LIVE))]


def _profile(version: int) -> list[str]:
    """Version `version` of the writer's profile, built from the memory, in both tables."""
    return [
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, source_trace) VALUES "
        f"('o', 'n', '-', '-', '-', '{_PROFILE}', 'profile', '{json.dumps(_TEXT)}', "
        f"'{_PROFILE_ID}', '{sha256_value(_TEXT)}', {version}, 'profile.fold:{_PROFILE}:{_MID}')"
        for table in _TABLES
    ]


async def _held(
    ch: _StatefulLocalCH, table: str, version: int, key: str = "spend"
) -> dict[str, Any]:
    """What `table` holds of `version` of `key`."""
    [row] = await ch.query_all(
        "SELECT value, toStringCutToZero(content_sha256) AS sha, status, evidence, concepts, "
        "rejection_reason, redaction_reason, toUnixTimestamp(redacted_at) AS at "
        f"FROM loom.{table} WHERE memory_key = '{key}' AND version = {version}"
    )
    return dict(row)


def _epoch(at: datetime) -> int:
    """`at` as the store stamps it: UTC, to the second, in epoch seconds."""
    return int(at.replace(tzinfo=UTC, microsecond=0).timestamp())


def _scrubbed(at: datetime) -> dict[str, Any]:
    """The expiry's version once a redaction at `at` scrubbed it: the cleared columns, the
    hash and status it had, the redaction's time and the marker alone."""
    return {
        "value": redaction.REDACTED_VALUE,
        "sha": ANONYMIZED_SHA,
        "status": "rejected",
        "evidence": "",
        "concepts": [],
        "rejection_reason": "",
        "redaction_reason": ANONYMIZED_REASON,
        "at": _epoch(at),
    }


def _redact(version: int) -> MemoryRedactInput:
    return MemoryRedactInput(
        org="o", memory_id=_MID, version=version, reason="pii", redacted_by="admin"
    )


async def _ready(monkeypatch: pytest.MonkeyPatch, stamped: str) -> _StatefulLocalCH:
    """A client that holds `_versions(stamped)`, with memory.redact's other lookups stubbed
    and `spend` read at its live head, version 3."""
    ch = _redact_setup(monkeypatch)
    _head_at(monkeypatch, 3, sha256_value(_LIVE))
    ch.setup += _versions(stamped)
    return ch


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@_EXPIRY_REASONS
async def test_a_redaction_of_an_expirys_version_scrubs_it_and_keeps_the_marker(
    monkeypatch: pytest.MonkeyPatch, stamped: str
) -> None:
    """`memory.redact` of the expiry's version, below the key's live head, answers
    `redacted`. The history's row then holds no evidence, concept or rejection reason, the
    hash and status it had, the call's time, and the marker alone as its reason, without
    the expired write's `expire_reason` after it. The newest version of the key that
    carries the marker is still that version."""
    ch = await _ready(monkeypatch, stamped)
    before = await _held(ch, "memory_versions", 2)
    assert (before["evidence"], before["concepts"], before["rejection_reason"]) == (
        _EVIDENCE,
        _CONCEPTS,
        _REJECTION,
    )
    assert (before["redaction_reason"], before["at"]) == (stamped, _EXPIRED_AT)

    out = await curation.handle_memory_redact(_redact(2))

    assert out.redacted and out.redacted_at is not None
    assert await _held(ch, "memory_versions", 2) == _scrubbed(out.redacted_at)
    [named] = await ch.query_all(_ANONYMIZED_THROUGH, {"anonymized": ANONYMIZED_REASON})
    assert int(named["version"]) == 2


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_version_without_the_marker_takes_the_calls_reason_and_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A redaction of the version below the expiry's stamps it with the call's time and
    `<reason>|<redacted_by>`, and leaves the expiry's version as the expiry wrote it."""
    stamped = f"{ANONYMIZED_REASON}|retention"
    ch = await _ready(monkeypatch, stamped)

    out = await curation.handle_memory_redact(_redact(1))

    assert out.redacted and out.redacted_at is not None
    plain = await _held(ch, "memory_versions", 1)
    assert (plain["value"], plain["redaction_reason"]) == (redaction.REDACTED_VALUE, "pii|admin")
    assert plain["at"] == _epoch(out.redacted_at)
    kept = await _held(ch, "memory_versions", 2)
    assert (kept["redaction_reason"], kept["at"]) == (stamped, _EXPIRED_AT)
    assert (kept["evidence"], kept["rejection_reason"]) == (_EVIDENCE, _REJECTION)


def _under(monkeypatch: pytest.MonkeyPatch, authority: str, copies: list[int]) -> None:
    """The memory authority the store's redaction runs under. Under `postgres` the
    authority's own rows are scrubbed first, stubbed here: it names `copies` as the later
    copies and holds no lease to wait out. Under `clickhouse` the store reads the copies
    itself."""
    if authority != "postgres":
        return
    from server.core import pg
    from server.memory.store import pg_memory

    async def authority_redact(*_a: Any, **_k: Any) -> tuple[list[Any], list[int]]:
        return [], copies

    async def no_wait(*_a: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "wait_out", no_wait)
    monkeypatch.setattr(pg_memory, "redact", authority_redact)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@_EXPIRY_REASONS
async def test_both_version_tables_keep_the_marker_under_either_authority(
    monkeypatch: pytest.MonkeyPatch, authority: str, stamped: str
) -> None:
    """The two mutations of a redaction, on `loom.memory` and `loom.memory_versions`, as
    each authority sends them (`_under`). One mutation stamps the expiry's version and a
    profile version built from the memory: the first takes the redaction's time and the
    marker alone, the second the call's reason and actor, as a version without the marker
    does. The live head is left as written."""
    _under(monkeypatch, authority, copies=[])
    ch = _StatefulLocalCH(*(ddl(t) for t in _TABLES), *_versions(stamped), *_profile(4))
    for version in (2, 1):
        await redaction.redact_versions(
            _KEY,
            _MID,
            version,
            when=_REDACTED_AT,
            reason_blob="pii|admin",
            head=(_MID, 3),
            profiles=[],
            ch=ch,
        )
    at = _epoch(_REDACTED_AT)
    for table in _TABLES:
        assert await _held(ch, table, 2) == _scrubbed(_REDACTED_AT), table
        for version, key in ((1, "spend"), (4, _PROFILE)):
            plain = await _held(ch, table, version, key)
            assert (plain["value"], plain["redaction_reason"], plain["at"]) == (
                redaction.REDACTED_VALUE,
                "pii|admin",
                at,
            ), (table, key)
        head = await _held(ch, table, 3)
        assert (head["value"], head["redaction_reason"], head["at"]) == (
            json.dumps(_LIVE),
            "",
            None,
        ), table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_deletes_tombstone_of_the_expirys_version_is_scrubbed_with_it(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A delete after the expiry writes a tombstone that carries the expiry's version,
    its stamp and rejection reason included, and leaves the key no live head. A redaction
    of the expiry's version clears the tombstone's evidence, concepts and rejection reason
    with it, in both tables. The named version takes the call's time and the marker alone.
    So does the tombstone under ClickHouse; under Postgres a copy already stamped keeps
    its first time and reason."""
    stamped = f"{ANONYMIZED_REASON}|retention"
    _under(monkeypatch, authority, copies=[3])
    ch = _StatefulLocalCH(
        *(ddl(t) for t in _TABLES),
        *_spend((_MID, 1, _TEXT)),
        *_expired(2, stamped),
        *_expired(3, stamped, deleted=True),
    )

    copies = await redaction.redact_versions(
        _KEY,
        _MID,
        2,
        when=_REDACTED_AT,
        reason_blob="pii|admin",
        head=None,
        profiles=[],
        ch=ch,
    )

    assert copies == [3]
    named = _scrubbed(_REDACTED_AT)
    first = {**named, "redaction_reason": stamped, "at": _EXPIRED_AT}
    for table in _TABLES:
        assert await _held(ch, table, 2) == named, table
        assert await _held(ch, table, 3) == (first if authority == "postgres" else named), table


@pytest.mark.parametrize("reason", [ANONYMIZED_REASON, f"{ANONYMIZED_REASON}|x"])
def test_a_callers_reason_may_not_start_with_the_expirys_marker(reason: str) -> None:
    with pytest.raises(ValidationError, match="may not start with 'expired:anonymize'"):
        MemoryRedactInput(org="o", memory_id=_MID, version=2, reason=reason)


def test_a_callers_reason_may_be_a_word_the_marker_starts_with() -> None:
    assert MemoryRedactInput(org="o", memory_id=_MID, version=2, reason="expired").reason == (
        "expired"
    )
