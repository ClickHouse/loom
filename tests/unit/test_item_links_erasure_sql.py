"""The erasure of the tables derived from one item, on clickhouse-local over the
production tables and views: a namespace's rows go and another's stay; a user's go by
whole key, the rows naming their person entity and the `person:` assertions they made
too, whoever owns them; a run that stopped between two deletes finds what it left; a
held owner keeps its rows; the census predicates count what the steps leave; and the
check worker's cursors go with their namespace and their org."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.erasure.domain.held_scope import DocFilter
from server.erasure.store import census
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_item_links as steps
from server.erasure.store.mutations import doc_filter_scope
from server.erasure.store.predicates import NS_EQ, person_ends
from server.knowledge.domain import link_checks
from server.knowledge.domain.addresses import (
    ENTITY_KEY_CHARS_MAX,
    decision_address,
    key,
    person_address,
)
from server.knowledge.domain.item_links import (
    LINEAGE_ASSERTER,
    Authority,
    Basis,
    ItemRef,
    LinkAssertion,
    person_asserter,
)
from server.knowledge.store.item_links import link_row
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import ddl
from tests.unit.item_link_rows import (
    AT,
    ORG,
    TABLES,
    alias,
    audit,
    check,
    count,
    derivation,
    facet,
    insert,
    kept,
    link,
    writer,
)

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

BO = person_address("bo")
SPELLINGS = ["bo"]


@pytest.fixture(autouse=True)
def direct_deletes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each delete runs at once on the local database, with no system.mutations poll."""

    async def lightweight(
        table: str, *, where: str, params: dict[str, Any], ch: Any, **_: Any
    ) -> None:
        await ch.execute(
            f"DELETE FROM {table} WHERE {where} SETTINGS lightweight_deletes_sync = 2", params
        )

    async def mutation(
        table: str, *, mutation: str, where: str, params: dict[str, Any], ch: Any, **kw: Any
    ) -> None:
        await ch.execute(
            f"ALTER TABLE {table} {mutation} WHERE {where} SETTINGS mutations_sync = 2",
            {**params, **(kw.get("stamp") or {})},
        )

    monkeypatch.setattr(erasure_mutations, "run_lightweight_delete", lightweight)
    monkeypatch.setattr(erasure_mutations, "run_mutation", mutation)


async def _seed(ch: Any) -> None:
    """bo's rows, rows naming bo's person entity or asserted by bo, and ana's rows that
    stay; `team` holds one of bo's links."""
    await insert(
        ch,
        "loom.item_links",
        [
            # bo's link, rewritten by ana: the key goes whole
            link("kb://a.md", "kb://b.md", user="bo", version=1),
            link("kb://a.md", "kb://b.md", user="ana", version=2),
            # an end at bo's person entity, and bo's person assertion on another's item
            link("kb://a.md", BO, asserter="field:owner"),
            link("kb://c.md", "kb://d.md", asserter="person:human:bo", user="sync"),
            # ana's link to the address bo wrote: the owner's own text states it
            link("kb://c.md", "kb://a.md"),
            link("kb://x.md", "kb://b.md", ns="team", user="bo"),
        ],
    )
    # an end row a stopped run left: its link row is gone
    await insert(
        ch,
        "loom.item_link_ends",
        [
            {
                **{
                    c: v
                    for c, v in link("kb://e.md", "kb://b.md", user="bo").items()
                    if c not in ("from_address", "to_address", "from_key", "to_key")
                },
                "end_key": key(ORG, "kb://e.md"),
                "direction": "out",
                "other_key": key(ORG, "kb://b.md"),
                "end_address": "kb://e.md",
                "other_address": "kb://b.md",
            }
        ],
    )
    await insert(
        ch,
        "loom.address_aliases",
        [
            alias("kb://a.md", "kb://old-a.md", "kb://a.md", user="bo", version=1),
            alias("kb://a.md", "kb://old-a.md", "kb://a.md", user="ana", version=2),
            alias("kb://c.md", "entity:account/b-17", BO),
            alias("kb://c.md", "kb://old-c.md", "kb://c.md"),
        ],
    )
    await insert(
        ch,
        "loom.document_facets",
        [
            facet("kb://a.md", "owner", BO, value_type="person"),
            facet("kb://a.md", "priority", "high", user="bo"),
            facet("kb://c.md", "priority", "low"),
            # a keyword that spells bo's address is no person value
            facet("kb://c.md", "label", BO),
        ],
    )
    await insert(
        ch,
        "loom.item_derivations",
        [derivation("kb://a.md", user="bo"), derivation("kb://c.md")],
    )
    await insert(
        ch,
        "loom.link_target_checks",
        [
            # the check of bo's link, written again for ana's version: the key goes whole
            check("kb://a.md", "kb://b.md", user="bo"),
            check("kb://a.md", "kb://b.md", user="ana", link_version=2),
            # a check a stopped run left: its link and end rows are gone
            check("kb://e.md", "kb://b.md", user="bo"),
            check("kb://c.md", "kb://a.md"),
            check("kb://x.md", "kb://b.md", ns="team", user="bo"),
        ],
    )
    await insert(
        ch,
        "loom.link_audit_labels",
        [
            audit("s1", "kb://a.md", user="bo"),
            audit("s2", "kb://c.md", to=BO),
            audit("s3", "kb://c.md"),
            # a sample of a pub item, held by a team source
            audit("s4", "kb://c.md", ns="team"),
        ],
    )


async def _owners(ch: Any, table: str) -> list[tuple[Any, ...]]:
    owner = (
        "source_uri"
        if table in ("document_facets", "document_facet_items", "item_derivations")
        else "owner_uri"
    )
    rows = await ch.query_all(
        f"SELECT namespace, {owner} AS o, user_id FROM loom.{table} ORDER BY ALL"
    )
    return [(r["namespace"], r["o"], r["user_id"]) for r in rows]


async def _erase_user(ch: Any) -> int:
    n = await steps.delete_links_by_user(ORG, SPELLINGS, ch=ch)
    n += await steps.delete_facets_by_user(ORG, SPELLINGS, ch=ch)
    return n + await steps.delete_audits_by_user(ORG, SPELLINGS, ch=ch)


async def test_a_user_erasure_deletes_by_whole_key(tmp_path: Path) -> None:
    ch = kept(tmp_path)
    await _seed(ch)
    assert await _erase_user(ch) > 0
    assert await _owners(ch, "item_links") == [("pub", "kb://c.md", "ana")]
    assert await _owners(ch, "item_link_ends") == [("pub", "kb://c.md", "ana")] * 2
    assert await _owners(ch, "address_aliases") == [("pub", "kb://c.md", "ana")]
    assert await _owners(ch, "address_alias_owners") == [("pub", "kb://c.md", "ana")]
    left = await ch.query_all("SELECT field, value FROM loom.document_facets ORDER BY ALL")
    assert left == [{"field": "label", "value": BO}, {"field": "priority", "value": "low"}]
    assert await count(ch, "loom.document_facet_items") == 2
    assert await _owners(ch, "item_derivations") == [("pub", "kb://c.md", "ana")]
    samples = await ch.query_all("SELECT sample_id FROM loom.link_audit_labels ORDER BY ALL")
    assert [r["sample_id"] for r in samples] == ["s3", "s4"]
    assert await _owners(ch, "link_target_checks") == [("pub", "kb://c.md", "ana")]
    # a second run finds nothing
    assert await _erase_user(ch) == 0


async def test_the_census_counts_the_user_rows_until_the_steps_ran(tmp_path: Path) -> None:
    """The census predicates bind the same parameters as the steps and see every row
    the steps delete, and none after."""
    ch = kept(tmp_path)
    await _seed(ch)
    subs = [s for s in census._CENSUS if s.table.removeprefix("loom.") in TABLES]
    assert {s.table.removeprefix("loom.") for s in subs} == set(TABLES)
    params = {"org": ORG, "spellings": SPELLINGS, **person_ends(ORG, SPELLINGS)}

    async def residue() -> dict[str, int]:
        out = {}
        for s in subs:
            [row] = await ch.query_all(
                f"SELECT count() AS n FROM {s.table} WHERE org = {{org:String}} AND {s.user_pred}",
                params,
            )
            out[s.table] = int(row["n"])
        return out

    before = await residue()
    assert all(before.values()), before
    await _erase_user(ch)
    assert set((await residue()).values()) == {0}


async def test_a_namespace_erasure_leaves_other_namespaces(tmp_path: Path) -> None:
    ch = kept(tmp_path, ddl("code_index_state"))  # the check worker's cursors go too
    await _seed(ch)
    for step in (
        steps.delete_links_by_namespace,
        steps.delete_facets_by_namespace,
        steps.delete_audits_by_namespace,
    ):
        assert await step(ORG, "pub", ch=ch) > 0
    assert await _owners(ch, "item_links") == [("team", "kb://x.md", "bo")]
    assert await _owners(ch, "item_link_ends") == [("team", "kb://x.md", "bo")] * 2
    assert await _owners(ch, "link_target_checks") == [("team", "kb://x.md", "bo")]
    for table in TABLES[2:-1]:
        assert await count(ch, f"loom.{table}") == 0, table
    # the census's namespace predicates agree
    for s in census._CENSUS:
        if s.table.removeprefix("loom.") in TABLES:
            [row] = await ch.query_all(
                f"SELECT count() AS n FROM {s.table} WHERE org = {{org:String}} "
                f"AND {s.ns_pred or NS_EQ}",
                {"org": ORG, "ns": "pub"},
            )
            assert int(row["n"]) == 0, s.table


async def test_a_decisions_lineage_rows_leave_no_residue(tmp_path: Path) -> None:
    """A decision owns its lineage rows in its collection or in the collection's mirror:
    the namespace step of each and bo's user step leave none, by the census too."""
    mirror = "acl-0123456789abcdef01234567"
    rows = [
        link(
            decision_address(ns, "db-choice"),
            "kb://a.md",
            ns=ns,
            user="bo",
            asserter=LINEAGE_ASSERTER,
            relation="decided_in",
        )
        for ns in ("pub", mirror)
    ]
    subs = [s for s in census._CENSUS if s.table in ("loom.item_links", "loom.item_link_ends")]
    user = {"spellings": SPELLINGS, **person_ends(ORG, SPELLINGS)}

    async def residue(ch: Any, step: str) -> list[int]:
        out = []
        for s in subs:
            for ns in ("pub", mirror) if step == "namespace" else ("",):
                pred = s.user_pred if step == "user" else s.ns_pred or NS_EQ
                [row] = await ch.query_all(
                    f"SELECT count() AS n FROM {s.table} WHERE org = {{org:String}} AND {pred}",
                    {"org": ORG, "ns": ns, **user},
                )
                out.append(int(row["n"]))
        return out

    for step in ("namespace", "user"):
        (tmp_path / step).mkdir()
        ch = kept(tmp_path / step, ddl("code_index_state"))  # the namespace step's cursor delete
        await insert(ch, "loom.item_links", rows)
        assert all(await residue(ch, step))
        if step == "user":
            await _erase_user(ch)
        else:
            for ns in ("pub", mirror):
                await steps.delete_links_by_namespace(ORG, ns, ch=ch)
        assert set(await residue(ch, step)) == {0}
        assert await count(ch, "loom.item_links") + await count(ch, "loom.item_link_ends") == 0


async def test_a_run_stopped_between_two_deletes_finds_the_rest(tmp_path: Path) -> None:
    """The source table's rows are gone and the view target's stay (or the other way
    round), and a link's check outlived its link: the next run reads its keys from every
    table."""
    ch = kept(tmp_path)
    await _seed(ch)
    await ch.execute(
        "DELETE FROM loom.item_links WHERE user_id = 'bo' SETTINGS lightweight_deletes_sync = 2"
    )
    await ch.execute(
        "DELETE FROM loom.address_alias_owners WHERE user_id = 'bo' SETTINGS lightweight_deletes_sync = 2"
    )
    await ch.execute(
        "DELETE FROM loom.document_facets WHERE user_id = 'bo' SETTINGS lightweight_deletes_sync = 2"
    )
    await _erase_user(ch)
    assert await ch.query_all("SELECT 1 FROM loom.item_link_ends WHERE user_id = 'bo'") == []
    assert (
        await ch.query_all("SELECT 1 FROM loom.address_aliases WHERE owner_uri = 'kb://a.md'") == []
    )
    assert await ch.query_all("SELECT 1 FROM loom.document_facet_items WHERE user_id = 'bo'") == []
    assert await ch.query_all("SELECT 1 FROM loom.link_target_checks WHERE user_id = 'bo'") == []


async def test_each_key_chunk_deletes_its_links_before_their_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The check pass's erasure fence reads a link gone before it keeps a check row, so
    in every key chunk the check rows go after the link rows: a check row written while
    the step runs is deleted by the chunk or withdrawn by the fence."""
    ch = kept(tmp_path)
    await _seed(ch)
    tables: list[str] = []
    counted = steps.delete_counted

    async def recorded(client: Any, table: str, where: str, params: dict[str, Any]) -> int:
        tables.append(table)
        return await counted(client, table, where, params)

    monkeypatch.setattr(steps, "delete_counted", recorded)
    monkeypatch.setattr(steps, "chunks", lambda keys: ([k] for k in keys))
    await steps.delete_links_by_user(ORG, SPELLINGS, ch=ch)
    chunked = ["loom.item_link_ends", "loom.item_links", "loom.link_target_checks"]
    links = [t for t in tables if t in chunked]  # the aliases go after, by their own keys
    assert len(links) > len(chunked)
    assert links == chunked * (len(links) // len(chunked))


async def test_a_held_owner_keeps_its_rows(tmp_path: Path) -> None:
    """Under a hold on kb://a.md, its links, aliases, facet values and record stay; the
    `person:` assertion bo made on kb://c.md still goes, and so do bo's audit samples,
    which no hold keeps."""
    ch = kept(tmp_path)
    await _seed(ch)
    [row] = await ch.query_all("SELECT cityHash64('pub', 'kb://a.md') AS h")
    held = DocFilter("exclude", doc_keys=((int(row["h"]),),), namespaces=("pub",))
    with doc_filter_scope(held):
        await _erase_user(ch)
    assert await _owners(ch, "item_links") == [
        ("pub", "kb://a.md", "ana"),
        ("pub", "kb://a.md", "ana"),
        ("pub", "kb://a.md", "bo"),
        ("pub", "kb://c.md", "ana"),
    ]
    assert await _owners(ch, "address_alias_owners") == [
        ("pub", "kb://a.md", "ana"),
        ("pub", "kb://a.md", "bo"),
        ("pub", "kb://c.md", "ana"),
    ]
    assert await count(ch, "loom.document_facet_items") == 4
    assert await _owners(ch, "link_target_checks") == [
        ("pub", "kb://a.md", "ana"),
        ("pub", "kb://a.md", "bo"),
        ("pub", "kb://c.md", "ana"),
    ]
    assert await _owners(ch, "item_derivations") == [
        ("pub", "kb://a.md", "bo"),
        ("pub", "kb://c.md", "ana"),
    ]
    samples = await ch.query_all("SELECT sample_id FROM loom.link_audit_labels ORDER BY ALL")
    assert [r["sample_id"] for r in samples] == ["s3", "s4"]
    # under a release's include filter, only the held owner's rows go
    release = DocFilter("include", doc_keys=((int(row["h"]),),), docs=(("pub", "kb://a.md"),))
    with doc_filter_scope(release):
        await _erase_user(ch)
    assert await _owners(ch, "item_links") == [("pub", "kb://c.md", "ana")]
    assert await _owners(ch, "link_target_checks") == [("pub", "kb://c.md", "ana")]
    assert await _owners(ch, "item_derivations") == [("pub", "kb://c.md", "ana")]
    assert await count(ch, "loom.document_facet_items") == 2
    assert await count(ch, "loom.link_audit_labels") == 2


async def test_the_check_workers_state_goes_with_its_namespace_and_its_org(
    tmp_path: Path,
) -> None:
    """The cursor and fence of an erased namespace go, every version of each; another
    namespace's stay until its org is deleted, and an org whose name starts with the
    erased org's keeps its own."""
    ch = kept(tmp_path, ddl("code_index_state"))
    scopes = [(ORG, "pub"), (ORG, "team"), (f"{ORG}/x", "pub")]
    await insert(
        ch,
        "loom.code_index_state",
        [
            {
                "org": "",
                "namespace": link_checks.CURSOR_NS,
                "state_key": state_key(org, ns),
                "state_value": "{}",
                "version": version,
            }
            for org, ns in scopes
            for state_key in (link_checks.cursor_key, link_checks.fence_key)
            for version in (1, 2)
        ],
    )

    async def left() -> set[str]:
        rows = await ch.query_all("SELECT DISTINCT state_key FROM loom.code_index_state")
        return {str(r["state_key"]) for r in rows}

    def state(*of: tuple[str, str]) -> set[str]:
        return {
            k for o, n in of for k in (link_checks.cursor_key(o, n), link_checks.fence_key(o, n))
        }

    await steps.delete_links_by_namespace(ORG, "pub", ch=ch)
    assert await left() == state(*scopes[1:])
    await steps.delete_check_cursors_by_org(ORG, ch=ch)
    assert await left() == state(scopes[2])


async def test_a_confirmers_erasure_takes_their_confirmation_and_keeps_the_finding(
    tmp_path: Path,
) -> None:
    """A finding's links carry its record's user (cy) and name who asserted them: erasing
    bo, who confirmed it, deletes bo's confirmation and keeps the agent's lead and ana's
    confirmation; the census counts bo's row before the steps and none after."""
    owner, item = "record:pub/finding/k1", "issue://example/app/2"

    def finding_row(asserter: str, basis: Basis, authority: Authority) -> dict[str, Any]:
        a = LinkAssertion("suspected_cause", item, owner, basis, authority, asserter)
        return link_row(ItemRef(ORG, "pub", owner, 0), a, writer("cy"), asserted_at=AT, version=1)

    ch = kept(tmp_path)
    await insert(
        ch,
        "loom.item_links",
        [
            finding_row("agent:process:bot", Basis.INFERRED, Authority.LEAD),
            finding_row(person_asserter("human:bo"), Basis.DECIDED, Authority.STRONG),
            finding_row(person_asserter("human:ana"), Basis.DECIDED, Authority.STRONG),
        ],
    )
    params = {"org": ORG, "spellings": SPELLINGS, **person_ends(ORG, SPELLINGS)}
    (links,) = [s for s in census._CENSUS if s.table == "loom.item_links"]

    async def residue() -> int:
        [row] = await ch.query_all(
            "SELECT count() AS n FROM loom.item_links "
            f"WHERE org = {{org:String}} AND {links.user_pred}",
            params,
        )
        return int(row["n"])

    assert await residue() == 1
    await _erase_user(ch)
    assert await residue() == 0
    rows = await ch.query_all("SELECT asserter, user_id FROM loom.item_links ORDER BY ALL")
    assert [(r["asserter"], r["user_id"]) for r in rows] == [
        ("agent:process:bot", "cy"),
        (person_asserter("human:ana"), "cy"),
    ]


def test_person_ends_binds_each_spelling() -> None:
    grows = "ß" * (ENTITY_KEY_CHARS_MAX - 1)
    ends = person_ends(ORG, ["Bo", "bo", "bo@example.com", " ", "x/", grows])
    # a contact has no person address, a blank spelling binds nothing, and neither does
    # one over the bound once folded
    assert ends["person_addresses"] == ["entity:person/bo", "entity:person/x/"]
    assert ends["person_keys"] == sorted({key(ORG, a) for a in ends["person_addresses"]})
    # an asserter ending in `/` would read as a prefix: it binds nothing
    assert ends["person_asserters"] == [
        f"person:{kind}{s}"
        for kind in ("human:", "human:user:", "process:")
        for s in ("bo", "bo@example.com")
    ]
