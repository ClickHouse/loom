"""A definition's head, docstring-blind and own prints (`declaration.Prints`), which tell
a document anchor what kind of change its code took: a body edit keeps the head, a
parameter or a base changes it, a docstring edit leaves the docstring-blind print, and a
member's edit leaves its container's own print while its member print moves.

A defect these fail on: a body edit read as a signature change (or the reverse), a
comment, layout or rename that changes the head, a docstring edit that marks a section,
a container whose own print moves with every member, and a constructor read as a
container."""

from __future__ import annotations

import pytest

from server.code.app.memory_links import file_definitions
from server.code.domain.anchor import Definition


def _one(path: str, src: str, qualified_name: str) -> Definition:
    (d,) = [d for d in file_definitions(path, src.encode()) if d.qualified_name == qualified_name]
    return d


# (path, before, a body edit, a head edit, the qualified name)
_HEADS = [
    (
        "a.py",
        "def charge(card, amount):\n    return card.pay(amount)\n",
        "def charge(card, amount):\n    return card.pay(amount * 2)\n",
        "def charge(card, amount, currency):\n    return card.pay(amount)\n",
        "a::charge",
    ),
    (
        "a.ts",
        "export function charge(card: Card, amount: number): number {\n  return pay(card, amount);\n}\n",
        "export function charge(card: Card, amount: number): number {\n  return pay(card, amount * 2);\n}\n",
        "export function charge(card: Card, amount: number): string {\n  return pay(card, amount);\n}\n",
        "a::charge",
    ),
    (
        "a.go",
        "package a\n\nfunc Charge(card Card, amount int) int {\n\treturn pay(card, amount)\n}\n",
        "package a\n\nfunc Charge(card Card, amount int) int {\n\treturn pay(card, amount*2)\n}\n",
        "package a\n\nfunc Charge(card Card, amount int64) int {\n\treturn pay(card, amount)\n}\n",
        "root.a::Charge",
    ),
    (
        "A.java",
        "class A {\n  int charge(Card card, int amount) {\n    return pay(card, amount);\n  }\n}\n",
        "class A {\n  int charge(Card card, int amount) {\n    return pay(card, amount * 2);\n  }\n}\n",
        "class A {\n  <T> int charge(Card card, T amount) {\n    return pay(card, amount);\n  }\n}\n",
        "A::A.charge",
    ),
    (
        "a.rs",
        "fn charge(card: &Card, amount: u32) -> u32 {\n    pay(card, amount)\n}\n",
        "fn charge(card: &Card, amount: u32) -> u32 {\n    pay(card, amount * 2)\n}\n",
        "fn charge(card: &Card, amount: u64) -> u32 {\n    pay(card, amount)\n}\n",
        "crate::a::charge",
    ),
    (
        "a.cpp",
        "int charge(Card card, int amount) {\n  return pay(card, amount);\n}\n",
        "int charge(Card card, int amount) {\n  return pay(card, amount * 2);\n}\n",
        "long charge(Card card, int amount) {\n  return pay(card, amount);\n}\n",
        "charge",
    ),
]


@pytest.mark.parametrize(("path", "before", "body", "head", "name"), _HEADS)
def test_a_body_edit_keeps_the_signature(
    path: str, before: str, body: str, head: str, name: str
) -> None:
    was, now = _one(path, before, name), _one(path, body, name)
    assert was.sig_hash and was.sig_hash == now.sig_hash
    assert was.body_hash != now.body_hash


@pytest.mark.parametrize(("path", "before", "body", "head", "name"), _HEADS)
def test_parameters_return_types_and_generics_change_it(
    path: str, before: str, body: str, head: str, name: str
) -> None:
    assert _one(path, before, name).sig_hash != _one(path, head, name).sig_hash


def test_a_base_class_changes_a_classes_signature() -> None:
    was = _one("a.py", "class Invoice(Base):\n    rate = 2\n", "a::Invoice")
    now = _one("a.py", "class Invoice(Other):\n    rate = 2\n", "a::Invoice")
    assert was.sig_hash != now.sig_hash


def test_comments_whitespace_and_a_rename_keep_it() -> None:
    was = _one("a.py", "def charge(card, amount):\n    return card.pay(amount)\n", "a::charge")
    commented = _one(
        "a.py",
        "def charge(card,   amount):  # the card is charged\n\n    return card.pay(amount)\n",
        "a::charge",
    )
    renamed = _one("a.py", "def bill(card, amount):\n    return card.pay(amount)\n", "a::bill")
    assert was.sig_hash == commented.sig_hash == renamed.sig_hash


def test_overloads_are_joined_in_source_order() -> None:
    first = "export function f(a: number): number;\n"
    second = "export function f(a: string): string;\n"
    impl = "export function f(a: any): any {\n  return a;\n}\n"
    joined = _one("a.ts", first + second + impl, "a::f").sig_hash
    assert joined == _one("a.ts", first + second + impl, "a::f").sig_hash
    assert joined != _one("a.ts", second + first + impl, "a::f").sig_hash
    assert joined != _one("a.ts", first + impl, "a::f").sig_hash


def test_a_docstring_only_edit_keeps_the_docstring_blind_print() -> None:
    was = _one(
        "a.py", 'def charge(card):\n    """Charges."""\n    return card.pay()\n', "a::charge"
    )
    doc = _one(
        "a.py",
        'def charge(card):\n    """Charges the card once."""\n    return card.pay()\n',
        "a::charge",
    )
    code = _one(
        "a.py", 'def charge(card):\n    """Charges."""\n    return card.pay(2)\n', "a::charge"
    )
    assert was.body_hash != doc.body_hash and was.doc_blind_hash == doc.doc_blind_hash
    assert was.doc_blind_hash != code.doc_blind_hash


_CLASS = (
    "class Invoice(Base):\n    rate = 2\n\n    def total(self):\n        return {total}\n\n"
    "    def tax(self):\n        return 1\n"
)


def test_a_members_edit_keeps_its_containers_own_print_and_moves_its_member_print() -> None:
    was = _one("a.py", _CLASS.format(total="1"), "a::Invoice")
    now = _one("a.py", _CLASS.format(total="2"), "a::Invoice")
    assert was.own_hash and was.own_hash == now.own_hash
    assert [n for n, _ in was.member_prints] == ["rate", "total", "tax"]
    moved = {
        n for (n, a), (_, b) in zip(was.member_prints, now.member_prints, strict=True) if a != b
    }
    assert moved == {"total"}
    rebased = _one("a.py", _CLASS.format(total="1").replace("(Base)", "(Other)"), "a::Invoice")
    assert rebased.own_hash != was.own_hash


def test_a_leaf_has_no_own_print() -> None:
    d = _one("a.py", "def charge(card):\n    return card.pay()\n", "a::charge")
    assert (d.own_hash, d.member_prints) == ("", ())


def test_a_constructor_is_a_leaf_whatever_it_declares() -> None:
    """`constructor_declaration` holds the letters of `struct`, but none of its words is
    a container kind."""
    src = "class A {\n  A(int x) {\n    class Helper {\n      int y;\n    }\n  }\n}\n"
    ctor = _one("A.java", src, "A::A.A")
    assert (ctor.own_hash, ctor.member_prints) == ("", ())
    assert [n for n, _ in _one("A.java", src, "A::A.Helper").member_prints] == ["y"]


# Unchanged code under the current rules. A baseline taken under one print rule and a
# checked print under another would read as a change: a print that moves here ships with
# a `_RULES` bump, and the anchor worker hashes stored baselines again.
_PINNED_CLASS = (
    'class Invoice(Base):\n    """Bills."""\n    rate = 2\n\n'
    '    def total(self, a: int) -> int:\n        """Sums."""\n        return a\n'
)


def test_the_head_docstring_blind_and_own_prints_change_only_with_their_rules() -> None:
    from server.code.domain.declaration import fingerprint_version

    cls = _one("p.py", _PINNED_CLASS, "p::Invoice")
    method = _one("p.py", _PINNED_CLASS, "p::Invoice::total")
    pinned = (
        "9",
        ("fc8d8553039f356c", "85d0212178010029", "4fdc419d72c5d39e"),
        [("rate", "2aa06e65281568bc"), ("total", "2b6f917cbaf2164f")],
        ("fa59ed599b0ef4fc", "db3eb8e32aafa2bc"),
    )
    assert (
        fingerprint_version().split("-")[0],
        (cls.sig_hash[:16], cls.doc_blind_hash[:16], cls.own_hash[:16]),
        [(n, h[:16]) for n, h in cls.member_prints],
        (method.sig_hash[:16], method.doc_blind_hash[:16]),
    ) == pinned, "prints changed: bump _RULES in server/code/domain/declaration.py and re-pin"
