"""`grants.resolve` on the stores a server uses, through the real routes in this process.
Each spelling sent is answered with the live grant on the namespace it folds onto, as
`grants.list` lists it: an email or a handle folds by the account whose handle or verified
email it is, an unverified email ties nothing, a revoked grant covers no one, a grant made
to a verified alias's address is found by that address under the person's handle, and a
row stored under an address before its person proved it lists as theirs and answers for
them as the gate reads it: it admits them, unless the address holds a letter beyond ASCII,
which the gate's grant map does not hold. A bot
registered grants-only that holds admin on the namespace calls it after granting an email,
and finds the grant under the subject it was stored as, given by its own `sa:` subject. An
answer writes one audit row of a count and keyed hashes that names no spelling. A caller below
admin gets the refusal `grants.create` gets, and an admin of another org is answered as for
an org nobody uses. The file runs under each memory authority."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth import alias_rows
from server.auth.jwt import mint_token
from server.core import grant_cache
from server.core.ch import get_client, set_query_tag
from tests.integration import _in_process
from tests.integration._eventually import eventually
from tests.integration._resources import grant_rows, register_rows, unique_org

pytestmark = pytest.mark.asyncio

OP = "grants.resolve"


@pytest_asyncio.fixture
async def served(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    """The real operations, gates and handlers on a server that requires a token."""
    set_query_tag("test.grants_resolve")
    async with _in_process.served(monkeypatch) as client:
        yield client


async def _post(client: httpx.AsyncClient, bearer: str, op: str, body: dict[str, Any]) -> Any:
    return await client.post(
        f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {bearer}"}, timeout=60.0
    )


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None, microsecond=0)


async def _account(org: str, handle: str, email: str, *, password_hash: str = "") -> None:
    """An account that signs in by single sign-on, whose email the identity provider
    verified; with a `password_hash`, a password account no link vouches for, whose email
    is one its owner typed."""
    now = _now()
    await register_rows(
        get_client(),
        [
            {
                "org": org,
                "namespace": f"home-{handle}",
                "owner_email": handle,
                "contact_email": email,
                "password_hash": password_hash,
                "description": "",
                "tags": [],
                "active": True,
                "visibility": "private",
                "created_at": now,
                "updated_at": now,
            }
        ],
    )


def _grant(
    org: str,
    namespace: str,
    subject: str,
    role: str,
    at: datetime,
    *,
    by: str = "ops",
    revoked: bool = False,
    status: str = "active",
) -> dict[str, Any]:
    """A grant row on `namespace` to `subject`, as stored."""
    return {
        "org": org,
        "namespace": namespace,
        "subject": subject,
        "role": role,
        "granted_at": at,
        "granted_by": by,
        "revoked_at": at if revoked else None,
        "version": 1,
        "status": status,
    }


async def _proved(org: str, person: str, address: str) -> None:
    """`address` entered as `person`'s alias and proved, as the proof's callback proves it."""
    row, _ = await alias_rows.claim(org, person, address, entered_by="ops")
    proved = await alias_rows.prove(org, person, row.alias_id, address)
    assert proved is not None and proved.state == alias_rows.VERIFIED


def _admin(org: str, namespace: str, subject: str = "ops") -> str:
    return mint_token(
        subject=subject,
        org=org,
        namespaces=[namespace],
        roles=["admin"],
        ttl_seconds=600,
    )


def _granter(org: str, namespace: str, subject: str) -> str:
    """A bot registered grants-only, holding admin on `namespace` and nothing else."""
    return mint_token(
        subject=subject,
        org=org,
        namespaces=[namespace],
        roles=[],
        ns_roles={namespace: "admin"},
        ttl_seconds=600,
        is_service_account=True,
        bot_flags={"grants_only": True},
    )


def _rows(r: httpx.Response) -> list[dict[str, Any]]:
    assert r.status_code == 200, r.text[:400]
    return list(r.json()["rows"])


_FIELDS = ("subject", "role", "status", "granted_at", "granted_by")


async def _audited(org: str, namespace: str) -> list[dict[str, Any]]:
    """The grants.resolve audit rows filed under `namespace`, once one has landed."""

    async def landed() -> list[dict[str, Any]]:
        return list(
            await get_client().query_all(
                "SELECT actor, subject FROM loom.audit_log WHERE org = {org:String}"
                " AND namespace = {ns:String} AND event_type = {op:String}",
                params={"org": org, "ns": namespace, "op": OP},
            )
        )

    return await eventually(landed, description="the grants.resolve audit row")


async def test_each_spelling_answers_the_live_grant_it_folds_onto(
    served: httpx.AsyncClient,
) -> None:
    org, ns = unique_org("grants-resolve"), f"team-{uuid.uuid4().hex[:6]}"
    d = f"{uuid.uuid4().hex[:8]}.example.com"
    await _account(org, "ada", f"ada@{d}")
    await _account(org, "bo", f"bo@{d}")
    await _account(org, "cy", f"cy@{d}")
    await _account(org, "una", f"una@{d}", password_hash="x")
    t0, bot = _now() - timedelta(minutes=10), f"sa:sync-{uuid.uuid4().hex[:6]}"
    await grant_rows(
        get_client(),
        [
            _grant(org, ns, "ada", "admin", t0),
            _grant(org, ns, f"bo@{d}", "writer", t0 + timedelta(seconds=1), by=bot),
            _grant(org, ns, "cy", "viewer", t0 + timedelta(seconds=2), revoked=True),
            _grant(org, ns, f"una@{d}", "viewer", t0 + timedelta(seconds=3)),
            _grant(org, ns, f"dee@{d}", "writer", t0 + timedelta(seconds=4), status="pending"),
        ],
    )
    admin, at = _admin(org, ns), {"org": org, "namespace": ns}
    asked = [
        f"ADA@{d}",  # a handle's row, asked by email in another case
        "bo",  # an email's row, asked by handle
        "una",  # an unverified email ties nothing
        f"una@{d}",
        f"cy@{d}",  # revoked
        f"dee@{d}",  # a request not yet approved
        f"nobody@{d}",
        "ada",
        "bo",
    ]

    rows = _rows(await _post(served, admin, OP, {**at, "subjects": asked}))
    listed = {g["subject"]: g for g in _rows(await _post(served, admin, "grants.list", at))}

    assert [(r["asked"], r["subject"]) for r in rows] == [
        (f"ADA@{d}", "ada"),
        ("bo", f"bo@{d}"),
        ("una", None),
        (f"una@{d}", f"una@{d}"),
        (f"cy@{d}", None),
        (f"dee@{d}", f"dee@{d}"),
        (f"nobody@{d}", None),
        ("ada", "ada"),
        ("bo", f"bo@{d}"),
    ]
    for r in rows:
        if r["subject"] is None:
            assert {r[f] for f in _FIELDS} == {None}, r
        else:
            assert {f: r[f] for f in _FIELDS} == {f: listed[r["subject"]][f] for f in _FIELDS}
    by_subject = {r["subject"]: r for r in rows}
    assert (by_subject["ada"]["role"], by_subject[f"bo@{d}"]["granted_by"]) == ("admin", bot)
    assert (by_subject[f"dee@{d}"]["status"], by_subject[f"dee@{d}"]["role"]) == (
        "pending",
        "writer",
    )
    # The count and one keyed hash per distinct spelling in lower case: no address, no
    # handle, nothing of the answer.
    (row,) = await _audited(org, ns)
    subject = json.loads(row["subject"])
    assert set(subject) == {"org", "namespace", "asked", "spelling_hmac"}
    assert (row["actor"], subject["asked"]) == ("ops", len(asked))
    assert len(subject["spelling_hmac"]) == len({a.lower() for a in asked})
    assert all(re.fullmatch("[0-9a-f]{64}", h) for h in subject["spelling_hmac"])
    assert "@" not in row["subject"]


async def test_a_grant_made_to_an_alias_address_is_found_by_that_address(
    served: httpx.AsyncClient,
) -> None:
    """grants.create writes a grant to a verified alias's address under the person's login
    handle: the address, in any case, is answered with that row, as the person's other
    spellings are, so a reconciler holding the address does not grant it again."""
    org, ns = unique_org("grants-resolve-alias"), f"team-{uuid.uuid4().hex[:6]}"
    d = f"{uuid.uuid4().hex[:8]}.example.com"
    await _account(org, "lee", f"lee@{d}")
    alias = f"lee@old-{d}"
    await _proved(org, "lee", alias)
    admin, at = _admin(org, ns), {"org": org, "namespace": ns}

    created = await _post(
        served, admin, "grants.create", {**at, "subject": alias, "role": "writer"}
    )
    assert created.status_code == 200, created.text[:400]
    (listed,) = _rows(await _post(served, admin, "grants.list", at))
    assert listed["subject"] == "lee"

    asked = [alias, alias.upper(), f"lee@{d}", "lee"]
    rows = _rows(await _post(served, admin, OP, {**at, "subjects": asked}))
    assert [(r["asked"], r["subject"], r["role"]) for r in rows] == [
        (a, "lee", "writer") for a in asked
    ]
    for r in rows:
        assert {f: r[f] for f in _FIELDS} == {f: listed[f] for f in _FIELDS}


async def test_a_row_under_an_address_proved_later_lists_and_resolves_as_its_person(
    served: httpx.AsyncClient,
) -> None:
    """A row stored under an address is a person of its own until the address is proved as
    an alias of an account, and the account's person from then on, in grants.list and in
    grants.resolve alike, as grants.revoke of the person reaches it; the person's row the
    gate reads answers for them."""
    org, ns = unique_org("grants-resolve-proved"), f"team-{uuid.uuid4().hex[:6]}"
    d = f"{uuid.uuid4().hex[:8]}.example.com"
    await _account(org, "lee", f"lee@{d}")
    old, t0 = f"lee@old-{d}", _now() - timedelta(minutes=5)
    await grant_rows(
        get_client(),
        [
            _grant(org, ns, old, "viewer", t0),
            _grant(org, ns, "lee", "writer", t0 + timedelta(seconds=1)),
        ],
    )
    admin, at = _admin(org, ns), {"org": org, "namespace": ns}
    body = {**at, "subjects": [old, "lee"]}

    before = _rows(await _post(served, admin, "grants.list", at))
    assert sorted(r["subject"] for r in before) == sorted([old, "lee"])
    assert [r["subject"] for r in _rows(await _post(served, admin, OP, body))] == [old, "lee"]

    await _proved(org, "lee", old)
    (listed,) = _rows(await _post(served, admin, "grants.list", at))
    assert (listed["subject"], listed["role"], listed["also"]) == ("lee", "writer", [old])
    rows = _rows(await _post(served, admin, OP, body))
    assert [(r["asked"], r["subject"], r["role"]) for r in rows] == [
        (old, "lee", "writer"),
        ("lee", "lee", "writer"),
    ]


async def test_a_row_under_an_alias_address_answers_as_the_gate_reads_it(
    served: httpx.AsyncClient,
) -> None:
    """A row stored under an address before its person proved it as an alias admits them,
    as the gate's grant map holds the alias: alone it covers every spelling of the person,
    and beside a row under the handle it sets the person's highest role. At an address
    beyond ASCII, which the map does not hold, it admits nobody: alone it covers no
    spelling, and beside a row the gate reads it sets no role, in grants.resolve as at the
    gate."""
    org, ns = unique_org("grants-resolve-alias-row"), f"team-{uuid.uuid4().hex[:6]}"
    d = f"{uuid.uuid4().hex[:8]}.example.com"
    for person in ("kim", "pia", "noa", "uma"):
        await _account(org, person, f"{person}@{d}")
    kim_old, pia_old = f"kim@old-{d}", f"pia@old-{d}"
    noa_old, uma_old = f"noä@old-{d}", f"umä@old-{d}"
    t0 = _now() - timedelta(minutes=5)
    await grant_rows(
        get_client(),
        [
            _grant(org, ns, kim_old, "viewer", t0),
            _grant(org, ns, "pia", "viewer", t0 + timedelta(seconds=1)),
            _grant(org, ns, pia_old, "admin", t0 + timedelta(seconds=2)),
            _grant(org, ns, "noa", "viewer", t0 + timedelta(seconds=3)),
            _grant(org, ns, noa_old, "admin", t0 + timedelta(seconds=4)),
            _grant(org, ns, uma_old, "viewer", t0 + timedelta(seconds=5)),
        ],
    )
    for person, address in (("kim", kim_old), ("pia", pia_old), ("noa", noa_old), ("uma", uma_old)):
        await _proved(org, person, address)
    admin, at = _admin(org, ns), {"org": org, "namespace": ns}
    asked = {
        "kim": [kim_old, "kim", f"kim@{d}"],
        "pia": [pia_old, "pia", f"pia@{d}"],
        "noa": [noa_old, "noa", f"noa@{d}"],
        "uma": [uma_old, "uma", f"uma@{d}"],
    }
    answers = {
        "kim": (kim_old, "viewer"),
        "pia": (pia_old, "admin"),
        "noa": ("noa", "viewer"),
        "uma": (None, None),
    }

    sent = [a for spellings in asked.values() for a in spellings]
    rows = _rows(await _post(served, admin, OP, {**at, "subjects": sent}))
    listed = {g["subject"]: g for g in _rows(await _post(served, admin, "grants.list", at))}

    assert [(r["asked"], r["subject"], r["role"]) for r in rows] == [
        (a, *answers[person]) for person, spellings in asked.items() for a in spellings
    ]
    assert (listed[kim_old]["role"], listed[kim_old]["also"]) == ("viewer", [])
    assert (listed[pia_old]["role"], listed[pia_old]["also"]) == ("admin", ["pia"])
    assert (listed["noa"]["role"], listed["noa"]["also"]) == ("viewer", [noa_old])
    assert (listed[uma_old]["role"], listed[uma_old]["also"]) == ("viewer", [])
    ranks = {p: (await grant_cache._read(org, p)).rank(ns) or 0 for p in asked}
    assert ranks == {"kim": 1, "pia": 3, "noa": 1, "uma": 0}


async def test_a_grants_only_bot_finds_the_grant_it_gave_an_email(
    served: httpx.AsyncClient,
) -> None:
    """A reconciler's bot grants a person by email, then asks for that email: the answer is
    the grant under the subject it was stored as, given by the bot."""
    org, ns = unique_org("grants-resolve-bot"), f"team-{uuid.uuid4().hex[:6]}"
    d = f"{uuid.uuid4().hex[:8]}.example.com"
    await _account(org, "ada", f"ada@{d}")
    bot = f"sa:sync-{uuid.uuid4().hex[:6]}"
    granter, at = _granter(org, ns, bot), {"org": org, "namespace": ns}

    before = _rows(await _post(served, granter, OP, {**at, "subjects": [f"ada@{d}"]}))
    assert before == [{"asked": f"ada@{d}", **dict.fromkeys(_FIELDS)}]
    created = await _post(
        served, granter, "grants.create", {**at, "subject": f"ada@{d}", "role": "viewer"}
    )
    assert created.status_code == 200, created.text[:400]

    asked = [f"ada@{d}", "ada", f"Ada@{d}"]
    rows = _rows(await _post(served, granter, OP, {**at, "subjects": asked}))
    (listed,) = _rows(await _post(served, granter, "grants.list", at))
    assert [r["asked"] for r in rows] == asked
    for r in rows:
        assert {f: r[f] for f in _FIELDS} == {f: listed[f] for f in _FIELDS}
        assert (r["role"], r["status"], r["granted_by"]) == ("viewer", "active", bot)


async def test_a_caller_below_admin_gets_the_refusal_grants_create_gets(
    served: httpx.AsyncClient,
) -> None:
    org, ns = unique_org("grants-resolve-role"), f"team-{uuid.uuid4().hex[:6]}"
    d = f"{uuid.uuid4().hex[:8]}.example.com"
    await _account(org, "ada", f"ada@{d}")
    await grant_rows(get_client(), [_grant(org, ns, "ada", "viewer", _now())])
    at = {"org": org, "namespace": ns}
    for role in ("viewer", "writer"):
        token = mint_token(
            subject=f"{role}-caller",
            org=org,
            namespaces=[ns],
            roles=[role],
            ttl_seconds=600,
        )
        resolved = await _post(served, token, OP, {**at, "subjects": [f"ada@{d}"]})
        created = await _post(
            served, token, "grants.create", {**at, "subject": f"ada@{d}", "role": "viewer"}
        )
        assert resolved.status_code == created.status_code == 403, resolved.text[:400]
        assert resolved.json()["detail"]["code"] == created.json()["detail"]["code"]
        assert resolved.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
        assert '"ada"' not in resolved.text and f"ada@{d}" not in resolved.text


async def test_grants_resolve_out_of_reach_answers_as_missing(served: httpx.AsyncClient) -> None:
    """Another org's admin asking about this org's namespace is answered as for an org
    nobody uses, and the answer names no spelling it sent."""
    org, ns = unique_org("grants-resolve-leak"), f"team-{uuid.uuid4().hex[:6]}"
    d = f"{uuid.uuid4().hex[:8]}.example.com"
    await _account(org, "ada", f"ada@{d}")
    await grant_rows(get_client(), [_grant(org, ns, "ada", "admin", _now())])
    other, nobody = unique_org("grants-resolve-other"), unique_org("grants-resolve-nobody")
    theirs_admin = mint_token(
        subject="ops",
        org=other,
        namespaces=["*"],
        roles=["org_admin"],
        ttl_seconds=600,
    )
    body = {"namespace": ns, "subjects": [f"ada@{d}", "ada"]}

    theirs = await _post(served, theirs_admin, OP, {"org": org, **body})
    absent = await _post(served, theirs_admin, OP, {"org": nobody, **body})

    assert theirs.status_code == absent.status_code and theirs.status_code >= 400
    assert theirs.text.replace(org, "<org>") == absent.text.replace(nobody, "<org>")
    assert f"ada@{d}" not in theirs.text and '"subject"' not in theirs.text
