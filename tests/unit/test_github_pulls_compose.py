"""A GitHub pull request as a document of the `github` kind
(server/knowledge/domain/kinds/github_pulls.py): its detail as the client answers it, its
reviews among its turns, its head lines, tags and metadata, and the default facet rules the
kind derives from that metadata (`github.DEFAULT_PROFILE`, `source_profile.with_defaults`).
Every pull request, review and comment is made up here."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.hashing import sha256_text
from server.knowledge.domain import facets
from server.knowledge.domain.kinds import github, github_pulls
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue
from server.knowledge.domain.source_fields import DOCUMENT_ID_KEY
from server.knowledge.domain.source_profile import (
    FACETS_CLASS,
    SourceProfile,
    StoredProfile,
    class_digests,
    with_defaults,
)

REPO = "acme/api"


def _author(login: str = "ana", user_id: int = 501, kind: str = "User") -> dict[str, Any]:
    return {"__typename": kind, "login": login, "databaseId": user_id}


def _review(state: str, body: str = "", *, minute: int = 30) -> dict[str, Any]:
    return {
        "databaseId": 7000,
        "body": body,
        "url": f"https://github.com/{REPO}/pull/12#pullrequestreview-{minute}",
        "state": state,
        "submittedAt": f"2026-03-01T10:{minute:02d}:00Z" if state != "PENDING" else None,
        "author": _author("cy", 503),
    }


def _node(**kw: Any) -> dict[str, Any]:
    node: dict[str, Any] = {
        "id": "PR_kwDOAcme12",
        "number": 12,
        "title": "Retry the export on a timeout",
        "body": "The export now retries twice.",
        "url": f"https://github.com/{REPO}/pull/12",
        "state": "OPEN",
        "isDraft": False,
        "createdAt": "2026-03-01T09:00:00Z",
        "updatedAt": "2026-03-01T11:00:00Z",
        "mergedAt": None,
        "baseRefName": "main",
        "headRefName": "export-retry",
        "mergeCommit": None,
        "author": _author(),
        "labels": {"nodes": [{"name": "export"}]},
        "reviews": {"totalCount": 0, "nodes": []},
        "comments": {"totalCount": 0, "nodes": []},
    }
    return node | kw


def _document(node: dict[str, Any], *, commits_max: int = 250) -> Any:
    d = github_pulls.detail_of(node)
    record = github_pulls.pull_record_of(d, REPO)
    composed = compose_issue(record, IgnoreLists(), store_kind="github")
    assert composed is not None
    return github_pulls.pull_document(
        d, composed, REPO, revision="2026-03-01T11:00:00Z", commits_max=commits_max
    )


def test_a_pull_request_s_document_is_addressed_apart_from_issues_under_the_shared_item_id() -> (
    None
):
    doc = _document(_node())
    assert doc.source_uri == "github://acme/api/pull/12"
    assert github.is_pull(doc.source_uri) and not github.is_pull(github.address(REPO, 12))
    assert doc.item_id == "acme/api#12" == github.file_id(REPO, 12)
    assert github.document_id(doc.source_uri, {}) == {
        "owner": "acme",
        "repo": "api",
        "number": "12",
    }
    assert doc.title == "#12 Retry the export on a timeout"
    assert doc.revision == "2026-03-01T11:00:00Z" and doc.item_type == github.ITEM_TYPE
    assert doc.tags == ("repository:acme/api", "state:open", "label:export")


@pytest.mark.parametrize(
    ("uri", "pull"),
    [
        ("github://acme/pull/pull/12", True),
        ("github://acme/pull/issues/12", False),  # a repository named `pull`
        ("github://pull/api/issues/12", False),  # an owner named `pull`
        ("https://github.com/acme/api/pull/12", False),
    ],
)
def test_a_pull_request_is_told_apart_by_its_address_segment(uri: str, pull: bool) -> None:
    assert github.is_pull(uri) is pull


def test_the_metadata_holds_the_facts_the_default_facets_read_and_the_text_s_digest() -> None:
    merged = _node(
        state="MERGED",
        mergedAt="2026-03-02T08:00:00Z",
        mergeCommit={"oid": "1f3c" * 10},
    )
    doc = _document(merged)
    assert doc.metadata == {
        DOCUMENT_ID_KEY: "PR_kwDOAcme12",
        "source_change_state": "merged",
        "source_draft": "false",
        "source_merged_at": "2026-03-02T08:00:00Z",
        "source_base_ref": "main",
        "source_head_ref": "export-retry",
        "source_merge_commit": "1f3c" * 10,
        github_pulls.TEXT_DIGEST_KEY: sha256_text(doc.text),
        github.COMMITS_KEY: ["1f3c" * 10],
    }
    # An open one has no merge time and no merge commit: neither key is written.
    assert "source_merged_at" not in _document(_node()).metadata
    head = doc.text.split("\n\n")[0]
    assert "State: merged · Labels: export" in head
    assert "Pull request: main ← export-retry" in head
    assert "Merged: 2026-03-02T08:00:00Z" in head and f"Merge commit: {'1f3c' * 10}" in head


def test_a_draft_reads_as_one_and_a_long_node_id_is_cut() -> None:
    doc = _document(_node(isDraft=True, id="PR_" + "x" * 300))
    assert "State: open (draft)" in doc.text
    assert doc.metadata["source_draft"] == "true"
    assert len(doc.metadata[DOCUMENT_ID_KEY]) == github.MAX_DOCUMENT_ID_CHARS


@pytest.mark.parametrize(
    ("state", "body", "said"),
    [
        ("APPROVED", "Ship it.", "Review (approved):\n\nShip it."),
        ("APPROVED", "", "Review (approved)."),
        ("CHANGES_REQUESTED", "", "Review (changes requested)."),
        ("COMMENTED", "One question below.", "Review (commented):\n\nOne question below."),
        ("COMMENTED", "", None),
        ("DISMISSED", "", None),
        ("PENDING", "A draft only its author sees.", None),
    ],
)
def test_a_review_is_a_turn_when_it_says_something(state: str, body: str, said: str | None) -> None:
    turn = github_pulls.review_turn(_review(state, body))
    assert (turn.body if turn is not None else None) == said
    if turn is not None:
        assert (turn.author, turn.author_id) == ("cy", "id:503")


def test_reviews_and_comments_are_turns_oldest_first_and_the_unread_ones_are_counted() -> None:
    comment = {
        "databaseId": 9000,
        "body": "Does this cover the bulk export?",
        "url": f"https://github.com/{REPO}/pull/12#issuecomment-1",
        "createdAt": "2026-03-01T10:10:00Z",
        "isMinimized": False,
        "author": _author("ben", 502),
    }
    node = _node(
        comments={"totalCount": 3, "nodes": [comment]},
        reviews={"totalCount": 2, "nodes": [_review("APPROVED", "Looks right.", minute=40)]},
    )
    doc = _document(node)
    assert doc.text.index("Does this cover the bulk export?") < doc.text.index("Looks right.")
    assert "cy commented at 2026-03-01T10:40:00Z:\nReview (approved):" in doc.text
    # Two comments and one review the read left out.
    assert doc.counts["cut_comments"] == 3
    assert doc.turn_map is not None
    keys = set(doc.turn_map.speaker_keys())
    assert {"uid:github:id:501", "uid:github:id:502", "uid:github:id:503"} <= keys


def test_the_ignore_lists_leave_out_an_ignored_author_s_pull_request() -> None:
    d = github_pulls.detail_of(_node())
    record = github_pulls.pull_record_of(d, REPO)
    item = {"ignore_issue_authors": ["ana"]}
    assert compose_issue(record, github.ignore_lists(record, item), store_kind="github") is None
    assert github.ignore_lists(record, {"ignore_labels": ["export"]}).labels == {"export"}


@pytest.mark.parametrize("listed", ["build-helper[bot]", "build-helper"])
def test_a_bot_s_pull_request_is_left_out_by_its_login_in_either_spelling(listed: str) -> None:
    """Fails when a pull request a bot opened escapes `ignore_issue_authors` naming it as
    REST does, `<name>[bot]`: its detail query answers the login without the suffix."""
    d = github_pulls.detail_of(_node(author=_author("build-helper", 900, "Bot")))
    record = github_pulls.pull_record_of(d, REPO)
    item = {"ignore_issue_authors": [listed]}
    assert compose_issue(record, github.ignore_lists(record, item), store_kind="github") is None


def test_the_default_profile_validates_and_reads_each_fact_by_its_metadata_path() -> None:
    profile = SourceProfile.model_validate(github.DEFAULT_PROFILE.model_dump(mode="json"))
    assert [r.id for r in profile.facets] == [
        "github-state",
        "github-merged_at",
        "github-base_ref",
        "github-head_ref",
        "github-merge_commit",
    ]
    assert all(isinstance(r.rule, facets.FieldRule) for r in profile.facets)
    assert {r.rule.path for r in profile.facets} == {
        "source_change_state",
        "source_merged_at",
        "source_base_ref",
        "source_head_ref",
        "source_merge_commit",
    }


def _own(*rules: dict[str, Any]) -> StoredProfile:
    return StoredProfile(SourceProfile.model_validate({"facets": list(rules)}), version=3)


def test_the_defaults_go_first_unless_the_source_states_their_id_or_their_field() -> None:
    defaults = github.DEFAULT_PROFILE
    none = with_defaults(StoredProfile(SourceProfile()), defaults, links=False)
    assert [r.id for r in none.profile.facets] == [r.id for r in defaults.facets]
    team = {
        "id": "team",
        "field": "team",
        "type": "keyword",
        "rule": {"kind": "field", "path": "x"},
    }
    state = {
        "id": "my-state",
        "field": "state",
        "type": "keyword",
        "rule": {"kind": "field", "path": "source_status"},
    }
    merged = with_defaults(_own(team, state), defaults, links=False)
    ids = [r.id for r in merged.profile.facets]
    assert ids[-2:] == ["team", "my-state"] and "github-state" not in ids
    assert merged.version == 3
    # A stored rule of a kind this build does not read holds its id and its field too.
    later = {"p_facet_later": {"field": "base_ref", "position": 0}}
    unread = with_defaults(
        StoredProfile(SourceProfile(), unread_facets=later), defaults, links=False
    )
    assert "github-base_ref" not in [r.id for r in unread.profile.facets]
    # A source of a kind with no defaults, and one whose rules leave none to add, keep
    # their stored profile as it is.
    stored = _own(team)
    assert with_defaults(stored, None, links=False) is stored
    # The facets digest moves with the defaults, so a change of them derives again.
    applied = with_defaults(stored, defaults, links=False).profile
    assert class_digests(applied, [FACETS_CLASS]) != class_digests(stored.profile, [FACETS_CLASS])
