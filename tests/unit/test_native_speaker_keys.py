"""A person erasure finds a native kind's items by the id a request gives: the map builder
of a code-host issue, a tracker issue and a page store's page keys every participant with
an upstream id `uid:<kind>:<id>`, a person keyed by that id as a request gives it
(`KindSpec.author_id_form`) matches that participant's turns and no one else's, and a
page store's last editor of a block another created is marked as an edit the source
credits to its creator. Pure: each kind's builders over invented items."""

from __future__ import annotations

from typing import Any

import pytest

from server.erasure.domain import speaker_match as sm
from server.knowledge.app.source_sync_notion import page_item
from server.knowledge.domain import convert, discussion
from server.knowledge.domain import kinds as source_kinds
from server.knowledge.domain.kinds import github, linear, notion
from server.knowledge.domain.kinds.base import NativeDocument
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue
from tests.unit.github_issues_fake import at
from tests.unit.linear_fake import ORG_ID, FakeTracker, uid

REPO = "acme/api"
ANA_PAGE, BO_PAGE = "a0000001-aaaa-4aaa-8aaa-000000000001", "b0000002-bbbb-4bbb-8bbb-000000000002"


def _github() -> tuple[NativeDocument, str, str]:
    """An issue Ana (user 501) opened and Ben (user 502) answered."""
    entry = {
        "number": 1,
        "title": "Export drops rows",
        "user": {"login": "ana", "id": 501},
        "body": "Ana: the export drops the last rows.",
        "created_at": at(0),
        "updated_at": at(1),
    }
    comment = {
        "author": {"login": "ben", "databaseId": 502},
        "body": "Ben: seen on staging too.",
        "createdAt": at(1),
    }
    composed = compose_issue(
        github.record_of(entry, [comment], REPO), IgnoreLists(), store_kind="github"
    )
    assert composed is not None
    return github.document(entry, composed, REPO, digest="d1"), "id:501", "id:502"


def _linear() -> tuple[NativeDocument, str, str]:
    """An issue its creator (user 501) opened and commenter 1 (user 601) answered."""
    fake = FakeTracker()
    eng = fake.team(1, "ENG")
    issue = fake.issue(1, eng, updated=10, description="The export drops the last rows.")
    fake.comment(1, 1, updated=11, body="Seen on staging too.")
    doc = linear.issue_document(
        ORG_ID, fake.issues[issue], fake.comments[issue], revision="r1", max_bytes=1 << 20
    )
    assert doc is not None
    return doc, uid(501), uid(601)


def _block(n: int, text: str, creator: str, editor: str) -> dict[str, Any]:
    return {
        "id": f"{n:08x}-0000-4000-8000-000000000000",
        "type": "paragraph",
        "paragraph": {
            "rich_text": [{"type": "text", "plain_text": text, "annotations": {}, "href": None}]
        },
        "created_by": {"object": "user", "id": creator},
        "last_edited_by": {"object": "user", "id": editor},
    }


def _notion(blocks: list[dict[str, Any]] | None = None) -> tuple[NativeDocument, str, str]:
    """A page of Ana's two paragraphs around one of Bo's."""
    blocks = blocks or [
        _block(1, "Ana plans the importer.", ANA_PAGE, ANA_PAGE),
        _block(2, "Bo thinks the cache is stale.", BO_PAGE, BO_PAGE),
        _block(3, "Ana ships it on Friday.", ANA_PAGE, ANA_PAGE),
    ]
    page = {
        "object": "page",
        "id": "11111111-1111-4111-8111-111111111111",
        "url": "https://pages.example.com/Runbook-11111111",
        "created_time": "2026-01-01T00:00:00.000Z",
        "last_edited_time": "2026-01-02T00:00:00.000Z",
        "created_by": {"object": "user", "id": ANA_PAGE},
        "last_edited_by": {"object": "user", "id": ANA_PAGE},
        "properties": {"Name": {"id": "title", "type": "title", "title": []}},
    }
    markdown, spans, _ = convert.page_markdown_spans(blocks)
    doc = notion.page_document(page_item(page), blocks, markdown, spans, uri="https://x")
    return doc, ANA_PAGE, BO_PAGE


BUILDERS = {"github": _github, "linear": _linear, "notion": _notion}


def _given(kind: str, ident: str) -> sm.ClearPerson:
    """A person keyed by `ident` as a request's `upstream_ids` gives it."""
    return sm.ClearPerson.of([], [], []).with_uids([f"{kind}:{ident}"])


def test_every_native_kind_is_an_upstream_kind_whose_id_keys_items() -> None:
    assert set(BUILDERS) == set(sm.UPSTREAM_KINDS)
    assert set(BUILDERS) | {sm.CHAT_KIND} == set(discussion.UID_KINDS)
    for kind in BUILDERS:
        spec = source_kinds.spec(kind)
        assert spec is not None and spec.author_id_form.startswith(f"{kind}:")
    # A code-host login keys change-history rows; its issues key their authors by user id.
    assert sm.keys_items("github", "id:501") and not sm.keys_items("github", "ana")
    assert sm.keys_items("linear", uid(501)) and not sm.keys_items("tracker", "7")


@pytest.mark.parametrize("kind", sorted(BUILDERS))
def test_every_participant_is_keyed_by_the_id_a_request_gives(kind: str) -> None:
    doc, author, other = BUILDERS[kind]()
    turn_map = doc.turn_map
    assert turn_map is not None
    keyed = [p.store_id for p in turn_map.participants if p.store_kind == kind]
    assert {author, other} <= set(keyed)
    assert all(p.store_kind == kind for p in turn_map.participants if p.store_id)
    keys = set(turn_map.speaker_keys())
    for ident in (author, other):
        assert set(_given(kind, ident).speaker_keys()) <= keys


@pytest.mark.parametrize("kind", sorted(BUILDERS))
def test_the_id_given_matches_its_participants_turns_alone(kind: str) -> None:
    doc, author, other = BUILDERS[kind]()
    turn_map = doc.turn_map
    assert turn_map is not None
    people = turn_map.participants

    def own(ident: str) -> set[int]:
        return {
            t.turn_id
            for t in turn_map.turns
            if t.speaker_ref >= 0 and people[t.speaker_ref].store_id == ident
        }

    for ident in (author, other):
        m = sm.match_turn_map(_given(kind, ident), turn_map, doc.text, selected=None)
        assert m.basis == "uid" and set(m.turn_ids) == own(ident) != set()
    # The same id under another kind matches no turn.
    for elsewhere in ("other", "github" if kind != "github" else "linear"):
        person = _given(elsewhere, author)
        assert sm.match_turn_map(person, turn_map, doc.text, selected=None).turn_ids == ()


def test_a_page_s_last_editor_of_another_s_block_is_an_edit_credited_to_its_creator() -> None:
    doc, ana, bo = _notion(
        [
            _block(1, "Ana plans the importer.", ANA_PAGE, BO_PAGE),
            _block(2, "Ana ships it on Friday.", ANA_PAGE, ANA_PAGE),
        ]
    )
    turn_map = doc.turn_map
    assert turn_map is not None
    assert [(p.store_id, p.edits_unattributed) for p in turn_map.participants] == [
        (ana, False),
        (bo, True),
    ]
    assert sm.edits_unattributed(_given("notion", bo), turn_map)
    assert not sm.edits_unattributed(_given("notion", ana), turn_map)
    # Bo created no block: his id finds no turn of the page.
    assert sm.match_turn_map(_given("notion", bo), turn_map, doc.text, selected=None).turn_ids == ()
