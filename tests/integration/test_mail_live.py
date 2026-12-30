# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""A person's own mail read live, never stored, through the real HTTP router in this
process, on the test's own ClickHouse and Postgres: one mapped registration shared with a
team, whose `connected` search operation calls the scripted `search_mail` tool through the
source worker's own live operation route (`tests/fixtures/live/companion.py`), with each
caller's own account on the worker.

- Each person's own sign-in session reads their own mail with their own account: the
  answer is cut to the reply with a handle, and holds nothing of the other's mail.
- A token the person minted with no sign-in session, a bot reading under the person's
  delegation, and a trusted caller acting for them strictly or by attribution, read
  `skipped: owner`; nothing is sent.
- A bot's own token, and a person with no account on the worker, read `skipped:
  identity`; nothing is sent.

After each case the namespace holds no document, chunk or vector, a canary in one
person's mail is in no table but `loom.live_handles`, in no log record and in no span, and
every handle row carries the principal of the caller it was cut for."""

from __future__ import annotations

import json
import logging
import time
from typing import Any
from uuid import uuid4

import pytest

from tests.fixtures.live.canary import assert_canary_absent
from tests.fixtures.live.companion import Companion
from tests.fixtures.live.companion import companion as companion  # the fixture
from tests.integration._eventually import acl_change_adopted_async
from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    post,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org
from tests.integration.fixtures_live import admin_token, registered
from tests.integration.test_live_mapped_ops import _captured_spans, _postgres_tables_holding
from tests.integration.test_pg_authority import pg_authority as pg_authority
from tests.integration.test_pg_authority import pg_conn as pg_conn

NS, NAME, OP = "team", "mail", "search_mail"
ANA, BEN, CORA = "ana", "ben", "cora"
# A trusted caller that sends `X-Loom-On-Behalf-Of`.
DESK = "mail-desk"
# Each person's mail: more than the reply holds, so every answer that reads it is cut.
MESSAGES = 60
REPLY_CHARS = 10_000
_TOOL: dict[str, Any] = {
    "name": OP,
    "inputSchema": {
        "type": "object",
        "properties": {"query": {"type": "string"}, "since": {"type": "string"}},
        "required": ["query"],
    },
    "outputSchema": {"type": "object"},
    "annotations": {"readOnlyHint": True},
}


def _mail(person: str, canary: str = "") -> list[dict[str, str]]:
    """`person`'s messages that match the search, the first holding `canary`."""
    return [
        {
            "from": f"sender{i}@example.org",
            "subject": f"{canary if i == 0 else ''} Launch plan {person} {i} {'x' * 300}".strip(),
            "date": f"2026-03-{1 + i % 28:02d}T09:15:00Z",
            "link": f"https://mail.example.com/{person}/{i}",
        }
        for i in range(MESSAGES)
    ]


class MailScene:
    """The org's shared mail registration, with A's and B's accounts enrolled, and what
    each case checks after it ran."""

    def __init__(self, served: Any, mint: Any, worker: Companion, pg: Any, ch: Any) -> None:
        self.served, self.mint, self.worker, self.pg, self.ch = served, mint, worker, pg, ch
        self.org = unique_org("mail-live")
        self.admin = admin_token(mint, self.org, NS, session=True)
        self.canary = f"cnry-{uuid4().hex}"
        # A bot a person delegates their reads to.
        self.bot = f"mail-assistant-{uuid4().hex[:8]}"
        self.caplog: pytest.LogCaptureFixture | None = None
        self.spans: Any = None

    async def register(self) -> None:
        self.worker.tools[OP] = _TOOL
        # What the approving admin's golden call reads with their own account: no message.
        self.worker.default[OP] = {"messages": []}
        await registered(
            self.served,
            self.admin,
            self.org,
            NS,
            name=NAME,
            spec="spec_mail_connected.json",
            engine="mapped",
            companion=self.worker,
            accounts=(ANA, BEN),
        )
        self.worker.answers[OP][self.worker.bearers[ANA]] = {"messages": _mail(ANA, self.canary)}
        self.worker.answers[OP][self.worker.bearers[BEN]] = {"messages": _mail(BEN)}

    def person(self, name: str, *, session: bool = True) -> str:
        """`name`'s token, a viewer of the namespace: their own sign-in session, or with
        `session` False a token they minted."""
        minted: str = self.mint(
            org=self.org,
            namespaces=[NS],
            roles=["viewer"],
            subject=name,
            is_service_account=False,
            session_id=str(uuid4()) if session else None,
        )
        return minted

    async def bot_registered(self) -> None:
        """The bot, active: a delegation token of one that is not is refused."""
        from server.auth import machines

        bot: Any = {
            "name": self.bot,
            "org": self.org,
            "ns_roles": [(NS, "viewer")],
            "public_keys": "",
            "issuer": "",
            "audience": "",
            "claims": {},
            "agent_claim": "",
            "jwks_uri": "",
            "max_token_s": 3600,
            "max_agents": 1,
            "max_access_token_s": machines.TOKEN_TTL,
            "platform_admin": False,
            "delegation": "consented",
            "read_only": False,
            "grants_only": False,
            "grants_only_max_role": "",
            "acting_for": "",
            "require_audience": False,
            "companion_writer": "",
            "declares_derivation": False,
            "isolates_contexts": False,
            "public_client": False,
            "client_id_url": "",
            "reads_as": [],
            "audience_groups": [],
            "redirect_uris": ["https://assistant.example.com/back"],
        }
        await machines.save(bot, by="it", active=True)

    def delegated(self, name: str) -> str:
        """A bot's token reading as `name` under their delegation, a viewer of the
        namespace, as the consent's token endpoint mints it."""
        from server.auth.jwt import mint_token

        consent = uuid4().hex
        return mint_token(
            subject=name,
            org=self.org,
            namespaces=[NS],
            roles=[],
            ns_roles={NS: "viewer"},
            ttl_seconds=600,
            is_service_account=False,
            parents=[consent],
            parent_subjects=[f"sa:{self.bot}"],
            parent_iats=[int(time.time())],
            creator=name,
            reads_as_creator=True,
            ceiling_bound=True,
            act=f"sa:{self.bot}",
            delegation_id=consent,
        )

    def desk(self, flags: dict[str, str] | None) -> str:
        """The trusted caller's own token, a viewer of the namespace, with `flags`."""
        from server.auth.jwt import mint_token

        return mint_token(
            subject=DESK,
            org=self.org,
            namespaces=[NS],
            roles=[],
            ns_roles={NS: "viewer"},
            ttl_seconds=600,
            bot_flags=flags,
        )

    async def read(self, bearer: str, **headers: str) -> dict[str, Any]:
        """The search's one call, as `bearer` sends it with `headers`."""
        body = {
            "org": self.org,
            "reply_chars": REPLY_CHARS,
            "calls": [{"op": f"{NS}/{NAME}/{OP}", "params": {"query": "launch"}, "id": "c"}],
        }
        answered = await self.served.post(
            "/v1/live.query",
            json=body,
            headers={"Authorization": f"Bearer {bearer}", **headers},
            timeout=60.0,
        )
        assert answered.status_code == 200, answered.text[:800]
        [result] = answered.json()["calls"]
        return dict(result)

    async def stored_nothing(self, handles: dict[str, str]) -> None:
        """Nothing of the mail read is kept but the pages of `handles`, each handle's
        pages under the principal of the bearer it maps to."""
        from server.auth.context import principal_of
        from server.auth.jwt import verify_token
        from server.core.ch import own_write_reads

        assert self.caplog is not None
        where = {"org": self.org, "ns": NS}
        with own_write_reads():
            for table in ("documents", "chunks", "chunk_vectors"):
                held = self.ch.query(
                    f"SELECT count() FROM loom.{table} "
                    "WHERE org = {org:String} AND namespace = {ns:String}",
                    parameters=where,
                ).result_rows[0][0]
                assert held == 0, table
            assert_canary_absent(
                self.ch,
                self.canary,
                logs=self.caplog.records,
                spans=self.spans.get_finished_spans(),
                allow=("loom.live_handles",),
            )
            pages = self.ch.query(
                "SELECT handle_id, groupUniqArray(principal) FROM loom.live_handles "
                "WHERE org = {org:String} GROUP BY handle_id",
                parameters=where,
            ).result_rows
        assert {h: list(p) for h, p in pages} == {
            h: [principal_of(verify_token(bearer))] for h, bearer in handles.items()
        }
        heads = await self.pg.fetchval(
            "SELECT count(*) FROM loom.knowledge_heads WHERE org = $1", self.org
        )
        assert heads == 0
        assert await _postgres_tables_holding(self.pg, self.org, self.canary) == []


@pytest.fixture
async def mail(
    pg_authority: str,
    served: Any,
    mint_test_token: Any,
    companion: Companion,
    pg_conn: Any,
    ch_client: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> MailScene:
    scene = MailScene(served, mint_test_token, companion, pg_conn, ch_client)
    scene.spans = _captured_spans(monkeypatch)
    caplog.set_level(logging.DEBUG)
    scene.caplog = caplog
    await scene.register()
    return scene


async def test_each_person_reads_their_own_mail_with_their_own_account(mail: MailScene) -> None:
    worker = mail.worker
    sent = len(worker.calls)
    ana_token, ben_token = mail.person(ANA), mail.person(BEN)
    ana = await mail.read(ana_token)
    ben = await mail.read(ben_token)
    for out in (ana, ben):
        assert out["status"] == "ok", out
        assert out["cut"]["reason"] == "reply_budget", out
        assert 0 < len(out["rows"]) < MESSAGES and out["handle"]["id"], out
    assert worker.calls[sent:] == [(OP, worker.bearers[ANA]), (OP, worker.bearers[BEN])]
    assert worker.bearers[ANA] != worker.bearers[BEN]
    # Each answer is its reader's own mail, and B's holds nothing of A's.
    assert {r["link"] for r in ana["rows"]} <= {m["link"] for m in _mail(ANA)}
    assert {r["link"] for r in ben["rows"]} <= {m["link"] for m in _mail(BEN)}
    assert mail.canary in json.dumps(ana["rows"])
    assert mail.canary not in json.dumps(ben)
    await mail.stored_nothing({ana["handle"]["id"]: ana_token, ben["handle"]["id"]: ben_token})


async def test_another_token_of_the_person_or_a_caller_acting_for_them_is_skipped_for_owner(
    mail: MailScene, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "trusted_callers", DESK)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    # A strict caller reads within the person's live grants: A holds one, so the leg's
    # identity, not the namespace, is what refuses.
    granted = await post(
        mail.served,
        mail.admin,
        "grants.create",
        {"org": mail.org, "namespace": NS, "subject": ANA, "role": "viewer"},
    )
    assert granted.status_code == 200, granted.text[:800]
    await mail.bot_registered()
    await acl_change_adopted_async()
    sent = len(mail.worker.calls)
    for name, bearer, headers in (
        ("a token A minted", mail.person(ANA, session=False), {}),
        ("a delegated bot of A", mail.delegated(ANA), {}),
        ("strict acting-for", mail.desk({"acting_for": "strict"}), {"X-Loom-On-Behalf-Of": ANA}),
        ("attribution acting-for", mail.desk(None), {"X-Loom-On-Behalf-Of": ANA}),
    ):
        out = await mail.read(bearer, **headers)
        assert (out["status"], out["reason"]) == ("skipped", "owner"), (name, out)
        assert not out.get("rows"), (name, out)
    assert len(mail.worker.calls) == sent
    await mail.stored_nothing({})


async def test_a_bots_own_token_is_skipped_for_identity(mail: MailScene) -> None:
    sent = len(mail.worker.calls)
    out = await mail.read(token(mail.mint, mail.org, NS, "viewer"))
    assert (out["status"], out["reason"]) == ("skipped", "identity"), out
    assert not out.get("rows"), out
    assert len(mail.worker.calls) == sent
    await mail.stored_nothing({})


async def test_a_person_with_no_account_is_skipped_for_identity(mail: MailScene) -> None:
    sent = len(mail.worker.calls)
    out = await mail.read(mail.person(CORA))
    assert (out["status"], out["reason"]) == ("skipped", "identity"), out
    assert not out.get("rows"), out
    assert len(mail.worker.calls) == sent
    await mail.stored_nothing({})
