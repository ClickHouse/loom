"""A worker state key of an org and a namespace (`server.core.state_keys`): the org's part
holds no separator and `unquote` gives its name back, the namespace follows as it is, so
the key of an org whose name holds neither `%` nor `/` joins the two names as they are; no
two scopes share a key, and a key names the scope it was built for, or none."""

from __future__ import annotations

from urllib.parse import unquote

import pytest

from server.core.state_keys import key_part, org_parts, scope_key, scope_of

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


@pytest.mark.parametrize("name", _PLAIN)
def test_a_name_with_neither_character_has_one_spelling(name: str) -> None:
    assert org_parts(name) == (name,)


@pytest.mark.parametrize("name", _ESCAPED)
def test_a_name_with_either_character_is_spelled_as_written_and_as_it_is(name: str) -> None:
    """Fails when a reader of every key of an org misses the keys a build that writes
    names as they are keeps: the written form first, then the name."""
    assert org_parts(name) == (key_part(name), name)


@pytest.mark.parametrize("name", _ESCAPED + _PLAIN)
def test_a_part_holds_no_separator_and_unquotes_to_its_name(name: str) -> None:
    part = key_part(name)
    assert "/" not in part
    assert unquote(part) == name


def test_no_two_names_share_a_part() -> None:
    names = _ESCAPED + _PLAIN
    assert len({key_part(n) for n in names}) == len(names)


@pytest.mark.parametrize("namespace", _ESCAPED + _PLAIN)
def test_the_key_of_an_org_with_neither_character_joins_the_names_as_they_are(
    namespace: str,
) -> None:
    """Fails when a namespace's name changes such an org's key: the cursor a deployment
    holds under the joined names would start again."""
    assert scope_key("p/", "acme", namespace) == f"p/acme/{namespace}"


def test_no_two_scopes_share_a_key_and_each_key_names_its_scope() -> None:
    names = _ESCAPED + _PLAIN
    scopes = [(org, namespace) for org in names for namespace in names]
    keys = {scope_key("p/", *scope): scope for scope in scopes}
    assert len(keys) == len(scopes)
    assert all(scope_of(key, "p/") == scope for key, scope in keys.items())
    # joined as they are, these two scopes are one string
    assert scope_key("p/", "a/b", "c") == "p/a%2Fb/c"
    assert scope_key("p/", "a", "b/c") == "p/a/b/c"


@pytest.mark.parametrize(
    ("key", "scope"),
    [
        ("p/a/b/c", ("a", "b/c")),
        ("p/a/b/", ("a", "b/")),
        ("p/a/", ("a", "")),
        ("p/a/50%", ("a", "50%")),
        ("p/a/b%2Fc", ("a", "b%2Fc")),
        ("p/a%2Fb/c", ("a/b", "c")),
        ("p/50%25/n", ("50%", "n")),
        ("p/a%252Fb/c", ("a%2Fb", "c")),
    ],
)
def test_a_key_splits_at_its_first_separator_and_its_namespace_reads_as_written(
    key: str, scope: tuple[str, str]
) -> None:
    """Fails when a key is split at a later `/`, or when its namespace is unquoted."""
    assert scope_of(key, "p/") == scope


@pytest.mark.parametrize(
    "key",
    ["p/50%/n", "p/%/", "p/a%2fb/c", "p/a%41/c", "p/a%2/c", "p/a%", "p/acme", "q/acme/n"],
)
def test_a_key_the_builder_does_not_write_names_no_scope(key: str) -> None:
    """Fails when a first part `key_part` does not write, a key with no separator or a
    key of another prefix is read as a scope's."""
    assert scope_of(key, "p/") is None
