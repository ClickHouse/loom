"""Presenting to an observed source (docs/architecture/document-sources.md, Observed
access): `knowledge.source.presenter_set`, a person's own act, and the observed sources a
person may present to, which `knowledge.source.list` answers with `presentable`.

A present is taken only from a person's own primary sign-in session
(`sessions.is_primary_session`); MCP never reaches the op. It needs the current notice's
version; the session's reach on the source's collection at viewer (`authz.row_in_scope`),
as any op addressed by an org-wide id needs, and the person's own role there
(`sharing.person_role`, at least viewer, the read the listing pass repeats); and their
active connected account of the source's kind, whose connection the row records. The
reach check files the call under that collection, whose history rules then judge the
present (`policy_gate.gate_row`). A stop takes no notice, reads no role and asks no rule,
so a person with an old tab, or one who lost the collection, can always stop. A source
the caller may not present to answers as one that does not exist. A present starts
`waiting` while the source's rate cannot list one more presenter at its cadence
(`observed_cadence.join_state`), and its first listing runs at the source's next pass
once it is `presenting`.

The listing pass, which binds no request auth, asks `still_presents` before each
presenter's listing: the person's own standing and grants, never the caller's."""

from __future__ import annotations

import dataclasses
import logging
from typing import Any, Final, cast

from server.auth import authz, reach, scim, sharing
from server.auth.context import current_auth
from server.auth.reader_identity import reader_subject, resolve_reader
from server.auth.sessions import is_primary_session
from server.core import request_work
from server.core.ch import sequential_reads, set_query_tag
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.errors import (
    BackendUnavailableError,
    NotFoundError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.read_envelope import Applied
from server.identity.app.policy_gate import gate_row
from server.knowledge.api.models_presenters import (
    FirstListingStateName,
    KnowledgeSourcePresentable,
    KnowledgeSourcePresenterSetInput,
    KnowledgeSourcePresenterSetOutput,
    PresenterStateName,
)
from server.knowledge.api.models_sources import KnowledgeSourceListInput, KnowledgeSourceListOutput
from server.knowledge.app import connected_accounts, observed_cadence
from server.knowledge.app.sources import sources_lease
from server.knowledge.domain import observed
from server.knowledge.domain.connected_accounts import KINDS as CONNECTION_KINDS
from server.knowledge.domain.sources import OBSERVED_ACCESS, KnowledgeSource, is_observed
from server.knowledge.store import connected_accounts as connection_store
from server.knowledge.store import presenters as store
from server.knowledge.store import sources as source_store
from server.operations.base import Role
from server.settings import settings

log = logging.getLogger(__name__)

_NOT_A_PERSON: Final = (
    "presenting to an observed source is a person's own act: call it from your own sign-in "
    "session, in the dashboard's Settings → Connected accounts or after `loom login`; a "
    "bot, a service token, a minted token or a call acting for someone else cannot present"
)
_NOT_FOUND: Final = "no observed source you may present to holds this id"
_NOTICE_REQUIRED: Final = (
    "notice_version: required with present true; knowledge.source.list with presentable "
    "names the current one"
)


def _missing() -> NotFoundError:
    """The answer for a source that does not exist, is not observed, or that the caller
    may not present to (or, for a stop, holds no row of theirs): alike, so it confirms no
    id, and the call's ledger row names no collection a check noted."""
    request_work.drop_row_namespace()
    return NotFoundError(_NOT_FOUND, code="SOURCE_NOT_FOUND")


def _person_session() -> None:
    """403 unless the caller is a person's own primary sign-in session; with sign-in off
    the refusal names the setting, since nobody holds a session."""
    if not is_primary_session(current_auth()):
        raise connected_accounts.session_refusal(_NOT_A_PERSON)


async def _observed_source(org: str, source_id: str) -> KnowledgeSource:
    """The active observed source of `source_id`, else the missing-row answer."""
    for src in await source_store.latest_by_id(org, [source_id]):
        if src.source_id == source_id and src.active and is_observed(src):
            return src
    raise _missing()


async def _person_reads(org: str, person: str, namespace: str) -> bool:
    """Whether `person`'s own grants give them at least viewer on `namespace`, the read
    the listing pass repeats; 503 when the grants could not be read."""
    try:
        role = await sharing.person_role(org, person, namespace)
    except Exception as e:  # an unread role records nothing: 503
        log.warning("presenter_set: the person's role did not read: %s", error_summary(e))
        raise BackendUnavailableError(
            "your access to the source's collection could not be read; nothing was recorded, "
            "retry shortly",
            retry_after_s=1,
        ) from e
    return role is not None and role >= Role.VIEWER


async def still_presents(src: KnowledgeSource, row: store.PresenterRow) -> bool | None:
    """Whether the presenter of `row` may still be listed for the observed `src`, read
    with no request auth from the person's own state: provisioning does not refuse them
    (`scim.refuses_subject`, the check a sign-in makes, asked of their verified addresses
    too: a deactivation names an address, and a person's name can hold none) and their own
    grants give them at least viewer on the source's collection (`sharing.person_role`).
    False: the pass sets them `stopped` and their account makes no request. None when a
    read failed: the pass skips them and leaves their row, so their last listing ages past
    the bound. A person whose addresses do not resolve is asked by name alone; opening
    their account then refuses them, which the pass records as a failed listing."""
    try:
        identity = await resolve_reader(src.org, row.person)
        emails = tuple(sorted(identity.emails)) if identity is not None else ()
        if await scim.refuses_subject(row.person, org=src.org, also=emails):
            return False
        role = await sharing.person_role(src.org, row.person, src.namespace)
    except Exception as e:  # noqa: BLE001 — an unread standing skips the presenter, closed
        log.info("observed listing: a presenter's standing did not read: %s", error_summary(e))
        return None
    return role is not None and role >= Role.VIEWER


async def _connection(org: str, person: str, kind: str) -> str:
    """The id of `person`'s active, usable connected account of `kind`; 409
    `connection_missing` with none."""
    account = await connection_store.get(org, person, kind) if kind in CONNECTION_KINDS else None
    if account is None or not await connected_accounts.available(account):
        raise PreconditionFailedError(
            f"presenting needs your own connected {kind} account: connect it in Settings → "
            "Connected accounts, then present again; nothing was recorded",
            reason="connection_missing",
            kind=kind,
        )
    return account.connection_id


async def handle_knowledge_source_presenter_set(
    input: KnowledgeSourcePresenterSetInput,
) -> KnowledgeSourcePresenterSetOutput:
    set_query_tag("knowledge.source.presenter_set")
    _person_session()
    source_id = str(input.source_id)
    if not input.present:
        return await _stop(input.org, source_id)
    if input.notice_version is None:
        raise ValidationError(_NOTICE_REQUIRED, field="notice_version")
    if input.notice_version != observed.NOTICE_VERSION:
        raise PreconditionFailedError(
            "the notice changed since you were shown it: read the current notice and present "
            "again; nothing was recorded",
            reason="preview_changed",
            notice_version=observed.NOTICE_VERSION,
            next_step="Read the current notice with knowledge.source.list presentable=true "
            "and present again with its notice_version.",
        )
    org, person = await connected_accounts.own_subject(current_auth())
    if org != input.org:
        raise _missing()
    src = await _observed_source(org, source_id)
    if not await authz.row_in_scope(org, src.namespace, Role.VIEWER, files_row=True):
        raise _missing()
    if not await _person_reads(org, person, src.namespace):
        raise _missing()
    await gate_row("knowledge.source.presenter_set")
    connection = await _connection(org, person, src.kind)
    async with sources_lease(org, src.namespace):
        # Under the lease no other source write lands, and no other join counts. A
        # removal that released it a moment ago is read on every replica.
        with sequential_reads():
            src = await _observed_source(org, source_id)
        prior = (await store.own_rows(org, [source_id], [person])).get(source_id)
        held = prior if prior is not None and observed.joined(prior.state) else None
        cap = settings.knowledge_observed_presenters_max
        if held is None and await store.joined_count(org, source_id, besides=person) >= cap:
            raise ValidationError(
                f"the source already has {cap} presenters "
                "(knowledge_observed_presenters_max); nothing was recorded",
                reason="limit_reached",
                setting="knowledge_observed_presenters_max",
            )
        if held is not None:
            state = held.state  # presenting again keeps their state and their place
        else:
            state = (await observed_cadence.join_state(src, person)).value
        row = _presented(src, person, connection, input, prior, held, state=state)
        await store.write([row])
    return _answer(row, changed=True)


def _presented(
    src: KnowledgeSource,
    person: str,
    connection: str,
    input: KnowledgeSourcePresenterSetInput,
    prior: store.PresenterRow | None,
    held: store.PresenterRow | None,
    *,
    state: str,
) -> store.PresenterRow:
    """The row a present writes, in `state`, above the version of `prior`, the person's
    row as stored. A presenter who presents again while they present or wait (`held`:
    `prior` while it is in a joined state) keeps the time they began, which orders those
    waiting, so their place too; through the same connection they keep their listing.
    Any other present starts now, with none."""
    row = store.presenter_row(
        src.org,
        src.namespace,
        src.source_id,
        person,
        connection_id=connection,
        consented_at=held.consented_at if held is not None else utc_now(),
        notice_version=observed.NOTICE_VERSION,
        version=store.next_version(prior),
        state=state,
        single_presenter_opt_in=input.single_presenter_opt_in,
        opt_in_spaces=input.opt_in_spaces,
    )
    if held is not None and held.connection_id == connection:
        row = dataclasses.replace(
            row,
            first_listing_state=held.first_listing_state,
            complete_pass=held.complete_pass,
            last_complete_listing_at=held.last_complete_listing_at,
            listing_failed_at=held.listing_failed_at,
            readable_count=held.readable_count,
            held_back_count=held.held_back_count,
            listing_requests=held.listing_requests,
        )
    return row


async def _own_row(org: str, source_id: str, person: str) -> store.PresenterRow:
    """`person`'s row on the source, else the missing-row answer."""
    row = (await store.own_rows(org, [source_id], [person])).get(source_id)
    if row is None:
        raise _missing()
    return row


async def _stop(org: str, source_id: str) -> KnowledgeSourcePresenterSetOutput:
    """A stop: the caller's row on the source written `stopped`, whatever their role or
    notice; the missing-row answer when they hold none, or once the source is removed."""
    found, person = await connected_accounts.own_subject(current_auth())
    if found != org:
        raise _missing()
    prior = await _own_row(org, source_id, person)
    if prior.state == observed.PresenterState.STOPPED:
        return _answer(prior, changed=False)
    async with sources_lease(org, prior.namespace):
        # Under the lease a removal either deleted the source's rows already, and the
        # source reads removed, or deletes this one after it.
        with sequential_reads():
            await _observed_source(org, source_id)
        prior = await _own_row(org, source_id, person)
        if prior.state == observed.PresenterState.STOPPED:
            return _answer(prior, changed=False)
        row = dataclasses.replace(
            prior, state=observed.PresenterState.STOPPED.value, version=store.next_version(prior)
        )
        await store.write([row])
    return _answer(row, changed=True)


def _answer(row: store.PresenterRow, *, changed: bool) -> KnowledgeSourcePresenterSetOutput:
    return KnowledgeSourcePresenterSetOutput(
        source_id=row.source_id,
        namespace=row.namespace,
        presenter_state=_state_name(row.state),
        notice_version=row.notice_version,
        consented_at=row.consented_at,
        changed=changed,
    )


def presenter_set_audit_subject(
    input: KnowledgeSourcePresenterSetInput, output: Any
) -> dict[str, Any]:
    """What knowledge.source.presenter_set's audit row records: the source, whether the
    call presented or stopped, the notice version a present was shown and its opt-ins,
    the spaces by count. The actor is the person."""
    subject: dict[str, Any] = {"source_id": str(input.source_id), "present": input.present}
    if input.present:
        subject |= {
            "notice_version": input.notice_version,
            "single_presenter_opt_in": input.single_presenter_opt_in,
            "opt_in_spaces": len(input.opt_in_spaces),
        }
    return subject


def presenter_set_audit_namespace(_input: Any, response: Any) -> str:
    """The collection the source is registered in, which the audit row is filed under."""
    return str(response["namespace"])


async def list_presentable(input: KnowledgeSourceListInput) -> KnowledgeSourceListOutput:
    """`knowledge.source.list` with `presentable`: the org's active observed sources on
    the collections the caller reads, each with the caller's presenter state, by namespace
    and name. The state is that of the person the call reads observed copies as
    (`reader_subject`): their own session, a token that reads as its creator, or a bot's
    token under their consent, whose reads their presenter rows decide. Any other caller,
    an acting-for call among them, reads every state as ''. A sent `unresolved` is named
    in `applied`."""
    org = input.org
    found = await source_store.active_with_access(org, OBSERVED_ACCESS)
    sources = [s for s in found if is_observed(s)]
    readable = set(
        await authz.readable_among(
            org, {s.namespace for s in sources}, unverified="presentable sources"
        )
    )
    shown = sorted(
        (s for s in sources if s.namespace in readable), key=lambda s: (s.namespace, s.name)
    )
    rows: dict[str, store.PresenterRow] = {}
    auth = current_auth()
    reader = reader_subject(auth) if auth is not None and auth.org == org else ""
    if shown and reader:
        person = await reach.login_handle(org, reader)
        rows = await store.own_rows(org, [s.source_id for s in shown], [person])
    # No source entry is listed, so none carries an unresolved report.
    applied = (
        [Applied(field="unresolved", requested=True, served=False, reason="presentable")]
        if input.unresolved
        else []
    )
    return KnowledgeSourceListOutput(
        enabled=bool(settings.knowledge_source_sync_enabled),
        self_service=bool(settings.knowledge_source_self_service_enabled),
        presentable=[_presentable(s, rows.get(s.source_id)) for s in shown],
        presenter_notice=observed.NOTICE,
        applied=applied,
        # The namespace list's own fields; a presentable answer lists no source of it.
        extractor_defaults=None,
        facet_count_fields_max=None,
    )


def _presentable(
    src: KnowledgeSource, row: store.PresenterRow | None
) -> KnowledgeSourcePresentable:
    """`src` as the caller whose row on it is `row` (None: they hold none) is shown it:
    their state, and while they present, their listing's progress and counts."""
    entry = KnowledgeSourcePresentable(
        id=src.source_id,
        name=src.name,
        kind=src.kind,
        namespace=src.namespace,
        presenter_state=_state_name(row.state if row else ""),
        notice_version=observed.NOTICE_VERSION,
        single_presenter_offered=observed.single_presenter_offered(src),
    )
    if row is None:
        return entry
    entry.single_presenter_opt_in = row.single_presenter_opt_in
    if row.state != observed.PresenterState.PRESENTING:
        return entry  # a waiting or stopped row has no listing to show
    entry.first_listing_state = cast(
        FirstListingStateName,
        row.first_listing_state if row.first_listing_state in observed.FirstListingState else "",
    )
    if row.complete_pass:
        entry.readable_from = row.last_complete_listing_at
        entry.readable_count = row.readable_count
        entry.held_back_count = row.held_back_count
    return entry


def _state_name(state: str) -> PresenterStateName:
    """A stored state as the wire names it: one this build does not know reads as ''."""
    return cast(PresenterStateName, state if state in observed.PresenterState else "")


__all__ = [
    "handle_knowledge_source_presenter_set",
    "list_presentable",
    "presenter_set_audit_namespace",
    "presenter_set_audit_subject",
    "still_presents",
]
