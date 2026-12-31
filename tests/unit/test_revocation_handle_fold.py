"""A subject revocation reaches each stored handle that is its subject in another case,
both folded as ClickHouse's `lowerUTF8` folds them, on clickhouse-local against the real
table: Python's `str.lower` keeps a few capitals `lowerUTF8` lowers (U+A7DC), so a handle
holding one, or its lower case, is the subject in another case too. A token carries its
handle as stored and the token check reads a revocation by exact subject, so a handle the
read leaves out keeps its tokens."""

from __future__ import annotations

import sys
from typing import Any

import pytest

from server.auth import subject_revocation
from server.core.ascii_case import lower_utf8
from tests.unit.clickhouse_local import (
    CLICKHOUSE,
    NEWER_CAPITAL,
    NEWER_CAPITAL_LOWERED,
    LocalCH,
    assert_folds_apart,
    ddl,
    run,
)

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG = "acme"
# Two stored handles of one name in sort order: its lower case, and a case of it whose
# first letter is the capital Python keeps.
STORED = [f"{NEWER_CAPITAL_LOWERED}ee", f"{NEWER_CAPITAL}Ee"]


def _accounts(*handles: str) -> str:
    """An active account of `ORG` for each of `handles`, with no address: no pair of handle
    and address holds it, so only the read of the stored handles reaches it."""
    values = ", ".join(
        f"('{ORG}', 'ns-{i}', '{h}', '', 'argon2-hash', 1, now(), now())"
        for i, h in enumerate(handles)
    )
    return (
        "INSERT INTO loom.namespaces (org, namespace, owner_email, contact_email,"
        f" password_hash, active, created_at, updated_at) VALUES {values}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "subject",
    [
        f"{NEWER_CAPITAL_LOWERED}EE",  # the lower case of the capital
        f"{NEWER_CAPITAL}EE",  # the capital itself, which Python keeps
    ],
)
async def test_a_revocation_reaches_each_handle_its_subject_is_with_a_capital_python_keeps(
    monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    """Fails when a subject revocation leaves out a stored handle that is its subject in
    another case by a capital Python keeps and `lowerUTF8` lowers, or by that capital's
    lower case: the statement folds the stored handle with `lowerUTF8` and the name with
    `str.lower`, or Python then drops what the statement found. The subject and each
    handle, as stored and sorted, are revoked; a handle that is another name is not."""
    assert_folds_apart()
    other = f"{NEWER_CAPITAL}ea"
    client = LocalCH(ddl("namespaces"), _accounts(other, *reversed(STORED)))
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    recorded: list[list[str]] = []

    async def revoke_spellings(org: str, subjects: list[str], **_: Any) -> list[Any]:
        assert org == ORG
        recorded.append(list(subjects))
        return []

    monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
    await subject_revocation.revoke_in_org(ORG, subject, by="admin:ops")
    assert recorded == [[subject, *STORED]]


# Each code point past ASCII that `lowerUTF8` changes, but the surrogates, which UTF-8 does
# not encode, built from its UTF-8 bytes, with what `lowerUTF8` lowers it to.
_LOWERED_CODE_POINTS = """
WITH number AS cp,
     multiIf(cp < 0x800, char(0xC0 + intDiv(cp, 64), 0x80 + modulo(cp, 64)),
             cp < 0x10000, char(0xE0 + intDiv(cp, 4096), 0x80 + modulo(intDiv(cp, 64), 64),
                                0x80 + modulo(cp, 64)),
             char(0xF0 + intDiv(cp, 262144), 0x80 + modulo(intDiv(cp, 4096), 64),
                  0x80 + modulo(intDiv(cp, 64), 64), 0x80 + modulo(cp, 64))) AS c
SELECT cp, lowerUTF8(c) AS low FROM numbers(128, 1114112 - 128)
WHERE NOT (cp BETWEEN 0xD800 AND 0xDFFF) AND low != c
"""


def test_the_fold_in_python_lowers_each_code_point_as_lower_utf8_does() -> None:
    """Fails when `ascii_case.lower_utf8` lowers a code point otherwise than the binary's
    `lowerUTF8`: the Postgres head's read of a name's handles folds with it, so it reaches
    the handles the ClickHouse statement reaches only while the two agree. A ClickHouse
    whose Unicode data lowers a capital this Python and `_NEWER_LOWER` keep fails here."""
    lowered = {int(r["cp"]): r["low"] for r in run([], _LOWERED_CODE_POINTS)}
    assert lowered[ord(NEWER_CAPITAL)] == NEWER_CAPITAL_LOWERED
    apart = [
        hex(cp)
        for cp in range(0x80, sys.maxunicode + 1)
        if not 0xD800 <= cp <= 0xDFFF and lower_utf8(chr(cp)) != lowered.get(cp, chr(cp))
    ]
    assert apart == []
