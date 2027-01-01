"""A headless bot reads a mirrored document when a namespace administrator maps one of the
identity labels its row declares, on the document's source, to a principal the
document's list names: through the real operations and admin routes, in this process, on
the stores a server uses. A writer maps nothing; a label no bot declares is named back; a
mapped group admits while a current membership row says it exists; a cleared mapping, a
bot without the label and a namespace outside the bot's roles admit nothing; a replace of
the bot that changes its labels ends its earlier tokens, and a new token reads through
the new label. A mapping that adds a target stores only with the hash of its dry run,
which counts the copies each target's list names; a person is never mapped, and a target
that becomes one, as an account's email or a proved alias, admits nothing; the bot's own
dry run counts what its labels read as."""

from __future__ import annotations

import asyncio
import secrets
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import aliases
from server.core import instances
from server.core.ch import set_query_tag
from server.knowledge.domain.access_list import AccessList
from tests.integration import _in_process, _mirrored_copy
from tests.integration._resources import register_rows, unique_org

pytestmark = pytest.mark.asyncio

SERVICE = "svc-desk@example.com"
GROUP = "support-team@example.com"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[Any, httpx.AsyncClient]]:
    """The store client and the real operations, request tail and admin routes on a server
    that requires a token."""
    from server.auth import revocation
    from server.auth.context import set_current_auth
    from server.identity.app.admin_account_routes import org_router
    from server.identity.app.admin_account_routes import router as admin_router
    from server.settings import settings
    from server.transport import http as http_transport
    from server.transport.request_scope import HTTPApplication

    async def every_replica_current(ch: Any, migration: int) -> bool | None:
        return True  # this process sends no heartbeat

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "")
    monkeypatch.setattr(instances, "fleet_state", every_replica_current)
    set_query_tag("test.bot_reads_as")
    async with _in_process.stores() as ch:
        await revocation.refresh()
        app = HTTPApplication()
        http_transport.attach(app)  # the router behind the request tail, as served
        app.include_router(admin_router)
        app.include_router(org_router)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", timeout=60.0
        ) as client:
            yield ch, client
    set_current_auth(None)


@dataclass
class World:
    """An org with the namespace `docs`, which the bot `bot` reads as a viewer, and
    `plans`, which it holds no role on; each holds a mirrored source `drive` with one copy,
    whose list names the service user SERVICE and the group GROUP."""

    ch: Any
    client: httpx.AsyncClient
    mint: Any
    org: str
    docs: str
    plans: str
    bot: str
    copy: Any = None
    outside: Any = None

    def admin(self, namespace: str = "", role: str = "admin") -> str:
        return str(
            self.mint(
                org=self.org,
                namespaces=[namespace or self.docs],
                roles=[role],
                subject="ana@example.com",
                is_service_account=False,
                session_id=uuid.uuid4().hex,
            )
        )

    def bot_token(self, bot: str = "") -> str:
        return str(
            self.mint(
                org=self.org,
                namespaces=[self.docs],
                roles=["viewer"],
                subject=f"sa:{bot or self.bot}",
            )
        )

    async def post(self, token: str, path: str, body: dict[str, Any]) -> httpx.Response:
        return await self.client.post(path, json=body, headers={"Authorization": f"Bearer {token}"})

    def operator(self) -> str:
        return str(
            self.mint(
                org="*",
                namespaces=["*"],
                roles=["platform_admin"],
                subject="operator@example.com",
                is_service_account=False,
            )
        )

    async def update(
        self,
        mapping: dict[str, list[str]],
        *,
        namespace: str = "",
        token: str = "",
        **extra: Any,
    ) -> httpx.Response:
        namespace = namespace or self.docs
        body = {
            "org": self.org,
            "namespace": namespace,
            "name": "drive",
            "reads_as": mapping,
            **extra,
        }
        return await self.post(token or self.admin(namespace), "/v1/knowledge.source.update", body)

    async def map(
        self, mapping: dict[str, list[str]], *, namespace: str = "", token: str = ""
    ) -> httpx.Response:
        """Store `mapping` as an administrator does: its dry run, then the mapping with the
        dry run's hash. A refused dry run is the answer."""
        token = token or self.admin(namespace or self.docs)
        dry = await self.update(mapping, namespace=namespace, token=token, dry_run=True)
        if dry.status_code != 200:
            return dry
        sha = dry.json()["preview_sha256"]
        return await self.update(mapping, namespace=namespace, token=token, preview_sha256=sha)

    async def reads(self, token: str, copy: Any = None, namespace: str = "") -> bool:
        """Whether `token` fetches the copy by the address a reader of its namespace names."""
        copy = copy or self.copy
        body = {
            "org": self.org,
            "namespace": namespace or self.docs,
            "source_uri": copy.public_uri,
        }
        r = await self.post(token, "/v1/knowledge.get", body)
        if r.status_code != 200:
            return False
        got = r.json()
        return bool(got.get("found")) and copy.content in str(got.get("content"))

    async def save_bot(self, labels: list[str] | None, *, replace: bool) -> httpx.Response:
        body: dict[str, Any] = {
            "name": self.bot,
            "org": self.org,
            "namespace_roles": [f"{self.docs}=viewer"],
            "generate_key": True,
            "replace": replace,
        }
        if labels is not None:
            body["reads_as"] = labels
        return await self.post(self.operator(), "/v1/admin/bots.create", body)


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


async def _namespaces(ch: Any, org: str, *names: str) -> None:
    now = _now()
    rows = [
        {
            "org": org,
            "namespace": ns,
            "owner_email": "owner@example.com",
            "description": "",
            "active": True,
            "visibility": "private",
            "created_at": now,
            "updated_at": now,
        }
        for ns in names
    ]
    await register_rows(ch, rows)


@pytest_asyncio.fixture
async def world(served: tuple[Any, httpx.AsyncClient], mint_test_token: Any) -> World:
    ch, client = served
    tag = secrets.token_hex(3)
    w = World(
        ch=ch,
        client=client,
        mint=mint_test_token,
        org=unique_org("reads-as"),
        docs=f"docs-{tag}",
        plans=f"plans-{tag}",
        bot=f"triage{tag}",
    )
    await _namespaces(ch, w.org, w.docs, w.plans)
    saved = await w.save_bot(["svc"], replace=False)
    assert saved.status_code == 200, saved.text[:400]
    listed = AccessList(emails=(SERVICE,), groups=(GROUP,))
    w.copy = await _mirrored_copy.install(
        w.org, w.docs, f"Escalation runbook {tag} for the desk.", listed, name="drive"
    )
    w.outside = await _mirrored_copy.install(
        w.org, w.plans, f"Quarterly plan {tag} for the desk.", listed, name="drive"
    )
    return w


async def _person(w: World, handle: str, email: str) -> None:
    """An active SSO account of the org, `handle`, with the verified email `email`."""
    now = _now()
    row = {
        "org": w.org,
        "namespace": f"home-{handle}",
        "owner_email": handle,
        "contact_email": email,
        "password_hash": "",
        "description": "",
        "active": True,
        "visibility": "private",
        "created_at": now,
        "updated_at": now,
    }
    await register_rows(w.ch, [row])


async def _group(w: World, *, deleted: bool = False, read_at: datetime | None = None) -> None:
    """The copy's source's membership row of GROUP, which lists no address of the bot."""
    await w.ch.insert(
        "loom.knowledge_group_members",
        [
            {
                "org": w.org,
                "namespace": w.copy.mirror,
                "source_id": w.copy.source,
                "group": GROUP,
                "name": "Support team",
                "members": ["lee@example.com"],
                "read_at": read_at or datetime.now(UTC),
                "deleted": deleted,
                "version": int(datetime.now(UTC).timestamp() * 1_000_000),
            }
        ],
    )


async def test_a_bot_reads_a_copy_once_an_admin_maps_its_label_to_a_principal_listed(world):
    w = world
    token = w.bot_token()
    assert not await w.reads(token)
    mapped = await w.map({"svc": [f"user:{SERVICE}"], "svx": [f"user:{SERVICE}"]})
    assert mapped.status_code == 200, mapped.text[:400]
    answer = mapped.json()
    assert answer["reads_as"] == {"svc": [f"user:{SERVICE}"], "svx": [f"user:{SERVICE}"]}
    assert answer["labels_without_bot"] == ["svx"]
    assert await w.reads(token)
    # An administrator is shown the mapping; a viewer is not.
    body = {"org": w.org, "namespace": w.docs, "name": "drive"}
    seen = await w.post(w.admin(), "/v1/knowledge.source.inspect", body)
    assert seen.status_code == 200 and seen.json()["reads_as"]["svc"] == [f"user:{SERVICE}"]
    viewer = await w.post(w.admin(role="viewer"), "/v1/knowledge.source.inspect", body)
    assert viewer.status_code == 200 and viewer.json().get("reads_as") is None
    # Cleared, the mapping admits the bot no more.
    cleared = await w.map({})
    assert cleared.status_code == 200 and cleared.json()["reads_as"] == {}
    assert not await w.reads(token)


async def test_a_writer_maps_nothing(world):
    w = world
    refused = await w.map({"svc": [f"user:{SERVICE}"]}, token=w.admin(role="writer"))
    assert refused.status_code == 403, refused.text[:300]
    assert not await w.reads(w.bot_token())


async def test_a_mapping_sent_with_another_change_is_refused(world):
    w = world
    body = {
        "org": w.org,
        "namespace": w.docs,
        "name": "drive",
        "reads_as": {"svc": [f"user:{SERVICE}"]},
        "mine_decisions": False,
    }
    refused = await w.post(w.admin(), "/v1/knowledge.source.update", body)
    assert refused.status_code == 422 and "reads_as" in refused.text, refused.text[:300]


async def test_a_mapped_group_admits_while_its_membership_row_is_current(world):
    w = world
    token = w.bot_token()
    assert (await w.map({"svc": [f"group:{GROUP}"]})).status_code == 200
    assert not await w.reads(token)  # no row says the group exists
    await _group(w)
    assert await w.reads(token)
    await _group(w, deleted=True)
    assert not await w.reads(token)
    await _group(w, read_at=datetime.now(UTC) - timedelta(days=30))
    assert not await w.reads(token)


async def test_no_other_bot_and_no_namespace_outside_the_bots_roles_reads_through_it(world):
    w = world
    for ns in (w.docs, w.plans):
        assert (await w.map({"svc": [f"user:{SERVICE}"]}, namespace=ns)).status_code == 200
    assert await w.reads(w.bot_token())
    # The bot holds no role on `plans`: its copy is never read, however mapped.
    assert not await w.reads(w.bot_token(), w.outside, w.plans)
    other = f"{w.bot}-b"
    w_other = World(**{**w.__dict__, "bot": other})
    assert (await w_other.save_bot([], replace=False)).status_code == 200
    assert not await w.reads(w.bot_token(other))


async def test_a_replace_changes_the_labels_and_ends_the_bots_earlier_tokens(world):
    w = world
    assert (await w.map({"svy": [f"user:{SERVICE}"]})).status_code == 200
    earlier = w.bot_token()
    assert not await w.reads(earlier)
    await asyncio.sleep(1.1)  # a replace ends the tokens issued before its second
    dropped = await w.save_bot(None, replace=True)
    assert dropped.status_code == 422 and "--reads-as svc" in dropped.text, dropped.text[:400]
    saved = await w.save_bot(["svc", "svy"], replace=True)
    assert saved.status_code == 200, saved.text[:400]
    listed = await w.post(w.operator(), "/v1/admin/bots.list", {})
    [bot] = [b for b in listed.json()["bots"] if b["name"] == w.bot]
    assert bot["reads_as"] == [
        {"label": "svc", "sources": []},
        {"label": "svy", "sources": [{"namespace": w.docs, "name": "drive"}]},
    ]
    assert bot["reads_as_complete"] is True
    after = await w.post(
        earlier,
        "/v1/knowledge.get",
        {"org": w.org, "namespace": w.docs, "source_uri": w.copy.public_uri},
    )
    assert after.status_code == 401, after.text[:300]
    await asyncio.sleep(1.1)
    assert await w.reads(w.bot_token())


async def test_a_mapping_that_adds_a_target_stores_only_with_its_dry_runs_hash(world):
    w = world
    token = w.bot_token()
    mapping = {"svc": [f"group:{GROUP}", f"user:{SERVICE}"]}
    dry = await w.update(mapping, dry_run=True)
    assert dry.status_code == 200, dry.text[:400]
    preview = dry.json()
    # The group counts its copy though no row says the group exists: the count shows what
    # the mapping opens once the source reads the group.
    assert preview["reads_as_preview"] == [
        {
            "label": "svc",
            "targets": [
                {"target": f"group:{GROUP}", "items": 1},
                {"target": f"user:{SERVICE}", "items": 1},
            ],
        }
    ]
    assert len(preview["preview_sha256"]) == 64
    assert not await w.reads(token), "a dry run stores nothing"
    required = await w.update(mapping)
    assert required.status_code == 409, required.text[:300]
    assert required.json()["detail"]["reason"] == "preview_required"
    other = (await w.update({"svc": [f"user:{SERVICE}"]}, dry_run=True)).json()
    changed = await w.update(mapping, preview_sha256=other["preview_sha256"])
    assert changed.status_code == 409, changed.text[:300]
    assert changed.json()["detail"]["reason"] == "preview_changed"
    assert not await w.reads(token)
    stored = await w.update(mapping, preview_sha256=preview["preview_sha256"])
    assert stored.status_code == 200 and stored.json()["reads_as"] == mapping, stored.text[:300]
    assert await w.reads(token)
    # A mapping that only removes a target needs no dry run.
    narrowed = await w.update({"svc": [f"group:{GROUP}"]})
    assert narrowed.status_code == 200, narrowed.text[:300]
    assert not await w.reads(token)  # no row says the group exists


async def test_a_mapping_that_names_a_person_is_refused(world):
    w = world
    await _person(w, f"lee{w.bot}", "lee@example.com")
    mapping = {"svc": ["user:Lee@example.com", f"user:{SERVICE}"]}
    for extra in ({"dry_run": True}, {"preview_sha256": "0" * 64}):
        refused = await w.update(mapping, **extra)
        assert refused.status_code == 422, refused.text[:300]
        detail = refused.json()["detail"]
        assert detail["reason"] == "reads_as_person"
        assert detail["targets"] == ["user:lee@example.com"]
    body = {"org": w.org, "namespace": w.docs, "name": "drive"}
    seen = await w.post(w.admin(), "/v1/knowledge.source.inspect", body)
    assert seen.status_code == 200 and not seen.json().get("reads_as"), seen.text[:300]


async def test_a_target_that_becomes_a_person_admits_nothing(world):
    w = world
    token = w.bot_token()
    assert (await w.map({"svc": [f"user:{SERVICE}"]})).status_code == 200
    assert await w.reads(token)
    await _person(w, f"desk{w.bot}", SERVICE)
    aliases.invalidate_org(w.org)  # as a link does; else once the cached answer expires
    assert not await w.reads(token)
    body = {"org": w.org, "namespace": w.docs, "name": "drive"}
    seen = await w.post(w.admin(), "/v1/knowledge.source.inspect", body)
    assert seen.status_code == 200, seen.text[:300]
    assert seen.json()["reads_as_person"] == [f"user:{SERVICE}"]


async def test_a_target_proved_as_a_persons_alias_admits_nothing_at_once(world):
    """The alias write itself, not a hand-made invalidation, ends the bot's reads: a pending
    alias of the mapped address admits as before, and its proof makes the address a
    person's in this process at once."""
    from server.auth import alias_rows

    w = world
    token = w.bot_token()
    handle = f"desk{w.bot}"
    await _person(w, handle, f"{handle}@example.com")
    assert (await w.map({"svc": [f"user:{SERVICE}"]})).status_code == 200
    assert await w.reads(token)
    row, wrote = await alias_rows.claim(w.org, handle, SERVICE, entered_by="ana@example.com")
    assert wrote and row.state == alias_rows.PENDING
    assert await w.reads(token), "a pending alias proves nothing"
    proved = await alias_rows.prove(w.org, handle, row.alias_id, SERVICE)
    assert proved is not None and proved.state == alias_rows.VERIFIED
    assert not await w.reads(token)
    body = {"org": w.org, "namespace": w.docs, "name": "drive"}
    seen = await w.post(w.admin(), "/v1/knowledge.source.inspect", body)
    assert seen.status_code == 200, seen.text[:300]
    assert seen.json()["reads_as_person"] == [f"user:{SERVICE}"]


async def test_a_bot_dry_run_counts_what_its_labels_read_as_and_saves_nothing(world):
    w = world
    assert (await w.map({"svc": [f"group:{GROUP}", f"user:{SERVICE}"]})).status_code == 200
    body = {
        "name": w.bot,
        "org": w.org,
        "namespace_roles": [],
        "reads_as": ["svc", "svz"],
        "dry_run": True,
    }
    dry = await w.post(w.operator(), "/v1/admin/bots.create", body)
    assert dry.status_code == 200, dry.text[:400]
    desk = {"namespace": w.docs, "name": "drive"}
    assert dry.json() == {
        "client_id": w.bot,
        "dry_run": True,
        "reads_as": [
            {
                "label": "svc",
                "sources": [
                    {
                        **desk,
                        "targets": [
                            {"target": f"group:{GROUP}", "items": 1},
                            {"target": f"user:{SERVICE}", "items": 1},
                        ],
                    }
                ],
            },
            {"label": "svz", "sources": []},
        ],
        "reads_as_complete": True,
    }
    listed = await w.post(w.operator(), "/v1/admin/bots.list", {})
    [bot] = [b for b in listed.json()["bots"] if b["name"] == w.bot]
    assert [row["label"] for row in bot["reads_as"]] == ["svc"], "the dry run saved nothing"
    # A target Loom now knows as a person is marked as admitting nothing.
    await _person(w, f"desk{w.bot}", SERVICE)
    aliases.invalidate_org(w.org)
    again = await w.post(w.operator(), "/v1/admin/bots.create", body)
    [svc, _] = again.json()["reads_as"]
    assert svc["sources"][0]["targets"][1] == {
        "target": f"user:{SERVICE}",
        "items": 0,
        "refused": "reads_as_person",
    }
