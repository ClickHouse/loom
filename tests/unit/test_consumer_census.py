"""A consumer census holds each bot's ops against this build's maturities: `check` fails a
run-time call of an experimental op with no disposition, naming the bot and the op, and
`judge_calls` fails a migrated bot's ledger calls that its census does not cover. The
report refuses a bot the registry does not hold in its census org, reads each org's ledger
once, finding a bot by its column or by its subject, and prints no report from a registry
or ledger it could not read whole, when it cannot connect, or when its shutdown fails after
the reads, naming no store then. Both commands exit 2 on a census they cannot read or
refuse."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from server.auth import machines
from server.cli import app, contracts
from server.cli._ch import ClickHouseUnreachable
from server.core.pg import AuthorityMismatch
from server.core.retirement import UNFINISHED
from server.insights.app.provider_command import unfinished_line
from server.insights.store import principal_calls
from server.operations.consumer_census import (
    MAX_FILE_BYTES,
    CensusPrincipal,
    ConsumerCensus,
    Finding,
    check,
    judge_calls,
    load,
)
from server.operations.registry import ALL_OPERATIONS, OPERATIONS_BY_NAME
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "consumer_census.yaml"
BOT, DIGEST = "example-support-bot", "example-digest-bot"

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


def _calls(op: str, *, last: int = 9) -> principal_calls.OpCallsRow:
    return principal_calls.OpCallsRow(op, 3, _at(1), _at(last))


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
        f"{BOT} called {EXPERIMENTAL} 3 times since 2027-01-01T12:00:00+00:00; it is not in the census"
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


def test_a_name_this_build_has_no_op_of_is_listed_and_not_judged() -> None:
    p = CensusPrincipal.model_validate(_principal({"op": "memory.no_such_op"}))

    rows, findings = judge_calls(p, [_calls("mcp.initialize")], ops=OPERATIONS_BY_NAME)

    assert findings == []
    assert [(r.op, r.maturity, r.calls, r.verdict) for r in rows] == [
        ("mcp.initialize", None, 3, None),
        ("memory.no_such_op", None, 0, None),
    ]
    # `--json` carries an absent value as null, the tab line as '-'.
    unknown = rows[1].as_dict()
    assert [unknown[k] for k in ("maturity", "disposition", "last_ts", "verdict")] == [None] * 4
    assert rows[1].line() == f"{BOT}\tmemory.no_such_op\t-\t-\t0\t-\t-"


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


@pytest.mark.parametrize("command", ["check", "report"])
@pytest.mark.parametrize(
    ("text", "refused"),
    [
        (None, "No such file"),
        ("version: 1\nprincipals: [\n", "not YAML"),
        ("version: 2\nprincipals: []\n", "version: Input should be 1"),
    ],
    ids=["missing", "not-yaml", "refused"],
)
def test_both_commands_exit_2_naming_a_census_they_cannot_read_or_refuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    text: str | None,
    refused: str,
) -> None:
    path = tmp_path / "census.yaml"
    if text is not None:
        path.write_text(text)
    connected: list[Any] = []
    monkeypatch.setattr(contracts, "run_connected", lambda run, **_: connected.append(run))

    code = app.main(["contracts", command, "--census", str(path)])

    out, err = capsys.readouterr()
    assert (code, out, connected) == (2, "", [])
    assert err.startswith("  ✗ ")
    assert str(path) in err
    assert refused in err


def _registry(ch: RecordingCH, **orgs: str) -> RecordingCH:
    """`ch` answering the bot registry's read with `orgs`, each bot's org by name."""
    return ch.on("loom.machine_identities", [{"name": n, "org": o} for n, o in orgs.items()])


def _report(ch: RecordingCH, monkeypatch: pytest.MonkeyPatch, *argv: str) -> int:
    monkeypatch.setattr(contracts, "run_connected", lambda run, **_: asyncio.run(run(ch)))
    return app.main(["contracts", "report", *argv])


def test_the_report_fails_a_migrated_bot_and_reads_each_org_once_for_its_own_bots(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    row = {
        "caller": BOT,
        "calls": 2,
        "first_ts": datetime(2027, 1, 2),
        "last_ts": datetime(2027, 1, 3),
    }
    acme = [{"operation": EXPERIMENTAL, **row}, {"operation": "search.query", **row}]
    ch = _registry(RecordingCH(), **{BOT: "acme", DIGEST: "globex"})
    ch.on("GROUP BY caller", lambda _sql, params: acme if params["org"] == "acme" else [])

    code = _report(ch, monkeypatch, "--census", str(FIXTURE))

    out, err = capsys.readouterr()
    assert code == 1
    assert (
        f"{BOT}\t{EXPERIMENTAL}\texperimental\t-\t2\t2027-01-03T00:00:00+00:00\tnot_in_census"
        in out
    )
    assert f"{DIGEST}\tinsights.query\tstable\t-\t0\t-\tok" in out
    assert err.startswith(f"{BOT}\t{EXPERIMENTAL}\tnot_in_census\t")
    [registry, *reads] = ch.calls
    assert registry.params == {"names": [BOT, DIGEST]}
    ledger = [(s.params["org"], s.params["bots"], s.params["days"]) for s in reads]
    assert ledger == [("acme", [BOT], 14), ("globex", [DIGEST], 14)]


@pytest.mark.parametrize(
    ("orgs", "refused"),
    [
        ({DIGEST: "globex"}, f"{BOT} is not a registered bot"),
        ({BOT: "globex", DIGEST: "globex"}, f"{BOT} is a bot of org globex, not acme"),
    ],
    ids=["unregistered", "other-org"],
)
def test_the_report_refuses_a_bot_the_registry_does_not_hold_in_its_org_unread(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    orgs: dict[str, str],
    refused: str,
) -> None:
    ch = _registry(RecordingCH(), **orgs)

    code = _report(ch, monkeypatch, "--census", str(FIXTURE))

    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert err == f"  ✗ {FIXTURE}: {refused}\n"
    assert [s.params for s in ch.calls] == [{"names": [BOT, DIGEST]}]  # no ledger read


def _refused(_sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
    raise ConnectionError("connection refused")


def test_the_report_fails_closed_when_the_ledger_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = _registry(RecordingCH(), **{BOT: "acme", DIGEST: "globex"}).on("GROUP BY caller", _refused)

    code = _report(ch, monkeypatch, "--census", str(FIXTURE), "--json")

    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert err == "the call ledger could not be read: ConnectionError: connection refused\n"


@pytest.mark.parametrize(
    ("error", "printed"),
    [
        (
            ConnectionError("connection refused"),
            "the report's stores could not be read: ConnectionError: connection refused",
        ),
        (
            ClickHouseUnreachable("  ✗ could not connect to ClickHouse at ch.example.com:8123"),
            "  ✗ could not connect to ClickHouse at ch.example.com:8123",
        ),
        (
            AuthorityMismatch("this ClickHouse records no Postgres authority"),
            "  ✗ this ClickHouse records no Postgres authority",
        ),
    ],
    ids=["check-failed", "unreachable", "other-deployment"],
)
def test_a_report_that_fails_before_its_reads_names_no_store_it_did_not_read(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
    printed: str,
) -> None:
    def unconnected(run: Any, **_: Any) -> Any:
        run(None).close()  # the coroutine the command built, never awaited
        raise error

    monkeypatch.setattr(contracts, "run_connected", unconnected)

    code = app.main(["contracts", "report", "--census", str(FIXTURE), "--json"])

    assert (code, *capsys.readouterr()) == (2, "", f"{printed}\n")


def test_the_report_names_the_registry_when_the_registry_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = RecordingCH().on("loom.machine_identities", _refused)

    code = _report(ch, monkeypatch, "--census", str(FIXTURE))

    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert err == "the bot registry could not be read: ConnectionError: connection refused\n"
    assert len(ch.calls) == 1  # no ledger read


@pytest.mark.parametrize("unfinished", [True, False], ids=["unfinished", "other"])
def test_a_shutdown_that_fails_after_the_reads_names_neither_store(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], unfinished: bool
) -> None:
    error = RuntimeError("Native command buffers did not flush")
    if unfinished:
        error.add_note(UNFINISHED)
    ch = _registry(RecordingCH(), **{BOT: "acme", DIGEST: "globex"}).on("GROUP BY caller", [])

    def shutdown_failed(run: Any, **_: Any) -> Any:
        asyncio.run(run(ch))
        raise error

    monkeypatch.setattr(contracts, "run_connected", shutdown_failed)

    code = app.main(["contracts", "report", "--census", str(FIXTURE)])

    # A shutdown left unfinished prints the line that names the command retiring it.
    printed = (
        (1, f"  ✗ {unfinished_line(error)}")
        if unfinished
        else (2, f"the report's stores could not be read: RuntimeError: {error}")
    )
    assert (code, *capsys.readouterr()) == (printed[0], "", f"{printed[1]}\n")
    assert len(ch.calls) == 3  # the registry, then each org's ledger


def _ledger_of(n: int) -> list[dict[str, Any]]:
    """`n` ops one bot called, as the ledger read answers them."""
    ts = datetime(2027, 1, 2)
    return [
        {
            "caller": BOT,
            "operation": f"memory.op_{i:04d}",
            "calls": 1,
            "first_ts": ts,
            "last_ts": ts,
        }
        for i in range(n)
    ]


def test_a_ledger_past_its_bound_for_a_bot_is_refused_not_judged_in_part(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bound = principal_calls.MAX_OPERATIONS
    whole = RecordingCH().on("GROUP BY caller", _ledger_of(bound))
    past = _registry(RecordingCH(), **{BOT: "acme", DIGEST: "globex"})
    past.on("GROUP BY caller", _ledger_of(bound + 1))

    read = asyncio.run(principal_calls.op_calls_by_bot(whole, org="acme", bots=[BOT], days=14))
    assert len(read[BOT]) == bound
    refused = f"the ledger names more than {bound} operations for {BOT}"
    with pytest.raises(ValueError, match=refused):
        asyncio.run(principal_calls.op_calls_by_bot(past, org="acme", bots=[BOT], days=14))
    code = _report(past, monkeypatch, "--census", str(FIXTURE))

    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert err == f"the call ledger could not be read: ValueError: {refused}\n"


def test_the_report_of_one_principal_reads_its_bot_and_its_org_alone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = _registry(RecordingCH(), **{DIGEST: "globex"}).on("GROUP BY caller", [])

    code = _report(ch, monkeypatch, "--census", str(FIXTURE), "--principal", DIGEST, "--json")

    out, err = capsys.readouterr()
    assert (code, err) == (0, "")
    [registry, ledger] = ch.calls
    assert registry.params == {"names": [DIGEST]}
    assert (ledger.params["org"], ledger.params["bots"]) == ("globex", [DIGEST])
    [digest] = json.loads(out)["principals"]
    assert digest["principal"] == DIGEST
    # An op not called, with no disposition: null in the document, not '-'.
    [listed] = [r for r in digest["rows"] if r["op"] == "insights.query"]
    assert (listed["disposition"], listed["calls"], listed["last_ts"]) == (None, 0, None)


def test_the_report_refuses_a_principal_its_census_does_not_name(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = RecordingCH()

    code = _report(ch, monkeypatch, "--census", str(FIXTURE), "--principal", "example-other-bot")

    out, err = capsys.readouterr()
    assert (code, out) == (2, "")
    assert err == f"  ✗ {FIXTURE}: no principal example-other-bot\n"
    assert ch.calls == []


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
async def test_the_ledger_read_finds_each_bot_by_column_or_subject_in_its_org_and_window() -> None:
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
        _event("acme", "memory.import", subject=f"sa:{DIGEST}"),
        # The one bot the ledger names behind a call, not the one it acted for.
        _event("acme", "memory.set", bot="example-other-bot", impersonated_by=sa),
        _event("globex", "memory.statuses", bot=BOT),
        _event("acme", "worker.extraction_queue.pass", bot=BOT, kind="worker"),
        _event("acme", "memory.list", subject=f"{sa}2"),
        _event("acme", "insights.query", bot=BOT, ts="now64(3) - toIntervalDay(20)"),
    )

    called = await principal_calls.op_calls_by_bot(ch, org="acme", bots=[BOT, DIGEST], days=14)

    assert {bot: [(r.op, r.calls) for r in rows] for bot, rows in called.items()} == {
        BOT: [("knowledge.get", 1), ("memory.get", 1), ("memory.keys", 1), ("search.query", 2)],
        DIGEST: [("memory.import", 1)],
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_registry_read_names_each_bots_latest_org_disabled_or_not() -> None:
    ch = LocalCH(
        ddl("machine_identities"),
        "INSERT INTO loom.machine_identities (name, org, active, version) VALUES "
        f"('{BOT}', 'acme', 1, 1), ('{BOT}', 'globex', 1, 2), ('{DIGEST}', 'globex', 0, 1), "
        "('example-other-bot', 'acme', 1, 1)",
    )

    held = await machines.orgs_of([BOT, DIGEST, "example-unknown-bot"], ch=ch)

    assert held == {BOT: "globex", DIGEST: "globex"}
