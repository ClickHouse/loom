"""A consumer census holds each bot's ops against this build's maturities: `check` fails a
run-time call of an experimental op with no disposition, naming the bot and the op, and
`judge_calls` fails a migrated bot's ledger calls that its census does not cover. The
ledger read scopes by org and finds a bot by its column or by its subject."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from server.cli import app, contracts
from server.insights.store import principal_calls
from server.operations.consumer_census import (
    MAX_FILE_BYTES,
    CensusPrincipal,
    ConsumerCensus,
    Finding,
    OpCalls,
    check,
    judge_calls,
    load,
)
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "consumer_census.yaml"
BOT = "example-support-bot"

# Ops the fixture does not name, so its entries never stand in for a test's.
_NAMED = {entry.op for p in load(FIXTURE).principals for entry in p.ops}
EXPERIMENTAL, OTHER_EXPERIMENTAL = [
    o.name for o in ALL_OPERATIONS if o.maturity == "experimental" and o.name not in _NAMED
][:2]
PINNED = next(o.name for o in ALL_OPERATIONS if o.maturity == "stable" and o.contract >= 1)
UNPINNED = next(o.name for o in ALL_OPERATIONS if o.maturity == "stable" and o.contract == 0)


def _principal(*ops: dict[str, Any]) -> dict[str, Any]:
    return {"principal": BOT, "org": "acme", "migrated": True, "ops": list(ops)}


def _census(*ops: dict[str, Any]) -> ConsumerCensus:
    return ConsumerCensus.model_validate({"version": 1, "principals": [_principal(*ops)]})


def _written(tmp_path: Path, document: Any) -> Path:
    path = tmp_path / "census.yaml"
    path.write_text(yaml.safe_dump(document))
    return path


def _codes(findings: list[Finding]) -> list[tuple[str, str]]:
    return [(f.op, f.code) for f in findings]


def _at(day: int) -> datetime:
    return datetime(2027, 1, day, 12, tzinfo=UTC)


def _calls(op: str, *, last: int = 9) -> OpCalls:
    return OpCalls(op, 3, _at(1), _at(last))


def test_the_fixture_census_passes_the_check_and_names_every_disposition(
    capsys: pytest.CaptureFixture[str],
) -> None:
    census = load(FIXTURE)

    assert check(census, ops=OPERATIONS_BY_NAME) == []
    named = {e.disposition for p in census.principals for e in p.ops} - {None}
    assert named == {"stable", "remapped", "migration_time", "optional_until_adopted"}
    assert app.main(["contracts", "check", "--census", str(FIXTURE)]) == 0
    assert capsys.readouterr().out == ""


def test_a_run_time_experimental_op_with_no_disposition_fails_naming_the_bot_and_op(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    census = _census({"op": EXPERIMENTAL}, {"op": UNPINNED}, {"op": PINNED})

    [finding] = check(census, ops=OPERATIONS_BY_NAME)
    assert (finding.principal, finding.op, finding.code) == (BOT, EXPERIMENTAL, "no_disposition")
    path = _written(tmp_path, census.model_dump(mode="json"))
    assert app.main(["contracts", "check", "--census", str(path)]) == 1
    assert capsys.readouterr().out == f"{finding.line()}\n"
    assert finding.line().startswith(f"{BOT}\t{EXPERIMENTAL}\tno_disposition\t{BOT} calls")


def test_a_disposition_this_build_does_not_bear_out_is_a_finding() -> None:
    census = _census(
        {"op": EXPERIMENTAL, "disposition": "stable"},
        {"op": UNPINNED, "disposition": "stable"},
        {
            "op": OTHER_EXPERIMENTAL,
            "disposition": "remapped",
            "remapped_to": EXPERIMENTAL,
            "parity_check": "tests/test_bot.py::test_remap",
        },
        {"op": "memory.no_such_op"},
        {"op": PINNED, "maturity": "experimental"},
    )

    findings = check(census, ops=OPERATIONS_BY_NAME)

    assert _codes(findings) == [
        (EXPERIMENTAL, "not_stable"),
        (UNPINNED, "not_stable"),
        (OTHER_EXPERIMENTAL, "remap_not_stable"),
        ("memory.no_such_op", "unknown_op"),
        (PINNED, "maturity_stale"),
    ]
    assert findings[0].message.endswith("but is experimental in this build")
    assert findings[1].message.endswith("but is stable with no contract in this build")


def test_a_migration_time_op_called_after_its_window_counts_as_run_time() -> None:
    entry = {
        "op": EXPERIMENTAL,
        "use": "migration_time",
        "disposition": "migration_time",
        "reason": "loads the history once",
        "window_end": "2027-01-10",
    }
    p = CensusPrincipal.model_validate(_principal(entry))

    rows, findings = judge_calls(p, [_calls(EXPERIMENTAL, last=12)], ops=OPERATIONS_BY_NAME)

    assert _codes(findings) == [(EXPERIMENTAL, "window_passed"), (EXPERIMENTAL, "no_disposition")]
    assert [(r.op, r.calls, r.verdict) for r in rows] == [(EXPERIMENTAL, 3, "window_passed")]
    within = judge_calls(p, [_calls(EXPERIMENTAL, last=9)], ops=OPERATIONS_BY_NAME)
    assert within[1] == [] and within[0][0].verdict == "ok"


def test_a_called_experimental_op_out_of_the_census_is_a_finding_a_stable_one_not() -> None:
    p = CensusPrincipal.model_validate(_principal())

    rows, findings = judge_calls(
        p, [_calls(EXPERIMENTAL), _calls(UNPINNED)], ops=OPERATIONS_BY_NAME
    )

    assert _codes(findings) == [(EXPERIMENTAL, "not_in_census")]
    assert findings[0].message == (
        f"{BOT} called {EXPERIMENTAL} 3 times since 2027-01-01T12:00:00Z; it is not in the census"
    )
    assert {r.op: r.verdict for r in rows} == {EXPERIMENTAL: "not_in_census", UNPINNED: "ok"}


def test_a_migrated_bot_calling_only_what_its_census_covers_has_no_finding() -> None:
    p = CensusPrincipal.model_validate(
        _principal(
            {"op": PINNED, "disposition": "stable"},
            {"op": UNPINNED},
            {
                "op": EXPERIMENTAL,
                "disposition": "remapped",
                "remapped_to": UNPINNED,
                "parity_check": "tests/test_bot.py::test_remap",
            },
            {
                "op": OTHER_EXPERIMENTAL,
                "use": "migration_time",
                "disposition": "migration_time",
                "reason": "loads the history once",
                "window_end": date(2027, 1, 10),
            },
        )
    )
    calls = [_calls(PINNED), _calls(UNPINNED), _calls(OTHER_EXPERIMENTAL, last=10)]

    rows, findings = judge_calls(p, calls, ops=OPERATIONS_BY_NAME)

    assert findings == []
    # The remapped op is listed, not called.
    assert {(r.op, r.calls, r.last_ts, r.verdict) for r in rows if r.op == EXPERIMENTAL} == {
        (EXPERIMENTAL, 0, None, "ok")
    }


def test_a_remapped_or_optional_experimental_op_still_called_is_a_finding() -> None:
    p = CensusPrincipal.model_validate(
        _principal(
            {
                "op": EXPERIMENTAL,
                "disposition": "remapped",
                "remapped_to": UNPINNED,
                "parity_check": "tests/test_bot.py::test_remap",
            },
            {"op": OTHER_EXPERIMENTAL, "disposition": "optional_until_adopted"},
        )
    )

    _, findings = judge_calls(
        p, [_calls(EXPERIMENTAL), _calls(OTHER_EXPERIMENTAL)], ops=OPERATIONS_BY_NAME
    )

    assert _codes(findings) == [
        (EXPERIMENTAL, "remap_pending"),
        (OTHER_EXPERIMENTAL, "optional_adopted"),
    ]


def _ops(n: int) -> list[dict[str, Any]]:
    return [{"op": f"memory.op_{chr(97 + i // 26)}{chr(97 + i % 26)}"} for i in range(n)]


@pytest.mark.parametrize(
    ("document", "refused"),
    [
        ({"version": 1, "principals": [_principal(), _principal()]}, "listed twice"),
        ({"version": 1, "principals": [_principal({"op": PINNED, "owner": "x"})]}, "owner"),
        ({"version": 1, "principals": [_principal({"op": PINNED}, {"op": PINNED})]}, "twice"),
        (
            {
                "version": 1,
                "principals": [
                    _principal(
                        {
                            "op": EXPERIMENTAL,
                            "use": "migration_time",
                            "disposition": "migration_time",
                            "window_end": "2027-01-10",
                        }
                    )
                ],
            },
            "needs reason",
        ),
        (
            {
                "version": 1,
                "principals": [_principal({"op": EXPERIMENTAL, "use": "migration_time"})],
            },
            "go together",
        ),
        ({"version": 1, "principals": [_principal(*_ops(501))]}, "at most 500"),
    ],
    ids=["principal-twice", "unknown-key", "op-twice", "no-reason", "use-alone", "501-ops"],
)
def test_load_refuses_a_census_past_its_shape(
    tmp_path: Path, document: dict[str, Any], refused: str
) -> None:
    path = _written(tmp_path, document)

    with pytest.raises(ValueError, match=refused) as raised:
        load(path)
    assert str(raised.value).startswith(f"{path}: principals")


def test_load_refuses_a_file_over_its_size_unparsed(tmp_path: Path) -> None:
    path = tmp_path / "census.yaml"
    path.write_bytes(b"#" * (MAX_FILE_BYTES + 1))

    with pytest.raises(ValueError, match="larger than"):
        load(path)


def test_the_report_fails_a_migrated_bot_on_an_experimental_call_and_reads_its_org_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    row = {"calls": 2, "first_ts": datetime(2027, 1, 2), "last_ts": datetime(2027, 1, 3)}
    ch = RecordingCH().on(
        "GROUP BY operation",
        [{"operation": EXPERIMENTAL, **row}, {"operation": "search.query", **row}],
        times=1,
    )
    ch.on("GROUP BY operation", [])
    monkeypatch.setattr(contracts, "run_connected", lambda run, **_: asyncio.run(run(ch)))

    code = app.main(["contracts", "report", "--census", str(FIXTURE)])

    out, err = capsys.readouterr()
    assert code == 1
    assert f"{BOT}\t{EXPERIMENTAL}\texperimental\t-\t2\t2027-01-03T00:00:00Z\tnot_in_census" in out
    assert err.startswith(f"{BOT}\t{EXPERIMENTAL}\tnot_in_census\t")
    reads = [(s.params["org"], s.params["bot"], s.params["days"]) for s in ch.calls]
    assert reads == [("acme", BOT, 14), ("acme", "example-digest-bot", 14)]


def test_the_report_fails_closed_when_the_ledger_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def unread(run: Any, **_: Any) -> Any:
        run(None).close()  # the coroutine the command built, never awaited
        raise ConnectionError("connection refused")

    monkeypatch.setattr(contracts, "run_connected", unread)

    code = app.main(["contracts", "report", "--census", str(FIXTURE), "--json"])

    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert err == "the call ledger could not be read: ConnectionError: connection refused\n"


def _event(
    org: str, operation: str, *, table: str = "agent_events", ts: str = "now64(3)", **columns: str
) -> str:
    # A request id of its own: the table drops a repeat of an identical insert.
    row = {"org": org, "namespace": "ns", "agent": "a", "operation": operation}
    row |= {"kind": "request", "request_id": str(uuid.uuid4()), **columns}
    values = ", ".join(f"'{v}'" for v in row.values())
    return f"INSERT INTO loom.{table} ({', '.join(row)}, ts) VALUES ({values}, {ts})"


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_ledger_read_finds_a_bot_by_column_or_subject_in_its_org_and_window() -> None:
    sa = f"sa:{BOT}"
    ch = LocalCH(
        ddl("agent_events"),
        ddl("agent_events_private"),
        _event("acme", "memory.keys", bot=BOT),
        _event("acme", "search.query", subject=sa),
        _event("acme", "memory.get", subject=f"{sa}:triage"),
        _event("acme", "knowledge.get", subject="ana@example.com", impersonated_by=sa),
        # A call that read a mirror, kept in the private stream alone.
        _event(
            "acme",
            "search.query",
            table="agent_events_private",
            namespace="acl-0123456789abcdef01234567",
            bot=BOT,
        ),
        _event("globex", "memory.statuses", bot=BOT),
        _event("acme", "worker.extraction_queue.pass", bot=BOT, kind="worker"),
        _event("acme", "memory.list", subject=f"{sa}2"),
        _event("acme", "insights.query", bot=BOT, ts="now64(3) - toIntervalDay(20)"),
    )

    rows = await principal_calls.principal_op_calls(ch, org="acme", bot=BOT, days=14)

    assert [(op, calls) for op, calls, *_ in rows] == [
        ("knowledge.get", 1),
        ("memory.get", 1),
        ("memory.keys", 1),
        ("search.query", 2),
    ]
