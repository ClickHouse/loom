"""A repository's audience grants: which audiences read it, and the maintainers' change.

Under an audience, every org audience reads the org-readable repositories; a repository
besides is read under a group its grants name and under each of its members' audiences,
and under every audience once they name `public` while the org's public grants are on
(`server.core.public_grants`): what anyone may read, a group, the whole org and each
person may read too. The grants are stored per repository namespace
(`loom.code_repo_audience`), set on the trunk or on a branch that keeps its own readers; a
branch that takes its trunk's readers reads the trunk's. Each process keeps an org's rows
as a grant-cache value of its own, dropped on every change in the org within the watermark
poll. What a repository is served to is the stored list, narrowed at once by this
process's operator entry where it sets the key, and never `public` on a restricted
repository.

The maintainers change the list through `code.repo.set_access` (`validate_change`,
`preview_hash`, `counts` and `withheld`, `apply`): removals are always theirs; on a
restricted repository only an org admin who holds a direct admin grant on it adds a group;
adding `public` is an org admin's while the org's public grants are on, confirmed by the
hash of a dry run. Every change is audited and journalled. An operator entry that sets
the key owns the value (server/code/app/index/audience_config.py). The user guide:
docs/features/code-index/repositories.md#audience-grants.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from server.auth import authz, namespace_labels
from server.auth.directory import directory
from server.auth.jwt import AuthInfo
from server.code.api.models_repos import AudienceGrantsSource, RepoAudienceCounts
from server.code.domain.audience import (
    AudienceGrantsError,
    Stored,
    parse_audience_grants,
)
from server.code.domain.index import repos
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.code.store.index import code_repo_audience as store
from server.core import grant_cache, public_grants
from server.core.background import bounded_gather
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    PreconditionFailedError,
    ValidationError,
)
from server.core.label_scope import GrantChange
from server.core.listed_names import quoted_name
from server.core.logging_config import log_value
from server.core.principals import PUBLIC, subject_in
from server.identity.api.models_grants import WithheldTarget

log = logging.getLogger(__name__)

# A repository that names no audience, as `code.repos` and `code.repo.set_access` state
# it: no grants, set by no one.
NO_GRANTS: tuple[tuple[str, ...], AudienceGrantsSource] = ((), "")
# not a setting: bounds a dry run's fan-in to two spans of four statements each.
_SPANS_AT_ONCE: Final = 2


async def stored_rows(org: str) -> Mapping[str, Stored]:
    """Every stored row of `org`, by namespace, kept until a change in the org. Raises
    `BackendUnavailableError` when the rows cannot be read: what an audience reads is not
    decided on a guess."""
    try:
        return await grant_cache.org_value(grant_cache.CODE_AUDIENCE, org, store.load_org)
    except BackendUnavailableError:
        raise
    except Exception as e:  # an unread table refuses the read: fail closed
        log.warning("repository audience grants of %s unread: %s", log_value(org), type(e).__name__)
        raise BackendUnavailableError(
            "the repositories' audience grants could not be read; retry"
        ) from e


async def _served(
    org: str, namespace: str, grants: tuple[str, ...], entry: RepoConfig | None
) -> tuple[str, ...]:
    """`grants` as `namespace` is served them: narrowed at once by this process's operator
    `entry` where it sets the key, and without `public` on a restricted repository."""
    if entry is not None and entry.audience_grants is not None:
        grants = tuple(g for g in grants if g in entry.audience_grants)
    if PUBLIC in grants and await directory().is_restricted(org, namespace):
        grants = tuple(g for g in grants if g != PUBLIC)
    return grants


async def served_grants(org: str, namespace: str) -> tuple[tuple[str, ...], AudienceGrantsSource]:
    """The audience grants that apply to the repository namespace `namespace` (its trunk's
    when it takes the trunk's readers), and who set them: `op`, `config` or ''."""
    target = await directory().trunk_of(org, namespace) or namespace
    row = (await stored_rows(org)).get(target)
    if row is None:
        return NO_GRANTS
    entry, _trunk = repos.entry_index().entries.get((org, target), (None, None))
    return await _served(org, target, row.grants, entry), row.source


async def granted_namespaces(org: str, grants: Collection[str]) -> frozenset[str]:
    """The repository namespaces of `org` whose own audience grants name one of `grants`
    (`group:<id>`, `public`): trunks and branches that keep their own readers, never a
    branch that reads its trunk's. The caller adds each one's inheriting branches.
    `public` counts only while the org's public grants are on (`public_grants.serves`):
    a stored grant to it opens nothing while they are off. The switch is read only when a
    stored row names `public`, so an org whose repositories grant none never waits on it."""
    wanted = frozenset(grants)
    if PUBLIC in wanted and await _names_public(org) and not await public_grants.serves(org):
        wanted -= {PUBLIC}
    return await _granted(org, wanted) if wanted else frozenset()


async def _names_public(org: str) -> bool:
    """Whether any stored row of `org` names `public`, whatever the switch says."""
    return any(PUBLIC in row.grants for row in (await stored_rows(org)).values())


async def public_namespaces(org: str) -> frozenset[str]:
    """The repository namespaces of `org` that `granted_namespaces` serves to `public`
    while the org's public grants are on, whether or not they are: what the switch
    withholds while off. Counts them; never decides access."""
    return await _granted(org, frozenset({PUBLIC}))


async def _granted(org: str, wanted: frozenset[str]) -> frozenset[str]:
    """`granted_namespaces` of `wanted` as stored, whatever the public-grant switch says."""
    rows = await stored_rows(org)
    entries = repos.entry_index().entries
    found: set[str] = set()
    for namespace, row in rows.items():
        indexed = entries.get((org, namespace))
        if wanted.isdisjoint(row.grants) or indexed is None:
            continue
        if await directory().trunk_of(org, namespace):
            continue  # it reads its trunk's grants
        entry, _trunk = indexed
        if not wanted.isdisjoint(await _served(org, namespace, row.grants, entry)):
            found.add(namespace)
    return frozenset(found)


@dataclass(frozen=True)
class Change:
    """A checked change of one repository's audience grants: the row it replaces, the
    grants before and after, and those it adds."""

    held: dict[str, Any] | None
    old: tuple[str, ...]
    new: tuple[str, ...]

    @property
    def added(self) -> frozenset[str]:
        return frozenset(self.new) - frozenset(self.old)

    @property
    def widens_to_public(self) -> bool:
        return PUBLIC in self.added

    @property
    def source(self) -> AudienceGrantsSource:
        """Who set the grants the change replaces: `op`, `config`, or '' for none."""
        return store.stored(self.held).source if self.held else ""


def parse(values: Sequence[str]) -> tuple[str, ...]:
    """`audience_grants` as sent, as stored; 422 with the parse's reason."""
    try:
        return parse_audience_grants(values)
    except AudienceGrantsError as e:
        raise ValidationError(str(e), reason=e.reason, field="audience_grants") from None


async def validate_change(
    cfg: RepoConfig,
    sent: Sequence[str],
    classification: str,
    *,
    auth: AuthInfo | None,
    holds_own_admin: Callable[[str], Awaitable[bool]],
) -> Change:
    """The change `sent` makes to `cfg`'s audience grants, `classification` its current
    one, or the refusal: a branch that reads its trunk's grants (422), an entry that owns
    them (409), `public` on a restricted repository (422), an addition on a restricted
    repository by anyone but an org admin who holds a direct admin grant there
    (`holds_own_admin` of their subject, read only for such an addition by an org admin),
    `public` by anyone but an org admin (403), or `public` while the org's public grants
    are off (403 `public_grants_off`). Removals need nothing past the gate.
    Run under the namespace's account claim: the stored row read here is the one the
    write replaces."""
    new = parse(sent)
    trunk = await directory().trunk_of(cfg.org, cfg.namespace)
    if trunk and trunk != cfg.namespace:
        raise ValidationError(
            f"{quoted_name(cfg.namespace)} reads its trunk's audience grants: set them on "
            f"{quoted_name(trunk)}",
            reason="audience_grants_inherited",
        )
    if cfg.audience_grants is not None:
        raise PreconditionFailedError(
            f"the audience grants of {quoted_name(cfg.namespace)} are set in the deployment "
            f"configuration (entry {cfg.label}); change them there",
            reason="audience_grants_entry_owned",
            entry=cfg.label,
        )
    restricted = classification == "restricted"
    if restricted and PUBLIC in new:
        raise ValidationError(
            "a restricted repository is never served to public", reason="public_grant_restricted"
        )
    held = await store.read_one(cfg.org, cfg.namespace)
    change = Change(held, store.stored(held).grants if held else (), new)
    if auth is not None and change.added:
        admin = authz.org_wide_admin(auth, cfg.org)
        if restricted and not (admin and await holds_own_admin(subject_in(auth, cfg.org))):
            raise AuthInsufficientError(
                f"{quoted_name(cfg.namespace)} is restricted: only an org admin who holds a "
                "direct admin grant on it names a group"
            )
        if change.widens_to_public and not admin:
            raise AuthInsufficientError("serving a repository to public needs an org admin")
    if change.widens_to_public:
        await public_grants.require_on(cfg.org)
    return change


async def counts(org: str, namespace: str, branches: Sequence[str]) -> RepoAudienceCounts:
    """What `namespace` and its inheriting `branches` hold: chunks and files of code, and
    rows written for no one user (shared memory rows, active records, current documents).
    `_SPANS_AT_ONCE` spans are read at a time, so a trunk with many inheriting branches
    sends a bounded number of statements at once."""
    from server.knowledge.app.document_reads import shared_document_count
    from server.memory.app.query import shared_memory_count
    from server.memory.app.records import shared_record_count

    spans = [namespace, *branches]
    code = CodeRepo()

    async def one(span: str) -> tuple[int, int, int]:
        tables, memory, records, documents = await asyncio.gather(
            code.table_counts(org, span),
            shared_memory_count(org, span),
            shared_record_count(org, span),
            shared_document_count(org, span),
        )
        rows = memory + records + documents
        return int(tables.get("code_chunks", 0)), int(tables.get("code_files", 0)), rows

    per = await bounded_gather(_SPANS_AT_ONCE, (one(span) for span in spans))
    return RepoAudienceCounts(
        namespaces=spans,
        chunks=sum(c for c, _, _ in per),
        files=sum(f for _, f, _ in per),
        rows=sum(r for _, _, r in per),
    )


async def withheld(org: str, namespace: str, change: Change) -> tuple[list[WithheldTarget], bool]:
    """The rows `change` would withhold from readers who cannot read a namespace they were
    written from, per place the caller reads, and whether the list was cut
    (`namespace_labels.lapse_preview`): only adding or dropping `public` moves a removal,
    one of the repository's or of a place the public then reaches. Nothing for another
    change."""
    public = PUBLIC in change.new
    if public == (PUBLIC in change.old):
        return [], False
    lapse = GrantChange("audience", namespace, audience_public=public)
    listed, cut = await namespace_labels.lapse_preview(org, lapse)
    return [WithheldTarget.of(w) for w in listed], cut


def preview_hash(
    org: str, namespace: str, change: Change, grants: Sequence[tuple[str, str]]
) -> str:
    """The hash that confirms `change`: over the change, the live `grants` on the
    repository and the audience grants it held, never the counts, which ingestion moves."""
    from server.identity.domain import widening

    return widening.decision_hash(
        {
            "op": "code.repo.set_access",
            "org": org,
            "namespace": namespace,
            "audience_grants": list(change.new),
        },
        grants=grants,
        audience_grants=change.old,
    )


def require_confirmed(sent: str, digest: str) -> None:
    """A confirm of a `public` addition: `sent` is the hash of the dry run taken again,
    `digest`, else 409 `preview_changed`."""
    if not hmac.compare_digest(sent, digest):
        raise PreconditionFailedError(
            "the repository's grants or audience grants changed since the dry run: run it "
            "again and confirm the new preview_sha256",
            reason="preview_changed",
        )


async def apply(cfg: RepoConfig, change: Change) -> None:
    """Store `change` as the maintainers' (`op`), keeping the configuration generation the
    replaced row was decided at, so an older configuration never takes the row back; then
    every process drops the org's rows within the watermark poll. A list already stored
    writes nothing."""
    if change.new == change.old:
        return
    generation = store.stored(change.held).generation if change.held else 0
    row = store.new_row(
        cfg.org, cfg.namespace, change.new, source="op", generation=generation, digest=""
    )
    await store.write(row, held=change.held)
    log.info("audience grants of %s set by its maintainers", log_value(cfg.label))
    await grant_cache.changed(cfg.org, kind=grant_cache.CODE_AUDIENCE)


async def drop_public(org: str, namespace: str) -> None:
    """`public` dropped from `namespace`'s stored grants: a restrictive record, written
    only where the row holds it. Run under the namespace's account claim by every access
    change that leaves the repository restricted or opens it. The reader never serves
    `public` on a restricted repository either way; the stored row keeps it from coming
    back with an opening."""
    held = await store.read_one(org, namespace)
    if held is None:
        return
    old = store.stored(held)
    if PUBLIC not in old.grants:
        return
    row = store.new_row(
        org,
        namespace,
        [g for g in old.grants if g != PUBLIC],
        source=old.source,
        generation=old.generation,
        digest=old.digest,
    )
    await store.write(row, held=held)
    await grant_cache.changed(org, kind=grant_cache.CODE_AUDIENCE)


__all__ = [
    "Change",
    "apply",
    "counts",
    "drop_public",
    "granted_namespaces",
    "parse",
    "preview_hash",
    "public_namespaces",
    "require_confirmed",
    "served_grants",
    "stored_rows",
    "validate_change",
    "withheld",
]
