"""A crawl's group membership rows: a turn writes the groups it reaches and tombstones
the stale ones in parts of at most its bound, whatever earlier turns stored, and writes
the source's over-cap row in the same insert, which no publication tombstones."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.group_cap import CAP_GROUP
from server.knowledge.domain.source_crawl import Expansion
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import crawl_publication

_SOURCE = KnowledgeSource(
    org="org",
    namespace="team",
    name="workspace",
    kind="gdrive",
    source_id="a8895a80-d41c-4515-8c89-57fc1f7b4994",
    config={},
    credential_mode="crawl",
    access="mirrored",
    mirror="acl-team",
)


class _Rows:
    """The table's live groups, as FINAL reads them; the stale selection skips the
    over-cap row, as its statement does."""

    def __init__(self, live: set[str]) -> None:
        self.live = set(live)
        self.writes: list[list[dict[str, Any]]] = []

    async def query_all(self, _sql: str, params: dict[str, Any], **_k: Any) -> list[dict]:
        left = sorted(self.live - set(params["found"]) - {CAP_GROUP})
        return [{"group": group} for group in left[: params["limit"]]]

    async def insert(self, _table: str, rows: list[dict[str, Any]]) -> None:
        self.writes.append(rows)
        for row in rows:
            (self.live.discard if row["deleted"] else self.live.add)(row["group"])


@pytest.mark.asyncio
async def test_stale_groups_over_the_bound_are_tombstoned_over_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def version(*_a: Any, **_k: Any) -> int:
        return 1

    monkeypatch.setattr(crawl_publication, "version_for", version)
    # An earlier turn, under a higher bound, stored five groups; the selection now
    # reaches one of them, and the bound is two.
    rows = _Rows({f"g{n}@example.com" for n in range(5)})
    expansion = Expansion("customer", (), (("g0@example.com", ("one@example.com",)),))
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="stale groups left"):
        await crawl_publication.groups(_SOURCE, expansion, now, maximum=2, cap=10, ch=rows)
    # The reached group stays live and two stale ones are tombstoned.
    (first,) = rows.writes
    assert [row["group"] for row in first if not row["deleted"]] == ["g0@example.com", CAP_GROUP]
    assert sum(row["deleted"] for row in first) == 2 and len(rows.live - {CAP_GROUP}) == 3
    await crawl_publication.groups(_SOURCE, expansion, now, maximum=2, cap=10, ch=rows)
    assert rows.live == {"g0@example.com", CAP_GROUP}


@pytest.mark.asyncio
async def test_a_publication_writes_the_readers_past_the_cap_in_its_own_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def version(*_a: Any, **_k: Any) -> int:
        return 7

    monkeypatch.setattr(crawl_publication, "version_for", version)
    rows = _Rows(set())
    expansion = Expansion(
        "customer",
        (),
        (
            ("eng@example.com", ("Ana@Example.com", "ben@example.com")),
            ("ops@example.com", ("ana@example.com",)),
        ),
    )
    now = datetime.now(UTC)
    await crawl_publication.groups(_SOURCE, expansion, now, maximum=5, cap=1, ch=rows)
    (written,) = rows.writes
    (over,) = [row for row in written if row["group"] == CAP_GROUP]
    assert over["members"] == ["ana@example.com"]
    assert (over["read_at"], over["version"], over["deleted"]) == (now, 7, False)
    assert over["namespace"] == _SOURCE.mirror
    # A later publication that reaches one group keeps the row live and rewrites it.
    later = Expansion("customer", (), (("eng@example.com", ("ana@example.com",)),))
    await crawl_publication.groups(_SOURCE, later, now, maximum=5, cap=1, ch=rows)
    (_, second) = rows.writes
    (again,) = [row for row in second if row["group"] == CAP_GROUP]
    assert (again["members"], again["deleted"]) == ([], False)
    assert CAP_GROUP in rows.live
