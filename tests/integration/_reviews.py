"""In-process steps of the review-kind tests: every fleet mark open, a decision mined from a
source of each origin or recorded by an agent, a person's review of it, a proposed revision
of it, and the queue, worklist and read handlers called as a person of the namespace.

Every call runs on the test's event loop with this process's ClickHouse client connected.
A decision is mined with no model: the extractor's row is written as `decision.record`
writes it under the extractor's identity, and its live edge as the extractor writes it."""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Iterator, Sequence
from datetime import datetime
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.core.hashing import served_content_sha256
from server.memory.domain.lineage import EXTRACTOR_AGENT, Quote
from server.operations.base import Role
from tests.integration import _versions as versions

# How a document of each origin says where it came from (`lineage.origin_of`).
ORIGIN_METADATA: dict[str, dict[str, str]] = {
    "meeting": {"ingested_format": "transcript"},
    "chat": {"source_kind": "slack", "source_item_type": "slack_thread"},
    "email": {"source_item_type": "email_thread"},
    "issue": {"source_item_type": "issue_thread"},
    "document": {},
}
WRITER = "ana@acme.com"
AGENT = "planner"


def open_fleet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every live server reads review records and keeps the lineage, people and versions
    marks."""
    from server.memory.app import decision_review, review_queue, worklist

    async def ready() -> bool:
        return True

    versions.open_gates(monkeypatch)
    for module in (decision_review, review_queue, worklist):
        monkeypatch.setattr(module, "review_fleet_ready", ready)


@contextlib.contextmanager
def person(
    org: str, namespace: str, subject: str = WRITER, role: Role = Role.WRITER
) -> Iterator[None]:
    """Run the block as a person signed in as `subject` with `role` on the namespace."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo

    set_current_auth(
        AuthInfo(
            subject=subject,
            org=org,
            namespaces=(namespace,),
            roles=(role,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(None)


async def mined(
    org: str,
    namespace: str,
    origin: str,
    *,
    said: datetime | None = None,
    owner: str = "",
    decision_maker: str = "",
    uri: str = "",
    alternatives: Sequence[str] = (),
) -> tuple[str, str]:
    """A decision the extractor holds from the item `uri` of `origin` (a new one when ''),
    said at `said` (now when None), naming `owner` and `decision_maker` with no support,
    and the rejected `alternatives`; its key and memory id."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app import decision_lineage
    from server.memory.app.decision import handle_decision_record
    from server.memory.domain.provenance import pipeline_actor
    from server.memory.store import memory_rows_by_identity_keys

    item = uuid.uuid4().hex[:10]
    uri, section = uri or f"{origin}/{item}", "Release"
    outcome = f"Ship the export of {item} on Friday."
    with pipeline_actor(SYNC_WORKER_ACTOR):
        out = await handle_decision_record(
            DecisionRecordInput(
                org=org,
                namespace=namespace,
                agent=EXTRACTOR_AGENT,
                category="release",
                scenario=f"export ship date {item}",
                reasoning="The customer demo is on Monday.",
                outcome=outcome,
                confidence=0.5,
                source_class="derived",
                source_resource_id=f"knowledge:{namespace}/{uri}#{section}",
                valid_at=said,
                owner=owner,
                decision_maker=decision_maker,
                alternatives=list(alternatives),
            )
        )
    key = str(out.memory_key)
    ident = (org, namespace, EXTRACTOR_AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    metadata: dict[str, str] = dict(ORIGIN_METADATA[origin])
    if said is not None:
        metadata["source_modified_at"] = said.isoformat()
    edge = decision_lineage.fresh_edge(
        org,
        row,
        doc_namespace=namespace,
        source_uri=uri,
        section=section,
        doc_revision=1,
        doc_metadata=metadata,
        quotes=[Quote(outcome, None, "", None, None, None, "")],
        check_flags=(),
        widened=True,
    )
    await decision_lineage.record_mined(org, [(row, edge)])
    return key, str(row.memory_id)


async def recorded(
    org: str, namespace: str, *, owner: str = "", said: datetime | None = None
) -> tuple[str, str]:
    """A decision an agent recorded, naming `owner` with no support, so its basis is
    `asserted`; its key and memory id."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record
    from server.memory.store import memory_rows_by_identity_keys

    item = uuid.uuid4().hex[:10]
    out = await handle_decision_record(
        DecisionRecordInput(
            org=org,
            namespace=namespace,
            agent=AGENT,
            category="storage",
            scenario=f"retention for raw transcripts {item}",
            reasoning="Replay needs 30 days.",
            outcome=f"Keep raw transcripts of {item} for 30 days.",
            owner=owner,
            valid_at=said,
        )
    )
    key = str(out.memory_key)
    ident = (org, namespace, AGENT, "-", "-", key)
    row = (await memory_rows_by_identity_keys([ident], sequential=True))[ident]
    return key, str(row.memory_id)


async def head(org: str, namespace: str, memory_id: str) -> Any:
    """The decision's head row, read past every write."""
    from server.memory.store.reads import heads_by_ids

    return (await heads_by_ids(org, namespace, [memory_id]))[memory_id]


async def sha(org: str, namespace: str, memory_id: str) -> str:
    return served_content_sha256((await head(org, namespace, memory_id)).value)


async def review(
    org: str, namespace: str, memory_id: str, action: str, *, subject: str = WRITER, **body: Any
) -> Any:
    """`decision.review` of the decision as `subject`, a writer of the namespace, naming
    the content it holds now when the action takes a hash and none is given."""
    from server.memory.api.models_decision import DecisionReviewInput
    from server.memory.app.decision_review import handle_decision_review
    from server.memory.domain.review_state import HASHED_ACTIONS

    if action in HASHED_ACTIONS and "if_match_sha256" not in body:
        body["if_match_sha256"] = await sha(org, namespace, memory_id)
    with person(org, namespace, subject):
        return await handle_decision_review(
            DecisionReviewInput(
                org=org, namespace=namespace, memory_id=memory_id, action=action, **body
            )
        )


async def propose(
    org: str,
    namespace: str,
    key: str,
    outcome: str,
    *,
    said: datetime,
    stale: bool = False,
    source_class: str = "derived",
    uri: str = "",
    **changes: Any,
) -> str:
    """A pending proposed revision of the extractor's decision `key` changing its outcome
    to `outcome` and its record's other fields as `changes` say, said at `said` by a
    statement of the document at `uri` (a new one when '') that declared `source_class`,
    as the extractor stores a later statement's change to a confirmed decision, its
    alternatives a list where the stored record holds them one per line; proposed over an
    earlier version when `stale`. Its id."""
    from server.memory.domain.decision_statement import alternatives
    from server.memory.store import decision_proposals
    from server.memory.store.decision_proposals import Proposal
    from server.memory.store.records import active_decision_records

    (active,) = [
        r
        for r in await active_decision_records(org, namespace, [key])
        if r.identity == (EXTRACTOR_AGENT, "-", "-")
    ]
    stored = json.loads(active.record_json)
    payload = stored | {"alternatives": alternatives(stored)} | changes | {"outcome": outcome}
    proposal = Proposal(
        key=(namespace, EXTRACTOR_AGENT, "-", "-", key),
        proposal_id=str(uuid.uuid4()),
        base_record_id=str(uuid.uuid4()) if stale else active.record_id,
        record_json=json.dumps(payload),
        source_class=source_class,
        said_at=said,
        doc_namespace=namespace,
        source_uri=uri or f"email/{uuid.uuid4().hex[:10]}",
        doc_user_id="-",
        quotes=(Quote(outcome, None, "", None, None, None, ""),),
        state="pending",
        decided_by="",
        decided_at=None,
        created_at=utc_now(),
        version=0,
    )
    await decision_proposals.insert(org, proposal)
    return proposal.proposal_id


async def queue(
    org: str, namespace: str, *, subject: str = WRITER, **filters: Any
) -> tuple[list[Any], dict[str, int]]:
    """Every row `decision.review_queue` lists for `filters`, paged two at a time to the
    end, and the counts of its first page."""
    from server.memory.api.models_decision import DecisionReviewQueueInput
    from server.memory.app.review_queue import handle_decision_review_queue

    rows: list[Any] = []
    counts: dict[str, int] = {}
    cursor = ""
    with person(org, namespace, subject):
        while True:
            out = await handle_decision_review_queue(
                DecisionReviewQueueInput(
                    org=org, namespace=namespace, limit=2, cursor=cursor, **filters
                )
            )
            rows += out.rows
            counts = counts or {
                "total": out.total,
                "older_total": out.older_total,
                "participant_items": out.participant_items,
            }
            cursor = out.next_cursor
            if not cursor:
                return rows, counts


async def worklist(org: str, namespace: str, kind: str) -> Any:
    """`namespace.worklist` of one kind as a writer of the namespace: the kind's count and
    its entries."""
    from server.identity.api.models_worklist import NamespaceWorklistInput
    from server.identity.app.namespace_worklist import handle_namespace_worklist

    with person(org, namespace):
        out = await handle_namespace_worklist(
            NamespaceWorklistInput(org=org, namespace=namespace, kinds=[kind], limit=100)
        )
    (counted,) = [k for k in out.kinds if k.kind == kind]
    return counted, [e for e in out.entries if e.kind == kind]


async def by_id(
    org: str,
    namespace: str,
    memory_id: str,
    *,
    subject: str = WRITER,
    role: Role = Role.WRITER,
    **body: Any,
) -> Any:
    """`memory.get_by_id` of the decision as `subject` with `role` on the namespace."""
    from server.memory.api.models_crud import MemoryGetByIdInput
    from server.memory.app.handlers import handle_memory_get_by_id

    with person(org, namespace, subject, role):
        return await handle_memory_get_by_id(
            MemoryGetByIdInput(org=org, memory_id=memory_id, **body)
        )


def ids(rows: list[Any]) -> list[str]:
    return [r.memory_id for r in rows]
