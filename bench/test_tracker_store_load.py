"""bench/tracker_store_load.py: a 1,000-item load on clickhouse-local, its parts written
before the binding's document columns exist, read back as a binding reads them; and a
measure run against a fake server, its verdicts and its query-log reads. No server, no
spend."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from bench import tracker_store_load as tsl
from server.knowledge.domain.addresses import key
from server.tracker.domain import store_loom
from server.tracker.domain.item_ids import item_id
from server.tracker.domain.scope import ReadScope
from tests.unit import clickhouse_local, item_link_rows

ITEMS = 1000
MIGRATION = "398_tracker_loom_store.sql"


class _Rows:
    def __init__(self, rows: list[list[Any]]) -> None:
        self.result_rows = rows


class _LocalCH:
    """The harness's client over clickhouse-local, its database kept under `path`: the
    tables a binding reads, the documents as a build before the binding's migration
    writes them."""

    def __init__(self, path: Path) -> None:
        self.path = path
        item_link_rows.kept(
            path,
            clickhouse_local.ddl("documents"),
            "ALTER TABLE loom.documents DROP COLUMN host_document_id, DROP COLUMN host_created_at",
            clickhouse_local.ddl("qa_sources"),
        )

    def command(self, sql: str, settings: dict[str, Any] | None = None) -> None:
        clickhouse_local.run([sql], "SELECT 1", path=self.path)

    def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Rows:
        rows = clickhouse_local.run([], sql, parameters, path=self.path)
        return _Rows([list(r.values()) for r in rows])


def _scope(spec: store_loom.StoreSpec) -> ReadScope:
    prefixes = {
        f: store_loom.address_prefixes(fs.address, tsl.containers()) for f, fs in spec.kinds.items()
    }
    return ReadScope(
        digest="bench",
        namespaces=tsl.NAMESPACES,
        label_sql="namespace IN {lgs_g0:Array(String)}",
        prefixes=prefixes,
        params={
            "lg_org": tsl.ORG,
            "lg_ns_all": list(tsl.NAMESPACES),
            "lg_restricted": [],
            "lg_strong_extractors": [],
            "lgs_g0": list(tsl.NAMESPACES),
            **store_loom.read_params(spec, prefixes),
        },
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs clickhouse-local")
def test_a_small_load_reads_back_as_the_binding_reads_it(tmp_path: Path) -> None:
    ch = _LocalCH(tmp_path / "ch")
    args = argparse.Namespace(env="", items=ITEMS, links=-1, aliases=20, batch=400)
    counts = tsl.load_ch(args, ch)
    assert counts == {"documents": ITEMS, "facets": 3 * ITEMS, "links": 2 * ITEMS, "aliases": 20}
    for sql in clickhouse_local.migration(MIGRATION):  # after the load, no OPTIMIZE
        ch.command(sql)
    tables = {
        t: ch.query(f"SELECT count() FROM loom.{t}").result_rows[0][0]
        for t in ("documents", "document_facets", "item_links", "address_aliases")
    }
    assert tables == {
        "documents": ITEMS,
        "document_facets": 3 * ITEMS,
        "item_links": 2 * ITEMS,
        "address_aliases": 20,
    }
    # a link's keys are the addresses' own, as Loom keys them
    link = ch.query("SELECT from_address, from_key FROM loom.item_links LIMIT 1").result_rows[0]
    assert link[1] == key(tsl.ORG, link[0])
    # the binding's projection reads the items with their host ids, numbers and facets
    spec = store_loom.parse_spec(json.dumps(tsl.binding_body()["store_spec"]))
    assert spec is not None
    scope = _scope(spec)

    def read(statement: str) -> list[dict[str, Any]]:
        sql, extra = store_loom.rewrite(statement, spec, scope)
        return clickhouse_local.run([], sql, {**extra, **scope.params}, path=ch.path)

    rows = read("SELECT id, source_id, title FROM loom_store.github_issues")
    assert len(rows) == ITEMS * tsl.ISSUES_PER_TEN // 10
    first = next(r for r in rows if r["source_id"] == "acme/repo-00#1")
    assert first["id"] == str(item_id("issue", "I_0"))
    assert not first["title"].startswith("#")
    # item 7 is the first change request, and open: only an even one is merged
    (change,) = read(
        "SELECT id, state, is_merged FROM loom_store.github_prs WHERE source_id = 'acme/repo-07#1'"
    )
    assert change == {"id": str(item_id("change", "PR_7")), "state": "open", "is_merged": 0}
    releases = read(
        "SELECT count() AS n FROM loom_store.release_items WHERE release_version = '1.3'"
    )
    assert releases[0]["n"] == 3  # items 3, 403 and 803


def test_measure_binds_once_and_judges_each_op_against_its_budget(tmp_path: Path) -> None:
    from server.settings.catalog import OP_BUDGETS_P99_MS

    sent: list[tuple[str, dict[str, Any]]] = []
    refused: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.append((request.url.path, body))
        if request.url.path == "/v1/tracker.source.add":
            return httpx.Response(200, json={"name": tsl.BINDING})
        if request.url.path == "/v1/tracker.release" and len(refused) == 0:
            refused.append(body)
            return httpx.Response(503, json={"detail": {"code": "TRACKER_UNAVAILABLE"}})
        return httpx.Response(200, json={})

    class _CH:
        def command(self, sql: str, **_: Any) -> None:
            return None

        def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Rows:
            if "FROM loom.documents" in sql:
                return _Rows([[ITEMS]])
            return _Rows([["items_issues", 4, 400, 120], ["", 2, 10, 5]])

    http = httpx.Client(base_url="http://bench", transport=httpx.MockTransport(answer))
    args = argparse.Namespace(
        env="",
        base_url="http://bench",
        token="",
        ops=",".join(tsl.OPS),
        calls=20,
        concurrency=2,
        timeout=5.0,
        seed=1,
        out=str(tmp_path / "out.json"),
    )
    result = tsl.measure(args, http, _CH())
    assert [p for p, _ in sent].count("/v1/tracker.source.add") == 1
    assert sent[0][1] == tsl.binding_body()
    ops = result["ops"]
    assert set(ops) == set(tsl.OPS)
    assert ops["tracker.item"]["n"] == 20 and ops["tracker.item"]["verdict"] == "pass"
    assert ops["tracker.item"]["budget_p99_ms"] == OP_BUDGETS_P99_MS["tracker.item"]
    assert ops["tracker.item"]["clickhouse"] == {
        "statements_per_call": 0.3,
        "read_rows_per_call": 20.5,
        "widest": {"tag": "items_issues", "read_rows": 120},
    }
    # each call's arguments are its own, so no call reads another's cached rows
    items = [tuple(b["numbers"]) for p, b in sent if p == "/v1/tracker.item"]
    assert len(set(items)) == len(items) == 20
    # a refused call withholds its op's verdict
    release = ops["tracker.release"]
    assert release["errors"] == {"503:TRACKER_UNAVAILABLE": 1} and release["verdict"] == "withheld"
    assert json.loads(Path(args.out).read_text())["ops"].keys() == ops.keys()


def test_a_verdict_is_the_p99_against_the_budget() -> None:
    assert tsl.verdict({"n": 3, "p99_ms": 250.0, "errors": {}}, 300) == "pass"
    assert tsl.verdict({"n": 3, "p99_ms": 301.0, "errors": {}}, 300) == "fail"
    assert tsl.verdict({"n": 0, "p99_ms": 0.0, "errors": {}}, 300) == "withheld"
    assert tsl.verdict({"n": 2, "p99_ms": 1.0, "errors": {"503:X": 1}}, 300) == "withheld"


def test_the_harness_refuses_a_store_holding_another_org() -> None:
    class _Other:
        def query(self, sql: str, parameters: Any = None) -> _Rows:
            return _Rows([[3]])

    with pytest.raises(SystemExit, match="3 documents of other orgs"):
        tsl.own_stores(_Other())
