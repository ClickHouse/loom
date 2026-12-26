"""The issues a merged change closes, as the code plane reads them from its description
(`server.code.domain.pr_links`): the shipped closing rule's references, a bare `#N` read
as the entry's own repository, each a `fixes` link from the change, strong for the
entry's own issue and a lead to another repository's.

A defect these fail on: a reference with no keyword, a negated one, one in code, a
comment or a quote, or one in the middle of a sentence read as closing; another
repository's issue 12 read as the entry's issue 12, counted among its numbers or linked
strong; a host-qualified entry losing its bare references; an owner equal to the change
address, which a knowledge source's document at that address would own too; an asserter
a knowledge source's key could equal; or a rules digest that does not move when the rule
does."""

from __future__ import annotations

import uuid

import pytest

from server.code.domain import pr_links
from server.knowledge.domain import reference_rules
from server.knowledge.domain.item_links import (
    Authority,
    Basis,
    extractor_asserter,
    owns,
)
from server.tracker.domain.sources import SOURCE_NAME_RE

REPO = "acme/widgets"
ISSUE_12 = "github://acme/widgets/issues/12"


def _numbers(body: str, repository: str = REPO) -> list[int]:
    return pr_links.closing_numbers(body, repository=repository)


def test_a_closing_keyword_at_a_line_start_closes_the_entrys_issue() -> None:
    (ref,) = pr_links.closing_refs("Closes #12", repository=REPO)
    assert (ref.number, ref.address, ref.same_repository) == (12, ISSUE_12, True)
    assert _numbers("- Fixes #12\n* resolved: #13\nFix acme/widgets#14") == [12, 13, 14]
    assert _numbers("Closes https://github.com/Acme/Widgets/issues/15") == [15]
    assert _numbers("Closes #12\nFixes #12") == [12]


@pytest.mark.parametrize(
    "body",
    [
        "Adds a test fixture #12",
        "This change does not close #12",
        "We never fixed #12 here",
        "This also fixes #12",
        "```\nCloses #12\n```",
        "Run `Closes #12` to see",
        "<!-- Closes #12 -->",
        "> Closes #12",
        "Related to #12",
    ],
)
def test_what_names_no_closing_claim_closes_nothing(body: str) -> None:
    assert pr_links.closing_refs(body, repository=REPO) == []


@pytest.mark.parametrize(
    "body",
    [
        "Example:\n```\nfixes #31\n```\n",
        "Example:\n```text\nfixes #31\n",
        "Example:\r\n  ~~~\r\nfixes #31\r\n  ~~~\r\n",
        "Example:\n````\n```\nfixes #31\n````\n",
        "see `fixes #31`",
        "fixes `the parser` #31",
        "<!--\nCloses: https://github.com/acme/widgets/issues/31\n-->\n",
    ],
)
def test_a_reference_in_code_or_a_comment_hides_nothing_after_it(body: str) -> None:
    assert _numbers(body) == []
    assert _numbers(f"Fixes #32\n{body}") == [32]
    assert _numbers(f"{body}\nFixes #33") == ([] if body.endswith("```text\nfixes #31\n") else [33])


def test_another_repositorys_issue_is_a_lead_to_it_never_the_entrys() -> None:
    for body in ("Fixes other/project#12", "Fixes https://github.com/other/project/issues/12"):
        (ref,) = pr_links.closing_refs(body, repository=REPO)
        assert ref.address == "github://other/project/issues/12" and not ref.same_repository
        assert _numbers(body) == []
        (link,) = pr_links.assertions(pr_links.change_address(REPO, 5), [ref])
        assert (link.authority, link.authority_rule) == (Authority.LEAD, "")
        assert link.to_address != ISSUE_12


def test_a_host_qualified_entry_reads_its_owner_and_name() -> None:
    host = "git.example.com/Acme/Widgets"
    assert _numbers("Fixes #12\nFixes acme/widgets#13", host) == [12, 13]
    assert pr_links.change_address(host, 5) == "github://acme/widgets/pull/5"
    # A repository of one segment has no owner a bare `#N` could name, and with none every
    # reference is to another repository's issue.
    assert _numbers("Fixes #12", "widgets") == []
    (ref,) = pr_links.closing_refs("Fixes #12\nFixes acme/widgets#13", repository="")
    assert (ref.address, ref.same_repository) == ("github://acme/widgets/issues/13", False)


def test_each_reference_is_a_stated_fixes_link_from_the_change() -> None:
    change = pr_links.change_address("Acme/Widgets", 5)
    assert change == "github://acme/widgets/pull/5"
    (link,) = pr_links.assertions(change, pr_links.closing_refs("Closes #12", repository=REPO))
    version = reference_rules.default_rule(pr_links.CLOSING_RULE).version
    asserter = extractor_asserter(pr_links.CODE_SOURCE_KEY, pr_links.CLOSING_RULE, version)
    assert asserter == f"extractor:code.closing/closing_references@{version}"
    assert (link.relation, link.from_address, link.to_address) == ("fixes", change, ISSUE_12)
    assert (link.basis, link.authority) == (Basis.STATED, Authority.STRONG)
    assert (link.asserter, link.authority_rule) == (asserter, "code:closing_same_repository")
    assert owns(asserter, pr_links.ASSERTER_CLASS)
    assert not owns("extractor:widgets/closing_references@1", pr_links.ASSERTER_CLASS)


def test_the_owner_and_the_source_key_are_none_a_knowledge_source_takes() -> None:
    change = pr_links.change_address(REPO, 5)
    assert pr_links.owner_of(change) == "code:closing/github://acme/widgets/pull/5"
    assert pr_links.owner_of(change) != change
    assert pr_links.change_prefix(REPO) == "code:closing/github://acme/widgets/pull/"
    assert pr_links.owner_of(change).startswith(pr_links.change_prefix(REPO))
    assert not SOURCE_NAME_RE.fullmatch(pr_links.CODE_SOURCE_KEY)
    with pytest.raises(ValueError):
        uuid.UUID(pr_links.CODE_SOURCE_KEY)


def test_numbers_parse_back_from_the_entrys_own_addresses_only() -> None:
    assert pr_links.change_number("github://acme/widgets/pull/5", REPO) == 5
    assert pr_links.change_number("github://Acme/Widgets/pull/5", "acme/widgets") == 5
    assert pr_links.change_number("github://acme/widgets/issues/5", REPO) is None
    assert pr_links.change_number("github://other/project/pull/5", REPO) is None
    assert pr_links.issue_number(ISSUE_12, REPO) == 12
    assert pr_links.issue_number("github://acme/widgets/pull/12", REPO) is None
    assert pr_links.issue_number("https://example.com/acme/widgets/issues/12", REPO) is None


def test_the_rules_digest_moves_with_the_rule(monkeypatch: pytest.MonkeyPatch) -> None:
    before = pr_links.rules_digest()
    assert len(before) == 16 and before == pr_links.rules_digest()
    rule = reference_rules.default_rule(pr_links.CLOSING_RULE)
    newer = rule.model_copy(update={"version": rule.version + 1})
    monkeypatch.setattr(pr_links, "_compiled", lambda: reference_rules.compile(newer))
    assert pr_links.rules_digest() != before
    assert pr_links.asserter().endswith(f"@{rule.version + 1}")
