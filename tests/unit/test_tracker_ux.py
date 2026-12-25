"""The register page reads the contract before anyone
connects (`tracker.contract`); a repository card reads how often agents
opened each document (`knowledge.reads`); a maintainer's `code.repos` row
says what its tracker binding is. Every view draft parses."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from server.knowledge.api.models_knowledge import KnowledgeReadsInput
from server.knowledge.app.reads import handle_knowledge_reads
from server.tracker.api.models import TrackerContractInput
from server.tracker.app.sources import handle_tracker_contract
from server.tracker.domain import contract as rc
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run


@pytest.mark.asyncio
async def test_the_contract_is_readable_before_a_connection() -> None:
    out = await handle_tracker_contract(TrackerContractInput(org="acme", database="loom_tracker"))
    tables = {t["table"]: t for t in out.tables}
    assert [t["table"] for t in out.tables if t["required"]] == [
        "github_issues",
        "github_prs",
        "edges",
    ]
    assert "core_incidents" in tables and not tables["core_incidents"]["required"]
    cols = {c["name"]: c for c in tables["github_issues"]["columns"]}
    assert cols["source_id"] == {
        "name": "source_id",
        "family": "String",
        "type": "String",
        "must_map": True,
        "note": "'Org/repo#number' — the repository must be one the tracker lists",
    }
    assert cols["labels"]["type"] == "Array(String)" and not cols["labels"]["must_map"]
    assert cols["triage_bisect_outcome"]["note"].startswith("a triage-bot column")
    # every required column a default would make wrong carries a note
    for t in out.tables:
        for c in t["columns"]:
            if c["must_map"]:
                assert c["note"], (t["table"], c["name"])
    # one blank template per table, naming the database
    assert set(out.templates) == set(tables)
    assert (
        "CREATE OR REPLACE VIEW loom_tracker.edges\nDEFINER = CURRENT_USER SQL SECURITY DEFINER AS"
        in out.templates["edges"]
    )
    # a database name that is not an identifier becomes the placeholder
    bad = await handle_tracker_contract(
        TrackerContractInput(org="acme", database="x; DROP TABLE y")
    )
    assert bad.database == "<database>" and "<database>.edges" in bad.templates["edges"]


def _select_list(sql: str) -> list[str]:
    body = sql.split("\nSELECT\n", 1)[1].rsplit("\nFROM ", 1)[0]
    return [line.split("--", 1)[0].rstrip() for line in body.splitlines()]


def test_every_template_separates_columns_before_the_comment() -> None:
    """A comma after `--` is commented out and the view does not parse."""
    for table, sql in rc.catalogue("db")["templates"].items():
        cols = _select_list(sql)
        assert all(c.endswith(",") for c in cols[:-1]), table
        assert not cols[-1].endswith(","), table


def test_every_template_parses_as_clickhouse_sql() -> None:
    import re
    import shutil
    import subprocess

    fmt = shutil.which("clickhouse-format")
    if not fmt:
        pytest.skip("no clickhouse-format on PATH")
    for table, sql in rc.catalogue("db")["templates"].items():
        r = subprocess.run(
            [fmt, "-n"],
            # every operator-filled placeholder (<your_table>, <from_source_id>, ...)
            input=re.sub(r"<[a-z_]+>", "src.t", sql),
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert r.returncode == 0, (table, r.stderr[:300])


class _Ch:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.calls.append((sql, dict(params or {})))
        return self.rows


@pytest.mark.asyncio
async def test_reads_count_agent_opens_not_the_dashboards(monkeypatch) -> None:
    ch = _Ch(
        [
            {
                "source_uri": "doc://a",
                "reads": 5,
                "agents": 2,
                "last_read_at": "2026-09-24 10:00:00.000",
            }
        ]
    )
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    out = await handle_knowledge_reads(KnowledgeReadsInput(org="acme", namespace="code-kj", days=7))
    assert out.window_days == 7
    assert out.reads == [
        {
            "source_uri": "doc://a",
            "reads": 5,
            "agents": 2,
            "last_read_at": "2026-09-24 10:00:00.000",
        }
    ]
    sql, params = ch.calls[0]
    assert "operation = 'knowledge.get'" in sql
    assert "consumer NOT IN {skip:Array(String)}" in sql
    assert "traffic_class != 'bench'" in sql
    assert params["skip"] == ["loom-ui", "loom-assistant", "loom-cli-inspect"]
    assert params == {**params, "org": "acme", "ns": "code-kj", "days": 7, "uris": []}
    # the ledger's sort key leads with (org, namespace): the read is a key range
    where = sql.rsplit("WHERE", 1)[1]
    assert where.index("org = {org:String}") < where.index("operation")


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_a_later_page_of_a_read_is_no_open_of_its_own() -> None:
    """Fails when a `knowledge.get` call that continues a cut reply, recorded with the
    `reply_offset` its `cut.next` sent, counts as another open of the document, or when a
    call whose `reply_offset` of 0 names no position does not count as one."""
    from server.knowledge.store import documents

    ch = _Ch([])
    await documents.agent_opens("acme", "team", days=7, skip_consumers=[], source_uris=[], ch=ch)
    sql, params = ch.calls[0]
    at = datetime.now(UTC) - timedelta(hours=1)

    def opened(seconds: int, position: str) -> str:
        args = "map('source_uri', 'doc://a'" + (
            f", 'reply_offset', '{position}')" if position else ")"
        )
        return (
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id, "
            "operation, consumer, success, request_id, latency_ms, args) VALUES "
            f"('{at + timedelta(seconds=seconds):%Y-%m-%d %H:%M:%S}', 'acme', 'team', 'a', '-', "
            f"'s', 'knowledge.get', 'user', 1, 'r{seconds}', 1, {args})"
        )

    setup = [
        ddl("agent_events"),
        ddl("agent_events_private"),
        opened(0, ""),
        opened(5, "3"),
        opened(9, "0"),
    ]
    rows = run(setup, sql, params)
    assert [(r["source_uri"], int(r["reads"])) for r in rows] == [("doc://a", 2)]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_a_read_whose_address_was_rewritten_is_counted_under_no_document() -> None:
    """Fails when a `knowledge.get` row whose `source_uri` an erasure rewrote to `<erased>`
    is listed as a document of that name, or when a read that names its document is not
    counted."""
    from server.knowledge.store import documents

    ch = _Ch([])
    await documents.agent_opens("org-a", "team", days=7, skip_consumers=[], source_uris=[], ch=ch)
    sql, params = ch.calls[0]
    at = datetime.now(UTC) - timedelta(hours=1)

    def read(seconds: int, address: str) -> str:
        return (
            "INSERT INTO loom.agent_events (ts, org, namespace, agent, user_id, session_id, "
            "operation, consumer, success, request_id, latency_ms, args) VALUES "
            f"('{at + timedelta(seconds=seconds):%Y-%m-%d %H:%M:%S}', 'org-a', 'team', 'api', "
            f"'-', 's', 'knowledge.get', 'user', 1, 'read-{seconds}', 1, "
            f"map('source_uri', '{address}'))"
        )

    setup = [
        ddl("agent_events"),
        ddl("agent_events_private"),
        read(0, "doc://a"),
        read(5, "<erased>"),
        read(9, "doc://a"),
    ]
    rows = run(setup, sql, params)
    assert [(r["source_uri"], int(r["reads"])) for r in rows] == [("doc://a", 2)]


def test_the_reads_window_is_bounded() -> None:
    with pytest.raises(ValidationError):
        KnowledgeReadsInput(org="a", namespace="b", days=31)
    with pytest.raises(ValidationError):
        KnowledgeReadsInput(org="a", namespace="b", source_uris=["x"] * 201)


@pytest.mark.asyncio
async def test_a_maintainer_row_says_its_binding(monkeypatch) -> None:
    from server.code.app import repos
    from server.tracker.app import binding

    async def refresh(**k):
        return None

    monkeypatch.setattr(binding, "refresh_overrides", refresh)
    binding.reset_overrides_for_tests(
        {("acme", "code-kj"): "tracker-kj,tracker-desk", ("acme", "code-x"): ""}
    )
    try:
        lookup = await repos._bound_trackers()
        assert lookup("acme", "code-kj") == ["tracker-kj", "tracker-desk"]
        assert lookup("acme", "code-x") == [] and lookup("other", "code-kj") == []
    finally:
        binding.reset_overrides_for_tests()


def test_the_binding_field_is_absent_for_a_reader() -> None:
    from server.code.api.models_repos import CodeRepoSummary

    row = CodeRepoSummary(org="a", namespace="code-kj", repo="A/kj", branch="main")
    assert row.bound_trackers is None
