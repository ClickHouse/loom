"""An identity turn: a backend that reads users and groups asks for identity turns, sends
what its identity reader reads in pages of the op's bounds, each upstream page a step of
the turn's share, and a document turn never calls the identity reader."""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

import jsonschema
import pytest
from loom_source_worker import sync
from loom_source_worker.budget import FEATURE
from loom_source_worker.loom_client import LoomError
from loom_source_worker.sync import (
    EMAILS_PER_GROUP,
    EMAILS_PER_USER,
    GROUPS_PER_PUT,
    HELD_GROUPS_PER_GROUP,
    HELD_GROUPS_PER_PUT,
    IDENTITY_PUT_MIN_BYTES,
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
from turn_fakes import DIGEST, closed
from turn_fakes import Loom as DocumentLoom

# `put_identities`' input as the server's model declares it, every object closed: a put
# with a key the op does not take, or past one of its bounds, fails the turn's test.
_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())
_PUT = jsonschema.Draft202012Validator(
    closed(_WIRE["knowledge.source.worker.put_identities"]["input"])
)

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
        _PUT.validate({"org": self.org, **arguments})  # with the org the client adds
        self.ops.append(("put_identities", arguments))
        return self._share(arguments, {"status": "ok"})

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self.ops.append(("renew", arguments))
        return self._share(arguments, {"source_id": "source-1"})

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("an identity turn lists no copy")

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("an identity turn uploads no document")

    async def put_batch(self, arguments: dict[str, Any], *, key: str) -> dict[str, Any]:
        raise AssertionError("an identity turn uploads no document")

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        raise AssertionError("an identity turn ends with its last page")


class _NoDocuments:
    """A document reader whose listing is one empty page, and which also has an identity
    read that no document turn may call."""

    budgeted = True
    absence_retires = True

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


def _bytes(most: int | None) -> SyncLimits:
    return SyncLimits(max_put_bytes=most)


def _turn(
    loom: Any, backend: Any, clock: _Clock | None = None, limits: SyncLimits | None = None
) -> Any:
    clock = clock or _Clock()
    return asyncio.run(
        run_turn(
            loom,
            backend,
            readers=["people"],
            digests=[DIGEST],
            limits=limits or SyncLimits(),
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


def test_a_directorys_addresses_deactivations_and_held_groups_are_sent() -> None:
    long = "a" * 321 + "@example.com"
    ana = IdentityUser(
        "u0",
        email="ana@example.com",
        email_verified=True,
        emails=("ana@old.example.com", "", long, "ana@old.example.com", "a.n@example.com"),
        active=False,
    )
    eng = IdentityGroup(
        "eng",
        members=("ana@example.com",),
        display_name="Engineering",
        emails=("eng@example.com", "", long),
        member_groups=("platform", "", "x" * 321, "platform", "infra"),
    )
    loom = IdentityLoom()
    _turn(loom, Directory([IdentityPage(users=_users(1, 1) + (ana,), groups=(eng,))]))
    last = loom.sent("put_identities")[-1]
    # A user or group the reader gives none of these sends the row it always sent.
    assert last["users"] == [
        {"id": "u1", "name": "User 1", "email": "u1@example.com", "email_verified": True},
        {
            "id": "u0",
            "name": "",
            "email": "ana@example.com",
            "email_verified": True,
            "emails": ["ana@old.example.com", "a.n@example.com"],
            "active": False,
        },
    ]
    assert last["groups"] == [
        {
            "id": "eng",
            "members": ["ana@example.com"],
            "complete": True,
            "display_name": "Engineering",
            "emails": ["eng@example.com"],
            "member_groups": ["platform", "infra"],
        }
    ]


def test_a_users_and_a_groups_addresses_and_a_display_name_past_the_ops_bounds_are_cut() -> None:
    many = tuple(f"a{n}@example.com" for n in range(EMAILS_PER_USER + 5))
    user = IdentityUser("u0", email="u0@example.com", email_verified=True, emails=many)
    group = IdentityGroup("eng", emails=many, display_name="E" * 300)
    loom = IdentityLoom()
    _turn(loom, Directory([IdentityPage(users=(user,), groups=(group,))]))
    last = loom.sent("put_identities")[-1]
    assert last["users"][0]["emails"] == list(many[:EMAILS_PER_USER])
    assert last["groups"][0]["emails"] == list(many[:EMAILS_PER_GROUP])
    assert last["groups"][0]["display_name"] == "E" * 256


def test_a_put_carries_at_most_the_channels_bytes() -> None:
    users = tuple(
        IdentityUser(
            f"u{n}",
            email=f"u{n}@example.com",
            email_verified=True,
            emails=tuple(f"u{n}.{k}@example.com" for k in range(10)),
        )
        for n in range(100)
    )
    groups = tuple(
        IdentityGroup(f"g{n}", members=tuple(f"u{k}@example.com" for k in range(100)))
        for n in range(20)
    )
    loom = IdentityLoom()
    _turn(
        loom,
        Directory([IdentityPage(users=users, groups=groups)]),
        limits=_bytes(IDENTITY_PUT_MIN_BYTES),
    )
    puts = loom.sent("put_identities")
    assert len(puts) > 2 and all(len(json.dumps(p)) <= IDENTITY_PUT_MIN_BYTES for p in puts)
    assert [u["id"] for p in puts for u in p["users"]] == [u.id for u in users]
    assert [len(g["members"]) for p in puts for g in p["groups"]] == [100] * 20
    assert puts[-1]["complete"]


def test_without_a_channel_bound_a_put_carries_at_most_the_identity_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sync, "IDENTITY_PUT_BYTES", IDENTITY_PUT_MIN_BYTES)
    groups = tuple(
        IdentityGroup(f"g{n}", member_groups=tuple(f"h{k}" for k in range(300))) for n in range(30)
    )
    loom = IdentityLoom()
    _turn(loom, Directory([IdentityPage(groups=groups)]), limits=_bytes(None))
    puts = loom.sent("put_identities")
    assert len(puts) > 2 and all(len(json.dumps(p)) <= IDENTITY_PUT_MIN_BYTES for p in puts)
    assert [len(g["member_groups"]) for p in puts for g in p["groups"]] == [300] * 30


def test_a_row_too_long_for_a_put_alone_is_narrowed() -> None:
    # JSON writes each of these characters as 6 bytes, so each address is over 1.6 KiB.
    long = tuple(f"{'é' * 280}.{k}@example.com" for k in range(30))
    user = IdentityUser("u0", email="u0@example.com", email_verified=True, emails=long)
    group = IdentityGroup(
        "eng",
        members=long,
        display_name="Engineering",
        emails=long[:2],
        member_groups=("platform",),
    )
    loom = IdentityLoom()
    report = _turn(
        loom,
        Directory([IdentityPage(users=(user,), groups=(group,))]),
        limits=_bytes(IDENTITY_PUT_MIN_BYTES),
    )
    last = loom.sent("put_identities")[-1]
    # Only narrower: no other address, and a group without its own addresses that admits
    # nobody.
    assert last["users"] == [
        {"id": "u0", "name": "", "email": "u0@example.com", "email_verified": True}
    ]
    assert last["groups"] == [
        {"id": "eng", "members": [], "complete": False, "display_name": "Engineering"}
    ]
    assert (last["complete"], report.counts) == (True, {"users": 1, "groups": 1})


def test_a_group_holding_more_groups_than_one_carries_is_sent_incomplete() -> None:
    held = tuple(f"g{n}" for n in range(HELD_GROUPS_PER_GROUP + 1))
    big = IdentityGroup(
        "big", members=("u0@example.com",), emails=("big@example.com",), member_groups=held
    )
    loom = IdentityLoom()
    _turn(loom, Directory([IdentityPage(groups=(big,))]))
    (group,) = loom.sent("put_identities")[-1]["groups"]
    # It admits nobody, as a group past one row's members does; its addresses still go.
    assert group == {
        "id": "big",
        "members": [],
        "complete": False,
        "emails": ["big@example.com"],
    }


def test_a_put_carries_at_most_the_ops_held_groups_in_all() -> None:
    per = HELD_GROUPS_PER_PUT // HELD_GROUPS_PER_GROUP
    held = tuple(f"h{n}" for n in range(HELD_GROUPS_PER_GROUP))
    groups = tuple(IdentityGroup(f"g{n}", member_groups=held) for n in range(per + 1))
    loom = IdentityLoom()
    _turn(loom, Directory([IdentityPage(groups=groups)]))
    puts = loom.sent("put_identities")
    assert [len(p["groups"]) for p in puts] == [per, 1]
    assert all(
        sum(len(g["member_groups"]) for g in p["groups"]) <= HELD_GROUPS_PER_PUT for p in puts
    )


def _longest(row: str, field: str) -> int:
    """The longest `field` of the op's `row` (`IdentityUser`, `IdentityGroup`)."""
    defs = _WIRE["knowledge.source.worker.put_identities"]["input"]["$defs"]
    longest: int = defs[f"KnowledgeSourceWorker{row}"]["properties"][field]["maxLength"]
    return longest


def test_the_longest_rows_fit_the_shortest_put_a_turn_runs_with() -> None:
    # JSON writes this character longest: a 12-byte surrogate pair.
    wide = "\U0010ffff"
    addresses = tuple(wide * 300 + str(k) for k in range(60))
    user = IdentityUser(
        wide * _longest("IdentityUser", "id"),
        name=wide * _longest("IdentityUser", "name"),
        email=wide * _longest("IdentityUser", "email"),
        email_verified=True,
        active=False,
        emails=addresses,
    )
    group = IdentityGroup(
        wide * _longest("IdentityGroup", "id"),
        members=addresses,
        display_name=wide * _longest("IdentityGroup", "display_name"),
        emails=addresses,
        member_groups=addresses,
    )
    loom = IdentityLoom()
    report = _turn(
        loom,
        Directory([IdentityPage(users=(user,), groups=(group,))]),
        limits=_bytes(IDENTITY_PUT_MIN_BYTES),
    )
    puts = loom.sent("put_identities")
    assert (puts[-1]["complete"], report.counts) == (True, {"users": 1, "groups": 1})
    sent = [row for p in puts for row in (*p["users"], *p["groups"])]
    # Each fits the room a put leaves beside its frame, whatever the frame's length.
    room = IDENTITY_PUT_MIN_BYTES - sync._IDENTITY_FRAME_BYTES
    assert all(len(json.dumps(row)) + 2 <= room for row in sent)
    assert [sorted(row) for row in sent] == [
        ["active", "email", "email_verified", "id", "name"],
        ["complete", "display_name", "id", "members"],
    ]


@pytest.mark.parametrize("most", [0, 1, IDENTITY_PUT_MIN_BYTES - 1])
def test_a_channel_too_short_for_the_longest_row_ends_the_turn_before_it_reads(
    most: int,
) -> None:
    directory = Directory([IdentityPage(users=_users(0, 2))])
    loom = IdentityLoom()
    report = _turn(loom, directory, limits=_bytes(most))
    (only,) = loom.sent("put_identities")
    # No put ends the turn complete, so the server retires none of the source's rows.
    assert (only["done"], only["complete"], only["error"]) == (True, False, "internal")
    assert (only["users"], only["groups"], directory.read) == ([], [], 0)
    assert (report.error, report.counts) == ("internal", {"users": 0, "groups": 0})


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


class _Refusing(IdentityLoom):
    """An identity server that refuses the puts before the last, the last put, or both."""

    def __init__(self, *, pages: bool = False, last: bool = False) -> None:
        super().__init__()
        self.pages, self.last = pages, last

    async def put_identities(self, arguments: dict[str, Any]) -> dict[str, Any]:
        refused = self.last if arguments["done"] else self.pages
        if refused:
            raise LoomError("BACKEND_UNAVAILABLE")
        return await super().put_identities(arguments)


def test_an_identity_turn_loom_refuses_names_its_code_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)

    def lines() -> list[str]:
        logged = [r.getMessage() for r in caplog.records if r.name.startswith("loom_source")]
        return [line for line in logged if " code=" in line]

    # A put before the last is refused: the identity status says only `failed`.
    report = _turn(
        _Refusing(pages=True), Directory([IdentityPage(users=_users(0, USERS_PER_PUT + 1))])
    )
    assert (report.outcome, report.error) == ("done", "internal")
    assert lines() == ["identity turn failed: source='team/directory' code=BACKEND_UNAVAILABLE"]
    # The last put is refused: the identity status stays `failed`, as its claim left it.
    caplog.clear()
    report = _turn(_Refusing(last=True), Directory([IdentityPage(users=_users(0, 1))]))
    assert report.outcome == "stopped"
    assert lines() == [
        "identity turn not committed: source='team/directory' code=BACKEND_UNAVAILABLE"
    ]


class _NoSource(IdentityLoom):
    """An identity server whose claim answer leaves its source out."""

    async def claim(
        self, readers: list[str], digests: list[str], kinds: Any = ("documents",)
    ) -> dict[str, Any]:
        answer = await super().claim(readers, digests, kinds)
        del answer["source"]
        return answer


def test_an_identity_claim_answer_the_engine_does_not_read_is_logged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(sync, "_claim_failed_logged_at", {})
    loom = _NoSource()
    report = _turn(loom, Directory([]))
    assert report.outcome == "stopped" and loom.sent("put_identities") == []
    lines = [r.getMessage() for r in caplog.records if r.name.startswith("loom_source")]
    assert lines == ["source claim failed: code=UNREADABLE"]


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
