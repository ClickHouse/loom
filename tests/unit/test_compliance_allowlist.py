"""What a pack's rows may hold: each section keeps the fields its allowlist names and no
other, a nested object or list the fields of its own allowlist, no allowlist names a hash,
a secret or a content field, the allowlists follow the models the reads answer, no secret
value seeded into a read reaches a pack, and the manifest's key history holds public keys
only."""

from __future__ import annotations

import asyncio
import io
import json
import re
import zipfile
from datetime import UTC, datetime
from typing import Any

import pytest

from server.erasure.api.erasure import ErasureStatusOutput
from server.insights.api.models_audit import AuditListRow
from server.insights.api.models_reads import ReceiptRow
from server.insights.app import audit as audit_app
from server.insights.app import compliance_sections as sections
from server.insights.store.audit import AuditRow
from tests.unit._audit_key_fake import fake_audit_key
from tests.unit._compliance_world import World, pack_files
from tests.unit._evidence_pack import capture, pack_bytes, plan_of

# A name that could carry a hash, a secret or content. `title` and `token` are anchored:
# `titles_rewritten` and `titles_kept` are counts and `token_id` names a token, not its
# value.
LEAKY = re.compile(
    r"(?i)(row_hash|_sha256$|digest|hash$|secret|password|token$|credential_enc|content$"
    r"|body|text$|note$|^value$|(^|_)title(_|$))"
)
WINDOW = sections.Window(datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC))


@pytest.mark.parametrize("section", sorted(sections.ALLOWLIST))
def test_no_allowlist_names_a_hash_a_secret_or_content(section: str) -> None:
    assert sorted(n for n in sections.ALLOWLIST[section] if LEAKY.search(n)) == []


def test_the_pattern_catches_what_it_is_for() -> None:
    for name in ("row_hash", "content_sha256", "op_digest", "token", "title", "body", "value"):
        assert LEAKY.search(name), name
    for name in ("titles_kept", "token_id", "subject", "receipts"):
        assert not LEAKY.search(name), name


def test_the_allowlists_follow_the_models() -> None:
    assert sections.ALLOWLIST["reads"] == frozenset(ReceiptRow.model_fields) - {
        "content_sha256",
        "op_digest",
    }
    assert sections.READS_DROPPED <= frozenset(ReceiptRow.model_fields)
    assert sections.ALLOWLIST["erasures"] == (
        frozenset(ErasureStatusOutput.model_fields) - sections.ERASURE_DROPPED
    )
    assert sections.ALLOWLIST["audit"] == frozenset(AuditListRow.model_fields) - {"row_hash"}


def test_a_dropped_field_never_reaches_a_line() -> None:
    receipt = {"receipt_id": "r1", "content_sha256": "ab" * 32, "op_digest": "cd" * 32}
    assert sections.project("reads", receipt) == {"receipt_id": "r1"}
    hashed = {name: "x" for name in sections.ERASURE_DROPPED}
    assert sections.project("erasures", {"erasure_id": "e1", **hashed}) == {"erasure_id": "e1"}


def test_a_nested_row_keeps_its_own_allowlist_and_a_count_map_its_counts() -> None:
    status = {
        "erasure_id": "e1",
        "waiting_on_holds": [{"hold_id": "h1", "namespace": "team", "reason": "litigation"}],
        "residue": {"loom.memories": 0, "note": "kept"},
        "census": None,
        "unknown_map": {"a": 1},
    }
    assert sections.project("erasures", status) == {
        "erasure_id": "e1",
        "waiting_on_holds": [{"hold_id": "h1", "namespace": "team"}],
        "residue": {"loom.memories": 0},
        "census": None,
    }


def _audit_row(ts: datetime, request_id: str) -> AuditRow:
    return AuditRow(
        ts=ts,
        event_type="memory.set",
        org="acme",
        namespace="team",
        actor="human:ana@example.com",
        subject='{"key":"k1"}',
        request_id=request_id,
        row_hash="ab" * 32,
    )


async def test_the_audit_reader_reads_each_month_newest_first_under_one_scope(
    monkeypatch,
) -> None:
    """`audit.list`'s org-wide pages, a calendar month at a time, newest month first: each
    statement bounded to its month, a month's next page read after its keyset, the scope
    resolved once, and every row allowlisted."""
    stored = [
        _audit_row(datetime(2026, 3, 5, tzinfo=UTC), "r-mar-2"),
        _audit_row(datetime(2026, 3, 2, tzinfo=UTC), "r-mar-1"),
        _audit_row(datetime(2026, 1, 20, tzinfo=UTC), "r-jan"),
    ]
    scope = (" AND namespace IN {ns:Array(String)}", {"ns": ["team"]})
    scopes: list[str] = []
    reads: list[tuple[datetime, datetime, Any]] = []

    async def org_wide_scope(org: str) -> tuple[str, dict[str, Any]]:
        scopes.append(org)
        return scope

    async def list_page(org: str, **kw: Any) -> list[AuditRow]:
        assert (kw["scope_where"], kw["scope_params"]) == scope
        since, until, before = kw["since"], kw["until"], kw.get("before")
        reads.append((since, until, before))
        kept = [
            r
            for r in stored
            if since <= r.ts < until and (before is None or (r.ts, r.request_id) < before)
        ]
        return kept[: kw["limit"]]

    async def nothing_named(org: str, events: Any, **_: Any) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(sections, "org_wide_scope", org_wide_scope)
    monkeypatch.setattr(sections, "AUDIT_PAGE", 1)
    monkeypatch.setattr(audit_app.audit_repo, "list_page", list_page)
    monkeypatch.setattr(audit_app, "readable_names", nothing_named)
    monkeypatch.setattr(audit_app, "listed_namespaces", nothing_named)
    window = sections.Window(datetime(2026, 1, 15, tzinfo=UTC), datetime(2026, 3, 10, tzinfo=UTC))
    pages = [page async for page in sections.READERS["audit"].pages("acme", window)]
    assert [[r["request_id"] for r in p] for p in pages] == [
        ["r-mar-2"],
        ["r-mar-1"],
        [],
        ["r-jan"],
    ]
    assert all(set(r) == sections.ALLOWLIST["audit"] for p in pages for r in p)
    assert all(r["mirror"] is False for p in pages for r in p)
    assert scopes == ["acme"]
    mar, feb, jan = (
        (datetime(2026, 3, 1, tzinfo=UTC), window.until),
        (datetime(2026, 2, 1, tzinfo=UTC), datetime(2026, 3, 1, tzinfo=UTC)),
        (window.since, datetime(2026, 2, 1, tzinfo=UTC)),
    )
    assert reads == [
        (*mar, None),
        (*mar, (stored[0].ts, "r-mar-2")),
        (*feb, None),
        (*jan, None),
    ]


async def test_the_audit_reader_reads_nothing_for_a_caller_who_reads_no_namespace(
    monkeypatch,
) -> None:
    async def org_wide_scope(org: str) -> None:
        return None

    async def list_page(org: str, **kw: Any) -> list[AuditRow]:
        raise AssertionError("no statement for a caller who reads none of the org")

    monkeypatch.setattr(sections, "org_wide_scope", org_wide_scope)
    monkeypatch.setattr(audit_app.audit_repo, "list_page", list_page)
    assert [p async for p in sections.READERS["audit"].pages("acme", WINDOW)] == [[]]


async def test_the_erasure_reader_keeps_the_window_and_allowlisted_fields(monkeypatch) -> None:
    requested = [
        ("e3", datetime(2026, 2, 3, tzinfo=UTC)),  # after the window
        ("e2", datetime(2026, 1, 15, tzinfo=UTC)),
        ("e1", datetime(2025, 12, 30, tzinfo=UTC)),  # before it: the walk stops
    ]
    pages_read: list[str | None] = []

    async def requested_page(org: str, *, cursor: str | None, limit: int):
        pages_read.append(cursor)
        return requested, "next"

    async def status(erasure_id: str) -> dict[str, Any]:
        out = ErasureStatusOutput(found=True, erasure_id=erasure_id, residue={"t": 1})
        return {**out.model_dump(mode="json"), "added_later": "x"}

    monkeypatch.setattr(sections.erasures, "requested_page", requested_page)
    monkeypatch.setattr(sections.erasures, "status", status)
    pages = [page async for page in sections.READERS["erasures"].pages("acme", WINDOW)]
    assert [r["erasure_id"] for p in pages for r in p] == ["e2"]
    assert set(pages[0][0]) <= sections.ALLOWLIST["erasures"]
    assert pages_read == [None]


async def test_the_erasure_reader_reads_statuses_side_by_side_in_order(monkeypatch) -> None:
    """Up to STATUS_READS statuses are read at once, the page keeps the list's order, and
    one that fails fails the page."""
    requested = [(f"e{i}", datetime(2026, 1, 20 - i, tzinfo=UTC)) for i in range(10)]
    in_flight, most = 0, 0

    async def requested_page(org: str, *, cursor: str | None, limit: int):
        return requested, None

    async def status(erasure_id: str) -> dict[str, Any] | None:
        nonlocal in_flight, most
        in_flight += 1
        most = max(most, in_flight)
        # Later ids answer first.
        await asyncio.sleep(0.001 * (10 - int(erasure_id[1:])))
        in_flight -= 1
        if erasure_id == "e9" and failing:
            raise RuntimeError("store down")
        return None if erasure_id == "e3" else {"erasure_id": erasure_id}

    monkeypatch.setattr(sections.erasures, "requested_page", requested_page)
    monkeypatch.setattr(sections.erasures, "status", status)
    failing = False
    pages = [page async for page in sections.READERS["erasures"].pages("acme", WINDOW)]
    assert [r["erasure_id"] for p in pages for r in p] == [f"e{i}" for i in range(10) if i != 3]
    assert most == sections.STATUS_READS
    failing = True
    with pytest.raises(ExceptionGroup) as failed:
        [page async for page in sections.READERS["erasures"].pages("acme", WINDOW)]
    assert failed.group_contains(RuntimeError, match="store down")


async def test_the_erasure_probe_reads_one_batch_and_the_rest_as_the_file_is_written(
    monkeypatch,
) -> None:
    """The first page holds the first STATUS_READS statuses alone, so the steps before the
    stream read a handful whatever the window holds; the rest of the list follows."""
    requested = [(f"e{i}", datetime(2026, 1, 20 - i, tzinfo=UTC)) for i in range(10)]
    asked: list[str] = []

    async def requested_page(org: str, *, cursor: str | None, limit: int):
        return requested, None

    async def status(erasure_id: str) -> dict[str, Any]:
        asked.append(erasure_id)
        return {"erasure_id": erasure_id}

    monkeypatch.setattr(sections.erasures, "requested_page", requested_page)
    monkeypatch.setattr(sections.erasures, "status", status)
    pages = sections.READERS["erasures"].pages("acme", WINDOW)
    first = await anext(pages)
    assert [r["erasure_id"] for r in first] == [f"e{i}" for i in range(sections.STATUS_READS)]
    assert len(asked) == sections.STATUS_READS
    rest = [r["erasure_id"] for page in [p async for p in pages] for r in page]
    assert rest == [f"e{i}" for i in range(sections.STATUS_READS, 10)]


# The counts of a person receipt that take in what the erasure purged or left in
# namespaces outside the reader's view: the one part of it such items may change.
OUTSIDE_COUNTS = frozenset(
    {"decisions_purged", "decisions_outside_scope", "derived_outside_scope", "outside_left"}
)


async def test_a_person_receipt_is_the_same_whatever_the_person_holds_out_of_view(
    monkeypatch,
) -> None:
    """A person erasure's receipt in the pack is the same bytes whether or not the person
    held items in a namespace the exporter's view hides, but for the counts that take
    them in: that namespace, where it purged a decision and left a decision and a derived
    row, is named nowhere."""
    from server.auth.jwt import AuthInfo
    from server.auth.org_view import OrgWideView
    from server.erasure.app import handlers, speaker_derived
    from server.erasure.domain.receipts import OUTSIDE_RECORDED
    from server.erasure.domain.scopes import read_speaker_scope
    from server.insights.app.compliance import json_line
    from server.operations.base import Role
    from tests.unit import speaker_world as sw

    async def no_waits(org: str, erasure_ids: list[str], **kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(speaker_derived.waits_store, "derived_wait_counts", no_waits)
    exporter = AuthInfo(
        subject="dana@acme.com",
        org=sw.ORG,
        namespaces=("*",),
        roles=(Role.ADMIN,),
        is_service_account=False,
    )
    view = OrgWideView(frozenset({"vault"}), None)
    scope = read_speaker_scope(sw.stored(sw.request(namespaces=[sw.NS])))

    async def receipt(
        reached: list[str], counts: dict[str, int], recorded: dict[str, int]
    ) -> dict[str, Any]:
        """`erasure.status`'s person fields for the exporter, as the handler sets them."""
        out = ErasureStatusOutput(
            found=True, erasure_id=sw.ERASURE_ID, org=sw.ORG, scope_type="speaker"
        )
        detail = {"counts": counts, "reached": reached, OUTSIDE_RECORDED: recorded}
        handlers._set_speaker_counts(out, counts)
        await handlers._set_derived_fields(out, sw.ORG, counts)
        handlers._set_outside_fields(out, exporter, scope, detail, view)
        return out.model_dump(mode="json")

    async def erasures_file(answer: dict[str, Any]) -> bytes:
        async def requested_page(org: str, *, cursor: str | None, limit: int):
            return [(sw.ERASURE_ID, datetime(2026, 1, 15, tzinfo=UTC))], None

        async def status(erasure_id: str) -> dict[str, Any]:
            return answer

        monkeypatch.setattr(sections.erasures, "requested_page", requested_page)
        monkeypatch.setattr(sections.erasures, "status", status)
        pages = sections.READERS["erasures"].pages(sw.ORG, WINDOW)
        return b"".join([json_line(r) async for page in pages for r in page])

    none_left = {"speaker.decisions": 0, "speaker.derived": 0}
    alone = await erasures_file(await receipt([sw.NS], {"decisions_purged": 1}, none_left))
    beside = await erasures_file(
        await receipt(
            [sw.NS, "vault"],
            {"decisions_purged": 2, "decisions_outside_scope": 1, "derived_outside_scope": 1},
            {"speaker.decisions": 1, "speaker.derived": 1},
        )
    )
    assert alone != beside
    assert b"vault" not in alone + beside

    def rest(line: bytes) -> dict[str, Any]:
        return {k: v for k, v in json.loads(line).items() if k not in OUTSIDE_COUNTS}

    assert rest(alone) == rest(beside)


async def test_the_key_history_holds_public_keys_only(monkeypatch) -> None:
    keys = fake_audit_key(monkeypatch)
    keys.rotate()
    capture(monkeypatch)
    data = await pack_bytes(plan_of(["audit"]), {"audit": []})
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        manifest = json.loads(z.read("manifest.json"))
    assert manifest["key_history"] == [
        {"kid": keys.kids[i], "vkey": keys.vkey(i)} for i in range(2)
    ]


def test_the_access_allowlists_follow_the_reads_they_copy() -> None:
    """Every name an access section keeps is one its read answers, or one the reader adds
    (each row's namespace, the person's last activity, the upstream host and who holds a
    source's endpoint), and every name of a source's tier check is one its view answers."""
    from server.core.environment_tier import TierCheckView, TierOverrideView
    from server.identity.api.models_credentials import (
        CredentialEntry,
        CredentialHolder,
        CredentialUse,
        FeedReference,
        WorkerReference,
    )
    from server.identity.api.models_delegation import DelegationRow
    from server.identity.api.models_grants import _GrantEntry
    from server.knowledge.api.models_legal_holds import Hold
    from server.knowledge.api.models_sources import (
        EffectiveRetention,
        KnowledgeSourceEntry,
        PendingChange,
        RuleOut,
    )
    from server.live.api.models_sources import LiveSourceRow

    def fields(*models: Any) -> frozenset[str]:
        return frozenset(n for m in models for n in m.model_fields)

    allow = sections.ALLOWLIST
    assert allow["grants"] <= fields(_GrantEntry) | {
        "namespace",
        "last_active",
        "last_active_withheld",
    }
    assert allow["credentials"] <= fields(CredentialEntry)
    assert allow["credentials.holder"] <= fields(CredentialHolder)
    assert allow["credentials.reference"] <= fields(WorkerReference) - {"profile_digest"}
    assert allow["credentials.feed"] <= fields(FeedReference)
    assert allow["credentials.uses"] <= fields(CredentialUse)
    sources = fields(KnowledgeSourceEntry, LiveSourceRow, Hold)
    added = {"namespace", "upstream_host", "held_by"}
    assert allow["governance"] <= sources | added
    assert allow["governance.tier_check"] <= fields(TierCheckView)
    assert allow["governance.tier_check.override"] <= fields(TierOverrideView)
    assert allow["governance.effective_retention"] <= fields(EffectiveRetention)
    assert allow["governance.pending_changes"] <= fields(PendingChange)
    assert allow["governance.rules"] <= fields(RuleOut) - {"value", "note"}
    bot_names = allow["bots"] - fields(DelegationRow)
    assert bot_names <= set(_LISTED_BOT_KEYS)
    assert allow["bots.flags"] <= set(_FLAG_KEYS)


# The keys `/v1/admin/bots.list` answers for a bot and its flags (account_admin's
# `_listed_bot`, `bot_flags.flags_out(row=True)`), as one listed bot shows them: its
# registry fields, then what its org's reads show.
_REGISTRY_BOT_KEYS = (
    "name",
    "org",
    "active",
    "namespace_roles",
    "key",
    "issuer",
    "audience",
    "claims",
    "agent_claim",
    "jwks_uri",
    "max_token_s",
    "max_agents",
    "max_access_token_s",
    "platform_admin",
    "flags",
    "label",
    "audience_groups",
    "redirect_uris",
    "public_client",
    "client_id_url",
    "quota",
    "updated_by",
)
_LISTED_BOT_KEYS = (*_REGISTRY_BOT_KEYS, "reads_as", "reads_as_complete", "use", "answers_unmapped")
_FLAG_KEYS = (
    "read_only",
    "grants_only",
    "grants_only_max_role",
    "acting_for",
    "require_audience",
    "companion_writer",
    "declares_derivation",
    "isolates_contexts",
    "unknown",
    "delegation",
)


async def test_a_listed_bot_has_the_keys_the_bots_allowlist_reads(monkeypatch) -> None:
    """The bots listing's own answer, read with its views stubbed, keeps the keys
    `_LISTED_BOT_KEYS` names: a key it renames fails here before a pack drops it. Its
    registry fields alone, which the pack lists, read no mapping, use or unmapped answer
    and lose nothing the bots allowlist keeps."""
    from server.auth.org_view import OrgWideView
    from server.identity.app import account_admin, bot_view
    from server.identity.store import bot_activity, bot_use
    from server.knowledge.app import source_reads_as

    async def view_for(info: Any, org: str) -> OrgWideView:
        return OrgWideView(hidden=frozenset(), readable=frozenset())

    async def mapped_sources(org: str, labels: Any, **cut: Any) -> Any:
        return source_reads_as.NO_MAPPINGS

    async def use_in_view(org: str, bots: Any, **cut: Any) -> dict[str, Any]:
        return {}

    async def unmapped(org: str, subjects: Any, namespaces: Any) -> set[Any]:
        return set()

    monkeypatch.setattr(bot_view, "view_for", view_for)
    monkeypatch.setattr(source_reads_as, "mapped_sources", mapped_sources)
    monkeypatch.setattr(bot_use, "use_in_view", use_in_view)
    monkeypatch.setattr(bot_activity, "bots_answering_unmapped", unmapped)
    row = {
        "name": "b1",
        "org": "acme",
        "active": 1,
        "ns_roles": [("team", "viewer")],
        "has_key": 1,
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 10,
        "max_access_token_s": 3600,
        "platform_admin": 0,
        "updated_by": "cli:root",
    }
    [listed] = await account_admin.listed_bots(None, [row])
    assert tuple(listed) == _LISTED_BOT_KEYS
    assert tuple(listed["flags"]) == _FLAG_KEYS
    assert set(sections.project("bots", listed)) == sections.ALLOWLIST["bots"] & set(listed)

    async def unread(*args: Any, **kw: Any) -> Any:
        raise AssertionError("the registry's fields read no mapping, use or unmapped answer")

    for module, name in (
        (source_reads_as, "mapped_sources"),
        (bot_use, "use_in_view"),
        (bot_activity, "bots_answering_unmapped"),
    ):
        monkeypatch.setattr(module, name, unread)
    [registry] = await account_admin.registry_bots(None, [row], platform=False)
    assert tuple(registry) == _REGISTRY_BOT_KEYS
    assert sections.project("bots", registry) == sections.project("bots", listed)


def test_a_nested_object_keeps_its_own_allowlist_and_one_with_none_is_dropped() -> None:
    source = {
        "name": "wiki",
        "tier_check": {
            "state": "overridden",
            "tier": "internal",
            "checked_by_rule": "r-9",
            "override": {"tier": "internal", "by": "ana", "reason": "approved", "token": "t"},
        },
        "reader": {"profile": "x"},  # allowlisted, but no allowlist of its own
        "sync": {"last": "2026-01-02"},  # not allowlisted at all
        "rules": [{"rule_id": "r1", "value": {"title": "Payroll"}, "note": "n", "removed": 2}],
        "rule_counts": {"title": 3, "note": "x"},
    }
    assert sections.project("governance", source) == {
        "name": "wiki",
        "tier_check": {
            "state": "overridden",
            "tier": "internal",
            "override": {"tier": "internal", "by": "ana", "reason": "approved"},
        },
        "rules": [{"rule_id": "r1", "removed": 2}],
        "rule_counts": {"title": 3},
    }


# What no pack byte may hold: a sealed credential's value, a bot's key, a password hash
# and a DSN's password, each seeded into the reads the access sections copy.
SECRETS = (
    "sk-live-5f2a9c0d1e",
    "BEGIN PUBLIC KEY MIIBIjAN",
    "$argon2id$v=19$m=65536$c2FsdHNhbHQ",
    "hunter2-dsn-password",
)


def _seeded(world: World) -> None:
    sealed, key, hashed, password = SECRETS
    world.namespaces["acme"] = ["team"]
    world.serve(
        "admin.users",
        "acme",
        None,
        {
            "users": [
                {
                    "subject": "ana@example.com",
                    "last_active": "2026-01-03T00:00:00Z",
                    "grants": [],
                    "password_hash": hashed,
                    "contact_email": "ana@example.com",
                }
            ],
            "total": 1,
        },
    )
    world.serve(
        "grants.list",
        "acme",
        "team",
        {"rows": [{"subject": "ana@example.com", "role": "admin", "password": hashed}]},
    )
    world.registry = [{"name": "b1", "org": "acme"}]
    world.bots["b1"] = {
        "name": "b1",
        "key": True,
        "public_keys": key,
        "jwks_uri": f"https://u:{password}@keys.example.com/jwks",
        "claims": {"secret": sealed},
        "flags": {"read_only": True, "unknown": [key]},
    }
    world.serve(
        "credentials.list",
        "acme",
        None,
        {
            "credentials": [
                {
                    "credential_id": "c1",
                    "kind": "source",
                    "held_by": "loom",
                    "value": sealed,
                    "proof": sealed,
                    "reference": {"worker_id": "w1", "profile_digest": key},
                    "uses": [{"kind": "source", "name": "wiki", "secret": sealed}],
                }
            ]
        },
    )
    world.serve(
        "live.source.list",
        "acme",
        "team",
        {
            "sources": [
                {
                    "name": "metrics",
                    "engine": "clickhouse",
                    "host": f"reader:{password}@db.example.com",
                    "login": "reader",
                    "hop_grant_public_key": key,
                }
            ]
        },
    )


async def test_no_secret_value_reaches_any_byte_of_a_pack(monkeypatch) -> None:
    """Each access reader runs on reads seeded with a sealed credential, a bot
    key, a password hash and a DSN with a password, in fields no allowlist names and inside
    hosts; none of them is in any file of the pack, the manifest included."""
    fake_audit_key(monkeypatch)
    capture(monkeypatch)
    world = World().install(monkeypatch)
    _seeded(world)
    monkeypatch.setattr(
        sections.settings, "pg_dsn", f"postgresql://loom:{SECRETS[3]}@pg.example.com/loom"
    )
    files = await pack_files()
    written = b"".join(files.values())
    assert [s for s in SECRETS if s.encode() in written] == []
    # The rows did reach the pack: what was dropped was the secrets, not the rows.
    assert b'"upstream_host":"db.example.com"' in files["governance.jsonl"]
    assert b'"host":"pg.example.com"' in files["residency.jsonl"]
    assert b'"credential_id":"c1"' in files["credentials.jsonl"]
