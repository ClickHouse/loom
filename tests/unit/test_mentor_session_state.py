"""What a server process keeps of a session between its calls: the state of the mentor's
per-call channel. An entry is filed under the org, namespace, caller, user id and session
key of its calls. It holds the hint codes told, how many, and for a bounded number of keys
how often each was set, counted under a keyed digest of the key: no memory key.

The cases call the transports' mentor helpers, `call_hint` and the rule table. No
ClickHouse."""

from __future__ import annotations

import hashlib
import inspect
import re
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.core import ttl_cache
from server.insights.app import mentor as m
from server.insights.app import mentor_rules
from server.observability import ledger
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.principals import acting_as, principal
from tests.unit.test_mentor import _call, _told, _transports

# Longer than a digest, so its text cannot sit in one by chance.
_KEY = "user-b/visa-appointment/lease"
_OTHER = "user-b/passport/renewal-note"
_HERE = {"org": "o", "namespace": "ns", "agent": "a", "user_id": "user-b"}
_STORED = {"memory_id": "1"}
_MISS = {"found": False}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    m.reset_cache()
    monkeypatch.setattr(settings, "mentor_ttl_seconds", 3600, raising=False)
    monkeypatch.setattr(settings, "mentor_max_hints_per_session", 6, raising=False)
    yield
    m.reset_cache()
    # `_told` publishes the code on a context variable that outlives the case.
    ledger.set_hint_context("")


def _entries() -> dict[tuple[str, ...], dict[str, Any]]:
    """Every entry the process holds, by its address."""
    return {address: kept.value for address, kept in m._sessions._items.items()}


def _leaves(value: object) -> Iterator[object]:
    """Every object inside one value of an entry: a dict's keys and values, the members
    of a set or a list, anything else as itself."""
    if isinstance(value, dict):
        for name, held in value.items():
            yield from _leaves(name)
            yield from _leaves(held)
    elif isinstance(value, (set, frozenset, list, tuple)):
        for member in value:
            yield from _leaves(member)
    else:
        yield value


def _token(subject: str, **claims: Any) -> AuthInfo:
    return principal(subject=subject, org="o", namespaces=("ns",), **claims)


def _set(key: str = _KEY) -> dict[str, str]:
    return {"memory_key": key, "value": "v"}


@_transports
def test_a_sessions_state_holds_hint_codes_counts_and_digests(transport: str) -> None:
    """Twelve sets of one key, a set of another and a get that misses: the entry holds
    the two codes told, their number and a count for each key under an eight-byte digest,
    and neither key as a value, as a dict key or in its `repr`."""
    for _ in range(12):
        _told(transport, "memory.set", {**_HERE, **_set()}, _STORED, "sb")
    _told(transport, "memory.set", {**_HERE, **_set(_OTHER)}, _STORED, "sb")
    _told(transport, "memory.get", {**_HERE, "memory_key": _OTHER}, _MISS, "sb")
    ((address, entry),) = _entries().items()
    for leaf in (leaf for value in entry.values() for leaf in _leaves(value)):
        if isinstance(leaf, str):
            assert leaf in mentor_rules.CALL_HINT_OPS, leaf
        elif isinstance(leaf, bytes):
            assert len(leaf) == 8, leaf
        else:
            assert type(leaf) is int, leaf
    assert _KEY not in repr(entry) and _OTHER not in repr(entry)
    # No token is bound: the caller part of the address is empty.
    assert address == ("o", "ns", "", "user-b", "sb")
    assert (entry["shown"], entry["count"]) == ({"set_churn", "get_miss"}, 2)
    assert sorted(entry["set_counts"].values()) == [1, 12]


def test_the_fifth_set_of_a_key_is_told_the_same_sentence() -> None:
    told = [_call("memory.set", _set(), _STORED, session="sb", user="user-b") for _ in range(12)]
    assert told[:4] == [None] * 4 and told[5:] == [None] * 7
    assert told[4] == (
        "set_churn",
        "'user-b/visa-appointment/lease' was set 5 times this session: a value that changes "
        "every turn is working_memory.set, not a memory version each time.",
    )


def test_each_key_of_a_session_has_its_own_count() -> None:
    for key in (_KEY, _OTHER):
        assert [_call("memory.set", _set(key), _STORED) for _ in range(4)] == [None] * 4
    churn = _call("memory.set", _set(_OTHER), _STORED)
    assert churn is not None and churn[0] == "set_churn", churn
    assert churn[1].startswith(f"'{_OTHER}' was set 5 times this session: ")
    assert _KEY not in churn[1]


def test_a_keys_digest_is_keyed_by_a_value_of_the_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The digest is eight bytes for any string, a lone surrogate included, and depends
    on the key and on 16 bytes the process drew."""
    digest = mentor_rules._set_key_digest
    first = digest(_KEY)
    assert isinstance(first, bytes) and len(first) == 8
    assert digest(_KEY) == first and digest(_OTHER) != first
    assert first != hashlib.blake2b(_KEY.encode(), digest_size=8).digest()
    assert len(digest("\ud800")) == 8
    salt = mentor_rules._SET_KEY_SALT
    assert isinstance(salt, bytes) and len(salt) == 16
    monkeypatch.setattr(mentor_rules, "_SET_KEY_SALT", bytes(b ^ 0xFF for b in salt))
    assert digest(_KEY) != first


def test_set_churn_is_the_one_per_call_rule_that_reads_a_sessions_state() -> None:
    """Every per-call rule takes the state as `st`, and only `_rule_set_churn` names it
    again. A rule that starts to read or write the state fails here until the calls of the
    first case reach what it keeps."""
    reads = {
        rule.__name__
        for rule in mentor_rules.CALL_RULES
        if len(re.findall(r"\bst\b", inspect.getsource(rule))) > 1
    }
    assert reads == {"_rule_set_churn"}


@_transports
def test_two_callers_of_one_user_and_session_have_separate_states(transport: str) -> None:
    """Two tokens of different subjects send the same org, namespace, user id and session
    id: each has its own count of a key's sets and its own codes told."""
    one, two = _token("sa:one"), _token("sa:two")

    def code(auth: AuthInfo, op_name: str, body: dict[str, str], result: dict[str, Any]) -> Any:
        with acting_as(auth):
            hint = _told(transport, op_name, {**_HERE, **body}, result, "sb")
        return hint[0] if hint else None

    assert [code(one, "memory.set", _set(), _STORED) for _ in range(4)] == [None] * 4
    assert code(two, "memory.set", _set(), _STORED) is None
    assert code(one, "memory.set", _set(), _STORED) == "set_churn"
    misses = [code(auth, "memory.get", {"memory_key": _OTHER}, _MISS) for auth in (one, two) * 2]
    assert misses == ["get_miss", "get_miss", None, None]
    digest = mentor_rules._set_key_digest(_KEY)
    assert _entries() == {
        ("o", "ns", "process:sa:one", "user-b", "sb"): {
            "shown": {"set_churn", "get_miss"},
            "count": 2,
            "set_counts": {digest: 5},
        },
        ("o", "ns", "process:sa:two", "user-b", "sb"): {
            "shown": {"get_miss"},
            "count": 1,
            "set_counts": {digest: 1},
        },
    }


def test_a_caller_keeps_its_count_across_its_calls_and_its_tokens() -> None:
    """The caller is the token's actor as text: a subject's calls under two of its tokens
    are counted in one entry."""
    told = []
    for token_id in ("t1", "t1", "t2", "t2", "t3"):
        with acting_as(_token("ana@example.com", service_account=False, token_id=token_id)):
            told.append(_call("memory.set", _set(), _STORED, session="sb", user="user-b"))
    assert told[:4] == [None] * 4 and told[4] is not None and told[4][0] == "set_churn"
    assert list(_entries()) == [("o", "ns", "human:ana@example.com", "user-b", "sb")]


def test_the_sessions_hint_cap_and_key_bound_hold_for_each_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One caller at the session's hint cap and at its bound of counted keys leaves
    another caller of the same user and session its own cap and its own bound."""
    monkeypatch.setattr(settings, "mentor_max_hints_per_session", 1, raising=False)
    duplicate = {"duplicate_of": "k0"}
    with acting_as(_token("sa:one")):
        first = _call("memory.get", {"memory_key": "k"}, _MISS)
        assert first is not None and first[0] == "get_miss"
        assert _call("memory.set", _set("dup"), duplicate) is None
        for i in range(mentor_rules.SET_KEYS_MAX):
            assert _call("memory.set", _set(f"k{i}"), _STORED) is None
        assert _call("memory.set", _set("late"), _STORED) is None
    with acting_as(_token("sa:two")):
        told = _call("memory.set", _set("late"), duplicate)
        assert told is not None and told[0] == "set_duplicate"
    late = mentor_rules._set_key_digest("late")
    held = {address[2]: entry["set_counts"] for address, entry in _entries().items()}
    assert len(held["process:sa:one"]) == mentor_rules.SET_KEYS_MAX
    assert late not in held["process:sa:one"] and held["process:sa:two"] == {late: 1}


def test_an_entry_is_used_for_six_hours_from_its_own_first_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two callers of one user and session start five hours apart. Past the sixth hour of
    the first, its count starts again and the second's goes on."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ttl_cache, "time", clock)
    one, two = _token("sa:one"), _token("sa:two")

    def sets(auth: AuthInfo, n: int) -> list[Any]:
        with acting_as(auth):
            return [_call("memory.set", _set(), _STORED, session="sb") for _ in range(n)]

    assert sets(one, 4) == [None] * 4
    clock.advance(5 * 3600)
    assert sets(two, 4) == [None] * 4
    clock.advance(3600 + 1)
    assert sets(one, 1) == [None]
    churn = sets(two, 1)[0]
    assert churn is not None and churn[0] == "set_churn" and "5 times" in churn[1]
    digest = mentor_rules._set_key_digest(_KEY)
    counts = {address[2]: entry["set_counts"] for address, entry in _entries().items()}
    assert counts == {"process:sa:one": {digest: 1}, "process:sa:two": {digest: 5}}
