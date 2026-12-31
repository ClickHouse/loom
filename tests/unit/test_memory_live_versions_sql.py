"""The newest live version of memory rows by id, run as real SQL on clickhouse-local:
a row whose newest version is tombstoned, a `high` row past its retention and a row
outside the read scope are absent, as a read by id serves none of them; a restored row
reads at the version that restored it; an id the namespace and its derived shadow both
hold reads at the version of the row a read by id picks."""

from __future__ import annotations

import uuid

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.core.naming import shadow_of
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.store import reads
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

LIVE, GONE, BACK, LAPSED, KEPT, THEIRS, ELSEWHERE, ABSENT = (
    str(uuid.UUID(int=n)) for n in range(1, 9)
)
HOUR = "toIntervalHour(1)"

# (id, namespace, user, session, version, tombstoned_at, sensitivity, expires_at)
VERSIONS: list[tuple[str, str, str, str, int, str, str, str]] = [
    (LIVE, "ns", "alice", "s1", 5, "NULL", "", "NULL"),
    (LIVE, "ns", "alice", "s1", 7, "NULL", "", "NULL"),
    # The newest version is the tombstone.
    (GONE, "ns", "alice", "s1", 3, "NULL", "", "NULL"),
    (GONE, "ns", "alice", "s1", 9, "now()", "", "NULL"),
    # Deleted, then restored by a newer version.
    (BACK, "ns", "alice", "s2", 3, "NULL", "", "NULL"),
    (BACK, "ns", "alice", "s2", 5, "now()", "", "NULL"),
    (BACK, "ns", "alice", "s2", 8, "NULL", "", "NULL"),
    # `high` rows: one past its retention, one inside it.
    (LAPSED, "ns", "alice", "s1", 4, "NULL", "high", f"now() - {HOUR}"),
    (KEPT, "ns", "alice", "s1", 6, "NULL", "high", f"now() + {HOUR}"),
    (THEIRS, "ns", "bob", "s1", 2, "NULL", "", "NULL"),
    (ELSEWHERE, "other", "alice", "s1", 2, "NULL", "", "NULL"),
]
IDS = [LIVE, GONE, BACK, LAPSED, KEPT, THEIRS, ELSEWHERE, ABSENT]


def _ch() -> LocalCH:
    """Every version in one part, not folded on insert: the statement reads no FINAL."""
    values = ", ".join(
        f"('o', '{ns}', 'cli', '{user}', '{session}', 'k-{mid}', 'fact', 'v', {version},"
        f" {tombstoned}, {expires}, '{mid}', '{sensitivity}')"
        for mid, ns, user, session, version, tombstoned, sensitivity, expires in VERSIONS
    )
    return LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
        " memory_type, value, version, tombstoned_at, expires_at, memory_id, sensitivity)"
        f" SETTINGS optimize_on_insert = 0 VALUES {values}",
    )


@pytest.mark.asyncio
async def test_the_whole_namespace_reads_each_live_row_at_its_newest_version() -> None:
    found = await reads.versions_by_ids("o", "ns", IDS, scope=WHOLE_NAMESPACE, ch=_ch())
    assert found == {LIVE: 7, BACK: 8, KEPT: 6, THEIRS: 2}


@pytest.mark.asyncio
async def test_a_narrowed_scope_reads_only_its_own_rows() -> None:
    own_user = ReadFilters(scope="own_user", user_id="alice", session_id=None)
    found = await reads.versions_by_ids("o", "ns", IDS, scope=own_user, ch=_ch())
    assert found == {LIVE: 7, BACK: 8, KEPT: 6}
    own_session = ReadFilters(scope="own_session", user_id="alice", session_id="s1")
    found = await reads.versions_by_ids("o", "ns", IDS, scope=own_session, ch=_ch())
    assert found == {LIVE: 7, KEPT: 6}
    # Another user's scope reaches none of alice's rows, and another org none at all.
    theirs = ReadFilters(scope="own_user", user_id="bob", session_id=None)
    assert await reads.versions_by_ids("o", "ns", IDS, scope=theirs, ch=_ch()) == {THEIRS: 2}
    assert await reads.versions_by_ids("p", "ns", IDS, scope=WHOLE_NAMESPACE, ch=_ch()) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("shadow_first", [True, False])
async def test_an_id_under_the_namespace_and_its_shadow_reads_the_row_a_read_by_id_picks(
    monkeypatch: pytest.MonkeyPatch, shadow_first: bool
) -> None:
    """Fails when an id the namespace and its derived shadow both hold answers with
    whichever name's row is returned last. A read by id picks the id's newest undeleted
    row, at one version the namespace's own, so the namespace's `high` row past its
    retention leaves its id absent whatever the shadow holds at that version."""
    shadow = shadow_of("ns")

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, shadows={shadow: (7,)})

    monkeypatch.setattr(label_scope, "_loader", load)
    tied, ahead, behind, lapsed = (str(uuid.UUID(int=n)) for n in range(9, 13))
    # (id, its version in the namespace, its version in the shadow)
    held = [(tied, 3, 3), (ahead, 4, 5), (behind, 6, 2), (lapsed, 3, 3)]

    def rows(namespace: str) -> str:
        own = namespace == "ns"
        values = ", ".join(
            f"('o', '{namespace}', 'cli', 'alice', 's1', 'k-{mid}', 'fact', 'v',"
            f" {mine if own else theirs}, '{mid}', {0 if own else 7},"
            + (f" 'high', now() - {HOUR})" if own and mid == lapsed else " '', NULL)")
            for mid, mine, theirs in held
        )
        return (
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key,"
            " memory_type, value, version, memory_id, label_set_id, sensitivity, expires_at)"
            f" VALUES {values}"
        )

    # A name's rows in an insert of their own: the two rows of an id sit in two parts.
    names = [shadow, "ns"] if shadow_first else ["ns", shadow]
    ch = LocalCH(ddl("memory"), *(rows(name) for name in names))
    ids = [tied, ahead, behind, lapsed]
    found = await reads.versions_by_ids("o", "ns", ids, scope=WHOLE_NAMESPACE, ch=ch)
    assert found == {tied: 3, ahead: 5, behind: 6}
