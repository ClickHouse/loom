"""The `recording` kind's spec: its meetings' transcripts, located by meeting id, dated by
the meeting's start. Its scope, users, window and audience are `config` keys, never kind
options (`recording_scope`)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.kinds.base import (
    AUTHOR_TAGS,
    FACET_PREFIXES,
    KindLag,
    KindSpec,
    capabilities,
    last_complete,
)
from server.knowledge.domain.recording_scope import RecordingScope
from server.knowledge.domain.source_contract import Terms
from server.knowledge.domain.sources import meeting_id_of


def document_id(source_uri: str, metadata: Mapping[str, Any]) -> Mapping[str, str] | None:
    """`{instance_id, meeting_id}`: the recorded meeting instance's own id (metadata
    `ingested_from`) and, when the transcript states it, the meeting's; None without the
    instance's id."""
    instance = metadata.get("ingested_from")
    if not isinstance(instance, str) or not instance:
        return None
    meeting = meeting_id_of(metadata, "")
    return {"instance_id": instance, **({"meeting_id": meeting} if meeting else {})}


def access(
    host_email: str,
    people: Sequence[Participant],
    rs: RecordingScope,
    checked_at: datetime,
    *,
    known: bool,
) -> AccessList | None:
    """Who reads a meeting's copy: None for a source every reader of its namespace reads;
    for one whose audience is each meeting's attendees, its host, its participants with
    an email when the store answered who attended (`known`), and the source's groups
    (which admit nobody until Loom holds their membership), as read at `checked_at`. A
    person the attribution opt-out covers stays on it: the list says who may read the
    copy, not who is named in it."""
    if rs.audience != "participants":
        return None
    emails = (host_email, *((p.email for p in people if p.email) if known else ()))
    return AccessList(emails=emails, groups=rs.audience_groups, checked_at=checked_at.isoformat())


synced_at = last_complete

SPEC = KindSpec(
    kind="recording",
    item_types=(),
    document_item_types=frozenset({"meeting_transcript"}),
    options=(AUTHOR_TAGS,),
    author_tags_default=frozenset(),
    ceiling=Terms("allowed"),
    # What the reader does. The source contract declares only `document_permissions` for
    # `recording` (`source_contract.NATIVE_WORDS`), which a participants audience needs, so
    # none of these is proven or lifts its mode. That cell stays `-`: a namespace
    # audience's copies are meant for the whole namespace, so none needs an acknowledgement.
    capabilities=capabilities(
        listing="Y",
        list_changes="Y",
        removal_evidence="P",
        complete_enumeration="P",
        identities="P",
        service_auth="Y",
        live_ops="N",
        revisions="Y",
        subscriptions="N",
    ),
    lag=KindLag(freshness_target_s=None, deletion_s=26 * 3600, permissions_s=None),
    facet_prefixes=FACET_PREFIXES,
    kind_tag_prefixes=(),
    document_id=document_id,
    synced_at=synced_at,
    default_date="created",
)

__all__ = ["SPEC", "access", "document_id", "synced_at"]
