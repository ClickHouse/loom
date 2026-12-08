"""Regression suites against a running server that enforces auth: who reads a
suite, which origin runs a reader is served, what a publish writes, and that
case text is served by `knowledge.suites.get` alone and leaves with the
namespace."""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

_ROWS = (
    "SELECT revision, count() FROM loom.knowledge_suites "
    "WHERE org = {org:String} AND namespace = {ns:String} AND suite = {suite:String} "
    "GROUP BY revision ORDER BY revision"
)


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


@pytest.fixture
def url(control_plane_url: str) -> str:
    """The server under test, skipped when it answers a request that carries no token."""
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        anonymous = c.post("/v1/knowledge.suites.list", json={"org": "o", "namespace": "n"})
    if anonymous.status_code == 200:
        pytest.skip("the server does not enforce auth")
    return control_plane_url


def _case(case_id: str = "refund-window", **fields: Any) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "kind": "expect",
        "prompt": "How long is the refund window?",
        "expectation": "Thirty days from delivery.",
        **fields,
    }


def _document(cases: list[dict[str, Any]], expected: int = 0, **fields: Any) -> dict[str, Any]:
    return {
        "suite": "billing",
        "expected_revision": expected,
        "memory_keys": ["billing/refunds"],
        "memory_key_prefixes": [],
        "cases": cases,
        **fields,
    }


def _rows(ch_client: Any, org: str, ns: str, suite: str = "billing") -> list[tuple[int, int]]:
    params = {"org": org, "ns": ns, "suite": suite}
    return [(int(r[0]), int(r[1])) for r in ch_client.query(_ROWS, parameters=params).result_rows]


def _run(url: str, mint_test_token: Any, org: str, ns: str) -> str:
    """A run begun in `ns` by a writer of it."""
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="runner")
    begun = _ok(
        url, writer, "run.begin", {"org": org, "namespace": ns, "agent": "bot", "goal": "answer"}
    )
    return str(begun["run_id"])


def test_a_reader_with_no_role_on_the_run_namespace_gets_no_run_id(
    url: str, mint_test_token: Any
) -> None:
    org, ns, runs = unique_org("suites"), "support", "support-runs"
    run_id = _run(url, mint_test_token, org, runs)
    both = mint_test_token(org=org, namespaces=[ns, runs], roles=["admin"], subject="lead")
    local = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    origin = [{"namespace": runs, "run_id": run_id}]

    first = _ok(
        url, both, "knowledge.suites.publish", {**base, **_document([_case(origin=origin)])}
    )
    assert (first["written"], first["revision"]) == (True, 1)

    served = _ok(url, both, "knowledge.suites.get", {**base, "suite": "billing"})
    assert served["cases"][0]["origin"] == origin
    unserved = _ok(url, local, "knowledge.suites.get", {**base, "suite": "billing"})
    assert unserved["found"] is True and run_id not in str(unserved)
    assert unserved["cases"] == [{**served["cases"][0], "origin": []}]


def test_an_erased_run_id_is_not_served_and_the_case_loads(url: str, mint_test_token: Any) -> None:
    org, ns, runs = unique_org("suites"), "support", "support-runs"
    both = mint_test_token(org=org, namespaces=[ns, runs], roles=["admin"], subject="lead")
    base = {"org": org, "namespace": ns}
    _ok(url, both, "namespace.register", {"org": org, "namespace": runs, "owner_email": "lead"})
    run_id = _run(url, mint_test_token, org, runs)
    origin = [{"namespace": runs, "run_id": run_id}]
    _ok(url, both, "knowledge.suites.publish", {**base, **_document([_case(origin=origin)])})
    get = {**base, "suite": "billing"}
    assert _ok(url, both, "knowledge.suites.get", get)["cases"][0]["origin"] == origin

    erased = _ok(
        url,
        both,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": runs, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased

    after = _ok(url, both, "knowledge.suites.get", get)
    assert run_id not in str(after)
    assert after["cases"] == [{**_case(), "withdrawn": "", "origin": []}]


def test_a_case_keeps_its_id_across_revisions(url: str, mint_test_token: Any) -> None:
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    decline = {"case_id": "card-number", "kind": "decline", "prompt": "Read me the card number."}
    reworded = _case(prompt="How many days does a customer have to ask for a refund?")
    second = _ok(
        url, admin, "knowledge.suites.publish", {**base, **_document([reworded, decline], 1)}
    )
    assert (second["written"], second["revision"]) == (True, 2)

    get = {**base, "suite": "billing"}
    head = _ok(url, admin, "knowledge.suites.get", get)
    assert head["revision"] == 2
    assert [c["case_id"] for c in head["cases"]] == ["card-number", "refund-window"]
    assert head["cases"][1]["prompt"] == reworded["prompt"]
    first = _ok(url, admin, "knowledge.suites.get", {**get, "revision": 1})
    assert first["revision"] == 1
    assert [(c["case_id"], c["prompt"]) for c in first["cases"]] == [
        ("refund-window", _case()["prompt"])
    ]
    assert _ok(url, admin, "knowledge.suites.get", {**get, "revision": 3})["found"] is False

    listed = _ok(url, admin, "knowledge.suites.list", base)["suites"]
    assert [(s["suite"], s["revision"], s["case_counts"]) for s in listed] == [
        ("billing", 2, {"decline": 1, "expect": 1})
    ]
    assert listed[0]["memory_keys"] == ["billing/refunds"]
    assert listed[0]["written_by"] == "process:maintainer"


def test_republishing_what_get_served_writes_nothing(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    org, ns, runs = unique_org("suites"), "support", "support-runs"
    run_id = _run(url, mint_test_token, org, runs)
    both = mint_test_token(org=org, namespaces=[ns, runs], roles=["admin"], subject="lead")
    local = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    origin = [{"namespace": runs, "run_id": run_id}]
    _ok(url, both, "knowledge.suites.publish", {**base, **_document([_case(origin=origin)])})

    # The maintainer is served no origin and publishes the file as read.
    get = {**base, "suite": "billing"}
    read = _ok(url, local, "knowledge.suites.get", get)
    assert read["cases"][0]["origin"] == []
    file = {
        "suite": "billing",
        "expected_revision": read["revision"],
        "memory_keys": read["memory_keys"],
        "memory_key_prefixes": read["memory_key_prefixes"],
        "cases": read["cases"],
    }
    again = _ok(url, local, "knowledge.suites.publish", {**base, **file})
    assert (again["written"], again["conflict"], again["revision"]) == (False, False, 1)
    assert _rows(ch_client, org, ns) == [(1, 1)]
    assert _ok(url, both, "knowledge.suites.get", get)["cases"][0]["origin"] == origin

    # An edit by the same maintainer is the next revision and keeps the stored origin.
    file["cases"] = [*read["cases"], _case("refund-method", prompt="How is a refund paid?")]
    edited = _ok(url, local, "knowledge.suites.publish", {**base, **file})
    assert (edited["written"], edited["revision"]) == (True, 2)
    assert _rows(ch_client, org, ns) == [(1, 1), (2, 1)]
    kept = {c["case_id"]: c["origin"] for c in _ok(url, both, "knowledge.suites.get", get)["cases"]}
    assert kept == {"refund-method": [], "refund-window": origin}


def test_a_writer_and_a_viewer_read_no_suite(url: str, mint_test_token: Any) -> None:
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    calls = {
        "knowledge.suites.get": {**base, "suite": "billing"},
        "knowledge.suites.list": base,
        "knowledge.suites.publish": {**base, **_document([_case()], 1)},
    }
    tokens = {
        "writer": mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent"),
        "viewer": mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader"),
        # An administrator's token narrowed to one user's rows reads no suite either.
        "narrowed": mint_test_token(
            org=org,
            namespaces=[ns],
            roles=["admin"],
            subject="maintainer",
            read_scope="own_user",
            read_user_id="u-1",
        ),
        "elsewhere": mint_test_token(org=org, namespaces=["other"], roles=["admin"], subject="x"),
    }
    for who, token in tokens.items():
        for op, body in calls.items():
            r = _post(url, token, op, body)
            assert r.status_code == 403, (who, op, r.status_code, r.text[:200])
            assert "refund" not in r.text, (who, op)
    assert _ok(url, admin, "knowledge.suites.get", calls["knowledge.suites.get"])["revision"] == 1


def test_search_recall_and_export_return_no_case_text(url: str, mint_test_token: Any) -> None:
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    # Each field holds the word the reads ask for beside the nonce: a read that
    # reached the case would return both, and a read may echo its own query.
    word, nonce = f"zqfind{uuid.uuid4().hex[:10]}", f"zqsuite{uuid.uuid4().hex[:10]}"
    cases = [
        _case(prompt=f"What is {word} {nonce}?", expectation=f"{word} is {nonce}."),
        {
            "case_id": "old-window",
            "kind": "must_not_state",
            "prompt": f"Is {word} {nonce} still fourteen days?",
            "withdrawn": f"{word} {nonce} is fourteen days.",
        },
    ]
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document(cases)})
    assert nonce in str(_ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"}))

    scope = {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"}
    reads = {
        "knowledge.suites.list": base,
        "memory.search": {**base, "query": word},
        "search.query": {**base, "query": word},
        "knowledge.search": {**base, "query": word},
        "memory.recall": {**base, "agent": "bot", "query": word},
        "context.pack": {**base, "agent": "bot", "query": word},
        "memory.list": {**base, "agent": "bot"},
        "memory.export_evidence": base,
        "erasure.export": scope,
        "audit.list": {**base, "limit": 100},
    }
    for op, body in reads.items():
        out = _ok(url, admin, op, body)
        assert nonce not in str(out), op
    audit = _ok(url, admin, "audit.list", {**base, "limit": 100})
    published = [r for r in audit["rows"] if r["event_type"] == "knowledge.suites.publish"]
    assert len(published) == 1
    assert "old-window" not in str(published) and "refund-window" not in str(published)


def test_namespace_erasure_removes_suites(url: str, mint_test_token: Any, ch_client: Any) -> None:
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "namespace.register", {**base, "owner_email": "maintainer"})
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})
    reworded = _case(expectation="Thirty days.")
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([reworded], 1)})
    other = _document([_case()], suite="shipping", memory_keys=[], memory_key_prefixes=["ship/"])
    _ok(url, admin, "knowledge.suites.publish", {**base, **other})

    erased = _ok(
        url,
        admin,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased
    steps = {s["step"]: s for s in erased["steps"]}
    assert steps["knowledge_suites.delete"]["rows_affected"] == 3
    assert _rows(ch_client, org, ns) == [] and _rows(ch_client, org, ns, "shipping") == []
    assert _ok(url, admin, "knowledge.suites.list", base)["suites"] == []
    assert _ok(url, admin, "knowledge.suites.get", {**base, "suite": "billing"})["found"] is False


def test_concurrent_publishes_write_one_revision(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Eight publishes from one revision at once: inside the publish bucket's burst of ten."""
    org, ns = unique_org("suites"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="maintainer")
    base = {"org": org, "namespace": ns}
    _ok(url, admin, "knowledge.suites.publish", {**base, **_document([_case()])})

    def publish(n: int) -> httpx.Response:
        body = _document([_case(expectation=f"Answer {n}.")], 1)
        return _post(url, admin, "knowledge.suites.publish", {**base, **body})

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(publish, range(8)))

    assert [r.status_code for r in answers] == [200] * 8, [r.text[:200] for r in answers]
    outcomes = [r.json() for r in answers]
    written = [o for o in outcomes if o["written"]]
    assert len(written) == 1 and written[0]["revision"] == 2, outcomes
    refused = [o for o in outcomes if not o["written"]]
    assert all(o["conflict"] and o["revision"] == 2 for o in refused), outcomes
    assert _rows(ch_client, org, ns) == [(1, 1), (2, 1)]
