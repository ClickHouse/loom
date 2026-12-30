"""`knowledge.vector_search_report` over HTTP: who reads the threshold watch's list, and
that a caller outside an org learns nothing of its scopes; and every org's list, a platform
admin's read on `/v1/admin/vector_search.report`. Its refusal over MCP is
tests/unit/test_hidden_op_says_why.py's.

The watch's rows are written straight to the memory state table (ClickHouse's under
either authority), as a pass writes them, so no case waits for the worker. Who reads the
list is checked only where sign-in is required: the cases run in CI's auth-on step.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration._payloads import _post
from tests.integration._resources import auth_on_sync, unique_org

OP = "knowledge.vector_search_report"
ROUTE = "/v1/admin/vector_search.report"
_COLUMNS = ["org", "namespace", "slot", "value", "detail", "actor", "written_at"]


def _detail(namespace: str, scope: str, share: float) -> str:
    now = datetime.now(UTC)
    return json.dumps(
        {
            "vector_class": "memory",
            "namespace": namespace,
            "scope": scope,
            "scope_kind": "memory",
            "configured": "codes_first",
            "serving": "codes_first",
            "share": share,
            "binding": "vector_rows",
            "recommended": [],
            "projected_p95_ms": 250.0 * share,
            "cpu_ms_per_search": 500.0 * share,
            "filtered_share": None,
            "reads": 0,
            "scope_vectors": int(1_000_000 * share),
            "rate_source": "default",
            "scan_cpu_share": 0.5,
            "cost": None,
            "evaluated_at": now.isoformat(),
        }
    )


def _reported(ch_client: Any, org: str, namespace: str, scope: str = "shared") -> None:
    """A memory scope the watch listed at 85% of its threshold."""
    ch_client.insert(
        "loom.memory_vector_state",
        [
            [
                org,
                namespace,
                f"threshold/memory/{scope}",
                "report",
                _detail(namespace, scope, 0.85),
                "vector_method_watch",
                datetime.now(UTC),
            ]
        ],
        column_names=_COLUMNS,
    )


@pytest.fixture
def base(control_plane_url: str) -> str:
    if not auth_on_sync(control_plane_url):
        pytest.skip("who reads the report is checked only where sign-in is required")
    return control_plane_url


def _org_admin(mint_test_token: Any, org: str) -> str:
    return str(mint_test_token(org=org, namespaces=["*"], roles=["org_admin"], subject="ops"))


def _answer(base: str, token: str, body: dict[str, Any], *names: str) -> tuple[int, str]:
    """The status and the body of a call, with its request id and `names` blanked."""
    r = _post(base, token, OP, body)
    text = r.text
    rid = r.headers.get("X-Request-ID", "")
    if rid:
        text = text.replace(rid, "<id>")
    for name in names:
        text = text.replace(name, "<name>")
    return r.status_code, text


def test_an_org_admin_reads_its_org_and_the_entry_carries_the_watch_detail(
    base: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns = unique_org("vreport"), f"support-{uuid.uuid4().hex[:6]}"
    _reported(ch_client, org, ns)
    r = _post(base, _org_admin(mint_test_token, org), OP, {"org": org})
    assert r.status_code == 200, r.text[:300]
    (entry,) = r.json()["entries"]
    assert (entry["namespace"], entry["vector_class"], entry["scope"]) == (ns, "memory", "shared")
    assert entry["threshold_state"] == "report" and entry["share"] == 0.85
    assert entry["flags"] == ["method_threshold_passed"]
    other = _post(
        base,
        _org_admin(mint_test_token, org),
        OP,
        {"org": org, "vector_class": "documents"},
    )
    assert other.status_code == 200 and other.json()["entries"] == [], other.text[:300]


def test_knowledge_vector_search_report_out_of_reach_answers_as_missing(
    base: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Org B's admin asking for org A, which holds a listed scope, is answered as for an
    org nobody has, but the name and the request's id; neither answer names A's
    namespace, and B's own list holds none of A's scopes."""
    org_a, org_b, nobody = unique_org("vreport-a"), unique_org("vreport-b"), unique_org("vr-x")
    ns = f"support-{uuid.uuid4().hex[:6]}"
    _reported(ch_client, org_a, ns)
    admin_b = _org_admin(mint_test_token, org_b)
    theirs = _answer(base, admin_b, {"org": org_a}, org_a)
    absent = _answer(base, admin_b, {"org": nobody}, nobody)
    assert theirs[0] == 403, theirs
    assert theirs == absent
    own = _post(base, admin_b, OP, {"org": org_b})
    assert own.status_code == 200 and own.json()["entries"] == [], own.text[:300]
    for text in (theirs[1], absent[1], own.text):
        assert ns not in text
    seen = _post(base, _org_admin(mint_test_token, org_a), OP, {"org": org_a})
    assert [e["namespace"] for e in seen.json()["entries"]] == [ns], seen.text[:300]


def test_the_op_refuses_every_org_and_a_namespace_admin(base: str, mint_test_token: Any) -> None:
    org = unique_org("vreport-roles")
    every = _post(base, _org_admin(mint_test_token, org), OP, {"org": None})
    assert every.status_code == 403, every.text[:300]
    assert ROUTE in every.text, every.text[:300]
    admin = mint_test_token(org=org, namespaces=["support"], roles=["admin"], subject="ns-admin")
    refused = _post(base, str(admin), OP, {"org": org})
    assert refused.status_code == 403, refused.text[:300]


def test_a_platform_admin_reads_every_orgs_report_on_its_route(
    base: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A bare platform-admin token of another org reads every org's report on the platform
    route, its scope in an org where it holds no role among them; the op refuses it that
    org's, and the route refuses an org admin."""
    org, ns = unique_org("vreport-every"), f"support-{uuid.uuid4().hex[:6]}"
    _reported(ch_client, org, ns)
    operator = str(
        mint_test_token(org=unique_org("vreport-ops"), roles=["platform_admin"], subject="ops")
    )
    found: list[tuple[str, str]] = []
    body: dict[str, Any] = {"org": None, "page_size": 200}
    with httpx.Client(base_url=base, timeout=30.0) as c:
        for _ in range(50):  # the deployment's every report, a page at a time
            r = c.post(ROUTE, json=body, headers={"Authorization": f"Bearer {operator}"})
            assert r.status_code == 200, r.text[:300]
            found += [(e["org"], e["namespace"]) for e in r.json()["entries"]]
            if not r.json()["next_cursor"]:
                break
            body["cursor"] = r.json()["next_cursor"]
        refused = c.post(
            ROUTE,
            json={"org": None},
            headers={"Authorization": f"Bearer {_org_admin(mint_test_token, org)}"},
        )
    assert (org, ns) in found
    assert refused.status_code == 403, refused.text[:300]
    one = _post(base, operator, OP, {"org": org})
    assert one.status_code == 403 and ns not in one.text, one.text[:300]


def test_a_cursor_of_another_caller_is_refused(
    base: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A page's cursor is bound to its org, caller and class: replayed by another org's
    admin it is refused."""
    org_a, org_b = unique_org("vreport-ca"), unique_org("vreport-cb")
    names = [f"scope-{i}-{uuid.uuid4().hex[:6]}" for i in range(2)]
    for ns in names:
        _reported(ch_client, org_a, ns)
    first = _post(base, _org_admin(mint_test_token, org_a), OP, {"org": org_a, "page_size": 1})
    cursor = first.json()["next_cursor"]
    assert cursor, first.text[:300]
    forged = _post(
        base,
        _org_admin(mint_test_token, org_b),
        OP,
        {"org": org_b, "page_size": 1, "cursor": cursor},
    )
    assert forged.status_code == 422, forged.text[:300]
    second = _post(
        base,
        _org_admin(mint_test_token, org_a),
        OP,
        {"org": org_a, "page_size": 1, "cursor": cursor},
    )
    listed = first.json()["entries"] + second.json()["entries"]
    assert sorted(e["namespace"] for e in listed) == sorted(names), second.text[:300]
