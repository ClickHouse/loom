"""memory.redact of a version an `anonymize` expiry wrote keeps the reason the expiry stamped.

An `anonymize` expiry writes a version whose `redaction_reason` starts with
`expired:anonymize`, followed by `|<expire_reason>` when the expired write gave one. A
copy of that version (a delete's tombstone, a later version of a profile) carries the
stamp, and each can hold the columns a redaction clears. A redaction of the expiry's version,
once it is no longer the key's live head, clears them on that version and on each row it
chooses whose stored reason starts with the marker, stamps those rows with the call's time
and leaves their stored reason whole, in `loom.memory` and `loom.memory_versions`, under
either memory authority. A repeat stamps them with its own time. A version without the
marker takes the call's reason and actor, and a copy without it that a redaction already
scrubbed keeps its first time and reason. A caller's `reason` may not start with the
marker. The cases that run a statement use clickhouse-local and skip without the binary.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.core import label_scope
from server.core.hashing import sha256_value
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_crud import MemoryRedactInput
from server.memory.app import curation
from server.memory.domain.expire_reasons import (
    ANONYMIZED_REASON,
    ANONYMIZED_SHA,
    ANONYMIZED_VALUE,
)
from server.memory.store import past_time, redaction
from tests.unit.clickhouse_local import CLICKHOUSE, ddl
from tests.unit.test_profile_redaction import _redact_setup, _StatefulLocalCH
from tests.unit.test_redact_derived_facts import _LIVE, _MID, _TEXT, _head_at, _spend

_TABLES = ("memory", "memory_versions")
_KEY = ("o", "n", "a", "-", "-", "spend")
# The writer's profile, one version of which a model built from the memory.
_PROFILE = "structured_profile"
_PROFILE_ID = "00000000-0000-0000-0000-0000000000f1"
# The columns a redaction clears, as a version an expiry stamped can hold them.
_EVIDENCE = "said: a Trek bike"
_CONCEPTS = ["bikes"]
_REJECTION = "wrong: it was a Giant"
# When the expiry ran, in epoch seconds, and the times of two redactions at the store.
_EXPIRED_AT = 1700000000
_REDACTED_AT = datetime(2026, 1, 1)
_AGAIN_AT = datetime(2026, 1, 2)
# The time, in epoch seconds, and the reason of a redaction made before the cases'.
_FIRST_AT = 1700003600
_FIRST_REASON = "first|admin"
# The two reasons an expiry stamps: the marker alone, and with the write's `expire_reason`.
_EXPIRY_REASONS = pytest.mark.parametrize(
    "stamped", [ANONYMIZED_REASON, f"{ANONYMIZED_REASON}|retention"], ids=["bare", "with-reason"]
)
_AUTHORITIES = pytest.mark.parametrize("authority", ["clickhouse", "postgres"])


def _expired(
    version: int, stamped: str, *, rejected: bool = True, deleted: bool = False
) -> list[str]:
    """Version `version` of `spend` stamped by an `anonymize` expiry, in the table of
    heads and in the history: the marker value and its hash, the expiry's time, the reason
    `stamped` and the columns a redaction clears, with the rejection reason of a `rejected`
    head or with none over an active one. With `deleted`, the tombstone a delete writes
    over that version, which carries all of them."""
    status, rejection = ("rejected", _REJECTION) if rejected else ("active", "")
    tombstoned_at = f"toDateTime({_EXPIRED_AT})" if deleted else "NULL"
    return [
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, status, evidence, concepts, "
        "rejection_reason, redacted_at, redaction_reason, tombstoned_at) VALUES "
        f"('o', 'n', 'a', '-', '-', 'spend', 'semantic', '{json.dumps(ANONYMIZED_VALUE)}', "
        f"'{_MID}', '{ANONYMIZED_SHA}', {version}, '{status}', '{_EVIDENCE}', {_CONCEPTS!r}, "
        f"'{rejection}', toDateTime({_EXPIRED_AT}), '{stamped}', {tombstoned_at})"
        for table in _TABLES
    ]


def _scrubbed_before(version: int) -> list[str]:
    """Version `version` of `spend`, a copy of the expiry's version (its hash) without the
    marker: an earlier redaction cleared it and stamped it with `_FIRST_AT` and
    `_FIRST_REASON`."""
    return [
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, redacted_at, "
        "redaction_reason) VALUES "
        f"('o', 'n', 'a', '-', '-', 'spend', 'semantic', '{redaction.REDACTED_VALUE}', "
        f"'{_MID}', '{ANONYMIZED_SHA}', {version}, toDateTime({_FIRST_AT}), '{_FIRST_REASON}')"
        for table in _TABLES
    ]


def _versions(stamped: str) -> list[str]:
    """`spend`: a version with text, the expiry's version over it, then the live head with
    other text."""
    return [*_spend((_MID, 1, _TEXT)), *_expired(2, stamped), *_spend((_MID, 3, _LIVE))]


def _profile(version: int, stamped: str = "") -> list[str]:
    """Version `version` of the writer's profile, built from the memory, in both tables.
    With `stamped`, stamped by an `anonymize` expiry: the marker value and its hash, the
    expiry's time and that reason. Either holds the columns a redaction clears."""
    value, sha, at = (
        (ANONYMIZED_VALUE, ANONYMIZED_SHA, f"toDateTime({_EXPIRED_AT})")
        if stamped
        else (_TEXT, sha256_value(_TEXT), "NULL")
    )
    return [
        f"INSERT INTO loom.{table} (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, memory_id, content_sha256, version, evidence, concepts, "
        "redacted_at, redaction_reason, source_trace) VALUES "
        f"('o', 'n', '-', '-', '-', '{_PROFILE}', 'profile', '{json.dumps(value)}', "
        f"'{_PROFILE_ID}', '{sha}', {version}, '{_EVIDENCE}', {_CONCEPTS!r}, {at}, "
        f"'{stamped}', 'profile.fold:{_PROFILE}:{_MID}')"
        for table in _TABLES
    ]


async def _held(ch: _StatefulLocalCH, table: str) -> dict[int, dict[str, Any]]:
    """What `table` holds of each version of the memory and of the profile built from it,
    by version."""
    rows = await ch.query_all(
        "SELECT version, value, toStringCutToZero(content_sha256) AS sha, status, evidence, "
        "concepts, rejection_reason, redaction_reason, toUnixTimestamp(redacted_at) AS at "
        f"FROM loom.{table} WHERE memory_id IN ('{_MID}', '{_PROFILE_ID}')"
    )
    held = {int(r["version"]): {k: v for k, v in r.items() if k != "version"} for r in rows}
    assert len(held) == len(rows), table
    return held


def _epoch(at: datetime) -> int:
    """`at` as the store stamps it: UTC, to the second, in epoch seconds."""
    return int(at.replace(tzinfo=UTC, microsecond=0).timestamp())


def _scrubbed(at: datetime, reason: str, *, status: str = "rejected") -> dict[str, Any]:
    """A version an expiry stamped with `reason` once a redaction at `at` scrubbed it: the
    columns a redaction clears cleared, the hash and status it had, the redaction's time
    and the stored reason, whole."""
    return {
        "value": redaction.REDACTED_VALUE,
        "sha": ANONYMIZED_SHA,
        "status": status,
        "evidence": "",
        "concepts": [],
        "rejection_reason": "",
        "redaction_reason": reason,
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
async def test_a_redaction_of_an_expirys_version_scrubs_it_and_keeps_its_reason(
    monkeypatch: pytest.MonkeyPatch, stamped: str
) -> None:
    """`memory.redact` of the expiry's version, below the key's live head, answers
    `redacted`. The history's row then holds the columns a redaction clears cleared, the
    hash and status it had, the call's time, and the reason the expiry stamped, whole: the
    stored reason still starts with the marker."""
    ch = await _ready(monkeypatch, stamped)
    before = (await _held(ch, "memory_versions"))[2]
    assert (before["evidence"], before["concepts"], before["rejection_reason"]) == (
        _EVIDENCE,
        _CONCEPTS,
        _REJECTION,
    )
    assert (before["redaction_reason"], before["at"]) == (stamped, _EXPIRED_AT)

    out = await curation.handle_memory_redact(_redact(2))

    assert out.redacted and out.redacted_at is not None
    assert (await _held(ch, "memory_versions"))[2] == _scrubbed(out.redacted_at, stamped)
    # The key's bounds as a read of its history takes them (`past_time._BOUNDS_SQL`).
    label = await label_scope.scope("o", ["n"])
    bounds, _ = await past_time._bounds(
        ch, "o", "n", [_KEY[2:]], 3, WHOLE_NAMESPACE, label=label, kept=None
    )
    marked = bounds[_KEY[2:]]["n"]
    assert marked.anonymized_through == 2
    assert _epoch(datetime.fromisoformat(str(marked.anonymized_at))) == _epoch(out.redacted_at)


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
    held = await _held(ch, "memory_versions")
    plain, kept = held[1], held[2]
    assert (plain["value"], plain["redaction_reason"]) == (redaction.REDACTED_VALUE, "pii|admin")
    assert plain["at"] == _epoch(out.redacted_at)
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


async def _redact_versions(
    ch: _StatefulLocalCH,
    version: int,
    *,
    head: tuple[str, int] | None,
    when: datetime = _REDACTED_AT,
    reason_blob: str = "pii|admin",
) -> list[int]:
    """The store's redaction of `version` of `spend`, whose live head is `head`; the later
    copies it names."""
    return await redaction.redact_versions(
        _KEY, _MID, version, when=when, reason_blob=reason_blob, head=head, profiles=[], ch=ch
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@_AUTHORITIES
@_EXPIRY_REASONS
async def test_both_version_tables_keep_the_stored_reason_under_either_authority(
    monkeypatch: pytest.MonkeyPatch, authority: str, stamped: str
) -> None:
    """The two mutations of a redaction, on `loom.memory` and `loom.memory_versions`, as
    each authority sends them (`_under`). One mutation stamps the expiry's version and a
    profile version built from the memory: the first takes the redaction's time and keeps
    its stored reason whole, the second takes the call's reason and actor, as a version
    without the marker does. The live head is left as written."""
    _under(monkeypatch, authority, copies=[])
    ch = _StatefulLocalCH(*(ddl(t) for t in _TABLES), *_versions(stamped), *_profile(4))
    for version in (2, 1):
        await _redact_versions(ch, version, head=(_MID, 3))
    at = _epoch(_REDACTED_AT)
    for table in _TABLES:
        held = await _held(ch, table)
        assert held[2] == _scrubbed(_REDACTED_AT, stamped), table
        for version in (1, 4):
            plain = held[version]
            assert (plain["value"], plain["redaction_reason"], plain["at"]) == (
                redaction.REDACTED_VALUE,
                "pii|admin",
                at,
            ), (table, version)
        head = held[3]
        assert (head["value"], head["redaction_reason"], head["at"]) == (
            json.dumps(_LIVE),
            "",
            None,
        ), table


def _deleted_after_expiry(stamped: str, *, rejected: bool) -> list[str]:
    """`spend` with no live head: the expiry's version over a head that was `rejected` or
    active, the tombstone a delete wrote over it, which carries its stamp, and a later copy
    without the marker that a redaction already scrubbed (`_scrubbed_before`)."""
    return [
        *_expired(2, stamped, rejected=rejected),
        *_expired(3, stamped, rejected=rejected, deleted=True),
        *_scrubbed_before(4),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@_AUTHORITIES
@pytest.mark.parametrize("rejected", [False, True], ids=["active", "rejected"])
@_EXPIRY_REASONS
async def test_a_deletes_tombstone_of_the_expirys_version_is_scrubbed_with_it(
    monkeypatch: pytest.MonkeyPatch, authority: str, rejected: bool, stamped: str
) -> None:
    """A delete after the expiry writes a tombstone that carries the expiry's version, its
    stamp included, and leaves the key no live head. A redaction of the expiry's version
    clears the columns a redaction clears on the tombstone too, in both tables, whether
    the expired head was rejected or active. Both rows take the call's time and keep their
    stored reason whole, under either authority. The copy without the marker that a
    redaction already scrubbed keeps its first time and reason."""
    _under(monkeypatch, authority, copies=[3, 4])
    ch = _StatefulLocalCH(
        *(ddl(t) for t in _TABLES), *_deleted_after_expiry(stamped, rejected=rejected)
    )

    copies = await _redact_versions(ch, 2, head=None)

    assert copies == [3, 4]
    scrubbed = _scrubbed(_REDACTED_AT, stamped, status="rejected" if rejected else "active")
    for table in _TABLES:
        held = await _held(ch, table)
        assert held[2] == scrubbed, table
        assert held[3] == scrubbed, table
        assert (held[4]["redaction_reason"], held[4]["at"]) == (_FIRST_REASON, _FIRST_AT), table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@_AUTHORITIES
async def test_a_repeat_stamps_the_expirys_version_and_its_tombstone_with_its_own_time(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A second redaction of the expiry's version, at a later time and with another
    reason, stamps that version and its tombstone with its own time and leaves their stored
    reason whole, in both tables, under either authority. The copy without the marker
    keeps its first time and reason."""
    stamped = f"{ANONYMIZED_REASON}|retention"
    _under(monkeypatch, authority, copies=[3, 4])
    ch = _StatefulLocalCH(
        *(ddl(t) for t in _TABLES), *_deleted_after_expiry(stamped, rejected=False)
    )

    await _redact_versions(ch, 2, head=None)
    await _redact_versions(ch, 2, head=None, when=_AGAIN_AT, reason_blob="again|admin")

    again = _scrubbed(_AGAIN_AT, stamped, status="active")
    for table in _TABLES:
        held = await _held(ch, table)
        assert held[2] == again, table
        assert held[3] == again, table
        assert (held[4]["redaction_reason"], held[4]["at"]) == (_FIRST_REASON, _FIRST_AT), table


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@_AUTHORITIES
async def test_a_profile_version_an_expiry_stamped_is_scrubbed_with_the_memory(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """A version of the writer's profile built from the memory, which an expiry stamped,
    holds the columns a redaction clears. A redaction of a version of the memory clears
    them, in both tables, stamps the profile version with the call's time and leaves its
    stored reason whole, under either authority."""
    stamped = f"{ANONYMIZED_REASON}|retention"
    _under(monkeypatch, authority, copies=[])
    ch = _StatefulLocalCH(
        *(ddl(t) for t in _TABLES),
        *_spend((_MID, 1, _TEXT), (_MID, 3, _LIVE)),
        *_profile(4, stamped),
    )

    await _redact_versions(ch, 1, head=(_MID, 3))

    for table in _TABLES:
        held = await _held(ch, table)
        assert held[4] == _scrubbed(_REDACTED_AT, stamped, status="active"), table
        assert (held[1]["value"], held[1]["redaction_reason"]) == (
            redaction.REDACTED_VALUE,
            "pii|admin",
        ), table


def test_each_stamp_keeps_a_stored_reason_that_starts_with_the_marker() -> None:
    """The reason both stamps assign is the row's stored one where it starts with the
    marker, bound as a parameter, and the call's on any other row. A row whose stored
    reason starts with the marker is among the rows a redaction has yet to scrub, and
    among those the stamp under Postgres stamps anew."""
    marked = "startsWith(redaction_reason, {anonymized:String})"
    reason = f"if({marked}, redaction_reason, {{rb:String}})"
    assert redaction._MARK_REDACTED.endswith(f", redaction_reason = {reason}")
    assert redaction._MARK_FIRST_REDACTED.endswith(f", {reason}, redaction_reason)")
    assert redaction._UNSCRUBBED == f"(redacted_at IS NULL OR rejection_reason != '' OR {marked})"
    assert redaction._STAMPS_ANEW.endswith(f" OR {marked}")


@pytest.mark.parametrize("reason", [ANONYMIZED_REASON, f"{ANONYMIZED_REASON}|x"])
def test_a_callers_reason_may_not_start_with_the_expirys_marker(reason: str) -> None:
    with pytest.raises(ValidationError, match="may not start with 'expired:anonymize'"):
        MemoryRedactInput(org="o", memory_id=_MID, version=2, reason=reason)


def test_a_callers_reason_may_be_a_word_the_marker_starts_with() -> None:
    assert MemoryRedactInput(org="o", memory_id=_MID, version=2, reason="expired").reason == (
        "expired"
    )
