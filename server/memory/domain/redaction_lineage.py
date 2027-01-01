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
from collections.abc import Collection, Mapping, Sequence
from typing import Any, Final, NamedTuple

from server.core.hashing import sha256_value
from server.memory.domain.decision_schema import SCHEMA_NAME
from server.memory.domain.decision_statement import memory_value
from server.memory.domain.expire_reasons import ANONYMIZED_REASON
from server.memory.domain.record_kinds import row_text

REDACTED_VALUE = '"[REDACTED]"'  # a JSON string, as memory.set stores a string value
# The content hash of a memory that holds that text as its own, and of its copies: a
# redacted row keeps the hash of the text it held.
REDACTED_SHA256 = sha256_value(json.loads(REDACTED_VALUE))
# The reason a person erasure's scrub of a version of a decision it keeps stores. A caller
# of `memory.redact` may not send it (`caller_redaction_reason`), so no other redaction is
# replayed by the rule below.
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
    """`reason` when a caller of `memory.redact` may store it; raises otherwise. The
    reasons of the stated-only scrubs and the marker of an `anonymize` expiry are theirs
    alone: a version is told as one of theirs by its stored reason."""
    if reason in STATED_ONLY_REASONS:
        raise ValueError(f"`reason` may not be {reason!r}: a scrub of an erasure step stores it")
    if reason.startswith(ANONYMIZED_REASON):
        raise ValueError(
            f"`reason` may not start with {ANONYMIZED_REASON!r}: an `anonymize` expiry stamps it"
        )
    return reason


class Version(NamedTuple):
    version: int
    content_sha256: str
    actor: str = ""  # who wrote it; '' where the read takes none
    tombstoned: bool = False  # whether it deletes the key; False where the read takes none
    redacted: bool = False  # whether a redaction scrubbed it; False where the read takes none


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
    written at, its stored fields, its schema, the kind's, and the removal entries a
    reader must hold to be served it (those of every copy read)."""

    record_id: str
    first_version: int
    record_json: str
    schema: str
    reach_removed: tuple[str, ...] = ()


def records_of_versions(
    history: Sequence[Version],
    redacted: Sequence[int],
    records: Sequence[RecordStamp],
    *,
    live: int | None,
    apart_texts: Collection[str] = (),
    stated_only: bool = False,
) -> list[str]:
    """The ids of the `records` that belong to the `redacted` versions of a kind's key
    (the named version and its later copies) or to a version an earlier redaction
    scrubbed. `history` holds every version of the key and writer under the name the
    records are stored in, in any order, each with its hash, whether it deletes the key
    and whether it is redacted; `records` holds that writer's records of the key. A record
    carries no memory version or memory id, so it is paired with the version it was
    written with by its stamp and its text (`_written_with`): one call stamps the row,
    then the record, and only a live version may stamp one (a tombstone, a pin, a touch
    or an entity pass copies a head without one).

    A record goes when its version is redacted, now or before, and is not of the live
    head's run of copies (`live`, the head's version, None for none): the head and the
    versions right before it with its text, whose record stays when a redaction names an
    older version of the run. A version no redaction scrubbed keeps its record, whatever
    text the record states. A record that could be either of two versions' (one before
    its stamp and a later one with the same text) goes only when both are scrubbed and
    neither is of the head's run. A version stored under the key's other name is never
    paired with a record, and a record whose text no live version of `history` holds is
    paired with none: a previous build wrote it beside a version stored apart, so a
    redaction of the versions here keeps it. A record an erasure scrubbed states its texts
    no more and is paired by its stamp, the stamp it was first written at, which the
    erasure's rewrite keeps; it goes only with a call that redacts its version, and a
    removal an earlier redaction left pending for it waits for such a call. One redacted
    now under the other name names its text in `apart_texts`, and a record that states it
    and no text of `history` goes with it. With `stated_only` a record goes only when it
    also states a redacted version's text: a person erasure judged each record by its own
    texts. The ids come back in the order of `records`, each once."""
    seen: dict[int, str] = {}
    gone: dict[int, bool] = {}
    now = set(redacted)
    scrubbed = set(now)
    for v in history:
        seen.setdefault(v.version, v.content_sha256)
        gone.setdefault(v.version, v.tombstoned)
        if v.redacted:
            scrubbed.add(v.version)
    ordered = sorted(seen)
    texts = set(seen.values())
    apart = set(apart_texts)
    hashes = {seen[v] for v in scrubbed if is_content_hash(seen.get(v, ""))} | apart
    marks = [v for v in ordered if not gone[v]]
    run: set[int] = set()
    if live is not None:
        start = _run_start(ordered, seen, live)
        run = {v for v in ordered if v >= start}
    out: list[str] = []
    for r in records:
        stated = statement_hashes(r.record_json, r.schema)
        if stated_only and not stated & hashes:
            continue
        if stated & apart and not stated & texts:
            goes = True
        else:
            # An erasure emptied a scrubbed record's texts and kept it: it is paired by its
            # stamp alone, and with no version an earlier redaction scrubbed, the erasure's
            # own among them.
            kept = _scrubbed(r.record_json)
            written = _written_with(marks, seen, r.first_version, set() if kept else stated)
            named = now if kept else scrubbed
            goes = bool(written) and all(v in named and v not in run for v in written)
        if goes and r.record_id not in out:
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
) -> tuple[int, ...]:
    """The versions a record first stamped at `stamp` and stating `stated` could have been
    written with, of the live versions `marks` (ascending): the newest at or before the
    stamp holding a stated text, or a text no content hash names, and, when a live
    version of other text lies between it and the stamp and a later version holds a
    stated text, that later version too: the record may have landed late, after another
    call's row, or its row may have been stamped above it on a faster clock. With none
    before it, the earliest after it holding one. Empty for a record whose text none of
    them holds: it was written beside a version stored under the key's other name, and
    goes only with a redaction of that version (`apart_texts`). A record that states no
    text goes with the newest version at or before the stamp, empty with none."""
    at = bisect_right(marks, stamp)
    if not stated:
        return (marks[at - 1],) if at else ()
    later = next((v for v in marks[at:] if hashes[v] in stated), None)
    for i in range(at - 1, -1, -1):
        if hashes[marks[i]] in stated or not is_content_hash(hashes[marks[i]]):
            if later is not None and i < at - 1:
                return (marks[i], later)
            return (marks[i],)
    return (later,) if later is not None else ()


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


def _scrubbed(record_json: str) -> bool:
    """Whether a record's fields are marked `scrubbed`: an erasure emptied its texts."""
    try:
        fields: Any = json.loads(record_json or "{}")
    except ValueError:
        return False
    return isinstance(fields, dict) and fields.get("scrubbed") is True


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


def same_text(sha: str, other: str) -> bool:
    """Whether two versions hold the same text: their content hashes are equal and real.
    A version stored without a content hash names no text, so two that hold the same
    placeholder for one are not the same text."""
    return is_content_hash(sha) and sha == other


# Where a writer's operands are stored: (agent, user_id, session_id, memory_key).
OperandKey = tuple[str, str, str, str]


def operands_gone(
    stamped: Mapping[OperandKey, Collection[str]], heads: Mapping[OperandKey, str]
) -> list[tuple[str, str, str, str, str]]:
    """The operands a redaction of each stamped version would delete, as (agent, user_id,
    session_id, memory_key, content hash) with the empty string for the operands stored
    with no hash. `stamped` holds, for each key, the content hashes of its redacted
    versions, and `heads` the content hash of each key's live head that is not redacted;
    a key with no such head is absent. Each redacted text the head does not hold
    (`same_text`) takes the key's operands stored with no hash and, when the version
    names a text (`is_content_hash`), those stated beside it. A text the head still holds
    keeps its operands, and a key whose every redacted text is the head's loses none.
    Sorted, each once."""
    gone: set[tuple[str, str, str, str, str]] = set()
    for key, hashes in stamped.items():
        head = heads.get(key, "")
        for sha in hashes:
            if same_text(sha, head):
                continue
            gone.add((*key, ""))
            if is_content_hash(sha):
                gone.add((*key, sha))
    return sorted(gone)
