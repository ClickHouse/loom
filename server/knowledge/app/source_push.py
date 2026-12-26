"""Source-bound notification setup and authenticated sync hints."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
import hmac
import json
import logging
import secrets
import time
import uuid
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from server.auth import machines
from server.clients import gdrive, gdrive_push, linear, notion
from server.core import leases, source_context, webhooks
from server.core.ch import get_client, sequential_reads, set_query_tag
from server.core.errors import (
    BadConfigError,
    LoomServerError,
    OverloadedError,
    SourceReplacedError,
    ValidationError,
)
from server.core.lease_writes import fenced
from server.core.logging_config import log_value
from server.core.secrets_at_rest import resealed, seal, under_target, unseal
from server.knowledge.api.models_source_push import (
    PushConfigureInput,
    PushConfirmInput,
    PushSourceInput,
    PushStatusInput,
    PushStatusOutput,
)
from server.knowledge.app import source_draw, source_tiers, sources
from server.knowledge.domain import source_push as domain
from server.knowledge.domain.source_push import DeliveryRefused, PushRegistration
from server.knowledge.domain.sources import (
    KnowledgeSource,
    is_worker_source,
    json_object,
    reads_issues,
)
from server.knowledge.store import source_push as store
from server.knowledge.store import source_requests as request_markers
from server.knowledge.store import sources as source_store
from server.memory.app.provenance import writer_actor
from server.observability import metrics
from server.settings import settings

log = logging.getLogger(__name__)
PUSH_MIGRATION = 109
# How long a delivery to a Standard Webhooks setup waits for its namespace's sources
# lease: half the route's callback deadline (`source_push_routes.CALLBACK_TIMEOUT_S`), so
# a lease that stays busy refuses with OVERLOADED before that deadline cuts the delivery.
HINT_LEASE_WAIT_S = 2.0  # not a setting: bounded by the callback deadline


class HintStoreUnavailable(Exception):
    """The duplicate check of a Standard Webhooks delivery could not run: it requested
    nothing, and the sender sends it again."""


def _require_enabled() -> None:
    if not settings.knowledge_source_push_enabled:
        raise BadConfigError("an operator must enable source push on this deployment")


async def require_ready(*, ch: Any = None) -> None:
    if not await machines.fleet_at(ch or get_client(), PUSH_MIGRATION):
        raise BadConfigError("push setup requires every live build to support its erasure")


def _fingerprint(src: KnowledgeSource) -> str:
    credential = sources.credential_of(src)
    if not credential:
        raise DeliveryRefused("source credential unavailable")
    return domain.fingerprint(credential=credential, items=src.items, config=src.config)


def _secrets(reg: PushRegistration) -> dict[str, Any]:
    raw = unseal(domain.SECRET_PURPOSE, reg.secret_enc)
    if not raw:
        raise DeliveryRefused("push secret unavailable")
    return domain.payload(raw.encode())


def _sealed(data: dict[str, Any]) -> str:
    value = seal(domain.SECRET_PURPOSE, json.dumps(data, sort_keys=True))
    if not value:
        raise BadConfigError("a signing root is required to seal push setup")
    return value


def callback_url(reg: PushRegistration) -> str:
    base = str(settings.public_base_url).strip().rstrip("/")
    try:
        parsed = urlsplit(base)
    except ValueError as exc:
        raise BadConfigError(
            "push setup requires LOOM_PUBLIC_BASE_URL with an HTTPS origin"
        ) from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path
    ):
        raise BadConfigError("push setup requires LOOM_PUBLIC_BASE_URL with an HTTPS origin")
    return (
        f"{base}/hooks/knowledge/{quote(reg.namespace, safe='')}/{reg.source_id}"
        f"/{reg.generation}?{urlencode({'org': reg.org})}"
    )


async def _source(input: PushSourceInput) -> KnowledgeSource:
    src = await sources._source_or_404(input.org, input.namespace, input.name)
    sources._require_native(src)
    sources._require_served(src)
    await sources._require_source_namespace(src.org, src.namespace)
    # The call's ledger row books to the source it set up or read.
    source_context.note(src.source_id)
    return src


async def _fresh(
    reg: PushRegistration, *, current: PushRegistration | None = None
) -> KnowledgeSource:
    """The source the setup `reg` still notifies for; DeliveryRefused once it is not
    current. Called with current strong reads, and under sources_lease by a caller that
    writes. A caller that read the setup in this request and writes nothing passes it
    as `current`, and it is not read again."""
    fresh = await source_store.get_source(reg.org, reg.namespace, reg.name)
    if current is None:
        current = await store.get(reg.org, reg.namespace, reg.source_id)
    if (
        fresh is None
        or current is None
        or current.generation != reg.generation
        or current.status == "retired"
        or fresh.source_id != reg.source_id
        or not domain.serves(reg.provider, fresh.kind)
        # A public callback learns nothing of a source a worker now owns.
        or is_worker_source(fresh)
    ):
        raise DeliveryRefused("push setup no longer current")
    sources._require_served(fresh)
    await sources._require_source_namespace(reg.org, reg.namespace)
    await sources._require_no_erasure(reg.org, reg.namespace)
    if _fingerprint(fresh) != reg.fingerprint:
        raise DeliveryRefused("source setup changed")
    return fresh


async def _put(reg: PushRegistration, *, retiring: bool = False, ch: Any = None) -> None:
    async with fenced(domain.writer_lease_name(reg.org, reg.namespace), ch=ch) as uncertain:
        if not retiring:
            await require_ready(ch=ch)
        uncertain(True)
        await store.put(dataclasses.replace(reg, actor=writer_actor("process:source-push")), ch=ch)
        uncertain(False)


async def retire(src: KnowledgeSource) -> None:
    """Caller holds the source lease; clearing setup cannot enable an old build."""
    current = await store.get(src.org, src.namespace, src.source_id)
    if current and current.status != "retired":
        await _put(dataclasses.replace(current, status="retired", secret_enc=""), retiring=True)


async def reseal_registry(*, dry_run: bool, ch: Any = None) -> tuple[int, list[str]]:
    """Re-read under the lifecycle lease; a scanned row cannot recreate an erased one. A
    setup the page holds under the sealing root needs nothing and takes no lease."""
    after = ("", "", "")
    count = 0
    lost: list[str] = []
    while page := await store.sealed_page(after, ch=ch):
        for observed in page:
            if under_target(domain.SECRET_PURPOSE, observed.secret_enc):
                continue
            async with sources.sources_lease(observed.org, observed.namespace, ch=ch):
                with sequential_reads():
                    await sources._require_no_erasure(observed.org, observed.namespace, ch=ch)
                    current = await store.get(
                        observed.org, observed.namespace, observed.source_id, ch=ch
                    )
                    if current is None or not current.secret_enc:
                        continue
                    fresh = await source_store.get_source(
                        current.org, current.namespace, current.name, ch=ch
                    )
                    if fresh is None or fresh.source_id != current.source_id:
                        if not dry_run:
                            await _put(
                                dataclasses.replace(current, status="retired", secret_enc=""),
                                retiring=True,
                                ch=ch,
                            )
                        continue
                    new = resealed(domain.SECRET_PURPOSE, current.secret_enc)
                    if new is None:
                        if not unseal(domain.SECRET_PURPOSE, current.secret_enc, warn=False):
                            lost.append(f"{current.org}/{current.namespace}/{current.source_id}")
                        continue
                    count += 1
                    if not dry_run:
                        await _put(dataclasses.replace(current, secret_enc=new), ch=ch)
        after = (page[-1].org, page[-1].namespace, page[-1].source_id)
    return count, lost


def check_signing_secret(raw: str) -> str:
    """A Standard Webhooks signing secret as sent, surrounding whitespace dropped: a
    `whsec_` value whose base64 body decodes to SECRET_MIN_BYTES to SECRET_MAX_BYTES.
    ValidationError otherwise, whose message never holds the value."""
    value = raw.strip()
    try:
        key = webhooks.secret_bytes(value) if value.startswith("whsec_") else b""
    except ValueError:  # not base64
        key = b""
    if not domain.SECRET_MIN_BYTES <= len(key) <= domain.SECRET_MAX_BYTES:
        raise ValidationError(
            f"the signing secret must be a whsec_ value of {domain.SECRET_MIN_BYTES} to "
            f"{domain.SECRET_MAX_BYTES} bytes"
        )
    return value


async def handle_configure(input: PushConfigureInput) -> PushStatusOutput:
    src = await _source(input)
    if not input.enabled:
        async with sources.sources_lease(src.org, src.namespace):
            with sequential_reads():
                fresh = await _source(input)
                if fresh.source_id != src.source_id:
                    raise OverloadedError("source changed; retry")
                await retire(fresh)
        return PushStatusOutput(
            provider=src.kind, enabled=bool(settings.knowledge_source_push_enabled)
        )
    _require_enabled()
    await require_ready()
    standard = input.scheme == domain.STANDARD_WEBHOOKS
    if standard:
        if src.kind not in domain.HINT_KINDS:
            raise ValidationError(
                "Standard Webhooks push supports the source kinds "
                + ", ".join(sorted(domain.HINT_KINDS))
            )
        # An older build refuses every delivery to such a setup.
        await machines.require_fleet(get_client(), domain.STANDARD_WEBHOOKS_MIGRATION)
    elif src.kind not in domain.PROVIDER_KINDS:
        raise ValidationError(
            "provider push supports the source kinds " + ", ".join(sorted(domain.PROVIDER_KINDS))
        )
    reg = PushRegistration(
        org=src.org,
        namespace=src.namespace,
        name=src.name,
        source_id=src.source_id,
        provider=domain.STANDARD_WEBHOOKS if standard else src.kind,
        generation=str(uuid.uuid4()),
        fingerprint=_fingerprint(src),
        agent=input.agent,
        user_id=input.user_id,
        session_id=input.session_id,
        actor=writer_actor("process:source-push"),
    )
    callback_url(reg)
    credential = sources.credential_of(src)
    async with asyncio.timeout(settings.knowledge_source_push_provider_timeout_s):
        with source_draw.live_scope(src):
            if reg.provider == "notion":
                reg = dataclasses.replace(reg, provider_id=await notion.workspace_id(credential))
            elif reg.provider == "linear":
                provider_id = await linear.organization_id(credential)
                reg = dataclasses.replace(reg, provider_id=provider_id)
    reg = dataclasses.replace(reg, secret_enc=_sealed({}))
    async with sources.sources_lease(src.org, src.namespace):
        with sequential_reads():
            fresh = await _source(input)
            await sources._require_no_erasure(src.org, src.namespace)
            if fresh.source_id != src.source_id or _fingerprint(fresh) != reg.fingerprint:
                raise OverloadedError("source changed during setup; retry")
            await _put(reg)
    if reg.provider == "gdrive":
        await renew_drive(reg, initial=True)
    return await handle_status(PushStatusInput(org=src.org, namespace=src.namespace, name=src.name))


def _scheme(reg: PushRegistration) -> str:
    """How the deliveries to the setup `reg` are signed, as `push_status` answers it."""
    return domain.STANDARD_WEBHOOKS if reg.provider == domain.STANDARD_WEBHOOKS else "provider"


async def handle_status(input: PushStatusInput) -> PushStatusOutput:
    src = await _source(input)
    with sequential_reads():
        reg = await store.get(src.org, src.namespace, src.source_id)
    if reg is None or reg.status == "retired":
        return PushStatusOutput(
            provider=src.kind, enabled=bool(settings.knowledge_source_push_enabled)
        )
    if _fingerprint(src) != reg.fingerprint:
        return PushStatusOutput(
            status="obsolete",
            provider=src.kind,
            scheme=_scheme(reg),
            enabled=bool(settings.knowledge_source_push_enabled),
        )
    data = _secrets(reg)
    challenge = str(data.get("challenge") or "") if reg.status == "pending" else ""
    channels = data.get("channels") or []
    expiration = min((float(c["expiration"]) for c in channels), default=0)
    status = "expired" if channels and expiration <= time.time() else reg.status
    try:
        address = callback_url(reg)
    except BadConfigError:
        # A paused deployment may have removed its public origin; admins must
        # still be able to inspect and retire existing setup.
        address = ""
    detail = json_object((await sources._read_state(src)).get("detail", ""))
    delivered = detail.get("push_delivered_at")
    scheme = _scheme(reg)
    return PushStatusOutput(
        enabled=bool(settings.knowledge_source_push_enabled),
        status=status,
        provider=reg.provider if scheme == "provider" else src.kind,
        scheme=scheme,
        generation=reg.generation,
        callback_url=address,
        provider_id=reg.provider_id,
        challenge_fingerprint=domain.challenge_fingerprint(challenge) if challenge else "",
        verification_token=challenge if input.reveal_challenge else "",
        channels=len(channels),
        expires_at=expiration,
        last_delivery_at=delivered if isinstance(delivered, str) else "",
        hint_share=domain.hint_share(detail.get("hints")),
    )


async def handle_confirm(input: PushConfirmInput) -> PushStatusOutput:
    _require_enabled()
    src = await _source(input)
    async with sources.sources_lease(src.org, src.namespace):
        with sequential_reads():
            # Reread under the lease: a source a worker took meanwhile refuses as
            # SOURCE_WORKER_OWNED, not as _fresh's DeliveryRefused.
            if (await _source(input)).source_id != src.source_id:
                raise SourceReplacedError(
                    f"source {src.name!r} was removed and added again; configure push for"
                    " the current source"
                )
            reg = await store.get(src.org, src.namespace, src.source_id)
            if (
                reg is None
                or reg.provider not in {"notion", "linear", domain.STANDARD_WEBHOOKS}
                or reg.status != "pending"
                or reg.generation != input.generation
            ):
                raise ValidationError("the pending setup changed")
            await _fresh(reg)
            if reg.provider == domain.STANDARD_WEBHOOKS:
                if input.challenge_fingerprint:
                    raise ValidationError("a Standard Webhooks setup takes no challenge")
                secret = check_signing_secret(input.signing_secret)
                reg = dataclasses.replace(reg, secret_enc=_sealed({"signing_secret": secret}))
            elif reg.provider == "linear":
                if not input.signing_secret.strip() or input.challenge_fingerprint:
                    raise ValidationError("the Linear webhook signing secret is required")
                reg = dataclasses.replace(
                    reg, secret_enc=_sealed({"signing_secret": input.signing_secret})
                )
            else:
                challenge = str(_secrets(reg).get("challenge") or "")
                if (
                    input.signing_secret
                    or not challenge
                    or not hmac.compare_digest(
                        domain.challenge_fingerprint(challenge), input.challenge_fingerprint
                    )
                ):
                    raise ValidationError("the pending challenge changed")
            await _put(dataclasses.replace(reg, status="active"))
    return await handle_status(PushStatusInput(org=src.org, namespace=src.namespace, name=src.name))


async def receive(
    org: str, namespace: str, source_id: str, generation: str, raw: bytes, headers: dict[str, str]
) -> None:
    """One provider delivery: DeliveryRefused unless its setup is current and its proof
    holds. The proof of a delivery to an active setup is checked on the setup row alone,
    before the source, its namespace and the open erasures are read: a request without
    one costs that read and is answered by nothing else. A delivery to a Standard Webhooks
    setup is `_receive_hint`'s: it is proven once, on the setup row, and not again under
    the lease, since an active generation's secret never changes; there the setup, the
    source, its namespace and the open erasures are read again (`_fresh`). A proven
    provider delivery about nothing a turn writes, and one whose source's request marker
    already reads pending, are answered before the namespace's sources lease: they write
    nothing, so a burst on one source is not queued behind that lease. Every other
    provider delivery is proven again under the lease, which fences the writes."""
    if not settings.knowledge_source_push_enabled:
        raise DeliveryRefused("push is disabled")
    with sequential_reads():
        reg = await store.get(org, namespace, source_id)
        if reg is None or reg.generation != generation or reg.status not in {"pending", "active"}:
            raise DeliveryRefused("unverifiable delivery")
    if reg.provider == domain.STANDARD_WEBHOOKS:
        await _receive_hint(reg, raw, headers)
        return
    with sequential_reads():
        if reg.status == "active":
            relevant = _relevant(reg, _secrets(reg), raw, headers)
            src = await _fresh(reg, current=reg)
            relevant = relevant or _reads_issue(reg, raw, src)
            # Proven, but about nothing a turn writes, or a request already waits on the
            # request worker: the sync state is not read.
            if not relevant or await request_markers.read(reg.org, reg.namespace, reg.name):
                return
    async with sources.sources_lease(reg.org, reg.namespace):
        with sequential_reads():
            fresh = await _fresh(reg)
            current = await store.get(org, namespace, source_id)
            if current is None:
                raise DeliveryRefused("unverifiable delivery")
            data = _secrets(current)
            if current.provider == "notion" and current.status == "pending":
                body = domain.payload(raw)
                challenge = body.get("verification_token")
                if (
                    not isinstance(challenge, str)
                    or not 16 <= len(challenge) <= 512
                    or set(body) != {"verification_token"}
                ):
                    raise DeliveryRefused("invalid verification challenge")
                existing = data.get("challenge")
                if existing and existing != challenge:
                    raise DeliveryRefused("verification challenge already captured")
                if not existing:
                    await _put(
                        dataclasses.replace(
                            current, secret_enc=_sealed({**data, "challenge": challenge})
                        )
                    )
                return
            if _relevant(current, data, raw, headers) or _reads_issue(current, raw, fresh):
                await request_sync(fresh)


def _reads_issue(reg: PushRegistration, raw: bytes, src: KnowledgeSource) -> bool:
    """Whether a proven delivery is an issue or a comment that the tracker source `src`,
    of team or workspace items, reads: those types are on the deny-list for any other
    source, so this is asked only after `_relevant` and its proof."""
    return reg.provider == "linear" and reads_issues(src) and domain.about_issues(raw)


async def _receive_hint(reg: PushRegistration, raw: bytes, headers: dict[str, str]) -> None:
    """One delivery to a Standard Webhooks setup (`_take_hint`), counted by what came of
    it. A delivery that requested nothing is logged with the org, namespace, source ID and
    what stopped it, never a header or the body: the check that failed, the error code
    of a refusal after the proof, `cancelled`, or the type of any other error.
    One answered 503 or 500, which the sender retries, counts as `unavailable`, as does
    one cancelled before it finished, and every other as `refused`."""
    set_query_tag("knowledge.source.push.hint")
    try:
        result = await _take_hint(reg, raw, headers)
    except DeliveryRefused as refused:
        _not_taken(reg, "refused", str(refused))
        raise
    except HintStoreUnavailable as unavailable:
        _not_taken(reg, "unavailable", str(unavailable))
        raise
    except LoomServerError as refused:
        # An open erasure, a source no longer served or placed, or a sources lease that
        # stayed busy or unanswered.
        _not_taken(reg, "unavailable" if refused.status_code == 503 else "refused", refused.code)
        raise
    except asyncio.CancelledError:
        # The route's callback deadline, which answers 503, or a stopping server.
        _not_taken(reg, "unavailable", "cancelled")
        raise
    except Exception as e:  # re-raised: a delivery that failed is counted too
        _not_taken(reg, "unavailable", type(e).__name__)
        raise
    metrics.record_source_hint_event(result)


def _not_taken(reg: PushRegistration, result: str, reason: str) -> None:
    log.info(
        "source push hint %s for %s/%s/%s: %s",
        result,
        log_value(reg.org),
        log_value(reg.namespace),
        reg.source_id,
        reason,
    )
    metrics.record_source_hint_event(result)


async def _take_hint(reg: PushRegistration, raw: bytes, headers: dict[str, str]) -> str:
    """One delivery to a Standard Webhooks setup, and what came of it: `duplicate`,
    `joined` or `verified`. Its proof is checked on the setup row alone, before any other
    read (`_proven`), and its `webhook-id` is then claimed for HINT_DEDUPE_TTL_S, so a
    replay within the timestamp tolerance requests nothing; a claim that cannot be taken
    refuses with HintStoreUnavailable. A plain hint that finds its source's marker pending
    joins the request that waits; a lifecycle hint, and a plain one that finds no marker,
    takes the sources lease for at most HINT_LEASE_WAIT_S and requests a turn
    (`request_sync`), a full one for a lifecycle event, or joins a request it finds there
    that answers it. A delivery that fails after its claim releases it, so the sender's
    retry is not taken for a replay."""
    event = _proven(reg, raw, headers)
    lifecycle = domain.lifecycle_event(raw)
    with sequential_reads():
        await _fresh(reg, current=reg)
    claim = await _claim_once(reg, event.msg_id)
    if claim is None:
        return "duplicate"
    try:
        with sequential_reads():
            joined = not lifecycle and await request_markers.read(reg.org, reg.namespace, reg.name)
        if not joined:
            async with sources.sources_lease(reg.org, reg.namespace, wait_s=HINT_LEASE_WAIT_S):
                with sequential_reads():
                    joined = not await request_sync(await _fresh(reg), full=lifecycle)
    except BaseException:
        await leases.release_shielded(claim)
        raise
    return "joined" if joined else "verified"


def _proven(reg: PushRegistration, raw: bytes, headers: dict[str, str]) -> webhooks.VerifiedEvent:
    """The proof of a delivery to the Standard Webhooks setup `reg`, checked on its row
    alone (`webhooks.verify`); DeliveryRefused with 401 and the name of the check that
    failed otherwise. A pending setup holds no secret yet and proves nothing."""
    if reg.status != "active":
        raise DeliveryRefused("pending setup", status=401)
    try:
        secret = webhooks.secret_bytes(str(_secrets(reg).get("signing_secret") or ""))
        return webhooks.verify(secret, headers, raw, now=time.time())
    except webhooks.WebhookRefused as refused:
        raise DeliveryRefused(str(refused), status=401) from None
    except ValueError:  # the stored secret no longer opens or decodes
        raise DeliveryRefused("secret unavailable", status=401) from None


async def _claim_once(reg: PushRegistration, msg_id: str) -> leases.Lease | None:
    """The claim on a Standard Webhooks delivery's id for `reg`'s source, held until it
    expires; None while an earlier delivery of the id holds it. HintStoreUnavailable when
    the lease store cannot answer: a claim nobody could confirm is not taken, and the
    delivery requests nothing."""
    key = json.dumps([reg.org, reg.namespace, reg.source_id, msg_id])
    name = "knowledge-hint:" + hashlib.sha256(key.encode()).hexdigest()
    try:
        return await leases.take(name, ttl_s=domain.HINT_DEDUPE_TTL_S, expect_free=True)
    except leases.LeaseUnavailable:
        raise HintStoreUnavailable("the duplicate check could not run") from None


def _relevant(
    reg: PushRegistration, data: dict[str, Any], raw: bytes, headers: dict[str, str]
) -> bool:
    """Whether a delivery to the setup `reg`, whose opened secrets are `data`, requests a
    sync; DeliveryRefused when its proof fails. The type is read only after the proof."""
    if reg.provider == "notion":
        return domain.verify_notion(
            raw,
            headers.get("x-notion-signature", ""),
            str(data.get("challenge") or ""),
            reg.provider_id,
        )
    if reg.provider == "linear":
        return domain.verify_linear(
            raw,
            headers.get("linear-signature", ""),
            str(data.get("signing_secret") or ""),
            reg.provider_id,
            now=time.time(),
        )
    if reg.provider == "gdrive":
        pending = data.get("pending_channels") or []
        if headers.get("x-goog-resource-state") == "sync" and any(
            c["id"] == headers.get("x-goog-channel-id")
            and hmac.compare_digest(
                str(c["token"]).encode(), headers.get("x-goog-channel-token", "").encode()
            )
            for c in pending
        ):
            return False
        return domain.verify_drive(headers, data.get("channels") or [], now=time.time())
    raise DeliveryRefused("unverifiable delivery")


async def request_sync(src: KnowledgeSource, *, delivered: bool = True, full: bool = False) -> bool:
    """Record a proven delivery about `src`'s documents as a sync request and mark it for
    the request worker (`sources.start_soon`, whose refusals apply: a paused source's
    request waits, with no marker, for its first turn after the resume); whether it recorded
    one, False for a delivery that joins a request already recorded. The caller holds
    `sources_lease`. While the source's marker reads pending a request already waits on
    that worker: the sync state, which can be a megabyte, is neither read nor written,
    unless the delivery asks for a `full` turn. A delivery that finds a request no marker
    waits on (a turn is running on it, or it was left to the sync worker's pass) joins it
    with no state write, and the marker it writes renews the request when that turn ends
    (`source_sync._write_state`). A full request makes the change a person's makes
    (`sources.request_over`): it joins only a full request that still waits, and takes a
    stamp of its own over a plain one, or over a full one a running recording walk took:
    the turn that started with either clears only the stamp it read, so the full turn
    still runs.
    A request a delivery writes is named a hint's by its stamp (`HINT_REQUEST`), and its
    turn counts the documents it writes as first seen by a hint; a request that is no
    delivery (`delivered=False`, from `ask_sync`) stamps no delivery time and names
    none."""
    with sequential_reads():
        waiting = await request_markers.read(src.org, src.namespace, src.name)
        if waiting and not full:
            return False
        state = await sources._read_state(src)
    detail = json_object(state.get("detail", ""))
    if full:
        changes = sources.request_over(detail, full=True)
    elif not detail.get("requested_at"):
        changes = {"requested_at": sources._request_stamp(), "full": False}
    else:
        changes = None
    if changes is not None:
        if delivered:
            changes[domain.HINT_REQUEST] = changes["requested_at"]
            changes["push_delivered_at"] = sources._now_iso()
        async with fenced(domain.writer_lease_name(src.org, src.namespace)) as uncertain:
            uncertain(True)
            await sources._update_state(src, state, changes)
            uncertain(False)
        if delivered:
            metrics.record_source_hint_turn()
    if not waiting:
        await sources.start_soon(src, state)
    return changes is not None


async def ask_sync(src: KnowledgeSource) -> None:
    """Request a sync of `src` that no delivery proves, such as a fresh read's of an item
    it found gone, moved or changed: under the namespace's sources lease, while the
    source is still the active native one under the same id. No delivery time is
    stamped."""
    async with sources.sources_lease(src.org, src.namespace):
        with sequential_reads():
            current = await sources.current_native_source(src)
        if current is not None:
            await request_sync(current, delivered=False)


async def _stop_channels(token: str, channels: list[dict[str, Any]]) -> None:
    for channel in channels:
        try:
            async with asyncio.timeout(settings.knowledge_source_push_stop_timeout_s):
                await gdrive_push.stop(token, channel)
        except Exception:  # noqa: BLE001 — expiry and polling recover failed channel cleanup
            log.warning("source push channel cleanup failed")


async def renew_drive(reg: PushRegistration, *, initial: bool = False) -> None:
    _require_enabled()
    async with leases.holding(
        f"knowledge-push:{reg.org}:{reg.source_id}", ttl_s=120, wait_s=0
    ) as held:
        if not held:
            raise OverloadedError("source push renewal already running")
        await _renew_drive(reg, initial=initial)


async def _renew_drive(reg: PushRegistration, *, initial: bool) -> None:
    """Watch the drive's changes again. Its requests draw from the source's budget as the
    `push` principal, waiting for it only within the timeout they run under, so a refusal
    that outlasts it is the client's rate-limit error rather than that timeout. A paused
    source's channels, and those of a source its environment tier holds
    (`source_tiers.held`), are not renewed: they lapse, and the first renewal after its
    resume, or once its tier matches, watches again. A delivery meanwhile records a request
    its first turn serves."""
    created: list[dict[str, Any]] = []
    publication_attempted = False
    token = ""
    limit = settings.knowledge_source_push_provider_timeout_s
    deadline = time.monotonic() + limit
    async with asyncio.timeout(limit):
        async with sources.sources_lease(reg.org, reg.namespace):
            with sequential_reads():
                src = await _fresh(reg)
                current = await store.get(reg.org, reg.namespace, reg.source_id)
                if current is None:
                    raise DeliveryRefused("setup missing")
                data = _secrets(current)
                old = data.get("channels") or []
                if not initial and (src.paused or source_tiers.held(src)):
                    return
                if (
                    not initial
                    and old
                    and min(float(c["expiration"]) for c in old) > time.time() + 86400
                ):
                    return
        with source_draw.sync_scope(src, deadline=deadline, principal="push"):
            credential = gdrive.parse_service_account(sources.credential_of(src))
            token = await gdrive.access_token(credential)
            drives = await gdrive_push.member_drives(token)
            corpora = ["", *sorted(drives)]
            pending = [
                {"id": str(uuid.uuid4()), "token": secrets.token_urlsafe(32), "drive_id": d}
                for d in corpora
            ]
            async with sources.sources_lease(reg.org, reg.namespace):
                with sequential_reads():
                    await _fresh(reg)
                    await _put(
                        dataclasses.replace(
                            current, secret_enc=_sealed({**data, "pending_channels": pending})
                        )
                    )
            try:
                for channel in pending:
                    created.append(
                        await gdrive_push.watch(
                            token,
                            channel_id=channel["id"],
                            channel_token=channel["token"],
                            address=callback_url(reg),
                            drive_id=channel["drive_id"],
                        )
                    )
                async with sources.sources_lease(reg.org, reg.namespace):
                    with sequential_reads():
                        await _fresh(reg)
                        publication_attempted = True
                        await _put(
                            dataclasses.replace(
                                current, status="active", secret_enc=_sealed({"channels": created})
                            )
                        )
            except BaseException:
                # Cancellation can follow a successful provider request; stop every
                # known channel without publishing a response to a retired generation.
                if token and created and not publication_attempted:
                    await _clean_up(src, token, created)
                raise
    await _clean_up(src, token, old)


async def _clean_up(src: KnowledgeSource, token: str, channels: list[dict[str, Any]]) -> None:
    """Stop `channels` within the cleanup timeout, drawing from `src`'s budget within it
    too; expiry and polling recover a channel left running."""
    limit = settings.knowledge_source_push_cleanup_timeout_s
    deadline = time.monotonic() + limit
    with (
        contextlib.suppress(TimeoutError),
        source_draw.sync_scope(src, deadline=deadline, principal="push"),
    ):
        async with asyncio.timeout(limit):
            await _stop_channels(token, channels)


def audit_subject(input: Any, response: Any) -> dict[str, str]:
    return {"org": str(input.org), "namespace": str(input.namespace), "name": str(input.name)}
