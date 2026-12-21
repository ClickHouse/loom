"""`loom-source-sync spec-check`: the offline checks of a read mapping, of a service
profile or of both, run before anything is recorded, qualified or approved.

    loom-source-sync spec-check [MAPPING] [--profile FILE]

It reads only the files it is given, needs no settings file, opens no connection and
never opens a file a profile names: a credential's path is held to be absolute, and is
not read. Each finding names the file, the JSON path of the key at fault, the reason and
a code, and never a value, since a spec is operator input and may hold a token pasted by
mistake. Exit 0 with each file's digest when nothing is found, 1 with a line a finding,
2 for a usage error or a file that cannot be read. `qualify` runs the same checks before
it builds a reader.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Final, NamedTuple

from pydantic import ValidationError

from . import service_backend
from ._startup import read_file
from .mapping import digest, load
from .mapping_budget import MAX_FOLLOW_UPS, MAX_LISTING_LEVELS, MAX_SPEC_BYTES, MappingRefused
from .mapping_budget import Rule as BudgetRule
from .service_backend import PROFILE_BYTES, ProfileRefused, parse_profile

PROG: Final = "loom-source-sync spec-check"
_DESCRIPTION: Final = (
    "Check a read mapping, and the service profile beside it, offline: the format, the "
    "complexity budget, and no credential written in either; either may be checked alone. "
    "Reads no settings file and opens no connection. Exit 0 with each file's digest, 1 with "
    "a line a finding, 2 for a usage error or a file that cannot be read."
)
# What each rule of the complexity budget asks of the key it names.
BUDGET: Final[dict[BudgetRule, str]] = {
    "size": f"a mapping holds at most {MAX_SPEC_BYTES:,} bytes",
    "version": "a version 1 mapping holds no key, JSON path or placeholder of version 2",
    "expressions": (
        "a path of the JSON path subset, a template with no template syntax, and only the "
        "placeholders this call may name"
    ),
    "read_only": "a call reads: a POST carries read_post, and a GraphQL body holds queries only",
    "pinned_tools": "a tool is pinned by its definition_sha256",
    "follow_up_count": f"at most {MAX_FOLLOW_UPS} follow-ups",
    "follow_up_hops": "a follow-up's $from names the fetch or the listing",
    "listing_levels": f"at most {MAX_LISTING_LEVELS} listing levels: the listing and its levels",
}
# A key that holds a credential: its name, lowercased with `-` and `_` dropped, is one of
# these or ends with one (`client_secret`, `X-Api-Key`, `refresh_token`). Only a value
# written in the file counts, so a placeholder such as `{"$value": "cursor"}` and a path
# under another name (`credential_file`, `password_file`) do not.
_SECRET_NAMES: Final = ("secret", "password", "token", "privatekey", "apikey")
# The start of a value that is a credential under any key.
_SECRET_VALUES: Final = ("Bearer ", "-----BEGIN")
_INLINE: Final = "a credential's value: name a file the operator mounts instead"
_NAME: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")


class Finding(NamedTuple):
    """One key a check refuses: its JSON path, the reason, and a code, `missing`,
    `invalid`, `too_large`, `credential_inline` or `budget:<rule>`."""

    path: str
    message: str
    code: str

    def line(self) -> str:
        return f"{self.path}: {self.message} ({self.code})"


def _step(path: str, key: str) -> str:
    return f"{path}.{key}" if _NAME.fullmatch(key) else f"{path}[{key!r}]"


def _written(value: Any) -> bool:
    """Whether a value is written in the file: a string or a number, and no object."""
    if isinstance(value, str):
        return value != ""
    return isinstance(value, int | float) and not isinstance(value, bool)


def _inline_credentials(value: Any, path: str) -> Iterator[Finding]:
    """Each key or value of a document that holds a credential written in it."""
    if isinstance(value, dict):
        for key, inner in value.items():
            at = _step(path, key)
            name = key.lower().replace("-", "").replace("_", "")
            if name.endswith(_SECRET_NAMES) and _written(inner):
                yield Finding(at, _INLINE, "credential_inline")
            else:
                yield from _inline_credentials(inner, at)
    elif isinstance(value, list):
        for n, inner in enumerate(value):
            yield from _inline_credentials(inner, f"{path}[{n}]")
    elif isinstance(value, str) and value.startswith(_SECRET_VALUES):
        yield Finding(path, _INLINE, "credential_inline")


def _document(raw: bytes) -> tuple[Any, list[Finding]]:
    """The JSON document `raw` holds with its credential findings, or None and why
    there is none. A position is named, never the text at it."""
    try:
        document = json.loads(raw.decode("utf-8"))
        return document, list(_inline_credentials(document, "$"))
    except UnicodeDecodeError:
        return None, [Finding("$", "the file is not UTF-8 text", "invalid")]
    except json.JSONDecodeError as e:
        return None, [Finding("$", f"not JSON: {e.msg} at line {e.lineno}", "invalid")]
    except RecursionError:
        return None, [Finding("$", "the document nests too deep", "invalid")]


def _located(
    loc: Sequence[int | str], document: Any, missing: bool
) -> tuple[str, tuple[str, str] | None]:
    """The JSON path a validation error's location names in `document`, and the first
    union member it names on the way, as (the union's path, the member). A member is a
    part of the location that is no key and no index of the document; the last part of
    a `missing` error is the key the document lacks."""
    path, node, member = "$", document, None
    for n, part in enumerate(loc):
        if isinstance(part, int):
            path = f"{path}[{part}]"
            node = node[part] if isinstance(node, list) and part < len(node) else None
        elif isinstance(node, dict) and (part in node or (missing and n == len(loc) - 1)):
            path, node = _step(path, part), node.get(part)
        elif member is None:
            member = (path, part)
    return path, member


def _validation_findings(error: ValidationError, document: Any) -> list[Finding]:
    """One finding an error. Where every member of a union fails, pydantic reports each
    member's errors: only those of the member with the fewest are kept, so a call that
    is nearly an HTTP request is not also told everything a tool call lacks."""
    located = []
    for e in error.errors(include_url=False, include_input=False):
        missing = e["type"] == "missing"
        path, member = _located(e["loc"], document, missing)
        message = e["msg"].removeprefix("Value error, ")
        located.append((Finding(path, message, "missing" if missing else "invalid"), member))
    errors_of = Counter(member for _, member in located if member is not None)
    fewest: dict[str, int] = {}
    for (union, _), count in errors_of.items():
        fewest[union] = min(count, fewest.get(union, count))
    return [
        finding
        for finding, member in located
        if member is None or errors_of[member] == fewest[member[0]]
    ]


def mapping_findings(raw: bytes) -> list[Finding]:
    """Every key of the read mapping `raw` that the format, the complexity budget or the
    credential rule refuses, by path; none for a mapping the worker loads. A file over
    the budget's size is refused before any of it is parsed."""
    if len(raw) > MAX_SPEC_BYTES:
        return [Finding("$", BUDGET["size"], "too_large")]
    document, findings = _document(raw)
    if document is None:
        return findings
    try:
        load(raw)
    except MappingRefused as e:
        where = "$" if e.where == "$" else f"$.{e.where}"
        findings.append(Finding(where, BUDGET[e.rule], f"budget:{e.rule}"))
    except ValidationError as e:
        findings += _validation_findings(e, document)
    except ValueError as e:
        # A key written twice, named by its key path, or a document nested too deep.
        findings.append(Finding("$", str(e), "invalid"))
    return sorted(set(findings))


def profile_findings(raw: bytes) -> list[Finding]:
    """Every key of the service profile `raw` that the profile format, its reader or the
    credential rule refuses, by path; none for a profile this worker runs. The profile
    is read as `--check` reads it, and no file it names is opened."""
    if len(raw) > PROFILE_BYTES:
        return [Finding("$", f"a profile holds at most {PROFILE_BYTES:,} bytes", "too_large")]
    document, findings = _document(raw)
    if document is None:
        return findings
    readers = service_backend.READERS
    try:
        profile = parse_profile(raw)
        if profile.reader not in readers:
            runs = ", ".join(sorted(readers))
            findings.append(Finding("$.reader", f"this worker runs the readers {runs}", "invalid"))
        else:
            # A reader class checks its own keys when it is built, and opens nothing.
            readers[profile.reader](profile)
    except ProfileRefused as e:
        findings.append(Finding(e.where, str(e), "invalid"))
    except ValidationError as e:
        # The reader's keys sit at the profile's top level.
        findings += _validation_findings(e, document)
    except ValueError as e:
        # A key written twice, or a rule of the reader over more than one key.
        findings.append(Finding("$", str(e), "invalid"))
    return sorted(set(findings))


def read(path: Path, maximum: int) -> bytes:
    """The bytes of the regular file at `path`. One over `maximum` bytes is read as its
    first `maximum + 1`, which its check refuses by size before parsing anything."""
    try:
        return read_file(path, maximum)
    except OSError:
        if not path.is_file() or path.stat().st_size <= maximum:
            raise
    with path.open("rb") as source:
        return source.read(maximum + 1)


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `spec-check` on the entry point's subcommands."""
    parser = sub.add_parser(
        "spec-check", help="check a read mapping and its profile offline", description=_DESCRIPTION
    )
    parser.add_argument("mapping", type=Path, nargs="?", metavar="MAPPING", help="a read mapping")
    parser.add_argument(
        "--profile", type=Path, metavar="FILE", help="the service profile beside the mapping"
    )
    parser.set_defaults(run=run)


def _mapping_digest(raw: bytes) -> str:
    return digest(load(raw))


def _profile_digest(raw: bytes) -> str:
    return parse_profile(raw).digest


# Each file the command checks: its argument, its size bound, its check and its digest.
_Check = tuple[Path, int, Callable[[bytes], list[Finding]], Callable[[bytes], str]]


def run(args: argparse.Namespace) -> int:
    checks: list[_Check] = []
    if args.mapping is not None:
        checks.append((args.mapping, MAX_SPEC_BYTES, mapping_findings, _mapping_digest))
    if args.profile is not None:
        checks.append((args.profile, PROFILE_BYTES, profile_findings, _profile_digest))
    if not checks:
        print(f"{PROG}: error: name a MAPPING, a --profile FILE or both", file=sys.stderr)
        return 2
    files: list[tuple[Path, bytes, Callable[[bytes], str]]] = []
    found: list[str] = []
    for path, maximum, findings_of, digest_of in checks:
        try:
            raw = read(path, maximum)
        except OSError:
            print(f"{PROG}: error: {path} cannot be read", file=sys.stderr)
            return 2
        files.append((path, raw, digest_of))
        found += [f"{path}: {finding.line()}" for finding in findings_of(raw)]
    if found:
        print("\n".join(found))
        return 1
    for path, raw, digest_of in files:
        print(f"ok {digest_of(raw)}  {path}")
    return 0
