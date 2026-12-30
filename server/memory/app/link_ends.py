"""Which ends of the typed links in `loom.operator_edges` a request is served.

The link table is read by namespace name alone, and a link names a key at each end, so a
read that serves links (`memory.export_evidence`, `memory.backlinks`) serves one only
beside the items at both its ends.
"""

from __future__ import annotations

from collections.abc import Awaitable, Iterable, Mapping
from typing import Any, NamedTuple

import server.memory.store as memory_repo
from server.core import ch_params, label_scope
from server.core.background import gather_or_cancel
from server.core.ch import decision_reads, get_client
from server.memory.app.digest_chain import DIGEST_KEY_PREFIX, digest_key
from server.memory.store.reads import HiddenKeys


class Ends(NamedTuple):
    """Of some link ends, those the request is not served (`unserved`), and of each other
    end a row holds, the rows of it the request reads (`HiddenKeys.read`)."""

    unserved: set[str]
    read: Mapping[str, list[dict[str, Any]]]


async def unserved_ends(org: str, namespace: str, keys: Iterable[str]) -> set[str]:
    """Of `keys`, the link ends the request is not served (`judged_ends`)."""
    return (await judged_ends(org, namespace, keys)).unserved


async def judged_ends(org: str, namespace: str, keys: Iterable[str]) -> Ends:
    """Of `keys`, the link ends the request is not served, and the rows it reads of the
    others: a key whose rows the request's label scope hides (`hidden_keys`) is not served,
    nor is a session digest key no live row holds whose session's latest digest the request
    is not served (`withheld_digests`), since a link to it names the session and its place
    in the chain of digests. Both reads run side by side."""
    asked = {k for k in keys if k}
    # `gather_or_cancel` takes awaitables of one type: the results are typed here instead.
    reads: tuple[Awaitable[Any], ...] = (
        memory_repo.hidden_keys(org, namespace, asked),
        withheld_digests(org, namespace, asked),
    )
    found: HiddenKeys
    withheld: set[str]
    found, withheld = await gather_or_cancel(*reads)
    return Ends(unserved_of(found, withheld), found.read)


def unserved_of(found: HiddenKeys, withheld: set[str]) -> set[str]:
    """The keys not served, of those `found` judges and of the digest keys `withheld`
    names (`withheld_digests`): a key whose rows are hidden, and a withheld digest key,
    since a `summary:` key names a session's digest only when no live row holds it."""
    return found.hidden | (withheld - found.live)


async def withheld_digests(org: str, namespace: str, keys: Iterable[str]) -> set[str]:
    """Of `keys`, the session digest keys (`digest_chain.digest_key`) of the sessions whose
    latest digest is not proved from rows the request reads, as `memory.digests` proves one
    (`verified_summary_page`). The answer decides which links the request is served, so the
    reads run as decision reads."""
    sessions = {k.removeprefix(DIGEST_KEY_PREFIX) for k in keys if k.startswith(DIGEST_KEY_PREFIX)}
    if not sessions:
        return set()
    from server.memory.store.summary_pages import verified_summary_page

    # A page of links names thousands of sessions: bound in as many parameters as fit a form
    # field each.
    named_sessions, bound = ch_params.one_of("session_id", sorted(sessions), "sessions")
    params: dict[str, Any] = {"org": org, **bound}
    # The digests hold no label column: the namespace's names alone, and the rows they repeat.
    key = label_scope.key_sql(await label_scope.scope(org, [namespace]), params)
    where = [key, "org = {org:String}", "tombstoned_at IS NULL", named_sessions]
    with decision_reads():
        served = await verified_summary_page(
            get_client(),
            org=org,
            namespace=namespace,
            where=" AND ".join(where),
            params=params,
            limit=len(sessions),
            order="session",
        )
    return {digest_key(s) for s in sessions - {str(r["session_id"]) for r in served}}
