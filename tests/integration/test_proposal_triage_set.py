"""A labelled set of pending proposals (`tests/fixtures/proposal_triage_set.json`), decided
over HTTP with no model, the way a script decides a queue: list the proposals, read each
chosen text whole, decide with the hashes of those reads.

Each case is one key, the writes that put it in the queue, and the code its decision
answers: on the first call, on the same call sent again, and after a correction. The set
runs as batches, one `memory.proposal_decide` per reviewer and decision, and one key per
call. It counts calls and undecided keys. It does not measure a reviewer's time.

Skips without LOOM_BASE_URL (tests/integration/conftest.py). The server may run under
either storage authority.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.auth.jwt import mint_token
from server.settings import settings
from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org

SET: dict[str, Any] = json.loads(
    Path(__file__).parents[1].joinpath("fixtures", "proposal_triage_set.json").read_text("utf-8")
)
_AGENT = "release-bot"
# The one case of a suite a `require` step publishes.
_CASE = {
    "case_id": "window-stated",
    "kind": "expect",
    "prompt": "How long after delivery is a refund accepted?",
    "expectation": "For 30 days after delivery.",
}
# Where a case is labelled: the first call, the same call again, and the same call after
# the correction.
_LABELS = ("code", "replayed", "corrected")

Row = tuple[str, str]  # (memory_key, agent): one identity's row under a key


def _cases() -> list[dict[str, Any]]:
    """The cases this server can hold. A proposal with no recorded proposer is written
    with no token, which a server that requires one refuses."""
    return [
        case
        for case in SET["cases"]
        if not (settings.auth_required and any(s.get("as") == "nobody" for s in case["seed"]))
    ]


def _labelled(cases: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """What the fixture says each key answers."""
    return {
        case["key"]: {
            "http": case.get("http", 200),
            **{at: case[at] for at in _LABELS if at in case},
        }
        for case in cases
    }


@dataclass
class _Route:
    """One run of the set: what each key answered and what the run cost."""

    name: str
    # The list, read and decide calls of the plan and the first decision.
    calls: Counter[str] = field(default_factory=Counter)
    # Each decide call of the first decision: who, which decision, keys decided, keys sent.
    decides: list[tuple[str, str, int, int]] = field(default_factory=list)
    answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The pending proposals each key holds when the run ends.
    pending: Counter[str] = field(default_factory=Counter)

    @property
    def decided(self) -> int:
        return sum(done for _, _, done, _ in self.decides)


class _Queue:
    """A fresh org and namespace that holds the set, a token for each of its people, and
    the pending rows its writes leave."""

    def __init__(self, http: httpx.Client) -> None:
        self.http = http
        self.org = unique_org("triage-set")
        self.scope = {"org": self.org, "namespace": "facts"}
        self.tokens = {
            name: ""
            if who is None
            else mint_token(
                subject=who["subject"],
                org=self.org,
                namespaces=[self.scope["namespace"]],
                roles=[who["role"]],
                ttl_seconds=600,
                is_service_account=not who["human"],
            )
            for name, who in SET["people"].items()
        }
        # Each pending row with its id and the hash the list serves for it.
        self.rows: dict[Row, tuple[str, str]] = {}

    def post(self, op: str, body: dict[str, Any], who: str) -> httpx.Response:
        token = self.tokens[who]
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.http.post(f"/v1/{op}", json=body, headers=headers)

    def call(self, op: str, body: dict[str, Any], who: str) -> dict[str, Any]:
        r = self.post(op, body, who)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        answer: dict[str, Any] = r.json()
        return answer

    def write(self, key: str, step: dict[str, Any]) -> None:
        """One write of a case: a proposal of its key, a fact under another key, the
        deletion of a key, or a required suite that covers its key."""
        who, agent = step.get("as", "writer"), step.get("agent", _AGENT)
        identity = {**self.scope, "agent": agent}
        if "delete" in step:
            gone = self.call("memory.delete", {**identity, "memory_key": step["delete"]}, who)
            assert gone["tombstoned"], (step, gone)
            self.rows.pop((step["delete"], agent), None)
        elif "set" in step:
            body = {**identity, "memory_key": step["key"], "value": step["set"]}
            assert self.call("memory.set", body, who)["status"] == "active", step
        elif "require" in step:
            covers = {"memory_keys": [key], "memory_key_prefixes": [], "cases": [_CASE]}
            suite = {"suite": step["require"], "expected_revision": 0, **covers}
            body = {**self.scope, **suite, "required": True}
            assert self.call("knowledge.suites.publish", body, who)["required"], step
        else:
            high = step.get("sensitivity") == "high"
            body = {**identity, "memory_key": key, "value": step["propose"], "proposed": True}
            wrote = self.call(
                "memory.set", {**body, **({"sensitivity": "high"} if high else {})}, who
            )
            assert wrote["status"] == "proposed", (step, wrote)
            # The list serves no hash for a high row.
            self.rows[(key, agent)] = (wrote["memory_id"], "" if high else wrote["content_sha256"])

    def pending(self, keys: list[str] | None = None) -> dict[Row, dict[str, Any]]:
        """The pending proposals, all of them or those under `keys`, once the list holds
        as many rows a key as the writes left, then checked row by row. The list reads
        ClickHouse, where a write under the Postgres authority is published after it
        answers, so it is asked until the rows are there; a caller counts one call."""
        mine = {at: row for at, row in self.rows.items() if keys is None or at[0] in keys}
        want = Counter(key for key, _ in mine)

        def _listed() -> tuple[dict[Row, dict[str, Any]]] | None:
            body = {**self.scope, "limit": 500, **({"memory_keys": keys} if keys else {})}
            rows = self.call("memory.proposals", body, "reviewer")["proposals"]
            got = {(p["memory_key"], p["agent"]): p for p in rows}
            return (got,) if Counter(key for key, _ in got) == want else None

        (rows,) = wait_until(_listed, max_wait=15, description=f"the list to hold {dict(want)}")
        assert {at: (p["memory_id"], p["content_sha256"]) for at, p in rows.items()} == mine
        return rows

    def decide(
        self, cases: list[dict[str, Any]], sent: dict[str, str]
    ) -> tuple[int, dict[str, Any]]:
        """One `memory.proposal_decide` for `cases`, which share a reviewer and a
        decision: the status of the call and the code each key answered. A call refused
        whole answers its error's code for every key. A key is decided exactly when it
        answers no code, and its row then holds the status of the decision."""
        keys = [case["key"] for case in cases]
        body = {
            **self.scope,
            "memory_keys": keys,
            "decision": cases[0]["decision"],
            # A key whose read served no hash is sent without one.
            "approved_sha256": {key: sent[key] for key in keys if sent[key]},
        }
        r = self.post("memory.proposal_decide", body, cases[0]["by"])
        if r.status_code != 200:
            return r.status_code, dict.fromkeys(keys, r.json()["detail"]["code"])
        results = r.json()["results"]
        assert [result["memory_key"] for result in results] == keys, results
        assert r.json()["decided"] == sum(result["decided"] for result in results), r.text
        landed = {"accept": "active", "reject": "rejected"}[cases[0]["decision"]]
        for result in results:
            assert result["decided"] == (not result["code"]), result
            assert not result["decided"] or result["status"] == landed, result
        return 200, {result["memory_key"]: result["code"] for result in results}


def _chosen(plan: dict[Row, dict[str, Any]], key: str, agent: str = "") -> Row:
    """The row of `key` the plan chose: `agent`'s, else the key's first."""
    return (key, agent) if agent else min(at for at in plan if at[0] == key)


def _grouped(cases: list[dict[str, Any]], one_key: bool) -> list[list[dict[str, Any]]]:
    """The cases of each decide call: every key alone, or the keys one reviewer decides
    one way together."""
    if one_key:
        return [[case] for case in cases]
    calls: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for case in cases:
        calls.setdefault((case["by"], case["decision"]), []).append(case)
    return list(calls.values())


def _run(queue: _Queue, *, one_key: bool) -> _Route:
    """Decide the set once: write it, plan, apply, send every call again, correct, and
    send the corrected keys' calls once more."""
    route = _Route("one key per call" if one_key else "batch")
    cases = _cases()
    for case in cases:
        for step in case["seed"]:
            queue.write(case["key"], step)

    # The plan: the list, whole or one key at a time, then a full read of each text an
    # acceptance or a high row needs.
    plan: dict[Row, dict[str, Any]] = {}
    for keys in [[case["key"]] for case in cases] if one_key else [None]:
        plan.update(queue.pending(keys))
        route.calls["list"] += 1
    sent: dict[str, str] = {}
    for case in cases:
        key, how = case["key"], case["hash"]
        if how == "read":
            row = plan[_chosen(plan, key, case.get("row", ""))]
            read = queue.call(
                "memory.get_by_id", {"org": queue.org, "memory_id": row["memory_id"]}, case["by"]
            )
            assert read["found"], read
            route.calls["read"] += 1
            sent[key] = read["content_sha256"]
        elif how == "listed":
            sent[key] = plan[_chosen(plan, key, case.get("row", ""))]["content_sha256"]
        else:
            sent[key] = plan[_chosen(plan, how["of"])]["content_sha256"]

    for case in cases:
        for step in case.get("after_plan", []):
            queue.write(case["key"], step)

    calls = _grouped(cases, one_key)
    for of_call in calls:
        status, codes = queue.decide(of_call, sent)
        route.calls["decide"] += 1
        decided = [case for case in of_call if status == 200 and not codes[case["key"]]]
        route.decides.append((of_call[0]["by"], of_call[0]["decision"], len(decided), len(of_call)))
        for case in of_call:
            route.answers[case["key"]] = {"http": status, "code": codes[case["key"]]}
        for case in decided:
            del queue.rows[_chosen(plan, case["key"], case.get("row", ""))]

    for of_call in calls:
        _, codes = queue.decide(of_call, sent)
        for case in of_call:
            route.answers[case["key"]]["replayed"] = codes[case["key"]]

    corrected = [case for case in cases if "correction" in case]
    for case in corrected:
        for step in case["correction"]:
            queue.write(case["key"], step)
    for of_call in _grouped(corrected, one_key):
        _, codes = queue.decide(of_call, sent)
        for case in of_call:
            route.answers[case["key"]]["corrected"] = codes[case["key"]]

    # What is left pending holds the text of its last write, row by row.
    route.pending = Counter(key for key, _ in queue.pending())
    return route


@pytest.fixture(scope="module")
def routes(control_plane_url: str) -> dict[str, _Route]:
    """The set decided twice, each time in a fresh org: as batches, and one key per call."""
    with httpx.Client(base_url=control_plane_url, timeout=120) as http:
        return {
            "batch": _run(_Queue(http), one_key=False),
            "alone": _run(_Queue(http), one_key=True),
        }


def _outcomes(route: _Route) -> str:
    """The keys each decide call of `route` decided, its undecided keys by code, and the
    cases of the set this server cannot hold."""
    undecided = Counter(answer["code"] for answer in route.answers.values() if answer["code"])
    ran = {case["key"] for case in _cases()}
    return "\n".join(
        [
            "",
            f"proposal triage set, {route.name}: {route.decided} of {len(route.answers)} keys "
            f"decided in {route.calls['decide']} decide calls",
            *(
                f"  {who} {decision}: {done} of {sent} keys decided"
                for who, decision, done, sent in route.decides
            ),
            "  undecided keys by code: "
            + ", ".join(f"{code} {n}" for code, n in sorted(undecided.items())),
            *(
                f"  not run: {case['key']} ({case['code']}). Its proposal is written with no "
                "token and this server requires one; run the set against a server with "
                "LOOM_AUTH_REQUIRED=false"
                for case in SET["cases"]
                if case["key"] not in ran
            ),
        ]
    )


def _costs(*routes: _Route) -> str:
    """The calls each route made for the plan and the first decision."""
    return "\n".join(
        [
            "",
            "proposal triage set: calls and undecided keys are counted; a reviewer's time is "
            "not measured",
            f"  {'route':<18}{'calls':>6}{'list':>6}{'read':>6}{'decide':>8}{'decided keys':>14}",
            *(
                f"  {route.name:<18}{route.calls.total():>6}{route.calls['list']:>6}"
                f"{route.calls['read']:>6}{route.calls['decide']:>8}{route.decided:>14}"
                for route in routes
            ),
        ]
    )


def test_every_case_answers_its_code(
    routes: dict[str, _Route], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a case's code differs from its label on the first call, on the call
    sent again or after its correction, when a key answers one code in a batch and
    another alone, or when an undecided key is not left pending."""
    cases = _cases()
    with capsys.disabled():
        print(_outcomes(routes["batch"]))
    for route in routes.values():
        assert route.answers == _labelled(cases), route.name
        left = Counter({case["key"]: case["pending"] for case in cases if case["pending"]})
        assert route.pending == left, route.name


def test_a_batch_costs_fewer_calls_than_one_key_per_call(
    routes: dict[str, _Route], capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the batch route needs as many calls as one key per call."""
    batch, alone = routes["batch"], routes["alone"]
    with capsys.disabled():
        print(_costs(batch, alone))
    # Both routes decide the same keys, and one key per call sends a decide call a key.
    assert alone.decided == batch.decided
    assert alone.calls["decide"] == len(alone.answers)
    assert batch.calls["decide"] < alone.calls["decide"]
    assert batch.calls.total() < alone.calls.total()
