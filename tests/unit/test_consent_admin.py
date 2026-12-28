"""An org admin's group consent and a member's opt-out (`server.auth.consent`): the rows
each change writes, their journal records, revocations and audit rows in their order, the
claim a change holds, the cap on live group consents, and the coverage an exchange and a
listing read for a person."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth import consent, grant_claims, oauth, revocation, sharing
from server.core import ch, governance_journal, leases
from server.core.errors import BackendUnavailableError, GrantBusyError, ValidationError
from server.erasure.domain.failure_reason import caller_audit_subject
from server.settings import settings
from tests.unit.claims_fake import MemoryClaims


def _until(days: int = 7) -> datetime:
    return (datetime.now(UTC) + timedelta(days=days)).replace(microsecond=0)


class Store:
    """`loom.delegation_consents` as FINAL reads it, for the statements of group consents
    and opt-outs, and every step in its order: the writes, the journal records, the
    revocations, the claims and the audit rows."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.log: list[tuple[str, Any]] = []
        self.sent: list[tuple[str, dict[str, Any] | None, str]] = []
        self.fail_reads = False

    def _final(self) -> list[dict[str, Any]]:
        newest: dict[tuple[str, ...], dict[str, Any]] = {}
        for r in self.rows:
            key = (r["org"], r["bot_id"], r["person_id"], r["consent_id"])
            if key not in newest or r["version"] > newest[key]["version"]:
                newest[key] = r
        return list(newest.values())

    @staticmethod
    def _live(r: dict[str, Any]) -> bool:
        return not r["revoked"] and r["expires_at"] > datetime.now(UTC).replace(tzinfo=None)

    async def query_all(
        self, sql: str, params: Any = None, *, settings: Any = None, **_: Any
    ) -> list[dict[str, Any]]:
        tag = ch.current_query_tag()
        self.sent.append((sql, settings, tag))
        if self.fail_reads:
            raise RuntimeError("ClickHouse away")
        p = params or {}
        rows = [r for r in self._final() if r["org"] == p["org"]]
        if tag == "delegation.consent_by_id":
            return [r for r in rows if r["consent_id"] == p["cid"] and r["kind"] in p["kinds"]]
        if tag == "delegation.consent_by_key":
            key = (p["bot"], p["person"], p["cid"])
            return [
                r
                for r in rows
                if (r["bot_id"], r["person_id"], r["consent_id"]) == key and r["kind"] in p["kinds"]
            ]
        if tag == "delegation.admin_count":
            return [{"n": sum(1 for r in rows if r["kind"] == "admin_group" and self._live(r))}]
        if tag == "delegation.admin_live":
            return [
                r
                for r in rows
                if (r["kind"], r["bot_id"], r["group_name"])
                == ("admin_group", p["bot"], p["group"])
                and self._live(r)
            ]
        if tag == "delegation.covering":
            found = [
                r
                for r in rows
                if self._live(r)
                and p["bot"] in ("", r["bot_id"])
                and (
                    (r["kind"] == "admin_group" and r["group_name"] in p["groups"])
                    or (r["kind"] == "opt_out" and r["person_id"] in p["persons"])
                )
            ]
            return found[: p["cap"]]
        if tag == "delegation.admin_listing":
            found = sorted(
                (
                    r
                    for r in rows
                    if r["kind"] == "admin_group"
                    and self._live(r)
                    and p["bot"] in ("", r["bot_id"])
                    and (r["bot_id"], r["consent_id"]) > (p["c0"], p["c1"])
                ),
                key=lambda r: (r["bot_id"], r["consent_id"]),
            )
            return found[: p["limit"]]
        raise AssertionError(f"an unexpected statement: {tag}")

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        return {"v": max([r["version"] for r in self.rows] or [0]) + 1}

    async def insert(self, table: str, rows: list[dict[str, Any]], *_a: Any, **_k: Any) -> None:
        assert table == consent.TABLE
        self.rows += rows
        self.log.append(("write", rows[0]))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()

    async def record(changes: Any, *, pg_conn: Any = None) -> list[str]:
        changes = [changes] if isinstance(changes, governance_journal.Change) else changes
        s.log += [(c.effect, c) for c in changes]
        return [c.record_id for c in changes]

    async def emit(event: str, **kw: Any) -> str:
        s.log.append((event, kw))
        return ""

    async def revoke(token_id: str, **kw: Any) -> dict[str, Any]:
        s.log.append(("revocation", (token_id, kw)))
        return {}

    claims = MemoryClaims()

    async def take(name: str, **kw: Any) -> Any:
        s.log.append(("claim", (name, kw)))
        return await claims.take(name, **kw)

    monkeypatch.setattr(ch, "get_client", lambda: s)
    monkeypatch.setattr(governance_journal, "record", record)
    monkeypatch.setattr(governance_journal, "outbox_store", lambda: "clickhouse")
    monkeypatch.setattr(consent.audit, "emit", emit)
    monkeypatch.setattr(consent.revocation, "revoke", revoke)
    monkeypatch.setattr(grant_claims, "take", take)
    monkeypatch.setattr(settings, "auth_delegation_enabled", True)
    return s


def _steps(s: Store) -> list[str]:
    return [step for step, _ in s.log]


async def _set(bot: str = "helpdesk", group: str = "support-team", **kw: Any) -> Any:
    return await consent.set_admin(
        "acme",
        bot,
        group,
        expires_at=kw.pop("expires_at", _until()),
        roles=kw.pop("roles", [("support", "viewer")]),
        by=kw.pop("by", "lead@example.com"),
    )


def test_an_opt_out_id_is_one_per_org_bot_and_person() -> None:
    oid = consent.opt_out_id("acme", "helpdesk", "ada@example.com")
    assert len(oid) == 32 and int(oid, 16) >= 0
    assert oid == consent.opt_out_id("acme", "helpdesk", "ada@example.com")
    others = {
        consent.opt_out_id("other", "helpdesk", "ada@example.com"),
        consent.opt_out_id("acme", "desk", "ada@example.com"),
        consent.opt_out_id("acme", "helpdesk", "bob@example.com"),
    }
    assert oid not in others and len(others) == 3


async def test_a_group_consent_is_written_under_its_claim_then_recorded_then_audited(
    store: Store,
) -> None:
    c, created = await _set()
    assert created is True
    assert _steps(store) == ["claim", "write", "widening", "auth.delegation_admin_consent_set"]
    name, kw = store.log[0][1]
    assert name == 'group_consent:["acme", "helpdesk", "support-team"]' and kw["ttl_s"] > 0
    row = store.log[1][1]
    assert (row["kind"], row["person_id"], row["group_name"], row["granted_by"]) == (
        "admin_group",
        "",
        "support-team",
        "lead@example.com",
    )
    assert row["ns_roles"] == [("support", "viewer")] and row["revoked"] == 0
    audited = store.log[-1][1]
    assert audited["actor"] == "lead@example.com"
    assert audited["subject"]["consent_id"] == c.consent_id
    assert audited["subject"]["renewed"] is False
    # The row is filed under `-` and lists the consent's namespace in the field its
    # readers scope: one whose read of the org shows none of them is told their count.
    assert (audited["namespace"], audited["subject"]["ns_roles"]) == (
        "-",
        [["support", "viewer"]],
    )
    answered = json.loads(
        caller_audit_subject(
            "auth.delegation_admin_consent_set", json.dumps(audited["subject"]), org="acme"
        )
    )
    assert (answered["ns_roles"], answered["ns_roles_hidden"]) == ([], 1)


async def test_setting_it_again_keeps_its_id_and_the_admin_who_created_it(store: Store) -> None:
    first, _ = await _set()
    later = _until(30)
    roles = [("faq", "viewer"), ("support", "writer")]
    again, created = await _set(expires_at=later, roles=roles, by="b@example.com")
    assert created is False
    assert (again.consent_id, again.granted_by, again.granted_at) == (
        first.consent_id,
        first.granted_by,
        first.granted_at,
    )
    assert (again.expires_at, again.roles) == (later, tuple(roles))
    audited = store.log[-1][1]
    assert audited["actor"] == "b@example.com" and audited["subject"]["renewed"] is True
    [live] = await consent.admin_live("acme", "helpdesk", "support-team")
    assert live.expires_at == later


async def test_a_new_group_consent_past_the_cap_is_refused_and_writes_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(consent, "MAX_GROUP_CONSENTS_PER_ORG", 1)
    await _set()
    written = len(store.rows)
    with pytest.raises(ValidationError) as e:
        await _set(group="other-team")
    assert e.value.extra["reason"] == "too_many_group_consents"
    assert len(store.rows) == written
    # Setting the one it holds again is no new consent.
    _, created = await _set(expires_at=_until(9))
    assert created is False


@pytest.mark.parametrize("busy", ["held", "unavailable"])
async def test_a_change_another_holds_answers_busy_and_writes_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, busy: str
) -> None:
    await _set()
    written = len(store.rows)

    async def take(name: str, **kw: Any) -> Any:
        if busy == "unavailable":
            raise leases.LeaseUnavailable("lease store away")
        return None

    monkeypatch.setattr(grant_claims, "take", take)
    refused = GrantBusyError if busy == "held" else grant_claims.NotClaimed
    with pytest.raises(refused):
        await _set(expires_at=_until(9))
    with pytest.raises(refused):
        await consent.revoke_admin("acme", "helpdesk", "support-team", by="lead@example.com")
    assert len(store.rows) == written
    assert "revocation" not in _steps(store)


async def test_a_revoke_ends_the_tokens_then_records_then_writes_its_tombstone(
    store: Store,
) -> None:
    c, _ = await _set()
    del store.log[:]
    ended = await consent.revoke_admin("acme", "helpdesk", "support-team", by="b@example.com")
    assert ended == [c.consent_id]
    assert _steps(store) == [
        "claim",
        "revocation",
        "restrictive",
        "write",
        "auth.delegation_admin_consent_revoked",
    ]
    token_id, kw = store.log[1][1]
    assert token_id == c.consent_id
    assert kw["expires_at"] == c.expires_at + timedelta(seconds=consent.TOKEN_TTL_MAX_S)
    tombstone = store.log[3][1]
    assert (tombstone["revoked"], tombstone["revoked_by"], tombstone["granted_by"]) == (
        1,
        "b@example.com",
        "lead@example.com",
    )
    del store.log[:]
    assert await consent.revoke_admin("acme", "helpdesk", "support-team", by="b") == []
    assert _steps(store) == []


async def test_an_opt_out_revokes_first_then_writes_its_row_once(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, _ = await _set()
    del store.log[:]
    now = datetime.now(UTC)
    monkeypatch.setattr(consent, "_now", lambda: now)
    assert await consent.opt_out("acme", "helpdesk", "ada", admin_consent_id=c.consent_id)
    oid = consent.opt_out_id("acme", "helpdesk", "ada")
    assert _steps(store) == [
        "claim",
        "revocation",
        "restrictive",
        "write",
        "auth.delegation_opted_out",
    ]
    assert store.log[0][1][0] == 'consent:["acme", "helpdesk", "ada"]'
    token_id, kw = store.log[1][1]
    assert token_id == oid and kw["revoked_by"] == "ada"
    # Past every token's lifetime and the leeway at its cap, which a replica whose leeway
    # was raised during a roll verifies within, issued before the opt-out's row lands on a
    # replica whose clock runs ahead.
    lifetime = consent.TOKEN_TTL_MAX_S + oauth.setting_cap("jwt_leeway_seconds")
    lands = grant_claims.TTL_S + revocation.CLOCK_SKEW_S
    assert kw["expires_at"] == now + timedelta(seconds=lifetime + lands)
    row = store.log[3][1]
    assert (row["kind"], row["person_id"], row["consent_id"], row["group_name"]) == (
        "opt_out",
        "ada",
        oid,
        "",
    )
    assert row["ns_roles"] == [] and row["expires_at"] == consent.OPT_OUT_UNTIL.replace(tzinfo=None)
    assert store.log[-1][1]["subject"] == {
        "bot": "helpdesk",
        "consent_id": c.consent_id,
        "opt_out_id": oid,
    }
    del store.log[:]
    assert not await consent.opt_out("acme", "helpdesk", "ada", admin_consent_id=c.consent_id)
    assert _steps(store) == ["claim"]


@pytest.fixture
def groups(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    held: dict[str, list[str]] = {"ada": ["group:support-team"]}

    async def groups_of(org: str, principal: str) -> list[str]:
        if held.get("fail"):
            raise RuntimeError("grant store away")
        return held.get(principal, [])

    monkeypatch.setattr(sharing, "groups_of", groups_of)
    return held


async def test_coverage_names_each_bot_a_group_of_the_person_is_consented_for(
    store: Store, groups: dict[str, list[str]]
) -> None:
    short, _ = await _set(expires_at=_until(3))
    await _set(bot="desk", group="other-team")
    groups["ada"] = ["group:support-team", "group:sales"]
    longer, _ = await _set(group="sales", expires_at=_until(20))

    found = await consent.covering("acme", "ada", ["ada"])
    assert set(found) == {"helpdesk"}
    cover = found["helpdesk"]
    # The token's consent is the one that ends last.
    assert cover.consent is not None and cover.consent.consent_id == longer.consent_id
    assert {c.consent_id for c in cover.covering} == {short.consent_id, longer.consent_id}
    assert cover.opted_out is False
    assert await consent.covering("acme", "ada", ["ada"], bot="desk") == {}


async def test_an_opt_out_under_any_spelling_outranks_every_group_consent_of_its_bot(
    store: Store, groups: dict[str, list[str]]
) -> None:
    c, _ = await _set()
    await consent.opt_out("acme", "helpdesk", "user:ada", admin_consent_id=c.consent_id)
    found = await consent.covering("acme", "ada", ["ada", "user:ada"], bot="helpdesk")
    assert found["helpdesk"].consent is None and found["helpdesk"].opted_out is True
    assert [x.consent_id for x in found["helpdesk"].covering] == [c.consent_id]


async def test_a_person_in_no_group_reads_no_consent(
    store: Store, groups: dict[str, list[str]]
) -> None:
    await _set()
    store.sent.clear()
    assert await consent.covering("acme", "bob", ["bob"]) == {}
    assert store.sent == []


async def test_coverage_that_cannot_be_read_whole_is_unavailable(
    store: Store, groups: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _set()
    await _set(group="sales")
    groups["ada"] = ["group:support-team", "group:sales"]
    monkeypatch.setattr(consent, "MAX_GROUP_CONSENTS_PER_ORG", 1)  # a cap of three rows
    await consent.opt_out("acme", "helpdesk", "ada", admin_consent_id="x" * 32)
    with pytest.raises(BackendUnavailableError):
        await consent.covering("acme", "ada", ["ada"])
    groups["fail"] = ["yes"]
    with pytest.raises(BackendUnavailableError):
        await consent.covering("acme", "ada", ["ada"])


async def test_the_listing_pages_the_live_group_consents_in_key_order(store: Store) -> None:
    made = [(await _set(group=f"team-{n}"))[0] for n in range(3)]
    await consent.revoke_admin("acme", "helpdesk", "team-1", by="lead@example.com")
    first, more = await consent.admin_listing("acme", view=None, limit=1)
    assert more is True and len(first) == 1
    rest, more = await consent.admin_listing(
        "acme", view=None, after=(first[0].bot, first[0].consent_id), limit=5
    )
    assert more is False
    listed = {c.consent_id for c in first + rest}
    assert listed == {made[0].consent_id, made[2].consent_id}


async def test_every_group_consent_read_is_a_tagged_decision_statement(
    store: Store, groups: dict[str, list[str]]
) -> None:
    await consent.admin_live("acme", "helpdesk", "support-team")
    await consent.admin_count("acme")
    await consent.covering("acme", "ada", ["ada"])
    await consent.admin_listing("acme", view=None, limit=5)
    tags = [tag for _, _, tag in store.sent]
    assert tags == [
        "delegation.admin_live",
        "delegation.admin_count",
        "delegation.covering",
        "delegation.admin_listing",
    ]
    for sql, sent, _ in store.sent:
        assert sent == ch.decision_settings() and "FINAL" in sql


async def test_a_group_consent_read_that_fails_is_unavailable(store: Store) -> None:
    store.fail_reads = True
    with pytest.raises(consent.ConsentUnavailable):
        await consent.admin_live("acme", "helpdesk", "support-team")
    with pytest.raises(consent.ConsentUnavailable):
        await _set()


async def test_an_erasure_ends_a_group_consent_and_never_an_opt_out(store: Store) -> None:
    """Fails when `revoke`, which the erasure of the admin who set a group consent calls,
    finds only a person's consent: the rows would be deleted with the tokens issued under
    them still served until they expire."""
    c, _ = await _set()
    [(_, (set_claim, _))] = [entry for entry in store.log if entry[0] == "claim"]
    await consent.opt_out("acme", "helpdesk", "ada", admin_consent_id=c.consent_id)
    del store.log[:]
    group = consent.ConsentKey("helpdesk", "", c.consent_id)
    assert await consent.revoke("acme", group, by="-", reason="erasure")
    assert _steps(store) == [
        "claim",
        "revocation",
        "restrictive",
        "write",
        "auth.delegation_admin_consent_revoked",
    ]
    # The claim a re-set holds: the two never interleave.
    assert store.log[0][1][0] == set_claim
    del store.log[:]
    oid = consent.opt_out_id("acme", "helpdesk", "ada")
    assert not await consent.revoke(
        "acme", group._replace(person="ada", consent_id=oid), by="-", reason="erasure"
    )
    assert _steps(store) == ["claim"] and store.log[0][1][0].startswith("consent:")


async def test_an_erasure_ends_the_version_a_re_set_wrote_while_it_waited_for_the_claim(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the erasure's revoke of a group consent ends the version it read before
    taking the claim: its tombstone would not be of the re-set that committed meanwhile."""
    c, _ = await _set()
    later = _until(30).replace(tzinfo=None)
    claims = MemoryClaims()

    async def take(name: str, **kw: Any) -> Any:
        if name.startswith("group_consent:"):
            # A re-set that held the claim first commits a later expiry under the same id.
            newest = store.rows[-1]
            store.rows.append({**newest, "expires_at": later, "version": newest["version"] + 1})
        return await claims.take(name, **kw)

    monkeypatch.setattr(grant_claims, "take", take)
    key = consent.ConsentKey("helpdesk", "", c.consent_id)
    assert await consent.revoke("acme", key, by="-", reason="erasure")
    tombstone = store.rows[-1]
    assert (tombstone["revoked"], tombstone["expires_at"]) == (1, later)
    assert await consent.admin_live("acme", "helpdesk", "support-team") == []


async def test_a_revoked_group_consent_is_never_set_again_under_its_id(store: Store) -> None:
    first, _ = await _set()
    await consent.revoke_admin("acme", "helpdesk", "support-team", by="lead@example.com")
    again, created = await _set()
    assert created is True and again.consent_id != first.consent_id


async def test_two_live_group_consents_from_a_race_are_both_ended(store: Store) -> None:
    first, _ = await _set()
    raced = {**store.rows[-1], "consent_id": "e" * 32, "version": store.rows[-1]["version"] + 1}
    store.rows.append(raced)
    ended = await consent.revoke_admin("acme", "helpdesk", "support-team", by="lead@example.com")
    assert sorted(ended) == sorted([first.consent_id, "e" * 32])
    assert [s for s in _steps(store) if s == "revocation"] == ["revocation", "revocation"]
    assert await consent.admin_live("acme", "helpdesk", "support-team") == []


async def test_an_opt_out_whose_record_fails_writes_no_row(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import GovernanceOutboxUnavailable

    async def refuse(changes: Any, *, pg_conn: Any = None) -> list[str]:
        raise GovernanceOutboxUnavailable()

    monkeypatch.setattr(governance_journal, "record", refuse)
    with pytest.raises(GovernanceOutboxUnavailable):
        await consent.opt_out("acme", "helpdesk", "ada", admin_consent_id="c" * 32)
    assert _steps(store) == ["claim", "revocation"] and store.rows == []
