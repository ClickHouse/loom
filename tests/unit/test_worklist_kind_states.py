"""The kind state of a worklist page: one read of its requirement, hypothesis and experiment
items' rows (`reads.kind_heads`, bound to the request's scope), none for a page without
them, and a failed read leaves the field unset and the answer partial. The read takes every
row that holds its value, as the ranking lists a proposal or an expired row too; the
default read takes the served rows alone, under both authorities, at most a hundred a key,
the row of an identity named first among them."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import worklist
from server.memory.domain.temporal_sql import SERVED_STATUSES, VALUE_STATUSES
from server.memory.store import reads
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.kinds_rows import head, row

HYP = row("hypothesis")  # its id and key
REFUTED = ["kind-status:refuted", "kind-status-by:exp:ledger-run"]
USER = ReadFilters(scope="own_user", user_id="u1", session_id=None)
# The identity of the row past the bound of a key holding one row more than it.
LAST = ("a100", "-", "-")


def _item(memory_type: str, memory_id: str = HYP["memory_id"], key: str = HYP["memory_key"]):
    return SimpleNamespace(
        memory_type=memory_type, memory_key=key, memory_id=memory_id, kind_state=None
    )


async def test_a_page_without_kind_items_reads_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def kind_heads(*a: Any, **kw: Any) -> list[Any]:
        raise AssertionError("a page of no requirement, hypothesis or experiment reads none")

    monkeypatch.setattr(worklist, "kind_heads", kind_heads)
    items = [_item("semantic"), _item("decision")]
    await worklist.apply_kind_states("o", "n", items, WHOLE_NAMESPACE)
    assert [i.kind_state for i in items] == [None, None]


async def test_a_failed_read_leaves_kind_state_unset_and_the_answer_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def kind_heads(*a: Any, **kw: Any) -> list[Any]:
        raise RuntimeError("the memory table is away")

    monkeypatch.setattr(worklist, "kind_heads", kind_heads)
    items = [_item("hypothesis")]
    with degradations.scoped():
        await worklist.apply_kind_states("o", "n", items, WHOLE_NAMESPACE)
        noted = degradations.current()
    assert items[0].kind_state is None
    assert noted == ["namespace.worklist: kind_state_unread"]


async def test_an_item_the_scoped_read_did_not_return_keeps_no_kind_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def kind_heads(org: str, namespace: str, keys: list[str], **kw: Any) -> list[Any]:
        asked.append({"keys": keys, **kw})
        return [head("hypothesis", REFUTED)]

    monkeypatch.setattr(worklist, "kind_heads", kind_heads)
    other = "22222222-2222-2222-2222-222222222222"
    items = [_item("hypothesis"), _item("experiment", other, "exp:ledger-run")]
    await worklist.apply_kind_states("o", "n", items, USER)
    first = items[0].kind_state
    assert first is not None and (first.kind, first.status) == ("hypothesis", "refuted")
    assert items[1].kind_state is None
    assert asked == [{"keys": ["exp:ledger-run", HYP["memory_key"]], "scope": USER, "held": True}]


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _hypothesis(
    agent: str,
    n: int,
    user_id: str = "u1",
    status: str = "active",
    on_expire: str = "",
    **ends: str,
) -> str:
    """An insert of a hypothesis row at HYP's key that its writer marked refuted, its
    `expires_at` and `valid_to` given as SQL."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, status, version, tags, memory_id, expires_at, on_expire, "
        f"valid_to) VALUES ('o', 'n', '{agent}', '{user_id}', '-', '{HYP['memory_key']}', "
        f"'hypothesis', 'v', '{status}', 1, {REFUTED!r}, '{_id(n)}', "
        f"{ends.get('expires_at', 'NULL')}, '{on_expire}', {ends.get('valid_to', 'NULL')})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_proposed_or_expired_hypothesis_item_carries_its_kind_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = LocalCH(
        ddl("memory"),
        _hypothesis("proposed", 1, status="proposed"),
        _hypothesis("expired", 2, expires_at="now() - 86400"),
        _hypothesis("ended", 3, valid_to="now() - 86400"),
        _hypothesis("live", 4),
        _hypothesis("duplicate", 5, status="duplicate"),
        _hypothesis("superseded", 6, status="superseded"),
        _hypothesis("other-user", 7, user_id="u2"),
        _hypothesis("demoted", 8, expires_at="now() - 86400", on_expire="demote"),
        _hypothesis("unexpired", 9, expires_at="now() + 86400", valid_to="now() + 86400"),
    )
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    items = [_item("hypothesis", _id(1)), _item("hypothesis", _id(2))]
    await worklist.apply_kind_states("o", "n", items, USER)
    assert [i.kind_state and i.kind_state.status for i in items] == ["refuted", "refuted"]

    # Every row in the scope that holds its value; a superseded row and u2's never.
    key = [HYP["memory_key"]]
    held = await reads.kind_heads("o", "n", key, scope=USER, held=True)
    assert [h.agent for h in held] == [
        "demoted",
        "duplicate",
        "ended",
        "expired",
        "live",
        "proposed",
        "unexpired",
    ]
    # The served rows alone, as the Postgres statement keeps them too.
    served = await reads.kind_heads("o", "n", key, scope=USER)
    assert [h.agent for h in served] == ["demoted", "live", "unexpired"]


async def test_the_postgres_heads_are_read_with_the_statement_s_filter_and_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under Postgres the authority's read keeps what the ClickHouse statement keeps
    (`pg_memory.readable_key_heads`, which `tests/integration/test_past_time_heads_pg.py`
    runs on a Postgres): the served rows alone by default, every row that holds its value
    with `held`, at most a hundred a key, the identity named first leading its key. The
    store serves what it answers, in its order."""
    now = naive_utc_now()

    def pg_row(agent: str) -> dict[str, Any]:
        return {
            **row("hypothesis", agent=agent, memory_id=f"id-{agent}"),
            "actor": "",
            "created_at": now - timedelta(days=1),
            "version": 1,
            "sensitivity": "",
            "value": "v",
            "source_class": "",
        }

    asked: list[tuple[list[str], dict[str, Any]]] = []

    async def readable_key_heads(org: str, keys: list[str], **kw: Any) -> list[Any]:
        asked.append((keys, {k: kw[k] for k in ("statuses", "current", "first", "per")}))
        return [pg_row("b"), pg_row("a")]

    monkeypatch.setattr(reads.pg, "enabled", lambda: True)
    monkeypatch.setattr(reads.pg_memory, "readable_key_heads", readable_key_heads)
    key = [HYP["memory_key"]]
    served = await reads.kind_heads("o", "n", key, scope=WHOLE_NAMESPACE)
    assert [h.agent for h in served] == ["b", "a"]
    await reads.kind_heads("o", "n", key, scope=WHOLE_NAMESPACE, held=True)
    await reads.kind_heads("o", "n", ["exp:many"], scope=WHOLE_NAMESPACE, first=LAST)
    per = reads.KIND_HEADS_PER_KEY
    assert asked == [
        (key, {"statuses": SERVED_STATUSES, "current": True, "first": None, "per": per}),
        (key, {"statuses": VALUE_STATUSES, "current": False, "first": None, "per": per}),
        (["exp:many"], {"statuses": SERVED_STATUSES, "current": True, "first": LAST, "per": per}),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_row_of_the_identity_named_first_is_read_past_a_keys_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, status, version, memory_id) "
        "SELECT 'o', 'n', concat('a', leftPad(toString(number), 3, '0')), '-', '-', "
        "'exp:many', 'experiment', 'v', 'active', 1, generateUUIDv4() "
        f"FROM numbers({reads.KIND_HEADS_PER_KEY + 1})",
    )
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    capped = await reads.kind_heads("o", "n", ["exp:many"], scope=WHOLE_NAMESPACE)
    assert [h.agent for h in capped] == [f"a{i:03d}" for i in range(100)]
    led = await reads.kind_heads("o", "n", ["exp:many"], scope=WHOLE_NAMESPACE, first=LAST)
    assert [h.agent for h in led] == ["a100", *(f"a{i:03d}" for i in range(99))]
