"""`knowledge.source.consolidate` on the test's own stores, through the real HTTP transport in
this process on a server that requires a token: the Duplicates rows of two registrations of
one page store workspace, a dry run's counts read from the documents table, who loses reach
and the grant offered on the survivor's namespace, a confirm refused without the dry run's
hash, and one sent with it that retires the duplicate and is answered the same when sent
again; a kept registration listed in Duplicates with its reason; a confirm that fails
between the re-point of a pinned decision and the removal, sent again, re-points it once
and records each step once; the offered grant, which renews the survivor collection's
acknowledged source and after which a dry run lists no one; a caller out of reach answered
as for a missing source; and the preview of a worker source's switch to per-item access,
which names the grant subjects of its collection and the one above, counts its readers as
its acknowledgement does and the decisions people stand behind, and changes nothing."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio

from server.core import governance_journal, instances
from tests.integration import _in_process, _mirrored_copy
from tests.integration import _lineage as lineage
from tests.integration._resources import (
    grant_rows,
    mirrored_sources_on,
    seed_namespaces,
    unique_org,
)
from tests.integration._sources import put_source
from tests.integration.test_collection_wide_ack import (  # noqa: F401 — fixture reuse
    DIGEST,
    ITEM,
    Wide,
    _acknowledged,
    _stored,
    wide,
)

OP = "/v1/knowledge.source.consolidate"
LIST = "/v1/knowledge.source.list_org"
TENANT = "notion:ws-acme"
ADMIN = "oa@example.com"
READER = "reader@example.com"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    """The real operations, gates, handlers and request tail on a server that requires a
    token, in this process, beside this process's ClickHouse client."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    import httpx

    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    async def every_replica_current_cached(migration: int) -> bool | None:
        return True

    monkeypatch.setattr(instances, "fleet_state", every_replica_current)
    monkeypatch.setattr(instances, "fleet_state_cached", every_replica_current_cached)
    async with _in_process.stores():
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    set_current_auth(None)


async def _post(client: Any, path: str, bearer: str, body: dict[str, Any]) -> Any:
    return await client.post(
        path, json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=120.0
    )


def _source(ch_client: Any, org: str, ns: str, name: str) -> str:
    source_id = str(uuid.uuid4())
    put_source(
        ch_client,
        {
            "org": org,
            "namespace": ns,
            "name": name,
            "source_id": source_id,
            "kind": "notion",
            "config_json": "{}",
            "options_json": json.dumps({"tenant_key": TENANT}),
            "credential_enc": "not-a-sealed-value",
            "created_by": ADMIN,
            "active": True,
        },
    )
    return source_id


async def _documents(org: str, ns: str, name: str, uris: list[str]) -> None:
    """A live shared copy of each of `uris` in `ns`, marked as `name`'s."""
    from server.core.ch import get_client

    now = datetime.now(UTC).replace(microsecond=0)
    await get_client().insert(
        "loom.documents",
        [
            {
                "org": org,
                "namespace": ns,
                "source_uri": uri,
                "doc_id": str(uuid.uuid4()),
                "content": f"page {uri}",
                "title": uri,
                "metadata": "{}",
                "content_sha256": hashlib.sha256(uri.encode()).hexdigest(),
                "tags": [f"source:{name}"],
                "version": 1,
                "revision": 0,
                "superseded_at": None,
                "ingested_at": now,
                "actor": "process:source-sync",
                "user_id": "-",
            }
            for uri in uris
        ],
    )


async def _world(ch_client: Any) -> dict[str, str]:
    """An org with two namespaces each registering the same workspace as `wiki`, a third
    the admin holds no grant on registering it too, the reader granted on the retiring
    namespace alone, and their copies: `u1` in both, `v1` in the retiring one alone."""
    from server.core.ch import get_client

    tag = uuid.uuid4().hex[:6]
    w = {
        "org": unique_org("consolidate"),
        "keep": f"cs-keep-{tag}",
        "team": f"cs-team-{tag}",
        "secret": f"cs-secret-{tag}",
    }
    seed_namespaces(
        ch_client,
        [
            {
                "org": w["org"],
                "namespace": w[ns],
                "owner_email": "ops@example.com",
                "classification": "restricted" if ns == "secret" else "standard",
            }
            for ns in ("keep", "team", "secret")
        ],
    )
    await grant_rows(
        get_client(),
        [
            {
                "org": w["org"],
                "namespace": w["team"],
                "subject": READER,
                "role": "viewer",
                "granted_by": "ops@example.com",
                "version": 1,
            }
        ],
    )
    for ns in ("keep", "team", "secret"):
        w[f"{ns}_id"] = _source(ch_client, w["org"], w[ns], "wiki")
    await _documents(w["org"], w["keep"], "wiki", ["notion://u1"])
    await _documents(w["org"], w["team"], "wiki", ["notion://u1", "notion://v1"])
    return w


def _admin(mint_test_token: Any, org: str) -> str:
    """A person's dashboard session as the org's admin: only a person confirms."""
    return str(
        mint_test_token(
            org=org,
            namespaces=["*"],
            roles=["org_admin"],
            subject=ADMIN,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
            first_party=True,
            ttl_seconds=1800,
        )
    )


def _body(w: dict[str, str], **over: Any) -> dict[str, Any]:
    return {
        "org": w["org"],
        "survivor": {"namespace": w["keep"], "name": "wiki"},
        "retiring": [{"namespace": w["team"], "name": "wiki"}],
        **over,
    }


async def test_a_duplicate_consolidates_after_its_dry_run(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    w = await _world(ch_client)
    org = w["org"]
    # A person's dashboard session: only a person confirms.
    admin = mint_test_token(
        org=org,
        namespaces=["*"],
        roles=["org_admin"],
        subject=ADMIN,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
        first_party=True,
        ttl_seconds=1800,
    )

    listed = await _post(served, LIST, admin, {"org": org, "rows": "duplicates"})
    assert listed.status_code == 200, listed.text[:400]
    rows = {(r["namespace"], r["name"]): r for r in listed.json()["duplicates"]}
    assert set(rows) == {(w["keep"], "wiki"), (w["team"], "wiki")}
    assert rows[(w["keep"], "wiki")]["others"] == [
        {"namespace": w["team"], "name": "wiki", "duplicate_reason": ""}
    ]
    assert rows[(w["keep"], "wiki")]["hidden"] == 1  # the restricted namespace's

    dry = await _post(served, OP, admin, _body(w))
    assert dry.status_code == 200, dry.text[:400]
    preview = dry.json()
    [retiring] = preview["retiring"]
    assert (retiring["items"], retiring["shared"], retiring["only_here"]) == (2, 1, 1)
    assert retiring["only_here_named"] == ["notion://v1"] and retiring["outcome"] == "retire"
    assert preview["losing_reach"] == [READER]
    assert [(o["namespace"], o["subject"]) for o in preview["offers"]] == [(w["keep"], READER)]

    refused = await _post(served, OP, admin, _body(w, dry_run=False))
    assert refused.status_code == 409, refused.text[:400]
    assert refused.json()["detail"]["reason"] == "preview_required"

    sent = _body(w, dry_run=False, preview_sha256=preview["preview_sha256"])
    confirmed = await _post(served, OP, admin, sent)
    assert confirmed.status_code == 200, confirmed.text[:400]
    assert [r["done"] for r in confirmed.json()["retiring"]] == [True]
    again = await _post(served, OP, admin, sent)
    assert again.status_code == 200, again.text[:400]
    assert [r["done"] for r in again.json()["retiring"]] == [True]
    after = await _post(served, LIST, admin, {"org": org, "rows": "duplicates"})
    assert (w["team"], "wiki") not in {
        (r["namespace"], r["name"]) for r in after.json()["duplicates"]
    }


async def test_knowledge_source_consolidate_out_of_reach_answers_as_missing(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """An org admin of another org is refused at the gate, naming none of this org's
    namespaces. An org admin of this org who holds no grant on the restricted namespace is
    answered for its registration as for a name no namespace holds."""
    w = await _world(ch_client)
    org = w["org"]
    foreign = mint_test_token(
        org=unique_org("consolidate-foreign"), namespaces=["*"], roles=["org_admin"]
    )
    refused = await _post(served, OP, foreign, _body(w))
    assert refused.status_code == 403, refused.text[:400]
    assert w["keep"] not in refused.text and w["secret"] not in refused.text

    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject=ADMIN)
    hidden = await _post(
        served, OP, admin, _body(w, retiring=[{"namespace": w["secret"], "name": "wiki"}])
    )
    missing = await _post(
        served, OP, admin, _body(w, retiring=[{"namespace": w["secret"], "name": "nothing"}])
    )
    assert hidden.status_code == missing.status_code == 404, hidden.text[:400]
    assert hidden.json()["detail"]["code"] == missing.json()["detail"]["code"] == "SOURCE_NOT_FOUND"


async def test_a_kept_registration_is_listed_with_its_reason(
    served: Any, ch_client: Any, mint_test_token: Any
) -> None:
    """Fails when a registration holding an item the survivor does not, confirmed with a
    keep reason, is removed, or is not listed in Duplicates with that reason, on its own
    row and among the survivor's others."""
    w = await _world(ch_client)
    admin = _admin(mint_test_token, w["org"])
    reason = "read by support only"
    dry = await _post(served, OP, admin, _body(w, keep_reason=reason))
    assert dry.status_code == 200, dry.text[:400]
    assert [r["outcome"] for r in dry.json()["retiring"]] == ["keep"]
    sent = _body(w, keep_reason=reason, dry_run=False, preview_sha256=dry.json()["preview_sha256"])
    confirmed = await _post(served, OP, admin, sent)
    assert confirmed.status_code == 200, confirmed.text[:400]
    assert [r["done"] for r in confirmed.json()["retiring"]] == [True]
    listed = await _post(served, LIST, admin, {"org": w["org"], "rows": "duplicates"})
    rows = {(r["namespace"], r["name"]): r for r in listed.json()["duplicates"]}
    assert rows[(w["team"], "wiki")]["duplicate_reason"] == reason
    assert rows[(w["keep"], "wiki")]["others"] == [
        {"namespace": w["team"], "name": "wiki", "duplicate_reason": reason}
    ]


async def test_a_confirm_sent_again_after_a_crash_repeats_no_step(
    served: Any, ch_client: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirm that failed after re-pointing a pinned decision's edge, and
    before the removal, re-points it a second time when sent again, writes a step's
    record under a second id, or does not retire the duplicate; or when the decision is
    not kept, citing the survivor's copy under the consolidation's pass."""
    from server.core.ch import get_client
    from server.memory.app import decision_lineage

    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    w = await _world(ch_client)
    org = w["org"]
    outcome = "Pages are read once a day."
    key = await lineage.record_as_extractor(
        org, w["team"], f"knowledge:{w['team']}/notion://u1#Reads", "page reads", outcome
    )
    tags = {"_tags": ["source:wiki"]}
    await lineage.record_mined(
        org, w["team"], key, w["team"], "notion://u1", "Reads", outcome, tags
    )
    await lineage.pin(org, w["team"], key)
    admin = _admin(mint_test_token, org)
    dry = await _post(served, OP, admin, _body(w))
    assert dry.status_code == 200, dry.text[:400]
    assert [r["decisions_kept"] for r in dry.json()["retiring"]] == [1]
    sha = dry.json()["preview_sha256"]

    real = decision_lineage.repoint_edges
    written: list[int] = []

    async def fails_once(*args: Any, **kwargs: Any) -> int:
        n = await real(*args, **kwargs)
        written.append(n)
        if len(written) == 1:
            raise RuntimeError("the process stops between the re-point and the removal")
        return n

    monkeypatch.setattr(decision_lineage, "repoint_edges", fails_once)
    sent = _body(w, dry_run=False, preview_sha256=sha)
    failed = await _post(served, OP, admin, sent)
    assert failed.status_code == 500, failed.text[:400]
    again = await _post(served, OP, admin, sent)
    assert again.status_code == 200, again.text[:400]
    assert [r["done"] for r in again.json()["retiring"]] == [True]
    assert written == [1, 0]  # the second attempt finds the edge in place

    at_survivor = await lineage.edges(org, doc_namespace=w["keep"], source_uri="notion://u1")
    assert [(e["memory_key"], e["pass_id"]) for e in at_survivor] == [
        (key, f"consolidation:{w['team_id']}")
    ]
    assert (await lineage.rows(org, w["team"]))[key]["tombstoned_at"] is None
    recorded = await get_client().query_all(
        "SELECT DISTINCT toString(record_id) AS id FROM loom.governance_outbox"
        " WHERE org = {org:String} AND kind = {kind:String}"
        " SETTINGS select_sequential_consistency = 1",
        {"org": org, "kind": "source_consolidation"},
    )
    assert sorted(r["id"] for r in recorded) == sorted(
        governance_journal.stable_record_id("source_consolidation", f"{sha}:{w['team_id']}:{step}")
        for step in ("repoint", "retire")
    )


async def _registered(ch_client: Any, w: Wide, *namespaces: str) -> None:
    """`wiki` registered in each of `namespaces`, each holding a copy of `u1`."""
    for ns in namespaces:
        _source(ch_client, w.org, ns, "wiki")
        await _documents(w.org, ns, "wiki", ["notion://u1"])


async def test_the_offered_grant_renews_the_survivors_acknowledgement_and_keeps_its_reader(
    wide: Wide,  # noqa: F811
    ch_client: Any,
) -> None:
    """Fails when the dry run does not offer the reader of the retiring collection a grant
    on the survivor's, with the renewal of the source the survivor's collection holds
    acknowledged at its readers; when that grant, sent with the renewal's hash, does not
    renew it at the new count; or when a dry run after it still lists someone losing
    reach or offers a grant."""
    w = wide
    tag = uuid.uuid4().hex[:6]
    keep, team = f"col-keep-{tag}", f"col-team-{tag}"
    for ns in (keep, team):
        await w.ok(w.admin, "collection.create", {"namespace": ns})
    await w.ok(w.admin, "grants.create", {"namespace": team, "subject": "dee", "role": "viewer"})
    readers = await _acknowledged(w.org, keep)
    await _registered(ch_client, w, keep, team)
    body = {
        "survivor": {"namespace": keep, "name": "wiki"},
        "retiring": [{"namespace": team, "name": "wiki"}],
    }

    dry = await w.ok(w.admin, OP.removeprefix("/v1/"), body)
    assert dry["losing_reach"] == ["dee"]
    [offer] = dry["offers"]
    assert (offer["namespace"], offer["subject"], offer["keeps"]) == (keep, "dee", 1)
    renewal = offer["renewal"]
    assert [
        (r["namespace"], r["name"], r["reader_count"], r["reader_count_after"])
        for r in renewal["renewals"]
    ] == [(keep, "notes", readers, readers + 1)]

    grant = {"namespace": keep, "subject": "dee", "role": "viewer"}
    done = await w.ok(
        w.admin, "grants.create", {**grant, "preview_sha256": renewal["preview_sha256"]}
    )
    assert done["granted"] is True
    assert [(r["namespace"], r["name"], r["reader_count_after"]) for r in done["renewed"]] == [
        (keep, "notes", readers + 1)
    ]
    assert (await _stored(w.org, keep)).collection_wide_ack["reader_count"] == readers + 1

    again = await w.ok(w.admin, OP.removeprefix("/v1/"), body)
    assert (again["losing_reach"], again["offers"]) == ([], [])
    assert again["preview_sha256"] != dry["preview_sha256"]


async def test_a_narrowing_preview_names_who_loses_reach_and_the_decisions_it_keeps(
    wide: Wide,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the preview of a worker source's switch from collection-wide to per item,
    in a child collection whose parent holds a grant, does not list the parent's grant
    subject beside the child's own, counts its readers otherwise than its acknowledgement
    stored them, does not count the decision a person pinned from its copy, or changes
    the source."""
    w = wide
    tag = uuid.uuid4().hex[:6]
    top, leaf = f"col-top-{tag}", f"col-leaf-{tag}"
    await w.ok(w.admin, "collection.create", {"namespace": top})
    await w.ok(w.admin, "collection.create", {"namespace": leaf, "parent": top})
    await w.ok(w.admin, "grants.create", {"namespace": top, "subject": "pat", "role": "viewer"})
    await w.ok(w.admin, "grants.create", {"namespace": leaf, "subject": "kim", "role": "viewer"})
    name = "wiki-notes"
    assignment = {
        "namespace": leaf,
        "name": name,
        "worker_subject": "sa:scout",
        "reader": "pages",
        "ref": "notes-2",
        "generation": 1,
        "profile_digest": DIGEST,
        "selection": "selected",
        "items": [{"id": ITEM}],
        "paused": True,
        "upstream_rights": "per_item",
    }
    previewed = await w.ok(w.admin, "knowledge.source.worker_assign_preview", assignment)
    sent = {**assignment, "collection_wide_ack": previewed["ack_hash"]}
    await w.ok(w.admin, "knowledge.source.worker_assign", sent)
    held = await _stored(w.org, leaf, name)

    outcome = "We ship the export on Friday."
    citation = f"knowledge:{leaf}/pages/{ITEM}#Plan"
    key = await lineage.record_as_extractor(w.org, leaf, citation, "export date", outcome)
    tags = {"_tags": [f"source:{name}"]}
    # The switch carries a kept decision only while a copy it was mined from is live.
    await _mirrored_copy.document(
        w.org, leaf, f"pages/{ITEM}", outcome, title="Plan", tags=(f"source:{name}",)
    )
    await lineage.record_mined(w.org, leaf, key, leaf, f"pages/{ITEM}", "Plan", outcome, tags)
    await lineage.pin(w.org, leaf, key)

    mirrored_sources_on(monkeypatch)
    narrow = await w.ok(
        w.admin, "knowledge.source.worker_assign_preview", {**assignment, "access": "mirrored"}
    )
    assert narrow["switch"] == "narrow"
    assert {"kim", "pat"} <= set(narrow["losing_reach"]), narrow["losing_reach"]
    assert narrow["losing_reach"] == sorted(narrow["losing_reach"])
    assert narrow["losing_reach_truncated"] is False
    assert narrow["readers"] == held.collection_wide_ack["reader_count"]
    decisions = narrow["decisions"]
    assert (decisions["move"], decisions["retire"]) == (1, 0)
    (affected,) = decisions["affected"]
    assert affected["memory_key"] == key and decisions["affected_total"] == 1
    assert affected["moving"] and not affected["staying"] and not affected["rederive"]
    after = await _stored(w.org, leaf, name)
    assert (after.access, after.version) == (held.access, held.version)
