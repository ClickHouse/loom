"""User corrections: the turns of a coding session where the user tells the agent it was
wrong and what to do instead. The extractor reports them beside its facts
(`USER CORRECTIONS` in the coding-session prompt); this module checks what it reported,
names the rows and picks the served memories it is shown. Pure: no I/O.

docs/features/memory/user-corrections.md describes the whole path."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final

from server.core.datetimes import naive_utc_now, parse_iso_dt

# The number of schemas/migrations/212_memory_user_corrections.sql: no row is written, and
# `namespace.register` takes no `user_corrections`, until every live replica runs it.
MIGRATION: Final = 212
# The version of a row a capture writes; a rewrite (dismiss, decision) takes `time_ns()`,
# so a replayed capture never revives a dismissed row.
CAPTURE_VERSION: Final = 1
# The most corrections one extraction reply is read for: one window holds a few at most.
MAX_ITEMS: Final = 10
# `claim` and `instruction` are one line of model text each, clipped to this.
TEXT_CHARS: Final = 80
# The turn's text an event keeps for its author (only while the namespace records).
EXCERPT_CHARS: Final = 400
# The served memories one extraction is shown beside its nearest rows, and the keys read
# per source (the plugin's stash, the run's read receipts).
SERVED_HEADS: Final = 8
SERVED_READ: Final = 32
SUBJECT_RE: Final = re.compile(r"^[a-z0-9_]{3,80}$")
# A plugin switch turn ("loom: off-record") is an instruction to Loom, never a correction.
SWITCH_PREFIX: Final = "loom:"
OFFER_PREFIX: Final = "uc_"

_WORD_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class Correction:
    """One reported correction that passed `validate`: the turn's index in the capture's
    messages, the subject, what was wrong and what to do instead (clipped), the memory it
    says is wrong (key and stored hash, '' for none) and the memory already stating the
    instruction ('' for none)."""

    turn: int
    subject: str
    claim: str
    instruction: str
    memory_key: str = ""
    memory_sha256: str = ""
    stated_key: str = ""


def is_switch_turn(content: Any) -> bool:
    return str(content or "").lstrip().lower().startswith(SWITCH_PREFIX)


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())[:TEXT_CHARS]


def _index(value: Any, size: int) -> int | None:
    """A list index the model wrote, None for anything else (a bool is no index)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 0 <= value < size else None


def validate(
    items: Sequence[Mapping[str, Any]],
    msgs: Sequence[Mapping[str, Any]],
    last_messages: Sequence[Mapping[str, Any]],
    existing: Sequence[Mapping[str, Any]],
) -> tuple[list[Correction], Counter[str]]:
    """The reported corrections that hold, and the drops by reason. An item holds when its
    `turn` is a user turn of `msgs` that answers an assistant turn (the last of
    `last_messages` for turn 0), is no switch turn, and names a subject and an instruction;
    one item per turn, the first. `contradicts` and `stated_by` index `existing`, the list
    the extractor was shown (an index out of range names nothing)."""
    kept: list[Correction] = []
    drops: Counter[str] = Counter()
    seen: set[int] = set()
    for item in items:
        turn = _index(item.get("turn"), len(msgs))
        before = msgs[turn - 1] if turn else (last_messages[-1] if last_messages else None)
        subject = str(item.get("subject") or "").strip().lower()
        instruction = _one_line(item.get("instruction"))
        if turn is None or msgs[turn].get("role") != "user":
            drops["turn"] += 1
        elif before is None or before.get("role") != "assistant":
            drops["no_assistant_turn"] += 1
        elif is_switch_turn(msgs[turn].get("content")):
            drops["switch_turn"] += 1
        elif not SUBJECT_RE.match(subject):
            drops["subject"] += 1
        elif not instruction:
            drops["instruction"] += 1
        elif turn in seen:
            drops["second_item"] += 1
        else:
            seen.add(turn)
            wrong = _index(item.get("contradicts"), len(existing))
            stated = _index(item.get("stated_by"), len(existing))
            kept.append(
                Correction(
                    turn=turn,
                    subject=subject,
                    claim=_one_line(item.get("claim")),
                    instruction=instruction,
                    memory_key=""
                    if wrong is None
                    else str(existing[wrong].get("memory_key") or ""),
                    memory_sha256=(
                        "" if wrong is None else str(existing[wrong].get("content_sha256") or "")
                    ),
                    stated_key=""
                    if stated is None
                    else str(existing[stated].get("memory_key") or ""),
                )
            )
    return kept, drops


def merge_user_corrections(parts: Sequence[tuple[int, Any]]) -> list[dict[str, Any]] | None:
    """The corrections of a window extracted in segments, each item's `turn` moved to the
    whole window (`turn + start`), in segment order; None when any segment's reply did not
    carry the list, so the window counts as not examined rather than as correction-free."""
    ordered = sorted(parts, key=lambda p: p[0])
    out: list[dict[str, Any]] = []
    for i, (start, ex) in enumerate(ordered):
        # A segment ends where the next starts; the last one where the window does (`validate`).
        end = ordered[i + 1][0] if i + 1 < len(ordered) else None
        items = getattr(ex, "user_corrections", None)
        if items is None:
            return None
        for item in items:
            turn = item.get("turn")
            # Not a turn of this segment: left for `validate` to drop, never shifted onto a
            # turn of the next one, which this reply never saw.
            index = (
                isinstance(turn, int)
                and not isinstance(turn, bool)
                and turn >= 0
                and (end is None or turn + start < end)
            )
            out.append({**item, "turn": turn + start if index else None})
    return out


def _words(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall(text.lower()) if len(w) >= 3}


def pick_served(
    heads: Sequence[tuple[str, str]],
    order: Sequence[str],
    user_text: str,
    limit: int = SERVED_HEADS,
) -> list[str]:
    """The keys of `heads` (key, value) the user turns share a word of three or more letters
    with, most shared words first, then the later in `order` (the newer served) first; at
    most `limit`."""
    said = _words(user_text)
    position = {k: i for i, k in enumerate(order)}
    scored = [
        (len(said & _words(f"{key.replace('_', ' ')} {value}")), position.get(key, -1), key)
        for key, value in heads
    ]
    ranked = sorted((s for s in scored if s[0] >= 1), key=lambda s: (-s[0], -s[1]))
    return [key for _, _, key in ranked[:limit]]


def served_order(
    stash: Sequence[str], receipts: Sequence[str], limit: int = SERVED_READ
) -> list[str]:
    """The served keys oldest first, at most `limit` per source: `stash` comes first-served
    first (the plugin's order), `receipts` newest first (the read). A key in both keeps its
    stash place."""
    keys = [k for k in (*reversed(receipts[:limit]), *stash[-limit:]) if k]
    last = {k: i for i, k in enumerate(keys)}
    return [k for i, k in enumerate(keys) if last[k] == i]


def served_since(
    msgs: Iterable[Mapping[str, Any]], observation_date: str | None, now: datetime | None = None
) -> datetime:
    """The earliest a read could have served the window (naive UTC): a day before its
    earliest turn time, else a day before its observation date, else two days ago."""
    times = [t for m in msgs if (t := parse_iso_dt(m.get("timestamp"))) is not None]
    if times:
        return min(times) - timedelta(days=1)
    observed = parse_iso_dt(observation_date)
    if observed is not None:
        return datetime.combine(observed.date(), datetime.min.time()) - timedelta(days=1)
    return (now or naive_utc_now()) - timedelta(days=2)


def observed_at(m: Mapping[str, Any], observation_date: str | None, now: datetime) -> datetime:
    """When a turn was said: its own time, else its observation date at 00:00 UTC, else
    `now`."""
    said = parse_iso_dt(m.get("timestamp"))
    if said is not None:
        return said
    observed = parse_iso_dt(observation_date)
    return datetime.combine(observed.date(), datetime.min.time()) if observed else now


def _digest(*parts: str) -> str:
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()


def turn_key(m: Mapping[str, Any]) -> str:
    """The turn's id in its conversation, else a hash of what it is: the same turn in a
    later window of the session gets the same key."""
    return (
        str(m.get("msg_id") or "")
        or _digest(
            str(m.get("role") or ""), str(m.get("content") or ""), str(m.get("timestamp") or "")
        )[:24]
    )


def event_id(org: str, namespace: str, session_id: str, turn: str, kind: str) -> str:
    """One row per turn and kind: a replayed or re-extracted window replaces its rows."""
    return _digest(org, namespace, session_id, turn, kind)[:32]


def canonical_subject(subject: str) -> str:
    """The subject's words in one order, so `manager_package` groups with
    `package_manager`."""
    return "_".join(sorted(set(subject.split("_"))))


def group_key(repo: str, stated_key: str, memory_key: str, subject: str) -> str:
    """What repeated corrections share, within one repository: the memory already stating
    the instruction, else the memory corrected, else the subject."""
    return _digest(repo, stated_key or memory_key or canonical_subject(subject))[:16]


def offer_id(group: str) -> str:
    return OFFER_PREFIX + group


def repo_tag(tags: Iterable[str]) -> str:
    """The capture's first `repo:` tag, else its first `project:` tag, else ''."""
    listed = [str(t) for t in tags]
    for prefix in ("repo:", "project:"):
        if tag := next((t for t in listed if t.startswith(prefix)), ""):
            return tag
    return ""


def week_start(d: date) -> date:
    """The Monday of `d`'s ISO week."""
    return d - timedelta(days=d.weekday())
