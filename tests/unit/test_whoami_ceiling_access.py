"""`/v1/whoami?ceiling_access=true`: for a trusted caller, each namespace of its own
namespace roles with `open` (everyone there or above, or the public principal there) and
`granted` (a live grant to a person or a group there or above), less the restricted ones
the restricted gate does not admit it to read. Characterized on a bare app with the auth
routes, the grant maps, the collection tree and the restricted set stubbed, and the one
statement and the gate's direct grants answered from a grants table held here."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

import server.auth.revocation as rev
from server.auth import authz, bot_flags, ceiling_access, namespace_labels, routes, sharing
from server.auth.directory import ClassificationUnavailable
from server.auth.fail_closed import note_unreadable
from server.auth.jwt import mint_token
from server.core import ch_schema_guard, grant_cache
from server.core.schema import status
from server.identity.app import namespace_classification
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

BOT = "sa:chat"
# (namespace, subject, live): the grants table the statement reads. Everyone, a group, an
# agent and the public principal hold grants on collections only (`col-`), as the grant
# write enforces; an ordinary namespace holds a person's or a service account's.
_GRANTS: list[tuple[str, str, bool]] = [
    ("col-open", "everyone", True),
    ("col-ledger", "group:finance", True),
    ("col-bots", "sa:triage", True),
    ("col-bots", "agent:sa:triage:runner", True),
    ("col-bots", "Public", True),
    ("notes", "ada@example.com", True),
    ("reports", "sa:triage", True),
    ("revoked-ns", "ada@example.com", False),
    ("col-team", "everyone", True),
    ("col-team", "ada@example.com", True),
    ("col-pub", "public", True),
    ("col-pub-ns", "public", True),
    ("vault", "ada@example.com", True),
    ("vault", BOT, True),
    ("vault-bots", BOT, True),
    ("sealed", "bob@example.com", True),
]
# child -> parent: the collection tree, which holds collections only.
_TREE = {"col-team-docs": "col-team", "col-pub-docs": "col-pub"}
_RANKS = {"everyone": 1, "public": 1}
# The directory's restricted set. A collection in it is gated by its grants all the same.
_RESTRICTED = frozenset({"vault", "vault-bots", "sealed", "col-team-docs"})


def _client() -> TestClient:
    app = FastAPI()
    routes.attach(app)
    return TestClient(app)


def _rows(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """The statement's WHERE over `_GRANTS`, from the parameters it binds."""
    names = {n for k, v in params.items() if k.startswith("names") for n in v}
    hits = {
        ns
        for ns, subject, live in _GRANTS
        if live
        and ns in names
        and subject.lower() not in params["not_persons"]
        and not subject.lower().startswith((params["sa"], params["agent"]))
    }
    return [{"namespace": ns} for ns in sorted(hits)][: params["n"]]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    ch = RecordingCH().on("loom.namespace_grants", _rows)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(rev, "_loaded", True)
    monkeypatch.setattr(settings, "trusted_callers", BOT)

    async def tree(_org: str) -> sharing.Tree:
        return sharing.Tree(parent=dict(_TREE))

    async def grant_map(_org: str, subject: str) -> grant_cache.GrantMap:
        if subject not in _RANKS:
            return grant_cache.GrantMap(ranks={})
        held = {ns for ns, s, live in _GRANTS if live and s.lower() == subject}
        return grant_cache.GrantMap(ranks=dict.fromkeys(held, _RANKS[subject]))

    async def restricted_set(_org: str) -> frozenset[str]:
        return _RESTRICTED

    async def grant_role_for(_org: str, namespace: str, subject: str) -> Role | None:
        """The restricted gate's direct grant: the subject's own, on the namespace itself."""
        return Role.VIEWER if (namespace, subject, True) in _GRANTS else None

    monkeypatch.setattr(sharing, "tree", tree)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(namespace_classification, "restricted_set", restricted_set)
    # whoami's `bot_flags`, `write_labels` and `private_notes` read the fleet through the
    # process's own client, whose schema guard can send its ledger read to `ch`: not under test.
    monkeypatch.setattr(bot_flags, "state", AsyncMock(return_value="enforced"))
    monkeypatch.setattr(namespace_labels, "capability", AsyncMock(return_value="enforced"))
    available = {"available": True, "why": "", "fix": ""}
    monkeypatch.setattr(routes, "_private_notes_check", AsyncMock(return_value=available))
    # `declassifies` reads the org's label sets through `ch`, and `publication_requests` its
    # open requests: not under test either.
    monkeypatch.setattr(namespace_labels, "declassifies", AsyncMock(return_value=False))
    monkeypatch.setattr(namespace_labels, "publication_requests", AsyncMock(return_value=0))
    # Both caches start cold, so a fleet read whoami gains later lands in `ch` in every case.
    monkeypatch.setitem(ch_schema_guard._schema_guard, "at", None)
    monkeypatch.setitem(status._cache, "value", None)
    monkeypatch.setattr(authz, "grant_role_for", grant_role_for)
    return ch


def _whoami(subject: str, ns_roles: dict[str, str], query: str = "?ceiling_access=true") -> Any:
    token = mint_token(
        subject=subject, org="acme", namespaces=list(ns_roles), roles=[], ns_roles=ns_roles
    )
    return _client().get(f"/v1/whoami{query}", headers={"Authorization": f"Bearer {token}"})


def _ceiling(body: dict[str, Any]) -> dict[str, tuple[bool, bool]]:
    return {a["namespace"]: (a["open"], a["granted"]) for a in body["ceiling_access"]}


def test_each_namespace_says_whether_it_is_open_and_whether_a_person_holds_a_grant(
    world: RecordingCH,
) -> None:
    """Fails when everyone's grant does not open a collection, when a group's or a
    person's grant does not count as granted, or when a bot's, an agent's, the public
    principal's or a revoked grant counts as a person's."""
    names = ["col-open", "col-ledger", "col-bots", "notes", "reports", "revoked-ns"]
    r = _whoami(BOT, dict.fromkeys(names, "viewer"))
    assert r.status_code == 200, r.text
    assert _ceiling(r.json()) == {
        "col-bots": (True, False),
        "col-ledger": (False, True),
        "col-open": (True, False),
        "notes": (False, True),
        "reports": (False, False),
        "revoked-ns": (False, False),
    }


def test_a_collection_above_opens_and_grants_for_everyone_but_the_public_principal(
    world: RecordingCH,
) -> None:
    """Fails when a grant on a collection above is not inherited, or when a public grant
    on a collection above opens a namespace below it (a public grant opens only the
    collection it names)."""
    r = _whoami(BOT, {"col-team-docs": "viewer", "col-pub-docs": "viewer", "col-pub-ns": "viewer"})
    assert _ceiling(r.json()) == {
        "col-pub-docs": (False, False),
        "col-pub-ns": (True, False),
        "col-team-docs": (True, True),
    }


def test_the_answer_names_no_grantee_and_reads_once_with_the_cache_off(
    world: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer carries a grantee's name, when the read is more than one
    statement, or when the statement is not scoped to the org and to the namespaces and
    collections it describes."""
    sent: list[dict[str, Any] | None] = []
    query_all = world.query_all

    async def recording(sql: str, params: Any = None, **kw: Any) -> Any:
        sent.append(kw.get("settings"))
        return await query_all(sql, params, **kw)

    monkeypatch.setattr(world, "query_all", recording)
    r = _whoami(BOT, {"col-team-docs": "viewer", "col-ledger": "viewer", "*": "viewer"})
    text = r.text.lower()
    assert not any(name in text for name in ("finance", "ada@example.com", "everyone", "group:"))
    [statement] = world.calls
    assert statement.params["org"] == "acme"
    assert sorted(statement.params["names"]) == ["col-ledger", "col-team", "col-team-docs"]
    assert statement.params["n"] == 3
    assert "FINAL" in statement.sql and "revoked_at IS NULL" in statement.sql
    assert sent == [{"use_query_condition_cache": 0}]
    # `*` is no namespace: it is left out of the answer.
    assert set(_ceiling(r.json())) == {"col-team-docs", "col-ledger"}


def test_a_restricted_namespace_is_listed_only_where_the_gate_admits_the_caller(
    world: RecordingCH,
) -> None:
    """Fails when a restricted namespace the caller holds no direct grant on is listed, or
    its grants read, when one it may read is answered open, when a bot's grant there counts
    as a person's, or when a collection the directory lists is gated as restricted rather
    than by its grants."""
    names = ["vault", "vault-bots", "sealed", "col-team-docs"]
    r = _whoami(BOT, dict.fromkeys(names, "viewer"))
    assert r.status_code == 200, r.text
    assert _ceiling(r.json()) == {
        "col-team-docs": (True, True),
        "vault": (False, True),
        "vault-bots": (False, False),
    }
    [statement] = world.calls
    assert "sealed" not in statement.params["names"]


@pytest.mark.parametrize(
    ("subject", "query"),
    [(BOT, ""), (BOT, "?ceiling_access=false"), ("sa:other", "?ceiling_access=true")],
)
def test_no_read_and_no_key_unless_a_trusted_caller_asks(
    world: RecordingCH, subject: str, query: str
) -> None:
    """Fails when whoami reads grants, or answers `ceiling_access`, for a call that did not
    ask or for a bearer that is not a trusted caller."""
    r = _whoami(subject, {"col-ledger": "viewer"}, query)
    assert r.status_code == 200, r.text
    assert "ceiling_access" not in r.json()
    assert world.calls == []


def test_a_token_with_no_namespace_roles_has_an_empty_ceiling(world: RecordingCH) -> None:
    token = mint_token(subject=BOT, org="acme", namespaces=["n"], roles=["viewer"])
    headers = {"Authorization": f"Bearer {token}"}
    body = _client().get("/v1/whoami?ceiling_access=true", headers=headers).json()
    assert body["ceiling_access"] == [] and world.calls == []


@pytest.mark.parametrize(
    ("failing", "error"),
    [
        ("statement", "OSError"),
        ("grant map", "OSError"),
        ("restricted set", "ClassificationUnavailable"),
        ("restricted gate", "AuthUnavailable"),
    ],
)
def test_a_grant_read_that_fails_answers_503(
    world: RecordingCH,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failing: str,
    error: str,
) -> None:
    """Fails when an unread grant or restricted set answers a namespace as closed, open,
    held or absent, or leaves the server log silent about it."""
    if failing == "statement":
        monkeypatch.setattr(world, "query_all", AsyncMock(side_effect=OSError("down")))
    elif failing == "grant map":
        monkeypatch.setattr(grant_cache, "grant_map", AsyncMock(side_effect=OSError("down")))
    elif failing == "restricted set":
        unread = AsyncMock(side_effect=ClassificationUnavailable("down"))
        monkeypatch.setattr(namespace_classification, "restricted_set", unread)
    else:

        async def unread_grant(_org: str, _namespace: str, _subject: str) -> Role | None:
            note_unreadable()  # as `authz.grant_role_for` answers a read that failed
            return None

        monkeypatch.setattr(authz, "grant_role_for", unread_grant)
    with caplog.at_level(logging.WARNING, logger="server.auth.routes"):
        r = _whoami(BOT, {"col-ledger": "viewer", "vault": "viewer"})
    assert r.status_code == 503 and r.headers["Retry-After"]
    assert r.json()["detail"]["code"] == "AUTH_UNAVAILABLE"
    assert f"the ceiling's grants were not read ({error})" in caplog.text


def test_the_answer_describes_at_most_max_namespaces_in_name_order(
    world: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ceiling_access, "MAX_NAMESPACES", 2)
    r = _whoami(BOT, {"c": "viewer", "a": "viewer", "b": "viewer"})
    assert [a["namespace"] for a in r.json()["ceiling_access"]] == ["a", "b"]


async def test_under_the_postgres_authority_the_read_runs_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read goes to ClickHouse while Postgres holds the grants, or binds
    other exclusions there."""
    from server.core import pg

    calls: list[tuple[Any, ...]] = []

    async def fetch_rows(sql: str, *args: Any) -> list[dict[str, Any]]:
        calls.append((sql, *args))
        return [{"namespace": "notes"}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch_rows", fetch_rows)
    monkeypatch.setattr("server.core.ch.get_client", lambda: pytest.fail("read ClickHouse"))
    granted = await ceiling_access.namespaces_granted_to_people_or_groups(
        "acme", ["notes", "reports"]
    )
    assert granted == {"notes"}
    [(sql, org, names, not_persons, sa, agent)] = calls
    assert (org, names, not_persons, sa, agent) == (
        "acme",
        ["notes", "reports"],
        ["everyone", "public"],
        "sa:",
        "agent:",
    )
    assert "revoked_at IS NULL" in sql
