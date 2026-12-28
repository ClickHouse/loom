"""A bot that a namespace administrator enrolled on a mirrored source, bound to a group
audience of twelve members, reads under that audience only the copies whose lists admit
every member and the binding's accountable person: on the server in this process, its
real operations, gates and handlers over HTTP, the bot reading on a token as the bot
exchange mints one. A copy whose list leaves out one member or the accountable person is
not served, by fetch, search, list or grep; nor is any copy to the bot on its own token,
to a bot the source does not bind, to the bot once its enrolment is cleared, or under a
group past the bounds a binding admits or whose evidence is past the source's bound.
`knowledge.access.explain` with the audience tells the administrator which of these
holds, by code alone.

The conversation's member list, a deactivated accountable person, an observed source's
presenters and the receipt's member-set digest are
`tests/unit/test_audience_admission_read.py`; every explain code
`tests/unit/test_access_explain_audience.py`. Skips without LOOM_CH_HOST."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.knowledge.domain.access_list import AccessList, to_json
from tests.integration import _in_process, _mirrored_copy
from tests.integration._document_search import post_op
from tests.integration._resources import unique_org
from tests.integration.fixtures.access import bot_exchange_token, sso_account, sso_group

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


@dataclass
class World:
    """An org whose collection `docs` the group `group` (its twelve `members`) reads by a
    grant, holding the mirrored source `drive`, which enrols the bot `bot` under that
    group with `lead` accountable; `other`, a bot the source does not bind, reads the
    collection too. The source's copies, by kind, at the addresses in `uris`: `all`, whose
    list names every member and `lead`; `member_left_out`, every member but one and
    `lead`; `lead_left_out`, every member alone."""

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

    async def reads(self, bot: str, kind: str, *, audience: str | None = None) -> bool:
        """Whether `bot`, on its own token, fetches the copy of `kind`, under `audience`
        (the world's group by default; '' for none)."""
        headers = {"Authorization": f"Bearer {bot_exchange_token(self.org, bot, [self.docs])}"}
        named = self.group if audience is None else audience
        if named:
            headers["X-Loom-Audience"] = named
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

    async def evidence(self, *, read_at: datetime | None = None) -> None:
        """The source's membership row of the group, listing every member, read at
        `read_at` (now by default)."""
        from server.core.ch import get_client

        row = {
            "org": self.org,
            "namespace": self.mirror,
            "source_id": self.source,
            "group": self.group.removeprefix("group:"),
            "name": "Engineering",
            "members": list(self.members),
            "read_at": read_at or datetime.now(UTC),
            "deleted": False,
            "version": int(datetime.now(UTC).timestamp() * 1_000_000),
        }
        await get_client().insert("loom.knowledge_group_members", [row])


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


async def _source(w: World) -> None:
    """The mirrored source `drive` of the collection, its current listing and one copy of
    each kind."""
    from server.core.naming import new_mirror_name
    from server.knowledge.domain.sources import KnowledgeSource, mirror_uri
    from server.knowledge.store import mirrors, sources

    w.source, w.mirror = str(uuid.uuid4()), new_mirror_name()
    now = datetime.now(UTC).replace(microsecond=0)
    await sources.insert_source(
        KnowledgeSource(
            org=w.org,
            namespace=w.docs,
            name="drive",
            kind="gdrive",
            source_id=w.source,
            created_at=now,
            items=[{"type": "folder", "id": "team-folder"}],
            access="mirrored",
            active=True,
        )
    )
    await mirrors.add_mirror(w.org, w.docs, w.mirror)
    await mirrors.record_listing(w.org, w.mirror, w.source, "drive", now)
    lists = {
        "all": (*w.members, w.lead),
        "member_left_out": (*w.members[1:], w.lead),
        "lead_left_out": w.members,
    }
    for kind, emails in lists.items():
        word = f"kelp{uuid.uuid4().hex[:10]}"
        w.words[kind], w.uris[kind] = word, f"gdrive:{word}"
        await _mirrored_copy.document(
            w.org,
            w.mirror,
            mirror_uri(w.uris[kind], w.source),
            f"The {word} plan sets the team's release dates.",
            title=f"{word} plan",
            access_json=to_json(AccessList(emails=emails)),
            tags=("source-id:" + w.source,),
        )


async def _world(client: httpx.AsyncClient) -> World:
    from server.auth.jwt import mint_token

    org, tag = unique_org("audience-admission"), uuid.uuid4().hex[:6]
    members = tuple(f"m{i}x{tag}@example.com" for i in range(MEMBERS))
    lead = f"lead{tag}@example.com"
    for email in (*members, lead):
        await sso_account(org, email)
    group = f"group:eng{tag}"
    await sso_group(org, group, members)
    docs = f"col-docs-{tag}"
    admin = mint_token(
        subject=lead,
        org=org,
        namespaces=[docs],
        roles=["admin"],
        ttl_seconds=1800,
        is_service_account=False,
        session_id=uuid.uuid4().hex,
    )
    w = World(client, org, docs, group, members, lead, f"desk{tag}", f"helper{tag}", admin)
    await post_op(client, "collection.create", {"org": org, "namespace": docs}, admin)
    for subject in (group, f"sa:{w.bot}", f"sa:{w.other}"):
        grant = {"org": org, "namespace": docs, "subject": subject, "role": "viewer"}
        await post_op(client, "grants.create", grant, admin)
    for bot in (w.bot, w.other):
        await _bot(org, bot, docs)
    await _source(w)
    await w.evidence()
    binding = {"group": group, "host_enforced": True, "accountable": lead}
    await w.enrol([{"bot": w.bot, "bindings": [binding]}])
    return w


@pytest_asyncio.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with _in_process.served(monkeypatch) as client:
        yield await _world(client)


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
    # Nor does any search, list or grep serve a copy the fetch does not.
    assert await w.shown(w.bot) <= {"all"}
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
