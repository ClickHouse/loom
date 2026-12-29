"""The knowledge reports' Postgres erasure step, `pg_reports.delete`
(server/erasure/store/steps_pg.py): where it runs in the saga and under which authority,
its pages (each a transaction that bounds its lock wait, takes the org's report lock alone,
reads a page of its scope and keeps the leading rows up to ERASE_PAGE_BYTES), what a user's
page does to each report, and how the census, the in-use check and the failover guard find
a user's reports by the names they hold. A page that holds reports whose keys name the user
while none of their names does writes its other reports and then fails the step with a
reason that counts them and names none, which the ledger keeps whole; the server log names
them in one line within the bound on listed names, and the saga's own line names none.
What the statements do to rows is in tests/integration/test_pg_reports_erasure.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import authority_copy, pg
from server.core.errors import BackendUnavailableError
from server.erasure.app import saga, saga_steps
from server.erasure.domain.failure_reason import (
    ABANDONED_REASON_PREFIX,
    LAST_REASON_SEP,
    shown_reason,
)
from server.erasure.store import mutations, org_scope, steps_pg
from server.knowledge.domain import reports as rules
from server.settings import settings
from tests.unit._pg_counts import counting, on_a_bitmap_read
from tests.unit.test_erasure_census_tail import _run as _run_saga

STEP = "pg_reports.delete"
DECLINED = rules.resolution_action_text("declined", "", "not a meeting of yours")
EXCLUDED = rules.resolution_action_text("excluded", "", "")
LOCK = f"SELECT pg_advisory_xact_lock({pg.REPORTS_LOCK_KEY})"
# The bytes of the longest list of names a line holds, as `quoted_name` bounds one name.
LISTED_BYTES = 2_046


@pytest.mark.parametrize("steps", [saga_steps.USER_STEPS, saga_steps.NAMESPACE_STEPS])
def test_the_step_follows_the_clickhouse_steps_and_precedes_the_learnings_under_postgres(
    steps: tuple[tuple[str, Any], ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the ClickHouse reports' and corrections' steps, and before the learnings
    step."""
    names = [s[0] for s in steps]
    assert names.index("knowledge_reports.delete") < names.index(STEP)
    assert names.index("corrections.delete") < names.index(STEP)
    assert names.index(STEP) < names.index("pg_learnings.delete")
    assert STEP in saga_steps.PG_ONLY_STEPS
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert STEP in [s[0] for s in saga_steps.authority_steps(steps)]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    assert STEP not in [s[0] for s in saga_steps.authority_steps(steps)]


def test_the_table_is_counted_held_dated_and_deleted_with_its_org() -> None:
    assert steps_pg.PG_CENSUS["pg:loom.knowledge_reports"] == STEP
    assert "pg:loom.knowledge_reports" in steps_pg.pg_census("user_id")
    assert "loom.knowledge_reports" in steps_pg.PG_IN_USE_TABLES
    assert steps_pg._WRITE_TIMES["loom.knowledge_reports"] == "updated_at"
    # A failover's guard reads the user's spellings for the step.
    assert STEP in steps_pg.SPELLING_STEPS
    batch = next(b for b in org_scope.PG_ORG_BATCHES if b.table == "loom.knowledge_reports")
    assert batch.keys == (("namespace", "text"), ("report_id", "text"))
    assert authority_copy.TABLE_CLASSES["knowledge_reports"] == "empty by design"


class _Conn:
    """A dedicated connection that records each transaction's statements and answers the
    page reads from scripted pages, in order. `undone` holds the transactions an error
    left: a connection commits a transaction block that ends and rolls back one an error
    leaves."""

    def __init__(self, pages: list[list[dict[str, Any]]]) -> None:
        self.pages = pages
        self.transactions: list[list[tuple[str, tuple[Any, ...]]]] = []
        self.undone: list[list[tuple[str, tuple[Any, ...]]]] = []
        self.in_tx = False

    @contextlib.asynccontextmanager
    async def _tx(self) -> AsyncIterator[None]:
        assert not self.in_tx
        self.in_tx = True
        self.transactions.append([])
        try:
            yield
        except BaseException:
            self.undone.append(self.transactions[-1])
            raise
        finally:
            self.in_tx = False

    def transaction(self) -> contextlib.AbstractAsyncContextManager[None]:
        return self._tx()

    def _record(self, sql: str, args: tuple[Any, ...]) -> None:
        assert self.in_tx, sql  # every statement of the step is in a page's transaction
        self.transactions[-1].append((sql, args))

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self._record(sql, args)
        return self.pages.pop(0) if self.pages else []

    async def execute(self, sql: str, *args: Any) -> str:
        self._record(sql, args)
        return f"DELETE {len(args[-1])}" if sql.startswith("DELETE") else "OK"


def _run(monkeypatch: pytest.MonkeyPatch, conn: _Conn) -> None:
    @contextlib.asynccontextmanager
    async def _dedicated(**kw: Any) -> AsyncIterator[_Conn]:
        assert kw == {"session_class": "long"}
        yield conn

    async def _mark(c: Any, org: str) -> None:
        await c.execute("MARK", org)

    monkeypatch.setattr(pg, "dedicated", _dedicated)
    monkeypatch.setattr(steps_pg, "_mark_step", _mark)


def _locked(tx: list[tuple[str, tuple[Any, ...]]]) -> list[tuple[str, tuple[Any, ...]]]:
    """A transaction's statements after its lock, which must open it: its wait bounded
    first, then the org's lock alone."""
    assert tx[0][0] == f"SET LOCAL lock_timeout = {int(settings.pg_commit_lock_timeout_ms)}"
    assert tx[1] == (LOCK, ("o",))
    return tx[2:]


def _planned(tx: list[tuple[str, tuple[Any, ...]]]) -> list[tuple[str, tuple[Any, ...]]]:
    """A user page's read and writes after its lock: the read alone runs under the settings
    that keep it on the GIN index with a plan for the user's keys."""
    bitmap_read, read, scans_back, *writes = _locked(tx)
    assert (bitmap_read, scans_back) == ((steps_pg._BITMAP_READ, ()), (steps_pg._SCANS_BACK, ()))
    return [read, *writes]


def _ids(n: int, size: int, start: int = 0) -> list[dict[str, Any]]:
    return [{"report_id": f"r{start + i:04}", "size": size} for i in range(n)]


def test_a_namespace_run_cuts_each_page_at_its_bytes_and_goes_on_after_the_last_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five reports of a third of the bound: a page keeps three, the next reads after the
    third. A row past the bound is a page alone. The last transaction takes the lock again
    and marks the step."""
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 5)
    third = steps_pg.ERASE_PAGE_BYTES // 3
    big = [{"report_id": "r9000", "size": steps_pg.ERASE_PAGE_BYTES * 2}]
    conn = _Conn([_ids(5, third), [*_ids(2, third, 3), *big], big, []])
    _run(monkeypatch, conn)
    assert asyncio.run(steps_pg.delete_pg_reports_by_namespace("o", "ns")) == 3 + 2 + 1
    pages = [_locked(tx) for tx in conn.transactions]
    (read, cursor), (drop, kept) = pages[0][0], pages[0][1]
    assert read == steps_pg._REPORTS_NS_PAGE and cursor == ("o", "ns", "", 5)
    assert drop == steps_pg._DROP_NS_REPORTS and kept == ("o", "ns", ["r0000", "r0001", "r0002"])
    assert pages[1][0][1] == ("o", "ns", "r0002", 5)
    assert pages[1][1][1] == ("o", "ns", ["r0003", "r0004"])
    assert pages[2][0][1] == ("o", "ns", "r0004", 5)
    assert pages[2][1][1] == ("o", "ns", ["r9000"])
    # The page that read one row and kept it was the last; then the mark.
    assert len(pages) == 4 and pages[3] == [("MARK", ("o",))]


@pytest.mark.parametrize("scope", ["namespace", "user_id"])
def test_a_full_page_goes_on_when_the_page_setting_rises_during_it(
    scope: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A walk reads `pg_erasure_page_rows` once: a page that read the limit it asked for
    is not taken for the last when an operator raises the setting while it runs."""
    monkeypatch.setattr(settings, "pg_erasure_page_rows", 2)
    if scope == "namespace":
        pages = [_ids(2, 1), _ids(2, 1, 2), _ids(1, 1, 4)]
    else:
        pages = [[_report(f"r{i}", reporter="u1") for i in ids] for ids in ([0, 1], [2, 3], [4])]
    conn = _Conn(pages)
    read = conn.fetch

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        monkeypatch.setattr(settings, "pg_erasure_page_rows", 10)
        return await read(sql, *args)

    monkeypatch.setattr(conn, "fetch", fetch)
    _run(monkeypatch, conn)
    if scope == "namespace":
        erased = steps_pg.delete_pg_reports_by_namespace("o", "ns")
    else:
        erased = steps_pg.delete_pg_reports_by_user("o", ["u1"])
    assert asyncio.run(erased) == 5
    page_reads = (steps_pg._REPORTS_NS_PAGE, steps_pg._REPORTS_USER_PAGE)
    limits = [args[-1] for tx in conn.transactions for sql, args in tx if sql in page_reads]
    assert limits == [2, 2, 2]


def test_a_namespace_with_no_report_takes_the_lock_and_marks_the_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn([])
    _run(monkeypatch, conn)
    assert asyncio.run(steps_pg.delete_pg_reports_by_namespace("o", ["a", "a\x00"])) == 0
    reads = [_locked(tx) for tx in conn.transactions]
    assert [s[0] for s in reads[0]] == [steps_pg._REPORTS_NS_PAGE]
    assert reads[0][0][1][1] == "a"  # a name Postgres cannot store holds no row
    assert reads[1] == [("MARK", ("o",))]


def _report(report_id: str, **names: Any) -> dict[str, Any]:
    row = {
        "namespace": "ns",
        "report_id": report_id,
        "reporter": "someone",
        "user_id": "-",
        "assignee": "",
        "reason_by": "",
        "written_by": "",
        "target_kind": "",
        "resolution_kind": "",
        "resolution_action": "",
        "size": 100,
    }
    return {**row, **names}


def _removal(report_id: str, **names: Any) -> dict[str, Any]:
    """A removal request as `request_removal` and `resolved_columns` write it: a target,
    and what was done in `resolution_action`, never in `resolution_kind`."""
    return _report(report_id, target_kind="memory", **names)


def test_a_user_page_deletes_what_the_user_filed_and_clears_the_user_from_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Matched by any of the user's spellings, a row's names folded with Python's lower():
    filed as reporter or under the user id goes; taken, reasoned and written lose the
    user's name and words, the worded resolution only on a report with no target and no
    reference, and the reason of a removal request's action the user declined, which keeps
    its kind. A request another admin declined keeps that admin's reason."""
    page = [
        _report("filed", reporter="Ünn"),
        _report("by_id", user_id="U1"),
        _report("taken", assignee="ünn", written_by="other"),
        _report("reasoned", reason_by="ÜNN", target_kind="memory"),
        _report("worded", reason_by="u1"),
        _report("referenced", reason_by="u1", resolution_kind="memory"),
        _report("wrote", written_by="U1", assignee="other"),
        _removal("declined", reason_by="u1", resolution_action=DECLINED),
        _removal("excluded", reason_by="u1", resolution_action=EXCLUDED),
        _removal("declined_by_other", assignee="ünn", reason_by="zed", resolution_action=DECLINED),
    ]
    conn = _Conn([page])
    _run(monkeypatch, conn)
    assert asyncio.run(steps_pg.delete_pg_reports_by_user("o", ["u1", "ünn", "u\x00"])) == 10
    (read, drop, clear), mark = _planned(conn.transactions[0]), _locked(conn.transactions[1])
    assert read == (
        steps_pg._REPORTS_USER_PAGE,
        ("o", ["o/u1", "o/ünn"], settings.pg_erasure_page_rows),
    )
    assert drop == (steps_pg._DROP_USER_REPORTS, ("o", ["ns", "ns"], ["filed", "by_id"]))
    sql, (org, namespaces, ids, taken, reasoned, worded, declined, wrote, keys, scrubbed) = clear
    assert sql == steps_pg._CLEAR_USER_REPORTS and org == "o" and set(namespaces) == {"ns"}
    assert ids == [
        "taken",
        "reasoned",
        "worded",
        "referenced",
        "wrote",
        "declined",
        "excluded",
        "declined_by_other",
    ]
    assert taken == [True, False, False, False, False, False, False, True]
    assert reasoned == [False, True, True, True, False, True, True, False]
    assert worded == [False, False, True, False, False, False, False, False]
    assert declined == [False, False, False, False, False, True, False, False]
    assert wrote == [False, False, False, False, True, False, False, False]
    assert rules.parse_resolution_action(scrubbed) == {
        "kind": "declined",
        "ref": "",
        "reason": "",
        "address": "",
        "item": "",
        "saga": "",
    }
    # What the row holds once its names are cleared: the user's keys are gone.
    assert [json.loads(k) for k in keys] == [
        ["o/other", "o/someone"],
        ["o/someone"],
        ["o/someone"],
        ["o/someone"],
        ["o/other", "o/someone"],
        ["o/someone"],
        ["o/someone"],
        ["o/someone", "o/zed"],
    ]
    assert mark == [("MARK", ("o",))]


def test_a_user_page_keeps_its_leading_rows_and_reads_the_rest_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    half = steps_pg.ERASE_PAGE_BYTES // 2
    rows = [_report(f"r{i}", reporter="u1", size=half) for i in range(3)]
    conn = _Conn([rows, rows[2:]])
    _run(monkeypatch, conn)
    assert asyncio.run(steps_pg.delete_pg_reports_by_user("o", ["u1"])) == 3
    first, second = (_planned(tx) for tx in conn.transactions[:2])
    mark = _locked(conn.transactions[2])
    assert first[1][1][2] == ["r0", "r1"] and second[1][1][2] == ["r2"]
    assert mark == [("MARK", ("o",))]


def _failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, page: list[dict[str, Any]]
) -> tuple[BackendUnavailableError, list[str], _Conn]:
    """What a user's run over `page` fails with as a step of the erasure `e1`, the lines
    it logs and the connection it ran on."""
    conn = _Conn([page])
    _run(monkeypatch, conn)
    with (
        caplog.at_level(logging.WARNING, logger=steps_pg.log.name),
        mutations.saga_scope("e1"),
        pytest.raises(BackendUnavailableError) as failed,
    ):
        asyncio.run(steps_pg.delete_pg_reports_by_user("o", ["u1"]))
    lines = [r.getMessage() for r in caplog.records if r.name == steps_pg.log.name]
    return failed.value, lines, conn


def test_a_row_whose_keys_name_the_user_while_its_names_do_not_fails_the_step(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Such a row would match every page: the step fails closed rather than read it
    again, once the page that read it is committed. Fails too when the reason names the
    report or its namespace, when the ledger keeps the error's kind alone, or when the
    server log's one line does not name the erasure, the org and the report by its
    namespace and id, quoted."""
    page = [_report("filed", reporter="u1"), _report("stale", reporter="other")]
    failed, lines, conn = _failure(monkeypatch, caplog, page)
    assert failed.message == (
        "1 report of a page holds person_keys that name the user while none of its names "
        "does; the server log names it"
    )
    assert str(saga_steps.ErasureStepError(STEP, failed)) == (
        f"{STEP}: BACKEND_UNAVAILABLE: {failed.message}"
    )
    assert lines == [
        "erasure e1: in org 'o' 1 report of a page holds person_keys that name the user "
        "while none of its names does: 'ns'/'stale'"
    ]
    # One page, committed, with the delete of the report the user filed: no second read
    # and no mark.
    [tx] = conn.transactions
    assert [sql for sql, _ in _planned(tx)] == [
        steps_pg._REPORTS_USER_PAGE,
        steps_pg._DROP_USER_REPORTS,
    ]
    assert conn.undone == []


def test_a_page_writes_its_other_rows_before_such_rows_fail_the_step(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a page that reads reports whose keys alone name the user leaves its
    other reports as they are, when the error leaves the page's transaction, which
    undoes its writes, or when the step reads another page, which would hold the same
    rows. Fails too when the reason or the line counts a report the page wrote."""
    page = [
        _report("stale-b", reporter="other"),
        _report("filed", reporter="u1"),
        _report("taken", assignee="u1"),
        _report("stale-a", namespace="legal", reporter="other"),
    ]
    failed, lines, conn = _failure(monkeypatch, caplog, page)
    [tx] = conn.transactions
    read, drop, clear = _planned(tx)
    assert read[0] == steps_pg._REPORTS_USER_PAGE
    assert drop == (steps_pg._DROP_USER_REPORTS, ("o", ["ns"], ["filed"]))
    assert clear[0] == steps_pg._CLEAR_USER_REPORTS and clear[1][1:3] == (["ns"], ["taken"])
    assert conn.undone == []
    assert failed.message == (
        "2 reports of a page hold person_keys that name the user while none of their names "
        "does; the server log names as many of them as one line holds"
    )
    assert lines == [
        "erasure e1: in org 'o' 2 reports of a page hold person_keys that name the user "
        "while none of their names does: 'legal'/'stale-a', 'ns'/'stale-b'"
    ]


@pytest.mark.usefixtures("no_mirrors")
def test_a_saga_logs_the_failed_step_in_one_warning_that_names_no_row(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a saga whose step failed on such a row logs a traceback for it, or
    when its own line does not hold the step, that the attempt counts and the step's
    count, or names the report or its namespace: the step's line alone names them. Fails
    too when the saga hands its failed checkpoint another reason than the step's."""
    conn = _Conn([[_report("filed", reporter="u1"), _report("stale", reporter="other")]])
    _run(monkeypatch, conn)

    async def steps(org: str, namespace: Any, *, completed: Any, row: Any, verify: Any) -> Any:
        async def delete() -> int:
            return await steps_pg.delete_pg_reports_by_user(org, ["u1"])

        return [await saga._do_step(step_name=STEP, step_fn=delete, completed=completed, row=row)]

    caplog.set_level(logging.WARNING)
    out, _, checkpoints = asyncio.run(_run_saga(monkeypatch, saga=steps))

    counted = (
        "1 report of a page holds person_keys that name the user while none of its names "
        "does; the server log names it"
    )
    reason = f"{STEP}: BACKEND_UNAVAILABLE: {counted}"
    assert (out.status, out.failure_reason) == ("failed", reason)
    assert checkpoints[-1]["failure_reason"] == reason
    [record] = [r for r in caplog.records if "erasure e1 failed" in r.getMessage()]
    assert record.name == saga.log.name
    assert record.levelno == logging.WARNING and record.exc_info is None
    line = record.getMessage()
    assert line.startswith(
        f"erasure e1 failed at step {STEP} (transient, will retry, attempt counted): "
    )
    assert line.endswith(f": {counted}")
    assert "stale" not in line and "'ns'" not in line
    assert [r.getMessage() for r in caplog.records if r.name == steps_pg.log.name] == [
        "erasure e1: in org 'o' 1 report of a page holds person_keys that name the user "
        "while none of its names does: 'ns'/'stale'"
    ]


def test_the_failed_step_s_reason_counts_such_rows_and_reaches_its_reader_whole(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the reason of a page that holds several such reports names one of them
    or a namespace, or when the ledger cuts the reason, alone or as an abandoned saga's
    last. Fails too when the server log's one line leaves one of them out or lists them
    in another order than by namespace and id."""
    page = [
        _report("stale-b", namespace="payroll", reporter="other"),
        _report("stale-a", namespace="payroll", reporter="other"),
        _report("stale-a", namespace="legal", reporter="other"),
    ]
    failed, lines, _ = _failure(monkeypatch, caplog, page)
    assert failed.message == (
        "3 reports of a page hold person_keys that name the user while none of their names "
        "does; the server log names as many of them as one line holds"
    )
    assert "'" not in failed.message  # no quoted name
    assert not [word for word in ("payroll", "legal", "stale") if word in failed.message]
    step_failed = saga_steps.ErasureStepError(STEP, failed)
    reason = str(step_failed)
    assert reason == f"{STEP}: BACKEND_UNAVAILABLE: {failed.message}"
    abandoned = f"{ABANDONED_REASON_PREFIX}5) exceeded{LAST_REASON_SEP}{reason}"
    assert shown_reason(reason) == reason and shown_reason(abandoned) == abandoned
    assert len(abandoned) <= 512  # what a checkpoint keeps of a reason
    # A failure of the moment: one warning and no traceback, and the attempt counts.
    assert isinstance(failed, saga._TRANSIENT_FAILURES)
    assert not saga._gives_back_attempt(step_failed)
    assert lines == [
        "erasure e1: in org 'o' 3 reports of a page hold person_keys that name the user "
        "while none of their names does: 'legal'/'stale-a', 'payroll'/'stale-a', "
        "'payroll'/'stale-b'"
    ]


def test_the_line_names_the_leading_rows_and_counts_the_rest(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the line that names such reports grows with their number: it names the
    leading ones, each whole, within the bound on listed names, and says how many more
    there are. Fails too when the reason grows with them."""
    page = [_report(f"stale-{i:03d}", reporter="other") for i in range(300)]
    failed, [line], _ = _failure(monkeypatch, caplog, page)
    assert failed.message.startswith("300 reports of a page hold ")
    assert len(failed.message) < 150
    head, _, listed = line.partition(" names does: ")
    assert head == (
        "erasure e1: in org 'o' 300 reports of a page hold person_keys that name the user "
        "while none of their"
    )
    names, _, more = listed.rpartition(" and ")
    shown = names.split(", ")
    assert shown == [f"'ns'/'stale-{i:03d}'" for i in range(len(shown))]
    assert more == f"{300 - len(shown)} more"
    following = f"'ns'/'stale-{len(shown):03d}'"
    assert len(names.encode()) <= LISTED_BYTES < len(f"{names}, {following}".encode())


def test_a_user_with_no_spelling_postgres_can_store_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conn = _Conn([])
    _run(monkeypatch, conn)
    assert asyncio.run(steps_pg.delete_pg_reports_by_user("o", ["u\x00"])) == 0
    assert asyncio.run(steps_pg.delete_pg_reports_by_user("o\x00", ["u1"])) == 0
    assert conn.transactions == []


def test_a_users_residue_counts_the_reports_that_name_any_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step's own lookup, which binds no user id, so a user id Postgres cannot store
    is still counted through the user's other spellings, read as a user's page reads."""
    conn = counting(monkeypatch)
    out = asyncio.run(steps_pg.pg_residue("o", "user_id", "u\x00", spellings=["u\x00", "Ann"]))
    assert out["pg:loom.knowledge_reports"] == 1
    count = (
        "SELECT count(*) FROM loom.knowledge_reports WHERE org = $1 AND person_keys && $2::text[]"
    )
    i = conn.asked.index((count, ("o", ["o/ann"])))
    assert conn.asked[i - 2 : i + 2] == on_a_bitmap_read(count, "o", ["o/ann"])
    # A namespace's reports are counted by namespace, as every table's.
    conn.asked.clear()
    asyncio.run(steps_pg.pg_residue("o", "namespace", ["a"]))
    assert (
        "SELECT count(*) FROM loom.knowledge_reports WHERE org = $1"
        " AND namespace = ANY($2::text[])",
        ("o", ["a"]),
    ) in conn.asked


def test_a_users_later_writes_count_the_reports_that_name_any_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the names, a count of `user_id` alone misses every report the user took,
    reasoned or wrote, or filed under another spelling. It reads as a user's page reads."""
    conn = counting(monkeypatch)
    after = datetime(2026, 1, 1, tzinfo=UTC)
    count = steps_pg.pg_written_after
    assert asyncio.run(count("o", "user_id", "u1", after, {STEP}, spellings=["u1", "Ünn"])) == 1
    sql = (
        "SELECT count(*) FROM loom.knowledge_reports WHERE org = $1"
        " AND person_keys && $2::text[] AND updated_at > $3"
    )
    assert conn.asked == on_a_bitmap_read(sql, "o", ["o/u1", "o/ünn"], after)
    conn.asked.clear()
    assert asyncio.run(count("o", "user_id", "u1", after, {STEP})) == 0
    assert conn.asked == []
