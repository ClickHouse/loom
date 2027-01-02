"""A subject revocation reaches each stored handle that is its subject in another case,
both folded as ClickHouse's `lowerUTF8` folds them, on clickhouse-local against the real
table: Python's `str.lower` keeps a few capitals `lowerUTF8` lowers (U+A7DC), so a handle
holding one, or its lower case, is the subject in another case too. A token carries its
handle as stored and the token check reads a revocation by exact subject, so a handle the
read leaves out keeps its tokens."""

from __future__ import annotations

import sys
import unicodedata
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import subject_revocation
from server.core.ascii_case import lower_utf8, sigma_settled
from server.core.errors import ValidationError
from server.memory.app import labels
from server.memory.domain.labels import Claims, LabelSet, principal_of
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


# A letter this Python reads as cased and `lowerUTF8` as uncased, so the two lower a capital
# sigma after it to different sigmas (`ascii_case._RECASED`), and a mark casing ignores in
# this Python's data and not in the binary's.
RECASED_LETTER, RECASED_MARK = "\u0295", "\U0001171e"
# That letter, then a capital sigma, the sigma that ends a word, and the one within it.
CAPITAL, FINAL, WITHIN = (RECASED_LETTER + sigma for sigma in "\u03a3\u03c2\u03c3")


def _assert_sigmas_apart() -> None:
    """Fails once Python and `lowerUTF8` lower a capital sigma after `RECASED_LETTER`, or
    after a letter and `RECASED_MARK`, to the same sigma: a test that relies on their
    picking different sigmas there would pass with either fold, and `ascii_case._RECASED`
    names a character the two now read alike, which it drops."""
    words = [f"{RECASED_LETTER}\u03a3", f"a{RECASED_MARK}\u03a3"]
    assert [w.lower()[-1] for w in words] == ["\u03c2", "\u03c2"], [w.lower() for w in words]
    low = run([], "SELECT lowerUTF8(arrayJoin({ws:Array(String)})) AS low", {"ws": words})
    assert [r["low"][-1] for r in low] == ["\u03c3", "\u03c3"], low


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("subject", "reached"),
    [
        # Python lowers the subject to `FINAL` and `lowerUTF8` to `WITHIN`: both are reached.
        (CAPITAL, [CAPITAL, FINAL, WITHIN]),
        # One fold of the subject, which `lowerUTF8` lowers the stored capital to.
        (WITHIN, [WITHIN, CAPITAL]),
        # One fold of the subject, which Python lowers the stored capital to and `lowerUTF8`
        # does not: ClickHouse reads that handle as `WITHIN` and leaves it out, where the
        # Postgres read keeps it (`test_auth_aliases.py`).
        (FINAL, [FINAL]),
    ],
)
async def test_a_revocation_reaches_each_handle_either_fold_reads_where_the_sigmas_differ(
    monkeypatch: pytest.MonkeyPatch, subject: str, reached: list[str]
) -> None:
    """Fails when a subject revocation leaves out a stored handle that `lowerUTF8` lowers
    to the subject's `lowerUTF8` or to its `str.lower()`, where the two pick different
    sigmas for a capital sigma after a letter that Python reads as cased and `lowerUTF8`
    does not. The statement binds both, so it reaches every handle a statement that bound
    the subject's `str.lower()` alone reached, and fails closed. It reads a handle's own
    sigma as `lowerUTF8` lowers it, so for the subject `FINAL` it leaves out the stored
    `CAPITAL`, which Python lowers to the subject. The name's one handle
    (`aliases.account_handle`) is the first whose `str.lower()` is the name's."""
    from server.auth import aliases

    _assert_sigmas_apart()
    stored = [WITHIN, FINAL, CAPITAL, f"{RECASED_LETTER}a"]
    client = LocalCH(ddl("namespaces"), _accounts(*stored))
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    recorded: list[list[str]] = []

    async def revoke_spellings(org: str, subjects: list[str], **_: Any) -> list[Any]:
        recorded.append(list(subjects))
        return []

    monkeypatch.setattr(subject_revocation, "revoke_spellings", revoke_spellings)
    await subject_revocation.revoke_in_org(ORG, subject, by="admin:ops")
    assert recorded == [reached]
    assert await aliases.account_handle(ORG, subject) == next(
        h for h in sorted(reached) if h.lower() == subject.lower()
    )


# A code point's UTF-8 bytes, as ClickHouse builds a character from its number (`cp`).
_CHARACTER = """
     multiIf(cp < 0x80, char(cp), cp < 0x800, char(0xC0 + intDiv(cp, 64), 0x80 + modulo(cp, 64)),
             cp < 0x10000, char(0xE0 + intDiv(cp, 4096), 0x80 + modulo(intDiv(cp, 64), 64),
                                0x80 + modulo(cp, 64)),
             char(0xF0 + intDiv(cp, 262144), 0x80 + modulo(intDiv(cp, 4096), 64),
                  0x80 + modulo(intDiv(cp, 64), 64), 0x80 + modulo(cp, 64))) AS c"""
# Each code point past ASCII that `lowerUTF8` changes, but the surrogates, which UTF-8 does
# not encode, with what `lowerUTF8` lowers it to.
_LOWERED_CODE_POINTS = f"""
WITH number AS cp, {_CHARACTER}
SELECT cp, lowerUTF8(c) AS low FROM numbers(128, 1114112 - 128)
WHERE NOT (cp BETWEEN 0xD800 AND 0xDFFF) AND low != c
"""
# For each code point from 1 but the surrogates, in order, the sigma `lowerUTF8` lowers `Σ`
# to beside it in four words: `aΣ`, the character, `b`; `a`, the character, `Σ`; the
# character, `Σ`; `aΣ`, the character. Four characters a code point, in one string.
_SIGMAS_BESIDE = f"""
SELECT arrayStringConcat(arrayMap(p -> p.2, arraySort(groupArray((cp, sigmas))))) AS sigmas
FROM (
    WITH number AS cp, {_CHARACTER}
    SELECT cp, concat(
        substringUTF8(lowerUTF8(concat('aΣ', c, 'b')), 2, 1),
        substringUTF8(lowerUTF8(concat('a', c, 'Σ')), -1),
        substringUTF8(lowerUTF8(concat(c, 'Σ')), -1),
        substringUTF8(lowerUTF8(concat('aΣ', c)), 2, 1)) AS sigmas
    FROM numbers(1, 1114111) WHERE NOT (cp BETWEEN 0xD800 AND 0xDFFF)
)
"""


def test_the_fold_in_python_lowers_each_code_point_as_lower_utf8_does() -> None:
    """Fails when `ascii_case.lower_utf8` lowers a code point otherwise than the binary's
    `lowerUTF8`: the Postgres head's read of a name's handles folds with it, so it reaches
    the handles the ClickHouse statement reaches only while the two agree. A ClickHouse
    whose Unicode data lowers a capital this Python and `_NEWER_LOWER` keep fails here,
    naming the code point and what `lowerUTF8` lowers it to: the entry to add."""
    lowered = {int(r["cp"]): r["low"] for r in run([], _LOWERED_CODE_POINTS)}
    assert lowered[ord(NEWER_CAPITAL)] == NEWER_CAPITAL_LOWERED
    apart = [
        (hex(cp), ascii(lowered.get(cp, chr(cp))), ascii(lower_utf8(chr(cp))))
        for cp in range(0x80, sys.maxunicode + 1)
        if not 0xD800 <= cp <= 0xDFFF and lower_utf8(chr(cp)) != lowered.get(cp, chr(cp))
    ]
    assert apart == [], "(code point, lowerUTF8, lower_utf8): " + repr(apart)


def test_a_capital_sigma_is_lowered_as_lower_utf8_lowers_it_where_it_is_settled() -> None:
    """Fails when `lower_utf8` lowers a capital sigma to another sigma than the binary's
    `lowerUTF8` beside a character this Python assigns, but those of
    `ascii_case._RECASED`, or in a word of several letters: which sigma it takes turns on
    the cased letters around it, past the characters casing ignores. A character this
    Python does not assign, or a recased one, makes the word unsettled
    (`sigma_settled`), and the Postgres head's read keeps a handle in either sigma form
    there. Words: those around each assigned code point, and Greek words with a final
    sigma, a space, a dotted capital I and a combining mark."""
    _assert_sigmas_apart()
    (row,) = run([], _SIGMAS_BESIDE)
    sigmas = row["sigmas"]
    points = [cp for cp in range(1, sys.maxunicode + 1) if not 0xD800 <= cp <= 0xDFFF]
    assert len(sigmas) == 4 * len(points)
    apart = []
    for i, cp in enumerate(points):
        c = chr(cp)
        if unicodedata.category(c) == "Cn":
            assert not sigma_settled(f"{c}\u03a3")
            continue
        words = (f"a\u03a3{c}b", f"a{c}\u03a3", f"{c}\u03a3", f"a\u03a3{c}")
        mine = "".join(lower_utf8(w)[at] for w, at in zip(words, (1, -1, -1, 1), strict=True))
        if mine != sigmas[4 * i : 4 * i + 4]:
            apart.append((hex(cp), sigma_settled(words[0])))
    assert apart == [(hex(ord(RECASED_LETTER)), False), (hex(ord(RECASED_MARK)), False)], apart
    words = ["\u039f\u0394\u039f\u03a3", "a\u03a3 b", "\u0130\u03a3", "\u03a3\u03a3"]
    words += ["\u0391\u03a3\u0301", "\u0391\u03a3\u0301\u0392", "A\u03a3@X.IO"]
    got = run(
        [],
        "SELECT w, lowerUTF8(w) AS low FROM (SELECT arrayJoin({ws:Array(String)}) AS w)",
        {"ws": words},
    )
    assert [(r["w"], r["low"]) for r in got] == [(w, lower_utf8(w)) for w in words]
    assert all(sigma_settled(w) for w in words)


@pytest.mark.asyncio
async def test_a_person_entry_write_reads_the_handle_as_python_lowers_a_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a write labelled for the person U+019B `ee` is filed under, or refused
    for, the one stored account U+A7DC `Ee`, which `lowerUTF8` reads as that name in
    another case and `str.lower` of Python 3.12 does not: the write's callers compare a
    handle and label by `str.lower`, so `account_handle` answers only a handle whose
    `str.lower()` is the name's. The write is filed under the name as the entry spells
    it, the request's own spelling of it is accepted and the account's is refused, as
    before the revocation read folded both sides. A write for the person U+A7DC `ee` is
    filed under that account."""
    assert_folds_apart()
    name, stored = STORED[0], STORED[1]
    client = LocalCH(ddl("namespaces"), _accounts(stored))
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    op = SimpleNamespace(name="memory.set")
    writer = principal_of(Claims("sa:x", token_id="jti-x", is_service_account=True))
    ctx = labels.WriteContext(ORG, "c", op, None, writer, "")  # type: ignore[arg-type]
    entry = LabelSet((f"user:{name}/sa:x",), (), "bot", "agent")
    assert entry.person == name
    for requested in ("", "-", name, name.upper()):
        assert await labels.person_user(ctx, entry, requested) == name, requested
    with pytest.raises(ValidationError) as refused:
        await labels.person_user(ctx, entry, stored)
    assert refused.value.extra == {"reason": "person_entry_user"}
    own = LabelSet((f"user:{stored.lower()}/sa:x",), (), "bot", "agent")
    assert await labels.person_user(ctx, own, "") == stored
