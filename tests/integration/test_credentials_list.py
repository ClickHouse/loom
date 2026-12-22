"""`credentials.list` on the test's own ClickHouse, through the real HTTP transport in this
process on a server that requires a token: the org admin's list of the org's stored
credentials, which holds no value; the cut each caller gets, an org admin's without a
restricted namespace hidden from it, a namespace admin's to the namespaces it administers;
the refusals for another org, the deployment and a role below admin; a page walk; and the
age a value's token dates, with `credential_max_age_days` marking it overdue."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from cryptography.fernet import Fernet

from server.identity.domain.credentials import Cursor, encode_cursor
from tests.integration._catalog import served as served  # the fixture
from tests.integration._resources import unique_org

PLAIN = "plain-credential-canary"
PURPOSE = "knowledge_sources.credential"


async def _post(client: Any, bearer: str, body: dict[str, Any]) -> Any:
    return await client.post(
        "/v1/credentials.list",
        json=body,
        headers={"Authorization": f"Bearer {bearer}"},
        timeout=60.0,
    )


async def _listed(client: Any, bearer: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    r = await _post(client, bearer, body or {})
    assert r.status_code == 200, r.text[:500]
    return dict(r.json())


def _without_time(answer: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in answer.items() if k != "as_of"}


def _org_admin(mint: Any, org: str) -> str:
    return mint(
        org=org,
        namespaces=["*"],
        roles=["org_admin"],
        subject=f"owner-{org}@example.com",
        is_service_account=False,
    )


def _ns_token(mint: Any, org: str, ns: str, role: str) -> str:
    return mint(org=org, namespaces=[ns], roles=[role], subject=f"{role}-{ns}@example.com")


async def _source(org: str, ns: str, name: str, *, sealed: str | None = None) -> str:
    """A shared source of `ns` holding a stored credential; the stored text."""
    from server.core import secrets_at_rest
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    enc = sealed if sealed is not None else secrets_at_rest.seal(PURPOSE, PLAIN)
    await sources.insert_source(
        KnowledgeSource(
            org=org,
            namespace=ns,
            name=name,
            kind="slack",
            source_id=str(uuid.uuid4()),
            items=[{"type": "channel", "id": "C1"}],
            credential_enc=enc,
            created_by="ana@example.com",
            created_at=datetime.now(UTC).replace(microsecond=0),
            active=True,
        )
    )
    return enc


def _sealed_days_ago(days: int) -> str:
    """A token made `days` back under a key no root opens: its head dates it all the same."""
    at = int((datetime.now(UTC) - timedelta(days=days, hours=1)).timestamp())
    return Fernet(Fernet.generate_key()).encrypt_at_time(PLAIN.encode(), at).decode()


def _restrict(ch: Any, org: str, ns: str) -> None:
    """The directory row classifying `ns` restricted, written before any request names
    the org so the first snapshot of it already holds the restriction."""
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    ch.insert(
        "loom.namespaces",
        [
            [
                org,
                ns,
                "ops@example.com",
                "restricted",
                [],
                True,
                "",
                "private",
                "restricted",
                now,
                now,
            ]
        ],
        column_names=[
            "org",
            "namespace",
            "owner_email",
            "description",
            "tags",
            "active",
            "kind",
            "visibility",
            "classification",
            "created_at",
            "updated_at",
        ],
    )


def _sources_of(answer: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted(
        (c["namespace"], c["holder"]["name"])
        for c in answer["credentials"]
        if c["kind"] == "source" and c["holder"]
    )


async def test_an_org_admin_lists_a_stored_credential_and_never_its_value(
    served: Any, mint_test_token: Any
) -> None:
    from server.core.sealed_columns import USES_NOTE

    org, ns = unique_org("cred-list"), "support"
    enc = await _source(org, ns, "chat")

    answer = await _listed(served, _org_admin(mint_test_token, org))

    [row] = answer["credentials"]
    assert (row["kind"], row["org"], row["owner_scope"], row["namespace"]) == (
        "source",
        org,
        "namespace",
        ns,
    )
    assert row["holder"] == {"kind": "source", "namespace": ns, "name": "chat"}
    assert row["held_by"] == "loom" and row["root"] == "jwt" and row["proof"] == ""
    assert row["age_days"] == 0 and row["sealed_at"] and not row["overdue"]
    assert [(u["kind"], u["namespace"], u["name"]) for u in row["uses"]] == [("source", ns, "chat")]
    assert row["scope"] == ["slack"] and row["uses_total"] == 1
    assert answer["uses_note"] == USES_NOTE and answer["max_age_days"] == 0
    assert answer["next_cursor"] is None
    # Neither the value nor the head of its stored text.
    r = await _post(served, _org_admin(mint_test_token, org), {})
    assert PLAIN not in r.text and enc[:12] not in r.text


async def test_credentials_list_out_of_reach_answers_as_missing(
    served: Any, mint_test_token: Any
) -> None:
    """The admin of namespace N lists the org's credentials before and after namespace R
    stores one. Fails when the two answers differ, or name R or its source; R's admin
    lists R's alone, and a token of another org is refused."""
    org, tag = unique_org("cred-leak"), uuid.uuid4().hex[:6]
    ns_n, ns_r = f"cred-n-{tag}", f"cred-r-{tag}"
    await _source(org, ns_n, "notes")
    admin_n = _ns_token(mint_test_token, org, ns_n, "admin")
    before = await _listed(served, admin_n)

    await _source(org, ns_r, "plans")
    theirs = await _post(served, admin_n, {})

    assert theirs.status_code == 200, theirs.text[:300]
    assert _without_time(theirs.json()) == _without_time(before)
    assert ns_r not in theirs.text and "plans" not in theirs.text
    assert _sources_of(before) == [(ns_n, "notes")]
    assert _sources_of(await _listed(served, _ns_token(mint_test_token, org, ns_r, "admin"))) == [
        (ns_r, "plans")
    ]
    foreign = _org_admin(mint_test_token, unique_org("cred-foreign"))
    refused = await _post(served, foreign, {"org": org})
    assert refused.status_code == 403, refused.text[:300]
    assert ns_r not in refused.text and ns_n not in refused.text


async def test_an_org_admin_gets_no_row_of_a_restricted_namespace_hidden_from_it(
    served: Any, mint_test_token: Any, ch_client: Any
) -> None:
    org, tag = unique_org("cred-restricted"), uuid.uuid4().hex[:6]
    ns_n, ns_r = f"cred-n-{tag}", f"cred-r-{tag}"
    _restrict(ch_client, org, ns_r)
    await _source(org, ns_n, "notes")
    await _source(org, ns_r, "plans")

    r = await _post(served, _org_admin(mint_test_token, org), {})

    assert r.status_code == 200, r.text[:300]
    assert _sources_of(r.json()) == [(ns_n, "notes")]
    assert ns_r not in r.text and "plans" not in r.text


async def test_another_org_the_deployment_and_a_role_below_admin_are_refused(
    served: Any, mint_test_token: Any
) -> None:
    org, other, ns = unique_org("cred-a"), unique_org("cred-b"), "support"
    await _source(org, ns, "chat")
    admin_b = _org_admin(mint_test_token, other)

    assert (await _listed(served, admin_b))["credentials"] == []
    for bearer, body in (
        (admin_b, {"org": org}),
        (_org_admin(mint_test_token, org), {"scope": "deployment"}),
        (_ns_token(mint_test_token, org, ns, "writer"), {}),
        (_ns_token(mint_test_token, org, ns, "viewer"), {}),
    ):
        r = await _post(served, bearer, body)
        assert r.status_code == 403, (body, r.text[:300])
        assert "chat" not in r.text
    # A cursor names the list it pages, and pages no other.
    stray = encode_cursor(Cursor(0, ("x",), "org", other))
    r = await _post(served, _org_admin(mint_test_token, org), {"cursor": stray})
    assert r.status_code == 422, r.text[:300]


async def test_a_platform_admin_lists_another_org_and_the_deployment(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("cred-platform"), "support"
    await _source(org, ns, "chat")
    platform = mint_test_token(org=org, namespaces=["*"], roles=["platform_admin"])

    mine = await _listed(served, platform, {"org": org})
    assert _sources_of(mine) == [(ns, "chat")]

    # The deployment list walks every org's rows; this org's is among them.
    seen: list[dict[str, Any]] = []
    cursor = None
    while True:
        page = await _listed(
            served, platform, {"scope": "deployment", "limit": 500, "cursor": cursor}
        )
        seen += page["credentials"]
        cursor = page["next_cursor"]
        if cursor is None or any(c["org"] == org for c in seen):
            break
    assert [(c["org"], c["namespace"]) for c in seen if c["org"] == org] == [(org, ns)]


async def test_a_page_walk_visits_the_rows_one_listing_returns(
    served: Any, mint_test_token: Any
) -> None:
    org = unique_org("cred-pages")
    for ns, name in (("a", "one"), ("a", "two"), ("b", "three")):
        await _source(org, ns, name)
    admin = _org_admin(mint_test_token, org)
    whole = [c["credential_id"] for c in (await _listed(served, admin))["credentials"]]

    walked: list[str] = []
    cursor = None
    while True:
        page = await _listed(served, admin, {"limit": 1, "cursor": cursor})
        assert len(page["credentials"]) <= 1
        walked += [c["credential_id"] for c in page["credentials"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert walked == whole and len(whole) == 3


async def test_a_value_past_the_age_limit_is_overdue_by_its_tokens_time(
    served: Any, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    org, ns = unique_org("cred-age"), "support"
    await _source(org, ns, "old", sealed=_sealed_days_ago(40))
    await _source(org, ns, "new")
    admin = _org_admin(mint_test_token, org)
    monkeypatch.setattr(settings, "credential_max_age_days", 30)

    answer = await _listed(served, admin)
    by_name = {c["holder"]["name"]: c for c in answer["credentials"]}
    assert answer["max_age_days"] == 30
    assert (by_name["old"]["age_days"], by_name["old"]["overdue"]) == (40, True)
    assert by_name["old"]["root"] == "none"  # its key is no root's
    assert (by_name["new"]["age_days"], by_name["new"]["overdue"]) == (0, False)
    overdue = await _listed(served, admin, {"overdue_only": True})
    assert [c["holder"]["name"] for c in overdue["credentials"]] == ["old"]

    monkeypatch.setattr(settings, "credential_max_age_days", 0)
    answer = await _listed(served, admin)
    assert answer["max_age_days"] == 0 and not any(c["overdue"] for c in answer["credentials"])
