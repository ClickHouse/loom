"""A version 2 mapping's removals: the turn retires a copy on what its reader reports of a
removal only once the claim names the word that proves it, `removal_evidence` for a
tombstone or the mapped not-found answer and `complete_enumeration` for a copy a complete
listing leaves unnamed."""

from __future__ import annotations

from typing import Any

import pytest
from loom_source_worker.sync import COMPLETE_ENUMERATION, REMOVAL_EVIDENCE
from mapped_fakes import errored, structured
from test_mcp_mapped_v2 import _mapping, _Pages, _reader, _record, _Tools
from test_sync_engine import _Backend, _Server, _turn

# The claim's `proven`: a server one release behind names none.
_PROOFS = [
    pytest.param(None, False, id="named-none"),
    pytest.param(["listing"], False, id="unproven"),
    pytest.param(["listing", REMOVAL_EVIDENCE], True, id="proven"),
]


async def _synced(raw: dict[str, Any], pages: _Pages, proven: list[str] | None) -> _Server:
    """The server after one turn of `raw` over `pages`, holding `d1` at a revision the
    listing no longer names and `d2` at the one it names."""
    server = _Server()
    server.proven = proven
    server.hold("d1", "r0", "Text d1.")
    server.hold("d2", "r1", "Text d2.")
    await _turn(server, _Backend(_reader(_Tools(pages), raw)))
    return server


@pytest.mark.parametrize(("proven", "retires"), _PROOFS)
async def test_a_listed_tombstone_retires_a_copy_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when an item the listing marks removed retires its copy before the claim
    names `removal_evidence`, or keeps it once the claim does."""
    raw = _mapping()
    raw["list"]["tombstone"] = {"path": "$.state", "equals": ["deleted"]}
    pages = _Pages([])
    listed = [{"id": "d1", "rev": "r1", "state": "deleted"}, {"id": "d2", "rev": "r1"}]
    pages.answers["list"] = lambda arguments: structured({"data": listed, "next_token": None})
    server = await _synced(raw, pages, proven)
    assert server.observed() == ([("d1", "gone")] if retires else [])
    assert ("d1" in server.copies) is not retires and "d2" in server.copies


@pytest.mark.parametrize(("proven", "retires"), _PROOFS)
async def test_a_fetched_tombstone_retires_a_copy_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when a record its fetch marks removed retires its copy before the claim
    names `removal_evidence`, or keeps it, counted failed, once the claim does."""
    raw = _mapping()
    raw["fetch"]["tombstone"] = {"path": "$.state", "equals": ["archived"]}
    pages = _Pages(["d1", "d2"])
    pages.answers["get"] = lambda arguments: structured({**_record("d1"), "state": "archived"})
    server = await _synced(raw, pages, proven)
    assert server.observed() == ([("d1", "gone")] if retires else [])
    assert server.commits[-1].get("failed_reasons", {}) == ({} if retires else {"not_found": 1})


@pytest.mark.parametrize(("proven", "retires"), _PROOFS)
async def test_the_mapped_not_found_answer_retires_a_copy_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when the not-found answer a version 2 mapping declares retires a copy before
    the claim names `removal_evidence`, or when the turn asks the upstream again about
    it before then."""
    raw = _mapping()
    raw["removed"] = {
        "mode": "fetch_not_found",
        "not_found": {"is_error": True, "text_prefix": "Gone"},
    }
    pages = _Pages(["d1", "d2"])
    pages.answers["get"] = lambda arguments: errored("Gone: d1")
    tools = _Tools(pages)
    server = _Server()
    server.proven = proven
    server.hold("d1", "r0", "Text d1.")
    await _turn(server, _Backend(_reader(tools, raw)))
    assert server.observed() == ([("d1", "gone")] if retires else [])
    asked = [arguments for name, arguments in tools.calls if name == "get"]
    assert len(asked) == (2 if retires else 1) + 1  # and the fetch of d2


@pytest.mark.parametrize(
    ("proven", "retires"),
    [
        pytest.param(None, False, id="named-none"),
        pytest.param(["listing", REMOVAL_EVIDENCE], False, id="unproven"),
        pytest.param(["listing", COMPLETE_ENUMERATION], True, id="proven"),
    ],
)
async def test_a_complete_listing_retires_what_it_leaves_unnamed_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when a copy a version 2 mapping's complete listing no longer names is
    retired before the claim names `complete_enumeration`, or kept once it does."""
    server = _Server()
    server.proven = proven
    server.hold("old", "r1", "Text old.")
    await _turn(server, _Backend(_reader(_Tools(_Pages(["one"])), _mapping())))
    assert server.observed() == ([("old", "absent")] if retires else [])
