"""`run.begin` with `parent_run`: a parent in the caller's run family (or the run of a bot
that names the caller's as its companion writer) links; any other parent answers as a run
that does not exist; the begin row is written before the run row."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from server.auth import context, machines
from server.auth.jwt import AuthInfo
from server.core import ch
from server.core.datetimes import naive_utc_now
from server.core.errors import NotFoundError, RunLabelUnavailableError, ValidationError
from server.memory.app import run_reads
from server.memory.domain.run_reads import PARENT_CHAIN_MAX
from server.operations.base import Role
from server.settings import settings
from server.tasks.api.models_run import RunBeginInput
from server.tasks.app import run as run_app
from server.tasks.app.run_resolve import NO_RUN

ORG = "acme"


class _CH:
    """Answers a begin row per run key and a level's rows; records inserts."""

    def __init__(self) -> None:
        self.inserts: list[list[dict[str, Any]]] = []
        self.begins: dict[str, dict[str, Any]] = {}
        self.levels: dict[str, list[dict[str, Any]]] = {}
        self.fail_inserts = False

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        if self.fail_inserts:
            raise RuntimeError("replica down")
        self.inserts.append(rows)

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        if "kind = 'begin'" in sql:
            row = self.begins.get(params["key"])
            return [row] if row else []
        if "DISTINCT run_key" in sql:
            return []
        return [r for k in params["keys"] for r in self.levels.get(k, [])]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    client = _CH()
    monkeypatch.setattr(ch, "get_client", lambda: client)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(run_reads.instances, "every_live_replica_at", lambda m: True)
    monkeypatch.setattr(run_reads, "_gate_was_open", False)
    run_reads._families.clear()
    yield client
    run_reads._families.clear()


def _as(monkeypatch: pytest.MonkeyPatch, subject: str, *, service: bool = True) -> None:
    auth = AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=service,
        token_id="jti-1",
    )
    monkeypatch.setattr(context, "current_auth", lambda: auth)


def _begun(store: _CH, run_id: str, family: str, *, days_ago: int = 0) -> None:
    at = naive_utc_now() - timedelta(days=days_ago)
    store.begins[f"run:{run_id}"] = {"family": family, "first_read_at": at}


def _input(**kw: Any) -> RunBeginInput:
    return RunBeginInput(org=ORG, namespace="team", agent="a", goal="g", **kw)


async def test_a_parent_of_the_same_family_links(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "sa:helper")
    _begun(store, "p1", "sa:helper")
    record = await run_app._run_record(_input(run_id="c1", parent_run="p1"))
    assert record is not None and record.parent == "p1"
    await run_reads.begin(ORG, "c1", record.principal, record.ident, parent=record.parent)
    rows = store.inserts[-1]
    assert [(r["run_key"], r["kind"], r["namespace"]) for r in rows] == [
        ("run:c1", "begin", ""),
        ("run:c1", "parent", "run:p1"),
    ]


@pytest.mark.parametrize("case", ["other family", "unknown", "expired"])
async def test_a_parent_outside_the_family_unknown_or_expired_is_no_run(
    store: _CH, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _as(monkeypatch, "sa:helper")

    async def no_bot(name: str, **_: Any) -> None:
        return None

    monkeypatch.setattr(machines, "get", no_bot)
    if case == "other family":
        _begun(store, "p1", "sa:other")
    elif case == "expired":
        _begun(store, "p1", "sa:helper", days_ago=settings.run_reads_retention_days + 1)
    with pytest.raises(NotFoundError) as refused:
        await run_app._run_record(_input(run_id="c1", parent_run="p1"))
    assert refused.value.message == NO_RUN


@pytest.mark.parametrize(("named", "links"), [("helper", True), ("someone-else", False)])
async def test_a_companion_bots_child_links_only_when_the_parent_bot_names_it(
    store: _CH, monkeypatch: pytest.MonkeyPatch, named: str, links: bool
) -> None:
    _as(monkeypatch, "sa:helper")
    _begun(store, "p1", "sa:reader")

    async def reader(name: str, **_: Any) -> dict[str, Any] | None:
        return (
            {"org": ORG, "name": "reader", "companion_writer": named} if name == "reader" else None
        )

    monkeypatch.setattr(machines, "get", reader)
    begin = run_app._run_record(_input(run_id="c1", parent_run="p1"))
    if links:
        record = await begin
        assert record is not None and record.parent == "p1"
    else:
        with pytest.raises(NotFoundError):
            await begin


async def test_a_run_cannot_continue_itself(store: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "sa:helper")
    with pytest.raises(ValidationError) as refused:
        await run_app.handle_run_begin(_input(run_id="r1", parent_run="r1"))
    assert refused.value.extra["reason"] == "parent_is_self"


async def test_a_chain_of_16_runs_takes_no_child(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "sa:helper")
    _begun(store, "p0", "sa:helper")
    for i in range(PARENT_CHAIN_MAX - 1):
        store.levels[f"run:p{i}"] = [
            {
                "run_key": f"run:p{i}",
                "kind": "parent",
                "namespace": f"run:p{i + 1}",
                "incarnation": 0,
                "audience": "",
            }
        ]
    with pytest.raises(ValidationError) as refused:
        await run_app._run_record(_input(run_id="c1", parent_run="p0"))
    assert refused.value.extra["reason"] == "parent_chain_too_long"


async def test_a_failed_begin_insert_leaves_no_run_row(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "sa:helper")
    written: list[Any] = []

    async def insert_runs(*a: Any, **k: Any) -> None:
        written.append(a)

    monkeypatch.setattr(run_app.runs_store, "insert_runs", insert_runs)
    store.fail_inserts = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await run_app.handle_run_begin(_input())
    assert refused.value.extra["cause"] == "store_unavailable"
    assert written == []


async def test_a_read_only_bot_records_no_begin_and_echoes_no_parent(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth.bot_flags import BotFlags

    auth = AuthInfo(
        subject="sa:reader",
        org=ORG,
        namespaces=("team",),
        roles=(Role.VIEWER,),
        is_service_account=True,
        bot_flags=BotFlags(read_only=True),
    )
    monkeypatch.setattr(context, "current_auth", lambda: auth)
    assert await run_app._run_record(_input(parent_run="p1")) is None
