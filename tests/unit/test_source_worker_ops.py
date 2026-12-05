"""knowledge.source.worker.claim and .commit: a worker subject opens and closes one turn
of a source assigned to it. Who is answered, that one source has one turn, what ends a
turn, and what a commit leaves in the source's sync state. The registry, the sync states
and the lease table are in memory, on a clock the test moves."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core import ratelimit, shielded
from server.core.errors import LoomServerError
from server.core.ratelimit import DEFAULT_LIMITS, DEFAULT_ORG_LIMITS, Limit, Limiter, op_class_for
from server.knowledge.api.models_source_worker import (
    KnowledgeSourceWorkerClaimInput,
    KnowledgeSourceWorkerCommitInput,
)
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceSyncNowInput,
)
from server.knowledge.app import source_worker_turns as turns
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain.assigned_source import (
    AssignedItem,
    AssignedSourceConfig,
    encode_assigned_source,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.sources import TurnHolder
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from tests.unit.principals import acting_as, principal

ORG = "acme"
WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "sa:host-control"
DIGEST = "ab" * 32
START = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
BOUND = 600
INTERVAL = 900


class _World:
    """The registry rows, the sync states, the lease table and the clock."""

    def __init__(self) -> None:
        self.now = START
        self.rows: dict[str, KnowledgeSource] = {}
        self.states: dict[str, dict[str, str]] = {}
        self.state_writes = 0
        self.leases: dict[str, tuple[str, datetime, float]] = {}
        self.retiring: set[str] = set()
        self.reads: list[tuple[str, str, str]] = []
        # The buckets a poll draws, refilled by the same clock.
        self.limiter = Limiter(clock=lambda: (self.now - START).total_seconds())
        self._version = 100

    def assign(self, name: str = "notes", **changes: Any) -> KnowledgeSource:
        """Write the assignment `name`, as `worker_assign` would: a new row version."""
        fields: dict[str, Any] = {
            "version": 1,
            "reader": "pages",
            "ref": "notes-1",
            "generation": 1,
            "profile_digest": DIGEST,
            "selection": "selected",
            "changed_since": False,
            "max_documents": 2000,
            "paused": False,
        }
        row = encode_assigned_source(
            org=ORG,
            namespace=HOME,
            name=name,
            source_id=f"11111111-2222-4333-8444-{len(name):012d}",
            worker_subject=WORKER,
            registrant=HOST,
            config=AssignedSourceConfig(**{**fields, **changes}),
            items=(AssignedItem(id="page-1"), AssignedItem(id="page-2")),
        )
        return self.write(row)

    def write(self, row: KnowledgeSource) -> KnowledgeSource:
        self._version += 1
        self.rows[row.name] = dataclasses.replace(row, version=self._version)
        return self.rows[row.name]

    def detail(self, name: str = "notes") -> dict[str, Any]:
        return json.loads(self.states.get(name, {}).get("detail") or "{}")

    def tick(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    # -- the store's functions ---------------------------------------------------

    async def assigned_to(
        self, org: str, namespace: str, subject: str, *, limit: int
    ) -> list[KnowledgeSource]:
        self.reads.append((org, namespace, subject))
        found = [
            row
            for row in self.rows.values()
            if (row.org, row.namespace, row.worker_subject) == (org, namespace, subject)
            and row.active
        ]
        return sorted(found, key=lambda row: row.name)[:limit]

    async def get_source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        row = self.rows.get(name)
        return row if row and (row.org, row.namespace) == (org, namespace) and row.active else None

    async def list_sources(self, org: str, namespace: str) -> list[KnowledgeSource]:
        return [row for row in self.rows.values() if row.active]

    async def read_states(self, org: str, namespace: str, names: list[str]) -> dict[str, Any]:
        return {name: self.states[name] for name in names if name in self.states}

    async def write_state(
        self, org: str, namespace: str, name: str, *, state_value: str, detail: dict[str, Any]
    ) -> None:
        self.state_writes += 1
        self.states[name] = {"state_value": state_value, "detail": json.dumps(detail)}

    async def turn_holder(self, lease_name: str) -> TurnHolder | None:
        held = self.leases.get(lease_name)
        if held is None:
            return None
        holder, taken, ttl = held
        return TurnHolder(holder, taken, taken + timedelta(seconds=ttl) < self.now)

    async def release_turn(self, lease_name: str, holder: str) -> None:
        if self.leases.get(lease_name, ("",))[0] == holder:
            del self.leases[lease_name]

    async def directory_row(self, org: str, namespace: str) -> Any:
        from server.knowledge.store.sources import DirectoryRow

        return DirectoryRow(inactive=False, claimed_at_signup=False)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    fake = _World()

    class Lease:
        def __init__(self, name: str, *, ttl_s: float, holder: str, **_: Any) -> None:
            self.name, self.ttl_s, self.holder = name, ttl_s, holder

        async def attempt(self) -> bool:
            held = await fake.turn_holder(self.name)
            if held is not None and not held.stale:
                return False
            fake.leases[self.name] = (self.holder, fake.now, self.ttl_s)
            return True

        async def release(self) -> None:
            await fake.release_turn(self.name, self.holder)

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        yield

    async def retiring(src: KnowledgeSource) -> bool:
        return src.source_id in fake.retiring

    monkeypatch.setattr(ratelimit, "get_limiter", lambda: fake.limiter)
    monkeypatch.setattr(turns, "store", fake)
    monkeypatch.setattr(source_ops, "store", fake)
    monkeypatch.setattr(turns.leases, "Lease", Lease)
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(source_ops, "_retirement_pending", retiring)
    monkeypatch.setattr(turns, "utc_now", lambda: fake.now)
    monkeypatch.setattr(source_ops, "utc_now", lambda: fake.now)
    monkeypatch.setattr(settings, "knowledge_source_sync_max_pass_seconds", BOUND)
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", INTERVAL)
    monkeypatch.setattr(settings, "knowledge_source_sync_full_interval_seconds", 86_400)
    return fake


def _worker(subject: str = WORKER, **fields: Any) -> Any:
    return principal("writer", subject=subject, namespaces=(HOME,), **fields)


def _claim(auth: Any = None, **changes: Any) -> Any:
    body = {"org": ORG, "readers": ["pages"], "profile_digests": [DIGEST], **changes}

    async def call() -> Any:
        with acting_as(_worker() if auth is None else auth):
            return await turns.handle_knowledge_source_worker_claim(
                KnowledgeSourceWorkerClaimInput(**body)
            )

    return asyncio.run(call())


def _commit(
    claim: str, seq: int = 1, *, auth: Any = None, name: str = "notes", **fields: Any
) -> Any:
    body = {"org": ORG, "namespace": HOME, "name": name, "claim": claim, "seq": seq, **fields}

    async def call() -> Any:
        with acting_as(_worker() if auth is None else auth):
            return await turns.handle_knowledge_source_worker_commit(
                KnowledgeSourceWorkerCommitInput(**body)
            )

    return asyncio.run(call())


def _lost(claim: str, seq: int = 1, **fields: Any) -> None:
    with pytest.raises(LoomServerError) as refused:
        _commit(claim, seq, **fields)
    assert (refused.value.status_code, refused.value.to_detail()["code"]) == (409, "CLAIM_LOST")


def _done(claim: str, seq: int = 1, **fields: Any) -> Any:
    return _commit(claim, seq, done=True, **{"listing": "complete", **fields})


def _sync_now(**fields: Any) -> Any:
    async def call() -> Any:
        with acting_as(principal("writer", subject="wes", namespaces=(HOME,))):
            return await source_ops.handle_knowledge_source_sync_now(
                KnowledgeSourceSyncNowInput(org=ORG, namespace=HOME, name="notes", **fields)
            )

    return asyncio.run(call())


def test_another_subject_sees_no_source(world: _World) -> None:
    """Fails when a subject the source is not assigned to is offered its turn, or can
    commit to a turn whose claim it holds."""
    world.assign()
    other = _worker("sa:fleet:other")
    answer = _claim(other)
    assert (answer.status, answer.claim, answer.source) == ("none", "", None)
    assert answer.retry_after_s == INTERVAL and answer.attention == []
    # It read its own home, never the namespace the source lives in.
    assert world.reads == [(ORG, "fleet-other", "sa:fleet:other")]
    # A writer of the namespace who is not the worker subject, and the same subject
    # string in another org, are answered the same.
    assert _claim(principal("writer", subject="wes", namespaces=(HOME,))).status == "none"
    assert _claim(_worker(org="other-org")).status == "none"

    claim = _claim().claim
    assert _commit(claim).status == "ok"  # the sentinel: the worker's own commit lands
    writes = world.state_writes
    for stranger in (other, principal("admin", subject=HOST, namespaces=(HOME,))):
        with pytest.raises(LoomServerError) as refused:
            _commit(claim, 2, auth=stranger, checkpoint="theirs")
        assert refused.value.to_detail()["code"] == "CLAIM_LOST"
    assert world.state_writes == writes and world.detail()["checkpoint"] == ""


def test_an_empty_worker_subject_claims_nothing(world: _World) -> None:
    """Fails when a row whose `worker_subject` a build without the column emptied is
    offered to a caller with no subject, or takes that caller's commit."""
    row = world.assign()
    claim = _claim().claim
    world.rows["notes"] = dataclasses.replace(row, worker_subject="")
    nobody = _worker("")
    assert _claim(nobody).status == "none"
    assert world.reads[-1][2] == WORKER  # the caller with no subject read nothing
    writes = world.state_writes
    with pytest.raises(LoomServerError) as refused:
        _commit(claim, auth=nobody)
    assert refused.value.to_detail()["code"] == "CLAIM_LOST"
    _lost(claim)  # and the subject it once named is no longer its worker
    assert world.state_writes == writes


def test_a_call_with_no_auth_context_or_an_acting_for_token_claims_nothing(world: _World) -> None:
    """Fails when a call that is not a service account calling as itself opens or
    commits a turn of the subject's source."""
    world.assign()
    callers = [
        None,
        _worker(impersonated_by="sa:gateway"),
        _worker(read_user_id="pat"),
        _worker(reads_as_creator=True, creator="pat@example.com"),
        _worker(service_account=False),
    ]

    async def claim_as(auth: Any) -> Any:
        with acting_as(auth):
            return await turns.handle_knowledge_source_worker_claim(
                KnowledgeSourceWorkerClaimInput(
                    org=ORG, readers=["pages"], profile_digests=[DIGEST]
                )
            )

    for auth in callers:
        answer = asyncio.run(claim_as(auth))
        assert (answer.status, answer.claim) == ("none", ""), auth
    assert world.reads == [] and world.leases == {}

    claim = _claim().claim
    assert _commit(claim).status == "ok"
    writes = world.state_writes

    async def commit_as(auth: Any) -> Any:
        with acting_as(auth):
            return await turns.handle_knowledge_source_worker_commit(
                KnowledgeSourceWorkerCommitInput(
                    org=ORG, namespace=HOME, name="notes", claim=claim, seq=2
                )
            )

    for auth in callers:
        with pytest.raises(LoomServerError) as refused:
            asyncio.run(commit_as(auth))
        assert refused.value.to_detail()["code"] == "CLAIM_LOST", auth
    assert world.state_writes == writes
    # An agent's own token is the worker beside an account host: it is not refused.
    assert _commit(claim, 2, auth=_worker(agent_principal="scout")).status == "ok"


def test_one_turn_per_source(world: _World) -> None:
    """Fails when two claims of one source both answer `claimed`."""
    world.assign()
    first, second = _claim(), _claim()
    assert first.status == "claimed" and first.turn_ends_in_s == BOUND
    assert (second.status, second.claim, second.source) == ("none", "", None)
    source = first.source
    assert (source.namespace, source.name, source.reader, source.ref) == (
        HOME,
        "notes",
        "pages",
        "notes-1",
    )
    assert [item.id for item in source.items] == ["page-1", "page-2"]
    assert (source.full, source.checkpoint, source.remaining_documents) == (True, "", 2000)
    # The turn's last commit frees the source for its next turn, when that is due.
    assert _done(first.claim).next_due_s == INTERVAL
    assert _claim().status == "none"
    world.tick(INTERVAL)
    assert _claim().status == "claimed"


def test_a_busy_source_does_not_hide_another_due_source(world: _World) -> None:
    """Fails when a source whose turn is held makes the claim answer `none` although
    another source of the caller is due, or the longest-waiting source is not first."""
    world.assign("alpha")
    world.assign("beta")
    world.states["alpha"] = {
        "state_value": "",
        "detail": json.dumps({"turn_ended_at": "2026-02-28T09:00:00+00:00"}),
    }
    world.states["beta"] = {
        "state_value": "",
        "detail": json.dumps({"turn_ended_at": "2026-02-27T09:00:00+00:00"}),
    }
    assert [_claim().source.name, _claim().source.name] == ["beta", "alpha"]
    assert _claim().status == "none"
    # A source of a reader or a profile the caller did not list is not offered.
    world.assign("gamma", reader="tickets")
    world.assign("delta", profile_digest="cd" * 32)
    assert _claim().status == "none"
    assert _claim(readers=["pages", "tickets"]).source.name == "gamma"
    assert _claim(profile_digests=[DIGEST, "cd" * 32]).source.name == "delta"
    world.assign("paused", paused=True)
    assert _claim().status == "none"


def test_a_claim_answers_from_the_state_read_under_its_lease(world: _World) -> None:
    """Fails when a claim that read a source as due, and won its lease only after
    another replica of the worker ended the source's turn, starts a turn from what it
    read before: on a source that is no longer due, or with the cursor of the turn
    before."""
    read_states = world.read_states

    def ends_after_the_next_read(claim: str, **last: Any) -> None:
        """The other replica's last commit lands between the next claim's read of the
        states and its try at the lease."""
        sent: list[bool] = []

        async def read(org: str, namespace: str, names: list[str]) -> dict[str, Any]:
            found = await read_states(org, namespace, names)
            if not sent:
                sent.append(True)
                await turns.handle_knowledge_source_worker_commit(
                    KnowledgeSourceWorkerCommitInput(
                        org=ORG, namespace=HOME, name="notes", claim=claim, seq=2, done=True, **last
                    )
                )
            return found

        world.read_states = read  # type: ignore[method-assign]

    world.assign()
    held = _claim().claim
    _commit(held, 1, checkpoint="page-1")
    # A turn that ended complete: the source is not due, and the lease is given back.
    ends_after_the_next_read(held, listing="complete", checkpoint="page-2")
    waiting = _claim()
    assert (waiting.status, waiting.claim, world.leases) == ("none", "", {})
    assert waiting.retry_after_s == INTERVAL
    # A turn that ended part-way is due at once: the next turn has its cursor.
    world.tick(INTERVAL)
    held = _claim().claim
    ends_after_the_next_read(held, listing="partial", checkpoint="page-3")
    following = _claim()
    assert (following.status, following.source.checkpoint) == ("claimed", "page-3")
    # A turn that ended waiting for a person starts no other, and the claim says so.
    ends_after_the_next_read(following.claim, listing="partial", error="mapping_changed")
    blocked = _claim()
    assert (blocked.status, world.leases) == ("none", {})
    assert [(a.name, a.status) for a in blocked.attention] == [("notes", "blocked")]


def test_a_claim_that_fails_or_is_cancelled_keeps_no_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a claim whose lease row landed, and which then failed or was
    cancelled, leaves the row: nobody was told the claim, and the source would be
    unclaimable for the turn's whole bound."""
    world.assign()
    attempt = turns.leases.Lease.attempt
    for stopped, raised in (
        (asyncio.CancelledError(), asyncio.CancelledError),
        (OSError("the lease store did not answer"), LoomServerError),
    ):

        async def lands_then_stops(self: Any, stopped: BaseException = stopped) -> bool:
            assert await attempt(self)
            raise stopped

        with monkeypatch.context() as patched:
            patched.setattr(turns.leases.Lease, "attempt", lands_then_stops)
            with pytest.raises(raised):
                _claim()
        assert world.leases == {}
    # The read under the lease that fails or is cancelled gives the lease back too.
    read_states = world.read_states
    for stopped in (asyncio.CancelledError(), OSError("the state read did not answer")):
        reads: list[list[str]] = []

        async def stops_under_the_lease(
            org: str,
            namespace: str,
            names: list[str],
            stopped: BaseException = stopped,
            reads: list[list[str]] = reads,
        ) -> dict[str, Any]:
            reads.append(names)
            if len(reads) == 2:
                raise stopped
            return await read_states(org, namespace, names)

        world.read_states = stops_under_the_lease  # type: ignore[method-assign]
        with pytest.raises(type(stopped)):
            _claim()
        assert world.leases == {} and len(reads) == 2
    world.read_states = read_states  # type: ignore[method-assign]
    assert _claim().status == "claimed"


def test_a_claim_cancelled_while_it_gives_a_lease_back_keeps_no_lease(world: _World) -> None:
    """Fails when a claim that won the lease of a source no longer due, and was
    cancelled during the release, leaves the lease row: nobody was told the claim, and
    no turn would start on the source for the turn's whole bound."""
    world.assign()
    _done(_claim().claim)
    read_states, release_turn = world.read_states, world.release_turn
    reads: list[list[str]] = []

    async def read_before_the_turn_ended(
        org: str, namespace: str, names: list[str]
    ) -> dict[str, Any]:
        """The claim's first read predates the last commit of the turn before; the read
        under the lease shows it."""
        reads.append(names)
        return {} if len(reads) == 1 else await read_states(org, namespace, names)

    async def cancelled_in_the_release() -> None:
        started, landed = asyncio.Event(), asyncio.Event()

        async def held_open(lease_name: str, holder: str) -> None:
            started.set()
            await landed.wait()
            await release_turn(lease_name, holder)

        world.release_turn = held_open  # type: ignore[method-assign]
        with acting_as(_worker()):
            call = asyncio.ensure_future(
                turns.handle_knowledge_source_worker_claim(
                    KnowledgeSourceWorkerClaimInput(
                        org=ORG, readers=["pages"], profile_digests=[DIGEST]
                    )
                )
            )
        await started.wait()
        assert world.leases
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        landed.set()
        assert await shielded.drain() == []

    world.read_states = read_before_the_turn_ended  # type: ignore[method-assign]
    asyncio.run(cancelled_in_the_release())
    assert world.leases == {} and len(reads) == 2


def test_the_lease_row_the_log_and_the_audit_row_hold_no_claim(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the claim, a bearer secret of the turn, is written to the lease row,
    the sync state, a log line or the audit row."""
    world.assign()
    with caplog.at_level(logging.DEBUG):
        claim = _claim().claim
        body = {"org": ORG, "namespace": HOME, "name": "notes", "claim": claim, "seq": 1}
        answer = _commit(claim, checkpoint="cursor-1", counts={"listed": 3})
        _lost(claim.replace("w1.", "w1.9"), 2)
        _done(claim, 2, checkpoint="cursor-2")
    form, version, nonce = claim.split(".")
    assert form == "w1" and int(version) == world.rows["notes"].version and len(nonce) == 43
    kept = json.dumps([world.leases, world.states, caplog.text], default=str)
    assert claim not in kept and nonce not in kept
    op = OPERATIONS_BY_NAME["knowledge.source.worker.commit"]
    with acting_as(_worker()):
        subject = op.audit_subject(
            KnowledgeSourceWorkerCommitInput(**body, checkpoint="cursor-1", done=True),
            answer.model_dump(),
        )
    assert subject == {
        "org": ORG,
        "namespace": HOME,
        "name": "notes",
        "source_id": world.rows["notes"].source_id,
        "worker_subject": WORKER,
        "done": True,
        "listing": "partial",
        "error": "",
        "counts": dict.fromkeys(
            ("listed", "uploaded", "unchanged", "too_large", "failed", "over_cap", "over_budget"), 0
        ),
    }
    assert nonce not in json.dumps(subject) and "cursor-1" not in json.dumps(subject)
    # Neither op's answer is cached, a validation error echoes no input, and no
    # diagnostic keeps what a claim was answered with.
    claim_op = OPERATIONS_BY_NAME["knowledge.source.worker.claim"]
    assert claim_op.retains_no_payload and not claim_op.idempotent and not op.idempotent
    # A claim names no namespace; a commit names one, which the transport gates first.
    assert (claim_op.row_scoped, op.row_scoped, op.audit, claim_op.audit) == (
        True,
        False,
        True,
        False,
    )
    assert "namespace" in op.input_model.model_fields
    assert "namespace" not in claim_op.input_model.model_fields
    for model in (claim_op.input_model, op.input_model):
        assert model.model_config.get("hide_input_in_errors") is True


def test_any_rewrite_of_the_source_row_ends_the_turn(world: _World) -> None:
    """Fails when a commit lands after the source's registration was rewritten: changed,
    paused, removed or written again unchanged by another build."""
    row = world.assign()
    rewrites = [
        lambda: world.assign(generation=2),
        lambda: world.assign(paused=True),
        lambda: world.write(dataclasses.replace(world.rows["notes"], active=False)),
        lambda: world.write(world.rows["notes"]),
        lambda: world.write(
            dataclasses.replace(world.rows["notes"], worker_subject="sa:fleet:other")
        ),
    ]
    for rewrite in rewrites:
        world.write(row)
        world.leases.clear()
        claim = _claim().claim
        assert _commit(claim, checkpoint="before").status == "ok"  # the sentinel write
        writes = world.state_writes
        rewrite()
        _lost(claim, 2, checkpoint="after")
        # The refused commit gave the turn's lease up, after a removal too: the source's
        # retirement and its next turn do not wait for the bound.
        assert world.leases == {}
        _lost(claim, 3, done=True, listing="complete")
        assert world.state_writes == writes and world.detail()["checkpoint"] == "before"
    # A rewrite that left the row active also gave the turn's lease up.
    world.write(row)
    world.leases.clear()
    claim = _claim().claim
    world.assign(generation=3)
    _lost(claim)
    assert world.leases == {}
    # A claim that names another version, or is no claim, proves nothing.
    claim = _claim().claim
    for forged in ("", "w1", "w2.1.x", f"w1.{world.rows['notes'].version}.forged", "w1.x.y"):
        _lost(forged)
    assert _commit(claim).status == "ok"


def test_a_turn_ends_at_its_bound(world: _World) -> None:
    """Fails when a commit lands after the turn's bound, or an unreadable lease row is
    read as a held one."""
    world.assign()
    claim = _claim().claim
    world.tick(BOUND)
    assert _commit(claim, checkpoint="in time").status == "ok"  # the sentinel write
    writes = world.state_writes
    world.tick(1)
    _lost(claim, 2, checkpoint="late")
    _lost(claim, 3, done=True, listing="complete")
    assert world.state_writes == writes and world.detail()["checkpoint"] == "in time"
    # The source is claimable again, and the old claim stays lost beside the new turn.
    again = _claim()
    assert again.status == "claimed" and again.source.checkpoint == "in time"
    _lost(claim, 4)

    async def unreadable(lease_name: str) -> None:
        raise OSError("keeper did not answer")

    world.turn_holder = unreadable  # type: ignore[method-assign]
    _lost(again.claim)
    assert world.state_writes == writes


def test_a_replayed_commit_changes_nothing(world: _World) -> None:
    """Fails when a commit sent twice writes twice or answers anything but `ok`."""
    world.assign()
    claim = _claim().claim
    first = _commit(claim, 1, checkpoint="a", counts={"listed": 5})
    before, writes = world.detail(), world.state_writes
    again = _commit(claim, 1, checkpoint="a", counts={"listed": 5})
    assert (first.status, again.status) == ("ok", "ok")
    assert world.detail() == before and world.state_writes == writes
    assert before["counts"]["listed"] == 5 and before["turn_seq"] == 1


def test_a_replayed_done_commit_changes_no_backoff(world: _World) -> None:
    """Fails when a retried last commit counts the turn's failure twice, moves its
    back-off, or is refused because its lease was released."""
    world.assign()
    claim = _claim().claim
    first = _done(claim, 2, listing="partial", error="timeout")
    before, writes = world.detail(), world.state_writes
    assert (before["failures"], before["status"], world.leases) == (1, "failed", {})
    world.tick(30)
    again = _done(claim, 2, listing="partial", error="timeout")
    assert (first.status, again.status) == ("ok", "ok")
    assert world.detail() == before and world.state_writes == writes
    # The retry is told when the next turn is due, as the first answer was.
    assert (first.next_due_s, again.next_due_s) == (2 * INTERVAL, 2 * INTERVAL - 30)
    # A turn that did not end is not answered from the state: its lease decides.
    world.tick(INTERVAL * 2)
    open_claim = _claim().claim
    _commit(open_claim, 1)
    world.tick(BOUND + 1)
    _lost(open_claim, 1, done=True, listing="complete")


def test_a_replayed_older_commit_does_not_move_the_checkpoint_back(world: _World) -> None:
    """Fails when a commit that arrives after a later one of its turn overwrites the
    later one's checkpoint or counts."""
    world.assign()
    claim = _claim().claim
    _commit(claim, 1, checkpoint="page-1")
    _commit(claim, 3, checkpoint="page-3", counts={"listed": 30})
    writes = world.state_writes
    assert _commit(claim, 2, checkpoint="page-2", counts={"listed": 20}).status == "ok"
    detail = world.detail()
    assert (detail["checkpoint"], detail["turn_seq"], detail["counts"]["listed"]) == (
        "page-3",
        3,
        30,
    )
    assert world.state_writes == writes
    # The next turn starts its own count, and is handed the cursor the last one stored.
    _done(claim, 4, listing="partial", checkpoint="page-4")
    following = _claim()
    assert following.source.checkpoint == "page-4"
    assert _commit(following.claim, 1, checkpoint="page-5").status == "ok"
    assert world.detail()["checkpoint"] == "page-5"
    # A changed registration starts over: the cursor was another item list's.
    _done(following.claim, 2, listing="partial", checkpoint="page-6")
    world.assign(generation=2)
    fresh = _claim().source
    assert (fresh.checkpoint, fresh.full) == ("", True)


def test_a_request_made_during_the_turn_survives_it(world: _World) -> None:
    """Fails when a turn's last commit clears a sync request made after its claim, so
    the request starts no turn."""
    world.assign()
    claim = _claim().claim
    world.tick(5)
    _sync_now()
    asked = world.detail()["requested_at"]
    world.tick(5)
    _done(claim)
    assert world.detail()["requested_at"] == asked
    # The request is due at once, and the turn it starts answers it.
    following = _claim()
    assert following.status == "claimed"
    _done(following.claim)
    assert "requested_at" not in world.detail()
    assert _claim().status == "none"


def test_a_failed_turn_waits_for_its_backoff(world: _World) -> None:
    """Fails when a source whose turn failed is offered again before `not_before`, or
    the claim's wait does not name the earliest due time."""
    world.assign()
    _done(_claim().claim, listing="partial", error="upstream_unavailable")
    detail = world.detail()
    assert detail["not_before"] == (START + timedelta(seconds=2 * INTERVAL)).isoformat()
    world.tick(INTERVAL + 1)
    waiting = _claim()
    # Capped at the sync interval, and never below 15 s.
    assert (waiting.status, waiting.retry_after_s) == ("none", INTERVAL - 1)
    world.tick(INTERVAL - 10)
    assert _claim().retry_after_s == 15
    world.tick(9)
    assert _claim().status == "claimed"


def test_a_blocked_source_is_not_claimed_until_the_row_changes_or_a_request_is_set(
    world: _World,
) -> None:
    """Fails when a source a person must fix is offered by itself, when a request offers
    it more than once, or when the claim does not report it."""
    for error, status, reason in (
        ("mapping_changed", "blocked", "mapping_changed"),
        ("reconnect_required", "needs_reconnect", ""),
    ):
        world.states.clear()
        world.assign()
        _done(_claim().claim, listing="partial", error=error)
        world.tick(7 * 86_400)
        waiting = _claim()
        assert waiting.status == "none" and waiting.retry_after_s == INTERVAL
        assert [a.model_dump() for a in waiting.attention] == [
            {"namespace": HOME, "name": "notes", "status": status, "reason": reason}
        ]
        # A request offers it once: the turn it starts ends the request.
        _sync_now()
        asked = _claim()
        assert asked.status == "claimed"
        _done(asked.claim, listing="partial", error=error)
        assert _claim().status == "none"
        # A new row version offers it again.
        world.assign(generation=2)
        assert _claim().status == "claimed"
        world.leases.clear()


def test_a_worker_commit_never_clears_revoked(world: _World) -> None:
    """Fails when anything but a new row version makes a source whose access the
    provider withdrew claimable, or a commit on that version overwrites the status."""
    row = world.assign()
    claim = _claim().claim
    _done(claim, listing="partial", error="access_revoked")
    before = world.detail()
    assert (before["status"], before["decided_version"]) == ("revoked", row.version)
    world.tick(30 * 86_400)
    _sync_now()
    waiting = _claim()
    assert waiting.status == "none" and waiting.attention[0].status == "revoked"
    # A turn held on that version by another claim cannot commit over it.
    forged = f"w1.{row.version}.forged"
    world.leases[domain.turn_lease_name(ORG, HOME, "notes")] = (
        turns._holder(forged),
        world.now,
        BOUND,
    )
    writes = world.state_writes
    _lost(forged, 1, done=True, listing="complete")
    assert world.state_writes == writes and world.detail()["status"] == "revoked"
    world.leases.clear()
    world.assign(generation=2)
    renewed = _claim()
    assert renewed.status == "claimed"
    _done(renewed.claim)
    assert world.detail()["status"] == "ok"


def test_a_source_with_a_pending_retirement_is_not_claimed(world: _World) -> None:
    """Fails when a removal that queued its retirement entry before the row went
    inactive still hands out a turn."""
    row = world.assign()
    world.retiring.add(row.source_id)
    assert _claim().status == "none" and world.leases == {}
    world.retiring.clear()
    assert _claim().status == "claimed"


def test_sync_now_writes_one_request_for_an_assigned_source(world: _World) -> None:
    """Fails when a writer's sync request on an assigned source is refused, a second one
    overwrites the first, or a paused or removed source takes one."""
    world.assign()
    answer = _sync_now(full=True)
    assert (answer.name, answer.enabled) == ("notes", True)
    first = world.detail()
    # A whole second keeps its fraction: every request stamp has one shape.
    asked = START.isoformat(timespec="microseconds")
    assert (first["requested_at"], first["full"]) == (asked, True)
    world.tick(60)
    _sync_now()
    assert world.detail() == first and world.state_writes == 1
    # The worker's next claim starts the turn, and lists everything as asked.
    claimed = _claim()
    assert claimed.status == "claimed" and claimed.source.full
    for gone in (
        lambda: world.assign(paused=True),
        lambda: world.write(dataclasses.replace(world.rows["notes"], active=False)),
    ):
        gone()
        with pytest.raises(LoomServerError) as refused:
            _sync_now()
        assert (refused.value.status_code, refused.value.to_detail()["code"]) == (
            404,
            "SOURCE_NOT_FOUND",
        )
    assert world.state_writes == 1


def test_list_and_inspect_show_every_viewer_the_turns_state(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a viewer of the namespace is not shown an assigned source's status,
    reason and next turn, or is shown the worker's cursor."""

    async def accepts(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(source_ops, "_source_refusal", accepts)
    world.assign()
    _done(
        _claim().claim,
        listing="partial",
        error="server_off",
        checkpoint="cursor-9",
        counts={"listed": 4, "uploaded": 1, "over_cap": 3},
    )

    async def shown() -> tuple[Any, Any]:
        with acting_as(principal("viewer", subject="vera", namespaces=(HOME,))):
            listed = await source_ops.handle_knowledge_source_list(
                KnowledgeSourceListInput(org=ORG, namespace=HOME)
            )
            source_ops.source_access.prepare = _no_plan  # type: ignore[assignment]
            inspected = await source_ops.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=HOME, name="notes")
            )
        return listed.sources[0], inspected

    async def _no_plan(org: str, namespaces: list[str]) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(marked=False)

    original = source_ops.source_access.prepare
    try:
        for entry in asyncio.run(shown()):
            sync = entry.sync
            assert (sync.status, sync.reason, sync.last_synced_at) == (
                "blocked",
                "server_off",
                START.isoformat(),
            )
            assert (sync.next_due_at, sync.verified_at) == ("", "")
            assert (sync.documents_seen, sync.changed, sync.unconverted) == (4, 1, 3)
            assert sync.unconverted_reasons == {"over_cap": 3}
            assert entry.max_documents == 2000
            assert "cursor-9" not in entry.model_dump_json()
    finally:
        source_ops.source_access.prepare = original


def test_a_commit_refuses_what_is_not_a_commit(world: _World) -> None:
    """Fails when an oversized checkpoint, an unknown error code or a negative count is
    stored instead of refused."""
    import pydantic

    world.assign()
    claim = _claim().claim
    assert _commit(claim).status == "ok"
    writes = world.state_writes
    for bad in (
        {"error": "over_budget"},
        {"error": "weird"},
        {"checkpoint": "é" * 2049},
    ):
        with pytest.raises(LoomServerError) as refused:
            _commit(claim, 2, **bad)
        assert refused.value.status_code == 422, bad
    for bad in ({"counts": {"listed": -1}}, {"checkpoint": "x" * 4097}, {"seq": 0}):
        with pytest.raises(pydantic.ValidationError) as invalid:
            _commit(claim, **{"seq": 2, **bad})
        assert claim not in str(invalid.value)
    assert world.state_writes == writes
    assert _commit(claim, 2, checkpoint="x" * 4096).status == "ok"


def test_a_worker_poll_spends_no_knowledge_add_bucket() -> None:
    """Fails when a worker's polls or commits draw the namespace's knowledge.add bucket,
    or one org's fleet is held to three namespaces' worth of polls."""
    assert op_class_for("knowledge.source.worker.claim") == "source.worker.poll"
    assert op_class_for("knowledge.source.worker.commit") == "source.worker.write"
    assert DEFAULT_LIMITS["source.worker.poll"] == Limit(capacity=20, rate=2)
    assert DEFAULT_ORG_LIMITS["source.worker.poll"] == Limit(capacity=200, rate=40)
    assert DEFAULT_LIMITS["source.worker.write"] == Limit(capacity=40, rate=0.5)
    assert DEFAULT_ORG_LIMITS["source.worker.write"] == Limit(capacity=200, rate=20)
    limiter = Limiter(clock=lambda: 0.0)
    polls = [limiter.check(HOME, "knowledge.source.worker.claim").allowed for _ in range(25)]
    commits = [limiter.check(HOME, "knowledge.source.worker.commit").allowed for _ in range(45)]
    assert (sum(polls), sum(commits)) == (20, 40)
    assert sum(limiter.check(HOME, "knowledge.add").allowed for _ in range(12)) == 10


def _tokens(limiter: Limiter) -> dict[tuple[str, ...], float]:
    """The tokens every bucket of `limiter` holds, by its tier and key."""
    tiers = {
        "namespace": limiter._ns_buckets,
        "org": limiter._org_buckets,
        "actor": limiter._actor_buckets,
    }
    return {
        (tier, *key): bucket.tokens
        for tier, buckets in tiers.items()
        for key, bucket in buckets.items()
    }


def test_a_poll_past_the_burst_is_refused(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a worker's polls are served without drawing the `source.worker.poll`
    buckets: a claim names no namespace, so the transport's gate draws none for it."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from server.auth.jwt import mint_token
    from server.transport import http as http_mod

    limiter = world.limiter
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(http_mod, "_emit_event", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(http_mod.build_router())
    token = mint_token(
        subject=WORKER,
        org=ORG,
        namespaces=[HOME],
        roles=[],
        ns_roles={HOME: "writer"},
        ttl_seconds=300,
        is_service_account=True,
    )
    world.assign()
    body = {"org": ORG, "readers": ["pages"], "profile_digests": [DIGEST]}
    client = TestClient(app)
    answers = [
        client.post(
            "/v1/knowledge.source.worker.claim",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        for _ in range(21)
    ]
    assert [r.status_code for r in answers] == [200] * 20 + [429]
    assert answers[0].json()["status"] == "claimed"  # the sentinel: the polls ran
    refusal = answers[-1]
    assert refusal.json()["detail"]["code"] == "RATE_LIMITED"
    assert refusal.headers["Retry-After"] == str(refusal.json()["detail"]["retry_after_s"]) == "1"
    # The refused poll read nothing: the draw comes before the registry read.
    assert len(world.reads) == 20
    # The namespace's bucket is the caller's home, and no other class was drawn.
    assert not limiter.check(HOME, "knowledge.source.worker.claim", org=ORG).allowed
    assert sum(limiter.check(HOME, "knowledge.add", org=ORG).allowed for _ in range(12)) == 10
    # A caller that is no worker subject reads nothing and draws nothing: no bucket is
    # made for it, and each one holds the tokens it held.
    held = _tokens(limiter)
    assert _claim(principal("writer", subject="wes", namespaces=(HOME,))).status == "none"
    assert len(world.reads) == 20 and _tokens(limiter) == held
    # The bucket refills at two polls a second.
    world.tick(1)
    assert [_claim().status, _claim().status] == ["none", "none"]
    with pytest.raises(LoomServerError) as refused:
        _claim()
    assert (refused.value.status_code, refused.value.to_detail()["code"]) == (429, "RATE_LIMITED")
