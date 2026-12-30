"""`loom cell retire` (server/cli/cell_retire.py) and the router's rule on the row
(`directory.retire_refusal`): a cell leaves service only once it is a serving later cell,
closed, holding no org, and its stores keep nothing of any org it held. The census's reads
run here over stand-ins for the router, the cell's stores and its bucket; its reads of the
moved and the deleted orgs also run over real stores in
tests/integration/test_cell_retire_census.py."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.cli import cell_control, cell_move, cell_move_remove, cell_retire
from server.cli import cell_move_inventory as inventory
from server.core import cell, ch, ch_names, object_store, pg
from server.erasure.app import org_delete
from server.erasure.store import org_scope
from server.router import directory, moves
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

ROUTER = httpx.URL("http://router.example.test")
NOW = datetime(2026, 1, 5, tzinfo=UTC)


def _row(**over: Any) -> dict[str, Any]:
    return {
        "is_first": False,
        "state": "serving",
        "closed": True,
        "placed": 0,
        "current_fp": cell.as_value({**cell.DEFAULTS}),
        "next_fp": None,
        **over,
    }


@pytest.mark.parametrize(
    "over,why",
    [
        ({"is_first": True}, "first cell"),
        ({"state": "retired"}, "retired already"),
        ({"state": "attaching"}, "`loom cell remove`"),
        ({"closed": False}, "`loom cell limit --cell c2 --closed`"),
        ({"placed": 2}, "counts 2 org(s) placed on it"),
        (
            {"next_fp": cell.as_value({**cell.DEFAULTS, "configured_orgs": ["acme"]})},
            "names org(s) 'acme': run `loom cell update --cell c2 --config`",
        ),
    ],
)
def test_each_refusal_of_the_row_names_what_clears_it(over: dict[str, Any], why: str) -> None:
    assert why in directory.retire_refusal("c2", _row(**over))


def test_a_closed_serving_later_cell_with_no_org_passes_the_row_rule() -> None:
    assert directory.retire_refusal("c2", _row()) == ""


class _Conn:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    async def fetch(self, _sql: str, *_args: Any) -> list[dict[str, Any]]:
        return self.rows


async def test_a_row_of_an_org_in_a_move_refuses() -> None:
    conn = _Conn([{"org": "a", "state": "held"}, {"org": "b", "state": "sealed"}])
    with pytest.raises(cell_control.Refused, match=r"'b' \(sealed\)"):
        await cell_retire.tenancy(conn)
    conn.rows = [{"org": "a", "state": "held"}, {"org": "b", "state": "moved"}]
    assert await cell_retire.tenancy(conn) == (["a"], ["b"])


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What the census reads, each answer settable by a test."""
    found: dict[str, Any] = {"elsewhere": [], "deleted": {}, "moved": {}, "objects": []}
    reads: list[Any] = []

    async def placed_elsewhere(_router: Any, _cell: str, held: list[str]) -> list[str]:
        reads.append(("placed", held))
        return found["elsewhere"]

    async def deleted_rows(orgs: list[str]) -> dict[str, list[str]]:
        reads.append(("deleted", orgs))
        return found["deleted"]

    async def moved_rows(_conn: Any, _ch: Any, orgs: list[str]) -> dict[str, list[str]]:
        reads.append(("moved", orgs))
        return found["moved"]

    async def objects(orgs: list[str]) -> list[str]:
        reads.append(("objects", orgs))
        return found["objects"]

    monkeypatch.setattr(cell_retire, "placed_elsewhere", placed_elsewhere)
    monkeypatch.setattr(cell_retire, "deleted_rows", deleted_rows)
    monkeypatch.setattr(cell_retire, "moved_rows", moved_rows)
    monkeypatch.setattr(cell_retire, "objects", objects)
    found["reads"] = reads
    return found


_TENANCY = [{"org": "gone", "state": "held"}, {"org": "away", "state": "moved"}]


async def test_the_census_reads_each_org_by_how_it_left(stores: dict[str, Any]) -> None:
    counted = await cell_retire.census(_Conn(_TENANCY), object(), ROUTER, "c2")
    assert counted == {"deleted_orgs": 1, "moved_orgs": 1}
    assert stores["reads"] == [
        ("placed", ["gone"]),
        ("deleted", ["gone"]),
        ("moved", ["away"]),
        ("objects", ["gone"]),
        ("objects", ["away"]),
    ]


@pytest.mark.parametrize(
    "key,value,why",
    [
        ("elsewhere", ["'gone' (c3)"], "placed elsewhere: 'gone' \\(c3\\)"),
        ("deleted", {"gone": ["loom.memory"]}, "'gone' in loom.memory.*deletion job"),
        ("moved", {"away": ["postgres loom.namespaces"]}, "'away' in postgres.*move remove"),
        ("objects", ["docs/gone/ (3)"], "in the bucket: docs/gone/ \\(3\\).*deletion job"),
    ],
)
async def test_anything_left_of_an_org_refuses_naming_it(
    stores: dict[str, Any], key: str, value: Any, why: str
) -> None:
    stores[key] = value
    with pytest.raises(cell_control.Refused, match=why):
        await cell_retire.census(_Conn(_TENANCY), object(), ROUTER, "c2")


async def test_a_moved_orgs_objects_refuse_naming_their_deletion_by_hand(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removal deletes no object, and no row names a moved org's objects here, since a move
    refuses an org whose rows name one: the refusal says to delete them, not that removal
    clears them."""

    async def objects(orgs: list[str]) -> list[str]:
        return ["docs/away/ (2)"] if orgs == ["away"] else []

    monkeypatch.setattr(cell_retire, "objects", objects)
    with pytest.raises(cell_control.Refused) as refused:
        await cell_retire.census(_Conn(_TENANCY), object(), ROUTER, "c2")
    said = str(refused.value)
    assert "objects of moved orgs" in said and "docs/away/ (2)" in said
    assert "no row names these: delete them" in said
    assert "loom cell move remove" not in said


# --- The census's reads -------------------------------------------------------------------


async def test_the_placement_read_names_the_cell_and_stays_within_the_routers_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each call carries what the router's `/placed` takes (the cell and at most
    `SETTLED_MAX` orgs); an org the directory places on another cell or on none is
    listed."""
    placed = {"a": "c2", "b": "c3", "c": None, "d": "c2", "e": "c2"}
    bodies: list[dict[str, Any]] = []

    async def call(_self: Any, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        # As `move_routes.placed` checks the body.
        assert (method, path, set(body)) == ("POST", "/placed", {"cell", "orgs"})
        assert len(body["orgs"]) <= moves.SETTLED_MAX
        bodies.append(body)
        return {"orgs": {o: {"cell": placed[o], "left": False} for o in body["orgs"]}}

    monkeypatch.setattr(moves, "SETTLED_MAX", 2)
    monkeypatch.setattr(cell_move.Directory, "call", call)
    assert await cell_retire.placed_elsewhere(ROUTER, "c2", sorted(placed)) == [
        "'b' (c3)",
        "'c' (nowhere)",
    ]
    assert [b["orgs"] for b in bodies] == [["a", "b"], ["c", "d"], ["e"]]
    assert {b["cell"] for b in bodies} == {"c2"}


async def test_deleted_rows_count_each_table_once_a_batch_as_decision_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As the deletion's count step: one statement a table for each batch of orgs, with
    the query condition cache off and under retire's own tag, then each org's Postgres
    batch tables."""
    left = {("loom.agent_events", "b"): 2, ("loom.instance_transfer_orgs", "c"): 1}
    read_as: list[tuple[bool, str]] = []

    def counts(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        read_as.append((ch.decision_reads_var.get(), ch.current_query_tag()))
        table = sql.split(" FROM ", 1)[1].split()[0]
        return [{"org": o, "n": left[(table, o)]} for o in params["orgs"] if (table, o) in left]

    fake = RecordingCH()
    fake.on(
        "FROM system.tables",
        [{"database": ch_names.database(), "name": "agent_events", "engine": "MergeTree"}],
    )
    fake.on("SELECT org, count() AS n FROM", counts)
    fake.install(monkeypatch)

    async def fetch(_sql: str, org: str) -> list[dict[str, Any]]:
        return [{"t": "loom.audit_outbox", "n": 1 if org == "a" else 0}]

    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(org_delete, "ORGS_PER_DELETE", 2)
    assert await cell_retire.deleted_rows(["a", "b", "c"]) == {
        "a": ["pg:loom.audit_outbox"],
        "b": ["loom.agent_events"],
        "c": ["loom.instance_transfer_orgs"],
    }
    counted = fake.statements("SELECT org, count() AS n FROM")
    assert [s.params["orgs"] for s in counted] == [["a", "b"], ["a", "b"], ["c"], ["c"]]
    assert read_as == [(True, cell_retire.TAG)] * len(counted)


async def test_deleted_rows_count_the_batch_logs_by_the_content_id_each_deletion_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority, which every cell runs, the census also lists the batch
    logs, which have no `org` column: they are counted by the content ids the batch's orgs'
    deletions kept, which outlive their directory rows, and not at all for a batch with
    none."""
    decision: list[bool] = []

    def counts(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert org_scope.BATCH_LOGS not in sql  # no `org` column: UNKNOWN_IDENTIFIER
        return [{"org": "b", "n": 2}] if "agent_events" in sql and "b" in params["orgs"] else []

    def logs(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        decision.append(ch.decision_reads_var.get())
        return [{"org_id": i, "n": 4} for i in params["org_ids"]]

    fake = RecordingCH()
    fake.on(
        "FROM system.tables",
        [{"database": ch_names.database(), "name": "agent_events", "engine": "MergeTree"}],
    )
    fake.on("SELECT org, count() AS n FROM", counts)
    fake.on(f"SELECT org_id, count() AS n FROM {org_scope.BATCH_LOGS}", logs)
    fake.install(monkeypatch)

    async def fetch(sql: str, arg: Any) -> list[dict[str, Any]]:
        if "FROM loom.org_deletions" in sql:
            return [{"org": o, "org_id": 9} for o in arg if o == "c"]
        return []

    async def leases(sql: str, prefix: str) -> int:
        assert "FROM loom.leases" in sql and prefix == "content-writer:9:"
        return 0

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(pg, "fetchval", leases)
    monkeypatch.setattr(org_delete, "ORGS_PER_DELETE", 2)
    assert await cell_retire.deleted_rows(["a", "b", "c"]) == {
        "b": ["loom.agent_events"],
        "c": [org_scope.BATCH_LOGS],
    }
    read = fake.statements(f"FROM {org_scope.BATCH_LOGS}")
    assert [s.params["org_ids"] for s in read] == [[9]]
    assert decision == [True]


class _Pg:
    """A cell's Postgres: the `loom` tables with an `org` column, and the orgs each holds."""

    def __init__(self, tables: list[str], rows: set[tuple[str, str]]) -> None:
        self.tables, self.rows = tables, rows
        self.statements: list[str] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.statements.append(sql)
        if "FROM pg_class" in sql:
            return [{"relname": t} for t in self.tables]
        table = sql.split("FROM loom.", 1)[1].split()[0]
        return [{"org": o} for o in args[0] if (table, o) in self.rows]


async def test_moved_rows_read_the_catalog_once_then_each_table_once_a_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moved org's rows in a table removal empties, or in one the move's inventory does
    not name, are found on every replica; nothing else is read again for each org."""
    pg_table = inventory.removed(inventory.POSTGRES)[0]
    ch_table = inventory.removed(inventory.CLICKHOUSE)[0].split(".", 1)[1]
    conn = _Pg([pg_table, "stray_pg"], {(pg_table, "a"), ("stray_pg", "c")})
    held = {(ch_table, "b"), ("stray_ch", "b")}

    def distinct(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        table = ch_table if ch_names.quote(ch_table) in sql else "stray_ch"
        return [{"org": o} for o in params["orgs"] if (table, o) in held]

    fake = RecordingCH()
    db = ch_names.database()
    fake.on(
        "FROM system.columns",
        [{"db": db, "t": ch_table, "q": ""}, {"db": db, "t": "stray_ch", "q": ""}],
    )
    fake.on("SELECT DISTINCT org FROM", distinct)
    monkeypatch.setattr(settings, "ch_cluster", "main")
    monkeypatch.setattr(cell_move_remove, "ORGS_PER_READ", 2)
    unnamed = "(a table the move's inventory does not name)"
    assert await cell_retire.moved_rows(conn, fake, ["a", "b", "c"]) == {
        "a": [f"postgres loom.{pg_table}"],
        "b": [f"clickhouse loom.{ch_table}", f"clickhouse loom.stray_ch {unnamed}"],
        "c": [f"postgres loom.stray_pg {unnamed}"],
    }
    assert sum("FROM pg_class" in sql for sql in conn.statements) == 1
    assert len(fake.statements("FROM system.columns")) == 1
    probes = [sql for sql in conn.statements if "unnest" in sql]
    assert len(probes) == 2 * 2  # two tables, two batches
    reads = fake.statements("SELECT DISTINCT org FROM")
    assert [s.params["orgs"] for s in reads] == [["a", "b"], ["a", "b"], ["c"], ["c"]]
    assert all("clusterAllReplicas('main'" in s.sql for s in reads)


async def test_objects_list_each_orgs_prefixes_and_upload_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "document_s3_bucket", "docs")
    monkeypatch.setattr(settings, "document_s3_prefix", "cells/c2")
    monkeypatch.setattr(pg, "enabled", lambda: True)
    keys = [
        f"cells/c2/gone/ns/{'a' * 64}/report.pdf",
        f"cells/c2-offloads/gone/ns/u/{'d' * 32}",
        f"cells/c2-scip/away/ns/{'b' * 32}/3-{'c' * 32}",
    ]
    listed: list[str] = []

    async def list_page(bucket: str, prefix: str, **_kwargs: Any) -> object_store.Page:
        assert bucket == "docs"
        listed.append(prefix)
        found = [object_store.Listed(k, NOW) for k in keys if k.startswith(prefix)]
        return object_store.Page(found, False, NOW)

    monkeypatch.setattr(object_store, "list_page", list_page)
    assert await cell_retire.objects(["gone", "away", "kept"]) == [
        "cells/c2/gone/ (1)",
        "cells/c2-offloads/gone/ (1)",
        "cells/c2-scip/away/ (1)",
    ]
    assert len(listed) == 3 * 3  # the originals', offloads' and parts' prefixes of each org


@pytest.fixture
def control(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The cell's control claim and the router's calls, recorded in order."""
    calls: list[str] = []
    row = {
        **_row(),
        "placed_orgs": 0,
        "cell": "c2",
        "deployment_id": "dep-c2",
        "mutation_generation": "00000000-0000-0000-0000-000000000001",
    }
    del row["placed"]

    async def run(_what: str, work: Any) -> Any:
        return await work(SimpleNamespace(conn=object()))

    async def request(_url: Any, _name: str, _t: Any, path: str, body: Any = None, **_k: Any):
        calls.append(path or "read")
        return row if not path else {"cell": "c2", "state": "retired"}

    async def claim(_conn: Any, _call: Any, seen: dict[str, Any]) -> dict[str, Any]:
        calls.append("claim")
        return seen

    async def nothing(*_args: Any) -> None:
        return None

    monkeypatch.setattr(cell_control, "run", run)
    monkeypatch.setattr(cell_control, "request", request)
    monkeypatch.setattr(cell_control, "claim", claim)
    monkeypatch.setattr(cell_control, "paired", nothing)
    monkeypatch.setattr(cell_control, "check_lock", nothing)
    monkeypatch.setattr(cell_control, "preconditions", lambda seen: {"expected": "seen"})
    return calls


async def test_the_cell_is_claimed_and_retired_only_after_its_census(
    control: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def counted(*_args: Any) -> dict[str, int]:
        control.append("census")
        return {"deleted_orgs": 0, "moved_orgs": 2}

    monkeypatch.setattr(cell_retire, "census", counted)
    answer = await cell_retire.retire("c2", ROUTER, object())
    assert control == ["read", "census", "claim", "/retire"]
    assert answer == {"cell": "c2", "state": "retired", "deleted_orgs": 0, "moved_orgs": 2}


async def test_a_census_refusal_claims_nothing(
    control: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_args: Any) -> dict[str, int]:
        raise cell_control.refused("rows of orgs it held are left")

    monkeypatch.setattr(cell_retire, "census", refused)
    with pytest.raises(cell_control.Refused, match="are left"):
        await cell_retire.retire("c2", ROUTER, object())
    assert control == ["read"]
