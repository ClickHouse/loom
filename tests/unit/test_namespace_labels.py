"""The namespace label state (`server/auth/namespace_labels.py`): one cached read per org of
the label settings and incarnations, failing closed, and the gate's last step, which answers
a namespace whose settings carry a default label as a name that does not exist to a request
that does not read every namespace the label names, on every request form; auth off reads
every namespace (docs/architecture/labels.md, the step itself: tests/unit/test_filter_reach.py)."""

from __future__ import annotations

from typing import Any

import pytest

from server.auth import authz, context, namespace_labels
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo, AuthorizationClaims
from server.core import grant_cache, label_scope
from server.core.errors import BackendUnavailableError
from server.operations.base import Role
from tests.unit.ch_fake import RecordingCH

ORG = "acme"
HIDDEN, OPEN = "payroll", "team"


def _state(**settings_of: dict[str, Any]) -> Any:
    """A `_load` that answers the given settings rows, by namespace."""
    rows = [{"namespace": ns, **row} for ns, row in settings_of.items()]

    async def load(org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of(rows, ())

    return load


@pytest.fixture(autouse=True)
def _fresh() -> Any:
    set_current_auth(None)
    grant_cache.clear()
    yield
    set_current_auth(None)
    grant_cache.clear()


@pytest.fixture
def hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """`payroll` carries a default label, `hr`, which no caller reads; `team` has no
    settings row."""
    monkeypatch.setattr(namespace_labels, "_load", _state(payroll={"default_label": ["hr"]}))
    real = authz.claims_reach

    async def claims_reach(auth: Any, org: str, namespace: str, *a: Any) -> bool | None:
        return False if namespace == "hr" else await real(auth, org, namespace, *a)

    monkeypatch.setattr(authz, "claims_reach", claims_reach)


def _admin() -> AuthInfo:
    return AuthInfo(
        subject="root",
        org=ORG,
        namespaces=("*",),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )


def _reads(ch: RecordingCH, settings_rows: Any, incarnation_rows: Any) -> RecordingCH:
    return ch.on("FROM loom.namespace_label_settings", settings_rows).on(
        "FROM loom.namespace_incarnations", incarnation_rows
    )


# --- the read ---------------------------------------------------------------------


@pytest.mark.label_state
async def test_one_read_of_each_table_answers_every_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _reads(
        RecordingCH(),
        [
            {
                "namespace": HIDDEN,
                "default_label": ["hr", "finance"],
                "working_for": [],
                "declassify_role": "group:g1",
                "label_person_writes": 1,
                "declassify_review": 0,
            }
        ],
        [{"namespace": "old", "incarnation": 7}],
    ).install(monkeypatch)
    facts = await namespace_labels.facts(ORG, [HIDDEN, "old", OPEN])
    assert facts[HIDDEN] == namespace_labels.NamespaceLabelFacts(
        default_label=("hr", "finance"),
        declassify_role="group:g1",
        label_person_writes=True,
    )
    assert facts["old"] == namespace_labels.NamespaceLabelFacts(incarnation=7)
    assert facts[OPEN] == namespace_labels.NamespaceLabelFacts()
    assert (await namespace_labels.facts(ORG, [HIDDEN]))[HIDDEN].default_label
    # Cached: the second answer reads nothing.
    assert len(ch.statements(kind="query_all")) == 2
    for statement in ch.statements(kind="query_all"):
        assert "FINAL" in statement.sql and "ORDER BY namespace" in statement.sql
        assert statement.params == {"org": ORG, "cap": namespace_labels.ROWS_MAX}


@pytest.mark.label_state
async def test_a_failed_read_refuses_and_the_next_request_reads_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    down = True

    def settings_rows(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if down:
            raise ConnectionError("the read failed")
        return [{"namespace": HIDDEN, "default_label": ["hr"]}]

    _reads(RecordingCH(), settings_rows, []).install(monkeypatch)
    with pytest.raises(namespace_labels.LabelStateUnavailable) as refused:
        await namespace_labels.facts(ORG, [HIDDEN])
    assert isinstance(refused.value, BackendUnavailableError)
    assert refused.value.status_code == 503
    assert refused.value.extra.get("retry_after_s") == 5
    assert refused.value.extra.get("reason") == "label_state_unavailable"
    # The gate refuses too: no request is served as if no namespace had a setting.
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels.filter_reach(_admin(), ORG, OPEN, Role.VIEWER)
    down = False
    assert (await namespace_labels.facts(ORG, [HIDDEN]))[HIDDEN].default_label == ("hr",)


@pytest.mark.label_state
async def test_an_org_at_the_bound_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(namespace_labels, "ROWS_MAX", 2)
    rows = [{"namespace": f"n{i}", "default_label": []} for i in range(2)]
    _reads(RecordingCH(), rows, []).install(monkeypatch)
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels.facts(ORG, [OPEN])


# --- the writes and the watermark ----------------------------------------------------


@pytest.mark.label_state
async def test_a_settings_write_moves_the_watermark_and_the_next_read_sees_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: list[dict[str, Any]] = []
    ch = _reads(RecordingCH(), lambda sql, params: list(stored), []).install(monkeypatch)
    assert (await namespace_labels.facts(ORG, [HIDDEN]))[HIDDEN].default_label == ()
    settings = namespace_labels.with_settings(
        namespace_labels.NamespaceLabelFacts(), default_label=["hr", "hr"]
    )
    await namespace_labels.put_settings(ORG, HIDDEN, settings, set_by="root")
    row = ch.inserted("namespace_label_settings")[0]
    assert row["default_label"] == ["hr"] and row["set_by"] == "root"
    assert row["declassify_role"] == "admin" and row["version"] > 0
    assert [r["kind"] for r in ch.inserted("acl_versions")] == [namespace_labels.KIND]
    stored.append({"namespace": HIDDEN, "default_label": ["hr"]})
    assert (await namespace_labels.facts(ORG, [HIDDEN]))[HIDDEN].default_label == ("hr",)


@pytest.mark.parametrize("field", ["incarnation", "colour"])
def test_a_change_takes_only_the_settings(field: str) -> None:
    with pytest.raises(ValueError, match=field):
        namespace_labels.with_settings(namespace_labels.NamespaceLabelFacts(), **{field: 1})


async def test_an_incarnation_is_its_rows_version(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)
    await namespace_labels.bump_incarnation(ORG, [OPEN, HIDDEN], 1_700_000_000_000_000_000)
    rows = ch.inserted("namespace_incarnations")
    assert [r["namespace"] for r in rows] == [OPEN, HIDDEN]
    assert all(r["incarnation"] == r["version"] == 1_700_000_000_000_000_000 for r in rows)
    # One insert of the rows, then the watermark.
    assert [c.table for c in ch.calls if c.kind == "insert"] == [
        "loom.namespace_incarnations",
        "loom.acl_versions",
    ]
    assert [r["kind"] for r in ch.inserted("acl_versions")] == [namespace_labels.KIND]


@pytest.mark.parametrize(("fleet", "said"), [(False, "pending"), (True, "enforced")])
async def test_writes_are_labelled_once_every_build_stores_labels(
    monkeypatch: pytest.MonkeyPatch, fleet: bool, said: str
) -> None:
    from server.auth import machines

    asked: list[int] = []

    async def fleet_at(migration: int) -> bool:
        asked.append(migration)
        return fleet

    monkeypatch.setattr(machines, "fleet_at_cached", fleet_at)
    assert await namespace_labels.capability() == said
    assert asked == [label_scope.LABEL_MIGRATION]


# --- the gate --------------------------------------------------------------------------


@pytest.mark.usefixtures("hidden")
async def test_a_namespace_with_a_default_label_reads_as_missing() -> None:
    auth = _admin()
    with pytest.raises(PermissionError) as refused:
        await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=HIDDEN)
    assert str(refused.value) == authz._missing_words(auth, Role.VIEWER, ORG, HIDDEN)
    await authz.check_authorized(auth, Role.VIEWER, org=ORG, namespace=OPEN)


@pytest.mark.usefixtures("hidden")
async def test_auth_off_reads_every_namespace() -> None:
    await authz.check_authorized(None, Role.ADMIN, org=ORG, namespace=HIDDEN)
    assert await authz.row_reach(ORG, HIDDEN) is True


@pytest.mark.usefixtures("hidden")
async def test_every_request_form_takes_the_label_step() -> None:
    set_current_auth(_admin())
    assert await authz.row_reach(ORG, HIDDEN) is False
    assert await authz.row_in_scope(ORG, HIDDEN) is False
    assert await authz.row_reach(ORG, OPEN) is True
    gate = authz.CachedGate(_admin(), ORG)
    assert not await gate.admits(HIDDEN, Role.VIEWER)
    assert await gate.admits(OPEN, Role.VIEWER)


@pytest.mark.usefixtures("hidden")
async def test_the_op_gate_takes_the_label_step(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    async def held(*args: Any) -> None:
        return None

    monkeypatch.setattr("server.auth.tenancy.acted_for_and_held", held)
    op = OPERATIONS_BY_NAME["memory.get"]

    def target(namespace: str) -> gates.Target:
        return gates.Target(
            org=ORG, namespace=namespace, named_namespace=namespace, register_namespace=namespace
        )

    auth = _admin()
    with pytest.raises(PermissionError) as refused:
        await gates.authorize(op, auth, target(HIDDEN), transport="http")
    assert str(refused.value) == authz._missing_words(auth, op.required_role, ORG, HIDDEN)
    await gates.authorize(op, auth, target(OPEN), transport="http")
    await gates.authorize(op, None, target(HIDDEN), transport="http")


async def test_the_label_step_is_the_gates_last(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []

    def step(name: str) -> Any:
        async def run(*args: Any, **kw: Any) -> None:
            order.append(name)

        return run

    monkeypatch.setattr(authz, "_check_caller", step("caller"))
    monkeypatch.setattr(authz, "_audience_step", step("audience"))
    monkeypatch.setattr(namespace_labels, "filter_reach", step("labels"))
    await authz.check_authorized(None, Role.VIEWER, org=ORG, namespace=OPEN)
    assert order == ["caller", "audience", "labels"]


async def test_a_kept_authority_takes_no_label_step(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: Any, **kw: Any) -> None:
        raise AssertionError("claims_reach took the label step")

    async def admit(*args: Any, **kw: Any) -> None:
        return None

    monkeypatch.setattr(namespace_labels, "filter_reach", refuse)
    monkeypatch.setattr(authz, "_check_claims", admit)
    claims = AuthorizationClaims(
        subject="alice", org=ORG, namespaces=(), roles=(), is_service_account=False
    )
    assert await authz.claims_reach(claims, ORG, HIDDEN) is True


# --- org-wide scopes ------------------------------------------------------------------


@pytest.mark.usefixtures("hidden")
async def test_an_org_wide_scope_holds_every_namespace_with_auth_off() -> None:
    scope = await context.resolve_org_scope(ORG)
    assert scope.accessible and HIDDEN not in scope.hidden


@pytest.mark.usefixtures("hidden")
async def test_a_whole_org_reader_does_not_see_the_namespace() -> None:
    set_current_auth(_admin())
    scope = await context.every_namespace_scope(ORG)
    assert scope.accessible and HIDDEN in scope.hidden
    assert await namespace_labels.hidden_names(ORG) == [HIDDEN]


async def test_a_reader_holding_the_label_sees_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(namespace_labels, "_load", _state(payroll={"default_label": ["hr"]}))
    set_current_auth(_admin())
    assert await namespace_labels.hidden_names(ORG) == []
