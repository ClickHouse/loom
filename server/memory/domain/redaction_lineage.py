"""Which later versions of a memory's key a redaction scrubs with the one it names.

A copy writer (an entity pass, a lock, a touch), a delete and a restore each copy the
head they read, so the text of the redacted version lives on in the versions after it
until the key holds other text (a restatement of the same value is a copy too). Those
copies are scrubbed with it, so neither the history nor a restore of a deleted key
brings the text back. The key's live head is the memory's present and is left alone, as
the redacted version would be.

A version of a kind's key (a decision, requirement, hypothesis or experiment) has one
more copy: the typed record its record op writes from the same fields, under the same
key and writer. A record carries no memory version, so `records_of_versions` names the
records of the redacted versions by their stamps and their text.
"""

from __future__ import annotations

import json
from bisect import bisect_right
from collections.abc import Collection, Sequence
from typing import Any, Final, NamedTuple

from server.core.hashing import sha256_value
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.record_kinds import row_text

REDACTED_VALUE = '"[REDACTED]"'  # a JSON string, as memory.set stores a string value
# The reason a person erasure's scrub of a version of a decision it keeps stores.
ERASURE_SCRUB_REASON: Final = "person erasure"
# The reason the decision cascade's scrub of a version stores when a removal of one of the
# decision's sources purges that version and keeps others.
SOURCE_REMOVAL_SCRUB_REASON: Final = "source removal"
# The reasons of the scrubs that judged each record of a decision by its own texts: their
# replay after a restore purges only the records stating the version's text (`stated_only`
# in `records_of_versions`), as the scrub did. A caller of `memory.redact` may send none
# of them (`caller_redaction_reason`); a caller's redaction stored with one by an earlier
# build, whose `memory.redact` took them, is replayed by that rule too.
STATED_ONLY_REASONS: Final = (ERASURE_SCRUB_REASON, SOURCE_REMOVAL_SCRUB_REASON)


def caller_redaction_reason(reason: str) -> str:
    """`reason` when a caller of `memory.redact` may store it; raises otherwise."""
    if reason in STATED_ONLY_REASONS:
        raise ValueError(f"`reason` may not be {reason!r}: a scrub of an erasure step stores it")
    return reason


class Version(NamedTuple):
    version: int
    content_sha256: str
    actor: str = ""  # who wrote it; '' where the read takes none
    tombstoned: bool = False  # whether it deletes the key; False where the read takes none


def later_copies(history: Sequence[Version], version: int, *, live: int | None) -> list[int]:
    """The versions right after `version` that carry its text, stopping at the first with
    other text and at the live head (`live`, None for none). A copy already redacted is
    named again, so a retry reaches every store a failed call left. `history` holds the
    key's versions from `version` on, ascending; a version read twice counts once."""
    seen: dict[int, Version] = {}
    for v in history:
        seen.setdefault(v.version, v)
    ordered = list(seen.values())
    if (
        not ordered
        or ordered[0].version != version
        or not is_content_hash(ordered[0].content_sha256)
    ):
        return []  # a row with no hash names no text to follow
    copies: list[int] = []
    for v in ordered[1:]:
        if live is not None and v.version >= live:
            break  # the live head, or a copy of it written since
        if v.content_sha256 != ordered[0].content_sha256:
            break  # other text
        copies.append(v.version)
    return copies


class RecordStamp(NamedTuple):
    """A kind's record of a key and writer: its id, the first version stamp it was
    written at, its stored fields and its schema, the kind's."""

    record_id: str
    first_version: int
    record_json: str
    schema: str


def records_of_versions(
    history: Sequence[Version],
    redacted: Sequence[int],
    records: Sequence[RecordStamp],
    *,
    live: int | None,
    apart: Collection[int] = (),
    moves_in: bool = False,
    stated_only: bool = False,
) -> list[str]:
    """The ids of the `records` that belong to the `redacted` versions of a kind's key
    (the named version and its later copies). `history` holds every version of the key
    and writer, in any order, each with its hash and whether it deletes the key, and
    `records` that writer's records of the key. A record carries no memory version or
    memory id, so it is paired with the version it was written with by its stamp and its
    text (`_written_with`): one call stamps the row, then the record, and only a live
    version may stamp one, under either name (a tombstone, a pin, a touch or an entity
    pass copies a head without one).

    A record goes when the version it was written with is redacted and is not of the
    live head's run of copies (`live`, the head's version, None for none). A version the
    redaction leaves in place keeps its record, whatever text the record states, so the
    purge does not depend on a version the caller is not served. A record that could be
    either a redacted version's or that of a later version with the same text, a late
    record after a copy under the other name for one, goes with the later version, so it
    stays unless that version is redacted too. The head's run is the head and the
    versions right before it under its own name with its text: its record is one written
    with a version of that run, and stays when the redaction names an older version of
    the run. The versions of `history` under the key's other name (`apart`) neither
    extend nor break that run, with one exception for a head stored under the target
    (`moves_in`): a live version of its run holding the text of the shadow's live
    version right before it is that version's copy, as a declassification or a
    disclosure moves a row out of the shadow, so the shadow's run up to it is the head's
    too. With `stated_only` a record goes only when it also states a redacted version's
    text: a person erasure judged each record by its own texts. The ids come back in the
    order of `records`, each once."""
    seen: dict[int, str] = {}
    gone: dict[int, bool] = {}
    for v in history:
        seen.setdefault(v.version, v.content_sha256)
        gone.setdefault(v.version, v.tombstoned)
    ordered = sorted(seen)
    named = set(redacted)
    hashes = {seen[v] for v in named if is_content_hash(seen.get(v, ""))}
    marks = [v for v in ordered if not gone[v]]
    run = _head_run(ordered, seen, gone, live, set(apart), moves_in=moves_in)
    out: list[str] = []
    for r in records:
        stated = statement_hashes(r.record_json, r.schema)
        if stated_only and not stated & hashes:
            continue
        version = _written_with(marks, seen, r.first_version, stated)
        if version in named and version not in run and r.record_id not in out:
            out.append(r.record_id)
    return out


def versions_of_records(
    history: Sequence[Version], records: Sequence[RecordStamp]
) -> dict[str, tuple[int, ...]]:
    """The memory versions of a kind's key and writer that hold each record's text: every
    version whose content hash is the record's statement (a pin, a touch or a delete
    copies the head's text), and the version a record was written with, when no record's
    statement is that version's text (the first record stamped at or after it and before
    the key's next version; one call stamps the row, then the record, so a record
    stamped later in the span, a version written apart from its row, has none by this
    rule). A version holding a record's text goes to every record that states that text,
    and never by its stamp to another record: a copy belongs to the records whose
    statement it holds, not to a record stamped after it. Each record's versions ascend;
    a record that holds none maps to ()."""
    seen: dict[int, str] = {}
    for held in history:
        seen.setdefault(held.version, held.content_sha256)
    ordered = sorted(seen)
    by_hash: dict[str, list[int]] = {}
    for v in ordered:
        if is_content_hash(seen[v]):
            by_hash.setdefault(seen[v], []).append(v)
    stated = {r.record_id: statement_hashes(r.record_json, r.schema) for r in records}
    claimed = set().union(*stated.values())
    # Each version no record states goes to its first record: the earliest stamped in
    # its span.
    first: dict[int, RecordStamp] = {}
    for r in records:
        at = bisect_right(ordered, r.first_version) - 1
        if at < 0 or seen[ordered[at]] in claimed:
            continue
        if ordered[at] not in first or r.first_version < first[ordered[at]].first_version:
            first[ordered[at]] = r
    out: dict[str, set[int]] = {r.record_id: set() for r in records}
    for v, r in first.items():
        out[r.record_id].add(v)
    for r in records:
        for h in stated[r.record_id]:
            out[r.record_id].update(by_hash.get(h, ()))
    return {rid: tuple(sorted(vs)) for rid, vs in out.items()}


def _written_with(
    marks: Sequence[int], hashes: dict[int, str], stamp: int, stated: set[str]
) -> int | None:
    """The version a record first stamped at `stamp` and stating `stated` was written with,
    of the live versions `marks` (ascending): the newest at or before the stamp holding a
    stated text, or a text no content hash names; else the earliest after it holding one,
    a row stamped above its record on a faster clock; else the newest at or before the
    stamp. None when no live version precedes a record whose text none holds."""
    at = bisect_right(marks, stamp)
    if stated:
        for v in reversed(marks[:at]):
            if hashes[v] in stated or not is_content_hash(hashes[v]):
                return v
        for v in marks[at:]:
            if hashes[v] in stated:
                return v
    return marks[at - 1] if at else None


def _head_run(
    ordered: Sequence[int],
    hashes: dict[int, str],
    gone: dict[int, bool],
    live: int | None,
    apart: set[int],
    *,
    moves_in: bool,
) -> set[int]:
    """The live head's run of copies (`records_of_versions`): its versions under the head's
    name from `_run_start` on and, with `moves_in`, the run under the other name up to each
    live version there a version of the run copies."""
    if live is None:
        return set()
    own = [v for v in ordered if v not in apart]
    run = {v for v in own if v >= _run_start(own, hashes, live)}
    if not moves_in:
        return run
    other = [v for v in ordered if v in apart]
    for v in sorted(run):
        before = [s for s in other if s < v]
        if (
            not gone[v]
            and before
            and not gone[before[-1]]
            and is_content_hash(hashes[v])
            and hashes[before[-1]] == hashes[v]
        ):
            run |= {s for s in before if s >= _run_start(other, hashes, before[-1])}
    return run


def _run_start(ordered: Sequence[int], hashes: dict[int, str], live: int) -> int:
    """The first version of the unbroken run of copies ending at `live` in `ordered`: its
    own when the version before it holds other text, or it has no content hash."""
    start = live
    if is_content_hash(hashes.get(live, "")):
        for v in reversed([s for s in ordered if s < live]):
            if hashes[v] != hashes[live]:
                break
            start = v
    return start


def statement_hashes(record_json: str, schema: str) -> set[str]:
    """The content hashes a row of the `schema` kind written from the record's fields can
    carry, hashed as `memory.set` hashes a value: a decision's statement as decided and as
    proposed (the stage is on the row's tag, not the record), another kind's `row_text`.
    Empty for a record that is not a JSON object."""
    try:
        fields: Any = json.loads(record_json or "{}")
    except ValueError:
        return set()
    if not isinstance(fields, dict):
        return set()
    if schema == SCHEMA_NAME:
        return {sha256_value(memory_value(fields, proposed=p)) for p in (False, True)}
    return {sha256_value(row_text(schema, fields))}


def is_content_hash(value: str) -> bool:
    """A real content hash, not the placeholder of a row written before hashes."""
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)
