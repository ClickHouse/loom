"""An identity turn: a backend that reads users and groups asks for identity turns, sends
what its identity reader reads in pages of the op's bounds, each upstream page a step of
the turn's share, and a document turn never calls the identity reader."""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator
from typing import Any, Literal

from loom_source_worker.budget import FEATURE
from loom_source_worker.sync import (
    GROUPS_PER_PUT,
    IDENTITY_RESERVE_S,
    MEMBERS_PER_GROUP,
    USERS_PER_PUT,
    SyncLimits,
    run_turn,
)
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import (
    IdentityGroup,
    IdentityPage,
    IdentityUser,
    Page,
    ReaderError,
    SourceReader,
    SyncDocument,
)
from turn_fakes import DIGEST
from turn_fakes import Loom as DocumentLoom

SOURCE = {
    "namespace": "team",
    "name": "directory",
    "source_id": "source-1",
    "reader": "people",
    "ref": "conn",
    "generation": 1,
    "profile_digest": DIGEST,
    "selection": "listed",
    "changed_since": False,
    "items": [],
    "full": True,
    "checkpoint": "",
    "access": "mirrored",
}


class _Clock:
    """A clock that moves only when the turn sleeps."""

    def __init__(self) -> None:
        self.t = 1000.0

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


class IdentityLoom:
    """`LoomOps` whose claims answer one identity turn of `team/directory`, with `budget`
    as the turn's share and as every renewal's."""

    org = "acme"

    def __init__(self, *, budget: dict[str, Any] | None = None, turn_ends_in_s: int = 600) -> None:
        self.budget, self.turn_ends_in_s = budget, turn_ends_in_s
        self.ops: list[tuple[str, dict[str, Any]]] = []

    def sent(self, op: str) -> list[dict[str, Any]]:
        return [arguments for name, arguments in self.ops if name == op]

    def _share(self, arguments: dict[str, Any], answer: dict[str, Any]) -> dict[str, Any]:
        if self.budget is not None and "budget_want_rps" in arguments:
            answer["budget"] = dict(self.budget)
        return answer

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Any = ("documents",)
    ) -> dict[str, Any]:
        self.ops.append(("claim", {"kinds": list(kinds)}))
        answer: dict[str, Any] = {
            "status": "claimed",
            "claim": "i1.1.claim",
            "turn_ends_in_s": self.turn_ends_in_s,
            "turn_kind": "identities",
            "source": dict(SOURCE),
            "server_features": [FEATURE],
        }
        if self.budget is not None:
            answer["budget"] = dict(self.budget)
        return answer

    async def put_identities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.ops.append(("put_identities", arguments))
        return self._share(arguments, {"status": "ok"})

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.ops.append(("renew", arguments))
        return self._share(arguments, {"source_id": "source-1"})

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("an identity turn lists no copy")

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("an identity turn uploads no document")

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("an identity turn ends with its last page")


class _NoDocuments:
    """A document reader whose listing is one empty page, and which also has an identity
    read that no document turn may call."""

    budgeted = True

    def __init__(self, directory: Directory) -> None:
        self.directory = directory

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        yield Page(items=[], gone=[], checkpoint="", complete=True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        raise AssertionError("nothing is listed")

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        return "unknown"

    def identities(self, *, deadline: float) -> AsyncIterator[IdentityPage]:
        return self.directory.identities(deadline=deadline)


class Directory:
    """A backend that reads users and groups: its identity reader answers `pages`, one
    upstream call each, then raises `fail` when one is given."""

    def __init__(
        self, pages: list[IdentityPage], *, present: bool = True, fail: ReaderError | None = None
    ) -> None:
        self.pages, self.present, self.fail = pages, present, fail
        self.read = 0

    async def identity_reader(self, binding: SyncBinding) -> Directory | None:
        assert binding.namespace == "team" and binding.name == "directory"
        return self if self.present else None

    async def identities(self, *, deadline: float) -> AsyncIterator[IdentityPage]:
        for page in self.pages:
            self.read += 1
            yield page
        if self.fail is not None:
            raise self.fail

    async def bind(self, binding: SyncBinding) -> SourceReader:
        return _NoDocuments(self)

    async def still_bound(self, binding: SyncBinding) -> bool:
        return True

    def qualification_plan(self, binding: SyncBinding) -> None:
        return None


def _users(start: int, count: int) -> tuple[IdentityUser, ...]:
    return tuple(
        IdentityUser(f"u{n}", name=f"User {n}", email=f"u{n}@example.com", email_verified=True)
        for n in range(start, start + count)
    )


def _turn(loom: Any, backend: Any, clock: _Clock | None = None) -> Any:
    clock = clock or _Clock()
    return asyncio.run(
        run_turn(
            loom,
            backend,
            readers=["people"],
            digests=[DIGEST],
            limits=SyncLimits(),
            now=clock.now,
            sleep=clock.sleep,
            rand=random.Random(7),
        )
    )


def test_a_backend_that_reads_identities_asks_for_identity_turns() -> None:
    loom = IdentityLoom()
    _turn(loom, Directory([]))
    assert loom.sent("claim") == [{"kinds": ["documents", "identities"]}]


def test_the_pages_are_put_in_order_and_the_last_ends_the_turn_complete() -> None:
    eng = IdentityGroup("eng@example.com", members=("u0@example.com",))
    pages = [IdentityPage(users=_users(0, 2)), IdentityPage(groups=(eng,))]
    loom = IdentityLoom()
    report = _turn(loom, Directory(pages))
    puts = loom.sent("put_identities")
    assert (report.outcome, report.error) == ("done", "")
    assert [p["seq"] for p in puts] == [1]
    last = puts[-1]
    assert (last["done"], last["complete"], last["error"]) == (True, True, "")
    assert [u["id"] for u in last["users"]] == ["u0", "u1"]
    assert last["groups"] == [
        {"id": "eng@example.com", "members": ["u0@example.com"], "complete": True}
    ]
    assert report.counts == {"users": 2, "groups": 1}


def test_a_put_carries_at_most_the_ops_bounds() -> None:
    groups = tuple(IdentityGroup(f"g{n}@example.com") for n in range(GROUPS_PER_PUT + 1))
    pages = [IdentityPage(users=_users(0, USERS_PER_PUT + 1)), IdentityPage(groups=groups)]
    loom = IdentityLoom()
    _turn(loom, Directory(pages))
    puts = loom.sent("put_identities")
    assert [len(p["users"]) for p in puts] == [USERS_PER_PUT, 1, 0]
    assert [len(p["groups"]) for p in puts] == [0, GROUPS_PER_PUT, 1]
    assert [p["seq"] for p in puts] == [1, 2, 3] and puts[-1]["done"]


def test_a_group_past_one_rows_members_is_sent_incomplete() -> None:
    members = tuple(f"m{n}@example.com" for n in range(MEMBERS_PER_GROUP + 1))
    loom = IdentityLoom()
    _turn(loom, Directory([IdentityPage(groups=(IdentityGroup("big", members=members),))]))
    (group,) = loom.sent("put_identities")[-1]["groups"]
    assert (group["members"], group["complete"]) == ([], False)


def test_a_member_longer_than_an_email_is_left_out() -> None:
    long = "a" * 321 + "@example.com"
    members = ("u0@example.com", long)
    loom = IdentityLoom()
    _turn(loom, Directory([IdentityPage(groups=(IdentityGroup("eng", members=members),))]))
    (group,) = loom.sent("put_identities")[-1]["groups"]
    assert (group["members"], group["complete"]) == (["u0@example.com"], True)


def test_no_identity_reader_ends_the_turn_at_once() -> None:
    loom = IdentityLoom()
    report = _turn(loom, Directory([IdentityPage(users=_users(0, 1))], present=False))
    (only,) = loom.sent("put_identities")
    assert (only["done"], only["complete"], only["error"]) == (True, False, "no_identity_reader")
    assert report.error == "no_identity_reader"


def test_a_reader_error_ends_the_turn_with_its_code_and_what_was_read() -> None:
    loom = IdentityLoom()
    backend = Directory([IdentityPage(users=_users(0, 1))], fail=ReaderError("timeout"))
    report = _turn(loom, backend)
    (only,) = loom.sent("put_identities")
    assert (only["done"], only["complete"], only["error"]) == (True, False, "timeout")
    assert [u["id"] for u in only["users"]] == ["u0"]
    assert report.error == "timeout"


def test_each_page_waits_for_the_share_and_a_renewal_rides_the_put_of_held_pages() -> None:
    clock = _Clock()
    loom = IdentityLoom(budget={"rps": 1.0, "ends_in_s": 2.0})
    pages = [IdentityPage(users=_users(n, 1)) for n in range(6)]
    report = _turn(loom, Directory(pages), clock)
    puts = loom.sent("put_identities")
    assert report.error == ""
    # One page a second at most, and the share of 2 s was renewed on the way.
    assert clock.t - 1000.0 >= 5
    renewing = [p for p in puts[:-1] if "budget_want_rps" in p]
    assert renewing and all(p["users"] for p in renewing)
    assert not loom.sent("renew")
    assert sum(len(p["users"]) for p in puts) == 6 and puts[-1]["complete"]


def test_the_turns_deadline_ends_it_rate_limited() -> None:
    clock = _Clock()
    loom = IdentityLoom(budget={"rps": 0.01, "ends_in_s": 600.0}, turn_ends_in_s=60)
    pages = [IdentityPage(users=_users(n, 1)) for n in range(3)]
    report = _turn(loom, Directory(pages), clock)
    last = loom.sent("put_identities")[-1]
    assert (last["done"], last["complete"], last["error"]) == (True, False, "rate_limited")
    assert report.error == "rate_limited"


def test_the_turn_stops_reading_in_time_for_its_last_pages_count() -> None:
    """Fails when an identity turn reads into the time its last page may take on the
    server, which counts the source's readers past the group cap there: a document
    turn's commit reserve leaves too little for that count."""
    loom = IdentityLoom(
        budget={"rps": 0.1, "ends_in_s": 600.0}, turn_ends_in_s=IDENTITY_RESERVE_S + 15
    )
    pages = [IdentityPage(users=_users(n, 1)) for n in range(3)]
    report = _turn(loom, Directory(pages))
    (last,) = loom.sent("put_identities")
    # A page every 10 s: the third falls past the turn's 15 s of reading.
    assert [u["id"] for u in last["users"]] == ["u0", "u1"]
    assert (last["done"], last["error"], report.error) == (True, "rate_limited", "rate_limited")


class _BothLoom(DocumentLoom):
    """The scripted document server, answering a claim that names its kinds."""

    def __init__(self) -> None:
        super().__init__(reader="people")
        self.kinds: list[str] = []

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Any = ("documents",)
    ) -> dict[str, Any]:
        self.kinds = list(kinds)
        return await super().claim(readers, digests)


def test_a_document_turn_never_reads_identities() -> None:
    loom = _BothLoom()
    backend = Directory([IdentityPage(users=_users(0, 1))])
    report = _turn(loom, backend)
    assert loom.kinds == ["documents", "identities"]
    assert report.outcome == "done" and loom.sent("commit")
    assert backend.read == 0


def test_a_backend_without_identities_asks_for_documents_alone() -> None:
    class _Plain:
        async def bind(self, binding: SyncBinding) -> SourceReader:
            raise AssertionError("no turn runs")

        async def still_bound(self, binding: SyncBinding) -> bool:
            return True

        def qualification_plan(self, binding: SyncBinding) -> None:
            return None

    loom = IdentityLoom()
    report = _turn(loom, _Plain())
    assert loom.sent("claim") == [{"kinds": ["documents"]}]
    assert report.outcome == "stopped" and not loom.sent("put_identities")
