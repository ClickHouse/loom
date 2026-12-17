"""The share rule's grant read is kept per (org, namespace), not read on every chunk read.

A store member's chunk statements ask `only_org_rule_readers` first, and four legs of one
search ask together. The answer that needs ClickHouse is `outside_grant`; the rest of the
rule (org-readable, restricted) is read live from caches of their own. Kept answers drop
in this process at every grant change (`grant_cache.invalidate`), on another process's
change at the grant watermark's next poll, and by age at the sooner of the grant cache's
TTL and the classification cache's 30 s. A read that failed is never kept.
"""

from __future__ import annotations

import asyncio

import pytest

from server.core import grant_cache
from server.identity.app import namespace_classification, org_rule_readers

ORG = "acme"
NS = "code-widgets-dev"


class _Grants:
    """`outside_grant` as the directory would answer it, counting the reads."""

    def __init__(self) -> None:
        self.answer: bool | Exception = False
        self.reads = 0
        self.gate: asyncio.Event | None = None

    async def __call__(self, org: str, namespace: str) -> bool:
        self.reads += 1
        if self.gate is not None:
            await self.gate.wait()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> _Grants:
    async def _org_readable(org: str, ns: str) -> bool:
        return True

    async def _unrestricted(org: str, ns: str) -> bool:
        return False

    fake = _Grants()
    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", _org_readable)
    monkeypatch.setattr(namespace_classification, "is_restricted", _unrestricted)
    monkeypatch.setattr(org_rule_readers, "outside_grant", fake)
    grant_cache.clear()
    return fake


async def test_the_grant_read_is_kept_between_asks(grants: _Grants) -> None:
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True
    assert grants.reads == 1


async def test_a_no_is_kept_too(grants: _Grants) -> None:
    grants.answer = True
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False
    assert grants.reads == 1


async def test_concurrent_asks_share_one_read(grants: _Grants) -> None:
    grants.gate = asyncio.Event()
    asks = [asyncio.create_task(org_rule_readers.only_org_rule_readers(ORG, NS)) for _ in range(5)]
    await asyncio.sleep(0.05)
    grants.gate.set()
    assert await asyncio.gather(*asks) == [True] * 5
    assert grants.reads == 1


async def test_each_namespace_is_kept_apart(grants: _Grants) -> None:
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    await org_rule_readers.only_org_rule_readers(ORG, NS + "-2")
    await org_rule_readers.only_org_rule_readers("other", NS)
    assert grants.reads == 3


async def test_org_readable_and_restricted_are_read_live(
    grants: _Grants, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the grant read is kept: a classification or access change answers at once."""
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True

    async def _restricted(org: str, ns: str) -> bool:
        return True

    monkeypatch.setattr(namespace_classification, "is_restricted", _restricted)
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False

    async def _not_readable(org: str, ns: str) -> bool:
        return False

    monkeypatch.setattr(namespace_classification, "is_restricted", _unrestricted_again)
    monkeypatch.setattr("server.auth.authz.is_org_readable_code_namespace", _not_readable)
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False
    assert grants.reads == 1


async def _unrestricted_again(org: str, ns: str) -> bool:
    return False


@pytest.mark.parametrize("who", ["subject", "whole org"])
async def test_a_grant_change_in_this_process_drops_the_answer(grants: _Grants, who: str) -> None:
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True
    grants.answer = True
    grant_cache.invalidate(ORG, ["bob@other.test"] if who == "subject" else None)
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False
    assert grants.reads == 2


async def test_another_orgs_change_leaves_it(grants: _Grants) -> None:
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    grant_cache.invalidate("other")
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 1


async def test_a_change_of_groups_or_the_tree_leaves_it(grants: _Grants) -> None:
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    grant_cache.invalidate(ORG, kind=grant_cache.GROUPS)
    grant_cache.invalidate(ORG, kind=grant_cache.COLLECTIONS)
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 1


async def test_a_change_during_a_read_is_not_kept(grants: _Grants) -> None:
    """The read began before the change, so its answer may predate it: it answers its
    askers and is not kept."""
    grants.gate = asyncio.Event()
    ask = asyncio.create_task(org_rule_readers.only_org_rule_readers(ORG, NS))
    await asyncio.sleep(0.05)
    grant_cache.invalidate(ORG)
    grants.gate.set()
    assert await ask is True
    grants.gate = None
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 2


async def test_another_process_change_drops_it_at_the_watermark(
    grants: _Grants, monkeypatch: pytest.MonkeyPatch
) -> None:
    mark = [3]
    monkeypatch.setattr(grant_cache, "mark", lambda org: mark[0])
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 1
    mark[0] = 4  # the poll saw the org's grant count move
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 2


async def test_a_stale_watermark_keeps_nothing(
    grants: _Grants, monkeypatch: pytest.MonkeyPatch
) -> None:
    unread = iter(range(-1, -100, -1))
    monkeypatch.setattr(grant_cache, "mark", lambda org: next(unread))
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 2


async def test_concurrent_asks_at_a_stale_watermark_share_one_read(
    grants: _Grants, monkeypatch: pytest.MonkeyPatch
) -> None:
    unread = iter(range(-1, -100, -1))
    monkeypatch.setattr(grant_cache, "mark", lambda org: next(unread))
    grants.gate = asyncio.Event()
    asks = [asyncio.create_task(org_rule_readers.only_org_rule_readers(ORG, NS)) for _ in range(5)]
    await asyncio.sleep(0.05)
    grants.gate.set()
    assert await asyncio.gather(*asks) == [True] * 5
    assert grants.reads == 1
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 2, "a read begun at a stale watermark is not kept"


async def _settle() -> None:
    """Let reads in flight finish (the clock a test sets does not move the loop's timers)."""
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setattr("server.settings.settings.grant_cache_ttl_seconds", 10.0)
    return now


async def test_an_answer_past_the_grant_ttl_is_served_while_it_is_renewed(
    grants: _Grants, clock: list[float]
) -> None:
    """No ask waits for the grants but the first: past the grant cache's TTL the kept
    answer is served and one read renews it, so a request does not pay the read the
    ten-second boundary would otherwise put in it."""
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    clock[0] += 9.0
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 1
    grants.answer = True  # what the renewing read will find
    clock[0] += 2.0
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True, "the kept answer"
    await _settle()
    assert grants.reads == 2, "one read, started by that ask"
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False, "the renewed answer"
    assert grants.reads == 2


async def test_asks_while_an_answer_is_renewed_share_the_one_renewing_read(
    grants: _Grants, clock: list[float]
) -> None:
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    clock[0] += 11.0
    grants.gate = asyncio.Event()
    for _ in range(4):
        assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True
    grants.gate.set()
    await _settle()
    assert grants.reads == 2


async def test_no_answer_is_served_past_the_classification_snapshots_age(
    grants: _Grants, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever the grant cache's TTL is, the answer is never older than
    `namespace_classification.TTL_S` when it answers an ask."""
    monkeypatch.setattr("server.settings.settings.grant_cache_ttl_seconds", 600.0)
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    clock[0] += namespace_classification.TTL_S - 1
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 1
    clock[0] += 2.0
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 2


async def test_a_renewing_read_that_fails_leaves_the_answer_until_its_bound_then_fails_closed(
    grants: _Grants, clock: list[float]
) -> None:
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    grants.answer = RuntimeError("ClickHouse is away")
    clock[0] += 11.0
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True
    await _settle()
    assert grants.reads == 2
    clock[0] += 5.0
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True, "still inside the bound"
    await _settle()
    assert grants.reads == 3, "the failed renewal is tried again, not remembered"
    clock[0] += namespace_classification.TTL_S
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False, "past the bound"


async def test_a_change_drops_an_answer_that_is_being_renewed(
    grants: _Grants, clock: list[float]
) -> None:
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    clock[0] += 11.0
    grants.gate = asyncio.Event()
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True
    grant_cache.invalidate(ORG)  # the renewing read began before the change
    grants.answer = True
    grants.gate.set()
    await _settle()
    grants.gate = None
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False
    assert grants.reads == 3


async def test_a_failed_read_fails_closed_and_is_not_kept(
    grants: _Grants, caplog: pytest.LogCaptureFixture
) -> None:
    grants.answer = RuntimeError("ClickHouse is away")
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is False
    assert grants.reads == 2, "a failure is read again, not remembered"
    grants.answer = False
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True
    assert grants.reads == 3


async def test_a_failed_read_fails_every_ask_that_shared_it_and_the_next_reads_again(
    grants: _Grants,
) -> None:
    grants.gate = asyncio.Event()
    grants.answer = RuntimeError("ClickHouse is away")
    asks = [asyncio.create_task(org_rule_readers.only_org_rule_readers(ORG, NS)) for _ in range(3)]
    await asyncio.sleep(0.05)
    grants.gate.set()
    assert await asyncio.gather(*asks) == [False] * 3
    assert grants.reads == 1
    grants.answer = False
    assert await org_rule_readers.only_org_rule_readers(ORG, NS) is True


async def test_clearing_the_grant_cache_drops_it(grants: _Grants) -> None:
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    grant_cache.clear()
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    assert grants.reads == 2


async def test_a_registration_reads_the_grants_afresh(
    grants: _Grants,
) -> None:
    """`admits_only_org_rule`, which a registration decides by, does not take the kept
    answer."""
    await org_rule_readers.only_org_rule_readers(ORG, NS)
    grants.answer = True
    assert (
        await org_rule_readers.admits_only_org_rule(ORG, NS, org_readable=True, restricted=False)
        is False
    )
    assert grants.reads == 2


async def test_the_directory_reads_that_decide_inside_are_sequential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`outside_grant` is kept under a watermark that moved because of a write; a replica
    that lags the write would keep a stale "inside" for the whole age. Every statement of
    the read (people, directory, creator) therefore reads with sequential consistency."""
    from server.core.ch import sequential_reads_active
    from server.identity.store import grants as grants_repo

    seen: list[bool] = []

    class _Person:
        subject = "bob@other.test"
        also: tuple[str, ...] = ()
        role = "viewer"
        status = "active"

    async def people_page(*_a: object, **_k: object) -> list[_Person]:
        seen.append(sequential_reads_active())
        return [_Person()]

    async def org_principals(*_a: object, **_k: object) -> set[str]:
        seen.append(sequential_reads_active())
        return set()

    async def registered_creator(*_a: object, **_k: object) -> None:
        seen.append(sequential_reads_active())
        return None

    monkeypatch.setattr(grants_repo, "people_page", people_page)
    monkeypatch.setattr(grants_repo, "org_principals", org_principals)
    monkeypatch.setattr(grants_repo, "registered_creator", registered_creator)
    assert await org_rule_readers.outside_grant(ORG, NS) is True
    assert seen == [True, True, True]
