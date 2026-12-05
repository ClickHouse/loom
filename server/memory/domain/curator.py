"""The codes of `curator.status` and the words the server sends for each: the sections a
caller may ask for, the code of each finding with its `title`, the code a section
answers when it cannot be computed, the thresholds of the pin findings and the startup
budgets the primer is measured against. A surface prints the title it is sent, so every
surface says the same words. The modes, the bounds and outcomes of the scheduled pass,
and the state that says whether the curator runs in a namespace follow."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Literal, get_args

from server.memory.domain.context_layout import _DEFAULT_SECTION_TOKENS

Section = Literal["proposals", "flagged", "stale", "primer", "pin", "unpin"]
SECTIONS: tuple[Section, ...] = get_args(Section)

# flagged: an accepted fact reported harmful, or relied on by runs graded fail
HARM_REPORTED = "harm_reported"
GRADED_FAILS = "graded_fails"
# stale: a fact whose linked code changed, or whose source document changed
STALE_LINK = "stale_link"
SOURCE_CHANGED = "source_changed"
# pin: a fact that is not pinned and is served day after day
SERVED_OFTEN = "served_often"
# unpin: a pinned fact with no `used` label, or one of the least used while the pinned
# facts are over their startup budget
UNUSED_PIN = "unused_pin"
OVER_BUDGET_PIN = "over_budget_pin"

# The rules of the pin findings, the same for every namespace.
# A pin candidate was served on this many of the last PIN_WINDOW_DAYS days.
PIN_MIN_DAYS = 3  # not a setting: the finding's title and the op's reference state it
PIN_WINDOW_DAYS = 7  # not a setting: the finding's title and the op's reference state it
# A pinned fact with no `used` event in this many days is an unpin candidate.
UNPIN_UNUSED_DAYS = 30  # not a setting: the finding's title and the op's reference state it

# What every session starts with: the tokens the startup context gives the namespace's
# guide and its memories section, which the pinned facts lead.
GUIDE_BUDGET_TOKENS = _DEFAULT_SECTION_TOKENS["startup"]["namespace_guide"]
PINNED_BUDGET_TOKENS = _DEFAULT_SECTION_TOKENS["startup"]["memories"]

FINDING_TITLES: dict[str, str] = {
    HARM_REPORTED: "Reported harmful",
    GRADED_FAILS: "Relied on by runs graded fail",
    STALE_LINK: "Linked code changed",
    SOURCE_CHANGED: "Source document changed",
    SERVED_OFTEN: (
        f"Served on {PIN_MIN_DAYS} or more of the last {PIN_WINDOW_DAYS} days; "
        "a pin stamps the fact with the person who pins it"
    ),
    UNUSED_PIN: f"Pinned, with no use labelled in {UNPIN_UNUSED_DAYS} days",
    OVER_BUDGET_PIN: "Among the least used pins while the pinned facts are over budget",
}

# A section whose read reached its scan cap: its list would be cut, so it lists nothing.
TOO_LARGE = "too_large"
# The unpin section of a namespace where no fact has a `used` event: nobody labels usage
# there, so a pin without one is not known to be unused.
NO_USAGE_LABELS = "no_usage_labels"

# The one write that fixes a flagged or stale fact, and what keeps it from overwriting a
# change made since the report.
APPLY_OP = "memory.update_by_id"
APPLY_GUARD = (
    "if_match_sha256: the write is refused with PRECONDITION_FAILED when the fact "
    "changed after this report."
)
# The writes of the pin findings. A pin writes a whole new version of the fact, as
# `memory.set` does, so the person sends the fact's value and fields back with it.
PIN_OP = "memory.pin"
UNPIN_OP = "memory.unpin"
UNPIN_GUARD = (
    "None: the unpin changes no content, and answers `not_pinned` for a fact that is no "
    "longer pinned."
)


def link_ref(path: str, qualified_name: str) -> str:
    """Where a stale link points: the file, then the definition when the link names one."""
    return f"{path}::{qualified_name}" if qualified_name else path


def over_budget(used_pins: Sequence[tuple[str, int, int]]) -> list[str]:
    """The ids of the pins to lift, least used first, until the pins left fit the pinned
    facts' startup budget. `used_pins` holds each pin with a `used` event as
    (id, tokens, uses): a pin without one is listed as unused, so it counts as lifted.
    Pins of equal use keep the order given."""
    left = sum(tokens for _, tokens, _ in used_pins)
    lifted: list[str] = []
    for memory_id, tokens, _ in sorted(used_pins, key=lambda pin: pin[2]):
        if left <= PINNED_BUDGET_TOKENS:
            break
        lifted.append(memory_id)
        left -= tokens
    return lifted


# A namespace's curator mode (`loom.namespaces.curator_mode`): whether a scheduled pass
# reads the namespace. `findings` reports what `curator.status` reports and calls no model.
# The modes this build accepts on a write; a read serves the stored word as it is, so a
# mode a newer build stored is neither refused nor rewritten.
Mode = Literal["off", "findings"]
MODE_OFF = "off"

# The number of the migration that adds the column, which a fleet gate compares with
# every replica's schema version. tests/unit/test_namespace_curator_mode.py ties it to
# the file.
CURATOR_MODE_MIGRATION = 123


def stored_mode(raw: object) -> str:
    """The mode a registry row holds: a row that never set one stores '' and reads off."""
    return str(raw or "") or MODE_OFF


# ---- the scheduled pass (`server/memory/workers/curator.py`) --------------------------

# The mode a pass runs in. A stored mode this build does not know runs as this one.
MODE_FINDINGS = "findings"

# The reads of a `findings` pass, one after the other: each step is the sections it
# counts together. `primer` and `unpin` share one read of the pinned facts.
PASS_STEPS: tuple[tuple[Section, ...], ...] = (
    ("proposals",),
    ("flagged",),
    ("stale",),
    ("pin",),
    ("primer", "unpin"),
)

# How a pass ended (`outcome` in its row's metadata).
OUTCOME_OK = "ok"
# The pass reached its time bound: the row holds what it counted until then.
OUTCOME_TIME_BOUND = "time_bound"
# An erasure reaching the namespace was open during the pass: the row holds no count.
OUTCOME_ERASURE = "erasure"
# The namespace's mode was set to `off` during the pass.
OUTCOME_MODE_CHANGED = "mode_changed"
# The pass never closed its row; a later tick closed it.
OUTCOME_ABANDONED = "abandoned"
# A read of the pass failed.
OUTCOME_ERROR = "error"

# The bounds of a pass, the same for every namespace.
# not a setting: the lease, the abandon rule and the tick's bound are derived from it
PASS_SECONDS = 120
# not a setting: twice PASS_SECONDS, so a pass that still holds its lease is never closed
PASS_ABANDONED_SECONDS = 2 * PASS_SECONDS
# The supervisor cuts a tick at 900 s: the last pass has its PASS_SECONDS, and a minute
# more to end the step it is in and close its row.
# not a setting: derived from the supervisor's deadline and PASS_SECONDS
TICK_START_SECONDS = 900 - PASS_SECONDS - 60
# not a setting: `curator.status` lists this many findings a section by default
PASS_SECTION_LIMIT = 20
# The most characters a pass row's metadata holds. Every viewer of the namespace reads
# the row, so it stays small and holds counts and codes only.
# not a setting: bounds what a row stores, checked by a test at the largest pass
PASS_METADATA_MAX = 6000


# ---- whether the curator runs in a namespace (`curator.status`) -----------------------

# What `curator.status` answers in `state`, the first that holds:
# `off`: the namespace's mode is `off`.
# `deployment_off`: the mode is on, and the deployment's switch is off or a replica is
# below the mode's migration.
# `waiting`: on, and the namespace has no pass yet.
# `overdue`: the next pass is more than OVERDUE_SECONDS late.
# `failed`: the newest pass failed.
# `ok`: none of the above.
State = Literal["off", "deployment_off", "waiting", "ok", "failed", "overdue"]

# How late a pass is before the state says so: two ticks of the worker, so one slow tick
# is no alarm.
# not a setting: twice the worker's tick, which tests/unit/test_curator_status.py checks
OVERDUE_SECONDS = 600


def run_state(
    *, mode: str, deployment_on: bool, newest: tuple[int, str] | None, now_s: int, cadence_s: int
) -> tuple[State, int | None]:
    """Whether the curator runs in a namespace, and the epoch second its next pass is
    due: the newest pass's start plus the cadence, `now_s` for a namespace with no pass,
    None where no pass will run. `mode` is the word the registry row holds, and any word
    but `off` is on, as the pass reads it. `newest` is the start, in epoch seconds, and
    the status of the newest pass; None for no pass."""
    if mode == MODE_OFF:
        return "off", None
    if not deployment_on:
        return "deployment_off", None
    if newest is None:
        return "waiting", now_s
    started_s, status = newest
    due_s = started_s + cadence_s
    if now_s - due_s > OVERDUE_SECONDS:
        return "overdue", due_s
    return ("failed" if status == "failed" else "ok"), due_s


def pass_facts(metadata: Mapping[str, object]) -> tuple[str, str, dict[str, int]]:
    """The mode, the outcome and the counts by section a pass row's metadata holds. A
    value of another type reads as not there: '' for a word, no entry for a count."""
    mode, outcome, counts = (metadata.get(k) for k in ("mode", "outcome", "counts"))
    return (
        mode if isinstance(mode, str) else "",
        outcome if isinstance(outcome, str) else "",
        {
            str(section): count
            for section, count in (counts.items() if isinstance(counts, Mapping) else ())
            # A bool is an int to isinstance, and no count.
            if type(count) is int
        },
    )
