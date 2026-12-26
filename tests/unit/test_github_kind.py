"""The `github` kind's pure rules (server/knowledge/domain/kinds/github.py): an issue's
address, item id and revision, its tags and exact dates, the App credential's form, who
counts as a bot, the ignore lists and the attestation's hash."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.issues import IgnoreLists, compose_issue

REPO = "acme/api"


def _entry(**kw: Any) -> dict[str, Any]:
    return {
        "number": 12,
        "title": "Planner picks the wrong join",
        "html_url": "https://github.com/acme/api/issues/12",
        "state": "closed",
        "state_reason": "completed",
        "labels": [{"name": "bug"}, {"name": "Area: Planner"}],
        "user": {"login": "ana", "id": 501, "type": "User"},
        "body": "The planner picks a nested loop.",
        "created_at": "2026-01-02T03:04:05Z",
        "updated_at": "2026-02-03T04:05:06Z",
        "comments": 1,
        **kw,
    }


def _comment(**kw: Any) -> dict[str, Any]:
    return {
        "databaseId": 9001,
        "body": "Seen on the main branch too.",
        "url": "https://github.com/acme/api/issues/12#issuecomment-1",
        "createdAt": "2026-01-05T00:00:00Z",
        "isMinimized": False,
        "author": {"__typename": "User", "login": "ben", "databaseId": 502},
        **kw,
    }


def test_an_issue_s_address_item_id_and_origin() -> None:
    uri = github.address(REPO, 12)
    assert uri == "github://acme/api/issues/12"
    assert github.file_id(REPO, 12) == "acme/api#12"
    assert github.document_id(uri, {}) == {"owner": "acme", "repo": "api", "number": "12"}
    assert github.document_id("github://acme/api/pulls/12", {}) is None
    assert github.document_id("https://github.com/acme/api/issues/12", {}) is None


def test_an_issue_or_pull_request_link_names_both_addresses_of_its_number() -> None:
    """The form its segment names first; the repository lower-cased, as the sync stores
    it; any page of the item, a query and a fragment read alike. Any other link names
    nothing."""
    issue, pull = github.address(REPO, 12), github.pull_address(REPO, 12)
    assert github.link_addresses(" https://github.com/Acme/API/issues/12#issuecomment-3 ") == (
        issue,
        pull,
    )
    assert github.link_addresses("http://www.github.com/acme/api/pull/12/files?w=1") == (
        pull,
        issue,
    )
    for other in (
        "https://github.com/acme/api",
        "https://github.com/acme/api/issues/new",
        "https://github.com/acme/api/issues/012",
        "https://gitlab.example.com/acme/api/issues/12",
        "github://acme/api/issues/12",
        "https://github.com/acme/a pi/issues/12",
    ):
        assert github.link_addresses(other) == (), other


def test_the_revision_is_the_change_time_until_an_ignore_list_is_set() -> None:
    item = {"type": "repository", "id": REPO, "owner": "acme", "name": "api"}
    assert github.ignore_digest(item) == ""
    assert github.revision("2026-02-03T04:05:06Z", "") == "2026-02-03T04:05:06Z"
    listed = {**item, "ignore_labels": ["wontfix", "bug"]}
    digest = github.ignore_digest(listed)
    assert len(digest) == 8
    # The order a list was given in does not change it; another list does.
    assert github.ignore_digest({**item, "ignore_labels": ["bug", "wontfix"]}) == digest
    assert github.ignore_digest({**item, "ignore_issue_authors": ["bug", "wontfix"]}) != digest
    assert github.revision("2026-02-03T04:05:06Z", digest) == f"2026-02-03T04:05:06Z#{digest}"


def test_an_issue_is_tagged_with_its_repository_state_and_labels() -> None:
    assert github.tags(_entry(), REPO) == (
        "repository:acme/api",
        "state:closed",
        "label:bug",
        "label:Area: Planner",
    )
    labels = [{"name": f"l{n}"} for n in range(150)]
    assert len(github.tags(_entry(labels=labels), REPO)) == 2 + github.MAX_LABELS


@pytest.mark.parametrize(
    ("user", "bot"),
    [
        ({"login": "ana", "type": "User"}, False),
        ({"login": "deploy", "type": "Bot"}, True),
        ({"login": "ci", "__typename": "Bot"}, True),
        ({"login": "renovate[bot]", "type": "User"}, True),
        (None, False),
    ],
)
def test_a_bot_is_typed_bot_or_has_a_bot_login(user: Any, bot: bool) -> None:
    assert github.non_human(user) is bot


def test_the_document_carries_the_exact_dates_and_names_people_by_user_id() -> None:
    entry = _entry()
    record = github.record_of(entry, [_comment()], REPO)
    assert record.state == "closed (completed)"
    composed = compose_issue(record, IgnoreLists(), store_kind="github")
    assert composed is not None
    doc = github.document(entry, composed, REPO, digest="", unread_comments=3)
    assert doc.source_uri == "github://acme/api/issues/12"
    assert doc.item_id == "acme/api#12" and doc.title == "#12 Planner picks the wrong join"
    assert doc.link == "https://github.com/acme/api/issues/12"
    assert doc.revision == "2026-02-03T04:05:06Z"
    assert doc.created_at == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert doc.modified_at == datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
    assert (doc.author, doc.author_kind, doc.item_type) == ("ana", "person", "issue_thread")
    assert doc.ingested_format == "markdown" and doc.access is None
    assert doc.counts["cut_comments"] == 3
    assert doc.turn_map is not None
    people = {(p.name, p.store_id, p.store_kind) for p in doc.turn_map.participants}
    assert people == {("ana", "id:501", "github"), ("ben", "id:502", "github")}
    assert {"uid:github:id:501", "uid:github:id:502"} <= set(doc.turn_map.speaker_keys())
    # Author ids are keys, never text.
    assert "501" not in doc.text and "502" not in doc.text


def test_ignored_labels_and_authors_compare_in_any_case() -> None:
    item = {
        "ignore_labels": ["area: planner"],
        "ignore_issue_authors": [],
        "ignore_comment_authors": [],
    }
    assert github.ignored(_entry(), item) == ("label", "area: planner")
    authors = {"ignore_issue_authors": ["ANA".lower()]}
    assert github.ignored(_entry(), authors) == ("issue_author", "")
    assert github.ignored(_entry(), {"ignore_labels": ["wontfix"]}) == ("", "")
    # The label an unread record names is the list's own spelling, the issue's first.
    assert github.ignored_label(_entry(), {"ignore_labels": ["area: planner", "bug"]}) == "bug"
    assert github.ignored_label(_entry(), item) == "area: planner"
    assert github.ignored_label(_entry(), {"ignore_issue_authors": ["ana"]}) == ""
    record = github.record_of(
        _entry(), [_comment(author={"login": "Ben", "databaseId": 502})], REPO
    )
    lists = github.ignore_lists(record, {"ignore_comment_authors": ["ben"]})
    assert lists.comment_authors == frozenset({"Ben"})
    composed = compose_issue(record, lists, store_kind="github")
    assert composed is not None and "Seen on the main branch" not in composed.text


def _credential(**kw: Any) -> str:
    return json.dumps({"app_id": 12345, "installation_id": 7, "private_key": "PEM", **kw})


def test_the_credential_takes_the_app_s_id_or_its_client_id() -> None:
    found = github.parse_credential(_credential())
    assert (found.app_id, found.installation_id, found.private_key) == ("12345", 7, "PEM")
    assert github.parse_credential(_credential(app_id="Iv23liAbc")).app_id == "Iv23liAbc"
    assert "PEM" not in repr(found)


@pytest.mark.parametrize(
    "text",
    [
        _credential(app_id=""),
        _credential(app_id="x" * 65),
        _credential(app_id="a/b"),
        _credential(app_id=True),
        _credential(installation_id=0),
        _credential(installation_id="7"),
        _credential(private_key=""),
        _credential(private_key="k" * (16 * 1024 + 1)),
        _credential(extra="x"),
        json.dumps({"app_id": 1, "installation_id": 7}),
        "not json, a secret-looking value",
        "[]",
    ],
)
def test_a_credential_of_another_form_is_refused_without_echoing_it(text: str) -> None:
    with pytest.raises(ValueError) as refused:
        github.parse_credential(text)
    assert str(refused.value) == github.CREDENTIAL_FORM


def test_the_attestation_hash_names_the_set_whatever_its_order() -> None:
    one = github.attested_sha256([(1, "acme/a"), (2, "acme/b")])
    assert one == github.attested_sha256([(2, "acme/b"), (1, "acme/a")])
    assert one != github.attested_sha256([(1, "acme/a")])
    assert one != github.attested_sha256([(1, "acme/a"), (3, "acme/b")])
    assert len(one) == 64


def test_only_true_attests_and_a_stored_attestation_answers_true() -> None:
    assert set(github.parse_attested(True)) == {"at"}
    for value in (False, "true", 1, {"at": "x"}):
        with pytest.raises(ValueError):
            github.parse_attested(value)
    assert github.attested({"private_repositories_attested": {"at": "t", "sha256": "0" * 64}})
    assert not github.attested({})


def test_an_attestation_covers_the_private_repositories_it_was_given_for_by_id() -> None:
    stored = github.attestation({"at": "t"}, [(7, "acme/b"), (3, "acme/a")])
    assert stored == {
        "at": "t",
        "sha256": github.attested_sha256([(3, "acme/a"), (7, "acme/b")]),
        "repository_ids": [3, 7],
    }
    options = {"private_repositories_attested": stored}
    assert github.attested_ids(options) == {3, 7}
    assert github.attested_ids({}) == frozenset()
    # Without its time it is no attestation; ids of another form cover nothing.
    assert github.attested_ids({"private_repositories_attested": {"repository_ids": [3]}}) == set()
    odd = {"private_repositories_attested": {"at": "t", "repository_ids": ["3", True, 4]}}
    assert github.attested_ids(odd) == {4}


def test_synced_at_is_the_repository_s_last_listing_start() -> None:
    detail = {"github_repositories": {REPO: {"listed_at": "2026-03-01T00:00:00+00:00"}}}
    uri = github.address(REPO, 12)
    assert github.synced_at(detail, uri) == datetime(2026, 3, 1, tzinfo=UTC)
    assert github.synced_at(detail, github.address("acme/web", 1)) is None
    assert github.synced_at({}, uri) is None


def test_a_repository_s_recorded_id_is_read_only_when_it_is_a_positive_integer() -> None:
    assert github.repo_id_of({"repo_id": 1000}) == 1000
    assert github.repo_id_of({"repo_id": "1000"}) == 1000
    for odd in (0, -1, True, "1e3", "", None, 1.5):
        assert github.repo_id_of({"repo_id": odd}) is None
    detail = {"github_repositories": {REPO: {"repo_id": 1000}, "acme/web": "not an entry"}}
    assert github.repo_id_in(detail, REPO) == 1000
    assert github.repo_id_in(detail, "acme/web") is None
    assert github.repo_id_in({}, REPO) is None
