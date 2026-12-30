"""An org admin gives an operator of the deployment a platform grant on one namespace, over
real HTTP against a server that requires auth, on whichever store the run's authority
names (docs/architecture/security.md, operators and tenant content): the grant is listed
to the org's admins (`org.platform_grants`), each namespace it admits in a call (a
replayed call and the download and upload routes included) leaves a
`namespace.platform_access` audit row in the org naming `platform:<subject>`, the
operator's writes name `platform:<subject>` too, and `grants.revoke` ends it. Only an org
admin gives one, in its shape; invitations and joins never make one; and a token of org
`*` reads nothing in an org by its claim."""

from __future__ import annotations

import base64
import hashlib
import secrets
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server

_SECRET = secrets.token_urlsafe(48)
_KID = "default"  # the root secret signs as `default`
_ISS, _AUD = "it-platform-grants-issuer", "it-platform-grants-audience"
ORG, OTHER = unique_org("platform-grants"), unique_org("platform-grants-other")
OPERATOR = f"ops-{uuid.uuid4().hex[:6]}"
PLATFORM_SUBJECT = f"platform:{OPERATOR}"


@pytest.fixture(scope="module")
def base(control_plane_url: str) -> Iterator[str]:
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_JWT_SECRET": _SECRET,
        "LOOM_JWT_ISSUER": _ISS,
        "LOOM_JWT_AUDIENCE": _AUD,
        "LOOM_JWT_PUBLIC_KEYS_JSON": "",
        "LOOM_JWT_TRUSTED_ISSUERS": "",
    }
    with loom_server("platform-grants", env) as url:
        yield url


def _token(sub: str, org: str, namespaces: list[str], roles: list[str]) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "org": org,
        "namespaces": namespaces,
        "roles": roles,
        "iss": _ISS,
        "aud": _AUD,
        "iat": now,
        # Minted at import, so it outlives the files that run before this one.
        "exp": now + 6 * 3600,
        "jti": uuid.uuid4().hex,
    }
    return pyjwt.encode(payload, _SECRET, algorithm="HS256", headers={"kid": _KID})


BOSS = _token("boss", ORG, ["*"], ["org_admin"])
OPERATOR_TOKEN = _token(OPERATOR, "*", ["*"], ["platform_admin"])


def _call(base: str, path: str, token: str, org: str = ORG, **body: Any) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{path}",
        json={"org": org, **body},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


def _ok(base: str, path: str, token: str, **body: Any) -> dict[str, Any]:
    out = _call(base, path, token, **body)
    assert out.status_code == 200, out.text
    answer: dict[str, Any] = out.json()
    return answer


def _refused(out: httpx.Response, status: int, words: str) -> None:
    assert out.status_code == status, out.text
    assert words in out.json()["detail"]["message"], out.text


def _namespace(base: str, *, restricted: bool = False) -> str:
    """A namespace of ORG: registered by the org admin, or a restricted one its keeper
    registered and restricted, holding its one admin grant."""
    ns = f"pg-{uuid.uuid4().hex[:8]}"
    if not restricted:
        _ok(base, "namespace.register", BOSS, namespace=ns, owner_email="boss")
        return ns
    keeper = _token("keeper", ORG, [ns], ["admin"])
    _ok(base, "namespace.register", keeper, namespace=ns, owner_email="keeper")
    _ok(
        base,
        "namespace.register",
        keeper,
        namespace=ns,
        owner_email="keeper",
        classification="restricted",
    )
    return ns


def _grant(ns: str, **fields: Any) -> dict[str, Any]:
    return {
        "namespace": ns,
        "subject": PLATFORM_SUBJECT,
        "role": "viewer",
        "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
        "reason": "support ticket 42",
        **fields,
    }


def _uses(base: str, ns: str, op: str = "") -> list[dict[str, Any]]:
    """The operator's `namespace.platform_access` rows on `ns`, of `op` alone if named."""
    rows = _ok(
        base,
        "audit.list",
        BOSS,
        namespace=ns,
        event_type="namespace.platform_access",
        limit=100,
    )["rows"]
    mine = [r for r in rows if r["actor"] == PLATFORM_SUBJECT]
    return [r for r in mine if not op or f'"{op}"' in r["subject"]]


def test_an_operator_reads_through_a_platform_grant_audited_until_it_is_revoked(
    base: str,
) -> None:
    ns = _namespace(base)
    key = {"namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    _ok(base, "memory.set", BOSS, **key, value="the deploy window is Thursday")
    _ok(base, "grants.create", BOSS, **_grant(ns))

    listed = _ok(base, "org.platform_grants", BOSS)
    assert listed["truncated"] is False
    (entry,) = [g for g in listed["grants"] if g["namespace"] == ns]
    assert (entry["subject"], entry["role"], entry["granted_by"], entry["reason"]) == (
        PLATFORM_SUBJECT,
        "viewer",
        "boss",
        "support ticket 42",
    )
    assert entry["expires_at"] is not None

    read = _ok(base, "memory.get", OPERATOR_TOKEN, **key)
    assert read["found"] is True and read["value"] == "the deploy window is Thursday"
    wait_until(
        lambda: len(_uses(base, ns)) == 1,
        max_wait=30,
        description="the platform_access row of the operator's read",
    )
    (use,) = _uses(base, ns)
    assert '"memory.get"' in use["subject"] and use["org"] == ORG

    _ok(base, "grants.revoke", BOSS, namespace=ns, subject=PLATFORM_SUBJECT)
    assert [
        g for g in _ok(base, "org.platform_grants", BOSS)["grants"] if g["namespace"] == ns
    ] == []


def test_only_an_org_admin_gives_a_platform_grant_in_its_shape(base: str) -> None:
    ns = _namespace(base)
    keeper = _token("keeper", ORG, [ns], ["admin"])
    _ok(base, "grants.create", BOSS, namespace=ns, subject="keeper", role="admin")
    _refused(_call(base, "grants.create", keeper, **_grant(ns)), 403, "only an org admin")
    _refused(_call(base, "grants.create", BOSS, **_grant(ns, role="admin")), 422, "viewer or")
    far = (datetime.now(UTC) + timedelta(days=31)).isoformat()
    _refused(_call(base, "grants.create", BOSS, **_grant(ns, expires_at=far)), 422, "30 days")
    _refused(_call(base, "grants.create", BOSS, **_grant(ns, reason="")), 422, "a reason")
    restricted = _namespace(base, restricted=True)
    _refused(_call(base, "grants.create", BOSS, **_grant(restricted)), 422, "restricted namespace")
    _refused(
        _call(base, "grants.invite", BOSS, namespace=ns, to=PLATFORM_SUBJECT, role="viewer"),
        422,
        "given only with grants.create",
    )
    assert [
        g for g in _ok(base, "org.platform_grants", BOSS)["grants"] if g["namespace"] == ns
    ] == []


def test_the_operator_joins_nothing_and_reads_no_orgs_grant_list(base: str) -> None:
    ns = _namespace(base)
    _refused(
        _call(base, "namespace.join", OPERATOR_TOKEN, namespace=ns, role="viewer"),
        422,
        "given only with grants.create",
    )
    _refused(_call(base, "org.platform_grants", OPERATOR_TOKEN), 403, "its own org admins")
    other_admin = _token("boss", OTHER, ["*"], ["org_admin"])
    _refused(_call(base, "org.platform_grants", other_admin), 403, "another org")


def test_the_operator_registers_no_namespace_in_the_org(base: str) -> None:
    """Its creator administers a namespace, and a platform admin row is no platform grant:
    the operator's register of a new name is refused before anything is written, so no grant
    names the operator or the member who shares its handle there."""
    ns = f"pg-{uuid.uuid4().hex[:8]}"
    _refused(
        _call(base, "namespace.register", OPERATOR_TOKEN, namespace=ns, owner_email=""),
        403,
        "creates no namespace",
    )
    assert _ok(base, "grants.list", BOSS, namespace=ns)["rows"] == []


def test_a_token_of_every_org_reads_nothing_by_its_claim(base: str) -> None:
    ns = _namespace(base)
    key = {"namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    _ok(base, "memory.set", BOSS, **key, value="x")
    everywhere = _token("fleet", "*", ["*"], ["writer"])
    out = _call(base, "memory.get", everywhere, **key)
    assert out.status_code == 403, out.text
    assert _ok(base, "memory.get", _token("fleet", ORG, ["*"], ["writer"]), **key)["found"]


def test_one_call_leaves_one_row_for_each_namespace_a_grant_admits(base: str) -> None:
    granted, also, ungranted = _namespace(base), _namespace(base), _namespace(base)
    for ns in (granted, also):
        _ok(base, "grants.create", BOSS, **_grant(ns))
    listed = {
        r["namespace"] for r in _ok(base, "namespace.list_accessible", OPERATOR_TOKEN)["rows"]
    }
    assert {granted, also} <= listed and ungranted not in listed
    search = {"namespace": granted, "query": "deploy window", "namespace_scope": "all_mine"}
    _ok(base, "memory.search", OPERATOR_TOKEN, **search)
    for op in ("namespace.list_accessible", "memory.search"):
        wait_until(
            lambda op=op: [len(_uses(base, ns, op)) for ns in (granted, also)] == [1, 1],
            max_wait=30,
            description=f"one platform_access row of {op} on each granted namespace",
        )
    assert _uses(base, ungranted) == []


def test_a_replayed_call_leaves_its_rows_again(base: str) -> None:
    ns = _namespace(base)
    _ok(base, "grants.create", BOSS, **_grant(ns, role="writer"))
    body = {"org": ORG, "namespace": ns, "agent": "a", "memory_key": "t/fact/2", "value": "v"}
    headers = {"Authorization": f"Bearer {OPERATOR_TOKEN}", "Idempotency-Key": uuid.uuid4().hex}
    answers = [httpx.post(f"{base}/v1/memory.set", json=body, headers=headers, timeout=30.0)]
    answers.append(httpx.post(f"{base}/v1/memory.set", json=body, headers=headers, timeout=30.0))
    assert [a.status_code for a in answers] == [200, 200], answers[-1].text
    assert answers[1].headers.get("X-Idempotent-Replay") == "true"
    assert answers[1].json()["memory_id"] == answers[0].json()["memory_id"]
    wait_until(
        lambda: len(_uses(base, ns, "memory.set")) == 2,
        max_wait=30,
        description="a platform_access row of the call and one of its replay",
    )


def test_a_download_and_an_upload_through_a_grant_leave_their_rows(base: str) -> None:
    ns = _namespace(base)
    data = b"the runbook of the deploy window"
    _ok(
        base,
        "knowledge.add",
        BOSS,
        namespace=ns,
        source_uri="f/runbook",
        content=data.decode(),
        original_bytes_b64=base64.b64encode(data).decode(),
        original_filename="runbook.txt",
    )
    _ok(base, "grants.create", BOSS, **_grant(ns))
    auth = {"Authorization": f"Bearer {OPERATOR_TOKEN}"}
    down = httpx.get(
        f"{base}/v1/knowledge.download",
        params={"org": ORG, "namespace": ns, "source_uri": "f/runbook"},
        headers=auth,
        timeout=30.0,
    )
    assert down.status_code == 200 and down.content == data, down.text
    wait_until(
        lambda: len(_uses(base, ns, "knowledge.download")) == 1,
        max_wait=30,
        description="the platform_access row of the download",
    )
    upload = {"org": ORG, "namespace": ns, "filename": "notes.md"}
    upload["sha256"] = hashlib.sha256(data).hexdigest()
    _ok(base, "grants.create", BOSS, **_grant(ns, role="writer"))
    up = httpx.post(
        f"{base}/v1/knowledge.upload", params=upload, content=data, headers=auth, timeout=30.0
    )
    assert up.status_code == 201, up.text
    wait_until(
        lambda: len(_uses(base, ns, "knowledge.upload")) == 1,
        max_wait=30,
        description="the platform_access row of the upload",
    )


def test_an_operators_write_names_it_as_platform_and_a_namesake_member_as_human(
    base: str,
) -> None:
    ns = _namespace(base)
    _ok(base, "grants.create", BOSS, **_grant(ns, role="writer"))
    namesake = _token(OPERATOR, ORG, [ns], ["writer"])
    written = {}
    for who, token in (("operator", OPERATOR_TOKEN), ("member", namesake)):
        key = {"namespace": ns, "agent": "a", "memory_key": f"t/fact/{who}"}
        _ok(base, "memory.set", token, **key, value=f"written by the {who}")
        written[who] = _ok(base, "memory.get", BOSS, **key)["actor"]
    assert written == {"operator": PLATFORM_SUBJECT, "member": f"human:{OPERATOR}"}
