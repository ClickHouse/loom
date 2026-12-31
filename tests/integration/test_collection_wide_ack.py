"""A grant that adds a reader to a source read by every reader of its collection, over the
real operations in this process (HTTP and MCP), on a server that requires a token and
whose every replica keeps acknowledgements.

The org admin `ana` makes the collections `top`, `mid` under it and `leaf` under that,
and `leaf` holds a worker source of per-item content acknowledged at the people who read
it then. A grant on `leaf`, `mid` or `top` that adds a person is refused
`acknowledgement_stale` without its pair; its dry run lists the source with both counts
and grants nothing, and the confirm with its hash grants and stores the new count. A
grant that adds no one takes no pair, a confirm after another grant moved the count is
`preview_changed`, MCP is refused even with the hash, and a `public` grant on the
source's own collection leaves its count to no renewal, while one on a collection above
opens only that collection. An invitation of someone in the org and the
approval of a join take the same pair; a join that would add a reader waits for an admin,
and one that adds none past the count grants at once.

The writes no person confirms stamp the source due: an invitation link accepted above it,
an adoption and a restore, while an agent's share stamps nothing. Every grant write checks
again after its write, so of a confirm and an accepted invitation that pass their first
checks together, the check that runs last stamps the source. A worker source's preview
offers its Who reads paths, and an update takes no `access`.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from server.core import instances
from tests.integration import _in_process
from tests.integration._resources import unique_org

WORKER = "sa:fleet:scout"
NAME = "notes"
ITEM = "page-1"
DIGEST = "ab" * 32


@dataclass
class Wide:
    """The operations of one org over HTTP and MCP in this process, and its org admin."""

    http: httpx.AsyncClient
    org: str
    mint: Callable[..., str]
    admin: str = ""

    def person(self, subject: str, *roles: str) -> str:
        """A dashboard session of the person `subject` on every namespace of the org."""
        return self.mint(
            org=self.org,
            namespaces=["*"],
            roles=list(roles),
            subject=subject,
            is_service_account=False,
            session_id=uuid.uuid4().hex,
            first_party=True,
            ttl_seconds=1800,
        )

    async def post(self, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
        return await self.http.post(
            f"/v1/{op}",
            json={"org": self.org, **body},
            headers={"Authorization": f"Bearer {token}"},
        )

    async def ok(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self.post(token, op, body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def refused(self, op: str, body: dict[str, Any], reason: str) -> dict[str, Any]:
        """The admin's `op` refused 409 for `reason`: its detail."""
        r = await self.post(self.admin, op, body)
        assert r.status_code == 409, f"{op}: {r.status_code} {r.text[:400]}"
        detail: dict[str, Any] = r.json()["detail"]
        assert detail["reason"] == reason, detail
        return detail

    async def mcp(self, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
        """The tool result of a `loom_op` call of `op` over MCP."""
        call = {"name": "loom_op", "arguments": {"op": op, "arguments": {"org": self.org, **body}}}
        r = await self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        assert r.status_code == 200, r.text[:400]
        reply = r.json()
        assert "result" in reply, json.dumps(reply)[:400]
        result: dict[str, Any] = reply["result"]
        return result


@pytest.fixture
async def wide(
    monkeypatch: pytest.MonkeyPatch, mint_test_token: Any, worker_source_org: Any
) -> AsyncIterator[Wide]:
    from server.knowledge.domain import exposure

    fleet_state = instances.fleet_state_cached

    async def ack_kept(migration: int) -> bool | None:
        # This process sends no heartbeat: the acknowledgement mark holds for every replica,
        # and every other gate answers as the fleet does.
        if migration == exposure.COLLECTION_WIDE_ACK_MIGRATION:
            return True
        return await fleet_state(migration)

    monkeypatch.setattr(instances, "fleet_state_cached", ack_kept)
    org = worker_source_org(unique_org("wide-ack-grants"))
    async with _in_process.served(monkeypatch) as http:
        w = Wide(http, org, mint_test_token)
        w.admin = w.person("ana", "org_admin", "admin", "writer")
        yield w


def _source(org: str, namespace: str, readers: int) -> Any:
    """A worker source of `namespace` read by every reader there, of per-item content,
    acknowledged at `readers` over the exposure its one item names."""
    from server.knowledge.domain import exposure
    from server.knowledge.domain.assigned_source import (
        AssignedItem,
        AssignedSourceConfig,
        encode_assigned_source,
    )
    from server.knowledge.domain.sources import NAMESPACE_ACCESS

    row = encode_assigned_source(
        org=org,
        namespace=namespace,
        name=NAME,
        source_id=str(uuid.uuid4()),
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
        items=(AssignedItem(id=ITEM),),
    )
    shown = exposure.stored_exposure(exposure.item_roots([{"id": ITEM}]), counted=0)
    ack = exposure.ack_record("2026-12-01T09:30:00Z", readers, "c" * 64, shown)
    return exposure.with_ack(row, ack=ack, rights={"value": exposure.PER_ITEM_RIGHTS})


async def _acknowledged(org: str, namespace: str) -> int:
    """A source of `namespace` acknowledged at the people who read it now: their count."""
    from server.identity.app import collection_readers
    from server.knowledge.store import sources

    count = (await collection_readers.readers(org, namespace)).count
    await sources.insert_assigned_source(_source(org, namespace, count))
    return count


async def _stored(org: str, namespace: str, name: str = NAME) -> Any:
    from server.core.ch import own_write_reads
    from server.knowledge.store import sources

    with own_write_reads():
        held = await sources.get_source(org, namespace, name)
    assert held is not None
    return held


async def _grant_of(org: str, namespace: str, subject: str) -> Any:
    """The live row, active or pending, of `subject` on `namespace`; None for none."""
    from server.core.ch import own_write_reads
    from server.identity.store import grants as grants_repo

    with own_write_reads():
        return await grants_repo.find_any_grant(org, namespace, subject)


async def _group(org: str, *members: str) -> str:
    """A directory group of `members` (`user:<id>`): its grant subject."""
    from server.identity.app import scim_groups

    group_id = f"eng{uuid.uuid4().hex[:8]}"
    row = scim_groups.group_row(
        org, group_id, display_name="Engineering", external_id="", members=list(members)
    )
    await scim_groups._write(row, event="scim.group_created", actor="scim")
    return f"group:{group_id}"


@dataclass(frozen=True)
class Tree:
    top: str
    mid: str
    leaf: str
    # The people who read `leaf`, at which its source is acknowledged.
    readers: int


async def _tree(w: Wide) -> Tree:
    tag = uuid.uuid4().hex[:6]
    top, mid, leaf = f"col-top-{tag}", f"col-mid-{tag}", f"col-leaf-{tag}"
    await w.ok(w.admin, "collection.create", {"namespace": top})
    await w.ok(w.admin, "collection.create", {"namespace": mid, "parent": top})
    await w.ok(w.admin, "collection.create", {"namespace": leaf, "parent": mid})
    return Tree(top, mid, leaf, await _acknowledged(w.org, leaf))


def _listed(renewals: list[dict[str, Any]]) -> list[tuple[str, str, int, int]]:
    return [
        (r["namespace"], r["name"], r["reader_count"], r["reader_count_after"]) for r in renewals
    ]


async def _previewed(
    w: Wide, op: str, body: dict[str, Any], at: str, counts: tuple[int, int]
) -> dict[str, Any]:
    """`op` refused `acknowledgement_stale` without its hash, naming the source of `at`,
    then its dry run listing that source with `counts`: the dry run's answer."""
    detail = await w.refused(op, body, "acknowledgement_stale")
    assert detail["sources"] == [f"{at}/{NAME}"]
    dry = await w.ok(w.admin, op, {**body, "dry_run": True})
    renewal = dry["renewal"]
    assert _listed(renewal["renewals"]) == [(at, NAME, *counts)]
    assert renewal["renewals_truncated"] is False
    # A renewal acknowledges the count: the answer carries no root title of the upstream.
    assert "exposure" not in renewal["renewals"][0]
    assert len(renewal["preview_sha256"]) == 64
    held = await _stored(w.org, at)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (counts[0], "")
    return dry


async def _confirmed(
    w: Wide, op: str, body: dict[str, Any], dry: dict[str, Any], at: str, after: int
) -> dict[str, Any]:
    """`op` sent with its dry run's hash: renewed, the source of `at` storing `after` and
    never stamped due."""
    done = await w.ok(w.admin, op, {**body, "preview_sha256": dry["renewal"]["preview_sha256"]})
    assert done["renewal"] is None and done["renewed_truncated"] is False
    assert [(r["namespace"], r["name"], r["reader_count_after"]) for r in done["renewed"]] == [
        (at, NAME, after)
    ]
    held = await _stored(w.org, at)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (after, "")
    return done


async def test_a_grant_that_adds_a_reader_renews_the_acknowledgement_with_its_pair(
    wide: Wide,
) -> None:
    """Fails when a grant on the source's collection, the one above it or the one above
    that adds people past the acknowledged count without the pair, when its dry run grants
    anything or lists the source otherwise, when the confirm does not store the new count,
    when a grant that adds no one is asked for a pair, or when the source card's Renew
    does not name the source's item and the readers it has now."""
    w = wide
    t = await _tree(w)
    n = t.readers

    dee = {"namespace": t.leaf, "subject": "dee", "role": "viewer"}
    dry = await _previewed(w, "grants.create", dee, t.leaf, (n, n + 1))
    assert (dry["granted"], dry["granted_at"]) == (False, None)
    assert await _grant_of(w.org, t.leaf, "dee") is None
    done = await _confirmed(w, "grants.create", dee, dry, t.leaf, n + 1)
    assert done["granted"] is True and done["granted_at"]
    assert (await _grant_of(w.org, t.leaf, "dee")).role == "viewer"
    # The same grant again adds no one.
    again = await w.ok(w.admin, "grants.create", dee)
    assert (again["renewal"], again["renewed"]) == (None, [])

    eli = {"namespace": t.mid, "subject": "eli", "role": "viewer"}
    dry = await _previewed(w, "grants.create", eli, t.leaf, (n + 1, n + 2))
    await _confirmed(w, "grants.create", eli, dry, t.leaf, n + 2)

    group = await _group(w.org, "user:eve", "user:fay")
    engineers = {"namespace": t.top, "subject": group, "role": "viewer"}
    dry = await _previewed(w, "grants.create", engineers, t.leaf, (n + 2, n + 4))
    await _confirmed(w, "grants.create", engineers, dry, t.leaf, n + 4)

    card = {"namespace": t.leaf, "name": NAME}
    shown = await w.ok(w.admin, "knowledge.source.update", {**card, "dry_run": True})
    assert [root["id"] for root in shown["exposure"]["roots"]] == [ITEM]
    assert shown["reader_count"] == n + 4
    await w.ok(
        w.admin, "knowledge.source.update", {**card, "collection_wide_ack": shown["ack_hash"]}
    )
    held = await _stored(w.org, t.leaf)
    assert held.collection_wide_ack["reader_count"] == n + 4
    assert held.collection_wide_ack["preview_sha256"] == shown["ack_hash"]


async def test_a_confirm_after_another_grant_moved_the_count_is_refused(wide: Wide) -> None:
    """Fails when a confirm whose dry run counted readers another grant has since added
    to grants under the old count instead of answering `preview_changed`."""
    w = wide
    t = await _tree(w)
    n = t.readers
    gil = {"namespace": t.mid, "subject": "gil", "role": "viewer"}
    first = await _previewed(w, "grants.create", gil, t.leaf, (n, n + 1))

    hal = {"namespace": t.leaf, "subject": "hal", "role": "viewer"}
    dry = await _previewed(w, "grants.create", hal, t.leaf, (n, n + 1))
    await _confirmed(w, "grants.create", hal, dry, t.leaf, n + 1)

    stale = {**gil, "preview_sha256": first["renewal"]["preview_sha256"]}
    await w.refused("grants.create", stale, "preview_changed")
    assert await _grant_of(w.org, t.mid, "gil") is None
    dry = await _previewed(w, "grants.create", gil, t.leaf, (n + 1, n + 2))
    await _confirmed(w, "grants.create", gil, dry, t.leaf, n + 2)


async def test_the_same_grant_over_mcp_is_refused_with_its_hash(wide: Wide) -> None:
    """Fails when a grant that adds a reader past the acknowledgement lands over MCP,
    where no person confirms it, even with the hash of its dry run."""
    w = wide
    t = await _tree(w)
    ian = {"namespace": t.mid, "subject": "ian", "role": "viewer"}
    dry = await _previewed(w, "grants.create", ian, t.leaf, (t.readers, t.readers + 1))

    sent = {**ian, "preview_sha256": dry["renewal"]["preview_sha256"]}
    result = await w.mcp(w.admin, "grants.create", sent)
    assert result.get("isError") is True, result
    refusal = result["structuredContent"]
    assert (refusal["code"], refusal["reason"]) == ("PRECONDITION_FAILED", "acknowledgement_stale")
    assert refusal["sources"] == [f"{t.leaf}/{NAME}"]
    assert await _grant_of(w.org, t.mid, "ian") is None
    held = await _stored(w.org, t.leaf)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (t.readers, "")


async def _opened(w: Wide, namespace: str) -> None:
    """`namespace` granted to `public` through its dry run and confirm, renewing nothing,
    once the org's public grants are on."""
    await w.ok(w.admin, "org.set_public_grants", {"enabled": True, "reason": "test"})
    public = {"namespace": namespace, "subject": "public", "role": "viewer"}
    preview = (await w.ok(w.admin, "grants.create", {**public, "dry_run": True}))["preview"]
    sent = {**public, "preview_sha256": preview["preview_sha256"]}
    opened = await w.ok(w.admin, "grants.create", sent)
    assert opened["granted"] is True and opened["renewed"] == []


async def _named_public(w: Wide, namespace: str) -> bool:
    """Whether the list of `namespace` names a `public` grant in its source's rule."""
    listed = await w.ok(w.admin, "knowledge.source.list", {"namespace": namespace})
    [rule] = [s["access_rule"] for s in listed["sources"] if s["name"] == NAME]
    return bool(rule["public_grant"])


async def test_a_public_grant_takes_no_renewal_and_a_later_grant_over_it_none(
    wide: Wide,
) -> None:
    """Fails when the confirm of a `public` grant on the source's collection renews or
    stamps it, or when a later grant above that collection, whose reach no count states
    any more, is asked for the pair."""
    w = wide
    t = await _tree(w)
    await _opened(w, t.leaf)
    held = await _stored(w.org, t.leaf)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (t.readers, "")
    assert await _named_public(w, t.leaf)

    group = await _group(w.org, "user:eve", "user:fay")
    engineers = {"namespace": t.top, "subject": group, "role": "viewer"}
    later = await w.ok(w.admin, "grants.create", engineers)
    assert later["granted"] is True and (later["renewal"], later["renewed"]) == (None, [])
    held = await _stored(w.org, t.leaf)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (t.readers, "")


async def test_a_public_grant_above_the_source_leaves_a_grant_that_adds_a_reader_stale(
    wide: Wide,
) -> None:
    """Fails when a `public` grant on a collection above the source counts as opening the
    source's own collection: a public grant opens only the collection it names, so a grant
    that adds a reader to the source's collection still takes the pair."""
    w = wide
    t = await _tree(w)
    await _opened(w, t.mid)
    jo = {"namespace": t.leaf, "subject": "jo", "role": "viewer"}
    dry = await _previewed(w, "grants.create", jo, t.leaf, (t.readers, t.readers + 1))
    await _confirmed(w, "grants.create", jo, dry, t.leaf, t.readers + 1)
    assert not await _named_public(w, t.leaf)


async def test_an_invitation_of_someone_in_the_org_takes_the_pair(wide: Wide) -> None:
    """Fails when an invitation that grants a person in the org at once adds a reader
    without the pair, when its dry run grants or emails anything or answers otherwise
    than the grant, or when its confirm leaves the source due."""
    w = wide
    t = await _tree(w)
    n = t.readers
    elsewhere = f"col-else-{uuid.uuid4().hex[:6]}"
    await w.ok(w.admin, "collection.create", {"namespace": elsewhere})
    await w.ok(
        w.admin, "grants.create", {"namespace": elsewhere, "subject": "dee", "role": "viewer"}
    )

    invite = {"namespace": t.top, "to": "dee", "role": "viewer"}
    dry = await _previewed(w, "grants.invite", invite, t.leaf, (n, n + 1))
    assert (dry["outcome"], dry["subject"], dry["emailed"], dry["invite_id"]) == (
        "granted",
        "dee",
        False,
        "",
    )
    assert await _grant_of(w.org, t.top, "dee") is None
    done = await _confirmed(w, "grants.invite", invite, dry, t.leaf, n + 1)
    assert (done["outcome"], done["subject"]) == ("granted", "dee")
    assert (await _grant_of(w.org, t.top, "dee")).role == "viewer"


async def test_a_join_that_would_add_a_reader_waits_for_an_admin_who_renews_with_the_approval(
    wide: Wide, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On an ordinary namespace any member may join: fails when a join that would add a
    reader past the acknowledgement grants at once rather than filing a request its
    admins are told of, when the approval lands without the pair or its dry run decides
    anything, when a reject or the approval of an elevation of someone who reads already
    is asked for one, or when a join that adds none past the count waits."""
    import server.identity.app.namespace_membership as membership

    told: list[dict[str, Any]] = []

    async def tell_admins(*_: Any, **kw: Any) -> None:
        told.append(kw)

    monkeypatch.setattr(membership, "tell_admins", tell_admins)
    w = wide
    team = f"team-{uuid.uuid4().hex[:6]}"
    await w.ok(
        w.admin,
        "namespace.register",
        {"namespace": team, "owner_email": "ana", "join_policy": "open"},
    )
    n = await _acknowledged(w.org, team)

    gus = w.person("gus", "viewer", "writer")
    asked = await w.ok(gus, "namespace.join", {"namespace": team, "role": "viewer"})
    assert (asked["joined"], asked["status"]) == (False, "pending")
    assert [t["requester"] for t in told] == ["gus"]
    assert (await _grant_of(w.org, team, "gus")).status == "pending"

    approve = {"namespace": team, "subject": "gus"}
    dry = await _previewed(w, "grants.approve", approve, team, (n, n + 1))
    assert (dry["decision"], dry["role"]) == ("approve", "viewer") and dry["decided_at"]
    assert (await _grant_of(w.org, team, "gus")).status == "pending"
    done = await _confirmed(w, "grants.approve", approve, dry, team, n + 1)
    assert (done["decision"], done["role"]) == ("approve", "viewer")
    assert (await _grant_of(w.org, team, "gus")).status in ("active", "")

    # Asking for more: gus reads already, so the approval adds no one.
    more = await w.ok(gus, "namespace.join", {"namespace": team, "role": "writer"})
    assert more["status"] == "pending"
    raised = await w.ok(w.admin, "grants.approve", approve)
    assert (raised["role"], raised["renewal"], raised["renewed"]) == ("writer", None, [])

    hal = w.person("hal", "viewer")
    assert (await w.ok(hal, "namespace.join", {"namespace": team, "role": "viewer"}))[
        "status"
    ] == "pending"
    rejected = await w.ok(
        w.admin, "grants.approve", {**approve, "subject": "hal", "decision": "reject"}
    )
    assert (rejected["decision"], rejected["renewed"]) == ("reject", [])
    held = await _stored(w.org, team)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (n + 1, "")

    await _recounted(w.org, team, 100)
    ivy = w.person("ivy", "viewer")
    joined = await w.ok(ivy, "namespace.join", {"namespace": team, "role": "viewer"})
    assert (joined["joined"], joined["status"]) == (True, "active")
    assert "ivy" not in [t["requester"] for t in told]
    assert (await _stored(w.org, team)).ack_due_at == ""


async def _recounted(org: str, namespace: str, readers: int) -> None:
    """The source of `namespace` acknowledged at `readers`, as it stands otherwise."""
    from server.knowledge.domain import exposure
    from server.knowledge.store import sources

    held = await _stored(org, namespace)
    ack = {**held.collection_wide_ack, "reader_count": readers}
    await sources.insert_assigned_source(exposure.with_ack(held, ack=ack))


# -- the writes that stamp: an accepted invitation, an adoption, a restore, an agent share


async def _invited(w: Wide, namespace: str, email: str) -> str:
    """An invitation link to `email` on `namespace`, made by the admin: its secret."""
    made = await w.ok(
        w.admin, "grants.invite", {"namespace": namespace, "to": email, "role": "viewer"}
    )
    assert made["outcome"] == "invited", made
    return parse_qs(urlsplit(made["link_path"]).fragment)["invite"][0]


async def test_an_invitation_accepted_on_an_ancestor_stamps_the_source_and_renew_counts_it(
    wide: Wide,
) -> None:
    """Fails when an invitation link accepted on a collection above the source adds a
    reader past its acknowledgement with no due stamp, when the acceptance names a renewal
    its accepter cannot make, or when the source card's Renew then leaves the accepter out
    of the count it stores."""
    w = wide
    t = await _tree(w)
    n = t.readers
    secret = await _invited(w, t.top, "robin@example.com")
    robin = w.person("robin", "viewer")
    accepted = await w.ok(robin, "grants.accept_invite", {"namespace": t.top, "secret": secret})
    assert set(accepted) == {"namespace", "role", "kind"} and accepted["role"] == "viewer"
    assert (await _grant_of(w.org, t.top, "robin")).role == "viewer"
    held = await _stored(w.org, t.leaf)
    assert held.collection_wide_ack["reader_count"] == n and held.ack_due_at

    card = {"namespace": t.leaf, "name": NAME}
    shown = await w.ok(w.admin, "knowledge.source.update", {**card, "dry_run": True})
    assert shown["reader_count"] == n + 1 and not shown.get("paths")
    await w.ok(
        w.admin, "knowledge.source.update", {**card, "collection_wide_ack": shown["ack_hash"]}
    )
    held = await _stored(w.org, t.leaf)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (n + 1, "")


async def test_adopting_a_namespace_stamps_the_source_its_new_admin_widens(wide: Wide) -> None:
    """Fails when the adoption of a namespace whose last admin left adds its new admin as
    a reader of an acknowledged source without stamping it due."""
    from server.identity.app import grants

    w = wide
    team = f"team-{uuid.uuid4().hex[:6]}"
    n = await _acknowledged(w.org, team)
    assert await grants.adopt_namespace(w.org, team, "kai", actor="ops") is not None
    held = await _stored(w.org, team)
    assert held.collection_wide_ack["reader_count"] == n and held.ack_due_at


async def test_a_restore_whose_snapshot_grants_a_new_person_stamps_the_source(
    wide: Wide,
) -> None:
    """Fails when a `namespace.restore` writes a snapshot's grant to a person who did not
    read the target, past its source's acknowledgement, without stamping the source."""
    w = wide
    team = f"team-{uuid.uuid4().hex[:6]}"
    await w.ok(w.admin, "namespace.register", {"namespace": team, "owner_email": "ana"})
    n = await _acknowledged(w.org, team)
    payload = {
        "snapshot_id": str(uuid.uuid4()),
        "org": w.org,
        "source_namespace": f"elsewhere-{uuid.uuid4().hex[:6]}",
        "created_at": "2026-12-01T09:30:00Z",
        "memory_count": 0,
        "type_count": 0,
        "grant_count": 1,
        "audit_tail_count": 0,
        "include_embeddings": False,
        "memories": [],
        "types": [],
        "grants": [{"subject": "lee", "role": "viewer", "granted_by": "ops"}],
        "audit_tail": [],
    }
    await w.ok(w.admin, "namespace.restore", {"target_namespace": team, "payload": payload})
    assert (await _grant_of(w.org, team, "lee")).role == "viewer"
    held = await _stored(w.org, team)
    assert held.collection_wide_ack["reader_count"] == n and held.ack_due_at


async def test_an_agent_share_stamps_nothing(wide: Wide) -> None:
    """Fails when an agent's share of its namespace, which adds no person, stamps an
    acknowledged source there due."""
    from server.auth import agents, machines
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.identity.api.models_grants import GrantsShareAgentInput
    from server.identity.app import agent_shares
    from server.knowledge.domain import exposure
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    w = wide
    trust: Any = {
        "name": f"fleet{uuid.uuid4().hex[:6]}",
        "org": w.org,
        "ns_roles": [],
        "public_keys": "",
        "issuer": "https://issuer.example",
        "audience": "loom",
        "claims": {"tenant_id": "t1"},
        "agent_claim": "agent_id",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1000,
        "max_access_token_s": machines.TOKEN_TTL,
        "platform_admin": False,
    }
    await machines.save(trust, by="it", active=True)
    home = await agents.ensure_namespace(trust, "a1")
    shown = exposure.stored_exposure(exposure.item_roots([{"id": "f1"}]), counted=0)
    native = KnowledgeSource(
        org=w.org,
        namespace=home,
        name=NAME,
        kind="gdrive",
        source_id=str(uuid.uuid4()),
        config={"folder_ids": ["f1"]},
        items=[{"type": "folder", "id": "f1", "name": "Team"}],
        credential_mode="shared",
    )
    ack = exposure.ack_record("2026-12-01T09:30:00Z", 0, "c" * 64, shown)
    await sources.insert_source(exposure.with_ack(native, ack=ack))
    set_current_auth(
        AuthInfo(
            subject=agents.subject(trust["name"], "a1"),
            org=w.org,
            namespaces=(home,),
            roles=(),
            is_service_account=True,
            ns_roles=((home, "writer"),),
        )
    )
    try:
        await agent_shares.handle_grants_share_agent(
            GrantsShareAgentInput(org=w.org, namespace=home, grantee="a2")
        )
    finally:
        set_current_auth(None)
    held = await _stored(w.org, home)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (0, "")


async def test_a_confirm_and_an_accepted_invitation_landing_together_stamp_the_source(
    wide: Wide, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirm renews the source for dee's grant while robin accepts an invitation above
    it; both pass their first check before either writes. Fails when neither check after a
    write counts the other's reader: the source would stay acknowledged at one reader
    fewer than read it, with no due stamp."""
    from server.identity.app import grants

    w = wide
    t = await _tree(w)
    n = t.readers
    secret = await _invited(w, t.top, "robin@example.com")
    dee = {"namespace": t.leaf, "subject": "dee", "role": "viewer"}
    dry = await _previewed(w, "grants.create", dee, t.leaf, (n, n + 1))

    write = grants._create_grant
    arrived = {"dee": asyncio.Event(), "robin": asyncio.Event()}
    go = asyncio.Event()

    async def paused(input: Any, *args: Any, **kw: Any) -> Any:
        arrived[input.subject].set()
        await go.wait()
        return await write(input, *args, **kw)

    monkeypatch.setattr(grants, "_create_grant", paused)
    sent = {**dee, "preview_sha256": dry["renewal"]["preview_sha256"]}
    confirm = asyncio.create_task(w.post(w.admin, "grants.create", sent))
    await asyncio.wait_for(arrived["dee"].wait(), 30)
    robin = w.person("robin", "viewer")
    body = {"namespace": t.top, "secret": secret}
    accept = asyncio.create_task(w.post(robin, "grants.accept_invite", body))
    await asyncio.wait_for(arrived["robin"].wait(), 30)
    # Both first checks ran: the renewal stored dee's count, which robin's did not pass.
    held = await _stored(w.org, t.leaf)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (n + 1, "")
    go.set()
    for answer in await asyncio.wait_for(asyncio.gather(confirm, accept), 60):
        assert answer.status_code == 200, answer.text[:400]
    held = await _stored(w.org, t.leaf)
    assert held.collection_wide_ack["reader_count"] == n + 1 and held.ack_due_at


# -- the Who reads offers


async def test_a_worker_sources_preview_offers_its_paths_and_an_update_takes_no_access(
    wide: Wide,
) -> None:
    """Fails when a worker source's assignment preview answers no Who reads offers or no
    hash for the collection-wide one, when the assignment sent with that hash stores no
    acknowledgement, or when an update that sends `access` changes the source's path
    instead of naming the field in `ignored_args`."""
    w = wide
    team = f"team-{uuid.uuid4().hex[:6]}"
    await w.ok(w.admin, "namespace.register", {"namespace": team, "owner_email": "ana"})
    readers = await _acknowledged(w.org, team)
    name = "wiki-notes"
    assignment = {
        "namespace": team,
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
    offers = {p["access"]: p["needs_ack"] for p in previewed["paths"]}
    assert offers["namespace"] is True and set(offers) <= {"namespace", "mirrored"}
    assert offers.get("mirrored", False) is False
    assert previewed["reader_count"] == readers and len(previewed["ack_hash"]) == 64
    sent = {**assignment, "collection_wide_ack": previewed["ack_hash"]}
    assigned = await w.ok(w.admin, "knowledge.source.worker_assign", sent)
    # The one setting applied is the default that keeps mining off.
    assert [(a["field"], a["served"]) for a in assigned["applied"]] == [("mine_decisions", False)]
    held = await _stored(w.org, team, name)
    assert (held.collection_wide_ack["reader_count"], held.ack_due_at) == (readers, "")

    # `access` is no field of an update, whatever it sends beside: the source stays paused.
    card = {"namespace": team, "name": name, "paused": True, "access": "mirrored"}
    changed = await w.ok(w.admin, "knowledge.source.update", card)
    assert "access" in changed["ignored_args"]
    assert (await _stored(w.org, team, name)).access == "namespace"
