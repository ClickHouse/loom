"""The grant writes that can add a person who reads, against a fake store of live grant
rows and one acknowledged source, through the real check (`collection_wide_ack.
widened_by`): where each write renews the source's acknowledgement, files a request
instead, or stamps the source due, and what a dry run leaves unwritten."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import BackendUnavailableError, PreconditionFailedError
from server.identity.api.models_grants import (
    GrantsApproveInput,
    GrantsApproveOutput,
    GrantsCreateInput,
    GrantsInviteInput,
)
from server.identity.app import collection_readers, grants, invites
from server.identity.domain.grants import GrantState
from server.knowledge.app import collection_wide_ack
from server.knowledge.app import sources as source_ops
from server.knowledge.domain import exposure
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.join_fake import directory_row, wire_join

ORG, NS = "acme", "team-docs"
# The people who read NS when its source was acknowledged.
READERS = ("ann", "cy", "dee")
# The address an account verified, and the handle its grant is written under.
_ALIASED = {"ada@corp.example.com": "ada"}


class _World:
    """The live grant rows of NS the readers are counted from, its one source as stored,
    acknowledged at the people who read it, and the grant claims taken (`claims`, each
    with the count the source stored then)."""

    def __init__(self) -> None:
        self.grants: set[str] = set(READERS)
        ack = {"at": "2026-12-01T09:30:00+00:00", "reader_count": 3, "preview_sha256": "a" * 64}
        self.source = KnowledgeSource(
            org=ORG,
            namespace=NS,
            name="handbook",
            kind="gdrive",
            source_id="s-1",
            config={},
            items=[{"type": "folder", "id": "f1", "name": "Team"}],
            credential_mode="shared",
            collection_wide_ack=ack,
        )
        self.claims: list[int] = []

    @property
    def count(self) -> int:
        return int(self.source.collection_wide_ack["reader_count"])

    @property
    def due(self) -> bool:
        return bool(self.source.ack_due_at)

    def renewed_elsewhere(self, subject: str) -> None:
        """Another grant's pair lands: the source renewed at the count with `subject`, its
        due stamp cleared, then `subject`'s row."""
        ack = {**self.source.collection_wide_ack, "reader_count": len(self.grants | {subject})}
        self.source = exposure.with_ack(self.source, ack=ack, due="")
        self.grants.add(subject)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def keeping() -> bool:
        return True

    async def lineage_grants(org: str, places: list[str], **_: Any) -> list[tuple[str, str, int]]:
        return [(NS, s, 1) for s in sorted(w.grants)] if NS in places else []

    async def acknowledged_in(org: str, places: list[str]) -> list[KnowledgeSource]:
        return [w.source] if NS in places else []

    async def get_source(*_: Any, **__: Any) -> KnowledgeSource:
        return w.source

    async def canonical(org: str, subject: str, **_: Any) -> str:
        return _ALIASED.get(subject.lower(), subject)

    @contextlib.asynccontextmanager
    async def lease(*_: Any, **__: Any) -> AsyncIterator[None]:
        yield

    async def write(row: KnowledgeSource) -> None:
        w.source = row

    monkeypatch.setattr(collection_wide_ack, "keeping", keeping)
    monkeypatch.setattr(collection_wide_ack.document_rules, "person_over_http", lambda **_: True)
    monkeypatch.setattr(collection_wide_ack, "canonical_subject", canonical)
    monkeypatch.setattr(collection_readers.grants_repo, "lineage_grants", lineage_grants)
    monkeypatch.setattr(collection_wide_ack.store, "acknowledged_in", acknowledged_in)
    monkeypatch.setattr(collection_wide_ack.store, "get_source", get_source)
    monkeypatch.setattr(collection_wide_ack, "_write", write)
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    return w


async def _unchecked(*_: Any, **__: Any) -> None:
    return None


def _marked_later(monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Acknowledgements not kept until the call this answers: the fleet mark, landing
    between a grant's check and the stamp after its write."""
    kept = [False]

    async def keeping() -> bool:
        return kept[0]

    def mark() -> None:
        kept[0] = True

    monkeypatch.setattr(collection_wide_ack, "keeping", keeping)
    return mark


# -- grants.approve


@pytest.fixture
def request_of_bo(monkeypatch: pytest.MonkeyPatch, world: _World) -> _World:
    """bo's pending viewer request on NS; its approval writes bo's row in the world."""

    async def find_any_grant(org: str, namespace: str, subject: str, **_: Any) -> GrantState:
        return GrantState(
            role="viewer",
            granted_by="bo",
            status="pending",
            pending_role=None,
            pending_since=datetime(2026, 12, 1, tzinfo=UTC),
        )

    async def decide(input: GrantsApproveInput) -> GrantsApproveOutput:
        approved = input.decision == "approve"
        if approved:
            world.grants.add(input.subject)
        return GrantsApproveOutput(
            subject=input.subject,
            namespace=input.namespace,
            decision=input.decision,
            role="viewer" if approved else None,
            decided_at=datetime(2026, 12, 2),
        )

    @contextlib.asynccontextmanager
    async def claim(*_: Any) -> AsyncIterator[None]:
        world.claims.append(world.count)
        yield

    monkeypatch.setattr(grants.grants_repo, "find_any_grant", find_any_grant)
    monkeypatch.setattr(grants, "_decide_request", decide)
    monkeypatch.setattr(grants, "grant_change", claim)
    monkeypatch.setattr(grants, "_enforce_code_ceiling", _unchecked)
    return world


def _approve(**kw: Any) -> GrantsApproveInput:
    return GrantsApproveInput(org=ORG, namespace=NS, subject="bo", **kw)


async def _approval_hash() -> str:
    out = await grants.handle_grants_approve(_approve(dry_run=True))
    assert out.renewal is not None
    return out.renewal.preview_sha256


async def test_an_approvals_dry_run_lists_the_renewal_and_decides_nothing(
    request_of_bo: _World,
) -> None:
    """Fails when a dry run of an approval writes the grant, or answers no time or role."""
    out = await grants.handle_grants_approve(_approve(dry_run=True))
    assert (out.decision, out.role, out.decided_at is not None) == ("approve", "viewer", True)
    assert out.renewal is not None
    assert [(r.name, r.reader_count, r.reader_count_after) for r in out.renewal.renewals] == [
        ("handbook", 3, 4)
    ]
    assert (request_of_bo.claims, request_of_bo.grants) == ([], set(READERS))
    assert (request_of_bo.count, request_of_bo.due) == (3, False)


async def test_an_approval_renews_before_its_claim_and_leaves_the_source_acknowledged(
    request_of_bo: _World,
) -> None:
    """Fails when an approval that adds a reader lands without its pair, when the renewal
    runs inside the grant's claim (a sources lease after a grant claim), or when the check
    after its row stamps the source the approval itself renewed."""
    with pytest.raises(PreconditionFailedError) as stale:
        await grants.handle_grants_approve(_approve())
    assert stale.value.extra["reason"] == "acknowledgement_stale"
    assert request_of_bo.claims == [] and "bo" not in request_of_bo.grants
    out = await grants.handle_grants_approve(_approve(preview_sha256=await _approval_hash()))
    assert [r.name for r in out.renewed] == ["handbook"]
    assert request_of_bo.claims == [4]
    assert (request_of_bo.count, request_of_bo.due) == (4, False)


async def test_a_grant_landing_between_an_approvals_renewal_and_its_row_stamps_the_source(
    monkeypatch: pytest.MonkeyPatch, request_of_bo: _World
) -> None:
    """Fails when the check after the approval's row counts bo as a reader already there:
    eve's grant, renewed and written after bo's renewal, would leave five people reading a
    source acknowledged at four, with no due stamp."""
    decide = grants._decide_request

    async def raced(input: GrantsApproveInput) -> GrantsApproveOutput:
        request_of_bo.renewed_elsewhere("eve")
        return await decide(input)

    monkeypatch.setattr(grants, "_decide_request", raced)
    await grants.handle_grants_approve(_approve(preview_sha256=await _approval_hash()))
    assert request_of_bo.grants == {*READERS, "bo", "eve"}
    assert (request_of_bo.count, request_of_bo.due) == (4, True)


async def test_a_reject_is_neither_checked_nor_stamped(request_of_bo: _World) -> None:
    """Fails when a reject, which adds no reader, asks for a renewal or stamps a source;
    its dry run decides nothing either."""
    await grants.handle_grants_approve(_approve(decision="reject"))
    assert (request_of_bo.claims, request_of_bo.count, request_of_bo.due) == ([3], 3, False)
    out = await grants.handle_grants_approve(_approve(decision="reject", dry_run=True))
    assert out.decision == "reject" and request_of_bo.claims == [3]


async def test_an_approval_before_the_fleet_mark_is_not_stamped_after_it(
    monkeypatch: pytest.MonkeyPatch, request_of_bo: _World
) -> None:
    """Fails when an approval that read nothing before every live process kept
    acknowledgements is stamped by the check after its row, once the mark lands under its
    claim: before the mark a grant is neither checked nor stamped."""
    mark = _marked_later(monkeypatch)
    decide = grants._decide_request

    async def marked(input: GrantsApproveInput) -> GrantsApproveOutput:
        mark()
        return await decide(input)

    monkeypatch.setattr(grants, "_decide_request", marked)
    out = await grants.handle_grants_approve(_approve())
    assert (out.role, out.renewed) == ("viewer", [])
    assert request_of_bo.grants == {*READERS, "bo"}
    assert (request_of_bo.count, request_of_bo.due) == (3, False)


async def test_an_approval_or_a_join_that_adds_no_person_reads_no_fleet(
    monkeypatch: pytest.MonkeyPatch, request_of_bo: _World
) -> None:
    """Fails when an approval or a join of a service account or an agent, which adds no
    person who reads, asks which builds serve: while that cannot be read it would be
    refused 503, as a person's still is."""
    import server.identity.app.namespace_membership as ns

    async def unread() -> bool:
        raise BackendUnavailableError(
            "versions unread", reason=collection_wide_ack.FLEET_UNREAD, retryable=True
        )

    monkeypatch.setattr(collection_wide_ack, "keeping", unread)
    account = "sa:reader-ab12cd"
    out = await grants.handle_grants_approve(
        GrantsApproveInput(org=ORG, namespace=NS, subject=account)
    )
    assert out.role == "viewer" and account in request_of_bo.grants
    for subject in (account, "agent:helper"):
        assert await ns._acknowledged_widening(_join(), subject) is None
    assert (request_of_bo.count, request_of_bo.due) == (3, False)
    with pytest.raises(BackendUnavailableError) as refused:
        await grants.handle_grants_approve(_approve())
    assert refused.value.extra["reason"] == "fleet_unread"


# -- grants.create's write and adopting a namespace


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch, world: _World) -> list[str]:
    """`store_grant` with its claim-free checks passed: each grant's write adds its row,
    under its account's handle, to the world, after the hooks in the list it answers run."""
    hooks: list[Any] = []

    @contextlib.asynccontextmanager
    async def unheld(*_: Any) -> AsyncIterator[None]:
        yield

    async def create(input: GrantsCreateInput, *_: Any) -> grants.Granted:
        for hook in hooks:
            hook()
        subject = _ALIASED.get(input.subject, input.subject)
        world.grants.add(subject)
        return grants.Granted(datetime(2026, 12, 1), subject, [], None)

    monkeypatch.setattr(grants, "check_grant", _unchecked)
    monkeypatch.setattr(grants, "_group_held", unheld)
    monkeypatch.setattr(grants, "_create_grant", create)
    monkeypatch.setattr("server.auth.identity_index.invited", _unchecked)
    return hooks


def _ask(subject: str) -> GrantsCreateInput:
    return GrantsCreateInput(org=ORG, namespace=NS, subject=subject, role="viewer")


async def test_a_grant_landing_between_a_grants_first_check_and_its_write_stamps_the_source(
    world: _World, written: list[Any]
) -> None:
    """Fails when the check after the write counts the grant it wrote as a reader already
    there: ada's first check stamps the source, eve's renewal clears that stamp, and both
    rows land, so only the check after ada's write sees five readers past the four
    acknowledged."""
    written.append(lambda: world.renewed_elsewhere("eve"))
    await grants.store_grant(_ask("ada@corp.example.com"))
    assert world.grants == {*READERS, "ada", "eve"}
    assert (world.count, world.due) == (4, True)


async def test_a_grant_to_someone_who_reads_already_stamps_nothing(
    world: _World, written: list[Any]
) -> None:
    """Fails when a grant to the verified address of a person who reads, written under
    their handle, counts them again before or after the write."""
    world.renewed_elsewhere("ada")
    await grants.store_grant(_ask("ada@corp.example.com"))
    assert (world.count, world.due) == (4, False)


@pytest.fixture
def org_grew(monkeypatch: pytest.MonkeyPatch, world: _World) -> _World:
    """NS open to `everyone` beside its readers' own rows, acknowledged at three, and eve
    granted elsewhere in the org since: four read it, past the count, though no grant on
    NS added anyone."""
    world.grants.add("everyone")

    async def org_people_among(org: str, candidates: list[str], **_: Any) -> Any:
        people = {*world.grants, "eve"} - {"everyone"}
        return len(people), frozenset(people.intersection(candidates))

    monkeypatch.setattr(collection_readers.grants_repo, "org_people_among", org_people_among)
    return world


async def test_an_elevation_after_the_org_grew_stamps_nothing(
    org_grew: _World, written: list[Any]
) -> None:
    """Fails when the check after a grant's write counts a person who read already as one
    it added: promoting ann, a direct reader of a namespace open to everyone, after the
    org's people grew past the acknowledged count would stamp the source though the grant
    adds no one."""
    await grants.store_grant(GrantsCreateInput(org=ORG, namespace=NS, subject="ann", role="writer"))
    assert (org_grew.count, org_grew.due) == (3, False)


async def test_a_source_acknowledged_between_a_grants_first_check_and_its_write_is_stamped(
    world: _World, written: list[Any]
) -> None:
    """Fails when the check after a grant's write skips a source acknowledged after its
    first check, at a count read before the grant's row landed: four people would read a
    source acknowledged at three, with no due stamp."""
    ack = world.source.collection_wide_ack
    world.source = exposure.with_ack(world.source, ack={}, due="")

    def acknowledged() -> None:
        world.source = exposure.with_ack(world.source, ack=ack, due="")

    written.append(acknowledged)
    await grants.store_grant(_ask("bo"))
    assert world.grants == {*READERS, "bo"}
    assert (world.count, world.due) == (3, True)


async def test_a_grant_checked_before_the_fleet_mark_is_not_stamped_after_it(
    monkeypatch: pytest.MonkeyPatch, world: _World, written: list[Any]
) -> None:
    """Fails when the check after a grant's write, run once the fleet mark landed during
    it, stamps a source no check before the write read: before the mark a grant is
    neither checked nor stamped."""
    written.append(_marked_later(monkeypatch))
    await grants.store_grant(_ask("bo"))
    assert world.grants == {*READERS, "bo"}
    assert (world.count, world.due) == (3, False)


async def test_adopting_a_namespace_stamps_a_source_its_new_admin_widens(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when the check after the adoption's insert misses a source the new admin
    widens past its acknowledgement, after a renewal cleared the first check's stamp."""

    async def no_admins(*_: Any, **__: Any) -> int:
        return 0

    async def insert_rows(rows: list[dict[str, Any]], **_: Any) -> None:
        world.renewed_elsewhere("eve")
        world.grants.update(r["subject"] for r in rows)

    monkeypatch.setattr(grants.grants_repo, "count_active_admins", no_admins)
    monkeypatch.setattr(grants.grants_repo, "insert_rows", insert_rows)
    assert await grants.adopt_namespace(ORG, NS, "fay", actor="ops") is not None
    assert world.grants == {*READERS, "eve", "fay"}
    assert (world.count, world.due) == (4, True)


async def test_an_admin_grant_to_a_group_syncs_its_branches_after_the_groups_claim(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when an admin grant's repository fan-out, which stamps a source on another
    branch under that branch's sources lease, runs inside the group's claim: a sources
    lease comes before every other claim, so two changes taking them the other way round
    would wait each other out."""
    from server.code.app.index import maintainers

    held = [False]
    leased: list[tuple[str, bool]] = []

    @contextlib.asynccontextmanager
    async def group_held(*_: Any) -> AsyncIterator[None]:
        held[0] = True
        try:
            yield
        finally:
            held[0] = False

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        leased.append((namespace, held[0]))
        yield

    async def sync_quietly(org: str, namespace: str, **_: Any) -> None:
        async with source_ops.sources_lease(org, "team-docs-main"):
            pass

    async def write(input: GrantsCreateInput, subject: str, *_: Any) -> grants.Granted:
        return grants.Granted(datetime(2026, 12, 1), subject, [], None)

    async def members(org: str, groups: Any) -> dict[str, list[str]]:
        return {g: [] for g in groups if g.startswith("group:")}

    async def canonical(org: str, subject: str, **_: Any) -> str:
        return subject

    monkeypatch.setattr(grants, "check_grant", _unchecked)
    monkeypatch.setattr(grants, "_group_held", group_held)
    monkeypatch.setattr(grants, "_write_or_lower", write)
    monkeypatch.setattr("server.auth.aliases.canonical_subject", canonical)
    monkeypatch.setattr(collection_readers.sharing, "members_by_group", members)
    monkeypatch.setattr(source_ops, "sources_lease", lease)
    monkeypatch.setattr(maintainers, "sync_quietly", sync_quietly)
    admin = GrantsCreateInput(org=ORG, namespace=NS, subject="group:eng", role="admin")
    await grants.store_grant(admin)
    assert leased == [("team-docs-main", False)]


# -- grants.invite


async def test_an_invitations_dry_run_grants_and_emails_nothing(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when a dry run of an invitation of someone in the org writes the grant or
    sends the notice, or answers otherwise than the grant would."""

    async def canonical(org: str, subject: str, **_: Any) -> str:
        return _ALIASED.get(subject, subject)

    async def store_grant(*_: Any, **__: Any) -> Any:
        raise AssertionError("a dry run writes no grant")

    async def notify(*_: Any, **__: Any) -> bool:
        raise AssertionError("a dry run emails no one")

    monkeypatch.setattr("server.auth.aliases.canonical_subject", canonical)
    monkeypatch.setattr(invites, "check_grant", _unchecked)
    monkeypatch.setattr(invites, "store_grant", store_grant)
    monkeypatch.setattr(invites, "_notify", notify)
    monkeypatch.setattr(invites, "mail_maker", lambda _org: "ann")
    ask = GrantsInviteInput(
        org=ORG, namespace=NS, to="ada@corp.example.com", role="viewer", dry_run=True
    )
    out = await invites._granted(ask, "ada@corp.example.com", notify="ada@corp.example.com")
    assert (out.outcome, out.subject, out.emailed, out.invite_id) == ("granted", "ada", False, "")
    assert out.renewal is not None
    assert [(r.name, r.reader_count_after) for r in out.renewal.renewals] == [("handbook", 4)]
    assert (world.grants, world.count, world.due) == (set(READERS), 3, False)


async def test_an_invitation_refused_by_its_checks_renews_nothing(
    monkeypatch: pytest.MonkeyPatch, world: _World
) -> None:
    """Fails when a confirmed invitation renews the source before a check that refuses
    the grant (a code namespace's role ceiling): the acknowledgement would name a reader
    no grant added."""

    async def ceiling(*_: Any, **__: Any) -> None:
        raise grants.ValidationError("no writer on a code namespace", code="ROLE_CEILING")

    monkeypatch.setattr(grants, "_enforce_code_ceiling", ceiling)
    found = await collection_wide_ack.widened_by(ORG, NS, ["bo"])
    sha = collection_wide_ack.grant_hash("grants.invite", ORG, NS, "bo", "writer", found.stale)
    for sent in ({"dry_run": True}, {"preview_sha256": sha}):
        ask = GrantsInviteInput(org=ORG, namespace=NS, to="bo", role="writer", **sent)
        with pytest.raises(grants.ValidationError):
            await invites._granted(ask, "bo")
    assert (world.grants, world.count, world.due) == (set(READERS), 3, False)


def test_an_invitations_dry_run_audits_as_one_and_names_no_invitation() -> None:
    """Fails when the audit row of a dry run reads as a grant or an invitation made."""
    ask = GrantsInviteInput(org=ORG, namespace=NS, to="m@example.com", role="viewer", dry_run=True)
    invited = {"outcome": "invited", "role": "viewer", "subject": "", "invite_id": ""}
    assert invites.invite_audit_subject(ask, invited) == {
        "org": ORG,
        "namespace": NS,
        "role": "viewer",
        "outcome": "invited",
        "dry_run": True,
    }
    granted = {"outcome": "granted", "role": "viewer", "subject": "ada"}
    assert invites.invite_audit_subject(ask, granted)["dry_run"] is True
    sent = ask.model_copy(update={"dry_run": False})
    assert "dry_run" not in invites.invite_audit_subject(sent, granted)


# -- namespace.join


def _join() -> Any:
    from server.identity.api.models import NamespaceJoinInput

    return NamespaceJoinInput(org=ORG, namespace=NS, role="viewer")


@pytest.fixture
def told(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    import server.identity.app.namespace_membership as ns

    mailed: list[dict[str, Any]] = []

    async def tell_admins(*_: Any, **kw: Any) -> None:
        mailed.append(kw)

    monkeypatch.setattr(ns, "tell_admins", tell_admins)
    return mailed


def _joined_into(monkeypatch: pytest.MonkeyPatch, world: _World, *also: str) -> Any:
    """The join's fakes, its active grant written into `world` beside the rows of `also`,
    which land during it."""
    from server.identity.store import grants as grants_repo

    ch = wire_join(monkeypatch, directory_row(kind="memory", join_policy="open"))

    async def insert_row(row: dict[str, Any], **_: Any) -> None:
        ch.inserted.append(row)
        for subject in also:
            world.renewed_elsewhere(subject)
        if row["status"] == "active":
            world.grants.add(row["subject"])

    monkeypatch.setattr(grants_repo, "insert_row", insert_row)
    return ch


async def test_a_join_that_would_widen_an_acknowledged_source_becomes_a_request(
    monkeypatch: pytest.MonkeyPatch, world: _World, told: list[dict[str, Any]]
) -> None:
    """Fails when an open join adds a reader past a source's acknowledgement at once (a
    stamp would let anyone who may join withhold it from every reader) instead of filing
    a request the namespace's admins decide."""
    import server.identity.app.namespace_membership as ns

    ch = _joined_into(monkeypatch, world)
    ch.admins = ["ann"]
    out = await ns.handle_namespace_join(_join())
    assert (out.joined, out.status, out.pending_admins) == (False, "pending", ["ann"])
    assert [r["status"] for r in ch.inserted] == ["pending"]
    assert [m["requester"] for m in told] == ["alice"]
    assert (world.grants, world.count, world.due) == (set(READERS), 3, False)


async def test_a_join_within_the_acknowledged_count_grants_at_once_and_stamps_nothing(
    monkeypatch: pytest.MonkeyPatch, world: _World, told: list[dict[str, Any]]
) -> None:
    import server.identity.app.namespace_membership as ns

    world.renewed_elsewhere("eve")
    world.grants.discard("eve")  # eve's row was revoked since: four acknowledged, three read
    _joined_into(monkeypatch, world)
    out = await ns.handle_namespace_join(_join())
    assert (out.joined, out.status) == (True, "active")
    assert "alice" in world.grants and told == []
    assert (world.count, world.due) == (4, False)


async def test_a_grant_landing_during_a_join_is_stamped_by_the_check_after_its_claim(
    monkeypatch: pytest.MonkeyPatch, world: _World, told: list[dict[str, Any]]
) -> None:
    """Fails when the check after the join's claim counts the joiner as a reader already
    there: a grant renewed while the join wrote would leave the source read past its
    count with no due stamp."""
    import server.identity.app.namespace_membership as ns

    world.renewed_elsewhere("eve")
    world.grants.discard("eve")
    _joined_into(monkeypatch, world, "gus")
    out = await ns.handle_namespace_join(_join())
    assert (out.joined, out.status) == (True, "active")
    assert world.grants == {*READERS, "alice", "gus"}
    assert (world.count, world.due) == (4, True)


async def test_a_join_by_someone_who_reads_after_the_org_grew_stamps_nothing(
    monkeypatch: pytest.MonkeyPatch, org_grew: _World, told: list[dict[str, Any]]
) -> None:
    """Fails when a join that writes nothing, its caller holding the role already, runs
    the check after a grant's write: after the org's people grew past the acknowledged
    count it would stamp the source."""
    import server.identity.app.namespace_membership as ns
    from server.identity.store import grants as grants_repo

    ch = _joined_into(monkeypatch, org_grew)
    org_grew.grants.add("alice")
    viewer = GrantState(
        role="viewer", granted_by="ann", status="active", pending_role=None, pending_since=None
    )

    async def find_any_grant(org: str, namespace: str, subject: str, **_: Any) -> Any:
        return viewer if subject == "alice" else None

    monkeypatch.setattr(grants_repo, "find_any_grant", find_any_grant)
    out = await ns.handle_namespace_join(_join())
    assert (out.joined, out.status, ch.inserted, told) == (False, "active", [], [])
    assert (org_grew.count, org_grew.due) == (3, False)


async def test_a_join_before_the_fleet_mark_is_not_stamped_after_it(
    monkeypatch: pytest.MonkeyPatch, world: _World, told: list[dict[str, Any]]
) -> None:
    """Fails when a join that checked nothing before every live process kept
    acknowledgements is stamped by the check after its claim, once the mark lands during
    its write: before the mark no join becomes a request and none is stamped."""
    import server.identity.app.namespace_membership as ns
    from server.identity.store import grants as grants_repo

    _joined_into(monkeypatch, world)
    mark = _marked_later(monkeypatch)
    insert = grants_repo.insert_row

    async def marked(row: dict[str, Any], **kw: Any) -> None:
        mark()
        await insert(row, **kw)

    monkeypatch.setattr(grants_repo, "insert_row", marked)
    out = await ns.handle_namespace_join(_join())
    assert (out.joined, out.status, told) == (True, "active", [])
    assert world.grants == {*READERS, "alice"}
    assert (world.count, world.due) == (3, False)
