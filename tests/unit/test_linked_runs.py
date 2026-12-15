"""`views_for_links`, the one builder of a `LinkedRun`: which linked runs a caller reads,
the caps applied after the readability filter, what each flag adds, and the parts a failed
read leaves out."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.tasks.api.models_run import LinkedRun
from server.tasks.app import linked_runs
from server.tasks.app.linked_runs import views_for_links

T0 = datetime(2030, 3, 1, 12, 0, 0)


def _link(pr: int, ns: str, run_id: str, **over: Any) -> dict[str, Any]:
    return {
        "pr_number": pr,
        "namespace": ns,
        "run_id": run_id,
        "link_source": "branch",
        "link_actor": "human:ana@x.io",
        "link_client": "claude-code",
        "link_presence": "on",
        **over,
    }


def _head(ns: str, run_id: str, minute: int = 0, **over: Any) -> dict[str, Any]:
    return {
        "namespace": ns,
        "run_id": run_id,
        "agent": "claude",
        "status": "completed",
        "goal_head": "Ship the widget",
        "started_at": T0 + timedelta(minutes=minute),
        "completed_at": None,
        "environment": "sdk-python",
        "cwd": "",
        "requirements": '[{"id": "R1", "text": "It ships"}, {"id": "R2", "text": "It is tested"}]',
        "summary": '{"done": "Shipped", "dropped": []}',
        "version": 1,
        **over,
    }


class Reads:
    """The reads `views_for_links` makes, each recorded, any of them made to fail."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        heads: list[dict[str, Any]],
        *,
        readable: dict[str, bool] | None = None,
        fail: set[str] | None = None,
    ) -> None:
        self.heads = heads
        self.readable = readable or {}
        self.fail = fail or set()
        self.head_pairs: list[tuple[str, str]] = []
        self.decision_reads: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(linked_runs, "get_client", lambda: object())
        monkeypatch.setattr(linked_runs, "row_in_scope", self.row_in_scope)
        monkeypatch.setattr(linked_runs.runs_store, "run_heads", self.run_heads)
        monkeypatch.setattr(linked_runs.checks_store, "summaries", self.summaries)
        monkeypatch.setattr(linked_runs, "decisions_for_runs", self.decisions)

    async def row_in_scope(self, org: str, ns: str, role: Any) -> bool:
        return self.readable.get(ns, True)

    async def run_heads(self, ch: Any, org: str, pairs: Any, **kw: Any) -> list[dict[str, Any]]:
        if "heads" in self.fail:
            raise RuntimeError("runs down")
        self.head_pairs = list(pairs)
        return [h for h in self.heads if (h["namespace"], h["run_id"]) in set(pairs)]

    async def summaries(self, ch: Any, org: str, pairs: Any, **kw: Any) -> list[dict[str, Any]]:
        if "checks" in self.fail:
            raise RuntimeError("checks down")
        return [
            {
                "namespace": ns,
                "run_id": rid,
                "name": "pytest",
                "latest_result": "pass",
                "streak_n": 2,
                "failing_n": 0,
                "failing_since_ms": 0,
                "failures": 0,
                "last_ran_at": T0,
                "reqs": ["R1"],
                "last_fail": datetime(1970, 1, 1),
                "req_pass": (["R1"], [int((T0 - datetime(1970, 1, 1)).total_seconds() * 1000)]),
            }
            for ns, rid in pairs
        ]

    async def decisions(
        self, org: str, ns: str, run_ids: list[str], *, per_run: int
    ) -> dict[str, list[dict[str, Any]]]:
        if "decisions" in self.fail:
            raise RuntimeError("decisions down")
        self.decision_reads.append((ns, list(run_ids)))
        return {rid: [{"memory_key": f"d-{rid}", "namespace": ns}] for rid in run_ids}


@pytest.mark.asyncio
async def test_a_run_is_listed_whole_to_a_reader_and_left_out_for_anyone_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Reads(
        monkeypatch,
        [_head("open", "r1"), _head("closed", "r2"), _head("unverified", "r3")],
        readable={"closed": False, "unverified": False},
    )
    links = [_link(7, "open", "r1"), _link(7, "closed", "r2"), _link(7, "unverified", "r3")]
    got = await views_for_links("o", links)
    assert got.hidden == 2 and got.causes == ()
    (view,) = got.by_pr[7]
    assert view == {
        "run_id": "r1",
        "namespace": "open",
        "pr_number": 7,
        "agent": "claude",
        "client": "claude-code",
        "started_by": "human:ana@x.io",
        "started_at": "2030-03-01T12:00:00.000Z",
        "outcome": "completed",
        "presence_only": False,
        "link_source": "branch",
        "goal": "Ship the widget",
    }


@pytest.mark.asyncio
async def test_the_link_rows_columns_are_taken_as_they_are(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Reads(monkeypatch, [_head("ns", "r1")])
    got = await views_for_links(
        "o", [_link(3, "ns", "r1", link_source="trailer", link_client="", link_actor="")]
    )
    (view,) = got.by_pr[3]
    # No client on the link: the run row's environment.
    assert (view["link_source"], view["client"], view["started_by"]) == (
        "trailer",
        "sdk-python",
        "",
    )


@pytest.mark.asyncio
async def test_the_caps_apply_after_the_readability_filter_in_key_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hidden = [f"hidden-{i}" for i in range(6)]
    heads = [_head(ns, "r", minute=i) for i, ns in enumerate(hidden)]
    heads += [_head("seen", "r", minute=30), _head("seen", "r0", minute=10)]
    heads += [_head("seen", f"x{i}", minute=i) for i in range(4)]
    reads = Reads(monkeypatch, heads, readable={ns: False for ns in hidden})
    links = [_link(1, ns, "r") for ns in hidden] + [_link(1, "seen", "r"), _link(1, "seen", "r0")]
    links += [_link(2, "seen", f"x{i}") for i in range(4)]
    first = await views_for_links("o", links, per_pr=5, most=4)
    # Six unreadable runs on PR 1 never push its readable ones out.
    assert [v["run_id"] for v in first.by_pr[1]] == ["r0", "r"]  # by start
    assert [v["run_id"] for v in first.by_pr[2]] == ["x0", "x1"]
    # Of six readable runs, the bound in all leaves out two of PR 2, and nothing is unread.
    assert (first.hidden, first.left_out, first.causes) == (6, {2: 2}, ())
    again = await views_for_links("o", list(reversed(links)), per_pr=5, most=4)
    assert again.by_pr == first.by_pr
    assert reads.head_pairs == [("seen", "r"), ("seen", "r0"), ("seen", "x0"), ("seen", "x1")]
    # the bound a pull request counts too
    assert (await views_for_links("o", links, per_pr=1, most=20)).left_out == {1: 1, 2: 3}


@pytest.mark.asyncio
async def test_an_erased_run_is_left_out(monkeypatch: pytest.MonkeyPatch) -> None:
    Reads(monkeypatch, [_head("ns", "r1")])
    got = await views_for_links("o", [_link(4, "ns", "r1"), _link(4, "ns", "gone")])
    assert [v["run_id"] for v in got.by_pr[4]] == ["r1"]


@pytest.mark.asyncio
async def test_each_flag_adds_only_its_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    Reads(monkeypatch, [_head("ns", "r1")])
    links = [_link(5, "ns", "r1")]
    plain = (await views_for_links("o", links)).by_pr[5][0]
    assert not {"summary", "requirements", "checks", "decisions"} & set(plain)
    summed = (await views_for_links("o", links, with_summary=True)).by_pr[5][0]
    assert summed["summary"] == {"done": "Shipped", "dropped": []}
    assert summed["requirements"] == [
        {"id": "R1", "covered": True, "text": "It ships"},
        {"id": "R2", "covered": False, "text": "It is tested"},
    ]
    assert "checks" not in summed and "decisions" not in summed
    checked = (await views_for_links("o", links, with_checks=True)).by_pr[5][0]
    assert [c["name"] for c in checked["checks"]] == ["pytest"] and "summary" not in checked
    decided = (await views_for_links("o", links, decisions_per_run=3)).by_pr[5][0]
    assert [d["memory_key"] for d in decided["decisions"]] == ["d-r1"]


@pytest.mark.asyncio
async def test_decision_runs_reads_the_first_runs_and_says_so(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = Reads(monkeypatch, [_head("ns", "r1"), _head("ns", "r2", minute=1)])
    got = await views_for_links(
        "o", [_link(6, "ns", "r1"), _link(6, "ns", "r2")], decisions_per_run=2, decision_runs=1
    )
    assert got.causes == ("decisions_cut",)
    assert reads.decision_reads == [("ns", ["r1"])]
    first, second = got.by_pr[6]
    assert "decisions" in first and "decisions" not in second


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("part", "cause"), [("checks", "checks_unread"), ("decisions", "decisions_unread")]
)
async def test_a_failed_optional_read_leaves_its_part_out_with_a_cause(
    monkeypatch: pytest.MonkeyPatch, part: str, cause: str
) -> None:
    Reads(monkeypatch, [_head("ns", "r1")], fail={part})
    got = await views_for_links("o", [_link(1, "ns", "r1")], with_checks=True, decisions_per_run=2)
    assert got.causes == (cause,)
    (view,) = got.by_pr[1]
    assert ("checks" in view) == (part != "checks")
    assert ("decisions" in view) == (part != "decisions")


@pytest.mark.asyncio
async def test_a_failed_run_read_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    Reads(monkeypatch, [], fail={"heads"})
    with pytest.raises(RuntimeError, match="runs down"):
        await views_for_links("o", [_link(1, "ns", "r1")])


def test_a_linked_run_without_a_goal_serializes_without_the_key() -> None:
    run = LinkedRun.model_validate({"run_id": "r1", "namespace": "ns", "pr_number": 2})
    dumped = run.model_dump(mode="json")
    assert "goal" not in dumped and "summary" not in dumped and dumped["pr_number"] == 2
