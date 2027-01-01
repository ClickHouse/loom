"""A revision of an assigned source's spec, against ClickHouse and a running server: a
namespace admin asks for its qualification, and until a worker that holds both digests
runs the turn bound to it the card shows it with no word proven, its approval is refused
and the source's ordinary turns run under the assigned spec. Once approved, its link
pattern and the passed check show on list, inspect and the catalogue. A revision whose
link pattern failed its fixture check is refused, naming the rule and the fixture.

The cases a running server cannot be made to answer are `tests/unit/test_source_revision.py`
and `tests/unit/test_revision_assign.py`."""

from __future__ import annotations

from typing import Any

from tests.integration.test_source_qualification import _ended, _report
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    WORKER,
    _assigned,
    _claimed,
    _post,
    qualify_revision,
)

REVISION = "cd" * 32
PATTERN = "https://notes.example.com/pages/{id}"
PASSED = {"outcome": "passed", "reason": "", "fixture": ""}
FAILED = {"outcome": "failed", "reason": "link_pattern:no_match", "fixture": "e0/page-2.json"}
_ASSIGN = "knowledge.source.worker_assign"


def _assignment(org: str, digest: str) -> dict[str, Any]:
    """`notes` assigned again as `_assigned` made it, on the profile `digest`."""
    return {
        "org": org,
        "namespace": HOME,
        "name": "notes",
        "worker_subject": WORKER,
        "upstream_rights": "none",
        "reader": "pages",
        "ref": "notes-1",
        "generation": 1,
        "profile_digest": digest,
        "selection": "selected",
        "items": [{"id": "page-1"}, {"id": "page-2"}],
    }


def _contracts(base: str, token: str, org: str) -> dict[str, dict[str, Any]]:
    """The source's contract as list, inspect and the catalogue answer `token`, by op."""
    at = {"org": org, "namespace": HOME}
    listed = _post(base, token, "knowledge.source.list", at)
    inspected = _post(base, token, "knowledge.source.inspect", {**at, "name": "notes"})
    catalogued = _post(
        base, token, "knowledge.catalog", {**at, "sources": ["notes"], "fields": ["contract"]}
    )
    for answer in (listed, inspected, catalogued):
        assert answer.status_code == 200, answer.text[:300]
    (source,) = listed.json()["sources"]
    (card,) = catalogued.json()["sources"]
    return {
        "list": dict(source["contract"]),
        "inspect": dict(inspected.json()["contract"]),
        "catalog": dict(card["contract"]),
    }


def _qualified(base: str, worker: str, org: str, *, reader: str = "pages") -> dict[str, Any]:
    """The assigned spec's first turn, by a worker of `reader`, whose report proves its
    words: its claim."""
    first = _claimed(base, worker, org, reader=reader)
    ended = _ended(base, worker, org, first["claim"], qualification=_report())
    assert ended["qualification"] == "stored"
    return first


def test_a_revision_is_approved_once_it_qualified_and_its_link_pattern_shows_proven(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the card shows a waiting revision proven, or shows it to a viewer, when
    its approval is accepted before its turn, when an ordinary turn meanwhile binds any
    spec but the assigned one, when the revision's turn does not record its report and
    link pattern, or when list, inspect and the catalogue do not show the approved
    revision's pattern proven to every reader."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "revision")
    admin = mint_test_token(
        org=org, namespaces=[HOME], roles=["admin"], subject=HOST, is_service_account=False
    )
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    _qualified(base, worker, org)

    asked = _post(
        base,
        admin,
        "knowledge.source.sync_now",
        {**at, "qualify": True, "profile_digest": REVISION},
    )
    assert asked.status_code == 200, asked.text[:300]
    waiting = _contracts(base, admin, org)["inspect"]["revision"]
    assert (waiting["spec_digest"], waiting["approvable"], waiting["refusal"]) == (
        REVISION,
        False,
        "revision_unqualified",
    )
    assert not any(word["proven"] for word in waiting["words"].values())
    assert _contracts(base, viewer, org)["inspect"]["revision"] is None
    refused = _post(base, admin, _ASSIGN, _assignment(org, REVISION))
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["reason"] == "revision_unqualified"

    # A worker that does not qualify revisions runs the source's turn on the assigned spec.
    ordinary = _claimed(base, worker, org)
    assert ordinary["source"]["profile_digest"] == DIGEST
    assert "qualify" not in ordinary["source"]
    _ended(base, worker, org, ordinary["claim"])

    qualify_revision(
        base,
        admin,
        worker,
        org,
        held=DIGEST,
        digest=REVISION,
        link_pattern=PATTERN,
        link_pattern_check=PASSED,
    )
    recorded = _contracts(base, admin, org)["inspect"]["revision"]
    assert (recorded["approvable"], recorded["refusal"]) == (True, "")
    assert recorded["words"]["listing"]["proven"] and recorded["link_pattern"]["proven"]

    approved = _post(base, admin, _ASSIGN, _assignment(org, REVISION))
    assert approved.status_code == 200 and approved.json()["changed"], approved.text[:300]
    for token in (admin, viewer):
        for op, contract in _contracts(base, token, org).items():
            shown = contract["link_pattern"]
            assert (shown["pattern"], shown["proven"], shown["reason"]) == (PATTERN, True, ""), op
            assert shown["proven_at"], op
            assert contract["revision"] is None, op


def test_a_revision_whose_link_pattern_failed_its_check_is_refused(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a revision whose link pattern failed its fixture check is approved, or
    when the refusal and the waiting revision's view do not name the rule and the
    fixture."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "revision-link")
    admin = mint_test_token(
        org=org, namespaces=[HOME], roles=["admin"], subject=HOST, is_service_account=False
    )
    _qualified(base, worker, org)
    qualify_revision(
        base,
        admin,
        worker,
        org,
        held=DIGEST,
        digest=REVISION,
        link_pattern=PATTERN,
        link_pattern_check=FAILED,
    )
    refused = _post(base, admin, _ASSIGN, _assignment(org, REVISION))
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert (detail["reason"], detail["rule"], detail["fixture"]) == (
        "link_pattern_failed",
        FAILED["reason"],
        FAILED["fixture"],
    )
    waiting = _contracts(base, admin, org)["inspect"]["revision"]
    assert (waiting["approvable"], waiting["refusal"]) == (False, "link_pattern_failed")
    assert waiting["link_pattern"]["reason"] == "link_pattern:no_match (fixture e0/page-2.json)"
    assert _contracts(base, admin, org)["inspect"]["link_pattern"] is None
