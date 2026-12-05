"""A document source assigned to a worker subject, against a real ClickHouse and a
running server: the registry row with every column, and the op from the first call to
what a reader of the namespace is shown."""

from __future__ import annotations

import dataclasses
import os
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

WORKER = "sa:fleet:scout"
HOME = "fleet-scout"
HOST = "host-control"
DIGEST = "ab" * 32


def _row(org: str) -> Any:
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )

    return encode_assigned_source(
        org=org,
        namespace=HOME,
        name="notes",
        source_id="11111111-2222-4333-8444-555555555555",
        worker_subject=WORKER,
        registrant=HOST,
        config=AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=7,
            profile_digest=DIGEST,
            selection="selected",
            changed_since=True,
            max_documents=40,
            paused=True,
        ),
        items=(AssignedItem(id="page-1"), AssignedItem(id="page/2 ü")),
    )


@pytest.mark.asyncio
async def test_an_assigned_row_reads_back_with_every_column() -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.auth.self_signup import provision_account
    from server.core.ch import get_client, own_write_reads
    from server.knowledge.domain import sources as domain
    from server.knowledge.domain.assigned_source import decode_assigned_source
    from server.knowledge.store import sources

    ch = get_client()
    org = unique_org("assigned-source")
    row = _row(org)
    try:
        await ch.connect()
        await sources.insert_assigned_source(row)
        got = await sources.get_source(org, HOME, "notes")
        assert got is not None
        # Every field the registry stores, as written; the stamps are the store's.
        for field in dataclasses.fields(domain.KnowledgeSource):
            if field.name not in ("created_at", "updated_at"):
                assert getattr(got, field.name) == getattr(row, field.name), field.name
        assert got.created_at is not None and got.updated_at is not None
        assert domain.is_assigned(got)
        assert decode_assigned_source(got) == decode_assigned_source(row)
        assert await sources.list_sources(org, HOME) == [got]
        assert await sources.latest_source(org, HOME, "notes") == got
        assert await sources.holds_assigned(org, HOME)
        assert not await sources.holds_assigned(org, "fleet-other")
        # It has no owner, so it counts against the namespace and against no person.
        assert await sources.active_count(org, HOME) == 1
        assert await sources.active_count(org, HOME, connected=True) == 0

        # A retired row keeps the subject and is no longer held.
        await sources.insert_source(dataclasses.replace(got, active=False))
        gone = await sources.latest_source(org, HOME, "notes")
        assert gone is not None and not gone.active and gone.worker_subject == WORKER
        assert gone.created_at == got.created_at
        assert not await sources.holds_assigned(org, HOME)

        # The agent's home is what its first exchange makes: the directory row its trust
        # tags and the agent's own admin grant. That grant is no share; a share is a
        # live grant the agent made to another subject.
        assert not await sources.is_agent_home(org, HOME, tag="machine:fleet", agent=WORKER)
        await provision_account(
            org=org, namespace=HOME, subject=WORKER, contact_email="", tags=["machine:fleet"]
        )
        assert await sources.is_agent_home(org, HOME, tag="machine:fleet", agent=WORKER)
        assert not await sources.is_agent_home(org, HOME, tag="machine:other", agent=WORKER)
        assert not await sources.is_agent_home(
            org, HOME, tag="machine:fleet", agent="sa:fleet:other"
        )
        with own_write_reads():
            owner = await ch.query_all(
                "SELECT subject, role, granted_by FROM loom.namespace_grants FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String}",
                params={"org": org, "ns": HOME},
            )
        assert [(g["subject"], g["role"], g["granted_by"]) for g in owner] == [
            (WORKER, "admin", WORKER)
        ]
        assert not await sources.lent_by(org, HOME, WORKER)
        await ch.insert(
            "loom.namespace_grants",
            [
                {
                    "org": org,
                    "namespace": HOME,
                    "subject": "sa:fleet:mate",
                    "role": "viewer",
                    "granted_by": WORKER,
                    "version": 1,
                }
            ],
        )
        assert await sources.lent_by(org, HOME, WORKER)
        assert not await sources.lent_by(org, HOME, "sa:some-admin")
    finally:
        await ch.disconnect()


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30
    )


def test_an_administrator_assigns_a_source_and_a_reader_is_shown_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org = unique_org("assigned-op")
    # The agent's home as its first exchange leaves it (`provision_account`): the
    # directory row and the agent's own admin grant.
    ch_client.insert(
        "loom.namespaces",
        [[org, HOME, WORKER, ["machine:fleet"]]],
        column_names=["org", "namespace", "owner_email", "tags"],
    )
    ch_client.insert(
        "loom.namespace_grants",
        [[org, HOME, WORKER, "admin", WORKER, 1]],
        column_names=["org", "namespace", "subject", "role", "granted_by", "version"],
    )
    host = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    body = {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "worker_subject": WORKER,
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": "page-1"}, {"id": "page-2"}],
    }
    op = "knowledge.source.worker_assign"

    # The worker subject itself is refused, and a namespace that is not its home.
    worker = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=WORKER)
    refused = _post(control_plane_url, worker, op, body)
    assert refused.status_code == 403, refused.text[:300]
    assert refused.json()["detail"]["code"] == "SOURCE_WORKER_SELF_ASSIGNED"
    elsewhere = mint_test_token(org=org, namespaces=["team-docs"], roles=["admin"], subject=HOST)
    refused = _post(control_plane_url, elsewhere, op, {**body, "namespace": "team-docs"})
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["code"] == "SOURCE_WORKER_NAMESPACE"
    # A writer of the namespace does not pass the op's role.
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    assert _post(control_plane_url, writer, op, body).status_code == 403

    made = _post(control_plane_url, host, op, body)
    assert made.status_code == 200, made.text[:300]
    first = made.json()
    assert (first["name"], first["created"], first["changed"]) == ("notes", True, True)
    again = _post(control_plane_url, host, op, body).json()
    assert (again["source_id"], again["created"], again["changed"]) == (
        first["source_id"],
        False,
        False,
    )
    changed = _post(control_plane_url, host, op, {**body, "generation": 2, "paused": True}).json()
    assert (changed["source_id"], changed["created"], changed["changed"]) == (
        first["source_id"],
        False,
        True,
    )
    moved = _post(control_plane_url, host, op, {**body, "ref": "notes-2"})
    assert moved.status_code == 409 and moved.json()["detail"]["code"] == "SOURCE_REPLACED"
    other = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="other-admin")
    managed = _post(control_plane_url, other, op, {**body, "generation": 3})
    assert managed.status_code == 403
    assert managed.json()["detail"]["code"] == "SOURCE_MANAGED_BY_REGISTRANT"

    # A reader of the namespace is shown the source; no entry carries a credential.
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME}
    listed = _post(control_plane_url, viewer, "knowledge.source.list", at)
    assert listed.status_code == 200, listed.text[:300]
    inspected = _post(
        control_plane_url, viewer, "knowledge.source.inspect", {**at, "name": "notes"}
    )
    assert inspected.status_code == 200, inspected.text[:300]
    for shown in (listed.json()["sources"][0], inspected.json()):
        assert (shown["kind"], shown["credential_mode"], shown["access"]) == (
            "mcp",
            "worker",
            "namespace",
        )
        assert shown["items"] == [{"id": "page-1"}, {"id": "page-2"}]
        assert (shown["worker_subject"], shown["reader"], shown["managed_by"]) == (
            WORKER,
            "pages",
            HOST,
        )
        rule = shown["access_rule"]
        assert (rule["reader_policy"], rule["stores_copy"], rule["later_matches"]) == (
            "collection_wide",
            True,
            False,
        )

    # The ops made for a native source refuse it and leave it as it is.
    named = {**at, "name": "notes"}
    for native, extra in (
        ("knowledge.source.check", {}),
        ("knowledge.source.sync_now", {}),
        ("knowledge.source.update", {"add_items": [{"type": "page", "id": "a" * 32}]}),
    ):
        answer = _post(control_plane_url, host, native, {**named, **extra})
        assert answer.status_code == 422, f"{native}: {answer.text[:300]}"
        assert answer.json()["detail"]["code"] == "SOURCE_WORKER_OWNED", native
    after = _post(control_plane_url, viewer, "knowledge.source.inspect", named).json()
    assert after["items"] == [{"id": "page-1"}, {"id": "page-2"}]
