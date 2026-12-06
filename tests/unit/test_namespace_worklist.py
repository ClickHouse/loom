"""namespace.worklist: kinds in table order with each kind's whole count, the served
probe only when no listed row was served, the authority's head check after the limit,
every statement inside the published barrier, and no partial answer."""

from __future__ import annotations

import asyncio
import inspect
import re
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from server.identity.api import models_worklist
from server.identity.api.models_worklist import NamespaceWorklistInput, NamespaceWorklistOutput
from server.identity.app import namespace_validate, namespace_worklist
from server.memory.app import worklist as worklist_app
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.app.search import pg_validation
from server.memory.domain import trust
from server.memory.domain.worklist import KINDS
from server.memory.store import lifecycle
from server.memory.store import worklist as worklist_store
from server.operations.registry import OPERATIONS_BY_NAME
from server.transport import mcp_op
from tests.unit.ch_fake import RecordingCH

AT = datetime(2026, 1, 2, 3, 4, 5)
RANKING = "LIMIT {lim:UInt32} BY kind"
USAGE = "FROM loom.memory_usage_totals"
PROBE = "SELECT 1 AS served"


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _row(kind: str, n: int, *, total: int = 1, served: int = 0, **kw: Any) -> dict[str, Any]:
    """One row of the ranking statement, as ClickHouse answers it."""
    return {
        "kind": kind,
        "id": _id(n),
        "memory_key": f"k{n}",
        "agent": "bot",
        "user_id": "-",
        "session_id": "-",
        "version": 7,
        "redacted_at": None,
        "source_class": "agent",
        "sensitivity": "normal",
        "updated_at": AT,
        "verified_by": "",
        "verified_at": None,
        "served_count": served,
        "served_agents": 1 if served else 0,
        "last_served_at": AT if served else None,
        "total": total,
        **kw,
    }


def _ch(ranked: list[dict[str, Any]], *, usage: Any = (), probe: Any = ()) -> RecordingCH:
    return (
        RecordingCH()
        .on(RANKING, ranked)
        .on(USAGE, usage if callable(usage) else list(usage))
        .on(PROBE, probe if callable(probe) else list(probe))
    )


def _run(**kw: Any) -> NamespaceWorklistOutput:
    inp = NamespaceWorklistInput(org="o", namespace="n", **kw)
    return asyncio.run(namespace_worklist.handle_namespace_worklist(inp))


def test_sections_follow_the_kind_table_and_a_row_is_listed_once_per_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The statement orders by served reads across kinds, so the kinds arrive mixed.
    verified = {"verified_by": "human:alice", "verified_at": AT}
    ranked = [
        _row("proposal", 1, total=2, served=9),
        _row("conflict", 2, total=2, served=5),
        # A conflicted row whose verification went stale is one row of each kind.
        _row("stale_verification", 2, total=2, served=5, **verified),
        _row("proposal", 3, total=2),
        _row("stale_verification", 5, total=2, **verified),
        _row("conflict", 4, total=2),
    ]
    _ch(ranked).install(monkeypatch)
    out = _run()
    table = [k.kind for k in KINDS]
    assert [k.kind for k in out.kinds] == table == ["conflict", "proposal", "stale_verification"]
    assert [(i.kind, i.memory_id) for i in out.items] == [
        ("conflict", _id(2)),
        ("conflict", _id(4)),
        ("proposal", _id(1)),
        ("proposal", _id(3)),
        ("stale_verification", _id(2)),
        ("stale_verification", _id(5)),
    ]
    assert len({(i.kind, i.memory_id) for i in out.items}) == len(out.items)
    # Who verified and when are the row's, under any kind; empty and null when never.
    assert [(i.verified_by, i.verified_at) for i in out.items] == [
        ("", None),
        ("", None),
        ("", None),
        ("", None),
        ("human:alice", AT),
        ("human:alice", AT),
    ]
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].settle_op, by_kind["conflict"].settle_role) == (
        "conflicts.resolve",
        "admin",
    )
    assert (by_kind["proposal"].settle_op, by_kind["proposal"].settle_role) == (
        "memory.proposal_decide",
        "admin",
    )
    stale = by_kind["stale_verification"]
    assert (stale.settle_op, stale.settle_role) == ("memory.verify", "writer")
    # "stale" alone names a stale code link elsewhere: the reason says what went stale.
    assert "verification" in stale.reason
    # The op a kind names is a registered one that takes the role it names.
    for k in KINDS:
        assert OPERATIONS_BY_NAME[k.settle_op].required_role.name.lower() == k.settle_role


def test_the_kind_table_and_its_predicates_name_the_same_kinds() -> None:
    assert [k.kind for k in KINDS] == list(worklist_store.KIND_SQL)
    sql = worklist_store._statement("")
    for kind, predicate in worklist_store.KIND_SQL.items():
        assert f"if({predicate}, '{kind}', '')" in sql
        # A predicate that holds an OR of its own is one operand of the filter.
        assert f"({predicate})" in sql.split("tombstoned_at IS NULL", 1)[1]


def test_validate_and_the_worklist_share_one_stale_predicate() -> None:
    hashes = (
        "verified_sha256 = '' OR content_sha256 IN ('', '0') OR verified_sha256 != content_sha256"
    )
    assert trust.STALE_SQL == f"verified_by != '' AND ({hashes})"
    kind = worklist_store.KIND_SQL["stale_verification"]
    assert kind == f"status IN ('active', 'conflicted') AND {trust.STALE_SQL}"
    check = namespace_validate._CHECKS["stale_verification"][2]
    assert f"AND {trust.STALE_SQL}" in " ".join(check.split())
    # Neither module spells a hash column of its own: a second copy of the predicate
    # would let the two reads disagree on which rows are stale.
    for module in (worklist_store, namespace_validate):
        assert "verified_sha256" not in inspect.getsource(module), module.__name__


def test_truncated_is_total_over_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Two listed of five conflicts; two listed of two proposals.
    ranked = [
        _row("conflict", 1, total=5),
        _row("conflict", 2, total=5),
        _row("proposal", 3, total=2),
        _row("proposal", 4, total=2),
    ]
    ch = _ch(ranked).install(monkeypatch)
    out = _run(limit=2)
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].total, by_kind["conflict"].truncated) == (5, True)
    # As many listed as the limit, and none left out.
    assert (by_kind["proposal"].total, by_kind["proposal"].truncated) == (2, False)
    assert ch.statements(RANKING)[0].params["lim"] == 2


def test_the_served_probe_runs_only_when_every_listed_count_is_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch([_row("conflict", 1), _row("proposal", 2, served=3)]).install(monkeypatch)
    assert _run().served_recorded is True
    assert ch.statements(PROBE) == []

    # No listed row was served, and the namespace recorded no served read.
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    assert _run().served_recorded is False
    assert len(ch.statements(PROBE)) == 1

    # No listed row was served, but another key of the namespace was.
    ch = _ch([_row("conflict", 1)], probe=[{"served": 1}]).install(monkeypatch)
    assert _run().served_recorded is True
    assert len(ch.statements(PROBE)) == 1

    # An empty list is probed too.
    ch = _ch([]).install(monkeypatch)
    out = _run()
    assert (out.items, out.served_recorded) == ([], False)
    assert [k.total for k in out.kinds] == [0, 0, 0]
    assert len(ch.statements(PROBE)) == 1


def test_the_window_is_bound_as_a_utc_day_and_the_usage_read_names_the_listed_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worklist_app, "naive_utc_now", lambda: datetime(2026, 3, 10, 23, 59, 59))
    usage = [{"mid": _id(1), "used": 4, "harm": 1}]
    ch = _ch([_row("conflict", 1), _row("conflict", 2)], usage=usage).install(monkeypatch)
    out = _run(window_days=7)
    # day > since: the seven days that end today.
    assert ch.statements(RANKING)[0].params["since"] == date(2026, 3, 3)
    assert ch.statements(PROBE)[0].params["since"] == date(2026, 3, 3)
    assert ch.statements(USAGE)[0].params["ids"] == [_id(1), _id(2)]
    assert [(i.used_count, i.harm_count) for i in out.items] == [(4, 1), (0, 0)]
    assert out.window_days == 7


@pytest.mark.parametrize("failing", [RANKING, USAGE, PROBE])
def test_a_failed_statement_fails_the_call(monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    def boom(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise RuntimeError(f"statement failed: {failing}")

    ch = RecordingCH()
    for needle, rows in ((RANKING, [_row("conflict", 1)]), (USAGE, []), (PROBE, [])):
        ch.on(needle, boom if needle == failing else rows)
    ch.install(monkeypatch)
    with pytest.raises(RuntimeError, match="statement failed"):
        _run()


def test_a_row_the_authority_no_longer_serves_is_dropped_and_stays_in_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order: list[str] = []
    ranked = [
        _row("conflict", 1, total=3),
        _row("conflict", 2, total=3),
        _row("proposal", 3, total=1),
    ]

    def ranking(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append(f"ranked lim={params['lim']}")
        return ranked

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        order.append(f"heads {len(keys)}")
        # k1 moved on to a newer version, k3 was deleted; k2 is at the version read.
        return {
            ("o", "n", "bot", "-", "-", "k1"): {"version": 8, "redacted_at": None},
            ("o", "n", "bot", "-", "-", "k2"): {"version": 7, "redacted_at": None},
        }

    async def admit(org: str, namespaces: Any) -> bool:
        return False

    monkeypatch.setattr(lifecycle.pg, "enabled", lambda: True)
    monkeypatch.setattr(lifecycle.pg_memory, "heads_by_keys", heads)
    monkeypatch.setattr(pg_validation, "admit", admit)
    ch = RecordingCH().on(RANKING, ranking).on(USAGE, []).on(PROBE, []).install(monkeypatch)
    out = _run(limit=2)
    # The head check reads the rows the limit kept, after the statement.
    assert order == ["ranked lim=2", "heads 3"]
    assert [(i.kind, i.memory_id) for i in out.items] == [("conflict", _id(2))]
    by_kind = {k.kind: k for k in out.kinds}
    assert (by_kind["conflict"].total, by_kind["conflict"].truncated) == (3, True)
    assert (by_kind["proposal"].total, by_kind["proposal"].truncated) == (1, False)
    # The usage read names only what is still listed.
    assert ch.statements(USAGE)[0].params["ids"] == [_id(2)]


def test_every_statement_runs_inside_the_published_barrier(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admitted: list[tuple[str, list[str]]] = []
    inside: list[bool] = []

    async def admit(org: str, namespaces: Any) -> bool:
        admitted.append((org, list(namespaces)))
        return False

    def read(rows: list[dict[str, Any]]) -> Any:
        def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            inside.append(pg_validation._published.get())
            return rows

        return answer

    monkeypatch.setattr(pg_validation, "admit", admit)
    ch = RecordingCH()
    ch.on(RANKING, read([_row("conflict", 1)])).on(USAGE, read([])).on(PROBE, read([]))
    ch.install(monkeypatch)
    _run()
    assert admitted == [("o", ["n"])]
    assert inside == [True, True, True]
    assert pg_validation._published.get() is False


def test_the_barriers_refusal_fails_the_call_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def behind(org: str, namespaces: Any) -> bool:
        raise ProjectionBehindError("the projection is behind")

    monkeypatch.setattr(pg_validation, "admit", behind)
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    with pytest.raises(ProjectionBehindError):
        _run()
    assert ch.calls == []


def test_computed_at_is_read_once_the_barrier_let_the_reads_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [datetime(2026, 3, 10, 23, 59, 59)]

    async def admit(org: str, namespaces: Any) -> bool:
        # The wait for the projection crosses 00:00 UTC.
        now[0] = datetime(2026, 3, 11, 0, 0, 1)
        return False

    monkeypatch.setattr(pg_validation, "admit", admit)
    monkeypatch.setattr(namespace_worklist, "naive_utc_now_seconds", lambda: now[0])
    monkeypatch.setattr(worklist_app, "naive_utc_now", lambda: now[0])
    ch = _ch([_row("conflict", 1)]).install(monkeypatch)
    out = _run(window_days=7)
    assert out.computed_at == datetime(2026, 3, 11, 0, 0, 1)
    # The window counts back from the day of `computed_at`.
    since = ch.statements(RANKING)[0].params["since"]
    assert since == out.computed_at.date() - timedelta(days=7)


def test_window_and_limit_bounds() -> None:
    for bad in ({"window_days": 0}, {"window_days": 91}, {"limit": 0}, {"limit": 101}):
        with pytest.raises(ValidationError):
            NamespaceWorklistInput(org="o", namespace="n", **bad)
    for good in ({"window_days": 1}, {"window_days": 90}, {"limit": 1}, {"limit": 100}):
        NamespaceWorklistInput(org="o", namespace="n", **good)
    default = NamespaceWorklistInput(org="o", namespace="n")
    assert (default.window_days, default.limit) == (30, 10)


def test_the_wire_text_names_no_op() -> None:
    """A field comment is a reference row and a docstring a tool or schema description:
    an op named there is renamed or marked by no listing. Op names travel as values."""
    handler_doc = namespace_worklist.handle_namespace_worklist.__doc__ or ""
    texts = {
        "models": inspect.getsource(models_worklist),
        "handler docstring": handler_doc,
    }
    for where, text in texts.items():
        named = sorted({m for m in re.findall(mcp_op.OP_MENTION, text) if m in OPERATIONS_BY_NAME})
        assert not named, f"{where} names {named}"
    # The built-in chat shows the handler docstring as the tool's text: one sentence.
    assert handler_doc.strip().count(".") == 1 and handler_doc.strip().endswith(".")


def test_the_call_is_read_only_and_listed_on_no_default_roster() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.operations.toolsets import listed_under_all

    op = OPERATIONS_BY_NAME["namespace.worklist"]
    assert op.read_only and op.maturity == "experimental"
    assert not listed_under_all(op)
    # A token narrowed below the namespace is refused: the served counts have no user
    # or session to narrow by.
    assert not honours_read_scope("namespace.worklist")
