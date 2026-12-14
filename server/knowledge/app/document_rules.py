"""A namespace's rules for its documents' anchors: the repository its documents describe
when nothing in a document names one (`document_repo`), and whether automatic anchors
are on (`document_auto_anchors`); and the review every document write passes (`judge`).

Every parse reads them (`anchor_rules_of`). `namespace.register` resolves the rules a
call names before it stores the namespace (`rules_change`), then sets those that differ
under the namespace's rules lease and records who switched automatic anchors; the anchor
worker's reconcile leg then brings the namespace's documents to the new rules, closing
the marks of anchors the switch turned off in that setter's name.

The acts only a person may take (reading hidden text with `include_hidden`) pass one
test, `require_person`: the acting actor is a person and the call came over HTTP.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from server.code.app.repo_scope import repositories_by_id
from server.code.domain.index.remote import written_ref
from server.code.domain.index.repos import RegistryUnread
from server.core import leases
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import (
    AuthInsufficientError,
    DocumentLockedError,
    OverloadedError,
    ValidationError,
)
from server.knowledge.api.models_anchors import DocumentRulesOut
from server.knowledge.app.code_readers import CodeReaders, readable_repo, repo_display_names
from server.knowledge.domain import document_review, mark_notes
from server.knowledge.domain.sources import json_object
from server.knowledge.domain.text_owner import TextOwner, text_owner
from server.knowledge.store import document_rules
from server.knowledge.store.document_rules import RULES_LEASE, RulesRow
from server.knowledge.store.documents import DocumentRow
from server.memory.app.provenance import acting_actor
from server.memory.domain import review_policy
from server.observability import invocation, metrics

RULES_LEASE_TTL_S = 30  # not a setting: one read and one insert
RULES_LEASE_WAIT_S = 5  # not a setting: another setter of the same namespace

# The acts only a person may take, and the refusal each answers.
PersonAct = Literal["include_hidden", "hidden_visible"]
PersonRefusal = Literal["include_hidden_person_only", "person_only"]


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


def text_owner_of(
    prior: DocumentRow | None, *, uri: str, write_tags: Sequence[str] = ()
) -> TextOwner:
    """Where the text of the document an act changes is owned: its newest row's (a deleted
    one too: a tombstone keeps its tags), else, for a create, the address's with the
    write's tags. A repository is named by its id: only a refusal names it, and resolves
    its display name then."""
    if prior is None:
        return text_owner(
            source_uri=uri,
            tags=write_tags,
            metadata={},
            actor="",
            fmt="",
            ingestion_id="",
            source_link="",
            repo_names={},
        )
    return text_owner(
        source_uri=prior.source_uri,
        tags=prior.tags,
        metadata=json_object(prior.metadata),
        actor=prior.actor,
        fmt=prior.format,
        ingestion_id=prior.ingestion_id,
        source_link="",
        repo_names={},
    )


def refusal(
    route_name: str,
    *,
    org: str,
    uri: str,
    actor: str,
    prior: DocumentRow | None,
    write_tags: Sequence[str] = (),
) -> DocumentLockedError | None:
    """The refusal `judge` raises for this act, unraised; None when it publishes."""
    owner = text_owner_of(prior, uri=uri, write_tags=write_tags)
    verdict = document_review.decide(route_name, actor=actor, owner_kind=owner.kind)
    if verdict.decision != "mirrored":
        return None
    return DocumentLockedError(
        mark_notes.refusal_text(
            "mirrored_from_repository",
            uri=uri,
            repo_path=owner.repo_path,
            repo=repo_display_names(org).get(owner.repo, owner.repo),
        ),
        reason="mirrored_from_repository",
        repo=owner.repo,
        repo_path=owner.repo_path,
    )


def judge(
    route_name: str,
    *,
    org: str,
    uri: str,
    actor: str,
    prior: DocumentRow | None,
    write_tags: Sequence[str] = (),
) -> None:
    """Raise the review's refusal of `actor`'s act through `route_name` on the document at
    `uri`, whose newest row is `prior` (None for a create, which `write_tags` describe):
    DocumentLockedError (423 `mirrored_from_repository`) for new text on a repository's
    document by anyone but its mirror; return when the act publishes. Every write route
    judges twice: before it embeds, from the row it read then, and inside the source's
    claim, from the head read there."""
    refused = refusal(route_name, org=org, uri=uri, actor=actor, prior=prior, write_tags=write_tags)
    if refused is not None:
        raise refused


def review_actor() -> str:
    """The actor every person or agent test reads: who acts for the call
    (`provenance.acting_actor`), the single user's person or agent included."""
    return acting_actor()


def require_person(act: PersonAct, *, reason: PersonRefusal) -> None:
    """403 AUTH_INSUFFICIENT with `reason` unless a person takes `act` over HTTP: an agent
    actor (`review_policy.is_person` false) and any call not served over HTTP (MCP, or an
    internal call that bound no transport) are refused, whatever the token. Runs before
    any read the act makes; counted in `loom.knowledge.person_only_refusals`."""
    if not review_policy.is_person(review_actor()):
        why = "agent"
    elif invocation.call_transport() != "http":
        why = "mcp"
    else:
        return
    metrics.record_person_only_refusal(act=act, why=why)
    raise AuthInsufficientError(mark_notes.refusal_text(reason, act=act), reason=reason)
