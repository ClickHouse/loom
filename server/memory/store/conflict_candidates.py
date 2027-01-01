"""The statements a conflict check reads its peer candidates with: the two-stage
nearest-vectors / rows-by-sort-key pair, whose first stage ranks the scope or the keys
its graph or clusters proposed, the pinned-rows statement a narrowed writer adds, and
any writer whose candidates ran out inside the reach, and the pinned rows that hold a
write's own key."""

from __future__ import annotations

import calendar
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import replace
from typing import Any, Final, NamedTuple

from server.core import label_scope, naming, pg, request_work
from server.core.ch import query_step_tag, sequential_reads
from server.core.errors import BackendUnavailableError
from server.core.hashing import hash_text
from server.core.label_scope import LabelScope
from server.core.vectors.index.classes import Method
from server.memory.domain import fact_scope, memory_stage, protection
from server.memory.domain.protection import HeldBy
from server.memory.domain.sensitivity import HIGH
from server.memory.domain.temporal_sql import SERVED_STATUSES, past_end
from server.memory.store import pg_memory
from server.memory.store.reads import CURRENT_ROWS
from server.memory.store.rows import Identity

# The most peers a conflict check weighs per fact.
PEER_LIMIT = 10


def not_renamed_key(params: Mapping[str, Any], alias: str = "") -> str:
    """The clause that widens a peer statement's own-key exclusion to the key a move
    renames (`renamed_key` in `params`): the destination write stands for the row under
    that key, so that row is no more its peer than the one under its own key. '' for
    any other write."""
    if "renamed_key" not in params:
        return ""
    column = f"{alias}.memory_key" if alias else "memory_key"
    return f" AND {column} != {{renamed_key:String}}"


def written_before(params: Mapping[str, Any]) -> str:
    """The clause that keeps stage B of a check made once its own row is in (`before_s`,
    `before_version` in `params`) to pinned rows and rows whose value was written before
    that row's, by `updated_at`, then `version`: of two close writes that both answer before
    their verdict, the later judges the earlier and not the reverse. A write that stamps
    `updated_at` (`rows.written_now`: a lock, a label, an unpin) moves it too, so a row
    written that way after that second is left out; a verdict's mark, a verification and
    maintenance carry it forward. '' for any other check."""
    if "before_version" not in params:
        return ""
    return (
        " AND (pinned OR (toUnixTimestamp(updated_at), version)"
        " < ({before_s:UInt32}, {before_version:UInt64}))"
    )


def head_written_before(head: Mapping[str, Any], params: Mapping[str, Any]) -> bool:
    """`written_before` for a head read from the Postgres authority."""
    if "before_version" not in params:
        return True
    written = (calendar.timegm(head["updated_at"].utctimetuple()), int(head["version"]))
    return bool(head.get("pinned")) or written < (params["before_s"], params["before_version"])


async def peer_candidates(
    ch: Any,
    params: Mapping[str, Any],
    in_scope: str,
    k: int,
    *,
    label: LabelScope,
    method: Method,
    keys: Sequence[tuple[str, str, str, str]] | None = None,
) -> list[dict[str, Any]]:
    """At most `k` nearest vectors of the namespace's own rows, inside its label scope
    (`label`) and read scope (`in_scope`), nearest first: namespace, agent, user_id,
    session_id, memory_key and dist, in one statement. With `keys`, the memory keys
    (agent, user_id, session_id, memory_key) the scope's graph or clusters proposed, it
    ranks those keys' live heads alone, at full precision; with an empty `keys` it sends
    no statement and returns no row. Without, it ranks the scope by its serving vector
    `method`: `exact` at full precision, any other the codes first where they apply.

    The label condition is applied to the rows the names prune to, so the rows and bytes
    read grow with a vector there the request is not served, and a granule at the edge of
    the namespace's rows can hold a derived shadow's. `label` decides the request's store
    figures first, whether a statement is sent or not
    (`request_work.withhold_store_parts_under`). For the conflict check this is its first
    read of rows the label condition judges, and its later reads, the candidates' rows on
    either authority and the pinned rows past them, read under the same scope."""
    await request_work.withhold_store_parts_under(params["org"], label)
    if keys is not None and not keys:
        return []
    bound: dict[str, Any] = {**params, "k": k}
    if keys is None:
        sql = _peer_candidates_sql(k, in_scope, quantized=False if method == "exact" else None)
    else:
        sql = _peer_candidates_sql(k, in_scope, keyed=True)
        bound["peer_keys"] = list(keys)
    rows: list[dict[str, Any]] = await ch.query_all(
        label_scope.fill(sql, label, bound, table="loom.memory_embeddings"), params=bound
    )
    return rows


# A keyed stage A's keys, each a memory key of the namespace's own rows.
_PEER_KEYS = (
    "\n          AND (agent, user_id, session_id, memory_key)"
    " IN {peer_keys:Array(Tuple(String, String, String, String))}"
)
# The primary key finds the granule of each key a keyed stage A names, which holds the
# key: the key's ngram index drops none of them, at the cost of its own pass over them.
_KEYED_SETTINGS = "SETTINGS ignore_data_skipping_indices = 'memory_key_ngram'"


def _peer_candidates_sql(
    limit: int, in_scope: str = "", *, quantized: bool | None = None, keyed: bool = False
) -> str:
    """Stage A: the namespace's nearest vectors, nothing else read, its namespace
    condition left for `label_scope.fill`; `in_scope` is the read-scope clause (`scope_and`),
    with a move's `not_renamed_key`.

    Only its own rows' vectors: a promoted copy's (`scope = 'shared'`) has no `loom.memory` row,
    so stage B never keeps it and it would only take a place. No type filter: the memory
    row's type is the one that counts, and stage B applies it. `quantized` False reads
    full precision whatever the deployment says; None reads the codes first where they
    apply (`vector_search_settings`). `keyed` ranks the rows of the keys `{peer_keys}`
    names alone: `FINAL` keeps each key's head, which the other terms then test, so a
    key a dead version proposed is ranked by its live head, or left out. A few granules,
    so the distance is exact and no codes are read."""
    from server.core.vectors.search_settings import vector_search_settings

    return (
        """
        SELECT namespace, agent, user_id, session_id, memory_key,
               """
        + "cosineDistance(embedding, {emb:Array(Float32)})"
        + """ AS dist
        FROM loom.memory_embeddings FINAL
        WHERE org = {org:String}
          AND /*label*/
          AND scope = 'private'"""
        + (_PEER_KEYS if keyed else "")
        + """
          AND memory_key != {self_key:String}
          AND tombstoned_at IS NULL
          AND embedding_dim = {dim:UInt16}
          AND embedding.size0 = {dim:UInt16}"""
        + in_scope
        + """
        ORDER BY dist ASC
        LIMIT {k:UInt32}
        """
        + (
            _KEYED_SETTINGS
            if keyed
            else vector_search_settings(
                limit=limit, quantized=quantized, table="loom.memory_embeddings"
            )
        )
    )


# Stage B: the candidates' rows, by sort key, with the row filters (`CURRENT_ROWS`: a row
# search no longer serves cannot stand for a write), whether each reads
# undecided (`memory_stage`): a decided write disputes no undecided peer, and the tags its
# scope key reads (`fact_scope.peers_for` keeps the write's own). Sent through
# `label_scope.fill`. A row is named with its namespace, as in the pinned peers' join: the
# label condition can admit a readable shadow beside the target, holding the same identity.
# Each row's removals are read whatever the condition tests: a verdict a row that carries
# one decided is one not every reader of the namespace may be told of
# (`ConflictResult.unlabelled`).
_PEER_ROWS_SQL = (
    """
        SELECT memory_id, memory_key, value, pinned,
               namespace, agent, user_id, session_id, run_id, valid_at, source_class,
               reach_removed,
               """
    + memory_stage.UNDECIDED_SQL
    + """ AS undecided,
               """
    + fact_scope.scope_tags_sql()
    + """ AS scope_tags
        FROM loom.memory FINAL
        PREWHERE org = {org:String}
          AND /*key*/
          AND (namespace, agent, user_id, session_id, memory_key)
              IN {ids:Array(Tuple(String, String, String, String, String))}
        WHERE /*label*/
          AND memory_type = {mt:String}
          AND tombstoned_at IS NULL
          AND status IN ('active', 'conflicted')
          AND """
    + CURRENT_ROWS
)


# The pinned peers anywhere in the namespace: a pinned row outside the writer's read scope
# still refuses or flags a close write (pinned is a namespace-wide invariant). A pinned row
# is never undecided, so these rows carry no `undecided` column; they carry their removals,
# as stage B's rows do.
# The pinned rows' keys come from `loom.memory` first, so the memory row decides type
# and liveness (a vector row's own type is never read) and only those keys' vectors
# are read. Every pinned row is weighed by distance, not only the nearest few vectors. A pin
# past its end refuses nothing: no search serves it, so the write it would refuse is the
# only text a reader gets.
# Only the write's scope key (`fact_scope.peer_sql`, bound by `peer_params`) takes one
# of the `PEER_LIMIT` places: a pinned rule never refuses an override it cannot change.
# `pinned_skip` prunes the granules that hold no pinned row under FINAL; the exact mode
# keeps every granule that holds a newer version of a kept row, so an unpinned head
# still hides its older pinned version.
_PINNED_ROW_FILTER = (
    """m.org = {org:String}
          AND /*label:m*/
          AND m.memory_type = {mt:String}
          AND m.memory_key != {self_key:String}
          AND m.pinned = 1
          AND m.tombstoned_at IS NULL
          AND m.status IN ('active', 'conflicted')
          AND """
    + f"{CURRENT_ROWS} AND {fact_scope.peer_sql('m.')}"
)


def pinned_peers_sql(row_clause: str = "") -> str:
    """The pinned peers within reach, nearest first, sent through `fill_pinned_peers`;
    `row_clause` is appended to the memory row's filter (alias `m`): a move's
    `not_renamed_key`, and the read scope's `scope_and` when only the writer's own pinned
    rows are read."""
    row_filter = _PINNED_ROW_FILTER + row_clause
    return f"""
        SELECT
            m.memory_id, m.memory_key, m.value, m.pinned,
            m.namespace, m.agent, m.user_id, m.session_id, m.run_id, m.valid_at,
            m.source_class, m.reach_removed,
            {fact_scope.scope_tags_sql("m.")} AS scope_tags,
            e.dist AS dist
        FROM loom.memory m FINAL
        JOIN (
            SELECT namespace, agent, user_id, session_id, memory_key,
                   cosineDistance(embedding, {{emb:Array(Float32)}}) AS dist
            FROM loom.memory_embeddings FINAL
            WHERE org = {{org:String}}
              AND /*vectors_label*/
              AND (namespace, agent, user_id, session_id, memory_key) IN (
                  SELECT m.namespace, m.agent, m.user_id, m.session_id, m.memory_key
                  FROM loom.memory m FINAL
                  WHERE {row_filter})
              AND tombstoned_at IS NULL
              AND embedding_dim = {{dim:UInt16}}
              AND length(embedding) = {{dim:UInt16}}
        ) e
          ON  e.namespace = m.namespace AND e.agent = m.agent AND e.user_id = m.user_id
          AND e.session_id = m.session_id AND e.memory_key = m.memory_key
        WHERE {row_filter}
          AND e.dist <= {{max_dist:Float32}}
        ORDER BY dist ASC
        LIMIT {PEER_LIMIT}
        SETTINGS use_skip_indexes_if_final = 1, use_skip_indexes_if_final_exact_mode = 1
        """


def fill_pinned_peers(sql: str, label: LabelScope, params: dict[str, Any]) -> str:
    """`sql`, a statement of `pinned_peers_sql`, with `label`'s condition of the memory rows
    at its places (`label_scope.fill`) and of their vectors at `/*vectors_label*/`, each
    rendered for its table, so each one's own-row term finds the row's writer."""
    vectors = label_scope.namespaces_sql(label, params, prefix="lv", table="loom.memory_embeddings")
    sql = sql.replace("/*vectors_label*/", vectors)
    return label_scope.fill(sql, label, params, table="loom.memory")


# `pinned_skip` and the key's ngram index prune under FINAL, as in `pinned_peers_sql`.
# Sent through `label_scope.fill` with every row a write is judged beside, whatever the
# caller's label scope admits of it (`pinned_key_holders`): the pin of a row that scope leaves
# out still guards its key. A pin past its end, which no search serves, guards it from no other
# identity, whose row would stand beside it; past its `valid_to` it still does from its own,
# whose write would replace its text. The label columns are those `label_scope.admits` tests.
_PINNED_KEY_SQL = f"""
        SELECT toString(memory_id) AS memory_id, memory_key, namespace, user_id, session_id,
               content_sha256, reach_removed, label_set_id, input_namespaces, version,
               sensitivity,
               pinned, pinned_by, verified_by, verified_sha256, verified_via,
               {fact_scope.scope_id_sql()} AS scope_id,
               agent = {{agent:String}} AND user_id = {{uid:String}} AND session_id = {{sid:String}}
                   AS own
        FROM loom.memory FINAL
        WHERE org = {{org:String}}
          AND /*label*/
          AND memory_key IN {{keys:Array(String)}}
          AND pinned = 1
          AND user_id IN ({{uid:String}}, '-')
          AND tombstoned_at IS NULL
          AND status IN ('active', 'conflicted')
          AND (expires_at IS NULL OR expires_at > now()) AND (own OR {CURRENT_ROWS})
          AND scope_id IN {{scope_ids:Array(String)}}
          AND NOT (own AND {{others:Bool}})
        ORDER BY own DESC, {protection.protected_sql()} DESC, version DESC
        LIMIT 1 BY namespace, memory_key, scope_id
        SETTINGS use_skip_indexes_if_final = 1, use_skip_indexes_if_final_exact_mode = 1
        """


class PinnedHolder(NamedTuple):
    """The pinned row that holds a key in one scope (`fact_scope.scope_id`): its id, whose it
    is, its text's hash, whether it is the writer's own row, whether the caller's label
    scope leaves it out (`hidden`), what protects it (`protection.held_by`), its version and
    whether it is labelled `high`. `beside` holds the rows that hold the key and scope under
    the write's other names, a labelled write's target and its own set in the shadow, one
    per name and ranked as this one outranks them: a write is judged beside each
    (`each_name`)."""

    scope_id: str
    memory_id: str
    user_id: str
    session_id: str
    content_sha256: str
    own: bool
    hidden: bool = False
    held_by: HeldBy = ""
    version: int = 0
    high: bool = False
    beside: tuple[PinnedHolder, ...] = ()

    @property
    def each_name(self) -> tuple[PinnedHolder, ...]:
        """This holder and those `beside` it, ranked: every pinned row a write of the key
        and scope is judged beside, whichever of its names holds it."""
        return (self, *self.beside)


class WrittenLabel(NamedTuple):
    """The label a write's row is stored with, as its pin guard judges it
    (`pinned_key_holders`): the id of its set (0: unlabelled), the entries it names (the
    row's `input_namespaces`), and whether the write has no caller (`unattended`: a
    worker's, or one with auth off), whose request scope reads no shadow and which is told
    of every pinned row but where it is judged as no principal. `items_read`
    says whether every item of a set that carries items admits the caller, as the request
    that computed or shared the label checked them (`Resolved.names_items`; a caller's
    revision's joined label, by the writer's check of its reads); None where no check of
    the request answers it: a restore, or an update that keeps its row's label."""

    label_set_id: int = 0
    entries: tuple[str, ...] = ()
    unattended: bool = False
    items_read: bool | None = None

    @property
    def carries_items(self) -> bool:
        """Whether the set carries items: its id is not that of its entries alone
        (`label_scope.label_identity`)."""
        return bool(self.label_set_id) and self.label_set_id != label_scope.label_identity(
            self.entries, 0
        )


UNLABELLED: Final = WrittenLabel()

# Whether the request holds every one of a label's entries now, judged at the gate
# (`namespace_labels.entries_held`); None where a reach could not be verified or the check
# failed.
EntriesHeld = Callable[[str, Sequence[str]], Awaitable[bool | None]]


async def pinned_key_holders(
    ch: Any,
    writer: Identity,
    keys: Collection[str],
    scope_ids: Collection[str],
    *,
    others: bool = False,
    written: WrittenLabel = UNLABELLED,
    held_now: EntriesHeld,
) -> dict[tuple[str, str], PinnedHolder]:
    """The pinned row that holds each of `keys` in each of `scope_ids` (`fact_scope.scope_id`),
    by (key, scope id): the writer's own row before another agent's or session's, then one a
    person stands behind before an agent's own pin, then the newest, with the one of each
    other name the write is judged beside (`PinnedHolder.beside`), ranked so too. Another
    user's own row is never one, nor with `others` is the writer's own. Read with
    sequential consistency, as the head a write is judged on; a failed read raises, so the
    write is refused.

    The rows read are those a write of the label `written` into the target of `writer`'s
    namespace is judged beside (`label_scope.beside_write`): the target's own rows and, for
    a labelled write, the rows of its own set in the target's shadow where the request
    reads that set, or holds it while its scope may leave it out (`_reads_unseen`), so no
    row of another set, nor one a publication request lets in, holds the key against it.
    Each is read whatever the caller's label scope admits of it: a row that scope leaves
    out holds the key too, marked `hidden`, so a write the request's per-item mode or a
    capped shadow keeps from its own set's rows is refused beside one rather than let
    stand beside it, and no refusal names it. A write with no caller hides no row, but for
    one judged as no principal (`label_scope.is_judged`): the rows that scope leaves out are
    hidden from it, as from a request that cannot read them, so it is refused beside a
    hidden row's own text too and learns nothing of it. One that judges only its peers so
    (`label_scope.judging_peers`) takes a row under another agent, user or session as such
    a peer, and its own row as a write with no caller reads it. Where the request's label
    sets could not be read whole (`shadows_unread`) and its scope does not read a labelled
    write's set, or a write keeps its row's set that carries items whose check could not
    be verified, or the gate could not answer for an entry of the set
    (`_reads_unseen`), whether the caller reads that set is unknown: the write is refused,
    `BackendUnavailableError` 503 `label_state_unavailable`, before any row is read, so the
    refusal is the same whatever pins the set holds. `held_now` judges, at the gate, an
    entry of the write's set that the scope did not find the request holding (`_holds`).

    A labelled write's guard takes the request's label scope of the target before the read
    and notes nothing it lets in as served (`request_work.uncollected`): the guard serves
    no row, so the run's record of the reply takes nothing from it. Once a pinned row is
    found, the scope is taken as a read takes it, as an unlabelled write's guard takes it
    then."""
    if not keys:
        return {}
    target = naming.target_of(writer.namespace)
    shadow = naming.shadow_of(target)
    guarded = label_scope.every_row(target)
    if written.label_set_id:
        with request_work.uncollected():
            own = await label_scope.scope(writer.org, [target])
        readable = written.unattended or written.label_set_id in own.readable_sets.get(shadow, ())
        if not readable and own.shadows_unread:
            raise _own_set_unread()
        if readable or await _reads_unseen(own, shadow, written, writer.org, held_now):
            guarded = replace(guarded, shadows={shadow: (written.label_set_id,)})
    if pg.enabled():
        rows = await _pinned_key_heads(writer, guarded, keys, scope_ids, others=others)
    else:
        params: dict[str, Any] = {
            "org": writer.org,
            "agent": writer.agent,
            "uid": writer.user_id,
            "sid": writer.session_id,
            "keys": sorted(keys),
            "scope_ids": sorted(scope_ids),
            "others": others,
        }
        sql = label_scope.fill(_PINNED_KEY_SQL, guarded, params, table="loom.memory")
        with query_step_tag("pinned_key"), sequential_reads():
            rows = await ch.query_all(sql, params=params)
    if not rows:
        return {}
    with label_scope.judging_peers():
        label = await label_scope.scope(writer.org, [target])
        peers_hidden = label_scope.is_judged()
    hides = not written.unattended or label_scope.is_judged()
    holders: dict[tuple[str, str], PinnedHolder] = {}
    for r in rows:  # ranked, one per name: the first of a key and scope holds it
        held = PinnedHolder(
            scope_id=str(r["scope_id"]),
            memory_id=str(r["memory_id"]),
            user_id=str(r["user_id"]),
            session_id=str(r["session_id"]),
            content_sha256=hash_text(r["content_sha256"]),
            own=bool(r["own"]),
            hidden=(hides or (peers_hidden and not r["own"])) and not label_scope.admits(r, label),
            held_by=protection.held_by(r),
            version=int(r["version"]),
            high=r["sensitivity"] == HIGH,
        )
        at = (str(r["memory_key"]), held.scope_id)
        first = holders.get(at)
        holders[at] = held if first is None else first._replace(beside=(*first.beside, held))
    return holders


# A labelled write's refusal where the request's label sets could not be read
# (`LabelScope.shadows_unread`), nor the gate answer for an entry of its own set, nor a
# revision's item check be verified: whether it reads its own set is unknown, so it is
# refused whatever pinned rows that set holds.
OWN_SET_UNREAD_TEXT: Final = (
    "The label sets of this write's namespace, or a grant they name, could not be read, so "
    "the pinned memories its label set holds were not checked; nothing was written. Retry."
)


def _own_set_unread() -> BackendUnavailableError:
    """The refusal of a labelled write whose request cannot tell whether its caller reads
    the write's own label set."""
    return BackendUnavailableError(
        OWN_SET_UNREAD_TEXT, retry_after_s=5, reason="label_state_unavailable"
    )


async def _reads_unseen(
    label: LabelScope,
    shadow: str,
    written: WrittenLabel,
    org: str,
    held_now: EntriesHeld,
) -> bool:
    """Whether the pin guard of a labelled write of `written` reads the rows of its own set
    in `shadow`, its target's, which the request's scope `label` does not read, failing
    closed where the scope may leave the set out though the caller reads it: a set of no
    items in a capped shadow, whose sets the loader did not load whole, and a set that
    carries items whose items the loader did not check (`LabelScope.items_judged`) and the
    request that computed or shared the label found every one of admitting the caller
    (`items_read`). Either is read only when the caller holds every entry of the set now
    (`_holds`). A set whose items the loader checked and refused is never read, nor one
    whose items no check of this request answers (a restore's, or an update's that keeps
    its row's label): where the loader's check of item sets could not be verified
    (`items_unchecked`), such a write is refused, 503, as for unread label sets, and
    otherwise it meets no pin of that set. So no answer tells the caller whether another
    identity pinned a key among rows it does not read."""
    if written.carries_items:
        if written.label_set_id in label.items_judged.get(shadow, ()):
            return False
        if written.items_read is None and label.items_unchecked:
            raise _own_set_unread()
        return bool(written.items_read) and await _holds(label, org, written, held_now)
    return shadow in label.capped and await _holds(label, org, written, held_now)


async def _holds(label: LabelScope, org: str, written: WrittenLabel, held_now: EntriesHeld) -> bool:
    """Whether the caller holds every entry of `written` now: as the loader judged what the
    request holds (`LabelScope.held`, a person entry by whom the request reads as), and
    an entry it did not find held, at the gate now (`held_now`): the loader judges only
    the namespaces its loaded sets name, so a set past a capped shadow's cut may name one
    it never judged. What the writer's runs read once is not enough: a grant revoked
    since leaves the caller without it. Where the gate could not answer, whether the
    caller holds the set is unknown, and the write is refused 503 before any pinned row
    is read, as for unread label sets."""
    held = label.held
    pending = [
        e for e in written.entries if held is None or not label_scope.entry_admitted(e, held)
    ]
    if not pending:
        return True
    answer = await held_now(org, pending)
    if answer is None:
        raise _own_set_unread()
    return answer


async def _pinned_key_heads(
    writer: Identity,
    guarded: LabelScope,
    keys: Collection[str],
    scope_ids: Collection[str],
    *,
    others: bool,
) -> list[dict[str, Any]]:
    """The rows of `_PINNED_KEY_SQL` from the Postgres heads under the names `guarded`
    reads: one of each name, key and scope, ranked as that statement ranks them."""
    heads = await pg_memory.pinned_key_heads(writer.org, guarded, list(keys))

    def own(h: Mapping[str, Any]) -> bool:
        return (h["agent"], h["user_id"], h["session_id"]) == (
            writer.agent,
            writer.user_id,
            writer.session_id,
        )

    held = [
        {**h, "scope_id": scope_id, "own": own(h)}
        for h in heads
        if (scope_id := fact_scope.scope_id(h["tags"], h["session_id"])) in scope_ids
        and not (others and own(h))
        and h["user_id"] in (writer.user_id, "-")
        and h["status"] in SERVED_STATUSES
        and not past_end(h["expires_at"], None if own(h) else h["valid_to"])
    ]
    ranked = sorted(
        held,
        key=lambda h: (h["own"], protection.is_protected(h), h["version"]),
        reverse=True,
    )
    kept: dict[tuple[str, str, str], dict[str, Any]] = {}
    for h in ranked:
        kept.setdefault((h["namespace"], h["memory_key"], h["scope_id"]), h)
    return list(kept.values())
