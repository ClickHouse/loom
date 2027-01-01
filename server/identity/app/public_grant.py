"""A grant of a collection to `public`: a dry run of what it opens, then a confirm with the
dry run's hash (docs/features/namespaces-and-sharing.md#public-grants).

A collection admin who is also an org admin grants a shared collection that is not
restricted to `public`, as viewer, while the org's public grants are on
(`server.core.public_grants`) and once every live replica reads public grants. The dry
run counts what the grant opens and what stays withheld, over what the caller reads. It
records its hash and what it counted as opened in an audit row of its own that it waits
for, which the confirm reads back: a confirm by another caller, or a day later, finds no
record and is refused. Every build answers that row, and the op's, as stored to every
reader of the collection, so neither holds what the grant opens counted under the
caller's removal entries or inside its read scope, nor what stays withheld, which names
places and counts label sets that the caller's reach decides, and each holds the hash
only keyed with the root secret, since the hash covers those places' removal entries.
The hash covers the collection's grants, its label settings and the removal entries the
grant lapses, never a count: a document synced between the two calls changes nothing, a
new grant or a newly lapsing entry refuses the confirm. A dry run hashes before it
counts, so a change that lands while it counts refuses its confirm. A confirm finds its
caller's record and counts first, then checks the classification and the hash as stored,
in decision reads past this process's caches, and grants under the collection's account
claim, so two confirms never pass the same check and a change committed on any replica
first refuses the grant.
"""

from __future__ import annotations

from collections.abc import Coroutine
from typing import Any, NamedTuple

from pydantic import ValidationError as ModelInvalid

from server.auth import authz, machines, namespace_labels, reach
from server.auth.context import current_auth
from server.auth.grant_claims import account_change
from server.core import grant_cache, label_scope, naming, public_grants
from server.core.background import gather_or_cancel
from server.core.ch import decision_reads, get_client, sequential_reads
from server.core.datetimes import parse_iso_dt
from server.core.errors import AuthInsufficientError, PreconditionFailedError, ValidationError
from server.core.label_scope import Withheld
from server.core.principals import PUBLIC
from server.identity.api.models_grants import (
    FEEDING_SOURCES_MAX,
    FeedingSource,
    GrantsCreateInput,
    GrantsCreateOutput,
    PublicGrantCounts,
    PublicGrantOpened,
    PublicGrantPreview,
    WithheldTarget,
)
from server.identity.app import namespace_classification
from server.identity.app.grants import enforce_principal_target, store_grant
from server.identity.domain import widening
from server.identity.store import grants as grants_repo
from server.identity.store import namespaces as namespaces_repo
from server.identity.store import public_previews
from server.knowledge.app.document_reads import own_document_counts
from server.knowledge.app.sources import source_syncs
from server.memory.app.labels import shadow_rows_withheld
from server.memory.app.provenance import writer_actor
from server.memory.app.query import memory_tally
from server.memory.app.records import record_tally
from server.memory.app.search import pg_validation
from server.observability import audit
from server.operations.base import Role

# Why a confirm without its caller's dry run is refused `preview_required`.
_PREVIEW_NEEDED = (
    "no dry run of yours on this collection with this preview_sha256 in the last 24 hours: "
    "run it again and confirm its preview_sha256"
)


async def handle_public_grant(input: GrantsCreateInput) -> GrantsCreateOutput:
    """`grants.create` of `public`: refused unless the collection may be opened and the
    caller may open it; then a dry run's answer, or with the hash of the caller's own dry
    run the grant, answered with what that dry run counted as opened and the counts taken
    again."""
    org, ns = input.org, input.namespace
    enforce_principal_target(ns, PUBLIC, public_grant=True)
    auth = current_auth()
    if auth is not None:
        # The gate admits an org admin on every shared collection, as it administers
        # access (`Operation.administers_access`), but the dry run counts what the
        # collection holds: the caller's admin role there is asked of the gate without
        # that flag, and a caller without one is answered as for a missing collection.
        try:
            await authz.check_authorized(auth, Role.ADMIN, org, ns)
        except PermissionError as e:
            raise AuthInsufficientError(str(e)) from e
    if await namespace_classification.is_restricted(org, ns):
        raise _restricted()
    if auth is not None and not authz.org_reach(auth, org):
        raise AuthInsufficientError(
            "granting a collection to public needs its admin who is also an org admin",
            reason="public_grant_admin",
        )
    if input.role != "viewer":
        raise ValidationError("public holds viewer only", reason="public_grant_role")
    if input.field_classes:
        # A class unmasks its fields to every reader the grant opens to.
        raise ValidationError(
            "public reads no field class unmasked: send the grant without field_classes",
            reason="public_grant_field_classes",
        )
    # Asked of an admin who may open the collection, so it tells no one else the switch,
    # and past the checks of the request alone, which cost no read.
    await public_grants.require_on(org)
    # Refused until every replica reads public grants: one opens only its own collection,
    # never the children an older build would serve under it.
    await machines.require_fleet(get_client(), reach.AUDIENCE_MIGRATION)
    actor = writer_actor()
    if input.dry_run or not input.preview_sha256:
        # Hashed before counting: a change that lands while the counts run makes the
        # confirm's hash differ, so the counts never stand under a hash taken after them.
        # One read of the lapsing entries gives the hash its entries and the counts their
        # places.
        entries, lapsed = await namespace_labels.lapse_decision(org, _grant(ns))
        preview_sha256 = await public_grant_hash(org, ns, entries)
        counted = await counts(org, ns, lapsed)
        await record_preview(org, ns, counted, preview_sha256, actor)
        return GrantsCreateOutput(
            org=org,
            namespace=ns,
            subject=PUBLIC,
            role="viewer",
            granted=False,
            preview=PublicGrantPreview(**dict(counted), preview_sha256=preview_sha256),
        )
    # The caller's own record never changes once written, so it is read before anything
    # is counted: a hash of no dry run of the caller's costs no count.
    previewed = await find_preview(org, ns, input.preview_sha256, actor)
    if previewed is None:
        raise PreconditionFailedError(_PREVIEW_NEEDED, reason="preview_required")
    # Counted before the claim: the confirm checks no count, and counting a large
    # collection could outlast the claim's bound.
    counted = await counts(org, ns)
    async with account_change(org, ns):
        if await stored_restricted(org, ns):
            raise _restricted()
        widening.require_preview(
            input.preview_sha256, await stored_hash(org, ns), needs=_PREVIEW_NEEDED
        )
        granted = await store_grant(input.model_copy(update={"subject": PUBLIC}), public_grant=True)
    return GrantsCreateOutput(
        org=org,
        namespace=ns,
        subject=PUBLIC,
        role="viewer",
        granted_at=granted.at,
        expires_at=granted.expires_at,
        previewed=previewed,
        applied=counted,
    )


def _grant(namespace: str) -> label_scope.GrantChange:
    """The grant of `namespace` to `public`, as the label rules read a change."""
    return label_scope.GrantChange("grant", namespace, subject=PUBLIC)


def _restricted() -> ValidationError:
    return ValidationError(
        "a restricted collection is never granted to public", reason="public_grant_restricted"
    )


async def stored_restricted(org: str, namespace: str) -> bool:
    """Whether the collection's directory row says restricted as stored now, read past
    this process's classification snapshot. A change of the row holds the account claim
    the confirm reads this under, so a restriction committed on any replica first refuses
    the grant."""
    with sequential_reads(), decision_reads():
        stored = await namespaces_repo.classifications(org, [namespace])
    return stored.get(namespace) == namespace_classification.RESTRICTED


async def stored_hash(org: str, namespace: str) -> str:
    """`public_grant_hash` of the collection as stored now, which the confirm checks under
    the account claim: its reads decide the grant, so each is a decision read, and the
    label state, grants and collection tree the lapse rule reads come from the store, past
    this process's caches (`grant_cache.stored_reads`), so a change another replica
    committed first refuses the confirm before this one's next watermark poll."""
    with sequential_reads(), decision_reads(), grant_cache.stored_reads():
        return await public_grant_hash(org, namespace)


async def counts(
    org: str, namespace: str, lapsed: tuple[list[Withheld], bool] | None = None
) -> PublicGrantCounts:
    """What a grant of `namespace` to `public` opens and leaves withheld, counted over what
    the request reads; `lapsed`, the places its lapse preview lists, is read with the rest
    when not given."""

    async def lapse() -> tuple[list[Withheld], bool]:
        if lapsed is not None:
            return lapsed
        return await namespace_labels.lapse_preview(org, _grant(namespace))

    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        lapse(),
        feeding_sources(org, namespace),
        _published_counts(org, namespace),
    )
    places: tuple[list[Withheld], bool]
    listed: tuple[list[FeedingSource], bool]
    published: _Published
    places, listed, published = await gather_or_cancel(*reads)
    (withheld, cut), (sources, sources_cut) = places, listed
    return PublicGrantCounts(
        items_without_removals=published.items_without_removals,
        items_readable=published.items_readable,
        rows_readable=published.rows_readable,
        feeding_sources=sources,
        feeding_sources_truncated=sources_cut,
        lapsed_withheld=[WithheldTarget.of(w) for w in withheld],
        lapsed_withheld_truncated=cut,
        shadow_rows_withheld=published.shadow_rows_withheld,
    )


class _Published(NamedTuple):
    """The ClickHouse counts of `PublicGrantCounts`, by their wire names: only
    `items_without_removals` is the same for every reader and kept in the audit rows."""

    items_readable: int
    items_without_removals: int
    rows_readable: int
    shadow_rows_withheld: int


async def _published_counts(org: str, namespace: str) -> _Published:
    """The collection's own readable documents, those of them that carry no removal entry,
    its own readable rows and its shadow rows withheld from the public: ClickHouse counts,
    taken once it holds every revision committed in the collection and its shadow that the
    caller's label scope admits, the rows the counts read."""
    scope = await pg_validation.caller_scope(org, [namespace])
    names = [namespace, naming.shadow_of(namespace)]
    async with pg_validation.published_reads(org, names, scope=scope):
        # The label scope the counts share, built before they are gathered: their tasks
        # share the request's memo once it holds one.
        await label_scope.scope(org, [namespace])
        # `gather_or_cancel` takes awaitables of one type: the results are typed here.
        tallies: tuple[Coroutine[Any, Any, Any], ...] = (
            memory_tally(org, namespace, stored_only=True),
            record_tally(org, namespace),
            own_document_counts(org, namespace),
            shadow_rows_withheld(org, namespace),
        )
        memories: tuple[int, object]
        records: tuple[int, object]
        documents: tuple[int, int]
        shadow: int
        memories, records, documents, shadow = await gather_or_cancel(*tallies)
    return _Published(
        items_readable=documents[0],
        items_without_removals=documents[1],
        rows_readable=memories[0] + records[0],
        shadow_rows_withheld=shadow,
    )


async def public_grant_hash(
    org: str, namespace: str, removals: list[tuple[str, str]] | None = None
) -> str:
    """The hash a confirm of a grant of `namespace` to `public` checks: over the
    collection's live grants, its label settings and the removal entries the grant
    lapses (`removals`, read first when not given), never a count."""
    if removals is None:
        removals = await namespace_labels.lapse_entries(org, _grant(namespace))
    # Read past this process's copy, so a change of the settings that another replica
    # committed just before the confirm refuses it.
    stored = await namespace_labels.stored_settings(org, namespace)
    grants = await grants_repo.active_on(org, namespace)
    return widening.decision_hash(
        {"org": org, "namespace": namespace, "grant": {"subject": PUBLIC, "role": "viewer"}},
        grants=[(str(g["subject"]), str(g["role"])) for g in grants],
        labels={
            "default_label": list(stored.default_label),
            "working_for": list(stored.working_for),
        },
        removals=removals,
    )


async def feeding_sources(org: str, namespace: str) -> tuple[list[FeedingSource], bool]:
    """The sources that write into the collection, by name, with how each last synced, at
    most `FEEDING_SOURCES_MAX`, and whether the list was cut."""
    syncs = await source_syncs(org, namespace)
    listed = [
        FeedingSource(
            name=name,
            kind=kind,
            sync_status=sync.status,
            last_synced_at=parse_iso_dt(sync.last_synced_at),
        )
        for name, kind, sync in syncs[:FEEDING_SOURCES_MAX]
    ]
    return listed, len(syncs) > FEEDING_SOURCES_MAX


async def record_preview(
    org: str, namespace: str, counted: PublicGrantCounts, preview_sha256: str, actor: str
) -> None:
    """The dry run's record, which its confirm reads back: its hash, keyed
    (`public_previews.keyed`), and what it counted as opened (`PublicGrantOpened`). A
    write that fails fails the dry run, and nothing is granted either way."""
    opened = counted.model_dump(mode="json", include=set(PublicGrantOpened.model_fields))
    await audit.emit_strict(
        public_previews.PREVIEW_EVENT,
        org=org,
        namespace=namespace,
        actor=actor,
        subject={"preview_hmac": public_previews.keyed(preview_sha256), "counts": opened},
    )


async def find_preview(
    org: str, namespace: str, preview_sha256: str, actor: str
) -> PublicGrantOpened | None:
    """What `actor`'s own dry run with this hash within the last day counted as opened;
    None when there is none, or its record does not read as counts."""
    found = await public_previews.recorded(org, namespace, preview_sha256, actor)
    if found is None:
        return None
    try:
        return PublicGrantOpened.model_validate(found.get("counts"))
    except ModelInvalid:
        return None
