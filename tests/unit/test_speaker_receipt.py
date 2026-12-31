"""A person erasure's receipt on `erasure.status`: the upstream ids matched, the listed
documents left out, each mirror line with its count for a platform admin only, the
upstream systems that keep their originals, the copies no erasure reaches, and fixed words
whose bytes depend on the requester's kind of view alone.

A defect these fail on: a mirror's count shown to an admin who may not see the mirror, a
receipt whose words differ by what the person holds or by who reads it, a namespace
admin's erasure worded as an org-wide one, and a view's words that do not say how rows
found by the identifier search join an erasure.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.erasure.api.erasure import ErasureStatusOutput
from server.erasure.app import handlers, speaker_saga
from server.erasure.domain.receipts import HELD_OUTSIDE
from server.erasure.domain.scope_sentences import SCOPE_SENTENCES, UNATTRIBUTED_CLAUSE
from server.erasure.domain.scopes import read_speaker_scope
from server.operations.base import Role
from tests.unit import speaker_world as sw

MIRROR = "acl-0123456789abcdef0123abcd"
LEFT = "acl-fedcba9876543210fedcabcd"
PLANNING = "zoom://acme/meetings/planning"
ID = {"kind": "github", "id_sha256": "a" * 64, "step": "supplied"}


def _auth(role: Role, org: str = sw.ORG) -> AuthInfo:
    return AuthInfo(
        subject="alice", org=org, namespaces=(sw.NS,), roles=(role,), is_service_account=False
    )


def _row(reach: Any = "org", detail: dict[str, Any] | None = None) -> dict[str, Any]:
    req = sw.request(
        upstream_ids=["github:octo-ana"],
        mirrors={MIRROR: "include", LEFT: "leave"},
    )
    return {
        "org": sw.ORG,
        "scope_value": sw.stored(req, narrowed={sw.NS: {PLANNING: []}}, reach=reach),
        "detail": json.dumps(
            detail
            if detail is not None
            else {
                "matched_ids": [ID],
                "mirror_lines": {MIRROR: 3},
                "upstream_holders": ["github", "recording"],
            }
        ),
    }


def _receipt(row: dict[str, Any], auth: AuthInfo | None) -> ErasureStatusOutput:
    out = ErasureStatusOutput(found=True, erasure_id=sw.ERASURE_ID)
    scope = read_speaker_scope(row["scope_value"])
    handlers._set_speaker_receipt(out, scope, handlers._detail_of(row), auth)
    return out


def test_the_receipt_lists_what_the_saga_matched_left_and_reached() -> None:
    out = _receipt(_row(), None)
    assert [i.model_dump() for i in out.matched_ids] == [ID]
    assert out.left_out == 1
    assert [(m.code, m.choice, m.count) for m in out.mirror_lines] == [
        (MIRROR, "include", 3),
        (LEFT, "leave", None),
    ]
    assert out.upstream_holders == ["github", "recording"]
    assert out.held_outside == list(HELD_OUTSIDE)
    assert out.unattributed == UNATTRIBUTED_CLAUSE


def test_a_mirror_lines_count_is_shown_with_auth_off_alone() -> None:
    """Fails when a reader is told a mirror's count, which would tell its size to one its
    source does not admit: a platform admin is no exception."""
    for auth in (_auth(Role.ORG_ADMIN), _auth(Role.PLATFORM_ADMIN, org="other")):
        out = _receipt(_row(), auth)
        assert [(m.code, m.count) for m in out.mirror_lines] == [(MIRROR, None), (LEFT, None)]
    assert _receipt(_row(), None).mirror_lines[0].count == 3


@pytest.mark.parametrize(
    ("reach", "requester", "view"),
    [
        ("scope", Role.ADMIN, "namespace_admin"),
        ("org", Role.ORG_ADMIN, "org_admin"),
        ("org", None, "platform_admin"),  # auth off: the deployment's own view
    ],
)
def test_the_scope_sentence_follows_the_requesters_view_whoever_reads_it(
    reach: Any, requester: Role | None, view: str
) -> None:
    by = None if requester is None else _auth(requester)
    detail = json.loads(speaker_saga.registered_detail(by, reach))
    assert detail["counts"] and detail["view"] == view
    for reader in (None, _auth(Role.ADMIN), _auth(Role.ORG_ADMIN), _auth(Role.PLATFORM_ADMIN)):
        out = _receipt(_row(reach, detail=detail), reader)
        assert out.scope_sentence == SCOPE_SENTENCES[view]  # type: ignore[index]


# How rows found by the identifier search join an erasure, and what one added from a
# namespace the preview did not search takes there: the same bytes in every view's words.
ADDED_ROW_SENTENCES = (
    " Rows the identifier search finds join only when the requester reviews the search's"
    " file, made with the identifiers and names this preview lists, and adds the person's"
    " rows to a preview, which later previews from it keep; a synced document so added is"
    " kept out of later syncs by this erasure's keep-out entry while it holds the person's"
    " identifiers or names, and a repository's document keeps only its current text while"
    " that text holds them. A row added from a namespace the preview did not search is"
    " erased there with the derived records quoting the person, while the person's other"
    " items there, and the read receipts and ledger rows naming them by an identifier that"
    " is not a Loom user id, are erased, and their later turns kept out, only by a"
    " confirmation whose preview searched it; an added row outside the namespaces where"
    " this request erases added rows is left to that namespace's admins."
)


def test_every_views_words_end_with_how_added_rows_join_an_erasure() -> None:
    assert all(words.endswith(ADDED_ROW_SENTENCES) for words in SCOPE_SENTENCES.values())


def test_an_org_wide_erasure_whose_detail_records_no_view_reads_as_an_org_admins() -> None:
    assert _receipt(_row("org"), None).scope_sentence == SCOPE_SENTENCES["org_admin"]


@pytest.mark.parametrize("reach", ["scope", "org"])
def test_the_fixed_words_are_the_same_whatever_the_person_holds(reach: Any) -> None:
    full, empty = _receipt(_row(reach), None), _receipt(_row(reach, detail={}), None)
    assert (empty.matched_ids, empty.upstream_holders) == ([], [])
    assert (full.held_outside, full.unattributed, full.scope_sentence) == (
        empty.held_outside,
        empty.unattributed,
        empty.scope_sentence,
    )
