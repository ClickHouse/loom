"""Crawl registration binds a current administrator to an exact delegated source."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import hmac
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

from server.auth import login, machines, source_registration
from server.auth.context import current_auth
from server.auth.single_user import acting_subject
from server.clients import _vendor, gdrive
from server.clients._vendor import RateLimited, Unreachable, VendorError
from server.core import request_work
from server.core.ch import get_client, own_write_reads, set_query_tag
from server.core.diagnostics import private_work
from server.core.errors import (
    BackendUnavailableError,
    BadConfigError,
    LoomServerError,
    OverloadedError,
    ValidationError,
)
from server.core.secrets_at_rest import seal
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceAddOutput,
    KnowledgeSourceCheckOutput,
    KnowledgeSourceCrawlProof,
    KnowledgeSourceProbe,
    KnowledgeSourceRotateOutput,
    KnowledgeSourceUpdateInput,
    KnowledgeSourceUpdateOutput,
)
from server.knowledge.app import (
    catalog_admin,
    crawl_authority,
    crawl_delegation,
    crawl_expansion,
    mirror_readiness,
    source_draw,
    source_gates,
)
from server.knowledge.app import sources as ops
from server.knowledge.domain import sources as domain
from server.knowledge.domain.source_crawl import Options
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from server.settings import settings

_CRAWL_MIGRATION = 119


def unavailable() -> ValidationError:
    return ValidationError("crawl source authority unavailable", code="CREDENTIAL_REFUSED")


@contextmanager
def _refusals(*, retryable: bool | None = None) -> Iterator[None]:
    """A refusal of the crawl authority's checks (the presenter's permit, the registrant's
    approval) as a crawl op answers it: `unavailable()`, whatever refused. One made after a
    read the check needed failed (`fail_closed.marks_unverified`), and a failed SCIM
    standing read, answer 503: the check could not tell, so it admits nothing and a later
    try may pass. `retryable`: True where no caller has written yet, so a resend of an op
    that is not idempotent is safe too; None leaves it to the op. A coded error is
    answered as raised."""
    try:
        yield
    except login.SignInUnavailable:
        raise _standing_unavailable(retryable) from None
    except (PermissionError, ValueError) as e:
        if isinstance(e, LoomServerError):
            raise
        if getattr(e, "unverified", False):
            raise _standing_unavailable(retryable) from None
        raise unavailable() from None


def _standing_unavailable(retryable: bool | None) -> BackendUnavailableError:
    return BackendUnavailableError(
        "crawl source standing unavailable", operation="crawl", retryable=retryable
    )


@asynccontextmanager
async def private() -> AsyncIterator[None]:
    """A crawl op's private work, its failures as the op answers them. An upstream that
    answered, in the scope its caller watches (`_vendor.watching`), that its API is turned
    off is refused as such (`ops._disabled_refusal`), never as the authority."""
    if not request_work.mark_mirrored():
        raise unavailable()
    with private_work(), _refusals():
        try:
            yield
        except (Unreachable, RateLimited, TimeoutError):
            # The provider failed to answer or throttled the call; it did not refuse the
            # credential.
            raise BackendUnavailableError("crawl provider unavailable", operation="crawl") from None
        except VendorError as e:
            if e.status >= 500:
                raise BackendUnavailableError(
                    "crawl provider unavailable", operation="crawl"
                ) from None
            if (off := _vendor.disabled()) is not None:
                raise ops._disabled_refusal(off) from None
            raise unavailable() from None


@asynccontextmanager
async def _registering() -> AsyncIterator[None]:
    """`private` for add, update and rotate, in a scope of their own that notes an
    upstream's answer that its API is turned off; a check's caller opens its scope."""
    with _vendor.watching():
        async with private():
            yield


async def require_operator(
    source: KnowledgeSource, *, fresh: bool = True
) -> source_registration.AdminPermit:
    if source.credential_mode != "crawl" or not request_work.mark_mirrored():
        raise unavailable()
    # Every caller but `check` calls this outside `private()`: refuse here as it would.
    # Each asks it before it writes (remove's ask under the lease follows only link
    # retractions, which a refusal marks pending again), so its 503 is safe to resend.
    with _refusals(retryable=True):
        return await source_registration.current_permit(crawl_authority.scope(source), fresh=fresh)


@dataclasses.dataclass
class _Draft:
    source: KnowledgeSource
    permit: source_registration.AdminPermit
    expected: KnowledgeSource | None
    deadline: float
    members: int = 0

    async def validate(self, *, fresh: bool = False) -> None:
        """The Directory steps call this around every read: they keep the org's grant
        caches. The permit's own read and the commit under the lease are fresh."""
        source = self.source
        if time.monotonic() >= self.deadline:
            raise TimeoutError("crawl registration deadline")
        await self.permit.validate(source.org, fresh=fresh)
        if not await mirror_readiness.serving() or not settings.auth_actually_required():
            raise unavailable()
        await ops._require_source_namespace(source.org, source.namespace)
        await ops._require_no_erasure(source.org, source.namespace)
        if self.expected is None:
            await ops._require_free(source.org, source.namespace, source.name)
        else:
            with own_write_reads():
                current = await store.latest_source(source.org, source.namespace, source.name)
            if current != self.expected:
                raise OverloadedError("the crawl source changed; retry", retry_after_s=1)
        await self.permit.validate(source.org, fresh=False)


async def _draft(source: KnowledgeSource, expected: KnowledgeSource | None) -> _Draft:
    permit = await source_registration.current_permit(crawl_authority.scope(source))
    draft = _Draft(
        source, permit, expected, time.monotonic() + settings.knowledge_source_probe_timeout_s
    )
    await draft.validate()
    if not await machines.fleet_at(get_client(), _CRAWL_MIGRATION):
        raise OverloadedError("not every process enforces crawl authority yet", retry_after_s=30)
    await draft.validate()
    return draft


async def _approve(
    source: KnowledgeSource,
    credential: str,
    *,
    expected: KnowledgeSource | None,
) -> tuple[KnowledgeSource, _Draft]:
    draft = await _draft(source, expected)
    async with asyncio.timeout_at(draft.deadline):
        ops._require_sealable(credential)
        account = gdrive.parse_service_account(credential)
        bounds = crawl_authority.configured_bounds()
        expansion = await crawl_expansion.expand(
            Options.parse(source.crawl_options),
            account,
            standing=draft,
            limits=bounds,
            deadline=draft.deadline,
            org=source.org,
        )
        await crawl_delegation.require_read_only(
            account,
            subject=Options.parse(source.crawl_options).directory_subject,
            standing=draft,
            deadline=draft.deadline,
            max_bytes=bounds.body_bytes,
        )
        draft.members = len(expansion.people)
        await draft.validate()
        source = dataclasses.replace(source, crawl_customer_id=expansion.customer)
        auth = current_auth()
        if auth is None:
            raise unavailable()
        subject, approval = await source_registration.capture(auth, crawl_authority.scope(source))
        source = dataclasses.replace(
            source,
            registrant_subject=subject,
            approval_enc=approval,
            secret_enc=seal(ops._SECRET_PURPOSE, credential),
            credential_enc="",
        )
        await draft.validate()
        return source, draft


async def _commit(source: KnowledgeSource, draft: _Draft) -> None:
    async with ops.sources_lease(source.org, source.namespace):
        await draft.validate(fresh=True)
        # Recheck the approval under the publication lease.
        await crawl_authority.validate_indexed(source)
        await store.write_state(
            source.org,
            source.namespace,
            source.name,
            source_id=source.source_id,
            state_value="",
            detail={},
        )
        await store.insert_source(source)
        await draft.permit.validate(source.org, fresh=False)
        await crawl_authority.validate_indexed(source)


def _options(value: Any) -> dict[str, Any]:
    """The selection as stored; a malformed one is the caller's to fix (`BAD_CONFIG`)."""
    try:
        return Options.parse(value).stored()
    except ValueError:
        raise BadConfigError(
            "crawl_options: a valid directory_subject and 1-2000 subjects, each a person or "
            "group with a valid address, named once"
        ) from None


def _renew(source: KnowledgeSource, credential: str) -> KnowledgeSource:
    return dataclasses.replace(
        source,
        crawl_generation=uuid.uuid4().hex,
        crawl_credential_hash=hashlib.sha256(credential.encode()).hexdigest(),
        approval_enc="",
        registrant_subject="",
        crawl_customer_id="",
    )


async def add(
    input: KnowledgeSourceAddInput,
    *,
    name: str,
    kind: str,
    config: dict[str, Any],
    items: list[dict[str, Any]],
    tier: str,
    tier_override: str,
) -> KnowledgeSourceAddOutput:
    set_query_tag("knowledge.crawl.add")
    if kind != "gdrive":
        raise BadConfigError("a crawl source is a gdrive source")
    if input.crawl_options is None:
        raise BadConfigError("crawl_options is required for crawl credential mode")
    async with _registering():
        if not input.credential:
            raise unavailable()
        source = KnowledgeSource(
            org=input.org,
            namespace=input.namespace,
            name=name,
            kind=kind,
            source_id=str(uuid.uuid4()),
            config=config,
            items=items,
            # A rolling kind that takes no kind options, so never mined: no default applies.
            mine_decisions=False,
            access=domain.MIRRORED_ACCESS,
            credential_mode="crawl",
            crawl_options=_options(input.crawl_options.model_dump()),
            discover_org_wide=bool(input.discover_org_wide),
            created_by=acting_subject(input.org),
            tier=tier,
            tier_override=tier_override,
        )
        if not input.dry_run:
            # A shape an older build cannot list waits for the fleet, before the proof.
            await source_gates.require_fleet(source_gates.gate_of(kind, items, {}, config))
        source = _renew(source, input.credential)
        with source_draw.live_scope(source):  # the budget its turns draw on
            source, draft = await _approve(source, input.credential, expected=None)
        if not input.dry_run:
            await _commit(source, draft)
            catalog_admin.start_index(source)
        return KnowledgeSourceAddOutput(
            name=name,
            kind=kind,
            namespace=source.namespace,
            items=source.items,
            include=ops._answered_include(source),
            probe=KnowledgeSourceProbe(),
            dry_run=input.dry_run,
            crawl_proof=_proof(source, draft),
            access_rule=ops._access_rule(source, items_shown=True),
        )


async def check(source: KnowledgeSource) -> KnowledgeSourceCheckOutput:
    set_query_tag("knowledge.crawl.check")
    async with private():
        permit = await require_operator(source)
        deadline = time.monotonic() + settings.knowledge_source_probe_timeout_s
        async with asyncio.timeout_at(deadline):
            authority = await crawl_authority.resolve(
                source,
                deadline=deadline,
                bounds=crawl_authority.configured_bounds(),
                presenter=permit,
            )
            await authority.prepare()
            await permit.validate(source.org)
        return KnowledgeSourceCheckOutput(
            name=source.name,
            summary=await ops.standing_summary(
                source, "the delegated read-only authority was accepted"
            ),
            checked_at=ops._now_iso(),
        )


async def rotate(source: KnowledgeSource, credential: str) -> KnowledgeSourceRotateOutput:
    set_query_tag("knowledge.crawl.rotate")
    async with _registering():
        # `_approve`'s draft proves the operator with a fresh permit.
        changed, draft = await _approve(_renew(source, credential), credential, expected=source)
        await _commit(changed, draft)
        return KnowledgeSourceRotateOutput(
            name=source.name, rotated_at=ops._now_iso(), crawl_proof=_proof(changed, draft)
        )


async def update(
    source: KnowledgeSource, input: KnowledgeSourceUpdateInput
) -> KnowledgeSourceUpdateOutput:
    set_query_tag("knowledge.crawl.update")
    async with _registering():
        # The operator is proven before the items are compared, so a refusal of the change
        # says nothing about which items a source reads to a caller who may not see them.
        await _draft(source, source)
        await crawl_authority.validate_indexed(source)
        if (
            input.mine_decisions is not None
            and input.crawl_options is None
            and not ops._names_items(input)
        ):
            # A crawl source copies a rolling kind and is never mined, so the switch alone
            # is no change, and an update registers the source again: its approval and
            # sync state would go.
            raise BadConfigError("name an item, a link, include or crawl_options to change")
        added = ops._items_of("gdrive", input.add_items, input.add_links, "add_", held=source)
        removed = ops._as_held(
            source, ops._items_of("gdrive", input.remove_items, input.remove_links, "remove_")
        )
        change = ops._updated(source, added, removed, ops._include(input.include, "gdrive"))
        await source_gates.require_fleet(
            source_gates.gate_of("gdrive", change.source.items, {}, change.source.config)
        )
        candidate = dataclasses.replace(
            change.source,
            crawl_options=(
                _options(input.crawl_options.model_dump())
                if input.crawl_options is not None
                else source.crawl_options
            ),
        )
        credential = crawl_authority.open_credential(source)
        changed, draft = await _approve(_renew(candidate, credential), credential, expected=source)
        await _commit(changed, draft)
        return KnowledgeSourceUpdateOutput(
            name=source.name,
            items=changed.items,
            include=ops._answered_include(changed),
            added=change.added,
            removed=change.removed,
            crawl_proof=_proof(changed, draft),
        )


def audit_hash(kind: str, address: str) -> str:
    """A crawl subject in an audit row: keyed, so the row names no address."""
    key = hmac.digest(settings.jwt_secret.encode(), b"crawl-audit-subjects", "sha256")
    return hmac.digest(key, (kind + ":" + address).encode(), "sha256").hex()


def _proof(source: KnowledgeSource, draft: _Draft) -> KnowledgeSourceCrawlProof:
    options = Options.parse(source.crawl_options)
    return KnowledgeSourceCrawlProof(
        subject_hashes=[audit_hash(s.kind, s.email) for s in options.subjects],
        read_scopes=[scope.value for scope in gdrive.ReadScope],
        write_denials=[scope.value for scope in gdrive.WriteScope],
        members=draft.members,
    )
