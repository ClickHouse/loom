"""`audit.reads` against a live server: who reads which receipts, the filters, the pages.

Receipts are written straight into both tables, so each case knows the rows it should get
back. A namespace's admin reads its ordinary receipts, a viewer is refused, a platform
admin also reads the org's private receipts, another org's caller gets what a missing
namespace gets, each filter returns exactly the rows it matches, 120 receipts page as 50,
50 and 20 through `next`, and a read of receipts writes no audit row.
"""

from __future__ import annotations

import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from server.auth.jwt import mint_token  # noqa: E402
from tests.integration._eventually import wait_until  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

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


def _receipt(namespace: str, n: int, **values: Any) -> dict[str, Any]:
    """Receipt `n` of `namespace`, `n` minutes old: inside the default 24-hour window."""
    return {
        "ts": datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(minutes=n + 1),
        "org": ORG,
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


def _post(base_url: str, token: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{base_url}/v1/audit.reads",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
    )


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
