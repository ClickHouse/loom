"""Which bots of an org answered people they could not match to a Loom account, and where,
as the bots listing labels them: the ledger rows of their `assistant.ask` answers (the op
or the chat route, filed under agent `-`) that a trusted caller acting as itself filed
under `user_id` `unmapped:<id>` (`X-Loom-Unmapped-Person`), over the last `WINDOW_DAYS`
days. Both streams of the ledger are read: a mirrored answer's row is marked and kept in
`loom.agent_events_private`, with its identity. Only the rows of the namespaces the
listing names, those of the reader's view, are read."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Final

from server.core import ch_params
from server.core.ch import set_query_tag
from server.core.logging_config import log_value
from server.core.principals import UNMAPPED
from server.core.repo_base import _default_client

log = logging.getLogger(__name__)

WINDOW_DAYS: Final = 30  # not a setting: the "last 30 days" the label covers
# A listing answers without the label past this: the read runs on every page load.
READ_S: Final = 5  # not a setting: bounds one listing's wait, not what it finds

# One stream's rows. (org, namespace, agent, ts) is a prefix of both tables' ORDER BY; the
# operation and the bots' subjects filter before the user is read.
_STREAM_SQL = """
SELECT subject, namespace
FROM {table}
PREWHERE operation = 'assistant.ask' AND {subjects}
WHERE org = {{org:String}} AND {namespaces} AND agent = '-'
  AND ts >= now64(3) - toIntervalDay({{days:UInt32}})
  AND startsWith(user_id, {{unmapped:String}})
"""
_STREAMS = ("loom.agent_events", "loom.agent_events_private")
# One row a (bot, namespace) pair, so the LIMIT cuts nothing.
_UNMAPPED_SQL = """
SELECT DISTINCT subject, namespace
FROM ({streams})
LIMIT {{n:UInt32}}
"""


async def bots_answering_unmapped(
    org: str, subjects: Sequence[str], namespaces: Sequence[str]
) -> frozenset[tuple[str, str]] | None:
    """The (subject, namespace) pairs of `subjects` (`sa:<name>`) and `namespaces` with an
    `assistant.ask` answer (the op or the chat route) in `org` over the last WINDOW_DAYS
    days filed under an unmapped person.
    None when the ledger cannot be read within READ_S seconds, which is logged: the
    listing answers no label rather than a false one. No subject or no namespace reads
    nothing."""
    if not subjects or not namespaces:
        return frozenset()
    by_subject, subject_params = ch_params.one_of("subject", subjects, "subjects")
    by_namespace, namespace_params = ch_params.one_of("namespace", namespaces, "namespaces")
    streams = " UNION ALL ".join(
        _STREAM_SQL.format(table=table, subjects=by_subject, namespaces=by_namespace)
        for table in _STREAMS
    )
    set_query_tag("identity.bots_answering_unmapped")
    try:
        rows = await _default_client().query_all(
            _UNMAPPED_SQL.format(streams=streams),
            params={
                **subject_params,
                **namespace_params,
                "org": org,
                "days": WINDOW_DAYS,
                "unmapped": UNMAPPED,
                "n": len(subjects) * len(namespaces),
            },
            settings={"max_execution_time": READ_S},
        )
    except Exception as e:  # noqa: BLE001 — an unread label leaves the bots listed
        log.warning(
            "bots.list: the unmapped answers of %s's bots were not read (%s)",
            log_value(org),
            type(e).__name__,
        )
        return None
    return frozenset((str(r["subject"]), str(r["namespace"])) for r in rows)
