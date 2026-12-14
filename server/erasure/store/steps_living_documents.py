"""Erasure statements of the tables Loom derives from a document's text: its parse
record (`loom.document_parses`), its anchors (`loom.document_anchors`) and its stale
section marks (`loom.document_open_marks`, `loom.document_marks`,
`loom.document_mark_events`). Each holds document text (section paths, declarations) and
the identity of the writer.

A namespace's rows go with it. A user's rows go by whole key: every version of a row
shares its key, so deleting only the versions the user wrote would let FINAL serve an
older version again, and a mark another writer closed would read open. The episodes of a
deleted open mark go with it. The documents a user's rows belonged to are returned, for
the caller to have them parsed again. A repair after a completed erasure (`before`)
deletes only the versions written before its census, of every writer, so FINAL serves a
key's version written since and never an older one. Both steps rewrite the anchor
worker's cursors that name an erased document. A namespace's anchor rules
(`loom.document_rules`) go with it; a user's name is blanked where a rules row or a
repository's documents options record them as a setter, by a repair only in the rows
written before its census.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any

from server.code.domain.index import repo_documents
from server.core.ch import sequential_reads
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.erasure.store.census import _count_deadline
from server.erasure.store.mutations import delete_scoped, ns_list_predicate, run_lightweight_delete
from server.erasure.store.predicates import NS_EQ, label_actors
from server.erasure.store.steps_principals import NEW_VERSION, rewrite_live_rows
from server.knowledge.domain.anchor_check import CURSOR_NS

PARSES, ANCHORS = "loom.document_parses", "loom.document_anchors"
OPEN_MARKS, MARKS, MARK_EVENTS = (
    "loom.document_open_marks",
    "loom.document_marks",
    "loom.document_mark_events",
)
LIVING_TABLES = (PARSES, ANCHORS, OPEN_MARKS, MARKS, MARK_EVENTS)
# a namespace's anchor rules: configuration with its setters' names, no document text
RULES = "loom.document_rules"
# each keyed table's ORDER BY after `org`; the events are rows of their own, not versions
SORT_KEYS: dict[str, tuple[str, ...]] = {
    PARSES: ("namespace", "source_uri"),
    ANCHORS: (
        "code_namespace",
        "path",
        "qualified_name",
        "namespace",
        "source_uri",
        "anchor_key",
    ),
    OPEN_MARKS: ("namespace", "source_uri", "section_key", "cause"),
    MARKS: ("namespace", "source_uri", "cause", "mark_id"),
}
_INDEX_STATE = "loom.code_index_state"
# merged into a repository's documents options: their setter's name and client blank
_SETTER_UNSET = json.dumps({"auto_anchors_set_by": "", "auto_anchors_channel": ""})
# `uids`: the user's spellings, lower-cased (`folded_spellings`); `user_id` keeps the case
# the token gave it
_USER_IN = "lowerUTF8(user_id) IN {uids:Array(String)}"
_BEFORE = "version < toUnixTimestamp64Nano({cut:DateTime64(3)})"
_EVENT_BEFORE = "at < {cut:DateTime64(3)}"  # an event is a row of its own, with no version


def _before(table: str) -> str:
    """The predicate of `table`'s rows written before `{cut}`."""
    return _EVENT_BEFORE if table == MARK_EVENTS else _BEFORE


async def delete_by_namespace(
    org: str,
    namespace: str | Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Delete every row of the namespace (or namespaces), or with `before` only the rows
    written before that time: a key written since keeps its newer versions, which FINAL
    still serves. The rows deleted. The anchor worker's cursors naming one of its documents
    are rewritten."""
    params: dict[str, Any] = {"ns": namespace}
    if before is not None:
        params["cut"] = before
    n = 0
    for table in (*LIVING_TABLES, RULES):
        where = NS_EQ if before is None else f"{NS_EQ} AND {_before(table)}"
        n += await delete_scoped(table, org=org, scope_where=where, params=params, ch=ch)
    namespaces = {namespace} if isinstance(namespace, str) else set(namespace)
    await scrub_anchor_cursors(org, namespaces, set(), ch=ch)
    return n


def _keys_where(table: str) -> str:
    cols = ", ".join(SORT_KEYS[table])
    types = ", ".join("String" for _ in SORT_KEYS[table])
    return f"org = {{org:String}} AND ({cols}) IN {{keys:Array(Tuple({types}))}}"


async def _delete_rows(ch: _CHClient, table: str, where: str, params: dict[str, Any]) -> int:
    row = await ch.query_one(f"SELECT count() AS n FROM {table} WHERE {where}", params)
    n = int((row or {}).get("n") or 0)
    if n:
        await run_lightweight_delete(table, where=where, params=params, ch=ch)
    return n


async def delete_by_user(
    org: str,
    spellings: Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> tuple[int, set[tuple[str, str]]]:
    """Delete every key that holds a row of the user (`spellings`: every spelling of its
    user id, lower-cased), whole, with the episodes of the open marks deleted and the
    user's mark events; with `before`, only the versions (and events) written before that
    time. The rows deleted and the (namespace, source_uri) of every document whose rows
    went. The anchor worker's cursors naming those documents are rewritten, and the
    rules and repository options that name the user as a setter (with `before`, those
    written before that time)."""
    ch = ch or _default_client()
    params: dict[str, Any] = {"org": org, "uids": list(spellings)}
    keyed: dict[str, Any] = {"org": org}
    if before is not None:
        params["cut"] = keyed["cut"] = before

    def cut(table: str) -> str:
        return f" AND {_before(table)}" if before is not None else ""

    user = f"org = {{org:String}} AND {_USER_IN}"
    n = 0
    touched: set[tuple[str, str]] = set()
    for table in (PARSES, ANCHORS):
        keys = await _user_keys(ch, table, user + cut(table), params)
        n += await _delete_all(ch, table, keys, cut(table), keyed)
        touched |= {_document(table, k) for k in keys}
    open_keys = await _user_keys(ch, OPEN_MARKS, user + cut(OPEN_MARKS), params)
    episodes = set(await _user_keys(ch, MARKS, user + cut(MARKS), params))
    episodes |= set(await _episodes_of(ch, open_keys, cut(OPEN_MARKS), keyed))
    n += await _delete_all(ch, OPEN_MARKS, open_keys, cut(OPEN_MARKS), keyed)
    n += await _delete_all(ch, MARKS, sorted(episodes), cut(MARKS), keyed)
    n += await _delete_rows(ch, MARK_EVENTS, user + cut(MARK_EVENTS), params)
    touched |= {_document(OPEN_MARKS, k) for k in open_keys}
    touched |= {_document(MARKS, k) for k in episodes}
    await scrub_anchor_cursors(org, set(), touched, ch=ch)
    await scrub_rules(org, spellings, before=before, ch=ch)
    await scrub_repository_setters(org, spellings, before=before, ch=ch)
    return n, touched


def _written_before(before: datetime | None, params: dict[str, Any]) -> str:
    """The term of a row written before `before`, its time put in `params`; '' for none."""
    if before is None:
        return ""
    params["cut"] = before
    return f" AND {_BEFORE}"


async def scrub_rules(
    org: str,
    spellings: Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Rewrite the anchor rules rows that name the user, as the last setter's identity or
    as the setter of a switch, with those names blank; with `before`, only rows written
    before that time. The rows rewritten. A setter is stored case-folded
    (`provenance.setter_actor`), as `label_actors` spells the user's principals."""
    params: dict[str, Any] = {
        "org": org,
        "uids": list(spellings),
        "actors": label_actors(spellings),
    }
    user = _USER_IN
    set_by = "auto_anchors_set_by IN {actors:Array(String)}"
    updated_by = "updated_by IN {actors:Array(String)}"
    cut = _written_before(before, params)
    return await rewrite_live_rows(
        RULES,
        f"org = {{org:String}} AND ({user} OR {set_by} OR {updated_by}){cut}",
        f"if({user}, '-', agent) AS agent, if({user}, '-', user_id) AS user_id,"
        f" if({user}, '-', session_id) AS session_id,"
        f" if({set_by}, '', auto_anchors_set_by) AS auto_anchors_set_by,"
        f" if({set_by}, '', auto_anchors_channel) AS auto_anchors_channel,"
        f" if({updated_by}, '', updated_by) AS updated_by, {NEW_VERSION} AS version",
        params,
        ch or _default_client(),
    )


async def scrub_repository_setters(
    org: str,
    spellings: Sequence[str],
    *,
    before: datetime | None = None,
    ch: _CHClient | None = None,
) -> int:
    """Rewrite the documents options of the org's repositories (`repo_documents` rows in
    `loom.code_index_state`) whose automatic-anchor switches the user set last, with the
    setter's name (case-folded, as for `scrub_rules`) and client blank and the rest of
    the options kept (`repo_documents.parse` reads any key order); with `before`, only
    rows written before that time. The rows rewritten; a row that still names the user
    afterwards fails the step, as for `scrub_rules`."""
    params: dict[str, Any] = {
        "org": org,
        "key": repo_documents.STATE_KEY,
        "actors": label_actors(spellings),
        "unset": _SETTER_UNSET,
    }
    cut = _written_before(before, params)
    return await rewrite_live_rows(
        _INDEX_STATE,
        "org = {org:String} AND state_key = {key:String}"
        f" AND JSONExtractString(detail, 'auto_anchors_set_by') IN {{actors:Array(String)}}{cut}",
        f"jsonMergePatch(detail, {{unset:String}}) AS detail, {NEW_VERSION} AS version",
        params,
        ch or _default_client(),
    )


def _document(table: str, key: tuple[str, ...]) -> tuple[str, str]:
    cols = SORT_KEYS[table]
    return key[cols.index("namespace")], key[cols.index("source_uri")]


async def _user_keys(
    ch: _CHClient, table: str, where: str, params: dict[str, Any]
) -> list[tuple[str, ...]]:
    cols = SORT_KEYS[table]
    with sequential_reads():
        found = await query_all_sliced(
            ch, f"SELECT DISTINCT {', '.join(cols)} FROM {table} WHERE {where}", params, "uids"
        )
    return [tuple(str(r[c]) for c in cols) for r in found]


async def _episodes_of(
    ch: _CHClient, open_keys: Sequence[tuple[str, ...]], bound: str, keyed: dict[str, Any]
) -> list[tuple[str, ...]]:
    """The episode keys every version of these open marks names (written before the cut
    in `bound`, when there is one), the keys bound a slice at a time."""
    with sequential_reads():
        found = await query_all_sliced(
            ch,
            f"SELECT DISTINCT namespace, source_uri, cause, mark_id FROM {OPEN_MARKS}"
            f" WHERE {_keys_where(OPEN_MARKS)}{bound}",
            keyed | {"keys": list(open_keys)},
            "keys",
        )
    return [tuple(str(r[c]) for c in SORT_KEYS[MARKS]) for r in found]


async def _delete_all(
    ch: _CHClient,
    table: str,
    keys: Sequence[tuple[str, ...]],
    bound: str,
    keyed: dict[str, Any],
) -> int:
    """Delete the rows of `keys` (those before the cut in `bound`, when there is one), as
    many keys a statement as one form field carries."""
    n = 0
    where = _keys_where(table) + bound
    for part in chunks(keys):
        n += await _delete_rows(ch, table, where, keyed | {"keys": part})
    return n


async def scrub_anchor_cursors(
    org: str,
    namespaces: set[str],
    documents: set[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Rewrite the anchor worker's cursors of `org` that name a document of `namespaces`
    or one of `documents`, and delete every older version of them: one not yet merged
    away may name it while the current one does not. A focus item left with no
    document, and a tombstone purge cursor that names one, go whole."""
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"SELECT state_key, state_value, version FROM {_INDEX_STATE} FINAL"
        " WHERE org = '' AND namespace = {ns:String} AND state_value != ''"
        " AND (state_key = {rec:String} OR startsWith(state_key, {seen:String})"
        " OR startsWith(state_key, {retry:String}) OR startsWith(state_key, {focus:String})"
        " OR state_key IN {purge:Array(String)})",
        {
            "ns": CURSOR_NS,
            "rec": f"reconcile/{org}",
            "seen": f"seen/{org}/",
            "retry": f"retry/{org}/",
            "focus": f"focus/{org}/",
            "purge": [f"purge/{table}/{org}" for table in (PARSES, ANCHORS, OPEN_MARKS)],
        },
    )

    def erased(ns: str, uri: str) -> bool:
        return ns in namespaces or (ns, uri) in documents

    for r in rows:
        key, version = str(r["state_key"]), int(r["version"])
        value = _cursor_scrubbed(key, json.loads(str(r["state_value"])), erased)
        if value is None:
            continue
        version += 1  # past the current one; a cursor scrubbed to '' goes whole
        if value:
            await ch.insert(
                _INDEX_STATE,
                [
                    {
                        "org": "",
                        "namespace": CURSOR_NS,
                        "state_key": key,
                        "state_value": value,
                        "updated_at": naive_utc_now(),
                        "version": version,
                    }
                ],
            )
        await ch.execute(
            f"DELETE FROM {_INDEX_STATE} WHERE org = '' AND namespace = {{ns:String}}"
            " AND state_key = {key:String} AND version < {v:UInt64}"
            " SETTINGS lightweight_deletes_sync = 2",
            params={"ns": CURSOR_NS, "key": key, "v": version},
        )


def _cursor_scrubbed(key: str, data: Any, erased: Callable[[str, str], bool]) -> str | None:
    """The cursor's value without the erased documents, '' for a focus item left empty,
    the focus item of an erased namespace or a purge cursor that names one, None when it
    names none of them."""
    if not isinstance(data, dict):
        return None
    if key.startswith("focus/") and erased(str(data.get("namespace") or ""), ""):
        return ""
    if key.startswith("purge/"):
        named = SORT_KEYS[key.split("/", 2)[1]]
        at = data.get("after")
        if not isinstance(at, list) or len(at) != len(named):
            return None
        doc = (at[named.index("namespace")], at[named.index("source_uri")])
        return "" if erased(*doc) else None
    if key.startswith(("retry/", "focus/")) and isinstance(data.get("docs"), list):
        kept = [d for d in data["docs"] if not erased(d[0], d[1])]
        if len(kept) == len(data["docs"]):
            return None
        if key.startswith("focus/") and not kept:
            return ""
        return json.dumps({**data, "docs": kept})
    after = data.get("after")
    if not isinstance(after, list):
        return None
    if key.startswith("seen/") and len(after) == 5 and erased(after[2], after[3]):
        return json.dumps({**data, "after": [after[0], after[1], after[2], "", ""]})
    if key.startswith(("reconcile/", "focus/")) and len(after) == 2 and erased(*after):
        return json.dumps({**data, "after": [after[0], ""]})
    return None


async def count_before(
    org: str,
    scope_type: str,
    scope: str | Sequence[str],
    *,
    spellings: Sequence[str],
    verified_at: datetime,
    ch: _CHClient | None = None,
) -> int:
    """The rows in a completed erasure's scope written before its census
    (`verified_at`): a namespace's, or a user's under any of `spellings`."""
    if scope_type == "namespace":
        where = ns_list_predicate(NS_EQ) if not isinstance(scope, str) else NS_EQ
        params: dict[str, Any] = {"ns": scope if isinstance(scope, str) else list(scope)}
    else:
        where, params = _USER_IN, {"uids": list(spellings)}
    params |= {"org": org, "cut": verified_at}
    n = 0
    with _count_deadline(scope_type):
        for table in LIVING_TABLES:
            row = await (ch or _default_client()).query_one(
                f"SELECT count() AS n FROM {table}"
                f" WHERE org = {{org:String}} AND {where} AND {_before(table)}",
                params,
            )
            n += int((row or {}).get("n") or 0)
    return n
