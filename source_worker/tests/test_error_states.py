"""A mapping's error states, over a protocol server's tools and over HTTP: an answer that
matches one ends the turn in that state before any later call, ahead of the class the
transport gives it, and `upstream_disabled` reaches only a server that takes it."""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import httpx
import pytest
from loom_source_worker.readers.http_mapped import HttpSite
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import SourceReader
from mapped_fakes import (
    DIGEST,
    HTTP_MAPPING,
    Bound,
    Caller,
    Origin,
    PagesApi,
    PageTools,
    bound_to,
    errored,
    page_record,
    profile,
    structured,
    tool_mapping,
    tool_reader,
)
from turn_fakes import Loom

_ACTION = "An admin turns API access on in the workspace settings."
_STATES = [
    {"matcher": {"is_error": True, "text_prefix": "Token revoked"}, "state": "needs_reconnect"},
    {"matcher": {"is_error": True, "text_prefix": "Quota"}, "state": "rate_limited"},
    {
        "matcher": {"is_error": True, "text_prefix": "API disabled"},
        "state": "upstream_disabled",
        "action": _ACTION,
    },
]


class _Upstream:
    """One upstream of two listed documents, `one` and `two`, over `transport`, whose
    fetch of `one` answers an error with `text`: an error tool result, or an HTTP answer
    of `status` with `text` as its body. `log` names each call it got, in order."""

    def __init__(self, transport: str, text: str, status: int = 403) -> None:
        self.transport = transport
        if transport == "tool":
            pages = PageTools(["one", "two"])
            pages.answers["get"] = lambda arguments: (
                errored(text)
                if arguments["id"] == "one"
                else structured(page_record(arguments["id"]))
            )
            self._tools = Caller(pages)
        else:
            api = PagesApi(["one", "two"])
            api.refusals["/v1/pages/one"] = httpx.Response(status, text=text)
            self._origin = Origin(api)

    def log(self) -> list[str]:
        if self.transport == "tool":
            return [
                f"{name} {arguments.get('id', '')}".strip() for name, arguments in self._tools.calls
            ]
        return self._origin.targets()

    def reader(self, **changed: Any) -> SourceReader:
        """The reader of a mapping with `_STATES`, and `changed` over its keys."""
        if self.transport == "tool":
            raw = tool_mapping(**{"error_states": _STATES, **changed})
            return tool_reader(self._tools, raw)
        raw = {**copy.deepcopy(HTTP_MAPPING), "error_states": _STATES, **changed}
        held = profile("http_mapped", raw)
        return HttpSite(held, **self._origin.options()).reader(bound_to("http_mapped", raw))


async def _turn(reader: SourceReader, features: list[str] | None) -> tuple[Loom, TurnReport]:
    loom = Loom(reader="mapped")
    loom.features = features
    report = await run_turn(
        loom,
        Bound(reader),
        readers=["mapped"],
        digests=[DIGEST],
        limits=SyncLimits(),
        now=asyncio.get_running_loop().time,
    )
    return loom, report


def _first_calls(transport: str) -> list[str]:
    """The calls up to the fetch of `one`: the listing, then that fetch."""
    if transport == "tool":
        return ["list", "get one"]
    return ["/v1/pages", "/v1/pages/one"]


@pytest.mark.parametrize("transport", ["tool", "http"])
@pytest.mark.parametrize(
    ("text", "features", "error"),
    [
        ("Token revoked for this workspace", None, "reconnect_required"),
        ("Quota exhausted until tomorrow", None, "rate_limited"),
        ("API disabled for this workspace", ["upstream_disabled"], "upstream_disabled"),
        ("API disabled for this workspace", ["put_dates"], "upstream_unavailable"),
        ("API disabled for this workspace", None, "upstream_unavailable"),
    ],
)
async def test_an_answer_in_an_error_state_ends_the_turn_in_it(
    transport: str, text: str, features: list[str] | None, error: str
) -> None:
    """Fails when an answer that matches an error state costs one document instead of
    ending the turn, ends it on another code, calls the upstream again, or sends
    `disabled_action` to a server that does not list `upstream_disabled`. An HTTP 403
    that matches is never read as `denied`."""
    upstream = _Upstream(transport, text)
    loom, report = await _turn(upstream.reader(), features)

    assert report.error == error and report.counts["failed"] == 0
    assert upstream.log() == _first_calls(transport)
    (last,) = [commit for commit in loom.sent("commit") if commit["done"]]
    assert last["error"] == error
    if error == "upstream_disabled":
        assert last["disabled_action"] == _ACTION
    else:
        assert "disabled_action" not in last
    assert text not in repr(loom.ops)


@pytest.mark.parametrize("transport", ["tool", "http"])
async def test_the_first_state_that_matches_wins(transport: str) -> None:
    both = {"matcher": {"is_error": True, "text_prefix": "API"}, "state": "rate_limited"}
    upstream = _Upstream(transport, "API disabled for this workspace")
    reader = upstream.reader(error_states=[both, *_STATES])
    _, report = await _turn(reader, ["upstream_disabled"])
    assert report.error == "rate_limited"


@pytest.mark.parametrize(
    ("transport", "denied", "status", "reason"),
    [
        ("tool", None, 403, "protocol"),
        ("tool", "Forbidden", 403, "denied"),
        ("http", None, 403, "denied"),
        ("http", None, 500, "upstream_unavailable"),
    ],
)
async def test_an_answer_no_state_matches_keeps_its_class(
    transport: str, denied: str | None, status: int, reason: str
) -> None:
    """Fails when an error answer that matches no state ends the turn when it concerns
    one document, or loses the class it has: a mapped denial and an HTTP 403 cost the
    document, as does a tool error, and an HTTP outage costs it under
    `upstream_unavailable`."""
    upstream = _Upstream(transport, "Forbidden: this page is archived", status)
    changed = {"denied": {"is_error": True, "text_prefix": denied}} if denied else {}
    loom, report = await _turn(upstream.reader(**changed), ["upstream_disabled"])
    assert (report.error, report.counts["failed"], report.counts["uploaded"]) == ("", 1, 1)
    assert report.failed_reasons == {reason: 1}
    assert upstream.log()[-1] == ("get two" if transport == "tool" else "/v1/pages/two")
