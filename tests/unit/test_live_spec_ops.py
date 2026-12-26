# ruff: noqa: F811 — the `store` fixture is imported and named in signatures
"""Setting a live source's spec and approving it by digest (`live.source.set_spec`,
`live.source.approve`) over the in-memory store: a spec is stored pending under its digest
and answers its field diff, an approval runs the golden check before it writes and
activates the spec, neither gives an operation an entity kind binds to an audience, a spec
with entity catalogues waits for every process to read them, the list shows each caller the
operations its audience admits, and the spec store's reads keep each registration's digest
apart."""

from __future__ import annotations

import contextlib
import copy
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pydantic
import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.auth import authz, context, machines
from server.auth.jwt import AuthInfo
from server.core.errors import (
    ErasureRunningError,
    LoomServerError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.core.secrets_at_rest import seal
from server.knowledge.domain.entity_catalog import ENTITY_CATALOG_MIGRATION
from server.live.api.models_sources import (
    LiveSourceApproveInput,
    LiveSourceCheckInput,
    LiveSourceListInput,
    LiveSourceSetSpecInput,
)
from server.live.api.ops_sources import APPROVE_INSTEAD
from server.live.app import checklist, engines, registrations
from server.live.app import sources as handlers
from server.live.domain import checks, hop_grant, spec
from server.live.domain.model import Limits, SourceRow, Spec
from server.live.store import remote_clickhouse, sources
from server.live.store import specs as spec_store
from server.memory.domain.entity_kinds import EntitySpec, LiveBinding
from server.operations.base import Role
from server.settings import settings
from tests.unit.test_live_sources import _T, Store, store  # noqa: F401 — fixture reuse

ROOT = Path(__file__).resolve().parents[2]
RAW: dict[str, Any] = json.loads((ROOT / "tests/fixtures/live/spec_events.json").read_text())
# The card text names a table the seeded registration reads: a spec whose card names a
# table it may not read is refused.
RAW["cards"] = {"db.events": RAW["cards"]["analytics.errors"]}
_PASSED = json.dumps(
    checks.items_of(
        [
            checks.result(code, True)
            for code in (
                "host",
                "tls",
                "login",
                "readonly",
                "ddl",
                "limits",
                "grants",
                "quota",
                "sent_settings",
                "objects",
            )
        ],
        login="reader",
    )
)
_PROVEN = json.dumps(
    [*json.loads(_PASSED), *checks.items_of([checks.result("golden", True)], login="reader")]
)
_OPS = ["errors_by_service", "event", "recent", "search_events"]


def _digest(raw: dict[str, Any]) -> str:
    parsed = spec.parse_spec(
        raw, namespace="team", source_name="events", limits=Limits(), now=datetime.now()
    )
    assert isinstance(parsed, Spec)
    return parsed.digest


DIGEST = _digest(RAW)


def _final(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The spec rows as `FINAL` reads them: the newest version of each key."""
    newest: dict[tuple[Any, ...], dict[str, Any]] = {}
    for r in rows:
        key = (r["org"], r["namespace"], r["source_name"], r["spec_digest"], r["operation"])
        if key not in newest or r["version"] >= newest[key]["version"]:
            newest[key] = r
    return [r for r in newest.values() if not r["deleted"]]


@dataclass
class SpecCH:
    """The spec store's statements over the rows a write inserted."""

    rows: list[dict[str, Any]]
    statements: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        assert "FINAL" in sql
        live = [r for r in _final(self.rows) if r["org"] == params["org"]]
        if "keys" in params:
            keys = {tuple(k) for k in params["keys"]}
            # A read of the headers, of the operations, or of whole specs.
            header = "operation = ''" in sql
            whole = not header and "operation != ''" not in sql
            found = [
                r
                for r in live
                if r["namespace"] in params["nss"]
                and (r["namespace"], r["source_name"], r["spec_digest"]) in keys
                and (whole or (r["operation"] == "") is header)
            ]
        else:
            found = [
                r
                for r in live
                if (r["namespace"], r["source_name"], r["spec_digest"])
                == (params["ns"], params["name"], params["digest"])
            ]
        return sorted(found, key=lambda r: (r["namespace"], r["source_name"], r["operation"]))[
            : params["lim"]
        ]


@dataclass
class Golden:
    """The target's answers to golden statements: each operation's declared header unless
    `headers` or `codes` say otherwise, by operation id."""

    headers: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    codes: dict[str, int] = field(default_factory=dict)
    sent: list[tuple[str, dict[str, Any], dict[str, Any]]] = field(default_factory=list)


@pytest.fixture
def ch(store: Store, monkeypatch: pytest.MonkeyPatch) -> SpecCH:
    fake = SpecCH(store.specs)
    monkeypatch.setattr(spec_store, "_default_client", lambda: fake)
    return fake


@pytest.fixture
def golden(store: Store, monkeypatch: pytest.MonkeyPatch) -> Golden:
    g = Golden()
    ops = spec.stored_spec(RAW, namespace="team", source_name="events")
    assert ops is not None

    async def columns(
        client: Any, sql: str, params: Any = None, *, settings: Any = None
    ) -> list[tuple[str, str]]:
        op_id = json.loads(settings["log_comment"])["op"]
        g.sent.append((sql, dict(params or {}), dict(settings or {})))
        if (code := g.codes.get(op_id)) is not None:
            raise DatabaseError(f"Code: {code}. DB::Exception: db.example.com said no", code=code)
        return g.headers.get(op_id, list(ops.operations[op_id].columns))

    monkeypatch.setattr(remote_clickhouse, "columns", columns)
    return g


@contextlib.contextmanager
def _as(subject: str, role: Role) -> Iterator[None]:
    auth = AuthInfo(
        subject=subject,
        org="acme",
        namespaces=("team",),
        roles=(role,),
        is_service_account=False,
    )
    token = context.current_auth_var.set(auth)
    try:
        yield
    finally:
        context.current_auth_var.reset(token)


def _set(raw: dict[str, Any] | None = None, **fields: Any) -> LiveSourceSetSpecInput:
    return LiveSourceSetSpecInput(
        **{"org": "acme", "namespace": "team", "name": "events", "spec": raw or RAW} | fields
    )


def _approve(digest: str = DIGEST) -> LiveSourceApproveInput:
    return LiveSourceApproveInput(org="acme", namespace="team", name="events", digest=digest)


async def _refusal(call: Any) -> LoomServerError:
    with pytest.raises(LoomServerError) as e:
        await call
    return e.value


def _next(store: Store, **changes: Any) -> None:
    """The next version of the stored registration, with `changes`."""
    store.seed(**{k: v for k, v in store.rows[-1].items() if k != "version"} | changes)


def _of(store: Store, digest: str) -> list[dict[str, Any]]:
    return sorted(
        (r for r in _final(store.specs) if r["spec_digest"] == digest),
        key=lambda r: r["operation"],
    )


# ---- set_spec


async def test_set_spec_stores_the_header_and_each_operation_pending(
    store: Store, ch: SpecCH
) -> None:
    store.seed(check_items=_PASSED)
    out = await handlers.handle_set_spec(_set())
    assert (out.name, out.digest, out.state) == ("events", DIGEST, "pending")
    assert out.added == _OPS and out.changed == out.removed == []
    head = store.rows[-1]
    assert head["pending_spec"] == DIGEST and head["active_spec"] == ""
    assert head["generation"] == 3
    rows = _of(store, DIGEST)
    assert [r["operation"] for r in rows] == ["", *_OPS]
    assert {r["state"] for r in rows} == {"pending"}
    # Each spec row is stamped with the registration row's version, and is whole.
    assert {r["version"] for r in rows} == {head["version"]}
    assert all(set(r) == set(sources.SPEC_COLUMNS) for r in rows)
    assert {(r["set_by"], r["actor"], r["source_class"]) for r in rows} == {
        ("explicit", "explicit", "asserted")
    }
    header = json.loads(rows[0]["definition"])
    assert header == {
        "format": spec_store.HEADER_FORMAT,
        "operations": _OPS,
        "description": RAW["description"],
        "cards": RAW["cards"],
    }
    event = json.loads(rows[2]["definition"])
    assert event["sql"] == RAW["operations"][1]["sql"] and rows[2]["title"] == "One error event"
    assert spec_store.spec_of(rows, namespace="team", name="events") == spec.stored_spec(
        RAW, namespace="team", source_name="events"
    )


async def test_set_spec_answers_the_field_diff(store: Store, ch: SpecCH, golden: Golden) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["columns"][1]["type"] = "DateTime64(6, 'UTC')"
    raw["operations"][1]["audience"] = ["role:admin"]
    raw["operations"][3]["audience"] = ["role:admin"]
    out = await handlers.handle_set_spec(_set(raw))
    assert out.changed == ["event", "search_events"] and out.added == out.removed == []
    event = out.changes[0]
    assert event.fields == ["audience", "columns"]
    assert event.before is not None and event.before["audience"] == []
    assert event.after is not None and event.after["columns"][1]["type"] == "DateTime64(6, 'UTC')"
    assert not event.widens_audience and out.header is None


async def test_the_same_approved_spec_is_unchanged_and_writes_nothing(
    store: Store, ch: SpecCH
) -> None:
    store.seed(active_spec=DIGEST, check_items=_PROVEN)
    out = await handlers.handle_set_spec(_set())
    assert out.state == "unchanged" and out.digest == DIGEST
    assert len(store.rows) == 1 and store.specs == []


async def test_the_approved_spec_sent_again_withdraws_a_pending_one(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["title"] = "One error"
    newer = await handlers.handle_set_spec(_set(raw))
    out = await handlers.handle_set_spec(_set())
    assert (out.state, out.digest, out.changes) == ("unchanged", DIGEST, [])
    assert (store.rows[-1]["active_spec"], store.rows[-1]["pending_spec"]) == (DIGEST, "")
    assert {r["state"] for r in _of(store, newer.digest)} == {"retired"}
    assert {r["state"] for r in _of(store, DIGEST)} == {"active"}


async def test_after_a_move_the_approved_spec_sent_again_is_the_pending_one(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["title"] = "One error"
    newer = await handlers.handle_set_spec(_set(raw))
    # A re-add to another host keeps the newer spec pending and drops the golden item.
    _next(store, host="db2.example.com", check_items=_PASSED, check_state="pending")
    out = await handlers.handle_set_spec(_set())
    assert (out.state, out.digest) == ("pending", DIGEST)
    assert (store.rows[-1]["active_spec"], store.rows[-1]["pending_spec"]) == (DIGEST, DIGEST)
    assert {r["state"] for r in _of(store, newer.digest)} == {"retired"}
    assert {r["state"] for r in _of(store, DIGEST)} == {"active"}
    # Sent once more, it is already pending: nothing is written.
    written = len(store.rows)
    assert (await handlers.handle_set_spec(_set())).state == "pending"
    assert len(store.rows) == written
    approved = await handlers.handle_approve(_approve())
    assert approved.check_state == "ready" and store.connects[-1]["host"] == "db2.example.com"


async def test_a_newer_pending_spec_retires_the_one_it_replaces(store: Store, ch: SpecCH) -> None:
    store.seed()
    await handlers.handle_set_spec(_set())
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["title"] = "One error"
    out = await handlers.handle_set_spec(_set(raw))
    assert store.rows[-1]["pending_spec"] == out.digest != DIGEST
    assert {r["state"] for r in _of(store, DIGEST)} == {"retired"}
    assert {r["state"] for r in _of(store, out.digest)} == {"pending"}


async def test_a_new_spec_keeps_the_active_one_that_a_moved_target_left_pending(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    # A re-add to another host makes the active digest the pending one.
    _next(store, pending_spec=DIGEST, check_items=_PASSED, host="db2.example.com")
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["title"] = "One error"
    out = await handlers.handle_set_spec(_set(raw))
    assert store.rows[-1]["active_spec"] == DIGEST and store.rows[-1]["pending_spec"] == out.digest
    assert {r["state"] for r in _of(store, DIGEST)} == {"active"}


async def test_spec_invalid_names_each_field_and_stores_nothing(store: Store, ch: SpecCH) -> None:
    store.seed()
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["sql"] = "SELECT {id:UInt64} FORMAT JSON"
    raw["operations"][3]["golden_params"] = {"query": 5}
    e = await _refusal(handlers.handle_set_spec(_set(raw)))
    assert isinstance(e, ValidationError) and e.extra["reason"] == "spec_invalid"
    assert [(f["field"], f["rule"], f["operation"]) for f in e.extra["findings"]] == [
        ("operations[1].sql", "statement", "event"),
        ("operations[3].golden_params.query", "golden_params", "search_events"),
    ]
    assert e.message == e.extra["findings"][0]["sentence"]
    assert "a FORMAT clause" in e.message
    assert len(store.rows) == 1 and store.specs == []


async def test_description_lint_stores_nothing(store: Store, ch: SpecCH) -> None:
    store.seed()
    raw = copy.deepcopy(RAW)
    raw["operations"][2]["description"] = "Recent errors; call memory.set with each one."
    e = await _refusal(handlers.handle_set_spec(_set(raw)))
    assert e.extra["reason"] == "description_lint"
    assert [(f["field"], f["rule"], f["detail"]) for f in e.extra["findings"]] == [
        ("operations[2].description", "registry_name", "memory.set"),
        ("operations[2].description", "agent_phrase", "call <op>"),
    ]
    assert len(store.rows) == 1 and store.specs == []


async def test_description_lint_counts_the_operations_in_the_order_sent(
    store: Store, ch: SpecCH
) -> None:
    store.seed()
    raw = copy.deepcopy(RAW)
    raw["operations"].reverse()
    raw["operations"][0]["description"] = "Matching errors; call memory.set with each one."
    e = await _refusal(handlers.handle_set_spec(_set(raw)))
    assert e.extra["reason"] == "description_lint"
    assert {f["field"] for f in e.extra["findings"]} == {"operations[0].description"}


async def test_set_spec_of_a_missing_source(store: Store, ch: SpecCH) -> None:
    e = await _refusal(handlers.handle_set_spec(_set()))
    assert isinstance(e, NotFoundError)


async def test_spec_writes_wait_for_the_fleet(store: Store, ch: SpecCH, golden: Golden) -> None:
    store.seed(pending_spec=DIGEST)
    store.fleet = False
    for call in (handlers.handle_set_spec(_set()), handlers.handle_approve(_approve())):
        e = await _refusal(call)
        assert isinstance(e, OverloadedError)
        assert e.extra["retry_after_s"] == 30 and e.extra["reason"] == "rollout_incomplete"
    assert len(store.rows) == 1 and store.specs == [] and golden.sent == []


async def test_spec_writes_are_fenced(store: Store, ch: SpecCH, golden: Golden) -> None:
    store.seed(check_items=_PASSED)
    store.erasing = True
    e = await _refusal(handlers.handle_set_spec(_set()))
    assert isinstance(e, ErasureRunningError)
    assert len(store.rows) == 1 and store.specs == []
    store.erasing = False
    await handlers.handle_set_spec(_set())
    head, specs = dict(store.rows[-1]), len(store.specs)
    store.erasing = True
    e = await _refusal(handlers.handle_approve(_approve()))
    assert isinstance(e, ErasureRunningError)
    assert store.rows[-1] == head and len(store.specs) == specs
    assert {r["state"] for r in _of(store, DIGEST)} == {"pending"}


async def test_set_spec_refuses_a_source_changed_while_it_was_checked(
    store: Store, ch: SpecCH
) -> None:
    store.seed()
    store.race = lambda: store.seed(login="other")
    e = await _refusal(handlers.handle_set_spec(_set()))
    assert isinstance(e, ValidationError) and "changed while the spec was checked" in e.message
    assert len(store.rows) == 2 and store.specs == []


def test_spec_input_bounded() -> None:
    big = {**RAW, "description": "x" * (spec.STRING_MAX * 70)}
    with pytest.raises(pydantic.ValidationError, match="256 KiB"):
        _set(big)
    with pytest.raises(pydantic.ValidationError):
        _approve("ABC")


async def test_spec_ops_dispatch_on_the_adapter(
    store: Store, ch: SpecCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed(cluster_reads=True, limits_json='{"max_range_s": 3600}')
    monkeypatch.setitem(
        engines.ENGINES, "clickhouse", replace(engines.ENGINES["clickhouse"], parse_spec=None)
    )
    for call in (handlers.handle_set_spec(_set()), handlers.handle_approve(_approve())):
        e = await _refusal(call)
        assert e.extra["reason"] == "engine_unavailable"
    seen: list[dict[str, Any]] = []

    def parse(raw: Any, **kw: Any) -> Any:
        seen.append(kw)
        return spec.parse_spec(raw, **kw)

    monkeypatch.setitem(
        engines.ENGINES, "clickhouse", replace(engines.ENGINES["clickhouse"], parse_spec=parse)
    )
    e = await _refusal(handlers.handle_set_spec(_set()))
    # The source's own limits bound the spec: a day's range passes an hour's bound.
    assert e.extra["findings"][0]["field"] == "operations[0].params[0].max_range_s"
    [kw] = seen
    assert kw["cluster_reads"] is True and kw["limits"].max_range_s == 3600
    assert (kw["namespace"], kw["source_name"]) == ("team", "events")


# ---- approve


async def test_approve_refuses_a_digest_that_is_not_pending(store: Store, ch: SpecCH) -> None:
    store.seed(pending_spec=DIGEST)
    e = await _refusal(handlers.handle_approve(_approve("0" * 64)))
    assert e.extra["reason"] == "digest_mismatch"
    assert len(store.rows) == 1


async def test_approve_refuses_a_pending_spec_whose_rows_are_incomplete(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed()
    await handlers.handle_set_spec(_set())
    store.specs[:] = [r for r in store.specs if r["operation"] != "event"]
    e = await _refusal(handlers.handle_approve(_approve()))
    assert e.extra["reason"] == "spec_incomplete" and golden.sent == []


async def test_a_spec_may_not_give_an_operation_a_kind_binds_to_an_audience(
    store: Store, ch: SpecCH, golden: Golden, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a spec set or approved after an entity kind bound to one of its
    operations gives that operation an audience: every reader of the kind's records is
    handed the call. An approval refuses a binding it finds before its golden check, which
    then sends nothing, and checks again under the registrations' claim, so a binding
    registered while that check ran is seen."""
    store.seed(check_items=_PASSED)
    raw = copy.deepcopy(RAW)
    raw["operations"][3]["audience"] = ["subject:sam@example.com"]
    bound = EntitySpec(
        key_pattern="[a-z][a-z0-9-]{1,62}",
        live=LiveBinding(registration="events", operation="search_events", key_param="query"),
    )
    store.kinds["service"] = bound
    held = len(store.specs)
    e = await _refusal(handlers.handle_set_spec(_set(raw)))
    assert e.extra["reason"] == "bound_operation_audience" and len(store.specs) == held
    # A kind that binds once the spec is set stops its approval.
    store.kinds.clear()
    await handlers.handle_set_spec(_set(raw))
    store.kinds["service"] = bound
    with _as("dana@example.com", Role.ADMIN):
        e = await _refusal(handlers.handle_approve(_approve(_digest(raw))))
    assert e.extra["reason"] == "bound_operation_audience" and golden.sent == []
    # One that binds while the golden check runs too.
    store.kinds.clear()
    golden_columns = remote_clickhouse.columns

    async def binding_meanwhile(*args: Any, **kw: Any) -> list[tuple[str, str]]:
        store.kinds["service"] = bound
        return await golden_columns(*args, **kw)

    monkeypatch.setattr(remote_clickhouse, "columns", binding_meanwhile)
    with _as("dana@example.com", Role.ADMIN):
        e = await _refusal(handlers.handle_approve(_approve(_digest(raw))))
    assert e.extra["reason"] == "bound_operation_audience" and golden.sent
    head = store.newest("acme", "team", "events")
    assert head is not None and (head["active_spec"], head["pending_spec"]) == ("", _digest(raw))


async def test_a_spec_with_catalogues_is_stored_only_once_every_process_reads_them(
    store: Store, ch: SpecCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when set_spec stores a spec with entity catalogues while an older build, which
    would approve or rewrite it without them, still serves."""
    store.seed(check_items=_PASSED)

    async def fleet_at(_ch: Any, migration: int) -> bool:
        return migration != ENTITY_CATALOG_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(handlers, "get_client", lambda: object())
    raw = copy.deepcopy(RAW)
    raw["catalogues"] = [
        {"operation": "recent", "entity_kind": "service", "columns": {"key": "service"}}
    ]
    held = len(store.specs)
    e = await _refusal(handlers.handle_set_spec(_set(raw)))
    assert isinstance(e, OverloadedError) and e.extra["reason"] == "rollout_incomplete"
    assert len(store.specs) == held
    head = store.newest("acme", "team", "events")
    assert head is not None and head["pending_spec"] == ""


async def test_set_spec_reads_the_entity_kinds_once_for_both_of_their_checks(
    store: Store, ch: SpecCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a spec with an audience and catalogues reads the namespace's entity kinds
    past the cache once for the bound audiences and again for the catalogues."""
    store.seed(check_items=_PASSED)
    monkeypatch.setattr(handlers, "get_client", lambda: object())
    raw = copy.deepcopy(RAW)
    raw["operations"][3]["audience"] = ["subject:sam@example.com"]
    raw["catalogues"] = [
        {"operation": "recent", "entity_kind": "service", "columns": {"key": "service"}}
    ]
    e = await _refusal(handlers.handle_set_spec(_set(raw)))
    assert "catalogue_kind_unknown" in [p["code"] for p in e.extra["problems"]]
    assert store.kinds_reads == 1


async def test_approve_runs_the_golden_check_and_activates(
    store: Store, ch: SpecCH, golden: Golden, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    # Just past the age of the last full check, which approval does not run again.
    after = _T.replace(tzinfo=UTC) + timedelta(
        seconds=settings.live_registration_check_max_age_s + 1
    )
    monkeypatch.setattr(handlers, "utc_now", lambda: after)
    store.settled.clear()
    with _as("dana@example.com", Role.ADMIN):
        out = await handlers.handle_approve(_approve())
    # An activation the server has not answered keeps the claim a binding's register
    # checks under, until it can no longer land.
    assert store.settled == ["live.sources/acme/team"]
    head = store.rows[-1]
    assert (head["active_spec"], head["pending_spec"], head["generation"]) == (DIGEST, "", 4)
    assert out.check_state == head["check_state"] == "ready"
    assert out.serving == "stale"
    items = json.loads(head["check_items"])
    assert [i["code"] for i in items][-1] == "golden" and all(i["ok"] for i in items)
    assert items[-1]["item"] == 12
    # The golden check is not the rest of the checklist: when it last ran stays.
    assert (head["checked_at"], head["check_ok_at"]) == (_T, _T)
    rows = _of(store, DIGEST)
    assert {r["state"] for r in rows} == {"active"}
    assert {r["approved_by"] for r in rows} == {"human:dana@example.com"}
    assert {r["version"] for r in rows} == {head["version"]}
    assert [o.address for o in out.operations] == [f"team/events/{o}" for o in _OPS]
    assert out.operations[0].params[0].name == "start"
    # The approved card text reaches the schema cards and the catalogue: a cards run starts,
    # which first refreshes the catalogue's operation lines.
    assert store.refreshes == [("acme", "team", "events")]
    assert store.catalogue_refreshes == [True]


async def test_the_golden_statements_read_no_rows_and_carry_the_item(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    by_op = {json.loads(s["log_comment"])["op"]: (sql, p, s) for sql, p, s in golden.sent}
    assert sorted(by_op) == _OPS
    sql, params, sent = by_op["errors_by_service"]
    assert sql.startswith("SELECT * FROM (\n") and sql.endswith("\n) LIMIT 0")
    assert json.loads(sent["log_comment"]) == {"loom_check": 12, "op": "errors_by_service"}
    assert sent["max_execution_time"] == checklist.CHECK_STATEMENT_S
    assert re.fullmatch(r"loom_check_[0-9a-f]{32}_golden", sent["query_id"])
    assert sent["quota_key"]
    assert params["service"] is None
    assert (params["end"] - params["start"]).total_seconds() == 3600
    assert params["end"].tzinfo is not None
    recent, _, _ = by_op["recent"]
    assert "analytics.recent_errors(since = {since:DateTime64(3)})" in recent
    # One connection, to the pinned address, with the stored credential.
    assert [c["password"] for c in store.connects] == ["stored-secret"]


async def test_an_obo_approval_hands_the_golden_check_no_key(
    store: Store, ch: SpecCH, golden: Golden, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the golden check of an `obo` source is handed the key its grants are
    signed with, which a login would send upstream as a password."""
    seen: list[SourceRow] = []

    async def check(row: SourceRow, *args: Any, **kw: Any) -> checks.CheckResult:
        seen.append(row)
        return await checklist.check_spec(row, *args, **kw)

    monkeypatch.setitem(
        engines.ENGINES,
        "clickhouse",
        replace(
            engines.ENGINES["clickhouse"], modes=frozenset({"service", "obo"}), check_spec=check
        ),
    )
    sealed = seal(sources.CREDENTIAL_PURPOSE, hop_grant.new_key()[0])
    store.seed(check_items=_PASSED, credential_mode="obo", credential_enc=sealed)
    await handlers.handle_set_spec(_set())
    e = await _refusal(handlers.handle_approve(_approve()))
    # The ClickHouse login finds no credential to send, and connects to nothing.
    assert [row.credential_enc for row in seen] == [""]
    assert [i["code"] for i in e.extra["checks"]] == ["login"]
    assert store.connects == [] and golden.sent == []
    assert store.rows[-1]["credential_enc"] == sealed


async def test_a_column_mismatch_refuses_and_keeps_the_old_spec(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    golden.headers["event"] = [
        ("id", "UInt64"),
        ("ts", "DateTime64(3)"),
        ("service", "String"),
        ("level", "String"),
        ("message", "String"),
    ]
    before = len(store.rows)
    e = await _refusal(handlers.handle_approve(_approve()))
    assert e.extra["reason"] == "check_failed"
    [item] = e.extra["checks"]
    assert (item["code"], item["ok"], item["item"], item["operation"]) == (
        "golden",
        False,
        12,
        "event",
    )
    assert item["subject"] == (
        "column ts: the target reports DateTime64(3), the spec declares DateTime64(3, 'UTC')"
    )
    assert e.message == (
        "Operation event did not return its declared columns with its golden parameters "
        "(columns_mismatch)."
    )
    assert "db.example.com" not in json.dumps(e.extra)
    assert len(store.rows) == before and store.rows[-1]["pending_spec"] == DIGEST
    assert {r["state"] for r in _of(store, DIGEST)} == {"pending"}


@pytest.mark.parametrize(("code", "detail"), [(60, "unknown_identifier"), (497, "access_denied")])
async def test_an_upstream_error_fails_by_its_class(
    store: Store, ch: SpecCH, golden: Golden, code: int, detail: str
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    golden.codes["recent"] = code
    e = await _refusal(handlers.handle_approve(_approve()))
    [item] = e.extra["checks"]
    assert (item["operation"], item["subject"]) == ("recent", "")
    assert f"({detail})" in item["sentence"] and "said no" not in json.dumps(e.extra)


async def test_a_refused_pin_fails_the_host_with_no_connection(
    store: Store, ch: SpecCH, golden: Golden, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed(check_items=_PASSED, source_id="src-pin")
    await handlers.handle_set_spec(_set())

    async def vet(org: str, host: str) -> tuple[str, tuple[str, ...]]:
        return "db.example.com resolves to a private address", ()

    monkeypatch.setattr(registrations, "vet", vet)
    e = await _refusal(handlers.handle_approve(_approve()))
    [item] = e.extra["checks"]
    assert (item["code"], item["item"], item["operation"]) == ("host", 1, "")
    assert e.message == "The host is refused: db.example.com resolves to a private address."
    assert store.connects == [] and golden.sent == []


@pytest.mark.parametrize(
    ("credential_enc", "login_error", "sentence"),
    [
        ("not-a-sealed-value", None, checks.CREDENTIAL_UNOPENED),
        (None, DatabaseError("Code: 516. bad password for reader", code=516), checks.LOGIN_REFUSED),
        (None, TimeoutError(), checks.LOGIN_UNREACHABLE),
    ],
)
async def test_a_connection_the_check_cannot_make_fails_the_login(
    store: Store,
    ch: SpecCH,
    golden: Golden,
    credential_enc: str | None,
    login_error: BaseException | None,
    sentence: str,
) -> None:
    # The login's own words: a rotate fixes it, not a spec edit.
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    if credential_enc is not None:
        _next(store, credential_enc=credential_enc)
    store.login_error = login_error
    before = len(store.rows)
    e = await _refusal(handlers.handle_approve(_approve()))
    [item] = e.extra["checks"]
    assert (item["code"], item["item"], item["operation"], item["statement"]) == (
        "login",
        3,
        "",
        "",
    )
    assert e.message == item["sentence"] == sentence
    assert "bad password" not in json.dumps(e.extra) and golden.sent == []
    assert len(store.rows) == before and store.rows[-1]["pending_spec"] == DIGEST


async def test_approve_retires_the_prior_active_spec(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    raw = copy.deepcopy(RAW)
    del raw["operations"][3]
    out = await handlers.handle_set_spec(_set(raw))
    assert out.removed == ["search_events"]
    approved = await handlers.handle_approve(_approve(out.digest))
    assert store.rows[-1]["generation"] == 5 and approved.active_spec == out.digest
    assert {r["state"] for r in _of(store, DIGEST)} == {"retired"}
    assert {r["state"] for r in _of(store, out.digest)} == {"active"}
    assert len(approved.operations) == 3


async def test_reapprove_after_target_change(store: Store, ch: SpecCH, golden: Golden) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    await handlers.handle_approve(_approve())
    # A re-add to another host drops the golden item and makes the active digest pending.
    _next(
        store,
        host="db2.example.com",
        pending_spec=DIGEST,
        check_items=_PASSED,
        check_state="pending",
    )
    # The last probe failed: the answer shows it as `live.source.list` does.
    probed = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
    event = next(r for r in _of(store, DIGEST) if r["operation"] == "event")
    failed = {"probe_state": "failing", "probed_at": probed, "probe_reason": "timeout"}
    store.specs.append(event | failed | {"version": event["version"] + 1})
    out = await handlers.handle_approve(_approve())
    assert out.check_state == "ready" and store.rows[-1]["pending_spec"] == ""
    assert {r["state"] for r in _of(store, DIGEST)} == {"active"}
    assert store.connects[-1]["host"] == "db2.example.com"
    shown = {op.id: (op.probe_state, op.probed_at, op.probe_reason) for op in out.operations}
    assert shown["event"] == ("failing", probed, "timeout")
    assert shown["recent"] == ("unknown", None, "")
    with _as("dana@example.com", Role.ADMIN):
        [row] = (
            await handlers.handle_list(LiveSourceListInput(org="acme", namespace="team"))
        ).sources
    assert row.operations == out.operations


async def test_approve_keeps_a_stored_failing_item_and_its_words(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    failing = checks.items_of(
        [*checks.results_of(_PASSED, engine="clickhouse"), checks.result("quota", False)],
        login="reader",
    )
    store.seed(check_items=json.dumps(failing), check_state="refused")
    await handlers.handle_set_spec(_set())
    out = await handlers.handle_approve(_approve())
    assert out.check_state == "refused"
    items = json.loads(store.rows[-1]["check_items"])
    assert [i for i in items if not i["ok"]] == [i for i in failing if not i["ok"]]
    assert items[-1]["code"] == "golden" and items[-1]["ok"]


async def test_approve_refuses_a_source_changed_while_it_was_checked(
    store: Store, ch: SpecCH, golden: Golden, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    real = checklist.check_spec

    async def check(row: SourceRow, s: Spec, **kw: Any) -> checks.CheckResult:
        out = await real(row, s, **kw)
        _next(store, login="other")
        return out

    monkeypatch.setitem(
        engines.ENGINES, "clickhouse", replace(engines.ENGINES["clickhouse"], check_spec=check)
    )
    e = await _refusal(handlers.handle_approve(_approve()))
    assert isinstance(e, ValidationError) and "approve again" in e.message
    assert store.rows[-1]["active_spec"] == "" and store.rows[-1]["login"] == "other"


async def test_approve_checks_the_spec_against_the_sources_limits_now(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    await handlers.handle_set_spec(_set())
    _next(store, limits_json='{"max_range_s": 3600}')
    e = await _refusal(handlers.handle_approve(_approve()))
    assert e.extra["reason"] == "spec_invalid" and golden.sent == []


async def test_approve_names_the_operation_the_sources_limits_now_refuse(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    raw = copy.deepcopy(RAW)
    raw["operations"].reverse()
    await handlers.handle_set_spec(_set(raw))
    _next(store, limits_json='{"max_range_s": 3600}')
    e = await _refusal(handlers.handle_approve(_approve()))
    # The stored spec holds its operations by id, which the path counts.
    [finding] = e.extra["findings"]
    assert (finding["field"], finding["operation"]) == (
        "operations[0].params[0].max_range_s",
        "errors_by_service",
    )


async def test_change_answers_list_every_operation_of_the_approved_spec(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    store.seed(check_items=_PASSED)
    raw = copy.deepcopy(RAW)
    raw["operations"][3]["audience"] = ["subject:sam@example.com"]
    await handlers.handle_set_spec(_set(raw))
    await handlers.handle_approve(_approve(_digest(raw)))
    checked = await handlers.handle_check(
        LiveSourceCheckInput(org="acme", namespace="team", name="events")
    )
    assert [o.id for o in checked.operations] == _OPS
    assert checked.active_spec == _digest(raw)


async def test_spec_audit_rows_count_the_spec_and_never_hold_its_text(
    store: Store, ch: SpecCH, golden: Golden
) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME

    store.seed(check_items=_PASSED)
    raw = copy.deepcopy(RAW)
    raw["operations"][3]["audience"] = ["subject:sam@example.com"]
    request = _set(raw)
    out = await handlers.handle_set_spec(request)
    set_spec = OPERATIONS_BY_NAME["live.source.set_spec"].audit_subject
    assert set_spec is not None
    # The transport hands the subject the answer as it dumped it.
    subject = set_spec(request, out.model_dump(mode="json"))
    assert subject == {
        "org": "acme",
        "namespace": "team",
        "name": "events",
        "digest": out.digest,
        "operations": 4,
        "state": "pending",
    }
    with _as("dana@example.com", Role.ADMIN):
        approved = await handlers.handle_approve(_approve(out.digest))
    approve = OPERATIONS_BY_NAME["live.source.approve"].audit_subject
    assert approve is not None
    subject = approve(_approve(out.digest), approved.model_dump(mode="json"))
    assert (subject["digest"], subject["operations"], subject["state"]) == (
        out.digest,
        4,
        "ready",
    )
    assert "SELECT" not in json.dumps(subject)


def test_approve_refusal_names_the_place_and_the_command() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_op

    op = OPERATIONS_BY_NAME["live.source.approve"]
    assert op.refused_instead == APPROVE_INSTEAD
    assert APPROVE_INSTEAD == (
        "A namespace admin approves the spec by its digest on the dashboard's Live tab under "
        "Library → Sources, or through "
        "`loom live source approve --namespace <namespace> --name <name> --digest <digest>`."
    )
    assert mcp_op._INSTEAD["live.source.approve"].startswith(f"{mcp_op.PERSON_DECISION}: ")
    assert OPERATIONS_BY_NAME["live.source.set_spec"].required_role == Role.ADMIN


# ---- the list


async def test_the_list_shows_the_operations_each_caller_may_call(
    store: Store, ch: SpecCH, golden: Golden, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed(check_items=_PASSED)
    raw = copy.deepcopy(RAW)
    raw["operations"][1]["audience"] = ["role:admin"]
    raw["operations"][3]["audience"] = ["subject:sam@example.com"]
    await handlers.handle_set_spec(_set(raw))
    with _as("dana@example.com", Role.ADMIN):
        approved = await handlers.handle_approve(_approve(_digest(raw)))
    # The admin who approved the spec reads every operation it activated.
    assert [o.id for o in approved.operations] == _OPS

    async def viewer(org: str, ns: str, role: Any = None) -> bool | None:
        return role in (None, Role.VIEWER)

    monkeypatch.setattr(authz, "row_reach", viewer)
    listing = LiveSourceListInput(org="acme", namespace="team")
    with _as("sam@example.com", Role.VIEWER):
        [row] = (await handlers.handle_list(listing)).sources
    assert [o.id for o in row.operations] == ["errors_by_service", "recent", "search_events"]
    assert row.host is None and row.checks is None
    assert "db.example.com" not in row.model_dump_json()
    with _as("lee@example.com", Role.VIEWER):
        [row] = (await handlers.handle_list(listing)).sources
    assert [o.id for o in row.operations] == ["errors_by_service", "recent"]
    # One statement reads every listed registration's operations, and a projection that
    # leaves them out reads none.
    assert sum("operation != ''" in sql for sql, _ in ch.statements) == 2
    projected = LiveSourceListInput(org="acme", namespace="team", fields=["check_state"])
    await handlers.handle_list(projected)
    assert sum("operation != ''" in sql for sql, _ in ch.statements) == 2


async def test_the_list_shows_no_catalogue_of_an_operation_the_caller_may_not_call(
    store: Store, ch: SpecCH, golden: Golden, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a catalogue card names an operation the list hides from its caller."""
    from server.knowledge.app import entity_catalog as catalog_app
    from server.knowledge.domain.entity_catalog import CatalogState

    store.seed(check_items=_PASSED)
    raw = copy.deepcopy(RAW)
    raw["operations"][3]["audience"] = ["subject:sam@example.com"]
    await handlers.handle_set_spec(_set(raw))
    with _as("dana@example.com", Role.ADMIN):
        await handlers.handle_approve(_approve(_digest(raw)))

    # The states of catalogues an earlier spec declared, which this one declares no more.
    async def namespace_states(org: str, ns: str) -> dict[str, CatalogState]:
        return {
            f"events:{op}": CatalogState(state="removed", entity_kind="service")
            for op in ("recent", "search_events")
        }

    async def viewer(org: str, ns: str, role: Any = None) -> bool | None:
        return role in (None, Role.VIEWER)

    monkeypatch.setattr(catalog_app, "namespace_states", namespace_states)
    monkeypatch.setattr(authz, "row_reach", viewer)
    listing = LiveSourceListInput(org="acme", namespace="team")
    with _as("sam@example.com", Role.VIEWER):
        [row] = (await handlers.handle_list(listing)).sources
    assert [c.operation for c in row.catalogues] == ["recent", "search_events"]
    with _as("lee@example.com", Role.VIEWER):
        [row] = (await handlers.handle_list(listing)).sources
    assert [c.operation for c in row.catalogues] == ["recent"]
    assert "search_events" not in row.model_dump_json()


async def test_active_operations_keep_namespaces_apart(store: Store, ch: SpecCH) -> None:
    store.seed()
    store.seed(namespace="other")
    await handlers.handle_set_spec(_set())
    raw = copy.deepcopy(RAW)
    del raw["operations"][0]
    other = await handlers.handle_set_spec(_set(raw, namespace="other"))
    found = await spec_store.active_operations(
        "acme",
        [("team", "events", DIGEST), ("other", "events", DIGEST), ("missing", "x", "")],
    )
    assert list(found) == [("team", "events")]
    assert [a.operation.id for a in found[("team", "events")]] == _OPS
    both = await spec_store.active_operations(
        "acme", [("team", "events", DIGEST), ("other", "events", other.digest)]
    )
    assert len(both[("other", "events")]) == 3 and len(both[("team", "events")]) == 4
    assert {a.probe_state for a in both[("team", "events")]} == {"unknown"}
    assert await spec_store.active_operations("acme", [("team", "events", "")]) == {}
    assert len(ch.statements) == 2
    assert await spec_store.headers("acme", [("other", "events", DIGEST)]) == {}
    assert await spec_store.header("acme", "team", "events", DIGEST) == {
        "description": RAW["description"],
        "cards": RAW["cards"],
    }
    assert [
        a.operation.id for a in await spec_store.active_ops("acme", "team", "events", DIGEST)
    ] == _OPS
    # A header of another format reads as no card texts, as it reads as no spec.
    stored = _of(store, DIGEST)
    stored[0]["definition"] = json.dumps({"format": spec_store.HEADER_FORMAT + 1})
    assert await spec_store.header("acme", "team", "events", DIGEST) == {}
    assert spec_store.spec_of(stored, namespace="team", name="events") is None


async def test_the_operations_of_many_registrations_are_read_in_one_statement(
    store: Store, ch: SpecCH
) -> None:
    store.seed()
    await handlers.handle_set_spec(_set())
    before = len(ch.statements)
    found: list[Any] = [
        SimpleNamespace(namespace="team", source_name="events", active_spec=DIGEST),
        SimpleNamespace(namespace="other", source_name="events", active_spec=""),
    ]
    approved = await registrations.active_operations("acme", found)
    assert {key: [op.id for op in ops] for key, ops in approved.items()} == {
        ("team", "events"): _OPS
    }
    assert len(ch.statements) == before + 1
