"""The code state a session capture's memory holds for.

A coding session's capture states the code as the session found it: the cause of a bug
"as it was BEFORE this session's edits", in the present tense, and in its fix record what
the session changed. Once that change is in a checkout, a fact about a file the session
changed describes code that is no longer there, and served as it was written it reads as
a defect the checkout still has.

So a capture's fact that names a file its session changed carries the `session-change`
tag (`mark`), and beside it `change:<commit>` when the capture's client said which
commit holds the session's change. No read drops the row: a checkout is the caller's,
and only the caller can tell whether it holds a commit. `context.pack` labels the line
(`label`), says once what the label means (`NOTE`) and lists each such record's commit
and, for a fix record, its "Fixed in" clause (`served`), which is what a client that
holds the checkout needs to leave the record out or to state it as a past fix.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from server.memory.domain import fix_record

# On a fact that names a file its own session changed.
TAG = "session-change"
# Beside it, when the capture's client named the commit that holds its session's change.
COMMIT_PREFIX = "change:"
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
UNKNOWN = "unknown"
# What a reply says once of the memories it serves under the label.
NOTE = (
    "A memory marked changed_in was written by a session that then changed the code it "
    "names, in that commit when one is given: it describes that code before the change"
)


def _tags(tags: Iterable[Any] | None) -> list[str]:
    return [str(t) for t in tags or []]


def commit_of(tags: Iterable[Any] | None) -> str:
    """The commit a row's `change:` tag names; '' without one, and for a tag that is no
    full commit id (a tag is a caller's text)."""
    for tag in _tags(tags):
        if tag.startswith(COMMIT_PREFIX) and _COMMIT.fullmatch(tag[len(COMMIT_PREFIX) :]):
            return tag[len(COMMIT_PREFIX) :]
    return ""


def changed_in(tags: Iterable[Any] | None) -> str:
    """What a read says of a row: '' for one without the `session-change` tag, else the
    commit that holds its session's change, or `unknown`."""
    held = _tags(tags)
    if TAG not in held:
        return ""
    return commit_of(held) or UNKNOWN


def label(state: str) -> str:
    """` changed_in=<commit>` for a line's labels (twelve characters of a commit); '' for
    a row that is not marked."""
    return f" changed_in={state[:12]}" if state else ""


def mark(
    facts: Sequence[Mapping[str, Any]], changed: Sequence[str], commit: str = ""
) -> list[dict[str, Any]]:
    """`facts` with the `session-change` tag on each that names one of the files its
    session `changed` (as `fix_record.session_changes` lists them), and `change:<commit>`
    beside it when the capture named the `commit` that holds the change."""
    out: list[dict[str, Any]] = []
    for fact in facts:
        files = [str(f) for f in fact.get("files") or []]
        tags = list(fact.get("tags") or [])
        if changed and TAG not in tags and fix_record.names_edit(files, changed):
            tags += [TAG, f"{COMMIT_PREFIX}{commit}"] if commit else [TAG]
        out.append({**fact, "tags": tags})
    return out


def served(tags: Iterable[Any] | None, text: str) -> dict[str, str] | None:
    """What a reply lists for a marked row it serves: `commit`, the commit that holds its
    session's change ('' when the row names none), and `fixed`, the "Fixed in" clause of a
    fix record's `text` with the test commands that follow it ('' for any other row).
    None for a row that is not marked."""
    held = _tags(tags)
    if TAG not in held:
        return None
    is_record = fix_record.FIX_RECORD_TAG in [t.lower() for t in held]
    return {"commit": commit_of(held), "fixed": fix_record.fixed_clause(text) if is_record else ""}
