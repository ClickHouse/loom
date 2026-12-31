"""One tracker binding read over its external database and over Loom's store, on ClickHouse
(the record: tests/integration/_tracker_store_binding.py).

- Every contract op answers alike over both stores but for `EXPECTED_CHANGES`, each of
  which occurs, release membership included: Loom's store reads it from the issues'
  links to the release boards, with their status and fix version, and the external
  database from its `release_items`. Left out: `tracker.similar` and `tracker.duplicate_check`, which rank
  with Loom's search over Loom's store and with the tracker's own legs over the external
  database, by design; `tracker.test_signal`, which reads a CI history neither store
  holds here; and `tracker.contract`, which reads no item: its catalogue is the
  deployment's, and its readiness on a binding comes from the contract report of the
  store the binding reads, the external database's checked schema or Loom's spec, so it
  differs by design.
- A switch back to the external database is served from the very next request with the
  answers it gave before, and each switch leaves one `tracker.source.store_switch` audit
  row in each tracker namespace, in order.
- A principal that does not administer every namespace of the binding, or one of another
  org, switches nothing: the binding's store and spec stay as they were, and no audit row
  is written.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest

from tests.integration._tracker_store_binding import (
    NUMBERS,
    ONLY_EXTERNAL,
    REPO,
    Binding,
    switch,
    to_loom,
)

pytestmark = [
    pytest.mark.usefixtures("ch_target_required"),
    pytest.mark.lite_differs("creates ClickHouse users; chDB runs every statement as its one user"),
]

_BOTH_ENDS = (
    "fixed defect: an edge between two items of one request is read from both ends over"
    " Loom's store, while the external read keeps it on the end it starts from only"
)
_MOVED = (
    "fixed defect: a link to an item's address from before a move resolves through Loom's"
    " address aliases, while the external edge names the old `source_id` and the database"
    " records no move"
)
_NO_CANDIDATES = (
    "by design: the links worker computes no candidates over Loom's store, so the answer"
    " is `not_computed` with no computed time"
)

# What a binding over Loom's store answers otherwise than over its external database:
# (op, path) -> why. A list's items are under `[]`; a key that is a number is `{n}`.
EXPECTED_CHANGES: dict[tuple[str, str], str] = {
    ("tracker.item", "items[].evidence"): "the field is served only over Loom's store",
    # issue 1 with change 3 in one request; issue 4 and change 5 across the move
    ("tracker.item", "items[].tracker.fixed_by"): f"{_BOTH_ENDS}; {_MOVED}",
    ("tracker.item", "items[].fixed_by_files.{n}"): f"{_BOTH_ENDS}; {_MOVED}",
    ("tracker.item", "items[].line"): f"{_BOTH_ENDS}; {_MOVED}",
    ("tracker.item", "items[].tracker.fixes"): _MOVED,
    ("tracker.links", "record.numbers"): _MOVED,
    ("tracker.links", "record.status"): _MOVED,
    ("tracker.links", "edges"): "the field is served only over Loom's store",
    ("tracker.links", "computed_at"): _NO_CANDIDATES,
    ("tracker.links", "verdict"): _NO_CANDIDATES,
    # the release blockers' fixes and the line that names them
    ("tracker.answer", "sections[].rows[].merged_fixes"): _MOVED,
    ("tracker.answer", "lines[]"): _MOVED,
    ("tracker.component", "risk.counted"): (
        "by design: Loom's store projects no component risk snapshot, so its risk read"
        " counts nothing"
    ),
}


# What plans each answer template the switch's spec provides every input of. A template,
# or a part of one, over an input the spec leaves out answers `not_provided` over Loom's
# store, naming it, rather than reading a default: the severity board's test, flaky and
# bisect counts, the changelog, the PRs touching a path and a flaky test's issues, and the
# component risk and test gaps, which read a risk snapshot Loom's store does not project.
ASKED: tuple[dict[str, Any], ...] = (
    {"anchors": {"numbers": NUMBERS}},
    {"question": "release blockers for 26.3"},
    {"question": "what did @ann do this week"},
    {"question": "is it a duplicate?", "anchors": {"numbers": [2]}},
)


def _calls(b: Binding) -> Iterator[tuple[str, Callable[[], Awaitable[Any]]]]:
    """Each contract op compared, under each argument set."""
    from server.tracker.api import models as m
    from server.tracker.app import handlers as h

    ident = {"org": b.org, "namespace": b.tracker_ns}
    yield (
        "tracker.item",
        lambda: h.handle_tracker_item(m.TrackerItemInput(**ident, numbers=NUMBERS)),
    )
    for version in ("26.3", "26.4", "26.5"):
        yield (
            "tracker.release",
            lambda v=version: h.handle_tracker_release(m.TrackerReleaseInput(**ident, version=v)),
        )
    for number in NUMBERS:
        subject = {"pr_number": number} if number in (3, 5) else {"issue_number": number}
        yield (
            "tracker.links",
            lambda s=subject: h.handle_tracker_links(
                m.TrackerLinksInput(**ident, **s, include_record=True)
            ),
        )
    yield (
        "tracker.component",
        lambda: h.handle_tracker_component(
            m.TrackerComponentInput(**ident, component="ComponentA")
        ),
    )
    yield (
        "tracker.flaky",
        lambda: h.handle_tracker_flaky(
            m.TrackerFlakyInput(**ident, test_name="test_spindle_start")
        ),
    )
    yield "tracker.binding", lambda: h.handle_tracker_binding(m.TrackerBindingInput(**ident))
    for asked in ASKED:
        yield (
            "tracker.answer",
            lambda a=asked: h.handle_tracker_answer(m.TrackerAnswerInput(**ident, **a)),
        )


def _paths(a: Any, b: Any, at: str = "") -> set[str]:
    """The paths at which `a` and `b` differ."""
    if isinstance(a, dict) and isinstance(b, dict):
        out: set[str] = set()
        for key in a.keys() | b.keys():
            name = "{n}" if str(key).isdigit() else key
            here = f"{at}.{name}" if at else name
            out |= {here} if key not in a or key not in b else _paths(a[key], b[key], here)
        return out
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return {p for x, y in zip(a, b, strict=True) for p in _paths(x, y, f"{at}[]")}
    return set() if a == b else {at}


async def _answers(b: Binding) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for op, call in _calls(b):
        answer = (await call()).model_dump(mode="json")
        for section in answer.get("sections", []):
            section.pop("ms")  # the time it took: two equal answers may differ in it
        out.append((op, answer))
    return out


async def _item(b: Binding, numbers: list[int]) -> dict[str, Any]:
    from server.tracker.api.models import TrackerItemInput
    from server.tracker.app.handlers import handle_tracker_item

    out = await handle_tracker_item(
        TrackerItemInput(org=b.org, namespace=b.tracker_ns, numbers=numbers)
    )
    return out.model_dump(mode="json")


async def _switches(b: Binding, ns: str) -> list[dict[str, Any]]:
    """The subjects of the namespace's `tracker.source.store_switch` audit rows, oldest
    first."""
    from server.insights.api.models_audit import AuditListInput
    from server.insights.app.audit import handle_audit_list
    from server.tracker.app.sources import STORE_SWITCH_EVENT

    page = await handle_audit_list(
        AuditListInput(org=b.org, namespace=ns, event_type=STORE_SWITCH_EVENT)
    )
    return [json.loads(r.subject) for r in reversed(page.rows)]


async def test_every_contract_op_matches_except_listed(tracker_store_binding: Binding) -> None:
    b = tracker_store_binding
    external = await _answers(b)
    await switch(b, "loom", **to_loom(b))
    loom = await _answers(b)
    differ = {
        (op, path) for (op, a), (_, c) in zip(external, loom, strict=True) for path in _paths(a, c)
    }
    assert differ == set(EXPECTED_CHANGES), sorted(differ ^ set(EXPECTED_CHANGES))
    assert not any(a.get("tracker_unavailable") for _, a in external + loom)
    # the releases 26.3, 26.4 and 26.5, as both stores answer them
    releases = [
        [(x["ref"], x["status"], x["fix_version"]) for x in a["blockers"]]
        for op, a in loom
        if op == "tracker.release"
    ]
    assert releases == [
        [(f"{REPO}#1", "Blockers", "26.3.1"), (f"{REPO}#4", "Blockers", "26.3.1")],
        [(f"{REPO}#4", "Blockers", "26.4.1"), (f"{REPO}#2", "Fixed", "26.4.1")],
        [],
    ]
    sections = [s for op, a in external + loom if op == "tracker.answer" for s in a["sections"]]
    templates = {s["template"] for s in sections}
    assert templates == {"item", "release_blockers", "person_activity", "duplicates"}
    assert all(s["status"] == "served" and not s.get("parts_not_provided") for s in sections), [
        (s["template"], s["status"], s.get("parts_not_provided")) for s in sections
    ]


async def test_switch_back_serves_external_on_next_request(tracker_store_binding: Binding) -> None:
    b = tracker_store_binding
    asked = [*NUMBERS, ONLY_EXTERNAL.number]
    before = await _item(b, asked)
    assert before["unknown"] == [] and len(before["items"]) == len(asked)

    await switch(b, "loom", **to_loom(b))
    on_loom = await _item(b, asked)
    assert on_loom["unknown"] == [ONLY_EXTERNAL.number]
    assert [i["number"] for i in on_loom["items"]] == NUMBERS

    await switch(b, "external")
    assert await _item(b, asked) == before

    for ns in b.tracker_namespaces:
        moves = await _switches(b, ns)
        assert [(m["from"], m["to"]) for m in moves] == [("external", "loom"), ("loom", "external")]
        assert all(b.read_ns not in json.dumps(m) for m in moves)


async def test_a_principal_short_of_every_namespace_switches_nothing(
    tracker_store_binding: Binding,
) -> None:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.errors import AuthInsufficientError
    from server.operations.base import Role
    from server.tracker.app import registry_sources

    b = tracker_store_binding
    before = registry_sources.find(b.org, b.name)
    assert before is not None and before.store == "external"
    principals = {
        "an admin of one of its namespaces": AuthInfo(
            subject="one-namespace-admin",
            org=b.org,
            namespaces=(b.tracker_ns, b.read_ns),
            roles=(Role.ADMIN,),
            is_service_account=False,
        ),
        "an admin of another org": AuthInfo(
            subject="other-org-admin",
            org=f"{b.org}-other",
            namespaces=("*",),
            roles=(Role.ADMIN,),
            is_service_account=False,
        ),
    }
    for who, auth in principals.items():
        set_current_auth(auth)
        try:
            for dry_run in (True, False):
                with pytest.raises(AuthInsufficientError):
                    await switch(b, "loom", **to_loom(b), dry_run=dry_run)
        finally:
            set_current_auth(None)
        after = registry_sources.find(b.org, b.name)
        assert after is not None, who
        kept = (after.store, after.store_spec_json, after.mapping_json)
        assert kept == (before.store, before.store_spec_json, before.mapping_json), who
    for ns in b.tracker_namespaces:
        assert await _switches(b, ns) == []
