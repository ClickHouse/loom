"""`claim_release` retires a claim: grants revoked, the credential cleared, the row kept (and the name reserved) with every other column carried forward.

Only an org admin of the namespace's org may release it; a restricted namespace needs an org
admin's own token of its org or the caller's own direct admin grant, and is otherwise
answered like a missing name; the directory row keeps every column but the claim. Hermetic:
ClickHouse and the classification are faked.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException

from server.auth import revocation
from server.auth.jwt import mint_token
from server.core.errors import LoomServerError
from server.core.principals import actor_for
from server.identity.app import account_admin
from server.identity.app import claim_release as cr
from server.identity.app import namespace_classification as nc
from server.settings import settings

# A grant's expiry and reason, as the release reads each live grant.
_UNENDED = {"expires_at": None, "reason": ""}

_REAL_IS_RESTRICTED = nc.is_restricted

_ROW: dict[str, Any] = {
    "org": "acme",
    "namespace": "repo-x",
    "owner_email": "alice",
    "contact_email": "alice@acme.io",
    "password_hash": "$argon2id$…",
    "kind": "code",
    "classification": "standard",
    "join_policy": "approval",
    "retention_days": 90,
    "active": True,
    "created_at": datetime(2026, 1, 1),
    "updated_at": datetime(2026, 1, 2),
}


class _CH:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self.row = row
        self.inserts: dict[str, list[dict[str, Any]]] = {}

    async def query_one(self, sql: str, params: Any = None) -> Any:
        if "max(version)" in sql:  # `next_version`'s read for the sso_links row
            return {"v": time.time_ns()}
        return dict(self.row) if self.row else None

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        if "sso_links" in sql:
            return [{"email": "alice@example.com"}]  # linked for SSO before the release
        if "machine_identities" in sql:
            return []  # no bot names the namespace
        return [{"subject": "alice", "role": "admin", "granted_by": "alice", **_UNENDED}]

    async def insert(self, table: str, rows: list[dict[str, Any]], **k: Any) -> None:
        self.inserts.setdefault(table, []).extend(rows)


class _Req:
    def __init__(self, token: str = "") -> None:
        self.headers = {"Authorization": f"Bearer {token}"} if token else {}


@pytest.fixture()
def env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    monkeypatch.setattr(revocation, "_loaded", True)
    state: dict[str, Any] = {"restricted": False, "allows": False}

    async def is_restricted(org: str, ns: str) -> bool:
        return bool(state["restricted"])

    async def allows(*a: Any) -> bool:
        return bool(state["allows"])

    monkeypatch.setattr(nc, "is_restricted", is_restricted)
    monkeypatch.setattr("server.auth.authz.restricted_allows", allows)
    waited: list[datetime] = []

    async def wait(cutoff: datetime) -> None:
        waited.append(cutoff)

    monkeypatch.setattr(revocation, "wait_out", wait)
    state["waited"] = waited

    def run(
        token: str, row: dict[str, Any] | None = _ROW, org: str = "acme", namespace: str = "repo-x"
    ) -> tuple[Any, _CH]:
        ch = _CH(row)
        monkeypatch.setattr(cr, "get_client", lambda: ch)
        inp = cr.ClaimReleaseInput(org=org, namespace=namespace)
        return asyncio.run(cr.claim_release(inp, _Req(token))), ch  # type: ignore[arg-type]

    return run, state


def _tok(roles: list[str], org: str = "acme") -> str:
    return mint_token("op", org, ["*"], roles)


def _third_party_session() -> str:
    """An org admin's token of the org in a third-party client's session: it holds
    org_admin, but its principal does not use it itself, so it administers no access."""
    return mint_token("op", "acme", ["*"], ["org_admin"], session_id="s", first_party=False)


def _status(run: Any, *a: Any, **k: Any) -> int:
    # The auth gates refuse with an HTTPException; a name the caller may not release is
    # refused with the NamespaceNotFoundError a missing one gets.
    with pytest.raises((HTTPException, LoomServerError)) as ei:
        run(*a, **k)
    return ei.value.status_code


def test_the_release_keeps_every_column_but_the_claim(env: Any) -> None:
    run, _ = env
    out, ch = run(_tok(["org_admin"]))
    assert out.released and out.previous_owner == "alice" and out.grants_revoked == 1
    # Its SSO link goes too: a next holder of the name is not who linked it.
    (link,) = ch.inserts["loom.sso_links"]
    assert (link["email"], link["linked"]) == ("alice@example.com", 0)
    (row,) = ch.inserts["loom.namespaces"]
    assert {k: row[k] for k in ("owner_email", "contact_email", "password_hash", "active")} == {
        "owner_email": "",
        "contact_email": "",
        "password_hash": "",
        "active": False,
    }
    for kept in ("kind", "classification", "join_policy", "retention_days", "created_at"):
        assert row[kept] == _ROW[kept], kept
    assert ch.inserts["loom.namespace_grants"][0]["revoked_at"] is not None


@pytest.mark.parametrize(
    ("token", "status"),
    [("", 401), ("not-a-jwt", 401), (None, 403), ("admin", 403)],
    ids=["no-bearer", "garbage", "writer", "namespace-admin"],
)
def test_only_an_org_admin_may_release(env: Any, token: str | None, status: int) -> None:
    run, _ = env
    tok = {None: _tok(["writer"]), "admin": _tok(["admin"])}.get(token, token)
    assert _status(run, tok) == status


def test_an_org_admin_of_another_org_is_refused(env: Any) -> None:
    run, _ = env
    assert _status(run, _tok(["org_admin"], org="other")) == 403


@pytest.mark.parametrize("org", ["ops", "acme"])
def test_a_platform_admin_is_refused(env: Any, org: str) -> None:
    """A claim is the org's: the operations role releases none, in its own org or
    another."""
    run, _ = env
    assert _status(run, _tok(["platform_admin"], org=org)) == 403


def test_a_restricted_namespace_is_answered_like_a_missing_one(env: Any) -> None:
    """An org admin's own token of the org administers access on every namespace of it; any
    other org admin's token releases a restricted one only where the restricted gate admits
    it."""
    run, state = env
    state["restricted"] = True
    assert run(_tok(["org_admin"]))[0].released
    assert _status(run, _third_party_session()) == 404
    assert _status(run, _third_party_session(), row=None) == 404
    state["allows"] = True  # a direct admin grant + a claim naming it
    assert run(_third_party_session())[0].released


def test_a_release_of_a_restricted_namespace_writes_the_access_audit_row(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, _ = env
    rows: list[tuple[str, dict[str, Any]]] = []

    async def emit(event_type: str, **kw: Any) -> str:
        rows.append((event_type, kw))
        return "hash"

    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr(settings, "restricted_audit_inline", True)

    class _Directory:  # the classification read, which fills the snapshot the row reads
        _client = object()

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, str]]:
            return [{"namespace": "repo-x", "restricted": True, "closed": False}]

    monkeypatch.setattr(nc, "is_restricted", _REAL_IS_RESTRICTED)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Directory())
    monkeypatch.setattr(nc, "_cache", {})  # cold, and restored after the test
    assert _status(run, _third_party_session()) == 404
    assert rows == []  # refused: nothing was reached
    assert run(_tok(["org_admin"]))[0].released
    ((event, kw),) = rows
    assert event == "namespace.restricted_access"
    assert (kw["org"], kw["namespace"]) == ("acme", "repo-x")
    assert kw["subject"]["op"] == "admin.claim_release"
    assert (kw["subject"]["transport"], kw["subject"]["roles"]) == ("http", ["org_admin"])
    assert kw["actor"] == actor_for("op", is_service_account=True)  # `_tok` mints a service account


def test_an_unreadable_classification_is_answered_like_a_missing_namespace(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.directory import ClassificationUnavailable

    async def unreadable(org: str, ns: str) -> bool:
        raise ClassificationUnavailable(org)

    monkeypatch.setattr(nc, "is_restricted", unreadable)
    run, _ = env
    assert _status(run, _tok(["org_admin"])) == 404


def test_a_collection_is_answered_like_a_missing_namespace(env: Any) -> None:
    """No org role reaches a collection, and its name may carry an end user's id."""
    run, _ = env
    assert _status(run, _tok(["org_admin"]), namespace="col-u-alice") == 404


def test_a_row_restricted_after_the_snapshot_is_answered_like_a_missing_one(env: Any) -> None:
    run, _ = env
    fresh = dict(_ROW, classification="restricted")
    assert _status(run, _third_party_session(), row=fresh) == 404
    assert run(_tok(["org_admin"]), row=fresh)[0].released


def test_auth_off_releases_as_local(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = env
    monkeypatch.setattr(settings, "identity_provider", "single-user")
    _, ch = run("")
    assert ch.inserts["loom.namespaces"][0]["description"].startswith("Released by local")


def test_a_release_names_the_agent_owning_the_namespace() -> None:
    row = {"tags": ["machine:fleet"], "owner_email": "sa:fleet:a1"}
    assert cr._agent_owner(row) == "sa:fleet:a1"
    forged = {"tags": ["machine:fleet"], "owner_email": "lee"}  # a person's, marked by hand
    # Never the person's own sessions.
    assert cr._agent_owner(forged) == ""


def test_the_cutoff_is_waited_out_after_the_claim_is_let_go(env: Any, monkeypatch) -> None:
    # Held through the wait, the claim would make a password set on the
    # namespace wait and fail busy, and eat the release's own claim budget.
    from contextlib import asynccontextmanager

    from server.auth import grant_claims, machines

    run, _ = env
    events: list[str] = []

    @asynccontextmanager
    async def claim(org: str, ns: str) -> Any:
        events.append("claimed")
        yield
        events.append("let go")

    async def naming(org: str, ns: str, *, ch: Any) -> list[str]:
        return ["triage"]

    async def forget(org: str, ns: str, *, ch: Any) -> list[str]:
        return ["triage"]

    async def end_tokens(subject: str, **k: Any) -> datetime:
        return datetime(2026, 1, 3)

    async def wait(cutoff: datetime) -> None:
        events.append("waited")

    monkeypatch.setattr(grant_claims, "account_change", claim)
    monkeypatch.setattr(machines, "naming", naming)
    monkeypatch.setattr(machines, "forget_namespace", forget)
    monkeypatch.setattr(account_admin, "end_tokens", end_tokens)
    monkeypatch.setattr(revocation, "wait_out", wait)
    assert run(_tok(["org_admin"]))[0].released
    assert events == ["claimed", "let go", "waited"]


_AGENT_ROW = {**_ROW, "tags": ["machine:fleet"], "owner_email": "sa:fleet:a1"}


def _release(ch: _CH) -> Any:
    return cr.release_claim(org="acme", namespace="repo-x", reason="", actor_subject="op", ch=ch)


def test_a_release_whose_bot_cutoff_fails_keeps_what_a_retry_needs(env: Any, monkeypatch) -> None:
    # The bots still name the namespace after the row is rewritten: a retry
    # reading the released row must still find them, and cut them off.
    from server.auth import machines

    forgotten: list[str] = []
    ended: list[str] = []

    async def naming(org: str, ns: str, *, ch: Any) -> list[str]:
        return [] if forgotten else ["triage"]

    async def forget(org: str, ns: str, *, ch: Any) -> list[str]:
        forgotten.append(ns)
        return ["triage"]

    async def down(subject: str, **k: Any) -> datetime:
        if subject == "sa:triage":
            raise RuntimeError("ClickHouse away")
        ended.append(subject)
        return datetime(2026, 1, 3)

    monkeypatch.setattr(machines, "naming", naming)
    monkeypatch.setattr(machines, "forget_namespace", forget)
    monkeypatch.setattr(account_admin, "end_tokens", down)
    ch = _CH(_AGENT_ROW)
    with pytest.raises(RuntimeError):
        asyncio.run(_release(ch))
    assert ended == ["sa:fleet:a1"] and forgotten == []
    (released,) = ch.inserts["loom.namespaces"]

    async def end_tokens(subject: str, **k: Any) -> datetime:
        ended.append(subject)
        return datetime(2026, 1, 3)

    monkeypatch.setattr(account_admin, "end_tokens", end_tokens)
    ended.clear()
    out = asyncio.run(_release(_CH(released)))  # the retry reads the rewritten row
    assert out is not None
    assert out.released and forgotten == ["repo-x"]
    assert ended == ["sa:triage"]  # the agent was cut off by the first pass


def test_the_bots_cutoff_is_taken_after_the_row_insert_returns(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bot's exchange reads its live namespaces sequentially: one that read
    # before the insert returned dates its token earlier, and one after gets
    # none of this namespace. The agent is cut off before its row changes.
    from server.auth import machines

    run, _ = env
    start = datetime(2026, 1, 3, 12, 0, 0, tzinfo=UTC)
    clock = [start]
    events: list[tuple[str, datetime]] = []

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            return clock[0]

    async def naming(org: str, ns: str, *, ch: Any) -> list[str]:
        return ["triage"]

    async def forget(org: str, ns: str, *, ch: Any) -> list[str]:
        events.append(("forget", clock[0]))
        return ["triage"]

    async def cut_off(subject: str, *, issued_before: datetime, **k: Any) -> None:
        events.append((subject, issued_before))

    plain_insert = _CH.insert

    async def slow_insert(self: _CH, table: str, rows: list[dict[str, Any]], **k: Any) -> None:
        await plain_insert(self, table, rows, **k)
        if table == "loom.namespaces":
            clock[0] += timedelta(seconds=8)  # a slow insert
            events.append(("row", clock[0]))

    monkeypatch.setattr(revocation, "datetime", _Clock)
    monkeypatch.setattr(machines, "naming", naming)
    monkeypatch.setattr(machines, "forget_namespace", forget)
    monkeypatch.setattr(revocation, "cut_off", cut_off)
    monkeypatch.setattr(_CH, "insert", slow_insert)
    assert run(_tok(["org_admin"]), row=_AGENT_ROW)[0].released
    assert [e for e, _ in events] == ["sa:fleet:a1", "row", "sa:triage", "forget"]
    returned, bots_cutoff = events[1][1], events[2][1]
    # Minted the second the insert returned, on a replica ahead by the skew.
    assert returned + timedelta(seconds=revocation.CLOCK_SKEW_S) < bots_cutoff
    # And the wait is on the last cutoff, a few seconds out, not the claim's deadline.
    (waited,) = env[1]["waited"]
    assert waited == bots_cutoff
    assert bots_cutoff - returned <= timedelta(seconds=1 + revocation.CLOCK_SKEW_S)


def test_a_release_failing_after_its_row_is_rewritten_says_to_retry(
    env: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Cut off at the claim's deadline before the bots' cutoff: their tokens
    # keep the namespace until a retry ends them.
    from server.auth import machines
    from server.core.errors import BackendUnavailableError

    async def naming(org: str, ns: str, *, ch: Any) -> list[str]:
        return ["triage"]

    async def deadline(subject: str, **k: Any) -> datetime:
        raise BackendUnavailableError("the change did not finish in time", operation="grant_change")

    monkeypatch.setattr(machines, "naming", naming)
    monkeypatch.setattr(account_admin, "end_tokens", deadline)
    ch = _CH(_ROW)
    with caplog.at_level("WARNING"), pytest.raises(BackendUnavailableError) as failed:
        asyncio.run(_release(ch))
    assert "loom.namespaces" in ch.inserts
    assert "retry it" in failed.value.message and "bots' tokens" in failed.value.message
    assert "retry it to end its bots' tokens" in caplog.text


def test_a_release_failing_before_its_row_is_rewritten_warns_of_nothing(
    env: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.auth import machines

    async def down(org: str, ns: str, *, ch: Any) -> list[str]:
        raise RuntimeError("ClickHouse away")

    monkeypatch.setattr(machines, "naming", down)
    ch = _CH(_ROW)
    with caplog.at_level("WARNING"), pytest.raises(RuntimeError):
        asyncio.run(_release(ch))
    assert "loom.namespaces" not in ch.inserts and "claim_release" not in caplog.text


def test_under_postgres_a_release_waits_on_its_mirror_row_after_every_step(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A sender slower than the wait answers 503 PUBLICATION_PENDING, which tells the caller
    # not to repeat the call: the bots' cutoffs and the forgotten links ran first.
    from server.auth import machines, namespace_rows, sso_links
    from server.core import grant_cache, pg_lease, pg_mirrors, pg_registry

    steps: list[Any] = []

    @contextlib.asynccontextmanager
    async def writing() -> AsyncIterator[Any]:
        yield SimpleNamespace(conn=None)

    async def fetch(conn: Any, org: str, namespace: str, **k: Any) -> dict[str, Any]:
        return dict(_ROW)

    async def put(
        w: Any, rows: list[Any], *, grants: bool = False, keep_date: bool = False
    ) -> dict[str, list[int]]:
        assert not keep_date  # a release is a writer's change, dated by the clock
        steps.append(("put", grants))
        return {"acme": [7]}

    async def naming(org: str, ns: str, *, ch: Any) -> list[str]:
        return ["triage"]

    async def end_tokens(subject: str, **k: Any) -> datetime:
        steps.append(("end_tokens", subject))
        return datetime.now(UTC)

    async def forget_links(org: str, namespace: str, by: str, *, ch: Any = None) -> None:
        steps.append("forget_links")

    async def forget_bots(org: str, namespace: str, *, ch: Any = None) -> list[str]:
        steps.append("forget_bots")
        return []

    async def landed(org: str, seqs: list[int]) -> None:
        steps.append(("landed", org, seqs))
        raise pg_lease.PublicationPending()

    async def live_grants(sql: str, *args: Any) -> list[dict[str, Any]]:
        return [
            {"subject": "alice", "role": "admin", "granted_by": "alice", **_UNENDED}
        ]  # from the head

    monkeypatch.setattr(cr, "pg", SimpleNamespace(enabled=lambda: True, fetch_rows=live_grants))
    monkeypatch.setattr(namespace_rows, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(grant_cache, "writing", writing)
    monkeypatch.setattr(pg_registry, "fetch", fetch)
    monkeypatch.setattr(pg_registry, "put", put)
    monkeypatch.setattr(machines, "naming", naming)
    monkeypatch.setattr(account_admin, "end_tokens", end_tokens)
    monkeypatch.setattr(sso_links, "forget_account", forget_links)
    monkeypatch.setattr(machines, "forget_namespace", forget_bots)
    monkeypatch.setattr(pg_mirrors, "landed", landed)
    with pytest.raises(pg_lease.PublicationPending):
        asyncio.run(_release(_CH(_ROW)))
    assert steps == [
        ("put", True),
        ("end_tokens", machines.subject("triage")),
        "forget_links",
        "forget_bots",
        ("landed", "acme", [7]),
    ]


@pytest.mark.parametrize("cell", [True, False])
def test_a_retry_takes_the_address_the_first_release_cleared_off_the_router_index(
    env: Any, monkeypatch: pytest.MonkeyPatch, cell: bool
) -> None:
    # A release cut off after its row was rewritten is finished by a retry, which reads
    # the rewritten row: its contact is blank, and the addresses the first pass cleared
    # are kept in released_aliases beside the login handle, an older alias's too. One
    # that a live email grant still holds comes back invited. With no router nothing is
    # posted.
    from server.auth import identity_index, sso_links

    posted: list[tuple[str, str]] = []

    async def named(org: str, email: str) -> bool:
        return False  # no other active account names it

    async def granted(org: str, email: str) -> bool:
        return email == "inv@acme.io"

    async def remove(email: str, org: str, *, settled: bool = False) -> None:
        posted.append(("remove", email))

    async def invited(email: str, org: str) -> None:
        posted.append(("invited", email))

    async def away(*a: Any, **k: Any) -> None:
        raise RuntimeError("ClickHouse away")

    forget_account = sso_links.forget_account
    monkeypatch.setattr(identity_index, "on", lambda: cell)
    monkeypatch.setattr(identity_index, "named", named)
    monkeypatch.setattr(identity_index, "granted", granted)
    monkeypatch.setattr(identity_index, "removed", remove)
    monkeypatch.setattr(identity_index, "invited", invited)
    monkeypatch.setattr(sso_links, "forget_account", away)
    ch = _CH({**_ROW, "released_aliases": ["inv@acme.io"]})
    with pytest.raises(RuntimeError):
        asyncio.run(_release(ch))
    (released,) = ch.inserts["loom.namespaces"]
    assert released["owner_email"] == released["contact_email"] == ""
    assert released["released_aliases"] == ["alice", "alice@acme.io", "inv@acme.io"]
    assert posted == []

    monkeypatch.setattr(sso_links, "forget_account", forget_account)
    assert asyncio.run(_release(_CH(released))) is not None
    retried = [("remove", "alice@acme.io"), ("remove", "inv@acme.io"), ("invited", "inv@acme.io")]
    assert posted == (retried if cell else [])


@pytest.mark.parametrize(
    ("row", "addresses"),
    [
        # A first release: its contact alone, as an older alias is no longer its address.
        ({**_ROW, "released_aliases": ["ann", "ann@x.com"]}, ["alice@acme.io"]),
        # A row an earlier release cleared: the addresses it kept, never a blank one.
        (
            {
                **_ROW,
                "owner_email": "",
                "contact_email": "",
                "active": False,
                "released_aliases": ["ann@x.com", "ann"],
            },
            ["ann@x.com"],
        ),
        # A released row registered again with no owner and no email: active, so not a
        # retry, and the addresses the earlier release kept were never its own.
        (
            {
                **_ROW,
                "owner_email": "",
                "contact_email": "",
                "released_aliases": ["ann@x.com", "ann"],
            },
            [],
        ),
        # A released row registered again under another owner, with no email: a first
        # release, and the addresses the earlier one kept were never this owner's.
        (
            {
                **_ROW,
                "owner_email": "bob",
                "contact_email": "",
                "released_aliases": ["ann", "ann@x.com"],
            },
            [],
        ),
        # An account that never had an address hands the index nothing.
        ({**_ROW, "contact_email": ""}, []),
    ],
)
def test_a_release_hands_the_index_and_the_alias_cache_the_addresses_it_cleared(
    env: Any, monkeypatch: pytest.MonkeyPatch, row: dict[str, Any], addresses: list[str]
) -> None:
    from server.auth import aliases, identity_index

    gone: list[str] = []
    invalidated: list[list[str]] = []

    async def account_gone(email: str, org: str) -> None:
        gone.append(email)

    monkeypatch.setattr(identity_index, "account_gone", account_gone)
    monkeypatch.setattr(aliases, "invalidate", lambda org, names: invalidated.append(list(names)))
    assert asyncio.run(_release(_CH(row))) is not None
    assert gone == addresses
    assert invalidated == [[row["owner_email"], *addresses]]
