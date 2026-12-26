"""The pure side of reading links: rows to logical links, the reader's rendering, the
served order and the cursor's checks."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import cursor_envelope
from server.core.errors import CursorFiltersChangedError, CursorInvalidError
from server.identity.domain import relations
from server.knowledge.domain.item_links import (
    CHECKS,
    EPOCH,
    EndRow,
    LinkPosition,
    WalkCursor,
    collapse,
    hub_order,
    merge_forms,
    node_name,
    position_of,
    render,
    walk_digest,
)

AT = datetime(2026, 12, 1, 12, 0)
SEED, ISSUE, EDIT = 11, 22, 33


def row(
    other: int = ISSUE,
    *,
    asserter: str = "stated:text",
    relation: str = "references",
    direction: str = "out",
    authority: str = "strong",
    basis: str = "stated",
    at: datetime = AT,
    end: int = SEED,
    valid_from: datetime = EPOCH,
    valid_to: datetime = EPOCH,
    attributes: dict[str, str] | None = None,
) -> EndRow:
    return EndRow(
        end, relation, direction, "pub", "docs/owner.md", asserter, other, "a", f"o{other}",
        basis, authority, "", attributes or {}, valid_from, valid_to, at,
    )  # fmt: skip


def test_the_rows_of_one_link_read_as_one() -> None:
    links = collapse([row(asserter="stated:text"), row(asserter="field:refs"), row(other=44)])
    assert [(link.other_key, link.asserters) for link in links] == [
        (ISSUE, ("field:refs", "stated:text")),
        (44, ("stated:text",)),
    ]


def test_strongest_authority_its_basis_and_union_validity() -> None:
    (link,) = collapse(
        [
            row(asserter="stated:text", authority="lead", basis="stated", at=AT + timedelta(1),
                valid_from=AT, valid_to=AT + timedelta(2)),
            row(asserter="field:a", basis="inferred", valid_from=AT - timedelta(1),
                valid_to=AT + timedelta(1), attributes={"k": "a"}),
            row(asserter="field:b", basis="declared", valid_from=AT, valid_to=AT,
                attributes={"k": "b"}),
        ]
    )  # fmt: skip
    assert (link.authority, link.basis) == ("strong", "declared")
    assert link.attributes == {"k": "a"}  # the strongest part first in asserter order
    assert (link.valid_from, link.valid_to) == (AT - timedelta(1), AT + timedelta(2))
    assert link.asserted_at == AT + timedelta(1)
    (open_ended,) = collapse([row(valid_to=AT), row(asserter="field:x")])
    assert (open_ended.valid_from, open_ended.valid_to) == (None, None)


def test_the_inverse_name_reads_from_the_other_side() -> None:
    index = relations.index(())
    (out,) = collapse([row(relation="fixes")])
    (inbound,) = collapse([row(relation="fixes", direction="in")])
    (plain,) = collapse([row(relation="no_inverse_here", direction="in")])
    assert render(out, index.inverse_of) == ("fixes", "out")
    assert render(inbound, index.inverse_of) == ("fixed_by", "in")
    assert render(plain, index.inverse_of) == ("no_inverse_here", "in")


def test_two_address_forms_of_one_target_merge() -> None:
    links = collapse([row(ISSUE, asserter="field:refs"), row(EDIT, asserter="stated:text")])
    assert len(links) == 2
    nodes = {SEED: "seed", ISSUE: "docs/d", EDIT: "docs/d"}
    (merged,) = merge_forms(links, lambda link: (nodes[link.end_key], nodes[link.other_key]))
    assert merged.asserters == ("field:refs", "stated:text")
    assert merged.owners == (("pub", "docs/owner.md"),)
    assert merged.other_key == min(ISSUE, EDIT)  # the smaller position
    assert len(merge_forms(links, lambda link: None)) == 2  # unresolved ends stay apart


def test_hub_order_sorts_strong_then_newest_then_key() -> None:
    links = collapse(
        [
            row(1, authority="lead", at=AT + timedelta(3)),
            row(2, at=AT),
            row(3, at=AT + timedelta(1)),
            row(4, at=AT + timedelta(1)),
        ]
    )
    assert [link.other_key for link in hub_order(links)] == [3, 4, 2, 1]
    positions = [position_of(link, sorted_block=True) for link in hub_order(links)]
    assert [p.rank for p in positions] == [0, 0, 0, 1] and positions == sorted(positions)
    tail = position_of(links[0], sorted_block=False)
    assert (tail.rank, tail.recency, tail.link) == (2, 0, ("references", 1, 1))


def _fields(after: list[Any], **over: Any) -> dict[str, Any]:
    fields = WalkCursor(
        "limit", 1, node_name(SEED), LinkPosition(0, -5, "fixes", 1, 7), AT
    ).fields()
    return {**fields, "after": after, **over}


@pytest.mark.parametrize(
    "after",
    [
        [2, -5, "fixes", 1, 7],  # recency in the key-order tail
        [0, 5, "fixes", 1, 7],  # a recency in the future
        [3, 0, "fixes", 1, 7],  # no such rank
        [0, -5, "", 1, 7],  # no relation
        [0, -5, "fixes", 3, 7],  # no such direction
        [0, -5, "fixes", 1, 0],  # no key is 0
        [0, -5, "fixes", 1],  # short
    ],
)
def test_a_forged_position_is_refused(after: list[Any]) -> None:
    packed = cursor_envelope.pack(_fields(after), "d")
    with pytest.raises(CursorInvalidError):
        cursor_envelope.unpack(packed, CHECKS, "d", 2048, position="hop, node, after")


def test_a_cursor_reads_back_as_it_was_made() -> None:
    cursor = WalkCursor(
        "nodes", 1, node_name(SEED), LinkPosition(2, 0, "fixes", 2, 7), AT.astimezone()
    )
    packed = cursor_envelope.pack(cursor.fields(), "d")
    got = WalkCursor.of(
        cursor_envelope.unpack(packed, CHECKS, "d", 2048, position="hop, node, after")
    )
    assert got == cursor
    with pytest.raises(CursorFiltersChangedError):
        cursor_envelope.unpack(packed, CHECKS, "e", 2048, position="hop, node, after")
    bad_node = cursor_envelope.pack({**cursor.fields(), "node": "docs/seed.md"}, "d")
    with pytest.raises(CursorInvalidError):
        cursor_envelope.unpack(bad_node, CHECKS, "d", 2048, position="hop, node, after")


def test_the_digest_binds_every_field_that_selects_links() -> None:
    def digest(**over: Any) -> str:
        fields: dict[str, Any] = {
            "relations": ["fixes", "mentions"], "authority": "strong", "direction": "both",
            "depth": 1, "limit": 50,
        }  # fmt: skip
        return walk_digest(["pub\ndocs/a.md"], **{**fields, **over})

    assert digest() == digest(relations=["mentions", "fixes"])
    for change in (
        {"relations": None}, {"authority": "all"}, {"direction": "out"}, {"depth": 2},
        {"limit": None},
    ):  # fmt: skip
        assert digest(**change) != digest()
    assert walk_digest(["pub\ndocs/b.md"], relations=None, authority="strong", direction="both",
                       depth=1, limit=None) != digest(relations=None, limit=None)  # fmt: skip
