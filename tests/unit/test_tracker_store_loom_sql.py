"""A tracker binding on Loom's store, read on clickhouse-local over the production tables:
the readers' statements, projected from the documents, facets and strong links of the
namespaces the binding reads, answer as the record contract does, under the caller's
reach and label scope and less what a read of the namespaces withholds, and a read by item
or by value reads only its items' granules.

The store holds one code host's items in three read namespaces: `team`, which the caller
reads, `vault`, which it reads and the directory classifies restricted, and `other`,
which it does not read, beside `team`'s derived shadow, with the items' links to release
boards, which a spec reads release items from in place of release facets. A second store
holds 100,000 items of the namespace's repository and 20,000 of another one, for the
reads' plans."""

from __future__ import annotations

import contextlib
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
from server.knowledge.app import copy_freshness
from server.knowledge.domain.item_links import AliasReason, Authority, Basis, ItemRef
from server.knowledge.domain.item_links import LinkAssertion as Assertion
from server.knowledge.store.item_links import alias_row, link_row
from server.settings import settings
from server.tracker.domain import store_loom
from server.tracker.domain.errors import TrackerUnavailable
from server.tracker.domain.item_ids import item_id
from server.tracker.store.source import TrackerSource
from tests.unit import _tracker_loom as tl
from tests.unit import clickhouse_local, item_link_rows
from tests.unit._tracker_statements import CALLS
from tests.unit.item_link_rows import AT, insert_sql, writer

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

TEAM, VAULT, OTHER = "team", "vault", "other"
# an assigned source of `team` nobody verified within the bound
UNVERIFIED = "5a1d1b0e-7d5c-4bb0-9f3c-0a1b2c3d4e5f"
SHADOW = naming.shadow_of(TEAM)
REPO = tl.REPO
SPEC = store_loom.filled(
    store_loom.StoreSpec.model_validate(
        {
            "read_namespaces": [TEAM, VAULT, OTHER],
            "columns": {
                **store_loom.GITHUB_COLUMNS,
                "primary_component": "component",
                "labels": "label",
            },
            "relations": {
                "fixes": "fixes",
                "duplicate_of": "duplicate_of",
                "references": "references",
            },
            "tables": {
                "release_items": {
                    "family": "issue",
                    "explode": "release",
                    "columns": {
                        "release_version": "explode",
                        "issue_number": "item:number",
                        "issue_repo": "item:container",
                        "status": "facet:release_status",
                        "issue_state": "facet:state|lower",
                    },
                }
            },
        }
    )
)


# Release membership as a code host's boards hold it: board 7 is release 1.2 and board 8
# release 1.3, and each item's `member_of` link to a board carries its status and fix
# version.
BOARD_7, BOARD_8, BOARD_9 = (f"github://acme/projects/{n}" for n in (7, 8, 9))
BOARDS = store_loom.filled(
    SPEC.model_copy(
        update={
            "tables": {
                "release_items": store_loom.DerivedTable.model_validate(
                    {
                        "family": "issue",
                        "explode_links": "member_of",
                        "targets": {BOARD_7: "1.2", BOARD_8: "1.3"},
                        "columns": {
                            "release_version": "target",
                            "issue_number": "item:number",
                            "issue_repo": "item:container",
                            "status": "link:status",
                            "issue_state": "facet:state|upper",
                            "fix_version": "link:field.F_fix",
                        },
                    }
                )
            }
        }
    )
)


def issue(n: int, repo: str = REPO) -> str:
    return f"github://{repo}/issues/{n}"


def pull(n: int) -> str:
    return f"github://{REPO}/pull/{n}"


def _doc(
    ns: str,
    uri: str,
    title: str,
    content: str = "",
    *,
    host_id: str = "",
    created: str = "",
    author: str = "",
    hidden: str = "",
    superseded: bool = False,
    label_set: int = 0,
    tags: tuple[str, ...] = (),
) -> dict[str, Any]:
    meta = {
        k: v
        for k, v in {
            "source_document_id": host_id,
            "source_created_at": created,
            "source_author": author,
            "source_link": "https://example.com/" + uri.removeprefix("github://"),
        }.items()
        if v
    }
    return {
        "org": tl.ORG,
        "namespace": ns,
        "source_uri": uri,
        "title": title,
        "content": content,
        "metadata": json.dumps(meta),
        "version": 1,
        "superseded_at": str(AT) if superseded else None,
        "ingested_at": "2026-12-01 00:00:00",
        "hidden_json": hidden,
        "label_set_id": label_set,
        "tags": list(tags),
    }


DOCS = [
    _doc(
        TEAM,
        issue(5),
        "#5 Crash on start",
        "body five",
        host_id="I_5",
        created="2026-01-02T03:04:05Z",
        author="ann",
    ),
    _doc(TEAM, issue(6), "Slow read", "body six"),  # no host id: keyed by its address
    _doc(TEAM, issue(7), "#7 Moved here", "body seven", host_id="I_7"),
    _doc(TEAM, issue(8), "#8 Hidden text", "secret body", host_id="I_8", hidden='[{"s":0}]'),
    _doc(TEAM, issue(12), "#12 Gone", host_id="I_12", superseded=True),
    _doc(TEAM, pull(9), "#9 Fix crash", "fixes #5", host_id="PR_9", author="bo"),
    _doc(TEAM, pull(10), "#10 Open change", host_id="PR_10"),
    _doc(TEAM, issue(40, "acme/tools"), "#40 Another repository", host_id="I_40"),
    _doc(TEAM, f"github://{REPO}/wiki/Home", "Home"),
    # written by two native sources, which a withhold may leave out
    _doc(TEAM, issue(60), "#60 Synced", host_id="I_60", tags=("source:gh",)),
    _doc(TEAM, issue(61), "#61 Synced elsewhere", host_id="I_61", tags=("source:wiki",)),
    _doc(VAULT, issue(30), "#30 Private one", host_id="I_30"),
    _doc(OTHER, issue(20), "#20 Unreadable", host_id="I_20"),
    _doc(SHADOW, issue(50), "#50 Derived readable", host_id="I_50", label_set=3),
    _doc(SHADOW, issue(51), "#51 Derived unread", host_id="I_51", label_set=4),
]


def _facets() -> list[dict[str, Any]]:
    f = item_link_rows.facet
    return [
        f(pull(9), "state", "merged", ns=TEAM),
        f(pull(9), "base_ref", "main", ns=TEAM),
        {
            **f(pull(9), "merged_at", "2026-02-01T00:00:00Z", ns=TEAM, value_type="datetime"),
            "value_time": "2026-02-01 00:00:00",
        },
        f(pull(10), "state", "open", ns=TEAM),
        f(issue(5), "component", "Formats", ns=TEAM),
        f(issue(5), "component", "Old", ns=TEAM, removed=True, version=2),
        f(issue(5), "label", "crash", ns=TEAM),
        f(issue(5), "label", "bug", ns=TEAM),
        f(issue(5), "release", "1.2", ns=TEAM),
        f(issue(5), "release", "1.3", ns=TEAM),
        f(issue(5), "release_status", "blocker", ns=TEAM),
        f(issue(5), "state", "OPEN", ns=TEAM),
        f(issue(6), "component", "Parsers", ns=TEAM),
        f(issue(6), "release", "1.3", ns=TEAM),
        f(issue(20), "release", "1.3", ns=OTHER),
    ]


def _link(
    ns: str,
    owner: str,
    relation: str,
    src: str,
    dst: str,
    *,
    authority: Authority = Authority.STRONG,
    removed: bool = False,
    asserter: str = "declared:host",
    attributes: dict[str, str] | None = None,
) -> dict[str, Any]:
    a = Assertion(relation, src, dst, Basis.DECLARED, authority, asserter, attributes or {})
    return link_row(
        ItemRef(tl.ORG, ns, owner, 1),
        a,
        writer("ana"),
        asserted_at=AT,
        version=2 if removed else 1,
        removed_at=AT if removed else None,
    )


EXTRACTOR_LEAD, EXTRACTOR_STRONG = "extractor:fix-refs@1", "extractor:fix-refs@2"
LINKS = [
    _link(TEAM, pull(9), "fixes", pull(9), issue(5)),
    # a lead is no edge, nor a retracted link
    _link(TEAM, issue(6), "duplicate_of", issue(6), issue(5), authority=Authority.LEAD),
    _link(TEAM, issue(8), "duplicate_of", issue(8), issue(5), removed=True),
    # to the moved item's earlier address
    _link(TEAM, pull(10), "fixes", pull(10), issue(77)),
    # to an item the caller does not read, and one of another repository
    _link(TEAM, pull(9), "fixes", pull(9), issue(20)),
    _link(TEAM, pull(9), "fixes", pull(9), issue(40, "acme/tools")),
    _link(TEAM, pull(10), "fixes", pull(10), issue(30)),
    # asserted by a derived document whose label set the caller does not read
    _link(SHADOW, issue(51), "duplicate_of", issue(6), issue(7)),
    # a relation the spec does not map, and one a read namespace may register as a rule
    _link(TEAM, issue(6), "mentions", issue(6), issue(7)),
    _link(TEAM, issue(6), "references", issue(6), issue(7)),
    # an extractor version the links audit serves as a lead, and one it serves strong
    _link(TEAM, pull(9), "fixes", pull(9), issue(6), asserter=EXTRACTOR_LEAD),
    _link(TEAM, pull(10), "fixes", pull(10), issue(5), asserter=EXTRACTOR_STRONG),
]


def _board(ns: str, item: str, board: str, status: str, **kw: Any) -> dict[str, Any]:
    """An item's `member_of` link to a board, as a board listing writes it: the item owns
    it, and it carries the board's status and fix version."""
    attributes = {"status": status, "field.F_fix": f"{status.lower()}-fix"}
    kw.setdefault("asserter", f"board:gh/acme/{board.rsplit('/', 1)[1]}")
    return _link(ns, item, "member_of", item, board, attributes=attributes, **kw)


BOARD_LINKS = [
    _board(TEAM, issue(5), BOARD_7, "Blockers"),
    # the same link listed by a second source: one row, the first asserter's attributes
    _board(TEAM, issue(5), BOARD_7, "Later", asserter="board:hub/acme/7"),
    _board(TEAM, issue(6), BOARD_8, "Fixed"),
    # a board the spec names no release for, a lead, a retracted link, a link of an item
    # the caller does not read, and one of a derived item outside its label scope
    _board(TEAM, issue(6), BOARD_9, "Blockers"),
    _board(TEAM, issue(7), BOARD_7, "Blockers", authority=Authority.LEAD),
    _board(TEAM, issue(8), BOARD_7, "Blockers", removed=True),
    _board(OTHER, issue(20), BOARD_8, "Blockers"),
    _board(SHADOW, issue(51), BOARD_7, "Blockers"),
    # a change request is no issue
    _board(TEAM, pull(9), BOARD_7, "Blockers"),
]
ALIASES = [
    alias_row(
        ItemRef(tl.ORG, TEAM, issue(7), 1),
        writer("ana"),
        alias_address=issue(77),
        canonical_address=issue(7),
        reason=AliasReason.MOVED,
        asserted_at=AT,
        version=1,
    )
]


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("loom_store")
    item_link_rows.kept(
        path,
        clickhouse_local.ddl("documents"),
        insert_sql("loom.documents", DOCS),
        insert_sql("loom.document_facets", _facets()),
        insert_sql("loom.item_links", [*LINKS, *BOARD_LINKS]),
        insert_sql("loom.address_aliases", ALIASES),
    )
    return path


def _runner(path: Path, failed: list[str] | None = None) -> tl.Respond:
    def respond(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        try:
            return clickhouse_local.run([], sql, params, path=path)
        except AssertionError as e:
            if failed is not None:
                failed.append(str(e)[:500])
            raise

    return respond


def _shadow_loader(readable: tuple[int, ...]) -> Any:
    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        shadows = {SHADOW: readable} if targets and TEAM in targets else {}
        return LabelScope(targets=targets, shadows=shadows)

    return load


def _reach(
    monkeypatch: pytest.MonkeyPatch,
    *,
    rules: tuple[str, ...] = (),
    held: copy_freshness.Withheld | None = None,
) -> None:
    """The caller reads `team` and `vault` (restricted), and label set 3 of `team`'s
    shadow; `rules` are the read namespaces' derived rules, `held` what a read of them
    withholds (nothing for None)."""
    tl.reach(
        monkeypatch,
        {TEAM: True, VAULT: True},
        restricted=(VAULT,),
        strong=[(TEAM, EXTRACTOR_STRONG)],
        rules=rules,
        held=held,
    )
    monkeypatch.setattr(label_scope, "_loader", _shadow_loader((3,)))


def _bind(
    monkeypatch: pytest.MonkeyPatch, path: Path, spec: store_loom.StoreSpec = SPEC
) -> tl.LoomGate:
    """The standard tracker namespace bound under `spec` to the store under `path`, its
    statements answered there."""
    tl.bind(monkeypatch, tl.loom_row(spec=spec))
    _reach(monkeypatch)
    # a local process per statement takes a moment
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 120_000)
    monkeypatch.setattr(settings, "tracker_live_text_budget_ms", 120_000)
    monkeypatch.setattr(settings, "tracker_loom_store_cache_ttl_s", 0.0)
    return tl.install(monkeypatch, tl.LoomGate(respond=_runner(path)))


@pytest.fixture
def binding(monkeypatch: pytest.MonkeyPatch, store: Path) -> Iterator[tl.LoomGate]:
    yield _bind(monkeypatch, store)


def _source() -> TrackerSource:
    return TrackerSource(tl.ORG, tl.NAMESPACE)


async def _projected(
    sql: str, bound: store_loom.ItemBound | None = None, spec: store_loom.StoreSpec = SPEC
) -> tuple[str, dict[str, Any]]:
    """`sql` on the logical tables, projected under `spec` for the binding's caller, and
    its values."""
    source = _source()
    await source._admit()
    scope = await source.read_scope()
    out, extra = store_loom.rewrite(sql, spec, scope, bound)
    return out, {**extra, **scope.params}


async def _read(
    store: Path,
    sql: str,
    bound: store_loom.ItemBound | None = None,
    spec: store_loom.StoreSpec = SPEC,
) -> list[Any]:
    """`sql` on the logical tables, projected under `spec` for the binding's caller."""
    return clickhouse_local.run([], *await _projected(sql, bound, spec), path=store)


async def test_an_item_reads_its_document_as_the_contract_names_it(binding, store) -> None:
    rows = await _source().items_by_number(tl.ORG, tl.NAMESPACE, [5, 6, 7, 8, 9, 10, 12, 20, 30])
    # 12 is deleted, 20 in a namespace the caller does not read, 30 private
    assert sorted(rows) == [5, 6, 7, 8, 9, 10]
    five = rows[5]
    assert (five["title"], five["author"], five["repo"], five["is_pr"]) == (
        "Crash on start",
        "ann",
        REPO,
        0,
    )
    assert five["labels"] == ["bug", "crash"]
    assert five["primary_component"] == "Formats"  # a retracted facet row is no value
    assert rows[6]["title"] == "Slow read"
    nine = rows[9]
    assert (nine["is_merged"], nine["state"], nine["author"]) == (1, "merged", "bo")
    assert rows[10]["is_merged"] == 0

    ids = {
        r["source_id"]: (r["id"], r["created_at"], r["url"])
        for r in await _read(
            store,
            f"SELECT id, source_id, created_at, url FROM {store_loom.LOOM_STORE_DB}.github_issues",
        )
    }
    assert ids[f"{REPO}#5"] == (
        str(item_id("issue", "I_5")),
        "2026-01-02 03:04:05.000",
        "https://example.com/acme/widgets/issues/5",
    )
    # with no host id, the item's address keys it; the read time stands in for its creation
    assert ids[f"{REPO}#6"][0] == str(item_id("issue", issue(6)))
    assert ids[f"{REPO}#6"][1] == "2026-12-01 00:00:00.000"
    # the shadow's readable label set is read, the other one not; nor another repository's
    # item or a document of another form at the repository's addresses
    assert f"{REPO}#50" in ids and f"{REPO}#51" not in ids
    assert not any(ref.startswith("acme/tools") for ref in ids)


async def test_a_hidden_span_leaves_the_body_out(binding) -> None:
    source = _source()
    assert await source.issue_text(tl.ORG, tl.NAMESPACE, 5) == "Crash on start\nbody five"
    assert await source.issue_text(tl.ORG, tl.NAMESPACE, 8) == "Hidden text\n"


async def test_a_restricted_namespace_reads_the_private_items_of_its_audience(
    monkeypatch: pytest.MonkeyPatch, binding
) -> None:
    row = tl.loom_row(spec=SPEC, restricted=True)
    row.namespaces[tl.NAMESPACE]["audience"] = {"containers": [REPO]}
    tl.bind(monkeypatch, row)
    binding.restricted.add(tl.NAMESPACE)
    rows = await _source().items_by_number(tl.ORG, tl.NAMESPACE, [5, 30])
    assert sorted(rows) == [5, 30]
    assert rows[30]["is_private"] == 1 and rows[5]["is_private"] == 0


async def test_the_edges_are_the_strong_links_between_items_the_caller_reads(
    binding, store
) -> None:
    rows = await _read(
        store,
        f"SELECT from_id, from_type, to_id, to_type, rel_type FROM {store_loom.LOOM_STORE_DB}.edges",
    )
    got = {(r["from_id"], r["from_type"], r["to_id"], r["to_type"], r["rel_type"]) for r in rows}
    pr9, pr10 = str(item_id("change", "PR_9")), str(item_id("change", "PR_10"))
    assert got == {
        (pr9, "github_pr", str(item_id("issue", "I_5")), "github_issue", "fixes"),
        # asserted by an extractor version the links audit serves strong
        (pr10, "github_pr", str(item_id("issue", "I_5")), "github_issue", "fixes"),
        # the moved item's earlier address names it
        (pr10, "github_pr", str(item_id("issue", "I_7")), "github_issue", "fixes"),
        # a private item is an end: the readers' item scope decides who sees it
        (pr10, "github_pr", str(item_id("issue", "I_30")), "github_issue", "fixes"),
        (
            str(item_id("issue", issue(6))),
            "github_issue",
            str(item_id("issue", "I_7")),
            "github_issue",
            "references",
        ),
    }


async def test_a_link_stored_under_a_derived_rule_s_name_is_no_edge(
    monkeypatch: pytest.MonkeyPatch, binding, store
) -> None:
    """A rule's links are computed at read, so the rows a relation kept from before it
    became a rule are no edges, as no links read serves them."""
    sql = f"SELECT rel_type FROM {store_loom.LOOM_STORE_DB}.edges WHERE rel_type = 'references'"
    assert await _read(store, sql) == [{"rel_type": "references"}]
    _reach(monkeypatch, rules=("references",))
    assert await _read(store, sql) == []


async def test_an_item_s_document_is_found_by_its_address(binding, store) -> None:
    from server.tracker.app import loom_reads

    located = await loom_reads.item_documents(
        _source(),
        {
            5: [("issue", f"{REPO}#5")],
            9: [("issue", f"{REPO}#9"), ("change", f"{REPO}#9")],
            12: [("issue", f"{REPO}#12")],
            20: [("issue", f"{REPO}#20")],
            30: [("issue", f"{REPO}#30")],
            50: [("issue", f"{REPO}#50")],
        },
    )
    # 12 is deleted, 20 in a namespace the caller does not read, 30 private, and 50 only
    # in a derived shadow, which knowledge.get does not open
    assert located == {5: (TEAM, issue(5)), 9: (TEAM, pull(9))}


async def test_the_health_figures_count_what_the_caller_reads(
    monkeypatch: pytest.MonkeyPatch, binding, store
) -> None:
    from server.tracker.app import loom_gate, loom_reads

    async def query_rows(sql: str, params: Any, *, scope: Any, **kw: Any) -> list[Any]:
        return clickhouse_local.run([], sql, {**params, **scope.params}, path=store)

    monkeypatch.setattr(loom_gate, "query_rows", query_rows)
    health = await loom_reads.health(tl.loom_row(spec=SPEC), SPEC)
    assert health.model_dump() == {
        # the live items of `team`, `vault` and the readable shadow label set: no deleted
        # one, no other repository's and none of `other`, which the caller does not read
        "items": {"change": 2, "issue": 8},
        # issue 6, whose document holds no host id
        "ids_follow_addresses": 1,
        # each over the items of the families whose table holds the column: labels over
        # the issues, the change columns over the changes, the component over both
        "columns": {
            "base_branch": 0.5,
            "labels": 0.125,
            "merged_at": 0.5,
            "primary_component": 0.2,
            "state": 1.0,
        },
        # 9 fixes 5, and 10 fixes 5 (by an extractor version the links audit serves
        # strong), 7 (by its earlier address) and 30; not 20, which the caller does not
        # read, another repository's 40, nor 6 by a version served as a lead; 6
        # references 7
        "links": {"duplicate_of": 0, "fixes": 4, "references": 1},
        "unreadable_namespaces": 1,
    }
    assert await loom_reads.ids_following_addresses(tl.loom_row(spec=SPEC), SPEC) == 1


async def test_an_item_held_in_two_namespaces_counts_once(
    monkeypatch: pytest.MonkeyPatch, binding, tmp_path: Path
) -> None:
    from server.tracker.app import loom_gate, loom_reads

    f = item_link_rows.facet
    copies = tmp_path / "copies"
    item_link_rows.kept(
        copies,
        clickhouse_local.ddl("documents"),
        insert_sql(
            "loom.documents",
            [
                # issue 5 in both read namespaces the caller reads and in the shadow
                _doc(TEAM, issue(5), "#5 Crash on start", host_id="I_5"),
                _doc(VAULT, issue(5), "#5 Crash on start", host_id="I_5"),
                _doc(SHADOW, issue(5), "#5 Crash on start", host_id="I_5", label_set=3),
                # issue 6, with no host id, in `team` and the shadow
                _doc(TEAM, issue(6), "Slow read"),
                _doc(SHADOW, issue(6), "Slow read", label_set=3),
                # change 9, with its state, in both; change 10 in `team` alone, with none
                _doc(TEAM, pull(9), "#9 Fix crash", host_id="PR_9"),
                _doc(VAULT, pull(9), "#9 Fix crash", host_id="PR_9"),
                _doc(TEAM, pull(10), "#10 Open change", host_id="PR_10"),
            ],
        ),
        insert_sql(
            "loom.document_facets",
            [f(pull(9), "state", "merged", ns=TEAM), f(pull(9), "state", "merged", ns=VAULT)],
        ),
    )

    async def query_rows(sql: str, params: Any, *, scope: Any, **kw: Any) -> list[Any]:
        return clickhouse_local.run([], sql, {**params, **scope.params}, path=copies)

    monkeypatch.setattr(loom_gate, "query_rows", query_rows)
    health = await loom_reads.health(tl.loom_row(spec=SPEC), SPEC)
    assert (health.items, health.ids_follow_addresses) == ({"change": 2, "issue": 2}, 1)
    # one of the two changes holds a state
    assert health.columns["state"] == 0.5
    assert await loom_reads.ids_following_addresses(tl.loom_row(spec=SPEC), SPEC) == 1


async def test_a_switch_keeps_the_id_of_an_item_whose_host_id_the_mapping_reads(
    binding, store
) -> None:
    """An external database of the same issues, mapped with each one's host document id as
    its upstream id, gives the ids the projection gives, so a switch between the two stores
    keeps them. An issue whose document holds no host id follows its address over Loom's
    store and its source id in the database: the items a switch to Loom's store counts in
    `ids_follow_addresses`."""
    from server.tracker.domain import mapping as m

    projected = {
        int(r["number"]): r["id"]
        for r in await _read(
            store,
            f"SELECT number, toString(id) AS id FROM {store_loom.LOOM_STORE_DB}.github_issues FINAL",
        )
    }
    tickets = [("I_5", 5), ("", 6), ("I_7", 7), ("I_8", 8)]
    setup = [
        "CREATE DATABASE acme",
        "CREATE TABLE acme.tickets (node String, repo String, n UInt32, private UInt8) "
        "ENGINE = Memory",
        "INSERT INTO acme.tickets VALUES "
        + ", ".join(f"('{node}', '{REPO}', {n}, 0)" for node, n in tickets),
    ]
    mapping = m.parse(
        {
            "tables": {
                "github_issues": {
                    "source": "acme.tickets",
                    "columns": {
                        "source_id": {"concat": ["repo", {"lit": "#"}, "n"]},
                        "number": "n",
                        "is_private": "private",
                        "upstream_id": "node",
                    },
                }
            }
        }
    )
    assert mapping is not None
    live = {"acme.tickets": {"node": "String", "repo": "String", "n": "UInt32", "private": "UInt8"}}
    table = m.table_sql("github_issues", mapping.tables["github_issues"], "acme", live, final=False)
    mapped = {
        int(r["number"]): r["id"]
        for r in clickhouse_local.run(setup, f"SELECT number, toString(id) AS id FROM {table}")
    }
    kept = (5, 7, 8)
    assert {n: projected[n] for n in kept} == {n: mapped[n] for n in kept}
    assert projected[5] == str(item_id("issue", "I_5"))
    assert projected[6] != mapped[6]


async def test_a_derived_table_reads_one_row_per_exploded_value(binding, store) -> None:
    sql = (
        "SELECT release_version, issue_number, issue_repo, status, issue_state"
        f" FROM {store_loom.LOOM_STORE_DB}.release_items"
        " ORDER BY release_version, issue_number"
    )
    rows = await _read(store, sql)
    assert [tuple(r.values()) for r in rows] == [
        ("1.2", 5, REPO, "blocker", "open"),
        ("1.3", 5, REPO, "blocker", "open"),
        ("1.3", 6, REPO, "", ""),
    ]
    items = await _source().release_items(tl.ORG, tl.NAMESPACE, "1.3")
    assert sorted(r["item_ref"] for r in items if r["item_kind"] == "blocker") == [
        f"{REPO}#5",
        f"{REPO}#6",
    ]


async def test_a_link_table_reads_one_row_per_live_link_to_a_target(
    monkeypatch: pytest.MonkeyPatch, store
) -> None:
    """Each readable issue's strong link to a release board is one row, with its board's
    release, status and fix version: no board the spec names no release for, no lead or
    retracted link, no link of an item the caller does not read. A link two sources list
    is one row, with the attributes of the asserter whose name sorts first."""
    _bind(monkeypatch, store, BOARDS)
    sql = (
        "SELECT release_version, issue_number, issue_repo, status, issue_state, fix_version"
        f" FROM {store_loom.LOOM_STORE_DB}.release_items"
        " ORDER BY release_version, issue_number"
    )
    rows = await _read(store, sql, spec=BOARDS)
    assert [tuple(r.values()) for r in rows] == [
        ("1.2", 5, REPO, "Blockers", "OPEN", "blockers-fix"),
        ("1.3", 6, REPO, "Fixed", "", "fixed-fix"),
    ]
    bound = store_loom.ItemBound(facet=("release_version", ("1.2",)))
    one = sql.replace(" ORDER BY", " WHERE release_version = '1.2' ORDER BY")
    assert await _read(store, one, bound, BOARDS) == rows[:1]
    items = await _source().release_items(tl.ORG, tl.NAMESPACE, "1.2")
    assert [
        (r["item_ref"], r["status"], r["issue_state"], r["fix_version"])
        for r in items
        if r["item_kind"] == "blocker"
    ] == [(f"{REPO}#5", "Blockers", "OPEN", "blockers-fix")]
    # the open blockers: a `Blockers` status on an open issue
    blockers = await _source().release_blockers_with_fixes(tl.ORG, tl.NAMESPACE, version="1.2")
    assert isinstance(blockers, list)
    assert [b["source_id"] for b in blockers] == [f"{REPO}#5"]


@pytest.mark.parametrize(
    ("sql", "bound"),
    [
        (
            "SELECT source_id, title, labels FROM {db}.github_issues"
            " WHERE source_id IN ['acme/widgets#5', 'acme/widgets#8'] ORDER BY source_id",
            store_loom.ItemBound(refs=("acme/widgets#5", "acme/widgets#8")),
        ),
        (
            "SELECT source_id, is_merged, base_branch FROM {db}.github_prs"
            " WHERE source_id = 'acme/widgets#9'",
            store_loom.ItemBound(refs=("acme/widgets#9",)),
        ),
        (
            "SELECT issue_number, status FROM {db}.release_items"
            " WHERE release_version = '1.3' ORDER BY issue_number",
            store_loom.ItemBound(facet=("release_version", ("1.3",))),
        ),
        (
            "SELECT source_id FROM {db}.github_issues"
            " WHERE primary_component = 'Formats' ORDER BY source_id",
            store_loom.ItemBound(facet=("primary_component", ("Formats",))),
        ),
    ],
)
async def test_a_bound_read_answers_as_the_whole_projection(binding, store, sql, bound) -> None:
    text = sql.format(db=store_loom.LOOM_STORE_DB)
    whole = await _read(store, text)
    assert whole
    assert await _read(store, text, bound) == whole


async def test_a_withheld_document_is_left_out_of_a_projected_statement(
    monkeypatch: pytest.MonkeyPatch, binding, store
) -> None:
    """A statement rewritten under a scope that carries the copies' term and a native
    withhold runs on the production tables: a document of a native source withheld in a
    read namespace is left out, and where the withhold cards were not read so is every
    document there with a `source:` tag. The copies' term, of a source nobody verified and
    of a namespace whose stamps were not read, leaves out no item, whose address is no copy
    address, and neither term reaches the derived shadow's rows."""
    sql = f"SELECT source_id FROM {store_loom.LOOM_STORE_DB}.github_issues"

    async def served(held: copy_freshness.Withheld) -> set[str]:
        _reach(monkeypatch, held=held)
        return {r["source_id"] for r in await _read(store, sql)}

    every = await served(copy_freshness.Withheld())
    synced = {f"{REPO}#60", f"{REPO}#61"}
    assert synced | {f"{REPO}#5", f"{REPO}#50"} <= every
    held = copy_freshness.Withheld(
        pairs=frozenset({(TEAM, UNVERIFIED)}),
        unread=frozenset({TEAM}),
        org=tl.ORG,
        tagged=frozenset({(TEAM, "source:gh")}),
    )
    assert await served(held) == every - {f"{REPO}#60"}
    cards = copy_freshness.Withheld(org=tl.ORG, unread_native=frozenset({TEAM}))
    assert await served(cards) == every - synced


async def test_the_copies_term_drops_a_link_a_withheld_copy_owns(
    monkeypatch: pytest.MonkeyPatch, binding, tmp_path: Path
) -> None:
    """An edge is served only while the document that asserts it is: under the copies'
    term, of a source nobody verified or of a namespace whose stamps were not read, a
    link a copy in a read namespace owns is no edge, and a link an item owns stays one."""
    copy = f"source-doc:{UNVERIFIED}:notes/crash"
    path = tmp_path / "copy_links"
    item_link_rows.kept(
        path,
        clickhouse_local.ddl("documents"),
        insert_sql(
            "loom.documents",
            [
                _doc(TEAM, issue(5), "#5 Crash on start", host_id="I_5"),
                _doc(TEAM, issue(6), "Slow read"),
                _doc(TEAM, pull(9), "#9 Fix crash", host_id="PR_9"),
                _doc(TEAM, copy, "Crash notes"),
            ],
        ),
        insert_sql(
            "loom.item_links",
            [
                _link(TEAM, pull(9), "fixes", pull(9), issue(5)),
                _link(TEAM, copy, "duplicate_of", issue(6), issue(5)),
            ],
        ),
    )
    sql = f"SELECT from_id, to_id, rel_type FROM {store_loom.LOOM_STORE_DB}.edges"

    async def edges(held: copy_freshness.Withheld) -> set[tuple[str, str, str]]:
        _reach(monkeypatch, held=held)
        return {(r["from_id"], r["to_id"], r["rel_type"]) for r in await _read(path, sql)}

    five = str(item_id("issue", "I_5"))
    fixes = (str(item_id("change", "PR_9")), five, "fixes")
    copied = (str(item_id("issue", issue(6))), five, "duplicate_of")
    assert await edges(copy_freshness.Withheld()) == {fixes, copied}
    unverified = copy_freshness.Withheld(pairs=frozenset({(TEAM, UNVERIFIED)}))
    assert await edges(unverified) == {fixes}
    assert await edges(copy_freshness.Withheld(unread=frozenset({TEAM}))) == {fixes}


# Readers whose statement names a column `columns.COLUMNS_READ` does not list: no
# projection holds it, on a mapped tracker as here, and the caller drops the leg.
OUTSIDE_THE_MODEL = {"fingerprint_issues": "stid"}


@pytest.mark.parametrize("spec", [SPEC, BOARDS], ids=["facets", "links"])
async def test_every_reader_statement_runs_on_the_projections(
    monkeypatch: pytest.MonkeyPatch, store, spec: store_loom.StoreSpec
) -> None:
    """Each reader's statements, projected, are valid SQL on the production tables, with
    release items read from facets or from links: a projection that names a column
    wrongly or reads a type the contract does not give fails here, not on a deploy."""
    binding = _bind(monkeypatch, store, spec)
    failed: list[str] = []
    binding.respond = _runner(store, failed)
    broken: dict[str, str] = {}
    for reader, (args, kwargs) in CALLS:
        if reader in OUTSIDE_THE_MODEL:
            continue
        with contextlib.suppress(TrackerUnavailable):  # a reader the binding cannot serve
            await getattr(_source(), reader)(tl.ORG, tl.NAMESPACE, *args, **kwargs)
        if failed:
            broken[reader] = failed[0]
            failed.clear()
    assert broken == {}
    # the readers a standard namespace serves sent their statements
    assert len({s.tag for s in binding.statements}) > len(CALLS) // 2
    assert all(f"{store_loom.LOOM_STORE_DB}." not in s.sql for s in binding.statements)
    assert all(REPO not in s.sql and VAULT not in s.sql for s in binding.statements)


# --- the reads' plans, on a store of 100,000 items -------------------------------------

LARGE = 100_000  # items of the namespace's repository, an even one an issue
OTHERS = 20_000  # items of a repository the tracker namespace does not list
VERSIONS = 5_000  # release versions, each held by 20 issues
DB = store_loom.LOOM_STORE_DB


def _large_rows() -> list[str]:
    """Each item's document, as the code-host kind writes it, and its state, label and
    release facets, in one insert each: one part per table."""
    num = "toString(intDiv(number, 2) + 1)"
    repo = f"if(number < {LARGE}, '{REPO}', 'acme/tools')"
    uri = f"concat('github://', {repo}, if(number % 2 = 0, '/issues/', '/pull/'), {num})"
    meta = "toJSONString(map('source_document_id', concat('H', toString(number))))"
    state = "if(number % 2 = 0, if(number % 3 = 0, 'closed', 'open'), 'merged')"
    release = f"concat('1.', toString(number % {VERSIONS}))"
    return [
        "INSERT INTO loom.documents (org, namespace, source_uri, title, content, metadata,"
        " version, ingested_at, actor, source_class)"
        f" SELECT '{tl.ORG}', '{TEAM}', {uri}, concat('#', {num}, ' Item'), 'body', {meta}, 1,"
        f" '2026-12-01 00:00:00', 'acme', 'external' FROM numbers({LARGE + OTHERS})",
        "INSERT INTO loom.document_facets (org, namespace, field, value, source_uri,"
        " value_type, rule_id, revision, actor, source_class)"
        f" SELECT '{tl.ORG}', '{TEAM}', f.1, f.2, {uri}, 'keyword', 'r', 1, 'acme', 'derived'"
        f" FROM numbers({LARGE})"
        f" ARRAY JOIN [('state', {state}), ('label', 'bug'), ('release', {release})] AS f",
    ]


@pytest.fixture(scope="module")
def large(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("loom_store_large")
    item_link_rows.kept(path, clickhouse_local.ddl("documents"), *_large_rows())
    return path


@pytest.fixture
def at_scale(monkeypatch: pytest.MonkeyPatch, large: Path) -> Iterator[tl.LoomGate]:
    yield _bind(monkeypatch, large)


def _plan(path: Path, sql: str, params: dict[str, Any]) -> list[tuple[str, tuple[str, ...], int]]:
    """Each table read of `sql`'s plan: the table, the primary key columns its condition
    uses, and the granules it keeps."""
    rows = clickhouse_local.run([], f"EXPLAIN indexes = 1 {sql}", params, path=path)
    reads = []
    for read in "\n".join(r["explain"] for r in rows).split("ReadFromMergeTree (")[1:]:
        primary = read.split("PrimaryKey", 1)[1]
        listed = primary.split("Keys:", 1)[1].split("Condition:", 1)[0]
        keys = tuple(k for line in listed.splitlines() if (k := line.strip("│└├─ ")))
        kept = re.search(r"Granules: (\d+)/\d+", primary)
        assert kept is not None, read
        reads.append((read.split(")", 1)[0], keys, int(kept[1])))
    return reads


async def test_a_whole_read_reads_the_namespace_s_containers_alone(at_scale, large) -> None:
    """With no bound, the item documents are read at the tracker namespace's repositories'
    addresses: the primary key leaves the other repository's and the other family's out."""
    sql, params = await _projected(f"SELECT count() AS n FROM {DB}.github_issues FINAL")
    ((table, keys, kept),) = _plan(large, sql, params)
    granules = (LARGE + OTHERS) // 64  # the documents' index granularity
    assert (table, keys) == ("loom.documents", ("org", "namespace", "source_uri"))
    assert kept * 2 < granules
    assert clickhouse_local.run([], sql, params, path=large) == [{"n": LARGE // 2}]


async def test_a_read_by_number_reads_only_its_items_granules(at_scale, large) -> None:
    """A read by ref binds its items' addresses: the document read and the one read of
    their facets each keep a granule or two per item by primary key, whatever the
    store's size."""
    rows = await _source().items_by_number(tl.ORG, tl.NAMESPACE, [5, 6, 7])
    assert sorted(rows) == [5, 6, 7]
    assert {s.tag for s in at_scale.statements} == {"items_issues", "items_prs"}
    for s in at_scale.statements:
        reads = _plan(large, s.sql, s.params)
        assert sorted(t for t, *_ in reads) == ["loom.document_facet_items", "loom.documents"]
        for table, keys, kept in reads:
            assert keys[:3] == ("org", "namespace", "source_uri"), (s.tag, table)
            assert kept <= 2 * 3, (s.tag, table)
        _, read = clickhouse_local.rows_read(s.sql, s.params, path=large)
        assert read < 10_000, s.tag


async def test_a_read_by_version_reads_the_items_holding_it(at_scale, large) -> None:
    """A read by one column's value finds the items holding it by the field-keyed facet
    table's (org, namespace, field, value) prefix, then reads their documents and facets
    by primary key: a small part of what the whole projection reads."""
    rows = await _source().release_items(tl.ORG, tl.NAMESPACE, "1.2")
    held = LARGE // VERSIONS
    assert len(rows) == held
    (s,) = at_scale.statements
    driving = re.search(
        r"SELECT namespace, source_uri FROM loom\.document_facets FINAL WHERE .*? AND removed = 0",
        s.sql,
    )
    assert driving is not None
    ((table, keys, kept),) = _plan(large, driving[0], s.params)
    assert (table, keys) == ("loom.document_facets", ("org", "namespace", "field", "value"))
    assert kept <= 2
    for table, keys, kept in _plan(large, s.sql, s.params):
        assert keys[:3] == ("org", "namespace", "source_uri"), table
        assert kept <= 2 * held, table
    _, bound = clickhouse_local.rows_read(s.sql, s.params, path=large)
    whole_sql, params = await _projected(
        f"SELECT issue_number FROM {DB}.release_items WHERE release_version = '1.2'"
    )
    _, whole = clickhouse_local.rows_read(whole_sql, params, path=large)
    assert bound * 3 < whole
