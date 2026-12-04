"""sdk/python/examples/knowledge_factory.py against a live server, with a person's token
and two service accounts' tokens the test mints: the result document, the reads a team
runs without the script, preflight against real authorization, and the cleanup.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.auth.jwt import mint_token
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org
from tests.integration._spawn import loom_server
from tests.knowledge_factory_example import comparable, load_example

pytestmark = pytest.mark.slow

SUBJECTS = {"reviewer": "kf-reviewer", "curator": "sa:kf-curator", "reporter": "sa:kf-reporter"}
TEAM, OWN = "kf-team", "kf-reporter"
ANOTHER_FORM = "Which accounts are active?"


def token(org: str, subject: str, namespaces: list[str], role: str, **claims: Any) -> str:
    """A flat token; a service account's unless `human` is given."""
    human = bool(claims.pop("human", False))
    return mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=[role],
        ttl_seconds=3600,
        is_service_account=not human,
        **claims,
    )


def read(path: Path) -> dict[str, Any]:
    return dict(json.loads(path.read_text()))


@dataclass
class Setup:
    """A fresh org with the two names and the three tokens of the guide, and what one
    command of the example left."""

    base: str
    path: Path
    org: str = ""
    keys: dict[str, str] = field(default_factory=dict)
    code: int = -1
    result: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.org = self.org or unique_org("kf")
        made = {
            "reviewer": token(self.org, SUBJECTS["reviewer"], [TEAM], "admin", human=True),
            "curator": token(self.org, SUBJECTS["curator"], [TEAM], "writer"),
            "reporter": token(self.org, SUBJECTS["reporter"], [TEAM, OWN], "writer"),
        }
        self.keys = {**made, **self.keys}

    def flags(self) -> list[str]:
        out = ["--result", str(self.path), "--base-url", self.base]
        for role, key in self.keys.items():
            out += [f"--{role}-api-key", key]
        return out

    async def run(self, example: ModuleType) -> Setup:
        names = ["--org", self.org, "--team-namespace", TEAM, "--reporter-namespace", OWN]
        self.code = await example.main(["run", *self.flags(), *names])
        self.result = read(self.path)
        return self

    async def cleanup(self, example: ModuleType) -> tuple[int, dict[str, Any]]:
        code = await example.main(["cleanup", *self.flags(), "--accept-org-cache-loss"])
        return code, read(self.path)

    async def send(self, who: str, op: str, /, **body: Any) -> httpx.Response:
        """One op with `who`'s token, in the team namespace unless the body names one."""
        identity = {"org": self.org, "namespace": TEAM, "agent": f"kf-{who}"}
        headers = {"Authorization": f"Bearer {self.keys[who]}"}
        async with httpx.AsyncClient(base_url=self.base, timeout=120, headers=headers) as client:
            return await client.post(f"/v1/{op}", json={**identity, **body})

    async def call(self, who: str, op: str, /, **body: Any) -> dict[str, Any]:
        got = await self.send(who, op, **body)
        assert got.status_code == 200, f"{op} as {who}: {got.status_code} {got.text}"
        return dict(got.json())

    async def absent(self, role: str, namespace: str) -> bool:
        return (await self.call(role, "namespace.get", namespace=namespace))["found"] is False

    def misses(self) -> set[tuple[str, str]]:
        return {(m["kind"], m["what"]) for m in self.result["stages"][0]["misses"]}

    def checks(self) -> dict[str, bool]:
        return {check["name"]: check["passed"] for check in self.result["checks"]}


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest.fixture(scope="module")
def expected(example: ModuleType) -> dict[str, Any]:
    return dict(json.loads((example.FIXTURE / "expected.json").read_text()))


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("knowledge-factory")


@pytest_asyncio.fixture(scope="module")
async def first(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run whose rows stay, for the reads."""
    return await Setup(control_plane_url, results / "first.json").run(example)


@pytest_asyncio.fixture(scope="module")
async def second(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run in another org, which `cleaned` then erases."""
    return await Setup(control_plane_url, results / "second.json").run(example)


@pytest_asyncio.fixture(scope="module")
async def cleaned(example: ModuleType, second: Setup) -> tuple[int, dict[str, Any]]:
    return await second.cleanup(example)


@pytest.fixture(scope="module")
def trace_log_url() -> Iterator[str]:
    with loom_server("kf-trace-log", {"LOOM_SEARCH_TRACE_LOG_ENABLED": "true"}) as url:
        yield url


@pytest_asyncio.fixture(scope="module")
async def traced(example: ModuleType, trace_log_url: str, results: Path) -> Setup:
    """A whole run on a server that records what a search returned to a run."""
    return await Setup(trace_log_url, results / "traced.json").run(example)


# ---- what the scenario rests on ---------------------------------------------------------


async def test_a_writer_writes_the_namespace_wide_definition_row(
    example: ModuleType, control_plane_url: str, tmp_path: Path
) -> None:
    held = Setup(control_plane_url, tmp_path / "unused.json")
    value = example.load_fixture()[0]["definition.json"]
    row = {"agent": "-", "memory_key": example.DEFINITION_KEY}
    wrote = await held.call(
        "curator",
        "memory.set",
        **row,
        memory_type="definition",
        value=value,
        if_match_sha256="absent",
    )
    assert wrote["status"] == "active"

    async def stored() -> dict[str, Any] | None:
        got = await held.call("curator", "memory.get", **row)
        return got if got.get("found") else None

    got = await eventually(stored, description="the definition row the writer wrote")
    assert got["value"] == value and got["content_sha256"] == wrote["content_sha256"]
    assert got["actor"] == f"process:{SUBJECTS['curator']}"
    # Writing it is not publishing it: that takes an admin.
    approval = {"approved_sha256": wrote["content_sha256"], "rationale": "The writer's own."}
    assert (await held.send("curator", "memory.promote", **row, **approval)).status_code == 403


async def test_a_candidate_replay_leaves_one_new_content_hash(
    example: ModuleType, control_plane_url: str, tmp_path: Path
) -> None:
    held = Setup(control_plane_url, tmp_path / "unused.json")
    fixture = example.load_fixture()[0]
    row = {"agent": "-", "memory_key": example.DEFINITION_KEY, "memory_type": "definition"}
    first = await held.call(
        "curator", "memory.set", **row, value=fixture["definition.json"], if_match_sha256="absent"
    )
    candidate = {**row, "value": fixture["curation.json"]["candidate"]}
    candidate["if_match_sha256"] = first["content_sha256"]
    body = {"org": held.org, "namespace": TEAM, **candidate}
    headers = {"Authorization": f"Bearer {held.keys['curator']}"}
    async with httpx.AsyncClient(base_url=held.base, timeout=120, headers=headers) as client:

        async def write(key: str) -> httpx.Response:
            return await client.post(
                "/v1/memory.set", json=body, headers={"Idempotency-Key": f"{held.org}-{key}"}
            )

        wrote, again = await write("candidate"), await write("candidate")
        assert wrote.status_code == again.status_code == 200, again.text
        assert again.headers.get("x-idempotent-replay") == "true"
        assert again.json()["content_sha256"] == wrote.json()["content_sha256"]
        # Under another key the same body is a new write against a revision that is gone.
        stale = await write("another")
    assert stale.status_code == 409, stale.text
    detail = stale.json()["detail"]
    assert detail["code"] == "PRECONDITION_FAILED"
    assert detail["current_sha256"] == wrote.json()["content_sha256"]

    async def hashes() -> set[str] | None:
        history = await held.call("curator", "memory.history", **row)
        found = {entry["content_sha256"] for entry in history["rows"]}
        return found if len(found) > 1 else None

    kept = await eventually(hashes, description="the candidate in the row's history")
    assert kept == {first["content_sha256"], wrote.json()["content_sha256"]}


async def test_a_writers_proposal_is_listed_and_not_served(
    example: ModuleType, control_plane_url: str, tmp_path: Path
) -> None:
    held = Setup(control_plane_url, tmp_path / "unused.json")
    personal = example.load_fixture()[0]["curation.json"]["personal_request"]
    row = {"agent": "kf-curator", "memory_key": example.PERSONAL_KEY}
    wrote = await held.call("curator", "memory.set", **row, value=personal, proposed=True)
    assert wrote["status"] == "proposed"

    async def listed() -> bool:
        proposals = (await held.call("reviewer", "memory.proposals"))["proposals"]
        return any(p["memory_key"] == example.PERSONAL_KEY for p in proposals)

    await eventually(listed, description="the proposal in the reviewer's list")

    async def readable() -> dict[str, Any] | None:
        got = await held.call("reporter", "memory.get", **row)
        return got if got.get("found") else None

    stored = await eventually(readable, description="the proposal as the reporter reads it")
    assert stored["status"] == "proposed"
    search = {**example.SEARCH, "query": personal["request"]}
    found = await held.call("reporter", "memory.search", **search)
    assert example.PERSONAL_KEY not in [hit["memory_key"] for hit in found["results"]]

    decision = {"memory_keys": [example.PERSONAL_KEY], "decision": "accept"}
    decision["approved_sha256"] = {example.PERSONAL_KEY: wrote["content_sha256"]}
    assert (await held.send("curator", "memory.proposal_decide", **decision)).status_code == 403
    rejected = await held.call(
        "reviewer",
        "memory.proposal_decide",
        memory_keys=[example.PERSONAL_KEY],
        decision="reject",
        reason="A personal request stays in its owner's namespace.",
    )
    assert rejected["decided"] == 1
    assert (await held.call("reviewer", "memory.get", **row))["status"] == "rejected"


# ---- the run ----------------------------------------------------------------------------


async def test_the_example_passes_against_a_live_server(
    first: Setup, expected: dict[str, Any]
) -> None:
    result = first.result
    assert first.code == 0, [check for check in result["checks"] if not check["passed"]]
    assert comparable(result) == expected["result"]
    assert result["qualified"] is False
    assert result["runs"]["run_2"]["report"] == expected["reports"]["week-2"]
    passed = first.checks()
    # Only an admin publishes, and the three refusals changed nothing.
    refused = ("curator_promote_refused", "reporter_promote_refused")
    assert all(passed[name] for name in (*refused, "curator_proposal_accept_refused"))
    assert passed["definitions_list_unchanged_by_refused_promotions"]
    # An approval names the text it approved.
    assert passed["stale_approval_refused_with_the_current_hash"]
    assert passed["reviewer_read_the_amended_text"] and passed["published_hash_is_the_amended_hash"]
    # Nothing unreviewed was served as governed.
    assert passed["window_no_hit_governed"] and passed["window_reporter_blocked"]
    assert result["observations"]["approved_definition_served_during_review"] is False
    # One request id per call the stages sent.
    for entry in result["stages"]:
        if entry["status"] == "passed":
            assert entry["request_ids"] and all(entry["request_ids"])


async def test_the_reads_of_the_guide_show_what_the_result_says(
    example: ModuleType, first: Setup
) -> None:
    runs, links = first.result["runs"], {link["name"]: link for link in first.result["links"]}
    used = [example.DEFINITION_KEY, example.PROCEDURE_KEY]
    definition = {"agent": "-", "memory_key": example.DEFINITION_KEY}
    amended = example.load_fixture()[0]["curation.json"]["amended"]

    failed = (await first.call("reporter", "run.get", run_id=runs["run_1"]["run_id"]))["run"]
    assert (failed["grade"], failed["memories_used"]) == ("fail", used)
    reflection = f"reflection:{runs['run_1']['run_id']}"
    problem = await first.call("reporter", "memory.get", memory_key=reflection)
    assert problem["value"]["evidence"] == [example.DEFINITION_KEY]

    source = await first.call("reporter", "memory.provenance", **definition)
    document = await first.call("curator", "knowledge.get", source_uri=example.SOURCE_URI)
    assert source["source_resource_id"] == document["doc_id"] == first.result["ids"]["doc_id"]
    assert document["revision"] == links["source_evidence"]["ref"]["revision"]

    row = await first.call("reviewer", "memory.get", **definition)
    published = links["published_revision"]["ref"]
    assert row["value"] == amended and row["actor"] == f"process:{SUBJECTS['curator']}"
    assert (row["version_text"], row["content_sha256"]) == (
        published["version"],
        published["sha256"],
    )
    lineage = await first.call("reviewer", "memory.lineage", **definition, scope="shared")
    review = links["review"]["ref"]
    assert lineage["promoted_by"] == f"human:{SUBJECTS['reviewer']}"
    assert lineage["promotion_event"] == review["promotion_event"]
    assert runs["run_1"]["run_id"] in lineage["rationale"]

    promoted = await first.call("reviewer", "audit.list", event_type="memory.promote")
    approval = [r for r in promoted["rows"] if r["request_id"] == review["audit_request_id"]]
    assert [r["actor"] for r in approval] == [SUBJECTS["reviewer"]]
    graded = await first.call("reviewer", "audit.list", event_type="run.grade")
    assert {r["actor"] for r in graded["rows"]} == {SUBJECTS["reviewer"]}

    search = {**example.SEARCH, "query": example.QUESTION}
    served = await first.call("reporter", "memory.search", **search)
    assert served["term_leg"] == "complete" and example.governed_definition(served) == amended
    listed = (await first.call("reviewer", "memory.definitions.list"))["definitions"]
    assert [d["verdict"] for d in listed if d["memory_key"] == example.DEFINITION_KEY] == [
        "governed"
    ]
    passed = (await first.call("reporter", "run.get", run_id=runs["run_2"]["run_id"]))["run"]
    assert (passed["grade"], passed["memories_used"]) == ("pass", used)


async def test_two_runs_in_two_orgs_give_the_same_result(first: Setup, second: Setup) -> None:
    assert first.org != second.org
    assert comparable(first.result) == comparable(second.result)
    ids = [setup.result["runs"]["run_2"]["run_id"] for setup in (first, second)]
    assert ids[0] != ids[1]


async def test_run_credit_counts_under_outcome_none(first: Setup, expected: dict[str, Any]) -> None:
    details = {check["name"]: check["detail"] for check in first.result["checks"]}
    for name, run in expected["runs"].items():
        credit = json.loads(details[f"{name}_credit_counts"])
        assert credit == run["credit"] and credit["harm_applied"] == 0


async def test_history_holds_one_content_hash_per_candidate(
    example: ModuleType, first: Setup
) -> None:
    history = await first.call(
        "reviewer", "memory.history", agent="-", memory_key=example.DEFINITION_KEY
    )
    stages = {entry["stage"]: entry for entry in first.result["stages"]}
    written = {stages[name]["revision"]["sha256"] for name in ("setup", "investigation")}
    written.add(stages["publication"]["revision"]["sha256"])
    assert len(written) == 3
    assert {entry["content_sha256"] for entry in history["rows"]} == written


async def test_term_forms_are_served_or_miss_silently(example: ModuleType, first: Setup) -> None:
    fixture = example.load_fixture()[0]
    amended = fixture["curation.json"]["amended"]

    async def searched(query: str) -> dict[str, Any]:
        return await first.call("reporter", "memory.search", **example.SEARCH, query=query)

    alias = f"How many {amended['aliases'][0]} signed in?"
    for query in (alias, example.QUESTION.upper()):
        found = await searched(query)
        assert found["term_leg"] == "complete", query
        assert example.governed_definition(found) == amended, query

    # Another form of the term is no error: the leg is complete and nothing is governed.
    missed = await searched(ANOTHER_FORM)
    assert missed["term_leg"] == "complete"
    assert not [hit for hit in missed["results"] if hit.get("governed")]
    blocked = example.weekly_report(
        example.governed_definition(missed),
        fixture["procedure.json"],
        fixture["curation.json"]["personal_request"],
        fixture["numbers/week-2.json"],
    )
    assert blocked == {"status": "blocked", "report": None}


async def test_harm_and_a_fail_grade_on_the_key_leave_the_governed_hit_first(
    example: ModuleType, first: Setup
) -> None:
    session = f"kf-extra-{first.org}"
    began = await first.call("reporter", "run.begin", session_id=session, goal="An extra run")
    closed = await first.call(
        "reporter",
        "run.complete",
        session_id=session,
        run_id=began["run_id"],
        status="completed",
        outcome="negative",
        memories_used=[example.DEFINITION_KEY],
    )
    assert closed["harm_applied"] == 1

    async def ended() -> bool:
        got = await first.call("reviewer", "run.get", run_id=began["run_id"])
        return got["run"]["status"] != "active"

    await eventually(ended, description="the closed run as the reviewer reads it")
    verdict = {"grade": "fail", "source": "fixture-grader", "reason": "An extra failed run."}
    graded = await first.call("reviewer", "run.grade", run_id=began["run_id"], **verdict)
    assert graded["graded"] == 1

    search = {**example.SEARCH, "query": example.QUESTION}
    found = await first.call("reporter", "memory.search", **search)
    amended = example.load_fixture()[0]["curation.json"]["amended"]
    assert found["results"][0]["governed"] is True
    assert example.governed_definition(found) == amended


async def test_returned_lists_labelled_reads_when_the_trace_log_is_on(
    example: ModuleType, first: Setup, traced: Setup, expected: dict[str, Any]
) -> None:
    # The suite's server answers one branch, and the example reports that branch.
    run_1 = first.result["runs"]["run_1"]
    got = await first.call("reviewer", "run.get", run_id=run_1["run_id"])
    assert run_1["returned"] == example.evidence_of(got, None)["returned"]

    # A server with the trace log on records the search each run labelled.
    assert traced.code == 0, [c for c in traced.result["checks"] if not c["passed"]]
    recorded = copy.deepcopy(traced.result)
    for run in recorded["runs"].values():
        returned = run.pop("returned")
        assert returned["state"] == "recorded" and returned["count"] == len(returned["keys"])
        assert example.DEFINITION_KEY in returned["keys"]
        assert run["client_reported"]["keys"] == [example.DEFINITION_KEY, example.PROCEDURE_KEY]
    want = copy.deepcopy(expected["result"])
    for run in want["runs"].values():
        assert run.pop("returned") == {"state": "not_recorded"}
    assert comparable(recorded) == want


# ---- preflight --------------------------------------------------------------------------


async def test_preflight_against_real_authorization(
    example: ModuleType, control_plane_url: str, tmp_path: Path
) -> None:
    def fresh(name: str, **curator: Any) -> Setup:
        """A setup of its own org; `curator` replaces the curator's role or claims."""
        held = Setup(control_plane_url, tmp_path / f"{name}.json")
        if curator:
            role = curator.pop("role", "writer")
            held.keys["curator"] = token(held.org, SUBJECTS["curator"], [TEAM], role, **curator)
        return held

    # A curator that could publish.
    admin = await fresh("admin", role="admin").run(example)
    assert ("token", "curator") in admin.misses()
    assert await admin.absent("reviewer", TEAM) and await admin.absent("reporter", OWN)

    # A scoped token: its claims do not say what it may do in the team namespace.
    scoped = fresh("scoped", ns_roles={TEAM: "writer", "elsewhere": "admin"})
    await scoped.run(example)
    named = [m for m in scoped.result["stages"][0]["misses"] if "scoped token" in m["detail"]]
    assert [(m["kind"], m["what"]) for m in named] == [("token", "curator")]
    assert await scoped.absent("reviewer", TEAM)
    listed = await scoped.send("curator", "erasure.list")
    assert listed.status_code == 400 and listed.json()["detail"]["code"] == "IDENTITY_INCOMPLETE"

    # A team namespace that exists.
    exists = fresh("exists")
    about = {"owner_email": example.OWNER, "kind": "memory", "tags": [], "description": "Taken"}
    await exists.call("reviewer", "namespace.register", **about)
    await exists.run(example)
    assert ("namespace", TEAM) in exists.misses()

    # A grant that gives the curator admin on a team namespace that does not exist yet.
    granted = fresh("grant")
    await granted.call("reviewer", "grants.create", subject=SUBJECTS["curator"], role="admin")
    await granted.run(example)
    assert ("grant", TEAM) in granted.misses()
    assert await granted.absent("reviewer", TEAM)

    for held in (admin, scoped, exists, granted):
        # Each is the operator's to fix, and none sent a refusal probe or a write op.
        assert (held.code, held.result["status"]) == (3, "not_ready"), held.path.name
        assert [check["name"] for check in held.result["checks"]] == ["preflight_found_no_miss"]
        assert held.result["stages"][1]["status"] == "not_run"


async def test_a_reporter_namespace_that_holds_a_row_ends_not_ready_before_any_write(
    example: ModuleType, control_plane_url: str, tmp_path: Path
) -> None:
    held = Setup(control_plane_url, tmp_path / "in-use.json")
    # A row under the reporter's name that preflight cannot see: another subject's grant.
    held.keys["owner"] = token(held.org, "kf-someone", [OWN], "admin", human=True)
    await held.call("owner", "grants.create", namespace=OWN, subject="kf-reader", role="viewer")
    del held.keys["owner"]

    await held.run(example)
    assert (held.code, held.result["status"]) == (3, "not_ready")
    preflight, setup = held.result["stages"][:2]
    assert preflight["status"] == "passed" and setup["status"] == "not_ready"
    assert "choose a new suffix" in setup["detail"] and setup["request_id"]
    assert await held.absent("reviewer", TEAM) and await held.absent("reporter", OWN)

    # Nothing was written, so there is nothing to erase.
    code, record = await held.cleanup(example)
    assert (code, record["cleanup"], record["erasures"]) == (0, "completed", [])


# ---- cleanup ----------------------------------------------------------------------------


async def test_cleanup_erases_marked_namespaces_and_lists_what_remains(
    example: ModuleType, second: Setup, cleaned: tuple[int, dict[str, Any]]
) -> None:
    code, record = cleaned
    assert (code, record["cleanup"]) == (0, "completed")
    assert [e["namespace"] for e in record["erasures"]] == [TEAM, OWN]
    assert all((e["status"], e["residue_count"]) == ("completed", 0) for e in record["erasures"])
    # The cleanup keeps the run's own record.
    assert record["status"] == "passed" and record["checks"] == second.result["checks"]

    definition = {"agent": "-", "memory_key": example.DEFINITION_KEY}
    assert (await second.call("reviewer", "memory.get", **definition))["found"] is False
    personal = {"namespace": OWN, "memory_key": example.PERSONAL_KEY}
    assert (await second.call("reporter", "memory.get", **personal))["found"] is False

    # What an erasure keeps: the names, the audit rows and the ledger.
    assert not await second.absent("reviewer", TEAM) and not await second.absent("reporter", OWN)
    promoted = await second.call("reviewer", "audit.list", event_type="memory.promote")
    review = next(link for link in second.result["links"] if link["name"] == "review")
    assert review["ref"]["audit_request_id"] in [row["request_id"] for row in promoted["rows"]]
    remains = record["remains"]
    assert len(remains) == 5 and f"{TEAM}, {OWN}" in remains[0]
    assert all(e["erasure_id"] in remains[-1] for e in record["erasures"])


async def test_the_reporter_erases_its_own_namespace_on_its_registration_grant(
    second: Setup, cleaned: tuple[int, dict[str, Any]]
) -> None:
    erased = next(e for e in cleaned[1]["erasures"] if e["namespace"] == OWN)
    # The reporter's token names `writer`; the grant its registration wrote is `admin`.
    grants = (await second.call("reporter", "grants.list", namespace=OWN))["rows"]
    assert [(g["subject"], g["role"]) for g in grants] == [(SUBJECTS["reporter"], "admin")]
    receipt = {"namespace": OWN, "erasure_id": erased["erasure_id"]}
    status = await second.call("reporter", "erasure.status", **receipt)
    assert (status["status"], status["residue_count"]) == ("completed", 0)
    # Its grant does not reach the team namespace.
    request = {"scope_type": "namespace", "scope_value": TEAM, "requester": SUBJECTS["reporter"]}
    assert (await second.send("reporter", "erasure.request", **request)).status_code == 403


async def test_a_second_cleanup_sends_no_erasure(
    example: ModuleType,
    second: Setup,
    cleaned: tuple[int, dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[str] = []
    send = httpx.AsyncClient.send

    async def recorded(self: httpx.AsyncClient, request: httpx.Request, **more: Any) -> Any:
        sent.append(request.url.path)
        return await send(self, request, **more)

    monkeypatch.setattr(httpx.AsyncClient, "send", recorded)
    code, record = await second.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    assert record["erasures"] == cleaned[1]["erasures"]
    assert set(sent) == {"/v1/erasure.status"}


async def test_a_second_run_with_spent_names_is_not_ready(
    example: ModuleType, second: Setup, cleaned: tuple[int, dict[str, Any]], tmp_path: Path
) -> None:
    again = Setup(second.base, tmp_path / "again.json", second.org, dict(second.keys))
    await again.run(example)
    assert (again.code, again.result["status"]) == (3, "not_ready")
    assert again.misses() == {("namespace", TEAM), ("grant", TEAM), ("grant", OWN)}
    assert again.result["stages"][1]["status"] == "not_run"


async def test_cleanup_after_a_stop_between_the_two_registrations(
    example: ModuleType, control_plane_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register = example.Factory.register

    async def stopped(self: Any, role: str, namespace: str) -> Any:
        if role == example.REVIEWER:
            raise example.Stop("failed", "stopped by the test")
        return await register(self, role, namespace)

    monkeypatch.setattr(example.Factory, "register", stopped)
    held = await Setup(control_plane_url, tmp_path / "partial.json").run(example)
    assert held.code == 1 and held.result["stages"][1]["detail"] == "stopped by the test"
    assert await held.absent("reviewer", TEAM) and not await held.absent("reporter", OWN)

    code, record = await held.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    assert [e["namespace"] for e in record["erasures"]] == [OWN]
    assert await held.absent("reviewer", TEAM)
