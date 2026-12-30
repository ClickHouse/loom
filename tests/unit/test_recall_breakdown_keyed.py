"""The inspector's served breakdown reads by the table's key.

`loom.memory_served_daily` is sorted (org, namespace, memory_id, agent, day); the
per-agent breakdown `memory.get` computes for the drawer would scan every row the
table holds if it filtered on memory_id alone. The statement names the org and the
namespaces the key's rows are held under, the names alone of the request's label
condition (the target and its readable shadow), and the (namespace, id) of each of the
key's live rows, so the key prunes it; the lookup of those is itself bounded to the org
and that condition.
"""

from __future__ import annotations

from server.memory.store import served


def test_the_breakdown_statement_filters_by_the_sort_key() -> None:
    sql = served._BY_AGENT_SQL
    outer = sql[: sql.index("(namespace, memory_id) IN (")]
    assert "FROM loom.memory_served_daily" in outer
    # The ledger holds no label column: it takes the condition's names alone.
    assert outer.index("org = {org:String}") < outer.index("AND /*key*/")
    inner = sql[sql.index("(namespace, memory_id) IN (") :]
    assert "SELECT namespace, memory_id FROM loom.memory FINAL" in inner
    # The memory rows take the request's whole label condition after FINAL.
    assert "org = {org:String} AND /*label*/" in inner
