"""The link target check statements on clickhouse-local over the production tables: each
binds and answers as the pass reads it (current versions in key order after a cursor,
raw versions in version order for the tail, tombstones where the pass needs them); a
key-order page reads a small multiple of its size however large the namespace is, where
the same page with its cursor as one tuple comparison reads from the start; and a tail
page reads the granules that hold its backlog, about min(backlog, granules) of them. Each
takes its namespace term from the label scope, the plain term with no caller, and the
report leaves out a check row the scope hides and resolves no link through holding rows
it hides."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import label_scope, pg
from server.core.key_range import after_key_sql
from server.core.label_scope import LabelScope
from server.knowledge.app import link_checks as checks
from server.knowledge.domain import link_checks as domain
from server.knowledge.domain.addresses import key
from server.knowledge.store import documents, item_links
from server.knowledge.store import link_checks as store
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import KeptCH, ddl
from tests.unit.item_link_rows import ORG, alias, check, derivation, end_of, insert, kept, link

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

NS = "pub"
LAPSED = "x#1:everyone"


class _Recorded:
    """`ch` that keeps each read's statement and parameters."""

    def __init__(self, ch: KeptCH) -> None:
        self.ch = ch
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.reads.append((sql, params or {}))
        return await self.ch.query_all(sql, params)


def _targets(ends: list[domain.LinkEnd]) -> list[tuple[str, int, bool]]:
    return [(e.to_address, e.link_version, e.removed) for e in ends]


async def test_the_backfill_reads_current_live_source_links_in_key_order(tmp_path: Path) -> None:
    ch = kept(tmp_path)
    await insert(
        ch,
        "loom.item_links",
        [
            link("kb://a.md", "kb://1.md", version=1),
            link("kb://a.md", "kb://1.md", version=3),
            link("kb://a.md", "kb://2.md", version=2),
            link("kb://a.md", "kb://2.md", version=4, removed=True),
            link("kb://b.md", "kb://3.md", version=2),
            # an agent's and a person's link get no check
            link("kb://b.md", "kb://4.md", asserter="agent:bot", version=2),
            link("kb://b.md", "kb://5.md", asserter="person:human:ana", version=2),
            # written again at the backfill's bound: the tail takes it
            link("kb://c.md", "kb://6.md", version=2),
            link("kb://c.md", "kb://6.md", version=9),
            link("kb://a.md", "kb://7.md", ns="team", version=1),
        ],
    )
    got = await store.backfill_links(ORG, NS, after=domain.LINK_KEY_ZERO, before=5, n=10, ch=ch)
    assert _targets(got) == [("kb://1.md", 3, False), ("kb://3.md", 2, False)]
    first = await store.backfill_links(ORG, NS, after=domain.LINK_KEY_ZERO, before=5, n=1, ch=ch)
    assert _targets(first) == [("kb://1.md", 3, False)]
    rest = await store.backfill_links(ORG, NS, after=first[0].link_key(), before=5, n=10, ch=ch)
    assert _targets(rest) == [("kb://3.md", 2, False)]
    # every field of the link version the check row copies
    assert got[0] == end_of(link("kb://a.md", "kb://1.md", version=3))


async def test_the_tail_reads_raw_versions_after_its_cursor_and_before_settled(
    tmp_path: Path,
) -> None:
    ch = kept(tmp_path)
    rows = [
        link("kb://a.md", "kb://1.md", version=10),
        link("kb://b.md", "kb://2.md", version=10),
        link("kb://a.md", "kb://1.md", version=11, removed=True),
        link("kb://b.md", "kb://3.md", asserter="agent:bot", version=12),
        link("kb://b.md", "kb://4.md", version=20),
    ]
    await insert(ch, "loom.item_links", rows)
    start = (10, "", "", "", 0, 0)
    got = await store.new_links(ORG, NS, after=start, settled=20, n=10, ch=ch)
    assert _targets(got) == [
        ("kb://1.md", 10, False),
        ("kb://2.md", 10, False),
        ("kb://1.md", 11, True),
    ]
    after = await store.new_links(ORG, NS, after=got[0].cursor(), settled=21, n=2, ch=ch)
    assert _targets(after) == [("kb://2.md", 10, False), ("kb://1.md", 11, True)]
    assert await store.new_links(ORG, NS, after=got[-1].cursor(), settled=20, n=10, ch=ch) == []


async def test_a_check_page_reads_current_versions_of_the_sources_asked(tmp_path: Path) -> None:
    ch = kept(tmp_path)
    await insert(
        ch,
        "loom.link_target_checks",
        [
            check("kb://a.md", "kb://1.md"),
            check("kb://a.md", "kb://1.md", state="resolved", link_version=2),
            check("kb://a.md", "kb://2.md", removed=True, link_version=3),
            check("kb://b.md", "kb://3.md", source="wiki"),
            check("kb://a.md", "kb://4.md", ns="team"),
        ],
    )
    page = await store.check_page(ORG, NS, after=domain.CHECK_KEY_ZERO, n=10, ch=ch)
    assert [(c["to_address"], c["state"], c["removed"]) for c in page] == [
        ("kb://1.md", "resolved", 0),
        ("kb://2.md", "unresolved", 1),
        ("kb://3.md", "unresolved", 0),
    ]
    # every column, and the version a rewrite of the row keeps
    assert set(page[0]) == set(store.COLUMNS) and page[0]["version"] == 2
    after = await store.check_page(ORG, NS, after=domain.check_key(page[0]), n=1, ch=ch)
    assert [c["to_address"] for c in after] == ["kb://2.md"]
    wiki = await store.check_page(
        ORG, NS, after=domain.CHECK_KEY_ZERO, n=10, sources=["wiki"], ch=ch
    )
    assert [c["to_address"] for c in wiki] == ["kb://3.md"]
    # a row read back is written again whole at the version read: the later insert of
    # the tie is the current row
    await store.insert([page[0] | {"state": "unresolvable"}], ch=ch)
    [again] = await store.check_page(ORG, NS, after=domain.CHECK_KEY_ZERO, n=1, ch=ch)
    assert (again["state"], again["version"]) == ("unresolvable", 2)


async def test_the_fence_reads_linked_keys_and_deletes_every_version_of_a_key(
    tmp_path: Path,
) -> None:
    ch = kept(tmp_path)
    kept_link = link("kb://a.md", "kb://1.md")
    retracted = link("kb://a.md", "kb://2.md", version=2, removed=True)
    gone = link("kb://a.md", "kb://3.md")
    await insert(ch, "loom.item_links", [kept_link, retracted])
    keys = [end_of(r).link_key() for r in (kept_link, retracted, gone)]
    assert await store.linked_keys(ORG, NS, keys, ch=ch) == set(keys[:2])
    await insert(
        ch,
        "loom.link_target_checks",
        [
            check("kb://a.md", "kb://1.md"),
            check("kb://a.md", "kb://3.md"),
            check("kb://a.md", "kb://3.md", state="resolved", link_version=2),
            check("kb://a.md", "kb://3.md", ns="team"),
        ],
    )
    await store.delete_keys(ORG, NS, [("tracker", *keys[2])], ch=ch)
    left = await ch.query_all(
        "SELECT namespace, to_address FROM loom.link_target_checks ORDER BY ALL"
    )
    assert left == [
        {"namespace": "pub", "to_address": "kb://1.md"},
        {"namespace": "team", "to_address": "kb://3.md"},
    ]


async def test_the_owner_sources_come_from_the_derivation_records(tmp_path: Path) -> None:
    ch = kept(tmp_path)
    await insert(
        ch,
        "loom.item_derivations",
        [
            derivation("kb://a.md", source_name="tracker"),
            derivation("kb://b.md"),
            derivation("kb://c.md", ns="team", source_name="wiki"),
        ],
    )
    got = await store.owner_sources(ORG, NS, ["kb://a.md", "kb://b.md", "kb://c.md"], ch=ch)
    assert got.get("kb://a.md") == "tracker" and not got.get("kb://b.md")
    assert "kb://c.md" not in got


async def test_the_alias_targets_are_the_live_aliases_of_each_key_in_any_namespace(
    tmp_path: Path,
) -> None:
    ch = kept(tmp_path)
    # a key held in more places than a read keeps: mirror names sort before the ordinary
    # ones, which the read still keeps first
    mirrors = [f"acl-{i:024x}" for i in range(item_links.ALIAS_ROWS_PER_KEY)]
    many = [
        alias(f"kb://m{i}.md", "kb://many.md", f"kb://m{i}.md", ns=ns, version=1)
        for i, ns in enumerate([*mirrors, "zeta", "pub"])
    ]
    await insert(
        ch,
        "loom.address_aliases",
        [
            alias("kb://a.md", "kb://old.md", "kb://a.md", version=1),
            alias("kb://b.md", "kb://old.md", "kb://b.md", ns="team", version=1),
            alias("kb://c.md", "kb://old.md", "kb://c.md", version=1),
            alias("kb://c.md", "kb://old.md", "kb://c.md", version=2, removed=True),
            *many,
        ],
    )
    old, other = key(ORG, "kb://old.md"), key(ORG, "kb://many.md")
    got = await item_links.alias_targets(ORG, [old, other, key(ORG, "kb://none.md")], ch=ch)
    assert [t for t in got if t[0] == old] == [
        (old, "pub", "kb://a.md"),
        (old, "team", "kb://b.md"),
    ]
    held = [t for t in got if t[0] == other]
    assert len(held) == item_links.ALIAS_ROWS_PER_KEY
    assert held[:2] == [(other, "pub", "kb://m9.md"), (other, "zeta", "kb://m8.md")]
    assert [t[1] for t in held[2:]] == mirrors[: item_links.ALIAS_ROWS_PER_KEY - 2]


_LINK_BULK = (
    "INSERT INTO loom.item_links (org, namespace, owner_uri, asserter, relation, from_address, "
    "to_address, from_key, to_key, basis, authority, attributes, asserted_revision, "
    "asserted_at, actor, source_class, version) SELECT 'acme', 'pub', "
    "concat('kb://t/', leftPad(toString(number * 2 + {odd:UInt8}), 8, '0')), 'stated:text', "
    "'mentions', '', concat('kb://d/', toString(number)), number, number, 'stated', 'lead', "
    "map(), 1, now64(3), 'process:sync', 'derived', {version:UInt64} + number "
    "FROM numbers({n:UInt64})"
)
_CHECK_BULK = (
    "INSERT INTO loom.link_target_checks (org, namespace, source_name, owner_uri, asserter, "
    "relation, to_key, from_key, to_address, scheme, container, state, link_version, "
    "checked_at, actor, source_class) SELECT 'acme', 'pub', 'tracker', "
    "concat('kb://t/', leftPad(toString(number * 2 + {odd:UInt8}), 8, '0')), 'stated:text', "
    "'mentions', number, number, concat('issue://d/', toString(number)), 'issue', "
    "'issue://d', 'unresolved', 1, now64(3), 'process:check', 'derived' "
    "FROM numbers({n:UInt64})"
)
_BIG = 1_000_000


@pytest.fixture(scope="module")
def big(tmp_path_factory: pytest.TempPathFactory) -> KeptCH:
    """Two parts of a million links and a million check rows each in one namespace, their
    keys interleaved, so a key range spans both parts; then a part of a thousand links
    written later."""
    ch = kept(tmp_path_factory.mktemp("big"))
    for odd in (0, 1):
        clickhouse_local.run([], _LINK_BULK, {"odd": odd, "version": 1, "n": _BIG}, path=ch.path)
        clickhouse_local.run([], _CHECK_BULK, {"odd": odd, "n": _BIG}, path=ch.path)
    clickhouse_local.run([], _LINK_BULK, {"odd": 0, "version": 10**12, "n": 1_000}, path=ch.path)
    return ch


def _tuple_form(sql: str, columns: tuple[str, ...], types: tuple[str, ...]) -> str:
    """`sql` with its column-by-column cursor written as one tuple comparison."""
    bound = ", ".join(f"{{a{i}:{t}}}" for i, t in enumerate(types))
    return sql.replace(after_key_sql(columns, types), f"({', '.join(columns)}) > ({bound})")


async def test_a_backfill_page_reads_a_small_multiple_of_its_size(big: KeptCH) -> None:
    rec = _Recorded(big)
    after = ("kb://t/01000000", "stated:text", "mentions", 0, 0)
    n = checks.CHECK_PAGE
    got = await store.backfill_links(ORG, NS, after=after, before=10**12, n=n, ch=rec)  # type: ignore[arg-type]
    assert len(got) == n and got[0].link_key() > after
    ((sql, params),) = rec.reads
    assert big.rows_read(sql, params) <= 20 * n
    # the bound sees the cursor: as one tuple, the page reads from the namespace's start
    whole = _tuple_form(sql, store._LINK_ORDER, store._LINK_TYPES)
    assert whole != sql and big.rows_read(whole, params) > 20 * n


async def test_a_check_page_reads_a_small_multiple_of_its_size(big: KeptCH) -> None:
    rec = _Recorded(big)
    after = ("tracker", "kb://t/01000000", "stated:text", "mentions", 0, 0)
    n = checks.RECHECK_PAGE
    got = await store.check_page(ORG, NS, after=after, n=n, ch=rec)  # type: ignore[arg-type]
    assert len(got) == n and domain.check_key(got[0]) > after
    ((sql, params),) = rec.reads
    assert big.rows_read(sql, params) <= 20 * n
    whole = _tuple_form(sql, store._CHECK_ORDER, store._CHECK_TYPES)
    assert whole != sql and big.rows_read(whole, params) > 20 * n


async def test_a_tail_page_reads_the_granules_of_what_was_written_since(big: KeptCH) -> None:
    rec = _Recorded(big)
    got = await store.new_links(
        ORG,
        NS,
        after=(10**12, "", "", "", 0, 0),
        settled=2 * 10**12,
        n=checks.TAIL_PAGE,
        ch=rec,  # type: ignore[arg-type]
    )
    assert len(got) == 1_000
    ((sql, params),) = rec.reads
    # the later part's one granule, not the two million rows before it
    assert big.rows_read(sql, params) <= 4 * 1_024


_MERGED_LINKS = (
    "INSERT INTO loom.item_links (org, namespace, owner_uri, asserter, relation, from_address, "
    "to_address, from_key, to_key, basis, authority, attributes, asserted_revision, "
    "asserted_at, actor, source_class, version) SELECT 'acme', 'pub', "
    "concat('kb://t/', leftPad(toString(number), 8, '0')), 'stated:text', 'mentions', '', "
    "concat('kb://d/', toString(number)), number, number, 'stated', 'lead', map(), 1, "
    "now64(3), 'process:sync', 'derived', {version:UInt64} + number "
    "FROM numbers({n:UInt64}) WHERE number % {every:UInt64} = {at:UInt64}"
)
# Two backlogs of newer versions of the same links, spread evenly across the key and
# apart in version: the larger one below the smaller, so no granule of the smaller
# one's range holds a version of the larger.
_LARGE, _SMALL = (20_000, 10**12, 100, 50), (500, 2 * 10**12, 4_000, 0)


@pytest.fixture(scope="module")
def merged(tmp_path_factory: pytest.TempPathFactory) -> tuple[KeptCH, int]:
    """Two million links, then both backlogs, merged into one part by OPTIMIZE ... FINAL;
    and the part's granule count."""
    ch = KeptCH(tmp_path_factory.mktemp("merged"), ddl("item_links"))
    n = 2 * _BIG
    rows = {"n": n, "version": 1, "every": 1, "at": 0}
    clickhouse_local.run([], _MERGED_LINKS, rows, path=ch.path)
    for _, version, every, at in (_LARGE, _SMALL):
        backlog = {"n": n, "version": version, "every": every, "at": at}
        clickhouse_local.run([], _MERGED_LINKS, backlog, path=ch.path)
    clickhouse_local.run([], "OPTIMIZE TABLE loom.item_links FINAL", path=ch.path)
    [part] = clickhouse_local.run(
        [],
        "SELECT marks FROM system.parts WHERE database = 'loom' AND table = 'item_links' "
        "AND active",
        path=ch.path,
    )
    return ch, int(part["marks"])


@pytest.mark.parametrize("backlog", [_LARGE, _SMALL], ids=["large", "small"])
async def test_a_tail_page_after_a_merge_reads_the_granules_holding_its_backlog(
    merged: tuple[KeptCH, int], backlog: tuple[int, int, int, int]
) -> None:
    """The catch-up after a first visit: the backlog has merged into the namespace's
    large part, so a tail page selects every granule that holds one of its rows,
    min(backlog, granules) of them whatever the page's size, and the catch-up takes
    ceil(backlog / TAIL_PAGE) such pages. The page then reads the granules of the rows it
    keeps once more, for the columns its sort does not need (lazy materialization), so
    it reads at most twice what it selects."""
    ch, granules = merged
    b, version, _, _ = backlog
    rec = _Recorded(ch)
    n = checks.TAIL_PAGE
    settled = version + 10**9
    after: domain.TailKey = (version, "", "", "", 0, 0)
    got = await store.new_links(ORG, NS, after=after, settled=settled, n=n, ch=rec)  # type: ignore[arg-type]
    assert len(got) == min(b, n)
    ((sql, params),) = rec.reads
    selected = (min(b, granules) + 1) * 1_024
    eager = f"{sql}, query_plan_optimize_lazy_materialization = 0"
    assert ch.rows_read(eager, params) <= selected
    assert ch.rows_read(sql, params) <= 2 * selected
    pages = 1
    while got:
        got = await store.new_links(ORG, NS, after=got[-1].cursor(), settled=settled, n=n, ch=ch)
        pages += bool(got)
    assert pages == -(-b // n)


class _Sent:
    """`ch` that keeps each statement with its parameters and answers no rows."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        self.sent.append((sql, dict(params or {})))
        return []

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        self.sent.append((sql, dict(params or {})))


async def _every_statement() -> dict[str, tuple[str, dict[str, Any]]]:
    """Each statement of the store once, the report with and without the holders' term."""
    ch: Any = _Sent()
    link_key = ("kb://a.md", "field:refs", "mentions", 1, 2)
    await store.backfill_links(ORG, NS, after=domain.LINK_KEY_ZERO, before=5, n=1_000, ch=ch)
    await store.new_links(ORG, NS, after=(0, "", "", "", 0, 0), settled=5, n=10, ch=ch)
    await store.owner_sources(ORG, NS, ["kb://a.md"], ch=ch)
    await store.check_page(ORG, NS, after=domain.CHECK_KEY_ZERO, n=1_000, ch=ch)
    await store.check_page(ORG, NS, after=domain.CHECK_KEY_ZERO, n=1_000, sources=["t"], ch=ch)
    await store.linked_keys(ORG, NS, [link_key], ch=ch)
    await store.delete_keys(ORG, NS, [("tracker", *link_key)], ch=ch)
    await store.holder_namespaces(ORG, NS, n=10, ch=ch)
    await store.report(ORG, NS, ["tracker"], [NS], samples=20, groups=50, ch=ch)
    await store.report(ORG, NS, ["tracker"], [NS], strict=True, samples=20, groups=50, ch=ch)
    names = (
        "backfill",
        "tail",
        "owners",
        "page",
        "page_of_sources",
        "fence_read",
        "fence_delete",
        "holders",
        "report",
        "report_hiding",
    )
    return dict(zip(names, ch.sent, strict=True))


# The statements that reach every version of a key whatever a caller may read: the tail's
# raw link versions, the erasure fence's read and its delete.
_EVERY_VERSION = ("tail", "fence_read", "fence_delete")


async def test_every_page_read_turns_the_condition_cache_off_and_final_pins_one_thread() -> None:
    pinned = "SETTINGS max_threads = 1, max_block_size = 1000, use_query_condition_cache = 0"
    sent = {name: sql for name, (sql, _) in (await _every_statement()).items()}
    assert sent["backfill"].endswith(pinned)
    assert sent["page"].endswith(pinned) and sent["page_of_sources"].endswith(pinned)
    assert sent["tail"].endswith("SETTINGS use_query_condition_cache = 0")
    # the cursor binds per key column, which key analysis reads
    assert "owner_uri > {a0:String}" in sent["backfill"]


_BOUND = re.compile(r"\{(\w+):")


async def test_with_no_caller_every_statement_reads_the_plain_namespace_term(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker has no caller: each statement keeps a plain namespace term on the same
    key prefix, and binds every parameter it names."""
    monkeypatch.setattr(label_scope, "_loader", None)
    sent = await _every_statement()
    for name, (sql, params) in sent.items():
        if name in _EVERY_VERSION:
            assert "org = {org:String} AND namespace IN {lk_n:Array(String)}" in sql
            assert params["lk_n"] == [NS]
        else:
            assert "org = {org:String} AND (namespace = {ls_t0:String})" in sql
            assert params["ls_t0"] == NS
        assert params["org"] == ORG
        assert set(_BOUND.findall(sql)) <= set(params)
        assert "reach_removed" not in sql.split("FROM", 1)[1]
    plain, hiding = sent["report"][0], sent["report_hiding"][0]
    assert "holder_removed" not in plain and plain == plain.replace("/*", "")
    assert "hasAny(holder_removed, {hidden:Array(String)})" in hiding


async def test_the_tail_and_the_fence_reach_every_version_under_a_scope_that_hides_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version the caller's scope hides is still read by the tail and the fence and
    deleted by the fence; the reads that resolve versions leave it out."""
    _scoped(monkeypatch, (LAPSED,))
    sent = await _every_statement()
    for name, (sql, _) in sent.items():
        where = sql.split("WHERE", 1)[1]
        assert ("reach_removed" in where) is (name not in _EVERY_VERSION), name


def _held(owner: str, to: str, *holders: str, mirrored: bool = False, **kw: Any) -> dict[str, Any]:
    """A `resolved` check row whose target `holders` hold, and a mirror when `mirrored`."""
    row = check(owner, to, state="resolved", **kw)
    return row | {"holders": list(holders), "mirrored": int(mirrored)}


async def _report(ch: KeptCH, readable: list[str], **kw: Any) -> list[dict[str, Any]]:
    asked: dict[str, Any] = {"samples": 20, "groups": domain.REPORT_GROUPS} | kw
    sources = asked.pop("sources", ["tracker"])
    return await store.report(ORG, NS, sources, readable, ch=ch, **asked)


def _groups(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    return [
        (r["container"], r["links"], r["unresolved"], r["unresolvable"], r["samples"]) for r in rows
    ]


async def test_the_report_counts_a_missing_target_once_per_link_and_samples_it_once(
    tmp_path: Path,
) -> None:
    ch = kept(tmp_path)
    owners = [f"https://tickets.example.com/acme/{n}" for n in range(1, 6)]
    rows = [check(o, "issue://example/app/99", source="tracker") for o in owners]
    rows += [
        check(o, f"legacy://tickets/{i * 6 + j}", source="tracker", state="unresolvable")
        for i, o in enumerate(owners)
        for j in range(6)
    ]
    # a later link version writes a second row of its key, which FINAL reads once; a
    # retracted link's tombstone is above its live row, so the link is out
    rows.append(check(owners[0], "issue://example/app/99", link_version=2))
    rows.append(check(owners[0], "issue://example/app/98", link_version=1))
    rows.append(check(owners[0], "issue://example/app/98", removed=True, link_version=2))
    await insert(ch, "loom.link_target_checks", rows)
    got = await _report(ch, [NS])
    assert _groups(got) == [
        ("issue://example/app", 5, 5, 0, ["issue://example/app/99"]),
        ("legacy://tickets", 30, 0, 30, []),
    ]
    assert {(r["s_links"], r["s_unresolved"], r["s_unresolvable"], r["s_groups"]) for r in got} == {
        (35, 5, 30, 2)
    }
    assert got[0]["scheme"] == "issue" and got[1]["scheme"] == "legacy"


async def test_a_target_held_only_out_of_reach_or_in_a_mirror_counts_unresolved(
    tmp_path: Path,
) -> None:
    ch = kept(tmp_path)
    await insert(
        ch,
        "loom.link_target_checks",
        [
            _held("kb://a.md", "kb://ops/runbook.md", "ops"),
            _held("kb://a.md", "kb://mirror/plan.md", mirrored=True),
            _held("kb://a.md", "kb://pub/held.md", NS, "ops"),
        ],
    )
    outsider = await _report(ch, [NS])
    assert _groups(outsider) == [
        ("kb://mirror", 1, 1, 0, ["kb://mirror/plan.md"]),
        ("kb://ops", 1, 1, 0, ["kb://ops/runbook.md"]),
        ("kb://pub", 1, 0, 0, []),
    ]
    insider = await _report(ch, [NS, "ops"])
    assert [(r["container"], r["unresolved"]) for r in insider] == [
        ("kb://mirror", 1),
        ("kb://ops", 0),
        ("kb://pub", 0),
    ]


async def test_a_missing_target_and_one_held_out_of_reach_report_alike_after_a_recheck(
    tmp_path: Path,
) -> None:
    """The worker looks up a target no namespace holds again and rewrites its row with a
    later check time, and never rewrites a row whose target another namespace holds: the
    report reads no check time, so to a caller who reads neither holder both read the
    same."""
    ch = kept(tmp_path)
    missing = check("kb://a.md", "kb://x/1.md", ns="miss")
    held = _held("kb://a.md", "kb://x/1.md", "ops", ns="held")
    await insert(ch, "loom.link_target_checks", [missing, held])
    later = missing["checked_at"] + timedelta(minutes=15)
    await insert(ch, "loom.link_target_checks", [missing | {"checked_at": later}])

    async def report(ns: str) -> list[dict[str, Any]]:
        return await store.report(ORG, ns, ["tracker"], [ns], samples=20, groups=50, ch=ch)

    assert await report("miss") == await report("held")
    assert [(r["unresolved"], r["samples"]) for r in await report("miss")] == [(1, ["kb://x/1.md"])]
    sent = await _every_statement()
    assert "checked_at" not in sent["report"][0] + sent["report_hiding"][0]


async def test_the_report_bounds_samples_and_groups_and_its_totals_count_every_group(
    tmp_path: Path,
) -> None:
    ch = kept(tmp_path)
    many = domain.REPORT_GROUPS + 3
    rows = [check("kb://a.md", f"kb://c{n:02}/x{i}.md") for n in range(many) for i in range(2)]
    rows += [check("kb://b.md", "kb://w/1.md", source="wiki")]
    await insert(ch, "loom.link_target_checks", rows)
    got = await _report(ch, [NS], sources=["tracker", "wiki"], samples=0)
    tracker = [r for r in got if r["source_name"] == "tracker"]
    assert len(tracker) == domain.REPORT_GROUPS and all(r["samples"] == [] for r in tracker)
    assert {(r["s_links"], r["s_unresolved"], r["s_groups"]) for r in tracker} == {
        (2 * many, 2 * many, many)
    }
    assert [r["container"] for r in got if r["source_name"] == "wiki"] == ["kb://w"]
    one = await _report(ch, [NS], sources=["tracker"], samples=1, groups=2)
    assert [(r["container"], len(r["samples"])) for r in one] == [("kb://c00", 1), ("kb://c01", 1)]
    assert {r["s_groups"] for r in one} == {many}


async def test_the_holder_namespaces_are_each_named_once_in_order(tmp_path: Path) -> None:
    ch = kept(tmp_path)
    await insert(
        ch,
        "loom.link_target_checks",
        [
            _held("kb://a.md", "kb://1.md", "ops", "sales"),
            _held("kb://a.md", "kb://2.md", "ops"),
            _held("kb://a.md", "kb://3.md", "eng", ns="team"),
        ],
    )
    assert await store.holder_namespaces(ORG, NS, n=10, ch=ch) == ["ops", "sales"]
    assert await store.holder_namespaces(ORG, NS, n=1, ch=ch) == ["ops"]
    # The next page starts after the last name of the one before.
    assert await store.holder_namespaces(ORG, NS, n=1, after="ops", ch=ch) == ["sales"]
    assert await store.holder_namespaces(ORG, NS, n=1, after="sales", ch=ch) == []


def _scoped(monkeypatch: pytest.MonkeyPatch, unheld: tuple[str, ...]) -> None:
    """A caller whose label scope does not hold `unheld`, lapsed in the namespace."""

    async def load(org: str, targets: tuple[str, ...] | None) -> LabelScope:
        return LabelScope(targets=targets, unheld={NS: unheld} if unheld else {})

    monkeypatch.setattr(label_scope, "_loader", load)


async def test_the_report_leaves_out_a_check_row_the_callers_scope_hides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A link owned by a row whose removal lapsed is neither counted nor sampled for a
    caller without the lapsed namespace, and is for one who holds it."""
    ch = kept(tmp_path)
    await insert(
        ch,
        "loom.link_target_checks",
        [
            check("kb://a.md", "kb://pub/hidden.md", reach_removed=(LAPSED,)),
            check("kb://b.md", "kb://pub/plain.md"),
            _held("kb://c.md", "kb://ops/held.md", "ops", reach_removed=(LAPSED,)),
        ],
    )
    _scoped(monkeypatch, (LAPSED,))
    assert _groups(await _report(ch, [NS])) == [("kb://pub", 1, 1, 0, ["kb://pub/plain.md"])]
    assert await store.holder_namespaces(ORG, NS, n=10, ch=ch) == []
    _scoped(monkeypatch, ())
    assert _groups(await _report(ch, [NS])) == [
        ("kb://pub", 2, 2, 0, ["kb://pub/hidden.md", "kb://pub/plain.md"]),
        ("kb://ops", 1, 1, 0, ["kb://ops/held.md"]),
    ]
    assert await store.holder_namespaces(ORG, NS, n=10, ch=ch) == ["ops"]


async def test_a_target_held_only_by_rows_the_scope_hides_counts_unresolved(
    tmp_path: Path,
) -> None:
    """A holder resolves a link only when no row holding the target carries an entry the
    caller's scope hides; with the removals unread, only when none carries any."""
    ch = kept(tmp_path)
    await insert(
        ch,
        "loom.link_target_checks",
        [
            _held("kb://a.md", "kb://eng/held.md", "eng") | {"holder_removed": [LAPSED]},
            _held("kb://b.md", "kb://eng/plain.md", "eng"),
            _held("kb://c.md", "kb://eng/other.md", "eng") | {"holder_removed": ["y#2:public"]},
        ],
    )
    readable = [NS, "eng"]
    assert _groups(await _report(ch, readable)) == [("kb://eng", 3, 0, 0, [])]
    hiding = await _report(ch, readable, hidden=[LAPSED])
    assert _groups(hiding) == [("kb://eng", 3, 1, 0, ["kb://eng/held.md"])]
    strict = await _report(ch, readable, strict=True)
    assert _groups(strict) == [("kb://eng", 3, 2, 0, ["kb://eng/held.md", "kb://eng/other.md"])]


async def test_a_documents_head_carries_its_rows_removals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = kept(tmp_path, ddl("documents"))
    stored = {"org": ORG, "namespace": NS, "version": 3, "revision": 1, "user_id": "-"}
    await insert(
        ch,
        "loom.documents",
        [
            stored | {"source_uri": "kb://pub/a.md", "reach_removed": [LAPSED]},
            stored | {"source_uri": "kb://pub/b.md", "reach_removed": []},
        ],
    )
    heads = await documents.document_heads(ORG, NS, ["kb://pub/a.md", "kb://pub/b.md"], ch=ch)
    assert heads["kb://pub/a.md"].reach_removed == (LAPSED,)
    assert heads["kb://pub/b.md"].reach_removed == ()
