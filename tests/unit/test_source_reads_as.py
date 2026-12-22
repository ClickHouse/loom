"""The sources that map a bot's identity labels, as the bots listing shows them
(`server/knowledge/app/source_reads_as.py`): one statement per org that leaves out, in
the statement, every namespace hidden from the reader and every collection it cannot read,
so none of them is named or decides whether the listing holds every mapping; a hidden
list longer than one form field is bound in several parameters; each source by namespace
and name under the labels it maps, in the bot's order; no label reads nothing. Under the
Postgres authority the registry answers the same rows."""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth.org_view import OrgWideView
from server.core import pg
from server.core.ch_params import FIELD_BYTES
from server.core.principals import COLLECTION_PREFIX
from server.identity.app.bot_view import cut_of
from server.knowledge.app import source_reads_as
from server.knowledge.app.source_reads_as import READS_AS_SOURCES_MAX, MappedSources
from server.knowledge.store import pg_sources
from server.knowledge.store import sources as sources_store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

COLLECTION = f"{COLLECTION_PREFIX}research"
VIEW = OrgWideView(hidden=frozenset({"vault"}), readable=frozenset({COLLECTION}))
CUT = cut_of(VIEW)._asdict()
NO_CUT = cut_of(None)._asdict()


def _row(ns: str, name: str, *labels: str) -> dict[str, Any]:
    return {"namespace": ns, "name": name, "labels": list(labels)}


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
        return [{"namespace": "team", "name": "wiki", "options_json": json.dumps(options)}]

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
    ("options", "labels"),
    [
        ('{"reads_as": {"support": ["user:a@example.com"]}}', ("support",)),
        ('{"reads_as": ["support"]}', ()),
        ("not json", ()),
        ("", ()),
    ],
)
def test_the_postgres_labels_are_the_keys_of_a_stored_mapping(
    options: str, labels: tuple[str, ...]
) -> None:
    assert pg_sources._mapped_labels(options) == labels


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
        source("vault", "secret", mapping),
        source(COLLECTION, "notes", mapping),
        source(f"{COLLECTION_PREFIX}other", "hidden", mapping),
        source("team", "gone", mapping, active=0),
        source("team", "leaving", mapping, deleting=1),
        source("team", "plain", '{"discover_org_wide": true}'),
        source("team", "broken", "{not json"),
    )
    rows = await sources_store.reads_as_rows("acme", ["support"], **CUT, limit=10, ch=ch)
    assert rows == [(COLLECTION, "notes", ("support",)), ("team", "wiki", ("support",))]
