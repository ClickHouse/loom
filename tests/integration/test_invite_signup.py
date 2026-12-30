"""An org admin adds a person by invitation, with no operator: on a server whose sign-up is
off and whose sign-up org is another, the person signs up through the link, holds the
invitation's role, and signs in again later. Where the server sends mail the link comes by
mail; without mail it comes from the inviter's answer. A namespace admin who is no org
admin adds no one: their link is not mailed to an address no account holds, and admits no
sign-up.

Under the ClickHouse authority with no router the org keeps org admin rows, and the
invitation stands on the org admin's row (the host makes it with `loom org admin add`).
Under the Postgres authority with no router there are none, so the org admin first grants
itself admin on the namespace and the invitation stands on that grant, and self-signup's
settings decide its sign-up. Each case starts its own server, with and without mail
(`_smtp_sink`).
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt as pyjwt
import pytest

from server.core import pg
from tests.integration._resources import unique_org
from tests.integration._smtp_sink import SmtpSink, smtp_sink
from tests.integration._spawn import ROOT, loom_server

_SECRET = secrets.token_urlsafe(48)
_KID = "default"  # the root secret signs as `default`
_ISS, _AUD = "it-invite-signup-issuer", "it-invite-signup-audience"
_BASE_URL = "https://loom.example"


class Server:
    def __init__(self, url: str, sink: SmtpSink | None) -> None:
        self.url = url
        self.sink = sink


@pytest.fixture(scope="module", params=["mail", "no mail"])
def server(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Server]:
    env = {
        "LOOM_AUTH_REQUIRED": "true",
        "LOOM_JWT_SECRET": _SECRET,
        "LOOM_JWT_ISSUER": _ISS,
        "LOOM_JWT_AUDIENCE": _AUD,
        "LOOM_JWT_PUBLIC_KEYS_JSON": "",
        "LOOM_JWT_TRUSTED_ISSUERS": "",
        "LOOM_SELF_SIGNUP": "off",
        "LOOM_SELF_SIGNUP_ORG": unique_org("signup-elsewhere"),
        "LOOM_SMTP_URL": "",
    }
    if request.param == "no mail":
        with loom_server("invite-signup", env) as url:
            yield Server(url, None)
        return
    with smtp_sink(tmp_path_factory.mktemp("smtp")) as sink:
        env |= sink.env | {"LOOM_PUBLIC_BASE_URL": _BASE_URL}
        with loom_server("invite-signup-mail", env) as url:
            yield Server(url, sink)


def _token(org: str, sub: str, namespaces: list[str], roles: list[str]) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": sub,
        "org": org,
        "namespaces": namespaces,
        "roles": roles,
        "iss": _ISS,
        "aud": _AUD,
        "iat": now,
        "exp": now + 600,
        "jti": uuid.uuid4().hex,
    }
    return pyjwt.encode(payload, _SECRET, algorithm="HS256", headers={"kid": _KID})


def _call(base: str, op: str, token: str, **body: Any) -> httpx.Response:
    return httpx.post(
        f"{base}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30.0
    )


def _host(*argv: str) -> subprocess.CompletedProcess[str]:
    """A `loom` command as the installer runs it on the host, with no router under the
    ClickHouse authority."""
    env = {**os.environ, "LOOM_CELL": "", "LOOM_STORAGE_AUTHORITY": "clickhouse"}
    return subprocess.run(
        [sys.executable, "-m", "server.cli", *argv],
        env=env,
        capture_output=True,
        text=True,
        cwd=ROOT,
        timeout=120,
    )


def _org_with_a_namespace(base: str) -> tuple[str, str, str]:
    """A fresh org, a namespace its member ann administers, and the org admin's token: an
    org admin with no grant on that namespace."""
    org, ns = unique_org("invite-signup"), f"team-{uuid.uuid4().hex[:8]}"
    ann = _token(org, "ann", [ns], ["admin"])
    r = _call(base, "namespace.register", ann, org=org, namespace=ns, owner_email="ann")
    assert r.status_code == 200, r.text
    return org, ns, _token(org, "boss", ["*"], ["org_admin"])


def _invite(server: Server, maker: str, org: str, ns: str, email: str, *, by_mail: bool) -> str:
    """`maker` invites `email` as a writer; the link's secret, as it reaches the person: by
    mail where the server sends it and the link goes `by_mail`, or from the answer to pass
    on."""
    r = _call(server.url, "grants.invite", maker, org=org, namespace=ns, to=email, role="writer")
    assert r.status_code == 200, r.text
    made = r.json()
    assert made["outcome"] == "invited"
    if server.sink is None:
        assert (made["emailed"], made["url"]) == (False, "")
        return parse_qs(urlsplit(made["link_path"]).fragment)["invite"][0]
    if not by_mail:
        assert made["emailed"] is False
        assert [m for m in server.sink.messages if m["To"] == email] == []
        return parse_qs(urlsplit(made["link_path"]).fragment)["invite"][0]
    assert made["emailed"] is True
    [mailed] = [m for m in server.sink.messages if m["To"] == email]
    body = mailed.get_body(preferencelist=("plain",))
    assert body is not None
    # The person has no account yet: the mail says to sign up.
    assert "Open this link and sign up, or sign in and accept" in body.get_content()
    [link] = [w for w in body.get_content().split() if w.startswith(f"{_BASE_URL}/spaces#")]
    return parse_qs(urlsplit(link).fragment)["invite"][0]


def _signs_up_and_back_in_as(
    server: Server, boss: str, org: str, ns: str, secret: str, email: str
) -> None:
    """The person signs up through the link, holds its role, and signs in again later with
    the invited email; the spent link admits no second sign-up."""
    base = server.url
    handle, password = f"jo-{uuid.uuid4().hex[:8]}", secrets.token_urlsafe(16)
    signup = {
        "namespace": handle,
        "password": password,
        "org": org,
        "invite": secret,
        "invite_namespace": ns,
    }
    r = httpx.post(f"{base}/v1/auth/self-signup", json=signup, timeout=30.0)
    assert r.status_code == 200, r.text
    assert (r.json()["org"], r.json()["subject"], r.json()["invite_accepted"]) == (
        org,
        handle,
        True,
    )
    token = r.json()["token"]
    write = {"org": org, "namespace": ns, "agent": "a", "memory_key": "t/fact/1", "value": "x"}
    assert _call(base, "memory.set", token, **write).status_code == 200
    listed = _call(base, "grants.list", boss, org=org, namespace=ns)
    assert listed.status_code == 200, listed.text
    mine = [g for g in listed.json()["rows"] if g["subject"] == handle]
    assert [(g["role"], g["granted_by"]) for g in mine] == [("writer", "boss")]

    login = {"identifier": email, "password": password, "org": org}
    r = httpx.post(f"{base}/v1/auth/login", json=login, timeout=30.0)
    assert r.status_code == 200, r.text
    read = {"org": org, "namespace": ns, "agent": "a", "memory_key": "t/fact/1"}
    got = _call(base, "memory.get", r.json()["token"], **read)
    assert got.status_code == 200, got.text
    assert (got.json()["found"], got.json()["value"]) == (True, "x")

    again = httpx.post(
        f"{base}/v1/auth/self-signup", json=signup | {"namespace": f"{handle}-2"}, timeout=30.0
    )
    assert again.status_code == 404, again.text
    made_up = signup | {"namespace": f"{handle}-4", "invite": secrets.token_urlsafe(32)}
    r = httpx.post(f"{base}/v1/auth/self-signup", json=made_up, timeout=30.0)
    assert (r.status_code, r.json()["detail"]["code"]) == (404, "RESOURCE_NOT_FOUND"), r.text
    # Without a link, sign-up is off on this server, and needs an email anyway.
    plain = {"namespace": f"{handle}-3", "email": f"{handle}@example.com", "password": password}
    off = httpx.post(f"{base}/v1/auth/self-signup", json=plain, timeout=30.0)
    assert (off.status_code, off.json()["detail"]["code"]) == (404, "SELF_SIGNUP_DISABLED")
    no_email = httpx.post(f"{base}/v1/auth/self-signup", json=plain | {"email": ""}, timeout=30.0)
    assert no_email.status_code == 422, no_email.text


@pytest.mark.skipif(pg.enabled(), reason="the Postgres authority keeps no org admin rows")
@pytest.mark.usefixtures("ch_target_required")  # the host command reads LOOM_CH_* itself
def test_an_org_admins_invitation_stands_on_their_org_admin_row(server: Server) -> None:
    org, ns, boss = _org_with_a_namespace(server.url)
    # The org admin's own account, which the host makes an org admin.
    r = _call(server.url, "namespace.register", boss, org=org, namespace="boss", owner_email="boss")
    assert r.status_code == 200, r.text
    added = _host("org", "admin", "add", "--org", org, "--subject", "boss")
    assert added.returncode == 0, added.stderr
    email = f"jo-{uuid.uuid4().hex[:8]}@example.com"
    secret = _invite(server, boss, org, ns, email, by_mail=True)
    _signs_up_and_back_in_as(server, boss, org, ns, secret, email)


@pytest.mark.skipif(pg.enabled(), reason="the Postgres authority keeps no org admin rows")
def test_a_namespace_admins_link_adds_no_account_to_the_org(server: Server) -> None:
    """ann administers the namespace through her grant and holds no org admin row."""
    org, ns, _ = _org_with_a_namespace(server.url)
    ann = _token(org, "ann", [ns], ["admin"])
    email = f"jo-{uuid.uuid4().hex[:8]}@example.com"
    secret = _invite(server, ann, org, ns, email, by_mail=False)
    _refused_sign_up(server, org, ns, secret)


def _refused_sign_up(server: Server, org: str, ns: str, secret: str) -> None:
    """With sign-up off the link signs no one up, and stays open for an account to accept."""
    signup = {
        "namespace": f"jo-{uuid.uuid4().hex[:8]}",
        "password": secrets.token_urlsafe(16),
        "org": org,
        "invite": secret,
        "invite_namespace": ns,
    }
    r = httpx.post(f"{server.url}/v1/auth/self-signup", json=signup, timeout=30.0)
    assert (r.status_code, r.json()["detail"]["code"]) == (404, "SELF_SIGNUP_DISABLED"), r.text
    ann = _token(org, "ann", [ns], ["admin"])
    listed = _call(server.url, "grants.list_invites", ann, org=org, namespace=ns)
    assert listed.status_code == 200, listed.text
    assert [row["stopped"] for row in listed.json()["rows"]] == [False]


@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority with no router")
def test_an_org_admin_with_no_row_invites_on_an_admin_grant_it_gives_itself(
    server: Server,
) -> None:
    """Its link stands on that grant. With no org admin row behind it, it signs a person
    up only where self-signup is open in its org, which it is not here, so it stays open for
    an account to accept."""
    org, ns, boss = _org_with_a_namespace(server.url)
    email = f"jo-{uuid.uuid4().hex[:8]}@example.com"
    to = {"org": org, "namespace": ns, "to": email, "role": "writer"}
    refused = _call(server.url, "grants.invite", boss, **to)
    assert refused.status_code == 422, refused.text
    assert "grants themselves admin there first" in refused.json()["detail"]["message"]
    granted = _call(
        server.url, "grants.create", boss, org=org, namespace=ns, subject="boss", role="admin"
    )
    assert granted.status_code == 200, granted.text
    secret = _invite(server, boss, org, ns, email, by_mail=False)
    _refused_sign_up(server, org, ns, secret)
