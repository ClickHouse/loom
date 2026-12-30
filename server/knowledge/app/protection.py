"""A document's protection (`knowledge.update_metadata`'s `protected`): who may set and
remove it, and the columns it writes.

Only a person over HTTP sets or removes it (`document_rules.require_person`). It is
turned on only where it holds: on a server that requires sign-in, or that answers its
single user, and once every live replica enforces it. It is removed by the person who
set it, under any spelling the directory ties to them, or by an admin of the namespace.
A labelled document stored in its namespace's derived shadow is administered in that
namespace, the one a grant names, and its removal is accepted only from a caller its label
scope serves the document to. A repository's document is read-only in Loom already:
protecting it is refused, and the repository is where it is protected.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Any

from server.auth import aliases, authz, fail_closed
from server.auth.single_user import single_user_person
from server.core import label_scope, naming
from server.core.errors import (
    AuthInsufficientError,
    BackendUnavailableError,
    PreconditionFailedError,
)
from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
from server.knowledge.app import document_rules
from server.knowledge.domain import mark_notes
from server.knowledge.domain.document_review import PROTECTION_MIGRATION
from server.knowledge.store.documents import DocumentRow
from server.memory.domain import trust
from server.operations.base import Role

UNPROTECTED: Mapping[str, Any] = MappingProxyType(
    {"protected_by": "", "protected_at": None, "protected_channel": ""}
)


def columns_of(doc: DocumentRow) -> dict[str, Any]:
    """`doc`'s protection columns."""
    return {c: getattr(doc, c) for c in UNPROTECTED}


def kept(doc: DocumentRow, there: DocumentRow | None) -> dict[str, Any]:
    """The protection of `there`, the newest row at the address `doc` is written to,
    when `doc` has none: a protection stays at its address, a deleted document's too,
    until its setter or an admin removes it."""
    if doc.protected_by or there is None or not there.protected_by:
        return {}
    return columns_of(there)


async def protection_fields(
    input: KnowledgeUpdateMetadataInput,
    doc: DocumentRow,
    *,
    actor: str,
    channel: str,
    at: datetime,
    missing: Exception,
) -> Mapping[str, Any]:
    """The protection columns the edit writes over `doc`; {} when it sends no
    `protected` or `doc` is already as sent. Refused, in this order: 403 `person_only`
    for an agent or a call not over HTTP; 409 `mirrored_from_repository` for protecting a
    repository's document; 422 `signed_out` or 503 `rollout_incomplete` where protection
    would not hold yet; `missing`, the call's answer for no document, for a removal of a
    labelled document the caller's label scope leaves out; 403 `protection_owner` for a
    removal by neither its setter nor an admin of the namespace, or 503
    `BACKEND_UNAVAILABLE` when a check cannot be read and none allows it."""
    if input.protected is None:
        return {}
    document_rules.require_person("protection", actor=actor)
    if input.protected == bool(doc.protected_by):
        return {}
    if not input.protected:
        await _require_remover(doc, actor, missing)
        return UNPROTECTED
    owner = document_rules.text_owner_of(doc, uri=doc.source_uri)
    if owner.kind == "repository":
        raise PreconditionFailedError(
            mark_notes.refusal_text(
                "protect_repository_document", uri=doc.source_uri, repo_path=owner.repo_path
            ),
            reason="mirrored_from_repository",
            repo=owner.repo,
            repo_path=owner.repo_path,
        )
    await document_rules.require_review_ready(migration=PROTECTION_MIGRATION)
    return {"protected_by": actor, "protected_at": at, "protected_channel": channel}


async def _require_remover(doc: DocumentRow, actor: str, missing: Exception) -> None:
    """`missing` when `doc` is labelled and the caller's label scope of its target leaves
    it out (`label_scope.hides`), so no answer tells a document it may not read from none;
    then 403 `protection_owner` unless `actor` set the protection on `doc` or administers
    its target, the namespace a grant names and a reply shows (the gate refuses every
    caller a derived shadow); 503 when a check cannot be read and none allows it."""
    namespace = naming.target_of(doc.namespace)
    if label_scope.is_labelled(doc) and await label_scope.hides(doc.org, namespace, doc):
        raise missing
    setter, setter_unread = trust.subject_of(doc.protected_by), False
    if setter:
        fail_closed.reset()
        if trust.subject_of(actor) in await aliases.subject_aliases(doc.org, setter):
            return
        setter_unread = fail_closed.unreadable()  # the setter's other spellings
    if single_user_person():
        return
    admin = await authz.row_reach(doc.org, namespace, Role.ADMIN)
    if admin:
        return
    if admin is None or setter_unread:  # unread: the outage's answer, not the person's
        what = f"administer {namespace}" if admin is None else "set this protection"
        raise BackendUnavailableError(f"whether you {what} could not be verified; retry shortly")
    person = mark_notes.actor_label(doc.protected_by)  # '' for a protector erased since
    admins = f"admins of {namespace}"
    raise AuthInsufficientError(
        mark_notes.refusal_text(
            "protection_owner" if person else "protection_owner_no_actor",
            person=person,
            ns=namespace,
        ),
        reason="protection_owner",
        can_remove=[doc.protected_by, admins] if person else [admins],
    )
