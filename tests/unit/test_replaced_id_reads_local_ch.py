"""What the reads of ids that resolve versions without FINAL answer for an id whose key
holds a newer row under another id, on clickhouse-local against the production table. The
statuses, the newest live versions and the scope check of a conflict's peers read the rows
of the ids they are given alone, so such an id answers with its own last version until a
merge replaces that version, and a merge joins a key's rows only inside one partition, a
month of `created_at`. A read by id merges the keys that hold the id first and finds the
key's head alone."""

from __future__ import annotations

import uuid

import pytest

from server.identity.domain.read_scope import ReadFilters
from server.memory.store import conflicts, reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

ORG, NS = "o", "n"
# One key's two rows: `REPLACED` at version 3, then `HEAD` at version 7, the key's head.
REPLACED, HEAD = (str(uuid.UUID(int=i)) for i in (1, 2))
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_id, memory_type, value,"
    " status, version, created_at"
)
# A read scope narrowed to the key's user, under which the scope check sends its statement.
OWN_USER = ReadFilters(scope="own_user", user_id="u", session_id=None)


def _ch(replaced_in: str, head_in: str) -> LocalCH:
    """The key's two rows, each in an insert of its own and created in the month given,
    then every partition's parts merged."""
    rows = ((REPLACED, 3, replaced_in), (HEAD, 7, head_in))
    return LocalCH(
        ddl("memory"),
        *(
            f"INSERT INTO loom.memory ({_COLUMNS}) VALUES ('{ORG}', '{NS}', 'a', 'u', '-',"
            f" 'k', '{mid}', 'fact', 'v', 'active', {version}, '{month}-10 00:00:00')"
            for mid, version, month in rows
        ),
        "OPTIMIZE TABLE loom.memory FINAL",
    )


async def _read(ch: LocalCH) -> tuple[dict[str, str], dict[str, int], set[str], list[bool]]:
    """What the statuses, the newest live versions and the scope check answer for the two
    ids, and whether a read by id finds each."""
    ids = [REPLACED, HEAD]
    statuses = await reads.statuses_by_ids(ORG, NS, ids, scope=OWN_USER, ch=ch)
    versions = await reads.versions_by_ids(ORG, NS, ids, scope=OWN_USER, ch=ch)
    in_scope = await conflicts.ids_in_scope(ch, ORG, NS, ids, OWN_USER)
    found = [
        await reads.get_by_id(mid, scope=OWN_USER, org=ORG, namespace=NS, ch=ch) is not None
        for mid in ids
    ]
    return {r["memory_id"]: r["status"] for r in statuses}, versions, in_scope, found


async def test_a_replaced_id_answers_until_a_merge_replaces_its_row() -> None:
    """The key's head carries another id than `REPLACED`. With the two rows created in two
    months no merge joins them: a read by id finds nothing for `REPLACED`, and the three
    reads of ids answer for it from its own last version. With both rows created in one
    month the merge replaces that version, and `REPLACED` is absent from all three. Fails
    for a statement that judges an id by its key's head: `REPLACED` is then absent from it
    with the rows apart too."""
    apart = await _read(_ch("2024-01", "2024-02"))
    assert apart == (
        {REPLACED: "active", HEAD: "active"},
        {REPLACED: 3, HEAD: 7},
        {REPLACED, HEAD},
        [False, True],
    )
    together = await _read(_ch("2024-01", "2024-01"))
    assert together == ({HEAD: "active"}, {HEAD: 7}, {HEAD}, [False, True])
