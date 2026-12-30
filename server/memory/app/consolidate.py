"""memory.consolidate: merge a cluster of near-duplicate memories into one
canonical row through an LLM, and the run ledger consolidations.list reads. Its dry
run answers each cluster with a hash `memory.consolidate_apply` writes it by
(`server.memory.app.consolidate_apply`), which shares the write helpers here."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from fastapi import HTTPException

import server.memory.store as memory_repo
from server.core import governance_journal, label_scope, org_quota, pg
from server.core.ch import statement_timeout
from server.core.ch_params import fits
from server.core.datetimes import to_naive_utc_second
from server.core.error_summary import error_summary
from server.core.errors import (
    ChecksRequiredError,
    DerivationPendingError,
    LabelTooWideError,
    LLMDisabledError,
    ValidationError,
    stored_caller_text,
)
from server.core.hashing import hash_text, sha256_value, sha256_value_json
from server.core.naming import named
from server.core.per_item_scope import Rows
from server.embedding.documents import document_vector
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_admin import (
    ConsolidateMember,
    ConsolidationRunRow,
    ConsolidationsListInput,
    ConsolidationsListOutput,
    MemoryConsolidateInput,
    MemoryConsolidateOutput,
    MemoryConsolidateResult,
)
from server.memory.api.models_common import _Identity
from server.memory.app import blacklist_guard, identity, labels, suite_holds
from server.memory.app.drops import record_drop
from server.memory.app.for_file import value_text
from server.memory.app.provenance import writer_actor
from server.memory.app.review_routes import refuse_non_person
from server.memory.app.triple_projections import link_carried_facts
from server.memory.domain import fact_scope, prompt_fence, provenance
from server.memory.domain import labels as label_rules
from server.memory.domain.consolidate_hash import cluster_hash
from server.memory.domain.entity_sentinels import SENTINEL_ENTITIES
from server.memory.domain.labels import LabelSet
from server.memory.domain.lock import refuses_cross_key_retirement
from server.memory.domain.memory_types import JUDGED_ALONE_TYPES
from server.memory.domain.proposal_review import pending_review
from server.memory.domain.protection import MemoryProtectedError, protected_sql
from server.memory.domain.record_kinds import holds_reserved, reserved_sql
from server.memory.domain.sensitivity import (
    Sensitivity,
    inherited_sensitivity,
    sensitivity_tags,
    value_reads_high,
)
from server.memory.store import consolidation_runs, protection_gate
from server.memory.store import vector_index as memory_vector_index
from server.memory.store.pg_memory import AdmissionContendedError, MemoryErased
from server.memory.store.rows import next_version
from server.observability import degradations
from server.observability.genai import staged
from server.settings import settings
from server.settings.budgets import llm_max_tokens

log = logging.getLogger(__name__)

# The failure reasons a run records in Loom's own words: `consolidations.list` shows
# these whole, and any other reason as its error's kind.
_LOSSY_MERGE = "merge lost distinguishing values: "
_NO_JSON = "no JSON object in merge response"
_NOT_OBJECT = "merge response JSON is not an object"
_NO_CANONICAL = "merge response lacked canonical_key/value"
_FENCE_QUOTED = "merge response quotes a fence marker"
_LEFT_LIVE = "merged rows left live: "
# A cluster left alone, or a summary refused, because a required regression suite covers
# a key: an automatic writer does not revise such a key.
_CHECKS_REQUIRED = "checks_required: a required regression suite covers "
_OWN_REASONS = (
    _LOSSY_MERGE,
    _NO_JSON,
    _NOT_OBJECT,
    _NO_CANONICAL,
    _FENCE_QUOTED,
    _LEFT_LIVE,
    _CHECKS_REQUIRED,
)
# `error_summary`'s shape: a kind and a code, never a message.
_SUMMARY = re.compile(r"[A-Za-z_]\w*(?: (?:code|status|sqlstate) \w+)*")
_UNSHOWN_FAILURE = "the merge failed; the error is in the server log"

_SUPPRESSION_TAG = "polarity:negative"
# The session a canonical row is written in: a merge spans its writer's sessions.
_CANONICAL_SESSION = "-"
# Characters of a member's text a preview shows: what `memory.for_file` reads of a hit.
_MEMBER_VALUE_CHARS = 600


def _consolidation_compatible(row: Mapping[str, Any], seed: Mapping[str, Any]) -> bool:
    """Whether two candidate memories may be consolidated into one cluster.

    Guards applied before the cosine/entity-overlap test: same memory_type, and
    same polarity — a suppression/negative memory must never merge into a positive
    one on the same topic (cosine-near but opposite in meaning).
    """
    if row.get("memory_type") != seed.get("memory_type"):
        return False
    row_neg = _SUPPRESSION_TAG in (row.get("tags") or [])
    seed_neg = _SUPPRESSION_TAG in (seed.get("tags") or [])
    return row_neg == seed_neg


def _parse_merge_response(text: str) -> tuple[str, str]:
    """Pull (canonical_key, canonical_value) out of the merge LLM reply.

    Raises ValueError when the reply carries no JSON object or the object
    lacks either field — the caller records the cluster as failed instead
    of silently skipping it.
    """
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith(("json\n", "json ")):
            text = text[5:]
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError(_NO_JSON)
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise ValueError(_NOT_OBJECT)
    key = str(parsed.get("canonical_key", "")).strip()
    value = str(parsed.get("canonical_value", "")).strip()
    if not key or not value:
        raise ValueError(_NO_CANONICAL)
    return key, value


def _quotes_fence(nonce: str, *texts: str) -> bool:
    """Whether a merge reply quotes a marker of the fence its prompt wrapped each member
    in, which carries the prompt's `nonce`: a summary is stored as the model wrote it.
    Marker syntax under another nonce, which a member's own text may hold, is text."""
    mark = re.compile(rf"<</?memory (?:[^\n]* )?{re.escape(nonce)}>>")
    return any(mark.search(text) for text in texts)


def _cluster_cohesion(
    cluster: list[dict[str, Any]],
    cos: Any,
) -> float:
    """Mean pairwise cosine over the cluster's embeddings (0.0 for < 2)."""
    embs = [list(r["embedding"]) for r in cluster if r.get("embedding")]
    pairs = [(i, j) for i in range(len(embs)) for j in range(i + 1, len(embs))]
    if not pairs:
        return 0.0
    return float(sum(float(cos(embs[i], embs[j])) for i, j in pairs) / len(pairs))


def _union_preserving_order(cluster: list[dict[str, Any]], col: str) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for r in cluster:
        for v in r.get(col) or []:
            sv = str(v)
            if sv and sv not in seen:
                seen.add(sv)
                out.append(sv)
    return out


def _earliest(cluster: list[dict[str, Any]], col: str) -> datetime | None:
    vals: list[datetime] = [r[col] for r in cluster if isinstance(r.get(col), datetime)]
    return min(vals) if vals else None


def _confidence_of_earliest_anchor(cluster: list[dict[str, Any]]) -> float:
    """The grade that belongs to the anchor the canonical row keeps (the
    earliest one) — never a blend across rows about different dates."""
    dated = [r for r in cluster if isinstance(r.get("temporal_anchor"), datetime)]
    if not dated:
        return 0.0
    winner = min(dated, key=lambda r: r["temporal_anchor"])
    return float(winner.get("temporal_confidence") or 0.0)


def _summary_sensitivity(cluster: list[dict[str, Any]], canonical_value: str) -> Sensitivity:
    """The summary's label: never lower than its most sensitive source or its own text.
    The candidate query keeps 'high' rows out of a cluster, but a 'medium' row (an email,
    a phone number) is embedded and can enter one."""
    return inherited_sensitivity(
        (str(r.get("sensitivity") or "") for r in cluster), canonical_value
    )


def _consolidation_canonical_row(
    input: _Identity,
    cluster: list[dict[str, Any]],
    *,
    canonical_key: str,
    canonical_value: str,
    content_sha256: str,
    version: int,
    now: datetime,
    sensitivity: Sensitivity,
    label: LabelSet | None,
) -> dict[str, Any]:
    """The merged loom.memory row, carrying EVERY persisted column, labelled `sensitivity`
    (`_summary_sensitivity`) with its `sensitivity:<level>` tag beside the sources' tags.
    `label` is the union of the merged rows' labels (`_merged_label`), whose columns the
    row carries, in the target's derived shadow when it names a namespace.

    Facets are the UNION of the sources (tags/entities/files/concepts) and
    the validity anchors the EARLIEST (valid_at/temporal_anchor) — the
    merged fact is true from when its oldest constituent was. Every column must be set: when
    canonical_key is one of the merged keys, FINAL would zero an omitted column on that key.
    When canonical_key IS one of the merged keys the row is a new version of that
    member: its memory_id and created_at are carried forward; otherwise a fresh id.
    """
    from server.memory.store import MEMORY_PERSISTED_COLS

    stored_in = input.namespace if label is None else labels.store_namespace(input.namespace, label)
    same_key = _canonical_member(cluster, canonical_key, stored_in)
    tags = _union_preserving_order(cluster, "tags")
    memory_id = (
        str(same_key["memory_id"])
        if same_key is not None and same_key.get("memory_id")
        else str(uuid.uuid4())
    )
    created_at = (
        same_key["created_at"]
        if same_key is not None and same_key.get("created_at") is not None
        else now
    )
    row: dict[str, Any] = {
        "org": input.org,
        "namespace": stored_in,
        "agent": input.agent,
        "user_id": input.user_id,
        "session_id": _CANONICAL_SESSION,
        "memory_key": canonical_key,
        "memory_type": cluster[-1].get("memory_type", "semantic"),
        "value": canonical_value,
        "value_json": "{}",
        "confidence": 1.0,
        "source_trace": "memory.consolidate",
        "version": version,
        "tombstoned_at": None,
        "created_at": created_at,
        "expires_at": None,
        "capture_demote_days": None,
        # Pinned rows are excluded from the candidate query, so the merge
        # never swallows one; the canonical row starts unpinned.
        "pinned": 0,
        "pinned_by": "",
        "run_id": "-",
        "entities": _union_preserving_order(cluster, "entities"),
        "memory_id": memory_id,
        "redacted_at": None,
        "redaction_reason": "",
        "status": "active",
        "requires_review": int(any(pending_review(r) for r in cluster)),
        "conflict_with": [],
        "duplicate_of": "",
        "evidence_count": len(cluster),
        "recall_count": 0,
        "last_recalled_at": None,
        "cross_promoted_from_memory_id": None,
        "cross_promoted_from_namespace": "",
        "tags": [*tags, *sensitivity_tags(sensitivity, tags)],
        "superseded_by": "",
        "rejection_reason": "",
        "temporal_anchor": _earliest(cluster, "temporal_anchor"),
        "temporal_confidence": _confidence_of_earliest_anchor(cluster),
        "updated_at": now,
        "valid_at": _earliest(cluster, "valid_at"),
        "valid_to": None,
        # record-axis retirement stamp: a fresh canonical row is live
        "invalid_at": None,
        "char_limit": None,
        "reinforcement_count": 1,
        "last_reinforced_at": now,
        "mentioned_at": None,
        "source_resource_id": "",
        "content_sha256": content_sha256,
        "files": _union_preserving_order(cluster, "files"),
        "concepts": _union_preserving_order(cluster, "concepts"),
        # A merged row is new content nobody has attested to; the sources'
        # attestations (if any) were bound to their own hashes and do not
        # carry over. Verification starts again at `none`.
        "verified_by": "",
        "verified_at": None,
        "verified_sha256": "",
        "verified_via": "",
        "confirmed_at": None,
        # A consolidated row is synthesised from several sources: its grounding
        # is not any one fact's grade, so it starts ungraded.
        "grounding": "",
        "evidence": "",
        "sensitivity": sensitivity,
        # A consolidated row is derived from its merged sources; the writer is
        # whoever ran the consolidation (or the worker).
        "actor": writer_actor(fallback="process:consolidation"),
        # Copied when a merged row was, so a read fences the summary as it did its members.
        "source_class": cluster_class(cluster) or "derived",
        # How each source's writer knew its text says nothing of the merged text: no class.
        "evidence_class": "",
        # A canonical row is new: it starts unlocked (locked sources never
        # enter a cluster — the candidate query excludes them).
        "lock_mode": "",
        "lock_reason": "",
        "lock_until": None,
        "locked_by": "",
        "locked_at": None,
        # Expiry post-action: a merged row takes the default.
        "on_expire": "",
        "expire_reason": "",
        # A merged row is derived content: no integration captured it, and no
        # idempotency key wrote it.
        "capture_origin": "",
        "capture_sha256": "",
        "client_op_id": "",
        # The union of the merged rows' labels, which a summary of them keeps.
        **(label_scope.head_defaults() if label is None else labels.label_columns(label)),
    }
    missing = [c for c in MEMORY_PERSISTED_COLS if c not in row]
    if missing:  # pragma: no cover — schema drift guard
        raise RuntimeError(f"consolidation canonical row missing columns {missing}")
    return row


async def _record_consolidation_run(
    ch: Any,
    input: _Identity,
    *,
    merged_keys: list[str],
    cluster_size: int,
    cluster_cohesion: float,
    output_memory_key: str,
    memory_type: str,
    llm: Any,
    llm_result: Any,
    duration_ms: int,
    status: str,
    failure_reason: str,
    source_memory_ids: list[str],
    output_memory_id: str | None,
    ran_at: datetime,
) -> None:
    """One loom.consolidation_runs row per cluster examined (written OR
    failed). Fail-open (the consolidation itself already happened) but
    never silent: a swallowed insert error here would make failed clusters disappear.

    `source_memory_ids` are the rows the run tombstoned, `output_memory_id` the summary it
    wrote (None when it wrote none) and `ran_at` the time on those tombstones, stored to
    the second as they hold it: `id_liveness.live_or_merged` follows a tombstoned id to
    its summary through the row that names the id at the tombstone's second."""
    try:
        await ch.insert(
            "loom.consolidation_runs",
            [
                {
                    "org": input.org,
                    "namespace": input.namespace,
                    "agent": input.agent,
                    "user_id": input.user_id,
                    "source_memory_ids": list(source_memory_ids),
                    "source_memory_keys": list(merged_keys),
                    "cluster_size": int(cluster_size),
                    "cluster_cohesion": float(cluster_cohesion),
                    "output_memory_id": output_memory_id,
                    "output_memory_key": output_memory_key,
                    "memory_type": memory_type,
                    "llm_provider": getattr(llm, "provider", ""),
                    "llm_model": getattr(llm, "model", ""),
                    "tokens_in": int(getattr(llm_result, "tokens_in", 0) or 0),
                    "tokens_out": int(getattr(llm_result, "tokens_out", 0) or 0),
                    "duration_ms": int(duration_ms),
                    "status": status,
                    "failure_reason": failure_reason[:500],
                    "ran_at": to_naive_utc_second(ran_at),
                }
            ],
            settings={"async_insert": 1, "wait_for_async_insert": 0},
        )
    except Exception as e:  # noqa: BLE001 — the run ledger is best-effort
        log.warning(
            "memory.consolidate: consolidation_runs insert failed for %s/%s "
            "(status=%s, keys=%s): %s",
            input.org,
            input.namespace,
            status,
            merged_keys,
            error_summary(e),
        )


# The rows a merge may take, those the memory protection keeps from the caller included.
_CONSOLIDATION_ROWS_SQL = (
    """
FROM loom.memory AS m FINAL
INNER JOIN loom.memory_embeddings AS e FINAL
        ON m.org = e.org AND m.namespace = e.namespace
        AND m.agent = e.agent AND m.user_id = e.user_id
        AND m.session_id = e.session_id
        AND m.memory_key = e.memory_key
WHERE m.org = {org:String}
  AND /*label:m*/
  AND m.agent = {agent:String}
  AND m.user_id = {uid:String}
  AND m.tombstoned_at IS NULL
  AND m.redacted_at IS NULL
  -- Exclude conflicted rows until their conflict is resolved so automatic
  -- consolidation never clears an open conflict or leaves peer pointers dangling.
  AND m.status IN ('active', 'duplicate')
  AND m.requires_review = 0
  AND m.created_at <= {age_cutoff:DateTime}
  -- an apply reads its cluster's members only; a preview names none and reads them all
  AND (empty({ids:Array(UUID)}) OR m.memory_id IN {ids:Array(UUID)})
  -- the members' keys too: `memory_key` is in both sort keys, `memory_id` in neither
  AND (empty({keys:Array(String)}) OR m.memory_key IN {keys:Array(String)})
  AND (empty({keys:Array(String)}) OR e.memory_key IN {keys:Array(String)})
  -- Pinned and locked rows stay out of a cluster; one pinned or locked
  -- since this read is left by `_held_since`.
  AND m.pinned = 0
  AND (m.lock_mode = '' OR (m.lock_until IS NOT NULL AND m.lock_until <= now()))
  -- So does an external row, attested or not: its summary would be an external row nobody
  -- attested, which memory.ask holds out of its pool.
  AND m.source_class != 'external'
  -- a row judged alone (a definition, requirement, hypothesis or experiment) under
  -- another key is another row, never a revision to merge
  AND m.memory_type NOT IN {unmerged:Array(String)}
  -- nor is a row with a reserved tag (kind status, set-aside, people, the team of a
  -- private note, or the mark of the automatic clean-up) or a decision with an active
  -- record: a merge would carry its tags to the summary and leave its record and edges on a
  -- deleted row. A captured decision without either is a fact like any other.
  AND NOT """
    + reserved_sql("m")
    + """
  AND NOT (m.memory_type = 'decision' AND m.memory_key IN (
      SELECT memory_key FROM loom.memory_records FINAL
      WHERE org = {org:String} AND /*key*/ AND schema_name = 'decision'
        AND (empty({keys:Array(String)}) OR memory_key IN {keys:Array(String)})
        AND status = 'active' AND tombstoned_at IS NULL))
  -- a live vector only: a retired copy or a high write's fence is not a candidate
  AND e.tombstoned_at IS NULL
  AND e.embedding_dim > 0
  -- the served model's vectors only: one row per memory, comparable cosines
  AND e.embedding_model = {model:String}
  AND length(e.embedding) > 0
  AND m.sensitivity != 'high'
  -- a session, branch or person row is never merged: the summary is written at session '-'
  AND NOT """
    + fact_scope.scoped_sql("m.")
)


_CONSOLIDATION_CANDIDATES_SQL = (
    """
SELECT
    toString(m.memory_id) AS memory_id,
    m.org,
    m.namespace,
    m.agent,
    m.user_id,
    m.session_id,
    m.version,
    m.redacted_at,
    m.status,
    m.requires_review,
    m.memory_key,
    m.memory_type,
    m.value,
    m.content_sha256,
    m.source_class,
    m.created_at,
    m.tags,
    m.files,
    m.concepts,
    m.valid_at,
    m.temporal_anchor,
    m.temporal_confidence,
    m.sensitivity,
    m.input_namespaces,
    m.reach_removed,
    e.embedding,
    -- Aliased: `loom.memory` has an `entities` column too, so ClickHouse names the
    -- unaliased item `e.entities`, which no reader of these rows takes. The entity
    -- extractor's marks are no entity: two marked rows share none, and a summary that
    -- carried a mark would never be read by the extractor.
    arrayFilter(x -> NOT has({sent:Array(String)}, x), e.entities) AS entities
"""
    + _CONSOLIDATION_ROWS_SQL
    + """
  -- nor is a memory only a person may change merged away (`guarded`: the namespace's rule
  -- judges this call)
  AND ({guarded:UInt8} = 0 OR NOT """
    + protected_sql("m.")
    + """)
ORDER BY m.created_at DESC
LIMIT {limit:UInt32}
"""
)

# How many the last condition leaves out, where the rule judges the call.
_CONSOLIDATION_PROTECTED_SQL = (
    "SELECT count() AS n" + _CONSOLIDATION_ROWS_SQL + "  AND " + protected_sql("m.")
)
# The longest a merge waits for that count, which it only reports.
# not a setting: the count reads no text and no vector, a fraction of the candidate read
_COUNT_SECONDS = 2.0


async def candidates(
    ch: Any,
    identity: _Identity,
    *,
    age_cutoff: datetime,
    limit: int,
    model: str,
    ids: Sequence[str] = (),
    keys: Sequence[str] = (),
) -> tuple[list[dict[str, Any]], int]:
    """The identity's rows a merge may take, newest first, at most `limit`: all of them,
    or those of `ids`, read by `keys`, the keys those ids are stored under. Beside them,
    how many more it leaves because only a person may change them (`_left_out`).
    `age_cutoff` is naive UTC. A preview serves the members' text and a merge writes it into
    its summary, so only the rows the request's label scope admits are read, and no row
    whose label carries items, nor counted as left: a summary's label does not carry them,
    so their text would reach readers an item's list refuses. The active records that keep
    a decision out of a merge are read by the namespace's names, every one of them."""
    asked_keys = sorted(set(keys))
    params: dict[str, Any] = {
        "org": identity.org,
        "agent": identity.agent,
        "uid": identity.user_id,
        "age_cutoff": age_cutoff,
        "ids": list(ids),
        # The keys only narrow the read; `ids` selects the rows. Past one form field,
        # read by id.
        "keys": asked_keys if fits(asked_keys) else [],
        "limit": int(limit),
        "model": model,
        "unmerged": sorted(JUDGED_ALONE_TYPES),
        "sent": sorted(SENTINEL_ENTITIES),
        "guarded": int(bool(await protection_gate.of(identity.org, identity.namespace, ch=ch))),
    }
    label = await label_scope.scope(identity.org, [identity.namespace])
    sql = label_scope.fill(_CONSOLIDATION_CANDIDATES_SQL, label, params, per_item=Rows.NONE)
    rows = await ch.query_all(sql, params=params)
    left = 0
    if params["guarded"]:
        protected = label_scope.fill(
            _CONSOLIDATION_PROTECTED_SQL, label, params, per_item=Rows.NONE
        )
        left = await _left_out(ch, protected, params)
    # A row whose value reads as high, whatever its label (unset after copy_to or an import,
    # or `low` from its writer), never goes into the merge prompt, which is sent to the LLM.
    rows = [r for r in rows if not value_reads_high(r.get("value"))]
    # Under Postgres, only the rows the authority still serves: a delete, a rewrite or a
    # redaction ClickHouse has not published is never merged back in.
    served: list[dict[str, Any]] = await memory_repo.served_rows(rows)
    return served, left


async def _left_out(ch: Any, sql: str, params: dict[str, Any]) -> int:
    """How many rows the candidate read left for the memory protection; 0, which the
    answer's `degraded` names, when they could not be counted."""
    try:
        with statement_timeout(_COUNT_SECONDS):
            left = int((await ch.query_one(sql, params=params))["n"])
    except Exception as e:  # noqa: BLE001 — the merge needs the rows, not their count
        log.warning("memory.consolidate: protected rows not counted: %s", error_summary(e))
        degradations.partial("memory.consolidate", "protected_uncounted", e)
        return 0
    protection_gate.count_skipped("delete", left)
    return left


def _hash_key() -> bytes:
    """The key of a cluster's hash, derived from the root secret: a deployment whose
    secret is rotated verifies no earlier preview."""
    return hashlib.sha256(b"loom.consolidate-cluster:" + str(settings.jwt_secret).encode()).digest()


def cluster_class(cluster: Sequence[Mapping[str, Any]]) -> str:
    """The class a merge of `cluster` is served and stored under: the copied class of the
    strictest of its rows (`provenance.copied_of`), '' when every one was written in Loom."""
    return provenance.copied_of(*(str(r.get("source_class") or "") for r in cluster))


def _previewed(
    input: _Identity, cluster: list[dict[str, Any]], canonical_key: str, canonical_value: str
) -> MemoryConsolidateResult:
    """A dry run's answer for `cluster` (oldest first): the merge, the members it was
    built from and the hash that binds the two for `memory.consolidate_apply`."""
    texts = [value_text(r) for r in cluster]  # the stored JSON decoded, as a hit's is
    members = [
        ConsolidateMember(
            memory_key=str(r["memory_key"]),
            memory_id=str(r["memory_id"]),
            content_sha256=hash_text(r.get("content_sha256")),
            value=text[:_MEMBER_VALUE_CHARS],
            value_truncated=len(text) > _MEMBER_VALUE_CHARS,
            source_class=cluster_class([r]),
        )
        for r, text in zip(cluster, texts, strict=True)
    ]
    return MemoryConsolidateResult(
        canonical_key=canonical_key,
        canonical_value=canonical_value,
        source_class=cluster_class(cluster),
        merged_keys=[m.memory_key for m in members],
        cluster_size=len(cluster),
        cluster_hash=cluster_hash(
            _hash_key(),
            org=input.org,
            namespace=input.namespace,
            agent=input.agent,
            user_id=input.user_id,
            members=[(m.memory_id, m.memory_key, m.content_sha256) for m in members],
            canonical_key=canonical_key,
            canonical_value=canonical_value,
        ),
        members=members,
    )


def _cos(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def _entities_of(row: Mapping[str, Any], names: identity.EntityIdentity | None) -> set[str]:
    """The entities a row names, each as its cluster's display name and hidden ones left
    out, so two rows naming one entity under two names share it; as written without
    `names`."""
    written = row.get("entities") or []
    if names is None:
        return set(written)
    return {names.display(n) for n in written if not names.hidden(n)}


def _cluster_rows(
    rows: list[dict[str, Any]],
    threshold: float,
    names: identity.EntityIdentity | None = None,
) -> list[list[dict[str, Any]]]:
    """Greedy single-link agglomeration: each row joins the first cluster whose
    seed it's close to, else starts a new singleton. Entity overlap is read through
    the namespace's identity `names`."""
    clusters: list[list[dict[str, Any]]] = []
    for row in rows:
        row_entities = _entities_of(row, names)
        merged_into = False
        for cluster in clusters:
            seed = cluster[0]
            if not _consolidation_compatible(row, seed):
                continue
            seed_entities = _entities_of(seed, names)
            # Require entity overlap OR very-high similarity, so memories that
            # merely share vocabulary don't merge.
            sim = _cos(list(row["embedding"]), list(seed["embedding"]))
            if sim >= threshold and (
                (row_entities & seed_entities) or sim >= max(threshold + 0.05, 0.92)
            ):
                cluster.append(row)
                merged_into = True
                break
        if not merged_into:
            clusters.append([row])
    return clusters


_MERGE_SYSTEM = (
    "You merge several memories about the same subject into ONE "
    "canonical memory. The merged memory must:\n"
    "1. Be a single complete short sentence (under 200 chars).\n"
    "2. Preserve every unique fact across the input memories.\n"
    "3. Later entries update earlier ones, never the reverse: when "
    "two entries contradict, the LATER one (higher index) wins.\n"
    "3b. When entries are related but NOT contradictory, keep both "
    "facts; do not treat 'more detail' as a contradiction.\n"
    "4. Use the user's most specific vocabulary (names, "
    "numbers, dates verbatim).\n\n"
    "Return strict JSON: "
    '{"canonical_key":"<short_snake_case>",'
    ' "canonical_value":"<sentence>"}'
)


async def _ask_merge(llm: Any, cluster: list[dict[str, Any]]) -> tuple[Any, str, str, str, str]:
    """The LLM's merge of one cluster, checked by the merge guard: (llm_result,
    canonical_key, canonical_value, failure_reason, refused_lossy). The key and
    value are '' when the merge failed or was refused."""
    # Each value fenced, as `memory.ask` fences every memory: a copied one's text is data.
    nonce = prompt_fence.new_nonce()
    cluster_text = "\n".join(
        f"  [{i}] key={r['memory_key']!r}, value:\n"
        + prompt_fence.fence(str(r["memory_key"]), str(r["value"]), nonce)
        for i, r in enumerate(cluster)
    )
    user = f"Memories to merge:\n{cluster_text}\n\nMerged memory JSON:"
    llm_result = None
    canonical_key = canonical_value = ""
    failure_reason = ""
    try:
        llm_result = await llm.complete(
            system=f"{_MERGE_SYSTEM}\n\n{prompt_fence.FENCE_NOTE}",
            user=user,
            max_tokens=llm_max_tokens("consolidate_merge"),
        )
    except Exception as e:  # noqa: BLE001 — recorded, never silent
        failure_reason = error_summary(e)  # a provider's error may quote the prompt
    else:
        try:
            canonical_key, canonical_value = _parse_merge_response(llm_result.text)
            if _quotes_fence(nonce, canonical_key, canonical_value):
                canonical_key = canonical_value = ""
                raise ValueError(_FENCE_QUOTED)
        except ValueError as e:  # our own message, or json's, which quotes nothing
            failure_reason = f"{type(e).__name__}: {e}"
        except Exception as e:  # noqa: BLE001 — recorded, never silent
            failure_reason = error_summary(e)
    # A merge that drops a date, quantity, identifier or name one source carried, or
    # holds fewer of a negation than one (every negation word counts as one "not", a form
    # of stop or quit as that word), cannot answer every question the sources answered. Descriptive
    # similarity chose the cluster; this is the decision-side check before the sources
    # are lost.
    refused_lossy = ""
    if canonical_key and canonical_value:
        from server.memory.domain.merge_guard import merge_preserves

        verdict = merge_preserves([str(r.get("value") or "") for r in cluster], canonical_value)
        if not verdict.ok:
            refused_lossy = verdict.counts()
            failure_reason = f"{_LOSSY_MERGE}{refused_lossy}"[:500]
            canonical_key = canonical_value = ""
    return llm_result, canonical_key, canonical_value, failure_reason, refused_lossy


class _Unmerged(Exception):
    """A cluster left unmerged, nothing written: its drop reason and its run's."""

    drop = ""
    reason = ""


class _Blacklisted(_Unmerged):
    """The generated summary matches the target namespace's refusal policy."""

    drop, reason = "blacklisted", "the summary matches a blacklist pattern"


class _Forgotten(_Unmerged):
    """The summary repeats a value a forget or an erasure refused, such as a merged row's
    value when a memory.delete removed that row after the read."""

    drop, reason = "forgotten", "the summary repeats a forgotten value"


class _HeldSince(_Unmerged):
    """A row the merge reads or writes over is not its to take: a merged row changed,
    pinned, verified where only people change protected memories, locked, redacted, deleted
    or erased since the read."""

    drop, reason = "held_since_read", "a merged row changed since the read"


class _KeyTaken(_Unmerged):
    """No key was free for the summary: each holds a row the merge never read, another
    cluster of the pass took it, or (for a 'high' summary) a merged row sits there."""

    drop, reason = "key_taken", "no key was free for the summary"


class _ChecksRequired(_Unmerged):
    """The commit refused the summary: the model named a key a required regression suite
    covers, and the suite holds no passing results for the summary's text."""

    drop, reason = "checks_required", f"{_CHECKS_REQUIRED}the summary's key"


class _VectorOwed(Exception):
    """A committed summary's vector failed: under Postgres the delivery worker writes it.
    Raised out of `then`, not logged there, so the commit leaves it owed."""


class _EmbedFailed(_Unmerged):
    """The summary's text could not be embedded."""

    drop, reason = "embed_failed", "the summary could not be embedded"


class _LabelPending(_Unmerged):
    """The label state a summary of labelled rows is stored with could not be written
    (`labels.record_write`)."""

    drop, reason = "label_pending", "the summary's label could not be stored"


class _LabelTooWide(_Unmerged):
    """The union of the merged rows' labels holds more namespaces than any of them and
    than `write_label_max_namespaces`, which a write's label is refused past."""

    drop, reason = "label_too_wide", "the summary's label names too many namespaces"


def _canonical_member(
    cluster: list[dict[str, Any]], canonical_key: str, namespace: str
) -> dict[str, Any] | None:
    """The merged row the canonical row writes over: the one at its identity key under
    `namespace`, the name the summary is stored under."""
    return next(
        (
            r
            for r in cluster
            if r["memory_key"] == canonical_key
            and r.get("session_id") == _CANONICAL_SESSION
            and r["namespace"] == namespace
        ),
        None,
    )


async def _summary_namespace(input: _Identity, label: LabelSet | None) -> str:
    """The name a summary of `label` (`_merged_label`) is stored under: the target's
    derived shadow when the label names a namespace. The label's set and removal entries
    are stored first (`labels.record_write`); `_LabelPending` when they cannot be."""
    if label is None:
        return input.namespace
    actor = writer_actor(fallback="process:consolidation") or ""
    try:
        await labels.record_write(input.org, input.namespace, label, actor=actor)
    except DerivationPendingError as e:  # the cluster alone fails; the next pass merges it
        raise _LabelPending() from e
    return labels.store_namespace(input.namespace, label)


def _merged_label(cluster: list[dict[str, Any]]) -> LabelSet | None:
    """The label of a summary of `cluster`: every entry and removal a merged row carries
    (`labels.stored_label`); None when no merged row names or drops a namespace.
    `_LabelTooWide` when it widens past the write limit (`labels.held_to_width`)."""
    members = [label_rules.row_label(r) for r in cluster]
    label = label_rules.stored_label(label_rules.joined(*members), None)
    if label is None:
        return None
    try:
        return labels.held_to_width(label, *members)
    except LabelTooWideError as e:  # the cluster alone fails
        raise _LabelTooWide() from e


def _held_since(row: memory_repo.MemoryRow, read_sha: str) -> bool:
    """Whether `row`, a head the merge read as holding `read_sha`, holds other text now,
    is redacted (a redaction keeps the hash), is pinned or locked against a merge, or is
    judged alone, scoped or holds a reserved tag now (a type-only or tags-only rewrite
    keeps the hash too)."""
    return (
        hash_text(row.content_sha256) != read_sha
        or row.status == "conflicted"
        or row.redacted_at is not None
        or bool(row.pinned)
        or refuses_cross_key_retirement(row)
        or fact_scope.is_scoped(row.tags)
        or holds_reserved(row.tags or ())
    )


def _cluster_key(canonical_key: str, cluster: list[dict[str, Any]]) -> str:
    """The model's key made the cluster's own, for when the model's key is taken."""
    rows = ",".join(sorted(str(r["memory_id"]) for r in cluster))
    return f"{canonical_key}-{sha256_value(rows)[:8]}"


async def _summary_target(
    input: _Identity,
    cluster: list[dict[str, Any]],
    canonical_key: str,
    claimed: set[str],
    *,
    high: bool,
    namespace: str,
) -> tuple[str, memory_repo.MemoryRow | None]:
    """The key the summary is written at, and the head under `namespace`, the name the
    summary is stored under (`_summary_namespace`), that it is written over, a deleted one
    included: the model's key, or the cluster's own (`_cluster_key`) when another cluster
    of the pass claimed it or it holds a live row the merge never read under the target or
    its derived shadow, so the key keeps one current version. The key is read under both
    names as memory.set reads it (`live_heads_of_key`), whatever the request's label
    scope admits: a row the caller cannot read is a row the merge never read too. A merged
    row at the key under `namespace` must still be as the merge read it (`_held_since`);
    one under the other name is retired with the merge. A `high` summary never takes a
    merged row's key: that row's vectors are retired with it rather than left for a fence
    to hide."""
    identity = memory_repo.Identity(
        org=input.org,
        namespace=namespace,
        agent=input.agent,
        user_id=input.user_id,
        session_id=_CANONICAL_SESSION,
    )
    merged = {(str(r["memory_id"]), r["namespace"]) for r in cluster}
    for key in (canonical_key, _cluster_key(canonical_key, cluster)):
        over = _canonical_member(cluster, key, namespace)
        if key in claimed or (high and over is not None):
            continue
        claimed.add(key)  # before the read: the pass's clusters run concurrently
        heads = await memory_repo.live_heads_of_key(
            identity,
            key,
            scope=WHOLE_NAMESPACE,
            strong=True,
            include_tombstoned=True,  # a deleted head is written over, above it
        )
        head = next((h for h in heads if h.namespace == namespace), None)
        if over is not None and (
            head is None
            or head.tombstoned_at is not None
            or str(head.memory_id) != str(over["memory_id"])
            or _held_since(head, hash_text(over.get("content_sha256")))
        ):
            raise _HeldSince(key)
        if any(
            h.tombstoned_at is None and (str(h.memory_id), h.namespace) not in merged for h in heads
        ):
            claimed.discard(key)  # another cluster may own the row there
            continue
        return key, head
    raise _KeyTaken(canonical_key)


async def _summary_policy(input: _Identity, canonical_value: str) -> dict[tuple[str, str], int]:
    """The policy generations the summary's blacklist check read
    (`blacklist_guard.enforce_rows`); `_Blacklisted` when a pattern refuses it."""
    try:
        return await blacklist_guard.enforce_rows(
            [{"org": input.org, "namespace": input.namespace, "value": canonical_value}]
        )
    except HTTPException as error:
        if (
            error.status_code != 422
            or not isinstance(error.detail, dict)
            or error.detail.get("code") != "BLACKLISTED"
        ):
            raise
        raise _Blacklisted() from error


async def _write_canonical(
    ch: Any,
    input: _Identity,
    embedder: Any,
    cluster: list[dict[str, Any]],
    *,
    canonical_key: str,
    canonical_value: str,
    now_naive: datetime,
    claimed: set[str],
) -> dict[str, Any]:
    """The summary, its derived_from lineage and its vector, written over the head of the
    key `_summary_target` picks; the vector under the commit's lease. A text that cannot be
    embedded raises `_EmbedFailed`, a label wider than the write limit `_LabelTooWide`,
    and a label whose state cannot be stored `_LabelPending`, before any key is claimed or
    anything written. A merged row at the key changed since the read raises `_HeldSince`;
    under Postgres, a merged row deleted, rewritten, redacted or erased before the commit
    raises it too. A summary that repeats a value a forget or an erasure refused raises
    `_Forgotten`, though an erased merged row at the summary's key still raises
    `_HeldSince`."""
    policy = await _summary_policy(input, canonical_value)
    sensitivity = _summary_sensitivity(cluster, canonical_value)
    high = sensitivity == "high"
    try:  # before any key is claimed or read
        embedding = (
            None if high else await document_vector(embedder, canonical_value, path="memory")
        )
    except Exception as e:  # re-raised: the cluster is recorded as failed
        log.warning("consolidate: the summary's embed failed: %s", error_summary(e))
        raise _EmbedFailed() from e
    label = _merged_label(cluster)
    canonical_key, head = await _summary_target(
        input,
        cluster,
        canonical_key,
        claimed,
        high=high,
        namespace=await _summary_namespace(input, label),
    )
    version = next_version() if head is None else memory_repo.version_over(head)
    canonical_row = _consolidation_canonical_row(
        input,
        cluster,
        canonical_key=canonical_key,
        canonical_value=canonical_value,
        content_sha256=sha256_value(canonical_value),
        version=version,
        now=now_naive,
        sensitivity=sensitivity,
        label=label,
    )

    from server.memory.app.high_fence import fence_committed, fenced_once_committed

    # A high summary gets no vector: its key is fenced instead, and a failed fence recorded
    # on either authority, since the key holds no merged row (`_summary_target`).
    fence = [(memory_repo.identity_key(canonical_row), version)] if high else []

    async def _vector() -> None:
        if embedding is None:
            return
        row = _canonical_embedding_row(input, embedder, canonical_row, embedding)
        try:
            # The vector copy first, as every insert into loom.memory_embeddings sends it.
            targets = await memory_vector_index.read_targets([row])
            await memory_vector_index.write_index_rows([row], targets, ch=ch)
            await ch.insert(
                "loom.memory_embeddings",
                [row],
                settings={"async_insert": 0, "wait_for_async_insert": 1},
            )
        except Exception as e:  # the row is in: raised on ClickHouse, owed under Postgres
            if not pg.enabled():
                raise
            raise _VectorOwed(error_summary(e)) from e

    async def _landed() -> None:
        if fence and not pg.enabled():  # under Postgres `fenced_once_committed` fences it
            await fence_committed(fence, op="consolidate.merge", ch=ch)
        await _link_lineage(ch, input, cluster, canonical_row)

    try:
        async with fenced_once_committed(lambda: fence, op="consolidate.merge", ch=ch) as answer:
            await memory_repo.insert_versions_over_heads(
                [canonical_row],
                [head],
                ch=ch,
                then=_vector,
                landed=_landed,
                documented=[embedding is not None],
                sources=[(str(r["memory_id"]), int(r["version"])) for r in cluster],
                live_sources=True,  # a merged row deleted or rewritten since refuses it too
                policy=policy,
                on_commit=answer.mark_committed,
            )
    except (AdmissionContendedError, MemoryErased, MemoryProtectedError) as e:
        raise _HeldSince(canonical_key) from e
    except ChecksRequiredError as e:
        raise _ChecksRequired(canonical_key) from e
    except ValidationError as e:
        if e.extra.get("reason") != "forgotten":
            raise
        raise _Forgotten() from e
    except _VectorOwed as owed:  # the delivery worker builds it
        log.warning("consolidate: the summary's vector is left owed: %s", owed)
    if _canonical_member(cluster, canonical_key, canonical_row["namespace"]) is not None:
        await _link_carried(ch, input, str(canonical_row["memory_id"]))
    return canonical_row


async def _link_lineage(
    ch: Any,
    input: _Identity,
    cluster: list[dict[str, Any]],
    canonical_row: dict[str, Any],
) -> None:
    """One belief-source link per merged row, so memory.provenance and erasure walk from
    the summary down."""
    from server.memory.app.evidence import link_belief_sources

    memory_id = str(canonical_row["memory_id"])
    try:
        await link_belief_sources(
            org=input.org,
            namespace=input.namespace,
            memory_links=[(canonical_row["memory_key"], memory_id)],
            evidence_ids=[str(r["memory_id"]) for r in cluster if str(r["memory_id"]) != memory_id],
            support_type="derived_from",
            ch=ch,
        )
    except Exception as e:  # noqa: BLE001 — lineage is additive
        log.warning("consolidate: derived_from links failed (non-fatal): %s", error_summary(e))


async def _link_carried(ch: Any, input: _Identity, memory_id: str) -> None:
    """The summary took a merged row's key, so that row holds a new value: the facts it
    carries from the value it replaced are linked to the summary's. Fail-open: without
    the link the row still holds them by the link at the replaced value."""
    try:
        await link_carried_facts(input, [memory_id], ch=ch)
    except Exception as e:  # noqa: BLE001 — a projection; the summary stands
        log.warning("consolidate: carried facts not linked: %s", error_summary(e))


def _canonical_embedding_row(
    input: _Identity, embedder: Any, row: dict[str, Any], embedding: list[float]
) -> dict[str, Any]:
    return memory_repo.build_embedding_row(
        org=input.org,
        namespace=row["namespace"],
        agent=input.agent,
        user_id=input.user_id,
        session_id=_CANONICAL_SESSION,
        memory_key=row["memory_key"],
        memory_type=row["memory_type"],
        scope="private",
        content_excerpt=str(row["value"])[:256],
        # The class search and ask read off this row to fence the summary.
        source_class=row["source_class"],
        embedding_model=embedder.model_name,
        embedding_dim=embedder.dim,
        embedding=embedding,
        confidence=1.0,
        tombstoned_at=None,
        created_at=row["created_at"],
        version=int(row["version"]),
        tags=list(row["tags"]),
        entities=list(row["entities"]),
        temporal_anchor=row["temporal_anchor"],
        temporal_confidence=float(row.get("temporal_confidence") or 0.0),
        valid_at=row["valid_at"],
        files=list(row["files"]),
        concepts=list(row["concepts"]),
        **label_scope.carried(row, label_scope.DEPENDENT_COLUMNS),
    )


class _Retired(NamedTuple):
    """What `_retire_merged` did: the ids of the rows it tombstoned, and the keys of the
    merged rows it left live beside the summary (none when it retired every one)."""

    ids: list[str]
    left_live: list[str]


class _AllowlistCarry(NamedTuple):
    """One cluster's post-retirement allowlist carry-forward work."""

    sources: tuple[dict[str, Any], ...]
    kept: dict[str, Any] | None
    canonical_key: str
    canonical_sha256: str
    now_naive: datetime
    namespace: str


async def _retire_merged(
    ch: Any,
    input: _Identity,
    cluster: list[dict[str, Any]],
    *,
    canonical_key: str,
    canonical_sha256: str = "",
    now_naive: datetime,
    namespace: str,
    carry_allowlist: list[_AllowlistCarry] | None = None,
) -> _Retired:
    """Tombstone the merged-from rows (except the canonical itself) and answer the ids
    tombstoned, with the keys of those left live beside the summary: held since the
    read, or moving through every admission round under Postgres (which tombstones
    none of its name's rows). Each row is retired under the name it is stored under: a
    cluster holds the caller's readable derived shadow rows beside the namespace's own.
    `namespace`: the name the summary is stored under. The tombstone is a NEW RMT
    version, so it must mirror EVERY persisted column: an omitted column would be zeroed
    under FINAL (memory_id/tags/entities/created_at/pinned/content_sha256) and leave
    memory.restore nothing to restore."""
    from server.memory.app.set_chunks import tombstone_set_chunks_fail_open

    kept = _canonical_member(cluster, canonical_key, namespace)
    if kept is not None:
        # The summary wrote over it and has no verbatim chunks: the old value's go.
        await tombstone_set_chunks_fail_open(
            org=input.org,
            namespace=namespace,
            memory_key=canonical_key,
            user_id=input.user_id,
            ch=ch,
        )
    merged_rows = [r for r in cluster if r is not kept]
    by_name: dict[str, list[str]] = {}
    for r in merged_rows:
        # Each row is retired under the name it is stored under.
        by_name.setdefault(str(r["namespace"]), []).append(str(r["memory_id"]))

    # Each above the head it reads, as a delete's tombstone, and only while that head holds
    # the text the merge read, unpinned and unlocked: a value written, a pin or a lock since
    # is not the merge's to undo. Its vector retire carries the tombstone's version.
    merged = {str(r["memory_id"]): hash_text(r.get("content_sha256")) for r in cluster}

    versions: dict[str, int] = {}
    held_ids: set[str] = set()  # a row deleted since is not held: it is gone

    def _skip_held(row: memory_repo.MemoryRow) -> bool:
        if _held_since(row, merged[str(row.memory_id)]) or leaves(row):
            held_ids.add(str(row.memory_id))
            return True
        return False

    def _tombstone(existing: memory_repo.MemoryRow, _ts: datetime = now_naive) -> dict[str, Any]:
        versions[str(existing.memory_id)] = version = memory_repo.version_over(existing)
        return {"tombstoned_at": _ts, "expires_at": None, "version": version}

    contended: set[str] = set()
    for name, ids in sorted(by_name.items()):
        # Under Postgres one moved head refuses the batch: read again, it is skipped as
        # held. On ClickHouse only a row protected since refuses it.
        for _ in range(settings.pg_admission_rounds):
            leaves = await protection_gate.skipper(input.org, name, "delete", ch=ch)
            try:
                await memory_repo.write_versions_by_ids(
                    input.org,
                    ids,
                    _tombstone,
                    namespace=name,
                    ch=ch,
                    skip=_skip_held,
                    strong=True,
                )
                break
            except (AdmissionContendedError, MemoryErased, MemoryProtectedError) as e:
                for mid in ids:
                    versions.pop(mid, None)
                    held_ids.discard(mid)
                log.info("memory.consolidate: merged rows moved; read again: %s", error_summary(e))
        else:
            contended.update(ids)
    if contended:
        log.warning("memory.consolidate: merged rows kept changing; left live beside the summary")
        record_drop(
            input.org,
            input.namespace,
            "consolidate.merge",
            "retire_contended",
            item=",".join(
                str(r["memory_key"]) for r in merged_rows if str(r["memory_id"]) in contended
            ),
            n=len(contended),
        )
    held = [r for r in cluster if str(r["memory_id"]) in held_ids]
    if held:
        # held since the read (`_held_since`): not the merge's to retire
        record_drop(
            input.org,
            input.namespace,
            "consolidate.merge",
            "merged_row_left_live",
            item=",".join(str(r["memory_key"]) for r in held),
            n=len(held),
        )
    # Search reads loom.memory_embeddings, so the merged-from rows must be
    # tombstoned THERE too or they keep surfacing beside the canonical —
    # the duplicate the merge was meant to remove. Non-fatal per row: the
    # memory-table tombstone is durable, and a stray embedding is a
    # ranking nuisance, not data loss.
    for r in merged_rows:
        version = versions.get(str(r["memory_id"]))
        if version is None:
            continue
        try:
            await memory_repo.tombstone_embeddings_for_key(
                input.org,
                str(r["namespace"]),
                input.agent,
                input.user_id,
                str(r.get("session_id") or "-"),
                str(r["memory_key"]),
                ts=now_naive,
                version=version,
                ch=ch,
            )
        except Exception as e:  # noqa: BLE001 — the memory tombstone stands
            log.warning(
                "memory.consolidate: embeddings tombstone failed for %s: %s",
                r["memory_key"],
                error_summary(e),
            )
        # and its verbatim chunks, as memory.delete does: the chunk leg reads them with
        # no join back to loom.memory
        await tombstone_set_chunks_fail_open(
            org=input.org,
            namespace=str(r["namespace"]),
            memory_key=str(r["memory_key"]),
            user_id=input.user_id,
            ch=ch,
        )
    left = contended | held_ids
    retired_ids = set(versions)
    sources = [r for r in cluster if str(r["memory_id"]) in retired_ids]
    if kept is not None:
        sources.append(kept)
    if sources:
        entry = _AllowlistCarry(
            sources=tuple(sources),
            kept=kept,
            canonical_key=canonical_key,
            canonical_sha256=canonical_sha256,
            now_naive=now_naive,
            namespace=namespace,
        )
        if carry_allowlist is not None:
            carry_allowlist.append(entry)
        else:
            await _carry_forward_allowlist_batch(ch, input, [entry])
    return _Retired(
        list(versions), [str(r["memory_key"]) for r in merged_rows if str(r["memory_id"]) in left]
    )


def _conflict_value_sha256(row: Mapping[str, Any]) -> str:
    """Hash of `row`'s value in the form conflict allowlist checks compare
    (`conflicts.without_exempt` / `conflicts_ops._value_sha256`):
    `sha256_value_json` over the stored value text (never JSON-quoting plain
    strings as `sha256_value` / `serialize_value` does)."""
    raw = row.get("value_text")
    if raw is None or raw == "":
        raw = row.get("value")
    if raw is not None and raw != "":
        return sha256_value_json(raw if isinstance(raw, str) else json.dumps(raw))
    return hash_text(row.get("content_sha256"))


async def _carry_forward_allowlist(
    ch: Any,
    input: _Identity,
    cluster: list[dict[str, Any]],
    *,
    retired_ids: set[str],
    kept: dict[str, Any] | None = None,
    canonical_key: str,
    canonical_sha256: str,
    now_naive: datetime,
    namespace: str,
) -> None:
    """Carry forward live conflict-allowlist entries for a single retired cluster."""
    sources = [r for r in cluster if str(r["memory_id"]) in retired_ids]
    if kept is not None:
        sources.append(kept)
    if not sources:
        return
    await _carry_forward_allowlist_batch(
        ch,
        input,
        [
            _AllowlistCarry(
                sources=tuple(sources),
                kept=kept,
                canonical_key=canonical_key,
                canonical_sha256=canonical_sha256,
                now_naive=now_naive,
                namespace=namespace,
            )
        ],
    )


async def _carry_forward_allowlist_batch(
    ch: Any,
    input: _Identity,
    entries: list[_AllowlistCarry],
) -> None:
    """Carry forward live conflict-allowlist entries from retired cluster keys (and refresh
    hash-bound entries on an overwritten `kept` canonical key) onto each cluster's
    `canonical_key` so earlier human approvals survive consolidation.

    Reconciles both endpoints across all clusters retired in the same pass so concurrent
    merges of two exempted keys `(old, old2) -> (canon, canon2)` carry `(canon, canon2)`.
    Reads and writes conflict allowlist rows under each namespace's target name
    (`target_of(...)`), matching `update.py` for derived shadows. Reads destination
    exemptions on `canonical_key` even when `kept` is absent so standing key-level
    exemptions shared across the namespace are never narrowed by hash-bound rows.
    Fail-open: the canonical writes and retirements already stand."""
    if not entries:
        return
    from server.core.naming import target_of
    from server.memory.store import conflicts as conflicts_repo
    from server.memory.store.definition_exceptions import definition_exceptions

    # Map every key retired or overwritten in this pass (by target namespace) to its
    # destination summary so both endpoints of an exemption between two concurrently
    # retiring clusters reconcile to `(canon, canon2)`.
    retired_to_canon: dict[tuple[str, str], tuple[str, str, str]] = {}
    for entry in entries:
        target_ns = target_of(entry.namespace)
        for r in entry.sources:
            src_ns = target_of(str(r.get("namespace") or entry.namespace))
            old_key = str(r["memory_key"])
            member_sha = _conflict_value_sha256(r)
            retired_to_canon[(src_ns, old_key)] = (
                entry.canonical_key,
                entry.canonical_sha256,
                member_sha,
            )
            if src_ns != target_ns:
                retired_to_canon[(target_ns, old_key)] = (
                    entry.canonical_key,
                    entry.canonical_sha256,
                    member_sha,
                )

    peer_cache: dict[tuple[str, str], dict[str, tuple[str, str]]] = {}

    async def _peers(ns: str, key: str) -> dict[str, tuple[str, str]]:
        cache_key = (ns, key)
        if cache_key not in peer_cache:
            peer_cache[cache_key] = await conflicts_repo.allowlisted_peers(
                input.org, ns, key, ch=ch
            )
        return peer_cache[cache_key]

    existing_confirmed: set[tuple[str, tuple[str, str]]] = set()
    existing_key_level: set[tuple[str, tuple[str, str]]] = set()
    carried_key_level: set[tuple[str, tuple[str, str]]] = set()
    hash_bound: dict[tuple[str, tuple[str, str]], set[tuple[str, str]]] = {}
    timestamps: dict[str, datetime] = {}

    try:
        for entry in entries:
            target_ns = target_of(entry.namespace)
            timestamps.setdefault(target_ns, entry.now_naive)
            canonical_key = entry.canonical_key
            canonical_sha256 = entry.canonical_sha256
            for r in entry.sources:
                old_key = str(r["memory_key"])
                member_sha = _conflict_value_sha256(r)
                source_ns = target_of(str(r.get("namespace") or entry.namespace))
                peers = await _peers(source_ns, old_key)
                for peer_key, (old_sha, peer_sha) in peers.items():
                    mapped_peer = retired_to_canon.get((target_ns, peer_key))
                    if mapped_peer is not None:
                        dst_peer, peer_canon_sha, peer_member_sha = mapped_peer
                    else:
                        dst_peer, peer_canon_sha, peer_member_sha = peer_key, "", ""
                    if dst_peer == canonical_key:
                        continue
                    pair = (
                        (canonical_key, dst_peer)
                        if canonical_key < dst_peer
                        else (dst_peer, canonical_key)
                    )
                    if conflicts_repo.allowlist_unstorable(input.org, target_ns, *pair):
                        continue
                    ns_pair = (target_ns, pair)
                    if not old_sha and not peer_sha:
                        carried_key_level.add(ns_pair)
                    elif not old_sha or not peer_sha:
                        continue
                    elif old_sha != member_sha or not canonical_sha256:
                        continue
                    elif mapped_peer is not None:
                        if peer_sha != peer_member_sha or not peer_canon_sha:
                            continue
                        hashes = (
                            (canonical_sha256, peer_canon_sha)
                            if canonical_key < dst_peer
                            else (peer_canon_sha, canonical_sha256)
                        )
                        hash_bound.setdefault(ns_pair, set()).add(hashes)
                    else:
                        hashes = (
                            (canonical_sha256, peer_sha)
                            if canonical_key < dst_peer
                            else (peer_sha, canonical_sha256)
                        )
                        hash_bound.setdefault(ns_pair, set()).add(hashes)

        # Inspect destination decisions (including confirmed disagreements, which
        # `allowlisted_peers` filters out) so carrying another key's exemption never
        # replaces a confirmation or narrows a standing key-level exemption.
        keys_by_ns: dict[str, set[str]] = {}
        for target_ns, (a, b) in carried_key_level | set(hash_bound):
            keys_by_ns.setdefault(target_ns, set()).update((a, b))
        for target_ns, keys in keys_by_ns.items():
            dest_rows = await definition_exceptions(input.org, target_ns, sorted(keys), ch=ch)
            for row in dest_rows:
                pair = (str(row["memory_key_a"]), str(row["memory_key_b"]))
                if row.get("confirmed_sha256_a") or row.get("confirmed_sha256_b"):
                    existing_confirmed.add((target_ns, pair))
                elif not row.get("content_sha256_a") and not row.get("content_sha256_b"):
                    existing_key_level.add((target_ns, pair))

        carried: dict[tuple[str, tuple[str, str]], tuple[str, str]] = {}
        for ns_pair in carried_key_level - existing_key_level - existing_confirmed:
            carried[ns_pair] = ("", "")
        for ns_pair, bindings in hash_bound.items():
            if ns_pair in existing_confirmed or ns_pair in existing_key_level or ns_pair in carried:
                continue
            if len(bindings) == 1:
                carried[ns_pair] = next(iter(bindings))
        if not carried:
            return
        actor = writer_actor(fallback="process:consolidation")
        rows = [
            {
                "org": input.org,
                "namespace": target_ns,
                "memory_key_a": a,
                "memory_key_b": b,
                "allowed_at": timestamps[target_ns],
                "allowed_by": actor,
                "reason": "carried forward from memory.consolidate",
                "tombstoned_at": None,
                "content_sha256_a": sha_a,
                "content_sha256_b": sha_b,
            }
            for (target_ns, (a, b)), (sha_a, sha_b) in sorted(carried.items())
        ]
        await conflicts_repo.allowlist_insert(rows, ch=ch)
    except Exception as e:  # noqa: BLE001 — fail-open; consolidation already committed
        log.warning(
            "memory.consolidate: allowlist carry-forward failed for %s/%s: %s",
            input.org,
            input.namespace,
            error_summary(e),
        )


async def _left_alone(
    ch: Any,
    input: MemoryConsolidateInput,
    out: MemoryConsolidateOutput,
    cluster: list[dict[str, Any]],
    cover: suite_holds.Cover,
    *,
    ran_at: datetime,
) -> bool:
    """Whether a required regression suite covers a key of `cluster`, which is then left
    as it is before the model is asked, in a dry run too: counted and, outside a dry run,
    recorded in the drop ledger and as a `skipped` run that names the covered key."""
    keys = [str(r["memory_key"]) for r in cluster]
    covered = next((k for k in keys if cover.covers(k)), None)
    if covered is None:
        return False
    out.clusters_checks_required += 1
    if input.dry_run:
        return True
    record_drop(
        input.org,
        input.namespace,
        "consolidate.merge",
        "checks_required",
        item=",".join(keys),
        n=len(cluster),
    )
    await _record_consolidation_run(
        ch,
        input,
        merged_keys=keys,
        cluster_size=len(cluster),
        cluster_cohesion=_cluster_cohesion(cluster, _cos),
        output_memory_key="",
        memory_type=cluster[-1].get("memory_type", "semantic"),
        llm=None,  # no model was asked
        llm_result=None,
        duration_ms=0,
        status="skipped",
        failure_reason=f"{_CHECKS_REQUIRED}{covered}",
        source_memory_ids=[],
        output_memory_id=None,
        ran_at=ran_at,
    )
    return True


async def _names(input: MemoryConsolidateInput, ch: Any) -> identity.EntityIdentity | None:
    """The namespace's identity, which the clustering reads entity overlap through; None
    (the names as written) when it cannot be read."""
    try:
        return await identity.namespace_mapping(input.org, input.namespace, ch=ch)
    except Exception as e:  # noqa: BLE001 — a merge clusters by the names as written
        degradations.partial("memory.consolidate", "identity_unavailable", e)
        log.warning("memory.consolidate: identity unread (%s); names as written", e)
        return None


@staged("consolidate_merge")
async def handle_memory_consolidate(
    input: MemoryConsolidateInput,
) -> MemoryConsolidateOutput:
    """Cluster semantically-similar active memories and merge each cluster into
    one canonical memory via the LLM.

    Fetch active memories under identity (age >= min_age_seconds), cluster by
    cosine similarity + entity overlap, ask the LLM to merge each cluster of >= 2
    into a canonical key/value, then write the canonical row over its key's head and
    tombstone the merged-from keys. `dry_run=True` writes no memory, run or drop row.
    409 LLM_DISABLED under LOOM_LLM_PROVIDER=none, before any read.
    """
    from server.core.ch import get_client
    from server.embedding import get_embedder
    from server.llm.client import get_llm_client

    if settings.llm_disabled():
        raise LLMDisabledError(
            "memory.consolidate merges with the server's LLM, and LOOM_LLM_PROVIDER=none runs "
            "no server-side LLM job"
        )
    if input.user_id == "-":
        # A merge reads every session of its user and writes its summary under session '-',
        # so a session_id does not make it private.
        # Before the candidates are read: a merge the commit check would refuse still
        # costs a model call a cluster, so the dry run is refused too.
        await refuse_non_person(input.org, input.namespace)
    ch = get_client()
    embedder = get_embedder()
    llm = get_llm_client()
    now_utc = datetime.now(UTC)
    # One time a call: on the summaries, on the tombstones and on every run row.
    now_naive = now_utc.replace(tzinfo=None)
    age_cutoff = now_utc - timedelta(seconds=input.min_age_seconds)

    rows, protected = await candidates(
        ch,
        input,
        age_cutoff=age_cutoff.replace(tzinfo=None),
        limit=input.limit,
        model=embedder.model_name,
    )

    out = MemoryConsolidateOutput(examined=len(rows), skipped_protected=protected)
    if len(rows) < 2:
        return out

    clusters = _cluster_rows(rows, float(input.similarity_threshold), await _names(input, ch))
    merge_clusters = [c for c in clusters if len(c) >= 2]
    out.clusters_found = len(merge_clusters)
    if not merge_clusters:
        return out
    # Read once a call, and only with a cluster to merge. A failed read ends the call.
    cover = await suite_holds.required_cover(input.org, input.namespace, ch=ch)

    consolidated: list[MemoryConsolidateResult] = []
    tokens_in = tokens_out = 0
    # Clusters are independent (disjoint keys), so their merges run
    # concurrently under a bound; results are collected by cluster index so the output order
    # is the cluster order, not the completion order. Token totals and failure counts are
    # updated from coroutines on one event loop, so plain += is safe.
    slots: list[MemoryConsolidateResult | None] = [None] * len(merge_clusters)
    claimed: set[str] = set()  # the summaries' keys, one cluster each
    carry_entries: list[_AllowlistCarry] = []
    _sem = asyncio.Semaphore(max(1, int(settings.consolidation_merge_concurrency)))

    async def _merge_one(slot: int, cluster: list[dict[str, Any]]) -> None:
        nonlocal tokens_in, tokens_out
        async with _sem:
            cluster_started = time.monotonic()
            # Oldest -> newest: the merge prompt resolves contradictions toward the
            # LAST entry, and the canonical row inherits cluster[-1]'s memory_type.
            # Candidates arrive DESC, so this re-sort is required.
            cluster.sort(key=lambda r: r["created_at"])
            if cover and await _left_alone(ch, input, out, cluster, cover, ran_at=now_naive):
                return
            merged_keys = [r["memory_key"] for r in cluster]
            cluster_cohesion = _cluster_cohesion(cluster, _cos)
            (
                llm_result,
                canonical_key,
                canonical_value,
                failure_reason,
                refused_lossy,
            ) = await _ask_merge(llm, cluster)
            if llm_result is not None:
                tokens_in += llm_result.tokens_in
                tokens_out += llm_result.tokens_out

            async def _failed(*, reason: str, drop: str) -> None:
                # A merging call records it like a written merge, so the Admin UI and the drop
                # ledger see each cluster it examined; a dry run, which loses nothing, counts
                # it alone. The run's status is `failed` whatever the cause; `reason` names it.
                out.clusters_failed += 1
                if not input.dry_run:
                    record_drop(
                        input.org,
                        input.namespace,
                        "consolidate.merge",
                        drop,
                        item=",".join(merged_keys),
                        n=len(cluster),
                    )
                    await _record_consolidation_run(
                        ch,
                        input,
                        merged_keys=merged_keys,
                        cluster_size=len(cluster),
                        cluster_cohesion=cluster_cohesion,
                        output_memory_key="",
                        memory_type=cluster[-1].get("memory_type", "semantic"),
                        llm=llm,
                        llm_result=llm_result,
                        duration_ms=int((time.monotonic() - cluster_started) * 1000),
                        status="failed",
                        failure_reason=reason,
                        source_memory_ids=[],
                        output_memory_id=None,
                        ran_at=now_naive,
                    )

            if not canonical_key or not canonical_value:
                failure_reason = failure_reason or _NO_CANONICAL
                log.warning(
                    "memory.consolidate: merge failed for %s/%s cluster %s: %s",
                    input.org,
                    input.namespace,
                    merged_keys,
                    failure_reason,
                )
                if refused_lossy:
                    out.clusters_refused_lossy += 1
                drop = "refused_lossy" if refused_lossy else "failed"
                await _failed(reason=failure_reason, drop=drop)
                return

            if input.dry_run:
                slots[slot] = _previewed(input, cluster, canonical_key, canonical_value)
                return

            try:
                # The members are tombstoned next: the summary adds no head to the count.
                with org_quota.retiring(len(cluster)):
                    canonical_row = await _write_canonical(
                        ch,
                        input,
                        embedder,
                        cluster,
                        canonical_key=canonical_key,
                        canonical_value=canonical_value,
                        now_naive=now_naive,
                        claimed=claimed,
                    )
            except _Unmerged as e:  # the next pass merges what the rows hold then
                log.warning("memory.consolidate: cluster %s not merged: %s", merged_keys, e.drop)
                if isinstance(e, _ChecksRequired):
                    out.clusters_checks_required += 1
                await _failed(reason=e.reason, drop=e.drop)
                return
            canonical_key = str(canonical_row["memory_key"])  # the key written
            slots[slot] = MemoryConsolidateResult(
                canonical_key=canonical_key,
                canonical_value=canonical_value,
                source_class=cluster_class(cluster),
                merged_keys=merged_keys,
                cluster_size=len(cluster),
            )
            with governance_journal.not_journalled("memory.consolidate"):
                retired = await _retire_merged(
                    ch,
                    input,
                    cluster,
                    canonical_key=canonical_key,
                    canonical_sha256=_conflict_value_sha256(canonical_row),
                    now_naive=now_naive,
                    namespace=canonical_row["namespace"],
                    carry_allowlist=carry_entries,
                )
            await _record_consolidation_run(
                ch,
                input,
                merged_keys=merged_keys,
                cluster_size=len(cluster),
                cluster_cohesion=cluster_cohesion,
                output_memory_key=canonical_key,
                memory_type=canonical_row["memory_type"],
                llm=llm,
                llm_result=llm_result,
                duration_ms=int((time.monotonic() - cluster_started) * 1000),
                status="written",
                failure_reason=f"{_LEFT_LIVE}changed since the read" if retired.left_live else "",
                source_memory_ids=retired.ids,
                output_memory_id=str(canonical_row["memory_id"]),
                ran_at=now_naive,
            )

    results = await asyncio.gather(
        *[_merge_one(i, c) for i, c in enumerate(merge_clusters)],
        return_exceptions=True,
    )
    await _carry_forward_allowlist_batch(ch, input, carry_entries)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    consolidated = [r for r in slots if r is not None]
    out.consolidated = consolidated
    out.tokens_in = tokens_in
    out.tokens_out = tokens_out
    return out


async def handle_consolidations_list(
    input: ConsolidationsListInput,
) -> ConsolidationsListOutput:
    """The namespace's runs, newest first, kept to `agent` and `user_id` where they name
    one: `*`, `-` and '' name none."""
    rows = await consolidation_runs.runs(
        input.org,
        input.namespace,
        agent=named(input.agent, wildcard=True),
        user_id=named(input.user_id, wildcard=True),
        limit=input.limit,
    )
    out = [
        ConsolidationRunRow(**{**r, "failure_reason": _shown_failure(str(r["failure_reason"]))})
        for r in rows
    ]
    return ConsolidationsListOutput(rows=out)


def _shown_failure(reason: str) -> str:
    """A run's `failure_reason` as `consolidations.list` returns it: a reason Loom
    writes in words (a lossy merge, an unreadable merge response) whole; any other in
    `caller_text`'s shape, since a stored `<Kind>: <text>` can carry the provider's or
    the store's text; a fixed sentence for text in neither shape."""
    if not reason:
        return reason
    # A parser reason may be stored after its kind (`ValueError: ...`): the same reason.
    own = reason.removeprefix("ValueError: ")
    unmerged = {c.reason for c in _Unmerged.__subclasses__()}
    if own.startswith(_OWN_REASONS) or own in unmerged or _SUMMARY.fullmatch(reason):
        return own
    return stored_caller_text(reason) or _UNSHOWN_FAILURE
