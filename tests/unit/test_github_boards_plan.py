"""The pure board rules of a `github` source (`kinds.github_boards`): which boards its items
select, the asserter its rows of each board are written as, which titles a rule proposes,
and what a complete listing makes of its items: members with their attributes keyed by
field id, the Status field carried once, and the withheld, unindexed, draft and pending
items counted, never members; an approved board leaves the stored proposals."""

from __future__ import annotations

import pytest

from server.clients.github_issues import BoardItem
from server.knowledge.domain.item_links import owns
from server.knowledge.domain.kinds import github
from server.knowledge.domain.kinds.github_boards import (
    BoardId,
    asserter,
    attributes,
    board_address,
    board_of,
    matching_rule,
    open_proposals,
    plan,
    selected,
)

REPO, OTHER = "acme/widgets", "acme/gadgets"
FIELDS = {
    "PVTSSF_status": ("Status", "SINGLE_SELECT"),
    "PVTF_points": ("Points", "NUMBER"),
    "PVTF_notes": ("Notes", "TEXT"),
    "PVTF_due": ("Due", "DATE"),
}


def _item(kind: str = "issue", name: str = REPO, n: int = 1, **kw: object) -> BoardItem:
    return BoardItem(kind, name, n, bool(kw.get("archived")), kw.get("values") or {})  # type: ignore[arg-type]


def test_two_items_of_one_owner_naming_a_board_select_it_once() -> None:
    items = [
        {"type": "repository", "owner": "Acme", "name": "widgets", "boards": [7, 10]},
        {"type": "repository", "owner": "acme", "name": "gadgets", "boards": [7]},
        {"type": "repository", "owner": "other", "name": "tools"},
    ]
    assert selected(items) == [BoardId("acme", 7), BoardId("acme", 10)]
    assert board_address(BoardId("acme", 7)) == "github://acme/projects/7"
    assert board_of("acme/7") == BoardId("acme", 7) and board_of("acme/x") is None


def test_a_sources_listing_of_a_board_owns_no_other_boards_or_sources_rows() -> None:
    seven, seventy = (
        asserter("widgets", BoardId("acme", 7)),
        asserter("widgets", BoardId("acme", 70)),
    )
    theirs = asserter("tools", BoardId("acme", 7))
    assert seven == "board:widgets/acme/7"
    assert owns(seven, seven)
    assert not owns(seventy, seven) and not owns(seven, seventy)
    assert not owns(theirs, seven) and not owns(seven, theirs)


@pytest.mark.parametrize(
    ("rules", "title", "rule"),
    [
        (["Roadmap *"], "roadmap 2027", "Roadmap *"),
        (["Roadmap *"], "The roadmap 2027", ""),
        (["*bugs", "q?"], "Q4", "q?"),
        (["[ab]*"], "Backlog", "[ab]*"),
        ([], "Roadmap", ""),
    ],
)
def test_a_rule_matches_the_whole_title_without_case(
    rules: list[str], title: str, rule: str
) -> None:
    assert matching_rule(rules, title) == rule


def test_the_rules_option_takes_twenty_rules_of_a_hundred_characters() -> None:
    assert github.parse_board_rules(["a*", "a*", "b"]) == ("a*", "b")
    assert github.parse_board_rules([]) == ()
    for bad in (["r"] * 21, ["x" * 101], [""], ["tab\there"], "Roadmap *", [7]):
        with pytest.raises(ValueError):
            github.parse_board_rules(bad)


def test_a_listing_counts_what_it_does_not_link() -> None:
    items = [
        _item(n=1),
        _item("hidden", "", 0),
        _item(name="elsewhere/tools", n=2),
        _item(name="elsewhere/tools", n=3),
        _item("draft", "", 0),
        _item("change", REPO, 4),
        _item(name="acme/unheld", n=5),
        _item(n=6),
        _item(n=8, archived=True),
        _item("draft", "", 0, archived=True),
        _item("hidden", "", 0, archived=True),
        _item(name="elsewhere/tools", n=9, archived=True),
    ]
    stored = {github.address(REPO, 1)}
    p = plan(
        items,
        fields=FIELDS,
        inside={REPO, OTHER, "acme/unheld"},
        indexed={REPO: False},
        stored=stored,
        attribute_cap=16,
    )
    assert list(p.members) == [github.address(REPO, 1)]
    assert dict(p.counts) == {
        "member": 1,
        "withheld": 3,
        "not_indexed": 2,
        "drafts": 1,
        "pending": 1,
    }
    assert dict(p.withheld_by_repository) == {"elsewhere/tools": 2}
    assert p.pending == {github.address(REPO, 6)}


def test_after_a_partial_installation_list_only_a_repository_known_outside_is_withheld() -> None:
    """`inside` then holds only the part of the installation's list a turn read: a
    repository past it is outside only when the board's last listing counted it so."""
    items = [_item(name="elsewhere/tools", n=2), _item(name="acme/unlisted", n=3)]
    p = plan(
        items,
        fields={},
        inside={REPO},
        indexed={REPO: False},
        stored=set(),
        attribute_cap=16,
        outside={"elsewhere/tools"},
    )
    assert (p.counts["withheld"], p.counts["not_indexed"]) == (1, 1)
    assert dict(p.withheld_by_repository) == {"elsewhere/tools": 1}


def test_a_change_of_a_repository_that_reads_pulls_is_a_member() -> None:
    uri = github.pull_address(REPO, 4)
    p = plan(
        [_item("change", REPO, 4)],
        fields={},
        inside={REPO},
        indexed={REPO: True},
        stored={uri},
        attribute_cap=16,
    )
    assert p.members == {uri: {}}


def test_attributes_are_the_status_then_each_other_carried_field_by_its_id() -> None:
    values = {
        "PVTSSF_status": ("SINGLE_SELECT", "Done"),
        "PVTF_points": ("NUMBER", "3"),
        "PVTF_notes": ("TEXT", "free text"),
        "PVTF_due": ("DATE", "2027-03-01"),
    }
    # The Status field is carried as `status` alone, never again under its id.
    assert attributes(values, FIELDS, cap=16) == {
        "status": "Done",
        "field.PVTF_points": "3",
        "field.PVTF_due": "2027-03-01",
    }
    # The cap keeps the status and the first fields in the board's order.
    assert attributes(values, FIELDS, cap=2) == {"status": "Done", "field.PVTF_points": "3"}
    # A renamed field keeps its key: the name is a label, never the key.
    renamed = {**FIELDS, "PVTF_points": ("Estimate", "NUMBER")}
    assert attributes(values, renamed, cap=16)["field.PVTF_points"] == "3"
    # No field named Status: no `status`.
    plain = {k: v for k, v in FIELDS.items() if k != "PVTSSF_status"}
    assert "status" not in attributes(values, plain, cap=16)


def test_an_approved_board_leaves_the_proposals() -> None:
    proposed = [
        {"owner": "acme", "number": 7, "title": "Roadmap"},
        {"owner": "acme", "number": 8, "title": "Roadmap 2028"},
    ]
    assert open_proposals(proposed, [BoardId("acme", 7)]) == [proposed[1]]
    assert open_proposals(proposed, []) == proposed
