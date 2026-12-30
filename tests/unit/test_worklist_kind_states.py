"""The kind state of a worklist page: one read of its requirement, hypothesis and experiment
items' heads by their whole identity under the name each row is stored in
(`reads.kind_state_heads`), none for a page without them, and a failed read leaves the field
unset and the answer partial. The read takes the head whatever its status, as the ranking
lists a proposal or an expired row too; `reads.kind_heads`' default read takes the served
rows alone, under both authorities, at most a hundred a key, the row of an identity named
first among them."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import worklist
from server.memory.store import reads
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.kinds_rows import row

HYP = row("hypothesis")  # its id and key
REFUTED = ["kind-status:refuted", "kind-status-by:exp:ledger-run"]
USER = ReadFilters(scope="own_user", user_id="u1", session_id=None)
# The identity of the row past the bound of a key holding one row more than it.
LAST = ("a100", "-", "-")


def _pair(
    memory_type: str,
    memory_id: str = HYP["memory_id"],
    key: str = HYP["memory_key"],
    *,
    namespace: str = "n",
    agent: str = "a",
    user_id: str = "-",
) -> tuple[SimpleNamespace, SimpleNamespace]:
    """A page item and the ranked row it was made from, which names the row's identity and
    the namespace it is stored in."""
    item = SimpleNamespace(memory_type=memory_type, kind_state=None)
    listed = SimpleNamespace(
        memory_type=memory_type,
        memory_id=memory_id,
        namespace=namespace,
        agent=agent,
        user_id=user_id,
        session_id="-",
        memory_key=key,
    )
    return item, listed


def _identity(listed: SimpleNamespace) -> tuple[str, ...]:
    return ("o", listed.namespace, listed.agent, listed.user_id, "-", listed.memory_key)


async def test_a_page_without_kind_items_reads_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def kind_state_heads(*a: Any, **kw: Any) -> dict[Any, Any]:
        raise AssertionError("a page of no requirement, hypothesis or experiment reads none")

    monkeypatch.setattr(worklist, "kind_state_heads", kind_state_heads)
    pairs = [_pair("semantic"), _pair("decision")]
    await worklist.apply_kind_states("o", pairs)  # type: ignore[arg-type]
    assert [i.kind_state for i, _r in pairs] == [None, None]


async def test_a_failed_read_leaves_kind_state_unset_and_the_answer_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def kind_state_heads(*a: Any, **kw: Any) -> dict[Any, Any]:
        raise RuntimeError("the memory table is away")

    monkeypatch.setattr(worklist, "kind_state_heads", kind_state_heads)
    pairs = [_pair("hypothesis")]
    with degradations.scoped():
        await worklist.apply_kind_states("o", pairs)  # type: ignore[arg-type]
        noted = degradations.current()
    assert pairs[0][0].kind_state is None
    assert noted == ["namespace.worklist: kind_state_unread"]


async def test_an_item_whose_head_is_unread_or_another_rows_keeps_no_kind_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an item takes the state of a head the read did not return for its own
    identity under its stored name, or of a head that holds another id there now."""
    asked: list[list[tuple[str, ...]]] = []
    other = "22222222-2222-2222-2222-222222222222"
    pairs = [
        _pair("hypothesis"),
        _pair("experiment", other, "exp:ledger-run"),
        _pair("requirement", other, "req:latency", namespace="n~derived"),
    ]
    found = {
        _identity(pairs[0][1]): row("hypothesis", REFUTED),
        _identity(pairs[2][1]): row("requirement", REFUTED, memory_id=HYP["memory_id"]),
    }

    async def kind_state_heads(keys: list[tuple[str, ...]]) -> dict[Any, Any]:
        asked.append(keys)
        return found

    monkeypatch.setattr(worklist, "kind_state_heads", kind_state_heads)
    await worklist.apply_kind_states("o", pairs)  # type: ignore[arg-type]
    first = pairs[0][0].kind_state
    assert first is not None and (first.kind, first.status) == ("hypothesis", "refuted")
    assert [i.kind_state for i, _r in pairs[1:]] == [None, None]
    assert asked == [sorted(_identity(r) for _i, r in pairs)]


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
    pairs = [
        _pair("hypothesis", _id(1), agent="proposed", user_id="u1"),
        _pair("hypothesis", _id(2), agent="expired", user_id="u1"),
    ]
    await worklist.apply_kind_states("o", pairs)  # type: ignore[arg-type]
    assert [i.kind_state and i.kind_state.status for i, _r in pairs] == ["refuted", "refuted"]

    # `kind_heads` reads the served rows in the scope alone, the same as the Postgres
    # twin's: no proposal, duplicate, superseded, expired or ended row, and not u2's.
    key = [HYP["memory_key"]]
    served = await reads.kind_heads("o", "n", key, scope=USER)
    assert [h.agent for h in served] == ["demoted", "live", "unexpired"]


async def test_the_postgres_heads_keep_the_served_rows_at_most_a_hundred_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = naive_utc_now()
    past, later = now - timedelta(days=1), now + timedelta(days=1)

    def pg_row(agent: str, key: str = HYP["memory_key"], **cols: Any) -> dict[str, Any]:
        return {
            **row("hypothesis", memory_key=key, agent=agent, memory_id=f"id-{agent}"),
            "actor": "",
            "created_at": past,
            "version": 1,
            "sensitivity": "",
            "value": "v",
            "status": "active",
            "expires_at": None,
            "on_expire": "",
            "valid_to": None,
            "source_class": "",
            **cols,
        }

    heads = [
        pg_row("live"),
        pg_row("expired", expires_at=past),
        pg_row("demoted", expires_at=past, on_expire="demote"),
        pg_row("superseded", status="superseded"),
        pg_row("ended", valid_to=past),
        pg_row("proposed", status="proposed"),
        pg_row("unexpired", expires_at=later, valid_to=later),
    ]
    many = [pg_row(f"a{i:03d}", "exp:many") for i in range(reads.KIND_HEADS_PER_KEY + 1)]

    async def live_key_heads(org: str, namespace: str, keys: list[str], **kw: Any):
        return [h for h in [*heads, *many] if h["memory_key"] in keys]

    monkeypatch.setattr(reads.pg, "enabled", lambda: True)
    monkeypatch.setattr(reads.pg_memory, "live_key_heads", live_key_heads)
    key = [HYP["memory_key"]]
    served = await reads.kind_heads("o", "n", key, scope=WHOLE_NAMESPACE)
    assert [h.agent for h in served] == ["demoted", "live", "unexpired"]
    capped = await reads.kind_heads("o", "n", ["exp:many", *key], scope=WHOLE_NAMESPACE)
    by_key = [h.memory_key for h in capped]
    assert by_key.count("exp:many") == reads.KIND_HEADS_PER_KEY
    assert by_key.count(HYP["memory_key"]) == 3
    # The row of the identity named first leads its key, past the cut.
    led = await reads.kind_heads("o", "n", ["exp:many"], scope=WHOLE_NAMESPACE, first=LAST)
    assert [h.agent for h in led] == ["a100", *(f"a{i:03d}" for i in range(99))]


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
