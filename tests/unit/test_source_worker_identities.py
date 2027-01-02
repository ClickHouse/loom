"""Identity turns: a source assigned with `identity_stream` is offered a turn that reads
its users and groups, before a due document turn and only to a claim that asks for one
and paces its reads, under the `identity` method class of the source's budget. Each page
of `knowledge.source.worker.put_identities` records the users as entity records (a
verified email the only contact) and, on a mirrored source, stores the groups' members
with the turn's start as their read time; the last page of a whole turn retires the
groups it did not send and writes the source's over-cap row. The registry, the sync
states, the lease table, the membership rows and the entity records are in memory."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest

from server.core import keyed_hash
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    OverloadedError,
    ValidationError,
)
from server.core.upstream_budget import BudgetKey
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerBudget,
    KnowledgeSourceWorkerIdentityGroup,
    KnowledgeSourceWorkerPutIdentitiesInput,
    KnowledgeSourceWorkerRenewInput,
)
from server.knowledge.app import identity_stream, source_draw
from server.knowledge.app import source_worker_identities as handler
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import with_options
from server.knowledge.domain.group_cap import ALL_READERS, CAP_GROUP, GROUP_MEMBERS_MAX
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.knowledge.store.group_members import membership_row
from server.memory.app.entity_records import PutResult
from server.memory.domain.entity_kinds import EntitySpec, MatchKeySpec
from server.observability import metrics
from server.settings import settings
from tests.unit.principals import acting_as
from tests.unit.test_source_worker_mirrored import MIRROR
from tests.unit.test_source_worker_mirrored import mirror as mirror  # the fixture
from tests.unit.test_source_worker_ops import (
    BOUND,
    DIGEST,
    HOME,
    INTERVAL,
    ORG,
    START,
    _claim,
    _commit,
    _put,
    _stored,
    _worker,
    _World,
)
from tests.unit.test_source_worker_ops import library as library  # the fixture
from tests.unit.test_source_worker_ops import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

THROTTLED = {"status": 429, "headers": {"retry-after": "30"}}
SPEC = EntitySpec(
    key_pattern="[a-z0-9]{1,32}",
    names=["name"],
    match_keys=[MatchKeySpec(name="email", contact=True)],
    person=True,
)


class _Records:
    """The entity kind spec and the records `put_records` was asked to write."""

    def __init__(self) -> None:
        self.spec: EntitySpec | None = SPEC
        self.calls: list[dict[str, Any]] = []
        self.answer = PutResult(0, 0, (), {}, {})
        self.raises: Exception | None = None


class _Groups:
    """The membership rows by (mirror, source id, group): the newest each, as FINAL
    reads them, built by the store's own row builder."""

    membership_row = staticmethod(membership_row)

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.inserts: list[list[dict[str, Any]]] = []
        self.version = 0
        self.cap_fails = False

    async def version_for(self, org: str, mirror: str, source_id: str, **_: Any) -> int:
        self.version += 1
        return self.version

    async def insert(self, rows: list[dict[str, Any]], **_: Any) -> None:
        if rows:
            self.inserts.append(rows)
        for row in rows:
            self.rows[(row["namespace"], row["source_id"], row["group"])] = dict(row)

    async def holds_cap(self, org: str, mirror: str, source_id: str, **_: Any) -> bool:
        row = self.rows.get((mirror, source_id, CAP_GROUP))
        return row is not None and not row["deleted"]

    async def older_than(
        self, org: str, mirror: str, source_id: str, before: datetime, *, limit: int, **_: Any
    ) -> list[str]:
        found = sorted(
            group
            for (ns, sid, group), row in self.rows.items()
            if (ns, sid) == (mirror, source_id)
            and group != CAP_GROUP
            and not row["deleted"]
            and row["read_at"] < before
        )
        return found[:limit]

    async def over_cap_members(
        self, org: str, mirror: str, source_id: str, *, cap: int, bound: int, **_: Any
    ) -> list[str]:
        if self.cap_fails:
            raise TimeoutError
        counts: dict[str, int] = {}
        for (ns, sid, group), row in self.rows.items():
            if (ns, sid) == (mirror, source_id) and group != CAP_GROUP and not row["deleted"]:
                for one in row["members"]:
                    counts[one] = counts.get(one, 0) + 1
        return sorted(m for m, n in counts.items() if n > cap)[:bound]


@pytest.fixture
def stream(world: _World, monkeypatch: pytest.MonkeyPatch) -> tuple[_Records, _Groups]:
    records, groups = _Records(), _Groups()

    async def entity_kind(org: str, namespace: str, kind: str) -> EntitySpec | None:
        return records.spec if kind == "person" else None

    async def put_records(*args: Any, **kwargs: Any) -> PutResult:
        org, namespace, kind, origin, rows = args
        records.calls.append({"namespace": namespace, "kind": kind, "origin": origin, "rows": rows})
        records.calls[-1].update(kwargs)
        if records.raises is not None:
            raise records.raises
        return records.answer

    async def ensure() -> None:
        keyed_hash.set_entity_key(b"k" * keyed_hash.ENTITY_KEY_BYTES)

    monkeypatch.setattr(keyed_hash, "_label_keys", {})
    monkeypatch.setattr(identity_stream.entity_key, "ensure", ensure)
    monkeypatch.setattr(identity_stream, "entity_kind", entity_kind)
    monkeypatch.setattr(identity_stream, "put_records", put_records)
    monkeypatch.setattr(identity_stream, "store", groups)
    monkeypatch.setattr(handler, "store", turns.store)
    monkeypatch.setattr(handler, "utc_now", lambda: world.now)
    return records, groups


class _Counter:
    """An OpenTelemetry counter: what it was told to add."""

    def __init__(self) -> None:
        self.added: list[tuple[int, dict[str, str]]] = []

    def add(self, n: int, attributes: dict[str, str]) -> None:
        self.added.append((n, attributes))


@pytest.fixture
def group_cap_counter(monkeypatch: pytest.MonkeyPatch) -> _Counter:
    """`loom.knowledge.access.group_cap`, as the real `record_group_cap` feeds it."""
    counter = _Counter()
    monkeypatch.setattr(metrics, "_access_group_cap", counter)
    return counter


@pytest.fixture
def identity_turns(monkeypatch: pytest.MonkeyPatch) -> _Counter:
    """`loom.knowledge.identity.turns`, as the real `record_identity_turn` feeds it."""
    counter = _Counter()
    monkeypatch.setattr(metrics, "_identity_turns", counter)
    return counter


def _identity_source(world: _World, *, mirrored: bool = True, **changes: Any) -> Any:
    access = {"access": MIRRORED_ACCESS, "permission_lag_bound_s": 7200} if mirrored else {}
    row = world.assign(**access, **changes)
    return world.write(with_options(row, identity_stream=True))


def _identity_claim(**fields: Any) -> Any:
    answer = _claim(kinds=["documents", "identities"], budget_want_rps=1.0, **fields)
    assert answer.status == "claimed" and answer.turn_kind == "identities"
    return answer


async def _put_page(claim: str, seq: int = 1, **fields: Any) -> Any:
    body = {"org": ORG, "namespace": HOME, "name": "notes", "claim": claim, "seq": seq, **fields}
    with acting_as(_worker()):
        return await handler.handle_knowledge_source_worker_put_identities(
            KnowledgeSourceWorkerPutIdentitiesInput(**body)
        )


def _page(claim: str, seq: int = 1, **fields: Any) -> Any:
    return asyncio.run(_put_page(claim, seq, **fields))


def _renew(claim: str) -> Any:
    body: dict[str, Any] = {"org": ORG, "namespace": HOME, "name": "notes", "claim": claim}

    async def call() -> Any:
        with acting_as(_worker()):
            return await turns.handle_knowledge_source_worker_renew(
                KnowledgeSourceWorkerRenewInput(**body, budget_want_rps=1.0)
            )

    return asyncio.run(call())


def _claim_lost(call: Any) -> None:
    with pytest.raises(LoomServerError) as refused:
        call()
    assert refused.value.to_detail()["code"] == "CLAIM_LOST"


def _key(world: _World, method_class: str) -> BudgetKey:
    credential, upstream = source_draw.key_parts(world.rows["notes"])
    return BudgetKey(ORG, credential, upstream, method_class)


def _state(world: _World) -> schedule.IdentityState:
    return schedule.identity_state(world.detail())


# -- claims ------------------------------------------------------------------------


def test_only_a_claim_that_asks_and_paces_is_offered_an_identity_turn(
    world: _World, upstream_budgets: FakeBudgets
) -> None:
    _identity_source(world, mirrored=False)
    for fields in ({}, {"budget_want_rps": 1.0}, {"kinds": ["documents", "identities"]}):
        answer = _claim(**fields)
        assert (answer.status, answer.turn_kind) == ("claimed", "documents")
        assert answer.claim.startswith("w1.")
        _commit(answer.claim, done=True, listing="complete")
        world.tick(INTERVAL)


def test_an_identity_turn_comes_first_and_draws_on_its_own_method_class(
    world: _World, upstream_budgets: FakeBudgets
) -> None:
    _identity_source(world, mirrored=False)
    answer = _identity_claim()
    assert answer.claim.startswith("i1.")
    source = answer.source
    assert (source.items, source.excluded, source.checkpoint, source.full) == ([], [], "", True)
    assert answer.budget is not None and answer.budget.rps > 0
    assert list(upstream_budgets.holds(_key(world, "identity"))) == [turns._holder(answer.claim)]
    assert not upstream_budgets.holds(_key(world, "default"))
    # The source's one turn lease is held: no document turn starts beside it.
    assert _claim().status == "none"


def test_an_identity_claim_answered_undelivered_gives_its_lease_and_share_back(
    world: _World, upstream_budgets: FakeBudgets
) -> None:
    """Fails when the claim of an identity turn whose answer did not reach the worker keeps
    the turn lease or the share of its own method class, `identity`: a release that ended
    the documents' share would leave the identity one held until its lease ends."""
    from server.core import request_tail, request_work
    from server.knowledge.api.models_source_worker import KnowledgeSourceWorkerClaimInput

    _identity_source(world, mirrored=False)

    async def run() -> Any:
        request_work.begin()
        tail = request_tail._Tail(ends_response=True)
        token = request_tail._tail.set(tail)
        try:
            with acting_as(_worker()):
                answer = await turns.handle_knowledge_source_worker_claim(
                    KnowledgeSourceWorkerClaimInput(
                        org=ORG,
                        readers=["pages"],
                        profile_digests=[DIGEST],
                        kinds=["documents", "identities"],
                        budget_want_rps=1.0,
                    )
                )
            assert world.leases and upstream_budgets.holds(_key(world, "identity"))
        finally:
            request_tail._tail.reset(token)
        await request_tail._response_ended(tail, False)
        return answer

    answer = asyncio.run(run())
    assert (answer.status, answer.turn_kind) == ("claimed", "identities")
    assert world.leases == {}
    assert not upstream_budgets.holds(_key(world, "identity"))


def test_an_identity_claim_names_the_page_step_the_settings_hold(
    world: _World, upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an identity claim answers the model's default floor and retries rather
    than the live settings at the claim, which a document claim answers."""
    _identity_source(world, mirrored=False)
    monkeypatch.setattr(settings, "knowledge_page_size_floor", 5)
    monkeypatch.setattr(settings, "knowledge_page_retries", 0)
    source = _identity_claim().source
    assert (source.page_size_floor, source.page_retries) == (5, 0)


def test_an_identity_turns_renewal_and_pages_draw_on_its_own_method_class(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    """Fails when an identity claim's renewal, or a page that asks for a share and
    reports a rate limit, reserves or teaches the class of the source's document reads
    (`default`): its upstream reads would spend that share."""
    _identity_source(world, mirrored=False)
    claim = _identity_claim().claim
    identity, documents = _key(world, "identity"), _key(world, "default")
    renewed = _renew(claim)
    assert renewed.budget.rps > 0
    assert list(upstream_budgets.holds(identity)) == [turns._holder(claim)]
    answer = _page(claim, budget_want_rps=1.0, rate_limit_answers=[THROTTLED])
    assert answer.budget is not None and answer.budget.rps == 0.0
    assert upstream_budgets.paused(identity) == pytest.approx(30.0, abs=1.0)
    assert documents not in upstream_budgets.rows


def test_a_budget_that_grants_nothing_holds_identities_and_offers_documents(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _identity_source(world, mirrored=False)

    async def nothing(self: Any, want: float) -> KnowledgeSourceWorkerBudget:
        return KnowledgeSourceWorkerBudget(rps=0.0, ends_in_s=30.0, paused_for_s=120.0)

    monkeypatch.setattr(turns.TurnBudget, "lease", nothing)
    answer = _claim(kinds=["documents", "identities"], budget_want_rps=1.0)
    assert (answer.status, answer.turn_kind) == ("claimed", "documents")
    held = _state(world)
    assert (
        held.not_before == (world.now.replace(microsecond=0) + timedelta(seconds=120)).isoformat()
    )


def test_each_claim_kind_is_lost_at_the_other_kinds_ops(
    world: _World, library: Any, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    _identity_source(world, mirrored=False)
    identities = _identity_claim().claim
    _claim_lost(lambda: _commit(identities))
    _claim_lost(lambda: _stored(identities))
    _claim_lost(lambda: _put(identities))
    _page(identities, done=True, complete=True)
    documents = _claim().claim
    assert documents.startswith("w1.")
    _claim_lost(lambda: _page(documents))


# -- pages -------------------------------------------------------------------------


def _users() -> list[dict[str, Any]]:
    return [
        {"id": "u1", "name": "Ana", "email": " Ana@Example.com ", "email_verified": True},
        {"id": "u2", "name": "Ben", "email": "ben@example.com", "email_verified": False},
        {"id": "u3", "name": "Cy"},
    ]


def test_only_a_verified_email_becomes_a_contact_match_value(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    records, _groups = stream
    _identity_source(world, mirrored=False)
    claim = _identity_claim().claim
    out = _page(claim, users=_users())
    (call,) = records.calls
    assert (call["namespace"], call["kind"], call["origin"]) == (HOME, "person", "stream:notes")
    assert call["actor"] == "process:identity-stream" and call["source_class"] == "external"
    contacts = [bool(row.keep_out_hashes) for row in call["rows"]]
    assert contacts == [True, False, False]
    assert out.users_unverified == 2


def test_a_kind_the_namespace_does_not_define_records_nobody(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    records, _groups = stream
    records.spec = None
    _identity_source(world, mirrored=False)
    claim = _identity_claim().claim
    out = _page(claim, users=_users())
    assert out.users_status == "kind_unknown" and records.calls == []
    # The users sent without a verified email are counted whatever was written.
    assert out.users_unverified == 2
    # The state keeps it past a later page's `ok`, and the sync answer shows it.
    records.spec = SPEC
    assert _page(claim, 2, users=_users(), done=True, complete=True).users_status == "ok"
    from server.knowledge.app import sources as source_ops

    sync = source_ops._assigned_sync(world.rows["notes"], world.detail(), world.now)
    assert sync.identities is not None and sync.identities.users_status == "kind_unknown"


@pytest.mark.parametrize(
    "raised",
    [
        OverloadedError("rollout", retry_after_s=30, reason="rollout_incomplete"),
        OverloadedError("keep-out list unread", retry_after_s=60),
    ],
)
def test_records_that_cannot_be_written_now_are_pending_and_groups_still_land(
    world: _World, upstream_budgets: FakeBudgets, mirror: Any, stream: Any, raised: Exception
) -> None:
    records, groups = stream
    records.raises = raised
    mirror.live = MIRROR
    _identity_source(world)
    out = _page(_identity_claim().claim, users=_users(), groups=[{"id": "eng"}])
    assert out.users_status == "records_pending" and out.groups_written == 1
    assert out.users_unverified == 2
    assert groups.rows


def test_another_refusal_of_records_is_not_swallowed(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    records, _groups = stream
    records.raises = ValidationError("no", reason="namespace_kind")
    _identity_source(world, mirrored=False)
    with pytest.raises(ValidationError):
        _page(_identity_claim().claim, users=_users())


def test_every_refused_record_counts_once_and_names_nobody(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    records, _groups = stream
    records.answer = PutResult(1, 0, ("u9",), {"person_excluded": 2, "foreign_origin": 1}, {})
    _identity_source(world, mirrored=False)
    out = _page(_identity_claim().claim, users=_users())
    assert (out.users_written, out.users_refused) == (1, 3)
    assert "u9" not in out.model_dump_json()


def test_the_users_refused_are_answered_by_their_position(world: _World, stream: Any) -> None:
    """Fails when the positions of the users whose entity records were refused, which the
    org identity source's page does not count again, miss one `record_input` could not
    build or name a position other than that of the user `put_records` refused."""
    records, _groups = stream
    records.answer = PutResult(1, 0, (), {"person_excluded": 1}, {}, refused_rows=(1,))
    src = _identity_source(world, mirrored=False)
    users = [
        SimpleNamespace(id=uid, name="", email=f"{uid}@example.com", email_verified=True)
        for uid in ("u1", "Not A Key!", "u3")
    ]
    written = identity_stream.Written()
    assert asyncio.run(identity_stream.write_users(src, users, written)) == {1, 2}
    assert written.users_refused == 2


def test_members_are_stored_normalized_and_an_incomplete_group_admits_nobody(
    world: _World, upstream_budgets: FakeBudgets, mirror: Any, stream: Any
) -> None:
    _records, groups = stream
    mirror.live = MIRROR
    src = _identity_source(world)
    claimed_at = world.now
    claim = _identity_claim().claim
    world.tick(5)
    out = _page(
        claim,
        groups=[
            {"id": " Eng@Example.com ", "members": ["Ana@Example.com", "ana@example.com", "x"]},
            {"id": "ops", "members": ["ben@example.com"], "complete": False},
        ],
    )
    assert (out.groups_written, out.groups_incomplete) == (2, 1)
    eng = groups.rows[(MIRROR, src.source_id, "eng@example.com")]
    assert eng["members"] == ["ana@example.com"]
    assert eng["read_at"] == claimed_at
    assert groups.rows[(MIRROR, src.source_id, "ops")]["members"] == []


def test_groups_written_into_a_live_mirror_set_the_latch_first(
    world: _World,
    upstream_budgets: FakeBudgets,
    mirror: Any,
    stream: Any,
    mirror_latch_world: Any,
) -> None:
    """Fails when a page of groups is stored in a mirror the namespace already has without
    the deployment's mirror latch set first, or is stored when the latch cannot be set."""
    _records, groups = stream
    mirror.live = MIRROR
    src = _identity_source(world)
    claim = _identity_claim().claim
    world.tick(5)
    eng = {"id": "eng@example.com", "members": ["ana@example.com"]}
    mirror_latch_world.fault = "wrong_engine"
    with pytest.raises(BackendUnavailableError):
        _page(claim, groups=[eng])
    assert groups.rows == {} and not mirror_latch_world.enabled
    mirror_latch_world.fault = ""
    assert _page(claim, groups=[eng]).groups_written == 1
    assert mirror_latch_world.enabled
    assert groups.rows[(MIRROR, src.source_id, "eng@example.com")]["members"] == ["ana@example.com"]


def test_a_blank_or_repeated_group_id_is_counted_as_not_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a group dropped for a blank id, or for an id the page already sent, is
    left out of every count: the counts would fall short of the groups sent."""
    store = _Groups()
    monkeypatch.setattr(identity_stream, "store", store)
    src: Any = SimpleNamespace(
        org=ORG, access=MIRRORED_ACCESS, mirror=MIRROR, source_id="s1", name="notes"
    )
    eng = SimpleNamespace(id="eng", members=["a@example.com"], complete=True)
    again = SimpleNamespace(id=" ENG ", members=["b@example.com"], complete=True)
    blank = SimpleNamespace(id="  ", members=["c@example.com"], complete=True)
    written = identity_stream.Written()
    fit = asyncio.run(
        identity_stream.write_groups(src, [eng, again, blank], START, written, room=9)
    )
    assert fit
    assert (written.groups_written, written.groups_incomplete) == (1, 2)
    assert store.rows[(MIRROR, "s1", "eng")]["members"] == ["a@example.com"]


def test_a_member_longer_than_an_email_is_refused_without_echoing_it() -> None:
    long = "a" * 321 + "@example.com"
    with pytest.raises(pydantic.ValidationError) as refused:
        KnowledgeSourceWorkerIdentityGroup.model_validate(
            {"id": "eng", "members": ["ana@example.com", long]}
        )
    assert long not in str(refused.value)


def test_a_group_past_one_rows_members_is_sent_incomplete_and_room_bounds_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page with a group of more members than one row holds is refused; the worker
    sends such a group incomplete, with none, and it is stored with no member."""
    members = [f"m{n}@example.com" for n in range(GROUP_MEMBERS_MAX + 1)]
    with pytest.raises(pydantic.ValidationError):
        KnowledgeSourceWorkerIdentityGroup.model_validate({"id": "big", "members": members})
    store = _Groups()
    monkeypatch.setattr(identity_stream, "store", store)
    src: Any = SimpleNamespace(
        org=ORG, access=MIRRORED_ACCESS, mirror=MIRROR, source_id="s1", name="notes"
    )
    big = KnowledgeSourceWorkerIdentityGroup.model_validate({"id": "big", "complete": False})
    small = KnowledgeSourceWorkerIdentityGroup.model_validate(
        {"id": "small", "members": ["a@example.com"]}
    )
    written = identity_stream.Written()
    fit = asyncio.run(identity_stream.write_groups(src, [big, small], START, written, room=1))
    # Only one group fits the turn's room; the one sent incomplete is stored empty.
    assert not fit
    assert written.groups_incomplete == 2 and written.groups_written == 1
    assert store.rows[(MIRROR, "s1", "big")]["members"] == []
    assert (MIRROR, "s1", "small") not in store.rows


def test_a_group_sent_incomplete_past_the_room_is_counted_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a group sent incomplete that also sorts past the turn's room counts
    twice in `groups_incomplete`."""
    store = _Groups()
    monkeypatch.setattr(identity_stream, "store", store)
    src: Any = SimpleNamespace(
        org=ORG, access=MIRRORED_ACCESS, mirror=MIRROR, source_id="s1", name="notes"
    )
    whole = SimpleNamespace(id="a", members=["a@example.com"], complete=True)
    partial = SimpleNamespace(id="z", members=["z@example.com"], complete=False)
    written = identity_stream.Written()
    fit = asyncio.run(identity_stream.write_groups(src, [whole, partial], START, written, room=1))
    assert not fit
    assert (written.groups_written, written.groups_incomplete) == (1, 1)
    assert (MIRROR, "s1", "z") not in store.rows


def test_a_namespace_source_stores_no_group(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    _records, groups = stream
    _identity_source(world, mirrored=False)
    out = _page(_identity_claim().claim, groups=[{"id": "eng", "members": ["a@example.com"]}])
    assert (out.groups_written, out.groups_skipped) == (0, 1) and not groups.rows


def _seed(groups: _Groups, src: Any, names: list[str], read_at: datetime) -> None:
    for name in names:
        groups.rows[(MIRROR, src.source_id, name)] = {
            "namespace": MIRROR,
            "source_id": src.source_id,
            "group": name,
            "members": ["ana@example.com"],
            "read_at": read_at,
            "deleted": False,
        }


def test_a_whole_turn_retires_what_it_did_not_send_and_writes_the_over_cap_row(
    world: _World,
    upstream_budgets: FakeBudgets,
    mirror: Any,
    stream: Any,
    monkeypatch: pytest.MonkeyPatch,
    group_cap_counter: _Counter,
) -> None:
    _records, groups = stream
    mirror.live = MIRROR
    monkeypatch.setattr(settings, "knowledge_identity_max_groups_per_reader", 1)
    monkeypatch.setattr(identity_stream, "RETIRE_PAGE", 2)
    src = _identity_source(world)
    _seed(groups, src, ["old-1", "old-2", "old-3"], world.now - timedelta(seconds=3600))
    claimed_at = world.now
    claim = _identity_claim().claim
    world.tick(5)
    members = ["ana@example.com", "ben@example.com"]
    first = _page(claim, groups=[{"id": "eng", "members": members}])
    assert first.groups_retired == 0
    last = _page(
        claim,
        2,
        groups=[{"id": "ops", "members": ["ana@example.com"]}],
        done=True,
        complete=True,
    )
    assert last.groups_retired == 3
    live = {g for (_m, _s, g), row in groups.rows.items() if not row["deleted"]}
    assert live == {"eng", "ops", CAP_GROUP}
    over = groups.rows[(MIRROR, src.source_id, CAP_GROUP)]
    assert over["members"] == ["ana@example.com"]
    assert over["read_at"] == claimed_at
    assert group_cap_counter.added == [(1, {"outcome": "exceeded"})]
    state = _state(world)
    assert (state.read_at, state.status) == (claimed_at.isoformat(), "ok")
    assert (state.users, state.groups) == (0, 2)
    # The turn ended: its lease is free, and the retry of its last page writes nothing.
    assert not world.leases
    again = _page(claim, 2, done=True, complete=True)
    assert again.groups_retired == 0 and again.next_due_s == last.next_due_s


def test_a_failed_turn_retires_nothing_and_still_counts_the_over_cap_row(
    world: _World,
    upstream_budgets: FakeBudgets,
    mirror: Any,
    stream: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a turn that did not end whole retires a group it did not send, or
    leaves the source without a count over every group it holds, the unsent ones too."""
    _records, groups = stream
    mirror.live = MIRROR
    monkeypatch.setattr(settings, "knowledge_identity_max_groups_per_reader", 1)
    src = _identity_source(world)
    _seed(groups, src, ["old-1"], world.now - timedelta(seconds=3600))
    claimed_at = world.now
    claim = _identity_claim().claim
    members = ["ana@example.com"]
    out = _page(claim, groups=[{"id": "eng", "members": members}], done=True, error="timeout")
    assert out.groups_retired == 0
    assert not groups.rows[(MIRROR, src.source_id, "old-1")]["deleted"]
    over = groups.rows[(MIRROR, src.source_id, CAP_GROUP)]
    assert (over["members"], over["read_at"]) == (["ana@example.com"], claimed_at)
    state = _state(world)
    assert (state.read_at, state.status, state.failures) == ("", "failed", 1)


def test_a_first_turns_groups_admit_nobody_before_its_last_page_counts_them(
    world: _World, upstream_budgets: FakeBudgets, mirror: Any, stream: Any
) -> None:
    """Fails when a source's first stored groups come without an over-cap row, so they
    admit readers past the cap until the turn's last page, or never when it ends early;
    or when a later page of the turn, or a source that holds one, writes another."""
    _records, groups = stream
    mirror.live = MIRROR
    src = _identity_source(world)
    claim = _identity_claim().claim
    _page(claim, groups=[{"id": "eng", "members": ["ana@example.com"]}])
    cap = (MIRROR, src.source_id, CAP_GROUP)
    assert groups.rows[cap]["members"] == [ALL_READERS]
    assert groups.inserts[0][-1]["group"] == CAP_GROUP  # in the page's own insert
    _page(claim, 2, groups=[{"id": "ops", "members": ["ana@example.com"]}])
    assert [row["group"] for row in groups.inserts[1]] == ["ops"]
    # The turn stops without its last page: its groups stay behind the placeholder.
    assert groups.rows[cap]["members"] == [ALL_READERS]


def test_the_page_that_stores_a_sources_first_groups_writes_the_placeholder(
    world: _World, upstream_budgets: FakeBudgets, mirror: Any, stream: Any
) -> None:
    """Fails when a first page that stores no group, its names all blank, keeps every
    later page of the turn from writing the over-cap row that caps every reader."""
    _records, groups = stream
    mirror.live = MIRROR
    src = _identity_source(world)
    claim = _identity_claim().claim
    _page(claim, groups=[{"id": "  ", "members": ["ana@example.com"]}])
    assert not groups.inserts
    _page(claim, 2, groups=[{"id": "eng", "members": ["ana@example.com"]}])
    assert [row["group"] for row in groups.inserts[0]] == ["eng", CAP_GROUP]
    assert groups.rows[(MIRROR, src.source_id, CAP_GROUP)]["members"] == [ALL_READERS]


def test_an_identity_turn_whose_lease_lapses_waits_and_the_document_turn_runs(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    """Fails when an identity turn that stopped without its last page is offered again,
    ahead of the source's document turn, as soon as its lease lapses."""
    _identity_source(world, mirrored=False)
    _identity_claim()
    world.tick(BOUND + 1)
    answer = _claim(kinds=["documents", "identities"], budget_want_rps=1.0)
    assert (answer.status, answer.turn_kind) == ("claimed", "documents")
    state = _state(world)
    assert state.failures == 1 and state.not_before > world.now.isoformat()


def test_a_turn_under_way_shows_failed_and_a_lapsed_one_counts_at_the_next_claim(
    world: _World, upstream_budgets: FakeBudgets, stream: Any, identity_turns: _Counter
) -> None:
    """Fails when the sync answer shows an earlier turn's end beside the counts of the
    turn under way, or when a turn whose lease lapsed with no last page is never counted
    in `loom.knowledge.identity.turns`."""
    from server.knowledge.app import sources as source_ops

    def due() -> None:
        shown = source_ops._assigned_sync(world.rows["notes"], world.detail(), world.now)
        assert shown.identities is not None
        world.tick(
            (datetime.fromisoformat(shown.identities.due_at) - world.now).total_seconds() + 1
        )

    _identity_source(world, mirrored=False)
    _page(_identity_claim().claim, users=_users(), done=True, complete=True)
    due()
    _page(_identity_claim().claim, users=_users()[:1])
    shown = source_ops._assigned_sync(world.rows["notes"], world.detail(), world.now)
    assert shown.identities is not None
    assert (shown.identities.status, shown.identities.users) == ("failed", 1)
    assert identity_turns.added == [(1, {"outcome": "ok"})]
    due()
    _identity_claim()
    assert identity_turns.added == [(1, {"outcome": "ok"}), (1, {"outcome": "failed"})]


def test_a_source_past_the_groups_one_turn_stores_is_counted_every_turn(
    world: _World,
    upstream_budgets: FakeBudgets,
    mirror: Any,
    stream: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a source with more groups than one turn stores, which never ends whole,
    is never capped."""
    _records, groups = stream
    mirror.live = MIRROR
    monkeypatch.setattr(settings, "knowledge_identity_max_groups_per_reader", 1)
    monkeypatch.setattr(identity_stream, "IDENTITY_GROUPS_PER_SOURCE", 1)
    src = _identity_source(world)
    _seed(groups, src, ["old-1"], world.now - timedelta(seconds=3600))
    claim = _identity_claim().claim
    sent = [{"id": name, "members": ["ana@example.com"]} for name in ("a", "b")]
    out = _page(claim, groups=sent, done=True, complete=True)
    assert (out.groups_written, out.groups_incomplete, out.groups_retired) == (1, 1, 0)
    assert groups.rows[(MIRROR, src.source_id, CAP_GROUP)]["members"] == ["ana@example.com"]
    assert _state(world).status == "partial"


def test_a_mirrored_sources_first_groups_make_its_mirror(
    world: _World, upstream_budgets: FakeBudgets, mirror: Any, stream: Any
) -> None:
    """Fails when the first identity turn of a mirrored source whose namespace has no
    mirror yet skips its groups and still ends whole."""
    _records, groups = stream
    src = _identity_source(world)
    claim = _identity_claim().claim
    sent = [{"id": "eng", "members": ["ana@example.com"]}]
    out = _page(claim, groups=sent, done=True, complete=True)
    assert (out.groups_written, out.groups_skipped, mirror.made) == (1, 0, 1)
    assert groups.rows[(MIRROR, src.source_id, "eng")]["members"] == ["ana@example.com"]
    assert _state(world).status == "ok"


def test_an_unreadable_cap_count_caps_everyone_and_ends_the_turn_partial(
    world: _World,
    upstream_budgets: FakeBudgets,
    mirror: Any,
    stream: Any,
    group_cap_counter: _Counter,
) -> None:
    _records, groups = stream
    groups.cap_fails = True
    mirror.live = MIRROR
    src = _identity_source(world)
    claim = _identity_claim().claim
    _page(claim, groups=[{"id": "eng", "members": ["a@example.com"]}], done=True, complete=True)
    assert groups.rows[(MIRROR, src.source_id, CAP_GROUP)]["members"] == [ALL_READERS]
    assert group_cap_counter.added == [(1, {"outcome": "unreadable"})]
    state = _state(world)
    assert (state.read_at, state.status) == ("", "partial")


def test_a_page_that_landed_writes_nothing_again(
    world: _World, upstream_budgets: FakeBudgets, mirror: Any, stream: Any
) -> None:
    records, groups = stream
    mirror.live = MIRROR
    _identity_source(world)
    claim = _identity_claim().claim
    _page(claim, users=_users(), groups=[{"id": "eng"}])
    writes = (len(records.calls), len(groups.inserts), world.state_writes)
    again = _page(claim, users=_users(), groups=[{"id": "eng"}])
    assert (len(records.calls), len(groups.inserts), world.state_writes) == writes
    assert again.groups_written == 0
    assert _state(world).seq == 1


def test_a_copy_of_a_page_that_lands_while_it_is_written_counts_once(
    world: _World,
    upstream_budgets: FakeBudgets,
    mirror: Any,
    stream: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two deliveries of one page both find it not landed before they write: the one
    that takes the sources lease second writes no state, so the turn's counts, which
    bound the room left for its groups, hold the page once."""
    mirror.live = MIRROR
    _identity_source(world)
    claim = _identity_claim().claim
    page: dict[str, Any] = {"users": _users(), "groups": [{"id": "eng"}]}
    lease, racing = source_ops.sources_lease, True

    @asynccontextmanager
    async def raced(org: str, namespace: str, **kwargs: Any) -> AsyncIterator[None]:
        nonlocal racing
        if racing:  # the copy runs whole before this delivery takes the lease
            racing = False
            await _put_page(claim, **page)
        async with lease(org, namespace, **kwargs):
            yield

    monkeypatch.setattr(source_ops, "sources_lease", raced)
    writes = world.state_writes
    _page(claim, **page)
    state = _state(world)
    assert (state.seq, state.users, state.groups) == (1, len(_users()), 1)
    assert world.state_writes == writes + 1


def test_an_error_needs_done_and_a_known_code(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    _identity_source(world, mirrored=False)
    claim = _identity_claim().claim
    for fields in ({"error": "timeout"}, {"done": True, "error": "nope"}, {"complete": True}):
        with pytest.raises(ValidationError):
            _page(claim, **fields)


def test_the_sync_answer_shows_the_identity_clock(
    world: _World, upstream_budgets: FakeBudgets, stream: Any
) -> None:
    from server.knowledge.app import sources as source_ops

    src = _identity_source(world, mirrored=False)
    claim = _identity_claim().claim
    _page(claim, users=_users(), done=True, complete=True)
    sync = source_ops._assigned_sync(world.rows["notes"], world.detail(), world.now)
    assert sync.identities is not None
    assert (sync.identities.status, sync.identities.users) == ("ok", 3)
    assert sync.identities.read_at == _state(world).read_at
    plain = world.assign("plain")
    assert source_ops._assigned_sync(plain, {}, world.now).identities is None
    assert json.loads(world.states["notes"]["detail"])["identities"]["read_at"]
    assert src.identity_stream


@pytest.mark.parametrize("mirrored", [True, False], ids=["mirrored", "namespace"])
def test_a_page_of_a_mirrored_source_s_identity_turn_is_marked(
    world: _World, upstream_budgets: FakeBudgets, stream: Any, mirror: Any, mirrored: bool
) -> None:
    """Fails when a `put_identities` call that proves an identity turn of a mirrored
    source is left unmarked, so every reader of the namespace's spend reads its row, with
    its timing and the size of its answer. A namespace source's page stays unmarked; both
    book to the source whose turn they proved."""
    from server.core import request_work, source_context

    src = _identity_source(world, mirrored=mirrored)
    claim = _identity_claim().claim

    async def run() -> tuple[bool, dict[str, str]]:
        request_work.begin()
        await _put_page(claim, users=_users())
        return request_work.mirror_marked(), source_context.ledger_args()

    assert asyncio.run(run()) == (mirrored, {"source_id": src.source_id})
