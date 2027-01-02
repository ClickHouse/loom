"""A document or a memory whose removal entry lapsed is hidden from a reader who does not
hold the removed namespace. A document's list, folder listing, deleted listing, by-id
reads, outline, grep and search leave it out, and every statement of theirs over documents
or chunks that is not a keyed head read or a corpus statistic tests `reach_removed`. A
deleted document or memory whose tombstone carries the entry is hidden too, never served
from the version before it. A memory's list, search, assistant retrieval, owner report,
key read, read by id and history leave it out. Each statement of its list, search,
retrieval and report over memory rows tests `reach_removed`, and so does one of its key
read's and its history's; its read by id tests it in the server, on the head the id
resolution fetched. A reader who holds the removed namespace, and an org with no removal
entry, read the plain namespace filter, under which a memory's list, search and retrieval
select the label columns of the rows they serve and test none, and its report names
none; no reader holds an entry that names an erased namespace, and an org whose removal
entries cannot all be read hides every row that carries one, from every reader
(docs/architecture/labels.md). A document set of `insights.query` holds the document for
the reader who holds the removed namespace alone, and a curator's draft that cites the
document is listed to, and decided by, an administrator who holds it alone.
The reads of a conversation turn, a record (now or at a world time), a session brief, a
skill, a report, a working-memory block, a namespace snapshot, the evidence export and the
run manifest leave such a row out too, and their statements over the labelled table test
`reach_removed`; under the plain filter none of those statements names a label column,
but for the reads that select the label columns whatever their scope (the snapshot and
the report queue read whole rows; a working-memory render and the evidence export note
each served row's label for the run's record), which test none. A record whose writer's
memory row takes the entry after the record was written is left out of the record reads
too. The reads of the rows a hypothesis's status is derived from select their removals
under the plain filter too, and test none. A hidden version of a memory reads as absent
where it decides: a read at a past record time, the history and the change feed never
serve the version before it, and the history of a key whose head is hidden lists none of
its versions.

Seeds the label columns and the removal entries straight to the store: no op writes them
yet. A server process adopts the entries within one grant cache TTL. Skips without
LOOM_BASE_URL and LOOM_CH_HOST. The ClickHouse cases skip under the Postgres authority,
whose heads their seed does not reach; the Postgres cases seed the memory head in
`loom.memory_current` and the block in `loom.working_memory`, and run only under that
authority.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import pytest

from server.core.ch_writes import sequential_quorum_insert_settings
from tests.integration._eventually import wait_until
from tests.integration._op_timing import Statement, statements_by_call
from tests.integration._resources import past_rate_limit_sync, unique_org
from tests.integration._skills import folder
from tests.integration.test_copy_rules_stored import ok, post
from tests.integration.test_curator_draft_candidate import _COLUMNS as _DRAFT_COLUMNS
from tests.integration.test_curator_draft_candidate import POINTER as _DRAFT_POINTER
from tests.integration.test_curator_draft_candidate import _draft_row

# One grant cache TTL (`grant_cache_ttl_seconds`) and a read.
_ADOPTED_S = float(os.environ.get("LOOM_GRANT_CACHE_TTL_SECONDS", "10")) + 5.0
# The removal entries one org's reads load (`label_removals_max`).
_REMOVALS_MAX = int(os.environ.get("LOOM_LABEL_REMOVALS_MAX", "10000"))
_URI, _GONE = "notes/plan.md", "notes/gone.md"
_KEY = "plan_goals"
_TEXT = "The quarterly plan names three goals for the team."
_ENTRY = "{removed}#0:default_label"
_LABELLED = frozenset({"loom.documents", "loom.chunks"})
# The id resolution's selection of each head's removals, which it tests in the server.
_SELECTS_REMOVALS = "argMax(reach_removed, version) AS reach_removed"


def _skip_under_postgres(base: str) -> None:
    with httpx.Client(base_url=base, timeout=30.0) as c:
        health = c.get("/v1/health")
    assert health.status_code == 200, health.text
    if health.json()["storage_authority"] == "postgres":
        pytest.skip("the seed writes the label columns to ClickHouse alone")


def _add(base: str, token: str, org: str, ns: str, uri: str) -> None:
    body = {"org": org, "namespace": ns, "source_uri": uri, "title": "Plan", "content": _TEXT}
    ok(base, token, "knowledge.add", body)


def _carry(ch_client: Any, org: str, ns: str, uri: str, entry: str) -> None:
    """A newer version of the document's newest row, live or a tombstone, carrying `entry`,
    and the entry on every chunk of it."""
    params = {"org": org, "ns": ns, "uri": uri, "entry": entry}
    ch_client.command(
        "INSERT INTO loom.documents SELECT * REPLACE (version + 1 AS version,"
        " [{entry:String}] AS reach_removed) FROM loom.documents FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters=params,
    )
    ch_client.command(
        "ALTER TABLE loom.chunks UPDATE reach_removed = [{entry:String}]"
        " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
        " SETTINGS mutations_sync = 2",
        parameters=params,
    )


def _removals(ch_client: Any, org: str, target: str, removed: str, *, beside: int = 0) -> float:
    """The removal row of `removed` from `target`, which has no default label, so the entry
    lapsed; and `beside` more rows of other namespaces. When it was stored, for
    `_adopted_everywhere`. Stored as a server stores them (`sequential_quorum_insert_settings`):
    on two replicas a sequentially consistent read leaves out a row inserted any other way
    until the table's next quorum insert."""
    acknowledged = sequential_quorum_insert_settings()
    ch_client.insert(
        "loom.label_removals",
        [[org, target, removed, 0, "default_label", 1]],
        column_names=["org", "namespace", "removed_namespace", "incarnation", "rule", "est_rows"],
        settings=acknowledged,
    )
    if beside:
        ch_client.command(
            "INSERT INTO loom.label_removals"
            " (org, namespace, removed_namespace, incarnation, rule, est_rows)"
            " SELECT {org:String}, {ns:String}, concat({prefix:String}, toString(number)), 0,"
            " 'default_label', 1 FROM numbers({n:UInt64})",
            parameters={"org": org, "ns": target, "prefix": f"{removed}-", "n": beside},
            settings=acknowledged,
        )
    return time.monotonic()


def _adopted_everywhere(stored_at: float) -> None:
    """Until every process of the server reads the removals or label sets stored at
    `stored_at`: each keeps the org's for one cache life, and the first read that hides a row
    shows only that the process it reached read them."""
    time.sleep(max(0.0, stored_at + _ADOPTED_S - time.monotonic()))


def _calls(base: str, token: str, org: str, ns: str) -> dict[str, httpx.Response]:
    """The reads of the two documents: each list form, the by-id reads, the outline, grep
    and search."""
    at = {"org": org, "namespace": ns}
    return {
        "knowledge.list": post(base, token, "knowledge.list", at),
        "knowledge.list folder": post(base, token, "knowledge.list", {**at, "delimiter": "/"}),
        "knowledge.list deleted": post(base, token, "knowledge.list", {**at, "deleted_only": True}),
        "knowledge.get": post(base, token, "knowledge.get", {**at, "source_uri": _URI}),
        "knowledge.get deleted": post(
            base,
            token,
            "knowledge.get",
            {**at, "source_uri": _GONE, "include_superseded": True},
        ),
        "knowledge.outline": post(base, token, "knowledge.outline", {**at, "source_uri": _URI}),
        "knowledge.grep": post(base, token, "knowledge.grep", {**at, "pattern": "quarterly"}),
        "knowledge.search": post(
            base, token, "knowledge.search", {**at, "query": "quarterly plan", "top_k": 5}
        ),
    }


def _doc_set(base: str, token: str, org: str, ns: str) -> httpx.Response:
    """`insights.query` over one document set of the namespace's documents, sent again past
    a rate limit and past the replica's first probe of the form a set takes (OVERLOADED
    with a retry)."""
    body: dict[str, Any] = {
        "org": org,
        "namespace": ns,
        "sql": "SELECT count() FROM docs_all",
        "doc_sets": {"all": {}},
    }
    for _ in range(30):
        r = past_rate_limit_sync(lambda: post(base, token, "insights.query", body))
        if r.status_code != 503 or r.json()["detail"]["code"] != "OVERLOADED":
            return r
        time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return r


def _listed(base: str, token: str, org: str, ns: str) -> bool:
    r = post(base, token, "knowledge.list", {"org": org, "namespace": ns})
    assert r.status_code == 200, r.text[:300]
    return any(d.get("source_uri") == _URI for d in r.json()["rows"])


def _served(calls: dict[str, httpx.Response]) -> dict[str, bool]:
    """Per read, whether it served the document it reads."""
    for name, r in calls.items():
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
    body = {name: r.json() for name, r in calls.items()}
    return {
        "knowledge.list": any(d.get("source_uri") == _URI for d in body["knowledge.list"]["rows"]),
        "knowledge.list folder": any(
            p.get("prefix") == "notes/" for p in body["knowledge.list folder"].get("prefixes", [])
        ),
        "knowledge.list deleted": any(
            d.get("source_uri") == _GONE for d in body["knowledge.list deleted"]["rows"]
        ),
        "knowledge.get": bool(body["knowledge.get"]["found"]),
        "knowledge.get deleted": bool(body["knowledge.get deleted"]["found"]),
        "knowledge.outline": bool(body["knowledge.outline"]["found"]),
        "knowledge.grep": any(
            line.get("source_uri") == _URI for line in body["knowledge.grep"]["lines"]
        ),
        "knowledge.search": any(
            h.get("source_uri") == _URI for h in body["knowledge.search"].get("results", [])
        ),
    }


def _labelled(ch_client: Any, calls: dict[str, httpx.Response]) -> dict[str, list[Statement]]:
    """Per read, its statements over documents or chunks."""
    out: dict[str, list[Statement]] = {}
    for name, r in calls.items():
        op, rid = name.split(" ", 1)[0], r.headers["X-Request-Id"]
        stmts = statements_by_call(ch_client, op, [rid])[rid]
        out[name] = [s for s in stmts if s.kind == "Select" and _LABELLED & s.tables]
    return out


# The keyed head read (`documents._read`) as the query log holds it, its parameters written
# out: the newest rows of the named sources of one namespace, by the names alone.
_KEYED_HEADS = re.compile(
    r"FROM loom\.documents FINAL WHERE \(org = '[^']*'\) AND \(namespace = '[^']*'\)"
    r" AND \(source_uri IN "
)


def _unconditioned(s: Statement) -> bool:
    """A statement that reads every row by design: the keyed head read writes share, to
    whose row the reader applies the condition (`label_scope.admits`), or a corpus
    statistic, which serves no row."""
    keyed = _KEYED_HEADS.search(s.query) is not None
    return keyed or "avgdl" in s.query or "rankable_chunks" in s.query


# The label condition's terms: the removals a request leaves out, and the form of an
# unread summary. A projection that selects the column, as the keyed head read's does, is
# neither.
_REMOVALS_TERM = re.compile(r"hasAny\((?:\w+\.)?reach_removed\b")
_UNREAD_TERM = re.compile(r"empty\((?:\w+\.)?reach_removed\)")
# A label column, tested or selected.
_LABEL_COLUMN = re.compile(r"\b(?:reach_removed|label_set_id)\b")


def _removals_tested(s: Statement) -> bool:
    return _REMOVALS_TERM.search(s.query) is not None


def _conditioned(query: str) -> bool:
    """Whether a statement tests a label column: the removals, or the unread form."""
    return bool(_REMOVALS_TERM.search(query) or _UNREAD_TERM.search(query))


def _label_conditioned(s: Statement) -> bool:
    return _conditioned(s.query)


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_document_from_a_reader_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    entry = _ENTRY.format(removed=removed)
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    _add(control_plane_url, writer, org, target, _URI)
    _add(control_plane_url, writer, org, target, _GONE)
    ok(
        control_plane_url,
        writer,
        "knowledge.delete",
        {"org": org, "namespace": target, "source_uri": _GONE},
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    # Before the seed: every read but the search, whose legs wait for the embeddings.
    before = _served(_calls(control_plane_url, lacking, org, target))
    assert all(v for name, v in before.items() if name != "knowledge.search"), before

    # The live document's newer version, and the deleted one's newer tombstone, carry the
    # entry; the versions before them carry none.
    _carry(ch_client, org, target, _URI, entry)
    _carry(ch_client, org, target, _GONE, entry)
    removed_at = _removals(ch_client, org, target, removed)

    wait_until(
        lambda: not _listed(control_plane_url, lacking, org, target),
        max_wait=_ADOPTED_S,
        description="the lapsed row hidden",
    )
    _adopted_everywhere(removed_at)
    calls = _calls(control_plane_url, lacking, org, target)
    assert not any(_served(calls).values()), _served(calls)
    statements = _labelled(ch_client, calls)
    for name, stmts in statements.items():
        left = [s.query[:200] for s in stmts if not _removals_tested(s) and not _unconditioned(s)]
        assert left == [], (name, left)
    for name in ("knowledge.list", "knowledge.list folder", "knowledge.list deleted"):
        assert any(_removals_tested(s) for s in statements[name]), name
    for name in ("knowledge.grep", "knowledge.search"):
        assert any(_removals_tested(s) for s in statements[name]), name

    # A reader who holds the removed namespace reads both rows, under the plain filter.
    calls = _calls(control_plane_url, holding, org, target)
    after = _served(calls)
    assert all(v for name, v in after.items() if name != "knowledge.search"), after
    for name, stmts in _labelled(ch_client, calls).items():
        assert not any(_label_conditioned(s) for s in stmts), name

    # Another org, with the same names and no removal entry, reads the plain filter.
    other = unique_org("label-plain")
    other_writer = mint_test_token(org=other, namespaces=[target], roles=["writer"])
    _add(control_plane_url, other_writer, other, target, _URI)
    calls = _calls(control_plane_url, other_writer, other, target)
    for name, stmts in _labelled(ch_client, calls).items():
        assert not any(_label_conditioned(s) for s in stmts), name


def _draft_of(ch_client: Any, org: str, ns: str, uri: str) -> str:
    """One pending curator draft of `ns` whose pointer cites the document at `uri`,
    written as the queue's writer writes it; answers its candidate id."""
    row = _draft_row(org, ns, "curator/gap/plan", "The plan ships on Tuesday.")
    row[_DRAFT_COLUMNS.index("evidence")] = json.dumps({**_DRAFT_POINTER, "key": uri})
    ch_client.insert("loom.learnings_queue", [row], column_names=_DRAFT_COLUMNS)
    return str(row[0])


def _drafts(base: str, token: str, org: str, ns: str) -> dict[str, list[str]]:
    """The candidate ids `learnings.list` and the `drafts` section of `curator.status`
    serve the token."""
    scope = {"org": org, "namespace": ns}
    listed = ok(base, token, "learnings.list", scope)["rows"]
    section = ok(base, token, "curator.status", {**scope, "sections": ["drafts"]})["drafts"]
    return {
        "learnings.list": [row["candidate_id"] for row in listed],
        "curator.status": [item["candidate_id"] for item in section["items"]],
    }


@pytest.mark.slow
def test_a_lapsed_removal_hides_a_draft_of_the_document_from_an_admin_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A curator's draft is read as the document it cites. Fails when an administrator of
    the namespace who does not hold the removed namespace is listed a draft of the lapsed
    document, or decides it, when one who holds it is not listed it, or when the section's
    count of the drafts that wait leaves it out."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-draft"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    _add(control_plane_url, writer, org, target, _URI)
    lacking = mint_test_token(org=org, namespaces=[target], roles=["admin"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["admin"])
    draft = _draft_of(ch_client, org, target, _URI)
    both = {"learnings.list": [draft], "curator.status": [draft]}
    assert _drafts(control_plane_url, lacking, org, target) == both

    _carry(ch_client, org, target, _URI, _ENTRY.format(removed=removed))
    removed_at = _removals(ch_client, org, target, removed)
    wait_until(
        lambda: not _drafts(control_plane_url, lacking, org, target)["learnings.list"],
        max_wait=_ADOPTED_S,
        description="the draft of the lapsed document hidden",
    )
    _adopted_everywhere(removed_at)
    scope = {"org": org, "namespace": target}
    assert _drafts(control_plane_url, lacking, org, target) == {
        "learnings.list": [],
        "curator.status": [],
    }
    section = ok(control_plane_url, lacking, "curator.status", {**scope, "sections": ["drafts"]})
    assert section["drafts"]["open"] == 1
    refused = post(
        control_plane_url,
        lacking,
        "learnings.review",
        {**scope, "candidate_id": draft, "decision": "reject"},
    )
    assert (refused.status_code, refused.json()["detail"]["code"]) == (
        404,
        "RESOURCE_NOT_FOUND",
    ), refused.text[:300]
    assert _drafts(control_plane_url, holding, org, target) == both


@pytest.mark.slow
@pytest.mark.lite_differs(
    "insights.query runs a document set's statement as the analyst user, which chDB does not have"
)
def test_a_document_set_holds_a_lapsed_document_for_its_holder_alone(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The set's order read and its member read (`documents.set_members`) leave out the
    document for a reader without the removed namespace, each statement over documents or
    chunks testing `reach_removed`, and keep it under the plain filter for one who holds
    it."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-set"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    _add(control_plane_url, writer, org, target, _URI)
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    _carry(ch_client, org, target, _URI, _ENTRY.format(removed=removed))
    removed_at = _removals(ch_client, org, target, removed)
    wait_until(
        lambda: not _listed(control_plane_url, lacking, org, target),
        max_wait=_ADOPTED_S,
        description="the lapsed row hidden",
    )
    _adopted_everywhere(removed_at)
    calls = {
        "insights.query": _doc_set(control_plane_url, lacking, org, target),
        "insights.query holding": _doc_set(control_plane_url, holding, org, target),
    }
    for name, r in calls.items():
        assert r.status_code == 200, f"{name}: {r.status_code} {r.text[:300]}"
    held = {name: r.json()["doc_sets"][0]["documents"] for name, r in calls.items()}
    assert held == {"insights.query": 0, "insights.query holding": 1}, held
    statements = _labelled(ch_client, calls)
    lacked = statements["insights.query"]
    assert any(_removals_tested(s) for s in lacked)
    left = [s.query[:200] for s in lacked if not _removals_tested(s) and not _unconditioned(s)]
    assert left == [], left
    holds = statements["insights.query holding"]
    assert holds and not any(_label_conditioned(s) for s in holds)


@pytest.mark.slow
def test_an_org_whose_removals_cannot_all_be_read_hides_every_row_that_carries_one(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """More removal entries than one read loads leaves the summary unread: a reader who
    holds the removed namespace no longer reads the row that carries the entry, and the
    statements test `empty(reach_removed)`."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-unread"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    _add(control_plane_url, writer, org, target, _URI)
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    _carry(ch_client, org, target, _URI, _ENTRY.format(removed=removed))
    removed_at = _removals(ch_client, org, target, removed, beside=_REMOVALS_MAX)
    at = {"org": org, "namespace": target}
    wait_until(
        lambda: not _listed(control_plane_url, holding, org, target),
        max_wait=_ADOPTED_S,
        description="every row carrying an entry hidden",
    )
    _adopted_everywhere(removed_at)
    calls = {
        "knowledge.list": post(control_plane_url, holding, "knowledge.list", at),
        "knowledge.search": post(
            control_plane_url,
            holding,
            "knowledge.search",
            {**at, "query": "quarterly plan", "top_k": 5},
        ),
    }
    hits = calls["knowledge.search"].json().get("results", [])
    assert all(h.get("source_uri") != _URI for h in hits)
    for name, stmts in _labelled(ch_client, calls).items():
        assert any(_UNREAD_TERM.search(s.query) for s in stmts), name


# The memory tables a memory read serves rows from.
_MEMORY = frozenset({"loom.memory", "loom.memory_embeddings", "loom.memory_chunks"})
_WHO = {"agent": "bot", "user_id": "u1"}
# What a bot's write of content from outside Loom declares: no label. A server that requires
# sign-in refuses a bot's write that declares nothing after its run read nothing (422
# `derivation_required`).
_OUTSIDE: dict[str, Any] = {"labels": []}
# Past the row's own excerpt, so memory.set writes the value's chunks too.
_LONG = " ".join(f"The quarterly plan names goal {i} for the team." for i in range(40))
_RETIRED = "plan_retired"
_ERASED = "plan_erased"
_QUERY = "quarterly plan goals"
# The statements over memory rows that serve none of them, so they read the namespace by
# its names alone.
_NAMES_ONLY = (
    # Key match's pre-check: whether any key of the namespace could match the query
    # (`key_match_precheck_sql`). The arm's own read of the rows tests the removals.
    "SELECT 1 AS any_key FROM ",
)
# The list's change watermark, the newest version among the namespace's rows the request
# reads (`reads.namespace_version`): it serves no row, and still tests the removals, so a
# write to a row hidden from the reader does not move it.
_WATERMARK = re.compile(
    r"SELECT max\(version\) AS v\s+FROM loom\.memory\s+"
    # The query log holds the statement with its values in place.
    r"WHERE \(org = '[^']+'\) AND \(namespace = '[^']+'\)"
)


def _writers(mint_test_token: Any, org: str, *namespaces: str) -> dict[str, str]:
    """A writer token of its own for each of `namespaces`: the server refuses `labels: []`
    from a token whose run read another namespace than the one it writes (422
    `derivation_required`, the token's run by `labels.token_run_key`), and a token that
    wrote a namespace has read it."""
    return {ns: mint_test_token(org=org, namespaces=[ns], roles=["writer"]) for ns in namespaces}


def _seed_version(ch_client: Any, org: str, ns: str, key: str, entry: str, *, gone: bool) -> int:
    """A newer version of the memory row and of its vector carrying `entry`, over the live
    version before it; a tombstone with `gone`. Answers the version written."""
    retired = ", now() AS tombstoned_at, 'tombstoned' AS status" if gone else ""
    params = {"org": org, "ns": ns, "key": key, "entry": entry}
    where = " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
    for table in ("loom.memory", "loom.memory_embeddings"):
        ch_client.command(
            f"INSERT INTO {table} SELECT * REPLACE (version + 1 AS version,"
            f" [{{entry:String}}] AS reach_removed{retired}) FROM {table} FINAL{where}",
            parameters=params,
        )
    newest = ch_client.query(f"SELECT max(version) FROM loom.memory{where}", parameters=params)
    return int(newest.result_rows[0][0])


def _seed_chunks(ch_client: Any, org: str, ns: str, key: str, entry: str) -> None:
    """`entry` on the chunks of the key's value."""
    ch_client.command(
        "ALTER TABLE loom.memory_chunks UPDATE reach_removed = [{entry:String}]"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND parent_memory_key = {key:String} SETTINGS mutations_sync = 2",
        parameters={"org": org, "ns": ns, "key": key, "entry": entry},
    )


def _erase(ch_client: Any, org: str, namespace: str) -> None:
    """Record an erasure of `namespace`: an entry naming its first incarnation lapsed, and
    no reader holds it."""
    ch_client.insert(
        "loom.namespace_incarnations",
        [[org, namespace, 1, 1]],
        column_names=["org", "namespace", "incarnation", "version"],
    )


def _written(ch_client: Any, org: str, ns: str, key: str, *, chunked: bool = False) -> bool:
    """Whether the key's vector, and with `chunked` its chunks, are written."""
    params = {"org": org, "ns": ns, "key": key}
    tables = [("loom.memory_embeddings", "memory_key")]
    if chunked:
        tables.append(("loom.memory_chunks", "parent_memory_key"))
    return all(
        ch_client.query(
            f"SELECT count() FROM {table} FINAL WHERE org = {{org:String}}"
            f" AND namespace = {{ns:String}} AND {column} = {{key:String}} AND embedding_dim > 0",
            parameters=params,
        ).result_rows[0][0]
        for table, column in tables
    )


def _memory_calls(base: str, token: str, org: str, ns: str) -> dict[str, httpx.Response]:
    """The reads of the namespace's memory: a list, a search, the assistant's retrieval, and
    the owner's report of the namespace and of every namespace the reader reads."""
    at = {"org": org, "namespace": ns, **_WHO}
    return {
        "memory.list": post(base, token, "memory.list", at),
        "memory.search": post(base, token, "memory.search", {**at, "query": _QUERY, "top_k": 5}),
        "memory.ask": post(
            base,
            token,
            "memory.ask",
            {"org": org, "namespace": ns, "query": _QUERY, "allow_synthesis": False},
        ),
        "memory.owner_report": post(
            base, token, "memory.owner_report", {"org": org, "namespace": ns, "user_id": "u1"}
        ),
        "memory.owner_report.org": _org_report(base, token, org),
    }


def _org_report(base: str, token: str, org: str) -> httpx.Response:
    return post(base, token, "memory.owner_report", {"org": org, "user_id": "u1"})


def _keys(calls: dict[str, httpx.Response]) -> dict[str, set[str]]:
    """The memory keys each read served; for a report, its live rows (`live:<n>`) and the
    rows it counted in each namespace (`<namespace>:<n>`)."""
    out: dict[str, set[str]] = {}
    for op, r in calls.items():
        assert r.status_code == 200, (op, r.text[:300])
        body = r.json()
        if op.startswith("memory.owner_report"):
            counted = {f"{row['namespace']}:{row['n']}" for row in body["rows"]}
            out[op] = {f"live:{body['live_rows']}", *counted}
        else:
            rows = body.get("entries") or body.get("results") or []
            out[op] = {str(h.get("memory_key")) for h in rows} | set(body.get("memory_keys", []))
    return out


def _total(calls: dict[str, httpx.Response]) -> int:
    """The list's total: the rows it counts across every page."""
    return int(calls["memory.list"].json()["total"])


def _resolutions(ch_client: Any, calls: dict[str, httpx.Response]) -> list[str]:
    """The id read's private statements over a memory table: those sent after the last
    statement of the key read before it and before the first of the history after it."""
    asked, listed = (
        f"{op} {calls[op].headers['X-Request-Id']}" for op in ("memory.get", "memory.history")
    )
    rows = ch_client.query(
        "WITH (SELECT max(query_start_time_microseconds) FROM system.query_log"
        " WHERE startsWith(log_comment, {asked:String})) AS after,"
        " (SELECT min(query_start_time_microseconds) FROM system.query_log"
        " WHERE startsWith(log_comment, {listed:String})) AS before"
        " SELECT query FROM system.query_log WHERE type = 'QueryFinish'"
        " AND query_kind = 'Select' AND log_comment = 'memory.get_by_id'"
        " AND hasAny(tables, {tables:Array(String)})"
        " AND query_start_time_microseconds > after AND query_start_time_microseconds < before",
        parameters={"asked": asked, "listed": listed, "tables": sorted(_MEMORY)},
    ).result_rows
    return [str(query) for (query,) in rows]


def _selects(ch_client: Any, calls: dict[str, httpx.Response]) -> dict[str, list[str]]:
    """Per call, the statements it ran over a memory table. Both report calls run under the
    one op's tag; each is found by its request id. An id is resolved past the caller, as
    private work whose statements carry the op alone, so an id read's are those sent
    between the calls before and after it (`_keyed_calls`)."""
    out: dict[str, list[str]] = {}
    for op, r in calls.items():
        rid = r.headers["X-Request-Id"]
        stmts = statements_by_call(ch_client, op.removesuffix(".org"), [rid])[rid]
        out[op] = [s.query for s in stmts if s.kind == "Select" and _MEMORY & s.tables]
        if op == "memory.get_by_id":
            resolved = _resolutions(ch_client, calls)
            assert resolved, op
            out[op] += resolved
        assert out[op], op
    return out


def _watermark_tests(selects: dict[str, list[str]], test: re.Pattern[str]) -> bool:
    """Whether the list read its change watermark, and every such read carries `test`."""
    found = [q for q in selects["memory.list"] if _WATERMARK.search(q)]
    return bool(found) and all(test.search(q) for q in found)


def _untested(selects: dict[str, list[str]], test: re.Pattern[str]) -> dict[str, list[str]]:
    """Per call, the statements over a memory table that do not carry `test`."""
    out = {
        op: [q[:160] for q in queries if not (test.search(q) or q.startswith(_NAMES_ONLY))]
        for op, queries in selects.items()
    }
    return {op: queries for op, queries in out.items() if queries}


# The reads whose statements select the label columns of the rows they serve, whatever
# their scope: a list page's card columns say what label each row carries
# (`reads._LIST_CARD_COLUMNS`), and the legs and lookups of a search and of an ask read
# them with each row for the run's record (`request_work.note_served_row`). A report
# counts rows and selects none.
_SERVES_LABELS = frozenset({"memory.list", "memory.search", "memory.ask"})


def _tested(selects: dict[str, list[str]]) -> dict[str, list[str]]:
    """Per call, its statements that name a label column under the plain filter: one that
    tests it or selects the heads' removals for the server to test and, for a read that
    serves no row's label (one not in `_SERVES_LABELS`), one that selects it."""
    out = {
        op: [
            q[:160]
            for q in queries
            if _conditioned(q)
            or _SELECTS_REMOVALS in q
            or (op not in _SERVES_LABELS and _LABEL_COLUMN.search(q))
        ]
        for op, queries in selects.items()
    }
    return {op: queries for op, queries in out.items() if queries}


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_memory_from_a_reader_who_does_not_hold_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A memory with chunks whose newest version carries a lapsed entry, a key whose newest
    version is a tombstone carrying it over a live version without it, and, in another
    namespace, a memory whose entry names an erased namespace. The entries are written
    before any read, so the org's first summary read holds them."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-memory"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    other, erased = f"o-{tag}", f"e-{tag}"
    entry, erased_entry = _ENTRY.format(removed=removed), _ENTRY.format(removed=erased)
    _erase(ch_client, org, erased)
    _removals(ch_client, org, target, removed)
    _removals(ch_client, org, other, erased)
    writers = _writers(mint_test_token, org, target, other)
    for ns, key, value in (
        (target, _KEY, _LONG),
        (target, _RETIRED, "The retired plan named one goal."),
        (other, _ERASED, "The quarterly plan of the erased team."),
    ):
        ok(
            control_plane_url,
            writers[ns],
            "memory.set",
            {"org": org, "namespace": ns, **_WHO, **_OUTSIDE, "memory_key": key, "value": value},
        )
    # The label columns are seeded on the written rows: a row written after the seed
    # would not carry them.
    wait_until(
        lambda: (
            _written(ch_client, org, target, _KEY, chunked=True)
            and _written(ch_client, org, target, _RETIRED)
            and _written(ch_client, org, other, _ERASED)
        ),
        max_wait=60.0,
        description="the memories' vectors and chunks written",
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    every = mint_test_token(org=org, namespaces=["*"], roles=["viewer"])
    # Rows that carry no entry are served under a scope that leaves entries out.
    calls = _memory_calls(control_plane_url, lacking, org, target)
    assert {_KEY, _RETIRED} <= _keys(calls)["memory.list"]
    total = _total(calls)

    _seed_version(ch_client, org, target, _KEY, entry, gone=False)
    _seed_chunks(ch_client, org, target, _KEY, entry)
    _seed_version(ch_client, org, target, _RETIRED, entry, gone=True)
    _seed_version(ch_client, org, other, _ERASED, erased_entry, gone=False)

    # A reader who lacks the removed namespace gets neither memory, nor the live version
    # under the tombstone, and every statement over memory rows tests the removals.
    calls = _memory_calls(control_plane_url, lacking, org, target)
    served = _keys(calls)
    assert all(not {_KEY, _RETIRED} & keys for keys in served.values()), served
    assert served["memory.owner_report"] == served["memory.owner_report.org"] == {"live:0"}

    # The list's total can be the one it remembered before the revisions, which stays one
    # high for each row a revision gave an entry the reader lacks until a version the
    # reader reads moves (labels.md). A list of the prefix both keys share, for which no
    # count is remembered, counts again: it serves and counts neither row, and its hint on
    # an empty prefix names no row the reader lacks.
    assert _total(calls) in (total, total - 2)

    def prefixed(token: str) -> dict[str, httpx.Response]:
        at = {"org": org, "namespace": target, **_WHO, "prefix": "plan_"}
        return {"memory.list": post(control_plane_url, token, "memory.list", at)}

    fresh = prefixed(lacking)
    assert _keys(fresh)["memory.list"].isdisjoint({_KEY, _RETIRED}), fresh["memory.list"].text
    assert _total(fresh) == 0
    listed = fresh["memory.list"].json()
    assert (listed.get("hidden", 0), listed.get("hidden_hint", "")) == (0, ""), listed
    selects = _selects(ch_client, calls)
    assert not _untested(selects, _REMOVALS_TERM)
    assert _watermark_tests(selects, _REMOVALS_TERM)

    # A reader who holds it reads the memory, under the plain filter.
    calls = _memory_calls(control_plane_url, holding, org, target)
    served = _keys(calls)
    for op in ("memory.list", "memory.search", "memory.ask"):
        assert _KEY in served[op] and _RETIRED not in served[op], (op, served)
    # Its counts are its own, not those the lacking reader's list read at this version.
    assert _total(calls) == total - 1
    assert (
        served["memory.owner_report"]
        == served["memory.owner_report.org"]
        == {
            "live:1",
            f"{target}:1",
        }
    )
    assert not _tested(_selects(ch_client, calls))
    # Positive control: the prefix matches the keys, and the holder's list of it counts the
    # memory.
    fresh = prefixed(holding)
    assert (_keys(fresh)["memory.list"], _total(fresh)) == ({_KEY}, 1)

    # Every namespace of the org: a flat `*` reader holds the removed namespace, never an
    # erased one, so the report counts the memory and leaves out the other namespace's.
    calls = {"memory.owner_report.org": _org_report(control_plane_url, every, org)}
    assert _keys(calls)["memory.owner_report.org"] == {"live:1", f"{target}:1"}
    assert not _untested(_selects(ch_client, calls), _REMOVALS_TERM)

    # Another org, with the same names and no removal entry, reads the plain filter.
    other_org = unique_org("label-plain-memory")
    other_writer = mint_test_token(org=other_org, namespaces=[target], roles=["writer"])
    ok(
        control_plane_url,
        other_writer,
        "memory.set",
        {
            "org": other_org,
            "namespace": target,
            **_WHO,
            **_OUTSIDE,
            "memory_key": _KEY,
            "value": _LONG,
        },
    )
    calls = _memory_calls(control_plane_url, other_writer, other_org, target)
    assert _KEY in _keys(calls)["memory.list"]
    assert not _tested(_selects(ch_client, calls))

    # An unread summary (more entries than one read takes) hides every row that carries
    # an entry, from the reader who holds it too.
    removed_at = _removals(ch_client, org, other, f"pad-{tag}", beside=_REMOVALS_MAX)

    def unread() -> bool:
        r = post(
            control_plane_url, holding, "memory.list", {"org": org, "namespace": target, **_WHO}
        )
        return _KEY not in _keys({"memory.list": r})["memory.list"]

    wait_until(unread, max_wait=_ADOPTED_S, description="the summary unread")
    _adopted_everywhere(removed_at)
    calls = _memory_calls(control_plane_url, holding, org, target)
    served = _keys(calls)
    assert all(_KEY not in keys for keys in served.values()), served
    assert _total(calls) == total - 2
    assert served["memory.owner_report"] == served["memory.owner_report.org"] == {"live:0"}
    selects = _selects(ch_client, calls)
    assert not _untested(selects, _UNREAD_TERM)
    assert _watermark_tests(selects, _UNREAD_TERM)


def _keyed_calls(
    base: str, token: str, org: str, ns: str, memory_id: str, key: str = _KEY
) -> dict[str, httpx.Response]:
    """The reads of the memory by its key, by its id and through its history."""
    at = {"org": org, "namespace": ns, **_WHO, "memory_key": key}
    return {
        "memory.get": post(base, token, "memory.get", at),
        "memory.get_by_id": post(
            base, token, "memory.get_by_id", {"org": org, "memory_id": memory_id}
        ),
        "memory.history": post(base, token, "memory.history", at),
    }


def _found(r: httpx.Response) -> bool:
    assert r.status_code == 200, r.text[:300]
    return bool(r.json().get("found"))


def _found_by_key(base: str, token: str, org: str, ns: str) -> bool:
    """Whether the key read finds the memory."""
    at = {"org": org, "namespace": ns, **_WHO, "memory_key": _KEY}
    return _found(post(base, token, "memory.get", at))


# The reads that answer a memory row: its key read and its id read.
_BOTH = frozenset({"memory.get", "memory.get_by_id"})


def _finds(calls: dict[str, httpx.Response]) -> set[str]:
    """Those of the key read and the id read that found the memory."""
    return {op for op in _BOTH if _found(calls[op])}


def _versions(calls: dict[str, httpx.Response]) -> list[int]:
    """The versions the history listed."""
    r = calls["memory.history"]
    assert r.status_code == 200, r.text[:300]
    return [int(row["version"]) for row in r.json()["rows"]]


def _set(base: str, token: str, org: str, ns: str, key: str) -> str:
    """Write the memory and answer its id."""
    body = {"org": org, "namespace": ns, **_WHO, **_OUTSIDE, "memory_key": key, "value": _TEXT}
    return str(ok(base, token, "memory.set", body)["memory_id"])


def _labelled_statements(selects: dict[str, list[str]]) -> dict[str, list[str]]:
    """Per call, its statements that test a label column or select the heads' removals
    for the server to test: none under the plain filter."""
    out = {
        op: [q[:160] for q in queries if _conditioned(q) or _SELECTS_REMOVALS in q]
        for op, queries in selects.items()
    }
    return {op: queries for op, queries in out.items() if queries}


def _resolved_in_the_server(by_id: list[str]) -> bool:
    """Whether an id read's statements are its id resolution alone, each selecting the
    heads' removals and testing none: the server judged each head, found no namespace
    for the id and read no row by it."""
    return bool(by_id) and all(_SELECTS_REMOVALS in q and not _conditioned(q) for q in by_id)


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_memory_from_its_keyed_and_id_reads(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A memory whose newest version carries a lapsed entry, and a key whose newest
    version is a tombstone carrying it over a live version without it. The entries are
    written before any read, so the org's first summary read holds them.

    A key read and an id read answer as for a missing row, and the history lists no
    version of a key whose head carries the entry (docs/architecture/labels.md, "A hidden
    head drops its key"): a hidden tombstone hides its key, and the version under it does
    not answer for it. The key read and the history test the removals where versions are
    resolved; the id read finds no namespace for the id, since its resolution
    leaves out the head the scope does not admit, and reads no row by it. A reader who
    holds the removed namespace, and an org with no removal entry, read under the plain
    filter, and the id resolution selects no label column for them. An unread summary
    hides every row that carries an entry, from the reader who holds it too."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-keyed"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    entry = _ENTRY.format(removed=removed)
    removed_at = _removals(ch_client, org, target, removed)
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    ids = {key: _set(control_plane_url, writer, org, target, key) for key in (_KEY, _RETIRED)}
    # The label columns are seeded on the written rows: a row written after the seed
    # would not carry them.
    wait_until(
        lambda: all(_written(ch_client, org, target, key) for key in ids),
        max_wait=60.0,
        description="the memories' vectors written",
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    # Rows that carry no entry are read under a scope that leaves entries out.
    assert _finds(_keyed_calls(control_plane_url, lacking, org, target, ids[_KEY])) == _BOTH

    head = _seed_version(ch_client, org, target, _KEY, entry, gone=False)
    tomb = _seed_version(ch_client, org, target, _RETIRED, entry, gone=True)

    wait_until(
        lambda: not _found_by_key(control_plane_url, lacking, org, target),
        max_wait=_ADOPTED_S,
        description="the lapsed memory hidden",
    )
    _adopted_everywhere(removed_at)
    calls = _keyed_calls(control_plane_url, lacking, org, target, ids[_KEY])
    # The history reads each key's head under the whole condition (`past_time._HEADS_LEG_SQL`),
    # so it serves no version of a key whose head is hidden.
    assert _finds(calls) == set() and _versions(calls) == []
    selects = _selects(ch_client, calls)
    for op in ("memory.get", "memory.history"):
        assert any(_REMOVALS_TERM.search(q) for q in selects[op]), (op, selects[op])
    assert _resolved_in_the_server(selects["memory.get_by_id"]), selects["memory.get_by_id"]
    # The tombstone hides its key as a live head does: the live version under it answers
    # neither read, and the history lists no version of the key.
    retired = _keyed_calls(control_plane_url, lacking, org, target, ids[_RETIRED], _RETIRED)
    assert _finds(retired) == set() and _versions(retired) == []

    # A reader who holds the removed namespace reads the memory and the tombstone in the
    # key's history, under the plain filter.
    calls = _keyed_calls(control_plane_url, holding, org, target, ids[_KEY])
    assert _finds(calls) == _BOTH and head in _versions(calls)
    assert calls["memory.get"].json()["memory_id"] == ids[_KEY]
    assert not _labelled_statements(_selects(ch_client, calls))
    retired = _keyed_calls(control_plane_url, holding, org, target, ids[_RETIRED], _RETIRED)
    assert _finds(retired) == set() and tomb in _versions(retired)

    # Another org, with the same names and no removal entry, reads the plain filter.
    plain_org = unique_org("label-plain-keyed")
    plain_writer = mint_test_token(org=plain_org, namespaces=[target], roles=["writer"])
    plain_id = _set(control_plane_url, plain_writer, plain_org, target, _KEY)
    calls = _keyed_calls(control_plane_url, plain_writer, plain_org, target, plain_id)
    assert _finds(calls) == _BOTH
    assert not _labelled_statements(_selects(ch_client, calls))

    # An unread summary (more entries than one read takes) hides every row that carries
    # an entry, from the reader who holds it too.
    removed_at = _removals(ch_client, org, target, f"pad-{tag}", beside=_REMOVALS_MAX)

    wait_until(
        lambda: not _found_by_key(control_plane_url, holding, org, target),
        max_wait=_ADOPTED_S,
        description="the summary unread",
    )
    _adopted_everywhere(removed_at)
    calls = _keyed_calls(control_plane_url, holding, org, target, ids[_KEY])
    assert _finds(calls) == set() and head not in _versions(calls)
    selects = _selects(ch_client, calls)
    for op in ("memory.get", "memory.history"):
        assert any(_UNREAD_TERM.search(q) for q in selects[op]), (op, selects[op])
    assert _resolved_in_the_server(selects["memory.get_by_id"]), selects["memory.get_by_id"]


@pytest.mark.slow
def test_an_entry_naming_an_erased_namespace_hides_the_memory_from_its_keyed_and_id_reads(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """An entry whose removed namespace was erased since is held by no reader, a reader
    who reads both namespaces included: the key read and the id read answer as for a
    missing row, and the history leaves out the version that carries it. Its own org, so
    the removal no reader holds leaves the other keyed case's plain filter as it is."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-erased-keyed"), uuid.uuid4().hex[:6]
    target, erased = f"t-{tag}", f"e-{tag}"
    _erase(ch_client, org, erased)
    removed_at = _removals(ch_client, org, target, erased)
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    memory_id = _set(control_plane_url, writer, org, target, _KEY)
    wait_until(
        lambda: _written(ch_client, org, target, _KEY),
        max_wait=60.0,
        description="the memory's vector written",
    )
    erasing = mint_test_token(org=org, namespaces=[target, erased], roles=["viewer"])
    assert _finds(_keyed_calls(control_plane_url, erasing, org, target, memory_id)) == _BOTH

    head = _seed_version(ch_client, org, target, _KEY, _ENTRY.format(removed=erased), gone=False)

    wait_until(
        lambda: not _found_by_key(control_plane_url, erasing, org, target),
        max_wait=_ADOPTED_S,
        description="the memory hidden",
    )
    _adopted_everywhere(removed_at)
    calls = _keyed_calls(control_plane_url, erasing, org, target, memory_id)
    assert _finds(calls) == set() and head not in _versions(calls)
    selects = _selects(ch_client, calls)
    for op in ("memory.get", "memory.history"):
        assert any(_REMOVALS_TERM.search(q) for q in selects[op]), (op, selects[op])
    assert _resolved_in_the_server(selects["memory.get_by_id"]), selects["memory.get_by_id"]


_PG_REMOVAL = (
    "INSERT INTO loom.label_removals"
    " (org, namespace, removed_namespace, incarnation, rule, est_rows)"
    " VALUES ($1, $2, $3, 0, 'default_label', 1)"
)
# `$4` removal rows of target `$2`, of the removed namespaces `$3` followed by a number.
_PG_PADDING = (
    "INSERT INTO loom.label_removals"
    " (org, namespace, removed_namespace, incarnation, rule, est_rows)"
    " SELECT $1, $2, $3::text || n::text, 0, 'default_label', 1"
    " FROM generate_series(1, $4::int) AS n"
)
_PG_ENTRY = (
    "UPDATE loom.memory_current SET row = jsonb_set(row, '{reach_removed}',"
    " jsonb_build_array($4::text)) WHERE org = $1 AND namespace = $2 AND memory_key = $3"
)

_PG_BLOCK = (
    "UPDATE loom.working_memory SET reach_removed = ARRAY[$3::text]"
    " WHERE org = $1 AND namespace = $2"
)


async def _pg(dsn: str, *statements: tuple[str, tuple[Any, ...]]) -> None:
    """Run each (statement, arguments) on the authority's Postgres, in order."""
    conn = await asyncpg.connect(dsn)
    try:
        for sql, args in statements:
            await conn.execute(sql, *args)
    finally:
        await conn.close()


def _version(ch_client: Any, org: str, ns: str, text: str, at: datetime, entry: str) -> int:
    """One version of the key stamped `at`, carrying `entry` when it is set: the head, and
    through the history view its version row. Returns the version."""
    delta = at - datetime(1970, 1, 1, tzinfo=UTC)
    version = (delta.days * 86_400 + delta.seconds) * 1_000_000_000
    row = {
        "org": org,
        "namespace": ns,
        "agent": "bot",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": _KEY,
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{org}/{ns}/{_KEY}")),
        "memory_type": "semantic",
        "value": text,
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "version": version,
        "created_at": at,
        "updated_at": at,
        "actor": "human:first-writer",
        "source_class": "asserted",
        "reach_removed": [entry] if entry else [],
    }
    ch_client.insert("loom.memory", [list(row.values())], column_names=list(row))
    return version


@pytest.mark.slow
def test_a_lapsed_removal_hides_a_middle_version_where_it_decides(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Three versions of a key, the middle one carrying the entry. To a reader who does not
    hold the removed namespace, a read at a record time the middle version decides answers
    as for a missing key, never with the version before it; the history leaves the middle
    version out; and the change feed over its window lists no change. The history and the
    change feed test the removals; the read at a time judges the version at the bound by
    its own label columns. A reader who holds the removed namespace reads the middle
    version under the plain filter."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-past"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    now = datetime.now(UTC).replace(microsecond=0)
    times = [now - timedelta(hours=h) for h in (3, 2, 1)]
    texts = ["Ship on Tuesday.", "Ship on Wednesday.", "Ship on Thursday."]
    entry = _ENTRY.format(removed=removed)
    versions = [
        _version(ch_client, org, target, text, at, entry if i == 1 else "")
        for i, (text, at) in enumerate(zip(texts, times, strict=True))
    ]
    removed_at = _removals(ch_client, org, target, removed)
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    at = {"org": org, "namespace": target, "agent": "bot", "user_id": "u1", "memory_key": _KEY}
    half = timedelta(minutes=30)

    def calls(token: str) -> dict[str, httpx.Response]:
        window = {"since": (times[0] + half).isoformat(), "until": (times[1] + half).isoformat()}
        return {
            "memory.get": post(
                control_plane_url,
                token,
                "memory.get",
                {**at, "known_as_of": (times[1] + half).isoformat()},
            ),
            "memory.history": post(control_plane_url, token, "memory.history", at),
            "memory.changes": post(
                control_plane_url,
                token,
                "memory.changes",
                {"org": org, "namespace": target, **window},
            ),
        }

    def listed(r: httpx.Response) -> list[int]:
        assert r.status_code == 200, r.text[:300]
        return sorted(int(row["version"]) for row in r.json()["rows"])

    def hidden() -> bool:
        return versions[1] not in listed(post(control_plane_url, lacking, "memory.history", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed version hidden")
    _adopted_everywhere(removed_at)
    read = calls(lacking)
    assert not _found(read["memory.get"]), read["memory.get"].json()
    assert listed(read["memory.history"]) == [versions[0], versions[2]]
    assert read["memory.changes"].json()["changes"] == []
    for when, text in ((times[0], texts[0]), (times[2], texts[2])):
        r = post(
            control_plane_url,
            lacking,
            "memory.get",
            {**at, "known_as_of": (when + half).isoformat()},
        )
        assert _found(r) and r.json()["value"] == text, r.json()
    carried = _carried(ch_client, read, frozenset({"loom.memory", "loom.memory_versions"}))
    assert any(carried["memory.history"]) and any(carried["memory.changes"]), carried

    read = calls(holding)
    assert _found(read["memory.get"]) and read["memory.get"].json()["value"] == texts[1]
    assert listed(read["memory.history"]) == versions
    assert [c["kind"] for c in read["memory.changes"].json()["changes"]] == ["revised"]
    for op, carried_by in _carried(
        ch_client, read, frozenset({"loom.memory", "loom.memory_versions"})
    ).items():
        assert not any(carried_by), op


_THREAD = "plan-review"
_SESSION = "plan-session"
_BRIEF = "work/plan"
_SKILL = "plan-goals"
_SCHEMA = {
    "name": "plan_owner",
    "fields": [{"name": "owner", "type": "string", "required": True}],
    "created_by": "label-lapse-test",
}


def _versioned(table: str) -> Callable[[Any, str, str, str], None]:
    """A seed of a newer version of each of the namespace's rows of `table`, carrying the
    entry."""

    def seed(ch_client: Any, org: str, target: str, entry: str) -> None:
        ch_client.command(
            f"INSERT INTO {table} SELECT * REPLACE (version + 1 AS version,"
            f" [{{entry:String}}] AS reach_removed) FROM {table} FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": target, "entry": entry},
        )

    return seed


def _rewritten(table: str) -> Callable[[Any, str, str, str], None]:
    """A seed of the entry on each of the namespace's rows of the append-only `table`."""

    def seed(ch_client: Any, org: str, target: str, entry: str) -> None:
        ch_client.command(
            f"ALTER TABLE {table} UPDATE reach_removed = [{{entry:String}}]"
            " WHERE org = {org:String} AND namespace = {ns:String} SETTINGS mutations_sync = 2",
            parameters={"org": org, "ns": target, "entry": entry},
        )

    return seed


def _write_record(base: str, token: str, org: str, target: str) -> str:
    """Register the schema and write the record at `_KEY`, as `_WHO`; answer its id."""
    ok(base, token, "memory_schema.register", {"org": org, "namespace": target, **_SCHEMA})
    written = ok(
        base,
        token,
        "memory.record.write",
        {
            "org": org,
            "namespace": target,
            "agent": "bot",
            "user_id": "u1",
            "schema_name": _SCHEMA["name"],
            "memory_key": _KEY,
            "fields": {"owner": {"value": "ana"}},
            **_OUTSIDE,
        },
    )
    return str(written["record_id"])


def _write_turn(base: str, token: str, org: str, target: str) -> None:
    """Append the turn of `_THREAD` as `token`, an admin's, in a namespace that records
    conversations: one whose switch nobody set stores no turn (`conversation.set_logging`)."""
    at = {"org": org, "namespace": target}
    ok(base, token, "conversation.set_logging", {**at, "enabled": True})
    turn = {**at, "agent": "bot", "thread_id": _THREAD, "role": "user", "content": _TEXT}
    stored = ok(base, token, "conversation.append", turn)
    assert stored["stored"], stored


def _write_skill(base: str, token: str, org: str, target: str) -> None:
    """Save the skill as `token` and publish its draft as another administrator of the
    namespace: a draft is served to no reader until it is published, and its saver
    publishes no draft of their own (`skill.decide`)."""
    from server.auth.jwt import mint_token

    at = {"org": org, "namespace": target}
    saved = ok(base, token, "skill.save", {**at, "files": folder(_SKILL, description=_TEXT)})
    reviewer = mint_token(
        subject="label-lapse-reviewer",
        org=org,
        namespaces=[target],
        roles=["admin"],
        ttl_seconds=600,
        is_service_account=False,
    )
    approved = {"revision": saved["revision"], "approved_sha256": saved["content_sha256"]}
    ok(base, reviewer, "skill.decide", {**at, "name": _SKILL, "decision": "publish", **approved})


@dataclass(frozen=True)
class _Plane:
    """One labelled table: a write of its row, a seed of the entry on that row, and the read
    op that serves it. `tested` says a statement of the read tests the removals; a read
    that names the rows by the names alone applies the condition to the rows it fetched.
    `selects_labels` says the read selects the label columns of its rows whatever its
    scope: it reads every column of a row, or it notes each row it serves with the row's
    label for the run's record (`request_work.note_served_row`). Under the plain filter
    such a read selects them and tests none."""

    table: str
    write: Callable[[str, str, str, str], object]  # (base, token, org, namespace)
    seed: Callable[[Any, str, str, str], None]  # (ch_client, org, namespace, entry)
    op: str
    body: dict[str, Any]  # the read's fields beside `org` and `namespace`
    served: Callable[[dict[str, Any]], bool]
    role: str = "viewer"
    tested: bool = True
    selects_labels: bool = False


_PLANES = {
    "conversation": _Plane(
        "loom.conversations",
        _write_turn,
        _rewritten("loom.conversations"),
        "conversation.get",
        {"agent": "bot", "thread_id": _THREAD, "include_messages": True},
        lambda out: any(m["content"] == _TEXT for m in out.get("messages", [])),
    ),
    "record": _Plane(
        "loom.memory_records",
        _write_record,
        _versioned("loom.memory_records"),
        "memory.record.query",
        {"schema_name": _SCHEMA["name"]},
        lambda out: bool(out["rows"]),
    ),
    "record_as_of": _Plane(
        "loom.memory_record_versions",
        _write_record,
        # The history copies each record row written, the seed's among them.
        _versioned("loom.memory_records"),
        "memory.record.query",
        # A world time after the record started: the record that applied is read from the
        # version history.
        {"schema_name": _SCHEMA["name"], "as_of": "2100-01-01T00:00:00Z"},
        lambda out: bool(out["rows"]),
    ),
    "brief": _Plane(
        "loom.session_briefs",
        lambda base, token, org, ns: ok(
            base,
            token,
            "session.brief_save",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "brief_key": _BRIEF,
                "trigger": "manual",
                "sections": {"goal": _TEXT},
            },
        ),
        _versioned("loom.session_briefs"),
        "session.brief_list",
        {"agent": "bot", "state": "any"},
        lambda out: any(b["brief_key"] == _BRIEF for b in out["briefs"]),
    ),
    "skill": _Plane(
        "loom.skills",
        _write_skill,
        _rewritten("loom.skills"),
        "skill.list",
        {"namespace_scope": "this", "kind": "team", "state": "all"},
        lambda out: any(s["name"] == _SKILL for s in out["skills"]),
        # The acts are read by the names alone, and a skill one act of which the condition
        # hides is left out whole before the fold: a statement that left out only that act
        # would serve the skill's older version.
        tested=False,
    ),
    "report": _Plane(
        "loom.knowledge_reports",
        lambda base, token, org, ns: ok(
            base,
            token,
            "knowledge.reports.submit",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "kind": "missing",
                "problem": "The quarterly plan names no owner.",
            },
        ),
        _versioned("loom.knowledge_reports"),
        "knowledge.reports.list",
        {},
        lambda out: bool(out["reports"]),
        # The queue reads every column of a report but its search reference.
        selects_labels=True,
    ),
    "working_memory": _Plane(
        "loom.working_memory",
        lambda base, token, org, ns: ok(
            base,
            token,
            "working_memory.set",
            {"org": org, "namespace": ns, "agent": "bot", "content": _TEXT, **_OUTSIDE},
        ),
        _versioned("loom.working_memory"),
        "working_memory.render",
        {"agent": "bot"},
        lambda out: out["block_count"] > 0,
        # A render reads each block's label columns: the run's record takes them of the
        # blocks it answers (`scratchpad.note_served_blocks`).
        selects_labels=True,
    ),
    "snapshot": _Plane(
        "loom.memory",
        lambda base, token, org, ns: _set(base, token, org, ns, _KEY),
        _versioned("loom.memory"),
        "namespace.snapshot",
        {},
        lambda out: any(m["memory_key"] == _KEY for m in out["memories"]),
        role="admin",
        # A snapshot copies each row whole, so a restore keeps a hidden row hidden.
        selects_labels=True,
    ),
    "evidence_export": _Plane(
        "loom.memory_chunks",
        lambda base, token, org, ns: ok(
            base,
            token,
            "memory.import_evidence",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "chunks": [{"session_id": _SESSION, "content": _TEXT, "agent": "bot"}],
            },
        ),
        _rewritten("loom.memory_chunks"),
        "memory.export_evidence",
        {"kind": "chunks"},
        lambda out: any(c["content"] == _TEXT for c in out["chunks"]),
        # An export reads each chunk's label columns: the run's record takes them of the
        # chunks it serves (`read_receipts.note_served_rows`).
        selects_labels=True,
    ),
    "run_manifest": _Plane(
        "loom.memory",
        lambda base, token, org, ns: ok(
            base,
            token,
            "observe.record",
            {
                "org": org,
                "namespace": ns,
                "agent": "bot",
                "session_id": _SESSION,
                "tool_name": "Bash",
                "tool_input": {"command": "make plan"},
                "tool_output": _TEXT,
            },
        ),
        _versioned("loom.memory"),
        "context.pack",
        {"agent": "bot", "include_runs": True, "only_sections": ["runs"]},
        lambda out: _SESSION in out["sections"].get("runs", ""),
    ),
}


def _over(
    ch_client: Any, calls: dict[str, httpx.Response], tables: frozenset[str]
) -> dict[str, list[Statement]]:
    """Per op, its statements over `tables`."""
    out: dict[str, list[Statement]] = {}
    for op, r in calls.items():
        rid = r.headers["X-Request-Id"]
        stmts = statements_by_call(ch_client, op, [rid])[rid]
        out[op] = [s for s in stmts if s.kind == "Select" and tables & s.tables]
    return out


def _carried(
    ch_client: Any, calls: dict[str, httpx.Response], tables: frozenset[str]
) -> dict[str, list[bool]]:
    """Per op, whether each of its statements over `tables` tests the removals."""
    return {
        op: [_removals_tested(s) for s in stmts]
        for op, stmts in _over(ch_client, calls, tables).items()
    }


def _labelled_plain(stmts: list[Statement], *, selects_labels: bool) -> list[str]:
    """The statements of a read under the plain filter that name a label column: one that
    tests it, or, unless the read selects the label columns whatever its scope
    (`_Plane.selects_labels`), one that selects it."""
    return [
        s.query[:200]
        for s in stmts
        if _conditioned(s.query) or (not selects_labels and _LABEL_COLUMN.search(s.query))
    ]


@pytest.mark.slow
@pytest.mark.parametrize("plane", sorted(_PLANES))
def test_a_lapsed_removal_hides_the_row_of_each_labelled_table(
    plane: str, control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """The read leaves the row out for a reader who does not hold the removed namespace, and
    one of its statements over the table tests the removals (`tested`); a reader who holds
    it, and a reader of another org with the same names and no removal entry, read the row
    under the plain filter, whose statements over the table test no label column and
    select one only for a read that selects them whatever its scope (`_labelled_plain`)."""
    _skip_under_postgres(control_plane_url)
    p = _PLANES[plane]
    label = plane.replace("_", "-")
    org, tag = unique_org(f"label-lapse-{label}"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    p.write(
        control_plane_url,
        mint_test_token(org=org, namespaces=[target], roles=["admin"]),
        org,
        target,
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=[p.role])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=[p.role])

    def read(token: str, at: str = org) -> dict[str, httpx.Response]:
        r = post(control_plane_url, token, p.op, {"org": at, "namespace": target, **p.body})
        assert r.status_code == 200, r.text[:300]
        return {p.op: r}

    def served(token: str, at: str = org) -> bool:
        return p.served(read(token, at)[p.op].json())

    wait_until(lambda: served(lacking), max_wait=30.0, description=f"the {plane} row served")
    p.seed(ch_client, org, target, _ENTRY.format(removed=removed))
    removed_at = _removals(ch_client, org, target, removed)
    wait_until(
        lambda: not served(lacking), max_wait=_ADOPTED_S, description=f"the lapsed {plane} hidden"
    )
    _adopted_everywhere(removed_at)
    carried = _carried(ch_client, read(lacking), frozenset({p.table}))[p.op]
    assert any(carried) is p.tested, (plane, carried)

    calls = read(holding)
    assert p.served(calls[p.op].json()), plane
    stmts = _over(ch_client, calls, frozenset({p.table}))[p.op]
    assert not _labelled_plain(stmts, selects_labels=p.selects_labels), plane

    other = unique_org(f"label-plain-{label}")
    p.write(
        control_plane_url,
        mint_test_token(org=other, namespaces=[target], roles=["admin"]),
        other,
        target,
    )
    plain = mint_test_token(org=other, namespaces=[target], roles=[p.role])
    wait_until(
        lambda: served(plain, other), max_wait=30.0, description=f"the other org's {plane} row"
    )
    stmts = _over(ch_client, read(plain, other), frozenset({p.table}))[p.op]
    assert stmts and not _labelled_plain(stmts, selects_labels=p.selects_labels), plane


def _record_reads(base: str, token: str, org: str, ns: str, record_id: str) -> dict[str, bool]:
    """Whether memory.record.query, at present and at a world time after the record
    started, and memory.record.history serve the record `record_id`."""
    at = {"org": org, "namespace": ns}
    query = {**at, "schema_name": _SCHEMA["name"]}
    calls = {
        "query": post(base, token, "memory.record.query", query),
        "query_as_of": post(
            base, token, "memory.record.query", {**query, "as_of": "2100-01-01T00:00:00Z"}
        ),
        "history": post(base, token, "memory.record.history", {**at, "record_id": record_id}),
    }
    for name, r in calls.items():
        assert r.status_code == 200, (name, r.text[:300])
    return {
        name: any(row["record_id"] == record_id for row in r.json()["rows"])
        for name, r in calls.items()
    }


@pytest.mark.slow
def test_a_lapsed_removal_its_writers_row_takes_after_the_record_hides_the_record(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A record written over its writer's memory row at the key while the row carries no
    entry, then a newer version of that row carrying a lapsed one. The record stores no
    entry, yet memory.record.query, at present and at a world time, and
    memory.record.history serve it to no reader who does not hold the removed namespace:
    while it is its key's active record they judge it by its writer's row too. A reader
    who holds the removed namespace reads it."""
    _skip_under_postgres(control_plane_url)
    org, tag = unique_org("label-lapse-writer"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    removed_at = _removals(ch_client, org, target, removed)
    admin = mint_test_token(org=org, namespaces=[target], roles=["admin"])
    _set(control_plane_url, admin, org, target, _KEY)
    record_id = _write_record(control_plane_url, admin, org, target)
    # The entry is seeded on the written row: a row written after the seed would not carry it.
    wait_until(
        lambda: _written(ch_client, org, target, _KEY),
        max_wait=60.0,
        description="the memory's vector written",
    )
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    every = dict.fromkeys(("query", "query_as_of", "history"), True)
    assert _record_reads(control_plane_url, lacking, org, target, record_id) == every

    _seed_version(ch_client, org, target, _KEY, _ENTRY.format(removed=removed), gone=False)

    wait_until(
        lambda: not any(_record_reads(control_plane_url, lacking, org, target, record_id).values()),
        max_wait=_ADOPTED_S,
        description="the record whose writer's row took the lapsed entry hidden",
    )
    _adopted_everywhere(removed_at)
    assert _record_reads(control_plane_url, holding, org, target, record_id) == every


# The read of the rows a hypothesis's status is derived from (`reads.kind_heads`), which
# selects each row's label columns whatever the caller reads: whether an experiment counts
# for a hypothesis compares the removals both carry, and a row the request is served is
# noted with its label for the request's audit row (`audit_label.note`).
_KIND_HEADS = re.compile(
    r"AS head_value,\s*reach_removed,\s*source_class,\s*namespace,\s*input_namespaces,"
    r"\s*label_set_id\s+FROM loom\.memory FINAL"
)


@pytest.mark.slow
def test_the_kind_heads_select_their_removals_and_test_none_under_the_plain_filter(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """In an org with no removal entry, each op that reads the rows a hypothesis's status is
    derived from selects their removals and label set in that read's select list alone, and
    none of its statements over memory rows tests a label column."""
    _skip_under_postgres(control_plane_url)
    org, ns = unique_org("label-plain-kinds"), f"k-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=org, namespaces=[ns], roles=["admin"])
    hypothesis, experiment = "hyp:plan-latency", "exp:plan-run"

    def call(op: str, **body: Any) -> httpx.Response:
        r = post(
            control_plane_url, token, op, {"org": org, "namespace": ns, "agent": "bot", **body}
        )
        assert r.status_code == 200, f"{op}: {r.text[:300]}"
        return r

    call("hypothesis.record", memory_key=hypothesis, name="plan latency", claim=_TEXT)
    calls = {
        "experiment.record": call(
            "experiment.record",
            memory_key=experiment,
            name="plan run",
            tried="Replayed the plan review",
            status="done",
            tests=[{"key": hypothesis, "outcome": "refutes"}],
        ),
        "memory.link": call(
            "memory.link", from_key=experiment, to_key=hypothesis, relation="refutes"
        ),
        "memory.chain": call("memory.chain", memory_key=hypothesis),
        "memory.set_aside": call("memory.set_aside", memory_key=hypothesis, reason="priority"),
    }
    for op, stmts in _over(ch_client, calls, _MEMORY).items():
        heads = [s.query for s in stmts if _KIND_HEADS.search(s.query)]
        assert heads, op
        for query in heads:
            listed, _, rest = query.partition("FROM loom.memory FINAL")
            columns = _LABEL_COLUMN.findall(listed)
            assert columns == ["reach_removed", "label_set_id"], (op, query[:300])
            assert not _LABEL_COLUMN.search(rest), (op, query[:300])
        assert not [s.query[:200] for s in stmts if _conditioned(s.query)], op


def _postgres_dsn(base: str) -> str:
    """The Postgres a case seeds the authority's rows in; skips under the ClickHouse
    authority, or with no LOOM_PG_DSN."""
    with httpx.Client(base_url=base, timeout=30.0) as c:
        health = c.get("/v1/health")
    assert health.status_code == 200, health.text
    if health.json()["storage_authority"] != "postgres":
        pytest.skip("the authority's heads are Postgres rows only under that authority")
    dsn = os.environ.get("LOOM_PG_DSN")
    if not dsn:
        pytest.skip("LOOM_PG_DSN names no Postgres to seed the head in")
    return dsn


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_authoritys_head_from_its_keyed_and_id_reads(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Under the Postgres authority the key and id reads answer from `memory_current`,
    whose head reads bind the condition. A head that carries a lapsed entry, and a head
    whose entry names an erased namespace, read as missing to a reader who does not hold
    the entry. A reader who holds the removed namespace reads the head, and so does a
    reader of an org with no removal entry. An unread summary hides the head from the
    reader who holds the entry too."""
    dsn = _postgres_dsn(control_plane_url)
    org, tag = unique_org("label-lapse-pg"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    other, erased = f"o-{tag}", f"e-{tag}"
    entry, erased_entry = _ENTRY.format(removed=removed), _ENTRY.format(removed=erased)
    # The incarnations are ClickHouse rows under either authority.
    _erase(ch_client, org, erased)
    asyncio.run(
        _pg(dsn, (_PG_REMOVAL, (org, target, removed)), (_PG_REMOVAL, (org, other, erased)))
    )
    writers = _writers(mint_test_token, org, target, other)
    ids = {
        key: _set(control_plane_url, writers[ns], org, ns, key)
        for ns, key in ((target, _KEY), (other, _ERASED))
    }
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    erasing = mint_test_token(org=org, namespaces=[other, erased], roles=["viewer"])
    assert _finds(_keyed_calls(control_plane_url, lacking, org, target, ids[_KEY])) == _BOTH
    asyncio.run(
        _pg(
            dsn,
            (_PG_ENTRY, (org, target, _KEY, entry)),
            (_PG_ENTRY, (org, other, _ERASED, erased_entry)),
        )
    )

    wait_until(
        lambda: not _found_by_key(control_plane_url, lacking, org, target),
        max_wait=_ADOPTED_S,
        description="the lapsed head hidden",
    )
    reads = {
        "lacking": _keyed_calls(control_plane_url, lacking, org, target, ids[_KEY]),
        "erasing": _keyed_calls(control_plane_url, erasing, org, other, ids[_ERASED], _ERASED),
        "holding": _keyed_calls(control_plane_url, holding, org, target, ids[_KEY]),
    }
    found = {name: _finds(calls) for name, calls in reads.items()}
    assert found == {"lacking": set(), "erasing": set(), "holding": _BOTH}

    plain_org = unique_org("label-plain-pg")
    plain_writer = mint_test_token(org=plain_org, namespaces=[target], roles=["writer"])
    plain_id = _set(control_plane_url, plain_writer, plain_org, target, _KEY)
    assert (
        _finds(_keyed_calls(control_plane_url, plain_writer, plain_org, target, plain_id)) == _BOTH
    )

    # An unread summary (more entries than one read takes) hides the head from the reader
    # who holds the entry too.
    asyncio.run(_pg(dsn, (_PG_PADDING, (org, target, f"pad-{tag}-", _REMOVALS_MAX + 1))))
    padded_at = time.monotonic()

    wait_until(
        lambda: not _found_by_key(control_plane_url, holding, org, target),
        max_wait=_ADOPTED_S,
        description="the summary unread",
    )
    _adopted_everywhere(padded_at)
    assert _finds(_keyed_calls(control_plane_url, holding, org, target, ids[_KEY])) == set()


@pytest.mark.slow
def test_a_lapsed_removal_hides_the_authoritys_working_memory_block(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Under the Postgres authority a block holds the label columns as columns, and a get
    applies the condition to the block it fetched: a block that carries a lapsed entry
    reads as missing to a reader who does not hold the removed namespace."""
    dsn = _postgres_dsn(control_plane_url)
    org, tag = unique_org("label-lapse-block"), uuid.uuid4().hex[:6]
    target, removed = f"t-{tag}", f"r-{tag}"
    at = {"org": org, "namespace": target, "agent": "bot"}
    writer = mint_test_token(org=org, namespaces=[target], roles=["writer"])
    ok(control_plane_url, writer, "working_memory.set", {**at, "content": _TEXT, **_OUTSIDE})
    lacking = mint_test_token(org=org, namespaces=[target], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[target, removed], roles=["viewer"])
    assert _found(post(control_plane_url, lacking, "working_memory.get", at))
    entry = _ENTRY.format(removed=removed)
    asyncio.run(_pg(dsn, (_PG_REMOVAL, (org, target, removed)), (_PG_BLOCK, (org, target, entry))))

    def hidden() -> bool:
        return not _found(post(control_plane_url, lacking, "working_memory.get", at))

    wait_until(hidden, max_wait=_ADOPTED_S, description="the lapsed block hidden")
    assert _found(post(control_plane_url, holding, "working_memory.get", at))
