"""An org admin removes a person in one call (`person.remove`), over real HTTP against a
server that requires auth, on whichever store the run's authority names. Afterwards the
person's sign-in token and the service account they made are refused, so they register no
namespace again; no grant list of the org names them; their own namespace is erased, with
a receipt `erasure.status` reads for each erasure id, and released; what they wrote into a
shared namespace stays and is counted in `memories_written_left`. With `erase_rows` the
rows an agent filed under them as an end user go too, under a second erasure id. A dry run
lists what it would erase and changes nothing, a grant to their handle in other letters goes
too, and a shared namespace they own stays, named in the answer."""

from __future__ import annotations

import secrets
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import jwt as pyjwt
import pytest

from tests.integration import _erasure_counts as erasure_counts
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server

_SECRET = secrets.token_urlsafe(48)
_KID = "default"  # the root secret signs as `default`
_ISS, _AUD = "it-person-remove-issuer", "it-person-remove-audience"
ORG = unique_org("person-remove")


@pytest.fixture(scope="module")
def base() -> Iterator[str]:
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_JWT_SECRET": _SECRET,
        "LOOM_JWT_ISSUER": _ISS,
        "LOOM_JWT_AUDIENCE": _AUD,
        "LOOM_JWT_PUBLIC_KEYS_JSON": "",
        "LOOM_JWT_TRUSTED_ISSUERS": "",
    }
    with loom_server("person-remove", env) as url:
        yield url


def _token(sub: str, namespaces: list[str], **claims: Any) -> str:
    """A token of ORG its principal uses itself, as a sign-in mints one."""
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "org": ORG,
        "namespaces": namespaces,
        "roles": ["writer"],
        "iss": _ISS,
        "aud": _AUD,
        "iat": now,
        "exp": now + 3600,
        "jti": uuid.uuid4().hex,
        **claims,
    }
    return pyjwt.encode(payload, _SECRET, algorithm="HS256", headers={"kid": _KID})


def _boss() -> str:
    return _token("boss", ["*"], roles=["org_admin"])


def _call(base: str, path: str, token: str, **body: Any) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{path}",
        json={"org": ORG, **body},
        headers={"Authorization": f"Bearer {token}"},
        timeout=120.0,
    )


def _ok(base: str, path: str, token: str, **body: Any) -> dict[str, Any]:
    out = _call(base, path, token, **body)
    assert out.status_code == 200, out.text
    answer: dict[str, Any] = out.json()
    return answer


def _team(base: str) -> str:
    """A shared namespace the org admin registered."""
    team = f"team-{uuid.uuid4().hex[:8]}"
    _ok(base, "namespace.register", _boss(), namespace=team, owner_email="boss")
    return team


def _person(base: str, team: str) -> tuple[str, str]:
    """A person with an account namespace of their own, named after them, and a writer
    grant on `team`: their subject and their sign-in token."""
    person = f"kim-{uuid.uuid4().hex[:8]}"
    _ok(base, "grants.create", _boss(), namespace=team, subject=person, role="writer")
    token = _token(person, [person, team])
    _ok(base, "namespace.register", token, namespace=person, owner_email=person)
    return person, token


def _key(namespace: str, key: str) -> dict[str, str]:
    return {"namespace": namespace, "agent": "a", "memory_key": key}


def _receipt(base: str, erasure_id: str) -> dict[str, Any]:
    status = _ok(base, "erasure.status", _boss(), erasure_id=erasure_id)
    assert status["found"] and status["status"] == "completed", status
    assert status["verified_at"], status
    # The receipt withholds its counts from its signed-in reader; a completed erasure's
    # census found nothing in its scope.
    erasure_counts.withheld(status)
    return status


def test_a_removed_person_holds_no_access_and_their_own_namespace_is_erased(base: str) -> None:
    team = _team(base)
    person, token = _person(base, team)
    _ok(base, "memory.set", token, **_key(person, "own/fact/1"), value="mine")
    _ok(base, "memory.set", token, **_key(team, "team/fact/1"), value="shared")
    made = httpx.post(
        f"{base}/v1/me/service_accounts.create",
        json={"name": f"laptop-{uuid.uuid4().hex[:8]}", "namespaces": [team]},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )
    assert made.status_code == 200, made.text
    bot = made.json()["token"]
    assert _call(base, "memory.get", bot, **_key(team, "team/fact/1")).status_code == 200

    out = _ok(base, "person.remove", _boss(), subject=person)

    assert out["subject"] == person and out["org_admin_revoked"] is False
    assert person in out["subjects"]
    assert out["tokens"] == 1
    assert out["grants_revoked"] >= 1
    assert out["erased_namespaces"] == [person] and out["released"] == [person]
    (erasure_id,) = out["erasure_ids"]
    assert out["memories_written_left"] == [{"namespace": team, "memories": 1}]
    assert out["memories_written_left_truncated"] is False
    status = _receipt(base, erasure_id)
    assert status["scope_type"] == "namespace_list" and person in status["scope_value"]

    # The sign-in token and the service account they made are refused: no new namespace.
    again = f"{person}-again"
    refused = _call(base, "namespace.register", token, namespace=again, owner_email=person)
    assert refused.status_code == 401, refused.text
    assert _call(base, "memory.get", bot, **_key(team, "team/fact/1")).status_code == 401
    # No grant list of the org names them.
    for namespace in (team, person):
        rows = _ok(base, "grants.list", _boss(), namespace=namespace)["rows"]
        assert all(r["subject"] != person for r in rows), (namespace, rows)
    # Their own namespace holds nothing; what they wrote into the team's stays.
    assert not _ok(base, "memory.get", _boss(), **_key(person, "own/fact/1"))["found"]
    kept = _ok(base, "memory.get", _boss(), **_key(team, "team/fact/1"))
    assert kept["found"] and kept["value"] == "shared"
    # Done once, a repeat finds no one to remove.
    repeat = _call(base, "person.remove", _boss(), subject=person)
    assert repeat.status_code == 404, repeat.text


def test_erase_rows_also_erases_what_was_filed_under_the_person(base: str) -> None:
    team = _team(base)
    person, _ = _person(base, team)
    filed = {**_key(team, "team/fact/filed"), "user_id": person}
    _ok(base, "memory.set", _boss(), **filed, value="about them")

    out = _ok(base, "person.remove", _boss(), subject=person, erase_rows=True)

    own, rows = out["erasure_ids"]
    assert _receipt(base, own)["scope_type"] == "namespace_list"
    status = _receipt(base, rows)
    assert (status["scope_type"], status["scope_value"]) == ("user_id", person)
    assert not _ok(base, "memory.get", _boss(), **filed)["found"]


def test_a_dry_run_lists_what_it_would_erase_and_changes_nothing(base: str) -> None:
    team = _team(base)
    person, token = _person(base, team)
    _ok(base, "memory.set", token, **_key(person, "own/fact/1"), value="mine")
    shared = f"docs-{uuid.uuid4().hex[:8]}"
    _ok(base, "namespace.register", _boss(), namespace=shared, owner_email=person)

    plan = _ok(base, "person.remove", _boss(), subject=person, dry_run=True)

    assert plan["erased_namespaces"] == [person] and plan["shared_owned"] == [shared]
    assert plan["erasure_ids"] == [] and plan["released"] == []
    assert (plan["sessions"], plan["tokens"], plan["grants_revoked"]) == (0, 0, 0)
    assert _ok(base, "memory.get", token, **_key(person, "own/fact/1"))["found"]
    rows = _ok(base, "grants.list", _boss(), namespace=team)["rows"]
    assert any(r["subject"] == person for r in rows), rows


def test_grants_in_any_letter_case_go_and_a_shared_namespace_stays(base: str) -> None:
    """A grant to the person's handle in other letters admits them, so it is revoked too;
    a shared namespace they own stays, named in the answer, and keeps them findable."""
    team = _team(base)
    person, _ = _person(base, team)
    other = _team(base)
    _ok(base, "grants.create", _boss(), namespace=other, subject=person.upper(), role="viewer")
    shared = f"docs-{uuid.uuid4().hex[:8]}"
    _ok(base, "namespace.register", _boss(), namespace=shared, owner_email=person)

    out = _ok(base, "person.remove", _boss(), subject=person)

    assert out["shared_owned"] == [shared] and out["erased_namespaces"] == [person]
    for namespace in (team, other):
        rows = _ok(base, "grants.list", _boss(), namespace=namespace)["rows"]
        assert all(r["subject"].lower() != person for r in rows), (namespace, rows)
    # The shared namespace still names them as its owner, so a repeat finds them and
    # changes nothing more.
    again = _ok(base, "person.remove", _boss(), subject=person)
    assert again["erased_namespaces"] == [] and again["grants_revoked"] == 0


def test_a_member_cannot_remove_a_person(base: str) -> None:
    team = _team(base)
    person, _ = _person(base, team)
    member = _token(f"lee-{uuid.uuid4().hex[:8]}", [team])
    refused = _call(base, "person.remove", member, subject=person)
    assert refused.status_code == 403, refused.text
    rows = _ok(base, "grants.list", _boss(), namespace=team)["rows"]
    assert any(r["subject"] == person for r in rows), rows
