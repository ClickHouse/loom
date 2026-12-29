"""Presenting to an observed source (server/knowledge/app/presenters.py):
`knowledge.source.presenter_set` takes a present only from a person's own sign-in session,
under the current notice, from a reader of the source's collection with a connected
account of its kind, within the presenter cap; a stop needs none of it.
`knowledge.source.list` with `presentable` lists the observed sources the caller reads.

A defect these fail on: a bot, a minted token or an MCP call presenting for someone; a
present under an old notice, from a person who lost the collection or whose token does not
reach it, or with no account of the kind; a present past the cap; a failed grant read
taken as no access, or as access; a present through a new account keeping the old
account's listing, or a present made while presenting or waiting losing the person's
place; a present filed under no collection or judged by no history rule, a refused one
filed under the collection, or a stop judged by one; a stop refused for an old tab or a
lost collection, or written after the source's removal; a present or stop that reads the
source outside the lease or from a lagging replica; a list that shows a source on a
collection the caller does not read or another person's state, a listing in progress for
a person who waits, or drops a sent `unresolved` without naming it; a present the op does
not route to the person; and a listing pass that reads the caller's grants rather than
the presenter's own, takes a deactivated person or one without the collection as
presenting, or a failed read as an answer.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz, reach, scim, scim_people, sharing
from server.auth.reader_identity import ReaderIdentity
from server.core import request_work
from server.core.ch import sequential_reads_active
from server.core.errors import LoomServerError
from server.knowledge.api.models_presenters import KnowledgeSourcePresenterSetInput
from server.knowledge.api.models_sources import KnowledgeSourceListInput
from server.knowledge.app import connected_accounts, observed_cadence
from server.knowledge.app import presenters as app
from server.knowledge.domain import observed
from server.knowledge.domain import sources as domain
from server.knowledge.domain.connected_accounts import ConnectedAccount
from server.knowledge.domain.kinds.base import SINGLE_PRESENTER_OFFER
from server.knowledge.store import connected_accounts as connection_store
from server.knowledge.store import presenters as store
from server.knowledge.store import sources as source_store
from server.operations.base import Role
from server.operations.registry import OPERATIONS_BY_NAME
from server.operations.toolsets import _MCP_HIDDEN_OPS
from server.settings import settings

ORG = "acme"
PERSON = "reader@example.com"
SID = "5d1b7c1e-8f0a-4d63-9a51-0d1f2b3c4d5e"
WIKI = domain.KnowledgeSource(
    org=ORG,
    namespace="support",
    name="team-wiki",
    kind="notion",
    source_id=SID,
    access=domain.OBSERVED_ACCESS,
)


@dataclasses.dataclass
class World:
    """What the op reads, and the rows it wrote."""

    person_session: bool = True
    # The person the caller reads observed copies as (`reader_subject`); '' for nobody.
    reads_as: str = PERSON
    # The persons each presenter row read named.
    rows_for: list[list[str]] = dataclasses.field(default_factory=list)
    sources: list[domain.KnowledgeSource] = dataclasses.field(default_factory=lambda: [WIKI])
    role: Role | None | Exception = Role.VIEWER
    account: ConnectedAccount | None = dataclasses.field(
        default_factory=lambda: ConnectedAccount(
            ORG, PERSON, "notion", "conn-1", credential_enc="sealed", active=True
        )
    )
    rows: dict[str, store.PresenterRow] = dataclasses.field(default_factory=dict)
    joined: int = 0
    # The namespaces the caller's token reaches at viewer.
    readable: set[str] = dataclasses.field(default_factory=lambda: {"support"})
    scope_checks: list[tuple[str, Role]] = dataclasses.field(default_factory=list)
    written: list[store.PresenterRow] = dataclasses.field(default_factory=list)
    leases: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    role_reads: int = 0
    # Each source read: whether the lease was held, and whether it read sequentially.
    source_reads: list[tuple[bool, bool]] = dataclasses.field(default_factory=list)
    held: bool = False
    # The state a new present starts in, as the source's rate decides it, and whether the
    # lease was held at each decision.
    join: observed.PresenterState = observed.PresenterState.PRESENTING
    join_reads: list[bool] = dataclasses.field(default_factory=list)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    auth = SimpleNamespace(org=ORG, subject=PERSON, wields_platform_admin=False)
    monkeypatch.setattr(app, "current_auth", lambda: auth)
    monkeypatch.setattr(app, "is_primary_session", lambda _auth: w.person_session)
    monkeypatch.setattr(app, "reader_subject", lambda _auth: w.reads_as)

    async def _own_subject(_auth: Any) -> tuple[str, str]:
        return ORG, PERSON

    async def _latest(org: str, ids: list[str]) -> list[domain.KnowledgeSource]:
        w.source_reads.append((w.held, sequential_reads_active()))
        return [s for s in w.sources if s.source_id in ids]

    async def _role(org: str, person: str, namespace: str) -> Role | None:
        w.role_reads += 1
        if isinstance(w.role, Exception):
            raise w.role
        return w.role

    async def _get(org: str, subject: str, kind: str) -> ConnectedAccount | None:
        return w.account if w.account and w.account.kind == kind else None

    async def _available(account: ConnectedAccount) -> bool:
        return account.active

    async def _own_rows(
        org: str, source_ids: Any, persons: Any, **_: Any
    ) -> dict[str, store.PresenterRow]:
        w.rows_for.append(list(persons))
        return {sid: row for sid, row in w.rows.items() if sid in source_ids}

    async def _joined(org: str, source_id: str, *, besides: str, **_: Any) -> int:
        return w.joined

    async def _write(rows: list[store.PresenterRow], **_: Any) -> None:
        w.written.extend(rows)
        for row in rows:
            w.rows[row.source_id] = row

    @contextlib.asynccontextmanager
    async def _lease(org: str, namespace: str, **_: Any) -> AsyncIterator[None]:
        w.leases.append((org, namespace))
        w.held = True
        try:
            yield
        finally:
            w.held = False

    async def _active(org: str, access: str) -> list[domain.KnowledgeSource]:
        return [s for s in w.sources if s.access == access]

    async def _readable(org: str, namespaces: Any, **_: Any) -> list[str]:
        return sorted(set(namespaces) & w.readable)

    async def _in_scope(
        org: str, namespace: str, role: Role = Role.VIEWER, *, files_row: bool = False, **_: Any
    ) -> bool:
        w.scope_checks.append((namespace, role))
        held = namespace in w.readable
        if held and files_row:
            request_work.note_row_namespace(org, namespace)
        return held

    async def _handle(org: str, subject: str) -> str:
        return subject

    async def _join_state(src: domain.KnowledgeSource, besides: str) -> observed.PresenterState:
        w.join_reads.append(w.held)
        return w.join

    monkeypatch.setattr(connected_accounts, "own_subject", _own_subject)
    monkeypatch.setattr(connected_accounts, "available", _available)
    monkeypatch.setattr(source_store, "latest_by_id", _latest)
    monkeypatch.setattr(source_store, "active_with_access", _active)
    monkeypatch.setattr(sharing, "person_role", _role)
    monkeypatch.setattr(connection_store, "get", _get)
    monkeypatch.setattr(store, "own_rows", _own_rows)
    monkeypatch.setattr(store, "joined_count", _joined)
    monkeypatch.setattr(store, "write", _write)
    monkeypatch.setattr(app, "sources_lease", _lease)
    monkeypatch.setattr(authz, "readable_among", _readable)
    monkeypatch.setattr(authz, "row_in_scope", _in_scope)
    monkeypatch.setattr(reach, "login_handle", _handle)
    monkeypatch.setattr(observed_cadence, "join_state", _join_state)
    return w


def _set(present: bool = True, **kw: Any) -> Any:
    body: dict[str, Any] = {"org": ORG, "source_id": SID, "present": present}
    if present:
        body["notice_version"] = observed.NOTICE_VERSION
    body.update(kw)
    return app.handle_knowledge_source_presenter_set(KnowledgeSourcePresenterSetInput(**body))


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    detail = e.value.to_detail()
    detail["status"] = e.value.status_code
    return detail


def test_a_present_records_the_person_under_the_current_notice(world: World) -> None:
    out = asyncio.run(_set(opt_in_spaces=["b", "a", "b"]))
    assert (out.presenter_state, out.notice_version, out.changed) == (
        "presenting",
        observed.NOTICE_VERSION,
        True,
    )
    assert out.namespace == "support"
    [row] = world.written
    assert (row.person, row.connection_id, row.state) == (PERSON, "conn-1", "presenting")
    assert row.opt_in_spaces == ("a", "b") and row.last_complete_listing_at == store.NEVER
    assert world.leases == [(ORG, "support")]
    # Read again under the lease, on every replica: a removal that just released it
    # leaves no row behind.
    assert world.source_reads == [(False, False), (True, True)]


def test_only_a_person_s_own_sign_in_session_presents_or_stops(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.person_session = False
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    for call in (_set(), _set(present=False)):
        refused = _refusal(call)
        assert (refused["status"], refused["reason"]) == (403, "sign_in_session_required")
        assert "own sign-in session" in refused["message"]
    # With sign-in off nobody holds a session: the refusal names the setting to turn on.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    refused = _refusal(_set())
    assert (refused["status"], refused["reason"]) == (403, "sign_in_session_required")
    assert "LOOM_AUTH_REQUIRED" in refused["message"]
    assert world.written == [] and world.role_reads == 0


def test_the_op_is_a_person_s_act_and_hidden_from_mcp() -> None:
    op = OPERATIONS_BY_NAME["knowledge.source.presenter_set"]
    assert op.required_role == Role.VIEWER and op.row_scoped and op.audit
    assert "knowledge.source.presenter_set" in _MCP_HIDDEN_OPS


def test_a_present_needs_the_notice_and_its_current_version(world: World) -> None:
    missing = _refusal(_set(notice_version=None))
    assert (missing["status"], missing["field"]) == (422, "notice_version")
    stale = _refusal(_set(notice_version=observed.NOTICE_VERSION + 1))
    assert (stale["status"], stale["reason"]) == (409, "preview_changed")
    assert stale["notice_version"] == observed.NOTICE_VERSION
    # The step a client shows is the present's own, not the dry run's of the catalog row.
    assert "presentable" in stale["next_step"] and "dry run" not in stale["next_step"]
    assert world.written == []


def test_a_person_who_does_not_read_the_collection_gets_the_missing_row_answer(
    world: World,
) -> None:
    world.role = None
    refused = _refusal(_set())
    assert (refused["status"], refused["code"]) == (404, "SOURCE_NOT_FOUND")
    assert world.written == []


def test_a_token_that_does_not_reach_the_collection_gets_the_missing_row_answer(
    world: World,
) -> None:
    """Fails when a present is admitted on the person's own grants alone, without the
    token's reach on the source's collection."""
    world.readable = set()
    refused = _refusal(_set())
    assert (refused["status"], refused["code"]) == (404, "SOURCE_NOT_FOUND")
    assert world.scope_checks == [("support", Role.VIEWER)]
    assert world.role_reads == 0 and world.written == []


def test_a_present_is_filed_under_the_collection_whose_rules_judge_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a present is filed under no collection or asks no history rule before it
    writes, when a present refused as missing stays filed under the collection, or when a
    stop asks a rule: a person can always stop."""
    asked: list[tuple[str, tuple[str, str] | None, int]] = []

    async def _gate_row(op: str) -> None:
        asked.append((op, request_work.row_namespace(), len(world.written)))

    monkeypatch.setattr(app, "gate_row", _gate_row)

    async def _filed_under(present: bool) -> tuple[str, str] | None:
        request_work.begin()
        with contextlib.suppress(LoomServerError):
            await _set(present)
        return request_work.row_namespace()

    assert asyncio.run(_filed_under(True)) == (ORG, "support")
    assert asyncio.run(_filed_under(False)) is None
    world.role = None
    assert asyncio.run(_filed_under(True)) is None
    assert asked == [("knowledge.source.presenter_set", (ORG, "support"), 0)]


def test_a_failed_grant_read_refuses_retryably(world: World) -> None:
    world.role = RuntimeError("directory down")
    refused = _refusal(_set())
    assert refused["status"] == 503 and refused["retry_after_s"] == 1
    assert world.written == []


@pytest.mark.parametrize(
    "source",
    [
        dataclasses.replace(WIKI, access=domain.MIRRORED_ACCESS),
        dataclasses.replace(WIKI, active=False),
        dataclasses.replace(WIKI, credential_mode="connected"),
    ],
)
def test_a_source_that_is_not_an_active_observed_one_is_missing(
    world: World, source: domain.KnowledgeSource
) -> None:
    world.sources = [source]
    refused = _refusal(_set())
    assert (refused["status"], refused["code"]) == (404, "SOURCE_NOT_FOUND")
    assert world.role_reads == 0


def test_a_present_needs_the_person_s_own_account_of_the_kind(world: World) -> None:
    world.account = None
    refused = _refusal(_set())
    assert (refused["status"], refused["reason"]) == (409, "connection_missing")
    assert refused["kind"] == "notion" and world.written == []


def test_a_present_past_the_cap_is_refused_and_a_presenter_presents_again(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_observed_presenters_max", 3)
    world.joined = 3
    refused = _refusal(_set())
    assert (refused["status"], refused["reason"]) == (422, "limit_reached")
    assert refused["setting"] == "knowledge_observed_presenters_max" and world.written == []
    # One already presenting is not a new presenter: it is not counted again.
    world.rows[SID] = _row(state="presenting")
    assert asyncio.run(_set()).changed


def _row(**kw: Any) -> store.PresenterRow:
    row = store.presenter_row(
        ORG,
        "support",
        SID,
        PERSON,
        connection_id="conn-1",
        consented_at=datetime(2026, 12, 1, tzinfo=UTC),
        notice_version=observed.NOTICE_VERSION,
        version=5,
    )
    return dataclasses.replace(row, **kw)


def test_a_present_through_a_new_account_starts_with_no_listing(world: World) -> None:
    listed = datetime(2026, 12, 19, tzinfo=UTC)
    world.rows[SID] = _row(
        first_listing_state="complete", complete_pass="p1", last_complete_listing_at=listed
    )
    asyncio.run(_set())
    assert world.written[-1].last_complete_listing_at == listed
    assert world.written[-1].version > 5
    world.account = dataclasses.replace(world.account, connection_id="conn-2")  # type: ignore[arg-type]
    asyncio.run(_set())
    row = world.written[-1]
    assert row.connection_id == "conn-2" and row.last_complete_listing_at == store.NEVER
    assert row.first_listing_state == observed.FirstListingState.IN_PROGRESS


def test_a_present_the_source_s_rate_cannot_list_waits_and_a_presenter_keeps_their_place(
    world: World,
) -> None:
    """Fails when a present starts presenting past what the source's rate can list, the
    decision is read outside the lease, or one presenting already is sent to wait."""
    world.join = observed.PresenterState.WAITING
    out = asyncio.run(_set())
    assert out.presenter_state == "waiting" and world.written[-1].state == "waiting"
    assert world.join_reads == [True]
    world.rows[SID] = _row(state="presenting")
    out = asyncio.run(_set())
    assert out.presenter_state == "presenting" and world.join_reads == [True]


@pytest.mark.parametrize("state", ["presenting", "waiting"])
def test_presenting_again_keeps_the_time_a_person_began_and_so_their_place(
    world: World, state: str
) -> None:
    """Fails when a present made while the person presents or waits moves their
    `consented_at`, which orders those waiting, so a re-present sends them to the back."""
    began = datetime(2026, 12, 1, tzinfo=UTC)
    world.rows[SID] = _row(state=state, consented_at=began)
    out = asyncio.run(_set(single_presenter_opt_in=True))
    row = world.written[-1]
    assert (row.state, row.consented_at, out.consented_at) == (state, began, began)
    assert row.single_presenter_opt_in and world.join_reads == []
    # Through another account too: the listing starts again, the place stays.
    world.account = dataclasses.replace(world.account, connection_id="conn-2")  # type: ignore[arg-type]
    asyncio.run(_set())
    assert world.written[-1].consented_at == began
    # A present after a stop begins again now.
    world.rows[SID] = _row(state="stopped", consented_at=began)
    asyncio.run(_set())
    assert world.written[-1].consented_at > began and world.join_reads == [True]


def test_the_list_shows_a_presenter_s_first_listing_and_what_became_readable(
    world: World,
) -> None:
    """Fails when a listing's counts are shown before it completed, or the counts of a
    presenter who waits."""
    listed = datetime(2026, 12, 20, 8, tzinfo=UTC)
    world.rows[SID] = _row(state="presenting")
    [entry] = _list().presentable
    assert (entry.first_listing_state, entry.readable_from) == ("in_progress", None)
    world.rows[SID] = _row(
        state="presenting",
        first_listing_state="complete",
        complete_pass="p1",
        last_complete_listing_at=listed,
        readable_count=120,
        held_back_count=3,
    )
    [entry] = _list().presentable
    assert (entry.readable_from, entry.readable_count, entry.held_back_count) == (listed, 120, 3)
    world.rows[SID] = dataclasses.replace(world.rows[SID], state="waiting")
    [entry] = _list().presentable
    assert (entry.readable_from, entry.readable_count, entry.held_back_count) == (None, 0, 0)
    # A person who waits has no listing in progress.
    world.rows[SID] = _row(state="waiting")
    [entry] = _list().presentable
    assert entry.first_listing_state == ""


def test_the_list_says_whether_the_source_offers_the_single_presenter_opt_in(
    world: World,
) -> None:
    [entry] = _list().presentable
    assert entry.single_presenter_offered is True
    world.sources = [
        dataclasses.replace(s, kind_options={SINGLE_PRESENTER_OFFER.key: False})
        for s in world.sources
    ]
    [entry] = _list().presentable
    assert entry.single_presenter_offered is False


def test_a_stop_reads_no_notice_and_no_grant(world: World) -> None:
    world.rows[SID] = _row()
    world.role = None
    world.readable = set()
    out = asyncio.run(_set(present=False, notice_version=0))
    assert (out.presenter_state, out.changed) == ("stopped", True)
    assert world.written[-1].state == "stopped" and world.role_reads == 0
    assert world.scope_checks == []
    again = asyncio.run(_set(present=False))
    assert (again.presenter_state, again.changed) == ("stopped", False)
    assert len(world.written) == 1


def test_a_stop_with_no_presenter_row_is_missing(world: World) -> None:
    refused = _refusal(_set(present=False))
    assert (refused["status"], refused["code"]) == (404, "SOURCE_NOT_FOUND")


def test_a_stop_writes_under_the_lease_and_never_after_the_source_is_removed(
    world: World,
) -> None:
    """Fails when a stop that read its row before a removal deleted the source's rows
    writes a `stopped` row after it, keeping the person's login handle and connection."""
    world.rows[SID] = _row()
    world.sources = [dataclasses.replace(WIKI, active=False)]
    refused = _refusal(_set(present=False))
    assert (refused["status"], refused["code"]) == (404, "SOURCE_NOT_FOUND")
    assert world.written == [] and world.source_reads == [(True, True)]
    world.sources = [WIKI]
    assert asyncio.run(_set(present=False)).changed
    assert world.leases == [(ORG, "support")] * 2 and world.written[-1].state == "stopped"


def test_the_audit_row_records_the_act_and_the_spaces_by_count(world: World) -> None:
    sent = KnowledgeSourcePresenterSetInput(
        org=ORG,
        source_id=SID,
        present=True,
        notice_version=1,
        opt_in_spaces=["private-space-1", "private-space-2"],
    )
    subject = app.presenter_set_audit_subject(sent, None)
    assert subject == {
        "source_id": SID,
        "present": True,
        "notice_version": 1,
        "single_presenter_opt_in": False,
        "opt_in_spaces": 2,
    }
    out = asyncio.run(_set())
    assert app.presenter_set_audit_namespace(sent, out.model_dump()) == "support"


def _list(**kw: Any) -> Any:
    return asyncio.run(
        app.list_presentable(
            KnowledgeSourceListInput(org=ORG, namespace="support", presentable=True, **kw)
        )
    )


def test_the_list_shows_the_observed_sources_the_caller_reads_with_their_state(
    world: World,
) -> None:
    hidden = dataclasses.replace(WIKI, namespace="finance", name="ledger", source_id="other-id")
    mirrored = dataclasses.replace(WIKI, access=domain.MIRRORED_ACCESS, source_id="m-id")
    world.sources = [WIKI, hidden, mirrored]
    world.rows[SID] = _row(state="waiting")
    out = _list()
    assert [(p.id, p.presenter_state) for p in out.presentable] == [(SID, "waiting")]
    assert out.presentable[0].notice_version == observed.NOTICE_VERSION
    assert out.presenter_notice == observed.NOTICE
    assert out.sources == [] and out.applied == []


def test_the_list_names_the_unresolved_report_it_does_not_answer(world: World) -> None:
    """Fails when a presentable list drops a sent `unresolved` without naming it."""
    [applied] = _list(unresolved=True).applied
    assert (applied.field, applied.requested, applied.served, applied.reason) == (
        "unresolved",
        True,
        False,
        "presentable",
    )


def test_the_list_orders_the_sources_by_namespace_then_name(world: World) -> None:
    """Fails when the list keeps the registry's order, or orders by name alone."""
    world.readable = {"support", "design"}
    world.sources = [
        dataclasses.replace(WIKI, name="zeta-notes", source_id="z-id"),
        dataclasses.replace(WIKI, namespace="design", name="specs", source_id="s-id"),
        WIKI,
        dataclasses.replace(WIKI, namespace="design", name="briefs", source_id="b-id"),
    ]
    assert [(p.namespace, p.name) for p in _list().presentable] == [
        ("design", "briefs"),
        ("design", "specs"),
        ("support", "team-wiki"),
        ("support", "zeta-notes"),
    ]


def test_the_list_reads_no_state_for_a_caller_who_reads_as_no_person(
    world: World,
) -> None:
    """An acting-for call reads observed copies as nobody, so it is told no state."""
    world.rows[SID] = _row(state="presenting")
    world.reads_as = ""
    assert [p.presenter_state for p in _list().presentable] == [""]
    assert world.rows_for == []


def test_the_list_reads_the_state_of_the_person_a_consented_bot_reads_as(
    world: World,
) -> None:
    """Fails when only a person's own session is told their state: a bot's token under
    their consent reads their observed copies by their presenter rows, so it is told
    the same state those reads use."""
    world.rows[SID] = _row(state="presenting")
    world.person_session = False
    world.reads_as = "delegator@example.com"
    assert [p.presenter_state for p in _list().presentable] == ["presenting"]
    assert world.rows_for == [["delegator@example.com"]]


def test_a_state_this_build_does_not_know_reads_as_none() -> None:
    assert app._state_name("presenting") == "presenting"
    assert app._state_name("a-later-state") == ""


# -- the standing the listing pass reads -----------------------------------------------


def _standing(
    monkeypatch: pytest.MonkeyPatch,
    *,
    refused: bool | Exception = False,
    role: Role | None | Exception = Role.VIEWER,
    emails: frozenset[str] | None = frozenset({"ada@example.com"}),
    decides: Any = None,
    person: str = PERSON,
) -> tuple[bool | None, list[tuple[str, ...]]]:
    """`still_presents` for `person`'s row, run as the listing pass runs it, with no request
    auth: a read of the caller's auth or of the caller's reach fails the test. Its answer,
    and each read it made. `emails` are the person's verified addresses, None when they did
    not resolve; `decides` answers for provisioning in place of `refused`."""
    asked: list[tuple[str, ...]] = []

    async def _refuses(subject: str, *, org: str, **_: Any) -> bool:
        asked.append(("provisioning", org, subject))
        if isinstance(refused, Exception):
            raise refused
        return refused

    async def _role(org: str, person: str, namespace: str) -> Role | None:
        asked.append(("role", org, person, namespace))
        if isinstance(role, Exception):
            raise role
        return role

    def _caller(*_: Any, **__: Any) -> Any:
        raise AssertionError("the listing pass binds no request auth")

    async def _resolved(org: str, subject: str) -> ReaderIdentity | None:
        return None if emails is None else ReaderIdentity(subject, emails, frozenset())

    monkeypatch.setattr(app, "resolve_reader", _resolved)
    monkeypatch.setattr(scim, "refuses_subject", decides or _refuses)
    monkeypatch.setattr(sharing, "person_role", _role)
    monkeypatch.setattr(app, "current_auth", _caller)
    monkeypatch.setattr(authz, "row_in_scope", _caller)
    monkeypatch.setattr(authz, "row_reach", _caller)
    row = store.presenter_row(
        ORG,
        "support",
        SID,
        person,
        connection_id="conn-1",
        consented_at=datetime(2026, 12, 1, tzinfo=UTC),
        notice_version=observed.NOTICE_VERSION,
        version=1,
    )
    return asyncio.run(app.still_presents(WIKI, row)), asked


def test_a_presenter_who_reads_the_collection_still_presents_on_their_own_grants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found, asked = _standing(monkeypatch, role=Role.VIEWER)
    assert found is True
    assert asked == [("provisioning", ORG, PERSON), ("role", ORG, PERSON, "support")]
    assert _standing(monkeypatch, role=Role.ADMIN)[0] is True


def test_a_deactivated_presenter_no_longer_presents_and_no_role_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found, asked = _standing(monkeypatch, refused=True)
    assert found is False and asked == [("provisioning", ORG, PERSON)]


def test_a_presenter_named_without_an_address_stops_when_theirs_is_deactivated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the pass asks provisioning by the person's name alone: a deployment that
    does not require provisioning reads a deactivation by address, and this name has none."""
    monkeypatch.setattr(scim_people, "requires_provisioning", lambda: False)

    async def _deactivated(email: str, org: str) -> bool:
        return email == "ada@example.com"

    monkeypatch.setattr(scim, "remembered_deactivated", _deactivated)
    decides = scim_people.refuses_subject
    assert _standing(monkeypatch, decides=decides, person="ada")[0] is False
    other = frozenset({"grace@example.com"})
    assert _standing(monkeypatch, decides=decides, person="ada", emails=other)[0] is True


@pytest.mark.parametrize("emails", [None, frozenset()], ids=["unresolved", "none verified"])
def test_a_presenter_with_no_address_read_is_asked_by_name(
    monkeypatch: pytest.MonkeyPatch, emails: frozenset[str] | None
) -> None:
    """The name and the role decide; the account of an unresolved person is refused when the
    pass opens it (`connected_accounts._standing`)."""
    assert _standing(monkeypatch, emails=emails)[0] is True
    assert _standing(monkeypatch, emails=emails, refused=True)[0] is False
    assert _standing(monkeypatch, emails=emails, role=None)[0] is False


def test_a_presenter_whose_grant_was_revoked_no_longer_presents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _standing(monkeypatch, role=None)[0] is False


def test_a_failed_read_answers_none_never_an_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """None skips the presenter for the pass and leaves their row: neither stopped, as
    False would, nor listed, as True would."""
    assert _standing(monkeypatch, refused=RuntimeError("directory down"))[0] is None
    assert _standing(monkeypatch, role=RuntimeError("grants down"))[0] is None
