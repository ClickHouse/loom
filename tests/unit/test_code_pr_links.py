"""code/domain/pr_links.py: the issues a merged change's description closes, read by the
shipped closing rule, and the `fixes` links the code plane asserts from them. Pure."""

from __future__ import annotations

import uuid

import pytest

from server.code.domain import pr_links
from server.knowledge.domain import reference_rules
from server.knowledge.domain.item_links import Authority, Basis, extractor_asserter, owns
from server.knowledge.domain.source_profile import digest_parts, digest_text
from server.knowledge.domain.sources import SOURCE_NAME_RE

REPO = "acme/widgets"
CHANGE = "github://acme/widgets/pull/7"


def _refs(body: str, repository: str = REPO) -> list[tuple[str, int, bool]]:
    return [
        (r.full_name, r.number, r.same_repository)
        for r in pr_links.closing_refs(body, repository=repository)
    ]


@pytest.mark.parametrize(
    "body",
    [
        "Adds a test fixture #12",
        "closer #5\nfixing #7\nprefixed #3\nunresolved #4",
        "Related: #5\nsee #6",
        "This does not close #12",
        "This doesn't fix #12\n",
        "> Closes #12",
        "Example:\n```\nCloses #12\n```\n",
        "Example:\n```text\nfixes #12\n",
        "Example:\r\n  ~~~\r\nfixes #12\r\n  ~~~\r\n",
        "Example:\n````\n```\nfixes #12\n````\n",
        "see `fixes #12`",
        "fixes `the parser` #12",
        "<!--\nCloses: https://github.com/acme/widgets/issues/12\n-->\n",
        "Fixes #0",
        "",
    ],
)
def test_a_description_that_closes_nothing_names_no_issue(body: str) -> None:
    """A keyword must start its line and name the issue: a longer word, a bare mention, a
    negation, a quoted reply, fenced or inline code and an HTML comment close nothing."""
    assert pr_links.closing_refs(body, repository=REPO) == []
    assert pr_links.closing_numbers(f"Fixes #32\n{body}", repository=REPO) == [32]


def test_a_keyword_at_a_line_start_closes_the_issue_of_the_changes_repository() -> None:
    (ref,) = pr_links.closing_refs("Closes #12", repository=REPO)
    assert ref == pr_links.ClosingRef(REPO, 12, "github://acme/widgets/issues/12", True)
    assert pr_links.closing_numbers(
        "fixed #1\nclosed #2\nresolves: #3\nFix #4\n* close #5\nFixes acme/widgets#6\n"
        "Closes https://github.com/acme/widgets/issues/7",
        repository=REPO,
    ) == [1, 2, 3, 4, 5, 6, 7]


def test_an_issue_of_another_repository_is_a_reference_and_no_number() -> None:
    """`other/repo#12` and its URL name that repository's issue, never #12 of this one."""
    for body in ("Fixes other/repo#12", "Fixes https://github.com/other/repo/issues/12"):
        assert _refs(body) == [("other/repo", 12, False)]
        assert pr_links.closing_numbers(body, repository=REPO) == []


def test_the_repository_reads_in_any_case_and_each_issue_once_in_text_order() -> None:
    assert _refs("Fixes #13\nCloses #12\nFixes #13", "Acme/Widgets") == [
        (REPO, 13, True),
        (REPO, 12, True),
    ]
    assert _refs("Closes https://github.com/Acme/Widgets/issues/77") == [(REPO, 77, True)]


def test_a_description_is_read_for_twenty_issues_at_most() -> None:
    body = "\n".join(f"Fixes #{n}" for n in range(1, 40))
    assert pr_links.closing_numbers(body, repository=REPO) == list(range(1, 21))


def test_a_reference_into_the_repository_is_strong_and_any_other_a_lead() -> None:
    refs = pr_links.closing_refs("Closes #12\nFixes other/repo#3", repository=REPO)
    own, other = pr_links.assertions(CHANGE, refs, repository=REPO, author="Ada")
    version = reference_rules.default_rule(pr_links.CLOSING_RULE).version
    assert own.relation == "fixes" and own.basis is Basis.STATED
    assert (own.from_address, own.to_address) == (CHANGE, "github://acme/widgets/issues/12")
    assert own.authority is Authority.STRONG and own.authority_rule == pr_links.TRUST_ID
    assert own.asserter == pr_links.asserter(version)
    assert own.asserter == extractor_asserter("code.closing", pr_links.CLOSING_RULE, version)
    assert own.asserter == f"extractor:code.closing/closing_references@{version}"
    assert other.to_address == "github://other/repo/issues/3"
    assert other.authority is Authority.LEAD and other.authority_rule == ""
    # the class owns every version of the extractor, and nothing of a source's
    assert owns(pr_links.asserter(version + 1), pr_links.ASSERTER_CLASS)
    assert not owns("extractor:docs/closing_references@1", pr_links.ASSERTER_CLASS)


def test_the_trust_entry_names_the_repositorys_issues() -> None:
    (entry,) = pr_links.trust("Acme/Widgets")
    assert entry.rule == pr_links.CLOSING_RULE and entry.field == "body"
    assert entry.container == "github://acme/widgets/issues/"


def test_owners_and_addresses_are_no_documents() -> None:
    """The source key can be no source's name or id, so no derive of a source writes or
    retracts the closing rows, and the owner is an address no document holds."""
    assert not SOURCE_NAME_RE.fullmatch(pr_links.CODE_SOURCE_KEY)
    with pytest.raises(ValueError):
        uuid.UUID(pr_links.CODE_SOURCE_KEY)
    assert pr_links.change_address("Acme/Widgets", 7) == CHANGE
    assert pr_links.owner_of(CHANGE) == "code:closing/github://acme/widgets/pull/7"
    assert pr_links.change_prefix(REPO) == "code:closing/github://acme/widgets/pull/"
    assert pr_links.owner_of(CHANGE).startswith(pr_links.change_prefix("ACME/widgets"))


@pytest.mark.parametrize(
    ("repository", "closable"),
    [
        ("Acme/Widgets", True),
        ("git.example.org/acme/widgets", True),
        ("widgets", False),
        ("", False),
        ("acme/", False),
        ("/widgets", False),
    ],
)
def test_only_a_repository_named_with_its_owner_states_closure(
    repository: str, closable: bool
) -> None:
    """A bare name gives its changes and issues no address that names the repository."""
    assert pr_links.closable(repository) is closable


def test_a_repository_named_with_its_host_closes_its_own_issues() -> None:
    """An entry off GitHub names its repository `host/owner/name`: a bare `#12` is that
    repository's issue, a strong link."""
    repository = "git.example.org/Acme/Widgets"
    (ref,) = pr_links.closing_refs("Closes #12", repository=repository)
    own = "git.example.org/acme/widgets"
    assert ref == pr_links.ClosingRef(own, 12, f"github://{own}/issues/12", True)
    change = pr_links.change_address(repository, 7)
    (link,) = pr_links.assertions(change, [ref], repository=repository, author="ada")
    assert link.authority is Authority.STRONG and link.authority_rule == pr_links.TRUST_ID


def test_numbers_are_read_from_the_repositorys_own_addresses() -> None:
    addresses = [
        "github://acme/widgets/issues/12",
        "github://acme/widgets/pull/7",
        "github://other/repo/issues/3",
        "github://acme/widgets/issues/12x",
        "github://acme/widgets/issues/",
    ]
    assert pr_links.numbers_in(addresses, REPO, changes=False) == {12}
    assert pr_links.numbers_in(addresses, "Acme/Widgets", changes=True) == {7}


def test_the_rules_digest_moves_with_the_rule_version(monkeypatch: pytest.MonkeyPatch) -> None:
    digest = pr_links.rules_digest()
    assert len(digest) == 16 and digest == pr_links.rules_digest()
    assert digest_parts(digest_text({pr_links.CLOSING_CLASS: digest})) == {"closing": digest}
    rule = reference_rules.default_rule(pr_links.CLOSING_RULE)
    newer = reference_rules.compile(rule.model_copy(update={"version": rule.version + 1}))
    monkeypatch.setattr(pr_links, "_compiled", lambda: newer)
    assert pr_links.rules_digest() != digest
