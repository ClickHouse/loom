"""The namespace label state (`server/auth/namespace_labels.py`): one cached read per org of
the label settings, a read by key of the incarnations a caller asks for, each failing
closed, and the gate's last step, which answers a namespace whose settings carry a default
label as a name that does not exist to a request that does not read every namespace the
label names, on every request form; auth off reads every namespace
(docs/architecture/labels.md, the step itself: tests/unit/test_filter_reach.py)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.auth import authz, context, namespace_labels, org_view, sharing
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo, AuthorizationClaims
from server.core import ch as ch_module
from server.core import grant_cache, instances, label_scope
from server.core.errors import BackendUnavailableError
from server.core.label_scope import Primitives
from server.core.naming import shadow_of
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.schema_ddl import column_names

ORG = "acme"
HIDDEN, OPEN = "payroll", "team"


def _state(**settings_of: dict[str, Any]) -> Any:
    """A `_load` that answers the given settings rows, by namespace."""
    rows = [{"namespace": ns, **row} for ns, row in settings_of.items()]

    async def load(org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of(rows)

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


def _reads(ch: RecordingCH, settings_rows: Any, incarnation_rows: Any = None) -> RecordingCH:
    """`ch` answering the settings read, and the incarnations read when given: a strict fake
    fails a read it has no route for."""
    ch.on("FROM loom.namespace_label_settings", settings_rows)
    if incarnation_rows is not None:
        ch.on("FROM loom.namespace_incarnations", incarnation_rows)
    return ch


def _quorum_inserts(ch: RecordingCH, monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether each insert `ch` takes runs inside `ch.quorum_writes()`, in order."""
    seen: list[bool] = []
    insert = ch.insert

    async def recording(table: str, rows: list[dict[str, Any]], *a: Any, **kw: Any) -> None:
        seen.append(ch_module.quorum_writes_var.get())
        await insert(table, rows, *a, **kw)

    monkeypatch.setattr(ch, "insert", recording)
    return seen


# --- the reads --------------------------------------------------------------------


@pytest.mark.label_state
async def test_the_settings_are_read_once_and_the_incarnations_by_key(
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
    facts = await namespace_labels.facts(ORG, [HIDDEN, "old", OPEN, "old"])
    assert list(facts) == [HIDDEN, "old", OPEN]
    assert facts[HIDDEN] == namespace_labels.NamespaceLabelFacts(
        default_label=("hr", "finance"),
        declassify_role="group:g1",
        label_person_writes=True,
    )
    assert facts["old"] == namespace_labels.NamespaceLabelFacts(incarnation=7)
    assert facts[OPEN] == namespace_labels.NamespaceLabelFacts()
    assert await namespace_labels.labelled_names(ORG) == {HIDDEN}
    # The settings are cached: the second answer reads nothing.
    (settings_read,) = ch.statements("FROM loom.namespace_label_settings")
    assert "FINAL" in settings_read.sql and "ORDER BY namespace" in settings_read.sql
    assert settings_read.params == {"org": ORG, "lim": namespace_labels.ROWS_MAX + 1}
    (incarnations,) = ch.statements("FROM loom.namespace_incarnations")
    assert "FINAL" in incarnations.sql
    assert incarnations.params == {"org": ORG, "names": [HIDDEN, "old", OPEN], "lim": 3}


@pytest.mark.label_state
async def test_the_gate_reads_no_incarnation(monkeypatch: pytest.MonkeyPatch) -> None:
    # However many names an org has erased, a request reads only the settings: the strict
    # fake fails an incarnations read.
    ch = _reads(RecordingCH(), []).install(monkeypatch)
    await namespace_labels.filter_reach(_admin(), ORG, OPEN, Role.VIEWER)
    assert await namespace_labels.labelled_names(ORG) == frozenset()
    assert await namespace_labels.facts(ORG, []) == {}
    assert len(ch.statements(kind="query_all")) == 1


@pytest.mark.label_state
async def test_whether_a_target_labels_peoples_writes_reads_no_incarnation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every person's write asks it: the strict fake fails an incarnations read.
    ch = _reads(RecordingCH(), [{"namespace": HIDDEN, "label_person_writes": 1}])
    ch.install(monkeypatch)
    assert await namespace_labels.label_person_writes(ORG, HIDDEN)
    assert not await namespace_labels.label_person_writes(ORG, OPEN)
    assert len(ch.statements(kind="query_all")) == 1


@pytest.mark.label_state
@pytest.mark.parametrize("failing", ["settings", "incarnations"])
async def test_a_failed_read_refuses_and_the_next_request_reads_again(
    failing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = True

    def answer(rows: list[dict[str, Any]], table: str) -> Any:
        def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            if down and table == failing:
                raise ConnectionError("the read failed")
            return rows

        return read

    _reads(
        RecordingCH(),
        answer([{"namespace": HIDDEN, "default_label": ["hr"]}], "settings"),
        answer([{"namespace": HIDDEN, "incarnation": 3}], "incarnations"),
    ).install(monkeypatch)
    with pytest.raises(namespace_labels.LabelStateUnavailable) as refused:
        await namespace_labels.facts(ORG, [HIDDEN])
    assert isinstance(refused.value, BackendUnavailableError)
    assert refused.value.status_code == 503
    assert refused.value.extra.get("retry_after_s") == 5
    assert refused.value.extra.get("reason") == "label_state_unavailable"
    if failing == "settings":
        # The gate refuses too: no request is served as if no namespace had a setting.
        with pytest.raises(namespace_labels.LabelStateUnavailable):
            await namespace_labels.filter_reach(_admin(), ORG, OPEN, Role.VIEWER)
    down = False
    assert (await namespace_labels.facts(ORG, [HIDDEN]))[HIDDEN].incarnation == 3
    assert await namespace_labels.labelled_names(ORG) == {HIDDEN}


@pytest.mark.label_state
async def test_a_failed_settings_load_stops_the_incarnations_read_before_it_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped: list[bool] = []

    async def down(org: str) -> Any:
        raise namespace_labels.LabelStateUnavailable()

    async def waits(org: str, names: Any) -> dict[str, int]:
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(True)
        return {}

    monkeypatch.setattr(namespace_labels, "_load", down)
    monkeypatch.setattr(namespace_labels, "_incarnations", waits)
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels.facts(ORG, [HIDDEN])
    # No read outlives the request it was made for.
    assert stopped == [True]


@pytest.mark.label_state
async def test_an_org_level_check_reads_no_label_state(monkeypatch: pytest.MonkeyPatch) -> None:
    # No setting is held on the org's own rows or on every namespace, so a check of either
    # answers while the state cannot be read, and a check that names a namespace refuses.
    def down(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise ConnectionError("the read failed")

    ch = _reads(RecordingCH(), down).install(monkeypatch)
    for namespace in ("-", "*"):
        await namespace_labels.filter_reach(_admin(), ORG, namespace, Role.VIEWER)
    assert ch.statements(kind="query_all") == []
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels.filter_reach(_admin(), ORG, OPEN, Role.VIEWER)


async def test_the_configured_names_are_those_with_a_setting_off_its_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        namespace_labels,
        "_load",
        _state(
            payroll={"default_label": ["hr"]},
            ops={"working_for": ["bot:triage"]},
            plain={"declassify_role": "admin"},
        ),
    )
    assert await namespace_labels.configured_names(ORG) == ["ops", "payroll"]
    assert await namespace_labels.labelled_names(ORG) == {"payroll"}


@pytest.mark.label_state
@pytest.mark.parametrize(("stored", "served"), [(2, True), (3, False)])
async def test_an_org_past_the_bound_fails_closed(
    stored: int, served: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(namespace_labels, "ROWS_MAX", 2)
    rows = [{"namespace": f"n{i}", "default_label": []} for i in range(stored)]
    _reads(RecordingCH(), lambda sql, params: rows[: params["lim"]]).install(monkeypatch)
    if served:
        assert await namespace_labels.labelled_names(ORG) == frozenset()
        return
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels.labelled_names(ORG)


# --- the writes and the watermark ----------------------------------------------------


@pytest.mark.label_state
async def test_a_settings_write_moves_the_watermark_and_the_next_read_sees_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: list[dict[str, Any]] = []
    ch = _reads(RecordingCH(), lambda sql, params: list(stored)).install(monkeypatch)
    quorum = _quorum_inserts(ch, monkeypatch)
    assert await namespace_labels.labelled_names(ORG) == frozenset()
    settings = namespace_labels.with_settings(
        namespace_labels.NamespaceLabelFacts(), default_label=["hr", "hr"]
    )
    await namespace_labels.put_settings(ORG, HIDDEN, settings, set_by="root")
    row = ch.inserted("namespace_label_settings")[0]
    # A whole row: every column but `set_at`, which the DDL fills with the write's time.
    assert set(row) == set(column_names("namespace_label_settings")) - {"set_at"}
    assert row["default_label"] == ["hr"] and row["set_by"] == "root"
    assert row["declassify_role"] == "admin" and row["version"] > 0
    assert [r["kind"] for r in ch.inserted("acl_versions")] == [namespace_labels.KIND]
    assert quorum[0] is True
    stored.append({"namespace": HIDDEN, "default_label": ["hr"]})
    assert await namespace_labels.labelled_names(ORG) == {HIDDEN}


@pytest.mark.label_state
async def test_stored_settings_read_past_the_copy_once_per_stored_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `stored_settings` answers this process's copy, keeps what it read, or
    reads the state again inside a `stored_reads` block that has read it."""
    stored: list[dict[str, Any]] = []
    ch = _reads(RecordingCH(), lambda sql, params: list(stored), []).install(monkeypatch)

    def reads() -> int:
        return len(ch.statements("FROM loom.namespace_label_settings", kind="query_all"))

    assert (await namespace_labels.facts(ORG, [HIDDEN]))[HIDDEN].default_label == ()
    stored.append({"namespace": HIDDEN, "default_label": ["hr"]})  # another process's write
    assert (await namespace_labels.stored_settings(ORG, HIDDEN)).default_label == ("hr",)
    assert reads() == 2
    assert (await namespace_labels.facts(ORG, [HIDDEN]))[HIDDEN].default_label == ()
    with grant_cache.stored_reads():
        assert (await namespace_labels.facts(ORG, [HIDDEN]))[HIDDEN].default_label == ("hr",)
        assert (await namespace_labels.stored_settings(ORG, HIDDEN)).default_label == ("hr",)
    assert reads() == 3


@pytest.mark.parametrize("field", ["incarnation", "colour"])
def test_a_change_takes_only_the_settings(field: str) -> None:
    with pytest.raises(ValueError, match=field):
        namespace_labels.with_settings(namespace_labels.NamespaceLabelFacts(), **{field: 1})


async def test_an_incarnation_is_its_rows_version(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)
    quorum = _quorum_inserts(ch, monkeypatch)
    await namespace_labels.bump_incarnation(ORG, [OPEN, HIDDEN], 1_700_000_000_000_000_000)
    rows = ch.inserted("namespace_incarnations")
    # Whole rows: every column but `erased_at`, which the DDL fills with the write's time.
    assert all(set(r) == set(column_names("namespace_incarnations")) - {"erased_at"} for r in rows)
    assert [r["namespace"] for r in rows] == [OPEN, HIDDEN]
    assert all(r["incarnation"] == r["version"] == 1_700_000_000_000_000_000 for r in rows)
    # One quorum insert of the rows; no cached value holds them, so no watermark moves.
    assert [c.table for c in ch.calls if c.kind == "insert"] == ["loom.namespace_incarnations"]
    assert quorum == [True]


@pytest.mark.parametrize(
    ("fleet", "stores", "said"),
    [
        (label_scope.LABEL_MIGRATION - 1, False, "pending"),
        (label_scope.LABEL_MIGRATION, True, "pending"),
        (label_scope.WRITE_LABELS_MIGRATION, True, "pending"),
        (label_scope.LABELLED_BLOCKS_MIGRATION, True, "enforced"),
    ],
    ids=[
        "before the run reads",
        "beside a build that stores no labelled write",
        "beside a build that stores no labelled block",
        "every build stores labels",
    ],
)
async def test_writes_are_labelled_once_every_build_stores_labels(
    monkeypatch: pytest.MonkeyPatch, fleet: int, stores: bool, said: str
) -> None:
    """This build stores a labelled write once every live build runs the run-reads
    migration. The builds before the write-labels gate run it too, yet store such a write
    unlabelled, and those before the working-memory gate a working-memory write, so the
    capability reads `enforced` only once every live build runs the working-memory gate."""

    async def fleet_at(migration: int) -> bool:
        return migration <= fleet

    monkeypatch.setattr(instances, "fleet_at_cached", fleet_at)
    assert await namespace_labels.label_writes_ready() is stores
    assert await namespace_labels.capability() == said


@pytest.mark.parametrize(
    ("scope", "settings_left", "named"),
    [
        ([HIDDEN, shadow_of(HIDDEN)], 1, [HIDDEN]),
        ([HIDDEN, shadow_of(HIDDEN)], 0, [HIDDEN]),
        (["acl-" + "0" * 24], 0, []),
    ],
    ids=["first run", "rerun after the delete landed", "a mirror alone"],
)
async def test_an_erasure_moves_the_watermark_on_every_run(
    scope: list[str], settings_left: int, named: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.erasure.app import saga_steps
    from server.erasure.store import steps_labels

    asked: list[list[str]] = []
    watermarks: list[str] = []

    async def no_state(org: str, namespace: Any, **kw: Any) -> int:
        return 0

    async def settings(org: str, namespaces: list[str], **kw: Any) -> int:
        asked.append(list(namespaces))
        return settings_left

    async def changed(org: str, subjects: Any = None, *, kind: str) -> None:
        watermarks.append(kind)

    monkeypatch.setattr(steps_labels, "delete_label_state_by_namespace", no_state)
    monkeypatch.setattr(steps_labels, "delete_label_settings_by_namespace", settings)
    monkeypatch.setattr(grant_cache, "changed", changed)
    assert await saga_steps._step_delete_label_state_by_ns(ORG, scope) == settings_left
    # The settings of the named namespace alone, never of its shadow or a mirror; a scope
    # that names one moves the watermark whatever the delete counted.
    assert asked == [named]
    assert watermarks == ([namespace_labels.KIND] if named else [])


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


async def test_claims_reach_takes_no_label_step(monkeypatch: pytest.MonkeyPatch) -> None:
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
    auth = _admin()
    set_current_auth(auth)
    scope = await context.every_namespace_scope(ORG)
    assert scope.accessible and HIDDEN in scope.hidden
    assert await namespace_labels.hidden_names(auth, ORG) == [HIDDEN]


@pytest.mark.usefixtures("hidden")
async def test_an_org_wide_read_and_view_leave_the_namespace_out_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What an org-wide read leaves out, its answer for one name and an org admin's
    org-wide view, a speaker erasure's included, read the namespace as the gate does."""

    async def no_collections(auth: Any, org: str) -> list[str]:
        return []

    monkeypatch.setattr(sharing, "readable", no_collections)
    auth = _admin()
    set_current_auth(auth)
    assert HIDDEN in await context.org_wide_read_hidden(ORG)
    gate = authz.CachedGate(auth, ORG)
    assert await context.org_wide_read_shows(gate, HIDDEN) is False
    assert await context.org_wide_read_shows(gate, OPEN) is True
    for erasing in (False, True):
        view = await org_view.org_wide_view(auth, ORG, erasing=erasing)
        assert view is not None and not org_view.admits_org_wide(HIDDEN, view)
        assert org_view.admits_org_wide(OPEN, view)


async def test_one_name_whose_label_namespace_could_not_be_checked_is_undecided(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The grant that decides whether an org admin reads `hr`, which `payroll`'s label
    names, could not be read: an org-wide read's answer for `payroll` is undecided (None),
    which an erasure answers with a retryable 403, never the 404 of a name hidden for
    sure. A label namespace the caller does not read decides it whatever else is unread."""
    rows = [{"namespace": HIDDEN, "default_label": ["hr", "audit"]}]

    async def load(org: str) -> namespace_labels._OrgState:
        return namespace_labels._state_of(rows)

    reads: dict[str, bool | None] = {"hr": None, "audit": True}

    async def claims_reach(auth: Any, org: str, namespace: str, *a: Any) -> bool | None:
        return reads[namespace]

    monkeypatch.setattr(namespace_labels, "_load", load)
    monkeypatch.setattr(authz, "claims_reach", claims_reach)
    auth = _admin()
    set_current_auth(auth)
    gate = authz.CachedGate(auth, ORG)
    assert await context.org_wide_read_shows(gate, HIDDEN) is None
    assert await namespace_labels.hidden_names(auth, ORG) == [HIDDEN]
    reads["audit"] = False
    set_current_auth(auth)  # a new request, which checks `audit` again
    assert await context.org_wide_read_shows(gate, HIDDEN) is False


@pytest.mark.parametrize("hides_answer", [True, False])
async def test_one_repository_whose_check_could_not_be_verified_is_undecided(
    monkeypatch: pytest.MonkeyPatch, hides_answer: bool
) -> None:
    """The gate could not verify an org admin's check of a repository without its own
    reach, because a read the check needed failed: an org-wide read's answer for it is
    undecided (None), whichever gate asks, and marks nothing itself, so an erasure marks
    the request once it has read every name."""
    from unittest.mock import AsyncMock

    from server.auth import fail_closed, tenancy
    from server.auth.directory import directory
    from server.core import request_work

    repo = "acme-repo"

    async def unverified(*a: Any, **k: Any) -> None:
        e = PermissionError("refused")
        e.unverified = True  # type: ignore[attr-defined]
        raise e

    monkeypatch.setattr(namespace_labels, "_load", _state())
    monkeypatch.setattr(directory(), "is_restricted", AsyncMock(return_value=False))
    monkeypatch.setattr(directory(), "is_repository", AsyncMock(return_value=True))
    monkeypatch.setattr(tenancy, "acted_for_and_held", AsyncMock())
    monkeypatch.setattr(authz.CachedGate, "_check", unverified)
    auth = AuthInfo(
        subject="root",
        org=ORG,
        namespaces=(repo,),
        roles=(Role.ORG_ADMIN,),
        is_service_account=False,
    )
    set_current_auth(auth)
    request_work.begin()
    gate = authz.CachedGate(auth, ORG, hides_answer=hides_answer)
    assert await context.org_wide_read_shows(gate, repo) is None
    assert not fail_closed.answered_unverified()


async def test_an_org_wide_read_is_refused_when_the_label_state_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What an org-wide read leaves out cannot be told without the label state: the read
    is refused 503, never answered as if no namespace had a default label."""

    async def nothing_restricted(org: str) -> list[str]:
        return []

    async def no_repositories(auth: Any, org: str) -> list[str]:
        return []

    async def down(org: str) -> None:
        raise namespace_labels.LabelStateUnavailable()

    monkeypatch.setattr(context, "restricted_namespaces_hidden_from", nothing_restricted)
    monkeypatch.setattr(context, "repositories_hidden", no_repositories)
    monkeypatch.setattr(namespace_labels, "_load", down)
    set_current_auth(_admin())
    with pytest.raises(namespace_labels.LabelStateUnavailable) as refused:
        await context.org_wide_read_hidden(ORG)
    assert refused.value.status_code == 503


async def test_a_reader_holding_the_label_sees_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(namespace_labels, "_load", _state(payroll={"default_label": ["hr"]}))
    auth = _admin()
    set_current_auth(auth)
    assert await namespace_labels.hidden_names(auth, ORG) == []


@pytest.mark.usefixtures("hidden")
async def test_the_callers_namespace_list_names_the_namespace_nowhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.auth.aliases as aliases
    import server.identity.app.namespace as registry
    from server.identity.api.models import NamespaceListMineInput
    from server.identity.app import namespace_membership

    def grant(ns: str) -> dict[str, Any]:
        return {
            "namespace": ns,
            "role": "writer",
            "status": "active",
            "pending_role": None,
            "pending_since": None,
            "joined_at": datetime(2031, 1, 1),
            "visibility": "private",
            "kind": "memory",
            "title": "",
            "description": "",
            "is_new": 0,
        }

    class _Grants:
        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            return [grant(HIDDEN), grant(OPEN)]

        async def query_one(self, sql: str, params: Any = None) -> dict[str, Any] | None:
            return None  # not a client token: nothing inherited

    async def _aliases(org: str, subject: str, *, ch: Any = None) -> list[str]:
        return [subject]

    set_current_auth(
        AuthInfo(
            subject="kim",
            org=ORG,
            namespaces=(OPEN,),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    monkeypatch.setattr(aliases, "subject_aliases", _aliases)
    monkeypatch.setattr(registry, "resolve_subject", lambda _org, s=None: s or "kim")
    monkeypatch.setattr(namespace_membership, "get_client", lambda: _Grants())
    out = await namespace_membership.handle_namespace_list_mine(
        NamespaceListMineInput(org=ORG, subject="kim")
    )
    assert [r.namespace for r in out.rows] == [OPEN]
    assert HIDDEN not in {e.namespace for e in out.completes_registration}


@pytest.mark.usefixtures("hidden")
async def test_an_all_mine_fanout_holds_the_namespace_with_auth_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import fanout
    from server.core import pg

    async def spellings(org: str, subject: str, gate: Any) -> list[str]:
        return [subject]

    async def granted(org: str, subjects: list[str]) -> set[str]:
        return {HIDDEN, OPEN}

    class _Kinds:
        async def fanout_namespaces(self, org: str, names: list[str], kinds: Any) -> list[str]:
            return list(names)

    # A single-user server: its one user's grants are the fan-out.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(context, "_grant_spellings", spellings)
    monkeypatch.setattr(context, "_granted_namespaces", granted)
    monkeypatch.setattr(fanout, "directory", lambda: _Kinds())
    assert set((await fanout.resolve_fanout(ORG)).namespaces) == {HIDDEN, OPEN}


@pytest.mark.usefixtures("hidden")
async def test_a_listing_leaves_the_namespace_out_beside_the_restricted_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    restricted = ["vault"]

    async def hidden_from(org: str) -> list[str]:
        return list(restricted)

    monkeypatch.setattr(context, "restricted_namespaces_hidden_from", hidden_from)
    set_current_auth(_admin())
    assert await context.listing_hidden_from(ORG) == [HIDDEN, "vault"]
    restricted[:] = ["*"]
    assert await context.listing_hidden_from(ORG) == ["*"]


@pytest.mark.usefixtures("hidden")
async def test_namespace_list_leaves_the_namespace_out_by_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import pg
    from server.identity.api.models import NamespaceListInput
    from server.identity.app import namespace as registry

    left_out: list[list[str]] = []

    async def listed(input: Any, readable: Any, hidden: list[str], after: Any) -> list[Any]:
        left_out.append(hidden)
        return []

    async def every_collection(org: str) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(registry, "_listed_in_clickhouse", listed)
    monkeypatch.setattr(context, "readable_collections", every_collection)
    set_current_auth(_admin())
    await registry.handle_namespace_list(NamespaceListInput(org=ORG))
    assert left_out == [[HIDDEN]]


@pytest.mark.usefixtures("hidden")
@pytest.mark.parametrize(
    ("fallback", "op_name"),
    [("agent", "memory.set"), ("owner", "namespace.get"), ("member", "memory.set")],
)
async def test_no_fallback_of_the_op_gate_admits_a_namespace_with_a_default_label(
    fallback: str, op_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.auth import agents, delegation
    from server.code.app import member_writes
    from server.identity.app import namespace as registry
    from server.operations.registry import OPERATIONS_BY_NAME

    asked: list[str] = []

    def answers(name: str) -> Any:
        async def answer(*args: Any) -> bool:
            asked.append(name)
            return name == fallback

        return answer

    async def refuse(*args: Any, **kw: Any) -> None:
        # The caller's own check refuses before the label step runs: no grant, no claim.
        raise PermissionError("no grant")

    monkeypatch.setattr(authz, "check_authorized", refuse)
    monkeypatch.setattr(agents, "owns", answers("agent"))
    monkeypatch.setattr(registry, "owner_reads", answers("owner"))
    monkeypatch.setattr(member_writes, "is_member", answers("member"))
    monkeypatch.setattr(delegation, "write_ceiling", lambda *args: Role.WRITER)
    op, auth = OPERATIONS_BY_NAME[op_name], _admin()
    # On a namespace with no setting, the refusal is the fallback's to settle.
    await member_writes.authorize_op(auth, op, org=ORG, namespace=OPEN)
    assert asked[-1] == fallback
    asked.clear()
    with pytest.raises(PermissionError) as refused:
        await member_writes.authorize_op(auth, op, org=ORG, namespace=HIDDEN)
    assert str(refused.value) == authz._missing_words(auth, op.required_role, ORG, HIDDEN)
    assert asked == []


# --- what a write's removals read ------------------------------------------------------


async def _no_incarnation_read(org: str, names: Any) -> dict[str, int]:
    raise AssertionError("an incarnation was read")


@pytest.mark.usefixtures("hidden")
async def test_a_targets_default_label_comes_from_the_cached_settings_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(namespace_labels, "_incarnations", _no_incarnation_read)
    assert await namespace_labels.default_label(ORG, HIDDEN) == {"hr"}
    assert await namespace_labels.default_label(ORG, OPEN) == frozenset()


async def test_the_grant_facts_tell_org_readable_code_from_collections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when org-readable code is not among the names granted to everyone, or is not
    told apart from a collection granted to everyone: an `org_readable` removal and an
    `everyone` one are recorded under different rules."""

    async def grant_primitives(org: str, names: Any) -> Primitives:
        return Primitives(
            everyone_direct=frozenset({"col-all"}),
            parent={"col-all": "", "col-other": ""},
            code=frozenset({"code-a"}),
            org_readable=frozenset({"code-a"}),
        )

    monkeypatch.setattr(namespace_labels, "_grant_primitives", grant_primitives)
    got = await namespace_labels.target_grants(ORG, "t", ["col-all", "code-a", "r1"])
    assert (got.granted_everyone, got.org_readable) == ({"col-all", "code-a"}, {"code-a"})


async def test_grant_facts_that_cannot_be_read_say_the_label_state_is_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def grant_primitives(org: str, names: Any) -> Primitives:
        raise TimeoutError("grants down")

    monkeypatch.setattr(namespace_labels, "_grant_primitives", grant_primitives)
    with pytest.raises(namespace_labels.LabelStateUnavailable) as e:
        await namespace_labels.target_grants(ORG, "t", ["col-all", "r1"])
    assert isinstance(e.value.__cause__, TimeoutError)


async def test_a_lapse_is_never_reported_from_a_removal_summary_past_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A summary held as none, past `label_removals_max`, refuses `lapses` and
    `lapsed_targets` instead of reporting no lapse; neither reads the label state then."""

    async def past_bound(org: str) -> None:
        return None

    async def no_primitives(org: str, names: Any) -> Primitives:
        raise AssertionError("no label state read for a summary past its bound")

    monkeypatch.setattr(namespace_labels, "_summary", past_bound)
    monkeypatch.setattr(namespace_labels, "primitives", no_primitives)
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels.lapsed_targets(ORG)
    with pytest.raises(namespace_labels.LabelStateUnavailable):
        await namespace_labels.lapses(ORG, OPEN)
