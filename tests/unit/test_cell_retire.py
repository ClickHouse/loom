"""`loom cell retire` (server/cli/cell_retire.py) and the router's rule on the row
(`directory.retire_refusal`): a cell leaves service only once it is a serving later cell,
closed, holding no org, and its stores keep nothing of any org it held."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.cli import cell_control, cell_retire
from server.core import cell
from server.router import directory

ROUTER = httpx.URL("http://router.example.test")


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
            "names org(s) acme: run `loom cell update --cell c2 --config`",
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
        ("objects", ["gone", "away"]),
    ]


@pytest.mark.parametrize(
    "key,value,why",
    [
        ("elsewhere", ["'gone' (c3)"], "placed elsewhere: 'gone' \\(c3\\)"),
        ("deleted", {"gone": ["loom.memory"]}, "'gone' in loom.memory.*deletion job"),
        ("moved", {"away": ["postgres loom.namespaces"]}, "'away' in postgres.*move remove"),
        ("objects", ["docs/gone/ (3)"], "in the bucket: docs/gone/ \\(3\\)"),
    ],
)
async def test_anything_left_of_an_org_refuses_naming_it(
    stores: dict[str, Any], key: str, value: Any, why: str
) -> None:
    stores[key] = value
    with pytest.raises(cell_control.Refused, match=why):
        await cell_retire.census(_Conn(_TENANCY), object(), ROUTER, "c2")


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
