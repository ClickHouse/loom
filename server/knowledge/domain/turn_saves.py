"""Whether a conversation turn is saved and whose it is: the predicates every reader of a
turn's saved state or user shares.

ClickHouse-only, a save rewrites the turn's rows: `is_saved`, `saved_at`, and `user_id` to
the saver. Under the Postgres authority the rows keep what their writer wrote, and the
saved state is a Postgres head published to `loom.conversation_states`. A turn is saved
when its key's latest version there is saved, and its user is that version's `user_id`
when it names one, else the row's own (docs/architecture/storage-layout.md, "Conversation
state"). The head is keyed without a label set, so the copies of a key in a derived shadow
share one: a row there reads the head's saved state and saver only when that saver owns it
(`_own_head`).

Each builder takes the mode as `heads` (`pg.enabled()`, which the caller reads) and,
without it, returns the ClickHouse-only text. `bound` is the projection's WHERE: it binds
the org and holds the read to the keys or threads the statement reads, or, for a
namespace-wide read, to a user's claims or a namespace's saves (`claimed_bound`,
`saved_bound`), which the projection's skip indexes find.
"""

from __future__ import annotations

from server.core import naming
from server.knowledge.domain.turn_liveness import KEY_LIST, STATES


def _latest(bound: str, having: str) -> str:
    """The keys within `bound` whose latest version passes `having`."""
    return f"SELECT {KEY_LIST} FROM {STATES} WHERE {bound} GROUP BY {KEY_LIST} HAVING {having}"


# Rows of a namespace: every row takes its key's head. A row of a derived shadow, where each
# copy of a key shares the head, takes it only when its own user is the head's saver
# (`_own_head`).
_IN_NAMESPACE = f"NOT {naming.shadow_name_sql()}"


def _holder(user: str) -> str:
    """`user` in a derived shadow, where a row takes its key's head only when it is stored
    for that head's saver (`_own_head`), else '', since every row of a namespace takes it:
    over a row's `user_id` and over a head's, the term both sides of an IN compare."""
    return f"if({naming.shadow_name_sql()}, {user}, '')"


def saved_sql(bound: str, *, heads: bool) -> str:
    """The saved rows: the row's flag ClickHouse-only, and under the Postgres authority a
    key whose latest version within `bound` is saved, in a derived shadow only on the
    copy of that version's saver (`_own_head`)."""
    if not heads:
        return "is_saved"
    held = (
        f"SELECT {KEY_LIST}, {_holder('argMax(user_id, version)')} FROM {STATES}"
        f" WHERE {bound} GROUP BY {KEY_LIST} HAVING argMax(is_saved, version)"
    )
    return f"({KEY_LIST}, {_holder('user_id')}) IN ({held})"


def user_is_sql(param: str, bound: str, *, heads: bool) -> str:
    """The rows of the user `param` (a placeholder such as '{uid:String}'): the row's
    `user_id` ClickHouse-only, and under the Postgres authority also, in a namespace, a key
    whose latest version within `bound` names the user. A row of a derived shadow takes its
    key's head only when it is stored for that head's user (`_own_head`), so its own
    `user_id` answers alone. A row of another user is never claimed (a save checks the
    rows' owners first), so the row's own user needs no second test."""
    own = f"user_id = {param}"
    if not heads:
        return own
    claimed = _latest(bound, f"argMax(user_id, version) = {param}")
    return f"({own} OR ({_IN_NAMESPACE} AND ({KEY_LIST}) IN ({claimed})))"


def saved_by_sql(param: str, bound: str) -> str:
    """Under the Postgres authority, the rows whose key's latest version within `bound` is
    saved by the user `param`, in a derived shadow only that user's own copy (`_own_head`)."""
    saved = _latest(bound, f"argMax(is_saved, version) AND argMax(user_id, version) = {param}")
    return f"(({KEY_LIST}) IN ({saved}) AND ({_IN_NAMESPACE} OR user_id = {param}))"


def claimed_bound(scope: str, param: str) -> str:
    """A namespace-wide `bound` held to the keys the user `param` has a version of within
    `scope` (a WHERE over the projection's org and namespace), found by the projection's
    bloom filter on `user_id`; `user_is_sql` then confirms each on its latest version."""
    keys = f"SELECT {KEY_LIST} FROM {STATES} WHERE {scope} AND user_id = {param}"
    return f"{scope} AND ({KEY_LIST}) IN ({keys})"


def saved_bound(scope: str) -> str:
    """A namespace-wide `bound` held to the keys with a saved version within `scope`, found
    by the projection's minmax index on `is_saved`; `saved_sql` then confirms each on its
    latest version."""
    keys = f"SELECT {KEY_LIST} FROM {STATES} WHERE {scope} AND is_saved"
    return f"{scope} AND ({KEY_LIST}) IN ({keys})"


# `state_join`'s columns: the key's latest saver ('' with no version), whether that version
# is saved, and its `saved_at`.
SAVER = "state_user"
SAVED = "state_saved"
SAVED_AT = "state_saved_at"


def state_join(bound: str) -> str:
    """Under the Postgres authority, an ANY LEFT JOIN that gives each row of the
    loom.conversations read its key's latest version within `bound`: `SAVER`, `SAVED` and
    `SAVED_AT`, under the name `states` (no match reads '', false and NULL). It joins on
    the key with USING, so an unqualified key column reads the row's."""
    return (
        f" ANY LEFT JOIN (SELECT {KEY_LIST}, argMax(user_id, version) AS {SAVER},"
        f" argMax(is_saved, version) AS {SAVED}, argMax(saved_at, version) AS {SAVED_AT}"
        f" FROM {STATES} WHERE {bound} GROUP BY {KEY_LIST}) AS states USING ({KEY_LIST})"
    )


def _own_head(alias: str) -> str:
    """Whether a row read through `state_join` takes its key's latest version (of the table
    `alias`): every row of a namespace, and in a derived shadow, where each copy of a key
    shares the head, only a copy whose own user is the head's saver. A save of one reader's
    copy then shows on no other reader's, as `conversations._with_head` reads it with
    `copies`; a save of a copy stored for no user ('-') shows on none."""
    p = f"{alias}." if alias else ""
    return f"(NOT {naming.shadow_name_sql(f'{p}namespace')} OR states.{SAVER} = {p}user_id)"


def user_column(alias: str = "") -> str:
    """The message's user of a row read through `state_join`: the saver its key's latest
    version names when the row takes that version (`_own_head`), else the row's own
    `user_id` (of the table `alias`)."""
    p = f"{alias}." if alias else ""
    own = _own_head(alias)
    return f"if(states.{SAVER} NOT IN ('-', '') AND {own}, states.{SAVER}, {p}user_id)"


def saved_column(alias: str = "") -> str:
    """The message's saved flag of a row read through `state_join`: its key's latest
    version's when the row takes that version (`_own_head`), else false."""
    return f"(states.{SAVED} AND {_own_head(alias)})"


def saved_at_column(alias: str = "") -> str:
    """The message's `saved_at` of a row read through `state_join`: its key's latest
    version's when the row takes that version (`_own_head`), else NULL."""
    return f"if({_own_head(alias)}, states.{SAVED_AT}, NULL)"
