"""`ops.health`'s `embedding_stubs` and `procedure_plane` counts on clickhouse-local, over a
namespace that holds rows its caller's labels hide: a row carrying a removal entry the
caller does not hold, and rows of the derived shadow under a label set. A row the caller is
not served counts for no stub and no procedure, and a run of a procedure counts only where
the caller is served every procedural row of its key. With no namespace the org-wide label
scope reads no derived shadow, so none of its rows counts; with one, the rows of the label
sets the caller reads there count. A label scope that cannot be read withholds both counts,
as a reach that cannot be read does."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import namespace_labels
from server.core import label_scope, naming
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
    "version, reach_removed, label_set_id"
)
_STUB = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, scope, "
    "embedding_model, embedding_dim, version, reach_removed, label_set_id"
)
_RUN = "org, namespace, memory_key, ok, ts"

# Each procedural row: (name, key, value, removed, label set).
_PROCEDURES = (
    (NS, "p_shown", "{}", False, 0),
    (NS, "p_held", '{"quarantined": {"at": "x"}}', False, 0),
    (NS, "p_removed", '{"quarantined": {"at": "x"}}', True, 0),
    (SHADOW, "p_labelled", '{"quarantined": {"at": "x"}}', False, LABEL_SET),
    # A shared row the caller reads, and a kept version of its key under a label set.
    (NS, "p_both", "{}", False, 0),
    (SHADOW, "p_both", "{}", False, LABEL_SET),
)
# The runs of each key, all under the namespace they were recorded in.
_RUNS = {"p_shown": 2, "p_removed": 3, "p_labelled": 4, "p_both": 5}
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
        f"('{ORG}', '{ns}', 'a', '-', '-', '{key}', 'procedural', '{value}', 'active', 1, "
        f"{_reach(removed)}, {label_set})"
        for ns, key, value, removed, label_set in _PROCEDURES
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
    hold and of the derived shadow: 3 stubs, 6 procedures, 3 of them quarantined, and 14
    runs over 4 procedures. The caller is served 1 stub and 3 procedures, 1 quarantined; of
    the runs only those of `p_shown`, since `p_removed` and `p_labelled` are hidden and
    `p_both` holds a hidden kept version beside the row the caller reads."""
    ch = asyncio.run(_world(tmp_path))
    _health(monkeypatch, ch, ORG_WIDE)
    counted = _counts()
    assert counted["embedding_stubs"]["pending"] == 1
    plane = counted["procedure_plane"]
    assert (plane["active_procedures"], plane["quarantined"]) == (3, 1)
    assert (plane["ledger_rows"], plane["ledger_ok"], plane["procedures_run"]) == (2, 2, 1)
    assert (plane["retention_pairs"], plane["retention"]) == (1, 1.0)


def test_a_namespace_count_takes_the_label_sets_its_caller_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace's counts read its own name alone, rows of the removal entry the
    caller does not hold included: 2 stubs, 4 procedures, 2 quarantined, 14 runs. The caller
    reads the shadow's label set, so its stub and its procedures count: 2 stubs, 5
    procedures, 2 quarantined, and the runs of every key but `p_removed`."""
    ch = asyncio.run(_world(tmp_path))
    _health(monkeypatch, ch, NAMESPACE)
    counted = _counts(NS)
    assert counted["embedding_stubs"]["pending"] == 2
    plane = counted["procedure_plane"]
    assert (plane["active_procedures"], plane["quarantined"]) == (5, 2)
    assert (plane["ledger_rows"], plane["procedures_run"]) == (11, 3)


def test_a_caller_served_every_row_counts_every_row_of_the_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that holds the entry and reads the shadow's set is served every row of the
    namespace, and every one counts."""
    ch = asyncio.run(_world(tmp_path))
    _health(monkeypatch, ch, LabelScope(targets=(NS,), shadows=NAMESPACE.shadows))
    counted = _counts(NS)
    assert counted["embedding_stubs"]["pending"] == 3
    plane = counted["procedure_plane"]
    assert (plane["active_procedures"], plane["quarantined"]) == (6, 3)
    assert (plane["ledger_rows"], plane["procedures_run"]) == (14, 4)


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
