"""The reads of a link filter use their tables' keys, on clickhouse-local over the
production tables, each row written in a part of its own: the candidate read is a range of
`loom.documents`' key past the page's position, each `end_rows` arm a range of
`loom.item_link_ends`' key at its one end key, and the owned-alias read the
`(org, namespace, owner_uri)` prefix of `loom.address_alias_owners`. A read that names
no key column reads every part."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope
from server.core.label_scope import LabelScope
from server.knowledge.app.item_links_read import EVERY_EXTRACTOR, LinkScope, authority_terms
from server.knowledge.domain.addresses import key
from server.knowledge.store import item_links as store
from server.knowledge.store.item_links import CandidateFilter
from tests.unit import item_link_rows
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run
from tests.unit.item_link_rows import ORG, alias, insert_sql, link

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

# Room for one insert of a few thousand rows.
_STATEMENT_BYTES = 64 * 1024 * 1024


class Captured(KeptCH):
    """A KeptCH that keeps each read it runs, to explain it after."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.reads: list[tuple[str, dict[str, Any]]] = []

    @classmethod
    def of_links(cls, path: Path) -> Captured:
        """One over the tables and views of the links (`item_link_rows.kept`)."""
        ch = cls(path)
        ch.tables = item_link_rows.kept(path).tables
        return ch

    def insert_part(self, table: str, rows: list[dict[str, Any]]) -> None:
        """`rows` in one insert, so one part, however long its statement."""
        self.create(f"SET max_query_size = {_STATEMENT_BYTES}", insert_sql(table, rows))

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> Any:
        self.reads.append((sql, dict(params or {})))
        return await super().query_all(sql, params, **kw)


Kept = tuple[int, int]


def _primary_keys(ch: Captured) -> list[tuple[list[str], str, Kept, Kept]]:
    """The primary key analysis of each table the one read `ch` ran reads: its key
    columns, its condition, and the parts and the granules it keeps of all."""
    [(sql, params)] = ch.reads
    plan = "\n".join(
        line["explain"] for line in run([], f"EXPLAIN indexes = 1 {sql}", params, path=ch.path)
    )
    out = []
    # Under FINAL, a used skip index adds a `PrimaryKeyExpand` step, which lists no keys.
    for analysis in re.split(r"PrimaryKey$", plan, flags=re.MULTILINE)[1:]:
        lines = [line.strip(" │├└─") for line in analysis.splitlines()]
        at = lines.index("Keys:")
        condition = next(i for i in range(at, len(lines)) if lines[i].startswith("Condition:"))
        rest = "\n".join(lines[condition:])
        parts = re.search(r"Parts: (\d+)/(\d+)", rest)
        granules = re.search(r"Granules: (\d+)/(\d+)", rest)
        assert parts is not None and granules is not None, plan
        out.append(
            (
                lines[at + 1 : condition],
                lines[condition].removeprefix("Condition: "),
                (int(parts.group(1)), int(parts.group(2))),
                (int(granules.group(1)), int(granules.group(2))),
            )
        )
    return out


@pytest.fixture(autouse=True)
def _scope(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scope(org: str, targets: Iterable[str] | None) -> LabelScope:
        return LabelScope(targets=tuple(sorted(targets or ())))

    monkeypatch.setattr(label_scope, "scope", scope)


def _document(uri: str) -> str:
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, ingested_at) "
        f"VALUES ('{ORG}', 'pub', '{uri}', 'text', 1, toDateTime('2026-05-01 00:00:00'))"
    )


async def test_the_candidate_read_is_a_range_of_the_documents_key_past_the_page(
    tmp_path: Path,
) -> None:
    # Keep the five parts separate across the setup, read and EXPLAIN processes.
    ch = Captured(
        tmp_path,
        ddl("documents"),
        "ALTER TABLE loom.documents MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1",
        *(_document(f"docs/{i}.md") for i in range(5)),
    )
    rows = await store.witness_candidates(
        ORG, CandidateFilter(("pub",)), after=("pub", "docs/2.md"), n=1_000, ch=ch
    )
    assert [r["source_uri"] for r in rows] == ["docs/3.md", "docs/4.md"]
    [(columns, condition, parts, _)] = _primary_keys(ch)
    assert columns == ["org", "namespace", "source_uri"]
    assert "(source_uri in ('docs/2.md', +Inf))" in condition
    assert parts == (2, 5)  # the parts past the position alone


async def test_each_end_rows_arm_reads_its_one_end_key(tmp_path: Path) -> None:
    ch = Captured.of_links(tmp_path)
    # One part of 6,000 rows: two ends a link, six granules of 1,024.
    links = [link(f"kb://docs/{i}.md", f"kb://docs/t{i}.md") for i in range(3_000)]
    ch.insert_part("loom.item_links", links)
    ch.reads.clear()
    scope = LinkScope(ORG, ("pub",), 0, None, (), None, EVERY_EXTRACTOR)  # type: ignore[arg-type]
    seeds = [key(ORG, "kb://docs/0.md"), key(ORG, "kb://docs/1.md")]
    per_end = 11
    rows = await store.end_rows(
        ORG,
        seeds,
        ["pub"],
        pairs=[],
        direction="both",
        terms=authority_terms(scope, "all"),
        after={},
        per_end=per_end,
        ch=ch,
    )
    assert {r.end_key for r in rows} == set(seeds)
    arms = _primary_keys(ch)
    assert len(arms) == 2
    for (columns, condition, _, (read, total)), seed in zip(arms, seeds, strict=True):
        assert columns[:2] == ["org", "end_key"]
        assert f"(end_key in [{seed}, {seed}])" in condition
        assert read <= math.ceil(per_end / 1_024) + 1 < total


async def test_the_owned_alias_read_uses_the_owner_prefix(tmp_path: Path) -> None:
    ch = Captured.of_links(tmp_path)
    owners = [f"kb://docs/{i:04d}.md" for i in range(3_000)]
    aliases = [alias(owner, owner.replace("docs", "old"), owner) for owner in owners]
    ch.insert_part("loom.address_aliases", aliases)
    ch.reads.clear()
    owner = owners[1_500]
    found = await store.owned_alias_addresses(ORG, {("pub", owner): [owner]}, ch=ch)
    assert found == {("pub", owner): ["kb://old/1500.md"]}
    [(columns, condition, _, (read, total))] = _primary_keys(ch)
    assert columns[:3] == ["org", "namespace", "owner_uri"]
    assert "owner_uri" in condition and read == 1 < total
