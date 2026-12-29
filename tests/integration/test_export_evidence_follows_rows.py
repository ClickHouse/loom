"""memory.export_evidence against a server leaves out what names a row its caller does not
read. For a reader who does not hold the namespace removed from a row's label, it leaves out
the typed link with that row at an end, the chunk cut from it and the digest that repeats
it, and it drops the row's key from the links of a chunk it serves. A page reads on past the
items it leaves out, so no page is empty or names one in its cursor. A reader who holds the
removed namespace reads every item. Once a writer who holds that namespace deletes the row,
its tombstone carries the row's label: the reader who does not hold it still reads neither
the link nor the chunk, and `memory.backlinks` lists no link to the row. A token bound to
one user is refused: the export answers namespace-scoped callers only.

The removal entry is seeded straight to the store, as in
tests/integration/test_label_lapse_reads.py. Skips without LOOM_BASE_URL and LOOM_CH_HOST,
and under the Postgres authority, whose heads the seed does not reach.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from tests.integration._eventually import wait_until
from tests.integration._resources import unique_org
from tests.integration.test_copy_rules_stored import ok, post
from tests.integration.test_label_lapse_reads import _ADOPTED_S, _removals, _skip_under_postgres

_AGENT, _USER = "a", "u1"
# (session, key, value) of each row; `lapsed` later carries a removal.
_ROWS = (
    ("s1", "prefs", "Short answers suit the weekly review."),
    ("s1", "plan", "The beta ships after the spring freeze."),
    ("s3", "lapsed", "The vendor contract renews every year."),
)
# (from_key, to_key) of each typed link.
_LINKS = (("plan", "lapsed"), ("prefs", "plan"))
# (chunk_index, parent_memory_key, memory_keys, content) of each chunk of session `c1`.
_CHUNKS = (
    (0, "prefs", ["prefs", "lapsed"], "Short answers came up in the review."),
    (1, "lapsed", [], "The vendor contract came up again."),
    (2, "", [], "The review closed early."),
)


def _world(base: str, token: str, org: str, ns: str) -> None:
    """The rows, the links between them, and the chunks and digests that name them."""
    at = {"org": org, "namespace": ns, "agent": _AGENT}
    for session, key, value in _ROWS:
        body = {**at, "user_id": _USER, "session_id": session, "memory_key": key, "value": value}
        ok(base, token, "memory.set", body)
    for from_key, to_key in _LINKS:
        body = {"org": org, "namespace": ns, "from_key": from_key, "to_key": to_key}
        ok(base, token, "memory.link", body | {"relation": "supports"})
    chunks = [
        {
            "session_id": "c1",
            "chunk_index": index,
            "user_id": _USER,
            "parent_memory_key": parent,
            "memory_keys": keys,
            "content": content,
        }
        for index, parent, keys, content in _CHUNKS
    ]
    digests = [
        {
            "session_id": session,
            "user_id": _USER,
            "summary_text": value,
            "key_facts": [value],
            "derived_from": [key],
        }
        for session, key, value in _ROWS
        if key != "plan"
    ]
    wrote = ok(base, token, "memory.import_evidence", {**at, "chunks": chunks, "digests": digests})
    assert (wrote["chunks_written"], wrote["links_written"], wrote["digests_written"]) == (3, 2, 2)


def _pages(base: str, token: str, org: str, ns: str, kind: str) -> list[list[tuple[Any, ...]]]:
    """Every page of `kind` (`edges` or `chunks`) at one item a page, each item as its
    identity, and a chunk with its linked keys."""
    pages: list[list[tuple[Any, ...]]] = []
    cursor = ""
    while True:
        body = {"org": org, "namespace": ns, "kind": kind, "limit": 1, "cursor": cursor}
        page = ok(base, token, "memory.export_evidence", body)
        pages.append(
            [
                (e["from_key"], e["to_key"])
                if kind == "edges"
                else (e["session_id"], e["chunk_index"], sorted(e["memory_keys"]))
                for e in page[kind]
            ]
        )
        if not page["has_more"]:
            return pages
        cursor = page["next_cursor"]


def _digests(base: str, token: str, org: str, ns: str) -> list[str]:
    body = {"org": org, "namespace": ns, "kind": "digests"}
    return [d["session_id"] for d in ok(base, token, "memory.export_evidence", body)["digests"]]


# What a reader of every row reads.
_EVERY = (
    [[("plan", "lapsed")], [("prefs", "plan")]],
    [[("c1", 0, ["lapsed", "prefs"])], [("c1", 1, [])], [("c1", 2, [])]],
    ["s1", "s3"],
)
# What a reader who does not hold the removal on `lapsed` reads: each page holds one item,
# read past the link and the chunk left out.
_WITHOUT_LAPSED = (
    [[("prefs", "plan")]],
    [[("c1", 0, ["prefs"])], [("c1", 2, [])]],
    ["s1"],
)


@pytest.mark.slow
def test_a_row_the_caller_does_not_read_takes_its_links_chunks_and_digests_out_of_the_export(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    base = control_plane_url
    _skip_under_postgres(base)
    tag = uuid.uuid4().hex[:6]
    org, ns, removed = unique_org("export-follows-rows"), f"ev-{tag}", f"r-{tag}"
    _world(base, mint_test_token(org=org, namespaces=[ns], roles=["writer"]), org, ns)
    lacking = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    holding = mint_test_token(org=org, namespaces=[ns, removed], roles=["viewer"])

    def served(token: str) -> tuple[Any, ...]:
        return (
            _pages(base, token, org, ns, "edges"),
            _pages(base, token, org, ns, "chunks"),
            _digests(base, token, org, ns),
        )

    wait_until(lambda: served(lacking) == _EVERY, max_wait=15.0, description="every item served")
    # A newer version of the `lapsed` row carrying the removal, and the removal's row.
    ch_client.command(
        "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
        " [{entry:String}] AS reach_removed) FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
        parameters={"org": org, "ns": ns, "key": "lapsed", "entry": f"{removed}#0:default_label"},
    )
    _removals(ch_client, org, ns, removed)
    wait_until(
        lambda: served(lacking) == _WITHOUT_LAPSED,
        max_wait=_ADOPTED_S,
        description="the links, chunks and digests of the lapsed row left out",
    )
    assert served(holding) == _EVERY

    # Deleted by a writer who reads it, the row stays hidden by its tombstone's label. Once
    # the reader who holds the removal no longer reads the deleted row's digest, the reader
    # who does not still reads neither the link to the row nor the chunk cut from it.
    deleter = mint_test_token(org=org, namespaces=[ns, removed], roles=["writer"])
    at = {"org": org, "namespace": ns, "agent": _AGENT, "user_id": _USER, "session_id": "s3"}
    assert ok(base, deleter, "memory.delete", {**at, "memory_key": "lapsed"})["tombstoned"]
    wait_until(
        lambda: served(holding) == (*_EVERY[:2], ["s1"]),
        max_wait=15.0,
        description="the digest of the deleted row left out",
    )
    assert served(lacking) == _WITHOUT_LAPSED
    body = {"org": org, "namespace": ns, "agent": _AGENT, "memory_key": "plan"}
    linked = ok(base, lacking, "memory.backlinks", body)
    assert [link["memory_key"] for link in linked["links_in"] + linked["links_out"]] == ["prefs"]

    bound = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], read_user_id=_USER)
    refused = post(base, bound, "memory.export_evidence", {"org": org, "namespace": ns})
    assert refused.status_code == 403, refused.text
