"""A source's link profile against a ClickHouse server, through the profile and link
writer calls in this process (`tests/integration/_in_process.py`), with the namespace's
own relation registry: a profile change needs a namespace admin and audits each rule's
id, hash and length and never its text, and an unchanged one audits nothing; a refused
profile on an add stores no source and no rule row; a ticket that cites a change's
address in two forms stores one link; a move writes `moved` aliases with the old copy's
identity and a pending record, so the source's removal retracts them before the item is
written; and a user's erasure leaves no link, end or alias row of the person.

A defect these fail on: a statement of `source_rules.profile_rows` that ClickHouse
refuses or that misses a live row; an audit row that holds a template or a principal;
a refused add that stores the source first; a stated link keyed by the form its text
holds; a moved alias without the item's user, or one no record names; a person end the
user's erasure misses. The ops' wire, a speaker's erasure and a mirrored source's
preview are the unit tests' (`test_source_profile.py`, `test_declared_links.py`), with
the stores stubbed. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.datetimes import naive_utc_now_ms
from server.core.errors import AuthInsufficientError, OverloadedError, ValidationError
from server.erasure.store import census, steps_item_links
from server.knowledge.api.models_sources import KnowledgeSourceAddInput
from server.knowledge.app import item_links_write, source_profile, sources
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.domain.addresses import canonical, person_address
from server.knowledge.domain.source_profile import SourceProfile, merge
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import item_links as store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.documents import DocumentRow
from server.operations.base import Role
from tests.integration._in_process import stores
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org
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


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers."""

    async def opened() -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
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


async def test_ticket_citing_a_change_in_two_forms_stores_one_link(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("profile-stated")
    ticket = "https://tracker.example.com/acme/41"
    text = f"Fixed by {CHANGE}. The review is at {CHANGE}/ too."
    async with stores():
        await _source(ch_client, org)
        await item_links_write.on_wave([_item(org, ticket, text, user_id="ada@example.com")])
        owned = (await store.live_owned(org, NS, [ticket]))[ticket]
        records = await store.derivation_records(org, NS, [ticket])
    live = [r for r in owned.values() if not r.removed]
    assert [(r.asserter, r.relation, r.to_address) for r in live] == [
        ("stated:text", "references", canonical(CHANGE))
    ]
    assert records[ticket].state == "current"
    assert records[ticket].profile_digest.startswith("links=")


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
        before = await census.residue_census(org, "user_id", person, spellings=spellings)
        await steps_item_links.delete_links_by_user(org, spellings)
        await steps_item_links.delete_facets_by_user(org, spellings)
        await steps_item_links.delete_audits_by_user(org, spellings)
        after = await census.residue_census(org, "user_id", person, spellings=spellings)
    assert [r.to_address for r in owned[assigned].values()] == [person_address("Pat")]
    assert {t for t in LINK_TABLES if before.get(t)} == set(LINK_TABLES)
    assert {t: after[t] for t in LINK_TABLES if after.get(t)} == {}
