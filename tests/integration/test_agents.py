"""Agents a workload trust tells apart, against a real ClickHouse and Keeper:
two first exchanges at once make one namespace, and a name the trust did not
make is never reached."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from server.auth import agents, machines
from server.core.ch import get_client, own_write_reads
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
async def ch() -> Any:
    client = get_client()
    await client.connect()
    yield client
    await client.disconnect()


def _row(**changed: Any) -> Any:
    return {
        "name": f"fleet{uuid.uuid4().hex[:6]}",
        "org": unique_org("agents"),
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
        **changed,
    }


async def _trust(**changed: Any) -> machines.Machine:
    """A trust, saved: `ensure_namespace` reads it again under its claim before it writes."""
    m = _row(**changed)
    await machines.save(m, by="it")
    return m


async def test_two_first_exchanges_make_one_namespace(ch: Any) -> None:
    m = await _trust()
    made = await asyncio.gather(*(agents.ensure_namespace(m, "a1") for _ in range(3)))
    assert set(made) == {f"{m['name']}-a1"}
    with own_write_reads():
        rows = await ch.query_all(
            "SELECT owner_email, tags FROM loom.namespaces FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": m["org"], "ns": made[0]},
        )
    assert [(r["owner_email"], list(r["tags"])) for r in rows] == [
        (f"sa:{m['name']}:a1", [f"machine:{m['name']}"])
    ]


async def test_a_namespace_someone_else_made_is_not_reached(ch: Any) -> None:
    from server.auth.self_signup import provision_account

    m = await _trust()
    await provision_account(
        org=m["org"], namespace=f"{m['name']}-a1", subject="lee", contact_email="lee@acme.io"
    )
    with pytest.raises(machines.Refused, match="not this trust's"):
        await agents.ensure_namespace(m, "a1")


async def test_a_lookup_over_its_budget_does_not_stop_the_agent(ch: Any) -> None:
    """A `namespace.get` of the agent's name before its first exchange, run over its
    latency budget, writes this row under the name."""
    from server.observability import events_stream

    m = await _trust()
    ns = f"{m['name']}-a1"
    reading = events_stream.to_event(
        events_stream.BUDGET_VIOLATION_KIND,
        {
            "event_type": "budget.violated",
            "org": m["org"],
            "namespace": ns,
            "actor": "control-plane",
            "operation": "namespace.get",
            "elapsed_ms": 45,
            "budget_ms": 30,
        },
    )
    await ch.insert(events_stream.TABLE, [reading], settings=dict(events_stream.COMMITTED))
    with own_write_reads():
        held = await ch.query_one(
            "SELECT count() AS n FROM loom.events WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": m["org"], "ns": ns},
        )
    assert held["n"] == 1
    assert await agents.ensure_namespace(m, "a1") == ns
    with own_write_reads():
        rows = await ch.query_all(
            "SELECT owner_email, tags FROM loom.namespaces FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            params={"org": m["org"], "ns": ns},
        )
    assert [(r["owner_email"], list(r["tags"])) for r in rows] == [
        (f"sa:{m['name']}:a1", [f"machine:{m['name']}"])
    ]


@pytest.mark.parametrize(
    ("table", "row"),
    [
        (
            "loom.memory",
            {"agent": "bot", "user_id": "-", "session_id": "-", "memory_key": "k", "value": "v"},
        ),
        # A run's ledger row holds its request and response, which the namespace serves back.
        ("loom.agent_runs", {"goal": "g"}),
    ],
)
async def test_data_or_a_run_under_the_name_with_no_row_stops_the_agent(
    ch: Any, table: str, row: dict[str, Any]
) -> None:
    from server.observability import events_stream

    m = await _trust()
    ns = f"{m['name']}-a1"
    await ch.insert(
        table, [{"org": m["org"], "namespace": ns, **row}], settings=dict(events_stream.COMMITTED)
    )
    with pytest.raises(machines.Refused, match="not this trust's"):
        await agents.ensure_namespace(m, "a1")


async def test_a_released_namespace_is_dropped_from_the_bots_naming_it(ch: Any) -> None:
    org, name = unique_org("agents"), f"bot{uuid.uuid4().hex[:6]}"
    bot: machines.Machine = {
        **_row(),
        "name": name,
        "org": org,
        "ns_roles": [("team-a", "writer"), ("team-b", "viewer")],
        "agent_claim": "",
    }
    await machines.save(bot, by="it")
    assert await machines.forget_namespace(org, "team-a", "it") == [name]
    kept = await machines.get(name)
    assert kept is not None and kept["ns_roles"] == [("team-b", "viewer")]
    assert kept["issuer"] == bot["issuer"]  # every other column carried forward


async def test_an_agent_is_never_a_sign_in_and_owns_its_namespace(ch: Any) -> None:
    from server.auth.login import resolve_identity_for_email

    m = await _trust()
    ns = await agents.ensure_namespace(m, "a1")
    with own_write_reads():
        grants = await ch.query_all(
            "SELECT subject, role FROM loom.namespace_grants FINAL WHERE org = {org:String} "
            "AND namespace = {ns:String} AND revoked_at IS NULL ORDER BY subject",
            params={"org": m["org"], "ns": ns},
        )
        nobody = await resolve_identity_for_email("")
    assert [(g["subject"], g["role"]) for g in grants] == [(f"sa:{m['name']}:a1", "admin")]
    assert nobody is None  # its row names no email to sign in with


async def test_two_new_agents_at_once_stay_within_the_trusts_limit(ch: Any) -> None:
    m = await _trust(max_agents=1)
    outcomes = await asyncio.gather(
        agents.ensure_namespace(m, "a1"),
        agents.ensure_namespace(m, "a2"),
        return_exceptions=True,
    )
    made = [o for o in outcomes if isinstance(o, str)]
    refused = [o for o in outcomes if isinstance(o, machines.Refused)]
    assert len(made) == 1 and len(refused) == 1, outcomes


async def test_two_overlapping_trusts_registered_at_once_save_one(ch: Any) -> None:
    from server.identity.app import account_admin

    issuer, tenant = f"https://issuer-{uuid.uuid4().hex[:6]}.example", uuid.uuid4().hex[:6]
    org = unique_org("agents")

    def trust(name: str) -> machines.Machine:
        return account_admin.bot_from(
            name=name,
            org=org,
            namespace_roles=[],
            issuer=issuer,
            audience="loom",
            claims=[f"tenant_id={tenant}"],
            agent_claim="agent_id",
        )

    a, b = f"tra{uuid.uuid4().hex[:6]}", f"trb{uuid.uuid4().hex[:6]}"
    outcomes = await asyncio.gather(
        account_admin.create_bot(trust(a), by="it", replace=False),
        account_admin.create_bot(trust(b), by="it", replace=False),
        return_exceptions=True,
    )
    refused = [o for o in outcomes if isinstance(o, ValueError)]
    assert len(refused) == 1, outcomes
    saved = [n for n in (a, b) if await machines.get(n) is not None]
    assert len(saved) == 1


async def test_an_agent_reads_what_another_lent_it_until_it_is_taken_back(ch: Any) -> None:
    # One way: a2 reads a1's namespace once a1 shares it, a1 never reads a2's,
    # and a1's unshare ends a2's claim at once, before its token runs out.
    from server.auth.authz import check_authorized
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.identity.api.models_grants import GrantsShareAgentInput, GrantsUnshareAgentInput
    from server.identity.app import agent_shares
    from server.identity.store import grants as grants_repo
    from server.operations.base import Role

    m = await _trust()
    a1 = await agents.ensure_namespace(m, "a1")
    a2 = await agents.ensure_namespace(m, "a2")

    def token(agent: str, ns_roles: list[tuple[str, str]]) -> AuthInfo:
        return AuthInfo(
            subject=agents.subject(m["name"], agent),
            org=m["org"],
            namespaces=tuple(ns for ns, _ in ns_roles),
            roles=(),
            is_service_account=True,
            ns_roles=tuple(ns_roles),
        )

    async def roles(agent: str) -> dict[str, str]:
        own = agents.namespace(m["name"], agent)
        with own_write_reads():
            return dict(await agents.with_grants(m, agent, [(own, "writer")]))

    try:
        set_current_auth(token("a1", [(a1, "writer")]))
        await agent_shares.handle_grants_share_agent(
            GrantsShareAgentInput(org=m["org"], namespace=a1, grantee="a2")
        )
        with own_write_reads():
            row = await grants_repo.find_any_grant(m["org"], a1, agents.subject(m["name"], "a2"))
        assert row is not None
        assert (row.role, row.granted_by, row.status) == (
            "viewer",
            agents.subject(m["name"], "a1"),
            "active",
        )
        assert await roles("a2") == {a2: "writer", a1: "viewer"}
        assert await roles("a1") == {a1: "writer"}

        reader = token("a2", list((await roles("a2")).items()))
        await check_authorized(reader, Role.VIEWER, m["org"], a1)
        with pytest.raises(PermissionError):
            await check_authorized(reader, Role.WRITER, m["org"], a1)

        await agent_shares.handle_grants_unshare_agent(
            GrantsUnshareAgentInput(org=m["org"], namespace=a1, grantee="a2")
        )
        with pytest.raises(PermissionError):
            await check_authorized(reader, Role.VIEWER, m["org"], a1)
        assert await roles("a2") == {a2: "writer"}
    finally:
        set_current_auth(None)


async def test_an_agent_neither_lowers_nor_takes_back_an_admins_grant(ch: Any) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.errors import PreconditionFailedError
    from server.identity.api.models_grants import (
        GrantsCreateInput,
        GrantsShareAgentInput,
        GrantsUnshareAgentInput,
    )
    from server.identity.app import agent_shares
    from server.identity.app.grants import handle_grants_create
    from server.identity.store import grants as grants_repo

    m = await _trust()
    a1 = await agents.ensure_namespace(m, "a1")
    a2 = agents.subject(m["name"], "a2")
    await handle_grants_create(
        GrantsCreateInput(org=m["org"], namespace=a1, subject=a2, role="writer")
    )
    try:
        set_current_auth(
            AuthInfo(
                subject=agents.subject(m["name"], "a1"),
                org=m["org"],
                namespaces=(a1,),
                roles=(),
                is_service_account=True,
                ns_roles=((a1, "writer"),),
            )
        )
        # Lower than the admin's: refused as the admin's, not as a downgrade
        # the agent could undo by unsharing.
        with pytest.raises(PreconditionFailedError, match="made by"):
            await agent_shares.handle_grants_share_agent(
                GrantsShareAgentInput(org=m["org"], namespace=a1, grantee="a2")
            )
        # At the same role it would make the row the agent's, to take back next.
        with pytest.raises(PreconditionFailedError):
            await agent_shares.handle_grants_share_agent(
                GrantsShareAgentInput(org=m["org"], namespace=a1, grantee="a2", role="writer")
            )
        with pytest.raises(PreconditionFailedError):
            await agent_shares.handle_grants_unshare_agent(
                GrantsUnshareAgentInput(org=m["org"], namespace=a1, grantee="a2")
            )
    finally:
        set_current_auth(None)
    with own_write_reads():
        row = await grants_repo.find_any_grant(m["org"], a1, a2)
    assert (
        row is not None
        and row.role == "writer"
        and row.granted_by != agents.subject(m["name"], "a1")
    )


async def test_a_share_never_takes_over_an_admins_lower_grant(ch: Any) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.errors import PreconditionFailedError
    from server.identity.api.models_grants import GrantsCreateInput, GrantsShareAgentInput
    from server.identity.app import agent_shares
    from server.identity.app.grants import handle_grants_create
    from server.identity.store import grants as grants_repo

    m = await _trust()
    a1 = await agents.ensure_namespace(m, "a1")
    a2 = agents.subject(m["name"], "a2")
    await handle_grants_create(
        GrantsCreateInput(org=m["org"], namespace=a1, subject=a2, role="viewer")
    )
    try:
        set_current_auth(
            AuthInfo(
                subject=agents.subject(m["name"], "a1"),
                org=m["org"],
                namespaces=(a1,),
                roles=(),
                is_service_account=True,
                ns_roles=((a1, "writer"),),
            )
        )
        with pytest.raises(PreconditionFailedError):  # higher than the admin's
            await agent_shares.handle_grants_share_agent(
                GrantsShareAgentInput(org=m["org"], namespace=a1, grantee="a2", role="writer")
            )
    finally:
        set_current_auth(None)
    with own_write_reads():
        row = await grants_repo.find_any_grant(m["org"], a1, a2)
    assert (
        row is not None
        and row.role == "viewer"
        and row.granted_by != agents.subject(m["name"], "a1")
    )


async def test_an_agent_settles_conflicts_in_its_own_namespace_only(ch: Any) -> None:
    # The owner grant its first exchange wrote admits an agent to conflicts.resolve on
    # its own namespace, which the exchange's token names as a writer's. A namespace an
    # admin granted it admin on refuses, as does another admin op, and its own once the
    # owner grant is gone. Admitted, it settles a flagged pair, and a `contract` on a
    # memory that is not flagged resolves nothing.
    import time

    from server.auth import oauth, revocation
    from server.auth.context import set_current_auth
    from server.auth.jwt import verify_token
    from server.code.app.member_writes import authorize_op
    from server.identity.api.models_grants import GrantsCreateInput, GrantsRevokeInput
    from server.identity.app.grants import handle_grants_create, handle_grants_revoke
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory import store as memory_repo
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app.conflicts_ops import handle_conflicts_resolve
    from server.memory.app.ops import handle_memory_link
    from server.memory.app.write import handle_memory_set
    from server.operations.registry import OPERATIONS_BY_NAME

    m = await _trust()
    org = m["org"]
    a1 = await agents.ensure_namespace(m, "a1")
    a2 = await agents.ensure_namespace(m, "a2")
    who = agents.subject(m["name"], "a1")
    resolve = OPERATIONS_BY_NAME["conflicts.resolve"]
    await handle_grants_create(GrantsCreateInput(org=org, namespace=a2, subject=who, role="admin"))
    since = int(time.time())
    with own_write_reads():
        issued = await oauth._machine_tokens(
            m, since, since + 600, {"by": "workload", "workload_sub": "a1"}, "a1", a1
        )
    await revocation.refresh()  # what every process loads before it verifies a token
    owner = verify_token(issued["access_token"])
    assert (owner.subject, dict(owner.ns_roles)) == (who, {a1: "writer", a2: "writer"})

    try:
        set_current_auth(owner)
        await authorize_op(owner, resolve, org=org, namespace=a1)
        with pytest.raises(PermissionError):
            await authorize_op(owner, resolve, org=org, namespace=a2)
        with pytest.raises(PermissionError):
            await authorize_op(owner, OPERATIONS_BY_NAME["memory.unlock"], org=org, namespace=a1)

        async def fact(key: str, value: str) -> str:
            row = MemorySetInput(org=org, namespace=a1, agent="a1", memory_key=key, value=value)
            return str((await handle_memory_set(row)).memory_id)

        async def settle(memory_id: str, decision: Any) -> Any:
            return await handle_conflicts_resolve(
                ConflictsResolveInput(org=org, namespace=a1, memory_id=memory_id, decision=decision)
            )

        async def statuses(*memory_ids: str) -> list[str | None]:
            rows = [
                await memory_repo.get_by_id(
                    i, org=org, namespace=a1, scope=WHOLE_NAMESPACE, strong=True
                )
                for i in memory_ids
            ]
            return [None if row is None else row.status for row in rows]

        kept = await fact("deploy_day", "Deploys go out on Friday.")
        dropped = await fact("deploy_day_before", "The release day is Thursday.")
        plain = await fact("on_call", "The on-call shift starts on Monday.")
        with own_write_reads():
            # A `contradicts` edge flags the two rows it joins, as a write's check does.
            await handle_memory_link(
                MemoryLinkInput(
                    org=org,
                    namespace=a1,
                    from_key="deploy_day",
                    to_key="deploy_day_before",
                    relation="contradicts",
                )
            )
            assert await statuses(kept, dropped, plain) == ["conflicted", "conflicted", "active"]
            nothing = await settle(plain, "contract")
            assert (nothing.resolved, nothing.affected_memory_ids) == (False, [])
            # The id as a client may spell it: the row kept is the one the store holds.
            done = await settle(kept.upper(), "revise")
            assert (done.resolved, done.affected_memory_ids) == (True, [dropped, kept])
            assert await statuses(kept, dropped, plain) == ["active", None, "active"]

        # A namespace keeps one admin, so another takes over before the agent's goes.
        set_current_auth(None)
        await handle_grants_create(
            GrantsCreateInput(org=org, namespace=a1, subject="curator", role="admin")
        )
        out = await handle_grants_revoke(GrantsRevokeInput(org=org, namespace=a1, subject=who))
        assert out.revoked
        with own_write_reads(), pytest.raises(PermissionError):
            await authorize_op(owner, resolve, org=org, namespace=a1)
    finally:
        set_current_auth(None)


async def test_the_owning_agent_records_no_decision_that_two_definitions_both_apply(
    ch: Any,
) -> None:
    # conflicts.resolve also records an admin's decision that two definitions of one name
    # both apply. The owner grant admits the agent to the op on its own namespace with a
    # writer's token, and that decision checks the admin role on the token itself: over
    # two definitions no conflict marks, the agent gets `resolved: false`, as for an
    # unknown memory, and no pair is recorded. Flagged by a `contradicts` edge, the same
    # two are a conflict it settles: the pair holds no hash, so the dispute stays open.
    import time

    from server.auth import oauth, revocation
    from server.auth.context import set_current_auth
    from server.auth.jwt import verify_token
    from server.code.app.member_writes import authorize_op
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.api.models_lifecycle import MemoryDefinitionsDisputesInput
    from server.memory.app.conflicts_ops import handle_conflicts_resolve
    from server.memory.app.definition_disputes import handle_memory_definitions_disputes
    from server.memory.app.ops import handle_memory_link
    from server.memory.app.write import handle_memory_set
    from server.memory.store import conflicts as conflicts_repo
    from server.operations.registry import OPERATIONS_BY_NAME

    m = await _trust()
    org = m["org"]
    a1 = await agents.ensure_namespace(m, "a1")
    who = agents.subject(m["name"], "a1")
    since = int(time.time())
    with own_write_reads():
        issued = await oauth._machine_tokens(
            m, since, since + 600, {"by": "workload", "workload_sub": "a1"}, "a1", a1
        )
    await revocation.refresh()  # what every process loads before it verifies a token
    owner = verify_token(issued["access_token"])
    assert (owner.subject, dict(owner.ns_roles)) == (who, {a1: "writer"})
    plain_key, finance_key = "definition/zz-active-user", "definition/active-user-finance"

    async def define(key: str, days: int) -> None:
        value = {"term": "Active user", "body": f"Signed in during the last {days} days."}
        await handle_memory_set(
            MemorySetInput(
                org=org,
                namespace=a1,
                agent="-",
                memory_key=key,
                value=value,
                memory_type="definition",
            )
        )

    async def dispute() -> Any:
        read = MemoryDefinitionsDisputesInput(org=org, namespace=a1)
        (found,) = (await handle_memory_definitions_disputes(read)).disputes
        return found

    async def allow_both(claims: dict[str, Any]) -> Any:
        plain, finance = claims[plain_key], claims[finance_key]
        return await handle_conflicts_resolve(
            ConflictsResolveInput(
                org=org,
                namespace=a1,
                memory_id=plain.memory_id,
                peer_id=finance.memory_id,
                decision="allow",
                reason="finance counts a longer window",
                approved_sha256=plain.content_sha256,
                peer_approved_sha256=finance.content_sha256,
            )
        )

    try:
        set_current_auth(owner)
        # The transports' gate admits the call: only the decision's own check refuses it.
        await authorize_op(owner, OPERATIONS_BY_NAME["conflicts.resolve"], org=org, namespace=a1)
        with own_write_reads():
            await define(plain_key, 30)
            await define(finance_key, 90)
            open_ = await dispute()
            assert (open_.state, open_.exceptions) == ("suspected", [])
            claims = {c.memory_key: c for c in open_.claims}

            refused = await allow_both(claims)
            assert (refused.resolved, refused.affected_memory_ids) == (False, [])
            assert await conflicts_repo.allowlist_list(org, a1, limit=10) == []

            # A `contradicts` edge flags the two rows it joins, as a write's check does.
            linked = await handle_memory_link(
                MemoryLinkInput(
                    org=org,
                    namespace=a1,
                    from_key=plain_key,
                    to_key=finance_key,
                    relation="contradicts",
                )
            )
            assert linked.conflict_opened
            settled = await allow_both(claims)
            assert settled.resolved is True and len(settled.affected_memory_ids) == 2
            assert settled.ignored_args == ["approved_sha256", "peer_approved_sha256"]
            (pair,) = await conflicts_repo.allowlist_list(org, a1, limit=10)
            assert (pair["memory_key_a"], pair["memory_key_b"]) == (finance_key, plain_key)
            assert pair["allowed_by"] == f"process:{who}"
            # The pair was allowed while settling a conflict: it is bound to no text.
            after = await dispute()
            assert (after.state, after.exceptions) == ("suspected", [])
    finally:
        set_current_auth(None)
