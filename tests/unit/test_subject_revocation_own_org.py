"""A subject revocation in one org reads and stops that org's connected accounts and reads
that org's tokens alone: an org admin's removal of a person from its org answers, counts and
stops the same whatever another org's connected accounts and tokens are. What a revocation
reads past the caller's org, every org's accounts and tokens for one that holds in every
org and every org's sign-in sessions for any, is the request's private work, which the
request counts none of. The connections' stop leaves the request its own query tag."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from server.auth import (
    oauth_store,
    pg_oauth_store,
    pg_service_accounts,
    revocation,
    service_accounts,
    subject_revocation,
)
from server.core import ch, diagnostics, mode_steps, pg, request_work
from server.knowledge.app import connected_accounts as connections
from server.knowledge.domain.connected_accounts import ConnectedAccount

_TAG = "person.remove r-1"


def _account(org: str, subject: str, kind: str) -> ConnectedAccount:
    return ConnectedAccount(
        org,
        subject,
        kind,
        "1" * 32 + "/1" + "a" * 31,
        active=True,
        connected_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


# The org's own accounts, the same in every world: the person's and another member's.
_OWN = [_account("team", "person", "gdrive"), _account("team", "kim", "gdrive")]
# Another org's accounts: an account of the same subject name, which is another person
# there, and one of another owner.
_OTHER = [_account("elsewhere", "person", "gdrive"), _account("elsewhere", "lee", "notion")]


class _World:
    """The connected accounts of every org, the subjects revoked outright in each org ('' for
    every org), and each read and stop a revocation makes: its name, its arguments, whether
    it ran as private work and the query tag it ran under."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        accounts: list[ConnectedAccount],
        revoked: dict[str, set[str]],
    ) -> None:
        self.accounts = {(a.org, a.subject, a.kind): a for a in accounts}
        self.revoked = revoked
        self.calls: list[tuple[Any, ...]] = []
        self.stopped: list[tuple[str, str, str]] = []
        self.tag_after = ""  # the request's query tag once the revocation finished
        monkeypatch.setattr(connections.store, "owned", self.owned)
        monkeypatch.setattr(connections.store, "owner_identities", self.owner_identities)
        monkeypatch.setattr(connections.store, "get", self.get)
        monkeypatch.setattr(connections.aliases, "verified_spellings", self.spellings)
        monkeypatch.setattr(connections, "account_lease", self.lease)
        monkeypatch.setattr(connections, "_stop_locked", self.stop)
        monkeypatch.setattr(connections, "_revoke", self.provider_revoke)
        monkeypatch.setattr(revocation, "cutoffs", self.cutoffs)
        monkeypatch.setattr(oauth_store, "session_families", self.families)
        monkeypatch.setattr(service_accounts, "revoke_created_by", self.made_by)
        monkeypatch.setattr(subject_revocation, "_ended_before", self.ended)
        monkeypatch.setattr(subject_revocation, "audit_revocation", self.audit)

    def _note(self, *call: Any) -> None:
        self.calls.append((*call, diagnostics.codes_only(), ch.current_query_tag()))

    def counted(self) -> list[tuple[Any, ...]]:
        """The calls the request counts: those that ran outside private work."""
        return [call for call in self.calls if not call[-2]]

    async def owned(self, subjects: list[str], *, org: str | None = None) -> list[Any]:
        self._note("owned", tuple(subjects), org)
        return [
            a
            for a in self.accounts.values()
            if a.subject in subjects and (org is None or a.org == org)
        ]

    async def owner_identities(self, *, org: str | None = None) -> list[tuple[str, str]]:
        self._note("owner_identities", org)
        return sorted({(o, s) for o, s, _ in self.accounts if org is None or o == org})

    async def get(self, org: str, subject: str, kind: str) -> ConnectedAccount | None:
        self._note("get", org, subject, kind)
        return self.accounts.get((org, subject, kind))

    async def spellings(self, org: str, subject: str) -> list[str]:
        self._note("spellings", org, subject)
        return [subject]

    async def cutoffs(
        self, subjects: list[str], *, org: str, permanent: bool = False
    ) -> dict[str, int | None]:
        self._note("cutoffs", tuple(subjects), org)
        held = self.revoked.get(org, set()) | self.revoked.get("", set())
        return {s: None for s in subjects if s in held}

    @asynccontextmanager
    async def lease(self, *_args: Any) -> AsyncIterator[None]:
        yield

    async def stop(self, account: ConnectedAccount, *, revoked: bool) -> ConnectedAccount:
        self._note("stop", account.org, account.subject, account.kind)
        self.stopped.append((account.org, account.subject, account.kind))
        return account

    async def provider_revoke(self, account: ConnectedAccount, **_kw: Any) -> None:
        self._note("provider", account.org, account.subject, account.kind)

    async def families(self, subject: str, *, org: str = "") -> dict[str, int]:
        self._note("families", subject, org)
        return {}

    async def made_by(self, subjects: list[str], *, revoked_by: str, org: str = "") -> set[str]:
        self._note("made_by", tuple(subjects), org)
        return set()

    async def ended(self, families: list[str]) -> set[str]:
        return set()

    async def audit(self, *_args: Any, **_kw: Any) -> None:
        return None


async def _revoke(
    monkeypatch: pytest.MonkeyPatch, accounts: list[ConnectedAccount], key: str
) -> tuple[_World, subject_revocation.Revoked]:
    """`finish` of the revocation stored under `key` of the subject `person`, in a request
    whose query tag is `_TAG`, in a world that holds `accounts`. The person is revoked in
    `team` by the revocation, and in `elsewhere` by that org's own."""
    held = revocation.in_org_of(key)
    world = _World(monkeypatch, accounts, {held: {"person"}, "elsewhere": {"person"}})
    row = {"jti": key, "issued_before": None, "expires_at": None, "reason": "left"}
    with request_work.http_owner({}), ch.query_tag(_TAG):
        revoked = await subject_revocation.finish("person", row, False, by="admin", org="team")
        world.tag_after = ch.current_query_tag()
    return world, revoked


async def test_an_org_revocation_reads_and_stops_its_own_org_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the stop reads every org's connected accounts: another org's accounts
    add statements to the removal, and that org's account of the same subject name, which
    is another person there, is stopped by this org's removal."""
    key = revocation.subject_key("team", "person")
    quiet, answer = await _revoke(monkeypatch, _OWN, key)
    busy, busy_answer = await _revoke(monkeypatch, _OWN + _OTHER, key)
    assert busy_answer == answer
    assert busy.calls == quiet.calls
    assert busy.stopped == quiet.stopped == [("team", "person", "gdrive")]
    assert all(org != "elsewhere" for call in busy.calls for org in call[1:3])


async def test_an_every_org_revocation_counts_no_org_account_on_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the stop of a revocation that holds in every org runs as the request's
    counted work: its reads take in every org's accounts. Each org's account the
    revocations there end is stopped."""
    key = "person"  # a revocation for every org is stored under the subject alone
    quiet, answer = await _revoke(monkeypatch, _OWN, key)
    busy, busy_answer = await _revoke(monkeypatch, _OWN + _OTHER, key)
    assert busy_answer == answer
    assert busy.counted() == quiet.counted()
    assert all(call[0] not in {"owned", "owner_identities", "get"} for call in busy.counted())
    assert sorted(busy.stopped) == [("elsewhere", "person", "gdrive"), ("team", "person", "gdrive")]


async def test_the_stop_runs_under_the_requests_tag_and_leaves_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the stop sets its own query tag for the rest of the request: its
    statements and every later one of the request lose the request id."""
    world, _ = await _revoke(monkeypatch, _OWN, revocation.subject_key("team", "person"))
    assert world.tag_after == _TAG
    stop_reads = [call for call in world.calls if call[0] in {"owned", "get", "stop"}]
    assert stop_reads
    assert all(call[-1].startswith(_TAG + " ") for call in stop_reads)


async def test_an_end_users_revocation_stops_connections_in_their_org_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An end user's key names its org, so its stop reads that org's accounts alone."""
    world = _World(monkeypatch, _OWN + _OTHER, {})
    key = "team/user:u-1"
    row = {"jti": key, "issued_before": None, "expires_at": None, "reason": "left"}
    with request_work.http_owner({}), ch.query_tag(_TAG):
        await subject_revocation.finish(key, row, False, by="admin", org="team")
    reads = [call for call in world.calls if call[0] in {"owned", "owner_identities"}]
    assert reads and all(call[-3] == "team" for call in reads)


class _Tokens:
    """The service account table of every org, read by statement: each read is noted with
    the rows it returns and whether it ran as private work."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.reads: list[tuple[str, dict[str, Any], list[dict[str, Any]], bool]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_kw: Any) -> list[Any]:
        if "loom.service_accounts" not in sql:
            return []
        rows = [
            {**r, "live": False}
            for r in self.rows
            if r["created_by"] in params["subs"]
            and ("org = {org:String}" not in sql or r["org"] == params["org"])
        ]
        self.reads.append((sql, params, rows, diagnostics.codes_only()))
        return rows


def _token(org: str, name: str) -> dict[str, Any]:
    return {
        "org": org,
        "name": name,
        "sa_subject": f"sa:{name}-0a1b2c",
        "created_by": "person",
        "created_at": None,
        "lineage": ["person"],
    }


async def _tokens_read(
    monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]], org: str
) -> tuple[_Tokens, set[str]]:
    """`revoke_created_by` of `person` in `org` ('' for every org), in a request, over a
    table that holds `rows`, each listed revoked already."""
    table = _Tokens(rows)

    async def cutoffs(subjects: list[str], **_kw: Any) -> dict[str, int | None]:
        return {}

    monkeypatch.setattr(ch, "get_client", lambda: table)
    monkeypatch.setattr(revocation, "cutoffs", cutoffs)
    with request_work.http_owner({}):
        dead = await service_accounts.revoke_created_by(["person"], revoked_by="admin", org=org)
    return table, dead


async def test_an_org_revocation_reads_the_tokens_of_its_org_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of the tokens the subject made takes every org's and keeps the
    org's after it: the statement's rows follow another org's tokens of the same subject
    name, which is another person there."""
    own = [_token("team", "ci")]
    quiet, answer = await _tokens_read(monkeypatch, own, "team")
    busy, busy_answer = await _tokens_read(monkeypatch, own + [_token("elsewhere", "bot")], "team")
    assert busy_answer == answer
    assert busy.reads == quiet.reads
    assert [r["org"] for _, _, rows, _ in busy.reads for r in rows] == ["team"]
    # The org's own tokens are the request's work.
    assert not any(private for *_, private in busy.reads)


async def test_an_every_org_revocation_reads_the_tokens_as_private_work(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the read of every org's tokens the subject made counts on the request."""
    table, _ = await _tokens_read(monkeypatch, [_token("team", "ci")], "")
    assert table.reads and all(private for *_, private in table.reads)


async def test_the_postgres_token_read_names_the_org(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under Postgres the read of the tokens the subject made takes the org's alone."""
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[Any]:
        sent.append((sql, args))
        return []

    async def ready(_step: str) -> None:
        return None

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(mode_steps, "ready", ready)
    await pg_service_accounts.made_by(["person"], org="team")
    await pg_service_accounts.made_by(["person"])
    (in_org, in_org_args), (every, every_args) = sent
    assert in_org.endswith(" AND org = $2") and in_org_args == (["person"], "team")
    assert "org =" not in every and every_args == (["person"],)


@pytest.mark.parametrize("postgres", [False, True], ids=["clickhouse", "postgres"])
async def test_the_session_read_is_private_work(
    monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    """Fails when the read of the subject's sign-in sessions counts on the request: under
    ClickHouse it reads every org's refresh tokens, as the table's sort key does not narrow
    by subject or org."""
    private: list[bool] = []

    class _Sessions:
        async def query_all(self, sql: str, params: dict[str, Any], **_kw: Any) -> list[Any]:
            private.append(diagnostics.codes_only())
            return [{"family": "f-1", "at": 7}]

    async def families(subject: str, *, org: str = "") -> dict[str, int]:
        private.append(diagnostics.codes_only())
        return {"f-1": 7}

    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(ch, "get_client", lambda: _Sessions())
    monkeypatch.setattr(pg_oauth_store, "session_families", families)
    with request_work.http_owner({}):
        assert await oauth_store.session_families("person", org="team") == {"f-1": 7}
    assert private == [True]
