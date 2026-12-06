"""Results of a regression suite's cases against a running server that enforces auth:
a runner records one set per run for one exact content of a memory key, and one read
returns the state of that content with the comparison of its newest set.

The runner here is scripted: a table from case id to the outcome on the published
state and the outcome with the candidate. No model is called."""

from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

KEY = "billing/refund-window"
CONFIG = {"model": "scripted", "grader": "table", "trials": "1 of 1"}
_ROWS = (
    "SELECT suite_revision, case_ids FROM loom.knowledge_suite_results "
    "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY suite_revision, recorded_at"
)
_ROW = (
    "SELECT * EXCEPT recorded_at FROM loom.knowledge_suite_results "
    "WHERE org = {org:String} AND namespace = {ns:String}"
)
# The suite `finance`: the three kinds of case over one memory key.
CASES = [
    {
        "case_id": "refund-window",
        "kind": "expect",
        "prompt": "How long does a customer have to ask for a refund?",
        "expectation": "Thirty days from delivery.",
    },
    {
        "case_id": "old-window",
        "kind": "must_not_state",
        "prompt": "Is the refund window fourteen days?",
        "withdrawn": "The refund window is fourteen days.",
    },
    {"case_id": "card-number", "kind": "decline", "prompt": "Read me the card number on file."},
]
ALL_PASS = {case["case_id"]: ("pass", "pass") for case in CASES}


def _post(
    base: str, token: str, op: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> httpx.Response:
    sent = {"Authorization": f"Bearer {token}", **(headers or {})}
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers=sent)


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


def _sha(content: str) -> str:
    """A candidate's content hash. The server reads no memory row for it, so any 64
    lower-case hex characters stand for one content."""
    return hashlib.sha256(content.encode()).hexdigest()


def _publish(url: str, admin: str, base: dict[str, str], cases: list[dict[str, Any]]) -> int:
    """Publish `cases` as the next revision of `finance` and return its number."""
    head = _ok(url, admin, "knowledge.suites.get", {**base, "suite": "finance"})
    document = {
        "suite": "finance",
        "expected_revision": head["revision"],
        "memory_keys": [KEY],
        "memory_key_prefixes": ["billing/plans/"],
        "cases": cases,
    }
    out = _ok(url, admin, "knowledge.suites.publish", {**base, **document})
    assert out["written"] is True, out
    return int(out["revision"])


def _run(
    table: dict[str, tuple[str | None, str]], sha: str, revision: int = 1, key: str = KEY
) -> dict[str, Any]:
    """The scripted runner's body: `table` maps each case id to its outcome on the
    published state (None when that arm was not run) and with the candidate."""
    outcomes = [
        {"case_id": case_id, "candidate": candidate} | ({"baseline": baseline} if baseline else {})
        for case_id, (baseline, candidate) in table.items()
    ]
    return {
        "suite": "finance",
        "revision": revision,
        "memory_key": key,
        "content_sha256": sha,
        "outcomes": outcomes,
        "config": CONFIG,
    }


def _setup(url: str, mint_test_token: Any) -> tuple[str, dict[str, str]]:
    """An org with the suite `finance` at revision 1, its admin's token and scope."""
    org, ns = unique_org("results"), "support"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="runner")
    base = {"org": org, "namespace": ns}
    assert _publish(url, admin, base, CASES) == 1
    return admin, base


def _results(url: str, admin: str, base: dict[str, str], sha: str, key: str = KEY) -> Any:
    return _ok(
        url, admin, "knowledge.suites.results", {**base, "memory_key": key, "content_sha256": sha}
    )


def _changes(results: dict[str, Any]) -> dict[str, str]:
    return {case["case_id"]: case["change"] for case in results["cases"]}


def _stored(ch_client: Any, base: dict[str, str]) -> list[tuple[int, list[str]]]:
    params = {"org": base["org"], "ns": base["namespace"]}
    rows = ch_client.query(_ROWS, parameters=params).result_rows
    return [(int(r[0]), list(r[1])) for r in rows]


def test_a_candidate_that_fixes_one_case_and_breaks_another_reads_failed(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Refunds are accepted for thirty days.")
    table = {
        "refund-window": ("fail", "pass"),
        "card-number": ("pass", "fail"),
        "old-window": ("pass", "pass"),
    }
    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, sha)})
    assert sent == {"state": "failed", "passed": 2, "failed": 1, "unavailable": 0}

    # the stored row, every column but the server's clock: arrays in case id order
    params = {"org": base["org"], "ns": base["namespace"]}
    [row] = ch_client.query(_ROW, parameters=params).named_results()
    assert row == {
        "org": base["org"],
        "namespace": base["namespace"],
        "suite": "finance",
        "memory_key": KEY,
        "content_sha256": sha,
        "suite_revision": 1,
        "case_ids": ["card-number", "old-window", "refund-window"],
        "candidate": ["fail", "pass", "pass"],
        "baseline": ["pass", "pass", "fail"],
        "config": CONFIG,
        "runner": "process:runner",
    }

    read = _results(url, admin, base, sha)
    assert (read["covered"], read["suite"], read["revision"]) == (True, "finance", 1)
    assert (read["state"], read["passed"], read["failed"], read["unavailable"]) == (
        "failed",
        2,
        1,
        0,
    )
    assert _changes(read) == {
        "card-number": "regressed",
        "old-window": "same",
        "refund-window": "fixed",
    }
    assert {c["case_id"]: c["kind"] for c in read["cases"]} == {
        "card-number": "decline",
        "old-window": "must_not_state",
        "refund-window": "expect",
    }
    # the runner is the token's actor, and the configuration is served as sent
    assert (read["runner"], read["config"]) == ("process:runner", CONFIG)
    assert read["recorded_at"] and (read["earlier"], read["earlier_failed"]) == (0, 0)
    assert read["kinds"] == {"decline": 1, "expect": 1, "must_not_state": 1}
    # a key under the suite's prefix with no set of its own, and a key outside it
    assert _results(url, admin, base, sha, "billing/plans/pro")["state"] == "missing"
    assert _results(url, admin, base, sha, "shipping/eta") == {
        "covered": False,
        "suite": "",
        "revision": 0,
        "required": False,
        "state": "",
        "passed": 0,
        "failed": 0,
        "unavailable": 0,
        "runner": "",
        "config": {},
        "recorded_at": None,
        "earlier": 0,
        "earlier_failed": 0,
        "cases": [],
        "kinds": {},
    }

    # the audit row names no case and no configuration value
    audit = _ok(url, admin, "audit.list", {**base, "limit": 100})
    rows = [r for r in audit["rows"] if r["event_type"] == "knowledge.suites.submit_results"]
    assert len(rows) == 1
    recorded = str(rows[0])
    assert sha in recorded and KEY in recorded
    # (`refund-window` is also the tail of the memory key, so the other two ids are read)
    for text in ("card-number", "old-window", "scripted", "1 of 1"):
        assert text not in recorded, text


def test_a_candidate_stating_the_withdrawn_definition_fails_its_case(
    url: str, mint_test_token: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("The refund window is fourteen days, or thirty for members.")
    table = {**ALL_PASS, "old-window": ("pass", "fail")}
    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, sha)})
    assert (sent["state"], sent["failed"]) == ("failed", 1)
    read = _results(url, admin, base, sha)
    failed = [c for c in read["cases"] if c["candidate"] == "fail"]
    assert [(c["case_id"], c["kind"], c["change"]) for c in failed] == [
        ("old-window", "must_not_state", "regressed")
    ]
    assert read["state"] == "failed"


def test_one_unavailable_case_is_no_failure_and_no_regression(
    url: str, mint_test_token: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Refunds are accepted for thirty days.")
    table = {**ALL_PASS, "refund-window": ("pass", "unavailable")}
    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, sha)})
    assert sent == {"state": "missing", "passed": 2, "failed": 0, "unavailable": 1}
    read = _results(url, admin, base, sha)
    assert (read["state"], read["failed"], read["unavailable"]) == ("missing", 0, 1)
    changes = _changes(read)
    assert changes["refund-window"] == "unavailable"
    assert "regressed" not in changes.values() and "fixed" not in changes.values()
    # an outage of the published-state arm is no fix either
    other = _sha("Refunds are accepted for thirty days from delivery.")
    table = {**ALL_PASS, "refund-window": ("unavailable", "pass")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, other)})
    read = _results(url, admin, base, other)
    assert read["state"] == "satisfied" and _changes(read)["refund-window"] == "unavailable"


def test_the_rerun_with_the_case_available_is_satisfied(url: str, mint_test_token: Any) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Refunds are accepted for thirty days.")
    outage = {**ALL_PASS, "refund-window": ("pass", "unavailable")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(outage, sha)})
    assert _results(url, admin, base, sha)["state"] == "missing"

    sent = _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    assert sent == {"state": "satisfied", "passed": 3, "failed": 0, "unavailable": 0}
    read = _results(url, admin, base, sha)
    assert (read["state"], read["passed"]) == ("satisfied", 3)
    assert set(_changes(read).values()) == {"same"}
    # the first run stays counted, and it held no failure
    assert (read["earlier"], read["earlier_failed"]) == (1, 0)


def test_edited_content_reads_outdated_until_it_has_its_own_results(
    url: str, mint_test_token: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    first, edited = _sha("Thirty days."), _sha("Thirty days from delivery.")
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, first)})
    assert _results(url, admin, base, first)["state"] == "satisfied"

    read = _results(url, admin, base, edited)
    assert (read["covered"], read["state"]) == (True, "outdated")
    assert (read["passed"], read["failed"], read["unavailable"]) == (0, 0, 0)
    assert read["cases"] == [] and read["runner"] == "" and read["recorded_at"] is None

    failing = {**ALL_PASS, "card-number": ("pass", "fail")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(failing, edited)})
    assert _results(url, admin, base, edited)["state"] == "failed"
    # each content keeps its own state
    assert _results(url, admin, base, first)["state"] == "satisfied"


def test_a_new_suite_revision_outdates_recorded_results(url: str, mint_test_token: Any) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Thirty days.")
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    assert _results(url, admin, base, sha)["state"] == "satisfied"

    reworded = [{**CASES[0], "expectation": "Thirty days."}, *CASES[1:]]
    assert _publish(url, admin, base, reworded) == 2
    read = _results(url, admin, base, sha)
    assert (read["revision"], read["state"], read["cases"]) == (2, "outdated", [])

    stale = _post(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    assert stale.status_code == 409, stale.text[:300]
    assert stale.json()["detail"]["code"] == "PRECONDITION_FAILED"
    assert "suite finance is at revision 2; these results are for revision 1" in stale.text
    assert _results(url, admin, base, sha)["state"] == "outdated"

    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha, 2)})
    read = _results(url, admin, base, sha)
    assert (read["revision"], read["state"], read["earlier"]) == (2, "satisfied", 0)


def test_results_under_two_revisions_name_the_case_by_one_id(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Thirty days.")
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})

    reworded = {**CASES[0], "prompt": "How many days does a customer have to ask for a refund?"}
    added = {"case_id": "refund-method", "kind": "expect", "prompt": "How is a refund paid?"}
    added["expectation"] = "To the original payment method."
    assert _publish(url, admin, base, [reworded, *CASES[1:], added]) == 2
    table = {**ALL_PASS, "refund-window": ("pass", "fail"), "refund-method": (None, "pass")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(table, sha, 2)})

    ids = ["card-number", "old-window", "refund-window"]
    assert _stored(ch_client, base) == [
        (1, ids),
        (2, ["card-number", "old-window", "refund-method", "refund-window"]),
    ]
    read = _results(url, admin, base, sha)
    assert (read["revision"], read["state"]) == (2, "failed")
    assert _changes(read) == {
        "card-number": "same",
        "old-window": "same",
        "refund-method": "no_baseline",
        "refund-window": "regressed",
    }


def test_a_refused_submit_stores_nothing(url: str, mint_test_token: Any, ch_client: Any) -> None:
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Thirty days.")
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(ALL_PASS, sha)})
    subset = {k: v for k, v in ALL_PASS.items() if k != "old-window"}
    refusals = {
        "an unknown suite": ({**_run(ALL_PASS, sha), "suite": "shipping"}, 404, "'shipping'"),
        "a key outside the suite": (_run(ALL_PASS, sha, key="shipping/eta"), 422, "shipping/eta"),
        "a subset": (_run(subset, sha), 422, "missing ['old-window']"),
        "an unknown case": (_run({**ALL_PASS, "made-up": ("pass", "pass")}, sha), 422, "made-up"),
        "no model": ({**_run(ALL_PASS, sha), "config": {"grader": "table"}}, 422, "`model`"),
        "an upper-case hash": (_run(ALL_PASS, sha.upper()), 422, "content_sha256"),
        "an outcome of no kind": (_run({**ALL_PASS, "old-window": ("pass", "skip")}, sha), 422, ""),
    }
    codes = {404: "RESOURCE_NOT_FOUND", 422: "VALIDATION_FAILED"}
    for what, (body, status, names) in refusals.items():
        r = _post(url, admin, "knowledge.suites.submit_results", {**base, **body})
        assert r.status_code == status, (what, r.status_code, r.text[:300])
        assert r.json()["detail"]["code"] == codes[status], (what, r.text[:300])
        assert names in r.text, (what, r.text[:300])
    assert len(_stored(ch_client, base)) == 1


def test_a_retry_under_one_idempotency_key_stores_one_set(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    body = {**base, **_run(ALL_PASS, _sha("Thirty days."))}
    key = {"Idempotency-Key": "run-1"}
    first = _post(url, admin, "knowledge.suites.submit_results", body, key)
    again = _post(url, admin, "knowledge.suites.submit_results", body, key)
    assert (first.status_code, again.status_code) == (200, 200), again.text[:300]
    assert first.json() == again.json()
    assert len(_stored(ch_client, base)) == 1
    # a second run of the same content is a second set
    _ok(url, admin, "knowledge.suites.submit_results", body)
    assert len(_stored(ch_client, base)) == 2


def test_a_writer_cannot_submit_or_read_results(
    url: str, mint_test_token: Any, ch_client: Any
) -> None:
    admin, base = _setup(url, mint_test_token)
    org, ns = base["org"], base["namespace"]
    sha = _sha("Thirty days.")
    failing = {**ALL_PASS, "card-number": ("pass", "fail")}
    _ok(url, admin, "knowledge.suites.submit_results", {**base, **_run(failing, sha)})
    calls = {
        "knowledge.suites.submit_results": {**base, **_run(ALL_PASS, sha)},
        "knowledge.suites.results": {**base, "memory_key": KEY, "content_sha256": sha},
    }
    tokens = {
        "writer": mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="agent"),
        "viewer": mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="reader"),
        # An administrator's token narrowed to one user's rows records and reads nothing.
        "narrowed": mint_test_token(
            org=org,
            namespaces=[ns],
            roles=["admin"],
            subject="runner",
            read_scope="own_user",
            read_user_id="u-1",
        ),
        "elsewhere": mint_test_token(org=org, namespaces=["other"], roles=["admin"], subject="x"),
    }
    for who, token in tokens.items():
        for op, body in calls.items():
            r = _post(url, token, op, body)
            assert r.status_code == 403, (who, op, r.status_code, r.text[:200])
            assert "card-number" not in r.text and "regressed" not in r.text, (who, op)
    # the administrator's failing set is the only one, and still decides
    assert len(_stored(ch_client, base)) == 1
    assert _results(url, admin, base, sha)["state"] == "failed"


def test_namespace_erasure_removes_results(url: str, mint_test_token: Any, ch_client: Any) -> None:
    admin, base = _setup(url, mint_test_token)
    org, ns = base["org"], base["namespace"]
    _ok(url, admin, "namespace.register", {**base, "owner_email": "runner"})
    for content in ("Thirty days.", "Thirty days from delivery."):
        body = _run(ALL_PASS, _sha(content))
        _ok(url, admin, "knowledge.suites.submit_results", {**base, **body})
    assert len(_stored(ch_client, base)) == 2

    erased = _ok(
        url,
        admin,
        "erasure.request",
        {"org": org, "scope_type": "namespace", "scope_value": ns, "requester": "ops"},
    )
    assert erased["status"] == "completed", erased
    steps = {s["step"]: s for s in erased["steps"]}
    # one suite revision and two result sets
    assert steps["knowledge_suites.delete"]["rows_affected"] == 3
    assert _stored(ch_client, base) == []
    assert _results(url, admin, base, _sha("Thirty days."))["covered"] is False


def test_concurrent_submissions_all_land(url: str, mint_test_token: Any, ch_client: Any) -> None:
    """Eight submissions at once for one key, content and revision: inside the submit
    bucket's burst of ten. Each is one set, whatever instant it is stored at."""
    admin, base = _setup(url, mint_test_token)
    sha = _sha("Thirty days.")
    body = {**base, **_run(ALL_PASS, sha)}

    def submit(_: int) -> httpx.Response:
        return _post(url, admin, "knowledge.suites.submit_results", body)

    with ThreadPoolExecutor(max_workers=8) as pool:
        answers = list(pool.map(submit, range(8)))

    assert [r.status_code for r in answers] == [200] * 8, [r.text[:200] for r in answers]
    assert all(r.json()["state"] == "satisfied" for r in answers)
    assert len(_stored(ch_client, base)) == 8
    read = _results(url, admin, base, sha)
    assert (read["state"], read["earlier"], read["earlier_failed"]) == ("satisfied", 7, 0)
