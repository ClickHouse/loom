"""One person is one principal — a login handle and its
contact email read as one subject in the grant reads, and a new human grant
is written under the login handle. `grants.list`'s one row per person is in
test_grants_list_pages.py."""

from __future__ import annotations

import asyncio
import functools
import itertools
import re
import threading
import time
import unicodedata
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.auth import aliases as al
from server.auth import fail_closed
from server.core import ascii_case
from server.core.ascii_case import ascii_lower
from tests.unit.ch_fake import RecordingCH


def _ch(rows):
    ch = AsyncMock()
    ch.query_all.return_value = rows
    return ch


@pytest.fixture(autouse=True)
def _clear_cache():
    al._CACHE.clear()
    yield
    al._CACHE.clear()


@pytest.mark.asyncio
async def test_aliases_pair_the_login_handle_with_its_contact_email() -> None:
    ch = _ch([{"owner_email": "jdoe", "contact_email": "avery@example.com"}])
    assert await al.subject_aliases("acme", "jdoe", ch=ch) == ["jdoe", "avery@example.com"]
    al._CACHE.clear()
    assert await al.subject_aliases("acme", "Avery@Example.com", ch=ch) == [
        "Avery@Example.com",
        "jdoe",
    ]


@pytest.mark.asyncio
async def test_service_accounts_wildcards_and_untied_subjects_stand_alone() -> None:
    ch = _ch([])
    assert await al.subject_aliases("acme", "sa:clickgap-1", ch=ch) == ["sa:clickgap-1"]
    assert await al.subject_aliases("acme", "*", ch=ch) == ["*"]
    assert await al.subject_aliases("acme", "nobody@example.com", ch=ch) == ["nobody@example.com"]
    ch.query_all.assert_awaited_once()  # the two non-human subjects never read


@pytest.mark.asyncio
async def test_a_failed_read_leaves_the_subject_alone_and_is_not_cached() -> None:
    ch = AsyncMock()
    ch.query_all.side_effect = RuntimeError("down")
    assert await al.subject_aliases("acme", "jdoe", ch=ch) == ["jdoe"]
    assert ("acme", "jdoe") not in al._CACHE


@pytest.mark.asyncio
async def test_under_postgres_spellings_read_on_the_caller_s_connection(monkeypatch) -> None:
    """A caller inside a transaction passes its connection: the read takes no second
    pooled connection, and a subject no row can hold sends nothing."""
    from server.core import pg

    class Conn:
        def __init__(self) -> None:
            self.sent: list[tuple[Any, ...]] = []

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, str]]:
            assert "FROM loom.namespaces" in sql
            self.sent.append(args)
            return [{"owner_email": "jdoe", "contact_email": "Avery@Example.com"}]

    async def pooled(*_: Any) -> list[Any]:
        raise AssertionError("a second pooled connection")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", pooled)
    conn = Conn()
    assert await al.spellings("acme", "jdoe", conn=conn) == ["jdoe", "Avery@Example.com"]
    assert await al.spellings("acme", "jd\x00oe", conn=conn) == ["jd\x00oe"]
    assert conn.sent == [("acme", "jdoe")]


def _answered(accounts: list[dict[str, str]], sql: str, subject: str) -> list[dict[str, str]]:
    """What a store holding `accounts` answers a tie statement about `subject`: the
    accounts whose handle or address it is in any case, each pair once under `DISTINCT`,
    and no more rows than the statement's `LIMIT`."""
    low = subject.lower()
    named = [a for a in accounts if low in (a["owner_email"].lower(), a["contact_email"].lower())]
    if "SELECT DISTINCT" in sql:
        named = [dict(pair) for pair in dict.fromkeys(tuple(a.items()) for a in named)]
    limit = re.search(r"LIMIT (\d+)", sql)
    assert limit is not None, sql
    return named[: int(limit.group(1))]


def _directory_of(
    monkeypatch: pytest.MonkeyPatch, authority: str, accounts: list[dict[str, str]]
) -> RecordingCH:
    """The directory of `authority` holding `accounts`: the ClickHouse client a read is
    given, which under the Postgres authority is sent nothing, the head answering."""
    from server.core import pg

    async def fetch(sql: str, org: str, subject: str) -> list[dict[str, str]]:
        return _answered(accounts, sql, subject)

    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "fetch", fetch)
    return RecordingCH().on(
        "FROM loom.namespaces FINAL", lambda sql, params: _answered(accounts, sql, params["sub"])
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_spellings_reach_every_account_that_names_a_subject(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when a change keyed by exact spelling is written under the spellings of
    `TIE_ROWS` of the accounts that name its subject. One account more than that bound
    names a handle with as many addresses, and an address under as many handles:
    `spellings` answers each of them, from either store, and inside `whole_ties` too,
    whose bound is the other reads'."""
    count = al.TIE_ROWS + 1
    addresses = [f"a{i}@example.com" for i in range(count)]
    handles = [f"handle-{i}" for i in range(count)]
    accounts = [{"owner_email": "jdoe", "contact_email": a} for a in addresses]
    accounts += [{"owner_email": h, "contact_email": "avery@example.com"} for h in handles]
    ch = _directory_of(monkeypatch, authority, accounts)
    assert await al.spellings("acme", "jdoe", ch=ch) == ["jdoe", *addresses]
    assert await al.spellings("acme", "avery@example.com", ch=ch) == ["avery@example.com", *handles]
    with al.whole_ties():
        assert await al.spellings("acme", "jdoe", ch=ch) == ["jdoe", *addresses]
    assert len(ch.calls) == (0 if authority == "postgres" else 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_spellings_come_in_one_order_however_the_store_returns_the_accounts(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when two reads of one subject can answer its spellings in two orders: the
    subject first, then an address's lower case, then the tied spellings sorted, whatever
    order the store returns the accounts in."""
    accounts = [
        {"owner_email": "kim", "contact_email": "Avery@Example.com"},
        {"owner_email": "jdoe", "contact_email": "avery@example.com"},
        {"owner_email": "Ann", "contact_email": "avery@example.com"},
    ]
    ordered = ["Avery@example.com", "avery@example.com", "Ann", "Avery@Example.com", "jdoe", "kim"]
    for stored in (accounts, accounts[::-1]):
        ch = _directory_of(monkeypatch, authority, stored)
        assert await al.spellings("acme", "Avery@example.com", ch=ch) == ordered


@pytest.mark.parametrize(
    ("subject", "written"),
    [
        ("Avery@Example.com", ["Avery@Example.com", "avery@example.com"]),
        ("avery@example.com", ["avery@example.com"]),
        ("U-Avery", ["U-Avery"]),
    ],
)
def test_the_spellings_read_with_no_directory_are_the_subject_and_an_emails_lower_case(
    subject: str, written: list[str]
) -> None:
    """Fails when a handle is lowered, an email is not, or a lower-case email is listed
    twice: the list `spellings` starts with and a revocation past the bound records."""
    assert al.written_spellings(subject) == written


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_spellings_past_their_bound_raise_and_answer_no_part_of_them(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when a subject that more pairs name than one read takes is answered with
    some of them. The read asks for one pair more than `WHOLE_TIE_ROWS` and raises on
    getting it; at the bound it answers every pair, and a pair many accounts store is one
    pair."""
    pairs = [
        {"owner_email": f"handle-{i:04}", "contact_email": "avery@example.com"}
        for i in range(al.WHOLE_TIE_ROWS + 1)
    ]
    past = _directory_of(monkeypatch, authority, pairs)
    with pytest.raises(al.TooManySpellings) as over:
        await al.spellings("acme", "avery@example.com", ch=past)
    # The bound counts pairs, and the read names nothing as revoked.
    assert f"more than {al.WHOLE_TIE_ROWS:,} pairs" in str(over.value)
    assert over.value.revoked == ()
    at_bound = _directory_of(monkeypatch, authority, [*pairs[:-1], *pairs[:-1]])
    found = await al.spellings("acme", "avery@example.com", ch=at_bound)
    assert found == ["avery@example.com", *(p["owner_email"] for p in pairs[:-1])]


@pytest.mark.asyncio
async def test_spellings_are_one_distinct_statement_bound_by_parameters() -> None:
    """The ClickHouse statement of `spellings`, whole: the active accounts with an address
    whose handle or address is the subject, verified or not, each pair once, one pair past
    the bound, the org and the subject bound as parameters."""
    ch = RecordingCH().on("FROM loom.namespaces FINAL", [])
    assert await al.spellings("acme", "jdoe", ch=ch) == ["jdoe"]
    (sent,) = ch.calls
    assert " ".join(sent.sql.split()) == (
        "SELECT DISTINCT owner_email, contact_email FROM loom.namespaces FINAL"
        " WHERE org = {org:String} AND ifNull(active, true) = true AND contact_email != ''"
        " AND (lower({sub:String}) = lower(owner_email)"
        f" OR lower({{sub:String}}) = lower(contact_email)) LIMIT {al.WHOLE_TIE_ROWS + 1}"
    )
    assert sent.params == {"org": "acme", "sub": "jdoe"}


@pytest.mark.asyncio
async def test_the_verified_spellings_are_the_whole_statement_over_verified_pairs() -> None:
    """Fails when the read of a subject's verified pairs, which a revocation past the
    bound of all its pairs records, is not the whole statement with the verified
    predicate, or drops a stored spelling that equals the subject in another case: the
    token check reads a revocation by the exact subject."""
    from server.core.grant_sql import VERIFIED_EMAIL_SQL

    stored = [{"owner_email": "U-Lee", "contact_email": "Lee@Acme.io"}]
    ch = RecordingCH().on("FROM loom.namespaces FINAL", stored)
    found = await al.spellings("acme", "lee@acme.io", ch=ch, verified_only=True)
    assert found == ["lee@acme.io", "Lee@Acme.io", "U-Lee"]
    (sent,) = ch.calls
    assert " ".join(sent.sql.split()) == (
        "SELECT DISTINCT owner_email, contact_email FROM loom.namespaces FINAL"
        " WHERE org = {org:String} AND ifNull(active, true) = true AND contact_email != ''"
        f" AND {VERIFIED_EMAIL_SQL} AND (lower({{sub:String}}) = lower(owner_email)"
        f" OR lower({{sub:String}}) = lower(contact_email)) LIMIT {al.WHOLE_TIE_ROWS + 1}"
    )
    pairs = [
        {"owner_email": f"handle-{i:04}", "contact_email": "lee@acme.io"}
        for i in range(al.WHOLE_TIE_ROWS + 1)
    ]
    past = RecordingCH().on("FROM loom.namespaces FINAL", pairs)
    with pytest.raises(al.TooManySpellings):
        await al.spellings("acme", "lee@acme.io", ch=past, verified_only=True)


@pytest.mark.asyncio
async def test_the_handles_of_a_name_are_one_ordered_statement_one_past_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ClickHouse statement of `account_handles`, whole: the active accounts whose
    handle is the name in any case, both folded with `lowerUTF8`, or `lowerUTF8` folds to
    the name as `str.lower` folds it, with or without an address, each handle once, in the
    handles' order, one handle past the bound, the org, the name as sent and its Python
    fold bound as parameters. Fails when the answer is not the stored
    handles sorted, with no more in the store."""
    stored = [{"owner_email": "lee"}, {"owner_email": "Lee"}]
    ch = RecordingCH().on("FROM loom.namespaces FINAL", stored)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    assert await al.account_handles("acme", "LEE") == (["Lee", "lee"], False)
    assert await al.account_handle("acme", "LEE") == "Lee"
    sent = ch.calls[0]
    assert " ".join(sent.sql.split()) == (
        "SELECT DISTINCT owner_email FROM loom.namespaces FINAL"
        " WHERE org = {org:String} AND ifNull(active, true) = true"
        " AND lowerUTF8(owner_email) IN (lowerUTF8({name:String}), {low:String})"
        f" ORDER BY owner_email LIMIT {al.WHOLE_TIE_ROWS + 1}"
    )
    assert sent.params == {"org": "acme", "name": "LEE", "low": "lee"}


def _stated(sql: str, found: list[str], order: str) -> list[dict[str, str]]:
    """The rows of the handles `found` as `sql` states them: each once where it says
    DISTINCT, sorted where it says `order`, to the LIMIT it must state."""
    limit = re.search(r"LIMIT (\d+)", sql)
    assert limit is not None, sql
    if "SELECT DISTINCT" in sql:
        found = list(dict.fromkeys(found))
    if order in sql:
        found = sorted(found)
    return [{"owner_email": h} for h in found[: int(limit.group(1))]]


def _head_fold(sql: str, handle: str, source: str = "", target: str = "") -> str:
    """`handle` as the head's statement `sql` folds it before it compares it with the name:
    the Kelvin sign as `k` and its ASCII letters lowered where the statement folds the
    handle as an address, or, where the statement translates the fold, its ASCII letters
    lowered, `İ` as the two characters it lowers to and each character of `source` as the
    one of `target`."""
    if "translate(" not in sql:
        assert _ADDRESS_IS_NAME in sql, sql
        return ascii_lower(handle.replace("\u212a", "k"))
    assert _LOWERS_TO_NAME in sql, sql
    fold = ascii_lower(handle).replace("\u0130", "i\u0307")
    return fold.translate(str.maketrans(source, target))


def _lower_utf8(text: str) -> str:
    """`text` as `lowerUTF8` of ClickHouse 26.12 lowers the names here: as `str.lower` of
    Python 3.12 does, and U+A7DC, which that Python keeps, to U+019B."""
    return text.lower().replace("\ua7dc", "\u019b")


def _python_reads_no_letter() -> None:
    """Fails once this Python's Unicode data assigns U+A7DC, as Unicode 16 does: the cases
    that call it rely on `str.lower` keeping it, where `lowerUTF8` lowers it to U+019B, and
    on Python reading it as no letter beside a capital sigma. They then need a capital the
    two still fold apart (`tests/unit/clickhouse_local.py`, `NEWER_CAPITAL`)."""
    assert unicodedata.category("\ua7dc") == "Cn", unicodedata.name("\ua7dc", "")


def _handles_of(monkeypatch: pytest.MonkeyPatch, authority: str, stored: list[str]) -> None:
    """The directory of `authority` whose active accounts store the handles `stored`, a
    row for each. ClickHouse answers the ones that `lowerUTF8` folds to the name's fold, or
    to the name as `str.lower` folds it.
    The Postgres head answers the ones whose fold, as its statement folds a handle
    (`_head_fold`), is the name it binds. Either answers as its statement states
    (`_stated`)."""
    from server.core import pg

    def clickhouse(sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
        assert "lowerUTF8(owner_email) IN (lowerUTF8({name:String}), {low:String})" in sql, sql
        assert params["low"] == params["name"].lower(), params
        folds = (_lower_utf8(params["name"]), params["low"])
        found = [h for h in stored if _lower_utf8(h) in folds]
        return _stated(sql, found, "ORDER BY owner_email")

    async def fetch(sql: str, org: str, name: str, *table: str) -> list[dict[str, str]]:
        assert len(table) == (2 if "translate(" in sql else 0), sql
        found = [h for h in stored if _head_fold(sql, h, *table) == name]
        return _stated(sql, found, "ORDER BY 1")

    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = RecordingCH().on("FROM loom.namespaces FINAL", clickhouse)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_handles_past_their_bound_are_the_first_in_order_and_say_the_store_holds_more(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when the handles of a name that more stored handles are than
    `WHOLE_TIE_ROWS` come in the store's order, as more than the bound, or as the whole:
    either store answers the first of them in sort order and that it holds more, and at
    the bound each one and that it holds no more. A second namespace of one handle and
    a handle wider than its folding that is another name take no place of the bound."""
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", 2)
    others = ["Lee", "L\u00e9e", "\u00c5sa"]  # a second namespace, two other names
    _handles_of(monkeypatch, authority, ["lee", "Lee", "LEE", *others])
    assert await al.account_handles("acme", "lee") == (["LEE", "Lee"], True)
    assert await al.account_handle("acme", "lee") == "LEE"
    _handles_of(monkeypatch, authority, ["lee", "Lee", *others])
    assert await al.account_handles("acme", "LEE") == (["Lee", "lee"], False)


@pytest.mark.asyncio
async def test_clickhouse_answers_each_handle_its_statement_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a ClickHouse read of a name's handles drops a handle its statement
    returned, or answers a read that returns one more than `WHOLE_TIE_ROWS` as the whole:
    the statement folds both sides with `lowerUTF8`, which lowers U+A7DC to U+019B where
    `str.lower` of Python 3.12 keeps it, so a fold in Python would drop that handle of the
    name and leave its tokens unrevoked."""
    name = "\u019bee"
    stored = ["\u019bEe", name, "\ua7dcee"]  # in the statement's order
    assert stored == sorted(stored)
    ch = RecordingCH().on("FROM loom.namespaces FINAL", [{"owner_email": h} for h in stored])
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", 2)
    assert await al.account_handles("acme", name) == (stored[:2], True)
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", 3)
    assert await al.account_handles("acme", name) == (stored, False)


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize("name", ["\u019bEE", "\ua7dcEE", "\ua7dcee"])
async def test_a_capital_python_keeps_is_read_in_each_stored_case_by_either_store(
    monkeypatch: pytest.MonkeyPatch, authority: str, name: str
) -> None:
    """Fails when the handles of a name leave out a stored handle that is the name in
    another case by U+A7DC, a capital `lowerUTF8` lowers to U+019B and `str.lower` of
    Python 3.12 keeps, or by U+019B, whichever of the two the name holds: a subject
    revocation then leaves that handle's tokens in force. The Postgres head folds the
    name and the handles as `lowerUTF8` does, as the ClickHouse statement does, and a
    handle that is another name is not answered. The name's one handle
    (`account_handle`) is still the first whose `str.lower()` is the name's."""
    stored = ["\u019bEe", "\u019bee", "\ua7dcEE", "\ua7dcee"]
    others = ["\u019bea", "\ua7dcEA", "\u019b\u019bee"]
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", len(stored))
    _handles_of(monkeypatch, authority, [*others, *reversed(stored)])
    assert await al.account_handles("acme", name) == (stored, False)
    own = next(h for h in stored if h.lower() == name.lower())
    assert await al.account_handle("acme", name) == own


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_names_one_handle_is_one_python_reads_as_the_name_in_another_case(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when `account_handle` answers a handle that is the name in another case only
    as `lowerUTF8` reads a case, which its callers, comparing and labelling by
    `str.lower`, read as another person: for the name U+019B `ee` and the one stored
    account U+A7DC `Ee` it answers none, as for a name no account is. Fails too when it
    answers None where the handles read end at their bound with none whose `str.lower()`
    is the name's: it raises `TooManySpellings`."""
    _python_reads_no_letter()
    _handles_of(monkeypatch, authority, ["\ua7dcEe"])
    assert await al.account_handles("acme", "\u019bee") == (["\ua7dcEe"], False)
    assert await al.account_handle("acme", "\u019bee") is None
    assert await al.account_handle("acme", "\ua7dcEE") == "\ua7dcEe"
    _handles_of(monkeypatch, authority, ["\ua7dcEe", "\u019bee", "\u019bEE"])
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", 2)
    with pytest.raises(al.TooManySpellings):
        await al.account_handle("acme", "\ua7dcEE")
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", 3)
    assert await al.account_handle("acme", "\ua7dcEE") == "\ua7dcEe"


@pytest.mark.asyncio
async def test_under_postgres_a_handle_python_lowers_to_the_name_is_read_in_either_sigma(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the head's read of the name U+0295 `ς` leaves out the stored handle U+0295
    `Σ`, which `str.lower` of Python 3.12 lowers to the name, or keeps U+0295 `σ`, the name
    with its other sigma where both are settled. `lowerUTF8` reads U+0295 as no cased
    letter and lowers that capital to U+0295 `σ`, so the ClickHouse statement reaches the
    name alone (`test_revocation_handle_fold.py`): the two authorities answer this name
    apart, and its one handle too, the first in sort order whose `str.lower()` is the
    name's."""
    letter = "\u0295"
    assert unicodedata.category(letter) == "Ll", (
        "this Python reads U+0295 as no cased letter, as `lowerUTF8` does: drop it from"
        " `ascii_case._RECASED` and pick a letter the two still read apart"
    )
    capital, final, within = (letter + sigma for sigma in "\u03a3\u03c2\u03c3")
    _handles_of(monkeypatch, "postgres", [within, final, capital])
    assert await al.account_handles("acme", final) == ([capital, final], False)
    assert await al.account_handle("acme", final) == capital


@pytest.mark.asyncio
async def test_under_postgres_a_handle_whose_sigma_python_may_pick_otherwise_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the head's read of a name's handles drops a handle in the name's other
    sigma form where Python may pick another sigma than `lowerUTF8` for the handle or the
    name (`ascii_case.sigma_settled`): Python reads U+A7DC as no letter, so it lowers
    the capital sigma after it to the sigma within a word, where `lowerUTF8` lowers it
    to the one that ends a word, and dropping it would leave out a handle ClickHouse
    reaches. A handle whose sigma both folds settle is still dropped in the other form."""
    _python_reads_no_letter()
    capital, small = "\ua7dc", "\u019b"
    _handles_of(monkeypatch, "postgres", [f"{small}\u03c3", f"{small}\u03c2", f"{capital}\u03a3"])
    # The name settled: the handle with the capital is kept, the other sigma is not.
    assert await al.account_handles("acme", f"{small}\u03a3") == (
        [f"{small}\u03c2", f"{capital}\u03a3"],
        False,
    )
    # The name not settled: each handle the statement reads is kept.
    assert await al.account_handles("acme", f"{capital}\u03a3") == (
        [f"{small}\u03c2", f"{small}\u03c3", f"{capital}\u03a3"],
        False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_a_name_beyond_ascii_is_read_in_each_stored_case_by_either_store(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when the handles of a name with a letter beyond ASCII leave out a stored case
    of it, come in the store's order past the bound, or count against the bound a second
    namespace of one handle or a handle that is another name: the Postgres head lowers
    ASCII letters alone, so its statement lowers the name's other capitals too, and the
    fold in Python keeps each handle it reads."""
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", 2)
    # A second namespace, another name of the same length, two other names.
    others = ["\u00c5sa", "\u00d6sa", "L\u00e9e", "\u00c5sas"]
    _handles_of(monkeypatch, authority, ["\u00e5sa", "\u00c5sa", *others])
    assert await al.account_handles("acme", "\u00c5SA") == (["\u00c5sa", "\u00e5sa"], False)
    _handles_of(monkeypatch, authority, ["\u00e5sa", "\u00c5sa", "\u00c5SA", "\u00c5Sa", *others])
    assert await al.account_handles("acme", "\u00e5sa") == (["\u00c5SA", "\u00c5Sa"], True)


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_the_other_handles_of_a_names_length_take_no_place_of_the_bound(
    monkeypatch: pytest.MonkeyPatch, authority: str
) -> None:
    """Fails when an org's other handles count against the bound of a name's handles: with
    one more than `WHOLE_TIE_ROWS` four-letter Cyrillic handles, in three cases, beside the
    two stored cases of a four-letter Cyrillic name, either store answers the two and that
    it holds no more."""
    name = "\u0438\u0432\u0430\u043d"
    letters = [chr(c) for c in range(0x430, 0x450)]
    words = ("".join(w) for w in itertools.product(letters, repeat=4))
    cased = ((w, w.upper(), w.capitalize())[i % 3] for i, w in enumerate(words))
    others = list(itertools.islice((w for w in cased if w.lower() != name), al.WHOLE_TIE_ROWS + 1))
    assert len(set(others)) == al.WHOLE_TIE_ROWS + 1 and {len(w) for w in others} == {len(name)}
    _handles_of(monkeypatch, authority, [*others, name, name.upper()])
    assert await al.account_handles("acme", name.capitalize()) == ([name.upper(), name], False)
    assert await al.account_handle("acme", name) == name.upper()


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
@pytest.mark.parametrize(
    ("name", "stored", "others"),
    [
        # The Kelvin sign lowers to `k`: alone, beside another capital beyond ASCII, and
        # beside `İ`.
        ("Kim", ["Kim", "kim", "\u212aim"], ["kin", "\u212ain"]),
        (
            "\u00c5ke",
            ["\u00c5KE", "\u00c5\u212ae", "\u00e5ke", "\u212b\u212aE"],
            ["\u00e5ka", "\u00d6ke", "\u00d6\u212ae"],
        ),
        (
            "k\u0130m",
            ["Ki\u0307m", "k\u0130m", "\u212a\u0130m"],
            ["Kim", "kim", "\u212aim"],
        ),
        # `İ` lowers to `i` and a combining dot, and no handle without the dot is the name.
        (
            "\u0130nce",
            ["I\u0307nce", "i\u0307nce", "\u0130NCE", "\u0130nce"],
            ["Ince", "ince", "\u0131nce"],
        ),
        ("INCE", ["Ince", "ince"], ["\u0130nce", "i\u0307nce"]),
        # `Σ` lowers to the sigma that ends a word or to the one within it.
        ("ΣΊΣΥΦΟΣ", ["ΣΊΣΥΦΟΣ", "Σίσυφος", "σίσυφος"], ["σίσυφον", "ΣΊΣΥΦΟΝ"]),
        ("μέσα", ["ΜΈΣΑ", "μέσα"], ["μέτα", "ΜΈΤΑ"]),
        # No capital beyond ASCII lowers into the name: a handle with the Kelvin sign,
        # which either store reads as `k`, is another name.
        ("Lee", ["Lee", "lee"], ["\u212aee", "Le\u212a"]),
    ],
)
async def test_a_capital_that_lowers_into_a_name_is_read_by_either_store(
    monkeypatch: pytest.MonkeyPatch, authority: str, name: str, stored: list[str], others: list[str]
) -> None:
    """Fails when a handle `str.lower()` lowers to the name is left out, or another is
    answered or takes a place of the bound, for a name a capital beyond ASCII lowers
    into: the Kelvin sign, `İ`, which lowers to two characters, and `Σ`, which lowers to
    either sigma. The same holds for a name none lowers into, beside handles with the
    Kelvin sign."""
    assert stored == sorted(stored) and {h.lower() for h in stored} == {name.lower()}
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", len(stored))
    _handles_of(monkeypatch, authority, [*others, *reversed(stored), stored[0]])
    assert await al.account_handles("acme", name) == (stored, False)


@pytest.mark.asyncio
async def test_under_postgres_the_bound_counts_a_name_with_its_other_sigma(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a head read of a name's handles that returns one more than
    `WHOLE_TIE_ROWS` is answered as the whole because the fold in Python left one out.
    The head's statement reads both sigmas as one, so it reads a handle that is the name
    with a sigma in its other form: that handle took a place of the statement's LIMIT, so
    the store may hold more. A handle that is another name takes none."""
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", 2)
    name, other = "οδός", "οδόσ"
    assert other.lower() != name
    _handles_of(monkeypatch, "postgres", [name, "ΟΔΌΣ", other])
    assert await al.account_handles("acme", name) == (["ΟΔΌΣ", name], True)
    _handles_of(monkeypatch, "postgres", [name, "ΟΔΌΣ", "οδόν", "ΟΔΌΝ"])
    assert await al.account_handles("acme", name) == (["ΟΔΌΣ", name], False)


@pytest.mark.asyncio
async def test_a_names_one_handle_is_not_answered_where_its_read_ends_at_the_bound_with_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `account_handle` answers None, as for a name no account is, where the
    read of the name's handles ended at its bound and the fold in Python kept none of its
    rows: the store may hold the handle that is the name after them, so the read raises
    `TooManySpellings` and its caller stores under no spelling of its own. Here the rows
    are the name with its other sigma, which the head's statement reads as the name. With
    the handle among the rows it is answered, whatever the store holds past them, and a
    name whose read ends within the bound with none has no account."""
    monkeypatch.setattr(al, "WHOLE_TIE_ROWS", 2)
    name, handle = "οδός", "οδόΣ"
    others = ["ΟΔΌσ", "ΟΔόσ", "Οδόσ"]  # each before the handle in the statement's order
    assert handle.lower() == name and not [h for h in others if h.lower() == name]
    _handles_of(monkeypatch, "postgres", [*others, handle])
    assert await al.account_handles("acme", name) == ([], True)
    with pytest.raises(al.TooManySpellings):
        await al.account_handle("acme", name)
    _handles_of(monkeypatch, "postgres", [*others[:2], handle, "οδόσ"])
    assert await al.account_handles("acme", name) == ([handle], True)
    assert await al.account_handle("acme", name) == handle
    _handles_of(monkeypatch, "postgres", others[:2])
    assert await al.account_handles("acme", name) == ([], False)
    assert await al.account_handle("acme", name) is None
    assert await al.account_handle("acme", "nobody") is None


# The Postgres statement of `aliases.account_handles` (`_handles_in_postgres`), whole: each
# handle once, in byte order, one past the bound. For a name that no capital beyond ASCII
# but the Kelvin sign lowers into, the fold of a handle with that sign as `k` is matched
# on its index key, then whole (`pg_registry.equals`); for a name that another capital
# beyond ASCII lowers into, the fold is lowered the rest of the way for that name and
# compared with it.
_HANDLES_HEAD = (
    'SELECT DISTINCT owner_email COLLATE "C" AS owner_email FROM loom.namespaces'
    " WHERE org = $1 AND active AND {named}"
    f" ORDER BY 1 LIMIT {al.WHOLE_TIE_ROWS + 1}"
)
_ADDRESS_IS_NAME = (
    "(loom.email_key(lower(replace(owner_email, U&'\\212A', 'k') COLLATE \"C\"))"
    " = loom.email_key($2::text)"
    " AND lower(replace(owner_email, U&'\\212A', 'k') COLLATE \"C\") = $2::text)"
)
_LOWERS_TO_NAME = (
    "translate(replace(lower(owner_email COLLATE \"C\"), U&'\\0130', U&'i\\0307'),"
    " $3::text, $4::text) = $2::text"
)


@pytest.mark.asyncio
async def test_under_postgres_the_handles_of_a_name_are_one_ordered_head_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority `account_handles` asks the registry head once, by the
    whole statement: the org's active accounts whose handle, the Kelvin sign read as `k`
    and its ASCII letters lowered, is the name in lower case, each handle once, in byte
    order, one past the bound. A name with a `k` and one without are matched by that one
    predicate, and a name that another capital beyond ASCII lowers into binds those
    capitals and what they lower to. Fails when ClickHouse is sent a statement, when a
    name Postgres cannot store is asked of the head, or when a head read that fails
    answers: a revocation reaches no handle on a guess."""
    from server.core import pg

    stored = {"lee": ["Lee", "lee"], "kim": ["Kim", "\u212aim"], "\u00e5sa": ["\u00c5sa"]}
    asked: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        asked.append((" ".join(sql.split()), args))
        return [{"owner_email": h} for h in stored[args[1]]]

    async def down(sql: str, *args: Any) -> list[dict[str, Any]]:
        raise ConnectionError("no head")

    ch = RecordingCH()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    assert await al.account_handles("acme", "LEE") == (stored["lee"], False)
    assert await al.account_handles("acme", "Kim") == (stored["kim"], False)
    assert await al.account_handles("acme", "\u00c5SA") == (stored["\u00e5sa"], False)
    assert await al.account_handles("acme", "le\x00e") == ([], False)
    assert asked == [
        (_HANDLES_HEAD.format(named=_ADDRESS_IS_NAME), ("acme", "lee")),
        (_HANDLES_HEAD.format(named=_ADDRESS_IS_NAME), ("acme", "kim")),
        (
            _HANDLES_HEAD.format(named=_LOWERS_TO_NAME),
            ("acme", "\u00e5sa", "\u00c5\u212b", "\u00e5\u00e5"),
        ),
    ]
    assert ch.calls == []
    monkeypatch.setattr(pg, "fetch", down)
    with pytest.raises(ConnectionError):
        await al.account_handles("acme", "lee")


def _no_table(
    monkeypatch: pytest.MonkeyPatch, scanning: Callable[[int], object] = lambda nth: None
) -> tuple[list[int], list[Any]]:
    """The table of `ascii_case.translation` as a process that has read no handle holds
    it, not built: the thread of each scan that builds it, and each function sent to a
    worker thread, as they come. `scanning` runs in each scan before it reads the code
    points, with the scan's number from 1."""
    ran_on: list[int] = []
    hops: list[Any] = []
    real, to_thread = ascii_case._capitals.__wrapped__, asyncio.to_thread

    def scan() -> dict[str, str]:
        ran_on.append(threading.get_ident())
        scanning(len(ran_on))
        return real()

    async def hop(func: Any, *args: Any) -> Any:
        hops.append(func)
        return await to_thread(func, *args)

    monkeypatch.setattr(ascii_case, "_capitals", functools.cache(scan))
    monkeypatch.setattr(asyncio, "to_thread", hop)
    return ran_on, hops


@pytest.mark.asyncio
async def test_under_postgres_the_first_handle_read_builds_its_table_in_a_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the first handle read of a process scans the code points for the table of
    `ascii_case.translation` on the event loop's thread, or when a read after it scans
    again or hops to a thread: the table is built once."""
    ran_on, hops = _no_table(monkeypatch)
    _handles_of(monkeypatch, "postgres", ["Lee", "lee", "\u00c5sa"])
    assert await al.account_handles("acme", "LEE") == (["Lee", "lee"], False)
    assert ran_on and ran_on[0] != threading.get_ident()
    assert len(hops) == 1
    assert await al.account_handles("acme", "\u00e5sa") == (["\u00c5sa"], False)
    assert len(ran_on) == 1 and len(hops) == 1


@pytest.mark.asyncio
async def test_under_postgres_handle_reads_that_wait_for_the_first_scan_share_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when handle reads that ask for the table of `ascii_case.translation` while
    the first scan of a process has not ended each scan the code points, or each hop to
    a thread: they wait for the one build."""
    asked = threading.Event()
    loop_thread = threading.get_ident()

    def wait_off_the_loop(nth: int) -> None:
        # On the loop's own thread the wait would never end: the loop sets `asked`.
        assert threading.get_ident() != loop_thread, "a scan ran on the event loop's thread"
        asked.wait()

    ran_on, hops = _no_table(monkeypatch, wait_off_the_loop)
    _handles_of(monkeypatch, "postgres", ["Lee", "lee", "\u00c5sa"])

    async def all_asked() -> None:
        # Started last: each read has run to where it waits for the table. A scan ends
        # only past this line.
        asked.set()

    names = ("LEE", "\u00e5sa", "lee")
    *got, _ = await asyncio.gather(
        *(al.account_handles("acme", name) for name in names), all_asked()
    )
    assert got == [(["Lee", "lee"], False), (["\u00c5sa"], False), (["Lee", "lee"], False)]
    assert len(ran_on) == 1 and len(hops) == 1


@pytest.mark.asyncio
async def test_under_postgres_a_handle_read_after_a_scan_that_failed_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a handle read after a build of the table of `ascii_case.translation`
    that failed answers that failure too, or reads without the table: a build that
    failed is not kept, and the next read scans."""

    def first_fails(nth: int) -> None:
        if nth == 1:
            raise MemoryError("the first scan")

    ran_on, hops = _no_table(monkeypatch, first_fails)
    _handles_of(monkeypatch, "postgres", ["Lee", "lee"])
    with pytest.raises(MemoryError):
        await al.account_handles("acme", "LEE")
    assert await al.account_handles("acme", "LEE") == (["Lee", "lee"], False)
    assert len(ran_on) == 2 and len(hops) == 2


def _accounts_at(address: str, count: int) -> list[dict[str, str]]:
    """`count` accounts whose verified email is `address`."""
    return [{"owner_email": f"handle-{i}", "contact_email": address} for i in range(count)]


@pytest.mark.asyncio
async def test_a_tie_read_at_its_bound_raises_where_every_spelling_counts() -> None:
    """Fails when a reader that checks a revocation under each spelling it reads
    (`whole_ties`) is answered from a tie read that returned `TIE_ROWS` accounts. The
    statement takes any `TIE_ROWS` of the accounts that name the subject, so a spelling
    may be left out. One account fewer answers, and so does the same read outside the
    block, as every other reader takes it."""
    address = "avery@example.com"
    cut = _ch(_accounts_at(address, al.TIE_ROWS))
    with al.whole_ties(), pytest.raises(al.TieCut):
        await al.account_spellings("acme", address, fresh=True, ch=cut)
    assert len(await al.account_spellings("acme", address, fresh=True, ch=cut)) == al.TIE_ROWS + 1
    whole = _ch(_accounts_at(address, al.TIE_ROWS - 1))
    with al.whole_ties():
        spellings = await al.account_spellings("acme", address, fresh=True, ch=whole)
    assert spellings == [address, *(f"handle-{i}" for i in range(al.TIE_ROWS - 1))]


@pytest.mark.asyncio
async def test_the_bound_counts_the_accounts_a_tie_read_then_leaves_out() -> None:
    """Fails when the count of a tie read inside `whole_ties` leaves out an account the
    read then drops, which took a place of the statement's bound: an account that keeps
    `public` as its address, in the read of the account stored under that handle, and a
    row whose stored address spells another subject. A verified alias is no account and
    takes no place."""
    named = [{"owner_email": f"handle-{i}", "contact_email": "public"} for i in range(1, 8)]
    own = {"owner_email": "public", "contact_email": "pat@example.com"}
    with al.whole_ties(), pytest.raises(al.TieCut):
        await al.account_spellings("acme", "public", fresh=True, ch=_ch([own, *named]))
    with al.whole_ties():
        got = await al.account_spellings("acme", "public", fresh=True, ch=_ch([own, *named[1:]]))
    assert got == ["public", "pat@example.com"]
    spelled = [{"owner_email": f"handle-{i}", "contact_email": "sa:bot"} for i in range(8)]
    with al.whole_ties(), pytest.raises(al.TieCut):
        await al._rows("acme", "sa:bot", _ch(spelled))
    aliases = [
        {"owner_email": "handle-0", "contact_email": f"a{i}@example.com", "alias": 1}
        for i in range(al.TIE_ROWS)
    ]
    with al.whole_ties():
        rows = await al._rows("acme", "handle-0", _ch(aliases), with_aliases=True)
    assert len(rows) == al.TIE_ROWS


@pytest.mark.asyncio
async def test_a_tie_read_after_the_block_answers_at_its_bound() -> None:
    """Fails when `whole_ties` stays set after its block, a failed one included: a
    reader outside it would refuse a read every other reader takes."""
    address = "avery@example.com"
    cut = _ch(_accounts_at(address, al.TIE_ROWS))
    with pytest.raises(al.TieCut):
        with al.whole_ties():
            await al._rows("acme", address, cut)
    assert len(await al._rows("acme", address, cut)) == al.TIE_ROWS


@pytest.mark.asyncio
async def test_a_cached_tie_answers_inside_the_block_from_its_one_read() -> None:
    """`whole_ties` checks the reads its block sends to the store, and a tie the cache
    holds (`aliases_of`, `subject_aliases`) sends none. Fails when a cached answer at
    the bound raises `TieCut` inside the block, or when the block reads the store again
    for the tie, once for each read of it. A fresh read of the same tie in the same
    block is sent and raises."""
    address = "avery@example.com"
    cut = _ch(_accounts_at(address, al.TIE_ROWS))
    cached = await al.aliases_of("acme", address, ch=cut)
    assert cached == [address, *(f"handle-{i}" for i in range(al.TIE_ROWS))]
    with al.whole_ties():
        for read in (al.aliases_of, al.subject_aliases, al.aliases_of):
            assert await read("acme", address, ch=cut) == cached
        cut.query_all.assert_awaited_once()
        with pytest.raises(al.TieCut):
            await al.account_spellings("acme", address, fresh=True, ch=cut)
    assert cut.query_all.await_count == 2


@pytest.mark.asyncio
async def test_aliases_of_raises_on_a_failed_read_and_caches_a_good_one() -> None:
    """A caller that matches a person by their verified emails is told the read failed,
    never handed the subject alone as if nothing were tied to it."""
    down = AsyncMock()
    down.query_all.side_effect = RuntimeError("down")
    with pytest.raises(RuntimeError):
        await al.aliases_of("acme", "jdoe", ch=down)
    up = _ch([{"owner_email": "jdoe", "contact_email": "avery@example.com"}])
    assert await al.aliases_of("acme", "jdoe", ch=up) == ["jdoe", "avery@example.com"]
    assert await al.aliases_of("acme", "jdoe", ch=down) == ["jdoe", "avery@example.com"]


class _Directory:
    """The accounts a tie read reads, by (org, subject): each read takes the rows held as it
    starts and answers once `release` is set, raising while `down`."""

    def __init__(self, rows: dict[tuple[str, str], list[dict[str, str]]]) -> None:
        self.rows = rows
        self.down = False
        self.sent: list[tuple[str, str]] = []
        self.reading = asyncio.Event()
        self.release = asyncio.Event()

    async def query_all(self, _sql: str, *, params: dict[str, Any]) -> list[dict[str, str]]:
        key = (params["org"], params["sub"])
        self.sent.append(key)
        rows, down = self.rows.get(key, []), self.down
        self.reading.set()
        await self.release.wait()
        if down:
            raise RuntimeError("directory down")
        return rows


_JDOE = {("acme", "jdoe"): [{"owner_email": "jdoe", "contact_email": "avery@example.com"}]}


@pytest.mark.asyncio
async def test_misses_of_one_subject_at_once_share_one_read() -> None:
    directory = _Directory(_JDOE)
    calls = asyncio.gather(*(al.aliases_of("acme", "jdoe", ch=directory) for _ in range(5)))
    await asyncio.wait_for(directory.reading.wait(), 5)
    directory.release.set()
    answers = await calls
    assert directory.sent == [("acme", "jdoe")]
    assert answers == [["jdoe", "avery@example.com"]] * 5
    answers[0].append("mine")  # each caller holds a list of its own
    assert answers[1] == ["jdoe", "avery@example.com"]
    assert al._CACHE.get(("acme", "jdoe")) == ("jdoe", "avery@example.com")


@pytest.mark.asyncio
async def test_a_failed_read_refuses_every_caller_sharing_it_and_is_kept_for_none() -> None:
    """Each caller of a burst whose shared read fails answers as it would have alone:
    `aliases_of` raises, `subject_aliases` answers the subject alone and notes the failed
    read in its own context. The failure is not kept: the next miss reads again."""
    directory = _Directory(_JDOE)
    directory.down = True

    async def alone_and_noted() -> tuple[list[str], bool]:
        fail_closed.reset()
        spellings = await al.subject_aliases("acme", "jdoe", ch=directory)
        return spellings, fail_closed.unreadable()

    calls = asyncio.gather(
        *(al.aliases_of("acme", "jdoe", ch=directory) for _ in range(3)),
        *(alone_and_noted() for _ in range(3)),
        return_exceptions=True,
    )
    await asyncio.wait_for(directory.reading.wait(), 5)
    directory.release.set()
    answers = await calls
    assert [type(answer) for answer in answers[:3]] == [RuntimeError] * 3
    assert answers[3:] == [(["jdoe"], True)] * 3
    assert directory.sent == [("acme", "jdoe")] and ("acme", "jdoe") not in al._CACHE
    directory.down = False
    assert await al.aliases_of("acme", "jdoe", ch=directory) == ["jdoe", "avery@example.com"]
    assert directory.sent == [("acme", "jdoe")] * 2


@pytest.mark.asyncio
async def test_two_subjects_at_once_each_get_their_own_answer() -> None:
    directory = _Directory(
        _JDOE | {("acme", "ann"): [{"owner_email": "ann", "contact_email": "ann@example.com"}]}
    )
    calls = asyncio.gather(
        al.aliases_of("acme", "jdoe", ch=directory),
        al.aliases_of("acme", "ann", ch=directory),
        al.aliases_of("other", "jdoe", ch=directory),
    )
    await asyncio.wait_for(directory.reading.wait(), 5)
    directory.release.set()
    assert await calls == [["jdoe", "avery@example.com"], ["ann", "ann@example.com"], ["jdoe"]]
    assert sorted(directory.sent) == [("acme", "ann"), ("acme", "jdoe"), ("other", "jdoe")]


@pytest.mark.asyncio
async def test_a_miss_after_an_invalidation_does_not_join_the_read_begun_before_it() -> None:
    directory = _Directory(_JDOE)
    first = asyncio.ensure_future(al.aliases_of("acme", "jdoe", ch=directory))
    await asyncio.wait_for(directory.reading.wait(), 5)
    al.invalidate_org("acme")  # an unlink lands while the read runs
    directory.rows = {}
    second = asyncio.ensure_future(al.aliases_of("acme", "jdoe", ch=directory))
    directory.release.set()
    assert await first == ["jdoe", "avery@example.com"]
    assert await second == ["jdoe"]
    assert directory.sent == [("acme", "jdoe")] * 2
    assert al._CACHE.get(("acme", "jdoe")) == ("jdoe",)


@pytest.mark.asyncio
async def test_a_shared_read_runs_outside_its_starter_s_clickhouse_blocks() -> None:
    """Another request may await the read, so a cut caller's `stops_when_cut()` does not
    send it as a read that cut stops."""
    from server.core import ch

    sent: list[dict[str, Any]] = []

    class _Recording:
        async def query_all(self, _sql: str, *, params: dict[str, Any]) -> list[dict[str, str]]:
            sent.append(ch.statement_settings("SELECT 1"))
            return []

    with ch.stops_when_cut():
        assert await al.aliases_of("acme", "jdoe", ch=_Recording()) == ["jdoe"]
        assert ch.statement_settings("SELECT 1")["readonly"] == 2
    assert ["readonly" in settings for settings in sent] == [False]


@pytest.mark.asyncio
async def test_canonical_subject_is_the_login_handle() -> None:
    ch = _ch([{"owner_email": "jdoe", "contact_email": "avery@example.com"}])
    assert await al.canonical_subject("acme", "avery@example.com", ch=ch) == "jdoe"
    al._CACHE.clear()
    assert await al.canonical_subject("acme", "sa:x", ch=_ch([])) == "sa:x"
    assert (
        await al.canonical_subject("acme", "orphan@example.com", ch=_ch([])) == "orphan@example.com"
    )


@pytest.mark.asyncio
async def test_canonical_subject_reads_past_a_stale_cache() -> None:
    # Another process linked or released the account: this one's cache still
    # holds the old binding, which a grant must not be written under.
    al._CACHE.put(("acme", "alice@acme.io"), ("alice@acme.io", "alice"))
    al._CACHE.put(("acme", "new@acme.io"), ("new@acme.io",))
    assert await al.canonical_subject("acme", "alice@acme.io", ch=_ch([])) == "alice@acme.io"
    linked = _ch([{"owner_email": "alice", "contact_email": "new@acme.io"}])
    assert await al.canonical_subject("acme", "new@acme.io", ch=linked) == "alice"


@pytest.mark.asyncio
async def test_a_grant_after_a_release_lands_under_the_address(monkeypatch) -> None:
    from server.identity.api.models_grants import GrantsCreateInput
    from server.identity.app import grants as grants_mod
    from server.identity.store import grants as grants_repo

    rows: list[dict] = []

    async def _none(*_a, **_k) -> None:
        return None

    async def _insert(row: dict, **_k) -> None:
        rows.append(row)

    monkeypatch.setattr(grants_repo, "find_active_grant", _none)
    monkeypatch.setattr(grants_repo, "insert_row", _insert)
    monkeypatch.setattr(grants_mod, "_enforce_code_ceiling", _none)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _ch([]))  # released: nothing tied
    al._CACHE.put(("acme", "alice@acme.io"), ("alice@acme.io", "alice"))
    await grants_mod.handle_grants_create(
        GrantsCreateInput(org="acme", namespace="ns", subject="alice@acme.io", role="writer")
    )
    assert [r["subject"] for r in rows] == ["alice@acme.io"]


@pytest.mark.asyncio
async def test_invalidate_drops_every_read_naming_the_spellings() -> None:
    ch = _ch([{"owner_email": "jdoe", "contact_email": "avery@example.com"}])
    await al.subject_aliases("acme", "jdoe", ch=ch)
    await al.subject_aliases("acme", "new@example.com", ch=_ch([]))
    await al.subject_aliases("other", "jdoe", ch=ch)
    al.invalidate("acme", ["Avery@Example.com", "new@example.com"])
    # found by its spelling, or asked under it
    assert ("acme", "jdoe") not in al._CACHE and ("acme", "new@example.com") not in al._CACHE
    assert ("other", "jdoe") in al._CACHE


@pytest.mark.asyncio
async def test_a_read_is_kept_its_ttl_from_its_start(monkeypatch) -> None:
    """A slow read leaves the time it took off its entry's life; one slower than the
    TTL is not kept, so another process's change still reaches this one in time."""
    from server.settings import settings

    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 10.0)

    class _Slow:
        def __init__(self, seconds: float) -> None:
            self.seconds = seconds

        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, str]]:
            now[0] += self.seconds
            return []

    await al.subject_aliases("acme", "a@example.com", ch=_Slow(4.0))
    now[0] += 5.9
    assert ("acme", "a@example.com") in al._CACHE
    now[0] += 0.2
    assert ("acme", "a@example.com") not in al._CACHE
    await al.subject_aliases("acme", "b@example.com", ch=_Slow(11.0))
    assert ("acme", "b@example.com") not in al._CACHE


@pytest.mark.asyncio
async def test_past_its_cap_the_least_recent_read_goes(monkeypatch) -> None:
    monkeypatch.setattr(al._CACHE, "_maxsize", 2)
    for subject in ("a@example.com", "b@example.com", "a@example.com", "c@example.com"):
        await al.subject_aliases("acme", subject, ch=_ch([]))
    assert ("acme", "a@example.com") in al._CACHE and ("acme", "c@example.com") in al._CACHE
    assert ("acme", "b@example.com") not in al._CACHE


@pytest.mark.asyncio
async def test_a_read_in_flight_across_an_unlink_is_not_kept() -> None:
    # The read saw the old link; the unlink's invalidation ran before it returned,
    # so keeping it would admit under the old tie until the TTL.
    class _Slow:
        async def query_all(self, *_a: Any, **_k: Any) -> list[dict[str, str]]:
            al.invalidate_org("acme")  # an unlink lands while the read runs
            return [{"owner_email": "jdoe", "contact_email": "avery@example.com"}]

    assert await al.subject_aliases("acme", "jdoe", ch=_Slow()) == ["jdoe", "avery@example.com"]
    assert ("acme", "jdoe") not in al._CACHE


@pytest.mark.asyncio
async def test_restricted_gate_reads_the_pair(monkeypatch) -> None:
    from server.auth import authz

    async def fake_aliases(org, subject, ch=None):
        return [subject, "avery@example.com"]

    monkeypatch.setattr("server.auth.aliases.subject_aliases", fake_aliases)
    client = AsyncMock()
    client.query_one.return_value = {"role": "admin"}
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    role = await authz.grant_role_for("acme", "code-x", "jdoe")
    assert role is not None and role.name.lower() == "admin"
    params = client.query_one.await_args.kwargs["params"]
    assert params["subs"] == ["jdoe", "avery@example.com"]


# The Postgres statement of the unverified read (`aliases._rows_in_postgres`), whole: each
# pair once, each side matched on its index key, then whole (`pg_registry.equals`), one
# pair past the bound.
_UNVERIFIED_TIES = (
    "SELECT DISTINCT n.owner_email, n.contact_email FROM loom.namespaces AS n"
    " WHERE n.org = $1 AND n.active AND n.contact_email <> ''"
    ' AND ((loom.email_key(lower(n.owner_email COLLATE "C"))'
    ' = loom.email_key(lower($2::text COLLATE "C"))'
    ' AND lower(n.owner_email COLLATE "C") = lower($2::text COLLATE "C"))'
    ' OR (loom.email_key(lower(n.contact_email COLLATE "C"))'
    ' = loom.email_key(lower($2::text COLLATE "C"))'
    f' AND lower(n.contact_email COLLATE "C") = lower($2::text COLLATE "C")))'
    f" LIMIT {al.WHOLE_TIE_ROWS + 1}"
)


@pytest.mark.asyncio
async def test_under_postgres_the_spellings_a_revocation_reaches_are_one_head_statement(
    monkeypatch,
) -> None:
    """Under the Postgres authority `spellings` asks the registry head once, for the org and
    the subject as given, by the whole predicate: active accounts with an address, the
    handle or the address folded on both sides, an unverified address too, each pair
    once. It sends ClickHouse nothing, and a head read that fails raises: a revocation
    or an erasure reaches no spelling on a guess."""
    from server.core import pg

    asked: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        asked.append((" ".join(sql.split()), args))
        return [{"owner_email": "jdoe", "contact_email": "Avery@Example.com"}]

    async def down(sql: str, *args: Any) -> list[dict[str, Any]]:
        raise ConnectionError("no head")

    ch = _ch([])
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    assert await al.spellings("acme", "Avery@example.com") == [
        "Avery@example.com",
        "avery@example.com",
        "Avery@Example.com",
        "jdoe",
    ]
    assert asked == [(_UNVERIFIED_TIES, ("acme", "Avery@example.com"))]
    monkeypatch.setattr(pg, "fetch", down)
    with pytest.raises(ConnectionError):
        await al.spellings("acme", "jdoe")
    ch.query_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_under_postgres_the_verified_spellings_are_the_whole_statement_too(
    monkeypatch,
) -> None:
    """Under the Postgres authority the read of a subject's verified pairs is the whole
    statement of `spellings` with the verified predicate: each pair once, one pair past
    the bound."""
    from server.core import pg, pg_grants

    asked: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        asked.append((" ".join(sql.split()), args))
        return [{"owner_email": "U-Lee", "contact_email": "lee@acme.io"}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    found = await al.spellings("acme", "u-lee", verified_only=True)
    assert found == ["u-lee", "U-Lee", "lee@acme.io"]
    verified = _UNVERIFIED_TIES.replace(
        "AND n.contact_email <> ''", f"AND n.contact_email <> '' AND {pg_grants.VERIFIED_EMAIL}"
    )
    assert verified != _UNVERIFIED_TIES and asked == [(verified, ("acme", "u-lee"))]


# The Postgres statement of a list's ties (`aliases._ties_in_postgres`), whole: the
# accounts of the handles found that were not asked.
_LIST_TIES = (
    "SELECT k.tie_key, t.owner_email, t.contact_email, false AS alias"
    " FROM unnest($2::text[]) AS k(tie_key)"
    " CROSS JOIN LATERAL (SELECT DISTINCT n.owner_email, n.contact_email"
    " FROM loom.namespaces AS n WHERE n.org = $1 AND n.active AND n.contact_email <> ''"
    " AND (n.password_hash = '' OR EXISTS (SELECT 1 FROM loom.sso_links AS l"
    " WHERE l.org = n.org AND l.namespace = n.namespace"
    " AND l.email = n.contact_email AND l.linked))"
    ' AND ((loom.email_key(lower(n.owner_email COLLATE "C")) = loom.email_key(k.tie_key)'
    ' AND lower(n.owner_email COLLATE "C") = k.tie_key)'
    ' OR (loom.email_key(lower(n.contact_email COLLATE "C")) = loom.email_key(k.tie_key)'
    ' AND lower(n.contact_email COLLATE "C") = k.tie_key)) LIMIT 8) AS t'
)
# The list's own statement: its accounts and the verified aliases at its addresses.
_LIST_TIES_AND_ALIASES = (
    f"{_LIST_TIES} UNION ALL SELECT d.address AS tie_key, a.person AS owner_email,"
    " a.address AS contact_email, true AS alias"
    " FROM unnest($3::text[]) AS d(address)"
    " CROSS JOIN LATERAL (SELECT person, address FROM loom.person_aliases"
    " WHERE org = $1 AND state = 'verified' AND address = d.address LIMIT 8) AS a"
)


def _head(
    rows: list[dict[str, str]],
    asked: list[tuple[str, tuple[Any, ...]]],
    held: tuple[dict[str, str], ...] = (),
) -> Any:
    """A Postgres head holding the accounts `rows` and the verified aliases `held` that
    answers `_LIST_TIES` and `_LIST_TIES_AND_ALIASES`: each key asked with the rows whose
    handle or address it folds, and each address asked with its aliases."""

    async def fetch(sql: str, org: str, keys: list[str], *addresses: list[str]) -> Any:
        asked.append((" ".join(sql.split()), (org, keys, *addresses)))
        folds = [(r, {al.tie_key(r["owner_email"]), al.tie_key(r["contact_email"])}) for r in rows]
        found = [
            {"tie_key": k, **r, "alias": False} for k in keys for r, keyed in folds if k in keyed
        ]
        at = addresses[0] if addresses else []
        return found + [
            {
                "tie_key": a["address"],
                "owner_email": a["person"],
                "contact_email": a["address"],
                "alias": True,
            }
            for a in held
            if a["address"] in at
        ]

    return fetch


@pytest.fixture
def pg_head(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """The Postgres authority, its aliases' copy passed, and the ClickHouse client every
    read must leave alone."""
    from server.auth import pg_alias_rows
    from server.core import mode_steps, pg

    ch = _ch([])
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(mode_steps, "_passed", {pg_alias_rows.STEP})
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


@pytest.mark.asyncio
async def test_under_postgres_a_lists_ties_are_one_head_statement(
    monkeypatch: pytest.MonkeyPatch, pg_head: AsyncMock
) -> None:
    """`verified_ties` asks the registry head once for a whole list, its aliases with it:
    each subject that can have aliases, folded as the head folds it and sent once, at most
    `TIE_ROWS` rows a subject. Every spelling of a subject in any case gets the account's
    tie, and a subject no account is, a service account and text Postgres cannot store get
    none."""
    from server.core import pg

    asked: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(
        pg, "fetch", _head([{"owner_email": "jdoe", "contact_email": "Avery@Example.com"}], asked)
    )
    subjects = ["Avery@example.com", "avery@example.com", "JDoe", "nobody", "sa:bot", "x\x00"]
    assert await al.verified_ties("acme", subjects) == {
        "Avery@example.com": ["Avery@example.com", "jdoe"],
        "avery@example.com": ["avery@example.com", "jdoe"],
        "JDoe": ["JDoe", "Avery@Example.com"],
    }
    keys = ["avery@example.com", "jdoe", "nobody"]
    # An alias is an email address: only those are looked for among the aliases.
    assert asked == [(_LIST_TIES_AND_ALIASES, ("acme", keys, ["avery@example.com"]))]
    asked.clear()
    assert await al.verified_ties("acme", ["JDoe"]) == {"JDoe": ["JDoe", "Avery@Example.com"]}
    assert asked == [(_LIST_TIES, ("acme", ["jdoe"]))]
    pg_head.query_all.assert_not_awaited()
    asked.clear()
    assert await al.verified_ties("acme", ["sa:bot", ""]) == {}
    assert asked == []


@pytest.mark.asyncio
async def test_under_postgres_an_email_reaches_its_accounts_other_verified_emails(
    monkeypatch: pytest.MonkeyPatch, pg_head: AsyncMock
) -> None:
    """An email's account may hold the person's other verified emails: the handles found
    that were not asked are read in one more statement, and each email gets them all."""
    from server.core import pg

    rows = [
        {"owner_email": "jdoe", "contact_email": "avery@example.com"},
        {"owner_email": "jdoe", "contact_email": "a.doe@example.com"},
        {"owner_email": "kim", "contact_email": "kim@example.com"},
    ]
    asked: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(pg, "fetch", _head(rows, asked))
    subjects = ["Avery@example.com", "kim@example.com", "kim"]
    assert await al.verified_ties("acme", subjects) == {
        "Avery@example.com": ["Avery@example.com", "jdoe", "a.doe@example.com"],
        "kim@example.com": ["kim@example.com", "kim"],
        "kim": ["kim", "kim@example.com"],
    }
    # kim was asked already: only jdoe's other emails take the second statement.
    keys = ["avery@example.com", "kim@example.com", "kim"]
    assert asked == [
        (_LIST_TIES_AND_ALIASES, ("acme", keys, ["avery@example.com", "kim@example.com"])),
        (_LIST_TIES, ("acme", ["jdoe"])),
    ]


@pytest.mark.asyncio
async def test_under_postgres_a_verified_alias_names_its_persons_account_spellings(
    monkeypatch: pytest.MonkeyPatch, pg_head: AsyncMock
) -> None:
    """An address no account ties but a verified alias of an active person names that
    person, as `verified_tie` reads it: the person's handle and verified emails, read in
    the statement for the handles not asked, and never the alias's own address. An alias
    the admission drops (its person deactivated, its address another account's) names
    nobody."""
    from server.auth import alias_rows
    from server.core import pg

    rows = [{"owner_email": "jdoe", "contact_email": "avery@example.com"}]
    held = (
        {"person": "jdoe", "address": "avery@chat.example"},
        {"person": "gone", "address": "gone@chat.example"},
    )
    asked: list[tuple[str, tuple[Any, ...]]] = []
    monkeypatch.setattr(pg, "fetch", _head(rows, asked, held))
    admitted: list[list[tuple[str, str]]] = []

    async def admit(org: str, pairs: Any, ch: Any, **_: Any) -> dict[tuple[str, str], str]:
        admitted.append(list(pairs))
        return {p: "jdoe" for p in pairs if p[0] == "jdoe"}

    monkeypatch.setattr(alias_rows, "admitted", admit)
    subjects = ["Avery@Chat.example", "gone@chat.example"]
    assert await al.verified_ties("acme", subjects) == {
        "Avery@Chat.example": ["jdoe", "avery@example.com"]
    }
    assert admitted == [[("jdoe", "avery@chat.example"), ("gone", "gone@chat.example")]]
    keys = ["avery@chat.example", "gone@chat.example"]
    assert asked == [
        (_LIST_TIES_AND_ALIASES, ("acme", keys, keys)),
        (_LIST_TIES, ("acme", ["jdoe"])),
    ]
    pg_head.query_all.assert_not_awaited()


@pytest.mark.asyncio
async def test_under_postgres_a_subject_two_accounts_hold_names_neither(
    monkeypatch: pytest.MonkeyPatch, pg_head: AsyncMock
) -> None:
    """An address two accounts verified, a login handle another account verified as its
    email, and an address two persons hold as a verified alias may each be either person,
    as `login_handle` reads them: each is left out. Another subject of either account
    keeps that account's spellings alone, never the other's."""
    from server.auth import alias_rows
    from server.core import pg

    rows = [
        {"owner_email": "jdoe", "contact_email": "desk@example.com"},
        {"owner_email": "jdoe", "contact_email": "avery@example.com"},
        {"owner_email": "kim", "contact_email": "desk@example.com"},
        {"owner_email": "lee@example.com", "contact_email": "lee.k@example.com"},
        {"owner_email": "max", "contact_email": "lee@example.com"},
    ]
    held = (
        {"person": "jdoe", "address": "help@chat.example"},
        {"person": "kim", "address": "help@chat.example"},
    )
    monkeypatch.setattr(pg, "fetch", _head(rows, [], held))

    async def admit(org: str, pairs: Any, ch: Any, **_: Any) -> dict[tuple[str, str], str]:
        return {p: p[0] for p in pairs}

    monkeypatch.setattr(alias_rows, "admitted", admit)
    ambiguous = ["desk@example.com", "lee@example.com", "help@chat.example"]
    subjects = [*ambiguous, "avery@example.com", "kim", "lee.k@example.com"]
    assert await al.verified_ties("acme", subjects) == {
        "avery@example.com": ["avery@example.com", "jdoe", "desk@example.com"],
        "kim": ["kim", "desk@example.com"],
        "lee.k@example.com": ["lee.k@example.com", "lee@example.com"],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_verified_tie_reads_a_deactivated_account_only_when_asked(
    monkeypatch, authority: str
) -> None:
    """The tie keeps to active accounts, as before, unless the caller keys a departed
    person: then the same statement leaves the active condition out, in either store."""
    from server.core import pg

    sent: list[str] = []
    row = {"owner_email": "u-frank", "contact_email": "frank@example.com"}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(" ".join(sql.split()))
        return [row]

    ch = AsyncMock()

    async def query_all(sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        sent.append(" ".join(sql.split()))
        return [row]

    ch.query_all.side_effect = query_all
    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "fetch", fetch)
    active = "AND n.active" if authority == "postgres" else "AND ifNull(active, true) = true"
    tied = (["frank@example.com", "u-frank"], True)
    assert await al.verified_tie("acme", "frank@example.com", ch=ch, with_aliases=False) == tied
    assert (
        await al.verified_tie(
            "acme", "frank@example.com", ch=ch, with_aliases=False, include_inactive=True
        )
        == tied
    )
    assert [active in sql for sql in sent] == [True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("authority", ["clickhouse", "postgres"])
async def test_verified_ties_read_deactivated_accounts_only_when_asked(
    monkeypatch, authority: str
) -> None:
    """A list's ties keep to active accounts and their aliases, unless the caller keys
    departed people: then every statement leaves the active condition out, in either
    store, and the alias admission takes a deactivated account's aliases too."""
    from server.auth import alias_rows, pg_alias_rows
    from server.core import mode_steps, pg

    sent: list[str] = []
    row = {
        "tie_key": "frank@example.com",
        "owner_email": "u-frank",
        "contact_email": "frank@example.com",
        "alias": False,
    }

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(" ".join(sql.split()))
        return [row]

    ch = AsyncMock()

    async def query_all(sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        sent.append(" ".join(sql.split()))
        return [row]

    ch.query_all.side_effect = query_all
    admitted: list[bool] = []

    async def admit(
        org: str, pairs: Any, ch: Any, *, include_inactive: bool = False
    ) -> dict[tuple[str, str], str]:
        admitted.append(include_inactive)
        return {}

    monkeypatch.setattr(pg, "enabled", lambda: authority == "postgres")
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(mode_steps, "_passed", {pg_alias_rows.STEP})
    monkeypatch.setattr(alias_rows, "admitted", admit)
    active = "AND n.active" if authority == "postgres" else "AND ifNull(active, true) = true"
    tied = {"frank@example.com": ["frank@example.com", "u-frank"]}
    assert await al.verified_ties("acme", ["frank@example.com"], ch=ch) == tied
    # The list's statement, then the one for the handle found that was not asked.
    assert [active in sql for sql in sent] == [True, True]
    sent.clear()
    found = await al.verified_ties("acme", ["frank@example.com"], ch=ch, include_inactive=True)
    assert found == tied
    assert [active in sql for sql in sent] == [False, False]
    assert admitted == [False, True]


# ---- every grant read the dashboard and the MCP identity make ----------------


async def _pair(org, subject, ch=None):
    return [subject, "avery@example.com"]


@pytest.mark.asyncio
async def test_tracker_sources_caller_grants_read_the_pair(monkeypatch) -> None:
    import server.tracker.app.sources as qs

    monkeypatch.setattr("server.auth.aliases.subject_aliases", _pair)
    client = AsyncMock()
    client.query_all.return_value = [
        {"namespace": "tracker-x", "role": "viewer", "status": "active", "pending_role": ""}
    ]
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    out = await qs._caller_grants("acme", "jdoe", ["tracker-x"])
    assert out["tracker-x"]["role"] == "viewer"
    sql = client.query_all.await_args.args[0]
    params = client.query_all.await_args.kwargs.get("params") or client.query_all.await_args.args[1]
    assert "subject IN {subs:Array(String)}" in sql
    assert params["subs"] == ["jdoe", "avery@example.com"]


@pytest.mark.asyncio
async def test_me_helper_pairs_only_a_named_caller(monkeypatch) -> None:
    import server.identity.app.me_callers as me

    monkeypatch.setattr("server.auth.aliases.subject_aliases", _pair)
    assert await me.subject_aliases_of("acme", "jdoe") == ["jdoe", "avery@example.com"]
    assert await me.subject_aliases_of("", "jdoe") == ["jdoe"]
    assert await me.subject_aliases_of("acme", "") == [""]


@pytest.mark.asyncio
async def test_mcp_default_namespace_checks_the_saved_pick_under_every_spelling(
    monkeypatch,
) -> None:
    # The saved pick is checked against the caller's grant map, whose read folds
    # every spelling the directory ties to the login (`grant_cache._read`).
    import server.core.grant_cache as grant_cache
    import server.identity.app.namespace_classification as nc
    import server.identity.app.namespace_kinds as nk
    import server.transport.mcp_identity as mi
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role
    from server.settings import settings

    async def _none(org: str) -> frozenset[str]:
        return frozenset()

    async def _no_kinds(org: str) -> dict[str, str]:
        return {}

    async def _folded(org: str, subject: str) -> grant_cache.GrantMap:
        # The writer grant is held under the contact email, read for the login.
        spellings = frozenset(await _pair(org, subject))
        return grant_cache.GrantMap(ranks={"team-x": 2}, spellings=spellings)

    async def _query_one(sql: str, params: Any = None, **_: Any) -> Any:
        return {"namespace": "team-x"} if "user_state" in sql else None

    monkeypatch.setattr("server.auth.aliases.subject_aliases", _pair)
    monkeypatch.setattr(type(settings), "effective_identity_provider", lambda self: "password")
    monkeypatch.setattr(nc, "restricted_set", _none)
    monkeypatch.setattr(nk, "kind_map", _no_kinds)
    monkeypatch.setattr(grant_cache, "_read", _folded)
    client = AsyncMock()
    client.query_one.side_effect = _query_one
    client.query_all.return_value = []
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    auth = AuthInfo(
        subject="jdoe",
        org="acme",
        namespaces=("personal-jdoe",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    out = await mi._caller_defaults(auth, "claude-code")
    assert out is not None and out["namespace"] == "team-x" and out["org"] == "acme"


@pytest.mark.asyncio
async def test_the_gate_matches_a_grant_whatever_the_case_of_its_subject(monkeypatch) -> None:
    # The cached grant maps match `lower(subject)`; the gate's own read must too.
    from server.auth import authz

    async def fake_aliases(org, subject, ch=None):
        return [subject, "Avery@Example.com"]

    monkeypatch.setattr("server.auth.aliases.subject_aliases", fake_aliases)
    client = AsyncMock()
    client.query_one.return_value = {"role": "writer"}
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    assert await authz.grant_role_for("acme", "team", "JDoe") is authz.Role.WRITER
    sql = client.query_one.await_args.args[0]
    assert "lower(subject) IN {subs:Array(String)}" in sql
    assert client.query_one.await_args.kwargs["params"]["subs"] == ["jdoe", "avery@example.com"]


@pytest.mark.asyncio
async def test_a_failed_grant_read_is_no_grant_at_the_gate_and_raises_for_a_writer(
    monkeypatch,
) -> None:
    """The gate takes a failed read for no grant (fail closed); a caller that writes on the
    answer gets the failure (`read_grant_role`)."""
    from server.auth import authz

    client = AsyncMock()
    client.query_one.side_effect = ConnectionError("ClickHouse unreachable")
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    assert await authz.grant_role_for("acme", "team", "jdoe") is None
    with pytest.raises(ConnectionError):
        await authz.read_grant_role("acme", "team", ["jdoe"])


async def _past_the_bound(*_: Any, **__: Any) -> list[str]:
    raise al.TooManySpellings


@pytest.mark.asyncio
async def test_a_grant_revoke_of_an_address_past_the_bound_with_no_row_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `grants.revoke` of an address no verified account holds, with no row of
    its own in the namespace, that more pairs name than the spellings read takes answers
    anything but 409 `too_many_spellings`: it takes no row on a part of the accounts."""
    from server.core.errors import PreconditionFailedError
    from server.identity.app import grants
    from server.identity.store import grants as grants_repo

    async def unheld(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
        return [subject], False

    async def none_stored(*_: Any, **__: Any) -> list[str]:
        return []

    monkeypatch.setattr(al, "verified_tie", unheld)
    monkeypatch.setattr(al, "spellings", _past_the_bound)
    monkeypatch.setattr(grants_repo, "stored_spellings", none_stored)
    with pytest.raises(PreconditionFailedError) as refused:
        await grants._live_grant_rows("acme", "team", "lee@acme.io")
    detail = refused.value.to_detail()
    assert (refused.value.status_code, detail["reason"]) == (409, "too_many_spellings")
    assert f"more than {al.WHOLE_TIE_ROWS:,} pairs" in detail["message"]


@pytest.mark.parametrize(
    ("held", "held_before", "refused"),
    [(False, False, True), (True, False, False), (False, True, False)],
)
@pytest.mark.asyncio
async def test_grants_revoke_refuses_only_an_unheld_address_that_never_held_a_grant(
    monkeypatch: pytest.MonkeyPatch, held: bool, held_before: bool, refused: bool
) -> None:
    """Fails when `grants.revoke` of an address more pairs name than the spellings read
    takes answers 409 `too_many_spellings` anywhere but where no verified account holds
    the address and it never held a grant of its own in the namespace: an address a
    verified account holds, or one whose grant there ended, reads no spellings and
    answers that nothing is revoked."""
    from server.core.errors import PreconditionFailedError
    from server.identity.api.models_grants import GrantsRevokeInput
    from server.identity.app import grants
    from server.identity.store import grants as grants_repo

    async def tie(org: str, subject: str, **_: Any) -> tuple[list[str], bool]:
        return [subject], held

    async def stored(org: str, namespace: str, spellings: list[str], **kw: Any) -> list[str]:
        return list(spellings) if kw.get("rows") == "all" and held_before else []

    monkeypatch.setattr(al, "verified_tie", tie)
    monkeypatch.setattr(al, "spellings", _past_the_bound)
    monkeypatch.setattr(grants_repo, "stored_spellings", stored)
    revoke = GrantsRevokeInput(org="acme", namespace="team", subject="lee@acme.io")
    if not refused:
        assert (await grants.revoke_grant(revoke)).revoked is False
        return
    with pytest.raises(PreconditionFailedError) as e:
        await grants.revoke_grant(revoke)
    assert (e.value.status_code, e.value.extra["reason"]) == (409, "too_many_spellings")


@pytest.mark.asyncio
async def test_an_erasure_fence_counts_a_person_past_the_bound_as_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check of whether a user erasure names a person raises, or answers
    no, for a person more pairs name than the spellings read takes: the read cannot
    tell, so the caller refuses. No erasure to compare with reads nothing."""
    from server.erasure.app import ledger_reads

    monkeypatch.setattr(al, "spellings", _past_the_bound)
    assert await ledger_reads.names_a_person("acme", {"someone"}, ["Lee@Acme.io"]) is True
    assert await ledger_reads.names_a_person("acme", set(), ["Lee@Acme.io"]) is False
