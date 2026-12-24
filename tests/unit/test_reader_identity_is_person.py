"""Whether an address a `reads_as` mapping names is a person's: an account's verified
email or handle, or a verified alias, read through `resolve_reader`. The read path's check
(`check_persons`, `persons_among`) keeps each answer per process under the org's alias
generation for `grant_cache_ttl_seconds`: a link, an unlink or an alias change in this
process misses it at once, the TTL bounds every other process's, and a read that fails
admits nothing and is not kept, while `check_persons` answers it apart from a person for a
surface that shows it. The write path's check (`refused_persons`) reads uncached and
raises when a read fails. The directory reads are fakes."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.auth import alias_rows, aliases, fail_closed, reader_identity
from server.auth.reader_identity import (
    PersonCheck,
    ReaderIdentity,
    check_persons,
    names_person,
    persons_among,
    refused_persons,
)
from server.core import request_work, ttl_cache

PERSON = "ann@example.com"


async def _admits_nothing(org: str, address: str) -> bool:
    """Whether the read path takes `address` as admitting no bot."""
    return address in await persons_among(org, [address])


class _Directory:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.persons = {PERSON}
        self.down = False
        self.reads: list[str] = []
        monkeypatch.setattr(reader_identity, "resolve_reader", self.resolve)

    async def resolve(self, org: str, subject: str, **_: Any) -> ReaderIdentity | None:
        self.reads.append(subject)
        if self.down:
            raise ConnectionError("directory down")
        emails = frozenset({subject.lower()}) if subject.lower() in self.persons else frozenset()
        return ReaderIdentity(subject, emails, frozenset())


@pytest.fixture
def directory(monkeypatch: pytest.MonkeyPatch) -> _Directory:
    return _Directory(monkeypatch)


@pytest.mark.parametrize(
    ("identity", "person"),
    [
        (ReaderIdentity("ann", frozenset({PERSON}), frozenset()), True),
        (ReaderIdentity("svc@example.com", frozenset(), frozenset()), False),
        # More rows than a read holds, or accounts of several people: not told apart.
        (None, True),
    ],
)
def test_a_person_is_an_address_the_directory_finds_a_contact_for(
    identity: ReaderIdentity | None, person: bool
) -> None:
    assert names_person(identity) is person


async def test_an_answer_is_kept_for_its_org_and_address_in_any_case(
    directory: _Directory,
) -> None:
    assert await _admits_nothing("acme", PERSON) is True
    assert await _admits_nothing("acme", "Ann@Example.com") is True
    assert await _admits_nothing("acme", "svc@example.com") is False
    assert await _admits_nothing("acme", "svc@example.com") is False
    assert directory.reads == [PERSON, "svc@example.com"]
    # Another org reads its own directory.
    assert await _admits_nothing("other", PERSON) is True
    assert directory.reads[-1] == PERSON and len(directory.reads) == 3


async def test_an_alias_change_in_this_process_misses_the_kept_answer_at_once(
    directory: _Directory,
) -> None:
    assert await _admits_nothing("acme", "desk@example.com") is False
    directory.persons.add("desk@example.com")  # proved as a person's alias
    assert await _admits_nothing("acme", "desk@example.com") is False  # kept
    before = aliases.generation("acme")
    aliases.invalidate_org("acme")
    assert aliases.generation("acme") == before + 1
    assert await _admits_nothing("acme", "desk@example.com") is True
    # An invalidation of the org's spellings bumps it too; another org's keeps its own.
    other = aliases.generation("other")
    aliases.invalidate("acme", ["desk@example.com"])
    assert aliases.generation("other") == other


async def test_an_alias_write_bumps_the_orgs_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    inserted: list[Any] = []

    class _CH:
        async def insert(self, table: str, rows: list[Any], **_: Any) -> None:
            inserted.extend(rows)

    monkeypatch.setattr(alias_rows.pg, "enabled", lambda: False)
    monkeypatch.setattr(alias_rows, "get_client", lambda: _CH())
    before = aliases.generation("acme")
    row = alias_rows.AliasRow(
        org="acme",
        person="ann",
        address="desk@example.com",
        origin="admin",
        state="verified",
        entered_by="",
        proved_at=None,
        version=1,
    )
    await alias_rows.write([row])
    assert inserted and aliases.generation("acme") == before + 1


async def test_a_kept_answer_expires_after_the_ttl(
    directory: _Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(ttl_cache.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(reader_identity.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(reader_identity.settings, "grant_cache_ttl_seconds", 30)
    assert await _admits_nothing("acme", "desk@example.com") is False
    directory.persons.add("desk@example.com")
    clock[0] += 29
    assert await _admits_nothing("acme", "desk@example.com") is False
    clock[0] += 2
    assert await _admits_nothing("acme", "desk@example.com") is True


async def test_a_failed_read_admits_nothing_and_is_not_kept(directory: _Directory) -> None:
    directory.down = True
    assert await _admits_nothing("acme", "svc@example.com") is True
    directory.down = False
    assert await _admits_nothing("acme", "svc@example.com") is False
    assert directory.reads == ["svc@example.com", "svc@example.com"]


async def test_the_persons_among_addresses_are_read_once_each(directory: _Directory) -> None:
    found = await persons_among("acme", [PERSON, "svc@example.com", PERSON])
    assert found == frozenset({PERSON})
    assert sorted(directory.reads) == [PERSON, "svc@example.com"]
    assert await persons_among("acme", []) == frozenset()


async def test_kept_answers_are_not_read_again(directory: _Directory) -> None:
    """Fails when a call reads the directory again for an address whose answer is kept:
    every bot request checks the users its mappings name."""
    assert await persons_among("acme", [PERSON, "svc@example.com"]) == frozenset({PERSON})
    read = len(directory.reads)
    assert await persons_among("acme", ["Ann@Example.com", "svc@example.com"]) == frozenset(
        {"Ann@Example.com"}
    )
    assert len(directory.reads) == read
    # Only a miss is read.
    assert await persons_among("acme", [PERSON, "new@example.com"]) == frozenset({PERSON})
    assert directory.reads[read:] == ["new@example.com"]


async def test_an_unread_address_is_answered_apart_from_a_person(directory: _Directory) -> None:
    """Fails when an address whose read failed is reported as a person, so a surface would
    call a service mailbox a person's address during a directory outage, or when the read
    path admits through it without marking the request as the server's failure, which
    would leave the SLOs green while bots read fewer copies."""
    request_work.begin()
    assert await persons_among("acme", ["svc@example.com"]) == frozenset()
    assert not fail_closed.answered_unverified()
    directory.down = True
    found = await check_persons("acme", [PERSON, "svc@example.com", "new@example.com"])
    # A kept answer still holds; the miss could not be read.
    assert found == PersonCheck(persons=frozenset(), unread=frozenset({PERSON, "new@example.com"}))
    # The read path admits through no unread address, and the request is the server's.
    assert await persons_among("acme", [PERSON, "svc@example.com"]) == frozenset({PERSON})
    assert fail_closed.answered_unverified()
    # Not kept: the next read answers.
    directory.down = False
    found = await check_persons("acme", [PERSON, "new@example.com"])
    assert found == PersonCheck(persons=frozenset({PERSON}), unread=frozenset())


async def test_the_write_paths_check_skips_the_cache_and_raises_when_a_read_fails(
    directory: _Directory,
) -> None:
    """Fails when the write path's check answers from the cache, or takes an unread
    address as no person and stores a mapping the directory could not clear."""
    assert await persons_among("acme", [PERSON]) == frozenset({PERSON})
    directory.persons.clear()
    assert await persons_among("acme", [PERSON]) == frozenset({PERSON})  # kept
    assert await refused_persons("acme", [PERSON]) == frozenset()
    directory.persons.add(PERSON)
    assert await refused_persons("acme", [PERSON, "svc@example.com", PERSON]) == frozenset({PERSON})
    directory.down = True
    with pytest.raises(ConnectionError):
        await refused_persons("acme", ["svc@example.com"])


async def test_the_reads_run_at_once_up_to_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a mapping's addresses are looked up one after another, or all at once."""
    in_flight, peak = 0, 0

    async def resolve(org: str, subject: str, **_: Any) -> ReaderIdentity:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1
        return ReaderIdentity(subject, frozenset(), frozenset())

    monkeypatch.setattr(reader_identity, "resolve_reader", resolve)
    addresses = [f"svc{i}@example.com" for i in range(3 * reader_identity._PERSON_READS_AT_ONCE)]
    assert await persons_among("acme", addresses) == frozenset()
    assert peak == reader_identity._PERSON_READS_AT_ONCE
