"""The ranking read of a namespace's worklist: the live rows that wait for a person's
decision, each under its kind, most served key first.

One statement per call. It reads `loom.memory` under FINAL without the value column,
tags each row with the kinds whose predicate it meets, joins the served reads over the
window of its key's copies stored under its own name (`served.by_key_sql`) and keeps `lim`
rows of each kind after the order, with the kind's whole count beside every row. Both
reads of `loom.memory` take the request's namespace condition (`label_scope`) on that
table after the merge, as the Review queue's count does (`conflicts.count_review`), so the
caller's own rows of a set read on its own rows wait there too. A version an open
publication request names waits in the review kinds, as that count counts it; the kinds
that report on the namespace's rows (`UNREQUESTED_KINDS`) and the served reads take the
condition without the requested versions. The rows of the changed-evidence kind are those
the caller names, each by the name it is stored under and its id, or by its id alone.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from typing import Any

from server.core import label_scope
from server.core.ch_params import chunks
from server.core.label_scope import LabelScope
from server.core.repo_base import _CHClient, _default_client
from server.identity.domain.read_scope import ReadFilters, scope_and
from server.memory.domain.capture_review import VISIBLE_PROPOSAL_SQL
from server.memory.domain.temporal_sql import DUPLICATE_SQL
from server.memory.domain.trust import STALE_SQL
from server.memory.domain.worklist import DUPLICATE, EVIDENCE_CHANGED
from server.memory.store.served import by_key_sql

# Kind → the predicate over a live `loom.memory` row that puts it in the kind. The names
# and their order are those of the `row` kinds of `server.memory.domain.worklist.KINDS`,
# without `EVIDENCE_CHANGED`: its predicate names the ids a call gives (`_statement`).
# The conflict and proposal predicates are those of the Review queue's count
# (`conflicts.count_review`); the conflict kind counts rows, as its `total` does, and a
# proposal another writer captured is left out where the caller sees only its own
# (`_statement`, `VISIBLE_PROPOSAL_SQL`). The duplicate predicate is `memory.dedup_list`'s
# (`DUPLICATE_SQL`). A proposed row is never a stale verification; a conflicted one can
# be, and is then a row of each kind.
KIND_SQL: dict[str, str] = {
    "conflict": "status = 'conflicted'",
    "stale_verification": "status IN ('active', 'conflicted') AND " + STALE_SQL,
    "proposal": "status = 'proposed'",
    DUPLICATE: DUPLICATE_SQL,
}

# A verification gone stale, a stored duplicate and a fact whose cited document changed
# are read as `namespace.validate`'s checks, `memory.dedup_list` and the curator's citing
# rule read them, with no version an open publication request lets in
# (`label_scope.without_requested`): a holder acts on such a version through its
# `publication_requested` entry. The conflict and proposal kinds count what the Review
# queue counts, a requested proposal among them.
UNREQUESTED_KINDS = ("stale_verification", DUPLICATE, EVIDENCE_CHANGED)


def _statement(
    label: LabelScope,
    params: dict[str, Any],
    scope_sql: str,
    evidence: Sequence[str] = (),
    *,
    own_captures: bool = False,
) -> str:
    """The ranking statement over the rows `label`'s namespace condition keeps, its values
    bound in `params`. `evidence` names the bound lists that make the changed-evidence
    kind: of (stored name, id) pairs (`evidence_rows_<n>`) or of ids alone
    (`evidence_ids_<n>`); with none the statement leaves the kind out. `own_captures`
    leaves out the proposals another actor captured, as `memory.proposals` does outside
    the caller's own namespace: the bound `viewer` is the actor whose captures stay."""
    predicates = dict(KIND_SQL)
    if own_captures:
        predicates["proposal"] += f" AND {VISIBLE_PROPOSAL_SQL}"
    if evidence:
        predicates[EVIDENCE_CHANGED] = " OR ".join(
            f"(namespace, memory_id) IN {{{name}:Array(Tuple(String, UUID))}}"
            if name.startswith("evidence_rows_")
            else f"memory_id IN {{{name}:Array(UUID)}}"
            for name in evidence
        )
    unrequested_label = label_scope.without_requested(label)
    # A row the caller reads only through an open publication request, which the reads
    # beside this one take no field for.
    requested_only = "0"
    if label.requested:
        # Bound under a prefix of its own beside the whole condition's `ls` names.
        unrequested = label_scope.namespaces_sql(
            unrequested_label, params, prefix="lw", table="loom.memory"
        )
        requested_only = f"NOT ({unrequested})"
        for kind in UNREQUESTED_KINDS:
            if kind in predicates:
                predicates[kind] = f"({predicates[kind]}) AND {unrequested}"
    kinds = ", ".join(f"if({predicate}, '{kind}', '')" for kind, predicate in predicates.items())
    # Each predicate in its own parentheses: one may hold an OR of its own.
    waiting = " OR ".join(f"({predicate})" for predicate in predicates.values())
    names = label_scope.namespaces_sql(label, params, table="loom.memory")
    # Each row counts the reads of its key's copies stored under its own name, so a kept
    # version and the shared one beside it count their own; a requested version's reads,
    # which a report on the namespace reads none of, are not summed.
    served = by_key_sql(unrequested_label, params, scope_sql, by_name=True)
    # The limit binds as `lim`: the oldest supported native client refuses a parameter
    # named `limit`. The id is selected as `id`: an alias named memory_id would shadow the
    # column.
    return f"""
    SELECT w.kind AS kind, toString(w.memory_id) AS id, w.memory_key AS memory_key,
           w.namespace AS namespace, w.agent AS agent, w.user_id AS user_id,
           w.session_id AS session_id,
           w.version AS version, w.redacted_at AS redacted_at, w.memory_type AS memory_type,
           w.source_class AS source_class, w.sensitivity AS sensitivity,
           w.updated_at AS updated_at,
           w.verified_by AS verified_by, w.verified_at AS verified_at,
           w.confirmed_at AS confirmed_at, w.requested_only AS requested_only,
           ifNull(s.served, 0) AS served_count, ifNull(s.agents, 0) AS served_agents,
           if(s.served > 0, s.last_at, NULL) AS last_served_at,
           count() OVER (PARTITION BY w.kind) AS total
    FROM (
        SELECT memory_id, memory_key, namespace, agent, user_id, session_id, version,
               redacted_at, memory_type, source_class, sensitivity, updated_at, verified_by,
               verified_at, confirmed_at, {requested_only} AS requested_only,
               arrayJoin(arrayFilter(k -> k != '', [{kinds}])) AS kind
        FROM loom.memory FINAL
        WHERE org = {{org:String}} AND {names} AND tombstoned_at IS NULL
          AND ({waiting}){scope_sql}
    ) AS w
    LEFT JOIN ({served}) AS s ON s.namespace = w.namespace AND s.memory_key = w.memory_key
    ORDER BY served_count DESC, updated_at ASC, w.memory_id ASC, w.namespace ASC
    LIMIT {{lim:UInt32}} BY kind
"""


async def ranked(
    org: str,
    namespace: str,
    since: date,
    limit: int,
    *,
    scope: ReadFilters,
    evidence_rows: Sequence[tuple[str, str]] | None = None,
    visible_to: str | None = None,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """At most `limit` waiting rows of each kind, ordered by the served reads on the days
    after `since` of the row's key stored under its name (most first), then the oldest
    write, then the id, then the name it is stored in. Each row carries its kind's whole
    count (`total`), its attestation (`verified_by`, `verified_at`) and the columns
    `lifecycle.served_rows` reads: the identity tuple, `version` and `redacted_at`. Its
    `namespace` is the one the row is stored in, a labelled row's derived shadow, where the
    Postgres authority holds its head and every read beside this one keys it; the reply
    names the target. `requested_only` marks a version the caller reads only through an
    open publication request, which a review kind lists. `scope` bounds both reads of
    `loom.memory`: the waiting rows and the copies whose served reads are summed.
    `evidence_rows` are the rows of the changed-evidence kind, each as (the name it is
    stored under, its id), or ('', its id) for every stored row of the id; with none, the
    kind has no row. They are bound in lists that each fit one form field. `visible_to` is
    `capture_review.visible_to`: None counts every proposal, else the proposals another
    actor captured are left out and the captures of `visible_to` kept."""
    params: dict[str, Any] = {"org": org, "since": since, "lim": int(limit)}
    label = await label_scope.scope(org, [namespace])
    if visible_to is not None:
        params["viewer"] = visible_to
    evidence = []
    # Each row once, in the order given.
    stored = list(dict.fromkeys((ns, mid) for ns, mid in evidence_rows or () if ns))
    for n, part in enumerate(chunks(stored)):
        evidence.append(f"evidence_rows_{n}")
        params[evidence[-1]] = part
    by_id = list(dict.fromkeys(mid for ns, mid in evidence_rows or () if not ns))
    for n, ids in enumerate(chunks(by_id)):
        evidence.append(f"evidence_ids_{n}")
        params[evidence[-1]] = ids
    rows = await (ch or _default_client()).query_all(
        _statement(
            label, params, scope_and(scope, params), evidence, own_captures=visible_to is not None
        ),
        params=params,
    )
    return [{**r, "org": org} for r in rows]
