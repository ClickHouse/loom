"""When each token of the token list last called, as a reader is shown it: the newest row
of the token's subject on the ledger (both streams, `MASKED_EVENTS`) in the last 30 days,
of a namespace the reader's scope admits, and, for a call filed through a row not every
reader of its namespace reads, of a row the request is served. The cut is in the
statement, before the aggregate, so no row the reader may not read sets a time."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final

from server.core.repo_base import _CHClient, _default_client
from server.observability.store.event_reads import MASKED_EVENTS, served_labels

WINDOW_S: Final = 30 * 86_400  # not a setting: the "no calls in 30 days" the Tokens page names

_WHERE: Final = (
    "org = {org:String} AND subject IN {subjects:Array(String)}"
    " AND ts >= now64(3) - toIntervalSecond({window_s:UInt32})"
)


async def last_uses(
    org: str,
    subjects: Sequence[str],
    *,
    scope_where: str,
    scope_params: dict[str, Any],
    ch: _CHClient | None = None,
) -> dict[str, datetime]:
    """{subject: its newest call} of `subjects` in `org` over the last WINDOW_S seconds,
    counting no row of a namespace the scope (`resolve_org_scope`'s `scope_where`, bound in
    `scope_params`) leaves out nor one whose labels the request is not served. A subject
    with no such call is absent; no subject reads nothing. One row a subject, so the LIMIT
    cuts nothing."""
    if not subjects:
        return {}
    ch = ch or _default_client()
    where = _WHERE + scope_where
    params = {**scope_params, "org": org, "subjects": list(subjects), "window_s": WINDOW_S}
    params.update(await served_labels(org, where, params, ch=ch))
    rows = await ch.query_all(
        f"SELECT subject, max(ts) AS last_used FROM {MASKED_EVENTS} WHERE {where} "
        "GROUP BY subject LIMIT {n:UInt32}",
        params={**params, "n": len(subjects)},
    )
    return {str(r["subject"]): r["last_used"] for r in rows}
