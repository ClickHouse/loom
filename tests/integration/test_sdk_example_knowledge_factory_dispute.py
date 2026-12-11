"""`knowledge_factory.py run --case dispute` against a live server, with the three tokens
of the default case: the result document over each transport, the cleanup, and twenty
retries of both definitions sent at once.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit
from tests.integration.test_sdk_example_knowledge_factory import OWN, TEAM, Setup, token
from tests.knowledge_factory_example import EXPECTED, comparable, load_example

pytestmark = pytest.mark.slow

CASE = "dispute"
DISPUTES = "memory.definitions.disputes"
STATES = ("suspected", "allowed", "reopened")
RETRIES = 20
# How long a retry is sent again while the server answers that it is busy.
BUSY_S = 120.0


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest.fixture(scope="module")
def case(example: ModuleType) -> dict[str, Any]:
    """The fixture's case, as the run loads it."""
    module = example.sibling(example.CASES[CASE].module)
    return dict(module.load_case(module.CASE_FOLDER))


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("knowledge-factory-dispute")


def without_mcp(result: dict[str, Any]) -> dict[str, Any]:
    """A result of a run over MCP without what the transport adds to it: the three
    checks, the session and the comparison of each stage, and the reach over MCP."""
    out = {**result, "transport": "http"}
    out["checks"] = [c for c in result["checks"] if not c["name"].startswith("mcp_")]
    added = ("mcp_session_id", "mcp_read_equals_http")
    out["stages"] = [{k: v for k, v in s.items() if k not in added} for s in result["stages"]]
    out["reach"] = {k: v for k, v in result["reach"].items() if k != "mcp"}
    return out


@pytest.mark.parametrize("transport", ["http", "mcp"])
async def test_the_dispute_case_passes_against_a_live_server(
    example: ModuleType,
    case: dict[str, Any],
    control_plane_url: str,
    results: Path,
    capsys: pytest.CaptureFixture[str],
    transport: str,
) -> None:
    path = results / f"{transport}.json"
    made = Setup(control_plane_url, path, case=CASE, options=("--transport", transport))
    await made.run(example)
    result = made.result
    assert made.code == 0, [check for check in result["checks"] if not check["passed"]]
    expected = json.loads((example.FIXTURE / EXPECTED[CASE]).read_text())["result"]
    over_mcp = transport == "mcp"
    assert comparable(without_mcp(result) if over_mcp else result, CASE) == expected
    assert (result["case"], result["qualified"], result["links"]) == (CASE, None, [])
    assert result["coverage"]["disputes"] == {
        "kind": "extension",
        "exercised": True,
        "gates_qualified": False,
    }
    # The name reads suspected, then allowed, then suspected again, and the run says so.
    stages = {stage["stage"]: stage for stage in result["stages"]}
    name = case["name"]
    listed = [stages[stage]["suspected"] for stage in ("dispute", "resolution", "reopen")]
    assert listed == [[name], [], [name]]
    said = capsys.readouterr().err.splitlines()
    for state in ("suspected; churned customer: alternatives", "allowed", "suspected"):
        assert f"  {name}: {state}" in said
    assert said[-1] == "case dispute: passed; qualified is read from a default run"

    # The exception is the reviewer's, as the server set it from the token.
    reader = {"namespace": made.team, "term": name}
    served = (await made.call("reporter", DISPUTES, **reader))["disputes"]
    assert [dispute["state"] for dispute in served] == ["suspected"]
    (exception,) = served[0]["exceptions"]
    assert (exception["allowed_by"], exception["current"]) == ("human:kf-reviewer", False)
    assert exception["reason"] == case["allow_reason"]
    # Both runs were served one revision of the published definition, and the allow
    # wrote no version of either row.
    before, after = (result["runs"][run]["revision"] for run in ("before_allow", "after_allow"))
    assert before["version"] == after["version"] == stages["setup"]["copy"]["version"]
    first = await made.call(
        "reviewer", "memory.get", agent="-", memory_key=case["claims"]["published"]["key"]
    )
    assert first["version_text"] == stages["setup"]["revision"]["version"]
    assert first["content_sha256"] == stages["resolution"]["exception"]["sha256"][0]

    if over_mcp:
        passed = made.checks()
        assert all(passed[f"mcp_read_equals_http_{state}"] for state in STATES)
        sessions = [stages[s]["mcp_session_id"] for s in ("dispute", "resolution", "reopen")]
        assert len(set(sessions)) == 3
        assert all(stages[s]["mcp_read_equals_http"] for s in ("dispute", "resolution", "reopen"))
        assert result["reach"]["mcp"]["operations"] == [
            {"op": DISPUTES, "tool": "loom_op", "answered": True}
        ]
    else:
        assert result["reach"] == {"role": "reporter"}
    assert (await made.cleanup(example))[0] == 0


async def test_cleanup_after_dispute_leaves_nothing(
    example: ModuleType, case: dict[str, Any], control_plane_url: str, results: Path
) -> None:
    made = await Setup(control_plane_url, results / "cleaned.json", case=CASE).run(example)
    assert made.code == 0, [check for check in made.result["checks"] if not check["passed"]]
    code, record = await made.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    assert [entry["namespace"] for entry in record["erasures"]] == [TEAM, OWN]

    # A platform administrator reads each erasure: completed, with no residue.
    made.keys["platform"] = token(
        made.org, "kf-platform-admin", [TEAM, OWN], "platform_admin", human=True
    )
    for entry in record["erasures"]:
        status = await made.call("platform", "erasure.status", erasure_id=entry["erasure_id"])
        assert (status["found"], status["status"], status["residue_count"]) == (
            True,
            "completed",
            0,
        ), entry["namespace"]
    # Nothing of the run is in either namespace: no definition, no dispute, no allowed
    # pair, no run and no other row saved for the whole namespace.
    keys = [claim["key"] for claim in case["claims"].values()]
    keys += [claim["key"] for claim in case["alternatives"]["claims"]]
    for key in keys:
        got = await made.call("reviewer", "memory.get", agent="-", memory_key=key)
        assert got["found"] is False, key
    read = await made.call("reviewer", DISPUTES, namespace=TEAM)
    assert (read["disputes"], read["compared"], read["skipped"]) == ([], 0, 0)
    assert (await made.call("reviewer", "conflicts.allowlist_list"))["rows"] == []
    for run in made.result["runs"].values():
        assert (await made.call("reviewer", "run.get", run_id=run["run_id"]))["found"] is False
    for role, namespace in (("reviewer", TEAM), ("reporter", OWN)):
        listed = await made.call(role, "memory.list", namespace=namespace, agent="-")
        assert listed["entries"] == [], namespace


# ---- stress ------------------------------------------------------------------------------


async def test_twenty_parallel_retries_of_both_writes_leave_one_dispute_of_two_claims(
    example: ModuleType,
    case: dict[str, Any],
    control_plane_url: str,
    results: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The run is stopped before `dispute`: both definitions are written and the first
    # is published.
    stages = example.CASES[CASE].stages
    cut = type(example.CASES[CASE])(
        example.CASES[CASE].line, stages[:2], example.CASES[CASE].module
    )
    monkeypatch.setitem(example.CASES, CASE, cut)
    made = await Setup(control_plane_url, results / "retries.json", case=CASE).run(example)
    assert made.code == 0, [check for check in made.result["checks"] if not check["passed"]]
    claims = [case["claims"]["published"], case["claims"]["second"]]
    reader = {"namespace": made.team, "term": case["name"]}

    def hashes(got: dict[str, Any]) -> dict[str, str]:
        (dispute,) = got["disputes"]
        return {claim["memory_key"]: claim["content_sha256"] for claim in dispute["claims"]}

    before = hashes(await made.call("reporter", DISPUTES, **reader))
    assert sorted(before) == sorted(claim["key"] for claim in claims)

    async def retry(claim: dict[str, Any]) -> httpx.Response:
        """One write of `claim` again, with the curator's token and no precondition. A
        refusal for the pace of the calls is waited out, and a 503 is sent again after
        the delay it states."""
        body = {"agent": "-", "memory_key": claim["key"], "memory_type": "definition"}
        loop = asyncio.get_running_loop()
        end = loop.time() + BUSY_S
        while True:
            got = await past_rate_limit(
                lambda: made.send("curator", "memory.set", value=claim["value"], **body)
            )
            if got.status_code != 503 or loop.time() >= end:
                return got
            detail = got.json().get("detail")
            stated = detail.get("retry_after_s") if isinstance(detail, dict) else None
            await asyncio.sleep(float(stated or 1))

    answers = await asyncio.gather(*(retry(claim) for _ in range(RETRIES) for claim in claims))
    assert [got.status_code for got in answers] == [200] * (2 * RETRIES)
    # One dispute of the name, of the two claims, each with the text it held.
    after = await made.call("reporter", DISPUTES, **reader)
    assert [dispute["state"] for dispute in after["disputes"]] == ["suspected"]
    assert hashes(after) == before
    listed = (await made.call("reviewer", "memory.definitions.list"))["definitions"]
    verdicts = {entry["memory_key"]: entry["verdict"] for entry in listed}
    assert verdicts == {claims[0]["key"]: "governed"}
    assert (await made.cleanup(example))[0] == 0
