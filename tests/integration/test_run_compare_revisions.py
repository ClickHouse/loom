"""run.compare_revisions: two revisions of one item compared by the runs each was served.

A definition corrected between two groups of runs compares the group served each
content, and leaves out the run served both. A replaced document compares by revision
number. A version the record does not hold is named missing, two versions of one content
are refused, and a narrowed token is refused. A run stored in a namespace the call does
not read is one count, and so is a run whose row was erased. The task set keeps the runs
of the values it names and counts the rest. The reads take the item's range of the record
and the run rows of the namespaces read, and no more.
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import wait_until  # noqa: E402
from tests.integration._guide_commands import LoomCall, filled, printed_calls  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_run_revision_runs import (  # noqa: E402
    FIRST,
    KEY,
    SECOND,
    A,
    B,
    _home,
    _Team,
    _this_second,
)

PAGE = "docs/guides/without-the-dashboard.md"
FIELDS = ("agent", "environment", "model", "consumer")


@pytest.fixture
def team(control_plane_url: str, mint_test_token: Any) -> _Team:
    return _Team(control_plane_url, mint_test_token, "compare-revisions")


def _compare(team: _Team, baseline: Any, compared: Any, **body: Any) -> dict[str, Any]:
    body.setdefault("key", KEY)
    return team.ok("run.compare_revisions", baseline=str(baseline), compared=str(compared), **body)


def _ledger(team: _Team, run_id: str, grade: str = "", **begun: Any) -> None:
    """Open and close a run under `run_id` in the team's namespace, and grade it when
    `grade` is given; `begun` are other fields of `run.begin`."""
    opened = team.ok("run.begin", run_id=run_id, agent="w", goal="answer a question", **begun)
    assert opened["run_id"] == run_id
    team.ok("run.complete", run_id=run_id, status="completed")
    if grade:
        team.ok("run.grade", run_id=run_id, grade=grade, source="ci")


def _sums_hold(answer: dict[str, Any], memory: bool = True) -> None:
    sides = (answer["baseline"], answer["compared"])
    for side in sides:
        assert set(side["grades"]) == {"pass", "fail", "ungraded"}
        assert sum(side["grades"].values()) == side["runs"]
        reliance = (side["reported"], side["retrieved_only"], side["reliance_unknown"])
        if memory:
            assert sum(reliance) == side["runs"]
        else:
            assert reliance == (None, None, None)
        for field in FIELDS:
            listed = side["values"][field]
            assert sum(v["runs"] for v in listed["top"]) + listed["other"] == side["runs"]
    assert sum(s["runs_examined"] for s in sides) == (
        sum(s["runs"] for s in sides)
        + answer["outside_task_set"]
        + sum(s["runs_elsewhere"] for s in sides)
        + sum(s["runs_ambiguous"] for s in sides)
    )


def _two_revisions(team: _Team, ch: Any, before: tuple[str, ...], after: tuple[str, ...]):
    """The definition written, read under each run of `before`, corrected and read
    under each run of `after`: the two versions served."""
    team.ok("memory.set", agent="w", memory_key=KEY, value=FIRST, memory_type="semantic")
    first = team.ok("memory.get", agent="w", memory_key=KEY, run=before[0])
    for run in before[1:]:
        assert team.ok("memory.get", agent="w", memory_key=KEY, run=run)["found"]
    team.served(ch, KEY, len(before))
    team.ok("memory.set", agent="w", memory_key=KEY, value=SECOND, memory_type="semantic")

    def corrected() -> dict[str, Any] | None:
        # A look, so the wait for the new revision adds no read to either.
        got = team.ok("memory.get", agent="w", memory_key=KEY, consumer="loom-ui")
        return got if got["version"] != first["version"] else None

    second = wait_until(corrected, description="the corrected definition reads back")
    for run in after:
        served = team.ok("memory.get", agent="w", memory_key=KEY, run=run)
        assert served["version"] == second["version"]
    team.served(ch, KEY, len(before) + len(after))
    return first, second


def test_two_revisions_of_one_key_compare_by_their_runs(team: _Team, ch_client: Any) -> None:
    """Runs A and B were served the first definition, A failed and B is ungraded; C, D
    and E were served the corrected one, C and D passed and E failed; F was served both.
    Fails unless the baseline reads 2 runs, 0 pass, 1 fail, 1 ungraded, the compared
    side 3 runs, 2 pass, 1 fail, and `served_both` is 1."""
    first, second = _two_revisions(
        team, ch_client, ("run-a", "run-b", "run-f"), ("run-c", "run-d", "run-e", "run-f")
    )
    _ledger(team, "run-a", "fail")
    _ledger(team, "run-b")
    _ledger(team, "run-c", "pass", model="m-large")
    _ledger(team, "run-d", "pass", model="m-large")
    _ledger(team, "run-e", "fail", model="m-small")
    _ledger(team, "run-f", "pass")

    def all_six() -> dict[str, Any] | None:
        answer = _compare(team, first["version"], second["version"])
        if not answer["found"]:
            return None
        counted = answer["baseline"]["runs"] + answer["compared"]["runs"] + answer["served_both"]
        return answer if counted == 6 else None

    answer = wait_until(all_six, description="the six runs are read")

    assert (answer["found"], answer["kind"], answer["key"]) == (True, "memory", KEY)
    assert (answer["missing"], answer["truncated"]) == ([], False)
    baseline, compared = answer["baseline"], answer["compared"]
    assert (baseline["versions"], compared["versions"]) == (
        [str(first["version"])],
        [str(second["version"])],
    )
    assert (baseline["runs"], baseline["grades"]) == (2, {"pass": 0, "fail": 1, "ungraded": 1})
    assert (compared["runs"], compared["grades"]) == (3, {"pass": 2, "fail": 1, "ungraded": 0})
    assert answer["served_both"] == 1 and answer["outside_task_set"] == 0
    # One graded run that failed, and two of three graded runs that passed.
    assert (baseline["pass_share"], baseline["pass_share_interval"]) == (
        0.0,
        {"low": 0.0, "high": 0.7935},
    )
    assert (compared["pass_share"], compared["pass_share_interval"]) == (
        0.6667,
        {"low": 0.2077, "high": 0.9385},
    )
    assert (baseline["runs_examined"], compared["runs_examined"]) == (2, 3)
    # No run names the key in its report.
    assert (baseline["retrieved_only"], compared["retrieved_only"]) == (2, 3)
    assert compared["values"]["model"] == {
        "top": [{"value": "m-large", "runs": 2}, {"value": "m-small", "runs": 1}],
        "other": 0,
    }
    assert baseline["values"]["model"] == {"top": [{"value": "", "runs": 2}], "other": 0}
    assert answer["differs"] == ["model"]
    _sums_hold(answer)
    assert answer["statement"] == (
        f"Baseline, version {first['version']}: 2 runs; 0 passed, 1 failed, 1 ungraded;"
        " pass share 0.0 of 1 graded run, 95% interval 0.0 to 0.7935."
        f" Compared, version {second['version']}: 3 runs; 2 passed, 1 failed, 0 ungraded;"
        " pass share 0.6667 of 3 graded runs, 95% interval 0.2077 to 0.9385."
        " 1 run was served both revisions and is in neither side."
        " The two sides differ in model."
    )
    assert answer["note"].startswith("The counts describe the runs listed.")
    # The answer holds no content, no content hash, no reader and no run id.
    text = json.dumps(answer)
    for private in (FIRST, SECOND, team.subject, first["content_sha256"], "run-a", "run-f"):
        assert private not in text
    # The other order compares the same runs from the other side.
    swapped = _compare(team, second["version"], first["version"])
    assert (swapped["baseline"], swapped["compared"]) == (compared, baseline)


def test_a_replaced_document_compares_its_two_revisions(team: _Team, ch_client: Any) -> None:
    """Fails when the reliance counts are not null or a side lacks its revision number."""
    uri = f"doc://handbook/metrics-{uuid.uuid4().hex[:6]}"
    team.ok("knowledge.add", agent="w", source_uri=uri, content=FIRST)

    def stored() -> dict[str, Any] | None:
        got = team.ok("knowledge.get", source_uri=uri, consumer="loom-ui")
        return got if got["found"] else None

    first = wait_until(stored, description="the document reads back")
    assert (
        team.ok("knowledge.get", source_uri=uri, run="run-before")["revision"]
        == (first["revision"])
    )
    team.ok("knowledge.add", agent="w", source_uri=uri, content=SECOND)

    def replaced() -> dict[str, Any] | None:
        got = team.ok("knowledge.get", source_uri=uri, consumer="loom-ui")
        return got if got["revision"] != first["revision"] else None

    second = wait_until(replaced, description="the replacement is served")
    team.ok("knowledge.get", source_uri=uri, run="run-after")
    _ledger(team, "run-before", "fail")
    _ledger(team, "run-after", "pass")
    asked = {"kind": "document", "key": uri}

    def both() -> dict[str, Any] | None:
        answer = _compare(team, first["revision"], second["revision"], **asked)
        if not answer["found"]:
            return None
        return answer if answer["baseline"]["runs"] + answer["compared"]["runs"] == 2 else None

    answer = wait_until(both, description="both revisions' runs are read")

    baseline, compared = answer["baseline"], answer["compared"]
    assert (answer["kind"], answer["key"]) == ("document", uri)
    assert (baseline["versions"], compared["versions"]) == (
        [str(first["revision"])],
        [str(second["revision"])],
    )
    assert baseline["grades"] == {"pass": 0, "fail": 1, "ungraded": 0}
    assert compared["grades"] == {"pass": 1, "fail": 0, "ungraded": 0}
    _sums_hold(answer, memory=False)
    assert answer["statement"].startswith(f"Baseline, version {first['revision']}: 1 run; ")


def test_a_version_the_record_does_not_hold_is_named_missing(team: _Team, ch_client: Any) -> None:
    """Fails when a missing version is an error, a side is not null, or an item that
    does not exist answers otherwise than one that was never served that version."""
    team.store(ch_client, [team.receipt(_this_second(), 5, A, run="run-a")])

    answer = _compare(team, 5, 9)
    absent = _compare(team, 5, 9, key="metric/no-such-key")

    assert (answer["found"], answer["missing"], answer["truncated"]) == (False, ["compared"], False)
    assert answer["baseline"] is None and answer["compared"] is None
    assert answer["statement"] == (
        "The read record holds no read of version 9 of this item in this window."
    )
    assert (absent["found"], absent["missing"]) == (False, ["baseline", "compared"])
    assert absent["statement"] == (
        "The read record holds no read of version 5 of this item in this window."
        " The read record holds no read of version 9 of this item in this window."
    )
    for refused in (
        {"baseline": 5, "compared": "9"},
        {"baseline": "0", "compared": "9"},
        {"baseline": "5", "compared": "five"},
        {"baseline": "5", "compared": "5"},
        {"baseline": "5", "compared": "9", "task_set": {"model": ["m"] * 21}},
    ):
        r = team.post("run.compare_revisions", key=KEY, **refused)
        assert r.status_code == 422, (refused, r.text[:300])


def test_two_versions_of_one_content_are_refused(team: _Team, ch_client: Any) -> None:
    """A definition read under a run, attested (which moves its version and not its
    content) and read again. Fails unless naming the two versions is a 422 that says a
    comparison needs two revisions."""
    team.ok("memory.set", agent="w", memory_key=KEY, value=FIRST, memory_type="semantic")
    first = team.ok("memory.get", agent="w", memory_key=KEY, run="run-before")
    team.served(ch_client, KEY, 1)
    attested = team.ok("memory.verify", agent="w", memory_key=KEY)
    assert attested["found"] and attested["changed"]

    def moved() -> dict[str, Any] | None:
        got = team.ok("memory.get", agent="w", memory_key=KEY, consumer="loom-ui")
        return got if got["version"] != first["version"] else None

    second = wait_until(moved, description="the attested row reads back")
    assert second["content_sha256"] == first["content_sha256"]
    team.ok("memory.get", agent="w", memory_key=KEY, run="run-after")

    def refused() -> Any:
        r = team.post(
            "run.compare_revisions",
            key=KEY,
            baseline=str(first["version"]),
            compared=str(second["version"]),
        )
        return r if r.status_code == 422 else None

    r = wait_until(refused, description="both versions are on record")

    assert r.json()["detail"]["message"] == (
        "baseline and compared name two versions of one content; a comparison needs two revisions"
    )


def test_runs_the_caller_cannot_read_are_counted_and_not_compared(
    team: _Team, ch_client: Any
) -> None:
    """Fails when a run stored in a namespace the call did not name is on a side, or
    naming the namespace does not move it there under `reliance_unknown`."""
    home, alice = _home(team)
    label = f"run-at-home-{uuid.uuid4().hex[:6]}"
    for op, body in (
        ("run.begin", {"agent": "w", "goal": "answer", "model": "m-large"}),
        ("run.complete", {"status": "completed", "memories_used": [KEY]}),
        ("run.grade", {"grade": "fail", "source": "ci"}),
    ):
        r = team.post(op, token=alice, run_id=label, namespace=home, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    _ledger(team, "run-here", "pass")
    team.store(
        ch_client,
        [
            team.receipt(_this_second(), 5, A, run=label),
            team.receipt(_this_second(), 6, B, run="run-here"),
        ],
    )
    both = team.mint(
        org=team.org, namespaces=[team.ns, home], roles=["viewer"], subject="sa:reads-both"
    )

    def asked(**body: Any) -> dict[str, Any]:
        r = team.post(
            "run.compare_revisions", token=both, key=KEY, baseline="5", compared="6", **body
        )
        assert r.status_code == 200, r.text[:300]
        return dict(r.json())

    unnamed, named = asked(), asked(run_namespaces=[home])

    side = unnamed["baseline"]
    assert (side["runs"], side["runs_examined"], side["runs_elsewhere"]) == (0, 1, 1)
    assert side["grades"] == {"pass": 0, "fail": 0, "ungraded": 0}
    assert (side["pass_share"], side["values"]["model"]) == (None, {"top": [], "other": 0})
    assert unnamed["statement"] == (
        "Baseline, version 5: no readable run in the task set."
        " Compared, version 6: 1 run; 1 passed, 0 failed, 0 ungraded; pass share 1.0 of 1"
        " graded run, 95% interval 0.2065 to 1.0."
        " Baseline: 1 run is not shown: its row is in a namespace this call did not read,"
        " was erased, or was never opened."
    )
    text = json.dumps(unnamed)
    assert label not in text and home not in text and "m-large" not in text
    side = named["baseline"]
    assert (side["runs"], side["runs_examined"], side["runs_elsewhere"]) == (1, 1, 0)
    assert side["grades"] == {"pass": 0, "fail": 1, "ungraded": 0}
    # The report names a key of the run's own namespace: it says nothing of this item.
    assert (side["reported"], side["retrieved_only"], side["reliance_unknown"]) == (0, 0, 1)
    assert side["values"]["model"] == {"top": [{"value": "m-large", "runs": 1}], "other": 0}
    for answer in (unnamed, named):
        _sums_hold(answer)
    # A namespace the caller may not read is refused as a document search refuses it.
    searched = team.post("knowledge.search", query="handbook", namespaces=[home])
    refused = team.post(
        "run.compare_revisions", key=KEY, baseline="5", compared="6", run_namespaces=[home]
    )
    assert refused.status_code == searched.status_code == 403
    assert refused.json()["detail"] == searched.json()["detail"]


def test_the_task_set_keeps_the_runs_of_the_named_model(team: _Team, ch_client: Any) -> None:
    """Fails when a run of another model is on a side, a run that recorded no model is
    not matched by the empty string, or the runs left out are not counted."""
    at = _this_second()
    served = [("run-a", 5, A), ("run-b", 5, A), ("run-c", 6, B), ("run-d", 6, B), ("run-e", 6, B)]
    team.store(ch_client, [team.receipt(at, version, sha, run=run) for run, version, sha in served])
    _ledger(team, "run-a", "pass", model="m-large", environment="ci")
    _ledger(team, "run-b", "fail", model="m-small", environment="ci")
    _ledger(team, "run-c", "pass", model="m-large", environment="ci")
    _ledger(team, "run-d", "pass", model="m-small", environment="ci")
    _ledger(team, "run-e", "fail", environment="ci")

    everything = _compare(team, 5, 6)
    large = _compare(team, 5, 6, task_set={"model": ["m-large"]})
    unnamed = _compare(team, 5, 6, task_set={"model": ["", "m-large"], "environment": ["ci"]})
    nothing = _compare(team, 5, 6, task_set={"environment": ["prod"]})

    def runs(answer: dict[str, Any]) -> tuple[int, int, int]:
        return answer["baseline"]["runs"], answer["compared"]["runs"], answer["outside_task_set"]

    assert runs(everything) == (2, 3, 0)
    assert runs(large) == (1, 1, 3)
    assert large["baseline"]["grades"] == {"pass": 1, "fail": 0, "ungraded": 0}
    assert large["compared"]["values"]["model"] == {
        "top": [{"value": "m-large", "runs": 1}],
        "other": 0,
    }
    assert large["differs"] == [] and everything["differs"] == ["model"]
    assert runs(unnamed) == (1, 2, 2)
    assert runs(nothing) == (0, 0, 5)
    assert nothing["statement"] == (
        "Baseline, version 5: no readable run in the task set."
        " Compared, version 6: no readable run in the task set."
        " 5 readable runs are outside the task set."
    )
    for answer in (everything, large, unnamed, nothing):
        assert (answer["baseline"]["runs_examined"], answer["compared"]["runs_examined"]) == (2, 3)
        _sums_hold(answer)


def test_an_erased_run_row_moves_from_a_side_to_runs_elsewhere(team: _Team, ch_client: Any) -> None:
    """Fails when a run whose row is gone keeps a grade, a value or a place on a side."""
    label = f"run-erased-{uuid.uuid4().hex[:6]}"
    at = _this_second()
    team.store(
        ch_client,
        [
            team.receipt(at, 5, A, run=label),
            team.receipt(at, 5, A, run="run-kept"),
            team.receipt(at, 6, B, run="run-after"),
        ],
    )
    _ledger(team, label, "fail", model="m-erased")
    _ledger(team, "run-kept", "pass")
    _ledger(team, "run-after", "pass")
    before = _compare(team, 5, 6)["baseline"]
    assert (before["runs"], before["runs_elsewhere"]) == (2, 0)
    assert before["grades"] == {"pass": 1, "fail": 1, "ungraded": 0}

    ch_client.command(
        "DELETE FROM loom.agent_runs WHERE org = {org:String} AND run_id = {run:String}",
        parameters={"org": team.org, "run": label},
    )

    answer = _compare(team, 5, 6)
    after = answer["baseline"]
    assert (after["runs"], after["runs_examined"], after["runs_elsewhere"]) == (1, 2, 1)
    assert after["grades"] == {"pass": 1, "fail": 0, "ungraded": 0}
    assert (after["pass_share"], after["pass_share_interval"]) == (
        1.0,
        {"low": 0.2065, "high": 1.0},
    )
    assert "m-erased" not in json.dumps(answer) and label not in json.dumps(answer)
    _sums_hold(answer)


def test_a_narrowed_token_is_refused(team: _Team, ch_client: Any) -> None:
    """An item's receipts count reads other users made: a token bound to one user's rows
    is refused by the transport, with or without a read on record."""
    at = _this_second()
    team.store(
        ch_client, [team.receipt(at, 5, A, run="run-a"), team.receipt(at, 6, B, run="run-b")]
    )
    assert _compare(team, 5, 6)["found"] is True
    narrowed = team.mint(
        org=team.org,
        namespaces=[team.ns],
        roles=["writer"],
        subject="sa:narrowed",
        read_scope="own_user",
        read_user_id="user-1",
    )

    for key in (KEY, "metric/no-such-key"):
        refused = team.post(
            "run.compare_revisions", token=narrowed, key=key, baseline="5", compared="6"
        )
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
        assert "baseline" not in refused.text


@pytest.mark.asyncio
async def test_the_guides_compare_line_runs_as_printed(
    team: _Team,
    ch_client: Any,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The guide for working without the dashboard prints the command that compares two
    revisions. Fails when the line, with the fixture's values in it, exits non-zero or
    prints another answer than the HTTP call."""
    [row] = printed_calls(PAGE, frozenset({"run.compare_revisions"}))
    at = _this_second()
    team.store(
        ch_client, [team.receipt(at, 5, A, run="run-a"), team.receipt(at, 6, B, run="run-b")]
    )
    _ledger(team, "run-a", "fail", model="m-large")
    _ledger(team, "run-b", "pass", model="m-large")
    values = {"ns": team.ns, "key": KEY, "baseline": "5", "compared": "6", "model": "m-large"}
    argv = [*filled(row, values), "--org", team.org]

    def windowless(answer: dict[str, Any]) -> dict[str, Any]:
        """The answer without the two times of its window: each call reads up to its
        own second."""
        return {name: value for name, value in answer.items() if name not in ("since", "until")}

    over_http = _compare(team, 5, 6, task_set={"model": ["m-large"]})
    from_cli = await LoomCall(team.base, team.token, monkeypatch, tmp_path, capsys).run(argv)

    assert windowless(from_cli) == windowless(over_http)
    assert (over_http["found"], over_http["baseline"]["runs"], over_http["compared"]["runs"]) == (
        True,
        1,
        1,
    )


# ------------------------------------------------------------------ the reads' cost

_RUNS = 2_000  # the run labels of each revision
_READS = 50  # the receipts each label left
_ITEM_ROWS = 2 * _RUNS * _READS
# The receipts of an item, and the run rows of a namespace, that are over the ceiling.
_OVER_CEILING = 400_000


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import CHClient

    c = CHClient()
    await c.connect()
    yield c
    await c.disconnect()


async def _seed_two_revisions(ch: Any, org: str, ns: str, at: datetime) -> None:
    """One namespace: 2,000,000 receipts of other items whose keys sort on both sides of
    `KEY`; 200,000 of `KEY` at `at`, 50 under each of 2,000 run labels of version 1 and
    2,000 of version 2, and 100,000 more 40 days before; a run row for each of the
    4,000 labels beside 36,000 other runs; and 200,000 run rows in a namespace the call
    does not name, 4,000 of them under the same labels."""
    params = {"org": org, "ns": ns, "at": at, "earlier": at - timedelta(days=40), "key": KEY}
    # One insert for each side, so a part holds one side's keys and the item's key is in
    # no other part's range: the rows read do not depend on how many parts there are.
    for side in ("a/", "z/"):
        await ch.execute(
            """
            INSERT INTO loom.read_receipts
                (ts, org, namespace, kind, item_key, version, content_sha256, operation,
                 run_id, actor)
            SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory',
                   concat({side:String}, 'item-', toString(number % 5000)),
                   1, '', 'memory.get', concat('run-', toString(number % 300)), 'sa:other'
            FROM numbers(1000000)
            """,
            {**params, "side": side},
        )
    item = """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, content_sha256, operation, run_id,
             actor)
        SELECT {ts}, {org:String}, {ns:String}, 'memory', {key:String},
               1 + intDiv(number % {labels:UInt32}, {runs:UInt32}),
               if(number % {labels:UInt32} < {runs:UInt32}, repeat('a', 64), repeat('b', 64)),
               'memory.get', concat('run-', toString(number % {labels:UInt32})), 'sa:reader'
        FROM numbers({rows:UInt32})
        """
    labels = {"labels": 2 * _RUNS, "runs": _RUNS}
    await ch.execute(
        item.replace("{ts}", "{at:DateTime}"), {**params, **labels, "rows": _ITEM_ROWS}
    )
    await ch.execute(
        item.replace("{ts}", "{earlier:DateTime}"), {**params, **labels, "rows": _ITEM_ROWS // 2}
    )
    runs = """
        INSERT INTO loom.agent_runs
            (org, namespace, agent, run_id, goal, status, grade, model, duration_ms)
        SELECT {org:String}, {stored:String}, 'w', concat('run-', toString(number)), 'g',
               'completed', multiIf(number % 4 = 0, 'fail', number % 4 = 3, '', 'pass'),
               concat('m-', toString(number % 12)), 100 + number % 1000
        FROM numbers({rows:UInt32})
        """
    await ch.execute(runs, {**params, "stored": ns, "rows": 40_000})
    await ch.execute(runs, {**params, "stored": "another-team", "rows": 200_000})


async def _logged(ch: Any, tag: str) -> list[dict[str, Any]]:
    await ch.execute("SYSTEM FLUSH LOGS query_log")
    return list(
        await ch.query_all(
            """
            SELECT query, read_rows, has(tables, 'loom.agent_runs') AS reads_runs
            FROM system.query_log
            WHERE type = 'QueryFinish' AND has(tables, 'loom.read_receipts')
              AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))
            ORDER BY event_time_microseconds
            """,
            params={"tag": tag, "tag_sp": f"{tag} "},  # a statement digest may follow the tag
        )
    )


@pytest.mark.usefixtures("ch_target_required")
async def test_two_revisions_of_two_thousand_runs_each_are_all_counted_in_the_stated_rows(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two revisions, each read by 2,000 runs, in a table ten times the item's receipts.
    Fails when a side does not count every one of its runs, when a read of the record
    takes more than the item's receipts in the window plus 10%, or when the read of the
    run rows takes more than twice those receipts and the run rows of the namespace
    read, plus 10%: a wrong key range reads the other items, a statement that ignores
    the window reads the earlier month, and one that ignores the namespaces reads the
    200,000 run rows of a namespace the call did not name."""
    from server.core.ch import set_query_tag
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    org, ns = unique_org("compare-cost"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    await _seed_two_revisions(ch, org, ns, now - timedelta(minutes=30))
    asked = RunCompareRevisionsInput(
        org=org,
        namespace=ns,
        key=KEY,
        baseline="1",
        compared="2",
        since=now - timedelta(hours=2),
        until=now,
    )
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)
    tag = f"it.compare_cost.{uuid.uuid4().hex[:8]}"

    set_query_tag(tag)
    try:
        out = await revision_compare.handle_run_compare_revisions(asked)
    finally:
        set_query_tag("")

    assert out.found and out.baseline is not None and out.compared is not None
    for side in (out.baseline, out.compared):
        assert (side.runs, side.runs_examined) == (_RUNS, _RUNS)
        assert (side.runs_elsewhere, side.runs_ambiguous) == (0, 0)
        # One run in four failed, one in four is ungraded.
        assert side.grades == {"pass": _RUNS // 2, "fail": _RUNS // 4, "ungraded": _RUNS // 4}
        assert side.pass_share == 0.6667
        assert len(side.values.model.top) == 10 and side.values.model.other > 0
        assert side.duration_ms_p50 is not None and side.runs_without_duration == 0
    assert (out.served_both, out.outside_task_set, out.differs) == (0, 0, [])
    pairs, counts, runs = await _logged(ch, tag)
    assert [bool(s["reads_runs"]) for s in (pairs, counts, runs)] == [False, False, True]
    for statement in (pairs, counts):
        assert int(statement["read_rows"]) <= _ITEM_ROWS * 1.1, statement
    assert int(runs["read_rows"]) <= (2 * _ITEM_ROWS + 40_000) * 1.1, runs


@pytest.mark.usefixtures("ch_target_required")
async def test_a_comparison_over_the_ceiling_says_what_narrows_it(
    ch: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails unless a record read over the ceiling is a 422 that says a shorter window,
    and a read of the run rows over it one that says fewer run namespaces as well."""
    from server.core.ch import set_query_tag
    from server.core.errors import ValidationError
    from server.settings import settings
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    # One org whose item has 400,000 receipts, and one whose item has 200 beside 400,000
    # run rows: each org's rows are a range of their own in both tables.
    read_often, many_runs = unique_org("compare-ceiling"), unique_org("compare-run-ceiling")
    ns = "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"ns": ns, "key": KEY, "at": now - timedelta(minutes=30)}
    receipts = """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
               1 + number % 2, 'memory.get', concat('run-', toString(number * 2000))
        FROM numbers({rows:UInt32})
        """
    await ch.execute(receipts, {**params, "org": read_often, "rows": _OVER_CEILING})
    await ch.execute(receipts, {**params, "org": many_runs, "rows": 200})
    await ch.execute(
        """
        INSERT INTO loom.agent_runs (org, namespace, agent, run_id, goal, status)
        SELECT {org:String}, {ns:String}, 'w', concat('run-', toString(number)), 'g', 'completed'
        FROM numbers({rows:UInt32})
        """,
        {**params, "org": many_runs, "rows": _OVER_CEILING},
    )
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)

    def asked(org: str) -> RunCompareRevisionsInput:
        return RunCompareRevisionsInput(
            org=org,
            namespace=ns,
            key=KEY,
            baseline="1",
            compared="2",
            since=now - timedelta(hours=2),
        )

    # A read of one item also takes the granules that hold the ends of its range in each
    # part, with the rows of other organizations in them. The ceiling is therefore set
    # from the rows the second item's reads take in this table: above its two reads of
    # the record, and under its read of the run rows and the first item's receipts.
    tag = f"it.compare_ceiling.{uuid.uuid4().hex[:8]}"
    set_query_tag(tag)
    try:
        await revision_compare.handle_run_compare_revisions(asked(many_runs))
    finally:
        set_query_tag("")
    pairs, counts, runs = await _logged(ch, tag)
    ceiling = max(int(pairs["read_rows"]), int(counts["read_rows"])) + _OVER_CEILING // 4
    assert ceiling < min(_OVER_CEILING, int(runs["read_rows"])), (pairs, counts, runs)
    monkeypatch.setattr(settings, "ch_caller_shaped_max_rows_to_read", ceiling)

    with pytest.raises(ValidationError) as record_refused:
        await revision_compare.handle_run_compare_revisions(asked(read_often))
    with pytest.raises(ValidationError) as runs_refused:
        await revision_compare.handle_run_compare_revisions(asked(many_runs))

    assert record_refused.value.status_code == runs_refused.value.status_code == 422
    assert str(record_refused.value).endswith("narrow it (a shorter window)")
    assert "fewer run namespaces or a shorter window" in str(runs_refused.value)


class _DeletesAfter:
    """A client that deletes the org's run rows once its read number `after` has
    answered."""

    def __init__(self, ch: Any, org: str, after: int) -> None:
        self._ch, self._org, self._after, self.reads = ch, org, after, 0

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        out = await self._ch.query_all(sql, params=params)
        self.reads += 1
        if self.reads == self._after:
            await self._ch.execute(
                "DELETE FROM loom.agent_runs WHERE org = {org:String}", {"org": self._org}
            )
        return out


@pytest.mark.parametrize("after", [1, 2], ids=["after_the_pairs", "after_the_counts"])
@pytest.mark.usefixtures("ch_target_required")
async def test_run_rows_deleted_between_the_reads_move_from_a_side_to_elsewhere(
    ch: Any, monkeypatch: pytest.MonkeyPatch, after: int
) -> None:
    """The run rows are deleted after a read of the record and before the read that
    joins them. Fails on an error, on a grade for a row that is gone, or on an answer
    whose sums do not hold."""
    from server.tasks.api.models_revision import RunCompareRevisionsInput
    from server.tasks.app import revision_compare

    org, ns = unique_org("compare-run-gone"), "team-metrics"
    now = datetime.now(UTC).replace(tzinfo=None, microsecond=0)
    params = {"org": org, "ns": ns, "key": KEY, "at": now - timedelta(minutes=5)}
    await ch.execute(
        """
        INSERT INTO loom.read_receipts
            (ts, org, namespace, kind, item_key, version, operation, run_id)
        SELECT {at:DateTime}, {org:String}, {ns:String}, 'memory', {key:String},
               1 + number % 2, 'memory.get', concat('run-', toString(number))
        FROM numbers(6)
        """,
        params,
    )
    await ch.execute(
        """
        INSERT INTO loom.agent_runs
            (org, namespace, agent, run_id, goal, status, grade, model, duration_ms)
        SELECT {org:String}, {ns:String}, 'w', concat('run-', toString(number)), 'g',
               'completed', 'fail', 'm-large', 500
        FROM numbers(6)
        """,
        params,
    )
    asked = RunCompareRevisionsInput(org=org, namespace=ns, key=KEY, baseline="1", compared="2")
    monkeypatch.setattr(revision_compare, "get_client", lambda: ch)
    before = await revision_compare.handle_run_compare_revisions(asked)
    assert before.baseline is not None and before.compared is not None
    assert (before.baseline.runs, before.baseline.grades["fail"]) == (3, 3)
    gone = _DeletesAfter(ch, org, after)
    monkeypatch.setattr(revision_compare, "get_client", lambda: gone)

    out = await revision_compare.handle_run_compare_revisions(asked)

    assert gone.reads == 3 and out.found
    for side in (out.baseline, out.compared):
        assert side is not None
        assert (side.runs, side.runs_examined, side.runs_elsewhere) == (0, 3, 3)
        assert side.grades == {"pass": 0, "fail": 0, "ungraded": 0}
        assert (side.pass_share, side.duration_ms_p50) == (None, None)
        assert side.values.model.top == [] and side.values.model.other == 0
    assert "m-large" not in out.model_dump_json()
