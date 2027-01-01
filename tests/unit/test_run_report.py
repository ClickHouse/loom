"""What a run records of the memories its client reports: used, likely used and misled
apart, each once a run, with the usage events of each; an agent's report over MCP on a
run its coding plugin ends, which adds keys and closes nothing; and an MCP session's own
run, which takes no caller's `run.complete` and which the transport closes.

The handlers run over a ledger that keeps the newest version of the run's row, as the table
does, and answers the usage events they wrote."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import NotFoundError
from server.memory.api.models_temporal import MemoryOutcomeInput
from server.memory.domain.read_receipts import DOCUMENT, MEMORY
from server.memory.store import usage
from server.observability import invocation, run_context
from server.observability.consumer import UI_CONSUMER, current_consumer, set_current_consumer
from server.tasks.api.models_run import RunBeginInput, RunCompleteInput, RunRelianceInput
from server.tasks.app import run as h
from server.tasks.domain.reliance import Served
from server.tasks.domain.session_runs import session_run_id
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_run_ledger import (
    T0,
    _items_stored,
    _none_hidden,
    _run_row,
    _shadow_holds_no_label_set,  # noqa: F401 — autouse: the shadow's live sets, none
)

SESSION_RUN = session_run_id("o", "sa:claude", "conn-1")


class _Ledger(RecordingCH):
    """The versions of one run (`r1` unless `run` names another) and the usage events
    written, over a namespace where every key but `gone` holds a live memory, `proc` a
    procedure."""

    def __init__(self, **run: Any) -> None:
        super().__init__(strict=False)
        self.versions: list[dict[str, Any]] = [{**_run_row(**run), "version": 100}]
        self.run_id = str(self.versions[0]["run_id"])
        self.events: list[dict[str, Any]] = []
        self.events_landed = True
        self.on(
            "FROM loom.agent_runs FINAL",
            lambda sql, params: [dict(self.row)] if self.versions else [],
        )
        self.on("memory_key IN {keys:Array(String)}", self._live)
        self.on("FROM loom.memory_usage_events", self._reported)

    @property
    def row(self) -> dict[str, Any]:
        return max(self.versions, key=lambda r: r["version"])

    @property
    def metadata(self) -> dict[str, Any]:
        return json.loads(self.row["metadata"])

    def _live(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            {
                "mid": f"id-{k}",
                "namespace": "n",
                "memory_key": k,
                "memory_type": "procedural" if k == "proc" else "semantic",
                "input_namespaces": [],
            }
            for k in params["keys"]
            if k != "gone"
        ]

    def _reported(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if not self.events_landed:
            return []
        assert params["run_id"] == self.run_id
        kinds = {
            (e.get("namespace", "n"), e["memory_id"], e["event_type"])
            for e in self.events
            if e["event_type"] in params["kinds"]
            and e["memory_id"] in params["ids"]
            and e.get("namespace", "n") in params["nss"]
        }
        return [{"namespace": ns, "mid": mid, "event_type": kind} for ns, mid, kind in kinds]

    async def insert(self, table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        await super().insert(table, rows, *a, **kw)
        if table == "loom.agent_runs":
            # A row that names no version takes the clock's, far above any read one's.
            clock = 1_000 * (len(self.versions) + 1)
            self.versions += [{"version": clock, **r} for r in rows]

    async def record(self, **event: Any) -> None:
        assert event["run_id"] == self.run_id
        self.events.append(event)

    def counts(self) -> list[tuple[str, str, int]]:
        """(memory key, event, count) of each event written, in order."""
        return [
            (e["memory_id"].removeprefix("id-"), e["event_type"], e["event_count"])
            for e in self.events
        ]


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> Callable[..., _Ledger]:
    """A ledger holding `r1`, begun by a coding plugin unless `run` says otherwise."""
    from server.memory import store as memory_repo

    def make(**run: Any) -> _Ledger:
        ch = _Ledger(**{"environment": "claude-code", **run})
        ch.install(monkeypatch, "server.tasks.app.run")
        monkeypatch.setattr(memory_repo, "record_usage_event", ch.record)
        # run.reliance judges the report's keys: the caller reads every row at each, and
        # every document and skill its receipts name.
        monkeypatch.setattr(memory_repo, "hidden_keys", _none_hidden)
        _items_stored(monkeypatch)
        return ch

    return make


def _complete(transport: str = "http", *, run_id: str = "r1", **body: Any) -> Any:
    body = {"status": "completed", **body}
    with invocation.bind({"transport": transport}):
        return asyncio.run(
            h.handle_run_complete(RunCompleteInput(org="o", namespace="n", run_id=run_id, **body))
        )


def _begin(transport: str = "http", *, session_run: str = "", **body: Any) -> None:
    body = {"environment": "claude-code", **body}
    session = run_context.set_session_run(session_run)
    try:
        with invocation.bind({"transport": transport}):
            asyncio.run(
                h.handle_run_begin(
                    RunBeginInput(
                        org="o", namespace="n", agent="claude", run_id="r1", goal="fix CI", **body
                    )
                )
            )
    finally:
        run_context.session_run_var.reset(session)


def test_a_close_keeps_what_was_used_likely_used_and_misleading_apart(ledger) -> None:
    ch = ledger()
    out = _complete(
        memories_used=["a", "gone"],
        memories_misled=["b"],
        memories_likely_used=["c"],
        weight=3,
    )
    # The run succeeded in spite of `b`, which counts once whatever the weight.
    assert ch.counts() == [
        ("b", "misled", 1),
        ("b", "harm", 1),
        ("a", "used", 3),
        ("a", "evidence", 3),
        ("c", "likely_used", 1),
    ]
    assert (out.used_applied, out.evidence_applied, out.harm_applied) == (1, 1, 1)
    assert (out.misled_applied, out.likely_used_applied) == (1, 1)
    run = h._row_to_model(ch.row)
    assert (run.memories_used, run.misled, run.likely_used) == (["a"], ["b"], ["c"])
    assert run.metadata == {"k": 1, "retain": "keep"}


def test_a_failed_run_charges_what_it_used_and_calls_none_of_it_misleading(ledger) -> None:
    ch = ledger()
    out = _complete(status="failed", memories_used=["a"], memories_likely_used=["b"])
    assert ch.counts() == [("a", "used", 1), ("a", "harm", 1), ("b", "likely_used", 1)]
    assert out.misled_applied == 0 and h._row_to_model(ch.row).misled == []


def test_a_key_in_several_lists_takes_the_strongest(ledger) -> None:
    ch = ledger()
    _complete(
        outcome="none",
        memories_used=["a", " b "],
        memories_misled=["a"],
        memories_likely_used=["b", "a", "c"],
    )
    assert ch.counts() == [
        ("a", "misled", 1),
        ("a", "harm", 1),
        ("b", "used", 1),
        ("c", "likely_used", 1),
    ]
    assert ch.row["memories_used"] == ["b"]


def test_a_key_used_and_later_misleading_is_both_and_the_reverse_is_not(ledger) -> None:
    ch = ledger()
    _complete(outcome="none", memories_used=["a"], memories_misled=["b"])
    ch.events.clear()
    _complete(memories_misled=["a"], memories_used=["b"], memories_likely_used=["a", "b"])
    assert ch.counts() == [("a", "misled", 1), ("a", "harm", 1)]
    run = h._row_to_model(ch.row)
    assert (run.memories_used, run.misled, run.likely_used) == (["a"], ["b", "a"], [])


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_report_sent_twice_counts_once_though_the_row_holds_a_part_of_it(
    ledger, monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """500 long keys pass the metadata's limit: the row loses the last of them and the usage
    events answer for those, out of this process's buffer before the row is written."""
    ch = ledger()
    ch.events_landed = False

    async def land(wait_s: float) -> bool:
        assert ch.events_landed or len(ch.versions) == 1
        ch.events_landed = True
        return True

    monkeypatch.setattr(usage, "labels_landed", land)
    keys = [f"{i:03}" + "x" * 200 for i in range(500)]
    for _ in range(2):
        _complete(transport, memories_misled=keys)
    assert [e["event_type"] for e in ch.events] == ["misled", "harm"] * 500
    stored = ch.metadata["memories_misled"]
    assert len(ch.row["metadata"]) <= h._METADATA_LIMIT
    assert stored == keys[: len(stored)] and 30 < len(stored) < 500


def test_a_report_sent_twice_counts_once_while_the_events_are_in_a_buffer(ledger) -> None:
    ch = ledger()
    ch.events_landed = False
    report = {"memories_used": ["a"], "memories_misled": ["b"], "memories_likely_used": ["c"]}
    first, second = _complete(**report), _complete(**report)
    assert (first.used_applied, first.misled_applied, first.likely_used_applied) == (1, 1, 1)
    assert (second.used_applied, second.misled_applied, second.likely_used_applied) == (0, 0, 0)
    assert len(ch.events) == 5


@pytest.mark.parametrize(
    ("labels", "report", "written", "listed", "procedure_runs"),
    [
        # `memory.outcome` with `used`: the close still judges the use.
        (["used"], {}, ["evidence"], "memories_used", 1),
        (["used"], {"status": "failed"}, ["harm"], "memories_used", 1),
        (["used"], {"outcome": "none"}, [], "memories_used", 0),
        # `memory.outcome` or `memory.outcome_run` with `positive`, and the latter with
        # `negative`: judged already.
        (["evidence"], {}, ["used"], "memories_used", 1),
        (["harm"], {}, ["used"], "memories_used", 1),
        (["used", "evidence"], {}, [], "memories_used", 0),
        # `memory.outcome` with `negative`.
        (["harm", "misled"], {}, [], "misled", 0),
    ],
)
def test_a_label_posted_under_the_run_before_its_close_counts_as_the_runs(
    ledger,
    monkeypatch,
    labels: list[str],
    report: dict[str, str],
    written: list[str],
    listed: str,
    procedure_runs: int,
) -> None:
    ch = ledger()
    recorded: list[str] = []

    async def record_run(**run: Any) -> None:
        recorded.append(run["memory_key"])

    monkeypatch.setattr(h.run_feedback, "record_procedure_run", record_run)
    ch.events = [
        {"memory_id": "id-proc", "event_type": label, "event_count": 1, "run_id": "r1"}
        for label in labels
    ]
    out = _complete(memories_used=["proc"], **report)
    assert ch.counts()[len(labels) :] == [("proc", label, 1) for label in written]
    assert (out.used_applied, out.evidence_applied, out.harm_applied, out.misled_applied) == (
        written.count("used"),
        written.count("evidence"),
        written.count("harm"),
        0,
    )
    run = h._row_to_model(ch.row)
    lists = {"memories_used": run.memories_used, "misled": run.misled}
    assert lists == {"memories_used": [], "misled": [], listed: ["proc"]}
    assert recorded == ["proc"] * procedure_runs == ["proc"] * out.procedure_runs_recorded


@pytest.mark.parametrize("named", ["memories_used", "memories_likely_used"])
def test_a_key_the_row_holds_joins_misled_once_memory_outcome_judged_it(ledger, named: str) -> None:
    ch = ledger()
    _complete("mcp", **{named: ["a"]}, memories_misled=["b"])
    ch.events += [
        {"memory_id": "id-a", "event_type": label, "event_count": 1, "run_id": "r1"}
        for label in ("harm", "misled")
    ]
    before = list(ch.events)
    # The report that names it again, and the close after that, write no event.
    for transport in ("mcp", "http"):
        out = _complete(transport, **{named: ["a"]})
        assert (out.used_applied, out.misled_applied, out.likely_used_applied) == (0, 0, 0)
        assert ch.events == before
        run = h._row_to_model(ch.row)
        lists = {"memories_used": run.memories_used, "memories_likely_used": run.likely_used}
        assert lists == {"memories_used": [], "memories_likely_used": [], named: ["a"]}
        assert run.misled == ["b", "a"]


def test_a_delivered_list_leaves_out_none_of_what_the_run_already_reported(ledger) -> None:
    """`memories_delivered` bounds what a call may credit: a key an earlier call reported as
    used or misleading is not left out, and still joins `misled` once it is judged so. One the
    row holds as likely used has yet to earn its `used`."""
    ch = ledger()
    _complete("mcp", memories_used=["a"], memories_misled=["b"], memories_likely_used=["c"])
    report = {"memories_used": ["a", "b", "c", "d"], "memories_delivered": []}
    before, held = list(ch.events), dict(ch.row)
    assert _complete("mcp", **report).undelivered == 2
    assert ch.events == before and ch.row == held
    ch.events += [
        {"memory_id": "id-a", "event_type": label, "event_count": 1, "run_id": "r1"}
        for label in ("harm", "misled")
    ]
    before = list(ch.events)
    assert _complete(**report).undelivered == 2
    assert ch.events == before
    run = h._row_to_model(ch.row)
    assert (run.memories_used, run.misled, run.likely_used) == (["a"], ["b", "a"], ["c"])


def test_an_agents_report_adds_keys_and_the_hooks_close_keeps_them(ledger) -> None:
    ch = ledger(goal="fix CI")
    before = dict(ch.row)
    out = _complete(
        "mcp",
        status="failed",
        final_response="Gave up.",
        confidence=0.4,
        metadata={"pr": 7},
        retain="demote",
        memories_used=["a"],
        used_versions=[9],
        memories_misled=["b"],
    )
    assert (out.status, out.already_closed, out.retain) == ("active", False, "keep")
    # The report's own status judges what it used.
    assert ch.counts() == [
        ("b", "misled", 1),
        ("b", "harm", 1),
        ("a", "used", 1),
        ("a", "harm", 1),
    ]
    assert ch.row == {
        **{k: ch.row[k] for k in ch.row if k not in before},  # the columns' defaults
        **before,
        "memories_used": ["a"],
        "used_versions": [9],
        "metadata": '{"k":1,"memories_misled":["b"]}',
        "version": before["version"] + 1,
    }
    # No session label, and no live state closed.
    assert ch.inserted("session_outcomes_by_user") == ch.inserted("run_state") == []

    end = _complete(outcome="none", memories_likely_used=["a", "c"])
    assert (end.status, end.already_closed, end.likely_used_applied) == ("completed", False, 1)
    run = h._row_to_model(ch.row)
    assert (run.memories_used, run.used_versions) == (["a"], ["9"])
    assert (run.misled, run.likely_used) == (["b"], ["c"])

    # After the session's end a report still adds a misleading key, once.
    for applied in (1, 0):
        late = _complete("mcp", memories_misled=["d"], memories_used=["b"])
        assert (late.status, late.already_closed) == ("completed", True)
        assert (late.misled_applied, late.used_applied) == (applied, 0)
    assert h._row_to_model(ch.row).misled == ["b", "d"]
    assert "closes" not in ch.metadata


def test_a_report_that_adds_no_key_writes_no_row(ledger) -> None:
    ch = ledger()
    out = _complete("mcp", memories_used=["gone"], final_response="Done.")
    assert (out.status, out.used_applied) == ("active", 0)
    assert ch.inserted("agent_runs") == []


def test_a_close_that_lands_during_a_report_stands(ledger, monkeypatch) -> None:
    from server.memory import store as memory_repo

    ch = ledger()

    async def close_then_record(**event: Any) -> None:
        if not ch.events:
            await ch.insert("loom.agent_runs", [_run_row(status="completed", metadata="{}")])
        await ch.record(**event)

    monkeypatch.setattr(memory_repo, "record_usage_event", close_then_record)
    _complete("mcp", memories_misled=["a"])
    assert (ch.row["status"], ch.row["metadata"]) == ("completed", "{}")
    assert ch.counts() == [("a", "misled", 1), ("a", "harm", 1)]


@pytest.mark.parametrize(
    ("transport", "run", "ends"),
    [
        ("mcp", {"environment": "codex"}, False),
        ("mcp", {"environment": "ci"}, True),
        ("mcp", {"metadata": json.dumps({"session_run": SESSION_RUN})}, True),
        ("http", {"environment": "codex"}, True),
    ],
)
def test_only_an_mcp_call_on_a_plugins_run_is_a_report(
    ledger, transport: str, run: dict[str, Any], ends: bool
) -> None:
    """A run begun over MCP names its session's run, whatever environment it says: no hook
    ends it."""
    ch = ledger(**run)
    _complete(transport, memories_used=["a"])
    assert (ch.row["status"] == "completed") is ends


def _id_apart(detail: dict[str, Any], run_id: str) -> str:
    """A refusal's detail with the id it names taken out."""
    return json.dumps(detail, sort_keys=True).replace(run_id, "<id>")


def _session_run(ledger: Callable[..., _Ledger]) -> _Ledger:
    """A ledger whose one run is an MCP session's own: open, and in the caller's scope."""
    metadata = {"implicit": True, "transport": "mcp", "subject": "sa:claude"}
    return ledger(run_id=SESSION_RUN, environment="mcp", metadata=json.dumps(metadata))


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_close_that_names_a_sessions_run_is_answered_as_a_missing_run(
    ledger, transport: str
) -> None:
    """The server alone closes an MCP session's run, which reports nothing. A
    `run.complete` that names its id is answered as one that names an id no run holds,
    with the row in the caller's scope, and before anything is read or written."""
    ch = _session_run(ledger)
    report = {"memories_used": ["a"], "used_versions": [7], "retain": "expire"}
    with pytest.raises(NotFoundError) as held:
        _complete(transport, run_id=SESSION_RUN, **report)
    assert ch.events == [] and ch.calls == []
    assert (len(ch.versions), ch.row["status"], ch.row["memories_used"]) == (1, "active", [])
    ch.versions.clear()
    with pytest.raises(NotFoundError) as absent:
        _complete(transport, run_id="r-none", **report)
    # Nothing in the answer says a row holds the id, or that the id is reserved: the id
    # apart, it is the answer to an ordinary id no row holds.
    assert _id_apart(held.value.to_detail(), SESSION_RUN) == _id_apart(
        absent.value.to_detail(), "r-none"
    )


def test_the_transports_close_lands_on_a_sessions_run(ledger) -> None:
    """The transport's close is not a caller's `run.complete`: it lands on the session's
    run, judges nothing and names itself in `closed_by`."""
    ch = _session_run(ledger)
    assert asyncio.run(h.close_session_run("o", SESSION_RUN, reason="session_end")) is True
    (closed,) = ch.inserted("agent_runs")
    assert (closed["run_id"], closed["status"]) == (SESSION_RUN, "completed")
    assert json.loads(closed["metadata"])["closed_by"] == "mcp_session_end"
    assert ch.events == []


@pytest.mark.parametrize("again", [None, "mcp", "http"])
@pytest.mark.parametrize(("transport", "ends"), [("mcp", True), ("http", False)])
def test_a_run_begun_over_mcp_is_its_agents_to_close_whatever_environment_it_says(
    ledger, transport: str, ends: bool, again: str | None
) -> None:
    """In a connection with no session run the first begin's transport alone tells an agent's
    run from a hook's, whoever begins it again. Only the server says it, and a cut of the
    metadata keeps it."""
    ch = ledger()
    ch.versions.clear()
    metadata = {"begun_over_mcp": not ends, "notes": "x" * h._METADATA_LIMIT}
    _begin(transport, metadata=metadata)
    if again:
        _begin(again, metadata=metadata)
    assert ch.metadata["_truncated"] is True and ch.metadata.get("begun_over_mcp", False) is ends
    _complete("mcp", final_response="Done.", memories_used=["a"])
    closed = ("completed", "Done.") if ends else ("active", "")
    assert (ch.row["status"], ch.row["final_response"]) == closed


@pytest.mark.parametrize("session_run", ["", SESSION_RUN])
@pytest.mark.parametrize("environment", ["claude-code", "codex", "mcp", ""])
def test_an_agents_begin_on_a_plugins_run_leaves_it_the_plugins(
    ledger, environment: str, session_run: str
) -> None:
    """The Codex primer gives the agent the run's id, and an agent may begin it before it
    reports on it. The session run stays on the row, for `run.reliance`."""
    ch = ledger()
    ch.versions.clear()
    _begin("http")
    _begin("mcp", environment=environment, session_run=session_run)
    assert ch.row["environment"] == ch.inserted("run_state")[-1]["client"] == "claude-code"
    assert ch.metadata.get("session_run", "") == session_run
    # A cut of the metadata, and the hook's begin of a resumed session, change neither.
    _begin("http", metadata={"notes": "x" * h._METADATA_LIMIT})
    assert ch.metadata["_truncated"] is True
    assert ch.metadata.get("session_run", "") == session_run
    assert _complete("mcp", memories_used=["a"]).status == ch.row["status"] == "active"
    assert _complete("http").status == ch.row["status"] == "completed"


def test_a_resumed_run_keeps_its_report_and_counts_none_of_it_again(ledger) -> None:
    ch = ledger()
    report = {"memories_used": ["a"], "memories_misled": ["b"], "memories_likely_used": ["c"]}
    _complete(used_versions=[9], **report)
    ch.events.clear()
    ch.events_landed = False
    _begin(metadata={"memories_misled": ["forged"]})
    assert ch.row["status"] == "active"
    out = _complete(**report)
    assert ch.events == [] and out.already_closed is False
    run = h._row_to_model(ch.row)
    assert (run.memories_used, run.used_versions) == (["a"], ["9"])
    assert (run.misled, run.likely_used) == (["b"], ["c"])


def test_only_the_server_writes_the_two_lists(ledger) -> None:
    ch = ledger()
    _complete(metadata={"memories_misled": ["x"], "memories_likely_used": ["y"], "pr": 7})
    assert ch.metadata == {"k": 1, "pr": 7, "retain": "keep"}
    # A build that did not reserve the names stored a client's value as sent.
    odd = _run_row(metadata='{"memories_misled": 3}')
    assert h._row_to_model(odd).misled == []


def test_a_cut_metadata_loses_what_misled_last() -> None:
    keys = [f"{i:02}" + "x" * 96 for i in range(70)]  # about 7,000 characters a list
    lists = {"recalled_keys": keys, "memories_likely_used": keys, "memories_misled": keys}
    fitted = json.loads(h._metadata_json({"pr": 7, **lists}))
    assert (fitted["pr"], fitted["recalled_keys"], fitted["memories_misled"]) == (7, [], keys)
    likely = fitted["memories_likely_used"]
    assert likely == keys[: len(likely)] and 0 < len(likely) < 70
    # Past the limit without the lists, they are kept beside the marker.
    text = h._metadata_json({"notes": "x" * h._METADATA_LIMIT, **lists})
    marked = json.loads(text)
    assert marked["_truncated"] is True and "notes" not in marked
    assert marked["memories_misled"] == keys and len(text) <= h._METADATA_LIMIT


async def test_reliance_marks_the_runs_own_memories(ledger, monkeypatch) -> None:
    lists = {"memories_misled": ["a", "doc"], "memories_likely_used": ["b"]}
    ledger(memories_used=["a"], used_versions=[], metadata=json.dumps(lists))

    async def served(*_: Any, **__: Any) -> list[Served]:
        items = [("n", MEMORY, "a"), ("n", MEMORY, "b"), ("m", MEMORY, "a"), ("n", DOCUMENT, "doc")]
        return [Served(*item, [("", 1, False)], T0) for item in items]

    async def kept(*_: Any) -> bool:
        return True

    async def readable(org: str, namespace: str, named: list[str]) -> list[str]:
        return [namespace, *named]

    monkeypatch.setattr(h.runs_store, "receipted_items", served)
    monkeypatch.setattr(h.runs_store, "receipts_kept_by", kept)
    # Another namespace the call names holds a memory item of a reported key.
    monkeypatch.setattr(h, "readable_namespaces", readable)
    asked = RunRelianceInput(org="o", namespace="n", run_id="r1", namespaces=["m"])
    out = await h.handle_run_reliance(asked)
    assert [(i.namespace, i.key, i.state, i.misled, i.likely_used) for i in out.items] == [
        ("n", "a", "reported", True, False),
        ("n", "b", "returned", False, True),
        ("m", "a", "returned", False, False),
        ("n", "doc", "returned", False, False),
    ]


@pytest.mark.parametrize(
    ("outcome", "consumer", "events"),
    [
        ("negative", "", [("harm", 3), ("misled", 1)]),
        ("positive", "", [("evidence", 3)]),
        ("positive", UI_CONSUMER, [("evidence", 3), ("used", 3)]),
        ("used", UI_CONSUMER, [("used", 3)]),
    ],
)
async def test_memory_outcome_labels_a_misleading_memory_and_a_persons_confirmation(
    monkeypatch, outcome: str, consumer: str, events: list[tuple[str, int]]
) -> None:
    from server.memory import store as memory_repo
    from server.memory.app.ops import handle_memory_outcome

    written: list[tuple[str, int]] = []

    async def record(**event: Any) -> None:
        written.append((event["event_type"], event["event_count"]))

    async def get_by_id(memory_id: str, **_: Any) -> Any:
        return SimpleNamespace(memory_id=memory_id, namespace="n", evidence_count=0)

    ch = RecordingCH(strict=False)
    ch.install(monkeypatch)
    monkeypatch.setattr(memory_repo, "record_usage_event", record)
    monkeypatch.setattr(memory_repo, "get_by_id", get_by_id)
    before = current_consumer()
    set_current_consumer(consumer)
    try:
        out = await handle_memory_outcome(
            MemoryOutcomeInput(org="o", namespace="n", memory_id="id-a", outcome=outcome, weight=3)
        )
    finally:
        set_current_consumer(before)
    assert out.recorded and written == events
