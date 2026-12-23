"""Profile rows of `loom.knowledge_source_rules` on clickhouse-local against the production
table: every exclusion reader skips them in SQL (the active rows, the rule ids, the rules
version and the ruled sources), the read that blanks a removed source's rows takes them,
the profile read names each row's source id, the read of declared key kinds takes each
asked source's live profile row that declares one, and the rule number and the next
version still pass every row."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain.source_rules import Rule
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import source_rules as store
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = [
    pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed"),
    pytest.mark.source_controls,  # the real statements, not the unit stubs
]

ORG, NS = "acme", "legal"
AT = datetime(2026, 12, 13, 13, 0)  # naive UTC, as the client sends it
# A profile row's version past ClickHouse's clock, so the next version must pass it.
AHEAD = 4 * 10**18
DECKS = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="decks",
    kind="gdrive",
    source_id="11111111-2222-4333-8444-000000000001",
)
NOTES = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="notes",
    kind="notion",
    source_id="11111111-2222-4333-8444-000000000002",
)


def _row(src: KnowledgeSource, rule_id: str, kind: str, version: int) -> dict[str, object]:
    if kind == "title_contains":
        rule = Rule(rule_id, kind, {"text": "Salary"}, ("t:salary",), "", "", AT)
    else:  # a profile row: a JSON value and no match keys
        rule = Rule(rule_id, kind, {"pattern": "ACME-[0-9]+"}, (), "", "", AT)
    return store.rule_row(src, rule, actor="human:ana@acme.com", version=version)


async def _kept(tmp_path: Path) -> KeptCH:
    ch = KeptCH(tmp_path, ddl("knowledge_source_rules"))
    await store.insert(
        [
            _row(DECKS, "r_1", "title_contains", 10),
            _row(DECKS, "p_reference_a", "reference", 20),
            _row(DECKS, "p_profile", "profile", AHEAD),
            _row(NOTES, "p_facet_b", "facet", AHEAD + 1),
        ],
        ch=ch,
    )
    return ch


async def test_every_exclusion_reader_skips_profile_rows(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    rows = await store.read_active(ORG, NS, ["decks", "notes"], ch=ch)
    assert [r["rule_id"] for r in rows] == ["r_1"]
    assert await store.rules_version(ORG, NS, "decks", ch=ch) == 10
    assert await store.rules_version(ORG, NS, "notes", ch=ch) == 0
    keys = [(NS, "decks"), (NS, "notes")]
    assert await store.active_rule_ids(ORG, keys, ch=ch) == {(NS, "decks", DECKS.source_id, "r_1")}
    assert await store.ruled_sources(ch=ch) == {(ORG, NS, "decks", DECKS.source_id)}


async def test_the_blanking_read_takes_profile_rows(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    rows = await store.read_active(ORG, NS, ["decks", "notes"], with_profile=True, ch=ch)
    assert [(r["source_name"], r["rule_id"], r["kind"]) for r in rows] == [
        ("decks", "p_profile", "profile"),
        ("decks", "p_reference_a", "reference"),
        ("decks", "r_1", "title_contains"),
        ("notes", "p_facet_b", "facet"),
    ]


async def test_the_profile_read_names_the_source_id_of_each_row(tmp_path: Path) -> None:
    """A profile reader keeps the rows of the source's own id: the read answers each
    row's, an earlier source of the name's among them."""
    ch = await _kept(tmp_path)
    earlier = KnowledgeSource(ORG, NS, "decks", "gdrive", "11111111-2222-4333-8444-000000000003")
    await store.insert([_row(earlier, "p_trust_own", "trust", AHEAD + 2)], ch=ch)
    rows = await store.profile_rows(ORG, NS, ["decks"], ["profile", "trust"], ch=ch)
    assert [(r["rule_id"], r["source_id"]) for r in rows] == [
        ("p_profile", DECKS.source_id),
        ("p_trust_own", earlier.source_id),
    ]


async def test_the_rule_number_and_the_next_version_pass_every_row(tmp_path: Path) -> None:
    ch = await _kept(tmp_path)
    assert await store.next_rule_no(ORG, NS, "decks", ch=ch) == 2
    assert await store.next_rule_no(ORG, NS, "notes", ch=ch) == 1
    assert await store.rules_next_version(ORG, NS, "decks", ch=ch) == AHEAD + 1
    assert await store.rules_next_version(ORG, NS, ch=ch) == AHEAD + 2


async def test_the_declared_key_kinds_of_the_orgs_sources_with_their_ids(
    tmp_path: Path,
) -> None:
    """A search's source filter reads them. Fails when a profile row that declares no key
    kind, a removed one, one of another org or an exclusion rule is read, a source of
    another namespace of the org is left out, or a row comes back without the id that
    wrote it."""
    # Typed loosely: the local server's client takes fewer statement options.
    ch: Any = KeptCH(tmp_path, ddl("knowledge_source_rules"))
    other_ns = KnowledgeSource(
        ORG, "ops", "decks", "gdrive", "11111111-2222-4333-8444-000000000004"
    )
    other_org = KnowledgeSource("globex", NS, "decks", "gdrive", DECKS.source_id)
    sheets = KnowledgeSource(ORG, NS, "sheets", "gdrive", "11111111-2222-4333-8444-000000000005")

    def profile(src: KnowledgeSource, kinds: list[str]) -> dict[str, object]:
        value = {"profile_version": 1, "key_kinds": kinds}
        return store.profile_row(
            src,
            "profile",
            "p_profile",
            value,
            created_by="human:ana@acme.com",
            created_at=AT,
            version=AHEAD,
        )

    removed = store.removed_row(
        sheets,
        "p_profile",
        "profile",
        created_by="human:ana@acme.com",
        created_at=AT,
        actor="human:ana@acme.com",
        version=AHEAD + 1,
    )
    await store.insert(
        [
            _row(DECKS, "r_1", "title_contains", 10),
            profile(DECKS, ["error_code", "ticket"]),
            profile(NOTES, []),
            profile(sheets, ["error_code"]),
            removed,
            profile(other_ns, ["release"]),
            profile(other_org, ["error_code"]),
        ],
        ch=ch,
    )
    assert sorted(await store.declared_key_kinds(ORG, ch=ch)) == [
        (NS, "decks", DECKS.source_id, ["error_code", "ticket"]),
        ("ops", "decks", other_ns.source_id, ["release"]),
    ]
