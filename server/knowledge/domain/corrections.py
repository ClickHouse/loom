"""Corrections: the record of one investigation of doubtful shared knowledge.

A host opens a correction on up to ten inputs (reports, memories, documents, knowledge
gaps, runs, reflections), each named `<kind>:<identifier>` and kept with the revision
read. The same opener opening the same inputs gets the same id base, so a host that
stopped finds its correction again. A correction changes no memory. No I/O here; the
functions in `server/knowledge/app/corrections.py` load and store rows.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime
from typing import Any

# The migration that adds loom.corrections; an older replica's erasure saga has no step
# for it, so no correction is written while one serves in any deployment kind.
CORRECTIONS_MIGRATION = 150  # tests/unit/test_corrections.py ties it to the file

KINDS: tuple[str, ...] = ("report", "memory", "document", "gap", "run", "reflection")
MAX_INPUTS = 10  # not a setting: the bound of one record read whole
MAX_REF_CHARS = 512  # not a setting: an identifier's bound, the longest document address
MAX_REPORT_ID_CHARS = 64  # not a setting: the report id's own bound
MAX_ATTEMPTS = 20  # not a setting: the two digits an id ends in hold more than it
MAX_REASON_CHARS = 500  # not a setting: a stored reason is a sentence, not a document

# A correction whose plan is in one of these states is still the opener's to finish.
RESUMED_PLAN_STATES: frozenset[str] = frozenset({"awaiting_review", "partly_applied"})

# The review calls a caller may make on a correction, by state: op's last word -> the
# states it is offered in. Whoever reads a correction, its opener or an admin of the
# namespace, may make each one.
_REVIEW_ACTIONS: dict[str, frozenset[str]] = {"cancel": frozenset({"open"})}

ID_PATTERN = r"^cor-[0-9a-f]{20}-[0-9]{2}$"


class CorrectionRefused(ValueError):
    """The request breaks a correction rule; the message says which. `reason` is the
    refusal's code, '' when the message alone says it."""

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


def writer_lease_name(org: str) -> str:
    """The durable write fence every correction write and both correction erasers take."""
    return f"corrections.writer/{org}"


def claim_name(org: str, namespace: str, base: str) -> str:
    """The claim one writer of an opener's input set holds at a time: the open and every
    change of any attempt of the base."""
    return f"knowledge-correction:{org}:{namespace}:{base}"


def split_ref(ref: str) -> tuple[str, str]:
    """(kind, identifier) of a reference. A document's identifier is its address whole,
    colons included."""
    kind, _, ident = ref.partition(":")
    return kind, ident


def check_inputs(refs: list[str]) -> None:
    """Refuses inputs that are not 1 to `MAX_INPUTS` references of the six kinds, none
    twice. A `memory:` identifier is a UUID and a `report:` identifier at most
    `MAX_REPORT_ID_CHARS` characters."""
    if not 1 <= len(refs) <= MAX_INPUTS:
        raise CorrectionRefused(f"a correction opens on 1 to {MAX_INPUTS} inputs")
    if len(set(refs)) != len(refs):
        raise CorrectionRefused("an input is named twice")
    for ref in refs:
        kind, ident = split_ref(ref)
        if kind not in KINDS or not ident or len(ident) > MAX_REF_CHARS:
            raise CorrectionRefused(
                f"input {ref[:40]!r} is not <kind>:<identifier> with kind one of {', '.join(KINDS)}"
            )
        if kind == "memory" and not _is_uuid(ident):
            raise CorrectionRefused(f"input {ref[:60]!r} names no memory id")
        if kind == "report" and len(ident) > MAX_REPORT_ID_CHARS:
            raise CorrectionRefused(f"input {ref[:40]!r} names no report id")


def _is_uuid(ident: str) -> bool:
    try:
        return str(uuid.UUID(ident)) == ident
    except ValueError:
        return False


def base_id(org: str, namespace: str, opener: str, inputs: list[str]) -> str:
    """The id every attempt of one opener's input set starts with. The inputs are sorted,
    so their order never makes a second correction; another opener, namespace or org
    gets another base."""
    basis = json.dumps([org, namespace, opener, sorted(inputs)])
    return "cor-" + hashlib.sha256(basis.encode()).hexdigest()[:20]


def correction_id(base: str, attempt: int) -> str:
    return f"{base}-{attempt:02d}"


def base_of(correction_id: str) -> str:
    """The id base of a correction id: the id without its dash and two attempt digits."""
    return correction_id[:-3]


def attempt_range(base: str) -> tuple[str, str]:
    """The half-open id range [low, high) that holds every attempt of `base`: '.' is the
    character after '-'."""
    return f"{base}-", f"{base}."


def resumable(row: dict[str, Any]) -> bool:
    """Whether a repeat of the open returns this attempt: it is still open, or its plan
    still waits for review or is applied in part."""
    return row["state"] == "open" or row["plan_state"] in RESUMED_PLAN_STATES


def next_attempt(newest: dict[str, Any] | None) -> int:
    """The attempt a new correction of the base takes: 1, or one past the newest, which is
    finished. Refuses past `MAX_ATTEMPTS`."""
    attempt = 1 if newest is None else int(newest["attempt"]) + 1
    if attempt > MAX_ATTEMPTS:
        raise CorrectionRefused(
            f"these inputs have had {MAX_ATTEMPTS} corrections; open one on other inputs",
            reason="attempts_exhausted",
        )
    return attempt


def interrupted(state: str, updated_at: datetime, max_idle_s: int, now: datetime) -> bool:
    """Whether an open correction has had no write for longer than its `max_idle_s`: its
    host stopped. Computed on read; nothing stores it."""
    return state == "open" and (now - updated_at).total_seconds() > max_idle_s


def actions(row: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
    """(the review calls offered on the correction now, the reason code of each one that
    is not), each named by its op's last word. A host's own steps are never listed: they
    are the opener's while the correction is open."""
    offered = [name for name, states in _REVIEW_ACTIONS.items() if row["state"] in states]
    refused = {name: "state" for name in _REVIEW_ACTIONS if name not in offered}
    return offered, refused


def trimmed(text: str, field: str) -> str:
    """A stored reason or label: `text` without its outer whitespace, 1 to
    `MAX_REASON_CHARS` characters. Refuses any other, naming the `field` that held it."""
    kept = text.strip()
    if not 1 <= len(kept) <= MAX_REASON_CHARS:
        raise CorrectionRefused(f"{field} is 1 to {MAX_REASON_CHARS} characters")
    return kept
