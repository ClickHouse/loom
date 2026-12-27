"""A source's link profile against a ClickHouse server, through the profile and link
writer calls in this process (`tests/integration/_in_process.py`), with the namespace's
own relation registry: a profile change needs a namespace admin and audits each rule's
id, hash and length and never its text, and an unchanged one audits nothing; a refused
profile on an add stores no source and no rule row; a ticket that cites a change's
address in two forms stores one link, which a search hit's `expand.links` serves once; a
link to an item's old address reads, through `knowledge.get` with `links`, as the item
at its new address with `moved_from`; a move writes `moved` aliases with the old copy's
identity and a pending record, so the source's removal retracts them before the item is
written; a user's erasure leaves no link, end or alias row of the person; a speaker
erasure, run by the server under test, leaves no row of any version of a link only the
removed speaker's turn stated, while the other speaker's link stays live; and a mirrored
source's preview, run by the server under test for a namespace admin, previews the copy
the admin's access list names and tells nothing of the one it does not, writing nothing;
of 430 copies it samples the 200 the admin's listing of the source shows them and tells
nothing of the other 230; sent again with its idempotency key once the copy's access
list names someone else, it runs again and lists nothing; and on a server that does not
enforce auth it lists neither copy.

A defect these fail on: a statement of `source_rules.profile_rows` that ClickHouse
refuses or that misses a live row; an audit row that holds a template or a principal;
a refused add that stores the source first; a stated link keyed by the form its text
holds; a moved alias the read path does not resolve to the new address; a moved alias
without the item's user, or one no record names; a person end the
user's erasure misses; a speaker rewrite that keeps a removed turn's link, or a purge
that leaves its tombstone or an older version below the rewritten head; a preview that
lists, counts or names a copy the caller may not read, or that writes a row; a preview
of a mirrored source that samples other copies than its caller's listing of the source
selects first; a dry run's answer kept for its idempotency key. The ops' other wire
cases are the unit tests' (`test_source_profile.py`), with the stores stubbed. Skips
without LOOM_CH_HOST; the speaker erasure and the mirrored previews also without
LOOM_BASE_URL; the three previews that list a copy on a server that does not enforce
auth, and the one that lists none on a server that does."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from itertools import batched
from typing import Any
from uuid import uuid4

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.erasure.store import census, steps_item_links
from server.knowledge.api.models_knowledge import KnowledgeGetInput
from server.knowledge.api.models_links import ExpandLinks, ExpandRequest, LinkedItem, LinksRequest
from server.knowledge.api.models_sources import KnowledgeSourceAddInput
from server.knowledge.app import (
    item_links_read,
    item_links_write,
    links_expand,
    source_profile,
    sources,
)
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.document_reads import handle_knowledge_get
from server.knowledge.domain.access_list import AccessList, to_json
from server.knowledge.domain.addresses import canonical, person_address
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.source_profile import SourceProfile, merge
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, mirror_uri
from server.knowledge.store import item_links as store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.operations.base import Role
from tests.integration import _mirrored_copy, _speakers
from tests.integration._consolidation import process_stores
from tests.integration._eventually import wait_until
from tests.integration._in_process import run, stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import auth_on, unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "tickets"
CHANGE = "https://code.example.com/acme/app/changes/9"
FIXED_BY = {
    "id": "fixed_by",
    "field": "fixed_by",
    "relation": "fixed_by",
    "template": "https://code.example.com/acme/app/changes/{value}",
}
TRUSTED = {"id": "own_fields", "author": "Ada@Example.com"}
ASSIGNEE = {"id": "assignee", "field": "assignee", "relation": "mentions", "to": "person"}
LINK_TABLES = (
    "loom.item_links",
    "loom.item_link_ends",
    "loom.address_aliases",
    "loom.address_alias_owners",
)
# The columns of each link table that hold an address its row names.
ADDRESS_COLUMNS = {
    "loom.item_links": ("from_address", "to_address"),
    "loom.item_link_ends": ("end_address", "other_address"),
    "loom.address_aliases": ("canonical_address", "alias_address"),
    "loom.address_alias_owners": ("canonical_address", "alias_address"),
}
ADA = Participant("Ada Park", "ada@acme.test", "zoom-ada")
BO = Participant("Bo Lind", "bo@acme.test", "zoom-bo")
PLAN = "https://docs.example.com/acme/plan"
NOTES = "https://docs.example.com/acme/notes"


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    yield


def _caller(org: str, subject: str, role: Role) -> AuthInfo:
    return AuthInfo(
        subject=subject, org=org, namespaces=(NS,), roles=(role,), is_service_account=True
    )


async def _as[T](caller: AuthInfo, call: Callable[[], Awaitable[T]]) -> T:
    """`call()` awaited as `caller`."""
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


def _rows(ch_client: Any, sql: str, **params: Any) -> list[dict[str, Any]]:
    return list(ch_client.query(sql, parameters=params).named_results())


def _rule_rows(ch_client: Any, org: str, name: str = NAME) -> list[dict[str, Any]]:
    return _rows(
        ch_client,
        "SELECT kind, rule_id, value, state FROM loom.knowledge_source_rules FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND source_name = {name:String}",
        org=org,
        ns=NS,
        name=name,
    )


def _audits(ch_client: Any, org: str) -> list[dict[str, Any]]:
    return _rows(
        ch_client,
        "SELECT actor, subject FROM loom.audit_log WHERE org = {org:String} "
        "AND event_type = 'knowledge.source.profile_changed'",
        org=org,
    )


def _item(org: str, uri: str, content: str, *, user_id: str, **metadata: Any) -> WriteContext:
    """A stored copy of the `tickets` source, as its sync wrote it for `user_id`."""
    row = DocumentRow(
        org=org,
        namespace=NS,
        source_uri=uri,
        doc_id=f"id:{uri}",
        title="Ticket",
        content=content,
        tags=[f"source:{NAME}"],
        metadata=json.dumps(metadata),
        version=1,
        ingested_at=naive_utc_now_ms(),
        actor=SYNC_WORKER_ACTOR,
        source_class="imported",
        revision=1,
        content_sha256=f"sha:{uri}",
        agent="sync",
        user_id=user_id,
        session_id="s1",
    )
    return WriteContext(org, NS, uri, "test", SYNC_WORKER_ACTOR, None, row)


async def _source(ch_client: Any, org: str) -> KnowledgeSource:
    seed_source(ch_client, org, NS, NAME)
    src = await sources_store.get_source(org, NS, NAME)
    assert src is not None
    return src


async def _stored(org: str, uri: str, content: str, *, synced: bool = True) -> WriteContext:
    """`uri` stored in NS with `content` for Ada, as the source's sync writes it when
    `synced`, and the write its links are derived from."""
    tags = (f"source:{NAME}",) if synced else ()
    await document(
        org,
        NS,
        uri,
        content,
        title="Item",
        tags=tags,
        actor=SYNC_WORKER_ACTOR,
        source_class="imported",
        user_id="ada@example.com",
    )
    return _item(org, uri, content, user_id="ada@example.com")


def _reader(org: str) -> AuthInfo:
    return _caller(org, "bo@example.com", Role.VIEWER)


async def _expanded(org: str, uri: str) -> list[LinkedItem]:
    """The linked items a search answer serves under a hit on `uri` with
    `expand: {links: {authority: "all"}}`: the expansion it runs once its hits are
    ranked."""

    async def reads() -> tuple[str, ...]:
        return (NS,)

    expanding = await links_expand.prepare(
        org,
        NS,
        ExpandRequest(links=ExpandLinks(authority="all")),
        op="knowledge.search",
        reads=reads,
    )
    hit: dict[str, Any] = {"namespace": NS, "source_uri": uri}
    leg = await links_expand.decorate(org, NS, expanding, [hit], op="knowledge.search")
    assert leg is not None and leg.state == "searched", leg
    return list(hit.get("linked") or [])


async def test_profile_change_needs_namespace_admin_and_is_audited(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("profile-admin")
    sent = SourceProfile.model_validate({"links": [FIXED_BY], "trust": [TRUSTED]})
    async with stores():
        src = await _source(ch_client, org)
        with pytest.raises(AuthInsufficientError):
            await _as(
                _caller(org, "bo@example.com", Role.WRITER),
                lambda: source_profile.apply(src, sent),
            )
        assert _rule_rows(ch_client, org) == [] and _audits(ch_client, org) == []
        admin = _caller(org, "ops@example.com", Role.ADMIN)
        answer = await _as(admin, lambda: source_profile.apply(src, sent))
        again = await _as(admin, lambda: source_profile.apply(src, sent))
        stored = await source_profile.read(src)
    assert (answer.profile_version, answer.changed) == (1, True)
    assert (again.profile_version, again.changed) == (1, False)
    assert stored.profile == merge(SourceProfile(), sent)
    rows = _rule_rows(ch_client, org)
    assert sorted((r["kind"], r["rule_id"], r["state"]) for r in rows) == [
        ("profile", "p_profile", "active"),
        ("trust", "p_trust_own_fields", "active"),
    ]
    (audit,) = _audits(ch_client, org)
    assert "ops@example.com" in audit["actor"]
    subject = json.loads(audit["subject"])
    assert subject["profile_version"] == 1 and subject["before"][-1]["id"] == "switches"
    assert {(s["kind"], s["id"]) for s in subject["after"]} >= {
        ("links", "fixed_by"),
        ("trust", "own_fields"),
    }
    assert all({"sha256", "length", "version"} <= set(s) for s in subject["after"])
    assert "changes/{value}" not in audit["subject"] and "example.com" not in audit["subject"]


async def test_a_refused_add_profile_stores_no_source(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    org = unique_org("profile-add")

    def adding(**profile: Any) -> KnowledgeSourceAddInput:
        return KnowledgeSourceAddInput.model_validate(
            {"org": org, "namespace": NS, "name": NAME, "kind": "gdrive", "profile": profile}
        )

    async def closed() -> bool:
        return False

    writer = _caller(org, "bo@example.com", Role.WRITER)
    admin = _caller(org, "ops@example.com", Role.ADMIN)
    async with stores():
        with pytest.raises(AuthInsufficientError):
            await _as(writer, lambda: sources.handle_knowledge_source_add(adding(links=[FIXED_BY])))
        with pytest.raises(ValidationError) as unknown:
            await _as(
                admin,
                lambda: sources.handle_knowledge_source_add(
                    adding(links=[{**FIXED_BY, "relation": "fixxes"}])
                ),
            )
        monkeypatch.setattr(item_links_write, "links_open", closed)
        with pytest.raises(OverloadedError) as gated:
            await _as(admin, lambda: sources.handle_knowledge_source_add(adding(links=[FIXED_BY])))
        assert await sources_store.get_source(org, NS, NAME) is None
    assert unknown.value.extra["reason"] == "relation_unknown"
    assert gated.value.extra["reason"] == "rollout_incomplete"
    assert _rule_rows(ch_client, org) == []


async def test_ticket_citing_a_change_reads_one_link_on_expansion(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("profile-stated")
    ticket = "https://tracker.example.com/acme/41"
    text = f"Fixed by {CHANGE}. The review is at {CHANGE}/ too."
    async with stores():
        await _source(ch_client, org)
        await _stored(org, CHANGE, "Fix the retry.", synced=False)
        await item_links_write.on_wave([await _stored(org, ticket, text)])
        owned = (await store.live_owned(org, NS, [ticket]))[ticket]
        records = await store.derivation_records(org, NS, [ticket])
        linked = await _as(_reader(org), lambda: _expanded(org, ticket))
    live = [r for r in owned.values() if not r.removed]
    assert [(r.asserter, r.relation, r.to_address) for r in live] == [
        ("stated:text", "references", canonical(CHANGE))
    ]
    assert records[ticket].state == "current"
    assert records[ticket].profile_digest.startswith("links=")
    assert [(i.node.address, i.edge.relation, i.edge.authority) for i in linked] == [
        (canonical(CHANGE), "references", "lead")
    ]


async def test_link_to_old_address_resolves_to_moved_item(ch_client: Any, gate_open: None) -> None:
    """A ticket links to a page at its old address. The page moves upstream: the sync
    records the move, then writes the page at its new address. The ticket's link reads
    as the page at its new address, naming the address the link holds as `moved_from`."""
    org = unique_org("profile-moved")
    old, new = "https://docs.example.com/acme/spec", "https://docs.example.com/acme/specs/v2"
    ticket = "https://tracker.example.com/acme/41"
    async with stores():
        src = await _source(ch_client, org)
        await _stored(org, old, "The spec.")
        await item_links_write.on_wave([await _stored(org, ticket, f"Built to {old}.")])
        await item_links_write.record_move(src, old, new)
        await item_links_write.on_wave([await _stored(org, new, "The spec.")])
        got = await _as(
            _reader(org),
            lambda: handle_knowledge_get(
                KnowledgeGetInput(
                    org=org, namespace=NS, source_uri=ticket, links=LinksRequest(authority="all")
                )
            ),
        )
    assert got.graph is not None
    assert [(n.address, n.moved_from, n.state) for n in got.graph.nodes[1:]] == [(new, old, "live")]
    assert [(e.from_, e.to, e.relation) for e in got.graph.edges] == [(ticket, new, "references")]


async def test_a_move_writes_aliases_a_removal_retracts_before_the_item_is_written(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("profile-move")
    old, new = "https://tracker.example.com/acme/41", "https://tracker.example.com/acme/ENG-41"
    async with stores():
        src = await _source(ch_client, org)
        await document(
            org,
            NS,
            old,
            "text",
            title="Ticket",
            tags=(f"source:{NAME}",),
            actor=SYNC_WORKER_ACTOR,
            source_class="imported",
            user_id="ada@example.com",
        )
        await item_links_write.record_move(src, old, new)
        aliases = (await store.live_aliases(org, NS, [new]))[new]
        record = (await store.derivation_records(org, NS, [new]))[new]
        await item_links_write.retract_source(src)
        after = (await store.live_aliases(org, NS, [new]))[new]
    (alias,) = aliases.values()
    assert (alias.alias_address, alias.reason, alias.user_id) == (old, "moved", "ada@example.com")
    assert (record.state, record.source_name) == ("pending", NAME)
    assert [a for a in after.values() if not a.removed] == []


async def test_person_erasure_leaves_zero_link_residue(ch_client: Any, gate_open: None) -> None:
    org = unique_org("profile-person")
    person = "pat@example.com"
    admin = _caller(org, "ops@example.com", Role.ADMIN)
    profile = SourceProfile.model_validate({"person_edges": True, "links": [ASSIGNEE]})
    assigned = "https://tracker.example.com/acme/41"
    written = "https://tracker.example.com/acme/42"
    async with stores():
        src = await _source(ch_client, org)
        await _as(admin, lambda: source_profile.apply(src, profile))
        await item_links_write.on_wave(
            [
                _item(org, assigned, "No address.", user_id="ada@example.com", assignee="Pat"),
                _item(org, written, f"See {CHANGE}.", user_id=person),
            ]
        )
        owned = await store.live_owned(org, NS, [assigned])
        spellings = [person, "pat"]
        before = await census.residue_census(
            org, "user_id", person, contact_keys=[], spellings=spellings
        )
        await steps_item_links.delete_links_by_user(org, spellings)
        await steps_item_links.delete_facets_by_user(org, spellings)
        await steps_item_links.delete_audits_by_user(org, spellings)
        after = await census.residue_census(
            org, "user_id", person, contact_keys=[], spellings=spellings
        )
    assert [r.to_address for r in owned[assigned].values()] == [person_address("Pat")]
    assert {t for t in LINK_TABLES if before.get(t)} == set(LINK_TABLES)
    assert {t: after[t] for t in LINK_TABLES if after.get(t)} == {}


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    answer: dict[str, Any] = r.json()
    return answer


def _speaker_erased(url: str, token: str, org: str, email: str) -> dict[str, Any]:
    """The speaker erasure of `email` in NS, requested from its preview: its status once
    it ended."""
    request = {"org": org, "namespaces": [NS], "identifiers": {"emails": [email]}}
    answer = _post(url, token, "erasure.speaker_preview", request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test"
    )
    started = _post(url, token, "erasure.request", {"org": org, **body})
    status: dict[str, Any] = {}

    def ended() -> bool:
        asked = {"org": org, "erasure_id": started["erasure_id"]}
        status.update(_post(url, token, "erasure.status", asked))
        return status.get("status") in ("completed", "failed", "abandoned")

    # The census waits for writes that read the entries before the suppression step.
    wait_until(ended, max_wait=420, interval=2, description="the speaker saga's end")
    return status


def _naming(ch_client: Any, org: str, address: str) -> dict[str, int]:
    """Per link table, the rows of every version that name `address`."""
    out = {}
    for table, columns in ADDRESS_COLUMNS.items():
        named = " OR ".join(f"{c} = {{address:String}}" for c in columns)
        sql = f"SELECT count() FROM {table} WHERE org = {{org:String}} AND ({named})"
        [(n,)] = ch_client.query(sql, parameters={"org": org, "address": address}).result_rows
        out[table] = n
    return out


def test_speaker_erasure_leaves_no_link_from_removed_turns(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any, gate_open: None
) -> None:
    """A transcript of a source with the default profile, whose removed speaker's turn
    states one URL and whose other speaker's turn states another. The speaker erasure's
    rewrite derives the item again from its rewritten text, and its purge removes every
    version below the new head of the link it no longer states."""
    org = unique_org("profile-speaker")
    weekly = _speakers.source(org, NS, "Weekly planning", "recording")
    lines = [("Ada Park", f"The plan is at {PLAN}."), ("Bo Lind", f"The notes are at {NOTES}.")]

    async def seed() -> str:
        await sources_store.insert_source(weekly)
        return await _speakers.meeting(weekly, "Weekly planning", lines, [ADA, BO])

    async def stated(uri: str) -> list[str]:
        owned = (await store.live_owned(org, NS, [uri]))[uri]
        return sorted(r.to_address for r in owned.values() if not r.removed)

    uri = run(seed)
    assert run(lambda: stated(uri)) == sorted([canonical(PLAN), canonical(NOTES)])
    admin = mint_test_token(org=org, namespaces=[NS], roles=["admin"], subject="ops")
    status = _speaker_erased(control_plane_url, admin, org, ADA.email)
    assert status["status"] == "completed", status
    assert (status["residue_count"], status["turns_removed"]) == (0, 1), status
    assert run(lambda: stated(uri)) == [canonical(NOTES)]
    assert _naming(ch_client, org, canonical(PLAN)) == dict.fromkeys(LINK_TABLES, 0)


def _org_rows(ch_client: Any, table: str, org: str) -> int:
    sql = f"SELECT count() FROM {table} WHERE org = {{org:String}}"
    [(n,)] = ch_client.query(sql, parameters={"org": org}).result_rows
    return int(n)


async def _two_copies(url: str, org: str) -> tuple[_mirrored_copy.MirroredCopy, str]:
    """A mirrored source of `org` with two copies: the access list of the first names
    `ada`, the second's names `bo` and its address, title and text hold the secret word
    returned."""
    secret = f"minutes-{uuid4().hex[:8]}"
    async with process_stores(url):
        copy = await _mirrored_copy.install(
            org, NS, f"The plan is at {PLAN}.", AccessList(owner="ada"), actor=SYNC_WORKER_ACTOR
        )
        await document(
            org,
            copy.mirror,
            mirror_uri(f"gdrive:{secret}", copy.source),
            f"The {secret} are at https://docs.example.com/acme/{secret}.",
            title=secret,
            access_json=to_json(AccessList(owner="bo")),
            tags=("source-id:" + copy.source,),
            actor=SYNC_WORKER_ACTOR,
        )
    return copy, secret


def _previewed(
    url: str, mint_test_token: Callable[..., str], org: str, key: str = ""
) -> httpx.Response:
    """The answer of a profile dry run of the mirrored source, sent by `ada`, a namespace
    admin, with `key` as its idempotency key."""
    admin = mint_test_token(
        org=org,
        namespaces=[NS],
        roles=["admin"],
        subject="ada",
        is_service_account=False,
        session_id=str(uuid4()),
    )
    body = {
        "org": org,
        "namespace": NS,
        "name": "mirrored",
        "profile": {"trust": [{"id": "own", "rule": "text"}]},
        "dry_run": True,
    }
    headers = {"Authorization": f"Bearer {admin}"} | ({"Idempotency-Key": key} if key else {})
    r = httpx.post(f"{url}/v1/knowledge.source.update", json=body, headers=headers, timeout=90)
    assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
    return r


def _nothing_written(ch_client: Any, org: str) -> None:
    assert _rule_rows(ch_client, org, "mirrored") == [] and _audits(ch_client, org) == []
    written = (*LINK_TABLES, "loom.item_derivations")
    assert {t: _org_rows(ch_client, t, org) for t in written} == dict.fromkeys(written, 0)


async def test_preview_writes_nothing_and_hides_unreadable_mirrored_items(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A mirrored source holds two copies: the access list of one names the namespace
    admin who previews, the other's names someone else. The server under test previews
    the first; the second is neither listed nor counted, nothing of it is in the answer,
    and no row is written. A mirrored copy is served only to a signed-in caller, so the
    case needs a server that enforces auth."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org = unique_org("profile-mirror")
    copy, secret = await _two_copies(control_plane_url, org)
    answer = _previewed(control_plane_url, mint_test_token, org).json()
    preview = answer["preview"]
    assert preview["sampled"] == 1, preview
    (item,) = preview["items"]
    assert item["source_uri"] == copy.public_uri
    assert [(a["relation"], a["to"]) for a in item["added"]] == [("references", canonical(PLAN))]
    assert preview["totals"]["added"] == 1 and preview["totals"]["items_changed"] == 1
    assert secret not in json.dumps(answer)
    _nothing_written(ch_client, org)


async def test_a_keyed_preview_sent_again_reads_what_its_caller_may_read_then(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """The preview is sent with an idempotency key and lists the copy the admin's access
    list names. The copy's access list then names someone else, and the same call with the
    same key runs again: it is not a replay, and it lists and tells nothing of the copy.
    Fails when a dry run's answer is kept for its key."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org = unique_org("profile-mirror-key")
    copy, _ = await _two_copies(control_plane_url, org)
    key = str(uuid4())
    first = _previewed(control_plane_url, mint_test_token, org, key)
    assert first.json()["preview"]["sampled"] == 1, first.text[:500]
    # ClickHouse authority; under Postgres the row is in Postgres and the header below is
    # the evidence.
    assert _org_rows(ch_client, "loom.idempotency", org) == 0
    async with process_stores(control_plane_url):
        await _mirrored_copy.set_access(copy, AccessList(owner="bo"))
    again = _previewed(control_plane_url, mint_test_token, org, key)
    assert "X-Idempotent-Replay" not in again.headers
    preview = again.json()["preview"]
    assert preview["sampled"] == 0 and preview["items"] == [], preview
    assert copy.public_uri not in again.text


async def test_a_mirrored_preview_samples_the_copies_its_caller_is_listed(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A mirrored source holds 430 copies, written as its sync writes them: the access
    list of 200 names the namespace admin who previews, that of 230 names someone else and
    their address, title and text hold a secret word. The server under test samples the
    200 copies its caller's listing of the source shows them, lists 50 of them, tells
    nothing of the other 230, and writes no row."""
    if not await auth_on(control_plane_url):
        pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")
    org = unique_org("profile-mirror-listed")
    secret = f"minutes-{uuid4().hex[:8]}"
    async with process_stores(control_plane_url):
        copy = await _mirrored_copy.install(
            org, NS, f"The plan is at {PLAN}.", AccessList(owner="ada"), actor=SYNC_WORKER_ACTOR
        )

        async def mirrored(n: int) -> None:
            hidden = n > 200
            name = f"{secret}-{n}" if hidden else f"item-{n}"
            await document(
                org,
                copy.mirror,
                mirror_uri(f"gdrive:{name}", copy.source),
                f"The notes are at https://docs.example.com/acme/{name}.",
                title=name,
                access_json=to_json(AccessList(owner="bo" if hidden else "ada")),
                tags=("source-id:" + copy.source,),
                actor=SYNC_WORKER_ACTOR,
            )

        for batch in batched(range(2, 431), 25):
            await asyncio.gather(*(mirrored(n) for n in batch))
    answer = _previewed(control_plane_url, mint_test_token, org)
    preview = answer.json()["preview"]
    assert preview["sampled"] == 200, {k: v for k, v in preview.items() if k != "items"}
    assert preview["totals"]["added"] == 200 and preview["totals"]["items_changed"] == 200
    assert len(preview["items"]) == 50 and preview["truncated"]
    assert secret not in answer.text
    _nothing_written(ch_client, org)


async def test_a_mirrored_preview_lists_nothing_where_auth_is_not_enforced(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """A server that does not enforce auth serves a mirrored copy to nobody, so the
    preview of the same two copies lists and counts neither, its answer holds neither
    address nor the secret word, and no row is written."""
    if await auth_on(control_plane_url):
        pytest.skip("needs a server that does not enforce auth (LOOM_AUTH_REQUIRED=false)")
    org = unique_org("profile-mirror-open")
    copy, secret = await _two_copies(control_plane_url, org)
    answer = _previewed(control_plane_url, mint_test_token, org)
    preview = answer.json()["preview"]
    assert preview["sampled"] == 0 and preview["items"] == [], preview
    assert copy.public_uri not in answer.text and secret not in answer.text
    _nothing_written(ch_client, org)
