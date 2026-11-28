"""The fix record: the one memory a coding session leaves of a change its tests passed on.

A later session in the same code saves most when a memory says where an earlier fix
was (the file and the definition), what the cause was, and which command ran the tests
that cover it. A session capture cannot say all of that: it holds what the user and the
assistant said and no tool call, so neither the files the session edited nor the command
that ran its tests is in it. Both are in the session's tool observations
(`observe.record`), and `session_activity` reads them there.

The record is written only for a session whose observations show an edit and, after the
last edit, a test run that passed. The extractor is then asked for one fact that states
the cause and names the changed definitions beside their files, which is what the code
link pass links a memory by; `settle` keeps at most one, checks it against the edits,
keys it by the definitions it names and ends it with the commands that passed. A run
whose result the observation does not show (its output was cut before the summary)
counts as no pass: a record that claims a pass nobody saw costs the next session more
than a missing one.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.code.domain.anchor import mentions
from server.memory.domain.files import detect_value_files

FIX_RECORD_TAG = "fix-record"
KEY_PREFIX = "fix_record_"
# a key is at most 64 characters: the prefix, the names, an underscore and eight of hash
_SLUG_CHARS = 44
# the test commands a record carries, the latest ones, and how much of each
_MAX_COMMANDS = 3
_COMMAND_CHARS = 240

_INPUT = re.compile(r"\ninput: (.*?)(?=\n(?:error|output): |\Z)", re.S)
_OUTPUT = re.compile(r"\noutput: (.*)\Z", re.S)
# A command that runs tests: a runner by name, or a build tool's test target.
_TEST_RUNNER = re.compile(
    r"(?:^|[\s;&|(/.])(?:"
    r"pytest|py\.test|tox|nox|unittest|runtests(?:\.py)?|manage\.py\s+test"
    r"|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|jest|vitest|mocha|node\s+--test"
    r"|go\s+test|cargo\s+(?:nextest|test)|ctest|make\s+(?:check|test)[\w-]*"
    r"|(?:mvn|mvnw|gradle|gradlew)\s[^|;&\n]*\btest|rspec|phpunit|dotnet\s+test"
    r")(?=$|[\s;&|)\"'])"
)
# The summary line a runner ends a clean run with.
_PASSED = re.compile(
    r"^\s*(?:=+ )?(?:\d+ passed\b|OK\b|ok\s+\S+|PASS\b|test result: ok\b"
    r"|Tests:\s+\d+ passed\b|\d+ passing\b|# fail 0\b|\d+ examples?, 0 failures\b)",
    re.M,
)
_FAILED = re.compile(
    r"\b[1-9]\d* (?:failed|failing|failures?|errors?)\b|^\s*(?:FAILED|FAIL)\b"
    r"|\b(?:failures|errors)=[1-9]|test result: FAILED|# fail [1-9]"
    r"|Traceback \(most recent call last\)|No module named ",
    re.M,
)
# Text of a patch or of code: a fence, a hunk or file header, an added or removed line.
_PATCH_TEXT = re.compile(r"```|^(?:@@ |diff --git |\+\+\+ |--- |[+-]\s*\S)", re.M)
_FIXED_IN = re.compile(r"\bfixed in\b", re.I)


@dataclass(frozen=True)
class Activity:
    """What a session's tool calls show of a change its tests passed on."""

    # the paths its edits name, as the tool was given them
    edited: tuple[str, ...]
    # the test commands that passed after the last edit, oldest first
    commands: tuple[str, ...]


def _json_string(payload: str, name: str) -> str:
    """The string under `name` in a JSON payload, read even when the payload was cut
    short; '' when it holds none."""
    found = re.search(rf'"{name}"\s*:\s*"((?:[^"\\]|\\.)*)', payload)
    if not found:
        return ""
    try:
        return str(json.loads(f'"{found[1]}"'))
    except ValueError:  # cut inside the string: the marker's line feed is not JSON
        return found[1].replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')


def _test_run(step: Mapping[str, Any]) -> tuple[str, bool | None] | None:
    """The test command of a command step and whether it passed (None when its output
    shows neither a clean summary nor a failure); None for any other step."""
    kind = str(step.get("kind") or "")
    narrative = str(step.get("narrative") or "")
    asked = _INPUT.search(narrative)
    if kind not in ("command_run", "error") or not asked:
        return None
    # A client sends the tool's input as JSON or as the command line itself.
    command = _json_string(asked[1], "command") or _json_string(asked[1], "cmd") or asked[1]
    command = " ".join(command.split())
    if not _TEST_RUNNER.search(command):
        return None
    if kind == "error" or step.get("error"):
        return command, False
    shown = _OUTPUT.search(narrative)
    payload = shown[1] if shown else ""
    streams = [_json_string(payload, name) for name in ("stdout", "stderr", "output")]
    output = "\n".join(text for text in streams if text) or payload
    if _FAILED.search(output):
        return command, False
    return command, True if _PASSED.search(output) else None


def session_activity(steps: Sequence[Mapping[str, Any]]) -> Activity | None:
    """The activity of a session from its tool observations, oldest first (the stored
    value of each: `kind`, `narrative`, `file_paths`): None unless it edited a file and
    the last test run after its last edit passed."""
    edited: dict[str, None] = {}
    last_edit = -1
    for i, step in enumerate(steps):
        paths = [str(p) for p in step.get("file_paths") or [] if p]
        # An edit names its file; a step kept without its content names none.
        if str(step.get("kind") or "") == "file_edit" and paths:
            last_edit = i
            edited.update(dict.fromkeys(paths))
    runs = [run for step in steps[last_edit + 1 :] if (run := _test_run(step))]
    if not edited or not runs or runs[-1][1] is not True:
        return None
    passed = dict.fromkeys(command[:_COMMAND_CHARS] for command, ok in runs if ok)
    return Activity(tuple(edited), tuple(passed)[-_MAX_COMMANDS:])


def is_fix_record(fact: Mapping[str, Any]) -> bool:
    return FIX_RECORD_TAG in [str(t).lower() for t in fact.get("tags") or []]


def _names_edit(files: Sequence[str], edited: Sequence[str]) -> bool:
    """Whether one of `files` (as a record writes them, relative to the repository) is
    one of the `edited` paths (as the tool was given them, often absolute)."""
    return any(e == f or e.endswith("/" + f) for f in files for e in edited)


def _definitions(value: str) -> list[str]:
    """The definitions a record's "Fixed in" clause names, in one order for every wording."""
    clause = value[m.end() :] if (m := _FIXED_IN.search(value)) else value
    return sorted({m.name.lower() for m in mentions(clause, cap=64) if not m.in_prose})


def record_key(value: str) -> str:
    """The key of a record: the definitions it names, so a record for the same
    definitions has the same key in any session. Their names as far as the key has room,
    then a hash of all of them, so two long lists never share a key."""
    names = _definitions(value)
    slug = re.sub(r"[^a-z0-9]+", "_", "_".join(names)).strip("_")[:_SLUG_CHARS].rstrip("_")
    digest = hashlib.sha256("\n".join(names).encode()).hexdigest()[:8]
    return f"{KEY_PREFIX}{slug}_{digest}"


def _refused(value: str, files: Sequence[str], activity: Activity) -> str:
    """Why a record is not written; '' when it may be."""
    if _PATCH_TEXT.search(value):
        return "patch text"
    if not _names_edit(files, activity.edited):
        return "names no edited file"
    if not _definitions(value):
        return "names no definition"
    return ""


def settle(
    facts: Sequence[Mapping[str, Any]], activity: Activity | None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """`facts` with at most one fix record, and the records left out, each with the
    reason under `_fix_record`. Without an `activity` none is kept. The record kept is
    the last that names a file the session edited and a definition and quotes no patch
    (a long session is extracted in segments, and its last one holds the summary); it
    gets its key, the files its own text names, and the test commands that passed as
    its last sentence."""
    if activity is None:
        unseen = {"_fix_record": "no edit with a passing test run"}
        return (
            [dict(f) for f in facts if not is_fix_record(f)],
            [{**f, **unseen} for f in facts if is_fix_record(f)],
        )
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    chosen = False
    for fact in reversed(facts):
        if not is_fix_record(fact):
            kept.append(dict(fact))
            continue
        value = str(fact.get("value") or "").strip()
        files = detect_value_files(value)
        why = _refused(value, files, activity) or ("a later record is kept" if chosen else "")
        if why:
            dropped.append({**fact, "_fix_record": why})
            continue
        chosen = True
        ran = ", ".join(f"`{c.replace('`', chr(39))}`" for c in activity.commands)
        ending = "" if value.endswith((".", "!", "?")) else "."
        kept.append(
            {
                **fact,
                "key": record_key(value),
                "value": f"{value}{ending} Tests passed after the change: {ran}.",
                "files": files,
            }
        )
    return kept[::-1], dropped[::-1]
