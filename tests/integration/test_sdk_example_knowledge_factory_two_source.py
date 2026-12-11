"""`knowledge_factory.py run --case two-source` against a live server, with the three
tokens of the default case: the result document, the reader's reach through its grants
alone, and the cleanup of the collections the run created.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import json
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import pytest_asyncio

from tests.integration.test_sdk_example_knowledge_factory import OWN, TEAM, Setup, token
from tests.knowledge_factory_example import EXPECTED, comparable, load_example

pytestmark = pytest.mark.slow

CASE = "two-source"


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
    return tmp_path_factory.mktemp("knowledge-factory-two-source")


@pytest_asyncio.fixture(scope="module")
async def first(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run whose collections stay, for the reads."""
    return await Setup(control_plane_url, results / "first.json", case=CASE).run(example)


@pytest_asyncio.fixture(scope="module")
async def second(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run in another org, which the cleanup test then removes."""
    return await Setup(control_plane_url, results / "second.json", case=CASE).run(example)


async def test_the_two_source_setup_passes_against_a_live_server(
    example: ModuleType, case: dict[str, Any], first: Setup
) -> None:
    result = first.result
    assert first.code == 0, [check for check in result["checks"] if not check["passed"]]
    expected = json.loads((example.FIXTURE / EXPECTED[CASE]).read_text())
    assert comparable(result, CASE) == expected["result"]
    assert result["qualified"] is None and result["case"] == CASE
    run_id = result["run"]["id"]
    names = [collection["name"] for collection in case["collections"]]
    assert result["run"]["collections"] == [f"col-kf-{run_id}-{name}" for name in names]
    sources = result["stages"][1]["sources"]
    assert [source["namespace"] for source in sources] == result["run"]["collections"]

    # The third collection is outside the first question's audience, and the requester
    # reads its document.
    third, held = sources[2], case["collections"][2]
    assert third["name"] == held["name"] not in case["questions"][0]["audience"]
    named = {"namespace": third["namespace"], "source_uri": held["documents"][0]["source_uri"]}
    got = await first.call("reporter", "knowledge.get", **named)
    assert (got["found"], got["doc_id"]) == (True, third["doc_id"])
    assert got["content"] == held["documents"][0]["text"]

    # The reader reaches a collection through its grant alone: its token names none,
    # and the curator, whose token is as flat and holds no grant, is refused.
    grants = (await first.call("reviewer", "grants.list", namespace=third["namespace"]))["rows"]
    held_by = {(grant["subject"], grant["role"]) for grant in grants}
    assert held_by == {("kf-reviewer", "admin"), ("sa:kf-reporter", "viewer")}
    refused = await first.send("curator", "knowledge.get", **named)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT")
    # Every collection the reader lists is one of the run's, with the role its grant gives.
    listed = (await first.call("reporter", "collection.list"))["collections"]
    roles = {entry["namespace"]: entry["role"] for entry in listed if not entry["personal"]}
    assert roles == dict.fromkeys(result["run"]["collections"], "viewer")


async def test_cleanup_after_two_source_leaves_nothing(
    example: ModuleType, case: dict[str, Any], second: Setup
) -> None:
    assert second.code == 0, [check for check in second.result["checks"] if not check["passed"]]
    names = second.result["run"]["collections"]
    sources = second.result["stages"][1]["sources"]
    code, record = await second.cleanup(example)
    assert (code, record["cleanup"]) == (0, "completed")
    deleted = [entry for entry in record["erasures"] if entry.get("kind") == "collection"]
    assert [entry["namespace"] for entry in deleted] == names
    # The example's tokens do not read a collection's erasure: its residue stays unread.
    assert all((e["status"], e["residue_count"]) == ("completed", None) for e in deleted)
    erased = [entry for entry in record["erasures"] if "kind" not in entry]
    assert [entry["namespace"] for entry in erased] == [TEAM, OWN]
    assert all((e["status"], e["residue_count"]) == ("completed", 0) for e in erased)

    # The reviewer's list holds none of the run's names, and neither does the reader's.
    for role in ("reviewer", "reporter"):
        listed = (await second.call(role, "collection.list", limit=10_000))["collections"]
        assert not {entry["namespace"] for entry in listed} & set(names), role
    # An org administrator reads each collection's erasure: completed, with no residue.
    admin = token(second.org, "kf-org-admin", [TEAM], "org_admin", human=True)
    second.keys["org_admin"] = admin
    for entry in deleted:
        status = await second.call("org_admin", "erasure.status", erasure_id=entry["erasure_id"])
        # The scope of a collection's erasure names the collection among its namespaces.
        assert status["found"] is True and entry["namespace"] in status["scope_value"]
        assert (status["status"], status["residue_count"]) == ("completed", 0)
    # A deleted collection is reached by nobody: its creator's grant went with it.
    for source, held in zip(sources, case["collections"], strict=True):
        named = {"namespace": source["namespace"], "source_uri": held["documents"][0]["source_uri"]}
        for role in ("reviewer", "reporter"):
            gone = await second.send(role, "knowledge.get", **named)
            assert (gone.status_code, gone.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT")
    # No collection of the org carries the run's marker.
    every = (await second.call("org_admin", "collection.list", limit=10_000))["collections"]
    marker = second.result["run"]["marker"]
    assert not [entry["namespace"] for entry in every if marker in entry["description"]]

    remains = record["remains"]
    assert any(
        all(name in line for name in names) and "never used again" in line for line in remains
    )
    assert all(entry["erasure_id"] in remains[-1] for entry in record["erasures"])
    # A second cleanup sends no delete, and a deleted name is never created again.
    again, after = await second.cleanup(example)
    assert (again, after["erasures"]) == (0, record["erasures"])
    taken = await second.send("reviewer", "collection.create", namespace=names[0])
    assert (taken.status_code, taken.json()["detail"]["code"]) == (409, "COLLECTION_NAME_TAKEN")
