"""Under Postgres, a search over the caller's namespaces takes the namespaces its grants add
from the cached grant maps the gate decides on, and sends no grant read of its own
(`context.resolve_my_namespaces`). A ClickHouse-only deployment keeps its grant read per
request, over the spellings the subject's grant map holds (its verified aliases among
them), a map the gate then reuses.

`grant_cache._read` answers from seeded rows and writes ('map', subject) to one ordered
log, yields to the loop once, then writes ('mapped', subject): the log shows which map
reads ran side by side. The ClickHouse client writes each statement to the same log."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

import server.auth.delegation as delegation
import server.auth.fanout as fanout
import server.auth.service_accounts as service_accounts
import server.core.grant_cache as grant_cache
import server.core.pg as pg
import server.identity.app.namespace_classification as nc
from server.auth.context import resolve_my_namespaces, set_current_auth
from server.auth.jwt import AuthInfo
from server.core.errors import BackendUnavailableError
from server.core.principals import EVERYONE
from server.operations.base import Role, grant_rank
from server.settings import settings

ORG = "o"


def _grant_read(entry: tuple[Any, ...]) -> bool:
    """`entry` is the grant read a ClickHouse-only deployment sends on each request, for
    alice's grants in ORG."""
    return (
        entry[0] == "sql"
        and "loom.namespace_grants FINAL" in entry[1]
        and entry[2] == {"org": ORG, "subs": ["alice"]}
    )


pytestmark = pytest.mark.claim_cap


@dataclass
class World:
    # lowered subject -> namespace -> rank (0: a row that is not a live grant)
    rows: dict[str, dict[str, int]] = field(default_factory=dict)
    creators: dict[str, str] = field(default_factory=dict)
    # lowered subject -> the spellings its map holds past itself (a verified alias)
    held: dict[str, tuple[str, ...]] = field(default_factory=dict)
    active: bool = True
    fail: bool = False
    log: list[tuple[Any, ...]] = field(default_factory=list)

    def maps(self, subject: str) -> int:
        return self.log.count(("map", subject))

    def grant_statements(self) -> list[tuple[Any, ...]]:
        return [e for e in self.log if e[0] == "sql" and "namespace_grants" in e[1]]

    def first_map(self) -> int:
        return next(i for i, e in enumerate(self.log) if e[0] == "map")

    def at(self, entry: tuple[Any, ...]) -> list[int]:
        """Where `entry` stands in the log, in order."""
        return [i for i, e in enumerate(self.log) if e == entry]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    w = World()

    async def _read(org: str, subject: str) -> grant_cache.GrantMap:
        w.log.append(("map", subject))
        if w.fail:
            raise RuntimeError("ClickHouse is down")
        await asyncio.sleep(0)
        w.log.append(("mapped", subject))
        return grant_cache.GrantMap(
            ranks=dict(w.rows.get(subject, {})) if org == ORG else {},
            held=(subject, *w.held.get(subject, ())) if subject in w.held else (),
        )

    async def _aliases(org: str, subject: str, **_: Any) -> list[str]:
        w.log.append(("aliases", subject))
        return [subject]

    async def _inheriting(org: str, subject: str, **_: Any) -> str | None:
        w.log.append(("creator", subject))
        return w.creators.get(subject)

    async def _active(org: str, creator: str) -> bool:
        w.log.append(("active", creator))
        return w.active

    class _Client:
        async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
            w.log.append(("sql", sql, params))
            if "namespace_grants" not in sql or params is None or org_of(params) != ORG:
                return []
            subs = set(params["subs"])
            return [
                {"namespace": ns}
                for s, ranks in w.rows.items()
                if s in subs
                for ns, rank in ranks.items()
                if rank > 0
            ]

        async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
            w.log.append(("sql", sql, params))
            return None

    def org_of(params: dict[str, Any]) -> str:
        return str(params.get("org", ""))

    monkeypatch.setattr(grant_cache, "_read", _read)
    monkeypatch.setattr("server.auth.aliases.subject_aliases", _aliases)
    monkeypatch.setattr(service_accounts, "inheriting_creator", _inheriting)
    monkeypatch.setattr(delegation, "creator_account_active", _active)
    monkeypatch.setattr("server.core.ch.get_client", lambda: _Client())
    monkeypatch.setattr(pg, "enabled", lambda: False)
    yield w
    set_current_auth(None)
    nc.reset()  # the classification the gate read, kept 30 s, is this test's alone


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _none_restricted(org: str, namespace: str | None) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    # The registry head the gate reads under Postgres lists no restricted namespace, as
    # ClickHouse here.
    monkeypatch.setattr(nc, "_restricted_in_head", _none_restricted)


@pytest.fixture
def stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """The process polls the watermark but has had no good poll: nothing cached is
    served or kept."""
    monkeypatch.setattr(grant_cache, "_watching", True)
    assert not grant_cache.fresh()


def _flat(
    *names: str, subject: str = "alice", roles: tuple[Role, ...] = (Role.VIEWER,)
) -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=names,
        roles=roles,
        is_service_account=subject.startswith("sa:"),
    )


def _delegated(*names: str, creator: str = "alice") -> AuthInfo:
    return AuthInfo(
        subject="sa:cli",
        org=ORG,
        namespaces=names,
        roles=(Role.VIEWER,),
        is_service_account=True,
        creator=creator,
    )


def _resolve(token: AuthInfo | None, subject: str | None = None) -> list[str]:
    async def _run() -> list[str]:
        set_current_auth(token)
        return await resolve_my_namespaces(ORG, subject)

    return asyncio.run(_run())


def test_a_flat_tokens_grants_come_from_the_map_sharing_reads_beside_everyones(
    world: World, postgres: None
) -> None:
    world.rows["alice"] = {"b": grant_rank("writer"), "c": 1, "d": 0, "e": 0}
    assert _resolve(_flat("*", "a")) == ["a", "b", "c"]
    assert world.maps("alice") == 1
    assert world.grant_statements() == []
    # The cold subject map is read in sharing.readable's batch, beside everyone's, and
    # the gate then finds it stored.
    assert world.log.index(("map", EVERYONE)) < world.log.index(("mapped", "alice"))


def test_a_stale_watermark_reads_a_flat_tokens_map_twice(
    world: World, postgres: None, stale: None
) -> None:
    world.rows["alice"] = {"b": 1}
    assert _resolve(_flat("*")) == ["b"]
    assert world.maps("alice") == 2 and world.maps(EVERYONE) == 1
    assert world.grant_statements() == []
    (first, second), (everyone,) = world.at(("map", "alice")), world.at(("map", EVERYONE))
    done = [*world.at(("mapped", "alice"))[:1], *world.at(("mapped", EVERYONE))]
    # sharing.readable's batch reads the two side by side; the gate reads the subject's
    # map again once the batch has ended.
    assert max(first, everyone) < min(done)
    assert second > max(done)


def test_a_stale_watermark_reads_an_inheriting_creators_map_beside_the_subjects(
    world: World, postgres: None, stale: None
) -> None:
    world.rows["alice"] = {"b": 1}
    world.creators["sa:bot"] = "alice"
    assert _resolve(_flat("*", subject="sa:bot")) == ["b"]
    assert world.maps("alice") == 1 and world.maps("sa:bot") == 2
    assert world.grant_statements() == []
    second, creator = world.at(("map", "sa:bot"))[1], world.at(("map", "alice"))[0]
    done = [world.at(("mapped", "sa:bot"))[1], world.at(("mapped", "alice"))[0]]
    # The gate's second read of the subject's map runs beside the creator's.
    assert max(second, creator) < min(done)


def test_a_stale_watermark_reads_a_delegated_creators_map_once(
    world: World, postgres: None, stale: None
) -> None:
    world.rows["alice"] = {"b": 1, "c": 2}
    assert _resolve(_delegated("*")) == ["b", "c"]
    assert world.maps("alice") == 1
    assert world.grant_statements() == []


def test_auth_off_reads_the_subjects_map_once_inside_the_ttl(
    world: World, postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Directory:
        async def fanout_namespaces(
            self, org: str, namespaces: list[str], kinds: str | None = None
        ) -> list[str]:
            return namespaces

        async def public_namespaces(self, org: str, namespaces: list[str]) -> set[str]:
            return set()

    monkeypatch.setattr(fanout, "directory", _Directory)
    monkeypatch.setattr(fanout, "auth_off_subject", lambda: "alice")
    world.rows["alice"] = {"b": 1}

    async def _twice() -> tuple[list[str], list[str]]:
        reads = []
        for _ in range(2):
            set_current_auth(None)  # clears the request's fan-out memo
            split = await fanout.namespaces_to_search(ORG, "home", "all_mine", kinds="memory")
            reads.append(split.read)
        return reads[0], reads[1]

    assert asyncio.run(_twice()) == (["home", "b"], ["home", "b"])
    assert world.maps("alice") == 1
    assert world.grant_statements() == []


def test_an_inheriting_service_account_lists_its_creators_grants(
    world: World, postgres: None
) -> None:
    world.rows = {"alice": {"b": 1}, "sa:bot": {"c": 1}}
    world.creators["sa:bot"] = "alice"
    assert _resolve(_flat("*", subject="sa:bot")) == ["b", "c"]
    assert world.maps("alice") == world.maps("sa:bot") == 1
    assert world.grant_statements() == []


def test_a_delegated_token_keeps_claim_order_inside_its_creators_map(
    world: World, postgres: None
) -> None:
    world.rows["alice"] = {"b": 1, "c": 1}
    assert _resolve(_delegated("c", "x", "b")) == ["c", "b"]
    assert world.maps("alice") == 1
    assert world.grant_statements() == []
    world.active = False
    assert _resolve(_delegated("c", "x", "b")) == []


def test_a_rank_0_row_and_an_empty_namespace_are_left_out(world: World, postgres: None) -> None:
    world.rows["alice"] = {"b": 1, "pending": 0, "": 2}
    assert _resolve(None, "alice") == ["b"]
    assert world.grant_statements() == []


def test_auth_off_falls_back_on_the_entry_and_then_answers_503(
    world: World, postgres: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every entry is past its TTL at once, and may stand in for a failed read for 600 s.
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 0)
    monkeypatch.setattr(settings, "jwt_revocation_max_stale_seconds", 600)
    world.rows["alice"] = {"b": 1}
    assert _resolve(None, "alice") == ["b"]
    world.fail = True
    assert _resolve(None, "alice") == ["b"]
    monkeypatch.setattr(settings, "jwt_revocation_max_stale_seconds", 0)
    with pytest.raises(BackendUnavailableError):
        _resolve(None, "alice")


def test_clickhouse_only_sends_its_grant_read_on_each_request_over_the_maps_spellings(
    world: World,
) -> None:
    world.rows["alice"] = {"b": 1}
    assert _resolve(_flat("*", "a")) == ["a", "b"]
    assert world.log[:4] == [
        ("map", "alice"),
        ("mapped", "alice"),
        ("aliases", "alice"),
        ("creator", "alice"),
    ]
    assert _grant_read(world.log[4])
    assert world.maps("alice") == 1, "the gate reuses the map the spellings came from"
    # The next request inside the map's TTL sends the grant read again, and no map read.
    world.log.clear()
    assert _resolve(_flat("*", "a")) == ["a", "b"]
    assert world.maps("alice") == 0 and len(world.grant_statements()) == 1


def test_clickhouse_only_lists_a_grant_under_an_alias_the_map_holds(world: World) -> None:
    """A row under the address of alice's verified alias counts in the per-request grant
    read, as it does in her map (the gate's rows); an alias the map does not hold counts
    nowhere."""
    world.rows["a@old.example"] = {"b": 1}
    world.rows["a@other.example"] = {"c": 1}
    world.held["alice"] = ("a@old.example",)
    assert _resolve(None, "alice") == ["b"]
    (read,) = world.grant_statements()
    assert read[2]["subs"] == ["alice", "a@old.example"]


def test_the_gates_uncached_read_and_the_list_take_one_set_of_spellings(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`authz.grant_role_for` and the ClickHouse-only list's grant read
    (`context._person_spellings`) both take `authz.gate_spellings`: the accounts' ties, then
    the others the map holds, each once, so the list names what the gate's read admits."""
    from server.auth import authz
    from server.auth.context import _person_spellings

    world.held["alice"] = ("alice@corp.example", "a@old.example")

    async def _aliases(org: str, subject: str, **_: Any) -> list[str]:
        return [subject, "Alice@Corp.example", "alice@corp.example"]

    read: list[list[str]] = []

    async def _read_role(org: str, namespace: str, spellings: list[str]) -> Role | None:
        read.append(spellings)
        return None

    monkeypatch.setattr("server.auth.aliases.subject_aliases", _aliases)
    monkeypatch.setattr(authz, "read_grant_role", _read_role)

    async def _both() -> list[str]:
        listed = await _person_spellings(ORG, "alice", None)
        assert await authz.grant_role_for(ORG, "b", "alice") is None
        return listed

    listed = asyncio.run(_both())
    assert read == [listed]
    assert listed == ["alice", "Alice@Corp.example", "alice@corp.example", "a@old.example"]


def test_the_gates_spellings_leave_public_to_the_public_principal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the gate's uncached read or the ClickHouse-only list counts a grant row
    under `public` for a person whose account's handle is `public`, or a row under that
    person's email for the public principal: the cached map ranks a row under `public`
    for the public principal alone and reads no tie for it, and the two reads would
    disagree."""
    from server.auth.context import _person_spellings

    async def _aliases(org: str, subject: str, **_: Any) -> list[str]:
        # The directory ties the account's handle and its verified email both ways.
        tie = {"a@corp.example": "Public", "public": "a@corp.example"}
        return [subject, tie[subject]]

    monkeypatch.setattr("server.auth.aliases.subject_aliases", _aliases)
    world.held["a@corp.example"] = ("public", "a@old.example")

    async def _spellings() -> tuple[list[str], list[str]]:
        person = await _person_spellings(ORG, "a@corp.example", None)
        return person, await _person_spellings(ORG, "public", None)

    person, principal = asyncio.run(_spellings())
    assert person == ["a@corp.example", "a@old.example"]
    assert principal == ["public"]


def test_clickhouse_only_sends_a_delegated_tokens_grant_read_over_its_creators_map(
    world: World,
) -> None:
    world.rows["alice"] = {"b": 1}
    assert _resolve(_delegated("*")) == ["b"]
    assert world.log[:4] == [
        ("active", "alice"),
        ("map", "alice"),
        ("mapped", "alice"),
        ("aliases", "alice"),
    ]
    assert _grant_read(world.log[4])
    assert world.maps("alice") == 1


def test_clickhouse_only_with_auth_off_reads_the_subjects_map_then_its_grants(
    world: World,
) -> None:
    world.rows["alice"] = {"b": 1}
    assert _resolve(None, "alice") == ["b"]
    assert world.log[:4] == [
        ("map", "alice"),
        ("mapped", "alice"),
        ("aliases", "alice"),
        ("creator", "alice"),
    ]
    assert len(world.log) == 5 and _grant_read(world.log[4])
