"""The sources that map a bot's identity labels, as the bots listing shows them
(`server/knowledge/app/source_reads_as.py`): one statement per org that leaves out, in
the statement, every namespace hidden from the reader and every collection it cannot read,
so none of them is named or decides whether the listing holds every mapping; a hidden
list longer than one form field is bound in several parameters; each source by namespace
and name under the labels it maps, in the bot's order; no label reads nothing. Under the
Postgres authority the registry answers the same rows."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.auth.org_view import OrgWideView
from server.auth.reader_identity import PersonCheck
from server.core import pg
from server.core.ch_params import FIELD_BYTES
from server.core.principals import COLLECTION_PREFIX
from server.identity.app.bot_view import cut_of
from server.knowledge.app import source_reads_as
from server.knowledge.app.source_reads_as import READS_AS_SOURCES_MAX, MappedSources
from server.knowledge.domain.sources import MappedSource
from server.knowledge.store import pg_sources
from server.knowledge.store import source_access as access_store
from server.knowledge.store import sources as sources_store
from server.knowledge.store.source_documents import COPY_SOURCE_SQL, MIRROR_COPY_SQL
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

COLLECTION = f"{COLLECTION_PREFIX}research"
VIEW = OrgWideView(hidden=frozenset({"vault"}), readable=frozenset({COLLECTION}))
CUT = cut_of(VIEW)._asdict()
NO_CUT = cut_of(None)._asdict()


def _row(ns: str, name: str, *labels: str) -> dict[str, Any]:
    """A row of the listing's statement, which reads back the mapping's labels alone."""
    return {"namespace": ns, "name": name, "source_id": f"{ns}-{name}", "labels": list(labels)}


async def test_the_statement_cuts_the_view_and_names_sources_by_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().on(
        "FROM loom.knowledge_sources",
        [_row("support", "desk", "support", "other"), _row("team", "wiki", "eng", "support")],
    )
    monkeypatch.setattr(sources_store, "_default_client", lambda: ch)
    mapped = await source_reads_as.mapped_sources("acme", ["eng", "support"], **CUT)
    assert mapped == MappedSources(
        {"support": (("support", "desk"), ("team", "wiki")), "eng": (("team", "wiki"),)},
        complete=True,
    )
    [statement] = ch.statements("FROM loom.knowledge_sources")
    sql = " ".join(statement.sql.split())
    assert "FROM loom.knowledge_sources FINAL" in sql
    # The listing reads back the labels alone, never the principals they map to.
    assert "SELECT namespace, name, source_id, JSONExtractKeys(options_json, 'reads_as')" in sql
    assert "JSONExtractRaw" not in sql
    assert "active AND NOT pending_delete" in sql
    assert "hasAny(JSONExtractKeys(options_json, 'reads_as'), {labels:Array(String)})" in sql
    assert "namespace NOT IN {map_hidden:Array(String)}" in sql
    assert "startsWith(namespace, {col_prefix:String})" in sql
    assert "ORDER BY namespace, name LIMIT {limit:UInt32}" in sql
    assert statement.params == {
        "col_prefix": COLLECTION_PREFIX,
        "col_readable": [COLLECTION],
        "org": "acme",
        "labels": ["eng", "support"],
        "map_hidden": ["vault"],
        "limit": READS_AS_SOURCES_MAX + 1,
    }


async def test_a_hidden_list_past_one_form_field_is_bound_in_several_parameters() -> None:
    ch = RecordingCH().on("FROM loom.knowledge_sources", [])
    hidden = [f"repo-{i:05d}-{'x' * 40}" for i in range(FIELD_BYTES // 40)]
    await sources_store.reads_as_rows(
        "acme", ["support"], **(NO_CUT | {"hidden": hidden}), limit=10, ch=ch
    )
    [statement] = ch.statements("FROM loom.knowledge_sources")
    bound = [name for name in statement.params if name.startswith("map_hidden")]
    assert len(bound) > 1
    assert [ns for name in bound for ns in statement.params[name]] == hidden
    assert all(f"namespace NOT IN {{{name}:Array(String)}}" in statement.sql for name in bound)


def test_each_label_lists_its_sources_in_the_bots_order() -> None:
    mapped = MappedSources({"support": (("support", "desk"),)}, complete=True)
    assert mapped.for_labels(["unused", "support"]) == [
        {"label": "unused", "sources": []},
        {"label": "support", "sources": [{"namespace": "support", "name": "desk"}]},
    ]


async def test_a_read_past_the_bound_is_not_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row("team", f"s{i:04d}", "support") for i in range(READS_AS_SOURCES_MAX + 1)]
    ch = RecordingCH().on("FROM loom.knowledge_sources", rows)
    monkeypatch.setattr(sources_store, "_default_client", lambda: ch)
    mapped = await source_reads_as.mapped_sources("acme", ["support"], **NO_CUT)
    assert mapped.complete is False
    assert len(mapped.by_label["support"]) == READS_AS_SOURCES_MAX
    [statement] = ch.statements("FROM loom.knowledge_sources")
    # No view: nothing hidden, every collection read.
    assert statement.params["map_hidden"] == [] and "col_prefix" not in statement.params


async def test_no_label_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH()
    monkeypatch.setattr(sources_store, "_default_client", lambda: ch)
    assert await source_reads_as.mapped_sources("acme", [], **CUT) == MappedSources(
        {}, complete=True
    )
    assert ch.calls == []


async def test_the_postgres_registry_answers_the_same_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        calls.append((sql, args))
        options = {"reads_as": {"support": ["user:a@example.com"], "eng": ["group:eng"]}}
        return [
            {
                "namespace": "team",
                "name": "wiki",
                "source_id": SID,
                "options_json": json.dumps(options),
            }
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    mapped = await source_reads_as.mapped_sources("acme", ["support"], **CUT)
    assert mapped == MappedSources({"support": (("team", "wiki"),)}, complete=True)
    [(sql, args)] = calls
    sql = " ".join(sql.split())
    # The cast is guarded: options that do not parse map nothing.
    assert "CASE WHEN pg_input_is_valid(options_json, 'jsonb')" in sql
    assert "(options_json::jsonb -> 'reads_as') ?| $2::text[]" in sql
    assert "NOT (namespace = ANY($3::text[]))" in sql
    assert "NOT starts_with(namespace, $5) OR namespace = ANY($6::text[])" in sql
    assert args == (
        "acme",
        ["support"],
        ["vault"],
        READS_AS_SOURCES_MAX + 1,
        COLLECTION_PREFIX,
        [COLLECTION],
    )


@pytest.mark.parametrize(
    ("options", "mapping", "labels"),
    [
        (
            '{"reads_as": {"support": ["user:a@example.com"]}}',
            {"support": ("user:a@example.com",)},
            ("support",),
        ),
        # A mapping that does not read maps nothing, as a read takes it; its labels are
        # still its keys, as ClickHouse's `JSONExtractKeys` reads them.
        ('{"reads_as": {"support": "user:a@example.com"}}', {}, ("support",)),
        ('{"reads_as": ["support"]}', {}, ()),
        ("not json", {}, ()),
        ("", {}, ()),
    ],
)
async def test_the_postgres_mapping_is_the_one_a_read_takes(
    monkeypatch: pytest.MonkeyPatch,
    options: str,
    mapping: dict[str, tuple[str, ...]],
    labels: tuple[str, ...],
) -> None:
    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        return [{"namespace": "team", "name": "wiki", "source_id": SID, "options_json": options}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    # Without the principals, the labels alone: no mapping is held.
    for with_principals, held in ((True, mapping), (False, {})):
        rows = await pg_sources.reads_as_rows(
            "acme",
            ["support"],
            hidden=[],
            readable=None,
            limit=10,
            with_principals=with_principals,
        )
        assert rows == [MappedSource("team", "wiki", SID, labels, held)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_statement_reads_only_the_mapped_sources_the_reader_sees(tmp_path: Any) -> None:
    def source(ns: str, name: str, options: str, *, active: int = 1, deleting: int = 0) -> str:
        return (
            "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, kind, "
            "options_json, active, pending_delete) VALUES "
            f"('acme', '{ns}', '{name}', generateUUIDv4(), 'gdrive', '{options}', {active}, "
            f"{deleting})"
        )

    mapping = '{"reads_as": {"support": ["user:a@example.com"]}}'
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_sources"),
        source("team", "wiki", mapping),
        source("team", "unread", '{"reads_as": {"support": "user:a@example.com"}}'),
        source("vault", "secret", mapping),
        source(COLLECTION, "notes", mapping),
        source(f"{COLLECTION_PREFIX}other", "hidden", mapping),
        source("team", "gone", mapping, active=0),
        source("team", "leaving", mapping, deleting=1),
        source("team", "plain", '{"discover_org_wide": true}'),
        source("team", "broken", "{not json"),
    )
    cut: dict[str, Any] = {**CUT, "limit": 10, "ch": ch}
    rows = await sources_store.reads_as_rows("acme", ["support"], with_principals=True, **cut)
    # A mapping that does not read is still a row the bound counts, mapping nothing.
    held = {"support": ("user:a@example.com",)}
    assert [(r.namespace, r.name, r.labels, r.reads_as) for r in rows] == [
        (COLLECTION, "notes", ("support",), held),
        ("team", "unread", ("support",), {}),
        ("team", "wiki", ("support",), held),
    ]
    assert all(len(r.source_id) == 36 for r in rows)
    # Without the principals, the same rows with the labels alone.
    labels = await sources_store.reads_as_rows("acme", ["support"], with_principals=False, **cut)
    assert [(r.name, r.source_id, r.labels, r.reads_as) for r in labels] == [
        (r.name, r.source_id, ("support",), {}) for r in rows
    ]


# -- the dry run: what each principal a mapping names admits ---------------------------------

MIRROR = "acl-" + "a" * 24
OTHER_MIRROR = "acl-" + "b" * 24
SID = "11111111-1111-4111-8111-111111111111"
OTHER_SID = "22222222-2222-4222-8222-222222222222"


class _ServerCH(KeptCH):
    """A KeptCH whose refused read raises the driver's `DatabaseError`, as a server's does."""

    async def query_all(self, sql: str, params: Any = None, **kw: Any) -> list[Any]:
        try:
            return await super().query_all(sql, params, **kw)
        except AssertionError as e:
            raise DatabaseError(str(e)) from e


def _doc(ns: str, uri: str, access: dict[str, Any], *, version: int = 1, gone: bool = False):
    listed = json.dumps({"unread": False, **access})
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, version, "
        f"access_json, superseded_at) VALUES ('acme', '{ns}', '{uri}', 'x', {version}, "
        f"'{listed}', {'now()' if gone else 'NULL'})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_count_reads_each_sources_live_copies_naming_each_principal(
    tmp_path: Any,
) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("documents"),
        # A list's email reads in any case; a group named twice counts once.
        _doc(MIRROR, f"gdrive:a#{SID}", {"emails": ["Svc@Example.com"], "groups": ["support"]}),
        _doc(MIRROR, f"gdrive:b#{SID}", {"groups": ["support", "support", "eng"]}),
        _doc(MIRROR, f"gdrive:c#{SID}", {"emails": ["ann@example.com"]}),
        # Open to anyone, it names nobody.
        _doc(MIRROR, f"gdrive:d#{SID}", {"anyone": True}),
        _doc(MIRROR, f"gdrive:e#{SID}", {"emails": ["svc@example.com"]}, gone=True),
        # Its latest version names someone else.
        _doc(MIRROR, f"gdrive:f#{SID}", {"emails": ["svc@example.com"]}),
        _doc(MIRROR, f"gdrive:f#{SID}", {"emails": ["lee@example.com"]}, version=2),
        _doc(MIRROR, f"gdrive:a#{OTHER_SID}", {"emails": ["svc@example.com"]}),
        # Another mirror's copy of the same source is not this mirror's.
        _doc(OTHER_MIRROR, f"gdrive:a#{SID}", {"emails": ["svc@example.com"]}),
    )
    counted = await access_store.count_named(
        "acme", MIRROR, [SID], ["svc@example.com"], ["support", "ops"], ch=ch
    )
    assert counted == {SID: {"user:svc@example.com": 1, "group:support": 2}}
    every = await access_store.count_named(
        "acme", MIRROR, [SID, OTHER_SID], ["svc@example.com"], [], ch=ch
    )
    assert every == {SID: {"user:svc@example.com": 1}, OTHER_SID: {"user:svc@example.com": 1}}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_count_past_its_row_bound_answers_none(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the count scans a mirror of any size on request, or answers a partial
    count past its bound: ClickHouse refuses it from the parts' index, and nothing is
    counted."""
    ch = _ServerCH(
        tmp_path,
        ddl("documents"),
        *(_doc(MIRROR, f"gdrive:{i}#{SID}", {"emails": ["svc@example.com"]}) for i in range(3)),
    )
    asked = ("acme", MIRROR, [SID], ["svc@example.com"], [])
    assert await access_store.count_named(*asked, ch=ch) == {SID: {"user:svc@example.com": 3}}
    monkeypatch.setattr(settings, "knowledge_source_reads_as_count_max_rows_to_read", 2)
    assert await access_store.count_named(*asked, ch=ch) is None


async def test_the_count_asks_nothing_without_a_copy_or_a_principal() -> None:
    ch = RecordingCH()
    assert await access_store.count_named("acme", MIRROR, [], ["svc@example.com"], [], ch=ch) == {}
    assert await access_store.count_named("acme", MIRROR, [SID], [], [], ch=ch) == {}
    assert ch.calls == []


async def test_the_statement_keeps_the_copies_whose_keys_name_a_principal() -> None:
    ch = RecordingCH().on("FROM loom.documents", [])
    await access_store.count_named("acme", MIRROR, [SID], ["svc@example.com"], ["support"], ch=ch)
    [statement] = ch.statements("FROM loom.documents")
    sql = " ".join(statement.sql.split())
    assert "FROM loom.documents FINAL WHERE org = {org:String}" in sql
    assert "namespace = {mirror:String} AND superseded_at IS NULL" in sql
    assert f"AND {MIRROR_COPY_SQL} AND {COPY_SOURCE_SQL} IN {{sources:Array(String)}}" in sql
    assert "hasAny(access_keys, {keys:Array(String)})" in sql
    assert statement.params["keys"] == ["e:svc@example.com", "group"]
    assert statement.params["limit"] == 2


class _Counted:
    """The mirrors the namespaces hold and the counts their copies give."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from server.knowledge.app import mirrors

        self.homes = {"docs": MIRROR}
        self.asked: list[tuple[Any, ...]] = []
        # The mirrors that hold more rows than one count reads.
        self.past_bound: set[str] = set()

        async def live_mirrors(org: str, namespaces: Any) -> dict[str, str]:
            return {ns: m for ns, m in self.homes.items() if ns in namespaces}

        async def count_named(
            org: str, mirror: str, source_ids: Any, emails: Any, groups: Any
        ) -> Any:
            self.asked.append((mirror, source_ids, emails, groups))
            if mirror in self.past_bound:
                return None
            return {SID: {"user:svc@example.com": 4, "group:support": 9}}

        monkeypatch.setattr(mirrors, "live_mirrors", live_mirrors)
        monkeypatch.setattr(source_reads_as.access_store, "count_named", count_named)


async def test_each_target_counts_in_its_namespaces_mirror_and_none_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counted = _Counted(monkeypatch)
    found = await source_reads_as.items_named(
        "acme",
        {
            ("docs", SID): ["user:svc@example.com", "group:support", "group:ops"],
            ("unmirrored", OTHER_SID): ["group:support"],
        },
    )
    assert found == {
        ("docs", SID): {"user:svc@example.com": 4, "group:support": 9, "group:ops": 0},
        ("unmirrored", OTHER_SID): {"group:support": 0},
    }
    assert counted.asked == [(MIRROR, [SID], ["svc@example.com"], ["ops", "support"])]


async def test_a_mirror_past_the_bound_leaves_the_other_mirrors_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the mirrors are counted in one statement under one bound, so one large
    mirror leaves every source of a bot's dry run uncounted, or when a mirror is asked for
    another's sources or targets."""
    counted = _Counted(monkeypatch)
    counted.homes["archive"] = OTHER_MIRROR
    counted.past_bound.add(OTHER_MIRROR)
    found = await source_reads_as.items_named(
        "acme",
        {
            ("docs", SID): ["group:support"],
            ("archive", OTHER_SID): ["user:svc@example.com", "group:support"],
            ("unmirrored", OTHER_SID): ["group:support"],
        },
    )
    assert found == {
        ("docs", SID): {"group:support": 9},
        ("archive", OTHER_SID): {"user:svc@example.com": None, "group:support": None},
        ("unmirrored", OTHER_SID): {"group:support": 0},
    }
    assert sorted(counted.asked) == [
        (MIRROR, [SID], [], ["support"]),
        (OTHER_MIRROR, [OTHER_SID], ["svc@example.com"], ["support"]),
    ]


async def test_the_mirrors_are_counted_at_once_up_to_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the mirrors of a bot's dry run are counted one after another, or all at
    once."""
    from server.knowledge.app import mirrors

    in_flight, peak = 0, 0
    namespaces = [f"ns{i:02d}" for i in range(source_reads_as._MIRRORS_COUNTED_MAX)]
    assert len(namespaces) > source_reads_as._MIRROR_COUNTS_AT_ONCE

    async def live_mirrors(org: str, asked: Any) -> dict[str, str]:
        return {ns: f"mirror-{ns}" for ns in asked}

    async def count_named(org: str, mirror: str, *_: Any) -> dict[str, dict[str, int]]:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1
        return {}

    monkeypatch.setattr(mirrors, "live_mirrors", live_mirrors)
    monkeypatch.setattr(source_reads_as.access_store, "count_named", count_named)
    found = await source_reads_as.items_named(
        "acme", {(ns, SID): ["group:support"] for ns in namespaces}
    )
    assert found == {(ns, SID): {"group:support": 0} for ns in namespaces}
    assert peak == source_reads_as._MIRROR_COUNTS_AT_ONCE


async def test_one_dry_run_counts_the_first_mirrors_up_to_its_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when one dry run counts every mirror that maps a bot's labels, so what it
    reads grows with the namespaces instead of stopping at a bound, when a mirror past
    that bound reads as holding no copy, or when a namespace with no target to count, its
    targets all refused, takes one of the bound's places."""
    counted = _Counted(monkeypatch)
    # They sort first, and their sources have no target left to count.
    idle = ["aa0", "aa1"]
    namespaces = [f"ns{i:02d}" for i in range(source_reads_as._MIRRORS_COUNTED_MAX + 2)]
    counted.homes = {ns: f"mirror-{ns}" for ns in idle + namespaces}
    found = await source_reads_as.items_named(
        "acme",
        {(ns, SID): [] for ns in idle} | {(ns, SID): ["group:support"] for ns in namespaces},
    )
    first = namespaces[: source_reads_as._MIRRORS_COUNTED_MAX]
    assert sorted(mirror for mirror, *_ in counted.asked) == [f"mirror-{ns}" for ns in first]
    assert found == {(ns, SID): {} for ns in idle} | {
        (ns, SID): {"group:support": 9 if ns in first else None} for ns in namespaces
    }


async def test_the_dry_run_of_a_bots_labels_names_each_principal_and_marks_a_person(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a principal that admits nothing is counted, when one whose lookup failed
    is marked as a person, or when a target its mirror could not count loses its `items`."""
    counted = _Counted(monkeypatch)
    mapping = {
        "support": (
            "group:support",
            "user:ann@example.com",
            "user:svc@example.com",
            "user:desk@example.com",
        )
    }
    read: list[dict[str, Any]] = []

    async def reads_as_rows(org: str, labels: Any, **cut: Any) -> list[MappedSource]:
        read.append(cut)
        return [MappedSource("docs", "drive", SID, tuple(mapping), mapping)]

    async def check_persons(org: str, addresses: Any) -> PersonCheck:
        asked = set(addresses)
        return PersonCheck(
            persons=frozenset(asked & {"ann@example.com"}),
            unread=frozenset(asked & {"desk@example.com"}),
        )

    monkeypatch.setattr(sources_store, "reads_as_rows", reads_as_rows)
    monkeypatch.setattr(source_reads_as, "check_persons", check_persons)
    rows, complete = await source_reads_as.preview("acme", ["support", "ops"], view=VIEW)
    # One registry read, cut to the view, with the principals: the mapping it answers is
    # what is counted.
    assert read == [
        {
            "hidden": ["vault"],
            "readable": [COLLECTION],
            "limit": READS_AS_SOURCES_MAX + 1,
            "with_principals": True,
        }
    ]
    assert complete is True
    assert rows == [
        {
            "label": "support",
            "sources": [
                {
                    "namespace": "docs",
                    "name": "drive",
                    "targets": [
                        {"target": "group:support", "items": 9},
                        {
                            "target": "user:ann@example.com",
                            "items": 0,
                            "refused": "reads_as_person",
                        },
                        {"target": "user:svc@example.com", "items": 4},
                        {
                            "target": "user:desk@example.com",
                            "items": 0,
                            "refused": "unchecked",
                        },
                    ],
                }
            ],
        },
        {"label": "ops", "sources": []},
    ]
    # Neither the person nor the unread address is counted.
    [(_, _, emails, groups)] = counted.asked
    assert emails == ["svc@example.com"] and groups == ["support"]
    # A mirror past the bound answers each count null, and the target keeps its `items`.
    counted.past_bound.add(MIRROR)
    rows, _ = await source_reads_as.preview("acme", ["support"], view=VIEW)
    [targets] = [src["targets"] for src in rows[0]["sources"]]
    assert targets[0] == {"target": "group:support", "items": None}
    assert targets[1] == {
        "target": "user:ann@example.com",
        "items": 0,
        "refused": "reads_as_person",
    }
