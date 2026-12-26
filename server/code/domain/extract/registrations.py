"""The registration facts of one file as rows for `loom.code_registrations`: where a
function is put in a table, handed to an event emitter or added to a list that other code
calls through, and where such a call is made. A function reached only that way has no
caller in the edges.

C and C++ (`registrations_c.py`):

| Role | States | Key |
|---|---|---|
| `field` | a struct's member `f`, the i-th, holds a function | `T#i` and `*.f` |
| `table` | a function is an entry of a table | `T.f`, `T#i`, `name[]` or `MACRO()` |
| `field_call` | a call through a struct's member | `T.f`, or `*.f` when the type is unknown |
| `list_call` | a call through an array's element | `name[]` |

JavaScript, TypeScript and Python (`registrations_events.py`):

| Role | States | Key |
|---|---|---|
| `on` | a function handles an event or a signal | the event, or `signal:name` |
| `on` | a function is handed to an observer's method `m` | `m()` |
| `emit` | the event or the signal is sent | the event, or `signal:name` |
| `listen` | a function is an EventTarget listener | the literal event name, else empty |
| `dispatch` | an EventTarget receives an event | the literal event name, else empty |
| `list_add` | a function is added to a list | `Class.field`, or `[]name` |
| `list_add` | a method `m` adds its argument to a list | `m()` |
| `list_call` | what a list holds is called | `Class.field`, or `[]name` |

And in each language one `file` row, with an empty key: the path was read, at the blob in
`symbol`.

A fact is what the text says, never a `calls` edge: which function a call reaches is a
guess the reader makes from two rows that share a key.

Outside the extractor stamp: the per-file ingest writes the rows, and the fill step
(`server/code/app/index/registration_fill.py`) reads the files whose `file` row is
missing, of another blob or of a lower `FACTS_VERSION`. Not `registration.py`, whose
factory registrations are edges and inside the stamp.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, replace
from itertools import islice

from server.code.domain.extract.treesitter import ParsedFile

logger = logging.getLogger("loom.code_index.registrations")

# The fill step reads every file again when this is raised, which nothing else makes it do:
# raise it for a change of any rule here, in `registrations_c.py` or in
# `registrations_events.py`, of the symbols or the grammar of a language in `FACT_LANGS`,
# of `cpp_receivers.py`, `ts_receivers.py`, `py_receivers.py` or `package_keys.py`, or of
# `_fallback_caller` in `edges_treesitter.py` or `without_template_arguments` in
# `overlay_merge.py`.
FACTS_VERSION = 7
# A guarded callback keeps its receiver identity but cannot match a dispatch.
CONDITIONAL_RECEIVER = "conditional:"
UNREAD = 0  # the `facts_version` of a `file` row whose facts could not be read
FACT_LANGS = frozenset({"cpp", "javascript", "typescript", "python"})  # "cpp" is C too
FILE_ROLE = "file"
# not a setting: a file over it counts as read, so another value needs a new FACTS_VERSION
MAX_SOURCE_BYTES = 512 * 1024
MAX_KEY = 200  # not a setting: a longer key is dropped, since a cut one is stated by nothing
MAX_FACTS_PER_FILE = 2_000  # not a setting: a cut file counts as read, as one over the size

# Methods that take a handler without an event name.
OBSERVER_METHODS = frozenset({
    "subscribe", "observe", "watch", "listen", "register", "addObserver", "addHandler",
    "addCallback", "onChange", "add_listener", "add_callback", "add_observer", "add_handler",
})  # fmt: skip


@dataclass(frozen=True, slots=True)
class Registration:
    role: str
    key: str
    line: int
    # the function registered, in full when the file defines it (a C or C++ one under the
    # file's path) and else by its bare name, or the function that holds the call
    symbol: str = ""
    # the table's variable, the struct of a `field`, the emitter as written, or the list a
    # method adds its argument to
    container: str = ""
    # which emitter or list it is, as tokens (`registrations_events.py`); in C and C++ the
    # file's path when no other file can name the array
    receiver: str = ""
    ordinal: int = 0  # counts equal (key, role, line) in source order


def registrations(pf: ParsedFile, path: str) -> list[Registration]:
    """The facts of `path`, at most `MAX_FACTS_PER_FILE`. The caller leaves out a file over
    `MAX_SOURCE_BYTES`, whose size `pf.source` does not say for a notebook. A tree they
    cannot be read from raises, so that the caller does not record the file as one that
    states none."""
    from server.code.domain.extract.registrations_c import table_facts
    from server.code.domain.extract.registrations_events import event_facts

    if pf.tree is None or pf.lang not in FACT_LANGS:
        return []
    read = table_facts if pf.lang == "cpp" else event_facts
    kept = (f for f in read(pf, path) if len(f.key) <= MAX_KEY)
    found = list(islice(kept, MAX_FACTS_PER_FILE))
    if next(kept, None) is not None:
        logger.debug("%s: registration facts cut to %d", path, MAX_FACTS_PER_FILE)
    seen: Counter[tuple[str, str, int]] = Counter()
    for i, fact in enumerate(found):
        at = (fact.key, fact.role, fact.line)
        if seen[at]:
            found[i] = replace(fact, ordinal=seen[at])
        seen[at] += 1
    return found
