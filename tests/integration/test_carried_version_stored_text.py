"""A version written without a new value stores the text its writer stored.

A verification, a lock, an unlock, a touch and a delete each write the next version of a
row from the head they read. Each case here fails when that version's
`value` column holds anything but the bytes of the version before it: the value a read
serves is ClickHouse's rendering of the text (compact, keys in order, a whole float as an
integer, no null member, no empty object), and a version built from that rendering would
replace what the writer stored.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity, past_rate_limit

AGENT = "writer"
KEY = "threshold"
# An object whose stored text differs from every rendering of it: `json.dumps` writes a
# space after each separator and keeps the order sent, and the JSON type renders the
# whole float as `1` and drops the null member and the empty object.
WRITTEN: dict[str, Any] = {
    "whole": 1.0,
    "day": "2024-1-1",
    "plain": "kept",
    "b": [1, 2],
    "a": {"none": None, "empty": {}},
}

# Each op that writes a version without a new value, in the order the case sends them:
# its body, the field of its answer that says it wrote, and the columns its version
# changes beside `version`.
CARRYING: tuple[tuple[str, dict[str, Any], str, frozenset[str]], ...] = (
    (
        "memory.verify",
        {},
        "changed",
        frozenset({"verified_by", "verified_at", "verified_sha256"}),
    ),
    (
        "memory.lock",
        {"mode": "no_delete", "reason": "kept"},
        "locked",
        frozenset({"lock_mode", "lock_reason", "locked_by", "locked_at"}),
    ),
    (
        "memory.unlock",
        {},
        "unlocked",
        frozenset({"lock_mode", "lock_reason", "locked_by", "locked_at"}),
    ),
    ("memory.touch", {"ttl_seconds": 3600}, "touched", frozenset({"expires_at"})),
    # A delete drops the expiry the touch set. It is the last: it refuses the value, so
    # `memory.restore` writes no version over it.
    ("memory.delete", {}, "tombstoned", frozenset({"tombstoned_at", "expires_at"})),
)
# Columns a version may change beside the ones its op names: the time of the write,
# and under `memory.verify` the row's hash column, which takes the hash it attests.
_MAY_CHANGE = {"memory.verify": frozenset({"updated_at", "content_sha256"})}


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    me = minted_identity(mint_test_token, "carried-text")
    # memory.unlock takes an admin.
    token = mint_test_token(org=me["org"], namespaces=["*"], roles=["admin", "writer"])
    return {**me, "token": token}


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=120,
    ) as c:
        authority = str((await c.get("/v1/health")).json().get("storage_authority"))
        if authority == "postgres":
            pytest.skip(
                "under the Postgres authority a head is read from Postgres, not through "
                "the ClickHouse projection these cases read"
            )
        yield c


async def _ok(
    client: httpx.AsyncClient, me: dict[str, str], op: str, **body: Any
) -> dict[str, Any]:
    sent = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT, **body}
    r = await past_rate_limit(lambda: client.post(f"/v1/{op}", json=sent))
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


def _newest_row(ch: Any, me: dict[str, str], key: str) -> dict[str, Any]:
    """Every column of the newest stored row of `key`, by name."""
    result = ch.query(
        "SELECT * FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String} "
        "AND memory_key = {key:String} ORDER BY version DESC LIMIT 1",
        parameters={"org": me["org"], "ns": me["namespace"], "key": key},
    )
    return dict(zip(result.column_names, result.result_rows[0], strict=True))


def _spelled(value: Any) -> str:
    """`value` as text that tells `1.0` from `1` and keeps every member."""
    return json.dumps(value, sort_keys=True)


async def _history_values(client: httpx.AsyncClient, me: dict[str, str], key: str) -> list[str]:
    """The value of each version `memory.history` lists for `key`, as `_spelled`."""
    history = await _ok(client, me, "memory.history", memory_key=key)
    return [_spelled(version["value"]) for version in history["rows"]]


async def test_each_carrying_op_keeps_the_stored_text(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any
) -> None:
    """Fails when a version written without a new value stores the served rendering as
    its text, changes a column its op does not name, or makes `memory.get` or
    `memory.history` serve another value or hash than before it; and when a verification
    made before the later versions no longer reads as current after them."""
    await _ok(client, me, "memory.set", memory_key=KEY, value=WRITTEN)
    row = await asyncio.to_thread(_newest_row, ch_client, me, KEY)
    text = row["value"]
    assert text == json.dumps(WRITTEN)

    got = await _ok(client, me, "memory.get", memory_key=KEY)
    served = (_spelled(got["value"]), got["content_sha256"])
    assert served[0] != _spelled(json.loads(text)), "the served value is the stored text"
    (first,) = await _history_values(client, me, KEY)
    verification = ""

    for count, (op, body, wrote, columns) in enumerate(CARRYING, start=2):
        answer = await _ok(client, me, op, memory_key=KEY, **body)
        assert answer[wrote], f"{op}: {answer}"
        before, row = row, await asyncio.to_thread(_newest_row, ch_client, me, KEY)
        assert row["version"] > before["version"], f"{op} wrote no version"
        assert row["value"] == text, f"{op} stored another text"
        changed = {name for name in row if row[name] != before[name]} - {"version"}
        may_change = _MAY_CHANGE.get(op, frozenset({"updated_at"}))
        assert columns <= changed <= columns | may_change, f"{op} changed {sorted(changed)}"

        assert await _history_values(client, me, KEY) == [first] * count, op
        if op == "memory.delete":
            continue
        got = await _ok(client, me, "memory.get", memory_key=KEY)
        assert (_spelled(got["value"]), got["content_sha256"]) == served, op
        if op == "memory.verify":
            verification = got["verification"]
            assert verification in ("human", "process"), got
        assert got["verification"] == verification, f"the verification is not current after {op}"


async def test_a_string_value_is_carried_as_stored(
    client: httpx.AsyncClient, me: dict[str, str], ch_client: Any
) -> None:
    """Fails when a version written without a new value over a string value stores
    another text than the quoted string the write stored."""
    value = 'two  spaces, a "quote" and {"a": 1.0}'
    await _ok(client, me, "memory.set", memory_key=KEY, value=value)
    await _ok(client, me, "memory.lock", memory_key=KEY, mode="no_delete", reason="kept")
    row = await asyncio.to_thread(_newest_row, ch_client, me, KEY)
    assert (row["value"], row["lock_mode"]) == (json.dumps(value), "no_delete")
    assert (await _ok(client, me, "memory.get", memory_key=KEY))["value"] == value
