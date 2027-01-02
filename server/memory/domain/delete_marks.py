"""The `source_trace` values only the server writes.

memory.delete_version stamps the version it removed on its tombstone. A write the
version check could not see lands above such a tombstone whether it came before or after
the delete (server/memory/app/write_fence.py), so the write fence tells this tombstone
from a plain memory.delete's by it. Every other version drops the marker when it carries
a row's trace forward. A withdrawal's tombstone (`withdraw_version`, which refuses no
text) carries a prefix of its own over the version it removed: the write fence reads
either one, and a removal's check tells its own choice's tombstone from the other's,
which is another remover's to it (`handlers._after_checked`).

A copy rule's run stamps the rule and the revision that proposed a copy
(`copy_rule:<rule_id>@<revision>`). The row keeps it through every version that keeps
the run's text and carries the row's trace: an accepted one, and a memory.pin that
restates the text and names no trace (`write._stored_source`). A version that holds
another text, a copy of the row in another namespace and a restored row drop it
(`copied_trace`): only a rule's own run says a rule wrote a row's text.

An accepted correction plan stamps each row it publishes with the correction and the
plan item (`correction:<correction_id>:<item>`). The row keeps it and drops it as it
does a copy rule's (`copied_trace`): only an accept says a plan published a row's text.
A reader of the trace also compares the content hash.

memory.amend stamps the correction it writes for a bounded past span
(`amend:<the caller's trace>`): a read of the past takes a row with this prefix as
deciding only inside the row's own span. Every other version drops the prefix and keeps
the trace behind it (`carried_trace`), so a rollback to a correction or a restore of
one writes an ordinary row.

`loom restore-carry` stamps the tombstone it writes in a restored copy with the record it
carries, the version of the delete it carries, for a memory.delete_version the version it
checked, the version of the copy's head it was written over, whose text it holds (0 for
none), and the types of the rows the deletes of the key removed, each with the version and
the time in Unix seconds of the last delete that removed one of it, which bound what its
carry retired:
`restore-carry:<export time>@<version>[:<checked>]/<head version>/<type>:<version>:<time>`,
each type percent-encoded and the types joined by `,`. A kind whose records a blacklist
sweep of the key retired, which retired nothing else derived from the row, follows them
the same way after a `!`.
A later apply of the record finishes what the tombstone left, a redaction of that head's
version scrubs the tombstone with it, and a later export reads the tombstone as that
delete, at the time of its last delete and of those types, whatever value, version, time
and type it keeps. Every other version drops the marker, as it does
memory.delete_version's. For a redaction of a version the copy lacks, the apply writes
the version's history row as the redaction leaves it, stamped with the record schemas of
the version's typed records and the shared copies of its key the store's redaction
scrubbed, each by its key, version and next shared version:
`restore-carry:<export time>@redaction/<schemas>/<key>:<version>:<next>`, a later export
reading the redaction and those bounds from it.

memory.delete stamps `deleted:label` on the tombstone of a version its caller is not
served, or under the other name of a namespace and its derived shadow than the one it
deleted, and memory.delete_unreadable on its own: none records a refusal or is named by a
call's audit row, so `loom restore-carry export` tells such a delete by it. Every other
version drops it.

memory.move keeps a moved row's lineage behind its trace: a line `moved:` and a JSON
object naming the source row's id and key (`MOVE_MARK`), on the version it writes at the
new key when the old key has watched edges or the source is itself a marked move's row.
The upstream rule reads the source's history through it, so a move neither raises nor
settles an upstream note. Every other version drops the marker (`carried_trace`), so a
row moved twice names only its last source, and a reader of the whole trace, a wire
answer included, reads it without the marker (`trace_body`, `TRACE_BODY_SQL` in a
statement).

The decision cascade stamps the tombstone of a mined decision whose document left every
read with the removal's cause (`decision_cascade:<cause>`), and the tombstone of one
removed for privacy, which its purge follows, with `decision_cascade:privacy:<cause>`. A
restore and every other version drop the prefix (`carried_trace`).

memory.set_aside prefixes the trace of every version it writes, a restore included, with
`memory.set_aside:` (`set_aside_trace`). memory.move stamps it on the row it writes for a
set-aside decision, namespace.rollback on a decision version it reinstates whose
set-aside state differs from its head's, and namespace.restore and every copy op on each
set-aside decision they write, since they do not read the heads they write over
(`set_aside_marked`). So every version where a decision is set aside anew carries the
prefix, unless a build that predates it wrote the version. Two writes end that state
without it: a restore or a copy of a decision that is not set aside over a set-aside
head, and a move of one over a set-aside row its writer holds at the new key. A decision
whose read versions carry no prefix reads no state, which is what a head not set aside
reads. Every reader of the whole trace, a wire answer and a trace filter included, reads
it without the prefix (`trace_body`, `TRACE_BODY_SQL`), and every other version drops it
(`carried_trace`).

The live plane stamps each proven-query record it keeps for a cited statement with the
tag of the answer's run (`live.proven:<run tag>`, `proven_trace`), which a refusal's read
of proven queries requires. A copy of the record in another namespace and a version that
holds another text drop it (`copied_trace`): only the live plane says it kept a record.

No caller may write any of the ten prefixes (`RESERVED_TRACES`), nor the move marker
anywhere in a trace.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import NamedTuple
from urllib.parse import quote, unquote

from server.memory.domain.record_kinds import state_value

DELETE_VERSION_TRACE = "memory.delete_version:"
# Not under the delete's prefix: a build that knows only that one reads a withdrawal's
# tombstone as a trace it does not know, another remover's, never as a delete of a
# version it cannot parse.
WITHDRAW_VERSION_TRACE = "memory.withdraw_version:"
COPY_RULE_TRACE = "copy_rule:"
CORRECTION_TRACE = "correction:"
AMEND_TRACE = "amend:"
RESTORE_CARRY_TRACE = "restore-carry:"
DELETED_LABEL_TRACE = "deleted:label"
CASCADE_TRACE = "decision_cascade:"
CASCADE_PRIVACY_TRACE = "decision_cascade:privacy:"
SET_ASIDE_TRACE = "memory.set_aside:"
PROVEN_TRACE = "live.proven:"
# The prefixes no caller's `source_trace` may start with (`caller_trace`); the cascade's
# covers its privacy tombstone's.
RESERVED_TRACES = (
    DELETE_VERSION_TRACE,
    WITHDRAW_VERSION_TRACE,
    COPY_RULE_TRACE,
    CORRECTION_TRACE,
    AMEND_TRACE,
    RESTORE_CARRY_TRACE,
    DELETED_LABEL_TRACE,
    CASCADE_TRACE,
    SET_ASIDE_TRACE,
    PROVEN_TRACE,
)
MOVE_MARK = "\nmoved:"
# A row's `source_trace` as its writer stored it, in a statement: `trace_body`.
TRACE_BODY_SQL = (
    "splitByString('\\nmoved:', if(startsWith(source_trace, "
    f"'{SET_ASIDE_TRACE}'), substring(source_trace, {len(SET_ASIDE_TRACE) + 1}), "
    "source_trace))[1]"
)


def delete_version_trace(version: int, *, withdrawn: bool = False) -> str:
    """The trace of the tombstone memory.delete_version writes over `version`: a
    delete's, or a withdrawal's (`withdrawn`)."""
    return f"{WITHDRAW_VERSION_TRACE if withdrawn else DELETE_VERSION_TRACE}{int(version)}"


def removes_a_version(trace: str | None) -> bool:
    """Whether `trace` is that of a tombstone memory.delete_version wrote, as a delete or
    as a withdrawal."""
    return (trace or "").startswith((DELETE_VERSION_TRACE, WITHDRAW_VERSION_TRACE))


def delete_version_checked(trace: str | None) -> int | None:
    """The version a memory.delete_version tombstone removed, the one its call checked;
    None for any other trace, a withdrawal's included."""
    trace = trace or ""
    checked = trace.removeprefix(DELETE_VERSION_TRACE)
    return int(checked) if trace.startswith(DELETE_VERSION_TRACE) and checked.isdigit() else None


class Removed(NamedTuple):
    """The last delete that removed a row of a type: its tombstone's version and its time
    (naive UTC, to the second), which bound what was derived from rows of the type: a
    kind's records go below the version, a procedure's runs by the time."""

    version: int
    at: datetime


class ChunkRule(NamedTuple):
    """How the deletes of a key retired its memory.set chunks, a clear's none: the version
    the newest of the others checked, a memory.delete_version's, which retired only the
    removed value's chunks (None for a memory.delete's, which retired every chunk of its
    user's key), and the time (naive UTC, to the second) of the newest memory.delete
    (`whole_by`, None for none), by which every chunk of the key went whatever deleted it
    later."""

    checked: int | None
    whole_by: datetime | None


def restore_carry_trace(
    exported_at: str,
    version: int,
    checked: int | None,
    copied: int,
    types: Mapping[str, Removed],
    *,
    head_cleared: bool = False,
    chunks: ChunkRule | None = None,
    swept: Mapping[str, Removed] | None = None,
) -> str:
    """The trace of the tombstone an apply of the record exported at `exported_at` writes
    for the delete of `version`, a memory.delete_version of `checked` when given, over the
    copy's head at version `copied`, whose text it holds (0 for none), naming each type of
    the rows the deletes of the key removed with the last delete that removed one of it,
    then each kind whose records its sweeps retired with the last that did (`swept`, each
    after a `!`), and with `head_cleared` that a clear or a sweep was the first of them to
    remove that head (a `c` after its version), which kept its own type's records, and how
    they retired the key's chunks (`chunks`, `<checked>:<whole_by>` in Unix seconds, either
    empty for none; none when clears and sweeps alone removed the key). A type is any
    string (`MemoryType`): each is percent-encoded, so none holds the `@`, `/`, `,`, `:` or
    `!` the trace is read by."""
    carried = f"{int(version)}" if checked is None else f"{int(version)}:{int(checked)}"
    head = f"{int(copied)}{'c' if head_cleared else ''}"
    named = _named(types, swept or {})
    trace = f"{RESTORE_CARRY_TRACE}{exported_at}@{carried}/{head}/{named}"
    if chunks is None:
        return trace
    rule_checked = "" if chunks.checked is None else str(int(chunks.checked))
    whole_by = "" if chunks.whole_by is None else str(_unix(chunks.whole_by))
    return f"{trace}/{rule_checked}:{whole_by}"


def _named(types: Mapping[str, Removed], swept: Mapping[str, Removed]) -> str:
    """`types` as a trace names them, sorted, then `swept`, sorted, each after a `!`,
    joined by `,`: each percent-encoded, with the version and the time in Unix seconds of
    its last removal. The empty type is a type too, named by nothing before its first
    `:`."""
    named = [(t, r, "") for t, r in sorted(types.items())]
    named += [(t, r, "!") for t, r in sorted(swept.items())]
    return ",".join(f"{m}{quote(t, safe='')}:{int(r.version)}:{_unix(r.at)}" for t, r, m in named)


def _unix(at: datetime) -> int:
    return int(at.replace(tzinfo=UTC).timestamp())


class _Carried(NamedTuple):
    version: int
    checked: int | None
    copied: int
    types: dict[str, Removed]
    head_cleared: bool
    chunks: ChunkRule | None
    swept: dict[str, Removed]


def _carried_parts(trace: str | None) -> _Carried | None:
    """A `loom restore-carry` tombstone's trace as the version, the checked version (None
    for none), the copied head's version, the types of the rows the deletes removed, each
    with its last delete, how they retired the key's chunks (the optional fourth part,
    None for none), and the kinds whose records its sweeps retired, each with the last that
    did, it names; None for any other trace. An export time holds no `@` and no `/`."""
    trace = trace or ""
    if not trace.startswith(RESTORE_CARRY_TRACE):
        return None
    _, sep, carried = trace.rpartition("@")
    carried, slash, copied = carried.partition("/")
    copied, typed, named = copied.partition("/")
    named, ruled, rule = named.partition("/")
    chunks = _chunk_rule(rule) if ruled else None
    if ruled and chunks is None:
        return None
    version, colon, checked = carried.partition(":")
    head_cleared = copied.endswith("c")
    copied = copied.removesuffix("c")
    if not (sep and slash and typed and version.isdigit() and copied.isdigit()):
        return None
    if colon and not checked.isdigit():
        return None
    types: dict[str, Removed] = {}
    swept: dict[str, Removed] = {}
    for item in named.split(",") if named else ():  # none: only clears and kindless sweeps
        held = swept if item.startswith("!") else types
        name, _, last = item.removeprefix("!").partition(":")
        removed, _, at = last.partition(":")
        if not (removed.isdigit() and at.isdigit()) or unquote(name) in held:
            return None
        when = datetime.fromtimestamp(int(at), UTC).replace(tzinfo=None)
        held[unquote(name)] = Removed(int(removed), when)
    if named != _named(types, swept):
        return None  # each type as `restore_carry_trace` names it
    checks = int(checked) if colon else None
    return _Carried(int(version), checks, int(copied), types, head_cleared, chunks, swept)


def _chunk_rule(rule: str) -> ChunkRule | None:
    """A trace's `<checked>:<whole_by>` (`restore_carry_trace`), or None when it is not one:
    a rule names one of the two at least."""
    checked, colon, whole_by = rule.partition(":")
    if not colon or not all(p == "" or p.isdigit() for p in (checked, whole_by)):
        return None
    if not (checked or whole_by):
        return None
    at = datetime.fromtimestamp(int(whole_by), UTC).replace(tzinfo=None) if whole_by else None
    return ChunkRule(int(checked) if checked else None, at)


def restore_carry_delete(trace: str | None) -> tuple[int, int | None] | None:
    """The version of the delete a `loom restore-carry` tombstone carries and, for a
    memory.delete_version, the version it checked (else None); None for any other trace."""
    parts = _carried_parts(trace)
    return None if parts is None else (parts.version, parts.checked)


def restore_carry_copied(trace: str | None) -> int | None:
    """The version of the copy's head a `loom restore-carry` tombstone was written over,
    whose text it holds; None for any other trace."""
    parts = _carried_parts(trace)
    return None if parts is None else parts.copied


def restore_carry_head_cleared(trace: str | None) -> bool:
    """Whether a `loom restore-carry` tombstone names a clear as the first removal of the
    copy's head it was written over, which kept that head's own type's records; False for
    any other trace."""
    parts = _carried_parts(trace)
    return parts is not None and parts.head_cleared


def restore_carry_chunks(trace: str | None) -> ChunkRule | None:
    """How the deletes a `loom restore-carry` tombstone carries retired the key's chunks;
    None for any other trace, and for one of a key only clears and sweeps removed."""
    parts = _carried_parts(trace)
    return None if parts is None else parts.chunks


def restore_carry_removed(trace: str | None) -> dict[str, Removed] | None:
    """The types of the rows the deletes a `loom restore-carry` tombstone carries removed,
    each with the last delete that removed one of it, which bound what its carry retired;
    None for any other trace."""
    parts = _carried_parts(trace)
    return None if parts is None else parts.types


def restore_carry_swept(trace: str | None) -> dict[str, Removed]:
    """The kinds whose records the sweeps a `loom restore-carry` tombstone carries retired,
    each with the last sweep that did; none for any other trace."""
    parts = _carried_parts(trace)
    return {} if parts is None else parts.swept


# What follows the export time in the trace of a redacted version's history row an apply
# wrote (`restore_carry_redaction_trace`).
REDACTION_MARK = "@redaction/"


class CarriedRedaction(NamedTuple):
    """What a `loom restore-carry` redaction of a version a restored copy lacked kept on
    the version's history row it wrote: the record schemas the version's typed records
    are in, and the shared copies of its key the store's redaction scrubbed, by key,
    version and next shared version (0 for none)."""

    schemas: tuple[str, ...]
    shared: tuple[tuple[str, int, int], ...]


def restore_carry_redaction_trace(exported_at: str, carried: CarriedRedaction) -> str:
    """The trace of the history row an apply of the record exported at `exported_at`
    writes for a redaction of a version the copy lacked:
    `restore-carry:<export time>@redaction/<schemas>/<key>:<version>:<next>,...`, each
    schema and key percent-encoded and each list sorted and joined by `,`."""
    return f"{RESTORE_CARRY_TRACE}{exported_at}{REDACTION_MARK}{_redaction_names(carried)}"


def _redaction_names(carried: CarriedRedaction) -> str:
    schemas = ",".join(quote(s, safe="") for s in sorted(carried.schemas))
    shared = ",".join(
        f"{quote(k, safe='')}:{int(v)}:{int(n)}" for k, v, n in sorted(carried.shared)
    )
    return f"{schemas}/{shared}"


def restore_carry_redaction(trace: str | None) -> CarriedRedaction | None:
    """What a trace `restore_carry_redaction_trace` wrote names; None for any other. An
    export time holds no `@` and no `/`."""
    trace = trace or ""
    if not trace.startswith(RESTORE_CARRY_TRACE):
        return None
    _, sep, named = trace.rpartition(REDACTION_MARK)
    named_schemas, slash, named_shared = named.partition("/")
    if not (sep and slash):
        return None
    schemas = tuple(unquote(s) for s in named_schemas.split(",")) if named_schemas else ()
    shared: list[tuple[str, int, int]] = []
    for item in named_shared.split(",") if named_shared else ():
        key, _, bound = item.partition(":")
        version, _, after = bound.partition(":")
        if not (version.isdigit() and after.isdigit()):
            return None
        shared.append((unquote(key), int(version), int(after)))
    carried = CarriedRedaction(tuple(sorted(schemas)), tuple(sorted(shared)))
    if named != _redaction_names(carried):
        return None  # each name as `restore_carry_redaction_trace` writes it
    return carried


def cascade_trace(cause: str) -> str:
    """The trace of the tombstone the decision cascade writes when it retires a mined
    decision whose document was removed for `cause`."""
    return f"{CASCADE_TRACE}{cause}"


def cascade_privacy_trace(cause: str) -> str:
    """The trace of the tombstone the decision cascade writes before it purges a mined
    decision whose document was removed for privacy (`cause`)."""
    return f"{CASCADE_PRIVACY_TRACE}{cause}"


def is_cascade(trace: str | None) -> bool:
    """Whether `trace` is a decision cascade tombstone's, a privacy one included."""
    return (trace or "").startswith(CASCADE_TRACE)


def is_cascade_privacy(trace: str | None) -> bool:
    """Whether `trace` is that of a tombstone the decision cascade wrote before a purge."""
    return (trace or "").startswith(CASCADE_PRIVACY_TRACE)


def copy_rule_trace(rule_id: str, revision: int | None = None) -> str:
    """The trace of a copy that `revision` of the rule `rule_id` proposed; without a
    revision, the prefix every revision's copies share."""
    return f"{COPY_RULE_TRACE}{rule_id}@" + ("" if revision is None else str(int(revision)))


def copy_rule_of(trace: str | None) -> str:
    """The `<rule_id>@<revision>` a copy rule's run stamped as `trace`; "" for any other
    trace."""
    trace = trace_body(trace)
    return trace.removeprefix(COPY_RULE_TRACE) if trace.startswith(COPY_RULE_TRACE) else ""


def correction_trace(correction_id: str, item: str) -> str:
    """The trace of the row an accepted plan published for `item` of `correction_id`."""
    return f"{CORRECTION_TRACE}{correction_id}:{item}"


def proven_trace(run_tag: str) -> str:
    """The trace of a proven-query record the live plane kept for an answer whose run's
    tag is `run_tag`."""
    return f"{PROVEN_TRACE}{run_tag}"


def correction_of(trace: str | None) -> tuple[str, str] | None:
    """The `(correction_id, item)` an accepted plan stamped as `trace`; None for any
    other trace. A correction id holds no colon and an item's name holds none."""
    trace = trace_body(trace)
    if not trace.startswith(CORRECTION_TRACE):
        return None
    correction_id, _, item = trace.removeprefix(CORRECTION_TRACE).partition(":")
    return (correction_id, item) if correction_id and item else None


def amend_trace(trace: str) -> str:
    """The trace of the correction memory.amend writes for a caller whose trace is
    `trace`."""
    return f"{AMEND_TRACE}{trace}"


def is_amend(trace: str | None) -> bool:
    """Whether `trace` is that of a bounded correction memory.amend wrote."""
    return (trace or "").startswith(AMEND_TRACE)


def move_trace(trace: str, memory_id: str, memory_key: str) -> str:
    """`trace` with the marker naming the source row `memory_id` at `memory_key`: the
    trace memory.move stores on the row it writes at the new key."""
    source = json.dumps({"id": memory_id, "key": memory_key}, separators=(",", ":"))
    return f"{trace}{MOVE_MARK}{source}"


def set_aside_trace(trace: str) -> str:
    """`trace` behind the prefix memory.set_aside stores on every version it writes."""
    return f"{SET_ASIDE_TRACE}{trace}"


def set_aside_marked(trace: str, memory_type: str, tags: Iterable[str]) -> str:
    """`trace` on a row namespace.restore or a copy op writes from another row's columns:
    behind memory.set_aside's prefix for a set-aside decision, which the write sets aside
    where it lands unless the head it does not read is set aside too."""
    if memory_type == "decision" and state_value(memory_type, tags) == "set_aside":
        return set_aside_trace(trace)
    return trace


def trace_body(trace: str | None) -> str:
    """`trace` without memory.set_aside's prefix and a move marker: what its writer stored
    before any set-aside or move."""
    return (trace or "").removeprefix(SET_ASIDE_TRACE).partition(MOVE_MARK)[0]


def moved_from(trace: str | None) -> tuple[str, str] | None:
    """The `(memory_id, memory_key)` of the source row the trace's last move marker names;
    None for a trace with no well-formed marker."""
    trace = trace or ""
    at = trace.rfind(MOVE_MARK)
    if at < 0:
        return None
    try:
        source = json.loads(trace[at + len(MOVE_MARK) :])
    except ValueError:
        return None
    if not isinstance(source, dict):
        return None
    memory_id, key = source.get("id"), source.get("key")
    return (memory_id, key) if isinstance(memory_id, str) and isinstance(key, str) else None


def caller_trace(trace: str) -> str:
    """`trace` when a caller may store it as a `source_trace`; raises otherwise."""
    for reserved in RESERVED_TRACES:
        if trace.startswith(reserved):
            raise ValueError(f"`source_trace` may not start with {reserved!r}")
    if trace.startswith(MOVE_MARK[1:]) or MOVE_MARK in trace:
        raise ValueError(f"`source_trace` may not hold the move marker {MOVE_MARK.strip()!r}")
    return trace


def carried_trace(trace: str | None) -> str:
    """A row's `source_trace` as a new version of the row carries it: the marker stays on
    memory.delete_version's own tombstone, a withdrawal's too, `loom restore-carry`'s own
    tombstones, a delete's of a version it did not serve its caller and the decision
    cascade's on its own tombstone, memory.amend's prefix on its own correction, whose
    trace behind the prefix is carried, memory.move's marker on the version the move
    wrote, and memory.set_aside's prefix on the versions it wrote."""
    trace = trace or ""
    tombstones = (RESTORE_CARRY_TRACE, DELETED_LABEL_TRACE, CASCADE_TRACE)
    if removes_a_version(trace) or trace.startswith(tombstones):
        return ""
    return trace_body(trace.removeprefix(AMEND_TRACE))


def copied_trace(trace: str | None) -> str:
    """A row's `source_trace` as a row no rule's run and no accepted plan wrote carries
    it: a copy of the row in another namespace, a revision that holds another text, a
    restored row. None of the markers, so none of them claims the rule, the plan or the
    live plane."""
    trace = carried_trace(trace)
    return "" if trace.startswith((COPY_RULE_TRACE, CORRECTION_TRACE, PROVEN_TRACE)) else trace
