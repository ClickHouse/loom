"""Who may read one memory.

An empty `readers` list keeps the row's user and namespace reach. A non-empty
list replaces that reach: a read serves the row only to a principal the list
names. Loom Lite, and a server that does not require a token, trusts the
`user_id` the call declares. A server that requires a token uses the token's
subject, and the user id and agent id that subject names, never the body's
`user_id`.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from typing import Any

# The migration that adds `readers`. A write that stores a non-empty list waits
# until every live server runs it, so a server that does not read the column
# never serves a restricted row.
READERS_MIGRATION = 565

MAX_READERS = 64
MAX_READER_CHARS = 128
_OPEN = frozenset({"", "-", "*"})
_PREFIXES = ("user:", "agent:", "group:")


def normalize_readers(raw: Any) -> list[str]:
    """`raw` as stored principal ids: stripped, without blanks, one spelling each,
    in the order sent. A value that is not a list of short strings is refused."""
    if not isinstance(raw, list):
        raise ValueError("readers must be a list of principal ids")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("readers must be a list of principal ids")
        ident = item.strip()
        if not ident:
            continue
        if ident in _OPEN or len(ident) > MAX_READER_CHARS:
            raise ValueError(f"a reader id is at most {MAX_READER_CHARS} characters")
        if ident not in seen:
            seen.add(ident)
            out.append(ident)
    if len(out) > MAX_READERS:
        raise ValueError(f"readers holds at most {MAX_READERS} ids")
    return out


# The app installs this: domain code does not read the token. Unset, a call
# trusts the declared user id, which is what Lite and an open server do.
_resolver: Callable[[str | None], frozenset[str]] | None = None


def install_principal_resolver(fn: Callable[[str | None], frozenset[str]]) -> None:
    """How a read learns the caller's principals. The app installs it."""
    global _resolver
    _resolver = fn


# Same split as the principal resolver: domain code does not read the token.
_shared_caller: Callable[[str | None], bool] | None = None


def install_shared_caller(fn: Callable[[str | None], bool]) -> None:
    """How a write learns that the caller is the shared identity. The app installs it."""
    global _shared_caller
    _shared_caller = fn


def caller_is_shared(declared_user_id: str | None) -> bool:
    """Whether the caller is the shared identity.

    With the app's resolver installed, the rule matches `caller_principals`:
    Lite and a server that is not requiring a token use the declared user, and
    a required token uses its pin. The shared identity is not itself a
    principal (`declared_principals` drops it), so a grant asks this separately.
    """
    if _shared_caller is not None:
        return _shared_caller(declared_user_id)
    return (declared_user_id or "").strip() in {"", "-"}


def caller_principals(declared_user_id: str | None) -> frozenset[str]:
    """The principals the caller reads as.

    With the app's resolver installed, Lite (`storage == "chdb"`) and a server
    that is not requiring a token use the declared `user_id`, and a required
    token uses its subject. Without one, the declared `user_id` is the caller.
    """
    if _resolver is not None:
        return _resolver(declared_user_id)
    return declared_principals(declared_user_id)


def declared_principals(value: str | None) -> frozenset[str]:
    """The declared user id as a principal, or none for a blank, `-` or `*`."""
    text = (value or "").strip()
    if text in _OPEN:
        return frozenset()
    return frozenset({text})


def token_principals(subject: str, read_user_id: str, agent_principal: str) -> frozenset[str]:
    """A token's subject, its user id, its agent id, and each id after a
    `user:`, `agent:` or `group:` prefix."""
    found: set[str] = set()
    for raw in (subject, read_user_id, agent_principal):
        text = str(raw).strip()
        if not text or text in _OPEN:
            continue
        found.add(text)
        for prefix in _PREFIXES:
            if text.startswith(prefix) and len(text) > len(prefix):
                found.add(text[len(prefix) :])
    return frozenset(found)


def blocks(readers: Iterable[str] | None, principals: Collection[str]) -> bool:
    """Whether a non-empty reader list keeps the caller out. An empty list does not."""
    held = [r for r in (readers or ()) if r]
    if not held:
        return False
    return not (set(held) & set(principals))


def can_change(
    readers: Iterable[str] | None,
    principals: Collection[str],
    row_user: str,
    *,
    shared_caller: bool = False,
) -> bool:
    """Whether the caller may change this row's readers.

    A non-empty list admits a principal it names, and the row's user. The
    shared identity is not a principal, so `shared_caller` admits it on a row
    filed under that identity. An empty list admits the row's user, and any
    caller when that user is the shared one.
    """
    held = [r for r in (readers or ()) if r]
    writer = row_user in principals or (row_user in _OPEN and shared_caller)
    if held:
        return bool(set(held) & set(principals)) or writer
    if row_user in _OPEN:
        return True
    return row_user in principals


def kept_caller(principals: Collection[str]) -> str | None:
    """One id to leave on a first grant of a shared row.

    A colon-free user id when the caller has one. The spelling after `agent:`
    or `group:` is that agent, not a user. With no user id the prefixed agent
    id is kept, and with neither, the remaining subject, so the caller can
    still read and revoke."""
    real = [ident for ident in principals if ident and ident not in _OPEN]
    derived: set[str] = set()
    for ident in real:
        for prefix in ("agent:", "group:"):
            if ident.startswith(prefix) and len(ident) > len(prefix):
                derived.add(ident[len(prefix) :])
    plain = sorted(ident for ident in real if ":" not in ident and ident not in derived)
    if plain:
        return plain[0]
    agents = sorted(ident for ident in real if ident.startswith("agent:"))
    if agents:
        return agents[0]
    # A subject with no user id and no agent principal, such as a service account.
    rest = sorted(ident for ident in real if ident not in derived)
    return rest[0] if rest else None


def grant_list(
    readers: Sequence[str],
    principal: str,
    row_user: str,
    keep: str | None = None,
) -> list[str]:
    """The list after adding `principal`. The first grant on an open row keeps
    the row's user, or one caller id when that user is the shared one, so they
    can still read it and revoke."""
    base = list(readers)
    if not base:
        if row_user not in _OPEN:
            base.append(row_user)
        elif keep and keep not in _OPEN and keep not in base:
            base.append(keep)
    if principal not in base:
        base.append(principal)
    if len(base) > MAX_READERS:
        raise ValueError(f"readers holds at most {MAX_READERS} ids")
    return base


def revoke_list(readers: Sequence[str], principal: str) -> list[str] | None:
    """The list after removing `principal`, or None when it was not there."""
    if principal not in readers:
        return None
    return [r for r in readers if r != principal]


def reach_sql(
    user_term: str | None,
    params: dict[str, Any],
    principals: Collection[str],
    *,
    column: str = "readers",
) -> str:
    """The predicate that serves an open row under `user_term` and a restricted
    row to `principals`. No `user_term`: every open row, plus restricted rows
    the principals can read."""
    params["reader_ids"] = list(principals)
    shared = f"hasAny({column}, {{reader_ids:Array(String)}})"
    if user_term:
        return f"((empty({column}) AND ({user_term})) OR {shared})"
    return f"(empty({column}) OR {shared})"


def shared_open_user(where: list[str], user_id: str | None) -> tuple[list[str], str]:
    """The user term a search widens, and `where` with that term in its place.

    A named user also reads open rows filed under the shared identity, so one
    search returns both. The shared identity keeps the exact user test. A read
    that bound no user leaves the term out of `where`.
    """
    user_term = "e.user_id = {user_id:String}"
    if user_term in where and user_id and user_id not in _OPEN:
        opened = f"({user_term} OR e.user_id = '-')"
        return [opened if term == user_term else term for term in where], opened
    return where, user_term


def widen_user_term(
    where: list[str],
    params: dict[str, Any],
    principals: Collection[str],
    *,
    user_term: str,
    column: str,
) -> list[str]:
    """Replace `user_term` in `where` with `reach_sql` of it. A where that has
    no user term gains the open-or-shared predicate, so a namespace-wide read
    does not serve a restricted row."""
    params["reader_ids"] = list(principals)
    if user_term not in where:
        return [*where, reach_sql(None, params, principals, column=column)]
    opened = reach_sql(user_term, params, principals, column=column)
    return [opened if term == user_term else term for term in where]


def readers_of(row: Mapping[str, Any] | Any) -> list[str]:
    """The reader list on a row dict or a model, as strings."""
    raw = row.get("readers") if isinstance(row, Mapping) else getattr(row, "readers", None)
    if not raw:
        return []
    return [str(item) for item in raw if item]
