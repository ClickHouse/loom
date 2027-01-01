"""An erasure receipt: the codes of one whose counts include a mirror, one without a
count for a reader its counts could tell of a row they cannot read (`counts_withheld`),
the record of every store its saga reached (`copies_reached`), kept in the ledger row's
`detail`, and the reach of a person receipt. Also the person hashes a user saga pins in
that `detail` (`pin_detail`, `pinned_person_hashes`)."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from server.core.datetimes import to_naive_utc_second
from server.core.naming import is_reserved_name
from server.erasure.domain.failure_reason import uncounted_reason

# A stale unmarked writer cannot supersede a receipt that already counted mirrors.
MIRROR_VERSION_BIT = 1 << 63
# A person saga's `detail` key: each step that recorded the copies it leaves outside its
# reach (`loom.speaker_outside_rows`), with the rows it recorded, set once its records are
# in. A step run by a build without the table records none and sets nothing.
OUTSIDE_RECORDED = "outside_recorded"

# The keys a receipt names beside the census's: the noncurrent versions a versioned
# document bucket keeps of the erased originals, the server's process caches, and the
# mirrors of the erased namespaces.
NONCURRENT_RESIDUE: Final = "objects.noncurrent_versions"
PROCESS_CACHES: Final = "process_caches"
MIRRORS: Final = "mirrors"
# The keys of the record in the ledger row's `detail` JSON: the stores, and the terminal
# time of the run that wrote them, which a reader matches against the row's `completed_at`
# (a run of another build may have ended the saga since, leaving the record as it was).
COPIES_REACHED: Final = "copies_reached"
REACHED_AT: Final = "copies_reached_at"
# not a setting: a store applies an expired lifecycle rule within a day of the expiry
ASYNC_LIFECYCLE_S: Final = 86_400
# Why a store is counted as it is (`CopyReached.note`): '' for a plain count;
# `noncurrent_days`, written `noncurrent_days:<n>`, for noncurrent versions a rule of n
# days expires; `no_noncurrent_expiry` when no rule expires them; `not_versioned` for a
# bucket where a delete is final; `lifecycle_unreadable` when the bucket refused its rules;
# `keys_not_listed` when they were not counted (a user scope, whose deleted keys cannot be
# listed again, or a run that stopped before its census); `ttl` for copies that expire by
# time; `codes_only` for mirrors, whose receipts are codes only. The CLI and the dashboard
# put each but '' in words.
REACH_NOTES: Final = (
    "",
    "noncurrent_days",
    "no_noncurrent_expiry",
    "not_versioned",
    "lifecycle_unreadable",
    "keys_not_listed",
    "ttl",
    "codes_only",
)


# The scopes whose receipt keeps its counts: a speaker's for every reader, since its counts
# are its own rule's, and a namespace's, a namespace list's or a user's for a caller with
# no principal alone (auth off, the CLI, a worker), whom no row is hidden from. Each census
# of those three counts the org's idempotency rows, of every caller, and its
# instance-transfer rows, which a platform admin alone reads, and its steps delete the
# derived shadow's rows of every label set, other namespaces' rows that quote or link the
# scope's, and a user's rows in namespaces an org admin's read hides. Any other scope's
# counts, a session's or those of a scope this build does not name, go to no reader.
COUNTED_SCOPES: Final = frozenset({"speaker"})
UNSIGNED_COUNTED_SCOPES: Final = frozenset({"namespace", "namespace_list", "user_id"})


def counts_withheld(scope_type: str, *, caller: bool) -> bool:
    """Whether a receipt of `scope_type` is answered without its counts (`uncounted`):
    `caller` says the request has a principal. Decided by the scope and the caller alone,
    before any count is read; a scope neither set names withholds."""
    if scope_type in COUNTED_SCOPES:
        return False
    return caller or scope_type not in UNSIGNED_COUNTED_SCOPES


# The copies of a person's words Loom holds no record of, which a person erasure's receipt
# names as left: the raw copies a table source's owner keeps, the chat app's answers already
# posted, conversations held in a browser's assistant, and results callers kept.
HELD_OUTSIDE: Final = (
    "owner_raw_copy",
    "chat_app_answers",
    "ask_ai_browser_conversations",
    "caller_kept_results",
)


@dataclass(frozen=True, slots=True)
class CopyReached:
    """One store an erasure's saga reached, with what it left there, and why it is
    counted as it is (`note`, one of `REACH_NOTES`)."""

    store: str  # a census key, or NONCURRENT_RESIDUE, PROCESS_CACHES or MIRRORS
    residue: int | None  # rows or objects left; None when not counted (`note` says why)
    # What the owning step removed in this run, when it owns this store alone.
    rows: int | None = None
    step: str = ""  # the saga step that owns the store; '' when none does
    gone_by: datetime | None = None  # UTC: a copy that expires by itself is gone by then
    note: str = ""


@dataclass(frozen=True, slots=True)
class BucketReach:
    """What the document bucket does with an erased original."""

    versioned: bool  # versioning Enabled or Suspended: a delete leaves a noncurrent version
    days: int | None  # the NoncurrentDays of the rule covering the prefix; None: no such rule
    readable: bool  # its versioning and lifecycle were both read


def receipt_version(at_ns: int, *, mirror_marked: bool) -> int:
    """Marked receipts supersede every unmarked version; time orders each group."""
    return at_ns | (MIRROR_VERSION_BIT if mirror_marked else 0)


def noncurrent_bound(completed_at: datetime, days: int) -> datetime:
    """When a version made noncurrent at `completed_at` is gone at the latest: a store
    expires it `days` later counted to the next midnight UTC, and applies the expiry
    within ASYNC_LIFECYCLE_S. At most (days + 2) days after `completed_at`."""
    start = completed_at + timedelta(days=days)
    midnight = start.replace(hour=0, minute=0, second=0, microsecond=0)
    if midnight < start:
        midnight += timedelta(days=1)
    return midnight + timedelta(seconds=ASYNC_LIFECYCLE_S)


def copies_reached(
    census: Mapping[str, int],
    steps: Sequence[tuple[str, int]],
    owners: Mapping[str, Sequence[str]],
    *,
    completed_at: datetime,
    bucket: BucketReach | None,
    cache_ttl_s: float,
    mirrors: int,
) -> tuple[CopyReached, ...]:
    """One record for each key of the receipt's `census`, in key order, with the step
    that owns it (`owners`: step -> its census keys) and, when that step owns this key
    alone, the rows it removed in this run (`steps`); then the document bucket's
    noncurrent versions when the census has no such key and a bucket is configured
    (`bucket` not None); then the process caches, gone `cache_ttl_s` after
    `completed_at`; then the `mirrors` mirror namespaces, when there are any."""
    owner_of = {key: step for step, keys in owners.items() for key in keys}
    rows_of = dict(steps)
    out: list[CopyReached] = []
    for key in sorted(census):
        step = owner_of.get(key, "")
        sole = bool(step) and len(owners[step]) == 1
        if key == NONCURRENT_RESIDUE and bucket is not None:
            out.append(_noncurrent(census[key], bucket, completed_at))
        else:
            out.append(CopyReached(key, census[key], rows_of.get(step) if sole else None, step))
    if bucket is not None and NONCURRENT_RESIDUE not in census:
        out.append(_noncurrent(None, bucket, completed_at))
    gone = completed_at + timedelta(seconds=cache_ttl_s)
    out.append(CopyReached(PROCESS_CACHES, 0, gone_by=gone, note="ttl"))
    if mirrors:
        out.append(CopyReached(MIRRORS, 0, rows=mirrors, note="codes_only"))
    return tuple(out)


def _noncurrent(left: int | None, bucket: BucketReach, completed_at: datetime) -> CopyReached:
    """The noncurrent versions' record: `left` counted (a namespace scope), or None for a
    scope whose deleted keys cannot be listed again."""
    if not bucket.readable:
        return CopyReached(NONCURRENT_RESIDUE, left, note="lifecycle_unreadable")
    if not bucket.versioned:
        return CopyReached(NONCURRENT_RESIDUE, 0, note="not_versioned")
    if bucket.days is not None:
        return CopyReached(
            NONCURRENT_RESIDUE,
            left,
            gone_by=noncurrent_bound(completed_at, bucket.days),
            note=f"noncurrent_days:{bucket.days}",
        )
    return CopyReached(
        NONCURRENT_RESIDUE,
        left,
        note="no_noncurrent_expiry" if left is not None else "keys_not_listed",
    )


def reach_entry(record: CopyReached) -> dict[str, Any]:
    """A record as the receipt stores it: `gone_by` as ISO-8601 UTC with a `Z`."""
    entry = asdict(record)
    if record.gone_by is not None:
        entry["gone_by"] = (
            record.gone_by.replace(tzinfo=None).isoformat(timespec="milliseconds") + "Z"
        )
    return entry


def reached_stamp(ended_at: datetime) -> str:
    """The terminal time a record is stamped with: whole seconds, as the ledger's
    `completed_at` column keeps it, ISO-8601 UTC with a `Z`."""
    return to_naive_utc_second(ended_at).isoformat() + "Z"


def with_reach(detail: str, reach: Sequence[CopyReached] | None, ended_at: datetime) -> str:
    """The ledger row's `detail` with `reach` as its `copies_reached`, stamped with the
    run's terminal time `ended_at`, or with none when `reach` is None (no complete
    census). Every other key is kept: a speaker saga's counts and times are read from it.
    A `detail` that is no JSON object is returned as it is."""
    parsed = _object(detail)
    if parsed is None:
        return detail
    if reach is None:
        parsed.pop(COPIES_REACHED, None)
        parsed.pop(REACHED_AT, None)
    else:
        parsed[COPIES_REACHED] = [reach_entry(r) for r in reach]
        parsed[REACHED_AT] = reached_stamp(ended_at)
    return _dumped(parsed)


def restamped(detail: str, last_ended_at: datetime | None, ended_at: datetime) -> str:
    """`detail` with its record restamped to `ended_at`: the terminal row of an abandoned
    saga keeps its last run's record under the time it was abandoned, when the record is
    stamped with that run's end, `last_ended_at`. A record of an earlier run (one a build
    N-1 run kept as it read it) is dropped. A `detail` with no record is returned as it is."""
    parsed = _object(detail)
    if parsed is None or COPIES_REACHED not in parsed:
        return detail
    if last_ended_at is not None and parsed.get(REACHED_AT) == reached_stamp(last_ended_at):
        parsed[REACHED_AT] = reached_stamp(ended_at)
    else:
        del parsed[COPIES_REACHED]
        parsed.pop(REACHED_AT, None)
    return _dumped(parsed)


def with_key(detail: str, key: str, value: object) -> str:
    """The ledger row's `detail` with `key` set to `value` and every other key kept. A
    `detail` that is no JSON object is returned as it is."""
    parsed = _object(detail)
    return detail if parsed is None else _dumped({**parsed, key: value})


def key_of(detail: str, key: str) -> Any:
    """The value of `key` in the ledger row's `detail`; None when it holds none or is no
    JSON object."""
    parsed = _object(detail)
    return None if parsed is None else parsed.get(key)


# The keys of a user saga's ledger row `detail` that pin the person hashes of the user's
# verified emails, the hashes of the user's spellings, of those the hashes of the
# addresses the alias steps take as the user's, and the hashes of the spellings that name
# the user in an entry another caller typed (`saga_steps.pin_person_hashes`).
PINNED_PERSON_HASHES: Final = "person_hashes"
PINNED_SPELLING_HASHES: Final = "spelling_hashes"
PINNED_ADDRESS_HASHES: Final = "address_hashes"
PINNED_NAMING_HASHES: Final = "naming_hashes"


def pin_detail(
    hashes: Sequence[str] | None,
    detail: str = "",
    *,
    spelling_hashes: Sequence[str] | None = None,
    address_hashes: Sequence[str] | None = None,
    naming_hashes: Sequence[str] | None = None,
) -> str:
    """The ledger row `detail` of a user saga that pins `hashes`, `spelling_hashes`,
    `address_hashes` and `naming_hashes`, with every other key of `detail` kept
    (`with_key`), such as a run's record of the copies it reached; each None pins nothing,
    and `detail` stays as it is for one that is no JSON object."""
    pins = (
        (PINNED_PERSON_HASHES, hashes),
        (PINNED_SPELLING_HASHES, spelling_hashes),
        (PINNED_ADDRESS_HASHES, address_hashes),
        (PINNED_NAMING_HASHES, naming_hashes),
    )
    for key, pinned in pins:
        if pinned is not None:
            detail = with_key(detail, key, list(pinned))
    return detail


def pinned_person_hashes(row: Mapping[str, Any]) -> list[str] | None:
    """The person hashes a user saga's ledger row pins in its `detail`; None while it
    pins none, as a row an older build wrote."""
    return _pinned(row, PINNED_PERSON_HASHES)


def pinned_spelling_hashes(row: Mapping[str, Any]) -> list[str] | None:
    """The hashes of the user's spellings a user saga's ledger row pins in its `detail`;
    None while it pins none, as a row an older build wrote."""
    return _pinned(row, PINNED_SPELLING_HASHES)


def pinned_address_hashes(row: Mapping[str, Any]) -> list[str] | None:
    """The hashes of the addresses among them that the alias steps take as the user's, as a
    user saga's ledger row pins them; None while it pins none."""
    return _pinned(row, PINNED_ADDRESS_HASHES)


def pinned_naming_hashes(row: Mapping[str, Any]) -> list[str] | None:
    """The hashes of the spellings that name the user and nobody else in an entry another
    caller typed (`saga_steps.naming_spellings`), as a user saga's ledger row pins them;
    None while it pins none."""
    return _pinned(row, PINNED_NAMING_HASHES)


def _pinned(row: Mapping[str, Any], key: str) -> list[str] | None:
    hashes = key_of(str(row.get("detail") or ""), key)
    return [str(h) for h in hashes] if isinstance(hashes, list) else None


def _object(detail: str) -> dict[str, Any] | None:
    """The ledger row's `detail` decoded, {} for none; None for one that is no JSON object,
    which a writer keeps as it is."""
    try:
        parsed = json.loads(detail) if detail else {}
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _dumped(parsed: Mapping[str, Any]) -> str:
    return json.dumps(parsed, sort_keys=True, separators=(",", ":")) if parsed else ""


# What a compliance admin reads for each key that is not a table's name.
STORE_LABELS: Final[Mapping[str, str]] = {
    "objects.document_originals": "Document files",
    "objects.code_scip_parts": "Code index upload files",
    NONCURRENT_RESIDUE: "Earlier versions of document files",
    "provider_rebuild_copies": "Embedding rebuild copies",
    PROCESS_CACHES: "Server caches",
    MIRRORS: "Access mirrors",
    "loom.code_gh_items": "Code host issues and pull requests",
    "loom.read_receipts_private": "Private read receipts",
}
# The words a table's name abbreviates, spelled out in its label.
_WORDS: Final[Mapping[str, str]] = {
    "doc": "document",
    "freq": "frequencies",
    "ids": "IDs",
    "llm": "LLM",
    "mcp": "MCP",
    "pr": "pull request",
    "scip": "index upload",
    "stats": "statistics",
}
# A key that names a table's rows of one kind: its prefix and the words after the table.
_PREFIX_LABELS: Final = (
    ("copy:", "migration copy"),
    ("versions:", "earlier versions"),
    ("decisions:", "purged decisions"),
    ("notes:", "rule notes"),
    ("events:", "event rows"),
    ("verified_by:", "verifier attestations"),
    ("locked_by:", "lock holders"),
    ("actor:", "writers of others' memories"),
    ("source_trace:", "conflict resolvers"),
    ("label_reached:", "rows the erased label reaches"),
)


def store_label(key: str) -> str:
    """The words for a receipt's store key: `STORE_LABELS`, else a table's name made
    readable (`loom.knowledge_chunks` reads "Knowledge chunks", `loom.code_pr_history`
    "Code pull request history", a Postgres table's gets " (live memory store)"), and a
    key of one kind of a table's rows names the kind, after a comma when the table's words
    already end in parentheses."""
    if key in STORE_LABELS:
        return STORE_LABELS[key]
    for prefix, kind in _PREFIX_LABELS:
        if key.startswith(prefix):
            table = store_label(key.removeprefix(prefix))
            return f"{table}, {kind}" if table.endswith(")") else f"{table} ({kind})"
    postgres = key.startswith("pg:")
    name = key.removeprefix("pg:").removeprefix("loom.")
    words = " ".join(_WORDS.get(w, w) for w in name.split("_") if w)
    label = words[:1].upper() + words[1:] if words else key
    return f"{label} (live memory store)" if postgres else label


def codes_only(receipt: dict[str, Any]) -> dict[str, Any]:
    """Hide the whole receipt: subtracting a named namespace's counts reveals its mirror."""
    result = dict(receipt)
    for name, value in {
        "residue_count": 0,
        "residue": {},
        "census": None,
        "verified_at": None,
        "storage_clear_at": None,
        "keys_retired": None,
    }.items():
        if name in result:
            result[name] = value
    # The stores reached too: the mirrors record counts the mirrors.
    for name in (
        "steps",
        "steps_completed",
        "completed_steps",
        "previously_completed",
        COPIES_REACHED,
        "reach_extra",
    ):
        if name in result:
            result[name] = []
    for name in ("current_step", "steps_completed_count"):
        if name in result:
            result[name] = 0
    for name in ("failure_reason", "error", "last_error"):
        if result.get(name):
            result[name] = "ERASURE_FAILED"
    # A source's count of copies would count the mirror's.
    if result.get("owner_notices"):
        result["owner_notices"] = [{**n, "documents": None} for n in result["owner_notices"]]
    if "counts_withheld" in result:
        result["counts_withheld"] = True
    return result


def uncounted(receipt: dict[str, Any]) -> dict[str, Any]:
    """A receipt, an answer or an audit subject, as a reader its counts are withheld from
    gets it (`counts_withheld`): its state, steps, times and codes without a count. No
    residue, census, step's rows or reversal, no rows a label reach plan left outside, no
    source's copies, no held documents (`held_skipped` None, each `waiting_on_holds`
    entry's `documents` 0, its hold kept), each store reached (`copies_reached`, an audit row's
    `reach_extra`) without its rows or residue, and a residue failure without its counts;
    `counts_withheld` says so where the answer carries it. The ledger row keeps the counts
    for the recovery worker and the host's commands."""
    result = dict(receipt)
    for name, value in {
        "residue_count": 0,
        "residue": {},
        "census": None,
        "reversals_count": 0,
        "derived_outside_scope": None,
        "held_skipped": None,
        "counts_withheld": True,
    }.items():
        if name in result:
            result[name] = value
    if isinstance(result.get("steps"), list):
        result["steps"] = [{**s, "rows_affected": 0} for s in result["steps"]]
    # The stores reached keep their names, steps, notes and times, which no row sets.
    for name in (COPIES_REACHED, "reach_extra"):
        if isinstance(result.get(name), list):
            result[name] = [{**e, "residue": None, "rows": None} for e in result[name]]
    if isinstance(result.get("owner_notices"), list):
        result["owner_notices"] = [{**n, "documents": None} for n in result["owner_notices"]]
    # The holds that keep documents, without how many: a hold keeps a shadow's too.
    if isinstance(result.get("waiting_on_holds"), list):
        result["waiting_on_holds"] = [{**w, "documents": 0} for w in result["waiting_on_holds"]]
    for name in ("failure_reason", "error", "last_error"):
        if isinstance(result.get(name), str):
            result[name] = uncounted_reason(result[name])
    return result


def audit_subject(row: Mapping[str, Any], subject: dict[str, Any]) -> dict[str, Any]:
    """An audit row as the saga writes it: a mirror's with its codes alone (`codes_only`),
    since the row outlives the mirror, and a row of a scope whose counts go to no reader
    (`counts_withheld` without a principal: a session's) without a count (`uncounted`).
    Any other is written whole, the copy of the receipt that outlives the ledger row, and
    cut as each caller reads it (`failure_reason.caller_audit_subject`), the rows written
    before this rule too."""
    if row.get("mirror_marked"):
        return codes_only(subject)
    scope_type = str(row.get("scope_type") or "")
    return uncounted(subject) if counts_withheld(scope_type, caller=False) else subject


def reached_namespaces(
    scope: Iterable[str], reached: Iterable[str], shows: Callable[[str], bool]
) -> list[str]:
    """A person receipt's namespaces reached: those its scope names, and each past them
    where it erased or scrubbed a decision or derived row that `shows` (the reader's view)
    admits, never a mirror's or a code store's name."""
    past = {ns for ns in reached if not is_reserved_name(ns) and shows(ns)}
    return sorted(set(scope) | past)


def note_outside_recorded(detail: dict[str, Any], step: str, rows: int) -> None:
    """Set the rows `step` recorded as left outside a person saga's reach in its
    `detail`, at least those an earlier run noted: the saga's items, which a step counts
    them from, expire with their table's TTL."""
    recorded = _outside_recorded(detail)
    recorded[step] = max(recorded.get(step, 0), rows)
    detail[OUTSIDE_RECORDED] = dict(sorted(recorded.items()))


def _outside_recorded(detail: Mapping[str, Any]) -> dict[str, int]:
    steps = detail.get(OUTSIDE_RECORDED)
    if not isinstance(steps, dict):
        return {}
    return {str(step): int(n) for step, n in steps.items() if isinstance(n, int)}


def outside_left(detail: Mapping[str, Any]) -> int | None:
    """The decisions and derived rows a person erasure found outside its reach and left,
    each recorded so a later preview lists it: the rows its steps recorded
    (`OUTSIDE_RECORDED`). None when no step noted them, as for a saga an older build ran,
    whose rows left no preview finds again."""
    recorded = _outside_recorded(detail)
    return sum(recorded.values()) if recorded else None
