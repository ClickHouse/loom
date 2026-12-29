"""A bot that a namespace administrator enrolled on a per-item source, bound to a group
audience of twelve members, reads under that audience only the copies whose lists admit
every member, the binding's accountable person and the person the bot acts for: on the
server in this process, its real operations, gates and handlers over HTTP, the bot reading
on a token as the bot exchange mints one. A copy whose list leaves out one member or the
accountable person is not served, by fetch, search, list or grep; nor is any copy to the
bot on its own token, to a bot the source does not bind, to the bot once its enrolment is
cleared, under a group past the bounds a binding admits or whose evidence is past the
source's bound, once a refreshed membership adds a member a list leaves out, or once SCIM
deactivates the accountable person, which the collection's worklist then asks its admins
to replace. A binding to a private conversation admits only while the chat source's last
read of its members identified every one of them and their synced list lies within the
group. On an observed source a copy is admitted only while every member and the
accountable person present it with a fresh listing. An admitted read's private receipt
records the group and the digest of its member set. `knowledge.access.explain` with the
audience tells the administrator which of these holds, by code alone; every explain code
is `tests/unit/test_access_explain_audience.py`. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import json
import types
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.knowledge.domain.access_list import AccessList, to_json
from tests.integration import _in_process, _mirrored_copy, _observed_copy
from tests.integration._document_search import post_op
from tests.integration._resources import mirrored_sources_on, unique_org
from tests.integration.fixtures.access import (
    bot_exchange_token,
    sso_account,
    sso_group,
    sso_user,
)

pytestmark = pytest.mark.slow

MEMBERS = 12
EXPLAIN = "knowledge.access.explain"
# Words every copy's text holds and no copy's address or title does.
ASKED = "the team's release dates"
# Every search, list and grep that could serve a copy, each asked by `ASKED`.
PROBES: tuple[tuple[str, dict[str, Any]], ...] = (
    *(
        ("knowledge.search", {"query": ASKED, "search_mode": mode, "include_per_item": True})
        for mode in ("semantic", "lexical", "hybrid")
    ),
    ("knowledge.list", {"include_per_item": True}),
    ("knowledge.grep", {"pattern": "release dates", "include_per_item": True}),
    ("search.query", {"query": ASKED, "include_per_item": True}),
)
# The chat workspace and the private conversation a binding may name.
TEAM_ID, CONVERSATION = "T0TEAM0001", "C0TEAM0001"


@dataclass
class World:
    """An org whose collection `docs` the group `group` (its twelve `members`) reads by a
    grant, holding the per-item source `drive` (mirrored, or observed), which enrols the
    bot `bot` under that group with `lead` accountable; `other`, a bot the source does not
    bind, reads the collection too. The source's copies, by kind, at the addresses in
    `uris`: `all`, whose list names every member and `lead`; `member_left_out`, every
    member but the first and `lead`; `lead_left_out`, every member alone."""

    client: httpx.AsyncClient
    org: str
    docs: str
    group: str
    members: tuple[str, ...]
    lead: str
    bot: str
    other: str
    admin: str
    mirror: str = ""
    source: str = ""
    uris: dict[str, str] = field(default_factory=dict)
    words: dict[str, str] = field(default_factory=dict)

    def lists(self) -> dict[str, tuple[str, ...]]:
        """The addresses each kind of copy's list names."""
        return {
            "all": (*self.members, self.lead),
            "member_left_out": (*self.members[1:], self.lead),
            "lead_left_out": self.members,
        }

    async def reads(
        self,
        bot: str,
        kind: str,
        *,
        audience: str | None = None,
        acting_for: str = "",
        request_id: str = "",
    ) -> bool:
        """Whether `bot`, on its own token, fetches the copy of `kind`, under `audience`
        (the world's group by default; '' for none), acting for `acting_for` when given."""
        headers = {"Authorization": f"Bearer {bot_exchange_token(self.org, bot, [self.docs])}"}
        named = self.group if audience is None else audience
        if named:
            headers["X-Loom-Audience"] = named
        if acting_for:
            headers["X-Loom-On-Behalf-Of"] = acting_for
        if request_id:
            headers["X-Request-Id"] = request_id
        body = {"org": self.org, "namespace": self.docs, "source_uri": self.uris[kind]}
        r = await self.client.post("/v1/knowledge.get", json=body, headers=headers)
        assert r.status_code < 500, r.text[:300]
        if r.status_code != 200:
            return False
        got = r.json()
        return bool(got.get("found")) and self.words[kind] in str(got.get("content"))

    async def shown(self, bot: str, *, audience: str | None = None) -> set[str]:
        """The kinds of copy whose word any search, list or grep answers `bot` with, on
        its own token under `audience` (as `reads`); each asked by words every copy holds
        and none names. No answer fails."""
        headers = {"Authorization": f"Bearer {bot_exchange_token(self.org, bot, [self.docs])}"}
        named = self.group if audience is None else audience
        if named:
            headers["X-Loom-Audience"] = named
        found: set[str] = set()
        for op, body in PROBES:
            sent = {"org": self.org, "namespace": self.docs, **body}
            r = await self.client.post(f"/v1/{op}", json=sent, headers=headers)
            assert r.status_code < 500, (op, r.text[:300])
            found |= {kind for kind, word in self.words.items() if word in r.text}
        return found

    async def explain(self, bot: str, kind: str) -> dict[str, Any]:
        """The administrator's explanation of whether `bot` reads the copy of `kind` under
        the world's group: its `reads` and `codes`."""
        body = {
            "org": self.org,
            "namespace": self.docs,
            "item": self.uris[kind],
            "principal": f"sa:{bot}",
            "audience": self.group,
        }
        answer = await post_op(self.client, EXPLAIN, body, self.admin)
        for word in self.words.values():
            assert word not in str(answer), answer
        return {"reads": answer["reads"], "codes": answer["codes"]}

    async def enrol(self, enrolments: list[dict[str, Any]]) -> None:
        """Store `enrolments` on `drive` as an administrator does: the dry run, then the
        confirm with its hash; clearing them needs no dry run."""
        op = "knowledge.source.update"
        body = {
            "org": self.org,
            "namespace": self.docs,
            "name": "drive",
            "audience_admission": enrolments,
        }
        if enrolments:
            dry = await post_op(self.client, op, {**body, "dry_run": True}, self.admin)
            body["preview_sha256"] = dry["audience_admission"]["preview_sha256"]
        await post_op(self.client, op, body, self.admin)

    async def evidence(
        self, *, read_at: datetime | None = None, members: tuple[str, ...] | None = None
    ) -> None:
        """The source's membership row of the group, listing `members` (every member by
        default), read at `read_at` (now by default)."""
        from server.core.ch import get_client

        row = {
            "org": self.org,
            "namespace": self.mirror,
            "source_id": self.source,
            "group": self.group.removeprefix("group:"),
            "name": "Engineering",
            "members": list(self.members if members is None else members),
            "read_at": read_at or datetime.now(UTC),
            "deleted": False,
            "version": int(datetime.now(UTC).timestamp() * 1_000_000),
        }
        await get_client().insert("loom.knowledge_group_members", [row])

    async def present(self, email: str, **change: Any) -> None:
        """The presenter row of the person at `email` on the observed source, presenting
        with a fresh listing unless `change` says otherwise."""
        copy = _observed_copy.ObservedCopy(self.org, self.docs, self.mirror, self.source, "")
        await _observed_copy.present(copy, sso_user(email), **change)


async def _bot(org: str, name: str, namespace: str) -> None:
    from server.auth import machines
    from server.identity.app import account_admin

    bot = account_admin.bot_from(
        name=name,
        org=org,
        namespace_roles=[f"{namespace}=viewer"],
        public_key_pem=machines.generate_key()[1].decode(),
    )
    await account_admin.create_bot(bot, by="audience-admission-it", replace=False)


async def _source(w: World, *, observed: bool) -> None:
    """The source `drive` of the collection, with its mirror and one copy of each kind:
    mirrored, its current listing written and each copy's list naming its people; or
    observed, each copy's list naming the presenter set of its people and every member
    and the lead presenting."""
    from server.core.naming import new_mirror_name
    from server.knowledge.domain import observed as observed_domain
    from server.knowledge.domain import sources as domain
    from server.knowledge.store import mirrors, sources
    from server.knowledge.store import presenters as presenter_store

    w.source, w.mirror = str(uuid.uuid4()), new_mirror_name()
    now = datetime.now(UTC).replace(microsecond=0)
    await sources.insert_source(
        domain.KnowledgeSource(
            org=w.org,
            namespace=w.docs,
            name="drive",
            kind=_observed_copy.KIND if observed else "gdrive",
            source_id=w.source,
            created_at=now,
            items=[] if observed else [{"type": "folder", "id": "team-folder"}],
            access=domain.OBSERVED_ACCESS if observed else "mirrored",
            active=True,
        )
    )
    await mirrors.add_mirror(w.org, w.docs, w.mirror)
    if not observed:
        await mirrors.record_listing(w.org, w.mirror, w.source, "drive", now)
    for kind, emails in w.lists().items():
        word = f"kelp{uuid.uuid4().hex[:10]}"
        w.words[kind] = word
        if observed:
            w.uris[kind] = f"https://www.example.com/page-{word}"
            handles = [sso_user(email) for email in emails]
            set_id = observed_domain.presenter_set_id(handles)
            await presenter_store.write_sets(w.org, w.mirror, {set_id: handles}, at=now)
            access = AccessList(presenters=set_id)
        else:
            w.uris[kind] = f"gdrive:{word}"
            access = AccessList(emails=emails)
        await _mirrored_copy.document(
            w.org,
            w.mirror,
            domain.mirror_uri(w.uris[kind], w.source),
            f"The {word} plan sets the team's release dates.",
            title=f"{word} plan",
            access_json=to_json(access),
            tags=(domain.source_id_tag(w.source),),
            actor=domain.SYNC_WORKER_ACTOR if observed else "",
            metadata={"source_kind": _observed_copy.KIND, "source_name": "drive"}
            if observed
            else None,
        )
    if observed:
        for email in (*w.members, w.lead):
            await w.present(email)


def _admin(org: str, docs: str, subject: str) -> str:
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=[docs],
        roles=["admin"],
        ttl_seconds=1800,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
    )


async def _world(client: httpx.AsyncClient, *, observed: bool = False) -> World:
    org, tag = unique_org("audience-admission"), uuid.uuid4().hex[:6]
    members = tuple(f"m{i}x{tag}@example.com" for i in range(MEMBERS))
    lead = f"lead{tag}@example.com"
    for email in (*members, lead):
        await sso_account(org, email)
    group = f"group:eng{tag}"
    await sso_group(org, group, members)
    docs = f"col-docs-{tag}"
    admin = _admin(org, docs, lead)
    w = World(client, org, docs, group, members, lead, f"desk{tag}", f"helper{tag}", admin)
    await post_op(client, "collection.create", {"org": org, "namespace": docs}, admin)
    for subject in (group, f"sa:{w.bot}", f"sa:{w.other}"):
        grant = {"org": org, "namespace": docs, "subject": subject, "role": "viewer"}
        await post_op(client, "grants.create", grant, admin)
    for bot in (w.bot, w.other):
        await _bot(org, bot, docs)
    await _source(w, observed=observed)
    await w.evidence()
    binding = {"group": group, "host_enforced": True, "accountable": lead}
    await w.enrol([{"bot": w.bot, "bindings": [binding]}])
    return w


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with _in_process.served(monkeypatch) as client:
        yield await _world(client)


@pytest_asyncio.fixture
async def observed_world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    mirrored_sources_on(monkeypatch)
    async with _in_process.served(monkeypatch) as client:
        yield await _world(client, observed=True)


async def test_the_bound_bot_reads_a_copy_only_when_every_member_and_the_lead_may(
    world: World,
) -> None:
    """Fails when the bot under its group misses a copy every member and the accountable
    person read, or is served one whose list leaves out one member or the accountable
    person; when the bot on its own token, or a bot the source does not bind, is served
    any copy; or when an explanation differs from the read or names a copy."""
    w = world
    assert await w.reads(w.bot, "all")
    assert not await w.reads(w.bot, "member_left_out")
    assert not await w.reads(w.bot, "lead_left_out")
    for kind in w.uris:
        # Its own token names no person a list admits, and the other bot holds no binding.
        assert not await w.reads(w.bot, kind, audience="")
        assert not await w.reads(w.other, kind)
    # Search, list and grep find the copy the fetch serves, and no other.
    assert await w.shown(w.bot) == {"all"}
    assert await w.shown(w.bot, audience="") == set()
    assert await w.shown(w.other) == set()

    assert await w.explain(w.bot, "all") == {"reads": True, "codes": ["namespace_grant"]}
    assert await w.explain(w.bot, "member_left_out") == {
        "reads": False,
        "codes": ["namespace_grant", "audience_member_not_listed"],
    }
    assert await w.explain(w.bot, "lead_left_out") == {
        "reads": False,
        "codes": ["namespace_grant", "accountable_person_not_listed"],
    }
    assert await w.explain(w.other, "all") == {
        "reads": False,
        "codes": ["namespace_grant", "audience_unbound"],
    }


@pytest.mark.parametrize(
    ("bounds", "code"),
    [
        ({"knowledge_audience_admission_max_members": MEMBERS - 1}, "audience_too_large"),
        ({"knowledge_audience_admission_min_members": MEMBERS + 1}, "audience_too_small"),
    ],
)
async def test_a_group_past_the_bounds_a_binding_admits_reads_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, bounds: dict[str, int], code: str
) -> None:
    """Fails when a group of twelve is read under bounds that leave it out."""
    from server.settings import settings

    for name, value in bounds.items():
        monkeypatch.setattr(settings, name, value)
    assert not await world.reads(world.bot, "all")
    assert await world.explain(world.bot, "all") == {
        "reads": False,
        "codes": ["namespace_grant", code],
    }


async def test_evidence_past_the_sources_bound_or_a_cleared_enrolment_reads_nothing(
    world: World,
) -> None:
    """Fails when the group's members are trusted past the source's bound, or when a
    cleared enrolment still admits the bot."""
    w = world
    await w.evidence(read_at=datetime.now(UTC) - timedelta(days=30))
    assert not await w.reads(w.bot, "all")
    stale = {"reads": False, "codes": ["namespace_grant", "audience_stale"]}
    assert await w.explain(w.bot, "all") == stale

    await w.evidence()
    assert await w.reads(w.bot, "all")
    await w.enrol([])
    assert not await w.reads(w.bot, "all")
    unbound = {"reads": False, "codes": ["namespace_grant", "audience_unbound"]}
    assert await w.explain(w.bot, "all") == unbound


async def test_a_member_a_refreshed_membership_adds_closes_every_copy_that_leaves_them_out(
    world: World,
) -> None:
    """Fails when a copy stays admitted once the group's membership, read again, adds a
    member its list leaves out, or stays closed once a later read drops that member."""
    w = world
    newcomer = f"new{uuid.uuid4().hex[:6]}@example.com"
    await sso_account(w.org, newcomer)
    await w.evidence(members=(*w.members, newcomer))
    assert not await w.reads(w.bot, "all")
    left_out = {"reads": False, "codes": ["namespace_grant", "audience_member_not_listed"]}
    assert await w.explain(w.bot, "all") == left_out

    await w.evidence()
    assert await w.reads(w.bot, "all")


async def _chat_source(w: World) -> str:
    """The chat source `team-chat` of the collection, whose private channels' copies their
    members read, holding `CONVERSATION`: its id. Its copies live in the collection's
    one mirror."""
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    chat = str(uuid.uuid4())
    await sources.insert_source(
        KnowledgeSource(
            org=w.org,
            namespace=w.docs,
            name="team-chat",
            kind="slack",
            source_id=chat,
            created_at=datetime.now(UTC).replace(microsecond=0),
            items=[{"type": "channel", "id": CONVERSATION}],
            config={"team_id": TEAM_ID},
            kind_options={"private_channels": {"access": "members"}},
            access="mirrored",
            active=True,
        )
    )
    return chat


async def _chat_state(w: World, chat: str, *, identified: bool, ago_s: int = 0) -> None:
    """The chat source's sync state, as a turn that read the conversation's members
    `ago_s` seconds ago writes it: private, its member list read, every member identified
    unless `identified` is False. Each members read of a test is stamped with a time of
    its own, as the sync stamps it: the server keeps the copies' lists it read under a
    stamp."""
    from server.knowledge.domain import slack
    from server.knowledge.store import sources

    at = slack.iso_second(datetime.now(UTC) - timedelta(seconds=ago_s))
    entry = {
        "name": "team-room",
        "status": "ok",
        "private": "1",
        "acl_state": "ok",
        "members_read_at": at,
        "members_count": str(MEMBERS),
        "members_identified_at": at if identified else "",
    }
    detail = {"slack_channels": {CONVERSATION: entry}}
    await sources.write_state(w.org, w.mirror, chat, source_id=chat, state_value="", detail=detail)


async def _thread(w: World, chat: str, ts: str, emails: tuple[str, ...]) -> None:
    """A thread copy of the conversation at the time `ts`, under the list of `emails`, as
    the chat source's sync writes it."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, mirror_uri, source_id_tag

    await _mirrored_copy.document(
        w.org,
        w.mirror,
        mirror_uri(f"slack://{TEAM_ID}/{CONVERSATION}/{ts}", chat),
        "The team room agreed on the agenda.",
        title="team-room thread",
        access_json=to_json(AccessList(emails=emails)),
        tags=(source_id_tag(chat),),
        actor=SYNC_WORKER_ACTOR,
    )


async def test_a_conversation_binding_admits_while_its_members_are_identified_and_in_the_group(
    world: World,
) -> None:
    """Fails when a binding to a private conversation misses the copy every member and the
    lead read while the chat source's synced member list identifies every member and lies
    within the group; or admits it once the last read of the members left one
    unidentified, or once the conversation's list names someone outside the group."""
    w = world
    chat = await _chat_source(w)
    await _thread(w, chat, "1700000000.000100", w.members)
    await _chat_state(w, chat, identified=True, ago_s=60)
    binding = {"group": w.group, "conversation": CONVERSATION, "accountable": w.lead}
    await w.enrol([{"bot": w.bot, "bindings": [binding]}])
    assert await w.reads(w.bot, "all")
    assert not await w.reads(w.bot, "member_left_out")

    await _chat_state(w, chat, identified=False)
    assert not await w.reads(w.bot, "all")
    unverified = {"reads": False, "codes": ["namespace_grant", "conversation_unverified"]}
    assert await w.explain(w.bot, "all") == unverified

    # The next read finds a guest in the conversation, and the sync writes its list to the
    # copies before it stamps the read.
    guest = f"guest{uuid.uuid4().hex[:6]}@example.com"
    await _thread(w, chat, "1700000000.000200", (*w.members, guest))
    await _chat_state(w, chat, identified=True)
    assert not await w.reads(w.bot, "all")
    outside = {"reads": False, "codes": ["namespace_grant", "conversation_member_outside_group"]}
    assert await w.explain(w.bot, "all") == outside


async def test_an_admitted_reads_receipt_names_the_group_and_its_member_set_digest(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the bot's read of the admitted copy files no private receipt, or one
    that names another bot, a person, another audience, or a digest other than that of
    the group's member set."""
    from server.auth import machines
    from server.core import instances
    from server.core.ch import get_client
    from server.knowledge.domain.audience_admission import members_digest
    from server.settings import settings
    from tests.integration._eventually import eventually

    async def current(*_: Any) -> bool:
        return True

    # This process sends no heartbeat: every fleet gate reads the fleet as current, and
    # the receipt gate reads every replica at the receipt tables' migration.
    monkeypatch.setattr(machines, "fleet_at", current)
    monkeypatch.setattr(instances, "fleet_at_cached", current)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": 10**6}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    w = world
    rid = f"aa-{uuid.uuid4().hex[:12]}"
    assert await w.reads(w.bot, "all", request_id=rid)

    async def receipts() -> list[dict[str, Any]]:
        return await get_client().query_all(
            "SELECT bot, person, audience, op_digest FROM loom.read_receipts_private "
            "WHERE org = {org:String} AND request_id = {rid:String}",
            params={"org": w.org, "rid": rid},
        )

    rows = await eventually(receipts, max_wait=30, description="the admitted read's receipt")
    named = {(r["bot"], r["person"], tuple(r["audience"]), r["op_digest"]) for r in rows}
    assert named == {(w.bot, "", (w.group,), members_digest(w.members))}


async def test_a_deactivated_accountable_person_closes_the_binding_and_asks_for_another(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the bot still reads under a binding whose accountable person SCIM
    deactivated, when the explanation does not say so, or when the collection's worklist
    does not ask its admins for a new accountable person, naming the source, the bot and
    the group and never the person."""
    from server.core.ch import get_client
    from tests.integration.test_delegation_tokens import _deactivate_over_scim, _forget_scim_user

    w = world
    # The deactivation revokes the lead's own token: another admin explains and lists.
    ops = f"ops{uuid.uuid4().hex[:6]}@example.com"
    await sso_account(w.org, ops)
    grant = {"org": w.org, "namespace": w.docs, "subject": ops, "role": "admin"}
    await post_op(w.client, "grants.create", grant, w.admin)
    w.admin = _admin(w.org, w.docs, ops)
    uid = await _deactivate_over_scim(w.lead, monkeypatch)
    try:
        assert not await w.reads(w.bot, "all")
        inactive = {"reads": False, "codes": ["namespace_grant", "accountable_person_inactive"]}
        assert await w.explain(w.bot, "all") == inactive
        body = {"org": w.org, "namespace": w.docs, "kinds": ["accountable_person_needed"]}
        waiting = await post_op(w.client, "namespace.worklist", body, w.admin)
        named = [(e["target_key"], e["ref"], e["label"]) for e in waiting["entries"]]
        assert named == [("drive", w.bot, w.group)]
        assert w.lead not in json.dumps(waiting)
        assert sso_user(w.lead) not in json.dumps(waiting)
    finally:
        # The helper reads only the client off its world.
        await _forget_scim_user(types.SimpleNamespace(ch=get_client()), uid, w.lead)


async def test_the_person_the_bot_acts_for_must_be_on_the_list_too(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the bot, a trusted caller acting for a person, misses the admitted copy
    for a member, or reads it for a reader of the collection its list leaves out. Each holds
    a grant of their own: a group's reaches a member only under the handle it lists."""
    from server.settings import settings

    w = world
    monkeypatch.setattr(settings, "trusted_callers", f"sa:{w.bot}")
    guest = f"guest{uuid.uuid4().hex[:6]}@example.com"
    await sso_account(w.org, guest)
    for subject in (w.members[0], guest):
        grant = {"org": w.org, "namespace": w.docs, "subject": subject, "role": "viewer"}
        await post_op(w.client, "grants.create", grant, w.admin)
    assert await w.reads(w.bot, "all", acting_for=w.members[0])
    assert not await w.reads(w.bot, "all", acting_for=guest)


async def test_an_observed_copy_is_admitted_only_while_every_person_presents_it(
    observed_world: World,
) -> None:
    """Fails when the bot under its group misses the observed copy that every member and
    the lead present with a fresh listing; or reads one whose presenter set leaves out a
    member or the lead, or one a member or the lead no longer presents."""
    from server.knowledge.domain.observed import PresenterState

    w = observed_world
    assert await w.reads(w.bot, "all")
    assert not await w.reads(w.bot, "member_left_out")
    assert not await w.reads(w.bot, "lead_left_out")
    assert await w.shown(w.bot) == {"all"}
    assert await w.explain(w.bot, "all") == {"reads": True, "codes": ["namespace_grant"]}

    await w.present(w.members[0], state=PresenterState.STOPPED)
    assert not await w.reads(w.bot, "all")
    left_out = {"reads": False, "codes": ["namespace_grant", "audience_member_not_listed"]}
    assert await w.explain(w.bot, "all") == left_out

    await w.present(w.members[0])
    await w.present(w.lead, state=PresenterState.STOPPED)
    assert not await w.reads(w.bot, "all")
    lead = {"reads": False, "codes": ["namespace_grant", "accountable_person_not_listed"]}
    assert await w.explain(w.bot, "all") == lead
