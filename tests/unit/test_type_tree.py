"""`type_tree`: a spelling resolves to the accepted type it names by its name or an alias,
in the vocabulary's comparison space; to a pending type where no accepted one holds it;
to several where two accepted types claim it; else to none."""

from __future__ import annotations

from server.identity.domain import type_tree
from server.identity.domain.type_tree import TypeEntry, TypeLookup

TREE = type_tree.build(
    [
        TypeEntry("account", "accepted", ("client",)),
        TypeEntry("customer", "accepted", ("client", "patron")),
        TypeEntry("service", "accepted", ("svc",)),
        TypeEntry("ticket", "pending", ("issue",)),
        TypeEntry("patron", "pending"),
        TypeEntry("team", "tombstoned"),
    ]
)


def test_a_name_or_alias_resolves_in_any_spelling() -> None:
    assert TREE.resolve("Services") == TypeLookup("accepted", "service")
    assert TREE.resolve("SVC") == TypeLookup("accepted", "service")
    assert TREE.resolve("patron") == TypeLookup("accepted", "customer")


def test_an_alias_two_accepted_types_claim_names_both() -> None:
    assert TREE.resolve("Clients") == TypeLookup("ambiguous", among=("account", "customer"))
    assert "client" not in TREE.by_key


def test_a_pending_type_resolves_where_no_accepted_type_holds_its_spelling() -> None:
    assert TREE.resolve("issues") == TypeLookup("pending", "ticket")
    # `patron` is an accepted type's alias: the accepted type answers.
    assert "patron" not in TREE.pending


def test_a_retired_or_unknown_type_resolves_to_none() -> None:
    assert TREE.resolve("team") == TypeLookup("unknown")
    assert TREE.resolve("") == TypeLookup("unknown")


def test_the_accepted_types_by_name_and_a_flat_expansion() -> None:
    assert list(TREE.accepted) == ["account", "customer", "service"]
    assert TREE.expand("service") == frozenset({"service"})
    assert not TREE.empty
    assert type_tree.EMPTY.empty
    assert type_tree.build([TypeEntry("ticket", "pending")]).empty
