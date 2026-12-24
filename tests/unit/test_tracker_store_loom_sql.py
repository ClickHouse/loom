"""A tracker binding on Loom's store, read on clickhouse-local over the production tables:
the readers' statements, projected from the documents, facets and strong links of the
namespaces the binding reads, answer as the record contract does, under the caller's
reach and label scope.

The store holds one code host's items in three read namespaces: `team`, which the caller
reads, `vault`, which it reads and the directory classifies restricted, and `other`,
which it does not read, beside `team`'s derived shadow."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, naming
from server.core.label_scope import LabelScope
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
            "relations": {"fixes": "fixes", "duplicate_of": "duplicate_of"},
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
) -> dict[str, Any]:
    a = Assertion(relation, src, dst, Basis.DECLARED, authority, asserter)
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
    # a relation the spec does not map
    _link(TEAM, issue(6), "mentions", issue(6), issue(7)),
    # an extractor version the links audit serves as a lead, and one it serves strong
    _link(TEAM, pull(9), "fixes", pull(9), issue(6), asserter=EXTRACTOR_LEAD),
    _link(TEAM, pull(10), "fixes", pull(10), issue(5), asserter=EXTRACTOR_STRONG),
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
        insert_sql("loom.item_links", LINKS),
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


@pytest.fixture
def binding(monkeypatch: pytest.MonkeyPatch, store: Path) -> Iterator[tl.LoomGate]:
    """The standard tracker namespace bound to the store, its caller reading `team` and
    `vault` (restricted), and label set 3 of `team`'s shadow."""
    tl.bind(monkeypatch, tl.loom_row(spec=SPEC))
    tl.reach(
        monkeypatch,
        {TEAM: True, VAULT: True},
        restricted=(VAULT,),
        strong=[(TEAM, EXTRACTOR_STRONG)],
    )
    monkeypatch.setattr(label_scope, "_loader", _shadow_loader((3,)))
    # a local process per statement takes a moment
    monkeypatch.setattr(settings, "tracker_live_budget_ms", 120_000)
    monkeypatch.setattr(settings, "tracker_live_text_budget_ms", 120_000)
    monkeypatch.setattr(settings, "tracker_loom_store_cache_ttl_s", 0.0)
    yield tl.install(monkeypatch, tl.LoomGate(respond=_runner(store)))


def _source() -> TrackerSource:
    return TrackerSource(tl.ORG, tl.NAMESPACE)


async def _read(store: Path, sql: str, bound: store_loom.ItemBound | None = None) -> list[Any]:
    """`sql` on the logical tables, projected for the binding's caller."""
    source = _source()
    await source._admit()
    scope = await source.read_scope()
    out, extra = store_loom.rewrite(sql, SPEC, scope, bound)
    return clickhouse_local.run([], out, {**extra, **scope.params}, path=store)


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
    }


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


# Readers whose statement names a column `columns.COLUMNS_READ` does not list: no
# projection holds it, on a mapped tracker as here, and the caller drops the leg.
OUTSIDE_THE_MODEL = {"fingerprint_issues": "stid"}


async def test_every_reader_statement_runs_on_the_projections(binding, store) -> None:
    """Each reader's statements, projected, are valid SQL on the production tables: a
    projection that names a column wrongly or reads a type the contract does not give
    fails here, not on a deploy."""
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
