"""A version 2 mapping's removals: the turn retires a copy on what its reader reports of a
removal only once the claim names the word that proves it, `removal_evidence` for a
tombstone or the mapped not-found answer and `complete_enumeration` for a copy a complete
listing leaves unnamed. The conformance harness proves both words on such a mapping's
recording, and fails `removal_evidence` for one that reads a transient fault as gone."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from conformance_fakes import outcome, qualified, subject
from loom_source_worker.sync import COMPLETE_ENUMERATION, REMOVAL_EVIDENCE
from mapped_fakes import (
    Caller,
    PageTools,
    errored,
    page_record,
    structured,
    tool_mapping,
    tool_reader,
)
from test_sync_engine import _Backend, _Server, _turn

# The claim's `proven`: a server one release behind names none.
_PROOFS = [
    pytest.param(None, False, id="named-none"),
    pytest.param(["listing"], False, id="unproven"),
    pytest.param(["listing", REMOVAL_EVIDENCE], True, id="proven"),
]


async def _synced(raw: dict[str, Any], pages: PageTools, proven: list[str] | None) -> _Server:
    """The server after one turn of `raw` over `pages`, holding `d1` at a revision the
    listing no longer names and `d2` at the one it names."""
    server = _Server()
    server.proven = proven
    server.hold("d1", "r0", "Text d1.")
    server.hold("d2", "r1", "Text d2.")
    await _turn(server, _Backend(tool_reader(Caller(pages), raw)))
    return server


@pytest.mark.parametrize(("proven", "retires"), _PROOFS)
async def test_a_listed_tombstone_retires_a_copy_only_once_proven(
    proven: list[str] | None, retires: bool
) -> None:
    """Fails when an item the listing marks removed retires its copy before the claim
    names `removal_evidence`, or keeps it once the claim does."""
    raw = tool_mapping()
    raw["list"]["tombstone"] = {"path": "$.state", "equals": ["deleted"]}
    pages = PageTools([])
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
    raw = tool_mapping()
    raw["fetch"]["tombstone"] = {"path": "$.state", "equals": ["archived"]}
    pages = PageTools(["d1", "d2"])
    pages.answers["get"] = lambda arguments: structured({**page_record("d1"), "state": "archived"})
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
    raw = tool_mapping()
    raw["removed"] = {
        "mode": "fetch_not_found",
        "not_found": {"is_error": True, "text_prefix": "Gone"},
    }
    pages = PageTools(["d1", "d2"])
    pages.answers["get"] = lambda arguments: errored("Gone: d1")
    tools = Caller(pages)
    server = _Server()
    server.proven = proven
    server.hold("d1", "r0", "Text d1.")
    await _turn(server, _Backend(tool_reader(tools, raw)))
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
    await _turn(server, _Backend(tool_reader(Caller(PageTools(["one"])), tool_mapping())))
    assert server.observed() == ([("old", "absent")] if retires else [])


# What a mapping's recording lists after the first page, and the fetches it answers, in
# the epoch after `c` was removed.
_Removal = tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]
_SCOPE = "space"
_KEPT = {"a": structured(page_record("a"))}


def _listed_tombstone(raw: dict[str, Any]) -> _Removal:
    raw["list"]["tombstone"] = {"path": "$.state", "equals": ["deleted"]}
    return [{"id": "c", "rev": "r2", "state": "deleted"}], _KEPT


def _fetched_tombstone(raw: dict[str, Any]) -> _Removal:
    raw["fetch"]["tombstone"] = {"path": "$.state", "equals": ["archived"]}
    archived = structured({**page_record("c"), "state": "archived"})
    return [{"id": "c", "rev": "r2"}], {**_KEPT, "c": archived}


def _not_found(prefix: str) -> Callable[[dict[str, Any]], _Removal]:
    """A mapping whose not-found answer is an error that starts with `prefix`."""

    def declare(raw: dict[str, Any]) -> _Removal:
        raw["removed"] = {
            "mode": "fetch_not_found",
            "not_found": {"is_error": True, "text_prefix": prefix},
        }
        return [], {**_KEPT, "c": errored(f"{prefix}: no page has the id c")}

    return declare


def _exchange(name: str, arguments: dict[str, Any], result: dict[str, Any]) -> str:
    return json.dumps(
        {"name": name, "arguments": arguments, "result": {"isError": False, **result}}
    )


def _recorded(pair: Path, declare: Callable[[dict[str, Any]], _Removal]) -> None:
    """A spec of the mapping `declare` makes, claiming both proof words, with its recording
    under `pair`: `e0` lists `a` and `b`, then `c`; in `e1`, `c` was removed."""
    raw = tool_mapping()
    rest, read = declare(raw)
    # As `mapped_fakes.tool` defines them, so the mapping's pinned digests match.
    tools = [
        {
            "name": name,
            "inputSchema": {"type": "object"},
            "outputSchema": {"type": "object"},
            "annotations": {"readOnlyHint": True},
        }
        for name in ("list", "get")
    ]
    first = {"data": [{"id": "a", "rev": "r1"}, {"id": "b", "rev": "r1"}], "next_token": "2"}
    epochs = {"e0": ([{"id": "c", "rev": "r1"}], {}), "e1": (rest, read)}
    for epoch, (last, records) in epochs.items():
        folder = pair / "fixtures" / epoch
        folder.mkdir(parents=True)
        (folder / "tools.json").write_text(json.dumps(tools))
        (folder / "list-1.json").write_text(_exchange("list", {"space": _SCOPE}, structured(first)))
        second = structured({"data": last, "next_token": None})
        listed = _exchange("list", {"space": _SCOPE, "cursor": "2"}, second)
        (folder / "list-2.json").write_text(listed)
        for document_id, result in records.items():
            fetched = _exchange("get", {"id": document_id}, result)
            (folder / f"get-{document_id}.json").write_text(fetched)
    expect = {"ids": ["a", "b", "c"], "deleted": "c", "unchanged": ["a"]}
    manifest = {"version": 1, "transport": "mcp", "scope": _SCOPE, "expect": expect}
    (pair / "fixtures" / "manifest.json").write_text(json.dumps(manifest))
    spec = {"mapping": raw, "scope": _SCOPE, "words": [REMOVAL_EVIDENCE, COMPLETE_ENUMERATION]}
    (pair / "spec.json").write_text(json.dumps(spec))


@pytest.mark.parametrize(
    "declare",
    [
        pytest.param(_listed_tombstone, id="listed-tombstone"),
        pytest.param(_fetched_tombstone, id="fetched-tombstone"),
        pytest.param(_not_found("Gone"), id="not-found"),
    ],
)
async def test_the_harness_proves_a_version_2_mappings_removals(
    tmp_path: Path, declare: Callable[[dict[str, Any]], _Removal]
) -> None:
    """Fails when the conformance harness cannot prove `removal_evidence` or
    `complete_enumeration` for a version 2 mapping that declares its removals: the turn
    would retire nothing such a mapping reports, ever."""
    _recorded(tmp_path, declare)
    result = await qualified(subject(tmp_path))
    assert outcome(result, REMOVAL_EVIDENCE) == ("proven", "")
    assert outcome(result, COMPLETE_ENUMERATION) == ("proven", "")


async def test_a_not_found_answer_an_outage_matches_proves_no_removal(tmp_path: Path) -> None:
    """Fails when a version 2 mapping whose not-found answer an upstream's 503 matches as
    well is proven: a lookup that fails for a moment must not read as a removal."""
    _recorded(tmp_path, _not_found("Error"))
    result = await qualified(subject(tmp_path))
    assert outcome(result, REMOVAL_EVIDENCE) == ("failed", "transient_gone:server_error")
