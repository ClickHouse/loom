"""`run.begin` with `parent_run`: a parent in the caller's run family (or the run of a bot
that names the caller's as its companion writer) links; any other parent answers as a run
that does not exist; a link that would make the run's chain longer than its limit is
refused, and a chain grown past it reads as truncated; the begin row is written before
the run row."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest

from server.auth import context, machines
from server.auth.jwt import AuthInfo
from server.core import ch
from server.core.datetimes import naive_utc_now
from server.core.errors import (
    NotFoundError,
    OverloadedError,
    RunLabelUnavailableError,
    ValidationError,
)
from server.memory.app import run_reads
from server.memory.domain.run_reads import PARENT_CHAIN_MAX
from server.operations.base import Role
from server.settings import settings
from server.tasks.api.models_run import RunBeginInput
from server.tasks.app import run as run_app
from server.tasks.app.run_resolve import NO_RUN
from tests.unit._run_reads_gate import GateKey, install_gate_key

ORG = "acme"


class _CH:
    """Answers a begin row per run key and a level's rows; records inserts."""

    def __init__(self) -> None:
        self.inserts: list[list[dict[str, Any]]] = []
        self.begins: dict[str, dict[str, Any]] = {}
        self.levels: dict[str, list[dict[str, Any]]] = {}
        self.fail_inserts = False
        self.sent: list[str] = []
        # Begin rows another family writes just ahead of this begin's, by run key.
        self.raced: dict[str, str] = {}

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: dict[str, Any] | None = None
    ) -> None:
        if self.fail_inserts:
            raise RuntimeError("replica down")
        self.inserts.append(rows)
        for r in rows:
            if r["kind"] == "begin" and r["run_key"] in self.raced:
                family = self.raced[r["run_key"]]
                self.begins[r["run_key"]] = {"family": family, "first_read_at": naive_utc_now()}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sent.append(sql)
        if "kind = 'begin'" in sql:
            row = self.begins.get(params["key"])
            return [row] if row else []
        if "DISTINCT run_key" in sql:
            return []
        rows = [r for k in params["keys"] for r in self.levels.get(k, [])]
        if "AS parent" in sql:
            return [{"parent": r["namespace"]} for r in rows if r["kind"] == "parent"]
        return rows


@pytest.fixture(autouse=True)
def gate_key(monkeypatch: pytest.MonkeyPatch) -> GateKey:
    """A process that has not seen the gate open, in a deployment none has."""
    return install_gate_key(monkeypatch)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    client = _CH()
    monkeypatch.setattr(ch, "get_client", lambda: client)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)

    _fleet(monkeypatch, True)
    run_reads._families.clear()
    yield client
    run_reads._families.clear()


def _fleet(monkeypatch: pytest.MonkeyPatch, at: bool | None) -> None:
    async def read(client: Any, migration: int) -> bool | None:
        return at

    monkeypatch.setattr(run_reads.instances, "live_replicas_at", read)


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
    record = await run_app._run_record(_input(run_id="c1", parent_run="p1"), "p1")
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
        await run_app._run_record(_input(run_id="c1", parent_run="p1"), "p1")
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
    begin = run_app._run_record(_input(run_id="c1", parent_run="p1"), "p1")
    if links:
        record = await begin
        assert record is not None and record.parent == "p1"
    else:
        with pytest.raises(NotFoundError):
            await begin


async def test_a_run_cannot_continue_itself(store: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    _as(monkeypatch, "sa:helper")
    with pytest.raises(ValidationError) as refused:
        await run_app.handle_run_begin(_input(run_id="r1", parent_run=" r1 "))
    assert refused.value.extra["reason"] == "parent_is_self"


async def test_a_blank_parent_is_no_parent(store: _CH, monkeypatch: pytest.MonkeyPatch) -> None:
    """A parent of spaces beside a server-made id names no run: it is not the run itself."""
    _as(monkeypatch, "sa:helper")
    opened: list[Any] = []

    async def open_run(ch: Any, input: Any, run_id: str, existing: Any, **kw: Any) -> Any:
        opened.append(kw["parent_run"])
        return run_id

    monkeypatch.setattr(run_app, "_open_run", open_run)
    await run_app.handle_run_begin(_input(parent_run="   "))
    assert opened == [""]
    assert [r["kind"] for rows in store.inserts for r in rows] == ["begin"]


def _supplied_begins(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """`ci-1` claimed and kept by `_target_run`, the caller's own id for it `r-own`; the
    ids the run rows open."""
    opened: list[str] = []

    async def claim(*a: Any) -> Any:
        return run_app.runs_store.RunClaim(won=True, user_id="-", session_id="-")

    async def target(ch: Any, input: Any, supplied: str, claim: Any) -> Any:
        return supplied, None

    async def own(ch: Any, input: Any, requested: str) -> Any:
        return "r-own", None

    async def open_run(ch: Any, input: Any, run_id: str, existing: Any, **kw: Any) -> Any:
        opened.append(run_id)
        return run_id

    async def release(*a: Any) -> None:
        return None

    monkeypatch.setattr(run_app.runs_store, "claim_run", claim)
    monkeypatch.setattr(run_app.runs_store, "delete_claim", release)
    monkeypatch.setattr(run_app, "_target_run", target)
    monkeypatch.setattr(run_app, "_own_run", own)
    monkeypatch.setattr(run_app, "_open_run", open_run)
    return opened


def _released(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The run ids whose claims a begin releases."""
    released: list[str] = []

    async def release(ch: Any, org: str, namespace: str, run_id: str) -> None:
        released.append(run_id)

    monkeypatch.setattr(run_app.runs_store, "delete_claim", release)
    return released


@pytest.mark.parametrize(("family", "opened_as"), [("sa:other", "r-own"), ("sa:helper", "ci-1")])
async def test_an_id_another_family_began_opens_the_callers_own_run(
    store: _CH, monkeypatch: pytest.MonkeyPatch, family: str, opened_as: str
) -> None:
    """A supplied id is claimed per namespace and a run's record kept per org: an id
    another family began in another namespace would keep that family's record, so the
    begin goes to the caller's own id, as for an id another user holds."""
    _as(monkeypatch, "sa:helper")
    _begun(store, "ci-1", family)
    opened = _supplied_begins(monkeypatch)
    await run_app.handle_run_begin(_input(run_id="ci-1"))
    assert opened == [opened_as]
    assert [r["run_key"] for rows in store.inserts for r in rows] == [f"run:{opened_as}"]


async def test_a_parent_that_is_the_callers_own_id_for_the_supplied_one_is_refused(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The begin goes to the caller's own id when another family began the supplied one:
    a parent naming that id would make the run continue itself. No run row holds the
    supplied id then, so its claim is released."""
    _as(monkeypatch, "sa:helper")
    _begun(store, "ci-1", "sa:other")
    _begun(store, "r-own", "sa:helper")
    opened = _supplied_begins(monkeypatch)
    released = _released(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await run_app.handle_run_begin(_input(run_id="ci-1", parent_run="r-own"))
    assert refused.value.extra["reason"] == "parent_is_self"
    assert opened == [] and store.inserts == [], "nothing is written for a refused link"
    assert released == ["ci-1"]


async def test_an_own_id_another_family_began_too_opens_a_fresh_run(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person and a bot acting for them share a user, so the caller's own id for a
    supplied one can hold another family's record as well."""
    _as(monkeypatch, "sa:helper")
    _begun(store, "ci-1", "sa:other")
    _begun(store, "r-own", "sa:another")
    opened = _supplied_begins(monkeypatch)
    await run_app.handle_run_begin(_input(run_id="ci-1"))
    [run_id] = opened
    assert run_id not in ("ci-1", "r-own") and len(run_id) == 32
    assert [r["run_key"] for rows in store.inserts for r in rows] == [f"run:{run_id}"]


def _written(store: _CH) -> list[list[tuple[str, str, str]]]:
    """The rows of each insert, as (run key, kind, namespace), in insert order."""
    return [[(r["run_key"], r["kind"], r["namespace"]) for r in rows] for rows in store.inserts]


@pytest.mark.parametrize("parent", ["", "p1"])
async def test_a_begin_another_family_wrote_first_opens_a_fresh_run(
    store: _CH, monkeypatch: pytest.MonkeyPatch, parent: str
) -> None:
    """Two families beginning one id at once both find no record before they write: the
    begin read back after its own row goes to a fresh id when the other row is first. The
    parent row waits for that read-back: under the other family's run it would make that
    run continue the caller's parent."""
    _as(monkeypatch, "sa:helper")
    _begun(store, "p1", "sa:helper")
    store.raced["run:ci-1"] = "sa:other"
    opened = _supplied_begins(monkeypatch)
    await run_app.handle_run_begin(_input(run_id="ci-1", parent_run=parent))
    [run_id] = opened
    assert run_id != "ci-1" and len(run_id) == 32
    # A fresh id holds no record: its begin and parent rows go in one insert.
    linked = [(f"run:{run_id}", "parent", "run:p1")] if parent else []
    assert _written(store) == [
        [("run:ci-1", "begin", "")],
        [(f"run:{run_id}", "begin", ""), *linked],
    ]


async def test_a_supplied_id_is_linked_once_its_begin_row_reads_back_as_the_callers(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "sa:helper")
    _begun(store, "p1", "sa:helper")
    opened = _supplied_begins(monkeypatch)
    await run_app.handle_run_begin(_input(run_id="ci-1", parent_run="p1"))
    assert opened == ["ci-1"]
    assert _written(store) == [[("run:ci-1", "begin", "")], [("run:ci-1", "parent", "run:p1")]]


async def test_a_link_not_stored_refuses_the_begin_and_releases_its_claim(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "sa:helper")
    _begun(store, "p1", "sa:helper")
    opened = _supplied_begins(monkeypatch)
    released = _released(monkeypatch)
    insert = store.insert

    async def begin_rows_only(table: str, rows: list[dict[str, Any]], **kw: Any) -> None:
        if any(r["kind"] == "parent" for r in rows):
            raise RuntimeError("replica down")
        await insert(table, rows, **kw)

    monkeypatch.setattr(store, "insert", begin_rows_only)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await run_app.handle_run_begin(_input(run_id="ci-1", parent_run="p1"))
    assert refused.value.extra["cause"] == "store_unavailable"
    assert opened == [] and released == ["ci-1"]


def _linked(store: _CH, child: str, *parents: str) -> None:
    """`run:<child>`'s parent rows, naming each of `parents`."""
    store.levels.setdefault(f"run:{child}", []).extend(
        {
            "run_key": f"run:{child}",
            "kind": "parent",
            "namespace": f"run:{parent}",
            "incarnation": 0,
            "audience": "",
        }
        for parent in parents
    )


def _chain(store: _CH, name: str, runs: int) -> None:
    """A chain of `runs` runs, `<name>0` continuing `<name>1` and so on, each begun."""
    for i in range(runs):
        _begun(store, f"{name}{i}", "sa:helper")
        if i + 1 < runs:
            _linked(store, f"{name}{i}", f"{name}{i + 1}")


async def test_a_chain_of_16_runs_takes_no_child(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "sa:helper")
    _chain(store, "p", PARENT_CHAIN_MAX)
    opened = _supplied_begins(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await run_app.handle_run_begin(_input(run_id="ci-1", parent_run="p0"))
    assert refused.value.extra["reason"] == "parent_chain_too_long"
    assert opened == [] and store.inserts == [], "nothing is written for a refused link"
    # The chain is walked by its parent rows alone, never by its runs' reads.
    assert not [sql for sql in store.sent if "kind != 'begin'" in sql]


async def test_a_run_begun_again_with_another_parent_counts_the_runs_it_continues(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each parent's chain is short enough alone: the run's chain would hold both."""
    _as(monkeypatch, "sa:helper")
    _chain(store, "p", 10)
    _chain(store, "q", 6)
    _begun(store, "ci-1", "sa:helper")
    _linked(store, "ci-1", "p0")
    opened = _supplied_begins(monkeypatch)
    with pytest.raises(ValidationError) as refused:
        await run_app.handle_run_begin(_input(run_id="ci-1", parent_run="q0"))
    assert refused.value.extra["reason"] == "parent_chain_too_long"
    # The same parent again is a begin sent twice: the chain stays as it is.
    await run_app.handle_run_begin(_input(run_id="ci-1", parent_run="p0"))
    assert opened == ["ci-1"]


async def test_a_chain_grown_past_the_limit_by_a_later_link_reads_as_truncated(
    store: _CH,
) -> None:
    """A run that took a parent after others continued it lengthens their chains, which
    no begin of theirs checked: the read stops at the limit and says so."""
    _chain(store, "p", PARENT_CHAIN_MAX)
    got = await run_reads.reads_of(ORG, "run:p0")
    assert len(got.chain) == PARENT_CHAIN_MAX and not got.truncated
    _begun(store, "z", "sa:helper")
    _linked(store, f"p{PARENT_CHAIN_MAX - 1}", "z")
    got = await run_reads.reads_of(ORG, "run:p0")
    assert len(got.chain) == PARENT_CHAIN_MAX and got.truncated
    assert "run:z" not in got.chain


def test_the_chain_walk_counts_each_run_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    parents = {"run:a": ["run:b", "run:b"], "run:b": ["run:a", "run:c"], "run:c": []}

    class _Reads:
        async def parents_of(self, org: str, keys: Any, limit: int) -> list[str]:
            return [p for k in keys for p in parents[k]]

    monkeypatch.setattr(run_reads, "_reads", _Reads)
    assert asyncio.run(run_reads.chain_of(ORG, "run:a")) == ("run:a", "run:b", "run:c")


async def test_a_failed_begin_insert_leaves_no_run_row(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "sa:helper")
    written: list[Any] = []

    async def insert_runs(*a: Any, **k: Any) -> None:
        written.append(a)

    monkeypatch.setattr(run_app.runs_store, "insert_runs", insert_runs)
    said: list[str] = []
    monkeypatch.setattr(
        run_reads.metrics, "count_run_label_refusal", lambda *, reason: said.append(reason)
    )
    store.fail_inserts = True
    with pytest.raises(RunLabelUnavailableError) as refused:
        await run_app.handle_run_begin(_input())
    assert refused.value.extra["cause"] == "store_unavailable"
    assert written == []
    assert said == ["store_unavailable"], "a refused begin counts as the reads' refusals do"


async def test_a_companion_bot_row_that_cannot_be_read_refuses_the_begin(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    _as(monkeypatch, "sa:helper")
    _begun(store, "p1", "sa:reader")

    async def down(name: str, **_: Any) -> None:
        raise RuntimeError("store down")

    monkeypatch.setattr(machines, "get", down)
    with pytest.raises(RunLabelUnavailableError) as refused:
        await run_app._run_record(_input(run_id="c1", parent_run="p1"), "p1")
    assert refused.value.status_code == 503
    assert refused.value.extra["cause"] == "store_unavailable"


async def test_a_begin_row_refused_as_unstorable_answers_that_refusal(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a failed statement is a record that could not be stored: a refusal of the
    request itself (text the store cannot hold) reaches the caller as it is."""
    _as(monkeypatch, "sa:helper")

    async def unstorable(*a: Any, **k: Any) -> None:
        raise ValidationError("text Postgres cannot store")

    monkeypatch.setattr(run_reads, "begin", unstorable)
    with pytest.raises(ValidationError):
        await run_app.handle_run_begin(_input())


async def test_a_bot_s_begin_while_the_fleet_is_unread_is_refused_and_a_person_s_records_nothing(
    store: _CH, monkeypatch: pytest.MonkeyPatch, gate_key: GateKey
) -> None:
    """Once another process of the deployment found the gate open, as its key says."""
    _fleet(monkeypatch, None)
    _as(monkeypatch, "sa:helper")
    assert await run_app._run_record(_input(), "") is None, "recording has not begun"
    gate_key.held = True
    monkeypatch.setattr(run_reads._gate_state, "key_until", float("-inf"))  # a heartbeat later
    with pytest.raises(RunLabelUnavailableError) as refused:
        await run_app._run_record(_input(), "")
    assert refused.value.extra["cause"] == "fleet_unread"
    _as(monkeypatch, "ana@example.com", service=False)
    assert await run_app._run_record(_input(), "") is None


async def test_a_bot_s_begin_while_an_older_build_serves_again_gets_the_fleet_refusal(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the record began, an older build serving again refuses a writing bot's begin
    as the fleet gate does, before anything is written; a person's opens unrecorded."""
    opened: list[str] = []

    async def open_run(ch: Any, input: Any, run_id: str, existing: Any, **kw: Any) -> Any:
        opened.append(run_id)
        return run_id

    monkeypatch.setattr(run_app, "_open_run", open_run)
    monkeypatch.setattr(run_reads._gate_state, "opened", True)
    _fleet(monkeypatch, False)
    _as(monkeypatch, "sa:helper")
    with pytest.raises(OverloadedError) as refused:
        await run_app.handle_run_begin(_input())
    assert refused.value.extra["reason"] == "rollout_incomplete"
    assert opened == [] and store.inserts == []
    _as(monkeypatch, "ana@example.com", service=False)
    await run_app.handle_run_begin(_input())
    assert len(opened) == 1 and store.inserts == []


async def test_a_bot_s_session_run_while_the_fleet_is_not_open_counts_no_refusal(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session run opens whatever the record says: it writes no begin row then, and a
    call that goes ahead is no refusal for the alert to count."""
    from datetime import datetime

    said: list[str] = []
    monkeypatch.setattr(
        run_reads.metrics, "count_run_label_refusal", lambda *, reason: said.append(reason)
    )
    opened: list[str] = []

    async def fetch(*a: Any, **k: Any) -> None:
        return None

    async def open_run(ch: Any, input: Any, run_id: str, existing: Any, **kw: Any) -> Any:
        opened.append(run_id)

    monkeypatch.setattr(run_app.runs_store, "fetch_run", fetch)
    monkeypatch.setattr(run_app, "_open_run", open_run)
    monkeypatch.setattr(run_reads._gate_state, "opened", True)
    _as(monkeypatch, "sa:helper")
    for at in (None, False):
        _fleet(monkeypatch, at)
        await run_app.begin_session_run(_input(run_id="s-1"), started_at=datetime(2026, 1, 1))
    assert opened == ["s-1", "s-1"] and said == [] and store.inserts == []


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
    assert await run_app._run_record(_input(parent_run="p1"), "p1") is None


async def test_an_mcp_session_run_writes_its_begin_row_as_the_caller_that_began_it(
    store: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session's run begins in a detached task, which inherits nothing of the request:
    the run keeps the token of the call that began it and binds it there, so its begin row
    names that caller's run family. The token is the request's own, never patched in."""
    from server.transport import mcp_runs

    async def none(*a: Any, **k: Any) -> Any:
        return None

    async def no_runs(org: str, run_id: str) -> list[Any]:
        return []

    monkeypatch.setattr(run_app, "active_session_runs", no_runs)
    monkeypatch.setattr(run_app.runs_store, "fetch_run", none)
    monkeypatch.setattr(run_app, "_open_run", none)
    auth = AuthInfo(
        subject="sa:helper",
        org=ORG,
        namespaces=("team",),
        roles=(Role.WRITER,),
        is_service_account=True,
        token_id="jti-1",
    )
    defaults = {"org": ORG, "namespace": "team", "agent": "a"}
    mcp_runs.reset()
    token = context.current_auth_var.set(auth)
    try:
        run = await mcp_runs.ensure("s-1", defaults, mcp_runs.Caller(subject="sa:helper"))
    finally:
        context.current_auth_var.reset(token)
    try:
        assert run is not None
        await mcp_runs.drain_ledger_writes()
    finally:
        mcp_runs.reset()
    begins = [r for rows in store.inserts for r in rows if r["kind"] == "begin"]
    assert [(r["run_key"], r["family"]) for r in begins] == [(f"run:{run.run_id}", "sa:helper")]
