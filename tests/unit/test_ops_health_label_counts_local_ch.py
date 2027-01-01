"""`ops.health`'s `embedding_stubs` and `procedure_plane` counts on clickhouse-local, over a
namespace that holds rows its caller's labels hide: a row carrying a removal entry the
caller does not hold, and rows of the derived shadow under a label set. A row the caller is
not served counts for no stub and no procedure. A run row carries no label, so a run counts
where the caller is served a live procedural row of its key, whatever else the key holds,
and a key whose rows are all hidden counts its runs as a key with no procedural row does:
for no caller. With no namespace the org-wide label scope reads no derived shadow, so none
of its rows counts; with one, the rows of the label sets the caller reads there count. A
label scope that cannot be read withholds both counts, as a reach that cannot be read does,
and the request holds its store figures back where a row may be hidden."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope, naming, request_work
from server.core.label_scope import LabelScope
from server.insights.api.models_ops import OpsHealthCheck, OpsHealthInput
from server.insights.app import op_mix
from server.insights.app import ops as ops_mod
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, ddl_less_vector_codec

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "team"
SHADOW = naming.shadow_of(NS)
# A removal entry the caller does not hold, and the shadow's label set.
ENTRY = "elsewhere#1:exclude"
LABEL_SET = 7

_MEMORY = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, status, "
    "version, reach_removed, label_set_id, tombstoned_at"
)
_STUB = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, scope, "
    "embedding_model, embedding_dim, version, reach_removed, label_set_id"
)
_RUN = "org, namespace, memory_key, ok, ts"

_HELD = '{"quarantined": {"at": "x"}}'
# Each procedural row: (name, writer, key, value, removed, label set, deleted[, status]).
_PROCEDURES = (
    (NS, "a", "p_shown", "{}", False, 0, False),
    (NS, "a", "p_held", _HELD, False, 0, False),
    (NS, "a", "p_removed", _HELD, True, 0, False),
    (SHADOW, "a", "p_labelled", _HELD, False, LABEL_SET, False),
    # A shared row the caller reads, and a kept version of its key under a label set.
    (NS, "a", "p_both", "{}", False, 0, False),
    (SHADOW, "a", "p_both", "{}", False, LABEL_SET, False),
    # A row the caller reads, beside another writer's deleted row under the removal entry.
    (NS, "a", "p_deleted", "{}", False, 0, False),
    (NS, "b", "p_deleted", "{}", True, 0, True),
    # A deleted procedure every caller could read, and one a later write replaced.
    (NS, "a", "p_gone", "{}", False, 0, True),
    (NS, "a", "p_superseded", "{}", False, 0, False, "superseded"),
)
# The runs of each key, all under the namespace they were recorded in, a power of two each
# so a sum names the keys it counted. `p_none` has no procedural row, `p_gone` a deleted
# one and `p_superseded` one of a status no read serves by default.
_RUNS = {
    "p_shown": 1,
    "p_removed": 2,
    "p_labelled": 4,
    "p_both": 8,
    "p_deleted": 16,
    "p_none": 32,
    "p_gone": 64,
    "p_superseded": 128,
}
# Each stub: (name, key, removed, label set).
_STUBS = (
    (NS, "s_shown", False, 0),
    (NS, "s_removed", True, 0),
    (SHADOW, "s_labelled", False, LABEL_SET),
)

# The org-wide scope of a caller that does not hold the namespace's lapsed entry.
ORG_WIDE = LabelScope(targets=None, unheld={NS: (ENTRY,)})
# The namespace's scope of that caller, which reads the shadow's label set.
NAMESPACE = LabelScope(
    targets=(NS,),
    unheld={NS: (ENTRY,)},
    shadows={SHADOW: (LABEL_SET,)},
    loaded={SHADOW: frozenset({LABEL_SET})},
)


def _reach(removed: bool) -> str:
    return f"['{ENTRY}']" if removed else "[]"


async def _world(tmp_path: Path) -> KeptCH:
    ch = KeptCH(
        tmp_path,
        ddl("memory"),
        # A stub carries no vector, which the quantized codec refuses.
        ddl_less_vector_codec("memory_embeddings"),
        ddl("procedure_runs"),
        ddl("agent_events"),
        ddl("agent_events_private"),
    )
    rows = ", ".join(
        f"('{ORG}', '{ns}', '{agent}', '-', '-', '{key}', 'procedural', '{value}', "
        f"'{status[0] if status else 'active'}', 1, {_reach(removed)}, {label_set}, "
        f"{'now()' if deleted else 'NULL'})"
        for ns, agent, key, value, removed, label_set, deleted, *status in _PROCEDURES
    )
    await ch.execute(f"INSERT INTO loom.memory ({_MEMORY}) VALUES {rows}")
    stubs = ", ".join(
        f"('{ORG}', '{ns}', 'a', '-', '-', '{key}', 'fact', 'shared', 'm', 0, 1, "
        f"{_reach(removed)}, {label_set})"
        for ns, key, removed, label_set in _STUBS
    )
    await ch.execute(f"INSERT INTO loom.memory_embeddings ({_STUB}) VALUES {stubs}")
    runs = ", ".join(
        f"('{ORG}', '{NS}', '{key}', true, now64(3) - INTERVAL {i + 1} MINUTE)"
        for key, n in _RUNS.items()
        for i in range(n)
    )
    await ch.execute(f"INSERT INTO loom.procedure_runs ({_RUN}) VALUES {runs}")
    return ch


def _health(monkeypatch: pytest.MonkeyPatch, ch: Any, scope: Any) -> None:
    """A caller that reads the org whole, whose label loader answers `scope` (or raises
    it), with every check but the two counts stubbed."""
    import server.core.ch as _ch

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        if isinstance(scope, Exception):
            raise scope
        return scope

    async def whole(org: str) -> tuple[str, str]:
        return "read", ""

    async def check(*_a: Any, **_k: Any) -> OpsHealthCheck:
        return OpsHealthCheck(name="stub", status="ok")

    async def none(*_a: Any, **_k: Any) -> list[OpsHealthCheck]:
        return []

    async def no_mix(*_a: Any, **_k: Any) -> Any:
        return SimpleNamespace(as_data=dict)

    monkeypatch.setattr(label_scope, "_loader", load)
    monkeypatch.setattr(ops_mod, "org_whole_read", whole)
    for name in (
        "_clickhouse_parts_check",
        "_backups_check",
        "_capacity_class_check",
        "_memory_text_index_check",
        "_code_text_index_check",
    ):
        monkeypatch.setattr(ops_mod, name, check)
    monkeypatch.setattr(ops_mod, "_served_session_search_checks", none)
    monkeypatch.setattr(op_mix, "op_mix", no_mix)
    monkeypatch.setattr(op_mix, "assess", lambda *_a, **_k: ("ok", "", ""))
    monkeypatch.setattr(_ch, "get_client", lambda: ch)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)


def _counts(namespace: str | None = None) -> dict[str, dict[str, Any]]:
    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org=ORG, namespace=namespace)))
    return {c.name: c.data for c in out.checks if c.name in ("embedding_stubs", "procedure_plane")}


def test_an_org_wide_count_leaves_out_every_row_the_callers_labels_hide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the org's counts take the rows of the removal entry the caller does not
    hold and of the derived shadow: 3 stubs, 7 procedures, 3 of them quarantined, and all
    255 runs over 8 keys. The caller is served 1 stub and 4 procedures, 1 quarantined, and
    the runs of the keys it reads a live row of: `p_shown`, `p_both` beside its hidden kept
    version, and `p_deleted` beside another writer's deleted hidden row (1 + 8 + 16). The
    runs of `p_removed` and `p_labelled`, whose every row is hidden, count as those of
    `p_none`, which has no procedural row, of the deleted `p_gone` and of the superseded
    `p_superseded`: for none."""
    ch = asyncio.run(_world(tmp_path))
    _health(monkeypatch, ch, ORG_WIDE)
    counted = _counts()
    assert counted["embedding_stubs"]["pending"] == 1
    plane = counted["procedure_plane"]
    assert (plane["active_procedures"], plane["quarantined"]) == (4, 1)
    assert (plane["ledger_rows"], plane["ledger_ok"], plane["procedures_run"]) == (25, 25, 3)
    assert (plane["retention_pairs"], plane["retention"]) == (0 + 7 + 15, 1.0)


def test_a_namespace_count_takes_the_label_sets_its_caller_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace's counts read its own name alone, rows of the removal entry the
    caller does not hold included: 2 stubs, 5 procedures, 2 quarantined, 255 runs. The
    caller reads the shadow's label set, so its stub, its procedures and their runs count:
    2 stubs, 6 procedures, 2 quarantined, and the runs of every key but `p_removed`,
    `p_none`, `p_gone` and `p_superseded` (1 + 4 + 8 + 16)."""
    ch = asyncio.run(_world(tmp_path))
    _health(monkeypatch, ch, NAMESPACE)
    counted = _counts(NS)
    assert counted["embedding_stubs"]["pending"] == 2
    plane = counted["procedure_plane"]
    assert (plane["active_procedures"], plane["quarantined"]) == (6, 2)
    assert (plane["ledger_rows"], plane["procedures_run"]) == (29, 4)


def test_a_caller_served_every_row_counts_every_row_of_the_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that holds the entry and reads the shadow's set is served every live row of
    the namespace, and every one counts; the runs of `p_none`, `p_gone` and `p_superseded`
    still count for none."""
    ch = asyncio.run(_world(tmp_path))
    _health(monkeypatch, ch, LabelScope(targets=(NS,), shadows=NAMESPACE.shadows))
    counted = _counts(NS)
    assert counted["embedding_stubs"]["pending"] == 3
    plane = counted["procedure_plane"]
    assert (plane["active_procedures"], plane["quarantined"]) == (7, 3)
    assert (plane["ledger_rows"], plane["procedures_run"]) == (31, 5)


@pytest.mark.parametrize("namespace", [None, NS])
def test_a_label_scope_that_cannot_be_read_withholds_both_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, namespace: str | None
) -> None:
    """Fails when an unread label scope still lets a count be read, or fails the check as a
    broken probe: both counts are left out as a reach that cannot be read is, and the
    answer warns."""
    ch = asyncio.run(_world(tmp_path))
    _health(monkeypatch, ch, namespace_labels.LabelStateUnavailable(retryable=True))
    out = asyncio.run(ops_mod.handle_ops_health(OpsHealthInput(org=ORG, namespace=namespace)))
    shown = {c.name: (c.status, c.data) for c in out.checks}
    assert shown["embedding_stubs"] == ("warn", {"read": "unread"})
    assert shown["procedure_plane"] == ("warn", {"read": "unread"})
    assert out.overall == "warn"


@pytest.mark.parametrize(
    ("scope", "labelled_org", "withheld"),
    [
        # A scope whose condition reads a label column.
        (ORG_WIDE, False, True),
        # The plain filter, in an org that may hold a row some reader is not served.
        (LabelScope(targets=None), True, True),
        # The plain filter, in an org that holds none.
        (LabelScope(targets=None), False, False),
    ],
)
def test_the_request_holds_its_store_figures_back_where_a_row_may_be_hidden(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scope: LabelScope,
    labelled_org: bool,
    withheld: bool,
) -> None:
    """Fails when the counts are read with the store figures kept: the rows both reads take
    grow with rows the caller is not served, so `Server-Timing` would tell them apart. An
    org with no labelled row keeps its figures."""
    ch = asyncio.run(_world(tmp_path))
    _health(monkeypatch, ch, scope)

    async def labels_possible(org: str) -> bool:
        return labelled_org

    monkeypatch.setattr(label_scope, "_labels_possible", labels_possible)

    async def run() -> bool:
        with request_work.http_owner({}):
            request_work.begin()
            out = await ops_mod.handle_ops_health(OpsHealthInput(org=ORG))
            assert "read" not in next(c for c in out.checks if c.name == "procedure_plane").data
            return request_work.store_parts_withheld()

    assert asyncio.run(run()) is withheld
