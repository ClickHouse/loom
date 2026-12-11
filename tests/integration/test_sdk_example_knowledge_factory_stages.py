"""`knowledge_factory.py run --stage NAME` against a live server, one case per opt-in
stage of the default loop: the stage's entry and checks, the default stages beside it,
and the cleanup; then, for the stewardship stage, two reviews of the item sent at once,
and for the skill stage, ten runs that fetch the published skill at once.

Skips without LOOM_BASE_URL."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.integration._eventually import eventually
from tests.integration._resources import past_rate_limit
from tests.integration.test_sdk_example_knowledge_factory import Setup
from tests.knowledge_factory_example import OVERLAYS, comparable, load_example, overlaid

pytestmark = pytest.mark.slow

FLAG = "--stage "
# Each opt-in stage of the default loop that has an expected result of its own.
STAGES = sorted(flag.removeprefix(FLAG) for flag in OVERLAYS["correction"] if flag.startswith(FLAG))
DEFINITION = "definition/active-account"
TARGET = {"target_kind": "memory", "target_key": DEFINITION, "agent": "-"}
# How long a review is sent again while the server answers that it is busy.
BUSY_S = 60.0
# The runs that fetch the published skill at once, inside the rate bucket of a read.
FETCHING_RUNS = 10


@pytest.fixture(scope="module")
def example() -> ModuleType:
    return load_example()


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("knowledge-factory-stages")


def selecting(base: str, path: Path, name: str) -> Setup:
    return Setup(base, path, options=("--stage", name))


@pytest.mark.parametrize("name", STAGES)
async def test_the_stage_passes_against_a_live_server(
    example: ModuleType, control_plane_url: str, results: Path, name: str
) -> None:
    setup = await selecting(control_plane_url, results / f"{name}.json", name).run(example)
    result = setup.result
    assert setup.code == 0, [check for check in result["checks"] if not check["passed"]]
    opt_in = [stage for stage, _, _ in example.CASES[example.DEFAULT_CASE].opt_in]
    assert STAGES == sorted(opt_in)
    expected = json.loads((example.FIXTURE / "expected.json").read_text())["result"]
    file_name = OVERLAYS[example.DEFAULT_CASE][FLAG + name]
    over = json.loads((example.FIXTURE / file_name).read_text())["result"]
    # The stage's entry and checks are the stage's expected file, and every stage of
    # the default loop reads as in a run without the flag.
    assert comparable(result) == overlaid(expected, over)
    assert result["stages_selected"] == [name]
    assert [entry["stage"] for entry in result["stages"]] == [*example.STAGES, name]
    assert result["stages"][-1]["status"] == "passed"
    code, cleaned = await setup.cleanup(example)
    assert code == 0 and cleaned["cleanup"] == "completed", cleaned["erasures"]


@pytest_asyncio.fixture(scope="module")
async def reviewed(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run with the stewardship stage, whose rows stay for the reviews."""
    return await selecting(control_plane_url, results / "reviewed.json", "stewardship").run(example)


async def review(setup: Setup, sha256: str) -> dict[str, Any]:
    """One confirmed review of the definition by the reviewer; the item's last review as
    the answer holds it. A call the server answers 503 with a wait is sent again after
    that wait, as a client does."""
    body = {**TARGET, "result": "confirmed", "if_match_sha256": sha256}
    deadline = time.monotonic() + BUSY_S
    while True:
        got = await past_rate_limit(lambda: setup.send("reviewer", "stewardship.review", **body))
        if got.status_code == 200:
            return dict(got.json()["item"]["last_review"])
        detail = got.json().get("detail") or {}
        busy = got.status_code == 503 and "retry_after_s" in detail
        assert busy and time.monotonic() < deadline, f"{got.status_code} {got.text}"
        await asyncio.sleep(float(detail["retry_after_s"]))


async def test_two_reviews_sent_at_once_leave_one_live_review(reviewed: Setup) -> None:
    assert reviewed.code == 0, [c for c in reviewed.result["checks"] if not c["passed"]]
    row = await reviewed.call("reviewer", "memory.get", agent="-", memory_key=DEFINITION)
    sha256 = row["content_sha256"]
    before = await reviewed.call("reviewer", "stewardship.get", **TARGET)
    first = before["item"]["last_review"]
    answers = await asyncio.gather(review(reviewed, sha256), review(reviewed, sha256))

    def at(found: dict[str, Any]) -> datetime:
        # The date and not its text: a stamp on a whole second is written without a
        # fraction, and as text it sorts after a later stamp of the same second.
        return datetime.fromisoformat(found["reviewed_at"])

    later = max(answers, key=at)
    assert all(found["result"] == "confirmed" for found in answers)
    assert all(at(found) > at(first) for found in answers)

    def listed(got: dict[str, Any], review: dict[str, Any]) -> list[dict[str, Any]]:
        return [found for found in got["reviews"] if {**found, **review} == found]

    async def both_listed() -> dict[str, Any] | None:
        got = await reviewed.call("reviewer", "stewardship.get", **TARGET)
        return got if all(listed(got, found) for found in answers) else None

    # Neither review is lost: each answer's review is listed, of the current content,
    # beside the one the stage recorded.
    got = await eventually(both_listed, description="both reviews listed")
    for found in (first, *answers):
        held = listed(got, found)
        assert held and all(row["of_current_content"] for row in held)
    # One live review: the item's last review is the later of the two, and it is current.
    item = got["item"]
    assert item["state"] == "current" and item["last_review"] == later
    assert got["reviews"][0] == {**later, "of_current_content": True}
    # The reviews changed no text: the row holds the hash that was reviewed.
    after = await reviewed.call("reporter", "memory.get", agent="-", memory_key=DEFINITION)
    assert after["content_sha256"] == sha256


@pytest_asyncio.fixture(scope="module")
async def published(example: ModuleType, control_plane_url: str, results: Path) -> Setup:
    """A whole run with the skill stage, whose skill stays published for the fetches."""
    return await selecting(control_plane_url, results / "published.json", "skill").run(example)


async def begun(setup: Setup, number: int) -> str:
    """The id of a run the reader opens, the `number`-th of the fetching runs."""
    session = f"kf-{setup.result['run']['id']}-skill-at-once-{number}"
    opened = {"session_id": session, "goal": "Fetch the published skill"}
    began = await past_rate_limit(lambda: setup.send("reporter", "run.begin", **opened))
    assert began.status_code == 200, began.text
    return str(began.json()["run_id"])


async def labelled(setup: Setup, run_id: str, name: str) -> httpx.Response:
    """One fetch of the skill by the reader, labelled with the run `run_id`."""
    body = {"org": setup.org, "namespace": setup.team, "agent": "kf-reporter", "name": name}
    headers = {"Authorization": f"Bearer {setup.keys['reporter']}", "X-Loom-Run-Id": run_id}
    async with httpx.AsyncClient(base_url=setup.base, timeout=120, headers=headers) as client:
        return await past_rate_limit(lambda: client.post("/v1/skill.get", json=body))


async def test_ten_labelled_runs_fetching_at_once_leave_ten_receipts_of_one_revision(
    published: Setup,
) -> None:
    assert published.code == 0, [c for c in published.result["checks"] if not c["passed"]]
    name = published.result["stages"][-1]["skill"]["name"]
    served = await published.call("reporter", "skill.get", name=name)
    revision = served["revision"]
    assert (revision, served["revision_state"]) == (2, "published")
    run_ids = [await begun(published, number) for number in range(FETCHING_RUNS)]
    assert len(set(run_ids)) == FETCHING_RUNS
    # Every run fetches under its own label, all at once.
    fetches = await asyncio.gather(*(labelled(published, run_id, name) for run_id in run_ids))
    for fetch in fetches:
        assert fetch.status_code == 200, fetch.text
        got = fetch.json()
        assert (got["revision"], got["content"]) == (revision, served["content"])

    def skill_items(got: dict[str, Any]) -> list[dict[str, Any]]:
        return [item for item in got["items"] if item["kind"] == "skill"]

    for run_id in run_ids:

        async def receipt(run_id: str = run_id) -> dict[str, Any] | None:
            read = lambda: published.send("reporter", "run.reliance", run_id=run_id)  # noqa: E731
            got = await past_rate_limit(read)
            assert got.status_code == 200, got.text
            return got.json() if skill_items(got.json()) else None

        # A receipt is written after its fetch answered. Each run holds one skill item,
        # of the skill, at the published revision alone: no run holds another's fetch.
        got = await eventually(receipt, description=f"the receipt of the run {run_id}")
        (item,) = skill_items(got)
        assert (item["key"], item["state"]) == (name, "returned")
        assert [found["versions"] for found in item["revisions"]] == [[str(revision)]]
