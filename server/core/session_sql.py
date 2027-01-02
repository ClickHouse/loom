"""How a statement finds the rows of one coding session, and whose of them it reads.

A row names its session in `session_id`, or one of the session's runs and not the session:
a hook's or an SDK's call and a worker's row can hold the run alone, and a call made before
its run moved here names the session the run was in then, so it is in the reads of both.
Both labels are the caller's to send, so a label finds rows and opens none: every read here
binds the namespaces the caller reads, and outside those it administers it takes the
caller's own rows alone (`seen`)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.core import ch_params
from server.core.principals import COLLECTION_PREFIX

# The window a session is read in.
WINDOW: Final = "ts >= {since:DateTime} AND ts < {until:DateTime}"
# Each branch of a read of the session's rows; an OR of two columns would use no bloom index.
BY_SESSION: Final = "session_id = {sid:String}"
BY_RUN: Final = "session_id != {sid:String} AND run_id IN {runs:Array(String)}"
# `BY_RUN` over every run begun in the session in the namespaces read, for a read past the
# bound of the runs listed, where there is no list of them.
BY_ANY_RUN: Final = (
    "session_id != {sid:String} AND run_id IN (SELECT run_id FROM loom.agent_runs"
    " WHERE org = {org:String} AND namespace IN {ns:Array(String)} AND session_id = {sid:String})"
)


@dataclass(frozen=True, slots=True)
class SessionRows:
    """One session's rows, as the caller may read them."""

    org: str
    session_id: str
    runs: tuple[str, ...]  # the runs that began in the session
    namespaces: tuple[str, ...]  # those the caller reads
    admin: tuple[str, ...]  # those of them where it reads everyone's rows
    own_subjects: tuple[str, ...]  # the caller's own, in lower case
    since: datetime
    until: datetime

    def params(self) -> dict[str, Any]:
        """What `labelled` and `seen` bind."""
        return {
            "org": self.org,
            "sid": self.session_id,
            "runs": list(self.runs),
            "ns": list(self.namespaces),
            "admin": list(self.admin),
            "own_subjects": list(self.own_subjects),
            "since": self.since,
            "until": self.until,
        }


def among_bound(among: Sequence[str] | None) -> tuple[str, dict[str, Any]]:
    """The term that bounds a read of where a session's rows lie to `among`, the namespaces
    the caller's token lists, and to the collections, which a grant opens whatever a token
    lists, and its parameters: a list longer than one form field is bound in as many
    parameters as it takes (`ch_params.one_of`). None bounds nothing."""
    if among is None:
        return "", {}
    listed, params = ch_params.one_of("namespace", among, "among")
    term = f" AND ({listed} OR startsWith(namespace, {{collections:String}}))"
    return term, {**params, "collections": COLLECTION_PREFIX}


def own(column: str) -> str:
    """The rows whose `column`, a token's bare subject, is the caller's."""
    return f"lowerUTF8({column}) IN {{own_subjects:Array(String)}}"


def seen(column: str) -> str:
    """The rows the caller may read: every one of a namespace it administers, else its own."""
    return f"(namespace IN {{admin:Array(String)}} OR {own(column)})"


def labelled(
    select: str, table: str, where: str, *, connections: bool = False, by_run: str = BY_RUN
) -> str:
    """The session's rows of `table` that hold `where`, each once: those that name the
    session, then those that name one of its runs (`by_run`) and no session or another.
    `connections` adds the background rows that name no session but the implicit run of an
    MCP connection (`{conns}`)."""
    head = (
        f"SELECT {select} FROM {table} WHERE org = {{org:String}}"
        f" AND namespace IN {{ns:Array(String)}} AND {WINDOW} AND {where}"
    )
    branches = [f"{head} AND {BY_SESSION}", f"{head} AND {by_run}"]
    if connections:
        branches.append(
            f"{head} AND kind = 'worker' AND session_id IN ('', '-')"
            " AND run_id IN {conns:Array(String)}"
        )
    return " UNION ALL ".join(branches)
