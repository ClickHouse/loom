"""Who reads a collection-wide source, against a real store: the people a grant to
everyone counts (no operator of the deployment among them), an acknowledgement a worker
source keeps through its row, and the grant that would add a reader past the count it
names."""

from __future__ import annotations

import os
from datetime import timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

WORKER = "sa:fleet:scout"
HOME = "fleet-docs"
DIGEST = "ab" * 32


def _grant(org: str, namespace: str, subject: str, *, revoked: bool = False) -> dict[str, Any]:
    from server.core.datetimes import naive_utc_now

    now = naive_utc_now().replace(microsecond=0)
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": "viewer",
        "granted_at": now,
        "granted_by": "ack-suite",
        "revoked_at": now if revoked else None,
        "expires_at": None,
        "reason": "",
        "version": 1,
        "status": "active",
    }


def _source(org: str, readers: int) -> Any:
    """A worker source of `HOME` read by the whole namespace, acknowledged at `readers`."""
    from server.knowledge.domain import exposure
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )
    from server.knowledge.domain.sources import NAMESPACE_ACCESS

    row = encode_assigned_source(
        org=org,
        namespace=HOME,
        name="notes",
        source_id="11111111-2222-4333-8444-666666666666",
        worker_subject=WORKER,
        registrant="host-control",
        access=NAMESPACE_ACCESS,
        config=AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=1,
            profile_digest=DIGEST,
            selection="selected",
            changed_since=True,
            max_documents=40,
            paused=True,
        ),
        items=(AssignedItem(id="page-1"),),
    )
    shown = exposure.stored_exposure(exposure.item_roots([{"id": "page-1"}]), counted=0)
    ack = exposure.ack_record("2026-12-01T09:30:00Z", readers, "c" * 64, shown)
    return exposure.with_ack(row, ack=ack, rights={"value": exposure.PER_ITEM_RIGHTS})


@pytest.mark.asyncio
async def test_an_acknowledgement_reads_back_and_a_new_reader_makes_it_stale(
    worker_source_org: Any,
) -> None:
    """Fails when a grant to everyone counts anyone but the people of live grants (an
    operator's platform grant names no person of the org), a worker source's
    acknowledgement does not read back from its row, or a grant that adds a person past its
    count does not name it while one that adds no person, or a person who already reads,
    does."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.identity.store import grants as grants_repo
    from server.knowledge.app import collection_wide_ack
    from server.knowledge.store import sources

    org = worker_source_org(unique_org("wide-ack"))
    await get_client().connect()
    for subject in ("Ada@Example.com", "group:eng", "agent:ci", "sa:deploy"):
        await grants_repo.insert_row(_grant(org, HOME, subject))
    await grants_repo.insert_row(_grant(org, "elsewhere", "bo@example.com"))
    await grants_repo.insert_row(_grant(org, "elsewhere", "public"))
    await grants_repo.insert_row(_grant(org, "elsewhere", "cy@example.com", revoked=True))
    operator = _grant(org, HOME, "platform:ops@vendor.example")
    operator["expires_at"] = operator["granted_at"] + timedelta(days=1)
    operator["reason"] = "support case"
    await grants_repo.insert_row(operator)
    asked = ["ada@example.com", "cy@example.com", "dee@example.com", operator["subject"]]
    assert await grants_repo.org_people_among(org, asked) == (2, frozenset({"ada@example.com"}))
    # The members list and the readers a user erasure's status reads leave it out too.
    assert await grants_repo.member_count(org, [HOME], held={}) == (1, 2)
    assert await grants_repo.reader_counts(org, [HOME], public=False) == {HOME: 3}

    await sources.insert_assigned_source(_source(org, readers=1))
    got = await sources.get_source(org, HOME, "notes")
    assert got is not None
    assert got.collection_wide_ack["reader_count"] == 1
    assert got.upstream_rights == {"value": "per_item"}

    async def stale(subject: str) -> list[collection_wide_ack.Stale]:
        return (await collection_wide_ack.widened_by(org, HOME, [subject])).stale

    # Ada reads already, and an agent is no person: nothing to renew.
    assert await stale("ada@example.com") == []
    assert await stale("agent:other") == []
    [new] = await stale("dee@example.com")
    assert (new.src.name, new.reader_count, new.reader_count_after) == ("notes", 1, 2)
    # A grant to everyone counts every person granted anywhere in the org, and no operator.
    [wide] = await stale("everyone")
    assert wide.reader_count_after == 2
