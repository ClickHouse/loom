"""`audit.reads` against a live server: who reads which receipts, the filters, the pages.

Receipts are written straight into both tables, so each case knows the rows it should get
back. A namespace's admin reads its ordinary receipts, a viewer is refused, a platform
admin also reads the org's private receipts but none of a restricted namespace it holds no
grant on, another org's caller gets what a missing namespace gets, an org admin reads no
restricted namespace or collection it only views, each filter returns exactly the rows it
matches and only in the caller's view, 120 receipts page as 50, 50 and 20 through `next`
and the SDK's iterator, a continuation past its lifetime is refused, and a read of receipts
writes no audit row but the access row a restricted namespace's reads leave.
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from server.auth.jwt import mint_token  # noqa: E402
from server.core.ch import get_client  # noqa: E402
from tests.integration import _in_process  # noqa: E402
from tests.integration._eventually import overrides_adopted_sync, wait_until  # noqa: E402
from tests.integration._resources import grant_rows, register_rows, unique_org  # noqa: E402

ORG = unique_org("audit-reads")
OTHER_ORG = unique_org("audit-reads-other")
_COLUMNS = [
    "ts",
    "org",
    "namespace",
    "kind",
    "item_key",
    "operation",
    "request_id",
    "actor",
    "bot",
    "person",
    "audience",
    "source_id",
    "leg",
    "credential_mode",
]


def _ns(label: str) -> str:
    return f"ar-{label}-{uuid.uuid4().hex[:6]}"


def _receipt(namespace: str, n: int, *, org: str = ORG, **values: Any) -> dict[str, Any]:
    """Receipt `n` of `namespace`, `n` minutes old: inside the default 24-hour window."""
    return {
        "ts": datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=n + 1),
        "org": org,
        "namespace": namespace,
        "kind": "memory",
        "item_key": f"k{n}",
        "operation": "memory.search",
        "request_id": f"req-{namespace}-{n}",
        "actor": "reader@example.com",
        "bot": "",
        "person": "",
        "audience": [],
        "source_id": "",
        "leg": "indexed",
        "credential_mode": "",
        **values,
    }


def _insert(ch: Any, table: str, rows: list[dict[str, Any]]) -> None:
    ch.insert(table, [[row[c] for c in _COLUMNS] for row in rows], column_names=_COLUMNS)


def _admin(namespace: str) -> str:
    """A token holding admin on `namespace` alone."""
    return mint_token(
        subject=f"admin-{namespace}",
        org=ORG,
        namespaces=[namespace],
        roles=["admin"],
        ttl_seconds=600,
    )


def _post(
    base_url: str, token: str, body: dict[str, Any], op: str = "audit.reads"
) -> httpx.Response:
    return httpx.post(
        f"{base_url}/v1/{op}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


def _person_token(org: str, namespaces: list[str], roles: list[str], subject: str) -> str:
    return mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=roles,
        ttl_seconds=600,
        is_service_account=False,
    )


def _refused(response: httpx.Response) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "AUTH_INSUFFICIENT"


def _walk(base_url: str, token: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """Every row of the pages `body` starts, each later page sent as `next` names it."""
    rows: list[dict[str, Any]] = []
    while True:
        page = _post(base_url, token, body)
        assert page.status_code == 200, page.text
        out = page.json()
        rows += out["rows"]
        if not out.get("next"):
            return rows
        body = out["next"]["arguments"]


def _ledger(ch: Any, subject: str) -> list[dict[str, str]]:
    """The `args` of each ledger row of `audit.reads` that `subject` called."""
    rows = ch.query(
        "SELECT args FROM loom.agent_events WHERE operation = 'audit.reads'"
        " AND subject = {subject:String} AND ts > now() - INTERVAL 1 HOUR",
        parameters={"subject": subject},
    ).result_rows
    return [dict(args) for (args,) in rows]


def _audit_rows(ch: Any, org: str, namespace: str) -> list[tuple[str, str, str]]:
    return [
        (str(event), str(actor), str(rid))
        for event, actor, rid in ch.query(
            "SELECT event_type, actor, request_id FROM loom.audit_log"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": namespace},
        ).result_rows
    ]


def _keys(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [row["item_key"] for row in response.json()["rows"]]


@pytest.fixture(scope="module")
def shape(ch_client: Any) -> dict[str, str]:
    """Two namespaces of the org with three ordinary receipts each, and three private
    receipts of a mirror leg."""
    n1, n2 = _ns("n1"), _ns("n2")
    _insert(ch_client, "loom.read_receipts", [_receipt(ns, i) for ns in (n1, n2) for i in range(3)])
    mirror = f"acl-{uuid.uuid4().hex[:24]}"
    private = [_receipt(mirror, 10 + i, operation="knowledge.get", leg="live") for i in range(3)]
    _insert(ch_client, "loom.read_receipts_private", private)
    return {"n1": n1, "n2": n2}


@pytest.fixture(scope="module")
def tokens(shape: dict[str, str]) -> dict[str, str]:
    def mint(org: str, namespaces: list[str], roles: list[str], subject: str) -> str:
        return mint_token(
            subject=subject,
            org=org,
            namespaces=namespaces,
            roles=roles,
            ttl_seconds=600,
            is_service_account=True,
        )

    return {
        "n1_admin": mint(ORG, [shape["n1"]], ["admin"], "n1-admin"),
        "n1_viewer": mint(ORG, [shape["n1"]], ["viewer"], "n1-viewer"),
        "platform": mint(ORG, ["*"], ["platform_admin"], "platform"),
        "other_org": mint(OTHER_ORG, ["*"], ["org_admin", "admin"], "other-admin"),
    }


def test_audit_reads_out_of_reach_answers_as_missing(
    control_plane_url: str, shape: dict[str, str], tokens: dict[str, str]
) -> None:
    """Another org's admin naming the org's namespace gets the answer a namespace nobody
    registered gets, and no receipt of it."""
    real = _post(control_plane_url, tokens["other_org"], {"org": ORG, "namespace": shape["n1"]})
    missing = _post(control_plane_url, tokens["other_org"], {"org": ORG, "namespace": _ns("none")})
    assert real.status_code == missing.status_code, (real.text, missing.text)
    assert shape["n1"] not in real.text
    if real.status_code == 200:
        assert real.json()["rows"] == missing.json()["rows"] == []


def test_a_viewer_is_refused_and_the_namespaces_admin_served(
    control_plane_url: str, shape: dict[str, str], tokens: dict[str, str]
) -> None:
    named = {"org": ORG, "namespace": shape["n1"]}
    refused = _post(control_plane_url, tokens["n1_viewer"], named)
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert sorted(_keys(_post(control_plane_url, tokens["n1_admin"], named))) == ["k0", "k1", "k2"]
    # Unnamed, the admin's view is every namespace it administers: n1 alone.
    page = _post(control_plane_url, tokens["n1_admin"], {"org": ORG})
    assert {row["namespace"] for row in page.json()["rows"]} == {shape["n1"]}
    assert all(row["store"] == "ordinary" for row in page.json()["rows"])


def test_only_a_platform_admin_reads_the_private_receipts(
    control_plane_url: str, shape: dict[str, str], tokens: dict[str, str]
) -> None:
    admin = _post(control_plane_url, tokens["n1_admin"], {"org": ORG}).json()
    assert admin["private_read"] is False
    assert not [row for row in admin["rows"] if row["store"] == "private"]
    platform = _post(control_plane_url, tokens["platform"], {"org": ORG}).json()
    assert platform["private_read"] is True
    private = [row for row in platform["rows"] if row["store"] == "private"]
    assert len(private) == 3
    # A private receipt names no version and no hash, and its namespace as a code.
    assert {row["namespace"] for row in private} == {"mirror"}
    assert all(row["version"] is None and row["content_sha256"] is None for row in private)
    assert {row["namespace"] for row in platform["rows"] if row["store"] == "ordinary"} >= {
        shape["n1"],
        shape["n2"],
    }


def test_each_filter_returns_exactly_the_rows_it_matches(
    control_plane_url: str, ch_client: Any, tokens: dict[str, str]
) -> None:
    ns = _ns("filters")
    rows = [
        _receipt(ns, 0, actor="ann@example.com"),
        _receipt(ns, 1, actor="bob@example.com", bot="helper"),
        _receipt(ns, 2, person="Cy@Example.com"),
        _receipt(ns, 3, audience=["user:cy@example.com"]),
        _receipt(ns, 4, source_id="src-1", kind="document", item_key="https://example.com/a"),
        _receipt(ns, 5, request_id="req-shared"),
        _receipt(ns, 6, request_id="req-shared"),
    ]
    _insert(ch_client, "loom.read_receipts", rows)
    token = _admin(ns)

    def keys(**body: Any) -> list[str]:
        return sorted(_keys(_post(control_plane_url, token, {"org": ORG, "namespace": ns, **body})))

    assert keys(actor=["ann@example.com"]) == ["k0"]
    assert keys(actor=["ann@example.com", "bob@example.com"]) == ["k0", "k1"]
    assert keys(bot="helper") == ["k1"]
    # A person matches as the reader, the person read for or a member of the audience, in
    # any case.
    assert keys(person="cy@example.com") == ["k2", "k3"]
    assert keys(source_id="src-1") == ["https://example.com/a"]
    assert keys(item={"kind": "document", "key": "https://example.com/a"}) == [
        "https://example.com/a"
    ]
    assert keys(request_id="req-shared") == ["k5", "k6"]
    # A window that holds none of them.
    now = datetime.now(UTC)
    earlier = {"since": (now - timedelta(hours=3)).isoformat()}
    assert keys(**earlier, until=(now - timedelta(hours=2)).isoformat()) == []


def test_120_receipts_page_as_50_50_and_20_through_next(
    control_plane_url: str, ch_client: Any
) -> None:
    ns = _ns("pages")
    _insert(ch_client, "loom.read_receipts", [_receipt(ns, i) for i in range(120)])
    token = _admin(ns)
    body: dict[str, Any] = {"org": ORG, "namespace": ns}
    sizes: list[int] = []
    seen: list[str] = []
    while True:
        page = _post(control_plane_url, token, body)
        assert page.status_code == 200, page.text
        out = page.json()
        sizes.append(len(out["rows"]))
        seen += [row["receipt_id"] for row in out["rows"]]
        if not out.get("next"):
            break
        assert out["next"]["op"] == "audit.reads"
        body = out["next"]["arguments"]
    assert sizes == [50, 50, 20]
    assert len(set(seen)) == 120
    whole = _post(control_plane_url, token, {"org": ORG, "namespace": ns, "limit": 500}).json()
    assert [row["receipt_id"] for row in whole["rows"]] == seen
    assert whole.get("next") is None


def test_reading_receipts_writes_no_audit_row(
    control_plane_url: str, ch_client: Any, shape: dict[str, str], tokens: dict[str, str]
) -> None:
    page = _post(control_plane_url, tokens["n1_admin"], {"org": ORG, "namespace": shape["n1"]})
    assert page.status_code == 200, page.text
    rid = page.headers["X-Request-Id"]

    def ledger() -> int:
        return int(
            ch_client.query(
                "SELECT count() FROM loom.agent_events WHERE org = {org:String}"
                " AND operation = 'audit.reads' AND request_id = {rid:String}",
                parameters={"org": ORG, "rid": rid},
            ).result_rows[0][0]
        )

    wait_until(ledger, max_wait=30, description="the read's ledger row")
    audit = ch_client.query(
        "SELECT count() FROM loom.audit_log WHERE org = {org:String} AND request_id = {rid:String}",
        parameters={"org": ORG, "rid": rid},
    ).result_rows[0][0]
    assert audit == 0


@dataclass(frozen=True)
class Restricted:
    """An org holding a restricted namespace that is no repository, an ordinary one and
    a mirror's private receipts; its restricted namespace's admin (a direct admin grant
    and a token naming it), an org admin holding only a direct viewer grant there and a
    token naming it, and a platform admin holding none."""

    org: str
    restricted: str
    plain: str
    admin: str
    org_admin: str
    platform: str
    admin_subject: str


@pytest.fixture(scope="module")
def restricted(ch_client: Any) -> Restricted:
    org = unique_org("audit-reads-restricted")
    r1, plain = _ns("r1"), _ns("plain")
    admin, org_admin = "r1-admin@example.com", "org-admin@example.com"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    namespaces = [
        {
            "org": org,
            "namespace": ns,
            "owner_email": "owner@example.com",
            "description": "",
            "active": True,
            "visibility": "private",
            "classification": classification,
            "created_at": now,
            "updated_at": now,
        }
        for ns, classification in ((r1, "restricted"), (plain, "standard"))
    ]
    grants = [
        {
            "org": org,
            "namespace": r1,
            "subject": subject,
            "role": role,
            "granted_at": now,
            "granted_by": "owner@example.com",
            "revoked_at": None,
            "version": 1,
            "status": "active",
        }
        for subject, role in ((admin, "admin"), (org_admin, "viewer"))
    ]

    async def seed() -> None:
        # Before any request names the org, so no snapshot of it lacks the restriction.
        await register_rows(get_client(), namespaces)
        await grant_rows(get_client(), grants)

    _in_process.run(seed)
    _insert(
        ch_client,
        "loom.read_receipts",
        [_receipt(ns, i, org=org) for ns in (r1, plain) for i in range(3)],
    )
    mirror = f"acl-{uuid.uuid4().hex[:24]}"
    # A marked request's receipt under the restricted namespace, and a mirror leg's.
    private = [_receipt(r1, 10, org=org, leg="live"), _receipt(mirror, 11, org=org, leg="live")]
    _insert(ch_client, "loom.read_receipts_private", private)
    return Restricted(
        org=org,
        restricted=r1,
        plain=plain,
        admin=_person_token(org, [r1], ["admin"], admin),
        org_admin=_person_token(org, ["*", r1], ["org_admin"], org_admin),
        platform=mint_token(
            subject="ar-platform",
            org=org,
            namespaces=["*"],
            roles=["platform_admin"],
            ttl_seconds=600,
        ),  # fmt: skip
        admin_subject=admin,
    )


def test_each_read_of_a_restricted_namespace_leaves_one_access_row_and_no_other(
    control_plane_url: str, ch_client: Any, restricted: Restricted
) -> None:
    """Its admin is served its ordinary receipts, and each call leaves exactly the one
    `namespace.restricted_access` row naming the caller that any read admitted there
    leaves."""
    named = {"org": restricted.org, "namespace": restricted.restricted}
    rids = []
    for _ in range(2):
        page = _post(control_plane_url, restricted.admin, named)
        assert sorted(_keys(page)) == ["k0", "k1", "k2"]
        assert page.json()["private_read"] is False
        rids.append(page.headers["X-Request-Id"])

    def rows() -> list[tuple[str, str, str]]:
        found = _audit_rows(ch_client, restricted.org, restricted.restricted)
        mine = [row for row in found if row[2] in rids]
        return mine if {rid for *_, rid in mine} == set(rids) else []

    found = wait_until(rows, max_wait=30, description="the access rows")
    assert sorted(rid for *_, rid in found) == sorted(rids)
    for event, actor, _ in found:
        assert event == "namespace.restricted_access"
        assert restricted.admin_subject in actor


def test_an_org_admin_reads_no_restricted_namespace_it_only_views(
    control_plane_url: str, restricted: Restricted
) -> None:
    """The org-wide view never holds a namespace whose own view refuses the caller: an org
    admin with a viewer grant on the restricted namespace and a token naming it reads the
    org's other receipts, none of the restricted namespace's, and naming it is refused."""
    page = _post(control_plane_url, restricted.org_admin, {"org": restricted.org})
    assert page.status_code == 200, page.text
    shown = {row["namespace"] for row in page.json()["rows"]}
    assert restricted.plain in shown and restricted.restricted not in shown
    named = {"org": restricted.org, "namespace": restricted.restricted}
    _refused(_post(control_plane_url, restricted.org_admin, named))


def test_a_platform_admin_reads_no_restricted_namespace_it_holds_no_grant_on(
    control_plane_url: str, restricted: Restricted
) -> None:
    """Neither store's receipts of the restricted namespace are in the platform admin's
    org-level view, while a mirror's private receipt is, as `mirror`."""
    out = _post(control_plane_url, restricted.platform, {"org": restricted.org}).json()
    assert out["private_read"] is True
    ordinary = {row["namespace"] for row in out["rows"] if row["store"] == "ordinary"}
    assert restricted.plain in ordinary and restricted.restricted not in ordinary
    private = [row for row in out["rows"] if row["store"] == "private"]
    assert [row["namespace"] for row in private] == ["mirror"]


def test_an_org_admin_viewing_a_collection_reads_none_of_its_receipts(
    control_plane_url: str, ch_client: Any
) -> None:
    """A collection's receipts are its admins': an org admin holding only a viewer grant
    on it reads none of them in its org-level view, and naming it is refused."""
    tag = uuid.uuid4().hex[:6]
    col, viewer = f"col-ar-{tag}", f"org-admin-{tag}@example.com"
    owner = _person_token(ORG, [col], ["admin"], f"col-owner-{tag}@example.com")
    for op, body in (
        ("collection.create", {"org": ORG, "namespace": col}),
        ("grants.create", {"org": ORG, "namespace": col, "subject": viewer, "role": "viewer"}),
    ):
        r = _post(control_plane_url, owner, body, op)
        assert r.status_code == 200, f"{op}: {r.text}"
    # One source's receipts in the collection and in an ordinary namespace of the org.
    plain, source = _ns("beside"), f"src-{tag}"
    rows = [_receipt(ns, i, source_id=source) for ns in (col, plain) for i in range(2)]
    _insert(ch_client, "loom.read_receipts", rows)
    named = {"org": ORG, "namespace": col, "source_id": source}
    assert sorted(_keys(_post(control_plane_url, owner, named))) == ["k0", "k1"]
    org_admin = _person_token(ORG, ["*"], ["org_admin"], viewer)
    page = _post(control_plane_url, org_admin, {"org": ORG, "source_id": source})
    assert page.status_code == 200, page.text
    assert {row["namespace"] for row in page.json()["rows"]} == {plain}
    _refused(_post(control_plane_url, org_admin, named))


def test_a_person_filter_returns_only_the_rows_of_the_callers_view(
    control_plane_url: str, ch_client: Any
) -> None:
    """A person with receipts in n1 and n2, as the reader, the person read for and in the
    audience: n1's admin's person and actor filters return n1's rows alone, named or
    org-level, the rows they return were the person to have none in n2."""
    person = f"x-{uuid.uuid4().hex[:6]}@example.com"
    n1, n2 = _ns("px1"), _ns("px2")

    def rows(ns: str) -> list[dict[str, Any]]:
        return [
            _receipt(ns, 0, actor=person),
            _receipt(ns, 1, person=person),
            _receipt(ns, 2, audience=[f"user:{person}"]),
            _receipt(ns, 3),
        ]

    _insert(ch_client, "loom.read_receipts", rows(n1) + rows(n2))
    token = _admin(n1)
    for filters, keys in (({"person": person}, ["k0", "k1", "k2"]), ({"actor": [person]}, ["k0"])):
        for scope in ({"namespace": n1}, {}):
            page = _post(control_plane_url, token, {"org": ORG, **scope, **filters})
            assert sorted(_keys(page)) == keys, (filters, scope)
            assert {row["namespace"] for row in page.json()["rows"]} == {n1}


@pytest.fixture(scope="module")
def walked(ch_client: Any) -> dict[str, str]:
    """A person with 120 receipts in one namespace: 40 as the reader, 40 as the person
    read for and 40 in the audience, and the namespace's admin."""
    person, ns = f"walk-{uuid.uuid4().hex[:6]}@example.com", _ns("walk")
    values = ({"actor": person}, {"person": person}, {"audience": [f"user:{person}"]})
    rows = [_receipt(ns, i, **values[i % 3]) for i in range(120)]
    _insert(ch_client, "loom.read_receipts", rows + [_receipt(ns, 200 + i) for i in range(5)])
    return {"person": person, "ns": ns, "token": _admin(ns), "subject": f"admin-{ns}"}


async def test_the_pages_and_the_sdk_iterator_yield_a_persons_receipts_once_each(
    control_plane_url: str, ch_client: Any, walked: dict[str, str]
) -> None:
    """Followed by `next` and through the SDK's iterator, a person's 120 receipts arrive
    once each; no call writes an audit row, and no ledger row's `args` name the person."""
    from loom import Agent

    body = {"org": ORG, "namespace": walked["ns"], "person": walked["person"]}
    pages = [row["receipt_id"] for row in _walk(control_plane_url, walked["token"], body)]
    async with Agent(
        org=ORG,
        namespace=walked["ns"],
        agent="auditor",
        base_url=control_plane_url,
        api_key=walked["token"],
    ) as admin:
        iterated = [
            row["receipt_id"]
            async for row in admin.audit.reads(namespace=walked["ns"], person=walked["person"])
        ]
    assert len(pages) == len(set(pages)) == 120
    assert sorted(iterated) == sorted(pages)

    # 50, 50 and 20 each way.
    ledger = wait_until(
        lambda: (found := _ledger(ch_client, walked["subject"])) and len(found) >= 6 and found,
        max_wait=30,
        description="the ledger rows of the calls",
    )
    assert not [args for args in ledger if walked["person"] in args.values()]
    assert _audit_rows(ch_client, ORG, walked["ns"]) == []


def test_loom_call_reads_one_page_and_writes_no_audit_row(
    control_plane_url: str,
    ch_client: Any,
    walked: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loom import cli

    monkeypatch.setenv("LOOM_API_KEY", walked["token"])
    body = {"org": ORG, "namespace": walked["ns"], "person": walked["person"]}
    capsys.readouterr()
    code = cli.main(
        ["call", "audit.reads", "--data", json.dumps(body), "--server", control_plane_url]
    )
    out, err = capsys.readouterr()
    assert code == 0, err
    page = json.loads(out)
    assert len(page["rows"]) == 50 and page["next"]["op"] == "audit.reads"
    wait_until(
        lambda: _ledger(ch_client, walked["subject"]), max_wait=30, description="a ledger row"
    )
    assert _audit_rows(ch_client, ORG, walked["ns"]) == []


def test_a_continuation_past_its_lifetime_is_refused_as_expired(
    control_plane_url: str, ch_client: Any
) -> None:
    ns = _ns("expiry")
    _insert(ch_client, "loom.read_receipts", [_receipt(ns, i) for i in range(3)])
    token = _admin(ns)
    operator = mint_token(
        subject="ar-operator", org="*", namespaces=["*"], roles=["platform_admin"], ttl_seconds=600
    )

    def lifetime(**body: Any) -> None:
        r = _post(
            control_plane_url, operator, {"name": "memory_search_page_ttl_s", **body},
            "admin/settings.set",
        )  # fmt: skip
        assert r.status_code == 200, r.text

    lifetime(value=2)
    try:
        overrides_adopted_sync()
        first = _post(control_plane_url, token, {"org": ORG, "namespace": ns, "limit": 1})
        assert first.status_code == 200, first.text
        follow = first.json()["next"]["arguments"]
        time.sleep(3)
        expired = _post(control_plane_url, token, follow)
        assert expired.status_code == 422, expired.text
        detail = expired.json()["detail"]
        assert detail["reason"] == "page_expired"
        assert "memory_search_page_ttl_s" in detail["message"]
    finally:
        lifetime(clear=True)
        overrides_adopted_sync()  # every process keeps continuations as long as shipped


@pytest.mark.skip(reason="needs labelled reads, which no write path records")
def test_a_labelled_read_in_a_collection_lists_only_as_a_private_receipt() -> None:
    """A read of a labelled item in a collection leaves its receipt in the private store
    alone: the platform admin's page lists it as `private`, the collection admin's none."""
