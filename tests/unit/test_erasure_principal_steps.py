"""A user erasure's identity steps (server/erasure/app/saga_steps.py): each
holds the claims an online writer of the same rows holds, in the documented
order. The group step moves the groups watermark when it changed something
or a write failed (one whose reply was lost may have landed); the owner
rewrite moves none, since no cached value holds an owner. The consent steps end
a consent whose newest version is in the scope, revoking it while a token minted
under it may live, and bind the ids they delete in pages that each fit one
parameter."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from server.core.principals import personal_name
from server.erasure.app import saga_steps
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG = "acme"


@pytest.fixture
def held(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every claim taken and every watermark move, in order."""
    events: list[str] = []

    def _claim(name: str) -> Any:
        @asynccontextmanager
        async def _held(*args: str) -> Any:
            events.append(f"{name} {' '.join(args[1:]) or args[0]}")
            yield

        return _held

    async def _changed(org: str, *_a: Any, kind: str = "grants") -> None:
        events.append(f"changed {kind}")

    monkeypatch.setattr(saga_steps, "group_change", _claim("group"))
    monkeypatch.setattr(saga_steps, "account_change", _claim("account"))
    monkeypatch.setattr(saga_steps, "collections_change", _claim("tree"))
    monkeypatch.setattr(saga_steps.grant_cache, "changed", _changed)
    return events


def _returns(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    async def _fake(*_a: Any, **_k: Any) -> Any:
        return value

    monkeypatch.setattr(saga_steps.principal_steps, name, _fake)


def test_groups_are_left_one_claim_each_and_moved_once(
    monkeypatch: pytest.MonkeyPatch, held: list[str]
) -> None:
    _returns(monkeypatch, "groups_of_user", ["eng", "ops"])
    _returns(monkeypatch, "remove_from_group", 1)
    assert asyncio.run(saga_steps._step_remove_from_groups_by_user(ORG, "bob")) == 2
    assert held == ["group eng", "group ops", "changed groups"]


def test_a_removal_whose_reply_is_lost_still_moves_the_watermark(
    monkeypatch: pytest.MonkeyPatch, held: list[str]
) -> None:
    """The saga's retry finds the user in no group and would announce nothing."""
    _returns(monkeypatch, "groups_of_user", ["eng", "ops"])
    calls: list[str] = []

    async def _remove(org: str, group_id: str, user_id: str) -> int:
        calls.append(group_id)
        if group_id == "ops":
            raise TimeoutError("reply lost")
        return 1

    monkeypatch.setattr(saga_steps.principal_steps, "remove_from_group", _remove)
    with pytest.raises(TimeoutError):
        asyncio.run(saga_steps._step_remove_from_groups_by_user(ORG, "bob"))
    assert calls == ["eng", "ops"] and held == ["group eng", "group ops", "changed groups"]


def test_no_group_listing_the_user_moves_no_watermark(
    monkeypatch: pytest.MonkeyPatch, held: list[str]
) -> None:
    _returns(monkeypatch, "groups_of_user", [])
    assert asyncio.run(saga_steps._step_remove_from_groups_by_user(ORG, "bob")) == 0
    assert held == []


def test_the_personal_collection_retires_under_its_directory_claim(
    monkeypatch: pytest.MonkeyPatch, held: list[str]
) -> None:
    _returns(monkeypatch, "retire_personal_collection_by_user", 1)
    assert asyncio.run(saga_steps._step_retire_personal_collection_by_user(ORG, "bob")) == 1
    assert held == [f"account {personal_name(ORG, 'user:bob')}"]


@pytest.mark.parametrize(("created", "rewritten"), [(["col-a", "col-b"], 2), ([], 0)])
def test_the_creators_id_goes_under_each_directory_claim_then_the_trees(
    monkeypatch: pytest.MonkeyPatch, held: list[str], created: list[str], rewritten: int
) -> None:
    _returns(monkeypatch, "collections_created_by", created)
    _returns(monkeypatch, "forget_collection_owner_by_user", rewritten)
    assert asyncio.run(saga_steps._step_forget_collection_owner_by_user(ORG, "bob")) == rewritten
    claims = [f"account {ns}" for ns in created] + [f"tree {ORG}"]
    # The tree's claim even with none listed: a create racing the erasure is
    # rewritten under it. No watermark: the cached tree holds no owner.
    assert held == claims


def _records(monkeypatch: pytest.MonkeyPatch, module: Any, name: str, calls: list[str]) -> None:
    async def _fake(*_a: Any, **_k: Any) -> int:
        calls.append(name)
        return 1

    monkeypatch.setattr(module, name, _fake)


def test_under_postgres_each_access_step_changes_only_its_own_store(
    monkeypatch: pytest.MonkeyPatch, held: list[str]
) -> None:
    """The grant, group, registry and tree heads and the invitations are erased by the `pg_`
    steps, under the claims the ClickHouse-only steps hold; the ClickHouse steps change only
    the rows the heads' copies left frozen, which no writer claims, so a restore of either
    store replays only its own half."""
    from server.core import pg
    from server.identity.app import grants, invites

    calls: list[str] = []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    for module, name in (
        (grants, "revoke_subject"),
        (grants, "forget_granter"),
        (invites, "forget_maker"),
        (saga_steps.principal_steps, "delete_grant_rows_of_user"),
        (saga_steps.principal_steps, "remove_from_frozen_groups"),
        (saga_steps.principal_steps, "retire_personal_collection_by_user"),
        (saga_steps.principal_steps, "forget_frozen_owner"),
        (saga_steps.pg_steps, "delete_pg_grants_by_user"),
        (saga_steps.pg_groups, "remove_member"),
        (saga_steps.pg_steps, "mark_pg_step"),
        (saga_steps.pg_steps, "retire_pg_personal_collection_by_user"),
        (saga_steps.pg_steps, "forget_pg_collection_owner_by_user"),
    ):
        _records(monkeypatch, module, name, calls)
    monkeypatch.setattr(saga_steps.pg_groups, "member_groups", _listing(["eng"]))
    monkeypatch.setattr(saga_steps.pg_steps, "pg_collections_created_by", _listing(["col-head"]))

    def run(step: Any) -> tuple[list[str], list[str]]:
        calls.clear()
        held.clear()
        asyncio.run(step(ORG, "bob"))
        return list(calls), list(held)

    revoke = ["revoke_subject", "forget_granter", "delete_pg_grants_by_user"]
    assert run(saga_steps._step_revoke_pg_grants_by_user) == (revoke, [])
    # The invitations' claims are taken inside `forget_maker`, which a stand-in replaces.
    invitations = ["forget_maker", "mark_pg_step"]
    assert run(saga_steps._step_forget_pg_invite_maker_by_user) == (invitations, [])
    frozen = ["delete_grant_rows_of_user"]
    assert run(saga_steps._step_revoke_grants_by_user) == (frozen, [])
    groups = ["remove_member", "mark_pg_step"]
    assert run(saga_steps._step_remove_from_pg_groups_by_user) == (groups, ["group eng"])
    frozen = ["remove_from_frozen_groups"]
    assert run(saga_steps._step_remove_from_groups_by_user) == (frozen, [])
    personal = [f"account {personal_name(ORG, 'user:bob')}"]
    retire = ["retire_pg_personal_collection_by_user"]
    assert run(saga_steps._step_retire_pg_personal_collection_by_user) == (retire, personal)
    assert run(saga_steps._step_retire_personal_collection_by_user) == ([], [])
    forget = ["forget_pg_collection_owner_by_user"]
    claims = ["account col-head", f"tree {ORG}"]
    assert run(saga_steps._step_forget_pg_collection_owner_by_user) == (forget, claims)
    assert run(saga_steps._step_forget_collection_owner_by_user) == (["forget_frozen_owner"], [])


def _listing(names: list[str]) -> Any:
    async def _fake(*_a: Any, **_k: Any) -> list[str]:
        return names

    return _fake


def test_the_user_steps_revoke_says_it_is_an_erasures(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the step's revoke is sent as a writer's: a row an erasure rewrote would be
    dated by the clock, and the check after a failover would count it as a later write."""
    from server.identity.app import grants

    seen: dict[str, Any] = {}

    async def revoke(org: str, subject: str, *, actor: str, erasure: bool = False) -> int:
        seen.update(revoked=subject, erasure=erasure)
        return 2

    async def forget(org: str, granter: str) -> int:
        seen["forgotten"] = granter
        return 1

    monkeypatch.setattr(grants, "revoke_subject", revoke)
    monkeypatch.setattr(grants, "forget_granter", forget)
    assert asyncio.run(saga_steps._revoke_and_forget_granter(ORG, "user:bob")) == 2
    assert seen == {"revoked": "user:bob", "erasure": True, "forgotten": "user:bob"}


# -- a bot's consents to read as a person ---------------------------------------------------


def test_a_namespace_erasure_ends_the_consents_naming_it_and_trims_a_narrowed_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a consent whose newest version no longer names the namespace is revoked
    and deleted with those that do: the person no longer approved anything there, so only
    its older versions that name it go."""
    from server.auth import consent
    from server.erasure.store.steps_principals import MatchedConsent

    calls: list[Any] = []

    async def matched(
        org: str, where: str, params: dict[str, Any], *, unended: str
    ) -> list[MatchedConsent]:
        calls.append(("read", params, unended))
        return [
            MatchedConsent("helpdesk", "ada", "named", 7, unended=True, named=True),
            MatchedConsent("helpdesk", "bob", "revoked", 5, unended=False, named=True),
            MatchedConsent("helpdesk", "cy", "narrowed", 9, unended=True, named=False),
        ]

    async def revoke(org: str, key: consent.ConsentKey, *, by: str, reason: str) -> None:
        calls.append(("revoke", key, reason))

    async def delete(org: str, ids: list[str]) -> int:
        calls.append(("delete", sorted(ids)))
        return 3

    async def trim(org: str, where: str, params: dict[str, Any], newest: dict[str, int]) -> int:
        calls.append(("trim", params, dict(newest)))
        return 1

    monkeypatch.setattr(saga_steps.principal_steps, "matched_consents", matched)
    monkeypatch.setattr(saga_steps.principal_steps, "delete_consents", delete)
    monkeypatch.setattr(saga_steps.principal_steps, "delete_older_versions", trim)
    monkeypatch.setattr(consent, "revoke", revoke)
    assert asyncio.run(saga_steps._step_delete_consents_by_ns(ORG, "support")) == 4
    assert calls == [
        ("read", {"ns": "support"}, consent.UNENDED),
        ("revoke", consent.ConsentKey("helpdesk", "ada", "named"), "erasure"),
        ("delete", ["named", "revoked"]),
        ("trim", {"ns": "support"}, {"narrowed": 9}),
    ]


def test_thousands_of_consents_are_deleted_in_pages_that_each_fit_one_parameter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an erasure binds every consent it matched in one parameter: ClickHouse
    refuses a field past its limit, so a scope of thousands of consents never finishes."""
    from clickhouse_connect.driver.binding import format_bind_value

    from server.core.ch_params import FIELD_BYTES
    from server.erasure.store import mutations, steps_principals

    sent: list[dict[str, Any]] = []

    async def count_then_mutate(table: str, *, params: dict[str, Any], **_: Any) -> int:
        sent.append(params)
        return len(params["ids"])

    monkeypatch.setattr(mutations, "count_then_mutate", count_then_mutate)
    ids = [f"{n:032x}" for n in range(5000)]
    assert asyncio.run(steps_principals.delete_consents(ORG, ids[::-1])) == len(ids)
    wholes = sent[:]
    sent.clear()
    newest = {cid: 1_800_000_000_000_000_000 + n for n, cid in enumerate(ids)}
    trimmed = asyncio.run(steps_principals.delete_older_versions(ORG, "1", {}, newest))
    assert trimmed == len(ids) and len(wholes) > 1 and len(sent) > 1
    for params in wholes + sent:
        sizes = [
            len(format_bind_value(params[k]).encode()) for k in ("ids", "newest") if k in params
        ]
        assert max(sizes) <= FIELD_BYTES, sizes
    assert [cid for p in wholes for cid in p["ids"]] == ids
    assert [cid for p in sent for cid in p["ids"]] == ids
    assert all(p["newest"] == [newest[cid] for cid in p["ids"]] for p in sent)


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_erasure_revokes_a_consent_that_expired_a_moment_ago(tmp_path: Path) -> None:
    """Fails when an erasure reads a consent that expired a minute ago as ended: a token
    minted under it may outlive it by `consent.TOKEN_TTL_MAX_S`, and once its rows are
    deleted no later revoke can add the revocation entry that refuses that token."""
    from server.auth import consent
    from server.erasure.store.predicates import CONSENT_PERSON
    from server.erasure.store.steps_principals import matched_consents

    def version(cid: str, expires_at: str, revoked: int = 0) -> str:
        return (
            f"('acme', 'helpdesk', 'ada', '{cid}', [('support', 'viewer')], now64(3) - INTERVAL 90 "
            f"DAY, {expires_at}, {revoked}, 1)"
        )

    ch = KeptCH(
        tmp_path,
        ddl("delegation_consents"),
        "INSERT INTO loom.delegation_consents (org, bot_id, person_id, consent_id, ns_roles,"
        " granted_at, expires_at, revoked, version) VALUES "
        + ", ".join(
            [
                version("a-minute-ago", "now64(3) - INTERVAL 1 MINUTE"),
                version("an-hour-ago", "now64(3) - INTERVAL 1 HOUR"),
                version("live", "now64(3) + INTERVAL 1 DAY"),
                version("revoked", "now64(3) + INTERVAL 1 DAY", revoked=1),
            ]
        ),
    )
    matched = asyncio.run(
        matched_consents(
            ORG, CONSENT_PERSON, {"spellings": ["ada"]}, unended=consent.UNENDED, ch=ch
        )
    )
    assert {c.consent_id: (c.unended, c.named) for c in matched} == {
        "a-minute-ago": (True, True),
        "an-hour-ago": (False, True),
        "live": (True, True),
        "revoked": (False, True),
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_erasure_of_a_list_of_namespaces_ends_and_trims_the_consents_naming_any(
    tmp_path: Path,
) -> None:
    """Fails when a list scope reaches the consent statements unrewritten: the namespace
    sits inside `arrayExists`'s lambda, so `namespace = {ns:String}` bound to a list
    refuses or matches nothing, in the read and in the trim of a narrowed consent alike."""
    from server.auth import consent
    from server.erasure.store.predicates import CONSENT_NS
    from server.erasure.store.steps_principals import (
        delete_consents,
        delete_older_versions,
        matched_consents,
    )

    def version(cid: str, roles: str, n: int = 1) -> str:
        return (
            f"('acme', 'helpdesk', 'ada', '{cid}', {roles}, now64(3), "
            f"now64(3) + INTERVAL 1 DAY, 0, {n})"
        )

    insert = (
        "INSERT INTO loom.delegation_consents (org, bot_id, person_id, consent_id, ns_roles,"
        " granted_at, expires_at, revoked, version) VALUES "
    )
    first = [
        version("support", "[('support', 'viewer')]"),
        version("faq", "[('docs', 'viewer'), ('faq', 'writer')]"),
        version("narrowed", "[('support', 'viewer'), ('docs', 'viewer')]"),
        version("elsewhere", "[('docs', 'viewer')]"),
    ]
    # The narrowing is a later insert, as a renewal is: one insert keeps one version a key.
    narrowing = version("narrowed", "[('docs', 'viewer')]", n=2)
    ch = KeptCH(tmp_path, ddl("delegation_consents"), insert + ", ".join(first), insert + narrowing)
    scope = {"ns": ["support", "faq"]}
    matched = asyncio.run(matched_consents(ORG, CONSENT_NS, scope, unended=consent.UNENDED, ch=ch))
    assert {c.consent_id: (c.version, c.named) for c in matched} == {
        "support": (1, True),
        "faq": (1, True),
        "narrowed": (2, False),
    }
    assert asyncio.run(delete_consents(ORG, ["support", "faq"], ch=ch)) == 2
    assert asyncio.run(delete_older_versions(ORG, CONSENT_NS, scope, {"narrowed": 2}, ch=ch)) == 1
    left = asyncio.run(
        ch.query_all("SELECT consent_id, version FROM loom.delegation_consents ORDER BY ALL")
    )
    assert [(r["consent_id"], r["version"]) for r in left] == [("elsewhere", 1), ("narrowed", 2)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_user_erasure_ends_the_consents_the_user_revoked_for_others(tmp_path: Path) -> None:
    """Fails when the user predicate leaves the revoker: a bot's disable writes the
    operator into the tombstone of every consent people gave the bot, after `admin:`, and
    erasing the operator would keep their subject there until the rows expire."""
    from server.auth import consent
    from server.erasure.store.predicates import CONSENT_PERSON
    from server.erasure.store.steps_principals import matched_consents

    def version(cid: str, person: str, revoked_by: str = "", n: int = 1) -> str:
        revoked = int(bool(revoked_by))
        return (
            f"('acme', 'helpdesk', '{person}', '{cid}', [('support', 'viewer')], now64(3), "
            f"now64(3) + INTERVAL 1 DAY, {revoked}, '{revoked_by}', {n})"
        )

    ch = KeptCH(
        tmp_path,
        ddl("delegation_consents"),
        "INSERT INTO loom.delegation_consents (org, bot_id, person_id, consent_id, ns_roles,"
        " granted_at, expires_at, revoked, revoked_by, version) VALUES "
        + ", ".join(
            [
                version("by-admin", "bob"),
                version("by-admin", "bob", revoked_by="admin:ada", n=2),
                version("by-op", "cy", revoked_by="human:user:ada"),
                version("by-adam", "dee", revoked_by="admin:adam"),
                version("by-admin-user", "fay", revoked_by="admin:user:ada"),
                version("live", "eve"),
            ]
        ),
    )
    matched = asyncio.run(
        matched_consents(
            ORG, CONSENT_PERSON, {"spellings": ["ada"]}, unended=consent.UNENDED, ch=ch
        )
    )
    assert {c.consent_id: (c.version, c.unended, c.named) for c in matched} == {
        "by-admin": (2, False, True),
        "by-op": (1, False, True),
        "by-admin-user": (1, False, True),
    }


def test_the_consent_predicate_reads_an_operator_signed_in_as_a_user_principal() -> None:
    """Fails when the revoker's prefixes are stripped one at a time: a bot's disable writes
    `admin:<subject>`, and a subject of `user:<id>` would leave `user:<id>`, which no
    spelling of the user matches, so the operator's erasure would keep it. The patterns
    are the ones `CONSENT_PERSON` sends, read with Python's `re` as ClickHouse reads them."""
    import re

    from server.erasure.store.predicates import CONSENT_PERSON, CONSENT_PREFIXES, PRINCIPAL_KINDS

    assert f"replaceRegexpOne(revoked_by, '{CONSENT_PREFIXES}', '')" in CONSENT_PERSON

    def named(column: str) -> bool:
        bare = re.sub(PRINCIPAL_KINDS, "", re.sub(CONSENT_PREFIXES, "", column, count=1), count=1)
        return bare.lower() == "ada"

    names = ["ada", "user:ada", "admin:ada", "admin:user:ada", "human:user:ada", "admin:ADA"]
    assert [c for c in names if not named(c)] == []
    assert [c for c in ["admin:adam", "user:admin:ada", "admin:bob"] if named(c)] == []


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_user_erasure_finds_the_consents_under_each_of_the_users_spellings(
    tmp_path: Path,
) -> None:
    """Fails when the user predicate matches the user id alone, case and all: a consent
    given under the person's email, in another case, or as the `user:` principal, and a
    revoke an admin made signed in by that email, would stay after the erasure."""
    from server.auth import consent
    from server.erasure.store.predicates import CONSENT_PERSON
    from server.erasure.store.steps_principals import matched_consents

    def version(cid: str, person: str, revoked_by: str = "") -> str:
        revoked = int(bool(revoked_by))
        return (
            f"('acme', 'helpdesk', '{person}', '{cid}', [('support', 'viewer')], now64(3), "
            f"now64(3) + INTERVAL 1 DAY, {revoked}, '{revoked_by}', 1)"
        )

    ch = KeptCH(
        tmp_path,
        ddl("delegation_consents"),
        "INSERT INTO loom.delegation_consents (org, bot_id, person_id, consent_id, ns_roles,"
        " granted_at, expires_at, revoked, revoked_by, version) VALUES "
        + ", ".join(
            [
                version("email", "Ada@Example.com"),
                version("principal", "user:ADA"),
                version("revoker", "bob", revoked_by="admin:ADA@example.com"),
                version("someone-else", "adam@example.com"),
            ]
        ),
    )
    spellings = ["ada", "ada@example.com"]  # lower-cased, as `folded_spellings` binds them
    matched = asyncio.run(
        matched_consents(
            ORG, CONSENT_PERSON, {"spellings": spellings}, unended=consent.UNENDED, ch=ch
        )
    )
    assert sorted(c.consent_id for c in matched) == ["email", "principal", "revoker"]


def test_a_user_erasure_reads_the_consents_under_each_of_the_users_spellings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the consent step binds the user id alone: a consent the person gave
    signed in by their email would outlive the erasure."""
    from server.auth import aliases
    from server.erasure.store.predicates import CONSENT_PERSON

    async def spellings(org: str, user_id: str, **_: Any) -> set[str]:
        return {user_id, "Ada@Example.com"}

    async def holders(org: str, names: list[str], ch: Any) -> dict[str, set[str]]:
        return {name: {"ada"} for name in names}  # one account holds each spelling

    read: list[tuple[str, dict[str, Any]]] = []

    async def matched(org: str, where: str, params: dict[str, Any], *, unended: str) -> list[Any]:
        read.append((where, params))
        return []

    async def none(*_a: Any, **_k: Any) -> int:
        return 0

    monkeypatch.setattr(aliases, "spellings", spellings)
    monkeypatch.setattr(saga_steps.alias_rows, "holders_of", holders)
    monkeypatch.setattr(saga_steps.principal_steps, "matched_consents", matched)
    monkeypatch.setattr(saga_steps.principal_steps, "delete_consents", none)
    monkeypatch.setattr(saga_steps.principal_steps, "delete_older_versions", none)
    assert asyncio.run(saga_steps._step_delete_consents_by_user(ORG, "ada")) == 0
    assert read == [(CONSENT_PERSON, {"spellings": ["ada", "ada@example.com"]})]
    assert "{uid:String}" not in CONSENT_PERSON
