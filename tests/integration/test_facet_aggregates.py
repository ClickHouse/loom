"""`knowledge.query` over a facets dataset against a ClickHouse server, through the profile,
sync write and query calls in this process: groups by a keyword and a datetime's month
count each item once per value and take an exact p95; an overall plan filtered by a range
or by a missing value counts every item that passes; the receipt's statement, run again
with its parameters, answers the same rows, and its coverage and item count say how many
items hold each field; `sources` and `kinds` narrow the rows, the coverage and the item
count to the items of those sources; another namespace's sources and items never reach
the answer; and a mirrored copy is a row only for a reader whose access plan admits its
list, the other reader's answer the same as before the copy existed.

A defect these fail on: a stored revision counted twice, a group that drops an item's
second value, a quantile or bucket ClickHouse computes otherwise than the unit tests'
clickhouse-local runs, a receipt whose parameters do not reproduce the rows, a type
conflict read from another namespace's sources, a source or kind the plan names that
leaves another source's items in, and an unreadable copy that moves a count. The plan
checks and statement shapes are the unit tests' (`test_facet_query.py`,
`test_facet_query_sql.py`). Skips without LOOM_CH_HOST."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest

from server.auth.context import current_auth_var, set_current_auth
from server.auth.jwt import AuthInfo
from server.knowledge.api.models_query import KnowledgeQueryInput, KnowledgeQueryOutput
from server.knowledge.app import (
    coverage_sources,
    item_links_read,
    item_links_write,
    links_expand,
    query,
    source_profile,
    source_sync,
)
from server.knowledge.domain.source_profile import SourceProfile
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import facet_query as facet_query_store
from server.knowledge.store import sources as sources_store
from server.memory.domain.provenance import pipeline_actor
from server.operations.base import Role
from server.settings import settings
from tests.integration._in_process import drain, stores
from tests.integration._resources import unique_org
from tests.integration._sources import seed_source

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "eng"
NAME = "tickets"


def _facet(field: str, value_type: str) -> dict[str, Any]:
    return {
        "id": field,
        "field": field,
        "type": value_type,
        "rule": {"kind": "field", "path": field},
    }


PROFILE = SourceProfile.model_validate(
    {
        "facets": [
            _facet("component", "keyword"),
            _facet("points", "number"),
            _facet("opened", "datetime"),
        ]
    }
)
BASE = "https://tracker.example.com/acme/"
# (item, its component values, its points or None, when it was opened)
ITEMS: list[tuple[str, list[str], int | None, str]] = [
    ("1", ["A"], 3, "2026-01-05T10:00:00Z"),
    ("2", ["A", "B"], 8, "2026-01-20T10:00:00Z"),
    ("3", ["B"], 5, "2026-02-01T00:00:00Z"),
    ("4", [], None, "2026-03-01T00:00:00Z"),
    ("5", ["A"], 13, "2026-02-14T00:00:00Z"),
]


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every live replica runs the link writers and reads the link tables."""

    async def opened(*_: Any) -> bool:
        return True

    monkeypatch.setattr(item_links_write, "links_open", opened)
    monkeypatch.setattr(item_links_write, "may_hold_rows", opened)
    monkeypatch.setattr(item_links_read, "fleet_at_cached", opened)
    monkeypatch.setattr(links_expand, "fleet_at_cached", opened)
    coverage_sources.reset()
    yield
    coverage_sources.reset()


async def _as[T](
    org: str, call: Callable[[], Awaitable[T]], role: Role = Role.VIEWER, ns: str = NS
) -> T:
    """`call()` awaited as a service account of `org` with `role` in `ns`."""
    caller = AuthInfo(
        subject="ops@example.com", org=org, namespaces=(ns,), roles=(role,), is_service_account=True
    )
    token = current_auth_var.set(caller)
    try:
        return await call()
    finally:
        current_auth_var.reset(token)


async def _source(
    ch_client: Any,
    org: str,
    ns: str,
    profile: SourceProfile,
    items: list[dict[str, Any]],
    *,
    name: str = NAME,
    kind: str = "gdrive",
) -> None:
    """The source `name` of `ns`, of `kind`, with `profile` applied and each of `items`
    (its `id` and its metadata) synced."""
    seed_source(ch_client, org, ns, name, kind=kind)
    src = await sources_store.get_source(org, ns, name)
    assert src is not None
    await _as(org, lambda: source_profile.apply(src, profile), Role.ADMIN, ns)
    for i, item in enumerate(items):
        meta = {k: v for k, v in item.items() if k != "id"}
        with pipeline_actor(SYNC_WORKER_ACTOR):
            assert await source_sync.write_document(
                src,
                {"id": item["id"], "name": f"Ticket {item['id']}", "modifiedTime": _now(i)},
                BASE + ns + "/" + item["id"],
                f"Checkout ticket {item['id']}, revision {i}.",
                ingested_format="",
                extra_metadata=meta,
            )


async def _world(ch_client: Any, org: str) -> None:
    """Every item of ITEMS synced to NS, the first twice, so one item holds two stored
    revisions."""
    items = []
    for item, component, points, opened in [ITEMS[0], *ITEMS]:
        meta: dict[str, Any] = {"id": item, "opened": opened}
        if component:
            meta["component"] = component
        if points is not None:
            meta["points"] = points
        items.append(meta)
    await _source(ch_client, org, NS, PROFILE, items)
    await drain()


def _now(i: int) -> str:
    return datetime.now(UTC).replace(microsecond=0, second=i % 60).isoformat()


def _col(column: str) -> dict[str, Any]:
    return {"column": {"column": column}}


def _input(
    org: str,
    fields: list[str],
    *,
    sources: list[str] | None = None,
    kinds: list[str] | None = None,
    **plan: Any,
) -> KnowledgeQueryInput:
    dataset = {"kind": "facets", "fields": fields, "sources": sources, "kinds": kinds}
    return KnowledgeQueryInput.model_validate(
        {"org": org, "namespace": NS, "datasets": [dataset], **plan}
    )


async def _query(org: str, fields: list[str], **plan: Any) -> dict[str, Any]:
    out = await _as(org, lambda: query.handle_knowledge_query(_input(org, fields, **plan)))
    return out.model_dump()


def _utc(v: Any) -> Any:
    """A datetime as a naive UTC instant, so the client's choice of zone is not compared."""
    if isinstance(v, datetime) and v.tzinfo is not None:
        return v.astimezone(UTC).replace(tzinfo=None)
    return v


def _typed(sql: str, params: dict[str, str]) -> dict[str, Any]:
    """A receipt's parameters as the statement's placeholders type them: an array or
    tuple from its JSON text, a number from its digits, any other as the text the server
    parses."""
    types = dict(re.findall(r"\{(\w+):([^}]+)\}", sql))
    return {
        name: _cast(types.get(name, "String"), json.loads(text) if text.startswith("[") else text)
        for name, text in params.items()
    }


def _cast(kind: str, v: Any) -> Any:
    if kind.startswith("Array("):
        return [_cast(kind[6:-1], x) for x in v]
    if kind.startswith("Tuple("):
        return tuple(_cast(k, x) for k, x in zip(_parts(kind[6:-1]), v, strict=True))
    if kind.startswith(("UInt", "Int")):
        return int(v)
    if kind.startswith("Float"):
        return float(v)
    return v


def _parts(kinds: str) -> list[str]:
    """The types of a tuple's elements, split at its top-level commas."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(kinds):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            parts.append(kinds[start:i].strip())
            start = i + 1
    return [*parts, kinds[start:].strip()]


async def test_document_count_reads_only_current_readable_items_without_analysis(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "ch_analysis_enabled", False)
    org = unique_org("document-count")

    async def count(*where: dict[str, Any]) -> int:
        request = KnowledgeQueryInput.model_validate(
            {
                "org": org,
                "namespace": NS,
                "datasets": [{"kind": "documents"}],
                "aggregates": [{"fn": "count", "name": "tickets"}],
                "where": list(where),
            }
        )
        out = await _as(org, lambda: query.handle_knowledge_query(request))
        assert out.complete and out.rows == [[out.receipt.items]]
        assert out.receipt.items is not None
        return out.receipt.items

    async with stores():
        await _world(ch_client, org)
        await _source(ch_client, org, "other", PROFILE, [{"id": "6"}])
        await drain()
        text = {**_col("text"), "op": "contains", "value": "cHeCkOuT"}
        prefix = {**_col("source_uri"), "op": "starts_with", "value": BASE + NS + "/1"}
        assert await count() == len(ITEMS)
        assert await count(text, prefix) == 1
        assert await count({**text, "value": "revision 0."}) == 0


async def test_groups_count_each_item_per_value_with_an_exact_quantile(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("facet-aggregate")
    plan = {
        "group_by": [_col("component"), {**_col("opened"), "bucket": "month", "name": "month"}],
        "aggregates": [
            {"fn": "count", "name": "items"},
            {"fn": "p95", **_col("points"), "name": "p95"},
        ],
    }
    async with stores():
        await _world(ch_client, org)
        out = await _query(org, ["component", "opened", "points"], **plan)
        receipt = out["receipt"]
        again = await facet_query_store.run(
            receipt["sql"], _typed(receipt["sql"], receipt["params"]), mirrors=False
        )
    assert [c["name"] for c in out["columns"]] == ["component", "month", "items", "p95"]
    assert [c["type"] for c in out["columns"]] == ["string", "date", "number", "number"]
    # Item 2 counts under A and under B; item 1, written twice, once.
    assert out["rows"] == [
        ["A", date(2026, 1, 1), 2, pytest.approx(7.75)],
        ["A", date(2026, 2, 1), 1, pytest.approx(13.0)],
        ["B", date(2026, 1, 1), 1, pytest.approx(8.0)],
        ["B", date(2026, 2, 1), 1, pytest.approx(5.0)],
    ]
    # SparseEnvelope omits a false truncated flag on the wire.
    result = KnowledgeQueryOutput.model_validate(out)
    assert result.complete is True and result.truncated is False
    assert receipt["snapshots"] == []
    assert org not in receipt["sql"] and "component" not in receipt["sql"]  # bound, not spliced
    assert receipt["coverage"] == {"component": 0.8, "opened": 1.0, "points": 0.8}
    assert receipt["items"] == 5
    assert [[r[f"c{i}"] for i in range(4)] for r in again] == out["rows"]


async def test_an_overall_plan_counts_every_item_its_filters_keep(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("facet-overall")
    measured = [
        {"fn": "count", "name": "items"},
        {"fn": "avg", **_col("points"), "name": "mean"},
        {"fn": "p50", **_col("points"), "name": "median"},
        {"fn": "min", **_col("opened"), "name": "first"},
        {"fn": "max", **_col("opened"), "name": "last"},
    ]
    async with stores():
        await _world(ch_client, org)
        ranged = await _query(
            org,
            ["points", "opened"],
            where=[{**_col("points"), "op": "ge", "value": 5}],
            aggregates=measured,
        )
        missing = await _query(
            org,
            ["points"],
            where=[{**_col("points"), "op": "is_null"}],
            aggregates=[
                {"fn": "count", "name": "items"},
                {"fn": "sum", **_col("points"), "name": "total"},
            ],
        )
    ((items, mean, median, first, last),) = ranged["rows"]
    assert (items, median) == (3, pytest.approx(8.0))
    assert mean == pytest.approx(26 / 3)
    assert (_utc(first), _utc(last)) == (datetime(2026, 1, 20, 10), datetime(2026, 2, 14))
    assert ranged["receipt"]["items"] == 3
    # The item without points is counted; its sum over no value is null.
    assert missing["rows"] == [[1, None]]
    assert missing["receipt"]["coverage"] == {"points": 0.0}


async def test_another_namespace_never_reaches_the_answer(ch_client: Any, gate_open: None) -> None:
    org = unique_org("facet-isolated")
    # The other namespace declares points as a keyword: no type conflict in NS, since only
    # the addressed namespace's sources are read.
    other = SourceProfile.model_validate(
        {"facets": [_facet("component", "keyword"), _facet("points", "keyword")]}
    )
    async with stores():
        await _world(ch_client, org)
        await _source(
            ch_client, org, "ops", other, [{"id": "9", "component": "Z", "points": "high"}]
        )
        await drain()
        out = await _query(
            org,
            ["component", "points"],
            group_by=[_col("component")],
            aggregates=[
                {"fn": "count", "name": "items"},
                {"fn": "max", **_col("points"), "name": "most"},
            ],
        )
    assert out["rows"] == [["A", 3, pytest.approx(13.0)], ["B", 2, pytest.approx(8.0)]]
    assert out["receipt"]["items"] == 5


async def test_sources_and_kinds_narrow_the_rows_to_their_items(
    ch_client: Any, gate_open: None
) -> None:
    org = unique_org("facet-narrowed")
    plan = {"group_by": [_col("component")], "aggregates": [{"fn": "count", "name": "items"}]}
    async with stores():
        await _world(ch_client, org)
        # A second source of NS, of another kind, whose one item holds component C.
        crash = {"id": "7", "component": "C", "opened": "2026-04-01T00:00:00Z"}
        await _source(ch_client, org, NS, PROFILE, [crash], name="crashes", kind="notion")
        await drain()
        # The namespace's sources as they are now, not as a read during the writes kept them.
        coverage_sources.reset()
        every = await _query(org, ["component"], **plan)
        named = await _query(org, ["component"], sources=["crashes"], **plan)
        of_kind = await _query(org, ["component"], kinds=["notion"], **plan)
        other_kind = await _query(org, ["component"], kinds=["gdrive"], **plan)
        both = await _query(org, ["component"], sources=[NAME], kinds=["gdrive"], **plan)

    def answer(out: dict[str, Any]) -> tuple[Any, ...]:
        return out["rows"], out["receipt"]["items"], out["receipt"]["coverage"]

    assert answer(every) == ([["A", 3], ["B", 2], ["C", 1]], 6, {"component": round(5 / 6, 4)})
    # The crash item alone, by its source's name or by its kind.
    assert answer(named) == answer(of_kind) == ([["C", 1]], 1, {"component": 1.0})
    # The tickets alone: item 4, which holds no component, is still read.
    assert answer(other_kind) == answer(both) == ([["A", 3], ["B", 2]], 5, {"component": 0.8})


async def _mirror_reader_query(org: str, subject: str, *, prefix: str = "") -> dict[str, Any]:
    """A count as `subject`, in a task of its own with its own request bag, as the
    transport runs one, so the read of the mirror is marked for this request alone."""
    from server.core import request_work

    async def call() -> dict[str, Any]:
        set_current_auth(
            AuthInfo(
                subject=subject,
                org=org,
                namespaces=(NS,),
                roles=(Role.VIEWER,),
                is_service_account=False,
                session_id=str(uuid.uuid4()),
            )
        )
        filters = (
            {
                "datasets": [{"kind": "documents"}],
                "where": [
                    {**_col("text"), "op": "contains", "value": "mirrored"},
                    {**_col("source_uri"), "op": "starts_with", "value": prefix},
                ],
            }
            if prefix
            else {"group_by": [_col("component")]}
        )
        request = _input(
            org, ["component"], aggregates=[{"fn": "count", "name": "items"}], **filters
        )
        with request_work.bind(request_work.RequestWork()):
            out = await query.handle_knowledge_query(request)
        return out.model_dump()

    return await asyncio.create_task(call())


async def test_a_mirrored_copy_is_a_row_for_a_reader_its_list_admits(
    ch_client: Any, gate_open: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import get_client
    from server.knowledge.domain.access_list import AccessList
    from tests.integration import _mirrored_copy

    # A mirrored copy is served where the server requires auth.
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    org = unique_org("facet-aggregate-mirror")
    async with stores():
        await _world(ch_client, org)
        before = await _mirror_reader_query(org, "someone-else")
        copy = await _mirrored_copy.install(
            org, NS, "Checkout ticket mirrored.", AccessList(owner="source-owner")
        )
        await get_client().insert(
            "loom.document_facets",
            [
                {
                    "org": org,
                    "namespace": copy.mirror,
                    "field": "component",
                    "value": "C",
                    "source_uri": copy.uri,
                    "value_type": "keyword",
                    "version": 1,
                }
            ],
        )
        owner = await _mirror_reader_query(org, "source-owner")
        other = await _mirror_reader_query(org, "someone-else")
        matched = await _mirror_reader_query(org, "source-owner", prefix=copy.public_uri)
        withheld = await _mirror_reader_query(org, "someone-else", prefix=copy.public_uri)
        suffix = await _mirror_reader_query(org, "source-owner", prefix=copy.public_uri + "#")
    assert matched["rows"] == [[1]] and withheld["rows"] == [[0]]
    assert suffix["rows"] == [[0]]
    assert owner["rows"] == [["A", 3], ["B", 2], ["C", 1]]
    assert owner["receipt"]["items"] == 6
    assert owner["receipt"]["coverage"] == {"component": round(5 / 6, 4)}
    # The copy the other reader cannot read moves no row, share or count.
    for key in ("rows", "complete", "incomplete"):
        assert other[key] == before[key]
    for key in ("coverage", "items"):
        assert other["receipt"][key] == before["receipt"][key]
    assert other["rows"] == [["A", 3], ["B", 2]]
