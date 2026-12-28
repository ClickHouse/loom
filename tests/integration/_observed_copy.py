"""An observed source's copy, installed as its listing pass leaves it: an active observed
source of the collection, the collection's live mirror, the presenter set of the people
whose listings hold the item, and the copy's row and chunk in the mirror under that set.
`present` writes a person's presenter row on the source, presenting with a complete
listing a minute old unless the caller changes it. The caller holds a connected
`get_client()`."""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

KIND = "notion"
NAME = "team-wiki"
TITLE = "Board minutes"


@dataclass(frozen=True)
class ObservedCopy:
    """The copy: `public_uri` is the address a reader of `namespace` names; it is stored
    in `mirror` under the source's suffix."""

    org: str
    namespace: str
    mirror: str
    source_id: str
    public_uri: str


async def install(org: str, namespace: str, text: str, presenters: Sequence[str]) -> ObservedCopy:
    """The observed source `NAME` of `namespace` with one copy of `text`, named by the
    presenter set of `presenters`."""
    from server.core.naming import new_mirror_name
    from server.knowledge.domain import observed
    from server.knowledge.domain import sources as domain
    from server.knowledge.domain.access_list import AccessList, to_json
    from server.knowledge.store import mirrors
    from server.knowledge.store import presenters as presenter_store
    from server.knowledge.store import sources as source_store
    from tests.integration import _mirrored_copy

    tag = uuid.uuid4().hex[:8]
    copy = ObservedCopy(
        org,
        namespace,
        new_mirror_name(),
        str(uuid.uuid4()),
        f"https://www.example.com/page-{tag}",
    )
    await mirrors.add_mirror(org, namespace, copy.mirror)
    await source_store.insert_source(
        domain.KnowledgeSource(
            org=org,
            namespace=namespace,
            name=NAME,
            kind=KIND,
            source_id=copy.source_id,
            access=domain.OBSERVED_ACCESS,
            active=True,
        )
    )
    set_id = observed.presenter_set_id(presenters)
    await presenter_store.write_sets(
        org, copy.mirror, {set_id: list(presenters)}, at=datetime.now(UTC)
    )
    await _mirrored_copy.document(
        org,
        copy.mirror,
        domain.mirror_uri(copy.public_uri, copy.source_id),
        text,
        title=TITLE,
        access_json=to_json(AccessList(presenters=set_id)),
        tags=(domain.source_id_tag(copy.source_id),),
        actor=domain.SYNC_WORKER_ACTOR,
        metadata={"source_kind": KIND, "source_name": NAME, "ingested_from": tag},
    )
    return copy


async def present(copy: ObservedCopy, person: str, **change: Any) -> None:
    """`person`'s presenter row on the copy's source, presenting with a listing that
    completed a minute ago unless `change` says otherwise, a version above any written
    before."""
    from server.knowledge.domain import observed
    from server.knowledge.store import presenters as presenter_store

    now = datetime.now(UTC)
    row = presenter_store.presenter_row(
        copy.org,
        copy.namespace,
        copy.source_id,
        person,
        connection_id=f"conn-{uuid.uuid4().hex[:8]}",
        consented_at=now - timedelta(days=1),
        notice_version=observed.NOTICE_VERSION,
        version=time_version(now),
    )
    complete = {
        "first_listing_state": observed.FirstListingState.COMPLETE,
        "complete_pass": "pass-1",
        "last_complete_listing_at": now - timedelta(minutes=1),
    }
    await presenter_store.write([dataclasses.replace(row, **{**complete, **change})])


def time_version(at: datetime) -> int:
    """A row version that grows with the clock, so a later write replaces an earlier one."""
    return int(at.timestamp() * 1_000_000)
