"""A labelled typed record against a real ClickHouse through the real routes in this
process (docs/architecture/labels.md#reading-a-shadow): `memory.record.query` and
`memory.record.history` serve it only to a caller who reads every namespace of its label,
and under an audience only when the audience reads them too, counting under
`withheld.label` what the audience withheld, so no labelled record is left out of an
answer unannounced.

Namespace `t` holds record `a`, and its derived shadow record `b`, labelled `[r]`. Ada and
dee read `t` and `r`; cy reads `t` alone. Ada is served both records, and for dee too;
for cy she is served `a`, with `b` counted. Cy is served `a`, for dee or not, with no
count of what she does not read. A history of `b` read for cy serves none of its versions
and counts each.

Seeds the labelled record and its label set straight to the store: an op stores a record in
the shadow only from a run's reads. Skips under the Postgres authority, whose label sets
the seed does not reach.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
import pytest_asyncio

from server.core import pg
from server.core.naming import shadow_of
from server.memory.store import label_sets
from tests.integration._delegation import add_grant, add_namespace
from tests.integration._resources import unique_org
from tests.integration._working import person
from tests.integration._working import served as served  # the fixture

pytestmark = pytest.mark.asyncio

SCHEMA = {
    "name": "plan_owner",
    "fields": [{"name": "owner", "type": "string", "required": True}],
    "created_by": "label-audience-test",
}
LABEL_SET = 7


@pytest_asyncio.fixture
async def world(served: tuple[Any, httpx.AsyncClient], mint_test_token: Any) -> dict[str, Any]:
    """The org, its people, and `t`'s records: `a`, and `b` in the shadow labelled `[r]`."""
    if pg.enabled():
        pytest.skip("the seed writes the label set to ClickHouse")
    ch, client = served
    org, tag = unique_org("label-records"), uuid.uuid4().hex[:6]
    people = {p: f"{p}-{tag}" for p in ("ada", "cy", "dee")}
    t, scratch, r = f"plans-{tag}", f"scratch-{tag}", f"ref-{tag}"
    for handle in people.values():
        await person(ch, org, handle)
    for ns in (t, scratch, r):
        await add_namespace(ch, org, ns, classification="standard")
    for handle in people.values():
        await add_grant(ch, org, t, handle, "viewer")
    for handle in (people["ada"], people["dee"]):
        await add_grant(ch, org, r, handle, "viewer")
    w = {"client": client, "org": org, "t": t, "r": r, "mint": mint_test_token, **people}
    # The set before any write: a read of `t` keeps its shadow's label sets in this process.
    await label_sets.insert_set(org, shadow_of(t), LABEL_SET, [f"{r}#0"], actor="sa:ops", held=None)
    for ns, key in ((t, "a"), (scratch, "b")):
        # A bot of its own for each: one that also read the other namespace would have to
        # name it as an input.
        admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject=f"sa:{key}")
        await _ok(w, admin, "memory_schema.register", {"namespace": ns, **SCHEMA})
        record = {"namespace": ns, "agent": "desk", "memory_key": key, "schema_name": "plan_owner"}
        # A bot's record from outside Loom, which its write declares.
        values = {"fields": {"owner": {"value": key}}, "labels": []}
        await _ok(w, admin, "memory.record.write", {**record, **values})
    # The filter sits in a subquery: beside the REPLACE, `namespace` would name its alias.
    await ch.execute(
        "INSERT INTO loom.memory_records SELECT * REPLACE ({shadow:String} AS namespace,"
        " [{entry:String}] AS input_namespaces, {set:UInt64} AS label_set_id)"
        " FROM (SELECT * FROM loom.memory_records FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String})",
        {"shadow": shadow_of(t), "entry": f"{r}#0", "set": LABEL_SET, "org": org, "ns": scratch},
    )
    return w


async def _ok(w: dict[str, Any], token: str, op: str, body: dict[str, Any]) -> Any:
    sent = {"Authorization": f"Bearer {token}"}
    r = await w["client"].post(f"/v1/{op}", json={"org": w["org"], **body}, headers=sent)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return r.json()


def _headers(w: dict[str, Any], who: str, audience: str) -> dict[str, str]:
    """`who`'s own token, reading for `audience` when given."""
    # A sign-in claims the namespaces the person holds.
    held = [w["t"], w["r"]] if who in ("ada", "dee") else [w["t"]]
    token = w["mint"](
        org=w["org"], namespaces=held, roles=["viewer"], subject=w[who], is_service_account=False
    )
    headers = {"Authorization": f"Bearer {token}"}
    if audience:
        headers["X-Loom-Audience"] = f"user:{w[audience]}"
    return headers


async def _query(w: dict[str, Any], who: str, audience: str = "") -> httpx.Response:
    """`who`'s own query of `t`'s records, under `audience` when given."""
    body = {"org": w["org"], "namespace": w["t"], "schema_name": "plan_owner"}
    client: httpx.AsyncClient = w["client"]
    return await client.post(
        "/v1/memory.record.query", json=body, headers=_headers(w, who, audience)
    )


async def _history(w: dict[str, Any], who: str, key: str, audience: str = "") -> httpx.Response:
    """`who`'s own history of the record at `key`, under `audience` when given."""
    found = await _query(w, "ada")
    (record_id,) = [r["record_id"] for r in found.json()["rows"] if r["memory_key"] == key]
    body = {"org": w["org"], "namespace": w["t"], "record_id": record_id}
    client: httpx.AsyncClient = w["client"]
    return await client.post(
        "/v1/memory.record.history", json=body, headers=_headers(w, who, audience)
    )


def _served(answer: httpx.Response) -> tuple[set[str], dict[str, Any]]:
    """The keys an answer serves and its coverage without the `summary` sentence."""
    assert answer.status_code == 200, answer.text[:400]
    out = answer.json()
    coverage = {k: v for k, v in out["coverage"].items() if k != "summary"}
    return {row["memory_key"] for row in out["rows"]}, coverage


def _coverage(hits: int, label: int = 0) -> dict[str, Any]:
    """The coverage of a record read whose one leg served `hits` rows and counted `label`
    rows the audience withheld for their label."""
    return {
        "complete": not label,
        "legs": [{"leg": "memory", "state": "searched", "hits": hits}],
        "sources": [],
        "withheld": {"label": label} if label else {},
        "trimmed": {},
    }


async def test_a_labelled_record_is_served_only_to_a_caller_who_reads_its_label(
    world: dict[str, Any],
) -> None:
    assert _served(await _query(world, "ada")) == ({"a", "b"}, _coverage(2))
    # Cy does not read `r`: `b` is no record of hers, and nothing counts it, neither the
    # leg's hits nor a withheld count.
    assert _served(await _query(world, "cy")) == ({"a"}, _coverage(1))


@pytest.mark.parametrize(
    "who, audience, keys, label",
    [("ada", "dee", {"a", "b"}, 0), ("ada", "cy", {"a"}, 1), ("cy", "dee", {"a"}, 0)],
    ids=["audience-reads-the-label", "audience-withholds-it", "caller-does-not-read-it"],
)
async def test_a_record_query_for_an_audience_serves_what_both_read_and_counts_the_rest(
    world: dict[str, Any], who: str, audience: str, keys: set[str], label: int
) -> None:
    assert _served(await _query(world, who, audience)) == (keys, _coverage(len(keys), label))


async def test_a_record_history_for_an_audience_serves_no_version_it_withheld(
    world: dict[str, Any],
) -> None:
    """A history for an audience serves the versions both read, and counts under `label`
    each version the audience withheld; a version its caller does not read is counted
    nowhere."""
    whole = {key: len((await _history(world, "ada", key)).json()["rows"]) for key in "ab"}
    assert whole["a"] and whole["b"]
    for audience, b, label in (("dee", {"b"}, 0), ("cy", set(), whole["b"])):
        answer = await _history(world, "ada", "b", audience)
        assert _served(answer) == (b, _coverage(whole["b"] - label, label)), audience
    assert _served(await _history(world, "ada", "a", "cy")) == ({"a"}, _coverage(whole["a"]))
    # Cy reads no version of `b`, for an audience or not, and counts none.
    assert _served(await _history(world, "cy", "b", "dee")) == (set(), _coverage(0))
