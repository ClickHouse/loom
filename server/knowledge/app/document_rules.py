"""A namespace's rules for its documents' anchors: the repository its documents describe
when nothing in a document names one (`document_repo`), and whether automatic anchors
are on (`document_auto_anchors`).

Every parse reads them (`anchor_rules_of`). `namespace.register` resolves the rules a
call names before it stores the namespace (`rules_change`), then sets those that differ
under the namespace's rules lease and records who switched automatic anchors; the anchor
worker's reconcile leg then brings the namespace's documents to the new rules, closing
the marks of anchors the switch turned off in that setter's name.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.code.app.repo_scope import repositories_by_id
from server.code.domain.index.remote import written_ref
from server.code.domain.index.repos import RegistryUnread
from server.core import leases
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import OverloadedError, ValidationError
from server.knowledge.api.models_anchors import DocumentRulesOut
from server.knowledge.app.code_readers import CodeReaders, readable_repo
from server.knowledge.store import document_rules
from server.knowledge.store.document_rules import RULES_LEASE, RulesRow

RULES_LEASE_TTL_S = 30  # not a setting: one read and one insert
RULES_LEASE_WAIT_S = 5  # not a setting: another setter of the same namespace


@dataclass(frozen=True)
class NamespaceAnchorRules:
    """What a namespace's rules decide about its documents' anchors."""

    document_repo: str = ""  # a repository id; '' none
    auto_anchors: bool = True
    set_by: str = ""  # who last switched `auto_anchors`
    set_at: datetime | None = None
    channel: str = ""
    document_repo_ref: str = ""  # `document_repo` as the administrator wrote it

    @classmethod
    def of(cls, row: RulesRow | None) -> NamespaceAnchorRules:
        if row is None:
            return cls()
        return cls(
            document_repo=row["document_repo"],
            auto_anchors=bool(row["document_auto_anchors"]),
            set_by=row["auto_anchors_set_by"],
            set_at=row["auto_anchors_set_at"],
            channel=row["auto_anchors_channel"],
            document_repo_ref=row["document_repo_ref"],
        )


async def anchor_rules_of(org: str, namespace: str) -> NamespaceAnchorRules:
    """The namespace's rules; a namespace without a row has no default repository and
    automatic anchors on."""
    return NamespaceAnchorRules.of((await document_rules.read(org, [namespace])).get(namespace))


@dataclass(frozen=True)
class RulesChange:
    """The rules a call sets, its repository resolved; None keeps the stored value."""

    repo: Mapping[str, str] | None  # the `document_repo` columns; '' values clear it
    auto_anchors: bool | None


async def rules_change(
    org: str, *, document_repo: str | None, document_auto_anchors: bool | None
) -> RulesChange | None:
    """The rules a call names ('' clears the repository); None when it names none. A
    repository the caller cannot read is refused as an unknown one is."""
    if document_repo is None and document_auto_anchors is None:
        return None
    repo = await _repo_fields(org, document_repo) if document_repo is not None else None
    return RulesChange(repo, document_auto_anchors)


async def set_anchor_rules(
    org: str, namespace: str, change: RulesChange, *, actor: str, channel: str
) -> DocumentRulesOut:
    """Store the rules `change` sets that differ from the stored ones under the
    namespace's rules lease, as the caller's identity tuple with `actor` (the caller's
    `setter_actor`) as the setter, and have the reconcile leg bring its documents to
    them; a change that differs in nothing writes nothing. OverloadedError `rules_busy`
    while another setter holds the lease."""
    # both import anchoring, which reads these rules
    from server.knowledge.app import anchor_reconcile
    from server.knowledge.app.writes import authorship_of

    lease = RULES_LEASE.format(org=org, namespace=namespace)
    async with leases.holding(lease, ttl_s=RULES_LEASE_TTL_S, wait_s=RULES_LEASE_WAIT_S) as held:
        if not held:
            raise OverloadedError(
                "another change of this namespace's document rules is being stored; retry",
                retry_after_s=2,
                reason="rules_busy",
            )
        with sequential_reads():
            existing = (await document_rules.read(org, [namespace])).get(namespace)
        now = naive_utc_now_ms()
        stored = document_rules.rules_row(org, namespace, existing, updated_at=now)
        fields = _differing(stored, change)
        if not fields:
            return await served(existing, namespace)
        if "document_auto_anchors" in fields:
            fields |= {
                "auto_anchors_set_by": actor,
                "auto_anchors_set_at": now,
                "auto_anchors_channel": channel,
            }
        author = authorship_of(agent="", session_id="", source_class=None)
        identity = {k: author[k] for k in ("agent", "user_id", "session_id")}
        row = document_rules.rules_row(
            org, namespace, existing, **fields, **identity, updated_by=actor, updated_at=now
        )
        await document_rules.write(row)
    await anchor_reconcile.focus(org, namespace=namespace)
    return await served(row, namespace)


def _differing(stored: RulesRow, change: RulesChange) -> dict[str, Any]:
    """The columns `change` sets to another value than `stored` holds."""
    wanted: dict[str, Any] = dict(change.repo or {})
    if change.auto_anchors is not None:
        wanted["document_auto_anchors"] = int(change.auto_anchors)
    return {k: v for k, v in wanted.items() if stored[k] != v}  # type: ignore[literal-required]


async def _repo_fields(org: str, ref: str) -> dict[str, str]:
    """The stored form of a `document_repo` value: its id and the reference as written."""
    if not ref.strip():
        return {"document_repo": "", "document_repo_ref": ""}
    repo = await readable_repo(org, ref)
    if repo is None:
        raise ValidationError(
            f"document_repo: {written_ref(ref)} is unknown to this server, or you cannot read it",
            reason="repository_unknown",
            field="document_repo",
        )
    return {"document_repo": repo.repo_id, "document_repo_ref": written_ref(ref)}


async def served_of(org: str, namespace: str) -> DocumentRulesOut:
    """The namespace's rules as the caller is served them."""
    return await served((await document_rules.read(org, [namespace])).get(namespace), namespace)


async def served(row: RulesRow | None, namespace: str) -> DocumentRulesOut:
    """The rules as the caller is served them: the repository's name only to a caller
    who reads it."""
    if row is None:
        return DocumentRulesOut(namespace=namespace)
    return DocumentRulesOut(
        namespace=namespace,
        document_repo=row["document_repo"],
        document_repo_name=await _readable_name(row["org"], row["document_repo"]),
        document_repo_ref=row["document_repo_ref"],
        document_auto_anchors=bool(row["document_auto_anchors"]),
        auto_anchors_set_by=row["auto_anchors_set_by"],
        auto_anchors_set_at=row["auto_anchors_set_at"],
        updated_by=row["updated_by"],
        updated_at=row["updated_at"],
    )


async def _readable_name(org: str, repo_id: str) -> str:
    """The repository's owner/name when the caller reads it; '' otherwise, and while the
    registry is unread."""
    try:
        repo = repositories_by_id(org).get(repo_id) if repo_id else None
    except RegistryUnread:
        return ""
    if repo is None or not await CodeReaders(org).reads(repo.code_namespace):
        return ""
    return repo.name
