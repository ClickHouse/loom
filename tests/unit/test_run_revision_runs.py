"""run.revision_runs: the handler over a scripted client.

Two reads of the item's range of the read record: its served pairs, then the exact
counts of the listed entries. The answer is whole or the call fails, and it carries no
content hash and no reader.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

import server.core.ch as ch_core
from server.core.errors import BackendUnavailableError, ValidationError
from server.observability.consumer import INSPECTOR_CONSUMERS
from server.tasks.api.models_revision import RunRevisionRunsInput, RunRevisionRunsOutput
from server.tasks.domain.revision_outcomes import PAIR_CAP
from server.tasks.domain.session_runs import SESSION_RUN_ID_SQL
from tests.unit.test_run_ledger import _FakeCH

NOW = datetime(2026, 6, 1, 9, 30, 15)
T0 = datetime(2026, 5, 20, 8, 0, 0)
V1 = 1_780_000_000_000_000_001
V2 = 1_780_000_000_000_000_002
H1 = "a" * 64
H2 = "b" * 64


@pytest.fixture
def env():
    from server.tasks.app import revision_runs as h

    fake = _FakeCH()
    with patch.object(h, "get_client", return_value=fake), patch.object(h, "_now", lambda: NOW):
        yield fake, h


def _pair(version: int, sha256: str, at: int, receipts: int = 1) -> dict[str, Any]:
    return {
        "version": version,
        "content_sha256": sha256,
        "receipts": receipts,
        "last_served": T0 + timedelta(seconds=at),
    }


def _counted(rev: int, **changed: Any) -> dict[str, Any]:
    row = {
        "rev": rev,
        "receipts": 2,
        "unlabelled": 0,
        "runs": 1,
        "session_runs": 0,
        "readers": 1,
        "first_served": T0,
        "last_served": T0 + timedelta(seconds=30),
    }
    return {**row, **changed}


def _call(h: Any, **fields: Any) -> RunRevisionRunsOutput:
    body = {"org": "o", "namespace": "n", "key": "metric/active-users", **fields}
    return asyncio.run(h.handle_run_revision_runs(RunRevisionRunsInput(**body)))


def test_the_two_reads_bind_the_item_the_window_and_the_listed_pairs(env) -> None:
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10), _pair(V1, "", at=5)])
    fake.all.append([_counted(1, receipts=4, runs=2, readers=2), _counted(2, unlabelled=1)])

    out = _call(h)

    (_, pairs_sql, pairs_params), (_, counts_sql, counts_params) = fake.calls
    item = {
        "org": "o",
        "ns": "n",
        "kind": "memory",
        "key": "metric/active-users",
        "since": datetime(2026, 5, 2, 9, 30, 15),
        "until": NOW,
        "inspectors": list(INSPECTOR_CONSUMERS),
    }
    assert pairs_params == {**item, "lim": PAIR_CAP + 1}
    assert counts_params == {
        **item,
        # The newest served entry first; a hashless read of a listed version rides with it.
        "pairs": [(V2, H2), (V1, H1), (V1, "")],
        "revs": [1, 2, 2],
        "session_form": SESSION_RUN_ID_SQL,
    }
    where = (
        "WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}"
        " AND item_key = {key:String} AND ts >= {since:DateTime} AND ts < {until:DateTime}"
        " AND consumer NOT IN {inspectors:Array(String)}"
    )
    for sql in (pairs_sql, counts_sql):
        assert "FROM loom.read_receipts" in sql and where in sql and "FINAL" not in sql
    assert out.found is True and out.truncated is False and out.revisions_total == 2
    assert (out.since, out.until) == ("2026-05-02T09:30:15.000Z", "2026-06-01T09:30:15.000Z")
    newer, older = out.revisions
    assert (newer.versions, newer.receipts, newer.runs, newer.readers) == ([str(V2)], 4, 2, 2)
    assert (older.versions, older.unlabelled_receipts) == ([str(V1)], 1)
    assert newer.written_at == "2026-05-28T20:26:40.000Z"
    assert newer.statement.startswith("Written 2026-05-28T20:26:40.000Z. The record holds 4 reads")
    assert out.statement == (
        "The record holds reads of 2 revisions of this memory from"
        " 2026-05-02T09:30:15.000Z to 2026-06-01T09:30:15.000Z."
    )


def test_the_answer_has_no_hash_and_no_reader(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10), _pair(0, H2, at=5)])
    fake.all.append([_counted(1), _counted(2)])

    out = _call(h)

    text = out.model_dump_json()
    assert H1 not in text and H2 not in text
    named = {"actor", "token_id", "agent", "user_id", "session_id", "request_id", "run_id"}
    hashes = {"sha256", "content_sha256", "hash"}
    for model in (RunRevisionRunsOutput, type(out.revisions[0])):
        assert not (set(model.model_fields) & (named | hashes)), model.__name__
    # The hash still tells the two contents apart.
    assert [r.comparable for r in out.revisions] == [True, False]


def test_clickhouse_refusing_the_second_statement_is_a_typed_503_and_no_partial_answer(
    env,
) -> None:
    """The first read listed a revision; the second, which counts it, is refused. An
    answer built from the first alone would print the revision with zero reads."""
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10)])
    answered = fake.query_all
    seen: list[str] = []

    async def refusing_the_second(sql, params=None):
        seen.append(sql)
        if len(seen) == 2:
            raise BackendUnavailableError("ClickHouse refused the read; retry")
        return await answered(sql, params)

    fake.query_all = refusing_the_second

    with pytest.raises(BackendUnavailableError) as refused:
        _call(h)

    assert refused.value.status_code == 503
    assert len(seen) == 2


def test_clickhouse_refusing_the_first_statement_fails_the_call(env) -> None:
    fake, h = env

    async def refusing(sql, params=None):
        raise BackendUnavailableError("ClickHouse refused the read; retry")

    fake.query_all = refusing

    # Never `found: false`: that would say the item was not served.
    with pytest.raises(BackendUnavailableError):
        _call(h)


def test_no_served_pair_reads_once_and_is_not_found(env) -> None:
    fake, h = env

    out = _call(h, kind="document", key="docs://guide")

    assert [kind for kind, _, _ in fake.calls] == ["all"]
    assert (out.found, out.revisions, out.revisions_total, out.truncated) == (False, [], 0, False)
    assert (out.kind, out.key) == ("document", "docs://guide")
    assert out.statement.startswith("No served read of this document is on record from ")


def test_a_listed_entry_with_no_counted_row_is_left_out(env) -> None:
    """Receipts can expire or be erased between the two reads. The entry they held has
    no row in the second: it is not listed with zeros, and with none left nothing is
    found."""
    fake, h = env
    fake.all.append([_pair(V2, H2, at=20), _pair(V1, H1, at=10)])
    fake.all.append([_counted(2)])
    fake.all.append([_pair(V1, H1, at=10)])
    fake.all.append([])

    one_left, none_left = _call(h), _call(h)

    assert [r.versions for r in one_left.revisions] == [[str(V1)]]
    assert (one_left.found, one_left.revisions_total) == (True, 1)
    assert (none_left.found, none_left.revisions, none_left.revisions_total) == (False, [], 0)
    assert none_left.statement.startswith("No served read of this memory is on record")


def test_more_entries_than_the_limit_lists_the_most_recently_served(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1 + n, f"{n:064x}", at=n) for n in range(5, 0, -1)])
    fake.all.append([_counted(1), _counted(2)])

    out = _call(h, limit=2)

    assert [r.versions for r in out.revisions] == [[str(V1 + 5)], [str(V1 + 4)]]
    assert (out.revisions_total, out.truncated) == (5, True)
    assert out.statement.endswith("The 2 served most recently are listed.")
    # Only the listed entries are counted.
    assert fake.calls[-1][2]["revs"] == [1, 2]


def test_more_pairs_than_the_cap_are_cut_and_the_total_is_not_known(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1 + n, f"{n:064x}", at=PAIR_CAP - n) for n in range(PAIR_CAP + 1)])
    fake.all.append([_counted(1)])

    out = _call(h, limit=1)

    assert (out.found, out.truncated, out.revisions_total) == (True, True, None)
    assert "the oldest are left out and the total is not known" in out.statement
    # The pair past the cap, the oldest served, is in no entry.
    assert fake.calls[-1][2]["pairs"] == [(V1, f"{0:064x}")]


def test_both_reads_run_under_the_caller_shaped_ceilings_and_say_what_narrows_them(env) -> None:
    fake, h = env
    fake.all.append([_pair(V1, H1, at=10)])
    shaped: list[bool] = []
    answered = fake.query_all

    async def watching(sql, params=None):
        shaped.append(ch_core.caller_shaped_var.get())
        return await answered(sql, params)

    fake.query_all = watching
    fake.all.append([_counted(1)])
    _call(h)
    assert shaped == [True, True]

    over = RuntimeError(
        "Code: 158. DB::Exception: Limit for rows (controlled by 'max_rows_to_read' setting)"
        " exceeded, max rows: 1.00 thousand, current rows: 8.19 thousand. (TOO_MANY_ROWS)"
    )

    async def capped(sql, params=None):
        ch_core._raise_if_caller_cap(over)
        raise over

    fake.query_all = capped
    with pytest.raises(ValidationError) as refused:
        _call(h)
    assert str(refused.value).endswith("narrow it (a shorter window)")


@pytest.mark.parametrize(
    ("window", "message"),
    [
        (
            {"since": "2026-05-30T00:00:00Z", "until": "2026-05-30T00:00:00Z"},
            "since must be before until and before now",
        ),
        ({"since": "2026-06-02T00:00:00Z"}, "since must be before until and before now"),
        (
            {"since": "2025-11-01T00:00:00Z"},
            "the window spans at most 190 days, as long as a read receipt is kept; shorten it",
        ),
    ],
    ids=["empty", "after_now", "too_long"],
)
def test_a_refused_window_is_a_validation_error_and_reads_nothing(
    env, window: dict[str, str], message: str
) -> None:
    fake, h = env

    with pytest.raises(ValidationError) as refused:
        _call(h, **window)

    assert str(refused.value) == message
    assert fake.calls == []


def test_the_op_is_viewer_read_only_experimental_unlisted_and_refused_to_narrowed_tokens() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.base import Role
    from server.operations.dashboard import NOT_IN_DASHBOARD
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.operations.toolsets import _MCP_HIDDEN_OPS, listed_under_all

    op = OPERATIONS_BY_NAME["run.revision_runs"]
    assert op.required_role == Role.VIEWER and op.read_only and op.idempotent and not op.audit
    assert op.maturity == "experimental"
    # Callable by name through `loom_op`, in no listing.
    assert not listed_under_all(op) and op.name not in _MCP_HIDDEN_OPS
    # An item's receipts count reads other users made: a narrowed token is refused.
    assert not honours_read_scope(op.name)
    assert op.name in NOT_IN_DASHBOARD
