"""A name's part of a worker state key (`server.core.state_keys`): it holds no
separator, `unquote` gives its name back, no two names share one, and a name with neither
`%` nor `/` is its own part, so the key of such names is the one a deployment holds."""

from __future__ import annotations

from urllib.parse import unquote

import pytest

from server.core.state_keys import key_part

# names that hold the separator, the escape character or what an escape looks like
_ESCAPED = ["a/b", "/", "a/", "/b", "50%", "%", "a%2Fb", "a%252Fb", "%2f", "%25", "é/%", "a//b"]
# names of every other alphabet a stored row can hold
_PLAIN = ["", "acme", "team-alpha", "u-jo.doe-0123abcd", "a b", "a:b?c#d&e=f+g", "é", "a\\b", "~"]


@pytest.mark.parametrize("name", _PLAIN)
def test_a_name_with_neither_character_is_its_own_part(name: str) -> None:
    assert key_part(name) == name


@pytest.mark.parametrize(
    ("name", "part"),
    [("a/b", "a%2Fb"), ("50%", "50%25"), ("a%2Fb", "a%252Fb"), ("é/%", "é%2F%25")],
)
def test_a_part_escapes_the_escape_character_and_the_separator_alone(name: str, part: str) -> None:
    assert key_part(name) == part


@pytest.mark.parametrize("name", _ESCAPED + _PLAIN)
def test_a_part_holds_no_separator_and_unquotes_to_its_name(name: str) -> None:
    part = key_part(name)
    assert "/" not in part
    assert unquote(part) == name


def test_no_two_names_share_a_part_and_no_two_pairs_a_joined_key() -> None:
    names = _ESCAPED + _PLAIN
    assert len({key_part(n) for n in names}) == len(names)
    pairs = [(a, b) for a in names for b in names]
    assert len({f"{key_part(a)}/{key_part(b)}" for a, b in pairs}) == len(pairs)
    # joined as they are, these two pairs are one string
    assert "a/b" + "/" + "c" == "a" + "/" + "b/c"
    assert f"{key_part('a/b')}/{key_part('c')}" != f"{key_part('a')}/{key_part('b/c')}"
