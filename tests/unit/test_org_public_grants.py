"""The org switch for grants to `public` (`org.set_public_grants`, `org.public_grants`,
`server.core.public_grants`): off for an org with no row. While it is off the public
principal's grants stay stored and open nothing, a repository's `public` audience grant
serves no one, and a switch that cannot be read counts as off; turning it on serves them
again. Only an org admin reads or sets it, and turning it on takes the org-wide view a
public grant takes. Fake stores."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Iterable, Iterator
from typing import Any

import pytest

from server.auth import authz, fail_closed, namespace_labels, sharing
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app import repo_audience
from server.code.domain.audience import Stored
from server.code.domain.index import repos
from server.code.domain.index.repos import EntryIndex
from server.core import ch, grant_cache, label_scope, public_grants, request_work
from server.core.errors import AuthInsufficientError, BackendUnavailableError
from server.core.principals import PUBLIC
from server.identity.api import ops_public_grants
from server.identity.api.models_public_grants import (
    OrgPublicGrantsInput,
    OrgSetPublicGrantsInput,
)
from server.identity.app import collection_readers, org_public_grants, readers
from server.identity.app import grants as app_grants
from server.identity.store import grants as grants_repo
from server.identity.store import org_public_grants as repo
from server.operations.base import Role, grant_rank
from tests.unit.code_fixtures import repo_config
from tests.unit.schema_ddl import column_names

ORG = "acme"


class _Switches:
    """loom.org_public_grants and loom.acl_versions as the switch writes and reads them."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.watermarks: list[dict[str, Any]] = []
        self.reads: list[tuple[bool, bool]] = []
        self.down = False

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        if table == "loom.acl_versions":
            self.watermarks.extend(rows)
            return
        assert table == public_grants.TABLE
        self.rows.extend(dict(r) for r in rows)

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any] | None:
        assert "FROM loom.org_public_grants FINAL WHERE org = {org:String}" in sql
        self.reads.append((ch.sequential_reads_var.get(), ch.decision_reads_var.get()))
        if self.down:
            raise RuntimeError("ClickHouse client not connected")
        mine = [r for r in self.rows if r["org"] == (params or {})["org"]]
        return dict(max(mine, key=lambda r: r["version"])) if mine else None


@pytest.fixture
def switches(monkeypatch: pytest.MonkeyPatch) -> _Switches:
    table = _Switches()
    monkeypatch.setattr(repo, "_default_client", lambda: table)
    monkeypatch.setattr(ch, "get_client", lambda: table)
    # the orgs whose unread switch was logged, as a fresh process holds them
    monkeypatch.setattr(public_grants, "_unread_logged", set())
    return table


@pytest.fixture
def signed_out() -> Iterator[None]:
    yield
    set_current_auth(None)


def _as(subject: str, *roles: Role, org: str = ORG) -> None:
    set_current_auth(
        AuthInfo(subject=subject, org=org, namespaces=(), roles=roles, is_service_account=False)
    )


async def _set(enabled: bool, reason: str = "") -> Any:
    return await org_public_grants.handle_org_set_public_grants(
        OrgSetPublicGrantsInput(org=ORG, enabled=enabled, reason=reason)
    )


async def _read() -> Any:
    return await org_public_grants.handle_org_public_grants(OrgPublicGrantsInput(org=ORG))


def _public_holds(monkeypatch: pytest.MonkeyPatch, ranks: dict[str, int]) -> None:
    """The public principal's grants as stored: `ranks` by collection."""

    async def read(org: str, subject: str) -> grant_cache.GrantMap:
        if subject == PUBLIC:
            return grant_cache.GrantMap(ranks=dict(ranks), spellings=frozenset({PUBLIC}))
        return grant_cache.GrantMap(ranks={})

    monkeypatch.setattr(grant_cache, "_read", read)


@fail_closed.marks_unverified
async def _public_reads(org: str, namespace: str) -> None:
    """A check that admits only through the public's grant on `namespace`."""
    if (await grant_cache.grant_map(org, PUBLIC)).rank(namespace) is None:
        raise PermissionError(f"public reads nothing in {namespace}")


def _tree(monkeypatch: pytest.MonkeyPatch, parent: dict[str, str]) -> None:
    async def load_tree(org: str) -> sharing.Tree:
        return sharing.Tree(parent=dict(parent))

    monkeypatch.setattr(sharing, "load_tree", load_tree)


async def test_an_org_with_no_row_is_off(switches: _Switches) -> None:
    assert await public_grants.serves(ORG) is False
    with pytest.raises(AuthInsufficientError) as e:
        await public_grants.require_on(ORG)
    assert (e.value.status_code, e.value.to_detail()["reason"]) == (403, "public_grants_off")
    read = await _read()
    assert (read.org, read.enabled, read.reason, read.updated_by, read.updated_at) == (
        ORG,
        False,
        "",
        "",
        None,
    )


async def test_a_setting_is_written_whole_and_read_back(switches: _Switches) -> None:
    """Fails when the row builder leaves out a column of the table (a re-insert would land
    its default over the stored value), or when the read does not answer the row written."""
    out = await _set(True, "partner handbook")
    (row,) = switches.rows
    assert sorted(row) == sorted(column_names("org_public_grants"))
    assert (row["org"], row["enabled"], row["reason"], row["updated_by"]) == (
        ORG,
        1,
        "partner handbook",
        "admin",
    )
    assert row["updated_at"].tzinfo is None and row["version"] > 0
    read = await _read()
    for got in (out, read):
        assert (got.org, got.enabled, got.reason, got.updated_by, got.updated_at) == (
            ORG,
            True,
            "partner handbook",
            "admin",
            row["updated_at"],
        )
    stored = await public_grants.row(ORG)
    assert stored is not None
    assert {k: stored[k] for k in ("enabled", "reason", "updated_by", "updated_at")} == {
        k: row[k] for k in ("enabled", "reason", "updated_by", "updated_at")
    }
    # the op reads a setting just made on any replica, sequentially, as a decision
    assert switches.reads == [(True, True), (True, True)]


async def test_a_change_is_served_at_once_here_and_announced_to_every_process(
    switches: _Switches,
) -> None:
    """Fails when a process keeps serving the switch it held before its own change, or
    moves no watermark that tells every other process to drop it."""
    assert await public_grants.serves(ORG) is False
    await _set(True)
    assert await public_grants.serves(ORG) is True
    await _set(False)
    assert await public_grants.serves(ORG) is False
    assert [(w["org"], w["kind"]) for w in switches.watermarks] == [
        (ORG, grant_cache.PUBLIC_GRANTS)
    ] * 2


async def test_the_switch_is_read_as_a_decision(switches: _Switches) -> None:
    """Fails when the read that decides whether public grants serve, or whether one may be
    made, runs on a replica that may lag, or with the query condition cache on."""
    await public_grants.serves(ORG)
    with pytest.raises(AuthInsufficientError):
        await public_grants.require_on(ORG)
    assert switches.reads == [(True, True), (True, True)]


async def test_a_switch_that_cannot_be_read_counts_as_off_and_is_read_again(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a switch that cannot be read serves the public's grants, is kept as off
    once it can be read again, or lets a grant to `public` be made, or when a check it
    refuses reads as a verified refusal, or the request is marked though no check refused."""
    await _set(True)
    grant_cache.clear()
    _public_holds(monkeypatch, {"col-docs": 1})
    switches.down = True
    with request_work.bind(request_work.RequestWork()):
        held, noted = await fail_closed.noting_failures(grant_cache.grant_map(ORG, PUBLIC))
        assert (held.ranks, noted) == ({}, True)
        # a check refused on it is unverified, as on a grant that cannot be read
        with pytest.raises(PermissionError) as refused:
            await _public_reads(ORG, "col-docs")
        assert getattr(refused.value, "unverified", False) is True
        # the check decides: a read that refused nothing leaves the request answered whole
        bag = request_work.current()
        assert bag is not None and not bag.answered_unverified
    with pytest.raises(BackendUnavailableError) as e:
        await public_grants.require_on(ORG)
    assert e.value.to_detail()["retryable"] is True
    switches.down = False
    assert await public_grants.serves(ORG) is True
    assert (await grant_cache.grant_map(ORG, PUBLIC)).ranks == {"col-docs": 1}


@pytest.mark.sharing_loads
async def test_a_role_read_only_through_the_public_is_unverified_on_an_unread_switch(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the gate's role read, which reads each principal's grant map in a task of
    its own, loses the note of an unread switch: a caller who reads a collection only
    through a public grant would be refused as for a missing grant, not as unverified."""
    await _set(True)
    _tree(monkeypatch, {"col-docs": ""})
    _public_holds(monkeypatch, {"col-docs": grant_rank("viewer")})

    async def groups_of(org: str, principal: str) -> list[str]:
        return []

    monkeypatch.setattr(sharing, "groups_of", groups_of)
    role = sharing.granted_role
    assert await fail_closed.noting_failures(role(ORG, "human:ana", "col-docs")) == (
        Role.VIEWER,
        False,
    )
    grant_cache.clear()
    switches.down = True
    assert await fail_closed.noting_failures(role(ORG, "human:ana", "col-docs")) == (None, True)


async def test_an_org_whose_public_holds_no_live_grant_never_reads_the_switch(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every caller's grant read waits on the switch, which under the Postgres
    authority is a ClickHouse read on the gate path, though the public principal holds no
    live grant there to withhold."""
    _public_holds(monkeypatch, {"col-old": 0})
    assert (await grant_cache.grant_map(ORG, PUBLIC)).ranks == {"col-old": 0}
    assert switches.reads == []


async def test_who_reads_a_place_counts_its_public_grant_only_while_on(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a stored public grant counts every person as a reader or holder of the
    collection, or as opening it past its reader count, while the org's public grants are
    off: a publication request would name holders who hold nothing, a source's card would
    say the collection is open to the public, and a grant that adds readers past a
    collection-wide source's acknowledgement would skip its renewal."""

    async def lineage_grants(org: str, names: list[str], **_: Any) -> list[tuple[str, str, int]]:
        return [("col-docs", "public", 1), ("col-docs", "human:ana", 1)]

    monkeypatch.setattr(grants_repo, "lineage_grants", lineage_grants)
    people = ["human:ana", "human:bo"]
    assert await readers.people_reading(ORG, "col-docs") == {"human:ana"}
    assert await readers.holding(ORG, "col-docs", "viewer", people) == {"human:ana"}
    assert await collection_readers.opened_publicly(ORG, "col-docs") is False
    assert (await collection_readers.readers(ORG, "col-docs")).public is False
    widened = (await collection_readers.widened_in(ORG, ["col-docs"], ["human:bo"]))["col-docs"]
    assert (widened.after.public, widened.added) == (False, {"human:bo"})
    await _set(True)
    assert await readers.people_reading(ORG, "col-docs") is None
    assert await readers.holding(ORG, "col-docs", "viewer", people) == set(people)
    assert await collection_readers.opened_publicly(ORG, "col-docs") is True
    assert (await collection_readers.readers(ORG, "col-docs")).public is True


async def test_a_collection_only_the_public_reads_counts_as_unread_while_off(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a collection whose only reader grant is to the public is taken as read
    while the org's public grants are off: a user erasure's status would leave its syncing
    sources out of the ones no one reads. The count leaves the public out in its statement,
    not from a cached map that can lag another replica's change."""
    asked: list[bool] = []

    async def reader_counts(org: str, names: list[str], *, public: bool) -> dict[str, int]:
        asked.append(public)
        return {"col-docs": int(public), "col-team": 1 + int(public)}

    monkeypatch.setattr(grants_repo, "reader_counts", reader_counts)
    lineages = {"col-docs": ["col-docs"], "col-team": ["col-team"]}
    assert await app_grants.collections_without_reader(ORG, lineages) == {"col-docs"}
    await _set(True)
    assert await app_grants.collections_without_reader(ORG, lineages) == set()
    assert asked == [False, True]


async def test_who_holds_a_place_is_not_counted_on_an_unread_switch(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when who holds a place takes a switch that cannot be read as off: a
    publication request would leave out holders a stored public grant may still serve. A
    failed read raises, as a failed grant read does."""

    async def lineage_grants(org: str, names: list[str], **_: Any) -> list[tuple[str, str, int]]:
        return [("col-docs", "public", 1), ("col-docs", "human:ana", 1)]

    monkeypatch.setattr(grants_repo, "lineage_grants", lineage_grants)
    await _set(True)
    switches.down = True
    with pytest.raises(BackendUnavailableError) as e:
        await readers.holding(ORG, "col-docs", "viewer", ["human:ana", "human:bo"])
    assert e.value.to_detail()["retryable"] is True


async def test_no_collection_is_counted_unread_on_an_unread_switch(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the collections no one reads are counted with a switch that cannot be
    read taken as off: a user erasure's status would name a collection the public may still
    read as read by no one."""

    async def reader_counts(org: str, names: list[str], *, public: bool) -> dict[str, int]:
        return {"col-docs": int(public)}

    monkeypatch.setattr(grants_repo, "reader_counts", reader_counts)
    switches.down = True
    with pytest.raises(BackendUnavailableError):
        await app_grants.collections_without_reader(ORG, {"col-docs": ["col-docs"]})


async def test_an_unread_switch_is_logged_once_per_org_until_it_is_read(
    switches: _Switches, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when one org's unread switch keeps another org's failure out of the log, or a
    failure is logged again before a read of that org succeeds."""
    switches.down = True
    with caplog.at_level("WARNING", logger=public_grants.__name__):
        for org in (ORG, "beta", ORG, "beta"):
            assert await public_grants.serves(org) is False
        switches.down = False
        assert await public_grants.serves(ORG) is False
        switches.down = True
        grant_cache.clear()
        assert await public_grants.serves(ORG) is False
    logged = [r.getMessage() for r in caplog.records if r.name == public_grants.__name__]
    assert [m.split(" unread")[0] for m in logged] == [
        "public-grant switch of acme",
        "public-grant switch of beta",
        "public-grant switch of acme",
    ]


def test_turning_it_on_is_journalled_as_widening_and_off_as_a_restriction_replay_makes_again() -> (
    None
):
    """Fails when the switch turned on is not a widening record, so a restore could not
    report it, or turned off is not a restrictive record the reconcile writes again over a
    row restored from before it: a restore would serve public grants an admin had turned
    off."""
    from datetime import UTC, datetime, timedelta

    from server.core.governance_fields import classify, record_key
    from server.core.governance_replay import plan, version_at

    at = datetime(2026, 3, 1, 10, 0, tzinfo=UTC)
    before = at - timedelta(hours=1)

    def row(enabled: int, when: datetime) -> dict[str, Any]:
        return {
            "org": ORG,
            "enabled": enabled,
            "reason": "",
            "updated_by": "ops@acme.example",
            "updated_at": when.replace(tzinfo=None),
            "version": int(when.timestamp() * 1e9),
        }

    first = classify(public_grants.TABLE, None, row(1, before))
    turned_on = classify(public_grants.TABLE, row(0, before), row(1, at))
    for found in (first, turned_on):
        assert set(found.widening) == {"enabled"} and not found.restrictive
    assert not classify(public_grants.TABLE, None, row(0, at)).restrictive
    turned_off = classify(public_grants.TABLE, row(1, before), row(0, at))
    assert set(turned_off.restrictive) == {"enabled"} and not turned_off.widening
    types = {
        "org": "String",
        "enabled": "UInt8",
        "reason": "String",
        "updated_by": "String",
        "updated_at": "DateTime64(3, 'UTC')",
        "version": "UInt64",
    }
    entry = {"key": record_key(public_grants.TABLE, row(0, at)), "fields": turned_off.restrictive}
    restored = row(1, before)
    planned = plan(public_grants.TABLE, entry, restored, at=at, types=types)
    assert (planned.outcome, planned.detail) == ("apply", "")
    assert planned.row is not None
    assert planned.row == {
        **restored,
        "enabled": 0,
        "version": version_at(restored["version"], at, "UInt64"),
    }
    # a turn on made after the record is a later change the replay leaves as it is
    later = plan(public_grants.TABLE, entry, row(1, at + timedelta(seconds=1)), at=at, types=types)
    assert later.outcome == "held"


@pytest.mark.sharing_loads
async def test_a_label_rule_decides_no_removal_on_an_unread_switch(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the org facts a label removal rule reads take an unread switch as off:
    every removal entry under `public` would lapse while the grants may still serve, an
    `everyone` entry on a place they reach would hold, and a read's label scope, a
    declassify or a write's label would act on it."""
    await _set(True)
    _tree(monkeypatch, {"col-docs": ""})
    _public_holds(monkeypatch, {"col-docs": grant_rank("viewer")})

    async def state(org: str) -> Any:
        return namespace_labels._OrgState(settings={}, labelled=frozenset())

    monkeypatch.setattr(namespace_labels, "_state", state)
    held = await namespace_labels._grant_primitives(ORG, ["col-docs"])
    assert held.public_direct == {"col-docs"}
    grant_cache.clear()
    switches.down = True
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels._grant_primitives(ORG, ["col-docs"])

    async def incarnations(org: str, names: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(namespace_labels, "_incarnations", incarnations)
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels.primitives(ORG, ["col-docs"])
    # A read's label scope over a removal entry refuses as well, rather than lapse it.
    reader = AuthInfo(
        subject="human:ana",
        org=ORG,
        namespaces=("*",),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    removal = label_scope.Removal(
        target="col-docs", namespace="col-hr", incarnation=0, rule="public"
    )
    with pytest.raises(namespace_labels.LabelStateUnavailable, match="public grants are on"):
        await namespace_labels._scope(reader, ORG, None, namespace_labels._Removals((removal,)))


async def test_a_gather_closes_the_reads_it_never_started() -> None:
    """Fails when a grant read left unstarted by another's failure is dropped unawaited,
    which warns once for each of them."""

    async def broken() -> int:
        raise RuntimeError("unread")

    async def never() -> int:
        return 1

    later = never()
    with pytest.raises(RuntimeError):
        await fail_closed.gather_noted(1, [broken(), later])
    assert inspect.getcoroutinestate(later) == inspect.CORO_CLOSED


async def test_a_change_under_postgres_moves_the_switch_s_generation_and_the_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a change of the switch under the Postgres authority bumps no generation
    every process hears, or leaves the org's policy where it was: a write admitted under
    the old switch reads the public's grants in its labels."""
    from contextlib import asynccontextmanager

    from server.core import pg, pg_generations

    bumped: list[tuple[str, list[str]]] = []
    policies: list[str] = []
    notified: list[list[str]] = []

    @asynccontextmanager
    async def transaction() -> Any:
        yield object()

    async def bump(conn: Any, org: str, kinds: Any, namespace: str = "") -> list[str]:
        bumped.append((org, list(kinds)))
        return [f"{k}:1:{org}" for k in kinds]

    async def bump_policy_in(conn: Any, org: str) -> None:
        policies.append(org)

    async def notify(notices: list[str]) -> None:
        notified.append(notices)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    monkeypatch.setattr(pg, "bump_policy_in", bump_policy_in)
    monkeypatch.setattr(pg_generations, "bump", bump)
    monkeypatch.setattr(pg_generations, "notify", notify)
    async with public_grants.change(ORG):
        pass
    assert (bumped, policies, notified) == (
        [(ORG, [grant_cache.PUBLIC_GRANTS])],
        [ORG],
        [[f"{grant_cache.PUBLIC_GRANTS}:1:{ORG}"]],
    )


@pytest.mark.sharing_loads
async def test_a_stored_public_grant_serves_nothing_while_off_and_again_once_on(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a collection granted to `public` is read under the public audience while
    the org's public grants are off, when the grant is no longer stored, or when it does
    not serve again once they are turned on."""
    _tree(monkeypatch, {"col-docs": "", "col-team": ""})
    _public_holds(monkeypatch, {"col-docs": 1})
    assert await sharing.audience_collections(ORG, [PUBLIC]) == set()
    off = await grant_cache.grant_map(ORG, PUBLIC)
    assert (off.ranks, off.held) == ({}, (PUBLIC,))
    assert (await grant_cache.stored_map(ORG, PUBLIC)).ranks == {"col-docs": 1}
    await _set(True)
    assert await sharing.audience_collections(ORG, [PUBLIC]) == {"col-docs"}
    await _set(False)
    assert await sharing.audience_collections(ORG, [PUBLIC]) == set()
    # the grant itself is never touched: only the switch's rows were written
    assert {w["kind"] for w in switches.watermarks} == {grant_cache.PUBLIC_GRANTS}


class _Repositories:
    """The org's repositories as the directory names them: each keeps its own readers and
    none is restricted."""

    async def trunk_of(self, org: str, namespace: str) -> str:
        return ""

    async def is_restricted(self, org: str, namespace: str) -> bool:
        return False


def _indexed(monkeypatch: pytest.MonkeyPatch, namespaces: Iterable[str]) -> None:
    """`namespaces` as the org's indexed repositories, with no operator entry that sets
    their audience grants."""
    index = EntryIndex(
        entries={(ORG, ns): (repo_config(org=ORG, namespace=ns), None) for ns in namespaces},
        branches={},
        kept_own={},
        trunks=frozenset(),
    )
    monkeypatch.setattr(repos, "entry_index", lambda: index)
    monkeypatch.setattr(repo_audience, "directory", _Repositories)


async def test_a_repository_granted_to_public_serves_no_one_while_off(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a repository whose audience grants name `public` is served to an audience
    while the org's public grants are off, when the other grants asked with it stop
    serving, when the switch's answer does not count it, or when an audience read loads
    the org's stored rows more than once."""
    loads: list[str] = []
    stored = {
        "repo-public": Stored((PUBLIC,), "op", 1, ""),
        "repo-eng": Stored(("group:eng",), "op", 1, ""),
    }

    async def stored_rows(org: str) -> dict[str, Stored]:
        loads.append(org)
        return stored

    monkeypatch.setattr(repo_audience, "stored_rows", stored_rows)
    _indexed(monkeypatch, stored)
    assert await repo_audience.granted_namespaces(ORG, [PUBLIC]) == frozenset()
    assert await repo_audience.granted_namespaces(ORG, ["group:eng", PUBLIC]) == {"repo-eng"}
    assert loads == [ORG, ORG]
    assert (await _read()).repositories == 1
    await _set(True)
    assert await repo_audience.granted_namespaces(ORG, [PUBLIC]) == {"repo-public"}
    assert await repo_audience.granted_namespaces(ORG, ["group:eng", PUBLIC]) == {
        "repo-eng",
        "repo-public",
    }


async def test_an_org_whose_repositories_grant_no_public_never_reads_the_switch(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when every audience read, which asks for `public`, waits on the switch though
    no repository of the org names `public`: a failed read would mark requests that
    withheld nothing."""
    stored = {"repo-eng": Stored(("group:eng",), "op", 1, "")}

    async def stored_rows(org: str) -> dict[str, Stored]:
        return stored

    monkeypatch.setattr(repo_audience, "stored_rows", stored_rows)
    _indexed(monkeypatch, stored)
    assert await repo_audience.granted_namespaces(ORG, ["group:eng", PUBLIC]) == {"repo-eng"}
    assert switches.reads == []


@pytest.mark.sharing_loads
async def test_the_read_counts_the_collections_and_repositories_granted_to_public(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the count takes a revoked grant, a grant on a collection no longer in the
    tree, or a repository whose stored grants do not name `public`, or leaves out a stored
    row that names it because nothing serves it (no indexed entry here, an operator entry
    that narrows it), or follows the switch: both count stored grants, and the collection
    count takes only live grants on collections still in the tree."""
    _tree(monkeypatch, {"col-docs": "", "col-faq": "col-docs", "col-team": ""})
    _public_holds(monkeypatch, {"col-docs": 1, "col-faq": 1, "col-team": 0, "col-gone": 1})

    async def stored_rows(org: str) -> dict[str, Stored]:
        return {
            "repo-site": Stored((PUBLIC,), "op", 0, ""),
            "repo-eng": Stored(("group:eng",), "op", 0, ""),
            "repo-vault": Stored(("group:eng", PUBLIC), "config", 3, "d" * 64),
        }

    monkeypatch.setattr(repo_audience, "stored_rows", stored_rows)
    read = await _read()
    assert (read.enabled, read.collections, read.repositories) == (False, 2, 2)
    assert ((await _set(True)).collections, (await _set(False)).repositories) == (2, 2)


@pytest.mark.parametrize(
    ("unread", "counts"),
    [("tree", (None, 0)), ("grants", (None, 0)), ("repositories", (0, None))],
)
async def test_a_count_that_cannot_be_read_is_left_out(
    unread: str,
    counts: tuple[int | None, int | None],
    switches: _Switches,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a count that could not be read fails the answer or reads as a number:
    the collections when the tree or the public's grants cannot be read, the repositories
    when their stored audience grants cannot be."""

    async def down(*_: Any) -> Any:
        raise BackendUnavailableError(f"the {unread} could not be read")

    async def no_rows(org: str) -> dict[str, Stored]:
        return {}

    _tree(monkeypatch, {"col-docs": ""})
    _public_holds(monkeypatch, {})
    monkeypatch.setattr(repo_audience, "stored_rows", no_rows)
    target, name = {
        "tree": (sharing, "load_tree"),
        "grants": (grant_cache, "_read"),
        "repositories": (repo_audience, "stored_rows"),
    }[unread]
    monkeypatch.setattr(target, name, down)
    read = await _read()
    assert (read.enabled, read.collections, read.repositories) == (False, *counts)


def test_only_an_org_admin_of_the_org_reads_or_sets_it() -> None:
    from server.auth.authz import check_authorized

    other = AuthInfo(
        subject="ops@beta.example",
        org="beta",
        namespaces=(),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )
    lead = AuthInfo(
        subject="lead@acme.example",
        org=ORG,
        namespaces=("team",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    operator = AuthInfo(
        subject="ops@acme.example",
        org=ORG,
        namespaces=("*",),
        roles=(Role.PLATFORM_ADMIN,),
        is_service_account=False,
    )
    for op in ops_public_grants.OPERATIONS:
        assert (op.required_role, op.skip_namespace_authz) == (Role.ORG_ADMIN, True)
        for caller in (other, lead, operator):
            with pytest.raises(PermissionError):
                asyncio.run(check_authorized(caller, op.required_role, ORG, None))
    assert ops_public_grants.org_set_public_grants.audit is True


async def test_turning_it_on_takes_the_org_wide_view_and_off_any_org_admin(
    switches: _Switches, monkeypatch: pytest.MonkeyPatch, signed_out: None
) -> None:
    """Fails when an org admin on a scoped or delegated token turns public grants on, which
    serves every public grant of the org (making one takes the org-wide view), or cannot
    turn them off."""
    wide = {"value": False}
    monkeypatch.setattr(authz, "org_reach", lambda auth, org: wide["value"])
    _as("ops@acme.example", Role.ORG_ADMIN)
    with pytest.raises(AuthInsufficientError, match="org admin of it signed in themselves"):
        await _set(True)
    assert switches.rows == []
    off = await _set(False, "audit")
    assert (off.enabled, off.updated_by) == (False, "ops@acme.example")
    wide["value"] = True
    assert (await _set(True)).enabled is True
    assert [r["enabled"] for r in switches.rows] == [0, 1]


async def test_a_platform_admin_of_the_org_never_turns_it_on(
    switches: _Switches, signed_out: None
) -> None:
    """Fails when platform_admin, the operations role, turns an org's public grants on: it
    holds no org admin authority (`authz.org_reach`), even on a token of the org."""
    _as("ops@acme.example", Role.PLATFORM_ADMIN)
    with pytest.raises(AuthInsufficientError, match="org admin of it signed in themselves"):
        await _set(True, "partner handbook")
    assert switches.rows == []


@pytest.mark.parametrize("org", ["", "-", "*", " acme"])
async def test_a_value_that_names_no_org_is_refused(org: str, switches: _Switches) -> None:
    from server.core.errors import ValidationError

    with pytest.raises(ValidationError, match="org must name one org"):
        await org_public_grants.handle_org_set_public_grants(
            OrgSetPublicGrantsInput(org=org, enabled=True)
        )
    assert switches.rows == []
